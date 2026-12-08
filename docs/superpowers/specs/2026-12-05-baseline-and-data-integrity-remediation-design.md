# Design Spec — Baseline Hygiene + Data-Integrity Remediation (Wave 0 + Wave A)

**Status:** Proposed — spec and plan ready for owner approval; no implementation yet.
**Date:** 2026-12-05 (revised 2026-12-07).
**Baseline commit:** `33292d4` (`master`), clean working tree.
**Review source:** 30-finding whole-repo review of `33292d4`. This spec covers **Wave 0** (hygiene) and **Wave A** (findings 1–8, with finding 8's API middleware pulled forward at review request). Findings 9–24 and 26–30 are explicitly deferred (§2.2).
**Execution:** one worktree off `master`, branch `fix/baseline-data-integrity-remediation`, TDD per task, one commit per task.
**Supersedes:** PR #1 (`docs/baseline-remediation-spec-plan`). Do not merge that PR; this local spec and its plan are authoritative.

---

## 1. Verified Baseline Defects

Every item below was confirmed against the code at `33292d4`. Line numbers are from that commit.

### 1.1 Artist delete/list treat the artist name as a SQL `LIKE` pattern (finding 1)

`backend/src/data/repositories/track_repository.py:1157-1164`

```python
norm_artist = normalize_text(artist_name)
pattern = f"{norm_artist}|%"
rows = await self._sqlite.fetchall(
    "SELECT id FROM tracks WHERE artist = ? COLLATE NOCASE OR normalized_key LIKE ?",
    (artist_name, pattern),
)
```

The same construction is repeated in `delete_by_artists` (`:1184-1189`) and `list_by_artist` (`:1213-1222`). No `ESCAPE` clause and no wildcard escaping exist. `normalize_key` replaces non-word characters with spaces but falls back to the folded value when the result is empty (`backend/src/domain/_validation.py:29-31`), so an artist named `%` yields the key `%` → pattern `%|%`, which matches every row. An artist containing `_` matches any single character at that position.

Reachable from `DELETE /api/catalog/artists/{artist_name}` (`backend/src/presentation/api/routes/catalog.py:959-973`) and the CLI. Severity is data loss: `delete_by_artist` deletes every matched id.

### 1.2 Local import clobbers iTunes metadata and re-embeds matched tracks (finding 2)

`backend/src/data/repositories/track_repository.py:52-72`

```sql
ON CONFLICT(id) DO UPDATE SET
    itunes_track_id = excluded.itunes_track_id,
    ...
    album = excluded.album,
    genre = excluded.genre,
    duration_sec = excluded.duration_sec,
    release_year = excluded.release_year,
    preview_url = excluded.preview_url,
    artwork_url = excluded.artwork_url,
    store_url = excluded.store_url,
    ...
    source = excluded.source,
    external_id = excluded.external_id,
    isrc = excluded.isrc,
```

`_find_existing_id` (`:2472-2490`) matches on `normalized_key`, and `upsert_many` rewrites the row id to the existing id (`:367-373`). A local track (`source="local"`, `itunes_track_id=None`, `external_id=None`) therefore overwrites `itunes_track_id`, `preview_url`, `artwork_url`, `store_url`, `album`, `genre`, `release_year`, `isrc`, `source` and `external_id` with local (often `NULL`) values. `bpm`/`camelot_key` are already `COALESCE`-guarded (`:64-65`), and `local_path` is preserved (`:71`).

Re-embed: `ImportLocalLibrary` skips already-embedded tracks by the scanner id (`backend/src/domain/use_cases/import_local_library.py:125-131`), but a matched import has had its row id replaced by the iTunes id, so `local:<sha1>` is never returned by `get_embedded_ids` (`track_repository.py:703-716`). The matched file is re-embedded on every import.

### 1.3 The write lock fails instead of waiting (finding 3)

`backend/src/data/repositories/write_lock.py:30-52,108-121` acquires non-blocking (`msvcrt.LK_NBLCK` / `fcntl.LOCK_NB`) and raises `CatalogWriteBusyError`. `acquire_catalog_write_lock` maps that to HTTP 409 (`backend/src/presentation/api/routes/__init__.py:43-47`). `JobManager` holds the lock for every job kind except `analyze-set` (`backend/src/presentation/api/job_manager.py:231-233`). Therefore heard toggles, likes, blacklist edits, deletes, staging and planned-set saves all return 409 for the duration of any index/fetch/import run.

`frontend/src/stores/likesStore.ts:77-79` sends one request per changed track in parallel:

```ts
const results = await Promise.allSettled(
  toUpdate.map((id) => api.setHeard(id, next).then((res) => ({ id, res }))),
);
```

The lock is exclusive and process-wide, so those requests collide with each other as well as with the job.

### 1.4 Infrastructure outages are recorded as per-track failures (finding 4)

`backend/src/domain/use_cases/index_catalog.py:330-338` increments a per-track counter and calls `mark_index_failed` for every failure. It is invoked from the decode stage (`:380-384`), CPU stage (`:423-427`), embed stage (`:530-532` → `mark_batch_failed`) and persist stage (`:559-566`). `mark_index_failed` increments `tracks.index_failures` (`track_repository.py:864-872`), and the candidate query excludes rows at `max_failures` (default 3, `:755`, `:789`; job passes 3 at `job_manager.py:352`).

Consequently a network outage, a missing FFmpeg, a model-load failure or a database write failure poisons every candidate it touches; three such runs exclude the whole backlog until `--retry-failed`.

`FetchCatalogMetadata` has the same shape for seeds (`backend/src/domain/use_cases/fetch_catalog_metadata.py:151-154`): any exception marks the seed `failed` and the loop continues, so a rate limit does not stop the run.

### 1.5 Blacklisted artists' pending tracks are reprocessed forever (finding 5)

`POST /api/catalog/blacklist` only inserts a blacklist row (`routes/catalog.py:1012-1025`); `ManageCatalog` delegates to `blacklist_repository.add` (`domain/use_cases/manage_catalog.py:1267-1284`). The index candidate query (`track_repository.py:741-766`) has no blacklist predicate, and `upsert_many` silently filters blacklisted tracks after they have been downloaded and embedded (`:356-358`). Since candidates are ordered by `created_at`, a limited run whose head is blacklisted repeats the same work with `processed` never advancing.

`count_indexable_pending` (`:687-701`) and the index queue also disagree on local/preview filters, which is finding 26 and deferred (§2.2), but the blacklist gap is Wave A.

### 1.6 Planned-set save is not atomic (finding 6)

`backend/src/data/repositories/planned_set_repository.py:19-46` issues three separately committed statements: `UPDATE planned_sets`, `DELETE FROM planned_set_tracks`, then `executemany INSERT`. `SQLiteClient.execute`/`executemany` commit each call (`backend/src/data/datasources/local/sqlite_client.py:673-697`). A failure after the delete commits an empty set.

### 1.7 `execute`/`executemany` never roll back (finding 7)

`sqlite_client.py:681-684` and `:694-697` run the statement and `commit()` with no `try/except/rollback`. The connection uses default isolation, so a failed `executemany` leaves earlier rows in an open transaction that the next unrelated `execute`/commit persists. A correct `transaction()` helper already exists at `:723-769` but is only used by `upsert_many`.

### 1.8 Hygiene baseline (Wave 0; finding 25 and Gate 2 tracker)

- `ruff` is configured in `backend/pyproject.toml` but is not a dev dependency; `uv run ruff` fails.
- `F401` unused imports and `F821` undefined names exist in source and tests, including missing `Any` in `backend/src/container.py` and tests. T0.5 records the exact counts on the current machine rather than importing another machine's numbers.
- `backend/src/config.py::DownloaderSettings` and `ITunesProvider._discover_from_tracks` have no production callers. Repository-wide searches find only their definitions; `_is_electronic_genre` is used only inside `_discover_from_tracks` (`itunes_provider.py:440`).
- One merged worktree remains on disk after `muisc-digger-downloader` (`beebe34`) was merged (`85a19a7`) and removed: `muisc-digger-artist-triage` (`1df1d59`).
- `origin/ML-REFACTOR` and `origin/ui-editorial-crate` remain unmerged from 2026-11-24 and predate the React rebuild.
- The Phase 1/2 live-DB/hardware benchmark archive item in `docs/README.md` remains open and cannot be produced without live storage and the target GPU.

### 1.9 The local API trusts any Host and any Origin (finding 8, pulled forward)

No CORS, Host or Origin middleware exists in the backend. `create_app()` (`backend/src/presentation/api/app.py:63-99`) registers none, and `dig serve` runs uvicorn with no host/proxy allowlist (`backend/src/presentation/cli/commands.py:1749`). Cross-origin JSON POSTs are still stopped by browser preflight, but simple requests are accepted and DNS rebinding makes every endpoint — including local file streaming — same-origin. This is the highest-severity security finding in the review and is included in Wave A as task 8.

The other two parts of finding 8 stay deferred: Vite `host: true`/`allowedHosts: true` (`frontend/vite.config.ts:8-9`) is Wave B, and the AMDL Chromium `--no-sandbox` launch (`backend/src/data/datasources/remote/amdl_http_downloader.py:111`) belongs to the downloader work in Wave C.

---

## 2. Goals & Non-Goals

### 2.1 Goals

- Artist delete/list match an **exact** artist key and can never interpret `%`, `_` or `\` as wildcards.
- A local import never clears iTunes-owned metadata and never re-embeds a track that is already embedded at the same `local_path`.
- Interactive catalog writes wait for a bounded time instead of returning 409 immediately; `bulkHeard` stops colliding with itself.
- Infrastructure failures abort the run and are not recorded against tracks; only track-specific failures increment `index_failures`.
- Blacklisted artists are excluded from the candidate query and their unembedded pending tracks are purged on blacklist add.
- Planned-set saves and multi-row writes are atomic; `execute`/`executemany` roll back on failure.
- The local API rejects foreign `Host` headers and cross-origin unsafe requests, closing the DNS-rebinding path.
- Baseline is green and trustworthy: `uv run ruff` runs, `F401`/`F821` are clean, dead code is gone, and the full suites are recorded.

### 2.2 Non-Goals (deferred, with destination)

| Findings | Theme | Destination |
|---|---|---|
| 9, 13, 14, 17, 19 | Event-loop blocking, leak-on-failure, 500s, upload caps, SSE | Wave B |
| 8 (Vite `host`/`allowedHosts` exposure; AMDL `--no-sandbox`) | Dev-server and downloader security | Wave B / Wave C |
| Heard/like lock exemption or write queue (part of 3) | The 10 s wait is a bound, not a guarantee; a multi-minute index run can still 409. Heard/likes stay under the lock in Wave A. | Wave B debt |
| 10, 11, 12, 16 | Vector/track store consistency, unbounded heard filter, maintenance threshold, cache eviction | Wave B |
| 15, 18, 20, 21, 26 | Unused config, CLAP tail weighting, AMDL leftovers, Vite port, `local`/`electronic_only` inconsistency | Wave C |
| 22, 23, 24, 27, 28, 29, 30 | Layer/interface debt, test-shaped production code, oversized units, broad handlers, browser-test marker, stale docs | Wave D |
| ESLint config (part of 25) | New frontend toolchain decision, not a blocker | Wave D |
| `ITrackRepository` 47 methods / 30 defaults (24) | Interface split; high blast radius | Wave D |
| Phase 1/2 benchmark archive | Requires live storage and the target hardware | Record as accepted debt in Wave 0 |

Explicit exclusions for this spec: no SQLite/LanceDB schema change, no embedding math change, no `analyze-set` change, no new runtime dependency, no weakening of `test_domain_purity.py`.

---

## 3. Constraints

- `backend/src/domain/` stays stdlib-only. Shared exception types live in `domain/errors.py` and `data/errors.py` re-exports them; domain must not import `httpx`, `aiosqlite` or `data.*`.
- No change to `tracks` columns, indexes or triggers. Ownership is enforced in SQL, not by a new owner column.
- `presentation/` gains no import of a concrete `data/` class. Task 8's policy loader may use `python-dotenv`, which is already a backend dependency, but must not import `Container` or concrete `data/` classes.
- API response shapes are unchanged except for the documented additions in §7.
- Every behavior change has a failing test first; existing tests are never weakened.
- One commit per numbered task so each is independently revertible.

---

## 4. Approved Design Decisions

| ID | Decision |
|---|---|
| **D1** | Interactive writes use a **bounded wait** (default 10 s, `CATALOG_WRITE_LOCK_WAIT_SECONDS`) then 409. Job start stays non-blocking. `bulkHeard` is serialized in the store. Heard/likes stay under the lock in this wave. |
| **D2** | **Field-level ownership**: a row is iTunes-owned when it has an `itunes_track_id`; local imports never write iTunes-owned columns. |
| **D3** | Artist matching is an **exact key comparison**, implemented with `substr(normalized_key, 1, ?) = ?`; no `LIKE` and therefore no wildcard interpretation. |
| **D4** | Failures are split into **infrastructure** (abort the run, no per-track counter) and **track-specific** (increment `index_failures`). |
| **D5** | Blacklisted artists are excluded in the **candidate query and pending count**; adding a blacklist entry **purges that artist's unembedded tracks**, protecting embedded, heard, liked-artist and planned-set rows. The predicate is chunked to stay under SQLite's parameter limit. |
| **D6** | The local API validates `Host` on every request and rejects foreign `Origin` on unsafe methods, with explicit localhost/Vite/test defaults overridable by env. No CORS is enabled. |
| **D7** | Multi-statement atomic work uses the connection yielded by `transaction()`; statement helpers are never called inside it (same `asyncio.Lock`, so nesting would deadlock). |

---

## 5. Detailed Design

### 5.1 Wave 0 — Hygiene and baseline (no behavior change)

**T0.5 Baseline proof (first, before any edit).** Record the full gate output on the current machine: backend tests, domain purity, ruff `F401/F821`, frontend build and frontend tests. Do not copy pass/fail counts from another machine or from PR #1.

**T0.0 Isolate the two GPU-only tests.** Add `skipif(not torch.cuda.is_available(), reason=...)` to `test_export_worker_import_end_to_end_and_idempotency` and `test_one_bundle_single_model_load_checkpoint_time_cutoff_and_auto_import` in `backend/tests/data/test_colab_pilot.py`. No assertion changes. On the owner's GTX 1660 Super both still run.

**T0.1 Add `ruff`.** Add `ruff==0.17.6` to `[dependency-groups] dev` in `backend/pyproject.toml`; `uv run ruff --version` must succeed. Keep the existing `[tool.ruff]` configuration.

**T0.2 Clear `F401`/`F821`.** Run `uv run ruff check --select F401 --fix --exclude '**/__init__.py' src tests`. Never autofix `__init__.py`: an `F401` there can be an intentional re-export and must be fixed by hand with `__all__` or `# noqa: F401`. Fix `F821` manually: import `Any` in `container.py` and in tests that annotate with it, and fix the `Path` alias in `test_library_pagination_races.py`. Acceptance: `uv run ruff check --select F401,F821 src tests` exits 0 using the pinned version. The remaining all-rules backlog is recorded as a measured count in `docs/README.md`, not fixed here.

**T0.3 Delete dead code.** Remove `backend/src/config.py` (only `DownloaderSettings`, no callers) and `ITunesProvider._discover_from_tracks` plus the constructor fields/helpers that become unreachable (including `_is_electronic_genre`), updating tests that construct the provider. Update the three documentation references listed in §11. An earlier review (`2026-11-30-review-remediation-impact-check.md:84`) deferred this removal only because of a possible downloader-plan dependency; repository-wide caller searches now confirm there is no caller.

**T0.4 Repo hygiene.** Remove the two merged worktrees only after confirming `git status` is clean in each; never use `--force`. Record in `docs/README.md`: (a) `origin/ML-REFACTOR` and `origin/ui-editorial-crate` are archived, not merge targets (no remote deletion); (b) the benchmark archive remains accepted debt with the reason.

### 5.2 Finding 1 — Exact artist matching

Add one private helper in `HybridTrackRepository`:

```python
def _artist_match(self, artist_name: str) -> tuple[str, tuple[object, ...]]:
    normalized = normalize_text(artist_name)
    if not normalized:
        return "(artist = ? COLLATE NOCASE)", (artist_name,)
    return (
        "(artist = ? COLLATE NOCASE OR substr(normalized_key, 1, ?) = ?)",
        (artist_name, len(normalized) + 1, f"{normalized}|"),
    )
```

Use it in `delete_by_artist`, `delete_by_artists` (per chunk element) and `list_by_artist`. `substr(...)=?` is an exact prefix comparison: `%`, `_` and `\` have no special meaning. Parameterised values stay bound, so there is no injection either.

Tests (`backend/tests/data/test_track_repository.py`): artist `%` deletes/lists **zero** unrelated rows; `A_B` does not match `A B` or `AxB`; `A B` still matches its own tracks; an artist key containing `\` is literal; `delete_by_artists` applies the same rule per element.

### 5.3 Finding 2 — Field-level ownership and stable re-embed skip

**5.3.1 Split the upsert.** Keep `_UPSERT_SQL` for rows whose incoming track is not local. Add `_LOCAL_UPSERT_SQL` with the same `INSERT` columns but an `ON CONFLICT(id) DO UPDATE` that writes only local-owned state:

```sql
local_path   = COALESCE(excluded.local_path, tracks.local_path),
duration_sec = COALESCE(excluded.duration_sec, tracks.duration_sec),
album        = COALESCE(tracks.album, excluded.album),
genre        = COALESCE(tracks.genre, excluded.genre),
release_year = COALESCE(tracks.release_year, excluded.release_year),
bpm          = COALESCE(excluded.bpm, NULLIF(tracks.bpm, '')),
camelot_key  = COALESCE(excluded.camelot_key, NULLIF(TRIM(tracks.camelot_key), '')),
is_embedded  = MAX(tracks.is_embedded, excluded.is_embedded),
is_heard     = MAX(tracks.is_heard, excluded.is_heard),
updated_at   = CURRENT_TIMESTAMP
```

It never writes `itunes_track_id`, `title`, `artist`, `normalized_key`, `preview_url`, `artwork_url`, `store_url`, `source`, `external_id` or `isrc`. `album`/`genre`/`release_year` fill `NULL` only; they never overwrite iTunes values.

In `upsert_many`, choose the statement after resolving the existing row: if the incoming track is `source == "local"` and the existing row has an `itunes_track_id`, use `_LOCAL_UPSERT_SQL`; otherwise keep `_UPSERT_SQL`. Ownership is determined **solely** by `itunes_track_id IS NOT NULL`; `source` is never used as the owner signal. New rows (no conflict) still insert every value under either statement.

**5.3.2 Stable skip identity.** Add `ITrackRepository.get_embedded_local_paths(paths) -> frozenset[str]` with a default empty result (consistent with the interface's existing optional methods), implemented in `HybridTrackRepository` as a chunked `SELECT local_path FROM tracks WHERE local_path IN (...) AND is_embedded = 1`.

In `ImportLocalLibrary`, compute `embedded_ids` and `embedded_paths` and process a scanned track only when its id is not embedded **and** its `local_path` is not embedded.

Tests: importing a local file over an existing iTunes row preserves `itunes_track_id`, `preview_url`, `artwork_url`, `store_url`, `isrc`, `source`, and a non-NULL `genre`/`album`; a local-only row still stores local tags; a second import of the same path performs zero embeds; re-import with `reindex=True` still re-embeds.

### 5.4 Finding 3 — Bounded wait for interactive writes

Extend the `ICatalogWriteLock` interface and `CrossProcessCatalogWriteLock.acquire(operation, *, wait_seconds: float = 0.0)` (default preserves today's signature for every caller):

- `wait_seconds <= 0` preserves today's non-blocking behavior (jobs pass the default).
- For the OS-file branch, retry `_try_acquire_os_file_lock` with `await asyncio.sleep(0.05)` until the deadline, then raise `CatalogWriteBusyError`.
- For the in-memory branch, use `await asyncio.wait_for(mem_lock.acquire(), timeout=remaining)`; on timeout raise `CatalogWriteBusyError`.
- `DirtyCleanupRecoveryError` is a state error and **never** retried.
- Nested acquisition (`depth > 0`) still yields immediately.

`acquire_catalog_write_lock` in `presentation/api/routes/__init__.py` passes `wait_seconds` from `container.settings.catalog_write_lock_wait_seconds` (fallback 10.0). Add `CATALOG_WRITE_LOCK_WAIT_SECONDS` to `Settings`, `Settings.from_env`, and `.env.example`. `JobManager` keeps `wait_seconds=0`.

Frontend: `bulkHeard` awaits each `api.setHeard` in order. On the first **409** (`ApiError.status === 409`) it stops immediately and returns a partial result (`updated_ids`, `skipped_ids`, `aborted: true`, reason `catalog_busy`) instead of attempting the remaining tracks, each of which could wait up to the full 10 s. Other errors are recorded per track and do not stop the loop. The store's current signature is `bulkHeard(ids, next?) => Promise<boolean>` (`likesStore.ts:11`); it becomes `Promise<BulkHeardResult>`. `Library.tsx:188` currently ignores the return value; it must read the result and show a notice with the skipped count when `aborted` is true.

**Accepted debt (Wave B):** the bounded wait is a mitigation, not a guarantee. A multi-minute index run can still time out, and heard/likes remain under the exclusive lock. Wave B must decide between exempting single-column heard/like writes or routing all writes through a queue (the option rejected in this wave for scope).

Tests: busy lock + wait succeeds after release; timeout raises and maps to 409; dirty-recovery still fails immediately; job acquisition does not wait; a store test with a `fetch` stub asserts requests are issued sequentially, a 409 stops after exactly one request, and a non-409 error is recorded without aborting.

### 5.5 Finding 4 — Infrastructure vs track-specific failures

**5.5.1 Move the shared error hierarchy into domain.** Create `backend/src/domain/errors.py` containing the complete existing `data/errors.py` hierarchy (`DataLayerError`, `ProviderError`, `ProviderRateLimitError`, `LLMError`, `AudioPipelineError`, `FFmpegNotFoundError`, `PreviewDownloadError`, `AudioDecodeError`, `EmbeddingError`, `SetDownloadError`, `FingerprintError`). `backend/src/data/errors.py` explicitly re-exports them so existing imports keep working. Add `PreviewTransientError(PreviewDownloadError)` for retry-exhausted network/5xx failures and `IndexRunAbortedError(Exception)` with a `reason: str`. `FFmpegAudioDecoder._download` raises `PreviewTransientError` (chained from the original `httpx` error) when retries are exhausted, and keeps `PreviewDownloadError` for 404/empty/too-large.

**5.5.2 Classify in `IndexCatalog`.** Add `_classify(exc) -> Literal["infrastructure", "track"]`:

| Exception | Class |
|---|---|
| `FFmpegNotFoundError`, `PreviewTransientError` | infrastructure |
| `PreviewDownloadError`, `AudioDecodeError` | track |
| `ValueError` from feature extraction | track |
| anything from the embed stage | infrastructure |
| anything from the persist stage | infrastructure |
| anything else | infrastructure |

**Subclass order is mandatory.** `PreviewTransientError` is a `PreviewDownloadError`, so `_classify` must test `isinstance(exc, (FFmpegNotFoundError, PreviewTransientError))` before the track-error `PreviewDownloadError` branch. A dedicated test pins this.

**Bounded rule for unclassified errors (review request).** An unclassified exception must not abort the whole run on its first occurrence for a single track:

- In a **track-scoped** stage (decode, feature extraction), retry that track once. If the retry fails with the same signature `(exception type, normalized message)` for the same track, classify it as a **track failure** and continue.
- If the same signature appears for **two different tracks**, classify it as infrastructure and abort; that is the outage signal.
- In a **batch-scoped** stage (embed, persist), abort as infrastructure. Wave A does not split a batch to isolate one bad member, so the same-signature rule cannot be applied safely there; this limit is documented.

On an infrastructure error (including the two-different-tracks rule): set `stop_event`, stop accepting candidates, log one error, let the existing cleanup path finish, then raise `IndexRunAbortedError(reason)` from the original exception. No `mark_index_failed` call and no `counters.failed` increment for the affected batch. On a track error: keep today's `record_failure` behavior.

**5.5.3 Seeds.** In `FetchCatalogMetadata`, catch `ProviderRateLimitError` separately: stop the loop, do **not** mark the current or remaining seeds `failed`, and return the partial result with a `rate_limited=True` flag. Other exceptions keep marking that one seed `failed`.

Tests (`test_index_catalog.py`, new `test_fetch_catalog_metadata.py`): a `PreviewTransientError` is infrastructure even though it subclasses `PreviewDownloadError`; an injected `FFmpegNotFoundError`/`PreviewTransientError`/embed/persist failure leaves every candidate's `index_failures` unchanged and raises `IndexRunAbortedError`; an `AudioDecodeError`/`PreviewDownloadError` increments exactly that track; three simulated outages do not shrink the candidate set; a `ProviderRateLimitError` marks no seed failed and stops further provider calls.

### 5.6 Finding 5 — Blacklist excludes and purges pending work

- Extend `_build_index_candidates_sql`, `list_unembedded` and `count_indexable_pending` with a blacklist predicate built from `get_blocked_artist_keys()`/`get_blocked_track_keys()`: `substr(normalized_key, 1, ?) != ?` per blocked artist with parameters `(len(key) + 1, key + "|")`, and `normalized_key != ?` per blocked track. Blocked artist keys are stored **without** the `|` separator (`blacklist_repository.py:83`), while track `normalized_key` is `artist|title`; omitting the separator would make blocked `sol` exclude `solomun`.
- **Parameter-limit safety.** Chunk the keys (default 400 per group) and AND the groups: `AND NOT (artist_1 OR ... OR artist_400) AND NOT (artist_401 OR ...)`. Track keys use the same chunking with one parameter each. A test inserts 1,200 blocked artists and asserts the candidate query still runs (no `too many SQL variables`) and excludes correctly.
- Add `ITrackRepository.delete_unembedded_by_artist(artist_name) -> int` (default no-op) implemented with the D3 match plus `is_embedded = 0`, `local_path IS NULL`, `is_heard = 0` and `id NOT IN (SELECT track_id FROM planned_set_tracks)`. The last guard is required because `planned_set_tracks.track_id` has no foreign key (`sqlite_client.py:178-183`); purging a track in a planned set would otherwise leave an orphan reference. `ManageCatalog.add_blacklist_artist` checks its existing `ILikedArtistRepository` first and skips the purge when `is_liked(artist_name)` is true: likes are artist-level in this schema (`liked_artists`), so the whole group is protected. Embedded rows are never touched. It bumps the catalog revision and invalidates caches.
- `ManageCatalog.add_blacklist_artist` calls the purge after the blacklist insert and returns the purged count; the route response gains `purged_tracks`. Removing a blacklist entry does **not** restore purged rows: the artist must be re-fetched, and this is documented in the feature docs.

Tests: a blocked artist `Sol` excludes `Sol|x` but does not exclude `Solomun|x`; a blacklisted artist's pending tracks are absent from candidates and from `count_indexable_pending`; adding a blacklist entry deletes only unembedded, non-local, non-heard, non-planned-set rows for that exact artist; embedded/heard/liked/planned-set rows survive; 1,200 blocked artists do not exceed SQLite's parameter limit; a limited run advances past a previously blocked head.

### 5.7 Findings 6 + 7 — Transaction seam and atomic planned-set save

**5.7.1 `execute`/`executemany` rollback.** Wrap both in `try/except BaseException: rollback; raise` inside the existing lock. `BaseException` is deliberate: `asyncio.CancelledError` inherits from it, so a task cancelled mid-`executemany` still rolls back and leaves the shared connection usable. If `rollback()` itself raises (for example, the connection is already closed), catch that secondary `Exception` and re-raise the original exception so the root cause is not masked. Do **not** add an active-transaction counter: `transaction()` and `execute`/`executemany` share the same `asyncio.Lock` (`sqlite_client.py:521`, `:681`, `:737`), so calling a statement helper from inside a `transaction()` body would wait on a lock its own caller already holds — a deadlock, not a skippable commit.

**5.7.2 Use the yielded connection inside `transaction()`.** Multi-statement atomic work must never call `SQLiteClient.execute`, `executemany` or `fetchone` from inside the `transaction()` body. Use the connection the context manager yields:

```python
async with self._sqlite.transaction() as conn:
    await conn.execute("UPDATE planned_sets ...", (...))
    await conn.execute("DELETE FROM planned_set_tracks WHERE set_id = ?", (set_id,))
    await conn.executemany("INSERT INTO planned_set_tracks ...", rows)
    async with conn.execute("SELECT ... WHERE id = ?", (set_id,)) as cursor:
        row = await cursor.fetchone()
# transaction() commits on exit; rollback on exception
```

`transaction()` already holds the write lock and owns commit/rollback. `HybridTrackRepository.upsert_many` (`track_repository.py:364-417`) is the existing example of this pattern. A dedicated test wraps a transaction body in `asyncio.wait_for(..., timeout=2)` so any future refactor that reintroduces the nested helper call fails as a deadlock instead of hanging the suite.

**5.7.3 Atomic planned-set save.** Wrap the update/delete/insert block in `async with self._sqlite.transaction() as conn:` and issue all statements on `conn`; read the persisted row on that same connection before the context exits. New sets insert the set row inside the same transaction.

Tests: an injected failure after the track delete leaves the previous track list and name intact; a failing `executemany` leaves zero rows from that call; a task **cancelled mid-`executemany`** rolls back, leaves no partial rows, and the same client still serves a subsequent query; a normal save still updates order; a transaction-body timeout test proves no deadlock; `upsert_many` behavior is unchanged.

### 5.8 Finding 8 — Local API Host and Origin protection

Scope is the API middleware only; Vite dev exposure and AMDL Chromium flags remain Wave B/C.

- **Host validation.** Add Starlette `TrustedHostMiddleware` with hosts from `LOCAL_API_ALLOWED_HOSTS`; default `127.0.0.1,localhost,[::1],testserver`. Any other `Host` → 400. `testserver` keeps the existing `TestClient` suite working. The installed Starlette uses `parse_host_header`, which preserves brackets around IPv6 literals, so `[::1]` is matched literally.
- **Origin validation on unsafe methods.** For `POST`, `PUT`, `PATCH` and `DELETE`, if an `Origin` header is present it must be in `LOCAL_API_ALLOWED_ORIGINS`; otherwise 403. Defaults: `http://127.0.0.1:<serve-port>`, `http://localhost:<serve-port>`, `http://[::1]:<serve-port>`, plus `http://127.0.0.1:5173` and `http://localhost:5173` for the Vite dev proxy. Requests with no `Origin` (CLI, curl, server-to-server) are allowed.
- **No CORS.** Do not add `CORSMiddleware`; the goal is to reject, not to grant cross-origin access.
- **Build-time policy resolution.** `create_app()` constructs middleware before the lifespan creates `Container` (`app.py:63-80`), and `dig serve` currently calls `create_app()` directly (`commands.py:1749`). Add `presentation/api/host_origin_policy.py` with a frozen `LocalApiPolicy` and `resolve_local_api_policy(env=None, *, serve_port=None, repo_root=None)`. `create_app(container=None, *, policy=None)` resolves a policy at build time when none is supplied. `dig serve` resolves with `serve_port=port` and passes it explicitly.
- **`.env` must be honored.** When `env` is omitted, the resolver uses the same precedence as `Settings._read_env`: values from `dotenv_values(repo_root / ".env")`, then `os.environ` overrides them. It must not read `os.environ` alone, because `Settings.from_env` deliberately loads `.env` **without mutating `os.environ`** (`container.py:110-116`). The resolver computes the default repo root from its own path (`Path(__file__).resolve().parents[4]`) and never imports `Container` or concrete `data/` classes. Tests inject `env={...}` or `repo_root=tmp_path`, so they never depend on the developer's real `.env`.
- `Settings` gains no Host/Origin fields; the policy is resolved before the container exists.

Tests: hostile `Host` → 400; cross-origin unsafe request → 403; allowed localhost/Vite origin → 200; no-`Origin` POST (CLI) → 200; `GET` without `Origin` unaffected; explicit `Host: [::1]` and `Origin: http://[::1]:<port>` accepted; an env-supplied extra host/origin accepted; a policy built from a temporary `.env` honors it while `os.environ` takes precedence; existing `TestClient` host still works.

Note: a full CSRF token is out of scope; the Origin allowlist plus same-origin serving is the Layer-1 mitigation. A per-session token is Wave B if the owner wants defense in depth.

**Tailscale / LAN is opt-in.** The repository contains no Tailscale configuration. If the server is reached over a tailnet (or any non-loopback interface), the exact hostname must be added to `LOCAL_API_ALLOWED_HOSTS` and its scheme/port to `LOCAL_API_ALLOWED_ORIGINS`; otherwise every request returns 400 (Host) or 403 (Origin). `.env.example` carries a commented example such as `my-machine.tailnet-xxxx.ts.net`; no wildcard `*.ts.net` is allowed by default, because that would reopen DNS rebinding. `dig serve --host 0.0.0.0` does not implicitly trust every LAN address.

---

## 6. Data & Schema Impact

None. No column, index, trigger or LanceDB schema change. The only new persistence-facing APIs are `get_embedded_local_paths` and `delete_unembedded_by_artist`, both implemented against existing columns.

---

## 7. Behavior Changes

| Surface | Change |
|---|---|
| Interactive write routes | Wait up to `CATALOG_WRITE_LOCK_WAIT_SECONDS` (default 10 s) before 409. Response body on timeout is unchanged. |
| `POST /api/catalog/blacklist` | Response gains `purged_tracks` (integer); heard, liked-artist, embedded and planned-set rows are not purged. |
| `bulkHeard` | Requests are sequential; the first 409 aborts the batch and the remaining tracks are reported as skipped instead of waiting on each one. Return type changes from `Promise<boolean>` to `Promise<BulkHeardResult>`. |
| Index job / CLI | An infrastructure failure marks the run failed with a reason and does not increment track failures; CLI exits non-zero. |
| `fetch-metadata` | A rate limit stops the run without marking seeds failed; `FetchMetadataResult` gains `rate_limited: bool`, surfaced in the CLI/job summary. |
| Local import | Never clears iTunes metadata; skips matched files already embedded at the same path. |
| All API routes | A foreign `Host` header → 400. An unsafe request with a foreign `Origin` → 403. Requests without `Origin` are unaffected. |
| Configuration | New env: `CATALOG_WRITE_LOCK_WAIT_SECONDS`, `LOCAL_API_ALLOWED_HOSTS`, `LOCAL_API_ALLOWED_ORIGINS`. All are read with the existing `.env` + `os.environ` precedence. |
| Two colab pilot tests | Skipped only when `torch.cuda.is_available()` is false; unchanged on the owner's GPU machine. |

---

## 8. Test Plan (RED → GREEN)

| Task | Test file(s) | Key cases |
|---|---|---|
| 0.0 | `tests/data/test_colab_pilot.py` | exactly two CUDA-only tests skip without CUDA; all assertions unchanged |
| 1 | `tests/data/test_track_repository.py` | `%`, `_`, `\`, exact-name match, delete-by-artists |
| 2 | `tests/data/test_track_repository.py`, `tests/domain/test_import_local_library.py` | preserved iTunes columns, local-only insert, second-import no re-embed, `reindex=True` |
| 3 | `tests/data/test_catalog_write_lock.py`, `tests/presentation/test_api_routes.py`, new `frontend/tests/likesStore.test.ts` | wait/success, timeout/409, dirty-recovery fast-fail, sequential bulkHeard, 409 stops after one request |
| 4 | `tests/domain/test_index_catalog.py`, new `tests/domain/test_fetch_catalog_metadata.py` | transient-before-base classification, infrastructure abort with no counters, track failure counter, same-track retry → track failure, two different tracks same signature → abort, three outages keep candidates, rate-limit stop |
| 5 | `tests/data/test_track_repository.py`, `tests/data/test_manage_catalog.py`, `tests/presentation/test_api_routes.py` | `Sol` vs `Solomun`, candidate exclusion, exact-artist purge, heard/liked/embedded/planned-set survival, 1,200-key parameter-limit case, response count |
| 6+7 | `tests/data/test_sqlite_client.py`, `tests/data/test_sqlite_planned_set_repository.py` | rollback on `execute`/`executemany`, rollback error does not mask original, mid-save failure leaves set intact, cancellation mid-`executemany` leaves the connection usable, transaction-body `wait_for` timeout (deadlock guard) |
| 8 | `tests/presentation/test_api_routes.py`, new `tests/presentation/test_host_origin_policy.py` | hostile Host 400, cross-origin unsafe 403, localhost/Vite/Tailscale-configured origin, IPv6, no-Origin CLI allowed, GET unaffected, `.env` loading and `os.environ` precedence |

No new browser test is added in this wave.

---

## 9. Verification Gates

Run on `master` before starting and on the branch before merging:

```bash
cd backend
uv sync
uv run ruff check --select F401,F821 src tests
uv run pytest
uv run pytest tests/domain/test_domain_purity.py -q
cd ..
npm --prefix frontend run build
npm --prefix frontend test
```

Acceptance: all commands exit 0; `ruff` checks are clean for the selected rules; the two colab tests are either passing on the owner's GPU machine or skipped with the documented reason elsewhere; the full suite count is recorded and does not decrease. A focused reproduction for findings 1 and 2 (the two data-loss items) is recorded in the plan with before/after evidence.

The owner's Windows/GPU environment must run the complete gate before the branch is marked Implemented, including the two CUDA tests and the `msvcrt` lock path. The agent must not claim those checks passed without observing their output on the owner's machine.

---

## 10. Risks & Rollback

| Risk | Mitigation | Rollback |
|---|---|---|
| #7 touches every write path | Land task 6 (rollback) first, alone; full suite before task 7 | Revert the single commit |
| #4 changes abort behavior | Explicit `IndexRunAbortedError`; job/CLI tests assert the message | Revert task 4 |
| Lock waiting adds latency | Bounded 10 s, only interactive routes; jobs unchanged | Set env to 0 |
| Blacklist purge deletes rows | Only unembedded, non-local, non-heard, non-planned-set, exact-artist rows; count returned | Re-fetch the artist |
| Upsert split regresses imports | Column-by-column assertions; keep `_UPSERT_SQL` unchanged for non-local | Revert task 2 |
| Host/Origin middleware breaks dev or tests | Defaults include Vite origins and `testserver`; `.env` and real env overrides; same-origin `dig serve` unaffected | Revert task 8 |
| CUDA tests skipped outside the owner's machine | Marker only; assertions unchanged; owner runs both before completion | Remove T0.0 marker |

---

## 11. Documentation Updates (required before completion)

- `docs/README.md`: keep one matrix row for this spec and plan; update the hygiene tracker (ruff, F821, worktrees, origin branches, benchmark debt) with measured values.
- `CODEBASE_CONTEXT.md`: upsert ownership (based **only** on `itunes_track_id`), lock wait parameter, failure taxonomy and the same-track retry rule, blacklist candidate filter + purge, new repository methods, Host/Origin policy module and env resolution. Record that un-blacklisting an artist requires a re-fetch because pending rows were purged.
- `docs/features/streaming-index-pipeline.md`: failure accounting, same-track retry threshold, blacklist exclusion.
- `docs/features/database-and-performance.md`: transaction/rollback semantics, the "use the yielded connection" rule, and local upsert ownership.
- `docs/features/dj-workflow-and-frontend.md`: sequential `bulkHeard`, the 10 s write wait, the explicit Wave B debt for heard/likes under the lock, and removal of the `config.py` source reference at line 79.
- `.env.example`: `CATALOG_WRITE_LOCK_WAIT_SECONDS`, `LOCAL_API_ALLOWED_HOSTS`, `LOCAL_API_ALLOWED_ORIGINS`, with a commented Tailscale/LAN example and a warning that omitting it returns 400/403.
- `AGENTS.md`: remove/update the repository layout entry `src/config.py # DownloaderSettings` (around line 167) when T0.3 deletes it. No other workflow-gate change is planned.

---

## 12. Open Items / Assumptions

1. **Origin branches** are recorded as archived and not merge targets; no remote deletion is performed without per-branch owner confirmation.
2. **Ruff version** is pinned to `0.17.6`. T0.5 and T0.1 must reconcile if its measured counts differ from earlier records.
3. **Wider lint backlog** (non-`F401`/`F821`) is recorded, not fixed, so Wave A stays behavior-focused.
4. **Benchmark archive** remains open; it needs live `storage/` data and the target GPU.
5. **No schema migration** is needed for any Wave A fix; if implementation discovers otherwise, the task stops and this spec is revised before proceeding.
6. **Host/Origin defaults** are localhost, `127.0.0.1`, `[::1]`, `testserver`, and the Vite dev origins. Tailscale/LAN remains opt-in; if it is used, the owner must provide the exact hostname through the two env variables. No claim is made here that the owner does or does not use Tailscale.
7. **Transaction rule** is authoritative: statement helpers must not be called inside `transaction()`; the plan includes a deadlock-guard test with an explicit timeout.
8. **Cancellation safety** is part of task 6: `execute`/`executemany` roll back on `BaseException`, a rollback failure does not mask the original exception, and a cancellation test proves the shared connection still works afterwards.
9. **Baseline acceptance:** the two colab tests are isolated by T0.0 rather than accepted as unexplained failures. The owner still runs them on the GTX 1660 Super before the branch is marked Implemented.

---

## 13. Environment-Dependent Tests and Unverified Checks

### 13.1 Why the two colab tests need CUDA in the current code

The tests inject `cuda_available=True` and fake models/ffmpeg. That satisfies the GPU preflight (`worker.py:691-696`) but does not make the embedding path CPU-safe:

- `WorkerClapEmbedder.ensure_loaded` resolves `device = cuda` from the injected flag (`worker.py:702-705`).
- The fake processor returns CPU tensors (`test_colab_pilot.py:122`), and `_FakeModel.to()` is a no-op (`:126-127`).
- `_embed_chunk` then executes `value.to(device)` for every input tensor (`worker.py:1027`). On a machine with a CUDA PyTorch build but no NVIDIA driver this raises `RuntimeError: Found no NVIDIA driver on your system`; the subsequent `torch.amp.autocast("cuda", ...)` path (`:1028-1029`) is also CUDA-dependent.

Therefore the failures are genuinely CUDA-related. Making the embed path fully device-injectable would touch `data/colab_pilot/*`, which is out of scope for Wave A. T0.0 uses a narrow `skipif` instead, with no assertion changes.

### 13.2 Checks that require the owner's environment

- The two tests above with a real CUDA device.
- Windows `msvcrt` file locking under the new bounded wait (`write_lock.py`).
- CLAP/CUDA paths, live `storage/` data, and the real browser UI (`bulkHeard`, blacklist UI) against a live catalog.

These are explicit completion checks, not silently accepted failures. Results must be recorded in the plan's execution log before the branch is marked Implemented.
