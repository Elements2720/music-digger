"""Tests for Pillar 1 algorithmic adapters: SciPy ATSP, Hungarian aligner, and Sklearn taste engine."""

from __future__ import annotations

import itertools
import math

import numpy as np
import pytest

from data.ml.sequence_optimizer import SciPySequenceOptimizer
from data.ml.taste_engine import SklearnTasteEngine
from data.ml.tracklist_aligner import HungarianTracklistAligner
from domain.entities.track import TrackReference
from domain.value_objects.audio_features import TimeRange


def _path_score(matrix: list[list[float]], order: tuple[int, ...]) -> float:
    if len(order) <= 1:
        return 0.0
    return sum(matrix[order[k]][order[k + 1]] for k in range(len(order) - 1))


def _reversed_two_opt_baseline(
    matrix: list[list[float]], *, lock_first: bool = False
) -> tuple[int, ...]:
    """Legacy symmetric-assumption 2-opt baseline (reverses sub-paths without direction check)."""
    n = len(matrix)
    if n <= 1:
        return tuple(range(n))
    order = list(range(n))
    start_idx = 1 if lock_first else 0
    improved = True
    while improved:
        improved = False
        base = _path_score(matrix, tuple(order))
        for i in range(start_idx, n - 1):
            for j in range(i + 1, n):
                cand = order[:i] + list(reversed(order[i : j + 1])) + order[j + 1 :]
                if _path_score(matrix, tuple(cand)) > base + 1e-6:
                    order = cand
                    improved = True
                    break
            if improved:
                break
    return tuple(order)


# ---------------------------------------------------------------------------
# SciPySequenceOptimizer
# ---------------------------------------------------------------------------


def test_sequence_optimizer_handles_trivial_sizes() -> None:
    opt = SciPySequenceOptimizer()

    assert opt.optimize([], lock_first=False) == ()
    assert opt.optimize([], lock_first=True) == ()
    assert opt.optimize([[0.0]], lock_first=False) == (0,)
    assert opt.optimize([[0.0]], lock_first=True) == (0,)

    asymmetric_2 = [
        [0.0, 42.0],
        [96.0, 0.0],
    ]
    assert opt.optimize(asymmetric_2, lock_first=False) == (1, 0)
    assert opt.optimize(asymmetric_2, lock_first=True) == (0, 1)


def test_sequence_optimizer_finds_exact_global_optimum_on_asymmetric_ramp_up_n10() -> None:
    """Exact HiGHS MILP must find the global max open Hamiltonian path on N=10 asymmetric ramp_up."""
    # Deliberately unordered BPMs where greedy & 2-opt get trapped by a decoy local jump.
    bpms = [128.0, 120.0, 134.0, 122.0, 136.0, 124.0, 130.0, 126.0, 132.0, 138.0]
    n = len(bpms)
    matrix: list[list[float]] = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(n):
            if i == j:
                continue
            delta = bpms[j] - bpms[i]
            # Asymmetric ramp_up reward (+2 BPM ideal, penalizes drops heavily)
            bpm_score = max(0.0, 100.0 - (delta - 2.0) ** 2 * 12.0)
            # Add a greedy trap from 120 -> 124 that strands 122
            trap_bonus = 4.0 if (bpms[i] == 120.0 and bpms[j] == 124.0) else 0.0
            matrix[i][j] = round(bpm_score + trap_bonus, 2)

    opt = SciPySequenceOptimizer()

    # 1. Unconstrained start (lock_first=False)
    best_unlocked = opt.optimize(matrix, lock_first=False)
    assert len(best_unlocked) == n
    assert set(best_unlocked) == set(range(n))

    # Compare against exhaustive 7-node check and against greedy/2-opt on N=10:
    # True ascending chain 120->122->124->126->128->130->132->134->136->138 achieves 9 * 100 = 900!
    ascending = tuple(sorted(range(n), key=lambda idx: bpms[idx]))
    assert _path_score(matrix, best_unlocked) >= _path_score(matrix, ascending) - 1e-6
    assert _path_score(matrix, best_unlocked) > _path_score(
        matrix, _reversed_two_opt_baseline(matrix, lock_first=False)
    )

    # 2. Locked opener (lock_first=True -> index 0 at 128 BPM must stay first!)
    best_locked = opt.optimize(matrix, lock_first=True)
    assert best_locked[0] == 0
    assert len(best_locked) == n
    assert set(best_locked) == set(range(n))

    # Brute-force check over all 9! = 362,880 locked permutations to prove exact global optimality!
    exact_locked_max = max(
        _path_score(matrix, (0, *perm)) for perm in itertools.permutations(range(1, n))
    )
    assert _path_score(matrix, best_locked) == pytest.approx(exact_locked_max, abs=1e-5)


def test_sequence_optimizer_simulated_annealing_fallback_above_45_nodes() -> None:
    """For N > 45, networkx simulated_annealing_tsp fallback returns valid high-scoring paths."""
    n = 50
    rng = np.random.default_rng(42)
    bpms = rng.uniform(118.0, 140.0, size=n)
    matrix: list[list[float]] = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(n):
            if i != j:
                delta = float(bpms[j] - bpms[i])
                matrix[i][j] = round(max(0.0, 100.0 - (delta - 0.5) ** 2 * 8.0), 2)

    opt = SciPySequenceOptimizer()
    unlocked = opt.optimize(matrix, lock_first=False)
    assert len(unlocked) == n
    assert set(unlocked) == set(range(n))
    assert _path_score(matrix, unlocked) > _path_score(matrix, tuple(range(n)))

    locked = opt.optimize(matrix, lock_first=True)
    assert locked[0] == 0
    assert len(locked) == n
    assert set(locked) == set(range(n))


# ---------------------------------------------------------------------------
# HungarianTracklistAligner
# ---------------------------------------------------------------------------


def test_hungarian_aligner_assigns_1_to_1_on_240s_passages_and_rejects_out_of_window() -> None:
    aligner = HungarianTracklistAligner()
    passages = (
        TimeRange(0.0, 240.0),
        TimeRange(240.0, 480.0),
        TimeRange(480.0, 720.0),
    )
    # Ref 0 at 232s is inside Passage 0 [0, 240) (delta=+232) AND inside Passage 1's
    # 30s lead window (232 - 240 = -8s). Ref 1 at 12s only fits Passage 0 (delta=+12).
    # Ref 2 at 1800s is completely out-of-window for all 3 passages (Passage 2 must stay unmatched!).
    ref_p1_lead = TrackReference(artist="Anyma", title="Eternity", start_seconds=232.0)
    ref_p0 = TrackReference(artist="Massano", title="The Feeling", start_seconds=12.0)
    ref_out_of_window = TrackReference(
        artist="Unrelated", title="Encore", start_seconds=1800.0
    )

    aligned = aligner.align(
        passages,
        (ref_p1_lead, ref_p0, ref_out_of_window),
        lead_tolerance_seconds=30.0,
    )

    assert dict(aligned) == {
        0: ref_p0,
        1: ref_p1_lead,
    }
    assert 2 not in aligned


def test_hungarian_aligner_breaks_ties_by_confidence_and_matches_fuzzy_mix_titles() -> None:
    aligner = HungarianTracklistAligner()
    passages = (TimeRange(100.0, 340.0),)
    low_conf = TrackReference(
        artist="Artist A", title="Draft", confidence=0.5, start_seconds=105.0
    )
    high_conf = TrackReference(
        artist="Artist A", title="Verified", confidence=0.95, start_seconds=105.0
    )

    aligned = aligner.align(passages, (low_conf, high_conf), lead_tolerance_seconds=30.0)
    assert aligned[0] == high_conf

    # Fuzzy duplicate passage detection via rapidfuzz
    assert aligner.are_same_track("Anyma", "Eternity", "Anyma", "Eternity (Extended Mix)")
    assert aligner.are_same_track(
        "Anyma & Chris Avantgarde",
        "Eternity (Original Mix)",
        "Anyma",
        "Eternity (Extended Mix)",
    )
    assert not aligner.are_same_track("Anyma", "Track 1", "Anyma", "Track 2")
    assert not aligner.are_same_track(
        "Anyma", "Eternity (Massano Remix)", "Anyma", "Eternity (Cassian Remix)"
    )
    assert not aligner.are_same_track("Anyma", "Eternity", "Solomun", "Eternity")


# ---------------------------------------------------------------------------
# SklearnTasteEngine
# ---------------------------------------------------------------------------


def _unit_axis_vec(dim: int, axis: int, *, jitter_axis: int | None = None, jitter: float = 0.0) -> np.ndarray:
    v = np.zeros(dim, dtype=np.float32)
    v[axis] = 1.0
    if jitter_axis is not None:
        v[jitter_axis] = jitter
    return v / float(np.linalg.norm(v))


def test_taste_engine_multi_cluster_separates_orthogonal_genres_without_70_percent_collapse() -> None:
    """Two orthogonal taste pockets (N=12 >= 8) must keep >=95% affinity for BOTH genres."""
    dim = 32
    engine = SklearnTasteEngine()

    seeds: list[np.ndarray] = []
    # 6 Melodic Techno seeds near axis 0
    for k in range(6):
        seeds.append(_unit_axis_vec(dim, 0, jitter_axis=2 + k, jitter=0.05))
    # 6 Drum & Bass seeds near axis 1 (orthogonal to axis 0)
    for k in range(6):
        seeds.append(_unit_axis_vec(dim, 1, jitter_axis=10 + k, jitter=0.05))

    profile = engine.fit_profile(seeds)
    assert profile.seed_count == 12
    assert len(profile.clusters) >= 2

    cand_techno = _unit_axis_vec(dim, 0)
    cand_dnb = _unit_axis_vec(dim, 1)
    cand_unrelated = _unit_axis_vec(dim, 25)

    # Note: a single global centroid would score ~70.7% on both cand_techno and cand_dnb!
    scores = engine.rank_candidates(
        profile,
        ["techno_hit", "dnb_hit", "unrelated"],
        [cand_techno, cand_dnb, cand_unrelated],
        diversity=0.0,
    )
    assert scores["techno_hit"] >= 95.0
    assert scores["dnb_hit"] >= 95.0
    assert scores["unrelated"] < 15.0


def test_taste_engine_drops_non_positive_weights_and_fast_paths_small_seed_sets() -> None:
    dim = 16
    engine = SklearnTasteEngine()

    v0 = _unit_axis_vec(dim, 0)
    v1 = _unit_axis_vec(dim, 1)
    v_dropped = _unit_axis_vec(dim, 2)

    # N_valid = 2 (< 8) after dropping weight <= 0.0 -> K == 1 exact weighted average
    p_equal = engine.fit_profile([v0, v1, v_dropped], weights=[1.0, 1.0, 0.0])
    p_skewed = engine.fit_profile([v0, v1, v_dropped], weights=[4.0, 1.0, -2.0])

    assert p_equal.seed_count == 2
    assert len(p_equal.clusters) == 1
    assert p_skewed.seed_count == 2
    assert len(p_skewed.clusters) == 1

    s_equal = engine.rank_candidates(p_equal, ["c0", "c1", "c2"], [v0, v1, v_dropped])
    s_skewed = engine.rank_candidates(p_skewed, ["c0", "c1", "c2"], [v0, v1, v_dropped])

    assert s_equal["c2"] == 0.0
    assert s_skewed["c0"] > s_equal["c0"]
    assert s_skewed["c1"] < s_equal["c1"]


def test_taste_engine_dampens_prolific_single_artist_via_inv_sqrt_count() -> None:
    """16 tracks by one prolific artist vs 4 distinct artists must be dampened by 1/sqrt(16)."""
    dim = 16
    engine = SklearnTasteEngine()

    # 16 tracks by 'prolific_dj' along axis 0 + 4 tracks by 4 distinct artists along axis 1
    seeds = [_unit_axis_vec(dim, 0, jitter_axis=2 + (i % 6), jitter=0.02) for i in range(16)] + [
        _unit_axis_vec(dim, 1, jitter_axis=8 + i, jitter=0.02) for i in range(4)
    ]
    artists = ["prolific_dj"] * 16 + ["artist_a", "artist_b", "artist_c", "artist_d"]

    profile = engine.fit_profile(seeds, artist_keys=artists)
    assert len(profile.clusters) >= 2
    priors = sorted((c.prior for c in profile.clusters), reverse=True)
    # Without 1/sqrt(n), total mass on axis 0 would be 16 vs 4 (ratio 4.0).
    # With 1/sqrt(16) = 0.25 per seed, axis 0 total mass is 16 * 0.25 = 4.0 vs 4 * 1.0 = 4.0 (~1.0)!
    assert priors[0] / sum(priors) == pytest.approx(0.5, abs=0.05)


def test_taste_engine_csls_penalizes_dense_hub_vectors_and_mmr_diversifies_top_list() -> None:
    """CSLS (M >= 32) penalizes dense background hubs; MMR (diversity > 0) diversifies top results."""
    dim = 32
    engine = SklearnTasteEngine()

    # 8 seeds: 4 along axis 0, 4 along axis 1 -> two equal taste clusters
    seeds = [_unit_axis_vec(dim, 0, jitter_axis=4 + i, jitter=0.02) for i in range(4)] + [
        _unit_axis_vec(dim, 1, jitter_axis=8 + i, jitter=0.02) for i in range(4)
    ]
    profile = engine.fit_profile(seeds)

    # Build M = 40 candidates:
    # - 30 background "hub cloud" tracks pointing mostly along axis 2, with 'hub_cand' mixing
    #   axis 0 (cos = 0.707) + axis 2 (cos = 0.707) so it sits inside the dense axis-2 neighborhood!
    # - 'clean_cand' mixing axis 0 (cos = 0.707) + isolated axis 20 (cos = 0.707) -> SAME raw cosine
    #   to cluster 0, but isolated from the axis-2 hub cloud!
    cand_ids: list[str] = []
    cand_vecs: list[np.ndarray] = []

    hub_cand = (_unit_axis_vec(dim, 0) + _unit_axis_vec(dim, 2)) / math.sqrt(2.0)
    clean_cand = (_unit_axis_vec(dim, 0) + _unit_axis_vec(dim, 20)) / math.sqrt(2.0)
    cand_ids.extend(["hub_cand", "clean_cand"])
    cand_vecs.extend([hub_cand, clean_cand])

    # 5 near-duplicate clones of axis 0 (score ~100%) and 1 distinct track of axis 1 (score ~98%)
    for i in range(5):
        cand_ids.append(f"axis0_clone_{i}")
        cand_vecs.append(_unit_axis_vec(dim, 0, jitter_axis=12 + i, jitter=0.01))
    cand_ids.append("axis1_gem")
    cand_vecs.append(_unit_axis_vec(dim, 1, jitter_axis=18, jitter=0.65))

    # Fill remaining 32 candidates: 12 form a dense hub pocket around axis 2 + axis 0
    # (so hub_cand has top-10 neighbor similarity r_knn >> catalog median), while 20 span
    # diverse orthogonal catalog directions so median_r_knn reflects a realistic catalog.
    for i in range(12):
        cand_ids.append(f"hub_pocket_{i}")
        cand_vecs.append(_unit_axis_vec(dim, 2, jitter_axis=3 + (i % 4), jitter=0.01))
    for i in range(20):
        cand_ids.append(f"diverse_{i}")
        cand_vecs.append(_unit_axis_vec(dim, 10 + (i % 18), jitter_axis=29, jitter=0.03 * (i % 5)))

    no_mmr = engine.rank_candidates(profile, cand_ids, cand_vecs, diversity=0.0)
    # CSLS penalty: hub_cand has identical raw cosine to cluster 0 as clean_cand,
    # but sits in the dense axis-2 cloud (high r_knn > median_r_knn), so CSLS scores it lower!
    assert no_mmr["clean_cand"] > no_mmr["hub_cand"]

    # Without MMR, the top 5 are all 5 axis0_clone_* tracks before axis1_gem
    top5_no_mmr = list(no_mmr.keys())[:5]
    assert "axis1_gem" not in top5_no_mmr

    # With MMR diversity=0.35, axis1_gem jumps into the top 3 ahead of redundant axis0 clones,
    # while preserving each track's true taste_percent value!
    with_mmr = engine.rank_candidates(profile, cand_ids, cand_vecs, diversity=0.35)
    top3_mmr = list(with_mmr.keys())[:3]
    assert top3_mmr[0].startswith("axis0_clone_")
    assert "axis1_gem" in top3_mmr
    assert with_mmr["axis1_gem"] == no_mmr["axis1_gem"]


def test_taste_engine_exempt_artist_cap_mask_preserves_full_weight() -> None:
    """exempt_artist_cap_mask excludes exempt liked tracks from counts[a] and 1/sqrt(n) attenuation."""
    dim = 16
    engine = SklearnTasteEngine()

    # Case 1: K=1 analytical check (n_seeds = 5 >= 4).
    # 4 non-exempt tracks by 'prolific_dj' on axis 0 (weight 2.0 each)
    # + 1 exempt liked track by 'prolific_dj' on axis 1 (weight 3.0).
    # Expected: counts['prolific_dj'] == 4 (NOT 5), so axis 0 gets 4 * (2.0 / sqrt(4)) = 4.0
    # and the exempt track keeps full 3.0 on axis 1 -> centroid[1] / centroid[0] == 0.75.
    seeds_k1 = [_unit_axis_vec(dim, 0) for _ in range(4)] + [_unit_axis_vec(dim, 1)]
    weights_k1 = [2.0, 2.0, 2.0, 2.0, 3.0]
    artists_k1 = ["prolific_dj"] * 5

    p_exempt = engine.fit_profile(
        seeds_k1,
        weights=weights_k1,
        artist_keys=artists_k1,
        exempt_artist_cap_mask=[False, False, False, False, True],
    )
    assert len(p_exempt.clusters) == 1
    c_exempt = p_exempt.clusters[0].centroid
    assert c_exempt[1] / c_exempt[0] == pytest.approx(0.75, abs=1e-6)
    assert p_exempt.clusters[0].prior == pytest.approx(7.0, abs=1e-6)

    # Without exemption: counts['prolific_dj'] == 5, so ratio is 3.0 / 8.0 == 0.375.
    p_default = engine.fit_profile(
        seeds_k1, weights=weights_k1, artist_keys=artists_k1
    )
    c_default = p_default.clusters[0].centroid
    assert c_default[1] / c_default[0] == pytest.approx(0.375, abs=1e-6)

    # Case 2: Multi-cluster check with prolific artist (16 non-exempt + 1 exempt track).
    seeds_multi = (
        [_unit_axis_vec(dim, 0, jitter_axis=2 + (i % 4), jitter=0.01) for i in range(16)]
        + [_unit_axis_vec(dim, 1, jitter_axis=10, jitter=0.01)]
        + [_unit_axis_vec(dim, 1, jitter_axis=11 + i, jitter=0.01) for i in range(4)]
    )
    weights_multi = [2.0] * 16 + [3.0] + [1.0] * 4
    artists_multi = ["prolific_dj"] * 17 + ["solo_a", "solo_b", "solo_c", "solo_d"]
    exempt_multi = [False] * 16 + [True] + [False] * 4

    p_multi = engine.fit_profile(
        seeds_multi,
        weights=weights_multi,
        artist_keys=artists_multi,
        exempt_artist_cap_mask=exempt_multi,
    )
    axis0_mass = sum(c.prior for c in p_multi.clusters if abs(c.centroid[0]) > abs(c.centroid[1]))
    axis1_mass = sum(c.prior for c in p_multi.clusters if abs(c.centroid[1]) > abs(c.centroid[0]))
    # Axis 0: 16 * (2.0 / sqrt(16)) = 8.0. Axis 1: 3.0 (exempt) + 4 * 1.0 = 7.0.
    assert axis0_mass == pytest.approx(8.0, abs=1e-6)
    assert axis1_mass == pytest.approx(7.0, abs=1e-6)

    # Case 3: mismatched mask length raises ValueError.
    with pytest.raises(ValueError, match="exempt_artist_cap_mask"):
        engine.fit_profile(seeds_k1, exempt_artist_cap_mask=[True])
