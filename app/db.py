import os, hashlib, secrets
import asyncpg
from dotenv import load_dotenv

load_dotenv(override=True)

SCHEMA = """
CREATE TABLE IF NOT EXISTS api_keys (
  id SERIAL PRIMARY KEY,
  name TEXT NOT NULL,
  key_hash TEXT UNIQUE NOT NULL,
  rate_per_sec DOUBLE PRECISION NOT NULL DEFAULT 1,
  burst INTEGER NOT NULL DEFAULT 5,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()

async def init_pool():
    pool = await asyncpg.create_pool(os.environ["DATABASE_URL"])
    await pool.execute(SCHEMA)
    return pool

async def create_key(pool, name: str, rate: float, burst: int) -> str:
    key = "gw_" + secrets.token_urlsafe(32)
    await pool.execute(
        "INSERT INTO api_keys (name, key_hash, rate_per_sec, burst) VALUES ($1,$2,$3,$4)",
        name, hash_key(key), rate, burst)
    return key  # plaintext is returned once; only the hash is stored

async def lookup_key(pool, key: str):
    return await pool.fetchrow(
        "SELECT id, name, rate_per_sec, burst FROM api_keys WHERE key_hash = $1",
        hash_key(key))