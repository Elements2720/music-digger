"""Versioned Colab result schema and strict pre-write validation."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from domain.value_objects.audio_features import BPM, CamelotKey, EmbeddingVector

RESULT_FORMAT_VERSION = "digdeeper.colab_index_result.v1"
EXPECTED_MODEL_ID = "laion/clap-htsat-unfused"
EXPECTED_MODEL_REVISION = "8fa0f1c6d0433df6e97c127f64b2a1d6c0dcda8a"
EXPECTED_EMBEDDING_DIMENSION = 512
EXPECTED_DTYPE = "float16"
EXPECTED_PREPROCESSING: dict[str, Any] = {
    "sample_rate": 48_000,
    "channels": 1,
    "window_seconds": 10,
    "max_window_samples": 480_000,
    "window_pooling": "mean_l2",
    "analysis_sample_rate": 22_050,
    "tempo_fold_low": 70.0,
    "tempo_fold_high": 175.0,
}
NORM_TOLERANCE = 0.02


@dataclass(frozen=True, slots=True)
class ValidatedOutcome:
    """One validated per-track result from the remote worker."""

    track_id: str
    status: Literal["ok", "error", "skipped"]
    bpm: BPM | None = None
    key: CamelotKey | None = None
    embedding: EmbeddingVector | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class ValidatedResults:
    """Fully validated result payload ready for dry-run inspection or import."""

    manifest_sha256: str
    outcomes: tuple[ValidatedOutcome, ...]
    model: Mapping[str, Any]
    preprocessing: Mapping[str, Any]
    runtime: Mapping[str, Any]


def _validate_model_block(model: Any) -> Mapping[str, Any]:
    if not isinstance(model, Mapping):
        raise ValueError("Results 'model' section must be a JSON object")
    if model.get("model_id") != EXPECTED_MODEL_ID:
        raise ValueError(
            f"Unexpected model_id {model.get('model_id')!r}; expected {EXPECTED_MODEL_ID!r}"
        )
    if model.get("model_revision") != EXPECTED_MODEL_REVISION:
        raise ValueError(
            f"Unexpected model_revision {model.get('model_revision')!r}; "
            f"expected {EXPECTED_MODEL_REVISION!r}"
        )
    if model.get("embedding_dimension") != EXPECTED_EMBEDDING_DIMENSION:
        raise ValueError(
            f"Unexpected embedding_dimension {model.get('embedding_dimension')!r}; "
            f"expected {EXPECTED_EMBEDDING_DIMENSION}"
        )
    if model.get("dtype") != EXPECTED_DTYPE:
        raise ValueError(
            f"Unexpected embedding dtype {model.get('dtype')!r}; expected {EXPECTED_DTYPE!r}"
        )
    return dict(model)


def _validate_preprocessing_block(pre: Any) -> Mapping[str, Any]:
    if not isinstance(pre, Mapping):
        raise ValueError("Results 'preprocessing' section must be a JSON object")
    for key, expected in EXPECTED_PREPROCESSING.items():
        actual = pre.get(key)
        if isinstance(expected, float):
            if (
                isinstance(actual, bool)
                or not isinstance(actual, (int, float))
                or not math.isclose(float(actual), expected, rel_tol=0.0, abs_tol=1e-6)
            ):
                raise ValueError(
                    f"Unexpected preprocessing.{key}={actual!r}; expected {expected!r}"
                )
        elif actual != expected or isinstance(actual, bool):
            raise ValueError(
                f"Unexpected preprocessing.{key}={actual!r}; expected {expected!r}"
            )
    return dict(pre)


def _validate_embedding(raw_vec: Any, track_id: str) -> EmbeddingVector:
    if not isinstance(raw_vec, list):
        raise ValueError(f"Track {track_id!r} embedding must be a list")
    if len(raw_vec) != EXPECTED_EMBEDDING_DIMENSION:
        raise ValueError(
            f"Track {track_id!r} embedding length {len(raw_vec)} != {EXPECTED_EMBEDDING_DIMENSION}"
        )
    values: list[float] = []
    sq_sum = 0.0
    for idx, item in enumerate(raw_vec):
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise ValueError(
                f"Track {track_id!r} embedding[{idx}] must be a finite number"
            )
        val = float(item)
        if not math.isfinite(val):
            raise ValueError(f"Track {track_id!r} embedding[{idx}] is not finite")
        values.append(val)
        sq_sum += val * val
    norm = math.sqrt(sq_sum)
    if norm <= 0.0:
        raise ValueError(f"Track {track_id!r} embedding has zero norm")
    if abs(norm - 1.0) > NORM_TOLERANCE:
        raise ValueError(
            f"Track {track_id!r} embedding is not L2-normalized (norm={norm:.6f})"
        )
    return EmbeddingVector(values=tuple(values), dimension=EXPECTED_EMBEDDING_DIMENSION)


def _validate_outcomes(
    raw_outcomes: Any,
    *,
    expected_track_ids: Sequence[str] | None,
) -> tuple[ValidatedOutcome, ...]:
    if not isinstance(raw_outcomes, list):
        raise ValueError("Results 'outcomes' must be a list")

    expected_set: set[str] | None = None
    if expected_track_ids is not None:
        expected_set = set(expected_track_ids)
        if len(expected_set) != len(expected_track_ids):
            raise ValueError("expected_track_ids contains duplicate IDs")

    seen_ids: set[str] = set()
    validated: list[ValidatedOutcome] = []
    for idx, entry in enumerate(raw_outcomes):
        if not isinstance(entry, Mapping):
            raise ValueError(f"Outcome at index {idx} must be a JSON object")
        track_id = entry.get("track_id")
        if not isinstance(track_id, str) or not track_id.strip():
            raise ValueError(f"Outcome at index {idx} has invalid track_id")
        if track_id in seen_ids:
            raise ValueError(f"Duplicate track_id {track_id!r} in results outcomes")
        if expected_set is not None and track_id not in expected_set:
            raise ValueError(f"Unknown track_id {track_id!r} not present in manifest")
        seen_ids.add(track_id)

        status = entry.get("status")
        if status == "ok":
            raw_bpm = entry.get("bpm")
            bpm_obj: BPM | None = None
            if raw_bpm is not None:
                if isinstance(raw_bpm, bool) or not isinstance(raw_bpm, (int, float)):
                    raise ValueError(
                        f"Track {track_id!r} has non-numeric bpm {raw_bpm!r}"
                    )
                bpm_obj = BPM(float(raw_bpm))

            raw_key = entry.get("camelot_key")
            key_obj: CamelotKey | None = None
            if raw_key is not None:
                key_obj = CamelotKey(raw_key)

            emb = _validate_embedding(entry.get("embedding"), track_id)
            validated.append(
                ValidatedOutcome(
                    track_id=track_id,
                    status="ok",
                    bpm=bpm_obj,
                    key=key_obj,
                    embedding=emb,
                )
            )
        elif status in ("error", "skipped"):
            err = entry.get("error") or entry.get("reason")
            if not isinstance(err, str) or not err.strip():
                raise ValueError(
                    f"Outcome ({status}) for {track_id!r} must include a non-empty error/reason string"
                )
            validated.append(
                ValidatedOutcome(
                    track_id=track_id,
                    status=status,
                    error=err.strip(),
                )
            )
        else:
            raise ValueError(
                f"Track {track_id!r} has invalid status {status!r}; expected 'ok', 'error', or 'skipped'"
            )

    if expected_track_ids is not None:
        missing_ids = [tid for tid in expected_track_ids if tid not in seen_ids]
        if missing_ids:
            sample = ", ".join(missing_ids[:5])
            raise ValueError(
                f"Results missing {len(missing_ids)} manifest track ID(s): {sample}"
            )

    return tuple(validated)


def validate_results_payload(
    payload: Any,
    *,
    expected_manifest_sha256: str | None = None,
    expected_track_ids: Sequence[str] | None = None,
) -> ValidatedResults:
    """Validate an entire Colab result payload before any local database access."""
    if not isinstance(payload, Mapping):
        raise ValueError("Results file root must be a JSON object")

    fmt = payload.get("format_version")
    if fmt != RESULT_FORMAT_VERSION:
        raise ValueError(
            f"Unsupported results format_version {fmt!r}; expected {RESULT_FORMAT_VERSION!r}"
        )

    actual_sha = payload.get("manifest_sha256")
    if not isinstance(actual_sha, str) or len(actual_sha) != 64:
        raise ValueError(f"Invalid manifest_sha256 {actual_sha!r}")
    if expected_manifest_sha256 is not None and actual_sha != expected_manifest_sha256:
        raise ValueError(
            f"Manifest SHA-256 mismatch: results have {actual_sha!r}, "
            f"manifest has {expected_manifest_sha256!r}"
        )

    manifest_count = payload.get("manifest_track_count")
    if isinstance(manifest_count, bool) or not isinstance(manifest_count, int) or manifest_count < 1:
        raise ValueError(f"Invalid manifest_track_count {manifest_count!r}")
    if expected_track_ids is not None and manifest_count != len(expected_track_ids):
        raise ValueError(
            f"manifest_track_count mismatch: results have {manifest_count!r}, "
            f"manifest has {len(expected_track_ids)}"
        )

    model = _validate_model_block(payload.get("model"))
    preprocessing = _validate_preprocessing_block(payload.get("preprocessing"))
    runtime = payload.get("runtime")
    if not isinstance(runtime, Mapping):
        raise ValueError("Results 'runtime' section must be a JSON object")

    validated = _validate_outcomes(
        payload.get("outcomes"),
        expected_track_ids=expected_track_ids,
    )
    if expected_track_ids is None and len(validated) != manifest_count:
        raise ValueError(
            f"manifest_track_count ({manifest_count}) does not match outcome count ({len(validated)})"
        )

    return ValidatedResults(
        manifest_sha256=actual_sha,
        outcomes=validated,
        model=model,
        preprocessing=preprocessing,
        runtime=dict(runtime),
    )


__all__ = [
    "EXPECTED_DTYPE",
    "EXPECTED_EMBEDDING_DIMENSION",
    "EXPECTED_MODEL_ID",
    "EXPECTED_MODEL_REVISION",
    "EXPECTED_PREPROCESSING",
    "NORM_TOLERANCE",
    "RESULT_FORMAT_VERSION",
    "ValidatedOutcome",
    "ValidatedResults",
    "validate_results_payload",
]
