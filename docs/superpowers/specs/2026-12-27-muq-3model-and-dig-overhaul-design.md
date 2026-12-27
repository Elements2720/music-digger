# Unified Design Specification (Rev 4): 3-Model OpenMuQ + Discogs-MAEST Stack (CLAP Removal) & Dig Overhaul

**Date:** 2026-12-27
**Status:** Rev 4 — **APPROVED** by Final Deep Auditor (Round 4 Re-Verification: 0 Critical, 0 High, 0 Medium, 0 Low); awaiting explicit user approval (Gate 3)
**Branch (planned):** `feat/muq-3model-and-dig-overhaul`
**Supersedes:** `2026-12-27-dig-hybrid-match-pagination-and-styles-design.md` (folded completely into this unified spec)
**Database Migration:** SQLite **`PRAGMA user_version = 6 → 7`** (additive columns + index + safe `set_passages` BLOB nullification for legacy `'clap'` sets; **zero** rewrite of existing `maest_vectors` 18,227 rows).

---

## 1. Intent, Benchmark Evidence & Approaches Considered

Following the rollout of `Discogs-MAEST` (519-style probability engine), two needs converged into one cohesive architectural upgrade:

1. **Replace `CLAP` (`laion/clap-htsat-unfused`) completely with OpenMuQ (`MuQ-MuLan-large` 512d + `MuQ-large-msd-iter` 1024d) alongside `Discogs-MAEST` (519d):**
   - Verified on **NVIDIA L4** (`22.03 GB` VRAM, `PyTorch 2.14.1+cu130`, `transformers==4.47.1`, `1,051` catalog 30 s previews decoded @ `24 kHz`, `0.0%` failure, `762` Part-A retrieval queries across `153` artists & `1,037` songs, `3 × 10 s` windows, uniform mean + L2 normalize):
     - **`Discogs-MAEST` (519d)** remains the best single **Taste & Sub-Genre** engine: solo `BalComp=0.6145`, **`Leak@10=0.05%`**, **`P@10=75.01%`**, `nDCG@10=0.1382`, `±6 BPM=69.07%`.
     - **`OpenMuQ/MuQ-MuLan-large` (512d audio+text, FP32, `audio_head|uniform|centered`, `2.71 GB` VRAM @ `bs=32`, `~2.65 GB` weights)** beats `Domain-CLAP` by **`+51%` on `nDCG@10`** (`0.1541` vs `0.1019`), achieves `±6 BPM=76.04%` solo (`MRR=0.3314`, `Leak@10=8.29%`), and hit **`25/25` dead-on DJ Vibe Search prompts**.
     - **`OpenMuQ/MuQ-large-msd-iter` (1024d audio-only, FP32, `last_4|uniform|centered`, `7.56 GB` VRAM @ `bs=32`, `~1.33 GB` weights)** captures raw acoustic texture, kick/bassline timbre, and groove (`nDCG@10=0.1168`, `Leak@10=15.39%` solo).
     - **Winning 3-Way Fusion (`40% MAEST + 30% Domain-Centered MuQ-large + 30% Domain-Centered MuQ-MuLan + SoftBPM`):** **#1 overall** — **`BalComp=0.8423`**, `NoBPM=0.8127`, `Hit@5=58.53%`, `Hit@10=71.39%`, `MRR=0.4160`, **`nDCG@10=0.1976`**, `Leak@10=0.12%`, **`±6 BPM=84.62%`**.
   - **Benchmark audio parity note:** The benchmark ran strictly on **30-second previews** (`3 × 10 s` @ `24 kHz`), matching ~99% of the live catalog (`18,046` preview vs `181` `local_core`). Local full tracks (`90 s` = `3 × 30 s` zones at `25%/50%/72%`) decode `9 × 10 s` windows for MuQ and one centered `30 s` window at `16 kHz` for MAEST, with query-time **Domain-Centering** eliminating cross-domain cosine bias.

2. **Deliver the complete Dig & Discovery UX Overhaul (folded in verbatim from Round-2 audited spec):**
   - `Dig → FOR YOU` (`LOCAL` · `LIKED` · `BOTH`): `< PREV · Page X / Y · NEXT >` pagination (`offset` + `total_available`), persisted Settings page size (`25` · `50` · `75`, default `50`) and view style (`Row` · `Compact` · `Grid`, default `Row`).
   - `Dig → VIBE & CATALOG`: remove hardcoded `60`/`30` caps; add pagination (`offset` + true SQL `COUNT(*)`) for Catalog Filter results, honoring `digPageSize` & `digViewStyle`. (Note: `POST /api/vibe-search` honors `digPageSize` and `style` but does **not** paginate with `offset` — `<PaginationBar />` renders only for Catalog Filter and `FOR YOU`.)
   - Clickable **Discogs-MAEST style** browsing across `Dashboard` (`TOP STYLES`), `Dig` (`STYLE (MAEST)` + quick-style chips), every `TrackRow` (non-nested clickable `style_tags` pills), and `Library → Artists` (`ALL STYLES`).

### Approaches Considered

| Approach | Summary | Trade-off | Decision |
|---|---|---|---|
| **Option B — 3-Model Stack (MAEST + MuQ-large + MuQ-MuLan), Drop CLAP** | Keep `MAEST` (519d) for Taste/Styles; replace `CLAP` with `MuQ-MuLan` (512d audio+text) for Vibe/Mix/SetBuilder; add `MuQ-large` (1024d) for acoustic texture in Match-a-Track `40/30/30 + SoftBPM`. | `#1` accuracy (`BalComp=0.8423`, `nDCG@10=0.1976`, `±6 BPM=84.62%`), `~4.0 GB` HF weights, ~45–55 min single-decode Colab L4 backfill. Requires sequential GPU offload & serialized GPU access on `< 12 GiB` VRAM cards. | **CHOSEN (user confirmed)** |
| Option A — 2-Model Stack (MAEST + MuQ-MuLan `50/50`), Drop CLAP | Simpler 2-model stack (`#4`, `BalComp=0.8062`, `nDCG@10=0.1868`). | Loses `+0.0361` `BalComp`, `+0.0108` `nDCG@10`, `+3.02%` `Hit@5` on Hard Techno/Deep House texture matching. | Rejected |
| Keep CLAP as 3rd model (`#3` / `#29`) | Keeps legacy `transformers` / `ClapAudioEmbedder`. | `MAEST + CLAP + MuQ-MuLan` (`0.8147`) trails Option B (`0.8423`) and keeps dead `CLAP` complexity (`#29` `MAEST + CLAP` was `0.7335`). | Rejected |
| Add `MERT-v1-95M` | `94.4M` params, `768d`. | Weakest solo model (`BalComp=-0.0877`, `Leak@10=24.41%`, `15.07 GB` VRAM @ `bs=128`). | Rejected |

### Live Catalog Baseline (Read-Only Verified on `storage/app.db` & `storage/lancedb`)
- SQLite `PRAGMA user_version = 6`:
  - `tracks`: **`18,228`** total (`is_embedded=1`: **`18,227`**, `maest_embedded=1`: **`18,227`**, unembedded: **`1`** row `itunes:1677367216` `"DJ JEDY - Someday"`, `index_failures=3`).
  - `(source, embed_source)`: `('itunes', None, 1)`, `('itunes', 'local_core', 55)`, `('itunes', 'preview', 18046)`, `('local', 'local_core', 126)` → **`181` `local_core`**, **`18,046` `preview`**, `181` non-blank `local_path`.
  - `dj_sets`: **`1`** row (`'set-60b7f4e993b0'`, `'1. DEEP UNDERGROUND 19 - AHMET KILIC'`, `3670.08s`); `set_passages`: **`17`** rows, all carrying 1024-byte (`512 × float16`) **CLAP** `embedding` BLOBs.
  - `colab_exports`: `3` `'discarded'` (`engine='clap'`), `1` `'completed'` (`engine='maest'`).
  - `liked_artists`: `0`; `liked_tracks`: `1`; `planned_sets`: `2` (`planned_set_tracks`: `14`).
  - `cleanup_runs`: includes `cleanup_0789f911d3f14fa4` (`status='previewed'`, `6,857` tracks — validates `live_ref.is_embedded == entry.is_embedded`!).
- LanceDB (`storage/lancedb/`):
  - `maest_vectors`: **`18,227`** rows, `fixed_size_list<halffloat>[519]`, `IvfFlat`.
  - `track_vectors` (legacy CLAP): **`18,235`** rows (**8 orphan rows**), `fixed_size_list<halffloat>[512]`, `IvfPq(num_sub_vectors=32)`.
  - `set_vectors` (legacy CLAP): **`1`** row, `fixed_size_list<halffloat>[512]`, no index.

---

## 2. Explicit Non-Goals & Non-Negotiable Guardrails

- **Pure stdlib domain:** `backend/src/domain/` MUST import **only** Python stdlib (`backend/tests/domain/test_domain_purity.py` unmodified). Reuse `canonical_base_song_key(artist, title)` in `domain/taste_hygiene.py:103`.
- **Zero silent 512d collision:** NEVER write `MuQ-MuLan` 512d vectors into legacy CLAP `track_vectors` or `set_vectors`, and NEVER compare a legacy CLAP `set_passages.embedding` BLOB against `muq_mulan_vectors`.
- **Raw L2-normalized storage:** NEVER pre-center stored vectors in `muq_mulan_vectors` or `muq_large_vectors`. Storing raw unit vectors preserves modality alignment for `VibeSearch` text queries (`MuQ-MuLan` audio+text) and `AnalyzeDJSet` passage matching. Domain-Centering runs **strictly at query time** inside `DigSimilarTracks`.
- **Zero pre-backfill downtime:** Before the user runs the Colab L4 backfill for the 18,046 preview tracks, **`Discogs-MAEST` stays 100% live** for `Dig → FOR YOU` (Taste), `Dig → MATCH A TRACK` (uniform `maest` fallback until pool MuQ coverage `>= 50%`), `Library` Taste %, `Dashboard`, `Staging`, `Cleanup`, and `Builder` (`DJSetHelper` falls back to `maest` vectors when `muq_mulan` is absent).
- **Zero drift on `cleanup_0789f911d3f14fa4`:** Do NOT reset `tracks.is_embedded = 0` for tracks that already have `maest_embedded = 1`.
- **Explicit separation of `is_embedded` vs per-model flags:** Under `v7`, `is_embedded = 1` means *"ready in at least one active vector store"* (`maest_embedded = 1 OR muq_mulan_embedded = 1 OR muq_large_embedded = 1`). Every MuQ-specific read, write, self-heal, export, retry-export, import-guard, taste-fallback, and upgrade query **MUST** inspect `muq_mulan_embedded` / `muq_large_embedded` / `muq_embed_source` explicitly — **never** `is_embedded` or legacy `embed_source`.
- **No Hard Style Gate or Contrastive Classifier** added to any model.
- **No changes to `Taste` (`FOR YOU`) scoring math** — keeps `Discogs-MAEST` coverage-gated `SklearnTasteEngine` untouched (fallback switches from legacy `clap` to `muq_mulan` only if `maest_vectors` coverage drops below `0.90`).
- **Keep existing invariants:** `SIM118` ignored in `backend/pyproject.toml`; native `<audio>` in `frontend/src/stores/playerStore.ts`; `migrateSettings(persisted, version) === persisted` at `version >= 2`; zero nested `<button>` HTML in `TrackRow`; render `digViewStyle === "grid"` directly in CSS Grid (never inside vertical `VirtualList`); React 19 `eslint-plugin-react-hooks` v7.1.1 safe page resets (no `setPage(1)` inside `useEffect`); zero horizontal overflow at `390×844` mobile viewport.
- **Worktree / PyTorch rule:** NEVER re-download 2.4 GiB PyTorch CUDA wheels inside worktrees. Always pass `--no-sync` to `uv run` in worktrees and reuse CPython 3.13.15 + shared `site-packages`.
- **Safe `style` parameter normalization:** Every FastAPI route receiving `style: str | None` strips whitespace to `None` (`(style or "").strip() or None`) before passing to `SearchFilter` or repositories.

---

## 3. Pillar 1 — Dependencies, Config & Complete CLAP Removal

### 3.1 `backend/pyproject.toml`
- Pin:
  - `"transformers>=4.45,<4.48"` (resolves `4.47.1`; fixes `muq` `EasyDict._attn_implementation` crash observed on `transformers 5.24.0`!).
  - `"huggingface-hub>=0.24.0,<1.0"` (resolves `0.36.2`, required by `transformers 4.47.1`).
  - `"muq>=0.1.0,<0.2"` (MIT-licensed, `from muq import MuQ, MuQMuLan`, no `trust_remote_code=True`).
- Add `torchvision = [{ index = "pytorch-cu124" }]` under `[tool.uv.sources]` because `muq` → `x-clip` pulls `torchvision`; pinning it to `pytorch-cu124` maintains CUDA wheel parity with `torch 2.6.0+cu124`.
- Note: `maest-infer==0.2.0` (`uv.lock:1407-1415`) depends only on `numpy`, `torch`, `torchaudio` — zero conflict with `transformers<4.48` or `muq==0.1.0`.
- Dry-run resolution already verified clean on Windows Python 3.13.15 (`muq==0.1.0`, `transformers==4.47.1`, `huggingface-hub==0.36.2`, `tokenizers==0.21.4`, `einops==0.8.2`, `easydict==1.15`, `nnaudio==0.3.4`, `x-clip==0.16.2`, `torchvision==0.21.0`).

### 3.2 Complete CLAP Removal
- Delete `backend/src/data/ml/clap_embedder.py` and `backend/tests/data/test_clap_embedder.py`.
- Remove `CLAP_MODEL_ID`, `CLAP_BATCH_SIZE`, `clap_model_id`, `clap_batch_size`, `clap_embedder`, `CLAP_DIMENSION`, `CLAP_EMBEDDING_DIMENSION`, `DEFAULT_CLAP_MODEL_ID`, `ClapAudioEmbedder` and stale CLAP docstrings/copy from:
  - `.env.example`
  - `backend/src/container.py` (including `:798-802` `AnalyzeDJSet` `embed_batch_size`)
  - `backend/src/domain/audio_sampling.py:122` (clean stale `ClapAudioEmbedder` docstring alongside setting `LOCAL_SAMPLE_RATE = 24_000`)
  - `backend/src/domain/value_objects/audio_features.py:210`, `domain/entities/analytics.py:169,211`, `domain/use_cases/manage_catalog.py:394`
  - `backend/src/data/ml/__init__.py`
  - `backend/src/data/datasources/local/lancedb_client.py` & `__init__.py`
  - `backend/src/data/colab_pilot/*` & `notebooks/digdeeper_colab_index_pilot.ipynb`
  - `backend/src/presentation/api/{app.py:4,job_manager.py,job_schemas.py,schemas.py,routes/catalog.py:222,348,822,routes/pilot.py}`
  - `backend/src/presentation/cli/{commands.py:58,pipeline_commands.py:41,79,84,128,348,pilot_commands.py:689,692}`
  - `backend/scripts/bench_index_pipeline.py` (preserve `CLAP_BATCH_SIZE` **only** inside the historical `37eb138` baseline worktree env override at `:602`; update `:198, 620`, and use `getattr(container.settings, "muq_mulan_batch_size", getattr(container.settings, "clap_batch_size", None))` in `_CHILD_RUNNER` at `:487` so `--baseline-ref` against `37eb138` keeps working).
  - `frontend/src/*` (`pipelineParams.ts:28,57`, `IndexAudioStage.tsx:433,439`, `Dig.tsx:54,1310`, `api/client.ts:880-883`).
- Because `Settings` configures `SettingsConfigDict(extra="ignore")`, any legacy `CLAP_*` keys left in a user's existing `.env` are silently ignored without startup failure.
- **Historical DB data:** Existing `'clap'` rows in `colab_exports` (`3` discarded rows) and `dj_sets.embedding_model = 'clap'` (`1` saved set) remain readable for audit/history without crashing.

### 3.3 New `.env.example` & `Settings` Fields (`backend/src/container.py`)
```env
# OpenMuQ 3-model companion stack (strict FP32; optional L4 Colab backfill)
MUQ_MULAN_MODEL_ID=OpenMuQ/MuQ-MuLan-large
MUQ_MULAN_MODEL_REVISION=2e01c796b71dca71b45251384c04cd7b237c9020
MUQ_MULAN_BATCH_SIZE=8
MUQ_LARGE_MODEL_ID=OpenMuQ/MuQ-large-msd-iter
MUQ_LARGE_MODEL_REVISION=0562a57814f6f8bbd9fdea0a25921a2fce1a841a
MUQ_LARGE_BATCH_SIZE=4
MUQ_DOMAIN_CENTER_MIN_SAMPLES=16
# Auto-offload inactive GPU models to CPU between stages when VRAM < threshold (e.g. GTX 1660 Super 6 GB)
GPU_SEQUENTIAL_OFFLOAD_VRAM_GB=12.0
```
- Validators on `Settings`:
  - `muq_mulan_batch_size`, `muq_large_batch_size`: clamped `>= 1` (strict positive int).
  - `muq_domain_center_min_samples`: clamped `>= 2` (cannot meaningfully center a single sample).
  - `gpu_sequential_offload_vram_gb`: finite `>= 0.0` (`0.0` disables offloading; `12.0` default auto-enables on 6 GB/8 GB cards and keeps models co-resident on 22–24 GB L4 / 16+ GB cards).
- Existing `MAEST_*` settings remain intact (`MAEST_MODEL_ID`, `MAEST_MODEL_SHA256`, `MAEST_BATCH_SIZE`, `MAEST_STYLE_MIN_PROB`, `MAEST_STYLE_TOP_K`, `MAEST_TASTE_MIN_COVERAGE=0.90`).

---

## 4. Pillar 2 — SQLite `v6 → v7` Migration & LanceDB Multi-Table Vector Store

### 4.1 SQLite `SCHEMA_USER_VERSION = 7` (`backend/src/data/datasources/local/sqlite_client.py`)
- Add idempotent pre-version `ALTER TABLE` column guards (matching existing `embed_source`/`maest_embedded`/`style_tags` pattern at `:660-673`):
  - `tracks`:
    - `muq_mulan_embedded INTEGER NOT NULL DEFAULT 0 CHECK (muq_mulan_embedded IN (0, 1))`
    - `muq_large_embedded INTEGER NOT NULL DEFAULT 0 CHECK (muq_large_embedded IN (0, 1))`
    - `muq_embed_source TEXT CHECK (muq_embed_source IS NULL OR muq_embed_source IN ('preview', 'local_core', 'local_segment'))`
  - `dj_sets` (guarded with `if dj_sets_columns and "embedding_model" not in dj_sets_columns:`):
    - `embedding_model TEXT NOT NULL DEFAULT 'clap'`
- Update `SCHEMA` DDL for fresh DBs with those columns **plus**:
  - `CREATE INDEX IF NOT EXISTS idx_tracks_muq_pending ON tracks(muq_mulan_embedded, muq_large_embedded, index_failures, created_at, id);`
- **Fresh-DB default note:** `HybridSetRepository.save()` ALWAYS writes `embedding_model` explicitly (`'muq_mulan'` for new analyses). Keeping `DEFAULT 'clap'` on `ALTER TABLE` guarantees pre-v7 rows (`set-60b7f4e993b0`) are accurately tagged `'clap'`.
- **v7 Migration Block (`if user_version < 7:`):**
  1. Ensure `idx_tracks_muq_pending` exists.
  2. Recompute `tracks.is_embedded` safely:
     ```sql
     UPDATE tracks
     SET is_embedded = CASE
         WHEN maest_embedded = 1 OR muq_mulan_embedded = 1 OR muq_large_embedded = 1 THEN 1
         ELSE 0
     END
     ```
     *Live DB effect:* keeps all `18,227` `maest_embedded=1` rows at `is_embedded=1` and the `1` unembedded row at `is_embedded=0` → **zero drift** on `cleanup_0789f911d3f14fa4`, Dashboard, Library, and `resolve_active_taste_model()`.
  3. Null out legacy 512d CLAP passage BLOBs while preserving all passage metadata (timestamps, BPM, key, exact IDs, `closest_matches_json`):
     ```sql
     UPDATE set_passages
     SET embedding = NULL
     WHERE set_id IN (SELECT id FROM dj_sets WHERE embedding_model = 'clap')
     ```
  4. Commit and set `PRAGMA user_version = 7`.
- **`colab_exports.engine`:** Do **NOT** add a SQL `CHECK` constraint — `3` discarded historical `'clap'` rows exist in live DB. Keep `TEXT NOT NULL DEFAULT 'clap'`; Python validation splits strict `_normalize_engine()` (`("muq", "maest", "all")` for new exports/uploads/imports) from read-only `_normalize_stored_engine()` (`("muq", "maest", "all", "clap")` for DB history reads).
- **`tracks_fts` trigger safety:** `trg_tracks_fts_upd` fires only on `UPDATE OF title, artist`, so MuQ flag updates do NOT trigger FTS5 churn.
- **`trg_tracks_rev_upd`:** Fires on any `UPDATE ON tracks` → bumps `cache_revisions('catalog')`, which triggers LanceDB handle refreshes across processes cleanly. Metadata-only writes (`set_local_path`, `clear_local_path`, `mark_index_failed`) MUST use `_write_heard_flag`'s guarded in-transaction adoption pattern (read `before`, execute `UPDATE`, read `after` inside the same `BEGIN IMMEDIATE` transaction, and adopt `self._seen_catalog_revision = after` ONLY when `self._seen_catalog_revision == before and after == before + changed`) — **never** `_adopt_or_bump_catalog_revision()`, which swallows concurrent cross-process vector commits! Preserve `self._invalidate_taste_cache()` on `set_local_path` / `clear_local_path` without touching `_vector_epoch`.

### 4.2 LanceDB Multi-Table Vector Store (`backend/src/data/datasources/local/lancedb_client.py`)
- Dimension constants:
  - `MAEST_DIMENSION = 519`
  - `MUQ_MULAN_DIMENSION = 512`
  - `MUQ_LARGE_DIMENSION = 1024`
- Update `_select_pq_sub_vectors(dimension: int) -> int | None`:
  - `if dimension >= 1024 and dimension % 64 == 0: return 64` (keeps `16d/subvector` PQ fidelity for 1024d `MuQ-large`, matching `512 / 32 = 16d/subvector`!).
  - `if dimension >= 64 and dimension % 32 == 0: return 32` (`512d MuQ-MuLan`).
  - Fallback divisor in `64..8` → `None` (`IvfFlat` for `519d MAEST`).
- Update `_build_track_vector_schema(dimension: int, *, include_embed_source: bool = False)`:
  - When `include_embed_source=True` (used for **`muq_mulan_vectors`** and **`muq_large_vectors`**), adds `pa.field("embed_source", pa.string())`.
  - **`upsert_many` guard:** When `self._include_embed_source` is `True`, validate every row supplies key `"embed_source"` (`"preview" | "local_core" | "local_segment"`; reject missing/blank keys with `ValueError` so `local_core` vectors can never be silently misclassified as `'preview'`!).
  - `maest_vectors` keeps `include_embed_source=False` so the existing 18,227-row live table needs **zero rewrite**.
- `SET_VECTOR_SCHEMA` uses `MUQ_MULAN_DIMENSION = 512` and writes to a **brand-new table `set_muq_mulan_vectors`** (legacy 1-row CLAP `set_vectors` table is NEVER opened by runtime code!).
- New `LanceDBClient` constructor parameter: `include_embed_source: bool = False` (passed to `_build_track_vector_schema`), exposed via read-only property `LanceDBClient.include_embed_source -> bool`.
- `track_to_vector_row(track: Track, *, include_embed_source: bool = False, default_embed_source: EmbedSource | None = None) -> dict[str, Any]` emits `"embed_source"` **ONLY** when `include_embed_source=True` (coalescing `track.muq_embed_source or track.embed_source or default_embed_source`) so all 69+ default-schema tests keep passing without PyArrow schema mismatches.
- New `LanceDBClient` methods (all strictly streaming / bounded batches, zero full-table RAM materialization):
  1. **`compute_domain_means(self, *, batch_size: int = 2048) -> DomainMeansSnapshot | None`:**
     - Streams `table.to_lance().scanner(columns=["vector", "embed_source"], batch_size=batch_size)` (falls back to `["vector"]` treating all rows as preview if `embed_source` column is absent).
     - Uses `_vector_column_to_numpy()` + `float64` L2-normalized accumulation (skipping nulls, non-finite, zero-norm rows).
     - Maps `'local_core'` and `'local_segment'` → local bucket; `'preview'` / `None` / blank → preview bucket.
     - Returns `DomainMeansSnapshot(preview_mean, local_mean, global_mean, preview_count, local_count)` where each non-empty mean is unit-normalized `tuple[float, ...]` (or `None` if count == 0 or norm `<= 1e-9`).
  2. **`fetch_vectors_with_sources(self, track_ids: Sequence[str], *, batch_size: int = 500) -> dict[str, tuple[tuple[float, ...], str | None]]`:**
     - Same bounded `IN (...)` batch query and NaN/null guards as `fetch_seed_vectors()`.
     - Reads `["id", "vector", "embed_source"]` when column exists in schema, returning `{tid: (vec_tuple, clean_source_or_none)}`.
- **Legacy CLAP LanceDB tables (`track_vectors`, `set_vectors`):**
  - Runtime code NEVER opens `track_vectors` or `set_vectors`.
  - Provide explicit dry-run-by-default CLI command `dig purge-legacy-clap-vectors [--apply]` that reports row counts/disk size and deletes obsolete `track_vectors.lance` / `set_vectors.lance` directories only with `--apply` (and refuses to run if active write lock is held).

### 4.3 `HybridTrackRepository`, Exact Constructor Signature, Caches & Multi-Store Atomicity
- **Single unambiguous constructor signature** (preserves all 69 positional call sites in tests with zero `vectors` alias confusion):
  ```python
  def __init__(
      self,
      sqlite: SQLiteClient,
      muq_mulan_vectors: LanceDBClient | None = None,
      blacklist: IBlacklistRepository | None = None,
      maest_vectors: LanceDBClient | None = None,
      maest_taste_min_coverage: float = 0.90,
      *,
      muq_large_vectors: LanceDBClient | None = None,
      muq_domain_center_min_samples: int = 16,
  ) -> None:
  ```
  - Stores `self._vectors = muq_mulan_vectors` (internal primary `MuQ-MuLan` handle), `self._muq_large_vectors = muq_large_vectors`, `self._maest_vectors = maest_vectors`.
  - **Every dereference of `self._vectors` MUST guard `if self._vectors is None:`** (across `upsert_many`, `upsert_muq_many`, `get_by_id`, `find_similar`, `ensure_vector_index`, `delete_by_ids`, `delete_vectors_by_ids`, `get_embeddings_map`, `reset_embeddings`, `repair_missing_audio_features`, `_resolve_taste_backend`, `_sync_catalog_revision`).
- **Cache discipline (`track_repository.py`):**
  - Add `_vector_epoch: int = 0` incremented **ONLY** on: `cat_changed` in `_sync_catalog_revision()`, vector upserts (`upsert_many`, `upsert_maest_many`, `upsert_muq_many`), `delete_by_ids`, `delete_vectors_by_ids`, `reset_embeddings`, and `invalidate_all_caches()`. **NEVER** increment `_vector_epoch` on `liked_changed` or `_write_heard_flag`, and use `_write_heard_flag`'s guarded in-transaction revision adoption on metadata-only writes (`set_local_path`, `clear_local_path`, `mark_index_failed`) so non-vector updates never trigger an 18k-vector rescan or swallow cross-process vector commits!
  - Cache `_muq_mulan_domain_means_cache: tuple[int, DomainMeans | None] | None` and `_muq_large_domain_means_cache: tuple[int, DomainMeans | None] | None` keyed by `_vector_epoch`.
  - Add dedicated `_track_taste_ranking_cache: TTLCache[tuple[Any, ...], tuple[tuple[str, float], ...]] = TTLCache(maxsize=16, ttl=120.0)` storing the full ordered `(track_id, score)` tuple (preserving `diversity > 0.0` MMR order across page turns!). Key **MUST** include `engine` and normalized `style_filter`. Cleared in `_invalidate_taste_cache()` AND cleared on its own in `_write_heard_flag()` when `changed > 0` (leaving `_taste_scores_cache`, `_taste_profile_cache`, `_styles_cache`, and domain-mean caches untouched!).
  - Add `_styles_cache: TTLCache[str, tuple[StyleStat, ...]] = TTLCache(maxsize=4, ttl=300.0)` explicitly cleared in `_invalidate_taste_cache()`.
- **Multi-store sync/maintenance:** Update `_sync_catalog_revision()` (`refresh()`), `ensure_vector_index()`, `delete_by_ids()`, `delete_vectors_by_ids()`, and `Container.close()` to cover ALL 3 stores (`maest_vectors`, `muq_mulan_vectors`, `muq_large_vectors`).
- **Critical `is_embedded` vs `muq_*` separation (fixes Round 1 C1 & H4):**
  - `upsert_many` self-heal (`track_repository.py:568, 634-665`): MUST check `muq_mulan_embedded` and `muq_embed_source` (NOT `is_embedded` / `embed_source`) — NEVER wipe `is_embedded = 0` or `embed_source = NULL` on a `maest_embedded = 1` track! Pass `include_embed_source=getattr(self._vectors, "include_embed_source", False)` and `default_embed_source=("local_core" if track.local_path else "preview")` into `track_to_vector_row(...)`, write `muq_mulan_embedded = 1` and `muq_embed_source`, and include `"embed_source"` in rollback `prior_row` dicts only when `include_embed_source` is `True` (keeping direct `LanceDBClient.upsert_many` strict on missing/blank `"embed_source"`).
  - `get_by_id()` (`track_repository.py:674-687`): load `self._vectors` (`muq_mulan_vectors`) when `row["muq_mulan_embedded"]` is truthy (NOT `row["is_embedded"]`), avoiding 18k wasted LanceDB misses during pre-backfill!
  - `upsert_muq_many(items: Sequence[MuqTrackEmbedding]) -> int`: writes `muq_mulan_vectors` (when `item.mulan_vector is not None`) and `muq_large_vectors` (when `item.large_vector is not None`) WITH `"embed_source"` **before** updating SQLite (`muq_mulan_embedded`, `muq_large_embedded`, `muq_embed_source`, `embed_source` with upgrade-only protection `CASE WHEN embed_source = 'local_core' THEN 'local_core' ELSE COALESCE(?, embed_source) END`, `is_embedded = 1`, optional `bpm`/`camelot_key`, `index_failures = 0`, preserving `'local_core'` over `'preview'`!), with rollback on SQLite failure. **Partial preservation:** when `mulan_vector is None` (or `large_vector is None`), preserve the existing SQLite `muq_mulan_embedded` (or `muq_large_embedded`) flag rather than resetting it to `0`.
  - `upsert_maest_many` (`track_repository.py:1300-1307`) & `reset_maest_embeddings()` (`:1323-1340`): `upsert_maest_many` MUST also set `is_embedded = 1` and increment `_vector_epoch += 1` (keeping `v7` `is_embedded` invariant intact!). `reset_maest_embeddings()` delegates directly to `await self.reset_embeddings(engine="maest")`.
  - **Taste fallback `embedded_col` (all 5 sites):** `track_repository.py:2247, 2582, 2964` and `track_analytics_queries.py:235, 530` MUST use `embedded_col = "maest_embedded" if engine == "maest" else "muq_mulan_embedded"` (NOT `else "is_embedded"`!). Update `Literal["maest", "clap"]` annotations at `track_analytics_queries.py:864, 946`.
  - **`local_upgrade_only` & `local_upgrade_pending_count`:** `track_repository.py:881` and `track_analytics_queries.py:1281` check `local_path` tracks missing `'local_core'` in `muq_embed_source` (or missing `muq_mulan_embedded = 0` / `muq_large_embedded = 0` / `maest_embedded = 0`) so the `181` `local_core` tracks are properly recognized as needing MuQ local upgrade!
  - `get_fully_embedded_ids(track_ids, *, require_local_core=False, require_maest=True, require_muq_large=True) -> frozenset[str]` and `get_fully_embedded_local_paths(local_paths, *, require_local_core=False, require_maest=True, require_muq_large=True) -> frozenset[str]`: checks `muq_mulan_embedded = 1` (+ `muq_large_embedded = 1` when `require_muq_large`, + `maest_embedded = 1` when `require_maest`, + `muq_embed_source = 'local_core'` when `require_local_core`).
  - `get_muq_pending_ids(limit, max_failures, local_first=True, exclude_local_path=False)`, `count_muq_pending(max_failures=3, exclude_local_path=False)`, `count_muq_mulan_embedded()`, `count_muq_large_embedded()`, `get_all_models_pending_ids(limit, max_failures=3, *, exclude_local_path=True)`, `count_all_models_pending(max_failures=3, exclude_local_path=True)`.
  - `get_muq_mulan_vector_by_id`, `get_muq_large_vector_by_id`, `get_muq_mulan_vectors_by_ids` (with `embed_source`), `get_muq_large_vectors_by_ids` (with `embed_source`), `get_maest_vectors_by_ids`, `get_muq_mulan_domain_means`, `get_muq_large_domain_means`.
  - `find_similar_muq_mulan(embedding, search_filter)`, `find_similar_muq_large(embedding, search_filter)`: both reuse `_find_similar_in_store()`, post-filtering `style_filter` and raising `vector_limit` up to `RERANK_MAX_CANDIDATES` (`3000`).
  - `resolve_active_taste_model() -> Literal["maest", "muq_mulan"]`: returns `"maest"` when `maest_vectors` is wired and `maest_embedded / is_embedded >= maest_taste_min_coverage (0.90)`, else `"muq_mulan"`.
  - `delete_unembedded_by_artist`: updates guard to `is_embedded = 0 AND maest_embedded = 0 AND muq_mulan_embedded = 0 AND muq_large_embedded = 0`.
  - `reset_embeddings(engine: Literal["all", "maest", "muq"] = "all")`:
    - `"muq"`: clears `muq_mulan_vectors` + `muq_large_vectors`, sets `muq_mulan_embedded=0, muq_large_embedded=0, muq_embed_source=NULL, is_embedded=maest_embedded` (preserves `maest_embedded`, `style_tags`, and non-local `bpm`/`camelot_key` when `maest_embedded=1`).
    - `"maest"`: clears `maest_vectors`, sets `maest_embedded=0, style_tags=NULL, is_embedded=CASE WHEN muq_mulan_embedded=1 OR muq_large_embedded=1 THEN 1 ELSE 0 END`.
    - `"all"`: clears all 3 stores and resets all embedded flags, `embed_source`, `muq_embed_source`, `style_tags`, `index_failures=0`, and non-local `bpm`/`camelot_key`.
  - `repair_missing_audio_features` & `Container.open_track_repository`: opens whichever active vector tables exist (`muq_mulan_vectors`, `muq_large_vectors`, `maest_vectors`) and merges `(bpm, camelot_key)` metadata across non-`None` stores instead of failing when legacy `track_vectors` is absent.
  - `get_embeddings_map(track_ids)`: reads `muq_mulan_vectors` (used by `DJSetHelper` as primary vector space).
  - **`muq_backfill_only` preview support:** Add `muq_backfill_only: bool = False` to `_query_scoped_index_candidates` (`track_repository.py:835-986`), `preview_index_queue` (`track_analytics_queries.py:298`), and `preview_index_queue_artist_tracks` (`track_analytics_queries.py:416`).
  - **SQLite `tracks.style_tags` JSON1 guard everywhere** (nested `CASE` ensures `json_type()` is never evaluated on invalid JSON; use **unaliased `tracks.style_tags`** in `track_repository.py` and `track_analytics_queries.py:list_artists_summary`, and `t.style_tags` only where `tracks t` is aliased):
    ```sql
    json_each(CASE WHEN json_valid(tracks.style_tags) THEN CASE WHEN json_type(tracks.style_tags) = 'array' THEN tracks.style_tags ELSE '[]' END ELSE '[]' END) je
    ```
    with `je.type = 'text' AND TRIM(je.value) != ''`.
  - Shared `_build_filter_where(search_filter)` used by both `find_by_filter_page(search_filter, *, offset=0)` and `count_by_filter(search_filter)` (`find_by_filter` delegates to `find_by_filter_page(..., offset=0)`).
  - `get_top_styles(limit=100)`: mirrors `get_top_genres` (`LIMIT 500`, cached in `_styles_cache["top_styles"]`, guarded by `epoch == self._cache_epoch`).
  - `CatalogAnalytics.styles`: top 30 styles, plus `muq_mulan_embedded_count`, `muq_large_embedded_count`, `muq_pending_count`.
  - `list_artists_summary(..., style: str | None = None)`: post-`GROUP BY` `HAVING MAX(CASE WHEN EXISTS (SELECT 1 FROM json_each(...) je WHERE je.type = 'text' AND LOWER(TRIM(je.value)) = LOWER(?)) THEN 1 ELSE 0 END) = 1` (sets `needs_python_filter = True`, preserves full-artist counts, leaves `list_artists_summary_by_names` untouched).
  - `find_taste_matches(approx=True)`: passes `style_filter=clean_style` into `SearchFilter(...)`, includes `clean_style` in `needs_post_filter`, and raises `candidate_limit` (and `_find_similar_in_store` `vector_limit` at `:1077`) up to `RERANK_MAX_CANDIDATES` (`3000`).
  - `get_track_taste_ranking` & `find_taste_matches`: accept `style_filter: str | None = None`, normalize in SQL & `_track_taste_ranking_cache` key.
- **`HybridSetRepository` (`backend/src/data/repositories/set_repository.py`) & `set_mapper.py`:**
  - Persist & hydrate `dj_sets.embedding_model`, adding `embedding_model = excluded.embedding_model` to `_SET_UPSERT_SQL` (`:24-38`) so re-analyzing `set-60b7f4e993b0` updates `'clap'` → `'muq_mulan'`.
  - `get_by_id()` (`:122-135`): forward `embedding_model=dj_set.embedding_model` into the reconstructed `DJSet(...)` and skip `self._vectors.get_vector(set_id)` when `dj_set.embedding_model != "muq_mulan"`.
  - `save()`: refuse `embedding_model != "muq_mulan"` with non-null `dj_set.embedding` **OR** any non-null `passage.embedding`.
  - `delete()`: skip LanceDB `delete_ids` on legacy `'clap'` sets.
  - `find_similar_sets()`: skip rows where `found.embedding_model != "muq_mulan"`.
  - Legacy `'clap'` sets return `embedding=None` and `passages` with `embedding=None` (all metadata/timestamps/exact IDs/`closest_matches_json` intact).

---

## 5. Pillar 3 — Local OpenMuQ Embedders & 6 GB VRAM Sequential Residency

### 5.1 Shared Helpers (`backend/src/data/ml/_muq_common.py`)
- Constants: `MUQ_SAMPLE_RATE = 24_000`, `MUQ_WINDOW_SECONDS = 10.0`, `MUQ_WINDOW_SAMPLES = 240_000`, `MUQ_MIN_TAIL_SAMPLES = 12_000` (0.5 s), `MUQ_MIN_PAD_SAMPLES = 24_000` (1.0 s).
- `prepare_muq_windows(audio: AudioBuffer) -> list[np.ndarray]`:
  - Reads `float32` mono PCM (validates `len(pcm_bytes) % 4 == 0` and non-empty).
  - Resamples to `24_000 Hz` via `soxr.resample(wav, audio.sample_rate, 24_000, quality="HQ")` as a fallback strictly when `audio.sample_rate != 24_000` (production `IndexCatalog`, `ImportLocalLibrary`, and `AnalyzeDJSet` decode natively at `24_000 Hz` via PyAV!).
  - Slices non-overlapping `240,000`-sample (10.0 s) windows; pops trailing slice `< 12,000` samples when `len(slices) > 1`; right-pads single clip `< 24,000` samples to `24,000`.
  - **Uniform Mean pooling** across windows of each track (matches L4 benchmark `uniform` winner 1:1 — do NOT use Peak-RMS on MuQ!).
- `patch_muq_configs(model) -> None`: defensively sets `config._attn_implementation = "eager"` on any sub-config lacking `_attn_implementation`.
- `finalize_unit_f32_vector(vec_tensor, expected_dim, label) -> EmbeddingVector`: casts to `float32`, checks `isfinite`, checks `norm > 1e-9`, L2-normalizes, returns `EmbeddingVector(dimension=expected_dim)`.
- `resolve_cuda_or_cpu(requested_device, logger) -> torch.device`.

### 5.2 `MuqMulanAudioEmbedder` (`backend/src/data/ml/muq_mulan_embedder.py`)
- Implements `IAudioEmbedder` (`512d`, `OpenMuQ/MuQ-MuLan-large`, pinned `revision=2e01c796b71dca71b45251384c04cd7b237c9020`).
- **Strict FP32** under `torch.inference_mode()` (ZERO `autocast(float16)`!).
- Audio forward: `model(wavs=batch_tensor)`.
- Text forward (`embed_text(query)`): `model(texts=[query.strip()])`, L2-normalized FP32 `512d`.
- Default `batch_size=8` on local GPU with validated mutable `.batch_size` property (`int >= 1`; rejects bool/`<= 0`, coerces `"auto"`? No — `JobManager` passes explicit `int`, leaving `.batch_size` cleanly typed `int`!), `reset_run_stats()`, `inference_stats()`, and OOM halving backoff `8 -> 4 -> 2 -> 1 -> CPU` (`torch.cuda.empty_cache()` ONLY on OOM / `offload_to_cpu()` / `close()`).
- Implements `offload_to_cpu()` (moves model to CPU RAM, `gc.collect()`, `torch.cuda.empty_cache()`, keeps weights warm so reload is ~0.25 s PCIe copy) and `close()`.

### 5.3 `MuqLargeAudioEmbedder` (`backend/src/data/ml/muq_large_embedder.py`)
- Implements `IAudioEmbedder` (`1024d`, `OpenMuQ/MuQ-large-msd-iter`, pinned `revision=0562a57814f6f8bbd9fdea0a25921a2fce1a841a`).
- **Strict FP32** under `torch.inference_mode()`.
- Audio forward: `out = model(batch_tensor, output_hidden_states=True)` → stack `out.hidden_states[-4:]` → mean across last 4 layers → mean across time axis (`dim=1`) → uniform window mean → L2-normalize `1024d`.
- `embed_text()` raises `NotImplementedError` (audio-only model).
- Default `batch_size=4` on local GPU with validated mutable `.batch_size` property (`int >= 1`), `reset_run_stats()`, `inference_stats()`, and OOM halving backoff `4 -> 2 -> 1 -> CPU`.
- Implements `offload_to_cpu()` and `close()`.

### 5.4 `MaestAudioEmbedder.offload_to_cpu()`, Shared Offload/Reload State Machine & `SetSegmenter`
- **All 3 embedders (`MuqMulanAudioEmbedder`, `MuqLargeAudioEmbedder`, `MaestAudioEmbedder`)** MUST track `_target_device: torch.device`, `_offloaded_to_cpu: bool = False`, and `_cpu_fallback_permanent: bool = False`:
  - `offload_to_cpu()` moves the model to CPU RAM, sets `_offloaded_to_cpu = True` (leaving `_cpu_fallback_permanent` unchanged), runs `gc.collect()` + `torch.cuda.empty_cache()`, and keeps weights warm for fast reload.
  - Permanent OOM fallback (when `chunk_len <= 1` fails on CUDA) sets `_cpu_fallback_permanent = True`, `_offloaded_to_cpu = False`, and `_device = cpu`.
  - `_ensure_loaded()` checks under `self._lock` whether `self._model is not None and self._offloaded_to_cpu and not self._cpu_fallback_permanent`; if so, reloads `self._model = self._model.to(self._target_device); self._device = self._target_device; self._offloaded_to_cpu = False` (preventing permanent CPU pinning or cross-device `RuntimeError`!).
- On `MaestAudioEmbedder`, preserve `init_melspectrogram()` before `.eval().to(device)` and strict FP32 invariants (mel buffers move safely with `.to(cpu)`/`.to(cuda)` once initialized).
- Update `SetSegmenter` (`backend/src/data/ml/set_segmenter.py`): `_SEMANTIC_SAMPLE_RATE = 24_000`, `_SEMANTIC_WINDOW_SECONDS = 10.0`.
- Export `MuqMulanAudioEmbedder`, `MuqLargeAudioEmbedder`, `MaestAudioEmbedder` from `backend/src/data/ml/__init__.py` (remove all CLAP exports).

### 5.5 6 GB VRAM Sequential GPU Residency & Mutual Exclusion Contract
- `MuQ-MuLan` (~2.65 GB) + `MuQ-large` (~1.33 GB) + `MAEST` (~0.35 GB) > 4.3 GB FP32 weights alone, so co-residency on a **6 GB GTX 1660 Super** will OOM.
- Add optional non-abstract `offload_to_cpu(self) -> None: return` and `close(self) -> None: return` defaults on `IAudioEmbedder` and `IStyleEmbedder` (pure stdlib).
- In `Container`, resolve `sequential_gpu_offload` **lazily** via lightweight `torch.cuda.is_available()` + `torch.cuda.get_device_properties(0).total_memory` (NEVER calling `HardwareProbe.probe()` / `ffmpeg -version` on lightweight CLI commands!) **ONLY** when `settings.gpu_sequential_offload_vram_gb > 0.0`, returning **`False`** on CPU-only hosts (`not cuda_available`) or when threshold `== 0.0` (default `12.0 GiB`: `True` on GTX 1660 Super 6 GB, `False` on L4 22 GB). Expose a shared `gpu_lock: asyncio.Lock` on `Container`.
- **Rules when `sequential_gpu_offload=True` (single atomic rule — no ambiguous `"OR"`):**
  - Introduce `container.gpu_lock: asyncio.Lock` held strictly in the **presentation/wiring layer** (`job_manager.py`, `local_reindex.py`, `routes/catalog.py`, and `_LockedIndexCatalogProxy` in `Container` — never acquired inside domain use cases, preventing `asyncio.Lock` non-reentrancy deadlocks!) across **`IndexCatalog`**, **`ImportLocalLibrary`**, **`AnalyzeDJSet`**, **`LocalReindexWorker`**, **`download-tracks`** auto-reindex, **`fetch-metadata`/`fetch-artist` auto-index** (via `_LockedIndexCatalogProxy(index_catalog, self.gpu_lock)` passed ONLY to `FetchCatalogMetadata` & `FetchArtistTracks` — leaving `container.index_catalog` unwrapped so network metadata fetches never block `VibeSearch` and callers never double-acquire!), and **`VibeSearch`**.
  1. **At the START** of `IndexCatalog.execute()` (including `maest_backfill_only` AND `muq_backfill_only`!) and `ImportLocalLibrary.execute()`, acquire `gpu_lock` and offload **all inactive embedders** (`audio_embedder`, `acoustic_embedder`, `style_embedder` as applicable) to CPU before loading the first model — prevents residual warm `MuQ-MuLan` from colliding with `MAEST`!
  2. Between embedders within a flushed batch (`MuQ-MuLan` → `MuQ-large` → `MAEST`), call `prev_embedder.offload_to_cpu()` before invoking the next embedder → peak CUDA VRAM stays **`<= 3.3 GB`**.
  3. **Concurrent `POST /api/vibe-search` guard:** When `sequential_gpu_offload` is `True`, perform a non-blocking `if container.gpu_lock.locked(): raise HTTPException(status_code=409, detail="GPU is busy with an active indexing/analysis job; retry once complete")`. When free, acquire `container.gpu_lock`, offload `acoustic_embedder` and `style_embedder` to CPU before running `MuQ-MuLan.embed_text()`, and release on exit.
  4. In `finally:` of each run, offload `MuQ-large` and `MAEST` (and `MuQ-MuLan` when `sequential_gpu_offload=True`) so VRAM isn't held idle.

---

## 6. Pillar 4 — Domain Contracts, `40/30/30 + SoftBPM` Fusion & Use Cases

### 6.1 Pure-Stdlib `backend/src/domain/similarity_math.py`
- `DomainMeans` (frozen validated dataclass):
  - `preview_mean: tuple[float, ...] | None`
  - `local_mean: tuple[float, ...] | None`
  - `global_mean: tuple[float, ...] | None`
  - `preview_count: int`
  - `local_count: int`
  - `min_samples: int = 16`
- `select_domain_mean(means: DomainMeans | None, embed_source: EmbedSource | None) -> tuple[float, ...] | None`:
  - **Symmetry guard (incl. degenerate `mean is None`):** Use domain-specific mean (`local_mean` for `'local_core'`/`'local_segment'`, `preview_mean` otherwise) **ONLY** when **ALL FOUR** hold:
    `means.preview_count >= means.min_samples` AND `means.local_count >= means.min_samples` AND `means.preview_mean is not None` AND `means.local_mean is not None`!
  - Otherwise, if `(means.preview_count + means.local_count) >= means.min_samples` and `means.global_mean is not None`, return `means.global_mean` (uniform global centering — never half-center only one domain!).
  - Otherwise return `None` (raw cosine fallback until catalog grows).
- `center_and_normalize(vec: Sequence[float], mean: Sequence[float] | None) -> tuple[float, ...] | None`:
  - If `mean is None`: normalize `vec` via `math.hypot(*vec)`.
  - If `len(vec) != len(mean)`: return `None`.
  - Compute `centered = tuple(v - m for v, m in zip(vec, mean, strict=True))`; return `None` if `math.hypot(*centered) <= 1e-9`; else return unit tuple.
- `dot_unit(a: Sequence[float], b: Sequence[float]) -> float`: `max(-1.0, min(1.0, math.sumprod(a, b)))`.
- `soft_bpm_bonus(ref_bpm: float | None, cand_bpm: float | None) -> float`:
  - Returns `0.05 * math.exp(-((abs(ref_bpm - cand_bpm) / 6.0) ** 2))` only when both BPMs are non-`None` and `math.isfinite`, else `0.0`.

### 6.2 Domain Entities & Interfaces
- `Track` (`domain/entities/track.py`): add `muq_mulan_embedded: bool = False`, `muq_large_embedded: bool = False`, `muq_embed_source: EmbedSource | None = None` (validated via `require_bool` and `VALID_EMBED_SOURCES`!). Keep `is_embedded` truthy whenever `embedding is not None or maest_embedded or muq_mulan_embedded or muq_large_embedded or explicit is_embedded=True`.
- `DJSet` (`domain/entities/dj_set.py`): add `embedding_model: Literal["muq_mulan", "clap"] = "muq_mulan"`.
- `SearchFilter` (`domain/entities/search.py`): add `style_filter: str | None = None` (`optional_str`), checked case-insensitively against `track.style_tags` inside `matches()`.
- `CatalogAnalytics` (`domain/entities/analytics.py`): add `StyleStat(style: str, track_count: int)`, `styles: tuple[StyleStat, ...] = ()`, `muq_mulan_embedded_count: int = 0`, `muq_large_embedded_count: int = 0`, `muq_pending_count: int = 0`.
- `domain/interfaces/repositories.py`:
  - Add frozen `MuqTrackEmbedding(track_id, mulan_vector=None, large_vector=None, embed_source="preview", bpm=None, camelot_key=None, genre=None)` (at least one vector non-`None`).
  - Keep abstract `ITrackReadStore.find_by_filter(search_filter)` **unchanged** (zero breakage for existing test fakes!).
  - Update `ITrackReadStore.resolve_index_candidate_ids` (`:405`) so `local_upgrade_only` skips only when `not reindex and track.muq_mulan_embedded and track.muq_large_embedded and track.maest_embedded and track.muq_embed_source == "local_core"`.
  - Update `ITrackReadStore.resolve_active_taste_model()` (`:523-525`) return literal/default to `"muq_mulan"` (replacing `"clap"`).
  - Add concrete `async def` defaults on `ITrackReadStore` for `find_by_filter_page(search_filter, *, offset=0)`, `count_by_filter(search_filter)`, `get_fully_embedded_ids(track_ids, *, require_local_core=False, require_maest=True, require_muq_large=True)` (default falls back to `get_embedded_ids`), `get_fully_embedded_local_paths(local_paths, *, require_local_core=False, require_maest=True, require_muq_large=True)` (default falls back to `get_embedded_local_paths`), `get_muq_pending_ids(...)`, `count_muq_pending(...)`, `count_muq_mulan_embedded()`, `count_muq_large_embedded()`, `get_all_models_pending_ids(limit, max_failures=3, *, exclude_local_path=True)`, `count_all_models_pending(...)`, `get_muq_mulan_vector_by_id(...)`, `get_muq_large_vector_by_id(...)`, `get_muq_mulan_vectors_by_ids(...)`, `get_muq_large_vectors_by_ids(...)`, `get_maest_vectors_by_ids(...)`, `get_muq_mulan_domain_means()`, `get_muq_large_domain_means()`, `find_similar_muq_mulan(...)` (**default delegates to `await self.find_similar(embedding, search_filter)`**), `find_similar_muq_large(...)`.
  - Add concrete `async def` default `upsert_muq_many(items)` on `ITrackWriteStore` and `engine: Literal["all", "maest", "muq"] = "all"` on `reset_embeddings`.
  - Add concrete `async def` default `get_top_styles(limit=100)`, optional `style: str | None = None` on `ITrackAnalyticsStore.list_artists_summary`, `style_filter: str | None = None` on `ITrackAnalyticsStore.get_track_taste_ranking` (`:617`) & `find_taste_matches` (`:640`), and `muq_backfill_only: bool = False` on `preview_index_queue` and `preview_index_queue_artist_tracks`.
  - Update `ColabExportSummary.engine: Literal["muq", "maest", "all", "clap"] = "muq"` (`:1321`) and `IColabWorkTracker.list_outstanding_track_ids(*, engines: Collection[Literal["muq", "maest", "all", "clap"]] | None = None)` (`:1342-1345`).

### 6.3 `DigSimilarTracks` — 3-Model `40/30/30 + SoftBPM` (`domain/use_cases/dig_similar_tracks.py`)
- `SimilarityModel = Literal["hybrid_3model", "hybrid_maest_mulan", "hybrid_maest_large", "maest", "muq_mulan", "muq_large"]`.
- `TrackMatch.similarity_score` stays strictly in raw cosine **`[-1.0, 1.0]`** (API converts to `0..100` via `similarity_percent`).
- `dedupe_versions: bool = True` using `canonical_base_song_key(artist, title)` across **every** similarity model (excluding same-song reference edits and keeping highest-scoring mix per song).
- **Stage A (Primary Pool):**
  - `pool_limit = min(500, max((effective.limit + 1) * 5, 150))` (and `max(pool_limit, (effective.limit + 1) * 10)` if `max_per_artist > 0`).
  - Priority: `MAEST` (`find_similar_maest`) → fallback `MuQ-MuLan` (`find_similar_muq_mulan`) → fallback `MuQ-large` (`find_similar_muq_large`) → else raise `TrackNotEmbeddedError`.
  - Drop `match.track.id == reference.id`.
- **Stage B (Query-Time Domain-Centered Fusion — when Stage A used `MAEST`):**
  - Fetch `ref_mulan`, `ref_large`, `mulan_means`, `large_means`, and pool vectors+sources via `get_muq_mulan_vectors_by_ids` / `get_muq_large_vectors_by_ids`.
  - Reference `embed_source` is taken directly from the fetched `(vec, src)` tuple (falling back to `reference.muq_embed_source` / `reference.embed_source`).
  - **Partial-backfill score-scale inversion guard (BOTH `< 50%` AND `50%–99%`):**
    - If `ref_mulan_c is None and ref_large_c is None`, usable MuQ coverage is `0%`.
    - Compute fraction of pool candidates with usable MuQ vectors (`mulan_c` or `large_c`). **If `< 50%` of the pool has MuQ coverage** (e.g., immediately after local-only backfill before the Colab L4 run!), **skip Stage B entirely** and return uniform raw `maest_01` scores with `similarity_model = "maest"`.
    - **If coverage is `50%–99%`:** **NEVER sort raw `maest_01` (`~0.90–0.98`) numerically against domain-centered `hybrid_*` (`~0.68–0.82`)!** Partition MuQ-hybrid candidates strictly ahead of any `maest`-only tail (sorting hybrids descending by hybrid score, and `maest`-only candidates descending by `maest_01` only to pad shortfall up to `effective.limit`).
  - For each hybrid-scored candidate `m` in pool:
    - `maest_01 = max(0.0, min(1.0, float(m.similarity_score)))`
    - `large_01 = (dot_unit(ref_large_c, cand_large_c) + 1.0) / 2.0` if both centered vectors exist, else `None`.
    - `mulan_01 = (dot_unit(ref_mulan_c, cand_mulan_c) + 1.0) / 2.0` if both centered vectors exist, else `None`.
    - `bpm_b = soft_bpm_bonus(ref_bpm, cand_bpm)`.
    - Score selection (clamped to `[0.0, 1.0]`):
      - If `large_01 is not None and mulan_01 is not None`: `min(1.0, 0.40 * maest_01 + 0.30 * large_01 + 0.30 * mulan_01 + bpm_b)`
      - Else if `mulan_01 is not None`: `min(1.0, 0.50 * maest_01 + 0.50 * mulan_01 + bpm_b)`
      - Else if `large_01 is not None`: `min(1.0, 0.50 * maest_01 + 0.50 * large_01 + bpm_b)`
      - Else: goes to the `maest`-only tail (raw `maest_01`).
  - Order `hybrids` (descending `(-score, track.id)`) followed by `maest_tail` (descending `(-maest_01, track.id)`) → apply `canonical_base_song_key` dedup → apply `max_per_artist` → slice `[: effective.limit]`.
  - **Returned `similarity_model`:** Derived from the **returned `picked` matches** (majority mode used, e.g., `"hybrid_3model"` if majority of picked matches used 3-way, else `"hybrid_maest_mulan"`, `"hybrid_maest_large"`, or `"maest"`).

### 6.4 Other Use Cases
- **`VibeSearch`:** calls `self._embedder.embed_text(text)` (`MuqMulanAudioEmbedder`) → `self._track_repository.find_similar_muq_mulan(embedding, search_filter or SearchFilter())`.
- **`AnalyzeDJSet`:** decodes passage core windows at **`sample_rate=24_000`** (`analyze_dj_set.py:265`), embeds via `MuqMulanAudioEmbedder`, searches `find_similar_muq_mulan`, builds `DJSet(..., embedding_model="muq_mulan")` persisted into `set_muq_mulan_vectors`.
- **`FindSimilarForSet`:**
  - `similar_tracks`: if `reference.embedding_model != "muq_mulan"`, return empty `matches=()` (never compare legacy `'clap'` passages against `muq_mulan_vectors`!). Otherwise search `find_similar_muq_mulan`.
  - `similar_sets`: if `reference.embedding_model != "muq_mulan"` or `reference.embedding is None`, raise `SetNotEmbeddedError("re-analyze this DJ set with MuQ-MuLan")`.
- **`DJSetHelper`:**
  - `suggest_next`, `find_bridge`, `auto_sequence`, `evaluate_sequence`: try **`muq_mulan`** vectors first; if the reference track(s) lack `muq_mulan` vectors (pre-backfill window!), fall back transparently to **`maest`** vectors (`get_maest_vector_by_id` / `find_similar_maest` / `get_maest_vectors_by_ids`).
  - `_hydrate_embeddings` hydrates from `get_embeddings_map()` (`muq_mulan_vectors`) when available, else `get_maest_vectors_by_ids()`. Never mix a `muq_mulan` vector and a `maest` vector inside the same pair/midpoint (`512 != 519` caught cleanly!).
- **`IndexCatalog`:**
  - Constructor accepts `audio_embedder` (`MuqMulanAudioEmbedder`), `acoustic_embedder: IAudioEmbedder | None = None` (`MuqLargeAudioEmbedder`), `style_embedder: IStyleEmbedder | None = None` (`MaestAudioEmbedder`), `sequential_gpu_offload: bool = False`.
  - `muq_backfill_only: bool = False` — mutually exclusive with `maest_backfill_only`, `artists`, `liked_only`, `prioritize_liked`, `local_upgrade_only`, and `reindex=True` (enforced across **all 5 boundaries**: `IndexCatalog`, `JobManager.start()`, `index-preview`, `index-preview/tracks`, and `pipeline_commands.py`; `maest_backfill_only` likewise rejects `reindex=True`). **`muq_backfill_only` explicitly allows `track_ids`** (`and not self._muq_backfill_only` at `index_catalog.py:237`), skipping any targeted track where `track.muq_mulan_embedded and track.muq_large_embedded` so complete tracks are never wastefully re-embedded:
    - Offloads `style_embedder` to CPU at start when `sequential_gpu_offload=True`.
    - Mirrors `maest_backfill_only` (`:174-180`): fetches all `count_muq_pending()` IDs when `has_backlog_gate` is true; prioritizes `local_first=True`.
    - Decodes `local_core` (`3 × 30 s`) @ `24 kHz` for tracks with `local_path`, and `preview` (`30 s`) @ `24 kHz` for preview-only tracks.
    - Skips Librosa BPM/key CPU stage.
    - Retains the `24 kHz` buffer tuple until BOTH `MuQ-MuLan` and `MuQ-large` finish (no premature `_embed_and_release` pop!), calling `offload_to_cpu()` between them when `sequential_gpu_offload=True`.
    - Persists via **`upsert_muq_many()`** and returns `count_muq_mulan_embedded()` (NOT `count_embedded()`) in `IndexResult.embedded_total`.
  - Normal full indexing (`is_embedded=0`, targeted `track_ids`, `local_upgrade_only`, `LocalReindexWorker` post-download auto re-embed):
    - Update `local_upgrade_only` skip check in `_CandidateSource` (`index_catalog.py:271-276`): skip a track ONLY when `not self._reindex and track.muq_mulan_embedded and (self._acoustic_embedder is None or track.muq_large_embedded) and (self._style_embedder is None or track.maest_embedded) and track.muq_embed_source == "local_core"`.
    - Offloads inactive embedders at start when `sequential_gpu_offload=True`.
    - Decodes **directly at `sample_rate=24_000`** via PyAV (`LOCAL_SAMPLE_RATE = 24_000` in `domain/audio_sampling.py` — zero `48k`→`24k` double-buffering, halves PCM RAM, and keeps `domain/` 100% pure stdlib! Librosa resamples `24k → 22.05k` and MAEST keeps its centered `30 s` local decode at `16_000 Hz` / resamples `24k → 16k` via `resample_poly(2, 3)`). Retains `buf_24k` until both MuQ embedders finish, then deletes before MAEST.
    - Embeds `MuQ-MuLan` → (offload) → `MuQ-large` → (offload) → `Discogs-MAEST`, persisting sequentially via **one `upsert_muq_many()` call** (updating `embed_source` with upgrade-only protection!) followed by `upsert_maest_many()`.
  - `maest_backfill_only=True`: offloads `audio_embedder` and `acoustic_embedder` at start when `sequential_gpu_offload=True`.
  - In `finally:`, when `sequential_gpu_offload=True`, offload `acoustic_embedder`, `style_embedder`, and `audio_embedder` to CPU.
- **`ImportLocalLibrary`:**
  - Accepts optional `acoustic_embedder` (`MuQ-large`) and `style_embedder` (`MAEST`) + `sequential_gpu_offload: bool = False`.
  - Skip check (`:163-173`) calls `get_fully_embedded_ids(..., require_local_core=True, require_maest=(self._style_embedder is not None), require_muq_large=(self._acoustic_embedder is not None))` AND `get_fully_embedded_local_paths(...)` with the same flags — NOT `get_embedded_ids`!
  - Decodes `3 × 30 s` `local_core` **directly at `sample_rate=24_000`** (plus non-spliced centered `30 s` window @ `16 kHz` for MAEST), extracts BPM/key, embeds all 3 models with sequential offload, and persists in **3 ordered steps** so brand-new local files are never silently dropped: (1) `upsert_many(metadata_tracks)` (`embedding=None`, with `bpm`/`key`/`local_path`), (2) `resolve_canonical_ids(...)`, (3) `upsert_muq_many(..., embed_source='local_core')` followed by `upsert_maest_many(...)` (when `style_embedder is not None`).

---

## 7. Pillar 5 — Colab Pilot v2 (`engine ∈ {"muq", "maest", "all"}`) & L4 Single-Decode `24 kHz`

### 7.1 `results_format.py`
- Remove CLAP `RESULT_FORMAT_VERSION` / `EXPECTED_MODEL_ID` / `EXPECTED_MODEL_REVISION`.
- Retain `MAEST_RESULT_FORMAT_VERSION = "digdeeper.colab_maest_result.v1"` for backward-compatible MAEST-only bundles.
- Add **`MULTI_RESULT_FORMAT_VERSION = "digdeeper.colab_multi_result.v2"`**:
  - Pinned constants:
    - `EXPECTED_MUQ_MULAN_MODEL_ID = "OpenMuQ/MuQ-MuLan-large"`
    - `EXPECTED_MUQ_MULAN_REVISION = "2e01c796b71dca71b45251384c04cd7b237c9020"`
    - `EXPECTED_MUQ_MULAN_DIMENSION = 512`
    - `EXPECTED_MUQ_LARGE_MODEL_ID = "OpenMuQ/MuQ-large-msd-iter"`
    - `EXPECTED_MUQ_LARGE_REVISION = "0562a57814f6f8bbd9fdea0a25921a2fce1a841a"`
    - `EXPECTED_MUQ_LARGE_DIMENSION = 1024`
  - Strict Pydantic v2 schema (`allow_inf_nan=False`):
    - Root: `format_version`, `engine` (`"muq" | "all"`), `manifest_sha256`, `manifest_track_count`, `models` dict (declaring ID, revision, dim, dtype=`"float16"`, pooling per included model), `preprocessing` (`sample_rate == 24000`, `window_seconds == 10`, `window_pooling == "uniform_l2"`, optional `maest.vit_precision in ("float16", "float32")`), `runtime`, `outcomes`.
    - **Per-engine strict outcome validation:**
      - `engine == "muq"`: `status == "ok"` MUST carry `muq_mulan_embedding` (512d, L2 norm `±0.02`) and `muq_large_embedding` (1024d, L2 norm `±0.02`), and MUST NOT carry `maest_embedding`.
      - `engine == "all"`: `status == "ok"` MUST carry `muq_mulan_embedding` (512d), `muq_large_embedding` (1024d), `maest_embedding` (519d, L2 norm `±0.02`), and `style_tags` (optional `bpm` + `camelot_key`).
    - `_prepare_and_validate_bundle_sync` validates **BOTH** `format_version == MULTI_RESULT_FORMAT_VERSION` **AND** `raw_payload.get("engine") == expected_engine`, rejecting legacy CLAP result payloads with a clear error message.

### 7.2 `worker.py`, `notebook_builder.py` & `notebooks/digdeeper_colab_index_pilot.ipynb`
- Engine dispatch: `engine ∈ {"muq", "maest", "all"}` in `_read_upload_metadata`, `_write_results_bundle_zip`, and CLI `--engine` choices (auto-detected from `batches_index.json`); update `main()` (`:2658`) default engine from `"clap"` → `"muq"`.
- Multi-embedder batch helper `_embed_batch_multi()`: retains decoded `24 kHz` buffer tuple across `WorkerMuqMulanEmbedder` + `WorkerMuqLargeEmbedder` (+ `WorkerMaestEmbedder` when `engine == "all"`) before freeing in `finally:` (replaces single-embedder `_embed_and_release` pop), emitting `MULTI_RESULT_FORMAT_VERSION` with `"engine"` + `"models": {...}` (plus `"preprocessing.maest"` for `"all"`). Both `WorkerMuqMulanEmbedder` and `WorkerMuqLargeEmbedder` pin `revision=` and apply `_attn_implementation = "eager"`.
- **Single-decode `24 kHz` path** (`"muq"` and `"all"`):
  - FFmpeg decodes once with **`-t 45` placed AFTER `-i pipe:0`** (output duration cap for non-seekable piped M4A/MP3 stdin):
    `-threads 1 -i pipe:0 -t 45 -vn -f f32le -acodec pcm_f32le -ac 1 -ar 24000 pipe:1`
    (preserves 5-hop SSRF redirect guard & 32 MiB payload cap).
  - Slices `10.0 s` (`240,000`-sample) windows, drops micro-tail `< 0.5 s` (`12,000`), uniform mean, strict **FP32** inference on both `MuQ-large` (`last_4`) and `MuQ-MuLan` (`audio_head`), `torch.isfinite` checks before & after L2 norm and after float16 cast.
  - For `"all"`: resamples `24k → 16k` in-memory via `scipy.signal.resample_poly(wav, 2, 3)` (`worker.py:1544-1551`) for `MAEST` (Mel FP32 / ViT FP16 on CUDA or FP32 on CPU, SHA-256 verified checkpoint) and `24k → 22.05k` via `soxr_lq` (`worker.py:542`) for Librosa BPM/key.
  - `"muq"` and `"maest"` skip Librosa completely.
  - **Bundle size note:** For `"all"` (`~2,055` floats/track), 18,046 tracks ≈ `~595 MB` uncompressed JSON (under `_MAX_ZIP_TOTAL_BYTES = 1 GiB` and ~3× DEFLATE under `512 MiB` upload cap). Use compact float16 shortest repr (`round(float(x), 6)`) safely within `NORM_TOLERANCE = 0.02` to cut JSON size further.
- **VRAM auto-tuning (`_resolve_auto_runtime_tuning`, `:74-110`):** explicit branches for `("muq", "maest", "all")` (remove legacy CLAP `else:` fallback):
  - `L4 / A100 (>= 20 GiB)`: `muq`/`all` → `(decode=32, ffmpeg=min(16, cpu), track_bs=32, gpu_bs=32)`; `maest` → `(decode=32, ffmpeg=min(16, cpu), track_bs=64, gpu_bs=64)`.
  - `T4 (>= 12 GiB)`: `muq`/`all` → `(decode=16, ffmpeg=min(16, cpu), track_bs=16, gpu_bs=16)`; `maest` → `(decode=16, ffmpeg=min(16, cpu), track_bs=32, gpu_bs=32)`.
  - All 2–3 models total ~4.0–4.6 GB FP32 weights, fitting easily co-resident on L4 (22–24 GB) with >17 GB activation headroom.
- **Notebook Step 2 (`notebook_builder.py`):**
  - Replace the `importlib.import_module` presence check with **`importlib.metadata.version()` version checks** (because Colab preinstalls `transformers` `4.5x`/`5.x`!). Run a pinned `pip install` for **`transformers==4.47.1`**, **`"huggingface-hub>=0.24.0,<1.0"`**, **`muq==0.1.0`**, **`soxr`**, **`maest-infer==0.2.0`** BEFORE any `import transformers`, while preserving Colab's preinstalled CUDA `torch`/`torchvision` compatibility (verify `torch.cuda.is_available()` after install).
  - Rename form variable `CLAP_BATCH_SIZE` → `GPU_BATCH_SIZE = 'auto'`.
  - Update `_collect_dependency_versions()` to record `muq`, `maest_infer`, `torchaudio`, `soxr`, `huggingface_hub`.

### 7.3 `exporter.py`, `bundle.py`, `importer.py`, `search_verify.py`, `benchmark.py`
- **`ColabEngine = Literal["muq", "maest", "all"]`** (`_normalize_engine()` — strict for new exports/uploads/imports).
- **`StoredColabEngine = Literal["muq", "maest", "all", "clap"]`** (`_normalize_stored_engine()` — used by ALL ledger/attribution read paths: `bundle.py:345, 376, 684, 717, 741, 791, 1053` and `routes/pilot.py:395`!).
- Fix `UploadBundleResult.engine: ColabEngine = "muq"` (`bundle.py:161`) and `BundleImportReport.engine: ColabEngine = "muq"` (`:222`), and make **both** `_LedgerManifestEntry.engine: StoredColabEngine | None = None` (`:172`) AND `_ExportGroupInfo.engine: StoredColabEngine | None = None` (`:181`). Pass `engine=None` explicitly in `_parse_upload_manifests`'s raw `.jsonl` branch (`bundle.py:1451-1461`); in `_save_manifest_ledger` (`bundle.py:412`), replace `else "clap"` with `export_group.engine if (export_group is not None and export_group.engine is not None) else "muq"`; fix single-JSON return in `_extract_result_payloads_with_meta` (`bundle.py:1534`) to read `obj.get("engine")`; and in `_prepare_and_validate_bundle_sync` (`bundle.py:1709-1725`), set `expected_engine = export_group.engine` **only** when `export_group is not None and export_group.engine is not None` (otherwise fall through to `index_engine`, then infer from `payloads[0]`: `MAEST_RESULT_FORMAT_VERSION` → `"maest"`, `MULTI_RESULT_FORMAT_VERSION` → `_normalize_engine(payloads[0].get("engine"))`, else raise `ValueError` rejecting legacy CLAP), and explicitly raise `ValueError(...)` if `expected_engine == "clap"`.
- Fix `db_manifests` (`bundle.py:1853-1856`) with optional `engine: StoredColabEngine | None = None` on `_LedgerManifestEntry`, passing `engine=db_export_group.engine if db_export_group is not None else None` (guarded against `None`).
- Replace binary `is_maest` dispatch across `bundle.py:1895-2265` with explicit 3-way `"maest"` / `"muq"` / `"all"` branches. For `engine="all"` imports (`:1940-2110`), chunk unique target `track_ids` by `batch_size`, run `upsert_muq_many` and `upsert_maest_many` on each chunk's respective subsets, and count **unique committed track IDs** (preventing `200%` progress double-counting and skewed `transfer_mb_per_1k_imported`).
- In `export_upload_bundle_from_repo`, call **`get_all_models_pending_ids(limit, max_failures, exclude_local_path=True)`** for `engine="all"` (never falling back to `is_embedded=0`!).
- **`list_outstanding_track_ids(engines: Collection[StoredColabEngine] | None = None)`** (`bundle.py:984-1020`): uses `e.engine IN (...)` so `reset-embeddings("muq")` checks `("muq", "all")`, `"maest"` checks `("maest", "all")`, and `"all"` checks `None` (blocking if any active/partial export incl. historical `'clap'` exists!).
- **Explicit per-engine SQL & Python predicates (fixes Round 1 C1/C2 & Round 2 R2-M1!):**
  - **Pending (export selection):**
    - `"maest"`: `maest_embedded = 0`
    - `"muq"`: `(muq_mulan_embedded = 0 OR muq_large_embedded = 0)` + exclude `source = 'local'` & non-blank `local_path`
    - `"all"`: `(muq_mulan_embedded = 0 OR muq_large_embedded = 0 OR maest_embedded = 0)` + exclude `source = 'local'` & non-blank `local_path`
  - **Completed (`_load_embedded_ids_readonly`, complement `AND` predicates!):**
    - `"maest"`: `maest_embedded = 1`
    - `"muq"`: `(muq_mulan_embedded = 1 AND muq_large_embedded = 1)`
    - `"all"`: `(muq_mulan_embedded = 1 AND muq_large_embedded = 1 AND maest_embedded = 1)`
  - Update `export_upload_bundle_from_repo`, `export_manifest_from_snapshot`, `export_batches_from_snapshot`, `benchmark.py:140, 160`, and **`export_failed_manifest`** (remove pre-loop default `engine="clap"` load at `exporter.py:387`! Load/cache `_load_embedded_ids_readonly(..., engine=res_engine)` per `res_engine`, explicitly reject legacy CLAP result payloads, add `MULTI_RESULT_FORMAT_VERSION` support, and re-verify blank `local_path` & `source != 'local'` for `"muq"`/`"all"` when `exclude_embedded_from` is supplied!).
- **Import protection (`bundle.py:1933-1940`, `importer.py:216-243`):**
  - `"muq"`: skip tracks with `muq_embed_source == "local_core"` OR `(muq_mulan_embedded == 1 AND muq_large_embedded == 1)`; do NOT skip tracks merely because `is_embedded == 1` (`maest_embedded == 1`)!
  - `"all"`: apply per-model guards — never overwrite `muq_embed_source == "local_core"` with preview MuQ vectors, and never overwrite existing `maest_embedded == 1` with duplicate MAEST if already complete, while still filling whichever model is missing!
  - `"maest"`: protect `maest_embedded == 1`.
  - Update `bundle.py:2251-2277` (`total_embedded`, `remaining`, `export_remaining`) to compute per-engine stats instead of binary `is_maest` vs `count_embedded()`.
- **No default `track_vectors` opens:** `importer.py`, `search_verify.py` (probe/verify each of `(maest_vectors/519, muq_mulan_vectors/512, muq_large_vectors/1024)` ONLY if present on disk, requiring `>= 1` active table, against its corresponding SQLite flag `maest_embedded` / `muq_mulan_embedded` / `muq_large_embedded` — replacing `is_embedded = 1` and hardcoded `len(vec) != 512`), `benchmark.py` (detect bundle engine, validate with `validate_maest_results` / `validate_multi_results`, open all 3 LanceDB handles, check engine-specific SQLite embedded flags, and pass matching `maest_backfill_only` / `muq_backfill_only` to `index_catalog.execute()`), and `Container.pilot_import_results*` MUST explicitly wire and connect all 3 active LanceDB handles (`muq_mulan_vectors`, `muq_large_vectors`, `maest_vectors`).

---

## 8. Pillar 6 — Presentation (API, `JobManager`, CLI, OpenAPI/TS Client)

### 8.1 FastAPI Schemas & Endpoints (`backend/src/presentation/api/`)
- **`job_schemas.py`:** Replace `CLAP` batch descriptions with integer GPU batch size; **coerce `""` and `"auto"` (case-insensitive) → `None`** (falls back cleanly to `settings.muq_mulan_batch_size`, preserving CLI/script backward compatibility with zero 422s!); add `muq_backfill_only: StrictBool = False` on `IndexJobParams`.
- **`job_manager.py`:**
  - Remove unconditional `container.clap_embedder` / `settings.clap_batch_size` (`:503, :506`).
  - `_TURBO_WINDOW_BATCH_SIZE`: replace `"auto"` with integer default / `None` (`settings.muq_mulan_batch_size`).
  - Forward `audio_embedder` (`muq_mulan_embedder`), `acoustic_embedder` (`muq_large_embedder`), `style_embedder` (`maest_embedder`), and `sequential_gpu_offload` in `factory_kwargs` (inspecting `self._index_factory` signature for spy/fake compatibility, incl. Turbo!).
  - Do not mutate shared singleton `.batch_size` with `"auto"`; pass integer override safely and restore in `finally:`.
  - Support `muq_backfill_only` sizing (`count_muq_pending`) and mutual-exclusion guards alongside `maest_backfill_only` (both mutually exclusive with each other and with `artists`, `liked_only`, `prioritize_liked`, `local_upgrade_only`, `reindex`).
  - In `_run_import_colab()`, ensure `muq_mulan_vectors.connect()`, `muq_large_vectors.connect()`, and `maest_vectors.connect()` run before `pilot_import_results_bundle()`.
- **`schemas.py` & `routes/catalog.py` & `routes/pilot.py`:**
  - `TrackDTO` & `track_payload`: add `muq_mulan_embedded: bool = False`, `muq_large_embedded: bool = False`, `muq_embed_source: EmbedSource | None = None`.
  - `_IndexQueueScopeFields`: add `muq_backfill_only: bool = False`.
  - `CapabilitiesResponse` (`GET /api/stats/capabilities`): `lastfm_configured`, `maest_model_id`, `maest_taste_min_coverage`, `muq_mulan_model_id`, `muq_large_model_id`, `active_taste_model: Literal["maest", "muq_mulan"]`.
  - `PilotStatusResponse` (`GET /api/pilot/status`): add `muq_pending: int = 0` (local-incl. total: `18,227`), **`muq_colab_pending: int = 0`** (Colab-eligible preview-only tracks: `count_muq_pending(exclude_local_path=True)`, `18,046`), `muq_mulan_embedded: int = 0`, `muq_large_embedded: int = 0`, `all_pending: int = 0` (Colab-eligible preview-only tracks missing any of the 3 models: `18,046`).
  - `PilotExportSummaryDTO`: `engine: Literal["muq", "maest", "all", "clap"] = "muq"` (read-compatible with historical `'clap'`).
  - `POST /api/pilot/export`: `engine: Literal["muq", "maest", "all"] = Query("muq")`, header `X-Pilot-Engine`.
  - `POST /api/reset-embeddings`: keep JSON body `ResetEmbeddingsRequest(confirm=...)` and add query param `engine: Literal["all", "maest", "muq"] = Query("all")` (backward-compatible with callers sending `{"confirm": true}`), forwarding `reset_embeddings(engine=engine)` and checking outstanding Colab exports via `list_outstanding_track_ids(engines=...)` (`("muq", "all")` / `("maest", "all")` / `None`, never hardcoded `engine="clap"`!).
  - `SetSummaryDTO` / `set_summary_payload` (`routes/sets.py`): expose `embedding_model: Literal["muq_mulan", "clap"] = "muq_mulan"` so `Mix` can clearly flag legacy `'clap'` sets (e.g. `set-60b7f4e993b0`) for re-analysis.
  - `POST /api/vibe-search`: when `sequential_gpu_offload` is `True` and `container.gpu_lock.locked()`, return HTTP **`409`** (preventing concurrent 6 GB VRAM OOM!); otherwise acquire `container.gpu_lock` and offload `acoustic_embedder`/`style_embedder` before `embed_text()`. Add `style: str | None = None` on `VibeSearchRequest`.
  - **All Dig Overhaul routes:**
    - `GET /api/catalog/styles?limit=200` → `StylesResponse(styles: list[StyleStatDTO])`.
    - `CatalogAnalyticsDTO` & `catalog_analytics_payload` (safe `getattr` defaults for fakes): add `styles: list[StyleStatDTO]`, `muq_mulan_embedded_count`, `muq_large_embedded_count`, `muq_pending_count`.
    - `GET /api/catalog/filter`: add `offset: int = Query(0, ge=0)`, `style: str | None = Query(None)`, return `FilterCatalogResponse(tracks, total, offset, limit)` with true SQL `COUNT(*)`.
    - `GET /api/catalog/taste-ranking`: add `offset: int = Query(0, ge=0)`, `style: str | None = Query(None)`, `active_taste_model: Literal["maest", "muq_mulan"]`; return HTTP **`422`** if `approx=True` and `offset > 0`; slice `[offset : offset + limit]` preserving MMR order; return `total_available`, `offset`, `limit` (keeping `total = len(matches)` for compatibility).
    - `GET /api/dig/{track_id}`: add `style: str | None = Query(None)`, `dedupe_versions: bool = Query(True)`, `similarity_model: Literal["hybrid_3model", "hybrid_maest_mulan", "hybrid_maest_large", "maest", "muq_mulan", "muq_large"]` (default `"maest"`, never `"clap"`!).
    - `GET /api/catalog/artists`: add `style: str | None = Query(None)`.
    - Strip whitespace-only `style` params to `None` in EVERY route!
    - `POST /api/catalog/index-preview` & `/index-preview/tracks`: accept and guard `muq_backfill_only` alongside `maest_backfill_only`.
- **CLI (`commands.py`, `pipeline_commands.py`, `pilot_commands.py`):**
  - `dig index --muq-backfill` (mutually exclusive with `--maest-backfill`, `--artists`, `--liked-only`, `--prioritize-liked`, `--local-upgrade-only`, `--reindex`).
  - `dig reset-embeddings --engine all|maest|muq` (displays engine-specific count + checks overlapping `"all"` Colab exports!).
  - `dig pilot export --engine muq|maest|all` and `dig pilot export-batches --engine muq|maest|all` (default `"muq"`).
  - `dig purge-legacy-clap-vectors [--apply]` (dry-run default, safely removes obsolete `track_vectors.lance` & `set_vectors.lance`).
  - Replace all remaining `CLAP` help strings and labels.
- **OpenAPI / TS Client:** Regenerate `frontend/src/api/schema.d.ts` (delete temp `openapi.json`), derive `DigResponse` and `FilterCatalogResponse` from generated `Schemas[...]` in `frontend/src/types/apiTypes.ts` (plus `StyleStat`, `StylesResponse`, `TasteRankingResponse`, `TrackDTO` MuQ fields), update `frontend/src/api/client.ts` (`api.styles(limit)`, `resetEmbeddings(confirm, engine?)`, strict `X-Pilot-Engine` parsing without silent `"clap"` coercion).

---

## 9. Pillar 7 — Frontend UI (3-Model Controls + Complete Dig Overhaul)

- **`Settings` (`settingsHelpers.ts`, `settingsStore.ts`, `Settings.tsx`):**
  - `SETTINGS_STORE_VERSION = 3`; keep `migrateSettings(persisted, version) === persisted` when `version >= 2` (defaults fill via `RawSettingsObjectSchema`). Register `digPageSize` and `digViewStyle` in `SettingsFieldSchemas`, `DEFAULT_SETTINGS`, `RawSettingsObjectSchema`, and re-export all constants/types from `settingsStore.ts`.
  - `05 / APPEARANCE` (alongside `Artists per page`): **`Dig page size`** (`25 · 50 · 75`, default `50`) and **`Dig view style`** (`Row · Compact · Grid`, default `Row`).
  - `07 / ENGINE & PROVIDERS`: read-only rows for **`Discogs-MAEST`** (`519d · FP32`), **`MuQ-large`** (`1024d · FP32`), **`MuQ-MuLan`** (`512d · FP32`), **`MAEST taste coverage gate`**, and **`Last.fm API Key`**.
- **`Pipeline.tsx`, `pipelineParams.ts`, `IndexAudioStage.tsx`:**
  - Replace `"CLAP window batch"` with **`"GPU batch size"`**.
  - Add **`Backfill MuQ Audio (N)`** preset button next to **`Backfill Discogs Styles (N)`** (clarifying tooltip: local backfill includes `local_path` HD tracks; Colab `engine="muq"` excludes them). In `pipelineParams.ts`, replace `"auto"` default/parser/`TURBO_DEFAULTS`/`"AUTO WINDOWS"`/`"Auto GPU"`/`"embed with CLAP"` (`default_: ""`, `TURBO_DEFAULTS.batch_size: "8"`, `placeholder="default (8 / 4) or positive int"`, `id="pipeline-gpu-batch"` in `IndexAudioStage.tsx`). Ensure `"muq-backfill"` preset sets `reindex: false`, `maest_backfill_only: false`, `muq_backfill_only: true` (and all other presets set `muq_backfill_only: false`). Update `clearBackfill` to clear **BOTH** `maest_backfill_only` and `muq_backfill_only` (and remove from `indexDirtyKeys`) whenever `artists` becomes non-blank OR any of `liked_only`, `prioritize_liked`, `local_upgrade_only`, OR `reindex` is set `true`!
  - Surface `muq_pending` cleanly in `PipelineFunnelTabs` Stage 3 when `eligible_pending == 0` so Stage 3 never looks empty before backfill.
  - Colab Step 1 engine selector (`aria-label="Colab embedding engine"`): **`MuQ (L4)` · `Discogs-MAEST` · `All 3 Models`** (default `"muq"`, `whitespace-nowrap px-2 text-[10px]` inside `overflow-x-auto` `.seg` so zero overflow at `390×844`!). Bind Step 1 `MuQ (L4)` pending count & `colabExportDisabled` to **`pilotStatus.muq_colab_pending`** (`18,046`, NOT `muq_pending` `18,227`!) and `All 3 Models` to `pilotStatus.all_pending`, while Local `Backfill MuQ Audio (N)` uses `analytics.muq_pending_count` (`18,227`). Update Step 1 metadata chips for L4/T4 `24 kHz`.
  - Colab Step 3 progress counts: `MAEST: X embedded · Y pending`, `MuQ-MuLan: X`, `MuQ-large: X`, `Colab all pending: Z`.
  - Exports list badges: `"MUQ"`, `"MAEST"`, `"ALL"`, and read-only historical `"CLAP"`.
- **`TrackRow`, `LocalBadge` & `PaginationBar` (`frontend/src/components/ui.tsx`, `IndexQueuePreviewPanel.tsx`):**
  - `LocalBadge` (`ui.tsx:277-315, 650-653, 664`) and `IndexQueuePreviewPanel.tsx:995-999`: read `track.muq_embed_source ?? track.embed_source` so newly downloaded or upgraded tracks display `"LOCAL HD"` accurately instead of staying stuck on `"LOCAL"`.
  - `TrackRow`: add `variant?: "row" | "compact" | "grid"` (default `"row"`). **CRITICAL:** Extract `styleTags` container **OUTSIDE** the play `<button>` into a sibling `<div>` across all 3 variants so clickable pills are valid HTML calling `e.stopPropagation(); navigate(\`/dig?mode=vibe&style=${encodeURIComponent(tag)}\`)`. Use `min-w-0` (NOT `min-w-[160px]`) in `compact` and `grid` variants so `390×844` cards never overflow horizontally!
  - Add `PaginationBar({ page, totalPages, totalItems, pageSize, shownCount, onPageChange, disabled })` (`Showing A–B of N`, `< PREV`, `Page X / Y`, `NEXT >`).
- **`Dig.tsx`:**
  - `ActiveModelPill`: `"hybrid_3model"` → **`MAEST + MuQ + MuLan`**, `"hybrid_maest_mulan"` → **`MAEST + MuLan`**, `"hybrid_maest_large"` → **`MAEST + MuQ`**, `"maest"` → **`Discogs-MAEST`**, `"muq_mulan"` → **`MuQ-MuLan`**, `"muq_large"` → **`MuQ-large`** (zero `"clap"`!).
  - Vibe copy: **`MuQ-MuLan text search + filters`**.
  - **`FOR YOU`:** `digPageSize`, `forYouPage`, `forYouStyle` in `queryKey`, `STYLE (MAEST)` `<select>`, `<PaginationBar />`, CSS Grid outside `VirtualList` when `digViewStyle === "grid"` (`estimateSize={42}` for `"compact"`, `60` for `"row"`).
  - **`VIBE & CATALOG`:** replace hardcoded `60`/`30` with `digPageSize`, `<PaginationBar />` **only for Catalog Filter results** (not Vibe Search!), `STYLE (MAEST)` `<select>` + top-14 quick-style chips (`overflow-x-auto` / `flex-wrap`), CSS Grid outside `VirtualList` in `"grid"` mode. Add `style: string` on **both** branches of `SubmittedVibeRequest` (`kind: "vibe"` and `kind: "filter"`). Render a clear retryable notice on HTTP `409` ("GPU busy indexing/analyzing — retry once complete").
  - **`MATCH A TRACK`:** optional `STYLE (MAEST)` `<select>` and 6-way model pill.
  - **URL hydration & `RESET`:** Key URL-hydrated filter/page state against `urlFilterKey` (like `IndexQueuePreviewPanel.tsx:110-126`) so navigating to `/dig?mode=vibe&style=Psy-Trance` while already mounted refreshes inputs/results cleanly; `RESET` removes `style`, `camelot`, `bpm_min`, `bpm_max` from URL `searchParams`. Keep all page resets inside event handlers (NO `setPage(1)` in `useEffect` — satisfies `eslint-plugin-react-hooks` v7.1.1!).
- **`Dashboard.tsx`:** Upgrade `TopGenres` → `TopStyles` checking **`(analytics?.styles?.length ?? 0) > 0`** (NOT `?? []`!), falling back to `analytics?.genres ?? []` (`TOP GENRES`, never navigating a fallback genre to `?style=...`!). Widen label column `w-[104px] sm:w-[132px]`.
- **`Library.tsx`:** `ArtistsHub` prefers `api.styles(200)` **only when `styles.length > 0`** (`ALL STYLES` sending `style` param), else `ALL GENRES`. Omit/clear `genre` (`genre: undefined`) forwarded into `BULK CLEANUP` (`ArtistCleanupPanel.tsx`) whenever `ALL STYLES` is active!
- **`Mix.tsx`:** Display a clear legacy `"CLAP"` badge / re-analyze banner on any saved DJ set where `embedding_model === "clap"` (e.g., `set-60b7f4e993b0`) prompting re-analysis with `MuQ-MuLan`.
- **`ArtistPreviewModal.tsx`:** Add `muq_mulan_embedded: false, muq_large_embedded: false, muq_embed_source: null` to stub `Track`.
- **`App.tsx`:** Add BOTH `["styles"]` and `["capabilities"]` to `CATALOG_INVALIDATION_KEYS`.

---

## 10. Post-Implementation Rollout Sequence (User-Executed After Code Merge)

1. Server restarts cleanly on SQLite **`v7`** (`18,227` `maest_embedded=1` + `is_embedded=1` stay 100% live immediately; legacy CLAP `set_passages.embedding` nulled cleanly).
2. Run local MuQ backfill on the **`181` `local_core`** tracks (`dig index --muq-backfill` or Pipeline button, prioritized local-first; ~2–3 min on GTX 1660 Super with sequential offload). Note: during this pre-Colab window, `DigSimilarTracks` stays cleanly on uniform `maest` (`< 50%` pool MuQ coverage guard!).
3. Export Colab L4 bundle (`engine="muq"` → excludes the `181` `local_path` tracks → packages `18,046` preview tracks), run `notebooks/digdeeper_colab_index_pilot.ipynb` on **L4** (~45–55 min single `24 kHz` decode), and import results zip via Pipeline UI (`MAEST + MuQ + MuLan` flips live automatically once pool coverage `>= 50%`!).
4. Optionally re-analyze the 1 saved DJ set (`set-60b7f4e993b0`) in `Mix` using `MuQ-MuLan`.
5. Optionally run `dig purge-legacy-clap-vectors --apply` once verified to reclaim obsolete `track_vectors.lance` & `set_vectors.lance` disk space.

---

## 11. Verification & Acceptance Criteria

- Pure-domain AST purity (`test_domain_purity.py` unmodified).
- Unit/integration tests for `similarity_math.py` (`DomainMeans` symmetry guard incl. degenerate `mean is None`, `soft_bpm_bonus` `isfinite`, zero-norm/dim-mismatch), `DigSimilarTracks` (`40/30/30`, `50/50` fallbacks, `< 50%` partial-backfill `maest` guard, `picked`-derived `similarity_model`, `canonical_base_song_key` dedup), `VibeSearch` (`MuQ-MuLan` + `409` busy-GPU guard), `DJSetHelper` (`muq_mulan` + `maest` fallback), `AnalyzeDJSet` (`24 kHz`) / `FindSimilarForSet` (legacy `'clap'` isolation), `IndexCatalog`/`ImportLocalLibrary` (`sequential_gpu_offload` start + inter-stage handoff + reload from CPU + permanent fallback, direct `24_000 Hz` decode, new-track `upsert_many` metadata + `upsert_muq_many` + `upsert_maest_many`, `muq_backfill_only` backlog-gate & `count_muq_mulan_embedded` return).
- SQLite `v6 → v7` migration test preserving `is_embedded=1` on `maest_embedded=1` rows, nulling `'clap'` `set_passages.embedding` while keeping metadata, and leaving `colab_exports` `'clap'` rows intact.
- LanceDB tests for `_select_pq_sub_vectors(1024)==64`, `embed_source` required guard when `include_embed_source=True`, `compute_domain_means`, `fetch_vectors_with_sources`, and `_vector_epoch` cache discipline (metadata writes & likes/heard do NOT rescan; `delete_vectors_by_ids` DOES bump `_vector_epoch`).
- Guarded `json_each` malformed-JSON tests, `_track_taste_ranking_cache` MMR order + `engine` key + `_write_heard_flag` clearing, `approx=True` `style_filter` `3000` recall, `list_artists_summary(style=...)` post-`GROUP BY`.
- Colab Pilot v2 tests for `digdeeper.colab_multi_result.v2` per-engine validation, `engine ∈ {"muq", "maest", "all"}`, `local_path` exclusion (incl. `export_failed_manifest`), `muq_embed_source == "local_core"` protection, historical `'clap'` `colab_exports` readability, `db_manifests` `engine` preservation, `list_outstanding_track_ids` `"all"` overlap, `worker.py` `-t 45` after `-i pipe:0` on real M4A bytes, `importlib.metadata.version()` `transformers==4.47.1` pin in regenerated notebook, and `search_verify.py` multi-dim checks.
- API & CLI tests for all new/updated endpoints, `422` on `approx=True + offset > 0`, `409` on busy-GPU `vibe-search`, whitespace `style="   "`, `api_fakes.py` parity.
- Frontend Vitest tests (`settingsStore v2→v3`, `SettingsFieldSchemas`, `TrackRow` non-nested pills + variants + `min-w-0`, `PaginationBar`, `Dig` pagination/CSS grid/`urlFilterKey` re-hydration/`RESET`/6-way pill, `Dashboard` `TOP STYLES` empty-array fallback, `Library` `ALL STYLES` clearing `BULK CLEANUP` `genre`, `Pipeline` `Backfill MuQ Audio` + `clearBackfill` on all 5 flags incl. `reindex` + 3-way Colab toggle + legacy `"CLAP"` badge, `Settings` 3-model capabilities, `apiClient` `X-Pilot-Engine`, all 14 updated fixture files).
- Playwright E2E (`@pytest.mark.browser`) at `1440×900` desktop & `390×844` mobile with zero horizontal overflow + screenshot visual inspection (saving to repo `tmp/` or `DIGDEEPER_CAPTURE_SCREENSHOT_DIR`, never hardcoded brain path!).
- Full Gate 4 + Gate 5 documentation sync.
