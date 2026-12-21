"""Tests for ChatService — hot cache, routing, escalation."""

import asyncio
import json
import math
import re
import threading

import pytest
from unittest.mock import AsyncMock, MagicMock

from waggledance.application.dto.chat_dto import ChatRequest, ChatResult
from waggledance.application.services.chat_service import ChatService
from waggledance.application.services.hybrid_retrieval_service import HybridHit, HybridTraceResult
from waggledance.core.domain.agent import AgentResult
from waggledance.core.orchestration.routing_policy import select_route
from waggledance.core.magma.chat_served_receipt import build_chat_served_summary
from waggledance.core.storage.control_plane import ControlPlaneDB


_UNSET = object()


class _TrustedCacheContext:
    """Synthetic service-owned cache context (stands in for a trust store).

    ``__call__`` is the ``cache_context_resolver``: it returns a fresh copy of
    the current trusted context, or ``override`` when a test sets one.
    ``request`` builds a ChatRequest whose hints match the context exactly.
    """

    def __init__(self, events=None, **context):
        self.context = {
            "profile": "HOME",
            "authorization_scope": "scope:home",
            "source_revision": "rev-1",
            "user_id": "user-1",
            **context,
        }
        self.events = events if events is not None else []
        self.override = _UNSET

    def __call__(self, req):
        self.events.append("resolve")
        if self.override is not _UNSET:
            return self.override
        return dict(self.context)

    def request(self, query, **hints):
        fields = {"language": "en", **self.context, **hints}
        return ChatRequest(query=query, **fields)


def _cache_value(svc, req, response, confidence=0.9):
    """Hot-cache value in the service's own format for ``req``."""
    entry = svc.hot_cache_entry(
        req, response, confidence=confidence, origin_source="llm", route_type="llm"
    )
    assert entry is not None
    return entry[1]


@pytest.fixture
def trusted_cache_context():
    return _TrustedCacheContext()


@pytest.fixture
def chat_service(
    mock_orchestrator, mock_memory_service, mock_hot_cache, mock_config, trusted_cache_context
):
    return ChatService(
        orchestrator=mock_orchestrator,
        memory_service=mock_memory_service,
        hot_cache=mock_hot_cache,
        routing_policy_fn=select_route,
        config=mock_config,
        cache_context_resolver=trusted_cache_context,
    )


class _RecordingChatServedEmitter:
    def __init__(
        self,
        *,
        enabled=True,
        record_pending_result=True,
        pending_error: Exception | None = None,
        schedule_error: Exception | None = None,
    ):
        self.enabled = enabled
        self.record_pending_result = record_pending_result
        self.pending_error = pending_error
        self.schedule_error = schedule_error
        self.pending = []
        self.receipts = []

    def record_pending(self, served_id, **kwargs):
        self.pending.append((served_id, kwargs))
        if self.pending_error is not None:
            raise self.pending_error
        return self.record_pending_result

    def schedule_receipt(self, served_id, **kwargs):
        self.receipts.append((served_id, kwargs))
        if self.schedule_error is not None:
            raise self.schedule_error


def _assert_chat_served_emitted(
    emitter: _RecordingChatServedEmitter,
    *,
    query: str,
    route_type: str,
    source: str,
    cached: bool,
) -> None:
    assert len(emitter.pending) == 1
    assert len(emitter.receipts) == 1
    pending_id, pending_kwargs = emitter.pending[0]
    receipt_id, receipt_kwargs = emitter.receipts[0]
    assert pending_id == receipt_id
    assert pending_kwargs["route_type"] == route_type
    assert pending_kwargs["source"] == source
    assert pending_kwargs["query"] == query
    assert receipt_kwargs["query"] == query
    assert "query_digest" not in pending_kwargs
    assert "response" not in pending_kwargs
    assert receipt_kwargs["route_type"] == route_type
    assert receipt_kwargs["source"] == source
    assert receipt_kwargs["cached"] is cached
    assert receipt_kwargs["route_stage_trace"]


class TestChatService:
    def test_hot_cache_hit_returns_cached(
        self, chat_service, mock_hot_cache, trusted_cache_context
    ):
        async def _run():
            req = trusted_cache_context.request("What is varroa?")
            mock_hot_cache.get.return_value = _cache_value(chat_service, req, "Cached answer")
            result = await chat_service.handle(req)
            assert result.cached is True
            assert result.source == "hotcache"
            assert result.response == "Cached answer"
            assert result.confidence == 0.9
        asyncio.run(_run())

    def test_hot_cache_hit_includes_route_stage_trace(
        self, chat_service, mock_hot_cache, trusted_cache_context
    ):
        async def _run():
            raw_query = "What is varroa private-token-123?"
            req = trusted_cache_context.request(raw_query)
            mock_hot_cache.get.return_value = _cache_value(chat_service, req, "Cached answer")
            result = await chat_service.handle(req)

            assert [event["stage"] for event in result.route_stage_trace] == [
                "language_detection",
                "hot_cache",
            ]
            assert result.route_stage_trace[1]["hit"] is True
            assert result.route_stage_trace[1]["bypassed"] is False
            assert raw_query not in json.dumps(result.route_stage_trace)

        asyncio.run(_run())

    def test_cache_miss_calls_orchestrator(self, chat_service, mock_orchestrator):
        async def _run():
            req = ChatRequest(query="How to treat varroa?")
            result = await chat_service.handle(req)
            assert result.cached is False
            mock_orchestrator.handle_task.assert_called_once()
        asyncio.run(_run())

    def test_solver_hybrid_llm_path_includes_route_stage_trace(
        self,
        mock_orchestrator,
        mock_memory_service,
        mock_hot_cache,
        mock_config,
    ):
        async def _run():
            raw_query = "statistics summary for hive sensor readings private-token-123"
            hybrid = MagicMock()
            hybrid.enabled = True
            hybrid.is_authoritative = False
            hybrid.retrieve = AsyncMock(return_value=HybridTraceResult(
                retrieval_mode="hybrid:candidate",
                route_source="cell:math+global",
                answered_by_layer="llm",
                cell_id="math",
                llm_fallback=True,
            ))

            svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
                hybrid_retrieval=hybrid,
            )
            svc._hybrid_observer = MagicMock()
            svc._hybrid_observer.record_candidate = AsyncMock()

            result = await svc.handle(ChatRequest(query=raw_query))

            assert [event["stage"] for event in result.route_stage_trace] == [
                "language_detection",
                "hot_cache",
                "memory_context",
                "route_selection",
                "deterministic_solver",
                "hybrid_retrieval_8_cell",
                "orchestrator_llm_fallback",
            ]
            assert result.route_stage_trace[4]["intent"] == "stats"
            assert result.route_stage_trace[4]["answered"] is False
            assert result.route_stage_trace[5]["retrieval_mode"] == "hybrid:candidate"
            assert result.hybrid_trace["retrieval_mode"] == "hybrid:candidate"
            assert raw_query not in json.dumps(result.route_stage_trace)

        asyncio.run(_run())

    def test_authoritative_hybrid_answer_includes_route_stage_trace(
        self,
        mock_orchestrator,
        mock_memory_service,
        mock_hot_cache,
        mock_config,
    ):
        async def _run():
            raw_query = "statistics summary private-token-123"
            hybrid = MagicMock()
            hybrid.enabled = True
            hybrid.is_authoritative = True
            hybrid.retrieve = AsyncMock(return_value=HybridTraceResult(
                retrieval_mode="hybrid:authoritative",
                route_source="cell:math+global",
                answered_by_layer="local_faiss",
                hits=[
                    HybridHit(
                        "d1",
                        "authoritative stats evidence",
                        0.93,
                        "local_faiss",
                        "math",
                    ),
                ],
                cell_id="math",
            ))

            svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
                hybrid_retrieval=hybrid,
            )
            svc._hybrid_observer = MagicMock()
            svc._hybrid_observer.record_candidate = AsyncMock()

            result = await svc.handle(ChatRequest(query=raw_query))

            assert result.source == "local_faiss"
            assert [event["stage"] for event in result.route_stage_trace] == [
                "language_detection",
                "hot_cache",
                "memory_context",
                "route_selection",
                "deterministic_solver",
                "hybrid_retrieval_8_cell",
            ]
            assert result.route_stage_trace[-1]["answered"] is True
            assert raw_query not in json.dumps(result.route_stage_trace)

        asyncio.run(_run())

    def test_chat_served_emits_for_hotcache_return(
        self,
        mock_orchestrator,
        mock_memory_service,
        mock_hot_cache,
        mock_config,
    ):
        async def _run():
            emitter = _RecordingChatServedEmitter()
            trusted = _TrustedCacheContext()
            svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
                chat_served_emitter=emitter,
                cache_context_resolver=trusted,
            )
            req = trusted.request("What is varroa?")
            mock_hot_cache.get.return_value = _cache_value(svc, req, "Cached answer")

            result = await svc.handle(req)

            assert result.response == "Cached answer"
            _assert_chat_served_emitted(
                emitter,
                query="What is varroa?",
                route_type="hotcache",
                source="hotcache",
                cached=True,
            )

        asyncio.run(_run())

    def test_chat_served_emits_for_solver_return(
        self,
        mock_orchestrator,
        mock_memory_service,
        mock_hot_cache,
        mock_config,
    ):
        async def _run():
            emitter = _RecordingChatServedEmitter()
            svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
                chat_served_emitter=emitter,
            )

            result = await svc.handle(ChatRequest(query="what is 15% of 300"))

            assert result.source == "solver"
            _assert_chat_served_emitted(
                emitter,
                query="what is 15% of 300",
                route_type="solver",
                source="solver",
                cached=False,
            )

        asyncio.run(_run())

    def test_deterministic_solver_preempts_confident_micromodel(
        self,
        mock_orchestrator,
        mock_memory_service,
        mock_hot_cache,
        mock_config,
    ):
        async def _run():
            original_get = mock_config.get.side_effect
            mock_config.get.side_effect = lambda key, default=None: (
                True
                if key == "advanced_learning.micro_model_enabled"
                else original_get(key, default)
            )
            svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
            )
            svc._probe_micromodel = MagicMock(return_value=(True, 0.99))
            query = "what is 15% of 300"

            result = await svc.handle(ChatRequest(query=query))

            assert result.source == "solver"
            assert result.response == "45"
            svc._probe_micromodel.assert_called_once_with(query)
            route_selection = next(
                event
                for event in result.route_stage_trace
                if event["stage"] == "route_selection"
            )
            solver_stage = next(
                event
                for event in result.route_stage_trace
                if event["stage"] == "deterministic_solver"
            )
            assert route_selection["route_type"] == "solver"
            assert solver_stage == {
                "stage": "deterministic_solver",
                "intent": "math",
                "answered": True,
            }
            mock_orchestrator.handle_task.assert_not_called()

        asyncio.run(_run())

    @pytest.mark.parametrize(
        ("query", "expected_intent"),
        [
            ("statistics summary", "stats"),
            ("calculate twelve plus five", "math"),
        ],
    )
    def test_solver_miss_restores_confident_micromodel_route(
        self,
        query,
        expected_intent,
        mock_orchestrator,
        mock_memory_service,
        mock_hot_cache,
        mock_config,
    ):
        async def _run():
            original_get = mock_config.get.side_effect
            mock_config.get.side_effect = lambda key, default=None: (
                True
                if key == "advanced_learning.micro_model_enabled"
                else original_get(key, default)
            )
            svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
            )
            svc._probe_micromodel = MagicMock(return_value=(True, 0.99))

            result = await svc.handle(ChatRequest(query=query))

            svc._probe_micromodel.assert_called_once_with(query)
            orchestrator_route = mock_orchestrator.handle_task.await_args.args[1]
            assert orchestrator_route.route_type == "micromodel"
            assert orchestrator_route.confidence == 0.99
            route_selection = next(
                event
                for event in result.route_stage_trace
                if event["stage"] == "route_selection"
            )
            solver_stage = next(
                event
                for event in result.route_stage_trace
                if event["stage"] == "deterministic_solver"
            )
            fallback_stage = next(
                event
                for event in result.route_stage_trace
                if event["stage"] == "orchestrator_llm_fallback"
            )
            assert route_selection == {
                "stage": "route_selection",
                "route_type": "solver",
                "solver_intent": expected_intent,
                "memory_score": 0.0,
            }
            assert solver_stage == {
                "stage": "deterministic_solver",
                "intent": expected_intent,
                "answered": False,
            }
            assert fallback_stage["route_type"] == "micromodel"

        asyncio.run(_run())

    @pytest.mark.parametrize(
        "memory_confidence",
        [
            float("nan"),
            float("inf"),
            float("-inf"),
            True,
            1.1,
            10**309,
            "0.9",
            None,
        ],
    )
    def test_solver_miss_rejects_invalid_memory_confidence_from_receipt_trace(
        self,
        memory_confidence,
        mock_orchestrator,
        mock_memory_service,
        mock_hot_cache,
        mock_config,
    ):
        async def _run():
            original_get = mock_config.get.side_effect
            mock_config.get.side_effect = lambda key, default=None: (
                True
                if key == "advanced_learning.micro_model_enabled"
                else original_get(key, default)
            )
            mock_memory_service.retrieve_context.return_value = [
                MagicMock(confidence=memory_confidence)
            ]
            svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
            )
            svc._probe_micromodel = MagicMock(
                return_value=(True, float("nan"))
            )

            result = await svc.handle(
                ChatRequest(query="statistics summary")
            )

            orchestrator_route = mock_orchestrator.handle_task.await_args.args[1]
            assert orchestrator_route.route_type == "llm"
            memory_stage = next(
                event
                for event in result.route_stage_trace
                if event["stage"] == "memory_context"
            )
            assert memory_stage["memory_score"] == 0.0
            assert math.isfinite(memory_stage["memory_score"])
            summary = build_chat_served_summary(
                query="statistics summary",
                response=result.response,
                route_type=orchestrator_route.route_type,
                source=result.source,
                confidence=result.confidence,
                latency_ms=result.latency_ms,
                cached=result.cached,
                round_table=result.round_table,
                agent_id=result.agent_id,
                language=result.language,
                profile="HOME",
                world_snapshot_ref="test-snapshot",
                route_stage_trace=result.route_stage_trace,
            )
            assert summary["route_stage_trace"][2]["memory_score"] == 0.0

        asyncio.run(_run())

    def test_chat_served_emits_for_authoritative_hybrid_return(
        self,
        mock_orchestrator,
        mock_memory_service,
        mock_hot_cache,
        mock_config,
    ):
        async def _run():
            emitter = _RecordingChatServedEmitter()
            hybrid = MagicMock()
            hybrid.enabled = True
            hybrid.is_authoritative = True
            hybrid.retrieve = AsyncMock(return_value=HybridTraceResult(
                retrieval_mode="hybrid:authoritative",
                route_source="cell:math+global",
                answered_by_layer="local_faiss",
                hits=[HybridHit(
                    "d1",
                    "authoritative stats evidence",
                    0.93,
                    "local_faiss",
                    "math",
                )],
                cell_id="math",
            ))
            svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
                hybrid_retrieval=hybrid,
                chat_served_emitter=emitter,
            )
            svc._hybrid_observer = MagicMock()
            svc._hybrid_observer.record_candidate = AsyncMock()

            result = await svc.handle(ChatRequest(query="statistics summary"))

            assert result.source == "local_faiss"
            _assert_chat_served_emitted(
                emitter,
                query="statistics summary",
                route_type="hybrid_retrieval",
                source="local_faiss",
                cached=False,
            )

        asyncio.run(_run())

    def test_chat_served_emits_for_hex_return(
        self,
        mock_orchestrator,
        mock_memory_service,
        mock_hot_cache,
        mock_config,
    ):
        class HexAssist:
            enabled = True

            async def resolve(self, *, query, intent, context):
                return {
                    "response": "hex answer",
                    "source": "hex_mesh",
                    "confidence": 0.88,
                    "trace": {"cell_count": 7, "answered": True},
                }

        async def _run():
            emitter = _RecordingChatServedEmitter()
            svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
                hex_neighbor_assist=HexAssist(),
                chat_served_emitter=emitter,
            )

            result = await svc.handle(ChatRequest(query="tell me about hive layout"))

            assert result.source == "hex_mesh"
            _assert_chat_served_emitted(
                emitter,
                query="tell me about hive layout",
                route_type="hex_mesh",
                source="hex_mesh",
                cached=False,
            )

        asyncio.run(_run())

    def test_chat_served_emits_for_llm_return(
        self,
        mock_orchestrator,
        mock_memory_service,
        mock_hot_cache,
        mock_config,
    ):
        async def _run():
            emitter = _RecordingChatServedEmitter()
            svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
                chat_served_emitter=emitter,
            )

            result = await svc.handle(ChatRequest(query="explain hive care"))

            assert result.source == "llm"
            _assert_chat_served_emitted(
                emitter,
                query="explain hive care",
                route_type="llm",
                source="llm",
                cached=False,
            )

        asyncio.run(_run())

    def test_chat_served_fail_open_when_emitter_raises(
        self,
        mock_orchestrator,
        mock_memory_service,
        mock_hot_cache,
        mock_config,
    ):
        async def _run():
            emitter = _RecordingChatServedEmitter(
                pending_error=RuntimeError("receipt disk offline")
            )
            svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
                chat_served_emitter=emitter,
            )

            result = await svc.handle(ChatRequest(query="explain hive care"))

            assert result.response == "Test answer"
            assert len(emitter.pending) == 1
            assert emitter.receipts == []

        asyncio.run(_run())

    def test_hex_answer_includes_route_stage_trace(
        self,
        mock_orchestrator,
        mock_memory_service,
        mock_hot_cache,
        mock_config,
    ):
        class HexAssist:
            enabled = True

            async def resolve(self, *, query, intent, context):
                return {
                    "response": "hex answer",
                    "source": "hex_mesh",
                    "confidence": 0.88,
                    "trace": {"cell_count": 7, "answered": True},
                }

        async def _run():
            raw_profile = "PRIVATE_PROFILE_MARKER"
            svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
                hex_neighbor_assist=HexAssist(),
            )

            result = await svc.handle(ChatRequest(
                query="tell me about hive layout",
                language="PRIVATE_LANGUAGE_MARKER",
                profile=raw_profile,
            ))

            assert result.source == "hex_mesh"
            assert [event["stage"] for event in result.route_stage_trace] == [
                "language_detection",
                "hot_cache",
                "memory_context",
                "route_selection",
                "hex_neighbor_assist_7_cell",
            ]
            assert result.route_stage_trace[0]["explicit_hint"] is True
            trace_json = json.dumps(result.route_stage_trace)
            assert "PRIVATE_LANGUAGE_MARKER" not in trace_json
            assert raw_profile not in trace_json

        asyncio.run(_run())

    # ── hex_mesh_entry "honeycomb-first" runtime invariants ──────────────
    # Executable evidence toward the hex_mesh_entry capability claim_safe
    # decision (manifest flip owned by the lead). These pin the ACTUAL live
    # route_stage_trace ordering so the honest, scoped truth is machine-checked
    # rather than asserted in prose: a query does NOT literally enter the hex
    # honeycomb first (cache/solver/hybrid precede it, and hex is default-off),
    # but when hex IS enabled it precedes the generic LLM fallback.

    def test_honeycomb_not_first_cache_solver_hybrid_precede_hex(
        self,
        mock_orchestrator,
        mock_memory_service,
        mock_hot_cache,
        mock_config,
    ):
        """hex is NOT the first resolution stage: hot_cache,
        deterministic_solver and hybrid_retrieval_8_cell all precede
        hex_neighbor_assist_7_cell in the live trace. Regression guard for the
        manifest's documented 'hex is not entered first' gap — while this
        ordering holds, hex_mesh_entry.claim_safe cannot honestly be True for an
        unconditional 'every query enters the honeycomb first' statement."""
        class HexAssist:
            enabled = True

            async def resolve(self, *, query, intent, context):
                return {
                    "response": "hex answer",
                    "source": "hex_mesh",
                    "confidence": 0.88,
                    "trace": {"cell_count": 7, "answered": True},
                }

        async def _run():
            hybrid = MagicMock()
            hybrid.enabled = True
            hybrid.is_authoritative = False
            hybrid.retrieve = AsyncMock(return_value=HybridTraceResult(
                retrieval_mode="hybrid:candidate",
                route_source="cell:math+global",
                answered_by_layer="llm",
                cell_id="math",
                llm_fallback=True,
            ))
            svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
                hybrid_retrieval=hybrid,
                hex_neighbor_assist=HexAssist(),
            )
            svc._hybrid_observer = MagicMock()
            svc._hybrid_observer.record_candidate = AsyncMock()

            result = await svc.handle(ChatRequest(
                query="statistics summary for hive sensor readings",
            ))
            stages = [event["stage"] for event in result.route_stage_trace]
            assert "hex_neighbor_assist_7_cell" in stages, stages
            hex_idx = stages.index("hex_neighbor_assist_7_cell")
            # every earlier resolution stage strictly precedes hex
            for earlier in (
                "hot_cache",
                "deterministic_solver",
                "hybrid_retrieval_8_cell",
            ):
                assert earlier in stages, (earlier, stages)
                assert stages.index(earlier) < hex_idx, (earlier, stages)
            # hex is therefore not the first stage in the trace
            assert stages[0] != "hex_neighbor_assist_7_cell", stages
            assert hex_idx >= 1, stages

        asyncio.run(_run())

    def test_hex_precedes_orchestrator_llm_when_enabled(
        self,
        mock_orchestrator,
        mock_memory_service,
        mock_hot_cache,
        mock_config,
    ):
        """The honest CONDITIONAL that DOES hold: when hex is enabled and does
        not itself answer (low confidence), hex_neighbor_assist_7_cell is
        consulted BEFORE the generic orchestrator_llm_fallback. This is the
        defensible part of the hex claim (hex precedes the LLM), distinct from
        the false unconditional 'enters honeycomb first'."""
        class HexAssist:
            enabled = True

            async def resolve(self, *, query, intent, context):
                return {
                    "response": "low-confidence hex",
                    "source": "hex_mesh",
                    "confidence": 0.10,
                    "trace": {"cell_count": 7, "answered": False},
                }

        async def _run():
            svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
                hex_neighbor_assist=HexAssist(),
            )
            result = await svc.handle(ChatRequest(query="tell me about hive layout"))
            stages = [event["stage"] for event in result.route_stage_trace]
            assert "hex_neighbor_assist_7_cell" in stages, stages
            assert "orchestrator_llm_fallback" in stages, stages
            assert (
                stages.index("hex_neighbor_assist_7_cell")
                < stages.index("orchestrator_llm_fallback")
            ), stages

        asyncio.run(_run())

    def test_hex_not_entered_when_disabled(
        self,
        mock_orchestrator,
        mock_memory_service,
        mock_hot_cache,
        mock_config,
    ):
        """Default-off blocker: when hex is not enabled the honeycomb is never
        entered — hex_neighbor_assist_7_cell is absent from the trace and the
        disabled assist is never consulted. So 'every query enters the
        honeycomb' cannot hold on the default configuration."""
        class HexAssist:
            enabled = False

            async def resolve(self, *, query, intent, context):
                raise AssertionError("disabled hex must not be consulted")

        async def _run():
            svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
                hex_neighbor_assist=HexAssist(),
            )
            result = await svc.handle(ChatRequest(query="tell me about hive layout"))
            stages = [event["stage"] for event in result.route_stage_trace]
            assert "hex_neighbor_assist_7_cell" not in stages, stages

        asyncio.run(_run())

    # ── deterministic_solver_first "deterministic-first" runtime invariants ──
    # Executable evidence (T2 Phase A) toward the deterministic_solver_first
    # capability claim_safe decision (manifest flip owned by the lead). These
    # pin the honest, scoped truth on the live route_stage_trace: the
    # deterministic solver is ATTEMPTED before the generic LLM fallback and
    # before the 8-cell hybrid retrieval — i.e. deterministic-first among the
    # answering paths — without asserting the broader (unproven) full-provenance
    # claim.

    def test_deterministic_solver_precedes_orchestrator_llm_fallback(
        self,
        mock_orchestrator,
        mock_memory_service,
        mock_hot_cache,
        mock_config,
    ):
        """The deterministic solver stage is attempted BEFORE the generic
        orchestrator_llm_fallback in the live trace. Evidence for the honest
        scoped claim 'the deterministic solver is attempted before the LLM
        fallback' (not the broader full-MAGMA-provenance claim)."""
        async def _run():
            svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
            )
            result = await svc.handle(ChatRequest(
                query="statistics summary for hive sensor readings",
            ))
            stages = [event["stage"] for event in result.route_stage_trace]
            assert "deterministic_solver" in stages, stages
            assert "orchestrator_llm_fallback" in stages, stages
            assert (
                stages.index("deterministic_solver")
                < stages.index("orchestrator_llm_fallback")
            ), stages

        asyncio.run(_run())

    def test_deterministic_solver_precedes_hybrid_retrieval(
        self,
        mock_orchestrator,
        mock_memory_service,
        mock_hot_cache,
        mock_config,
    ):
        """The deterministic solver is attempted BEFORE the 8-cell hybrid
        retrieval stage — the deterministic attempt precedes the retrieval
        path, not after it."""
        async def _run():
            hybrid = MagicMock()
            hybrid.enabled = True
            hybrid.is_authoritative = False
            hybrid.retrieve = AsyncMock(return_value=HybridTraceResult(
                retrieval_mode="hybrid:candidate",
                route_source="cell:math+global",
                answered_by_layer="llm",
                cell_id="math",
                llm_fallback=True,
            ))
            svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
                hybrid_retrieval=hybrid,
            )
            svc._hybrid_observer = MagicMock()
            svc._hybrid_observer.record_candidate = AsyncMock()
            result = await svc.handle(ChatRequest(
                query="statistics summary for hive sensor readings",
            ))
            stages = [event["stage"] for event in result.route_stage_trace]
            assert "deterministic_solver" in stages, stages
            assert "hybrid_retrieval_8_cell" in stages, stages
            assert (
                stages.index("deterministic_solver")
                < stages.index("hybrid_retrieval_8_cell")
            ), stages

        asyncio.run(_run())

    # ── future_waggledance_swarm "bounded route-depth telemetry" invariants ──
    # Executable evidence (T6 Phase A) toward the future_waggledance_swarm
    # capability claim_safe decision (manifest flip owned by the lead). The
    # literal "infinite/unbounded scalability" claim is not provable; these pin
    # the honest, measurable truth on the live route_stage_trace: route depth is
    # BOUNDED by a fixed finite pipeline, and the telemetry is SANITIZED (safe
    # stage labels, no raw query/payload export) — supporting an honest rescope
    # to "bounded measured route-depth telemetry".

    def test_route_depth_is_bounded_by_fixed_pipeline(
        self,
        mock_orchestrator,
        mock_memory_service,
        mock_hot_cache,
        mock_config,
    ):
        """Route depth is BOUNDED: across diverse query paths, every
        route_stage_trace draws its stages from a fixed finite allowlist, no
        stage repeats, and depth never exceeds the pipeline size. Refutes any
        'unbounded/infinite' reading; supports bounded measured route-depth."""
        KNOWN_PIPELINE_STAGES = {
            "language_detection",
            "hot_cache",
            "memory_context",
            "route_selection",
            "deterministic_solver",
            "hybrid_retrieval_8_cell",
            "hex_neighbor_assist_7_cell",
            "orchestrator_llm_fallback",
        }

        class HexAssist:
            enabled = True

            async def resolve(self, *, query, intent, context):
                return {
                    "response": "hex answer",
                    "source": "hex_mesh",
                    "confidence": 0.88,
                    "trace": {"cell_count": 7, "answered": True},
                }

        trusted = _TrustedCacheContext()

        async def _stages(svc, query, *, verified_cache=False):
            req = (
                trusted.request(query, language="auto")
                if verified_cache
                else ChatRequest(query=query)
            )
            result = await svc.handle(req)
            return [event["stage"] for event in result.route_stage_trace]

        async def _run():
            # cache-hit path (shortest)
            cache_svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
                cache_context_resolver=trusted,
            )
            mock_hot_cache.get.return_value = _cache_value(
                cache_svc,
                trusted.request("What is varroa?", language="auto"),
                "Cached answer",
            )
            cache_stages = await _stages(cache_svc, "What is varroa?", verified_cache=True)
            mock_hot_cache.get.return_value = None

            # solver + hybrid + llm path (deepest non-hex)
            hybrid = MagicMock()
            hybrid.enabled = True
            hybrid.is_authoritative = False
            hybrid.retrieve = AsyncMock(return_value=HybridTraceResult(
                retrieval_mode="hybrid:candidate",
                route_source="cell:math+global",
                answered_by_layer="llm",
                cell_id="math",
                llm_fallback=True,
            ))
            hybrid_svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
                hybrid_retrieval=hybrid,
            )
            hybrid_svc._hybrid_observer = MagicMock()
            hybrid_svc._hybrid_observer.record_candidate = AsyncMock()
            hybrid_stages = await _stages(
                hybrid_svc, "statistics summary for hive sensor readings"
            )

            # hex path
            hex_svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
                hex_neighbor_assist=HexAssist(),
            )
            hex_stages = await _stages(hex_svc, "tell me about hive layout")

            for stages in (cache_stages, hybrid_stages, hex_stages):
                assert stages, stages
                # every stage from the fixed finite pipeline allowlist
                assert set(stages) <= KNOWN_PIPELINE_STAGES, stages
                # no stage repeats -> depth bounded by the fixed pipeline
                assert len(stages) == len(set(stages)), stages
                # depth never exceeds the fixed pipeline size
                assert len(stages) <= len(KNOWN_PIPELINE_STAGES), stages

        asyncio.run(_run())

    def test_route_stage_trace_is_sanitized_no_raw_query_or_payload(
        self,
        mock_orchestrator,
        mock_memory_service,
        mock_hot_cache,
        mock_config,
    ):
        """The route-depth telemetry is SANITIZED: stage labels are safe
        snake_case identifiers and the serialized trace never exports the raw
        query, language, or profile. Supports bounded route-depth telemetry as
        privacy-safe (no raw payload export)."""
        import re

        raw_query = "secret hive plan PRIVATE_QUERY_MARKER"
        raw_lang = "PRIVATE_LANGUAGE_MARKER"
        raw_profile = "PRIVATE_PROFILE_MARKER"
        safe_label = re.compile(r"^[a-z][a-z0-9_]*$")

        class HexAssist:
            enabled = True

            async def resolve(self, *, query, intent, context):
                return {
                    "response": "hex answer",
                    "source": "hex_mesh",
                    "confidence": 0.88,
                    "trace": {"cell_count": 7, "answered": True},
                }

        async def _run():
            svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
                hex_neighbor_assist=HexAssist(),
            )
            result = await svc.handle(ChatRequest(
                query=raw_query,
                language=raw_lang,
                profile=raw_profile,
            ))
            trace_json = json.dumps(result.route_stage_trace)
            for marker in (
                raw_query,
                raw_lang,
                raw_profile,
                "PRIVATE_QUERY_MARKER",
            ):
                assert marker not in trace_json, marker
            for event in result.route_stage_trace:
                assert safe_label.fullmatch(event["stage"]), event["stage"]

        asyncio.run(_run())

    def test_language_detection_fi(self, chat_service):
        async def _run():
            req = ChatRequest(query="Miten hoidetaan varroa-häätö?")
            result = await chat_service.handle(req)
            assert result.language == "fi"
        asyncio.run(_run())

    def test_language_detection_en(self, chat_service):
        async def _run():
            req = ChatRequest(query="How to treat varroa?")
            result = await chat_service.handle(req)
            assert result.language == "en"
        asyncio.run(_run())

    def test_language_hint_overrides(self, chat_service):
        async def _run():
            req = ChatRequest(query="test", language="fi")
            result = await chat_service.handle(req)
            assert result.language == "fi"
        asyncio.run(_run())

    def test_result_fields_populated(self, chat_service):
        async def _run():
            req = ChatRequest(query="test query")
            result = await chat_service.handle(req)
            assert isinstance(result, ChatResult)
            assert result.response == "Test answer"
            assert result.confidence > 0
            assert result.latency_ms >= 0
        asyncio.run(_run())

    def test_orchestrator_error_handled(self, chat_service, mock_orchestrator):
        async def _run():
            mock_orchestrator.handle_task.side_effect = RuntimeError("LLM down")
            req = ChatRequest(query="test")
            with pytest.raises(RuntimeError):
                await chat_service.handle(req)
        asyncio.run(_run())

    def test_profile_forwarded(self, chat_service, mock_orchestrator):
        async def _run():
            req = ChatRequest(query="test", profile="FACTORY")
            await chat_service.handle(req)
            call_args = mock_orchestrator.handle_task.call_args
            task = call_args[0][0]
            assert task.profile == "FACTORY"
        asyncio.run(_run())

    def test_escalation_triggers_round_table(self, chat_service, mock_orchestrator):
        async def _run():
            mock_orchestrator.handle_task.return_value = AgentResult(
                agent_id="a1", response="weak", confidence=0.3,
                latency_ms=50, source="llm",
            )
            req = ChatRequest(query="Complex question about varroa treatment methods?")
            result = await chat_service.handle(req)
            mock_orchestrator.run_round_table.assert_called_once()
            assert result.round_table is True
        asyncio.run(_run())

    def test_high_confidence_result_cached(
        self, chat_service, mock_hot_cache, mock_orchestrator, trusted_cache_context
    ):
        async def _run():
            mock_orchestrator.handle_task.return_value = AgentResult(
                agent_id="a1", response="answer", confidence=0.95,
                latency_ms=50, source="llm",
            )
            req = trusted_cache_context.request("same question")
            await chat_service.handle(req)
            await chat_service.handle(req)
            # Second call reaches frequency threshold and writes under verified key
            mock_hot_cache.set.assert_called_once()
        asyncio.run(_run())

    def test_hybrid_shadow_hits_do_not_answer(
        self, mock_orchestrator, mock_memory_service, mock_hot_cache, mock_config
    ):
        async def _run():
            hybrid = MagicMock()
            hybrid.enabled = True
            hybrid.is_authoritative = False
            hybrid.retrieve = AsyncMock(return_value=HybridTraceResult(
                retrieval_mode="hybrid:shadow",
                answered_by_layer="local_faiss",
                hits=[HybridHit("d1", "shadow hit", 0.95, "local_faiss", "math")],
            ))

            svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
                hybrid_retrieval=hybrid,
            )
            svc._hybrid_observer = MagicMock()
            svc._hybrid_observer.record_candidate = AsyncMock()

            trace = await svc._try_hybrid_retrieval(
                "query", "chat", "en", "query", 0.0, "HOME"
            )

            assert trace["hit_count"] == 1
            assert "answered" not in trace
        asyncio.run(_run())

    def test_hybrid_candidate_hits_do_not_answer(
        self, mock_orchestrator, mock_memory_service, mock_hot_cache, mock_config
    ):
        async def _run():
            hybrid = MagicMock()
            hybrid.enabled = True
            hybrid.is_authoritative = False
            hybrid.retrieve = AsyncMock(return_value=HybridTraceResult(
                retrieval_mode="hybrid:candidate",
                answered_by_layer="local_faiss",
                hits=[HybridHit("d1", "candidate hit", 0.95, "local_faiss", "chat")],
            ))

            svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
                hybrid_retrieval=hybrid,
            )
            svc._hybrid_observer = MagicMock()
            svc._hybrid_observer.record_candidate = AsyncMock()

            trace = await svc._try_hybrid_retrieval(
                "query", "chat", "en", "query", 0.0, "HOME"
            )

            assert trace["retrieval_mode"] == "hybrid:candidate"
            assert trace["hit_count"] == 1
            assert "answered" not in trace
        asyncio.run(_run())

    def test_low_confidence_chat_emits_runtime_gap_signal(
        self,
        tmp_path,
        mock_orchestrator,
        mock_memory_service,
        mock_hot_cache,
        mock_config,
    ):
        cp = ControlPlaneDB(tmp_path / "control_plane.db")
        try:
            svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
                control_plane_db=cp,
            )
            mock_orchestrator.handle_task.return_value = AgentResult(
                agent_id="a1", response="uncertain", confidence=0.55,
                latency_ms=50, source="llm",
            )

            async def _run():
                result = await svc.handle(ChatRequest(query="low conf", profile="HOME"))
                assert result.confidence == 0.55

            asyncio.run(_run())

            signals = cp.list_runtime_gap_signals(kind="low_confidence_chat")
            assert len(signals) == 1
            assert cp.count_growth_events(event_kind="signal_recorded") == 1
            assert signals[0].family_kind is None
            payload = json.loads(signals[0].signal_payload)
            assert payload["confidence"] == 0.55
            assert payload["route_type"] == "llm"
            assert payload["source"] == "llm"
            assert payload["profile"] == "HOME"
            assert payload["query_length"] == len("low conf")
            assert "query_hash" in payload
            assert "low conf" not in signals[0].signal_payload
        finally:
            cp.close()

    def test_low_confidence_gap_write_does_not_block_loop(
        self,
        mock_orchestrator,
        mock_memory_service,
        mock_hot_cache,
        mock_config,
    ):
        class BlockingDetector:
            def __init__(self):
                self.entered = threading.Event()
                self.release = threading.Event()
                self.signals = []

            def record(self, signal):
                self.entered.set()
                if not self.release.wait(timeout=1.0):
                    raise AssertionError("record was not released")
                self.signals.append(signal)

        detector = BlockingDetector()
        svc = ChatService(
            orchestrator=mock_orchestrator,
            memory_service=mock_memory_service,
            hot_cache=mock_hot_cache,
            routing_policy_fn=select_route,
            config=mock_config,
            runtime_gap_detector=detector,
        )

        async def _run():
            record_task = asyncio.create_task(svc._record_low_confidence_gap(
                query="low conf",
                confidence=0.55,
                latency_ms=1.0,
                route_type="llm",
                source="llm",
                language="en",
                profile="HOME",
                round_table_used=False,
            ))
            for _ in range(100):
                if detector.entered.is_set():
                    break
                await asyncio.sleep(0.001)
            assert detector.entered.is_set()

            async def _tick():
                await asyncio.sleep(0)
                return "event-loop-free"

            assert await asyncio.wait_for(_tick(), timeout=0.05) == "event-loop-free"
            detector.release.set()
            await asyncio.wait_for(record_task, timeout=1.0)

        asyncio.run(_run())

        assert len(detector.signals) == 1
        assert detector.signals[0].kind == "low_confidence_chat"

    def test_high_confidence_chat_does_not_emit_runtime_gap_signal(
        self,
        tmp_path,
        mock_orchestrator,
        mock_memory_service,
        mock_hot_cache,
        mock_config,
    ):
        cp = ControlPlaneDB(tmp_path / "control_plane.db")
        try:
            svc = ChatService(
                orchestrator=mock_orchestrator,
                memory_service=mock_memory_service,
                hot_cache=mock_hot_cache,
                routing_policy_fn=select_route,
                config=mock_config,
                control_plane_db=cp,
            )
            mock_orchestrator.handle_task.return_value = AgentResult(
                agent_id="a1", response="solid", confidence=0.8,
                latency_ms=50, source="llm",
            )

            async def _run():
                result = await svc.handle(ChatRequest(query="high conf"))
                assert result.confidence == 0.8

            asyncio.run(_run())

            assert cp.count_runtime_gap_signals(kind="low_confidence_chat") == 0
            assert cp.count_growth_events(event_kind="signal_recorded") == 0
        finally:
            cp.close()


class TestContextSafeHotCache:
    """P0.3: hot cache bound to a service-owned trusted context.

    The service resolves the context itself (``cache_context_resolver``);
    request fields are hints that must equal it exactly. The binding is
    re-resolved before a hit is used and before a value is written, values
    are a versioned envelope (original confidence and origin), and anything
    untrusted, incomplete, stale or malformed bypasses or misses.
    """

    @staticmethod
    def _make_backing_cache(events=None):
        store: dict[str, str] = {}
        cache = MagicMock()

        def _get(key):
            if events is not None:
                events.append("get")
            return store.get(key)

        def _set(key, value, ttl=3600):
            if events is not None:
                events.append("set")
            store[key] = value

        cache.get.side_effect = _get
        cache.set.side_effect = _set
        return cache, store

    @staticmethod
    def _zeta_world(mock_memory_service, mock_config, *, resolver=True):
        """Synthetic Zeta source in the shape of the Tools r6 chat case."""
        events: list[str] = []
        trusted = _TrustedCacheContext(events=events)
        cache, store = TestContextSafeHotCache._make_backing_cache(events)
        reads: list[tuple[str, str]] = []

        def _answer(query):
            ctx = trusted.context
            if ctx["profile"] == "FACTORY":
                return "17"
            if query == "Zeta MA":
                return "19"
            if ctx["source_revision"] == "rev-2":
                return "11"
            return "7"

        async def _handle_task(task, route):
            events.append("source")
            reads.append((task.profile, task.query))
            return AgentResult(
                agent_id="a1",
                response=_answer(task.query),
                confidence=0.99,
                latency_ms=1.0,
                source="llm",
            )

        orch = MagicMock()
        orch.handle_task = AsyncMock(side_effect=_handle_task)
        svc = ChatService(
            orchestrator=orch,
            memory_service=mock_memory_service,
            hot_cache=cache,
            routing_policy_fn=select_route,
            config=mock_config,
            **({"cache_context_resolver": trusted} if resolver else {}),
        )
        return svc, trusted, events, store, reads

    @staticmethod
    def _handle(svc, req):
        return asyncio.run(svc.handle(req))

    def _prime(self, svc, trusted, events, query="Zeta sample"):
        cold = self._handle(svc, trusted.request(query))
        prime = self._handle(svc, trusted.request(query))
        assert events == [
            "resolve", "get", "source",
            "resolve", "get", "source", "resolve", "set",
        ]
        events.clear()
        return cold, prime

    def test_resolver_parameter_is_keyword_only_with_none_default(self):
        import inspect

        param = inspect.signature(ChatService).parameters["cache_context_resolver"]
        assert param.kind is inspect.Parameter.KEYWORD_ONLY
        assert param.default is None

    def test_no_resolver_bypasses_cache_completely(
        self, mock_memory_service, mock_config
    ):
        svc, trusted, events, store, _ = self._zeta_world(
            mock_memory_service, mock_config, resolver=False
        )
        for _ in range(3):
            result = self._handle(svc, trusted.request("Zeta sample"))
            assert result.cached is False and result.response == "7"
        assert events == ["source", "source", "source"]
        assert store == {} and svc._query_frequency == {}
        assert result.route_stage_trace[1] == {
            "stage": "hot_cache", "hit": False, "bypassed": True,
        }

    def test_c00_verified_hit_same_zeta_sample(self, mock_memory_service, mock_config):
        """C00 positive control: same trusted context and same Zeta sample hit."""
        svc, trusted, events, store, reads = self._zeta_world(
            mock_memory_service, mock_config
        )
        cold, prime = self._prime(svc, trusted, events)
        hit = self._handle(svc, trusted.request("Zeta sample"))

        assert cold.cached is False and cold.response == "7"
        assert prime.cached is False and prime.response == "7"
        assert hit.cached is True and hit.source == "hotcache"
        assert hit.response == "7"  # the answer only, never the envelope
        assert events == ["resolve", "get", "resolve"]
        assert len(reads) == 2
        # Original finite confidence, never upgraded (no 1.0).
        assert math.isfinite(hit.confidence)
        assert hit.confidence == 0.99
        assert hit.confidence <= min(cold.confidence, prime.confidence)
        assert hit.route_stage_trace[1] == {
            "stage": "hot_cache", "hit": True, "bypassed": False,
        }
        ((key, value),) = store.items()
        assert re.fullmatch(r"v3:[0-9a-f]{64}", key)
        entry = json.loads(value)
        assert entry == {
            "format": "wd.chat_hot_cache.v3",
            "key": key,
            "response": "7",
            "confidence": 0.99,
            "origin_source": "llm",
            "route_type": entry["route_type"],
        }
        for private in ("Zeta", "HOME", "scope:home", "rev-1", "user-1"):
            assert private not in key

    def test_c01_profile_change_reads_fresh_factory_answer(
        self, mock_memory_service, mock_config
    ):
        svc, trusted, events, store, reads = self._zeta_world(
            mock_memory_service, mock_config
        )
        self._prime(svc, trusted, events)
        trusted.context["profile"] = "FACTORY"
        result = self._handle(svc, trusted.request("Zeta sample"))
        assert result.cached is False and result.response == "17"
        assert events == ["resolve", "get", "source"]
        assert reads[-1] == ("FACTORY", "Zeta sample")
        assert len(store) == 1

    def test_c02_revision_change_reads_fresh_even_for_equal_answer(
        self, mock_memory_service, mock_config
    ):
        svc, trusted, events, store, reads = self._zeta_world(
            mock_memory_service, mock_config
        )
        self._prime(svc, trusted, events)
        trusted.context["source_revision"] = "rev-2"
        first = self._handle(svc, trusted.request("Zeta sample"))
        assert first.cached is False and first.response == "11"
        assert events == ["resolve", "get", "source"]
        events.clear()
        second = self._handle(svc, trusted.request("Zeta sample"))
        third = self._handle(svc, trusted.request("Zeta sample"))
        assert second.cached is False and third.cached is True
        assert third.response == "11"
        assert len(store) == 2 and len(reads) == 4

    @pytest.mark.parametrize(
        ("field", "value", "answer"),
        [
            ("authorization_scope", "scope:other", "7"),
            ("user_id", "user-2", "7"),
        ],
    )
    def test_authority_and_identity_change_read_fresh(
        self, field, value, answer, mock_memory_service, mock_config
    ):
        svc, trusted, events, store, reads = self._zeta_world(
            mock_memory_service, mock_config
        )
        self._prime(svc, trusted, events)
        trusted.context[field] = value
        result = self._handle(svc, trusted.request("Zeta sample"))
        assert result.cached is False and result.response == answer
        assert events == ["resolve", "get", "source"]
        assert len(reads) == 3 and len(store) == 1

    @pytest.mark.parametrize(
        "hint",
        [
            {"source_revision": "rev-1"},  # stale label: trusted moved to rev-2
            {"source_revision": "rev-2\n"},  # control character, not stripped
            {"source_revision": " rev-2"},
            {"source_revision": "REV-2"},
            {"source_revision": None},
            {"authorization_scope": None},
            {"authorization_scope": "scope:home "},
            {"user_id": None},
            {"profile": "home"},
        ],
    )
    def test_request_hint_that_differs_from_trusted_context_bypasses(
        self, hint, mock_memory_service, mock_config
    ):
        svc, trusted, events, store, _ = self._zeta_world(
            mock_memory_service, mock_config
        )
        self._prime(svc, trusted, events)
        trusted.context["source_revision"] = "rev-2"
        self._prime(svc, trusted, events)  # a valid rev-2 entry exists too
        stored = dict(store)
        for _ in range(3):
            result = self._handle(svc, trusted.request("Zeta sample", **hint))
            assert result.cached is False
        assert events == ["resolve", "source"] * 3
        assert store == stored

    @pytest.mark.parametrize(
        "bad_context",
        [
            None,
            "rev-1",
            ["HOME", "scope:home", "rev-1", "user-1"],
            {"profile": "HOME", "authorization_scope": "scope:home", "source_revision": "rev-1"},
            {
                "profile": "HOME", "authorization_scope": "scope:home",
                "source_revision": "rev-1", "user_id": "user-1", "extra": "x",
            },
            {"profile": "HOME", "authorization_scope": "scope:home", "source_revision": False, "user_id": "user-1"},
            {"profile": "HOME", "authorization_scope": "scope:home", "source_revision": "", "user_id": "user-1"},
            {"profile": "HOME", "authorization_scope": "scope:home", "source_revision": "rev-1\n", "user_id": "user-1"},
            {"profile": "HOME", "authorization_scope": "*", "source_revision": "rev-1", "user_id": "user-1"},
            {"profile": "HOME", "authorization_scope": "scope:home", "source_revision": "latest", "user_id": "user-1"},
            {"profile": "HOME", "authorization_scope": "scope:home", "source_revision": "rev-1", "user_id": None},
            {"profile": "unknown", "authorization_scope": "scope:home", "source_revision": "rev-1", "user_id": "user-1"},
        ],
    )
    def test_missing_or_malformed_trusted_context_bypasses(
        self, bad_context, mock_memory_service, mock_config
    ):
        svc, trusted, events, store, _ = self._zeta_world(
            mock_memory_service, mock_config
        )
        self._prime(svc, trusted, events)
        stored = dict(store)
        hint = trusted.request("Zeta sample")
        trusted.override = bad_context
        for _ in range(3):
            assert self._handle(svc, hint).cached is False
        assert events == ["resolve", "source"] * 3
        assert store == stored

    def test_failing_resolver_bypasses(self, mock_memory_service, mock_config):
        svc, trusted, events, store, _ = self._zeta_world(
            mock_memory_service, mock_config
        )
        self._prime(svc, trusted, events)

        def _boom(req):
            events.append("resolve")
            raise RuntimeError("trust store offline")

        svc._cache_context_resolver = _boom
        result = self._handle(svc, trusted.request("Zeta sample"))
        assert result.cached is False and result.response == "7"
        assert events == ["resolve", "source"]

    def test_context_change_between_read_and_use_drops_hit_and_write(
        self, mock_memory_service, mock_config
    ):
        """Stale use: the source moves on after get; the hit is not served."""
        svc, trusted, events, store, reads = self._zeta_world(
            mock_memory_service, mock_config
        )
        self._prime(svc, trusted, events)
        get = svc._hot_cache.get.side_effect

        def _get_then_source_moves(key):
            value = get(key)
            trusted.context["source_revision"] = "rev-2"
            return value

        svc._hot_cache.get.side_effect = _get_then_source_moves
        result = self._handle(svc, trusted.request("Zeta sample"))
        assert result.cached is False and result.response == "11"
        assert events == ["resolve", "get", "resolve", "source"]
        assert len(reads) == 3 and len(store) == 1
        assert result.route_stage_trace[1] == {
            "stage": "hot_cache", "hit": False, "bypassed": True,
        }

    def test_context_change_during_source_read_skips_write(
        self, mock_memory_service, mock_config
    ):
        """Stale write: the source moves on while the answer is computed."""
        svc, trusted, events, store, _ = self._zeta_world(
            mock_memory_service, mock_config
        )
        self._handle(svc, trusted.request("Zeta sample"))
        req = trusted.request("Zeta sample")
        handle_task = svc._orchestrator.handle_task.side_effect

        async def _source_moves(task, route):
            result = await handle_task(task, route)
            trusted.context["source_revision"] = "rev-2"
            return result

        svc._orchestrator.handle_task.side_effect = _source_moves
        events.clear()
        result = self._handle(svc, req)
        assert result.cached is False and result.response == "7"
        assert events == ["resolve", "get", "source", "resolve"]
        assert store == {}

    def test_case_padding_and_language_stay_distinct(
        self, mock_memory_service, mock_config
    ):
        """mA vs MA, a padded upper-case control and languages never collide."""
        svc, trusted, events, store, reads = self._zeta_world(
            mock_memory_service, mock_config
        )
        self._prime(svc, trusted, events, query="Zeta mA")
        assert self._handle(svc, trusted.request("Zeta mA")).cached is True

        unit = self._handle(svc, trusted.request("Zeta MA"))
        assert unit.cached is False and unit.response == "19"
        padded = self._handle(svc, trusted.request("  ZETA MA  "))
        assert padded.cached is False
        other_language = self._handle(svc, trusted.request("Zeta mA", language="fi"))
        assert other_language.cached is False
        assert len(store) == 1 and len(reads) == 5

    @pytest.mark.parametrize(
        "bad_value",
        [
            "",
            "   ",
            "Cached answer",  # legacy plain value
            "{not json",
            123,
            {"unexpected": "dict"},
            "WRONG_KEY",
            "EXTRA_FIELD",
            "MISSING_FIELD",
            "OLD_FORMAT",
            "CONFIDENCE_ONE_POINT_FIVE",
            "CONFIDENCE_NAN",
            "CONFIDENCE_BOOL",
            "EMPTY_RESPONSE",
        ],
    )
    def test_invalid_cached_value_is_a_miss_and_never_echoed(
        self, bad_value, mock_orchestrator, mock_memory_service, mock_config
    ):
        trusted = _TrustedCacheContext()
        cache = MagicMock()
        mock_orchestrator.handle_task.return_value = AgentResult(
            agent_id="a1",
            response="fresh fallback",
            confidence=0.9,
            latency_ms=10.0,
            source="llm",
        )
        svc = ChatService(
            orchestrator=mock_orchestrator,
            memory_service=mock_memory_service,
            hot_cache=cache,
            routing_policy_fn=select_route,
            config=mock_config,
            cache_context_resolver=trusted,
        )
        req = trusted.request("What is varroa?")
        key, valid = svc.hot_cache_entry(
            req, "SECRET-CACHED-TEXT", confidence=0.9, origin_source="llm", route_type="llm"
        )
        entry = json.loads(valid)
        mutated = {
            "WRONG_KEY": {**entry, "key": "v3:" + "0" * 64},
            "EXTRA_FIELD": {**entry, "note": "x"},
            "MISSING_FIELD": {k: v for k, v in entry.items() if k != "origin_source"},
            "OLD_FORMAT": {**entry, "format": "wd.chat_hot_cache.v2"},
            "CONFIDENCE_ONE_POINT_FIVE": {**entry, "confidence": 1.5},
            "CONFIDENCE_BOOL": {**entry, "confidence": True},
            "EMPTY_RESPONSE": {**entry, "response": " "},
        }
        if isinstance(bad_value, str) and bad_value in mutated:
            bad_value = json.dumps(mutated[bad_value])
        elif bad_value == "CONFIDENCE_NAN":
            bad_value = valid.replace('"confidence":0.9', '"confidence":NaN')
            assert "NaN" in bad_value
        cache.get.return_value = bad_value

        result = asyncio.run(svc.handle(req))
        cache.get.assert_called_once_with(key)
        assert result.cached is False
        assert result.response == "fresh fallback"
        assert "SECRET-CACHED-TEXT" not in json.dumps(result.route_stage_trace)
        assert result.route_stage_trace[1] == {
            "stage": "hot_cache", "hit": False, "bypassed": False,
        }

    @pytest.mark.parametrize(
        "huge", [10**309, -(10**309), 10**400], ids=["1e309", "-1e309", "1e400"]
    )
    def test_huge_integer_confidence_in_cached_value_is_a_miss(
        self, huge, mock_orchestrator, mock_memory_service, mock_config
    ):
        """An integer too large for float is rejected, not converted (no crash)."""
        trusted = _TrustedCacheContext()
        cache = MagicMock()
        mock_orchestrator.handle_task.return_value = AgentResult(
            agent_id="a1", response="fresh fallback", confidence=0.9,
            latency_ms=10.0, source="llm",
        )
        svc = ChatService(
            orchestrator=mock_orchestrator,
            memory_service=mock_memory_service,
            hot_cache=cache,
            routing_policy_fn=select_route,
            config=mock_config,
            cache_context_resolver=trusted,
        )
        req = trusted.request("What is varroa?")
        key, valid = svc.hot_cache_entry(
            req, "SECRET-CACHED-TEXT", confidence=0.9, origin_source="llm", route_type="llm"
        )
        # A real JSON integer literal, as a malformed or hostile store would hold it.
        raw = valid.replace('"confidence":0.9', '"confidence":' + str(huge))
        assert json.loads(raw)["confidence"] == huge
        cache.get.return_value = raw

        result = asyncio.run(svc.handle(req))
        cache.get.assert_called_once_with(key)
        assert result.cached is False
        assert result.response == "fresh fallback"
        assert result.confidence == 0.9

    @pytest.mark.parametrize(
        "huge", [10**309, -(10**309), 10**400], ids=["1e309", "-1e309", "1e400"]
    )
    def test_huge_integer_confidence_cannot_be_seeded(
        self, huge, mock_memory_service, mock_config
    ):
        trusted = _TrustedCacheContext()
        svc = ChatService(
            orchestrator=MagicMock(),
            memory_service=mock_memory_service,
            hot_cache=MagicMock(),
            routing_policy_fn=select_route,
            config=mock_config,
            cache_context_resolver=trusted,
        )
        assert svc.hot_cache_entry(
            trusted.request("q"), "a", confidence=huge, origin_source="llm", route_type="llm"
        ) is None

    @pytest.mark.parametrize("confidence", [0, 1, 0.0, 1.0, 0.81])
    def test_boundary_confidences_round_trip_exactly(
        self, confidence, mock_memory_service, mock_config
    ):
        """Exact 0 and 1 stay valid; a valid original 1.0 is kept, not inflated."""
        trusted = _TrustedCacheContext()
        cache = MagicMock()
        svc = ChatService(
            orchestrator=MagicMock(),
            memory_service=mock_memory_service,
            hot_cache=cache,
            routing_policy_fn=select_route,
            config=mock_config,
            cache_context_resolver=trusted,
        )
        req = trusted.request("What is varroa?")
        entry = svc.hot_cache_entry(
            req, "stored", confidence=confidence, origin_source="llm", route_type="llm"
        )
        assert entry is not None
        cache.get.return_value = entry[1]
        result = asyncio.run(svc.handle(req))
        assert result.cached is True
        assert result.confidence == float(confidence)

    _CONFLICTING_FIELD_VALUES = {
        "format": '"wd.chat_hot_cache.v2"',
        "key": '"v3:' + "0" * 64 + '"',
        "response": '"FORGED-ANSWER"',
        "confidence": "1.0",
        "origin_source": '"forged"',
        "route_type": '"forged"',
    }

    @pytest.mark.parametrize("order", ["conflict_first", "conflict_last"])
    @pytest.mark.parametrize(
        ("field", "raw_key"),
        [
            ("format", '"format"'),
            ("key", '"key"'),
            ("response", '"response"'),
            ("confidence", '"confidence"'),
            ("confidence", r'"\u0063onfidence"'),  # JSON escape, decodes to "confidence"
            ("origin_source", '"origin_source"'),
            ("route_type", '"route_type"'),
        ],
        ids=[
            "format", "key", "response", "confidence", "escaped_confidence",
            "origin_source", "route_type",
        ],
    )
    def test_repeated_json_key_in_cached_value_is_a_miss(
        self, field, raw_key, order, mock_orchestrator, mock_memory_service, mock_config
    ):
        """A repeated (decoded) key is rejected whichever copy comes first."""
        trusted = _TrustedCacheContext()
        cache = MagicMock()
        mock_orchestrator.handle_task.return_value = AgentResult(
            agent_id="a1", response="fresh fallback", confidence=0.9,
            latency_ms=10.0, source="llm",
        )
        svc = ChatService(
            orchestrator=mock_orchestrator,
            memory_service=mock_memory_service,
            hot_cache=cache,
            routing_policy_fn=select_route,
            config=mock_config,
            cache_context_resolver=trusted,
        )
        req = trusted.request("What is varroa?")
        key, valid = svc.hot_cache_entry(
            req, "stored answer", confidence=0.9, origin_source="llm", route_type="llm"
        )
        # Control: the untouched value is a hit with its own numbers.
        cache.get.return_value = valid
        control = asyncio.run(svc.handle(req))
        assert control.cached is True
        assert control.response == "stored answer" and control.confidence == 0.9

        pair = raw_key + ":" + self._CONFLICTING_FIELD_VALUES[field]
        assert valid.startswith("{") and valid.endswith("}")
        raw = (
            "{" + pair + "," + valid[1:]
            if order == "conflict_first"
            else valid[:-1] + "," + pair + "}"
        )
        assert field in json.loads(raw)  # the plain parser accepts it (last wins)
        if raw_key.startswith('"\\'):
            assert "\\u0063onfidence" in raw  # the escape reaches the parser
        cache.get.return_value = raw

        result = asyncio.run(svc.handle(req))
        assert cache.get.call_args.args == (key,)
        assert result.cached is False
        assert result.response == "fresh fallback"
        assert result.confidence == 0.9
        assert "FORGED-ANSWER" not in json.dumps(result.route_stage_trace)

    def test_hit_keeps_stored_confidence(self, mock_memory_service, mock_config):
        trusted = _TrustedCacheContext()
        cache = MagicMock()
        svc = ChatService(
            orchestrator=MagicMock(),
            memory_service=mock_memory_service,
            hot_cache=cache,
            routing_policy_fn=select_route,
            config=mock_config,
            cache_context_resolver=trusted,
        )
        req = trusted.request("What is varroa?")
        _, cache.get.return_value = svc.hot_cache_entry(
            req, "stored", confidence=0.81, origin_source="llm", route_type="llm"
        )
        result = asyncio.run(svc.handle(req))
        assert result.cached is True
        assert result.response == "stored"
        assert result.confidence == 0.81

    def test_entry_cannot_be_built_for_untrusted_or_unscoreable_values(
        self, mock_memory_service, mock_config
    ):
        trusted = _TrustedCacheContext()
        svc = ChatService(
            orchestrator=MagicMock(),
            memory_service=mock_memory_service,
            hot_cache=MagicMock(),
            routing_policy_fn=select_route,
            config=mock_config,
            cache_context_resolver=trusted,
        )
        good = trusted.request("q")
        for confidence in (float("nan"), float("inf"), -0.1, 1.01, True, "0.9", None):
            assert svc.hot_cache_entry(
                good, "a", confidence=confidence, origin_source="llm", route_type="llm"
            ) is None
        assert svc.hot_cache_entry(
            trusted.request("q", source_revision="rev-9"),
            "a", confidence=0.9, origin_source="llm", route_type="llm",
        ) is None

    def test_http_request_without_verified_context_bypasses(
        self, mock_memory_service, mock_config
    ):
        from waggledance.adapters.http.routes.chat import ChatHttpRequest

        svc, trusted, events, store, _ = self._zeta_world(
            mock_memory_service, mock_config
        )
        self._prime(svc, trusted, events)
        stored = dict(store)
        dto = ChatHttpRequest(
            query="Zeta sample", language="en", profile="HOME", user_id="user-1"
        ).to_dto()
        for _ in range(3):
            result = self._handle(svc, dto)
            assert result.cached is False and result.response == "7"
        assert events == ["resolve", "source"] * 3
        assert store == stored

    def test_scope_and_user_twins_never_share_entries(
        self, mock_memory_service, mock_config
    ):
        """A-only access twin: scope B or another user never sees scope A."""
        trusted = _TrustedCacheContext(
            profile="FACTORY", authorization_scope="scope:A-only",
            source_revision="rev-42", user_id="principal-a",
        )
        cache, _ = self._make_backing_cache()
        orch = MagicMock()

        async def _handle_task(task, route):
            resp = (
                "A_ONLY_DATA"
                if trusted.context["authorization_scope"] == "scope:A-only"
                and trusted.context["user_id"] == "principal-a"
                else "RESTRICTED_VIEW"
            )
            return AgentResult(
                agent_id="a1", response=resp, confidence=0.95,
                latency_ms=10.0, source="llm",
            )

        orch.handle_task = AsyncMock(side_effect=_handle_task)
        svc = ChatService(
            orchestrator=orch,
            memory_service=mock_memory_service,
            hot_cache=cache,
            routing_policy_fn=select_route,
            config=mock_config,
            cache_context_resolver=trusted,
        )
        query = "Show classified batch status"
        for _ in range(3):
            r_a = self._handle(svc, trusted.request(query))
        trusted.context["authorization_scope"] = "scope:B-only"
        r_b = self._handle(svc, trusted.request(query))
        trusted.context["authorization_scope"] = "scope:A-only"
        trusted.context["user_id"] = "principal-b"
        r_other_user = self._handle(svc, trusted.request(query))
        assert r_a.cached is True and r_a.response == "A_ONLY_DATA"
        assert r_b.cached is False and r_b.response == "RESTRICTED_VIEW"
        assert r_other_user.cached is False
        assert r_other_user.response == "RESTRICTED_VIEW"

    def test_all_write_sites_use_one_verified_key_and_hide_raw_query(
        self, mock_orchestrator, mock_memory_service, mock_config
    ):
        """Solver, hybrid retrieval and orchestrator writes share one v3 key form."""
        cache, store = self._make_backing_cache()
        trusted = _TrustedCacheContext()
        mock_orchestrator.handle_task.return_value = AgentResult(
            agent_id="a1",
            response="llm answer",
            confidence=0.95,
            latency_ms=10.0,
            source="llm",
        )
        hybrid = MagicMock()
        hybrid.enabled = True
        hybrid.is_authoritative = True
        hybrid.retrieve = AsyncMock(return_value=HybridTraceResult(
            retrieval_mode="hybrid:authoritative",
            route_source="cell:math+global",
            answered_by_layer="local_faiss",
            hits=[HybridHit("d1", "authoritative hybrid answer", 0.93, "local_faiss", "math")],
            cell_id="math",
        ))
        svc = ChatService(
            orchestrator=mock_orchestrator,
            memory_service=mock_memory_service,
            hot_cache=cache,
            routing_policy_fn=select_route,
            config=mock_config,
            hybrid_retrieval=hybrid,
            cache_context_resolver=trusted,
        )
        svc._hybrid_observer = MagicMock()
        svc._hybrid_observer.record_candidate = AsyncMock()
        llm_svc = ChatService(
            orchestrator=mock_orchestrator,
            memory_service=mock_memory_service,
            hot_cache=cache,
            routing_policy_fn=select_route,
            config=mock_config,
            cache_context_resolver=trusted,
        )

        async def _run():
            hits = {}
            for name, service, query, revision in (
                ("solver", svc, "what is 2 + 2?", "rev-s1"),
                ("hybrid", svc, "statistics summary SECRET_HYBRID_TOKEN", "rev-h1"),
                ("llm", llm_svc, "explain beekeeping SECRET_LLM_TOKEN", "rev-l1"),
            ):
                trusted.context["source_revision"] = revision
                req = trusted.request(query)
                await service.handle(req)
                await service.handle(req)
                hits[name] = (req, await service.handle(req))

            # A direct call without a request and binding never writes.
            writes_before = cache.set.call_count
            await svc._try_hybrid_retrieval(
                "direct query", "stats", "en", "legacy_key", 0.0, "HOME"
            )
            return hits, writes_before, cache.set.call_count

        hits, writes_before, writes_after = asyncio.run(_run())
        for _, result in hits.values():
            assert result.cached is True
        assert hits["solver"][1].confidence == 0.95
        assert hits["hybrid"][1].confidence == 0.93
        assert hits["llm"][1].confidence == 0.95
        assert writes_after == writes_before
        assert len(store) == 3

        origins = set()
        for key, value in store.items():
            assert re.fullmatch(r"v3:[0-9a-f]{64}", key), key
            entry = json.loads(value)
            assert entry["key"] == key
            origins.add((entry["origin_source"], entry["route_type"]))
            for private in (
                "SECRET_HYBRID_TOKEN", "SECRET_LLM_TOKEN", "scope:home", "rev-s1", "HOME",
            ):
                assert private not in key
        assert origins == {
            ("solver", "solver"),
            ("local_faiss", "hybrid_retrieval"),
            ("llm", "llm"),
        }
