# SPDX-License-Identifier: BUSL-1.1
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from waggledance.application.services.hybrid_retrieval_service import (
    HybridRetrievalService,
)


class _Topology:
    def assign_cell(self, intent: str, query: str):
        return SimpleNamespace(
            cell_id="hub",
            neighbors_ring1=["bee_ops"],
            neighbors_ring2=[],
        )

    def stats(self) -> dict:
        return {}


class _LegacyRegistry:
    def __init__(self) -> None:
        self.created: list[str] = []

    def get_or_create(self, name: str):
        self.created.append(name)
        return SimpleNamespace(count=0)

    def stats(self) -> dict:
        return {"created": list(self.created)}


def test_retrieve_does_not_create_missing_faiss_collections_on_read_path() -> None:
    registry = _LegacyRegistry()
    service = HybridRetrievalService(
        faiss_registry=registry,
        topology=_Topology(),
        vector_store=None,
        embed_fn=lambda _query: [1.0],
        enabled=True,
    )

    trace = asyncio.run(service.retrieve("hello", k=1))

    assert registry.created == []
    assert trace.retrieval_mode == "hybrid:shadow"
    assert trace.llm_fallback is True


def test_retrieve_uses_get_existing_collection_when_available() -> None:
    hit = SimpleNamespace(
        doc_id="doc-1",
        text="known answer",
        score=0.95,
        metadata={"source": "test"},
    )

    class Registry:
        def __init__(self) -> None:
            self.lookups: list[str] = []

        def get_existing(self, name: str):
            self.lookups.append(name)
            if name == "cell_hub":
                return SimpleNamespace(count=1, search=lambda _vec, k: [hit])
            return None

        def get_or_create(self, name: str):  # pragma: no cover - must not be used
            raise AssertionError(f"unexpected write-path create for {name}")

        def stats(self) -> dict:
            return {}

    registry = Registry()
    service = HybridRetrievalService(
        faiss_registry=registry,
        topology=_Topology(),
        vector_store=None,
        embed_fn=lambda _query: [1.0],
        enabled=True,
    )

    trace = asyncio.run(service.retrieve("hello", k=1))

    assert registry.lookups == ["cell_hub"]
    assert trace.answered_by_layer == "local_faiss"
    assert trace.hits[0].doc_id == "doc-1"


def _fixture_hit(doc_id: str, text: str, score: float):
    return SimpleNamespace(doc_id=doc_id, text=text, score=score, metadata={})


_LAYER_FIXTURES = {
    "mikä on sillan sulkutila": {
        "local": [_fixture_hit("bridge-status", "Sillan sulkutila on kiinni.", 0.91)],
        "near": [_fixture_hit("bridge-status", "Sillan sulkutila on kiinni.", 0.95)],
        "next": [_fixture_hit("bridge-next", "Seuraava kerros: sulku avautuu kello 18.", 0.82)],
    },
    "what is the bridge lock state": {
        "local": [_fixture_hit("lock-state", "The bridge lock state is closed.", 0.92)],
        "near": [_fixture_hit("lock-state", "The bridge lock state is closed.", 0.96)],
        "next": [_fixture_hit("lock-next", "Next layer: the lock opens at 18:00.", 0.83)],
    },
}


class _LayerRegistry:
    def __init__(self, query: str) -> None:
        self.query = query
        self.searched: list[tuple[str, int]] = []

    def get_existing(self, name: str):
        cell = name[len("cell_") :]

        def search(_vec, k, cell=cell):
            self.searched.append((cell, k))
            rows = _LAYER_FIXTURES.get(self.query, {}).get(cell, [])
            return list(rows[:k]) if k > 0 else []

        return SimpleNamespace(count=1, search=search)

    def get_or_create(self, name: str):
        raise AssertionError(f"unexpected write-path create for {name}")

    def stats(self) -> dict:
        return {}


class _LayerTopology:
    def assign_cell(self, intent: str, query: str):
        return SimpleNamespace(
            cell_id="local",
            neighbors_ring1=["near", "next"],
            neighbors_ring2=[],
        )

    def stats(self) -> dict:
        return {}


def test_retrieve_counts_distinct_hits_across_local_and_neighbor_cells() -> None:
    cases = (
        (
            "mikä on sillan sulkutila",
            ("bridge-status", "bridge-next"),
            (0.95, 0.82),
        ),
        (
            "what is the bridge lock state",
            ("lock-state", "lock-next"),
            (0.96, 0.83),
        ),
    )
    for query, doc_ids, scores in cases:
        registry = _LayerRegistry(query)
        service = HybridRetrievalService(
            faiss_registry=registry,
            topology=_LayerTopology(),
            vector_store=None,
            embed_fn=lambda _query: [1.0],
            enabled=True,
        )

        trace = asyncio.run(service.retrieve(query, k=2))

        assert [item[0] for item in registry.searched] == ["local", "near", "next"]
        assert [hit.doc_id for hit in trace.hits] == list(doc_ids)
        assert [hit.score for hit in trace.hits] == list(scores)
        assert trace.hits[0].source_layer == "neighbor_faiss"
        assert trace.answered_by_layer == "neighbor_faiss"
        assert trace.route_source == "cell:local+ring1"
        assert trace.neighbor_hops_used == 1
        assert trace.local_candidates == 1
        assert trace.neighbor_candidates == 2
        assert trace.llm_fallback is False
        assert trace.global_hit is False

    unsupported = _LayerRegistry("unsupported query with no fixture")
    service = HybridRetrievalService(
        faiss_registry=unsupported,
        topology=_LayerTopology(),
        vector_store=None,
        embed_fn=lambda _query: [1.0],
        enabled=True,
    )

    trace = asyncio.run(service.retrieve("unsupported query with no fixture", k=2))

    assert trace.hits == []
    assert trace.llm_fallback is True
    assert trace.answered_by_layer == "llm"
    assert trace.local_candidates == 0
    assert trace.neighbor_candidates == 0


class _RecordingStore:
    def __init__(self) -> None:
        self.queries: list[str] = []

    async def query(self, *, text: str, n_results: int, collection: str):
        self.queries.append(text)
        return []


class _OverlapRegistry:
    def __init__(self, cells: dict[str, list]) -> None:
        self.cells = cells
        self.searched: list[tuple[str, int]] = []

    def get_existing(self, name: str):
        cell = name[len("cell_") :]
        rows = list(self.cells.get(cell, []))

        def search(vector, k, cell=cell, rows=rows):
            self.searched.append((cell, k))
            if not vector or k <= 0:
                return []
            return list(rows[:k])

        return SimpleNamespace(count=len(rows), search=search)

    def get_or_create(self, name: str):
        raise AssertionError(f"unexpected write-path create for {name}")

    def stats(self) -> dict:
        return {}


def test_neighbor_cell_returns_the_document_behind_a_leading_duplicate() -> None:
    cells = {
        "core": [_fixture_hit("A", "Bee", 0.91)],
        "neighbor": [
            _fixture_hit("A", "Bee", 0.95),
            _fixture_hit("B", "Honey", 0.87),
        ],
    }

    class Topology:
        def assign_cell(self, intent: str, query: str):
            return SimpleNamespace(
                cell_id="core",
                neighbors_ring1=["neighbor"],
                neighbors_ring2=[],
            )

        def stats(self) -> dict:
            return {}

    for query in ("Mitä pesästä tiedetään?", "What do we know about the hive?"):
        registry = _OverlapRegistry(cells)
        store = _RecordingStore()
        service = HybridRetrievalService(
            faiss_registry=registry,
            topology=Topology(),
            vector_store=store,
            embed_fn=lambda _query: [1.0],
            enabled=True,
        )

        trace = asyncio.run(service.retrieve(query, k=2))

        assert registry.searched == [("core", 2), ("neighbor", 2)]
        assert [hit.doc_id for hit in trace.hits] == ["A", "B"]
        assert [hit.score for hit in trace.hits] == [0.95, 0.87]
        assert trace.hits[0].source_layer == "neighbor_faiss"
        assert trace.answered_by_layer == "neighbor_faiss"
        assert store.queries == []
        assert trace.global_hit is False

    unknown_registry = _OverlapRegistry(cells)
    unknown_store = _RecordingStore()
    unknown = HybridRetrievalService(
        faiss_registry=unknown_registry,
        topology=Topology(),
        vector_store=unknown_store,
        embed_fn=lambda query: [] if query == "unknown" else [1.0],
        enabled=True,
    )

    trace = asyncio.run(unknown.retrieve("unknown", k=2))

    assert trace.hits == []
    assert trace.llm_fallback is True
    assert unknown_store.queries == ["unknown"]


def test_ring2_also_fetches_k_candidates_from_each_cell() -> None:
    cells = {
        "core": [_fixture_hit("A", "Bee", 0.91)],
        "near": [_fixture_hit("A", "Bee", 0.90)],
        "far": [
            _fixture_hit("A", "Bee", 0.89),
            _fixture_hit("B", "Honey", 0.86),
        ],
    }

    class Topology:
        def assign_cell(self, intent: str, query: str):
            return SimpleNamespace(
                cell_id="core",
                neighbors_ring1=["near"],
                neighbors_ring2=["far"],
            )

        def stats(self) -> dict:
            return {}

    registry = _OverlapRegistry(cells)
    store = _RecordingStore()
    service = HybridRetrievalService(
        faiss_registry=registry,
        topology=Topology(),
        vector_store=store,
        embed_fn=lambda _query: [1.0],
        enabled=True,
        ring2_enabled=True,
    )

    trace = asyncio.run(service.retrieve("What do we know about the hive?", k=2))

    assert registry.searched == [("core", 2), ("near", 2), ("far", 2)]
    assert [hit.doc_id for hit in trace.hits] == ["A", "B"]
    assert [hit.score for hit in trace.hits] == [0.91, 0.86]
    assert trace.route_source == "cell:core+ring2"
    assert trace.neighbor_hops_used == 2
    assert store.queries == []
