"""maxaeo command line.

  maxaeo platforms
  maxaeo ask "best CRM for small business" -p chatgpt,perplexity --brand HubSpot
  maxaeo get task_xxx [--json]
  maxaeo serve [--port 8787]     OpenAI-compatible gateway for other tools
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from . import __version__
from .client import APIConnectionError, MaxAEO, MaxAEOError, failure_reason, mentions

SIGNUP = "New accounts get 100 free credits: https://maxaeo.ai/developers/?utm_source=pypi&utm_medium=sdk"


def _client(args) -> MaxAEO:
    return MaxAEO(region=args.region)


def cmd_platforms(args) -> int:
    items = _client(args).platforms()
    if args.json:
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return 0
    for it in items:
        stat = (f"{it['success_rate']:.0%} ok, p50 {it['p50_duration_seconds']}s"
                if it.get("has_stats") else "no stats yet")
        print(f"{it['platform']:<20} {it.get('region', ''):<9} {it['platform_status']:<12} "
              f"P2 {it['p2_credits']:>3} cr  P1 {it['p1_credits']:>3} cr  {stat}")
    return 0


def _print_task(task, brands, show_answer=True) -> None:
    head = f"[{task['platform']}] {task['status']}"
    if task["status"] == "succeeded":
        head += f" · {task.get('credits', 0)} credits"
    elif task.get("error_code"):
        head += f" · {failure_reason(task)}"
    print(head)
    if task["status"] != "succeeded":
        return
    if brands:
        for name, m in mentions(task, brands).items():
            where = f"#{m['rank']} in answer" if m["mentioned"] else "not mentioned"
            print(f"  {name}: {where}" + (f", in {len(m['sources'])} source(s)" if m["sources"] else ""))
    searches = MaxAEO.search_queries(task)
    if searches:
        print("  searched: " + " | ".join(searches[:6]))
    for r in MaxAEO.sources(task, cited_only=True)[:8]:
        print(f"  - {r.get('title') or r.get('domain') or ''} {r.get('url') or ''}".rstrip())
    if show_answer:
        print()
        print(task.get("answer") or "")
        print()


def cmd_ask(args) -> int:
    client = _client(args)
    platforms = [p.strip() for p in args.platforms.split(",") if p.strip()]
    brands = [b.strip() for b in (args.brand or "").split(",") if b.strip()]
    opts = {}
    if args.p1:
        opts["priority"] = 1
    if args.thinking:
        opts["thinking"] = True
    if args.country:
        opts["country"] = args.country
    print(f"Asking {', '.join(platforms)} … (usually 30 s – 3 min)", file=sys.stderr)
    tasks = client.ask_many(platforms, args.query, timeout=args.timeout, **opts)
    if args.json:
        print(json.dumps(tasks, ensure_ascii=False, indent=2))
        return 0
    for t in tasks:
        if t["status"] not in ("succeeded", "failed", "canceled"):
            print(f"[{t['platform']}] still {t['status']} — check later: maxaeo get {t['task_id']}")
            continue
        _print_task(t, brands, show_answer=not args.no_answer)
    return 0


def cmd_get(args) -> int:
    task = _client(args).get(args.task_id)
    if args.json:
        print(json.dumps(task, ensure_ascii=False, indent=2))
    else:
        _print_task(task, [b.strip() for b in (args.brand or "").split(",") if b.strip()])
    return 0


def cmd_serve(args) -> int:
    from .openai_server import parse_map, serve
    model_map = parse_map(",".join(args.map or []) or os.environ.get("MAXAEO_MODEL_MAP", ""))
    serve(host=args.host, port=args.port, region=args.region, model_map=model_map, timeout=args.timeout,
          credit_price=args.credit_price)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="maxaeo",
        description="Ask ChatGPT, Perplexity, Gemini, Google AI Mode and more through their real web apps. "
                    "Needs MAXAEO_API_KEY. " + SIGNUP,
    )
    ap.add_argument("--version", action="version", version=f"maxaeo {__version__}")
    ap.add_argument("--region", choices=["global", "cn"], help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("platforms", help="list platforms, prices and success rates")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_platforms)

    p = sub.add_parser("ask", help="ask one question on one or more platforms")
    p.add_argument("query")
    p.add_argument("-p", "--platforms", default="chatgpt", help="comma-separated, e.g. chatgpt,perplexity,gemini")
    p.add_argument("--brand", help="comma-separated brand names to check for mentions")
    p.add_argument("--p1", action="store_true", help="P1 priority queue (costs 2x)")
    p.add_argument("--thinking", action="store_true", help="request the platform's thinking mode")
    p.add_argument("--country", help="exit country for global platforms, e.g. US, JP")
    p.add_argument("--timeout", type=float, default=900)
    p.add_argument("--no-answer", action="store_true", help="don't print the answer text")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_ask)

    p = sub.add_parser("get", help="show a task by id")
    p.add_argument("task_id")
    p.add_argument("--brand")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_get)

    p = sub.add_parser("serve", help="run an OpenAI-compatible endpoint (/v1/chat/completions) "
                                      "so other tools can use the platforms as models")
    p.add_argument("--host", default="127.0.0.1", help="default 127.0.0.1; use 0.0.0.0 for Docker "
                   "(then every caller must send its own MaxAEO key)")
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--map", action="append", metavar="MODEL=PLATFORM",
                   help="route a fixed model name to a platform, e.g. openai/gpt-4o-search-preview=chatgpt "
                        "(repeatable; or MAXAEO_MODEL_MAP=a=b,c=d)")
    p.add_argument("--timeout", type=float, default=900, help="seconds to wait for one answer")
    p.add_argument("--credit-price", type=float, metavar="DOLLARS",
                   help="what one credit cost you, for usage.cost in replies (default 0.02, the smallest top-up)")
    p.set_defaults(fn=cmd_serve)

    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except MaxAEOError as e:
        print(f"Error {e.ret}: {e.message_en}", file=sys.stderr)
        if e.ret == 1030:
            print(SIGNUP, file=sys.stderr)
        return 1
    except APIConnectionError as e:
        print(f"Connection error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
