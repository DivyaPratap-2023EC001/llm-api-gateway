from prometheus_client import Counter, Histogram

REQUESTS = Counter("gateway_requests_total", "Chat requests", ["provider", "status"])
FAILOVERS = Counter("gateway_failovers_total", "Failovers away from a provider", ["provider", "reason"])
RATE_LIMITED = Counter("gateway_rate_limited_total", "Requests rejected with 429")
TOKENS = Counter("gateway_tokens_total", "Tokens used", ["provider", "kind"])
BREAKER_SKIPS = Counter("gateway_breaker_skips_total",
                        "Requests that skipped a provider because its breaker was open", ["provider"])

TTFT = Histogram("gateway_ttft_seconds", "Time to first streamed line", ["provider"],
                 buckets=(0.1, 0.25, 0.5, 1, 2, 5, 10, 30))
DURATION = Histogram("gateway_request_duration_seconds", "Total request duration", ["provider"],
                     buckets=(0.5, 1, 2, 5, 10, 20, 30, 60))

CACHE = Counter("gateway_cache_requests_total", "Semantic cache outcomes", ["result"])
CACHE_SIMILARITY = Histogram("gateway_cache_similarity", "Best similarity found on lookup",
                             buckets=(0.5, 0.6, 0.7, 0.8, 0.85, 0.9, 0.92, 0.95, 0.98, 1.0))
CACHE_LOOKUP = Histogram("gateway_cache_lookup_seconds", "Embedding plus search time",
                         buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1))