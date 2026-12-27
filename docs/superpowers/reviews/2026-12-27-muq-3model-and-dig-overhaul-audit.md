# Dual Principal Audit Log: Unified 3-Model OpenMuQ + Discogs-MAEST & Dig Overhaul

**Spec:** [2026-12-27-muq-3model-and-dig-overhaul-design.md](../specs/2026-12-27-muq-3model-and-dig-overhaul-design.md)
**Plan:** [2026-12-27-muq-3model-and-dig-overhaul.md](../plans/2026-12-27-muq-3model-and-dig-overhaul.md)
**Auditors (independent, zero-context, `pro` model):**
- **Reviewer 1 (DB, Vectors, ML & Domain):** `dcc5d58a-484d-4674-8a0c-0bd22ccf7efe`
- **Reviewer 2 (Colab, API, CLI, Frontend & Regressions):** `e89234eb-1019-4dce-8daf-dfe5fda9ee18`

---

## Summary Matrix

| Round | Reviewer 1 (DB / Vectors / ML / Domain) | Reviewer 2 (Colab / API / CLI / Frontend) |
|---|---|---|
| **Round 1** | `CHANGES_REQUESTED` (2 Critical · 6 High · 7 Medium · 1 Low) | `CHANGES_REQUESTED` (6 Critical · 9 High · 7 Medium · 6 Low) |
| **Round 2 (Cross-Review)** | `CHANGES_REQUESTED` (0 Critical · 1 High · 1 Medium · 3 Low) | `CHANGES_REQUESTED` (0 Critical · 4 High · 3 Medium · 1 Low) |
| **Round 3 (Final Sign-Off)** | **`APPROVED`** (0 Critical · 0 High · 0 Medium · 2 non-blocking notes) | **`APPROVED`** (0 Critical · 0 High · 0 Medium · 3 non-blocking nits) |
| **Round 4 (Final Deep Audit — single auditor `f52a099e`)** | **`APPROVED`** (initial `CHANGES_REQUESTED` 4C/6H/6M/1L + re-verify `R4-NEW-1` 1M/2L → all resolved; final **0C · 0H · 0M · 0L**) | — |

---

## Round 1 — Independent Adversarial Audits (Rev 1 → Rev 2)

### Reviewer 1 Key Findings (Resolved in Rev 2)
- **C1:** Conflation of `is_embedded = 1` (kept on `18,227` `maest_embedded=1` rows in `v7`) with `muq_mulan_embedded = 0` broke `upsert_many` self-heal (`track_repository.py:568, 634-665`), `get_by_id()`, Colab `muq`/`all` exports, `ImportLocalLibrary` skip logic, `local_upgrade_only`, `local_upgrade_pending_count`, and targeted `muq_backfill_only`. → Separated strictly onto `muq_mulan_embedded` / `muq_large_embedded` / `muq_embed_source` everywhere; LanceDB `"embed_source"` required & stored in rollback `prior_row` dicts.
- **C2:** Tightening `_normalize_engine()` crashed `GET /api/pilot/exports` on 3 historical discarded `'clap'` rows; `list_outstanding_track_ids(engine=...)` missed overlapping active `engine='all'` exports. → Split `_normalize_engine()` vs `_normalize_stored_engine()` and widened `list_outstanding_track_ids(engines=...)`.
- **H1:** Pinned exact `HybridTrackRepository.__init__` signature preserving 69 positional test call sites + `None` guards on `self._vectors` + added 7 missing test files.
- **H2:** Aligned integer `.batch_size` / `reset_run_stats()` / `inference_stats()` across MuQ embedders, `JobManager`, `job_schemas.py`, `pipeline_commands.py`, and `container.py:798-802`.
- **H3:** Added start-of-run offload in backfill modes, `container.gpu_lock`, and HTTP `409` on concurrent `POST /api/vibe-search` under 6 GB VRAM.
- **H4:** Switched all 5 taste-fallback `embedded_col` sites (`track_repository.py:2247,2582,2964`, `track_analytics_queries.py:235,530`) to `"muq_mulan_embedded"`.
- **H5:** Added `muq_backfill_only: bool = False` across `ITrackAnalyticsStore`, `_query_scoped_index_candidates`, and `preview_index_queue*`.
- **H6:** Replaced `importlib.import_module` in Colab Step 2 with `importlib.metadata.version()` force-pinning `transformers==4.47.1`.
- **M1–M7 & L1:** Partial-backfill `< 50%` guard + `picked`-derived `similarity_model`; `DomainMeans` degenerate `mean is None` + `soft_bpm_bonus` `isfinite`; multi-store `open_track_repository`/`pilot_import_results*`/`repair_missing_audio_features`; `_adopt_or_bump_catalog_revision` on metadata-only writes & `_vector_epoch` bump in `delete_vectors_by_ids` & `engine` in `_track_taste_ranking_cache`; single `48k → 24k` resample + buffer retention + `count_muq_mulan_embedded()` return + `AnalyzeDJSet` `24_000 Hz` + sequential persistence note; `benchmark.py:140,160`; `find_taste_matches(approx=True)` `style_filter` + `3000` recall + unaliased `tracks.style_tags` & `LOWER(TRIM(je.value))`; `set_repository.py` `'clap'` guards; guarded `ALTER TABLE dj_sets`; `track_payload` fields; CLAP docstring cleanups.

### Reviewer 2 Key Findings (Resolved in Rev 2)
- **C1–C6:** `db_manifests` `engine` preservation (`bundle.py:1853`), `_normalize_stored_engine` across all 7 ledger paths & `routes/pilot.py:395`, dual `format_version`+`engine` validation, post-`v7` `is_embedded=1` trap in `exporter.py`/`bundle.py`/`importer.py` + `export_failed_manifest` `local_path` re-check, `reset-embeddings` `engine='all'` overlap, Colab Step 2 `importlib.metadata.version()`, no default `track_vectors` opens across `importer.py`/`search_verify.py`/`benchmark.py`/`container.py`, strict per-engine `validate_multi_results()` & `worker.py` `--engine` choices.
- **H1–H9:** `JobManager` `batch_size` / `factory_kwargs` / mutual-exclusion guards; `api_fakes.py` forwarding `maest_backfill_only`/`muq_backfill_only` & 3-model defaults; `worker.py` `-t 45` after `-i pipe:0` + `huggingface_hub` version log + ~595 MB note; `Pipeline.tsx` `clearBackfill` across all conflict flags; `client.ts` strict `X-Pilot-Engine` & `apiClient.test.ts`; `Dig.tsx` `urlFilterKey`, `RESET`, Vibe NOT paginated, `style` on both branches, CSS Grid outside `VirtualList`; `TrackRow` non-nested sibling pills + `min-w-0`; `Library.tsx` `genre: undefined` on `BULK CLEANUP`; all 14 Vitest fixture files + `ArtistPreviewModal.tsx`.
- **M1–M7 & L1–L6:** `PilotStatusResponse.all_pending`; `Dashboard`/`Library` `length > 0` fallback; `test_library_pagination_races.py` non-hardcoded screenshot path; `SettingsFieldSchemas` + `settingsStore.ts` re-exports; `390×844` `.seg` sizing; `bench_index_pipeline.py:535` preserved; derived `apiTypes.ts`; `catalog.py:348` `"maest"` default; `App.tsx` `["styles"]`+`["capabilities"]`; `pilot export-batches --engine`; `LocalReindexWorker` test; `catalog_analytics_payload` safe `getattr`.

---

## Round 2 — Cross-Review (Rev 2 → Rev 3)

- **R2-H1 / H1 (unified `batch_size: "auto"` contract):** Eliminated ambiguous `"reject or coerce"` wording — `job_schemas.py` and `pipeline_commands.py` coerce `""`/`"auto"` → `None` (configured int default), while `pipelineParams.ts` (`:28,56-60,80,381,385,417-435,547-568`), `IndexAudioStage.tsx` (`id="pipeline-gpu-batch"`), `pipelineParams.test.ts:56`, and `test_job_manager.py:163,191,217` switch cleanly to blank/int defaults.
- **R2-M1 (`export_failed_manifest` & `AND` completion predicates):** Removed pre-loop default `engine="clap"` load at `exporter.py:387`; pinned exact complement `AND` completion predicates in `_load_embedded_ids_readonly`; rejected legacy CLAP result payloads explicitly.
- **H2 (`DigSimilarTracks` `50%–99%` mixed-pool guard):** Never sorts raw `maest_01` numerically against domain-centered `hybrid_*`; partitions `hybrids` strictly ahead of `maest_tail` (padding shortfall up to `effective.limit`); `ref_mulan_c is None and ref_large_c is None` forces `0%` → uniform `"maest"`.
- **H3 (`gpu_lock` atomic rule):** Eliminated `"OR"` ambiguity — `container.gpu_lock: asyncio.Lock` held across `IndexCatalog`, `ImportLocalLibrary`, `AnalyzeDJSet`, `LocalReindexWorker`, `download-tracks` auto-reindex, and `VibeSearch`; non-blocking `409` on `POST /api/vibe-search` when `sequential_gpu_offload` is `True` and `gpu_lock.locked()`; retryable `409` notice in `Dig.tsx`.
- **H4 (`muq_backfill_only` `track_ids` + `reindex=True`):** Unambiguously allows `track_ids` (skipping complete MuQ tracks) and rejects `reindex=True` across all 5 backend boundaries + `clearBackfill` on `reindex`.
- **M1–M3 & L1:** `reset-embeddings` `ResetEmbeddingsRequest` body + `engine` Query + `engines=` tracker contract & test lines; `db_export_group is None` guard & 3-way `bundle.py:1895-2265` dispatch; `upsert_muq_many` partial-update preservation; `Container.pilot_import_results` `engine` annotation + 3-handle connect; `SetSummaryDTO.embedding_model`; `DigResponse` default `"maest"`; `notebook_builder.py:48`; `"muq"` default propagation; corrected `bundle.py:684,717,741,801,1053` citations.

---

## Round 3 — Final Sign-Off (Dual `APPROVED`)

- **Reviewer 1 (`dcc5d58a-484d-4674-8a0c-0bd22ccf7efe`):** `VERDICT: APPROVED` (0 Critical, 0 High, 0 Medium).
- **Reviewer 2 (`e89234eb-1019-4dce-8daf-dfe5fda9ee18`):** `VERDICT: APPROVED` (0 Critical, 0 High, 0 Medium).

### Final Non-Blocking Polish Applied After Sign-Off
1. Updated Spec H1 title from `(Rev 2)` to `(Rev 3)`.
2. Locked `container.gpu_lock` acquisition strictly to the presentation layer (`job_manager.py`, `local_reindex.py`, `routes/catalog.py`) to guarantee zero `asyncio.Lock` non-reentrancy deadlocks.
3. Echoed `container.gpu_lock.locked()` in Spec §8.1 prose and `all 5 flags incl. reindex` in Spec §11.

---

## Round 4 — Final Independent Principal Deep Audit (Rev 3 → Rev 4)

**Auditor (zero-context, `inherit` model):** `f52a099e-87ba-413a-b977-df66dca89968`
**Initial Verdict:** `CHANGES_REQUESTED` (4 Critical · 6 High · 6 Medium · 1 Low) — all 17 findings verified against live code and patched into **Rev 4** Spec & Plan:

- **F-C1 [CRITICAL]:** Removed `resample_audio_buffer_24k` & `48k → 24k` from `domain/use_cases/`; decode directly at `sample_rate=24_000` via PyAV across `domain/audio_sampling.py` (`LOCAL_SAMPLE_RATE = 24_000`), `IndexCatalog`, and `ImportLocalLibrary` (keeping `soxr` fallback strictly in `_muq_common.py` for non-24k inputs/tests).
- **F-C2 [CRITICAL]:** `ImportLocalLibrary._flush_batch` now runs `upsert_many(metadata_tracks)` → `resolve_canonical_ids(...)` → `upsert_muq_many(..., embed_source="local_core")` → `upsert_maest_many(...)` so brand-new local files are never dropped; added `get_fully_embedded_ids` & `get_fully_embedded_local_paths` on `ITrackReadStore` / `HybridTrackRepository`.
- **F-C3 [CRITICAL]:** Updated `index_catalog.py:271-276` & `repositories.py:405` `local_upgrade_only` skip checks to inspect per-model flags + `muq_embed_source == "local_core"`; `upsert_muq_many` updates `embed_source` with upgrade-only protection; `LocalBadge` (`ui.tsx:277,338,567`) & `IndexQueuePreviewPanel.tsx:995-999` read `muq_embed_source ?? embed_source`; `FakeTrackRepository` in `test_index_catalog.py` / `test_import_local_library.py` updated to implement `upsert_muq_many`.
- **F-C4 [CRITICAL]:** Exposed `LanceDBClient.include_embed_source -> bool`; gated `track_to_vector_row(..., include_embed_source=False, default_embed_source=None)` so `"embed_source"` is emitted only when `True` (fixing 69+ default-schema tests), while `HybridTrackRepository.upsert_many` passes `getattr(self._vectors, "include_embed_source", False)` and `default_embed_source`.
- **F-H1 [HIGH]:** Added `get_all_models_pending_ids` on `ITrackReadStore` / `HybridTrackRepository` for `engine="all"` export; chunked `engine="all"` imports by unique `track_id` to prevent `200%` progress double-counting; rejected `expected_engine == "clap"` in `_prepare_and_validate_bundle_sync`; fixed single-JSON engine read (`bundle.py:1534`), single-JSONL defaults (`:161,172,181,222,1451-1461`), and `:801` → `:791` citation.
- **F-H2 [HIGH]:** Added explicit updates for `ColabExportSummary.engine` (`:1321`), `IColabWorkTracker.list_outstanding_track_ids(*, engines=...)` (`:1342-1345`), `resolve_active_taste_model() -> "muq_mulan"` (`:523-525`), `find_similar_muq_mulan` defaulting to `find_similar`, `style_filter` on `ITrackAnalyticsStore` (`:617,640`), `test_interfaces.py:564-566,652`, 5 domain use-case test fakes, `test_colab_pilot.py:3017,3233`, and `api_fakes.py:275,321,474,520`.
- **F-H3 [HIGH]:** Added `_LockedIndexCatalogProxy(index_catalog, self.gpu_lock)` passed ONLY to `FetchCatalogMetadata` & `FetchArtistTracks` in `Container` so `fetch-metadata`/`fetch-artist` auto-indexing always holds `gpu_lock` without blocking network fetches or double-acquiring.
- **F-H4 [HIGH]:** Added `PilotStatusResponse.muq_colab_pending` (`count_muq_pending(exclude_local_path=True)`, `18,046`) and bound Colab Step 1 `MuQ (L4)` badge & `colabExportDisabled` to it (fixing `18,227` vs `18,046` mismatch & HTTP 422).
- **F-H5 [HIGH]:** Added explicit `_target_device` / `_offloaded_to_cpu` / `_cpu_fallback_permanent` state machine across all 3 embedders so `_ensure_loaded()` reloads offloaded models back to CUDA while keeping permanent OOM fallback pinned to CPU.
- **F-H6 [HIGH]:** Specified `worker.py` `_embed_batch_multi()` (retaining `24 kHz` buffers across embedders), `main()` (`:2658`) default `"muq"`, explicit `("muq", "maest", "all")` branches in `_resolve_auto_runtime_tuning` (`:74-110`), and `revision=` + `_attn_implementation = "eager"` in both `WorkerMuq*Embedder` classes.
- **F-M1 [MEDIUM]:** Replaced `_adopt_or_bump_catalog_revision()` instruction on metadata-only writes with `_write_heard_flag`'s guarded in-transaction adoption (`before` / `after == before + changed`).
- **F-M2 [MEDIUM]:** `upsert_maest_many` sets `is_embedded = 1` and bumps `_vector_epoch += 1`; `reset_maest_embeddings()` delegates to `reset_embeddings(engine="maest")`; noted `test_track_repository.py:5325-5636` updates.
- **F-M3 [MEDIUM]:** Added `embedding_model = excluded.embedding_model` to `_SET_UPSERT_SQL`, forwarded `embedding_model` & skipped LanceDB read for `'clap'` sets in `get_by_id()`, and refused non-null `passage.embedding` for non-`'muq_mulan'` sets in `save()`.
- **F-M4 [MEDIUM]:** Updated `search_verify.py` (probe only existing active tables, matching SQLite flags) and `benchmark.py` (`validate_maest_results`/`validate_multi_results`, 3 LanceDB handles, engine-specific flags & backfill args).
- **F-M5 [MEDIUM]:** Resolved `sequential_gpu_offload` lazily via lightweight `torch.cuda.is_available()`/`get_device_properties(0).total_memory` (no `HardwareProbe.probe()` / `ffmpeg`), returning `False` on CPU-only hosts or threshold `== 0.0`.
- **F-M6 [MEDIUM]:** Added `PipelineFunnelTabs.tsx` (Task 9), `Mix.tsx` legacy `'clap'` badge/re-analyze banner (Spec §9 & Task 10), fixed `bench_index_pipeline.py` citations (`:198, 487, 602, 620`) + `getattr` fallback in `_CHILD_RUNNER`, noted `test_cli_repair.py:102,364`, `querySync.test.tsx:194`, `digView.test.tsx:387,423`, `pipelineView.test.tsx:138,443,1050-1065,1347-1389`, and updated Review Focus #6 from `4 flags` to `5 flags`.
- **F-L1 [LOW]:** Cleaned stale `ClapAudioEmbedder` docstring in `domain/audio_sampling.py:122`.

### Round 4 Re-Verification & Final Sign-Off (`f52a099e-87ba-413a-b977-df66dca89968`)
- Initial re-verification passed **16/17** findings and caught 1 new Medium + 2 Low nits:
  - **`R4-NEW-1` [MEDIUM]:** Kept `UploadBundleResult.engine` (`:161`) & `BundleImportReport.engine` (`:222`) default `"muq"`, made both `_LedgerManifestEntry.engine` (`:172`) and `_ExportGroupInfo.engine` (`:181`) `StoredColabEngine | None = None`, passed `engine=None` in raw `.jsonl` branch (`bundle.py:1451-1461`), replaced hardcoded `"clap"` fallback in `_save_manifest_ledger` (`:412`), guarded `export_group.engine` on non-`None` in `_prepare_and_validate_bundle_sync` (`:1709-1725`) before falling through to `index_engine`/`payloads[0]`, and added raw single-`.jsonl` + MAEST/`"all"` test coverage in Task 7 Step 1.
  - **`R4-L1` [LOW]:** Fixed `LocalBadge` citations in `ui.tsx` to `:277-315, 650-653, 664`.
  - **`R4-L2` [LOW]:** Added `Mix.tsx` to Plan Task 10 Step 3 prose.
- **Final Verdict:** **`VERDICT: APPROVED`** (0 Critical, 0 High, 0 Medium, 0 Low). Ready for Gate 3 user approval.
