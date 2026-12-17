"""MaxAEO API client: ask ChatGPT, Perplexity, Gemini, Google AI Mode and other AI
platforms a question through their real web apps, and get back the answer text and
the sources they cite.

Docs: https://maxaeo.ai/docs/developers/
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Iterable, List, Optional, Sequence, Union

from . import __version__

BASE_URLS = {
    "global": "https://maxaeo.ai/geoapi/geodata/developer",
    "cn": "https://maxaeo.cn/geoapi/geodata/developer",
}
TERMINAL = ("succeeded", "failed", "canceled")

Task = Dict[str, Any]


class MaxAEOError(Exception):
    """The API answered with a ret other than 1. `ret` is the error code."""

    def __init__(self, ret: int, message: str, message_en: str = ""):
        self.ret = ret
        self.message = message
        self.message_en = message_en or message
        super().__init__(f"ret={ret}: {self.message_en}")


class AuthenticationError(MaxAEOError):
    """1030: API key missing, invalid, disabled or expired."""


class InsufficientCreditsError(MaxAEOError):
    """1023: not enough credits. Top up at https://maxaeo.ai/developers/pricing"""


class RateLimitError(MaxAEOError):
    """1024 / 1025: too many tasks in flight or too many submissions."""


class PlatformUnavailableError(MaxAEOError):
    """1029: platform unsupported or under maintenance."""


class TaskNotFoundError(MaxAEOError):
    """1031: task not found or not in this account."""


class APIConnectionError(Exception):
    """Network failure or a non-200 HTTP status."""


_ERRORS = {
    1030: AuthenticationError,
    1023: InsufficientCreditsError,
    1024: RateLimitError,
    1025: RateLimitError,
    1029: PlatformUnavailableError,
    1031: TaskNotFoundError,
}


def _error(ret: int, msg: Any) -> MaxAEOError:
    zh = en = str(msg or "")
    try:
        parsed = json.loads(msg)  # msg is a JSON string: {"zh": ..., "en": ...}
        if isinstance(parsed, dict):
            zh = parsed.get("zh") or zh
            en = parsed.get("en") or zh
    except (TypeError, ValueError):
        pass
    return _ERRORS.get(ret, MaxAEOError)(ret, zh, en)


class MaxAEO:
    """Client for the MaxAEO API.

    >>> from maxaeo import MaxAEO
    >>> client = MaxAEO()                      # reads MAXAEO_API_KEY
    >>> task = client.ask("chatgpt", "best CRM for small business")
    >>> task["answer"], client.sources(task)

    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        region: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: float = 30,
        max_retries: int = 3,
    ):
        self.api_key = (api_key or os.environ.get("MAXAEO_API_KEY", "")).strip()
        if not self.api_key:
            msg = ("Missing API key: pass api_key= or set MAXAEO_API_KEY. "
                   "New accounts get 100 free credits: https://maxaeo.ai/developers/")
            raise AuthenticationError(1030, msg, msg)
        region = (region or os.environ.get("MAXAEO_REGION") or "global").lower()
        if region not in BASE_URLS:
            raise ValueError(f"region must be one of {sorted(BASE_URLS)}")
        self.base_url = (base_url or os.environ.get("MAXAEO_BASE_URL") or BASE_URLS[region]).rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.user_agent = f"maxaeo-python/{__version__}"

    # ---------- transport ----------

    def _post(self, path: str, body: Dict[str, Any], timeout: Optional[float] = None) -> Any:
        req = urllib.request.Request(
            self.base_url + path,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "User-Agent": self.user_agent,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            raise APIConnectionError(f"HTTP {e.code} from {path}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise APIConnectionError(f"{type(e).__name__}: {e}") from None
        try:
            data = json.loads(raw.decode("utf-8"))  # Content-Type may be text/plain
        except ValueError:
            raise APIConnectionError(f"non-JSON response from {path}") from None
        if data.get("ret") != 1:
            raise _error(data.get("ret"), data.get("msg"))
        return data["data"]["ent"]

    def _read(self, path: str, body: Dict[str, Any]) -> Any:
        """Read-only calls are safe to retry."""
        for attempt in range(self.max_retries + 1):
            try:
                return self._post(path, body)
            except (APIConnectionError, MaxAEOError) as e:
                retryable = isinstance(e, APIConnectionError) or e.ret == -1
                if not retryable or attempt == self.max_retries:
                    raise
                time.sleep(2 ** attempt)
        raise RuntimeError("unreachable")

    # ---------- endpoints ----------

    def platforms(self) -> List[Dict[str, Any]]:
        """Platforms with price (credits), status and last-24h success rate."""
        return self._read("/platforms/get", {}).get("items") or []

    def submit(
        self,
        platform: str,
        query: str,
        *,
        priority: Optional[int] = None,
        thinking: Optional[bool] = None,
        country: Optional[str] = None,
        monitor_date: Optional[str] = None,
        wait_seconds: Optional[int] = None,
    ) -> Task:
        """Submit one question to one platform. Returns the task (usually `queued`).

        Submitting is not idempotent. If the outcome is unknown (network error or
        ret=-1) this looks the task up by query text before submitting again, so you
        are never charged twice for one call.
        """
        body: Dict[str, Any] = {"platform": platform, "query": query}
        for k, v in (("priority", priority), ("thinking", thinking), ("country", country),
                     ("monitor_date", monitor_date), ("wait_seconds", wait_seconds)):
            if v is not None:
                body[k] = v
        timeout = self.timeout + (wait_seconds or 0) + 15
        started = int(time.time()) - 60
        for attempt in range(self.max_retries + 1):
            try:
                return self._post("/task/submit", body, timeout=timeout)
            except RateLimitError:
                if attempt == self.max_retries:
                    raise
                time.sleep(15 * 2 ** attempt)
                continue
            except MaxAEOError as e:
                if e.ret != -1:
                    raise
            except APIConnectionError:
                if attempt == self.max_retries:
                    raise
            found = self._read("/task/key/list", {
                "keyword": query.strip()[:256], "platform": platform, "start_time": started, "page_size": 5,
            }).get("items") or []
            if found:
                return self.get(found[0]["task_id"])
            time.sleep(2 ** attempt)
        raise APIConnectionError("submit failed after retries; no task was created")

    def get(self, task_id: str) -> Task:
        """Latest status and, once succeeded, the answer and sources. Free."""
        return self._read("/task/get", {"task_id": task_id})

    def list_tasks(self, **filters: Any) -> Dict[str, Any]:
        """Tasks submitted with this key, newest first. Filters: page, page_size,
        start_time, end_time, platform, status, keyword."""
        return self._read("/task/key/list", filters)

    def cancel(self, task_id: str) -> Task:
        """Cancel a task still in the queue (not charged). Check the returned status."""
        return self._read("/task/cancel", {"task_id": task_id})

    def retry(self, task_id: str) -> Task:
        """Retry a task that failed with error_code crawl_failed (within 7 days)."""
        return self._read("/task/retry", {"task_id": task_id})

    def brand(self, endpoint: str, **params: Any) -> Any:
        """Brand Data API (needs an OAuth token with brand:read), e.g.
        client.brand("list_brands") or client.brand("get_brand_overview", brand_id=...)."""
        return self._read("/brand/" + endpoint, params)

    # ---------- helpers ----------

    def wait(self, task_id: str, *, interval: float = 15, timeout: float = 900) -> Task:
        """Poll until the task is succeeded, failed or canceled."""
        deadline = time.time() + timeout
        while True:
            task = self.get(task_id)
            if task.get("status") in TERMINAL:
                return task
            if time.time() >= deadline:
                raise TimeoutError(f"task {task_id} still {task.get('status')} after {timeout}s; "
                                   "call wait() again later, it keeps running server-side")
            time.sleep(interval)

    def ask(self, platform: str, query: str, *, timeout: float = 900, **options: Any) -> Task:
        """Submit and wait for the final result. Returns the task; check task["status"]."""
        options.setdefault("wait_seconds", 60)
        task = self.submit(platform, query, **options)
        if task.get("status") in TERMINAL:
            return task
        return self.wait(task["task_id"], timeout=timeout)

    def ask_many(
        self,
        platforms: Union[str, Sequence[str]],
        queries: Union[str, Sequence[str]],
        *,
        interval: float = 15,
        timeout: float = 1800,
        **options: Any,
    ) -> List[Task]:
        """Every query on every platform, submitted together and polled together.
        Returns tasks in (query, platform) order."""
        platforms = [platforms] if isinstance(platforms, str) else list(platforms)
        queries = [queries] if isinstance(queries, str) else list(queries)
        tasks = [self.submit(p, q, **options) for q in queries for p in platforms]
        deadline = time.time() + timeout
        while True:
            pending = [i for i, t in enumerate(tasks) if t.get("status") not in TERMINAL]
            if not pending or time.time() >= deadline:
                return tasks
            time.sleep(interval)
            for i in pending:
                tasks[i] = self.get(tasks[i]["task_id"])

    @staticmethod
    def sources(task: Task, *, cited_only: bool = False) -> List[Dict[str, Any]]:
        """The sources the platform showed. cited_only keeps those marked as cited in the
        answer (platforms that don't make the distinction are kept)."""
        refs = (task.get("raw_result") or {}).get("references") or []
        if cited_only:
            refs = [r for r in refs if r.get("cited") is not False]
        return refs

    @staticmethod
    def search_queries(task: Task) -> List[str]:
        """The web searches the AI ran before answering (China platforms, ChatGPT,
        Perplexity, Grok)."""
        out: List[str] = []
        for step in (task.get("raw_result") or {}).get("agentSteps") or []:
            if step.get("type") == "search":
                out.extend(q for q in step.get("queries") or [] if q not in out)
        return out


def failure_reason(task: Task) -> str:
    """error_code plus error_message. The API may word the message in Chinese; on the
    global site only the code is shown then."""
    code, msg = str(task.get("error_code") or task.get("status")), str(task.get("error_message") or "")
    if not msg or (not msg.isascii() and (os.environ.get("MAXAEO_REGION") or "global").lower() == "global"):
        return code
    return f"{code}: {msg}"


def mentions(task: Task, names: Iterable[str]) -> Dict[str, Any]:
    """Where each brand name first appears in the answer, and which sources mention it.

    >>> mentions(task, ["HubSpot", "Salesforce"])
    {'HubSpot': {'mentioned': True, 'rank': 1, 'sources': [...]}, ...}
    `rank` is the order of first appearance among the names that appear.
    """
    answer = (task.get("answer") or "").lower()
    refs = MaxAEO.sources(task)
    found = {}
    for name in names:
        pos = answer.find(name.lower())
        hits = [r.get("url") or r.get("title") for r in refs
                if name.lower() in " ".join(str(r.get(k) or "") for k in ("title", "url", "domain", "source", "snippet")).lower()]
        found[name] = {"mentioned": pos >= 0, "position": pos, "rank": None, "sources": hits}
    ordered = sorted((v["position"], n) for n, v in found.items() if v["mentioned"])
    for rank, (_, n) in enumerate(ordered, 1):
        found[n]["rank"] = rank
    for v in found.values():
        del v["position"]
    return found
