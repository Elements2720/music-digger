# Taste Accuracy, 3-Zone Local Audio Sampling, Peak-RMS Pooling, Liked Tracks, 3-Stage Pipeline Console & Dogfood UI Fixes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Improve DigDeeper Local's taste accuracy across Pillars 1–3 (local-first `3 × 30 s` / `90 s` multi-zone sampling with `embed_source` tracking & post-download auto re-embed, Peak-RMS energy-weighted CLAP window pooling with Colab parity, seed hygiene + same-song dedup + Top-50% artist scoring + `3.0×` `liked_tracks`), deliver Pillar 4 (a calm, radical 3-Stage `/pipeline` Console redesign refined with live Dogfood QA findings), and ship Pillar 5 (verified cross-view Desktop/Mobile Dogfood QA UI fixes across `/dig`, `/library`, `/`, `/mix`, and `PlayerDock`).

**Architecture:** Pure-stdlib domain modules (`domain/audio_sampling.py`, `domain/taste_hygiene.py`), `Track.embed_source` + `LikedTrack` + `ILikedTrackRepository`, SQLite `SCHEMA_USER_VERSION = 4` (with `embed_source`, `idx_tracks_local_upgrade`, `liked_tracks` `ON DELETE CASCADE`, and `cache_revisions` triggers), unified Peak-RMS window pooling in `ClapAudioEmbedder` and Colab `WorkerClapEmbedder` (with `local_core` downgrade guard on import), `SklearnTasteEngine` exempt-cap mask, a non-blocking `LocalReindexWorker` wired into FastAPI lifespan shutdown, lock-free `PUT /api/catalog/tracks/{id}/like`, REST/CLI/OpenAPI updates, Taste UX across `TrackRow`/`TrackContextMenu`/`Settings`/`Library` (`?tab=` URL sync) + `App.tsx` funnel cache invalidation, a decomposed 3-Stage `/pipeline` Console built with `radix-ui` `Tabs` and native `<details>` disclosures, and surgical Tailwind v4 / layout fixes across views.

**Tech Stack:** Python 3.13 (stdlib domain, PyAV, librosa, scipy, scikit-learn, aiosqlite, LanceDB, FastAPI, Pydantic v2, Typer), React 19, TypeScript 5.8, Vite 6.4, Tailwind 4, Zustand 5, `@tanstack/react-query` 5, `openapi-typescript`, `radix-ui`, `zod` 4, `sonner`, Vitest 5, Playwright Chromium.

**Spec:** [2026-12-19-taste-accuracy-audio-sampling-and-liked-tracks-design.md](../specs/2026-12-19-taste-accuracy-audio-sampling-and-liked-tracks-design.md)

## Global Constraints

- Zero new third-party dependencies in `backend/pyproject.toml` or `frontend/package.json`.
- `backend/src/domain/` MUST import only the Python standard library (no `Path.is_file()` or filesystem I/O, no third-party imports); `backend/tests/domain/test_domain_purity.py` must pass unmodified.
- Keep `laion/clap-htsat-unfused` (512-dim, float16 LanceDB, `48 kHz` mono float32 PCM); existing vectors remain compatible without a forced full-catalog wipe.
- Keep `SIM118` ignored in `backend/pyproject.toml`, native `<audio>` in `playerStore.ts`, `ANALYSIS_MAX_WORKERS=6`, `CLAP_BATCH_SIZE=auto`, and `codec_context.thread_count = 1`.
- Preserve `DownloadTracks` (`backend/src/domain/use_cases/download_tracks.py`) free of LanceDB/CLAP access (`backend/scripts/bench_download_pipeline.py` stays zero-LanceDB).
- Preserve `idx_tracks_reindex_queue` and `idx_tracks_unembedded_queue` `EXPLAIN QUERY PLAN` behavior in `HybridTrackRepository._build_index_candidates_sql`.
- Cap `decode_queue` and `embed_queue` to `min(self._queue_maxsize, 16)` when `local_upgrade_only=True`.
- Never add clickable inline action buttons outside `TrackRow`'s existing controls (`↗ iTUNES`, `Builder` sequence buttons, `< lg` / focus-visible `⋯` trigger); liked state on `TrackRow` is a read-only crimson `Heart` icon.
- Never start implementation until the user explicitly approves both Spec and Plan; finish every task on an isolated worktree off `master` with Gate 4 verification + Gate 5 doc sync.

## Review Focus

1. **`local_upgrade_only=True` with missing/corrupt `local_path`:** Must fail the track (`index_failures` incremented) rather than falling back to `preview_url` (which would leave `embed_source='preview'` and loop forever); normal/targeted runs (`local_upgrade_only=False`) MUST still fall back to `preview_url` with `embed_source="preview"`. *(Pinned in Task 3)*
2. **`local_upgrade_pending_count` vs. actual upgrade queue parity:** Must use the exact predicate `local_path IS NOT NULL AND TRIM(local_path) != '' AND (is_embedded = 0 OR embed_source IS NULL OR embed_source != 'local_core') AND index_failures < 3 AND _NOT_BLACKLISTED_SQL` so the `/pipeline` banner never disagrees with `UPGRADE LOCAL AUDIO` (excluding `source='local'` rows without `local_path`, `index_failures >= 3`, and blacklisted rows). *(Pinned in Task 3)*
3. **SQLite `v3 → v4` migration backfill, `ON DELETE CASCADE`, and `EXPLAIN QUERY PLAN`:** Upgrading a `v3` DB backfills `'local_segment'` (for `source='local'`) vs `'preview'` (others), deleting a track cascades its `liked_tracks` row, `reset_embeddings()` clears `embed_source = NULL`, and `_build_index_candidates_sql` continues using `idx_tracks_reindex_queue`. *(Pinned in Task 3)*
4. **Delayed Colab import downgrade guard:** Importing a Colab results bundle containing a track upgraded locally to `embed_source='local_core'` MUST skip that track without overwriting its vector or downgrading `embed_source` back to `'preview'`. *(Pinned in Task 2)*
5. **100%-non-core liked artist fallback & `exclude_liked_artists` semantics:** An artist whose embedded tracks are all `< 90 s` / `(Mixed)` / `Intro Edit` must NOT collapse to 0 taste seeds or drop out of artist scoring; `exclude_liked_artists=True` must exclude both liked-artist tracks AND individually liked tracks in both `get_track_taste_ranking` and `find_taste_matches(approx=True)`. *(Pinned in Task 4)*
6. **Single-download `auto_reindex=True` when `catalog_write_lock` is busy & Windows shutdown:** `LocalReindexWorker` must skip cleanly without blocking/failing the HTTP download response when a job holds the lock, and `shutdown_runtime` must cancel/drain the worker within deadline. *(Pinned in Task 5)*
7. **Strict OpenAPI `TrackDTO` TypeScript fixtures:** Adding `is_liked: boolean` and `embed_source: "preview" | "local_core" | "local_segment" | null` to `TrackDTO` requires updating `ArtistPreviewModal.tsx:previewTrackToPlayable` and ALL 10 Vitest `Track` fixture files so `npm --prefix frontend run typecheck` passes cleanly. *(Pinned in Task 5)*
8. **`/pipeline` E2E, Partial-Mock Safety & Colab Recovery Compatibility:** `test_browser_pipeline_original_zip_recovery` (`backend/tests/presentation/test_library_pagination_races.py:450-458`) attaches files directly to `data-testid="pilot-import-input"` upon loading `/pipeline` without clicking Colab mode first; hidden `pilot-*` file inputs must stay mounted at top level and auto-switch Stage 3 to Colab mode on import/recovery, `pipelineView.test.tsx` must still find `Will index 18 tracks across 3 artists` immediately on initial load via Stage 3 default tab (`Local PC (GPU)`), and reads of `statsQuery.data?.seeds?.pending` / `analyticsQuery.data?.local_upgrade_pending_count` MUST use optional chaining so partial `{}` fetch stubs (`pipelineView.test.tsx:59`) never throw. *(Pinned in Task 7)*
9. **Lock-free `PUT /api/catalog/tracks/{id}/like` & Funnel Cache Invalidation:** `PUT /api/catalog/tracks/{track_id}/like` MUST stay lock-free (must NOT acquire `catalog_write_lock`) so users can ♥ Like/Unlike tracks while indexing/downloading jobs run without hitting `409 Conflict`, while validating track existence via SQLite-only `get_many([track_id])` (matching `set_heard` at `catalog.py:357-358`; `404`), catching `sqlite3.IntegrityError` (concurrent delete FK race under `PRAGMA foreign_keys=ON`) and raising `404`, and calling `container.track_repository.invalidate_all_caches()`. `App.tsx:181-208` MUST extend `CATALOG_DONE_JOB_KINDS` and `JOB_DONE_TOASTS` with `"seed-crawl"`, `"seed-llm"`, and `"seed-itunes"` and extend `CATALOG_INVALIDATION_KEYS` with `["stats"]`, `["catalog-analytics"]`, `["pilot-status"]`, `["pilot-exports"]`, `["index-queue-preview"]`, `["liked-tracks"]`, and `["seeds"]`. *(Pinned in Tasks 5–6)*
10. **Tailwind v4 Unlayered `.filter-field` Cascade & Dogfood UI Regressions:** Moving `.filter-field` into `@layer components` in `frontend/src/index.css:584-589` prevents unlayered `min-width: 0` from overriding Tailwind `min-w-[130px]` utilities on `/dig` `GENRE` inputs (`Dig.tsx:648, 1099`); E2E must verify zero bounding-box overlap between `GENRE` and `MIN YEAR` on `1440×900` desktop and `390×844` mobile. *(Pinned in Task 8)*

---

### Task 1: Pure-Domain Audio Sampling, Taste Hygiene & Entities

**Files:**
- Create: `backend/src/domain/audio_sampling.py`
- Create: `backend/src/domain/taste_hygiene.py`
- Modify: `backend/src/domain/entities/track.py:18-135, 317-334`
- Modify: `backend/src/domain/entities/analytics.py:238-281`
- Modify: `backend/src/domain/interfaces/repositories.py` (`ITrackReadStore.resolve_index_candidate_ids`, `ITrackAnalyticsStore` taste methods, `ILikedTrackRepository`)
- Test: `backend/tests/domain/test_audio_sampling.py` (create)
- Test: `backend/tests/domain/test_taste_hygiene.py` (create)
- Test: `backend/tests/domain/test_track_entities.py` (modify)
- Verify: `backend/tests/domain/test_domain_purity.py`

**Interfaces:**
- Produces:
  - `domain.audio_sampling`: `EmbedSource`, `VALID_EMBED_SOURCES`, `LOCAL_CORE_ZONE_SECONDS = 30.0`, `LOCAL_CORE_TOTAL_SECONDS = 90.0`, `LOCAL_CORE_CENTERS = (0.25, 0.50, 0.72)`, `LOCAL_SAMPLE_RATE = 48_000`, `compute_local_core_zones(duration_seconds: float | None, *, zone_seconds: float = 30.0) -> tuple[TimeRange, ...]`, `compute_buffer_rms(buffer: AudioBuffer) -> float`, `async decode_local_core_audio(audio_decoder: IAudioDecoder, path: Path, duration_seconds: float | None, *, sample_rate: int = 48_000, channels: int = 1) -> tuple[AudioBuffer, AudioBuffer]`
  - `domain.taste_hygiene`: `MIN_CORE_TASTE_DURATION_SECONDS = 90.0`, `is_non_core_taste_variant(title: str, duration_seconds: float | None = None) -> bool`, `canonical_base_song_key(artist: str, title: str) -> str`, `compute_representative_artist_score(track_scores: Sequence[float]) -> float`, `build_hygienic_artist_seed_weights(rows: Sequence[tuple[str, str, str, float | None]], *, base_weight: float) -> dict[str, float]`
  - `domain.entities.track`: `Track.embed_source: EmbedSource | None = None`, `Track.with_embedding(embedding: EmbeddingVector, *, embed_source: EmbedSource | None = None) -> Track`, frozen `LikedTrack(track_id: str, created_at: str | None = None)`
  - `domain.entities.analytics`: `CatalogAnalytics.local_upgrade_pending_count: int = 0`, `CatalogAnalytics.liked_tracks_count: int = 0`
  - `domain.interfaces.repositories`: `ILikedTrackRepository` (`like`, `unlike`, `is_liked`, `get_liked_ids`, `list_all`, `count`), optional `local_upgrade_only: bool = False` on `resolve_index_candidate_ids` & `preview_index_queue`, optional `liked_track_ids: frozenset[str] = frozenset()` and `liked_track_weight: float = 3.0` on `ITrackAnalyticsStore` taste methods (`get_track_taste_ranking`, `find_taste_matches`, `get_artist_taste_scores`, `get_artist_taste_scores_with_counts`, `get_artist_taste_scores_for_artists`, `list_artists_summary`).

- [ ] **Step 1: Write failing unit tests for `audio_sampling.py`, `taste_hygiene.py`, `Track.embed_source`, `LikedTrack`, and `CatalogAnalytics`**
  - In `test_audio_sampling.py`: assert `compute_local_core_zones(None)` returns `(TimeRange(0.0, 90.0),)`; `<= 90.0` returns single clamped range; `360.0` returns 3 non-overlapping `30.0 s` zones centered near `90/180/259.2`; `95.0` clamps non-overlapping inside `[0, 95]`; invalid `<= 0`/non-finite raises `ValueError`; `compute_buffer_rms` handles `NaN`/`±Inf`/empty tail bytes; `decode_local_core_audio` selects highest-RMS zone as `feature_buffer`, concatenates all decoded zones as `embed_buffer`, skips EOF-failing tail zone when >=1 succeeds, and re-raises first exception when 0 succeed.
  - In `test_taste_hygiene.py`: assert `< 90 s`, `(Intro Edit)`, `(Outro)`, `Interlude`, `Skit`, `(Acoustic)`, `Orchestral`, `Acapella`, `(Live)`, `[Mixed]`, `Live at ...`, `Continuous Mix`, `Ambient Mix` return `True`; assert `(Radio Edit)`, `(Original Mix)`, `(Extended Mix)`, `"Alive"`, `"Deliverance"`, `"Introvert"`, `"Unspoken"` return `False`; assert `canonical_base_song_key` maps `"In and out of Love (feat. Sharon den Adel) [Ben Hemsley Extended Mix]"` and `"... [Tai Woffinden Remix]"` to the same key; assert `compute_representative_artist_score` uses mean for `N <= 2` and top `max(2, ceil(N * 0.5))` for `N >= 3`; assert `build_hygienic_artist_seed_weights` divides base weight across same-song variants and falls back to all rows if 100% are non-core.
  - In `test_track_entities.py`: assert `Track.embed_source` accepts `None | "preview" | "local_core" | "local_segment"`, rejects invalid strings with `ValueError`, `with_embedding(vec, embed_source="local_core")` sets both fields and omitting `embed_source` preserves existing value, `LikedTrack` validates non-empty `track_id`, `CatalogAnalytics` validates non-negative `local_upgrade_pending_count` and `liked_tracks_count`.

- [ ] **Step 2: Run tests to verify RED**
  - Run: `uv run --directory backend pytest tests/domain/test_audio_sampling.py tests/domain/test_taste_hygiene.py tests/domain/test_track_entities.py -q`
  - Expected: FAIL (`ModuleNotFoundError` / missing fields).

- [ ] **Step 3: Implement pure-stdlib modules, entity fields, and repository ABCs**
  - Create `audio_sampling.py` and `taste_hygiene.py` using stdlib only and relative imports (zero `Path.is_file()` or third-party imports).
  - Add `embed_source`, `LikedTrack`, `CatalogAnalytics` counts, `ILikedTrackRepository`, and optional taste/upgrade parameters on repository ABCs.

- [ ] **Step 4: Run domain tests + AST purity check to verify GREEN**
  - Run: `uv run --directory backend pytest tests/domain/ -q`
  - Expected: PASS (including all `test_domain_purity.py` AST checks).

- [ ] **Step 5: Commit**
  - `git add backend/src/domain backend/tests/domain`
  - `git commit -m "feat(domain): add local core sampling, taste hygiene, embed_source, and LikedTrack contracts"`

---

### Task 2: Peak-RMS Energy-Weighted CLAP Window Pooling & Colab Parity

**Files:**
- Modify: `backend/src/data/ml/clap_embedder.py:39-42, 294-356`
- Modify: `backend/src/data/colab_pilot/worker.py:977-1001`
- Modify: `backend/src/data/colab_pilot/importer.py:122-167, 257-264`
- Test: `backend/tests/data/test_clap_embedder.py:842-900` (update + add flat-groove/near-silence cases)
- Test: `backend/tests/data/test_colab_pilot.py` (add DSP weight parity + `local_core` downgrade guard tests)

**Interfaces:**
- Consumes: `Track.embed_source`, `Track.with_embedding(vec, embed_source=...)` from Task 1.
- Produces: Identical Peak-RMS window weighting in `ClapAudioEmbedder._split_into_windows` and `WorkerClapEmbedder._split_into_windows`; `colab_pilot/importer.py` sets `embed_source="preview"` and skips any row with `embed_source == "local_core"`.

- [ ] **Step 1: Update & write failing tests for Peak-RMS pooling, parity, and `local_core` guard**
  - Update `test_full_tracks_over_45s_downweight_sparse_intro_outro_while_30s_previews_stay_untouched` in `test_clap_embedder.py`: rename/update to assert `30 s` preview (`[-0.05, +0.50, +0.50]`) applies Peak-RMS gate (`vec[0]/vec[1] > 15.0`), flat energetic preview (`[+0.40, +0.48, +0.50]`, `min/max >= 0.75`) stays duration-weighted (`ratio ~= 1.0`), and near-silence (`max_rms <= 1e-6`) stays duration-weighted without `NaN`.
  - Add in `test_colab_pilot.py`: (a) assert `ClapAudioEmbedder._split_into_windows` and `WorkerClapEmbedder._split_into_windows` return identical weights (`pytest.approx(..., rel=1e-6)`) on 30 s breakdown+drop, flat club groove, 90 s multi-zone, and silent waveforms; (b) assert `import_results_to_catalog` skips a track already at `embed_source == "local_core"` (incrementing `already_embedded` and preserving its vector + `embed_source="local_core"`), and sets `embed_source="preview"` on newly imported tracks.

- [ ] **Step 2: Run tests to verify RED**
  - Run: `uv run --directory backend pytest tests/data/test_clap_embedder.py tests/data/test_colab_pilot.py -q`
  - Expected: FAIL on new 30 s Peak-RMS, parity, and `local_core` guard assertions.

- [ ] **Step 3: Implement Peak-RMS pooling in `clap_embedder.py` + `worker.py` and downgrade guard in `importer.py`**
  - Both `_split_into_windows` methods: for any `len(slices) >= 2`, compute per-slice finite RMS (`nan_to_num`), bypass to duration weights when `not math.isfinite(max_rms) or max_rms <= 1e-6 or (min_rms / max_rms) >= 0.75`, else `ratio = rms / max_rms`, `gate = 0.10 if ratio < 0.35 else ratio ** 2`, `weight = float(max(1, len(s))) * gate`.
  - In `importer.py`: `_load_and_prepare` skips `outcome` when `outcome.track_id in already_embedded_ids or by_id[outcome.track_id].embed_source == "local_core"` (incrementing `already_embedded_count`); `_hydrate_track` passes `embed_source="preview"`. Also check `required_cols` in `importer.py:100-103` stays compatible with older v3 DBs (do not fail dry-run if `embed_source` is absent — `row_to_track` uses `_row_field`).

- [ ] **Step 4: Run tests to verify GREEN**
  - Run: `uv run --directory backend pytest tests/data/test_clap_embedder.py tests/data/test_colab_pilot.py -q`
  - Expected: PASS.

- [ ] **Step 5: Commit**
  - `git add backend/src/data/ml/clap_embedder.py backend/src/data/colab_pilot backend/tests/data/test_clap_embedder.py backend/tests/data/test_colab_pilot.py`
  - `git commit -m "feat(ml,colab): apply Peak-RMS window pooling parity and guard local_core imports"`

---

### Task 3: SQLite v4 Migration, `SQLiteLikedTrackRepository`, Multi-Zone `ImportLocalLibrary` & Local-First `IndexCatalog`

**Files:**
- Modify: `backend/src/data/datasources/local/sqlite_client.py:23, 60-118, 323-395, 738-766`
- Create: `backend/src/data/repositories/liked_track_repository.py`
- Modify: `backend/src/data/mappers/track_mapper.py:13-78`
- Modify: `backend/src/data/repositories/track_repository.py:78-127, 351-370, 432-483, 531-536, 705-854, 1433-1448, 2412-2433`
- Modify: `backend/src/data/repositories/track_analytics_queries.py:227-260, 1007-1117`
- Modify: `backend/src/domain/use_cases/import_local_library.py:184-218, 353-378`
- Modify: `backend/src/domain/use_cases/index_catalog.py:104-289, 353-440, 540-585, 600-665, 730-772`
- Test: `backend/tests/data/test_sqlite_client.py`
- Test: `backend/tests/data/test_liked_track_repository.py` (create)
- Test: `backend/tests/data/test_track_repository.py`
- Test: `backend/tests/domain/test_import_local_library.py` (or existing matching test file)
- Test: `backend/tests/domain/test_index_catalog.py` (or existing matching test file)

**Interfaces:**
- Consumes: `decode_local_core_audio`, `EmbedSource`, `Track.embed_source`, `LikedTrack`, `ILikedTrackRepository`, `CatalogAnalytics` from Task 1.
- Produces:
  - SQLite `SCHEMA_USER_VERSION = 4` with `tracks.embed_source`, `idx_tracks_local_upgrade`, `liked_tracks` (`ON DELETE CASCADE`), `idx_liked_tracks_created`, `trg_liked_tracks_rev_{ins,upd,del}`
  - `SQLiteLikedTrackRepository(sqlite)` implementing `ILikedTrackRepository`
  - `HybridTrackRepository`: persists/preserves `embed_source` (`COALESCE`), stages/preserves `embed_source` before LanceDB upsert (clearing on fresh failed writes), updates `_upsert_parameters` (20 positional params) and `_commit_vectors_atomically` (`embed_source = COALESCE(?, embed_source)`), clears `embed_source = NULL` in `reset_embeddings()` (`track_repository.py:1438-1445` with `WHERE is_embedded = 1 OR embed_source IS NOT NULL`), supports `local_upgrade_only: bool = False` in `_query_scoped_index_candidates` / `resolve_index_candidate_ids` / `preview_index_queue`, includes `local_path` when `reindex=True` in `_query_scoped_index_candidates`, populates exact `CatalogAnalytics.local_upgrade_pending_count` and `liked_tracks_count`
  - `ImportLocalLibrary`: decodes 3-zone core audio (`feature_buffer` → CPU, `embed_buffer` → CLAP) and sets `embed_source="local_core"`
  - `IndexCatalog.execute(..., local_upgrade_only: bool = False)`: extends the candidate-resolution condition at `index_catalog.py:392-394` with `or local_upgrade_only` (passing `local_upgrade_only=local_upgrade_only` at `line 405`), threads `local_upgrade_only` into `_CandidateSource` (bypassing `if not self._reindex:` skip at line `157` when `self._local_upgrade_only` is `True`), uses local-first `_decode_track_audio(..., allow_preview_fallback=not local_upgrade_only)`, caps `effective_track_batch_size`, `decode_queue`, and `embed_queue` to `queue_cap = min(self._queue_maxsize, 16)` when `local_upgrade_only=True`, and carries `embed_source` from decode through `cpu_worker` to `embed_worker` (`line 767`).

- [ ] **Step 1: Write failing tests covering migration, cascade, queue parity, EXPLAIN plan, multi-zone import, and local-first/no-fallback indexing**
  - `test_sqlite_client.py`: seed a `user_version = 3` DB containing embedded `source='local'` and `source='itunes'` rows; migrate to `v4`; assert `embed_source` backfilled to `'local_segment'` and `'preview'`, `idx_tracks_local_upgrade` exists, deleting a track cascades its `liked_tracks` row, and `cache_revisions('liked_tracks')` increments on insert/delete.
  - `test_liked_track_repository.py`: test `like` (idempotent), `unlike`, `is_liked`, `get_liked_ids` cache invalidation across DB revision bump, `list_all` pagination (newest first), and `count`.
  - `test_track_repository.py`: test `upsert_many` preserves `embed_source` on metadata-only upsert; LanceDB failure rollback on a fresh track leaves `is_embedded = 0` and `embed_source IS NULL`; `reset_embeddings()` sets `embed_source = NULL`; `resolve_index_candidate_ids(local_upgrade_only=True)` returns local/downloaded non-`local_core` tracks with `index_failures < 3` and excludes blank `local_path`, `local_core`, `index_failures >= 3`, and blacklisted rows; `get_catalog_analytics().local_upgrade_pending_count` equals that exact count and `liked_tracks_count` matches `liked_tracks`; `resolve_index_candidate_ids(reindex=True)` includes local-only tracks (`preview_url=None`); existing `explain_index_candidates_query` test still uses `idx_tracks_reindex_queue`.
  - `ImportLocalLibrary` test: assert `decode_segment` is called 3 times for a `360 s` track, highest-RMS zone goes to `feature_extractor.extract`, concatenated `90 s` buffer goes to `embed_batch`, and persisted track has `embed_source == "local_core"`.
  - `IndexCatalog` tests: (a) track with BOTH `local_path` and `preview_url` decodes `local_path` first (`embed_source="local_core"`); (b) when `local_upgrade_only=False` and `decode_segment` raises `OSError`/`AudioDecodeError`, falls back to `decode_url` (`embed_source="preview"`); (c) when `local_upgrade_only=True` and `decode_segment` raises `OSError`/`AudioDecodeError`, calls `mark_index_failed` and does NOT call `decode_url`; (d) already-embedded track with `embed_source="preview"` and non-null `local_path` IS emitted and upgraded by `_CandidateSource.feed()` when `local_upgrade_only=True, reindex=False`.

- [ ] **Step 2: Run tests to verify RED**
  - Run: `uv run --directory backend pytest tests/data/test_sqlite_client.py tests/data/test_liked_track_repository.py tests/data/test_track_repository.py -k "v4 or embed_source or liked_track or local_upgrade or explain_index" -q`
  - Expected: FAIL.

- [ ] **Step 3: Implement SQLite v4, `SQLiteLikedTrackRepository`, mappers/repo queries, `ImportLocalLibrary`, and `IndexCatalog`**
  - Keep `_build_index_candidates_sql` untouched so `idx_tracks_reindex_queue` / `idx_tracks_unembedded_queue` stay optimal.
  - Run `PRAGMA table_info(tracks)` guard + `ALTER TABLE tracks ADD COLUMN embed_source TEXT` **at the very top of `_migrate()`, before `if user_version < 1:`** (safe no-op on fresh DBs where `tracks` does not exist yet so fresh DBs keep the `CHECK` constraint from `CREATE TABLE`, while legacy `user_version = 0` DBs with `tracks` also get `embed_source`), and gate `INSERT INTO tracks_fts(tracks_fts) VALUES('rebuild')` at line `759` to `if user_version < 3:` (setting `PRAGMA user_version = 3` and `user_version = 3`) before `if user_version < 4:` backfills `embed_source` and sets `PRAGMA user_version = 4`.
  - In `track_repository.py`: update `_UPSERT_SQL`, `_LOCAL_UPSERT_SQL`, `_upsert_parameters` (`2412-2433`), staging (`432-483, 531-536` — include `"embed_source"` in `prior_meta` and stage `embed_source` to existing value if `was_embedded` else `None`, incl. inside `if canon_id in pending_vectors:`), and `_commit_vectors_atomically` (`351-370` — write `embed_source = COALESCE(?, embed_source)`).
  - In `index_catalog.py`: thread `local_upgrade_only` into `_CandidateSource`, change line `157` to `if not self._reindex and not self._local_upgrade_only:`, skip rows lacking `local_path` or already `embed_source == "local_core"` (when `not self._reindex`) inside the loop at `162-167`.
  - Discard `feat_buf` immediately after CPU extraction when `feat_buf is not embed_buf`.

- [ ] **Step 4: Run affected domain + data tests to verify GREEN**
  - Run: `uv run --directory backend pytest tests/domain/ tests/data/test_sqlite_client.py tests/data/test_liked_track_repository.py tests/data/test_track_repository.py tests/data/test_local_library_scanner.py -q`
  - Expected: PASS.

- [ ] **Step 5: Commit**
  - `git add backend/src/data/datasources/local/sqlite_client.py backend/src/data/mappers/track_mapper.py backend/src/data/repositories/liked_track_repository.py backend/src/data/repositories/track_repository.py backend/src/data/repositories/track_analytics_queries.py backend/src/domain/use_cases/import_local_library.py backend/src/domain/use_cases/index_catalog.py backend/tests`
  - `git commit -m "feat(storage,index): add SQLite v4 embed_source/liked_tracks, 3-zone import, and local-first upgrade queue"`

---

### Task 4: Taste Engine Hygiene, Version Dedup, Top-50% Artist Score, `liked_tracks` Weighting & `ManageCatalog` Integration

**Files:**
- Modify: `backend/src/data/ml/taste_engine.py:72-135`
- Modify: `backend/src/data/repositories/track_repository.py:144-189, 1792-2340`
- Modify: `backend/src/data/repositories/track_analytics_queries.py:154-226, 304-447, 646-725`
- Modify: `backend/src/domain/use_cases/manage_catalog.py:352-415, 605-700, 959-1131`
- Modify: `backend/src/container.py:372-412, 494, 541, 607-615`
- Test: `backend/tests/data/test_ml_algorithms.py`
- Test: `backend/tests/data/test_track_repository.py`
- Test: `backend/tests/domain/test_manage_catalog.py` (or existing matching test file)

**Interfaces:**
- Consumes: `build_hygienic_artist_seed_weights`, `is_non_core_taste_variant`, `compute_representative_artist_score`, `ILikedTrackRepository` from Tasks 1 & 3.
- Produces:
  - `SklearnTasteEngine.fit_profile(..., exempt_artist_cap_mask: Sequence[bool] | None = None)`
  - `HybridTrackRepository`: `_select_taste_seeds` returns 4-tuple `(s_ids, s_weights, s_artists, s_exempt_mask)` with hygiene/dedup applied via `build_hygienic_artist_seed_weights` to both bulk `liked_artists` and single `seed_artist`; `liked_track_ids` (`3.0×`, exempt from hygiene/dedup/artist cap) summed additively in `mode in ("liked", "both")`; `_sync_catalog_revision()` tracks both `scope='catalog'` and `scope='liked_tracks'` revisions (both reset to `-1` in `invalidate_all_caches()`, refreshing LanceDB via `self._vectors.refresh()` **only** when `scope='catalog'` changes); update all 3 `TTLCache[...]` key-type annotations (`track_repository.py:144-152`) and ALL taste cache keys (`_taste_profile_cache`, `_taste_scores_cache`, `_taste_scores_with_counts_cache`, `get_artist_taste_scores_for_artists` at `track_analytics_queries.py:168`, `_get_warm_artist_taste_scores` at `:646-656`) to include `liked_track_ids` & `float(liked_track_weight)`; `exclude_liked_artists=True` excludes both liked-artist tracks AND `liked_track_ids` in both `get_track_taste_ranking` (not gated behind `need_artist`) and `find_taste_matches` (with `or bool(exclude_liked_artists and liked_track_ids)` in `needs_post_filter` at `track_repository.py:2169-2179`); Top-50% representative scoring across `get_artist_taste_scores_with_counts`, `get_artist_taste_scores_for_artists`, and `find_similar_artists_by_seed_keys` (plus hygienic seeds in `find_similar_artists_by_seed_keys`).
  - `ManageCatalog(..., liked_track_repository: ILikedTrackRepository | None = None)`: bulk cleanup protects artists owning liked tracks when `protect_liked=True` and passes `liked_track_ids` to `get_artist_taste_scores_with_counts`; `discover_related_from_taste` maps `get_many` results by ID and iterates in `list_all()` order to preserve track-like recency when appending liked-track artists as roots (`source_mode in ("liked", "both")`).
  - `Container.liked_track_repository` wired into `ManageCatalog`.

- [ ] **Step 1: Write failing tests for exempt cap mask, seed hygiene/dedup, liked-track weighting, `exclude_liked_artists`, Top-50% scoring, cleanup protection, and snowball roots**
  - `test_ml_algorithms.py`: assert `fit_profile(..., exempt_artist_cap_mask=...)` counts diminishing-returns `counts[a]` over non-exempt seeds only so an exempt liked track retains full `3.0` weight while prolific artist tracks get `w / sqrt(n)`.
  - `test_track_repository.py`: assert `_select_taste_seeds` filters `< 90 s`/`Intro Edit`/`(Mixed)` on liked artist (with 100%-non-core fallback!), splits `liked_weight` evenly across 6 remixes of the same base song, adds `liked_track_weight=3.0` exempt from filtering/dedup/cap, sums weights in `mode="both"`, skips `liked_track_ids` in `mode="local"`, invalidates cache when `liked_track_ids` changes, excludes both liked-artist tracks AND `liked_track_ids` when `exclude_liked_artists=True` (for both `approx=False` and `approx=True`), and scores artists via Top-50% representative score after non-core filtering. Also update any existing tests calling `_select_taste_seeds` directly for the 4-tuple return.
  - `ManageCatalog` tests: assert bulk cleanup with `protect_liked=True` skips an artist who owns an individually liked track (even if artist is unliked), passes `liked_track_ids` into taste-cutoff scoring, and `discover_related_from_taste(source_mode="liked")` includes artists from `liked_tracks` as roots.

- [ ] **Step 2: Run tests to verify RED**
  - Run: `uv run --directory backend pytest tests/data/test_ml_algorithms.py tests/data/test_track_repository.py -k "taste or seed or exempt" -q`
  - Expected: FAIL.

- [ ] **Step 3: Implement Taste Engine, repository queries, `ManageCatalog`, and `Container` wiring**
  - Keep `build_hygienic_artist_seed_weights` shared across all 3 artist-expansion sites (`_select_taste_seeds` bulk, `_select_taste_seeds` single `seed_artist`, `find_similar_artists_by_seed_keys`).
  - Pass `liked_track_ids` and `liked_track_weight` consistently through `list_artists_summary` and `get_artist_taste_scores*`.

- [ ] **Step 4: Run tests to verify GREEN**
  - Run: `uv run --directory backend pytest tests/domain/ tests/data/test_ml_algorithms.py tests/data/test_track_repository.py -q`
  - Expected: PASS.

- [ ] **Step 5: Commit**
  - `git add backend/src/data/ml/taste_engine.py backend/src/data/repositories/track_repository.py backend/src/data/repositories/track_analytics_queries.py backend/src/domain/use_cases/manage_catalog.py backend/src/container.py backend/tests`
  - `git commit -m "feat(taste): add seed hygiene, version dedup, top-50% scoring, and liked_tracks weighting"`

---

### Task 5: API Routes, `LocalReindexWorker`, CLI Commands, OpenAPI Export & Frontend Type Fixtures

**Files:**
- Create: `backend/src/presentation/api/local_reindex.py`
- Modify: `backend/src/presentation/api/app.py:98-129, 163-216`
- Modify: `backend/src/presentation/api/job_schemas.py:211-235, 525-549`
- Modify: `backend/src/presentation/api/job_manager.py:397-466, 569-588, 922-1025`
- Modify: `backend/src/presentation/api/schemas.py:217-285, 323-350, 951-1025, 1207-1240, 1292-1328` (+ `LikeTrackRequest`, `LikeTrackResponse`, `LikedTracksResponse`, `CatalogAnalyticsDTO`)
- Modify: `backend/src/presentation/api/routes/catalog.py` (add `import sqlite3`; `PUT /catalog/tracks/{track_id}/like`, `GET /catalog/liked-tracks`, `?auto_reindex=` on dual route `/catalog/tracks/{track_id}/download` & `/tracks/{track_id}/download` at `434-435`, `liked_track_weight`, `local_upgrade_only`, `liked` hydration helper on all `track_payload` calls incl. `list_staged_review_tracks` at line `1061`, `match_payload` / `passage_payload`)
- Modify: `backend/src/presentation/api/routes/sets.py` & `set_helper.py` (hydrate `liked=` via `match_payload`, `passage_payload`, `next_track_suggestion_payload`, `bridge_suggestion_payload`, `planned_set_payload` in `schemas.py:981-1025, 1292-1328`)
- Modify: `backend/src/presentation/cli/pipeline_commands.py:30, 162-178` (`dig index --upgrade-local` + `or upgrade_local` in `preview_index_queue` estimate)
- Modify: `backend/src/presentation/cli/curation_commands.py:630-685` (`dig like-track`, `dig unlike-track`, `dig liked-tracks`)
- Modify: `backend/tests/presentation/api_fakes.py:778` (add `local_upgrade_only: bool = False` to `FakeTrackRepository.preview_index_queue`)
- Regenerate: `frontend/src/api/schema.d.ts` via `uv run --directory backend python scripts/export_openapi.py -o ../openapi.json` followed by `npm --prefix frontend run generate:api`
- Modify: `frontend/src/components/ArtistPreviewModal.tsx:40`
- Modify (fixtures for required `is_liked` & `embed_source`): `frontend/tests/{clipboardAndSettings.test.ts,downloadResultState.test.ts,builderView.test.tsx,dialogsDndAndShortcuts.test.tsx,digView.test.tsx,libraryView.test.tsx,mobileUx.test.tsx,playerStoreAndDock.test.tsx,querySync.test.tsx,trackContextMenuAndSelection.test.tsx}`
- Test: `backend/tests/presentation/test_api_taste_and_likes.py` (create)
- Test: `backend/tests/presentation/test_local_reindex.py` (create)
- Test: `backend/tests/presentation/test_job_manager.py` (batch `auto_reindex` test)

**Interfaces:**
- Consumes: `IndexCatalog(..., local_upgrade_only=...)`, `Container.liked_track_repository`, `HybridTrackRepository` taste & analytics APIs from Tasks 3–4.
- Produces:
  - `LocalReindexWorker(get_container)`: `enqueue(track_id: str) -> bool`, `pending_count`, `async shutdown(timeout: float = 2.0) -> None`; skips cleanly on `CatalogWriteBusyError` (`wait_seconds=0.0`).
  - `PUT /api/catalog/tracks/{track_id}/like` (`{ liked: bool }` → `{ track_id, is_liked }`, **lock-free SQLite WAL write** — validates existence via SQLite-only `get_many([track_id])`, catches `sqlite3.IntegrityError` FK race as HTTP `404`, skips `catalog_write_lock` so likes work during active jobs, calls `container.track_repository.invalidate_all_caches()`), `GET /api/catalog/liked-tracks?limit=100&offset=0` (`{ tracks: TrackDTO[], total: int }`), `TrackDTO.{is_liked, embed_source}`, `CatalogAnalyticsDTO.{liked_tracks_count, local_upgrade_pending_count}`, `GET /api/catalog/taste-ranking?liked_track_weight=3.0`, `POST /api/catalog/tracks/{id}/download?auto_reindex=false`, `IndexJobParams.local_upgrade_only`, `DownloadTracksJobParams.auto_reindex = True`.
  - Updated `frontend/src/api/schema.d.ts` matching live OpenAPI spec and green `tsc --noEmit`.

- [ ] **Step 1: Write failing backend API/worker/job tests**
  - `test_api_taste_and_likes.py`: assert `PUT /api/catalog/tracks/{id}/like` (404 missing, 404 when `liked_track_repository.like` raises `sqlite3.IntegrityError` simulating concurrent delete FK race, 200 toggle on/off, AND succeeds with 200 even when `catalog_write_lock` is actively held by another operation!), `GET /api/catalog/liked-tracks` pagination & `is_liked=True`, `TrackDTO` includes `is_liked` and `embed_source` across catalog/dig/taste/sets/set_helper, `GET /api/catalog/taste-ranking` passes `liked_track_ids` & `liked_track_weight` on both `approx=false` and `approx=true`, `POST /api/catalog/index-preview` passes `local_upgrade_only`, and `POST /api/catalog/tracks/{id}/download?auto_reindex=true` enqueues onto `local_reindex_worker` while default `false` does not.
  - `test_local_reindex.py`: assert coalescing batching, clean skip without raising when `catalog_write_lock` returns `CatalogWriteBusyError`, and clean `shutdown()` draining without hanging.
  - `test_job_manager.py`: assert `_run_index` estimates via `preview_index_queue(..., local_upgrade_only=True)` and passes `exec_kwargs["local_upgrade_only"] = True` into `index_catalog.execute(...)`; assert `download-tracks` job with `auto_reindex=True` captures `track_ids[p.processed - 1]` (guarding `1 <= p.processed <= len(track_ids)`) when `phase == "completed"` and `p.downloaded > prev_downloaded`, runs `index_catalog.execute(track_ids=newly_downloaded_ids, reindex=True, ...)` under the existing lock and records `"reindexed"` in `job.result`, does NOT fail the job when re-index raises a non-cancellation exception, and skips re-index when `auto_reindex=False`.

- [ ] **Step 2: Run tests to verify RED**
  - Run: `uv run --directory backend pytest tests/presentation/test_api_taste_and_likes.py tests/presentation/test_local_reindex.py -q`
  - Expected: FAIL.

- [ ] **Step 3: Implement `LocalReindexWorker`, dual shutdown drain, `_run_index` forwarding, API routes/schemas, CLI, regenerate OpenAPI & `schema.d.ts`, and update frontend `Track` fixtures**
  - Drain `app.state.local_reindex_worker.shutdown(...)` in **both** `shutdown_runtime()` (`app.py:98-129`, called by `server.py:40`) **and** `lifespan`'s `finally:` block (`app.py:163-191`) before `container.close()`.
  - In `job_manager.py:_run_index`: read `local_upgrade_only = bool(config.get("local_upgrade_only", False))`, include it in the `elif` branch at line `411`, pass it to `preview_index_queue` / `resolve_index_candidate_ids`, and set `exec_kwargs["local_upgrade_only"] = True` at lines `580-587`.
  - Regenerate schema: `uv run --directory backend python scripts/export_openapi.py -o ../openapi.json` followed by `npm --prefix frontend run generate:api` (`frontend/package.json:13`).
  - Update `ArtistPreviewModal.tsx:40` and all 10 Vitest test files containing `is_embedded:` so every `Track` fixture includes `is_liked: false, embed_source: ...`.

- [ ] **Step 4: Run presentation tests + Ruff + frontend typecheck to verify GREEN**
  - Run: `uv run --directory backend pytest tests/presentation/ -m "not browser" -q`
  - Run: `uv run --directory backend ruff check src tests scripts`
  - Run: `npm --prefix frontend run typecheck`
  - Expected: PASS with `0` errors.

- [ ] **Step 5: Commit**
  - `git add backend/src/presentation backend/tests/presentation frontend/src/api/schema.d.ts frontend/src/components/ArtistPreviewModal.tsx frontend/tests`
  - `git commit -m "feat(api,cli): expose liked tracks, local_upgrade_only, LocalReindexWorker, and regenerate OpenAPI types"`

---

### Task 6: Frontend Taste UX (`useLikesStore`, `TrackContextMenu`, `LOCAL HD`, `Settings`, `Builder`, `Library`, `App.tsx`)

**Files:**
- Modify: `frontend/src/types/apiTypes.ts` (`export type StatsResponse = Schemas["StatsResponse"]`)
- Modify: `frontend/src/api/client.ts:267` (`stats`, `setTrackLiked`, `likedTracks`, change `downloadTrack(trackId: string, opts?: { force?: boolean; autoReindex?: boolean }): Promise<DownloadTrackResponse>`)
- Modify: `frontend/src/stores/settingsHelpers.ts` & `settingsStore.ts` (`autoReindexOnDownload: boolean`, default `true`)
- Modify: `frontend/src/stores/downloadActivityStore.ts:42` (pass `{ autoReindex: useSettingsStore.getState().autoReindexOnDownload }`)
- Modify: `frontend/src/views/Builder.tsx:663-675` (pass `auto_reindex: useSettingsStore.getState().autoReindexOnDownload` to `startJob("download-tracks", ...)`)
- Modify: `frontend/src/stores/likesStore.ts` (`likedOverrides`, `likedPendingIds`, `toggleLiked`, `bulkLiked`, `isTrackLiked`, `useIsTrackLiked`)
- Modify: `frontend/src/components/ui.tsx:542-544, 554` (`TrackRow` read-only crimson `Heart` badge; `LocalBadge` `LOCAL HD` when `embed_source === "local_core"` + sampling tooltip; mirror `LOCAL HD` / `LOCAL` in `< md` inline badge at `ui.tsx:542-544`)
- Modify: `frontend/src/components/TrackContextMenu.tsx` (`Like track`/`Unlike track` single & batch menu item + `TrackSelectionBar` button)
- Modify: `frontend/src/views/Settings.tsx` (`autoReindexOnDownload` toggle in `06 / EXPORT` / `06 / DOWNLOADS`)
- Modify: `frontend/src/views/Library.tsx:2124` (import `useSearchParams` from `react-router-dom`; `LIKED TRACKS` tab + URL-derived `?tab=` via `useSearchParams()` / `setSearchParams` for deep-linking `/library?tab=seeds` and Back/Forward sync)
- Modify: `frontend/src/App.tsx:181-208` (extend `CATALOG_DONE_JOB_KINDS` and `JOB_DONE_TOASTS` with `"seed-crawl"`, `"seed-llm"`, and `"seed-itunes"`, and extend `CATALOG_INVALIDATION_KEYS` with `["stats"]`, `["catalog-analytics"]`, `["pilot-status"]`, `["pilot-exports"]`, `["index-queue-preview"]`, `["liked-tracks"]`, `["seeds"]`)
- Test: `frontend/tests/likesStore.test.ts`, `frontend/tests/trackContextMenuAndSelection.test.tsx`, `frontend/tests/libraryView.test.tsx`, `frontend/tests/settingsStore.test.ts`, `frontend/tests/querySync.test.tsx`

**Interfaces:**
- Consumes: Task 5 OpenAPI schema & `api/client.ts` methods.
- Produces: `StatsResponse` + `api.stats()` client helper, complete Taste UX for track-level likes, `LOCAL HD` vs `LOCAL` quality indicator, `autoReindexOnDownload` toggle (single + batch `Builder` downloads), `LIKED TRACKS` tab + URL-derived `?tab=` sync in `/library`, and complete terminal-job cache invalidation (incl. Stage 1 seed jobs) in `App.tsx`.

- [ ] **Step 1: Write failing Vitest tests for track likes, `LOCAL HD` badge, `autoReindexOnDownload`, `Library` `LIKED TRACKS` + `?tab=seeds`, and `App.tsx` invalidation**
  - `likesStore.test.ts`: optimistic `toggleLiked`, rollback on failure, `bulkLiked`, `isTrackLiked` layering over `track.is_liked`.
  - `trackContextMenuAndSelection.test.tsx`: right-click menu shows `Like track` / `Unlike track` (and batch variant), read-only `Heart` badge renders on liked `TrackRow` without adding an exterior button, `LocalBadge` renders `LOCAL HD` for `embed_source="local_core"` and `LOCAL` for `"preview"`/`"local_segment"`.
  - `libraryView.test.tsx`: `LIKED TRACKS` tab loads `api.likedTracks()` and displays empty state when empty; rendering `<LibraryView />` at `/library?tab=seeds` opens `SEEDS & BLACKLIST` directly, and updating `?tab=` / navigating updates the active tab from the URL.
  - `settingsStore.test.ts`: `autoReindexOnDownload` defaults to `true` and round-trips through JSON import/export.
  - `querySync.test.tsx`: assert terminal catalog jobs (including `seed-crawl` and `seed-itunes`) invalidate `["stats"]`, `["catalog-analytics"]`, `["pilot-status"]`, `["index-queue-preview"]`, `["liked-tracks"]`, and `["seeds"]`.

- [ ] **Step 2: Run Vitest to verify RED**
  - Run: `npm --prefix frontend test -- likesStore trackContextMenuAndSelection libraryView settingsStore querySync`
  - Expected: FAIL.

- [ ] **Step 3: Implement frontend API client, stores, components, `Builder` batch download flag, `Settings`, `Library` `LIKED TRACKS` + URL-derived `?tab=` sync, and `App.tsx` Stage 1 job kinds & invalidation keys**
  - Derive `LibraryView`'s active `SubTab` directly from `searchParams.get("tab")` (validated against `VALID_SUB_TABS`, defaulting to `"artists"`) and write tab switches with `setSearchParams`.
  - Keep `TrackRow` exterior strictly uncluttered (read-only `Heart` icon only when `isLiked`).
  - Pass `{ autoReindex: useSettingsStore.getState().autoReindexOnDownload }` into `api.downloadTrack(track.id, ...)` from `downloadActivityStore.ts:42`, and `auto_reindex: useSettingsStore.getState().autoReindexOnDownload` in `Builder.tsx:667`.

- [ ] **Step 4: Run Vitest + ESLint + Typecheck to verify GREEN**
  - Run: `npm --prefix frontend run typecheck`
  - Run: `npm --prefix frontend run lint`
  - Run: `npm --prefix frontend test -- likesStore trackContextMenuAndSelection libraryView settingsStore builderView querySync`
  - Expected: PASS with `0` errors.

- [ ] **Step 5: Commit**
  - `git add frontend/src/api/client.ts frontend/src/stores frontend/src/components/ui.tsx frontend/src/components/TrackContextMenu.tsx frontend/src/views/Builder.tsx frontend/src/views/Settings.tsx frontend/src/views/Library.tsx frontend/src/App.tsx frontend/tests`
  - `git commit -m "feat(ui): add track likes, LOCAL HD badges, auto re-index setting, LIKED TRACKS tab, and funnel cache sync"`

---

### Task 7: Radical 3-Stage `/pipeline` Console Redesign (Pillar 4)

**Files:**
- Create: `frontend/src/components/pipeline/PipelineFunnelTabs.tsx`
- Create: `frontend/src/components/pipeline/LiveRunBar.tsx`
- Create: `frontend/src/components/pipeline/AddMusicStage.tsx`
- Create: `frontend/src/components/pipeline/FetchTracksStage.tsx`
- Create: `frontend/src/components/pipeline/IndexAudioStage.tsx`
- Modify: `frontend/src/views/pipelineParams.ts` (keep existing `JOBS`, `buildJobParams`, `defaultValuesForSpec`, `buildArtistFetchJobParams` exports intact; add `local_upgrade_only` to `index` and pure stage/preset helpers)
- Modify: `frontend/src/views/Pipeline.tsx` (orchestrate 3-Stage funnel, auto-collapsing `LiveRunBar`, always-mounted hidden `pilot-*` inputs + auto-Colab switching, collapsed `Utilities & Manual Jobs` `<details>` footer)
- Test: `frontend/tests/pipelineView.test.tsx`
- Test: `frontend/tests/pipelineParams.test.ts`

**Interfaces:**
- Consumes: Task 5 API endpoints (`GET /api/stats`, `/api/pilot/status` -> `eligible_pending`, `/api/pilot/exports`, `/api/catalog/analytics` -> `local_upgrade_pending_count`, `/api/catalog/index-preview`, `POST /api/jobs`), Task 6 `api.stats()` (`queryKey: ["stats"]`), `api.analytics()` (`queryKey: ["catalog-analytics"]`), `/library?tab=seeds` route, `copyTextToClipboard` (`frontend/src/lib/clipboard.ts`), and `pipelineParams.ts` helpers.
- Produces: Decomposed 3-Stage `/pipeline` Console (`PipelineFunnelTabs`, `LiveRunBar`, `AddMusicStage`, `FetchTracksStage`, `IndexAudioStage`) with zero new dependencies (`radix-ui` `Tabs` + native `<details>`/`<summary>`), preserving all `pilot-*` and `index-queue-preview` test IDs, defensive optional chaining for partial mocks, zero-pending CTA guards & cross-stage guidance, Stage 2 `/library?tab=seeds` link, `TURBO MODE` ordered above the 4 hardware knobs, conditional `Allow missing genre`, and guided 3-step Colab workflow with bordered import button & copyable notebook path.

- [ ] **Step 1: Write failing Vitest tests for 3-Stage `/pipeline` Console, preset helpers, and Dogfood UX guards**
  - `pipelineParams.test.ts`: test 4 mutually-exclusive `Index` presets (`liked-first`, `liked-only`, `upgrade-local`, `all-pending`), hardware summary string formatter (`Auto GPU · 6 CPU · Batch 16` vs `TURBO`), and `local_upgrade_only` serialization.
  - `pipelineView.test.tsx`:
    - Initial load lands on Stage 3 (`Local PC (GPU)`) and renders `Will index 18 tracks across 3 artists` (`data-testid="index-queue-preview"`) even when `/api/stats` and `/api/catalog/analytics` return `{}` (partial-mock safety).
    - `LiveRunBar` is NOT rendered when `job === null` (idle), renders progress + `CANCEL` while `active`, and auto-opens `<details>` logs/telemetry on `job.status === "error"`.
    - When `!indexPreviewQuery.isFetching && !indexPreviewQuery.isError && indexPreviewQuery.data?.total_tracks === 0` (with `seeds.pending > 0` or `local_upgrade_pending_count > 0`), `START INDEXING` is disabled and inline guidance offers switching to Stage 2 (`Fetch Tracks`) or `Upgrade Local Audio (N)`; when `index-preview` errors, `START INDEXING` remains enabled.
    - `Upgrade Local Audio (N)` preset button displays count from `analytics.local_upgrade_pending_count` and dispatches `{ kind: "index", params: { local_upgrade_only: true, limit: 0, ... } }`.
    - Inside `<details> Hardware & Filters`: `TURBO MODE` precedes the 4 hardware inputs in DOM order, `Allow missing genre` is disabled when `Electronic only` is unchecked and enabled when checked, and checking `Electronic only` → unchecking `Allow missing genre` → unchecking `Electronic only` resets `allow_missing_genre` back to `true` in both preview and submit payloads (keeping `buildJobParams` in `pipelineParams.ts` unchanged).
    - Switching funnel tabs (`1. ADD MUSIC` → `2. FETCH TRACKS` → `3. INDEX AUDIO`) works cleanly; Stage 2 renders a link to `/library?tab=seeds`.
    - In `Google Colab (T4)` mode: `EXPORT FOR COLAB` is disabled when `eligible_pending === 0`, Step 2 shows `notebooks/digdeeper_colab_index_pilot.ipynb` with copy button, and `IMPORT COLAB RESULTS` has bordered secondary styling.
    - Hidden `data-testid="pilot-import-input"` stays mounted even on `Local PC (GPU)` mode and auto-switches Stage 3 to `Google Colab (T4)` when a file is chosen or `showRecoveryPrompt` is active.
    - Collapsed `Utilities & Manual Jobs` `<details>` contains link to `/mix` and manual `download-tracks` form (`auto_reindex=true`).

- [ ] **Step 2: Run Vitest to verify RED**
  - Run: `npm --prefix frontend test -- pipelineParams pipelineView`
  - Expected: FAIL.

- [ ] **Step 3: Implement 3-Stage `/pipeline` components and refactor `Pipeline.tsx`**
  - Use `radix-ui` `Tabs` with explicit accent border active indicator (WCAG 1.4.1) and horizontal scroll on narrow screens.
  - Use native `<details>`/`<summary>` with NO heading elements inside `<summary>` (`accordion` guidance).
  - Pin `/pipeline`'s query keys exactly as `["stats"]` (via `api.stats()`) and `["catalog-analytics"]` (via `api.analytics()`), matching `App.tsx`'s `CATALOG_INVALIDATION_KEYS`.
  - Coerce `allow_missing_genre` back to `true` whenever `electronic_only` is unchecked in Stage 3 (both state reset and preview/submit payload guard) without modifying `buildJobParams` in `pipelineParams.ts`.
  - Keep hidden `<input data-testid="pilot-import-input">`, `pilot-reselect-results-input`, and `pilot-verify-upload-input` mounted outside the conditional Colab tab content.
  - Enforce `min-h-11` mobile touch targets on preset pills/toggles/checkboxes and keep `Utilities & Manual Jobs` collapsed by default.

- [ ] **Step 4: Run Vitest + ESLint + Typecheck to verify GREEN**
  - Run: `npm --prefix frontend run typecheck`
  - Run: `npm --prefix frontend run lint`
  - Run: `npm --prefix frontend test -- pipelineParams pipelineView`
  - Expected: PASS with `0` errors.

- [ ] **Step 5: Commit**
  - `git add frontend/src/components/pipeline frontend/src/views/Pipeline.tsx frontend/src/views/pipelineParams.ts frontend/tests/pipelineView.test.tsx frontend/tests/pipelineParams.test.ts`
  - `git commit -m "feat(pipeline): redesign Pipeline into 3-stage console with zero-pending guidance and Colab stepper"`

---

### Task 8: Cross-View Live Dogfood QA UI Fixes (Pillar 5), Playwright Chromium E2E & Gate 5 Docs Sync

**Files:**
- Modify: `frontend/src/index.css:545-548, 583-590` (remove `min-height: 4px;` from `.bar-fill` so `0px`/`2px` BPM bars render accurately; wrap `.filter-field` in `@layer components` so Tailwind `min-w-*` utilities take precedence over `min-width: 0`)
- Modify: `frontend/src/views/Dig.tsx:524, 648, 683, 795-836, 1099` (`GENRE` `min-w-[130px] flex-[1_1_130px]` in `MATCH A TRACK` & `VIBE & CATALOG`, `SORT` `w-full sm:!w-auto sm:max-w-[220px]`, inactive `NEW ARTISTS ONLY` & `DIVERSE MIX` use `btn bg-panel-2/60` [removing `btn-ghost`] + height-aligned `Profile` select, mobile `dig-modes` edge-fade scroll framing)
- Modify: `frontend/src/views/Library.tsx:281, 314, 394-409, 829, 1188, 1552-1595, 1671, 1719, 2141` (import `Square` from `lucide-react`; remove duplicate `+ ` in `FETCH MORE`, paginated count label in `ArtistModal`, plain `btn` [removing `btn-ghost`] on `‹ Prev` / `Next ›`, `sm:max-w-[215px]` on `TASTE: AUTO (BOTH)`, `<span className="truncate">` inside `ELECTRONIC` genre pill, plain `btn` [removing `btn-ghost`] on `PURGE FAILED`/`PURGE MALFORMED`/`PURGE GENERAL` + bracket tooltip, `<Square>` vs `<CheckSquare>` on `SELECT PENDING`, `w-4 shrink-0` gutter for non-pending seeds, mobile `.lib-tabs` edge framing)
- Modify: `frontend/src/components/ui.tsx:149` (add `bg-panel-2` to `Artwork` `<img>` so lazy thumbnails never leave invisible gaps)
- Modify: `frontend/src/views/Dashboard.tsx:257-347, 527-529, 669` (floor incomplete `pct()` below `100%`, pluralize `1 set` vs `N sets`, compute BPM histogram `max` over numeric buckets only with `max > 0` guard + proportional `Math.max(2, ...)` bar height + `0` for zero-count + `fmtCount` bar counts + move `Unknown` out from under `200 BPM` into footer pill)
- Modify: `frontend/src/views/Mix.tsx:445-547` (separate tab strip from query filters; align desktop `PASSAGES` rows with `sm:grid sm:grid-cols-[96px_74px_68px_minmax(0,1fr)_auto] sm:items-center sm:gap-2` keeping `flex flex-wrap` below `sm`, `68px` key column for Musical keys, `—` placeholder when `p.bpm == null` on `sm:`, and wrapping `exact_id_source` + `closest matches` button in one trailing `flex items-center justify-end gap-2` cell so rows stay strictly 5 grid children)
- Modify: `frontend/src/components/PlayerDock.tsx:272-290` (`items-start` baseline alignment on `Tempo` and `Key` readouts)
- Test: `frontend/tests/digView.test.tsx`, `frontend/tests/libraryView.test.tsx`, `frontend/tests/dashboardAndMixFixes.test.tsx` (create)
- Test: `backend/tests/presentation/test_library_pagination_races.py` (add E2E verifying Taste UX, 3-Stage `/pipeline` Console, and zero `/dig` `GENRE`/`MIN YEAR` bounding-box overlap on `1440×900` desktop & `390×844` mobile while keeping `test_browser_pipeline_original_zip_recovery` untouched and passing)
- Docs (Gate 5): `AGENTS.md`, `CODEBASE_CONTEXT.md`, `docs/README.md`, `docs/features/{streaming-index-pipeline,database-and-performance,colab-pilot,dj-workflow-and-frontend}.md`, check off plan checkboxes.

**Interfaces:**
- Consumes: Tasks 1–7 backend & frontend deliverables.
- Produces: Zero verified High/Medium Dogfood UI regressions across `/dig`, `/library`, `/`, `/mix`, `/pipeline`, and `PlayerDock`; full Playwright Chromium desktop (`1440×900`) & mobile (`390×844`) E2E proof; complete Gate 4 verification and Gate 5 synchronized documentation.

- [ ] **Step 1: Write failing Vitest tests for Pillar 5 Dogfood UI fixes**
  - `libraryView.test.tsx`: assert `ArtistModal` button renders `FETCH MORE` (never `+ + FETCH MORE`), shows paginated total when `summary.track_count > tracks.length`, `Seeds & Blacklist` renders `"PURGE MALFORMED"` with descriptive tooltip and preserves `<Square>` when 0 pending seeds are selected.
  - `dashboardAndMixFixes.test.tsx`: assert `DashboardView` renders `99% embedded` (never `100%`) when `16,267 / 16,268`, renders `1 set` (never `1 sets`), formats histogram counts with commas (`7,134`), scales numeric BPM bars against numeric-only `max` even when `Unknown` dominates (and sets `height: 0` on `0`-count bars with no `NaN` when all numeric buckets are `0`), and keeps `Unknown` separated from the `200 BPM` numeric axis; assert `MixView` renders separated tab/filter controls and aligned `PASSAGES` rows including `bpm: null` (`—` placeholder) and Musical keys (`Bb min`).
  - `digView.test.tsx`: assert inactive `NEW ARTISTS ONLY` and `DIVERSE MIX` use `btn bg-panel-2/60` (without `btn-ghost`).

- [ ] **Step 2: Run Vitest to verify RED**
  - Run: `npm --prefix frontend test -- libraryView dashboardAndMixFixes digView`
  - Expected: FAIL on new assertions.

- [ ] **Step 3: Implement Pillar 5 UI fixes, add Playwright Chromium E2E assertions, and complete Gate 5 docs sync**
  - Apply surgical CSS/JSX fixes across `index.css`, `Dig.tsx`, `Library.tsx`, `ui.tsx`, `Dashboard.tsx`, `Mix.tsx`, and `PlayerDock.tsx` (leaving `blacklist_repository.py:166` `ORDER BY id DESC` untouched).
  - Add Playwright E2E assertions in `test_library_pagination_races.py` checking: (a) `1440×900` desktop `/dig` `GENRE` input width `>= 100px` and `genreBox.right <= minYearBox.left` (zero collision), (b) `1440×900` & `390×844` 3-Stage `/pipeline` Console funnel tabs, `LiveRunBar` hidden at idle, zero horizontal overflow, and `LIKED TRACKS` / `♥ Like Track` flow, (c) `test_browser_pipeline_original_zip_recovery` untouched and passing.
  - Update `AGENTS.md`, `CODEBASE_CONTEXT.md`, `docs/README.md`, and `docs/features/*.md` to document all 5 Pillars; check off completed checkboxes in this plan.

- [ ] **Step 4: Run full Gate 4 verification suite**
  - Run: `uv run --directory backend pytest tests/domain/test_domain_purity.py -q`
  - Run: `uv run --directory backend pytest -m "not browser" -q`
  - Run: `uv run --directory backend ruff check src tests scripts`
  - Run: `npm --prefix frontend run lint`
  - Run: `npm --prefix frontend run typecheck`
  - Run: `npm --prefix frontend test`
  - Run: `npm --prefix frontend run build`
  - Run: `uv run --directory backend pytest -m browser -q`
  - Expected: ALL pass with `0` errors (including untouched `test_browser_pipeline_original_zip_recovery`).

- [ ] **Step 5: Commit**
  - `git add frontend/src frontend/tests backend/tests/presentation/test_library_pagination_races.py docs AGENTS.md CODEBASE_CONTEXT.md`
  - `git commit -m "fix(ui),test(e2e),docs: resolve Dogfood QA cross-view bugs, add E2E, and sync docs"`
