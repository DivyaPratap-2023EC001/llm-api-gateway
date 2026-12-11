import os, secrets, time, json
import httpx
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, HTTPException, Depends, Header, Response
from fastapi.responses import StreamingResponse
from prometheus_client import generate_latest, CONTENT_TYPE_LATEST
from .providers import PROVIDERS
from .breaker import CircuitBreaker
from . import db
from .ratelimit import RateLimiter
from .cache import SemanticCache, analyze
from .metrics import (REQUESTS, FAILOVERS, RATE_LIMITED, TOKENS, TTFT, DURATION,
                      BREAKER_SKIPS, CACHE, CACHE_SIMILARITY, CACHE_LOOKUP)

breaker = CircuitBreaker()

@asynccontextmanager
async def lifespan(app):
    app.state.client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=5, read=12, write=10, pool=5))
    app.state.pool = await db.init_pool()
    app.state.limiter = RateLimiter(os.environ["REDIS_URL"])
    app.state.cache = SemanticCache(os.environ["REDIS_URL"])
    await app.state.cache.start()
    for p in PROVIDERS:
        print(f"[gateway] loaded provider={p.name} model={p.model}")
    yield
    await app.state.client.aclose()
    await app.state.pool.close()
    await app.state.limiter.close()
    await app.state.cache.close()

app = FastAPI(lifespan=lifespan)

async def authenticate(request: Request, authorization: str = Header(default="")):
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "Missing API key")
    row = await db.lookup_key(request.app.state.pool, authorization[7:])
    if not row:
        raise HTTPException(401, "Invalid API key")
    allowed, retry = await request.app.state.limiter.check(
        row["id"], row["rate_per_sec"], row["burst"])
    if not allowed:
        RATE_LIMITED.inc()
        raise HTTPException(429, "Rate limit exceeded",
                            headers={"Retry-After": str(retry)})
    return row

@app.get("/health")
async def health():
    return [{"provider": p.name, "model": p.model} for p in PROVIDERS]

@app.get("/metrics")
async def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

@app.post("/admin/keys")
async def create_key(request: Request, name: str, rate: float = 1.0, burst: int = 5,
                     x_admin_token: str = Header(default="")):
    if not secrets.compare_digest(x_admin_token, os.environ["ADMIN_TOKEN"]):
        raise HTTPException(403, "Forbidden")
    key = await db.create_key(request.app.state.pool, name, rate, burst)
    return {"api_key": key, "note": "Save this now. It is not shown again."}

def count_tokens(line: str, provider: str):
    if not line.startswith("data: ") or '"usage"' not in line:
        return
    try:
        usage = json.loads(line[6:]).get("usage")
    except ValueError:
        return
    if usage:
        TOKENS.labels(provider=provider, kind="prompt").inc(usage.get("prompt_tokens", 0))
        TOKENS.labels(provider=provider, kind="completion").inc(usage.get("completion_tokens", 0))

def pick_candidates():
    available = []
    for p in PROVIDERS:
        if breaker.allow(p.name):
            available.append(p)
        else:
            BREAKER_SKIPS.labels(provider=p.name).inc()
            print(f"[gateway] breaker open, skipping {p.name}")
    if not available:
        print("[gateway] all breakers open, trying all providers anyway")
        return list(PROVIDERS)
    return available

async def open_upstream(client, payload):
    for p in pick_candidates():
        resp = None
        try:
            req = client.build_request(
                "POST", f"{p.base_url}/chat/completions",
                json={**payload, "model": p.model, "stream": True},
                headers={"Authorization": f"Bearer {p.api_key}"})
            resp = await client.send(req, stream=True)
            if resp.status_code in (401, 403, 404, 408, 429) or resp.status_code >= 500:
                print(f"[gateway] {p.name} returned {resp.status_code}, failing over")
                FAILOVERS.labels(provider=p.name, reason=str(resp.status_code)).inc()
                await resp.aclose()
                breaker.record_failure(p.name)
                continue
            if resp.status_code >= 400:
                body = await resp.aread()
                await resp.aclose()
                raise HTTPException(resp.status_code, body.decode())
            lines = resp.aiter_lines()
            first = await anext(lines)
            breaker.record_success(p.name)
            return p, resp, lines, first
        except (httpx.TimeoutException, httpx.TransportError, StopAsyncIteration) as e:
            if resp is not None:
                await resp.aclose()
            print(f"[gateway] {p.name} failed: {type(e).__name__}, failing over")
            FAILOVERS.labels(provider=p.name, reason=type(e).__name__).inc()
            breaker.record_failure(p.name)
            continue
    raise HTTPException(503, "All providers unavailable")

@app.post("/v1/chat/completions")
async def chat(request: Request, user=Depends(authenticate)):
    payload = await request.json()
    start = time.perf_counter()
    cache = request.app.state.cache
    bypass = "no-cache" in request.headers.get("cache-control", "").lower()

    scope = vec = None
    cache_status = "BYPASS"
    if cache.enabled and not bypass:
        info = analyze(payload, user["id"])
        if info:
            scope, text = info
            try:
                t0 = time.perf_counter()
                vec = await cache.embed(text)
                cached, score = await cache.lookup(scope, vec)
                CACHE_LOOKUP.observe(time.perf_counter() - t0)
                CACHE_SIMILARITY.observe(score)
                if cached:
                    CACHE.labels(result="hit").inc()
                    TTFT.labels(provider="cache").observe(time.perf_counter() - start)

                    async def replay():
                        try:
                            for line in cached:
                                yield line + "\n"
                        finally:
                            DURATION.labels(provider="cache").observe(time.perf_counter() - start)
                            REQUESTS.labels(provider="cache", status="ok").inc()

                    return StreamingResponse(
                        replay(), media_type="text/event-stream",
                        headers={"X-Provider": "cache", "X-Cache": "HIT",
                                 "X-Cache-Similarity": f"{score:.3f}"})
                cache_status = "MISS"
                CACHE.labels(result="miss").inc()
            except Exception as e:
                print(f"[gateway] cache error, bypassing: {type(e).__name__}: {e}")
                scope = vec = None
                cache_status = "BYPASS"
    if cache_status == "BYPASS":
        CACHE.labels(result="bypass").inc()

    try:
        provider, resp, lines, first = await open_upstream(request.app.state.client, payload)
    except HTTPException as e:
        REQUESTS.labels(provider="none", status=str(e.status_code)).inc()
        raise
    TTFT.labels(provider=provider.name).observe(time.perf_counter() - start)

    async def gen():
        status = "ok"
        collected = [first] if vec is not None else None
        saw_done = first.strip() == "data: [DONE]"
        try:
            yield first + "\n"
            async for line in lines:
                count_tokens(line, provider.name)
                if collected is not None:
                    collected.append(line)
                    if line.strip() == "data: [DONE]":
                        saw_done = True
                yield line + "\n"
            if collected is not None and saw_done:
                try:
                    await cache.store(scope, vec, collected)
                except Exception as e:
                    print(f"[gateway] cache store failed: {type(e).__name__}: {e}")
        except Exception:
            status = "stream_error"
            raise
        finally:
            DURATION.labels(provider=provider.name).observe(time.perf_counter() - start)
            REQUESTS.labels(provider=provider.name, status=status).inc()
            await resp.aclose()

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"X-Provider": provider.name, "X-Cache": cache_status})