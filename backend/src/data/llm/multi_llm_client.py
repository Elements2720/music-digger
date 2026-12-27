"""OpenAI-compatible local LLM client powered by ``AsyncOpenAI`` + ``json_repair``.

Works with Ollama, LM Studio, vLLM, llama.cpp, or any server exposing
``POST {LLM_BASE_URL}/chat/completions``. Uses Pydantic response schemas with
``json_repair`` fallback so prose prefixes (even with bracketed counts like
``Here are [25] tracks``), markdown fences, unescaped inner quotes, and local
servers rejecting ``response_format`` (HTTP 400) are handled reliably.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

import ftfy
import httpx
import json_repair
import openai
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from domain.entities.track import (
    SEED_CATEGORIES,
    SeedArtist,
    Track,
    TrackReference,
    TrackVibe,
)
from domain.interfaces.llm import ILLMService
from domain.value_objects.audio_features import TimeRange

from ..datasources.remote.rate_limiter import Sleep
from ..datasources.remote.retry import build_async_retrying
from ..errors import LLMError
from ..normalization import normalize_artist_key

LOGGER = logging.getLogger(__name__)

_CODE_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", flags=re.IGNORECASE)
_MAX_COMMENTS_CHARS: Final[int] = 16_000
_MAX_EXCLUDED_IN_PROMPT: Final[int] = 200


class _SeedArtistItemModel(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str = ""
    category: str | None = None
    priority_score: Any = 0.6


class _SeedArtistsEnvelopeModel(BaseModel):
    model_config = ConfigDict(extra="ignore")

    artists: list[Any]


class _TrackRefItemModel(BaseModel):
    model_config = ConfigDict(extra="ignore")

    artist: str
    title: str
    start_seconds: Any = None
    end_seconds: Any = None
    confidence: Any = 0.5


class _TracklistEnvelopeModel(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tracks: list[Any]


class _TrackVibeEnvelopeModel(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tags: Any = Field(default_factory=list)
    mood: Any = "Unknown"
    energy: Any = 0.5
    description: Any = ""


def _is_retryable_llm_exception(exc: BaseException) -> bool:
    if isinstance(
        exc,
        (
            openai.APIConnectionError,
            openai.APITimeoutError,
            openai.RateLimitError,
            openai.InternalServerError,
            httpx.TimeoutException,
            httpx.TransportError,
        ),
    ):
        return True
    if isinstance(exc, openai.APIStatusError):
        return exc.status_code == 429 or 500 <= exc.status_code < 600
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code == 429 or 500 <= exc.response.status_code < 600
    return False


class MultiLLMClient(ILLMService):
    """Async client for an OpenAI-compatible local chat-completions endpoint."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str = "local",
        model: str,
        http_client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 120.0,
        max_retries: int = 2,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        if not base_url or not base_url.strip():
            raise ValueError("base_url must not be empty")
        if not model or not model.strip():
            raise ValueError("model must not be empty")
        if max_retries < 0:
            raise ValueError("max_retries must not be negative")
        self._base_url = base_url.strip().rstrip("/")
        self._openai_base_url = (
            self._base_url.removesuffix("/chat/completions").rstrip("/")
            or self._base_url
        )
        self._model = model.strip()
        self._api_key = api_key or "local"
        self._max_retries = max_retries
        self._timeout_seconds = timeout_seconds
        self._sleep = sleep
        self._client = http_client or httpx.AsyncClient(timeout=timeout_seconds)
        self._owns_client = http_client is None
        self._openai = openai.AsyncOpenAI(
            base_url=self._openai_base_url,
            api_key=self._api_key,
            http_client=self._client,
            timeout=self._timeout_seconds,
            max_retries=0,
        )

    @property
    def endpoint(self) -> str:
        """Full chat-completions URL."""
        if self._base_url.endswith("/chat/completions"):
            return self._base_url
        return f"{self._base_url}/chat/completions"

    async def aclose(self) -> None:
        """Close the owned HTTP client without closing an injected shared client."""
        if self._owns_client:
            await self._client.aclose()

    async def generate_seed_artists(
        self,
        *,
        genres: Sequence[str],
        count: int = 25,
        exclude_artists: Sequence[str] = (),
        reference_artists: Sequence[str] = (),
    ) -> Sequence[SeedArtist]:
        if count <= 0:
            raise ValueError("count must be positive")
        genre_list = tuple(
            ftfy.fix_text(genre).strip() for genre in genres if genre.strip()
        )
        if not genre_list:
            raise ValueError("at least one genre is required")
        excluded = {
            normalize_artist_key(ftfy.fix_text(name))
            for name in exclude_artists
            if isinstance(name, str) and name.strip()
        }
        excluded.discard("")
        system_prompt = (
            "You are curating a local DJ music catalog. Return ONLY a JSON object "
            'with an "artists" array. Each item must have "name", "category" '
            '("electronic" or "general"), and "priority_score" (0.0-1.0). '
            "Aim for roughly 75% electronic/club artists and 25% general-genre "
            "artists. Include underground artists, not only headliners."
        )
        user_lines = [
            f"Genres: {', '.join(genre_list)}",
            f"Requested count: {count}",
        ]
        cleaned_refs: list[str] = []
        seen_refs: set[str] = set()
        for name in reference_artists:
            if not isinstance(name, str):
                continue
            fixed = ftfy.fix_text(name).strip()
            key = normalize_artist_key(fixed)
            if not fixed or not key or key in seen_refs:
                continue
            seen_refs.add(key)
            cleaned_refs.append(fixed)
            if len(cleaned_refs) >= 15:
                break
        if cleaned_refs:
            user_lines.append(
                "Reference artists (taste anchor — suggest adjacent/similar artists): "
                + ", ".join(cleaned_refs)
            )
        if excluded:
            sorted_excluded = sorted(excluded)
            shown = sorted_excluded[:_MAX_EXCLUDED_IN_PROMPT]
            remaining = len(sorted_excluded) - len(shown)
            suffix = f" (+{remaining} more excluded locally)" if remaining > 0 else ""
            user_lines.append("Exclude these artists: " + ", ".join(shown) + suffix)

        content = await self._chat(
            system_prompt=system_prompt,
            user_prompt="\n".join(user_lines),
            temperature=0.4,
        )
        parsed = self._parse_json(content)
        raw_items = _extract_list_payload(parsed, key="artists")

        seeds: list[SeedArtist] = []
        seen: set[str] = set()
        for item in raw_items:
            seed = self._seed_from_item(item, genre_list)
            if seed is None:
                continue
            key = normalize_artist_key(seed.name)
            if not key or key in excluded or key in seen:
                continue
            seen.add(key)
            seeds.append(seed)
            if len(seeds) >= count:
                break
        return tuple(seeds)

    async def extract_tracklist_from_comments(
        self,
        comments: Sequence[str],
        *,
        context: str | None = None,
    ) -> Sequence[TrackReference]:
        if not comments:
            return ()
        system_prompt = (
            "Extract only confidently stated artist/title references from DJ set "
            'comments. Return ONLY a JSON object with a "tracks" array. Each item: '
            '{"artist": str, "title": str, "start_seconds": number|null, '
            '"end_seconds": number|null, "confidence": 0.0-1.0}. Do not invent tracks.'
        )
        formatted_lines: list[str] = []
        used_chars = 0
        for raw_comment in comments:
            cleaned = ftfy.fix_text(str(raw_comment)).strip()
            if not cleaned:
                continue
            line = f"- {cleaned}"
            next_len = used_chars + len(line) + 1
            if next_len > _MAX_COMMENTS_CHARS:
                remaining = _MAX_COMMENTS_CHARS - used_chars
                if remaining > 4:
                    formatted_lines.append(line[:remaining])
                break
            formatted_lines.append(line)
            used_chars = next_len

        if not formatted_lines:
            return ()

        user_parts: list[str] = []
        if context:
            clean_ctx = ftfy.fix_text(context).strip()
            if clean_ctx:
                user_parts.append(f"Context: {clean_ctx[:500]}")
        user_parts.append("Comments:\n" + "\n".join(formatted_lines))

        content = await self._chat(
            system_prompt=system_prompt,
            user_prompt="\n".join(user_parts),
            temperature=0.1,
        )
        parsed = self._parse_json(content)
        raw_items = _extract_list_payload(parsed, key="tracks")

        references: list[TrackReference] = []
        for item in raw_items:
            if not isinstance(item, Mapping):
                continue
            try:
                parsed_item = _TrackRefItemModel.model_validate(item)
            except ValidationError:
                continue
            artist = ftfy.fix_text(parsed_item.artist).strip()
            title = ftfy.fix_text(parsed_item.title).strip()
            if not artist or not title:
                continue
            start_val = _finite_nonnegative_float(parsed_item.start_seconds)
            timestamp = self._time_range(start_val, parsed_item.end_seconds)
            confidence = _clamp_float(parsed_item.confidence, default=0.5)
            try:
                references.append(
                    TrackReference(
                        artist=artist,
                        title=title,
                        timestamp=timestamp,
                        confidence=confidence,
                        start_seconds=start_val,
                    )
                )
            except (TypeError, ValueError):
                continue
        return tuple(references)

    async def tag_track_vibe(self, track: Track) -> TrackVibe:
        if not isinstance(track, Track):
            raise TypeError("track must be a Track")
        system_prompt = (
            "Describe the vibe of this track for a DJ library. Return ONLY a JSON "
            'object: {"tags": [str], "mood": str, "energy": 0.0-1.0, '
            '"description": str}.'
        )
        user_prompt = (
            f"Artist: {ftfy.fix_text(track.artist)}\n"
            f"Title: {ftfy.fix_text(track.title)}\n"
            f"Genre: {ftfy.fix_text(track.genre) if track.genre else 'unknown'}"
        )
        content = await self._chat(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=0.3,
        )
        parsed = self._parse_json(content)
        mapping_payload = _extract_object_payload(parsed)
        try:
            vibe_model = _TrackVibeEnvelopeModel.model_validate(mapping_payload)
        except ValidationError as exc:
            raise LLMError("LLM vibe response did not match schema") from exc

        raw_tags = vibe_model.tags
        if isinstance(raw_tags, str):
            tag_items: Sequence[Any] = [raw_tags]
        elif isinstance(raw_tags, list):
            tag_items = raw_tags
        else:
            tag_items = ()
        clean_tags = tuple(
            ftfy.fix_text(str(tag)).strip()
            for tag in tag_items
            if ftfy.fix_text(str(tag)).strip()
        )
        mood = ftfy.fix_text(str(vibe_model.mood or "Unknown")).strip() or "Unknown"
        description = ftfy.fix_text(str(vibe_model.description or "")).strip()
        return TrackVibe(
            tags=clean_tags,
            mood=mood,
            energy=_clamp_float(vibe_model.energy, default=0.5),
            description=description,
        )

    async def _chat(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
    ) -> str:
        messages: list[dict[str, str]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        use_response_format = True
        retrying = build_async_retrying(
            max_retries=self._max_retries,
            sleep=self._sleep,
            retry_predicate=_is_retryable_llm_exception,
            initial=1.0,
            max_backoff=60.0,
            jitter=0.25,
        )
        try:
            async for attempt in retrying:
                with attempt:
                    completion = await self._create_completion(
                        messages=messages,
                        temperature=temperature,
                        use_response_format=use_response_format,
                    )
                    if completion is None:
                        # Local server returned HTTP 400 rejecting response_format;
                        # retry immediately without consuming a retry attempt.
                        use_response_format = False
                        completion = await self._create_completion(
                            messages=messages,
                            temperature=temperature,
                            use_response_format=False,
                        )
                    content = _extract_completion_content(completion)
                    if not content:
                        raise LLMError("LLM returned an empty message")
                    return content
        except LLMError:
            raise
        except openai.APIStatusError as exc:
            raise LLMError(f"LLM returned HTTP {exc.status_code}") from exc
        except (openai.OpenAIError, httpx.HTTPError, ValueError) as exc:
            raise LLMError(f"LLM request failed: {exc}") from exc

        raise LLMError("LLM request failed after retries")

    async def _create_completion(
        self,
        *,
        messages: list[dict[str, str]],
        temperature: float,
        use_response_format: bool,
    ) -> Any:
        kwargs: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "temperature": temperature,
            "timeout": self._timeout_seconds,
        }
        if use_response_format:
            kwargs["response_format"] = {"type": "json_object"}
        try:
            return await self._openai.chat.completions.create(**kwargs)
        except openai.BadRequestError:
            if use_response_format:
                return None
            raise

    @staticmethod
    def _parse_json(content: str) -> Any:
        cleaned = _CODE_FENCE.sub("", content.strip()).strip()
        if not cleaned:
            raise LLMError("LLM response did not contain JSON")
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError:
            pass
        try:
            repaired = json_repair.loads(cleaned)
        except Exception as exc:
            raise LLMError("Could not parse LLM JSON response") from exc
        if not isinstance(repaired, (dict, list)) or not repaired:
            if isinstance(repaired, (dict, list)):
                return repaired
            raise LLMError("LLM response did not contain JSON")
        return repaired

    @staticmethod
    def _seed_from_item(
        item: object,
        genres: Sequence[str],
    ) -> SeedArtist | None:
        if isinstance(item, str):
            name = ftfy.fix_text(item).strip()
            category = _infer_category(genres)
            priority = 0.6
        elif isinstance(item, Mapping):
            try:
                parsed = _SeedArtistItemModel.model_validate(item)
            except ValidationError:
                return None
            name = ftfy.fix_text(parsed.name).strip()
            raw_cat = parsed.category or _infer_category(genres)
            category = ftfy.fix_text(raw_cat).strip()
            priority = _clamp_float(parsed.priority_score, default=0.6)
        else:
            return None
        if not name:
            return None
        if category not in SEED_CATEGORIES:
            category = _infer_category(genres)
        try:
            return SeedArtist(
                name=name,
                priority_score=priority,
                category=category,  # type: ignore[arg-type]
                status="pending",
                source="llm",
            )
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _time_range(start: float | None, end: object) -> TimeRange | None:
        if start is None:
            return None
        end_val = _finite_nonnegative_float(end)
        if end_val is None or end_val <= start:
            return None
        try:
            return TimeRange(start, end_val)
        except ValueError:
            return None


def _extract_completion_content(completion: Any) -> str:
    choices = getattr(completion, "choices", None)
    if not choices:
        return ""
    first = choices[0]
    message = getattr(first, "message", None)
    content = getattr(message, "content", None)
    return content.strip() if isinstance(content, str) else ""


def _extract_list_payload(parsed: Any, *, key: str) -> list[Any]:
    envelope_cls = (
        _SeedArtistsEnvelopeModel if key == "artists" else _TracklistEnvelopeModel
    )
    if isinstance(parsed, Mapping):
        try:
            validated = envelope_cls.model_validate(parsed)
            return list(getattr(validated, key))
        except ValidationError as exc:
            raise LLMError(f"LLM {key} response did not contain a valid list") from exc

    if isinstance(parsed, list):
        # json_repair wraps multiple JSON literals in a list (e.g. `Here are [25] tracks:\n{"tracks": [...]}`)
        for elem in reversed(parsed):
            if isinstance(elem, Mapping) and key in elem:
                try:
                    validated = envelope_cls.model_validate(elem)
                    return list(getattr(validated, key))
                except ValidationError:
                    continue
        for elem in reversed(parsed):
            if isinstance(elem, list) and any(isinstance(x, Mapping) for x in elem):
                return elem
        if not parsed or any(isinstance(x, (Mapping, str)) for x in parsed):
            return parsed

    raise LLMError(f"LLM {key} response did not contain a list")


def _extract_object_payload(parsed: Any) -> Mapping[str, Any]:
    if isinstance(parsed, Mapping):
        return parsed
    if isinstance(parsed, list):
        for elem in reversed(parsed):
            if isinstance(elem, Mapping):
                return elem
    raise LLMError("LLM vibe response was not a JSON object")


def _finite_nonnegative_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0.0:
        return None
    return number


def _clamp_float(value: object, default: float = 0.5) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    number = float(value)
    if not math.isfinite(number):
        return default
    return max(0.0, min(1.0, number))


def _infer_category(genres: Sequence[str]) -> str:
    electronic_hints = {
        "techno",
        "house",
        "trance",
        "electronic",
        "club",
        "dance",
        "drum",
        "bass",
        "minimal",
        "disco",
        "afro",
    }
    for genre in genres:
        lowered = genre.casefold()
        if any(hint in lowered for hint in electronic_hints):
            return "electronic"
    return "general"
