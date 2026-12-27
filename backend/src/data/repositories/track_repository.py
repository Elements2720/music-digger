"""Hybrid track repository: SQLite metadata plus LanceDB vectors."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import math
import re
import sqlite3
import time
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from cachetools import TTLCache

from domain.audio_sampling import VALID_EMBED_SOURCES, EmbedSource
from domain.entities.analytics import (
    CatalogAnalytics,
    GenreStat,
    StyleStat,
)
from domain.entities.dj_set import TrackMatch
from domain.entities.search import SearchFilter
from domain.entities.track import Track
from domain.genres import (
    track_passes_backlog_gate,
)
from domain.interfaces.repositories import (
    IBlacklistRepository,
    ITrackRepository,
    MaestTrackEmbedding,
    MuqTrackEmbedding,
    TrackFeatureRepairResult,
)
from domain.similarity_math import DomainMeans
from domain.taste_hygiene import (
    MAX_SEEDS_PER_LIKED_ARTIST,
    LikedArtistSeedCandidate,
    build_hygienic_artist_seed_weights,
    cap_liked_artist_seed_tracks,
    compute_representative_artist_score,
    is_non_core_taste_variant,
)
from domain.value_objects.audio_features import BPM, CamelotKey, EmbeddingVector

from ..datasources.local.lancedb_client import (
    RERANK_MAX_CANDIDATES,
    LanceDBClient,
)
from ..datasources.local.sqlite_client import SQLiteClient
from ..mappers.track_mapper import row_to_track, track_to_row, track_to_vector_row
from ..ml.taste_engine import SklearnTasteEngine, TasteProfile
from ..normalization import (
    normalize_artist_key,
    normalize_text,
    normalize_track_key,
)
from .track_analytics_queries import TrackAnalyticsQueriesMixin

LOGGER = logging.getLogger(__name__)
_MAX_INLINE_HEARD_IDS = 256
_HAS_LOCAL_SQL = "(source = 'local' OR (local_path IS NOT NULL AND TRIM(local_path) != ''))"
_STYLE_TAGS_JSON_EACH_SQL = (
    "json_each("
    "CASE WHEN json_valid(tracks.style_tags) "
    "THEN CASE WHEN json_type(tracks.style_tags) = 'array' "
    "THEN tracks.style_tags ELSE '[]' END "
    "ELSE '[]' END"
    ") je"
)
_NOT_BLACKLISTED_SQL = (
    "NOT EXISTS ("
    "SELECT 1 FROM blacklist AS bl "
    "WHERE (bl.kind = 'artist' AND bl.normalized_key = "
    "substr(tracks.normalized_key, 1, instr(tracks.normalized_key, '|') - 1)) "
    "OR (bl.kind = 'track' AND bl.normalized_key = tracks.normalized_key)"
    ")"
)


def _monotonic_timer() -> float:
    return time.monotonic()


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _prefer_embed_source(
    current: EmbedSource | None,
    incoming: EmbedSource | None,
) -> EmbedSource | None:
    if current == "local_core" or incoming == "local_core":
        return "local_core"
    if current == "local_segment" or incoming == "local_segment":
        return "local_segment"
    return incoming if incoming is not None else current


@dataclass(slots=True)
class _StagedVectorItem:
    resolved_track: Track
    final_row: dict[str, Any]
    staged_row: dict[str, Any]
    upsert_sql: str
    was_muq_embedded: bool
    other_models_embedded: bool
    prior_meta: dict[str, Any] | None

_UPSERT_SQL = """
INSERT INTO tracks (
    id, itunes_track_id, title, artist, normalized_key, album, genre,
    duration_sec, release_year, preview_url, artwork_url, store_url, bpm,
    camelot_key, is_embedded, is_heard, source, external_id, isrc, local_path,
    embed_source, muq_mulan_embedded, muq_embed_source
)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(id) DO UPDATE SET
    itunes_track_id = excluded.itunes_track_id,
    title = excluded.title,
    artist = excluded.artist,
    normalized_key = excluded.normalized_key,
    album = excluded.album,
    genre = excluded.genre,
    duration_sec = excluded.duration_sec,
    release_year = excluded.release_year,
    preview_url = excluded.preview_url,
    artwork_url = excluded.artwork_url,
    store_url = excluded.store_url,
    bpm = COALESCE(excluded.bpm, NULLIF(tracks.bpm, '')),
    camelot_key = COALESCE(excluded.camelot_key, NULLIF(TRIM(tracks.camelot_key), '')),
    is_embedded = MAX(tracks.is_embedded, excluded.is_embedded),
    embed_source = CASE WHEN tracks.embed_source = 'local_core' AND excluded.embed_source = 'preview' THEN 'local_core' ELSE COALESCE(excluded.embed_source, tracks.embed_source) END,
    muq_mulan_embedded = MAX(tracks.muq_mulan_embedded, excluded.muq_mulan_embedded),
    muq_embed_source = CASE WHEN tracks.muq_embed_source = 'local_core' AND excluded.muq_embed_source = 'preview' THEN 'local_core' ELSE COALESCE(excluded.muq_embed_source, tracks.muq_embed_source) END,
    is_heard = MAX(tracks.is_heard, excluded.is_heard),
    source = excluded.source,
    external_id = excluded.external_id,
    isrc = excluded.isrc,
    local_path = COALESCE(excluded.local_path, tracks.local_path),
    updated_at = CURRENT_TIMESTAMP
"""

_LOCAL_UPSERT_SQL = """
INSERT INTO tracks (
    id, itunes_track_id, title, artist, normalized_key, album, genre,
    duration_sec, release_year, preview_url, artwork_url, store_url, bpm,
    camelot_key, is_embedded, is_heard, source, external_id, isrc, local_path,
    embed_source, muq_mulan_embedded, muq_embed_source
)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(id) DO UPDATE SET
    local_path   = COALESCE(excluded.local_path, tracks.local_path),
    duration_sec = COALESCE(excluded.duration_sec, tracks.duration_sec),
    album        = COALESCE(tracks.album, excluded.album),
    genre        = COALESCE(tracks.genre, excluded.genre),
    release_year = COALESCE(tracks.release_year, excluded.release_year),
    bpm          = COALESCE(excluded.bpm, NULLIF(tracks.bpm, '')),
    camelot_key  = COALESCE(excluded.camelot_key, NULLIF(TRIM(tracks.camelot_key), '')),
    is_embedded  = MAX(tracks.is_embedded, excluded.is_embedded),
    embed_source = CASE WHEN tracks.embed_source = 'local_core' AND excluded.embed_source = 'preview' THEN 'local_core' ELSE COALESCE(excluded.embed_source, tracks.embed_source) END,
    muq_mulan_embedded = MAX(tracks.muq_mulan_embedded, excluded.muq_mulan_embedded),
    muq_embed_source = CASE WHEN tracks.muq_embed_source = 'local_core' AND excluded.muq_embed_source = 'preview' THEN 'local_core' ELSE COALESCE(excluded.muq_embed_source, tracks.muq_embed_source) END,
    is_heard     = MAX(tracks.is_heard, excluded.is_heard),
    updated_at   = CURRENT_TIMESTAMP
"""


class HybridTrackRepository(TrackAnalyticsQueriesMixin, ITrackRepository):
    """Coordinate relational metadata with the disk-backed vector index."""

    LOGGER = logging.getLogger(__name__)

    def __init__(
        self,
        sqlite: SQLiteClient,
        muq_mulan_vectors: LanceDBClient | None = None,
        blacklist: IBlacklistRepository | None = None,
        maest_vectors: LanceDBClient | None = None,
        maest_taste_min_coverage: float = 0.90,
        *,
        muq_large_vectors: LanceDBClient | None = None,
        muq_domain_center_min_samples: int = 16,
    ) -> None:
        if (
            not math.isfinite(maest_taste_min_coverage)
            or not (0.0 <= maest_taste_min_coverage <= 1.0)
        ):
            raise ValueError("maest_taste_min_coverage must be in [0.0, 1.0]")
        if (
            isinstance(muq_domain_center_min_samples, bool)
            or not isinstance(muq_domain_center_min_samples, int)
            or muq_domain_center_min_samples < 1
        ):
            raise ValueError("muq_domain_center_min_samples must be an int >= 1")
        self._sqlite = sqlite
        self._vectors = muq_mulan_vectors
        self._blacklist = blacklist
        self._maest_vectors = maest_vectors
        self._muq_large_vectors = muq_large_vectors
        self._maest_taste_min_coverage = float(maest_taste_min_coverage)
        self._muq_domain_center_min_samples = muq_domain_center_min_samples
        self._taste_engine = SklearnTasteEngine()
        self._taste_scores_cache: TTLCache[
            tuple[str, str, frozenset[str], frozenset[str], float],
            tuple[dict[str, float], int],
        ] = TTLCache(maxsize=64, ttl=300.0, timer=_monotonic_timer)
        self._taste_scores_with_counts_cache: TTLCache[
            tuple[str, str, frozenset[str], frozenset[str], float],
            tuple[dict[str, tuple[float, int]], int],
        ] = TTLCache(maxsize=64, ttl=300.0, timer=_monotonic_timer)
        self._taste_profile_cache: TTLCache[
            tuple[str, str, frozenset[str], frozenset[str], float, float, float, str],
            TasteProfile,
        ] = TTLCache(maxsize=64, ttl=300.0, timer=_monotonic_timer)
        self._track_taste_ranking_cache: TTLCache[
            tuple[Any, ...],
            tuple[tuple[str, float], ...],
        ] = TTLCache(maxsize=16, ttl=120.0, timer=_monotonic_timer)
        self._analytics_cache: TTLCache[str, CatalogAnalytics] = TTLCache(
            maxsize=4, ttl=300.0, timer=_monotonic_timer
        )
        self._genres_cache: TTLCache[str, tuple[GenreStat, ...]] = TTLCache(
            maxsize=4, ttl=300.0, timer=_monotonic_timer
        )
        self._styles_cache: TTLCache[str, tuple[StyleStat, ...]] = TTLCache(
            maxsize=4, ttl=300.0, timer=_monotonic_timer
        )
        self._cache_epoch: int = 0
        self._vector_epoch: int = 0
        self._muq_mulan_domain_means_cache: tuple[int, DomainMeans | None] | None = None
        self._muq_large_domain_means_cache: tuple[int, DomainMeans | None] | None = None
        self._seen_catalog_revision: int = -1
        self._seen_liked_tracks_revision: int = -1

    def _bump_vector_epoch(self) -> None:
        self._vector_epoch += 1
        self._muq_mulan_domain_means_cache = None
        self._muq_large_domain_means_cache = None

    def _invalidate_taste_cache(self) -> None:
        self._cache_epoch += 1
        self._taste_scores_cache.clear()
        self._taste_scores_with_counts_cache.clear()
        self._taste_profile_cache.clear()
        self._track_taste_ranking_cache.clear()
        self._analytics_cache.clear()
        self._genres_cache.clear()
        self._styles_cache.clear()

    def invalidate_liked_tracks_cache(self) -> None:
        self._invalidate_taste_cache()
        self._seen_liked_tracks_revision = -1

    def invalidate_all_caches(self) -> None:
        self._invalidate_taste_cache()
        self._bump_vector_epoch()
        self._seen_catalog_revision = -1
        self._seen_liked_tracks_revision = -1

    async def _sync_catalog_revision(self) -> None:
        try:
            rows = await self._sqlite.fetchall(
                "SELECT scope, revision FROM cache_revisions "
                "WHERE scope IN ('catalog', 'liked_tracks')"
            )
            revs = {str(r["scope"]): int(r["revision"]) for r in rows}
            cat_rev = revs.get("catalog", 0)
            liked_rev = revs.get("liked_tracks", 0)
        except sqlite3.OperationalError as exc:
            LOGGER.debug("Skipping catalog revision read: %s", exc)
            return
        cat_changed = cat_rev != self._seen_catalog_revision
        liked_changed = liked_rev != self._seen_liked_tracks_revision
        if cat_changed or liked_changed:
            self._invalidate_taste_cache()
            if cat_changed:
                self._bump_vector_epoch()
                for store in (
                    self._vectors,
                    self._muq_large_vectors,
                    self._maest_vectors,
                ):
                    if store is not None:
                        refresh_fn = getattr(store, "refresh", None)
                        if callable(refresh_fn):
                            await refresh_fn()
            self._seen_catalog_revision = cat_rev
            self._seen_liked_tracks_revision = liked_rev

    async def _adopt_or_bump_catalog_revision(
        self, *, prev_rev: int | None = None
    ) -> None:
        try:
            row = await self._sqlite.fetchone(
                "SELECT revision FROM cache_revisions WHERE scope = 'catalog'"
            )
            current = int(row["revision"]) if row is not None else 0
            if prev_rev is None or current <= prev_rev:
                await self._sqlite.execute(
                    """
                    INSERT INTO cache_revisions(scope, revision) VALUES ('catalog', 1)
                    ON CONFLICT(scope) DO UPDATE SET
                        revision = revision + 1,
                        updated_at = CURRENT_TIMESTAMP
                    """
                )
                row = await self._sqlite.fetchone(
                    "SELECT revision FROM cache_revisions WHERE scope = 'catalog'"
                )
                current = int(row["revision"]) if row is not None else 0
            self._seen_catalog_revision = current
        except sqlite3.OperationalError as exc:
            LOGGER.debug("Skipping catalog revision bump: %s", exc)

    async def _bump_catalog_revision(self) -> None:
        await self._adopt_or_bump_catalog_revision(
            prev_rev=self._seen_catalog_revision
        )

    async def resolve_active_taste_model(self) -> Literal["maest", "muq_mulan"]:
        """Return ``'maest'`` only when wired and embedded coverage meets threshold."""
        if self._maest_vectors is None:
            return "muq_mulan"
        row = await self._sqlite.fetchone(
            """
            SELECT
                COUNT(*) AS embedded_total,
                SUM(CASE WHEN maest_embedded = 1 THEN 1 ELSE 0 END) AS both_count
            FROM tracks
            WHERE is_embedded = 1
            """
        )
        if row is None:
            return "muq_mulan"
        embedded_total = int(row["embedded_total"] or 0)
        if embedded_total <= 0:
            return "muq_mulan"
        both_count = int(row["both_count"] or 0)
        if (both_count / embedded_total) >= self._maest_taste_min_coverage:
            return "maest"
        return "muq_mulan"

    async def _resolve_taste_backend(
        self,
    ) -> tuple[Literal["maest", "muq_mulan"], LanceDBClient | None]:
        engine = await self.resolve_active_taste_model()
        if engine == "maest" and self._maest_vectors is not None:
            return ("maest", self._maest_vectors)
        return ("muq_mulan", self._vectors)

    async def ensure_vector_index(self, *, wait: bool = False) -> bool:
        results: list[bool] = []
        for store in (self._vectors, self._muq_large_vectors, self._maest_vectors):
            if store is not None:
                results.append(await store.ensure_index_up_to_date(wait=wait))
        return any(results)

    async def _filter_blacklisted(self, tracks: Sequence[Track]) -> Sequence[Track]:
        if self._blacklist is None:
            return tracks
        blocked_artists = await self._blacklist.get_blocked_artist_keys()
        blocked_tracks = await self._blacklist.get_blocked_track_keys()
        if not blocked_artists and not blocked_tracks:
            return tracks
        return tuple(
            track
            for track in tracks
            if normalize_artist_key(track.artist) not in blocked_artists
            and normalize_track_key(track.artist, track.title) not in blocked_tracks
        )

    async def _rollback_vector_write(
        self,
        fresh_ids: Sequence[str],
        prior_rows: Sequence[dict[str, Any]],
        *,
        vec_store: LanceDBClient | None = None,
    ) -> None:
        target = vec_store if vec_store is not None else self._vectors
        if target is None:
            return
        errors: list[tuple[str, BaseException]] = []
        if fresh_ids:
            try:
                await target.delete_ids(fresh_ids)
            except BaseException as exc:
                self.LOGGER.warning(
                    "Compensating LanceDB delete_ids failed during rollback",
                    exc_info=True,
                )
                errors.append(("delete_ids", exc))
        if prior_rows:
            try:
                await target.upsert_many(prior_rows)
            except BaseException as exc:
                self.LOGGER.warning(
                    "Compensating LanceDB prior vector restore failed during rollback",
                    exc_info=True,
                )
                errors.append(("restore_prior", exc))
        if errors:
            details = "; ".join(f"{step}: {err}" for step, err in errors)
            raise RuntimeError(
                f"Incomplete LanceDB rollback ({details})"
            ) from errors[0][1]

    async def _await_rollback(
        self,
        fresh_ids: Sequence[str],
        prior_rows: Sequence[dict[str, Any]],
        cause: BaseException,
        *,
        vec_store: LanceDBClient | None = None,
    ) -> None:
        rollback_task = asyncio.create_task(
            self._rollback_vector_write(fresh_ids, prior_rows, vec_store=vec_store)
        )
        cancelled_while_rolling_back = False
        while not rollback_task.done():
            try:
                await asyncio.shield(rollback_task)
            except asyncio.CancelledError:
                cancelled_while_rolling_back = True
        rb_exc = (
            asyncio.CancelledError()
            if rollback_task.cancelled()
            else rollback_task.exception()
        )
        if rb_exc is not None:
            raise rb_exc from cause
        if cancelled_while_rolling_back and not isinstance(cause, asyncio.CancelledError):
            raise asyncio.CancelledError() from cause
        raise cause

    async def _are_fresh_tracks_committed(self, fresh_ids: Sequence[str]) -> bool:
        if not fresh_ids:
            return False
        committed = 0
        unique_ids = list(dict.fromkeys(fresh_ids))
        for start in range(0, len(unique_ids), 500):
            chunk = unique_ids[start : start + 500]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"SELECT id FROM tracks WHERE id IN ({placeholders}) AND muq_mulan_embedded = 1",
                tuple(chunk),
            )
            committed += len(rows)
        return committed == len(unique_ids)

    async def _shield_vector_upsert(
        self,
        rows: list[dict[str, Any]],
        *,
        vec_store: LanceDBClient | None = None,
    ) -> int:
        target = vec_store if vec_store is not None else self._vectors
        if target is None:
            raise RuntimeError("MuQ-MuLan vector store is not configured")
        upsert_task = asyncio.create_task(target.upsert_many(rows))
        try:
            return await asyncio.shield(upsert_task)
        except asyncio.CancelledError:
            while not upsert_task.done():
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.shield(upsert_task)
            if not upsert_task.cancelled():
                with contextlib.suppress(Exception):
                    upsert_task.exception()
            raise

    async def _commit_vectors_atomically(
        self,
        vector_entries: Sequence[tuple[Track, dict[str, Any], dict[str, Any] | None]],
    ) -> None:
        if self._vectors is None:
            raise RuntimeError("MuQ-MuLan vector store is not configured")
        include_embed_source = bool(
            getattr(self._vectors, "include_embed_source", False)
        )
        fresh_ids = [
            t.id for t, _, prior_row in vector_entries if prior_row is None
        ]
        prior_rows = [
            prior_row for _, _, prior_row in vector_entries if prior_row is not None
        ]

        try:
            await self._shield_vector_upsert(
                [
                    track_to_vector_row(
                        t,
                        include_embed_source=include_embed_source,
                        default_embed_source=(
                            "local_core" if t.local_path else "preview"
                        ),
                    )
                    for t, _, _ in vector_entries
                ]
            )
        except BaseException as write_exc:
            await self._await_rollback(fresh_ids, prior_rows, write_exc)

        tx_outcome: dict[str, bool] = {"committed": False}
        tx_kwargs: dict[str, Any] = {}
        try:
            # Support mocked SQLite clients whose test double defines transaction() without outcome.
            import inspect

            if "outcome" in inspect.signature(self._sqlite.transaction).parameters:
                tx_kwargs["outcome"] = tx_outcome
        except (TypeError, ValueError):
            pass

        try:
            async with self._sqlite.transaction(**tx_kwargs) as connection:
                for entry_track, final_row, _ in vector_entries:
                    default_src = (
                        ("local_core" if entry_track.local_path else "preview")
                        if include_embed_source
                        else None
                    )
                    emb_src = (
                        final_row.get("embed_source")
                        or final_row.get("muq_embed_source")
                        or default_src
                    )
                    muq_src = (
                        final_row.get("muq_embed_source")
                        or final_row.get("embed_source")
                        or default_src
                    )
                    await connection.execute(
                        """
                        UPDATE tracks
                        SET is_embedded = 1,
                            muq_mulan_embedded = 1,
                            muq_embed_source = CASE WHEN muq_embed_source = 'local_core' AND ? = 'preview' THEN 'local_core' ELSE COALESCE(?, muq_embed_source) END,
                            embed_source = CASE WHEN embed_source = 'local_core' AND ? = 'preview' THEN 'local_core' ELSE COALESCE(?, embed_source) END,
                            bpm = COALESCE(?, NULLIF(bpm, '')),
                            camelot_key = COALESCE(?, NULLIF(TRIM(camelot_key), '')),
                            genre = ?,
                            index_failures = 0,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = ?
                        """,
                        (
                            muq_src,
                            muq_src,
                            emb_src,
                            emb_src,
                            final_row["bpm"],
                            final_row["camelot_key"],
                            final_row["genre"],
                            entry_track.id,
                        ),
                    )
        except BaseException as tx_exc:
            has_outcome_param = "outcome" in tx_kwargs
            sqlite_committed = bool(tx_outcome["committed"])
            if (
                not has_outcome_param
                and not sqlite_committed
                and isinstance(tx_exc, asyncio.CancelledError)
                and fresh_ids
            ):
                try:
                    check_task = asyncio.create_task(
                        self._are_fresh_tracks_committed(fresh_ids)
                    )
                    while not check_task.done():
                        with contextlib.suppress(asyncio.CancelledError):
                            await asyncio.shield(check_task)
                    if check_task.exception() is None:
                        sqlite_committed = bool(check_task.result())
                except Exception:
                    sqlite_committed = False
            if sqlite_committed:
                raise
            await self._await_rollback(fresh_ids, prior_rows, tx_exc)

    async def upsert_many(self, tracks: Sequence[Track]) -> int:
        if not tracks:
            return 0

        tracks = await self._filter_blacklisted(tracks)
        if not tracks:
            return 0

        await self._sync_catalog_revision()
        prev_rev = self._seen_catalog_revision

        committed_ids: set[str] = set()
        pending_vectors: dict[str, _StagedVectorItem] = {}
        vector_entries: list[tuple[Track, dict[str, Any], dict[str, Any] | None]] = []

        async with self._sqlite.transaction() as connection:
            for track in tracks:
                row = track_to_row(track)
                existing = await self._find_existing(connection, row)
                existing_id = existing[0] if existing is not None else None
                owned_by_itunes = existing[1] if existing is not None else False
                use_local_sql = track.source == "local" and owned_by_itunes
                upsert_sql = _LOCAL_UPSERT_SQL if use_local_sql else _UPSERT_SQL
                canon_id = existing_id if existing_id is not None else str(row["id"])
                if existing_id is not None and existing_id != row["id"]:
                    row["id"] = existing_id
                    resolved_track = replace(track, id=existing_id)
                else:
                    resolved_track = track

                committed_ids.add(canon_id)

                if resolved_track.embedding is None:
                    await connection.execute(upsert_sql, self._upsert_parameters(row))
                    continue

                final_row = dict(row)
                if canon_id in pending_vectors:
                    prev_item = pending_vectors[canon_id]
                    was_muq_embedded = prev_item.was_muq_embedded
                    other_models_embedded = prev_item.other_models_embedded
                    prior_meta = prev_item.prior_meta
                    staged_row = dict(row)
                    staged_row["is_embedded"] = (
                        1 if (was_muq_embedded or other_models_embedded) else 0
                    )
                    staged_row["muq_mulan_embedded"] = 1 if was_muq_embedded else 0
                    staged_row["embed_source"] = (
                        prior_meta["embed_source"]
                        if (was_muq_embedded or other_models_embedded)
                        and prior_meta is not None
                        else None
                    )
                    staged_row["muq_embed_source"] = (
                        prior_meta["muq_embed_source"]
                        if was_muq_embedded and prior_meta is not None
                        else None
                    )
                    if prior_meta is not None:
                        staged_row["bpm"] = prior_meta["bpm"]
                        staged_row["camelot_key"] = prior_meta["camelot_key"]
                        staged_row["genre"] = prior_meta["genre"]
                    preserved_bpm = self._validate_lancedb_bpm(
                        prev_item.final_row.get("bpm")
                    )
                    if final_row["bpm"] is None and preserved_bpm is not None:
                        final_row["bpm"] = preserved_bpm
                        resolved_track = replace(resolved_track, bpm=BPM(preserved_bpm))
                    preserved_key = self._validate_lancedb_key(
                        prev_item.final_row.get("camelot_key")
                    )
                    if final_row["camelot_key"] is None and preserved_key is not None:
                        final_row["camelot_key"] = preserved_key
                        resolved_track = replace(
                            resolved_track, key=CamelotKey(preserved_key)
                        )
                    if use_local_sql and prev_item.final_row.get("genre") is not None:
                        final_row["genre"] = prev_item.final_row["genre"]
                        resolved_track = replace(
                            resolved_track, genre=final_row["genre"]
                        )
                    prev_embed_source = prev_item.final_row.get("embed_source")
                    if (
                        final_row.get("embed_source") is None
                        and prev_embed_source is not None
                    ):
                        final_row["embed_source"] = prev_embed_source
                        resolved_track = replace(
                            resolved_track, embed_source=prev_embed_source
                        )
                    prev_muq_source = prev_item.final_row.get("muq_embed_source")
                    if (
                        final_row.get("muq_embed_source") is None
                        and prev_muq_source is not None
                    ):
                        final_row["muq_embed_source"] = prev_muq_source
                        resolved_track = replace(
                            resolved_track, muq_embed_source=prev_muq_source
                        )
                    elif prev_muq_source == "local_core":
                        final_row["muq_embed_source"] = "local_core"
                        resolved_track = replace(
                            resolved_track, muq_embed_source="local_core"
                        )
                else:
                    async with connection.execute(
                        "SELECT is_embedded, maest_embedded, muq_mulan_embedded, muq_large_embedded, "
                        "bpm, camelot_key, genre, embed_source, muq_embed_source FROM tracks WHERE id = ?",
                        (canon_id,),
                    ) as cursor:
                        existing_row = await cursor.fetchone()
                    was_muq_embedded = (
                        bool(existing_row["muq_mulan_embedded"])
                        if existing_row is not None
                        else False
                    )
                    other_models_embedded = (
                        bool(existing_row["maest_embedded"])
                        or bool(existing_row["muq_large_embedded"])
                        if existing_row is not None
                        else False
                    )
                    prior_meta = None
                    staged_row = dict(row)
                    staged_row["is_embedded"] = (
                        1 if (was_muq_embedded or other_models_embedded) else 0
                    )
                    staged_row["muq_mulan_embedded"] = 1 if was_muq_embedded else 0
                    staged_row["embed_source"] = (
                        existing_row["embed_source"]
                        if (was_muq_embedded or other_models_embedded)
                        and existing_row is not None
                        else None
                    )
                    staged_row["muq_embed_source"] = (
                        existing_row["muq_embed_source"]
                        if was_muq_embedded and existing_row is not None
                        else None
                    )
                    if (was_muq_embedded or other_models_embedded) and existing_row is not None:
                        prior_meta = {
                            "bpm": existing_row["bpm"],
                            "camelot_key": existing_row["camelot_key"],
                            "genre": existing_row["genre"],
                            "embed_source": existing_row["embed_source"],
                            "muq_embed_source": existing_row["muq_embed_source"],
                        }
                        staged_row["bpm"] = existing_row["bpm"]
                        staged_row["camelot_key"] = existing_row["camelot_key"]
                        staged_row["genre"] = existing_row["genre"]
                    if existing_row is not None:
                        preserved_bpm = self._validate_lancedb_bpm(existing_row["bpm"])
                        if final_row["bpm"] is None and preserved_bpm is not None:
                            final_row["bpm"] = preserved_bpm
                            resolved_track = replace(
                                resolved_track, bpm=BPM(preserved_bpm)
                            )
                        preserved_key = self._validate_lancedb_key(
                            existing_row["camelot_key"]
                        )
                        if (
                            final_row["camelot_key"] is None
                            and preserved_key is not None
                        ):
                            final_row["camelot_key"] = preserved_key
                            resolved_track = replace(
                                resolved_track, key=CamelotKey(preserved_key)
                            )
                        if use_local_sql and existing_row["genre"] not in (None, ""):
                            final_row["genre"] = existing_row["genre"]
                            resolved_track = replace(
                                resolved_track, genre=existing_row["genre"]
                            )

                await connection.execute(
                    upsert_sql, self._upsert_parameters(staged_row)
                )
                pending_vectors[canon_id] = _StagedVectorItem(
                    resolved_track=resolved_track,
                    final_row=final_row,
                    staged_row=staged_row,
                    upsert_sql=upsert_sql,
                    was_muq_embedded=was_muq_embedded,
                    other_models_embedded=other_models_embedded,
                    prior_meta=prior_meta,
                )

            if pending_vectors:
                if self._vectors is None:
                    raise RuntimeError("MuQ-MuLan vector store is not configured")
                include_embed_source = bool(
                    getattr(self._vectors, "include_embed_source", False)
                )
                was_muq_ids = [
                    cid for cid, item in pending_vectors.items() if item.was_muq_embedded
                ]
                prior_vectors = (
                    await self._vectors.get_vectors(was_muq_ids)
                    if was_muq_ids
                    else {}
                )
                for cid, item in pending_vectors.items():
                    if item.was_muq_embedded and cid in prior_vectors:
                        assert item.prior_meta is not None
                        prior_row: dict[str, Any] = {
                            "id": cid,
                            "bpm": item.prior_meta["bpm"],
                            "camelot_key": item.prior_meta["camelot_key"],
                            "genre": item.prior_meta["genre"],
                            "vector": list(prior_vectors[cid]),
                        }
                        if include_embed_source:
                            prior_row["embed_source"] = (
                                item.prior_meta["muq_embed_source"]
                                or item.prior_meta["embed_source"]
                                or (
                                    "local_core"
                                    if item.resolved_track.local_path
                                    else "preview"
                                )
                            )
                        vector_entries.append(
                            (item.resolved_track, item.final_row, prior_row)
                        )
                    else:
                        if item.was_muq_embedded:
                            self.LOGGER.warning(
                                "Track %s had muq_mulan_embedded=1 in SQLite but vector is missing from LanceDB; self-healing as fresh vector write",
                                cid,
                            )
                            await connection.execute(
                                """
                                UPDATE tracks
                                SET muq_mulan_embedded = 0,
                                    muq_embed_source = CASE WHEN muq_large_embedded = 1 THEN muq_embed_source ELSE NULL END,
                                    is_embedded = CASE WHEN maest_embedded = 1 OR muq_large_embedded = 1 THEN 1 ELSE 0 END,
                                    embed_source = CASE WHEN maest_embedded = 1 OR muq_large_embedded = 1 THEN embed_source ELSE NULL END
                                WHERE id = ?
                                """,
                                (cid,),
                            )
                        vector_entries.append(
                            (item.resolved_track, item.final_row, None)
                        )

        if vector_entries:
            await self._commit_vectors_atomically(vector_entries)
            self._bump_vector_epoch()

        self._invalidate_taste_cache()
        await self._adopt_or_bump_catalog_revision(prev_rev=prev_rev)
        return len(committed_ids)

    async def get_by_id(self, track_id: str) -> Track | None:
        row = await self._sqlite.fetchone(
            "SELECT * FROM tracks WHERE id = ?",
            (track_id,),
        )
        if row is None:
            return None
        track = row_to_track(row)
        if row["muq_mulan_embedded"] and self._vectors is not None:
            await self._sync_catalog_revision()
            vector = await self._vectors.get_vector(track_id)
            if vector is not None:
                track = track.with_embedding(EmbeddingVector(values=vector))
        return track

    async def get_metadata_by_id(self, track_id: str) -> Track | None:
        """Return SQLite track metadata only without vector loads or revision sync."""
        row = await self._sqlite.fetchone(
            "SELECT * FROM tracks WHERE id = ?",
            (track_id,),
        )
        return row_to_track(row) if row is not None else None

    async def _adopt_metadata_revision(
        self,
        before: int | None,
        after: int | None,
        changed: int,
    ) -> None:
        if (
            changed > 0
            and before is not None
            and after is not None
            and self._seen_catalog_revision == before
            and after == before + changed
        ):
            self._seen_catalog_revision = after

    async def set_local_path(self, track_id: str, local_path: str) -> None:
        """Persist ``local_path`` via SQLite-only update without touching LanceDB."""
        cleaned_id = track_id.strip()
        if not cleaned_id:
            raise ValueError("track_id must be a non-empty string")
        cleaned_path = local_path.strip()
        if not cleaned_path:
            raise ValueError("local_path must be a non-empty string")
        before: int | None = None
        after: int | None = None
        changed = 0
        async with self._sqlite.transaction() as connection:
            before = await self._catalog_revision_on(connection)
            cursor = await connection.execute(
                """
                UPDATE tracks
                SET local_path = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (cleaned_path, cleaned_id),
            )
            changed = int(cursor.rowcount or 0)
            after = await self._catalog_revision_on(connection)
        await self._adopt_metadata_revision(before, after, changed)
        # Invalidate local taste cache without bumping _vector_epoch or calling vectors.refresh().
        self._invalidate_taste_cache()

    async def clear_local_path(self, track_id: str) -> bool:
        """Clear a stale ``local_path`` for a non-local track, returning True if updated."""
        cleaned_id = track_id.strip()
        if not cleaned_id:
            return False
        before: int | None = None
        after: int | None = None
        changed = 0
        async with self._sqlite.transaction() as connection:
            before = await self._catalog_revision_on(connection)
            cursor = await connection.execute(
                """
                UPDATE tracks
                SET local_path = NULL, updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND source != 'local' AND local_path IS NOT NULL
                """,
                (cleaned_id,),
            )
            changed = int(cursor.rowcount or 0)
            after = await self._catalog_revision_on(connection)
        await self._adopt_metadata_revision(before, after, changed)
        if changed > 0:
            self._invalidate_taste_cache()
        return changed > 0

    async def get_by_external_id(self, source: str, external_id: str) -> Track | None:
        row = await self._sqlite.fetchone(
            """
            SELECT * FROM tracks
            WHERE (source = ? AND external_id = ?)
               OR (source = 'itunes' AND itunes_track_id = ?)
            LIMIT 1
            """,
            (source, external_id, external_id),
        )
        return row_to_track(row) if row is not None else None

    async def get_many(self, track_ids: Sequence[str]) -> Sequence[Track]:
        if not track_ids:
            return ()
        unique_ids = list(dict.fromkeys(tid for tid in track_ids if tid))
        by_id: dict[str, Track] = {}
        for start in range(0, len(unique_ids), 900):
            chunk = unique_ids[start : start + 900]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"SELECT * FROM tracks WHERE id IN ({placeholders})",
                tuple(chunk),
            )
            for row in rows:
                by_id[str(row["id"])] = row_to_track(row)
        return tuple(by_id[track_id] for track_id in track_ids if track_id in by_id)

    async def resolve_canonical_ids(self, tracks: Sequence[Track]) -> tuple[str, ...]:
        """Resolve persisted canonical track IDs for ``tracks`` matching id, normalized_key, or itunes_track_id."""
        if not tracks:
            return ()
        wanted_ids = list(dict.fromkeys(t.id for t in tracks if t.id))
        wanted_norms = list(
            dict.fromkeys(normalize_track_key(t.artist, t.title) for t in tracks)
        )
        wanted_itunes = list(
            dict.fromkeys(
                str(t.external_id)
                for t in tracks
                if t.source == "itunes" and t.external_id
            )
        )

        by_id: dict[str, str] = {}
        for start in range(0, len(wanted_ids), 900):
            chunk = wanted_ids[start : start + 900]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"SELECT id FROM tracks WHERE id IN ({placeholders})",
                tuple(chunk),
            )
            for r in rows:
                tid = str(r["id"])
                by_id[tid] = tid

        by_norm: dict[str, str] = {}
        for start in range(0, len(wanted_norms), 900):
            chunk = wanted_norms[start : start + 900]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"SELECT id, normalized_key FROM tracks WHERE normalized_key IN ({placeholders})",
                tuple(chunk),
            )
            for r in rows:
                by_norm[str(r["normalized_key"])] = str(r["id"])

        by_itunes: dict[str, str] = {}
        for start in range(0, len(wanted_itunes), 900):
            chunk = wanted_itunes[start : start + 900]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"SELECT id, itunes_track_id FROM tracks WHERE itunes_track_id IN ({placeholders})",
                tuple(chunk),
            )
            for r in rows:
                if r["itunes_track_id"] is not None:
                    by_itunes[str(r["itunes_track_id"])] = str(r["id"])

        resolved: list[str] = []
        for track in tracks:
            if track.id and track.id in by_id:
                resolved.append(by_id[track.id])
                continue
            nk = normalize_track_key(track.artist, track.title)
            if nk in by_norm:
                resolved.append(by_norm[nk])
                continue
            if (
                track.source == "itunes"
                and track.external_id
                and str(track.external_id) in by_itunes
            ):
                resolved.append(by_itunes[str(track.external_id)])
                continue
            if track.id:
                resolved.append(track.id)
        return tuple(dict.fromkeys(resolved))

    async def _query_scoped_index_candidates(
        self,
        *,
        limit: int = 500,
        max_failures: int = 3,
        reindex: bool = False,
        local_upgrade_only: bool = False,
        maest_backfill_only: bool = False,
        muq_backfill_only: bool = False,
        artists: Sequence[str] = (),
        liked_only: bool = False,
        prioritize_liked: bool = False,
        liked_artist_keys: frozenset[str] = frozenset(),
        min_year: int | None = None,
        allowed_genres: Sequence[str] | None = None,
        electronic_only: bool = False,
        allow_missing_genre: bool = True,
    ) -> list[tuple[str, str, bool]]:
        """Return ``[(track_id, artist_display, is_liked)]`` for scoped index candidates."""
        if limit < 0:
            raise ValueError("limit must not be negative")
        wanted_artist_keys = frozenset(
            k for k in (normalize_artist_key(a) for a in artists if a and a.strip()) if k
        )
        if len(artists) > 0 and not wanted_artist_keys:
            return []
        liked_norm = frozenset(
            k
            for k in (
                normalize_artist_key(k) for k in liked_artist_keys if k and k.strip()
            )
            if k
        )
        if liked_only and not liked_norm:
            return []

        clauses: list[str] = []
        params: list[Any] = []
        if local_upgrade_only:
            clauses.extend(
                (
                    "local_path IS NOT NULL",
                    "TRIM(local_path) != ''",
                )
            )
            if not reindex:
                clauses.append(
                    "(muq_mulan_embedded = 0 OR muq_large_embedded = 0 "
                    "OR maest_embedded = 0 OR muq_embed_source IS NULL "
                    "OR muq_embed_source != 'local_core')"
                )
            clauses.extend(
                (
                    "index_failures < ?",
                    _NOT_BLACKLISTED_SQL,
                )
            )
        elif maest_backfill_only:
            clauses.extend(
                (
                    "maest_embedded = 0",
                    "((preview_url IS NOT NULL AND TRIM(preview_url) != '') "
                    "OR (local_path IS NOT NULL AND TRIM(local_path) != ''))",
                    "index_failures < ?",
                    _NOT_BLACKLISTED_SQL,
                )
            )
        elif muq_backfill_only:
            clauses.extend(
                (
                    "(muq_mulan_embedded = 0 OR muq_large_embedded = 0)",
                    "((preview_url IS NOT NULL AND TRIM(preview_url) != '') "
                    "OR (local_path IS NOT NULL AND TRIM(local_path) != ''))",
                    "index_failures < ?",
                    _NOT_BLACKLISTED_SQL,
                )
            )
        elif reindex:
            clauses.extend(
                (
                    "((preview_url IS NOT NULL AND TRIM(preview_url) != '') "
                    "OR (local_path IS NOT NULL AND TRIM(local_path) != ''))",
                    "index_failures < ?",
                    _NOT_BLACKLISTED_SQL,
                )
            )
        else:
            clauses.extend(
                (
                    "is_embedded = 0",
                    "source != 'local'",
                    "(local_path IS NULL OR TRIM(local_path) = '')",
                    "preview_url IS NOT NULL",
                    "TRIM(preview_url) != ''",
                    "index_failures < ?",
                    _NOT_BLACKLISTED_SQL,
                )
            )
        params.append(max_failures)

        artist_expr = "substr(tracks.normalized_key, 1, instr(tracks.normalized_key, '|') - 1)"
        if wanted_artist_keys and len(wanted_artist_keys) <= 900:
            sorted_wanted = sorted(wanted_artist_keys)
            placeholders = ", ".join("?" for _ in sorted_wanted)
            clauses.append(f"{artist_expr} IN ({placeholders})")
            params.extend(sorted_wanted)
        if liked_only and len(liked_norm) <= 900:
            sorted_liked = sorted(liked_norm)
            placeholders = ", ".join("?" for _ in sorted_liked)
            clauses.append(f"{artist_expr} IN ({placeholders})")
            params.extend(sorted_liked)

        rows = await self._sqlite.fetchall(
            f"""
            SELECT id, artist, normalized_key, genre, release_year
            FROM tracks
            WHERE {' AND '.join(clauses)}
            ORDER BY created_at, id
            """,
            tuple(params),
        )

        has_gate = bool(
            min_year is not None
            or allowed_genres
            or electronic_only
            or not allow_missing_genre
        )
        genres_tuple = tuple(allowed_genres) if allowed_genres else ()
        blocked_artists, blocked_tracks = await self._blocked_keys()

        liked_items: list[tuple[str, str, bool]] = []
        other_items: list[tuple[str, str, bool]] = []
        for r in rows:
            tid = str(r["id"])
            artist_display = str(r["artist"])
            artist_key = normalize_artist_key(artist_display)
            if artist_key in blocked_artists:
                continue
            if blocked_tracks and str(r["normalized_key"]) in blocked_tracks:
                continue
            if wanted_artist_keys and artist_key not in wanted_artist_keys:
                continue
            is_liked = artist_key in liked_norm
            if liked_only and not is_liked:
                continue
            if has_gate and not track_passes_backlog_gate(
                r["genre"],
                r["release_year"],
                min_year=min_year,
                allowed_genres=genres_tuple,
                electronic_only=electronic_only,
                allow_missing_genre=allow_missing_genre,
            ):
                continue
            entry = (tid, artist_display, is_liked)
            if prioritize_liked and is_liked:
                liked_items.append(entry)
            else:
                other_items.append(entry)

        merged = [*liked_items, *other_items]
        if limit > 0:
            merged = merged[:limit]
        return merged

    async def resolve_local_only_index_ids(
        self, max_failures: int = 3
    ) -> Sequence[str]:
        """Return local-only (no preview URL) track IDs eligible for indexing."""
        rows = await self._sqlite.fetchall(
            f"""
            SELECT id FROM tracks
            WHERE (preview_url IS NULL OR TRIM(preview_url) = '')
              AND local_path IS NOT NULL
              AND TRIM(local_path) != ''
              AND index_failures < ?
              AND {_NOT_BLACKLISTED_SQL}
            ORDER BY created_at, id
            """,
            (max_failures,),
        )
        return tuple(str(row["id"]) for row in rows)

    async def get_index_failure_counts(
        self, track_ids: Sequence[str]
    ) -> dict[str, int]:
        """Return ``{track_id: index_failures}`` for tracks in ``track_ids``."""
        unique_ids = list(dict.fromkeys(tid for tid in track_ids if tid))
        if not unique_ids:
            return {}
        counts: dict[str, int] = {}
        for start in range(0, len(unique_ids), 900):
            chunk = unique_ids[start : start + 900]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"SELECT id, index_failures FROM tracks WHERE id IN ({placeholders})",
                tuple(chunk),
            )
            for row in rows:
                counts[str(row["id"])] = int(row["index_failures"] or 0)
        return counts

    async def resolve_index_candidate_ids(
        self,
        *,
        limit: int = 500,
        max_failures: int = 3,
        reindex: bool = False,
        local_upgrade_only: bool = False,
        artists: Sequence[str] = (),
        liked_only: bool = False,
        prioritize_liked: bool = False,
        liked_artist_keys: frozenset[str] = frozenset(),
        min_year: int | None = None,
        allowed_genres: Sequence[str] | None = None,
        electronic_only: bool = False,
        allow_missing_genre: bool = True,
    ) -> tuple[str, ...]:
        """Resolve scoped/liked-prioritized candidate track IDs for indexing in SQL."""
        entries = await self._query_scoped_index_candidates(
            limit=limit,
            max_failures=max_failures,
            reindex=reindex,
            local_upgrade_only=local_upgrade_only,
            artists=artists,
            liked_only=liked_only,
            prioritize_liked=prioritize_liked,
            liked_artist_keys=liked_artist_keys,
            min_year=min_year,
            allowed_genres=allowed_genres,
            electronic_only=electronic_only,
            allow_missing_genre=allow_missing_genre,
        )
        return tuple(dict.fromkeys(tid for tid, _, _ in entries))

    async def _find_similar_in_store(
        self,
        vec_store: LanceDBClient,
        embedding: EmbeddingVector,
        search_filter: SearchFilter,
    ) -> Sequence[TrackMatch]:
        await self._sync_catalog_revision()
        heard_ids = (
            await self.get_heard_ids() if search_filter.exclude_heard else frozenset()
        )
        where = self._vector_where(search_filter, heard_ids)
        needs_post_filter = bool(
            search_filter.min_year is not None
            or search_filter.max_year is not None
            or search_filter.genres
            or search_filter.style_filter is not None
            or search_filter.exclude_heard
            or search_filter.has_local is not None
            or search_filter.source_filter is not None
        )
        vector_limit = (
            min(RERANK_MAX_CANDIDATES, max(search_filter.limit * 8, 200))
            if needs_post_filter
            else search_filter.limit
        )
        if search_filter.exclude_heard and len(heard_ids) > _MAX_INLINE_HEARD_IDS:
            vector_limit = min(
                RERANK_MAX_CANDIDATES,
                max(vector_limit, search_filter.limit + len(heard_ids)),
            )
        vector_matches = await vec_store.search(
            embedding.values,
            limit=vector_limit,
            where=where,
        )
        tracks = await self.get_many([match.track_id for match in vector_matches])
        by_id = {track.id: track for track in tracks}
        matches: list[TrackMatch] = []
        for vector_match in vector_matches:
            track = by_id.get(vector_match.track_id)
            if track is None:
                continue
            if not search_filter.matches(track, heard_ids):
                continue
            matches.append(
                TrackMatch(
                    track=track,
                    similarity_score=vector_match.similarity,
                )
            )
            if len(matches) >= search_filter.limit:
                break
        return tuple(matches)

    async def find_similar(
        self,
        embedding: EmbeddingVector,
        search_filter: SearchFilter,
    ) -> Sequence[TrackMatch]:
        if self._vectors is None:
            return ()
        return await self._find_similar_in_store(
            self._vectors, embedding, search_filter
        )

    async def find_similar_muq_mulan(
        self,
        embedding: EmbeddingVector,
        search_filter: SearchFilter,
    ) -> Sequence[TrackMatch]:
        if self._vectors is None:
            return ()
        return await self._find_similar_in_store(
            self._vectors, embedding, search_filter
        )

    async def find_similar_muq_large(
        self,
        embedding: EmbeddingVector,
        search_filter: SearchFilter,
    ) -> Sequence[TrackMatch]:
        if self._muq_large_vectors is None:
            return ()
        return await self._find_similar_in_store(
            self._muq_large_vectors, embedding, search_filter
        )

    async def find_similar_maest(
        self,
        embedding: EmbeddingVector,
        search_filter: SearchFilter,
    ) -> Sequence[TrackMatch]:
        if self._maest_vectors is None:
            return ()
        return await self._find_similar_in_store(
            self._maest_vectors, embedding, search_filter
        )

    async def get_muq_pending_ids(
        self,
        limit: int = 500,
        max_failures: int = 3,
        local_first: bool = True,
        exclude_local_path: bool = False,
    ) -> tuple[str, ...]:
        if limit <= 0:
            return ()
        clauses = [
            "(muq_mulan_embedded = 0 OR muq_large_embedded = 0)",
            "index_failures < ?",
            _NOT_BLACKLISTED_SQL,
        ]
        if exclude_local_path:
            clauses.extend(
                (
                    "source != 'local'",
                    "(local_path IS NULL OR TRIM(local_path) = '')",
                    "preview_url IS NOT NULL",
                    "TRIM(preview_url) != ''",
                )
            )
            order_by = "created_at, id"
        else:
            clauses.append(
                "((preview_url IS NOT NULL AND TRIM(preview_url) != '') "
                "OR (local_path IS NOT NULL AND TRIM(local_path) != ''))"
            )
            order_by = (
                f"CASE WHEN {_HAS_LOCAL_SQL} THEN 0 ELSE 1 END, created_at, id"
                if local_first
                else "created_at, id"
            )
        rows = await self._sqlite.fetchall(
            f"""
            SELECT id FROM tracks
            WHERE {' AND '.join(clauses)}
            ORDER BY {order_by}
            LIMIT ?
            """,
            (max_failures, limit),
        )
        return tuple(str(r["id"]) for r in rows)

    async def count_muq_pending(
        self,
        max_failures: int = 3,
        exclude_local_path: bool = False,
    ) -> int:
        clauses = [
            "(muq_mulan_embedded = 0 OR muq_large_embedded = 0)",
            "index_failures < ?",
            _NOT_BLACKLISTED_SQL,
        ]
        if exclude_local_path:
            clauses.extend(
                (
                    "source != 'local'",
                    "(local_path IS NULL OR TRIM(local_path) = '')",
                    "preview_url IS NOT NULL",
                    "TRIM(preview_url) != ''",
                )
            )
        else:
            clauses.append(
                "((preview_url IS NOT NULL AND TRIM(preview_url) != '') "
                "OR (local_path IS NOT NULL AND TRIM(local_path) != ''))"
            )
        row = await self._sqlite.fetchone(
            f"SELECT COUNT(*) AS total FROM tracks WHERE {' AND '.join(clauses)}",
            (max_failures,),
        )
        return int(row["total"]) if row is not None else 0

    async def count_muq_mulan_embedded(self) -> int:
        row = await self._sqlite.fetchone(
            "SELECT COUNT(*) AS total FROM tracks WHERE muq_mulan_embedded = 1"
        )
        return int(row["total"]) if row is not None else 0

    async def count_muq_large_embedded(self) -> int:
        row = await self._sqlite.fetchone(
            "SELECT COUNT(*) AS total FROM tracks WHERE muq_large_embedded = 1"
        )
        return int(row["total"]) if row is not None else 0

    async def count_muq_any_embedded(self) -> int:
        row = await self._sqlite.fetchone(
            "SELECT COUNT(*) AS total FROM tracks "
            "WHERE muq_mulan_embedded = 1 OR muq_large_embedded = 1"
        )
        return int(row["total"]) if row is not None else 0

    async def get_all_models_pending_ids(
        self,
        limit: int = 500,
        max_failures: int = 3,
        *,
        exclude_local_path: bool = True,
    ) -> tuple[str, ...]:
        if limit <= 0:
            return ()
        clauses = [
            "(muq_mulan_embedded = 0 OR muq_large_embedded = 0 OR maest_embedded = 0)",
            "index_failures < ?",
            _NOT_BLACKLISTED_SQL,
        ]
        if exclude_local_path:
            clauses.extend(
                (
                    "source != 'local'",
                    "(local_path IS NULL OR TRIM(local_path) = '')",
                    "preview_url IS NOT NULL",
                    "TRIM(preview_url) != ''",
                )
            )
        else:
            clauses.append(
                "((preview_url IS NOT NULL AND TRIM(preview_url) != '') "
                "OR (local_path IS NOT NULL AND TRIM(local_path) != ''))"
            )
        rows = await self._sqlite.fetchall(
            f"""
            SELECT id FROM tracks
            WHERE {' AND '.join(clauses)}
            ORDER BY created_at, id
            LIMIT ?
            """,
            (max_failures, limit),
        )
        return tuple(str(r["id"]) for r in rows)

    async def count_all_models_pending(
        self,
        max_failures: int = 3,
        *,
        exclude_local_path: bool = True,
    ) -> int:
        clauses = [
            "(muq_mulan_embedded = 0 OR muq_large_embedded = 0 OR maest_embedded = 0)",
            "index_failures < ?",
            _NOT_BLACKLISTED_SQL,
        ]
        if exclude_local_path:
            clauses.extend(
                (
                    "source != 'local'",
                    "(local_path IS NULL OR TRIM(local_path) = '')",
                    "preview_url IS NOT NULL",
                    "TRIM(preview_url) != ''",
                )
            )
        else:
            clauses.append(
                "((preview_url IS NOT NULL AND TRIM(preview_url) != '') "
                "OR (local_path IS NOT NULL AND TRIM(local_path) != ''))"
            )
        row = await self._sqlite.fetchone(
            f"SELECT COUNT(*) AS total FROM tracks WHERE {' AND '.join(clauses)}",
            (max_failures,),
        )
        return int(row["total"]) if row is not None else 0

    async def get_muq_mulan_vector_by_id(
        self, track_id: str
    ) -> EmbeddingVector | None:
        if self._vectors is None:
            return None
        await self._sync_catalog_revision()
        vector = await self._vectors.get_vector(track_id)
        return EmbeddingVector(values=vector) if vector is not None else None

    async def get_muq_large_vector_by_id(
        self, track_id: str
    ) -> EmbeddingVector | None:
        if self._muq_large_vectors is None:
            return None
        await self._sync_catalog_revision()
        vector = await self._muq_large_vectors.get_vector(track_id)
        return EmbeddingVector(values=vector) if vector is not None else None

    async def get_muq_mulan_vectors_by_ids(
        self, track_ids: Sequence[str]
    ) -> dict[str, tuple[EmbeddingVector, EmbedSource | None]]:
        if not track_ids or self._vectors is None:
            return {}
        await self._sync_catalog_revision()
        raw = await self._vectors.fetch_vectors_with_sources(track_ids)
        return {
            tid: (
                EmbeddingVector(values=vec),
                src if src in VALID_EMBED_SOURCES else None,  # type: ignore[misc]
            )
            for tid, (vec, src) in raw.items()
        }

    async def get_muq_large_vectors_by_ids(
        self, track_ids: Sequence[str]
    ) -> dict[str, tuple[EmbeddingVector, EmbedSource | None]]:
        if not track_ids or self._muq_large_vectors is None:
            return {}
        await self._sync_catalog_revision()
        raw = await self._muq_large_vectors.fetch_vectors_with_sources(track_ids)
        return {
            tid: (
                EmbeddingVector(values=vec),
                src if src in VALID_EMBED_SOURCES else None,  # type: ignore[misc]
            )
            for tid, (vec, src) in raw.items()
        }

    async def get_maest_vectors_by_ids(
        self, track_ids: Sequence[str]
    ) -> dict[str, EmbeddingVector]:
        if not track_ids or self._maest_vectors is None:
            return {}
        await self._sync_catalog_revision()
        raw = await self._maest_vectors.fetch_seed_vectors(track_ids)
        return {tid: EmbeddingVector(values=vec) for tid, vec in raw.items()}

    async def get_muq_mulan_domain_means(self) -> DomainMeans | None:
        await self._sync_catalog_revision()
        if self._vectors is None:
            return None
        epoch = self._vector_epoch
        cached = self._muq_mulan_domain_means_cache
        if cached is not None and cached[0] == epoch:
            return cached[1]
        snap = await self._vectors.compute_domain_means()
        means = (
            DomainMeans(
                preview_mean=snap.preview_mean,
                local_mean=snap.local_mean,
                global_mean=snap.global_mean,
                preview_count=snap.preview_count,
                local_count=snap.local_count,
                min_samples=self._muq_domain_center_min_samples,
            )
            if snap is not None
            else None
        )
        if epoch == self._vector_epoch:
            self._muq_mulan_domain_means_cache = (epoch, means)
        return means

    async def get_muq_large_domain_means(self) -> DomainMeans | None:
        await self._sync_catalog_revision()
        if self._muq_large_vectors is None:
            return None
        epoch = self._vector_epoch
        cached = self._muq_large_domain_means_cache
        if cached is not None and cached[0] == epoch:
            return cached[1]
        snap = await self._muq_large_vectors.compute_domain_means()
        means = (
            DomainMeans(
                preview_mean=snap.preview_mean,
                local_mean=snap.local_mean,
                global_mean=snap.global_mean,
                preview_count=snap.preview_count,
                local_count=snap.local_count,
                min_samples=self._muq_domain_center_min_samples,
            )
            if snap is not None
            else None
        )
        if epoch == self._vector_epoch:
            self._muq_large_domain_means_cache = (epoch, means)
        return means

    async def upsert_muq_many(self, items: Sequence[MuqTrackEmbedding]) -> int:
        if not items:
            return 0
        if any(item.mulan_vector is not None for item in items) and self._vectors is None:
            raise RuntimeError("MuQ-MuLan vector store is not configured")
        if (
            any(item.large_vector is not None for item in items)
            and self._muq_large_vectors is None
        ):
            raise RuntimeError("MuQ-large vector store is not configured")

        await self._sync_catalog_revision()
        prev_rev = self._seen_catalog_revision

        deduped: dict[str, MuqTrackEmbedding] = {}
        for item in items:
            prev = deduped.get(item.track_id)
            if prev is None:
                deduped[item.track_id] = item
            else:
                merged_source = _prefer_embed_source(
                    prev.embed_source, item.embed_source
                )
                deduped[item.track_id] = MuqTrackEmbedding(
                    track_id=item.track_id,
                    mulan_vector=(
                        item.mulan_vector
                        if item.mulan_vector is not None
                        else prev.mulan_vector
                    ),
                    large_vector=(
                        item.large_vector
                        if item.large_vector is not None
                        else prev.large_vector
                    ),
                    embed_source=merged_source or item.embed_source,
                    bpm=item.bpm if item.bpm is not None else prev.bpm,
                    camelot_key=(
                        item.camelot_key
                        if item.camelot_key is not None
                        else prev.camelot_key
                    ),
                    genre=item.genre if item.genre is not None else prev.genre,
                )

        wanted_ids = list(deduped.keys())
        existing_meta: dict[str, dict[str, Any]] = {}
        for start in range(0, len(wanted_ids), 900):
            chunk = wanted_ids[start : start + 900]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"""
                SELECT id, bpm, camelot_key, genre,
                       muq_mulan_embedded, muq_large_embedded,
                       muq_embed_source, embed_source
                FROM tracks
                WHERE id IN ({placeholders})
                """,
                tuple(chunk),
            )
            for r in rows:
                existing_meta[str(r["id"])] = {
                    "bpm": r["bpm"],
                    "camelot_key": r["camelot_key"],
                    "genre": r["genre"],
                    "muq_mulan_embedded": bool(r["muq_mulan_embedded"]),
                    "muq_large_embedded": bool(r["muq_large_embedded"]),
                    "muq_embed_source": r["muq_embed_source"],
                    "embed_source": r["embed_source"],
                }

        resolved_items = [
            (tid, deduped[tid], existing_meta[tid])
            for tid in wanted_ids
            if tid in existing_meta
        ]
        if not resolved_items:
            return 0

        mulan_prior_ids = [
            tid
            for tid, item, meta in resolved_items
            if item.mulan_vector is not None and meta["muq_mulan_embedded"]
        ]
        large_prior_ids = [
            tid
            for tid, item, meta in resolved_items
            if item.large_vector is not None and meta["muq_large_embedded"]
        ]
        mulan_prior_vecs = (
            await self._vectors.get_vectors(mulan_prior_ids)
            if mulan_prior_ids and self._vectors is not None
            else {}
        )
        large_prior_vecs = (
            await self._muq_large_vectors.get_vectors(large_prior_ids)
            if large_prior_ids and self._muq_large_vectors is not None
            else {}
        )
        mulan_include_source = bool(
            getattr(self._vectors, "include_embed_source", False)
        )
        large_include_source = bool(
            getattr(self._muq_large_vectors, "include_embed_source", False)
        )

        mulan_rows: list[dict[str, Any]] = []
        mulan_fresh_ids: list[str] = []
        mulan_prior_rows: list[dict[str, Any]] = []
        large_rows: list[dict[str, Any]] = []
        large_fresh_ids: list[str] = []
        large_prior_rows: list[dict[str, Any]] = []
        sqlite_params: list[tuple[Any, ...]] = []

        for tid, item, meta in resolved_items:
            bpm_val = item.bpm if item.bpm is not None else meta["bpm"]
            key_val = (
                item.camelot_key
                if item.camelot_key is not None
                else meta["camelot_key"]
            )
            genre_val = item.genre if item.genre is not None else meta["genre"]
            effective_src = (
                "local_core"
                if meta["muq_embed_source"] == "local_core"
                else item.embed_source
            )
            if item.mulan_vector is not None:
                if meta["muq_mulan_embedded"] and tid in mulan_prior_vecs:
                    prior_row: dict[str, Any] = {
                        "id": tid,
                        "bpm": meta["bpm"],
                        "camelot_key": meta["camelot_key"],
                        "genre": meta["genre"],
                        "vector": list(mulan_prior_vecs[tid]),
                    }
                    if mulan_include_source:
                        prior_row["embed_source"] = (
                            meta["muq_embed_source"]
                            or meta["embed_source"]
                            or item.embed_source
                        )
                    mulan_prior_rows.append(prior_row)
                else:
                    mulan_fresh_ids.append(tid)
                mulan_row: dict[str, Any] = {
                    "id": tid,
                    "bpm": bpm_val,
                    "camelot_key": key_val,
                    "genre": genre_val,
                    "vector": list(item.mulan_vector.values),
                }
                if mulan_include_source:
                    mulan_row["embed_source"] = effective_src
                mulan_rows.append(mulan_row)
            if item.large_vector is not None:
                if meta["muq_large_embedded"] and tid in large_prior_vecs:
                    prior_row = {
                        "id": tid,
                        "bpm": meta["bpm"],
                        "camelot_key": meta["camelot_key"],
                        "genre": meta["genre"],
                        "vector": list(large_prior_vecs[tid]),
                    }
                    if large_include_source:
                        prior_row["embed_source"] = (
                            meta["muq_embed_source"]
                            or meta["embed_source"]
                            or item.embed_source
                        )
                    large_prior_rows.append(prior_row)
                else:
                    large_fresh_ids.append(tid)
                large_row: dict[str, Any] = {
                    "id": tid,
                    "bpm": bpm_val,
                    "camelot_key": key_val,
                    "genre": genre_val,
                    "vector": list(item.large_vector.values),
                }
                if large_include_source:
                    large_row["embed_source"] = effective_src
                large_rows.append(large_row)
            sqlite_params.append(
                (
                    1 if item.mulan_vector is not None else 0,
                    1 if item.large_vector is not None else 0,
                    item.embed_source,
                    item.embed_source,
                    item.bpm,
                    item.camelot_key,
                    item.genre,
                    tid,
                )
            )

        if mulan_rows and self._vectors is not None:
            try:
                await self._shield_vector_upsert(mulan_rows, vec_store=self._vectors)
            except BaseException as write_exc:
                await self._await_rollback(
                    mulan_fresh_ids,
                    mulan_prior_rows,
                    write_exc,
                    vec_store=self._vectors,
                )

        if large_rows and self._muq_large_vectors is not None:
            try:
                await self._shield_vector_upsert(
                    large_rows, vec_store=self._muq_large_vectors
                )
            except BaseException as write_exc:
                rollback_errors: list[BaseException] = []
                try:
                    await self._await_rollback(
                        large_fresh_ids,
                        large_prior_rows,
                        write_exc,
                        vec_store=self._muq_large_vectors,
                    )
                except BaseException as rb_exc:
                    if rb_exc is not write_exc:
                        rollback_errors.append(rb_exc)
                if mulan_rows and self._vectors is not None:
                    try:
                        await self._await_rollback(
                            mulan_fresh_ids,
                            mulan_prior_rows,
                            write_exc,
                            vec_store=self._vectors,
                        )
                    except BaseException as rb_exc:
                        if rb_exc is not write_exc:
                            rollback_errors.append(rb_exc)
                if rollback_errors:
                    raise rollback_errors[0] from write_exc
                raise

        tx_outcome: dict[str, bool] = {"committed": False}
        tx_kwargs: dict[str, Any] = {}
        try:
            import inspect

            if "outcome" in inspect.signature(self._sqlite.transaction).parameters:
                tx_kwargs["outcome"] = tx_outcome
        except (TypeError, ValueError):
            pass

        try:
            async with self._sqlite.transaction(**tx_kwargs) as connection:
                await connection.executemany(
                    """
                    UPDATE tracks
                    SET is_embedded = 1,
                        muq_mulan_embedded = CASE WHEN ? = 1 THEN 1 ELSE muq_mulan_embedded END,
                        muq_large_embedded = CASE WHEN ? = 1 THEN 1 ELSE muq_large_embedded END,
                        muq_embed_source = CASE
                            WHEN muq_embed_source = 'local_core' THEN 'local_core'
                            ELSE COALESCE(?, muq_embed_source)
                        END,
                        embed_source = CASE
                            WHEN embed_source = 'local_core' THEN 'local_core'
                            ELSE COALESCE(?, embed_source)
                        END,
                        bpm = COALESCE(?, NULLIF(bpm, '')),
                        camelot_key = COALESCE(?, NULLIF(TRIM(camelot_key), '')),
                        genre = COALESCE(?, genre),
                        index_failures = 0,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    sqlite_params,
                )
        except BaseException as tx_exc:
            if not tx_outcome["committed"]:
                rollback_errors: list[BaseException] = []
                if large_rows and self._muq_large_vectors is not None:
                    try:
                        await self._await_rollback(
                            large_fresh_ids,
                            large_prior_rows,
                            tx_exc,
                            vec_store=self._muq_large_vectors,
                        )
                    except BaseException as rb_exc:
                        if rb_exc is not tx_exc:
                            rollback_errors.append(rb_exc)
                if mulan_rows and self._vectors is not None:
                    try:
                        await self._await_rollback(
                            mulan_fresh_ids,
                            mulan_prior_rows,
                            tx_exc,
                            vec_store=self._vectors,
                        )
                    except BaseException as rb_exc:
                        if rb_exc is not tx_exc:
                            rollback_errors.append(rb_exc)
                if rollback_errors:
                    raise rollback_errors[0] from tx_exc
            raise

        self._bump_vector_epoch()
        self._invalidate_taste_cache()
        await self._adopt_or_bump_catalog_revision(prev_rev=prev_rev)
        return len(resolved_items)

    async def get_maest_pending_ids(
        self,
        *,
        limit: int = 500,
        max_failures: int = 3,
        local_first: bool = True,
    ) -> tuple[str, ...]:
        if limit <= 0:
            return ()
        order_by = (
            f"CASE WHEN {_HAS_LOCAL_SQL} THEN 0 ELSE 1 END, created_at, id"
            if local_first
            else "created_at, id"
        )
        rows = await self._sqlite.fetchall(
            f"""
            SELECT id FROM tracks
            WHERE maest_embedded = 0
              AND index_failures < ?
              AND (
                  (preview_url IS NOT NULL AND TRIM(preview_url) != '')
                  OR (local_path IS NOT NULL AND TRIM(local_path) != '')
              )
              AND {_NOT_BLACKLISTED_SQL}
            ORDER BY {order_by}
            LIMIT ?
            """,
            (max_failures, limit),
        )
        return tuple(str(r["id"]) for r in rows)

    async def get_maest_vector_by_id(self, track_id: str) -> EmbeddingVector | None:
        if self._maest_vectors is None:
            return None
        await self._sync_catalog_revision()
        vector = await self._maest_vectors.get_vector(track_id)
        if vector is None:
            return None
        return EmbeddingVector(values=vector)

    async def count_maest_embedded(self) -> int:
        row = await self._sqlite.fetchone(
            "SELECT COUNT(*) AS total FROM tracks WHERE maest_embedded = 1"
        )
        return int(row["total"]) if row is not None else 0

    async def count_maest_pending(self, *, max_failures: int = 3) -> int:
        row = await self._sqlite.fetchone(
            f"""
            SELECT COUNT(*) AS total FROM tracks
            WHERE maest_embedded = 0
              AND index_failures < ?
              AND (
                  (preview_url IS NOT NULL AND TRIM(preview_url) != '')
                  OR (local_path IS NOT NULL AND TRIM(local_path) != '')
              )
              AND {_NOT_BLACKLISTED_SQL}
            """,
            (max_failures,),
        )
        return int(row["total"]) if row is not None else 0

    async def upsert_maest_many(self, items: Sequence[MaestTrackEmbedding]) -> int:
        if not items:
            return 0
        if self._maest_vectors is None:
            raise RuntimeError("MAEST vector store is not configured")

        await self._sync_catalog_revision()
        prev_rev = self._seen_catalog_revision

        deduped: dict[str, MaestTrackEmbedding] = {}
        for item in items:
            deduped[item.track_id] = item
        wanted_ids = list(deduped.keys())

        existing_meta: dict[str, dict[str, Any]] = {}
        for start in range(0, len(wanted_ids), 900):
            chunk = wanted_ids[start : start + 900]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"""
                SELECT id, bpm, camelot_key, genre, maest_embedded
                FROM tracks
                WHERE id IN ({placeholders})
                """,
                tuple(chunk),
            )
            for r in rows:
                existing_meta[str(r["id"])] = {
                    "bpm": r["bpm"],
                    "camelot_key": r["camelot_key"],
                    "genre": r["genre"],
                    "maest_embedded": bool(r["maest_embedded"]),
                }

        resolved_items = [
            (tid, deduped[tid], existing_meta[tid])
            for tid in wanted_ids
            if tid in existing_meta
        ]
        if not resolved_items:
            return 0

        was_embedded_ids = [
            tid for tid, _item, meta in resolved_items if meta["maest_embedded"]
        ]
        prior_vectors = (
            await self._maest_vectors.get_vectors(was_embedded_ids)
            if was_embedded_ids
            else {}
        )
        fresh_ids: list[str] = []
        prior_rows: list[dict[str, Any]] = []
        vector_rows: list[dict[str, Any]] = []
        sqlite_params: list[tuple[str | None, str]] = []
        for tid, item, meta in resolved_items:
            bpm_val = item.bpm if item.bpm is not None else meta["bpm"]
            key_val = (
                item.camelot_key
                if item.camelot_key is not None
                else meta["camelot_key"]
            )
            genre_val = item.genre if item.genre is not None else meta["genre"]
            if meta["maest_embedded"] and tid in prior_vectors:
                prior_rows.append(
                    {
                        "id": tid,
                        "bpm": meta["bpm"],
                        "camelot_key": meta["camelot_key"],
                        "genre": meta["genre"],
                        "vector": list(prior_vectors[tid]),
                    }
                )
            else:
                fresh_ids.append(tid)
            vector_rows.append(
                {
                    "id": tid,
                    "bpm": bpm_val,
                    "camelot_key": key_val,
                    "genre": genre_val,
                    "vector": list(item.vector.values),
                }
            )
            style_json = (
                json.dumps(list(item.style_tags), ensure_ascii=False)
                if item.style_tags
                else None
            )
            sqlite_params.append((style_json, tid))

        await self._shield_vector_upsert(
            vector_rows, vec_store=self._maest_vectors
        )

        tx_outcome: dict[str, bool] = {"committed": False}
        tx_kwargs: dict[str, Any] = {}
        try:
            import inspect

            if "outcome" in inspect.signature(self._sqlite.transaction).parameters:
                tx_kwargs["outcome"] = tx_outcome
        except (TypeError, ValueError):
            pass

        try:
            async with self._sqlite.transaction(**tx_kwargs) as connection:
                await connection.executemany(
                    """
                    UPDATE tracks
                    SET is_embedded = 1,
                        maest_embedded = 1,
                        style_tags = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    sqlite_params,
                )
        except BaseException as tx_exc:
            if not tx_outcome["committed"]:
                await self._await_rollback(
                    fresh_ids,
                    prior_rows,
                    tx_exc,
                    vec_store=self._maest_vectors,
                )
            raise

        self._bump_vector_epoch()
        self._invalidate_taste_cache()
        await self._adopt_or_bump_catalog_revision(prev_rev=prev_rev)
        return len(resolved_items)

    async def reset_maest_embeddings(self) -> int:
        return await self.reset_embeddings(engine="maest")

    @staticmethod
    def _build_filter_where(search_filter: SearchFilter) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        parameters: list[Any] = []
        if search_filter.bpm_min is not None:
            clauses.append("bpm >= ?")
            parameters.append(search_filter.bpm_min)
        if search_filter.bpm_max is not None:
            clauses.append("bpm <= ?")
            parameters.append(search_filter.bpm_max)
        if search_filter.camelot_keys:
            placeholders = ", ".join("?" for _ in search_filter.camelot_keys)
            key_clause = f"camelot_key IN ({placeholders})"
            if search_filter.include_unknown_key:
                key_clause = f"({key_clause} OR camelot_key IS NULL)"
            clauses.append(key_clause)
            parameters.extend(key.notation for key in search_filter.camelot_keys)
        if search_filter.exclude_heard:
            clauses.append("is_heard = 0")
        if search_filter.min_year is not None:
            clauses.append("release_year >= ?")
            parameters.append(search_filter.min_year)
        if search_filter.max_year is not None:
            clauses.append("release_year <= ?")
            parameters.append(search_filter.max_year)
        if search_filter.genres:
            genre_or_clauses = ["genre LIKE ?" for _ in search_filter.genres]
            clauses.append(f"({' OR '.join(genre_or_clauses)})")
            parameters.extend(f"%{g}%" for g in search_filter.genres)
        elif search_filter.genre_filter is not None:
            clauses.append("LOWER(genre) = LOWER(?)")
            parameters.append(search_filter.genre_filter)
        if search_filter.style_filter is not None:
            clauses.append(
                f"EXISTS (SELECT 1 FROM {_STYLE_TAGS_JSON_EACH_SQL} "
                "WHERE je.type = 'text' AND TRIM(je.value) != '' "
                "AND LOWER(TRIM(je.value)) = LOWER(?))"
            )
            parameters.append(search_filter.style_filter)
        if search_filter.has_local is True:
            clauses.append("(local_path IS NOT NULL AND local_path != '')")
        elif search_filter.has_local is False:
            clauses.append("(local_path IS NULL OR local_path = '')")
        if search_filter.source_filter is not None:
            clauses.append("LOWER(source) = LOWER(?)")
            parameters.append(search_filter.source_filter)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return where, parameters

    async def find_by_filter_page(
        self,
        search_filter: SearchFilter,
        *,
        offset: int = 0,
    ) -> Sequence[Track]:
        if isinstance(offset, bool) or not isinstance(offset, int):
            raise TypeError("offset must be an int")
        if offset < 0:
            raise ValueError("offset must not be negative")
        where, parameters = self._build_filter_where(search_filter)
        parameters.extend((search_filter.limit, offset))
        rows = await self._sqlite.fetchall(
            f"""
            SELECT * FROM tracks
            {where}
            ORDER BY artist COLLATE NOCASE, title COLLATE NOCASE
            LIMIT ? OFFSET ?
            """,
            tuple(parameters),
        )
        return tuple(row_to_track(row) for row in rows)

    async def count_by_filter(self, search_filter: SearchFilter) -> int:
        where, parameters = self._build_filter_where(search_filter)
        row = await self._sqlite.fetchone(
            f"SELECT COUNT(*) AS total FROM tracks {where}",
            tuple(parameters),
        )
        return int(row["total"]) if row is not None else 0

    async def find_by_filter(self, search_filter: SearchFilter) -> Sequence[Track]:
        return await self.find_by_filter_page(search_filter, offset=0)

    async def search_tracks(self, query: str, limit: int = 30) -> Sequence[Track]:
        if limit <= 0:
            return ()
        needle = query.strip()
        if not needle:
            return ()
        raw_tokens = [t for t in re.split(r"[\s\-&/]+", needle) if t]
        if not raw_tokens:
            return ()

        fts_tokens = re.findall(r"[^\W_]+", needle, flags=re.UNICODE)
        has_like_special = "%" in needle or "_" in needle

        where_parts: list[str] = []
        parameters: list[object] = []
        if fts_tokens:
            fts_expr = " ".join(
                '"' + tok.replace('"', '""') + '"*' for tok in fts_tokens
            )
            where_parts.append(
                "rowid IN (SELECT rowid FROM tracks_fts WHERE tracks_fts MATCH ?)"
            )
            parameters.append(fts_expr)

        if has_like_special or not fts_tokens:
            for token in raw_tokens:
                pattern = f"%{_escape_like(token)}%"
                where_parts.append(
                    "(title LIKE ? ESCAPE '\\' OR artist LIKE ? ESCAPE '\\')"
                )
                parameters.extend((pattern, pattern))

        parameters.append(limit)
        try:
            rows = await self._sqlite.fetchall(
                f"""
                SELECT * FROM tracks
                WHERE {' AND '.join(where_parts)}
                ORDER BY is_embedded DESC, artist COLLATE NOCASE, title COLLATE NOCASE
                LIMIT ?
                """,
                tuple(parameters),
            )
        except sqlite3.OperationalError:
            clauses = " AND ".join(
                "(title LIKE ? ESCAPE '\\' OR artist LIKE ? ESCAPE '\\')"
                for _ in raw_tokens
            )
            fallback_params: list[object] = []
            for token in raw_tokens:
                pat = f"%{_escape_like(token)}%"
                fallback_params.extend((pat, pat))
            fallback_params.append(limit)
            rows = await self._sqlite.fetchall(
                f"""
                SELECT * FROM tracks
                WHERE {clauses}
                ORDER BY is_embedded DESC, artist COLLATE NOCASE, title COLLATE NOCASE
                LIMIT ?
                """,
                tuple(fallback_params),
            )
        return tuple(row_to_track(row) for row in rows)

    async def mark_heard(self, track_id: str) -> None:
        await self._write_heard_flag(track_id, 1)

    async def set_heard(self, track_id: str, heard: bool) -> None:
        await self._write_heard_flag(track_id, 1 if heard else 0)

    async def _write_heard_flag(self, track_id: str, value: int) -> None:
        """Write ``is_heard`` without discarding the repository caches.

        The ``tracks`` update trigger bumps the catalog revision, which would
        make the next read drop every cache although none of them holds heard
        state. The new revision is adopted as already seen only when the caches
        were current before the write and this write is the only thing that
        moved the revision; any other case is left for the next read to
        invalidate.
        """
        before: int | None = None
        after: int | None = None
        changed = 0
        async with self._sqlite.transaction() as connection:
            # Read on the transaction's own connection: the pooled reader
            # would wait for the client lock this block already holds.
            before = await self._catalog_revision_on(connection)
            cursor = await connection.execute(
                """
                UPDATE tracks
                SET is_heard = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (value, track_id),
            )
            changed = int(cursor.rowcount or 0)
            after = await self._catalog_revision_on(connection)
        await self._adopt_metadata_revision(before, after, changed)
        if changed > 0:
            self._track_taste_ranking_cache.clear()

    @staticmethod
    async def _catalog_revision_on(connection: Any) -> int | None:
        """Return the catalog revision read on ``connection``; ``None`` if unreadable."""
        try:
            async with connection.execute(
                "SELECT revision FROM cache_revisions WHERE scope = 'catalog'"
            ) as cursor:
                row = await cursor.fetchone()
        except sqlite3.OperationalError as exc:
            LOGGER.debug("Skipping catalog revision read on tx connection: %s", exc)
            return None
        return int(row["revision"]) if row is not None else 0

    async def get_heard_ids(self) -> frozenset[str]:
        rows = await self._sqlite.fetchall("SELECT id FROM tracks WHERE is_heard = 1")
        return frozenset(str(row["id"]) for row in rows)

    async def get_heard_ids_for(self, track_ids: Sequence[str]) -> frozenset[str]:
        ids = list(dict.fromkeys(tid for tid in track_ids if tid))
        if not ids:
            return frozenset()
        heard: set[str] = set()
        for start in range(0, len(ids), 900):
            chunk = ids[start : start + 900]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"SELECT id FROM tracks WHERE id IN ({placeholders}) AND is_heard = 1",
                tuple(chunk),
            )
            for row in rows:
                heard.add(str(row["id"]))
        return frozenset(heard)

    async def count_heard(self) -> int:
        row = await self._sqlite.fetchone(
            "SELECT COUNT(*) AS total FROM tracks WHERE is_heard = 1"
        )
        return int(row["total"]) if row is not None else 0

    async def count(self) -> int:
        row = await self._sqlite.fetchone("SELECT COUNT(*) AS total FROM tracks")
        return int(row["total"]) if row is not None else 0

    async def count_embedded(self) -> int:
        row = await self._sqlite.fetchone(
            "SELECT COUNT(*) AS total FROM tracks WHERE is_embedded = 1"
        )
        return int(row["total"]) if row is not None else 0

    async def count_indexable_pending(
        self,
        *,
        max_failures: int = 3,
        min_year: int | None = None,
        allowed_genres: Sequence[str] | None = None,
        electronic_only: bool = False,
        allow_missing_genre: bool = True,
    ) -> int:
        bl_clauses, bl_params = self._blacklist_exclusion_sql()
        clauses = [
            "is_embedded = 0",
            "index_failures < ?",
            "preview_url IS NOT NULL",
            "TRIM(preview_url) != ''",
            "source != 'local'",
            "(local_path IS NULL OR TRIM(local_path) = '')",
            *bl_clauses,
        ]
        params: list[Any] = [max_failures, *bl_params]
        has_gate = bool(
            min_year is not None
            or allowed_genres
            or electronic_only
            or not allow_missing_genre
        )
        if not has_gate:
            row = await self._sqlite.fetchone(
                f"SELECT COUNT(*) AS total FROM tracks WHERE {' AND '.join(clauses)}",
                tuple(params),
            )
            return int(row["total"]) if row is not None else 0

        rows = await self._sqlite.fetchall(
            f"SELECT genre, release_year FROM tracks WHERE {' AND '.join(clauses)}",
            tuple(params),
        )
        genres_tuple = tuple(allowed_genres) if allowed_genres else ()
        return sum(
            1
            for r in rows
            if track_passes_backlog_gate(
                r["genre"],
                r["release_year"],
                min_year=min_year,
                allowed_genres=genres_tuple,
                electronic_only=electronic_only,
                allow_missing_genre=allow_missing_genre,
            )
        )

    async def get_embedded_ids(self, track_ids: Sequence[str]) -> frozenset[str]:
        if not track_ids:
            return frozenset()
        unique_ids = list(dict.fromkeys(tid for tid in track_ids if tid))
        embedded: set[str] = set()
        for start in range(0, len(unique_ids), 500):
            chunk = unique_ids[start : start + 500]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"SELECT id FROM tracks WHERE id IN ({placeholders}) AND muq_mulan_embedded = 1",
                tuple(chunk),
            )
            embedded.update(str(row["id"]) for row in rows)
        return frozenset(embedded)

    async def get_embedded_local_paths(self, paths: Collection[str]) -> frozenset[str]:
        if not paths:
            return frozenset()
        unique_paths = list(dict.fromkeys(p for p in paths if p))
        if not unique_paths:
            return frozenset()
        embedded: set[str] = set()
        for start in range(0, len(unique_paths), 400):
            chunk = unique_paths[start : start + 400]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"SELECT local_path FROM tracks WHERE local_path IN ({placeholders}) AND is_embedded = 1",
                tuple(chunk),
            )
            embedded.update(
                str(row["local_path"]) for row in rows if row["local_path"] is not None
            )
        return frozenset(embedded)

    async def get_fully_embedded_ids(
        self,
        track_ids: Sequence[str],
        *,
        require_local_core: bool = False,
        require_maest: bool = True,
        require_muq_large: bool = True,
    ) -> frozenset[str]:
        if not track_ids:
            return frozenset()
        unique_ids = list(dict.fromkeys(tid for tid in track_ids if tid))
        if not unique_ids:
            return frozenset()
        extra = ["muq_mulan_embedded = 1"]
        if require_muq_large:
            extra.append("muq_large_embedded = 1")
        if require_maest:
            extra.append("maest_embedded = 1")
        if require_local_core:
            extra.append("muq_embed_source = 'local_core'")
        cond = " AND ".join(extra)
        embedded: set[str] = set()
        for start in range(0, len(unique_ids), 500):
            chunk = unique_ids[start : start + 500]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"SELECT id FROM tracks WHERE id IN ({placeholders}) AND {cond}",
                tuple(chunk),
            )
            embedded.update(str(row["id"]) for row in rows)
        return frozenset(embedded)

    async def get_fully_embedded_local_paths(
        self,
        local_paths: Collection[str],
        *,
        require_local_core: bool = False,
        require_maest: bool = True,
        require_muq_large: bool = True,
    ) -> frozenset[str]:
        if not local_paths:
            return frozenset()
        unique_paths = list(dict.fromkeys(p for p in local_paths if p))
        if not unique_paths:
            return frozenset()
        extra = ["muq_mulan_embedded = 1"]
        if require_muq_large:
            extra.append("muq_large_embedded = 1")
        if require_maest:
            extra.append("maest_embedded = 1")
        if require_local_core:
            extra.append("muq_embed_source = 'local_core'")
        cond = " AND ".join(extra)
        embedded: set[str] = set()
        for start in range(0, len(unique_paths), 400):
            chunk = unique_paths[start : start + 400]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"SELECT local_path FROM tracks WHERE local_path IN ({placeholders}) AND {cond}",
                tuple(chunk),
            )
            embedded.update(
                str(row["local_path"]) for row in rows if row["local_path"] is not None
            )
        return frozenset(embedded)

    @staticmethod
    def _encode_index_cursor(created_at: str, track_id: str) -> str:
        payload = json.dumps([created_at, track_id], separators=(",", ":")).encode("utf-8")
        return "ks1:" + base64.urlsafe_b64encode(payload).decode("ascii")

    @staticmethod
    def _decode_index_cursor(cursor: str) -> tuple[str, str]:
        if not isinstance(cursor, str) or not cursor.startswith("ks1:"):
            raise ValueError("Invalid keyset index cursor")
        try:
            raw = base64.urlsafe_b64decode(cursor[4:].encode("ascii"))
            decoded = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("Invalid keyset index cursor") from exc
        if (
            not isinstance(decoded, list)
            or len(decoded) != 2
            or not isinstance(decoded[0], str)
            or not isinstance(decoded[1], str)
        ):
            raise ValueError("Invalid keyset index cursor")
        return (decoded[0], decoded[1])

    async def _blocked_keys(self) -> tuple[frozenset[str], frozenset[str]]:
        if self._blacklist is not None:
            blocked_artists = await self._blacklist.get_blocked_artist_keys()
            blocked_tracks = await self._blacklist.get_blocked_track_keys()
            return blocked_artists, blocked_tracks
        try:
            rows = await self._sqlite.fetchall(
                "SELECT kind, normalized_key FROM blacklist"
            )
            artists = frozenset(
                str(r["normalized_key"]) for r in rows if r["kind"] == "artist"
            )
            tracks = frozenset(
                str(r["normalized_key"]) for r in rows if r["kind"] == "track"
            )
            return artists, tracks
        except sqlite3.OperationalError:
            return (frozenset(), frozenset())

    @staticmethod
    def _blacklist_exclusion_sql(
        blocked_artists: Iterable[str] = (),
        blocked_tracks: Iterable[str] = (),
        *,
        chunk_size: int = 900,
    ) -> tuple[list[str], list[Any]]:
        """Return indexed NOT EXISTS SQL predicate against ``blacklist`` with zero bind explosion."""
        del blocked_artists, blocked_tracks, chunk_size
        return [_NOT_BLACKLISTED_SQL], []

    @staticmethod
    def _build_index_candidates_sql(
        *,
        has_cursor: bool,
        reindex: bool,
        max_failures: int,
        fetch_limit: int,
        cursor_values: tuple[str, str] | None = None,
        blocked_artists: Iterable[str] = (),
        blocked_tracks: Iterable[str] = (),
    ) -> tuple[str, tuple[Any, ...]]:
        clauses: list[str] = []
        params: list[Any] = []
        if not reindex:
            clauses.extend(
                (
                    "is_embedded = 0",
                    "source != 'local'",
                    "(local_path IS NULL OR TRIM(local_path) = '')",
                )
            )
        clauses.extend(
            (
                "preview_url IS NOT NULL",
                "TRIM(preview_url) != ''",
                "index_failures < ?",
            )
        )
        params.append(max_failures)
        bl_clauses, bl_params = HybridTrackRepository._blacklist_exclusion_sql(
            blocked_artists, blocked_tracks
        )
        clauses.extend(bl_clauses)
        params.extend(bl_params)
        if has_cursor:
            cur_created_at, cur_id = cursor_values or ("", "")
            clauses.append("(created_at, id) > (?, ?)")
            params.extend((cur_created_at, cur_id))
        sql = (
            f"SELECT * FROM tracks WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at, id LIMIT ?"
        )
        params.append(fetch_limit)
        return sql, tuple(params)

    async def explain_index_candidates_query(
        self,
        *,
        has_cursor: bool = False,
        reindex: bool = False,
    ) -> tuple[str, ...]:
        sql, params = self._build_index_candidates_sql(
            has_cursor=has_cursor,
            reindex=reindex,
            max_failures=3,
            fetch_limit=33,
            cursor_values=("2026-01-01 00:00:00", "track-1") if has_cursor else None,
        )
        rows = await self._sqlite.fetchall(f"EXPLAIN QUERY PLAN {sql}", params)
        return tuple(str(row["detail"]) for row in rows)

    async def list_index_candidates_page(
        self,
        limit: int = 100,
        *,
        cursor: str | None = None,
        max_failures: int = 3,
        reindex: bool = False,
    ) -> tuple[Sequence[Track], str | None]:
        """Stream candidate pages ordered by ``(created_at, id)`` with ``limit + 1`` lookahead."""
        if limit <= 0:
            return ((), None)
        cursor_values = (
            self._decode_index_cursor(cursor) if cursor is not None else None
        )
        sql, params = self._build_index_candidates_sql(
            has_cursor=cursor_values is not None,
            reindex=reindex,
            max_failures=max_failures,
            fetch_limit=limit + 1,
            cursor_values=cursor_values,
        )
        rows = await self._sqlite.fetchall(sql, params)
        if len(rows) <= limit:
            return (tuple(row_to_track(row) for row in rows), None)
        page_rows = rows[:limit]
        last_row = page_rows[-1]
        next_cursor = self._encode_index_cursor(
            str(last_row["created_at"]),
            str(last_row["id"]),
        )
        return (tuple(row_to_track(row) for row in page_rows), next_cursor)

    async def list_unembedded(
        self,
        limit: int = 100,
        *,
        max_failures: int = 3,
    ) -> Sequence[Track]:
        if limit <= 0:
            return ()
        bl_clauses, bl_params = self._blacklist_exclusion_sql()
        clauses = [
            "is_embedded = 0",
            "preview_url IS NOT NULL",
            "TRIM(preview_url) != ''",
            "source != 'local'",
            "(local_path IS NULL OR TRIM(local_path) = '')",
            "index_failures < ?",
            *bl_clauses,
        ]
        rows = await self._sqlite.fetchall(
            f"""
            SELECT * FROM tracks
            WHERE {' AND '.join(clauses)}
            ORDER BY created_at, id
            LIMIT ?
            """,
            (max_failures, *bl_params, limit),
        )
        return tuple(row_to_track(row) for row in rows)

    async def list_embedded(
        self, limit: int = 20, *, offset: int = 0, features_first: bool = False
    ) -> Sequence[Track]:
        """Return embedded tracks, most recently indexed first.

        With ``features_first`` the rows whose BPM and Camelot key have not
        been extracted yet sort after fully analysed tracks, so a "recent"
        panel never leads with rows that would render as ``-``.
        """
        if limit <= 0:
            return ()
        feature_rank = (
            "CASE WHEN bpm IS NULL OR bpm = '' THEN 1 ELSE 0 END, "
            if features_first
            else ""
        )
        rows = await self._sqlite.fetchall(
            f"""
            SELECT * FROM tracks
            WHERE is_embedded = 1
            ORDER BY {feature_rank}updated_at DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        )
        return tuple(row_to_track(row) for row in rows)

    async def mark_index_failed(self, track_id: str) -> None:
        before: int | None = None
        after: int | None = None
        changed = 0
        async with self._sqlite.transaction() as connection:
            before = await self._catalog_revision_on(connection)
            cursor = await connection.execute(
                """
                UPDATE tracks
                SET index_failures = index_failures + 1, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (track_id,),
            )
            changed = int(cursor.rowcount or 0)
            after = await self._catalog_revision_on(connection)
        await self._adopt_metadata_revision(before, after, changed)

    async def list_reindexable(
        self,
        limit: int = 100,
        *,
        max_failures: int = 3,
    ) -> Sequence[Track]:
        if limit <= 0:
            return ()
        rows = await self._sqlite.fetchall(
            f"""
            SELECT * FROM tracks
            WHERE preview_url IS NOT NULL
              AND TRIM(preview_url) != ''
              AND index_failures < ?
              AND {_NOT_BLACKLISTED_SQL}
            ORDER BY created_at, id
            LIMIT ?
            """,
            (max_failures, limit),
        )
        return tuple(row_to_track(row) for row in rows)

    async def reset_embeddings(
        self,
        engine: Literal["all", "maest", "muq"] = "all",
    ) -> int:
        if engine not in ("all", "maest", "muq"):
            raise ValueError(
                f"engine must be 'all', 'maest', or 'muq', got {engine!r}"
            )
        await self._sync_catalog_revision()
        prev_rev = self._seen_catalog_revision
        if engine == "maest":
            if self._maest_vectors is None:
                return 0
            cleared = await self.count_maest_embedded()
            await self._maest_vectors.clear_all()
            await self._sqlite.execute(
                """
                UPDATE tracks
                SET maest_embedded = 0,
                    style_tags = NULL,
                    is_embedded = CASE WHEN muq_mulan_embedded = 1 OR muq_large_embedded = 1 THEN 1 ELSE 0 END,
                    embed_source = CASE WHEN muq_mulan_embedded = 1 OR muq_large_embedded = 1 THEN embed_source ELSE NULL END,
                    updated_at = CURRENT_TIMESTAMP
                WHERE maest_embedded = 1 OR style_tags IS NOT NULL
                """
            )
        elif engine == "muq":
            row = await self._sqlite.fetchone(
                "SELECT COUNT(*) AS total FROM tracks WHERE muq_mulan_embedded = 1 OR muq_large_embedded = 1"
            )
            cleared = int(row["total"] or 0) if row is not None else 0
            if self._vectors is not None:
                await self._vectors.clear_all()
            if self._muq_large_vectors is not None:
                await self._muq_large_vectors.clear_all()
            await self._sqlite.execute(
                """
                UPDATE tracks
                SET muq_mulan_embedded = 0,
                    muq_large_embedded = 0,
                    muq_embed_source = NULL,
                    is_embedded = maest_embedded,
                    embed_source = CASE WHEN maest_embedded = 1 THEN embed_source ELSE NULL END,
                    bpm = CASE WHEN source = 'local' OR maest_embedded = 1 THEN bpm ELSE NULL END,
                    camelot_key = CASE WHEN source = 'local' OR maest_embedded = 1 THEN camelot_key ELSE NULL END,
                    updated_at = CURRENT_TIMESTAMP
                WHERE muq_mulan_embedded = 1 OR muq_large_embedded = 1 OR muq_embed_source IS NOT NULL
                """
            )
        else:
            cleared = await self.count_embedded()
            for store in (
                self._vectors,
                self._muq_large_vectors,
                self._maest_vectors,
            ):
                if store is not None:
                    await store.clear_all()
            await self._sqlite.execute(
                """
                UPDATE tracks
                SET is_embedded = 0,
                    maest_embedded = 0,
                    muq_mulan_embedded = 0,
                    muq_large_embedded = 0,
                    embed_source = NULL,
                    muq_embed_source = NULL,
                    style_tags = NULL,
                    bpm = CASE WHEN source = 'local' THEN bpm ELSE NULL END,
                    camelot_key = CASE WHEN source = 'local' THEN camelot_key ELSE NULL END,
                    index_failures = 0,
                    updated_at = CURRENT_TIMESTAMP
                WHERE is_embedded = 1
                   OR maest_embedded = 1
                   OR muq_mulan_embedded = 1
                   OR muq_large_embedded = 1
                   OR embed_source IS NOT NULL
                   OR muq_embed_source IS NOT NULL
                   OR style_tags IS NOT NULL
                   OR index_failures != 0
                """
            )
        self._bump_vector_epoch()
        self._invalidate_taste_cache()
        await self._adopt_or_bump_catalog_revision(prev_rev=prev_rev)
        return cleared

    @staticmethod
    def _is_missing_bpm(value: Any) -> bool:
        if value is None or isinstance(value, bool):
            return True
        if isinstance(value, str):
            return not value.strip()
        if isinstance(value, (int, float)):
            return not math.isfinite(float(value))
        return False

    @staticmethod
    def _is_missing_key(value: Any) -> bool:
        if value is None:
            return True
        if isinstance(value, str):
            return not value.strip()
        return False

    @staticmethod
    def _validate_lancedb_bpm(raw_bpm: Any) -> float | None:
        if raw_bpm is None or isinstance(raw_bpm, bool):
            return None
        if not isinstance(raw_bpm, (int, float)):
            return None
        value = float(raw_bpm)
        if not math.isfinite(value):
            return None
        # LanceDB stores float32, which turns 126.1 into 126.0999984741211.
        normalized = float(f"{value:.6g}")
        try:
            return BPM(normalized).value
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _validate_lancedb_key(raw_key: Any) -> str | None:
        if not isinstance(raw_key, str):
            return None
        try:
            return CamelotKey(raw_key).notation
        except (TypeError, ValueError):
            return None

    async def repair_missing_audio_features(
        self,
        *,
        apply: bool = False,
        batch_size: int = 500,
    ) -> TrackFeatureRepairResult:
        """Backfill missing SQLite BPM/key on indexed tracks from LanceDB metadata."""
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")

        scanned = 0
        repaired = 0
        bpm_filled = 0
        key_filled = 0
        skipped_unrecoverable = 0
        batches = 0
        last_id: str | None = None

        while True:
            if last_id is None:
                rows = await self._sqlite.fetchall(
                    """
                    SELECT id, bpm, camelot_key
                    FROM tracks
                    WHERE is_embedded = 1
                      AND (
                        bpm IS NULL OR bpm = ''
                        OR camelot_key IS NULL OR TRIM(camelot_key) = ''
                      )
                    ORDER BY id
                    LIMIT ?
                    """,
                    (batch_size,),
                )
            else:
                rows = await self._sqlite.fetchall(
                    """
                    SELECT id, bpm, camelot_key
                    FROM tracks
                    WHERE is_embedded = 1
                      AND (
                        bpm IS NULL OR bpm = ''
                        OR camelot_key IS NULL OR TRIM(camelot_key) = ''
                      )
                      AND id > ?
                    ORDER BY id
                    LIMIT ?
                    """,
                    (last_id, batch_size),
                )
            if not rows:
                break

            batches += 1
            scanned += len(rows)
            last_id = str(rows[-1]["id"])
            batch_ids = [str(row["id"]) for row in rows]
            lance_meta: dict[str, tuple[Any, Any]] = {}
            for store in (
                self._vectors,
                self._muq_large_vectors,
                self._maest_vectors,
            ):
                if store is None:
                    continue
                store_meta = await store.get_track_metadata(
                    batch_ids, batch_size=batch_size
                )
                for tid, pair in store_meta.items():
                    prev = lance_meta.get(tid)
                    if prev is None:
                        lance_meta[tid] = pair
                    else:
                        bpm_val = (
                            prev[0]
                            if self._validate_lancedb_bpm(prev[0]) is not None
                            else pair[0]
                        )
                        key_val = (
                            prev[1]
                            if self._validate_lancedb_key(prev[1]) is not None
                            else pair[1]
                        )
                        lance_meta[tid] = (bpm_val, key_val)

            if not apply:
                for row in rows:
                    tid = str(row["id"])
                    missing_bpm = self._is_missing_bpm(row["bpm"])
                    missing_key = self._is_missing_key(row["camelot_key"])
                    raw_pair = lance_meta.get(tid)
                    if raw_pair is None:
                        skipped_unrecoverable += 1
                        continue
                    valid_bpm = (
                        self._validate_lancedb_bpm(raw_pair[0])
                        if missing_bpm
                        else None
                    )
                    valid_key = (
                        self._validate_lancedb_key(raw_pair[1])
                        if missing_key
                        else None
                    )
                    if valid_bpm is None and valid_key is None:
                        skipped_unrecoverable += 1
                        continue
                    repaired += 1
                    if valid_bpm is not None:
                        bpm_filled += 1
                    if valid_key is not None:
                        key_filled += 1
                continue

            async with self._sqlite.transaction() as connection:
                current_by_id: dict[str, Any] = {}
                for start in range(0, len(batch_ids), 500):
                    chunk = batch_ids[start : start + 500]
                    placeholders = ", ".join("?" for _ in chunk)
                    async with connection.execute(
                        f"""
                        SELECT id, is_embedded, bpm, camelot_key
                        FROM tracks
                        WHERE id IN ({placeholders})
                        """,
                        tuple(chunk),
                    ) as cursor:
                        for cur_row in await cursor.fetchall():
                            current_by_id[str(cur_row["id"])] = cur_row

                for tid in batch_ids:
                    current = current_by_id.get(tid)
                    if current is None or not bool(current["is_embedded"]):
                        continue
                    still_missing_bpm = self._is_missing_bpm(current["bpm"])
                    still_missing_key = self._is_missing_key(current["camelot_key"])
                    if not still_missing_bpm and not still_missing_key:
                        continue

                    raw_pair = lance_meta.get(tid)
                    valid_bpm = (
                        self._validate_lancedb_bpm(raw_pair[0])
                        if raw_pair is not None and still_missing_bpm
                        else None
                    )
                    valid_key = (
                        self._validate_lancedb_key(raw_pair[1])
                        if raw_pair is not None and still_missing_key
                        else None
                    )
                    if valid_bpm is None and valid_key is None:
                        skipped_unrecoverable += 1
                        continue

                    update_cursor = await connection.execute(
                        """
                        UPDATE tracks
                        SET bpm = CASE
                                WHEN (? IS NOT NULL AND (bpm IS NULL OR bpm = ''))
                                THEN ? ELSE bpm
                            END,
                            camelot_key = CASE
                                WHEN (? IS NOT NULL AND (camelot_key IS NULL OR TRIM(camelot_key) = ''))
                                THEN ? ELSE camelot_key
                            END,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = ?
                          AND is_embedded = 1
                          AND (
                            (? IS NOT NULL AND (bpm IS NULL OR bpm = ''))
                            OR (? IS NOT NULL AND (camelot_key IS NULL OR TRIM(camelot_key) = ''))
                          )
                        """,
                        (
                            valid_bpm,
                            valid_bpm,
                            valid_key,
                            valid_key,
                            tid,
                            valid_bpm,
                            valid_key,
                        ),
                    )
                    if update_cursor.rowcount == 1:
                        repaired += 1
                        if valid_bpm is not None:
                            bpm_filled += 1
                        if valid_key is not None:
                            key_filled += 1

        if apply and repaired > 0:
            self._invalidate_taste_cache()
            await self._bump_catalog_revision()

        return TrackFeatureRepairResult(
            dry_run=not apply,
            scanned=scanned,
            repaired=repaired,
            bpm_filled=bpm_filled,
            key_filled=key_filled,
            skipped_unrecoverable=skipped_unrecoverable,
            batches=batches,
        )

    async def delete_by_ids(self, track_ids: Sequence[str]) -> int:
        """Delete tracks from SQLite and LanceDB by their IDs.

        Never deletes user audio files on disk (only DB rows).
        """
        if not track_ids:
            return 0
        await self._sync_catalog_revision()
        prev_rev = self._seen_catalog_revision
        total_deleted = 0
        batch_size = 900
        for i in range(0, len(track_ids), batch_size):
            chunk = track_ids[i : i + batch_size]
            placeholders = ", ".join("?" for _ in chunk)
            cursor = await self._sqlite.execute(
                f"DELETE FROM tracks WHERE id IN ({placeholders})",
                tuple(chunk),
            )
            total_deleted += cursor.rowcount or 0
        for store in (self._vectors, self._muq_large_vectors, self._maest_vectors):
            if store is not None:
                await store.delete_ids(track_ids)
        self._bump_vector_epoch()
        self._invalidate_taste_cache()
        await self._adopt_or_bump_catalog_revision(prev_rev=prev_rev)
        return total_deleted

    @staticmethod
    def _artist_match(artist_name: str) -> tuple[str, tuple[object, ...]]:
        """Build an exact case-insensitive/key-prefix SQL predicate without LIKE wildcards."""
        normalized = normalize_text(artist_name)
        if not normalized:
            return "(artist = ? COLLATE NOCASE)", (artist_name,)
        return (
            "(artist = ? COLLATE NOCASE OR substr(normalized_key, 1, ?) = ?)",
            (artist_name, len(normalized) + 1, f"{normalized}|"),
        )

    async def delete_by_artist(self, artist_name: str) -> tuple[int, tuple[str, ...]]:
        """Delete all tracks by artist name, returning (count_deleted, deleted_ids)."""
        clause, params = self._artist_match(artist_name)
        rows = await self._sqlite.fetchall(
            f"SELECT id FROM tracks WHERE {clause}",
            params,
        )
        if not rows:
            return (0, ())
        track_ids = tuple(str(row["id"]) for row in rows)
        count = await self.delete_by_ids(track_ids)
        return (count, track_ids)

    async def delete_unembedded_by_artist(self, artist_name: str) -> int:
        """Delete unembedded, non-local, unheard, non-planned-set tracks for an artist."""
        clause, params = self._artist_match(artist_name)
        sql = (
            f"DELETE FROM tracks WHERE {clause} "
            "AND is_embedded = 0 "
            "AND maest_embedded = 0 "
            "AND muq_mulan_embedded = 0 "
            "AND muq_large_embedded = 0 "
            "AND (local_path IS NULL OR TRIM(local_path) = '') "
            "AND is_heard = 0 "
            "AND id NOT IN (SELECT track_id FROM planned_set_tracks)"
        )
        async with self._sqlite.transaction() as connection:
            cursor = await connection.execute(sql, params)
            deleted = int(cursor.rowcount or 0)
        if deleted > 0:
            self._invalidate_taste_cache()
            await self._bump_catalog_revision()
        return deleted

    async def delete_by_artists(
        self, artist_names: Sequence[str]
    ) -> tuple[int, tuple[str, ...]]:
        """Delete all tracks by artist names, returning (count_deleted, deleted_ids)."""
        if not artist_names:
            return (0, ())
        all_track_ids: list[str] = []
        chunk_size = 50
        for i in range(0, len(artist_names), chunk_size):
            chunk = artist_names[i : i + chunk_size]
            clauses: list[str] = []
            params: list[object] = []
            for name in chunk:
                clause, clause_params = self._artist_match(name)
                clauses.append(clause)
                params.extend(clause_params)
            sql = f"SELECT id FROM tracks WHERE {' OR '.join(clauses)}"
            rows = await self._sqlite.fetchall(sql, tuple(params))
            for row in rows:
                all_track_ids.append(str(row["id"]))

        if not all_track_ids:
            return (0, ())

        unique_ids = tuple(dict.fromkeys(all_track_ids))
        deleted_count = await self.delete_by_ids(unique_ids)
        return (deleted_count, unique_ids)

    async def get_artists_with_local_tracks(self) -> frozenset[str]:
        """Return normalized artist keys for artists who have local tracks."""
        rows = await self._sqlite.fetchall(
            "SELECT DISTINCT artist FROM tracks WHERE source = 'local' OR (local_path IS NOT NULL AND TRIM(local_path) != '')"
        )
        return frozenset(normalize_artist_key(str(r["artist"])) for r in rows)

    async def list_by_artist(
        self, artist_name: str, *, limit: int = 200, offset: int = 0
    ) -> Sequence[Track]:
        """List tracks by artist name."""
        if limit <= 0:
            return ()
        clause, clause_params = self._artist_match(artist_name)
        rows = await self._sqlite.fetchall(
            f"""
            SELECT * FROM tracks
            WHERE {clause}
            ORDER BY release_year DESC, title COLLATE NOCASE
            LIMIT ? OFFSET ?
            """,
            (*clause_params, limit, offset),
        )
        return tuple(row_to_track(row) for row in rows)

    async def _select_taste_seeds(
        self,
        *,
        mode: Literal["local", "liked", "both"] = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        liked_track_ids: frozenset[str] = frozenset(),
        liked_weight: float = 2.0,
        local_weight: float = 1.0,
        liked_track_weight: float = 3.0,
        seed_artist: str | None = None,
        engine: Literal["maest", "muq_mulan"] = "muq_mulan",
    ) -> tuple[list[str], list[float], list[str], list[bool]]:
        """Pick positive-weight non-blacklisted embedded seeds, weights, artists, and cap-exempt flags."""
        embedded_col = "maest_embedded" if engine == "maest" else "muq_mulan_embedded"
        if seed_artist is not None and seed_artist.strip():
            target_artist = normalize_artist_key(seed_artist.strip())
            embedded_rows = await self._sqlite.fetchall(
                f"SELECT id, artist, title, duration_sec FROM tracks WHERE {embedded_col} = 1 AND {_NOT_BLACKLISTED_SQL}"
            )
            artist_rows: list[tuple[str, str, str, float | None]] = []
            for r in embedded_rows:
                art = str(r["artist"])
                if normalize_artist_key(art) == target_artist:
                    dur = (
                        float(r["duration_sec"])
                        if r["duration_sec"] is not None
                        else None
                    )
                    artist_rows.append((str(r["id"]), art, str(r["title"] or ""), dur))
            hygienic_weights = build_hygienic_artist_seed_weights(
                artist_rows, base_weight=1.0
            )
            s_ids: list[str] = []
            s_weights: list[float] = []
            s_artists: list[str] = []
            s_exempt: list[bool] = []
            for tid, _art, _title, _dur in artist_rows:
                w = hygienic_weights.get(tid)
                if w is not None and w > 0.0:
                    s_ids.append(tid)
                    s_weights.append(w)
                    s_artists.append(target_artist)
                    s_exempt.append(False)
            return s_ids, s_weights, s_artists, s_exempt

        liked_norm = frozenset(
            k
            for k in (
                normalize_artist_key(k) for k in liked_artist_keys if k and k.strip()
            )
            if k
        )
        liked_track_norm = frozenset(
            tid.strip() for tid in liked_track_ids if tid and tid.strip()
        )

        if mode == "local":
            if local_weight <= 0.0:
                return [], [], [], []
            local_rows = await self._sqlite.fetchall(
                f"SELECT id, artist FROM tracks WHERE {embedded_col} = 1 AND {_HAS_LOCAL_SQL} AND {_NOT_BLACKLISTED_SQL}"
            )
            s_ids = [str(r["id"]) for r in local_rows]
            s_weights = [float(local_weight)] * len(s_ids)
            s_artists = [normalize_artist_key(str(r["artist"])) for r in local_rows]
            s_exempt = [False] * len(s_ids)
            return s_ids, s_weights, s_artists, s_exempt

        has_liked_artists = bool(liked_norm) and liked_weight > 0.0
        has_liked_tracks = bool(liked_track_norm) and liked_track_weight > 0.0

        if mode == "liked":
            if not has_liked_artists and not has_liked_tracks:
                return [], [], [], []
            embedded_rows = await self._sqlite.fetchall(
                f"SELECT id, artist, title, duration_sec, created_at FROM tracks WHERE {embedded_col} = 1 AND {_NOT_BLACKLISTED_SQL}"
            )
            liked_artist_weights: dict[str, float] = {}
            if has_liked_artists:
                groups: dict[str, list[tuple[str, str, str, float | None]]] = {}
                candidates_by_artist: dict[str, list[LikedArtistSeedCandidate]] = {}
                for r in embedded_rows:
                    art = str(r["artist"])
                    ak = normalize_artist_key(art)
                    if ak in liked_norm:
                        dur = (
                            float(r["duration_sec"])
                            if r["duration_sec"] is not None
                            else None
                        )
                        tid = str(r["id"])
                        title = str(r["title"] or "")
                        groups.setdefault(ak, []).append((tid, art, title, dur))
                        candidates_by_artist.setdefault(ak, []).append(
                            LikedArtistSeedCandidate(
                                track_id=tid,
                                artist=art,
                                title=title,
                                duration_seconds=dur,
                                created_at=(
                                    (str(r["created_at"]).strip() or None)
                                    if r["created_at"] is not None
                                    else None
                                ),
                            )
                        )
                for ak, group_rows in groups.items():
                    kept_ids = frozenset(
                        cap_liked_artist_seed_tracks(
                            candidates_by_artist[ak],
                            max_per_artist=MAX_SEEDS_PER_LIKED_ARTIST,
                        )
                    )
                    capped_rows = [row for row in group_rows if row[0] in kept_ids]
                    liked_artist_weights.update(
                        build_hygienic_artist_seed_weights(
                            capped_rows, base_weight=float(liked_weight)
                        )
                    )
            s_ids = []
            s_weights = []
            s_artists = []
            s_exempt = []
            for r in embedded_rows:
                tid = str(r["id"])
                ak = normalize_artist_key(str(r["artist"]))
                weight = 0.0
                if has_liked_artists and tid in liked_artist_weights:
                    weight += liked_artist_weights[tid]
                is_liked_track = has_liked_tracks and tid in liked_track_norm
                if is_liked_track:
                    weight += float(liked_track_weight)
                if weight > 0.0:
                    s_ids.append(tid)
                    s_weights.append(weight)
                    s_artists.append(ak)
                    s_exempt.append(is_liked_track)
            return s_ids, s_weights, s_artists, s_exempt

        # "both": accumulate local_weight + hygienic liked_weight/C + exempt liked_track_weight.
        embedded_rows = await self._sqlite.fetchall(
            f"SELECT id, artist, title, duration_sec, source, local_path, created_at FROM tracks WHERE {embedded_col} = 1 AND {_NOT_BLACKLISTED_SQL}"
        )
        liked_artist_weights = {}
        if has_liked_artists:
            groups = {}
            candidates_by_artist = {}
            for r in embedded_rows:
                art = str(r["artist"])
                ak = normalize_artist_key(art)
                if ak in liked_norm:
                    dur = (
                        float(r["duration_sec"])
                        if r["duration_sec"] is not None
                        else None
                    )
                    tid = str(r["id"])
                    title = str(r["title"] or "")
                    groups.setdefault(ak, []).append((tid, art, title, dur))
                    candidates_by_artist.setdefault(ak, []).append(
                        LikedArtistSeedCandidate(
                            track_id=tid,
                            artist=art,
                            title=title,
                            duration_seconds=dur,
                            created_at=(
                                (str(r["created_at"]).strip() or None)
                                if r["created_at"] is not None
                                else None
                            ),
                        )
                    )
            for ak, group_rows in groups.items():
                kept_ids = frozenset(
                    cap_liked_artist_seed_tracks(
                        candidates_by_artist[ak],
                        max_per_artist=MAX_SEEDS_PER_LIKED_ARTIST,
                    )
                )
                capped_rows = [row for row in group_rows if row[0] in kept_ids]
                liked_artist_weights.update(
                    build_hygienic_artist_seed_weights(
                        capped_rows, base_weight=float(liked_weight)
                    )
                )
        s_ids = []
        s_weights = []
        s_artists = []
        s_exempt = []
        for r in embedded_rows:
            tid = str(r["id"])
            is_local = str(r["source"]) == "local" or bool(
                r["local_path"] and str(r["local_path"]).strip()
            )
            ak = normalize_artist_key(str(r["artist"]))
            weight = 0.0
            if is_local:
                weight += float(local_weight)
            if has_liked_artists and tid in liked_artist_weights:
                weight += liked_artist_weights[tid]
            is_liked_track = has_liked_tracks and tid in liked_track_norm
            if is_liked_track:
                weight += float(liked_track_weight)
            if weight > 0.0:
                s_ids.append(tid)
                s_weights.append(weight)
                s_artists.append(ak)
                s_exempt.append(is_liked_track)
        return s_ids, s_weights, s_artists, s_exempt

    async def _get_or_compute_taste_clusters(
        self,
        *,
        mode: Literal["local", "liked", "both"] = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        liked_track_ids: frozenset[str] = frozenset(),
        liked_weight: float = 2.0,
        local_weight: float = 1.0,
        liked_track_weight: float = 3.0,
        seed_artist: str | None = None,
        _engine: Literal["maest", "muq_mulan"] | None = None,
        _vec_store: LanceDBClient | None = None,
    ) -> TasteProfile:
        """Return cached multi-cluster ``TasteProfile`` fitted via ``SklearnTasteEngine``."""
        await self._sync_catalog_revision()
        if _engine is None or _vec_store is None:
            engine, vec_store = await self._resolve_taste_backend()
        else:
            engine, vec_store = _engine, _vec_store
        if vec_store is None:
            return TasteProfile(clusters=(), seed_count=0)
        clean_seed_artist = seed_artist.strip() if seed_artist else ""
        liked_track_norm = frozenset(
            tid.strip() for tid in liked_track_ids if tid and tid.strip()
        )
        cache_key = (
            engine,
            mode,
            frozenset(liked_artist_keys),
            liked_track_norm,
            float(liked_weight),
            float(local_weight),
            float(liked_track_weight),
            normalize_artist_key(clean_seed_artist) if clean_seed_artist else "",
        )
        epoch = self._cache_epoch
        cached = self._taste_profile_cache.get(cache_key)
        if cached is not None:
            return cached

        seed_ids, seed_weights, seed_artists, seed_exempt = (
            await self._select_taste_seeds(
                mode=mode,
                liked_artist_keys=liked_artist_keys,
                liked_track_ids=liked_track_norm,
                liked_weight=liked_weight,
                local_weight=local_weight,
                liked_track_weight=liked_track_weight,
                seed_artist=seed_artist,
                engine=engine,
            )
        )
        if not seed_ids:
            empty = TasteProfile(clusters=(), seed_count=0)
            if epoch == self._cache_epoch:
                self._taste_profile_cache[cache_key] = empty
            return empty

        vec_map = await vec_store.fetch_seed_vectors(seed_ids, batch_size=500)
        present_vecs: list[tuple[float, ...]] = []
        present_weights: list[float] = []
        present_artists: list[str] = []
        present_exempt: list[bool] = []
        for tid, w, ak, ex in zip(
            seed_ids, seed_weights, seed_artists, seed_exempt, strict=True
        ):
            vec = vec_map.get(tid)
            if vec is not None:
                present_vecs.append(vec)
                present_weights.append(w)
                present_artists.append(ak)
                present_exempt.append(ex)

        if not present_vecs:
            empty = TasteProfile(clusters=(), seed_count=0)
            if epoch == self._cache_epoch:
                self._taste_profile_cache[cache_key] = empty
            return empty

        if len(present_vecs) >= 8:
            profile = await asyncio.to_thread(
                self._taste_engine.fit_profile,
                present_vecs,
                weights=present_weights,
                artist_keys=present_artists,
                exempt_artist_cap_mask=present_exempt,
            )
        else:
            profile = self._taste_engine.fit_profile(
                present_vecs,
                weights=present_weights,
                artist_keys=present_artists,
                exempt_artist_cap_mask=present_exempt,
            )
        if epoch == self._cache_epoch:
            self._taste_profile_cache[cache_key] = profile
        return profile

    async def get_track_taste_ranking(
        self,
        *,
        mode: Literal["local", "liked", "both"] = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        liked_track_ids: frozenset[str] = frozenset(),
        genre: str | None = None,
        style_filter: str | None = None,
        source: str | None = None,
        liked_weight: float = 2.0,
        local_weight: float = 1.0,
        liked_track_weight: float = 3.0,
        max_per_artist: int = 0,
        hide_heard: bool = False,
        exclude_local: bool = False,
        bpm_min: float | None = None,
        bpm_max: float | None = None,
        seed_artist: str | None = None,
        exclude_liked_artists: bool = False,
        diversity: float = 0.0,
        _engine: Literal["maest", "muq_mulan"] | None = None,
        _vec_store: LanceDBClient | None = None,
    ) -> dict[str, float]:
        """Rank embedded catalog tracks against the multi-cluster taste profile."""
        if (
            liked_weight < 0.0
            or local_weight < 0.0
            or not math.isfinite(liked_track_weight)
            or liked_track_weight < 0.0
        ):
            raise ValueError("taste weights must be >= 0")
        if max_per_artist < 0:
            raise ValueError("max_per_artist must be >= 0")
        if bpm_min is not None and bpm_max is not None and bpm_min > bpm_max:
            raise ValueError("bpm_min must be <= bpm_max")
        if not math.isfinite(float(diversity)) or diversity < 0.0:
            raise ValueError("diversity must be >= 0")

        if _engine is None or _vec_store is None:
            await self._sync_catalog_revision()
            engine, vec_store = await self._resolve_taste_backend()
        else:
            engine, vec_store = _engine, _vec_store
        if vec_store is None:
            return {}
        embedded_col = "maest_embedded" if engine == "maest" else "muq_mulan_embedded"

        liked_track_norm = frozenset(
            tid.strip() for tid in liked_track_ids if tid and tid.strip()
        )
        clean_genre = genre.strip() if genre and genre.strip() else None
        clean_style = (
            style_filter.strip() if style_filter and style_filter.strip() else None
        )
        clean_source = source.strip() if source and source.strip() else None
        clean_seed_artist = (
            normalize_artist_key(seed_artist.strip())
            if seed_artist and seed_artist.strip()
            else ""
        )
        epoch = self._cache_epoch
        ranking_cache_key = (
            engine,
            mode,
            frozenset(liked_artist_keys),
            liked_track_norm,
            clean_genre.casefold() if clean_genre else None,
            clean_style.casefold() if clean_style else None,
            clean_source.casefold() if clean_source else None,
            float(liked_weight),
            float(local_weight),
            float(liked_track_weight),
            int(max_per_artist),
            bool(hide_heard),
            bool(exclude_local),
            float(bpm_min) if bpm_min is not None else None,
            float(bpm_max) if bpm_max is not None else None,
            clean_seed_artist,
            bool(exclude_liked_artists),
            float(diversity),
        )
        cached_ranking = self._track_taste_ranking_cache.get(ranking_cache_key)
        if cached_ranking is not None:
            return dict(cached_ranking)

        profile = await self._get_or_compute_taste_clusters(
            mode=mode,
            liked_artist_keys=liked_artist_keys,
            liked_track_ids=liked_track_norm,
            liked_weight=liked_weight,
            local_weight=local_weight,
            liked_track_weight=liked_track_weight,
            seed_artist=seed_artist,
            _engine=engine,
            _vec_store=vec_store,
        )
        if profile.is_empty:
            return {}

        clauses = [f"{embedded_col} = 1", _NOT_BLACKLISTED_SQL]
        params: list[Any] = []
        if clean_genre is not None:
            clauses.append("LOWER(genre) = LOWER(?)")
            params.append(clean_genre)
        if clean_style is not None:
            clauses.append(
                f"EXISTS (SELECT 1 FROM {_STYLE_TAGS_JSON_EACH_SQL} "
                "WHERE je.type = 'text' AND TRIM(je.value) != '' "
                "AND LOWER(TRIM(je.value)) = LOWER(?))"
            )
            params.append(clean_style)
        if clean_source is not None:
            clauses.append("LOWER(source) = LOWER(?)")
            params.append(clean_source)
        if bpm_min is not None:
            clauses.append("bpm IS NOT NULL AND bpm >= ?")
            params.append(bpm_min)
        if bpm_max is not None:
            clauses.append("bpm IS NOT NULL AND bpm <= ?")
            params.append(bpm_max)
        if hide_heard:
            clauses.append("is_heard = 0")
        if exclude_local:
            clauses.append(f"NOT {_HAS_LOCAL_SQL}")

        liked_norm = (
            frozenset(
                k
                for k in (
                    normalize_artist_key(k)
                    for k in liked_artist_keys
                    if k and k.strip()
                )
                if k
            )
            if exclude_liked_artists
            else frozenset()
        )
        excluded_liked_track_ids = (
            liked_track_norm if exclude_liked_artists else frozenset()
        )
        need_artist = max_per_artist > 0 or bool(liked_norm)
        select_cols = "id, artist" if need_artist else "id"
        candidate_rows = await self._sqlite.fetchall(
            f"SELECT {select_cols} FROM tracks WHERE {' AND '.join(clauses)}",
            tuple(params),
        )
        if not candidate_rows:
            return {}

        candidates: set[str] = set()
        artist_by_tid: dict[str, str] = {}
        for r in candidate_rows:
            tid = str(r["id"])
            if excluded_liked_track_ids and tid in excluded_liked_track_ids:
                continue
            if need_artist:
                art = str(r["artist"])
                if liked_norm and normalize_artist_key(art) in liked_norm:
                    continue
                if max_per_artist > 0:
                    artist_by_tid[tid] = art
            candidates.add(tid)

        if not candidates:
            return {}

        cand_ids, cand_mat = await vec_store.scan_vectors_matrix(
            candidates, batch_size=2048
        )
        if not cand_ids:
            return {}

        if len(cand_ids) >= 256 or diversity > 0.0:
            ranked = await asyncio.to_thread(
                self._taste_engine.rank_candidates,
                profile,
                cand_ids,
                cand_mat,
                diversity=diversity,
            )
        else:
            ranked = self._taste_engine.rank_candidates(
                profile,
                cand_ids,
                cand_mat,
                diversity=diversity,
            )

        if max_per_artist <= 0:
            result = ranked
        else:
            # Preserve ranked insertion order (MMR order when diversity > 0, descending score when 0)
            seen_per_artist: dict[str, int] = {}
            capped: dict[str, float] = {}
            for tid, pct in ranked.items():
                artist_key = normalize_artist_key(artist_by_tid.get(tid, ""))
                if seen_per_artist.get(artist_key, 0) >= max_per_artist:
                    continue
                seen_per_artist[artist_key] = seen_per_artist.get(artist_key, 0) + 1
                capped[tid] = pct
            result = capped
        if epoch == self._cache_epoch:
            self._track_taste_ranking_cache[ranking_cache_key] = tuple(result.items())
        return result

    async def find_taste_matches(
        self,
        *,
        mode: Literal["local", "liked", "both"] = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        liked_track_ids: frozenset[str] = frozenset(),
        genre: str | None = None,
        style_filter: str | None = None,
        source: str | None = None,
        liked_weight: float = 2.0,
        local_weight: float = 1.0,
        liked_track_weight: float = 3.0,
        max_per_artist: int = 0,
        hide_heard: bool = False,
        exclude_local: bool = False,
        bpm_min: float | None = None,
        bpm_max: float | None = None,
        seed_artist: str | None = None,
        limit: int = 50,
        approx: bool = False,
        exclude_liked_artists: bool = False,
        diversity: float = 0.0,
    ) -> Sequence[tuple[str, float]]:
        """Return up to ``limit`` (track_id, similarity_percent) taste matches."""
        if (
            liked_weight < 0.0
            or local_weight < 0.0
            or not math.isfinite(liked_track_weight)
            or liked_track_weight < 0.0
        ):
            raise ValueError("taste weights must be >= 0")
        if max_per_artist < 0:
            raise ValueError("max_per_artist must be >= 0")
        if bpm_min is not None and bpm_max is not None and bpm_min > bpm_max:
            raise ValueError("bpm_min must be <= bpm_max")
        if not math.isfinite(float(diversity)) or diversity < 0.0:
            raise ValueError("diversity must be >= 0")
        if limit <= 0:
            return ()

        await self._sync_catalog_revision()
        engine, vec_store = await self._resolve_taste_backend()
        if vec_store is None:
            return ()
        liked_track_norm = frozenset(
            tid.strip() for tid in liked_track_ids if tid and tid.strip()
        )
        clean_style = (
            style_filter.strip() if style_filter and style_filter.strip() else None
        )
        if not approx:
            scores = await self.get_track_taste_ranking(
                mode=mode,
                liked_artist_keys=liked_artist_keys,
                liked_track_ids=liked_track_norm,
                genre=genre,
                style_filter=clean_style,
                source=source,
                liked_weight=liked_weight,
                local_weight=local_weight,
                liked_track_weight=liked_track_weight,
                max_per_artist=max_per_artist,
                hide_heard=hide_heard,
                exclude_local=exclude_local,
                bpm_min=bpm_min,
                bpm_max=bpm_max,
                seed_artist=seed_artist,
                exclude_liked_artists=exclude_liked_artists,
                diversity=diversity,
                _engine=engine,
                _vec_store=vec_store,
            )
            if diversity > 0.0:
                return tuple(list(scores.items())[:limit])
            ordered = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
            return tuple(ordered[:limit])

        profile = await self._get_or_compute_taste_clusters(
            mode=mode,
            liked_artist_keys=liked_artist_keys,
            liked_track_ids=liked_track_norm,
            liked_weight=liked_weight,
            local_weight=local_weight,
            liked_track_weight=liked_track_weight,
            seed_artist=seed_artist,
            _engine=engine,
            _vec_store=vec_store,
        )
        if profile.is_empty:
            return ()

        clean_genre = genre.strip() if genre and genre.strip() else None
        clean_source = source.strip() if source and source.strip() else None
        search_filter = SearchFilter(
            limit=limit,
            bpm_min=bpm_min,
            bpm_max=bpm_max,
            genre_filter=clean_genre,
            style_filter=clean_style,
            exclude_heard=hide_heard,
            source_filter=clean_source,
        )
        heard_ids = await self.get_heard_ids() if hide_heard else frozenset()
        where = self._vector_where(search_filter, heard_ids)
        blocked_artists, blocked_tracks = await self._blocked_keys()
        liked_norm = (
            frozenset(
                k
                for k in (
                    normalize_artist_key(k)
                    for k in liked_artist_keys
                    if k and k.strip()
                )
                if k
            )
            if exclude_liked_artists
            else frozenset()
        )
        excluded_liked_track_ids = (
            liked_track_norm if exclude_liked_artists else frozenset()
        )
        needs_post_filter = bool(
            clean_genre
            or clean_style
            or clean_source
            or hide_heard
            or exclude_local
            or liked_norm
            or excluded_liked_track_ids
            or blocked_artists
            or blocked_tracks
            or max_per_artist > 0
            or diversity > 0.0
        )
        candidate_limit = (
            min(RERANK_MAX_CANDIDATES, max(limit * 8, 200))
            if needs_post_filter
            else limit
        )
        if hide_heard and len(heard_ids) > _MAX_INLINE_HEARD_IDS:
            candidate_limit = min(
                RERANK_MAX_CANDIDATES, max(limit * 8, 200) + len(heard_ids)
            )

        per_cluster_maps: list[dict[str, float]] = []
        for cluster in profile.clusters:
            probe_matches = await vec_store.search(
                cluster.centroid, limit=candidate_limit, where=where
            )
            per_cluster_maps.append(
                {
                    m.track_id: round(max(0.0, min(1.0, m.similarity)) * 100.0, 1)
                    for m in probe_matches
                }
            )

        combined = self._taste_engine.combine_cluster_scores(profile, per_cluster_maps)
        if not combined:
            return ()

        ordered_candidates = sorted(
            combined.items(), key=lambda kv: kv[1], reverse=True
        )
        tracks = await self.get_many([tid for tid, _ in ordered_candidates])
        by_id = {t.id: t for t in tracks}

        eligible_scores: dict[str, float] = {}
        for tid, pct in ordered_candidates:
            track = by_id.get(tid)
            if track is None:
                continue
            akey = normalize_artist_key(track.artist)
            if akey in blocked_artists:
                continue
            if (
                blocked_tracks
                and normalize_track_key(track.artist, track.title) in blocked_tracks
            ):
                continue
            if exclude_local and (
                track.source == "local"
                or bool(track.local_path and track.local_path.strip())
            ):
                continue
            if excluded_liked_track_ids and tid in excluded_liked_track_ids:
                continue
            if liked_norm and akey in liked_norm:
                continue
            if not search_filter.matches(track, heard_ids):
                continue
            eligible_scores[tid] = pct

        if not eligible_scores:
            return ()

        if diversity > 0.0 and len(eligible_scores) > 1:
            shortlist_ids = list(eligible_scores)[:250]
            cand_vecs = await vec_store.fetch_seed_vectors(
                shortlist_ids, batch_size=250
            )
            eligible_scores = self._taste_engine.rerank_mmr(
                eligible_scores, cand_vecs, diversity=diversity
            )

        seen_per_artist: dict[str, int] = {}
        results: list[tuple[str, float]] = []
        for tid, pct in eligible_scores.items():
            if max_per_artist > 0:
                akey = normalize_artist_key(by_id[tid].artist)
                if seen_per_artist.get(akey, 0) >= max_per_artist:
                    continue
                seen_per_artist[akey] = seen_per_artist.get(akey, 0) + 1
            results.append((tid, pct))
            if len(results) >= limit:
                break
        return tuple(results)

    async def get_artist_taste_scores_with_counts(
        self,
        *,
        mode: Literal["local", "liked", "both"] = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        liked_track_ids: frozenset[str] = frozenset(),
        liked_track_weight: float = 3.0,
        _engine: Literal["maest", "muq_mulan"] | None = None,
        _vec_store: LanceDBClient | None = None,
    ) -> tuple[dict[str, tuple[float, int]], int]:
        """Compute top-50% representative taste match AND kept-track count per artist."""
        if not math.isfinite(liked_track_weight) or liked_track_weight < 0.0:
            raise ValueError("liked_track_weight must be >= 0")
        await self._sync_catalog_revision()
        if _engine is None or _vec_store is None:
            engine, vec_store = await self._resolve_taste_backend()
        else:
            engine, vec_store = _engine, _vec_store
        if vec_store is None:
            return ({}, 0)
        liked_track_norm = frozenset(
            tid.strip() for tid in liked_track_ids if tid and tid.strip()
        )
        cache_key = (
            engine,
            mode,
            frozenset(liked_artist_keys),
            liked_track_norm,
            float(liked_track_weight),
        )
        epoch = self._cache_epoch
        cached = self._taste_scores_with_counts_cache.get(cache_key)
        if cached is not None:
            return cached

        profile = await self._get_or_compute_taste_clusters(
            mode=mode,
            liked_artist_keys=liked_artist_keys,
            liked_track_ids=liked_track_norm,
            liked_track_weight=liked_track_weight,
            _engine=engine,
            _vec_store=vec_store,
        )
        if profile.is_empty or profile.seed_count == 0:
            result: tuple[dict[str, tuple[float, int]], int] = ({}, 0)
            if epoch == self._cache_epoch:
                self._taste_scores_cache[cache_key] = ({}, 0)
                self._taste_scores_with_counts_cache[cache_key] = result
            return result

        per_cluster = [
            await vec_store.compute_similarity_to_vector(cluster.centroid)
            for cluster in profile.clusters
        ]
        track_scores = self._taste_engine.combine_cluster_scores(profile, per_cluster)
        if not track_scores:
            result = ({}, profile.seed_count)
            if epoch == self._cache_epoch:
                self._taste_scores_cache[cache_key] = ({}, profile.seed_count)
                self._taste_scores_with_counts_cache[cache_key] = result
            return result

        embedded_col = "maest_embedded" if engine == "maest" else "muq_mulan_embedded"
        embedded_rows = await self._sqlite.fetchall(
            f"SELECT id, artist, title, duration_sec FROM tracks WHERE {embedded_col} = 1 AND {_NOT_BLACKLISTED_SQL}"
        )
        artist_pairs_accum: dict[str, list[tuple[float, bool]]] = {}
        for r in embedded_rows:
            tid = str(r["id"])
            if tid in track_scores:
                dur = (
                    float(r["duration_sec"])
                    if r["duration_sec"] is not None
                    else None
                )
                non_core = is_non_core_taste_variant(str(r["title"] or ""), dur)
                artist_pairs_accum.setdefault(str(r["artist"]), []).append(
                    (track_scores[tid], non_core)
                )

        artist_taste_scores: dict[str, float] = {}
        artist_taste_with_counts: dict[str, tuple[float, int]] = {}
        for artist, pairs in artist_pairs_accum.items():
            if pairs:
                core_scores = [s for s, non_core in pairs if not non_core]
                kept_scores = core_scores if core_scores else [s for s, _ in pairs]
                rep_pct = compute_representative_artist_score(kept_scores)
                artist_taste_scores[artist] = rep_pct
                artist_taste_with_counts[artist] = (rep_pct, len(kept_scores))

        result = (artist_taste_with_counts, profile.seed_count)
        if epoch == self._cache_epoch:
            self._taste_scores_cache[cache_key] = (
                artist_taste_scores,
                profile.seed_count,
            )
            self._taste_scores_with_counts_cache[cache_key] = result
        return result

    async def get_artist_taste_scores(
        self,
        *,
        mode: Literal["local", "liked", "both"] = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        liked_track_ids: frozenset[str] = frozenset(),
        liked_track_weight: float = 3.0,
    ) -> tuple[dict[str, float], int]:
        """Compute top-50% representative taste match percentage per artist."""
        if not math.isfinite(liked_track_weight) or liked_track_weight < 0.0:
            raise ValueError("liked_track_weight must be >= 0")
        await self._sync_catalog_revision()
        engine, vec_store = await self._resolve_taste_backend()
        liked_track_norm = frozenset(
            tid.strip() for tid in liked_track_ids if tid and tid.strip()
        )
        cache_key = (
            engine,
            mode,
            frozenset(liked_artist_keys),
            liked_track_norm,
            float(liked_track_weight),
        )
        cached = self._taste_scores_cache.get(cache_key)
        if cached is not None:
            return cached

        with_counts, seed_count = await self.get_artist_taste_scores_with_counts(
            mode=mode,
            liked_artist_keys=liked_artist_keys,
            liked_track_ids=liked_track_norm,
            liked_track_weight=liked_track_weight,
            _engine=engine,
            _vec_store=vec_store,
        )
        return ({artist: pair[0] for artist, pair in with_counts.items()}, seed_count)

    async def get_artists_with_planned_set_tracks(self) -> frozenset[str]:
        rows = await self._sqlite.fetchall(
            """
            SELECT DISTINCT t.artist
            FROM planned_set_tracks pst
            JOIN tracks t ON t.id = pst.track_id
            """
        )
        return frozenset(normalize_artist_key(str(r["artist"])) for r in rows)

    async def get_planned_set_track_ids(self) -> frozenset[str]:
        rows = await self._sqlite.fetchall(
            "SELECT DISTINCT track_id FROM planned_set_tracks"
        )
        return frozenset(str(r["track_id"]) for r in rows)

    async def count_tracks_by_normalized_keys(
        self, norm_keys: Sequence[str]
    ) -> dict[str, int]:
        wanted = set(norm_keys)
        counts: dict[str, int] = {k: 0 for k in wanted}
        if not wanted:
            return counts
        rows = await self._sqlite.fetchall(
            "SELECT artist, COUNT(*) AS cnt FROM tracks GROUP BY artist"
        )
        for row in rows:
            nk = normalize_artist_key(str(row["artist"]))
            if nk in counts:
                counts[nk] += int(row["cnt"] or 0)
        return counts

    async def count_tracks_by_artists(self, artists: Sequence[str]) -> dict[str, int]:
        unique_artists = list(dict.fromkeys(a for a in artists if a))
        counts: dict[str, int] = {a: 0 for a in unique_artists}
        if not unique_artists:
            return counts
        for start in range(0, len(unique_artists), 800):
            chunk = unique_artists[start : start + 800]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"SELECT artist, COUNT(*) AS cnt FROM tracks WHERE artist IN ({placeholders}) GROUP BY artist",
                tuple(chunk),
            )
            for row in rows:
                counts[str(row["artist"])] = int(row["cnt"] or 0)
        return counts

    @staticmethod
    async def _find_existing(
        connection: Any, row: dict[str, Any]
    ) -> tuple[str, bool] | None:
        itunes_id = row["itunes_track_id"]
        if itunes_id is not None:
            query = (
                "SELECT id, itunes_track_id FROM tracks "
                "WHERE normalized_key = ? OR itunes_track_id = ? LIMIT 1"
            )
            parameters = (row["normalized_key"], itunes_id)
        else:
            query = (
                "SELECT id, itunes_track_id FROM tracks WHERE normalized_key = ? LIMIT 1"
            )
            parameters = (row["normalized_key"],)
        async with connection.execute(query, parameters) as cursor:
            existing = await cursor.fetchone()
        if existing is None:
            return None
        return str(existing["id"]), existing["itunes_track_id"] is not None

    @staticmethod
    def _upsert_parameters(row: dict[str, Any]) -> tuple[Any, ...]:
        return (
            row["id"],
            row["itunes_track_id"],
            row["title"],
            row["artist"],
            row["normalized_key"],
            row["album"],
            row["genre"],
            row["duration_sec"],
            row["release_year"],
            row["preview_url"],
            row["artwork_url"],
            row["store_url"],
            row["bpm"],
            row["camelot_key"],
            row["is_embedded"],
            row["source"],
            row["external_id"],
            row["isrc"],
            row.get("local_path"),
            row.get("embed_source"),
            row.get("muq_mulan_embedded", 0),
            row.get("muq_embed_source"),
        )

    @staticmethod
    def _vector_where(
        search_filter: SearchFilter,
        heard_ids: frozenset[str],
    ) -> str | None:
        clauses: list[str] = []
        if search_filter.bpm_min is not None:
            clauses.append(f"bpm >= {search_filter.bpm_min}")
        if search_filter.bpm_max is not None:
            clauses.append(f"bpm <= {search_filter.bpm_max}")
        if search_filter.camelot_keys:
            keys = ", ".join(
                "'" + key.notation.replace("'", "''") + "'"
                for key in search_filter.camelot_keys
            )
            key_clause = f"camelot_key IN ({keys})"
            if search_filter.include_unknown_key:
                key_clause = f"({key_clause} OR camelot_key IS NULL)"
            clauses.append(key_clause)
        if search_filter.genre_filter is not None:
            genre = search_filter.genre_filter.replace("'", "''")
            clauses.append(f"lower(genre) = lower('{genre}')")
        if (
            search_filter.exclude_heard
            and heard_ids
            and len(heard_ids) <= _MAX_INLINE_HEARD_IDS
        ):
            ids = ", ".join(
                "'" + track_id.replace("'", "''") + "'" for track_id in heard_ids
            )
            clauses.append(f"id NOT IN ({ids})")
        return " AND ".join(clauses) if clauses else None


__all__ = ["HybridTrackRepository"]
