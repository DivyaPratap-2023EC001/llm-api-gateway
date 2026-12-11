import time, math
import redis.asyncio as redis

# Atomic token bucket. ARGV: rate (tokens/sec), capacity, now (sec), cost
LUA = """
local d = redis.call('HMGET', KEYS[1], 't', 'ts')
local tokens = tonumber(d[1]) or tonumber(ARGV[2])
local ts = tonumber(d[2]) or tonumber(ARGV[3])
tokens = math.min(tonumber(ARGV[2]), tokens + (tonumber(ARGV[3]) - ts) * tonumber(ARGV[1]))
local ok = 0
if tokens >= tonumber(ARGV[4]) then
  tokens = tokens - tonumber(ARGV[4])
  ok = 1
end
redis.call('HSET', KEYS[1], 't', tokens, 'ts', ARGV[3])
redis.call('EXPIRE', KEYS[1], math.ceil(tonumber(ARGV[2]) / tonumber(ARGV[1])) * 2)
return {ok, tostring(tokens)}
"""

class RateLimiter:
    def __init__(self, url: str):
        self.r = redis.from_url(url, decode_responses=True)
        self.script = self.r.register_script(LUA)

    async def check(self, user_id: int, rate: float, burst: int, cost: int = 1):
        ok, tokens = await self.script(
            keys=[f"rl:{user_id}"], args=[rate, burst, time.time(), cost])
        retry_after = 0 if ok == 1 else math.ceil((cost - float(tokens)) / rate)
        return ok == 1, retry_after

    async def close(self):
        await self.r.aclose()