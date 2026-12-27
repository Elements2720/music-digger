"""Versioned Colab result schemas and strict pre-write validation via Pydantic v2 + orjson."""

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

EXPECTED_DTYPE = "float16"
NORM_TOLERANCE = 0.02

_LEGACY_CLAP_RESULT_FORMAT_VERSION = "digdeeper.colab_index_result.v1"

MAEST_RESULT_FORMAT_VERSION = "digdeeper.colab_maest_result.v1"
EXPECTED_MAEST_MODEL_ID = "discogs-maest-30s-pw-129e-519l"
EXPECTED_MAEST_MODEL_SHA256 = (
    "d6044e642b6ae295ee1164cc52b33ac663e247f03b4b100a0af1a5edfab18cdb"
)
EXPECTED_MAEST_DIMENSION = 519

MULTI_RESULT_FORMAT_VERSION = "digdeeper.colab_multi_result.v2"
EXPECTED_MUQ_MULAN_MODEL_ID = "OpenMuQ/MuQ-MuLan-large"
EXPECTED_MUQ_MULAN_REVISION = "2e01c796b71dca71b45251384c04cd7b237c9020"
EXPECTED_MUQ_MULAN_DIMENSION = 512
EXPECTED_MUQ_LARGE_MODEL_ID = "OpenMuQ/MuQ-large-msd-iter"
EXPECTED_MUQ_LARGE_REVISION = "0562a57814f6f8bbd9fdea0a25921a2fce1a841a"
EXPECTED_MUQ_LARGE_DIMENSION = 1024
EXPECTED_MULTI_SAMPLE_RATE = 24_000
EXPECTED_MULTI_WINDOW_SECONDS = 10
EXPECTED_MULTI_WINDOW_POOLING = "uniform_l2"

_StrictFiniteNumber = Annotated[StrictFloat | StrictInt, Field(allow_inf_nan=False)]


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


@dataclass(frozen=True, slots=True)
class ValidatedMultiOutcome:
    """One validated per-track OpenMuQ (and optional MAEST + DSP) result."""

    track_id: str
    status: Literal["ok", "error", "skipped"]
    muq_mulan_embedding: EmbeddingVector | None = None
    muq_large_embedding: EmbeddingVector | None = None
    maest_embedding: EmbeddingVector | None = None
    style_tags: tuple[str, ...] = ()
    bpm: BPM | None = None
    key: CamelotKey | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class ValidatedMultiResults:
    """Fully validated v2 multi-model result payload."""

    manifest_sha256: str
    engine: Literal["muq", "all"]
    outcomes: tuple[ValidatedMultiOutcome, ...]
    models: Mapping[str, Any]
    preprocessing: Mapping[str, Any]
    runtime: Mapping[str, Any]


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


class _MultiOutcomeSchema(BaseModel):
    model_config = ConfigDict(extra="allow", allow_inf_nan=False)

    track_id: StrictStr
    status: Literal["ok", "error", "skipped"]
    muq_mulan_embedding: (
        Annotated[
            list[_StrictFiniteNumber],
            Field(
                min_length=EXPECTED_MUQ_MULAN_DIMENSION,
                max_length=EXPECTED_MUQ_MULAN_DIMENSION,
            ),
        ]
        | None
    ) = None
    muq_large_embedding: (
        Annotated[
            list[_StrictFiniteNumber],
            Field(
                min_length=EXPECTED_MUQ_LARGE_DIMENSION,
                max_length=EXPECTED_MUQ_LARGE_DIMENSION,
            ),
        ]
        | None
    ) = None
    maest_embedding: (
        Annotated[
            list[_StrictFiniteNumber],
            Field(
                min_length=EXPECTED_MAEST_DIMENSION,
                max_length=EXPECTED_MAEST_DIMENSION,
            ),
        ]
        | None
    ) = None
    style_tags: list[StrictStr] | None = None
    bpm: _StrictFiniteNumber | None = None
    camelot_key: StrictStr | None = None
    error: StrictStr | None = None
    reason: StrictStr | None = None

    @field_validator("track_id")
    @classmethod
    def _non_blank_track_id(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Outcome has invalid track_id")
        return value


class _MultiResultsRootSchema(BaseModel):
    model_config = ConfigDict(extra="allow", allow_inf_nan=False)

    format_version: StrictStr
    engine: Literal["muq", "all"]
    manifest_sha256: StrictStr
    manifest_track_count: StrictInt = Field(ge=1)
    models: dict[str, Any]
    preprocessing: dict[str, Any]
    runtime: dict[str, Any]
    outcomes: list[_MultiOutcomeSchema]


def _decode_json_root(payload: Any) -> Mapping[str, Any]:
    raw_obj: Any = payload
    if isinstance(payload, (bytes, bytearray, memoryview, str)):
        raw_bytes = (
            payload.encode("utf-8") if isinstance(payload, str) else bytes(payload)
        )
        try:
            raw_obj = orjson.loads(raw_bytes)
        except orjson.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in results payload: {exc}") from exc
    if not isinstance(raw_obj, Mapping):
        raise ValueError("Results file root must be a JSON object")
    return raw_obj


def detect_results_engine(raw_payload: Any) -> Literal["muq", "maest", "all"]:
    """Inspect a raw results root and return its engine, rejecting legacy CLAP."""
    raw_obj = _decode_json_root(raw_payload)
    fmt = raw_obj.get("format_version")
    if fmt == _LEGACY_CLAP_RESULT_FORMAT_VERSION:
        raise ValueError(
            f"Legacy CLAP result format {_LEGACY_CLAP_RESULT_FORMAT_VERSION!r} is no "
            "longer supported; re-export with engine='muq', 'maest', or 'all'."
        )
    if fmt == MAEST_RESULT_FORMAT_VERSION:
        return "maest"
    if fmt == MULTI_RESULT_FORMAT_VERSION:
        raw_engine = raw_obj.get("engine")
        if isinstance(raw_engine, str):
            cleaned = raw_engine.strip().lower()
            if cleaned in ("muq", "all"):
                return cleaned  # type: ignore[return-value]
        raise ValueError(
            f"Invalid engine {raw_engine!r} for {MULTI_RESULT_FORMAT_VERSION!r}; "
            "expected 'muq' or 'all'."
        )
    raise ValueError(
        f"Unsupported Colab results format_version {fmt!r}; expected "
        f"{MULTI_RESULT_FORMAT_VERSION!r} or {MAEST_RESULT_FORMAT_VERSION!r}."
    )


def _build_embedding_vector(
    raw_vec: list[float | int] | None,
    track_id: str,
    *,
    dimension: int,
    label: str = "embedding",
) -> EmbeddingVector:
    if raw_vec is None:
        raise ValueError(f"Track {track_id!r} {label} must be a list")
    floats = tuple(float(v) for v in raw_vec)
    if not all(math.isfinite(v) for v in floats):
        raise ValueError(f"Track {track_id!r} {label} contains NaN or Inf")
    norm = math.hypot(*floats)
    if not math.isfinite(norm) or norm <= 0.0:
        raise ValueError(f"Track {track_id!r} {label} has zero norm")
    if abs(norm - 1.0) > NORM_TOLERANCE:
        raise ValueError(
            f"Track {track_id!r} {label} is not L2-normalized (norm={norm:.6f})"
        )
    return EmbeddingVector(values=floats, dimension=dimension)


def _validate_maest_model_block(
    model: Mapping[str, Any], *, require_sha256: bool = False
) -> Mapping[str, Any]:
    if model.get("model_id") != EXPECTED_MAEST_MODEL_ID:
        raise ValueError(
            f"Unexpected MAEST model_id {model.get('model_id')!r}; "
            f"expected {EXPECTED_MAEST_MODEL_ID!r}"
        )
    model_sha = model.get("model_sha256")
    if require_sha256 and model_sha is None:
        raise ValueError(
            f"Missing MAEST model_sha256; expected {EXPECTED_MAEST_MODEL_SHA256!r}"
        )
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


def _validate_muq_model_entry(
    entry: Any,
    *,
    label: str,
    expected_model_id: str,
    expected_revision: str,
    expected_dimension: int,
) -> dict[str, Any]:
    if not isinstance(entry, Mapping):
        raise ValueError(f"models.{label} must be an object")
    if entry.get("model_id") != expected_model_id:
        raise ValueError(
            f"Unexpected models.{label}.model_id {entry.get('model_id')!r}; "
            f"expected {expected_model_id!r}"
        )
    if entry.get("model_revision") != expected_revision:
        raise ValueError(
            f"Unexpected models.{label}.model_revision {entry.get('model_revision')!r}; "
            f"expected {expected_revision!r}"
        )
    dim = entry.get("embedding_dimension")
    if isinstance(dim, bool) or dim != expected_dimension:
        raise ValueError(
            f"Unexpected models.{label}.embedding_dimension {dim!r}; "
            f"expected {expected_dimension}"
        )
    if entry.get("dtype") != EXPECTED_DTYPE:
        raise ValueError(
            f"Unexpected models.{label}.dtype {entry.get('dtype')!r}; "
            f"expected {EXPECTED_DTYPE!r}"
        )
    return dict(entry)


def _validate_multi_models_block(
    models: Mapping[str, Any], engine: Literal["muq", "all"]
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "muq_mulan": _validate_muq_model_entry(
            models.get("muq_mulan"),
            label="muq_mulan",
            expected_model_id=EXPECTED_MUQ_MULAN_MODEL_ID,
            expected_revision=EXPECTED_MUQ_MULAN_REVISION,
            expected_dimension=EXPECTED_MUQ_MULAN_DIMENSION,
        ),
        "muq_large": _validate_muq_model_entry(
            models.get("muq_large"),
            label="muq_large",
            expected_model_id=EXPECTED_MUQ_LARGE_MODEL_ID,
            expected_revision=EXPECTED_MUQ_LARGE_REVISION,
            expected_dimension=EXPECTED_MUQ_LARGE_DIMENSION,
        ),
    }
    if engine == "muq":
        if "maest" in models:
            raise ValueError("models must not declare 'maest' when engine='muq'")
    else:
        raw_maest = models.get("maest")
        if not isinstance(raw_maest, Mapping):
            raise ValueError("models.maest is required when engine='all'")
        out["maest"] = dict(_validate_maest_model_block(raw_maest, require_sha256=True))
    return out


def _validate_multi_preprocessing_block(
    pre: Mapping[str, Any], engine: Literal["muq", "all"]
) -> dict[str, Any]:
    sr = pre.get("sample_rate")
    if isinstance(sr, bool) or sr != EXPECTED_MULTI_SAMPLE_RATE:
        raise ValueError(
            f"Unexpected preprocessing.sample_rate={sr!r}; "
            f"expected {EXPECTED_MULTI_SAMPLE_RATE}"
        )
    win_s = pre.get("window_seconds")
    if isinstance(win_s, bool) or win_s != EXPECTED_MULTI_WINDOW_SECONDS:
        raise ValueError(
            f"Unexpected preprocessing.window_seconds={win_s!r}; "
            f"expected {EXPECTED_MULTI_WINDOW_SECONDS}"
        )
    pooling = pre.get("window_pooling")
    if pooling != EXPECTED_MULTI_WINDOW_POOLING:
        raise ValueError(
            f"Unexpected preprocessing.window_pooling={pooling!r}; "
            f"expected {EXPECTED_MULTI_WINDOW_POOLING!r}"
        )
    maest_pre = pre.get("maest")
    if maest_pre is not None:
        if engine == "muq":
            raise ValueError(
                "preprocessing.maest must not be present when engine='muq'"
            )
        if not isinstance(maest_pre, Mapping):
            raise ValueError("preprocessing.maest must be an object")
        vit_prec = maest_pre.get("vit_precision")
        if vit_prec is not None and vit_prec not in ("float16", "float32"):
            raise ValueError(
                f"Unexpected preprocessing.maest.vit_precision={vit_prec!r}; "
                "expected 'float16' or 'float32'"
            )
    return dict(pre)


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
                entry.embedding,
                track_id,
                dimension=EXPECTED_MAEST_DIMENSION,
                label="embedding",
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
    if raw_obj.get("format_version") == _LEGACY_CLAP_RESULT_FORMAT_VERSION:
        raise ValueError(
            f"Legacy CLAP result format {_LEGACY_CLAP_RESULT_FORMAT_VERSION!r} is no "
            "longer supported."
        )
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


def _convert_multi_outcomes(
    parsed_outcomes: Sequence[_MultiOutcomeSchema],
    *,
    engine: Literal["muq", "all"],
    expected_track_ids: Sequence[str] | None,
) -> tuple[ValidatedMultiOutcome, ...]:
    expected_set: set[str] | None = None
    if expected_track_ids is not None:
        expected_set = set(expected_track_ids)
        if len(expected_set) != len(expected_track_ids):
            raise ValueError("expected_track_ids contains duplicate IDs")

    seen_ids: set[str] = set()
    validated: list[ValidatedMultiOutcome] = []
    for entry in parsed_outcomes:
        track_id = entry.track_id
        if track_id in seen_ids:
            raise ValueError(f"Duplicate track_id {track_id!r} in results outcomes")
        if expected_set is not None and track_id not in expected_set:
            raise ValueError(f"Unknown track_id {track_id!r} not present in manifest")
        seen_ids.add(track_id)

        if entry.status == "ok":
            mulan_emb = _build_embedding_vector(
                entry.muq_mulan_embedding,
                track_id,
                dimension=EXPECTED_MUQ_MULAN_DIMENSION,
                label="muq_mulan_embedding",
            )
            large_emb = _build_embedding_vector(
                entry.muq_large_embedding,
                track_id,
                dimension=EXPECTED_MUQ_LARGE_DIMENSION,
                label="muq_large_embedding",
            )
            maest_emb: EmbeddingVector | None = None
            tags: tuple[str, ...] = ()
            bpm_obj: BPM | None = None
            key_obj: CamelotKey | None = None

            if engine == "muq":
                if entry.maest_embedding is not None:
                    raise ValueError(
                        f"Track {track_id!r} must not carry maest_embedding when engine='muq'"
                    )
            else:
                if entry.maest_embedding is None:
                    raise ValueError(
                        f"Track {track_id!r} requires maest_embedding when engine='all'"
                    )
                if entry.style_tags is None:
                    raise ValueError(
                        f"Track {track_id!r} requires style_tags list when engine='all'"
                    )
                maest_emb = _build_embedding_vector(
                    entry.maest_embedding,
                    track_id,
                    dimension=EXPECTED_MAEST_DIMENSION,
                    label="maest_embedding",
                )
                tags = tuple(tag.strip() for tag in entry.style_tags if tag.strip())
                bpm_obj = BPM(float(entry.bpm)) if entry.bpm is not None else None
                key_obj = (
                    CamelotKey(entry.camelot_key)
                    if entry.camelot_key is not None
                    else None
                )

            validated.append(
                ValidatedMultiOutcome(
                    track_id=track_id,
                    status="ok",
                    muq_mulan_embedding=mulan_emb,
                    muq_large_embedding=large_emb,
                    maest_embedding=maest_emb,
                    style_tags=tags,
                    bpm=bpm_obj,
                    key=key_obj,
                )
            )
        else:
            err = entry.error or entry.reason
            if not isinstance(err, str) or not err.strip():
                raise ValueError(
                    f"Outcome ({entry.status}) for {track_id!r} must include a non-empty error/reason string"
                )
            validated.append(
                ValidatedMultiOutcome(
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


def validate_multi_results(
    payload: Any,
    *,
    expected_manifest_sha256: str | None = None,
    expected_track_ids: Sequence[str] | None = None,
    expected_engine: Literal["muq", "all"] | None = None,
) -> ValidatedMultiResults:
    """Validate an entire Colab v2 multi-model result payload before DB access."""
    raw_obj = _decode_json_root(payload)
    if raw_obj.get("format_version") == _LEGACY_CLAP_RESULT_FORMAT_VERSION:
        raise ValueError(
            f"Legacy CLAP result format {_LEGACY_CLAP_RESULT_FORMAT_VERSION!r} is no "
            "longer supported; re-export with engine='muq', 'maest', or 'all'."
        )
    try:
        parsed = _MultiResultsRootSchema.model_validate(raw_obj)
    except ValidationError as exc:
        raise ValueError(f"Invalid Colab multi-model results schema: {exc}") from exc

    if parsed.format_version != MULTI_RESULT_FORMAT_VERSION:
        raise ValueError(
            f"Unsupported multi-model results format_version {parsed.format_version!r}; "
            f"expected {MULTI_RESULT_FORMAT_VERSION!r}"
        )
    if expected_engine is not None and parsed.engine != expected_engine:
        raise ValueError(
            f"Engine mismatch: expected engine={expected_engine!r}, "
            f"got {parsed.engine!r}"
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

    models = _validate_multi_models_block(parsed.models, parsed.engine)
    preprocessing = _validate_multi_preprocessing_block(
        parsed.preprocessing, parsed.engine
    )
    validated = _convert_multi_outcomes(
        parsed.outcomes,
        engine=parsed.engine,
        expected_track_ids=expected_track_ids,
    )
    if expected_track_ids is None and len(validated) != parsed.manifest_track_count:
        raise ValueError(
            f"manifest_track_count ({parsed.manifest_track_count}) does not match "
            f"outcome count ({len(validated)})"
        )

    return ValidatedMultiResults(
        manifest_sha256=actual_sha,
        engine=parsed.engine,
        outcomes=validated,
        models=models,
        preprocessing=preprocessing,
        runtime=dict(parsed.runtime),
    )


__all__ = [
    "EXPECTED_DTYPE",
    "EXPECTED_MAEST_DIMENSION",
    "EXPECTED_MAEST_MODEL_ID",
    "EXPECTED_MAEST_MODEL_SHA256",
    "EXPECTED_MULTI_SAMPLE_RATE",
    "EXPECTED_MULTI_WINDOW_POOLING",
    "EXPECTED_MULTI_WINDOW_SECONDS",
    "EXPECTED_MUQ_LARGE_DIMENSION",
    "EXPECTED_MUQ_LARGE_MODEL_ID",
    "EXPECTED_MUQ_LARGE_REVISION",
    "EXPECTED_MUQ_MULAN_DIMENSION",
    "EXPECTED_MUQ_MULAN_MODEL_ID",
    "EXPECTED_MUQ_MULAN_REVISION",
    "MAEST_RESULT_FORMAT_VERSION",
    "MULTI_RESULT_FORMAT_VERSION",
    "NORM_TOLERANCE",
    "ValidatedMaestOutcome",
    "ValidatedMaestResults",
    "ValidatedMultiOutcome",
    "ValidatedMultiResults",
    "detect_results_engine",
    "validate_maest_results",
    "validate_multi_results",
]
