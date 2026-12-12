# LLM API Gateway

An OpenAI-compatible gateway that sits in front of free-tier LLM APIs (Groq and Gemini). It streams responses over SSE, fails over between providers, rate-limits per API key, caches answers by semantic similarity, and exposes metrics to Prometheus and Grafana.

Point any OpenAI SDK at it by changing only the `base_url`.

![Grafana dashboard during a k6 load test](docs/dashboard-load.png)

*Grafana dashboard during repeated k6 runs. Green is cache-served traffic, yellow is Groq. The cache line stays at a few hundred milliseconds time-to-first-token while upstream sits around half a second to a second.*

## Features

- **OpenAI-compatible streaming** at `POST /v1/chat/completions` (Server-Sent Events).
- **Provider failover** across three tiers: `groq` then `gemini` then `gemini-lite`. Failover triggers on 401, 403, 404, 408, 429, any 5xx, and on timeouts or connection errors.
- **Circuit breaker** per provider (opens after 3 consecutive failures, 30 s cooldown, then a half-open probe). If every breaker is open, the gateway tries all providers anyway instead of failing instantly.
- **API keys** stored as SHA-256 hashes in Postgres. The plaintext key is shown once, at creation.
- **Per-key rate limiting**: token bucket in Redis, implemented as one atomic Lua script. Rejected requests get `429` with a `Retry-After` header.
- **Semantic cache**: prompts are embedded on CPU with `all-MiniLM-L6-v2`, matched by cosine similarity, and cached answers are replayed as a normal SSE stream.
- **Observability**: Prometheus metrics for requests, failovers, rate limits, tokens, time-to-first-token, circuit breaker skips and cache behaviour, with a ready-made Grafana dashboard.
- **Tooling**: Docker Compose for the whole stack, k6 load tests, unit tests, and GitHub Actions CI.

## Architecture

```mermaid
flowchart TD
    Client["Client (any OpenAI SDK)"] -->|"POST /v1/chat/completions"| GW["FastAPI gateway"]
    GW --> Auth{"API key valid?"}
    Auth -->|no| R401["401"]
    Auth -->|yes| RL{"Token bucket (Redis)"}
    RL -->|empty| R429["429 + Retry-After"]
    RL -->|ok| CacheCheck{"Cacheable request?"}
    CacheCheck -->|yes| Emb["Embed prompt (MiniLM, CPU)"]
    Emb --> Search{"Cosine match above threshold?"}
    Search -->|hit| Replay["Replay stored SSE lines"]
    Search -->|miss| Providers
    CacheCheck -->|no or bypass| Providers
    subgraph Providers["Provider chain with circuit breakers"]
        direction LR
        P1["groq"] -->|fail| P2["gemini"] -->|fail| P3["gemini-lite"]
    end
    Providers --> Stream["Stream to client + store in cache"]
    GW -.-> Prom["/metrics"]
    Prom -.-> Prometheus --> Grafana
    Auth -.-> PG[("Postgres: API keys")]
    RL -.-> RD[("Redis: buckets and cache")]
```

Request flow in words:

1. Authenticate the bearer token against the hashed keys in Postgres.
2. Spend one token from that key's bucket in Redis, or return `429`.
3. If the request is cacheable, embed the prompt and look for a close match among that key's cached answers.
4. On a miss (or when bypassing the cache), walk the provider chain. The first provider to return a first streamed line wins, and its stream is relayed to the client.
5. After a completed stream, store the response lines in the cache.

## Design decisions and tradeoffs

| Decision | Why | Tradeoff |
|---|---|---|
| Expose the OpenAI API shape | Groq and Gemini both offer OpenAI-compatible endpoints, so the gateway forwards almost verbatim and clients need no changes | Provider-specific features are not exposed |
| Failover only before the first streamed line | Once bytes have reached the client, switching providers would corrupt the stream | A provider that dies mid-stream surfaces as a truncated response and is counted as `stream_error` |
| Token bucket as a Redis Lua script | Check-and-decrement is atomic, so concurrent requests cannot race past the limit | One Redis round trip per request |
| Brute-force cosine search over a bounded set (NumPy, entries kept in Redis) | Plain Redis has no vector index, and a few hundred 384-dimension vectors search in well under a millisecond | Not suitable for large caches. `pgvector` or Redis Stack vector search is the upgrade path |
| Cache only single-turn, low-temperature, tool-free requests | Multi-turn context and high temperature make similarity matching unreliable | Lower hit rate on chat-style traffic |
| Cache scoped per API key (default) | One user's cached answer must not be served to another | Lower hit rate across users. `CACHE_SHARED=true` opts into a shared cache |
| Similarity threshold 0.92 | A wrong hit is worse than a miss, so the default is strict | Short paraphrases often miss. Measure your own prompt pairs before lowering it |
| No per-user Prometheus labels | Every new label value creates a new time series, and unbounded labels can overwhelm Prometheus | Per-user usage is not visible in Grafana |
| Cache failures never fail a request | Any cache error falls back to a normal upstream call | A broken cache degrades silently apart from log lines |

## Benchmarks

Measured on a Windows laptop (Lenovo LOQ, 16 GB RAM), with the whole stack running in Docker Desktop and k6 running in a container on the same machine. Upstream calls went to real free-tier Groq, using `openai/gpt-oss-20b`.

### k6 load test (`k6/load.js`)

| Scenario | Load | Result |
|---|---|---|
| Cache hits | Ramp 1 to 20 virtual users over 40 s, repeating one cached prompt | 1,483 requests, 0 failed, every response `x-cache: HIT` |
| Rate limiting | One user with a strict key (1 token/s, burst 2) firing 20 rapid requests | 17 of 20 returned `429` with `Retry-After`; 3 were allowed |
| Upstream | 5 sequential requests with `Cache-Control: no-cache` | All `200` and all `x-cache: BYPASS` |

Time to first byte (k6 cannot read a stream incrementally, so TTFB is used as the proxy for time-to-first-token):

| Path | Average | Median | p95 | Max |
|---|---|---|---|---|
| Cache hit (under up to 20 concurrent users) | 46 ms | 26 ms | 165 ms | 276 ms |
| Upstream via Groq (cache bypassed, 5 samples) | 441 ms | 448 ms | 467 ms | 470 ms |

All thresholds passed (hit checks above 99%, hit failure rate below 1%, hit p95 below 500 ms, at least one `429`). Across the whole run, 1,509 requests were made with 0% failing.

### Single-request comparison

Measured as total `curl` wall-clock time for one request. This is a different metric from the TTFB table above, so do not compare the two directly.

| Path | Time |
|---|---|
| Upstream (cache bypassed) | about 728 ms |
| Cache hit | about 71 ms |

That is roughly 10x faster for an exact repeat, and a hit costs zero provider tokens.

### How to read these numbers

- The upstream sample is only five requests, so treat it as indicative rather than statistical.
- Hit latency rises under load (median 26 ms, p95 165 ms). Every hit first embeds the prompt on the CPU inside a single process, so embedding is the likely bottleneck. An exact-text fast path (hash the prompt and skip embedding on exact repeats) is a natural next optimization.
- The Grafana time-to-first-token panel is computed from Prometheus histogram buckets, so with few upstream requests it is an interpolated trend line. Use the k6 figures above for exact numbers.
- Free-tier providers vary in latency and availability from hour to hour.

## Failover in action

With a deliberately wrong Groq key and Gemini's flash model overloaded, the gateway still answered from the third tier:

```text
HTTP/1.1 200 OK
x-provider: gemini-lite

[gateway] groq returned 401, failing over
[gateway] gemini failed: ReadTimeout, failing over
```

The client received a normal response and never saw either failure. Each failover is counted in `gateway_failovers_total{provider,reason}` and shown on the dashboard.

<!-- Add after you capture it:
![Failover on the dashboard](docs/dashboard-failover.png)
-->

## Quick start

Requirements: Docker Desktop (or Docker Engine with Compose) and API keys for Groq and Google AI Studio. Commands below are PowerShell. On Linux or macOS, use `curl` instead of `curl.exe`.

**1. Create `.env`** in the project root (never commit it):

```env
GROQ_API_KEY=
GEMINI_API_KEY=
REDIS_URL=redis://localhost:6379/0
DATABASE_URL=postgresql://gateway:gateway@localhost:5432/gateway
ADMIN_TOKEN=
GEMINI_MODEL=gemini-flash-latest
GEMINI_FALLBACK_MODEL=gemini-flash-lite-latest
```

Generate an admin token with `py -c "import secrets; print(secrets.token_urlsafe(24))"` (or `python3 -c ...`). Model names change often. Before relying on one, test it with a real chat request, because a model can appear in a provider's model list and still return 404 for chat.

**2. Start the stack.** The first build downloads CPU-only PyTorch and bakes the embedding model into the image, so it takes several minutes and the image is large (about 2.3 GB on disk). Later builds are fast.

```powershell
docker compose up -d --build
docker compose ps
```

**3. Create an API key** (the plaintext key is shown only once):

```powershell
$t = ((Get-Content .env | Where-Object { $_ -like "ADMIN_TOKEN=*" }) -replace "ADMIN_TOKEN=","").Trim()
$r = curl.exe -s -X POST "http://localhost:8000/admin/keys?name=demo&rate=5&burst=20" -H "X-Admin-Token: $t" | ConvertFrom-Json
$k = $r.api_key
```

`rate` is tokens refilled per second and `burst` is the bucket size.

**4. Send a request.** Run it twice to see a miss then a hit:

```powershell
curl.exe -s -i http://localhost:8000/v1/chat/completions `
  -H "Content-Type: application/json" `
  -H "Authorization: Bearer $k" `
  -d '{"messages":[{"role":"user","content":"Say hi in 5 words"}]}'
```

Look for `x-provider` and `x-cache` in the response headers. The `model` field in the request is ignored: the gateway picks the model per provider.

**5. Open the dashboards.**

| Service | URL | Notes |
|---|---|---|
| Gateway | http://localhost:8000 | `/health`, `/metrics`, `/docs` |
| Prometheus | http://localhost:9090 | Check Status, Target health |
| Grafana | http://localhost:3000 | Default login `admin` / `admin`. Add a Prometheus data source with URL `http://prometheus:9090`, then import `grafana/dashboard.json` |

### Using it from the OpenAI Python SDK

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8000/v1", api_key="gw_your_key_here")
stream = client.chat.completions.create(
    model="ignored",
    messages=[{"role": "user", "content": "Say hi in 5 words"}],
    stream=True,
)
for chunk in stream:
    if chunk.choices and chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="")
```

The gateway always streams, whatever the `stream` flag says. The default Groq model is a reasoning model, so streams contain `reasoning` deltas before the `content` deltas.

## API

| Endpoint | Auth | Description |
|---|---|---|
| `POST /v1/chat/completions` | `Authorization: Bearer gw_...` | Streaming chat completions |
| `POST /admin/keys?name=&rate=&burst=` | `X-Admin-Token` | Create an API key (returned once) |
| `GET /health` | none | Configured providers and models (no secrets) |
| `GET /metrics` | none | Prometheus metrics |

Response headers on chat requests:

| Header | Values |
|---|---|
| `X-Provider` | `groq`, `gemini`, `gemini-lite`, or `cache` |
| `X-Cache` | `HIT`, `MISS`, or `BYPASS` |
| `X-Cache-Similarity` | Best cosine score, on hits only |

Send `Cache-Control: no-cache` to skip the cache for a request.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `GROQ_API_KEY`, `GEMINI_API_KEY` | required | Provider credentials |
| `ADMIN_TOKEN` | required | Protects `/admin/keys` |
| `REDIS_URL`, `DATABASE_URL` | required | Overridden by Compose with in-network hostnames |
| `GROQ_MODEL` | `openai/gpt-oss-20b` | Groq model |
| `GEMINI_MODEL` | `gemini-flash-latest` | Second tier |
| `GEMINI_FALLBACK_MODEL` | `gemini-flash-lite-latest` | Third tier |
| `CACHE_ENABLED` | `true` | Set `false` to skip loading the embedding model (used in CI) |
| `CACHE_THRESHOLD` | `0.92` | Minimum cosine similarity for a hit |
| `CACHE_TTL_SECONDS` | `3600` | Lifetime of cached answers |
| `CACHE_MAX_ENTRIES` | `500` | Entries searched per cache scope |
| `CACHE_SHARED` | `false` | Share the cache across API keys |

A container reads `.env` only when it is created. After editing it, run `docker compose up -d --force-recreate gateway`. After changing Python code, run `docker compose up -d --build gateway`.

## Metrics

| Metric | Labels | Meaning |
|---|---|---|
| `gateway_requests_total` | `provider`, `status` | Completed chat requests (`provider="cache"` for hits) |
| `gateway_failovers_total` | `provider`, `reason` | Failovers away from a provider, by status code or exception |
| `gateway_rate_limited_total` | none | Requests rejected with 429 |
| `gateway_tokens_total` | `provider`, `kind` | Prompt and completion tokens reported by providers |
| `gateway_breaker_skips_total` | `provider` | Requests that skipped a provider with an open breaker |
| `gateway_ttft_seconds` | `provider` | Time to first streamed line (histogram) |
| `gateway_request_duration_seconds` | `provider` | Total request duration (histogram) |
| `gateway_cache_requests_total` | `result` | `hit`, `miss` or `bypass` |
| `gateway_cache_similarity` | none | Best similarity found per lookup (histogram) |
| `gateway_cache_lookup_seconds` | none | Embedding plus search time (histogram) |

Useful queries:

```promql
# Cache hit rate
sum(rate(gateway_cache_requests_total{result="hit"}[5m]))
  / (sum(rate(gateway_cache_requests_total{result="hit"}[5m]))
   + sum(rate(gateway_cache_requests_total{result="miss"}[5m])))

# Error ratio
sum(rate(gateway_requests_total{status!="ok"}[5m])) / sum(rate(gateway_requests_total[5m]))

# p95 time to first token by provider
histogram_quantile(0.95, sum by (le, provider) (rate(gateway_ttft_seconds_bucket[5m])))
```

## Testing

**Unit tests** (circuit breaker, cache request analysis, token bucket) run in a throwaway container on the Compose network, so they match CI and avoid local Python version issues:

```powershell
docker run --rm -v "${PWD}:/w" -w /w --network llm-gateway_default -e REDIS_URL=redis://redis:6379/0 python:3.12-slim sh -c "pip install -q -r requirements.txt numpy pytest ruff && ruff check app tests && pytest -q"
```

**Load test** (about 95 seconds, and about 7 real provider calls, because almost everything is served from cache or rejected before reaching a provider):

```powershell
docker run --rm -i --network llm-gateway_default -v "${PWD}\k6:/scripts" `
  -e BASE_URL=http://gateway:8000 -e API_KEY=$k -e STRICT_KEY=$ks `
  grafana/k6 run --quiet /scripts/load.js
```

Create two keys first: one with a high limit (`rate=500&burst=1000`) for `API_KEY`, and one strict key (`rate=1&burst=2`) for `STRICT_KEY`.

**CI** (`.github/workflows/ci.yml`) runs lint, byte-compilation and unit tests against a Redis service container with `CACHE_ENABLED=false`, then builds the Docker image without pushing it. It never calls the real providers, so it needs no secrets.

## Project structure

```text
.
├── app/
│   ├── main.py          # FastAPI app, auth, failover, streaming, cache wiring
│   ├── providers.py     # Provider chain, configured from the environment
│   ├── breaker.py       # Circuit breaker
│   ├── ratelimit.py     # Redis token bucket (Lua)
│   ├── cache.py         # Semantic cache (embeddings, cosine search, replay)
│   ├── db.py            # Postgres pool, API key hashing and lookup
│   └── metrics.py       # Prometheus metrics
├── tests/               # Unit tests
├── k6/load.js           # Load test
├── grafana/dashboard.json
├── docs/                # Screenshots
├── prometheus.yml
├── docker-compose.yml   # gateway, redis, postgres, prometheus, grafana
├── Dockerfile           # CPU-only PyTorch, embedding model baked in
├── requirements.txt
├── requirements-cache.txt
└── .github/workflows/ci.yml
```

## Known limitations and next steps

- **Single process.** The circuit breaker state lives in memory, so running several workers or replicas would give each its own breaker. Moving breaker state into Redis would fix that.
- **Embedding on the request path.** Under concurrency, cache lookups queue behind CPU-bound embedding. An exact-match fast path and a dedicated embedding worker are the obvious fixes.
- **Cache search is brute force** over a bounded set per scope. Fine for hundreds of entries, wrong for millions.
- **Similarity thresholds are blunt.** Small embedding models can score two near-identical questions with different answers (for example the same question about two countries) close to genuine paraphrases. Measure your own prompt pairs before lowering the threshold.
- **Mid-stream provider failures** cannot fail over, by design.
- **Provider quirks.** Free-tier model names and quotas change. A model may be listed yet reject chat requests, or return 503 during demand spikes, which is exactly what the third fallback tier absorbs.
- **Development defaults.** The Compose file uses a throwaway Postgres password and publishes ports to the host. Change both before exposing it anywhere.
- **Ideas not built yet:** per-key usage accounting (a Postgres table instead of Prometheus labels), key revocation and expiry, request logging with a correlation ID, and OpenTelemetry tracing.
