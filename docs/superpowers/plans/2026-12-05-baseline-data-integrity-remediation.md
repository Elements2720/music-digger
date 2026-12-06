# Baseline Hygiene + Data-Integrity Remediation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans, plus test-driven-development, inside one isolated worktree off `master` (branch `fix/baseline-data-integrity-remediation`). Steps use checkbox (`- [ ]`) syntax. One commit per task.

**Goal:** Make the baseline trustworthy (Wave 0) and fix the data-integrity and local-API findings 1 to 8 (Wave A), exactly as specified.

**Spec:** [docs/superpowers/specs/2026-12-05-baseline-data-integrity-remediation-design.md](../specs/2026-12-05-baseline-data-integrity-remediation-design.md). The spec is authoritative for design (sections 4 and 5), behavior changes (7), tests (8), gates (9), risks (10) and docs (11). This plan sets order and acceptance only.

**Status:** Proposed. Nothing below is implemented. Do not start until the owner approves both documents.

## Global Constraints

- `backend/src/domain/` imports only the standard library; `tests/domain/test_domain_purity.py` passes unmodified.
- `presentation/` gains no import of a concrete `data/` class.
- No schema, index, trigger or LanceDB change. No new runtime dependency (`ruff` is a dev dependency only).
- Existing tests are never weakened or deleted. A step that breaks an existing test is a stop-and-report.
- Never write to live `storage/` from tests.
- Each task is RED, then GREEN, then docs sync (spec section 11), then one commit. Nothing is checked off without the command output that proves it.

## Known Baseline (read first)

On `master` (`33292d4`) the agent machine saw 1076 passed, 1 skipped and 4 failed backend tests, all environment related. After installing Playwright Chromium, 2 remain: the two `tests/data/test_colab_pilot.py` tests listed in spec section 13 (need a CUDA GPU). Frontend build and 50 tests pass. `ruff` F401/F821 shows 51 errors before T0.2. The owner accepted these as known baseline. Each task must keep the pass count from decreasing and must not add new failures. Tests that cannot run on the agent machine are listed in spec section 13 and must be run by the owner's local environment after merge.

## Tasks

### Wave 0

- [ ] **T0.1** Add pinned `ruff` (0.17.x) to `[dependency-groups] dev`. Accept: `uv run ruff --version`.
- [ ] **T0.2** Clear `F401`/`F821` (spec 5.1). Accept: `uv run ruff check --select F401,F821 src tests` exits 0. Record remaining rule backlog count in `docs/README.md`.
- [ ] **T0.3** Delete dead code: `backend/src/config.py`, `ITunesProvider._discover_from_tracks` and unreachable helpers; update tests.
- [ ] **T0.4** Repo hygiene: remove merged worktrees only after confirming each is clean; record `origin/ML-REFACTOR` and `origin/ui-editorial-crate` as archived (no remote deletion), and benchmark debt, in `docs/README.md`.
- [ ] **T0.5** Record baseline proof (spec 9 commands) in this plan's execution log, including the two known env-dependent failures.

### Wave A (order matters: task 6 lands alone before task 7)

- [ ] **Task 1: Exact artist matching** (spec 5.2, D3). Tests: `%`, `_`, `\`, exact match, delete-by-artists.
- [ ] **Task 2: Field-level ownership and stable re-embed skip** (spec 5.3, D2). Tests: preserved iTunes columns, local-only insert, second import no re-embed, `reindex=True`.
- [ ] **Task 3: Bounded wait for interactive writes** (spec 5.4, D1). Tests: wait/success, timeout 409, dirty-recovery fast fail, sequential `bulkHeard`, first 409 stops the batch.
- [ ] **Task 4: Infrastructure vs track failures** (spec 5.5, D4). Tests: abort with no counters, track failure counter, same-track retry rule, two tracks same signature abort, embed/persist abort, rate-limit stop.
- [ ] **Task 5: Blacklist excludes and purges** (spec 5.6, D5). Tests: candidate exclusion, exact purge, heard/liked/embedded survive, 1,200-key chunking, response `purged_tracks`.
- [ ] **Task 6: `execute`/`executemany` rollback** (spec 5.7.1). Roll back on `BaseException`; no active-transaction counter. Tests: rollback, cancellation mid-`executemany` leaves connection usable. Run the full suite before task 7.
- [ ] **Task 7: Transaction seam and atomic planned-set save** (spec 5.7.2, D7). Use the yielded connection only. Tests: mid-save failure keeps the set, deadlock guard with `asyncio.wait_for(timeout=2)`.
- [ ] **Task 8: Local API Host and Origin protection** (spec 5.8, D6). Localhost-only defaults (owner uses localhost, no Tailscale value needed). Tests: hostile Host 400, cross-origin unsafe 403, allowed localhost/Vite origin, no-Origin allowed, GET unaffected, env override.

## Final Verification

- [ ] Run spec section 9 gate on the branch; all exit 0 except documented env-dependent failures (spec 13); counts do not decrease.
- [ ] Focused before/after reproduction for findings 1 and 2 recorded here.
- [ ] Docs updated per spec 11; `docs/README.md` matrix and hygiene tracker current.
- [ ] Owner runs the two GPU tests and Windows lock checks locally (spec 13) and records results.
- [ ] Independent review recorded under `docs/superpowers/reviews/` before merge.

## Execution Log

_Empty. Fill per task with exact commands and outputs._
