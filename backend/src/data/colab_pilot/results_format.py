"""Versioned Colab result schema and strict pre-write validation via Pydantic v2 + orjson."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal

import orjson
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictFloat,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
)

from domain.value_objects.audio_features import BPM, CamelotKey, EmbeddingVector

RESULT_FORMAT_VERSION = "digdeeper.colab_index_result.v1"
EXPECTED_MODEL_ID = "laion/clap-htsat-unfused"
EXPECTED_MODEL_REVISION = "8fa0f1c6d0433df6e97c127f64b2a1d6c0dcda8a"
EXPECTED_EMBEDDING_DIMENSION = 512
EXPECTED_DTYPE = "float16"
MAEST_RESULT_FORMAT_VERSION = "digdeeper.colab_maest_result.v1"
EXPECTED_MAEST_MODEL_ID = "discogs-maest-30s-pw-129e-519l"
EXPECTED_MAEST_MODEL_SHA256 = (
    "d6044e642b6ae295ee1164cc52b33ac663e247f03b4b100a0af1a5edfab18cdb"
)
EXPECTED_MAEST_DIMENSION = 519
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

_StrictFiniteNumber = Annotated[StrictFloat | StrictInt, Field(allow_inf_nan=False)]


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
    engine: Literal["clap", "maest"] = "clap"


@dataclass(frozen=True, slots=True)
class ValidatedMaestOutcome:
    """One validated per-track Discogs-MAEST result from the remote worker."""

    track_id: str
    status: Literal["ok", "error", "skipped"]
    embedding: EmbeddingVector | None = None
    style_tags: tuple[str, ...] = ()
    error: str | None = None


@dataclass(frozen=True, slots=True)
class ValidatedMaestResults:
    """Fully validated MAEST result payload ready for dry-run inspection or import."""

    manifest_sha256: str
    outcomes: tuple[ValidatedMaestOutcome, ...]
    model: Mapping[str, Any]
    preprocessing: Mapping[str, Any]
    runtime: Mapping[str, Any]
    engine: Literal["maest"] = "maest"


class _OutcomeSchema(BaseModel):
    model_config = ConfigDict(extra="allow", allow_inf_nan=False)

    track_id: StrictStr
    status: Literal["ok", "error", "skipped"]
    bpm: _StrictFiniteNumber | None = None
    camelot_key: StrictStr | None = None
    embedding: (
        Annotated[
            list[_StrictFiniteNumber],
            Field(
                min_length=EXPECTED_EMBEDDING_DIMENSION,
                max_length=EXPECTED_EMBEDDING_DIMENSION,
            ),
        ]
        | None
    ) = None
    error: StrictStr | None = None
    reason: StrictStr | None = None

    @field_validator("track_id")
    @classmethod
    def _non_blank_track_id(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Outcome has invalid track_id")
        return value


class _ResultsRootSchema(BaseModel):
    model_config = ConfigDict(extra="allow", allow_inf_nan=False)

    format_version: StrictStr
    manifest_sha256: StrictStr
    manifest_track_count: StrictInt = Field(ge=1)
    model: dict[str, Any]
    preprocessing: dict[str, Any]
    runtime: dict[str, Any]
    outcomes: list[_OutcomeSchema]


class _MaestOutcomeSchema(BaseModel):
    model_config = ConfigDict(extra="allow", allow_inf_nan=False)

    track_id: StrictStr
    status: Literal["ok", "error", "skipped"]
    embedding: (
        Annotated[
            list[_StrictFiniteNumber],
            Field(
                min_length=EXPECTED_MAEST_DIMENSION,
                max_length=EXPECTED_MAEST_DIMENSION,
            ),
        ]
        | None
    ) = None
    style_tags: list[StrictStr] = Field(default_factory=list)
    error: StrictStr | None = None
    reason: StrictStr | None = None

    @field_validator("track_id")
    @classmethod
    def _non_blank_track_id(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Outcome has invalid track_id")
        return value


class _MaestResultsRootSchema(BaseModel):
    model_config = ConfigDict(extra="allow", allow_inf_nan=False)

    format_version: StrictStr
    manifest_sha256: StrictStr
    manifest_track_count: StrictInt = Field(ge=1)
    model: dict[str, Any]
    preprocessing: dict[str, Any] = Field(default_factory=dict)
    runtime: dict[str, Any]
    outcomes: list[_MaestOutcomeSchema]


def _validate_model_block(model: Mapping[str, Any]) -> Mapping[str, Any]:
    if model.get("model_id") != EXPECTED_MODEL_ID:
        raise ValueError(
            f"Unexpected model_id {model.get('model_id')!r}; expected {EXPECTED_MODEL_ID!r}"
        )
    if model.get("model_revision") != EXPECTED_MODEL_REVISION:
        raise ValueError(
            f"Unexpected model_revision {model.get('model_revision')!r}; "
            f"expected {EXPECTED_MODEL_REVISION!r}"
        )
    if (
        isinstance(model.get("embedding_dimension"), bool)
        or model.get("embedding_dimension") != EXPECTED_EMBEDDING_DIMENSION
    ):
        raise ValueError(
            f"Unexpected embedding_dimension {model.get('embedding_dimension')!r}; "
            f"expected {EXPECTED_EMBEDDING_DIMENSION}"
        )
    if model.get("dtype") != EXPECTED_DTYPE:
        raise ValueError(
            f"Unexpected embedding dtype {model.get('dtype')!r}; expected {EXPECTED_DTYPE!r}"
        )
    return dict(model)


def _validate_preprocessing_block(pre: Mapping[str, Any]) -> Mapping[str, Any]:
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


def _build_embedding_vector(
    raw_vec: list[float | int] | None,
    track_id: str,
    *,
    dimension: int = EXPECTED_EMBEDDING_DIMENSION,
) -> EmbeddingVector:
    if raw_vec is None:
        raise ValueError(f"Track {track_id!r} embedding must be a list")
    floats = tuple(float(v) for v in raw_vec)
    if not all(math.isfinite(v) for v in floats):
        raise ValueError(f"Track {track_id!r} embedding contains NaN or Inf")
    norm = math.hypot(*floats)
    if not math.isfinite(norm) or norm <= 0.0:
        raise ValueError(f"Track {track_id!r} embedding has zero norm")
    if abs(norm - 1.0) > NORM_TOLERANCE:
        raise ValueError(
            f"Track {track_id!r} embedding is not L2-normalized (norm={norm:.6f})"
        )
    return EmbeddingVector(values=floats, dimension=dimension)


def _validate_maest_model_block(model: Mapping[str, Any]) -> Mapping[str, Any]:
    if model.get("model_id") != EXPECTED_MAEST_MODEL_ID:
        raise ValueError(
            f"Unexpected MAEST model_id {model.get('model_id')!r}; "
            f"expected {EXPECTED_MAEST_MODEL_ID!r}"
        )
    model_sha = model.get("model_sha256")
    if model_sha is not None and model_sha != EXPECTED_MAEST_MODEL_SHA256:
        raise ValueError(
            f"Unexpected MAEST model_sha256 {model_sha!r}; "
            f"expected {EXPECTED_MAEST_MODEL_SHA256!r}"
        )
    if (
        isinstance(model.get("embedding_dimension"), bool)
        or model.get("embedding_dimension") != EXPECTED_MAEST_DIMENSION
    ):
        raise ValueError(
            f"Unexpected MAEST embedding_dimension {model.get('embedding_dimension')!r}; "
            f"expected {EXPECTED_MAEST_DIMENSION}"
        )
    if model.get("dtype") != EXPECTED_DTYPE:
        raise ValueError(
            f"Unexpected MAEST embedding dtype {model.get('dtype')!r}; "
            f"expected {EXPECTED_DTYPE!r}"
        )
    return dict(model)


def _decode_json_root(payload: Any) -> Mapping[str, Any]:
    raw_obj: Any = payload
    if isinstance(payload, (bytes, bytearray, memoryview, str)):
        raw_bytes = (
            payload.encode("utf-8")
            if isinstance(payload, str)
            else bytes(payload)
        )
        try:
            raw_obj = orjson.loads(raw_bytes)
        except orjson.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in results payload: {exc}") from exc
    if not isinstance(raw_obj, Mapping):
        raise ValueError("Results file root must be a JSON object")
    return raw_obj


def _convert_maest_outcomes(
    parsed_outcomes: Sequence[_MaestOutcomeSchema],
    *,
    expected_track_ids: Sequence[str] | None,
) -> tuple[ValidatedMaestOutcome, ...]:
    expected_set: set[str] | None = None
    if expected_track_ids is not None:
        expected_set = set(expected_track_ids)
        if len(expected_set) != len(expected_track_ids):
            raise ValueError("expected_track_ids contains duplicate IDs")

    seen_ids: set[str] = set()
    validated: list[ValidatedMaestOutcome] = []
    for entry in parsed_outcomes:
        track_id = entry.track_id
        if track_id in seen_ids:
            raise ValueError(f"Duplicate track_id {track_id!r} in results outcomes")
        if expected_set is not None and track_id not in expected_set:
            raise ValueError(f"Unknown track_id {track_id!r} not present in manifest")
        seen_ids.add(track_id)

        if entry.status == "ok":
            emb = _build_embedding_vector(
                entry.embedding, track_id, dimension=EXPECTED_MAEST_DIMENSION
            )
            tags = tuple(tag.strip() for tag in entry.style_tags if tag.strip())
            validated.append(
                ValidatedMaestOutcome(
                    track_id=track_id,
                    status="ok",
                    embedding=emb,
                    style_tags=tags,
                )
            )
        else:
            err = entry.error or entry.reason
            if not isinstance(err, str) or not err.strip():
                raise ValueError(
                    f"Outcome ({entry.status}) for {track_id!r} must include a non-empty error/reason string"
                )
            validated.append(
                ValidatedMaestOutcome(
                    track_id=track_id,
                    status=entry.status,
                    error=err.strip(),
                )
            )

    if expected_track_ids is not None:
        missing_ids = [tid for tid in expected_track_ids if tid not in seen_ids]
        if missing_ids:
            sample = ", ".join(missing_ids[:5])
            raise ValueError(
                f"Results missing {len(missing_ids)} manifest track ID(s): {sample}"
            )

    return tuple(validated)


def validate_maest_results(
    payload: Any,
    *,
    expected_manifest_sha256: str | None = None,
    expected_track_ids: Sequence[str] | None = None,
) -> ValidatedMaestResults:
    """Validate an entire Colab MAEST result payload before DB access."""
    raw_obj = _decode_json_root(payload)
    try:
        parsed = _MaestResultsRootSchema.model_validate(raw_obj)
    except ValidationError as exc:
        raise ValueError(f"Invalid Colab MAEST results schema: {exc}") from exc

    if parsed.format_version != MAEST_RESULT_FORMAT_VERSION:
        raise ValueError(
            f"Unsupported MAEST results format_version {parsed.format_version!r}; "
            f"expected {MAEST_RESULT_FORMAT_VERSION!r}"
        )

    actual_sha = parsed.manifest_sha256
    if len(actual_sha) != 64:
        raise ValueError(f"Invalid manifest_sha256 {actual_sha!r}")
    if expected_manifest_sha256 is not None and actual_sha != expected_manifest_sha256:
        raise ValueError(
            f"Manifest SHA-256 mismatch: results have {actual_sha!r}, "
            f"manifest has {expected_manifest_sha256!r}"
        )

    if (
        expected_track_ids is not None
        and parsed.manifest_track_count != len(expected_track_ids)
    ):
        raise ValueError(
            f"manifest_track_count mismatch: results have {parsed.manifest_track_count!r}, "
            f"manifest has {len(expected_track_ids)}"
        )

    model = _validate_maest_model_block(parsed.model)
    validated = _convert_maest_outcomes(
        parsed.outcomes,
        expected_track_ids=expected_track_ids,
    )
    if expected_track_ids is None and len(validated) != parsed.manifest_track_count:
        raise ValueError(
            f"manifest_track_count ({parsed.manifest_track_count}) does not match "
            f"outcome count ({len(validated)})"
        )

    return ValidatedMaestResults(
        manifest_sha256=actual_sha,
        outcomes=validated,
        model=model,
        preprocessing=dict(parsed.preprocessing),
        runtime=dict(parsed.runtime),
    )


def _convert_outcomes(
    parsed_outcomes: Sequence[_OutcomeSchema],
    *,
    expected_track_ids: Sequence[str] | None,
) -> tuple[ValidatedOutcome, ...]:
    expected_set: set[str] | None = None
    if expected_track_ids is not None:
        expected_set = set(expected_track_ids)
        if len(expected_set) != len(expected_track_ids):
            raise ValueError("expected_track_ids contains duplicate IDs")

    seen_ids: set[str] = set()
    validated: list[ValidatedOutcome] = []
    for entry in parsed_outcomes:
        track_id = entry.track_id
        if track_id in seen_ids:
            raise ValueError(f"Duplicate track_id {track_id!r} in results outcomes")
        if expected_set is not None and track_id not in expected_set:
            raise ValueError(f"Unknown track_id {track_id!r} not present in manifest")
        seen_ids.add(track_id)

        if entry.status == "ok":
            bpm_obj = BPM(float(entry.bpm)) if entry.bpm is not None else None
            key_obj = (
                CamelotKey(entry.camelot_key)
                if entry.camelot_key is not None
                else None
            )
            emb = _build_embedding_vector(entry.embedding, track_id)
            validated.append(
                ValidatedOutcome(
                    track_id=track_id,
                    status="ok",
                    bpm=bpm_obj,
                    key=key_obj,
                    embedding=emb,
                )
            )
        else:
            err = entry.error or entry.reason
            if not isinstance(err, str) or not err.strip():
                raise ValueError(
                    f"Outcome ({entry.status}) for {track_id!r} must include a non-empty error/reason string"
                )
            validated.append(
                ValidatedOutcome(
                    track_id=track_id,
                    status=entry.status,
                    error=err.strip(),
                )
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
    """Validate an entire Colab result payload (raw JSON bytes/str or Mapping) before DB access."""
    raw_obj: Any = payload
    if isinstance(payload, (bytes, bytearray, memoryview, str)):
        raw_bytes = (
            payload.encode("utf-8")
            if isinstance(payload, str)
            else bytes(payload)
        )
        try:
            raw_obj = orjson.loads(raw_bytes)
        except orjson.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in results payload: {exc}") from exc

    if not isinstance(raw_obj, Mapping):
        raise ValueError("Results file root must be a JSON object")

    try:
        parsed = _ResultsRootSchema.model_validate(raw_obj)
    except ValidationError as exc:
        raise ValueError(f"Invalid Colab results schema: {exc}") from exc

    if parsed.format_version != RESULT_FORMAT_VERSION:
        raise ValueError(
            f"Unsupported results format_version {parsed.format_version!r}; "
            f"expected {RESULT_FORMAT_VERSION!r}"
        )

    actual_sha = parsed.manifest_sha256
    if len(actual_sha) != 64:
        raise ValueError(f"Invalid manifest_sha256 {actual_sha!r}")
    if expected_manifest_sha256 is not None and actual_sha != expected_manifest_sha256:
        raise ValueError(
            f"Manifest SHA-256 mismatch: results have {actual_sha!r}, "
            f"manifest has {expected_manifest_sha256!r}"
        )

    if (
        expected_track_ids is not None
        and parsed.manifest_track_count != len(expected_track_ids)
    ):
        raise ValueError(
            f"manifest_track_count mismatch: results have {parsed.manifest_track_count!r}, "
            f"manifest has {len(expected_track_ids)}"
        )

    model = _validate_model_block(parsed.model)
    preprocessing = _validate_preprocessing_block(parsed.preprocessing)
    validated = _convert_outcomes(
        parsed.outcomes,
        expected_track_ids=expected_track_ids,
    )
    if expected_track_ids is None and len(validated) != parsed.manifest_track_count:
        raise ValueError(
            f"manifest_track_count ({parsed.manifest_track_count}) does not match "
            f"outcome count ({len(validated)})"
        )

    return ValidatedResults(
        manifest_sha256=actual_sha,
        outcomes=validated,
        model=model,
        preprocessing=preprocessing,
        runtime=dict(parsed.runtime),
    )


__all__ = [
    "EXPECTED_DTYPE",
    "EXPECTED_EMBEDDING_DIMENSION",
    "EXPECTED_MAEST_DIMENSION",
    "EXPECTED_MAEST_MODEL_ID",
    "EXPECTED_MAEST_MODEL_SHA256",
    "EXPECTED_MODEL_ID",
    "EXPECTED_MODEL_REVISION",
    "EXPECTED_PREPROCESSING",
    "MAEST_RESULT_FORMAT_VERSION",
    "NORM_TOLERANCE",
    "RESULT_FORMAT_VERSION",
    "ValidatedMaestOutcome",
    "ValidatedMaestResults",
    "ValidatedOutcome",
    "ValidatedResults",
    "validate_maest_results",
    "validate_results_payload",
]
