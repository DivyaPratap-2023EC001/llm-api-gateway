from prometheus_client import Counter, Histogram

REQUESTS = Counter("gateway_requests_total", "Chat requests", ["provider", "status"])
FAILOVERS = Counter("gateway_failovers_total", "Failovers away from a provider", ["provider", "reason"])
RATE_LIMITED = Counter("gateway_rate_limited_total", "Requests rejected with 429")
TOKENS = Counter("gateway_tokens_total", "Tokens used", ["provider", "kind"])

TTFT = Histogram("gateway_ttft_seconds", "Time to first streamed line", ["provider"],
                 buckets=(0.1, 0.25, 0.5, 1, 2, 5, 10, 30))
DURATION = Histogram("gateway_request_duration_seconds", "Total request duration", ["provider"],
                     buckets=(0.5, 1, 2, 5, 10, 20, 30, 60))
BREAKER_SKIPS = Counter("gateway_breaker_skips_total", "Requests that skipped a provider because its breaker was open", ["provider"])
