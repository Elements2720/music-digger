# Downloader Lifecycle, Clean Shutdown, Batch UX & Performance — Spec & Plan Audit

**Verdict: PASS -> UPDATED WITH FINAL ACCEPTANCE CRITERIA (Inline Execution / Single PR / Fresh Worktree)**

Audit of:
- [Design Spec](../specs/2026-11-29-downloader-lifecycle-and-batch-ux-design.md)
- [Implementation Plan](../plans/2026-11-29-downloader-lifecycle-and-batch-ux.md)

against `master` (`a925a13`). No production code or worktree has been started yet.

## Baseline & Code Checks Verified During Audit

- Inspected installed `uvicorn 0.54.0` (`uvicorn/server.py` `Server.shutdown`, `Server._serve`, `Server.run`, `Server.capture_signals`, `Server.handle_exit`, and `uvicorn/config.py` `Config.load`):
  - `Config.load()` wraps `loaded_app` in `ProxyHeadersMiddleware` when `proxy_headers=True`, stripping `.state`. Passing `app: FastAPI` explicitly to `GracefulUvicornServer` is required.
  - `Server.shutdown` sleeps `await asyncio.sleep(0.1)` unconditionally, calls `await asyncio.wait_for(self._wait_tasks_to_complete(), timeout=self.config.timeout_graceful_shutdown)`, cancels `server_state.tasks` on timeout, and then calls `await self.lifespan.shutdown()`.
  - `capture_signals()` handles `(SIGINT, SIGTERM, SIGBREAK)` on Windows and re-raises captured signals after `serve()` exits cleanly (`CTRL_BREAK_EVENT` fires `SIGBREAK`).
  - Python 3.13 `asyncio.Runner.close()` calls `loop.shutdown_default_executor()` with a `300.0`s default (`BaseEventLoop.shutdown_default_executor` defaults `timeout=None`, while `Runner.close()` passes `300` seconds) unless `GracefulUvicornServer.run()` invokes `await loop.shutdown_default_executor(timeout=remaining)` inside remaining budget — and clean process teardown (killing subprocesses, closing Playwright/SQLite/LanceDB, and non-blocking async deadline waits) enables clean Windows OS process exit **without** a force-kill timer or `os._exit`.
- Inspected installed `playwright` (`playwright._impl._errors.TimeoutError`, `BrowserContext.browser`, `Connection._closed_error`):
  - `issubclass(playwright.async_api.TimeoutError, TimeoutError)` is `False`; Playwright `TimeoutError` inherits only from `playwright._impl._errors.Error -> Exception`.
- Inspected `backend/src/presentation/api/app.py:73` (`owns_container = app.state.container is None`), `job_manager.py:175-192`, `amdl_http_downloader.py`, `track_repository.py`, `sqlite_client.py:342-346`, `catalog.py:295-347`, `commands.py:1693-1750`, `frontend/src/components/ui.tsx:243-288`, `frontend/src/components/Shell.tsx:270-305`, `frontend/src/App.tsx:112-130`, and existing tests (`test_amdl_downloader.py`, `test_job_manager.py`, `test_interfaces.py`, `test_domain_purity.py`).

## Revisions Recorded & Verified

### R1. Hard Shutdown Deadline Without `asyncio.wait_for` Unwind Hangs + Timer-Free Windows Process Exit
- Replaced `asyncio.wait_for(gather(...))` across `shutdown_runtime()`, `JobManager.shutdown()`, `lifespan` `finally:`, and `GracefulUvicornServer.shutdown()` (`super().shutdown(...)`) with `await_within_deadline(...)` backed by `asyncio.create_task` + `asyncio.wait({task}, timeout=max(0.0, timeout))` + `task.cancel()` + done-callback exception consumer, returning immediately at deadline without waiting for delayed cancellation unwinding.
- Removed the `os._exit` / daemon `threading.Timer` force-kill workaround; `GracefulUvicornServer.run()` uses `asyncio.Runner` with bounded `loop.shutdown_default_executor(timeout=max(0.05, remaining))` and relies on clean task/subprocess/Playwright teardown so the OS process exits cleanly on Windows.
- Retains explicit budget reservation for `lifespan.shutdown()` (`teardown_reserve = min(1.0, shutdown_deadline * 0.3)`) minus Uvicorn's `0.1s` pre-wait sleep (`max(0.0, ...)` — never `max(0.25, remaining)`).
- Covered in `test_server_shutdown.py` (`proxy_headers=True`, `create_app()` with patched `Container` -> `owns_container=True`): idle SSE, active single HTTP download, active batch download, slow `container.close()`, `test_shutdown_delayed_cancellation_cleanup_returns_within_budget`, and `test_shutdown_process_exits_cleanly_on_windows_without_force_kill`.

### R2. Shutdown Startup-Race Rejection & Cleanup + Idle Browser vs. Active FFmpeg Isolation
- `AmdlHttpTrackDownloader` rejects new work immediately once `_shutting_down=True`, tracks resource-creation awaits (`async_playwright().start()`, `launch_persistent_context()`, `new_page()`, `create_subprocess_exec()`) in `_startup_tasks`, and re-checks `_shutting_down` immediately after every creation `await` with immediate close/kill on late return or cancellation.
- Split `close(shutting_down=False)` (idle browser cleanup only: **never** sets `_shutting_down`, never cancels startup tasks, never kills `self._active_procs`) from `close(shutting_down=True)` (monotonically sets `_shutting_down = True`, cancels `_startup_tasks`, synchronously kills `_active_procs`, closes browser handles).
- Covers atomic FFmpeg temp staging (`mkstemp` + `os.close(staged_fd)` inside `out_dir`, verify then `os.replace`), synchronous `proc.kill()` + `await asyncio.shield(proc.wait())`, catching both `playwright.async_api.TimeoutError` and built-in `TimeoutError`, real `LOGGER` per-track stage/failure logs, and 2-arg `_download_via_browser` compat.
- Covered in `test_amdl_downloader.py` including `test_shutdown_while_browser_and_ffmpeg_are_starting_rejects_and_closes_late_resources` and `test_idle_browser_cleanup_does_not_kill_active_ffmpeg_job`.

### R3. Visible Same-Tab FIFO Download Queue + Batch UX & Edit-Preserving Builder Refresh
- **Same-tab FIFO single-track queue (`downloadActivityStore.ts`, `downloadResultState.ts`, `SingleDownloadBanner` in `App.tsx`, `DownloadButton` in `ui.tsx`):**
  - Rapid clicks on A, B, C immediately start A (**`"Downloading Artist A — Title A"`**), show B and C as **`Queued`** on buttons and in `data-testid="single-download-queue"`, and automatically advance B then C (`concurrency = 1`).
  - Duplicate clicks on an already-active or already-queued `track.id` across any button/view in the tab are deduplicated (no duplicate transfer).
  - A failed track records a visible error (`data-testid="single-download-errors"` with dismiss button alongside `"RETRY"`) and **never stops** subsequent queued tracks.
  - Preserves backend `acquire_catalog_write_lock` per active transfer, with the explicit scope boundary that this **same-tab queue does not coordinate across browser tabs or unblock unrelated catalog writes during a running `download-tracks` batch**.
- **Batch stages, errors & Builder refresh:** `DownloadTracks` emits `starting`/`stage`/`completed` events via injected `clock` (zero `time` or `loop.time()` in `domain/`), logs real per-track stages & failures, updates `test_job_manager.py:584-590`, renders counts + `errors` (`data-testid="job-errors"`, excluded from `<dl>`) in `Pipeline.tsx` even on `"error"`, and refreshes `useCrateStore` via chunked (`<=500`) `POST /api/catalog/tracks/lookup` + `mergeTracks` preserving concurrent crate edits.

### R4. Zero Per-Track LanceDB Access & Reproducible Same-PR Benchmark
- Clarified wording: CLI/API startup still constructs the normal `Container` (opening LanceDB); single, batch, HTTP (`download_track` including `get_heard_ids_for([track_id])`, `get_track_audio`, `lookup`), and CLI `dig download` paths perform **zero per-track LanceDB reads, writes, or `vectors.refresh()` calls**, even when `_seen_catalog_revision` is stale (`set_local_path` validates stripped non-empty paths and relies on SQLite trigger `trg_tracks_rev_upd` + `_invalidate_taste_cache()`).
- Repeatable `backend/scripts/bench_download_pipeline.py` (cold vs. warm vs. fast-fail + exact LanceDB counters, keeping `AMDL_TIMEOUT_SECONDS=60` and `Semaphore(1)`) captures BEFORE baseline in Task 5 Step 1 prior to Task 5 optimization edits and verifies AFTER gains in the same PR.

## Final Acceptance Matrix

| # | Acceptance Criterion | Spec & Plan Coverage |
|---|---|---|
| 1 | Playwright idle self-cancel, `TargetClosedError` recovery, startup-race rejection/cleanup & idle vs. active FFmpeg isolation | Spec §4.1, Plan Task 1 |
| 2 | Atomic FFmpeg temp staging & synchronous `kill()` + `wait()` preserving pre-existing `dest_file` | Spec §4.1, Plan Task 1 |
| 3 | Explicit-app single-deadline shutdown (`asyncio.wait`, never `wait_for(gather)`), `ProxyHeadersMiddleware`-safe & clean Windows exit **without force-kill timer** | Spec §3.1/§4.2, Plan Task 2 |
| 4 | Real per-track stage & failure logging; coarse batch stages & honest partial/total failure UI | Spec §4.1/§4.3/§4.4, Plan Tasks 1/3/4 |
| 5 | Visible same-tab FIFO single-track queue (A active `"Downloading Artist — Title"`, B/C `"Queued"` auto-drain, dedup, continue-on-failure, visible errors, explicit batch lock scope) & edit-preserving Builder refresh | Spec §3.2/§4.4, Plan Task 4 |
| 6 | Zero per-track LanceDB access (stale-revision tested) & repeatable before/after cold/warm/failure benchmark in one PR | Spec §4.5, Plan Task 5 |
