import http from 'k6/http';
import { check, sleep } from 'k6';
import { Trend, Counter } from 'k6/metrics';

const BASE = __ENV.BASE_URL || 'http://localhost:8000';
const KEY = __ENV.API_KEY;
const STRICT_KEY = __ENV.STRICT_KEY;
const UPSTREAM_SAMPLES = parseInt(__ENV.UPSTREAM_SAMPLES || '5');
const URL = BASE + '/v1/chat/completions';
const BODY = JSON.stringify({ messages: [{ role: 'user', content: 'Say hi in 5 words' }] });

const ttfbHit = new Trend('ttfb_cache_hit', true);
const ttfbUpstream = new Trend('ttfb_upstream', true);
const limited = new Counter('rate_limited_429');

function headers(key, extra) {
  return Object.assign(
    { 'Content-Type': 'application/json', Authorization: 'Bearer ' + key },
    extra || {}
  );
}

export const options = {
  summaryTrendStats: ['avg', 'med', 'p(90)', 'p(95)', 'max'],
  scenarios: {
    cache_hits: {
      executor: 'ramping-vus',
      exec: 'cacheHits',
      startVUs: 1,
      stages: [
        { duration: '10s', target: 5 },
        { duration: '20s', target: 20 },
        { duration: '10s', target: 0 },
      ],
    },
    rate_limit: {
      executor: 'per-vu-iterations',
      exec: 'rateLimit',
      vus: 1,
      iterations: 20,
      maxDuration: '30s',
      startTime: '45s',
    },
    upstream: {
      executor: 'per-vu-iterations',
      exec: 'upstream',
      vus: 1,
      iterations: UPSTREAM_SAMPLES,
      maxDuration: '120s',
      startTime: '80s',
    },
  },
  thresholds: {
    'http_req_failed{scenario:cache_hits}': ['rate<0.01'],
    'checks{scenario:cache_hits}': ['rate>0.99'],
    ttfb_cache_hit: ['p(95)<500'],
    rate_limited_429: ['count>0'],
  },
};

export function setup() {
  if (!KEY || !STRICT_KEY) {
    throw new Error('Set API_KEY and STRICT_KEY env vars');
  }
  const res = http.post(URL, BODY, { headers: headers(KEY) });
  if (res.status !== 200) {
    throw new Error('Warm-up failed: HTTP ' + res.status);
  }
}

export function cacheHits() {
  const res = http.post(URL, BODY, {
    headers: headers(KEY),
    responseCallback: http.expectedStatuses(200),
  });
  const ok = check(res, {
    'status 200': (r) => r.status === 200,
    'served from cache': (r) => r.headers['X-Cache'] === 'HIT',
  });
  if (ok) ttfbHit.add(res.timings.waiting);
  sleep(0.2);
}

export function rateLimit() {
  const res = http.post(URL, BODY, {
    headers: headers(STRICT_KEY),
    responseCallback: http.expectedStatuses(200, 429),
  });
  if (res.status === 429) {
    limited.add(1);
    check(res, { '429 has Retry-After': (r) => r.headers['Retry-After'] !== undefined });
  } else {
    check(res, { 'allowed request is 200': (r) => r.status === 200 });
  }
}

export function upstream() {
  const res = http.post(URL, BODY, {
    headers: headers(KEY, { 'Cache-Control': 'no-cache' }),
    responseCallback: http.expectedStatuses(200),
    timeout: '60s',
  });
  const ok = check(res, {
    'status 200': (r) => r.status === 200,
    'cache bypassed': (r) => r.headers['X-Cache'] === 'BYPASS',
  });
  if (ok) ttfbUpstream.add(res.timings.waiting);
  sleep(2);
}