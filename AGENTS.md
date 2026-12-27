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

- **Domain (`backend/src/domain/`)**: Stdlib-only entities (`Track` incl. `embed_source`/`maest_embedded`/`style_tags`, `SeedArtist`, `LikedArtist`, `LikedTrack`, `TrackReference` with point `start_seconds`, `DJSet`, `Passage`, `AudioBuffer`, `SearchFilter`, `PlannedSet`, analytics & controlled-discovery snapshots `CatalogAnalytics` incl. `local_upgrade_pending_count`/`liked_tracks_count`/`maest_embedded_count`/`maest_pending_count`, `ArtistLivePreviewResult` incl. `seed_source`/`is_trusted`, `RelatedArtistCandidate` incl. `provider_sources`, `IndexQueuePreviewResult`, `SimilarArtistsResult`, `MalformedSeedsPurgeResult`, `SeedWriteSummary`, `SeedSourceStat.trusted`, `SeedBreakdown`), pure helpers (`audio_sampling.py` `3 × 30 s` `local_core` scheduling + `plan_uniform_core_window` uniform `30.0 s` MAEST window, `taste_hygiene.py` seed hygiene/version dedup/Top-50% scoring + `cap_liked_artist_seed_tracks`), `genres.py` (`SOURCE_TRUST_RANK`, `seed_source_rank`, `itunes-crawl` promoted to `TRUSTED_SEED_SOURCES` for Stage 2, punctuation-aligned `artist_matches_query`), `errors.py` (`AudioFileMissingError`), validated frozen value objects (`BPM`, `CamelotKey` with `from_pitch_class`, `TimeRange`, `EmbeddingVector` using `math.sumprod`/`math.hypot`, `HardwareInfo`), Nordic/Latin ligature-aware canonical normalization, focused ABCs (incl. `IStyleEmbedder`/`StyleEmbeddingResult`, `MaestTrackEmbedding`, `IArtistMbidCacheRepository`, `ILikedTrackRepository`, `ISequenceOptimizer`, `ITracklistAligner`, `ISeedDiscovery.list_related_artists_detailed`, `ISeedRepository` defaults `record_discovery_detailed`/`list_known_artist_keys`/`promote_seeds`, `ITrackWriteStore.clear_local_path`, `ITrackReadStore.resolve_local_only_index_ids`), and pure use cases (`IndexCatalog` dual-embed & `maest_backfill_only`, `DigSimilarTracks` MAEST-first + CLAP fallback, `VibeSearch` CLAP-only, `AnalyzeDJSet`, `FindSimilarForSet`, `DJSetHelper`, `DownloadTracks`, `ManageCatalog`, `FetchArtistTracks`, `BuildSeedList` with `reference_artists`, `CrawlITunesSeeds`, `FetchCatalogMetadata` with `category="electronic"` when `electronic_only=True`, `ImportLocalLibrary`).
- **Data (`backend/src/data/`)**:
  - `datasources/local/` & `repositories/`: `SQLiteClient` (WAL + `BEGIN IMMEDIATE` + 2-connection read pool + `PRAGMA user_version` `1..6` + `seed_artists` indexes & clobber repair + `tracks.{embed_source, maest_embedded, style_tags}` + `colab_exports.engine` + `artist_mbid_cache` + `liked_tracks` `ON DELETE CASCADE` + external-content `tracks_fts` `FTS5`), `SQLiteArtistMbidCacheRepository` (90d hit / 7d null-miss UTC TTL), `SQLiteSeedRepository` (rank-safe `ON CONFLICT(name_normalized)`, transactional `deezer_id` collision guard, case-insensitive `LOWER(source)`, `exclude_blacklisted`, `promote_seeds`, honest `get_dashboard_counts()`/`get_breakdown()`), `SQLiteLikedTrackRepository`, `LanceDBClient` (deferred IVF-PQ/dynamic `IvfFlat` maintenance, `MAEST_DIMENSION = 519`, `NaN`/`Inf` boundary rejection, `fetch_seed_vectors`, `track_vectors` + `set_vectors` + `maest_vectors`), `LocalLibraryScanner` (`mutagen` in-process metadata/duration + `ftfy`), `CrossProcessCatalogWriteLock` (`filelock.AsyncFileLock`), `cachetools.TTLCache` repository caches (engine-keyed taste caches + dual `delete_by_ids`/`delete_vectors_by_ids`).
  - `datasources/remote/` & `llm/`: iTunes (`<= 18 req/min` `AsyncTokenBucket` + `tenacity` + `cachetools.TTLCache` + HTTP `403` vs `429` separation + per-request `timeout=`), Deezer crawler (`list_related_artists`, exact normalized `_resolve_artist_id`, non-starving BFS expansion, per-request `timeout=`), online consensus discovery (`ListenBrainzSimilarProvider` + `LastFmSimilarProvider` with key redaction + `CompositeSimilarArtistDiscovery` `+0.08` boost), `artist_parser.py` (extended/comma/`x` remix credit fix), yt-dlp set downloader (`mutagen` duration probe), Shazam client (`soundfile` PCM16 WAV + circuit breaker), AMDL Playwright downloader (`pathvalidate.sanitize_filename`), `MultiLLMClient` (`openai` `AsyncOpenAI` + Pydantic + `json-repair` + optional `reference_artists`).
  - `ml/`: `FFmpegAudioDecoder` (`PyAV` `av` in-RAM `io.BytesIO`, `thread_count = 1`, `AudioFileMissingError`), `LibrosaFeatureExtractor` (`scipy` `circulant.T`/`cdist`/`CubicSpline`, thread-pinned worker pool), `ClapAudioEmbedder` (`laion/clap-htsat-unfused`, FP16 CUDA, Auto window batching + OOM backoff, `< 0.5 s` micro-tail drop + Peak-RMS energy-gated window pooling for all multi-window audio), `MaestAudioEmbedder` (`discogs-maest-30s-pw-129e-519l`, strict FP32 CUDA, `init_melspectrogram()` before `.to(device)`, `batch_size=8` OOM backoff `8->4->2->1->CPU`, top-5 style tags), `SetSegmenter` (`PyAV` + single-STFT `librosa` + `ruptures.KernelCPD`), `SciPySequenceOptimizer` (`scipy.optimize.milp` HiGHS ATSP + `networkx` simulated annealing fallback), `HungarianTracklistAligner` (`scipy.optimize.linear_sum_assignment` + `rapidfuzz`), `SklearnTasteEngine` (`scikit-learn` spherical Multi-Cluster `KMeans` + exempt-cap mask + streamed CSLS + MMR; coverage-gated to `maest_vectors` at `>= 0.90`), `HardwareProbe` (`psutil`).
  - `colab_pilot/`: opt-in Colab indexing export/import (`orjson` + Pydantic v2 `allow_inf_nan=False`, `local_core` downgrade guard, `engine="clap" | "maest"`, `EXPECTED_MAEST_MODEL_SHA256` verification in `worker.py`, Mel FP32 / ViT FP16 & Librosa skip in MAEST mode), isolated `storage_guard.py`, portable `worker.py` (5-hop SSRF redirect guard + Peak-RMS & DSP parity), manifest ledger, `psutil` `DiskWriteMonitor`.
- **Presentation (`backend/src/presentation/`)**:
  - `cli/`: Typer + Rich `dig` CLI (indexing with `--artists` / `--track-ids` / `--liked-only` / `--prioritize-liked` / `--upgrade-local` / `--maest-backfill` / `--min-year` / `--allow-missing-genre` / `--allowed-genres`, `fetch-metadata` with `--include-untrusted` / `--retry-filtered` / `--auto-index` / `--strict-review-broad-electronic`, `seed-itunes` parity flags, repair, similarity search, DJ set analysis, download, seed curation incl. `seeds-purge --malformed --dry-run`, track likes `like-track` / `unlike-track` / `liked-tracks`, library management, FastAPI server, `dig pilot` subcommands incl. `export --engine clap|maest`).
  - `api/`: FastAPI REST + `fastapi.sse` SSE server (`ORJSONResponse`, complete Pydantic v2 `response_model=` OpenAPI DTOs + `scripts/export_openapi.py`, discriminated-union `job_schemas.py` incl. `maest_backfill_only`, `GET /api/stats/capabilities`, `POST /api/pilot/export?engine=clap|maest` + `X-Pilot-Engine`, `JobSnapshotDTO.memory`, JSON `heartbeat` SSE events, `POST /api/catalog/seeds/promote`, `LocalReindexWorker` post-download auto re-embed, lock-free `PUT /api/catalog/tracks/{id}/like`, `202` multipart `UploadFile` Colab import, `pydantic-settings` `Settings(BaseSettings)`, strict `LOCAL_API_ALLOWED_HOSTS` + `OriginEnforcementMiddleware`), serving the built SPA from `frontend/dist`.
- **Frontend (`frontend/src/`)**: React 19, TypeScript 5.8, Vite 6.4, Tailwind 4, Zustand 5, `@tanstack/react-query` 5, `openapi-typescript` + `openapi-fetch`, `radix-ui` (`ContextMenu`, `Dialog`, `Slider`, `DropdownMenu`, `Switch`, `Tabs`, `Tooltip`), `motion` (`motion/react`), `@use-gesture/react`, `zod` 4, `sonner`, `@dnd-kit/sortable`, `@tanstack/react-virtual`, React Router 7, `vitest` + Testing Library + `eslint` ("Octave Editorial" UI across 7 routes `/`, `/dig` [`Discogs-MAEST`/`CLAP` active model pills, consensus `Deezer`/`ListenBrainz`/`Last.fm` badges], `/builder`, `/mix`, `/library` [incl. `LIKED TRACKS`, upgraded `SeedsBlacklist`/`StagingReview`, `?tab=` URL sync], `/pipeline` [3-Stage Console, `general_limit=0` UI default, `Backfill Discogs Styles (N)`, Colab `CLAP`/`Discogs-MAEST` toggle & export badges, `style_tags` pills in queue preview], `/settings` [incl. `autoReindexOnDownload` + read-only `07 / ENGINE & PROVIDERS` capabilities], lazy `TrackContextMenu` + `useTrackSelection` / `TrackSelectionBar`, compact `style_tags` pills on `TrackRow`, `LOCAL HD` badges, mobile bottom-sheet `ArtistPreviewModal`, scroll-reactive morphing Compact Pill & 4-way swipe `MobileChrome` via `useScrollDirectionCollapse.ts`, persistent `PlayerDock`, `SetCrateDrawer`, and keyboard shortcuts).
- **Post-Audit 3-Pillar Modernization, Taste/Pipeline Console, Pipeline/Fetching Deep Remediation, Index Queue Triage & Discogs-MAEST/Online Discovery**: [2026-12-16-post-audit-remediation-design.md](docs/superpowers/specs/2026-12-16-post-audit-remediation-design.md), [2026-12-19-taste-accuracy-audio-sampling-and-liked-tracks-design.md](docs/superpowers/specs/2026-12-19-taste-accuracy-audio-sampling-and-liked-tracks-design.md), [2026-12-21-pipeline-and-fetching-remediation-design.md](docs/superpowers/specs/2026-12-21-pipeline-and-fetching-remediation-design.md), [2026-12-26-index-queue-triage-design.md](docs/superpowers/specs/2026-12-26-index-queue-triage-design.md), and [2026-12-27-discogs-maest-and-online-discovery-design.md](docs/superpowers/specs/2026-12-27-discogs-maest-and-online-discovery-design.md) are **implemented**. [docs/README.md](docs/README.md) holds the current Implemented vs. Pending matrix; read it before building on or around any spec.

## Context Pointers (Read Before Modifying Subsystems)

- [docs/README.md](docs/README.md) — Agent onboarding guide, file-to-doc map, Implemented vs. Pending matrix, and doc-update triggers.
- [CODEBASE_CONTEXT.md](CODEBASE_CONTEXT.md) — Full architectural contract, SQLite/LanceDB schemas, REST/SSE endpoints, CLI commands, and frontend module reference.
- [docs/features/streaming-index-pipeline.md](docs/features/streaming-index-pipeline.md) — Overlapped 3-stage `IndexCatalog` pipeline, PyAV in-RAM decode, `ClapAudioEmbedder` Auto batching + Peak-RMS window pooling, `LibrosaFeatureExtractor` `scipy` DSP & worker pinning, targeted/liked-first indexing, `dig repair-features`, and `bench_index_pipeline.py`.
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
| GPU | NVIDIA GTX 1660 Super (6 GB VRAM) | PyTorch CUDA FP16 (`torch.inference_mode()` + `torch.amp.autocast("cuda", dtype=torch.float16)`), Hugging Face `laion/clap-htsat-unfused` (512-dim). Support `CLAP_BATCH_SIZE=auto` (starts at 24 10s windows, scales dynamically through `(24, 32, 48, 64, 96, 128, 192, 256)` on >=2% speedup after warmup, backs off + latches working cap on OOM, falls back to CPU only when a 1-window GPU pass fails) and explicit manual batch sizes without blanket `<= 32` caps or `accelerate` WDDM paging probes. Never switch to `laion/larger_clap_music` (its hub checkpoint ships an untrained audio tower whose embeddings collapse to ~0.99 similarity). |
| RAM | 16 GB DDR4 | Bounded `asyncio.Queue` stages between fetch/decode (`PREVIEW_CONCURRENCY=16`), CPU analysis, and CLAP embedding (`INDEX_TRACK_BATCH_SIZE=16` tracks). Never load full audio datasets or full vector indices into memory. |
| OS | Windows / Linux | Native processes, PyAV/FFmpeg, Playwright; no Docker containers. |

### Audio, Memory & Storage Rules

- Stream **30-second catalog previews** into RAM (`io.BytesIO`, capped at `45.0 s`) and decode in-process via **PyAV (`av`)** (`AudioResampler(format="flt", layout="mono", rate=48000)`, `thread_count = 1`). **Previews are never written to disk**, and PCM buffers are cleared immediately after CLAP inference.
- Full DJ sets and local files are decoded **window by window** (`TimeRange` seeking via PyAV; `ImportLocalLibrary` and local-first `IndexCatalog` decode `3 × 30.0 s` / `90.0 s` core zones centered at `25% / 50% / 72%` via `domain/audio_sampling.py`, tagging `embed_source="local_core"`), while `ClapAudioEmbedder` and Colab `worker.py` apply identical Peak-RMS energy-gated window pooling across all multi-window audio (`len(slices) >= 2`).
- Store embeddings as **float16** vectors in disk-backed **LanceDB** (`track_vectors`, `set_vectors`), rejecting `NaN`/`Inf` vectors at write/search boundaries and deferring IVF-PQ index rebuild/optimize to background maintenance (`schedule_index_maintenance` / `ensure_index_up_to_date`), never calling `torch.cuda.empty_cache()` between steady batches (only on CUDA OOM recovery or teardown).
- Commit LanceDB before SQLite finalization (`is_embedded=1`, `embed_source`) in `HybridTrackRepository.upsert_many()` with self-healing missing-vector recovery and shielded rollback on failure/cancel, never overwrite existing SQLite `bpm`/`camelot_key`/`embed_source` with empty values (`COALESCE` / `NULLIF` guard), and protect `local_core` tracks from downgrade to `'preview'` across `_UPSERT_SQL`, `_LOCAL_UPSERT_SQL`, `_commit_vectors_atomically`, and delayed Colab imports.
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
- `DEVICE=cuda`, `CLAP_BATCH_SIZE=auto`, `INDEX_TRACK_BATCH_SIZE=16`, `ANALYSIS_MAX_WORKERS=6`, `PREVIEW_CONCURRENCY=16`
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
uv run dig index --turbo                       # High-throughput preset (8 workers, 24 dl, 32 tracks)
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
uv run dig pilot --help                        # Opt-in Colab pilot commands (export --engine clap|maest, import, verify-search, compare)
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
