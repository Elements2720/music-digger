# Unified 3-Model OpenMuQ + Discogs-MAEST & Dig Overhaul Implementation Plan (Rev 4)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Remove `CLAP` completely, adopt the #1-ranked 3-model stack (**`Discogs-MAEST` 519d + `OpenMuQ/MuQ-large-msd-iter` 1024d + `OpenMuQ/MuQ-MuLan-large` 512d**) across local indexing (with 6 GB VRAM sequential offload & GPU busy guard), Colab L4 (`engine ∈ {"muq", "maest", "all"}`), Match-a-Track (`40/30/30 + Domain-Centering + SoftBPM`), Vibe Search, DJ Set Analysis (`24 kHz`), and Set Builder (with graceful MAEST fallback), and deliver the complete Dig Overhaul (pagination, `25/50/75`, `Row/Compact/Grid`, clickable Discogs-MAEST styles).

**Architecture:** SQLite `v6 → v7` adds `tracks.{muq_mulan_embedded, muq_large_embedded, muq_embed_source}` and `dj_sets.embedding_model` (default `'clap'`), nulling only obsolete `'clap'` `set_passages.embedding` BLOBs while keeping all `18,227` `maest_embedded=1` rows `is_embedded=1` (zero drift/downtime during backfill). New LanceDB tables (`muq_mulan_vectors` 512d + `embed_source`, `muq_large_vectors` 1024d + `embed_source`, `set_muq_mulan_vectors` 512d) coexist beside intact `maest_vectors` (519d) and never touch legacy CLAP `track_vectors` / `set_vectors`. All stored MuQ vectors are raw L2-normalized; Domain-Centering runs strictly at query time inside `DigSimilarTracks`.

**Tech Stack:** Python 3.13 (stdlib-only domain, `torch 2.6.0+cu124`, `transformers==4.47.1`, `huggingface-hub<1.0`, `muq==0.1.0`, `soxr`, `maest-infer==0.2.0`, LanceDB, SQLite JSON1, FastAPI, Pydantic v2, `orjson`, Pytest, Ruff), React 19, TypeScript 5.8, Tailwind 4, Zustand 5, Zod 4, `@tanstack/react-query` 5, `openapi-typescript`/`openapi-fetch`, Vitest, Playwright Chromium.

**Spec:** [2026-12-27-muq-3model-and-dig-overhaul-design.md](../specs/2026-12-27-muq-3model-and-dig-overhaul-design.md)

## Global Constraints

- `backend/src/domain/` stays **100% Python stdlib** (`tests/domain/test_domain_purity.py` unmodified). Reuse `canonical_base_song_key` from `domain/taste_hygiene.py:103`.
- **Never mix 512d CLAP and 512d MuQ-MuLan vectors** in the same table or BLOB. Runtime code NEVER opens `track_vectors` or `set_vectors`.
- **Store raw L2-normalized MuQ vectors** (require `"embed_source"` in LanceDB rows when `include_embed_source=True`); Domain-Centering runs at query time in `DigSimilarTracks` with the **symmetry guard** (BOTH `preview_count >= min_samples`, `local_count >= min_samples`, `preview_mean is not None`, AND `local_mean is not None`; else `global_mean` when `total >= min_samples`; else `None`).
- **`TrackMatch.similarity_score` is strictly `[-1.0, 1.0]`** (API converts to `0..100` via `similarity_percent`).
- **Keep `maest_embedded=1` rows `is_embedded=1`** on SQLite `v7` migration. Every MuQ-specific query, self-heal, export, retry-export, import-guard, taste-fallback, and local-upgrade path MUST inspect `muq_mulan_embedded` / `muq_large_embedded` / `muq_embed_source` explicitly — **never** `is_embedded` or legacy `embed_source`!
- **No SQL `CHECK` constraint on `colab_exports.engine`**; split strict `_normalize_engine()` (`("muq", "maest", "all")`) from read-only `_normalize_stored_engine()` (`("muq", "maest", "all", "clap")`).
- **Strict FP32 for BOTH MuQ models** (zero `autocast(float16)`), `transformers==4.47.1`, `soxr` `HQ` resampling to `24_000 Hz`, **Uniform Mean** over `10.0 s` windows (drop `< 0.5 s` micro-tail when `len(slices) > 1`), `_attn_implementation = "eager"` patch if missing.
- **6 GB VRAM Sequential Residency:** when `cuda_total_vram_gib < 12.0`, offload **inactive models at start**, between embedders per batch, and in `finally:`; `POST /api/vibe-search` returns `409` while a GPU indexing/import job is active.
- **Keep abstract `ITrackReadStore.find_by_filter(search_filter)` unchanged**; keep `HybridTrackRepository` positional arg 2 (`muq_mulan_vectors: LanceDBClient | None = None`) compatible with all 69 existing call sites, guarding every `self._vectors is None`.
- **Nested SQLite JSON1 guard everywhere:** `json_each(CASE WHEN json_valid(col) THEN CASE WHEN json_type(col) = 'array' THEN col ELSE '[]' END ELSE '[]' END) je` with `je.type = 'text' AND TRIM(je.value) != ''` (unaliased `tracks.style_tags` in `track_repository.py` & `list_artists_summary`).
- **Zero nested `<button>` HTML in `TrackRow`;** `min-w-0` in `compact`/`grid`; render `digViewStyle === "grid"` in CSS Grid outside vertical `VirtualList`; keep `migrateSettings(persisted, version) === persisted` when `version >= 2`; React 19 safe page resets (no `setPage(1)` inside `useEffect`); `SIM118` ignored; native `<audio>` in `playerStore.ts`; zero horizontal overflow at `390×844`.
- **Worktrees:** NEVER re-download PyTorch CUDA wheels; always pass `--no-sync` to `uv run`. Unlink Windows `frontend\node_modules` junction via `cmd /c rmdir` before worktree removal.

## Review Focus

1. **`is_embedded=1` vs `muq_*_embedded=0` split** (`upsert_many` self-heal, `get_by_id`, Colab `muq`/`all` export + `export_failed_manifest`, import guards, `ImportLocalLibrary`, `local_upgrade_only`, `taste_fallback` 5 sites).
2. **Historical `'clap'` `colab_exports` & overlapping `engine='all'` reset guard** (`_normalize_stored_engine`, `db_manifests` `engine` fix, `list_outstanding_track_ids(engines=...)`).
3. **6 GB GTX 1660 Super OOM protection** (start-of-run offload in `maest_backfill_only`/`muq_backfill_only`, inter-stage offload + reload from CPU + permanent CPU fallback guard, `gpu_lock` incl. `fetch-metadata`/`fetch-artist` auto-index proxy, `409` on concurrent `POST /api/vibe-search`, direct `24_000 Hz` decode).
4. **Domain-Centering symmetry & partial-backfill scale guard** (`preview_mean is not None and local_mean is not None`, `>= 50%` pool MuQ coverage gate in `DigSimilarTracks`, `picked`-derived `similarity_model`, `soft_bpm_bonus` `isfinite`, `_vector_epoch` NOT bumped on metadata-only/likes/heard writes).
5. **Colab Step 2 `importlib.metadata.version()` `transformers==4.47.1` pin**, `-t 45` after `-i pipe:0` on real M4A bytes, and explicit 3-table LanceDB wiring across `importer.py`, `search_verify.py`, `benchmark.py`, and `Container.open_track_repository()`.
6. **Frontend Dig Overhaul correctness** (non-nested `<button>` pills, CSS Grid outside `VirtualList`, `migrateSettings` strict `===`, `SettingsFieldSchemas`, `urlFilterKey` re-hydration + `RESET` URL cleanup, React 19 lint, `Dashboard`/`Library` `length > 0` fallback, `Library` `BULK CLEANUP` clearing `genre`, `Pipeline` `clearBackfill` on all 5 flags, `muq_colab_pending` Step 1 binding, `LocalBadge` `muq_embed_source ?? embed_source`, `Mix.tsx` legacy `'clap'` badge, `apiClient` `X-Pilot-Engine`, all 14 Vitest fixture files).

---

### Task 1: Dependencies, `.env.example` & `Settings` (Zero CLAP Config)

**Files:**
- Modify: `backend/pyproject.toml`
- Modify: `.env.example`
- Modify: `backend/src/container.py` (`Settings` class only)
- Test: `backend/tests/test_container.py`

**Interfaces:**
- Produces: `Settings.{muq_mulan_model_id, muq_mulan_model_revision, muq_mulan_batch_size, muq_large_model_id, muq_large_model_revision, muq_large_batch_size, muq_domain_center_min_samples, gpu_sequential_offload_vram_gb}` (no `clap_model_id` / `clap_batch_size`).

- [ ] **Step 1: Write failing tests** in `backend/tests/test_container.py` asserting: default pinned MuQ IDs/revisions/batch sizes (`8`, `4`), `muq_domain_center_min_samples >= 2` clamp, `gpu_sequential_offload_vram_gb == 12.0` (rejects negative/NaN), legacy `CLAP_MODEL_ID`/`CLAP_BATCH_SIZE` in `.env` ignored via `extra="ignore"`, and `hasattr(settings, "clap_model_id") is False`.
- [ ] **Step 2: Run pytest to verify RED.**
  Run: `uv run --no-sync --directory backend pytest tests/test_container.py -k "settings or muq" -q`
- [ ] **Step 3: Update `backend/pyproject.toml`, `.env.example`, and `Settings`.**
  - Pin `"transformers>=4.45,<4.48"`, `"huggingface-hub>=0.24.0,<1.0"`, `"muq>=0.1.0,<0.2"`.
  - Add `torchvision = [{ index = "pytorch-cu124" }]` under `[tool.uv.sources]`.
  - Update `.env.example` (drop `CLAP_*`, add `MUQ_*` and `GPU_SEQUENTIAL_OFFLOAD_VRAM_GB=12.0`).
  - Install ONLY the non-PyTorch delta (`muq==0.1.0`, `transformers==4.47.1`, `huggingface-hub==0.36.2`, `tokenizers==0.21.4`, `einops`, `easydict`, `nnaudio`, `x-clip`, `torchvision` cu124 matching `torch 2.6.0+cu124`) — verify `torch.__version__` stays `2.6.0+cu124` and `from muq import MuQ, MuQMuLan` imports cleanly!
- [ ] **Step 4: Run tests and Ruff to verify GREEN.**
  Run: `uv run --no-sync --directory backend pytest tests/test_container.py -k "settings or muq" -q; uv run --no-sync --directory backend ruff check src tests scripts`
- [ ] **Step 5: Commit** (`build,config: pin transformers<4.48, add muq, replace CLAP settings`).

---

### Task 2: Pure-Domain Contracts (`Track`, `DJSet`, `SearchFilter`, `StyleStat`, `similarity_math.py`, Interfaces)

**Files:**
- Create: `backend/src/domain/similarity_math.py`
- Modify: `backend/src/domain/entities/track.py` (`muq_mulan_embedded`, `muq_large_embedded`, `muq_embed_source` validated via `require_bool` & `VALID_EMBED_SOURCES`, `is_embedded` invariant)
- Modify: `backend/src/domain/entities/dj_set.py` (`DJSet.embedding_model: Literal["muq_mulan", "clap"] = "muq_mulan"`)
- Modify: `backend/src/domain/entities/search.py` (`SearchFilter.style_filter: str | None = None` + `matches()`)
- Modify: `backend/src/domain/entities/analytics.py` (`StyleStat`, `CatalogAnalytics.{styles, muq_mulan_embedded_count, muq_large_embedded_count, muq_pending_count}`, clean CLAP docstrings `:169,211`)
- Modify: `backend/src/domain/entities/__init__.py` (re-export `StyleStat`)
- Modify: `backend/src/domain/audio_sampling.py` (`LOCAL_SAMPLE_RATE = 24_000` + clean stale `ClapAudioEmbedder` docstring at `:122`)
- Modify: `backend/src/domain/value_objects/audio_features.py:210` (clean CLAP docstring)
- Modify: `backend/src/domain/use_cases/manage_catalog.py:394` (clean CLAP docstring)
- Modify: `backend/src/domain/interfaces/audio_engine.py` (optional non-abstract `offload_to_cpu() -> None` and `close() -> None` defaults on `IAudioEmbedder` & `IStyleEmbedder`)
- Modify: `backend/src/domain/interfaces/repositories.py` (`MuqTrackEmbedding`, keep abstract `find_by_filter` intact, update `resolve_index_candidate_ids` `:405` `local_upgrade_only` skip to check all 3 flags + `muq_embed_source == "local_core"`, update `resolve_active_taste_model()` `:523-525` to `"muq_mulan"`, add `get_fully_embedded_ids` / `get_fully_embedded_local_paths` falling back to `get_embedded_*`, add `get_all_models_pending_ids`, default `find_similar_muq_mulan` to `await self.find_similar(embedding, search_filter)`, add concrete defaults for remaining MuQ/style/pagination methods, `style: str | None = None` on `list_artists_summary`, `style_filter: str | None = None` on `get_track_taste_ranking` `:617` & `find_taste_matches` `:640`, `muq_backfill_only: bool = False` on `preview_index_queue` and `preview_index_queue_artist_tracks`, `engine: Literal["all", "maest", "muq"] = "all"` on `reset_embeddings`, `ColabExportSummary.engine: Literal["muq", "maest", "all", "clap"] = "muq"` `:1321`, `IColabWorkTracker.list_outstanding_track_ids(*, engines=...)` `:1342-1345`)
- Test: `backend/tests/domain/test_similarity_math.py`, `backend/tests/domain/test_track_entities.py`, `backend/tests/domain/test_audio_sampling.py` (update any `48_000` sample-rate assertion), `backend/tests/domain/test_interfaces.py` (update `:564-566` `engines=` & `:652` `"muq_mulan"` assertions), `backend/tests/domain/test_domain_purity.py`

**Interfaces:**
- Produces: `DomainMeans`, `select_domain_mean`, `center_and_normalize`, `dot_unit`, `soft_bpm_bonus`, `MuqTrackEmbedding(track_id, mulan_vector=None, large_vector=None, embed_source="preview", bpm=None, camelot_key=None, genre=None)`, `StyleStat`, `SearchFilter.style_filter`, `Track.muq_*`, `DJSet.embedding_model`.

- [ ] **Step 1: Write failing domain tests** for `DomainMeans` symmetry guard (both domains `>= min_samples` AND both means non-`None`; degenerate `preview_mean=None` → `global_mean`; total short → `None`), `center_and_normalize` zero-norm & dim-mismatch → `None`, `soft_bpm_bonus` (`Δ=0 → 0.05`, `Δ=6 → 0.05/e`, `None`/`NaN`/`Inf` → `0.0`), `Track` MuQ flags/validation & `is_embedded` derivation, `DJSet.embedding_model`, `SearchFilter.style_filter`, `StyleStat`, and `CatalogAnalytics`.
- [ ] **Step 2: Run pytest to verify RED.**
- [ ] **Step 3: Implement all pure-stdlib domain entities, `similarity_math.py`, docstring cleanups, and ABC defaults.**
- [ ] **Step 4: Run `uv run --no-sync --directory backend pytest tests/domain/test_domain_purity.py tests/domain/test_similarity_math.py tests/domain/test_track_entities.py tests/domain/test_interfaces.py -q` and Ruff.**
- [ ] **Step 5: Commit** (`feat(domain): add MuQ contracts, StyleStat, style_filter, and similarity_math`).

---

### Task 3: SQLite `v6 → v7` Migration & LanceDB Multi-Table Vector Store

**Files:**
- Modify: `backend/src/data/datasources/local/sqlite_client.py` (`SCHEMA_USER_VERSION = 7`, `tracks.{muq_mulan_embedded, muq_large_embedded, muq_embed_source}`, `idx_tracks_muq_pending`, guarded `ALTER TABLE dj_sets ADD COLUMN embedding_model TEXT NOT NULL DEFAULT 'clap'`, v7 safe migration preserving `is_embedded=1` for `maest_embedded=1` and nulling `'clap'` `set_passages.embedding`)
- Modify: `backend/src/data/datasources/local/lancedb_client.py` (`MUQ_MULAN_DIMENSION = 512`, `MUQ_LARGE_DIMENSION = 1024`, `MAEST_DIMENSION = 519`, remove `CLAP_DIMENSION`, `_select_pq_sub_vectors(1024) == 64`, `include_embed_source: bool = False` exposed as read-only property `include_embed_source -> bool`, validate non-blank `"embed_source"` on `upsert_many` when `include_embed_source=True`, `SET_VECTOR_SCHEMA` 512d, `DomainMeansSnapshot`, streaming `compute_domain_means(batch_size=2048)`, `fetch_vectors_with_sources(track_ids, batch_size=500)`)
- Modify: `backend/src/data/datasources/local/__init__.py` (remove `CLAP_DIMENSION`, export `MUQ_MULAN_DIMENSION`, `MUQ_LARGE_DIMENSION`, `DomainMeansSnapshot`)
- Test: `backend/tests/data/test_sqlite_client.py`, `backend/tests/data/test_lancedb_client.py`

**Interfaces:**
- Produces: SQLite `v7` schema, `LanceDBClient.compute_domain_means()`, `LanceDBClient.fetch_vectors_with_sources()`, `MUQ_MULAN_DIMENSION`, `MUQ_LARGE_DIMENSION`, `DomainMeansSnapshot`.

- [ ] **Step 1: Write failing tests** covering: `v6 → v7` migration preserving `is_embedded=1` on `maest_embedded=1` rows, nulling `'clap'` `set_passages.embedding` while keeping timestamps/BPM/key/exact IDs/`closest_matches_json`, leaving `colab_exports` `'clap'` rows intact; `_select_pq_sub_vectors(1024) == 64`, `(512) == 32`, `(519) is None`; `include_embed_source=True` rejecting missing/blank `"embed_source"` on `upsert_many`; `compute_domain_means()` streaming + NaN/null/zero-norm skips + `'local_segment'` mapping; and `fetch_vectors_with_sources()`.
- [ ] **Step 2: Run pytest to verify RED.**
- [ ] **Step 3: Implement SQLite `v7` migration and `LanceDBClient` updates.**
- [ ] **Step 4: Run `uv run --no-sync --directory backend pytest tests/data/test_sqlite_client.py tests/data/test_lancedb_client.py -q` and Ruff.**
- [ ] **Step 5: Commit** (`feat(storage): migrate SQLite to v7 and add multi-table MuQ LanceDB support`).

---

### Task 4: Mappers & Data Repositories (`HybridTrackRepository`, `track_analytics_queries.py`, `HybridSetRepository`)

**Files:**
- Modify: `backend/src/data/mappers/track_mapper.py` (map `muq_mulan_embedded`, `muq_large_embedded`, `muq_embed_source`; `track_to_vector_row(track, *, include_embed_source=False, default_embed_source=None)` emits `"embed_source"` ONLY when `include_embed_source=True`)
- Modify: `backend/src/data/mappers/set_mapper.py` (map `dj_sets.embedding_model`, update docstring)
- Modify: `backend/src/data/repositories/track_repository.py`:
  - Exact constructor signature:
    `def __init__(self, sqlite: SQLiteClient, muq_mulan_vectors: LanceDBClient | None = None, blacklist: IBlacklistRepository | None = None, maest_vectors: LanceDBClient | None = None, maest_taste_min_coverage: float = 0.90, *, muq_large_vectors: LanceDBClient | None = None, muq_domain_center_min_samples: int = 16) -> None:`
    with `None` guards on **every** `self._vectors` dereference!
  - `_vector_epoch` + `_muq_mulan_domain_means_cache` + `_muq_large_domain_means_cache` (NOT bumped by `liked_changed` or `_write_heard_flag`; on `set_local_path`/`clear_local_path`/`mark_index_failed`, use `_write_heard_flag`'s guarded in-transaction revision adoption — `before` / `after == before + changed` inside `BEGIN IMMEDIATE` — NEVER `_adopt_or_bump_catalog_revision()`, while preserving `self._invalidate_taste_cache()` on `set_local_path`/`clear_local_path`!).
  - `_track_taste_ranking_cache: TTLCache(maxsize=16, ttl=120.0)` (key includes `engine` + normalized `style_filter`, ordered tuple, cleared in `_invalidate_taste_cache()` AND `_write_heard_flag()` when `changed > 0`), `_styles_cache` cleared in `_invalidate_taste_cache()`.
  - Fix `upsert_many` self-heal (`:568, 634-665`) to key on `muq_mulan_embedded` & `muq_embed_source` (pass `include_embed_source=getattr(self._vectors, "include_embed_source", False)` and `default_embed_source=("local_core" if track.local_path else "preview")`; include `"embed_source"` in rollback `prior_row` only when `include_embed_source` is `True`; NEVER clear `is_embedded`/`embed_source` when `maest_embedded=1`!).
  - Switch `get_by_id()` (`:674-687`) vector fetch check from `row["is_embedded"]` to `row["muq_mulan_embedded"]`.
  - `upsert_muq_many(items)` (LanceDB-first + rollback, `"embed_source"` required, protects `'local_core'` over `'preview'` on both `muq_embed_source` AND `embed_source` via `CASE WHEN embed_source = 'local_core' THEN 'local_core' ELSE COALESCE(?, embed_source) END`, **preserves existing `muq_mulan_embedded`/`muq_large_embedded` flag when corresponding vector is `None`**, sets `is_embedded=1`, resets `index_failures=0`).
  - `upsert_maest_many` (`:1300-1307`) sets `is_embedded = 1` and bumps `_vector_epoch += 1`; `reset_maest_embeddings()` (`:1323-1340`) delegates directly to `await self.reset_embeddings(engine="maest")`.
  - Update taste fallback `embedded_col` (`:2247, 2582, 2964`) to `"maest_embedded" if engine == "maest" else "muq_mulan_embedded"`.
  - Update `local_upgrade_only` (`:881`) to recognize `local_path` tracks missing `'local_core'` in `muq_embed_source` (or missing any model).
  - Add `muq_backfill_only: bool = False` to `_query_scoped_index_candidates` (`:835-986`), plus `get_fully_embedded_ids(..., require_local_core=False, require_maest=True, require_muq_large=True)`, `get_fully_embedded_local_paths(...)`, `get_muq_pending_ids(..., exclude_local_path=False)`, `count_muq_pending(..., exclude_local_path=False)`, `count_muq_mulan_embedded`, `count_muq_large_embedded`, `get_all_models_pending_ids(..., exclude_local_path=True)`, `count_all_models_pending`, `get_muq_mulan_vector_by_id`, `get_muq_large_vector_by_id`, `get_muq_mulan_vectors_by_ids`, `get_muq_large_vectors_by_ids`, `get_maest_vectors_by_ids`, `get_muq_mulan_domain_means`, `get_muq_large_domain_means`, `find_similar_muq_mulan`, `find_similar_muq_large`.
  - `resolve_active_taste_model() -> Literal["maest", "muq_mulan"]`.
  - Shared `_build_filter_where(search_filter)` with nested guarded `json_each` (`tracks.style_tags`) for `find_by_filter_page` + `count_by_filter`.
  - `_find_similar_in_store` (`:1077`) AND `find_taste_matches(approx=True)` (`:2772-2827`): pass `style_filter=clean_style`, include `style_filter` in `needs_post_filter`, raise cap up to `3000` (`RERANK_MAX_CANDIDATES`).
  - `delete_by_ids`, `ensure_vector_index`, `_sync_catalog_revision` cover all 3 stores; `delete_unembedded_by_artist` checks all 3 flags; scoped `reset_embeddings(engine="all"|"maest"|"muq")`; multi-store `repair_missing_audio_features`; `get_embeddings_map` reads `muq_mulan_vectors`.
- Modify: `backend/src/data/repositories/track_analytics_queries.py`:
  - `delete_vectors_by_ids` deletes from all 3 stores AND increments `_vector_epoch`!
  - Update taste fallback `embedded_col` (`:235, 530`) to `"maest_embedded" if engine == "maest" else "muq_mulan_embedded"` and `Literal["maest", "clap"]` (`:864, 946`).
  - Update `local_upgrade_pending_count` (`:1281`).
  - Add `muq_backfill_only: bool = False` to `preview_index_queue` (`:298`) and `preview_index_queue_artist_tracks` (`:416`).
  - `get_top_styles(limit=100)` (`_styles_cache["top_styles"]`, `LIMIT 500`, guarded `json_each`).
  - `CatalogAnalytics` populated with top 30 `styles` + `muq_*` counts.
  - `list_artists_summary(..., style: str | None = None)` post-`GROUP BY` `HAVING MAX(CASE WHEN EXISTS (...) THEN 1 ELSE 0 END) = 1` using unaliased `tracks.style_tags` & `LOWER(TRIM(je.value)) = LOWER(?)`.
- Modify: `backend/src/data/repositories/set_repository.py`: add `embedding_model = excluded.embedding_model` to `_SET_UPSERT_SQL` (`:24-38`); forward `embedding_model=dj_set.embedding_model` in `get_by_id` (`:122-135`) and skip `self._vectors.get_vector(set_id)` when `embedding_model != "muq_mulan"`; refuse `embedding_model != "muq_mulan"` with non-null `dj_set.embedding` OR any non-null `passage.embedding` in `save()`; skip LanceDB delete on legacy `'clap'` sets in `delete()`; skip non-`'muq_mulan'` rows in `find_similar_sets()`.
- Test: `backend/tests/data/{test_track_repository,test_set_repository,test_audit_regressions,test_blacklist_repository,test_cleanup_disposable_proof,test_release_review_regressions,test_staged_review_repository}.py` (update `test_track_repository.py:5325-5636` for the `v7` `is_embedded=1` invariant on `upsert_maest_many`/`reset_maest_embeddings`, plus any call sites whose semantics change under `v7` / `muq_mulan_vectors`).

**Interfaces:**
- Consumes: Task 2 domain contracts, Task 3 SQLite `v7` & `LanceDBClient`.
- Produces: Complete multi-store `HybridTrackRepository` and model-safe `HybridSetRepository`.

- [ ] **Step 1: Write failing repository tests** covering `upsert_many` self-heal NOT wiping `maest_embedded=1` rows, `upsert_muq_many` atomicity + `"embed_source"` + `local_core` protection, `_vector_epoch` NOT bumped on `liked_changed`/`_write_heard_flag`/`mark_index_failed`/`set_local_path` (while `delete_vectors_by_ids` DOES bump `_vector_epoch` and `_write_heard_flag` DOES clear `_track_taste_ranking_cache`!), `_track_taste_ranking_cache` MMR order + `engine` + `style_filter` isolation, malformed JSON1 resilience, `get_top_styles`, `find_by_filter_page` + `count_by_filter`, `approx=True` `style_filter` recall `3000`, `list_artists_summary(style=...)`, taste fallback using `muq_mulan_embedded`, scoped `reset_embeddings("muq")`, `delete_unembedded_by_artist`, multi-store `repair_missing_audio_features`, `muq_backfill_only` preview filtering, and `HybridSetRepository` `'clap'` guards.
- [ ] **Step 2: Run pytest to verify RED.**
- [ ] **Step 3: Implement mappers and repository updates.**
- [ ] **Step 4: Run `uv run --no-sync --directory backend pytest tests/data/test_track_repository.py tests/data/test_set_repository.py tests/data/test_audit_regressions.py tests/data/test_blacklist_repository.py tests/data/test_cleanup_disposable_proof.py tests/data/test_release_review_regressions.py tests/data/test_staged_review_repository.py -q` and Ruff.**
- [ ] **Step 5: Commit** (`feat(data): wire 3-model HybridTrackRepository, guarded styles, and ranking/filter caches`).

---

### Task 5: Local OpenMuQ Embedders, `MaestAudioEmbedder.offload_to_cpu()`, `SetSegmenter` & Delete CLAP

**Files:**
- Create: `backend/src/data/ml/_muq_common.py` (`soxr` fallback strictly for non-24k inputs/tests; no `resample_audio_buffer_24k` helper)
- Create: `backend/src/data/ml/muq_mulan_embedder.py` (with validated mutable `.batch_size: int`, `reset_run_stats()`, `inference_stats()`, `_target_device`/`_offloaded_to_cpu`/`_cpu_fallback_permanent` state machine, `offload_to_cpu()`, `close()`)
- Create: `backend/src/data/ml/muq_large_embedder.py` (with validated mutable `.batch_size: int`, `reset_run_stats()`, `inference_stats()`, `_target_device`/`_offloaded_to_cpu`/`_cpu_fallback_permanent` state machine, `offload_to_cpu()`, `close()`)
- Modify: `backend/src/data/ml/maest_embedder.py` (add `offload_to_cpu()` + `_target_device`/`_offloaded_to_cpu`/`_cpu_fallback_permanent` reload check in `_ensure_loaded()` `:329-388`)
- Modify: `backend/src/data/ml/set_segmenter.py` (`_SEMANTIC_SAMPLE_RATE = 24_000`, docstring cleanup)
- Modify: `backend/src/data/ml/__init__.py` (remove CLAP exports, export `MuqMulanAudioEmbedder`, `MuqLargeAudioEmbedder`, `MaestAudioEmbedder`)
- Delete: `backend/src/data/ml/clap_embedder.py`
- Delete: `backend/tests/data/test_clap_embedder.py`
- Test: `backend/tests/data/test_muq_embedders.py`, `backend/tests/data/test_maest_embedder.py`, `backend/tests/data/test_set_segmenter.py`

**Interfaces:**
- Produces: `MuqMulanAudioEmbedder(IAudioEmbedder)`, `MuqLargeAudioEmbedder(IAudioEmbedder)`, `MaestAudioEmbedder.offload_to_cpu()`.

- [ ] **Step 1: Write failing tests** (mocked `model_loader`, zero network!) covering: `soxr` non-24k fallback, `10s` window slicing + `< 0.5s` micro-tail drop + `< 1.0s` pad + **Uniform Mean** pooling, strict FP32 (no `autocast`), `_attn_implementation` patch, `MuqLargeAudioEmbedder` `last_4` mean, `MuqMulanAudioEmbedder.embed_text` L2 norm, `MuqLargeAudioEmbedder.embed_text` raising `NotImplementedError`, `.batch_size` setter validation, `reset_run_stats()`/`inference_stats()`, OOM halving backoff `8→4→2→1→CPU` / `4→2→1→CPU`, **`offload_to_cpu()` → next `embed_batch()` reloading back to `_target_device` AND permanent OOM CPU fallback NOT reloading back to CUDA** (for all 3 embedders!), `NaN`/`Inf`/zero-norm rejection, and `SetSegmenter` streaming at `24_000 Hz`.
- [ ] **Step 2: Run pytest to verify RED.**
- [ ] **Step 3: Implement Task 5 files and delete `clap_embedder.py` + `test_clap_embedder.py`.**
- [ ] **Step 4: Run `uv run --no-sync --directory backend pytest tests/data/test_muq_embedders.py tests/data/test_maest_embedder.py tests/data/test_set_segmenter.py -q` and Ruff.**
- [ ] **Step 5: Commit** (`feat(ml): add FP32 MuQ-MuLan and MuQ-large embedders, remove ClapAudioEmbedder`).

---

### Task 6: Domain Use Cases (3-Model `DigSimilarTracks`, `VibeSearch`, `AnalyzeDJSet`, `FindSimilarForSet`, `DJSetHelper`, `IndexCatalog`, `ImportLocalLibrary`)

**Files:**
- Modify: `backend/src/domain/use_cases/dig_similar_tracks.py` (`40/30/30 + Domain-Centering + SoftBPM`, **`< 50%` pool MuQ coverage → uniform `maest_01`/`"maest"`; `50%–99%` → hybrids partitioned strictly ahead of `maest`-only fallback tail (never sorted on mixed scales!)**, `ref_mulan_c is None and ref_large_c is None` → `0%` coverage, `picked`-derived 6-way `similarity_model`, `canonical_base_song_key` dedup across all models)
- Modify: `backend/src/domain/use_cases/vibe_search.py` (`find_similar_muq_mulan`)
- Modify: `backend/src/domain/use_cases/analyze_dj_set.py` (`sample_rate=24_000` at `:265`, `find_similar_muq_mulan`, `embedding_model="muq_mulan"`)
- Modify: `backend/src/domain/use_cases/find_similar_for_set.py` (model-tag safety for `'clap'` sets)
- Modify: `backend/src/domain/use_cases/dj_set_helper.py` (`muq_mulan` first + graceful `maest` fallback, never mixing 512d & 519d!)
- Modify: `backend/src/domain/use_cases/index_catalog.py` (`acoustic_embedder`, `sequential_gpu_offload`, update `_CandidateSource` `local_upgrade_only` skip check at `:271-276` to require `muq_mulan_embedded`, `muq_large_embedded` when `acoustic_embedder` present, `maest_embedded` when `style_embedder` present, and `muq_embed_source == "local_core"`, `muq_backfill_only` allowing `track_ids` with `and not self._muq_backfill_only` at `:237` and skipping tracks where `muq_mulan_embedded and muq_large_embedded`, rejecting `reindex=True` with either backfill flag, backlog-gate full pending fetch, `count_muq_mulan_embedded()` in `embedded_total`, decode directly at `sample_rate=24_000` (keeping MAEST centered `30 s` local decode at `16_000 Hz`), start-of-run offload of inactive embedders, retain `24 kHz` buffer until both MuQ embedders finish, single `upsert_muq_many()` + `upsert_maest_many()`, `finally:` offload)
- Modify: `backend/src/domain/use_cases/import_local_library.py` (`acoustic_embedder`, `style_embedder`, `sequential_gpu_offload`, 3-model skip check via `get_fully_embedded_ids`/`get_fully_embedded_local_paths(..., require_local_core=True, require_maest=..., require_muq_large=...)`, decode directly at `sample_rate=24_000`, 3-step persistence: `upsert_many(metadata_tracks)` → `resolve_canonical_ids(...)` → `upsert_muq_many(..., embed_source="local_core")` → `upsert_maest_many(...)`)
- Test: `backend/tests/domain/{test_use_cases,test_vibe_search,test_analyze_dj_set,test_find_similar_for_set,test_dj_set_helper,test_manage_catalog,test_index_catalog,test_import_local_library}.py` (update duck-typed fakes to support `find_similar_muq_mulan`, `upsert_muq_many`, `sample_rate == 24_000`, and `embedding_model="muq_mulan"`)

**Interfaces:**
- Consumes: Tasks 2, 4, 5.
- Produces: Pure-domain 3-model orchestration with zero pre-backfill regressions.

- [ ] **Step 1: Write failing use-case tests** verifying:
  - `DigSimilarTracks`: `40/30/30 + soft_bpm` clamped `<= 1.0`, `< 50%` pool MuQ coverage returning uniform raw `maest_01` / `"maest"`, **`50%–99%` mixed pool partitioning hybrids strictly ahead of `maest`-only fallback tail**, `ref_mulan_c is None and ref_large_c is None` → `0%` coverage, `50/50` fallback, `picked`-derived `similarity_model`, `canonical_base_song_key` dedup across all models, `||v - μ||_2 <= 1e-9` fallback.
  - `VibeSearch` queries `find_similar_muq_mulan`.
  - `AnalyzeDJSet` decodes at `24_000 Hz` & tags `embedding_model="muq_mulan"`.
  - `FindSimilarForSet` returns `()` / raises `SetNotEmbeddedError` on legacy `'clap'` sets.
  - `DJSetHelper` falls back cleanly to `maest` vectors without mixing dimensions.
  - `IndexCatalog` offloads inactive models at start, between embedders, and in `finally:`; retains `24 kHz` buffer across both MuQ models; supports targeted `muq_backfill_only=True, track_ids=[...]` on `maest_embedded=1` rows; respects backlog gate; returns `count_muq_mulan_embedded()`.
  - `ImportLocalLibrary` skips only 3-model-complete `local_core` tracks, runs sequential offload, decodes directly at `24_000 Hz`, and persists brand-new local files in 3 ordered steps (`upsert_many(metadata)` → `resolve_canonical_ids` → `upsert_muq_many` → `upsert_maest_many`).
- [ ] **Step 2: Run pytest to verify RED.**
- [ ] **Step 3: Implement all 7 use-case updates.**
- [ ] **Step 4: Run `uv run --no-sync --directory backend pytest tests/domain/ -q` and Ruff.**
- [ ] **Step 5: Commit** (`feat(domain): upgrade use cases to 3-model OpenMuQ + MAEST stack with safe fallbacks`).

---

### Task 7: Colab Pilot v2 (`digdeeper.colab_multi_result.v2`, `engine ∈ {"muq", "maest", "all"}`, L4 `24 kHz` Single-Decode)

**Files:**
- Modify: `backend/src/data/colab_pilot/results_format.py` (drop CLAP; keep `MAEST_RESULT_FORMAT_VERSION`; add `MULTI_RESULT_FORMAT_VERSION = "digdeeper.colab_multi_result.v2"` with strict per-engine `validate_multi_results` rules)
- Modify: `backend/src/data/colab_pilot/worker.py` (`engine ∈ {"muq", "maest", "all"}` in `_read_upload_metadata`, `_write_results_bundle_zip`, `--engine` choices, and `main()` `:2658` default `"clap"` → `"muq"`; `-i pipe:0 -t 45 ... -ar 24000`; multi-embedder `_embed_batch_multi()` retaining `24 kHz` buffer tuple across `WorkerMuqLargeEmbedder` + `WorkerMuqMulanEmbedder` (+ `WorkerMaestEmbedder` for `"all"`) before freeing in `finally:`; pinned `revision=` + `_attn_implementation = "eager"` in both `WorkerMuq*Embedder` classes; `resample_poly(2, 3)` for MAEST in `"all"`; `soxr_lq` Librosa only in `"all"`; explicit `("muq", "maest", "all")` branches in `_resolve_auto_runtime_tuning` `:74-110`; `_collect_dependency_versions` incl. `muq`, `maest_infer`, `torchaudio`, `soxr`, `huggingface_hub`; compact float16 repr; preserve 5-hop SSRF redirect guard & checkpoints)
- Modify: `backend/src/data/colab_pilot/exporter.py` (per-engine pending `OR` predicates for `"muq"`/`"all"`/`"maest"`, exact `AND` completion predicates in `_load_embedded_ids_readonly`, exclude `local_path` & `source='local'` for `"muq"`/`"all"`, remove pre-loop `engine="clap"` load at `:387` in `export_failed_manifest`, load/cache per `res_engine`, explicitly reject legacy CLAP result payloads, add `MULTI_RESULT_FORMAT_VERSION`, re-check `local_path` & `source != 'local'`)
- Modify: `backend/src/data/colab_pilot/bundle.py` (split `_normalize_engine()` vs `_normalize_stored_engine()` across all ledger read paths `:345, 376, 684, 717, 741, 791, 1053`; keep `UploadBundleResult.engine: ColabEngine = "muq"` `:161` & `BundleImportReport.engine: ColabEngine = "muq"` `:222`, and make BOTH `_LedgerManifestEntry.engine: StoredColabEngine | None = None` `:172` AND `_ExportGroupInfo.engine: StoredColabEngine | None = None` `:181`; pass `engine=None` explicitly in `_parse_upload_manifests` raw `.jsonl` branch `:1451-1461`; update `_save_manifest_ledger` `:412` to `export_group.engine if (export_group is not None and export_group.engine is not None) else "muq"`; read `obj.get("engine")` on single-JSON path `:1534`; in `_prepare_and_validate_bundle_sync` `:1709-1725`, set `expected_engine = export_group.engine` ONLY when `export_group is not None and export_group.engine is not None` else fall through to `index_engine` then `payloads[0]` (`MAEST_RESULT_FORMAT_VERSION` → `"maest"`, `MULTI_RESULT_FORMAT_VERSION` → `_normalize_engine(payloads[0].get("engine"))`, else `ValueError` rejecting legacy CLAP), and reject `expected_engine == "clap"`; call `get_all_models_pending_ids` for `engine="all"` in `export_upload_bundle_from_repo`; add optional `engine: StoredColabEngine | None = None` on `_LedgerManifestEntry` and guard `db_export_group.engine if db_export_group is not None else None` at `:1853`; replace binary `is_maest` across `:1895-2265` with explicit 3-way `"maest"`/`"muq"`/`"all"` branches, chunking unique `track_ids` by `batch_size` for `engine="all"` imports and counting unique committed IDs; update `list_outstanding_track_ids(engines=...)` for `"all"` overlap; per-engine candidate queries & import guards protecting `muq_embed_source == "local_core"`; validate BOTH `format_version` AND `engine`; per-engine `total_embedded`/`remaining`/`export_remaining`)
- Modify: `backend/src/data/colab_pilot/importer.py` (wire `muq_mulan_vectors`, `muq_large_vectors`, `maest_vectors` explicitly — never default `track_vectors`!; per-model `local_core` protection)
- Modify: `backend/src/data/colab_pilot/search_verify.py` (probe/verify each of `(maest_vectors/519, muq_mulan_vectors/512, muq_large_vectors/1024)` only if present on disk, requiring `>= 1` active table, against matching SQLite flag instead of `is_embedded = 1` & hardcoded `512`)
- Modify: `backend/src/data/colab_pilot/benchmark.py` (detect bundle engine, validate with `validate_maest_results`/`validate_multi_results` dropping removed `validate_results_payload`, open all 3 LanceDB handles, per-engine pending/embedded SQLite flags at `:140,160,374`, pass matching `maest_backfill_only`/`muq_backfill_only` to `index_catalog.execute()`, drop `clap_batch_size`)
- Modify: `backend/src/data/colab_pilot/notebook_builder.py` (**use `importlib.metadata.version()`** to force-pin `transformers==4.47.1`, `"huggingface-hub>=0.24.0,<1.0"`, `muq==0.1.0`, `soxr`, `maest-infer==0.2.0` before importing `transformers`, keeping Colab CUDA `torch`/`torchvision` intact; update markdown intro at `:48`; rename `CLAP_BATCH_SIZE` → `GPU_BATCH_SIZE`, keep `'auto'` strictly in Colab notebook)
- Regenerate: `notebooks/digdeeper_colab_index_pilot.ipynb` (via `write_colab_notebook()`)
- Test: `backend/tests/data/test_colab_pilot.py` (update `:3017,3233` `engines=` contract), `backend/tests/presentation/test_cli_pilot.py`

**Interfaces:**
- Consumes: Tasks 2–4, 5 invariants.
- Produces: `validate_multi_results()`, `ColabEngine`, `StoredColabEngine`, `_normalize_stored_engine()`, `list_outstanding_track_ids(engines=...)`, synced `notebooks/digdeeper_colab_index_pilot.ipynb`.

- [ ] **Step 1: Write/update failing Colab tests** for `MULTI_RESULT_FORMAT_VERSION` per-engine validation (reject `"all"` missing `maest_embedding`, reject `"muq"` carrying `maest_embedding`, reject legacy CLAP result imports), raw single-`.jsonl` upload + MAEST/`"all"` imports (`_ExportGroupInfo.engine=None` inferring from `payloads[0]`), `engine="muq"`/`"all"` exporting `maest_embedded=1` preview rows while excluding `local_path` tracks (incl. in `export_failed_manifest`), `muq_embed_source == "local_core"` import downgrade guard, historical `'clap'` `colab_exports` readability via `_normalize_stored_engine()`, `db_manifests` preserving `engine`, `list_outstanding_track_ids(engines=("muq", "all"))` catching active `'all'` exports, `worker.py` `-t 45` after `-i pipe:0` on real M4A bytes, `importlib.metadata.version()` `transformers==4.47.1` pin in regenerated notebook, notebook byte-sync, `search_verify.py` multi-dim checks, and `benchmark.py` per-engine queries.
- [ ] **Step 2: Run pytest to verify RED.**
- [ ] **Step 3: Implement Colab Pilot v2 updates and regenerate `notebooks/digdeeper_colab_index_pilot.ipynb`.**
- [ ] **Step 4: Run `uv run --no-sync --directory backend pytest tests/data/test_colab_pilot.py tests/presentation/test_cli_pilot.py -q` and Ruff.**
- [ ] **Step 5: Commit** (`feat(colab): add v2 multi-model L4 worker for muq/maest/all and remove CLAP`).

---

### Task 8: Container Wiring, FastAPI Routes, `JobManager`, CLI, `api_fakes.py` & OpenAPI/TS Client

**Files:**
- Modify: `backend/src/container.py` (wire 3 LanceDB handles + `set_muq_mulan_vectors` + 3 embedders + **lazy lightweight `sequential_gpu_offload`** via `torch.cuda.is_available()`/`get_device_properties(0).total_memory` returning `False` on CPU-only hosts or threshold `== 0.0` without calling `HardwareProbe.probe()` + **`gpu_lock: asyncio.Lock`** + `_LockedIndexCatalogProxy(index_catalog, self.gpu_lock)` passed ONLY to `FetchCatalogMetadata` and `FetchArtistTracks` leaving `container.index_catalog` unwrapped + `AnalyzeDJSet` `embed_batch_size` at `:798-802` + `open_track_repository()` opening active tables instead of hardcoded `track_vectors` + `pilot_import_results` `engine: Literal["muq", "maest", "all"] | None = None` connecting all 3 handles + `pilot_export_upload_bundle` default `"muq"` + `close()`)
- Modify: `backend/src/presentation/api/app.py:4` (docstring)
- Modify: `backend/src/presentation/api/local_reindex.py` (hold `container.gpu_lock` strictly in presentation layer across `index_catalog.execute(...)` when wired — never double-acquire inside use cases!)
- Modify: `backend/src/presentation/api/job_schemas.py` (`muq_backfill_only`, **coerce `""` / `"auto"` → `None`**, integer GPU batch size)
- Modify: `backend/src/presentation/api/job_manager.py` (remove `clap_embedder`/`clap_batch_size`, integer `_TURBO_WINDOW_BATCH_SIZE`, inspect `self._index_factory` signature for `acoustic_embedder`/`style_embedder`/`sequential_gpu_offload`, hold `container.gpu_lock` across `_run_index`/`_run_import_local`/`_run_analyze_set`/`_run_download_tracks` auto-reindex, `muq_backfill_only` sizing & mutual-exclusion guards incl. **`reindex=True`**, connect all 3 LanceDB handles in `_run_import_colab`)
- Modify: `backend/src/presentation/api/schemas.py` (`TrackDTO` & `track_payload` MuQ fields, `_IndexQueueScopeFields.muq_backfill_only`, **`SetSummaryDTO` / `set_summary_payload` `embedding_model`**, `StyleStatDTO`, `StylesResponse`, `CatalogAnalyticsDTO` & `catalog_analytics_payload` safe `getattr`, `CapabilitiesResponse`, `PilotStatusResponse` incl. `muq_pending`, **`muq_colab_pending`**, `all_pending`, `PilotExportSummaryDTO` with `StoredColabEngine`, `DigResponse` 6-way union default `"maest"`, `TasteRankingResponse` pagination & `active_taste_model: Literal["maest", "muq_mulan"]`, `FilterCatalogResponse` pagination, `VibeSearchRequest.style`)
- Modify: `backend/src/presentation/api/routes/catalog.py` (all Dig Overhaul endpoints + whitespace `style` stripping + `422` on `approx=True & offset > 0` + **`409` on `container.gpu_lock.locked()` for `POST /api/vibe-search` when `sequential_gpu_offload` is `True`** + `engine` Query param on `reset-embeddings` calling `reset_embeddings(engine=engine)` & `list_outstanding_track_ids(engines=...)` + `muq_backfill_only` & `reindex=True` guards on `index-preview*` `:1486,1534` + default `similarity_model="maest"` at `:348` + docstrings `:222,822`)
- Modify: `backend/src/presentation/api/routes/pilot.py` (`muq_pending`, `muq_colab_pending`, `all_pending` status counts, `engine: Literal["muq", "maest", "all"] = Query("muq")`, `X-Pilot-Engine`, explicit `StoredColabEngine` at `:395`)
- Modify: `backend/src/presentation/cli/{commands,pipeline_commands,pilot_commands}.py` (`--muq-backfill`, coerce `--batch-size auto` → `None`, mutual-exclusion guards incl. `--reindex`, `--engine all|maest|muq` on `reset-embeddings` with engine-specific count & overlap check, `dig pilot export --engine muq|maest|all` default `"muq"`, `dig pilot export-batches --engine` default `"muq"`, `dig purge-legacy-clap-vectors [--apply]`, replace all CLAP copy)
- Modify: `backend/scripts/bench_index_pipeline.py` (update `:198, 620`; use `getattr(container.settings, "muq_mulan_batch_size", getattr(container.settings, "clap_batch_size", None))` in `_CHILD_RUNNER` `:487`; leave historical `37eb138` baseline env `CLAP_BATCH_SIZE` at `:602` intact)
- Modify: `backend/tests/presentation/api_fakes.py` (`:275,321,474,520`: honor `maest_backfill_only`, `muq_backfill_only`, and `style_filter`/`style`; accept `engine` on `reset_embeddings(engine=...)`; implement `resolve_active_taste_model`/`get_top_styles`/`find_by_filter_page`/`count_by_filter`/MuQ defaults; `list_outstanding_track_ids(engines=...)`; replace `FakeClapEmbedder` with `FakeMuqMulanEmbedder`/`FakeMuqLargeEmbedder`; update `make_container()` with `gpu_lock`)
- Modify: `backend/tests/presentation/{test_api_routes,test_cli_commands,test_job_manager,test_cli_repair}.py` (update `test_api_routes.py:3360-3363, 3388-3393`, `test_cli_commands.py:89, 524-527`, `test_job_manager.py:163, 191, 217, 870, 877`, and **`test_cli_repair.py:102,364`** removing default `track_vectors` open & updating `open_track_repository` mock), `backend/tests/test_container.py`
- Regenerate: `frontend/src/api/schema.d.ts` (via `export_openapi.py -o tmp_openapi.json` → `openapi-typescript` → delete `tmp_openapi.json`)
- Modify: `frontend/src/types/apiTypes.ts` (derive `DigResponse` & `FilterCatalogResponse` from `Schemas[...]`, add `StyleStat`, `StylesResponse`, MuQ fields), `frontend/src/api/client.ts` (`api.styles(limit)`, `resetEmbeddings(confirm, engine?)`, strict `X-Pilot-Engine` parsing without silent `"clap"` coercion)

**Interfaces:**
- Consumes: Tasks 1–7.
- Produces: Complete backend REST/SSE/CLI surface + regenerated OpenAPI TypeScript client.

- [ ] **Step 1: Write/update failing API, CLI, JobManager, and Container tests** (incl. `409` on busy-GPU `vibe-search`, `reset-embeddings?engine=muq` blocked by active `engine='all'` export, `LocalReindexWorker` 3-model `local_core` test, `muq_backfill_only` preview filtering, `422` on `approx=True & offset > 0`, whitespace `style="   "`, `open_track_repository` after `track_vectors` absent, and `apiClient.test.ts` `X-Pilot-Engine` header test).
- [ ] **Step 2: Run pytest to verify RED.**
- [ ] **Step 3: Implement Container, API, JobManager, CLI, `bench_index_pipeline.py`, `api_fakes.py`, and regenerate OpenAPI / TS client (delete `tmp_openapi.json`).**
- [ ] **Step 4: Run `uv run --no-sync --directory backend pytest tests/test_container.py tests/presentation/ -m "not browser" -q`, Ruff, and `npm --prefix frontend run typecheck`.**
- [ ] **Step 5: Commit** (`feat(api,cli): wire 3-model OpenMuQ+MAEST stack, Dig overhaul routes, and regen OpenAPI`).

---

### Task 9: Frontend Settings (`v3` + 3-Model Capabilities), Pipeline/Colab UI, `TrackRow` Variants & `PaginationBar`

**Files:**
- Modify: `frontend/src/stores/settingsHelpers.ts` (`SETTINGS_STORE_VERSION = 3`, register `digPageSize` & `digViewStyle` in `SettingsFieldSchemas`, `DEFAULT_SETTINGS`, `RawSettingsObjectSchema`; keep `migrateSettings(persisted, version) === persisted` when `version >= 2`!)
- Modify: `frontend/src/stores/settingsStore.ts` (re-export constants & types)
- Modify: `frontend/src/views/Settings.tsx` (`05 / APPEARANCE`: `Dig page size` + `Dig view style`; `07 / ENGINE & PROVIDERS`: read-only rows for `Discogs-MAEST`, `MuQ-large`, `MuQ-MuLan`, coverage gate, Last.fm)
- Modify: `frontend/src/views/pipelineParams.ts` (**replace `"auto"` default/parser/`TURBO_DEFAULTS`/`"AUTO WINDOWS"`/`"Auto GPU"`/`"embed with CLAP"` at `:28,56-60,80,381,385,417-435,547-568`** with `default_: ""`, `TURBO_DEFAULTS.batch_size: "8"`, `"GPU batch size"`, `"muq-backfill"` preset setting `reindex: false`, `maest_backfill_only: false`, `muq_backfill_only: true` and all other presets setting `muq_backfill_only: false`)
- Modify: `frontend/src/views/Pipeline.tsx` (default `pilotEngine="muq"`, `clearBackfill` clears BOTH backfill flags & dirty keys on `artists`/`liked_only`/`prioritize_liked`/`local_upgrade_only`/`reindex`, pass `muqPendingCount` to `PipelineFunnelTabs` / `IndexAudioStage`)
- Modify: `frontend/src/components/pipeline/PipelineFunnelTabs.tsx` (surface `muqPendingCount` cleanly in Stage 3)
- Modify: `frontend/src/components/pipeline/IndexAudioStage.tsx` (`Backfill MuQ Audio (N)` next to `Backfill Discogs Styles (N)`, **`id="pipeline-gpu-batch"`, `"GPU batch size"`, `placeholder="default (8 / 4) or positive int"`**, 3-way Colab selector `MuQ (L4)` / `Discogs-MAEST` / `All 3 Models` with `whitespace-nowrap px-2 text-[10px]` inside `overflow-x-auto` `.seg`, bind `MuQ (L4)` Step 1 badge & `colabExportDisabled` to **`pilotStatus.muq_colab_pending`** (`18,046`), L4/T4 `24 kHz` Step 1 chips, per-model Step 3 counts incl. `all_pending`, `"MUQ"`/`"MAEST"`/`"ALL"`/`"CLAP"` badges)
- Modify: `frontend/src/components/pipeline/IndexQueuePreviewPanel.tsx` (`showEmbeddedPill` includes `muq_backfill_only`; `LocalBadge` at `:995-999` reads `track.muq_embed_source ?? track.embed_source`)
- Modify: `frontend/src/components/ArtistPreviewModal.tsx` (add MuQ fields to stub `Track`)
- Modify: `frontend/src/components/ui.tsx` (`LocalBadge` at `:277-315, 650-653, 664` reads `track.muq_embed_source ?? track.embed_source`; `TrackRow` `variant?: "row" | "compact" | "grid"` with `styleTags` extracted OUTSIDE play `<button>` across all 3 variants + `min-w-0` in `compact`/`grid` + reusable `PaginationBar`)
- Test: `frontend/tests/{settingsStore,clipboardAndSettings,pipelineParams,apiClient}.test.ts` (update `pipelineParams.test.ts:56` for blank/int default instead of `"auto"`), `frontend/tests/pipelineView.test.tsx` (update `:138,443,1050-1065,1347-1389` for `engine=muq`, `GPU batch size`, blank/int placeholder), plus update `TrackDTO` fixture stubs across `builderView`, `dialogsDndAndShortcuts`, `digView`, `downloadResultState`, `indexQueuePreviewPanel`, `libraryView`, `likesStore`, `mobileUx`, `playerStoreAndDock`, `querySync`, `trackContextMenuAndSelection`, `dashboardAndMixFixes`.

- [ ] **Step 1: Write/update failing Vitest tests** for `v2 → v3` defaults (strict `migrateSettings(current, 2) === current` + `parseSettingsPatch` keeping new fields), `Settings` `05` & `07`, `Pipeline` `Backfill MuQ Audio` + `clearBackfill` across all 5 conflict flags + 3-way Colab toggle + `muq_colab_pending` Step 1 binding + legacy `"CLAP"` badge, `LocalBadge` `muq_embed_source ?? embed_source`, `TrackRow` 3 variants + non-nested clickable `style_tags` pills (assert zero `button button`, click stops play propagation, `min-w-0` on `compact`/`grid`), `PaginationBar`, and `apiClient.test.ts` `X-Pilot-Engine`.
- [ ] **Step 2: Run Vitest to verify RED.**
- [ ] **Step 3: Implement all Task 9 frontend updates and fixture updates.**
- [ ] **Step 4: Run `npm --prefix frontend test; npm --prefix frontend run lint; npm --prefix frontend run typecheck`.**
- [ ] **Step 5: Commit** (`feat(ui): add 3-model Pipeline/Settings UI, TrackRow variants, clickable style pills, and PaginationBar`).

---

### Task 10: Frontend `Dig.tsx`, `Dashboard.tsx`, `Library.tsx`, `Mix.tsx` & `App.tsx` Integration

**Files:**
- Modify: `frontend/src/App.tsx` (add `["styles"]` AND `["capabilities"]` to `CATALOG_INVALIDATION_KEYS`)
- Modify: `frontend/src/views/Dig.tsx` (6-way `ActiveModelPill` with zero `"clap"`, `MuQ-MuLan` Vibe copy, **retryable HTTP `409` notice when GPU is busy**, `FOR YOU` & `VIBE & CATALOG` `digPageSize` + `<PaginationBar />` for `FOR YOU` and Catalog Filter ONLY (not Vibe Search!) + CSS Grid outside `VirtualList` in `"grid"` mode + `estimateSize={42}` in `"compact"` + `STYLE (MAEST)` `<select>` + top-14 quick-style chips (`flex-wrap`/`overflow-x-auto`) + `MATCH A TRACK` `STYLE (MAEST)` + `style` on both `SubmittedVibeRequest` branches + `urlFilterKey` re-hydration while mounted + `RESET` removing URL params + React 19 handler/key-scoped page resets)
- Modify: `frontend/src/views/Dashboard.tsx` (`TopStyles` checking `(analytics?.styles?.length ?? 0) > 0`, falling back to `TOP GENRES` without routing fallback genres to `?style=...`, widened label col `w-[104px] sm:w-[132px]`)
- Modify: `frontend/src/views/Library.tsx` (`ArtistsHub` preferring `api.styles(200)` only when `styles.length > 0`, passing `genre: undefined` into `BULK CLEANUP` when `ALL STYLES` is active!)
- Modify: `frontend/src/views/Mix.tsx` (legacy `"CLAP"` badge / re-analyze banner when `embedding_model === "clap"`)
- Test: `frontend/tests/{digView,dashboardAndMixFixes,libraryView,querySync}.test.tsx` (update `querySync.test.tsx:194` `active_taste_model: "muq_mulan"` and `digView.test.tsx:387,423` model pill assertions; add `Mix.tsx` legacy `'clap'` badge test in `dashboardAndMixFixes.test.tsx`)

- [ ] **Step 1: Write/update failing Vitest tests** for all 6 `ActiveModelPill` labels (zero `"clap"`), `FOR YOU` pagination & CSS Grid outside `VirtualList`, `VIBE & CATALOG` pagination (hidden for Vibe Search!) + quick-style chips + `?mode=vibe&style=Psy-Trance` re-hydration while mounted + `RESET` clearing URL params, `Dashboard` `TOP STYLES` (testing BOTH `styles: undefined` AND `styles: []` fallback!), `Library` `ALL STYLES` clearing `genre` passed to `BULK CLEANUP`, and `Mix` legacy `"CLAP"` badge / re-analyze banner.
- [ ] **Step 2: Run Vitest to verify RED.**
- [ ] **Step 3: Implement `App.tsx`, `Dig.tsx`, `Dashboard.tsx`, `Library.tsx`, and `Mix.tsx`.**
- [ ] **Step 4: Run `npm --prefix frontend test; npm --prefix frontend run lint; npm --prefix frontend run typecheck; npm --prefix frontend run build`.**
- [ ] **Step 5: Commit** (`feat(ui): wire 3-model Dig pills, paginated For You/Vibe, and clickable Discogs styles`).

---

### Task 11: Playwright Desktop & Mobile E2E, Screenshot Inspection, Gate 4 & Gate 5 Docs Sync

**Files:**
- Modify: `backend/tests/presentation/test_library_pagination_races.py` (update `test_discogs_maest_ui_desktop_and_mobile_e2e` selectors for 3-model stack, populate `styles` & `muq_*` fixtures, save screenshots to `REPOSITORY_ROOT / "tmp"` or `DIGDEEPER_CAPTURE_SCREENSHOT_DIR` — NOT hardcoded brain path!, add E2E checks for `Dashboard` `TOP STYLES` → `/dig?mode=vibe&style=...`, `Dig → FOR YOU` `Grid`/`Compact`/`Row` + Page 2, `Dig → MATCH A TRACK` `MAEST + MuQ + MuLan`, `Pipeline` `Backfill MuQ Audio` + 3-way Colab toggle, and `Settings` `05 / APPEARANCE` + `07 / ENGINE & PROVIDERS`)
- Docs: `AGENTS.md`, `CODEBASE_CONTEXT.md`, `docs/README.md`, `docs/features/streaming-index-pipeline.md`, `docs/features/database-and-performance.md`, `docs/features/colab-pilot.md`, `docs/features/dj-workflow-and-frontend.md`, mark `- [x]` checkboxes in this plan, update spec status to `Implemented`.

- [ ] **Step 1: Update & run Playwright Chromium E2E test**, capturing `1440×900` desktop & `390×844` mobile screenshots.
- [ ] **Step 2: Inspect screenshots with `read_file`** verifying crisp Octave Editorial layout & zero horizontal overflow at `390×844`.
- [ ] **Step 3: Sync all Gate 5 docs** accurately to verified code, schemas, endpoints, CLI flags, env keys, and test counts.
- [ ] **Step 4: Run full Gate 4 verification:**
  - `uv run --no-sync --directory backend pytest tests/domain/test_domain_purity.py -q`
  - `uv run --no-sync --directory backend pytest -m "not browser" -q`
  - `uv run --no-sync --directory backend ruff check src tests scripts`
  - `npm --prefix frontend run lint`
  - `npm --prefix frontend run typecheck`
  - `npm --prefix frontend test`
  - `npm --prefix frontend run build`
  - `uv run --no-sync --directory backend pytest -m browser -q`
- [ ] **Step 5: Commit** (`test(e2e),docs: verify 3-model OpenMuQ+MAEST Dig overhaul and sync docs`).
