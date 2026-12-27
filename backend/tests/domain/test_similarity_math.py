from __future__ import annotations

import dataclasses
import math

import pytest

from domain.similarity_math import (
    DomainMeans,
    center_and_normalize,
    dot_unit,
    select_domain_mean,
    soft_bpm_bonus,
)


def test_domain_means_validation_and_immutability() -> None:
    means = DomainMeans(
        preview_mean=[1.0, 0.0],  # type: ignore[arg-type]
        local_mean=[0.0, 1.0],  # type: ignore[arg-type]
        global_mean=[0.7, 0.7],  # type: ignore[arg-type]
        preview_count=20,
        local_count=18,
    )
    assert means.preview_mean == (1.0, 0.0)
    assert means.local_mean == (0.0, 1.0)
    assert means.global_mean == (0.7, 0.7)
    assert means.min_samples == 16
    assert isinstance(means.preview_mean, tuple)

    with pytest.raises(dataclasses.FrozenInstanceError):
        means.preview_count = 99  # type: ignore[misc]

    with pytest.raises(ValueError, match="preview_count"):
        DomainMeans(None, None, None, preview_count=-1, local_count=0)
    with pytest.raises(ValueError, match="local_count"):
        DomainMeans(None, None, None, preview_count=0, local_count=-1)
    with pytest.raises(ValueError, match="min_samples"):
        DomainMeans(None, None, None, preview_count=0, local_count=0, min_samples=0)
    with pytest.raises(TypeError, match="preview_count"):
        DomainMeans(None, None, None, preview_count=True, local_count=0)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="preview_mean"):
        DomainMeans("ab", None, None, preview_count=0, local_count=0)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="preview_mean"):
        DomainMeans((), None, None, preview_count=0, local_count=0)
    with pytest.raises(ValueError, match="preview_mean"):
        DomainMeans((float("nan"), 0.0), None, None, preview_count=0, local_count=0)
    with pytest.raises(ValueError, match="dimension"):
        DomainMeans(
            preview_mean=(1.0, 0.0),
            local_mean=(1.0, 0.0, 0.0),
            global_mean=None,
            preview_count=20,
            local_count=20,
        )


def test_select_domain_mean_symmetry_guard() -> None:
    p_mean = (1.0, 0.0)
    l_mean = (0.0, 1.0)
    g_mean = (0.5, 0.5)

    assert select_domain_mean(None, "preview") is None

    # Both domains >= min_samples AND both means non-None -> domain-specific
    full = DomainMeans(
        preview_mean=p_mean,
        local_mean=l_mean,
        global_mean=g_mean,
        preview_count=16,
        local_count=16,
        min_samples=16,
    )
    assert select_domain_mean(full, "preview") == p_mean
    assert select_domain_mean(full, None) == p_mean
    assert select_domain_mean(full, "local_core") == l_mean
    assert select_domain_mean(full, "local_segment") == l_mean

    # One domain below min_samples -> falls back to global_mean (never half-centers)
    local_short = DomainMeans(
        preview_mean=p_mean,
        local_mean=l_mean,
        global_mean=g_mean,
        preview_count=100,
        local_count=15,
        min_samples=16,
    )
    assert select_domain_mean(local_short, "preview") == g_mean
    assert select_domain_mean(local_short, "local_core") == g_mean

    preview_short = DomainMeans(
        preview_mean=p_mean,
        local_mean=l_mean,
        global_mean=g_mean,
        preview_count=15,
        local_count=100,
        min_samples=16,
    )
    assert select_domain_mean(preview_short, "local_core") == g_mean
    assert select_domain_mean(preview_short, "preview") == g_mean

    # Degenerate preview_mean=None even with high counts -> falls back to global_mean
    deg_preview = DomainMeans(
        preview_mean=None,
        local_mean=l_mean,
        global_mean=g_mean,
        preview_count=50,
        local_count=50,
        min_samples=16,
    )
    assert select_domain_mean(deg_preview, "preview") == g_mean
    assert select_domain_mean(deg_preview, "local_core") == g_mean

    # Degenerate local_mean=None even with high counts -> falls back to global_mean
    deg_local = DomainMeans(
        preview_mean=p_mean,
        local_mean=None,
        global_mean=g_mean,
        preview_count=50,
        local_count=50,
        min_samples=16,
    )
    assert select_domain_mean(deg_local, "local_core") == g_mean

    # Total below min_samples -> None (raw cosine fallback)
    too_small = DomainMeans(
        preview_mean=p_mean,
        local_mean=l_mean,
        global_mean=g_mean,
        preview_count=8,
        local_count=7,
        min_samples=16,
    )
    assert select_domain_mean(too_small, "preview") is None
    assert select_domain_mean(too_small, "local_core") is None

    # Total >= min_samples but global_mean is None -> None
    no_global = DomainMeans(
        preview_mean=p_mean,
        local_mean=None,
        global_mean=None,
        preview_count=20,
        local_count=5,
        min_samples=16,
    )
    assert select_domain_mean(no_global, "preview") is None

    with pytest.raises(TypeError, match="means"):
        select_domain_mean("not-means", "preview")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="embed_source"):
        select_domain_mean(full, "unknown")  # type: ignore[arg-type]


def test_center_and_normalize_edges() -> None:
    # mean=None normalizes to unit length
    unit = center_and_normalize((3.0, 4.0), None)
    assert unit is not None
    assert unit[0] == pytest.approx(0.6)
    assert unit[1] == pytest.approx(0.8)

    # Subtract mean and re-normalize
    centered = center_and_normalize((4.0, 4.0), (1.0, 0.0))
    assert centered is not None
    assert centered[0] == pytest.approx(0.6)
    assert centered[1] == pytest.approx(0.8)

    # Zero-norm after centering -> None
    assert center_and_normalize((1.0, 2.0), (1.0, 2.0)) is None
    assert center_and_normalize((0.0, 0.0), None) is None
    assert center_and_normalize((1e-10, 0.0), (0.0, 0.0)) is None

    # Dimension mismatch -> None
    assert center_and_normalize((1.0, 2.0), (1.0, 2.0, 3.0)) is None

    # Empty or non-finite -> None
    assert center_and_normalize((), None) is None
    assert center_and_normalize((float("nan"), 1.0), None) is None
    assert center_and_normalize((float("inf"), 1.0), None) is None


def test_dot_unit_clamps_to_unit_interval() -> None:
    assert dot_unit((1.0, 0.0), (0.0, 1.0)) == pytest.approx(0.0)
    assert dot_unit((1.0, 0.0), (1.0, 0.0)) == pytest.approx(1.0)
    assert dot_unit((1.0, 0.0), (-1.0, 0.0)) == pytest.approx(-1.0)
    assert dot_unit((1.0001, 0.0), (1.0001, 0.0)) == 1.0
    assert dot_unit((-1.0001, 0.0), (1.0001, 0.0)) == -1.0


def test_soft_bpm_bonus_values_and_invalid_inputs() -> None:
    assert soft_bpm_bonus(128.0, 128.0) == pytest.approx(0.05)
    assert soft_bpm_bonus(128.0, 134.0) == pytest.approx(0.05 / math.e)
    assert soft_bpm_bonus(134.0, 128.0) == pytest.approx(0.05 / math.e)
    assert soft_bpm_bonus(120.0, 132.0) == pytest.approx(0.05 * math.exp(-4.0))

    assert soft_bpm_bonus(None, 128.0) == 0.0
    assert soft_bpm_bonus(128.0, None) == 0.0
    assert soft_bpm_bonus(None, None) == 0.0
    assert soft_bpm_bonus(float("nan"), 128.0) == 0.0
    assert soft_bpm_bonus(128.0, float("inf")) == 0.0
    assert soft_bpm_bonus(float("-inf"), 128.0) == 0.0
