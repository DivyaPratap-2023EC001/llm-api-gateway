import os, secrets
import httpx
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, HTTPException, Depends, Header
from fastapi.responses import StreamingResponse
from .providers import PROVIDERS
from .breaker import CircuitBreaker
from . import db
from .ratelimit import RateLimiter

breaker = CircuitBreaker()

@asynccontextmanager
async def lifespan(app):
    app.state.client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=5, read=30, write=10, pool=5))
    app.state.pool = await db.init_pool()
    app.state.limiter = RateLimiter(os.environ["REDIS_URL"])
    for p in PROVIDERS:
        print(f"[gateway] loaded provider={p.name} model={p.model}")
    yield
    await app.state.client.aclose()
    await app.state.pool.close()
    await app.state.limiter.close()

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
        raise HTTPException(429, "Rate limit exceeded",
                            headers={"Retry-After": str(retry)})
    return row

@app.get("/health")
async def health():
    return [{"provider": p.name, "model": p.model} for p in PROVIDERS]

@app.post("/admin/keys")
async def create_key(request: Request, name: str, rate: float = 1.0, burst: int = 5,
                     x_admin_token: str = Header(default="")):
    if not secrets.compare_digest(x_admin_token, os.environ["ADMIN_TOKEN"]):
        raise HTTPException(403, "Forbidden")
    key = await db.create_key(request.app.state.pool, name, rate, burst)
    return {"api_key": key, "note": "Save this now. It is not shown again."}

async def open_upstream(client, payload):
    for p in PROVIDERS:
        if not breaker.allow(p.name):
            continue
        try:
            req = client.build_request(
                "POST", f"{p.base_url}/chat/completions",
                json={**payload, "model": p.model, "stream": True},
                headers={"Authorization": f"Bearer {p.api_key}"})
            resp = await client.send(req, stream=True)
            if resp.status_code in (401, 403, 404, 408, 429) or resp.status_code >= 500:
                print(f"[gateway] {p.name} returned {resp.status_code}, failing over")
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
            print(f"[gateway] {p.name} failed: {type(e).__name__}, failing over")
            breaker.record_failure(p.name)
            continue
    raise HTTPException(503, "All providers unavailable")

@app.post("/v1/chat/completions")
async def chat(request: Request, user=Depends(authenticate)):
    payload = await request.json()
    provider, resp, lines, first = await open_upstream(request.app.state.client, payload)

    async def gen():
        try:
            yield first + "\n"
            async for line in lines:
                yield line + "\n"
        finally:
            await resp.aclose()

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"X-Provider": provider.name})