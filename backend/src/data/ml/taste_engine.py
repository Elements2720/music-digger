"""Spherical multi-cluster taste engine with streamed CSLS anti-hubness and MMR diversity."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np
from sklearn.cluster import KMeans

DEFAULT_MAX_CLUSTERS = 6
DEFAULT_CSLS_MIN_POOL = 32
DEFAULT_CSLS_K = 10
DEFAULT_CSLS_REF_CAP = 256
DEFAULT_CSLS_PENALTY_WEIGHT = 0.25
DEFAULT_CSLS_BATCH_ROWS = 1024  # 1024 * 256 * 4 bytes = 1.0 MiB (< 2 MB RAM)
DEFAULT_MMR_SHORTLIST_CAP = 250


@dataclass(frozen=True, slots=True)
class TasteCluster:
    """One L2-normalized taste prototype cluster and its effective seed mass."""

    centroid: tuple[float, ...]
    prior: float
    prior_modulation: float
    seed_count: int


@dataclass(frozen=True, slots=True)
class TasteProfile:
    """Fitted multi-cluster taste representation over positive-weight seeds."""

    clusters: tuple[TasteCluster, ...]
    seed_count: int

    @property
    def is_empty(self) -> bool:
        return len(self.clusters) == 0

    @property
    def centroids(self) -> tuple[tuple[float, ...], ...]:
        return tuple(c.centroid for c in self.clusters)


class SklearnTasteEngine:
    """Multi-cluster spherical KMeans taste scorer with streamed CSLS and greedy MMR."""

    def __init__(
        self,
        *,
        max_clusters: int = DEFAULT_MAX_CLUSTERS,
        csls_min_pool: int = DEFAULT_CSLS_MIN_POOL,
        csls_k: int = DEFAULT_CSLS_K,
        csls_ref_cap: int = DEFAULT_CSLS_REF_CAP,
        csls_penalty_weight: float = DEFAULT_CSLS_PENALTY_WEIGHT,
        csls_batch_rows: int = DEFAULT_CSLS_BATCH_ROWS,
        mmr_shortlist_cap: int = DEFAULT_MMR_SHORTLIST_CAP,
    ) -> None:
        if max_clusters < 1:
            raise ValueError("max_clusters must be at least 1")
        self._max_clusters = max_clusters
        self._csls_min_pool = max(2, csls_min_pool)
        self._csls_k = max(1, csls_k)
        self._csls_ref_cap = max(2, csls_ref_cap)
        self._csls_penalty_weight = float(csls_penalty_weight)
        self._csls_batch_rows = min(2048, max(1, csls_batch_rows))
        self._mmr_shortlist_cap = max(1, mmr_shortlist_cap)

    def fit_profile(
        self,
        seed_vectors: Sequence[Sequence[float]] | np.ndarray,
        *,
        weights: Sequence[float] | None = None,
        artist_keys: Sequence[str] | None = None,
        exempt_artist_cap_mask: Sequence[bool] | None = None,
    ) -> TasteProfile:
        """Fit a spherical multi-prototype taste profile over positive-weight seeds."""
        raw_count = len(seed_vectors)
        if raw_count == 0:
            return TasteProfile(clusters=(), seed_count=0)
        if weights is not None and len(weights) != raw_count:
            raise ValueError("weights length must match seed_vectors")
        if artist_keys is not None and len(artist_keys) != raw_count:
            raise ValueError("artist_keys length must match seed_vectors")
        if (
            exempt_artist_cap_mask is not None
            and len(exempt_artist_cap_mask) != raw_count
        ):
            raise ValueError("exempt_artist_cap_mask length must match seed_vectors")

        mat = np.asarray(seed_vectors, dtype=np.float64)
        if mat.ndim != 2 or mat.shape[1] == 0:
            return TasteProfile(clusters=(), seed_count=0)

        w_arr = (
            np.ones(raw_count, dtype=np.float64)
            if weights is None
            else np.asarray(weights, dtype=np.float64)
        )
        finite_rows = np.all(np.isfinite(mat), axis=1) & np.isfinite(w_arr) & (w_arr > 0.0)
        if not np.any(finite_rows):
            return TasteProfile(clusters=(), seed_count=0)

        valid_mat = mat[finite_rows]
        valid_w = w_arr[finite_rows]
        norms = np.linalg.norm(valid_mat, axis=1)
        nonzero = norms > 1e-9
        if not np.any(nonzero):
            return TasteProfile(clusters=(), seed_count=0)

        unit_seeds = valid_mat[nonzero] / norms[nonzero, None]
        base_weights = valid_w[nonzero]
        n_seeds = int(unit_seeds.shape[0])

        if artist_keys is not None and n_seeds >= 4:
            kept_artists = [
                artist_keys[idx].strip()
                for idx in range(raw_count)
                if finite_rows[idx]
            ]
            kept_artists = [
                artist
                for artist, keep in zip(kept_artists, nonzero, strict=True)
                if keep
            ]
            if exempt_artist_cap_mask is not None:
                kept_exempt = [
                    bool(exempt_artist_cap_mask[idx])
                    for idx in range(raw_count)
                    if finite_rows[idx]
                ]
                kept_exempt = [
                    flag
                    for flag, keep in zip(kept_exempt, nonzero, strict=True)
                    if keep
                ]
            else:
                kept_exempt = [False] * n_seeds
            counts = Counter(
                a
                for a, exempt in zip(kept_artists, kept_exempt, strict=True)
                if a and not exempt
            )
            eff_weights = np.array(
                [
                    bw / math.sqrt(counts[a])
                    if (not exempt and a and counts[a] > 1)
                    else bw
                    for bw, a, exempt in zip(
                        base_weights, kept_artists, kept_exempt, strict=True
                    )
                ],
                dtype=np.float64,
            )
        else:
            eff_weights = base_weights.copy()

        unique_vectors = int(np.unique(np.round(unit_seeds, 4), axis=0).shape[0])
        k_clusters = min(self._max_clusters, unique_vectors, max(1, n_seeds // 4))

        # Fast-path K == 1 (N < 8 or unique_vectors == 1): exact weighted average without KMeans
        if k_clusters <= 1 or n_seeds < 8 or unique_vectors <= 1:
            mean_vec = np.average(unit_seeds, axis=0, weights=eff_weights)
            norm = float(np.linalg.norm(mean_vec))
            if norm <= 1e-9 or not math.isfinite(norm):
                return TasteProfile(clusters=(), seed_count=0)
            unit_center = tuple(float(x) for x in (mean_vec / norm))
            return TasteProfile(
                clusters=(
                    TasteCluster(
                        centroid=unit_center,
                        prior=float(np.sum(eff_weights)),
                        prior_modulation=1.0,
                        seed_count=n_seeds,
                    ),
                ),
                seed_count=n_seeds,
            )

        kmeans = KMeans(n_clusters=k_clusters, random_state=0, n_init=10)
        kmeans.fit(unit_seeds, sample_weight=eff_weights)
        labels = kmeans.labels_
        centers = kmeans.cluster_centers_

        raw_clusters: list[tuple[float, int, tuple[float, ...], int]] = []
        for k in range(k_clusters):
            mask = labels == k
            member_count = int(np.sum(mask))
            if member_count == 0:
                continue
            center_k = centers[k]
            c_norm = float(np.linalg.norm(center_k))
            if c_norm <= 1e-9 or not math.isfinite(c_norm):
                continue
            prior_k = float(np.sum(eff_weights[mask]))
            if prior_k <= 0.0:
                continue
            unit_center = tuple(float(x) for x in (center_k / c_norm))
            raw_clusters.append((prior_k, k, unit_center, member_count))

        if not raw_clusters:
            return TasteProfile(clusters=(), seed_count=0)

        # Deterministic ordering: highest cluster mass first
        raw_clusters.sort(key=lambda item: (-item[0], item[1]))
        max_prior = max(item[0] for item in raw_clusters)
        clusters = tuple(
            TasteCluster(
                centroid=unit_center,
                prior=prior_k,
                prior_modulation=0.96 + 0.04 * (prior_k / max_prior),
                seed_count=member_count,
            )
            for prior_k, _, unit_center, member_count in raw_clusters
        )
        return TasteProfile(clusters=clusters, seed_count=n_seeds)

    def rank_candidates(
        self,
        profile: TasteProfile,
        candidate_ids: Sequence[str],
        candidate_vectors: Sequence[Sequence[float]] | np.ndarray,
        *,
        diversity: float = 0.0,
    ) -> dict[str, float]:
        """Score candidates with prior-modulated max-cluster cosine, CSLS, and optional MMR."""
        if profile.is_empty or len(candidate_ids) == 0:
            return {}
        if len(candidate_ids) != len(candidate_vectors):
            raise ValueError("candidate_ids and candidate_vectors must have equal length")

        mat = np.asarray(candidate_vectors, dtype=np.float32)
        if mat.ndim != 2 or mat.shape[1] == 0:
            return {}

        finite_mask = np.all(np.isfinite(mat), axis=1)
        norms = np.zeros(mat.shape[0], dtype=np.float32)
        if np.any(finite_mask):
            norms[finite_mask] = np.linalg.norm(mat[finite_mask], axis=1)
        valid_mask = finite_mask & (norms > 1e-9)
        if not np.any(valid_mask):
            return {}

        valid_ids = [
            str(tid)
            for tid, ok in zip(candidate_ids, valid_mask, strict=True)
            if ok
        ]
        unit_candidates = mat[valid_mask] / norms[valid_mask, None]
        m_count = int(unit_candidates.shape[0])

        centroids = np.asarray([c.centroid for c in profile.clusters], dtype=np.float32)
        modulations = np.asarray(
            [c.prior_modulation for c in profile.clusters], dtype=np.float32
        )

        # Streamed prior-modulated max-cluster cosine
        raw_cos = np.empty(m_count, dtype=np.float32)
        step = self._csls_batch_rows
        for start in range(0, m_count, step):
            end = min(m_count, start + step)
            dots = np.maximum(0.0, unit_candidates[start:end] @ centroids.T)
            raw_cos[start:end] = np.max(dots * modulations[None, :], axis=1)

        # Bounded-memory streamed CSLS anti-hubness scaling for candidate pool M >= 32
        if m_count >= self._csls_min_pool:
            s_ref = min(m_count, self._csls_ref_cap)
            ref_indices = np.linspace(0, m_count - 1, num=s_ref, dtype=np.int64)
            ref_unit = unit_candidates[ref_indices]
            ref_pos_by_cand = {int(c_idx): r_pos for r_pos, c_idx in enumerate(ref_indices)}
            k_eff = min(self._csls_k, s_ref - 1)

            r_knn = np.empty(m_count, dtype=np.float32)
            for start in range(0, m_count, step):
                end = min(m_count, start + step)
                sims = unit_candidates[start:end] @ ref_unit.T
                for local_row, global_idx in enumerate(range(start, end)):
                    ref_col = ref_pos_by_cand.get(global_idx)
                    if ref_col is not None:
                        sims[local_row, ref_col] = -np.inf
                top_k = np.partition(sims, -k_eff, axis=1)[:, -k_eff:]
                r_knn[start:end] = np.mean(top_k, axis=1)

            median_r_knn = float(np.median(r_knn))
            hub_penalty = np.maximum(0.0, r_knn - median_r_knn)
            adjusted_cos = np.clip(
                raw_cos - self._csls_penalty_weight * hub_penalty,
                0.0,
                1.0,
            )
        else:
            adjusted_cos = np.clip(raw_cos, 0.0, 1.0)

        percents = np.round(adjusted_cos.astype(np.float64) * 100.0, 1)
        lam = max(0.0, min(0.5, float(diversity)))

        # Sort descending by continuous adjusted_cos (then percent, then original order)
        desc_indices = sorted(
            range(m_count),
            key=lambda idx: (float(percents[idx]), float(adjusted_cos[idx])),
            reverse=True,
        )

        if lam <= 0.0 or m_count <= 1:
            return {valid_ids[idx]: float(percents[idx]) for idx in desc_indices}

        p_shortlist = min(m_count, self._mmr_shortlist_cap)
        shortlist_idx = desc_indices[:p_shortlist]
        remainder_idx = desc_indices[p_shortlist:]

        short_vecs = unit_candidates[shortlist_idx]
        short_rel = adjusted_cos[shortlist_idx].astype(np.float64)

        selected_positions: list[int] = [0]
        chosen = np.zeros(p_shortlist, dtype=bool)
        chosen[0] = True
        max_sim_to_selected = np.maximum(0.0, short_vecs @ short_vecs[0]).astype(np.float64)

        for _ in range(1, p_shortlist):
            mmr_scores = (1.0 - lam) * short_rel - lam * max_sim_to_selected
            mmr_scores[chosen] = -math.inf
            nxt = int(np.argmax(mmr_scores))
            chosen[nxt] = True
            selected_positions.append(nxt)
            if len(selected_positions) < p_shortlist:
                sims_new = np.maximum(0.0, short_vecs @ short_vecs[nxt]).astype(np.float64)
                np.maximum(max_sim_to_selected, sims_new, out=max_sim_to_selected)

        ranked: dict[str, float] = {}
        for pos in selected_positions:
            orig_idx = shortlist_idx[pos]
            ranked[valid_ids[orig_idx]] = float(percents[orig_idx])
        for orig_idx in remainder_idx:
            ranked[valid_ids[orig_idx]] = float(percents[orig_idx])
        return ranked

    def rerank_mmr(
        self,
        scores: Mapping[str, float],
        candidate_vectors: Mapping[str, Sequence[float] | np.ndarray],
        *,
        diversity: float = 0.0,
    ) -> dict[str, float]:
        """Apply greedy MMR diversity re-ranking over pre-computed ``{track_id: taste_percent}``."""
        if not scores:
            return {}
        ordered_items = sorted(scores.items(), key=lambda kv: float(kv[1]), reverse=True)
        lam = max(0.0, min(0.5, float(diversity)))
        if lam <= 0.0 or len(ordered_items) <= 1:
            return {tid: float(pct) for tid, pct in ordered_items}

        p_shortlist = min(len(ordered_items), self._mmr_shortlist_cap)
        shortlist = ordered_items[:p_shortlist]
        remainder = ordered_items[p_shortlist:]

        vec_rows: list[np.ndarray] = []
        rel_vals: list[float] = []
        embeddable_ids: list[tuple[str, float]] = []
        unembedded_tail: list[tuple[str, float]] = []
        for tid, pct in shortlist:
            raw_v = candidate_vectors.get(tid)
            if raw_v is None:
                unembedded_tail.append((tid, float(pct)))
                continue
            arr = np.asarray(raw_v, dtype=np.float32)
            norm = float(np.linalg.norm(arr)) if arr.ndim == 1 and np.all(np.isfinite(arr)) else 0.0
            if norm <= 1e-9:
                unembedded_tail.append((tid, float(pct)))
                continue
            vec_rows.append(arr / norm)
            rel_vals.append(max(0.0, min(1.0, float(pct) / 100.0)))
            embeddable_ids.append((tid, float(pct)))

        if len(embeddable_ids) <= 1:
            return {tid: float(pct) for tid, pct in ordered_items}

        short_vecs = np.stack(vec_rows, axis=0)
        short_rel = np.asarray(rel_vals, dtype=np.float64)
        n_short = len(embeddable_ids)
        chosen = np.zeros(n_short, dtype=bool)
        chosen[0] = True
        selected_order = [0]
        max_sim = np.maximum(0.0, short_vecs @ short_vecs[0]).astype(np.float64)

        for _ in range(1, n_short):
            mmr = (1.0 - lam) * short_rel - lam * max_sim
            mmr[chosen] = -math.inf
            nxt = int(np.argmax(mmr))
            chosen[nxt] = True
            selected_order.append(nxt)
            if len(selected_order) < n_short:
                sims_new = np.maximum(0.0, short_vecs @ short_vecs[nxt]).astype(np.float64)
                np.maximum(max_sim, sims_new, out=max_sim)

        out: dict[str, float] = {}
        for pos in selected_order:
            tid, pct = embeddable_ids[pos]
            out[tid] = pct
        for tid, pct in unembedded_tail:
            out[tid] = pct
        for tid, pct in remainder:
            out[tid] = float(pct)
        return out

    @staticmethod
    def combine_cluster_scores(
        profile: TasteProfile,
        per_cluster_scores: Sequence[Mapping[str, float]],
    ) -> dict[str, float]:
        """Combine per-centroid ``{track_id: percent}`` maps via prior-modulated max."""
        if profile.is_empty or not per_cluster_scores:
            return {}
        combined: dict[str, float] = {}
        for cluster, score_map in zip(profile.clusters, per_cluster_scores, strict=False):
            mod = cluster.prior_modulation
            for tid, pct in score_map.items():
                val = round(max(0.0, min(100.0, float(pct) * mod)), 1)
                prev = combined.get(tid)
                if prev is None or val > prev:
                    combined[tid] = val
        return combined


__all__ = [
    "DEFAULT_CSLS_K",
    "DEFAULT_CSLS_MIN_POOL",
    "DEFAULT_MAX_CLUSTERS",
    "DEFAULT_MMR_SHORTLIST_CAP",
    "SklearnTasteEngine",
    "TasteCluster",
    "TasteProfile",
]
