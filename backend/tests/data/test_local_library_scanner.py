"""Unit tests for LocalLibraryScanner."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from data.datasources.local.local_library_scanner import (
    LocalLibraryScanner,
)


def _make_probe_output(
    duration: float = 360.0,
    *,
    artist: str | None = "Tale Of Us",
    title: str | None = "Astral",
    album: str | None = "Afterlife",
    genre: str | None = "Melodic Techno",
    date: str | None = "2021-04-16",
) -> str:
    tags: dict[str, Any] = {}
    if artist:
        tags["artist"] = artist
    if title:
        tags["title"] = title
    if album:
        tags["album"] = album
    if genre:
        tags["genre"] = genre
    if date:
        tags["date"] = date

    return json.dumps(
        {
            "format": {
                "duration": str(duration),
                "tags": tags,
            }
        }
    )


@pytest.mark.asyncio
async def test_scan_finds_supported_extensions_and_parses_tags(tmp_path: Path) -> None:
    track1 = tmp_path / "track1.mp3"
    track1.write_bytes(b"dummy")
    track2 = tmp_path / "track2.flac"
    track2.write_bytes(b"dummy")
    ignored = tmp_path / "notes.txt"
    ignored.write_bytes(b"text")

    def fake_ffprobe(args: list[str]) -> str:
        filepath = args[-1]
        if "track1.mp3" in filepath:
            return _make_probe_output(
                duration=320.0,
                artist="Solomun",
                title="Customer Is King",
                album="Diynamic",
                genre="Deep House",
                date="2018",
            )
        return _make_probe_output(
            duration=400.0,
            artist="Stephan Bodzin",
            title="Singularity",
            date="2015-11-20",
        )

    scanner = LocalLibraryScanner(ffprobe_runner=fake_ffprobe)
    tracks = await scanner.scan(tmp_path, recursive=False)

    assert len(tracks) == 2
    t1 = next(t for t in tracks if t.artist == "Solomun")
    assert t1.title == "Customer Is King"
    assert t1.album == "Diynamic"
    assert t1.genre == "Deep House"
    assert t1.release_year == 2018
    assert t1.duration_seconds == 320.0
    assert t1.source == "local"
    assert t1.id.startswith("local:")
    assert len(t1.id) == 18  # "local:" + 12 chars
    assert t1.local_path == str(track1.resolve())

    t2 = next(t for t in tracks if t.artist == "Stephan Bodzin")
    assert t2.title == "Singularity"
    assert t2.release_year == 2015
    assert t2.duration_seconds == 400.0


@pytest.mark.asyncio
async def test_scan_filename_fallback_when_tags_empty(tmp_path: Path) -> None:
    f1 = tmp_path / "Enrico Sangiuliano - Moon Rocks.mp3"
    f1.write_bytes(b"dummy")
    f2 = tmp_path / "01 - ARTBAT - Horizon.wav"
    f2.write_bytes(b"dummy")
    f3 = tmp_path / "SingleTitleOnly.aiff"
    f3.write_bytes(b"dummy")

    def empty_tags_ffprobe(args: list[str]) -> str:
        return json.dumps({"format": {"duration": "300.0", "tags": {}}})

    scanner = LocalLibraryScanner(ffprobe_runner=empty_tags_ffprobe)
    tracks = await scanner.scan(tmp_path, recursive=False)

    assert len(tracks) == 3
    by_path = {t.local_path: t for t in tracks}

    assert by_path[str(f1.resolve())].artist == "Enrico Sangiuliano"
    assert by_path[str(f1.resolve())].title == "Moon Rocks"

    assert by_path[str(f2.resolve())].artist == "ARTBAT"
    assert by_path[str(f2.resolve())].title == "Horizon"

    assert by_path[str(f3.resolve())].artist == "Unknown Artist"
    assert by_path[str(f3.resolve())].title == "SingleTitleOnly"


@pytest.mark.asyncio
async def test_scan_filters_duration_and_skips_short_or_long(tmp_path: Path) -> None:
    short_file = tmp_path / "short.mp3"
    short_file.write_bytes(b"dummy")
    valid_file = tmp_path / "valid.mp3"
    valid_file.write_bytes(b"dummy")
    dj_set_file = tmp_path / "full_dj_set.mp3"
    dj_set_file.write_bytes(b"dummy")

    def duration_ffprobe(args: list[str]) -> str:
        path = args[-1]
        if "short.mp3" in path:
            return _make_probe_output(duration=45.0)  # < 60s
        if "full_dj_set.mp3" in path:
            return _make_probe_output(duration=7200.0)  # > 900s
        return _make_probe_output(duration=360.0)

    scanner = LocalLibraryScanner(ffprobe_runner=duration_ffprobe)
    tracks = await scanner.scan(
        tmp_path,
        min_duration_seconds=60.0,
        max_duration_seconds=900.0,
    )

    assert len(tracks) == 1
    assert tracks[0].local_path == str(valid_file.resolve())


@pytest.mark.asyncio
async def test_scan_skips_corrupted_file_cleanly(tmp_path: Path) -> None:
    good = tmp_path / "good.mp3"
    good.write_bytes(b"dummy")
    corrupt = tmp_path / "corrupt.mp3"
    corrupt.write_bytes(b"corrupt")

    def throwing_ffprobe(args: list[str]) -> str:
        if "corrupt.mp3" in args[-1]:
            raise RuntimeError("Corrupt bitstream")
        return _make_probe_output(duration=180.0)

    scanner = LocalLibraryScanner(ffprobe_runner=throwing_ffprobe)
    tracks = await scanner.scan(tmp_path)

    assert len(tracks) == 1
    assert tracks[0].local_path == str(good.resolve())


@pytest.mark.asyncio
async def test_scan_recursive_subfolders(tmp_path: Path) -> None:
    sub = tmp_path / "Melodic Techno" / "2024"
    sub.mkdir(parents=True)
    track = sub / "track.mp3"
    track.write_bytes(b"dummy")

    def dummy_ffprobe(args: list[str]) -> str:
        return _make_probe_output(duration=240.0)

    scanner = LocalLibraryScanner(ffprobe_runner=dummy_ffprobe)
    non_rec = await scanner.scan(tmp_path, recursive=False)
    assert len(non_rec) == 0

    rec = await scanner.scan(tmp_path, recursive=True)
    assert len(rec) == 1
    assert rec[0].local_path == str(track.resolve())


@pytest.mark.asyncio
async def test_scan_nonexistent_directory_raises(tmp_path: Path) -> None:
    scanner = LocalLibraryScanner(ffprobe_runner=lambda _: "")
    with pytest.raises(FileNotFoundError):
        await scanner.scan(tmp_path / "nonexistent")


@pytest.mark.asyncio
async def test_scan_does_not_block_event_loop(tmp_path: Path) -> None:
    import asyncio
    import time

    for i in range(2):
        (tmp_path / f"track_{i}.mp3").write_bytes(b"dummy")

    def slow_ffprobe(args: list[str]) -> str:
        time.sleep(0.15)
        return _make_probe_output(duration=200.0)

    scanner = LocalLibraryScanner(ffprobe_runner=slow_ffprobe)
    ticks = 0
    stop = asyncio.Event()

    async def ticker() -> None:
        nonlocal ticks
        while not stop.is_set():
            ticks += 1
            await asyncio.sleep(0.01)

    tick_task = asyncio.create_task(ticker())
    try:
        tracks = await scanner.scan(tmp_path)
    finally:
        stop.set()
        await tick_task

    assert len(tracks) == 2
    assert ticks >= 5


def _write_mp3_with_id3(
    path: Path,
    *,
    duration_seconds: int = 65,
    artist: str | None = None,
    title: str | None = None,
    album: str | None = None,
    genre: str | None = None,
    date: str | None = None,
    bpm: str | None = None,
    key: str | None = None,
) -> None:
    import av
    import numpy as np
    from mutagen.id3 import ID3, TALB, TBPM, TCON, TDRC, TIT2, TKEY, TPE1

    sr = 8_000
    with av.open(str(path), mode="w") as container:
        stream = container.add_stream("libmp3lame", rate=sr)
        chunk = np.zeros((1, sr), dtype=np.float32)
        for _ in range(duration_seconds):
            frame = av.AudioFrame.from_ndarray(chunk, format="fltp", layout="mono")
            frame.sample_rate = sr
            for pkt in stream.encode(frame):
                container.mux(pkt)
        for pkt in stream.encode(None):
            container.mux(pkt)

    tags = ID3()
    if artist is not None:
        tags.add(TPE1(encoding=3, text=[artist]))
    if title is not None:
        tags.add(TIT2(encoding=3, text=[title]))
    if album is not None:
        tags.add(TALB(encoding=3, text=[album]))
    if genre is not None:
        tags.add(TCON(encoding=3, text=[genre]))
    if date is not None:
        tags.add(TDRC(encoding=3, text=[date]))
    if bpm is not None:
        tags.add(TBPM(encoding=3, text=[bpm]))
    if key is not None:
        tags.add(TKEY(encoding=3, text=[key]))
    tags.save(str(path))


@pytest.mark.asyncio
async def test_scan_default_mutagen_reads_mp3_and_ogg_tags_tbpm_tkey_and_repairs_mojibake(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    import numpy as np
    import soundfile as sf
    from mutagen.oggvorbis import OggVorbis

    mp3_path = tmp_path / "mojibake.mp3"
    _write_mp3_with_id3(
        mp3_path,
        duration_seconds=65,
        artist="Ben BÃ¶hmer",
        title="Beyond Beliefs",
        album="Breathing",
        genre="Melodic Techno",
        date="2019-11-22",
        bpm="124.5",
        key="Am",
    )

    bad_tags_path = tmp_path / "bad_bpm_key.mp3"
    _write_mp3_with_id3(
        bad_tags_path,
        duration_seconds=65,
        artist="Anyma",
        title="Consciousness",
        bpm="999",
        key="off",
    )

    ogg_path = tmp_path / "vorbis.ogg"
    sf.write(
        str(ogg_path),
        np.zeros(8_000 * 65, dtype=np.float32),
        8_000,
        format="OGG",
        subtype="VORBIS",
    )
    ov = OggVorbis(str(ogg_path))
    ov["artist"] = ["Stephan Bodzin"]
    ov["title"] = ["Singularity"]
    ov["album"] = ["Powers of Ten"]
    ov["genre"] = ["Techno"]
    ov["date"] = ["2015"]
    ov["bpm"] = ["121"]
    ov["initialkey"] = ["5A"]
    ov.save()

    def _forbid_subprocess(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("Default LocalLibraryScanner must read tags via mutagen without subprocess")

    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)

    scanner = LocalLibraryScanner()
    tracks = await scanner.scan(tmp_path, recursive=False)
    by_path = {t.local_path: t for t in tracks}

    assert len(by_path) == 3

    mp3_track = by_path[str(mp3_path.resolve())]
    assert mp3_track.artist == "Ben Böhmer"
    assert mp3_track.title == "Beyond Beliefs"
    assert mp3_track.album == "Breathing"
    assert mp3_track.genre == "Melodic Techno"
    assert mp3_track.release_year == 2019
    assert mp3_track.bpm is not None and mp3_track.bpm.value == pytest.approx(124.5)
    assert mp3_track.key is not None and mp3_track.key.notation == "8A"

    ogg_track = by_path[str(ogg_path.resolve())]
    assert ogg_track.artist == "Stephan Bodzin"
    assert ogg_track.title == "Singularity"
    assert ogg_track.album == "Powers of Ten"
    assert ogg_track.genre == "Techno"
    assert ogg_track.release_year == 2015
    assert ogg_track.bpm is not None and ogg_track.bpm.value == pytest.approx(121.0)
    assert ogg_track.key is not None and ogg_track.key.notation == "5A"

    bad_track = by_path[str(bad_tags_path.resolve())]
    assert bad_track.artist == "Anyma"
    assert bad_track.bpm is None
    assert bad_track.key is None


@pytest.mark.asyncio
async def test_scan_injected_ffprobe_passes_show_streams_reads_stream_tags_and_skips_nan_duration(
    tmp_path: Path,
) -> None:
    ogg_file = tmp_path / "stream_tags.ogg"
    ogg_file.write_bytes(b"dummy")
    nan_file = tmp_path / "nan_duration.mp3"
    nan_file.write_bytes(b"dummy")

    captured_calls: list[list[str]] = []

    def fake_ffprobe(args: list[str]) -> str:
        captured_calls.append(list(args))
        if "nan_duration.mp3" in args[-1]:
            return json.dumps({"format": {"duration": "NaN", "tags": {}}})
        return json.dumps(
            {
                "format": {"duration": "240.0", "tags": {}},
                "streams": [
                    {
                        "codec_type": "audio",
                        "tags": {
                            "ARTIST": "Ben BÃ¶hmer",
                            "TITLE": "Father Ocean",
                            "TBPM": "122",
                            "TKEY": "F#m",
                        },
                    }
                ],
            }
        )

    scanner = LocalLibraryScanner(ffprobe_runner=fake_ffprobe)
    tracks = await scanner.scan(tmp_path, recursive=False)

    assert all("-show_streams" in call for call in captured_calls)
    assert len(tracks) == 1
    assert tracks[0].artist == "Ben Böhmer"
    assert tracks[0].title == "Father Ocean"
    assert tracks[0].bpm is not None and tracks[0].bpm.value == pytest.approx(122.0)
    assert tracks[0].key is not None and tracks[0].key.notation == "11A"


@pytest.mark.asyncio
async def test_scan_parses_uppercase_flat_musical_keys(tmp_path: Path) -> None:
    cases = {
        "ebm.mp3": ("EBM", "2A"),
        "bb.mp3": ("BB", "6B"),
        "abm.mp3": ("ABM", "1A"),
    }
    for filename in cases:
        (tmp_path / filename).write_bytes(b"dummy")

    def fake_ffprobe(args: list[str]) -> str:
        name = Path(args[-1]).name
        raw_key, _ = cases[name]
        return json.dumps(
            {
                "format": {
                    "duration": "300.0",
                    "tags": {
                        "artist": "Test Artist",
                        "title": name,
                        "TKEY": raw_key,
                    },
                }
            }
        )

    scanner = LocalLibraryScanner(ffprobe_runner=fake_ffprobe)
    tracks = await scanner.scan(tmp_path, recursive=False)
    by_title = {t.title: t for t in tracks}

    assert by_title["ebm.mp3"].key is not None
    assert by_title["ebm.mp3"].key.notation == "2A"
    assert by_title["bb.mp3"].key is not None
    assert by_title["bb.mp3"].key.notation == "6B"
    assert by_title["abm.mp3"].key is not None
    assert by_title["abm.mp3"].key.notation == "1A"


