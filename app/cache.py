import os, json, hashlib, asyncio, uuid
import numpy as np
import redis.asyncio as redis

ENABLED = os.getenv("CACHE_ENABLED", "true").lower() == "true"
SHARED = os.getenv("CACHE_SHARED", "false").lower() == "true"
THRESHOLD = float(os.getenv("CACHE_THRESHOLD", "0.92"))
TTL = int(os.getenv("CACHE_TTL_SECONDS", "3600"))
MAX_ENTRIES = int(os.getenv("CACHE_MAX_ENTRIES", "500"))
MAX_BYTES = 256 * 1024
MODEL_ID = "sentence-transformers/all-MiniLM-L6-v2"


def analyze(payload: dict, user_id: int):
    """Return (scope, text) if this request may use the cache, else None."""
    if payload.get("tools") or payload.get("tool_choice") or payload.get("functions"):
        return None
    if (payload.get("temperature") or 0) > 0.3 or payload.get("n", 1) != 1:
        return None
    msgs = payload.get("messages") or []
    system = [m for m in msgs if m.get("role") == "system"]
    others = [m for m in msgs if m.get("role") != "system"]
    if len(others) != 1 or others[0].get("role") != "user":
        return None
    text = others[0].get("content")
    if not isinstance(text, str) or not text.strip():
        return None
    sys_text = "\n".join(str(m.get("content")) for m in system)
    parts = [sys_text, payload.get("temperature"), payload.get("max_tokens"),
             payload.get("response_format"), None if SHARED else user_id]
    scope = hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:16]
    return scope, text


class SemanticCache:
    def __init__(self, url: str):
        self.r = redis.from_url(url)  # bytes client: embeddings are stored as raw float32
        self.model = None

    @property
    def enabled(self) -> bool:
        return self.model is not None

    async def start(self):
        if not ENABLED:
            print("[gateway] semantic cache disabled (CACHE_ENABLED=false)")
            return
        from sentence_transformers import SentenceTransformer
        self.model = await asyncio.to_thread(SentenceTransformer, MODEL_ID)
        await asyncio.to_thread(self.model.encode, "warm up")
        print(f"[gateway] embedding model loaded, threshold={THRESHOLD}, ttl={TTL}s, shared={SHARED}")

    async def embed(self, text: str) -> np.ndarray:
        vec = await asyncio.to_thread(self.model.encode, text, normalize_embeddings=True)
        return np.asarray(vec, dtype=np.float32)

    async def lookup(self, scope: str, vec: np.ndarray):
        """Return (cached_lines or None, best_similarity)."""
        ids = await self.r.lrange(f"semcache:idx:{scope}", 0, -1)
        if not ids:
            return None, 0.0
        pipe = self.r.pipeline()
        for i in ids:
            pipe.hget(f"semcache:e:{i.decode()}", "emb")
        embs = await pipe.execute()
        rows, live = [], []
        for i, e in zip(ids, embs):
            if e is not None:  # entries expire by TTL; skip the dead ones
                rows.append(np.frombuffer(e, dtype=np.float32))
                live.append(i)
        if not rows:
            return None, 0.0
        sims = np.vstack(rows) @ vec  # vectors are normalized, so dot product = cosine
        best = int(np.argmax(sims))
        score = float(sims[best])
        if score < THRESHOLD:
            return None, score
        blob = await self.r.hget(f"semcache:e:{live[best].decode()}", "resp")
        if blob is None:
            return None, score
        return json.loads(blob), score

    async def store(self, scope: str, vec: np.ndarray, lines: list):
        blob = json.dumps(lines)
        if len(blob) > MAX_BYTES:
            return
        eid = uuid.uuid4().hex
        key, idx = f"semcache:e:{eid}", f"semcache:idx:{scope}"
        pipe = self.r.pipeline()
        pipe.hset(key, mapping={"emb": vec.tobytes(), "resp": blob})
        pipe.expire(key, TTL)
        pipe.lpush(idx, eid)
        pipe.ltrim(idx, 0, MAX_ENTRIES - 1)
        pipe.expire(idx, TTL * 2)
        await pipe.execute()

    async def close(self):
        await self.r.aclose()