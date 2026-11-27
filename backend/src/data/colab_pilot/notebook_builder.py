"""Build and verify the thin Google Colab notebook with bundled portable worker."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DEFAULT_WORKER_PATH = Path(__file__).resolve().with_name("worker.py")
DEFAULT_NOTEBOOK_PATH = (
    Path(__file__).resolve().parents[4]
    / "notebooks"
    / "digdeeper_colab_index_pilot.ipynb"
)


def _cell_markdown(lines: list[str]) -> dict[str, Any]:
    return {
        "cell_type": "markdown",
        "metadata": {},
        "source": [line + "\n" for line in lines[:-1]] + ([lines[-1]] if lines else []),
    }


def _cell_code(lines: list[str], *, cell_id: str | None = None) -> dict[str, Any]:
    cell: dict[str, Any] = {
        "cell_type": "code",
        "execution_count": None,
        "metadata": {},
        "outputs": [],
        "source": [line + "\n" for line in lines[:-1]] + ([lines[-1]] if lines else []),
    }
    if cell_id is not None:
        cell["metadata"]["digdeeper_cell"] = cell_id
    return cell


def build_colab_notebook_dict(worker_source: str) -> dict[str, Any]:
    """Return a valid nbformat v4 Colab notebook bundling ``worker_source``."""
    worker_lines = worker_source.rstrip("\n").splitlines()
    cells = [
        _cell_markdown(
            [
                "# DigDeeper Local — Opt-In Colab Indexing Pilot",
                "",
                "1. Before clicking **Runtime → Run all**, select a GPU runtime (**Runtime → Change runtime type → T4 GPU**).",
                "2. Start a stopwatch when you open/connect Colab, and stop it when `digdeeper_colab_results.json` finishes downloading.",
                "3. When prompted in Step 4, upload **only** your frozen `*.jsonl` manifest (`track_id` + `preview_url`).",
            ]
        ),
        _cell_code(
            [
                "# Step 1: GPU Preflight Check (aborts before setup if no GPU is assigned)",
                "import shutil, subprocess, torch",
                "",
                "print('PyTorch:', torch.__version__, '| CUDA available:', torch.cuda.is_available())",
                "if not torch.cuda.is_available():",
                "    raise RuntimeError(",
                "        'No GPU assigned in this Colab session! '",
                "        'Go to Runtime -> Change runtime type -> T4 GPU, then Run all again.'",
                "    )",
                "print('Assigned GPU:', torch.cuda.get_device_name(0))",
                "print('FFmpeg on PATH:', shutil.which('ffmpeg'))",
            ],
            cell_id="gpu_preflight",
        ),
        _cell_code(
            [
                "# Step 2: Provider Setup (install only missing runtime packages & verify ffmpeg)",
                "import importlib, shutil, subprocess, sys, time",
                "",
                "setup_t0 = time.monotonic()",
                "if shutil.which('ffmpeg') is None:",
                "    subprocess.run(['apt-get', 'update', '-qq'], check=True)",
                "    subprocess.run(['apt-get', 'install', '-y', '-qq', 'ffmpeg'], check=True)",
                "",
                "missing = []",
                "for pkg in ('httpx', 'threadpoolctl', 'librosa', 'transformers', 'soundfile'):",
                "    try:",
                "        importlib.import_module(pkg)",
                "    except ImportError:",
                "        missing.append(pkg)",
                "if missing:",
                "    print('Installing missing packages:', missing)",
                "    subprocess.check_call([sys.executable, '-m', 'pip', 'install', '-q', *missing])",
                "else:",
                "    print('All required Python packages already present.')",
                "",
                "setup_install_seconds = time.monotonic() - setup_t0",
                "print(f'Setup dependencies ready in {setup_install_seconds:.2f}s')",
            ],
            cell_id="setup",
        ),
        _cell_code(
            [
                "%%writefile digdeeper_colab_worker.py",
                *worker_lines,
            ],
            cell_id="bundled_worker",
        ),
        _cell_code(
            [
                "# Step 4: Upload frozen JSONL manifest (the ONLY data file uploaded)",
                "from pathlib import Path",
                "import time",
                "from google.colab import files",
                "from digdeeper_colab_worker import load_manifest_jsonl",
                "",
                "upload_t0 = time.monotonic()",
                "uploaded = files.upload()",
                "upload_wait_seconds = time.monotonic() - upload_t0",
                "",
                "if len(uploaded) != 1:",
                "    raise ValueError(f'Expected exactly 1 manifest file, got {len(uploaded)}')",
                "manifest_name = next(iter(uploaded))",
                "manifest_path = Path(manifest_name)",
                "manifest_rows, manifest_sha256 = load_manifest_jsonl(manifest_path)",
                "print(f'Loaded {len(manifest_rows)} tracks from {manifest_name}')",
                "print(f'Manifest SHA-256: {manifest_sha256}')",
                "print(f'Upload wait: {upload_wait_seconds:.2f}s')",
            ],
            cell_id="upload_manifest",
        ),
        _cell_code(
            [
                "# Step 5: Run portable worker on GPU with pinned local CLAP revision",
                "import asyncio, time",
                "from pathlib import Path",
                "from digdeeper_colab_worker import (",
                "    DEFAULT_MODEL_ID,",
                "    DEFAULT_MODEL_REVISION,",
                "    run_worker,",
                ")",
                "",
                "results_path = Path('digdeeper_colab_results.json')",
                "last_reported = [0]",
                "def _on_progress(done: int, ok: int, err: int) -> None:",
                "    if done - last_reported[0] >= 25 or done == len(manifest_rows) or done == 1:",
                "        last_reported[0] = done",
                "        print(f'[colab] {done}/{len(manifest_rows)} ok={ok} failed={err}')",
                "",
                "payload = await run_worker(",
                "    manifest_path=manifest_path,",
                "    output_path=results_path,",
                "    provider='colab',",
                "    model_id=DEFAULT_MODEL_ID,",
                "    model_revision=DEFAULT_MODEL_REVISION,",
                "    device='cuda',",
                "    batch_size='auto',",
                "    track_batch_size=16,",
                "    decode_workers=16,",
                "    require_gpu=True,",
                "    setup_and_model_load_seconds=None,",
                "    upload_wait_seconds=upload_wait_seconds,",
                "    progress_callback=_on_progress,",
                ")",
                "# Include pip/apt setup duration alongside model load in setup_and_model_load_seconds",
                "import json",
                "payload['runtime']['timings']['setup_and_model_load_seconds'] = round(",
                "    globals().get('setup_install_seconds', 0.0) + payload['runtime']['timings']['model_load_seconds'], 3",
                ")",
                "results_path.write_text(json.dumps(payload, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')",
                "rt = payload['runtime']",
                "print('GPU:', rt['gpu_name'], '| CPU fallback:', rt['cpu_fallback'])",
                "print('Counts:', rt['counts'])",
                "print('Timings (s):', rt['timings'])",
            ],
            cell_id="run_worker",
        ),
        _cell_code(
            [
                "# Step 6: Download single results JSON file",
                "from google.colab import files",
                "files.download(str(results_path))",
                "print('Download triggered for digdeeper_colab_results.json.')",
                "print('Stop your continuous Connect-to-download stopwatch once download finishes, and pass it to `dig pilot record-timings` / `dig pilot compare`.')",
            ],
            cell_id="download_results",
        ),
    ]

    return {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {
            "colab": {
                "provenance": [],
                "gpuType": "T4",
            },
            "kernelspec": {
                "display_name": "Python 3",
                "name": "python3",
            },
            "language_info": {
                "name": "python",
                "version": "3.11",
            },
            "accelerator": "GPU",
        },
        "cells": cells,
    }


def extract_bundled_worker_source(notebook: dict[str, Any]) -> str:
    """Extract the bundled worker source from ``notebook`` (strips ``%%writefile`` header)."""
    for cell in notebook.get("cells", []):
        if cell.get("metadata", {}).get("digdeeper_cell") == "bundled_worker":
            raw = "".join(cell.get("source", []))
            lines = raw.splitlines()
            if not lines or not lines[0].startswith("%%writefile "):
                raise ValueError("Bundled worker cell missing %%writefile directive")
            return "\n".join(lines[1:]) + "\n"
    raise ValueError("Notebook missing bundled_worker cell")


def write_colab_notebook(
    worker_path: Path = DEFAULT_WORKER_PATH,
    notebook_path: Path = DEFAULT_NOTEBOOK_PATH,
) -> Path:
    """Generate the Colab notebook from ``worker_path`` and write to ``notebook_path``."""
    worker_source = worker_path.read_text(encoding="utf-8")
    nb = build_colab_notebook_dict(worker_source)
    notebook_path.parent.mkdir(parents=True, exist_ok=True)
    notebook_path.write_text(json.dumps(nb, indent=2) + "\n", encoding="utf-8")
    return notebook_path


__all__ = [
    "DEFAULT_NOTEBOOK_PATH",
    "DEFAULT_WORKER_PATH",
    "build_colab_notebook_dict",
    "extract_bundled_worker_source",
    "write_colab_notebook",
]
