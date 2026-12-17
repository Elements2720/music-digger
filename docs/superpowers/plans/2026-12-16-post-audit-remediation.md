# Post-Audit Remediation & Full 3-Pillar Library Modernization — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use **`subagent-driven-development`** (fresh implementer subagent + independent reviewer subagent per task, plus final whole-branch review) + strict RED→GREEN `test-driven-development` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Resolve all verified Must-Fix and Should-Fix codebase audit bugs while deleting **~5,700+ lines** of fragile agent-written custom algorithms, DSP, parsers, API glue, and frontend state/UI plumbing in favor of battle-tested libraries across ML/DSP/Taste (Pillar 1), Backend Infrastructure (Pillar 2), and Frontend (Pillar 3) — **and** upgrading the **Taste Profile & Audio Recommendation Engine** (`scikit-learn` Multi-Cluster Taste + CSLS + MMR + Core-Audio Window Pooling) alongside **Live Artist Preview, Disk/Liked Snowball Expansion & Selective Fetch/Indexing Controls**.

**Architecture:** Strict Clean Architecture (`presentation -> domain <- data`, wired exclusively in `backend/src/container.py`, with `backend/src/domain/` remaining 100% Python stdlib-only and heavy solvers `scikit-learn`/`scipy`/`networkx`/`rapidfuzz` placed in `backend/src/data/` behind `domain/interfaces/` ABCs). Executed in three sequential waves (`1A..1C` → `2A..2C` → `3A..3D`) where Wave 2 produces complete FastAPI `response_model=` OpenAPI schemas consumed by Wave 3's `openapi-typescript` + `openapi-fetch` + `@tanstack/react-query` + `radix-ui` stack.

**Tech Stack:**
- **Backend:** Python 3.11–3.13 (`uv`, PyTorch `2.6.0+cu124`, FastAPI `>=0.135` + `fastapi.sse`, Pydantic v2 + `pydantic-settings`, `orjson`, `python-multipart`, SQLite WAL + `FTS5` + `aiosqlite`, LanceDB, `av` PyAV, `ruptures`, `scikit-learn`, `soxr`, `librosa`, `scipy`, `networkx`, `soundfile`, `filelock>=4.0`, `mutagen`, `psutil`, `openai` + `json-repair`, `tenacity`, `cachetools`, `pathvalidate`, `ftfy`, `rapidfuzz`, `threadpoolctl`, `ruff==0.17.6`).
- **Frontend:** React 19.1, TypeScript 5.8, Vite `^6.4`, Tailwind 4, Zustand 5 (client state only), `@tanstack/react-query`, `openapi-typescript` + `openapi-fetch`, `radix-ui`, `zod`, `sonner`, `@dnd-kit/core` + `@dnd-kit/sortable` + `@dnd-kit/utilities`, `@tanstack/react-virtual`, `vitest` + `@testing-library/react` + `jsdom` + `eslint` (`typescript-eslint`, `eslint-plugin-react-hooks`).

**Spec:** [2026-12-16-post-audit-remediation-design.md](../specs/2026-12-16-post-audit-remediation-design.md)

## Global Constraints
- `backend/src/domain/` MUST import **only the Python standard library** (`pytest backend/tests/domain/test_domain_purity.py -q` must pass unmodified at every commit).
- `presentation/` MUST NEVER import concrete `data/` classes or access `container.sqlite` / `container.vectors` directly.
- Hardware & ML constraints: Ryzen 5 5600X (6C/12T), GTX 1660 Super (6 GB VRAM, CUDA FP16 `laion/clap-htsat-unfused`, never `laion/larger_clap_music`, keep `pytorch-cu124` in `backend/pyproject.toml`), 16 GB RAM, Windows/Linux native, no Docker.
- Audio & rate limits: Previews decode strictly in RAM via PyAV `io.BytesIO` (`thread_count = 1`, never written to disk); iTunes metadata stays `<= 18 req/min` (keeping deterministic `AsyncTokenBucket` for `FakeClock` test compatibility); frontend keeps native `<audio>` (no `wavesurfer.js`/`howler` iTunes CORS breakage).
- Python Environment Rule: Sync new backend packages into `G:\AI\Projects\muisc-digger\backend\.venv` (`UV_PROJECT_ENVIRONMENT=G:\AI\Projects\muisc-digger\backend\.venv uv sync`) and run with `PYTHONPATH=<worktree>\backend\src` — never create a duplicate 2.4 GiB PyTorch `.venv` inside the worktree.
- Any edit to `backend/src/data/colab_pilot/worker.py` MUST keep `worker.py` standalone for Google Colab Linux VMs and regenerate `notebooks/digdeeper_colab_index_pilot.ipynb` via `notebook_builder.py`.

## Review Focus
1. **Cancellation & lock safety:** Cancelling `IndexCatalog.execute`, `CrossProcessCatalogWriteLock.acquire` (`await lock.release()`), or `SQLiteClient.transaction` inside `finally:` never leaks OS/memory locks, swallows `CancelledError`, or masks root errors (Tasks 1B, 2A).
2. **Non-finite floats (`NaN`/`Inf`) & `sqlite3.Row` safety:** `LanceDBClient` rejects `NaN`/`Inf` vectors at write/search time (`ValueError`) and logs `WARNING` on corrupt reads; `orjson` + Pydantic `allow_inf_nan=False` reject non-finite Colab floats in Rust; Ruff `SIM118` is ignored so `"col" in row.keys()` on `sqlite3.Row` is never rewritten into cell-value `"col" in row` (Tasks 1A, 2A, 2C).
3. **Algorithmic & media fidelity:** `PyAV` decodes non-faststart `.m4a` previews in RAM (45s cap scoped only to `decode_url`) without truncating full segments; `ruptures.KernelCPD` + PyAV segment 3h DJ sets in ~45 MB RAM with 0 timestamp drift; `SciPySequenceOptimizer` solves asymmetric `ramp_up` sets using real CLAP `audio_similarity`; `HungarianTracklistAligner` matches start-only YouTube comments on >90s passages (Tasks 1B, 1C).
4. **End-to-end OpenAPI → React Query → Radix integration:** Every FastAPI route emits accurate Pydantic `response_model` OpenAPI schemas (Wave 2C) before `openapi-typescript` + `openapi-fetch` + `@tanstack/react-query` replace `apiTypes.ts`/`client.ts`/`collectHeardPayloads` (Wave 3A–3B), and native `<audio>` + Radix `Slider` plays cross-origin iTunes previews without CORS errors or stuck pointer drags (Wave 3C).
5. **Untrusted inputs & clean Windows shutdown:** Strict `LOCAL_API_ALLOWED_HOSTS` (bracketed IPv6 allowed, wildcards/ports rejected), pure-ASGI `OriginEnforcementMiddleware`, SSRF/cookie/UNC guards with offline `FakeContainer.dns_resolver`, `UploadFile` streaming lock, and `GracefulUvicornServer` `_default_executor` detach (Task 2C).

---

## Wave 1 — Dependencies, Domain Core & Pillar 1 (ML, DSP & DJ Algorithms)

### Task 1A: Install Pillar 1 & Pillar 2 Backend Dependencies + Deterministic Ruff Config

**Files:**
- Modify: `backend/pyproject.toml`
- Modify: `backend/uv.lock`

- [x] **Step 1: Update `backend/pyproject.toml`**
  - Add/promote runtime dependencies (preserving `pytorch-cu124` `[tool.uv.sources]` and `[tool.ruff.lint.flake8-bugbear] extend-immutable-calls` verbatim):
    `"av>=14.0"`, `"cachetools>=5.5"`, `"fastapi>=0.135"`, `"filelock>=4.0"`, `"ftfy>=6.2"`, `"json-repair>=0.35"`, `"mutagen>=1.47"`, `"networkx>=3.3"`, `"openai>=1.60"`, `"orjson>=3.10"`, `"pathvalidate>=3.2"`, `"psutil>=6.1"`, `"pydantic-settings>=2.7"`, `"python-multipart>=0.0.20"`, `"rapidfuzz>=3.10"`, `"ruptures>=1.1.9"`, `"scikit-learn>=1.6"`, `"scipy>=1.14"`, `"soundfile>=0.12"`, `"soxr>=0.5"`, `"tenacity>=9.0"`, `"threadpoolctl>=3.5"`.
  - Add `[tool.ruff]` (`src = ["src"]`), `[tool.ruff.lint]` (`select = ["E4", "E7", "E9", "F", "B", "I", "UP", "SIM", "RUF", "ASYNC", "S110", "PLW1510"]`, `ignore = ["ASYNC109", "ASYNC240", "B024", "RUF001", "RUF002", "RUF003", "SIM118"]`), `[tool.ruff.lint.per-file-ignores]` (`"tests/**" = ["ASYNC110", "ASYNC210", "ASYNC220", "ASYNC221", "E402", "S110"]`), and `[tool.ruff.lint.isort]` (`known-first-party = ["domain", "data", "presentation", "container"]`).
- [x] **Step 2: Lock & sync into shared `.venv` and verify imports**
  - Run `uv lock` and `UV_PROJECT_ENVIRONMENT=G:\AI\Projects\muisc-digger\backend\.venv uv sync`.
  - Verify `python -c "import av, ruptures, sklearn, soxr, scipy, networkx, soundfile, filelock, mutagen, psutil, openai, json_repair, orjson, multipart, pydantic_settings, tenacity, cachetools, pathvalidate, ftfy, rapidfuzz, threadpoolctl, fastapi.sse, torch; assert torch.version.cuda"`.
- [x] **Step 3: Commit `build(wave-1a): add Pillar 1 & 2 backend libraries and deterministic ruff config`**

---

### Task 1B: Domain Root-Cause Fixes, Pure Stdlib Upgrades & Algorithmic ABCs

**Files:**
- Create: `backend/src/domain/interfaces/ml_algorithms.py`
- Modify: `backend/src/domain/interfaces/__init__.py`
- Modify: `backend/src/domain/interfaces/catalog.py` (add non-abstract `ISeedDiscovery.list_related_artists(artist_name: str, *, limit: int = 10) -> Sequence[SeedArtist]`)
- Modify: `backend/src/domain/interfaces/repositories.py:130-165,261-355,680-695,988-995`
- Modify: `backend/src/domain/entities/analytics.py:109-205`
- Modify: `backend/src/domain/entities/track.py:200-224`
- Modify: `backend/src/domain/entities/__init__.py`
- Modify: `backend/src/domain/errors.py`
- Modify: `backend/src/data/errors.py`
- Modify: `backend/src/domain/_validation.py:20-45`
- Modify: `backend/src/domain/value_objects/audio_features.py:55-124,225-247`
- Modify: `backend/src/domain/genres.py:78-169,259-307,435-485`
- Modify: `backend/src/domain/use_cases/manage_catalog.py:60-140,370-395,630-755`
- Modify: `backend/src/domain/use_cases/dj_set_helper.py:135-465`
- Modify: `backend/src/domain/use_cases/analyze_dj_set.py:145-275,435-565,655-681`
- Modify: `backend/src/domain/use_cases/index_catalog.py:166-199,295-330,420-440,534-555,706-770`
- Modify: `backend/src/domain/use_cases/import_local_library.py:95-315`
- Modify: `backend/src/domain/use_cases/download_tracks.py:120-250`
- Modify: `backend/src/domain/use_cases/fetch_catalog_metadata.py:24-185,206-252`
- Modify: `backend/src/domain/use_cases/fetch_artist_tracks.py:180-220` (use `resolve_canonical_ids` for `auto_index=True`)
- Modify: `backend/src/domain/use_cases/crawl_itunes_seeds.py:59-186`
- Modify: `backend/src/domain/use_cases/build_seed_list.py:90-108`
- Modify: `backend/tests/presentation/api_fakes.py:254-315,458-518` (sync `FakeTrackRepository.list_artists_summary` & `get_track_taste_ranking`/`find_taste_matches` kwargs, recording `"exclude_liked_artists"` / `"diversity"` in `self.taste_kwargs` only when non-default so `test_api_routes.py:980-992` stays green after Task 1B)
- Test: `backend/tests/domain/` (`test_domain_purity.py`, `test_manage_catalog.py`, `test_dj_set_helper.py`, `test_analyze_dj_set.py`, `test_index_catalog.py`, `test_import_local_library.py`, `test_download_tracks.py`, `test_fetch_catalog_metadata.py`, `test_crawl_itunes_seeds.py`, `test_build_seed_list.py`, `test_genres.py`, `test_interfaces.py`, `test_audio_features.py` / entity tests)

**Interfaces:**
- Produces:
  - `ISequenceOptimizer.optimize(score_matrix: Sequence[Sequence[float]], *, lock_first: bool = False) -> tuple[int, ...]`
  - `ITracklistAligner.align(passages: Sequence[TimeRange], references: Sequence[TrackReference], *, lead_tolerance_seconds: float = 30.0) -> Mapping[int, TrackReference]` and `are_same_track(a_artist: str, a_title: str, b_artist: str, b_title: str) -> bool`
  - `SimilarArtistsResult`, `MalformedSeedsPurgeResult`, `ArtistPreviewTrack`, `ArtistLivePreviewResult`, `RelatedArtistCandidate`, `IndexQueueArtistItem`, `IndexQueuePreviewResult`, `ArtistBlacklistedError(ValueError)`, `ProviderNotFoundError(ProviderError)`
  - `TrackReference(artist, title, timestamp=None, confidence=1.0, start_seconds=None)` (`start_seconds` 5th field preserving positional callers)
  - `CamelotKey.from_pitch_class(pitch_class: int, mode: Literal["major", "minor"]) -> CamelotKey`
  - `ITrackAnalyticsStore.list_artists_summary(..., genres=(), genre_mode="any", max_year=None, include_unknown_year=False)`, `get_track_taste_ranking(..., exclude_liked_artists=False, diversity=0.0)`, `find_taste_matches(..., exclude_liked_artists=False, diversity=0.0)` (slicing `ranking` in insertion order without score re-sort when `diversity > 0.0`), **non-abstract** `find_similar_artists_by_seed_keys` (`return (0, ())`), **non-abstract** `ITrackReadStore.resolve_canonical_ids(tracks)` (`tuple(dict.fromkeys(t.id for t in tracks if t.id))`), **non-abstract** `ITrackReadStore.resolve_index_candidate_ids(...)` (pure-stdlib fallback over `list_reindexable`/`list_unembedded` + `normalize_artist_key` + `track_passes_backlog_gate` + `liked_artist_keys`), **non-abstract** `ITrackAnalyticsStore.preview_index_queue` (`return IndexQueuePreviewResult(0, 0, ())`), **non-abstract** `ISeedRepository.purge_malformed_seeds_report` (`return MalformedSeedsPurgeResult(0, 0, ())`), **non-abstract** `ISeedDiscovery.list_related_artists` (`return ()`), `ManageCatalog.get_similar_liked_artists`, `ManageCatalog.preview_remote_artist`, `ManageCatalog.discover_related_from_taste` (Deezer `seed_discovery` + local SQLite only, zero iTunes calls)

- [x] **Step 1: Write failing RED tests across `backend/tests/domain/`**
  - `SimilarArtistMatch` constructs without `AttributeError`; `TrackReference(..., start_seconds=270.0)` works without `TimeRange`; `normalize_artist_key("SØNIN") == "sonin"` and `"Æ:THER" == "ae ther"`; `EmbeddingVector.cosine_similarity` uses `math.sumprod`/`math.hypot`; `CamelotKey.from_pitch_class(0, "major") == CamelotKey("8B")`.
  - `TRUSTED_SEED_SOURCES` includes `"deezer-graph"`, `"liked-related"`, `"dj-set"`; `classify_fetched_track("Solomun", "Track", "Indie Dance", 2023, trusted_artist=True, electronic_only=True)` accepts `"Indie Dance"`.
  - `ManageCatalog` preserves `unknown_year_count`/`unknown_genre_count` on taste-filtered previews, counts distinct per-artist `protected_planned_set_tracks`, invalidates caches & raises `ArtistBlacklistedError` on `like_artist`, previews remote artists read-only (`preview_remote_artist`, zero DB writes, `classify_fetched_track` dispositions + playable `preview_url`), and discovers related artists from disk/liked roots (`discover_related_from_taste` using `seed_discovery.list_related_artists` + local SQLite only, zero `catalog_provider`/iTunes calls).
  - `DJSetHelper` deduplicates `track_ids`, computes & passes real CLAP `audio_similarity = round(max(0.0, min(1.0, t1.embedding.cosine_similarity(t2.embedding))) * 100.0, 1)` into `evaluate_transition` in `auto_sequence`/`evaluate_sequence`/`find_bridge` (when both tracks have embeddings, else `None`), delegates `auto_sequence` (including `n == 2` when `not lock_first`) to `ISequenceOptimizer` via `asyncio.to_thread` (deleting the broken 2-opt loop), sets `SearchFilter.source_filter="local"` when `local_only=True`, and strips `\r\n` in `export_m3u8`.
  - `AnalyzeDJSet` aligns start-only YouTube timestamps on >180s passages via `ITracklistAligner` (defaulting to start-anchored stdlib fallback when aligner is None), pools embeddings on `_merge_duplicate_passages`, pins `worker_initializer`, and shuts down executor off-loop.
  - `IndexCatalog` accepts optional `liked_artist_repository`, re-raises `CancelledError` in `finally`, creates executors inside `try:`, aborts on `BrokenProcessPool`, uses full `page_size` under backlog gates, and supports targeted `artists`, `liked_only`, and `prioritize_liked` via `resolve_index_candidate_ids` (enforcing `max_failures` & `track_passes_backlog_gate`); `ImportLocalLibrary` runs workers concurrently, pins `worker_initializer`, and preserves scanned ID3 `bpm`/`key`; `FetchCatalogMetadata` & `FetchArtistTracks` resolve deduplicated canonical IDs via `resolve_canonical_ids` on `auto_index=True`, and `FetchCatalogMetadata` supports explicit `seed_names` + `auto_index` (`tracks_indexed` in `FetchMetadataResult`); `DownloadTracks`, `CrawlITunesSeeds`, `BuildSeedList` fixes pass.
- [x] **Step 2: Run domain pytest and verify new tests FAIL**
- [x] **Step 3: Implement Task 1B in pure stdlib (`domain/`) + `data/errors.py` + `api_fakes.py:458`**
- [x] **Step 4: Run `pytest backend/tests/domain/ -q` and full `pytest -m "not browser" -q` and verify PASS**
- [x] **Step 5: Commit `feat(wave-1b): fix domain P0s, add pure stdlib upgrades, and extract ML algorithm ABCs`**

---

### Task 1C: Pillar 1 ML, DSP, Taste & Algorithm Library Replacements (`PyAV`, `ruptures`, `scikit-learn`, `scipy`, `networkx`, `soundfile`)

**Files:**
- Create: `backend/src/data/ml/sequence_optimizer.py`
- Create: `backend/src/data/ml/tracklist_aligner.py`
- Create: `backend/src/data/ml/taste_engine.py`
- Modify: `backend/src/data/ml/ffmpeg_decoder.py:1-355`
- Modify: `backend/src/data/ml/set_segmenter.py:1-605`
- Modify: `backend/src/data/ml/librosa_analyzer.py:40-360`
- Modify: `backend/src/data/ml/clap_embedder.py:50-360,520-585`
- Modify: `backend/src/data/datasources/remote/shazam_client.py:95-215`
- Modify: `backend/src/data/colab_pilot/worker.py` (mirror `MIN_TAIL_SAMPLES = 24_000` & `scipy` key/BPM parity) + regenerate `notebooks/digdeeper_colab_index_pilot.ipynb`
- Test: `backend/tests/data/test_ffmpeg_decoder.py`, `backend/tests/data/test_set_segmenter.py`, `backend/tests/data/test_librosa_analyzer.py`, `backend/tests/data/test_clap_embedder.py`, `backend/tests/data/test_shazam_client.py`, `backend/tests/data/test_colab_pilot.py`, plus new `backend/tests/data/test_ml_algorithms.py`

**Interfaces:**
- Consumes: `ISequenceOptimizer`, `ITracklistAligner`, `CamelotKey.from_pitch_class` from Task 1B
- Produces:
  - In-RAM `PyAV` `FFmpegAudioDecoder` (zero `ffmpeg.exe` subprocesses, 45s cap scoped to `decode_url`, seekable `.m4a` `BytesIO`, `container.seek` for `decode_segment`)
  - `PyAV` + `ruptures.KernelCPD` + single-STFT `SetSegmenter` (~340 LOC deleted; retains optional `stream_factory` constructor injection solely for synthetic PCM unit tests)
  - `SciPySequenceOptimizer` (`scipy.optimize.milp` HiGHS exact ATSP for `N <= 45` + `networkx` `simulated_annealing_tsp` for `N > 45`)
  - `HungarianTracklistAligner` (`scipy.optimize.linear_sum_assignment` + `rapidfuzz.fuzz.token_set_ratio`)
  - `SklearnTasteEngine` (`sklearn.cluster.KMeans` spherical multi-cluster taste model with `1/sqrt(artist_count)` weight normalization, `unique_vectors = np.unique(np.round(unit_seeds, 4), axis=0).shape[0]`, fast-path `K == 1` via `np.average(..., weights=eff_weights)` for `N < 8` or `unique_vectors == 1`, L2-renormalized `cluster_centers_` + weighted `prior_k = sum(eff_weights[labels == k])`, bounded-memory streamed CSLS anti-hubness scaling against `S <= 256` reference vectors via median-centered positive-hub penalty `clamp(raw_cos - 0.25 * max(0.0, r_knn - median_r_knn), 0.0, 1.0)` for `M >= 32`, and greedy MMR diversity re-ranker over top `P <= 250` candidates returning MMR-ordered `dict[str, float]`)
  - `scipy`-backed `LibrosaFeatureExtractor`, PyTorch-pooled `ClapAudioEmbedder` (with RMS energy-gated core-audio window pooling on full tracks `> 45.0 s`), `soundfile`-backed `ShazamFingerprinter.pcm_to_wav`

- [x] **Step 1: Write failing RED tests (`test_ml_algorithms.py`, updated `test_ffmpeg_decoder.py`, `test_set_segmenter.py`, `test_librosa_analyzer.py`, `test_clap_embedder.py`, `test_shazam_client.py`, `test_colab_pilot.py`)**
  - `SciPySequenceOptimizer` finds globally optimal asymmetric `ramp_up` order (beating reversed 2-opt) across `n = 0, 1, 2, 10` with `lock_first=True` and `lock_first=False`; `HungarianTracklistAligner` assigns 1-to-1 start timestamps inside `-lead_tolerance_seconds <= (ref_start - passage.start_seconds) < passage.duration_seconds` on 240s passages while rejecting out-of-window comments via slack/`INF_COST` cutoff (never forcibly assigning unrelated comments!) and matching `"Eternity"` with `"Eternity (Extended Mix)"` via `rapidfuzz`.
  - `FFmpegAudioDecoder` decodes real in-memory `.wav`/`.m4a`/`.ogg` bytes via `PyAV` (`thread_count = 1`, flushing `resampler.resample(None)` at EOF), trims pre-roll PTS samples on `container.seek(..., backward=True)` in `decode_segment`, maps `av.FFmpegError` to `AudioDecodeError` (and raises `PreviewTransientError` when `tenacity` exhausts transient HTTP retries), and enforces streaming HTTP byte limit and `45s` cap **only** on `decode_url` (leaving `decode` and `decode_segment` untruncated).
  - `SetSegmenter` computes one STFT `S` + `log_mel` (`S=S` into `chroma_stft`, `S=log_mel` into `mfcc` and `onset_strength(..., center=False)`), detects transitions accurately via `ruptures.KernelCPD(kernel="linear", min_size=max(2, ...))` (scaling `pen = alpha * min_frames`, short-circuiting `len(features) < 2 * min_frames` or constant features, slicing `bkps[:-1]`), and embeds semantic windows incrementally in batches `<= 16` with zero drift across odd chunk sizes and overlapping/non-overlapping hops.
  - `LibrosaFeatureExtractor` uses transposed `scipy.linalg.circulant(profile).T` + `cdist` (guarding zero-variance chroma -> `None`, passing all 9 `test_camelot_mapping` cases in `test_librosa_analyzer.py:98-120`), fits `CubicSpline` only on a local finite 5-point slice `score[lo:hi]` around interior `best` (never passing `-np.inf` lags), survives negative autocorrelation, and matches `worker.analyze_pcm` parity; `ClapAudioEmbedder` & `WorkerClapEmbedder` drop `< 0.5 s` (`480`-sample) micro-tails while duration-weighting `>= 0.5 s` (`48_000`-sample) tails, down-weight `< 0.35 * median_rms` sparse intro/outro drum tails on full tracks `> 45.0 s` while leaving `<= 45.0 s` previews untouched, reject mixed sample rates with `EmbeddingError` before non-48kHz `ValueError`, and don't lock `CLAP_BATCH_SIZE=auto` at 24 on first `N=32` cuDNN probe; `SklearnTasteEngine` separates orthogonal multi-genre taste pockets (`N >= 8`) where a single global centroid collapses to `~70%`, drops `weight <= 0.0` seeds, dampens prolific single-artist dominance (`1/sqrt(n)`), penalizes dense hub vectors via CSLS, and diversifies top-$N$ lists via MMR.
  - `ShazamFingerprinter.pcm_to_wav` encodes via `soundfile` (NaN-safe, 100× faster) and re-checks `_circuit_open` inside semaphore.
- [x] **Step 2: Run targeted pytest and verify FAIL**
- [x] **Step 3: Implement Task 1C replacements and regenerate `notebooks/digdeeper_colab_index_pilot.ipynb`**
- [x] **Step 4: Run `pytest backend/tests/data/ backend/tests/domain/test_domain_purity.py -q` and verify PASS**
- [x] **Step 5: Commit `refactor(wave-1c): replace custom DSP/FFmpeg/TSP/matcher/WAV algorithms with PyAV, ruptures, scipy, networkx, rapidfuzz, and soundfile`**

---

## Wave 2 — Pillar 2: Backend Storage, Parsers, LLM, Colab & Typed FastAPI OpenAPI

### Task 2A: SQLite `FTS5` + `PRAGMA user_version`, LanceDB `NaN` Guards, `filelock>=4.0` & `cachetools.TTLCache`

**Files:**
- Modify: `backend/src/data/datasources/local/sqlite_client.py:316-487,748-793`
- Modify: `backend/src/data/datasources/local/lancedb_client.py:280-360,460-755,880-898`
- Modify: `backend/src/data/repositories/write_lock.py:1-197`
- Modify: `backend/src/data/repositories/liked_artist_repository.py:25-99`
- Modify: `backend/src/data/repositories/track_repository.py:110-185,280-475,620-680,885-915,1245-1255,1520-1865`
- Modify: `backend/src/data/repositories/track_analytics_queries.py:128-230,340-825`
- Modify: `backend/src/data/repositories/seed_repository.py:330-460`
- Modify: `backend/src/data/repositories/staged_review_repository.py:31-56,110-330`
- Modify: `backend/src/data/repositories/cleanup_run_repository.py:370-475`
- Modify: `backend/src/data/repositories/blacklist_repository.py:135-150`
- Modify: `backend/src/data/mappers/track_mapper.py:45-67`
- Test: `backend/tests/data/` (`test_sqlite_client.py`, `test_lancedb_client.py`, `test_catalog_write_lock.py`, `test_liked_artist_repository.py`, `test_track_repository.py`, `test_sqlite_seed_repository.py`, `test_staged_review_repository.py`)

- [x] **Step 1: Write failing RED tests**
  - `SQLiteClient.transaction()` starts `BEGIN IMMEDIATE` and suppresses secondary rollback errors; `_migrate()` tracks `PRAGMA user_version`, re-normalizes pre-existing `[øØłŁæÆœŒđĐðÐþÞß]` keys across `tracks`/`blacklist`/`liked_artists`/`seed_artists`, and runs `INSERT INTO tracks_fts(tracks_fts) VALUES('rebuild')` + `AFTER INSERT/DELETE/UPDATE OF title, artist` `'delete'` sync triggers; `HybridTrackRepository.search_tracks` uses SQLite `FTS5` (`"tok"*` double-quote escaping + escaped `LIKE ... ESCAPE '\'` filter/fallback for `%` and `_`) matching `"Solomun"` for `"solom"` and safely handling `"Alar & Korolova - Symphony"`, `"- & /"`, `"100%"`, and `"_"`.
  - `SQLiteLikedArtistRepository.get_liked_keys()` invalidates on `cache_revisions('liked_artists')`.
  - `CrossProcessCatalogWriteLock` uses a **fresh** `filelock.AsyncFileLock(..., thread_local=False, preserve_lock_file=True)` per non-reentrant acquire (2 concurrent tasks on same instance contend properly), awaits `await lock.release()` in nested `finally` even on `CancelledError`, binds reentrancy to `asyncio.current_task()`, and fails fast on `PermissionError`.
  - `LanceDBClient` raises `ValueError` on `NaN`/`Inf` in `upsert_many` & `search`, logs `WARNING` on corrupt stored vectors instead of scoring `100.0%`, doesn't create tables on pure reads, and serializes writes/`clear_all` against `_maintenance_lock`.
  - `HybridTrackRepository` uses bounded `cachetools.TTLCache` (preserving `self._taste_scores_cache` attribute name for `test_track_repository.py:1552`, `frozenset` keys, cold-start first-call cache hit), syncs `_sync_catalog_revision()` before `tx1` without redundant post-tx refresh, preserves `bpm`/`camelot_key` via `COALESCE` in `tx2`, self-heals missing LanceDB vectors (`is_embedded=0` in `tx1` + `tx_outcome["committed"]` rollback), coerces legacy `""` strings in mappers, batches artwork via `ROW_NUMBER()`, uses `char(31)` `GROUP_CONCAT`, applies post-`GROUP BY` `HAVING` in `list_artists_summary_by_names()` (preserving `"local" in artist.sources`), uses `instr(tracks.normalized_key, '|')` indexed `NOT EXISTS` blacklist SQL, fixes all 3 Taste seed/candidate bugs (`_HAS_LOCAL_SQL` includes AMDL-downloaded files with `local_path` in `local` taste seeds, in `CatalogAnalytics.local_taste_count`, and excludes them when `exclude_local=True` across exact & `approx=True`; `mode="both"` accumulates `local_weight + liked_weight` and drops `<= 0` weights; blacklisted artists/tracks excluded from taste seeds & rankings), streams seed vectors via `LanceDBClient.fetch_seed_vectors` (never calling `get_vectors`), scores via `SklearnTasteEngine` multi-cluster centroids across `get_track_taste_ranking` (preserving MMR insertion order when `diversity > 0.0`), `find_taste_matches` (preserving MMR order when `diversity > 0.0`; when `approx=True`, passing full `limit=candidate_limit` to each of the $K$ `self._vectors.search` probes per `test_track_repository.py:3333,3344` and enforcing `exclude_local`/`exclude_liked_artists`/blacklist/MMR), `get_artist_taste_scores_with_counts` (calling `compute_similarity_to_vector(centroid_k)` across $K$ centroids for `test_track_repository.py:1531`), **and** `TrackAnalyticsQueriesMixin.get_artist_taste_scores_for_artists` (calling `score_track_ids_against_vector(centroid_k, ...)` across $K$ centroids for `test_track_repository.py:1471-1490`), implements SQL `resolve_canonical_ids`, `resolve_index_candidate_ids`, & `preview_index_queue` (`artists`, `liked_only`, `prioritize_liked`), implements `find_similar_artists_by_seed_keys`, and `SQLiteSeedRepository` implements `purge_malformed_seeds_report` + `purge_seeds(status="")` guard.
- [x] **Step 2: Run targeted pytest and verify FAIL**
- [x] **Step 3: Implement Task 2A storage/repository upgrades**
- [x] **Step 4: Run targeted pytest and verify PASS**
- [x] **Step 5: Commit `refactor(wave-2a): adopt SQLite FTS5, filelock, cachetools TTLCache, and harden LanceDB/SQLite atomicity`**

---

### Task 2B: `mutagen`, `psutil`, `openai` + `json-repair`, `tenacity`, `pathvalidate` & `ftfy` Adapters

**Files:**
- Create: `backend/src/data/datasources/remote/retry.py`
- Modify: `backend/src/data/datasources/local/local_library_scanner.py:1-185`
- Modify: `backend/src/data/llm/multi_llm_client.py:1-386`
- Modify: `backend/src/data/datasources/remote/rate_limiter.py:30-117`
- Modify: `backend/src/data/datasources/remote/itunes_provider.py:86-135,260-300,390-475`
- Modify: `backend/src/data/datasources/remote/deezer_seed_crawler.py:140-160,260-471`
- Modify: `backend/src/data/datasources/remote/ytdlp_downloader.py:165-315`
- Modify: `backend/src/data/datasources/remote/amdl_http_downloader.py:25-45,160-170,290-455,630-790`
- Modify: `backend/src/data/ml/hardware_probe.py:50-141`
- Modify: `backend/src/data/colab_pilot/disk_io.py:1-303`
- Modify: `backend/scripts/bench_index_pipeline.py:15-25,168-180,260-345,550-565`
- Test: `backend/tests/data/test_local_library_scanner.py`, `backend/tests/data/test_llm_client.py`, `backend/tests/data/test_rate_limiter.py`, `backend/tests/data/test_itunes_provider.py`, `backend/tests/data/test_deezer_crawler.py`, `backend/tests/data/test_ytdlp_downloader.py`, `backend/tests/data/test_amdl_downloader.py`, `backend/tests/data/test_colab_pilot.py`

- [x] **Step 1: Write failing RED tests**
  - `LocalLibraryScanner` reads `.ogg`/`.mp3` tags, `TBPM` (`40..220`), musical/Camelot `TKEY` (`"Am" -> "8A"`), and repairs `"Ben BÃ¶hmer"` mojibake via `mutagen` + `ftfy` (keeping injected `ffprobe_runner` `-show_streams` working) and skips `NaN` duration safely.
  - `MultiLLMClient` uses `openai.AsyncOpenAI` + Pydantic schemas + `json_repair.loads` fallback (handling `Here are [25] tracks` prose, unescaped quotes, 400 `response_format` fallback even at `max_retries=0`, and start-only `TrackReference.start_seconds` while keeping `.endpoint` property compatible with `test_llm_client.py:73`).
  - `AsyncTokenBucket` preserves token credit across cancellation and supports `penalize(delay)`; `tenacity` retry helper adds jitter + `Retry-After` cap; `ITunesProvider` uses `cachetools.TTLCache`, separates `search_tracks` from `list_artist_tracks` (`artistTerm`), and follows redirects with size cap in `fetch_preview`; `DeezerSeedCrawler` raises `ProviderNotFoundError` on `code=800` (caught with warning in `_get_related_artists`/`_resolve_artist_id`/`_get_chart_artists`/`crawl`), implements `list_related_artists(artist_name, *, limit=10)`, and validates ASCII numeric Deezer/liked-related `external_id`s.
  - `YtDlpSetDownloader` sets YouTube `max_comments`, unwraps dict playlists, probes missing duration via `mutagen`/`ffprobe`, and filters `.part`/`.info.json`; `AmdlHttpTrackDownloader` uses `pathvalidate.sanitize_filename` (blocking `CON`/`AUX`/`NUL` & capping Windows `MAX_PATH <= 240`), serializes destination reservation, enforces 65% duration guard from `90s`, and awaits cancelled `_startup_tasks`.
  - `HardwareProbe` (using `av.library_versions` fallback only when `self._ffmpeg_bin == "ffmpeg"` so `test_hardware_probe.py:10,33` passes), `disk_io.py` (preserving `drive_reader`/`process_reader` seams while replacing raw `ctypes` process/disk readers with `psutil`), and `bench_index_pipeline.py` (`PreviewDownloadError` + pipe drain) pass cleanly.
- [x] **Step 2: Run targeted pytest and verify FAIL**
- [x] **Step 3: Implement Task 2B library replacements**
- [x] **Step 4: Run targeted pytest and verify PASS**
- [x] **Step 5: Commit `refactor(wave-2b): adopt mutagen, openai+json-repair, psutil, tenacity, cachetools, pathvalidate, and ftfy`**

---

### Task 2C: `pydantic-settings`, `Pydantic v2` + `orjson` Colab/Jobs/OpenAPI `response_model`s, `UploadFile`, `fastapi.sse`, Shutdown & Ruff Zero-Errors

**Files:**
- Create: `backend/src/presentation/api/job_schemas.py`
- Create: `backend/scripts/export_openapi.py`
- Create: `backend/tests/presentation/test_cli_commands.py`
- Modify: `backend/src/container.py:70-675,840-855`
- Modify: `backend/src/data/colab_pilot/results_format.py:1-279`
- Modify: `backend/src/data/colab_pilot/manifest.py:80-165`
- Modify: `backend/src/data/colab_pilot/bundle.py:180-485,665-720,1010-1265,1385-1820`
- Modify: `backend/src/data/colab_pilot/storage_guard.py:16-65,135-175`
- Modify: `backend/src/data/colab_pilot/benchmark.py:401` (switch `dataclasses.replace(settings, ...)` to `settings.replace(...)`)
- Modify: `backend/src/data/colab_pilot/importer.py:80-90,205-255`
- Modify: `backend/src/data/colab_pilot/exporter.py:300-385`
- Modify: `backend/src/data/colab_pilot/worker.py:565-585,1505-1530` + regenerate `notebooks/digdeeper_colab_index_pilot.ipynb`
- Modify: `backend/src/presentation/api/host_origin_policy.py:1-95`
- Modify: `backend/src/presentation/api/app.py:75-256`
- Modify: `backend/src/presentation/api/server.py:30-85`
- Modify: `backend/src/presentation/api/job_manager.py:100-285,530-535,850-940,1050-1424`
- Modify: `backend/src/presentation/api/schemas.py:1-525`
- Modify: `backend/src/presentation/api/routes/catalog.py`, `jobs.py`, `pilot.py`, `sets.py`, `set_helper.py`, `hardware.py`
- Modify: `backend/src/presentation/cli/pipeline_commands.py`, `curation_commands.py`, `pilot_commands.py`
- Modify: `backend/scripts/bench_index_pipeline.py:373-386` (switch `dataclasses.replace(Settings.from_env(...), ...)` to `Settings.from_env(...).replace(...)`)
- Modify: `backend/tests/data/test_lancedb_client.py:59` (switch `dataclasses.replace(settings, ...)` to `settings.replace(...)`)
- Modify: `backend/tests/presentation/api_fakes.py`
- Test: `backend/tests/test_container.py`, `backend/tests/data/test_colab_pilot.py`, `backend/tests/data/test_lancedb_client.py`, `backend/tests/presentation/test_cli_repair.py`, `backend/tests/presentation/test_host_origin_policy.py`, `backend/tests/presentation/test_api_routes.py`, `backend/tests/presentation/test_job_manager.py`, `backend/tests/presentation/test_server_shutdown.py`, `backend/tests/presentation/test_cli_commands.py`

**Interfaces:**
- Produces:
  - `Settings(BaseSettings)` via `pydantic-settings` (`SettingsConfigDict(extra="ignore", frozen=True, populate_by_name=True)`, `AliasChoices`, `Settings.replace(**changes)`, preserved `STORAGE_DIR` `os.environ` vs `.env` child precedence per `test_cli_repair.py:116-156`, empty-string unset handling, `Container._start_inner` constructing **`self.index_catalog = IndexCatalog(..., liked_artist_repository=self.liked_artist_repository)` BEFORE `self.fetch_catalog_metadata = FetchCatalogMetadata(..., index_catalog=self.index_catalog)`**, wired `ManageCatalog(catalog_provider=self.itunes_provider, seed_discovery=self.deezer_crawler)`, `SciPySequenceOptimizer`, `HungarianTracklistAligner`, `worker_initializer`, `close(shutting_down=True)`, `release_cache()`, `AsyncExitStack`, updated `.replace(...)` across all **6** call sites: `storage_guard.py:169`, `benchmark.py:401`, `pilot_commands.py:741`, `pipeline_commands.py:357`, `test_lancedb_client.py:59`, `scripts/bench_index_pipeline.py:378`)
  - `orjson` + Pydantic v2 Colab validation & single-pass off-loop `_extract_raw_bundle_inputs_sync` (inside `if colab_tracker is not None:`) + `bytes | IO[bytes]` support
  - Background-safe `202 Accepted` `POST /api/pilot/import` (`@router.post("/import", status_code=202, response_model=JobStartResponse, openapi_extra=...)`, `request: Request`, pre-read `409` upload lock & `413` `Content-Length` check, `request.form(max_part_size=...)` stream-copied off-loop into **caller-owned** `SpooledTemporaryFile` handles checking `> 0` bytes (`0` bytes -> `422`) and closing handles in `routes/pilot.py`'s `except:` block on pre-handoff failure, `_source_byte_length(results_source) > 0` check in `JobManager.start_pilot_import` instead of `if not results_bytes:`, and `JobManager._close_pilot_import_payload()` invoked across `_run_import_colab` `finally:`, `_run` `finally:`, `cancel()`, and `shutdown()`, plus raw-body fallback on non-multipart `Content-Type` keeping all 12+ `test_api_routes.py` binary tests green)
  - Native `fastapi.sse.EventSourceResponse` (`@router.get("/stream", response_class=EventSourceResponse)` generator yielding `ServerSentEvent` with `event=None` from `JobManager.stream_events`, while `JobManager.stream` formats `str` frames with `data_str=None` on heartbeats for all 15+ `test_job_manager.py` callers; `_STREAM_CLOSE` sentinel, late-joiner `"state"` + terminal event, primed `_cached_memory`)
  - **100% typed Pydantic v2 `response_model=` DTOs on every `"application/json"` FastAPI route + explicit non-JSON `response_class`es** (`include_in_schema=False` on `api_catch_all`, `response_model=HealthResponse` on `GET /api/health`, `response_model=JobStartResponse` on `POST /api/pilot/import`, `response_class=FileResponse` on track audio endpoints, `response_class=Response` + `application/zip` OpenAPI `responses=` on `POST /api/pilot/export`, `response_class=Response` + `audio/x-mpegurl` OpenAPI `responses=` on `GET /api/set-helper/sets/{set_id}/export.m3u8`) + `backend/scripts/export_openapi.py` outputting deterministic `openapi.json` for Wave 3 `openapi-typescript`

- [x] **Step 1: Write failing RED tests across `test_container.py`, `test_colab_pilot.py`, `test_host_origin_policy.py`, `test_api_routes.py`, `test_job_manager.py`, `test_server_shutdown.py`, `test_cli_commands.py`**
  - `Settings` (`pydantic-settings`) treats empty env strings as unset, validates positive finite timeouts, constructs `container.index_catalog` before `container.fetch_catalog_metadata` (`assert container.fetch_catalog_metadata._index_catalog is container.index_catalog`), and wires `manage_catalog._catalog_provider`, `manage_catalog._seed_discovery`, `sequence_optimizer`, `tracklist_aligner`, and `worker_initializer`.
  - Colab `results_format.py` / `bundle.py` validate via `orjson` + Pydantic v2 (`allow_inf_nan=False`), accept `SpooledTemporaryFile`, protect custom `STORAGE_DIR` in `storage_guard`, and block redirect SSRF + streaming bombs in `worker.PreviewDecoder._download`.
  - `app.py` returns `503` when `frontend/dist/index.html` is missing; `resolve_local_api_policy` rejects wildcards/ports while allowing `[::1]`; `OriginEnforcementMiddleware` is pure ASGI; `POST /api/jobs` validates via `job_schemas.py` (bounds, `strict_review_broad_electronic`, `artists`/`seed_names` `list[str] | str` validator preserving comma-containing list items, non-null cookie rejection, SSRF + `FakeContainer.dns_resolver`, UNC rejection, preserved `_validate_index` & `JobParamError` substrings & single-line operational `job.error` messages).
  - `POST /api/pilot/import` accepts standard `multipart/form-data` `UploadFile` (`results_file`, optional `upload_file`) with pre-read `409` upload lock; `/api/jobs/stream` uses `EventSourceResponse` (`event=None`); `GET /api/catalog/liked-artists/similar` uses `ManageCatalog`; `GET /api/catalog/preview-artist` (`ArtistLivePreviewResponse`, no write lock), `POST /api/catalog/liked-artists/discover-related` (`DiscoverRelatedRequest`/`DiscoverRelatedResponse`, no write lock when `save_as_pending_seeds=False`, lock only around `record_discovery` after HTTP when `True`), and `POST /api/catalog/index-preview` (`IndexQueuePreviewRequest`/`IndexQueuePreviewResponse`, no write lock) map `ArtistBlacklistedError -> 409`, `ProviderNotFoundError -> 404`, `ProviderRateLimitError -> 429`, `ProviderError -> 502`; `GET /api/catalog/taste-ranking` supports `exclude_liked_artists` and `diversity` (forwarding extra kwargs only when non-default so `test_api_routes.py:980-992` passes, and preserving MMR order without `taste_percent` re-sort when `diversity > 0.0`); `POST /api/jobs` `index` (`artists`, `track_ids`, `liked_only`, `prioritize_liked`, passing `liked_artist_repository` in `factory_kwargs` and scoped `job.total`) and `fetch-metadata` (`seed_names`, `auto_index`, scoped `job.total` and `getattr(result, "tracks_indexed", 0)`) forward selective scope kwargs cleanly; `POST /api/catalog/seeds/purge-malformed?dry_run=...` returns `{purged, scanned, removed_seeds, sample_names}`; `GracefulUvicornServer` detaches stuck `_default_executor` and closes container on `force_exit=True`.
  - Every `"application/json"` FastAPI route in `app.openapi()["paths"]` (`api_catch_all` excluded via `include_in_schema=False`) declares a concrete response schema (no untyped `{}` object responses), and `export_openapi.py` writes valid OpenAPI JSON cleanly.
  - CLI tests (`dig index` no `os.environ` mutation, `dig like-artist` exit 1, `dig blacklist-list -q`, `dig seeds-purge --malformed`, `pilot` error handling, consistent `catalog_write_lock`).
- [x] **Step 2: Run targeted pytest and verify FAIL**
- [x] **Step 3: Implement Task 2C (switching the 34 `http://testserver` clients in `test_api_routes.py` to `http://127.0.0.1`), resolve all `ruff check --config backend/pyproject.toml backend/src backend/tests` errors (`0` remaining), and regenerate `notebooks/digdeeper_colab_index_pilot.ipynb` if `worker.py` was touched**
- [x] **Step 4: Run full Backend verification (`ruff check --config backend/pyproject.toml backend/src backend/tests`, `pytest backend/tests/domain/test_domain_purity.py -q`, `pytest -m "not browser" -q`) and verify 0 errors / 0 failures**
- [x] **Step 5: Commit `refactor(wave-2c): adopt pydantic-settings, orjson, UploadFile, fastapi.sse, complete OpenAPI response_models, and clear ruff`**

---

## Wave 3 — Pillar 3: Frontend Library Modernization, UI/Audio Fixes, E2E Screenshots & Docs Sync

### Task 3A: Frontend Stack Install (`vitest`, `eslint`), OpenAPI Client (`openapi-typescript` + `openapi-fetch`) & `zod` Settings

**Files:**
- Modify: `frontend/package.json`, `frontend/package-lock.json`, `frontend/tsconfig.json` (`allowImportingTsExtensions: true`, include `"tests"` & `"vitest.config.ts"`)
- Create: `frontend/vitest.config.ts`, `frontend/eslint.config.js`
- Create: `frontend/src/api/schema.d.ts` (generated from `backend/scripts/export_openapi.py` via `openapi-typescript`)
- Modify: `frontend/src/api/client.ts` (replace ~595 LOC of hand-rolled fetch wrappers with `openapi-fetch`, preserve `ApiError` with `.status`/`.code`/`.missingDigests` & `bulkDeleteArtists` preview-bound signature for `artistPagination.test.ts:39-49`, keep temporary no-op `registerHeardObserver`/`HeardTrackPayload` exports until Task 3B, pass `parseAs: "blob"` / `parseAs: "text"` for binary ZIP `/api/pilot/export` and M3U8 `/api/set-helper/sets/{set_id}/export.m3u8`, switch `importColabResults` to `FormData` with `bodySerializer: (body) => body` / direct `fetch`, widen `streamJobs` `onError?: (closed?: boolean) => void`)
- Modify: `frontend/src/types/apiTypes.ts` (re-export/derive REST types from `schema.d.ts` while retaining `JobEvent` and `PilotImportResponse` exports for SSE & async `job.result` consumers, deleting ~500 LOC of hand-maintained DTOs)
- Modify: `frontend/src/lib/format.ts:10-25` (fix `normalizePct`)
- Modify: `frontend/src/stores/settingsHelpers.ts`, `frontend/src/stores/settingsStore.ts`, `frontend/src/stores/persistGuard.ts` (adopt **`zod`** `SettingsSchema` while keeping `sanitizeArtistsPerPage`/`sanitizeDigSort`/`isMaxKeyDistance`/`legacyHarmonicModeToDistance`/`migrateSettings` exports on `settingsHelpers.ts` for `settingsStore.test.ts:3-15`, plus `swallowStorageErrors` outer wrapper keeping `persistGuard.test.ts:120-137` untouched)
- Modify: `frontend/tests/*.test.ts` (migrate 8 existing test files from `"node:test"` to `"vitest"` + add new OpenAPI/format/Zod hydration tests)

- [x] **Step 1: Install verified React 19 compatible Pillar 3 packages & configure `vitest` + `eslint`**
  - Install runtime (`@tanstack/react-query`, `openapi-fetch`, `radix-ui`, `zod`, `sonner`, `@dnd-kit/core`, `@dnd-kit/sortable`, `@dnd-kit/utilities`, `@tanstack/react-virtual`) and dev (`vite@^6.4.0`, `@types/node`, `vitest`, `@testing-library/react`, `@testing-library/user-event`, `@testing-library/jest-dom`, `jsdom`, `openapi-typescript`, `eslint`, `typescript-eslint`, `eslint-plugin-react-hooks`).
  - Export `openapi.json` via `backend/scripts/export_openapi.py` and run `openapi-typescript` to generate `frontend/src/api/schema.d.ts`.
- [x] **Step 2: Write failing RED Vitest tests**
  - `normalizePct(0.8)` returns `1` (not `80`); `SettingsSchema` round-trips `artistsPerPage`, clamps out-of-range numeric fields, and self-heals corrupt `localStorage` JSON; `swallowStorageErrors(skipUnchangedWrites(base))` catches storage quota errors while `persistGuard.test.ts:120-137` stays green; `client.purgeMalformedSeeds(true)` and `FormData` `importColabResults` match generated OpenAPI contracts.
- [x] **Step 3: Implement `openapi-fetch` client, `schema.d.ts` type bindings, `normalizePct`, and `zod` `settingsStore`**
- [x] **Step 4: Run `npm --prefix frontend run typecheck` and `npm --prefix frontend test` (`vitest run`) and verify all 57+ tests PASS**
- [x] **Step 5: Commit `refactor(wave-3a): adopt vitest, eslint, openapi-typescript, openapi-fetch, and zod settings schema`**

---

### Task 3B: `@tanstack/react-query` Server-State Migration & View Functional Bugfixes

**Files:**
- Create: `frontend/src/components/ArtistPreviewModal.tsx` (built directly on **`radix-ui` `Dialog`** with `<Dialog.Title>` & `<Dialog.Description>` — never `useModalFocusTrap` — for live remote artist preview with 30s `PlayerDock` playback + 1-click `Fetch & Index Now` / `Fetch Only` / `Blacklist`)
- Modify: `frontend/src/main.tsx` or `frontend/src/App.tsx` (mount `<QueryClientProvider>`)
- Modify: `frontend/src/views/Library.tsx` (replace 10 race/abort refs with `useQuery` `keepPreviousData` while disabling & click-guarding `"Next ›"` on `isFetching || isDebouncing` for `test_library_pagination_races.py:154-163`; add `track_title` field when `kind === "track"`; route `fetch-artist` / targeted `index` / `fetch-metadata` via `jobsStore.start`; scope `allChecked` to current page; add `⚡ INDEX SELECTED` & `📥 FETCH MORE` alongside `CLEANUP SELECTED` on checked artists without adding any `aria-label^="Open "` button inside `[data-testid="artist-list"]`; upgrade `SeedsBlacklist` with seed search/status/category filters, checkboxes, click-to-preview in `ArtistPreviewModal`, `⚡ FETCH & INDEX SELECTED`, and `🚫 BLACKLIST SELECTED`; paginate `ArtistModal`; apply `.density-row` & narrow `usePlayerStore` selector)
- Modify: `frontend/src/components/ArtistCleanupPanel.tsx` (`useQuery`/`useMutation`, reset `excludedArtists` cleanly, `.badge` -> `.pill`, preserve `<li>` `"KEEP"` rows & `"Deleted N artists / M tracks"` copy)
- Modify: `frontend/src/views/Builder.tsx` (`useQuery`/`useMutation`; fix `fmtPercent(res.average_score)` removing `* 100`; export active dirty crate locally; render bridge notes from `eval_from_a`/`eval_to_b`; `keyLabel(reference.key)`)
- Modify: `frontend/src/views/Dig.tsx` & `frontend/src/components/DigSeedPanel.tsx` (`useQuery` with automatic `AbortSignal`; add `NEW ARTISTS ONLY` `exclude_liked_artists` toggle, `DIVERSE MIX` `diversity` MMR toggle, and `EXPAND FROM TASTE` related-artist discovery drawer/panel connected to `ArtistPreviewModal` & selective `Fetch & Index`; clear `vibeRangeError` on `BPM MIN`/`MAX` edits; wire `<ErrorState onRetry>` for `"foryou"`)
- Modify: `frontend/src/views/Mix.tsx` (`useQuery` with debounced filters, guard empty `bpmTolerance`, reset `openMatches` on set switch, pass `queue` to `TrackRow`, auto-invalidate sets on `analyze-set` completion, remove dead HTTP cookie inputs + add `.env`/CLI note)
- Modify: `frontend/src/views/Pipeline.tsx` & `frontend/src/views/pipelineParams.ts` (`useQuery`, add targeted `artists` — splitting `f.key === "artists"` into `string[]` in `buildJobParams` at `pipelineParams.ts:349` — `liked_only`/`prioritize_liked` on `index` + `auto_index` on `fetch-metadata` + live `INDEX QUEUE PREVIEW` card via `POST /api/catalog/index-preview`, remove dead HTTP cookie params while keeping `pipelineParams.ts` zero-runtime-import & erasable-TS-only for `test_job_manager.py:799-824`, preserve `pilot-*` `data-testid`s, fix number inputs, `<ConfirmActionButton>` on Colab `DISCARD`, remove duplicate `resultNote`, `*-err` -> `*-danger`)
- Modify: `frontend/src/views/Dashboard.tsx` & `frontend/src/components/Shell.tsx` (`useQuery` for summary/analytics/taste & single deduplicated 30s `['health']` query; guard `Shell.tsx:42` `localStorage` read)
- Modify: `frontend/src/stores/likesStore.ts`, `frontend/src/stores/downloadActivityStore.ts`, `frontend/src/api/client.ts`, `frontend/src/components/ui.tsx`, `frontend/src/components/PlayerDock.tsx`, `frontend/src/components/MobileChrome.tsx`, `frontend/src/stores/playerStore.ts` (delete `collectHeardPayloads` & `registerHeardObserver` shim; switch all heard checks to `isTrackHeard(track) = overrides.get(track.id) ?? Boolean(track.is_heard)`; synchronize heard/download mutations with React Query cache + `playerStore.current` + `crateStore.tracks` so `↓ DL` flips to `LOCAL` across all mounted views; preserve `pendingIds: Set<string>` derived from in-flight mutations)
- Test: `frontend/tests/` (add JSDOM component/hook tests for `Library` track blacklist & page selection, `Builder` score/bridge/dirty export, `Dig` Vibe BPM error reset, and cross-view download `LOCAL` invalidation)

- [x] **Step 1: Write failing RED Vitest + Testing Library tests for the view & query invalidation fixes**
- [x] **Step 2: Run `npm --prefix frontend test` and verify new tests FAIL**
- [x] **Step 3: Implement `@tanstack/react-query` migration & view bugfixes across all views/stores**
- [x] **Step 4: Run `npm --prefix frontend run typecheck` and `npm --prefix frontend test` and verify PASS**
- [x] **Step 5: Commit `refactor(wave-3b): migrate server state to @tanstack/react-query and fix Library/Builder/Dig/Mix/Pipeline bugs`**

---

### Task 3C: `radix-ui`, `@dnd-kit`, `sonner`, `@tanstack/react-virtual`, Audio/SSE Polish & ESLint Clean Gate

**Files:**
- Modify: `frontend/src/components/ui.tsx` (delete `useModalFocusTrap`, adopt `radix-ui` `Tooltip` on `KeyPill`, apply `.density-row`/`.density-hide` & narrow selectors on `TrackRow`/`DownloadButton`, `Artwork` `onError` fallback)
- Modify: `frontend/src/components/PlayerDock.tsx` & `frontend/src/components/MobileChrome.tsx` (replace custom pointer seekbars with `radix-ui` `Slider`, replace `MobileDeckSheet` overlay with `radix-ui` `Dialog`)
- Modify: `frontend/src/stores/playerStore.ts` (fix mute/volume sync, empty-`src` `stop()` error suppression, `loadedmetadata` clip-duration `autoSkipIntro`, playback generation token against `AbortError` race)
- Modify: `frontend/src/stores/jobsStore.ts` (`onError(closed)` reconnect recovery, close on terminal `"state"`, preserve logs until `startJob` succeeds)
- Modify: `frontend/src/components/SetCrateDrawer.tsx` & `frontend/src/views/Builder.tsx` (adopt `radix-ui` `Dialog` on drawer, `radix-ui` `DropdownMenu` on `AUTO-SEQUENCE`, and **`@dnd-kit/sortable`** drag-and-drop reordering in both!)
- Modify: `frontend/src/views/Library.tsx`, `frontend/src/views/Dig.tsx`, `frontend/src/views/Pipeline.tsx`, `frontend/src/views/Settings.tsx` (`radix-ui` `Dialog` with `<Dialog.Title>`/`<Dialog.Description>` on `ArtistModal`, `radix-ui` `Switch`/`Slider` in `Settings.tsx`, **`@tanstack/react-virtual`** `useFlushSync: false` on unpaginated scroll lists `ArtistModal`/`Dig`/`Seeds`/`Blacklist`/`Pipeline` — **never** virtualizing 50-row server-paged `[data-testid="artist-list"]` in `ArtistsHub`!)
- Modify: `frontend/src/App.tsx` & `frontend/src/index.css` (mount `<Tooltip.Provider>` and **`sonner`** `<Toaster />` replacing ad-hoc transient status banners while preserving `"Approved N track(s) into catalog."` copy & surfacing `likesStore`/download errors; `*-danger` tokens; `if (e.defaultPrevented) return;` + `el instanceof Element` SVG-safe `Space` shortcut guard; narrow `KeyboardShortcuts` selector)
- Test: `frontend/tests/` (add JSDOM tests for `playerStore`/`PlayerDock` Radix Slider & audio bugs, `jobsStore` SSE lifecycle, Radix `Dialog` focus/Escape, and `App.tsx` SVG `<g role="link">` Space guard)

- [x] **Step 1: Write failing RED Vitest + Testing Library tests for `playerStore`, `jobsStore`, Radix `Dialog`/`Slider`, and SVG `Space` shortcut guard**
- [x] **Step 2: Run `npm --prefix frontend test` and verify FAIL**
- [x] **Step 3: Implement `radix-ui`, `@dnd-kit/sortable`, `sonner`, `@tanstack/react-virtual`, `playerStore`, `jobsStore`, and `App.tsx` fixes, and clear all `eslint` findings (`0` errors)**
- [x] **Step 4: Run `npm --prefix frontend run lint`, `npm --prefix frontend run typecheck`, `npm --prefix frontend test`, and `npm --prefix frontend run build` and verify 0 errors / 0 failures**
- [x] **Step 5: Commit `refactor(wave-3c): adopt radix-ui, dnd-kit, sonner, react-virtual, fix player/SSE bugs, and pass eslint`**

---

### Task 3D: Full Documentation Sync, Playwright Browser E2E + UI Screenshots & Whole-Branch Review

**Files:**
- Modify: `AGENTS.md`
- Modify: `CODEBASE_CONTEXT.md`
- Modify: `docs/README.md`
- Modify: `docs/features/streaming-index-pipeline.md`
- Modify: `docs/features/database-and-performance.md`
- Modify: `docs/features/colab-pilot.md`
- Modify: `docs/features/dj-workflow-and-frontend.md`
- Modify: `.env.example`
- Modify: `backend/tests/presentation/test_library_pagination_races.py` (only if minor selector adjustment is needed for Radix Dialog / `FormData` upload while preserving every E2E assertion!)
- Create: `docs/superpowers/reviews/2026-12-16-post-audit-remediation-review.md`

- [x] **Step 1: Synchronize all documentation (`AGENTS.md`, `CODEBASE_CONTEXT.md`, `docs/README.md`, `docs/features/*.md`, `.env.example`) with verified shipped libraries, schemas, security rules, commands, and test counts**
- [x] **Step 2: Run the complete fresh verification gate in current turn**
  - `G:\AI\Projects\muisc-digger\backend\.venv\Scripts\python.exe -m pytest backend/tests/domain/test_domain_purity.py -q`
  - `G:\AI\Projects\muisc-digger\backend\.venv\Scripts\python.exe -m pytest -m "not browser" -q`
  - `G:\AI\Projects\muisc-digger\backend\.venv\Scripts\ruff.exe check --config backend/pyproject.toml backend/src backend/tests`
  - `npm --prefix frontend run lint`
  - `npm --prefix frontend run typecheck`
  - `npm --prefix frontend test`
  - `npm --prefix frontend run build`
  - `G:\AI\Projects\muisc-digger\backend\.venv\Scripts\python.exe -m pytest -m browser -q` + capture Playwright UI verification screenshots (`Library` track blacklist & row density, `Builder` score/bridge/DnD, `Dig` Vibe BPM, `Pipeline` danger tokens, `PlayerDock` Radix Slider) for the reviewer & walkthrough
- [ ] **Step 3: Dispatch independent whole-branch Principal Reviewer subagent and record `APPROVED` verdict in `docs/superpowers/reviews/2026-12-16-post-audit-remediation-review.md`**
- [ ] **Step 4: Commit `docs(wave-3d): sync documentation, verify Playwright E2E screenshots, and record final branch review`**
