import httpx
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import StreamingResponse
from .providers import PROVIDERS
from .breaker import CircuitBreaker

breaker = CircuitBreaker()

@asynccontextmanager
async def lifespan(app):
    app.state.client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=5, read=30, write=10, pool=5))
    for p in PROVIDERS:
        print(f"[gateway] loaded provider={p.name} model={p.model}")
    yield
    await app.state.client.aclose()

app = FastAPI(lifespan=lifespan)

@app.get("/health")
async def health():
    return [{"provider": p.name, "model": p.model} for p in PROVIDERS]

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
async def chat(request: Request):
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