# Local Embedded Artwork Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Serve lightweight, cached embedded cover art for local audio tracks (and local-only artists) via `GET /api/catalog/tracks/{track_id}/artwork`, with automatic single-shot browser fallback (`remote → local embedded → initials`) and zero DB schema migration.

**Architecture:** Add a stdlib-only `EmbeddedArtwork` dataclass and `ILocalArtworkReader` ABC in `domain/`, an optional `fallback_artwork_track_id` on `ArtistSummary`, a `MutagenLocalArtworkReader` in `data/` with bounded `TTLCache` and Pillow downscaling (`max_edge=300`), SQLite fallback track ID lookup in `TrackAnalyticsQueriesMixin`, API payload synthesis + `ETag`/`304`/`nosniff` streaming route in `presentation/api/`, and render-time-resetting remote→local→initials fallback in `Artwork` (`ui.tsx`).

**Tech Stack:** Python 3.11+, FastAPI, `mutagen>=1.47`, `pillow>=10.0` (already locked at `13.0.0`), `cachetools>=5.5`, SQLite, React 19, TypeScript 5.8, Vitest + Testing Library, `openapi-typescript`.

**Spec:** [2026-12-28-local-embedded-artwork-design.md](../specs/2026-12-28-local-embedded-artwork-design.md)

## Global Constraints

- Strict Clean Architecture: `backend/src/domain/` MUST import only the Python standard library (`tests/domain/test_domain_purity.py` must pass unmodified).
- `data/` MUST never construct `/api/...` HTTP URLs; `presentation/` MUST never import `mutagen`, `PIL`, or concrete `data/` classes directly.
- Zero SQLite schema migration and zero LanceDB reads on artwork requests (`get_metadata_by_id` only).
- Allowed artwork MIME types strictly limited to `frozenset({"image/jpeg", "image/png", "image/webp"})` validated by magic bytes; always emit `X-Content-Type-Options: nosniff`, `ETag`, and `Cache-Control: private, max-age=86400`.
- Default thumbnail ceiling `max_edge=300` (clamped `[64, 1200]`), `MAX_RAW_ARTWORK_BYTES = 16 * 1024 * 1024`, `MAX_IMAGE_PIXELS = 40_000_000`, `PASSTHROUGH_JPEG_MAX_BYTES = 120_000`, `DEFAULT_CACHE_MAXSIZE = 512`, `DEFAULT_CACHE_TTL_SECONDS = 3600.0`, `ALPHA_COMPOSITE_BG_RGB = (20, 20, 24)`.
- Preserve `TrackAnalyticsQueriesMixin._lookup_artist_artwork(artist_names) -> dict[str, str | None]` intact so existing test `test_track_repository.py:3596` remains green unchanged.
- Do not modify `backend/pyproject.toml` `[tool.uv.sources]` (`pytorch-cu124`) or Ruff `SIM118` ignore.
- On Windows worktrees: share main venv via `$env:UV_PROJECT_ENVIRONMENT = "g:\AI\Projects\muisc-digger\backend\.venv"` and `$env:PYTHONPATH = "<worktree>\backend\src"` (verify `presentation.api.app.__file__` resolves inside the worktree); run Vitest with cwd `<worktree>\frontend` or `npm --prefix frontend test -- <file>`.
- Keep `backend/src/domain/interfaces/__init__.py` `__all__` alphabetically sorted (`RUF022`).
- Binary FastAPI endpoints MUST pass `response_class=Response` (since `app.py` uses `default_response_class=ORJSONResponse`, omitting it breaks `untyped_json_routes == []` in `test_api_routes.py:2410-2422`).

## Review Focus

1. **Corrupt / spoofed / oversized embedded artwork (SVG, truncated JPEG, `> 16 MiB`, decompression bomb):** `MutagenLocalArtworkReader` must fail closed returning `None` (and route must return `404`), never `500` or serving non-image bytes — pinned in Task 2 (`test_rejects_svg_truncated_oversized_and_bomb_payloads`).
2. **Stale cache after audio file tags change or file is deleted on disk:** Cache key includes `(resolved_path, st_mtime_ns, st_size, max_edge)` and missing files return `None` without serving stale cached bytes — pinned in Task 2 (`test_cache_hits_negative_cache_and_invalidation_on_change_or_delete`).
3. **Existing `_lookup_artist_artwork` contract & artists with both remote and local tracks:** Artists with remote `artwork_url` must keep remote art (`fallback_artwork_track_id=None`), local-only artists must get latest local track ID, and `test_track_repository.py:3596` must pass without looping `fetchone` — pinned in Task 3 (`test_list_artists_summary_local_artwork_fallback`).
4. **`If-None-Match` RFC variations & URL-encoded track IDs (`local%3A...`):** Weak `W/"..."`, comma-separated ETag lists, and `*` must return `304` with empty body and identical cache headers; both `/api/catalog/tracks/{id}/artwork` and `/api/tracks/{id}/artwork` must handle encoded/raw colons — pinned in Task 4 (`test_get_track_artwork_caching_and_errors`).
5. **Duplicate 404 retry & recycled virtualized rows in `Artwork`:** When a local track's `artwork_url` is already `/api/catalog/tracks/{id}/artwork`, an `onError` must go straight to initials (no duplicate request); when `track` props change on a recycled row, failure state must reset on the same render — pinned in Task 5 (`artworkFallback.test.tsx`).

---

### Task 1: Domain Contracts (`EmbeddedArtwork`, `ILocalArtworkReader`, `ArtistSummary.fallback_artwork_track_id`)

**Files:**
- Modify: `backend/src/domain/interfaces/local_library.py`
- Modify: `backend/src/domain/interfaces/__init__.py`
- Modify: `backend/src/domain/entities/analytics.py`
- Create: `backend/tests/domain/test_local_artwork_contracts.py`

**Interfaces:**
- Consumes: `domain._validation.optional_str`
- Produces:
  - `ALLOWED_ARTWORK_MEDIA_TYPES: frozenset[str] = frozenset({"image/jpeg", "image/png", "image/webp"})`
  - `EmbeddedArtwork(data: bytes, media_type: str, etag: str)` (frozen dataclass with `slots=True`)
  - `ILocalArtworkReader(ABC)` with `async def read_artwork(self, file_path: Path | str, *, max_edge: int = 300) -> EmbeddedArtwork | None`
  - `ArtistSummary.fallback_artwork_track_id: str | None = None`

- [ ] **Step 1: Write the failing test**

Create `backend/tests/domain/test_local_artwork_contracts.py`:

```python
import pytest

from domain.entities.analytics import ArtistSummary
from domain.interfaces import (
    ALLOWED_ARTWORK_MEDIA_TYPES,
    EmbeddedArtwork,
    ILocalArtworkReader,
)


def test_embedded_artwork_validation_and_immutability() -> None:
    assert ALLOWED_ARTWORK_MEDIA_TYPES == frozenset(
        {"image/jpeg", "image/png", "image/webp"}
    )
    art = EmbeddedArtwork(data=b"\xff\xd8\xff\xe0", media_type="image/jpeg", etag='"abc123"')
    assert art.data == b"\xff\xd8\xff\xe0"
    assert art.media_type == "image/jpeg"
    assert art.etag == '"abc123"'

    with pytest.raises(TypeError, match="data"):
        EmbeddedArtwork(data="not-bytes", media_type="image/jpeg", etag='"a"')  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="data"):
        EmbeddedArtwork(data=b"", media_type="image/jpeg", etag='"a"')
    with pytest.raises(ValueError, match="media_type"):
        EmbeddedArtwork(data=b"abc", media_type="image/svg+xml", etag='"a"')
    with pytest.raises(TypeError, match="media_type"):
        EmbeddedArtwork(data=b"abc", media_type=123, etag='"a"')  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="etag"):
        EmbeddedArtwork(data=b"abc", media_type="image/png", etag="   ")
    with pytest.raises(TypeError, match="etag"):
        EmbeddedArtwork(data=b"abc", media_type="image/png", etag=123)  # type: ignore[arg-type]


def test_local_artwork_reader_is_abstract() -> None:
    with pytest.raises(TypeError):
        ILocalArtworkReader()  # type: ignore[abstract]


def test_artist_summary_fallback_artwork_track_id() -> None:
    default_summary = ArtistSummary("Local DJ", 2, 2, ("Techno",), ("local",))
    assert default_summary.fallback_artwork_track_id is None

    with_fallback = ArtistSummary(
        "Local DJ",
        2,
        2,
        ("Techno",),
        ("local",),
        fallback_artwork_track_id="local:abc123",
    )
    assert with_fallback.fallback_artwork_track_id == "local:abc123"

    with pytest.raises(ValueError, match="fallback_artwork_track_id"):
        ArtistSummary(
            "Local DJ",
            2,
            2,
            ("Techno",),
            ("local",),
            fallback_artwork_track_id="   ",
        )
```

- [ ] **Step 2: Run test to verify it fails**

Run:
```powershell
uv run --no-sync --directory backend pytest tests/domain/test_local_artwork_contracts.py -v
```
Expected: FAIL with `ImportError: cannot import name 'ALLOWED_ARTWORK_MEDIA_TYPES'`

- [ ] **Step 3: Implement domain contracts**

- In `backend/src/domain/interfaces/local_library.py`: define `ALLOWED_ARTWORK_MEDIA_TYPES`, frozen `EmbeddedArtwork` (validating `bytes`, non-empty, `str` in allowlist, non-empty stripped `etag`), and `ILocalArtworkReader(ABC)` with abstract `async def read_artwork(self, file_path: Path | str, *, max_edge: int = 300) -> EmbeddedArtwork | None`.
- In `backend/src/domain/interfaces/__init__.py`: import and export `ALLOWED_ARTWORK_MEDIA_TYPES`, `EmbeddedArtwork`, and `ILocalArtworkReader` in `__all__` in alphabetical order (`RUF022`).
- In `backend/src/domain/entities/analytics.py`: add trailing field `fallback_artwork_track_id: str | None = None` to `ArtistSummary` and validate via `optional_str(self.fallback_artwork_track_id, "fallback_artwork_track_id")` in `__post_init__`.

- [ ] **Step 4: Run contract tests and domain purity AST scan**

Run:
```powershell
uv run --no-sync --directory backend pytest tests/domain/test_local_artwork_contracts.py tests/domain/test_domain_purity.py tests/domain/test_track_entities.py -q
```
Expected: PASS (0 failures).

- [ ] **Step 5: Commit**

```bash
git add backend/src/domain/interfaces/local_library.py backend/src/domain/interfaces/__init__.py backend/src/domain/entities/analytics.py backend/tests/domain/test_local_artwork_contracts.py
git commit -m "feat(domain): add local artwork reader port and ArtistSummary fallback track id"
```

---

### Task 2: `MutagenLocalArtworkReader` & Explicit Pillow Dependency

**Files:**
- Modify: `backend/pyproject.toml` (add `"pillow>=10.0"` in alphabetical order under `[project.dependencies]`)
- Create: `backend/src/data/datasources/local/local_artwork_reader.py`
- Create: `backend/tests/data/test_local_artwork_reader.py`

**Interfaces:**
- Consumes: `domain.interfaces.local_library.{EmbeddedArtwork, ILocalArtworkReader}`, `mutagen`, `cachetools.TTLCache`, lazy `PIL.{Image, ImageOps}`
- Produces: `MutagenLocalArtworkReader(ILocalArtworkReader)` with constructor defaults:
  - `cache_maxsize: int = 512`
  - `cache_ttl_seconds: float = 3600.0`
  - `max_raw_bytes: int = 16 * 1024 * 1024`
  - `max_image_pixels: int = 40_000_000`
  and constants `DEFAULT_MAX_EDGE = 300`, `MIN_MAX_EDGE = 64`, `MAX_MAX_EDGE = 1200`, `PASSTHROUGH_JPEG_MAX_BYTES = 120_000`, `ALPHA_COMPOSITE_BG_RGB = (20, 20, 24)`.

- [ ] **Step 1: Write the failing test**

Create `backend/tests/data/test_local_artwork_reader.py` covering all formats, processing rules, security rejections, fallback, and cache lifecycle (use `PIL.Image` to generate real JPEG/PNG bytes and `mutagen` or monkeypatched `mutagen.File` fake containers for MP4/FLAC/Ogg/MP3/WAV):

- `test_extracts_mp4_covr_jpeg_and_passes_through_small_jpeg`: small `120x120` JPEG (`<= 120 KB`, no EXIF rotation) inside MP4 `covr` atom returns exact original bytes (`media_type="image/jpeg"`, quoted SHA-256 ETag matching `f'"{hashlib.sha256(art.data).hexdigest()[:16]}"'`).
- `test_prefers_front_cover_type_3_for_flac_and_id3_apic`: both FLAC `audio.pictures` and ID3 `APIC` (test both `getall("APIC")` and dict-like `APIC:` prefix fallback) containing a type `4` (back cover) first and type `3` (front cover) second return the type `3` image.
- `test_extracts_ogg_metadata_block_picture`: valid base64-encoded `mutagen.flac.Picture` in `metadata_block_picture` (case-insensitive key, both `list[str]` and bare `str` shapes) extracts front cover; invalid base64 or corrupt FLAC picture block skips cleanly and returns `None`.
- `test_downscales_oversized_rgba_png_and_composites_onto_dark_bg`: `800x600` RGBA PNG with transparent corner becomes JPEG with `max(size) == 300` (exact aspect `300x225`), pixel at transparent corner near `(20, 20, 24)`.
- `test_flattens_animated_webp_first_frame`: 2-frame animated WebP (`is_animated=True`) extracts frame 0 via `img.seek(0)` and returns valid JPEG with `max(size) <= 300`.
- `test_applies_exif_orientation_before_returning_jpeg`: JPEG with EXIF tag `274 = 6` (rotate 90 CW) sized `200x100` does NOT pass through verbatim and returns oriented `100x200` JPEG.
- `test_rejects_svg_truncated_oversized_and_bomb_payloads`:
  - `b"<svg xmlns='http://www.w3.org/2000/svg'></svg>"` → `None`
  - truncated JPEG header `b"\xff\xd8\xff\xe0\x00\x10JFIF"` → `None`
  - payload `> max_raw_bytes` → `None` (construct reader with small `max_raw_bytes=1024`)
  - image with `width * height > max_image_pixels` → `None` (construct reader with `max_image_pixels=100` and pass `20x20` PNG)
  - non-allowlisted format disguised or `img.format` not in `{"JPEG", "PNG", "WEBP"}` → `None`
  - missing file and directory path → `None`
- `test_pillow_import_error_falls_back_to_validated_raw_bytes`: monkeypatch `builtins.__import__` to raise `ImportError` for `PIL`; returns validated raw PNG bytes (`<= PASSTHROUGH_JPEG_MAX_BYTES`) with `media_type="image/png"`, skips caching raw fallback payloads `> PASSTHROUGH_JPEG_MAX_BYTES`, and still rejects SVG/non-image bytes (`None`).
- `test_cache_hits_negative_cache_and_invalidation_on_change_or_delete`:
  - Second read of same file with unchanged `(mtime_ns, size)` does NOT call `mutagen.File` again (verify call count == 1).
  - Negative miss (file without art) also caches (call count == 1 across 2 reads).
  - Transient `OSError` / `PermissionError` from `mutagen.File` returns `None` and is **NOT** negative-cached (subsequent call retries `mutagen.File` and succeeds).
  - Writing new content / bumping `mtime_ns` (via `os.utime` with `+2s` delta) triggers re-extraction (call count == 2) and new ETag.
  - Deleting file returns `None` immediately without returning cached artwork.
  - `max_edge` clamped (`10` → `64`, `5000` → `1200`).

- [ ] **Step 2: Run test to verify it fails**

Run:
```powershell
uv run --no-sync --directory backend pytest tests/data/test_local_artwork_reader.py -v
```
Expected: FAIL with `ModuleNotFoundError: No module named 'data.datasources.local.local_artwork_reader'`

- [ ] **Step 3: Declare `"pillow>=10.0"` and implement `MutagenLocalArtworkReader`**

- In `backend/pyproject.toml`: add `"pillow>=10.0",` under `[project.dependencies]` in alphabetical order (do not run `uv lock --upgrade` or alter `pytorch-cu124`).
- In `backend/src/data/datasources/local/local_artwork_reader.py`: implement `MutagenLocalArtworkReader` per Spec §4.2:
  - Lock `threading.Lock` strictly around `self._cache.get(key)` and `self._cache[key] = value`.
  - `_MISSING = object()` sentinel for negative cache entries.
  - Strict magic-byte MIME detection (`_detect_image_mime`).
  - Extractors for MP4 `covr`, FLAC `pictures`, Ogg `metadata_block_picture` (case-insensitive fallback scan, `isinstance(val, str)` checked before `isinstance(val, Sequence)`, catching `(mutagen.flac.error, ValueError, EOFError, struct.error, UnicodeDecodeError)` — never nonexistent `FLACPictureError`), and ID3 `APIC` (`getall("APIC")` or `APIC` prefix).
  - Catch `OSError` (including Windows sharing locks) separately and return `None` **without** inserting `_MISSING`; cache `_MISSING` only for deterministic absence / `(mutagen.MutagenError, ValueError, KeyError, struct.error, EOFError)` parse or validation failures.
  - Lazy Pillow import with graceful `ImportError` fallback (do not cache raw fallback bytes `> PASSTHROUGH_JPEG_MAX_BYTES`); verify `img.format in {"JPEG", "PNG", "WEBP"}`, `img.width > 0`, `img.height > 0`, and `img.width * img.height <= max_image_pixels` before `img.load()`; flatten animated WebP via `img.seek(0)`; assign `work = ImageOps.exif_transpose(img)` to a separate variable; explicit `Image.alpha_composite` onto `(*ALPHA_COMPOSITE_BG_RGB, 255)`; wrap all Pillow ops in `except (Image.DecompressionBombError, Image.UnidentifiedImageError, OSError, ValueError, SyntaxError, TypeError, KeyError, struct.error): return None`.
  - Strong quoted SHA-256 ETag: `f'"{hashlib.sha256(out_bytes).hexdigest()[:16]}"'`.
  - `asyncio.to_thread(self._read_sync, file_path, clamped_max_edge)`.

- [ ] **Step 4: Run tests to verify they pass**

Run:
```powershell
uv run --no-sync --directory backend pytest tests/data/test_local_artwork_reader.py -v
```
Expected: PASS (0 failures).

- [ ] **Step 5: Commit**

```bash
git add backend/pyproject.toml backend/src/data/datasources/local/local_artwork_reader.py backend/tests/data/test_local_artwork_reader.py
git commit -m "feat(data): add MutagenLocalArtworkReader with Pillow downscaling and TTLCache"
```

---

### Task 3: Artist Local Artwork Fallback Lookup (`track_analytics_queries.py`)

**Files:**
- Modify: `backend/src/data/repositories/track_analytics_queries.py:810-885`, `:1110-1130`, `:1220-1245`
- Modify: `backend/tests/data/test_track_repository.py` (append new test)

**Interfaces:**
- Consumes: `ArtistSummary.fallback_artwork_track_id` (Task 1)
- Produces:
  - Preserved `TrackAnalyticsQueriesMixin._lookup_artist_artwork(artist_names: Sequence[str]) -> dict[str, str | None]`
  - New `TrackAnalyticsQueriesMixin._lookup_artist_local_artwork_fallback(artist_names: Sequence[str]) -> dict[str, str]`
  - Updated `_row_to_artist_summary(..., fallback_artwork_track_id: str | None = None)`
  - Both `list_artists_summary` and `list_artists_summary_by_names` populate `fallback_artwork_track_id` for artists missing remote `artwork_url` when `include_artwork=True`.

- [ ] **Step 1: Write the failing test**

Append `test_list_artists_summary_local_artwork_fallback` to `backend/tests/data/test_track_repository.py` (using existing `SQLiteClient`, `LanceDBClient`, `HybridTrackRepository`, `_track`, `_axis_vector` helpers):
- Seed 3 artists:
  1. `"Remote DJ"`: track `itunes:r1` with `artwork_url="https://art.test/r1.jpg"` and `local_path="C:/music/r1.m4a"`.
  2. `"Local Only DJ"`: track `local:z_old` (`title="Old Cut"`, `artwork_url=None`, `local_path="C:/music/l1.flac"`, explicitly `UPDATE tracks SET updated_at = '2026-01-01 00:00:00'`) + newer track `local:a_new` (`title="New Cut"`, `artwork_url=None`, `local_path="C:/music/l2.m4a"`, explicitly `UPDATE tracks SET updated_at = '2026-12-01 00:00:00'`) + newest track `local:z_nolocal` (`title="No Local Cut"`, `artwork_url=None`, `local_path=None`, `updated_at = '2026-12-28 00:00:00'`). Use distinct `title` values so `upsert_many` does not deduplicate them by `(artist, title)`.
  3. `"Artless DJ"`: track `itunes:n1` (`artwork_url=None`, `local_path=None`).
- Assert via both `list_artists_summary(include_artwork=True)` and `list_artists_summary_by_names(["Remote DJ", "Local Only DJ", "Artless DJ"], include_artwork=True)`:
  - `"Remote DJ"`: `artwork_url == "https://art.test/r1.jpg"`, `fallback_artwork_track_id is None`.
  - `"Local Only DJ"`: `artwork_url is None`, `fallback_artwork_track_id == "local:a_new"` (proves `updated_at DESC` beats `id DESC` tie-breaker and ignores `local:z_nolocal` without `local_path`).
  - `"Artless DJ"`: `artwork_url is None`, `fallback_artwork_track_id is None`.
- Assert with `include_artwork=False`: `"Local Only DJ"` has both `artwork_url is None` and `fallback_artwork_track_id is None`.
- Assert `_lookup_artist_local_artwork_fallback` never calls `sqlite.fetchone`.

- [ ] **Step 2: Run test to verify it fails**

Run:
```powershell
uv run --no-sync --directory backend pytest tests/data/test_track_repository.py -k "test_list_artists_summary_local_artwork_fallback" -v
```
Expected: FAIL (`fallback_artwork_track_id` is `None` for `"Local Only DJ"` / missing `_lookup_artist_local_artwork_fallback`).

- [ ] **Step 3: Implement `_lookup_artist_local_artwork_fallback` and wire both summary methods**

- Keep `_lookup_artist_artwork()` unchanged.
- Add `_lookup_artist_local_artwork_fallback(self, artist_names: Sequence[str]) -> dict[str, str]` chunked in batches of `900`, querying `WHERE artist IN ({placeholders}) AND local_path IS NOT NULL AND TRIM(local_path) != ''` with `ROW_NUMBER() OVER (PARTITION BY artist ORDER BY updated_at DESC, id DESC)` (`rn = 1`).
- Add `fallback_artwork_track_id: str | None = None` keyword parameter to `_row_to_artist_summary` and pass it into `ArtistSummary(...)`.
- In `list_artists_summary` and `list_artists_summary_by_names`: when `include_artwork`, fetch `artworks = await self._lookup_artist_artwork(...)`, compute `missing_art = [name for name in names if not artworks.get(name)]`, and fetch `fallback_art = await self._lookup_artist_local_artwork_fallback(missing_art) if missing_art else {}`. Pass `fallback_artwork_track_id=None if artworks.get(name) else fallback_art.get(name)`.

- [ ] **Step 4: Run targeted repository tests (including existing `_lookup_artist_artwork` test)**

Run:
```powershell
uv run --no-sync --directory backend pytest tests/data/test_track_repository.py -k "artwork" -v
```
Expected: PASS (0 failures).

- [ ] **Step 5: Commit**

```bash
git add backend/src/data/repositories/track_analytics_queries.py backend/tests/data/test_track_repository.py
git commit -m "feat(data): resolve fallback local track id for artists missing remote artwork"
```

---

### Task 4: Container Wiring, API Payload Synthesis & `GET /api/catalog/tracks/{track_id}/artwork`

**Files:**
- Modify: `backend/src/container.py`
- Modify: `backend/src/presentation/api/schemas.py`
- Modify: `backend/src/presentation/api/routes/catalog.py`
- Modify: `backend/tests/presentation/api_fakes.py`
- Modify: `backend/tests/presentation/test_api_routes.py`

**Interfaces:**
- Consumes: `EmbeddedArtwork`, `ILocalArtworkReader` (Task 1), `MutagenLocalArtworkReader` (Task 2), `ArtistSummary.fallback_artwork_track_id` (Task 3)
- Produces:
  - `Container.local_artwork_reader: ILocalArtworkReader | None`
  - `local_track_artwork_url(track_id: str) -> str` in `schemas.py`
  - `track_payload()` & `artist_summary_payload()` emitting `/api/catalog/tracks/{quote(id, safe='')}/artwork` when remote `artwork_url` is blank/`None` and local track exists
  - `GET /api/catalog/tracks/{track_id}/artwork` and `GET /api/tracks/{track_id}/artwork`
  - `make_container(..., local_artwork_reader: Any | None = None)` in `api_fakes.py`

- [ ] **Step 1: Write the failing tests**

Add tests in `backend/tests/presentation/test_api_routes.py` (using a `FakeLocalArtworkReader` or `MutagenLocalArtworkReader` injected via `make_container(..., local_artwork_reader=...)`, and `dataclasses.replace(make_track(...), artwork_url=None)` since `make_track()` defaults `artwork_url`):
- `test_track_and_artist_payloads_synthesize_local_artwork_url`:
  - `track_payload` for track with `local_path="C:/m/a.flac"` and `artwork_url=None` (and a duck-typed `SimpleNamespace` stub with whitespace `artwork_url="   "`, since `Track.__post_init__` rejects whitespace via `optional_str()`) returns `artwork_url == "/api/catalog/tracks/local%3Aa/artwork"`.
  - `track_payload` for a duck-typed `SimpleNamespace` stub with whitespace `local_path="   "` and `artwork_url=None` treats `has_local_file=False` and keeps `artwork_url is None`.
  - `track_payload` for track with `local_path="C:/m/b.m4a"` and `artwork_url="https://cdn.test/b.jpg"` preserves `"https://cdn.test/b.jpg"`.
  - `track_payload` for track without `local_path` and `artwork_url=None` keeps `artwork_url is None`.
  - `artist_summary_payload` with `artwork_url=None` and `fallback_artwork_track_id="local:a"` returns `artwork_url == "/api/catalog/tracks/local%3Aa/artwork"`.
  - `artist_summary_payload` with `artwork_url="https://cdn.test/art.jpg"` and `fallback_artwork_track_id="local:a"` preserves `"https://cdn.test/art.jpg"`.
- `test_get_track_artwork_caching_and_errors`:
  - Local track via `GET /api/catalog/tracks/local%3A123/artwork` returns `200`, `content-type: image/jpeg`, exact body bytes, `etag == '"deadbeef01234567"'`, `cache-control == "private, max-age=86400"`, `x-content-type-options == "nosniff"`.
  - Compat alias `GET /api/tracks/local:123/artwork` returns `200` with identical headers.
  - `If-None-Match` with exact `'"deadbeef01234567"'`, weak `'W/"deadbeef01234567"'`, list `'"other", W/"deadbeef01234567"'`, and sole `'*'` each return `304`, empty body `b""`, and matching `etag`/`cache-control`/`x-content-type-options`.
  - Lowercase `'w/"deadbeef01234567"'` and mismatched `If-None-Match: '"other"'` return `200` with body (case-sensitive RFC 9110 `W/`).
  - Nonexistent track → `404`; track with `local_path=None` → `404`; reader returning `None` → `404`; `container.local_artwork_reader = None` → `404`.
  - Verify endpoint calls `track_repository.get_metadata_by_id` (not `get_by_id` / LanceDB).
  - Verify `app.openapi()["paths"]["/api/catalog/tracks/{track_id}/artwork"]["get"]["responses"]["200"]["content"]` includes `"image/jpeg"` and omits `"application/json"`.

- [ ] **Step 2: Run tests to verify they fail**

Run:
```powershell
uv run --no-sync --directory backend pytest tests/presentation/test_api_routes.py -k "artwork" -v
```
Expected: FAIL (`local_artwork_reader` kwarg unexpected / route returns `404`).

- [ ] **Step 3: Wire container, payload serializers, route, and fake container**

- `backend/src/container.py`: import `MutagenLocalArtworkReader` and `ILocalArtworkReader`; initialize `self.local_artwork_reader: ILocalArtworkReader | None = None` in `__init__`, assign `self.local_artwork_reader = MutagenLocalArtworkReader()` in `start()`, and clear `self.local_artwork_reader = None` in `close()`.
- `backend/src/presentation/api/schemas.py`:
  - Add `local_track_artwork_url(track_id: str) -> str`.
  - In `track_payload()`: normalize `raw_local = getattr(track, "local_path", None); has_local = isinstance(raw_local, str) and bool(raw_local.strip())`; use `raw_art` if non-blank string, else `local_track_artwork_url(track.id)` when `has_local`, else `None`.
  - In `artist_summary_payload()`: use `summary.artwork_url` if non-blank string, else `local_track_artwork_url(fallback_id)` when `fallback_artwork_track_id` is non-blank string, else `None`.
- `backend/src/presentation/api/routes/catalog.py`:
  - Import `Response` from `fastapi.responses`.
  - Add `_ARTWORK_IMAGE_RESPONSES` and `_if_none_match_matches(header_value: str | None, etag: str) -> bool` (sole `*`, comma-separated tags, case-sensitive `W/` stripping).
  - Add `GET /catalog/tracks/{track_id}/artwork` and `GET /tracks/{track_id}/artwork` **with `response_class=Response`** calling `get_metadata_by_id(track_id)` and `reader.read_artwork(str(local_path))`, returning `Response` (`200` or `304`) with `ETag`, `Cache-Control: private, max-age=86400`, `X-Content-Type-Options: nosniff`.
- `backend/tests/presentation/api_fakes.py`: add optional `local_artwork_reader: Any | None = None` parameter to `make_container` and expose it on `ns`.

- [ ] **Step 4: Run API route tests**

Run:
```powershell
uv run --no-sync --directory backend pytest tests/presentation/test_api_routes.py -v
```
Expected: PASS (0 failures).

- [ ] **Step 5: Commit**

```bash
git add backend/src/container.py backend/src/presentation/api/schemas.py backend/src/presentation/api/routes/catalog.py backend/tests/presentation/api_fakes.py backend/tests/presentation/test_api_routes.py
git commit -m "feat(api): add local embedded artwork endpoint with ETag caching and payload fallbacks"
```

---

### Task 5: OpenAPI Schema Sync & Frontend `Artwork` Fallback

**Files:**
- Modify: `frontend/src/api/schema.d.ts` (via temporary `openapi.json`, deleted after generation)
- Modify: `frontend/src/components/ui.tsx:165-205`
- Create: `frontend/tests/artworkFallback.test.tsx`

**Interfaces:**
- Consumes: `GET /api/catalog/tracks/{track_id}/artwork` (Task 4)
- Produces:
  - Exported `localTrackArtworkUrl(trackId: string): string` in `frontend/src/components/ui.tsx` (matching Python `quote(track_id, safe="")`, escaping `[!'()*]` to uppercase `%XX`)
  - `Artwork` accepting `track: Pick<Track, "artwork_url" | "title" | "artist" | "id"> & { has_local_file?: boolean }`

- [ ] **Step 1: Regenerate TypeScript schema from a temporary OpenAPI export**

Run:
```powershell
uv run --no-sync --directory backend python scripts/export_openapi.py --output ../openapi.json
npm --prefix frontend run generate:api
Remove-Item openapi.json
```
Expected: `frontend/src/api/schema.d.ts` includes `/api/catalog/tracks/{track_id}/artwork` and `/api/tracks/{track_id}/artwork`, and temporary `openapi.json` is deleted.

- [ ] **Step 2: Write the failing frontend test**

Create `frontend/tests/artworkFallback.test.tsx` using `@testing-library/react`:
- `renders remote artwork URL normally`
- `falls back once from failed remote artwork to local artwork endpoint, then to initials` (`has_local_file: true`, `id: "local:abc 1"` → `/api/catalog/tracks/local%3Aabc%201/artwork`, second `fireEvent.error` renders initials `"AK"` and removes `<img>`)
- `matches Python quote(safe="") escaping for ! ' ( ) * so duplicate guard holds` (`id: "local:a!b'c(d)*e"`, `artwork_url: "/api/catalog/tracks/local%3Aa%21b%27c%28d%29%2Ae/artwork"`, `has_local_file: true` → single `fireEvent.error` renders initials immediately)
- `falls directly to initials when non-local track remote artwork fails` (`has_local_file: false`)
- `does not retry duplicate local artwork URL when artwork_url already points to local endpoint` (`artwork_url: "/api/catalog/tracks/local%3Aabc/artwork"`, `has_local_file: true` → single `fireEvent.error` renders initials immediately)
- `uses local artwork endpoint immediately when artwork_url is null and has_local_file is true`
- `resets failure state synchronously when track prop changes on a recycled row` (fail track A to initials, `rerender` with track B → track B's `<img>` renders immediately)
- `supports Library artist partial shape omitting has_local_file`

- [ ] **Step 3: Run Vitest to verify it fails**

Run (from `<worktree>` root):
```powershell
npm --prefix frontend test -- tests/artworkFallback.test.tsx
```
Expected: FAIL (`localTrackArtworkUrl` not exported / remote error jumps straight to initials instead of local fallback).

- [ ] **Step 4: Update `Artwork` and export `localTrackArtworkUrl` in `frontend/src/components/ui.tsx`**

Implement per Spec §4.4:
- Export `localTrackArtworkUrl(trackId: string): string` escaping `[!'()*]` to uppercase `%XX` for parity with Python `quote(track_id, safe="")`.
- Accept optional `has_local_file?: boolean` on `Artwork`'s `track` prop.
- Build deduplicated candidate list (`primarySrc`, then `localSrc` only if `has_local_file && track.id && localSrc !== primarySrc`).
- Scope failure state by `candidateKey = candidates.join("\n")` with render-time reset (zero `useEffect`).
- Append failed URL idempotently on `onError`; render initials when no untried candidate remains.

- [ ] **Step 5: Run Vitest to verify it passes**

Run:
```powershell
npm --prefix frontend test -- tests/artworkFallback.test.tsx
```
Expected: PASS (all 8 test cases pass).

- [ ] **Step 6: Commit**

```bash
git add frontend/src/api/schema.d.ts frontend/src/components/ui.tsx frontend/tests/artworkFallback.test.tsx
git commit -m "feat(frontend): fall back from failed remote artwork to local embedded endpoint"
```

---

### Task 6: Documentation Sync (Gate 5) & Full Gate 4 Verification

**Files:**
- Modify: `CODEBASE_CONTEXT.md` (document `EmbeddedArtwork`, `ILocalArtworkReader`, `MutagenLocalArtworkReader`, `ArtistSummary.fallback_artwork_track_id`, `GET /api/catalog/tracks/{track_id}/artwork`, `Artwork` fallback)
- Modify: `docs/features/dj-workflow-and-frontend.md` (document local embedded artwork serving, Pillow downscaling, caching, and browser fallback)
- Modify: `docs/README.md` (add `Implemented` row for `Local Embedded Artwork` and update verified test counts)
- Modify: `docs/superpowers/plans/2026-12-28-local-embedded-artwork.md` (check off completed steps)

- [ ] **Step 1: Update documentation files (Gate 5)**
- [ ] **Step 2: Run full Gate 4 verification suite**

Run:
```powershell
uv run --no-sync --directory backend pytest tests/domain/test_domain_purity.py -q
uv run --no-sync --directory backend pytest -m "not browser" -q
uv run --no-sync --directory backend ruff check src tests scripts
npm --prefix frontend run lint
npm --prefix frontend run typecheck
npm --prefix frontend test
npm --prefix frontend run build
uv run --no-sync --directory backend pytest -m browser -q
```
Expected: Every command exits `0` with zero errors/failures.

- [ ] **Step 3: Commit docs and verify clean worktree**

```bash
git add CODEBASE_CONTEXT.md docs/features/dj-workflow-and-frontend.md docs/README.md docs/superpowers/plans/2026-12-28-local-embedded-artwork.md
git commit -m "docs: sync local embedded artwork docs and check off plan"
git status -s
```
Expected: empty `git status -s`.
