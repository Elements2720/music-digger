# Local Embedded Artwork — Design Spec

**Date:** 2026-12-28  
**Status:** Audit Approved (Pending User Approval)  
**Target Branch:** Dedicated worktree off `master` (`master @ 8baf791`)

---

## 1. Intent & Verified Forensic Baseline (2026-12-28)

Local audio files imported into DigDeeper Local already carry valid embedded cover art, yet the UI renders placeholder initials for local-only tracks and artists, and falls straight to initials if a remote Apple CDN image errors for a downloaded track.

Forensic audit of the live catalog (`storage/app.db`, `18,228` tracks) and local audio files confirmed:

- **`18,102` `source='itunes'` tracks:** 100% have `is1-ssl.mzstatic.com` `artwork_url`.
- **`126` `source='local'` tracks:** ALL `126` have `artwork_url = NULL` (`101` in `G:\Music\Techno Kilic`, `25` in `G:\Music\Techno Kilic\Set 2`).
- **`181 / 181` (100.0%) tracked local audio files** contain valid embedded cover art (`bad = 0`), sized **`11,519 bytes` to `3,645,301 bytes` (`3.65 MB`)**:
  - `G:\Music\DigDeeper` (`source='itunes'`, `50` tracked): `50/50` have HTTP `200` `artwork_url` AND `50/50` embedded JPEG `covr` (`14` older `.m4a` files in that folder are unlinked in DB).
  - `G:\Music\Techno Kilic` (`source='itunes'`, `id LIKE 'local:%'`, `5` matched): `5/5` have HTTP `200` `artwork_url` AND `5/5` embedded cover art.
  - `G:\Music\Techno Kilic` (`source='local'`, `101`): `101/101` embedded cover art (`84` `.m4a` JPEG `covr`, `15` `.flac` JPEG `pictures`, `2` `.flac` PNG `pictures`).
  - `G:\Music\Techno Kilic\Set 2` (`source='local'`, `25`): `25/25` embedded JPEG `covr`.
- **`Library → Artists`:** **`81` artists** with local tracks display placeholder initials because `TrackAnalyticsQueriesMixin._lookup_artist_artwork()` ([track_analytics_queries.py](../../../backend/src/data/repositories/track_analytics_queries.py)) only selects rows where `artwork_url IS NOT NULL AND TRIM(artwork_url) != ''`.
- **Frontend `Artwork` ([ui.tsx](../../../frontend/src/components/ui.tsx)):** Reads only `track.artwork_url` and falls straight back to initials on `onError`, with no fallback to local embedded cover art when a downloaded track's remote Apple CDN image fails or throttles.
- **Pillow availability:** `pillow==13.0.0` is already locked in `backend/uv.lock` (transitive via `torchvision`) and installed in `backend/.venv`, so declaring `"pillow>=10.0"` in `backend/pyproject.toml` adds zero new downloads.

---

## 2. Goals, Non-Goals & Anti-Goals

### Goals
1. Serve embedded cover art on demand for local audio tracks (`.m4a`, `.flac`, `.ogg`/`.opus`, `.mp3`, `.aiff`/`.aif`, `.wav`) via `GET /api/catalog/tracks/{track_id}/artwork` (and backwards-compatible alias `GET /api/tracks/{track_id}/artwork`).
2. Downscale oversized embedded covers to lightweight thumbnails (`max_edge=300`, JPEG ~10–25 KB instead of raw 3.65 MB) with EXIF orientation handling, alpha compositing onto dark editorial background, and verbatim passthrough for already-small JPEGs.
3. Automatically populate `/api/catalog/tracks/{encoded_id}/artwork` in:
   - `track_payload()` when `has_local_file=True` and `track.artwork_url` is blank/`None`.
   - `artist_summary_payload()` when `summary.artwork_url` is blank/`None` and `summary.fallback_artwork_track_id` is set (fixes the `81` local-only artists in `Library → Artists`).
4. Add single-shot browser fallback (`remote → local embedded → initials`) in `Artwork` for tracks with `has_local_file=True`, avoiding duplicate fetches and infinite `onError` loops.
5. Support strong HTTP caching (`ETag`, `If-None-Match` → `304 Not Modified`, `Cache-Control: private, max-age=86400`, `X-Content-Type-Options: nosniff`) plus bounded in-memory `TTLCache` keyed by `(resolved_path, mtime_ns, size, max_edge)`. Note: `max_age=86400` trades up to 24h browser staleness after editing embedded tags on disk for zero per-scroll revalidation requests (server `TTLCache` itself invalidates immediately on `(mtime_ns, size)` change).
6. Require **zero SQLite schema migration** and **zero LanceDB reads** on artwork requests.

### Non-Goals
- No SQLite schema migration or new columns.
- No disk thumbnail cache directory under `storage/`.
- No remote iTunes artwork scraping for `source='local'` tracks.
- No automatic import/re-link of the `14` unlinked older `.m4a` files in `G:\Music\DigDeeper` (already handled by the existing `Import Local Folder` workflow).
- No UI query-param switcher for multiple thumbnail sizes (server accepts internal default `max_edge=300`).

### Anti-Goals
- Never stream raw 3–4 MB embedded covers over Tailscale/mobile when Pillow is available.
- Never accept arbitrary filesystem paths from HTTP requests — only look up `track_id` via `get_metadata_by_id()`.
- Never serve SVG, HTML, or unvalidated bytes (`X-Content-Type-Options: nosniff`, strict magic-byte check against JPEG/PNG/WebP allowlist).
- Never touch LanceDB on artwork requests.
- Never break `backend/tests/domain/test_domain_purity.py` (stdlib only in `domain/`).
- Never construct `/api/...` HTTP URLs inside `data/`.
- Never introduce infinite `onError` retry loops or stale recycled-row failure state in `Artwork`.

---

## 3. Approaches Considered

| Approach | Summary | Trade-offs | Decision |
|---|---|---|---|
| **A. On-demand API endpoint + in-memory `TTLCache` + Pillow downscaling + frontend fallback** | Extract embedded cover via `mutagen` on request, validate magic bytes, resize to `<= 300px` JPEG via Pillow, cache in bounded `TTLCache` keyed by `(path, mtime_ns, size, max_edge)`, serve with `ETag`/`304`/`nosniff`. Synthesize artwork URL in API serializers and fall back once in `Artwork`. | First cold view reads header bytes from local SSD (single-digit ms per track, thread-offloaded); zero schema migration, zero orphan disk cache, instant update when tags change, works automatically for all existing `181` local files. | **Chosen** |
| **B. Extract thumbnails to `storage/artwork/` during `ImportLocalLibrary`** | Write JPEG thumbnails to disk on import and persist paths in SQLite. | Requires DB migration + full re-import of `181` files; creates disk-vs-DB sync/cleanup complexity on track delete/move/re-download. | Rejected |
| **C. Remote iTunes artwork lookup for `source='local'` tracks** | Search Apple CDN by artist/title for missing artwork URLs. | Unreliable for DJ edits/bootlegs, wastes Apple's `18 req/min` rate budget, fails offline. | Rejected |

---

## 4. Architecture & Exact Contracts

Dependencies point strictly inward (`presentation -> domain <- data`, wired in `container.py`).

### 4.1 Domain Layer (stdlib only)

1. **`backend/src/domain/interfaces/local_library.py`** (re-exported in `backend/src/domain/interfaces/__init__.py`):
   - `ALLOWED_ARTWORK_MEDIA_TYPES: frozenset[str] = frozenset({"image/jpeg", "image/png", "image/webp"})`
   - `@dataclass(frozen=True, slots=True) class EmbeddedArtwork`:
     - `data: bytes` — must be `bytes` and non-empty (`TypeError` / `ValueError`).
     - `media_type: str` — must be `str` in `ALLOWED_ARTWORK_MEDIA_TYPES` (`TypeError` / `ValueError`).
     - `etag: str` — must be non-empty `str` (`TypeError` / `ValueError`).
   - `class ILocalArtworkReader(ABC)`:
     - `@abstractmethod async def read_artwork(self, file_path: Path | str, *, max_edge: int = 300) -> EmbeddedArtwork | None:`
       - Returns validated embedded cover art (optionally downscaled so `max(width, height) <= max_edge`), or `None` when absent, unreadable, unsupported, oversized, or corrupt.

2. **`backend/src/domain/entities/analytics.py`**:
   - Add optional trailing field to `ArtistSummary`:
     - `fallback_artwork_track_id: str | None = None`
   - Validated in `__post_init__` with `optional_str(self.fallback_artwork_track_id, "fallback_artwork_track_id")`.
   - Keeps all existing positional/keyword `ArtistSummary(...)` call sites backwards-compatible and keeps `data/` completely decoupled from HTTP URL paths.

### 4.2 Data Layer

1. **`backend/src/data/datasources/local/local_artwork_reader.py`** (`MutagenLocalArtworkReader(ILocalArtworkReader)`):
   - **Constants:**
     - `DEFAULT_MAX_EDGE = 300`
     - `MIN_MAX_EDGE = 64`
     - `MAX_MAX_EDGE = 1200`
     - `MAX_RAW_ARTWORK_BYTES = 16 * 1024 * 1024` (16 MiB raw tag payload cap)
     - `MAX_IMAGE_PIXELS = 40_000_000` (decompression-bomb guard)
     - `PASSTHROUGH_JPEG_MAX_BYTES = 120_000`
     - `DEFAULT_CACHE_MAXSIZE = 512` (worst-case ~15 MB for 300px JPEGs; bounded even with fallback raw images)
     - `DEFAULT_CACHE_TTL_SECONDS = 3600.0`
     - `ALPHA_COMPOSITE_BG_RGB = (20, 20, 24)`
   - **Dependency declaration:** Add `"pillow>=10.0"` to `backend/pyproject.toml` `[project.dependencies]` (already locked at `13.0.0` in `backend/uv.lock`). Lazy import inside `_process_image_bytes()` keeps graceful `ImportError` fallback returning `(raw, detected_mime)` if an environment lacks Pillow.
   - **Constructor:**
     ```python
     class MutagenLocalArtworkReader(ILocalArtworkReader):
         def __init__(
             self,
             *,
             cache_maxsize: int = DEFAULT_CACHE_MAXSIZE,
             cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
             max_raw_bytes: int = MAX_RAW_ARTWORK_BYTES,
             max_image_pixels: int = MAX_IMAGE_PIXELS,
         ) -> None: ...
     ```
   - **Caching & Concurrency:**
     - `cachetools.TTLCache(maxsize=cache_maxsize, ttl=cache_ttl_seconds)` protected by `threading.Lock`.
     - Lock is held **only** for cache lookup and insertion — **never** during `os.stat`, `mutagen.File`, or Pillow decoding/resizing.
     - Stores hits (`EmbeddedArtwork`) and deterministic negative misses (`_MISSING` sentinel object).
     - Cache key: `(str(resolved_path), st.st_mtime_ns, st.st_size, clamped_max_edge)`.
     - `max_edge` is clamped to `[MIN_MAX_EDGE, MAX_MAX_EDGE]` (defaulting to `DEFAULT_MAX_EDGE` if invalid).
     - `os.stat(resolved_path)` checks `stat.S_ISREG(st.st_mode)` — missing file, directory, or any `OSError` (including transient Windows sharing locks / `PermissionError` / `WinError 32` during `os.stat`, `Path.resolve()`, or `mutagen.File()`) returns `None` immediately **without** inserting `_MISSING` into cache. Only deterministic absence on a readable regular audio file lacking embedded artwork tags, or parse/validation failures, cache `_MISSING`.
     - When Pillow is unavailable (`ImportError` fallback), do **not** cache raw payloads larger than `PASSTHROUGH_JPEG_MAX_BYTES` (`120_000` bytes) so worst-case cache RAM stays bounded even without downscaling.
     - File stat, cache check, mutagen extraction, Pillow resize, and SHA-256 ETag run inside `await asyncio.to_thread(self._read_sync, file_path, clamped_max_edge)`.
   - **Tag Extraction Priority (`mutagen.File(path, easy=False)`):**
     1. **MP4 / M4A `covr` atom:** `tags.get("covr")` — first item with non-empty `bytes(item)`.
     2. **FLAC `audio.pictures`:** prefer first non-empty `pic.data` where `getattr(pic, "type", None) == 3` (Front Cover); else first non-empty `pic.data`.
     3. **Ogg Vorbis / Opus `metadata_block_picture`:** lookup via `tags.get("metadata_block_picture")` (guarded with `try/except ValueError`), with case-insensitive fallback key scan if absent; accept either `str` or `Sequence[str]` (check `isinstance(val, str)` **before** `isinstance(val, Sequence)` so a bare string isn't iterated character-by-character); `base64.b64decode(..., validate=False)` into `mutagen.flac.Picture(raw_block)` (catching `(mutagen.flac.error, ValueError, EOFError, struct.error, UnicodeDecodeError)` — note `FLACPictureError` does not exist in `mutagen 1.48.1`), preferring `type == 3`, else first non-empty.
     4. **ID3 (`MP3`, `AIFF`, `WAV` with ID3) `APIC` frames:** `tags.getall("APIC")` if available, else `[v for k, v in tags.items() if isinstance(k, str) and k.startswith("APIC")]`; prefer `frame.type == 3` (Front Cover), else first non-empty `frame.data`.
     - Catch `(mutagen.MutagenError, ValueError, KeyError, struct.error, EOFError)` for malformed/unsupported containers and return `None` (cached as `_MISSING` for the file's `(mtime_ns, size)`). Catch `OSError` separately and return `None` **without** caching `_MISSING`. Note: `mutagen` allocates an entire tag frame in memory before `len(raw) > max_raw_bytes` runs (acceptable for trusted local audio files).
   - **Magic-Byte MIME Validation (`_detect_image_mime(raw: bytes) -> str | None`):**
     - `raw.startswith(b"\xff\xd8\xff")` → `"image/jpeg"`
     - `raw.startswith(b"\x89PNG\r\n\x1a\n")` → `"image/png"`
     - `len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"` → `"image/webp"`
     - Anything else (SVG, HTML, GIF, truncated header, text) → `None`.
     - Reject empty payloads or `len(raw) > self._max_raw_bytes` → `None`.
   - **Image Validation & Downscaling (`_process_image_bytes(raw: bytes, detected_mime: str, max_edge: int, max_image_pixels: int) -> tuple[bytes, str] | None`):**
     - Try lazy `from PIL import Image, ImageOps`; on `ImportError`, return `(raw, detected_mime)` (caller skips caching when `len(raw) > PASSTHROUGH_JPEG_MAX_BYTES`).
     - Inside `with Image.open(io.BytesIO(raw)) as img:`:
       - Verify `img.format in {"JPEG", "PNG", "WEBP"}`, `img.width > 0`, `img.height > 0`, and `img.width * img.height <= max_image_pixels` **before** calling `img.load()`.
       - If `getattr(img, "is_animated", False)` is True, call `img.seek(0)` to flatten animated WebP deterministically.
       - Call `img.load()` to verify image data isn't truncated/corrupt.
       - Inspect EXIF orientation (`orientation = img.getexif().get(274)` inside the exception guard).
       - **Small JPEG passthrough (zero generation loss):** if `detected_mime == "image/jpeg"` and `max(img.size) <= max_edge` and `len(raw) <= PASSTHROUGH_JPEG_MAX_BYTES` and `orientation in (None, 1)`, return `(raw, "image/jpeg")`.
       - Otherwise assign `work = ImageOps.exif_transpose(img)` (separate variable; do not overwrite the `with` context target), resize with `work.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)` if `max(work.size) > max_edge`, composite alpha onto `ALPHA_COMPOSITE_BG_RGB` when `work.mode in ("RGBA", "LA", "PA")` or (`work.mode == "P"` and `"transparency" in work.info`) via `rgba = work.convert("RGBA"); bg = Image.new("RGBA", rgba.size, (*ALPHA_COMPOSITE_BG_RGB, 255)); out = Image.alpha_composite(bg, rgba).convert("RGB")`, otherwise `out = work.convert("RGB")`, and encode JPEG (`format="JPEG", quality=85, optimize=True`).
       - Wrap the entire open/validate/exif/transpose/thumbnail/convert/save pipeline in `except (Image.DecompressionBombError, Image.UnidentifiedImageError, OSError, ValueError, SyntaxError, TypeError, KeyError, struct.error): return None` (fail closed).
     - Keep `Image.MAX_IMAGE_PIXELS` untouched globally (do not mutate process-global Pillow state from threads); enforce `img.width * img.height > max_image_pixels` directly on the opened image while still catching `Image.DecompressionBombError`.
   - **ETag:** Strong quoted SHA-256 prefix of the **final served bytes**: `f'"{hashlib.sha256(out_bytes).hexdigest()[:16]}"'`.

2. **`backend/src/data/repositories/track_analytics_queries.py`**:
   - **Preserve existing `_lookup_artist_artwork(self, artist_names: Sequence[str]) -> dict[str, str | None]` unchanged** (existing unit test `backend/tests/data/test_track_repository.py:3596` calls it directly and asserts `dict[str, str | None]` plus zero `fetchone` loops!).
   - Add **`_lookup_artist_local_artwork_fallback(self, artist_names: Sequence[str]) -> dict[str, str]`**:
     - Batched in chunks of `900`, single `fetchall` per chunk (zero `fetchone` calls):
       ```sql
       SELECT artist, id
       FROM (
           SELECT
               artist,
               id,
               ROW_NUMBER() OVER (
                   PARTITION BY artist
                   ORDER BY updated_at DESC, id DESC
               ) AS rn
           FROM tracks
           WHERE artist IN ({placeholders})
             AND local_path IS NOT NULL
             AND TRIM(local_path) != ''
       )
       WHERE rn = 1
       ```
     - Returns `{str(row["artist"]): str(row["id"])}`.
   - **Accepted trade-off (`rn = 1` masking):** If an artist's newest local track has a deleted file or no embedded art, an older local track with art is not probed (avoids N filesystem stats per Library page).
   - Update `_row_to_artist_summary(...)` with optional keyword param `fallback_artwork_track_id: str | None = None`, passing it to `ArtistSummary(...)`.
   - In both `list_artists_summary(...)` and `list_artists_summary_by_names(...)`: when `include_artwork` is True and page artists is non-empty, call `_lookup_artist_artwork(...)`, then call `_lookup_artist_local_artwork_fallback([name for name in page_artists if not artworks.get(name)])` **only** when there is at least one artist missing remote `artwork_url`.

### 4.3 Container & Presentation API Layer

1. **`backend/src/container.py`**:
   - Import `MutagenLocalArtworkReader` from `data.datasources.local.local_artwork_reader` (and `ILocalArtworkReader` if typing attribute with ABC).
   - Declare `self.local_artwork_reader: ILocalArtworkReader | None = None` in `Container.__init__`.
   - Wire `self.local_artwork_reader = MutagenLocalArtworkReader()` in `Container.start()`.
   - In `Container.close()`, set `self.local_artwork_reader = None` to release cached artwork bytes cleanly on teardown/restart.

2. **`backend/src/presentation/api/schemas.py`**:
   - Add helper:
     ```python
     def local_track_artwork_url(track_id: str) -> str:
         """Return the local embedded-artwork URL for a track ID."""
         return f"/api/catalog/tracks/{quote(track_id, safe='')}/artwork"
     ```
   - In `track_payload()`:
     - Normalize `has_local` consistently with `get_track_artwork`: `isinstance(raw_local, str) and bool(raw_local.strip())`.
     - Keep `track.artwork_url` when non-blank (`isinstance(raw_art, str) and raw_art.strip()`).
     - Otherwise, if `has_local` is True, set `"artwork_url": local_track_artwork_url(track.id)`.
     - Otherwise keep `None`.
   - In `artist_summary_payload()`:
     - Keep `summary.artwork_url` when non-blank.
     - Otherwise, if `fallback_id := getattr(summary, "fallback_artwork_track_id", None)` is non-blank, set `"artwork_url": local_track_artwork_url(fallback_id)`.
     - Otherwise keep `None`.
   - `ArtistSummaryDTO` and `TrackDTO` shapes remain unchanged.

3. **`backend/src/presentation/api/routes/catalog.py`**:
   - Add `_ARTWORK_IMAGE_RESPONSES` documenting `200` (`image/jpeg`, `image/png`, `image/webp` binary), `304` (Not Modified), and `404` (Not Found).
   - Add `_if_none_match_matches(header_value: str | None, etag: str) -> bool`:
     - Returns `False` if header is `None` or blank.
     - Returns `True` if `header_value.strip() == "*"` (sole wildcard per RFC 9110 §13.1.2).
     - Splits comma-separated entity-tags, strips whitespace, strips **case-sensitive** `W/` weak prefix (`token[2:] if token.startswith("W/") else token`), and compares against strong `etag` (RFC 9110 §8.8.3 / §13.1.2 weak comparison).
   - Add dual **GET-only** endpoints mirroring `get_track_audio` — **MUST set `response_class=Response`** (otherwise FastAPI's `default_response_class=ORJSONResponse` injects an empty `application/json` schema on `200` and breaks `untyped_json_routes == []` in `test_api_routes.py:2410-2422`):
     ```python
     @router.get(
         "/catalog/tracks/{track_id}/artwork",
         response_class=Response,
         responses=_ARTWORK_IMAGE_RESPONSES,
     )
     @router.get(
         "/tracks/{track_id}/artwork",
         response_class=Response,
         responses=_ARTWORK_IMAGE_RESPONSES,
     )
     async def get_track_artwork(
         track_id: str,
         request: Request,
         container: Any = Depends(get_container),
     ) -> Response:
     ```
     - SQLite-only lookup: `track = await container.track_repository.get_metadata_by_id(track_id)` (never LanceDB).
     - If `track is None` or `not (local_path := getattr(track, "local_path", None))` or `not str(local_path).strip()`: raise `404`.
     - If `(reader := getattr(container, "local_artwork_reader", None)) is None`: raise `404`.
     - Call `artwork = await reader.read_artwork(str(local_path))`; if `artwork is None`: raise `404`.
     - Common headers on both `200` and `304`:
       ```python
       headers = {
           "ETag": artwork.etag,
           "Cache-Control": "private, max-age=86400",
           "X-Content-Type-Options": "nosniff",
       }
       ```
     - If `_if_none_match_matches(request.headers.get("if-none-match"), artwork.etag)`: return `Response(status_code=304, headers=headers)`.
     - Else return `Response(content=artwork.data, media_type=artwork.media_type, headers=headers)`.

### 4.4 Frontend Layer

1. **OpenAPI sync:** Export a temporary `openapi.json` via `backend/scripts/export_openapi.py --output ../openapi.json`, regenerate `frontend/src/api/schema.d.ts` via `npm --prefix frontend run generate:api`, and delete the temporary `openapi.json` afterward (matching prior repo convention; `openapi.json` is not tracked in git).
2. **`frontend/src/components/ui.tsx`**:
   - Export helper matching Python's `urllib.parse.quote(track_id, safe="")` exactly (including `! ' ( ) *` uppercase percent-encoding so `localSrc !== primarySrc` deduplication never misfires):
     ```ts
     export function localTrackArtworkUrl(trackId: string): string {
       const encoded = encodeURIComponent(trackId).replace(
         /[!'()*]/g,
         (ch) => `%${ch.charCodeAt(0).toString(16).toUpperCase()}`,
       );
       return `/api/catalog/tracks/${encoded}/artwork`;
     }
     ```
   - Update `Artwork` prop type:
     ```ts
     track: Pick<Track, "artwork_url" | "title" | "artist" | "id"> & {
       has_local_file?: boolean;
     };
     ```
   - Build deduplicated candidate URL list:
     ```ts
     const primarySrc = track.artwork_url?.trim() || null;
     const localSrc =
       track.has_local_file && track.id ? localTrackArtworkUrl(track.id) : null;
     const candidates: string[] = [];
     if (primarySrc) candidates.push(primarySrc);
     if (localSrc && localSrc !== primarySrc) candidates.push(localSrc);
     ```
   - Track failed URLs scoped by `candidateKey = candidates.join("\n")` using render-time reset (no `useEffect`, so virtualized/recycled rows reset on the very same render with zero flash):
     ```ts
     const candidateKey = candidates.join("\n");
     const [failureState, setFailureState] = useState<{
       key: string;
       failed: readonly string[];
     }>({ key: candidateKey, failed: [] });
     const failed = failureState.key === candidateKey ? failureState.failed : [];
     const activeSrc = candidates.find((url) => !failed.includes(url)) ?? null;
     ```
   - On `<img>` `onError`: append `activeSrc` to `failed` for `candidateKey` (idempotent guard if already present).
   - When `activeSrc` is `null`, render the existing initials fallback `<div>`.
   - Call-site compatibility:
     - `TrackRow`, `DigSeedPanel`, `SeedCard`, `SetCrateDrawer`, `PlayerDock`, `MobileChrome`, `ArtistPreviewModal` all pass `Track` (which already carries `has_local_file: boolean`).
     - `Library.tsx` artists list passes `{ id: a.sample_track_id, title: a.sample_track_title, artist: a.artist, artwork_url: a.artwork_url }` (omitting `has_local_file`), which remains valid because `has_local_file?` is optional, and already receives synthesized `/api/catalog/tracks/{id}/artwork` from `artist_summary_payload()` for local-only artists.

---

## 5. Calls Made by Designer (Verify During Review)

1. **`max_edge = 300` JPEG (`quality=85, optimize=True`)** with small-JPEG passthrough (`<= 120 KB`, `<= 300px`, EXIF orientation `1`/`None`) — sharp on retina thumbnails (`40–112px`) while cutting 3.65 MB covers down ~100×.
2. **Explicit `"pillow>=10.0"` in `backend/pyproject.toml`** — already installed (`13.0.0`) via `torchvision`, zero download cost, while retaining graceful `ImportError` fallback.
3. **`14` unlinked older `.m4a` files in `G:\Music\DigDeeper`** left out of scope — existing `Import Local Folder` already links them when the user wants.
4. **In-memory `TTLCache` (512 entries, 1h TTL) + HTTP `Cache-Control: private, max-age=86400`** instead of a disk thumbnail cache — zero schema migration and zero stale disk cleanup bugs. Accepted trade-offs: (a) browsers may keep cached art up to 24h after on-disk tag edits (server cache itself invalidates immediately), (b) raw Pillow-absent fallback payloads `> 120 KB` bypass caching to keep RAM bounded, and (c) `rn = 1` artist fallback picks the newest local track and does not probe older local tracks if that file lacks art.
5. **Preserve `_lookup_artist_artwork()` return signature (`dict[str, str | None]`)** and add `_lookup_artist_local_artwork_fallback()` alongside it so `test_track_repository.py:3596` stays green unchanged.
6. **GET-only artwork endpoints** matching `get_track_audio` (`HEAD` returns `405` in FastAPI).

---

## 6. Verification Strategy

- **Domain:** Pure contract validation + `backend/tests/domain/test_domain_purity.py`.
- **Data:** `MutagenLocalArtworkReader` unit tests covering MP4, FLAC, Ogg, MP3/ID3, WAV/ID3, resizing, alpha compositing, passthrough, EXIF transpose, corrupt/SVG/oversized/bomb rejection, Pillow `ImportError` fallback, positive/negative cache + invalidation on file change/delete, missing/directory paths; `HybridTrackRepository` artist fallback lookup tests (`list_artists_summary`, `list_artists_summary_by_names`, `include_artwork=False`, zero `fetchone` calls).
- **Presentation API:** `track_payload` / `artist_summary_payload` tests, `GET /api/catalog/tracks/{id}/artwork` and `/api/tracks/{id}/artwork` (`200`, `304` exact/weak/list/`*`, `404` cases, headers, URL-encoded and raw IDs).
- **Frontend:** Vitest `artworkFallback.test.tsx` (remote OK, remote→local→initials, non-local→initials, local-URL no duplicate retry, null remote with `has_local_file`, row recycling reset, optional `has_local_file` shape).
- **Full Gate 4 + Gate 5:** `test_domain_purity.py`, `pytest -m "not browser"`, `ruff check src tests scripts`, `eslint`, `typecheck`, `vitest`, `vite build`, `pytest -m browser`, plus doc sync in `CODEBASE_CONTEXT.md`, `docs/features/dj-workflow-and-frontend.md`, and `docs/README.md`.
