# Tomato AI Platform — Architecture

## 1. Problem
Every product team integrating LLMs re-solves the same plumbing: vendor keys in
many services, no rate limits, no cost visibility, hard failures when a
provider is down, and a rewrite when switching models. Tomato AI Platform is a
single gateway that owns that plumbing behind an OpenAI-compatible API.

## 2. System overview

```
            ┌──────────────────────── Tomato AI Platform ────────────────────────┐
 Clients ──▶│ HTTP server (ThreadingHTTPServer)                                  │
 (apps,     │   └─ Gateway.handle()  ← transport-independent core, unit-tested   │
  SDKs,     │        ├─ AuthN: Bearer/X-Api-Key, hmac.compare_digest             │
  curl)     │        ├─ Rate limit: per-key token bucket  → 429 + retry_after    │
            │        ├─ Validation: model, messages, temperature, body size      │
            │        ├─ Cache: TTL+LRU (temperature=0 only)                      │
            │        ├─ Router ──▶ OpenAI-compatible upstream (env-configured)   │
            │        │          └─▶ Mock provider (offline / fallback)           │
            │        └─ Accounting: tokens, est. cost, latency, metrics          │
            └────────────────────────────────────────────────────────────────────┘
```

## 3. Components
| Component | File | Responsibility |
|---|---|---|
| Gateway core | `gateway/app.py` | Routing, auth, validation, usage/cost, metrics, HTTP adapter |
| Providers | `gateway/providers.py` | Model catalogue/pricing; deterministic mock; upstream client (urllib, timeout, typed `ProviderError`) |
| Rate limiter | `gateway/ratelimit.py` | Thread-safe per-key token bucket with refill |
| Cache | `gateway/cache.py` | SHA-256 keyed TTL + LRU store, hit/miss counters |
| Config | `gateway/config.py` | All settings from environment; safe dev defaults |

The core (`Gateway.handle(method, path, headers, body) -> (status, dict)`) is
deliberately transport-independent: tests call it directly with no sockets,
and it could be mounted behind FastAPI/WSGI/a serverless adapter unchanged.

## 4. Request lifecycle (chat)
1. `POST /v1/chat/completions` arrives; body size checked against cap.
2. API key verified in constant time; only a SHA-256 fingerprint is kept for
   rate-limit bucketing — raw keys never logged or stored.
3. Token bucket for that key: empty → `429` with `retry_after_seconds`.
4. Payload validated (known model, message roles/content, temperature 0–2).
5. `temperature=0` requests check the cache first (deterministic ⇒ safe).
6. Router calls the configured upstream; on `ProviderError` it increments
   `upstream_errors_total` and, if enabled, falls back to the mock provider so
   clients degrade gracefully instead of failing.
7. Response is OpenAI-shaped plus a `tomato` block: provider used, cache hit,
   estimated cost (tokens × catalogue price), and latency.

## 5. Key design decisions & trade-offs
- **Stdlib only.** No pip install, no supply-chain surface, instant review and
  CI. Trade-off: no async/streaming yet; `ThreadingHTTPServer` is fine for a
  gateway demo and small deployments, and the core is framework-portable.
- **OpenAI-compatible surface.** Zero client migration cost; any
  OpenAI-compatible upstream (OpenAI, vLLM, Ollama, LiteLLM…) plugs in via two
  env vars. Trade-off: provider-specific features need translation later.
- **Mock provider as a first-class citizen.** Deterministic offline answers
  make demos, tests and CI hermetic, and double as the failure fallback.
- **Cache only deterministic requests.** Caching sampled (`temperature>0`)
  output would silently change model behaviour; restricted to `temperature=0`.
- **In-memory state.** Rate-limit buckets, cache and metrics are per-process:
  simplest correct thing for one instance. See §7 for the shared-state path.

## 6. Security
Constant-time key comparison · keys only via env · body-size cap · structured
errors that don't leak internals · upstream timeouts · no secret logging.
Production adds TLS termination and key rotation at the edge.

## 7. Scaling path
1. **Horizontal:** run N stateless gateway replicas behind a load balancer;
   move rate-limit/cache/metrics to Redis (same interfaces, shared state).
2. **Streaming:** SSE pass-through for token streaming from upstream.
3. **Multi-provider routing:** per-model provider table, weighted/canary
   routing, circuit breakers per provider.
4. **Tenancy & billing:** per-key quotas, usage export to a billing pipeline,
   admin API/UI for key lifecycle.
5. **Guardrails:** PII redaction, prompt-injection screening, output filters
   as gateway middleware — enforced once for every client.

## 8. Observability
`/health` (liveness, provider mode, uptime), `/metrics` (per-route request
counts, tokens, cache hits/misses, rate-limit and upstream-error totals),
`X-Request-Id` response header for log correlation.

## 9. Testing
`tests/test_gateway.py` — 9 hermetic unit tests (auth, models, chat shape +
usage, validation, deterministic caching, rate limiting, embeddings, error
paths). No network, no keys: `python3 -m unittest discover -s tests -v`.
