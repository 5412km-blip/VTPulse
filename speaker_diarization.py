"""speaker_diarization.py - 離線語者分離（Speaker Diarization）隔離引擎與講者分軌 SRT 輸出

架構與規範：
- 完全隔離於 `bin/diarization/.venv`（透過 `uv` 安裝輕量 `sherpa-onnx`、`numpy`、`soundfile`，不需 PyTorch），絕不污染主 `.venv`。
- 模型存放於 `bin/diarization/models/`，使用 `k2-fsa/sherpa-onnx` 官方免 Token 開源模型：
  - 語者切分：pyannote-segmentation-3-0（MIT）
  - 聲紋特徵：3D-Speaker CAM++ 中英雙語聲紋（Apache-2.0，附 ERes2Net 備援）
- 嚴格遵守「🔒 僅本機模式」：開啟時禁止下載安裝隔離環境與模型；已安裝完成之環境可 100% 離線執行。
- 為第二階段聲紋庫預留介面：Worker 同時回傳各語者群集的平均正規化 512 維聲紋向量，並支援 `--extract-embedding` 模式。
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from i18n import t
from progress_utils import extract_progress_percent, is_transient_progress_line

PROJECT_ROOT = Path(__file__).resolve().parent
DIAR_BASE_DIR = PROJECT_ROOT / "bin" / "diarization"
DIAR_VENV_DIR = DIAR_BASE_DIR / ".venv"
DIAR_MODELS_DIR = DIAR_BASE_DIR / "models"
DIAR_WORKER_PATH = DIAR_BASE_DIR / "diarize_worker.py"
DEFAULT_VOICEPRINTS_PATH = PROJECT_ROOT / "speaker_voiceprints.json"

DEFAULT_VOICEPRINT_THRESHOLD = 0.62
MIN_VOICEPRINT_THRESHOLD = 0.40
MAX_VOICEPRINT_THRESHOLD = 0.90

SEG_MODEL_ARCHIVE_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
    "speaker-segmentation-models/sherpa-onnx-pyannote-segmentation-3-0.tar.bz2"
)
SEG_MODEL_DIR_NAME = "sherpa-onnx-pyannote-segmentation-3-0"

EMB_MODEL_PRIMARY_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
    "speaker-recongition-models/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx"
)
EMB_MODEL_PRIMARY_NAME = "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx"

EMB_MODEL_FALLBACK_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
    "speaker-recongition-models/3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx"
)
EMB_MODEL_FALLBACK_NAME = "3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx"

DIAR_OUTPUT_MERGED = "merged"
DIAR_OUTPUT_SPLIT = "split"
DIAR_OUTPUT_BOTH = "both"
VALID_DIAR_OUTPUT_MODES = (DIAR_OUTPUT_MERGED, DIAR_OUTPUT_SPLIT, DIAR_OUTPUT_BOTH)

# 經實機探測 sherpa_onnx (v2.0.4) FastClustering.__call__ 確認：
# threshold 為餘弦距離上限（1 - cosine_similarity）；值越大合併越寬鬆、群數越少。
# 由 0.55 上調至 0.72 可顯著減少含 BGM／唱歌／笑聲時雙人影片被過度切碎（例如誤切成 7 群）的問題。
DEFAULT_CLUSTERING_THRESHOLD = 0.72

_SENSITIVE_ENV_NAMES = {
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENAI_API_KEY",
    "CLIPPER_OPENAI_API_KEY",
    "COHERE_API_KEY",
    "ANTHROPIC_API_KEY",
    "HF_TOKEN",
    "HUGGING_FACE_HUB_TOKEN",
    "HUGGINGFACEHUB_API_TOKEN",
}

_SPEAKER_ID_RE = re.compile(r"^speaker_(\d+)$", re.IGNORECASE)
_UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_SELF_INTRO_CUES = (
    "我是",
    "大家好",
    "我叫",
    "叫我",
    "哈囉",
    "你好",
    "わたしは",
    "私は",
    "ぼくは",
    "僕は",
    "俺は",
    "こんにちは",
    "こんばんは",
    "はじめまして",
    "i am ",
    "i'm ",
    "my name is",
    "call me ",
    "hello everyone",
    "저는 ",
    "안녕하세요",
    "제 이름은",
)


@dataclass
class DiarizedSrtSegment:
    """附帶語者標籤的 SRT 字幕片段（完全相容 whisper_engine.SrtSegment 欄位介面）。"""

    start_sec: float
    end_sec: float
    text: str
    speaker: str = ""
    speaker_id: str = ""


def _is_local_only_privacy_enabled(local_only: Optional[bool] = None) -> bool:
    if local_only is not None and bool(local_only):
        return True
    return os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"


def _no_win_popen_kwargs() -> Dict[str, Any]:
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        return {
            "startupinfo": si,
            "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        }
    return {}


def _sanitized_subprocess_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """子行程不繼承 API 金鑰；強制注入 UTF-8，僅本機模式時設定離線旗標。"""
    env = os.environ.copy()
    for key in list(env):
        upper = key.upper()
        if upper in _SENSITIVE_ENV_NAMES or "API_KEY" in upper or upper.endswith("_SECRET"):
            env.pop(key, None)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if _is_local_only_privacy_enabled():
        env["HF_HUB_OFFLINE"] = "1"
        env["TRANSFORMERS_OFFLINE"] = "1"
    if extra:
        env.update(extra)
    return env


def _terminate_process_tree(proc: Optional[subprocess.Popen[Any]], wait_sec: float = 3.0) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=max(0.5, float(wait_sec)))
            except subprocess.TimeoutExpired:
                pass
        if proc.poll() is None:
            if os.name == "nt" and proc.pid:
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=5,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                    )
                except Exception:
                    pass
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=3)
            except Exception:
                pass
    except Exception:
        pass


def get_diar_base_dir(project_root: Optional[Path] = None) -> Path:
    root = Path(project_root) if project_root is not None else PROJECT_ROOT
    return root / "bin" / "diarization"


def get_diar_venv_dir(project_root: Optional[Path] = None) -> Path:
    return get_diar_base_dir(project_root) / ".venv"


def get_diar_models_dir(project_root: Optional[Path] = None) -> Path:
    return get_diar_base_dir(project_root) / "models"


def get_diar_venv_python(project_root: Optional[Path] = None) -> Path:
    venv_dir = get_diar_venv_dir(project_root)
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def find_segmentation_model(project_root: Optional[Path] = None) -> Optional[Path]:
    """尋找已下載的 pyannote 語者切分 ONNX 模型（支援 model.onnx 與 model.int8.onnx）。"""
    models_dir = get_diar_models_dir(project_root)
    if not models_dir.is_dir():
        return None
    candidates = [
        models_dir / SEG_MODEL_DIR_NAME / "model.onnx",
        models_dir / SEG_MODEL_DIR_NAME / "model.int8.onnx",
        models_dir / "model.onnx",
        models_dir / "model.int8.onnx",
    ]
    for cand in candidates:
        if cand.is_file() and cand.stat().st_size > 1024:
            return cand
    for sub in sorted(models_dir.iterdir()):
        if sub.is_dir() and "segmentation" in sub.name.lower():
            for fname in ("model.onnx", "model.int8.onnx"):
                fp = sub / fname
                if fp.is_file() and fp.stat().st_size > 1024:
                    return fp
    return None


def find_embedding_model(project_root: Optional[Path] = None) -> Optional[Path]:
    """尋找已下載的 3D-Speaker 聲紋特徵 ONNX 模型（主選 CAM++ 或備援 ERes2Net）。"""
    models_dir = get_diar_models_dir(project_root)
    if not models_dir.is_dir():
        return None
    for fname in (EMB_MODEL_PRIMARY_NAME, EMB_MODEL_FALLBACK_NAME):
        fp = models_dir / fname
        if fp.is_file() and fp.stat().st_size > 1024:
            return fp
    for fp in sorted(models_dir.glob("*.onnx")):
        low = fp.name.lower()
        if ("3dspeaker" in low or "speaker" in low or "campplus" in low or "eres2net" in low) and fp.stat().st_size > 1024:
            return fp
    return None


def is_diarization_venv_ready(project_root: Optional[Path] = None) -> bool:
    """快速檢查隔離虛擬環境與 sherpa_onnx 套件是否存在（不啟動子行程）。"""
    py = get_diar_venv_python(project_root)
    if not py.is_file():
        return False
    venv_dir = get_diar_venv_dir(project_root)
    if os.name == "nt":
        site_root = venv_dir / "Lib" / "site-packages"
        return (site_root / "sherpa_onnx").is_dir()
    for p in (venv_dir / "lib").glob("python*/site-packages"):
        if (p / "sherpa_onnx").is_dir():
            return True
    return False


def is_diarization_installed(project_root: Optional[Path] = None) -> bool:
    """確認語者分離隔離環境、sherpa-onnx 與雙 ONNX 模型皆已就緒（可 100% 離線執行）。"""
    if not is_diarization_venv_ready(project_root):
        return False
    if find_segmentation_model(project_root) is None:
        return False
    if find_embedding_model(project_root) is None:
        return False
    return True


def _validate_archive_member_path(dest_root: Path, member_name: str) -> Path:
    """嚴防 Zip/Tar Slip 路徑穿越：拒絕絕對路徑、磁碟機前綴、空檔名與 `..` 逃逸。"""
    raw = str(member_name or "").replace("\\", "/")
    if not raw or raw.startswith("/") or raw.startswith("../") or raw == "..":
        raise ValueError(t("diar.err_unsafe_archive_path", name=repr(member_name)))
    if re.match(r"^[A-Za-z]:", raw):
        raise ValueError(t("diar.err_unsafe_archive_path", name=repr(member_name)))
    parts = [p for p in raw.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        raise ValueError(t("diar.err_unsafe_archive_path", name=repr(member_name)))
    dest_resolved = dest_root.resolve()
    target = dest_resolved.joinpath(*parts).resolve()
    try:
        target.relative_to(dest_resolved)
    except ValueError as exc:
        raise ValueError(t("diar.err_unsafe_archive_path", name=repr(member_name))) from exc
    return target


def safe_extract_tar_bz2(archive_path: Path, dest_dir: Path) -> List[Path]:
    """安全解壓 `.tar.bz2`（嚴防 Tar Slip 路徑穿越、符號連結與硬連結逃逸）。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest_dir.resolve()
    extracted: List[Path] = []
    with tarfile.open(str(archive_path), "r:bz2") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                raise ValueError(t("diar.err_unsafe_archive_path", name=repr(member.name)))
            target = _validate_archive_member_path(dest_resolved, member.name)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(member)
            if src is None:
                continue
            with src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            extracted.append(target)
    return extracted


def safe_extract_zip(archive_path: Path, dest_dir: Path) -> List[Path]:
    """安全解壓 `.zip`（嚴防 Zip Slip 路徑穿越與外部符號連結）。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest_dir.resolve()
    extracted: List[Path] = []
    with zipfile.ZipFile(str(archive_path), "r") as zf:
        for info in zf.infolist():
            # Unix symlink external_attr check
            unix_mode = (info.external_attr >> 16) & 0o170000
            if unix_mode == 0o120000:
                raise ValueError(t("diar.err_unsafe_archive_path", name=repr(info.filename)))
            target = _validate_archive_member_path(dest_resolved, info.filename)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            extracted.append(target)
    return extracted


def _find_uv_exe(project_root: Optional[Path] = None) -> Optional[Path]:
    root = Path(project_root) if project_root is not None else PROJECT_ROOT
    exe_name = "uv.exe" if os.name == "nt" else "uv"
    cands = [
        root / "bin" / "diarization" / exe_name,
        root / "bin" / "audio_separator" / exe_name,
        root / "bin" / "cohere_transcribe" / exe_name,
        root / "bin" / "custom_asr" / exe_name,
    ]
    which_uv = shutil.which("uv")
    if which_uv:
        cands.append(Path(which_uv))
    for c in cands:
        if c and c.is_file():
            return c
    return None


def _ensure_uv_exe(
    log_cb: Optional[Callable[[str], None]] = None,
    *,
    project_root: Optional[Path] = None,
    local_only: Optional[bool] = None,
) -> Path:
    existing = _find_uv_exe(project_root)
    if existing is not None:
        return existing
    if _is_local_only_privacy_enabled(local_only):
        raise RuntimeError(t("diar.err_local_only_uv"))
    if os.name != "nt":
        raise RuntimeError(t("diar.err_uv_not_found"))
    base_dir = get_diar_base_dir(project_root)
    base_dir.mkdir(parents=True, exist_ok=True)
    uv_zip = base_dir / "uv.zip"
    uv_exe = base_dir / "uv.exe"
    uv_tmp = base_dir / "uv.exe.tmp"
    url = "https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip"
    if log_cb:
        log_cb(t("diar.log_downloading_uv"))
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "VTPulse/1.0"})
        with urllib.request.urlopen(req, timeout=90) as resp, uv_zip.open("wb") as fp:
            shutil.copyfileobj(resp, fp)
        extracted = False
        with zipfile.ZipFile(uv_zip, "r") as zf:
            for info in zf.infolist():
                _validate_archive_member_path(base_dir, info.filename)
                if info.filename.lower().endswith("uv.exe"):
                    with zf.open(info) as src, uv_tmp.open("wb") as dst:
                        shutil.copyfileobj(src, dst)
                    extracted = True
                    break
        if not extracted or not uv_tmp.is_file() or uv_tmp.stat().st_size < 1024:
            raise RuntimeError(t("diar.err_uv_download_failed"))
        with uv_tmp.open("rb") as chk:
            if chk.read(2) != b"MZ":
                raise RuntimeError(t("diar.err_uv_invalid_pe"))
        os.replace(str(uv_tmp), str(uv_exe))
    finally:
        for p in (uv_zip, uv_tmp):
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass
    return uv_exe


def _run_streamed_cmd(
    cmd: List[str],
    *,
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    env: Optional[Dict[str, str]] = None,
    cwd: Optional[Path] = None,
    pct_range: Tuple[float, float] = (0.0, 100.0),
) -> int:
    run_env = _sanitized_subprocess_env(env)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=run_env,
        cwd=str(cwd) if cwd else None,
        **_no_win_popen_kwargs(),
    )
    assert proc.stdout is not None
    lo, hi = pct_range
    try:
        for raw_line in proc.stdout:
            if cancel_event and cancel_event.is_set():
                _terminate_process_tree(proc, wait_sec=3.0)
                raise RuntimeError(t("diar.err_cancelled"))
            line = raw_line.rstrip()
            if not line:
                continue
            if is_transient_progress_line(line):
                if progress_cb:
                    pct = extract_progress_percent(line)
                    if pct is not None:
                        mapped = lo + (hi - lo) * (pct / 100.0)
                        progress_cb(mapped, line.strip()[:100])
                    else:
                        progress_cb(-1.0, line.strip()[:100])
                continue
            if log_cb:
                log_cb(line)
        try:
            return proc.wait(timeout=1800)
        except subprocess.TimeoutExpired as exc:
            _terminate_process_tree(proc, wait_sec=3.0)
            raise RuntimeError(t("diar.err_timeout")) from exc
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass
        if proc.poll() is None:
            _terminate_process_tree(proc, wait_sec=3.0)


def _download_file_with_progress(
    url: str,
    dest_path: Path,
    *,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    pct_range: Tuple[float, float] = (0.0, 100.0),
    label: str = "",
) -> Path:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_name(dest_path.name + ".tmp")
    lo, hi = pct_range
    req = urllib.request.Request(url, headers={"User-Agent": "VTPulse/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=180) as resp, tmp_path.open("wb") as fp:
            total_hdr = resp.headers.get("Content-Length")
            total_bytes = int(total_hdr) if (total_hdr and total_hdr.isdigit()) else 0
            downloaded = 0
            last_report = 0.0
            while True:
                if cancel_event and cancel_event.is_set():
                    raise RuntimeError(t("diar.err_cancelled"))
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                fp.write(chunk)
                downloaded += len(chunk)
                now = time.monotonic()
                if progress_cb and (now - last_report >= 0.15 or (total_bytes > 0 and downloaded >= total_bytes)):
                    last_report = now
                    if total_bytes > 0:
                        frac = min(1.0, downloaded / float(total_bytes))
                        pct = lo + (hi - lo) * frac
                        mb_done = downloaded / (1024.0 * 1024.0)
                        mb_tot = total_bytes / (1024.0 * 1024.0)
                        progress_cb(pct, f"{label} ({mb_done:.1f}/{mb_tot:.1f} MB)")
                    else:
                        mb_done = downloaded / (1024.0 * 1024.0)
                        progress_cb(-1.0, f"{label} ({mb_done:.1f} MB)")
        if not tmp_path.is_file() or tmp_path.stat().st_size < 1024:
            raise RuntimeError(t("diar.err_download_incomplete", name=dest_path.name))
        os.replace(str(tmp_path), str(dest_path))
        return dest_path
    finally:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass


_WORKER_SCRIPT_SOURCE = r'''# -*- coding: utf-8 -*-
"""隔離環境內執行的離線語者分離與聲紋抽取 Worker（由 speaker_diarization.py 自動維護）"""
import argparse
import json
import math
import sys
import traceback
from pathlib import Path


def _read_mono_16k(wav_path: str):
    import numpy as np
    import soundfile as sf

    samples, sr = sf.read(str(wav_path), dtype="float32", always_2d=False)
    if samples.ndim > 1:
        samples = np.mean(samples, axis=1, dtype=np.float32)
    samples = np.ascontiguousarray(samples, dtype=np.float32)
    return samples, int(sr)


def _l2_normalize(vec):
    norm = math.sqrt(sum(float(x) * float(x) for x in vec))
    if norm <= 1e-12:
        return [float(x) for x in vec]
    return [float(x) / norm for x in vec]


def _extract_embedding_for_slice(extractor, samples, sr: int):
    stream = extractor.create_stream()
    stream.accept_waveform(sr, samples.tolist())
    stream.input_finished()
    if not extractor.is_ready(stream):
        return None
    vec = extractor.compute(stream)
    if vec is None:
        return None
    return _l2_normalize(list(vec))


def _compute_cluster_embeddings(extractor, samples, sr: int, segments):
    import numpy as np

    by_spk = {}
    for seg in segments:
        spk = str(seg["speaker"])
        s_idx = max(0, int(round(float(seg["start"]) * sr)))
        e_idx = min(len(samples), int(round(float(seg["end"]) * sr)))
        if e_idx - s_idx < int(sr * 0.25):
            continue
        by_spk.setdefault(spk, []).append((e_idx - s_idx, s_idx, e_idx))

    out_embeddings = {}
    for spk, spans in by_spk.items():
        # 取最長的前 12 段（累計不超過 60 秒）計算穩健平均正規化聲紋
        spans.sort(key=lambda x: x[0], reverse=True)
        vecs = []
        acc_samples = 0
        max_samples = sr * 60
        for length, s_idx, e_idx in spans[:12]:
            if acc_samples >= max_samples:
                break
            chunk = samples[s_idx:e_idx]
            vec = _extract_embedding_for_slice(extractor, chunk, sr)
            if vec:
                vecs.append(np.asarray(vec, dtype=np.float32))
                acc_samples += length
        if vecs:
            mean_vec = np.mean(np.stack(vecs, axis=0), axis=0)
            out_embeddings[spk] = _l2_normalize(mean_vec.tolist())
    return out_embeddings


def _extract_asr_segment_embeddings(extractor, samples, sr: int, asr_segments, min_dur_sec: float = 0.45):
    min_samples = max(1, int(round(sr * float(min_dur_sec))))
    out = []
    for seg in asr_segments or []:
        try:
            s_val = float(seg.get("start", 0.0))
            e_val = float(seg.get("end", 0.0))
        except Exception:
            out.append(None)
            continue
        if (e_val - s_val) < float(min_dur_sec):
            out.append(None)
            continue
        s_idx = max(0, int(round(s_val * sr)))
        e_idx = min(len(samples), int(round(e_val * sr)))
        if (e_idx - s_idx) < min_samples:
            out.append(None)
            continue
        try:
            vec = _extract_embedding_for_slice(extractor, samples[s_idx:e_idx], sr)
            out.append(vec if vec else None)
        except Exception:
            out.append(None)
    return out


def main():
    parser = argparse.ArgumentParser(description="VTPulse Offline Speaker Diarization Worker")
    parser.add_argument("--wav", required=True, help="16kHz mono WAV path")
    parser.add_argument("--seg-model", default="", help="pyannote segmentation onnx model path")
    parser.add_argument("--emb-model", required=True, help="speaker embedding onnx model path")
    parser.add_argument("--num-clusters", type=int, default=-1, help="fixed speaker count, or -1 for auto")
    parser.add_argument("--threshold", type=float, default=0.72, help="cosine distance upper bound when num-clusters == -1")
    parser.add_argument("--num-threads", type=int, default=4, help="CPU threads for ONNX Runtime")
    parser.add_argument("--extract-embedding", action="store_true", help="only extract normalized speaker embedding")
    parser.add_argument("--asr-segments-json", default="", help="optional JSON list of {start, end} for per-sentence embeddings")
    parser.add_argument("--output-json", required=True, help="path to write structured JSON output")
    args = parser.parse_args()

    import sherpa_onnx

    samples, sr = _read_mono_16k(args.wav)
    duration_sec = float(len(samples)) / float(sr) if sr > 0 else 0.0

    emb_cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
        model=args.emb_model,
        num_threads=max(1, int(args.num_threads)),
        debug=False,
        provider="cpu",
    )
    extractor = sherpa_onnx.SpeakerEmbeddingExtractor(emb_cfg)

    if args.extract_embedding:
        emb = _extract_embedding_for_slice(extractor, samples, sr)
        result = {
            "ok": emb is not None,
            "embedding": emb or [],
            "dim": len(emb) if emb else 0,
            "duration_sec": round(duration_sec, 3),
        }
        Path(args.output_json).write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        return 0

    if not args.seg_model:
        raise RuntimeError("--seg-model is required for diarization mode")

    diar_cfg = sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                model=args.seg_model,
            ),
            num_threads=max(1, int(args.num_threads)),
            debug=False,
            provider="cpu",
        ),
        embedding=emb_cfg,
        clustering=sherpa_onnx.FastClusteringConfig(
            num_clusters=int(args.num_clusters),
            threshold=float(args.threshold),
        ),
        min_duration_on=0.2,
        min_duration_off=0.2,
    )
    if not diar_cfg.validate():
        raise RuntimeError("OfflineSpeakerDiarizationConfig validation failed")

    sd = sherpa_onnx.OfflineSpeakerDiarization(diar_cfg)

    def _cb(num_processed_chunks: int, num_total_chunks: int) -> int:
        if num_total_chunks > 0:
            pct = min(99.0, max(0.0, (float(num_processed_chunks) / float(num_total_chunks)) * 100.0))
            print(f"DIAR_PROGRESS:{pct:.1f}", flush=True)
        return 0

    raw_segs = sd.process(samples, callback=_cb).sort_by_start_time()
    segments = []
    seen_speakers = set()
    for seg in raw_segs:
        spk_id = f"speaker_{int(seg.speaker)}"
        seen_speakers.add(spk_id)
        segments.append(
            {
                "start": round(float(seg.start), 3),
                "end": round(float(seg.end), 3),
                "speaker": spk_id,
            }
        )

    speaker_embeddings = _compute_cluster_embeddings(extractor, samples, sr, segments)
    asr_segment_embeddings = []
    if args.asr_segments_json:
        asr_p = Path(args.asr_segments_json)
        if asr_p.is_file():
            try:
                asr_list = json.loads(asr_p.read_text(encoding="utf-8"))
                if isinstance(asr_list, list):
                    asr_segment_embeddings = _extract_asr_segment_embeddings(
                        extractor, samples, sr, asr_list, min_dur_sec=0.45
                    )
            except Exception:
                asr_segment_embeddings = []
    result = {
        "ok": True,
        "duration_sec": round(duration_sec, 3),
        "num_speakers": len(seen_speakers),
        "segments": segments,
        "speaker_embeddings": speaker_embeddings,
        "asr_segment_embeddings": asr_segment_embeddings,
    }
    Path(args.output_json).write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    print("DIAR_PROGRESS:100.0", flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        traceback.print_exc()
        sys.exit(1)
'''


def ensure_diar_worker_script(project_root: Optional[Path] = None) -> Path:
    """確保 `bin/diarization/diarize_worker.py` 永遠同步為最新版本。"""
    base_dir = get_diar_base_dir(project_root)
    base_dir.mkdir(parents=True, exist_ok=True)
    worker_path = base_dir / "diarize_worker.py"
    if not worker_path.is_file() or worker_path.read_text(encoding="utf-8", errors="ignore") != _WORKER_SCRIPT_SOURCE:
        worker_path.write_text(_WORKER_SCRIPT_SOURCE, encoding="utf-8")
    return worker_path


def install_diarization_backend(
    *,
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    project_root: Optional[Path] = None,
    local_only: Optional[bool] = None,
) -> Path:
    """
    建立隔離語者分離環境（`bin/diarization/.venv` + 免 Token 開源 ONNX 模型）：
    - 嚴格遵守「🔒 僅本機模式」：開啟時立即阻擋連網安裝。
    - 僅安裝輕量 `sherpa-onnx`、`numpy`、`soundfile`（不需安裝 PyTorch）。
    - 下載並以 Tar Slip 安全解壓 pyannote-segmentation-3-0 與 3D-Speaker 聲紋模型。
    """
    if _is_local_only_privacy_enabled(local_only):
        raise RuntimeError(t("diar.err_local_only_install"))

    base_dir = get_diar_base_dir(project_root)
    venv_dir = get_diar_venv_dir(project_root)
    models_dir = get_diar_models_dir(project_root)
    base_dir.mkdir(parents=True, exist_ok=True)
    models_dir.mkdir(parents=True, exist_ok=True)

    if progress_cb:
        progress_cb(2.0, t("diar.install_step_uv"))
    uv_exe = _ensure_uv_exe(log_cb, project_root=project_root, local_only=local_only)

    env = _sanitized_subprocess_env({"UV_LINK_MODE": "copy"})

    # 1. 建立隔離虛擬環境
    py_exe = get_diar_venv_python(project_root)
    if not py_exe.is_file():
        if log_cb:
            log_cb(t("diar.log_step1_venv"))
        if progress_cb:
            progress_cb(8.0, t("diar.install_step_venv"))
        rc = _run_streamed_cmd(
            [str(uv_exe), "venv", "--python", "3.11", str(venv_dir)],
            log_cb=log_cb,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
            env=env,
            pct_range=(8.0, 20.0),
        )
        if rc != 0:
            raise RuntimeError(t("diar.err_venv_failed", rc=rc))

    # 2. 安裝輕量 sherpa-onnx + numpy + soundfile（不需 PyTorch）
    if not is_diarization_venv_ready(project_root):
        if log_cb:
            log_cb(t("diar.log_step2_pkgs"))
        if progress_cb:
            progress_cb(22.0, t("diar.install_step_pkgs"))
        rc = _run_streamed_cmd(
            [
                str(uv_exe),
                "pip",
                "install",
                "--python",
                str(py_exe),
                "sherpa-onnx",
                "numpy",
                "soundfile",
            ],
            log_cb=log_cb,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
            env=env,
            pct_range=(22.0, 55.0),
        )
        if rc != 0:
            raise RuntimeError(t("diar.err_pkgs_failed", rc=rc))

    # 3. 下載並安全解壓 pyannote 語者切分模型（免 Token）
    if find_segmentation_model(project_root) is None:
        if log_cb:
            log_cb(t("diar.log_step3_seg"))
        if progress_cb:
            progress_cb(56.0, t("diar.install_step_seg_model"))
        archive_path = models_dir / "sherpa-onnx-pyannote-segmentation-3-0.tar.bz2"
        try:
            _download_file_with_progress(
                SEG_MODEL_ARCHIVE_URL,
                archive_path,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                pct_range=(56.0, 72.0),
                label="pyannote-segmentation-3-0",
            )
            safe_extract_tar_bz2(archive_path, models_dir)
        finally:
            try:
                if archive_path.exists():
                    archive_path.unlink()
            except OSError:
                pass
        if find_segmentation_model(project_root) is None:
            raise RuntimeError(t("diar.err_seg_missing"))

    # 4. 下載 3D-Speaker 聲紋特徵模型（主選 CAM++，404 自動備援 ERes2Net）
    if find_embedding_model(project_root) is None:
        if log_cb:
            log_cb(t("diar.log_step4_emb"))
        if progress_cb:
            progress_cb(74.0, t("diar.install_step_emb_model"))
        primary_dst = models_dir / EMB_MODEL_PRIMARY_NAME
        try:
            _download_file_with_progress(
                EMB_MODEL_PRIMARY_URL,
                primary_dst,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                pct_range=(74.0, 95.0),
                label="3D-Speaker CAM++",
            )
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                if log_cb:
                    log_cb(t("diar.log_emb_fallback"))
                fallback_dst = models_dir / EMB_MODEL_FALLBACK_NAME
                _download_file_with_progress(
                    EMB_MODEL_FALLBACK_URL,
                    fallback_dst,
                    progress_cb=progress_cb,
                    cancel_event=cancel_event,
                    pct_range=(74.0, 95.0),
                    label="3D-Speaker ERes2Net",
                )
            else:
                raise
        if find_embedding_model(project_root) is None:
            raise RuntimeError(t("diar.err_emb_verify"))

    ensure_diar_worker_script(project_root)
    if not is_diarization_installed(project_root):
        raise RuntimeError(t("diar.err_install_verify"))

    if progress_cb:
        progress_cb(100.0, t("diar.install_done"))
    if log_cb:
        log_cb(t("diar.log_install_ready"))
    return py_exe


def _convert_media_to_16k_mono_wav(
    media_path: Path,
    out_wav: Path,
    *,
    start_sec: Optional[float] = None,
    duration_sec: Optional[float] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Path:
    from bot import get_ffmpeg_bin

    ffmpeg_bin = get_ffmpeg_bin()
    cmd: List[str] = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
    ]
    if start_sec is not None and float(start_sec) > 0.0:
        cmd += ["-ss", f"{float(start_sec):.3f}"]
    cmd += ["-i", str(media_path)]
    if duration_sec is not None and float(duration_sec) > 0.0:
        cmd += ["-t", f"{float(duration_sec):.3f}"]
    cmd += [
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        str(out_wav),
    ]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_sanitized_subprocess_env(),
        **_no_win_popen_kwargs(),
    )
    try:
        while proc.poll() is None:
            if cancel_event and cancel_event.is_set():
                _terminate_process_tree(proc, wait_sec=2.0)
                raise RuntimeError(t("diar.err_cancelled"))
            time.sleep(0.1)
        if proc.returncode != 0:
            err_txt = (proc.stderr.read() if proc.stderr else "").strip()[:240]
            raise RuntimeError(t("diar.err_ffmpeg_wav", error=err_txt or f"exit={proc.returncode}"))
    finally:
        if proc.stderr:
            try:
                proc.stderr.close()
            except Exception:
                pass
        if proc.poll() is None:
            _terminate_process_tree(proc, wait_sec=2.0)
    if not out_wav.is_file() or out_wav.stat().st_size < 100:
        raise RuntimeError(t("diar.err_ffmpeg_wav_invalid"))
    return out_wav


def format_diarization_speaker_stats(
    diar_segments: Sequence[Any],
    speaker_names: Optional[Dict[str, str]] = None,
) -> str:
    """彙整各語者區間數與總時長，輸出精簡診斷摘要（如 `講者1: 12段/54.2s｜講者2: 10段/88.1s`）。"""
    counts: Dict[str, int] = {}
    durs: Dict[str, float] = {}
    order: List[str] = []
    name_map = {str(k).strip(): str(v).strip() for k, v in (speaker_names or {}).items() if str(k).strip() and str(v).strip()}
    order_idx: Dict[str, int] = {}

    for seg in diar_segments or []:
        s_val, e_val, spk = _get_diar_fields(seg)
        if not spk:
            continue
        if spk not in counts:
            counts[spk] = 0
            durs[spk] = 0.0
            order.append(spk)
            order_idx[spk] = len(order)
        counts[spk] += 1
        durs[spk] += max(0.0, e_val - s_val)

    parts: List[str] = []
    for spk in order:
        lbl = name_map.get(spk) or format_default_speaker_label(spk, order_index=order_idx[spk])
        parts.append(t("diar.speaker_stat_item", label=lbl, count=counts[spk], sec=f"{durs[spk]:.1f}"))
    return "｜".join(parts)


def run_speaker_diarization(
    media_path: Path,
    *,
    num_speakers: int = -1,
    threshold: float = DEFAULT_CLUSTERING_THRESHOLD,
    num_threads: int = 4,
    asr_segments: Optional[Sequence[Any]] = None,
    cancel_event: Optional[threading.Event] = None,
    log: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    project_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    對指定音訊／影片執行離線語者分離，回傳結構化字典：
    `{"ok": True, "segments": [...], "speaker_embeddings": {...}, "asr_segment_embeddings": [...], "num_speakers": N}`
    """
    if not is_diarization_installed(project_root):
        raise RuntimeError(t("diar.err_not_installed"))

    seg_model = find_segmentation_model(project_root)
    emb_model = find_embedding_model(project_root)
    if seg_model is None or emb_model is None:
        raise RuntimeError(t("diar.err_models_missing"))

    worker_path = ensure_diar_worker_script(project_root)
    py_exe = get_diar_venv_python(project_root)

    tmp_dir = Path(tempfile.mkdtemp(prefix="vtp_diar_"))
    tmp_wav = tmp_dir / "input_16k.wav"
    out_json = tmp_dir / "diar_result.json"
    asr_json = tmp_dir / "asr_segments.json"
    try:
        if progress_cb:
            progress_cb(5.0, t("diar.status_preparing_audio"))
        _convert_media_to_16k_mono_wav(Path(media_path), tmp_wav, cancel_event=cancel_event)

        if progress_cb:
            progress_cb(12.0, t("diar.status_analyzing"))
        eff_clusters = int(num_speakers) if int(num_speakers) >= 1 else -1
        cmd = [
            str(py_exe),
            str(worker_path),
            "--wav",
            str(tmp_wav),
            "--seg-model",
            str(seg_model),
            "--emb-model",
            str(emb_model),
            "--num-clusters",
            str(eff_clusters),
            "--threshold",
            f"{float(threshold):.3f}",
            "--num-threads",
            str(max(1, int(num_threads))),
            "--output-json",
            str(out_json),
        ]
        if asr_segments:
            asr_payload = []
            for seg in asr_segments:
                s_v, e_v, _txt = _get_seg_fields(seg)
                asr_payload.append({"start": round(s_v, 3), "end": round(max(s_v, e_v), 3)})
            if asr_payload:
                asr_json.write_text(json.dumps(asr_payload, ensure_ascii=False), encoding="utf-8")
                cmd += ["--asr-segments-json", str(asr_json)]
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_sanitized_subprocess_env(),
            **_no_win_popen_kwargs(),
        )
        assert proc.stdout is not None
        tail_lines: List[str] = []
        try:
            for raw_line in proc.stdout:
                if cancel_event and cancel_event.is_set():
                    _terminate_process_tree(proc, wait_sec=3.0)
                    raise RuntimeError(t("diar.err_cancelled"))
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("DIAR_PROGRESS:"):
                    try:
                        pct = float(line.split(":", 1)[1].strip())
                        if progress_cb:
                            mapped = 12.0 + (pct / 100.0) * 86.0
                            progress_cb(mapped, t("diar.status_analyzing_pct", pct=int(round(pct))))
                    except ValueError:
                        pass
                    continue
                tail_lines.append(line)
                if len(tail_lines) > 20:
                    tail_lines.pop(0)
            rc = proc.wait(timeout=3600)
        finally:
            try:
                proc.stdout.close()
            except Exception:
                pass
            if proc.poll() is None:
                _terminate_process_tree(proc, wait_sec=3.0)

        if rc != 0 or not out_json.is_file():
            err_detail = tail_lines[-1][:220] if tail_lines else f"exit={rc}"
            raise RuntimeError(t("diar.err_worker_failed", error=err_detail))

        data = json.loads(out_json.read_text(encoding="utf-8"))
        if progress_cb:
            progress_cb(100.0, t("diar.status_done"))
        if log:
            segs_list = data.get("segments") or []
            log(
                t(
                    "diar.log_detected",
                    speakers=int(data.get("num_speakers", 0)),
                    segments=len(segs_list),
                )
            )
            stats_line = format_diarization_speaker_stats(segs_list)
            if stats_line:
                log(t("diar.log_speaker_stats", stats=stats_line))
        return data
    finally:
        shutil.rmtree(str(tmp_dir), ignore_errors=True)


def extract_speaker_embedding(
    media_path: Path,
    *,
    start_sec: Optional[float] = None,
    duration_sec: Optional[float] = None,
    num_threads: int = 4,
    cancel_event: Optional[threading.Event] = None,
    project_root: Optional[Path] = None,
) -> List[float]:
    """對指定音訊（可選起點與秒數）抽取正規化 512 維聲紋向量。"""
    if not is_diarization_installed(project_root):
        raise RuntimeError(t("diar.err_not_installed"))
    emb_model = find_embedding_model(project_root)
    if emb_model is None:
        raise RuntimeError(t("diar.err_emb_model_missing"))
    worker_path = ensure_diar_worker_script(project_root)
    py_exe = get_diar_venv_python(project_root)
    tmp_dir = Path(tempfile.mkdtemp(prefix="vtp_emb_"))
    tmp_wav = tmp_dir / "ref_16k.wav"
    out_json = tmp_dir / "emb_result.json"
    try:
        _convert_media_to_16k_mono_wav(
            Path(media_path),
            tmp_wav,
            start_sec=start_sec,
            duration_sec=duration_sec,
            cancel_event=cancel_event,
        )
        res = subprocess.run(
            [
                str(py_exe),
                str(worker_path),
                "--wav",
                str(tmp_wav),
                "--emb-model",
                str(emb_model),
                "--num-threads",
                str(max(1, int(num_threads))),
                "--extract-embedding",
                "--output-json",
                str(out_json),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_sanitized_subprocess_env(),
            timeout=300,
            **_no_win_popen_kwargs(),
        )
        if res.returncode != 0 or not out_json.is_file():
            err_tail = (res.stderr or res.stdout or "").strip().splitlines()
            raise RuntimeError(t("diar.err_emb_extract_failed", error=err_tail[-1][:200] if err_tail else f"exit={res.returncode}"))
        data = json.loads(out_json.read_text(encoding="utf-8"))
        emb = data.get("embedding")
        if not isinstance(emb, list) or not emb:
            raise RuntimeError(t("diar.err_emb_empty"))
        return l2_normalize_vector([float(x) for x in emb])
    finally:
        shutil.rmtree(str(tmp_dir), ignore_errors=True)


def extract_voiceprint_embedding(
    media_path: Path,
    *,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
    default_duration_sec: float = 30.0,
    num_threads: int = 4,
    cancel_event: Optional[threading.Event] = None,
    project_root: Optional[Path] = None,
) -> List[float]:
    """
    透過 FFmpeg 擷取指定區間（未指定則預設取前 30 秒有效音段）並抽出 L2 正規化聲紋向量。
    暫存 16kHz WAV 與結果 JSON 於 finally 完整刪除。
    """
    eff_start: Optional[float] = None
    eff_dur: Optional[float] = None
    if start_sec is not None:
        eff_start = max(0.0, float(start_sec))
    if end_sec is not None:
        end_v = max(0.0, float(end_sec))
        s_v = eff_start if eff_start is not None else 0.0
        if end_v <= s_v:
            raise ValueError(t("voiceprint.err_invalid_range"))
        eff_start = s_v
        eff_dur = end_v - s_v
    else:
        eff_dur = max(1.0, float(default_duration_sec))
    return extract_speaker_embedding(
        Path(media_path),
        start_sec=eff_start,
        duration_sec=eff_dur,
        num_threads=num_threads,
        cancel_event=cancel_event,
        project_root=project_root,
    )


def parse_optional_time_sec(raw_text: str) -> Optional[float]:
    """解析選填時間字串（支援 SS、MM:SS、HH:MM:SS，留空回傳 None，格式不合法拋 ValueError）。"""
    s = str(raw_text or "").strip()
    if not s:
        return None
    parts = s.split(":")
    if len(parts) > 3:
        raise ValueError(t("voiceprint.err_invalid_time", value=s))
    try:
        nums = [float(p.strip()) for p in parts]
    except ValueError as exc:
        raise ValueError(t("voiceprint.err_invalid_time", value=s)) from exc
    if any(not math.isfinite(n) or n < 0.0 for n in nums):
        raise ValueError(t("voiceprint.err_invalid_time", value=s))
    if len(nums) == 1:
        return nums[0]
    if len(nums) == 2:
        if nums[1] >= 60.0:
            raise ValueError(t("voiceprint.err_invalid_time", value=s))
        return nums[0] * 60.0 + nums[1]
    if nums[1] >= 60.0 or nums[2] >= 60.0:
        raise ValueError(t("voiceprint.err_invalid_time", value=s))
    return nums[0] * 3600.0 + nums[1] * 60.0 + nums[2]


def format_time_sec_short(sec: Optional[float]) -> str:
    """將秒數格式化為 MM:SS 或 HH:MM:SS 精簡顯示。"""
    if sec is None:
        return ""
    total = max(0, int(round(float(sec))))
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def l2_normalize_vector(vec: Sequence[float]) -> List[float]:
    """將向量正規化為單位長度（L2 norm = 1.0）。"""
    floats = [float(x) for x in (vec or []) if math.isfinite(float(x))]
    if not floats:
        return []
    norm = math.sqrt(sum(x * x for x in floats))
    if norm <= 1e-12:
        return floats
    return [x / norm for x in floats]


def compute_centroid_embedding(embeddings: Sequence[Sequence[float]]) -> List[float]:
    """計算多段樣本聲紋的平均 L2 正規化質心向量（自動忽略空向量或維度不符者）。"""
    valid: List[List[float]] = []
    dim = 0
    for raw in embeddings or []:
        normed = l2_normalize_vector(raw)
        if not normed:
            continue
        if dim == 0:
            dim = len(normed)
        if len(normed) != dim:
            continue
        valid.append(normed)
    if not valid or dim == 0:
        return []
    count = float(len(valid))
    mean_vec = [sum(v[i] for v in valid) / count for i in range(dim)]
    return l2_normalize_vector(mean_vec)


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """計算兩支聲紋向量的餘弦相似度（範圍 -1.0～1.0）。"""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for a, b in zip(vec_a, vec_b):
        fa = float(a)
        fb = float(b)
        dot += fa * fb
        na += fa * fa
        nb += fb * fb
    denom = math.sqrt(na) * math.sqrt(nb)
    if denom <= 1e-12:
        return 0.0
    val = dot / denom
    return max(-1.0, min(1.0, val))


def clamp_voiceprint_threshold(
    value: Any,
    default: float = DEFAULT_VOICEPRINT_THRESHOLD,
) -> float:
    try:
        v = float(value)
        if not math.isfinite(v):
            return default
        return round(max(MIN_VOICEPRINT_THRESHOLD, min(MAX_VOICEPRINT_THRESHOLD, v)), 3)
    except (TypeError, ValueError):
        return default


def _empty_voiceprint_store() -> Dict[str, Any]:
    return {
        "version": 1,
        "threshold": DEFAULT_VOICEPRINT_THRESHOLD,
        "speakers": [],
    }


def _recompute_speaker_centroid(entry: Dict[str, Any]) -> None:
    samples = entry.get("samples")
    if not isinstance(samples, list):
        entry["samples"] = []
        entry["centroid"] = []
        return
    embs = [s.get("embedding") for s in samples if isinstance(s, dict) and isinstance(s.get("embedding"), list)]
    entry["centroid"] = compute_centroid_embedding(embs)


def normalize_voiceprint_store(raw: Any) -> Dict[str, Any]:
    """正規化並驗證聲紋庫結構，自動重算每位主播的質心向量。"""
    if not isinstance(raw, dict):
        return _empty_voiceprint_store()
    threshold = clamp_voiceprint_threshold(raw.get("threshold"), DEFAULT_VOICEPRINT_THRESHOLD)
    speakers_out: List[Dict[str, Any]] = []
    seen_names: set[str] = set()
    raw_speakers = raw.get("speakers")
    if isinstance(raw_speakers, list):
        for item in raw_speakers:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name or name.lower() in seen_names:
                continue
            seen_names.add(name.lower())
            norm_samples: List[Dict[str, Any]] = []
            for s in (item.get("samples") or []):
                if not isinstance(s, dict):
                    continue
                emb = l2_normalize_vector(s.get("embedding") or [])
                if not emb:
                    continue
                norm_samples.append(
                    {
                        "id": str(s.get("id") or uuid.uuid4().hex[:12]),
                        "label": str(s.get("label") or "").strip(),
                        "start_sec": float(s["start_sec"]) if s.get("start_sec") is not None else None,
                        "end_sec": float(s["end_sec"]) if s.get("end_sec") is not None else None,
                        "created_at": str(s.get("created_at") or "").strip(),
                        "embedding": emb,
                    }
                )
            entry: Dict[str, Any] = {
                "name": name,
                "samples": norm_samples,
                "centroid": compute_centroid_embedding([s["embedding"] for s in norm_samples]),
            }
            if not entry["centroid"] and isinstance(item.get("centroid"), list):
                entry["centroid"] = l2_normalize_vector(item["centroid"])
            speakers_out.append(entry)
    return {
        "version": 1,
        "threshold": threshold,
        "speakers": speakers_out,
    }


def load_voiceprint_store(path: Optional[Path] = None) -> Dict[str, Any]:
    """讀取本機聲紋庫（預設 `speaker_voiceprints.json`）；檔案損毀時自動備份 `.corrupt` 並回傳空庫。"""
    target = Path(path) if path is not None else DEFAULT_VOICEPRINTS_PATH
    if not target.is_file():
        return _empty_voiceprint_store()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        return normalize_voiceprint_store(raw)
    except Exception:
        try:
            backup = target.with_name(target.name + ".corrupt")
            shutil.copy2(str(target), str(backup))
        except OSError:
            pass
        return _empty_voiceprint_store()


def save_voiceprint_store(store: Dict[str, Any], path: Optional[Path] = None) -> Path:
    """以原子寫入（暫存檔 + os.replace）保存聲紋庫至本機 JSON（僅存純數值向量與中繼資料）。"""
    target = Path(path) if path is not None else DEFAULT_VOICEPRINTS_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    clean_store = normalize_voiceprint_store(store)
    payload = json.dumps(clean_store, ensure_ascii=False, indent=2)
    tmp_path = target.with_name(f".{target.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(str(tmp_path), str(target))
    finally:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
    return target


def add_voiceprint_speaker(store: Dict[str, Any], name: str) -> Dict[str, Any]:
    clean = str(name or "").strip()
    if not clean:
        raise ValueError(t("voiceprint.err_empty_name"))
    speakers = store.setdefault("speakers", [])
    for spk in speakers:
        if str(spk.get("name", "")).strip().lower() == clean.lower():
            raise ValueError(t("voiceprint.err_duplicate_name", name=clean))
    entry: Dict[str, Any] = {"name": clean, "samples": [], "centroid": []}
    speakers.append(entry)
    return entry


def rename_voiceprint_speaker(store: Dict[str, Any], old_name: str, new_name: str) -> bool:
    old_c = str(old_name or "").strip()
    new_c = str(new_name or "").strip()
    if not new_c:
        raise ValueError(t("voiceprint.err_empty_name"))
    speakers = store.get("speakers") or []
    target_entry = None
    for spk in speakers:
        nm = str(spk.get("name", "")).strip()
        if nm == old_c:
            target_entry = spk
        elif nm.lower() == new_c.lower():
            raise ValueError(t("voiceprint.err_duplicate_name", name=new_c))
    if target_entry is None:
        return False
    target_entry["name"] = new_c
    return True


def delete_voiceprint_speaker(store: Dict[str, Any], name: str) -> bool:
    clean = str(name or "").strip()
    speakers = store.get("speakers") or []
    before = len(speakers)
    store["speakers"] = [s for s in speakers if str(s.get("name", "")).strip() != clean]
    return len(store["speakers"]) < before


def add_voiceprint_sample(
    store: Dict[str, Any],
    speaker_name: str,
    embedding: Sequence[float],
    *,
    label: str = "",
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
    created_at: str = "",
) -> Dict[str, Any]:
    """為主播新增一筆正規化聲紋樣本並自動重算質心向量。"""
    norm_emb = l2_normalize_vector(embedding)
    if not norm_emb:
        raise ValueError(t("diar.err_emb_empty"))
    clean_name = str(speaker_name or "").strip()
    target = None
    for spk in store.setdefault("speakers", []):
        if str(spk.get("name", "")).strip() == clean_name:
            target = spk
            break
    if target is None:
        target = add_voiceprint_speaker(store, clean_name)
    sample = {
        "id": uuid.uuid4().hex[:12],
        "label": str(label or "").strip(),
        "start_sec": float(start_sec) if start_sec is not None else None,
        "end_sec": float(end_sec) if end_sec is not None else None,
        "created_at": str(created_at or "").strip() or datetime.now().strftime("%Y-%m-%d %H:%M"),
        "embedding": norm_emb,
    }
    target.setdefault("samples", []).append(sample)
    _recompute_speaker_centroid(target)
    return sample


def remove_voiceprint_sample(store: Dict[str, Any], speaker_name: str, sample_id: str) -> bool:
    """移除指定主播的單筆樣本並自動重算質心向量。"""
    clean_name = str(speaker_name or "").strip()
    sid = str(sample_id or "").strip()
    for spk in store.get("speakers") or []:
        if str(spk.get("name", "")).strip() == clean_name:
            samples = spk.get("samples") or []
            before = len(samples)
            spk["samples"] = [s for s in samples if str(s.get("id", "")) != sid]
            if len(spk["samples"]) < before:
                _recompute_speaker_centroid(spk)
                return True
            return False
    return False


def score_embedding_against_voiceprints(
    embedding: Sequence[float],
    voiceprint_store: Dict[str, Any],
    *,
    threshold: Optional[float] = None,
) -> List[Tuple[str, float, bool]]:
    """將單一聲紋向量與聲紋庫所有主播比對，回傳依相似度降冪排序的 `(主播名, 分數, 是否達標)` 清單。"""
    norm_emb = l2_normalize_vector(embedding)
    if not norm_emb or not isinstance(voiceprint_store, dict):
        return []
    eff_th = (
        clamp_voiceprint_threshold(threshold)
        if threshold is not None
        else clamp_voiceprint_threshold(voiceprint_store.get("threshold"))
    )
    scored: List[Tuple[str, float, bool]] = []
    for spk in voiceprint_store.get("speakers") or []:
        if not isinstance(spk, dict):
            continue
        name = str(spk.get("name") or "").strip()
        if not name:
            continue
        centroid = spk.get("centroid") or []
        if not centroid and isinstance(spk.get("samples"), list):
            centroid = compute_centroid_embedding(
                [s.get("embedding") or [] for s in spk["samples"] if isinstance(s, dict)]
            )
        if not centroid:
            continue
        sim = cosine_similarity(norm_emb, centroid)
        scored.append((name, round(sim, 4), sim >= eff_th))
    scored.sort(key=lambda x: (-x[1], x[0]))
    return scored


def _collect_voiceprint_centroids(voiceprint_store: Optional[Dict[str, Any]]) -> List[Tuple[str, List[float]]]:
    if not isinstance(voiceprint_store, dict):
        return []
    spk_centroids: List[Tuple[str, List[float]]] = []
    for spk in voiceprint_store.get("speakers") or []:
        if not isinstance(spk, dict):
            continue
        name = str(spk.get("name") or "").strip()
        if not name:
            continue
        centroid = spk.get("centroid") or []
        if not centroid and isinstance(spk.get("samples"), list):
            centroid = compute_centroid_embedding(
                [s.get("embedding") or [] for s in spk["samples"] if isinstance(s, dict)]
            )
        norm_c = l2_normalize_vector(centroid)
        if norm_c:
            spk_centroids.append((name, norm_c))
    return spk_centroids


def match_clusters_to_voiceprints_detailed(
    cluster_embeddings: Dict[str, Sequence[float]],
    voiceprint_store: Dict[str, Any],
    *,
    threshold: Optional[float] = None,
    merge_margin: float = 0.06,
    allow_many_to_one: bool = True,
) -> Tuple[Dict[str, Tuple[str, float]], set[str]]:
    """
    兩輪確定性聲紋群集配對：
    - 第一輪（貪婪 1-to-1 主力配對）：由高到低確保每位已知主播優先綁定最像她的主力群集，避免兩人互搶名稱。
    - 第二輪（同主播碎片群集合併，Many-to-1）：針對其餘尚未配對的碎片群集，若其對某位第一輪已配對主播 S
      的相似度 >= threshold，且 S 為全庫最高分並領先第二高分 >= merge_margin（或庫內僅 1 人），
      則併入同一主播 S，避免自動模式把同一位主播切碎成多份 SRT。
    回傳 `(all_matches, merged_cluster_ids)`。
    """
    if not cluster_embeddings or not isinstance(voiceprint_store, dict):
        return {}, set()
    eff_th = (
        clamp_voiceprint_threshold(threshold)
        if threshold is not None
        else clamp_voiceprint_threshold(voiceprint_store.get("threshold"))
    )
    eff_margin = max(0.0, float(merge_margin))

    spk_centroids = _collect_voiceprint_centroids(voiceprint_store)
    if not spk_centroids:
        return {}, set()

    norm_clusters: Dict[str, List[float]] = {}
    candidates: List[Tuple[float, str, str]] = []
    for cid, raw_emb in cluster_embeddings.items():
        cid_s = str(cid or "").strip()
        norm_e = l2_normalize_vector(raw_emb or [])
        if not cid_s or not norm_e:
            continue
        norm_clusters[cid_s] = norm_e
        for spk_name, centroid in spk_centroids:
            sim = cosine_similarity(norm_e, centroid)
            if sim >= eff_th:
                candidates.append((sim, cid_s, spk_name))

    # 第一輪：貪婪 1-to-1 主力配對
    candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
    assigned_clusters: set[str] = set()
    assigned_names: set[str] = set()
    matches: Dict[str, Tuple[str, float]] = {}
    for sim, cid_s, spk_name in candidates:
        if cid_s in assigned_clusters or spk_name in assigned_names:
            continue
        assigned_clusters.add(cid_s)
        assigned_names.add(spk_name)
        matches[cid_s] = (spk_name, round(sim, 4))

    # 第二輪：同主播碎片群集合併（Many-to-1）
    merged_cids: set[str] = set()
    if allow_many_to_one and assigned_names:
        for cid_s, norm_e in sorted(norm_clusters.items()):
            if cid_s in assigned_clusters:
                continue
            scored = sorted(
                ((cosine_similarity(norm_e, centroid), spk_name) for spk_name, centroid in spk_centroids),
                key=lambda x: (-x[0], x[1]),
            )
            if not scored:
                continue
            top_sim, top_name = scored[0]
            second_sim = scored[1][0] if len(scored) >= 2 else -1.0
            margin_ok = (len(scored) == 1) or ((top_sim - second_sim) >= eff_margin)
            if top_name in assigned_names and top_sim >= eff_th and margin_ok:
                assigned_clusters.add(cid_s)
                merged_cids.add(cid_s)
                matches[cid_s] = (top_name, round(top_sim, 4))

    return matches, merged_cids


def match_clusters_to_voiceprints(
    cluster_embeddings: Dict[str, Sequence[float]],
    voiceprint_store: Dict[str, Any],
    *,
    threshold: Optional[float] = None,
    merge_margin: float = 0.06,
    allow_many_to_one: bool = True,
) -> Dict[str, Tuple[str, float]]:
    """對外相容介面：回傳 `{speaker_id: (主播名, 相似度分數)}`（含第一輪 1-to-1 主力配對與第二輪同主播碎片合併）。"""
    matches, _merged = match_clusters_to_voiceprints_detailed(
        cluster_embeddings,
        voiceprint_store,
        threshold=threshold,
        merge_margin=merge_margin,
        allow_many_to_one=allow_many_to_one,
    )
    return matches


def rescue_unmatched_clusters_by_sentences(
    diarized_preview: Sequence[DiarizedSrtSegment],
    asr_segment_embeddings: Optional[Sequence[Optional[Sequence[float]]]],
    *,
    voiceprint_store: Optional[Dict[str, Any]],
    already_matched: Dict[str, Tuple[str, float]],
    threshold: Optional[float] = None,
    margin: float = 0.06,
    min_hits: int = 2,
) -> Dict[str, Tuple[str, float, int]]:
    """
    句級高分補認被唱歌／BGM 拉低整群平均分的未配對群集：
    - 僅考慮尚未配對的群集，與聲紋庫內尚未配對到任何群集的主播 U。
    - 若某未配對群集內有至少 `min_hits` 句同時滿足 `score(U) >= threshold`、U 為全庫最高分且領先第二高分 `>= margin`，
      且這些命中句的平均相似度 `>= threshold`，則貪婪補認該群集為 U。
    回傳 `{speaker_id: (主播名, 命中句均分, 命中句數)}`。
    """
    if not diarized_preview or not asr_segment_embeddings or not isinstance(voiceprint_store, dict):
        return {}
    spk_centroids = _collect_voiceprint_centroids(voiceprint_store)
    if not spk_centroids:
        return {}
    eff_th = (
        clamp_voiceprint_threshold(threshold)
        if threshold is not None
        else clamp_voiceprint_threshold(voiceprint_store.get("threshold"))
    )
    eff_margin = max(0.0, float(margin))
    eff_min_hits = max(2, int(min_hits))

    matched_cids = set(already_matched.keys())
    matched_names = {val[0] for val in already_matched.values() if isinstance(val, (tuple, list)) and val}
    unmatched_names = {nm for nm, _c in spk_centroids if nm not in matched_names}
    if not unmatched_names:
        return {}

    hits_by_pair: Dict[Tuple[str, str], List[float]] = {}
    for idx, seg in enumerate(diarized_preview):
        sid = str(seg.speaker_id or "").strip()
        if not sid or sid in matched_cids:
            continue
        raw_emb = asr_segment_embeddings[idx] if idx < len(asr_segment_embeddings) else None
        emb = l2_normalize_vector(raw_emb or []) if raw_emb is not None else []
        if not emb:
            continue
        scored = sorted(
            ((cosine_similarity(emb, cent), nm) for nm, cent in spk_centroids),
            key=lambda x: (-x[0], x[1]),
        )
        if not scored:
            continue
        top_sim, top_name = scored[0]
        second_sim = scored[1][0] if len(scored) >= 2 else -1.0
        margin_ok = (len(scored) == 1) or ((top_sim - second_sim) >= eff_margin)
        if top_name in unmatched_names and top_sim >= eff_th and margin_ok:
            hits_by_pair.setdefault((sid, top_name), []).append(top_sim)

    rescue_cands: List[Tuple[int, float, str, str]] = []
    for (sid, spk_name), scores in hits_by_pair.items():
        if len(scores) < eff_min_hits:
            continue
        avg_sim = sum(scores) / float(len(scores))
        if avg_sim >= eff_th:
            rescue_cands.append((len(scores), avg_sim, sid, spk_name))

    rescue_cands.sort(key=lambda x: (-x[0], -x[1], x[2], x[3]))
    used_cids: set[str] = set()
    used_names: set[str] = set()
    rescued: Dict[str, Tuple[str, float, int]] = {}
    for hit_cnt, avg_sim, sid, spk_name in rescue_cands:
        if sid in used_cids or spk_name in used_names:
            continue
        used_cids.add(sid)
        used_names.add(spk_name)
        rescued[sid] = (spk_name, round(avg_sim, 4), hit_cnt)
    return rescued


def identify_audio_against_voiceprints(
    media_path: Path,
    voiceprint_store: Dict[str, Any],
    *,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
    threshold: Optional[float] = None,
    cancel_event: Optional[threading.Event] = None,
    project_root: Optional[Path] = None,
) -> List[Tuple[str, float, bool]]:
    """單檔試比對函式：抽取指定音段聲紋並回傳排序後的 `(主播名, 相似度分數, 是否達標)` 清單。"""
    emb = extract_voiceprint_embedding(
        Path(media_path),
        start_sec=start_sec,
        end_sec=end_sec,
        cancel_event=cancel_event,
        project_root=project_root,
    )
    return score_embedding_against_voiceprints(emb, voiceprint_store, threshold=threshold)


def resolve_diarization_speaker_names(
    diarized_preview: Sequence[DiarizedSrtSegment],
    cluster_embeddings: Optional[Dict[str, Sequence[float]]],
    *,
    voiceprint_store: Optional[Dict[str, Any]] = None,
    asr_segment_embeddings: Optional[Sequence[Optional[Sequence[float]]]] = None,
    threshold: Optional[float] = None,
    allow_ai_inference: bool = False,
    ai_infer_fn: Optional[Callable[[Sequence[DiarizedSrtSegment]], Dict[str, str]]] = None,
    log: Optional[Callable[[str], None]] = None,
) -> Tuple[Dict[str, str], Dict[str, Tuple[str, float]]]:
    """
    分頁 3 講者名稱決定優先序：
    1. 聲紋庫第一輪 1-to-1 主力配對＋第二輪同主播碎片群集歸併（Many-to-1）
    2. 句級高分補認（針對被唱歌／BGM 拉低整群平均分之未配對群集，須 >=2 句高分明確命中同一未配對主播）
    3. AI 自我介紹推斷（僅針對仍未配對到的剩餘群集，且僅在允許 AI 時執行）
    4. 預設語系標籤（未出現在回傳對應表者由 assign_speakers_to_segments 填入 講者1/講者2）
    """
    final_names: Dict[str, str] = {}
    vp_matches: Dict[str, Tuple[str, float]] = {}

    if cluster_embeddings and voiceprint_store:
        eff_th = (
            clamp_voiceprint_threshold(threshold)
            if threshold is not None
            else clamp_voiceprint_threshold(voiceprint_store.get("threshold"))
        )
        vp_matches, merged_cids = match_clusters_to_voiceprints_detailed(
            cluster_embeddings,
            voiceprint_store,
            threshold=eff_th,
        )
        # 依首次出現順序建立預設編號供日誌可讀呈現（如 講者1 → 灰妲（相似度 0.85））
        seen_order: Dict[str, str] = {}
        for seg in diarized_preview:
            sid = str(seg.speaker_id or "").strip()
            if sid and sid not in seen_order:
                seen_order[sid] = seg.speaker or format_default_speaker_label(sid)

        for sid, (spk_name, sim) in vp_matches.items():
            final_names[sid] = spk_name
            if log:
                orig_lbl = seen_order.get(sid) or format_default_speaker_label(sid)
                if sid in merged_cids:
                    log(t("voiceprint.log_merged", orig=orig_lbl, name=spk_name, score=f"{sim:.2f}"))
                else:
                    log(t("voiceprint.log_match", orig=orig_lbl, name=spk_name, score=f"{sim:.2f}"))

        # 句級高分補認（挽救被唱歌／BGM 拉低整群平均分的未配對群集）
        if asr_segment_embeddings:
            rescued = rescue_unmatched_clusters_by_sentences(
                diarized_preview,
                asr_segment_embeddings,
                voiceprint_store=voiceprint_store,
                already_matched=vp_matches,
                threshold=eff_th,
            )
            for sid, (spk_name, avg_sim, hit_cnt) in rescued.items():
                vp_matches[sid] = (spk_name, avg_sim)
                final_names[sid] = spk_name
                if log:
                    orig_lbl = seen_order.get(sid) or format_default_speaker_label(sid)
                    log(
                        t(
                            "voiceprint.log_sentence_rescue",
                            orig=orig_lbl,
                            name=spk_name,
                            hits=hit_cnt,
                            score=f"{avg_sim:.2f}",
                        )
                    )
            # 若剛透過句級補認認出新主播，再做一次碎片歸併檢查其餘未配對群集
            if rescued:
                spk_centroids = _collect_voiceprint_centroids(voiceprint_store)
                rescued_names = {v[0] for v in rescued.values()}
                for sid_s, raw_emb in sorted(cluster_embeddings.items()):
                    sid_c = str(sid_s or "").strip()
                    if not sid_c or sid_c in vp_matches:
                        continue
                    norm_e = l2_normalize_vector(raw_emb or [])
                    if not norm_e:
                        continue
                    scored = sorted(
                        ((cosine_similarity(norm_e, cent), nm) for nm, cent in spk_centroids),
                        key=lambda x: (-x[0], x[1]),
                    )
                    if not scored:
                        continue
                    top_sim, top_name = scored[0]
                    second_sim = scored[1][0] if len(scored) >= 2 else -1.0
                    margin_ok = (len(scored) == 1) or ((top_sim - second_sim) >= 0.06)
                    if top_name in rescued_names and top_sim >= eff_th and margin_ok:
                        vp_matches[sid_c] = (top_name, round(top_sim, 4))
                        final_names[sid_c] = top_name
                        if log:
                            orig_lbl = seen_order.get(sid_c) or format_default_speaker_label(sid_c)
                            log(t("voiceprint.log_merged", orig=orig_lbl, name=top_name, score=f"{top_sim:.2f}"))

        # 針對最終仍未配對之群集輸出精準診斷原因（嚴格區分低於門檻 vs 分數過近保守保留）
        if log:
            for sid, emb in cluster_embeddings.items():
                sid_s = str(sid or "").strip()
                if not sid_s or sid_s in vp_matches:
                    continue
                ranked = score_embedding_against_voiceprints(emb, voiceprint_store, threshold=eff_th)
                if ranked:
                    top_name, top_score, passed = ranked[0]
                    orig_lbl = seen_order.get(sid_s) or format_default_speaker_label(sid_s)
                    if not passed or top_score < eff_th:
                        log(
                            t(
                                "voiceprint.log_unmatched_hint",
                                orig=orig_lbl,
                                name=top_name,
                                score=f"{top_score:.2f}",
                                threshold=f"{eff_th:.2f}",
                            )
                        )
                    elif len(ranked) >= 2:
                        sec_name, sec_score, _ = ranked[1]
                        log(
                            t(
                                "voiceprint.log_unmatched_ambiguous",
                                orig=orig_lbl,
                                name=top_name,
                                score=f"{top_score:.2f}",
                                second_name=sec_name,
                                second_score=f"{sec_score:.2f}",
                            )
                        )

    if allow_ai_inference and ai_infer_fn is not None:
        unmatched_segs = [
            seg for seg in diarized_preview
            if str(seg.speaker_id or "").strip() and str(seg.speaker_id or "").strip() not in final_names
        ]
        if unmatched_segs:
            ai_names = ai_infer_fn(unmatched_segs) or {}
            claimed_lower = {v.strip().lower() for v in final_names.values() if v.strip()}
            for sid, name in ai_names.items():
                sid_s = str(sid or "").strip()
                name_s = str(name or "").strip()
                if not sid_s or not name_s or sid_s in final_names:
                    continue
                if name_s.lower() in claimed_lower:
                    continue
                final_names[sid_s] = name_s
                claimed_lower.add(name_s.lower())

    return final_names, vp_matches


def rescore_segments_with_voiceprints(
    diarized_segments: Sequence[DiarizedSrtSegment],
    asr_segment_embeddings: Optional[Sequence[Optional[Sequence[float]]]],
    *,
    voiceprint_store: Optional[Dict[str, Any]],
    matched_voiceprints: Optional[Dict[str, Tuple[str, float]]] = None,
    cluster_embeddings: Optional[Dict[str, Sequence[float]]] = None,
    threshold: Optional[float] = None,
    margin: float = 0.08,
    log: Optional[Callable[[str], None]] = None,
) -> Tuple[List[DiarizedSrtSegment], int, Dict[str, Dict[str, Any]]]:
    """
    純 Python 確定性「逐句聲紋複檢」演算法：
    - 規則 A（已配對已知主播之間互校）：當本場已配對出 ≥ 2 位已知主播集合 K，針對歸在 A∈K 的有效句向量，
      若另一位已知主播 B∈K 滿足 score(B) >= max(0.45, threshold - 0.14) 且 score(B) - score(A) >= 0.08，
      改歸屬為 B。若僅配對出 1 位已知主播且聲紋庫共有 ≥ 2 位，則採嚴格門檻 score(B) >= threshold 才切換。
    - 規則 B（未配對異常群集回收）：針對歸於未配對講者（如講者3）的句子，僅當某已知主播 B∈K
      嚴格達標 score(B) >= threshold 且領先第二高分（含其他已知主播與該未配對群集自身質心）>= 0.08 時，
      才拉回 B，絕不將真正的新來賓硬貼成已知主播。
    回傳 `(updated_segments, corrected_count, per_speaker_stats)`。
    """
    segments_list = list(diarized_segments or [])

    def _build_stats(segs: Sequence[DiarizedSrtSegment], corr: int) -> Dict[str, Dict[str, Any]]:
        stats: Dict[str, Dict[str, Any]] = {}
        for s in segs:
            key = str(s.speaker or "").strip() or str(s.speaker_id or "").strip() or "unknown"
            entry = stats.setdefault(key, {"count": 0, "duration_sec": 0.0})
            entry["count"] += 1
            entry["duration_sec"] = round(entry["duration_sec"] + max(0.0, float(s.end_sec) - float(s.start_sec)), 2)
        return stats

    if not segments_list or not asr_segment_embeddings or not isinstance(voiceprint_store, dict):
        return segments_list, 0, _build_stats(segments_list, 0)

    eff_th = (
        clamp_voiceprint_threshold(threshold)
        if threshold is not None
        else clamp_voiceprint_threshold(voiceprint_store.get("threshold"))
    )
    eff_margin = max(0.0, float(margin))

    vp_centroids: Dict[str, List[float]] = {}
    for spk in voiceprint_store.get("speakers") or []:
        if not isinstance(spk, dict):
            continue
        name = str(spk.get("name") or "").strip()
        if not name:
            continue
        centroid = spk.get("centroid") or []
        if not centroid and isinstance(spk.get("samples"), list):
            centroid = compute_centroid_embedding(
                [s.get("embedding") or [] for s in spk["samples"] if isinstance(s, dict)]
            )
        norm_c = l2_normalize_vector(centroid)
        if norm_c:
            vp_centroids[name] = norm_c

    if not vp_centroids:
        return segments_list, 0, _build_stats(segments_list, 0)

    known_name_to_sid: Dict[str, str] = {}
    for sid, val in (matched_voiceprints or {}).items():
        if isinstance(val, (tuple, list)) and len(val) >= 1:
            nm = str(val[0] or "").strip()
        else:
            nm = str(val or "").strip()
        if nm in vp_centroids:
            known_name_to_sid[nm] = str(sid or "").strip()

    known_names = set(known_name_to_sid.keys())
    if not known_names:
        return segments_list, 0, _build_stats(segments_list, 0)

    norm_cluster_embs: Dict[str, List[float]] = {}
    for cid, raw_ce in (cluster_embeddings or {}).items():
        nc = l2_normalize_vector(raw_ce or [])
        if nc:
            norm_cluster_embs[str(cid or "").strip()] = nc

    rule_a_floor = max(0.45, round(eff_th - 0.14, 4))
    updated: List[DiarizedSrtSegment] = []
    corrected_count = 0

    for idx, seg in enumerate(segments_list):
        raw_emb = asr_segment_embeddings[idx] if idx < len(asr_segment_embeddings) else None
        emb = l2_normalize_vector(raw_emb or []) if raw_emb is not None else []
        if not emb:
            updated.append(seg)
            continue

        cur_name = str(seg.speaker or "").strip()
        cur_sid = str(seg.speaker_id or "").strip()
        new_name = cur_name
        new_sid = cur_sid

        if cur_name in known_names:
            # 規則 A：已配對已知主播之間互校
            if len(known_names) >= 2:
                scores_k = {nm: cosine_similarity(emb, vp_centroids[nm]) for nm in known_names}
                best_b, best_score = max(scores_k.items(), key=lambda kv: (kv[1], kv[0]))
                cur_score = scores_k[cur_name]
                if best_b != cur_name and best_score >= rule_a_floor and (best_score - cur_score) >= eff_margin:
                    new_name = best_b
                    new_sid = known_name_to_sid.get(best_b, cur_sid)
            elif len(vp_centroids) >= 2:
                # 僅配對出 1 位已知主播時保守評估聲紋庫內其他已知主播（須嚴格 >= threshold 且領先 >= margin）
                scores_all = {nm: cosine_similarity(emb, cent) for nm, cent in vp_centroids.items()}
                best_b, best_score = max(scores_all.items(), key=lambda kv: (kv[1], kv[0]))
                cur_score = scores_all[cur_name]
                if best_b != cur_name and best_score >= eff_th and (best_score - cur_score) >= eff_margin:
                    new_name = best_b
                    new_sid = known_name_to_sid.get(best_b, cur_sid)
        else:
            # 規則 B：未配對異常群集回收（須嚴格 >= threshold 且領先第二高分（含其他已知主播與自身群集質心）>= margin）
            scores_k = {nm: cosine_similarity(emb, vp_centroids[nm]) for nm in known_names}
            best_b, best_score = max(scores_k.items(), key=lambda kv: (kv[1], kv[0]))
            if best_score >= eff_th:
                competitor_scores: List[float] = [
                    cosine_similarity(emb, cent)
                    for nm, cent in vp_centroids.items()
                    if nm != best_b
                ]
                self_cluster_emb = norm_cluster_embs.get(cur_sid)
                if self_cluster_emb is not None:
                    # 若未配對群集質心本身就高度等同於 best_b（誤設過多講者導致同一主播被拆群），不將自身重複群集當成他者競爭
                    cluster_sim_to_b = cosine_similarity(self_cluster_emb, vp_centroids[best_b])
                    if cluster_sim_to_b < eff_th:
                        competitor_scores.append(cosine_similarity(emb, self_cluster_emb))
                second_best = max(competitor_scores) if competitor_scores else -1.0
                if (best_score - second_best) >= eff_margin:
                    new_name = best_b
                    new_sid = known_name_to_sid.get(best_b, cur_sid)

        if new_name != cur_name:
            corrected_count += 1
            updated.append(
                DiarizedSrtSegment(
                    start_sec=seg.start_sec,
                    end_sec=seg.end_sec,
                    text=seg.text,
                    speaker=new_name,
                    speaker_id=new_sid,
                )
            )
        else:
            updated.append(seg)

    if log:
        if corrected_count > 0:
            log(t("voiceprint.log_rescore_corrected", count=corrected_count))
        else:
            log(t("voiceprint.log_rescore_clean"))
    return updated, corrected_count, _build_stats(updated, corrected_count)


def apply_aligned_speakers(
    srt_segments: Sequence[Any],
    reference_diarized: Sequence[DiarizedSrtSegment],
) -> List[DiarizedSrtSegment]:
    """將已完成逐句聲紋複檢的講者歸屬直接套用至同句數之校對／翻譯字幕片段。"""
    out: List[DiarizedSrtSegment] = []
    for seg, ref in zip(srt_segments, reference_diarized):
        s_v, e_v, txt = _get_seg_fields(seg)
        out.append(
            DiarizedSrtSegment(
                start_sec=s_v,
                end_sec=e_v,
                text=txt,
                speaker=ref.speaker,
                speaker_id=ref.speaker_id,
            )
        )
    return out


def format_default_speaker_label(speaker_id: str, *, order_index: Optional[int] = None) -> str:
    """依目前語系將 `speaker_0` 格式化為 `講者1` / `Speaker 1` / `話者1` / `화자1`。"""
    raw = str(speaker_id or "").strip()
    if order_index is not None and order_index >= 1:
        return t("tab3.speaker_label", num=int(order_index))
    m = _SPEAKER_ID_RE.match(raw)
    if m:
        return t("tab3.speaker_label", num=int(m.group(1)) + 1)
    if raw:
        return raw
    return t("tab3.speaker_label", num=1)


def _get_seg_fields(seg: Any) -> Tuple[float, float, str]:
    if isinstance(seg, dict):
        s = float(seg.get("start_sec", seg.get("start", 0.0)))
        e = float(seg.get("end_sec", seg.get("end", s)))
        txt = str(seg.get("text", "") or "")
        return s, e, txt
    s = float(getattr(seg, "start_sec", getattr(seg, "start", 0.0)))
    e = float(getattr(seg, "end_sec", getattr(seg, "end", s)))
    txt = str(getattr(seg, "text", "") or "")
    return s, e, txt


def _get_diar_fields(dseg: Any) -> Tuple[float, float, str]:
    if isinstance(dseg, dict):
        s = float(dseg.get("start", dseg.get("start_sec", 0.0)))
        e = float(dseg.get("end", dseg.get("end_sec", s)))
        spk = str(dseg.get("speaker", "") or "").strip()
        return s, e, spk
    s = float(getattr(dseg, "start", getattr(dseg, "start_sec", 0.0)))
    e = float(getattr(dseg, "end", getattr(dseg, "end_sec", s)))
    spk = str(getattr(dseg, "speaker", "") or "").strip()
    return s, e, spk


def assign_speakers_to_segments(
    srt_segments: Sequence[Any],
    diar_segments: Sequence[Any],
    speaker_names: Optional[Dict[str, str]] = None,
    *,
    max_nearest_gap_sec: float = 1.5,
) -> List[DiarizedSrtSegment]:
    """
    確定性時間軸對齊演算法：
    1. 計算每句 SRT 與各語者區間的總時間重疊長度，取最大重疊講者。
    2. 若完全無重疊，則尋找時間距離最近（預設 1.5 秒內）的講者。
    3. 套用 `speaker_names` 真名對應表（若有），否則依目前語系格式化為 `講者1`、`講者2` 等。
    """
    parsed_diar: List[Tuple[float, float, str]] = []
    for ds in diar_segments or []:
        ds_s, ds_e, ds_spk = _get_diar_fields(ds)
        if ds_spk and ds_e >= ds_s:
            parsed_diar.append((ds_s, ds_e, ds_spk))

    name_map: Dict[str, str] = {}
    if isinstance(speaker_names, dict):
        for k, v in speaker_names.items():
            ks = str(k or "").strip()
            vs = str(v or "").strip()
            if ks and vs:
                name_map[ks] = vs

    # 依首次出現順序指派穩定編號（避免 speaker_2 先出現卻跳號）
    order_map: Dict[str, int] = {}

    def _resolve_display(raw_spk: str) -> str:
        if not raw_spk:
            return ""
        m = _SPEAKER_ID_RE.match(raw_spk)
        if m and raw_spk not in order_map:
            order_map[raw_spk] = len(order_map) + 1
        if raw_spk in name_map:
            return name_map[raw_spk]
        if m:
            return format_default_speaker_label(raw_spk, order_index=order_map[raw_spk])
        return raw_spk

    results: List[DiarizedSrtSegment] = []
    for seg in srt_segments or []:
        seg_s, seg_e, seg_txt = _get_seg_fields(seg)
        if seg_e < seg_s:
            seg_e = seg_s

        best_spk = ""
        if parsed_diar:
            overlaps: Dict[str, float] = {}
            for ds_s, ds_e, ds_spk in parsed_diar:
                ov = min(seg_e, ds_e) - max(seg_s, ds_s)
                if ov > 0.0:
                    overlaps[ds_spk] = overlaps.get(ds_spk, 0.0) + ov

            if overlaps:
                best_spk = max(overlaps.items(), key=lambda kv: kv[1])[0]
            else:
                best_gap = float(max_nearest_gap_sec) + 1e-9
                for ds_s, ds_e, ds_spk in parsed_diar:
                    if ds_e < seg_s:
                        gap = seg_s - ds_e
                    elif ds_s > seg_e:
                        gap = ds_s - seg_e
                    else:
                        gap = 0.0
                    if gap < best_gap:
                        best_gap = gap
                        best_spk = ds_spk

        disp_name = _resolve_display(best_spk)
        results.append(
            DiarizedSrtSegment(
                start_sec=seg_s,
                end_sec=seg_e,
                text=seg_txt,
                speaker=disp_name,
                speaker_id=best_spk,
            )
        )
    return results


def infer_speaker_names_with_llm(
    diarized_segments: Sequence[DiarizedSrtSegment],
    *,
    provider: str = "gemini",
    model_name: str = "gemini-3.5-flash-lite",
    api_key: str = "",
    base_url: str = "",
    local_only: bool = False,
    log: Optional[Callable[[str], None]] = None,
) -> Dict[str, str]:
    """
    選配 AI 輔助推斷講者真名：
    - 抽取每位講者的自我介紹或前幾句代表台詞，請既有 LLM 輕量推斷 `{speaker_0: "真名"}`。
    - 若無法確定則留空，絕不胡亂編造名字；失敗或受僅本機模式阻擋時靜默回傳空字典。
    """
    by_spk: Dict[str, List[str]] = {}
    for seg in diarized_segments:
        sid = str(getattr(seg, "speaker_id", "") or "").strip()
        txt = str(getattr(seg, "text", "") or "").strip()
        if not sid or not txt:
            continue
        by_spk.setdefault(sid, []).append(txt)

    if not by_spk:
        return {}

    sample_blocks: List[str] = []
    for sid, lines in by_spk.items():
        intro_hits = [ln for ln in lines if any(cue in ln.lower() for cue in _SELF_INTRO_CUES)]
        chosen: List[str] = []
        for ln in intro_hits[:4] + lines[:6]:
            if ln not in chosen:
                chosen.append(ln)
            if len(chosen) >= 6:
                break
        joined = " / ".join(c[:100] for c in chosen)
        sample_blocks.append(f"- {sid}: {joined}")

    sys_prompt = (
        "你是字幕講者名稱推斷助手。以下為多位講者（speaker_0, speaker_1, ...）在影片中的部分代表台詞。"
        "只有在台詞中明確出現自我介紹（例如「我是〇〇」「大家好我是〇〇」）或對方明確直呼姓名且可高度確定時，"
        "才填入該講者的真實名稱；若無法確定，請直接省略該鍵或回傳空字串，嚴禁臆測或編造任何名字。"
        '請嚴格只回傳 JSON 物件，例如 {"speaker_0": "幼妲", "speaker_1": "若可"}（若皆無法確定請回傳 {}）。'
    )
    user_prompt = "【各講者代表台詞】\n" + "\n".join(sample_blocks)

    try:
        import llm_client

        prov = (provider or llm_client.LLM_PROVIDER_GEMINI).strip().lower()
        is_openai = prov in (llm_client.LLM_PROVIDER_OPENAI, "openai", "openai_compat", "ollama")
        if is_openai:
            eff_url = base_url or llm_client.DEFAULT_OPENAI_BASE_URL
            llm_client.assert_local_only_allowed(
                llm_client.LLM_PROVIDER_OPENAI,
                base_url=eff_url,
                model_name=model_name,
                local_only_override=True if local_only else None,
            )
            raw_reply = llm_client._call_openai_compat_chat(
                base_url=eff_url,
                api_key=api_key,
                model_name=model_name,
                system_prompt=sys_prompt,
                user_prompt=user_prompt,
                timeout_sec=25,
            )
        else:
            if not (api_key or "").strip():
                return {}
            llm_client.assert_local_only_allowed(
                llm_client.LLM_PROVIDER_GEMINI,
                model_name=model_name or "gemini-3.5-flash-lite",
                local_only_override=True if local_only else None,
            )
            from google import genai  # type: ignore

            client = llm_client._build_genai_client_with_timeout(genai, api_key.strip(), 25.0)

            def _call_gem() -> str:
                r = client.models.generate_content(
                    model=model_name or "gemini-3.5-flash-lite",
                    contents=f"{sys_prompt}\n\n{user_prompt}",
                )
                return str(getattr(r, "text", "") or "")

            raw_reply = llm_client._run_with_daemon_timeout(_call_gem, 25.0, "講者名稱推斷逾時")

        m = re.search(r"\{[\s\S]*\}", raw_reply or "")
        if not m:
            return {}
        parsed = json.loads(m.group(0))
        if not isinstance(parsed, dict):
            return {}
        out: Dict[str, str] = {}
        generic_reject = {"講者", "講者1", "講者2", "speaker", "speaker 1", "speaker 2", "unknown", "未知", "不明"}
        for sid in by_spk:
            val = str(parsed.get(sid, "") or "").strip()
            if not val or len(val) > 32:
                continue
            if val.lower() in generic_reject or _SPEAKER_ID_RE.match(val):
                continue
            out[sid] = val
        if out and log:
            pairs_txt = "、".join(f"{k}→{v}" for k, v in out.items())
            log(t("diar.log_inferred_names", pairs=pairs_txt))
        return out
    except Exception:
        return {}


def apply_speaker_names(
    diarized_segments: Sequence[DiarizedSrtSegment],
    speaker_names: Dict[str, str],
) -> List[DiarizedSrtSegment]:
    """將推斷出的真名對應表套用回已對齊的片段清單。"""
    if not speaker_names:
        return list(diarized_segments)
    out: List[DiarizedSrtSegment] = []
    for seg in diarized_segments:
        sid = str(seg.speaker_id or "").strip()
        new_name = str(speaker_names.get(sid, "") or "").strip() or seg.speaker
        out.append(
            DiarizedSrtSegment(
                start_sec=seg.start_sec,
                end_sec=seg.end_sec,
                text=seg.text,
                speaker=new_name,
                speaker_id=sid,
            )
        )
    return out


def sanitize_speaker_filename_tag(label: str, *, fallback: str = "speaker") -> str:
    """安全清洗講者名稱作為檔名尾碼（移除非法字元、控制字元與首尾空白點號）。"""
    s = _UNSAFE_FILENAME_RE.sub("_", str(label or "").strip())
    s = re.sub(r"\s+", " ", s).strip(" ._-")
    if not s:
        s = fallback
    return s[:40]


def format_merged_speaker_text(speaker: str, text: str) -> str:
    """為合併模式字幕句加上 `[講者] ` 前綴（避免重複加前綴）。"""
    clean_txt = str(text or "").strip()
    clean_spk = str(speaker or "").strip()
    if not clean_txt or not clean_spk:
        return clean_txt
    prefix = f"[{clean_spk}] "
    if clean_txt.startswith(prefix):
        return clean_txt
    return f"{prefix}{clean_txt}"


def write_diarized_srt_outputs(
    segments: Sequence[DiarizedSrtSegment],
    base_out_path: Path,
    *,
    output_mode: str = DIAR_OUTPUT_MERGED,
    to_traditional: bool = True,
    target_script: str = "",
) -> List[Path]:
    """
    輸出語者分離後的 SRT 字幕（均遵循不覆蓋唯一檔名規則）：
    - `merged`：單檔輸出，每句前加 `[講者] ` 前綴。
    - `split`：為每位講者各輸出一份獨立 `.srt`（檔名附 `_[講者]` 尾碼）。
    - `both`：同時輸出合併檔與各講者獨立分軌 `.srt`。
    """
    from whisper_engine import SrtSegment, make_unique_srt_path, write_segments_to_srt

    mode = str(output_mode or DIAR_OUTPUT_MERGED).strip().lower()
    if mode not in VALID_DIAR_OUTPUT_MODES:
        mode = DIAR_OUTPUT_MERGED

    written: List[Path] = []
    base_p = Path(base_out_path)
    suffix = base_p.suffix or ".srt"

    if mode in (DIAR_OUTPUT_MERGED, DIAR_OUTPUT_BOTH):
        merged_segs: List[SrtSegment] = []
        for seg in segments:
            txt = format_merged_speaker_text(seg.speaker, seg.text)
            if txt:
                merged_segs.append(SrtSegment(seg.start_sec, seg.end_sec, txt))
        merged_out = make_unique_srt_path(base_p)
        write_segments_to_srt(
            merged_segs,
            merged_out,
            to_traditional=to_traditional,
            target_script=target_script,
        )
        written.append(merged_out)

    if mode in (DIAR_OUTPUT_SPLIT, DIAR_OUTPUT_BOTH):
        grouped: Dict[str, List[SrtSegment]] = {}
        order: List[str] = []
        for seg in segments:
            spk = str(seg.speaker or "").strip() or format_default_speaker_label(seg.speaker_id)
            txt = str(seg.text or "").strip()
            if not txt:
                continue
            if spk not in grouped:
                grouped[spk] = []
                order.append(spk)
            grouped[spk].append(SrtSegment(seg.start_sec, seg.end_sec, txt))

        for spk in order:
            safe_tag = sanitize_speaker_filename_tag(spk)
            track_base = base_p.with_name(f"{base_p.stem}_[{safe_tag}]{suffix}")
            track_out = make_unique_srt_path(track_base)
            write_segments_to_srt(
                grouped[spk],
                track_out,
                to_traditional=to_traditional,
                target_script=target_script,
            )
            written.append(track_out)

    return written
