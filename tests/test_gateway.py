import json
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock
from http.server import ThreadingHTTPServer

from maxaeo.client import failure_reason
from maxaeo.openai_server import (
    Gateway, HTTPError, chat_chunks, chat_completion, last_user_text, make_handler, parse_map, response_object,
)

TASK = {
    "task_id": "task_abc", "platform": "chatgpt", "status": "succeeded", "credits": 3,
    "answer": "HubSpot is a good fit [1].", "share_link": "https://chatgpt.com/share/x",
    "created_at": 1, "finished_at": 2,
    "raw_result": {
        "references": [
            {"rank": 1, "title": "HubSpot", "url": "https://hubspot.com", "cited": True},
            {"rank": 2, "title": "Not cited", "url": "https://x.com", "cited": False},
            {"rank": 3, "title": "Dup", "url": "https://hubspot.com", "cited": True},
        ],
        "agentSteps": [{"type": "search", "queries": ["best crm", "crm startup"]}],
    },
}


class FakeClient:
    def __init__(self, key):
        self.key = key
        self.submitted = []
        self.fail = False

    def platforms(self):
        return [{"platform": "chatgpt"}, {"platform": "gemini"}]

    def submit(self, platform, query, **kw):
        self.submitted.append((platform, query))
        return {"task_id": "task_abc", "status": "queued", "platform": platform}

    def get(self, task_id):
        if self.fail:
            return {"task_id": task_id, "status": "failed", "error_code": "crawl_failed", "error_message": "x"}
        return dict(TASK)


class GatewayTest(unittest.TestCase):
    def start(self, host="127.0.0.1", key="envkey"):
        self.clients = {}

        def factory(k):
            self.clients[k] = FakeClient(k)
            return self.clients[k]

        gw = Gateway(host=host, api_key=key, model_map={"openai/gpt-4o-search-preview": "chatgpt"},
                     interval=0.01, client_factory=factory)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(gw))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}/v1"

    def call(self, url, body=None, key="sk-x"):
        req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def test_chat_completion(self):
        base = self.start()
        code, raw = self.call(base + "/chat/completions", {
            "model": "chatgpt", "messages": [{"role": "system", "content": "ignored"},
                                             {"role": "user", "content": "best crm?"}]})
        self.assertEqual(code, 200)
        d = json.loads(raw)
        msg = d["choices"][0]["message"]
        self.assertEqual(msg["content"], "HubSpot is a good fit [1].")
        self.assertEqual([a["url_citation"]["url"] for a in msg["annotations"]], ["https://hubspot.com"])
        self.assertEqual(d["citations"], ["https://hubspot.com"])
        self.assertEqual(d["maxaeo"]["search_queries"], ["best crm", "crm startup"])
        self.assertEqual(self.clients["envkey"].submitted, [("chatgpt", "best crm?")])

    def test_model_aliases_and_map(self):
        base = self.start()
        for model in ("gemini-app", "maxaeo/gemini", "openai/gpt-4o-search-preview"):
            code, _ = self.call(base + "/chat/completions", {"model": model, "messages": [{"role": "user", "content": "q"}]})
            self.assertEqual(code, 200, model)
        code, raw = self.call(base + "/chat/completions", {"model": "gpt-4o", "messages": [{"role": "user", "content": "q"}]})
        self.assertEqual(code, 404)
        self.assertIn("chatgpt", json.loads(raw)["error"]["message"])

    def test_stream(self):
        base = self.start()
        code, raw = self.call(base + "/chat/completions", {
            "model": "chatgpt", "stream": True, "messages": [{"role": "user", "content": [{"type": "text", "text": "q"}]}]})
        self.assertEqual(code, 200)
        events = [line[6:] for line in raw.splitlines() if line.startswith("data: ")]
        self.assertEqual(events[-1], "[DONE]")
        text = "".join(json.loads(e)["choices"][0]["delta"].get("content", "") for e in events[:-1])
        self.assertEqual(text, "HubSpot is a good fit [1].")

    def test_responses(self):
        base = self.start()
        code, raw = self.call(base + "/responses", {"model": "chatgpt", "input": "best crm?"})
        self.assertEqual(code, 200)
        d = json.loads(raw)
        self.assertEqual(d["output_text"], "HubSpot is a good fit [1].")
        self.assertEqual([o["type"] for o in d["output"]], ["web_search_call", "web_search_call", "message"])
        self.assertEqual(d["output"][-1]["content"][0]["annotations"][0]["url"], "https://hubspot.com")
        self.assertEqual([s["url"] for s in d["output"][0]["action"]["sources"]], ["https://hubspot.com", "https://x.com"])
        self.assertEqual(d["output"][1]["action"]["sources"], [])

    def test_responses_sources_without_queries(self):
        task = dict(TASK, raw_result={"references": TASK["raw_result"]["references"]})
        out = response_object(task, "gemini", "q")["output"]
        self.assertEqual([o["type"] for o in out], ["web_search_call", "message"])
        self.assertEqual(len(out[0]["action"]["sources"]), 2)

    def test_cost_in_dollars(self):
        base = self.start()
        msgs = {"model": "chatgpt", "messages": [{"role": "user", "content": "best crm"}]}
        self.assertEqual(json.loads(self.call(base + "/chat/completions", msgs)[1])["usage"]["cost"], 0.06)    # 3 credits
        raw = self.call(base + "/responses", {"model": "chatgpt", "input": "best crm"})[1]
        self.assertEqual(json.loads(raw)["usage"]["cost"], 0.06)
        self.assertEqual(chat_chunks(TASK, "chatgpt", "q", 0.01)[-1]["usage"]["cost"], 0.03)
        self.assertNotIn("cost", chat_completion(dict(TASK, credits=None), "chatgpt", "q", 0.02)["usage"])

    def test_cost_default_is_for_the_global_site_only(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertEqual(Gateway(api_key="k").credit_price, 0.02)
            self.assertIsNone(Gateway(api_key="k", region="cn").credit_price)
            self.assertEqual(Gateway(api_key="k", region="cn", credit_price=0.014).credit_price, 0.014)

    def slow(self, seconds):
        """The stand-in answers this long from now instead of at once."""
        ready = time.monotonic() + seconds

        def get(client, task_id):
            threading.Event().wait(0.01)                  # test_client stubs time.sleep
            return dict(TASK) if time.monotonic() >= ready else {"task_id": task_id, "status": "crawling"}
        patch = mock.patch.object(FakeClient, "get", get)
        patch.start()
        self.addCleanup(patch.stop)

    def test_retry_after_hanging_up_is_not_a_second_task(self):
        self.slow(1.5)
        base = self.start()
        body = json.dumps({"model": "chatgpt", "messages": [{"role": "user", "content": "best crm"}]}).encode()
        req = urllib.request.Request(base + "/chat/completions", data=body, headers={"Content-Type": "application/json"})
        with self.assertRaises(OSError):
            urllib.request.urlopen(req, timeout=0.3)
        threading.Event().wait(0.8)
        with urllib.request.urlopen(req, timeout=10) as r:
            self.assertEqual(json.load(r)["choices"][0]["message"]["content"], TASK["answer"])
        self.assertEqual(len(self.clients["envkey"].submitted), 1)
        with urllib.request.urlopen(req, timeout=10) as r:    # asked again after an answer: a new task
            r.read()
        self.assertEqual(len(self.clients["envkey"].submitted), 2)

    def test_retry_after_a_timeout_picks_up_the_task(self):
        self.slow(0.1)
        gw = Gateway(api_key="k", interval=0.01, timeout=0, client_factory=FakeClient)
        client = gw.client_for("")
        with self.assertRaises(HTTPError):
            gw.ask(client, "chatgpt", "q")
        gw.timeout = 5
        self.assertEqual(gw.ask(client, "chatgpt", "q")["status"], "succeeded")
        self.assertEqual(len(client.submitted), 1)

    def test_the_same_question_asked_at_once_is_two_tasks(self):
        self.slow(0.5)
        base = self.start()
        msgs = {"model": "chatgpt", "messages": [{"role": "user", "content": "best crm"}]}
        ts = [threading.Thread(target=self.call, args=(base + "/chat/completions", msgs)) for _ in range(2)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(len(self.clients["envkey"].submitted), 2)

    def test_failure_reason(self):
        t = {"status": "failed", "error_code": "crawl_failed", "error_message": "平台抓取失败"}
        with mock.patch.dict("os.environ", {"MAXAEO_REGION": "global"}):
            self.assertEqual(failure_reason(t), "crawl_failed")
        with mock.patch.dict("os.environ", {"MAXAEO_REGION": "cn"}):
            self.assertEqual(failure_reason(t), "crawl_failed: 平台抓取失败")

    def test_models(self):
        base = self.start()
        code, raw = self.call(base + "/models")
        ids = [m["id"] for m in json.loads(raw)["data"]]
        self.assertIn("gemini", ids)
        self.assertIn("openai/gpt-4o-search-preview", ids)

    def test_failed_task(self):
        base = self.start()
        self.call(base + "/models")
        self.clients["envkey"].fail = True
        code, raw = self.call(base + "/chat/completions", {"model": "chatgpt", "messages": [{"role": "user", "content": "q"}]})
        self.assertEqual(code, 502)
        self.assertIn("not charged", json.loads(raw)["error"]["message"])

    def test_remote_host_uses_caller_key(self):
        base = self.start(host="0.0.0.0", key="envkey")
        self.call(base + "/chat/completions", {"model": "chatgpt", "messages": [{"role": "user", "content": "q"}]},
                  key="callerkey")
        self.assertIn("callerkey", self.clients)
        self.assertNotIn("envkey", self.clients)

    def test_no_key(self):
        base = self.start(host="0.0.0.0", key="")
        code, raw = self.call(base + "/models", key="")
        self.assertEqual(code, 401)

    def test_helpers(self):
        self.assertEqual(last_user_text([{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]), "a")
        self.assertEqual(last_user_text("hi "), "hi")
        self.assertEqual(parse_map("a=b, c=d"), {"a": "b", "c": "d"})


if __name__ == "__main__":
    unittest.main()
