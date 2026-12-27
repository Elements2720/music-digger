# Discogs-MAEST 519-Style Engine & Online Similar-Artist Discovery Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace CLAP as the taste & track-similarity engine with `Discogs-MAEST` (`discogs-maest-30s-pw-129e-519l`, 519-style probability vectors + top-5 style tags) while keeping CLAP for text `VibeSearch`, add real online similar-artist discovery (`Deezer` + `ListenBrainz` + optional `Last.fm`), cap liked-artist seed dominance, and close the `category='general'` leak in `fetch-metadata`.

**Architecture:** Additive dual-store design: existing `track_vectors` (`512`-dim CLAP) and `set_vectors` stay intact while `maest_vectors` (`519`-dim `float16` L2-normalized probability vectors, dynamic `IvfPq` divisor fix) joins LanceDB alongside `SQLite v6` (`tracks.maest_embedded`, `tracks.style_tags`, `colab_exports.engine`, `artist_mbid_cache`). **No** Contrastive Classifier (`LogReg`/`Ridge`) and **no** Hard Style Gate. Catalog-wide taste scoring switches to `maest_vectors` once coverage reaches `MAEST_TASTE_MIN_COVERAGE` (`0.90`); `DigSimilarTracks` prefers `maest_vectors` per reference track; `IndexCatalog` (incl. `JobManager` Turbo factory) and `colab_pilot` support dual-embed and `maest_backfill_only` / `engine="maest"`.

**Tech Stack:** Python 3.12+ (stdlib-only domain, PyTorch `2.6.0+cu124`, `torchaudio>=2.6.0` on `pytorch-cu124`, `maest-infer>=0.2.0`, `scipy`, `scikit-learn`, SQLite WAL, LanceDB, FastAPI, Pydantic v2, Pytest, Ruff), React 19, TypeScript 5.8, Tailwind 4, `@tanstack/react-query` 5, `openapi-typescript`/`openapi-fetch`, Vitest, Playwright Chromium.

**Spec:** [2026-12-27-discogs-maest-and-online-discovery-design.md](../specs/2026-12-27-discogs-maest-and-online-discovery-design.md)

## Global Constraints

- **No Contrastive Classifier (`LogReg`/`Ridge`)** and **no Hard Style Gate** on the model.
- **Keep `VibeSearch` on CLAP** (`track_vectors` 512d & `set_vectors` untouched; `maest_vectors` 519d separate table).
- **Zero `essentia` or `timm`;** pin `torchaudio = [{ index = "pytorch-cu124" }]` alongside `torch` in `backend/pyproject.toml` `[tool.uv.sources]`; add `maest-infer>=0.2.0` and `torchaudio>=2.6.0`.
- **`MaestAudioEmbedder` CUDA precision:** call `model.init_melspectrogram()` **before** `.eval().to(device)` and run strictly in **`FP32`** on CUDA (GTX 1660 Super: `FP16` throws `NaN` and is `3.5×` slower). Colab T4 `worker.py` uses Mel `FP32` + ViT `FP16` (`0.999999` parity, zero NaN).
- **Uniform `30.0 s` core slice (`50%` center, `16 kHz` mono)** for MAEST on **both** local files and remote previews.
- **`backend/src/domain/` stays 100% Python stdlib** (`test_domain_purity.py` unmodified). Every repository port is `async def`.
- Keep `SIM118` ignored, native `<audio>` in `playerStore.ts`, `laion/clap-htsat-unfused`, and `idx_tracks_reindex_queue` untouched.
- Always pass `--no-sync` to `uv run` during tests/scripts (sync only in Task 2 when updating `uv.lock` in the isolated worktree).

## Review Focus

1. **LanceDB `IvfPq` divisor crash on `519`-dim (`519 = 3 × 173`, `519 % 32 == 7`):** `_run_index_maintenance` must pick a valid divisor / `IvfFlat` instead of hardcoding `32` — pinned in Task 3 (`test_lancedb_client.py`).
2. **Partial `maest_vectors` coverage & `512 vs 519` crash:** Taste scoring must respect `MAEST_TASTE_MIN_COVERAGE` (`0.90`), route every vector query through a single per-call `(engine, vec_store)` pair across BOTH `track_repository.py` and `track_analytics_queries.py`, include `engine` in all 3 taste cache keys, refresh/maintain `maest_vectors` in `_sync_catalog_revision` & `ensure_vector_index`, and return `active_taste_model` cleanly without mutable state — pinned in Task 3.
3. **Orphan 519d vectors on resumable bulk cleanup:** `delete_vectors_by_ids` (`track_analytics_queries.py:132`) AND `delete_by_ids` (`track_repository.py:1825`) must delete from both `self._vectors` and `self._maest_vectors` — pinned in Task 3.
4. **`IndexCatalog` zone-failure Franken-clip & `JobManager` Turbo dropping `style_embedder`:** `_decode_track_audio` must return an explicit `maest_buf` (never center-crop spliced zones); `JobManager._run_index` must forward `style_embedder` via signature inspection into `self._index_factory` — pinned in Tasks 4 & 7.
5. **Colab pilot `engine="maest"` export/import/tracker isolation:** `colab_exports.engine` must isolate `reset_embeddings` vs `reset_maest_embeddings`; `bundle.py`/`exporter.py`/`importer.py` must branch on `engine` (never skip already-CLAP-embedded tracks!); `notebooks/digdeeper_colab_index_pilot.ipynb` must match `worker.py` verbatim — pinned in Task 6.

---

### Task 1: Pure-Domain Contracts (`Track`, `IStyleEmbedder`, `MaestTrackEmbedding`, `plan_uniform_core_window`, `cap_liked_artist_seed_tracks`)

**Files:**
- Modify: `backend/src/domain/entities/track.py:30-115` (`maest_embedded: bool = False`, `style_tags: tuple[str, ...] = ()`)
- Modify: `backend/src/domain/entities/analytics.py` (`CatalogAnalytics.{maest_embedded_count, maest_pending_count}`, `RelatedArtistCandidate.provider_sources`)
- Modify: `backend/src/domain/interfaces/audio_engine.py` (`StyleEmbeddingResult`, `IStyleEmbedder`)
- Modify: `backend/src/domain/interfaces/repositories.py` (`MaestTrackEmbedding`, `async def` defaults for `get_maest_pending_ids`, `get_maest_vector_by_id`, `count_maest_embedded`, `count_maest_pending`, `find_similar_maest`, `upsert_maest_many`, `reset_maest_embeddings`, `resolve_active_taste_model`; add `maest_backfill_only: bool = False` on `ITrackAnalyticsStore.preview_index_queue` and `preview_index_queue_artist_tracks`; add `engine: Literal["clap", "maest"] | None = None` on `IColabWorkTracker.list_outstanding_track_ids`; new `IArtistMbidCacheRepository`)
- Modify: `backend/src/domain/interfaces/catalog.py` (concrete `async def list_related_artists_detailed(self, artist_name: str, *, limit: int = 15) -> Sequence[RelatedArtistCandidate]` using `TYPE_CHECKING`)
- Modify: `backend/src/domain/interfaces/llm.py` (`reference_artists: Sequence[str] = ()` optional kwarg on `generate_seed_artists`)
- Modify: `backend/src/domain/audio_sampling.py` (`plan_uniform_core_window`)
- Modify: `backend/src/domain/taste_hygiene.py` (`MAX_SEEDS_PER_LIKED_ARTIST = 12`, `LikedArtistSeedCandidate`, `cap_liked_artist_seed_tracks`)
- Modify: `backend/src/domain/interfaces/__init__.py` & `backend/src/domain/entities/__init__.py` (re-export new types)
- Test: `backend/tests/domain/test_track_entities.py`, `backend/tests/domain/test_audio_sampling.py`, `backend/tests/domain/test_taste_hygiene.py`, `backend/tests/domain/test_interfaces.py`

**Interfaces:**
- Produces all exact `async def` repository contracts, `MaestTrackEmbedding`, `IStyleEmbedder`, `StyleEmbeddingResult`, `IArtistMbidCacheRepository`, `plan_uniform_core_window`, `LikedArtistSeedCandidate`, `cap_liked_artist_seed_tracks`.

- [x] **Step 1: Write failing domain tests** covering defaults/validation (`maest_embedded`, `style_tags`, `MaestTrackEmbedding.bpm` as `float | None`, `provider_sources`, `CatalogAnalytics` MAEST counts), `plan_uniform_core_window` (`None`/short/long), `cap_liked_artist_seed_tracks` (core-first deterministic `(created_at or "") DESC, track_id ASC` cap of 12, `None` sorts last), and `async def` interface defaults.
- [x] **Step 2: Run pytest to verify RED.**
- [x] **Step 3: Implement minimal stdlib-only domain contracts.**
- [x] **Step 4: Run `uv run --no-sync --directory backend pytest tests/domain/ -q` and `uv run --no-sync --directory backend ruff check src tests scripts`.**
- [x] **Step 5: Commit** (`feat(domain): add Discogs-MAEST contracts, uniform 30s window, and liked-artist seed cap`).

---

### Task 2: Dependencies & `MaestAudioEmbedder` (`FP32` CUDA + Style Extraction + OOM Backoff)

**Files:**
- Modify: `backend/pyproject.toml` (add `maest-infer>=0.2.0`, `torchaudio>=2.6.0`; add `torchaudio = [{ index = "pytorch-cu124" }]` in `[tool.uv.sources]` keeping `SIM118` ignored)
- Modify: `backend/uv.lock` (updated cleanly inside worktree)
- Create: `backend/src/data/ml/maest_embedder.py`
- Test: `backend/tests/data/test_maest_embedder.py`

**Interfaces:**
- Consumes: Task 1 `IStyleEmbedder`, `StyleEmbeddingResult`, `AudioBuffer`, `EmbeddingVector`.
- Produces: `MaestAudioEmbedder(model_id="discogs-maest-30s-pw-129e-519l", device="auto", batch_size=8, min_style_prob=0.15, top_k_styles=5, model_loader=None)`.

- [x] **Step 1: Write failing unit tests with fake `model_loader`** verifying `init_melspectrogram()` runs **before** `.to(device)`, strict `FP32` (never `autocast(..., float16)`), `48 kHz -> 16 kHz` resampling + crop/pad to `480,000` samples, L2-normalized `519`-dim `EmbeddingVector`, top-5 short style labels (`>= min_prob`, sorted descending, stripped after `'---'`), `NaN`/`Inf` rejection, and OOM backoff `8 -> 4 -> 2 -> 1 -> CPU`.
- [x] **Step 2: Run pytest to verify RED.**
- [x] **Step 3: Implement `MaestAudioEmbedder` and update `backend/pyproject.toml`.**
- [x] **Step 4: Run `uv run --no-sync --directory backend pytest tests/data/test_maest_embedder.py -v` and `ruff check`.**
- [x] **Step 5: Commit** (`feat(ml): add FP32 Discogs-MAEST 519-style embedder with OOM backoff`).

---

### Task 3: `SQLite v6`, `artist_mbid_cache`, LanceDB `maest_vectors` (`IvfPq` Fix), Dual Cleanup & Taste Routing

**Files:**
- Modify: `backend/src/data/datasources/local/sqlite_client.py` (`SCHEMA_USER_VERSION = 6`, `tracks.maest_embedded`, `tracks.style_tags`, `idx_tracks_maest_pending`, `colab_exports.engine`, `artist_mbid_cache`)
- Create: `backend/src/data/repositories/artist_mbid_cache_repository.py` (90d hit / 7d null-miss TTL, UTC ISO parsing, injectable `clock`)
- Modify: `backend/src/data/datasources/local/lancedb_client.py` (`MAEST_DIMENSION = 519`, dynamic `num_sub_vectors` / `IvfFlat` fallback in `_run_index_maintenance`)
- Modify: `backend/src/data/mappers/track_mapper.py` (defensive `_row_field` for `maest_embedded` and JSON `style_tags` with `()` fallback)
- Modify: `backend/src/data/repositories/track_repository.py` (optional `maest_vectors=None`, `maest_taste_min_coverage=0.90`; `_sync_catalog_revision` + `ensure_vector_index` cover `maest_vectors`; `delete_by_ids` dual delete; `maest_backfill_only: bool = False` on `_query_scoped_index_candidates`; `upsert_maest_many`, `reset_maest_embeddings`, `get_maest_pending_ids`, `get_maest_vector_by_id`, `count_maest_embedded`, `count_maest_pending`, `find_similar_maest`, `resolve_active_taste_model` using `is_embedded = 1 AND maest_embedded = 1` numerator; update `_select_taste_seeds` to `SELECT ..., created_at` + `cap_liked_artist_seed_tracks`; route `_get_or_compute_taste_clusters`, `get_track_taste_ranking`, `find_taste_matches(approx=True)`, `get_artist_taste_scores_with_counts` via per-call `(engine, vec_store)` with `engine` in all 3 taste cache keys)
- Modify: `backend/src/data/repositories/track_analytics_queries.py` (`delete_vectors_by_ids` dual delete; forward `maest_backfill_only: bool = False` in `preview_index_queue` & `preview_index_queue_artist_tracks`; route `get_artist_taste_scores_for_artists` & `find_similar_artists_by_seed_keys` via per-call `(engine, vec_store)`; expose `maest_embedded_count`/`maest_pending_count` in `get_catalog_analytics`)
- Update existing `user_version == 5` assertions in `backend/tests/data/test_sqlite_client.py:597,648,707,803,918` to `6`.
- Test: `backend/tests/data/test_lancedb_client.py`, `backend/tests/data/test_sqlite_client.py`, `backend/tests/data/test_track_repository.py`, `backend/tests/data/test_artist_mbid_cache_repository.py`

**Interfaces:**
- Consumes: Task 1 `MaestTrackEmbedding`, `IArtistMbidCacheRepository`, `cap_liked_artist_seed_tracks`, `LikedArtistSeedCandidate`.
- Produces: `SQLiteArtistMbidCacheRepository`, `MAEST_DIMENSION = 519`, full dual-store repository & coverage-gated taste routing.

- [x] **Step 1: Write failing tests** covering: `v5 -> v6` migration (idempotent columns + `colab_exports.engine` + `idx_tracks_maest_pending` + `artist_mbid_cache`), LanceDB `519`-dim `IvfPq`/`IvfFlat` index creation (no `519 % 32` crash), `artist_mbid_cache` 90d/7d TTL with injectable clock, `upsert_maest_many` leaving CLAP `is_embedded`/`embed_source`/BPM/key intact, `delete_by_ids` AND `delete_vectors_by_ids` dual delete, `resolve_active_taste_model` returning `"clap"` below `0.90` coverage and `"maest"` at/above `0.90`, zero `512 vs 519` mismatch across `find_taste_matches`/`get_artist_taste_scores_for_artists`/`find_similar_artists_by_seed_keys`, `engine`-keyed caches, and `cap_liked_artist_seed_tracks` (`created_at DESC, id ASC`, cap 12).
- [x] **Step 2: Run pytest to verify RED.**
- [x] **Step 3: Implement schema, cache repo, LanceDB divisor fix, mapper, `track_repository.py`, and `track_analytics_queries.py`.**
- [x] **Step 4: Run targeted data pytest suites (`test_lancedb_client`, `test_sqlite_client`, `test_track_repository`, `test_artist_mbid_cache_repository`) and `ruff check`.**
- [x] **Step 5: Commit** (`feat(data): add SQLite v6, MBID cache, 519d LanceDB maest_vectors, and gated taste routing`).

---

### Task 4: `IndexCatalog` Dual-Embed & Backfill + `DigSimilarTracks` MAEST-First Routing

**Files:**
- Modify: `backend/src/domain/use_cases/index_catalog.py` (optional `style_embedder: IStyleEmbedder | None = None`, `maest_backfill_only: bool = False`; `_decode_track_audio` returns explicit `maest_buf` — local files reuse zone 1 only if decoded cleanly for the `50%` window else call `decode_segment(path, plan_uniform_core_window(...), sample_rate=16_000, channels=1)`; remote previews reuse in-RAM buffer; canonical IDs forwarded to `upsert_maest_many`; CLAP commit preserved if MAEST raises; dedicated backfill `_CandidateSource` calling `get_maest_pending_ids(..., local_first=True)`, skipping `get_embedded_ids` & `ProcessPoolExecutor`, returning `count_maest_embedded()` in `IndexResult.embedded_total`)
- Modify: `backend/src/domain/use_cases/dig_similar_tracks.py` (`DigResult.similarity_model: Literal["maest", "clap"] = "clap"`; check MAEST **before** raising `TrackNotEmbeddedError` on `reference.embedding is None`; fallback to CLAP)
- Test: `backend/tests/domain/test_index_catalog.py`, `backend/tests/domain/test_use_cases.py`
- Note: `ImportLocalLibrary` stays CLAP-only (newly imported local files get MAEST via backfill); `LocalReindexWorker` calls `container.index_catalog.execute(...)` so post-download re-embedding picks up MAEST automatically.

- [x] **Step 1: Write failing tests** for single-decode dual CLAP+MAEST (including zone-0 failure **not** producing a spliced Franken-clip for MAEST), canonical ID resolution into `upsert_maest_many`, MAEST-failure leaving CLAP committed, `maest_backfill_only=True` skipping CLAP/`ProcessPoolExecutor`, `DigSimilarTracks` preferring MAEST (even when `reference.embedding is None`) with CLAP fallback, and `VibeSearch` remaining untouched.
- [x] **Step 2: Run pytest to verify RED.**
- [x] **Step 3: Implement `IndexCatalog` and `DigSimilarTracks`.**
- [x] **Step 4: Run `uv run --no-sync --directory backend pytest tests/domain/test_index_catalog.py tests/domain/test_use_cases.py tests/domain/test_domain_purity.py -q` and `ruff check`.**
- [x] **Step 5: Commit** (`feat(domain): wire MAEST dual-embed/backfill into IndexCatalog and DigSimilarTracks`).

---

### Task 5: Online Similar-Artist Services (`ListenBrainz`, optional `Last.fm`, `Composite`), `category='electronic'` Fix & `seed-llm` Taste Anchor

**Files:**
- Create: `backend/src/data/datasources/remote/listenbrainz_provider.py` (reuses `AsyncTokenBucket(1.0, capacity=1.0)`, `IArtistMbidCacheRepository`, 10s timeout, zero retry storm on `503`)
- Create: `backend/src/data/datasources/remote/lastfm_provider.py` (optional when `lastfm_api_key` set, `AsyncTokenBucket(2.0, capacity=2.0)`, redacts `api_key` from logs/errors, handles HTTP `429`/code `29`)
- Create: `backend/src/data/datasources/remote/composite_discovery.py` (implements `ISeedDiscovery`, isolates `ProviderError`/`ProviderRateLimitError`/`ProviderNotFoundError` per provider, `+0.08` multi-service consensus boost capped at `1.0`, populates `provider_sources`)
- Modify: `backend/src/domain/use_cases/fetch_catalog_metadata.py` (pass `category="electronic"` when `electronic_only=True` inside `_select_seeds`)
- Modify: `backend/src/domain/use_cases/manage_catalog.py` (`discover_related_from_taste` calls `list_related_artists_detailed`, sorts by `(unique_service_hits, shared_root_count, priority_score)`, populates `provider_sources`)
- Modify: `backend/src/domain/use_cases/build_seed_list.py` (pass up to 15 top local/liked `reference_artists` only when non-empty)
- Modify: `backend/src/data/llm/multi_llm_client.py` (render optional `reference_artists` anchor line in prompt)
- Update fakes if needed: `backend/tests/domain/test_build_seed_list.py:412-421`, `backend/tests/domain/test_use_cases.py:141-151`
- Test: `backend/tests/data/test_online_discovery_providers.py`, `backend/tests/domain/test_fetch_catalog_metadata.py`, `backend/tests/domain/test_manage_catalog.py`, `backend/tests/domain/test_build_seed_list.py`, `backend/tests/data/test_llm_client.py`

- [x] **Step 1: Write failing tests** for `ListenBrainzSimilarProvider` (MBID cache hit, `NULL` miss TTL, `503` graceful empty), `LastFmSimilarProvider` (disabled without key, `429`/code `29`, `api_key` redaction in logs/exceptions), `CompositeSimilarArtistDiscovery` (multi-service consensus + isolated provider failure), `FetchCatalogMetadata` `electronic_only=True` passing `category="electronic"`, and `BuildSeedList` + `MultiLLMClient` `reference_artists`.
- [x] **Step 2: Run pytest to verify RED.**
- [x] **Step 3: Implement providers and use-case updates.**
- [x] **Step 4: Run targeted domain + data pytest suites and `ruff check`.**
- [x] **Step 5: Commit** (`feat(discovery): add ListenBrainz/Last.fm consensus discovery and close general-seed leak`).

---

### Task 6: Colab Pilot `engine="maest"` Backfill Support & Notebook Regeneration

**Files:**
- Modify: `backend/src/data/colab_pilot/results_format.py` (`MAEST_RESULT_FORMAT_VERSION`, `EXPECTED_MAEST_MODEL_ID`, `EXPECTED_MAEST_MODEL_SHA256`, `EXPECTED_MAEST_DIMENSION = 519`, `validate_maest_results`)
- Modify: `backend/src/data/colab_pilot/bundle.py` (`engine` in `batches_index.json`, `results_index.json`, `UploadBundleResult`, `colab_exports`; `list_outstanding_track_ids(engine=...)`; `export_upload_bundle_from_repo` selects `maest_embedded=0`; `_prepare_and_validate_bundle_sync` cross-checks manifest `engine` vs result `format_version`; `import_results_bundle_to_repo` skips `maest_embedded=1` only, commits via `upsert_maest_many`, reports `count_maest_pending()`)
- Modify: `backend/src/data/colab_pilot/exporter.py` (support `engine="maest"` selecting `maest_embedded=0`)
- Modify: `backend/src/data/colab_pilot/importer.py` (accept optional `maest_vectors`, branch `engine="maest"` via `validate_maest_results` + `upsert_maest_many`)
- Modify: `backend/src/data/colab_pilot/worker.py` (read `engine` from `batches_index.json`; in `maest` mode install `maest-infer==0.2.0`, `init_melspectrogram()` before `.to(device)`, Mel `FP32` + ViT `FP16`, skip Librosa `analyze_pcm`, emit 519d L2-normalized vector + `style_tags`)
- Modify: `backend/src/data/colab_pilot/notebook_builder.py` & regenerate `notebooks/digdeeper_colab_index_pilot.ipynb` (keeps `test_notebook_bundles_exact_worker_source` passing!)
- Test: `backend/tests/data/test_colab_pilot.py`

- [x] **Step 1: Write failing tests** for `engine="maest"` export/validate/import (already-CLAP-embedded tracks exported & imported, `maest_embedded=1` skipped as duplicate, CLAP vectors/`embed_source`/BPM/key untouched, engine-mismatch rejection, `list_outstanding_track_ids(engine=...)` isolation, `test_notebook_bundles_exact_worker_source` verbatim match, and `engine="clap"` backwards compatibility).
- [x] **Step 2: Run pytest to verify RED.**
- [x] **Step 3: Implement Colab MAEST support and regenerate `notebooks/digdeeper_colab_index_pilot.ipynb`.**
- [x] **Step 4: Run `uv run --no-sync --directory backend pytest tests/data/test_colab_pilot.py -q` and `ruff check`.**
- [x] **Step 5: Commit** (`feat(colab): add engine=maest 519-style T4 backfill bundle and notebook`).

---

### Task 7: `Container`, `JobManager`, FastAPI/CLI Wiring, OpenAPI Export & `.env.example`

**Files:**
- Modify: `backend/src/container.py` (`Settings` fields; wire `maest_vectors`, `maest_embedder`, `artist_mbid_cache_repository`, `listenbrainz_provider`, `lastfm_provider`, `composite_discovery`, close `maest_vectors` cleanly)
- Modify: `backend/src/presentation/api/job_schemas.py` (`IndexJobParams.maest_backfill_only: bool = False`)
- Modify: `backend/src/presentation/api/job_manager.py` (forward `style_embedder` via signature inspection into `self._index_factory(**factory_kwargs)`; size `job.total` from `count_maest_pending()` when `maest_backfill_only=True`)
- Modify: `backend/src/presentation/api/schemas.py` (`_IndexQueueScopeFields.maest_backfill_only`, `TrackDTO.{maest_embedded, style_tags}`, `CatalogAnalyticsDTO.{maest_embedded_count, maest_pending_count}`, `DigResponse.similarity_model`, `TasteRankingResponse.active_taste_model`, `RelatedArtistCandidateDTO.provider_sources`, `PilotStatusResponse.{maest_pending, maest_embedded}`, `PilotExportSummaryDTO.engine`, `CapabilitiesResponse`)
- Modify: `backend/src/presentation/api/routes/catalog.py` (pass `engine="clap"` to `list_outstanding_track_ids(engine="clap")` in `reset_embeddings` at `:388`; populate `similarity_model`, `active_taste_model` via `resolve_active_taste_model()`, `provider_sources`, forward `maest_backfill_only` on `/index-preview` and `/index-preview/tracks`; add `GET /api/stats/capabilities`)
- Modify: `backend/src/presentation/api/routes/pilot.py` (`pilot_status` MAEST counts; `/export` `engine` param + `X-Pilot-Engine` header)
- Modify: `backend/src/presentation/cli/pipeline_commands.py` (`dig index --maest-backfill`; pass `engine="clap"` to `list_outstanding_track_ids(engine="clap")` at `:419`)
- Modify: `backend/src/presentation/cli/pilot_commands.py` (`dig pilot export --engine clap|maest`, `dig pilot import` passing `maest_vectors`)
- Modify: `.env.example` (document `MAEST_*`, `LASTFM_API_KEY`, `LISTENBRAINZ_USER_AGENT`)
- Modify: `backend/tests/presentation/api_fakes.py` (accept `engine` on fake `colab_work_tracker.list_outstanding_track_ids`, `maest_backfill_only` on fake `preview_index_queue`/`preview_index_queue_artist_tracks`)
- Regenerate: `frontend/src/api/schema.d.ts` (via `export_openapi.py -o tmp_openapi.json` + `openapi-typescript`, delete `tmp_openapi.json`)
- Modify: `frontend/src/types/apiTypes.ts`, `frontend/src/api/client.ts`
- Test: `backend/tests/presentation/test_api_routes.py`, `backend/tests/presentation/test_job_manager.py`, `backend/tests/presentation/test_cli_commands.py`

- [x] **Step 1: Write failing presentation tests** for new DTO fields, `JobManager._run_index` forwarding `style_embedder` in Turbo mode + `maest_backfill_only` sizing, `pilot/export` `engine="maest"` + `X-Pilot-Engine`, `GET /api/stats/capabilities` (never leaking `LASTFM_API_KEY`), and CLI `--maest-backfill` / `dig pilot export --engine`.
- [x] **Step 2: Run pytest to verify RED.**
- [x] **Step 3: Implement wiring, DTOs, routes, CLI flags, `.env.example`, `api_fakes.py`, and regenerate OpenAPI/TS client.**
- [x] **Step 4: Run presentation pytest suites, `ruff check`, and `npm --prefix frontend run typecheck`.**
- [x] **Step 5: Commit** (`feat(api,cli): wire Discogs-MAEST, online discovery providers, and OpenAPI schemas`).

---

### Task 8: Frontend UI Updates, Playwright E2E, Full Gate 4 & Gate 5 Docs Sync

**Files:**
- Modify: `frontend/src/components/ui.tsx` (up to 2–3 compact `style_tags` pills on `TrackRow`)
- Modify: `frontend/src/components/pipeline/AddMusicStage.tsx:463` (update hardcoded fallback `"300"` → `"0"`)
- Modify: `frontend/src/components/pipeline/IndexAudioStage.tsx`, `frontend/src/views/pipelineParams.ts`, `frontend/src/views/Pipeline.tsx` (`Backfill Discogs Styles (N)` preset, `general_limit` default `0`, Colab T4 `CLAP / Discogs-MAEST` engine toggle)
- Modify: `frontend/src/components/pipeline/IndexQueuePreviewPanel.tsx` (render `style_tags` pills when present)
- Modify: `frontend/src/views/Dig.tsx` (`Discogs-MAEST` / `CLAP` model pill + `Deezer` / `ListenBrainz` / `Last.fm` consensus badges on Related Artists)
- Modify: `frontend/src/views/Settings.tsx` (read-only `Last.fm API Key` configured indicator via `GET /api/stats/capabilities`)
- Test: `frontend/tests/pipelineView.test.tsx`, `frontend/tests/digView.test.tsx`, `backend/tests/presentation/test_library_pagination_races.py` (append new `@pytest.mark.browser` E2E test)
- Docs: `docs/README.md`, `CODEBASE_CONTEXT.md`, `AGENTS.md`, `docs/features/streaming-index-pipeline.md`, `docs/features/dj-workflow-and-frontend.md`, `docs/features/colab-pilot.md`, `docs/features/database-and-performance.md`

- [x] **Step 1: Write failing Vitest tests** for `style_tags` pills, `Backfill Discogs Styles` preset, `general_limit=0` default (`AddMusicStage`), Colab `engine` toggle, Related Artists `provider_sources` badges, `similarity_model`/`active_taste_model` pills, and Settings `lastfm_configured` indicator.
- [x] **Step 2: Run Vitest to verify RED.**
- [x] **Step 3: Implement minimal, responsive Octave Editorial UI updates.**
- [x] **Step 4: Add Playwright E2E test verifying desktop (`1440×900`) and mobile (`390×844`) rendering with zero horizontal overflow; capture & visually inspect screenshots.**
- [x] **Step 5: Run full Gate 4 verification** (`test_domain_purity.py`, full non-browser pytest, `ruff`, frontend `lint`/`typecheck`/`test`/`build`, `pytest -m browser`).
- [x] **Step 6: Sync all Gate 5 docs with exact verified counts & contracts, check off `- [x]` boxes in this plan, update spec status to `Implemented`, and commit.**
