# Discogs-MAEST 519-Style Engine & Online Similar-Artist Discovery — Plan & Spec Audit

- **Spec:** `docs/superpowers/specs/2026-12-27-discogs-maest-and-online-discovery-design.md`
- **Plan:** `docs/superpowers/plans/2026-12-27-discogs-maest-and-online-discovery.md`
- **Auditor:** Zero-context `research` subagent (`ab2aa5a7-147b-4d2e-bfc5-99c83d628b0d`, `Model: pro`)

## Round 1 — `CHANGES_REQUIRED` (5 Critical / 10 Major / 7 Minor)

### Critical Resolved
- **C1 (`519`-dim LanceDB `IvfPq` divisor crash):** `519 = 3 × 173`, `519 % 32 == 7`. **Fixed:** Dynamic `num_sub_vectors` divisor / `IvfFlat` fallback in `LanceDBClient._run_index_maintenance` + real 519d index test in Task 3.
- **C2 (Partial `maest_vectors` coverage collapse & `512 vs 519` crashes):** **Fixed:** Explicit `MAEST_TASTE_MIN_COVERAGE = 0.90` gate, per-call `(engine, vec_store)` routing across both `track_repository.py` and `track_analytics_queries.py`, `engine` in all 3 taste cache keys, `maest_vectors` refresh/maintenance in `_sync_catalog_revision` & `ensure_vector_index`, and race-free `resolve_active_taste_model()`.
- **C3 (`colab_pilot/bundle.py` & `colab_exports` CLAP assumptions):** **Fixed:** Added `colab_exports.engine` (`SQLite v6`), `list_outstanding_track_ids(engine=...)` isolation, `engine` manifest/result cross-check, `maest_embedded=0` selection, `upsert_maest_many` commit, and `count_maest_pending()` remaining report.
- **C4 (`delete_vectors_by_ids` orphan leak on bulk cleanup):** **Fixed:** Added dual delete in `track_analytics_queries.py:132` alongside `track_repository.py:1825`.
- **C5 (Sync signatures & wrong `bpm` type):** **Fixed:** All repository methods declared `async def`; replaced raw 6-tuple with frozen `MaestTrackEmbedding` dataclass (`bpm: float | None = None`); specified exact `async def list_related_artists_detailed(...) -> Sequence[RelatedArtistCandidate]` signature.

### Major Resolved
- **M1:** Explicit `maest_buf` from `_decode_track_audio` (no spliced Franken-clip on zone-0 failure), dedicated backfill `_CandidateSource`, skip `ProcessPoolExecutor` in backfill, canonical ID mapping, and keep CLAP committed if MAEST fails.
- **M2:** Forward `style_embedder` in `JobManager._run_index` `self._index_factory(**factory_kwargs)`, size `job.total` from `count_maest_pending()`, and add `maest_backfill_only` to `IndexQueuePreviewRequest`.
- **M3:** Added `track_repository.py` explicitly to Task 3 listing all 5 taste methods.
- **M4:** Added `created_at` to `_select_taste_seeds` SELECT and `LikedArtistSeedCandidate` dataclass for deterministic `cap_liked_artist_seed_tracks`.
- **M5:** Added `test_build_seed_list.py:412-421` and `test_use_cases.py:141-151` `FakeLLM` updates to Task 5 (and only pass `reference_artists` when non-empty).
- **M6:** Added `notebooks/digdeeper_colab_index_pilot.ipynb` regeneration, `exporter.py`, `importer.py`, `pilot_commands.py` (fixed from `pipeline_commands.py`), `PilotStatusResponse.{maest_pending, maest_embedded}`, and `X-Pilot-Engine`.
- **M7:** Specified `batches_index.json["engine"]`, skipping Librosa `analyze_pcm` in MAEST Colab worker, pinned `EXPECTED_MAEST_MODEL_SHA256`, and verified from PyPI/import that `maest-infer==0.2.0` **does** require `torchaudio>=2.0` (pinned to `pytorch-cu124` in `[tool.uv.sources]`).
- **M8:** Isolated `ProviderError` / `ProviderRateLimitError` / `ProviderNotFoundError` per provider inside `CompositeSimilarArtistDiscovery`, reused `AsyncTokenBucket`, documented cold-cache MusicBrainz latency, and mandated `api_key` redaction in `LastFmSimilarProvider`.
- **M9:** Added `frontend/src/components/pipeline/AddMusicStage.tsx:463` (`"300"` -> `"0"`) to Task 8.
- **M10:** Listed `test_sqlite_client.py` `user_version == 5` assertions in Task 3, pinned `GET /api/stats/capabilities` for `lastfm_configured`, and explicitly documented `ImportLocalLibrary` stays CLAP-only (deferring to backfill) while `LocalReindexWorker` auto-includes MAEST.

### Minor Resolved
- `DigSimilarTracks` checks MAEST before `reference.embedding is None`; defensive `_row_field` + safe JSON parsing in `track_mapper.py`; injectable `clock` & UTC ISO parsing on `SQLiteArtistMbidCacheRepository`; provenance note for persisted seeds.

## Round 2 — `CHANGES_REQUIRED` (0 Critical / 2 Major / 3 Minor)
All Round 1 `C1–C5` and `M1–M10` verified closed. Two remaining wiring gaps patched immediately:
- **R2-M1:** Added `engine: Literal["clap", "maest"] | None = None` to `IColabWorkTracker.list_outstanding_track_ids` (Task 1) and updated `routes/catalog.py:388`, `pipeline_commands.py:419`, and `api_fakes.py` (Task 7) to pass `engine="clap"` on CLAP `reset_embeddings`.
- **R2-M2:** Added `maest_backfill_only: bool = False` to `ITrackAnalyticsStore.{preview_index_queue, preview_index_queue_artist_tracks}` (Task 1), `_query_scoped_index_candidates` / `track_analytics_queries.py` (Task 3), and `_IndexQueueScopeFields` + routes + `api_fakes.py` (Task 7).
- **Minors:** Fixed `resolve_active_taste_model()` numerator to `COUNT(*) WHERE is_embedded = 1 AND maest_embedded = 1`; added `PilotExportSummaryDTO.engine`; documented `IndexResult.embedded_total` returning `count_maest_embedded()` in backfill mode.

## Round 3 — `APPROVED` (`0 Critical / 0 Major / 3 housekeeping notes`)
All Round 1 (`C1–C5`, `M1–M10`) and Round 2 (`R2-M1`, `R2-M2`, plus 3 Minor notes) verified closed across Spec and Plan.
- Housekeeping notes: updated Spec §6 line to reference `_IndexQueueScopeFields`, updated Spec status line to `Auditor-approved (Round 3 APPROVED) — pending user approval`, and noted during Task 7 to serialize `"engine": e.engine` in `routes/pilot.py` `pilot_list_exports`.
