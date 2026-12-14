"""User scenario tests — UI-driven integration coverage (stub mode).

Simulates real user paths through the API using TestClient:
chat routing, caching, memory round-trip, language detection,
authentication, and error handling.

All tests run in stub mode (no Ollama, no ChromaDB).
"""

import asyncio
import contextlib
import unittest

from starlette.testclient import TestClient

from waggledance.adapters.config.settings_loader import WaggleSettings
from waggledance.application.dto.chat_dto import ChatRequest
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
    """HotCache behaviour: unverified HTTP bypass + trusted-context caching.

    HTTP /api/chat carries no service-verified cache context and the stub
    container wires no ``cache_context_resolver``, so every HTTP call bypasses
    the HotCache. Positive warm-hit coverage installs a synthetic trusted
    resolver on the shared container's ChatService for one test (restored
    afterwards) and sends requests whose hints match it exactly.

    Difference from the v2 base: the old key was ``query.strip().lower()``,
    so padded or case-variant queries shared an entry. Keys now preserve the
    query text exactly (no case folding, no stripping) and the profile hint
    must equal the trusted profile, so those variants are separate misses.
    """

    @contextlib.contextmanager
    def _trusted_cache(self, revision):
        svc = self.container.chat_service
        context = {
            "profile": "HOME",
            "authorization_scope": "scope:home",
            "source_revision": revision,
            "user_id": "user-1",
        }
        previous = svc._cache_context_resolver
        svc._cache_context_resolver = lambda _req: dict(context)
        try:
            yield svc, context
        finally:
            svc._cache_context_resolver = previous

    def _assert_http_bypass(self, query):
        resp = self._chat(query)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["cached"])
        self.assertEqual(resp.json()["source"], "llm")

    def test_repeated_time_query_auto_cached(self):
        """Unverified HTTP bypasses cache; a trusted context auto-caches on the 3rd call."""
        q = "Paljonko kello on nyt?"
        # 1. The unverified HTTP path never reads or writes the hot cache.
        for _ in range(3):
            self._assert_http_bypass(q)

        # 2. Trusted context warms on calls 1-2 and hits on call 3.
        with self._trusted_cache("rev-time-1") as (svc, context):
            trusted_req = ChatRequest(query=q, **context)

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
            # A hit keeps the original confidence (never upgraded to 1.0).
            self.assertEqual(r3.confidence, r2.confidence)
            self.assertLess(r3.confidence, 1.0)

            # 3. HTTP for the same query still bypasses the warmed entry,
            # even while a resolver is installed (its request has no hints).
            self._assert_http_bypass(q)

    def test_different_queries_no_cache(self):
        """Two distinct queries → neither is cached."""
        r1 = self._chat("Unique query alpha 12345")
        r2 = self._chat("Unique query beta 67890")
        self.assertFalse(r1.json()["cached"])
        self.assertFalse(r2.json()["cached"])

    def test_cache_key_preserves_case_padding_and_profile(self):
        """Exact trusted key: padded, upper-case and profile-case variants miss."""
        q_lower = "what is the time right now?"
        with self._trusted_cache("rev-norm-1") as (svc, context):

            async def _run():
                req_base = ChatRequest(query=q_lower, **context)
                await svc.handle(req_base)  # freq=1
                await svc.handle(req_base)  # freq=2 → cached
                hit = await svc.handle(req_base)

                padded_upper = await svc.handle(ChatRequest(
                    query="  WHAT IS THE TIME RIGHT NOW?  ", **context
                ))
                mixed = await svc.handle(ChatRequest(
                    query="What Is The Time Right Now?", **context
                ))
                profile_case = await svc.handle(ChatRequest(
                    query=q_lower, **{**context, "profile": "home"}
                ))
                return hit, padded_upper, mixed, profile_case

            hit, padded_upper, mixed, profile_case = asyncio.run(_run())
            self.assertTrue(hit.cached)
            self.assertEqual(hit.source, "hotcache")
            self.assertFalse(padded_upper.cached)
            self.assertFalse(mixed.cached)
            self.assertFalse(profile_case.cached)

            # Unverified HTTP still bypasses after the trusted warm-up.
            self._assert_http_bypass(q_lower)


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
