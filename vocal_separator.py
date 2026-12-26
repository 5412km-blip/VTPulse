"""vocal_separator.py - 人聲與背景音軌分離核心引擎（隔離 venv + BS-RoFormer / Mel-Band-RoFormer / MDX / HTDemucs）

融合多套開源音軌分離生態（nomadkaraoke/python-audio-separator、pymss 工作流串接、
ZFTurbo MSST / MSST-GUI 精選預設與雙模型集成、adefossez/demucs 多軌分離）：
- 引擎完全隔離於 `bin/audio_separator/.venv`（Python 3.11 + CUDA/CPU 自動適配），不污染主程式 `.venv`。
- 支援影片直入（自動透過 FFmpeg 抽取無損音軌）、純人聲／純伴奏輸出、二階段去混響串接、
  BS-RoFormer + Mel-Band-RoFormer 雙模型集成、原畫面無損回封影片，以及人聲／背景獨立 dB 混音匯出。
- 完全遵循全域「🔒 僅本機模式」：離線狀態下若模型未快取於本機，立即阻擋連網下載。
"""

from __future__ import annotations

import json
from i18n import t, tr_log
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from bot import get_ffmpeg_bin

PROJECT_ROOT = Path(__file__).resolve().parent
SEP_BASE_DIR = PROJECT_ROOT / "bin" / "audio_separator"
SEP_VENV_DIR = SEP_BASE_DIR / ".venv"
SEP_MODELS_DIR = SEP_BASE_DIR / "models"

_SENSITIVE_ENV_NAMES = {
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY", "CLIPPER_OPENAI_API_KEY",
    "COHERE_API_KEY", "ANTHROPIC_API_KEY", "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN",
    "HUGGINGFACEHUB_API_TOKEN",
}


def _is_local_only_privacy_enabled() -> bool:
    """回傳行程級「🔒 僅本機模式」是否啟用。"""
    return os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"


def _terminate_process_tree(proc: subprocess.Popen[Any], wait_sec: float = 3.0) -> None:
    """優雅終止子行程；逾時未結束時以 taskkill /F /T（Windows）與 kill() 補刀，避免孤兒行程殘留。"""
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


def _sanitized_subprocess_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """分離引擎與安裝子程序不繼承主程式的 API／模型存取金鑰；強制注入 UTF-8，僅本機模式時注入離線旗標。"""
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
        env["HF_DATASETS_OFFLINE"] = "1"
    if extra:
        env.update(extra)
    return env
SEP_WORKER_PATH = SEP_BASE_DIR / "sep_worker.py"

AUDIO_EXTS = {".wav", ".mp3", ".flac", ".m4a", ".mka", ".aac", ".ogg", ".opus", ".wma"}
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".flv", ".ts", ".m4v"}
SUPPORTED_MEDIA_EXTS = AUDIO_EXTS | VIDEO_EXTS

DEVERB_MODEL_FILENAME = "dereverb_mel_band_roformer_anvuew_sdr_19.1729.ckpt"
ENSEMBLE_PRIMARY_MODEL = "model_bs_roformer_ep_317_sdr_12.9755.ckpt"
ENSEMBLE_SECONDARY_MODEL = "vocals_mel_band_roformer.ckpt"


@dataclass(frozen=True)
class SepModelPreset:
    key: str
    label: str
    model_filename: str
    arch: str
    stems_desc: str
    usage_hint: str
    is_multi_stem: bool = False
    is_ensemble: bool = False


# 精選場景預設（借鏡 MSST-GUI / pymss-studio 分類思維，針對 VTuber 歌回與雜談剪輯最佳化）
MODEL_PRESETS: List[SepModelPreset] = [
    SepModelPreset(
        key="bs_roformer_1297",
        label="🎤 人聲 / 伴奏（最高品質・BS-RoFormer 12.97 SDR）",
        model_filename="model_bs_roformer_ep_317_sdr_12.9755.ckpt",
        arch="BS-RoFormer (MSST / UVR)",
        stems_desc="2 軌：Vocals + Instrumental",
        usage_hint="歌回拆純人聲與伴奏首選，人聲與樂器分離度極高，幾乎無殘留。",
    ),
    SepModelPreset(
        key="mel_band_roformer_vocals",
        label="🎵 人聲 / 伴奏（極致柔美人聲・Mel-Band-RoFormer）",
        model_filename="vocals_mel_band_roformer.ckpt",
        arch="Mel-Band-RoFormer (MSST / UVR)",
        stems_desc="2 軌：Vocals + Instrumental",
        usage_hint="特別適合女聲與 VTuber 高音歌回，高頻自然不刺耳、無金屬感。",
    ),
    SepModelPreset(
        key="ensemble_roformer",
        label="🏆 雙模型集成極致純淨（BS-RoFormer + Mel-Band 融合）",
        model_filename=ENSEMBLE_PRIMARY_MODEL,
        arch="MSST Ensemble（雙模型平均融合）",
        stems_desc="2 軌：Vocals + Instrumental（雙模型融合）",
        usage_hint="同時跑兩套頂尖 RoFormer 並做波形融合（源自 MSST-GUI），純淨度最高、耗時約 2 倍。",
        is_ensemble=True,
    ),
    SepModelPreset(
        key="mdx_kim_vocal_2",
        label="⚡ 人聲 / 伴奏（快速輕量・MDX-Net Kim Vocal 2）",
        model_filename="Kim_Vocal_2.onnx",
        arch="MDX-Net (ONNX)",
        stems_desc="2 軌：Vocals + Instrumental",
        usage_hint="輕量高速，無獨立顯卡或需要大量長影片快速拆軌時推薦。",
    ),
    SepModelPreset(
        key="mel_band_denoise",
        label="🎙️ 直播雜談去雜音 / 降噪（Mel-Band Denoise）",
        model_filename="denoise_mel_band_roformer_aufr33_sdr_27.9959.ckpt",
        arch="Mel-Band-RoFormer Denoise",
        stems_desc="2 軌：Dry（乾淨訊號）+ Noise（雜音）",
        usage_hint="去除底噪、電流聲、環境雜音與輕微背景干擾，提升雜談清晰度。",
    ),
    SepModelPreset(
        key="mel_band_karaoke",
        label="🎶 卡拉 OK 去合聲（主唱 / 和聲分離）",
        model_filename="mel_band_roformer_karaoke_aufr33_viperx_sdr_10.1956.ckpt",
        arch="Mel-Band-RoFormer Karaoke",
        stems_desc="2 軌：Vocals（純主唱）+ Instrumental（含和聲）",
        usage_hint="把主唱與背景和聲／墊音拆開，適合做清唱精華或卡拉 OK 伴奏。",
    ),
    SepModelPreset(
        key="mel_band_deverb",
        label="🏛️ 去除混響 / 房間回音（De-Reverb）",
        model_filename=DEVERB_MODEL_FILENAME,
        arch="Mel-Band-RoFormer De-Reverb",
        stems_desc="2 軌：Noreverb（乾聲）+ Reverb（殘響）",
        usage_hint="消除歌回過度回音或空間殘響，讓歌聲與口白更貼耳乾淨。",
    ),
    SepModelPreset(
        key="htdemucs_ft",
        label="🎸 四軌樂器全分離（人聲 / 鼓 / 貝斯 / 其他・HTDemucs）",
        model_filename="htdemucs_ft.yaml",
        arch="Demucs v4 (adefossez/demucs)",
        stems_desc="4 軌：Vocals / Drums / Bass / Other",
        usage_hint="需要單獨抓出鼓聲、貝斯或其他配樂進行二創混音時使用。",
        is_multi_stem=True,
    ),
    SepModelPreset(
        key="htdemucs_6s",
        label="🎹 六軌樂器全分離（含吉他與鋼琴・HTDemucs 6s）",
        model_filename="htdemucs_6s.yaml",
        arch="Demucs v4 6-Stem (adefossez/demucs)",
        stems_desc="6 軌：Vocals / Drums / Bass / Guitar / Piano / Other",
        usage_hint="進階六軌分離，可額外拆出鋼琴伴奏與吉他聲部。",
        is_multi_stem=True,
    ),
]

PRESET_BY_KEY: Dict[str, SepModelPreset] = {p.key: p for p in MODEL_PRESETS}
PRESET_BY_LABEL: Dict[str, SepModelPreset] = {p.label: p for p in MODEL_PRESETS}


@dataclass
class SeparationJob:
    input_path: Path
    output_dir: Path
    preset_key: str = "bs_roformer_1297"
    custom_model_filename: str = ""
    output_format: str = "WAV"          # WAV / FLAC / MP3
    stem_mode: str = "both"             # both / vocals / instrumental
    use_autocast: bool = True           # GPU FP16 混合精度加速
    chain_deverb: bool = False          # 二階段串接去混響（源自 pymss 工作流）
    remux_video_vocals: bool = False    # 若輸入為影片，額外無損回封「原畫面＋純人聲」MP4
    remux_video_inst: bool = False      # 若輸入為影片，額外無損回封「原畫面＋純伴奏」MP4
    export_remix: bool = False          # 額外輸出「人聲／背景自訂音量混音版」
    remix_vocals_db: float = 0.0        # 混音人聲增益 (dB)
    remix_inst_db: float = -12.0        # 混音背景壓低 (dB)
    remix_remux_video: bool = False     # 若輸入為影片，將混音版一併回封為 MP4
    audio_track_index: Optional[int] = None  # 多音軌檔案指定處理之 0-based 音軌索引（None=預設）


@dataclass
class SeparationResult:
    input_path: Path
    output_files: List[Path] = field(default_factory=list)
    vocals_path: Optional[Path] = None
    instrumental_path: Optional[Path] = None
    extra_outputs: List[Path] = field(default_factory=list)
    elapsed_sec: float = 0.0
    device_used: str = ""


def _no_win_popen_kwargs() -> dict:
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        return {
            "startupinfo": si,
            "creationflags": subprocess.CREATE_NO_WINDOW,
        }
    return {}


def get_sep_venv_python() -> Path:
    if os.name == "nt":
        return SEP_VENV_DIR / "Scripts" / "python.exe"
    return SEP_VENV_DIR / "bin" / "python"


def is_separator_installed() -> bool:
    py = get_sep_venv_python()
    if not py.is_file():
        return False
    # 快速確認核心套件資料夾（audio_separator 與 torch）皆存在，避免每次開 UI 啟動子行程拖慢畫面
    if os.name == "nt":
        site_root = SEP_VENV_DIR / "Lib" / "site-packages"
        return (site_root / "audio_separator").is_dir() and (site_root / "torch").is_dir()
    for p in (SEP_VENV_DIR / "lib").glob("python*/site-packages"):
        if (p / "audio_separator").is_dir() and (p / "torch").is_dir():
            return True
    return False


def detect_nvidia_gpu() -> Tuple[bool, str]:
    """偵測本機是否有 NVIDIA GPU 與 VRAM 資訊"""
    nvidia_smi = shutil.which("nvidia-smi")
    if not nvidia_smi:
        return False, ""
    try:
        res = subprocess.run(
            [nvidia_smi, "--query-gpu=name,memory.total", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=6,
            **_no_win_popen_kwargs(),
        )
        if res.returncode == 0 and res.stdout.strip():
            first = res.stdout.strip().splitlines()[0].strip()
            return True, first
    except Exception:
        pass
    return False, ""


def probe_separator_env() -> Dict[str, Any]:
    """探測隔離分離引擎的詳細狀態（版本、CUDA 是否可用、已快取模型數量與探測錯誤原因）"""
    info: Dict[str, Any] = {
        "installed": is_separator_installed(),
        "python_path": str(get_sep_venv_python()),
        "cuda_available": False,
        "gpu_name": "",
        "torch_version": "",
        "audio_separator_version": "",
        "cached_models": list_cached_models(),
        "probe_error": "",
    }
    has_gpu, gpu_str = detect_nvidia_gpu()
    info["gpu_name"] = gpu_str
    if not info["installed"]:
        return info
    try:
        code = (
            "import importlib.metadata, json, torch; "
            "ver = importlib.metadata.version('audio-separator'); "
            "print(json.dumps({"
            "'torch': getattr(torch, '__version__', ''), "
            "'cuda': bool(torch.cuda.is_available()), "
            "'gpu': torch.cuda.get_device_name(0) if torch.cuda.is_available() else '', "
            "'ver': ver"
            "}))"
        )
        res = subprocess.run(
            [str(get_sep_venv_python()), "-c", code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_sanitized_subprocess_env(),
            timeout=60,
            **_no_win_popen_kwargs(),
        )
        if res.returncode == 0:
            for line in reversed(res.stdout.strip().splitlines()):
                line = line.strip()
                if line.startswith("{") and line.endswith("}"):
                    data = json.loads(line)
                    info["torch_version"] = data.get("torch", "")
                    info["cuda_available"] = bool(data.get("cuda", False))
                    if data.get("gpu"):
                        info["gpu_name"] = data["gpu"]
                    info["audio_separator_version"] = data.get("ver", "")
                    break
        else:
            err_tail = (res.stderr or res.stdout or "").strip().splitlines()
            info["probe_error"] = err_tail[-1][:200] if err_tail else f"exit={res.returncode}"
    except Exception as exc:
        info["probe_error"] = str(exc)[:200]
    return info


def list_cached_models() -> List[Tuple[str, float]]:
    """回傳本機 `bin/audio_separator/models/` 已快取的模型檔清單 [(檔名, MB)]"""
    if not SEP_MODELS_DIR.is_dir():
        return []
    out: List[Tuple[str, float]] = []
    exts = {".ckpt", ".onnx", ".pth", ".th", ".yaml", ".safetensors"}
    for p in sorted(SEP_MODELS_DIR.iterdir(), key=lambda x: x.name.lower()):
        if p.is_file() and p.suffix.lower() in exts and p.stat().st_size > 1024 * 1024:
            out.append((p.name, p.stat().st_size / (1024.0 * 1024.0)))
    return out


def is_model_cached(model_filename: str) -> bool:
    """檢查指定模型檔是否已快取在本機 models 目錄"""
    if not model_filename or not SEP_MODELS_DIR.is_dir():
        return False
    direct = SEP_MODELS_DIR / model_filename
    if direct.is_file() and direct.stat().st_size > 1024:
        return True
    # HTDemucs 的 .yaml 對應多支 .th 權重，檢查至少有 .yaml 或同名權重
    stem = Path(model_filename).stem.lower()
    for p in SEP_MODELS_DIR.iterdir():
        if p.is_file() and p.name.lower() == model_filename.lower():
            return True
        if stem.startswith("htdemucs") and p.is_file() and p.suffix.lower() == ".th":
            return True
    return False


def _find_uv_exe() -> Optional[Path]:
    cands = [
        SEP_BASE_DIR / ("uv.exe" if os.name == "nt" else "uv"),
        PROJECT_ROOT / "bin" / "cohere_transcribe" / ("uv.exe" if os.name == "nt" else "uv"),
        PROJECT_ROOT / "bin" / "custom_asr" / ("uv.exe" if os.name == "nt" else "uv"),
    ]
    which_uv = shutil.which("uv")
    if which_uv:
        cands.append(Path(which_uv))
    for c in cands:
        if c and c.is_file():
            return c
    return None


def _ensure_uv_exe(log_cb: Optional[Callable[[str], None]] = None) -> Path:
    existing = _find_uv_exe()
    if existing is not None:
        return existing
    if _is_local_only_privacy_enabled():
        raise RuntimeError(tr_log("🔒 目前已啟用「僅本機模式」，已阻擋連網下載 uv.exe。"))
    if os.name != "nt":
        raise RuntimeError(tr_log("找不到 uv，請先安裝 uv（curl -LsSf https://astral.sh/uv/install.sh | sh）後重試。"))
    SEP_BASE_DIR.mkdir(parents=True, exist_ok=True)
    uv_zip = SEP_BASE_DIR / "uv.zip"
    uv_exe = SEP_BASE_DIR / "uv.exe"
    uv_tmp = SEP_BASE_DIR / "uv.exe.tmp"
    url = "https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip"
    if log_cb:
        log_cb(tr_log("[人聲分離安裝] 正在下載獨立環境建置工具 uv.exe..."))
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=90) as resp, uv_zip.open("wb") as fp:
            shutil.copyfileobj(resp, fp)
        extracted = False
        with zipfile.ZipFile(uv_zip, "r") as zf:
            for member in zf.namelist():
                if member.lower().endswith("uv.exe"):
                    with zf.open(member) as src, uv_tmp.open("wb") as dst:
                        shutil.copyfileobj(src, dst)
                    extracted = True
                    break
        if not extracted or not uv_tmp.is_file() or uv_tmp.stat().st_size < 1024:
            raise RuntimeError(tr_log("下載 uv.exe 失敗，請確認網路連線後重試。"))
        with uv_tmp.open("rb") as chk:
            if chk.read(2) != b"MZ":
                raise RuntimeError(tr_log("下載的 uv.exe 並非有效 Windows 執行檔（PE 標頭驗證失敗）。"))
        os.replace(str(uv_tmp), str(uv_exe))
    finally:
        try:
            uv_zip.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            if uv_tmp.exists():
                uv_tmp.unlink(missing_ok=True)
        except OSError:
            pass
    if not uv_exe.is_file():
        raise RuntimeError(tr_log("下載 uv.exe 失敗，請確認網路連線後重試。"))
    return uv_exe


def _run_streamed_cmd(
    cmd: List[str],
    log_cb: Optional[Callable[[str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    env: Optional[Dict[str, str]] = None,
    cwd: Optional[Path] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
) -> int:
    from progress_utils import extract_progress_percent, is_transient_progress_line

    env = _sanitized_subprocess_env(env)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=str(cwd) if cwd else None,
        **_no_win_popen_kwargs(),
    )
    assert proc.stdout is not None
    try:
        for raw_line in proc.stdout:
            if cancel_event and cancel_event.is_set():
                _terminate_process_tree(proc, wait_sec=3.0)
                raise RuntimeError(tr_log("使用者已取消執行。"))
            line = raw_line.rstrip()
            if not line:
                continue
            if is_transient_progress_line(line):
                if progress_cb:
                    pct = extract_progress_percent(line)
                    progress_cb(pct if pct is not None else -1.0, line.strip()[:100])
                continue
            if log_cb:
                log_cb(line)
        try:
            return proc.wait(timeout=3600)
        except subprocess.TimeoutExpired as exc:
            _terminate_process_tree(proc, wait_sec=3.0)
            raise RuntimeError(tr_log("隔離子行程執行逾時（超過 60 分鐘），已強制終止。")) from exc
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass
        if proc.poll() is None:
            _terminate_process_tree(proc, wait_sec=3.0)


def install_separator_backend(
    log_cb: Optional[Callable[[str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    prefer_cuda: Optional[bool] = None,
) -> Path:
    """建立獨立隔離的 `bin/audio_separator/.venv`（Python 3.11 + PyTorch + audio-separator）"""
    if _is_local_only_privacy_enabled():
        raise RuntimeError(tr_log("🔒 目前已啟用「僅本機模式」，已阻擋連網安裝人聲分離引擎。"))
    SEP_BASE_DIR.mkdir(parents=True, exist_ok=True)
    SEP_MODELS_DIR.mkdir(parents=True, exist_ok=True)
    uv_exe = _ensure_uv_exe(log_cb)

    has_gpu, gpu_name = detect_nvidia_gpu()
    use_cuda = has_gpu if prefer_cuda is None else bool(prefer_cuda)
    if log_cb:
        mode_txt = f"NVIDIA CUDA GPU 加速 ({gpu_name or 'CUDA 12.4'})" if use_cuda else "CPU 通用模式"
        log_cb(tr_log(f"[人聲分離安裝] 開始建立隔離環境（Python 3.11・{mode_txt}），完全不影響主程式 .venv..."))

    env = _sanitized_subprocess_env()
    env["PYTHONUTF8"] = "1"
    env["UV_LINK_MODE"] = "copy"

    # 1. 建立 Python 3.11 隔離虛擬環境
    if not get_sep_venv_python().is_file():
        rc = _run_streamed_cmd(
            [str(uv_exe), "venv", "--python", "3.11", str(SEP_VENV_DIR)],
            log_cb=log_cb,
            cancel_event=cancel_event,
            env=env,
        )
        if rc != 0:
            raise RuntimeError(tr_log(f"建立 Python 3.11 隔離環境失敗（退出碼 {rc}）。"))

    py_exe = get_sep_venv_python()

    # 2. 安裝 PyTorch（依硬體自動選擇 CUDA 12.4 或 CPU）
    if log_cb:
        log_cb(tr_log("[人聲分離安裝] 步驟 1/3：安裝 PyTorch 深度學習框架（首次下載約需 1～3 分鐘）..."))
    torch_cmd = [str(uv_exe), "pip", "install", "--python", str(py_exe)]
    if use_cuda:
        torch_cmd += [
            "torch",
            "torchvision",
            "torchaudio",
            "--index-url",
            "https://download.pytorch.org/whl/cu124",
        ]
    else:
        torch_cmd += ["torch", "torchvision", "torchaudio"]
    rc = _run_streamed_cmd(torch_cmd, log_cb=log_cb, cancel_event=cancel_event, env=env)
    if rc != 0:
        raise RuntimeError(tr_log(f"安裝 PyTorch 失敗（退出碼 {rc}）。"))

    # 3. 安裝 audio-separator + ONNX Runtime（GPU 或 CPU）+ soundfile
    if log_cb:
        log_cb(tr_log("[人聲分離安裝] 步驟 2/3：安裝 audio-separator（支援 BS-RoFormer / Mel-Band / MDX / HTDemucs）..."))
    onnx_pkg = "onnxruntime-gpu<1.24" if use_cuda else "onnxruntime"
    sep_cmd = [
        str(uv_exe),
        "pip",
        "install",
        "--python",
        str(py_exe),
        "audio-separator",
        onnx_pkg,
        "soundfile",
        "numpy",
    ]
    rc = _run_streamed_cmd(sep_cmd, log_cb=log_cb, cancel_event=cancel_event, env=env)
    if rc != 0:
        raise RuntimeError(tr_log(f"安裝 audio-separator 失敗（退出碼 {rc}）。"))

    # 4. 寫入最新 worker 腳本
    if log_cb:
        log_cb(tr_log("[人聲分離安裝] 步驟 3/3：同步隔離執行腳本並驗證環境..."))
    ensure_worker_script()

    info = probe_separator_env()
    if not info["installed"]:
        raise RuntimeError(tr_log("安裝完成但找不到 audio_separator 套件，請檢查上方記錄。"))
    if log_cb:
        cuda_txt = f"CUDA 已啟用（{info.get('gpu_name') or 'GPU'}）" if info.get("cuda_available") else "CPU 模式"
        log_cb(
            tr_log(f"[人聲分離安裝] 完成！audio-separator {info.get('audio_separator_version')} / "
            f"PyTorch {info.get('torch_version')} / {cuda_txt}")
        )
    return py_exe


_WORKER_SCRIPT_SOURCE = r'''# -*- coding: utf-8 -*-
"""隔離環境內執行的音軌分離 Worker（由 vocal_separator.py 自動維護）"""
import argparse
import inspect
import json
import os
import sys
import tempfile
import traceback
from pathlib import Path


def _build_separator(Separator, **kwargs):
    sig = inspect.signature(Separator.__init__)
    accepted = {}
    for k, v in kwargs.items():
        if k in sig.parameters and v is not None:
            accepted[k] = v
    return Separator(**accepted)


def _classify_stems(files):
    vocals = None
    inst = None
    for f in files:
        low = Path(f).name.lower()
        if any(k in low for k in ("(vocals)", "_vocals", "(dry)", "(noreverb)", "(no_reverb)")):
            if vocals is None:
                vocals = f
        elif any(k in low for k in ("(instrumental)", "_instrumental", "(noise)", "(reverb)", "(other)")):
            if inst is None:
                inst = f
    return vocals, inst


def _ensemble_blend_wavs(wav_paths, out_wav_path):
    import numpy as np
    import soundfile as sf

    arrays = []
    target_sr = None
    min_len = None
    for p in wav_paths:
        data, sr = sf.read(str(p), always_2d=True, dtype="float32")
        if target_sr is None:
            target_sr = sr
        arrays.append(data)
        if min_len is None or data.shape[0] < min_len:
            min_len = data.shape[0]

    # 統一聲道數與長度後取平均（MSST 波形平均集成）
    max_ch = max(a.shape[1] for a in arrays)
    aligned = []
    for a in arrays:
        a = a[:min_len]
        if a.shape[1] < max_ch:
            a = np.repeat(a, max_ch // a.shape[1], axis=1)
        aligned.append(a)
    blended = np.mean(aligned, axis=0)
    peak = float(np.max(np.abs(blended))) if blended.size else 0.0
    if peak > 0.999:
        blended = blended * (0.995 / peak)
    sf.write(str(out_wav_path), blended, target_sr, subtype="PCM_24")
    return str(out_wav_path)


def _convert_format_ffmpeg(src_wav, dst_path, fmt, ffmpeg_bin):
    import subprocess
    fmt_u = fmt.upper()
    if fmt_u == "WAV" and str(src_wav).lower() == str(dst_path).lower():
        return str(dst_path)
    cmd = [ffmpeg_bin or "ffmpeg", "-y", "-i", str(src_wav)]
    if fmt_u == "FLAC":
        cmd += ["-c:a", "flac"]
    elif fmt_u == "MP3":
        cmd += ["-c:a", "libmp3lame", "-b:a", "320k"]
    else:
        cmd += ["-c:a", "pcm_s24le"]
    cmd.append(str(dst_path))
    _cf = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1800, creationflags=_cf)
    return str(dst_path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--models-dir", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--ensemble-model", default="")
    parser.add_argument("--output-format", default="WAV")
    parser.add_argument("--single-stem", default="")
    parser.add_argument("--use-autocast", action="store_true")
    parser.add_argument("--chain-deverb", action="store_true")
    parser.add_argument("--deverb-model", default="dereverb_mel_band_roformer_anvuew_sdr_19.1729.ckpt")
    parser.add_argument("--ffmpeg-dir", default="")
    parser.add_argument("--stem-prefix", default="")
    args = parser.parse_args()

    if args.ffmpeg_dir and os.path.isdir(args.ffmpeg_dir):
        os.environ["PATH"] = args.ffmpeg_dir + os.pathsep + os.environ.get("PATH", "")

    import torch
    from audio_separator.separator import Separator

    device_desc = f"CUDA ({torch.cuda.get_device_name(0)})" if torch.cuda.is_available() else "CPU"
    print(f"[WORKER_STATUS] 推論裝置：{device_desc}", flush=True)

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    models_dir = Path(args.models_dir)
    models_dir.mkdir(parents=True, exist_ok=True)

    ffmpeg_bin = str(Path(args.ffmpeg_dir) / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")) if args.ffmpeg_dir else "ffmpeg"
    if args.ffmpeg_dir and not Path(ffmpeg_bin).is_file():
        ffmpeg_bin = "ffmpeg"

    single_stem = args.single_stem.strip() or None
    force_cpu = [False]
    fmt = args.output_format.upper()

    def _is_gpu_runtime_error(exc):
        if isinstance(exc, (FileNotFoundError, PermissionError, KeyboardInterrupt)):
            return False
        if isinstance(exc, OSError) and getattr(exc, "errno", None) == 28:
            return False
        low = str(exc or "").lower()
        markers = (
            "cuda", "cudnn", "cublas", "cufft", "cusolver", "cusparse", "nvrtc",
            "onnxruntime", "cudaexecutionprovider", "tensorrtexecutionprovider",
            "dml", "directml", "gpu", "out of memory", "driver version",
            "error loading", "dll load failed", "cannot be loaded",
        )
        return any(m in low for m in markers)

    def _switch_to_cpu_mode(reason):
        nonlocal device_desc
        force_cpu[0] = True
        os.environ["CUDA_VISIBLE_DEVICES"] = ""
        try:
            torch.cuda.is_available = lambda: False
        except Exception:
            pass
        try:
            import onnxruntime as _ort
            _ort.get_available_providers = lambda: ["CPUExecutionProvider"]
        except Exception:
            pass
        device_desc = "CPU (GPU fallback)"
        short_reason = str(reason or "").strip().splitlines()[0][:160]
        print(f"[WORKER_STATUS] 偵測到 GPU 執行期異常（{short_reason}），自動切換 CPU 模式重試...", flush=True)

    def _exec_separate(model_name, in_audio, dst_dir, out_fmt, s_stem):
        use_autocast = bool(args.use_autocast and (not force_cpu[0]) and torch.cuda.is_available())
        print(f"[WORKER_STATUS] 載入模型：{model_name}", flush=True)
        sep = _build_separator(
            Separator,
            model_file_dir=str(models_dir),
            output_dir=str(dst_dir),
            output_format=out_fmt,
            output_single_stem=s_stem,
            use_autocast=use_autocast,
        )
        sep.load_model(model_filename=model_name)
        print(f"[WORKER_STATUS] 正在分離音軌（{model_name}）...", flush=True)
        raw_files = sep.separate(str(in_audio))
        resolved = []
        for rf in raw_files:
            p = Path(rf)
            if not p.is_absolute():
                p = Path(dst_dir) / p
            if p.is_file():
                resolved.append(str(p))
        return resolved

    def _run_one(model_name, in_audio, dst_dir, out_fmt, s_stem):
        try:
            return _exec_separate(model_name, in_audio, dst_dir, out_fmt, s_stem)
        except Exception as exc:
            if (not force_cpu[0]) and _is_gpu_runtime_error(exc):
                _switch_to_cpu_mode(exc)
                return _exec_separate(model_name, in_audio, dst_dir, out_fmt, s_stem)
            raise

    output_files = []
    vocals_path = None
    inst_path = None

    if args.ensemble_model:
        # 雙模型集成：兩套模型皆先輸出無損 WAV，再於波形域平均融合
        with tempfile.TemporaryDirectory(prefix="vt_sep_ens_") as td:
            d1 = Path(td) / "m1"
            d2 = Path(td) / "m2"
            d1.mkdir(parents=True, exist_ok=True)
            d2.mkdir(parents=True, exist_ok=True)
            print("[WORKER_PROGRESS] 10", flush=True)
            f1 = _run_one(args.model, args.input, d1, "WAV", single_stem)
            print("[WORKER_PROGRESS] 50", flush=True)
            f2 = _run_one(args.ensemble_model, args.input, d2, "WAV", single_stem)
            print("[WORKER_PROGRESS] 80", flush=True)
            v1, i1 = _classify_stems(f1)
            v2, i2 = _classify_stems(f2)
            ext = "." + fmt.lower()
            prefix = args.stem_prefix or Path(args.input).stem
            if v1 and v2:
                tmp_v = Path(td) / "vocals_ens.wav"
                _ensemble_blend_wavs([v1, v2], tmp_v)
                dst_v = out_dir / f"{prefix}_(Vocals)_Ensemble{ext}"
                _convert_format_ffmpeg(tmp_v, dst_v, fmt, ffmpeg_bin)
                vocals_path = str(dst_v)
                output_files.append(vocals_path)
            if i1 and i2:
                tmp_i = Path(td) / "inst_ens.wav"
                _ensemble_blend_wavs([i1, i2], tmp_i)
                dst_i = out_dir / f"{prefix}_(Instrumental)_Ensemble{ext}"
                _convert_format_ffmpeg(tmp_i, dst_i, fmt, ffmpeg_bin)
                inst_path = str(dst_i)
                output_files.append(inst_path)
            if not output_files:
                # 備援：無法歸類時直接拷貝第一模型結果
                import shutil
                for rf in f1:
                    dst = out_dir / Path(rf).name
                    shutil.copy2(rf, dst)
                    output_files.append(str(dst))
    else:
        print("[WORKER_PROGRESS] 15", flush=True)
        output_files = _run_one(args.model, args.input, out_dir, fmt, single_stem)
        vocals_path, inst_path = _classify_stems(output_files)
        print("[WORKER_PROGRESS] 80", flush=True)

    # 二階段串接去混響（源自 pymss 多階段工作流）
    if args.chain_deverb and vocals_path and Path(vocals_path).is_file():
        print("[WORKER_STATUS] 二階段串接：對人聲軌進行去混響（De-Reverb）...", flush=True)
        print("[WORKER_PROGRESS] 85", flush=True)
        dv_files = _run_one(args.deverb_model, vocals_path, out_dir, fmt, "noreverb")
        if not dv_files:
            dv_files = _run_one(args.deverb_model, vocals_path, out_dir, fmt, None)
        for df in dv_files:
            if df not in output_files:
                output_files.append(df)
            if "noreverb" in Path(df).name.lower() or "no_reverb" in Path(df).name.lower():
                vocals_path = df

    print("[WORKER_PROGRESS] 100", flush=True)
    payload = {
        "ok": True,
        "device": device_desc,
        "output_files": output_files,
        "vocals_path": vocals_path,
        "instrumental_path": inst_path,
    }
    print("[WORKER_RESULT]" + json.dumps(payload, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        traceback.print_exc()
        print("[WORKER_ERROR]" + str(exc), flush=True)
        sys.exit(1)
'''


def ensure_worker_script() -> Path:
    SEP_BASE_DIR.mkdir(parents=True, exist_ok=True)
    if (not SEP_WORKER_PATH.is_file()) or (SEP_WORKER_PATH.read_text(encoding="utf-8") != _WORKER_SCRIPT_SOURCE):
        SEP_WORKER_PATH.write_text(_WORKER_SCRIPT_SOURCE, encoding="utf-8")
    return SEP_WORKER_PATH


def _extract_audio_for_separation(
    input_path: Path,
    temp_dir: Path,
    audio_track_index: Optional[int] = None,
) -> Path:
    """若輸入為影片或多音軌檔，先以 FFmpeg 抽取指定音軌（44.1kHz 立體聲 24-bit WAV）供模型分離"""
    ffmpeg_bin = get_ffmpeg_bin() or "ffmpeg"
    out_wav = temp_dir / f"{input_path.stem}.wav"
    cmd = [
        ffmpeg_bin,
        "-y",
        "-i",
        str(input_path),
    ]
    if audio_track_index is not None:
        cmd.extend(["-map", f"0:a:{max(0, int(audio_track_index))}"])
    cmd.extend([
        "-vn",
        "-acodec",
        "pcm_s24le",
        "-ar",
        "44100",
        "-ac",
        "2",
        str(out_wav),
    ])
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800, **_no_win_popen_kwargs())
    if res.returncode != 0 or not out_wav.is_file():
        raise RuntimeError(tr_log(f"FFmpeg 抽取影片音軌失敗：{res.stderr[-300:]}"))
    return out_wav


def _is_same_path(a: Path, b: Path) -> bool:
    try:
        return os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve()))
    except OSError:
        return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))


def _remux_video_with_audio(video_path: Path, audio_path: Path, out_video_path: Path) -> Path:
    """原畫面無損直拷 (-c:v copy) ＋ 替換新音軌 (AAC 256k)，產出可直接剪輯的 MP4"""
    if _is_same_path(video_path, out_video_path) or _is_same_path(audio_path, out_video_path):
        raise ValueError(tr_log(f"回封輸出路徑與來源檔案相同（{out_video_path.name}），已攔截以防止覆蓋原檔。"))
    ffmpeg_bin = get_ffmpeg_bin() or "ffmpeg"
    cmd = [
        ffmpeg_bin,
        "-y",
        "-i",
        str(video_path),
        "-i",
        str(audio_path),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "256k",
        "-shortest",
        str(out_video_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800, **_no_win_popen_kwargs())
    if res.returncode != 0 or not out_video_path.is_file():
        raise RuntimeError(tr_log(f"FFmpeg 影片回封失敗：{res.stderr[-300:]}"))
    return out_video_path


def _mix_vocals_and_inst(
    vocals_path: Path,
    inst_path: Path,
    out_audio_path: Path,
    vocals_db: float,
    inst_db: float,
    output_format: str = "WAV",
) -> Path:
    """以 FFmpeg 將分離後的人聲與背景依指定 dB 重新混音（例如人聲 +2dB、背景 -12dB）"""
    if _is_same_path(vocals_path, out_audio_path) or _is_same_path(inst_path, out_audio_path):
        raise ValueError(tr_log(f"混音輸出路徑與來源檔案相同（{out_audio_path.name}），已攔截以防止覆蓋原檔。"))
    ffmpeg_bin = get_ffmpeg_bin() or "ffmpeg"
    flt = (
        f"[0:a]volume={vocals_db:.1f}dB[v];"
        f"[1:a]volume={inst_db:.1f}dB[i];"
        f"[v][i]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0,alimiter=limit=0.98[out]"
    )
    cmd = [
        ffmpeg_bin,
        "-y",
        "-i",
        str(vocals_path),
        "-i",
        str(inst_path),
        "-filter_complex",
        flt,
        "-map",
        "[out]",
    ]
    fmt_u = output_format.upper()
    if fmt_u == "FLAC":
        cmd += ["-c:a", "flac"]
    elif fmt_u == "MP3":
        cmd += ["-c:a", "libmp3lame", "-b:a", "320k"]
    else:
        cmd += ["-c:a", "pcm_s24le"]
    cmd.append(str(out_audio_path))
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800, **_no_win_popen_kwargs())
    if res.returncode != 0 or not out_audio_path.is_file():
        raise RuntimeError(tr_log(f"FFmpeg 混音輸出失敗：{res.stderr[-300:]}"))
    return out_audio_path


def _rename_stem_friendly(
    src: Optional[Path], base_stem: str, label: str, out_files: List[Path]
) -> Optional[Path]:
    """將分離成品改名為「原檔名_{label}.副檔名」，並同步更新輸出清單；已存在同名檔時直接覆蓋"""
    if src is None or not src.is_file():
        return src
    dst = src.with_name(f"{base_stem}_{label}{src.suffix.lower()}")
    if dst == src:
        return src
    try:
        os.replace(str(src), str(dst))
    except OSError:
        return src
    for i, p in enumerate(out_files):
        if p == src:
            out_files[i] = dst
    return dst


def resolve_job_models(job: SeparationJob) -> Tuple[str, str]:
    """回傳 (主模型檔名, 集成副模型檔名或空字串)"""
    if job.custom_model_filename.strip():
        return job.custom_model_filename.strip(), ""
    preset = PRESET_BY_KEY.get(job.preset_key, MODEL_PRESETS[0])
    if preset.is_ensemble:
        return ENSEMBLE_PRIMARY_MODEL, ENSEMBLE_SECONDARY_MODEL
    return preset.model_filename, ""


def _resolve_single_stem(job: SeparationJob, is_video: bool) -> str:
    """依音軌輸出模式與影片回封／混音需求判定 single_stem（空字串代表輸出雙檔案）。"""
    mode = str(job.stem_mode or "both").strip().lower()
    is_vocals_only = mode == "vocals"
    is_inst_only = mode in ("instrumental", "inst")

    need_vocals = (not is_inst_only) or bool(job.export_remix) or (bool(is_video) and bool(job.remux_video_vocals))
    need_inst = (not is_vocals_only) or bool(job.export_remix) or (bool(is_video) and bool(job.remux_video_inst))

    if need_vocals and need_inst:
        return ""
    if need_vocals:
        return "Vocals"
    if need_inst:
        return "Instrumental"
    return ""


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_TQDM_BAR_RE = re.compile(
    r"^(?:(?P<desc>[^|\r\n]{1,80}?):\s*)?"
    r"(?P<pct>\d{1,3}(?:\.\d+)?)%\|(?P<bar>[\s\u2500-\u25ff#=\-\.\*0-9]*)\|(?:\s*(?P<tail>.*?))?\s*$"
)
_TQDM_NOTOTAL_RE = re.compile(
    r"^(?:(?P<desc>[^|\r\n]{1,80}?):\s*)?"
    r"(?P<done>\d+(?:\.\d+)?\s*(?:[kKMGTPE]?i?B|it|seconds))"
    r"\s*\[(?P<timing>\d+:\d{2}[^\]\r\n]*?(?:i?B/s|it/s|s/it|seconds/s|s/seconds)[^\]\r\n]*)\]\s*$",
    re.IGNORECASE,
)
_TQDM_BYTE_RATE_RE = re.compile(
    r"(?:(?<![A-Za-z])(?:\d+(?:\.\d+)?|\?)\s*[kKMGTPE]?i?B/s\b|\bs/[kKMGTPE]?i?B\b)",
    re.IGNORECASE,
)
_TQDM_ITER_RATE_RE = re.compile(
    r"(?:(?<![A-Za-z])it/s\b|\bs/it\b|(?<![A-Za-z])seconds/s\b|\bs/seconds\b)",
    re.IGNORECASE,
)
_TQDM_BYTE_COUNT_RE = re.compile(
    r"^\d+(?:\.\d+)?\s*[kKMGTPE]?i?B?\s*/\s*\d+(?:\.\d+)?\s*(?:[kKMGTPE]i?B?|[iI]?B)$"
)


def _parse_tqdm_progress_line(raw_segment: str) -> Optional[Dict[str, Any]]:
    """解析單段 tqdm 進度條（區分模型下載與推論分離進度）；若是一般日誌則回傳 None。"""
    if not raw_segment:
        return None
    cleaned = _ANSI_ESCAPE_RE.sub("", raw_segment).strip()
    if not cleaned:
        return None
    if (
        cleaned.startswith("[WORKER_")
        or " - INFO - " in cleaned
        or " - WARNING - " in cleaned
        or " - ERROR - " in cleaned
        or " - CRITICAL - " in cleaned
    ):
        return None

    m_bar = _TQDM_BAR_RE.match(cleaned)
    if m_bar:
        pct_f = float(m_bar.group("pct"))
        if pct_f < 0.0 or pct_f > 100.0:
            return None
        pct = int(round(pct_f))
        desc = (m_bar.group("desc") or "").strip()
        tail = (m_bar.group("tail") or "").strip()
        counts = tail.split("[", 1)[0].strip() if "[" in tail else tail
        bracket = tail.split("[", 1)[1].rsplit("]", 1)[0] if ("[" in tail and "]" in tail) else ""

        if _TQDM_BYTE_RATE_RE.search(bracket):
            kind = "download"
        elif _TQDM_ITER_RATE_RE.search(bracket):
            kind = "inference"
        elif re.search(r"download|fetch|\.(?:ckpt|onnx|pth|th|safetensors)\b", desc, re.IGNORECASE):
            kind = "download"
        elif counts and _TQDM_BYTE_COUNT_RE.match(counts):
            kind = "download"
        else:
            kind = "inference"

        return {
            "pct": pct,
            "kind": kind,
            "detail": counts,
        }

    m_nt = _TQDM_NOTOTAL_RE.match(cleaned)
    if m_nt:
        done = m_nt.group("done").strip()
        timing = m_nt.group("timing")
        kind = "download" if _TQDM_BYTE_RATE_RE.search(timing) else "inference"
        return {
            "pct": None,
            "kind": kind,
            "detail": done,
        }
    return None


def _consume_worker_stdout(
    stream: Iterable[str],
    *,
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[int, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    on_cancel: Optional[Callable[[], None]] = None,
    is_ensemble: bool = False,
    chain_deverb: bool = False,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """讀取隔離分離子行程輸出：將 tqdm 進度條轉為 progress_cb 更新並過濾不洗版 log_cb，保留所有關鍵日誌。"""
    result_payload: Optional[Dict[str, Any]] = None
    last_err = ""
    stage_start, stage_end = (10, 50) if is_ensemble else (15, 80)
    last_progress_sig: Optional[Tuple[int, str]] = None

    for raw_line in stream:
        if cancel_event and cancel_event.is_set():
            if on_cancel is not None:
                on_cancel()
            raise RuntimeError(tr_log("使用者已取消分離任務。"))
        for seg in raw_line.splitlines():
            line = seg.rstrip()
            if not line:
                continue
            if line.startswith("[WORKER_RESULT]"):
                try:
                    result_payload = json.loads(line[len("[WORKER_RESULT]"):])
                except Exception:
                    pass
            elif line.startswith("[WORKER_ERROR]"):
                last_err = line[len("[WORKER_ERROR]"):].strip()
                if log_cb:
                    log_cb(tr_log(f"[錯誤] {last_err}"))
            elif line.startswith("[WORKER_PROGRESS]"):
                try:
                    pct = int(line[len("[WORKER_PROGRESS]"):].strip())
                    if pct == 10:
                        stage_start, stage_end = 10, 50
                    elif pct == 15:
                        stage_start, stage_end = 15, 80
                    elif pct == 50:
                        stage_start, stage_end = 50, 80
                    elif pct == 80:
                        stage_start, stage_end = 80, (85 if chain_deverb else 92)
                    elif pct == 85:
                        stage_start, stage_end = 85, 92
                    if progress_cb:
                        gui_pct = min(92, pct)
                        status_msg = t("vsep.progress_separating", pct=pct)
                        last_progress_sig = (gui_pct, status_msg)
                        progress_cb(gui_pct, status_msg)
                except Exception:
                    pass
            elif line.startswith("[WORKER_STATUS]"):
                msg = line[len("[WORKER_STATUS]"):].strip()
                if log_cb:
                    log_cb(tr_log(f"[人聲分離] {msg}"))
                if progress_cb:
                    progress_cb(-1, tr_log(msg))
            else:
                tqdm_info = _parse_tqdm_progress_line(line)
                if tqdm_info is not None:
                    if progress_cb:
                        raw_pct = tqdm_info["pct"]
                        detail = str(tqdm_info.get("detail") or "").strip()
                        is_dl = tqdm_info["kind"] == "download"
                        if raw_pct is not None:
                            if is_dl:
                                gui_pct = min(92, max(0, int(raw_pct)))
                                status_msg = (
                                    t("vsep.progress_downloading_model_detail", pct=raw_pct, detail=detail)
                                    if detail
                                    else t("vsep.progress_downloading_model", pct=raw_pct)
                                )
                            else:
                                span = max(0, stage_end - stage_start)
                                gui_pct = min(92, stage_start + int(round((int(raw_pct) * span) / 100.0)))
                                status_msg = (
                                    t("vsep.progress_separating_detail", pct=raw_pct, detail=detail)
                                    if detail
                                    else t("vsep.progress_separating", pct=raw_pct)
                                )
                            cur_sig = (gui_pct, status_msg)
                            if cur_sig != last_progress_sig:
                                last_progress_sig = cur_sig
                                progress_cb(gui_pct, status_msg)
                        elif detail:
                            cur_sig = (-1, detail)
                            if cur_sig != last_progress_sig:
                                last_progress_sig = cur_sig
                                progress_cb(-1, detail)
                    continue
                if log_cb:
                    log_cb(line)
    return result_payload, last_err


def run_separation_job(
    job: SeparationJob,
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[int, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    local_only: bool = False,
) -> SeparationResult:
    """執行單筆人聲／背景分離任務（含影片抽音、離線檢查、回封與自訂 dB 混音）"""
    t0 = time.time()
    if not job.input_path.is_file():
        raise FileNotFoundError(tr_log(f"找不到輸入檔案：{job.input_path}"))
    if not is_separator_installed():
        raise RuntimeError(tr_log("尚未安裝人聲分離引擎，請先點擊上方「⬇️ 一鍵安裝分離引擎」。"))

    primary_model, ensemble_model = resolve_job_models(job)
    required_models = [primary_model]
    if ensemble_model:
        required_models.append(ensemble_model)
    if job.chain_deverb:
        required_models.append(DEVERB_MODEL_FILENAME)

    # 僅本機模式檢查：同步尊重行程級環境變數 VTCLIP_LOCAL_ONLY_PRIVACY，尚未快取的模型禁止自動連網下載
    eff_local_only = bool(local_only) or _is_local_only_privacy_enabled()
    if eff_local_only:
        missing = [m for m in required_models if not is_model_cached(m)]
        if missing:
            raise RuntimeError(
                tr_log("🔒 僅本機模式已開啟，以下模型尚未快取於本機 bin/audio_separator/models/，"
                f"已阻擋連網下載：{', '.join(missing)}。\n"
                "請先暫時關閉「🔒 僅本機模式」完成首次模型下載，之後即可全程離線使用。")
            )

    ensure_worker_script()
    job.output_dir.mkdir(parents=True, exist_ok=True)
    SEP_MODELS_DIR.mkdir(parents=True, exist_ok=True)

    is_video = job.input_path.suffix.lower() in VIDEO_EXTS
    ffmpeg_bin = get_ffmpeg_bin()
    ffmpeg_dir = str(Path(ffmpeg_bin).parent) if ffmpeg_bin and Path(ffmpeg_bin).is_file() else ""

    # 計算 single_stem 參數（若影片回封或混音與單軌選擇衝突，自動升級為雙檔案分離避免缺檔略過）
    requested_single = str(job.stem_mode or "both").strip().lower() in ("vocals", "instrumental", "inst")
    single_stem = _resolve_single_stem(job, is_video)
    if requested_single and not single_stem and log_cb:
        log_cb(t("vsep.log_auto_dual_for_remux"))

    temp_ctx = tempfile.TemporaryDirectory(prefix="vt_sep_in_")
    try:
        actual_input = job.input_path
        if is_video or job.audio_track_index is not None:
            tr_note = f"（音軌 {int(job.audio_track_index) + 1}）" if job.audio_track_index is not None else ""
            if progress_cb:
                progress_cb(5, tr_log(f"抽取無損音軌{tr_note}..."))
            if log_cb:
                log_cb(tr_log(f"[人聲分離] 先以 FFmpeg 抽取指定無損音軌{tr_note}：{job.input_path.name}"))
            actual_input = _extract_audio_for_separation(
                job.input_path,
                Path(temp_ctx.name),
                audio_track_index=job.audio_track_index,
            )

        cmd = [
            str(get_sep_venv_python()),
            "-u",
            str(SEP_WORKER_PATH),
            "--input",
            str(actual_input),
            "--output-dir",
            str(job.output_dir),
            "--models-dir",
            str(SEP_MODELS_DIR),
            "--model",
            primary_model,
            "--output-format",
            job.output_format.upper(),
            "--stem-prefix",
            job.input_path.stem,
        ]
        if ensemble_model:
            cmd += ["--ensemble-model", ensemble_model]
        if single_stem:
            cmd += ["--single-stem", single_stem]
        if job.use_autocast:
            cmd.append("--use-autocast")
        if job.chain_deverb and primary_model != DEVERB_MODEL_FILENAME:
            cmd += ["--chain-deverb", "--deverb-model", DEVERB_MODEL_FILENAME]
        if ffmpeg_dir:
            cmd += ["--ffmpeg-dir", ffmpeg_dir]

        env = _sanitized_subprocess_env()
        env["PYTHONUTF8"] = "1"
        if eff_local_only:
            env["HF_HUB_OFFLINE"] = "1"
            env["TRANSFORMERS_OFFLINE"] = "1"
            env["HF_DATASETS_OFFLINE"] = "1"

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            **_no_win_popen_kwargs(),
        )
        assert proc.stdout is not None
        result_payload: Optional[Dict[str, Any]] = None
        last_err = ""
        try:
            result_payload, last_err = _consume_worker_stdout(
                proc.stdout,
                log_cb=log_cb,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                on_cancel=lambda: _terminate_process_tree(proc, wait_sec=3.0),
                is_ensemble=bool(ensemble_model),
                chain_deverb=bool(job.chain_deverb and primary_model != DEVERB_MODEL_FILENAME),
            )
            try:
                rc = proc.wait(timeout=3600)
            except subprocess.TimeoutExpired as exc:
                _terminate_process_tree(proc, wait_sec=3.0)
                raise RuntimeError(tr_log("人聲分離子行程執行逾時（超過 60 分鐘），已強制終止。")) from exc
        finally:
            try:
                proc.stdout.close()
            except Exception:
                pass
            if proc.poll() is None:
                _terminate_process_tree(proc, wait_sec=3.0)

        if rc != 0 or not result_payload or not result_payload.get("ok"):
            raise RuntimeError(last_err or f"音軌分離失敗（退出碼 {rc}），請查看上方記錄。")

        out_files = [Path(p) for p in result_payload.get("output_files", []) if p and Path(p).is_file()]
        vocals_p = Path(result_payload["vocals_path"]) if result_payload.get("vocals_path") else None
        inst_p = Path(result_payload["instrumental_path"]) if result_payload.get("instrumental_path") else None
        extra_outputs: List[Path] = []

        # 統一易讀檔名：「原檔名_人聲.mp3」／「原檔名_背景BGM.mp3」
        # （audio-separator 預設會把模型檔名接在後面，且會把 sdr_12.9755 的小數點誤當副檔名截斷）
        preset_obj = PRESET_BY_KEY.get(job.preset_key)
        if not (preset_obj and preset_obj.is_multi_stem and not job.custom_model_filename.strip()):
            vocals_p = _rename_stem_friendly(vocals_p, job.input_path.stem, "人聲", out_files)
            inst_p = _rename_stem_friendly(inst_p, job.input_path.stem, "背景BGM", out_files)

        # 後處理 1：原畫面無損回封為純人聲／純伴奏 MP4
        if is_video and job.remux_video_vocals and vocals_p and vocals_p.is_file():
            if progress_cb:
                progress_cb(94, tr_log("回封純人聲影片..."))
            dst_mp4 = job.output_dir / f"{job.input_path.stem}_純人聲.mp4"
            _remux_video_with_audio(job.input_path, vocals_p, dst_mp4)
            extra_outputs.append(dst_mp4)
            if log_cb:
                log_cb(tr_log(f"[影片回封] 已輸出純人聲影片：{dst_mp4.name}"))

        if is_video and job.remux_video_inst and inst_p and inst_p.is_file():
            if progress_cb:
                progress_cb(96, tr_log("回封純伴奏影片..."))
            dst_mp4 = job.output_dir / f"{job.input_path.stem}_純伴奏.mp4"
            _remux_video_with_audio(job.input_path, inst_p, dst_mp4)
            extra_outputs.append(dst_mp4)
            if log_cb:
                log_cb(tr_log(f"[影片回封] 已輸出純伴奏影片：{dst_mp4.name}"))

        # 後處理 2：自訂 dB 混音（例如人聲 +2dB、背景 -12dB）
        if job.export_remix and vocals_p and vocals_p.is_file() and inst_p and inst_p.is_file():
            if progress_cb:
                progress_cb(98, tr_log("合成自訂音量混音..."))
            ext = "." + job.output_format.lower()
            v_tag = f"V{job.remix_vocals_db:+.0f}dB"
            i_tag = f"B{job.remix_inst_db:+.0f}dB"
            mix_audio = job.output_dir / f"{job.input_path.stem}_混音_{v_tag}_{i_tag}{ext}"
            _mix_vocals_and_inst(
                vocals_p,
                inst_p,
                mix_audio,
                job.remix_vocals_db,
                job.remix_inst_db,
                job.output_format,
            )
            extra_outputs.append(mix_audio)
            if log_cb:
                log_cb(tr_log(f"[混音輸出] 已輸出混音音檔：{mix_audio.name}"))
            if is_video and job.remix_remux_video:
                mix_mp4 = job.output_dir / f"{job.input_path.stem}_混音_{v_tag}_{i_tag}.mp4"
                _remux_video_with_audio(job.input_path, mix_audio, mix_mp4)
                extra_outputs.append(mix_mp4)
                if log_cb:
                    log_cb(tr_log(f"[影片回封] 已輸出混音影片：{mix_mp4.name}"))

        if progress_cb:
            progress_cb(100, tr_log("完成"))

        return SeparationResult(
            input_path=job.input_path,
            output_files=out_files,
            vocals_path=vocals_p if (vocals_p and vocals_p.is_file()) else None,
            instrumental_path=inst_p if (inst_p and inst_p.is_file()) else None,
            extra_outputs=extra_outputs,
            elapsed_sec=time.time() - t0,
            device_used=str(result_payload.get("device", "")),
        )
    finally:
        temp_ctx.cleanup()
