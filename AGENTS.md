# DigDeeper Local — Agent Guide

DigDeeper Local is a **100% local** DJ set analyzer, streaming catalog indexer, audio similarity engine, and DJ set planning workspace inspired by digdeeper.fm and tuned for consumer hardware. No Docker and no mandatory cloud backend; audio preview indexing runs locally in memory (with an optional, explicitly user-triggered Google Colab pilot bundle for offloading heavy catalog batches).

## Mandatory Workflow, Gates & Enforcement Rules

**NON-NEGOTIABLE REQUIREMENTS FOR EVERY AGENT WORKING ON THIS REPOSITORY:**

### 1. Mandatory Skill-Driven Delivery Workflow (`.agent/skills/`)

Agents MUST follow the repository's Superpowers workflow skills rather than improvising ad-hoc changes:

- **Session entry**: Invoke `using-superpowers` before responding or exploring; follow `receiving-code-review` on feedback (technical verification over performative agreement — **never** write `"You're absolutely right!"` or blindly agree).
- **Features & non-trivial behavior changes**:
  1. `brainstorming` (plus `grilling` when design branches need stress-testing) → write spec to `docs/superpowers/specs/YYYY-MM-DD-<topic>-design.md`.
  2. `writing-plans` → write task-by-task plan to `docs/superpowers/plans/YYYY-MM-DD-<topic>.md`.
  3. Independent spec/plan audit recorded under `docs/superpowers/reviews/` when introducing high-risk or multi-phase changes.
  4. `using-git-worktrees` → isolate feature work off `master` (never start feature implementation directly on `master` without explicit consent).
  5. `subagent-driven-development` (recommended) or `executing-plans` + `test-driven-development` (strict `RED → watch fail → GREEN → REFACTOR`).
  6. `requesting-code-review` (per-task + whole-branch review) → `verification-before-completion` → `finishing-a-development-branch` (clean merge/PR/cleanup, no orphaned worktrees or uncommitted leftovers).
- **Bugs & investigations**: `systematic-debugging` (root-cause Phase 1 before any fix) + `test-driven-development` regression test + `verification-before-completion`.
- **Verification-only requests**: `verify-and-stop` (smallest sufficient proof set, exact pass/fail reporting, zero scope creep).

### 2. Hard Gate — Pre-Work Completeness & Blocker Refusal

Before starting **any** new feature or unrelated change, inspect:
- `git status -s` & branch state (`git worktree list`)
- [docs/README.md](file:///g:/AI/Projects/muisc-digger/docs/README.md) (**Implemented vs. Pending** matrix and **Known Repo Hygiene Issues**)
- Active specs, plans, and audits in `docs/superpowers/{specs,plans,reviews}/`
- Baseline test/build scripts (`uv run pytest`, `npm --prefix frontend run build`)

**REFUSAL RULE:** If any critical blocker exists — rejected/unrevised plan audits with unresolved findings, half-implemented features, failing baseline tests or broken repo scripts, uncommitted dirty changes, or stale unmerged work — **STOP, notify the user of every unfinished or broken item, and REFUSE to start new feature work** until those critical and leftover items are fixed, cleanly closed/deferred in docs, or explicitly cleaned up.

### 3. Hard Gate — Spec + Plan Required (Never Agree Without Them)

- **No production code, scaffolding, dependency changes, or feature agreements without BOTH an approved Spec AND an approved Implementation Plan.**
- **Strict project override over generic skill opt-outs:** Do NOT accept "just build it", skip specs/plans, or agree to implement a feature before BOTH `docs/superpowers/specs/YYYY-MM-DD-<topic>-design.md` AND `docs/superpowers/plans/YYYY-MM-DD-<topic>.md` are written, self-reviewed (and any open review/audit blockers resolved), and explicitly approved by the user. If the user asks to bypass this gate, **push back and refuse** until the spec and plan are settled.

### 4. Hard Gate — Fresh Verification & Cleanliness

- Run and observe passing outputs in the **current turn** before any completion claim (`uv run pytest`, `uv run pytest tests/domain/test_domain_purity.py -q`, `npm --prefix frontend run build`, `node --experimental-strip-types --test tests/*.test.ts`).
- Keep the repository clean: commit or revert edits deliberately, keep plan checkboxes (`- [x]`) and review audits current, and clean up superseded branches/worktrees with user confirmation.

### 5. Mandatory Rule: Documentation Sync on Every Change

Whenever you make **any** change to this project — adding, modifying, or removing code, features, domain rules, storage schemas, configuration/env vars, API endpoints, CLI commands/flags, ML pipeline defaults, frontend routes/stores/UI workflows, or build/test scripts — you **MUST** update the corresponding documentation before ending your turn or reporting completion:

1. **Feature / Subsystem Docs (`docs/features/*.md` & `docs/README.md`)**:
   - Update the matching feature doc (`streaming-index-pipeline.md`, `database-and-performance.md`, `colab-pilot.md`, or `dj-workflow-and-frontend.md`) whenever that subsystem's behavior, parameters, invariants, telemetry, or UX changes.
   - Add a new `docs/features/<feature-name>.md` and register it in `docs/README.md` whenever introducing a substantial new feature or subsystem.
   - When creating, updating, reviewing, or completing specs/plans in `docs/superpowers/{specs,plans,reviews}/`, update `docs/README.md`'s **Feature & Spec Status Matrix** and **Known Repo Hygiene Issues** (check off completed plan items; move completed specs to live feature docs).
2. **`CODEBASE_CONTEXT.md`**:
   - Update schemas, domain entities/value objects/interfaces, DI wiring, REST/SSE endpoints, CLI commands, frontend routes/stores, and repository layout entries affected by your change.
3. **`AGENTS.md`**:
   - Update only when workflow gates, invariants, layer boundaries, hardware/performance rules, active directory layout, `.env` contracts, or primary dev/test commands change. Keep `AGENTS.md` concise; put deep implementation details in `CODEBASE_CONTEXT.md` or `docs/features/*.md`.
4. **Accuracy Gate**:
   - Document **only** verified code, paths, defaults, schemas, and commands actually run/observed. Never leave stale defaults, unverified script names, or unimplemented specs described as shipped behavior.

## Current System State

All core backend, ML, CLI, API, and frontend workspaces listed below are **implemented**:

- **Domain (`backend/src/domain/`)**: Stdlib-only entities (`Track`, `SeedArtist`, `DJSet`, `SetPassage`, `AudioBuffer`, `SearchFilter`, `PlannedSet`, analytics snapshots), validated frozen value objects (`BPM`, `CamelotKey`, `TimeRange`, `EmbeddingVector`, `HardwareInfo`), focused ABCs, and pure use cases (`IndexCatalog`, `DigSimilarTracks`, `VibeSearch`, `AnalyzeDJSet`, `FindSimilarForSet`, `DJSetHelper`, `DownloadTracks`, `ManageCatalog`, `FetchArtistTracks`, `BuildSeedList`, `CrawlITunesSeeds`, `FetchCatalogMetadata`, `ImportLocalLibrary`).
- **Data (`backend/src/data/`)**:
  - `datasources/local/`: `SQLiteClient` (WAL + 2-connection read pool + additive indexes), `LanceDBClient` (deferred IVF-PQ maintenance, `track_vectors` + `set_vectors`), local library scanner.
  - `datasources/remote/`: iTunes (18 req/min token bucket), Deezer crawler, yt-dlp set downloader, Shazam client (circuit breaker), AMDL Playwright track downloader.
  - `ml/`: `FFmpegAudioDecoder` (`-threads 1`, RAM pipes), `LibrosaFeatureExtractor` (thread-pinned worker pool), `ClapAudioEmbedder` (`laion/clap-htsat-unfused`, FP16 CUDA, Auto window batching + OOM backoff), `SetSegmenter`, `HardwareProbe`.
  - `colab_pilot/`: opt-in Colab indexing export/import, isolated `storage_guard.py`, portable `worker.py`, manifest ledger, `DiskWriteMonitor`.
- **Presentation (`backend/src/presentation/`)**:
  - `cli/`: Typer + Rich `dig` CLI (indexing, repair, similarity search, DJ set analysis, download, seed curation, library management, FastAPI server, `dig pilot` subcommands).
  - `api/`: FastAPI REST + SSE server (`JobManager` single-job runner with Turbo overrides), serving the built SPA from `frontend/dist`.
- **Frontend (`frontend/src/`)**: React 19, TypeScript, Vite 6, Tailwind 4, Zustand 5, React Router 7 ("Octave Editorial" UI) with 7 routes (`/`, `/dig`, `/builder`, `/mix`, `/library`, `/pipeline`, `/settings`), persistent `PlayerDock`, `SetCrateDrawer`, and keyboard shortcuts.
- **Artist triage, exact cleanup and fetch guard**: `docs/superpowers/specs/2026-11-28-artist-triage-cleanup-and-fetch-guard-design.md` is **implemented** (all four phases, `1df1d59`; rollout pending). `docs/README.md` holds the current Implemented vs. Pending matrix; read it before building on or around any spec.

## Context Pointers (Read Before Modifying Subsystems)

- [docs/README.md](file:///g:/AI/Projects/muisc-digger/docs/README.md) — Agent onboarding guide, file-to-doc map, Implemented vs. Pending matrix, and doc-update triggers.
- [CODEBASE_CONTEXT.md](file:///g:/AI/Projects/muisc-digger/CODEBASE_CONTEXT.md) — Full architectural contract, SQLite/LanceDB schemas, REST/SSE endpoints, CLI commands, and frontend module reference.
- [docs/features/streaming-index-pipeline.md](file:///g:/AI/Projects/muisc-digger/docs/features/streaming-index-pipeline.md) — Overlapped 3-stage `IndexCatalog` pipeline, `ClapAudioEmbedder` Auto batching, `LibrosaFeatureExtractor` worker pinning, atomic two-store upserts, Turbo preset, `dig repair-features`, and `bench_index_pipeline.py`.
- [docs/features/database-and-performance.md](file:///g:/AI/Projects/muisc-digger/docs/features/database-and-performance.md) — SQLite WAL/read-pool & indexes, deferred LanceDB vector indexing, 5-min TTL repository caches, split Dashboard & paged Library.
- [docs/features/colab-pilot.md](file:///g:/AI/Projects/muisc-digger/docs/features/colab-pilot.md) — Opt-in Google Colab indexing bundle (`POST /api/pilot/export`, `POST /api/pilot/import`, `import-colab` SSE telemetry, CLI `dig pilot *`, `storage_guard.py`).
- [docs/features/dj-workflow-and-frontend.md](file:///g:/AI/Projects/muisc-digger/docs/features/dj-workflow-and-frontend.md) — Seed curation, Dig/Vibe search, multi-probe DJ set analysis, Set Helper/Builder, AMDL download + range streaming, Octave Editorial React UI.

## Non-Negotiable Architecture

Strict Clean Architecture with source dependencies pointing **inward**:

```text
presentation  ──►  domain  ◄──  data
       ▲                         │
       └──────── container ──────┘
```

- `domain/` owns entities, value objects, abstract interfaces, and use cases. It depends on **nothing** outside the Python standard library.
- `data/` implements the ABCs declared in `domain/interfaces/`. It may depend on `domain/`.
- `presentation/` depends on `domain/` (use cases, entities, interfaces) and presentation schemas/managers — never on concrete `data/` classes directly.
- `backend/src/container.py` is the **Composition Root** and the only place where concrete implementations are imported and wired together (including `pilot_*` static facade helpers and `Container.open_track_repository()` maintenance seams).

### The Domain Dependency Rule

`backend/src/domain/` MUST import **only the Python standard library**.

Forbidden inside `domain/`, without exception:

- Other layers: `data`, `presentation`, `container`, `src.*`.
- Web/HTTP: FastAPI, Starlette, Pydantic, httpx, requests, aiohttp, urllib3, `http`, `urllib`, `socket`.
- ML/audio: PyTorch, torchaudio, transformers, NumPy, SciPy, librosa, soundfile, essentia, madmom, aubio, CLAP, Hugging Face Hub.
- Storage: LanceDB, PyArrow, SQLite (`sqlite3`), SQLAlchemy, Alembic, pandas.
- Integrations: yt-dlp, mutagen, python-dotenv, playwright, any LLM SDK.

Domain rules of thumb:

- Use **relative imports** for all intra-domain imports.
- No I/O, network, database, filesystem reads/writes, subprocesses, clocks, randomness, or framework logging in `domain/`.
- Domain objects are frozen, validated dataclasses. Raise `TypeError` for wrong types and `ValueError` for invalid values.
- Collections exposed by domain objects are immutable tuples or frozensets.

`backend/tests/domain/test_domain_purity.py` enforces this rule via an AST scan and must always pass without weakening assertions.

### SOLID & External Dependencies

- **Single Responsibility**, **Open/Closed**, **Liskov Substitution**, **Interface Segregation** (`IAudioDecoder`, `IAudioEmbedder`, `IAudioFeatureExtractor`, `IFingerprinter`, `ITrackDownloader`, `ITrackRepository`, etc.), and **Dependency Inversion** (use cases depend on ABCs; `container.py` wires concrete adapters).

## Target Hardware and Performance Constraints

Hard engineering constraints for this repository:

| Component | Target | Rule |
|---|---|---|
| CPU | AMD Ryzen 5 5600X (6C / 12T) | Bounded `ProcessPoolExecutor` for BPM/key extraction: default 6 workers (`ANALYSIS_MAX_WORKERS=6`), user-configurable fewer or more without silent clamping back to 6. Pin FFmpeg decode threads (`-threads 1`) and worker BLAS/OpenMP/threadpoolctl threads (`=1`) via `configure_analysis_worker_process()`. |
| GPU | NVIDIA GTX 1660 Super (6 GB VRAM) | PyTorch CUDA FP16 (`torch.inference_mode()` + `torch.amp.autocast("cuda", dtype=torch.float16)`), Hugging Face `laion/clap-htsat-unfused` (512-dim). Support `CLAP_BATCH_SIZE=auto` (starts at 24 10s windows, scales dynamically through `(24, 32, 48, 64, 96, 128, 192, 256)` on >=2% speedup, backs off + latches working cap on OOM, falls back to CPU only when a 1-window GPU pass fails) and explicit manual batch sizes without blanket `<= 32` caps or fixed VRAM pre-allocation. Never switch to `laion/larger_clap_music` (its hub checkpoint ships an untrained audio tower whose embeddings collapse to ~0.99 similarity). |
| RAM | 16 GB DDR4 | Bounded `asyncio.Queue` stages between fetch/decode (`PREVIEW_CONCURRENCY=16`), CPU analysis, and CLAP embedding (`INDEX_TRACK_BATCH_SIZE=16` tracks). Never load full audio datasets or full vector indices into memory. |
| OS | Windows / Linux | Native processes, FFmpeg, Playwright; no Docker containers. |

### Audio, Memory & Storage Rules

- Stream **30-second catalog previews** into RAM and pipe through FFmpeg stdin/stdout (`f32le` 48 kHz mono, `-threads 1`). **Previews are never written to disk**, and PCM buffers are cleared immediately after CLAP inference.
- Full DJ sets are downloaded to disk and decoded **window by window** (`TimeRange` windows).
- Store embeddings as **float16** vectors in disk-backed **LanceDB** (`track_vectors`, `set_vectors`), deferring IVF-PQ index rebuild/optimize to background maintenance (`schedule_index_maintenance` / `ensure_index_up_to_date`), never calling `torch.cuda.empty_cache()` between steady batches (only on CUDA OOM recovery or teardown).
- Commit LanceDB before SQLite finalization (`is_embedded=1`) in `HybridTrackRepository.upsert_many()` with shielded rollback on failure/cancel, and never overwrite existing SQLite `bpm`/`camelot_key` with empty values (`COALESCE` / `NULLIF` guard).
- Models lazy-load on first use — `dig stats` and non-ML CLI/API endpoints must stay instant.
- Keep `pytorch-cu124` in `backend/pyproject.toml` `[tool.uv.sources]` — never replace it with CPU-only wheels.

### iTunes Rate Limits & Catalog Scope

- **Maximum 18 requests per minute** against iTunes metadata endpoints (search, lookup, artist listings), serialized through `TokenBucketRateLimiter` with response caching, deduplication, and exponential backoff + `Retry-After` on 429/5xx.
- Preview downloads remain polite and bounded (`PREVIEW_CONCURRENCY=16` default).
- Catalog scope targets **~75% electronic/club** (`Techno`, `Melodic Techno`, `Progressive House`, `Deep House`, `Afro House`, `Tech House`, `Trance`, `Indie Dance`, `Minimal`, `Drum & Bass`) and **~25% general** (`Pop`, `Hip-Hop`, `Arabic`, `Latin`, `Rock`), defined in `domain/genres.py`.

## Repository Layout

```text
.agent/skills/                   # Repo-local workflow skills (Superpowers delivery & debugging)
.env.example                     # Copy to .env at repo root
AGENTS.md                        # Mandatory rules, architecture, commands, doc-sync gate
CODEBASE_CONTEXT.md              # Full system reference (schemas, APIs, CLI, modules)
docs/
  README.md                      # Agent onboarding & feature doc map
  features/                      # Implemented subsystem guides
  superpowers/{plans,reviews,specs}/ # Design specs (check docs/README.md for status)
notebooks/
  digdeeper_colab_index_pilot.ipynb  # Portable Colab indexing notebook
backend/
  pyproject.toml                 # uv project config (pytorch-cu124 CUDA index, ruff, pytest)
  scripts/bench_index_pipeline.py    # Synthetic benchmark harness for IndexCatalog
  src/
    container.py                 # Composition Root + maintenance/pilot seams
    domain/                      # Pure stdlib entities, value objects, interfaces, use cases
    data/                        # SQLite, LanceDB, remote providers, LLM, ML, colab_pilot, mappers, repos
    presentation/
      api/                       # FastAPI app, JobManager, schemas, REST/SSE routers
      cli/                       # Typer + Rich `dig` CLI
  tests/
    domain/                      # Pure unit tests + test_domain_purity.py
    data/                        # Mocked adapter & Colab pilot tests
    presentation/                # FastAPI route, JobManager, CLI, and race tests
frontend/
  package.json                   # React 19, Vite 6, TS 5.8, Tailwind 4, Zustand 5, React Router 7
  src/                           # Components, Zustand stores, 7 views, typed API client
  tests/                         # Frontend pure logic unit tests
storage/                         # Runtime SQLite, LanceDB, DJ sets, Colab manifests (git-ignored)
```

## Environment

Copy `.env.example` to `.env` at the repository root. Key environment variables include:

- `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_FAST_MODEL`
- `STORAGE_DIR` (resolved relative to repo root by `container.py`)
- `DEVICE=cuda`, `CLAP_BATCH_SIZE=auto`, `INDEX_TRACK_BATCH_SIZE=16`, `ANALYSIS_MAX_WORKERS=6`, `PREVIEW_CONCURRENCY=16`
- Downloader/set settings: `DOWNLOAD_DIR`, `AMDL_*`, `PLAYWRIGHT_*`, `YTDLP_*`

## Commands

### Backend (`cd backend`)

```bash
uv sync                                        # Create .venv with CUDA PyTorch + dev deps
uv run pytest                                  # Run all tests (incl. @pytest.mark.browser Chromium tests)
uv run pytest -m "not browser" -q              # Fast suite without Playwright/built SPA browser tests
uv run pytest -m browser -q                    # Playwright browser race tests (require Chromium + frontend/dist)
uv run pytest tests/domain/test_domain_purity.py -q
uv run dig --help                              # CLI help
uv run dig serve                               # Start FastAPI + React SPA server
uv run dig check-hw                            # Verify ffmpeg / torch / CUDA / VRAM / RAM
uv run dig seed-crawl --electronic-limit 1000 --general-limit 300
uv run dig seed-llm --genre "Melodic Techno & Afro House" --count 100
uv run dig seed-itunes --genre "Afro House" --limit 100 --min-year 2018 --electronic-only
uv run dig fetch-metadata --artists-limit 50
uv run dig fetch-artist "Solomun" --limit 25 --index-now
uv run dig index --limit 500 --track-batch-size 16 --batch-size auto --workers 6 --download-concurrency 16
uv run dig index --turbo                       # High-throughput preset (8 workers, 24 dl, 32 tracks)
uv run dig import-local "D:/Music"
uv run dig repair-features                     # Dry-run missing SQLite BPM/key repair (--apply to write)
uv run dig dig <track_id> --limit 10 --bpm-tolerance 4 --harmonic
uv run dig analyze-set <url_or_path> --shazam-probes 3
uv run dig download <track_id>
uv run dig stats
uv run dig pilot --help                        # Opt-in Colab pilot commands (export, import, verify-search, compare)
uv run python scripts/bench_index_pipeline.py  # Synthetic Phase 2 pipeline benchmark
```

### Frontend (`cd frontend` or `--prefix frontend`)

```bash
npm install
npm run typecheck                              # Runs tsc --noEmit (also available from repo root via npm run typecheck)
npm run build                                  # Runs tsc --noEmit && vite build -> frontend/dist
npm test                                       # Runs node --experimental-strip-types --test tests/*.test.ts
npm run dev                                    # Vite dev server
```

## Testing & Verification Rules

- Maintain test coverage across `backend/tests/{domain,data,presentation}/` and `frontend/tests/`.
- Every domain value object keeps boundary, type, and immutability tests; `CamelotKey` compatibility tests cover exact, relative major/minor, ±1 neighbors, and `12 ↔ 1` wrap-around.
- Never weaken `backend/tests/domain/test_domain_purity.py`.
- Keep domain tests free of network, GPU, FFmpeg, or DB access.
- ML adapter tests use injected fakes (fake ffmpeg runners, tiny fake CLAP models, synthetic sine/click PCM) — never download HuggingFace weights in tests. Remote HTTP tests use `httpx.MockTransport`.
- **Update docs & pass completion gates before finishing**: follow `verification-before-completion` + `finishing-a-development-branch`, keep `docs/README.md` / `CODEBASE_CONTEXT.md` / `AGENTS.md` / `docs/features/*.md` synchronized, and verify `frontend/dist` is rebuilt when running `pytest -m browser` (`test_library_pagination_races.py`).
