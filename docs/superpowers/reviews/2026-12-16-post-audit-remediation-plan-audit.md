# Post-Audit Remediation & Backend Tier 1 Modernization — Independent Spec & Plan Audit

**Final Verdict: `APPROVED` (Round 3 — 0 Blocking, 0 High, 0 Medium findings)**

Audited against `master` @ `bdd9a5f` (post-merge of Waves 0–D):
- **Design Spec:** [2026-12-16-post-audit-remediation-design.md](../specs/2026-12-16-post-audit-remediation-design.md)
- **Implementation Plan:** [2026-12-16-post-audit-remediation.md](../plans/2026-12-16-post-audit-remediation.md)

No production code has been modified yet.

---

## Audit Progression

| Round | Verdict | Findings Raised | Outcome |
|---|---|---|---|
| **Round 1** | `REVISE` | **9 High (H1–H9), 9 Medium (M1–M9)** | Caught Wave 1/2 `job_schemas.py` ordering split; `SpooledTemporaryFile` vs `bytes` signatures in `JobManager`/`bundle.py`; `filelock.AsyncFileLock(thread_local=False)` shared-instance silent reentrancy trap; `fastapi.sse` generator-route & `event=None` `EventSource.onmessage` requirements + 13 `test_job_manager.py` callers; `disk_io.py` volume-level `"Drive writes"` vs `psutil` process fallback; CLAP Wave B5 test updates for `< 0.5 s` micro-tail drop; `purge-malformed` repository method (`ISeedRepository`/`SQLiteSeedRepository`) & CLI `int` compat; `persistGuard.ts` retry-on-throw test preservation; `ruff` command path & explicit `[tool.ruff.lint]` config; `"testserver"` updates (34 `test_api_routes.py` + `test_host_origin_policy.py`); non-abstract `set_local_path` (`test_interfaces.py:160-163`); retaining `IStagedReviewRepository.approve_tracks`/`dismiss_tracks`; unifying `SimilarArtistsResult`; `ManageCatalog.like_artist` cache invalidation + `409`/`503`; `LocalLibraryScanner` safe BPM/key parsing; `container.py` `worker_initializer` wiring in Task 2E; `operation="cleanup_retry"` on `routes/catalog.py:902`; `normalizePct(0.8) -> 1` and redundant `BEGIN IMMEDIATE` cleanup. All 18 findings resolved in Spec & Plan. |
| **Round 2** | `REVISE` | **2 High (N1–N2), 2 Medium (N3–N4), 1 Low (N5)** | Verified all 18 Round 1 findings resolved (including live inspection of installed `filelock==4.2.12` and `fastapi==0.165.0` internals). Caught 5 remaining edge cases: **N1** (`Mix.tsx:166-167` unconditionally sends `cookies_file: null` + `pipelineParams.ts:265-278` inputs + `test_job_manager.py:264-286` + non-blocking async DNS SSRF check via injectable `dns_resolver` so offline `.test` tests stay deterministic); **N2** (late-joiner SSE stream must emit `"state"` + terminal event before closing to prevent infinite browser 3 s `EventSource` reconnect storm, plus closing in `jobsStore.ts` on terminal `"state"`); **N3** (dry-ran `ruff==0.17.6` and eliminated false positives on `B024`, `RUF001-003`, `ASYNC110`/`E402` in `tests/**`, and top-level worker isolation boundaries); **N4** (unified `bundle.py` parameter names to `raw_bytes: bytes \| IO[bytes]` / `upload_bytes: bytes \| IO[bytes] \| None = None` and `_source_byte_length(src)` replacing `len()` at `bundle.py:1811, 1815`); **N5** (clarified `format_sse_event` keyword-only arguments). All 5 findings resolved and live-verified with `ruff` dry-run (0 false positives). |
| **Round 3** | **`APPROVED`** | **0 Blocking, 0 High, 0 Medium** (3 informational implementer notes) | Verified every N1–N5 resolution, live library signatures (`filelock==4.2.12`, `fastapi==0.165.0`), Ruff dry-run counts, and `AGENTS.md` Gate 1–5 compliance (domain stdlib-only purity, Clean Architecture layering, CUDA `pytorch-cu124` + `laion/clap-htsat-unfused`, RAM-only previews, `<= 18 req/min` iTunes, Colab notebook parity, docs sync). |

---

## Non-Blocking Implementer Notes (Carry Into Execution)

1. **Task 1E (`job_manager.py:143` & `container.py:847-848`):** When widening `start_pilot_import` to `bytes | IO[bytes]`, replace truthiness `if not results_bytes:` (an empty `SpooledTemporaryFile`/`BytesIO` is truthy) with a byte-length check, and widen `Container.pilot_import_results_bundle` type annotations to `bytes | IO[bytes]`.
2. **Task 2C (`job_manager.py` `stream()` shim):** Pass `data_str=(json.dumps(sse.data, ensure_ascii=False) if sse.data is not None else None)` into `format_sse_event(...)` so comment-only heartbeats (`ServerSentEvent(comment="heartbeat")`) emit `: heartbeat\n\n` rather than `: heartbeat\ndata: null\n\n`.
3. **Task 1E (`test_job_manager.py:31`):** Provide a default fake `dns_resolver` on `make_manager` returning a public IP so offline `https://youtube.test/...` tests (`L296`, `L330`) remain immune to host DNS NXDOMAIN, overriding it in dedicated SSRF tests.
