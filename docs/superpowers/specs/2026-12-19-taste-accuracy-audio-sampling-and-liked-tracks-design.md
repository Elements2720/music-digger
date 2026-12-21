# Taste Accuracy, 3-Zone Local Audio Sampling, Peak-RMS Pooling, Liked Tracks, 3-Stage Pipeline Console & Dogfood UI Fixes — Design Spec

**Date:** 2026-12-19
**Status:** Audited (Round 3 APPROVED) — Ready for User Approval
**Scope:** Backend (`domain`, `data`, `presentation`, `colab_pilot`), SQLite Schema (`v3 → v4`), OpenAPI Contract, React Frontend (`frontend/src/` incl. 3-Stage `/pipeline` Console & Cross-View Dogfood QA UI Fixes), CLI (`dig`)

---

## 1. Intent & Why

Auditing the live taste pipeline revealed three structural flaws causing inaccurate recommendations and artist taste scores — especially for extended club, trance, melodic techno, and progressive house tracks:

1. **Full local and downloaded audio files are ignored or under-sampled:**
   - `ImportLocalLibrary` (`backend/src/domain/use_cases/import_local_library.py`) decodes a single `30.0 s` slice starting at `40%` of duration, frequently landing in a mid-track breakdown and never reaching `ClapAudioEmbedder`'s `> 45.0 s` RMS energy gate.
   - `DownloadTracks` (`backend/src/domain/use_cases/download_tracks.py`) saves `local_path` without re-embedding, so downloaded tracks remain represented by their old `30 s` Apple preview vector.
   - `IndexCatalog._decode_track_audio` (`backend/src/domain/use_cases/index_catalog.py`) checks `if track.preview_url is None and track.local_path:`, so even manual `Re-index track` re-fetches the `30 s` preview instead of reading the full local file on disk.
   - Re-indexing ignores `source = 'local'` rows in default candidate SQL and provides no way to identify which embedded tracks came from `30 s` previews vs. multi-zone local audio.
2. **Online `30 s` previews pool all three `10 s` CLAP windows with equal weight:**
   - `ClapAudioEmbedder._split_into_windows` (`backend/src/data/ml/clap_embedder.py`) only activates energy gating above `45.0 s`, and `WorkerClapEmbedder._split_into_windows` (`backend/src/data/colab_pilot/worker.py`) uses pure duration weights everywhere.
   - When an Apple preview contains a quiet breakdown/vocal intro followed by a drop, the breakdown dilutes the track vector equally with the drop.
3. **Taste seeds and artist scores are diluted by artist-level granularity and variant bloat:**
   - Likes only exist at the **artist** level (`liked_artists`), so liking Armin van Buuren pulls hundreds of catalog rows (`[Intro Edit]`, `[Mixed]`, `[Live]`, interludes, and 6+ remixes of the same track) into the taste seed matrix despite `1 / sqrt(N)` attenuation.
   - Artist taste badges (`% taste`) use a plain arithmetic mean across every embedded track, allowing quiet intros/interludes/acoustic cuts to drag down strong club producers.

This spec fixes all three pillars together while staying strictly backward-compatible with existing 512-dim `laion/clap-htsat-unfused` LanceDB vectors (no forced full-catalog wipe).

---

## 2. Goals, Non-Goals & Anti-Goals

### Goals
- Always prefer verified local audio (`local_path`) over `preview_url` during indexing and re-indexing, falling back cleanly to `preview_url` if a local file is missing or unreadable.
- Sample full local/downloaded tracks using **3-Zone Core Sampling (`3 × 30.0 s` = `90.0 s`, centered at `25% / 50% / 72%`)** so embeddings cover intro-to-drop, mid-track groove, and second peak in ~17.3 MB RAM/track while feeding the **highest-RMS single `30 s` zone** to BPM/key extraction.
- Track embedding origin (`embed_source`: `'preview' | 'local_core' | 'local_segment' | NULL`) in SQLite (`SCHEMA_USER_VERSION = 4`), expose a count of upgradeable local/downloaded tracks, and provide 1-click upgrade in `/pipeline` and `dig index --upgrade-local`.
- Automatically re-embed newly downloaded tracks (inline at the end of batch `download-tracks` jobs; asynchronously via a bounded background worker for single-track downloads when enabled by the user setting `autoReindexOnDownload`, default `true`).
- Apply **Peak-RMS energy-weighted window pooling** to all multi-window audio (`>= 2` windows, including `30 s` previews and `90 s+` local core samples) identically in both `ClapAudioEmbedder` and Colab `WorkerClapEmbedder`.
- Filter non-core variants (`< 90 s`, intros, outros, interludes, acoustic, live, mixed cuts, etc.) and deduplicate same-song versions during bulk `liked_artists` seed expansion, with an empty-artist fallback.
- Score artists using **Top-50% representative scoring** (after non-core variant filtering with empty-artist fallback) instead of a flat mean across all filler.
- Add **track-level likes (`liked_tracks`, `♥ Like Track`)** weighted at `3.0×` by default, exempt from variant filtering, version dedup dilution, and per-artist diminishing-return caps, protected from cleanup, and usable as snowball discovery roots.
- Redesign `/pipeline` from the ground up into a calm **3-Stage Pipeline Console** (`1. ADD MUSIC` → `2. FETCH TRACKS` → `3. INDEX AUDIO` with unified `Local PC (GPU)` / `Google Colab (T4)` modes, 1-click scope presets including `Upgrade Local Audio (N)`, zero-pending smart cross-stage guidance, Stage 2 deep-link to `/library?tab=seeds`, `<details>` progressive disclosure with `TURBO MODE` above hardware knobs and conditional `Allow missing genre`, and an auto-collapsing `LiveRunBar`), avoiding throwaway edits to the legacy Pipeline form.
- Resolve verified live **Dogfood QA (`1440×900` Desktop & `390×844` Mobile)** UI/layout defects across `/dig`, `/library`, `/`, `/mix`, and `PlayerDock` (unlayered `.filter-field` collision crushing `GENRE` under `MIN YEAR`, `ELECTRONIC` pill border overflow, `TASTE: AUTO (BOTH)` truncation, duplicate `+ + FETCH MORE`, `ArtistModal` pagination clarity/borders, `Seeds & Blacklist` purge chrome/checkbox alignment, Dashboard BPM histogram `Unknown` distortion / `100%` rounding / `1 sets` pluralization, `FOR YOU` toggle borders, `Mix` passage alignment, mobile tab scroll cues, and `PlayerDock` `Tempo`/`Key` alignment).

### Non-Goals
- Replacing `laion/clap-htsat-unfused` or migrating LanceDB vector schema/dimensions (existing vectors remain immediately searchable alongside newly embedded vectors).
- Full-track `10 s`-window scanning across entire 7–10 minute tracks (rejected for 4–6× higher GPU/disk cost).
- Per-track liking directly inside external live-preview modals (tracks must exist in the local catalog first).
- Modifying `DownloadTracks.download_one` / `download_many` to touch LanceDB or load CLAP (must keep `backend/scripts/bench_download_pipeline.py` zero-LanceDB and instant).
- Adding any new Python or npm third-party dependencies.

### Anti-Goals
- Never write remote `30 s` previews to disk or hold full decoded catalogs in RAM.
- Never let `backend/src/domain/` perform filesystem I/O (including `Path.is_file()`), DB queries, or non-stdlib imports (`test_domain_purity.py` must pass untouched).
- Never break the `idx_tracks_reindex_queue` `EXPLAIN QUERY PLAN` invariant in `HybridTrackRepository._build_index_candidates_sql`.
- Never clutter `TrackRow` exterior with a new inline `Like` button (keep only `↗ iTUNES`, `Builder` sequence controls, and `< lg` / focus-visible `⋯` trigger; show only a subtle read-only `♥` badge when liked).
- Never silently fail or block the FastAPI response if a single-track download triggers `auto_reindex` while a pipeline job holds `catalog_write_lock`.

---

## 3. Constraints

- **Zero new dependencies** (Python `backend/pyproject.toml` and frontend `frontend/package.json` unchanged).
- **Pure domain layer:** `backend/src/domain/` imports only Python standard library modules (`test_domain_purity.py` enforces this via AST).
- **CLAP checkpoint:** Keep `laion/clap-htsat-unfused` (512-dim, float16 LanceDB, `48 kHz` mono float32 PCM). Never switch to `laion/larger_clap_music`.
- **Hardware budgets:**
  - CPU: AMD Ryzen 5 5600X (6C/12T), `ANALYSIS_MAX_WORKERS=6`, `codec_context.thread_count = 1`, worker BLAS/OpenMP pinned to `1`.
  - GPU: NVIDIA GTX 1660 Super (6 GB VRAM), FP16 CUDA `torch.inference_mode()` + `autocast`, `CLAP_BATCH_SIZE=auto`.
  - RAM: 16 GB DDR4. A `90 s` mono float32 buffer is `90 × 48,000 × 4 = 17.28 MB` (~3× a `30 s` preview). When `local_upgrade_only=True`, cap `decode_queue` and `embed_queue` to `min(self._queue_maxsize, 16)`.
- **Ruff & Audio invariants:** Keep `SIM118` ignored in `backend/pyproject.toml` and native `<audio>` in `playerStore.ts`.
- **iTunes rate limit:** No additional iTunes requests introduced by any pillar (all discovery/taste/like work is local SQLite/LanceDB or existing Deezer graph).
- **Existing SQLite `tracks` safety:** Preserve `COALESCE`/`NULLIF` guards for `bpm`/`camelot_key`, LanceDB-before-SQLite atomicity in `upsert_many()`, and `ON DELETE CASCADE` on `liked_tracks`.

---

## 4. Approaches Considered & Chosen

### Pillar 1 — Local & Downloaded Audio Sampling Strategy
| Approach | Trade-off | Decision |
|---|---|---|
| **A. 3-Zone Core Sampling (`3 × 30.0 s` @ `25% / 50% / 72%` = `90 s`)** | ~17.3 MB RAM/track; covers first drop, midpoint, and second peak; triggers RMS weighting across 9 CLAP windows; sends highest-RMS single `30 s` zone to BPM/Key so CPU time stays identical to today with zero splice artifacts. | **Chosen by user** |
| B. Full-Track Streaming Scan (`10 s` windows over entire file) | 100% file coverage, but 4–6× slower on GPU/disk for 7–10 min extended mixes and heavier queue memory footprint. | Rejected |

### Pillar 3 — Taste Seed Hygiene & Granularity
| Approach | Trade-off | Decision |
|---|---|---|
| **1. Automatic variant hygiene + version dedup + Top-50% artist score** | Immediately removes intro/outro/interlude noise and remix inflation without schema changes, but still relies strictly on artist-level likes. | Rejected (subset) |
| **2. All of (1) + Track-Level Likes (`liked_tracks`, `♥ Like Track`)** | Adds one tiny SQLite table + API/UI surface, giving surgical `3.0×` weighting for specific favorite tracks without pulling 400 tracks from one artist into seeds. | **Chosen by user** |

### Pillar 2 — Energy Pooling Math (Builder Call)
- **Chosen:** Peak-RMS quadratic weighting (`gate = 0.10 if ratio < 0.35 else ratio ** 2`, bypassed to duration-only when `max_rms <= 1e-6` or `min_rms / max_rms >= 0.75`).
- **Why not median-RMS?** On a `30 s` preview (3 windows) with two quiet breakdown/intro windows and one drop (e.g. `[0.05, 0.05, 0.50]`), `median_rms` equals the quiet level (`0.05`), so it caps the drop at `2.0×` vs. quiet `1.0×` (`2:1` instead of down-weighting quiet windows to `0.1×`). Referencing `max_rms` always anchors the energy peak properly on 3 windows as well as 9 windows.

---

## 5. Detailed Design

### 5.1 Pillar 1 — Multi-Zone Local Audio Sampling, `local_path` Priority, `embed_source` & Post-Download Re-embed

#### Pure-Domain Module: `backend/src/domain/audio_sampling.py`
Stdlib-only (`array`, `math`, `pathlib`, `typing`, relative imports):
- `EmbedSource = Literal["preview", "local_core", "local_segment"]`
- `VALID_EMBED_SOURCES: Final[frozenset[str]] = frozenset({"preview", "local_core", "local_segment"})`
- `LOCAL_CORE_ZONE_SECONDS: Final[float] = 30.0`
- `LOCAL_CORE_TOTAL_SECONDS: Final[float] = 90.0`
- `LOCAL_CORE_CENTERS: Final[tuple[float, float, float]] = (0.25, 0.50, 0.72)`
- `LOCAL_SAMPLE_RATE: Final[int] = 48_000`
- `compute_local_core_zones(duration_seconds: float | None, *, zone_seconds: float = LOCAL_CORE_ZONE_SECONDS) -> tuple[TimeRange, ...]`:
  - `zone_seconds <= 0` or non-finite raises `ValueError`.
  - `duration_seconds is None`: returns `(TimeRange(0.0, round(zone_seconds * 3.0, 3)),)`.
  - `duration_seconds <= 0` or non-finite raises `ValueError`.
  - `duration_seconds <= zone_seconds * 3.0`: returns `(TimeRange(0.0, max(round(duration_seconds, 3), 0.001)),)`.
  - `duration_seconds > zone_seconds * 3.0`:
    - `d = float(duration_seconds)`
    - `s0 = max(0.0, min(0.25 * d - 0.5 * zone_seconds, d - 3.0 * zone_seconds))`
    - `s1 = max(s0 + zone_seconds, min(0.50 * d - 0.5 * zone_seconds, d - 2.0 * zone_seconds))`
    - `s2 = max(s1 + zone_seconds, min(0.72 * d - 0.5 * zone_seconds, d - zone_seconds))`
    - Return 3 strictly non-overlapping `TimeRange(round(s, 3), round(s + zone_seconds, 3))` instances inside `[0, d]`.
- `compute_buffer_rms(buffer: AudioBuffer) -> float`:
  - Uses `array.array("f")` (byteswap if big-endian; truncate trailing `< 4` bytes safely).
  - Treats `NaN` as `0.0`, `+Inf` as `1.0`, `-Inf` as `-1.0` to match `ClapAudioEmbedder` numeric handling.
  - Uses `math.sumprod(vals, vals)` -> `math.sqrt(sum_sq / n)` (`0.0` if empty).
- `async def decode_local_core_audio(audio_decoder: IAudioDecoder, path: Path, duration_seconds: float | None, *, sample_rate: int = LOCAL_SAMPLE_RATE, channels: int = 1) -> tuple[AudioBuffer, AudioBuffer]`:
  - Computes zones with `compute_local_core_zones(duration_seconds)`.
  - Iterates zones and awaits `audio_decoder.decode_segment(path, zone, sample_rate=sample_rate, channels=channels)`.
  - If a zone raises `(AudioDecodeError, OSError)` (e.g. truncated file past EOF): logs a debug warning and continues to remaining zones. If **zero** zones succeed, re-raises the first captured exception.
  - Note: when `duration_seconds is None`, a single `(0.0, 90.0)` call executes; PyAV returns whatever audio exists up to `90.0 s`.
  - Picks `feature_buffer` as the decoded zone with highest `compute_buffer_rms(buf)` (ties keep the earliest zone).
  - Constructs `embed_buffer` by concatenating `pcm_bytes` of all decoded zones (or reuses the single buffer directly if `len(decoded) == 1`).
  - Returns `(embed_buffer, feature_buffer)`.

#### `Track` Entity (`backend/src/domain/entities/track.py`)
- Add `embed_source: EmbedSource | None = None` to `Track`.
- Validate in `__post_init__`: `None` or member of `VALID_EMBED_SOURCES` (else `ValueError`).
- Keep `with_embedding(embedding: EmbeddingVector, *, embed_source: EmbedSource | None = None) -> Track`:
  - Preserves existing signature compatibility (callers omitting `embed_source` retain `self.embed_source`).
  - When `embed_source` is passed, validates it and sets it alongside `embedding` and `is_embedded=True`.

#### Local-First Decoding in `IndexCatalog` (`backend/src/domain/use_cases/index_catalog.py`)
- Helper `async def _decode_track_audio(audio_decoder, track, *, allow_preview_fallback: bool = True) -> tuple[AudioBuffer, AudioBuffer, EmbedSource]`:
  1. If `track.local_path`:
     - Try `embed_buf, feat_buf = await decode_local_core_audio(audio_decoder, Path(track.local_path), track.duration_seconds)` -> return `(embed_buf, feat_buf, "local_core")`.
     - On `(AudioDecodeError, OSError)`: if `allow_preview_fallback` is `True` and `track.preview_url` is set, log a warning and fall through to preview decode; otherwise re-raise so `IndexCatalog` increments `index_failures` instead of silently re-fetching the `30 s` preview.
  2. If `track.preview_url`:
     - `buf = await audio_decoder.decode_url(track.preview_url)` -> return `(buf, buf, "preview")`.
  3. Otherwise raise `AudioDecodeError(f"Track {track.id} has neither preview_url nor local_path")`.
- **Builder Check resolution (strict no-fallback on upgrade runs):** Normal/targeted runs pass `allow_preview_fallback=True` (resilient when a local file is moved). `local_upgrade_only=True` runs pass `allow_preview_fallback=False`, preventing infinite loops where an unreadable `local_path` succeeds via `preview_url`, stays `embed_source='preview'`, and never leaves the upgrade queue.
- Note: **Zero `Path.is_file()` or `os.path.exists()` calls in `domain/`.** File-missing errors arise strictly from `IAudioDecoder.decode_segment` raising `(AudioDecodeError, OSError)`.
- Send `feat_buf` to `self._feature_extractor.extract` (discarding `feat_buf` immediately after CPU stage if `feat_buf is not embed_buf` so RAM holds only `embed_buf` waiting for GPU).
- Send `embed_buf` to `self._audio_embedder.embed_batch`.
- Hydrate via `track.with_embedding(embedding, embed_source=embed_source)`.
- Add `local_upgrade_only: bool = False` parameter to `IndexCatalog.execute(...)` and `_CandidateSource.__init__(...)`:
  - **Audit fix (extend candidate-resolution gate — `index_catalog.py:392-418`):** Extend `if effective_track_ids is None and (len(artists) > 0 or liked_only or prioritize_liked):` with `or local_upgrade_only`, and pass `local_upgrade_only=local_upgrade_only` into `resolve_index_candidate_ids(...)` at line `405` so calling `IndexCatalog.execute(local_upgrade_only=True)` without `artists`/`liked_only` does not fall through to `list_index_candidates_page`.
  - When `local_upgrade_only=True`:
    - Set `queue_cap = min(self._queue_maxsize, 16)` and cap **`effective_track_batch_size = min(int(batch_size), queue_cap)`**, `decode_queue`, and `embed_queue` to `queue_cap` (bounding `90 s` PCM buffers in RAM to ~276 MB peak and preventing `collect_batch()` from stalling on `_batch_linger_seconds` when `turbo=True` sets `batch_size=32`).
    - Carry `embed_source` from decode through `cpu_worker` (e.g., `replace(track, ..., embed_source=embed_source)` or 3-tuple in `decode_queue`/`embed_queue`) so `embed_worker` (`index_catalog.py:767`) calls `track.with_embedding(embedding, embed_source=embed_source)`.
  - **Audit fix (bypass embedded skip inside `_CandidateSource.feed()`):** Change `index_catalog.py:157` from `if not self._reindex:` to `if not self._reindex and not self._local_upgrade_only:` so already-embedded `'preview'` / `'local_segment'` tracks resolved for upgrade are NOT silently filtered out! Inside the loop at lines `162-167`, when `self._local_upgrade_only` is `True`, skip rows without `track.local_path` or already marked `track.embed_source == "local_core"` (unless `self._reindex` is `True`).

#### `ImportLocalLibrary` (`backend/src/domain/use_cases/import_local_library.py`)
- Replace the `30.0 s @ 40%` slice logic (`lines 194-211`) with `embed_buf, feat_buf = await decode_local_core_audio(self._audio_decoder, Path(item.local_path), item.duration_seconds)`.
- Feed `feat_buf` to `self._feature_extractor.extract`, `embed_buf` to `self._audio_embedder.embed_batch`.
- In `_flush_batch`, hydrate with `embed_source="local_core"`.

#### SQLite `SCHEMA_USER_VERSION = 4` (`backend/src/data/datasources/local/sqlite_client.py`)
- Bump `SCHEMA_USER_VERSION = 4`.
- Add `embed_source TEXT` column to `CREATE TABLE IF NOT EXISTS tracks (...)` with `CHECK (embed_source IS NULL OR embed_source IN ('preview', 'local_core', 'local_segment'))` (builder note: when migrating an existing `v3` DB via `ALTER TABLE tracks ADD COLUMN embed_source TEXT`, SQLite does not support adding a CHECK constraint inline without table rebuild — enforce valid values at `Track` / mapper layer and add the `CHECK` in fresh `CREATE TABLE` DDL).
- Add partial index:
  ```sql
  CREATE INDEX IF NOT EXISTS idx_tracks_local_upgrade
      ON tracks(created_at, id)
      WHERE local_path IS NOT NULL AND TRIM(local_path) != '';
  ```
- Migration ordering & idempotency (**Audit fix — `sqlite_client.py:611-765`**):
  1. Run the `PRAGMA table_info(tracks)` guard + `ALTER TABLE tracks ADD COLUMN embed_source TEXT` **at the very top of `_migrate()`, before `if user_version < 1:`** (safe no-op on brand-new DBs where `tracks` does not exist yet so fresh DBs still receive the `CHECK` constraint from `CREATE TABLE`, while pre-versioned `user_version = 0` legacy DBs that already have `tracks` also get `embed_source` before `if user_version < 4:` runs).
  2. Run the existing `if user_version < 1:` / `else:` blocks including `await connection.executescript(SCHEMA)` (creates `idx_tracks_local_upgrade`, `liked_tracks`, `idx_liked_tracks_created`, and `trg_liked_tracks_rev_{ins,upd,del}`).
  3. Gate the existing `INSERT INTO tracks_fts(tracks_fts) VALUES('rebuild')` at line `759` to `if user_version < 3:` (setting `PRAGMA user_version = 3` and `user_version = 3`) so `v3 → v4` upgrades skip unnecessary full FTS5 rebuilds.
  4. In `if user_version < 4:`, backfill existing embedded rows where `embed_source IS NULL`:
     ```sql
     UPDATE tracks
     SET embed_source = CASE
         WHEN source = 'local' THEN 'local_segment'
         ELSE 'preview'
     END
     WHERE is_embedded = 1 AND embed_source IS NULL;
     ```
     Then commit and set `PRAGMA user_version = 4`.

#### Repository Persistence & `local_upgrade_only` (`track_mapper.py`, `track_repository.py`, `track_analytics_queries.py`, `importer.py`)
- `track_to_row`: emit `"embed_source": track.embed_source if track.embedding is not None else None` (mirrors `is_embedded` atomicity — metadata-only upserts never alter `embed_source`).
- `row_to_track`: hydrate `embed_source=_none_if_blank(_row_field(row, "embed_source"))`.
- In `_UPSERT_SQL`, `_LOCAL_UPSERT_SQL`, `_upsert_parameters`, staging & `_commit_vectors_atomically` (**Audit fix — `track_repository.py:351-370, 432-483, 531-536, 2412-2433`**):
  - Include `embed_source` in `_UPSERT_SQL` and `_LOCAL_UPSERT_SQL` INSERT column list and VALUES, with `ON CONFLICT(id) DO UPDATE SET embed_source = COALESCE(excluded.embed_source, tracks.embed_source)`.
  - Update `_upsert_parameters(row)` (`line 2412-2433`) to pass `row["embed_source"]` as the 20th positional `?` parameter.
  - In staging (`lines 432-483, 531-536`), `SELECT is_embedded, bpm, camelot_key, genre, embed_source`; include `"embed_source": existing_row["embed_source"]` in `prior_meta`, set `staged_row["embed_source"] = existing_row["embed_source"] if was_embedded else None` before LanceDB upsert (including inside the `if canon_id in pending_vectors:` duplicate-ID branch so duplicate batches cannot leak a new `embed_source` before LanceDB commits).
  - In `_commit_vectors_atomically()` (`lines 353-370`), update `embed_source = COALESCE(?, embed_source)` alongside `is_embedded = 1`.
- `reset_embeddings()` (`track_repository.py:1433-1448`): execute `SET is_embedded = 0, embed_source = NULL, bpm = NULL, camelot_key = NULL, index_failures = 0, updated_at = CURRENT_TIMESTAMP WHERE is_embedded = 1 OR embed_source IS NOT NULL` so stale `embed_source` can never linger even on partially failed rows.
- `colab_pilot/importer.py` (`backend/src/data/colab_pilot/importer.py:144-152, 257-264`):
  - `_hydrate_track` calls `.with_embedding(outcome.embedding, embed_source="preview")`.
  - **Builder Check resolution (`local_core` downgrade guard):** Preserve the existing `already_embedded_ids` skip AND explicitly skip any catalog row where `by_id[outcome.track_id].embed_source == "local_core"` (counting it in `already_embedded_count`) so a delayed Colab preview import can never overwrite or downgrade a 90 s `local_core` embedding back to `'preview'`.
- **Queue SQL & `EXPLAIN QUERY PLAN` preservation:**
  - Leave `HybridTrackRepository._build_index_candidates_sql` unchanged (so `idx_tracks_reindex_queue` and `idx_tracks_unembedded_queue` `EXPLAIN QUERY PLAN` tests remain 100% green).
  - In `_query_scoped_index_candidates(..., local_upgrade_only: bool = False, ...)`:
    - When `local_upgrade_only=True`:
      - Require `local_path IS NOT NULL AND TRIM(local_path) != ''`.
      - When `not reindex`: require `(is_embedded = 0 OR embed_source IS NULL OR embed_source != 'local_core')`.
      - Do NOT require `preview_url IS NOT NULL`.
    - When `local_upgrade_only=False` and `reindex=True`:
      - Allow `((preview_url IS NOT NULL AND TRIM(preview_url) != '') OR (local_path IS NOT NULL AND TRIM(local_path) != ''))` so re-indexing an artist or liked artist also picks up local-only tracks!
    - When `local_upgrade_only=False` and `reindex=False`:
      - Keep existing non-local `preview_url` predicate unchanged.
- `CatalogAnalytics` adds:
  - `local_upgrade_pending_count: int = 0` — **Builder Check resolution (exact queue-predicate parity):** uses the **exact same SQL predicate** as `_query_scoped_index_candidates(..., local_upgrade_only=True, reindex=False, max_failures=3)`:
    `local_path IS NOT NULL AND TRIM(local_path) != '' AND (is_embedded = 0 OR embed_source IS NULL OR embed_source != 'local_core') AND index_failures < 3 AND {_NOT_BLACKLISTED_SQL}` so the `/pipeline` banner count always matches what clicking `UPGRADE LOCAL AUDIO` will actually process (excludes `source='local'` rows lacking `local_path`, `index_failures >= 3`, and blacklisted rows).
  - `liked_tracks_count: int = 0` — count of rows in `liked_tracks`.

#### Post-Download Auto Re-embed
- **Batch `download-tracks` job:**
  - Add `auto_reindex: StrictBool = True` to `DownloadTracksJobParams` (`backend/src/presentation/api/job_schemas.py`).
  - Keep `DownloadTracks` (`domain/use_cases/download_tracks.py`) untouched regarding LanceDB/CLAP. In `JobManager._run_download_tracks`, collect the newly downloaded track IDs deterministically without altering `BatchDownloadProgress` (which has `(processed, total, downloaded, skipped, failed, current_track, phase, stage)` and no `track_id` field, with `current_track = track.display_name`):
  - Exact deterministic capture: inside `JobManager._run_download_tracks`, rely on `DownloadTracksJobParams._v_track_ids` pre-deduping/stripping and sequential iteration in `download_many`, and record `track_ids[p.processed - 1]` (guarding `1 <= p.processed <= len(track_ids)`) whenever `on_progress` observes `phase == "completed"` and `p.downloaded > prev_downloaded` (since `download_many` emits `phase="completed"` with incremented `downloaded` strictly after `set_local_path` succeeds).
  - When `config.get("auto_reindex", True)` is `True` and `newly_downloaded_ids` is non-empty and `container.index_catalog is not None`:
    - Emit SSE stage `"re-indexing local audio"` (`message=f"Re-indexing {len(newly_downloaded_ids)} downloaded track(s)..."`).
    - Run `idx_res = await container.index_catalog.execute(track_ids=newly_downloaded_ids, reindex=True, limit=len(newly_downloaded_ids), max_failures=3, batch_size=min(16, len(newly_downloaded_ids)))` **under the existing `catalog_write_lock` already held by `JobManager._run`**.
    - Store `"reindexed": idx_res.processed` and `"reindex_failed": idx_res.failed` in `job.result`.
    - If re-indexing raises a non-cancellation error, log warning, record `"reindex_error"` in `job.result`, and do NOT fail an already-succeeded download job (tracks remain marked `embed_source='preview'` for 1-click upgrade).
- **Single-track download (`POST /api/catalog/tracks/{track_id}/download` & alias `/api/tracks/{track_id}/download`, `?force=false&auto_reindex=false`, `catalog.py:434-435`):**
  - Default `auto_reindex: bool = Query(False)` so direct API callers and existing tests keep identical synchronous semantics without unexpected background GPU work.
  - Frontend (`downloadActivityStore.ts`) passes `autoReindex = useSettingsStore.getState().autoReindexOnDownload` (default **`true`**).
  - New `LocalReindexWorker` (`backend/src/presentation/api/local_reindex.py`):
    - Wired onto `app.state.local_reindex_worker` in `create_app` (`app.py:212-216`) and cancelled/drained cleanly in **both** `shutdown_runtime()` (`app.py:98-129`, called by `server.py:40`) **and** `lifespan`'s `finally:` block (`app.py:163-191`) before `container.close()`.
    - Deduplicates queued `track_id`s in a bounded `asyncio.Queue(maxsize=128)` (drops with debug log if full).
    - Background task waits `0.1 s` to coalesce rapid bursts, drains queued IDs (up to 16), tries `container.catalog_write_lock.acquire("auto_reindex_download", wait_seconds=0.0)` non-blockingly:
      - If lock is busy (`CatalogWriteBusyError`), skips cleanly and logs `info` (never blocks download HTTP response, never errors; track remains flagged for 1-click upgrade).
      - Otherwise executes `container.index_catalog.execute(track_ids=batch, reindex=True, limit=len(batch), max_failures=3, batch_size=len(batch))` inside the lock.
    - **Builder call:** keep `LocalReindexWorker` silent on toast spam when succeeding; on single-track completion, the download endpoint already returns the updated `TrackDTO` (`has_local_file=True`), and `LocalReindexWorker` updates SQLite/LanceDB in the background (frontend can optionally schedule a delayed `lookupTracks` refresh or let normal cache invalidation pick up `embed_source="local_core"` — let's keep it simple with zero polling: a single non-fatal `setTimeout` is NOT needed; cache refresh happens naturally on next navigation/query or manual refresh, or we expose `local_reindex_status`? **Builder call:** keep `LocalReindexWorker` fire-and-forget with zero polling loops; `LocalReindexWorker` tracks `pending_count` in-memory for tests and shutdown observability only).

---

### 5.2 Pillar 2 — Peak-RMS Energy-Weighted Window Pooling (Local + Colab Parity)

Applied identically in:
1. `backend/src/data/ml/clap_embedder.py` (`ClapAudioEmbedder._split_into_windows`)
2. `backend/src/data/colab_pilot/worker.py` (`WorkerClapEmbedder._split_into_windows`)

Exact shared algorithm (keeping `MAX_WINDOW_SAMPLES = 480_000` and `MIN_TAIL_SAMPLES = 24_000`):
1. Single window (`total <= MAX_WINDOW_SAMPLES`): unchanged (`counts.append(1)`, `weights.append(float(max(1, total)))`).
2. Multi-window: slice non-overlapping `10 s` chunks; drop trailing slice `< MIN_TAIL_SAMPLES` (0.5 s) when `len(slices) > 1`.
3. If `len(slices) == 1` (e.g. `10.0 s`–`10.49 s` after micro-tail drop): duration weight only.
4. For `len(slices) >= 2` (covers **both** `30 s` previews AND `90 s+` local core samples):
   - Compute per-slice finite RMS:
     ```python
     clean_s = np.nan_to_num(np.asarray(s, dtype=np.float64), nan=0.0, posinf=1.0, neginf=-1.0)
     rms_i = float(np.sqrt(np.mean(clean_s * clean_s))) if len(s) > 0 else 0.0
     ```
   - `max_rms = max(rms_list)` and `min_rms = min(rms_list)`.
   - If `not math.isfinite(max_rms) or max_rms <= 1e-6` or `(min_rms / max_rms) >= 0.75`:
     - Pure duration weights: `float(max(1, len(s)))` (safe near-silence & flat energetic club groove guards).
   - Else:
     - `ratio = rms_i / max_rms`
     - `gate = 0.10 if ratio < 0.35 else (ratio ** 2)`
     - `weight_i = float(max(1, len(s))) * gate`
5. Existing `test_full_tracks_over_45s_downweight_sparse_intro_outro_while_30s_previews_stay_untouched` in `backend/tests/data/test_clap_embedder.py` is **updated** to assert Peak-RMS weighting on `30 s` previews (e.g., quiet `-0.05` window + two loud `+0.50` windows yields `vec[0]/vec[1] > 15.0` instead of `2.0`, and flat-energy `30 s` previews with `min_rms/max_rms >= 0.75` stay duration-weighted). Add parity tests in `test_colab_pilot.py` proving `ClapAudioEmbedder._split_into_windows` and `WorkerClapEmbedder._split_into_windows` produce identical weights (`pytest.approx(..., rel=1e-6)`).

---

### 5.3 Pillar 3 — Seed Hygiene, Same-Song Dedup, Top-50% Artist Score & Track-Level Likes

#### Pure-Domain Module: `backend/src/domain/taste_hygiene.py`
Stdlib-only (`math`, `re`, relative import of `normalize_artist_key` from `._validation`):
- `MIN_CORE_TASTE_DURATION_SECONDS: Final[float] = 90.0`
- `is_non_core_taste_variant(title: str, duration_seconds: float | None = None) -> bool`:
  - Returns `True` if `duration_seconds is not None and 0.0 < duration_seconds < MIN_CORE_TASTE_DURATION_SECONDS`.
  - Returns `True` if case-insensitive regex matches any non-core variant token in `title`:
    - Bracketed/parenthetical or dash/word-bounded: `intro`, `intro edit`, `intro mix`, `outro`, `interlude`, `skit`, `commentary`, `interview`, `acapella`, `a cappella`, `spoken word`, `acoustic`, `orchestral`, `symphonic`, `piano version`, `piano mix`, `unplugged`, `live at`, `live from`, `continuous mix`, `megamix`, `dj mix`, `minimix`, `ambient mix`, `ambient version`, `chillout mix`, `downtempo mix`, plus strictly delimited `(live)` / `[live]` / `(mixed)` / `[mixed]`.
    - **Explicitly does NOT match** `(Radio Edit)`, `(Original Mix)`, `(Extended Mix)`, or normal club remixes (those are handled by same-song dedup, not dropped).
    - **Explicitly does NOT false-positive** on real track words like `"Alive"`, `"Deliverance"`, `"Introvert"`, `"Unspoken"` (use word/delimiter boundaries!).
- `canonical_base_song_key(artist: str, title: str) -> str`:
  - Strips `(feat. ...)` / `[feat. ...]` / `feat. ...` credits.
  - Iteratively strips trailing parenthetical/bracketed groups `(...)` / `[...]` containing version/mix/remix/edit/rework/vip/bootleg/dub/instrumental/extended/radio/club/original/remaster/mix tokens.
  - Strips trailing ` - ...` suffixes containing those same mix/version keywords.
  - Returns `f"{normalize_artist_key(artist)}|{normalize_artist_key(clean_title)}"` (falling back to original title if stripping would yield an empty string).
- `compute_representative_artist_score(track_scores: Sequence[float]) -> float`:
  - Raises `ValueError` if empty.
  - For `len(track_scores) <= 2`: `round(sum(track_scores) / len(track_scores), 1)`.
  - For `len(track_scores) >= 3`: sort descending, take top `k = max(2, math.ceil(len(track_scores) * 0.5))`, return `round(sum(top_k) / k, 1)`.
- `build_hygienic_artist_seed_weights(rows: Sequence[tuple[str, str, str, float | None]], *, base_weight: float) -> dict[str, float]`:
  - **Builder Check resolution (single shared artist-expansion helper):** Each element of `rows` is `(track_id, artist, title, duration_seconds)`.
  - Partitions rows into `core_rows` (`not is_non_core_taste_variant(title, duration_seconds)`) and `all_rows`; falls back to `all_rows` when `core_rows` is empty (empty-artist safety fallback).
  - Counts `canonical_base_song_key(artist, title)` occurrences `C` across the kept rows and returns `{track_id: base_weight / C[base_key]}`.
  - Reused uniformly across bulk `liked_artists` expansion in `_select_taste_seeds`, single-artist `seed_artist` expansion in `_select_taste_seeds`, and `find_similar_artists_by_seed_keys` in `track_analytics_queries.py`.

#### Domain Entity & Repository ABC (`track.py`, `repositories.py`)
- `LikedTrack` frozen dataclass in `backend/src/domain/entities/track.py`:
  - `track_id: str`, `created_at: str | None = None`.
- `ILikedTrackRepository(ABC)` in `backend/src/domain/interfaces/repositories.py`:
  - `like(track_id: str) -> LikedTrack`
  - `unlike(track_id: str) -> bool`
  - `is_liked(track_id: str) -> bool`
  - `get_liked_ids() -> frozenset[str]`
  - `list_all(*, limit: int = 200, offset: int = 0) -> Sequence[LikedTrack]`
  - `count() -> int`

#### SQLite Table & Repository (`sqlite_client.py`, `liked_track_repository.py`)
- Table in `SCHEMA` and `v4` migration:
  ```sql
  CREATE TABLE IF NOT EXISTS liked_tracks (
      track_id TEXT PRIMARY KEY REFERENCES tracks(id) ON DELETE CASCADE,
      created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
  );
  CREATE INDEX IF NOT EXISTS idx_liked_tracks_created
      ON liked_tracks(created_at DESC, track_id);
  ```
- Triggers `trg_liked_tracks_rev_ins`, `trg_liked_tracks_rev_upd`, `trg_liked_tracks_rev_del` bumping `cache_revisions(scope = 'liked_tracks')`.
- `SQLiteLikedTrackRepository` (`backend/src/data/repositories/liked_track_repository.py`) mirroring `SQLiteLikedArtistRepository` with revision-synced `frozenset[str]` cache and `asyncio.Lock`.
- Wired as `self.liked_track_repository` in `Container` (`backend/src/container.py`).

#### Taste Seed Selection, Hygiene, Dedup & `SklearnTasteEngine` Weighting
- `HybridTrackRepository._select_taste_seeds(...)`:
  - New optional parameters: `liked_track_ids: frozenset[str] = frozenset()`, `liked_track_weight: float = 3.0`.
  - Returns `(s_ids, s_weights, s_artists, s_exempt_mask)` (4-tuple — update any direct test callers of `_select_taste_seeds`).
  - Query selects `id, artist, title, duration_sec, source, local_path` for `is_embedded = 1 AND _NOT_BLACKLISTED_SQL`.
  - **Single-artist `seed_artist` expansion** and **bulk `liked_artists` expansion (`mode in ("liked", "both")`)** both group candidate rows by normalized artist key and apply `build_hygienic_artist_seed_weights(artist_rows, base_weight=...)` (variant filtering with empty-artist fallback + same-song version dedup dilution).
  - **Track-level likes (`liked_track_ids`):**
    - Included in `mode="liked"` and `mode="both"` whenever `liked_track_weight > 0.0` (skipped in `mode="local"`).
    - **Exempt** from `is_non_core_taste_variant` filtering and same-song dedup dilution (explicit user choice wins).
    - Mark `exempt_from_artist_cap = True` when `tid in liked_track_ids`.
  - **Additive weight summing:**
    - `is_local` adds `local_weight` (default `1.0`).
    - Liked-artist membership (after hygiene & dedup) adds `liked_weight / C[base_key]` (default `2.0 / C`).
    - `is_liked_track` adds `liked_track_weight` (default `3.0`).
    - Only rows with `weight > 0.0` enter seeds.
- **Builder Check resolution (unified `liked_track_ids` propagation & `exclude_liked_artists` semantics):**
  - Add optional `liked_track_ids: frozenset[str] = frozenset()` and `liked_track_weight: float = 3.0` to ALL `ITrackAnalyticsStore` / `HybridTrackRepository` taste methods: `get_track_taste_ranking`, `find_taste_matches` (both `approx=False` and `approx=True` Dashboard Top Picks), `get_artist_taste_scores`, `get_artist_taste_scores_with_counts`, `get_artist_taste_scores_for_artists`, `list_artists_summary`, and `ManageCatalog._resolve_cleanup_matches` so Dashboard, Dig → For You, Library badges, and Bulk Cleanup share one taste profile.
  - When `exclude_liked_artists=True` (`NEW ARTISTS ONLY`), exclude tracks whose artist is in `liked_artist_keys` **OR** whose `track.id` is in `liked_track_ids` (in both `get_track_taste_ranking` — without gating the `tid in liked_track_ids` check behind `need_artist` — and `find_taste_matches`).
  - **Audit fix (`track_repository.py:2169-2179`):** Include `or bool(exclude_liked_artists and liked_track_ids)` in `needs_post_filter` inside `find_taste_matches(approx=True)` so users with individually liked tracks and zero liked artists still widen `candidate_limit` and do not under-fill below `limit`.
- `SklearnTasteEngine.fit_profile(...)` (`backend/src/data/ml/taste_engine.py`):
  - Add optional keyword-only `exempt_artist_cap_mask: Sequence[bool] | None = None`.
  - When computing per-artist diminishing returns (`n_seeds >= 4`):
    - Count `counts[a]` over **non-exempt** seeds only (`not exempt`), so prolific liked artists still get `bw / sqrt(counts[a])` while explicitly liked tracks keep their full un-attenuated `liked_track_weight` anchor.
    - Existing callers omitting `exempt_artist_cap_mask` preserve exact current behavior.
- Cache keys & revision sync in `HybridTrackRepository` (**Audit fixes**):
  - `_sync_catalog_revision()` (`track_repository.py:174-188`): track both `self._seen_catalog_revision` (`scope = 'catalog'`) AND `self._seen_liked_tracks_revision` (`scope = 'liked_tracks'`), resetting both to `-1` in `invalidate_all_caches()` (`lines 170-172`), calling `_invalidate_taste_cache()` whenever either revision advances, and calling `await self._vectors.refresh()` **only** when `_seen_catalog_revision` changes (not on `liked_tracks` bumps).
  - Update the 3 `TTLCache[...]` key-type annotations (`track_repository.py:144-152`) to match the expanded tuples.
  - `_taste_profile_cache`: include `(mode, frozenset(liked_artist_keys), frozenset(liked_track_ids), float(liked_weight), float(local_weight), float(liked_track_weight), norm_seed_artist)`.
  - `_taste_scores_cache` & `_taste_scores_with_counts_cache` (including `get_artist_taste_scores_for_artists` at `track_analytics_queries.py:168` AND `_get_warm_artist_taste_scores` at `track_analytics_queries.py:646-656`): include `(mode, frozenset(liked_artist_keys), frozenset(liked_track_ids), float(liked_track_weight))` so artist score caches never collide across differing `liked_track_weight` values.
- Top-50% representative artist scoring in `track_analytics_queries.py`:
  - In `get_artist_taste_scores_with_counts`, `get_artist_taste_scores_for_artists`, and `find_similar_artists_by_seed_keys`:
    - Fetch `id, artist, title, duration_sec` from SQLite.
    - In `find_similar_artists_by_seed_keys`, also build seed weights using `build_hygienic_artist_seed_weights` per normalized seed artist key.
    - Per output artist, collect `(score, is_non_core)` pairs.
    - Filter to `core_scores = [s for s, non_core in pairs if not non_core]`; if empty, fall back to all scores for that artist.
    - Compute `compute_representative_artist_score(kept_scores)`.
    - Record `scored_track_count = len(kept_scores)`.
- `ManageCatalog` (`backend/src/domain/use_cases/manage_catalog.py`):
  - Accept optional `liked_track_repository: ILikedTrackRepository | None = None` in `__init__` (wired in `Container`).
  - `_resolve_cleanup_matches`: when `criteria.protect_liked=True`, resolve artist keys owning any track in `liked_track_ids` (via `track_repository.get_many`) and add them to protected artists so bulk cleanup never deletes an artist containing an individually liked track.
  - `delete_artist`: also treat artists owning any individually liked track as protected against auto-blacklist withholding (consistent with `liked_keys` check) or delete normally? **Builder call:** keep `delete_artist` explicit-user-delete behavior unchanged (SQLite `ON DELETE CASCADE` removes the track's `liked_tracks` row); only protect in **bulk cleanup** (`_resolve_cleanup_matches`).
  - `discover_related_from_taste`: when `source_mode in ("liked", "both")`, map `track_repository.get_many(...)` results by ID and iterate in `liked_track_repository.list_all()` order to preserve track-like recency when appending distinct artist names as snowball roots after `liked_artists` (still capped by `max_roots`).

#### REST API & CLI Contracts
- `TrackDTO` (`backend/src/presentation/api/schemas.py`) adds:
  - `is_liked: bool = False`
  - `embed_source: Literal["preview", "local_core", "local_segment"] | None = None`
- `track_payload(track, *, heard=frozenset(), liked=frozenset())` sets both fields.
- Helper `async def _load_liked_track_ids(container) -> frozenset[str]` used across track-returning endpoints (`catalog.py` incl. `list_staged_review_tracks` at line `1061`, `sets.py`, and `set_helper.py`), forwarding `liked=` through `match_payload` / `passage_payload` (`schemas.py:981-1025`) as well as `next_track_suggestion_payload` / `bridge_suggestion_payload` / `planned_set_payload` (`schemas.py:1292-1328`) — gracefully returns `frozenset()` if container test stub lacks `liked_track_repository`.
- `JobManager._run_index` (`job_manager.py:397-466, 569-588`): read `local_upgrade_only = bool(config.get("local_upgrade_only", False))`, include it in the scoped estimate `elif` branch (`line 411`) passed to `preview_index_queue` / `resolve_index_candidate_ids`, and forward `exec_kwargs["local_upgrade_only"] = True` into `index_catalog.execute(...)`.
- New endpoints in `backend/src/presentation/api/routes/catalog.py`:
  - `PUT /api/catalog/tracks/{track_id}/like` (`LikeTrackRequest(liked: bool)` -> `LikeTrackResponse(track_id: str, is_liked: bool)`): **explicitly lock-free SQLite WAL write** (does **not** acquire `catalog_write_lock` — unlike `like_artist` at `catalog.py:1429` which also writes seeds — so users can ♥ Like/Unlike tracks freely while a long `index` or `download-tracks` job holds `catalog_write_lock` without hitting `409 Conflict`). Validates track existence via SQLite-only `await container.track_repository.get_many([track_id])` (matching `set_heard` at `catalog.py:357-358`; `404` if missing), writes via `liked_track_repository.like`/`unlike` (`BEGIN IMMEDIATE` + `trg_liked_tracks_rev_{ins,upd,del}` revision triggers) — importing `sqlite3` in `catalog.py` to catch `sqlite3.IntegrityError` (FOREIGN KEY race if a concurrent delete removes the track between lookup and `INSERT INTO liked_tracks` under `PRAGMA foreign_keys=ON`) and raising HTTP `404` instead of `500` — and calls public `container.track_repository.invalidate_all_caches()`.
  - `GET /api/catalog/liked-tracks?limit=100&offset=0` (`LikedTracksResponse(tracks: list[TrackDTO], total: int)`): returns hydrated `TrackDTO`s ordered by most recently liked first.
- Updated endpoints:
  - `GET /api/catalog/taste-ranking`: accepts `liked_track_weight: float = Query(3.0, ge=0.0, le=10.0)` and passes `liked_track_ids` + `liked_track_weight`.
  - `GET /api/catalog/artists` & `POST /api/catalog/artists/taste-badges`: pass `liked_track_ids` to repository.
  - `POST /api/catalog/tracks/{track_id}/download` (and alias `/api/tracks/{track_id}/download`, `catalog.py:434-435`): accepts `auto_reindex: bool = Query(False)` and enqueues onto `LocalReindexWorker` when `True`.
  - `POST /api/catalog/index-preview` (`IndexQueuePreviewRequest`): adds `local_upgrade_only: bool = False`.
  - `POST /api/jobs` (`IndexJobParams`): adds `local_upgrade_only: StrictBool = False`; (`DownloadTracksJobParams`): adds `auto_reindex: StrictBool = True`.
  - `CatalogAnalyticsDTO`: adds `liked_tracks_count: int = 0` and `local_upgrade_pending_count: int = 0`.
- CLI:
  - `backend/src/presentation/cli/pipeline_commands.py`: `dig index --upgrade-local` (passes `local_upgrade_only=True`, and includes `or upgrade_local` in the pre-run `preview_index_queue` estimate at `lines 162-178`).
  - `backend/src/presentation/cli/curation_commands.py`: `dig like-track <track_id>`, `dig unlike-track <track_id>`, `dig liked-tracks [--limit N]` (next to `like-artist`/`unlike-artist`/`liked-artists` at `lines 630, 664, 685`).

#### Frontend (`frontend/src/`)
- Regenerate `frontend/src/api/schema.d.ts` via `uv run --directory backend python scripts/export_openapi.py -o ../openapi.json` followed by `npm --prefix frontend run generate:api` (`frontend/package.json:13`).
- Update `frontend/src/types/apiTypes.ts` (`export type StatsResponse = Schemas["StatsResponse"]`) and `frontend/src/api/client.ts:267`: add `stats(options?: { signal?: AbortSignal }): Promise<StatsResponse>` (`GET /api/stats`), `setTrackLiked`, `likedTracks`, and update `downloadTrack` signature to `downloadTrack(trackId: string, opts?: { force?: boolean; autoReindex?: boolean }): Promise<DownloadTrackResponse>` (passing `?force=...&auto_reindex=...`).
- Update `frontend/src/stores/settingsHelpers.ts` & `settingsStore.ts`: add `autoReindexOnDownload: z.boolean()` (default `true`).
- Update `frontend/src/stores/downloadActivityStore.ts:42`: pass `{ autoReindex: useSettingsStore.getState().autoReindexOnDownload }` to `api.downloadTrack`.
- Update `frontend/src/views/Builder.tsx:667`: pass `auto_reindex: useSettingsStore.getState().autoReindexOnDownload` to `startJob("download-tracks", ...)`.
- Extend `frontend/src/stores/likesStore.ts` (zero extra store files):
  - `likedOverrides: Map<string, boolean>`, `likedPendingIds: Set<string>`.
  - `toggleLiked(id, next)`, `bulkLiked(items, next)`, `isTrackLiked(track, overrides)`, `useIsTrackLiked(track)`.
  - Syncs `is_liked` across React Query cache (`patchTrackInQueryCache` + invalidates `["liked-tracks"]` / `["artists"]` / `["taste-ranking"]` / `["dashboard"]`), `playerStore`, `crateStore`, and `digTrailStore`.
- `frontend/src/components/ui.tsx`:
  - `TrackRow`: shows a subtle read-only crimson filled `Heart` icon (`aria-label="Liked track"`, zero clickable exterior button!) next to title/badges when `isLiked` is true.
  - `LocalBadge`: shows `LOCAL HD` when `embedSource === "local_core"`, `LOCAL` otherwise, with tooltip explaining audio sampling source (`3-zone 90s local core` vs `Legacy 30s local segment` vs `Preview audio — upgrade recommended`). Mirror `track.embed_source === "local_core" ? "LOCAL HD" : "LOCAL"` in the `< md` mobile inline badge at `ui.tsx:542-544` so desktop and mobile stay in parity.
- `frontend/src/components/TrackContextMenu.tsx`:
  - Add `Like track` / `Unlike track` (and batch `Like N tracks` / `Unlike N tracks`) item inside `TrackMenuItems` right next to `Mark as heard`.
  - Add `Like` / `Unlike` button inside `TrackSelectionBar`.
- `frontend/src/views/Settings.tsx`:
  - In `06 / EXPORT` (or `06 / DOWNLOADS` subtitle), add Toggle **"Auto re-index after download"** (`autoReindexOnDownload`, default `true`).
- `frontend/src/App.tsx:181-208`: extend `CATALOG_DONE_JOB_KINDS` (`lines 181-187`) and `JOB_DONE_TOASTS` (`lines 202-208`) with `"seed-crawl"`, `"seed-llm"`, and `"seed-itunes"`, and extend `CATALOG_INVALIDATION_KEYS` (`lines 189-200`) with `["stats"]`, `["catalog-analytics"]`, `["pilot-status"]`, `["pilot-exports"]`, `["index-queue-preview"]`, `["liked-tracks"]`, and `["seeds"]` so Stage 1 discovery jobs refresh Stage 2's pending seeds badge and Stage 3's pending track counts, and the 3-Stage `/pipeline` funnel badges and `LIKED TRACKS` tab stay live after every catalog job.
- `frontend/src/views/Library.tsx`:
  - Add **`LIKED TRACKS`** tab (`SubTab = "artists" | "liked-tracks" | "cleanup" | "staging" | "seeds" | "hardware"`) displaying liked tracks with `TrackRow`, `TrackSelectionBar`, pagination, and empty state guidance.
  - Derive `LibraryView`'s active `SubTab` (`Library.tsx:2124`) directly from `searchParams.get("tab")` via `useSearchParams()` (validated against `VALID_SUB_TABS`, defaulting to `"artists"` on missing/unknown values) and update via `setSearchParams` on tab change (mirroring `Dig.tsx` `?mode=`) so deep-links like `/library?tab=seeds` while mounted and browser Back/Forward always stay in sync.
- Update `frontend/src/components/ArtistPreviewModal.tsx` (`previewTrackToPlayable`) and all 10 Vitest `Track` fixture builders for required `is_liked: boolean` and `embed_source: "preview" | "local_core" | "local_segment" | null` fields.

---

### 5.4 Pillar 4 — Radical 3-Stage `/pipeline` Console Redesign

The legacy `/pipeline` view exposes raw CLI flags through a 9-job dropdown, 14 flat checkboxes/inputs for `index`, a permanently open empty `Live Progress` panel taking half the viewport while idle, and a detached `Colab Pilot` card below. Pillar 4 replaces it cleanly (zero new dependencies — reuses installed `radix-ui` `Tabs` and native HTML `<details>`/`<summary>` per Modern Web Guidance `accordion`, `tabs`, and `content-first-noise-reduction`):

#### Component Decomposition (`frontend/src/components/pipeline/`)
1. **`PipelineFunnelTabs.tsx` — Live 3-Stage Funnel:**
   - Single-row accessible `radix-ui` `Tabs` (`flex overflow-x-auto no-scrollbar` on mobile with edge scroll clearance, `sm:grid sm:grid-cols-3` on desktop). Active tab shows an explicit accent bottom border in addition to color (WCAG 1.4.1).
   - Stage 1: **`1. ADD MUSIC`** (`Local folder · Artists`)
   - Stage 2: **`2. FETCH TRACKS`** (live `{stats.seeds?.pending ?? 0} pending` badge from `api.stats()` / `GET /api/stats` -> `StatsResponse.seeds.pending` at `schemas.py:336-364`, `queryKey: ["stats"]`)
   - Stage 3: **`3. INDEX AUDIO`** *(default landing tab)* (live `{pilotStatus?.eligible_pending ?? 0} pending` badge from `GET /api/pilot/status` at `pilot.py:158` + crimson `{analytics?.local_upgrade_pending_count ?? 0} local HD` pill when `> 0` from `api.analytics()` / `GET /api/catalog/analytics`, `queryKey: ["catalog-analytics"]`)
   - **Query-key parity & defensive test-stub safety:** Pin `/pipeline`'s query keys exactly as `["stats"]` and `["catalog-analytics"]` to match `App.tsx`'s `CATALOG_INVALIDATION_KEYS`, and use optional chaining + `?? 0` on all reads from `statsQuery.data`, `pilotStatusQuery.data`, and `analyticsQuery.data` so partial fetch mocks (such as `frontend/tests/pipelineView.test.tsx:59` returning `{}` for unmocked routes) never throw.
2. **`LiveRunBar.tsx` — Auto-Collapsing Run Banner:**
   - **Hidden completely when `job === null`** (idle) so no dead zeroed card occupies screen space.
   - Appears beneath the funnel whenever `active` or `job !== null` (dismissible once terminal), showing status pill, job kind, progress bar, `stage`, `processed / total`, `tracks/min`, `ETA`, and `CANCEL` button (while active).
   - Native `<details>` disclosure (`Console Logs & Hardware Telemetry`, **auto-opened when `job.status === "error"`**, no heading tags inside `<summary>`) containing VRAM/RAM free, `Wait / Embed / DB` timings, virtualized `logLines`, and terminal `resultEntries` / `resultErrors`.
3. **`AddMusicStage.tsx` — Stage 1:**
   - Two focused cards:
     - **Import Local Folder (`import-local`):** `Folder Path` + `IMPORT FOLDER` primary button + collapsed `<details>` `Advanced options` (`Recursive`, `Seed artists`, `Re-index existing`, `GPU batch size`).
     - **Add / Discover Artists:** 4-mode segmented selector (`Single Artist` | `Related & Charts` | `iTunes Keywords` | `Ask AI`) exposing only 1–2 primary fields upfront (`Single Artist` defaults `auto_index=true`; `Related & Charts` provides quick buttons `From My Liked & Local Artists` vs `Electronic Charts`), with secondary parameters inside `<details>` `Advanced options`.
4. **`FetchTracksStage.tsx` — Stage 2:**
   - Displays pending seed count (`stats.seeds?.pending ?? 0`) alongside a subtle `"Manage / purge seeds →"` `<Link to="/library?tab=seeds">` connecting Stage 2 directly to `Seeds & Blacklist` without cluttering Pipeline.
   - Quick artist-count pills (`10`, `25`, `50`, `100` + custom input) + prominent `Auto-index tracks immediately` toggle + compact summary line of hidden defaults + collapsed `<details>` `Advanced options` (`Tracks per artist`, `Min year`, `Electronic only`, `Retry failed seeds`).
5. **`IndexAudioStage.tsx` — Stage 3 (Unified Local PC + Colab):**
   - Segmented mode switch: **`Local PC (GPU)`** | **`Google Colab (T4)`**.
   - **`Local PC (GPU)` mode:**
     - 4 mutually-exclusive 1-click Scope Presets (`min-h-11` mobile touch targets): **`Liked First`** (`prioritize_liked=true`), **`Liked Only`** (`liked_only=true`), **`Upgrade Local Audio (N)`** (`local_upgrade_only=true, limit=0` — visually highlighted when `local_upgrade_pending_count > 0`), and **`All Pending`**.
     - Optional `Target Artists` filter + compact `Limit` pills (`All` / `200` / `500` / custom).
     - Live `INDEX QUEUE PREVIEW` (`data-testid="index-queue-preview"`: `Will index X tracks across Y artists` + top artist chips).
     - **Zero-pending guard & smart cross-stage guidance:** When `!indexPreviewQuery.isFetching && !indexPreviewQuery.isError && indexPreviewQuery.data?.total_tracks === 0`, disable the primary `START INDEXING` button (so a transient preview error never blocks manual runs) and render a concise 1-line inline recovery action inside `index-queue-preview` (e.g., button to switch to Stage 2 **`Fetch Tracks`** when `pendingSeeds > 0`, 1-click button to select **`Upgrade Local Audio (N)`** when `localUpgradePending > 0` and another preset is active, or hint to enable `Re-index already-embedded` inside `Hardware & Filters`).
     - Collapsed `<details>` **`Hardware & Filters`** showing a compact summary inline (e.g. `Auto GPU · 6 CPU · Batch 16` or `TURBO`):
       - Place **`TURBO MODE`** *above* the 4 hardware inputs (`Track batch size`, `CLAP window batch`, `CPU workers`, `Download concurrency`), displaying a clear inline note (`Managed by Turbo unless manually edited`) when Turbo is enabled so users never wonder which wins.
       - Group remaining recovery & content filters cleanly underneath (`Re-index already-embedded`, `Retry previously failed`, `Minimum release year`, `Electronic only`, and **`Allow missing genre` visually indented and disabled whenever `Electronic only` is unchecked**). Unchecking `Electronic only` in Stage 3 automatically resets `allow_missing_genre` to `true` (and coerces `allow_missing_genre: true` in `indexPreviewPayload` / submission whenever `electronic_only` is `false`) so a previously disabled `false` value can never remain stuck and silently filter tracks; keep `buildJobParams` in `pipelineParams.ts` unchanged so existing `pipelineParams.test.ts` behavior is preserved.
   - **`Google Colab (T4)` mode:**
     - Guided 3-step visual workflow:
       - **Step 1 — Export Bundle:** `Max Tracks`, `Batch Size`, subtle hardware badges (`T4 · 3h · 4 decoders · Auto GPU` — not stuffed into prose), and `EXPORT FOR COLAB` (disabled with `"All eligible tracks are already embedded"` hint when `pilotStatus?.eligible_pending === 0`).
       - **Step 2 — Run Notebook in Colab:** Clear card referencing `notebooks/digdeeper_colab_index_pilot.ipynb` with one-click copy path (`copyTextToClipboard`) and brief upload instruction.
       - **Step 3 — Import Results:** Prominent bordered secondary button (`IMPORT COLAB RESULTS`, matching peer button chrome rather than borderless floating text), Active/Protected Colab Exports ledger (rendered only when non-empty), digest verification recovery prompt (`data-testid="pilot-verify-prompt"`), and live `import-colab` progress & report (`data-testid="pilot-import-progress"`, `data-testid="pilot-import-report"`).
   - **Mobile `390×844` ergonomics:** All preset pills, switches, and checkboxes maintain `>= 44px` (`min-h-11` on `< sm`) touch targets, and `/pipeline` respects `App.tsx`'s bottom clearance so interactive controls never bleed beneath the floating `MobileChrome` pill.

#### Orchestration & Backward Compatibility (`Pipeline.tsx`, `pipelineParams.ts`)
- Mount the hidden pilot file inputs (`data-testid="pilot-import-input"`, `pilot-reselect-results-input`, `pilot-verify-upload-input`) at the top level of `PipelineView` (outside the conditional Colab tab content) and automatically switch Stage 3 to **`Google Colab (T4)`** whenever a pilot file is picked, `job?.kind === "import-colab"`, or `showRecoveryPrompt` is true — keeping `test_browser_pipeline_original_zip_recovery` (`backend/tests/presentation/test_library_pagination_races.py:450-458`) 100% compatible.
- Include a compact collapsed `<details>` footer **`Utilities & Manual Jobs`** linking to `/mix` (`Analyze a DJ Set`) and exposing manual `Download by Track IDs` (`download-tracks`, default `auto_reindex=true`) so zero backend job kinds become unreachable.
- Preserve existing `pipelineParams.ts` exports (`JOBS`, `buildJobParams`, `defaultValuesForSpec`, `buildArtistFetchJobParams`) so `frontend/tests/pipelineParams.test.ts` remains green; add pure stage/preset mapping helpers alongside them.
- On initial load, Stage 3 (`Local PC (GPU)`) is active by default so `pipelineView.test.tsx` continues rendering `Will index X tracks across Y artists` immediately.

---

### 5.5 Pillar 5 — Verified Live Dogfood QA Cross-View UI Fixes

Live Chromium exploratory QA (`1440×900` desktop + `390×844` mobile against the 16,268-track catalog) identified verified cross-view layout and copy bugs with surgical root causes outside `/pipeline`. Fixing them in the final task keeps every workspace polished with zero new dependencies:

1. **`/dig` Filter Bar Collision (`frontend/src/index.css:584-589`, `frontend/src/views/Dig.tsx:648, 683, 1099`) — High:**
   - **Root cause:** Unlayered `.filter-field { min-width: 0; }` (`index.css:584-589`) overrides Tailwind v4 `@layer utilities` `min-w-[120px]` on `GENRE` (`Dig.tsx:648, 1099`), while `SORT` `<select className="input !min-h-0 !h-10 !w-auto">` (`Dig.tsx:683`) expands to `312px`, crushing `GENRE` to `26px` and colliding into `MIN YEAR` on desktop and clipping to `exa` on mobile.
   - **Fix:** Move `.filter-field` into `@layer components` in `index.css` (so Tailwind `min-w-*` utilities work as intended across the whole app), set `min-w-[130px] flex-[1_1_130px]` on `GENRE` in both `MATCH A TRACK` (`Dig.tsx:648`) and `VIBE & CATALOG` (`Dig.tsx:1099`), and constrain `SORT` (`Dig.tsx:683`) to `w-full sm:!w-auto sm:max-w-[220px]` so desktop leaves breathing room and mobile aligns flush.
2. **`/dig` `FOR YOU` Toggle Affordance & Mobile Tab Scroll Cue (`frontend/src/views/Dig.tsx:524, 795-836`) — Medium:**
   - Give `NEW ARTISTS ONLY` (`Dig.tsx:795`) and `DIVERSE MIX` (`Dig.tsx:806`) a visible border using `btn bg-panel-2/60` when inactive (removing `btn-ghost` so `.btn`'s `border: 1px solid var(--color-line)` applies cleanly without stacking overrides), and align the `Profile` selector height (`min-h-9`) with `EXPAND FROM TASTE`.
   - Add edge-bleed horizontal padding / subtle right-edge fade hint on `data-testid="dig-modes"` (`Dig.tsx:524`) so `VIBE & CATALOG` clearly signals scrollability on `390px` viewports instead of hard-clipping.
3. **`/library` Desktop & Mobile Polish (`frontend/src/views/Library.tsx:281, 314, 394-409, 829, 1188, 1552-1595, 1671, 1719, 2141`, `frontend/src/components/ui.tsx:149`) — Medium:**
   - **`ArtistModal` header (`Library.tsx:281`):** Remove literal duplicate `"+ "` prefix beside `<Plus size={12} />` (`FETCH MORE` instead of `+ + FETCH MORE`).
   - **`ArtistModal` count (`Library.tsx:314`):** When paginated (`!loadAll && summary.track_count > tracks.length`), show `{visible.length} / {tracks.length} loaded ({fmtCount(summary.track_count)} total)` instead of ambiguous `100 / 100`.
   - **`ArtistModal` pagination (`Library.tsx:394, 402`):** Use plain `btn` (removing `btn-ghost` so `.btn`'s built-in `border: 1px solid var(--color-line)` chrome applies consistently) on both `‹ Prev` and `Next ›` so enabled `Next ›` never renders as borderless text beside disabled `‹ Prev`.
   - **`ArtistsHub` taste dropdown (`Library.tsx:829`):** Raise `sm:max-w-[180px]` to `sm:max-w-[215px]` so `TASTE: AUTO (BOTH)` never truncates to `BOT...`.
   - **`ArtistsHub` genre pill overflow (`Library.tsx:1188`):** Because `.pill` is `inline-flex`, `truncate` directly on bare text overflows the right pill border on `ELECTRONIC`; use `pill max-w-[96px] overflow-hidden` wrapping `<span className="truncate">{g}</span>`.
   - **`Seeds & Blacklist` header & list (`Library.tsx:1552-1595, 1671, 1719`):** Style `PURGE FAILED` / `PURGE MALFORMED` / `PURGE GENERAL` with plain `btn` (removing `btn-ghost` so `.btn`'s built-in `border: 1px solid var(--color-line)` applies consistently), rename cryptic `"PURGE MALFORMED )["` to `"PURGE MALFORMED"` with `title="Purge scraped seed names containing stray ) or [ brackets"`, show `<Square size={12} />` when `selectedSeeds.size === 0` (`<CheckSquare size={12} />` when `allPendingSelected`) on `SELECT PENDING` (`Library.tsx:1671`), and render a `w-4 shrink-0` placeholder spacer on non-pending seed rows (`Library.tsx:1719`) so all seed names align vertically. *(Note: `blacklist_repository.py:166` `ORDER BY id DESC` is intentional most-recent-first ordering and is NOT changed.)*
   - **`Artwork` image background & mobile tab scroll cue (`ui.tsx:149`, `Library.tsx:2141`):** Add `bg-panel-2` to `Artwork`'s `<img>` so lazy-loading thumbnails never appear as invisible empty gutters on mobile `ArtistsHub` rows, and add subtle edge scroll framing on `.lib-tabs` (`Library.tsx:2141`).
4. **`/` Dashboard Histogram, Percentage Rounding & Pluralization (`frontend/src/views/Dashboard.tsx:298-347, 527-529, 669`) — Medium:**
   - **`pct()` (`Dashboard.tsx:527-529`):** Never round incomplete progress up to `100%` (when `part < whole`, cap at `Math.min(99, Math.floor((part / whole) * 100))` so `16,267 / 16,268` shows `99%` rather than conflicting with `16,267`).
   - **Hero subtitle (`Dashboard.tsx:669`):** Pluralize cleanly (`{fmtCount(stats.sets.total)} {stats.sets.total === 1 ? "set" : "sets"}`).
   - **`BPM HISTOGRAM` (`Dashboard.tsx:257-347`, `frontend/src/index.css:545-548`):** Remove `min-height: 4px;` from `.bar-fill` in `index.css:545-548` (unlayered rule would otherwise force `0px` and `2px` bars to `4px`), split `numericBuckets = buckets.filter((b) => b.label.toLowerCase() !== "unknown")` from `unknownBucket`, compute `max = numericBuckets.length ? Math.max(...numericBuckets.map((b) => b.track_count)) : 0`, guard heights as `b.track_count > 0 && max > 0 ? Math.max(2, Math.round((b.track_count / max) * 92)) : 0` (preventing `Unknown` dominance and `0 / 0 = NaN`), format bar counts via `fmtCount(b.track_count)`, and render any `Unknown` bucket count cleanly in a histogram footer pill rather than under the `200 BPM` tempo axis label.
5. **`/mix` Tab/Filter Separation & Aligned `PASSAGES` Columns (`frontend/src/views/Mix.tsx:445-547`) — Medium:**
   - Visually separate the `TRACKLIST / SIMILAR TRACKS / SIMILAR SETS` tab strip from query filter inputs (`BPM ±`, `LIMIT`, `genre`, `HIDE HEARD`) with explicit grouping/spacing.
   - Align desktop `PASSAGES` rows (`Mix.tsx:513-547`) using responsive `sm:grid sm:grid-cols-[96px_74px_68px_minmax(0,1fr)_auto] sm:items-center sm:gap-2` (keeping `flex flex-wrap items-center gap-2` below `sm` for `390px` mobile), sizing the key column at `68px` so Musical keys (`Bb min`, `Db maj`, `F# min`) never clip, rendering a `—` placeholder cell when `p.bpm == null` on `sm:` so columns never shift left, and wrapping `exact_id_source` + `closest matches` button in **one** trailing `flex items-center justify-end gap-2` grid cell so the row stays strictly 5 grid children on `sm:`.
6. **Global `PlayerDock` `Tempo` / `Key` Baseline Alignment (`frontend/src/components/PlayerDock.tsx:272-290`) — Low:**
   - Wrap the `Tempo` and `Key` readouts in an `items-start` flex group so both uppercase labels (`TEMPO`, `KEY`) and their values share a crisp horizontal baseline.

---

## 6. Migration & Backward Compatibility

- Existing `storage/app.db` (`user_version = 3`) upgrades automatically to `user_version = 4` on startup without data loss.
- Existing 512-dim LanceDB vectors remain completely valid and searchable (no forced wipe or re-index).
- Legacy local/downloaded tracks are backfilled accurately (`'local_segment'` or `'preview'`), surfacing immediately in the 1-click **UPGRADE LOCAL AUDIO** counter.
- Existing API callers omitting `auto_reindex`, `liked_track_weight`, or `local_upgrade_only` keep safe, compatible defaults (`false` on single HTTP download endpoint, `true` on batch job & frontend setting, `3.0` liked-track weight, `false` local upgrade filter).

---

## 7. What's Left to the Builder

- Exact regex wording in `taste_hygiene.py` so long as all listed tokens are handled and false-positive tests (`Alive`, `Deliverance`, `Introvert`, `Radio Edit`, `Original Mix`) pass.
- Whether `ArtistModal` / `Library` refreshes `embed_source` badge immediately or via standard React Query invalidation on terminal job events (reusing `App.tsx`'s existing terminal-job sync is preferred).
- Choosing helper extraction names inside `track_repository.py` / `track_analytics_queries.py` to keep functions concise and readable.
