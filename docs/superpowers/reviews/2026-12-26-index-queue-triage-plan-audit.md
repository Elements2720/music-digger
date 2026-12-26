# Index Queue Preview & Pre-Index Triage — Plan & Spec Audit

- **Spec:** `docs/superpowers/specs/2026-12-26-index-queue-triage-design.md`
- **Plan:** `docs/superpowers/plans/2026-12-26-index-queue-triage.md`
- **Auditor:** Zero-context `research` subagent (`32578929-e0b5-4b1e-a110-145707cda03b`, `Model: pro`)

## Round 1 — `CHANGES_REQUIRED` (1 Critical / 5 Major / 10 Minor)

### Critical
- **C1 (`index_failures` missing data path):** Neither `Track`, `TrackDTO`, `IndexQueueArtistTracksResult`, nor `IndexQueueArtistTracksResponse` exposed `index_failures`. **Resolved:** Added `index_failure_counts: dict[str, int]` on `IndexQueueArtistTracksResponse`, populated via existing `track_repository.get_index_failure_counts(...)` (keeping `Track`/`TrackDTO`/`track_mapper.py` untouched).

### Major
- **M1 (`"acdc" -> "AC/DC"` normalization mismatch):** `_NON_WORD` replaces `/` with a space (`"ac dc"`), so `"acdc"` would fail. **Resolved:** Added space-stripped compact-key matching (`q_compact in ak.replace(" ", "")`) in `preview_index_queue` and tested both `"acdc"` and `"ac dc"`.
- **M2 (`api_fakes.py` mandatory):** `FakeTrackRepository.preview_index_queue` (`api_fakes.py:816-867`) is called via `**kwargs` in existing tests and would raise `TypeError`. **Resolved:** Marked `api_fakes.py` as required modify in Task 3 and expanded Task 3 verification to include `test_api_taste_and_likes.py`, `test_cli_commands.py`, and `test_job_manager.py`.
- **M3 (`["index-queue-artist-tracks"]` missing from `CATALOG_INVALIDATION_KEYS`):** **Resolved:** Nested track list query key under `["index-queue-preview", "artist-tracks", ...]` so `App.tsx`'s existing `["index-queue-preview"]` prefix automatically refreshes open track lists on terminal jobs.
- **M4 (`selectedIds` stale across artist/page changes):** **Resolved:** Clear `selectedIds` on `scopeKey`, `selectedArtist`, or `trackOffset` change, and disable row checkboxes while `active === true`.
- **M5 (`DeleteArtistResponse` lacks deleted IDs for store cleanup):** **Resolved:** Added `removeByArtist(artistName: string)` on `useCrateStore` and `usePlayerStore` (case-insensitive trimmed match, stopping playback if `current` matches).

### Minor
- **m1:** Prevent duplicate default page-1 fetch when expanded (`enabled: expanded && (debouncedArtistQuery.trim() !== "" || artistOffset > 0)`), reuse parent `indexPreview`, pass already-debounced payload.
- **m2:** Guard `instr(normalized_key, '|') > 1` and reuse `_HAS_LOCAL_SQL` in `_load_artist_catalog_stats`.
- **m3:** Load `liked_artist_keys` in `POST /api/catalog/index-preview/tracks` and move `_v_artists` / `_v_genres` onto `_IndexQueueScopeFields`.
- **m4:** Preserve caller height/font classes in `ConfirmActionButton` when armed.
- **m5:** Fixed inaccurate file paths/line ranges (`test_track_entities.py`, `analytics.py:579-621`, `manage_catalog.py:854-915`, `client.ts:378`, `Pipeline.tsx:523-582`).
- **m6:** Updated `export_openapi.py -o <tmp.json>` command (no `PYTHONPATH` needed, cross-platform).
- **m7:** Pass `"pre-index triage"` (plain space, avoiding double-encoding `%2B`) and match `/api/catalog/index-preview/tracks` before `/api/catalog/index-preview` in Vitest fetch mocks.
- **m8:** Clarified `blacklisted_count` counts unique normalized keys upserted, `ON CONFLICT(kind, normalized_key)`, single-chunk 500-ID API cap, and `delete_track`-matching non-transactionality.
- **m9:** Wrapped checkboxes in `44px` mobile `<label>` hit areas, added `min-w-0 break-words`, added `"AC/DC"` live-Uvicorn `%2F` test to Task 5 E2E, noted pre-existing `DELETE /catalog/artists/<anything>` `:path` behavior.
- **m10:** Noted `FakeBlacklistRepository.add` deduplicates by `normalized_key` without `kind` (latent fake quirk, no collision for `artist|title` vs `artist`).

## Round 2 — `APPROVED` (`0 Critical / 0 Major / 4 non-blocking notes`)
All 16 Round 1 findings (`C1`, `M1–M5`, `m1–m10`) verified resolved and internally consistent across Spec and Plan.

Non-blocking implementation notes:
1. `removeByArtist` currently matches `trim().toLowerCase()` (handles case/whitespace and `AC/DC`); optional NFD/punctuation folding can be added if accent parity is needed during Task 4.
2. Added `tests/domain/test_track_entities.py` to Task 1 Step 4 pytest command.
3. Corrected `playerStore.ts` `removeTrack` line range to `227-232`.
4. Ensure `ConfirmActionButton` armed state keeps sizing/font classes without letting `text-danger`/`btn-danger` override `btn-primary` foreground color.
