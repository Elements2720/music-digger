"""Analytics, taste-scoring, and artist summary query mixin for HybridTrackRepository."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from domain.entities.analytics import (
    ArtistSummary,
    BpmBucketStat,
    CatalogAnalytics,
    GenreStat,
    IndexQueueArtistItem,
    IndexQueueArtistTracksResult,
    IndexQueuePreviewResult,
    KeyStat,
    SimilarArtistMatch,
    SourceStat,
    StyleStat,
)
from domain.genres import genre_matches_token_or_family
from domain.interfaces.repositories import CleanupTrackRef
from domain.taste_hygiene import (
    build_hygienic_artist_seed_weights,
    compute_representative_artist_score,
    is_non_core_taste_variant,
)
from domain.value_objects.audio_features import EmbeddingVector

from ..normalization import normalize_artist_key

LOGGER = logging.getLogger(__name__)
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


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _split_unit_sep_unique(encoded: Any) -> tuple[str, ...]:
    if not encoded:
        return ()
    return tuple(
        dict.fromkeys(
            part.strip() for part in str(encoded).split("\x1f") if part.strip()
        )
    )


class TrackAnalyticsQueriesMixin:
    """Cohesive SQLite/LanceDB read-analytics and cleanup summary queries."""

    async def list_cleanup_track_refs_page(
        self,
        artists: Sequence[str],
        *,
        limit: int = 1000,
        offset: int = 0,
    ) -> Sequence[CleanupTrackRef]:
        if limit <= 0 or not artists:
            return ()
        sorted_artists = sorted(dict.fromkeys(a for a in artists if a))
        if len(sorted_artists) <= 900:
            placeholders = ", ".join("?" for _ in sorted_artists)
            rows = await self._sqlite.fetchall(
                f"""
                SELECT id, artist, is_embedded
                FROM tracks
                WHERE artist IN ({placeholders})
                ORDER BY artist ASC, id ASC
                LIMIT ? OFFSET ?
                """,
                (*sorted_artists, limit, offset),
            )
            return tuple(
                CleanupTrackRef(
                    track_id=str(r["id"]),
                    artist=str(r["artist"]),
                    is_embedded=bool(r["is_embedded"]),
                )
                for r in rows
            )
        # For >900 artists, stream chunk-by-chunk in sorted artist order
        collected: list[CleanupTrackRef] = []
        skipped = 0
        for start in range(0, len(sorted_artists), 900):
            chunk = sorted_artists[start : start + 900]
            placeholders = ", ".join("?" for _ in chunk)
            count_row = await self._sqlite.fetchone(
                f"SELECT COUNT(*) AS cnt FROM tracks WHERE artist IN ({placeholders})",
                tuple(chunk),
            )
            chunk_total = int(count_row["cnt"]) if count_row is not None else 0
            if skipped + chunk_total <= offset:
                skipped += chunk_total
                continue
            local_offset = max(0, offset - skipped)
            needed = limit - len(collected)
            rows = await self._sqlite.fetchall(
                f"""
                SELECT id, artist, is_embedded
                FROM tracks
                WHERE artist IN ({placeholders})
                ORDER BY artist ASC, id ASC
                LIMIT ? OFFSET ?
                """,
                (*chunk, needed, local_offset),
            )
            for r in rows:
                collected.append(
                    CleanupTrackRef(
                        track_id=str(r["id"]),
                        artist=str(r["artist"]),
                        is_embedded=bool(r["is_embedded"]),
                    )
                )
            skipped += chunk_total
            if len(collected) >= limit:
                break
        return tuple(collected)

    async def delete_vectors_by_ids(self, track_ids: Sequence[str]) -> int:
        if not track_ids:
            return 0
        if self._vectors is not None:
            await self._vectors.delete_ids(track_ids)
        if self._muq_large_vectors is not None:
            await self._muq_large_vectors.delete_ids(track_ids)
        if self._maest_vectors is not None:
            await self._maest_vectors.delete_ids(track_ids)
        self._bump_vector_epoch()
        self._invalidate_taste_cache()
        return len(track_ids)

    async def get_cleanup_track_refs_by_ids(
        self, track_ids: Sequence[str]
    ) -> dict[str, CleanupTrackRef]:
        ids = list(dict.fromkeys(track_ids))
        if not ids:
            return {}
        out: dict[str, CleanupTrackRef] = {}
        for start in range(0, len(ids), 900):
            chunk = ids[start : start + 900]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"SELECT id, artist, is_embedded FROM tracks WHERE id IN ({placeholders})",
                tuple(chunk),
            )
            for r in rows:
                tid = str(r["id"])
                out[tid] = CleanupTrackRef(
                    track_id=tid,
                    artist=str(r["artist"]),
                    is_embedded=bool(r["is_embedded"]),
                )
        return out

    async def get_artist_taste_scores_for_artists(
        self,
        artist_names: Sequence[str],
        *,
        mode: Literal["local", "liked", "both"] = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        liked_track_ids: frozenset[str] = frozenset(),
        liked_track_weight: float = 3.0,
        track_batch_size: int = 500,
    ) -> dict[str, float]:
        """Compute top-50% representative taste scores for ``artist_names`` in bounded track batches."""
        if not math.isfinite(liked_track_weight) or liked_track_weight < 0.0:
            raise ValueError("liked_track_weight must be >= 0")
        await self._sync_catalog_revision()
        names = list(dict.fromkeys(a for a in artist_names if a))
        if not names:
            return {}

        engine, vec_store = await self._resolve_taste_backend()
        if vec_store is None:
            return {}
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
            cached_scores, _ = cached
            return {name: cached_scores[name] for name in names if name in cached_scores}

        profile = await self._get_or_compute_taste_clusters(
            mode=mode,
            liked_artist_keys=liked_artist_keys,
            liked_track_ids=liked_track_norm,
            liked_track_weight=liked_track_weight,
            _engine=engine,
            _vec_store=vec_store,
        )
        if profile.is_empty or profile.seed_count == 0:
            return {}

        batch_limit = max(1, track_batch_size)
        accum: dict[str, list[tuple[float, bool]]] = {}
        batch_ids: list[str] = []
        batch_meta_by_tid: dict[str, tuple[str, bool]] = {}

        async def _flush_batch() -> None:
            if not batch_ids:
                return
            ids_copy = list(batch_ids)
            meta_copy = dict(batch_meta_by_tid)
            batch_ids.clear()
            batch_meta_by_tid.clear()
            per_cluster = [
                await vec_store.score_track_ids_against_vector(
                    cluster.centroid, ids_copy, batch_size=batch_limit
                )
                for cluster in profile.clusters
            ]
            track_scores = self._taste_engine.combine_cluster_scores(
                profile, per_cluster
            )
            for tid, pct in track_scores.items():
                meta = meta_copy.get(tid)
                if meta is not None:
                    artist, non_core = meta
                    accum.setdefault(artist, []).append((pct, non_core))

        embedded_col = "maest_embedded" if engine == "maest" else "muq_mulan_embedded"
        for start in range(0, len(names), 900):
            chunk = names[start : start + 900]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"SELECT id, artist, title, duration_sec FROM tracks WHERE {embedded_col} = 1 AND artist IN ({placeholders}) AND {_NOT_BLACKLISTED_SQL}",
                tuple(chunk),
            )
            for row in rows:
                tid = str(row["id"])
                dur = (
                    float(row["duration_sec"])
                    if row["duration_sec"] is not None
                    else None
                )
                non_core = is_non_core_taste_variant(str(row["title"] or ""), dur)
                batch_ids.append(tid)
                batch_meta_by_tid[tid] = (str(row["artist"]), non_core)
                if len(batch_ids) >= batch_limit:
                    await _flush_batch()

        await _flush_batch()
        out: dict[str, float] = {}
        for artist, pairs in accum.items():
            if pairs:
                core_scores = [s for s, non_core in pairs if not non_core]
                kept_scores = core_scores if core_scores else [s for s, _ in pairs]
                out[artist] = compute_representative_artist_score(kept_scores)
        return out

    async def _load_artist_catalog_stats(
        self, artist_keys: Sequence[str]
    ) -> dict[str, tuple[int, int, int]]:
        """Return ``{artist_key: (total_cnt, embedded_cnt, local_cnt)}`` in 900-key chunks."""
        unique_keys = list(dict.fromkeys(k for k in artist_keys if k))
        if not unique_keys:
            return {}
        stats: dict[str, tuple[int, int, int]] = {}
        for start in range(0, len(unique_keys), 900):
            chunk = unique_keys[start : start + 900]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"""
                SELECT
                    substr(normalized_key, 1, instr(normalized_key, '|') - 1) AS ak,
                    COUNT(*) AS total_cnt,
                    SUM(CASE WHEN is_embedded = 1 THEN 1 ELSE 0 END) AS embedded_cnt,
                    SUM(CASE WHEN {_HAS_LOCAL_SQL} THEN 1 ELSE 0 END) AS local_cnt
                FROM tracks
                WHERE instr(normalized_key, '|') > 1
                  AND substr(normalized_key, 1, instr(normalized_key, '|') - 1) IN ({placeholders})
                GROUP BY ak
                """,
                tuple(chunk),
            )
            for row in rows:
                stats[str(row["ak"])] = (
                    int(row["total_cnt"] or 0),
                    int(row["embedded_cnt"] or 0),
                    int(row["local_cnt"] or 0),
                )
        return stats

    async def preview_index_queue(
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
        artist_limit: int = 50,
        artist_offset: int = 0,
        artist_query: str | None = None,
    ) -> IndexQueuePreviewResult:
        """Return dry-run track/artist counts and per-artist breakdown for indexing."""
        if artist_limit < 0:
            raise ValueError("artist_limit must not be negative")
        if artist_offset < 0:
            raise ValueError("artist_offset must not be negative")
        entries = await self._query_scoped_index_candidates(
            limit=limit,
            max_failures=max_failures,
            reindex=reindex,
            local_upgrade_only=local_upgrade_only,
            maest_backfill_only=maest_backfill_only,
            muq_backfill_only=muq_backfill_only,
            artists=artists,
            liked_only=liked_only,
            prioritize_liked=prioritize_liked,
            liked_artist_keys=liked_artist_keys,
            min_year=min_year,
            allowed_genres=allowed_genres,
            electronic_only=electronic_only,
            allow_missing_genre=allow_missing_genre,
        )
        if not entries:
            return IndexQueuePreviewResult(0, 0, (), matched_artists=0)

        # Aggregate per normalized artist key preserving first-seen display name
        buckets: dict[str, list[Any]] = {}
        for _tid, artist_display, is_liked in entries:
            ak = normalize_artist_key(artist_display) or artist_display.casefold()
            existing = buckets.get(ak)
            if existing is None:
                buckets[ak] = [artist_display, 1, is_liked]
            else:
                existing[1] += 1
                existing[2] = bool(existing[2] or is_liked)

        keyed_items = [
            (ak, str(bucket[0]), int(bucket[1]), bool(bucket[2]))
            for ak, bucket in buckets.items()
        ]
        if prioritize_liked:
            keyed_items.sort(
                key=lambda item: (not item[3], -item[2], item[1].casefold())
            )
        else:
            keyed_items.sort(
                key=lambda item: (-item[2], not item[3], item[1].casefold())
            )

        total_tracks = len(entries)
        total_artists = len(keyed_items)

        raw_query = artist_query.strip() if artist_query else ""
        if raw_query:
            q_fold = raw_query.casefold()
            q_norm = normalize_artist_key(raw_query)
            q_compact = q_norm.replace(" ", "")
            filtered_items = [
                item
                for item in keyed_items
                if (
                    q_fold in item[1].casefold()
                    or (q_norm and q_norm in item[0])
                    or (q_compact and q_compact in item[0].replace(" ", ""))
                )
            ]
        else:
            filtered_items = keyed_items

        matched_artists = len(filtered_items)
        page_items = (
            filtered_items[artist_offset : artist_offset + artist_limit]
            if artist_limit > 0
            else []
        )
        stats_by_key = (
            await self._load_artist_catalog_stats([item[0] for item in page_items])
            if page_items
            else {}
        )
        sliced: list[IndexQueueArtistItem] = []
        for ak, display, count, is_liked in page_items:
            catalog_cnt, embedded_cnt, local_cnt = stats_by_key.get(ak, (0, 0, 0))
            sliced.append(
                IndexQueueArtistItem(
                    artist=display,
                    track_count=count,
                    is_liked=is_liked,
                    catalog_track_count=catalog_cnt,
                    embedded_track_count=embedded_cnt,
                    local_track_count=local_cnt,
                )
            )
        return IndexQueuePreviewResult(
            total_tracks=total_tracks,
            total_artists=total_artists,
            artists=tuple(sliced),
            matched_artists=matched_artists,
        )

    async def preview_index_queue_artist_tracks(
        self,
        *,
        artist: str,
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
        track_limit: int = 100,
        track_offset: int = 0,
    ) -> IndexQueueArtistTracksResult:
        """Return paginated queued tracks and catalog context for one artist."""
        clean_artist = artist.strip()
        if not clean_artist:
            raise ValueError("artist must not be empty")
        if track_limit < 0:
            raise ValueError("track_limit must not be negative")
        if track_offset < 0:
            raise ValueError("track_offset must not be negative")

        target_key = normalize_artist_key(clean_artist) or clean_artist.casefold()
        entries = await self._query_scoped_index_candidates(
            limit=limit,
            max_failures=max_failures,
            reindex=reindex,
            local_upgrade_only=local_upgrade_only,
            maest_backfill_only=maest_backfill_only,
            muq_backfill_only=muq_backfill_only,
            artists=artists,
            liked_only=liked_only,
            prioritize_liked=prioritize_liked,
            liked_artist_keys=liked_artist_keys,
            min_year=min_year,
            allowed_genres=allowed_genres,
            electronic_only=electronic_only,
            allow_missing_genre=allow_missing_genre,
        )
        matching_entries = [
            entry
            for entry in entries
            if (normalize_artist_key(entry[1]) or entry[1].casefold()) == target_key
        ]
        normalized_liked_keys = frozenset(
            k
            for k in (
                normalize_artist_key(k) for k in liked_artist_keys if k and k.strip()
            )
            if k
        )
        is_liked = any(flag for _, _, flag in matching_entries) or (
            target_key in normalized_liked_keys
        )
        stats_by_key = await self._load_artist_catalog_stats([target_key])
        catalog_cnt, embedded_cnt, local_cnt = stats_by_key.get(target_key, (0, 0, 0))
        page_ids = (
            [
                tid
                for tid, _, _ in matching_entries[
                    track_offset : track_offset + track_limit
                ]
            ]
            if track_limit > 0
            else []
        )
        tracks = tuple(await self.get_many(page_ids)) if page_ids else ()
        artist_label = matching_entries[0][1] if matching_entries else clean_artist
        return IndexQueueArtistTracksResult(
            artist=artist_label,
            total=len(matching_entries),
            tracks=tracks,
            catalog_track_count=catalog_cnt,
            embedded_track_count=embedded_cnt,
            local_track_count=local_cnt,
            is_liked=is_liked,
        )

    async def find_similar_artists_by_seed_keys(
        self,
        seed_artist_keys: frozenset[str],
        *,
        liked_artist_keys: frozenset[str] = frozenset(),
        min_year: int | None = None,
        limit: int = 24,
    ) -> tuple[int, Sequence[SimilarArtistMatch]]:
        """Return ``(seed_tracks_used, similar_artists)`` for ``seed_artist_keys``."""
        await self._sync_catalog_revision()
        if limit <= 0 or not seed_artist_keys:
            return (0, ())
        seed_norm = frozenset(
            k
            for k in (
                normalize_artist_key(s) for s in seed_artist_keys if s and s.strip()
            )
            if k
        )
        if not seed_norm:
            return (0, ())
        liked_norm = frozenset(
            k
            for k in (
                normalize_artist_key(s) for s in liked_artist_keys if s and s.strip()
            )
            if k
        )

        engine, vec_store = await self._resolve_taste_backend()
        if vec_store is None:
            return (0, ())
        embedded_col = "maest_embedded" if engine == "maest" else "muq_mulan_embedded"
        embedded_rows = await self._sqlite.fetchall(
            f"SELECT id, artist, title, duration_sec FROM tracks WHERE {embedded_col} = 1 AND {_NOT_BLACKLISTED_SQL}"
        )
        seed_groups: dict[str, list[tuple[str, str, str, float | None]]] = {}
        non_seed_rows: list[tuple[str, str, bool]] = []
        for r in embedded_rows:
            tid = str(r["id"])
            art = str(r["artist"])
            title = str(r["title"] or "")
            dur = (
                float(r["duration_sec"]) if r["duration_sec"] is not None else None
            )
            ak = normalize_artist_key(art)
            if ak in seed_norm:
                seed_groups.setdefault(ak, []).append((tid, art, title, dur))
            else:
                non_seed_rows.append((tid, art, is_non_core_taste_variant(title, dur)))

        seed_ids: list[str] = []
        seed_weights: list[float] = []
        seed_artists: list[str] = []
        for ak, group_rows in seed_groups.items():
            hygienic = build_hygienic_artist_seed_weights(group_rows, base_weight=1.0)
            for tid, _art, _title, _dur in group_rows:
                w = hygienic.get(tid)
                if w is not None and w > 0.0:
                    seed_ids.append(tid)
                    seed_weights.append(w)
                    seed_artists.append(ak)

        if not seed_ids:
            return (0, ())

        vec_map = await vec_store.fetch_seed_vectors(seed_ids, batch_size=500)
        present_vecs: list[tuple[float, ...]] = []
        present_weights: list[float] = []
        present_artists: list[str] = []
        for tid, w, ak in zip(seed_ids, seed_weights, seed_artists, strict=True):
            vec = vec_map.get(tid)
            if vec is not None:
                present_vecs.append(vec)
                present_weights.append(w)
                present_artists.append(ak)

        if not present_vecs:
            return (0, ())

        if len(present_vecs) >= 8:
            profile = await asyncio.to_thread(
                self._taste_engine.fit_profile,
                present_vecs,
                weights=present_weights,
                artist_keys=present_artists,
            )
        else:
            profile = self._taste_engine.fit_profile(
                present_vecs,
                weights=present_weights,
                artist_keys=present_artists,
            )
        if profile.is_empty:
            return (0, ())

        per_cluster = [
            await vec_store.compute_similarity_to_vector(cluster.centroid)
            for cluster in profile.clusters
        ]
        track_sims = self._taste_engine.combine_cluster_scores(profile, per_cluster)
        if not track_sims:
            return (len(present_vecs), ())

        artist_pairs: dict[str, list[tuple[float, bool]]] = {}
        for tid, art, non_core in non_seed_rows:
            pct = track_sims.get(tid)
            if pct is not None:
                artist_pairs.setdefault(art, []).append((pct, non_core))

        if not artist_pairs:
            return (len(present_vecs), ())

        artist_rows = await self._sqlite.fetchall(
            f"""
            SELECT
                artist,
                COUNT(*) AS track_count,
                SUM({embedded_col}) AS embedded_count,
                MIN(CASE WHEN {embedded_col} = 1 THEN bpm END) AS bpm_min,
                MAX(CASE WHEN {embedded_col} = 1 THEN bpm END) AS bpm_max,
                MIN(release_year) AS year_min,
                MAX(release_year) AS year_max,
                GROUP_CONCAT(genre, char(31)) AS genres_concat
            FROM tracks
            WHERE {_NOT_BLACKLISTED_SQL}
            GROUP BY artist
            HAVING SUM({embedded_col}) > 0
            """
        )

        matches: list[SimilarArtistMatch] = []
        for row in artist_rows:
            art = str(row["artist"])
            norm_k = normalize_artist_key(art)
            pairs = artist_pairs.get(art)
            if norm_k in seed_norm or not pairs:
                continue
            y_min = int(row["year_min"]) if row["year_min"] is not None else None
            y_max = int(row["year_max"]) if row["year_max"] is not None else None
            if min_year is not None and (y_max is None or y_max < min_year):
                continue
            core_scores = [s for s, non_core in pairs if not non_core]
            kept_scores = core_scores if core_scores else [s for s, _ in pairs]
            avg_sim = compute_representative_artist_score(kept_scores)
            b_min = float(row["bpm_min"]) if row["bpm_min"] is not None else None
            b_max = float(row["bpm_max"]) if row["bpm_max"] is not None else None
            matches.append(
                SimilarArtistMatch(
                    artist=art,
                    similarity_percent=avg_sim,
                    track_count=int(row["track_count"] or 0),
                    embedded_count=int(row["embedded_count"] or 0),
                    genres=_split_unit_sep_unique(row["genres_concat"]),
                    bpm_min=b_min,
                    bpm_max=b_max,
                    year_min=y_min,
                    year_max=y_max,
                    is_liked=norm_k in liked_norm,
                )
            )

        matches.sort(
            key=lambda m: (m.similarity_percent, m.embedded_count, m.track_count),
            reverse=True,
        )
        return (len(present_vecs), tuple(matches[:limit]))

    async def get_embeddings_map(
        self, track_ids: Sequence[str]
    ) -> dict[str, EmbeddingVector]:
        """Fetch MuQ-MuLan vectors for track IDs and return mapping of track_id to EmbeddingVector."""
        if not track_ids or self._vectors is None:
            return {}
        vectors_map = await self._vectors.get_vectors(track_ids)
        return {
            tid: EmbeddingVector(values=vec, dimension=len(vec))
            for tid, vec in vectors_map.items()
        }

    @staticmethod
    def _artist_filter_clauses(
        *,
        query: str | None = None,
        genre: str | None = None,
        source: str | None = None,
        min_year: int | None = None,
    ) -> tuple[list[str], list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if query and query.strip():
            clauses.append("artist LIKE ? ESCAPE '\\'")
            params.append(f"%{_escape_like(query.strip())}%")
        if genre and genre.strip():
            clauses.append("LOWER(genre) = LOWER(?)")
            params.append(genre.strip())
        if source and source.strip():
            clauses.append("source = ?")
            params.append(source.strip())
        if min_year is not None:
            clauses.append("release_year >= ?")
            params.append(min_year)
        return clauses, params

    @staticmethod
    def _artist_having_clauses(
        *,
        source: str | None = None,
        min_year: int | None = None,
        max_year: int | None = None,
        include_unknown_year: bool = False,
    ) -> tuple[list[str], list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if source and source.strip():
            clauses.append("MAX(CASE WHEN source = ? THEN 1 ELSE 0 END) = 1")
            params.append(source.strip())
        if min_year is not None and max_year is not None:
            if include_unknown_year:
                clauses.append(
                    "(COUNT(release_year) = 0 OR MAX(CASE WHEN release_year BETWEEN ? AND ? THEN 1 ELSE 0 END) = 1)"
                )
            else:
                clauses.append(
                    "(COUNT(release_year) > 0 AND SUM(CASE WHEN release_year IS NULL THEN 1 ELSE 0 END) = 0 AND MAX(CASE WHEN release_year BETWEEN ? AND ? THEN 1 ELSE 0 END) = 1)"
                )
            params.extend([min_year, max_year])
        elif min_year is not None:
            if include_unknown_year:
                clauses.append(
                    "(COUNT(release_year) = 0 OR MAX(CASE WHEN release_year >= ? THEN 1 ELSE 0 END) = 1)"
                )
            else:
                clauses.append(
                    "(COUNT(release_year) > 0 AND SUM(CASE WHEN release_year IS NULL THEN 1 ELSE 0 END) = 0 AND MAX(CASE WHEN release_year >= ? THEN 1 ELSE 0 END) = 1)"
                )
            params.append(min_year)
        elif max_year is not None:
            if include_unknown_year:
                clauses.append(
                    "(COUNT(release_year) = 0 OR MAX(CASE WHEN release_year <= ? THEN 1 ELSE 0 END) = 1)"
                )
            else:
                clauses.append(
                    "(COUNT(release_year) > 0 AND SUM(CASE WHEN release_year IS NULL THEN 1 ELSE 0 END) = 0 AND MAX(CASE WHEN release_year <= ? THEN 1 ELSE 0 END) = 1)"
                )
            params.append(max_year)
        return clauses, params

    @staticmethod
    def _genres_match_artist(
        artist_genres: Sequence[str],
        wanted_genres: Sequence[str],
        genre_mode: Literal["any", "only", "none"],
        *,
        unknown_genre_count: int = 0,
    ) -> bool:
        if not wanted_genres:
            return True
        if not artist_genres:
            return False
        if genre_mode == "only":
            if unknown_genre_count > 0:
                return False
            return all(
                genre_matches_token_or_family(ag, wanted_genres)
                for ag in artist_genres
            )
        if genre_mode == "none":
            if unknown_genre_count > 0:
                return False
            return not any(
                genre_matches_token_or_family(ag, wanted_genres)
                for ag in artist_genres
            )
        return any(
            genre_matches_token_or_family(ag, wanted_genres)
            for ag in artist_genres
        )

    @staticmethod
    def _split_sample_pair(encoded: Any) -> tuple[str | None, str | None]:
        if not encoded:
            return (None, None)
        text = str(encoded)
        if "\x1f" in text:
            sample_id, sample_title = text.split("\x1f", 1)
            return (sample_id or None, sample_title or None)
        return (text or None, None)

    @staticmethod
    def _row_to_artist_summary(
        row: Any,
        *,
        taste_scores: Mapping[str, float | None],
        liked_artist_keys: frozenset[str],
        artwork_url: str | None,
        scored_counts: Mapping[str, int] | None = None,
        fallback_artwork_track_id: str | None = None,
    ) -> ArtistSummary:
        artist_name = str(row["artist"])
        norm_key = normalize_artist_key(artist_name)
        sample_id, sample_title = TrackAnalyticsQueriesMixin._split_sample_pair(
            row["sample_pair"]
        )
        raw_preview = (
            row["sample_preview_url"] if "sample_preview_url" in row.keys() else None
        )
        return ArtistSummary(
            artist=artist_name,
            track_count=int(row["track_count"] or 0),
            embedded_count=int(row["embedded_count"] or 0),
            genres=_split_unit_sep_unique(row["genres_concat"]),
            sources=_split_unit_sep_unique(row["sources_concat"]),
            sample_track_id=sample_id,
            sample_track_title=sample_title,
            sample_preview_url=str(raw_preview) if raw_preview else None,
            year_min=int(row["year_min"]) if row["year_min"] is not None else None,
            year_max=int(row["year_max"]) if row["year_max"] is not None else None,
            taste_match_percent=taste_scores.get(artist_name),
            scored_track_count=(scored_counts or {}).get(artist_name, 0),
            unknown_year_count=int(row["unknown_year_count"] or 0)
            if "unknown_year_count" in row.keys()
            else 0,
            unknown_genre_count=int(row["unknown_genre_count"] or 0)
            if "unknown_genre_count" in row.keys()
            else 0,
            artwork_url=artwork_url,
            is_liked=norm_key in liked_artist_keys,
            fallback_artwork_track_id=fallback_artwork_track_id,
        )

    async def _lookup_artist_artwork(
        self, artist_names: Sequence[str]
    ) -> dict[str, str | None]:
        unique_names = list(dict.fromkeys(n for n in artist_names if n))
        if not unique_names:
            return {}
        artworks: dict[str, str | None] = {name: None for name in unique_names}
        for start in range(0, len(unique_names), 900):
            chunk = unique_names[start : start + 900]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"""
                SELECT artist, artwork_url
                FROM (
                    SELECT
                        artist,
                        artwork_url,
                        ROW_NUMBER() OVER (
                            PARTITION BY artist
                            ORDER BY updated_at DESC, id DESC
                        ) AS rn
                    FROM tracks
                    WHERE artist IN ({placeholders})
                      AND artwork_url IS NOT NULL
                      AND TRIM(artwork_url) != ''
                )
                WHERE rn = 1
                """,
                tuple(chunk),
            )
            for row in rows:
                artworks[str(row["artist"])] = (
                    str(row["artwork_url"]) if row["artwork_url"] else None
                )
        return artworks

    async def _lookup_artist_local_artwork_fallback(
        self, artist_names: Sequence[str]
    ) -> dict[str, str]:
        unique_names = list(dict.fromkeys(n for n in artist_names if n))
        if not unique_names:
            return {}
        fallbacks: dict[str, str] = {}
        for start in range(0, len(unique_names), 900):
            chunk = unique_names[start : start + 900]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await self._sqlite.fetchall(
                f"""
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
                """,
                tuple(chunk),
            )
            for row in rows:
                if row["id"]:
                    fallbacks[str(row["artist"])] = str(row["id"])
        return fallbacks

    def _get_warm_artist_taste_scores(
        self,
        *,
        mode: Literal["local", "liked", "both"],
        liked_artist_keys: frozenset[str],
        liked_track_ids: frozenset[str] = frozenset(),
        liked_track_weight: float = 3.0,
        engine: Literal["maest", "muq_mulan"] = "muq_mulan",
    ) -> dict[str, float]:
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
            return cached[0]
        return {}

    async def list_artists_summary(
        self,
        *,
        query: str | None = None,
        genre: str | None = None,
        genres: Sequence[str] = (),
        genre_mode: Literal["any", "only", "none"] = "any",
        style: str | None = None,
        source: str | None = None,
        min_year: int | None = None,
        max_year: int | None = None,
        include_unknown_year: bool = False,
        sort: str = "tracks_desc",
        limit: int = 50,
        offset: int = 0,
        taste_mode: Literal["local", "liked", "both"] = "both",
        liked_artist_keys: frozenset[str] = frozenset(),
        liked_track_ids: frozenset[str] = frozenset(),
        liked_track_weight: float = 3.0,
        liked_only: bool = False,
        include_taste: bool = True,
        include_artwork: bool = True,
    ) -> tuple[Sequence[ArtistSummary], int]:
        """List artists summary with counts and genres, returning (artists, total_count)."""
        await self._sync_catalog_revision()
        sort_aliases = {
            "tracks": "tracks_desc",
            "tracks_desc": "tracks_desc",
            "taste": "taste_desc",
            "taste_desc": "taste_desc",
            "taste_asc": "taste_asc",
            "name": "artist_asc",
            "artist_asc": "artist_asc",
            "embedded_desc": "embedded_desc",
        }
        canonical_sort = sort_aliases.get(sort, sort)
        is_taste_sort = canonical_sort in ("taste_desc", "taste_asc")

        if limit <= 0 or (liked_only and not liked_artist_keys):
            return ((), 0)

        wanted_genres = tuple(
            dict.fromkeys(
                g.strip()
                for g in ([genre] if genre and genre.strip() else []) + list(genres)
                if g and g.strip()
            )
        )
        where_clauses, where_params = self._artist_filter_clauses(query=query)
        having_clauses, having_params = self._artist_having_clauses(
            source=source,
            min_year=min_year,
            max_year=max_year,
            include_unknown_year=include_unknown_year,
        )
        clean_style = style.strip() if style and style.strip() else None
        if clean_style is not None:
            having_clauses.append(
                f"MAX(CASE WHEN EXISTS (SELECT 1 FROM {_STYLE_TAGS_JSON_EACH_SQL} "
                "WHERE je.type = 'text' AND TRIM(je.value) != '' "
                "AND LOWER(TRIM(je.value)) = LOWER(?)) THEN 1 ELSE 0 END) = 1"
            )
            having_params.append(clean_style)
        where = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        having = f"HAVING {' AND '.join(having_clauses)}" if having_clauses else ""
        all_params = [*where_params, *having_params]

        if is_taste_sort or include_taste:
            taste_with_counts, _ = await self.get_artist_taste_scores_with_counts(
                mode=taste_mode,
                liked_artist_keys=liked_artist_keys,
                liked_track_ids=liked_track_ids,
                liked_track_weight=liked_track_weight,
            )
            taste_scores = {a: pair[0] for a, pair in taste_with_counts.items()}
            scored_counts = {a: pair[1] for a, pair in taste_with_counts.items()}
        else:
            active_engine = await self.resolve_active_taste_model()
            taste_scores = self._get_warm_artist_taste_scores(
                mode=taste_mode,
                liked_artist_keys=liked_artist_keys,
                liked_track_ids=liked_track_ids,
                liked_track_weight=liked_track_weight,
                engine=active_engine,
            )
            scored_counts = {}

        if canonical_sort == "artist_asc":
            order_by = "artist COLLATE NOCASE ASC"
        elif canonical_sort == "embedded_desc":
            order_by = (
                "embedded_count DESC, track_count DESC, artist COLLATE NOCASE ASC"
            )
        else:
            order_by = (
                "track_count DESC, embedded_count DESC, artist COLLATE NOCASE ASC"
            )

        needs_python_filter = bool(
            is_taste_sort or liked_only or wanted_genres or having_clauses
        )
        if needs_python_filter:
            lightweight_sql = f"""
            SELECT
                artist,
                COUNT(*) AS track_count,
                SUM(is_embedded) AS embedded_count,
                GROUP_CONCAT(genre, char(31)) AS genres_concat,
                SUM(CASE WHEN genre IS NULL OR TRIM(genre) = '' THEN 1 ELSE 0 END) AS unknown_genre_count
            FROM tracks
            {where}
            GROUP BY artist
            {having}
            ORDER BY {order_by}
            """
            raw_rows = await self._sqlite.fetchall(lightweight_sql, tuple(all_params))
            filtered_rows: list[Any] = []
            for r in raw_rows:
                artist_name = str(r["artist"])
                if liked_only and normalize_artist_key(artist_name) not in liked_artist_keys:
                    continue
                if wanted_genres:
                    artist_genres = _split_unit_sep_unique(r["genres_concat"])
                    if not self._genres_match_artist(
                        artist_genres,
                        wanted_genres,
                        genre_mode,
                        unknown_genre_count=int(r["unknown_genre_count"] or 0),
                    ):
                        continue
                filtered_rows.append(r)

            total_artists = len(filtered_rows)
            if not filtered_rows:
                return ((), 0)

            if canonical_sort == "taste_desc":
                filtered_rows.sort(
                    key=lambda r: (
                        taste_scores.get(str(r["artist"])) is not None,
                        taste_scores.get(str(r["artist"])) or 0.0,
                        int(r["track_count"] or 0),
                    ),
                    reverse=True,
                )
            elif canonical_sort == "taste_asc":
                filtered_rows.sort(
                    key=lambda r: (
                        taste_scores.get(str(r["artist"])) is not None,
                        -(
                            taste_scores[str(r["artist"])]
                            if taste_scores.get(str(r["artist"])) is not None
                            else 999.0
                        ),
                        int(r["track_count"] or 0),
                    ),
                    reverse=True,
                )

            sliced_names = [
                str(r["artist"]) for r in filtered_rows[offset : offset + limit]
            ]
            if not sliced_names:
                return ((), total_artists)
            hydrated, _ = await self.list_artists_summary_by_names(
                sliced_names,
                taste_scores=taste_scores,
                scored_counts=scored_counts,
                liked_artist_keys=liked_artist_keys,
                include_artwork=include_artwork,
                include_total=False,
            )
            return (hydrated, total_artists)

        count_sql = f"SELECT COUNT(DISTINCT artist) AS total FROM tracks {where}"
        count_row = await self._sqlite.fetchone(count_sql, tuple(where_params))
        total_artists = int(count_row["total"]) if count_row is not None else 0
        if total_artists == 0:
            return ((), 0)

        summary_sql = f"""
        SELECT
            artist,
            COUNT(*) AS track_count,
            SUM(is_embedded) AS embedded_count,
            MIN(release_year) AS year_min,
            MAX(release_year) AS year_max,
            SUM(CASE WHEN release_year IS NULL THEN 1 ELSE 0 END) AS unknown_year_count,
            SUM(CASE WHEN genre IS NULL OR TRIM(genre) = '' THEN 1 ELSE 0 END) AS unknown_genre_count,
            GROUP_CONCAT(genre, char(31)) AS genres_concat,
            GROUP_CONCAT(source, char(31)) AS sources_concat,
            MIN(id || char(31) || COALESCE(title, '')) AS sample_pair,
            MAX(CASE WHEN preview_url IS NOT NULL AND TRIM(preview_url) != '' THEN preview_url END) AS sample_preview_url
        FROM tracks
        {where}
        GROUP BY artist
        ORDER BY {order_by}
        LIMIT ? OFFSET ?
        """
        fetch_params = [*where_params, limit, offset]
        rows = await self._sqlite.fetchall(summary_sql, tuple(fetch_params))
        page_artists = [str(r["artist"]) for r in rows]
        artworks = (
            await self._lookup_artist_artwork(page_artists)
            if include_artwork and page_artists
            else {}
        )
        missing_art = [name for name in page_artists if not artworks.get(name)]
        fallback_art = (
            await self._lookup_artist_local_artwork_fallback(missing_art)
            if include_artwork and missing_art
            else {}
        )
        summaries = tuple(
            self._row_to_artist_summary(
                row,
                taste_scores=taste_scores,
                liked_artist_keys=liked_artist_keys,
                artwork_url=artworks.get(str(row["artist"])),
                scored_counts=scored_counts,
                fallback_artwork_track_id=(
                    None
                    if artworks.get(str(row["artist"]))
                    else fallback_art.get(str(row["artist"]))
                ),
            )
            for row in rows
        )
        return (summaries, total_artists)

    async def list_artists_summary_by_names(
        self,
        artist_names: Sequence[str],
        *,
        genre: str | None = None,
        source: str | None = None,
        min_year: int | None = None,
        taste_scores: Mapping[str, float | None] | None = None,
        scored_counts: Mapping[str, int] | None = None,
        liked_artist_keys: frozenset[str] = frozenset(),
        include_artwork: bool = False,
        include_total: bool = True,
    ) -> tuple[Sequence[ArtistSummary], int]:
        """Summaries for the given artist names in caller order, scoped post-GROUP BY via HAVING."""
        ordered_names = list(dict.fromkeys(n for n in artist_names if n))
        wanted_genres = (genre.strip(),) if genre and genre.strip() else ()
        having_clauses, having_params = self._artist_having_clauses(
            source=source, min_year=min_year
        )
        having = f"HAVING {' AND '.join(having_clauses)}" if having_clauses else ""

        total_in_scope = 0
        if include_total:
            if not wanted_genres and not having_clauses:
                count_row = await self._sqlite.fetchone(
                    "SELECT COUNT(DISTINCT artist) AS total FROM tracks"
                )
                total_in_scope = int(count_row["total"]) if count_row is not None else 0
            elif not wanted_genres:
                count_row = await self._sqlite.fetchone(
                    f"SELECT COUNT(*) AS total FROM (SELECT artist FROM tracks GROUP BY artist {having})",
                    tuple(having_params),
                )
                total_in_scope = int(count_row["total"]) if count_row is not None else 0
            else:
                scope_rows = await self._sqlite.fetchall(
                    f"""
                    SELECT
                        artist,
                        GROUP_CONCAT(genre, char(31)) AS genres_concat,
                        SUM(CASE WHEN genre IS NULL OR TRIM(genre) = '' THEN 1 ELSE 0 END) AS unknown_genre_count
                    FROM tracks
                    GROUP BY artist
                    {having}
                    """,
                    tuple(having_params),
                )
                total_in_scope = sum(
                    1
                    for r in scope_rows
                    if self._genres_match_artist(
                        _split_unit_sep_unique(r["genres_concat"]),
                        wanted_genres,
                        "any",
                        unknown_genre_count=int(r["unknown_genre_count"] or 0),
                    )
                )
            if not ordered_names or total_in_scope == 0:
                return ((), total_in_scope)
        elif not ordered_names:
            return ((), 0)

        scores = taste_scores or {}
        rows_by_artist: dict[str, Any] = {}
        for start in range(0, len(ordered_names), 900):
            chunk = ordered_names[start : start + 900]
            placeholders = ", ".join("?" for _ in chunk)
            sql = f"""
            SELECT
                artist,
                COUNT(*) AS track_count,
                SUM(is_embedded) AS embedded_count,
                MIN(release_year) AS year_min,
                MAX(release_year) AS year_max,
                SUM(CASE WHEN release_year IS NULL THEN 1 ELSE 0 END) AS unknown_year_count,
                SUM(CASE WHEN genre IS NULL OR TRIM(genre) = '' THEN 1 ELSE 0 END) AS unknown_genre_count,
                GROUP_CONCAT(genre, char(31)) AS genres_concat,
                GROUP_CONCAT(source, char(31)) AS sources_concat,
                MIN(id || char(31) || COALESCE(title, '')) AS sample_pair,
                MAX(CASE WHEN preview_url IS NOT NULL AND TRIM(preview_url) != '' THEN preview_url END) AS sample_preview_url
            FROM tracks
            WHERE artist IN ({placeholders})
            GROUP BY artist
            {having}
            """
            rows = await self._sqlite.fetchall(sql, (*chunk, *having_params))
            for row in rows:
                if wanted_genres and not self._genres_match_artist(
                    _split_unit_sep_unique(row["genres_concat"]),
                    wanted_genres,
                    "any",
                    unknown_genre_count=int(row["unknown_genre_count"] or 0),
                ):
                    continue
                rows_by_artist[str(row["artist"])] = row

        present_names = [name for name in ordered_names if name in rows_by_artist]
        artworks = (
            await self._lookup_artist_artwork(present_names)
            if include_artwork and present_names
            else {}
        )
        missing_art = [name for name in present_names if not artworks.get(name)]
        fallback_art = (
            await self._lookup_artist_local_artwork_fallback(missing_art)
            if include_artwork and missing_art
            else {}
        )
        summaries = tuple(
            self._row_to_artist_summary(
                rows_by_artist[name],
                taste_scores=scores,
                liked_artist_keys=liked_artist_keys,
                artwork_url=artworks.get(name),
                scored_counts=scored_counts,
                fallback_artwork_track_id=(
                    None if artworks.get(name) else fallback_art.get(name)
                ),
            )
            for name in present_names
        )
        return (summaries, total_in_scope)

    async def get_top_genres(self, limit: int = 50) -> Sequence[GenreStat]:
        if limit <= 0:
            return ()
        await self._sync_catalog_revision()
        epoch = self._cache_epoch
        cached = self._genres_cache.get("top_genres")
        if cached is not None:
            return cached[:limit]

        genre_rows = await self._sqlite.fetchall(
            """
            SELECT genre, COUNT(*) AS track_count, SUM(is_embedded) AS embedded_count
            FROM tracks
            WHERE genre IS NOT NULL AND TRIM(genre) != ''
            GROUP BY genre
            ORDER BY track_count DESC, genre COLLATE NOCASE ASC
            LIMIT 500
            """
        )
        genres = tuple(
            GenreStat(
                genre=str(r["genre"]),
                track_count=int(r["track_count"] or 0),
                embedded_count=int(r["embedded_count"] or 0),
            )
            for r in genre_rows
        )
        if epoch == self._cache_epoch:
            self._genres_cache["top_genres"] = genres
        return genres[:limit]

    async def get_top_styles(self, limit: int = 100) -> Sequence[StyleStat]:
        if limit <= 0:
            return ()
        await self._sync_catalog_revision()
        epoch = self._cache_epoch
        cached = self._styles_cache.get("top_styles")
        if cached is not None:
            return cached[:limit]

        style_rows = await self._sqlite.fetchall(
            f"""
            SELECT TRIM(je.value) AS style, COUNT(DISTINCT tracks.id) AS track_count
            FROM tracks, {_STYLE_TAGS_JSON_EACH_SQL}
            WHERE je.type = 'text' AND TRIM(je.value) != ''
            GROUP BY style COLLATE NOCASE
            ORDER BY track_count DESC, style COLLATE NOCASE ASC
            LIMIT 500
            """
        )
        styles = tuple(
            StyleStat(
                style=str(r["style"]),
                track_count=int(r["track_count"] or 0),
            )
            for r in style_rows
        )
        if epoch == self._cache_epoch:
            self._styles_cache["top_styles"] = styles
        return styles[:limit]

    async def get_cached_catalog_analytics(self) -> CatalogAnalytics | None:
        await self._sync_catalog_revision()
        return self._analytics_cache.get("catalog")

    async def get_catalog_analytics(self) -> CatalogAnalytics:
        """Return high-level analytics and distributions across the catalog."""
        cached = await self.get_cached_catalog_analytics()
        epoch = self._cache_epoch
        if cached is not None:
            return cached

        row = await self._sqlite.fetchone(
            f"""
            SELECT
                COUNT(*) AS total_tracks,
                SUM(is_embedded) AS total_embedded,
                COUNT(DISTINCT artist) AS total_artists,
                SUM(CASE WHEN source = 'local' THEN 1 ELSE 0 END) AS total_local,
                SUM(CASE WHEN source = 'itunes' THEN 1 ELSE 0 END) AS total_itunes,
                SUM(CASE WHEN is_embedded = 1 AND {_HAS_LOCAL_SQL} AND {_NOT_BLACKLISTED_SQL} THEN 1 ELSE 0 END) AS local_taste_count,
                SUM(CASE WHEN maest_embedded = 1 THEN 1 ELSE 0 END) AS maest_embedded_count,
                SUM(
                    CASE
                        WHEN maest_embedded = 0
                         AND index_failures < 3
                         AND (
                             (preview_url IS NOT NULL AND TRIM(preview_url) != '')
                             OR (local_path IS NOT NULL AND TRIM(local_path) != '')
                         )
                         AND {_NOT_BLACKLISTED_SQL}
                        THEN 1
                        ELSE 0
                    END
                ) AS maest_pending_count,
                SUM(
                    CASE
                        WHEN local_path IS NOT NULL
                         AND TRIM(local_path) != ''
                         AND (
                             muq_mulan_embedded = 0
                             OR muq_large_embedded = 0
                             OR maest_embedded = 0
                             OR muq_embed_source IS NULL
                             OR muq_embed_source != 'local_core'
                         )
                         AND index_failures < 3
                         AND {_NOT_BLACKLISTED_SQL}
                        THEN 1
                        ELSE 0
                    END
                ) AS local_upgrade_pending_count,
                SUM(CASE WHEN muq_mulan_embedded = 1 THEN 1 ELSE 0 END) AS muq_mulan_embedded_count,
                SUM(CASE WHEN muq_large_embedded = 1 THEN 1 ELSE 0 END) AS muq_large_embedded_count,
                SUM(
                    CASE
                        WHEN (muq_mulan_embedded = 0 OR muq_large_embedded = 0)
                         AND index_failures < 3
                         AND (
                             (preview_url IS NOT NULL AND TRIM(preview_url) != '')
                             OR (local_path IS NOT NULL AND TRIM(local_path) != '')
                         )
                         AND {_NOT_BLACKLISTED_SQL}
                        THEN 1
                        ELSE 0
                    END
                ) AS muq_pending_count
            FROM tracks
            """
        )
        total_tracks = int(row["total_tracks"] or 0) if row else 0
        total_embedded = int(row["total_embedded"] or 0) if row else 0
        total_artists = int(row["total_artists"] or 0) if row else 0
        total_local = int(row["total_local"] or 0) if row else 0
        total_itunes = int(row["total_itunes"] or 0) if row else 0
        local_taste_count = int(row["local_taste_count"] or 0) if row else 0
        maest_embedded_count = int(row["maest_embedded_count"] or 0) if row else 0
        maest_pending_count = int(row["maest_pending_count"] or 0) if row else 0
        local_upgrade_pending_count = (
            int(row["local_upgrade_pending_count"] or 0) if row else 0
        )
        muq_mulan_embedded_count = (
            int(row["muq_mulan_embedded_count"] or 0) if row else 0
        )
        muq_large_embedded_count = (
            int(row["muq_large_embedded_count"] or 0) if row else 0
        )
        muq_pending_count = int(row["muq_pending_count"] or 0) if row else 0

        liked_row = await self._sqlite.fetchone(
            "SELECT COUNT(*) AS liked_tracks_count FROM liked_tracks"
        )
        liked_tracks_count = (
            int(liked_row["liked_tracks_count"] or 0) if liked_row else 0
        )

        genres = tuple(await self.get_top_genres(limit=20))
        styles = tuple(await self.get_top_styles(limit=30))

        bpm_rows = await self._sqlite.fetchall(
            """
            SELECT
                CASE
                    WHEN bpm IS NULL OR bpm = '' THEN 'Unknown'
                    WHEN bpm < 120 THEN '< 120'
                    WHEN bpm >= 120 AND bpm < 125 THEN '120-124'
                    WHEN bpm >= 125 AND bpm < 130 THEN '125-129'
                    WHEN bpm >= 130 AND bpm < 135 THEN '130-134'
                    WHEN bpm >= 135 AND bpm < 140 THEN '135-139'
                    ELSE '140+'
                END AS bucket_label,
                COUNT(*) AS track_count
            FROM tracks
            GROUP BY bucket_label
            """
        )
        bpm_map = {str(r["bucket_label"]): int(r["track_count"] or 0) for r in bpm_rows}
        bucket_order = [
            "< 120",
            "120-124",
            "125-129",
            "130-134",
            "135-139",
            "140+",
            "Unknown",
        ]
        bpm_buckets = tuple(
            BpmBucketStat(label=lbl, track_count=bpm_map.get(lbl, 0))
            for lbl in bucket_order
            if lbl in bpm_map or total_tracks > 0
        )

        source_rows = await self._sqlite.fetchall(
            """
            SELECT source, COUNT(*) AS track_count, SUM(is_embedded) AS embedded_count
            FROM tracks
            GROUP BY source
            ORDER BY track_count DESC
            """
        )
        sources = tuple(
            SourceStat(
                source=str(r["source"]),
                track_count=int(r["track_count"] or 0),
                embedded_count=int(r["embedded_count"] or 0),
            )
            for r in source_rows
        )

        key_rows = await self._sqlite.fetchall(
            """
            SELECT camelot_key, COUNT(*) AS track_count
            FROM tracks
            WHERE camelot_key IS NOT NULL AND TRIM(camelot_key) != ''
            GROUP BY camelot_key
            ORDER BY track_count DESC
            LIMIT 24
            """
        )
        top_keys = tuple(
            KeyStat(
                camelot_key=str(r["camelot_key"]),
                track_count=int(r["track_count"] or 0),
            )
            for r in key_rows
        )

        analytics = CatalogAnalytics(
            total_tracks=total_tracks,
            total_embedded=total_embedded,
            total_artists=total_artists,
            total_local=total_local,
            total_itunes=total_itunes,
            local_taste_count=local_taste_count,
            local_upgrade_pending_count=local_upgrade_pending_count,
            liked_tracks_count=liked_tracks_count,
            maest_embedded_count=maest_embedded_count,
            maest_pending_count=maest_pending_count,
            styles=styles,
            muq_mulan_embedded_count=muq_mulan_embedded_count,
            muq_large_embedded_count=muq_large_embedded_count,
            muq_pending_count=muq_pending_count,
            genres=genres,
            bpm_buckets=bpm_buckets,
            sources=sources,
            top_keys=top_keys,
        )
        if epoch == self._cache_epoch:
            self._analytics_cache["catalog"] = analytics
        return analytics
