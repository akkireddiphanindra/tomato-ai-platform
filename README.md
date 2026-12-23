# 🍅 Tomato AI Platform

An OpenAI-compatible **AI API gateway** — one endpoint, one API key, many models.
Built for the AccioJob India AI Open project round. Zero external dependencies
(Python 3.10+ standard library only), so it runs anywhere in seconds and is easy
to audit line by line.

## Why a gateway?

Apps should not hard-code a model vendor, scatter API keys, or re-implement
rate limits and cost tracking in every service. Tomato sits in front of model
providers and gives every client:

- **One OpenAI-compatible API** — existing OpenAI SDK code works by changing
  only `base_url` and the key.
- **API-key auth** (constant-time comparison; raw keys are never logged/stored).
- **Per-key rate limiting** (token bucket, `429` + `retry_after_seconds`).
- **Provider routing with fallback** — route to any OpenAI-compatible upstream
  (OpenAI, vLLM, Ollama, Azure gateway…); if it fails, fall back to the
  built-in offline provider instead of returning errors to users.
- **Response caching** for deterministic (`temperature=0`) requests (TTL + LRU).
- **Usage & cost accounting** on every response (`usage`, `estimated_cost_usd`).
- **Observability** — `/health`, `/metrics`, `X-Request-Id` on every response.
- **Offline demo mode** — with no upstream configured, a deterministic mock
  provider answers, so reviewers can run and test everything with no keys.

## Quick start

```bash
cd tomato-ai-platform
python3 -m gateway            # http://0.0.0.0:8080  (dev key: tomato-dev-key)
```

```bash
curl localhost:8080/health

curl localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer tomato-dev-key" -H "Content-Type: application/json" \
  -d '{"model":"tomato-1","messages":[{"role":"user","content":"Explain RAG in one line"}]}'

curl localhost:8080/v1/models -H "Authorization: Bearer tomato-dev-key"
curl localhost:8080/v1/embeddings -H "Authorization: Bearer tomato-dev-key" \
  -H "Content-Type: application/json" -d '{"input":"tomato"}'
```

Or with Docker: `docker compose up --build`

## Use a real model

```bash
export TOMATO_API_KEYS="key-for-team-a,key-for-team-b"   # keys you issue to clients
export TOMATO_UPSTREAM_BASE_URL="https://api.openai.com/v1"
export TOMATO_UPSTREAM_API_KEY="sk-..."                  # never commit this
python3 -m gateway
```

See [`.env.example`](.env.example) for all settings.

## API

| Method | Path | Auth | Description |
|---|---|---|---|
| GET | `/health` | – | Liveness + active provider |
| GET | `/metrics` | – | Request/token/cache counters |
| GET | `/v1/models` | ✅ | Models, context windows, prices |
| POST | `/v1/chat/completions` | ✅ | OpenAI-shaped chat completion |
| POST | `/v1/embeddings` | ✅ | Text embedding vector |

Full reference with examples and error codes: [`docs/API.md`](docs/API.md).
Design, data flow, scaling path and trade-offs: [`ARCHITECTURE.md`](ARCHITECTURE.md).

## Tests

```bash
python3 -m unittest discover -s tests -v   # 9 tests, no network, no keys
```

## Project layout

```
tomato-ai-platform/
├── gateway/
│   ├── app.py         # routing, auth, validation, usage/cost, HTTP server
│   ├── providers.py   # mock provider + OpenAI-compatible upstream client
│   ├── ratelimit.py   # per-key token bucket
│   ├── cache.py       # TTL + LRU response cache
│   └── config.py      # env-driven configuration
├── tests/test_gateway.py
├── docs/API.md
├── examples/curl.sh
├── ARCHITECTURE.md
├── Dockerfile / docker-compose.yml / Makefile / pyproject.toml
└── .env.example
```

## Security notes

- Set real `TOMATO_API_KEYS` outside local dev; the default key is for demos only.
- Upstream keys live only in environment variables — never in code or git.
- Request bodies are size-capped; malformed input returns structured `400`s.
- Put TLS termination (reverse proxy / load balancer) in front for production.

## Roadmap

Streaming (SSE) responses · per-key quotas & billing export · Redis-backed
shared rate-limit/cache for multi-instance deploys · prompt guardrails/PII
redaction · admin UI for key management. See ARCHITECTURE.md § Scaling.
