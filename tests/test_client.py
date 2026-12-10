import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import maxaeo  # noqa: E402
from maxaeo import MaxAEO, mentions  # noqa: E402
from maxaeo import client as client_mod  # noqa: E402

DONE = {
    "task_id": "task_1", "platform": "chatgpt", "query": "q", "status": "succeeded", "credits": 3,
    "answer": "Try Salesforce or HubSpot. HubSpot is free to start.",
    "raw_result": {
        "references": [
            {"title": "HubSpot CRM review", "url": "https://a.com/hubspot", "cited": True},
            {"title": "Other", "url": "https://b.com", "cited": False},
            {"title": "No flag", "url": "https://c.com"},
        ],
        "agentSteps": [{"type": "search", "queries": ["best crm", "crm startup"]},
                       {"type": "thinking", "content": "x"},
                       {"type": "search", "queries": ["best crm"]}],
    },
}


class Fake(BaseHTTPRequestHandler):
    script = []  # list of (path, response dict | "drop")
    calls = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Fake.calls.append((self.path, body, self.headers.get("Authorization"), self.headers.get("User-Agent")))
        path, resp = Fake.script.pop(0)
        assert self.path.endswith(path), (self.path, path)
        if resp == "drop":
            self.send_response(502)
            self.end_headers()
            return
        data = json.dumps(resp).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


def ok(ent):
    return {"ret": 1, "data": {"ent": ent}}


def err(ret, zh="错", en="err"):
    return {"ret": ret, "msg": json.dumps({"zh": zh, "en": en})}


class ClientTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        client_mod.time.sleep = lambda s: None  # no real waiting in tests

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        Fake.script, Fake.calls = [], []
        self.c = MaxAEO("k_test", base_url=f"http://127.0.0.1:{self.srv.server_port}", max_retries=2)

    def test_missing_key(self):
        os.environ.pop("MAXAEO_API_KEY", None)
        with self.assertRaises(maxaeo.AuthenticationError):
            MaxAEO()

    def test_region(self):
        self.assertTrue(MaxAEO("k", region="cn").base_url.startswith("https://maxaeo.cn/"))
        self.assertTrue(MaxAEO("k").base_url.startswith("https://maxaeo.ai/"))

    def test_platforms_and_headers(self):
        Fake.script = [("/platforms/get", ok({"items": [{"platform": "chatgpt"}]}))]
        self.assertEqual(self.c.platforms(), [{"platform": "chatgpt"}])
        path, body, auth, ua = Fake.calls[0]
        self.assertEqual(body, {})
        self.assertEqual(auth, "Bearer k_test")
        self.assertEqual(ua, f"maxaeo-python/{maxaeo.__version__}")

    def test_submit_only_sends_given_fields(self):
        Fake.script = [("/task/submit", ok({"task_id": "task_1", "status": "queued"}))]
        self.c.submit("chatgpt", "q", thinking=True)
        self.assertEqual(Fake.calls[0][1], {"platform": "chatgpt", "query": "q", "thinking": True})

    def test_error_types(self):
        for ret, cls in [(1030, maxaeo.AuthenticationError), (1023, maxaeo.InsufficientCreditsError),
                         (1029, maxaeo.PlatformUnavailableError), (1031, maxaeo.TaskNotFoundError)]:
            Fake.script = [("/task/get", err(ret, "中文", "english"))]
            with self.assertRaises(cls) as cm:
                self.c.get("task_x")
            self.assertEqual(cm.exception.ret, ret)
            self.assertEqual(cm.exception.message, "中文")
            self.assertEqual(cm.exception.message_en, "english")

    def test_submit_unknown_outcome_recovers_instead_of_resubmitting(self):
        Fake.script = [
            ("/task/submit", err(-1)),
            ("/task/key/list", ok({"items": [{"task_id": "task_1"}]})),
            ("/task/get", ok({"task_id": "task_1", "status": "queued"})),
        ]
        t = self.c.submit("chatgpt", "q")
        self.assertEqual(t["task_id"], "task_1")
        self.assertEqual([c[0] for c in Fake.calls].count("/task/submit"), 1)

    def test_submit_unknown_outcome_not_found_resubmits(self):
        Fake.script = [
            ("/task/submit", "drop"),
            ("/task/key/list", ok({"items": []})),
            ("/task/submit", ok({"task_id": "task_2", "status": "queued"})),
        ]
        self.assertEqual(self.c.submit("chatgpt", "q")["task_id"], "task_2")

    def test_submit_rate_limited_retries(self):
        Fake.script = [("/task/submit", err(1025)), ("/task/submit", ok({"task_id": "t", "status": "queued"}))]
        self.assertEqual(self.c.submit("chatgpt", "q")["task_id"], "t")

    def test_insufficient_credits_not_retried(self):
        Fake.script = [("/task/submit", err(1023))]
        with self.assertRaises(maxaeo.InsufficientCreditsError):
            self.c.submit("chatgpt", "q")
        self.assertEqual(len(Fake.calls), 1)

    def test_ask_polls_until_done(self):
        Fake.script = [
            ("/task/submit", ok({"task_id": "task_1", "status": "running"})),
            ("/task/get", ok({"task_id": "task_1", "status": "running"})),
            ("/task/get", ok(DONE)),
        ]
        t = self.c.ask("chatgpt", "q")
        self.assertEqual(t["status"], "succeeded")
        self.assertEqual(Fake.calls[0][1]["wait_seconds"], 60)

    def test_ask_many(self):
        Fake.script = [
            ("/task/submit", ok({"task_id": "a", "platform": "chatgpt", "status": "queued"})),
            ("/task/submit", ok({"task_id": "b", "platform": "doubao", "status": "queued"})),
            ("/task/get", ok({"task_id": "a", "platform": "chatgpt", "status": "succeeded"})),
            ("/task/get", ok({"task_id": "b", "platform": "doubao", "status": "running"})),
            ("/task/get", ok({"task_id": "b", "platform": "doubao", "status": "failed"})),
        ]
        out = self.c.ask_many(["chatgpt", "doubao"], "q")
        self.assertEqual([t["status"] for t in out], ["succeeded", "failed"])

    def test_helpers(self):
        self.assertEqual(len(MaxAEO.sources(DONE)), 3)
        self.assertEqual([s["url"] for s in MaxAEO.sources(DONE, cited_only=True)],
                         ["https://a.com/hubspot", "https://c.com"])
        self.assertEqual(MaxAEO.search_queries(DONE), ["best crm", "crm startup"])
        m = mentions(DONE, ["HubSpot", "Salesforce", "Pipedrive"])
        self.assertEqual(m["Salesforce"]["rank"], 1)
        self.assertEqual(m["HubSpot"]["rank"], 2)
        self.assertEqual(m["HubSpot"]["sources"], ["https://a.com/hubspot"])
        self.assertFalse(m["Pipedrive"]["mentioned"])
        self.assertIsNone(m["Pipedrive"]["rank"])

    def test_cli_platforms(self):
        from maxaeo import cli
        os.environ["MAXAEO_API_KEY"] = "k_test"
        os.environ["MAXAEO_BASE_URL"] = self.c.base_url
        try:
            Fake.script = [("/platforms/get", ok({"items": [{
                "platform": "chatgpt", "region": "overseas", "platform_status": "normal",
                "p1_credits": 6, "p2_credits": 3, "has_stats": True, "success_rate": 0.9,
                "p50_duration_seconds": 40}]}))]
            self.assertEqual(cli.main(["platforms"]), 0)
            Fake.script = [("/task/get", err(1030))]
            self.assertEqual(cli.main(["get", "task_x"]), 1)
        finally:
            os.environ.pop("MAXAEO_BASE_URL")
            os.environ.pop("MAXAEO_API_KEY")


if __name__ == "__main__":
    unittest.main()
