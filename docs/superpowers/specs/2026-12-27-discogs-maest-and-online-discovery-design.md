# Discogs-MAEST 519-Style Engine & Online Similar-Artist Discovery Design

**Date:** 2026-12-27
**Status:** Implemented (branch `feat/discogs-maest-and-online-discovery`)
**Branch:** `feat/discogs-maest-and-online-discovery`

---

## 1. Intent, Evidence & Why

A live diagnostic on `storage/app.db` (`16,280` embedded tracks) and `storage/lancedb` (`track_vectors`) plus an isolated GPU spike with **`maest-infer==0.2.0` (`discogs-maest-30s-pw-129e-519l`)** proved four root causes behind repeated taste regressions:

1. **CLAP is a general-audio model, not a club-subgenre model:** Random electronic tracks live in a tight cone (`||mean|| = 0.847`–`0.901`); `Techno × Hardcore` cosine averages `0.731`; raw cosine on held-out liked artists scored **`ROC-AUC = 0.5091`** (coin flip) and preview-only scored **`0.3500`**.
2. **`local_core` (`90 s`) vs `preview` (`30 s`) created a massive domain shift:** A linear classifier separated `local_core` from `preview` with **`ROC-AUC = 0.9850`**, causing `LOCAL` taste ranking to return 20/20 local files.
3. **Unfiltered `liked_artists` drowned out the user's real taste:** `97` liked artists accounted for `11,979 / 16,092` preview tracks (`74.4%` of the catalog), pulling centroids toward the catalog average.
4. **Mainstream `category='general'` leaks & noisy snowballing:** `FetchCatalogMetadata` did not pass `category='electronic'` when `electronic_only=True`, letting `Drake`, `Dua Lipa`, `Rosalía`, etc. (tagged `Dance` by iTunes) enter the catalog from `llm` seeds. Meanwhile, `71,020` `itunes-snowball` pending seeds lacked multi-service consensus.

**Verified Spike Proof (`discogs-maest-30s-pw-129e-519l`, SHA-256 `d6044e642b6ae295ee1164cc52b33ac663e247f03b4b100a0af1a5edfab18cdb`, `86.21M` params, `519` Discogs styles):**
- On real user tracks from `G:\Music\Techno Kilic` and `G:\Music\DigDeeper`, MAEST cleanly separated `Neo Trance / Progressive House / Tech House / Progressive Trance` from `Schranz / Hard Techno` (`Alarico`), `Hardstyle / Hardcore` (`Maddix`), `Pop Rap` (`Dua Lipa`), `Dance-pop` (`Arca`), and `R&B / Neo Soul / Afrobeat` (`Culoe De Song`).
- **`MAEST 519p` (L2-normalized 519-style probability vector)** reduced anisotropy to **`0.6335`**, tripled in-taste vs off-taste cosine separation (**`+0.1786` vs CLAP's `+0.0573`**), reached **`0.8250`** LOO-CV AUC (beating `LogReg` `0.7625`), and cut `local_30s × preview_30s` domain shift AUC from **`0.9850` → `0.6500`**.
- **Verified PyPI dependency fact:** `maest-infer==0.2.0` **requires** `torchaudio>=2.0` (imports `from torchaudio.transforms import Spectrogram, MelScale` inside `helpers/melspectrogram.py`).
- **Critical hardware catch on GTX 1660 Super (Turing TU116, no Tensor Cores):** `FP16` autocast causes `NaN` inside `melspectrogram` and is `3.5×` slower than `FP32`. **Full `FP32` (`batch_size=8`) runs at `4.98 clips/s`, `2,675 MB` peak VRAM, zero NaNs** (`~54.5 min` for `16,280` tracks locally). On **Colab T4** (Tensor Cores), `Mel FP32 + ViT FP16` achieves **`0.999999` cosine parity**, zero NaNs (`~10–15 min` for `16,280` tracks).

---

## 2. Explicit User Decisions & Non-Goals

- **NO Contrastive Classifier (`LogReg` / `Ridge`):** Explicitly rejected by the user as unnecessary complexity; spike confirmed simple `MAEST 519p` cosine (`0.8250`) beat `LogReg` (`0.7625`).
- **NO Hard Style Gate / auto-blocking filter on the model:** The model outputs **unfiltered** 519-style probabilities and top-5 style labels. Blocking remains strictly user-controlled via Artist Blacklist + Index Queue Triage.
- **KEEP CLAP for text `VibeSearch`:** `track_vectors` (`512`-dim CLAP) and `set_vectors` stay intact; `Discogs-MAEST` gets its own LanceDB table **`maest_vectors`** (`519`-dim `float16`).
- **Prefer real online similar-artist APIs** (`Deezer Related`, `ListenBrainz Similar Artists` + cached MusicBrainz MBID, optional `Last.fm artist.getSimilar` when `LASTFM_API_KEY` is configured).
- **Zero fine-tuning of neural weights.**
- **Do NOT touch `laion/clap-htsat-unfused`** (never switch to `laion/larger_clap_music`), **`SIM118`**, native `<audio>` in `playerStore.ts`, or `idx_tracks_reindex_queue`.
- **Blacklist false-positive cleanup:** Already completed live via `DELETE /api/catalog/blacklist/{id}` for **32** confirmed Melodic Techno / Progressive House / Deep House / Trance artists (`Ben Böhmer`, `Jan Blomqvist`, `Joris Voorn`, `WhoMadeWho`, `Booka Shade`, `Stephan Bodzin`, `Boris Brejcha`, `Kölsch`, `Rafael Cerato`, `Jos & Eli`, etc.).
- **Explicit Scope Decision — `ImportLocalLibrary`:** Remains CLAP-only during initial folder scan (`maest_embedded=0`); newly imported local tracks pick up MAEST via the `Backfill Discogs Styles` mode (or normal re-index with `style_embedder`). `LocalReindexWorker` calls `container.index_catalog.execute(...)` so post-download re-embedding automatically includes MAEST once wired.

---

## 3. Pillar 1 — `Discogs-MAEST` 519-Style Engine & Dual-Store Persistence

### 3.1 Dependencies & Settings (`backend/pyproject.toml`, `backend/src/container.py`, `.env.example`)
- `backend/pyproject.toml`:
  - Add `maest-infer>=0.2.0` and `torchaudio>=2.6.0` (verified required by `maest-infer==0.2.0`).
  - Under `[tool.uv.sources]`, add `torchaudio = [{ index = "pytorch-cu124" }]` alongside `torch` so `uv` never pulls a mismatched CPU wheel.
  - Zero `essentia`, zero `timm`, zero new npm packages.
- `Settings` fields (with `.env.example` entries):
  - `MAEST_MODEL_ID = "discogs-maest-30s-pw-129e-519l"`
  - `MAEST_MODEL_SHA256 = "d6044e642b6ae295ee1164cc52b33ac663e247f03b4b100a0af1a5edfab18cdb"` (verified in Colab T4 `worker.py`; local `MaestAudioEmbedder` calls `maest_infer.get_maest(arch=...)`)
  - `MAEST_BATCH_SIZE = 8` (`>= 1`; safe OOM backoff `8 -> 4 -> 2 -> 1 -> CPU`)
  - `MAEST_STYLE_MIN_PROB = 0.15` (`0.0..1.0`)
  - `MAEST_STYLE_TOP_K = 5` (`1..10`)
  - `MAEST_TASTE_MIN_COVERAGE = 0.90` (`0.0..1.0` — explicit activation gate preventing silent catalog collapse during partial backfill!)
  - `LASTFM_API_KEY: str | None = None`
  - `LISTENBRAINZ_USER_AGENT: str = "DigDeeperLocal/1.0 (+https://github.com/digdeeper-local)"`

### 3.2 Domain Contracts (`backend/src/domain/` — 100% Python stdlib)
All repository port methods MUST be **`async def`** matching `backend/src/domain/interfaces/repositories.py`.

- **`domain/entities/track.py` (`Track`):** Additive defaulted fields:
  - `maest_embedded: bool = False` (validated `require_bool`)
  - `style_tags: tuple[str, ...] = ()` (validated `freeze_tuple(..., str)`)
- **`domain/entities/analytics.py`:**
  - `CatalogAnalytics`: add `maest_embedded_count: int = 0`, `maest_pending_count: int = 0` (validated `require_int`, `>= 0`).
  - `RelatedArtistCandidate`: add `provider_sources: tuple[str, ...] = ()` (validated `freeze_tuple(..., str)`).
- **`domain/interfaces/audio_engine.py`:**
  - `StyleEmbeddingResult(vector: EmbeddingVector, style_tags: tuple[str, ...])` (frozen dataclass).
  - `IStyleEmbedder(ABC)`:
    - `model_id: str` (abstract property)
    - `embedding_dimension: int` (abstract property, `519`)
    - `embed_batch_with_styles(self, audios: Sequence[AudioBuffer]) -> Sequence[StyleEmbeddingResult]` (abstract method)
- **`domain/audio_sampling.py`:**
  - `plan_uniform_core_window(duration_seconds: float | None, *, window_seconds: float = 30.0, center_ratio: float = 0.5) -> TimeRange` returning the centered `30.0 s` slice used for MAEST on **both** local files and remote previews (`duration_seconds is None` or `<= window_seconds` returns `TimeRange(0.0, max(1.0, duration_seconds or window_seconds))`).
- **`domain/taste_hygiene.py`:**
  - `MAX_SEEDS_PER_LIKED_ARTIST: Final[int] = 12`
  - `LikedArtistSeedCandidate(track_id: str, artist: str, title: str, duration_seconds: float | None = None, created_at: str | None = None)` (frozen dataclass)
  - `cap_liked_artist_seed_tracks(candidates: Sequence[LikedArtistSeedCandidate], *, max_per_artist: int = MAX_SEEDS_PER_LIKED_ARTIST) -> tuple[str, ...]`: groups by normalized artist key, prefers core tracks (`not is_non_core_taste_variant(title, duration_seconds)` — i.e., excludes short `< 90 s` cuts and non-core variants like Intro/Outro/Skit/Acoustic/Orchestral/Acapella/Live/Mixed while **not** flagging `(Radio Edit)`, `(Original Mix)`, `(Extended Mix)`, or normal club remixes), orders deterministically by `(created_at or "") DESC, track_id ASC` (`None`/empty sorts last), and returns up to `max_per_artist` track IDs per artist. (Local files and explicitly liked tracks remain uncapped.)
- **`domain/interfaces/repositories.py`:**
  - `MaestTrackEmbedding` (frozen dataclass — replaces raw tuple!):
    ```python
    @dataclass(frozen=True, slots=True)
    class MaestTrackEmbedding:
        track_id: str
        vector: EmbeddingVector
        style_tags: tuple[str, ...] = ()
        bpm: float | None = None
        camelot_key: str | None = None
        genre: str | None = None
    ```
    Validated in `__post_init__` (`require_str`, `freeze_tuple(..., str)`, optional `require_float` for `bpm`, optional `str` for `camelot_key`/`genre`).
  - `ITrackReadStore` (concrete defaults):
    - `async def get_maest_pending_ids(self, *, limit: int = 500, max_failures: int = 3, local_first: bool = True) -> tuple[str, ...]: return ()`
    - `async def get_maest_vector_by_id(self, track_id: str) -> EmbeddingVector | None: return None`
    - `async def count_maest_embedded(self) -> int: return 0`
    - `async def count_maest_pending(self, *, max_failures: int = 3) -> int: return 0`
    - `async def find_similar_maest(self, embedding: EmbeddingVector, search_filter: SearchFilter) -> Sequence[TrackMatch]: return ()`
  - `ITrackAnalyticsStore` (concrete default):
    - `async def resolve_active_taste_model(self) -> Literal["maest", "clap"]: return "clap"` (pure read-only decision based on coverage gate — never mutates instance state!)
  - `ITrackWriteStore` (concrete defaults):
    - `async def upsert_maest_many(self, items: Sequence[MaestTrackEmbedding]) -> int: return 0` (commits `maest_vectors` first, then SQLite `maest_embedded=1, style_tags`; never overwrites CLAP `is_embedded`, `embed_source`, BPM, or Camelot key)
    - `async def reset_maest_embeddings(self) -> int: return 0`
  - `IArtistMbidCacheRepository(ABC)` (new):
    - `async def get(self, normalized_key: str) -> tuple[bool, str | None]` — returns `(cache_hit, mbid_or_none)` honoring hit/miss TTL.
    - `async def put(self, normalized_key: str, artist_name: str, mbid: str | None) -> None`
- **`domain/interfaces/catalog.py`:**
  - Add concrete default (using `TYPE_CHECKING` import of `RelatedArtistCandidate` to avoid circular imports):
    ```python
    async def list_related_artists_detailed(
        self,
        artist_name: str,
        *,
        limit: int = 15,
    ) -> Sequence[RelatedArtistCandidate]:
        """Return enriched related-artist candidates with provider provenance."""
    ```
    Default wraps `list_related_artists(...)` into `RelatedArtistCandidate(artist=s.name, priority_score=s.priority_score, source=s.source, external_id=s.external_id, provider_sources=(s.source,))`.
- **`domain/interfaces/llm.py`:**
  - Add optional `reference_artists: Sequence[str] = ()` kwarg to `ILLMService.generate_seed_artists`.

### 3.3 `MaestAudioEmbedder` (`backend/src/data/ml/maest_embedder.py`)
- Implements `IStyleEmbedder`; lazy-loads `maest_infer.get_maest(arch=self._model_id)` on first call.
- **CRITICAL:** Calls `model.init_melspectrogram()` **before** `model.eval().to(device)` so the STFT window lives on CUDA.
- Audio prep: resamples each `AudioBuffer` to `16,000 Hz` mono `float32` (`scipy.signal.resample_poly` when `sample_rate != 16000`), center-crops or zero-pads to exact `480,000` samples (`30.0 s`).
- **Precision rule:** Strictly **`FP32`** on CUDA (zero NaN, `3.5×` faster than `FP16` on GTX 1660 Super).
- Outputs L2-normalized `519`-dim `EmbeddingVector` (rejects NaN/Inf) + top `top_k` (`5`) short style labels (`label.split("---")[-1].strip()`) with `prob >= min_prob` (`0.15`), sorted descending and deduplicated.
- OOM backoff: halves batch size `8 -> 4 -> 2 -> 1`, clears CUDA cache only on OOM recovery, latches smaller working batch size, falls back to CPU only if `batch_size == 1` fails on GPU.

### 3.4 Storage: `SQLite v6` + LanceDB `maest_vectors` (`IvfPq` Divisor Fix!)
- **`SQLiteClient` (`SCHEMA_USER_VERSION = 6`):**
  - Idempotent additive columns on `tracks`: `maest_embedded INTEGER NOT NULL DEFAULT 0`, `style_tags TEXT` (JSON array string; `NULL` when empty).
  - Idempotent additive column on `colab_exports`: `engine TEXT NOT NULL DEFAULT 'clap'`.
  - Index: `CREATE INDEX IF NOT EXISTS idx_tracks_maest_pending ON tracks(maest_embedded, index_failures, created_at, id)`.
  - Table:
    ```sql
    CREATE TABLE IF NOT EXISTS artist_mbid_cache (
        normalized_key TEXT PRIMARY KEY,
        artist_name TEXT NOT NULL,
        mbid TEXT,
        resolved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    ```
    (`SQLiteArtistMbidCacheRepository` parses UTC ISO `resolved_at` with injectable `clock` for deterministic tests: 90-day TTL for non-null hits, 7-day TTL for `NULL` misses.)
- **`LanceDBClient` (`backend/src/data/datasources/local/lancedb_client.py`):**
  - Add `MAEST_DIMENSION = 519`.
  - **CRITICAL `IvfPq` fix:** `519 = 3 × 173` (`519 % 32 == 7`). In `_run_index_maintenance`, pick `num_sub_vectors` dynamically as a valid divisor of `self._vector_dimension`: keep `32` for `512`-dim CLAP; for dimensions not divisible by `32` (such as `519`), pick the largest divisor `<= 64` (falling back to `IvfFlat` when the only divisors `<= 64` are tiny like `1` or `3`, avoiding degraded PQ recall!). Verify with a real LanceDB index-creation test on `MAEST_DIMENSION = 519`.
  - Wired in `Container` as `self.maest_vectors = LanceDBClient(settings.lancedb_path, table_name="maest_vectors", vector_dimension=MAEST_DIMENSION, auto_index_on_upsert=False)` (closed cleanly on shutdown alongside `vectors` and `set_vectors`).
- **`track_mapper.py`:** Use defensive `_row_field(row, "maest_embedded")` and `_row_field(row, "style_tags")` (parsing JSON safely with `()` fallback on `NULL`, empty, or malformed JSON).
- **`HybridTrackRepository` & `TrackAnalyticsQueriesMixin`:**
  - Optional constructor arg `maest_vectors: LanceDBClient | None = None` + `maest_taste_min_coverage: float = 0.90` (all existing 2–3 arg callers stay 100% compatible).
  - **`delete_by_ids` (`track_repository.py:1825`) AND `delete_vectors_by_ids` (`track_analytics_queries.py:132`)** BOTH delete from `self._vectors` AND `self._maest_vectors` (when wired) so resumable bulk cleanup leaves zero orphan 519d vectors!
  - **`_sync_catalog_revision` (`track_repository.py:209`) AND `ensure_vector_index` (`track_repository.py:246`)** refresh/maintain `self._maest_vectors` alongside `self._vectors`.
  - `reset_maest_embeddings()` clears `maest_vectors` and sets `maest_embedded = 0, style_tags = NULL` without touching CLAP vectors, `is_embedded`, `embed_source`, BPM, or Camelot key.
  - `upsert_maest_many(items)` resolves canonical IDs if needed, writes `maest_vectors` FIRST (with NaN/Inf rejection), then sets `maest_embedded = 1, style_tags = ?` in SQLite (trigger `trg_tracks_rev_upd` automatically bumps `cache_revisions('catalog')`, while `trg_tracks_fts_upd` only watches `title, artist` so FTS5 does not thrash).

### 3.5 Indexing (`IndexCatalog`), `DigSimilarTracks` & `VibeSearch`
- **`IndexCatalog`:**
  - Optional `style_embedder: IStyleEmbedder | None = None` constructor arg; optional `maest_backfill_only: bool = False` on `execute(...)`.
  - **Normal dual-embed mode (`maest_backfill_only=False`):**
    - `_decode_track_audio` returns an explicit optional `maest_buf: AudioBuffer | None`.
    - For **local files**, reuse zone 1 **only** when zone 1 itself decoded cleanly for the `50%` window (`plan_uniform_core_window`); otherwise call `decode_segment(path, plan_uniform_core_window(duration_seconds), sample_rate=16_000, channels=1)` directly — **never** center-crop a spliced concatenation when an earlier zone failed!
    - For **remote `30 s` previews**, reuse the already-downloaded in-RAM PCM buffer (zero extra HTTP download).
    - After `upsert_many` resolves canonical IDs for the batch, run `style_embedder.embed_batch_with_styles(...)` and commit via `upsert_maest_many(...)` using those canonical IDs. If CLAP succeeds but MAEST raises for a track, log warning, keep the CLAP embedding committed, and leave `maest_embedded = 0` so backfill picks it up later (never fail/roll back CLAP).
  - **Backfill mode (`maest_backfill_only=True`):**
    - Dedicated `_CandidateSource` branch calling `get_maest_pending_ids(limit=..., max_failures=..., local_first=True)` and skipping `get_embedded_ids`.
    - Skips `ProcessPoolExecutor` CPU feature extraction and skips CLAP inference completely.
    - Decodes `30.0 s` directly at `16_000 Hz` mono (`decode_segment` for local files via `plan_uniform_core_window`, `decode_url` for previews), runs `style_embedder`, and commits via `upsert_maest_many`.
- **`DigSimilarTracks` (`GET /api/dig/{track_id}`):**
  - Check **MAEST first** (when `reference.maest_embedded` is True and `get_maest_vector_by_id(track_id)` returns a vector): search `find_similar_maest(...)` and return `similarity_model="maest"` — works even for MAEST-only tracks where `reference.embedding is None`!
  - Otherwise, if `reference.embedding is not None`, search `find_similar(...)` (CLAP) and return `similarity_model="clap"`.
  - If neither vector exists, raise `TrackNotEmbeddedError`.
  - Note: during partial backfill, if the reference track is MAEST-embedded, `DigSimilarTracks` searches only MAEST-embedded tracks; `DigResponse` explicitly surfaces `similarity_model: "maest" | "clap"` so the UI is honest.
- **`VibeSearch` (`POST /api/vibe-search`):**
  - **Unchanged** — continues using `ClapAudioEmbedder.embed_text` + `track_vectors` (`512`-dim CLAP).

### 3.6 Colab T4 Pilot Support (`backend/src/data/colab_pilot/` & `notebooks/`)
- Schema `colab_exports` gains `engine TEXT NOT NULL DEFAULT 'clap'` (`SQLite v6`). `batches_index.json`, `results_index.json`, `UploadBundleResult`, and `colab_work_tracker` carry `engine` (`"clap" | "maest"`).
- `list_outstanding_track_ids(engine: Literal["clap", "maest"] | None = None)` scopes protection cleanly:
  - `reset_embeddings()` checks outstanding `engine="clap"` exports.
  - `reset_maest_embeddings()` checks outstanding `engine="maest"` exports.
  - Track/artist delete checks **all** engines (`engine=None`).
- **`bundle.py` & `exporter.py`:**
  - When `engine == "maest"`, select pending `maest_embedded = 0` preview tracks (regardless of CLAP `is_embedded`!).
  - `import_results_bundle_to_repo`: cross-check `batches_index.json["engine"]` against result JSON `format_version` (reject mismatch with clear error); for `engine="maest"`, skip `maest_embedded=1` duplicates (NOT CLAP `already_embedded_ids` or `local_core_ids`!), validate via `validate_maest_results` (519d, L2 norm check, NaN/Inf reject, `style_tags` list), commit via `upsert_maest_many` (zero writes to CLAP vectors / `embed_source` / BPM / key), and report `remaining = await track_repository.count_maest_pending()`.
- **`results_format.py`:** Add `MAEST_RESULT_FORMAT_VERSION = "digdeeper.colab_maest_result.v1"`, `EXPECTED_MAEST_MODEL_ID = "discogs-maest-30s-pw-129e-519l"`, `EXPECTED_MAEST_MODEL_SHA256 = "d6044e642b6ae295ee1164cc52b33ac663e247f03b4b100a0af1a5edfab18cdb"`, `EXPECTED_MAEST_DIMENSION = 519`, and `validate_maest_results`.
- **`worker.py` & `notebook_builder.py` & `notebooks/digdeeper_colab_index_pilot.ipynb`:**
  - `run_bundle` reads `"engine"` from `batches_index.json` (default `"clap"`).
  - When `engine == "maest"`: install `maest-infer==0.2.0` (with SHA-256 checkpoint check), call `init_melspectrogram()` before `.to(device)`, run **Mel `FP32` + ViT `FP16`** on Colab T4, **skip Librosa `analyze_pcm`** completely (huge speedup on Colab's 2 vCPUs), emit 519d float16 L2-normalized probability vector + top-5 `style_tags`.
  - Regenerate `notebooks/digdeeper_colab_index_pilot.ipynb` via `write_colab_notebook()` so `test_notebook_bundles_exact_worker_source` passes!
- **`routes/pilot.py` & `pilot_commands.py`:**
  - `IndexCatalog` `maest_backfill_only=True`: `IndexResult.embedded_total` returns `count_maest_embedded()` so backfill telemetry stays truthful.
  - `PilotExportSummaryDTO` / `ColabExportSummary`: add `engine: Literal["clap", "maest"] = "clap"` so the Pipeline exports list distinguishes CLAP vs MAEST bundles.
  - `POST /api/pilot/export` accepts `engine: Literal["clap", "maest"] = "clap"` and sets `X-Pilot-Engine` response header.
  - CLI `dig pilot export --engine clap|maest` and `dig pilot import` route through `maest_vectors` when `engine == "maest"`.

---

## 4. Pillar 2 — Clean `MAEST 519p` Taste Baseline (No Extra Classifier, Zero Complexity Creep)

- **No LogReg/Ridge classifier. No Hard Style Gate.** Keep existing `SklearnTasteEngine` (spherical KMeans + streamed CSLS + MMR).
- **`resolve_active_taste_model()` numerator:** Compute `COUNT(*) WHERE is_embedded = 1 AND maest_embedded = 1` divided by `COUNT(*) WHERE is_embedded = 1` (never raw `maest_embedded_count`, so MAEST-only tracks cannot push `ratio > 1.0`).
- **Per-call `(engine, vector_store)` routing & explicit activation gate (`track_repository.py` + `track_analytics_queries.py`):**
  - `resolve_active_taste_model()` returns `"maest"` **only** when `self._maest_vectors is not None`, `embedded_total > 0`, and `(both_embedded_count / embedded_total) >= self._maest_taste_min_coverage` (default **`0.90`**) — preventing partial backfill from silently collapsing `FOR YOU`, artist badges, or `find_similar_artists_by_seed_keys`!
  - Every vector-touching taste/similarity method resolves `(engine, vec_store)` once per call and passes `vec_store` everywhere (never hardcoding `self._vectors` with a 519d centroid!):
    - `track_repository.py`: `_select_taste_seeds`, `_get_or_compute_taste_clusters`, `get_track_taste_ranking`, `find_taste_matches(approx=True)`, `get_artist_taste_scores_with_counts`.
    - `track_analytics_queries.py`: `get_artist_taste_scores_for_artists`, `find_similar_artists_by_seed_keys`.
  - Include `engine` (`"maest" | "clap"`) in all three taste cache keys (`_taste_profile_cache`, `_taste_scores_cache`, `_taste_scores_with_counts_cache`).
  - Route handlers (`routes/catalog.py`) obtain `active_taste_model = await container.track_repository.resolve_active_taste_model()` explicitly (race-free, zero mutable repo state!).
- **Balanced Liked-Artist Seed Sampling:** `_select_taste_seeds` queries `SELECT ..., created_at` and calls `cap_liked_artist_seed_tracks(..., max_per_artist=12)` so 97 liked artists (`11,979` tracks) never drown out local files and explicitly liked tracks (which remain uncapped).

---

## 5. Pillar 3 — Real Online Similar-Artist Services & Closing Fetch Leaks

### 5.1 Online Similar-Artist Adapters (`backend/src/data/datasources/remote/`)
1. **`ListenBrainzSimilarProvider` (`listenbrainz_provider.py`):**
   - Reuses `AsyncTokenBucket(rate_per_second=1.0, capacity=1.0)` from `data/datasources/remote/rate_limiter.py` for MusicBrainz `https://musicbrainz.org/ws/2/artist/` (`LISTENBRAINZ_USER_AGENT`, 10s timeout, zero retry storms on `503`).
   - Caches hits (90d) and `NULL` misses (7d) in `artist_mbid_cache` via `IArtistMbidCacheRepository`.
   - Calls `https://labs.api.listenbrainz.org/similar-artists/json` (`session_based_days_7500_session_300_contribution_5_threshold_10_limit_100_filter_True_skip_30`).
   - Fails gracefully (logs warning, returns `()`) on `503`, timeout, or HTTP/JSON errors.
2. **`LastFmSimilarProvider` (`lastfm_provider.py`):**
   - Optional adapter enabled only when `Settings.lastfm_api_key` is non-blank.
   - Reuses `AsyncTokenBucket(rate_per_second=2.0, capacity=2.0)`, 10s timeout, handles HTTP `429` / JSON error code `29` gracefully.
   - **Secret redaction:** Never log raw `api_key=` query URLs or include `api_key` in raised exception messages.
3. **`CompositeSimilarArtistDiscovery` (`composite_discovery.py`):**
   - Implements `ISeedDiscovery`; delegates `discover(...)` to `DeezerSeedCrawler`.
   - `list_related_artists_detailed(artist_name, limit=15)` calls `deezer`, `listenbrainz`, and (when configured) `lastfm` — isolating `ProviderError` / `ProviderRateLimitError` / `ProviderNotFoundError` **per provider** so one failing service never aborts discovery!
   - Deduplicates by `normalize_artist_key`, preserves first-seen display name, boosts `priority_score` by `+0.08` per extra corroborating service (capped at `1.0`), and records `provider_sources: tuple[str, ...]`.
   - `ManageCatalog.discover_related_from_taste` calls `list_related_artists_detailed`, sorts by `(unique_service_hits, shared_root_count, priority_score)`, exposes `provider_sources` on `RelatedArtistCandidateDTO`. (Note: persisted seeds via `save_as_pending_seeds=True` keep existing trusted source labels `"liked-related"` / `"deezer-graph"` for Stage 2 priority compatibility.)
   - **Latency note:** On cold uncached `max_roots=12`, MusicBrainz `1 req/s` adds ~`12–15 s` total once; subsequent calls hit `artist_mbid_cache`.

### 5.2 Close `category='general'` Leak & Anchor `seed-llm`
- **`FetchCatalogMetadata._select_seeds(...)`:** When `electronic_only=True`, pass `category="electronic"` to `self._seed_repository.list_by_status(...)` (explicit `seed_names` bypasses `_select_seeds`; `retry_filtered=True` + `electronic_only=True` also excludes `general` seeds).
- **`BuildSeedList` + `MultiLLMClient`:** Pass up to `15` top local/liked artists as `reference_artists` into `generate_seed_artists` ONLY when non-empty (keeping fakes compatible too — plus updating `FakeLLM` in tests).
- **Stage 1 UI (`AddMusicStage.tsx:463` & `pipelineParams.ts`):** Default `general_limit` to `0` (UI-only default; CLI/API defaults stay untouched).

---

## 6. Presentation & Frontend Contracts

- **`JobManager._run_index` (`backend/src/presentation/api/job_manager.py:417-616`):**
  - Forward `style_embedder=getattr(container, "maest_embedder", None)` via signature inspection into `self._index_factory(**factory_kwargs)` so Turbo / custom-worker runs do NOT silently skip MAEST!
  - Support `maest_backfill_only: bool = False` in `IndexJobParams`, `_IndexQueueScopeFields` (inherited by both `IndexQueuePreviewRequest` and `IndexQueueArtistTracksRequest`), and `preview_index_queue` (sizing `job.total` from `count_maest_pending()` when true).
- **Capability endpoint:** Add `GET /api/stats/capabilities` -> `CapabilitiesResponse(lastfm_configured: bool, maest_model_id: str, maest_taste_min_coverage: float)` (read-only, never exposes secret values).
- **API DTOs:**
  - `TrackDTO`: `maest_embedded: bool = False`, `style_tags: list[str] = Field(default_factory=list)`.
  - `CatalogAnalyticsDTO`: `maest_embedded_count: int = 0`, `maest_pending_count: int = 0`.
  - `DigResponse`: `similarity_model: Literal["maest", "clap"] = "clap"`.
  - `TasteRankingResponse`: `active_taste_model: Literal["maest", "clap"] = "clap"`.
  - `RelatedArtistCandidateDTO`: `provider_sources: list[str] = Field(default_factory=list)`.
  - `PilotStatusResponse`: `maest_pending: int = 0`, `maest_embedded: int = 0`.
  - `PilotExportSummaryDTO`: `engine: Literal["clap", "maest"] = "clap"`.
- **Frontend UI:**
  - `TrackRow`, `ArtistModal`, `IndexQueuePreviewPanel`: up to 2–3 compact `style_tags` pills when present.
  - Stage 3 `IndexAudioStage`: **`Backfill Discogs Styles (N)`** preset (`maest_backfill_only=true`, `limit=0`) + **`Engine: CLAP / Discogs-MAEST`** toggle on Colab T4 export card.
  - Stage 1 `AddMusicStage.tsx`: `general_limit` default/fallback `"0"`.
  - `Dig.tsx`: active model pill (`Discogs-MAEST` vs `CLAP`) + provider badges (`Deezer`, `ListenBrainz`, `Last.fm`) on Related Artists.
  - `Settings.tsx`: read-only `Last.fm API Key` configured indicator from `GET /api/stats/capabilities`.
