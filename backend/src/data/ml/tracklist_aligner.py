"""Optimal 1-to-1 Hungarian comment-to-passage aligner and RapidFuzz duplicate matcher."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence

import numpy as np
from rapidfuzz import fuzz
from scipy.optimize import linear_sum_assignment

from domain._validation import normalize_artist_key, normalize_key
from domain.entities.track import TrackReference
from domain.interfaces.ml_algorithms import ITracklistAligner
from domain.value_objects.audio_features import TimeRange

_NEUTRAL_MIX_SUFFIX_RE = re.compile(
    r"\b(?:original\s+mix|extended\s+mix|club\s+mix|radio\s+edit|extended\s+version|"
    r"original\s+version|extended|original)\b"
)
_REMIX_TAG_RE = re.compile(
    r"[\(\[\-]\s*([^\)\]]*?\b(?:remix|rework|bootleg|flip|vip)\b[^\)\]]*)[\)\]]?",
    re.IGNORECASE,
)


def _extract_remix_credit(raw_title: str) -> str:
    match = _REMIX_TAG_RE.search(raw_title)
    if match is None:
        return ""
    norm = normalize_key(match.group(1))
    stripped = re.sub(r"\s+", " ", _NEUTRAL_MIX_SUFFIX_RE.sub(" ", norm)).strip()
    return stripped


def _canonical_title_for_fuzzy(title: str) -> str:
    norm = normalize_key(title) if title.strip() else ""
    if not norm:
        return ""
    stripped = re.sub(r"\s+", " ", _NEUTRAL_MIX_SUFFIX_RE.sub(" ", norm)).strip()
    return stripped or norm


class HungarianTracklistAligner(ITracklistAligner):
    """Aligns point/range comment timestamps to passages via ``scipy.optimize.linear_sum_assignment``."""

    def align(
        self,
        passages: Sequence[TimeRange],
        references: Sequence[TrackReference],
        *,
        lead_tolerance_seconds: float = 30.0,
    ) -> Mapping[int, TrackReference]:
        """Return ``{passage_index: matched_reference}`` without forcing out-of-window matches."""
        if lead_tolerance_seconds < 0.0 or not math.isfinite(lead_tolerance_seconds):
            raise ValueError("lead_tolerance_seconds must be a finite non-negative float")
        if not passages or not references:
            return {}

        valid_refs: list[tuple[TrackReference, float]] = []
        for ref in references:
            ref_start = (
                ref.start_seconds
                if ref.start_seconds is not None
                else (ref.timestamp.start_seconds if ref.timestamp is not None else None)
            )
            if ref_start is not None and math.isfinite(ref_start):
                valid_refs.append((ref, float(ref_start)))

        if not valid_refs:
            return {}

        num_passages = len(passages)
        num_refs = len(valid_refs)
        max_duration = max((p.duration_seconds for p in passages), default=0.0)
        max_valid_cost = max(max_duration, float(lead_tolerance_seconds)) + 1.0

        # Slack columns guarantee maximum-cardinality feasible matching first, minimum cost second,
        # while strictly rejecting every infeasible out-of-window pair (cost == inf_cost).
        slack_cost = float((min(num_passages, num_refs) + 1) * (max_valid_cost + 1.0))
        inf_cost = float((num_passages + num_refs + 2) * slack_cost)

        cost_matrix = np.full(
            (num_passages, num_refs + num_passages),
            inf_cost,
            dtype=np.float64,
        )
        for p_idx, passage in enumerate(passages):
            # Per-passage slack dummy option at column (num_refs + p_idx)
            cost_matrix[p_idx, num_refs + p_idx] = slack_cost
            p_start = passage.start_seconds
            p_dur = passage.duration_seconds
            for r_col, (ref, ref_start) in enumerate(valid_refs):
                delta = ref_start - p_start
                if -lead_tolerance_seconds <= delta < p_dur:
                    tie_break = (1.0 - float(ref.confidence)) * 1e-2
                    cost_matrix[p_idx, r_col] = abs(delta) + tie_break

        row_ind, col_ind = linear_sum_assignment(cost_matrix)
        aligned: dict[int, TrackReference] = {}
        for r_i, c_i in zip(row_ind, col_ind, strict=True):
            row = int(r_i)
            col = int(c_i)
            if col < num_refs and cost_matrix[row, col] < slack_cost:
                aligned[row] = valid_refs[col][0]
        return aligned

    def are_same_track(
        self,
        a_artist: str,
        a_title: str,
        b_artist: str,
        b_title: str,
    ) -> bool:
        """Return True when two identified passages refer to the same underlying track."""
        title_a = _canonical_title_for_fuzzy(a_title)
        title_b = _canonical_title_for_fuzzy(b_title)
        if not title_a or not title_b:
            return False

        artist_a = normalize_artist_key(a_artist) if a_artist.strip() else ""
        artist_b = normalize_artist_key(b_artist) if b_artist.strip() else ""
        if bool(artist_a) != bool(artist_b):
            return False
        if artist_a and artist_a != artist_b and fuzz.token_set_ratio(artist_a, artist_b) < 85.0:
            return False

        remix_a = _extract_remix_credit(a_title)
        remix_b = _extract_remix_credit(b_title)
        if bool(remix_a) != bool(remix_b):
            return False
        if remix_a and remix_b and float(fuzz.ratio(remix_a, remix_b)) < 90.0:
            return False

        if title_a == title_b:
            return True
        # Require exact token-set equivalence or >=90 fuzzy score so "Track 1" vs "Track 2"
        # and distinct remixes ("Massano Remix" vs "Cassian Remix") never collapse.
        return float(fuzz.token_set_ratio(title_a, title_b)) >= 90.0


__all__ = ["HungarianTracklistAligner"]
