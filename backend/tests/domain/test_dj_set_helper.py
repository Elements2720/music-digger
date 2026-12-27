"""Tests for evaluate_transition and DJSetHelper pure domain logic."""

from __future__ import annotations

from dataclasses import replace

import pytest

from domain._validation import normalize_artist_key, normalize_track_key
from domain.entities.dj_set import TrackMatch
from domain.entities.track import Track
from domain.use_cases.dig_similar_tracks import TrackNotEmbeddedError
from domain.use_cases.dj_set_helper import DJSetHelper, evaluate_transition
from domain.value_objects.audio_features import BPM, CamelotKey, EmbeddingVector


def _make_track(
    track_id: str,
    title: str = "Track",
    artist: str = "Artist",
    bpm: float | None = 126.0,
    key: str | None = "8A",
    source: str = "local",
    local_path: str | None = "/music/track.mp3",
    embedding: tuple[float, ...] = (1.0, 0.0),
) -> Track:
    return Track(
        id=track_id,
        title=title,
        artist=artist,
        bpm=BPM(bpm) if bpm is not None else None,
        key=CamelotKey(key) if key is not None else None,
        source=source,
        local_path=local_path,
        embedding=EmbeddingVector(embedding) if embedding else None,
    )


def test_evaluate_transition_same_key() -> None:
    t1 = _make_track("1", key="8A", bpm=126.0)
    t2 = _make_track("2", key="8A", bpm=126.0)

    ev = evaluate_transition(t1, t2, flow="steady")
    assert ev.harmonic_score == 100.0
    assert ev.camelot_move == "same"
    assert ev.bpm_score == 100.0
    assert ev.bpm_delta == 0.0
    assert ev.score == 100.0


def test_evaluate_transition_smooth_plus_one_with_wrap() -> None:
    # 8A -> 9A
    t1 = _make_track("1", key="8A")
    t2 = _make_track("2", key="9A")
    ev1 = evaluate_transition(t1, t2)
    assert ev1.harmonic_score == 94.0
    assert ev1.camelot_move == "+1"

    # 12B -> 1B (wrap-around)
    t3 = _make_track("3", key="12B")
    t4 = _make_track("4", key="1B")
    ev2 = evaluate_transition(t3, t4)
    assert ev2.harmonic_score == 94.0
    assert ev2.camelot_move == "+1"


def test_evaluate_transition_smooth_minus_one_with_wrap() -> None:
    # 8A -> 7A
    t1 = _make_track("1", key="8A")
    t2 = _make_track("2", key="7A")
    ev1 = evaluate_transition(t1, t2)
    assert ev1.harmonic_score == 92.0
    assert ev1.camelot_move == "-1"

    # 1A -> 12A (wrap-around)
    t3 = _make_track("3", key="1A")
    t4 = _make_track("4", key="12A")
    ev2 = evaluate_transition(t3, t4)
    assert ev2.harmonic_score == 92.0
    assert ev2.camelot_move == "-1"


def test_evaluate_transition_relative_major_minor() -> None:
    t1 = _make_track("1", key="8A")
    t2 = _make_track("2", key="8B")
    ev = evaluate_transition(t1, t2)
    assert ev.harmonic_score == 88.0
    assert ev.camelot_move == "relative"


def test_evaluate_transition_energy_boost_and_drop() -> None:
    # +2 Energy boost: 8A -> 10A
    t1 = _make_track("1", key="8A")
    t2 = _make_track("2", key="10A")
    ev_boost = evaluate_transition(t1, t2)
    assert ev_boost.harmonic_score == 82.0
    assert ev_boost.camelot_move == "+2"

    # -2 Energy drop: 8A -> 6A
    t3 = _make_track("3", key="6A")
    ev_drop = evaluate_transition(t1, t3)
    assert ev_drop.harmonic_score == 76.0
    assert ev_drop.camelot_move == "-2"


def test_evaluate_transition_modulation_plus_seven() -> None:
    # +7 Modulation: 8A -> 3A ((8+7-1)%12 + 1 = 3)
    t1 = _make_track("1", key="8A")
    t2 = _make_track("2", key="3A")
    ev = evaluate_transition(t1, t2)
    assert ev.harmonic_score == 72.0
    assert ev.camelot_move == "+7"


def test_evaluate_transition_clash() -> None:
    # Clash: 8A -> 2A
    t1 = _make_track("1", key="8A")
    t2 = _make_track("2", key="2A")
    ev = evaluate_transition(t1, t2)
    assert ev.harmonic_score == 28.0
    assert ev.camelot_move == "clash"


@pytest.mark.parametrize(
    ("from_key", "to_key", "move"),
    [
        ("8A", "9B", "diag+1"),
        ("8A", "7B", "diag-1"),
        ("8B", "9A", "diag+1"),
        ("12B", "1A", "diag+1"),
        ("1A", "12B", "diag-1"),
    ],
)
def test_evaluate_transition_diagonal_moves_are_not_clashes(
    from_key: str, to_key: str, move: str
) -> None:
    ev = evaluate_transition(
        _make_track("1", key=from_key), _make_track("2", key=to_key)
    )
    assert ev.harmonic_score == 78.0
    assert ev.camelot_move == move


@pytest.mark.parametrize(("from_key", "to_key"), [("8A", "10B"), ("8A", "2B"), ("8A", "3B")])
def test_evaluate_transition_other_cross_mode_moves_stay_clashes(
    from_key: str, to_key: str
) -> None:
    ev = evaluate_transition(
        _make_track("1", key=from_key), _make_track("2", key=to_key)
    )
    assert ev.harmonic_score == 28.0
    assert ev.camelot_move == "clash"


def test_evaluate_transition_unknown_key() -> None:
    t1 = _make_track("1", key=None)
    t2 = _make_track("2", key="8A")
    ev = evaluate_transition(t1, t2)
    assert ev.harmonic_score == 60.0
    assert ev.camelot_move == "unknown"


def test_evaluate_transition_bpm_flow_modes() -> None:
    t_126 = _make_track("1", bpm=126.0)
    t_128 = _make_track("2", bpm=128.0)
    t_124 = _make_track("3", bpm=124.0)

    # Steady: 126 -> 128 (delta = +2)
    ev_steady = evaluate_transition(t_126, t_128, flow="steady")
    assert ev_steady.bpm_delta == 2.0
    assert ev_steady.bpm_score == 70.0  # 100 - 2 * 15

    # Ramp up: optimum at +2
    ev_ramp = evaluate_transition(t_126, t_128, flow="ramp_up")
    assert ev_ramp.bpm_score == 100.0  # 100 - (2-2)^2 * 12

    # Cool down: optimum at -2 (126 -> 124)
    ev_cool = evaluate_transition(t_126, t_124, flow="cool_down")
    assert ev_cool.bpm_delta == -2.0
    assert ev_cool.bpm_score == 100.0  # 100 - (-2+2)^2 * 12


async def test_auto_sequence_and_export_m3u8() -> None:
    tracks = {
        "t1": _make_track("t1", title="Intro", artist="A", bpm=124.0, key="8A"),
        "t2": _make_track("t2", title="Peak", artist="B", bpm=128.0, key="10A"),
        "t3": _make_track("t3", title="Build", artist="C", bpm=126.0, key="9A"),
    }

    class FakeRepo:
        async def get_by_id(self, tid: str) -> Track | None:
            return tracks.get(tid)

        async def get_many(self, tids: list[str]) -> list[Track]:
            return [tracks[tid] for tid in tids if tid in tracks]

    helper = DJSetHelper(FakeRepo())  # type: ignore

    # Auto-sequence with ramp_up should order t1 (124, 8A) -> t3 (126, 9A) -> t2 (128, 10A)
    ordered_ids, score = await helper.auto_sequence(
        ["t2", "t1", "t3"], flow="ramp_up", lock_first=False
    )
    assert ordered_ids == ("t1", "t3", "t2")
    assert score > 80.0

    # Evaluate sequence
    evals = await helper.evaluate_sequence(ordered_ids, flow="ramp_up")
    assert len(evals) == 2
    assert evals[0].camelot_move == "+1"
    assert evals[1].camelot_move == "+1"

    # Export M3U8
    m3u8 = await helper.export_m3u8("My Set", ordered_ids)
    assert "#EXTM3U" in m3u8
    assert "#PLAYLIST:My Set" in m3u8
    assert "#EXTINF:30,A - Intro" in m3u8
    assert "/music/track.mp3" in m3u8


async def test_sequence_methods_use_one_get_many_and_never_get_by_id() -> None:
    tracks = {
        "t1": _make_track("t1", title="Intro", artist="A", bpm=124.0, key="8A"),
        "t2": _make_track("t2", title="Peak", artist="B", bpm=128.0, key="10A"),
        "t3": _make_track("t3", title="Build", artist="C", bpm=126.0, key="9A"),
    }

    class BatchOnlyRepo:
        def __init__(self) -> None:
            self.get_many_calls: list[list[str]] = []

        async def get_by_id(self, tid: str) -> Track | None:
            raise AssertionError(f"get_by_id({tid!r}) should not be called")

        async def get_many(self, tids: list[str]) -> list[Track]:
            self.get_many_calls.append(list(tids))
            return [tracks[tid] for tid in tids if tid in tracks]

    repo = BatchOnlyRepo()
    helper = DJSetHelper(repo)  # type: ignore[arg-type]

    ordered_ids, score = await helper.auto_sequence(
        ["t2", "t1", "t3"], flow="ramp_up", lock_first=False
    )
    assert ordered_ids == ("t1", "t3", "t2")
    assert score > 80.0
    assert len(repo.get_many_calls) == 1

    evals = await helper.evaluate_sequence(["t1", "t3", "t2"], flow="ramp_up")
    assert len(evals) == 2
    assert evals[0].camelot_move == "+1"
    assert evals[1].camelot_move == "+1"
    assert len(repo.get_many_calls) == 2

    m3u8 = await helper.export_m3u8("My Set", ["t1", "t3", "t2"])
    assert "#EXTM3U" in m3u8
    assert "#EXTINF:30,A - Intro" in m3u8
    assert len(repo.get_many_calls) == 3


async def test_sequence_methods_skip_unknown_ids_and_keep_duplicates() -> None:
    tracks = {
        "t1": _make_track("t1", title="Intro", artist="A", bpm=124.0, key="8A"),
        "t2": _make_track("t2", title="Peak", artist="B", bpm=126.0, key="9A"),
    }

    class BatchOnlyRepo:
        async def get_by_id(self, tid: str) -> Track | None:
            raise AssertionError(f"get_by_id({tid!r}) should not be called")

        async def get_many(self, tids: list[str]) -> list[Track]:
            return [tracks[tid] for tid in tids if tid in tracks]

    helper = DJSetHelper(BatchOnlyRepo())  # type: ignore[arg-type]

    evals = await helper.evaluate_sequence(["t1", "missing", "t1", "t2"])
    assert len(evals) == 3
    assert evals[0].camelot_move == "unknown"
    assert evals[1].camelot_move == "unknown"
    assert evals[2].camelot_move == "+1"

    m3u8 = await helper.export_m3u8("Dup Set", ["t1", "missing", "t1", "t2"])
    assert m3u8.count("A - Intro") == 2
    assert m3u8.count("B - Peak") == 1
    assert "missing" not in m3u8


class _SuggestionRepo:
    """Track repository double: one reference track plus canned similarity matches."""

    def __init__(self, reference: Track, matches: tuple[TrackMatch, ...]) -> None:
        self._tracks = {reference.id: reference}
        self._matches = matches

    def add(self, track: Track) -> None:
        self._tracks[track.id] = track

    async def get_by_id(self, tid: str) -> Track | None:
        return self._tracks.get(tid)

    async def find_similar(self, embedding, *, search_filter=None):  # pragma: no cover
        raise AssertionError("DJSetHelper must call find_similar_muq_mulan or find_similar_maest")

    async def find_similar_muq_mulan(self, embedding, *, search_filter=None):
        return self._matches


def _reference() -> Track:
    return _make_track("ref", title="Reference", artist="Ref", bpm=124.0, key="8A")


async def test_suggest_next_scores_audio_similarity_as_percent() -> None:
    candidate = _make_track("c1", artist="Other", bpm=124.0, key="8A")
    repo = _SuggestionRepo(_reference(), (TrackMatch(candidate, 0.93),))

    suggestions = await DJSetHelper(repo).suggest_next("ref")  # type: ignore[arg-type]

    assert [s.track.id for s in suggestions] == ["c1"]
    assert suggestions[0].evaluation.audio_score == 93.0
    assert suggestions[0].evaluation.score == 97.9


async def test_suggest_next_lets_audio_similarity_outrank_a_weaker_key_match() -> None:
    same_key_far = _make_track("a", artist="A", bpm=124.0, key="8A")
    boost_key_close = _make_track("b", artist="B", bpm=124.0, key="10A")
    repo = _SuggestionRepo(
        _reference(),
        (TrackMatch(same_key_far, 0.20), TrackMatch(boost_key_close, 0.95)),
    )

    suggestions = await DJSetHelper(repo).suggest_next("ref")  # type: ignore[arg-type]

    assert [(s.track.id, s.evaluation.score) for s in suggestions] == [
        ("b", 91.3),
        ("a", 76.0),
    ]


async def test_suggest_next_clamps_negative_similarity_to_zero() -> None:
    candidate = _make_track("c1", artist="Other", bpm=124.0, key="8A")
    repo = _SuggestionRepo(_reference(), (TrackMatch(candidate, -0.2),))

    suggestions = await DJSetHelper(repo).suggest_next("ref")  # type: ignore[arg-type]

    assert suggestions[0].evaluation.audio_score == 0.0
    assert suggestions[0].evaluation.score == 70.0


class _Blacklist:
    """Blacklist double holding keys built the way every blacklist writer builds them."""

    def __init__(
        self,
        *,
        artists: tuple[str, ...] = (),
        tracks: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self._artists = frozenset(normalize_artist_key(a) for a in artists)
        self._tracks = frozenset(normalize_track_key(a, t) for a, t in tracks)

    async def get_blocked_artist_keys(self) -> frozenset[str]:
        return self._artists

    async def get_blocked_track_keys(self) -> frozenset[str]:
        return self._tracks


_BLACKLISTED_ARTISTS = ["Âme", "M.A.N.D.Y.", "Booka Shade & M.A.N.D.Y.", "Solomun"]


@pytest.mark.parametrize("artist", _BLACKLISTED_ARTISTS)
async def test_suggest_next_filters_blacklisted_artist(artist: str) -> None:
    candidate = _make_track("c1", artist=artist, bpm=124.0, key="8A")
    repo = _SuggestionRepo(_reference(), (TrackMatch(candidate, 0.9),))
    helper = DJSetHelper(repo, blacklist_repository=_Blacklist(artists=(artist,)))  # type: ignore[arg-type]

    assert await helper.suggest_next("ref") == ()


async def test_suggest_next_filters_blacklisted_track() -> None:
    blocked = _make_track("c1", title="Rej (Original Mix)", artist="Âme", bpm=124.0)
    kept = _make_track("c2", title="Howling", artist="Âme", bpm=124.0)
    repo = _SuggestionRepo(
        _reference(), (TrackMatch(blocked, 0.9), TrackMatch(kept, 0.8))
    )
    blacklist = _Blacklist(tracks=(("Âme", "Rej (Original Mix)"),))
    helper = DJSetHelper(repo, blacklist_repository=blacklist)  # type: ignore[arg-type]

    suggestions = await helper.suggest_next("ref")

    assert [s.track.id for s in suggestions] == ["c2"]


@pytest.mark.parametrize("artist", _BLACKLISTED_ARTISTS)
async def test_find_bridge_filters_blacklisted_artist_and_track(artist: str) -> None:
    by_artist = _make_track("c1", title="Any", artist=artist, bpm=124.0)
    by_track = _make_track("c2", title="Rej (Original Mix)", artist="Âme", bpm=124.0)
    kept = _make_track("c3", title="Kept", artist="Someone Else", bpm=124.0)
    repo = _SuggestionRepo(
        _reference(),
        (
            TrackMatch(by_artist, 0.9),
            TrackMatch(by_track, 0.8),
            TrackMatch(kept, 0.7),
        ),
    )
    repo.add(_make_track("end", title="End", artist="End", bpm=124.0, key="8A"))
    blacklist = _Blacklist(artists=(artist,), tracks=(("Âme", "Rej (Original Mix)"),))
    helper = DJSetHelper(repo, blacklist_repository=blacklist)  # type: ignore[arg-type]

    bridges = await helper.find_bridge("ref", "end")

    assert [b.bridge_track.id for b in bridges] == ["c3"]


async def test_set_helper_keeps_artists_that_are_not_blacklisted() -> None:
    candidate = _make_track("c1", title="Rej", artist="Âme", bpm=124.0, key="8A")
    repo = _SuggestionRepo(_reference(), (TrackMatch(candidate, 0.9),))
    repo.add(_make_track("end", title="End", artist="End", bpm=124.0, key="8A"))
    blacklist = _Blacklist(artists=("Someone Else",), tracks=(("Âme", "Other Title"),))
    helper = DJSetHelper(repo, blacklist_repository=blacklist)  # type: ignore[arg-type]

    assert [s.track.id for s in await helper.suggest_next("ref")] == ["c1"]
    assert [b.bridge_track.id for b in await helper.find_bridge("ref", "end")] == ["c1"]


async def test_dj_set_helper_dedupes_uses_clap_similarity_delegates_optimizer_local_filter_and_strips_crlf() -> None:
    from domain.entities.search import SearchFilter
    from domain.interfaces import ISequenceOptimizer

    # Orthogonal vs aligned CLAP embeddings distinguish real audio_similarity from harmonic/bpm fallback!
    tracks = {
        "t1": _make_track(
            "t1",
            title="Peak\r\n/evil.mp3",
            artist="Art\nOne",
            bpm=128.0,
            key="8A",
            embedding=(1.0, 0.0),
            local_path="/music/t1.mp3\r\n#EXTVLCOPT:bad",
        ),
        "t2": _make_track(
            "t2",
            title="Opener",
            artist="Art Two",
            bpm=126.0,
            key="8A",
            embedding=(0.0, 1.0),  # cosine 0.0 -> audio_score 0.0 (fallback would be 94.0!)
        ),
        "bridge": _make_track(
            "bridge",
            title="Bridge",
            artist="Art Three",
            bpm=127.0,
            key="8A",
            embedding=(0.70710678, 0.70710678),  # cosine ~0.7071 -> 70.7%
        ),
    }

    seen_filters: list[SearchFilter] = []

    class Repo:
        async def get_by_id(self, tid: str) -> Track | None:
            return tracks.get(tid)

        async def get_many(self, tids: list[str]) -> list[Track]:
            return [tracks[tid] for tid in tids if tid in tracks]

        async def find_similar(self, embedding, *, search_filter: SearchFilter):  # pragma: no cover
            raise AssertionError("DJSetHelper must call find_similar_muq_mulan")

        async def find_similar_muq_mulan(self, embedding, *, search_filter: SearchFilter):
            seen_filters.append(search_filter)
            return (TrackMatch(tracks["bridge"], 0.71),)

    optimizer_calls: list[tuple[int, bool]] = []

    class RecordingOptimizer(ISequenceOptimizer):
        def optimize(self, score_matrix, *, lock_first: bool = False) -> tuple[int, ...]:
            n = len(score_matrix)
            optimizer_calls.append((n, lock_first))
            if n == 2 and not lock_first and score_matrix[1][0] > score_matrix[0][1]:
                return (1, 0)
            return tuple(range(n))

    repo = Repo()
    helper = DJSetHelper(repo, sequence_optimizer=RecordingOptimizer())  # type: ignore[arg-type]

    # 1. Deduplicates track_ids AND delegates n == 2 (when not lock_first) to ISequenceOptimizer!
    ordered, avg = await helper.auto_sequence(
        ["t1", "t2", "t1"], flow="ramp_up", lock_first=False
    )
    assert ordered == ("t2", "t1")
    assert optimizer_calls == [(2, False)]
    # With real CLAP cosine 0.0 -> audio_score 0.0, harmonic 100.0 (40), bpm 100.0 (30) -> score == 70.0!
    assert avg == 70.0

    # 2. evaluate_sequence passes real CLAP audio_similarity (0.0% for orthogonal vectors, not 88.0% fallback)
    evals = await helper.evaluate_sequence(["t2", "t1"], flow="steady")
    assert len(evals) == 1
    assert evals[0].audio_score == 0.0

    # 3. find_bridge passes real CLAP audio_similarity AND sets SearchFilter.source_filter="local" when local_only=True
    bridges = await helper.find_bridge("t2", "t1", local_only=True)
    assert len(bridges) == 1
    assert bridges[0].eval_from_a.audio_score == 70.7
    assert bridges[0].eval_to_b.audio_score == 70.7
    assert seen_filters[-1].source_filter == "local"

    await helper.suggest_next("t2", local_only=True)
    assert seen_filters[-1].source_filter == "local"

    # 4. export_m3u8 strips CR/LF injection across playlist name, artist, title, and path
    m3u8 = await helper.export_m3u8("Club\r\nInjected", ["t1"])
    assert "\r" not in m3u8
    lines = m3u8.strip().split("\n")
    assert len(lines) == 4
    assert lines[0] == "#EXTM3U"
    assert lines[1].startswith("#PLAYLIST:")
    assert lines[2].startswith("#EXTINF:")


async def test_dj_set_helper_falls_back_to_maest_and_never_mixes_dimensions() -> None:
    # Pre-backfill scenario: tracks only have 519d-style MAEST vectors (3d here).
    maest_vecs = {
        "a": EmbeddingVector((1.0, 0.0, 0.0), dimension=3),
        "b": EmbeddingVector((0.0, 1.0, 0.0), dimension=3),
        "c": EmbeddingVector((0.70710678, 0.70710678, 0.0), dimension=3),
    }
    tracks = {
        tid: replace(
            _make_track(tid, title=f"T {tid}", artist=f"Art {tid}", bpm=126.0, key="8A", embedding=()),
            maest_embedded=True,
        )
        for tid in ("a", "b", "c")
    }

    class MaestOnlyRepo:
        def __init__(self) -> None:
            self.maest_search_calls = 0
            self.mulan_search_calls = 0

        async def get_by_id(self, tid: str) -> Track | None:
            return tracks.get(tid)

        async def get_many(self, tids: list[str]) -> list[Track]:
            return [tracks[tid] for tid in tids if tid in tracks]

        async def get_embeddings_map(self, tids: list[str]) -> dict[str, EmbeddingVector]:
            return {}

        async def get_maest_vector_by_id(self, tid: str) -> EmbeddingVector | None:
            return maest_vecs.get(tid)

        async def get_maest_vectors_by_ids(
            self, tids: list[str]
        ) -> dict[str, EmbeddingVector]:
            return {tid: maest_vecs[tid] for tid in tids if tid in maest_vecs}

        async def find_similar_muq_mulan(self, embedding, search_filter):
            self.mulan_search_calls += 1
            return ()

        async def find_similar_maest(self, embedding, search_filter):
            self.maest_search_calls += 1
            return (TrackMatch(tracks["c"], 0.85),)

    repo = MaestOnlyRepo()
    helper = DJSetHelper(repo)  # type: ignore[arg-type]

    # suggest_next falls back to MAEST (limit=1 avoids BPM-window broadening fallback)
    suggestions = await helper.suggest_next("a", limit=1)
    assert [s.track.id for s in suggestions] == ["c"]
    assert repo.maest_search_calls == 1
    assert repo.mulan_search_calls == 0

    # find_bridge falls back to MAEST and evaluates candidates in MAEST space
    bridges = await helper.find_bridge("a", "b")
    assert [b.bridge_track.id for b in bridges] == ["c"]
    assert bridges[0].eval_from_a.audio_score == 70.7
    assert bridges[0].eval_to_b.audio_score == 70.7
    assert repo.maest_search_calls == 2

    # evaluate_sequence & auto_sequence hydrate from MAEST when MuQ-MuLan is empty
    evals = await helper.evaluate_sequence(["a", "b"], flow="steady")
    assert len(evals) == 1
    assert evals[0].audio_score == 0.0  # orthogonal 3d MAEST vectors, not fallback
    ordered, avg = await helper.auto_sequence(["a", "b", "c"], flow="steady")
    assert len(ordered) == 3
    assert avg > 0.0

    # Mixed spaces: a has 2d MuQ-MuLan, b has ONLY 3d MAEST -> never mix!
    mixed_tracks = {
        "m1": _make_track("m1", bpm=126.0, key="8A", embedding=(1.0, 0.0)),
        "m2": replace(
            _make_track("m2", bpm=126.0, key="8A", embedding=()),
            maest_embedded=True,
        ),
    }

    class MixedRepo:
        async def get_by_id(self, tid: str) -> Track | None:
            return mixed_tracks.get(tid)

        async def get_many(self, tids: list[str]) -> list[Track]:
            return [mixed_tracks[tid] for tid in tids if tid in mixed_tracks]

        async def get_embeddings_map(self, tids: list[str]) -> dict[str, EmbeddingVector]:
            return {"m1": EmbeddingVector((1.0, 0.0), dimension=2)} if "m1" in tids else {}

        async def get_maest_vector_by_id(self, tid: str) -> EmbeddingVector | None:
            return EmbeddingVector((0.0, 1.0, 0.0), dimension=3) if tid == "m2" else None

        async def get_maest_vectors_by_ids(
            self, tids: list[str]
        ) -> dict[str, EmbeddingVector]:
            return {"m2": EmbeddingVector((0.0, 1.0, 0.0), dimension=3)} if "m2" in tids else {}

    mixed_helper = DJSetHelper(MixedRepo())  # type: ignore[arg-type]
    with pytest.raises(TrackNotEmbeddedError):
        await mixed_helper.find_bridge("m1", "m2")
    mixed_evals = await mixed_helper.evaluate_sequence(["m1", "m2"], flow="steady")
    # Harmonic=100, BPM=100 -> audio_score fallback = 100.0 (not mixed-dim cosine crash)
    assert mixed_evals[0].audio_score == 100.0

