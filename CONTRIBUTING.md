# Contributing to WaggleDance

## Setup

Clone the repo and install the base dependencies.

```bash
git clone https://github.com/Ahkeratmehilaiset/waggledance-swarm.git
cd waggledance-swarm
python -m pip install -r requirements.txt
```

### Stub quick start

Run the stub from the checkout without Ollama or ChromaDB.

```bash
python -m waggledance.adapters.cli.start_runtime --stub
```

### Production setup

Install the ChromaDB extra for the default persistent vector store. Install
Ollama, pull the four models used by the environment validator, then run it.

```bash
python -m pip install ".[chroma]"
ollama pull phi4-mini
ollama pull llama3.2:1b
ollama pull nomic-embed-text
ollama pull all-minilm
python tools/waggle_restore.py
```

## Running Tests

### Legacy tests (subprocess-based):
```bash
python tests/run_all.py --skip-ollama
```

### Pytest suites:
```bash
# Unit + core + app + contracts
python -m pytest tests/unit/ tests/unit_core/ tests/unit_app/ tests/contracts/ -v

# Integration
python -m pytest tests/integration/ -v

# Combined unit, core, application, contract and integration subset
python -m pytest tests/unit/ tests/unit_core/ tests/unit_app/ tests/contracts/ tests/integration/ -q
```

CI runs the full `tests/` tree and a separate Mind selection. The exact commands
are in the [CI workflow](.github/workflows/ci.yml).

### Compile check:
```bash
python -m compileall core memory web waggledance backend integrations tests -q
```

## Runtime

### Legacy runtime:
```bash
python start.py
```

### New hexagonal runtime:
```bash
python -m waggledance.adapters.cli.start_runtime --stub    # stub mode (no Ollama)
python -m waggledance.adapters.cli.start_runtime           # production mode
```

## Architecture

- `core/` — Legacy brain layer (memory_engine, chat_handler, etc.)
- `waggledance/` — New hexagonal architecture
  - `core/domain/` — Pure domain models (dataclasses)
  - `core/ports/` — Protocol interfaces
  - `core/orchestration/` — Routing, scheduling
  - `core/policies/` — Confidence, fallback, escalation
  - `adapters/` — Port implementations (SQLite, Ollama, HTTP)
  - `application/` — Services and use cases

## Adding Agents

1. Create `agents/<id>/core.yaml`. Use the directory name as `header.agent_id`,
   set `header.agent_name`, and list the supported `profiles`. See the
   [air quality agent](agents/air_quality/core.yaml) for a working example.
2. Add routing keywords in `core/hive_routing.py` under `WEIGHTED_ROUTING`
3. Write tests in `tests/`

## Benchmarks

Run the route-matching benchmark (30 queries):
```bash
python tools/run_benchmark.py --yaml configs/benchmarks.yaml
```
Artifacts saved to `data/benchmark_v1_18.json` and `data/benchmark_v1_18_summary.md`.

Run shadow validation (legacy vs hex routing comparison, 75 queries):
```bash
python tools/run_shadow_validation.py
```

## Stub Mode (No GPU / No Ollama)

The hexagonal runtime supports a `--stub` mode for development without Ollama:
```bash
python -m waggledance.adapters.cli.start_runtime --stub
```
In stub mode:
- `StubLLMAdapter` returns canned responses (no GPU needed)
- `InMemoryTrustStore` replaces SQLiteTrustStore
- `InMemoryVectorStore` replaces ChromaDB
- All port contracts are honored — tests pass identically

## Pull Requests

- Run `python tools/select_affected_tests.py --changed-from-git origin/main`
  for committed branch changes, or use `--files <changed paths>` for local edits.
  Run the selected pytest files before submitting. If the selector prints
  `FULL SUITE`, run the full CI test selection locally.
- Keep PRs focused on a single concern
- Include test coverage for new features
- Update CHANGELOG.md for user-visible changes
