"""OpenAI-compatible gateway: `maxaeo serve`.

Point any tool that speaks the OpenAI API at it (set base_url to
http://127.0.0.1:8787/v1) and use a MaxAEO platform as the model name, e.g.
`chatgpt`, `perplexity`, `gemini`, `google-ai-mode`. Each request becomes one MaxAEO task:
the question is asked in the platform's real web app, and the reply carries the
answer the app showed plus the sources it cited.

  POST /v1/chat/completions   answer in choices[0].message.content, sources in
                              message.annotations (url_citation), plus
                              `citations` / `search_results` like Perplexity
  POST /v1/responses          output_text + url_citation annotations, and one
                              web_search_call item per search the AI ran
  GET  /v1/models             platforms available to your key

Only the last user message is asked; system prompts, temperature, tools and the
rest are ignored, because the point is to see what a real user of the app sees.
Standard library only.
"""

from __future__ import annotations

import json
import os
import select
import socket
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

from .client import (
    TERMINAL,
    AuthenticationError,
    InsufficientCreditsError,
    MaxAEO,
    MaxAEOError,
    APIConnectionError,
    PlatformUnavailableError,
    RateLimitError,
    failure_reason,
)

LOOPBACK = ("127.0.0.1", "localhost", "::1")
KEEP_UNCLAIMED = 3600   # seconds an answer nobody collected is kept for a retry of the same question
CREDIT_PRICE = 0.02     # dollars per credit at the smallest top-up on maxaeo.ai; larger top-ups cost less


# ---------- request parsing ----------

def _text(content: Any) -> str:
    """OpenAI content: a string, or a list of parts like {"type": "text", "text": ...}."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            p.get("text", "") for p in content
            if isinstance(p, dict) and p.get("type") in ("text", "input_text") and p.get("text")
        )
    return ""


def last_user_text(messages: Any) -> str:
    """The question to ask: the last user message (chat) or the `input` (responses)."""
    if isinstance(messages, str):
        return messages.strip()
    for m in reversed(messages or []):
        if isinstance(m, dict) and m.get("role", "user") == "user":
            t = _text(m.get("content")).strip()
            if t:
                return t
    return ""


def parse_map(spec: str) -> Dict[str, str]:
    """"openai/gpt-4o-search-preview=chatgpt,sonar=perplexity" -> dict."""
    out = {}
    for pair in (spec or "").split(","):
        if "=" in pair:
            k, v = pair.split("=", 1)
            if k.strip() and v.strip():
                out[k.strip()] = v.strip()
    return out


# ---------- response building ----------

def references(task: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw = task.get("raw_result") or {}
    return (raw.get("references") if isinstance(raw, dict) else None) or task.get("references") or []


def _cited(task: Dict[str, Any]) -> List[Dict[str, Any]]:
    seen, out = set(), []
    for r in references(task):
        url = r.get("url")
        if url and r.get("cited") is not False and url not in seen:
            seen.add(url)
            out.append(r)
    return out


def _usage(prompt: str, answer: str, task: Optional[Dict[str, Any]] = None,
           credit_price: Optional[float] = None) -> Dict[str, Any]:
    # Rough count so tools that track usage don't choke; billing is per task in credits.
    p, c = max(1, len(prompt) // 4), max(1, len(answer) // 4)
    u: Dict[str, Any] = {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}
    credits = (task or {}).get("credits")
    if credit_price is not None and isinstance(credits, (int, float)) and not isinstance(credits, bool):
        u["cost"] = round(credits * credit_price, 6)    # dollars, where OpenRouter puts it
    return u


def _extra(task: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "task_id": task.get("task_id"),
        "platform": task.get("platform"),
        "credits": task.get("credits"),
        "share_link": task.get("share_link"),
        "search_queries": MaxAEO.search_queries(task),
        "references": references(task),
    }


def chat_completion(task: Dict[str, Any], model: str, prompt: str,
                    credit_price: Optional[float] = None) -> Dict[str, Any]:
    answer = task.get("answer") or ""
    cited = _cited(task)
    return {
        "id": "chatcmpl-" + str(task.get("task_id", "")).replace("task_", ""),
        "object": "chat.completion",
        "created": int(task.get("finished_at") or time.time()),
        "model": model,
        "choices": [{
            "index": 0,
            "message": {
                "role": "assistant",
                "content": answer,
                "refusal": None,
                "annotations": [{
                    "type": "url_citation",
                    "url_citation": {"url": r["url"], "title": r.get("title") or "",
                                     "start_index": 0, "end_index": 0},
                } for r in cited],
            },
            "finish_reason": "stop",
        }],
        "usage": _usage(prompt, answer, task, credit_price),
        "citations": [r["url"] for r in cited],
        "search_results": [{"title": r.get("title") or "", "url": r["url"],
                            "snippet": r.get("snippet") or "", "source": r.get("source") or ""}
                           for r in cited],
        "maxaeo": _extra(task),
    }


def chat_chunks(task: Dict[str, Any], model: str, prompt: str,
                credit_price: Optional[float] = None) -> List[Dict[str, Any]]:
    """The whole answer as stream chunks (the answer only exists once the app finished)."""
    full = chat_completion(task, model, prompt, credit_price)
    base = {k: full[k] for k in ("id", "created", "model")}
    base["object"] = "chat.completion.chunk"
    msg = full["choices"][0]["message"]
    first = dict(base, choices=[{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}])
    body = dict(base, choices=[{"index": 0, "delta": {"content": msg["content"], "annotations": msg["annotations"]},
                                "finish_reason": None}])
    last = dict(base, choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}], usage=full["usage"],
                citations=full["citations"], search_results=full["search_results"], maxaeo=full["maxaeo"])
    return [first, body, last]


def response_object(task: Dict[str, Any], model: str, prompt: str,
                    credit_price: Optional[float] = None) -> Dict[str, Any]:
    answer = task.get("answer") or ""
    tid = str(task.get("task_id", "")).replace("task_", "")
    urls = dict.fromkeys(r["url"] for r in references(task) if r.get("url"))
    sources = [{"type": "url", "url": u} for u in urls]
    # The app doesn't say which search found which page, so every page goes on the first call.
    output: List[Dict[str, Any]] = [{
        "type": "web_search_call", "id": f"ws_{tid}_{i}", "status": "completed",
        "action": {"type": "search", "query": q, "queries": [q] if q else [], "sources": [] if i else sources},
    } for i, q in enumerate(MaxAEO.search_queries(task) or ([""] if sources else []))]
    output.append({
        "type": "message", "id": "msg_" + tid, "status": "completed", "role": "assistant",
        "content": [{
            "type": "output_text", "text": answer,
            "annotations": [{"type": "url_citation", "url": r["url"], "title": r.get("title") or "",
                             "start_index": 0, "end_index": 0} for r in _cited(task)],
        }],
    })
    u = _usage(prompt, answer, task, credit_price)
    return {
        "id": "resp_" + tid, "object": "response", "created_at": int(task.get("created_at") or time.time()),
        "status": "completed", "model": model, "output": output, "output_text": answer,
        "usage": {"input_tokens": u["prompt_tokens"], "output_tokens": u["completion_tokens"],
                  "total_tokens": u["total_tokens"], **({"cost": u["cost"]} if "cost" in u else {})},
        "maxaeo": _extra(task),
    }


# ---------- errors ----------

class HTTPError(Exception):
    def __init__(self, status: int, message: str, type_: str = "invalid_request_error",
                 code: Optional[str] = None, param: Optional[str] = None):
        super().__init__(message)
        self.status, self.body = status, {"error": {"message": message, "type": type_, "param": param, "code": code}}


def _from_maxaeo(e: Exception) -> HTTPError:
    if isinstance(e, AuthenticationError):
        return HTTPError(401, f"MaxAEO: {e.message_en} Send your MaxAEO API key as the bearer token "
                              "(OPENAI_API_KEY), or start the server with MAXAEO_API_KEY set.",
                         "authentication_error", "invalid_api_key")
    if isinstance(e, InsufficientCreditsError):
        return HTTPError(402, f"MaxAEO: {e.message_en}", "insufficient_quota", "insufficient_quota")
    if isinstance(e, RateLimitError):
        return HTTPError(429, f"MaxAEO: {e.message_en}", "rate_limit_error", "rate_limit_exceeded")
    if isinstance(e, PlatformUnavailableError):
        return HTTPError(503, f"MaxAEO: {e.message_en}", "server_error", "platform_unavailable")
    if isinstance(e, MaxAEOError):
        return HTTPError(502, f"MaxAEO error {e.ret}: {e.message_en}", "server_error", str(e.ret))
    if isinstance(e, APIConnectionError):
        return HTTPError(502, f"Could not reach MaxAEO: {e}", "server_error", "connection_error")
    return HTTPError(500, f"{type(e).__name__}: {e}", "server_error")


# ---------- server ----------

class Gateway:
    def __init__(self, *, region: Optional[str] = None, api_key: Optional[str] = None,
                 host: str = "127.0.0.1", model_map: Optional[Dict[str, str]] = None,
                 timeout: float = 900, interval: float = 5, client_factory=None,
                 credit_price: Optional[float] = None):
        self.region = region
        # usage.cost is in dollars. maxaeo.cn sells credits in yuan, so it has no default there.
        is_global = (region or os.environ.get("MAXAEO_REGION") or "global").lower() == "global"
        self.credit_price = credit_price if credit_price is not None else (CREDIT_PRICE if is_global else None)
        self.host = host
        self.env_key = (api_key or os.environ.get("MAXAEO_API_KEY", "")).strip()
        self.model_map = model_map or {}
        self.timeout = timeout
        self.interval = interval
        self._factory = client_factory or self._new_client
        self._clients: Dict[str, MaxAEO] = {}
        self._platforms: Tuple[float, List[Dict[str, Any]]] = (0.0, [])
        self._unclaimed: Dict[Tuple[str, str, str], List[Tuple[float, Any]]] = {}
        self._lock = threading.Lock()

    # Tools often give up after a minute or two and send the same question again. That retry picks up
    # the task already running instead of paying for a second one. Questions repeated on purpose, while
    # the first caller is still there, each get their own task.
    def leave(self, key: Tuple[str, str, str], work: Any) -> None:
        """Keep a task id or a running request whose caller is gone."""
        with self._lock:
            self._unclaimed.setdefault(key, []).append((time.time(), work))

    def pick_up(self, key: Tuple[str, str, str], kind: type) -> Any:
        with self._lock:
            now = time.time()
            for k in list(self._unclaimed):
                self._unclaimed[k] = [x for x in self._unclaimed[k] if now - x[0] < KEEP_UNCLAIMED]
                if not self._unclaimed[k]:
                    del self._unclaimed[k]
            for i, (_, work) in enumerate(self._unclaimed.get(key, [])):
                if isinstance(work, kind):
                    del self._unclaimed[key][i]
                    return work
        return None

    def _new_client(self, key: str) -> MaxAEO:
        from . import __version__
        c = MaxAEO(key, region=self.region)
        c.user_agent = f"maxaeo-gateway/{__version__} (+maxaeo-python/{__version__})"
        return c

    # The server's own key is used only when it listens on loopback; otherwise every
    # caller must bring a MaxAEO key, so a shared server never spends someone else's credits.
    def client_for(self, bearer: str) -> MaxAEO:
        key = self.env_key if (self.env_key and self.host in LOOPBACK) else bearer
        if not key:
            raise HTTPError(401, "No MaxAEO API key. Send it as the bearer token (OPENAI_API_KEY) "
                                 "or start the server with MAXAEO_API_KEY set. New accounts get 100 "
                                 "free credits: https://maxaeo.ai/developers/", "authentication_error",
                            "invalid_api_key")
        with self._lock:
            if key not in self._clients:
                self._clients[key] = self._factory(key)
            return self._clients[key]

    def platforms(self, client: MaxAEO) -> List[Dict[str, Any]]:
        stamp, items = self._platforms
        if time.time() - stamp > 600 or not items:
            items = client.platforms()
            self._platforms = (time.time(), items)
        return items

    def listed(self, client: MaxAEO) -> List[Dict[str, Any]]:
        """Platforms shown in /v1/models and error hints: the global site lists its own region."""
        region = (self.region or os.environ.get("MAXAEO_REGION") or "global").lower()
        items = self.platforms(client)
        if region == "global":
            items = [p for p in items if p.get("region") in (None, "overseas")]
        return items

    def resolve(self, client: MaxAEO, model: str) -> str:
        if not model:
            raise HTTPError(400, "`model` is required: use a platform name such as chatgpt or perplexity.",
                            param="model")
        name = self.model_map.get(model, model)
        names = {p.get("platform") for p in self.platforms(client)}
        candidates = [name, name.split("/")[-1]]
        for c in list(candidates):
            for suffix in ("-app", "-web"):
                if c.endswith(suffix):
                    candidates.append(c[: -len(suffix)])
        for c in candidates:
            if c in names:
                return c
        shown = sorted(p["platform"] for p in self.listed(client) if p.get("platform"))
        raise HTTPError(404, f"Unknown model {model!r}. Use one of: {', '.join(shown)}. "
                             "Map a fixed model name with --map, e.g. --map openai/gpt-4o-search-preview=chatgpt.",
                        code="model_not_found", param="model")

    def ask(self, client: MaxAEO, platform: str, prompt: str) -> Dict[str, Any]:
        key = (getattr(client, "api_key", "") or str(id(client)), platform, prompt)
        left = self.pick_up(key, str)
        task = client.get(left) if left else client.submit(platform, prompt, wait_seconds=30)
        deadline = time.time() + self.timeout
        while task.get("status") not in TERMINAL:
            if time.time() >= deadline:
                self.leave(key, str(task["task_id"]))
                raise HTTPError(504, f"{platform} is still {task.get('status')} after {self.timeout:.0f}s. "
                                     "It keeps running: ask the same question again to pick it up, "
                                     f"or run `maxaeo get {task.get('task_id')}`.",
                                "server_error", "timeout")
            time.sleep(self.interval)
            task = client.get(task["task_id"])
        if task["status"] != "succeeded":
            raise HTTPError(502, f"{platform} did not answer ({failure_reason(task)}). "
                                 "Failed tasks are not charged.",
                            "server_error", task.get("error_code") or task["status"])
        return task


def make_handler(gw: Gateway):
    pool = ThreadPoolExecutor(max_workers=256)

    class Handler(BaseHTTPRequestHandler):
        server_version = "maxaeo-gateway"
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):  # noqa: A002  one short line per request
            print(f"{self.address_string()} {format % args}", flush=True)

        def _send(self, status: int, body: Dict[str, Any]) -> None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(data)

        def _bearer(self) -> str:
            h = self.headers.get("Authorization", "")
            return h[7:].strip() if h.lower().startswith("bearer ") else self.headers.get("x-api-key", "").strip()

        def _hung_up(self) -> bool:
            try:
                return bool(select.select([self.connection], [], [], 0)[0]) and not self.connection.recv(1, socket.MSG_PEEK)
            except (OSError, ValueError):
                return True

        def _start(self, client, platform, prompt):
            key = (getattr(client, "api_key", "") or str(id(client)), platform, prompt)
            return key, gw.pick_up(key, Future) or pool.submit(gw.ask, client, platform, prompt)

        def _answer(self, client, platform, prompt):
            key, fut = self._start(client, platform, prompt)
            while True:
                try:
                    return fut.result(timeout=0.5)
                except FutureTimeout:
                    if fut.done():      # the request itself raised a timeout error
                        raise
                    if self._hung_up():
                        gw.leave(key, fut)
                        raise BrokenPipeError

        def _path(self) -> str:
            p = self.path.split("?", 1)[0].rstrip("/")
            return p[3:] if p.startswith("/v1") else p

        def do_OPTIONS(self):
            self.send_response(204)
            for k, v in (("Access-Control-Allow-Origin", "*"), ("Access-Control-Allow-Headers", "*"),
                         ("Access-Control-Allow-Methods", "GET, POST, OPTIONS"), ("Content-Length", "0")):
                self.send_header(k, v)
            self.end_headers()

        def do_GET(self):
            try:
                if self._path() == "/models":
                    client = gw.client_for(self._bearer())
                    data = [{"id": p["platform"], "object": "model", "created": 0, "owned_by": "maxaeo",
                             "maxaeo": p} for p in gw.listed(client) if p.get("platform")]
                    data += [{"id": k, "object": "model", "created": 0, "owned_by": "maxaeo",
                              "maxaeo": {"maps_to": v}} for k, v in gw.model_map.items()]
                    return self._send(200, {"object": "list", "data": data})
                if self._path() in ("", "/health"):
                    return self._send(200, {"ok": True, "service": "maxaeo OpenAI-compatible gateway"})
                raise HTTPError(404, f"No route {self.path}", code="not_found")
            except Exception as e:  # noqa: BLE001
                self._fail(e)

        def do_POST(self):
            try:
                n = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(n) or b"{}")
                except ValueError:
                    raise HTTPError(400, "Body is not valid JSON.")
                path = self._path()
                if path not in ("/chat/completions", "/responses"):
                    raise HTTPError(404, f"No route {self.path}", code="not_found")
                client = gw.client_for(self._bearer())
                model = body.get("model") or ""
                platform = gw.resolve(client, model)
                prompt = last_user_text(body.get("messages") if path == "/chat/completions" else body.get("input"))
                if not prompt:
                    raise HTTPError(400, "No user message to ask.", param="messages")
                if path == "/responses":
                    return self._send(200, response_object(self._answer(client, platform, prompt), model, prompt,
                                                           gw.credit_price))
                if body.get("stream"):
                    return self._stream(client, platform, model, prompt)
                return self._send(200, chat_completion(self._answer(client, platform, prompt), model, prompt,
                                                       gw.credit_price))
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
            except Exception as e:  # noqa: BLE001
                self._fail(e)

        def _stream(self, client, platform, model, prompt):
            key, fut = self._start(client, platform, prompt)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            try:
                while True:  # comments keep proxies and clients from timing out while the app answers
                    try:
                        task = fut.result(timeout=10)
                        break
                    except FutureTimeout:
                        self.wfile.write(b": waiting for the platform to answer\n\n")
                        self.wfile.flush()
                for chunk in chat_chunks(task, model, prompt, gw.credit_price):
                    self.wfile.write(b"data: " + json.dumps(chunk, ensure_ascii=False).encode("utf-8") + b"\n\n")
            except (BrokenPipeError, ConnectionResetError):
                gw.leave(key, fut)
                return
            except Exception as e:  # noqa: BLE001
                err = e if isinstance(e, HTTPError) else _from_maxaeo(e)
                self.wfile.write(b"data: " + json.dumps(err.body, ensure_ascii=False).encode("utf-8") + b"\n\n")
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

        def _fail(self, e: Exception) -> None:
            err = e if isinstance(e, HTTPError) else _from_maxaeo(e)
            try:
                self._send(err.status, err.body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    return Handler


def serve(*, host: str = "127.0.0.1", port: int = 8787, **kwargs) -> None:
    gw = Gateway(host=host, **kwargs)
    httpd = ThreadingHTTPServer((host, port), make_handler(gw))
    keymode = ("using MAXAEO_API_KEY" if gw.env_key and host in LOOPBACK
               else "callers send their MaxAEO key as the bearer token")
    print(f"MaxAEO OpenAI-compatible gateway on http://{host}:{port}/v1 ({keymode})", flush=True)
    print("Set base_url to that address and use a platform as the model, e.g. chatgpt, perplexity, gemini.",
          flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


__all__ = ["serve", "Gateway", "chat_completion", "response_object", "last_user_text", "parse_map"]
