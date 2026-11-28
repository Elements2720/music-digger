# Artist Triage, Exact-Track Cleanup, Paginated Hub & Fetch Guard Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Execute **Phase A -> Phase B -> Phase C -> Phase D** strictly in order. **DO NOT enable Phase D mass-deletion routes or UI actions until Phase C (`Task 9`) passes 100% on disposable storage.** Sync documentation (`docs/README.md`, `CODEBASE_CONTEXT.md`, `docs/features/*.md`) at the close of each phase, keeping unshipped features marked pending until verified.

**Goal:** Close fetch, trust-queue, literal-comma, and backlog leaks first; implement schema prerequisites, unambiguous durable Colab export/import lifecycle (including pre-upgrade ZIP protection), OS-enforced cross-process write locking, cross-process `cache_revisions` invalidation, whole-artist & exact-track Cleanup Preview (with corrected `include_unindexed` truth table, `liked_only` digest binding, empty-criteria rejection, normalized-key safe blocking, planned-set protection, and `< 64 MiB` `100k`-track streaming), and crash-resumable cleanup execution; prove every guarantee on disposable SQLite + LanceDB + real Colab ZIPs + two real OS processes before enabling mass deletion; and ship preview-only selection -> confirm UI/API, Settings `artistsPerPage`, numbered `ArtistsHub` pagination, inline `▶` Play audition, and updated browser race tests.

**Architecture:** Clean Architecture dependencies point strictly inward (`presentation -> domain <- data`, wired solely in `backend/src/container.py`). Domain (`backend/src/domain/`) uses Python stdlib only (AST-enforced). Provider reads are strictly side-effect-free. Cross-process write exclusion uses an OS file lock (`catalog.write.lock`) held through real writes with outer-boundary re-entrancy (`FetchArtistTracks -> auto_index`), paired with `cache_revisions` for cross-process cache coherence and SQLite `cleanup_runs` (`status` + `phase` + cursors) for crash recovery.

**Spec:** [docs/superpowers/specs/2026-11-28-artist-triage-cleanup-and-fetch-guard-design.md](file:///g:/AI/Projects/muisc-digger/docs/superpowers/specs/2026-11-28-artist-triage-cleanup-and-fetch-guard-design.md)

## Global Constraints

- `backend/src/domain/` MUST import only Python stdlib (`cd backend && uv run pytest tests/domain/test_domain_purity.py -q` always passes).
- `presentation/` MUST never import concrete `data/` classes (`backend/src/container.py` is the sole Composition Root).
- Never delete user audio files on disk (`local_path`).
- Never write to or run destructive checks directly against live `storage/app.db`, `storage/lancedb/`, or `storage/.colab_pilot_manifests.json`; use `tmp_path` or isolated copies guarded by `refuse_live_storage`.
- Keep unshipped features marked pending in `docs/README.md` until implemented & verified.
- Offline `ruff` note (`docs/README.md`): `ruff` is omitted from `backend/pyproject.toml` `[dependency-groups] dev` and unavailable offline; keep edits typed cleanly without closing/faking lint dependency fixes out of scope.

## Review Focus

- **Truth-table precision (`include_unindexed`, sparse evidence, unscored indexed, `liked_only`, empty criteria):** `((embedded_count == 0 and include_unindexed) or (taste is not None and scored_track_count >= min_taste_evidence and taste < cutoff))` — sparse/unscored indexed artists NEVER qualify via `include_unindexed`; `liked_only` binds into criteria and `preview_digest`; empty/no-op criteria return `422`.
- **Unambiguous Colab attribution (`E1=[B1,B2]` vs `E2=[B1]`, pre-upgrade ZIPs, SQLite > JSON):** Partial results without explicit `export_id` or `upload_bytes` spanning identical shared batch `B1` MUST fail with `AmbiguousExportAttributionError` (`409`) without releasing `E2`; pre-upgrade JSON manifests protect tracks before any results arrive; SQLite wins after crash before JSON mirror write; stale partial replay cannot un-complete `'completed'`; single deletes enforce Colab protection.
- **Real cross-process locks & cache coherence:** Timed leases never evict a paused-but-live writer; OS file lock (`catalog.write.lock`) blocks concurrent writers while releasing automatically on `SIGKILL`; warm process observes external CLI block via SQLite `cache_revisions` on its next read/fetch; planned-set edits, `/reset-embeddings`, single-track downloads, staging actions, and Colab discard acquire the lock cleanly without outer-boundary deadlocks.
- **Uncontradictory fetch precedence & comma-safe identity:** `"Ambient"`/`"Downtempo"` stay blocked by default under `electronic_only=True`; known `< min_year` and specific off-allowlist genres reject, while broad `"Dance"`/`"Electronic"` and missing metadata from untrusted artists (`itunes-crawl`, `itunes-snowball`, unknown -> untrusted default) stage to `staged_review_tracks` with zero preview/seed/track writes (surviving follow-up `FetchCatalogMetadata`); `"Earth, Wind & Fire"` survives `JobManager` unsplit.
- **No unsafe `/bulk-delete` preview call:** New UI sends `explicit_artists` selections ONLY to `POST /api/catalog/artists/bulk-cleanup/preview`; `/bulk-delete` and `/bulk-cleanup` strictly reject unpreviewed calls (`422`) with zero writes in both client/server mismatch directions.

---

# PHASE A — Close Fetch, Seed-Queue & Backlog Leaks First

### Task 1: Domain Genre-Family Matching, Group-Safe Identity & Uncontradictory `classify_fetched_track`

**Files:**
- Modify: `backend/src/domain/genres.py`
- Modify: `backend/tests/domain/test_genres.py`

**Interfaces:**
- Produces in `backend/src/domain/genres.py` (stdlib-only):
  - `NON_ELECTRONIC_BLOCKED_GENRE_TOKENS` expanded with `"dancehall"`, `"ccm"`, `"christian"`, `"bollywood"`, `"britpop"`, `"holiday"`, `"minimalism"`, `"karaoke"`, `"vocal jazz"`, `"pop punk"`, `"pop latino"`, `"worldwide"`, `"worship"`, `"lullaby"` (keeping `"ambient"` and `"downtempo"` OUT of auto-accept electronic tokens per `test_genres.py:40-44`!).
  - `BROAD_ELECTRONIC_ONLY_TOKENS = frozenset({"dance", "electronic"})` vs specific club tokens `_CORE_ELECTRONIC_TERMS` (`"techno"`, `"minimal techno"`, `"melodic techno"`, `"hard techno"`, `"acid techno"`, `"deep house"`, `"tech house"`, `"afro house"`, `"progressive house"`, `"house"`, `"trance"`, `"drum & bass"`, `"dnb"`, `"electronica"`, `"breakbeat"`, `"electro"`, `"idm"`, `"dubstep"`, `"uk garage"`, `"synthwave"`, `"industrial"`, `"ebm"`, `"hardstyle"`, `"psytrance"`, `"schranz"` — **no `"ambient"` or `"downtempo"`**).
  - `genre_matches_token_or_family(genre: str | None, targets: Sequence[str], *, exact_only: bool = False) -> bool`: shared family predicate across Fetch `allowed_genres` AND Cleanup `genres` (`"Techno"` matches `"Techno"`, `"Melodic Techno"`, `"Hard Techno"`, `"Minimal Techno"`, `"Acid Techno"`, while `"Dance"` does NOT match `"Techno"`).
  - `TRUSTED_SEED_SOURCES = frozenset({"user", "liked-artist", "local-library", "llm", "deezer", "user-approved-review"})`, `UNTRUSTED_DISCOVERY_SOURCES = frozenset({"itunes-snowball", "itunes-crawl", "unknown"})`, and `is_trusted_seed_source(source: str | None) -> bool` (unknown fails closed to `False`).
  - `NON_CLUB_ARTIST_KEYWORDS`, `NON_CLUB_TITLE_KEYWORDS`, `NamePatternPreset = Literal["none", "corrupted", "non_club_keywords", "slowed_slop", "all_junk"]`, `is_corrupted_artist_name(name)`, `artist_matches_name_pattern(artist, titles, preset)`.
  - `artist_matches_query(track_artist: str, track_title: str, query_artist: str) -> bool`: preserves whole-group `&`/`,` names (`"Above & Beyond"`, `"Earth, Wind & Fire"`), matches remix titles, rejects loose iTunes mismatches (`"Colton Dixon"` for `"Time"`). Never called on keyword crawls.
  - `FetchDisposition = Literal["accept", "review", "reject"]` and `classify_fetched_track(...) -> tuple[FetchDisposition, str]` implementing the exact 6-step Spec Section 3.1 precedence table:
    1. `query_artist` mismatch -> `reject`
    2. Blocked non-electronic genre (under `electronic_only=True`, not explicitly in `allowed_genres`) -> `reject`
    3. Known `release_year < min_year` -> `reject`
    4. Known specific non-matching genre against `allowed_genres` -> `reject`
    5. `not trusted_artist` + `strict_review_broad_electronic=True` with missing `release_year` (`min_year` set), missing `genre`, OR broad-only `"Dance"`/`"Electronic"` (even when `allowed_genres=("Techno",)`!) -> **`review`**
    6. Trusted artist (with `electronic_only=True, allowed_genres=()`) or explicit `strict_review_broad_electronic=False` `"all genres"` / relaxed mode -> `accept` (or `reject` only if `allowed_genres` non-empty and unfulfilled).

- [x] **Step 1: Write failing tests in `backend/tests/domain/test_genres.py`**
  - Verify existing `"Ambient"` / `"Downtempo Chill"` rejection under `electronic_only=True` stays intact while `allowed_genres=("Ambient",)` stays allowed.
  - Verify `genre_matches_token_or_family("Melodic Techno", ("Techno",))` is `True` and `"Dance"` is `False`.
  - Verify `is_trusted_seed_source`: `"itunes-crawl"`, `"itunes-snowball"`, `"unknown"`, and `"random-unlisted"` -> `False`; `"user"`, `"liked-artist"`, `"llm"`, `"deezer"` -> `True`.
  - Verify `classify_fetched_track` precedence (no contradictions):
    - Untrusted + `min_year=2018` + `release_year=2010` -> `"reject"` (`"year_before_min"`).
    - Untrusted + `min_year=2018` + `release_year=None` + `genre="Techno"` -> `"review"` (`"missing_year_untrusted"`).
    - Untrusted + `allowed_genres=("Techno",)` + `genre="Trance"` -> `"reject"` (`"off_allowlist_genre"`).
    - Untrusted + `allowed_genres=("Techno",)` + `genre="Dance"` -> `"review"` (`"broad_electronic_untrusted"`).
    - Untrusted + `electronic_only=True` + `genre="Electronic"` -> `"review"`; `genre=None` -> `"review"`; `genre="Melodic Techno"` -> `"accept"`; `"Pop"` / `"Modern Dancehall"` -> `"reject"`.
    - Relaxed opt-out: untrusted + `"Dance"` with `strict_review_broad_electronic=False, electronic_only=True` -> `"accept"`; `"all genres"` (`electronic_only=False, allowed_genres=(), strict_review_broad_electronic=False`) accepts `"Pop"` when year passes.
    - Group identity: `"Above & Beyond"`, `"Earth, Wind & Fire"` -> `True`; `"Colton Dixon"` for `"Time"` -> `False`.

- [x] **Step 2: Run domain tests to confirm FAIL**
  Run: `cd backend && uv run pytest tests/domain/test_genres.py -v`

- [x] **Step 3: Implement in `backend/src/domain/genres.py` and verify AST purity**
  Run: `cd backend && uv run pytest tests/domain/test_genres.py tests/domain/test_domain_purity.py -v`

- [x] **Step 4: Commit**
  `git commit -m "feat(domain): unify fetch precedence, trust classification, genre families, and group-safe matching"`

---

### Task 2: Parser Fix, Side-Effect-Free Provider, `staged_review_tracks`, `seed_artists` Migration & Trust Preservation

**Files:**
- Modify: `backend/src/domain/entities/track.py` (update `SeedStatus = Literal["pending", "fetched", "failed", "filtered_empty", "review_only"]` and `SEED_STATUSES`)
- Modify: `backend/src/domain/interfaces/catalog.py` & `backend/src/domain/interfaces/repositories.py` (`ISeedRepository`, `IStagedReviewRepository`)
- Modify: `backend/src/data/datasources/remote/artist_parser.py` & `backend/src/data/datasources/remote/itunes_provider.py`
- Modify: `backend/src/data/datasources/local/sqlite_client.py` (add `staged_review_tracks` table + recreate `seed_artists` inside `_migrate` when existing `CHECK` constraint lacks `'filtered_empty'`/`'review_only'`)
- Modify: `backend/src/data/repositories/seed_repository.py`
- Create: `backend/src/data/repositories/staged_review_repository.py` (`SQLiteStagedReviewRepository`)
- Modify: `backend/tests/data/test_artist_parser.py`, `backend/tests/data/test_itunes_provider.py`, `backend/tests/data/test_sqlite_seed_repository.py`, `backend/tests/data/test_sqlite_client.py`
- Create: `backend/tests/data/test_staged_review_repository.py`

**Key Contracts:**
- **`artist_parser.py`:** Parse balanced `(...)` / `[...]` segments independently (`"Fur) [Mixed"` impossible), split `"with"` only inside brackets (`"Dancing with Her"` yields `()`), reject unmatched brackets, preserve whole-group `" & "` names when ambiguous, expand `_GENERIC_NAMES` (`single`, `extended`, `original`, `radio`, `club`, `mixed`, `instrumental`, `acoustic`, `live`, `dub`, `version`, `remaster`, `remastered`).
- **Side-effect-free `ICatalogProvider` / `ITunesProvider`:** Remove implicit `_discover_from_tracks` from `search_tracks`, `lookup_track`, `list_artist_tracks`, `crawl_keyword`, and `_search_all`. Update `test_itunes_provider.py` (`test_search_is_side_effect_free_on_seed_repo` etc.).
- **Seed trust & `seed_artists.status` migration (`sqlite_client.py` & `seed_repository.py`):**
  - `_migrate(connection)` detects pre-existing `seed_artists` table whose `sqlite_master` `sql` omits `'filtered_empty'` and rebuilds `seed_artists` cleanly (using the existing `blacklist_migrated` table-swap pattern in `sqlite_client.py:239-270`).
  - `_UPSERT_SQL` & `_DISCOVERY_SQL`: preserve `'electronic'` over incoming `'general'`, preserve higher trust (`user`, `liked-artist`, `local-library`, `llm`, `deezer`, `user-approved-review` > `itunes-crawl` > `itunes-snowball`), never let `'itunes-snowball'`/`'itunes-crawl'` downgrade trusted `source` or priority, and cap `general` priority `<= 0.55`.
  - `list_by_status(status, limit=100, *, category=None, exclude_malformed=False, trusted_only=False, excluded_sources=())`: evaluates `trusted_only` (`source IN TRUSTED_SEED_SOURCES`) and malformed exclusion inside SQL **before `LIMIT`** on both `"pending"` and `"failed"`.
  - `purge_malformed_seeds(*, status="pending") -> int`: deletes only malformed `( ) [ ]` seeds.
- **`staged_review_tracks` & idempotent `approve`/`dismiss`:**
  - `SQLiteStagedReviewRepository.approve_tracks(track_ids, *, blacklist_repo, track_repo, seed_repo, promote_seed=True)`: acquires fresh blacklist keys (`blacklist_repo.get_blocked_artist_keys()` / `get_blocked_track_keys()`), skips already-removed/approved rows idempotently, skips tracks blocked by blacklist (reporting `skipped_blacklisted`), saves non-blocked tracks cleanly, deletes processed rows from `staged_review_tracks` (never downloading previews automatically).
  - `dismiss_tracks(track_ids, *, blacklist_artist=False, blacklist_repo, track_repo, liked_repo, reason=None)`: idempotent removal with normalized-key collision check (`withheld` count if surviving/liked artist shares key).

- [x] **Step 1: Write failing tests**
  - `test_artist_parser.py`, `test_itunes_provider.py` (0 seed writes across all read methods), `test_sqlite_client.py` (pre-existing `seed_artists` table migrates cleanly to accept `'filtered_empty'` and `'review_only'`), `test_sqlite_seed_repository.py` (`itunes-crawl` & `itunes-snowball` skipped under `trusted_only=True` before `LIMIT` for `"pending"` and `"failed"`), `test_staged_review_repository.py` (stage/list, idempotent double-approve, blacklist re-check skips track blacklisted after staging).
- [x] **Step 2: Run tests to verify failure**
- [x] **Step 3: Implement parser, side-effect-free `ITunesProvider`, `seed_artists` migration & trust SQL, and `SQLiteStagedReviewRepository`**
- [x] **Step 4: Run tests & domain purity**
  Run: `cd backend && uv run pytest tests/domain/test_domain_purity.py tests/domain/test_interfaces.py tests/data/test_artist_parser.py tests/data/test_itunes_provider.py tests/data/test_sqlite_seed_repository.py tests/data/test_staged_review_repository.py tests/data/test_sqlite_client.py -v`
- [x] **Step 5: Commit**
  `git commit -m "fix(crawler): make provider reads side-effect-free, migrate seed statuses, and add staged review repo"`

---

### Task 3: Use-Case Fetch & Staging Routing, Comma-Safe Jobs, Distinct Malformed Purge Endpoint & Default Params

**Files:**
- Modify: `backend/src/domain/use_cases/fetch_catalog_metadata.py`, `backend/src/domain/use_cases/fetch_artist_tracks.py`, `backend/src/domain/use_cases/crawl_itunes_seeds.py`
- Modify: `backend/src/container.py` (wire `staged_review_repository` + post-filter collaborator helper)
- Modify: `backend/src/presentation/api/job_manager.py`, `backend/src/presentation/api/schemas.py`, `backend/src/presentation/api/routes/catalog.py` (add **distinct** `POST /api/catalog/seeds/purge-malformed` — NO UI button edits in `Library.tsx` here; UI button stays strictly in Task 12!)
- Modify: `backend/src/presentation/cli/commands.py` (`fetch-metadata`, `fetch-artist`, `crawl-itunes`, `seeds-purge --malformed`)
- Modify: `frontend/src/views/pipelineParams.ts` (update fetch defaults cleanly; do NOT edit `Library.tsx` bulk/purge buttons until Task 12)
- Modify: `backend/tests/domain/test_use_cases.py`, `backend/tests/domain/test_fetch_artist_tracks.py`, `backend/tests/domain/test_crawl_itunes_seeds.py`, `backend/tests/presentation/api_fakes.py`, `backend/tests/presentation/test_api_routes.py`, `frontend/tests/pipelineParams.test.ts`

**Critical Contracts:**
- **Crawl & Metadata Non-Leak Proof:**
  - `CrawlITunesSeeds`: defaults `electronic_only=True, strict_review_broad_electronic=True`; passes `query_artist=None, trusted_artist=False` to `classify_fetched_track`. ONLY `"accept"` tracks write to `tracks` and record `source="itunes-crawl"` in `seed_artists`. `"review"` tracks write ONLY to `staged_review_tracks` (0 `tracks` writes, 0 `seed_artists` writes, 0 audio fetches!).
  - `FetchCatalogMetadata`: defaults `electronic_only=True, strict_artist_match=True, trusted_seeds_only=True, strict_review_broad_electronic=True`. Evaluates `trusted_artist = is_trusted_seed_source(seed.source)`. If untrusted hits (`itunes-crawl` / `itunes-snowball`) classify `"review"`, stages to `staged_review_tracks` only (0 `tracks`, 0 snowballing, 0 previews). Zero accepted & zero review -> `seed.status = "filtered_empty"`; zero accepted & `>=1` review -> `seed.status = "review_only"`. `"filtered_empty"` / `"review_only"` are excluded from automatic pending/failed retries unless `retry_filtered=True`.
- **Comma-Safe Artist Jobs (`JobManager._run_fetch_artist` + `FetchArtistRequest`):**
  - Support optional `artists: list[str] | None = None` in `JobRequest.params` (and treat CLI single `artist` arg verbatim). When `artists` list is provided, iterate `[a.strip() for a in artists if a.strip()]` WITHOUT `.split(",")`! When only string `artist` is given from a single-artist action or exact match in repository, preserve commas intact (`"Earth, Wind & Fire"` reaches `FetchArtistTracks.execute("Earth, Wind & Fire")` unsplit!).
- **Safe Distinct `POST /api/catalog/seeds/purge-malformed`:** Deletes ONLY malformed pending/filtered seeds; never aliases `/api/catalog/seeds/purge`.

- [x] **Step 1: Write failing acceptance tests**
  - `test_crawl_itunes_seeds.py` + `test_use_cases.py`: broad `"Dance"` / missing-tag hit from keyword crawl (`itunes-crawl`) is staged to `staged_review_tracks` with 0 `tracks` writes, 0 `seed_artists` writes, and 0 audio writes — and remains un-leaked across a subsequent `FetchCatalogMetadata` run (both with `trusted_seeds_only=True` and `trusted_seeds_only=False`)! Also test `filtered_empty` & `review_only` seed transitions.
  - `test_api_routes.py`: test `JobManager._run_fetch_artist` / `fetch-artist` job preserves `"Earth, Wind & Fire"` verbatim without splitting on `,`; test `POST /api/catalog/seeds/purge-malformed` (and verify missing route on simulated old server gives `404` with 0 seed deletions).
- [x] **Step 2: Run failing tests**
- [x] **Step 3: Implement use cases, comma-safe `JobManager`, distinct `/purge-malformed`, CLI & `pipelineParams.ts`**
- [x] **Step 4: Run backend & frontend param tests**
  Run: `cd backend && uv run pytest tests/domain/ tests/presentation/ -v`
  Run: `cd frontend && npm run build && node --experimental-strip-types --test tests/pipelineParams.test.ts`
- [x] **Step 5: Commit**
  `git commit -m "fix(fetch): enforce unified disposition, untrusted crawl isolation, comma-safe jobs, and distinct purge-malformed"`

---

### Task 4: Backlog Leaks — Genre-Family & Year Gates on `IndexCatalog` & Colab Export + Phase A Doc Sync

**Files:**
- Modify: `backend/src/domain/interfaces/repositories.py`, `backend/src/data/repositories/track_repository.py`, `backend/src/domain/use_cases/index_catalog.py`
- Modify: `backend/src/data/colab_pilot/bundle.py`, `backend/src/container.py`, `backend/src/presentation/api/routes/pilot.py`, `backend/src/presentation/api/job_manager.py`, `backend/src/presentation/cli/commands.py`
- Modify: `frontend/src/views/pipelineParams.ts`, `frontend/src/views/Pipeline.tsx`, `frontend/src/api/client.ts`, `frontend/src/types/apiTypes.ts`
- Modify: `backend/tests/domain/test_index_catalog.py`, `backend/tests/data/test_track_repository.py`, `backend/tests/data/test_colab_pilot.py`, `backend/tests/presentation/test_api_routes.py`, `frontend/tests/pipelineParams.test.ts`
- Sync docs: `docs/README.md`, `CODEBASE_CONTEXT.md`, `docs/features/streaming-index-pipeline.md` (mark Phase A shipped; keep Phase B–D explicitly pending!).

- [x] **Step 1: Write failing tests for `min_year`, `allowed_genres` (genre-family), `electronic_only`, `allow_missing_genre` on `IndexCatalog` & `export_upload_bundle_from_repo`**
- [x] **Step 2: Run tests to verify failure**
- [x] **Step 3: Implement backlog gates across domain, repo, bundle, API, CLI & Pipeline controls**
- [x] **Step 4: Run tests + update Phase A docs**
  Run: `cd backend && uv run pytest -q && uv run pytest tests/domain/test_domain_purity.py -q`
  Run: `cd frontend && npm run build && node --experimental-strip-types --test tests/*.test.ts`
- [x] **Step 5: Commit**
  `git commit -m "feat(backlog): gate IndexCatalog and Colab export by year and genre family + sync Phase A docs"`

---

# PHASE B — Schema Prerequisites, Durable Colab, OS Write Lock + Cache Revisions & Engine

### Task 5: Phase B SQLite Schema Prerequisites, Unambiguous Durable Colab Lifecycle & Pre-Upgrade Recovery

**Files:**
- Modify: `backend/src/data/datasources/local/sqlite_client.py` (create ALL Phase B tables upfront in `SCHEMA` / `_migrate` BEFORE any downstream write-lock/Colab/cleanup code touches them: `colab_exports`, `colab_export_batches`, `colab_export_tracks`, `catalog_write_locks`, `cleanup_runs`, `cleanup_run_tracks`, `cache_revisions` + `blacklist`/`liked_artists`/`planned_sets` `AFTER INSERT/UPDATE/DELETE` triggers!)
- Modify: `backend/src/domain/interfaces/repositories.py` (`IColabWorkTracker`, `ColabProtectionUnavailableError`, `AmbiguousExportAttributionError`, `ColabExportSummary`)
- Modify: `backend/src/data/colab_pilot/worker.py` (embed `export_id` from `batches_index.json` into `results_index.json` and batch `_results.json` payloads)
- Modify: `backend/src/data/colab_pilot/bundle.py` (`ColabExportLedgerStore` / `ColabManifestTracker`)
- Modify: `backend/src/container.py` (wire `sqlite_client` / `colab_work_tracker` into `pilot_*` helpers)
- Modify: `backend/tests/data/test_colab_pilot.py`, `backend/tests/data/test_sqlite_client.py`

**Interfaces & Lifecycle Rules (Resolving Approval Check Issue 3 + Schema Ordering):**
- **Tables installed upfront in `sqlite_client.py` (`SCHEMA`):**
  - `colab_exports(export_id TEXT PRIMARY KEY, status TEXT NOT NULL CHECK (status IN ('active', 'partial', 'completed', 'discarded', 'legacy_unattributed')), total_selected INTEGER NOT NULL, upload_bytes INTEGER NOT NULL, batch_shas_json TEXT NOT NULL, source_format TEXT NOT NULL DEFAULT 'v2_zip', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, resolved_at TEXT)`
  - `colab_export_batches(export_id TEXT NOT NULL REFERENCES colab_exports(export_id) ON DELETE CASCADE, batch_index INTEGER NOT NULL, manifest_sha256 TEXT NOT NULL, track_count INTEGER NOT NULL, PRIMARY KEY (export_id, manifest_sha256))` + `idx_colab_export_batches_sha(manifest_sha256)`
  - `colab_export_tracks(export_id TEXT NOT NULL REFERENCES colab_exports(export_id) ON DELETE CASCADE, manifest_sha256 TEXT NOT NULL, track_id TEXT NOT NULL, outcome TEXT NOT NULL DEFAULT 'pending', PRIMARY KEY (export_id, track_id))` + `idx_colab_export_tracks_track_id(track_id)`
  - `cleanup_runs(run_id TEXT PRIMARY KEY, preview_digest TEXT NOT NULL, criteria_json TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('previewed', 'running', 'failed', 'completed')), phase TEXT NOT NULL CHECK (phase IN ('previewed', 'deleting_vectors', 'deleting_tracks', 'updating_seeds', 'completed')), blacklist_artists INTEGER NOT NULL DEFAULT 1, reason TEXT, total_tracks INTEGER NOT NULL, total_artists INTEGER NOT NULL, vector_cursor INTEGER NOT NULL DEFAULT 0, track_cursor INTEGER NOT NULL DEFAULT 0, seed_cursor INTEGER NOT NULL DEFAULT 0, tracks_deleted_count INTEGER NOT NULL DEFAULT 0, artists_deleted_count INTEGER NOT NULL DEFAULT 0, artists_blacklisted_count INTEGER NOT NULL DEFAULT 0, blocks_withheld_count INTEGER NOT NULL DEFAULT 0, error_message TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)`
  - `cleanup_run_tracks(run_id TEXT NOT NULL REFERENCES cleanup_runs(run_id) ON DELETE CASCADE, seq INTEGER NOT NULL, track_id TEXT NOT NULL, artist TEXT NOT NULL, is_embedded INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (run_id, seq))` + `idx_cleanup_run_tracks_run_artist(run_id, artist)`
  - `catalog_write_locks(lock_name TEXT PRIMARY KEY, owner_id TEXT NOT NULL, operation TEXT NOT NULL, pid INTEGER NOT NULL, acquired_at TEXT NOT NULL, heartbeat_at TEXT NOT NULL)`
  - `cache_revisions(scope TEXT PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)` (with triggers incrementing `'blacklist'`, `'liked_artists'`, `'planned_sets'`, and `bump_revision` helper for `'catalog'` / `'colab_exports'`).
- **Unambiguous Export Attribution & Pre-Upgrade Protection:**
  1. Attribution resolution on `import_results_bundle_to_repo`:
     - Priority 1: explicit `upload_bytes` -> `verified_export.export_id`.
     - Priority 2: explicit `export_id` inside `results_index.json` / batch JSON matching exported batches -> `export_id`.
     - Priority 3: match batch `manifest_sha256` against unresolved SQLite `colab_export_batches` + migrated ledger entries: **1 match** succeeds normally (single-file workflow preserved); **>1 match** (e.g. E1 `[B1, B2]` and E2 `[B1]` receiving `B1_results.json` without `export_id` or `upload_bytes`) raises **`AmbiguousExportAttributionError`**, releasing **neither** E1 nor E2 until the user supplies the matching `upload_bytes` ZIP!
  2. **Pre-upgrade JSON ledger migration *before* results arrive:** Before returning `list_outstanding_track_ids()`, exporting, or importing, check a persistent `colab_exports` migration flag (`cache_revisions` scope `'colab_ledger_migrated'`, NOT `COUNT(*) == 0`): import v2 `exports` and any v1/orphan manifest entries as `status='legacy_unattributed'` so pre-upgrade ZIP track IDs remain protected before results are uploaded. Corrupt JSON when active state is unverified raises `ColabProtectionUnavailableError`.
  3. **SQLite Authoritative Over JSON Mirror + Stale Replay Guard:** Commit SQLite first; write `.colab_pilot_manifests.json` afterward via atomic `os.replace`. On crash between SQLite commit and JSON write, reconcile mirror from SQLite. Never allow a stale partial archive to downgrade `'completed'` back to `'partial'`. Independent `tracks.is_embedded=1` NEVER releases Colab protection.

- [x] **Step 1: Write failing schema, migration & Colab attribution tests**
  - Identical shared batch `E1=[B1, B2]` (20 tracks), `E2=[B1]` (first 10 tracks): `B1` partial result without `export_id`/`upload_bytes` MUST raise `AmbiguousExportAttributionError` leaving all 20 tracks (`E1` & `E2`) protected; attaching E1 ZIP attributes to E1 only (`E1` `'partial'`, `E2` `'active'`).
  - Unambiguous single-file import succeeds cleanly without `upload_bytes`.
  - Pre-upgrade v1 & v2 `.colab_pilot_manifests.json` migrated on connect *before* results arrive, protecting tracks immediately; attaching pre-upgrade ZIP resolves cleanly.
  - Crash after SQLite commit / before JSON mirror write keeps SQLite authoritative; stale partial replay after `'completed'` preserves `'completed'`; `1 ok + 1 error` retains protection; independent `is_embedded=1` preserves protection; `discard_export` releases; corrupt ledger raises `ColabProtectionUnavailableError`.
- [x] **Step 2: Run tests to verify failure**
- [x] **Step 3: Implement Phase B SQLite schema/triggers, `worker.py` `export_id` emission, and `ColabExportLedgerStore`**
- [x] **Step 4: Run `cd backend && uv run pytest tests/data/test_colab_pilot.py tests/data/test_sqlite_client.py -v`**
- [x] **Step 5: Commit**
  `git commit -m "feat(colab): add Phase B SQLite schema, unambiguous export attribution, and pre-upgrade ledger migration"`

---

### Task 6: Real OS Cross-Process Write Lock (`catalog.write.lock`) & Cross-Process `cache_revisions` Invalidation

**Files:**
- Modify: `backend/src/domain/interfaces/repositories.py` (`ICatalogWriteLock`, `CatalogWriteBusyError`, `DirtyCleanupRecoveryError`)
- Create: `backend/src/data/repositories/write_lock.py` (`CrossProcessCatalogWriteLock`: OS non-blocking file lock `<storage_dir>/catalog.write.lock` via `msvcrt.locking` on Windows / `fcntl.flock` on POSIX + `ContextVar` outer-boundary re-entrancy depth + SQLite `cleanup_runs` dirty recovery check + `catalog_write_locks` diagnostic row)
- Modify: `backend/src/data/repositories/blacklist_repository.py` (check `cache_revisions WHERE scope = 'blacklist'` before returning cached `_blocked_artists`/`_blocked_tracks` so external process commits invalidate warm RAM automatically!)
- Modify: `backend/src/presentation/api/routes/pilot.py`, `backend/src/presentation/api/routes/catalog.py` (`/reset-embeddings`, `/tracks/{id}/download`, single deletes, like/unlike, blacklist, seed purge), `backend/src/presentation/api/routes/set_helper.py` (`/sets`, `PUT /sets/{id}`, `DELETE /sets/{id}`), `backend/src/presentation/api/job_manager.py`, `backend/src/presentation/cli/commands.py`
- Create: `backend/tests/data/test_catalog_write_lock.py`
- Modify: `backend/tests/data/test_blacklist_repository.py`

**Critical Design Rules (Resolving Approval Check Issue 4):**
- **No timer-eviction race:** Once Process A acquires `catalog.write.lock`, Process B attempting acquisition receives OS `BlockingIOError` -> raises `CatalogWriteBusyError` (`409`) regardless of how long Process A is paused inside LanceDB/SQLite. If Process A dies (`SIGKILL`), the OS releases the file handle immediately, Process B acquires the file lock, inspects `cleanup_runs` (`phase IN ('deleting_vectors', 'deleting_tracks', 'updating_seeds') AND status != 'completed'`), and raises `DirtyCleanupRecoveryError` (`409`) for non-retry operations while allowing `operation="cleanup_retry"`.
- **Single Outer-Boundary Acquisition:** Re-entrant `ContextVar` depth keyed by normalized lock path ensures `FetchArtistTracks` acquiring `"fetch_artist"` before calling `IndexCatalog` or `upserts` never deadlocks on itself.
- **Covers every catalog mutation** across API & CLI (`IndexCatalog`, fetchers, crawls, local import, download track `local_path`, `/reset-embeddings`, `set_helper` planned sets, single deletes, like/unlike, blacklist edits, staging approve/dismiss, seed purge, Colab export/import/discard).

- [x] **Step 1: Write failing unit & cross-process lock + cache tests**
  - Same-process re-entrancy (`FetchArtistTracks` -> nested `IndexCatalog` lock succeeds), busy lock conflict (`CatalogWriteBusyError`), dirty cleanup blocking normal ops (`DirtyCleanupRecoveryError`), and **cross-process `cache_revisions` invalidation** on `SQLiteBlacklistRepository`.
- [x] **Step 2: Run tests to verify failure**
- [x] **Step 3: Implement `CrossProcessCatalogWriteLock`, `cache_revisions` checking in `SQLiteBlacklistRepository`, and wire every API/CLI write path**
- [x] **Step 4: Run tests**
  Run: `cd backend && uv run pytest tests/data/test_catalog_write_lock.py tests/data/test_blacklist_repository.py tests/presentation/test_api_routes.py -v`
- [x] **Step 5: Commit**
  `git commit -m "feat(safety): add OS cross-process write lock and cross-process cache_revisions invalidation"`

---

### Task 7: Domain Whole-Artist Cleanup Truth Table, `liked_only` Binding, Colab Single-Delete Guard & Resumable Engine

**Files:**
- Modify: `backend/src/domain/entities/analytics.py` (`ArtistSummary` gains `sample_preview_url: str | None = None`, `scored_track_count: int = 0`)
- Modify: `backend/src/domain/interfaces/repositories.py` (`ITrackRepository`, `ICleanupRunRepository` + frozen `CleanupRunRecord` / `CleanupTrackRef` / `CleanupRunTrackEntry`, `CleanupDriftError`, `CleanupStateError`)
- Modify: `backend/src/domain/use_cases/manage_catalog.py`
- Modify: `backend/tests/domain/test_manage_catalog.py`

**Exact Contracts (Resolving Approval Check Issues 1 & 3 & 5):**
- **`BulkCleanupCriteria`:** adds `min_taste_evidence: int = 1`, `include_unindexed: bool = False`, `liked_only: bool = False`, `genres: tuple[str, ...] = ()`, `genre_mode: Literal["any", "only", "none"] = "any"`, `min_year: int | None = None`, `max_year: int | None = None`, `include_unknown_year: bool = False`, `indexed_status: Literal["all", "unindexed", "partial", "indexed"] = "all"`, `max_tracks: int | None = None`, `name_query: str | None = None`, `name_pattern: NamePatternPreset = "none"`, `explicit_artists: tuple[str, ...] = ()`, `excluded_artists: tuple[str, ...] = ()`, `protect_planned_sets: bool = True`, `protect_colab: bool = True`, `blacklist: bool = True`, `reason: str | None = None`.
- **Empty / No-op Validation:** Reject (`ValueError`) whenever NO effective narrowing rule is active (`explicit_artists=()` and `max_taste_percent is None` and `not genres` and `not genre` and `not source` and `min_year is None` and `max_year is None` and `indexed_status == "all"` and `max_tracks is None` and `not name_query` and `name_pattern == "none"` and `not liked_only` — note `genre_mode` alone or `include_unknown_year` alone with zero bounds is rejected!).
- **Exact Taste Truth Table (`max_taste_percent = T`):**
  - `max_taste_percent is None` -> skip global vector taste scan cleanly; match metadata/selection + protections.
  - When `max_taste_percent = T`:
    - `embedded_count == 0` -> matched ONLY if `include_unindexed=True` (else `skipped_count += 1`).
    - `embedded_count > 0` and (`taste_match_percent is None` OR `scored_track_count < min_taste_evidence`) -> **ALWAYS SPARED** (`skipped_count += 1`, NEVER bypassed by `include_unindexed=True`!).
    - `embedded_count > 0` and `scored_track_count >= min_taste_evidence` and `taste_match_percent is not None`:
      - `< T` -> **MATCHED**.
      - `>= T` -> **SPARED**.
- **`preview_digest` (pure domain SHA-256):** binds canonical sorted `(track_id, artist)` rows, `blacklist`, `reason`, `excluded_artists`, `liked_only`, `protect_*`, and normalized criteria.
- **Colab Protection on Single Deletes Too:** `delete_track` and `delete_artist` check `IColabWorkTracker.list_outstanding_track_ids()` (and normalized-key protection on `delete_artist` when `blacklist=True`), failing safely if an outstanding Colab track is targeted unless discarded first.
- **`execute_cleanup_run` & `retry_cleanup_run`:** single-claim transition, in-lock whole-artist drift check, LanceDB chunks before SQLite transactional cursor chunks, cursor-tracked seed/blacklist finalization with normalized-key withholding (`blocks_withheld`), full cache invalidation, retry rejecting `'previewed'`. Legacy unpreviewed `execute_bulk_cleanup` / `bulk_delete_artists` execution paths removed.

- [x] **Step 1: Write failing tests in `backend/tests/domain/test_manage_catalog.py`**
  - Full taste truth table (`cutoff=40, min_evidence=3, include_unindexed=True`: `0` indexed matches, `1/90%` spared, `1/10%` spared, `2/None` empty taste profile spared, `3/40%` spared, `3/39.9%` matched).
  - `liked_only=True` propagated & hashed into `preview_digest`; `max_taste_percent=None` skips `get_artist_taste_scores`; empty criteria & `explicit_artists=()` rejected.
  - Choice-bound `preview_digest` rejecting flipped `blacklist` / stale digest; post-preview sibling drift (`CleanupDriftError`); `"DJ Alpha"` vs `"DJ Alpha!"` block withheld; single `delete_track` / `delete_artist` rejects outstanding Colab IDs; retry rejects `'previewed'`.
- [x] **Step 2: Run tests to verify failure**
- [x] **Step 3: Implement updated entities, interfaces & `ManageCatalog` engine**
- [x] **Step 4: Run `cd backend && uv run pytest tests/domain/ -v`**
- [x] **Step 5: Commit**
  `git commit -m "feat(domain): enforce exact taste truth table, liked_only digest, Colab single-delete protection, and resumable engine"`

---

### Task 8: Data-Layer Streaming Queries, `SQLiteCleanupRunRepository`, Track Cache Revision Sync & Phase B Doc Sync

**Files:**
- Modify: `backend/src/data/repositories/track_repository.py`:
  - `source` moved to `HAVING` selector so whole-artist stats (`year_min`, `year_max`, `genres`, `track_count`, `embedded_count`) aggregate over ALL tracks of each artist.
  - `scored_track_count` returned alongside `taste_match_percent`; conservative mixed-unknown year/genre `HAVING`; family-aware `genre_matches_token_or_family` filtering (`any`/`only`/`none`).
  - Streaming `stream_cleanup_track_refs(...)` yielding light `CleanupTrackRef` tuples without instantiating full `Track` objects (`< 64 MiB` at `100k` tracks).
  - Check `cache_revisions WHERE scope = 'catalog'` before serving `_taste_scores_cache` / `_genres_cache` / `_analytics_cache`, and bump `'catalog'` revision atomically on every SQLite/LanceDB write (`upsert_many`, `delete_by_ids`, `reset_embeddings`, `set_local_path`, cleanup chunks).
  - Preserve exact `get_track_taste_ranking` (`Dig -> For You` invariance!).
- Create: `backend/src/data/repositories/cleanup_run_repository.py` (`SQLiteCleanupRunRepository` chunked preview persistence & transactional delete chunks).
- Modify: `backend/src/container.py` (wire `colab_work_tracker`, `catalog_write_lock`, `cleanup_run_repository`, `staged_review_repository`).
- Modify: `backend/tests/data/test_track_repository.py`
- Create: `backend/tests/data/test_cleanup_run_repository.py`
- Sync docs: `docs/README.md`, `CODEBASE_CONTEXT.md`, `docs/features/database-and-performance.md`, `docs/features/colab-pilot.md`.

- [x] **Step 1: Write failing repository tests** (whole-artist mixed `source`, partial unknown years/genres, `scored_track_count`, streaming IDs without `Track` objects, cross-instance `cache_revisions` invalidation on `HybridTrackRepository`, `Dig -> For You` invariance).
- [x] **Step 2: Run tests to verify failure**
- [x] **Step 3: Implement `HybridTrackRepository` updates, `SQLiteCleanupRunRepository`, and `Container` wiring**
- [x] **Step 4: Run `cd backend && uv run pytest tests/domain/ tests/data/ -v` + sync Phase B docs**
- [x] **Step 5: Commit**
  `git commit -m "feat(data): implement whole-artist queries, streaming preview store, and cache revision coherence"`

---

# PHASE C — Mandatory Disposable Proof Gate (Including Two-Process & Ambiguity Proofs)

### Task 9: Comprehensive Disposable Storage & Two-Process Proof Suite (HARD GATE)

> **HARD GATE RULE:** Do **NOT** start Phase D until every proof below passes 100% on real disposable SQLite + LanceDB + real Colab ZIPs + real spawned OS subprocesses in `tmp_path` (`refuse_live_storage` enforced).

**Files:**
- Create: `backend/tests/data/test_cleanup_disposable_proof.py`

**Mandatory Acceptance Cases (`tmp_path` Real SQLite + LanceDB + Real Colab ZIPs + Real Subprocesses):**
1. **`test_proof_truth_table_whole_artist_scope_drift_and_safe_blocking`:**
   - Enforces the exact truth table (`cutoff=40, min_evidence=3, include_unindexed=True`: unindexed `0` matched, indexed sparse `1/90%` & `1/10%` spared, indexed unscored `2/None` spared, `== 40%` spared, `3/39.9%` matched), metadata-only rule skipping global score scan, `liked_only=True` propagation & digest binding, empty/no-op criteria rejection.
   - Verifies mixed-source artist spared, partial unknown year spared unless `include_unknown_year=True`, post-preview unrelated survivor untouched, post-preview sibling track triggers `CleanupDriftError` with 0 deletions, `"DJ Alpha"` deleted while `"DJ Alpha!"` survives AND `"dj alpha"` block is withheld (`blocks_withheld >= 1`) so follow-up `"DJ Alpha!"` fetch succeeds, planned-set protection, explicit `"Keep"` without liking, flipped `blacklist` choice rejected, unindexed tracks start with 0 LanceDB vectors and embedded survivors preserve vectors & `Dig -> For You` exact ranking!
2. **`test_proof_two_process_lock_pause_crash_recovery_and_cross_process_blacklist_cache`:**
   - **Real Subprocess Paused-Holder Test:** Spawn child OS process acquiring `catalog.write.lock` for `"index"`, confirm parent sees lock held, hold child paused longer than short diagnostic windows -> spawn Process B attempting cleanup/index/export -> fails immediately (`CatalogWriteBusyError`, zero LanceDB/SQLite writes) -> signal Child A to commit & release cleanly -> Process B succeeds!
   - **Real Subprocess Dead-Holder (`kill()`) Crash & Restart Recovery:** Child acquires lock during `deleting_tracks`, is hard-killed (`proc.kill()`), fresh Process B acquires OS lock cleanly without lease wait, sees `DirtyCleanupRecoveryError` blocking normal `IndexCatalog`/Colab export/planned-set writes, runs `retry_cleanup_run` to exact completion.
   - **All 3-Phase Fault Injections + Duplicate Claims:** failures during `deleting_vectors` before cursor, `deleting_tracks` mid-chunk, `updating_seeds` mid-finalization; `retry_cleanup_run` rejects `'previewed'`; second `retry` is idempotent; simultaneous claims race cleanly.
   - **Real Two-Process Blacklist Cache Invalidation:** Process A (`ManageCatalog`/`BlacklistRepo` warm cache) confirms `"Artist Z"` is unblocked -> Process B CLI subprocess blacklists `"Artist Z"` & exits -> warm Process A checks blacklist & calls `FetchArtistTracks("Artist Z")` on its **next call** and immediately rejects as blacklisted (no process restart!).
   - **Outer-Boundary Lock Re-Entrancy:** `FetchArtistTracks` -> `auto_index` acquires lock once cleanly without self-deadlock; planned-set edits, single-track `download`, `/reset-embeddings`, staging approve/dismiss coordinate cleanly.
3. **`test_proof_colab_ambiguous_shared_batch_pre_upgrade_migration_and_lifecycle`:**
   - **Identical Shared Batch Ambiguity:** Export `E1=[B1, B2]` (20 tracks) and `E2=[B1]` (identical first 10 tracks). Pass `B1` partial results without `export_id` or `upload_bytes` -> raises `AmbiguousExportAttributionError` sparing BOTH `E1` and `E2` (20 protected!). Pass E1's `upload_bytes` ZIP -> attributes strictly to `E1` (`E1` `'partial'`, `E2` still `'active'`); then pass E2's explicit result -> completes `E2` while all 20 tracks stay protected by `E1` until `E1`'s `B2` resolves or is discarded! Unambiguous single-file import keeps working directly.
   - **Pre-Upgrade Protection Before Results Arrive + Crash/Replay/Single-Delete:** Seed legacy v1/v2 `.colab_pilot_manifests.json` on pre-upgrade DB -> open upgraded store BEFORE results arrive -> assert tracks are immediately protected against cleanup AND single `delete_track`/`delete_artist`; crash between SQLite commit and JSON mirror write leaves SQLite authoritative; stale partial replay after `'completed'` preserves `'completed'`; `1 ok + 1 error` retains protection across independent `is_embedded=1`; corrupt `.colab_pilot_manifests.json` fails closed (`ColabProtectionUnavailableError`).
   - Also exercises `clone_disposable_snapshot` + real Colab export inside that clone.
4. **`test_proof_untrusted_crawl_staging_comma_artist_and_100k_streaming_memory`:**
   - `CrawlITunesSeeds` (`itunes-crawl`) broad `"Dance"` / unknown tag writes ONLY to `staged_review_tracks` (0 `tracks`, 0 `seed_artists`, 0 audio fetches even across follow-up `FetchCatalogMetadata`); `"Earth, Wind & Fire"` preserved through `JobManager`; idempotent staging approve skips rows blacklisted by another process.
   - **`100,000`-track disposable catalog (`~10,000` artists):** measures `tracemalloc` peak heap during streaming `prepare_cleanup_preview` and `execute_cleanup_run` -> asserts **peak allocation `< 64 MiB`** each and bounded wall-clock completion.

- [x] **Step 1: Write `backend/tests/data/test_cleanup_disposable_proof.py`**
- [x] **Step 2: Run `cd backend && uv run pytest tests/data/test_cleanup_disposable_proof.py -v` and verify 100% PASS (HARD GATE)**
- [x] **Step 3: Commit**
  `git commit -m "test(proof): prove two-process locking, cache sync, Colab ambiguity/upgrade, truth table, and 100k streaming RAM"`

---

# PHASE D — Preview-Bound API/CLI/UI + Settings + Paginated Hub + Browser Gate

### Task 10: Preview-Only Selection API, Strict Confirm Binding, Staging Routes & Compatibility Tests

> **Prerequisite:** Task 9 proof suite passed 100%.

**Files:**
- Modify: `backend/src/presentation/api/schemas.py`, `backend/src/presentation/api/routes/catalog.py`, `backend/src/presentation/api/routes/pilot.py`
- Modify: `backend/src/presentation/cli/commands.py` (CLI preview -> confirm -> `execute_cleanup_run` + `cleanup-retry <run_id>` + `pilot discard`)
- Modify: `backend/tests/presentation/api_fakes.py`, `backend/tests/presentation/test_api_routes.py`

**Strict Endpoint Contracts (Resolving Approval Check Issues 1 & 5):**
- `POST /api/catalog/artists/bulk-cleanup/preview`: accepts all filter fields + **`liked_only`** + **`explicit_artists`** + `excluded_artists` + `protect_*` + `blacklist` + `reason`. Returns `422` for empty criteria or `explicit_artists=[]`.
- `POST /api/catalog/artists/bulk-cleanup`: REQUIRES `{preview_id, preview_digest, blacklist}` -> `execute_cleanup_run` (`422` if preview keys absent, `409` on drift, digest/blacklist mismatch, Colab protection, or busy/dirty lock).
- `POST /api/catalog/artists/bulk-delete`: STRICTLY REQUIRES `{preview_id, preview_digest, blacklist}` (`422 Preview Required` if raw `artist_names` sent without preview — NEVER previews or deletes directly on `artist_names`!).
- `GET /api/catalog/artists/bulk-cleanup/previews/{preview_id}/tracks`, `GET /api/catalog/artists/bulk-cleanup/runs/latest`, `POST /api/catalog/artists/bulk-cleanup/runs/{run_id}/retry`, `GET/POST /api/catalog/staging/{,approve,dismiss}`, `POST /api/pilot/exports/{export_id}/discard`.
- Include API-level tests for truth-table sparse/unscored/cutoff/`liked_only`/empty-criteria cases AND mixed-version safety (`old-UI -> new-API` raw `/bulk-delete` / unpreviewed `/bulk-cleanup` -> `422`, zero writes; `new-UI -> old-API` selection calling `/bulk-cleanup/preview` with `explicit_artists` -> `422` on old handler, zero writes; `/purge-malformed` -> `404` on old handler, zero writes).

- [ ] **Step 1: Write failing API/CLI tests (including truth-table API checks & mixed-version zero-write guarantees)**
- [ ] **Step 2: Run tests to verify failure**
- [ ] **Step 3: Implement routes, schemas, CLI commands & test fakes**
- [ ] **Step 4: Run `cd backend && uv run pytest tests/presentation/ -v`**
- [ ] **Step 5: Commit**
  `git commit -m "feat(api): enforce preview-only selection endpoint, confirm digest binding, staging & discard routes"`

---

### Task 11: Settings Store & UI — `artistsPerPage` (`25, 50, 75, 100, 150, 200`)

**Files:**
- Create: `frontend/src/stores/settingsHelpers.ts` (zero npm/DOM imports)
- Modify: `frontend/src/stores/settingsStore.ts`, `frontend/src/views/Settings.tsx`
- Create: `frontend/tests/settingsStore.test.ts`

- [ ] **Step 1: Write failing `frontend/tests/settingsStore.test.ts`**
- [ ] **Step 2: Run `cd frontend && node --experimental-strip-types --test tests/settingsStore.test.ts` (expect FAIL)**
- [ ] **Step 3: Implement `settingsHelpers.ts` & Settings UI selector (`artistsPerPage` default `50`)**
- [ ] **Step 4: Run `cd frontend && npm run build && node --experimental-strip-types --test tests/*.test.ts`**
- [ ] **Step 5: Commit**
  `git commit -m "feat(settings): add configurable artistsPerPage (25-200) option"`

---

### Task 12: Paginated `ArtistsHub`, Preview-Only Selection UI, Malformed Purge Button, Inline `▶` Play & Review Queue

**Files:**
- Modify: `frontend/src/types/apiTypes.ts`, `frontend/src/api/client.ts`
- Create: `frontend/src/views/artistPagination.ts` (pure helpers)
- Create: `frontend/src/components/ArtistCleanupPanel.tsx`
- Modify: `frontend/src/views/Library.tsx`, `frontend/src/views/Pipeline.tsx` (active/partial Colab exports + Discard action)
- Create: `frontend/tests/artistPagination.test.ts` & update `frontend/tests/pipelineParams.test.ts` / `client.ts` unit checks

**UX & Safety Rules:**
1. Remove redundant `TRACKS` button in `ArtistsHub`; clicking artist opens `ArtistModal`.
2. Inline `▶` / `❚❚` Play button guarded by monotonic `playRequestSeqRef`; zero passive background audio downloads.
3. Numbered pagination using `artistsPerPage` (`« First`, `‹ Prev`, page window, `Next ›`, `Last »`, jump input, `"Showing X–Y of Z"`, reset to `1` on filter/sort/size change, clamp page after delete, monotonic sequence guard).
4. **Selection & Filter Preview-Only Protocol:** Both "Cleanup Selected" (using `explicit_artists`) and filter cleanup call `api.bulkCleanupPreview(...)` (`POST /api/catalog/artists/bulk-cleanup/preview`) — **`api.bulkDeleteArtists` NEVER sends raw `artist_names`!** Confirm button stays disabled until valid `preview_id` + `preview_digest` match current UI criteria, `excluded_artists`, and `blacklist` choice (`Delete Only` vs `Delete & Block`).
5. **Single-Phase Malformed Seed Purge UI:** `PURGE MALFORMED )[` button in `SeedsBlacklist` (`Library.tsx`) calls ONLY `POST /api/catalog/seeds/purge-malformed`.
6. **Review Queue & Fetch Safety:** Preserve active `liked_only` filter in `ArtistCleanupPanel`; show `scored / total`, match reasons vs single-title hints, `"Keep (Exclude)"` button, Colab/planned-set/withheld-block warnings, retry banner, Staging Review tab (`Approve` / `Dismiss & Block`), and structured `artists: [...]` array when calling `fetch-artist` (comma-safe `"Earth, Wind & Fire"`).

- [ ] **Step 1: Write failing frontend tests (`artistPagination.test.ts` + preview-only client/selection payload assertion ensuring selection preview never hits `/bulk-delete`)**
- [ ] **Step 2: Run Node tests to verify failure**
- [ ] **Step 3: Implement `artistPagination.ts`, `ArtistCleanupPanel.tsx`, `ArtistsHub`, `SeedsBlacklist` purge button, and Pipeline export discard UI**
- [ ] **Step 4: Run `cd frontend && npm run build && node --experimental-strip-types --test tests/*.test.ts`**
- [ ] **Step 5: Commit**
  `git commit -m "feat(ui): ship numbered pagination, race-safe play, preview-only selection cleanup, and staging review"`

---

### Task 13: Browser Race Suite, Full Test Gate, Disposable Clone Smoke & Phase D Doc Sync

**Files:**
- Modify: `backend/tests/presentation/test_library_pagination_races.py` (numbered pagination, rapid page/filter changes, ♥ like during preview, post-delete page clamping, delayed A -> B inline `▶` audition guard, preview-only `/bulk-cleanup/preview` verification for selection cleanup, zero passive audio downloads; build required — no silent skip!)
- Sync docs: `docs/README.md`, `CODEBASE_CONTEXT.md`, `AGENTS.md` (if commands/layout changed), `docs/features/*.md`.

- [ ] **Step 1: Build production frontend bundle**
  Run: `cd frontend && npm run build && node --experimental-strip-types --test tests/*.test.ts`
- [ ] **Step 2: Run Playwright race suite & full backend suite**
  Run: `cd backend && uv run pytest tests/presentation/test_library_pagination_races.py -v`
  Run: `cd backend && uv run pytest -q && uv run pytest tests/domain/test_domain_purity.py -q`
  *(Note: pre-existing offline `ruff` dev-dependency absence in `backend/pyproject.toml` is documented in `docs/README.md` as deferred outside this feature's scope; if `ruff` is present, run `ruff check src tests` cleanly on modified files.)*
- [ ] **Step 3: Disposable clone smoke check (`%TEMP%`, ZERO live `storage/` writes)**
  Clone via `clone_disposable_snapshot` (`refuse_live_storage`), benchmark `68k+` artist summary queries and `100k`-scale preview `tracemalloc < 64 MiB`, verify real Colab export/import lifecycle inside clone only, remove temp directory cleanly afterward.
- [ ] **Step 4: Final doc sync & mark feature Shipped in `docs/README.md`**
- [ ] **Step 5: Final commit**
  `git commit -m "test(browser): verify pagination/cleanup races and sync shipped feature documentation"`

---

## Plan Self-Review (Approval Check Reconciliation)

1. **Issue 1 (`include_unindexed` vs `min_taste_evidence`, `liked_only`, empty criteria):** Covered in Task 7 (`BulkCleanupCriteria` + `ManageCatalog`), Task 8 (`HybridTrackRepository`), Task 9 (`test_proof_truth_table_...`), and Task 10 (API tests).
2. **Issue 2 (Uncontradictory fetch precedence, Ambient/Downtempo block preserved, `itunes-crawl` untrusted, comma-safe `JobManager`, `seed_artists.status` migration, idempotent staging):** Covered in Tasks 1, 2, 3, and Task 9.
3. **Issue 3 (Shared-batch Colab ambiguity `E1=[B1,B2]` vs `E2=[B1]`, pre-upgrade ledger migration, SQLite > JSON, stale replay, single-delete Colab guard):** Covered in Tasks 5, 7, and Task 9.
4. **Issue 4 (OS cross-process file lock, outer-boundary re-entrancy, complete writer set incl. `set_helper`/`/reset-embeddings`/download, `cache_revisions` + real two-process tests):** Covered in Tasks 5, 6, 8, and Task 9.
5. **Issue 5 & Executability (Never `/bulk-delete` for selection preview, new/old client-server zero-write proofs, Task 5 upfront schemas, single-phase UI button in Task 12, aligned `100k < 64 MiB` benchmark, honest offline `ruff` note):** Covered in Tasks 3, 5, 9, 10, 12, and 13.

## Execution Handoff

Spec and Plan are amended for all five GPT Astra approval-check findings and executability notes. **No application source code has been modified.** Waiting for user/reviewer approval before creating the feature worktree and starting **Phase A / Task 1**.
