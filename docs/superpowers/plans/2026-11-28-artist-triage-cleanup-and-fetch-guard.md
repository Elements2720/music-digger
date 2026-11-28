# Artist Triage, Exact-Track Cleanup, Paginated Hub & Fetch Guard Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Execute Phases A -> B -> C -> D strictly in order; **DO NOT start Phase D (mass deletion API/UI activation) until Phase C's disposable proof suite passes 100%.**

**Goal:** Permanently close the fetch, seed-snowball, and indexing/Colab backlog leaks first; implement exact-track Cleanup Preview (identifying the exact `track_ids` to remove with SHA-256 `preview_digest` and outstanding Colab protection) plus a persisted, resumable chunked delete engine; prove via disposable storage tests that nothing outside preview is deleted, interrupted runs retry cleanly, and outstanding Colab work survives intact; and finally enable preview-bound mass deletion in API/UI alongside numbered Artists Hub pagination (`25–200` in Settings), inline `▶` Play audition, and removal of the dead `TRACKS` button.

**Architecture:** Clean Architecture dependencies point strictly inward (`presentation -> domain <- data`, wired solely in `backend/src/container.py`). Domain code (`backend/src/domain/`) uses Python stdlib only (AST-enforced). Data layer stores cleanup previews and execution state in SQLite (`cleanup_runs` + `cleanup_run_tracks`), reads unimported Colab exports from `.colab_pilot_manifests.json` via `IColabWorkTracker`, deletes LanceDB vectors *before* atomic SQLite track chunks, and runs SQLite `GROUP BY artist HAVING ...` filters for instant artist triage without loading vectors unless taste scoring is requested.

**Spec:** [docs/superpowers/specs/2026-11-28-artist-triage-cleanup-and-fetch-guard-design.md](file:///g:/AI/Projects/muisc-digger/docs/superpowers/specs/2026-11-28-artist-triage-cleanup-and-fetch-guard-design.md)

## Global Constraints

- `backend/src/domain/` MUST import only the Python standard library (no randomness, clocks, I/O, HTTP, SQLite, or LanceDB; `cd backend && uv run pytest tests/domain/test_domain_purity.py -q` must always pass).
- `presentation/` MUST never import concrete `data/` classes (`backend/src/container.py` is the sole Composition Root).
- Preserve backwards-compatible defaults on existing contracts (`list_artists_summary(..., min_year=...)`, `ITunesProvider.search_tracks`, `IndexCatalog.execute`, `BulkCleanupCriteria`) so existing tests stay green.
- Mass cleanup MUST NEVER delete audio files on disk (`local_path`), only LanceDB vector rows and SQLite metadata/seed rows.
- Never write to live `storage/app.db`, `storage/lancedb/`, or `storage/.colab_pilot_manifests.json` in automated tests or verification scripts; use `tmp_path` or `clone_disposable_snapshot` (`data.colab_pilot.benchmark`).

## Review Focus

- **Phase A closes BOTH `_search_all` AND `crawl_keyword` pre-filter snowballing:** Passing `snowball=False` in `FetchCatalogMetadata`, `FetchArtistTracks`, and `CrawlITunesSeeds` prevents Pop/Dancehall/Christian tracks returned by iTunes from poisoning `seed_artists` before genre, release-year, and `artist_matches_query` filters run.
- **Artist-level `HAVING` year bounds preserve active artists:** `artist_max_year=1999` checks `MAX(release_year) <= 1999` (`HAVING`), never `WHERE release_year <= 1999`, so `"Carl Cox"` (`1996–2025`) is never matched or deleted when purging pre-2000 artists, while track-level `min_year` continues to pass `test_taste_sort_preserves_order_applies_min_year_and_populates_sample`.
- **Exact `track_ids` preview + zero `normalized_key LIKE` ambiguity:** Preview resolves exact rows via chunked `WHERE artist IN (...)` (`<= 500` artists per query to stay well under SQLite variable limits), NEVER `normalized_key LIKE '<norm>|%'`, and computes `preview_digest = sha256(canonical sorted track_ids + artist_names + criteria)` in Domain.
- **Execution cannot delete outside the preview:** Persisted `cleanup_run_tracks(run_id, seq, track_id, artist)` freezes exact `track_ids` at preview time; execute validates `preview_id` + `preview_digest`, re-checks Colab/liked/local drift (failing closed with `409` on drift), and deletes exclusively `WHERE id IN (...)` over that frozen table — ignoring post-preview track insertions or punctuation-variant neighbor artists.
- **Vector-before-SQLite order makes retries exact:** `deleting_vectors` removes LanceDB rows in idempotent 500-ID chunks (`vector_cursor` persisted per chunk) *before* `deleting_tracks` runs atomic SQLite `DELETE FROM tracks ...` + `UPDATE cleanup_runs SET track_cursor = ...` inside one `SQLiteClient.transaction()`. Even an interruption mid-delete retains every `track_id` in `cleanup_run_tracks` and leaves zero orphaned vectors on retry.
- **Outstanding Colab protection:** `IColabWorkTracker` reads `.colab_pilot_manifests.json` (`protect_colab=True` default). Artists/tracks queued for pending Colab results are excluded from preview AND blocked from stale execute if exported between preview and execute (`bundle.py:748-760` never hits missing-ID errors).
- **Mandatory Phase C Gate:** Mass deletion endpoints and UI execute buttons remain unexposed until Task 8's disposable proof suite passes completely.

---

# PHASE A — Close Fetch, Seed & Backlog Leaks First

### Task 1: Domain Genre Guards, Name Junk Presets & Artist-Match Predicates

**Files:**
- Modify: `backend/src/domain/genres.py`
- Modify: `backend/tests/domain/test_genres.py`

**Interfaces:**
- Produces in `backend/src/domain/genres.py` (stdlib-only):
  - Expanded `NON_ELECTRONIC_BLOCKED_GENRE_TOKENS` adding `"dancehall"`, `"ccm"`, `"christian"`, `"bollywood"`, `"britpop"`, `"holiday"`, `"minimalism"`, `"karaoke"`, `"vocal jazz"`, `"pop punk"`, `"pop latino"`, `"worldwide"`, `"worship"`, `"lullaby"`.
  - `NON_CLUB_ARTIST_KEYWORDS: tuple[str, ...]` (`"white noise"`, `"sleep"`, `"meditation"`, `"yoga"`, `"relax"`, `"binaural"`, `"lullaby"`, `"orchestra"`, `"choir"`, `"symphony"`, `"worship"`, `"karaoke"`, `"tribute"`, `"soundtrack"`, `"podcast"`).
  - `NON_CLUB_TITLE_KEYWORDS: tuple[str, ...]` (`"slowed"`, `"reverb"`, `"8d audio"`, `"sped up"`, `"nightcore"`, `"karaoke"`).
  - `NamePatternPreset = Literal["none", "corrupted", "non_club_keywords", "slowed_slop", "all_junk"]`.
  - `is_corrupted_artist_name(name: str) -> bool` (unbalanced or stray `(`, `)`, `[`, `]`).
  - `artist_matches_name_pattern(artist: str, titles: Sequence[str], preset: NamePatternPreset) -> bool`.
  - `artist_matches_query(track_artist: str, track_title: str, query_artist: str) -> bool` (matches normalized exact key, collaborator split on `& , ; + | x feat/ft`, or remix credit in `track_title`; drops unrelated iTunes fuzzy hits like `"Colton Dixon"` for seed `"Time"`).
  - `track_matches_genre_guard(genre, *, allowed_genres=(), electronic_only=False, allow_missing_genre=True) -> bool` (keeps `allow_missing_genre=True` default for backwards compatibility).

- [ ] **Step 1: Write failing unit tests in `backend/tests/domain/test_genres.py`**

```python
from domain.genres import (
    artist_matches_name_pattern,
    artist_matches_query,
    is_corrupted_artist_name,
    track_matches_genre_guard,
)


def test_electronic_only_blocks_dancehall_christian_and_optional_blank() -> None:
    assert not track_matches_genre_guard("Modern Dancehall", electronic_only=True)
    assert not track_matches_genre_guard("African Dancehall", electronic_only=True)
    assert not track_matches_genre_guard("CCM", electronic_only=True)
    assert not track_matches_genre_guard("Holiday", electronic_only=True)
    assert track_matches_genre_guard(None, electronic_only=True)
    assert not track_matches_genre_guard(
        None, electronic_only=True, allow_missing_genre=False
    )


def test_corrupted_and_non_club_name_presets() -> None:
    assert is_corrupted_artist_name("Fur] [Mixed")
    assert is_corrupted_artist_name("Kimbra) [ARTBAT")
    assert not is_corrupted_artist_name("DJ Koze")
    assert not is_corrupted_artist_name("KAS:ST")
    assert artist_matches_name_pattern(
        "Salvatore Accardo & English Chamber Orchestra", (), "non_club_keywords"
    )
    assert artist_matches_name_pattern(
        "Arya", ("One Of The Girls (Slowed + Reverb)",), "slowed_slop"
    )
    assert artist_matches_name_pattern("Fur] [Mixed", (), "all_junk")
    assert not artist_matches_name_pattern(
        "Enrico Sangiuliano", ("Moon Rocks",), "all_junk"
    )


def test_artist_matches_query_accepts_collabs_and_remix_rejects_unrelated() -> None:
    assert artist_matches_query("Solomun", "Night Drive", "Solomun")
    assert artist_matches_query("Solomun & Tale Of Us", "Monument", "Tale Of Us")
    assert artist_matches_query("Dua Lipa", "Houdini (Adam Beyer Remix)", "Adam Beyer")
    assert not artist_matches_query("Colton Dixon", "Through All of It", "Time")
    assert not artist_matches_query("Armin Van Buuren", "Blah", "Tiësto")
```

- [ ] **Step 2: Run test to verify failure**
  Run: `cd backend && uv run pytest tests/domain/test_genres.py -v`
  Expected: FAIL (`ImportError`).

- [ ] **Step 3: Implement predicates & blocked tokens in `backend/src/domain/genres.py`**
  Implement the constants, `is_corrupted_artist_name`, `artist_matches_name_pattern`, `artist_matches_query` (using `normalize_artist_key` from `._validation` and stdlib `re`), and `allow_missing_genre` parameter.

- [ ] **Step 4: Run tests & AST purity check**
  Run: `cd backend && uv run pytest tests/domain/test_genres.py tests/domain/test_domain_purity.py -v`
  Expected: PASS.

- [ ] **Step 5: Commit**
  `git commit -m "feat(domain): add strict artist-match, junk name presets, and tighter genre blocks"`

---

### Task 2: Fix `artist_parser.py`, Defer `ITunesProvider` Snowballing & Harden `SQLiteSeedRepository`

**Files:**
- Modify: `backend/src/data/datasources/remote/artist_parser.py`
- Modify: `backend/src/data/datasources/remote/itunes_provider.py`
- Modify: `backend/src/domain/interfaces/repositories.py` (`ISeedRepository`)
- Modify: `backend/src/data/repositories/seed_repository.py`
- Modify: `backend/src/presentation/api/schemas.py` (`SeedPurgeRequest`)
- Modify: `backend/src/presentation/api/routes/catalog.py` (`/api/catalog/seeds/purge`)
- Modify: `backend/src/presentation/cli/commands.py` (`seeds-purge --malformed`)
- Modify: `backend/tests/data/test_artist_parser.py`
- Modify: `backend/tests/data/test_itunes_provider.py`
- Modify: `backend/tests/data/test_sqlite_seed_repository.py`
- Modify: `backend/tests/presentation/api_fakes.py` & `backend/tests/presentation/test_api_routes.py`

**Interfaces:**
- `parse_collaborators(artist_name: str, track_title: str = "") -> tuple[str, ...]`:
  - Extracts balanced `(...)` and `[...]` groups independently without bleeding across adjacent `)`/`[` boundaries.
  - Treats `"with"` as a feature delimiter ONLY inside brackets (`Track (with Guest)` -> `("Guest",)`), never in free titles (`Dancing with Her` -> `()`).
  - Drops any candidate containing stray `(`, `)`, `[`, `]` and filters `_GENERIC_NAMES` (`"single"`, `"extended"`, `"original"`, `"radio"`, `"club"`, `"mixed"`, `"instrumental"`, `"acoustic"`, `"live"`, `"dub"`, `"version"`, `"remaster"`, `"remastered"`).
- `ITunesProvider`:
  - `list_artist_tracks(artist_name, *, limit=50, snowball: bool = True)` & `crawl_keyword(keyword, *, limit=200, expand_compilations=True, snowball: bool = True)` forward `snowball` through `_search_all(...)` so raw unfiltered API hits do not write seeds prematurely when `snowball=False`.
  - Public `async def discover_from_tracks(self, tracks: Sequence[Track], *, seed_name: str | None = None, electronic_only_seeds: bool = False) -> None` lets use cases run collaborator discovery ONLY on clean surviving tracks and optionally drop `category="general"` seeds.
- `ISeedRepository`:
  - `list_by_status(status: str, limit: int = 100, *, category: str | None = None, exclude_malformed: bool = False)` (backward-compatible keyword-only options).
  - `async def purge_malformed_seeds(self, *, status: str | None = "pending") -> int`.
- `SQLiteSeedRepository`:
  - `_DISCOVERY_SQL` caps `general` priority at `0.55` so non-electronic seeds cannot climb to `1.0`.
  - Implements `category` / `exclude_malformed` filtering in `list_by_status` and `purge_malformed_seeds`.
- API `SeedPurgeRequest` (`malformed_only: bool = False`) + CLI `seeds-purge --malformed`.

- [ ] **Step 1: Write failing tests in `test_artist_parser.py`, `test_itunes_provider.py`, `test_sqlite_seed_repository.py`, and `test_api_routes.py`**
  - Parser: `"Title (feat. Fur) [Mixed]"` -> `("Solomun", "Fur")`; `"Dancing with Her"` -> `("Solomun",)`; `"Song - Single"` -> `("Solomun",)`; `"Title (Original Mix) [Club Mix]"` -> `("Solomun",)`.
  - iTunes provider: `list_artist_tracks("Solomun", snowball=False)` and `crawl_keyword("techno", snowball=False)` produce `seed_repository.discovery_calls == []`, while `discover_from_tracks(clean_tracks, seed_name="Solomun", electronic_only_seeds=True)` records only electronic seeds.
  - Seed repo: `record_discovery` caps repeated `general` seeds at `<= 0.55`; `list_by_status("pending", category="electronic", exclude_malformed=True)` excludes `general` and `Fur] [Mixed`; `purge_malformed_seeds()` deletes only malformed seeds.
  - API: `POST /api/catalog/seeds/purge` with `{"status": "pending", "malformed_only": true}` returns `{"purged": N}`.

- [ ] **Step 2: Run tests to verify failure**
  Run: `cd backend && uv run pytest tests/data/test_artist_parser.py tests/data/test_itunes_provider.py tests/data/test_sqlite_seed_repository.py -v`
  Expected: FAIL.

- [ ] **Step 3: Implement parser, provider, repository, and purge endpoint changes**
  Update `artist_parser.py`, `itunes_provider.py`, `domain/interfaces/repositories.py`, `seed_repository.py`, `schemas.py`, `routes/catalog.py`, `api_fakes.py`, and `commands.py`.

- [ ] **Step 4: Run data, purity, and API seed tests**
  Run: `cd backend && uv run pytest tests/domain/test_domain_purity.py tests/data/test_artist_parser.py tests/data/test_itunes_provider.py tests/data/test_sqlite_seed_repository.py tests/presentation/test_api_routes.py -k "purge or artist_parser or itunes or seed" -v`
  Expected: PASS.

- [ ] **Step 5: Commit**
  `git commit -m "fix(crawler): prevent corrupted seeds, cap general priority, and defer iTunes snowballing"`

---

### Task 3: Enforce Fetch Identity/Genre Guards Across Use Cases, JobManager, CLI & UI

**Files:**
- Modify: `backend/src/domain/use_cases/fetch_catalog_metadata.py`
- Modify: `backend/src/domain/use_cases/fetch_artist_tracks.py`
- Modify: `backend/src/domain/use_cases/crawl_itunes_seeds.py`
- Modify: `backend/src/presentation/api/job_manager.py`
- Modify: `backend/src/presentation/cli/commands.py`
- Modify: `frontend/src/views/pipelineParams.ts`
- Modify: `frontend/src/views/Library.tsx` (`startFetch`, `ArtistModal.fetchMore`, `SeedsBlacklist` purge malformed button)
- Modify: `backend/tests/domain/test_use_cases.py`, `backend/tests/domain/test_fetch_artist_tracks.py`, `backend/tests/domain/test_crawl_itunes_seeds.py`
- Modify: `backend/tests/presentation/test_job_manager.py` (or `test_api_routes.py`), `frontend/tests/pipelineParams.test.ts`

**Interfaces:**
- `FetchCatalogMetadata.execute(...)`: adds `strict_artist_match: bool = True`, `electronic_seeds_only: bool = True`, `allow_missing_genre: bool = True`. Calls `list_by_status(..., category="electronic" if electronic_seeds_only else None, exclude_malformed=True)` (signature-checked helper for compatibility with minimal fakes), invokes `list_artist_tracks(..., snowball=False)`, applies `artist_matches_query` + `track_matches_year` + `track_matches_genre_guard` BEFORE saving and BEFORE `discover_from_tracks(kept_tracks, seed_name=seed.name, electronic_only_seeds=electronic_only or bool(allowed_genres))`.
- `FetchArtistTracks.execute(...)`: adds `strict_artist_match: bool = True`, `allow_missing_genre: bool = True`; passes `snowball=False` and runs `discover_from_tracks` strictly after filtering.
- `CrawlITunesSeeds.execute(...)`: adds optional `electronic_only: bool = True`, `allowed_genres: Sequence[str] = ()`, `min_year: int | None = None`, `allow_missing_genre: bool = True`; passes `snowball=False` when supported by provider and filters tracks through year/genre guards before saving tracks or recording seeds (notice `allow_missing_genre=True` keeps existing genre-less unit test tracks in `test_crawl_itunes_seeds.py` green while blocking Pop/Christian/Dancehall).
- `JobManager` (`_validate_fetch_metadata`, `_validate_fetch_artist`, `_validate_crawl_seeds`), CLI commands, `frontend/src/views/pipelineParams.ts`, and `Library.tsx` (`startFetch`, `ArtistModal.fetchMore`) default `electronic_only: true`, `strict_artist_match: true`, `electronic_seeds_only: true`, and expose `allowed_genres`. Also add `PURGE MALFORMED )[` button in `SeedsBlacklist` (`Library.tsx`).

- [ ] **Step 1: Write failing use-case and frontend param tests**
  - `test_fetch_catalog_metadata_drops_unrelated_artists_and_skips_general_corrupted_seeds`
  - `test_fetch_artist_tracks_strict_artist_match_and_post_filter_snowball`
  - `test_crawl_itunes_seeds_filters_non_electronic_tracks_before_seed_discovery`
  - `pipelineParams.test.ts`: asserts `fetch-metadata` and `fetch-artist` defaults set `electronic_only: true` and `strict_artist_match: true`.

- [ ] **Step 2: Run domain & frontend param tests to verify failure**
  Run: `cd backend && uv run pytest tests/domain/test_use_cases.py tests/domain/test_fetch_artist_tracks.py tests/domain/test_crawl_itunes_seeds.py -v`
  Expected: FAIL on new assertions.

- [ ] **Step 3: Implement strict fetch guards and UI/CLI defaults**
  Update use cases, `job_manager.py`, `commands.py`, `pipelineParams.ts`, and fetch modals / seed purge button in `Library.tsx`.

- [ ] **Step 4: Run backend & frontend tests**
  Run: `cd backend && uv run pytest tests/domain/ tests/presentation/ -v`
  Run: `cd frontend && npm run build && node --experimental-strip-types --test tests/pipelineParams.test.ts`
  Expected: PASS.

- [ ] **Step 5: Commit**
  `git commit -m "fix(fetch): enforce strict artist match, electronic defaults, and post-filter snowballing"`

---

### Task 4: Backlog Leaks — Optional Genre & Release-Year Gates on `IndexCatalog` & Colab Export

**Files:**
- Modify: `backend/src/domain/interfaces/repositories.py` (`list_index_candidates_page` optional `min_year: int | None = None, allowed_genres: Sequence[str] = (), electronic_only: bool = False, allow_missing_genre: bool = True`)
- Modify: `backend/src/data/repositories/track_repository.py` (`list_index_candidates_page`)
- Modify: `backend/src/domain/use_cases/index_catalog.py` (`_CandidateSource`, `IndexCatalog.execute`)
- Modify: `backend/src/data/colab_pilot/bundle.py` (`export_upload_bundle_from_repo` & candidate counting)
- Modify: `backend/src/container.py` (`pilot_export_upload_bundle` & `pilot_status` pass-through)
- Modify: `backend/src/presentation/api/routes/pilot.py` & `schemas.py`
- Modify: `backend/src/presentation/api/job_manager.py` & `backend/src/presentation/cli/commands.py` (`index` params)
- Modify: `frontend/src/views/pipelineParams.ts`, `frontend/src/views/Pipeline.tsx`, `frontend/src/api/client.ts`, `frontend/src/types/apiTypes.ts`
- Modify: `backend/tests/domain/test_index_catalog.py`, `backend/tests/data/test_track_repository.py`, `backend/tests/data/test_colab_pilot.py`, `backend/tests/presentation/test_api_routes.py`, `frontend/tests/pipelineParams.test.ts`

**Interfaces:**
- All new filter args (`min_year=None`, `allowed_genres=()`, `electronic_only=False`, `allow_missing_genre=True`) default to off/permissive so existing tests and callers remain unchanged.
- When supplied, `list_index_candidates_page`, `IndexCatalog`, and `export_upload_bundle_from_repo` filter candidates cleanly while preserving keyset cursor progression (`after_id` / `idx_tracks_unembedded_queue`), allowing users to keep multi-genre artists (`Moby`, `Armin van Buuren`) without indexing or exporting their pre-2000 or non-techno backlog tracks.

- [ ] **Step 1: Write failing tests for pre-index and Colab export year/genre filtering**
  - Domain (`test_index_catalog.py`), SQLite keyset pagination (`test_track_repository.py`), Colab bundle export (`test_colab_pilot.py`), API (`test_api_routes.py`), and `pipelineParams.test.ts`.

- [ ] **Step 2: Run tests to verify failure**
  Run: `cd backend && uv run pytest tests/domain/test_index_catalog.py tests/data/test_colab_pilot.py -k "filter or genre or year" -v`
  Expected: FAIL.

- [ ] **Step 3: Implement backlog filters in repository, `IndexCatalog`, `bundle.py`, API, CLI & Pipeline UI**

- [ ] **Step 4: Run tests**
  Run: `cd backend && uv run pytest tests/domain/ tests/data/test_track_repository.py tests/data/test_colab_pilot.py tests/presentation/ -v`
  Run: `cd frontend && npm run build && node --experimental-strip-types --test tests/*.test.ts`
  Expected: PASS.

- [ ] **Step 5: Commit**
  `git commit -m "feat(backlog): add optional genre and release-year filters to local index and Colab export"`

---

# PHASE B — Exact-Track Cleanup Preview, Colab Protection & Retryable Run Engine

### Task 5: Domain Exact-Track Preview, Colab Protection & Cleanup Run Contracts

**Files:**
- Modify: `backend/src/domain/entities/analytics.py` (`ArtistSummary.sample_preview_url`)
- Modify: `backend/src/domain/interfaces/repositories.py` (`ITrackRepository` extensions + `IColabWorkTracker` + `ICleanupRunRepository` & immutable dataclasses)
- Modify: `backend/src/domain/use_cases/manage_catalog.py` (`BulkCleanupCriteria`, `CleanupTrackSample`, `BulkCleanupPreview` with `exact_track_ids` & `preview_digest`, `CleanupRunResult`, `preview_bulk_cleanup`, `prepare_cleanup_preview`, `execute_cleanup_run`, `retry_cleanup_run`)
- Modify: `backend/tests/domain/test_manage_catalog.py`

**Interfaces:**
- `ArtistSummary` adds `sample_preview_url: str | None = None`.
- `ITrackRepository` adds:
  - `list_artists_summary(...)` optional kwargs: `genres: Sequence[str] = ()`, `genre_mode: GenreMatchMode = "any"`, `artist_min_year: int | None = None`, `artist_max_year: int | None = None`, `include_unknown_year: bool = False`, `indexed_status: IndexedStatus = "all"`, `max_tracks: int | None = None`, `name_pattern: NamePatternPreset = "none"` (keeps existing `min_year: int | None = None` unchanged).
  - `list_track_refs_for_artists(artists: Sequence[str], *, batch_size: int = 500) -> Sequence[Track]` (exact `artist IN (...)` match).
  - `delete_vectors_by_ids(track_ids: Sequence[str]) -> int`.
  - `delete_sqlite_tracks_by_ids(track_ids: Sequence[str]) -> int`.
  - `count_tracks_by_artists(artists: Sequence[str]) -> dict[str, int]`.
- `IColabWorkTracker` (ABC in `domain/interfaces/repositories.py`):
  - `async def list_outstanding_track_ids(self) -> frozenset[str]: ...`
- `ICleanupRunRepository` (ABC + frozen dataclasses `CleanupRunRecord`, `CleanupRunTrackEntry` in `domain/interfaces/repositories.py`):
  - `save_preview(*, preview_digest: str, criteria_json: str, blacklist_artists: bool, track_entries: Sequence[tuple[str, str]]) -> CleanupRunRecord`
  - `get_run(run_id: str) -> CleanupRunRecord | None`
  - `get_latest_run(*, statuses: Sequence[str] = ()) -> CleanupRunRecord | None`
  - `list_run_tracks(run_id: str, *, offset: int = 0, limit: int = 100) -> tuple[CleanupRunTrackEntry, ...]`
  - `mark_phase(run_id: str, status: str, *, error_message: str | None = None) -> None`
  - `advance_vector_cursor(run_id: str, cursor: int) -> None`
  - `delete_sqlite_chunk_and_advance_cursor(run_id: str, track_ids: Sequence[str], new_cursor: int) -> int`
  - `mark_completed(run_id: str, *, tracks_deleted: int, artists_deleted: int, artists_blacklisted: int) -> CleanupRunRecord`
- `BulkCleanupCriteria`:
  - `max_taste_percent`, `taste_mode`, `include_unindexed`, `genre`, `genres`, `genre_mode`, `source`, `min_year`, `max_year`, `include_unknown_year`, `indexed_status`, `max_tracks`, `name_query`, `name_pattern`, `protect_liked: bool = True`, `protect_local: bool = True`, `protect_colab: bool = True`.
- `BulkCleanupPreview`:
  - `preview_id: str | None`, `preview_digest: str`, `artist_count: int`, `track_count: int`, `exact_track_ids: tuple[str, ...]`, `artist_names: tuple[str, ...]`, `sample_tracks: tuple[CleanupTrackSample, ...]`, `sample_artists: tuple[ArtistSummary, ...]`, `skipped_count: int`, `protected_colab_tracks: int = 0`, `protected_colab_artists: int = 0`.
  - Pure stdlib `hashlib.sha256` computes `preview_digest` from sorted `exact_track_ids` + `artist_names` (no randomness/clocks in `domain/`).
- `ManageCatalog`:
  - `preview_bulk_cleanup` resolves matching artists (`protect_liked`, `protect_local`, `protect_colab` via `IColabWorkTracker`), fetches exact `Track` rows via `list_track_refs_for_artists`, asserts none are in `outstanding_colab_ids`, returns exact sorted `exact_track_ids` + `preview_digest` + up to 50 `sample_tracks`.
  - `prepare_cleanup_preview` runs `preview_bulk_cleanup` and stores the frozen manifest via `ICleanupRunRepository.save_preview`.
  - `list_preview_tracks(preview_id, *, offset=0, limit=100)` reads `ICleanupRunRepository.list_run_tracks(...)` and hydrates exact `CleanupTrackSample` rows via `ITrackRepository.get_many(...)` (100 IDs max per page).
  - `execute_cleanup_run(preview_id, *, expected_preview_digest, blacklist=True)` + `retry_cleanup_run(run_id)`: verifies digest, verifies zero safety drift (`get_many` for local/liked + `IColabWorkTracker` for newly exported Colab tracks), deletes vectors BEFORE SQLite rows in tracked 500-ID chunks, prunes/blacklists ONLY artists reaching `count_tracks_by_artists(...) == 0`, and resumes cleanly on retry.
  - Legacy `execute_bulk_cleanup(criteria, *, blacklist=True)` is updated to delete `preview.exact_track_ids` via `delete_by_ids` (never `delete_by_artists` / `normalized_key LIKE`) and only prunes seeds/blacklists zero-remaining-track artists.

- [ ] **Step 1: Write failing domain tests in `backend/tests/domain/test_manage_catalog.py`**
  1. `test_preview_returns_exact_track_ids_deterministic_digest_and_sample_tracks`
  2. `test_preview_protects_outstanding_colab_tracks_and_artists`
  3. `test_execute_run_rejects_mismatched_digest_and_post_preview_colab_drift`
  4. `test_execute_run_deletes_only_frozen_preview_ids_and_retries_mid_vector_and_mid_sqlite`
  5. `test_bulk_cleanup_pre_2000_uses_artist_max_year_and_genre_modes_without_global_taste`

- [ ] **Step 2: Run tests to verify failure**
  Run: `cd backend && uv run pytest tests/domain/test_manage_catalog.py -v`
  Expected: FAIL.

- [ ] **Step 3: Implement domain entities, interfaces & `ManageCatalog` preview/run orchestration**

- [ ] **Step 4: Run all domain tests & AST purity check**
  Run: `cd backend && uv run pytest tests/domain/ -v`
  Expected: PASS (0 purity violations).

- [ ] **Step 5: Commit**
  `git commit -m "feat(domain): add exact-track cleanup preview, Colab protection, and resumable run contract"`

---

### Task 6: SQLite Artist Aggregate Filtering, `sample_preview_url`, Exact Track Lookup & `ColabManifestTracker`

**Files:**
- Modify: `backend/src/data/repositories/track_repository.py`
- Modify: `backend/src/data/colab_pilot/bundle.py` (`list_outstanding_colab_track_ids` + `ColabManifestTracker`)
- Modify: `backend/tests/data/test_track_repository.py`
- Modify: `backend/tests/data/test_colab_pilot.py`

**Interfaces:**
- `HybridTrackRepository.list_artists_summary(...)` evaluates `_artist_having_clauses(...)` in single-pass SQLite (`genres` + `genre_mode="any"|"only"|"none"`, `artist_min_year`, `artist_max_year`, `include_unknown_year`, `indexed_status`, `max_tracks`, `name_pattern`), adds `sample_preview_url` (projecting preview/local audio marker cleanly inside `MIN(id || char(31) || ...)`), supports sorts `"tracks_asc"`, `"year_asc"`, `"year_desc"`, and skips global taste scoring unless `include_taste=True` or taste sort.
- `HybridTrackRepository.list_track_refs_for_artists(artists, *, batch_size=500)` uses exact parameterized `WHERE artist IN (...)` chunks (`<= 500` per batch; NEVER `normalized_key LIKE`), sorted by `id ASC`.
- `HybridTrackRepository.delete_vectors_by_ids(track_ids)`, `delete_sqlite_tracks_by_ids(track_ids)`, and `count_tracks_by_artists(artists)` provide crisp split primitives without dropping vector/SQLite consistency.
- `ColabManifestTracker(IColabWorkTracker)` in `bundle.py` reads `.colab_pilot_manifests.json` in `storage_dir` and collects all `track_id`s from outstanding (exported, not yet imported) batches so active Colab exports are protected.

- [ ] **Step 1: Write failing repository & Colab tracker tests**
  - `test_list_artists_summary_aggregate_date_genre_modes_indexed_and_junk`
  - `test_list_track_refs_for_artists_ignores_punctuation_neighbors_and_chunks_over_500`
  - `test_colab_manifest_tracker_returns_unimported_ids_and_clears_after_import`

- [ ] **Step 2: Run tests to verify failure**
  Run: `cd backend && uv run pytest tests/data/test_track_repository.py tests/data/test_colab_pilot.py -k "aggregate_date or punctuation_neighbors or manifest_tracker" -v`
  Expected: FAIL.

- [ ] **Step 3: Implement SQLite repository extensions & `ColabManifestTracker`**

- [ ] **Step 4: Run tests**
  Run: `cd backend && uv run pytest tests/data/test_track_repository.py tests/data/test_colab_pilot.py -v`
  Expected: PASS.

- [ ] **Step 5: Commit**
  `git commit -m "feat(data): implement SQLite artist aggregate filters, exact track lookup, and Colab tracker"`

---

### Task 7: Persisted Resumable Cleanup Run Repository & Container Wiring

**Files:**
- Modify: `backend/src/data/datasources/local/sqlite_client.py` (add `cleanup_runs` + `cleanup_run_tracks` tables + indexes to `SCHEMA`)
- Create: `backend/src/data/repositories/cleanup_run_repository.py` (`SQLiteCleanupRunRepository`)
- Modify: `backend/src/container.py` (wire `colab_work_tracker` + `cleanup_run_repository` into `ManageCatalog`)
- Create: `backend/tests/data/test_cleanup_run_repository.py`

**Interfaces:**
- `SCHEMA` in `sqlite_client.py`:
  - `cleanup_runs(run_id TEXT PRIMARY KEY, preview_digest TEXT NOT NULL, criteria_json TEXT NOT NULL, status TEXT NOT NULL, blacklist_artists INTEGER NOT NULL DEFAULT 1, total_tracks INTEGER NOT NULL, total_artists INTEGER NOT NULL, vector_cursor INTEGER NOT NULL DEFAULT 0, track_cursor INTEGER NOT NULL DEFAULT 0, tracks_deleted_count INTEGER NOT NULL DEFAULT 0, artists_deleted_count INTEGER NOT NULL DEFAULT 0, artists_blacklisted_count INTEGER NOT NULL DEFAULT 0, error_message TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)`
  - `cleanup_run_tracks(run_id TEXT NOT NULL REFERENCES cleanup_runs(run_id) ON DELETE CASCADE, seq INTEGER NOT NULL, track_id TEXT NOT NULL, artist TEXT NOT NULL, PRIMARY KEY (run_id, seq))` + `idx_cleanup_run_tracks_run_id_id` on `(run_id, track_id)`.
- `SQLiteCleanupRunRepository`:
  - Implements `ICleanupRunRepository` cleanly.
  - `save_preview(...)` prunes older unstarted `status = 'previewed'` rows (>3 most recent or superseded previews) so repeated interactive previews do not accumulate stale blobs, inserts `cleanup_runs` + bulk `executemany` into `cleanup_run_tracks` in ONE transaction.
  - `delete_sqlite_chunk_and_advance_cursor(run_id, track_ids, new_cursor)` deletes `tracks` by exact `id IN (...)` AND updates `track_cursor` + `tracks_deleted_count` inside ONE `self._sqlite.transaction()`.
  - `mark_completed(...)` updates final counters and purges heavyweight `cleanup_run_tracks` rows for that `run_id` while retaining the summary row.

- [ ] **Step 1: Write failing tests in `backend/tests/data/test_cleanup_run_repository.py`**
  Verify preview persistence, paginated `list_run_tracks`, atomic rollback if chunk delete raises inside transaction (both `tracks` and `track_cursor` stay at pre-chunk state!), cursor progression on retry, and completion cleanup of `cleanup_run_tracks`.

- [ ] **Step 2: Run tests to verify failure**
  Run: `cd backend && uv run pytest tests/data/test_cleanup_run_repository.py -v`
  Expected: FAIL.

- [ ] **Step 3: Implement `cleanup_runs` schema, `SQLiteCleanupRunRepository`, and `container.py` wiring**

- [ ] **Step 4: Run cleanup run repo & SQLite client tests**
  Run: `cd backend && uv run pytest tests/data/test_cleanup_run_repository.py tests/data/test_sqlite_client.py tests/domain/test_domain_purity.py -v`
  Expected: PASS.

- [ ] **Step 5: Commit**
  `git commit -m "feat(data): add transactional cleanup_runs manifest store and container DI wiring"`

---

# PHASE C — Mandatory Disposable Verification Gate Before Enabling Mass Deletion

### Task 8: Disposable SQLite + LanceDB + Colab Proof Suite (HARD GATE)

> **GATE RULE:** Mass deletion API routes (`POST /api/catalog/artists/bulk-cleanup`, `/retry`), CLI `bulk-cleanup`, and frontend Confirm Delete buttons MUST NOT be enabled until every test in this task runs against real SQLite + real LanceDB + real Colab manifests in isolated `tmp_path` storage and passes 100%.

**Files:**
- Create: `backend/tests/data/test_cleanup_disposable_proof.py`

**Proof Scenarios Implemented & Verified Against Real SQLite + LanceDB + `bundle.py`:**
1. **`test_disposable_proof_nothing_outside_preview_can_be_deleted`:**
   - Spins up disposable `SQLiteClient` + `LanceDBClient` + `HybridTrackRepository` + `SQLiteSeedRepository` + `SQLiteBlacklistRepository` + `SQLiteLikedArtistRepository` + `SQLiteCleanupRunRepository` + `ManageCatalog` in `tmp_path` (checked with `refuse_live_storage`).
   - Seeds:
     - Matching target tracks (embedded in LanceDB + unindexed) for `"DJ Alpha"` and `"Legacy 1995"`,
     - Punctuation-variant neighbor artist `"DJ Alpha!"` (NOT matching criteria, embedded + unindexed — reproduces the old `normalized_key LIKE` leak),
     - Mixed-year active artist `"Carl Cox"` (`1996` + `2025`, embedded),
     - Liked artist (`"Liked Gem"`) & local-path track (`"Local Hero"`).
   - Prepares Cleanup Preview (`max_year=1999` / `genres=["Dance"], genre_mode="only"` / `name_pattern` combinations): asserts `preview.exact_track_ids` matches ONLY expected target tracks.
   - Mutates catalog **after** preview by inserting `"Late Addition"` (a matching track!) + verifies tampering with `preview_digest` raises an error deleting 0 rows.
   - Executes cleanup against `(preview_id, preview_digest)`:
     - Asserts SQLite `tracks` and LanceDB `track_vectors` removed **100%** of `preview.exact_track_ids`.
     - Asserts `"DJ Alpha!"`, `"Carl Cox"`, `"Liked Gem"`, `"Local Hero"`, AND `"Late Addition"` all remain intact in BOTH SQLite AND LanceDB (`vectors.count()` + `search()` verify).
2. **`test_disposable_proof_interrupted_operation_retries_to_exact_completion`:**
   - **Sub-case A (Mid-LanceDB failure):** Wraps `LanceDBClient.delete_ids` to succeed on chunk 1 and raise `RuntimeError("disk full")` on chunk 2 (>500 previewed embedded tracks). Asserts `cleanup_runs.status == "failed"`, partial vector deletion saved via `vector_cursor`, and SQLite `tracks` still untouched. Clears fault and runs `retry_cleanup_run(run_id)`: asserts convergence to `status == "completed"`, `0` orphaned vectors in LanceDB, `0` target tracks in SQLite, non-previewed tracks preserved.
   - **Sub-case B (Mid-SQLite failure):** Wraps `delete_sqlite_chunk_and_advance_cursor` to commit chunk 1 and raise `RuntimeError("interrupted")` on chunk 2. Asserts exact partial `track_cursor` and preserved remaining manifest rows in `cleanup_run_tracks`. Clears fault and runs `retry_cleanup_run(run_id)`: asserts exact completion (`tracks_deleted == total_tracks`), seeds pruned, blacklist populated ONLY for zero-remaining-track artists, and second `retry_cleanup_run(run_id)` is a safe idempotent no-op.
3. **`test_disposable_proof_outstanding_colab_work_is_preserved_end_to_end`:**
   - Seeds disposable SQLite + LanceDB with unindexed tracks matching cleanup criteria (e.g. `1995` / `"Dance"`-only), exports an upload bundle using real `export_upload_bundle_from_repo(...)` producing `.colab_pilot_manifests.json`.
   - Prepares Cleanup Preview (`protect_colab=True`): asserts `preview.protected_colab_tracks > 0` and zero exported Colab track IDs appear in `preview.exact_track_ids`.
   - Executes cleanup on non-Colab matching tracks; asserts all outstanding Colab track IDs stay in SQLite.
   - Also tests dynamic Colab drift: prepares preview *before* an export, exports a track to Colab *between* preview and execute, and asserts `execute_cleanup_run` rejects with drift error (`0` deletions).
   - Completes mock/worker Colab results for the exported bundle and runs real `import_results_bundle_to_repo(...)`: asserts **import succeeds cleanly** with no missing-track error (`bundle.py:748-760`) and vectors become searchable in LanceDB.
   - Re-runs preview after Colab import finishes: asserts `protected_colab_tracks == 0`.

- [ ] **Step 1: Write `backend/tests/data/test_cleanup_disposable_proof.py`**

- [ ] **Step 2: Run the disposable proof suite & verify 100% pass (HARD GATE)**
  Run: `cd backend && uv run pytest tests/data/test_cleanup_disposable_proof.py -v`
  Expected: ALL 3 proof suites PASS with 0 failures, 0 skipped assertions, and 0 writes outside `tmp_path`.

- [ ] **Step 3: Commit**
  `git commit -m "test(proof): prove exact preview scope, retryability, and Colab preservation on disposable storage"`

---

# PHASE D — Enable Mass Deletion API/CLI/UI + Settings + Paginated Artists Hub

### Task 9: Enable Preview-Bound Cleanup API Routes, Exact Track Paging, Retry Endpoint & CLI

> **Prerequisite:** Task 8 PASS verified.

**Files:**
- Modify: `backend/src/presentation/api/schemas.py`
- Modify: `backend/src/presentation/api/routes/catalog.py`
- Modify: `backend/src/presentation/cli/commands.py` (`bulk-cleanup` command preview-first & retry options)
- Modify: `backend/tests/presentation/api_fakes.py`
- Modify: `backend/tests/presentation/test_api_routes.py`

**Interfaces:**
- `GET /api/catalog/artists`: adds query params `genres`, `genre_mode`, `artist_min_year`, `artist_max_year`, `include_unknown_year`, `indexed_status`, `max_tracks`, `name_pattern`. `artist_summary_payload` adds `sample_preview_url` (mapping local tracks cleanly to `/api/catalog/tracks/{id}/audio` when `preview_url` is absent).
- `POST /api/catalog/artists/bulk-cleanup/preview`: calls `manage_catalog.prepare_cleanup_preview(criteria)` and returns `preview_id`, `preview_digest`, `artist_count`, `track_count` (exact), `sample_tracks` (`CleanupTrackSample` items), `sample_artists`, `skipped_count`, `protected_colab_tracks`, `protected_colab_artists`.
- `GET /api/catalog/artists/bulk-cleanup/previews/{preview_id}/tracks?offset=0&limit=100`: calls `manage_catalog.list_preview_tracks(preview_id, offset=offset, limit=limit)` and returns `{ "preview_id", "total": run.total_tracks, "offset", "limit", "tracks": [...] }` so users can audit every exact track before confirming!
- `POST /api/catalog/artists/bulk-cleanup`: **REQUIRES `preview_id` and `preview_digest`** (`BulkCleanupExecuteRequest`); delegates to `manage_catalog.execute_cleanup_run(...)`, returning `409 Conflict` if digest mismatches or catalog drifted (liked/local/Colab protected since preview).
- `GET /api/catalog/artists/bulk-cleanup/runs/latest`: returns the latest interrupted/failed/completed cleanup run so UI can surface retry banners cleanly.
- `POST /api/catalog/artists/bulk-cleanup/runs/{run_id}/retry`: calls `manage_catalog.retry_cleanup_run(run_id)` to finish interrupted deletions.

- [ ] **Step 1: Write failing API tests (and update legacy bulk-cleanup tests in `test_api_routes.py` to preview -> execute with `preview_id` + `preview_digest`)**

- [ ] **Step 2: Run API route tests to verify failure**
  Run: `cd backend && uv run pytest tests/presentation/test_api_routes.py -k "cleanup or artists" -v`
  Expected: FAIL.

- [ ] **Step 3: Implement schemas, routes, CLI `bulk-cleanup`, and test fakes**

- [ ] **Step 4: Run presentation & pagination race tests**
  Run: `cd backend && uv run pytest tests/presentation/ -v`
  Expected: PASS.

- [ ] **Step 5: Commit**
  `git commit -m "feat(api): enable preview-bound exact mass deletion, track inspection, retry, and triage filters"`

---

### Task 10: Settings Store & UI — `artistsPerPage` (`25, 50, 75, 100, 150, 200`)

**Files:**
- Create: `frontend/src/stores/settingsHelpers.ts` (pure TS with zero npm/DOM imports for direct `node --test` execution)
- Modify: `frontend/src/stores/settingsStore.ts`
- Modify: `frontend/src/views/Settings.tsx`
- Create: `frontend/tests/settingsStore.test.ts`

**Interfaces:**
- `ARTISTS_PER_PAGE_OPTIONS = [25, 50, 75, 100, 150, 200] as const`
- `ArtistsPerPage = (typeof ARTISTS_PER_PAGE_OPTIONS)[number]`
- `SettingsState.artistsPerPage: ArtistsPerPage` (default `50`), validated on load & JSON import (`sanitizeArtistsPerPage`).
- `SettingsView` renders `Chips<ArtistsPerPage>` labeled `"Artists per page"`.

- [ ] **Step 1: Write failing Node test in `frontend/tests/settingsStore.test.ts`**
- [ ] **Step 2: Run `cd frontend && node --experimental-strip-types --test tests/settingsStore.test.ts` to verify failure**
- [ ] **Step 3: Implement `settingsHelpers.ts`, wire into `settingsStore.ts`, and add Settings UI control in `Settings.tsx`**
- [ ] **Step 4: Run `cd frontend && npm run build && node --experimental-strip-types --test tests/*.test.ts`**
- [ ] **Step 5: Commit**
  `git commit -m "feat(settings): add configurable artistsPerPage (25-200) setting"`

---

### Task 11: Frontend Types, API Client, Paginated `ArtistsHub`, Inline `▶` Play, Remove `TRACKS` Button & `ArtistCleanupPanel`

**Files:**
- Modify: `frontend/src/types/apiTypes.ts`
- Modify: `frontend/src/api/client.ts`
- Create: `frontend/src/views/artistPagination.ts` (pure page count, ellipsis window, clamped page, `start–end` helper)
- Create: `frontend/src/components/ArtistCleanupPanel.tsx` (reusable panel used BOTH inline in `ArtistsHub` synced to active filters AND in the `Cleanup` tab with presets)
- Modify: `frontend/src/views/Library.tsx`
- Create: `frontend/tests/artistPagination.test.ts`

**UX & Behavior Requirements:**
1. **Remove redundant `TRACKS` row button** from `ArtistsHub` (`Library.tsx`); update `ARTIST_GRID` column tracks cleanly; clicking the artist name/artwork opens `ArtistModal`.
2. **Add compact inline `▶` / `❚❚` Play button** on every artist row and every Cleanup Preview track/artist row: plays `sample_preview_url` immediately via `usePlayerStore` and asynchronously queues `api.artistTracks(a.artist, 25)` for `PlayerDock` Next/Prev scrubbing; add inline `♥` Like in Preview rows to protect gems before mass delete.
3. **Replace `LOAD MORE` with Numbered Pagination:** uses `artistsPerPage` from `useSettingsStore`, fetches `offset = (page - 1) * pageSize, limit = pageSize`, preserves `pageSeqRef` / `AbortController` / `badgeControllersRef` stale guards, resets to page `1` on filter/sort/pageSize changes, clamps `page <= totalPages` after deletions, and renders `« First`, `‹ Prev`, page buttons, `Next ›`, `Last »`, jump-to-page input, and `"Showing X–Y of Z"`.
4. **Filter Bar + Exact-Track Cleanup + Retry Banner:**
   - `ArtistsHub` filters: Search (`q`), Source, `Indexed Status` (`ALL` / `UNINDEXED` / `PARTIAL` / `INDEXED`), `Genres` (multi-select + `ANY` / `ONLY` / `NONE`), `Year From` / `Year To` + `Include Unknown Year`, `Max Tracks`, `Name Junk`, `Sort`, `Taste Mode`, plus `FILTER CLEANUP` toggle opening `ArtistCleanupPanel` pre-synced with active Hub filters.
   - `ArtistCleanupPanel`: 1-click presets (`Pre-2000 Unindexed`, `Dance-Only`, `No Techno`, `Non-Club Genres`, `Corrupted & Junk Names`), `Max Taste %` + `Include Unindexed`, protection toggles (`Protect Liked`, `Protect Local`, `Protect Outstanding Colab` shown clearly), **Exact-Track Preview** card displaying exact track count, artist count, Colab protected counts, `preview_digest`, **sample + expandable paged Exact Tracks list**, preview-bound Confirm Delete (`preview_id` + `preview_digest`), AND automatic **Retry Interrupted Cleanup** banner from `GET /api/catalog/artists/bulk-cleanup/runs/latest`.

- [ ] **Step 1: Write failing unit tests in `frontend/tests/artistPagination.test.ts`**
- [ ] **Step 2: Run `cd frontend && node --experimental-strip-types --test tests/artistPagination.test.ts` to verify failure**
- [ ] **Step 3: Implement `apiTypes.ts`, `client.ts`, `artistPagination.ts`, `ArtistCleanupPanel.tsx`, and `Library.tsx`**
- [ ] **Step 4: Run build & Node tests**
  Run: `cd frontend && npm run build && node --experimental-strip-types --test tests/*.test.ts`
  Expected: PASS (`0` TS errors, clean Vite build).
- [ ] **Step 5: Commit**
  `git commit -m "feat(ui): paginate ArtistsHub, add inline audition, remove TRACKS btn, and ship exact-track cleanup"`

---

### Task 12: Full Verification Gate & Non-Destructive Read-Only Snapshot Smoke Check

- [ ] **Step 1: Run full backend test suite, purity check & linter**
  Run: `cd backend && uv run pytest -q && uv run ruff check src tests`
  Expected: All domain, data (including `test_cleanup_disposable_proof.py`), and presentation tests PASS, 0 ruff errors.

- [ ] **Step 2: Run full frontend build & Node tests**
  Run: `cd frontend && npm run build && node --experimental-strip-types --test tests/*.test.ts`
  Expected: PASS.

- [ ] **Step 3: Non-destructive disposable smoke check against cloned snapshot (when `storage/` is present)**
  Run a read-only Python check against `file:storage/app.db?mode=ro` AND optionally a `clone_disposable_snapshot` copy in `%TEMP%` (enforced via `refuse_live_storage`, never touching `storage/`) verifying:
  - `list_artists_summary(indexed_status="unindexed", artist_max_year=1999)` returns expected pre-2000 unindexed count without scanning LanceDB.
  - `prepare_cleanup_preview` on a disposable clone identifies exact `track_ids` + `preview_digest`, spares outstanding Colab tracks if present, executes cleanly, and rejects stale/extra deletions.
  - Remove temporary clone after verification; `storage/` has 0 modifications.

---

## Plan Self-Review

- **Order matches request?** Yes: Phase A closes fetch/seed/backlog leaks first (Tasks 1–4); Phase B adds exact-track cleanup preview + Colab protection + resumable delete engine (Tasks 5–7); Phase C executes disposable proof gate (Task 8); Phase D enables mass deletion API/CLI/UI + Settings page size + paginated `ArtistsHub` + removes `TRACKS` button (Tasks 9–12).
- **Zero placeholders / exact symbols?** All domain interfaces, SQLite tables, API routes, and frontend helpers are explicitly specified with file paths and signatures consistent across every task.
- **Safety & Clean Architecture?** Domain remains stdlib-only (`test_domain_purity.py`), `normalized_key LIKE` is eliminated in favor of exact chunked IDs (`cleanup_run_tracks`), LanceDB vector deletion executes before atomic SQLite track chunks, and live `storage/` is untouched in tests.

## Execution Handoff

Plan revised and ready for review by the user and GPT Astra. After approval, execute strictly phase-by-phase (A -> B -> C [hard gate] -> D) using `superpowers:subagent-driven-development` or `superpowers:executing-plans`.
