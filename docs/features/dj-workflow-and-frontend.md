# DJ Workflow, Multi-Cluster Taste, Controlled Discovery & React Frontend

Documents end-to-end music discovery, spherical Multi-Cluster Taste ranking (`SklearnTasteEngine`), Live Artist Preview & Controlled Snowball Expansion, similarity/vibe search, `ruptures` + Hungarian DJ set analysis, HiGHS ATSP Set Builder workflows, AMDL track downloading, and the Pillar 3 "Octave Editorial" React frontend.

## 1. Catalog Discovery, Metadata, Controlled Snowball & Local Import

### Seed Generation, Controlled Snowball & Live Artist Preview
- **Deezer Crawler & Related Graph (`DeezerSeedCrawler`, `BuildSeedList`, `dig seed-crawl`)**:
  - Source: [deezer_seed_crawler.py](../../backend/src/data/datasources/remote/deezer_seed_crawler.py)
  - Walks `/artist/{id}/related` breadth-first from `CORE_ELECTRONIC_ARTISTS` plus Deezer chart feeds (~75% electronic, ~25% general) via an 8 req/s `AsyncTokenBucket` + `tenacity` retries (mapping Deezer `code=800` to `ProviderNotFoundError` and guarding non-ASCII-numeric `external_id`s).
  - Exposes `list_related_artists(artist_name, limit=10)` for on-demand snowball discovery.
- **Controlled Snowball Expansion (`ManageCatalog.discover_related_from_taste`, `POST /api/catalog/liked-artists/discover-related`)**:
  - Expands outward from local-disk artists, liked artists, or both (`source_mode: "local" | "liked" | "both"`, `max_roots`, `related_per_root`) using **Deezer's related-artist graph + local SQLite repositories ONLY (zero background iTunes calls)**, filtering out blacklisted artists and annotating catalog track counts / seed status (`RelatedArtistCandidate`).
  - Acquires **no** `catalog_write_lock` when `save_as_pending_seeds=false`; when `true`, finishes all Deezer HTTP requests before acquiring `catalog_write_lock` solely around `seed_repository.record_discovery`.
- **Read-Only Live Artist Preview (`ManageCatalog.preview_remote_artist`, `GET /api/catalog/preview-artist`, [ArtistPreviewModal.tsx](../../frontend/src/components/ArtistPreviewModal.tsx))**:
  - Performs 1 cached `ITunesProvider.list_artist_tracks` (`artistTerm`) call + optional `DeezerSeedCrawler.list_related_artists`, tagging every track with `classify_fetched_track` dispositions (`accept` / `review` / `reject`) and playable 30s `preview_url`s with **zero DB writes and zero `catalog_write_lock` contention** (`ArtistBlacklistedError -> 409`, `ProviderNotFoundError -> 404`, `ProviderRateLimitError -> 429`, `ProviderError -> 502`).
  - In `ArtistPreviewModal` (built on `radix-ui` `Dialog` + `motion` bottom-sheet physics on `< 1024px`), users audition 30s tracks through `PlayerDock` / `MobileChrome`, browse related artists in a single-line horizontal scroller, and explicitly choose **`Fetch & Index Now`**, **`Fetch Only`**, or **`Blacklist`**.
- **Local LLM Seeds & Comment Extraction (`MultiLLMClient`, `dig seed-llm`)**:
  - Source: [multi_llm_client.py](../../backend/src/data/llm/multi_llm_client.py)
  - Uses the official **`openai.AsyncOpenAI`** SDK with Pydantic structured-output schemas + **`json_repair.loads()`** prose/400 fallback, system/user message separation, 16k-char comment cap, `ftfy.fix_text` mojibake repair, and start-only `TrackReference.start_seconds`.
- **Direct iTunes Genre Seeds & Metadata Fetch (`CrawlITunesSeeds`, `FetchCatalogMetadata`, `FetchArtistTracks`)**:
  - Source: [itunes_provider.py](../../backend/src/data/datasources/remote/itunes_provider.py)
  - Enforces the hard **`<= 18 req/min`** ceiling via `AsyncTokenBucket` (with `penalize()` on rate-limit backoff and cancellation-safe token sleep), `cachetools.TTLCache`, `tenacity` jittered retries (`Retry-After <= 120s`), distinct `search_tracks` vs. `list_artist_tracks` (`artistTerm`), and `ftfy.fix_text`.
  - `FetchCatalogMetadata` supports targeted `seed_names` + `auto_index: bool` (resolving canonical stored IDs via `resolve_canonical_ids` so deduplicated `existing_id` tracks are indexed reliably, reporting `tracks_indexed`, and stopping cleanly with `rate_limited=True` on `ProviderRateLimitError`).
- **In-Process `mutagen` Local Library Import (`ImportLocalLibrary`, `dig import-local`)**:
  - Source: [import_local_library.py](../../backend/src/domain/use_cases/import_local_library.py), [local_library_scanner.py](../../backend/src/data/datasources/local/local_library_scanner.py)
  - Reads audio container duration and ID3/MP4/Vorbis tags (`artist`, `title`, `album`, `genre`, `date`, safe BPM `40..220`, case-insensitive musical/Camelot `TKEY` incl. uppercase flats `EBM`/`BB`/`ABM` -> `CamelotKey`) in-process via **`mutagen.File(path)`** + `ftfy.fix_text` (~200× faster than per-file `ffprobe` on Windows, while preserving the optional `ffprobe_runner` unit-test seam).
  - Decodes a `30.0 s` representative core segment starting at `40%` of track duration (`min(duration * 0.40, duration - 30.0)`) via `decode_segment` (whereas `ClapAudioEmbedder` applies `> 45.0 s` RMS energy-gated core-audio window pooling whenever `> 45.0 s` buffers are passed to `embed_audio`/`embed_batch`), runs bounded `ProcessPoolExecutor` tasks concurrently with `worker_initializer=configure_analysis_worker_process`, preserves scanned ID3 BPM/key (`features.bpm or track.bpm`), preserves iTunes row ownership via `_LOCAL_UPSERT_SQL`, and shuts down executors off-loop.

## 2. Spherical Multi-Cluster Taste Profile (`SklearnTasteEngine`), CSLS & MMR

Source: [taste_engine.py](../../backend/src/data/ml/taste_engine.py), [track_repository.py](../../backend/src/data/repositories/track_repository.py), [track_analytics_queries.py](../../backend/src/data/repositories/track_analytics_queries.py)

- **Seed Integrity & Weighting**:
  - `_HAS_LOCAL_SQL` treats both `source = 'local'` imports **and** AMDL-downloaded catalog tracks (`local_path IS NOT NULL AND TRIM(local_path) != ''`) as on-disk local tracks across taste seeds, `CatalogAnalytics.local_taste_count`, and `exclude_local=True` (exact and `approx=True`).
  - In `mode="both"`, tracks belonging to both local disk and a liked artist **sum** `local_weight + liked_weight` instead of overwriting; non-positive (`weight <= 0.0`) and blacklisted artists/tracks are excluded from both taste seeds and candidate rankings; seed embeddings stream in chunks via `LanceDBClient.fetch_seed_vectors`.
  - Applies per-artist diminishing returns (`eff_weight = base_weight / sqrt(artist_seed_count)` when `N >= 4`) so one prolific 80-track artist cannot drown out 10 liked artists with 3 tracks each.
- **Spherical Multi-Prototype `KMeans` (`K = 1..6`)**:
  - Replaces single-centroid collapse (averaging Afro House + Peak-Time Techno + Indie Dance into dead space) with **`scikit-learn` `KMeans(n_clusters=K, random_state=0, n_init=10)`** over L2-normalized seeds (`K = min(6, unique_vectors, max(1, N // 4))`; fast-pathing `K == 1` via exact weighted `np.average` when `N < 8` or `unique_vectors == 1`), L2-renormalizing cluster centers and scoring candidates by prior-modulated max-cluster cosine (`0.96 + 0.04 * (prior_k / max_prior)`).
  - Used consistently across `get_track_taste_ranking`, `find_taste_matches` (`approx=false|true`, probing all $K$ cluster centroids at `limit=candidate_limit`), `get_artist_taste_scores_with_counts`, and `get_artist_taste_scores_for_artists` (Library artist badges).
- **Streamed CSLS Anti-Hubness & MMR Diversity (`GET /api/catalog/taste-ranking`)**:
  - Applies bounded-memory **Cross-Domain Similarity Local Scaling (CSLS)** (`csls_k = 10` when candidate pool `M >= 32` against a deterministic `<= 256`-vector reference sample in `<= 2,048`-row batches, `< 2 MB` RAM) to penalize generic acoustic "hub" tracks.
  - Supports **`exclude_liked_artists=true`** (`NEW ARTISTS ONLY` in `Dig.tsx`) and **`diversity=0.0..0.5`** (`DIVERSE MIX`, `diversity=0.15` greedy Maximal Marginal Relevance over the top 250 shortlist), preserving MMR selection order end-to-end while displaying each track's true `taste_percent`.

## 3. Audio & Vibe Similarity Search

- **Seed Track Similarity (`DigSimilarTracks`, `GET /api/dig/{track_id}`, `dig dig`)**:
  - Searches `track_vectors` by exact-reranked cosine similarity (`EmbeddingVector.cosine_similarity` uses C-accelerated `math.sumprod` & `math.hypot`) with `bpm_tolerance`, `harmonic` / `max_key_distance` (`CamelotKey.distance_to`), `include_unknown_key`, `max_per_artist`, genre/year filters, and `exclude_heard`.
  - Supports `camelot` / `musical` key notation (`showRelativeKey`) and client-side `similarity` / `fifths` / `pitch` sorting (`sortMatches`).
- **Natural-Language Vibe Search (`VibeSearch`, `POST /api/vibe-search`)**:
  - Embeds text prompts into the shared 512-dim CLAP space via `IAudioEmbedder.embed_text` and searches LanceDB with validated BPM/key/genre filters (`Dig.tsx` validates `BPM MIN <= BPM MAX` inline and clears validation errors immediately on edit).
- **Canonical Normalization (`domain/_validation.py`)**:
  - Folds Nordic/Latin ligatures (`ø→o`, `ł→l`, `æ→ae`, `œ→oe`, `đ→d`, `ß→ss`, `ð→d`, `þ→th`) in pure stdlib prior to `NFKD` stripping so artists like `SØNIN`, `Øostil`, `Łukasz`, and `Æ:THER` match reliably across seeds, blacklist, likes, and deduplication.

## 4. `PyAV` + `ruptures` + Hungarian Multi-Probe DJ Set Analysis

- **Streaming Decode & `ruptures` Segmentation (`SetSegmenter`)**:
  - Source: [set_segmenter.py](../../backend/src/data/ml/set_segmenter.py), [analyze_dj_set.py](../../backend/src/domain/use_cases/analyze_dj_set.py), [tracklist_aligner.py](../../backend/src/data/ml/tracklist_aligner.py)
  - Streams DJ sets via **PyAV** (`thread_count = 1`, exact framing across `hop <= window` and `hop > window`, `<= 16`-window incremental CLAP batches keeping 3-hour set RAM ~45 MB).
  - Computes a **single STFT** power & log-mel spectrogram per block for `chroma_stft`, `mfcc`, and `onset_strength`, and detects track transitions via **`ruptures.KernelCPD(kernel="linear", min_size=min_frames)`** (subdividing spans `> max_passage_seconds`).
- **Multi-Probe Shazam & Optimal Hungarian Tracklist Alignment**:
  - `ShazamFingerprinter` encodes PCM16 WAV probes in memory via **`soundfile.write`** (`np.nan_to_num`) with `MAX_CONCURRENCY=3`, inner `_circuit_open` re-check, and 5-failure circuit breaker.
  - `HungarianTracklistAligner` (`ITracklistAligner`) solves 1-to-1 optimal bipartite assignment between segmented passages and start-only YouTube/LLM `TrackReference.start_seconds` timestamps via **`scipy.optimize.linear_sum_assignment`** within `[-lead_tolerance_seconds, passage.duration_seconds)` with slack dummy columns (preventing out-of-window forced matches), and merges adjacent duplicate passages using **`rapidfuzz.fuzz.token_set_ratio`** + L2-normalized embedding pooling.
  - `YtDlpSetDownloader` probes local file durations via `mutagen` (with `ffprobe` fallback), caps `max_comments`, unwraps playlist dicts, and respects `.env` / CLI `--cookies` & `--cookies-from-browser` (HTTP API `analyze-set` validates literal IPs/UNC paths + async DNS resolution against SSRF and rejects HTTP cookie overrides).

## 5. DJ Set Builder & Exact HiGHS ATSP Auto-Sequencing

- Source: [dj_set_helper.py](../../backend/src/domain/use_cases/dj_set_helper.py), [sequence_optimizer.py](../../backend/src/data/ml/sequence_optimizer.py), [set_helper.py](../../backend/src/presentation/api/routes/set_helper.py), [Builder.tsx](../../frontend/src/views/Builder.tsx), [SetCrateDrawer.tsx](../../frontend/src/components/SetCrateDrawer.tsx)
- **CLAP Audio-Aware Transition Scoring & Exact ATSP Solver (`SciPySequenceOptimizer`)**:
  - `DJSetHelper` deduplicates track IDs, honors `source_filter="local"` when `local_only=True`, and computes actual CLAP **`audio_similarity`** (`0..100`) from track embeddings across **`auto_sequence`**, **`evaluate_sequence`**, and **`find_bridge`** (40% harmony, 30% BPM, 30% CLAP audio when both embeddings exist).
  - `auto_sequence` delegates off-loop (`asyncio.to_thread`) to `SciPySequenceOptimizer(ISequenceOptimizer)`: solves the exact **Asymmetric Open Hamiltonian Path** via **`scipy.optimize.milp` (HiGHS C++ solver)** in ~150 ms for `N <= 45` (including `N == 2` when `not lock_first`), falling back to **`networkx` `simulated_annealing_tsp`** on `nx.DiGraph` for `N > 45`.
- **Builder UI & M3U8 Export**:
  - `Builder.tsx` displays `fmtPercent(res.average_score)` accurately, renders bridge transition notes from both `eval_from_a` and `eval_to_b`, formats reference keys via `keyLabel(...)`, exports dirty crates locally without overwriting unsaved edits, uses a `radix-ui` `DropdownMenu` for `AUTO-SEQUENCE`, and supports pointer/touch/keyboard drag-and-drop reordering via **`@dnd-kit/sortable`** (shared with `SetCrateDrawer.tsx`).
  - Server-side `GET /api/set-helper/sets/{set_id}/export.m3u8` (`audio/x-mpegurl`) strips `\r`/`\n` and sanitizes filenames via **`pathvalidate.sanitize_filename`** + RFC 5987 UTF-8 `filename*` headers.

## 6. Track Downloader, Host/Origin Security & Clean Windows Shutdown

- **`AmdlHttpTrackDownloader`** ([amdl_http_downloader.py](../../backend/src/data/datasources/remote/amdl_http_downloader.py)):
  - Sanitizes output filenames via **`pathvalidate.sanitize_filename`** (blocking Windows `CON`/`AUX`/`NUL` device names and enforcing `<= 240` char paths), locks destination path reservation against TOCTOU overwrites, rejects `< 90 s` preview clips (`>= 65%` duration guard), remuxes atomically via `.staging_*.m4a` + `os.replace`, and awaits cancelled `_startup_tasks` cleanly on `close(shutting_down=True)`.
  - Zero per-track LanceDB access (`get_metadata_by_id`/`set_local_path`); on single or batch download completion, `downloadActivityStore.ts` invalidates/updates React Query `['tracks']`/`['artists']` caches and `playerStore.current` so every mounted view flips `↓ DL` → `LOCAL` immediately.
- **Host/Origin Security & Clean `dig serve` Shutdown**:
  - `host_origin_policy.py` enforces `TrustedHostMiddleware` (`www_redirect=False`, default `127.0.0.1`, `localhost`, `[::1]` -> `400`; strict `LOCAL_API_ALLOWED_HOSTS` validator rejecting wildcards `*`, ports, and schemes) and pure-ASGI `OriginEnforcementMiddleware` (default Vite `:5173` + active `serve_port` -> `403`).
  - `GracefulUvicornServer` shuts down asyncio's `_default_executor`, SSE streams (`fastapi.sse.EventSourceResponse`), `JobManager`, Playwright, and `Container` within a bounded deadline without 300s threadpool hangs on Windows.

## 7. Pillar 3 Octave Editorial React Frontend (`frontend/src/`)

- **Stack**: React 19.1, TypeScript 5.8, Vite 6.4, Tailwind 4, Zustand 5 (client UI state), **`@tanstack/react-query` 5** (server state), **`openapi-typescript` + `openapi-fetch`** (`src/api/schema.d.ts` generated from `backend/scripts/export_openapi.py`, `src/api/client.ts`), **`radix-ui`** (`Dialog`, `Slider`, `DropdownMenu`, `Switch`, `Tooltip`), **`motion`** (`motion/react` `^15.0.3`, `<MotionConfig reducedMotion="user">`), **`@use-gesture/react`** (`^10.3.1`), **`@dnd-kit/sortable`**, **`@tanstack/react-virtual`** (`VirtualList.tsx`), **`sonner`** (`<Toaster />`), **`zod` 4** (`SettingsSchema`), Vitest 5 + Testing Library JSDOM + ESLint 10.
- **Native `<audio>` + Radix `Slider` Invariant (`PlayerDock.tsx`, `MobileChrome.tsx`, `playerStore.ts`)**:
  - Retains native HTML5 `<audio>` so remote Apple `*.mzstatic.com` 30s previews stream without WebAudio CORS failures, while replacing custom pointer scrubbers with `radix-ui` `Slider` and fixing mute sync, clean `stop()`, `loadedmetadata`-deferred `autoSkipIntro`, and generation-guarded `play()` race handling.
- **Mobile Bottom-Sheet `ArtistPreviewModal` & Scroll/Gesture-Driven Morphing `MobileChrome` (`ArtistPreviewModal.tsx`, `MobileChrome.tsx`, `useScrollDirectionCollapse.ts`, `index.css`)**:
  - `.panel-head` enforces `flex-shrink: 0` globally across modals and drawers (`ArtistPreviewModal`, `ArtistModal`, `SetCrateDrawer` with `max-h-[86dvh]` mobile viewport guards) so wrapped mobile toolbars never overlap body rows. On `< 1024px` (`max-lg:`), `ArtistPreviewModal` anchors as a bottom sheet (`rounded-t-[20px]`, `max-h-[86dvh]`, safe-area bottom padding) with a 2-column action grid (`Fetch & Index Now` spanning `col-span-2`), single-line horizontal `RELATED:` chip scroller (`flex-nowrap overflow-x-auto no-scrollbar shrink-0`), and grab-handle/header-only `useDragControls()` vertical swipe-down-to-close (`offset.y > 96 || velocity.y > 480`) isolated from track-list scrolling.
  - `useScrollDirectionCollapse(pathname)` attaches a `{ capture: true, passive: true }` `window` scroll listener that seeds initial document `scrollY`, ignores scroll events inside `[role="dialog"]`, and tracks directional deltas per `EventTarget` (`window`/document and nested `VirtualList` / `overflow-y-auto` containers) via a `WeakMap` (`scrollTop <= 20` or `delta <= -10` expands; `delta >= 14` collapses; route navigation resets).
  - `MobileChrome` (`pointer-events-none` full-width fixed wrapper with `pointer-events-auto` on interactive cards/pills so side gutters never block underlying track actions; `<main>` mobile bottom padding `pb-[128px]`) morphs via `motion` (`LayoutGroup` + `AnimatePresence mode="popLayout"`) between the expanded `MiniPlayer` + 6-tab `BottomNav` and a ~40px **Compact Floating Pill** (`mobile-compact-pill`, showing `26px` artwork, track title, immediate `Play/Pause`, and active-workspace `Expand navigation bar` chip when audio is loaded, or a centered active-workspace expand pill when idle).
  - `@use-gesture/react` `useDrag` (`axis: "lock"`, `filterTaps: true`, `swipe: { distance: 36, velocity: 0.35 }`) drives 4-way touch swipes on `MiniPlayer` (`Swipe Up` opens `MobileDeckSheet`, `Swipe Down` collapses to the Compact Pill, `Swipe Left / Right` triggers `next()` / `previous()`), `Swipe Down` collapse on `BottomNav`, and `Swipe Up` expand + `Swipe Left / Right` track skip on the Compact Pill. `MobileDeckSheet` supports `useDragControls()` rubberband swipe-down-to-close (`offset.y > 110 || velocity.y > 500`) guarded against `ConsoleSlider` seek/volume scrubbing (`[data-slider-guard]` + `stopPropagation`) and auto-closes via `window.matchMedia("(min-width: 1024px)")` when resized to desktop.
- **Selective Library, Taste & Pipeline Workflows**:
  - `/dig` (`Dig.tsx`): `FOR YOU` (`NEW ARTISTS ONLY`, `DIVERSE MIX`, and `EXPAND FROM TASTE` snowball panel with click-to-preview `ArtistPreviewModal` + multi-select `Fetch & Index`), `SIMILAR TO TRACK`, and `TEXT VIBE`.
  - `/library` (`Library.tsx`): Server-paginated `ArtistsHub` (`INDEX SELECTED`, `FETCH MORE`, `ArtistCleanupPanel`), `SeedsBlacklist` (artist & track blacklisting with `track_title`, seed search/status/category filter pills, pending seed checkboxes, click-to-preview `ArtistPreviewModal`, `FETCH & INDEX SELECTED (N)`, `BLACKLIST SELECTED`, `PURGE MALFORMED )[`), `STAGING REVIEW`, and Radix `Dialog` `ArtistModal` with load-all track pagination.
  - `/pipeline` (`Pipeline.tsx`): Targeted `index` parameters (`artists`, `liked_only`, `prioritize_liked`), `fetch-metadata` `auto_index`, live `INDEX QUEUE PREVIEW`, virtualized SSE log stream, and `FormData` multipart Colab Pilot import.
  - `/settings` (`Settings.tsx`): Radix `Slider` & `Switch` controls, `.density-row`/`.density-hide` row density, and Zod-validated settings persistence (`swallowStorageErrors(skipUnchangedWrites(...))`) & JSON import/export.
