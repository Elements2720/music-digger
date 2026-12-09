# DJ Workflow, Audio Search, Downloader & React Frontend

Documents end-to-end music discovery, catalog curation, similarity search, multi-probe DJ set analysis, Set Builder workflows, AMDL track downloading, and the "Octave Editorial" React frontend.

## 1. Catalog Discovery, Metadata & Local Import

### Seed Generation & Crawling
- **Deezer Crawler (`DeezerSeedCrawler`, `BuildSeedList`, `dig seed-crawl`)**:
  - Source: [deezer_seed_crawler.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/datasources/remote/deezer_seed_crawler.py)
  - Walks `/artist/{id}/related` breadth-first from curated `CORE_ELECTRONIC_ARTISTS` plus Deezer chart feeds for general-genre balance (~75% electronic, ~25% general), rate-limited via `AsyncTokenBucket` (8 req/s).
  - Supports `--use-local-seeds`, `--use-liked-seeds`, `--electronic-limit`, `--general-limit`.
- **Local LLM Seeds (`MultiLLMClient`, `BuildSeedList`, `dig seed-llm`)**:
  - Source: [multi_llm_client.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/llm/multi_llm_client.py)
  - OpenAI-compatible async client (`POST {LLM_BASE_URL}/chat/completions`) for Ollama, LM Studio, vLLM, or llama.cpp with defensive JSON fence stripping. Sends bearer auth only on LLM requests (never shared with third-party catalog clients).
- **Direct iTunes Genre Seeds (`CrawlITunesSeeds`, `dig seed-itunes`)**:
  - Source: [crawl_itunes_seeds.py](file:///g:/AI/Projects/muisc-digger/backend/src/domain/use_cases/crawl_itunes_seeds.py), [itunes_provider.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/datasources/remote/itunes_provider.py)
  - Options: `--genre`, `--limit`, `--min-year`, `--electronic-only`, genre preset mapping from [genres.py](file:///g:/AI/Projects/muisc-digger/backend/src/domain/genres.py).
  - Enforces the hard **18 requests/minute** ceiling via `TokenBucketRateLimiter`, deduplication/caching, and exponential backoff + `Retry-After` handling.

### Metadata Fetch & Local Library Import
- **Artist & Metadata Fetch (`FetchCatalogMetadata`, `FetchArtistTracks`, `dig fetch-metadata`, `dig fetch-artist`)**:
  - Pulls preview URLs and catalog metadata into SQLite. `dig fetch-artist <name> --index-now` immediately invokes `IndexCatalog` for that artist.
- **Local Library Import (`ImportLocalLibrary`, `dig import-local`)**:
  - Source: [import_local_library.py](file:///g:/AI/Projects/muisc-digger/backend/src/domain/use_cases/import_local_library.py), [local_library_scanner.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/datasources/local/local_library_scanner.py)
  - Scans local folders (`recursive=True`, `min_duration=60.0` .. `max_duration=900.0`), decodes core audio windows (`TimeRange`), extracts BPM/key in `ProcessPoolExecutor` (`cpu_workers=4` default in `ImportLocalLibrary`), skips tracks already embedded by ID or `local_path` (`get_embedded_ids` + `get_embedded_local_paths`) when `reindex=False`, preserves existing iTunes metadata on conflict (`_LOCAL_UPSERT_SQL`), embeds with CLAP, optionally parses/seeds artists, and schedules LanceDB index maintenance.

### Curation, Blacklist & Taste Profile
- **Catalog Management (`ManageCatalog`, `/api/catalog/*`, [Library.tsx](file:///g:/AI/Projects/muisc-digger/frontend/src/views/Library.tsx))**:
  - Single track deletion (`DELETE /api/catalog/tracks/{id}`), artist inspection (`GET /api/catalog/artists/{name}/tracks`), artist & bulk-artist deletion, and bulk cleanup preview/apply (`POST /api/catalog/artists/bulk-cleanup/preview`, `POST /api/catalog/artists/bulk-cleanup`).
  - **Artist Blacklist**: Persisted in SQLite; prevents excluded artists from re-entering during seed/fetch/Colab export workflows (`GET|POST /api/catalog/blacklist`, `dig blacklist-list`, `dig blacklist-remove`).
  - **Liked Artists & Taste Centroid**: Artists marked liked (`POST|DELETE /api/catalog/liked-artists/{name}`, `dig like-artist`) build a mean CLAP taste vector cached in `HybridTrackRepository` for `<TopPicks />` (`GET /api/catalog/taste-ranking?approx=true|false`, widening `find_taste_matches(approx=True)` `candidate_limit` up to `3000` when `len(heard_ids) > 256`) and `GET /api/catalog/liked-artists/similar`.
  - **Note on Pending Artist Triage Spec**: [2026-11-28-artist-triage-cleanup-and-fetch-guard-design.md](file:///g:/AI/Projects/muisc-digger/docs/superpowers/specs/2026-11-28-artist-triage-cleanup-and-fetch-guard-design.md) is **pending (not implemented)** — features such as `cleanup_runs` undo receipts, `preview_digest`, `protect_colab`, `artist_matches_name_pattern`, numbered Library paging, and `electronic_only=true` defaults are not live yet.

## 2. Audio & Vibe Similarity Search

- **Seed Track Similarity (`DigSimilarTracks`, `GET /api/dig/{track_id}`, `dig dig`)**:
  - Searches `track_vectors` by cosine similarity with configurable `bpm_tolerance`, `harmonic` / `harmonic_mode` (`strict` exact/relative/±1 Camelot neighbors with `12 ↔ 1` wrap-around, or `energy_boost`), `max_key_distance`, `include_unknown_key`, `max_per_artist`, genre presets, and `exclude_heard`.
  - **Key distance** (`CamelotKey.distance_to`, mirrored by `keyDistance` in `frontend/src/lib/camelot.ts`): wheel steps (0–6) plus 1 when the letter differs. The harmonic allow-list is every key within a maximum distance of the seed: `strict` = 1, `energy_boost` = 2, and `max_key_distance` (0–7) overrides both. `include_unknown_key=true` also keeps tracks whose key is `NULL` (`SearchFilter.include_unknown_key`).
  - **Key matching settings** (Settings → `03 / DIGGING`): `maxKeyDistance` (0–4, default 1; replaces the former `harmonicMode`), `keyMatchMode` (`filter` default / `rank`), `includeUnknownKeys` (default off). In `rank` mode the UI sends `harmonic=false` and lists results within `maxKeyDistance` first instead of removing the rest.
  - **Result order** (`SORT` select in Match a Track, default from `defaultDigSort`): `similarity` (API order), `fifths` (key distance, then audio similarity) or `pitch` (semitones between key signatures, relative major/minor = 0, same mode first, then audio similarity). Sorting is done in the browser on the fetched results by `sortMatches`; tracks without a key go last and the play queue follows the displayed order.
  - **Key notation** (`keyNotation`: `camelot` default / `musical`; `showRelativeKey`): `formatKeyLabel` renders `8A`, `A min`, `8A / 8B` or `A min / C maj` in `KeyPill`, the Dig catalog key select, Builder transitions/chart and Mix passage pills. Stored keys, API payloads, select values and `/dig?camelot=` deep links stay Camelot.
  - **Set Builder agreement**: `evaluate_transition` scores a one-step move to the other side of the wheel (e.g. `8A → 9B`) as `diag+1` / `diag-1` with harmonic score 78 instead of `clash` (28), matching the distance-2 tier Dig returns.
- **Natural-Language Vibe Search (`VibeSearch`, `POST /api/vibe-search`)**:
  - Source: [vibe_search.py](file:///g:/AI/Projects/muisc-digger/backend/src/domain/use_cases/vibe_search.py)
  - Embeds text prompts (e.g., `"dark hypnotic peak-time techno"`) via `IAudioEmbedder.embed_text` (`asyncio.to_thread`) into the shared 512-dim CLAP space and searches LanceDB using absolute `SearchFilter` bounds.
- **Heard State (`PATCH /api/tracks/{track_id}/heard`, `dig mark-heard`)**:
  - Tracks marked heard update SQLite (`is_heard`) and optimistic Zustand state (`useLikesStore`).
  - The heard route and the audio stream route check the track with `get_many([id])` (SQLite only); neither loads the embedding vector.
  - Read endpoints (`search_tracks`, `filter_catalog`, `recent_tracks`, `dig`, `vibe_search`, `get_artist_tracks`, `set_detail`, `suggest_next_track`, `find_bridge_tracks`, `get_planned_set`) look up heard flags only for the track IDs on the current page via `get_heard_ids_for(ids)`.

## 3. Multi-Probe DJ Set Analysis & Matching

- **Set Analysis (`AnalyzeDJSet`, `dig analyze-set`, `POST /api/jobs` kind `analyze-set`)**:
  - Source: [analyze_dj_set.py](file:///g:/AI/Projects/muisc-digger/backend/src/domain/use_cases/analyze_dj_set.py), [ytdlp_downloader.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/datasources/remote/ytdlp_downloader.py), [set_segmenter.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/ml/set_segmenter.py), [shazam_client.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/datasources/remote/shazam_client.py)
  - Downloads full sets via `yt-dlp` (or accepts local files) and decodes **window by window** (`TimeRange`) rather than buffering whole multi-hour files into RAM.
  - Segments transitions, extracts BPM/key/CLAP vectors per passage, and runs **multi-probe Shazam recognition** (`--shazam-probes 1..5`, default `3` at ~50%/30%/70% passage offsets via `_safe_interior()` to avoid crossfades).
  - `ShazamFingerprinter` limits concurrency (`MAX_CONCURRENCY=3`, `JITTER_SECONDS=0.25`, `15.0s` timeout) and opens a circuit breaker after `max_consecutive_failures=5` so endpoint failures never abort analysis; `_merge_duplicate_passages()` collapses adjacent identical IDs.
  - Stores set records (`dj_sets`) and passages (`set_passages` with `embedding BLOB`) in SQLite and set-level vectors in LanceDB `set_vectors`.
- **Set Discovery (`FindSimilarForSet`, `GET /api/sets/{set_id}`)**:
  - Source: [find_similar_for_set.py](file:///g:/AI/Projects/muisc-digger/backend/src/domain/use_cases/find_similar_for_set.py)
  - Supports `view=tracklist`, `view=tracks` (deduplicated per-passage catalog track aggregation keeping best similarity per track), and `view=sets` (`similar_sets` whole-set vector search).

## 4. DJ Set Helper / Set Builder

- Source: [dj_set_helper.py](file:///g:/AI/Projects/muisc-digger/backend/src/domain/use_cases/dj_set_helper.py), [set_helper.py](file:///g:/AI/Projects/muisc-digger/backend/src/presentation/api/routes/set_helper.py), [Builder.tsx](file:///g:/AI/Projects/muisc-digger/frontend/src/views/Builder.tsx), [SetCrateDrawer.tsx](file:///g:/AI/Projects/muisc-digger/frontend/src/components/SetCrateDrawer.tsx)
- **Transition Planning Capabilities**:
  - `POST /api/set-helper/evaluate` — transition compatibility evaluation across ordered tracks
  - `POST /api/set-helper/suggest-next` — next-track suggestions balancing key, BPM, and CLAP similarity. The composite score is 40% harmony, 30% BPM, 30% audio; `suggest_next` passes `TrackMatch.similarity_percent` (0–100) as the audio term, so a 0.93-cosine candidate in the same key and BPM scores `audio_score 93.0`, `score 97.9`.
  - `POST /api/set-helper/bridge` — intermediate bridge tracks connecting two target tracks
  - `suggest_next` and `find_bridge` drop blacklisted artists and tracks by comparing `normalize_artist_key` / `normalize_track_key` (`domain/_validation.py`) with the stored blacklist keys — the same functions every blacklist writer uses, so names with accents or punctuation (`Âme`, `M.A.N.D.Y.`) are filtered.
  - `POST /api/set-helper/auto-sequence` — optimizes tracklist ordering via 2-opt search
- **Saved Planned Sets & M3U8 Export**:
  - CRUD via `GET|POST /api/set-helper/sets` and `GET|PUT|DELETE /api/set-helper/sets/{set_id}` (`SQLitePlannedSetRepository`).
  - `DJSetHelper.auto_sequence`, `evaluate_sequence`, `export_m3u8`, and `GET /api/set-helper/sets/{set_id}` load track metadata in one SQLite-only batch via `get_many(track_ids)` instead of per-track `get_by_id` vector reads.
  - Export via `GET /api/set-helper/sets/{set_id}/export.m3u8` (using RFC 5987 `filename*` UTF-8 headers with ASCII fallback so non-ASCII Arabic/Cyrillic/CJK/emoji set names download safely) or client-side `.m3u8` export in `SetCrateDrawer` (honoring `m3u8PathMode`, `m3u8PathPrefix`, and `m3u8IncludeMetadata` settings).

## 5. Track Downloader, Clean Server Shutdown & Range Audio Streaming

- Source: [download_tracks.py](file:///g:/AI/Projects/muisc-digger/backend/src/domain/use_cases/download_tracks.py), [amdl_http_downloader.py](file:///g:/AI/Projects/muisc-digger/backend/src/data/datasources/remote/amdl_http_downloader.py), [server.py](file:///g:/AI/Projects/muisc-digger/backend/src/presentation/api/server.py), [app.py](file:///g:/AI/Projects/muisc-digger/backend/src/presentation/api/app.py)
- **`AmdlHttpTrackDownloader`**:
  - Drives headless Chromium via Playwright (`PLAYWRIGHT_*`, `AMDL_*`) against `am-dl.pages.dev` with Chromium sandboxing enabled by default (`PLAYWRIGHT_NO_SANDBOX=0`; `--no-sandbox` omitted unless explicitly opted in), generation-guarded 120s idle close (closing only idle browser handles when `shutting_down=False`, never killing active FFmpeg jobs), `TargetClosedError` single-retry recovery, startup-race rejection/cleanup (`_startup_tasks`), and gated warm page reuse (`_page`) after clean success.
  - Browser launch/close and active page usage stay serialized, and an interrupted or half-closed browser context is never reused.
  - Remuxes into an out-dir `.staging_*.m4a` temp file (`os.close(fd)` immediately before FFmpeg), verifies duration sanity (`>= 65%` of expected length) and FFmpeg decode check, disambiguates colliding `<artist> - <title>.m4a` filenames with `[<track_id>]` when the destination already belongs to another track, then swaps onto destination via `os.replace` (killing `_active_procs` synchronously + awaiting reap on cancel/shutdown so pre-existing files remain intact).
  - Emits coarse `on_stage` callbacks (`launching_browser`, `waiting_on_provider`, `remuxing`, `verifying`), logs real per-track stages/failures, and maps both Python `TimeoutError` and `playwright.async_api.TimeoutError` to stage-specific errors.
- **Clean Deadline-Bounded `dig serve` Shutdown & Host/Origin Protection**:
  - `GracefulUvicornServer` holds the original `FastAPI` `app` explicitly (avoiding Uvicorn's `ProxyHeadersMiddleware` wrapper) and enforces a single 5.0s deadline across `shutdown_runtime()`, `JobManager.shutdown()`, Uvicorn drain, and `lifespan` teardown via non-blocking `await_within_deadline` (`asyncio.wait`, never `asyncio.wait_for`), exiting cleanly on Windows without force-kill timers.
  - `host_origin_policy.py` resolves `LocalApiPolicy` at app build time from `.env` + `os.environ` without importing `Container` or mutating `os.environ`: `TrustedHostMiddleware` rejects untrusted `Host` headers (`400`, defaults `127.0.0.1`, `localhost`, `[::1]`, `testserver`), and an unsafe-method (`POST`/`PUT`/`PATCH`/`DELETE`) middleware rejects cross-origin browser requests (`403`, defaults Vite `:5173` + active `dig serve` `:port`, allowing CLI requests with no `Origin` and avoiding `CORSMiddleware`). Tailscale/LAN access requires explicit exact host/origin entries in `LOCAL_API_ALLOWED_HOSTS` / `LOCAL_API_ALLOWED_ORIGINS` (no wildcards).
- **Zero Per-Track LanceDB Access & Benchmark (`bench_download_pipeline.py`)**:
  - Single, batch, HTTP (`download_track`, `get_track_audio`, `POST /api/catalog/tracks/lookup`), and CLI `dig download` paths use `ITrackRepository.get_metadata_by_id()` / `get_many()` and `set_local_path()` (SQLite-only, relying on `trg_tracks_rev_upd`, zero per-track LanceDB reads/writes/refresh even when `_seen_catalog_revision` is stale).
  - Isolated 10k-row benchmark (`backend/scripts/bench_download_pipeline.py`): `lancedb_calls_under_stale_revision` dropped from `{refresh: 5, get_vector: 5, get_vectors: 4, upsert_many: 4}` to all `0`; warm 3-track wall time dropped from `2.5234s` (`0.8411s/track`) to `0.6303s` (`0.2101s/track`, `goto_s`: `1.5496s -> 0.0000s`).
- **Download & Streaming APIs / UI Queue**:
  - Single/batch triggers: `dig download <track_id>`, `POST /api/catalog/tracks/{track_id}/download`, and `POST /api/jobs` (`download-tracks` streaming coarse stages + `"success" | "partial" | "failed"` outcomes).
  - Audio playback: `GET /api/catalog/tracks/{track_id}/audio` (alias `/api/tracks/{track_id}/audio`) streams local audio files with HTTP `206` byte-range support; `PlayerDock` plays local files when downloaded or remote preview streams otherwise.
  - `downloadActivityStore.ts` + `SingleDownloadBanner` (`App.tsx`) + `DownloadButton` (`ui.tsx`) provide a **same-tab FIFO single-track queue** (`concurrency = 1`, duplicate-click dedup, visible `"Downloading Artist — Title"` + `"Queued"` + failure reasons, continue-on-failure, preserving `acquire_catalog_write_lock`; does not coordinate across browser tabs or unblock unrelated writes during a batch job).
  - `Builder.tsx` refreshes live crate items via chunked `POST /api/catalog/tracks/lookup` + `crateStore.mergeTracks()` without overwriting concurrent crate edits; `Pipeline.tsx` displays `LAST RESULT` counts and `data-testid="job-errors"` even when `job.status === "error"`.

## 6. Octave Editorial React Frontend (`frontend/src/`)

- **Stack**: React 19, TypeScript 5.8, Vite 6 (`host: 127.0.0.1`, `/api -> 127.0.0.1:8000`, `VITE_ALLOWED_HOSTS` omitted unless non-empty after trim), Tailwind 4, Zustand 5, React Router 7, Lucide icons, local WOFF2 fonts (`inter-var-latin`, `jetbrains-mono-var-latin`), compiled into `frontend/dist` and served by FastAPI (`dig serve`).
- **Routes ([App.tsx](file:///g:/AI/Projects/muisc-digger/frontend/src/App.tsx))**:
  - `/` (`Dashboard.tsx`) — Catalog health KPIs, analytics charts, `<TopPicks />`
  - `/dig` (`Dig.tsx`) — Track-seed similarity (with `SORT` by audio match, circle of fifths or pitch distance) & Vibe text search, filters, Dig Trail navigation
  - `/builder` (`Builder.tsx`) — Planned set workspace (suggest next, bridge, auto-sequence, save/export `.m3u8`)
  - `/mix` (`Mix.tsx`) — Analyzed DJ sets, passage tracklists, similar catalog tracks & similar sets
  - `/library` (`Library.tsx`) — Numbered pagination (`artistsPerPage` `25..200`, default `50` in `settingsHelpers.ts`), async taste badges, inline `▶` audition (`playRequestSeqRef`), track inspector modal, `ArtistCleanupPanel` (preview-bound selection & rule cleanup, `KEEP` exclusions, Colab/planned-set guards, retry banner), `STAGING REVIEW` queue (`Approve` / `Dismiss & Block`), `PURGE MALFORMED )[` seed cleanup
  - `/pipeline` (`Pipeline.tsx`) — Job launcher (with Turbo options & parameter forms in `pipelineParams.ts`), live SSE job progress/telemetry, Opt-in Colab Pilot export/import (`pilotImportState.ts`, active/partial export list + `DISCARD`)
  - `/settings` (`Settings.tsx`) — M3U8 export configuration, `artistsPerPage` selector (`25..200`), key notation / default result order / key matching (`03 / DIGGING`), player seek step, API & hardware status
- **Zustand State Stores (`frontend/src/stores/`)**:
  - `playerStore.ts` — Audio playback element binding, queue navigation, repeat/mute/volume/seek/nudge. Persists `current`, `queue`, `volume`, `muted` and `repeat` under the `player` key through `skipUnchangedWrites` (`persistGuard.ts`), which forwards a write only when one of those fields (compared with `Object.is`) or the persist version changed, so playback-time ticks do not rewrite `localStorage`.
  - `crateStore.ts` — Set Crate drawer items, move/remove/clear controls, energy curve visualization
  - `digTrailStore.ts` — `sessionStorage`-backed Dig Trail (`MAX_SEEDS = 30`, source `"recent" | "local" | "taste"`)
  - `likesStore.ts` — Optimistic `heardIds` / `pendingIds` synchronized sequentially with `/api/tracks/{id}/heard` (`bulkHeard` delegates to pure `bulkHeard.ts` `executeBulkHeard`, returning `BulkHeardResult`; interactive routes wait up to `CATALOG_WRITE_LOCK_WAIT_SECONDS` default 10 s for the catalog write lock before returning HTTP 409, and `bulkHeard` stops immediately on the first 409 so `Library.tsx` shows skipped tracks instead of stacking multi-second waits; **Wave B debt**: heard/likes still sit under the exclusive write lock while background jobs hold it).
  - `jobsStore.ts` — SSE stream (`/api/jobs/stream`) subscriber for job lifecycle & bottleneck/Colab metrics
  - `settingsStore.ts` — Persistent M3U8, playback and key preferences (`persist` version 2; `migrateSettings` in `settingsHelpers.ts` maps the former `harmonicMode` to `maxKeyDistance`)
- **Global Controls**: Persistent `Shell`, `MobileChrome`, `PlayerDock`, `SetCrateDrawer`, and keyboard shortcuts (`Space`, `M`, `Left`/`Right`, `Shift+Left`/`Right`, `C`).
