"""Tomato AI Platform — API gateway.

OpenAI-compatible surface (chat + embeddings + models) with API-key auth,
per-key rate limiting, response caching, upstream routing with mock fallback,
usage/cost accounting and Prometheus-style metrics. Stdlib only: runs anywhere.
"""
from __future__ import annotations
import hashlib, hmac, json, time, uuid
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from .cache import ResponseCache
from .config import Config
from .providers import MODELS, MockProvider, OpenAICompatibleProvider, ProviderError
from .ratelimit import RateLimiter

def _err(status: int, message: str, code: str) -> tuple[int, dict]:
    return status, {"error": {"message": message, "type": code, "code": code}}

class Gateway:
    """Transport-independent core; unit-tested directly, served over HTTP below."""
    def __init__(self, config: Config | None = None):
        self.config = config or Config.from_env()
        self.mock = MockProvider()
        self.upstream = (OpenAICompatibleProvider(self.config.upstream_base_url,
                          self.config.upstream_api_key, self.config.upstream_timeout_seconds)
                         if self.config.upstream_base_url else None)
        self.limiter = RateLimiter(self.config.rate_limit_per_minute)
        self.cache = ResponseCache(self.config.cache_ttl_seconds, self.config.cache_max_entries)
        self.metrics: Counter = Counter()
        self.started_at = time.time()

    # -- auth -------------------------------------------------------------
    def _authenticate(self, headers: dict) -> str | None:
        auth = headers.get("authorization", "")
        key = auth[7:].strip() if auth.lower().startswith("bearer ") else headers.get("x-api-key", "")
        for valid in self.config.api_keys:
            if key and hmac.compare_digest(key, valid):
                return hashlib.sha256(key.encode()).hexdigest()[:12]  # never log/store raw key
        return None

    # -- routing ----------------------------------------------------------
    def handle(self, method: str, path: str, headers: dict, body: bytes) -> tuple[int, dict]:
        headers = {k.lower(): v for k, v in headers.items()}
        path = path.split("?", 1)[0].rstrip("/") or "/"
        self.metrics[f"requests_total{{method=\"{method}\",path=\"{path}\"}}"] += 1
        if method == "GET" and path in ("/", "/health"):
            return 200, {"service": "tomato-ai-platform", "status": "ok",
                         "uptime_seconds": round(time.time() - self.started_at, 1),
                         "provider": "upstream+mock-fallback" if self.upstream else "mock"}
        if method == "GET" and path == "/metrics":
            return 200, {"metrics": dict(self.metrics),
                         "cache": {"hits": self.cache.hits, "misses": self.cache.misses}}
        key_id = self._authenticate(headers)
        if key_id is None:
            return _err(401, "Missing or invalid API key. Use 'Authorization: Bearer <key>'.", "unauthorized")
        allowed, retry_after = self.limiter.allow(key_id)
        if not allowed:
            self.metrics["rate_limited_total"] += 1
            status, payload = _err(429, "Rate limit exceeded.", "rate_limited")
            payload["retry_after_seconds"] = retry_after
            return status, payload
        if method == "GET" and path == "/v1/models":
            return 200, {"object": "list", "data": [
                {"id": name, "object": "model", **meta} for name, meta in MODELS.items()]}
        if method == "POST" and path in ("/v1/chat/completions", "/v1/embeddings"):
            if len(body) > self.config.max_body_bytes:
                return _err(413, "Request body too large.", "payload_too_large")
            try:
                data = json.loads(body or b"{}")
            except json.JSONDecodeError:
                return _err(400, "Body must be valid JSON.", "invalid_json")
            return (self._chat(data) if path.endswith("completions") else self._embed(data))
        return _err(404, f"No route for {method} {path}.", "not_found")

    # -- endpoints --------------------------------------------------------
    def _provider_chat(self, model, messages, temperature):
        if self.upstream:
            try:
                return self.upstream.chat(model, messages, temperature)
            except ProviderError:
                self.metrics["upstream_errors_total"] += 1
                if not self.config.fallback_to_mock:
                    raise
        return self.mock.chat(model, messages, temperature)

    def _chat(self, data: dict) -> tuple[int, dict]:
        model = data.get("model", "tomato-1")
        messages = data.get("messages")
        temperature = data.get("temperature", 0.7)
        if model not in MODELS or model == "tomato-embed":
            return _err(400, f"Unknown chat model '{model}'. See GET /v1/models.", "unknown_model")
        if not isinstance(messages, list) or not messages or \
           any(not isinstance(m, dict) or m.get("role") not in ("system", "user", "assistant")
               or not isinstance(m.get("content"), str) for m in messages):
            return _err(400, "'messages' must be a non-empty list of {role, content}.", "invalid_messages")
        if not isinstance(temperature, (int, float)) or not 0 <= temperature <= 2:
            return _err(400, "'temperature' must be between 0 and 2.", "invalid_temperature")
        cache_key = ResponseCache.key(model, messages, float(temperature))
        cached = self.cache.get(cache_key) if temperature == 0 else None
        started = time.time()
        try:
            result = cached or self._provider_chat(model, messages, float(temperature))
        except ProviderError as exc:
            return _err(502, str(exc), "upstream_error")
        if temperature == 0 and not cached:
            self.cache.put(cache_key, result)
        total = result["prompt_tokens"] + result["completion_tokens"]
        cost = round(total / 1000 * MODELS[model]["price_per_1k_tokens_usd"], 8)
        self.metrics["chat_requests_total"] += 1
        self.metrics["tokens_total"] += total
        return 200, {
            "id": f"chatcmpl-{uuid.uuid4().hex[:24]}", "object": "chat.completion",
            "created": int(time.time()), "model": model,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": result["content"]}}],
            "usage": {"prompt_tokens": result["prompt_tokens"],
                      "completion_tokens": result["completion_tokens"], "total_tokens": total},
            "tomato": {"provider": result["provider"], "cached": bool(cached),
                       "estimated_cost_usd": cost,
                       "latency_ms": round((time.time() - started) * 1000, 1)},
        }

    def _embed(self, data: dict) -> tuple[int, dict]:
        model, text = data.get("model", "tomato-embed"), data.get("input")
        if model not in MODELS:
            return _err(400, f"Unknown model '{model}'.", "unknown_model")
        if not isinstance(text, str) or not text.strip():
            return _err(400, "'input' must be a non-empty string.", "invalid_input")
        try:
            result = (self.upstream.embed(model, text) if self.upstream else self.mock.embed(model, text))
        except ProviderError as exc:
            if not self.config.fallback_to_mock:
                return _err(502, str(exc), "upstream_error")
            result = self.mock.embed(model, text)
        return 200, {"object": "list", "model": model,
                     "data": [{"object": "embedding", "index": 0, "embedding": result["embedding"]}],
                     "usage": {"prompt_tokens": result["prompt_tokens"],
                               "total_tokens": result["prompt_tokens"]},
                     "tomato": {"provider": result["provider"]}}

def serve(config: Config | None = None) -> None:
    gateway = Gateway(config)
    class Handler(BaseHTTPRequestHandler):
        def _dispatch(self, method: str):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            status, payload = gateway.handle(method, self.path, dict(self.headers), body)
            raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Request-Id", uuid.uuid4().hex)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers(); self.wfile.write(raw)
        def do_GET(self): self._dispatch("GET")
        def do_POST(self): self._dispatch("POST")
        def log_message(self, fmt, *args):  # structured-ish, no secrets
            print(f"{self.address_string()} {fmt % args}", flush=True)
    server = ThreadingHTTPServer((gateway.config.host, gateway.config.port), Handler)
    print(f"🍅 Tomato AI Platform listening on http://{gateway.config.host}:{gateway.config.port}", flush=True)
    server.serve_forever()
