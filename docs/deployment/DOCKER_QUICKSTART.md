# Docker Quickstart - WaggleDance

This document describes the current Docker truth boundary for
WaggleDance.

Build from the checkout you intend to run. A Git release tag, the image
digest, and the package version reported by `/version` identify different
things. The image source defines the package version in `pyproject.toml`.
Use a digest from a release receipt when selecting a published image.

## Prerequisites

* Docker Engine with the Compose v2.24 or newer plugin, or Docker Desktop
  with that Compose version. Check with `docker compose version`.
* The CPU quickstart needs no local `.env`, model, GPU or provider account.
* Build requires access to the base image and its package repositories.

## CPU quickstart

From the checkout, run the same Compose command as the Ubuntu Docker smoke:

```bash
docker compose -f docker-compose.yml -f docker-compose.no-llm.yml up --build --wait --wait-timeout 120
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1:8000/version
```

Open [the hologram view](http://127.0.0.1:8000/hologram) or
[the API docs](http://127.0.0.1:8000/docs) on the same host.
`/health` reports process liveness. `/ready` reports component readiness
and can return HTTP 503. The no-LLM overlay starts `--stub`, which
substitutes the model adapter and uses an in-memory vector store. Use
this path for an installation smoke or demo.

Stop the CPU quickstart with:

```bash
docker compose -f docker-compose.yml -f docker-compose.no-llm.yml down
```

## Build the image

```bash
docker build -t waggledance:local .
```

The single-stage image uses `python:3.13-slim` and installs
`requirements-ci.txt`. It runs `python -m waggledance.adapters.cli.start_runtime`.
The Windows/CUDA lock file is not the Docker install source.

The Ubuntu Docker smoke also boots this module with `--stub` in a standalone
container with networking disabled and verifies its HTTP responses from
inside the container. It checks `/version` against `pyproject.toml` and
verifies that synthetic local audit and bridge files are absent from the
image.

## Reproduce Solver Scale Locally

The solver-scale proof uses synthetic deterministic descriptors. It is
not a claim about a 10k human-authored corpus.

```bash
python tools/run_solver_scale_proof.py \
  --out-dir .codex-audit/docker_readme_solver_scale_10k \
  --descriptors 10000 \
  --lookup-pass-count 1000
```

Latest local claim audit on this laptop:

* 10,000 descriptors: 1,000/1,000 capability hits, zero FIFO fallback,
  zero miss, warm p99 0.0497 ms.
* 50,000 descriptors: 2,000/2,000 capability hits, zero FIFO fallback,
  zero miss, warm p99 0.2198 ms.
* 50,000 cold lookup p99 was 354.8117 ms, so do not claim all 50k
  lookup paths are low-latency.

## Reproduce Mined Solver Dispatch

```bash
python tools/run_phase18c_mined_solver_runtime_dispatch_proof.py \
  --out-dir .codex-audit/docker_readme_mined_solver_dispatch
```

Expected current shape:

* 30 runtime signals -> 14 candidates.
* 6 allowlisted candidates registered.
* 8 non-allowlisted candidates rejected.
* 18/18 dispatch cases pass across the six low-risk families.
* Provider jobs delta = 0.
* Builder jobs delta = 0.

## Reproduce 2D Branch-Isolation Baseline

```bash
python tools/run_branch_isolation_benchmark.py \
  --db .codex-audit/docker_readme_branch_isolation.sqlite \
  --out-json .codex-audit/docker_readme_branch_isolation.json \
  --repeats 3 \
  --probe-events 200 \
  --hot-events 1000 \
  --uniform-events-per-branch 80 \
  --cold-flood-events-per-branch 120
```

This benchmark is a bottleneck detector. It does not prove sharding or
3D topology. Latest local audit:

* idle p99: 10.5245 ms
* single-hot cross-branch p99: 29.5368 ms (2.806x degradation)
* adversarial cold-flood p99: 128.5763 ms (12.217x degradation)

## Compose with Ollama

Plain `docker compose up -d` now starts only WaggleDance. It uses the
production command and an external Ollama service. Configure `OLLAMA_HOST`
for a service and models reachable from the container. The default
`http://host.docker.internal:11434` uses Docker's host gateway mapping.
On Linux, ensure Ollama listens on an interface the container can reach.

To start the bundled CPU Ollama service, add the Ollama overlay:

```bash
docker compose -f docker-compose.yml -f docker-compose.ollama.yml up -d ollama
docker compose -f docker-compose.yml -f docker-compose.ollama.yml exec ollama ollama pull phi4-mini
docker compose -f docker-compose.yml -f docker-compose.ollama.yml exec ollama ollama pull llama3.2:1b
docker compose -f docker-compose.yml -f docker-compose.ollama.yml exec ollama ollama pull nomic-embed-text
docker compose -f docker-compose.yml -f docker-compose.ollama.yml exec ollama ollama pull all-minilm
docker compose -f docker-compose.yml -f docker-compose.ollama.yml up -d --build
```

The model names above are the runtime's default prerequisites. Supply the
models configured in your environment if you override those defaults. The
Ollama service accepts requests on the Compose network. It has no
published host port.

With an NVIDIA runtime already configured for Docker, use the same
commands with `-f docker-compose.gpu.yml` added after the Ollama overlay
and before the command. The GPU overlay adds NVIDIA device reservations.
The Ubuntu CPU smoke validates both overlay configurations and boots the
no-LLM path. It does not start the optional Ollama variants or pull models.

The Compose base reads `.env` when present. For a deployment using the
default image, keep the non-persistent backend or build a derived Chroma
image as described below.

### Vector backend under Compose

The compose service sets:

```yaml
- WAGGLE_VECTOR_BACKEND=${WAGGLE_VECTOR_BACKEND-inmemory}
- CHROMA_DIR=${CHROMA_DIR-/app/data/chroma_data}
```

The **single dash** is required, and the distinction from `:-` is the
whole point:

| Your environment | Container receives | Result |
| --- | --- | --- |
| unset | `inmemory` | non-persistent; the documented Compose default |
| `WAGGLE_VECTOR_BACKEND=chroma` | `chroma` | preserved; needs a derived image (below) |
| `WAGGLE_VECTOR_BACKEND=` (empty) | empty | **preserved and rejected at startup** |

`${VAR:-default}` would treat that explicit empty value as unset and
silently select the non-persistent backend. `${VAR-default}` defaults only
when the variable is genuinely **unset**, so an empty value survives and
the runtime refuses it as an unknown backend. Silent selection of a
non-persistent store is exactly what the fail-closed contract forbids.

A hard `WAGGLE_VECTOR_BACKEND=inmemory` entry would be wrong for a
different reason: values under `environment:` take precedence over
`env_file:`, so a literal pin would override an operator who asked for
`chroma` without any error at all.

`tests/test_chroma_opt_in_truth.py` rejects both the literal pin and the
`:-` form.

### Chroma under Docker requires a derived image

Setting `WAGGLE_VECTOR_BACKEND=chroma` is **not sufficient** in Docker.
The image installs `requirements-ci.txt`, which intentionally omits
`chromadb`, so the runtime fail-closes at startup with a `RuntimeError`
naming the install command. Env alone cannot conjure the package.

To run Chroma in Docker, build a derived image that adds the extra from
the **checkout** (not the package index, so you install the code you are
actually running):

```bash
docker build -t waggledance:chroma - <<'DOCKERFILE'
FROM waggledance:local
RUN pip install --no-cache-dir .[chroma]
DOCKERFILE

docker run --rm -p 127.0.0.1:8000:8000 \
  --add-host host.docker.internal:host-gateway \
  -e WAGGLE_VECTOR_BACKEND=chroma -e CHROMA_DIR=/app/data/chroma_data \
  -v waggledance-chroma:/app/data waggledance:chroma
```

This optional recipe starts the production runtime and expects reachable
Ollama. The base Compose file builds the stock image. Running it with
`WAGGLE_VECTOR_BACKEND=chroma` does not select the derived image.

**Where the store lands.** The runtime default `CHROMA_DIR` is
`./chroma_data`, which under `WORKDIR /app` resolves to `/app/chroma_data`
— a path **no** compose volume covers, so the store would be lost on
container replacement. The compose service therefore sets
`CHROMA_DIR=/app/data/chroma_data`, which sits inside the existing
`./data:/app/data` bind mount and survives replacement. If you override
`CHROMA_DIR`, keep it under a mounted path.

### Plain `docker run`

`docker run` does not read `docker-compose.yml`, so it inherits no
default from it. With no `WAGGLE_VECTOR_BACKEND` set, the runtime default
is `chroma`, and on the stock image that **fail-closes** at startup. Pass
the backend explicitly:

```bash
docker run --rm -p 127.0.0.1:8000:8000 \
  --add-host host.docker.internal:host-gateway \
  -e WAGGLE_VECTOR_BACKEND=inmemory waggledance:local
```

## Profiles

* **Profile S**: fully offline / local-first. No cloud provider SDKs
  should leak into import state on the disabled path.
* **Profile L**: opt-in cloud path. PII redaction is required before
  provider dispatch; `AcceptPiiToCloud=False` is the hard default.

## Known Limits

* Project image publication targets GHCR.
* ARM builds are not verified.
* Persistent runtime volumes are operator-managed; the default container
  filesystem is ephemeral.
* Compose injects `inmemory` when the variable is unset, so semantic
  memory is **not persistent** out of the box. That is Compose supplying a
  value, not the runtime falling back. Chroma in Docker needs a derived
  image with the `[chroma]` extra and a volume-backed `CHROMA_DIR`, not
  just an environment variable.
* 3D hex topology and per-cell DB sharding are not part of this Docker
  surface.

## Historical Docker Evidence

The first stable Docker contract was verified in Phase 16F:

* Docker Desktop 4.71.0 / Engine 29.4.1.
* `--network none`.
* Corpus 104.
* All four canonical proofs and the autonomy_growth smoke suite passed
  in the rebuilt image.

Historical evidence remains under:

* `docs/runs/phase16f_docker_stable_gate_2026_05_03/docker_build.md`
* `docs/runs/phase16f_docker_stable_gate_2026_05_03/docker_runtime_proofs.md`
