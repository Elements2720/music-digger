"""Repeatable before/after benchmark for the full-track download pipeline.

Runs strictly against isolated temporary SQLite + 10k-row LanceDB fixtures and
a local HTTP + Playwright + real FFmpeg/FFprobe harness in %TEMP%. Never touches
live storage/ or external networks.
"""

from __future__ import annotations

import argparse
import asyncio
import http.server
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_SRC = REPO_ROOT / "backend" / "src"
if str(BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(BACKEND_SRC))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _generate_m4a(dest: Path, *, duration_s: float) -> None:
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=44100:cl=stereo",
        "-t",
        f"{duration_s:.1f}",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
        str(dest),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg fixture generation failed: {res.stderr[-300:]}")


class _LocalAmdlHandler(http.server.BaseHTTPRequestHandler):
    valid_audio: bytes = b""
    short_audio: bytes = b""

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return None

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/" or self.path.startswith("/?"):
            html = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Local AMDL Bench</title></head>
<body>
  <input id="urlInput" type="text" />
  <button id="fetch-button" type="button">Fetch</button>
  <script>
    document.getElementById("fetch-button").addEventListener("click", () => {
      const val = document.getElementById("urlInput").value || "";
      const isFail = val.includes("999999");
      const a = document.createElement("a");
      a.href = isFail ? "/download/short.m4a" : "/download/full.m4a";
      a.download = isFail ? "short.m4a" : "full.m4a";
      document.body.appendChild(a);
      a.click();
      a.remove();
    });
  </script>
</body>
</html>""".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if self.path == "/download/full.m4a":
            data = self.valid_audio
        elif self.path == "/download/short.m4a":
            data = self.short_audio
        else:
            self.send_error(404)
            return

        self.send_response(200)
        self.send_header("Content-Type", "audio/mp4")
        self.send_header("Content-Disposition", 'attachment; filename="track.m4a"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


async def _seed_10k_catalog(sqlite: Any, vectors: Any) -> list[str]:
    from domain.entities.track import Track
    from domain.value_objects.audio_features import BPM, CamelotKey, EmbeddingVector

    dim = 512
    base_vec = EmbeddingVector(values=tuple([0.04419417] * dim), dimension=dim)
    tracks: list[Track] = []
    for i in range(10_000):
        tid = f"itunes:{100000 + i}"
        ext_id = str(100000 + i)
        if i == 4:
            ext_id = "999999"
        tracks.append(
            Track(
                id=tid,
                title=f"Bench Track {i}",
                artist="Bench Artist",
                genre="Techno",
                duration_seconds=240.0,
                bpm=BPM(128.0),
                key=CamelotKey("8A"),
                preview_url=f"https://preview.test/{ext_id}.m4a",
                store_url=f"https://music.apple.com/us/song/{ext_id}",
                source="itunes",
                external_id=ext_id,
                embedding=base_vec,
            )
        )

    from data.repositories.track_repository import HybridTrackRepository

    repo = HybridTrackRepository(sqlite, vectors)
    for start in range(0, len(tracks), 2000):
        await repo.upsert_many(tracks[start : start + 2000])
    return [tracks[0].id, tracks[1].id, tracks[2].id, tracks[3].id, tracks[4].id]


async def run_benchmark() -> dict[str, Any]:
    from data.datasources.local.lancedb_client import LanceDBClient
    from data.datasources.local.sqlite_client import SQLiteClient
    from data.datasources.remote.amdl_http_downloader import AmdlHttpTrackDownloader
    from data.repositories.track_repository import HybridTrackRepository
    from domain.use_cases.download_tracks import DownloadTracks

    temp_root = Path(tempfile.mkdtemp(prefix="digdeeper_dl_bench_"))
    try:
        valid_m4a = temp_root / "fixture_full.m4a"
        short_m4a = temp_root / "fixture_short.m4a"
        _generate_m4a(valid_m4a, duration_s=200.0)
        _generate_m4a(short_m4a, duration_s=5.0)
        _LocalAmdlHandler.valid_audio = valid_m4a.read_bytes()
        _LocalAmdlHandler.short_audio = short_m4a.read_bytes()

        port = _free_port()
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), _LocalAmdlHandler)
        srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        srv_thread.start()

        sqlite = SQLiteClient(temp_root / "bench.db")
        vectors = LanceDBClient(temp_root / "bench.lancedb")
        await sqlite.connect()
        await vectors.connect()

        try:
            target_ids = await _seed_10k_catalog(sqlite, vectors)
            repo = HybridTrackRepository(sqlite, vectors)
            # Simulate stale revision (e.g. another process / worker updated catalog)
            repo._seen_catalog_revision = -1

            lancedb_calls = {
                "refresh": 0,
                "get_vector": 0,
                "get_vectors": 0,
                "upsert_many": 0,
            }
            orig_refresh = vectors.refresh
            orig_get_vector = vectors.get_vector
            orig_get_vectors = vectors.get_vectors
            orig_upsert_many = vectors.upsert_many

            async def spy_refresh(*args: Any, **kwargs: Any) -> Any:
                lancedb_calls["refresh"] += 1
                return await orig_refresh(*args, **kwargs)

            async def spy_get_vector(*args: Any, **kwargs: Any) -> Any:
                lancedb_calls["get_vector"] += 1
                return await orig_get_vector(*args, **kwargs)

            async def spy_get_vectors(*args: Any, **kwargs: Any) -> Any:
                lancedb_calls["get_vectors"] += 1
                return await orig_get_vectors(*args, **kwargs)

            async def spy_upsert_many(*args: Any, **kwargs: Any) -> Any:
                lancedb_calls["upsert_many"] += 1
                return await orig_upsert_many(*args, **kwargs)

            vectors.refresh = spy_refresh  # type: ignore[method-assign]
            vectors.get_vector = spy_get_vector  # type: ignore[method-assign]
            vectors.get_vectors = spy_get_vectors  # type: ignore[method-assign]
            vectors.upsert_many = spy_upsert_many  # type: ignore[method-assign]

            downloader = AmdlHttpTrackDownloader(
                base_url=f"http://127.0.0.1:{port}",
                timeout_seconds=60.0,
                playwright_storage_dir=temp_root / "pw_profile",
                playwright_idle_timeout=120.0,
            )
            use_case = DownloadTracks(
                track_repository=repo,
                downloader=downloader,
                output_dir=str(temp_root / "downloads"),
                clock=time.monotonic,
            )

            try:
                # 1. Cold first track
                t_cold_0 = time.monotonic()
                cold_res = await use_case.download_many([target_ids[0]])
                cold_wall = time.monotonic() - t_cold_0

                # 2. Warm subsequent tracks (3 tracks)
                t_warm_0 = time.monotonic()
                warm_res = await use_case.download_many(target_ids[1:4])
                warm_wall = time.monotonic() - t_warm_0

                # 3. Deterministic fast-failing track (duration sanity guard)
                t_fail_0 = time.monotonic()
                fail_res = await use_case.download_many([target_ids[4]])
                fail_wall = time.monotonic() - t_fail_0
            finally:
                await downloader.close(shutting_down=True)
                httpd.shutdown()
                httpd.server_close()

            return {
                "catalog_tracks": 10_000,
                "cold": {
                    "wall_s": round(cold_wall, 4),
                    "downloaded": cold_res.downloaded,
                    "failed": cold_res.failed,
                    "timings": {k: round(v, 4) for k, v in cold_res.timings},
                },
                "warm_3_tracks": {
                    "wall_s": round(warm_wall, 4),
                    "per_track_wall_s": round(warm_wall / 3.0, 4),
                    "downloaded": warm_res.downloaded,
                    "failed": warm_res.failed,
                    "timings_total": {k: round(v, 4) for k, v in warm_res.timings},
                },
                "failed_1_track": {
                    "wall_s": round(fail_wall, 4),
                    "failed": fail_res.failed,
                    "errors": list(fail_res.errors),
                    "timings": {k: round(v, 4) for k, v in fail_res.timings},
                },
                "lancedb_calls_under_stale_revision": lancedb_calls,
            }
        finally:
            await vectors.close()
            await sqlite.close()
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="DigDeeper download pipeline benchmark")
    parser.parse_args()
    report = asyncio.run(run_benchmark())
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
