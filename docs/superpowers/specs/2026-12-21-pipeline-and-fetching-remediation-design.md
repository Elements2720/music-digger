# Pipeline & Fetching Deep Remediation Design Spec

- **Date:** `2026-12-21`
- **Status:** Audited (Round 3 `APPROVED`) — Ready for User Approval
- **Base Commit:** `master` @ `57a70e2`
- **Audit Record:** [2026-12-21-pipeline-and-fetching-full-audit.md](../reviews/2026-12-21-pipeline-and-fetching-full-audit.md)
- **Plan Audit:** [2026-12-21-pipeline-and-fetching-remediation-plan-audit.md](../reviews/2026-12-21-pipeline-and-fetching-remediation-plan-audit.md)

## Goal

Fix every root-cause bug, silent data-loss path, contract drift, telemetry failure, and UX blind spot across **Stage 1 (`ADD MUSIC`) → Stage 2 (`FETCH TRACKS`) → Stage 3 (`INDEX AUDIO`) → `/library` (`SeedsBlacklist` & `StagingReview`)**, so that:
1. Adding or discovering artists genuinely expands *new* eligible pending seeds without clobbering higher-trust sources, mis-matching Deezer IDs, or starving BFS expansion.
2. Stage 2 truthfully displays fetchable trusted vs. untrusted (`itunes-snowball`) pending counts, lets users explicitly include/purge/promote untrusted seeds, and surfaces `tracks_staged` and `rate_limited` end-to-end.
3. Live run telemetry shows real progress (`processed/total`), non-blank final summaries, real VRAM/RAM memory, and next-step CTAs — without hammering `GET /api/jobs/current` every second during healthy SSE streams.
4. Stage 3 index preview and execution share consistent local/preview parity, protect `embed_source='local_core'` from downgrade, and self-heal dead downloaded `local_path` entries without poisoning preview `index_failures`.

## Non-Goals & Explicitly Deferred Items

- **Zero new third-party dependencies** in `backend/pyproject.toml` or `frontend/package.json`.
- `backend/src/domain/` stays **100% Python stdlib** (`tests/domain/test_domain_purity.py` must pass unmodified; zero `Path.is_file()` or filesystem I/O inside `domain/`).
- Keep `laion/clap-htsat-unfused`, `SIM118` ignored, native `<audio>`, `ANALYSIS_MAX_WORKERS=6`, `CLAP_BATCH_SIZE=auto`, and `DownloadTracks` zero-LanceDB/CLAP.
- **No automatic destructive mutations** on the 9 spelling-split artist pairs in `tracks`, the 6 edge-genre rows in `tracks`, the 29 stale `liked-artist` seeds, the 1 corrupted `Monostone` local file, or the 20 stale `cleanup_runs` rows — those remain optional manual DB hygiene tasks.
- **Explicitly deferred (out of scope for this remediation):**
  - `POST /api/pilot/export` already accepts `min_year`, `allowed_genres`, `electronic_only`, `allow_missing_genre` (`pilot.py:168-174`); exposing those filter inputs in the Colab export UI card is deferred.
  - `import-local` `min_duration`/`max_duration` (`60..900 s`) UI/CLI flags are deferred.
  - `index.limit` intentionally remains **`0` (ALL)** in the `/pipeline` UI (`pipelineParams.ts:30`) vs **`500`** in backend API/CLI defaults (`job_schemas.py:215`, `pipeline_commands.py:33`) for safety against accidental huge un-scoped CLI runs; document clearly in `pipelineParams.ts` and `IndexAudioStage`.
  - `deezer_seed_crawler.py:548` HTTP `403` vs `429` handling is deferred (Deezer rate-limit behavior is kept intact; only `itunes_provider.py` separates `403` from `429`).
  - Automatic skipping of `pending` seeds that already have `>= 1` track in `tracks` is **intentionally NOT done** in `FetchCatalogMetadata._select_seeds` (a compilation/local artist with 1 track legitimately still needs a full iTunes pull).
  - `purge_malformed_seeds_report` keeps its existing SQL `exclude_malformed` predicate so dry-run preview counts match the exact `DELETE` statement; narrowing balanced-paren handling is deferred.

---

## Pillar A — Seed Trust Hierarchy, Conflict-Safe SQLite v5 & Discovery Engine Fix

### A1. Explicit Source Trust Hierarchy & Normalization (`domain/genres.py`)
- Add `SOURCE_TRUST_RANK: Mapping[str, int]` using stdlib `types.MappingProxyType` (higher wins):
  - `100`: `"user"`
  - `90`: `"liked-artist"`
  - `85`: `"local-library"`
  - `80`: `"dj-set"`
  - `70`: `"user-approved-review"`
  - `60`: `"liked-related"`
  - `55`: `"deezer-graph"`, `"deezer"`
  - `50`: `"llm"`
  - `45`: `"itunes-crawl"` *(promoted into `TRUSTED_SEED_SOURCES` for **Stage 2 seed selection** because it is created exclusively by explicit user keyword/label runs in Stage 1; raw keyword ingestion in `crawl_itunes_seeds.py` intentionally keeps `trusted_artist=False` so broad/unknown tags on keyword hits still route to Staging Review)*
  - `20`: `"itunes-snowball"` *(remains in `UNTRUSTED_DISCOVERY_SOURCES`)*
  - `0`: `"unknown"` (and any unrecognized string)
- Helper `seed_source_rank(source: str | None) -> int`.
- **Keep `_normalize_text` (`genres.py:265-268`) intact** so `artist_matches_name_pattern` continues matching hyphenated keywords like `"lo-fi"` (`test_genres.py:229`). Switch **only** `artist_matches_query` to `normalize_artist_key` (`domain/_validation.py:45-61`) so punctuation/ampersand spacing differences (`"Guy J."` vs `"Guy J"`, `"Dok&Martin"` vs `"Dok & Martin"`, `"Basil O'Glue"` vs `"Basil o Glue"`) match identically.

### A2. SQLite `SCHEMA_USER_VERSION = 5` & Indexes (`data/datasources/local/sqlite_client.py`)
- **Hardcode `PRAGMA user_version = 4` (and `user_version = 4`)** at `sqlite_client.py:814` (replacing `f"PRAGMA user_version = {SCHEMA_USER_VERSION}"`) so DBs migrating from `< 4` **never skip** the `if user_version < 5:` block!
- Bump `SCHEMA_USER_VERSION = 5`.
- Add indexes (in both fresh DDL and `if user_version < 5:` migration):
  - `CREATE INDEX IF NOT EXISTS idx_seed_artists_source_priority ON seed_artists(LOWER(source), priority_score DESC, name COLLATE NOCASE ASC);`
  - `CREATE INDEX IF NOT EXISTS idx_seed_artists_status_source_priority ON seed_artists(status, LOWER(source), priority_score DESC, name COLLATE NOCASE ASC);`
- One-time idempotent repair inside `if user_version < 5:` (restores clobbered rows from the `2026-12-21 20:00:11` incident without deleting any rows; note `tracks` stores `normalized_key = 'artist|title'`, **not** `artist_normalized`, while `liked_artists` stores `normalized_key`):
  - Restore `source = 'liked-artist'` where `LOWER(source) IN ('liked-related', 'deezer-graph', 'itunes-snowball')` AND `EXISTS (SELECT 1 FROM liked_artists la WHERE la.normalized_key = seed_artists.name_normalized)`.
  - Restore `source = 'local-library'` where `LOWER(source) = 'liked-related'` AND NOT in `liked_artists` AND `EXISTS (SELECT 1 FROM tracks t WHERE t.source = 'local' AND substr(t.normalized_key, 1, instr(t.normalized_key, '|') - 1) = seed_artists.name_normalized)`.
- Finish `if user_version < 5:` with `PRAGMA user_version = 5`.

### A3. Conflict-Safe `SQLiteSeedRepository` (`data/repositories/seed_repository.py`)
- Replace unqualified `ON CONFLICT DO UPDATE` in `_UPSERT_SQL` and `_DISCOVERY_SQL` with explicit **`ON CONFLICT(name_normalized) DO UPDATE`**.
- Source preservation in both SQL statements uses `SOURCE_TRUST_RANK` via a generated SQL `CASE` expression: update `source = excluded.source` **only** when `rank(excluded.source) > rank(seed_artists.source)`.
- **Atomic `deezer_id` collision guard inside `BEGIN IMMEDIATE`:** Execute the batch `(name_normalized, deezer_id)` conflict pre-check **and** `executemany` inside the **same `async with self._sqlite.transaction() as connection:`** block (zero TOCTOU race):
  - If an incoming seed's `deezer_id` is already owned by a *different* `name_normalized` row, pass `deezer_id = None` on the incoming row so `idx_seed_artists_deezer_id` can never silently hijack the wrong artist or raise `IntegrityError`.
  - Deduplicate `deezer_id` within the same incoming batch (first occurrence keeps `deezer_id`, duplicates pass `None`).
  - **Deliberate behavior change:** Previously `test_sqlite_seed_repository.py:60-76` (`test_upsert_merges_when_deezer_id_collides_with_different_name`) expected 2 distinct names sharing a `deezer_id` to merge into `count() == 1`. Under this fix, it intentionally keeps `count() == 2` (original row retains `deezer_id="42"` & `priority_score=0.7`; second row inserts with `external_id=None`).
- Make `list_by_source`, `excluded_sources`, `list_seeds(source=...)`, and `purge_seeds(source=..., exclude_sources=...)` case-insensitive via `LOWER(source)`.
- Add `exclude_blacklisted: bool = False` on `list_by_status(...)`: filter with SQL `NOT EXISTS (SELECT 1 FROM blacklist b WHERE b.kind = 'artist' AND b.normalized_key = seed_artists.name_normalized)`. (`normalize_seed_name` is an alias for `normalize_artist_key` in `data/normalization.py:17`, so keys match identically.) Also ensure `SQLiteBlacklistRepository.add()` normalizes `entry.normalized_key` with `normalize_artist_key` **only when `entry.kind == "artist"`**; for `entry.kind == "track"`, normalize `"|"`-split halves with `normalize_track_key` (preserving the `"|"` delimiter — never call `normalize_artist_key` on `"track"` keys!).
  - **Query-plan note:** Single-source `LOWER(source) = ? ORDER BY priority_score DESC, name COLLATE NOCASE ASC` runs via covering index `idx_seed_artists_source_priority` with zero temp B-tree; multi-source `WHERE status = ? AND LOWER(source) IN (...)` uses covering index `idx_seed_artists_status_source_priority` + `USE TEMP B-TREE FOR ORDER BY` (normal SQLite behavior for multi-value `IN` with trailing sort columns).
- **Concrete non-abstract default methods on `ISeedRepository`** (so existing test fakes never break):
  - `record_discovery_detailed(seeds, *, priority_increment=0.05) -> SeedWriteSummary` (default delegates to `record_discovery`, returning `SeedWriteSummary(inserted_pending=written, updated_existing=0, skipped_blacklisted=0)`).
  - `list_known_artist_keys() -> frozenset[str]` (default returns `frozenset()`).
  - `promote_seeds(names: Sequence[str], *, reset_status_to_pending: bool = False) -> int` (default returns `0`; SQLite implementation chunks `names` by `900` bind variables and promotes matching rows to `source='user'`, resetting `status='pending'` only when requested).
- Keep existing `record_discovery(...) -> int` returning accurate modified/inserted row count.
- **Honest `get_dashboard_counts()` & `get_breakdown()`:**
  - `get_dashboard_counts()` returns: `total`, `pending`, `trusted_pending`, `untrusted_pending`, `fetched`, `failed`, `review_only`, `filtered_empty`, `electronic`, `general`.
  - `SeedSourceStat`: add `trusted: bool = False`.
  - `SeedBreakdown`: add `trusted_pending: int = 0`, `untrusted_pending: int = 0`, `review_only: int = 0`, `filtered_empty: int = 0`.

### A4. Fix `DeezerSeedCrawler`, `BuildSeedList`, `FetchArtistTracks` & `artist_parser.py`
- **`DeezerSeedCrawler` (`data/datasources/remote/deezer_seed_crawler.py`):**
  - `_resolve_artist_id(name)`: fetch `data` (up to 10 results), match strictly using `normalize_artist_key(item["name"]) == normalize_artist_key(name)` (never blindly accept `data[0]["id"]`; return `None` if no match).
  - Add optional `exclude_artists: Sequence[str] = ()` to `ISeedDiscovery.discover()` and `DeezerSeedCrawler.discover()`. Normalize `visited`, `seeds`, and `exclude_artists` with `normalize_artist_key`.
  - **Fix BFS root starvation in `_discover_electronic`:**
    - When `seed_artists` is supplied (`use_local_seeds=True` or `use_liked_seeds=True`), `depth == 0` roots are strictly **expansion roots** — resolved to Deezer IDs and expanded for `depth >= 1` related artists, **NOT** added to `seeds` or counted against `electronic_limit`!
    - Any candidate whose `normalize_artist_key` is in `excluded_keys` is **NOT** added to `seeds` or counted against `electronic_limit` (though if `depth == 0` or `depth < max_depth`, it can still be traversed to discover neighbors).
    - When `seed_artists` is `None` (default `CORE_ELECTRONIC_ARTISTS`), roots already in `excluded_keys` do not consume `electronic_limit` slots.
- **`BuildSeedList` (`domain/use_cases/build_seed_list.py`):**
  - Add optional `blacklist_repository: IBlacklistRepository | None = None` and `track_repository: ITrackRepository | None = None` kwargs on `__init__` (wired in `container.py`).
  - Filter out malformed roots via `is_corrupted_artist_name`.
  - Pull `liked` roots **before** `local` roots (interleaved if both are checked). When `use_local_seeds=True` and `track_repository` is supplied, also supplement with distinct `source='local'` track artists (from `list_artists_summary(source="local", limit=100)` or similar) so local artists missing from `seed_artists` still act as expansion roots.
  - Build `excluded_keys` from explicit `exclude_artists`, `seed_repository.list_known_artist_keys()` (when `use_deezer=True`), and `blacklist_repository.get_blocked_artist_keys()` (when wired). Pass `exclude_artists=tuple(excluded_keys)` to Deezer (only when non-empty, preserving existing `discovery.calls` tests!) and LLM.
  - Tag **`source="liked-related"` ONLY on discovered `category == "electronic"` seeds when `use_liked_seeds=True`** — NEVER relabel `general` chart seeds!
  - If `llm_count > 0` and `llm_genres` and `self._llm_service is None`: raise `RuntimeError("No LLM service is configured (check LLM_BASE_URL / LLM_API_KEY / LLM_MODEL).")` instead of silently returning `0` with `status="done"`. (Note: when `MultiLLMClient` *is* configured but Ollama is offline, `MultiLLMClient` already raises `LLMError`.)
  - Add `new_pending: int = 0` and `already_known: int = 0` to `BuildSeedListResult`.
- **`FetchArtistTracks` (`domain/use_cases/fetch_artist_tracks.py`):**
  - Add `tracks_staged: int = 0` to `FetchArtistResult` (capture return value of `stage_tracks(review_items)`).
  - Fix `tracks_found` to report raw provider tracks (`len(tracks)`) matching `FetchMetadataResult`.
  - Do NOT overwrite an existing `fetched` seed's status to `review_only` / `filtered_empty` when `tracks_saved == 0`.
  - Use `seed_discovery.list_related_artists(artist_name, limit=related_limit)` when `discover_related=True` (instead of `discover(...)` which stole 1 slot for the root and clobbered the root's source).
  - Pass `strict_artist_match` and `trusted_artist` cleanly (`trusted_artist=True` for explicit user single-artist fetch).
- **`artist_parser.py` (`data/datasources/remote/artist_parser.py`):**
  - Strip trailing remix role tokens (`extended`, `original`, `radio`, `club`, `dub`, `vip`, `instrumental`, `acoustic`) **before** extracting remix credits, and split remix credit strings on `,` / ` x ` / `;` / `+` / `|` (fixing `"Anyma x Layton Giordani Extended"` and `"Konstantin Sibold, ZAC, CARMEE"`).
  - Keep existing passing `test_artist_parser.py` cases green.
- **`ImportLocalLibrary` (`domain/use_cases/import_local_library.py`):**
  - Only call `_seed_artists` for `all_hydrated_tracks` (newly imported/hydrated tracks), NOT `scanned_tracks` on no-op re-imports.
  - Add optional `blacklist_repository: IBlacklistRepository | None = None` on `__init__` (wired in `container.py`); pre-filter scanned tracks against blacklist before CPU decode / GPU embedding so blacklisted files aren't wasted or counted as embedded.

---

## Pillar B — Stage 2 Fetching Truthfulness, iTunes Reliability & Seeds/Staging Triage

### B1. Honest Seed Counts Across API & CLI
- Extend `SeedCountsDTO` (`schemas.py:345-351`), `SeedSourceStatDTO` (`:607-612`), and `SeedBreakdownDTO` (`:615-620`) with optional defaults (`= 0` / `= False` in Pydantic so partial test mocks remain compatible, while live API always populates them):
  - `SeedCountsDTO`: `trusted_pending: int = 0`, `untrusted_pending: int = 0`, `review_only: int = 0`, `filtered_empty: int = 0`.
  - `SeedSourceStatDTO`: `trusted: bool = False`.
  - `SeedBreakdownDTO`: `trusted_pending: int = 0`, `untrusted_pending: int = 0`, `review_only: int = 0`, `filtered_empty: int = 0`.
- Update `GET /api/stats` (`routes/catalog.py:147-168`) to use `seeds.get_dashboard_counts()` (1 query instead of 5) and include all new fields.
- Update `dig stats` (`presentation/cli/commands.py:73-98`) to display `trusted pending` vs `snowball/untrusted pending` (plus `review_only`/`filtered_empty` when non-zero).
- Add `POST /api/catalog/seeds/promote`: request `SeedPromoteRequest(names: list[str] = Field(min_length=1, max_length=500), reset_to_pending: bool = False)` → response `SeedPromoteResponse(promoted: int)`, protected by `acquire_catalog_write_lock`.

### B2. `ITunesProvider`, Per-Request Timeouts & `ManageCatalog`
- **`itunes_provider.py`:**
  - Stop treating HTTP `403` identically to `429`: `429` (and genuine rate-limit bodies) triggers retry + `ProviderRateLimitError`; `403` raises `ProviderError` without aborting the entire batch.
  - Tighten `is_va_name` (`:252`): remove `keyword_lower in cname_lower` so single-artist albums named e.g. `"Afterlife"` or `"Techno Chronicles"` don't burn `/lookup` calls.
  - Over-fetch candidate pool (`min(200, limit * 2)` on `list_artist_tracks` when `limit < 200`) so duration/preview/dedup don't starve small `limit` requests unnecessarily.
  - Use `normalize_artist_key` for search cache keys.
- **Per-request `timeout=` on injected `httpx.AsyncClient`:**
  - `MultiLLMClient` (`multi_llm_client.py:135,141,397`) and `FFmpegAudioDecoder` (`ffmpeg_decoder.py:458,476`) **already** pass per-request timeouts.
  - Add `self._timeout_seconds = timeout_seconds` to **both** `ITunesProvider.__init__` (`itunes_provider.py:75-112`) and `DeezerSeedCrawler.__init__` (`deezer_seed_crawler.py:146-179`), then pass explicit `timeout=self._timeout_seconds` on requests inside **`ITunesProvider`** (`:284,474`) and **`DeezerSeedCrawler`** (`:542`) so the shared `httpx.AsyncClient`'s 30s default never overrides `deezer_timeout_seconds` or `itunes_timeout_seconds`.
- **`manage_catalog.py` & `schemas.py`:**
  - `preview_remote_artist`: keep explicit `trusted = is_trusted_seed_source(existing_seed.source) if existing_seed is not None else True`, and add `seed_source: str | None = None` + `is_trusted: bool = True` to `ArtistLivePreviewResult`, `ArtistLivePreviewResponse` (`schemas.py:717-727`), and `artist_live_preview_payload` (`schemas.py:1196-1208`).
  - `discover_related_from_taste`: include `has_local=True` tracks (not only `source="local"`) and batch seed lookups (avoiding N+1 `get_by_name`).

### B3. Stage 2 UI (`FetchTracksStage.tsx`, `PipelineFunnelTabs.tsx`), `SeedsBlacklist` & `StagingReview`
- **`PipelineFunnelTabs.tsx`:**
  - Stage 2 tab subtitle shows **`{fmtCount(trustedPending)} ready`** (+ subtle note `· {fmtCount(untrustedPending)} snowball` when `untrustedPending > 0` and `trustedPending === 0`).
- **`FetchTracksStage.tsx` & `pipelineParams.ts`:**
  - Add `trusted_seeds_only` (default `true`, exposed as inverted checkbox **`Include snowball / untrusted seeds`**), `retry_filtered` (default `false`), and `strict_review_broad_electronic` (default `true`) inside `Advanced options`; add `max={5000}` on `artists_limit`.
  - Compute `effectiveAvailable = trusted_seeds_only ? (stats?.seeds?.trusted_pending ?? 0) : (stats?.seeds?.pending ?? 0)`.
  - Display: **`{trustedPending} trusted pending seeds ready`** (plus `· {untrustedPending} untrusted snowball seeds hidden` when `untrustedPending > 0`).
  - When `effectiveAvailable === 0` and `!retry_failed` and `!retry_filtered`: show an inline guidance card with 2 one-click buttons (**`Discover in Stage 1`** → switches to Stage 1, and **`Include snowball seeds`** when `untrustedPending > 0`) and disable `FETCH PENDING TRACKS`.
  - Update `defaultsSummary` to include trust scope (`Trusted only` vs `All incl. snowball`).
- **`SeedsBlacklist` (`/library?tab=seeds`):**
  - Render compact **Source Breakdown** strip from `seeds.breakdown.by_source` showing `TRUSTED` vs `SNOWBALL` counts + `review_only` / `filtered_empty` counts.
  - Add **`source` dropdown filter**, **`review_only` & `filtered_empty` status pills**, **`limit`/`offset` pagination** (`Prev` / `Next`), **`TRUSTED` / `SNOWBALL` pill** per row, **`PROMOTE`** action (row & batch via `POST /api/catalog/seeds/promote`), **`PURGE SNOWBALL`** (`source="itunes-snowball", status="pending"` with confirm), **dry-run count preview** on `PURGE MALFORMED`, and explicit `status="pending"` label on `PURGE GENERAL`.
- **`StagingReview` (`/library?tab=staging`):**
  - Add 30s audio preview play button (using `playerStore.play()`), **`DISMISS`** (`blacklistArtist: false`) alongside **`DISMISS & BLOCK`** (`blacklistArtist: true`), **`reason` & `artist` filter inputs**, **`limit`/`offset` pagination**, and **bulk approve / dismiss**.
  - On the **`STAGING REVIEW`** tab button, keep `aria-label="STAGING REVIEW"` with any numeric count badge marked `aria-hidden="true"` so exact accessible-name tab selectors (`get_by_role("tab", name="STAGING REVIEW")`) stay unbroken.

---

## Pillar C — `JobManager` Telemetry, Honest Progress/Logs, SSE Heartbeat & Cache Sync

### C1. Backend `JobManager`, Schemas & SSE (`presentation/api/{job_manager,schemas}.py`, `presentation/cli/shared.py`)
- Add `memory: dict[str, Any] | None = None` on `JobState` **AND** `JobSnapshotDTO` (`schemas.py:875-889`), hydrated from `self._cached_memory` on `_prime_memory`, every `_progress`, `snapshot()`, and `_emit_final()`.
- Add `"heartbeat"` to `JobEventDTO.type` (`schemas.py:905`: `Literal["state", "progress", "done", "error", "cancelled", "heartbeat"]`) and `ts: float | None = None`.
- Fix final state & human-readable `job.message` in **every** `_run_*` method:
  - `_run_fetch_metadata`: include `tracks_staged` in `job.result`; set `job.processed = result.artists_processed`, `job.failed = result.artists_failed`, `job.total = result.artists_processed + result.artists_failed`; set clear summary message (`"Fetched 3 artist(s): 20 found, 5 saved, 2 staged."` or `"No eligible pending seeds matched current filters (enable 'Include snowball seeds' or add seeds in Stage 1)."`). Forward `progress` into `auto_index`.
  - `_run_seed_crawl`: include `new_pending` and `already_known` in `job.result`; set final message (`"Added 42 new pending seeds (58 already known)."` or `"0 new pending seeds — all 100 discovered artists were already known."`).
  - `_run_seed_llm`: emit initial/final progress with `total`/`processed` and clear summary message.
  - `_run_seed_itunes`: include `tracks_staged` and `rate_limited` in `job.result`; set `job.stage = "rate-limited"` when rate-limited; set `job.processed = result.terms_processed` and summary message.
  - `_run_fetch_artist`: wrap each artist in `try/except Exception` (recording `artists_failed` without aborting the batch), do NOT forward premature `"done"` stage before `job.processed += 1`, include `tracks_staged` and `artists_failed` in `job.result`, and set clear summary message.
  - `_run_index`: set clear final `job.message` and include `effective_cpu_workers`, `effective_decode_workers`, `window_batch_sizes` in `job.result`.
  - `_run_download_tracks`: set `job.stage = "done"` and final summary message **directly** on success (not via `_progress(...)`, preserving progress event history) including `reindexed` count when `auto_reindex=True`.
- Broadcast `{"type": "state", "job": job.snapshot()}` in `start()` (matching `start_pilot_import`).
- Emit JSON `ServerSentEvent(data={"type": "heartbeat", "ts": time.time()})` every `_HEARTBEAT_SECONDS = 10.0` instead of invisible SSE comment frames (`job_manager.py:337`).
- Compute rolling `eta_seconds` inside `_progress()` whenever `processed > 0 and total > processed` and elapsed `>= 2.0 s` (when not overridden by `import-colab` telemetry).
- Update `cli/shared.py:45-54` (`_print_seed_result`) to display `new_pending` and `already_known` for `dig seed-crawl`.

### C2. Frontend `jobsStore.ts`, `App.tsx` & Stage 1/2/3 UX
- **`jobsStore.ts`:**
  - `formatJobLog()`: use `||` instead of `??` for empty strings, and format a readable fallback from `event.result` when `message` is empty (never emit blank `DONE: `).
  - Handle `event.type === "heartbeat"` by updating `lastSseAt = Date.now()` without adding a console log line.
  - Fix `ensureFallbackPoll()`: poll `GET /api/jobs/current` **only** when `streamState !== "open"` OR `Date.now() - lastSseAt >= 15_000`.
  - Fix `refresh()`: call `closeActiveStream()` when `!res.active`, hydrate `memory` from `res.job.memory` (or reset when `null`), append terminal log line if status transitioned to terminal while disconnected, and preserve/reset `speed` cleanly.
  - Record started job key (`started_at` + `kind`) inside `start()` so `App.tsx` never drops the toast on ~62 ms jobs when React batches `running -> done` in one tick.
- **`App.tsx`:**
  - Add `"analyze-set"` and `"download-tracks"` to `CATALOG_DONE_JOB_KINDS` & `JOB_DONE_TOASTS`, and handle `download-tracks` `outcome === "partial"` explicitly in `formatCatalogJobToast` so partial failures show accurate warning text instead of a generic error.
  - Add `["staging"]`, `["genres"]`, `["similar-artists"]`, `["artist-live-preview"]`, `["discover-related"]`, `["sets"]`, and `["blacklist"]` to `CATALOG_INVALIDATION_KEYS`.
  - Remove redundant `import-colab` invalidation inside `Pipeline.tsx:184-197`.
- **`LiveRunBar.tsx`:**
  - Render a compact **Always-Visible Result Summary Strip** **above** `<details>` (so `<details>` stays closed during non-error runs and auto-opens on error) when `job.status === "done"`, showing key counts (`0 new pending`, `5 staged`, `20 saved`) plus contextual **Next-Step CTA Links/Buttons** (`Go to Stage 2`, `Go to Stage 3`, `Review N staged tracks` → `/library?tab=staging`, `Manage Seeds` → `/library?tab=seeds`).
- **`AddMusicStage.tsx` / `IndexAudioStage.tsx` / `Pipeline.tsx` / `pipelineParams.ts` / `Library.tsx`:**
  - Add destination badge on every Stage 1 mode (`Local Folder`: **Direct to Library**, `Single Artist`: **Direct to Library**, `iTunes Keywords`: **Tracks → Stage 3 · Seeds → Stage 2**, `Related & Charts`: **Seeds → Stage 2**, `Ask AI`: **Seeds → Stage 2**).
  - Split `From my liked artists` (`use_liked_seeds`) and `From my local artists` (`use_local_seeds`) into two independent toggles in `AddMusicStage.tsx`.
  - Add `max` HTML bounds matching `job_schemas.py` (`electronic_limit`/`general_limit` `50000`, `track_batch_size` `512`, `cpu_workers` `64`, `download_concurrency` `128`, `artists_limit` `5000`, `related_limit` `0..100` disabled when `!discover_related`).
  - Fix `indexDirtyKeys` in `Pipeline.tsx`: remove key from `dirtyKeys` if edited back to default, and display Turbo placeholder values (`8 / auto / 32 / 24`) when `turbo` is enabled and field isn't dirty.
  - Wire manual `download-tracks` `auto_reindex` default in `Pipeline.tsx` from `useSettingsStore.getState().autoReindexOnDownload` (matching `Builder.tsx` & `downloadActivityStore.ts`).
  - Remove silent `minYear: summary.year_min ?? undefined` in `ArtistModal` `FETCH MORE` (`Library.tsx:193-196`).
  - Fix `pipelineParams.ts` `buildJobParams`/`buildIndexPreviewPayload` so array-valued `artists` preserve commas verbatim (`buildArtistFetchJobParams` already wraps `[clean]`).
  - Align `seed-itunes` label in `pipelineParams.ts:178-179` (`"iTunes Keywords"`) with `AddMusicStage.tsx`.

---

## Pillar D — Stage 3 Index Parity, `local_core` Protection & Missing `local_path` Self-Healing

- **`domain/errors.py` & `data/ml/ffmpeg_decoder.py`:**
  - Add `AudioFileMissingError(AudioDecodeError)`.
  - `FFmpegAudioDecoder.decode_segment` raises `AudioFileMissingError` on `FileNotFoundError`, keeping `domain/` 100% pure stdlib with zero `Path.is_file()` calls.
- **`domain/interfaces/repositories.py` & `data/repositories/track_repository.py`:**
  - Add concrete non-abstract default `async def clear_local_path(self, track_id: str) -> bool` (`return False`) on `ITrackWriteStore`, implemented in `HybridTrackRepository`: clears `local_path = NULL` **only** when `source != 'local'` (`tracks` triggers keep `cache_revisions('catalog')` updated automatically).
  - Protect `embed_source = 'local_core'` from downgrade to `'preview'` across **all 3** write SQL paths:
    - `_UPSERT_SQL` (`track_repository.py:106`) and `_LOCAL_UPSERT_SQL` (`:132`): `CASE WHEN tracks.embed_source = 'local_core' AND excluded.embed_source = 'preview' THEN 'local_core' ELSE COALESCE(excluded.embed_source, tracks.embed_source) END`.
    - `_commit_vectors_atomically` (`:378-397`, positional `?` `UPDATE`): `CASE WHEN embed_source = 'local_core' AND ? = 'preview' THEN 'local_core' ELSE COALESCE(?, embed_source) END` (passing `final_row.get("embed_source")` twice).
  - **Global `reindex=True` `local_path` parity without touching `list_index_candidates_page` or Colab:** Leave `list_index_candidates_page`, `_build_index_candidates_sql`, `_encode_index_cursor`, and `idx_tracks_reindex_queue` **strictly preview-only and untouched** (protecting Colab `bundle.py:1056` and `test_explain_query_plan_normal_and_reindex_modes`!). Add a concrete non-abstract default method `resolve_local_only_index_ids(max_failures: int = 3) -> Sequence[str]` on `ITrackReadStore` / `HybridTrackRepository` (querying `(preview_url IS NULL OR TRIM(preview_url) = '') AND local_path IS NOT NULL AND TRIM(local_path) != '' AND index_failures < ? AND _NOT_BLACKLISTED_SQL`). In `IndexCatalog`'s `_CandidateSource`, when `self._reindex and not self._local_upgrade_only` (and no explicit `track_ids`), yield those local-only tracks in a clean second pass after `list_index_candidates_page` finishes (`cursor is None`). Keep `list_index_candidates_page` itself non-blacklist-filtered as before (Colab `bundle.py` applies its own blacklist check).
  - Use `preview_index_queue(...)` for global `reindex=True` estimates in `job_manager._run_index` and `cli/pipeline_commands.py` instead of raw `repository.count()`.
  - `reset_embeddings()`: preserve `bpm`/`camelot_key` on `source = 'local'` rows while still resetting `is_embedded = 0, embed_source = NULL, index_failures = 0` on all rows (keeping existing `itunes` behavior intact).
- **`domain/use_cases/index_catalog.py` & `container.py`:**
  - Add optional `blacklist_repository: IBlacklistRepository | None = None` to `IndexCatalog.__init__` and wire it in `container.py` so explicit `track_ids` respect `blacklist` and `max_failures` when `retry_failed=False`. *(Verified: `TrackContextMenu.tsx:103` already sends `retry_failed: true`, so single-track context-menu re-indexing continues working on failed tracks.)*
  - Skip spawning `ProcessPoolExecutor` / `ThreadPoolExecutor` when candidate count is `0`.
  - In `local_upgrade_only=True`: when `AudioFileMissingError` is caught for a downloaded track (`track.source != "local"`), call `clear_local_path(track.id)` instead of `mark_index_failed` (fixes `/api/tracks/{id}/audio` 404, removes ghost from `local_upgrade_pending_count`, keeps preview `index_failures` clean!). For corrupt files on disk (like `Monostone - Day & Night.m4a`) or missing `source='local'` files, call `mark_index_failed` and report clear reason.
- **CLI Parity (`presentation/cli/pipeline_commands.py` & `shared.py`):**
  - `dig fetch-metadata`: add `--include-untrusted` (`trusted_seeds_only=False`), `--retry-filtered`, `--auto-index`, `--strict-review-broad-electronic/--no-strict-review-broad-electronic`, `--allowed-genres`, print `tracks_staged`, `artists_skipped`, `tracks_indexed`, `rate_limited`.
  - `dig seed-itunes`: add `--strict-review-broad-electronic/--no-strict-review-broad-electronic`, `--allowed-genres`, print `tracks_staged`, `rate_limited`.
  - `dig seed-crawl`: update `cli/shared.py:_print_seed_result` to print `new_pending`, `already_known`.
  - `dig index`: add `--min-year`, `--allow-missing-genre/--no-allow-missing-genre`, `--allowed-genres`.

---

## Testing Strategy
- Pure-domain unit tests (RED → GREEN) + untouched `test_domain_purity.py`.
- Data/adapter tests: SQLite v4→v5 (and v3→v5!) migration & repair, `EXPLAIN QUERY PLAN` for `seed_artists` indexes & untouched `idx_tracks_reindex_queue`, transactional `deezer_id` collision guard (`count() == 2`), `SOURCE_TRUST_RANK` clobber guard, `DeezerSeedCrawler` BFS root non-starvation & exact name match, `artist_parser` extended/comma/`x` remix credits, `ITunesProvider` 403 vs 429 & `is_va_name` & per-request timeout, `local_core` downgrade guard across all 3 SQL write paths, `clear_local_path` self-healing.
- Presentation/API tests: `JobManager` final counts/messages/`memory`/JSON heartbeat/`_run_fetch_artist` partial failure/`tracks_staged`/`rate_limited`, `/api/stats` trusted vs untrusted counts, `POST /api/catalog/seeds/promote`, `ArtistLivePreviewResponse.{seed_source,is_trusted}`, OpenAPI regeneration (`schema.d.ts`).
- Frontend Vitest + Playwright Chromium E2E: `FetchTracksStage` `trusted_pending` vs snowball UX, `AddMusicStage` mode badges & split toggles, `LiveRunBar` summary + next-step CTAs + `VRAM/RAM`, `jobsStore` heartbeat & polling-storm elimination, `SeedsBlacklist` breakdown/filters/pagination/purge/promote, `StagingReview` preview play & dismiss-without-block (preserving `aria-label="STAGING REVIEW"`), and `App.tsx` invalidations.
