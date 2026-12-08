# Wave B — Robustness, Security & Performance Remediation Design Spec

- **Date:** 2026-12-08
- **Scope:** Review Findings #8-remainder and #9–#21 (medium-severity robustness, security, and performance bugs remaining after Wave A)
- **Branch / Worktree:** `fix/baseline-data-integrity-remediation` (`G:/AI/Projects/muisc-digger-baseline-remediation`)
- **Precondition:** Wave 0 + Wave A (`40c9a25`) passing (`1138` backend tests, `40` purity tests, `0` `F401`/`F821`, `57` frontend tests, clean Vite build).

---

## 1. Goals & Invariants

1. **Zero schema migrations:** Keep existing SQLite tables/indexes and LanceDB schemas unchanged (`track_vectors`, `set_vectors`).
2. **Strict Clean Architecture:** `backend/src/domain/` stays 100% Python stdlib; `presentation/` never imports concrete `data/`.
3. **Strict TDD:** Every behavior fix begins with a failing test (`RED -> GREEN -> REFACTOR`) and ends with fresh verification and synchronized docs before committing each phase.
4. **Do not break existing guarantees:** Keep `"window_pooling": "mean_l2"` protocol compatibility, preserve existing `test_amdl_downloader.py` non-overwrite recovery behavior, and preserve `ffprobe_runner` sync DI for scanner tests.

---

## 2. Finding-by-Finding Specification

### Phase B1 — Dev Server Exposure & Chromium Sandbox (#8-remainder, #21)
- **#8-remainder (Vite dev server):** `frontend/vite.config.ts` currently sets `host: true` and `allowedHosts: true`, exposing dev tooling to the LAN and allowing DNS rebinding.
  - **Design:** Default `server.host` to `process.env.VITE_HOST || "127.0.0.1"`, remove `allowedHosts: true` (supporting optional comma-separated `process.env.VITE_ALLOWED_HOSTS` when non-empty).
- **#21 (`vite.config.ts` proxy port):** Proxy currently targets `http://127.0.0.1:3001`, whereas `dig serve` defaults to `8000`.
  - **Design:** Default `server.proxy["/api"]` to `process.env.VITE_API_TARGET || "http://127.0.0.1:8000"`.
- **#8-remainder (`AmdlHttpTrackDownloader` `--no-sandbox`):** `amdl_http_downloader.py` hardcodes `"--no-sandbox"` on Chromium `launch_persistent_context`.
  - **Design:** Remove `"--no-sandbox"` by default (keeping `"--disable-dev-shm-usage"`), gating `"--no-sandbox"` behind explicit opt-in `PLAYWRIGHT_NO_SANDBOX=1` (`Settings.playwright_no_sandbox`).

### Phase B2 — Blocking Scans, LanceDB Clear/Compaction, Bounded Heard Filters & Container Lifecycle (#9–#13)
- **#9 (`LocalLibraryScanner.scan` blocks event loop):** `rglob("*")` and synchronous `ffprobe` `subprocess.run` calls run directly inside `async def scan`.
  - **Design:** Offload filesystem discovery (`_collect_audio_files`) and per-file `_probe_file` to `await asyncio.to_thread(...)`, preserving deterministic sorted order and synchronous `ffprobe_runner: Callable[[Sequence[str]], str]` test injection.
- **#10 (`LanceDBClient.clear_all` hides drop failures):** Returns early if `self._table is None` (even if the table exists on disk) and swallows `drop_table` exceptions at debug level, allowing `HybridTrackRepository.reset_embeddings()` to clear SQLite `is_embedded = 0` while stale vectors remain on disk.
  - **Design:** Check `_list_tables()` when `self._table is None` so existing on-disk tables are opened/dropped cleanly; return cleanly if the table truly does not exist; propagate `drop_table` failures instead of swallowing them.
- **#11 (Unbounded `exclude_heard` LanceDB filter):** `_vector_where` injects every heard track ID into `id NOT IN (...)`.
  - **Design:** Cap inline SQL/Arrow filter pushdown at `_MAX_INLINE_HEARD_IDS = 256`. Above 256 heard IDs, omit `id NOT IN (...)` from `_vector_where`, adaptively widen `vector_limit` (`min(RERANK_MAX_CANDIDATES, max(vector_limit, search_filter.limit + len(heard_ids)))`), and rely on existing exact `search_filter.matches(track, heard_ids)` post-filtering.
- **#12 (LanceDB compaction gated by 10k rows):** `_run_index_maintenance` skips `table.optimize()` whenever `row_count <= 10_000`, so small catalogs and `set_vectors` accumulate single-batch fragments indefinitely.
  - **Design:** Decouple fragment compaction (`table.optimize()` when `len(table.to_lance().get_fragments()) >= FRAGMENT_COMPACT_THRESHOLD` = `20`, guarded with `getattr`) from IVF-PQ index creation (`row_count > index_threshold`).
- **#13 (`Container.start()` / `close()` leak on partial failure):** `start()` opens resources before assigning `self.*` and `close()` returns early if `not self._started`, leaking open handles on partial startup errors and skipping subsequent closes if one handle errors.
  - **Design:** Assign each resource handle to `self.*` immediately after creation in `start()`, wrap `start()` in `try/except BaseException` calling `await self.close()`, remove `if not self._started: return` in `close()`, close every non-`None` handle in its own `try/except`, clear references to `None`, and reset `self._started = False` in `finally`.

### Phase B3 — API 422 Input Validation, RFC 5987 `.m3u8` Headers, Filtered Blacklist Total & Dead Env Vars (#14, #15)
- **#14a (`GET /api/dig/{track_id}`, `GET /api/sets/{set_id}` 500 on invalid filters):** Empty `genre`, `min_year > max_year`, or non-overlapping BPM tolerances raise unhandled `ValueError` -> HTTP `500`.
  - **Design:** Normalize blank `genre` to `None` and catch `ValueError` around `SearchFilter(...)` and use-case execution, converting to HTTP `422`.
- **#14b (Non-ASCII `.m3u8` `Content-Disposition`):** Arabic/Cyrillic/CJK/emoji set names cause `UnicodeEncodeError` in HTTP header serialization.
  - **Design:** Emit RFC 5987 header `attachment; filename="<ascii-fallback>.m3u8"; filename*=UTF-8''<percent-encoded>.m3u8`.
- **#14c (`GET /api/catalog/blacklist` `total` ignores `q`):** `count_blacklist(kind=kind)` omits the `query` filter.
  - **Design:** Add optional `query: str | None = None` to `IBlacklistRepository.count`, `SQLiteBlacklistRepository.count`, and `ManageCatalog.count_blacklist`, mirroring `list_all`, and pass `query=q` in `routes/catalog.py`.
- **#15 (Dead env vars):**
  - `PREVIEW_TIMEOUT_SECONDS`: Pass `timeout=self._timeout_seconds` to `self._http.get(...)` in `FFmpegAudioDecoder._download`.
  - `SEED_CRAWL_MAX_DEPTH`: Wire `settings.seed_crawl_max_depth` as the default `max_depth` in `JobManager` (`seed-crawl`) and `dig seed-crawl`.
  - `CATALOG_ELECTRONIC_RATIO`: Dead setting superseded by explicit electronic/general limits; remove from `Settings` and `.env.example`.

### Phase B4 — Bounded iTunes Cache/Retry-After, Streaming Colab Caps & AMDL Collisions (#16, #17, #20)
- **#16 (`ITunesProvider` caches & `Retry-After`):**
  - Distinguish cache misses from cached negative `None` lookups using a `_MISSING` sentinel in `_cache_get`.
  - Bound `_search_cache` and `_lookup_cache` with `OrderedDict` LRU (`max_cache_entries = 1024`), evicting expired and oldest entries.
  - Cap `retry_after_seconds(..., max_seconds: float = 120.0)` so runaway/hostile headers never stall workers indefinitely.
- **#17 (Colab import buffering & zip bomb protection):**
  - In `POST /api/pilot/import` (`routes/pilot.py`), check `Content-Length` up front and read via `request.stream()`, aborting immediately with HTTP `413` as soon as cumulative bytes exceed `512 MiB`.
  - In `data/colab_pilot/bundle.py` (and `worker.py` + regenerated notebook), replace raw `zf.read(...)` with a bounded reader checking `ZipInfo.file_size` and capping per-member (`512 MiB`) and cumulative (`1 GiB`) decompressed bytes via `zf.open(name).read(limit + 1)`.
- **#20 (AMDL filename collision; timeout kill & vector skip already fixed in `85a19a7`):**
  - Note: `_run_subprocess` timeout kill and SQLite-only `set_local_path` landed in `85a19a7`.
  - Remaining collision bug: two tracks sharing sanitized `artist` and `title` target the same `<artist> - <title>.m4a` path. When `dest_file` already exists and `track.local_path` does not already point to it (i.e. a distinct track collision rather than re-downloading the same track or overwriting with an explicit target), suffix `[<sanitized_short_id>]` cleanly (`<artist> - <title> [<id>].m4a`). Keep existing explicit recovery/staging tests passing.

### Phase B5 — Duration-Weighted CLAP Pooling, Reliable SSE Terminal Events & Filtered Index Job Total (#18, #19)
- **#18 (CLAP tail window weighting):** In `ClapAudioEmbedder` and `colab_pilot/worker.py` (plus regenerated notebook), track sample counts per window slice (`len(w)`) and compute weighted mean (`np.average(stack, axis=0, weights=lengths)`) before L2-normalization, while keeping `"window_pooling": "mean_l2"` protocol compatibility and equal-window bit/numeric behavior intact.
- **#19 (SSE terminal drops & filtered index job total):**
  - Add `critical: bool = False` to `JobManager._emit` (enabled on `_emit_final` and initial `"state"` events). When `QueueFull` occurs for a critical event, evict one oldest item via `get_nowait()` and enqueue the critical event so SSE consumers never hang past completion/error/cancellation.
  - Extend `ITrackRepository.count_indexable_pending` with optional `min_year`, `allowed_genres`, `electronic_only`, `allow_missing_genre`, `retry_failed`, `max_failures` parameters (defaulting to current ungated behavior) so `JobManager._run_index` computes an accurate `job.total` under filter gates.
