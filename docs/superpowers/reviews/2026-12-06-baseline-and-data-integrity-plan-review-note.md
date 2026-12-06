# Review Note — Baseline and Data-Integrity Remediation spec and plan

**Date:** 2026-12-06
**Scope:** PR #1 (docs only). Responds to the owner's local-agent review of the first draft of this spec and plan.
**Written by:** the owner's assistant (Instinct) from the WhatsApp conversation. It records what the owner said and what was checked. It does not record any approval of the spec or plan: none has been given yet.

## 1. What was checked

- **Spec filename and registration.** The first draft used `...-baseline-data-integrity-remediation-design.md`. The reviewer reports the owner's local `docs/README.md` registers `...-baseline-and-data-integrity-...`. The files are renamed to use `baseline-and-data-integrity`, and one matrix row is added to `docs/README.md` on this branch. The assistant cannot see the three local commits the reviewer mentions (nothing was pushed to `origin`), so the exact registered filename and any README difference must be reconciled when those commits are pushed.
- **The two remaining `test_colab_pilot` failures.** The reviewer says they do not need a GPU because `cuda_available` is injected. Checked: the injected flag only satisfies the preflight. With `cuda_available=True` the worker resolves `device = cuda` and runs real `torch.amp.autocast("cuda")` (`worker.py:1028-1029`), which raises "Found no NVIDIA driver" on a machine without NVIDIA drivers. Result payload: `succeeded 0 / failed 4` instead of `3 / 1`. Details are in spec section 13.1. Handling is plan task T0.0 (a `skipif` with reason, no assertion change).
- **Ruff.** Baseline re-measured with `ruff 0.17.6`: 51 errors (30 F401, 21 F821). The plan pins the same version.
- **Code facts corrected in the spec:** blocked artist keys have no `|` suffix, so the predicate must use `key + "|"` and `len(key) + 1`; the use case is `add_blacklist_artist`, not `add_blacklist_entry`; `planned_set_tracks.track_id` has no foreign key; `bulkHeard` currently returns `Promise<boolean>` and runs in parallel; `AGENTS.md:167`, `CODEBASE_CONTEXT.md:34` and `docs/features/dj-workflow-and-frontend.md:79` reference `config.py`.

## 2. What the owner said (WhatsApp voice notes, 2026-12-06; transcripts are machine-generated)

- 13:49: about opening the app, he said he does it from the console and it works for him without needing to add it.
- 21:27 (answer to the Tailscale question): he runs the server on localhost and runs `tailscale serve` on port 8000 (same port) in his Windows terminal; he needs no config change in the project and does not want more Tailscale questions. Recorded as his answer; the default stays localhost-only. Note for the docs: if he ever opens the app through the tailscale URL he must set `LOCAL_API_ALLOWED_HOSTS`/`LOCAL_API_ALLOWED_ORIGINS`. Also from him: the two `test_colab_pilot` tests stay on his machine, and anything the agent cannot run in its own environment is run on his machine.
- 14:46: for the four tests the assistant could not run, he said to leave them, write them in the plan and the spec so his local agent can read them, run all the tests after the merge, see the status of the merge, and decide what needs to change.
- 14:47: he told the assistant to write the two files, commit and open a PR.

**What these do not say:** he did not say in these notes that AGENTS.md Gate 2 (no new work on a failing baseline) is waived, nor that the spec and plan are approved. Treat the failing-baseline handling as: documented, with an owner instruction to hand the unrunnable tests to his local agent. Whether that satisfies Gate 2 is the owner's call; this note does not decide it. Still open and not decided by the owner: approval of the spec and plan, and deletion of `backend/src/config.py`.

## 3. Open decisions for the owner

1. ~~Tailscale~~ Answered (section 2, 21:27). No further question.
2. Gate 2: accept the two GPU-only failures as documented baseline plus the T0.0 skip, or require them fixed first?
3. T0.3: confirm `backend/src/config.py` (`DownloaderSettings`) can be deleted; an earlier review kept it out of a removal list.
4. Approve the spec and plan (or request changes).

## 4. Second review (owner's local agent, 2026-12-06 evening)

Four points, all applied to the plan: `_classify` checks `PreviewTransientError` before `PreviewDownloadError`; `create_app()` reads the Host/Origin env through a new `resolve_local_api_policy()` at build time (not through `Settings`, which only exists inside the lifespan), and `dig serve` passes its port; Task 3 verify uses `../frontend` paths from `backend/`; a "Step 0" reconcile section lists the owner's two options for his 3 unpushed local commits (push and rebase, or reset local `master` to `33292d4`). The assistant does not choose between the two options.
