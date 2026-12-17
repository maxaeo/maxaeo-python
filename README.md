# maxaeo — AI visibility API for Python

Ask **ChatGPT, Perplexity, Gemini, Claude, Copilot, Grok, Google AI Mode and Google AI Overviews** a question **through their real web apps**, and get back the answer text, the sources they cite, the searches they ran and a share link, as JSON.

This is the official Python client for the [MaxAEO API](https://maxaeo.ai/ai-visibility-api/?utm_source=pypi&utm_medium=sdk). Use it to track whether AI assistants recommend your brand (GEO / AEO / LLM visibility monitoring), to see which pages they cite, or to feed real AI answers into your own agent or dashboard.

- **Real web-app answers, not the model API.** What a user sees in chatgpt.com or perplexity.ai, including citations and web searches, which the official model APIs don't return.
- **Pay per answer, no subscription.** New accounts get **100 free credits**. ChatGPT costs 3 credits per answer (about $0.06). Failed and canceled tasks are free.
- **Zero dependencies.** Standard library only, Python 3.9+.
- Also available as a [hosted MCP server](https://maxaeo.ai/docs/developers/mcp/?utm_source=pypi&utm_medium=sdk) and an [npm package](https://www.npmjs.com/package/maxaeo).


## Install

```bash
pip install maxaeo
export MAXAEO_API_KEY=...   # get one at https://maxaeo.ai/developers/?utm_source=pypi&utm_medium=sdk
```

## Quick start

```python
from maxaeo import MaxAEO, mentions

client = MaxAEO()  # reads MAXAEO_API_KEY

task = client.ask("chatgpt", "best CRM for a 10-person startup")
print(task["status"])                 # succeeded / failed / canceled
print(task["answer"][:500])           # the answer as Markdown

for src in client.sources(task, cited_only=True):
    print(src["title"], src["url"])   # pages the answer cites

print(client.search_queries(task))    # what ChatGPT searched for before answering
print(mentions(task, ["HubSpot", "Salesforce", "Pipedrive"]))
# {'HubSpot': {'mentioned': True, 'rank': 1, 'sources': [...]}, ...}
```

Ask several platforms and questions at once (submitted together, polled together):

```python
tasks = client.ask_many(
    ["chatgpt", "perplexity", "gemini", "google-ai-mode"],
    ["best CRM for a 10-person startup", "HubSpot alternatives"],
)
for t in tasks:
    m = mentions(t, ["YourBrand"])["YourBrand"]
    print(t["platform"], t["query"], "mentioned" if m["mentioned"] else "-")
```

Lower-level calls map one-to-one to the [API endpoints](https://maxaeo.ai/docs/developers/api/?utm_source=pypi&utm_medium=sdk):

| Method | Endpoint | Cost |
|---|---|---|
| `client.platforms()` | `/platforms/get`: platform IDs, prices, status, 24h success rate | free |
| `client.submit(platform, query, priority=, thinking=, country=, wait_seconds=)` | `/task/submit` | charged on success |
| `client.get(task_id)` | `/task/get` | free |
| `client.wait(task_id)` | polls `/task/get` until done | free |
| `client.list_tasks(keyword=, status=, start_time=, ...)` | `/task/key/list` | free |
| `client.cancel(task_id)` / `client.retry(task_id)` | `/task/cancel`, `/task/retry` | free / charged on success |
| `client.brand("list_brands")` and other brand endpoints | `/brand/<endpoint>`: your MaxAEO dashboard data (OAuth `brand:read`) | free |

`submit()` is safe against double charging: if the network drops or the server returns `-1`, it looks the task up by query text before submitting again.

Errors are typed: `AuthenticationError` (1030), `InsufficientCreditsError` (1023), `RateLimitError` (1024/1025), `PlatformUnavailableError` (1029), `TaskNotFoundError` (1031), all subclasses of `MaxAEOError` with `.ret` and `.message_en`.

## Command line

```bash
maxaeo platforms
maxaeo ask "best CRM for a 10-person startup" -p chatgpt,perplexity --brand HubSpot,Salesforce
maxaeo ask "HubSpot alternatives" -p google-ai-mode,gemini --brand YourBrand --no-answer
maxaeo get task_xxxxxxxx --json
maxaeo serve           # OpenAI-compatible endpoint, see below
```

## Use it from any OpenAI-compatible tool

`maxaeo serve` runs a local endpoint that speaks the OpenAI API. Tools that let you set a base URL (open-source AI visibility trackers, LangChain, LlamaIndex, n8n, the `openai` SDK itself) can then use the real ChatGPT, Perplexity or Gemini apps as models, without code changes.

```bash
export MAXAEO_API_KEY=your_key
maxaeo serve                      # http://127.0.0.1:8787/v1
```

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8787/v1", api_key="unused")
r = client.chat.completions.create(
    model="perplexity",           # any platform id: chatgpt, gemini, google-ai-mode, ...
    messages=[{"role": "user", "content": "best CRM for a 10-person startup"}],
)
print(r.choices[0].message.content)                                   # the answer the app showed
print([a.url_citation.url for a in r.choices[0].message.annotations])  # the sources it cited
print(r.model_extra["maxaeo"]["search_queries"])                     # what it searched for
```

- `POST /v1/chat/completions` (with or without `stream`), `POST /v1/responses`, `GET /v1/models`.
- Sources come back as `url_citation` annotations, plus Perplexity-style `citations` and `search_results`; the `maxaeo` field has the task id, credits and the AI's search queries.
- `usage.cost` is the answer's price in dollars, where OpenRouter puts it, so tools that track spending can add it up. It uses $0.02 a credit, the price at the smallest top-up; pass `--credit-price` if you paid less.
- Only the last user message is asked. System prompts, temperature and tools are ignored: the point is to see what a real user of the app sees. One request = one task, usually 30 s – 3 min, charged per successful answer.
- If a tool gives up waiting and sends the same question again within an hour, the retry picks up the task already running, so it is not charged twice.
- Tool has a fixed model list? Route it: `maxaeo serve --map openai/gpt-4o-search-preview=chatgpt --map sonar=perplexity`.
- In Docker, run `maxaeo serve --host 0.0.0.0` and point the tool at `http://host.docker.internal:8787/v1`. On a non-local address every caller must send its own MaxAEO key as the API key.

## Platforms

`chatgpt`, `perplexity`, `gemini`, `claude`, `copilot`, `grok`, `google-ai-mode`, `google-ai-overview`. Call `client.platforms()` for the live list and prices.

## Links

- Product page: https://maxaeo.ai/ai-visibility-api/?utm_source=pypi&utm_medium=sdk
- API docs: https://maxaeo.ai/docs/developers/?utm_source=pypi&utm_medium=sdk
- Pricing: https://maxaeo.ai/developers/pricing?utm_source=pypi&utm_medium=sdk ($20 = 1,000 credits)
- Support: support@maxaeo.ai

## License

MIT
