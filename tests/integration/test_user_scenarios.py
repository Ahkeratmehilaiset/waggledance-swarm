"""User scenario tests — UI-driven integration coverage (stub mode).

Simulates real user paths through the API using TestClient:
chat routing, caching, memory round-trip, language detection,
authentication, and error handling.

All tests run in stub mode (no Ollama, no ChromaDB).
"""

import unittest

from starlette.testclient import TestClient

from waggledance.adapters.config.settings_loader import WaggleSettings
from waggledance.bootstrap.container import Container


class _BaseScenario(unittest.TestCase):
    """Shared stub-mode TestClient — created once for the entire module."""

    _container = None
    _client = None
    _api_key = None

    @classmethod
    def setUpClass(cls):
        if _BaseScenario._container is None:
            settings = WaggleSettings.from_env()
            _BaseScenario._container = Container(settings=settings, stub=True)
            _BaseScenario._app = _BaseScenario._container.build_app()
            _BaseScenario._client = TestClient(
                _BaseScenario._app, raise_server_exceptions=False
            )
            _BaseScenario._api_key = settings.api_key
        cls.container = _BaseScenario._container
        cls.client = _BaseScenario._client
        cls.api_key = _BaseScenario._api_key

    def _auth(self):
        return {"Authorization": f"Bearer {self.api_key}"}

    def _chat(self, query, **kwargs):
        payload = {"query": query, **kwargs}
        return self.client.post("/api/chat", json=payload, headers=self._auth())


# ── 1. Chat Routing ──────────────────────────────────────────────


class TestChatRouting(_BaseScenario):
    """Routing paths through the chat endpoint."""

    def test_time_query_routes_to_llm(self):
        """Time keyword → llm route, stub returns time-aware response."""
        resp = self._chat("Paljonko kello on?")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["source"], "llm")
        # Stub LLM detects time keywords and returns canned time response
        self.assertIn("time", data["response"].lower())

    def test_system_query_routes_to_llm(self):
        """System keyword → llm route with high confidence (0.8).

        Query uses 'status' without trailing punctuation so it matches
        SYSTEM_KEYWORDS. Confidence 0.8 prevents round table escalation.
        """
        resp = self._chat("What is the system status")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["source"], "llm")
        self.assertGreater(data["confidence"], 0.0)

    def test_default_query_routes_to_llm(self):
        """Generic query → llm default route, confidence >= 0.5.

        Query must be < 20 chars to avoid escalation to round table
        (queries ≥ 20 chars with confidence < 0.7 trigger escalation).
        """
        resp = self._chat("Kerro mehistä")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["source"], "llm")
        self.assertGreaterEqual(data["confidence"], 0.5)

    def test_response_has_all_fields(self):
        """Chat response contains all expected fields."""
        resp = self._chat("Hello")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        for field in ("response", "source", "confidence", "latency_ms", "cached", "language"):
            self.assertIn(field, data, f"Missing field: {field}")


# ── 2. Cache Scenarios ───────────────────────────────────────────


class TestCacheScenarios(_BaseScenario):
    """HotCache behaviour — fail-closed unbound HTTP bypass + trusted context caching.

    HTTP /api/chat currently carries no server-verified authorization_scope or
    source_revision, so ChatService fails closed by bypassing HotCache on raw
    HTTP calls. Positive warm-hit and normalization coverage uses an isolated
    trusted ChatRequest context directly against the container's ChatService.
    """

    def test_repeated_time_query_auto_cached(self):
        """Unbound HTTP bypasses cache; isolated trusted context auto-caches on 3rd call."""
        import asyncio
        from waggledance.application.dto.chat_dto import ChatRequest

        q = "Paljonko kello on nyt?"
        # 1. Actual unbound HTTP path must fail closed (bypass hot cache)
        for _ in range(3):
            http_resp = self._chat(q)
            self.assertEqual(http_resp.status_code, 200)
            self.assertFalse(http_resp.json()["cached"])
            self.assertEqual(http_resp.json()["source"], "llm")

        # 2. Isolated trusted context warms on calls 1-2 and hits on call 3
        svc = self.container.chat_service
        trusted_req = ChatRequest(
            query=q,
            profile="HOME",
            authorization_scope="scope:home",
            source_revision="rev-1",
        )

        async def _run_trusted():
            r1 = await svc.handle(trusted_req)
            r2 = await svc.handle(trusted_req)
            r3 = await svc.handle(trusted_req)
            return r1, r2, r3

        r1, r2, r3 = asyncio.run(_run_trusted())
        self.assertFalse(r1.cached)
        self.assertFalse(r2.cached)
        self.assertTrue(r3.cached)
        self.assertEqual(r3.source, "hotcache")

        # 3. Unbound HTTP for the exact same query still bypasses the warmed entry
        http_after = self._chat(q)
        self.assertEqual(http_after.status_code, 200)
        self.assertFalse(http_after.json()["cached"])
        self.assertEqual(http_after.json()["source"], "llm")

    def test_different_queries_no_cache(self):
        """Two distinct queries → neither is cached."""
        r1 = self._chat("Unique query alpha 12345")
        r2 = self._chat("Unique query beta 67890")
        self.assertFalse(r1.json()["cached"])
        self.assertFalse(r2.json()["cached"])

    def test_cache_key_normalization_and_case_sensitivity(self):
        """Trusted keys normalize whitespace/profile case, preserve query case, and isolate unbound HTTP."""
        import asyncio
        from waggledance.application.dto.chat_dto import ChatRequest

        svc = self.container.chat_service
        q_lower = "what is the time right now?"
        q_padded = "  what is the time right now?  "
        q_mixed = "What Is The Time Right Now?"

        async def _run():
            req_base = ChatRequest(
                query=q_lower,
                profile="HOME",
                authorization_scope="scope:home",
                source_revision="rev-norm-1",
            )
            await svc.handle(req_base)  # freq=1
            await svc.handle(req_base)  # freq=2 → cached

            # Normalized whitespace + profile casing hits the same verified entry
            req_norm = ChatRequest(
                query=q_padded,
                profile="home",
                authorization_scope="scope:home",
                source_revision="rev-norm-1",
            )
            hit_norm = await svc.handle(req_norm)

            # Query casing is preserved (e.g. mA vs MA) → distinct key, no cross-hit
            req_mixed = ChatRequest(
                query=q_mixed,
                profile="HOME",
                authorization_scope="scope:home",
                source_revision="rev-norm-1",
            )
            miss_mixed = await svc.handle(req_mixed)
            return hit_norm, miss_mixed

        hit_norm, miss_mixed = asyncio.run(_run())
        self.assertTrue(hit_norm.cached)
        self.assertEqual(hit_norm.source, "hotcache")
        self.assertFalse(miss_mixed.cached)

        # Unbound HTTP still bypasses even after trusted cache warm
        resp_http = self._chat(q_lower)
        self.assertEqual(resp_http.status_code, 200)
        self.assertFalse(resp_http.json()["cached"])
        self.assertEqual(resp_http.json()["source"], "llm")


# ── 3. Memory Round-trip ─────────────────────────────────────────


class TestMemoryRoundtrip(_BaseScenario):
    """Ingest → search round-trip via /api/memory endpoints."""

    def test_ingest_returns_stored(self):
        """POST /api/memory/ingest returns id and status=stored."""
        resp = self.client.post(
            "/api/memory/ingest",
            json={"content": "Varroa-kynnys on 3 prosenttia"},
            headers=self._auth(),
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "stored")
        self.assertIn("id", data)

    def test_search_finds_ingested(self):
        """Ingest + search with matching term finds the record."""
        self.client.post(
            "/api/memory/ingest",
            json={"content": "Hunajasato oli 25 kiloa per pesä"},
            headers=self._auth(),
        )
        resp = self.client.post(
            "/api/memory/search",
            json={"query": "hunajasato kiloa"},
            headers=self._auth(),
        )
        self.assertEqual(resp.status_code, 200)
        results = resp.json()["results"]
        self.assertTrue(len(results) > 0)
        contents = [r["content"] for r in results]
        self.assertTrue(
            any("hunajasato" in c.lower() for c in contents),
            f"Expected 'hunajasato' in results, got: {contents}",
        )

    def test_search_nonexistent_returns_empty(self):
        """Search for nonsense term returns empty results."""
        resp = self.client.post(
            "/api/memory/search",
            json={"query": "xyznonexistent999"},
            headers=self._auth(),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["results"], [])


# ── 4. Language Detection ────────────────────────────────────────


class TestLanguageDetection(_BaseScenario):
    """Language auto-detection based on FI_CHARS and explicit hints."""

    def test_finnish_detected(self):
        """Query with ä/ö → language=fi."""
        resp = self._chat("Miten hoidetaan varroa-häätö?")
        self.assertEqual(resp.json()["language"], "fi")

    def test_english_detected(self):
        """ASCII-only query → language=en."""
        resp = self._chat("How do I treat varroa mites?")
        self.assertEqual(resp.json()["language"], "en")

    def test_explicit_language_hint(self):
        """Explicit language hint overrides auto-detection."""
        resp = self._chat("hello", language="fi")
        self.assertEqual(resp.json()["language"], "fi")


# ── 5. Auth Scenarios ────────────────────────────────────────────


class TestAuthScenarios(_BaseScenario):
    """Authentication enforcement on protected and public paths."""

    def test_chat_without_token_returns_401(self):
        """POST /api/chat without Authorization → 401."""
        resp = self.client.post("/api/chat", json={"query": "test"})
        self.assertEqual(resp.status_code, 401)

    def test_chat_with_wrong_token_returns_401(self):
        """POST /api/chat with invalid token → 401."""
        resp = self.client.post(
            "/api/chat",
            json={"query": "test"},
            headers={"Authorization": "Bearer wrong-token-12345"},
        )
        self.assertEqual(resp.status_code, 401)

    def test_health_works_without_token(self):
        """GET /health is public — no auth required."""
        resp = self.client.get("/health")
        self.assertEqual(resp.status_code, 200)

    def test_memory_without_token_returns_401(self):
        """POST /api/memory/ingest without auth → 401."""
        resp = self.client.post(
            "/api/memory/ingest",
            json={"content": "secret data"},
        )
        self.assertEqual(resp.status_code, 401)


# ── 6. Error Handling ────────────────────────────────────────────


class TestErrorHandling(_BaseScenario):
    """Graceful error handling for malformed or incomplete requests."""

    def test_empty_query_handled(self):
        """Empty query string should not cause 500."""
        resp = self._chat("")
        self.assertIn(resp.status_code, (200, 422))

    def test_missing_query_field(self):
        """POST /api/chat with no query field → 422."""
        resp = self.client.post(
            "/api/chat",
            json={},
            headers=self._auth(),
        )
        self.assertEqual(resp.status_code, 422)

    def test_malformed_json(self):
        """POST /api/chat with invalid JSON body → 422."""
        resp = self.client.post(
            "/api/chat",
            content="not json at all",
            headers={**self._auth(), "Content-Type": "application/json"},
        )
        self.assertEqual(resp.status_code, 422)

    def test_memory_ingest_missing_content(self):
        """POST /api/memory/ingest with no content field → 422."""
        resp = self.client.post(
            "/api/memory/ingest",
            json={},
            headers=self._auth(),
        )
        self.assertEqual(resp.status_code, 422)


if __name__ == "__main__":
    unittest.main()
