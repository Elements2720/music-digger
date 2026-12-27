# Local Embedded Artwork — Independent Spec & Plan Audit

**Date:** 2026-12-28  
**Spec:** [2026-12-28-local-embedded-artwork-design.md](../specs/2026-12-28-local-embedded-artwork-design.md)  
**Plan:** [2026-12-28-local-embedded-artwork.md](../plans/2026-12-28-local-embedded-artwork.md)  
**Final Verdict:** **`VERDICT: APPROVED`** (after 2 independent `pro` audit rounds; 0 Critical, 0 Important remaining)

---

## Round 1 (`research` / `pro` — `e1428fd0-4668-4f27-b1c9-5db3e989d5f5`)

**Verdict:** `VERDICT: REVISE`

### Critical Findings (All Resolved)
- **C1 — Missing `response_class=Response` on `get_track_artwork`:** `app.py` sets `default_response_class=ORJSONResponse`, so omitting `response_class=Response` emits an untyped `application/json` schema on `200` and breaks `untyped_json_routes == []` in `test_api_routes.py:2410-2422`. Fixed by adding `response_class=Response` to both artwork routes and adding an OpenAPI `200.content` assertion in Task 4.
- **C2 — Nonexistent `mutagen.flac.FLACPictureError`:** Installed `mutagen 1.48.1` has `mutagen.flac.error` (not `FLACPictureError`). Fixed by catching `(mutagen.flac.error, ValueError, EOFError, struct.error, UnicodeDecodeError)`.
- **C3 — OpenAPI export command & untracked `openapi.json`:** `export_openapi.py` defaults `--output` to `None` (stdout) and `openapi.json` is not tracked in git. Fixed Task 5 to run `scripts/export_openapi.py --output ../openapi.json`, run `npm --prefix frontend run generate:api`, delete temporary `openapi.json`, and exclude it from `git add`.

### Important Findings (All Resolved)
- **I1 — Negative-caching `OSError` / Windows sharing locks:** Separated `OSError` (incl. `PermissionError` / `WinError 32`) so transient locks return `None` without inserting `_MISSING`.
- **I2 — Pillow `ImportError` fallback RAM bound:** Raw fallback payloads `> PASSTHROUGH_JPEG_MAX_BYTES` (`120_000`) are no longer cached (prevents `512 × 16 MiB` blowup).
- **I3 — Pillow validation & processing hardening:** Added `img.format in {"JPEG", "PNG", "WEBP"}`, `img.width > 0` / `img.height > 0`, `img.seek(0)` for animated WebP, separate `work = ImageOps.exif_transpose(img)` variable, explicit `Image.alpha_composite`, broad corrupt-EXIF exception guard, and preserved global `Image.MAX_IMAGE_PIXELS`.
- **I4 — `encodeURIComponent` vs Python `quote(..., safe="")` parity:** Added `[!'()*]` uppercase `%XX` escaping in `localTrackArtworkUrl()` so `localSrc !== primarySrc` deduplication holds verbatim.
- **I5 — Task 3 `updated_at DESC` test:** Updated to give the older track a lexicographically higher ID (`local:z_old`) and explicit distinct `updated_at` timestamps.

### Minor Improvements Incorporated
- M1 (case-sensitive `W/` stripping and sole `*` per RFC 9110), M2 (24h browser staleness trade-off documented), M3 (`rn = 1` artist fallback masking documented), M4 (`has_local` whitespace stripping parity in `schemas.py`), M5 (`dataclasses.replace(make_track(...), artwork_url=None)`), M6 (GET-only documented), M7 (`Container.close()` sets `local_artwork_reader = None`), M8 (Ogg case-insensitive fallback + `str | Sequence[str]`), M9 (`RUF022` alphabetical `__all__`).

---

## Round 2 (`research` / `pro` — `fa16b5a2-a992-46f3-92b5-fd66c5e31caa`)

**Verdict:** **`VERDICT: APPROVED`**

- Verified all **C1–C3**, **I1–I5**, and **M1–M9** fixes against `master @ 8baf791`, `mutagen 1.48.1`, `pillow 13.0.0`, `cachetools 8.0.5`, `ruff`, and Node JS parity checks.
- **0 Critical, 0 Important remaining.**
- 4 minor non-blocking test/wording notes were reported and folded into the Spec & Plan right after Round 2:
  1. Task 4 uses `SimpleNamespace` stubs for whitespace `artwork_url`/`local_path` tests (`Track.__post_init__` rejects whitespace via `optional_str()`).
  2. Task 3 gives `"Local Only DJ"` three distinct `title` values so `upsert_many` does not deduplicate them.
  3. Ogg `metadata_block_picture` checks `isinstance(val, str)` before `isinstance(val, Sequence)`.
  4. Spec clarifies "deterministic absence" applies to readable regular audio files lacking embedded artwork tags.
