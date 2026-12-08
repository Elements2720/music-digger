# Design Spec — Track Downloader Lifecycle, Clean Shutdown, Batch UX & Measurement-Driven Performance

**Baseline commit:** `a925a13` (`master`)
**Scope:** Browser/Playwright lifecycle recovery & atomic FFmpeg output safety (`AmdlHttpTrackDownloader`), clean deadline-bounded `dig serve` shutdown with UI SSE streams open (idle, single download, and batch download, verifying OS process exit on Windows without any force-kill timer), real per-track stage & failure logging, live coarse batch download stages & stage-specific timeout errors, visible same-tab single-track download queue (`Downloading Artist — Title`, `Queued` B/C auto-drain, duplicate-click dedup, continue-on-failure, visible failure reasons), honest partial/total batch failure UI (`DownloadTracks`, `JobManager`, `Pipeline.tsx`), edit-preserving Builder refresh (`POST /api/catalog/tracks/lookup`, `crateStore.mergeTracks`, `Builder.tsx`), and reproducible measurement-driven optimization (including zero per-track LanceDB access on `local_path` persistence and confirmed browser bottlenecks) in one PR.

---

## 1. Problem Statement & Observed Root Causes

1. **Unrecoverable Playwright `TargetClosedError` after idle timeout or disconnect:**
   [`AmdlHttpTrackDownloader.close()`](file:///g:/AI/Projects/muisc-digger/backend/src/data/datasources/remote/amdl_http_downloader.py#L145-L164) calls `self._idle_task.cancel()` on itself when invoked from `_idle_worker()`. At the first `await`, `asyncio.CancelledError` (`BaseException`, bypassing `except Exception:`) aborts `close()` before `self._playwright = None` (or `self._context = None`) executes. When `self._context` is `None` and `self._playwright` points to a stopped Node driver (`Connection._closed_error = TargetClosedError`), every future `launch_persistent_context()` fails immediately with `TargetClosedError` until server restart. Additionally, there is no liveness check or recovery if Chromium crashes mid-session.
2. **Unsafe non-atomic FFmpeg destination writes & orphan subprocesses on cancel:**
   [`AmdlHttpTrackDownloader.download_track()`](file:///g:/AI/Projects/muisc-digger/backend/src/data/datasources/remote/amdl_http_downloader.py#L305-L344) writes FFmpeg remux output directly to `dest_file` before `_verify_audio_file()` validates it, and does not kill active `ffmpeg`/`ffprobe` subprocesses when cancelled. Cancelling or failing during a forced re-download (`force=True`) can overwrite or delete an existing valid track file and leave an FFmpeg process behind.
3. **`dig serve` hangs on shutdown with the UI open:**
   [`serve`](file:///g:/AI/Projects/muisc-digger/backend/src/presentation/cli/commands.py#L1724-L1749) calls `uvicorn.run(...)` with `timeout_graceful_shutdown=None` (infinite wait). Because [`App.tsx`](file:///g:/AI/Projects/muisc-digger/frontend/src/App.tsx#L97-L101) holds an open `EventSource("/api/jobs/stream")` while [`JobManager.stream()`](file:///g:/AI/Projects/muisc-digger/backend/src/presentation/api/job_manager.py#L200-L221) blocks on `queue.get()` and `uvicorn` runs `lifespan.shutdown()` only *after* `_wait_tasks_to_complete()`, shutdown hangs indefinitely when the UI is open — and active browser downloads can stall up to 60s if not interrupted on shutdown. Furthermore, Uvicorn's `config.loaded_app` is wrapped by `ProxyHeadersMiddleware` (which has no `.state`), so a shutdown hook must receive the original `FastAPI` `app` explicitly and enforce a single bounded deadline across the entire shutdown lifecycle.
4. **Opaque live stages, silent single-track status, generic timeouts, misleading batch failures & stale Builder state:**
   - [`JobManager._run_download_tracks()`](file:///g:/AI/Projects/muisc-digger/backend/src/presentation/api/job_manager.py#L679-L680) immediately overwrites its initial `"Starting..."` message with `""`, and [`DownloadTracks.download_many()`](file:///g:/AI/Projects/muisc-digger/backend/src/domain/use_cases/download_tracks.py#L115-L146) emits progress only *after* each track finishes/fails with no coarse stage updates (launching browser, waiting on provider, remuxing, verifying, saving) and no stage-specific timeout errors.
   - [`DownloadButton`](file:///g:/AI/Projects/muisc-digger/frontend/src/components/ui.tsx#L243-L288) only renders `…` while downloading one track at a time and hides the failure reason inside a hover `title=` attribute instead of visibly showing `"Downloading Artist — Title"` and the failure reason.
   - `JobManager._run()` marks `download-tracks` `"done"` even when every track fails (`downloaded == 0, failed > 0`); [`Pipeline.tsx`](file:///g:/AI/Projects/muisc-digger/frontend/src/views/Pipeline.tsx#L47-L53) hides `resultEntries` (`LAST RESULT` counts and per-track errors) whenever `job.status === "error"`; and `errors` renders as a truncated single-line JSON string.
   - [`Builder.tsx`](file:///g:/AI/Projects/muisc-digger/frontend/src/views/Builder.tsx#L378-L390) never refreshes `useCrateStore` tracks after `download-tracks` settles, leaving downloaded tracks marked missing.
5. **Unmeasured sluggishness & hidden LanceDB work on downloads:**
   Historical `updated_at` timestamps in `storage/app.db` (`~54–61s` gaps between manual single-track completions) only reflect inter-completion wall-clock intervals (which include user pacing between clicks), **not** isolated per-track stage timings. Code inspection does show clear bottlenecks to measure: `AmdlHttpTrackDownloader` creates a fresh tab, waits for `wait_until="networkidle"`, closes the tab after every track, and runs 3 FFmpeg/FFprobe subprocesses; meanwhile, `DownloadTracks`, HTTP `download_track`, and CLI `dig download` call `get_by_id()` (loading the 512-dim LanceDB vector) + `upsert_many()` (re-reading and re-writing the vector in LanceDB), and `_bump_catalog_revision()` in [`HybridTrackRepository`](file:///g:/AI/Projects/muisc-digger/backend/src/data/repositories/track_repository.py#L141-L158) calls `_sync_catalog_revision()` → `vectors.refresh()` whenever the revision is stale.

---

## 2. Constraints & Non-Goals

- **No SQLite schema or migration changes.**
- **No changes to `CrossProcessCatalogWriteLock` behavior or lock boundaries.**
- **No arbitrary timeout increases or parallel downloads:** Keep `AMDL_TIMEOUT_SECONDS=60` and `asyncio.Semaphore(1)` unless recorded stage measurements demonstrate a concrete, justified requirement.
- **Pure stdlib `domain/` (including no clocks in `domain/`):** `DownloadTracks` must inject any clock (`clock: Callable[[], float] | None = None`) from `container.py`, keeping all direct clock reads in adapters/presentation (`tests/domain/test_domain_purity.py` must pass unmodified).
- **Measurement-first optimization in this same PR:** Build a repeatable benchmark command (`backend/scripts/bench_download_pipeline.py`) with deterministic fixtures, measure baseline stage durations first (cold vs. warm runs, plus failure timings), then fix confirmed bottlenecks and record before/after outputs from the exact same command.
- **No live `storage/` writes in automated tests.**

---

## 3. Approaches Considered & Selected Design

### 3.1 Clean `dig serve` Shutdown
- **Alternative rejected:** Passing only `timeout_graceful_shutdown=5`, reading `config.loaded_app` (`ProxyHeadersMiddleware`, lacking `.state`), using `asyncio.wait_for(asyncio.gather(...))` (in Python, `asyncio.wait_for` awaits cancellation cleanup unwinding *after* timeout, turning a 20 ms budget into hundreds of milliseconds), or adding a force-kill `threading.Timer(..., os._exit(0))` (masks hung threads/subprocesses instead of shutting down cleanly on Windows).
- **Selected (Option A):** Pass the original `FastAPI` `app` explicitly to `GracefulUvicornServer(config, app=app)` and enforce a **single overall shutdown deadline** (`deadline = time.monotonic() + shutdown_deadline`, default `5.0s`) via non-blocking `await_within_deadline(...)` (`asyncio.create_task` + `asyncio.wait({task}, timeout=remaining)`, cancelling pending tasks on expiry without awaiting delayed `finally:` unwinding) and clean Playwright/subprocess/executor teardown (**zero force-kill timer / zero `os._exit`**):
  1. Pre-wait `shutdown_runtime(app, timeout=min(shutdown_deadline * 0.4, max(0.0, deadline - now - teardown_reserve)))`: wakes `/api/jobs/stream` synchronously via `JobManager.close_streams()`, and **concurrently** cancels/drains active jobs (`JobManager.shutdown`) and calls `track_downloader.close(shutting_down=True)` inside `await_within_deadline` (never `asyncio.wait_for`).
  2. `uvicorn.Server.shutdown()` connection drain with `timeout_graceful_shutdown = max(0.0, deadline - time.monotonic() - teardown_reserve - 0.1)`, itself wrapped inside `await_within_deadline(..., timeout=max(0.0, deadline - time.monotonic()))` so Uvicorn's own internal `asyncio.wait_for` cannot exceed `deadline`.
  3. `lifespan` `finally:` cleanup bounding both `manager.shutdown(...)` and `container.close()` inside `await_within_deadline` within remaining budget before `deadline`.
  4. `GracefulUvicornServer.run()` uses `asyncio.Runner` and bounds default-executor teardown (`await loop.shutdown_default_executor(timeout=max(0.05, remaining))`) before exiting cleanly — **with no force-kill timer and no `os._exit`**, proven via a real Windows OS subprocess exit test with open SSE and delayed cancellation cleanup.

### 3.2 Refreshing Builder While Preserving Concurrent Edits & Same-Tab Single-Track Queue
- **Builder refresh (Option A):** Add a read-only `POST /api/catalog/tracks/lookup` endpoint backed by `track_repository.get_many(track_ids)` and `get_heard_ids_for(...)`, and `mergeTracks(updated)` on `useCrateStore` to patch matching track IDs **in-place** against the live crate array at job settlement — preserving concurrent adds, removes, and reorders.
- **Same-tab FIFO single-track download queue:** Clicking download on tracks A, B, C rapidly in the UI enqueues them into a frontend FIFO queue (`concurrency = 1`) rather than firing overlapping `POST /api/catalog/tracks/{id}/download` requests: A runs as `Downloading`, B and C display `Queued` and auto-start in order, duplicate clicks on already-active/queued track IDs are deduplicated, a failed track records its visible error and **never stops** subsequent queued tracks, and backend `acquire_catalog_write_lock` stays intact.
- **Explicit write-lock scope boundary:** Because queueing lives in the active browser tab (`1` active single-track transfer at a time), it serializes user clicks and avoids redundant HTTP contention, **but it is explicitly a same-tab queue — it does NOT coordinate across separate browser tabs or unblock unrelated catalog write operations while a batch `download-tracks` job holds `catalog_write_lock`**.

---

## 4. Detailed Component Specification

### 4.1 Browser Lifecycle, Recovery, Atomic FFmpeg Output & Timeout Errors (`AmdlHttpTrackDownloader`)
File: `backend/src/data/datasources/remote/amdl_http_downloader.py`

1. **Idle Shutdown Safety & Startup-Race Protection (`_schedule_idle_shutdown`, `_idle_worker`, `close`):**
   - Maintain `_idle_generation: int` incremented when `_download_via_browser()` starts or `_schedule_idle_shutdown()` schedules a timer.
   - `close(self, *, shutting_down: bool = False, timeout: float = 5.0)` must **never** cancel `self._idle_task` when `self._idle_task is asyncio.current_task()`. Cancel `_idle_task` only when called externally.
   - `_idle_worker(expected_gen)` clears `self._idle_task = None` if still current, acquires `self._semaphore`, verifies `_idle_generation == expected_gen`, and calls `await self.close(shutting_down=False)` cleanly.
   - **Idle cleanup vs. active FFmpeg isolation:** Because FFmpeg remux and `_verify_audio_file()` run **outside** `self._semaphore`, `close(shutting_down=False)` (idle browser cleanup) MUST only close browser handles (`_active_page`, warm `_page`, `_context`, `_playwright`) and MUST NOT set `self._shutting_down = True`, cancel startup tasks, or touch/kill `self._active_procs` (`ffmpeg`/`ffprobe`).
   - **Shutdown startup-race & work-rejection guard (`close(shutting_down=True)`):**
     - `close(shutting_down=True)` sets `self._shutting_down = True` immediately up front (idempotent: a later `close(shutting_down=False)` from `Container.close()` never resets `_shutting_down` back to `False`), cancels any tracked in-flight resource-creation tasks (`_startup_tasks`) if not the current task, kills and awaits `self._active_procs`, and captures/clears `_active_page`, `_page`, `_context`, and `_playwright` up front enforcing `None` in `finally:` within `timeout`.
     - `download_track()`, post-`_semaphore` acquisition in `_download_via_browser()`, `_ensure_context()`, and `_run_subprocess()` reject new work immediately when `self._shutting_down` is `True`.
     - Every resource creation `await` (`async_playwright().start()`, `launch_persistent_context()`, `ctx.new_page()`, `asyncio.create_subprocess_exec()`) runs tracked in `_startup_tasks` with an **immediate post-`await` check** (and `except BaseException:` cleanup if a newly created handle/process was returned just as cancellation/shutdown occurred): if `self._shutting_down` became `True` while awaiting startup, close/kill the newly created handle or process right there without registering it or proceeding, and raise!
2. **Liveness & Disconnected-Browser Recovery (`_ensure_context`, `_download_via_browser`):**
   - Check `_is_playwright_alive()` (`_impl_obj._connection._closed_error is None` when present) and `_is_context_alive()` (`browser.is_connected() is not False`) before reusing handles; reset cleanly if stale.
   - Preserve compatibility with 2-argument `_download_via_browser(url, output_path)` overrides (inspect signature before forwarding `on_stage`).
   - If `launch_persistent_context(...)` or browser calls inside `_download_via_browser()` raise `TargetClosedError` (or closed-target `Error`) while `not self._shutting_down`, reset handles cleanly and retry **once** with a fresh Playwright/Chromium instance. Never retry on `CancelledError` or when `self._shutting_down` is `True`.
3. **Atomic FFmpeg Staging & Subprocess Cancellation Safety (`download_track`, `_run_subprocess`, `_verify_audio_file`):**
   - Allocate a temporary staging path inside `out_dir` (via `tempfile.mkstemp(prefix=".staging_", suffix=".m4a", dir=str(out_dir))`) and **immediately `os.close(staged_fd)`** before passing `temp_staged` to FFmpeg (preventing Windows file-handle locks) — never writing FFmpeg output directly to `dest_file`.
   - Validate `temp_staged` via `_verify_audio_file(temp_staged, track)`.
   - Only after verification passes, atomically replace `dest_file` via `os.replace(temp_staged, dest_file)`.
   - Register every spawned subprocess (`ffmpeg` remux, `ffprobe`, `ffmpeg` decode check) in `self._active_procs` and wrap it in `try ... except BaseException:` so on `asyncio.CancelledError`, `TimeoutError`, or error:
     - If `proc.returncode is None`, call synchronous `proc.kill()` (suppressing `ProcessLookupError`) and `await asyncio.shield(proc.wait())` (with bounded fallback) before `finally:` unlinks `temp_raw`/`temp_staged`, preventing `WinError 32` handle locks, leaving zero orphaned `ffmpeg`/`ffprobe` processes, and preserving any pre-existing `dest_file` byte-for-byte.
4. **Coarse Live Stages, Stage-Specific Timeout Errors & Real Stage/Failure Logging:**
   - Support an optional `on_stage: Callable[[str], None] | None = None` callback on `download_track` (invoked for `"launching_browser"`, `"waiting_on_provider"`, `"remuxing"`, `"verifying"`).
   - Log real per-track stages (`launching_browser`, `waiting_on_provider`, `remuxing`, `verifying`), elapsed completion timings, and stage-specific failure exceptions/timeouts cleanly via `LOGGER` (`track.id`, `track.display_name`, active stage).
   - **Important Playwright MRO safeguard:** `playwright.async_api.TimeoutError` inherits from `playwright._impl._errors.Error`, **not** Python built-in `TimeoutError`. Catch both `(TimeoutError, asyncio.TimeoutError)` and Playwright's `TimeoutError` at each stage (`goto`, `selector`, `amdl_download`, `remux`, `verify`) and map to descriptive `RuntimeError` messages naming the stage and timeout budget; record per-stage monotonic elapsed seconds in `TrackDownloadResult.timings`.

### 4.2 Clean Deadline-Bounded Server Shutdown (`JobManager`, `app.py`, `server.py`, `commands.py`)
Files: `backend/src/presentation/api/job_manager.py`, `backend/src/presentation/api/app.py`, `backend/src/presentation/api/server.py`, `backend/src/presentation/cli/commands.py`

1. **`JobManager` Stream Shutdown:**
   - Add `self._shutdown_event = asyncio.Event()` and `close_streams()` which sets `_shutdown_event`.
   - Update `stream(request)` to await both `queue.get()` and `self._shutdown_event.wait()` (with `_HEARTBEAT_SECONDS` timeout), exiting immediately on shutdown without emitting invalid SSE frames.
   - Add `async def shutdown(self, *, drain_timeout: float = 2.0) -> None` which calls `close_streams()`, cancels `self._task` if active, awaits completion via `await_within_deadline` (never blocking on delayed cancellation unwinding past `drain_timeout`), and ensures `job.status = "cancelled"` / `job.stage = "Cancelled"` if the task was still marked `"running"`.
2. **Explicit-App `GracefulUvicornServer`, Hard Deadline Helper & Process Exit:**
   - Add `await_within_deadline(awaitable, timeout: float, *, label: str) -> bool` (`app.py`): runs `asyncio.create_task`, waits via `asyncio.wait({task}, timeout=max(0.0, timeout))`, and if pending cancels `task`, attaches a done-callback exception consumer, and returns `False` **immediately** without awaiting delayed cancellation unwinding.
   - Define `async def shutdown_runtime(app: FastAPI, *, timeout: float = 2.0) -> None` in `app.py` operating directly on the passed `FastAPI` instance (`app.state.job_manager` and `app.state.container`):
     1. Call `manager.close_streams()` synchronously.
     2. Run `track_downloader.close(shutting_down=True, timeout=timeout)` and `manager.shutdown(drain_timeout=timeout)` concurrently inside `await_within_deadline(..., timeout=timeout, label="shutdown_runtime")`.
   - Define `GracefulUvicornServer(uvicorn.Server)` in `server.py` accepting `app: FastAPI` explicitly (and `shutdown_deadline: float = 5.0`), computing a single monotonic deadline `deadline = time.monotonic() + self._shutdown_deadline` and `teardown_reserve = min(1.0, self._shutdown_deadline * 0.3)`:
     1. In `run(sockets=None)`: drives `self.serve(sockets=sockets)` via `asyncio.Runner` and bounds default-executor shutdown (`await loop.shutdown_default_executor(timeout=max(0.05, remaining))`) so executor cleanup does not stall clean exit — **with no force-kill timer and no `os._exit`**.
     2. Runs `await shutdown_runtime(self._app, timeout=min(self._shutdown_deadline * 0.4, max(0.0, deadline - time.monotonic() - teardown_reserve)))`.
     3. Sets `self._app.state._shutdown_deadline = deadline` and `self.config.timeout_graceful_shutdown = max(0.0, deadline - time.monotonic() - teardown_reserve - 0.1)`, and bounds `super().shutdown(sockets=sockets)` inside `await_within_deadline(..., timeout=max(0.0, deadline - time.monotonic()), label="uvicorn.shutdown")` so Uvicorn's internal `wait_for` cannot exceed `deadline`.
   - In `app.py` `lifespan` `finally:`, bound `manager.shutdown(...)` and `container.close()` inside `await_within_deadline` against `max(0.0, deadline - time.monotonic())` when `owns_container` is `True` (or default deadline when standalone).
   - `commands.py:serve()` launches `create_uvicorn_server(create_app(), host=host, port=port, log_level="info", shutdown_deadline=5.0).run()`.

### 4.3 Live Coarse Stages, Batch Failure Semantics & Clock-Pure Domain (`DownloadTracks`, `JobManager`)
Files: `backend/src/domain/interfaces/downloader.py`, `backend/src/domain/use_cases/download_tracks.py`, `backend/src/presentation/api/job_manager.py`, `backend/src/container.py`

1. **Domain Purity & Contracts:**
   - `TrackDownloadResult` adds validated `timings: tuple[tuple[str, float], ...] = ()` (non-empty `str` keys, non-negative finite `float` values excluding `bool`).
   - `BatchDownloadProgress` adds `phase: Literal["starting", "stage", "completed"] = "completed"` and `stage: str = "downloading"`.
   - `BatchDownloadResult` adds validated `timings: tuple[tuple[str, float], ...] = ()`.
   - `DownloadTracks.__init__` accepts optional `clock: Callable[[], float] | None = None` (wired to `time.monotonic` in `container.py`; skips `repo_read`/`repo_write` timing cleanly when `clock is None`, keeping zero `import time` and zero `loop.time()` calls in `domain/`).
2. **Coarse Live Progress Events:**
   - Deduplicate `track_ids` (preserving order) before setting `JobManager` `total` so `job.total` matches `DownloadTracks.download_many()`.
   - Before calling `_downloader.download_track`, `DownloadTracks.download_many()` emits `phase="starting", stage="starting", processed=idx, current_track=track_label`.
   - While `_downloader.download_track` runs, forwarded `on_stage` notifications (passing `on_stage` only if accepted by `_downloader.download_track` signature) emit `phase="stage", stage=stage_name, processed=idx, current_track=track_label` (`launching_browser`, `waiting_on_provider`, `remuxing`, `verifying`).
   - Before persisting to the repository, emits `phase="stage", stage="saving", processed=idx, current_track=track_label`.
   - After completion/skip/failure of track `idx`, emits `phase="completed", stage="downloading", processed=idx + 1, current_track=track_label`.
   - `DownloadTracks` emits progress events without duplicating logging in `domain/`; `JobManager._run_download_tracks()` and `catalog.py:download_track()` (alongside `AmdlHttpTrackDownloader`) log real per-track stage transitions, completion timings, and caught failure errors via `LOGGER`.
   - `JobManager._run_download_tracks()` preserves its initial `"Starting download..."` message (never wiping it with empty `_progress()`), maps each coarse stage to `job.stage` and human-readable `job.message` (e.g. `"Waiting on provider — Artist - Title (1/5)"`), and streams over SSE.
3. **Batch Outcome Classification:**
   - `outcome = "failed"` when `result.failed > 0 and result.downloaded == 0`.
   - `outcome = "partial"` when `result.failed > 0 and result.downloaded > 0`.
   - `outcome = "success"` when `result.failed == 0`.
   - Store `job.result = {"outcome": outcome, "total": result.total, "downloaded": result.downloaded, "skipped": result.skipped, "failed": result.failed, "errors": list(result.errors), "timings": dict(result.timings)}`.
   - When `outcome == "failed"`, raise `RuntimeError(f"All {result.failed} track download(s) failed")` so `job.status == "error"` and SSE emits `"error"` **while keeping `job.result` populated**.

### 4.4 Frontend UI: Pipeline Error/Count Display & Edit-Preserving Builder Refresh
Files: `backend/src/presentation/api/schemas.py`, `backend/src/presentation/api/routes/catalog.py`, `frontend/src/types/apiTypes.ts`, `frontend/src/api/client.ts`, `frontend/src/stores/crateStore.ts`, `frontend/src/components/ui.tsx`, `frontend/src/views/downloadResultState.ts`, `frontend/src/views/pipelineParams.ts`, `frontend/src/views/Pipeline.tsx`, `frontend/src/views/Builder.tsx`

1. **`POST /api/catalog/tracks/lookup`:**
   - Read-only endpoint accepting `TrackLookupRequest(track_ids: list[str] = Field(..., min_length=1, max_length=500))`, calling `track_repository.get_many(track_ids)` (SQLite only) and `get_heard_ids_for(...)`, returning `{"tracks": [...]}`.
2. **`Pipeline.tsx` (`LAST RESULT`):**
   - Always render structured counts (`total`, `downloaded`, `skipped`, `failed`, `outcome`, formatted `timings`) whenever `job.result` has entries, **including when `job.status === "error"`**.
   - Exclude `errors` from the summary `<dl>` key-value grid so failed tracks render exclusively as an explicit list (`data-testid="job-errors"`), one item per failed track, never duplicated or truncated to single-line JSON.
   - Show an explicit warning notice when `outcome === "partial"`, and show the error header alongside the counts and errors when `job.status === "error"`.
   - Update `pipelineParams.ts` and `Builder.tsx` copy from `"30s previews"` to full-track download wording.
3. **Visible Same-Tab Single-Track Download Queue (`downloadResultState.ts`, `downloadActivityStore.ts`, `DownloadButton`, `App.tsx`) & Edit-Preserving `Builder.tsx` Refresh:**
   - Implement a same-tab FIFO single-track download queue (`concurrency = 1`, `enqueueSingleDownload(track, ...)`) shared across `DownloadButton` (`ui.tsx`) and a global `SingleDownloadBanner` rendered in `App.tsx` (visible across all routes):
     - Clicking track A, B, and C quickly immediately starts A (**`Downloading Artist A — Title A`**) and puts B and C in the visible queue (**`Queued`** badge on each button and listed in `SingleDownloadBanner` `data-testid="single-download-queue"`), automatically promoting B then C sequentially with only one HTTP transfer active at a time.
     - **Duplicate-click protection:** Enqueuing a `track.id` that is already active or queued is a no-op across all views/buttons in the tab.
     - **Continue on failure:** If A fails, record A's visible error reason (**`${track.artist} — ${track.title}: ${error}`**, shown visibly in `data-testid="single-download-errors"` with a dismiss button alongside `"RETRY"` on the button — never hidden only in `title=`) and automatically proceed to B.
     - **Write-lock preservation & explicit scope:** Preserves backend `acquire_catalog_write_lock` (`download_track` still locks per active transfer). Explicitly scoped as a **same-tab UI queue**: it does not coordinate across separate browser tabs or unblock unrelated catalog writes while a `download-tracks` batch holds `catalog_write_lock`.
   - `mergeTracks(updated)` updates matching tracks by `id` in the live `useCrateStore.tracks` array while preserving current order, additions, and removals made during single or batch downloads.
   - `Builder.tsx` watches `useJobsStore((s) => s.job)` for settled `"download-tracks"` jobs (`done | error | cancelled`), no-ops lookup when `liveIds.length === 0` and chunks `api.lookupTracks(...)` in batches of up to `500` IDs, calls `mergeTracks(allUpdated)`, refreshes saved set metadata list if `loadedSetId != null` (without overwriting the crate), and reports outcome status/errors.
   - Completed single-track downloads in the queue automatically call `mergeTracks([updated])` on success.

### 4.5 Zero Per-Track LanceDB Access on Download Paths & Reproducible Benchmarking
Files: `backend/src/domain/interfaces/repositories.py`, `backend/src/data/repositories/track_repository.py`, `backend/src/domain/use_cases/download_tracks.py`, `backend/src/presentation/api/routes/catalog.py`, `backend/src/presentation/cli/commands.py`, `backend/scripts/bench_download_pipeline.py`

1. **Eliminating All Per-Track LanceDB Access on Single, Batch, HTTP & CLI Download Paths:**
   *(Note: Starting the CLI or API server still constructs the normal `Container`, which opens LanceDB at startup; the requirement here is **zero per-track LanceDB reads, writes, or `vectors.refresh()` calls** when downloading or checking audio.)*
   - Add non-abstract default methods on `ITrackRepository`: `get_metadata_by_id(track_id)` and `set_local_path(track_id, local_path)` (preserving existing test doubles and `test_interfaces.py`).
   - In `HybridTrackRepository`:
     - `get_metadata_by_id(track_id)` queries `SELECT * FROM tracks WHERE id = ?` and returns `row_to_track(row)` without `_sync_catalog_revision()` or `vectors.get_vector()`.
     - `set_local_path(track_id, local_path)` validates non-empty `track_id` and stripped non-empty `local_path`, executes `UPDATE tracks SET local_path = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?` (the SQLite `trg_tracks_rev_upd` trigger already increments `cache_revisions`), and calls `self._invalidate_taste_cache()` **without calling `_bump_catalog_revision()` or `_sync_catalog_revision()`**, guaranteeing **zero** per-track `vectors.refresh()`, `vectors.get_vector()`, `vectors.get_vectors()`, or `vectors.upsert_many()` calls even when `_seen_catalog_revision` is stale.
   - Switch **all** callers along the download paths to `get_metadata_by_id()`, `get_heard_ids_for([track_id])`, and `set_local_path()`:
     - `DownloadTracks.download_one()` and `download_many()`
     - `catalog.py:download_track()` (`POST /api/catalog/tracks/{track_id}/download` post-download lookup + `get_heard_ids_for([track_id])`) and `catalog.py:get_track_audio()`
     - `commands.py:download()` (`dig download <track_id>` pre-check)
2. **Reproducible Before/After Benchmark (`backend/scripts/bench_download_pipeline.py`):**
   - Repeatable CLI script running against deterministic isolated temp fixtures (SQLite + 10k-row LanceDB in `%TEMP%` plus local HTTP + Playwright + real FFmpeg/FFprobe harness with a deterministic fast failure fixture — never touching live `storage/` and keeping `AMDL_TIMEOUT_SECONDS=60` and `Semaphore(1)`):
     - Reports **cold** first-track vs. **warm** subsequent-track stage timings (`browser_ensure_s`, `goto_s`, `selector_s`, `amdl_download_s`, `remux_s`, `verify_s`, `repo_read_s`, `repo_write_s`) and **failed** track timings/error count alongside successful timings.
     - Distinguishes stale-revision persistence (`_seen_catalog_revision` stale before download) and asserts exact per-track LanceDB invocation counts (`refresh`, `get_vector`, `get_vectors`, `upsert_many`).
   - **Baseline first, then confirmed optimizations:** Run the benchmark before Task 5 optimization edits (`get_by_id` + `upsert_many` + unoptimized browser flow), fix the confirmed bottlenecks (per-track SQLite-only `set_local_path` / `get_metadata_by_id`, plus only the browser/FFmpeg overheads confirmed by the numbers, such as gated warm page reuse after clean success with `#fetch-button` readiness check and fresh-page fallback), then re-run the identical benchmark command and record exact before/after numbers and failure metrics.
