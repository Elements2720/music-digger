"""Pure domain use case for DJ set planning, transition scoring, and auto-sequencing."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Sequence

from .._validation import normalize_artist_key, normalize_track_key
from ..entities.search import SearchFilter
from ..entities.set_plan import (
    BridgeSuggestion,
    FlowMode,
    NextTrackSuggestion,
    TransitionEvaluation,
)
from ..entities.track import Track
from ..interfaces.ml_algorithms import ISequenceOptimizer
from ..interfaces.repositories import (
    IBlacklistRepository,
    IPlannedSetRepository,
    ITrackRepository,
)
from ..value_objects.audio_features import CamelotKey, EmbeddingVector
from .dig_similar_tracks import TrackNotEmbeddedError, TrackNotFoundError


def _vec_pair_audio_similarity(
    from_vec: EmbeddingVector | None,
    to_vec: EmbeddingVector | None,
) -> float | None:
    """Return clamped ``[0.0, 100.0]`` cosine percentage when dimensions match."""
    if from_vec is None or to_vec is None or from_vec.dimension != to_vec.dimension:
        return None
    try:
        cos = from_vec.cosine_similarity(to_vec)
    except ValueError:
        return None
    return round(max(0.0, min(1.0, cos)) * 100.0, 1)


def _pair_audio_similarity(from_track: Track, to_track: Track) -> float | None:
    """Return clamped ``[0.0, 100.0]`` cosine percentage when both vectors exist."""
    return _vec_pair_audio_similarity(from_track.embedding, to_track.embedding)


def _greedy_sequence_fallback(
    score_matrix: Sequence[Sequence[float]],
    *,
    lock_first: bool = False,
) -> tuple[int, ...]:
    """Pure-stdlib multi-start greedy fallback when no ``ISequenceOptimizer`` is injected."""
    n = len(score_matrix)
    if n <= 1:
        return tuple(range(n))
    starts = (0,) if lock_first else tuple(range(n))
    best_order: tuple[int, ...] = tuple(range(n))
    best_total = -math.inf
    for start in starts:
        path = [start]
        remaining = set(range(n))
        remaining.remove(start)
        while remaining:
            curr = path[-1]
            nxt = max(remaining, key=lambda cand: score_matrix[curr][cand])
            path.append(nxt)
            remaining.remove(nxt)
        total = sum(score_matrix[path[k]][path[k + 1]] for k in range(n - 1))
        if total > best_total:
            best_total = total
            best_order = tuple(path)
    return best_order


def _strip_crlf(value: str) -> str:
    return value.replace("\r", "").replace("\n", "")


def evaluate_transition(
    from_track: Track,
    to_track: Track,
    *,
    audio_similarity: float | None = None,
    flow: FlowMode = "steady",
) -> TransitionEvaluation:
    """Evaluate a musical transition between two tracks based on Camelot harmony, BPM flow, and audio similarity.

    ``audio_similarity`` is a percentage in ``[0, 100]`` (for example
    ``TrackMatch.similarity_percent``), not a raw cosine in ``[-1, 1]``.
    """
    # 1. Camelot Harmonic Scoring (0..100)
    k1 = from_track.key
    k2 = to_track.key

    if k1 is None or k2 is None:
        harmonic_score = 60.0
        camelot_move = "unknown"
    else:
        try:
            # Ensure keys are valid CamelotKey objects
            ck1 = k1 if isinstance(k1, CamelotKey) else CamelotKey(str(k1))
            ck2 = k2 if isinstance(k2, CamelotKey) else CamelotKey(str(k2))
            if ck1.notation == ck2.notation:
                harmonic_score = 100.0
                camelot_move = "same"
            elif ck1.number == ck2.number and ck1.letter != ck2.letter:
                harmonic_score = 88.0
                camelot_move = "relative"
            elif ck1.letter == ck2.letter:
                diff = (ck2.number - ck1.number) % 12
                if diff == 1:
                    harmonic_score = 94.0
                    camelot_move = "+1"
                elif diff == 11:
                    harmonic_score = 92.0
                    camelot_move = "-1"
                elif diff == 2:
                    harmonic_score = 82.0
                    camelot_move = "+2"
                elif diff == 10:
                    harmonic_score = 76.0
                    camelot_move = "-2"
                elif diff == 7:
                    harmonic_score = 72.0
                    camelot_move = "+7"
                else:
                    harmonic_score = 28.0
                    camelot_move = "clash"
            else:
                # Other side of the wheel, one step away (e.g. 8A -> 9B): the
                # same tier as +/-2, which Dig returns at key distance 2.
                diff = (ck2.number - ck1.number) % 12
                if diff == 1:
                    harmonic_score = 78.0
                    camelot_move = "diag+1"
                elif diff == 11:
                    harmonic_score = 78.0
                    camelot_move = "diag-1"
                else:
                    harmonic_score = 28.0
                    camelot_move = "clash"
        except (ValueError, TypeError):
            harmonic_score = 60.0
            camelot_move = "unknown"

    # 2. BPM Flow Scoring (0..100)
    b1 = from_track.bpm
    b2 = to_track.bpm

    if b1 is None or b2 is None:
        bpm_score = 50.0
        bpm_delta = 0.0
    else:
        bpm_delta = round(b2.value - b1.value, 1)
        if flow == "steady":
            bpm_score = max(0.0, min(100.0, 100.0 - abs(bpm_delta) * 15.0))
        elif flow == "ramp_up":
            bpm_score = max(0.0, min(100.0, 100.0 - (bpm_delta - 2.0) ** 2 * 12.0))
        elif flow == "cool_down":
            bpm_score = max(0.0, min(100.0, 100.0 - (bpm_delta + 2.0) ** 2 * 12.0))
        else:  # "any"
            bpm_score = max(0.0, min(100.0, 100.0 - abs(bpm_delta) * 8.0))

    # 3. Audio Similarity Scoring (0..100)
    if audio_similarity is not None:
        audio_score = max(0.0, min(100.0, float(audio_similarity)))
    else:
        audio_score = round(harmonic_score * 0.6 + bpm_score * 0.4, 1)

    # 4. Composite score: 40% harmony, 30% BPM, 30% audio
    total_score = round(
        0.40 * harmonic_score + 0.30 * bpm_score + 0.30 * audio_score, 1
    )

    return TransitionEvaluation(
        score=total_score,
        harmonic_score=round(harmonic_score, 1),
        bpm_score=round(bpm_score, 1),
        audio_score=round(audio_score, 1),
        camelot_move=camelot_move,
        bpm_delta=bpm_delta,
    )


class DJSetHelper:
    """Use case orchestrating set building, transition recommendations, and set optimization."""

    def __init__(
        self,
        track_repository: ITrackRepository,
        planned_set_repository: IPlannedSetRepository | None = None,
        blacklist_repository: IBlacklistRepository | None = None,
        sequence_optimizer: ISequenceOptimizer | None = None,
    ) -> None:
        self._track_repo = track_repository
        self._set_repo = planned_set_repository
        self._blacklist_repo = blacklist_repository
        self._sequence_optimizer = sequence_optimizer

    async def _hydrate_embeddings(self, tracks: Sequence[Track]) -> dict[str, Track]:
        """Hydrate tracks from ``muq_mulan`` first, falling back to ``maest`` if none exist."""
        by_id: dict[str, Track] = {t.id: t for t in tracks}
        missing = [tid for tid, t in by_id.items() if t.embedding is None]
        if not missing:
            return by_id

        has_any_mulan = any(t.embedding is not None for t in by_id.values())
        emb_map: dict[str, EmbeddingVector] = {}
        if hasattr(self._track_repo, "get_embeddings_map"):
            emb_map = await self._track_repo.get_embeddings_map(missing)
            for tid, emb in emb_map.items():
                if tid in by_id and emb is not None:
                    by_id[tid] = by_id[tid].with_embedding(emb)
                    has_any_mulan = True

        # Never mix 512d MuQ-MuLan and 519d MAEST vectors inside the same sequence.
        if not has_any_mulan and hasattr(self._track_repo, "get_maest_vectors_by_ids"):
            maest_map = await self._track_repo.get_maest_vectors_by_ids(missing)
            for tid, emb in maest_map.items():
                if tid in by_id and emb is not None:
                    by_id[tid] = by_id[tid].with_embedding(emb)
        return by_id

    async def _resolve_track_vector(
        self, track: Track
    ) -> tuple[EmbeddingVector | None, str | None]:
        """Return ``(vector, space)`` preferring ``muq_mulan`` then ``maest``."""
        if track.embedding is not None:
            return (track.embedding, "muq_mulan")
        if track.muq_mulan_embedded and hasattr(
            self._track_repo, "get_muq_mulan_vector_by_id"
        ):
            mulan_vec = await self._track_repo.get_muq_mulan_vector_by_id(track.id)
            if mulan_vec is not None:
                return (mulan_vec, "muq_mulan")
        if track.maest_embedded and hasattr(
            self._track_repo, "get_maest_vector_by_id"
        ):
            maest_vec = await self._track_repo.get_maest_vector_by_id(track.id)
            if maest_vec is not None:
                return (maest_vec, "maest")
        return (None, None)

    async def suggest_next(
        self,
        from_track_id: str,
        *,
        limit: int = 15,
        flow: FlowMode = "steady",
        local_only: bool = False,
        bpm_max_delta: float = 6.0,
        candidate_pool_limit: int = 200,
    ) -> Sequence[NextTrackSuggestion]:
        """Suggest candidate tracks to follow ``from_track_id`` in a DJ set.

        Note: ``local_only`` restricts candidates to imported local library rows
        (``source == "local"``), whereas ``SearchFilter.has_local`` filters on
        ``local_path`` presence (including downloaded catalog tracks).
        """
        from_track = await self._track_repo.get_by_id(from_track_id)
        if from_track is None:
            raise TrackNotFoundError(f"Track '{from_track_id}' not found")
        query_vec, space = await self._resolve_track_vector(from_track)
        if query_vec is None or space is None:
            raise TrackNotEmbeddedError(
                f"Track '{from_track_id}' has not been embedded yet"
            )

        # Set up candidate search filter with BPM window if available
        bpm_min = None
        bpm_max = None
        if from_track.bpm is not None and bpm_max_delta > 0:
            bpm_min = max(40.0, from_track.bpm.value - bpm_max_delta)
            bpm_max = min(220.0, from_track.bpm.value + bpm_max_delta)

        source_filter = "local" if local_only else None
        search_filter = SearchFilter(
            limit=candidate_pool_limit,
            bpm_min=bpm_min,
            bpm_max=bpm_max,
            source_filter=source_filter,
        )

        search_fn = (
            self._track_repo.find_similar_muq_mulan
            if space == "muq_mulan"
            else self._track_repo.find_similar_maest
        )
        matches = await search_fn(query_vec, search_filter=search_filter)

        # Fallback to broader search in the same embedding space
        if len(matches) < limit and bpm_min is not None:
            broad_filter = SearchFilter(
                limit=candidate_pool_limit,
                source_filter=source_filter,
            )
            matches = await search_fn(query_vec, search_filter=broad_filter)

        blocked_artists = frozenset()
        blocked_tracks = frozenset()
        if self._blacklist_repo:
            blocked_artists = await self._blacklist_repo.get_blocked_artist_keys()
            blocked_tracks = await self._blacklist_repo.get_blocked_track_keys()

        suggestions: list[NextTrackSuggestion] = []
        for m in matches:
            t = m.track
            if t.id == from_track_id:
                continue
            if local_only and t.source != "local":
                continue
            if blocked_artists and normalize_artist_key(t.artist) in blocked_artists:
                continue
            if (
                blocked_tracks
                and normalize_track_key(t.artist, t.title) in blocked_tracks
            ):
                continue

            evaluation = evaluate_transition(
                from_track,
                t,
                audio_similarity=m.similarity_percent,
                flow=flow,
            )
            suggestions.append(NextTrackSuggestion(track=t, evaluation=evaluation))

        suggestions.sort(
            key=lambda s: (s.evaluation.score, s.evaluation.audio_score),
            reverse=True,
        )
        return tuple(suggestions[:limit])

    async def find_bridge(
        self,
        track_a_id: str,
        track_b_id: str,
        *,
        limit: int = 10,
        local_only: bool = False,
    ) -> Sequence[BridgeSuggestion]:
        """Find stepping-stone tracks bridging two musically distant tracks."""
        track_a = await self._track_repo.get_by_id(track_a_id)
        if track_a is None:
            raise TrackNotFoundError(f"Track '{track_a_id}' not found")
        track_b = await self._track_repo.get_by_id(track_b_id)
        if track_b is None:
            raise TrackNotFoundError(f"Track '{track_b_id}' not found")

        mulan_a = track_a.embedding
        if mulan_a is None and track_a.muq_mulan_embedded and hasattr(
            self._track_repo, "get_muq_mulan_vector_by_id"
        ):
            mulan_a = await self._track_repo.get_muq_mulan_vector_by_id(track_a_id)
        mulan_b = track_b.embedding
        if mulan_b is None and track_b.muq_mulan_embedded and hasattr(
            self._track_repo, "get_muq_mulan_vector_by_id"
        ):
            mulan_b = await self._track_repo.get_muq_mulan_vector_by_id(track_b_id)

        space: str
        vec_a: EmbeddingVector | None = None
        vec_b: EmbeddingVector | None = None
        if mulan_a is not None and mulan_b is not None and mulan_a.dimension == mulan_b.dimension:
            space = "muq_mulan"
            vec_a, vec_b = mulan_a, mulan_b
        elif (
            track_a.maest_embedded
            and track_b.maest_embedded
            and hasattr(self._track_repo, "get_maest_vector_by_id")
        ):
            maest_a = await self._track_repo.get_maest_vector_by_id(track_a_id)
            maest_b = await self._track_repo.get_maest_vector_by_id(track_b_id)
            if (
                maest_a is not None
                and maest_b is not None
                and maest_a.dimension == maest_b.dimension
            ):
                space = "maest"
                vec_a, vec_b = maest_a, maest_b
            else:
                raise TrackNotEmbeddedError(
                    f"Tracks '{track_a_id}' and '{track_b_id}' do not share an embedding space"
                )
        elif mulan_a is None:
            raise TrackNotEmbeddedError(f"Track '{track_a_id}' is not embedded")
        else:
            raise TrackNotEmbeddedError(f"Track '{track_b_id}' is not embedded")

        va = vec_a.values
        vb = vec_b.values
        midpoint_vec = tuple((a + b) / 2.0 for a, b in zip(va, vb, strict=True))
        norm = math.hypot(*midpoint_vec)
        if norm > 0:
            midpoint_vec = tuple(x / norm for x in midpoint_vec)
        midpoint_embedding = EmbeddingVector(midpoint_vec, dimension=vec_a.dimension)

        # BPM bracket around both tracks
        bpm_min = None
        bpm_max = None
        if track_a.bpm and track_b.bpm:
            bpm_min = max(40.0, min(track_a.bpm.value, track_b.bpm.value) - 2.0)
            bpm_max = min(220.0, max(track_a.bpm.value, track_b.bpm.value) + 2.0)

        search_filter = SearchFilter(
            limit=100,
            bpm_min=bpm_min,
            bpm_max=bpm_max,
            source_filter="local" if local_only else None,
        )
        search_fn = (
            self._track_repo.find_similar_muq_mulan
            if space == "muq_mulan"
            else self._track_repo.find_similar_maest
        )
        matches = await search_fn(midpoint_embedding, search_filter=search_filter)

        blocked_artists = frozenset()
        blocked_tracks = frozenset()
        if self._blacklist_repo:
            blocked_artists = await self._blacklist_repo.get_blocked_artist_keys()
            blocked_tracks = await self._blacklist_repo.get_blocked_track_keys()

        eligible: list[Track] = []
        for m in matches:
            c = m.track
            if c.id in (track_a_id, track_b_id):
                continue
            if local_only and c.source != "local":
                continue
            if blocked_artists and normalize_artist_key(c.artist) in blocked_artists:
                continue
            if (
                blocked_tracks
                and normalize_track_key(c.artist, c.title) in blocked_tracks
            ):
                continue
            eligible.append(c)

        cand_vecs: dict[str, EmbeddingVector] = {}
        if space == "muq_mulan":
            missing_ids: list[str] = []
            for c in eligible:
                if c.embedding is not None:
                    cand_vecs[c.id] = c.embedding
                else:
                    missing_ids.append(c.id)
            if missing_ids and hasattr(self._track_repo, "get_embeddings_map"):
                cand_vecs.update(
                    await self._track_repo.get_embeddings_map(missing_ids)
                )
        elif eligible and hasattr(self._track_repo, "get_maest_vectors_by_ids"):
            cand_vecs.update(
                await self._track_repo.get_maest_vectors_by_ids(
                    [c.id for c in eligible]
                )
            )

        bridges: list[BridgeSuggestion] = []
        for c in eligible:
            c_vec = cand_vecs.get(c.id)
            eval_a = evaluate_transition(
                track_a,
                c,
                audio_similarity=_vec_pair_audio_similarity(vec_a, c_vec),
                flow="steady",
            )
            eval_b = evaluate_transition(
                c,
                track_b,
                audio_similarity=_vec_pair_audio_similarity(c_vec, vec_b),
                flow="steady",
            )
            combined_score = round((eval_a.score + eval_b.score) / 2.0, 1)

            bridges.append(
                BridgeSuggestion(
                    bridge_track=c,
                    eval_from_a=eval_a,
                    eval_to_b=eval_b,
                    combined_score=combined_score,
                )
            )

        bridges.sort(key=lambda b: b.combined_score, reverse=True)
        return tuple(bridges[:limit])

    async def auto_sequence(
        self,
        track_ids: Sequence[str],
        *,
        flow: FlowMode = "ramp_up",
        lock_first: bool = False,
    ) -> tuple[Sequence[str], float]:
        """Re-order deduplicated tracks to maximize overall transition smoothness."""
        unique_requested = list(dict.fromkeys(tid for tid in track_ids if tid))
        if len(unique_requested) <= 1:
            return (tuple(unique_requested), 100.0)

        tracks = await self._track_repo.get_many(unique_requested)
        tracks_map = await self._hydrate_embeddings(tracks)

        valid_ids = [tid for tid in unique_requested if tid in tracks_map]
        n = len(valid_ids)
        if n <= 1:
            return (tuple(valid_ids), 100.0)

        score_matrix: list[list[float]] = [[0.0] * n for _ in range(n)]
        for i in range(n):
            t_i = tracks_map[valid_ids[i]]
            for j in range(n):
                if i == j:
                    continue
                t_j = tracks_map[valid_ids[j]]
                ev = evaluate_transition(
                    t_i,
                    t_j,
                    audio_similarity=_pair_audio_similarity(t_i, t_j),
                    flow=flow,
                )
                score_matrix[i][j] = ev.score

        if n == 2 and lock_first:
            order_indices: tuple[int, ...] = (0, 1)
        elif self._sequence_optimizer is not None:
            order_indices = tuple(
                await asyncio.to_thread(
                    self._sequence_optimizer.optimize,
                    score_matrix,
                    lock_first=lock_first,
                )
            )
        else:
            order_indices = _greedy_sequence_fallback(
                score_matrix, lock_first=lock_first
            )

        if len(order_indices) != n or set(order_indices) != set(range(n)):
            order_indices = _greedy_sequence_fallback(
                score_matrix, lock_first=lock_first
            )
        elif lock_first and order_indices[0] != 0:
            order_indices = _greedy_sequence_fallback(
                score_matrix, lock_first=True
            )

        ordered_ids = tuple(valid_ids[idx] for idx in order_indices)
        avg_score = round(
            sum(
                score_matrix[order_indices[k]][order_indices[k + 1]]
                for k in range(n - 1)
            )
            / max(1, n - 1),
            1,
        )
        return (ordered_ids, avg_score)

    async def evaluate_sequence(
        self,
        track_ids: Sequence[str],
        *,
        flow: FlowMode = "steady",
    ) -> Sequence[TransitionEvaluation]:
        """Compute transition evaluations for every adjacent pair in the sequence."""
        if len(track_ids) < 2:
            return ()

        tracks = await self._track_repo.get_many(track_ids)
        tracks_map = await self._hydrate_embeddings(tracks)

        evaluations: list[TransitionEvaluation] = []
        for i in range(len(track_ids) - 1):
            t1 = tracks_map.get(track_ids[i])
            t2 = tracks_map.get(track_ids[i + 1])
            if t1 is None or t2 is None:
                evaluations.append(
                    TransitionEvaluation(
                        score=0.0,
                        harmonic_score=0.0,
                        bpm_score=0.0,
                        audio_score=0.0,
                        camelot_move="unknown",
                        bpm_delta=0.0,
                    )
                )
            else:
                evaluations.append(
                    evaluate_transition(
                        t1,
                        t2,
                        audio_similarity=_pair_audio_similarity(t1, t2),
                        flow=flow,
                    )
                )

        return tuple(evaluations)

    async def export_m3u8(self, name: str, track_ids: Sequence[str]) -> str:
        """Generate a valid UTF-8 #EXTM3U playlist file content."""
        tracks = await self._track_repo.get_many(track_ids)
        tracks_map: dict[str, Track] = {t.id: t for t in tracks}

        clean_name = _strip_crlf(name).strip() or "DJ Set Plan"
        lines = [
            "#EXTM3U",
            f"#PLAYLIST:{clean_name}",
        ]

        for tid in track_ids:
            t = tracks_map.get(tid)
            if t is None:
                continue
            dur = 30
            if t.duration_seconds:
                dur = round(t.duration_seconds)
            clean_artist = _strip_crlf(t.artist).strip()
            clean_title = _strip_crlf(t.title).strip()
            lines.append(f"#EXTINF:{dur},{clean_artist} - {clean_title}")
            raw_ref = t.local_path or t.preview_url or f"track:{t.id}"
            lines.append(_strip_crlf(raw_ref).strip())

        return "\n".join(lines) + "\n"
