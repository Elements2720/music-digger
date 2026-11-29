# Downloader Lifecycle, Clean Shutdown, Batch UX & Measurement-Driven Performance Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task inside an isolated worktree created via `superpowers:using-git-worktrees`. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix Playwright's self-cancelling idle shutdown and make browser disconnects self-heal, eliminate shutdown vs. browser/FFmpeg startup races and ensure idle cleanup never kills active FFmpeg jobs, protect existing files during FFmpeg cancellation via atomic temp-file staging and subprocess termination, make `dig serve` exit cleanly (process exit verified) within a single hard deadline with the UI open (idle, single download, and batch download, even when cleanup delays cancellation), show visible single-track download status (`"Downloading Artist — Title"`) + failure reason and stream coarse live batch download stages + honest partial/total failure results to Pipeline & Builder without clobbering concurrent crate edits, and measure with a repeatable benchmark then eliminate confirmed per-track LanceDB and browser bottlenecks in one PR.

**Architecture:** Clean Architecture boundaries stay strict (`presentation -> domain <- data`, wired only in `backend/src/container.py`). Pure domain modules in `domain/` remain Python stdlib only with zero direct clock reads (`clock` injected from `container.py`). `AmdlHttpTrackDownloader` uses generation-guarded idle cleanup (closing only idle browser handles when `shutting_down=False`, never active FFmpeg processes), rejects new work once `shutting_down=True`, tracks in-flight startup tasks with post-`await` teardown guards so late-starting browser/FFmpeg resources cannot leak, recovers `TargetClosedError` once when not shutting down, stages FFmpeg remux atomically + replaces via `os.replace`, kills subprocesses on cancellation/shutdown, emits coarse `on_stage` callbacks, stage-specific timeouts, and monotonic timings. `GracefulUvicornServer` receives the original `FastAPI` `app` explicitly (not Uvicorn's `ProxyHeadersMiddleware` `loaded_app`) and enforces a single `5.0s` hard shutdown deadline via non-blocking `asyncio.wait` (`await_within_deadline`, never `asyncio.wait_for` which awaits cancellation cleanup unwinding) plus a hard process-exit fuse in `run()`. `HybridTrackRepository` eliminates all per-track LanceDB reads, writes, and `vectors.refresh()` calls across single, batch, HTTP, and CLI download calls (while CLI/API startup still initializes the normal `Container`).

**Tech Stack:** Python 3.13, FastAPI, Uvicorn, Playwright, FFmpeg/FFprobe, SQLite (`aiosqlite`), LanceDB, React 19, TypeScript 5.8, Zustand 5, Tailwind 4, pytest, Node test runner.

**Spec:** [docs/superpowers/specs/2026-11-29-downloader-lifecycle-and-batch-ux-design.md](file:///g:/AI/Projects/muisc-digger/docs/superpowers/specs/2026-11-29-downloader-lifecycle-and-batch-ux-design.md)

## Global Constraints

- `backend/src/domain/` MUST import only the Python standard library and read no system clocks directly (`uv --directory backend run pytest tests/domain/test_domain_purity.py -q` must pass).
- `presentation/` MUST never import concrete `data/` classes.
- No SQLite schema or migration changes.
- No `CrossProcessCatalogWriteLock` behavior or lock-boundary changes.
- Do NOT raise `AMDL_TIMEOUT_SECONDS` (`60.0s`) or add download parallelism (`Semaphore(1)`) unless recorded stage measurements prove necessary.
- Do NOT apply Task 5 optimizations until Task 5 Step 1 has recorded repeatable baseline timings (cold, warm, and failed runs); re-run the exact same command afterwards to verify before/after gains.
- Never write to live `storage/` during automated tests or benchmarks.
- Update matching docs (`docs/README.md`, `CODEBASE_CONTEXT.md`, `docs/features/dj-workflow-and-frontend.md`, `AGENTS.md` if scripts change) before completion.

## Review Focus

1. **Idle teardown race, startup race, FFmpeg isolation & self-cancellation:** `_idle_worker()` calling `close(shutting_down=False)` must not cancel itself or kill an active FFmpeg job running outside `_semaphore`; shutdown (`shutting_down=True`) must reject new work immediately and close/kill browser or FFmpeg resources even if created while `close(shutting_down=True)` was already in progress; and `CancelledError` / timeout must never leave non-`None` dead handles.
2. **Forced re-download cancellation safety:** Cancelling during FFmpeg remux must kill the FFmpeg subprocess immediately, remove temp files, and leave the pre-existing `dest_file` byte-for-byte intact.
3. **Explicit-app hard-deadline shutdown & OS process exit (`ProxyHeadersMiddleware`-safe):** `GracefulUvicornServer` must receive the original `FastAPI` `app` directly (not `config.loaded_app`), enforce one overall `5.0s` deadline using `asyncio.wait` (never `asyncio.wait_for`) so delayed cancellation cleanup in `shutdown_runtime`, Uvicorn, or `lifespan` cannot turn a short budget into a stall, and verify that the **OS process exits** within deadline.
4. **Zero per-track LanceDB access under stale revision:** Neither `get_metadata_by_id`, `set_local_path`, HTTP `download_track` / `get_track_audio`, nor CLI `dig download` per-track calls may trigger `vectors.refresh()`, `vectors.get_vector()`, `vectors.get_vectors()`, or `vectors.upsert_many()` even when `_seen_catalog_revision` is stale (`-1` or externally bumped) — noting CLI/API startup still constructs the normal `Container` opening LanceDB.
5. **Single/batch progress visibility, concurrent crate edits & error visibility:** Single-track downloads must visibly display `"Downloading Artist — Title"` and any failure reason (not only `...` / hover `title=`); batch edits (adding, removing, reorders) in `Builder` while `download-tracks` runs must survive `mergeTracks()` cleanly; and `Pipeline.tsx` must render counts + per-track `errors` even when `job.status === "error"`.

---

### Task 1: Fix `AmdlHttpTrackDownloader` Lifecycle, Recovery, Atomic FFmpeg Safety & Coarse Stage Timing

**Files:**
- Modify: `backend/src/domain/interfaces/downloader.py:12-35`
- Modify: `backend/src/data/datasources/remote/amdl_http_downloader.py:39-354`
- Test: `backend/tests/data/test_amdl_downloader.py`

**Interfaces:**
- Produces in `backend/src/domain/interfaces/downloader.py`:
  - `TrackDownloadResult(track_id: str, file_path: str, format: str = "m4a", timings: tuple[tuple[str, float], ...] = ())`
- Produces in `backend/src/data/datasources/remote/amdl_http_downloader.py`:
  - `async def close(self, *, shutting_down: bool = False, timeout: float = 5.0) -> None`
  - `async def download_track(self, track: Track, output_dir: str, *, on_stage: Callable[[str], None] | None = None) -> TrackDownloadResult`
  - Emits and logs (`LOGGER`) coarse stages: `"launching_browser"`, `"waiting_on_provider"`, `"remuxing"`, `"verifying"`, plus elapsed completion timings and stage-named failure exceptions
  - Stage-specific `RuntimeError` messages on timeout (`goto`, `selector`, `amdl_download`, `remux`, `verify`)
  - Stage timings on `TrackDownloadResult.timings`: `browser_ensure_s`, `goto_s`, `selector_s`, `amdl_download_s`, `remux_s`, `verify_s`

- [ ] **Step 1: Write failing regression tests in `backend/tests/data/test_amdl_downloader.py`**
  - `test_idle_shutdown_with_yielding_close_clears_context_and_playwright`: yielding fake `BrowserContext.close()` + `Playwright.stop()` (`await asyncio.sleep(0)`), trigger `_schedule_idle_shutdown(0.02)`, assert both complete and `_context is None`, `_playwright is None`.
  - `test_idle_shutdown_when_context_none_does_not_poison_playwright`: `_context=None` + yielding `_playwright.stop()`, verify `_playwright is None` and next `_ensure_context()` starts fresh.
  - `test_ensure_context_and_download_recover_from_target_closed_error`: `launch_persistent_context()` and `new_page()` raising `TargetClosedError` reset and succeed on retry once while `shutting_down=False`, and do **not** retry after `close(shutting_down=True)`. Also verify a later `close(shutting_down=False)` does not reset `_shutting_down` back to `False`.
  - `test_cancel_during_ffmpeg_remux_preserves_existing_file_and_kills_process`: create existing `dest_file` with `b"ORIGINAL_AUDIO"`, fake `_download_via_browser` (both 2-arg `(url, output_path)` legacy signature and stage-aware signature), launch a fake FFmpeg subprocess that blocks until killed and tracks synchronous `proc.kill()` + awaited `proc.wait()`, cancel `download_track()` mid-remux, assert `CancelledError` propagates, `dest_file.read_bytes() == b"ORIGINAL_AUDIO"`, staged/raw temp files cleaned up, and `proc.kill()` + `await proc.wait()` executed.
  - `test_stage_callbacks_timeout_messages_and_timings`: verify coarse stages (`launching_browser`, `waiting_on_provider`, `remuxing`, `verifying`), Playwright `TimeoutError` (`playwright.async_api.TimeoutError`, which does NOT inherit from built-in `TimeoutError`) and `asyncio.TimeoutError` mapped to stage-named `RuntimeError` (`goto`, `selector`, `amdl_download`, `remux`, `verify`), real `caplog` per-track stage/failure logs, and `res.timings` entries.
  - `test_shutdown_while_browser_and_ffmpeg_are_starting_rejects_and_closes_late_resources`: hold `launch_persistent_context()` and `create_subprocess_exec()` suspended via async `Event`s; call `close(shutting_down=True)`, unblock creation events, assert newly created context/subprocess are closed/killed immediately, `_context is None`, `_active_procs` empty, and subsequent `download_track()` rejects immediately without starting a browser or process.
  - `test_idle_browser_cleanup_does_not_kill_active_ffmpeg_job`: set short `idle_timeout_seconds=0.02`, release `_semaphore` from `_download_via_browser()` into a slow FFmpeg remux (`await asyncio.sleep(0.1)`), let idle cleanup close browser handles (`_context is None`, `_playwright is None`), and assert `ff_proc.kill` is never called and `download_track()` completes cleanly.

- [ ] **Step 2: Run tests to verify failure**
  Run: `uv --directory backend run pytest tests/data/test_amdl_downloader.py -v`
  Expected: FAIL on idle self-cancel, startup race, active FFmpeg idle isolation, `TargetClosedError` recovery, forced-redownload cancel preservation, and missing `timings` / `on_stage`.

- [ ] **Step 3: Implement `TrackDownloadResult.timings` and hardened `AmdlHttpTrackDownloader`**
  - Add validated `timings: tuple[tuple[str, float], ...] = ()` (non-empty `str` keys, non-negative finite `float` values excluding `bool`) to `TrackDownloadResult`.
  - In `AmdlHttpTrackDownloader`:
    - Add `_idle_generation: int`, `_active_page`, `_page` (if warm reuse enabled later), `_active_procs: set[Process]`, `_startup_tasks: set[asyncio.Task[Any]]`, `_shutting_down: bool`.
    - Reject new work immediately (`raise RuntimeError("Downloader is shutting down")`) when `_shutting_down` is `True` at entry to `download_track()`, after acquiring `_semaphore`, in `_ensure_context()`, and in `_run_subprocess()`.
    - Track resource creation (`async_playwright().start()`, `launch_persistent_context()`, `new_page()`, `asyncio.create_subprocess_exec()`) in `_startup_tasks` with immediate post-`await` `_shutting_down` re-checks (and `except BaseException:` cleanup if returned during cancel) so late-starting browser contexts/pages/subprocesses are closed/killed before returning and never stored when `_shutting_down` is `True`.
    - Fix `close(shutting_down=..., timeout=5.0)`:
      - Only when `shutting_down=True`: set `self._shutting_down = True` (never reset `True` to `False`), cancel pending `_startup_tasks` (not current task), and synchronously `kill()` + await tracked `_active_procs`.
      - When `shutting_down=False` (idle cleanup): ONLY close idle browser handles (`_active_page`, `_page`, `_context`, `_playwright`) and NEVER set `_shutting_down`, cancel startup tasks, or touch `_active_procs`.
      - Never cancel `_idle_task` if `self._idle_task is asyncio.current_task()`, and enforce `None` on cleared handles in `try...finally`.
    - Guard `_idle_worker(expected_gen)` with `_semaphore` + `_idle_generation` check before calling `close(shutting_down=False)`; increment `_idle_generation` on entry to `_download_via_browser()`.
    - Add liveness checks and single-retry `TargetClosedError` recovery in `_ensure_context()` and `_download_via_browser()` unless `_shutting_down` is `True`; inspect `_download_via_browser` signature with `inspect.signature` before passing `on_stage`.
    - Create `temp_staged` inside `out_dir` via `tempfile.mkstemp(prefix=".staging_", suffix=".m4a", dir=str(out_dir))` and **immediately `os.close(staged_fd)`** before invoking FFmpeg, verify `temp_staged`, then `os.replace(temp_staged, dest_file)`.
    - Track every subprocess (`ff_proc`, `probe_proc`, `dec_proc`) in `_active_procs` and wrap in `try ... except BaseException:` to invoke synchronous `proc.kill()` + `await asyncio.shield(proc.wait())` on `CancelledError` / `TimeoutError` / error, cleaning up `temp_raw` and `temp_staged` in `finally:`.
    - Emit and log via `LOGGER` (`info`/`warning`/`error`) real per-track stage transitions, completion timings, and stage-specific failure exceptions (`track.id`, `track.display_name`, active stage), catch both `(TimeoutError, asyncio.TimeoutError)` and `playwright.async_api.TimeoutError` for stage-specific `RuntimeError` messages, and record monotonic stage timing tuples.

- [ ] **Step 4: Run tests and domain purity**
  Run: `uv --directory backend run pytest tests/data/test_amdl_downloader.py tests/domain/test_domain_purity.py -v`
  Expected: PASS.

- [ ] **Step 5: Commit**
  ```bash
  git add backend/src/domain/interfaces/downloader.py backend/src/data/datasources/remote/amdl_http_downloader.py backend/tests/data/test_amdl_downloader.py
  git commit -m "fix(downloader): prevent idle self-cancel, recover disconnects, and make FFmpeg writes atomic"
  ```

---

### Task 2: Clean Deadline-Bounded `dig serve` Shutdown With Open UI (Idle, Single Download & Batch)

**Files:**
- Modify: `backend/src/presentation/api/job_manager.py:86-225`
- Modify: `backend/src/presentation/api/app.py:63-150`
- Create: `backend/src/presentation/api/server.py`
- Modify: `backend/src/presentation/cli/commands.py:1724-1750`
- Test: `backend/tests/presentation/test_server_shutdown.py`

**Interfaces:**
- Produces in `backend/src/presentation/api/job_manager.py`:
  - `close_streams(self) -> None` (sets `_shutdown_event`)
  - `async def shutdown(self, *, drain_timeout: float = 2.0) -> None`
- Produces in `backend/src/presentation/api/app.py`:
  - `async def shutdown_runtime(app: FastAPI, *, timeout: float = 2.0) -> None`
- Produces in `backend/src/presentation/api/server.py`:
  - `class GracefulUvicornServer(uvicorn.Server)` taking explicit `app: FastAPI` and `shutdown_deadline: float = 5.0`
  - `def create_uvicorn_server(app: FastAPI, *, host: str, port: int, log_level: str = "info", shutdown_deadline: float = 5.0) -> GracefulUvicornServer`

- [ ] **Step 1: Write failing shutdown regression tests in `backend/tests/presentation/test_server_shutdown.py`**
  *(Construct `GracefulUvicornServer` with default `proxy_headers=True` so `config.loaded_app` IS wrapped by `ProxyHeadersMiddleware`, and patch `container.Container` with `create_app()` (`container=None`, so `owns_container=True` in `app.py:73`) returning a fake container implementing `close()`, `track_downloader`, etc.!)*
  - `test_shutdown_with_open_sse_while_idle`: connect raw TCP socket to `GET /api/jobs/stream` (client never closes), trigger `server.should_exit = True`, assert `await asyncio.wait_for(serve_task, timeout=2.0)` finishes cleanly well under the 5s deadline and `container.closed is True`.
  - `test_shutdown_with_open_sse_during_active_single_download`: open SSE socket, start `POST /api/catalog/tracks/itunes:1/download` against a slow downloader waiting on a `close()` event, trigger `server.should_exit = True`, assert `await asyncio.wait_for(serve_task, timeout=2.0)` exits cleanly, `downloader.shutting_down_seen is True`, and `container.closed is True`.
  - `test_shutdown_with_open_sse_during_active_batch_download`: open SSE socket, start `download-tracks` job blocked in downloader, trigger `server.should_exit = True`, assert `await asyncio.wait_for(serve_task, timeout=2.0)` exits cleanly, job settled as cancelled/stopped, `downloader.shutting_down_seen is True`, and `container.closed is True`.
  - `test_shutdown_respects_total_deadline_even_if_container_close_hangs`: simulate slow `container.close()` exceeding budget inside `lifespan` (`owns_container=True`) and assert total shutdown finishes within `shutdown_deadline` (`<= 1.5s` on a `1.0s` test deadline).
  - `test_shutdown_delayed_cancellation_cleanup_returns_within_budget`: simulate `track_downloader.close` / `container.close` whose `finally:` awaits `asyncio.sleep(0.5)` upon cancellation; verify `shutdown_runtime` with `timeout=0.02` returns in `< 0.1s` (proving `asyncio.wait`, NOT `asyncio.wait_for` unwinding delay) and `GracefulUvicornServer.serve()` with `shutdown_deadline=0.15` exits inside deadline.
  - `test_shutdown_process_exits_cleanly_on_windows_without_force_kill`: spawn real child Python OS subprocesses running `GracefulUvicornServer.run()` with `shutdown_deadline=0.5`, open UI SSE socket, and **zero force-kill `threading.Timer` / zero `os._exit`** across all three scenarios: (1) idle with open SSE, (2) active single HTTP download, and (3) active batch `download-tracks` job (including delayed cancellation cleanup `finally: await asyncio.sleep(5.0)`), verifying each OS process exits cleanly within deadline (`proc.wait(timeout=2.0)`).

- [ ] **Step 2: Run tests to verify failure**
  Run: `uv --directory backend run pytest tests/presentation/test_server_shutdown.py -v`
  Expected: FAIL (`TimeoutError` / missing `server.py`).

- [ ] **Step 3: Implement `JobManager` shutdown wakeup, `await_within_deadline` + `shutdown_runtime(app)`, `GracefulUvicornServer`, and `dig serve` wiring**
  - In `JobManager`: add `self._shutdown_event = asyncio.Event()`, `close_streams()`, `shutdown(drain_timeout=...)` (calling `close_streams()`, cancelling active `_task`, bounding drain with non-blocking `asyncio.wait` so delayed `finally:` cleanup never overshoots `drain_timeout`, and settling `job.status = "cancelled"` / `job.stage = "Cancelled"` if cancelled cleanly or before start), and wake `stream()` via `asyncio.wait` on `queue.get()` and `_shutdown_event.wait()`.
  - In `app.py`:
    1. Add `await_within_deadline(awaitable, timeout: float, *, label: str) -> bool` using `asyncio.create_task` + `asyncio.wait({task}, timeout=max(0.0, timeout))` — cancelling still-pending tasks and attaching a done-callback exception consumer **without awaiting delayed cancellation cleanup** (never using `asyncio.wait_for`).
    2. Implement `shutdown_runtime(app: FastAPI, *, timeout: float = 2.0)` calling `manager.close_streams()` synchronously and running `track_downloader.close(shutting_down=True, timeout=timeout)` + `manager.shutdown(drain_timeout=timeout)` concurrently inside `await_within_deadline(..., timeout=timeout, label="shutdown_runtime")`.
    3. Bound `lifespan` `finally:` cleanup (`manager.shutdown(...)` and `container.close()`) with `await_within_deadline` against `max(0.0, deadline - time.monotonic())` via `app.state._shutdown_deadline`.
  - In `server.py`: `GracefulUvicornServer(config, app=app, shutdown_deadline=5.0)` records `deadline = time.monotonic() + self._shutdown_deadline` and reserves `teardown_reserve = min(1.0, self._shutdown_deadline * 0.3)` for `lifespan.shutdown()`:
    1. In `run(sockets=None)`: drives `self.serve(sockets=sockets)` via `asyncio.Runner` and bounds default-executor teardown (`await loop.shutdown_default_executor(timeout=max(0.05, remaining))`) cleanly — **with zero force-kill `threading.Timer` and zero `os._exit`**.
    2. Calls `await shutdown_runtime(self._app, timeout=min(self._shutdown_deadline * 0.4, max(0.0, deadline - time.monotonic() - teardown_reserve)))`.
    3. Sets `self._app.state._shutdown_deadline = deadline` and `self.config.timeout_graceful_shutdown = max(0.0, deadline - time.monotonic() - teardown_reserve - 0.1)` and wraps `super().shutdown(sockets=sockets)` inside `await_within_deadline(..., timeout=max(0.0, deadline - time.monotonic()), label="uvicorn.shutdown")` so Uvicorn's own `wait_for` cannot exceed `deadline`.
  - In `commands.py:serve()`: build `app = create_app()` and run `create_uvicorn_server(app, host=host, port=port, log_level="info", shutdown_deadline=5.0).run()`.

- [ ] **Step 4: Run shutdown and JobManager tests**
  Run: `uv --directory backend run pytest tests/presentation/test_server_shutdown.py tests/presentation/test_job_manager.py -v`
  Expected: PASS (all shutdown cases finish well under deadline without any force-kill timer).

- [ ] **Step 5: Commit**
  ```bash
  git add backend/src/presentation/api/job_manager.py backend/src/presentation/api/app.py backend/src/presentation/api/server.py backend/src/presentation/cli/commands.py backend/tests/presentation/test_server_shutdown.py
  git commit -m "fix(server): shut down dig serve within bounded deadline with open UI and active downloads"
  ```

---

### Task 3: Coarse Live Download Stages, Clock-Pure Timing Aggregation & Partial/Total Failure Semantics

**Files:**
- Modify: `backend/src/domain/use_cases/download_tracks.py:1-154`
- Modify: `backend/src/container.py:578-585`
- Modify: `backend/src/presentation/api/job_manager.py:672-707`
- Test: `backend/tests/domain/test_download_tracks.py`
- Test: `backend/tests/presentation/test_job_manager.py`

**Interfaces:**
- Produces in `backend/src/domain/use_cases/download_tracks.py`:
  - `BatchDownloadProgress(..., phase: Literal["starting", "stage", "completed"] = "completed", stage: str = "downloading")`
  - `BatchDownloadResult(..., timings: tuple[tuple[str, float], ...] = ())`
  - `DownloadTracks(..., clock: Callable[[], float] | None = None)` (uses injected clock only, zero `import time` in `domain/`)
- Produces in `backend/src/presentation/api/job_manager.py`:
  - `job.result` for `"download-tracks"`: `{"outcome": "success" | "partial" | "failed", "total": int, "downloaded": int, "skipped": int, "failed": int, "errors": list[str], "timings": dict[str, float]}`

- [ ] **Step 1: Write failing domain and JobManager tests**
  - In `backend/tests/domain/test_download_tracks.py`:
    - `test_download_many_emits_starting_and_coarse_stages_with_injected_clock`: pass deterministic fake `clock` and fake downloader supporting `on_stage`; verify `phase="starting"` + `current_track`, forwarded `waiting_on_provider`/`remuxing`/`verifying`, `saving` stage, `completed`, and `result.timings` computed from injected `clock` + `TrackDownloadResult.timings` (progress events emitted cleanly without duplicate logging in `domain/`).
  - In `backend/tests/presentation/test_job_manager.py`:
    - `test_download_tracks_streams_starting_track_and_coarse_stages`: verify initial message is not cleared to `""` and SSE progress frames + server logs (`caplog`) include track name + stage transitions (`starting`, `waiting_on_provider`, `saving`, etc.) and caught failure logs.
    - `test_download_tracks_partial_and_total_failure_semantics`:
      - Partial (`downloaded=1, failed=1`): `status == "done"`, `result["outcome"] == "partial"`, `errors` populated.
      - Total (`downloaded=0, failed=2` and `downloaded=0, skipped=1, failed=1`): `status == "error"`, `error` non-empty, `result` preserved with `outcome == "failed"` and `errors`.

- [ ] **Step 2: Run tests to verify failure**
  Run: `uv --directory backend run pytest tests/domain/test_download_tracks.py tests/presentation/test_job_manager.py -k "download_tracks or download_many" -v`
  Expected: FAIL.

- [ ] **Step 3: Implement clock-injected `DownloadTracks` stages and `JobManager` semantics**
  - Update `BatchDownloadProgress` (`phase`, `stage`) and `BatchDownloadResult` (`timings` with non-empty `str` keys and non-negative finite `float` values) in `download_tracks.py`; inject optional `clock` into `DownloadTracks.__init__` (`0.0` elapsed when `clock is None`, zero `time`/`loop.time()` in `domain/`) and pass `clock=time.monotonic` in `container.py`.
  - In `DownloadTracks.download_many()`: keep calling `get_by_id()` (`repo_read_s`) and `upsert_many()` (`repo_write_s`) at this stage (so Task 5 Step 1 measures baseline LanceDB overhead accurately), emit `phase="starting"`, forward `on_stage` via `inspect.signature` check on `_downloader.download_track`, emit `stage="saving"` before repo write, and emit `phase="completed"` at `idx + 1` (keeping logging in adapter/`JobManager`/`catalog.py` rather than duplicating in `domain/`).
  - Update `JobManager._run_download_tracks()` to deduplicate `track_ids` (preserving order) before setting `job.total`, preserve initial `"Starting download..."` message, map `phase`/`stage` into `job.stage` + `job.message`, compute `outcome`, store `job.result` before raising `RuntimeError` on `outcome == "failed"`, and set partial summary on `outcome == "partial"`.
  - Update `test_download_tracks_job_streams_progress_and_finishes` (`backend/tests/presentation/test_job_manager.py:584-590`) for the added `"outcome"` and `"timings"` keys in `snapshot["result"]`.

- [ ] **Step 4: Run tests and domain purity**
  Run: `uv --directory backend run pytest tests/domain/test_download_tracks.py tests/domain/test_domain_purity.py tests/presentation/test_job_manager.py -v`
  Expected: PASS.

- [ ] **Step 5: Commit**
  ```bash
  git add backend/src/domain/use_cases/download_tracks.py backend/src/container.py backend/src/presentation/api/job_manager.py backend/tests/domain/test_download_tracks.py backend/tests/presentation/test_job_manager.py
  git commit -m "feat(downloads): stream coarse stages, timings, and partial/total failure results"
  ```

---

### Task 4: Track Lookup Endpoint, Visible Single-Track Download Queue, Pipeline Error/Count Display & Edit-Preserving Builder Refresh

**Files:**
- Modify: `backend/src/presentation/api/schemas.py`
- Modify: `backend/src/presentation/api/routes/catalog.py`
- Modify: `frontend/src/types/apiTypes.ts`
- Modify: `frontend/src/api/client.ts`
- Modify: `frontend/src/stores/crateStore.ts`
- Create: `frontend/src/stores/downloadActivityStore.ts`
- Modify: `frontend/src/App.tsx`
- Modify: `frontend/src/components/ui.tsx:243-288`
- Create: `frontend/src/views/downloadResultState.ts`
- Modify: `frontend/src/views/pipelineParams.ts:281-295`
- Modify: `frontend/src/views/Pipeline.tsx:47-53,836-875`
- Modify: `frontend/src/views/Builder.tsx:378-391,626-635`
- Test: `backend/tests/presentation/test_api_routes.py`
- Create: `frontend/tests/downloadResultState.test.ts`

**Interfaces:**
- Produces in `backend/src/presentation/api/routes/catalog.py`:
  - `POST /api/catalog/tracks/lookup` taking `TrackLookupRequest(track_ids: list[str])` (`1..500`) -> `{"tracks": list[TrackPayload]}`
- Produces in `frontend/src/stores/crateStore.ts`:
  - `mergeTracks: (updated: Track[]) => void`
- Produces in `frontend/src/views/downloadResultState.ts` (+ `downloadActivityStore.ts`):
  - `mergeCrateTracks(current: readonly Track[], updated: readonly Track[]): Track[]`
  - `deriveDownloadOutcome(job: JobSnapshot | null): { statusLabel: string | null; outcome: "success" | "partial" | "failed" | null; errors: string[]; summaryEntries: [string, unknown][] }`
  - Same-tab FIFO queue state & store (`enqueueSingleDownload`, `dismissSingleDownloadFailure`, `getTrackQueueStatus`, `maxConcurrent = 1`, dedup by `track.id` across active+queued, auto-promote queued items even after prior failure; explicitly scoped to the current browser tab without cross-tab locking or unblocking unrelated writes during a batch `download-tracks` job).

- [ ] **Step 1: Write failing backend route test and frontend Node tests**
  - In `backend/tests/presentation/test_api_routes.py`: `test_lookup_tracks_returns_metadata_and_local_status` (verifying 1..500 `TrackLookupRequest` bounds, SQLite-only `get_many` + `get_heard_ids_for`, and ordered `tracks` payload).
  - In `frontend/tests/downloadResultState.test.ts`:
    - `mergeCrateTracks` preserving concurrent add/remove/reorder during a batch and updating single-track matches, plus empty/chunked (`>500`) lookup helpers.
    - `deriveDownloadOutcome` surfacing counts + per-track `errors` on both `status === "error"` (total failure, excluding `errors` from `summaryEntries`) and `outcome === "partial"`.
    - Same-tab FIFO single-track queue tests: rapid clicks `A, B, B, C` -> `A` starts (`"downloading"`, `"Downloading Artist A — Title A"`), `B` and `C` sit in `"queued"`, `B` starts only once (duplicate click on `B` is deduplicated), failing `A` records `A`'s error reason while automatically starting `B` and then `C` cleanly (`concurrency == 1`), and retry of failed `A` re-enqueues and clears its stale error.

- [ ] **Step 2: Run tests to verify failure**
  Run: `uv --directory backend run pytest tests/presentation/test_api_routes.py -k lookup -v` and `node --experimental-strip-types --test frontend/tests/downloadResultState.test.ts`
  Expected: FAIL.

- [ ] **Step 3: Implement lookup route, visible single-track FIFO download queue, `Pipeline.tsx` counts/errors UI, and edit-preserving `Builder.tsx` refresh**
  - Add `TrackLookupRequest` + `POST /api/catalog/tracks/lookup` using `get_many` + `get_heard_ids_for`.
  - Add `api.lookupTracks` + `mergeTracks` on `useCrateStore`.
  - Add `downloadActivityStore.ts` + global `SingleDownloadBanner` (`data-testid="single-download-banner"`, rendered in `App.tsx`) + update `DownloadButton` (`ui.tsx`):
    - Enqueues via same-tab FIFO queue (`concurrency = 1`), preserving `acquire_catalog_write_lock` on the backend (explicitly noting same-tab scope does not coordinate across browser tabs or unblock unrelated catalog writes during a batch).
    - Shows `"Downloading ${artist} — ${title}"` for active A, visible `Queued` badges on B/C buttons and inside `data-testid="single-download-queue"`, automatic sequential start of B then C even if a prior track failed, dedup across active/queued clicks for the same `track.id`, visible error reasons (`data-testid="single-download-errors"` with dismiss button alongside `"RETRY"`), and auto-calls `mergeTracks([updated])` + `postDownloadAction` on success.
  - Update `Pipeline.tsx` so `LAST RESULT` renders counts (`summaryEntries`, excluding `errors` from `<dl>` and formatting `timings`) and per-track `errors` list (`data-testid="job-errors"`) even when `job.status === "error"`, plus warning banner on `"partial"`; fix `"30s previews"` copy in `pipelineParams.ts` and `Builder.tsx`.
  - Update `Builder.tsx` to watch `download-tracks` job settlement, query `api.lookupTracks` in chunks of up to `500` IDs for non-empty live `useCrateStore.getState().tracks` (skipping when `liveIds.length === 0`), apply `mergeTracks` without clobbering concurrent edits, refresh saved set list if `loadedSetId != null`, and display outcome/errors.

- [ ] **Step 4: Run backend route tests and frontend build + Node tests**
  Run: `uv --directory backend run pytest tests/presentation/test_api_routes.py -k "lookup or download" -v` and `npm --prefix frontend run build && npm --prefix frontend test`
  Expected: PASS.

- [ ] **Step 5: Commit**
  ```bash
  git add backend/src/presentation/api/schemas.py backend/src/presentation/api/routes/catalog.py backend/tests/presentation/test_api_routes.py frontend/src/ frontend/tests/
  git commit -m "feat(ui): display batch error details and refresh Builder preserving concurrent edits"
  ```

---

### Task 5: Repeatable Baseline Benchmark, Zero Per-Track LanceDB Access & Confirmed Bottleneck Optimization

**Files:**
- Create: `backend/scripts/bench_download_pipeline.py`
- Modify: `backend/src/domain/interfaces/repositories.py:115-175`
- Modify: `backend/src/data/repositories/track_repository.py:425-620`
- Modify: `backend/src/domain/use_cases/download_tracks.py:70-154`
- Modify: `backend/src/presentation/api/routes/catalog.py:295-347`
- Modify: `backend/src/presentation/cli/commands.py:1693-1721`
- Modify: `backend/src/data/datasources/remote/amdl_http_downloader.py` *(only bottlenecks confirmed by Step 1 benchmark measurements)*
- Test: `backend/tests/data/test_track_repository.py`, `backend/tests/data/test_amdl_downloader.py`, `backend/tests/domain/test_interfaces.py`, `backend/tests/presentation/test_api_routes.py`

**Interfaces:**
- Produces in `backend/src/domain/interfaces/repositories.py`:
  - `async def get_metadata_by_id(self, track_id: str) -> Track | None` (default calls `get_by_id`)
  - `async def set_local_path(self, track_id: str, local_path: str) -> None` (default calls `get_by_id` + `upsert_many`)
- Overrides in `backend/src/data/repositories/track_repository.py`:
  - `HybridTrackRepository.get_metadata_by_id(track_id)` — SQLite only, zero `_sync_catalog_revision()` / `vectors.get_vector()`.
  - `HybridTrackRepository.set_local_path(track_id, local_path)` — single SQLite `UPDATE tracks SET local_path = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?` + `self._invalidate_taste_cache()`, **not** calling `_bump_catalog_revision()` / `_sync_catalog_revision()` (SQLite trigger `trg_tracks_rev_upd` already advances `cache_revisions`).

- [ ] **Step 1: Build `backend/scripts/bench_download_pipeline.py` and capture BEFORE timings**
  - Deterministic isolated benchmark in `%TEMP%` (seed 10,000 embedded tracks in SQLite + LanceDB, set `_seen_catalog_revision` stale for stale-revision check, run a deterministic local HTTP + Playwright + real `ffmpeg`/`ffprobe` fixture with 1 cold track + 3 warm tracks + 1 deterministic fast-failing track — keeping `AMDL_TIMEOUT_SECONDS=60` and `Semaphore(1)`):
    - Reports **cold** run stage timings, **warm** subsequent-run stage timings, **failed** run count + timings, exact per-track LanceDB call counts (`refresh`, `get_vector`, `get_vectors`, `upsert_many`), and total `repo_read_s` + `repo_write_s`.
  - Run `uv --directory backend run python scripts/bench_download_pipeline.py` and record the exact BEFORE output in this plan before making any optimization edit.

- [ ] **Step 2: Write failing tests for zero per-track LanceDB access across HTTP/CLI/batch downloads & confirmed downloader bottlenecks**
  - In `backend/tests/data/test_track_repository.py`:
    - `test_download_paths_make_zero_lancedb_calls_even_with_stale_revision`: create a real `HybridTrackRepository` with an embedded track, force `_seen_catalog_revision = -1` (stale) and bump `cache_revisions` externally; monkeypatch `vectors.refresh`, `vectors.get_vector`, `vectors.get_vectors`, `vectors.upsert_many` to `pytest.fail(...)`; run `DownloadTracks.download_one()` and `download_many()`, assert `local_path` persisted in SQLite, `cache_revisions` incremented, `embedding` / `bpm` / `camelot_key` / `is_embedded=1` preserved, and **zero** LanceDB calls occurred. Also assert `set_local_path` rejects blank paths with `ValueError`.
  - In `backend/tests/presentation/test_api_routes.py`: verify `POST /api/catalog/tracks/{id}/download` and `GET /api/catalog/tracks/{id}/audio` call `get_metadata_by_id` + `get_heard_ids_for([track_id])` (never `get_by_id` or `get_heard_ids`), and check CLI `dig download` uses `get_metadata_by_id` (while noting CLI startup still constructs the normal `Container`).
  - In `backend/tests/domain/test_interfaces.py`: verify `get_metadata_by_id` and `set_local_path` are on `ITrackRepository` and not in `__abstractmethods__`.
  - In `backend/tests/data/test_amdl_downloader.py`: add regression test(s) for any confirmed Step 1 browser bottleneck (e.g., gated warm AMDL page reuse only after clean success checking `not page.is_closed()`, URL prefix, and `#fetch-button:not([disabled])`, falling back to a fresh page otherwise).

- [ ] **Step 3: Run tests to verify failure**
  Run: `uv --directory backend run pytest tests/data/test_track_repository.py tests/domain/test_interfaces.py tests/presentation/test_api_routes.py -k "lancedb_calls or get_metadata_by_id or set_local_path or download_track or get_track_audio" -v`
  Expected: FAIL.

- [ ] **Step 4: Implement zero per-track LanceDB `get_metadata_by_id` / `set_local_path` & confirmed downloader optimizations**
  - Implement `get_metadata_by_id` and `set_local_path` (validating stripped non-empty `local_path`) on `ITrackRepository` + `HybridTrackRepository`.
  - Switch `DownloadTracks.download_one()`, `DownloadTracks.download_many()`, `catalog.py:download_track()` (using `get_metadata_by_id` + `get_heard_ids_for([track_id])`), `catalog.py:get_track_audio()`, and `commands.py:download()` to use `get_metadata_by_id()` and `set_local_path()`.
  - Implement only the downloader bottleneck fixes confirmed by Step 1 benchmark measurements (keeping `AMDL_TIMEOUT_SECONDS=60` and `Semaphore(1)` intact unless Step 1 proved otherwise).

- [ ] **Step 5: Run tests & re-run `bench_download_pipeline.py` for AFTER timings**
  - Run: `uv --directory backend run pytest tests/data/test_track_repository.py tests/data/test_amdl_downloader.py tests/domain/test_download_tracks.py tests/domain/test_interfaces.py tests/domain/test_domain_purity.py tests/presentation/test_api_routes.py -v`
  - Run: `uv --directory backend run python scripts/bench_download_pipeline.py` and record the exact AFTER comparison (cold, warm, and failure metrics) alongside Step 1's BEFORE baseline.

- [ ] **Step 6: Commit**
  ```bash
  git add backend/scripts/bench_download_pipeline.py backend/src/ backend/tests/
  git commit -m "perf(downloads): eliminate per-track LanceDB access and optimize measured bottlenecks"
  ```

---

### Task 6: Full Test Suite, Browser Verification & Documentation Sync

**Files:**
- Modify: `docs/README.md`
- Modify: `CODEBASE_CONTEXT.md`
- Modify: `docs/features/dj-workflow-and-frontend.md`
- Modify: `docs/superpowers/plans/2026-11-29-downloader-lifecycle-and-batch-ux.md` (check off tasks + embed measured before/after benchmark output)

- [ ] **Step 1: Update documentation (`AGENTS.md` Gate 5 sync)**
  - Document hardened `AmdlHttpTrackDownloader` (recovery, startup-race guards, idle vs. FFmpeg isolation, atomic FFmpeg staging, subprocess termination, coarse stages, stage timeouts, real per-track stage/failure logging), `GracefulUvicornServer` / `await_within_deadline` / `JobManager.shutdown()` (clean timer-free Windows exit), `POST /api/catalog/tracks/lookup`, `ITrackRepository.get_metadata_by_id` / `set_local_path`, visible same-tab single-track FIFO download queue (`SingleDownloadBanner` + `DownloadButton` with explicit same-tab / catalog-write-lock scope note), partial vs. total failure semantics in `Pipeline`, edit-preserving `Builder` refresh, `bench_download_pipeline.py`, and recorded before/after timings in `docs/features/dj-workflow-and-frontend.md`, `CODEBASE_CONTEXT.md`, and `docs/README.md` (marking this spec **Implemented** once verified).

- [ ] **Step 2: Run full fresh verification suite**
  - `uv --directory backend run pytest -q`
  - `uv --directory backend run pytest tests/domain/test_domain_purity.py -q`
  - `npm --prefix frontend run build`
  - `npm --prefix frontend test`
  - `uv --directory backend run pytest tests/presentation/test_library_pagination_races.py -v`
  - `uv --directory backend run python scripts/bench_download_pipeline.py`

- [ ] **Step 3: Commit docs and verify clean git status**
  ```bash
  git add docs/ CODEBASE_CONTEXT.md
  git commit -m "docs: sync downloader lifecycle, clean shutdown, batch UX, and benchmark timings"
  ```
