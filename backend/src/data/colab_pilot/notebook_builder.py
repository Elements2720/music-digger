"""Build and verify the thin Google Colab notebook with bundled portable v2 worker."""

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
                "# DigDeeper Local — Colab Indexing Pilot v2 (One-Upload L4 Session)",
                "",
                "1. Select a GPU runtime first (**Runtime → Change runtime type → L4 GPU** recommended, or **T4 GPU**), then click **Runtime → Run all**.",
                "2. When prompted in **Step 4**, upload your single `digdeeper_colab_upload.zip` exported from the local Pipeline screen.",
                "3. Defaults: **3 hours** max session (stops taking new work 10 min early so completed batches finish cleanly), **GPU auto-tuning** (**L4 / A100 ≥20 GB:** `muq`/`all` batch 32 & 32 decoders, `maest` batch 64 & 32 decoders; **T4 ≥12 GB:** `muq`/`all` batch 16 & 16 decoders, `maest` batch 32 & 16 decoders). Auto-detects `engine` (`muq`, `maest`, or `all`) from `batches_index.json` inside your upload zip using a single `24 kHz` decode.",
                "4. **Final download:** Step 6 downloads `digdeeper_colab_results.zip` once when processing finishes. Mid-run checkpoints (`digdeeper_colab_checkpoint.zip`, saved every batch on the Colab VM) are optional **extra downloads that use home quota** (`CHECKPOINT_DOWNLOAD_MINUTES = 45`, or set `0` to skip automatic mid-run downloads). **Step 6b** is strictly manual and skipped during **Run all**.",
            ]
        ),
        _cell_code(
            [
                "# Step 1: GPU Preflight Check (aborts before setup if no GPU is assigned)",
                "import os, shutil, torch",
                "",
                "print('PyTorch:', torch.__version__, '| CUDA available:', torch.cuda.is_available())",
                "if not torch.cuda.is_available():",
                "    raise RuntimeError(",
                "        'No GPU assigned in this Colab session! '",
                "        'Go to Runtime -> Change runtime type -> GPU (L4/T4), then Run all again.'",
                "    )",
                "_props = torch.cuda.get_device_properties(0)",
                "print(f'Assigned GPU: {torch.cuda.get_device_name(0)} ({_props.total_memory / (1024**3):.1f} GiB VRAM) | CPUs: {os.cpu_count()}')",
                "print('FFmpeg on PATH:', shutil.which('ffmpeg'))",
            ],
            cell_id="gpu_preflight",
        ),
        _cell_code(
            [
                "# Step 2: Provider Setup (force-pin versions BEFORE importing transformers)",
                "import importlib, importlib.metadata, re, shutil, subprocess, sys, time",
                "",
                "setup_t0 = time.monotonic()",
                "if shutil.which('ffmpeg') is None:",
                "    subprocess.run(['apt-get', 'update', '-qq'], check=True)",
                "    subprocess.run(['apt-get', 'install', '-y', '-qq', 'ffmpeg'], check=True)",
                "",
                "def _pkg_version(dist_name: str) -> str | None:",
                "    try:",
                "        return importlib.metadata.version(dist_name)",
                "    except importlib.metadata.PackageNotFoundError:",
                "        return None",
                "",
                "def _hub_ok(ver: str | None) -> bool:",
                "    if not ver:",
                "        return False",
                "    m = re.match(r'^(\\d+)\\.(\\d+)', ver)",
                "    if not m:",
                "        return False",
                "    major, minor = int(m.group(1)), int(m.group(2))",
                "    return major == 0 and minor >= 24",
                "",
                "pinned_to_install = []",
                "if _pkg_version('transformers') != '4.47.1':",
                "    pinned_to_install.append('transformers==4.47.1')",
                "if not _hub_ok(_pkg_version('huggingface-hub')):",
                "    pinned_to_install.append('huggingface-hub>=0.24.0,<1.0')",
                "if _pkg_version('muq') != '0.1.0':",
                "    pinned_to_install.append('muq==0.1.0')",
                "if _pkg_version('soxr') is None:",
                "    pinned_to_install.append('soxr')",
                "if _pkg_version('maest-infer') != '0.2.0':",
                "    pinned_to_install.append('maest-infer==0.2.0')",
                "",
                "for pkg in ('httpx', 'threadpoolctl', 'librosa', 'scipy', 'soundfile'):",
                "    try:",
                "        importlib.import_module(pkg)",
                "    except ImportError:",
                "        pinned_to_install.append(pkg)",
                "",
                "if pinned_to_install:",
                "    print('Installing pinned/missing packages:', pinned_to_install)",
                "    subprocess.check_call([sys.executable, '-m', 'pip', 'install', '-q', *pinned_to_install])",
                "else:",
                "    print('All pinned Python packages already present.')",
                "",
                "import torch",
                "print('Post-setup PyTorch:', torch.__version__, '| CUDA available:', torch.cuda.is_available())",
                "if not torch.cuda.is_available():",
                "    raise RuntimeError('CUDA became unavailable after pip install!')",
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
                "# Step 4: Upload ONE file (digdeeper_colab_upload.zip from the local Pipeline screen)",
                "from pathlib import Path",
                "import time",
                "from google.colab import files",
                "from digdeeper_colab_worker import load_upload_bundle",
                "",
                "upload_t0 = time.monotonic()",
                "uploaded = files.upload()",
                "upload_wait_seconds = time.monotonic() - upload_t0",
                "",
                "if len(uploaded) != 1:",
                "    raise ValueError(f'Expected exactly 1 upload file (.zip or .jsonl), got {len(uploaded)}')",
                "upload_name = next(iter(uploaded))",
                "upload_path = Path(upload_name)",
                "batches, upload_bytes = load_upload_bundle(upload_path)",
                "total_upload_tracks = sum(len(items) for _, items, _ in batches)",
                "print(f'Loaded {len(batches)} batch(es), {total_upload_tracks} tracks from {upload_name} ({upload_bytes / 1024:.1f} KiB)')",
                "print(f'Upload wait: {upload_wait_seconds:.2f}s')",
            ],
            cell_id="upload_manifest",
        ),
        _cell_code(
            [
                "# Step 5: Process all batches (models loaded once, auto-tuned for L4 / T4 / A100)",
                "#@markdown Session settings ('auto' scales batch/decoders by VRAM & CPU count)",
                "SESSION_HOURS = 3.0  #@param {type:'number'}",
                "STOP_RESERVE_MINUTES = 10.0  #@param {type:'number'}",
                "DECODE_WORKERS = 'auto'  #@param {type:'string'}",
                "TRACK_BATCH_SIZE = 'auto'  #@param {type:'string'}",
                "#@markdown GPU batch size (applies to MuQ, MAEST, and All 3 Models)",
                "GPU_BATCH_SIZE = 'auto'  #@param {type:'string'}",
                "#@markdown Mid-run checkpoint downloads (EXTRA download that uses home quota; set 0 to keep on VM only)",
                "CHECKPOINT_DOWNLOAD_MINUTES = 45.0  #@param {type:'number'}",
                "",
                "import asyncio, json, time, zipfile",
                "from pathlib import Path",
                "from google.colab import files",
                "from digdeeper_colab_worker import run_bundle",
                "",
                "results_zip_path = Path('digdeeper_colab_results.zip')",
                "checkpoint_zip_path = Path('digdeeper_colab_checkpoint.zip')",
                "_step6_results_downloaded = False",
                "last_printed = [0.0]",
                "",
                "def _on_progress(info: dict) -> None:",
                "    now = time.monotonic()",
                "    if now - last_printed[0] >= 10.0 or info['done'] == info['total_tracks']:",
                "        last_printed[0] = now",
                "        print(",
                "            f\"[colab] batch {info['batch_index']}/{info['batch_count']} | \"",
                "            f\"ok={info['ok']} failed={info['failed']} | \"",
                "            f\"{info['ok_tracks_per_min']:.1f} ok/min | \"",
                "            f\"work_eta={info['eta_work_text']} | budget_left={info['budget_left_text']}\",",
                "            flush=True,",
                "        )",
                "",
                "def _on_checkpoint(cp_path: Path, rt: dict) -> None:",
                "    size_mb = cp_path.stat().st_size / (1024 * 1024)",
                "    print(f\"[checkpoint] EXTRA mid-run download (uses home quota): {cp_path.name} ({size_mb:.2f} MiB, ok={rt['succeeded']}, batches={rt['batches_completed']}/{rt['batches_total']})\", flush=True)",
                "    files.download(str(cp_path))",
                "",
                "def _parse_int_or_auto(val):",
                "    return 'auto' if str(val).strip().lower() == 'auto' else max(1, int(val))",
                "",
                "parsed_batch_size = _parse_int_or_auto(GPU_BATCH_SIZE)",
                "parsed_track_batch_size = _parse_int_or_auto(TRACK_BATCH_SIZE)",
                "parsed_decode_workers = _parse_int_or_auto(DECODE_WORKERS)",
                "try:",
                "    summary = await run_bundle(",
                "        upload_path=upload_path,",
                "        output_zip_path=results_zip_path,",
                "        checkpoint_zip_path=checkpoint_zip_path,",
                "        provider='colab',",
                "        device='cuda',",
                "        batch_size=parsed_batch_size,",
                "        track_batch_size=parsed_track_batch_size,",
                "        decode_workers=parsed_decode_workers,",
                "        require_gpu=True,",
                "        max_runtime_seconds=float(SESSION_HOURS) * 3600.0,",
                "        stop_reserve_seconds=float(STOP_RESERVE_MINUTES) * 60.0,",
                "        checkpoint_interval_seconds=float(CHECKPOINT_DOWNLOAD_MINUTES) * 60.0,",
                "        setup_and_model_load_seconds=globals().get('setup_install_seconds', 0.0),",
                "        upload_wait_seconds=globals().get('upload_wait_seconds'),",
                "        checkpoint_callback=_on_checkpoint if float(CHECKPOINT_DOWNLOAD_MINUTES) > 0 else None,",
                "        progress_callback=_on_progress,",
                "    )",
                "except asyncio.CancelledError:",
                "    if checkpoint_zip_path.is_file():",
                "        try:",
                "            with zipfile.ZipFile(checkpoint_zip_path, 'r') as _zf:",
                "                _idx = json.loads(_zf.read('results_index.json').decode('utf-8'))",
                "                print(f\"[interrupted] {_idx.get('batches_completed', 0)} completed batch(es) already saved in {checkpoint_zip_path.name}; use Step 6b to download.\", flush=True)",
                "        except Exception:",
                "            print(f'[interrupted] Checkpoint exists at {checkpoint_zip_path.name}; use Step 6b to download.', flush=True)",
                "    raise",
                "print('Summary:', summary)",
            ],
            cell_id="run_worker",
        ),
        _cell_code(
            [
                "# Step 6: Download ONE final results bundle (import on local Pipeline screen)",
                "from google.colab import files",
                "size_mb = results_zip_path.stat().st_size / (1024 * 1024)",
                "print(f'Downloading {results_zip_path.name} ({size_mb:.2f} MiB)...')",
                "files.download(str(results_zip_path))",
                "_step6_results_downloaded = True",
            ],
            cell_id="download_results",
        ),
        _cell_code(
            [
                "# Optional Step 6b (Manual only — skipped by Run all): EXTRA checkpoint download (uses home quota)",
                "#@markdown Only use this cell if you stopped Step 5 early and Step 6 did not run. Tick the box and run ONLY this cell:",
                "CONFIRM_MANUAL_CHECKPOINT_DOWNLOAD = False  #@param {type:'boolean'}",
                "from pathlib import Path",
                "from google.colab import files",
                "cp = Path('digdeeper_colab_checkpoint.zip')",
                "if not CONFIRM_MANUAL_CHECKPOINT_DOWNLOAD:",
                "    print('Step 6b skipped during Run all (set CONFIRM_MANUAL_CHECKPOINT_DOWNLOAD = True to download checkpoint manually).')",
                "elif globals().get('_step6_results_downloaded', False):",
                "    print('Final results were already downloaded in Step 6; skipping duplicate checkpoint download.')",
                "elif cp.is_file():",
                "    print(f'EXTRA checkpoint download (uses home quota): {cp.name} ({cp.stat().st_size / (1024 * 1024):.2f} MiB)...')",
                "    files.download(str(cp))",
                "else:",
                "    print('No checkpoint file generated yet.')",
            ],
            cell_id="manual_checkpoint_download",
        ),
    ]

    return {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {
            "colab": {
                "provenance": [],
                "gpuType": "L4",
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
