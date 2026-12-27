# DigDeeper Local — Agent Guide

DigDeeper Local is a **100% local** DJ set analyzer, streaming catalog indexer, audio similarity engine, and DJ set planning workspace inspired by digdeeper.fm and tuned for consumer hardware. No Docker and no mandatory cloud backend; audio preview indexing runs locally in memory via PyAV (with an optional, explicitly user-triggered Google Colab pilot bundle for offloading heavy catalog batches).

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
- [docs/README.md](docs/README.md) (**Implemented vs. Pending** matrix and **Known Repo Hygiene Issues**)
- Active specs, plans, and audits in `docs/superpowers/{specs,plans,reviews}/`
- Baseline test/lint/build scripts (`uv run pytest -m "not browser" -q`, `uv run ruff check src tests scripts`, `npm --prefix frontend run lint`, `npm --prefix frontend test`, `npm --prefix frontend run build`)

**REFUSAL RULE:** If any critical blocker exists — rejected/unrevised plan audits with unresolved findings, half-implemented features, failing baseline tests or broken repo scripts, uncommitted dirty changes, or stale unmerged work — **STOP, notify the user of every unfinished or broken item, and REFUSE to start new feature work** until those critical and leftover items are fixed, cleanly closed/deferred in docs, or explicitly cleaned up.

### 3. Hard Gate — Spec + Plan Required (Never Agree Without Them)

- **No production code, scaffolding, dependency changes, or feature agreements without BOTH an approved Spec AND an approved Implementation Plan.**
- **Strict project override over generic skill opt-outs:** Do NOT accept "just build it", skip specs/plans, or agree to implement a feature before BOTH `docs/superpowers/specs/YYYY-MM-DD-<topic>-design.md` AND `docs/superpowers/plans/YYYY-MM-DD-<topic>.md` are written, self-reviewed (and any open review/audit blockers resolved), and explicitly approved by the user. If the user asks to bypass this gate, **push back and refuse** until the spec and plan are settled.

### 4. Hard Gate — Fresh Verification & Cleanliness

- Run and observe passing outputs in the **current turn** before any completion claim (`uv run pytest tests/domain/test_domain_purity.py -q`, `uv run pytest -m "not browser" -q`, `uv run ruff check src tests scripts`, `npm --prefix frontend run lint`, `npm --prefix frontend run typecheck`, `npm --prefix frontend test`, `npm --prefix frontend run build`, and `uv run pytest -m browser -q`).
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

- **Domain (`backend/src/domain/`)**: Stdlib-only entities (`Track` incl. `embed_source`/`maest_embedded`/`style_tags`/`muq_mulan_embedded`/`muq_large_embedded`/`muq_embed_source`, `SeedArtist`, `LikedArtist`, `LikedTrack`, `TrackReference`, `DJSet` incl. `embedding_model`, `Passage`, `AudioBuffer`, `SearchFilter` incl. `style_filter`, `PlannedSet`, `CatalogAnalytics` incl. `styles`/`muq_*`), pure helpers (`audio_sampling.py` `LOCAL_SAMPLE_RATE = 24_000`, `similarity_math.py` `DomainMeans`/symmetry guard/`soft_bpm_bonus`, `taste_hygiene.py`, `genres.py`, `errors.py`), frozen VOs (`BPM`, `CamelotKey`, `TimeRange`, `EmbeddingVector`, `HardwareInfo`), focused ABCs (incl. `MuqTrackEmbedding`, `IStyleEmbedder`, `IAudioEmbedder.offload_to_cpu`/`close`, `IColabWorkTracker.list_outstanding_track_ids(engines=...)`), and pure use cases (`IndexCatalog` 3-model + `sequential_gpu_offload` + `maest_backfill_only`/`muq_backfill_only`, `DigSimilarTracks` `40/30/30` + Domain-Centering + SoftBPM + 6-way fallback, `VibeSearch` `MuQ-MuLan`, `AnalyzeDJSet` `24 kHz`, `FindSimilarForSet` legacy `'clap'` guard, `DJSetHelper` `muq_mulan` + `maest` fallback, `ImportLocalLibrary` 3-model `local_core`).
- **Data (`backend/src/data/`)**:
  - `datasources/local/` & `repositories/`: `SQLiteClient` (WAL + `BEGIN IMMEDIATE` + 2-conn read pool + `PRAGMA user_version` `1..7` + `tracks.{muq_mulan_embedded, muq_large_embedded, muq_embed_source}` + `dj_sets.embedding_model` + guarded JSON1 `style_tags` + `tracks_fts` `FTS5`), `LanceDBClient` (4 active tables: `muq_mulan_vectors` 512d, `muq_large_vectors` 1024d, `maest_vectors` 519d, `set_muq_mulan_vectors` 512d; `include_embed_source`, `compute_domain_means`, dynamic `IvfPq`/`IvfFlat`), `HybridTrackRepository` (multi-store, `upsert_muq_many`, `_vector_epoch` + `_track_taste_ranking_cache` + `_styles_cache`, scoped `reset_embeddings`), `HybridSetRepository` (legacy `'clap'` guards), `CrossProcessCatalogWriteLock` (`filelock.AsyncFileLock`).
  - `datasources/remote/` & `llm/`: iTunes (`<= 18 req/min`), Deezer crawler, online consensus discovery (`ListenBrainzSimilarProvider` + optional `LastFmSimilarProvider` + `CompositeSimilarArtistDiscovery`), `artist_parser.py`, yt-dlp, Shazam, AMDL Playwright, `MultiLLMClient`.
  - `ml/`: `FFmpegAudioDecoder` (`PyAV` in-RAM), `LibrosaFeatureExtractor` (`scipy`), `MuqMulanAudioEmbedder` (`OpenMuQ/MuQ-MuLan-large`, 512d FP32), `MuqLargeAudioEmbedder` (`OpenMuQ/MuQ-large-msd-iter`, 1024d FP32), `MaestAudioEmbedder` (`discogs-maest-30s-pw-129e-519l`, 519d FP32), `_muq_common.py` (all 3 support `offload_to_cpu()` + reload guard; CLAP removed), `SetSegmenter` (`24 kHz`), `SciPySequenceOptimizer`, `HungarianTracklistAligner`, `SklearnTasteEngine` (coverage-gated `maest` >= `0.90`, else `muq_mulan`), `HardwareProbe`.
  - `colab_pilot/`: v2 multi-model bundle (`digdeeper.colab_multi_result.v2` + `digdeeper.colab_maest_result.v1`, `engine="muq" | "maest" | "all"`, historical `'clap'` read-only via `_normalize_stored_engine`, single `24 kHz` decode `-t 45` after `-i pipe:0`, `importlib.metadata.version()` `transformers==4.47.1` pin in regenerated notebook, `local_core` guard, `storage_guard.py`, `search_verify.py` multi-table check).
- **Presentation (`backend/src/presentation/`)**:
  - `cli/`: Typer + Rich `dig` CLI (incl. `--muq-backfill`, `--engine all|maest|muq` on `reset-embeddings`, `purge-legacy-clap-vectors [--apply]`, `dig pilot export --engine muq|maest|all`).
  - `api/`: FastAPI REST + `fastapi.sse` SSE (`ORJSONResponse`, OpenAPI DTOs + `schema.d.ts`, `gpu_lock` + `_LockedIndexCatalogProxy`, `409` on busy-GPU `POST /api/vibe-search`, `GET /api/catalog/styles`, paginated `taste-ranking` & `filter`, `GET /api/stats/capabilities` incl. MuQ IDs, `POST /api/pilot/export?engine=muq|maest|all`, `muq_colab_pending` status count).
- **Frontend (`frontend/src/`)**: React 19, TypeScript 5.8, Vite 6.4, Tailwind 4, Zustand 5, `@tanstack/react-query` 5, `openapi-typescript` + `openapi-fetch`, `radix-ui`, `motion`, `@use-gesture/react`, `zod` 4, `sonner`, `@dnd-kit/sortable`, `@tanstack/react-virtual`, Vitest + ESLint across 7 routes (`/`, `/dig` [6-way model pills, paginated `FOR YOU`/Catalog Filter, `Row`/`Compact`/`Grid`, clickable Discogs styles, independent paginated `DigSeedPanel` `RECENT`/`LOCAL`/`TASTE`], `/builder`, `/mix` [legacy `CLAP` badge], `/library`, `/pipeline` [`Backfill MuQ Audio`, 3-way Colab toggle, `muq_colab_pending` Step 1], `/settings` [`v4`: `05 / APPEARANCE` `Dig page size`/`view style` + independent `Dig seeds page size`/`view style`, `07 / ENGINE & PROVIDERS` 3-model IDs]), `TrackRow` variants + non-nested clickable `style_tags` pills + `PaginationBar` (incl. 2-row `compact`).
- **Completed Unified Spec**: [2026-12-27-muq-3model-and-dig-overhaul-design.md](docs/superpowers/specs/2026-12-27-muq-3model-and-dig-overhaul-design.md) is **Implemented** alongside prior shipped specs in [docs/README.md](docs/README.md).

## Context Pointers (Read Before Modifying Subsystems)

- [docs/README.md](docs/README.md) — Agent onboarding guide, file-to-doc map, Implemented vs. Pending matrix, and doc-update triggers.
- [CODEBASE_CONTEXT.md](CODEBASE_CONTEXT.md) — Full architectural contract, SQLite/LanceDB schemas, REST/SSE endpoints, CLI commands, and frontend module reference.
- [docs/features/streaming-index-pipeline.md](docs/features/streaming-index-pipeline.md) — Overlapped 3-stage `IndexCatalog` pipeline, PyAV in-RAM decode (`24 kHz`), FP32 OpenMuQ + Discogs-MAEST embedders with `< 12 GiB` sequential GPU offload, `LibrosaFeatureExtractor` `scipy` DSP & worker pinning, targeted/liked-first/backfill indexing, `dig repair-features`, and `bench_index_pipeline.py`.
- [docs/features/database-and-performance.md](docs/features/database-and-performance.md) — SQLite WAL/`BEGIN IMMEDIATE`/`PRAGMA user_version`/`tracks_fts` `FTS5`, LanceDB `NaN`/`Inf` guards & deferred vector indexing, `filelock.AsyncFileLock`, `cachetools.TTLCache`, React Query & `@tanstack/react-virtual`.
- [docs/features/colab-pilot.md](docs/features/colab-pilot.md) — Opt-in Google Colab indexing bundle (`orjson` + Pydantic v2, `POST /api/pilot/export`, `202` multipart `POST /api/pilot/import`, `import-colab` SSE telemetry, CLI `dig pilot *`, `storage_guard.py`).
- [docs/features/dj-workflow-and-frontend.md](docs/features/dj-workflow-and-frontend.md) — Spherical Multi-Cluster Taste (`SklearnTasteEngine` + CSLS + MMR), Live Artist Preview & Controlled Snowball Discovery, Dig/Vibe search, `ruptures` + Hungarian DJ set analysis, HiGHS ATSP Set Builder, AMDL download + range streaming, Octave Editorial React UI.

## Non-Negotiable Architecture

Strict Clean Architecture with source dependencies pointing **inward**:

```text
presentation  ──►  domain  ◄──  data
       ▲                         │
       └──────── container ──────┘
```

- `domain/` owns entities, value objects, abstract interfaces, and use cases. It depends on **nothing** outside the Python standard library.
- `data/` implements the ABCs declared in `domain/interfaces/` (including third-party ML/graph solvers `scipy`, `networkx`, `scikit-learn`, `ruptures`, `rapidfuzz`). It may depend on `domain/`.
- `presentation/` depends on `domain/` (use cases, entities, interfaces) and presentation schemas/managers — never on concrete `data/` classes or `container.sqlite` / `container.vectors` directly.
- `backend/src/container.py` is the **Composition Root** (`Settings(BaseSettings)` + `Container`) and the only place where concrete implementations are imported and wired together (including `pilot_*` static facade helpers and `Container.open_track_repository()` maintenance seams).

### The Domain Dependency Rule

`backend/src/domain/` MUST import **only the Python standard library**.

Forbidden inside `domain/`, without exception:

- Other layers: `data`, `presentation`, `container`, `src.*`.
- Web/HTTP: FastAPI, Starlette, Pydantic, httpx, requests, aiohttp, urllib3, `http`, `urllib`, `socket`.
- ML/audio: PyTorch, torchaudio, transformers, NumPy, SciPy, scikit-learn, ruptures, networkx, PyAV (`av`), librosa, soundfile, essentia, madmom, aubio, CLAP, Hugging Face Hub.
- Storage/text: LanceDB, PyArrow, SQLite (`sqlite3`), SQLAlchemy, Alembic, pandas, filelock, cachetools, ftfy, rapidfuzz, orjson.
- Integrations: yt-dlp, mutagen, python-dotenv, playwright, openai, any LLM SDK.

Domain rules of thumb:

- Use **relative imports** for all intra-domain imports.
- No I/O, network, database, filesystem reads/writes, subprocesses, clocks, randomness, or framework logging in `domain/`.
- Domain objects are frozen, validated dataclasses. Raise `TypeError` for wrong types and `ValueError` for invalid values.
- Collections exposed by domain objects are immutable tuples or frozensets.

`backend/tests/domain/test_domain_purity.py` enforces this rule via an AST scan and must always pass without weakening assertions.

### SOLID, Lint & External Dependencies

- **Single Responsibility**, **Open/Closed**, **Liskov Substitution**, **Interface Segregation** (`IAudioDecoder`, `IAudioEmbedder`, `IFeatureExtractor`, `IFingerprinter`, `ISequenceOptimizer`, `ITracklistAligner`, `ITrackDownloader`, `ITrackReadStore`/`ITrackWriteStore`/`ITrackAnalyticsStore`/`ITrackCleanupStore` -> `ITrackRepository`, etc.), and **Dependency Inversion** (use cases depend on ABCs; `container.py` wires concrete adapters).
- **Ruff Invariant (`SIM118` ignored)**: Keep `SIM118` ignored in `backend/pyproject.toml` so `"col" in row.keys()` on `sqlite3.Row` is never rewritten to `"col" in row` (which tests cell values rather than column names).
- **Frontend Audio Invariant**: Keep native `<audio>` in `playerStore.ts` paired with `radix-ui` `Slider` scrubbers — never adopt `wavesurfer.js` or `howler.js` WebAudio `fetch()` decoding, because Apple's `*.mzstatic.com` preview CDN omits CORS headers.

## Target Hardware and Performance Constraints

Hard engineering constraints for this repository:

| Component | Target | Rule |
|---|---|---|
| CPU | AMD Ryzen 5 5600X (6C / 12T) | Bounded `ProcessPoolExecutor` for BPM/key extraction: default 6 workers (`ANALYSIS_MAX_WORKERS=6`), user-configurable fewer or more without silent clamping back to 6. Pin PyAV decode threads (`codec_context.thread_count = 1`) and worker BLAS/OpenMP/threadpoolctl threads (`=1`) via `configure_analysis_worker_process()`. |
| GPU | NVIDIA GTX 1660 Super (6 GB VRAM) | Strict **FP32** PyTorch CUDA (`torch.inference_mode()`, zero `autocast(float16)`) for `OpenMuQ/MuQ-MuLan-large` (512d, default batch `8`), `OpenMuQ/MuQ-large-msd-iter` (1024d, default batch `4`), and `discogs-maest-30s-pw-129e-519l` (519d, default batch `8`), pinned to `transformers>=4.45,<4.48` (`4.47.1`). When `cuda_total_vram_gib < GPU_SEQUENTIAL_OFFLOAD_VRAM_GB` (`12.0`), inactive models call `offload_to_cpu()` at start, between embedders per batch, and in `finally:`; `POST /api/vibe-search` returns `409` while `gpu_lock` is held. Each embedder halves batch size on OOM down to CPU fallback (`1` fails). Never re-introduce CLAP (`laion/clap-htsat-unfused`). |
| RAM | 16 GB DDR4 | Bounded `asyncio.Queue` stages between fetch/decode (`PREVIEW_CONCURRENCY=16`), CPU analysis, and 3-model embedding (`INDEX_TRACK_BATCH_SIZE=16` tracks). Never load full audio datasets or full vector indices into memory. |
| OS | Windows / Linux | Native processes, PyAV/FFmpeg, Playwright; no Docker containers. |

### Audio, Memory & Storage Rules

- Stream **30-second catalog previews** into RAM (`io.BytesIO`, capped at `45.0 s`) and decode in-process via **PyAV (`av`)** directly at `24_000 Hz` mono (`thread_count = 1`). **Previews are never written to disk**, and PCM buffers are cleared immediately after both MuQ models (+ optional MAEST `16 kHz` pass) finish.
- Full DJ sets and local files are decoded **window by window** (`TimeRange` seeking via PyAV; `ImportLocalLibrary` and local-first `IndexCatalog` decode `3 × 30.0 s` / `90.0 s` core zones centered at `25% / 50% / 72%` at `24_000 Hz` via `domain/audio_sampling.py`, tagging `muq_embed_source="local_core"`, plus centered `30 s` @ `16 kHz` for MAEST), while MuQ embedders and Colab `worker.py` apply **Uniform Mean** + L2 normalization over `10.0 s` windows (`< 0.5 s` micro-tail dropped when `len(slices) > 1`).
- Store raw L2-normalized embeddings as **float16** vectors in disk-backed **LanceDB** (`muq_mulan_vectors` 512d + `embed_source`, `muq_large_vectors` 1024d + `embed_source`, `maest_vectors` 519d, `set_muq_mulan_vectors` 512d; runtime never opens legacy CLAP `track_vectors`/`set_vectors`), rejecting `NaN`/`Inf` vectors at write/search boundaries and deferring IVF-PQ/`IvfFlat` rebuild/optimize to background maintenance. Never call `torch.cuda.empty_cache()` between steady batches (only on CUDA OOM recovery, `offload_to_cpu()`, or teardown).
- Commit LanceDB before SQLite finalization (`is_embedded=1`, `muq_mulan_embedded`/`muq_large_embedded`/`maest_embedded`, `muq_embed_source`/`embed_source`) with self-healing missing-vector recovery (never clearing `is_embedded` when `maest_embedded=1`) and shielded rollback. Protect `local_core` tracks from downgrade to `'preview'` across SQLite upserts and Colab imports.
- Models lazy-load on first use — `dig stats` and non-ML CLI/API endpoints must stay instant.
- Keep `pytorch-cu124` in `backend/pyproject.toml` `[tool.uv.sources]` — never replace it with CPU-only wheels.

### iTunes Rate Limits, Controlled Discovery & Catalog Scope

- **Maximum 18 requests per minute** against iTunes metadata endpoints (search, lookup, artist listings), serialized through `AsyncTokenBucket` (`penalize()` on rate-limit backoff) with `cachetools.TTLCache`, deduplication, and `tenacity` jittered exponential backoff + `Retry-After` (`<= 120 s`) on 429/5xx.
- Controlled snowball discovery (`discover_related_from_taste`) uses **Deezer's related-artist graph + local SQLite only** (zero background iTunes calls); users audition 30s previews via read-only `preview_remote_artist` before selectively fetching/indexing.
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
  superpowers/{plans,reviews,specs}/ # Design specs, plans & audits (check docs/README.md)
notebooks/
  digdeeper_colab_index_pilot.ipynb  # Portable Colab indexing notebook
backend/
  pyproject.toml                 # uv project config (pytorch-cu124 CUDA index, ruff, pytest)
  scripts/
    bench_index_pipeline.py      # Synthetic benchmark harness for IndexCatalog
    bench_download_pipeline.py   # Isolated 10k-row cold/warm/failure download benchmark
    export_openapi.py            # Offline deterministic OpenAPI 3.1 JSON exporter
  src/
    container.py                 # Composition Root (Settings(BaseSettings) + Container + seams)
    domain/                      # Pure stdlib entities, value objects, interfaces, use cases
    data/                        # SQLite/FTS5, LanceDB, remote, OpenAI/LLM, ML/Taste, colab_pilot, repos
    presentation/
      api/                       # FastAPI app, host/origin policy, JobManager, Pydantic schemas, routers
      cli/                       # Typer + Rich `dig` CLI
  tests/
    domain/                      # Pure unit tests + test_domain_purity.py
    data/                        # Adapter, DSP/ML solver, storage & Colab pilot tests
    presentation/                # FastAPI route, JobManager, CLI, shutdown & Playwright E2E tests
frontend/
  package.json                   # React 19, Vite 6.4, TS 5.8, Tailwind 4, React Query 5, Radix, Motion, Vitest
  src/                           # OpenAPI client/schema, components, Zustand stores, 7 views
  tests/                         # Vitest unit & Testing Library JSDOM component tests
storage/                         # Runtime SQLite, LanceDB, DJ sets, Colab manifests (git-ignored)
```

## Environment

Copy `.env.example` to `.env` at the repository root. Key environment variables (validated via `Settings(BaseSettings)` in `container.py` and `host_origin_policy.py`) include:

- `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_FAST_MODEL`, `LLM_TIMEOUT_SECONDS`
- `STORAGE_DIR` (resolved relative to repo root; overriding `STORAGE_DIR` in the environment auto-derives `SQLITE_PATH`, `LANCEDB_PATH`, `SET_CACHE_DIR`, `DOWNLOAD_DIR`, and `PLAYWRIGHT_STORAGE_DIR` unless also explicitly overridden)
- `DEVICE=cuda`, `MUQ_MULAN_MODEL_ID`, `MUQ_MULAN_MODEL_REVISION`, `MUQ_MULAN_BATCH_SIZE=8`, `MUQ_LARGE_MODEL_ID`, `MUQ_LARGE_MODEL_REVISION`, `MUQ_LARGE_BATCH_SIZE=4`, `MUQ_DOMAIN_CENTER_MIN_SAMPLES=16`, `GPU_SEQUENTIAL_OFFLOAD_VRAM_GB=12.0`, `INDEX_TRACK_BATCH_SIZE=16`, `ANALYSIS_MAX_WORKERS=6`, `PREVIEW_CONCURRENCY=16`
- `MAEST_MODEL_ID`, `MAEST_MODEL_SHA256` (verified in Colab T4 `worker.py`; local `MaestAudioEmbedder` uses `maest_infer.get_maest(arch=...)`), `MAEST_BATCH_SIZE=8`, `MAEST_STYLE_MIN_PROB=0.15`, `MAEST_STYLE_TOP_K=5`, `MAEST_TASTE_MIN_COVERAGE=0.90`
- `LISTENBRAINZ_USER_AGENT`, `LASTFM_API_KEY` (optional; never exposed to browser — `GET /api/stats/capabilities` returns `lastfm_configured` bool only)
- `CATALOG_WRITE_LOCK_WAIT_SECONDS=10`, `LOCAL_API_ALLOWED_HOSTS`, `LOCAL_API_ALLOWED_ORIGINS`
- Downloader/set settings: `DOWNLOAD_DIR`, `AMDL_*`, `PLAYWRIGHT_*`, `YTDLP_*`

## Commands

### Backend (`cd backend`)

```bash
uv sync                                        # Create .venv with CUDA PyTorch + runtime/dev deps
uv run pytest                                  # Run all tests (incl. @pytest.mark.browser Chromium tests)
uv run pytest -m "not browser" -q              # Fast suite without Playwright/built SPA browser tests
uv run pytest -m browser -q                    # Playwright browser E2E tests (require Chromium + frontend/dist)
uv run pytest tests/domain/test_domain_purity.py -q
uv run ruff check src tests scripts            # Deterministic Ruff lint check (0 errors required)
uv run python scripts/export_openapi.py --output ../openapi.json
uv run dig --help                              # CLI help
uv run dig serve                               # Start FastAPI + React SPA server
uv run dig check-hw                            # Verify PyAV/ffmpeg / torch / CUDA / VRAM / RAM
uv run dig seed-crawl --electronic-limit 1000 --general-limit 300
uv run dig seed-llm --genre "Melodic Techno & Afro House" --count 100
uv run dig seed-itunes --terms "Afro House" --tracks-per-term 100 --min-year 2018 --electronic-only
uv run dig fetch-metadata --artists-limit 50
uv run dig fetch-artist "Solomun" --tracks 25 --auto-index
uv run dig index --limit 500 --track-batch-size 16 --batch-size auto --workers 6 --download-concurrency 16
uv run dig index --artists "Solomun,Anyma" --prioritize-liked
uv run dig index --liked-only                  # Index only liked artists' pending backlog
uv run dig index --upgrade-local               # Upgrade local/downloaded tracks to 3-zone local_core
uv run dig index --maest-backfill              # Backfill Discogs-MAEST 519-style embeddings only
uv run dig index --muq-backfill                # Backfill OpenMuQ (MuQ-MuLan 512d + MuQ-large 1024d) only
uv run dig index --turbo                       # High-throughput preset (8 workers, 24 dl, 32 tracks, bs 8)
uv run dig reset-embeddings --engine all       # Reset all, maest, or muq embeddings
uv run dig purge-legacy-clap-vectors           # Dry-run obsolete CLAP track_vectors/set_vectors cleanup (--apply)
uv run dig like-track <track_id>               # Like a track (3.0x taste weight, exempt from filtering)
uv run dig unlike-track <track_id>             # Remove a track like
uv run dig liked-tracks                        # List liked tracks
uv run dig import-local "D:/Music"
uv run dig repair-features                     # Dry-run missing SQLite BPM/key repair (--apply to write)
uv run dig dig <track_id> --limit 10 --bpm-tolerance 4 --harmonic
uv run dig analyze-set <url_or_path> --shazam-probes 3
uv run dig download <track_id>
uv run dig seeds-purge --malformed --dry-run   # Preview malformed bracketed seeds before purging
uv run dig stats
uv run dig pilot --help                        # Opt-in Colab pilot commands (export --engine muq|maest|all, import, verify-search, compare)
uv run python scripts/bench_index_pipeline.py  # Synthetic Phase 2 pipeline benchmark
```

### Frontend (`cd frontend` or `--prefix frontend`)

```bash
npm install
npm run lint                                   # Runs eslint src tests (0 errors required)
npm run typecheck                              # Runs tsc --noEmit (also available from repo root)
npm test                                       # Runs vitest run across frontend/tests/*.test.{ts,tsx}
npm run generate:api                           # Generates src/api/schema.d.ts from ../openapi.json
npm run build                                  # Runs tsc --noEmit && vite build -> frontend/dist
npm run dev                                    # Vite dev server
```

## Testing & Verification Rules

- Maintain test coverage across `backend/tests/{domain,data,presentation}/` and `frontend/tests/` (Vitest + Testing Library JSDOM).
- Every domain value object keeps boundary, type, and immutability tests; `CamelotKey` compatibility tests cover exact, relative major/minor, ±1 neighbors, `12 ↔ 1` wrap-around, and `from_pitch_class`.
- Never weaken `backend/tests/domain/test_domain_purity.py`.
- Keep domain tests free of network, GPU, PyAV/FFmpeg, or DB access.
- ML adapter tests use in-memory synthetic audio bytes/PCM, injected fakes, and tiny fake CLAP models — never download HuggingFace weights in tests. Remote HTTP tests use `httpx.MockTransport`.
- **Update docs & pass completion gates before finishing**: follow `verification-before-completion` + `finishing-a-development-branch`, keep `docs/README.md` / `CODEBASE_CONTEXT.md` / `AGENTS.md` / `docs/features/*.md` synchronized, and verify `frontend/dist` is rebuilt when running `pytest -m browser` (`test_library_pagination_races.py`).
