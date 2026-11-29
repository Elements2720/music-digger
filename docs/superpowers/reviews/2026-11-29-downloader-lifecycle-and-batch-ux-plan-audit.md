# Downloader Lifecycle, Clean Shutdown, Batch UX & Performance — Spec & Plan Audit

**Verdict: PASS -> READY FOR FINAL APPROVAL (Single PR / Inline Execution on Isolated Worktree)**

Audit of:
- [Design Spec](../specs/2026-11-29-downloader-lifecycle-and-batch-ux-design.md)
- [Implementation Plan](../plans/2026-11-29-downloader-lifecycle-and-batch-ux.md)

against `master` (`a925a13`). No production code has been modified or started.

## Baseline & Code Checks Verified During Audit

- Inspected installed `uvicorn 0.54.0` (`uvicorn/server.py` `Server.shutdown`, `Server._serve`, `Server.run` and `uvicorn/config.py` `Config.load`):
  - `Config.load()` wraps `loaded_app` in `ProxyHeadersMiddleware` when `proxy_headers=True`, stripping `.state`. Passing `app: FastAPI` explicitly to `GracefulUvicornServer` is required.
  - `Server.shutdown` sleeps `await asyncio.sleep(0.1)` unconditionally, calls `await asyncio.wait_for(self._wait_tasks_to_complete(), timeout=self.config.timeout_graceful_shutdown)`, cancels `server_state.tasks` on timeout, and then calls `await self.lifespan.shutdown()`.
  - Verified Python `asyncio.wait_for` behavior: `asyncio.wait_for(fut, timeout)` awaits cancellation unwinding (`finally: await asyncio.sleep(...)`), so a `20 ms` budget can stretch past `200+ ms`. Non-blocking `asyncio.wait` bounded waits with explicit warning logs identify any stalling component instead of masking hangs.
- Inspected installed `playwright` (`playwright._impl._errors.TimeoutError`, `BrowserContext.browser`, `Connection._closed_error`):
  - `issubclass(playwright.async_api.TimeoutError, TimeoutError)` is `False`; Playwright `TimeoutError` inherits only from `playwright._impl._errors.Error -> Exception`. Stage-timeout wrappers must catch both Playwright `TimeoutError` and built-in `(TimeoutError, asyncio.TimeoutError)`.
- Inspected `backend/src/presentation/api/app.py:73` (`owns_container = app.state.container is None`), `job_manager.py:175-192`, `amdl_http_downloader.py`, `track_repository.py`, `sqlite_client.py:342-346`, `catalog.py:295-347`, `commands.py:1693-1750`, `frontend/src/components/ui.tsx:243-288`, `frontend/src/App.tsx:112-130`, and existing tests (`test_amdl_downloader.py`, `test_job_manager.py`, `test_interfaces.py`, `test_domain_purity.py`).

## Blocking Audit Findings & Applied Revisions

### B1. Bounded Shutdown Without `asyncio.wait_for` Unwind Hangs + Real Clean Server Process Exit
- **Finding 1 (First Pass):** `plan:118` set `timeout_graceful_shutdown = max(0.25, remaining)`, risking deadline overshoot and zero budget left for `lifespan.shutdown()`.
- **Finding 2 (Second Pass):** Replacing only sequential waits with `asyncio.wait_for(asyncio.gather(...), timeout=...)` still allows delayed cancellation cleanup (`finally: await asyncio.sleep(...)`) to block past the deadline (verified: `20 ms` budget stretching to `246 ms`); additionally, an automatic `os._exit` kill timer would mask genuine exit hangs instead of proving clean shutdown.
- **Resolution applied to Spec §3.1/§4.2 & Plan Task 2:**
  - Removed `max(0.25, remaining)`, reserved `teardown_reserve = min(1.0, shutdown_deadline * 0.3)` for `lifespan.shutdown()`, subtracted Uvicorn's `0.1s` sleep from `timeout_graceful_shutdown`, and omitted any automatic `os._exit` / process-kill timer.
  - Replaced `asyncio.wait_for(gather(...))` across `shutdown_runtime()`, `JobManager.shutdown()`, `lifespan` `finally:`, and `GracefulUvicornServer.shutdown()` (`super().shutdown(...)`) with `await_within_deadline(..., label=...)` backed by `asyncio.create_task` + `asyncio.wait({task}, timeout=max(0.0, timeout))` + `task.cancel()` + done-callback exception drain, logging `LOGGER.warning(...)` naming the stalling component and returning without awaiting delayed cancellation unwinding.
  - Added `test_shutdown_delayed_cancellation_cleanup_returns_within_budget` (asserting `< 0.1s` on `0.02s` budget and warning log naming the stalled component) and `test_shutdown_real_server_process_exits_cleanly_for_idle_single_and_batch` (spawning a real child Python OS server process with open SSE stream across idle, active single download, and active batch cases and verifying natural clean process exit `returncode == 0` with zero forced kills).

### B2. Concurrent Shutdown Runtime Unblocking + Browser/FFmpeg Startup-Race Guard & Idle Isolation
- **Finding 1 (First Pass):** Sequential `manager.cancel()` before `track_downloader.close(shutting_down=True)` deadlocks behind Playwright/FFmpeg during active batch downloads.
- **Finding 2 (Second Pass):** Tracking resources only *after* creation misses browsers or `ffmpeg`/`ffprobe` processes still awaiting startup when `close(shutting_down=True)` runs; additionally, idle browser cleanup (`close(shutting_down=False)`) must never kill an active FFmpeg remux/verify job running outside `self._semaphore`.
- **Resolution applied to Spec §4.1/§4.2 & Plan Tasks 1–2:**
  - `shutdown_runtime(app, timeout=...)` closes SSE streams synchronously and runs `track_downloader.close(shutting_down=True)` concurrently with `JobManager.shutdown()` inside `await_within_deadline`.
  - `AmdlHttpTrackDownloader` rejects new work immediately once `self._shutting_down` is `True`, tracks resource-creation tasks in `_startup_tasks`, re-checks `self._shutting_down` immediately after every startup `await` (`async_playwright().start()`, `launch_persistent_context()`, `new_page()`, `create_subprocess_exec()`) with immediate close/kill on late completion or cancellation, and splits `close(shutting_down=False)` (idle browser cleanup only — **never** setting `_shutting_down`, cancelling startup tasks, or touching `_active_procs`) from `close(shutting_down=True)` (monotonically setting `_shutting_down = True`, cancelling `_startup_tasks`, killing `_active_procs`, and closing browser handles).
  - Added `test_shutdown_while_browser_and_ffmpeg_are_starting_rejects_and_closes_late_resources` and `test_idle_browser_cleanup_does_not_kill_active_ffmpeg_job`.

### B3. Single-Track UI Visibility + Existing Code/Test Compatibility Contracts
- **Findings:**
  1. `DownloadButton` (`ui.tsx:243-288`) showed only `…` while downloading and hid failure text in `title=` instead of visibly displaying `"Downloading Artist — Title"` and the error reason.
  2. `test_amdl_downloader.py:102,155` monkeypatches 2-arg `_download_via_browser(url, output_path)`.
  3. `test_job_manager.py:584-590` asserts exact 5-key equality on `snapshot["result"]`.
  4. `app.py:73` (`owns_container = app.state.container is None`) skips `container.close()` when tests pass `container=...`.
- **Resolutions applied to Spec §4.1/§4.3/§4.4 & Plan Tasks 1–4:**
  1. Added `downloadActivityStore.ts` + global `SingleDownloadBanner` (`data-testid="single-download-banner"`, rendered in `App.tsx`) + updated `DownloadButton` (`ui.tsx`) so clicking single-track DL visibly displays `"Downloading Artist — Title"` in flight and the exact artist/title + error reason on failure (with unit tests in `frontend/tests/downloadResultState.test.ts`).
  2. Inspect `_download_via_browser` (and `_downloader.download_track`) signature with `inspect.signature` before forwarding `on_stage`.
  3. Included updating `test_job_manager.py:584-590` in Task 3 Step 3.
  4. Updated `test_server_shutdown.py` to patch `container.Container` with `create_app()` (`container=None`, `owns_container=True`) and `proxy_headers=True`.

## Wording & Scope Clarifications Applied

- **Zero per-track LanceDB access:** Clarified across Spec, Plan, and Audit that CLI `dig download` / API startup still constructs the normal `Container` (opening LanceDB at startup); Task 5 guarantees **zero per-track LanceDB reads, writes, or `vectors.refresh()` calls** across single, batch, HTTP (`download_track`, `get_track_audio`, `lookup`), and CLI per-track download paths, even when `_seen_catalog_revision` is stale.
- **Non-blocking safeguards retained:** Catching both `playwright.async_api.TimeoutError` and built-in `TimeoutError`; `os.close(staged_fd)` before FFmpeg + synchronous `proc.kill()` + `await asyncio.shield(proc.wait())` before temp unlink; injected `clock` keeping `domain/` pure; `track_ids` deduplication in `JobManager`; `errors` excluded from `Pipeline.tsx` `<dl>`; `500`-ID chunking + empty-crate guard in `Builder.tsx`; `catalog.py:download_track()` switched to `get_heard_ids_for([track_id])`; stripped non-empty `local_path` validation in `set_local_path`; deterministic fast-fail fixture in `bench_download_pipeline.py` keeping `AMDL_TIMEOUT_SECONDS=60` and `Semaphore(1)`.

## Final Acceptance Matrix

| # | Review Requirement | Status |
|---|---|---|
| 1 | Idle self-cancel, `TargetClosedError` recovery, startup-race rejection/cleanup & idle cleanup vs. active FFmpeg isolation | Covered in Spec §4.1 & Plan Task 1 |
| 2 | Atomic FFmpeg temp staging & synchronous `kill()` + `wait()` on cancel/shutdown (Windows-safe) | Covered in Spec §4.1 & Plan Task 1 |
| 3 | Explicit-app bounded shutdown (`asyncio.wait`, component stall warnings, zero `wait_for` unwind hangs, zero forced exit), `ProxyHeadersMiddleware`-safe & clean real server process exit across idle/single/batch | Covered in Spec §3.1/§4.2 & Plan Task 2 |
| 4 | Single-track `"Downloading Artist — Title"` + visible failure reason, coarse live batch stages, domain clock purity, honest partial/total failures & edit-preserving Builder refresh | Covered in Spec §4.3/§4.4 & Plan Tasks 3–4 |
| 5 | Zero per-track LanceDB reads/writes/refresh (stale-revision tested) & repeatable before/after cold/warm/failure benchmark in one PR | Covered in Spec §4.5 & Plan Task 5 |
