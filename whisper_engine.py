"""跨顯卡多引擎語音轉錄與 SRT 字幕產生模組（支援 NVIDIA CUDA / AMD・Intel GGML GPU / 多核心 CPU）"""

from __future__ import annotations

import json
import ctypes
import importlib.metadata
from i18n import get_language, t, to_canonical_zh, tr_log, tr_text
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

ENGINE_AUTO = "auto"
ENGINE_FASTER_WHISPER = "faster_whisper"
ENGINE_WHISPER_CPP = "whisper_cpp"
ENGINE_OPENAI_WHISPER = "openai_whisper"
ENGINE_COHERE_2B = "cohere_transcribe_2b"
ENGINE_COHERE_NANO = "cohere_transcribe_nano"

COHERE_ENGINES = (ENGINE_COHERE_2B, ENGINE_COHERE_NANO)
# Cohere Transcribe 2 支援語系（粵語 yue 等未列語系將自動提示並無縫退回 Whisper）
COHERE_SUPPORTED_LANGS = {
    "", "en", "zh", "ja", "ko", "fr", "de", "es", "it", "pt", "nl", "pl", "ar", "vi", "id",
}
COHERE_MIN_SEGMENT_SEC = 4.0

_SENSITIVE_ENV_NAMES = {
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY", "CLIPPER_OPENAI_API_KEY",
    "COHERE_API_KEY", "ANTHROPIC_API_KEY", "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN",
    "HUGGINGFACEHUB_API_TOKEN",
}


def _is_local_only_privacy_enabled() -> bool:
    """回傳行程級「🔒 僅本機模式」是否啟用。"""
    return os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"


def _terminate_process_tree(proc: subprocess.Popen[Any], wait_sec: float = 3.0) -> None:
    """優雅終止子行程；逾時未結束時以 taskkill /F /T（Windows）與 kill() 補刀，防止孤兒行程殘留。"""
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
                        creationflags=subprocess.CREATE_NO_WINDOW,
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


def _sanitized_subprocess_env() -> Dict[str, str]:
    """ASR worker／模型安裝程序不繼承主程式的 API 與存取 Token；強制注入 UTF-8，僅本機模式時注入離線旗標。"""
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
    return env

# 轉錄引擎清單：預設「自動適配」置頂，其次為常用 faster-whisper，再列 Cohere Transcribe 2（2B / 450M）與其餘引擎
_BUILTIN_ENGINE_LABEL_TO_KEY: Dict[str, str] = {
    "自動適配（依硬體挑最快 Whisper）": ENGINE_AUTO,
    "faster-whisper（N卡 / CPU）": ENGINE_FASTER_WHISPER,
    "Cohere Transcribe 2 (2B)": ENGINE_COHERE_2B,
    "Cohere Transcribe 2 Nano (450M)": ENGINE_COHERE_NANO,
    "本機 GGML（全顯卡 .bin）": ENGINE_WHISPER_CPP,
    "openai-whisper（備援）": ENGINE_OPENAI_WHISPER,
}
ENGINE_LABEL_TO_KEY: Dict[str, str] = dict(_BUILTIN_ENGINE_LABEL_TO_KEY)
ENGINE_KEY_TO_LABEL: Dict[str, str] = {v: k for k, v in ENGINE_LABEL_TO_KEY.items()}


def sync_custom_asr_engines() -> Dict[str, str]:
    """將 custom_asr_models.json 中使用者自行安裝的跨世代模型同步至全域引擎對照表"""
    new_l2k = dict(_BUILTIN_ENGINE_LABEL_TO_KEY)
    try:
        from custom_asr import load_custom_asr_models

        for cm in load_custom_asr_models():
            lbl = cm.engine_label
            if lbl in new_l2k:
                lbl = f"{lbl} ({cm.slug()})"
            new_l2k[lbl] = cm.model_id
    except Exception:
        pass
    ENGINE_LABEL_TO_KEY.clear()
    ENGINE_LABEL_TO_KEY.update(new_l2k)
    ENGINE_KEY_TO_LABEL.clear()
    ENGINE_KEY_TO_LABEL.update({v: k for k, v in new_l2k.items()})
    return ENGINE_LABEL_TO_KEY


sync_custom_asr_engines()


def _resolve_asr_engine_key(label: Any) -> str:
    """將介面轉錄引擎下拉選單顯示文字（含四語翻譯與自訂模型）還原為標準 ASR 引擎鍵值。"""
    raw = str(label or "").strip()
    if not raw:
        return ENGINE_AUTO
    if raw in ENGINE_LABEL_TO_KEY:
        return ENGINE_LABEL_TO_KEY[raw]
    if raw in ENGINE_KEY_TO_LABEL:
        return raw
    canon = to_canonical_zh(raw)
    if canon in ENGINE_LABEL_TO_KEY:
        return ENGINE_LABEL_TO_KEY[canon]
    for k_lbl, k_id in ENGINE_LABEL_TO_KEY.items():
        if tr_text(k_lbl) == raw:
            return k_id
    return ENGINE_AUTO


def _is_known_asr_engine_label(label: Any) -> bool:
    """判斷下拉選單顯示文字（含四語翻譯）是否仍對應目前註冊的有效轉錄引擎。"""
    raw = str(label or "").strip()
    if not raw:
        return False
    if raw in ENGINE_LABEL_TO_KEY or raw in ENGINE_KEY_TO_LABEL:
        return True
    if to_canonical_zh(raw) in ENGINE_LABEL_TO_KEY:
        return True
    return any(tr_text(k_lbl) == raw for k_lbl in ENGINE_LABEL_TO_KEY)


FASTER_WHISPER_MODELS: List[str] = [
    "large-v3-turbo",
    "large-v2",
    "large-v3",
    "medium",
    "small",
    "base",
]

LANGUAGE_LABEL_TO_CODE: Dict[str, str] = {
    "自動偵測": "",
    "中文 (zh)": "zh",
    "日文 (ja)": "ja",
    "英文 (en)": "en",
    "韓文 (ko)": "ko",
    "粵語 (yue)": "yue",
    "印尼文 (id)": "id",
    "德文 (de)": "de",
    "法文 (fr)": "fr",
}
LANGUAGE_CODE_TO_LABEL: Dict[str, str] = {v: k for k, v in LANGUAGE_LABEL_TO_CODE.items()}


def _resolve_asr_lang_code(label: Any) -> str:
    """將介面原語言下拉選單顯示文字（含四語翻譯）還原為標準語系代碼。"""
    raw = str(label or "").strip()
    if not raw:
        return ""
    if raw in LANGUAGE_LABEL_TO_CODE:
        return LANGUAGE_LABEL_TO_CODE[raw]
    if raw in LANGUAGE_CODE_TO_LABEL:
        return raw
    canon = to_canonical_zh(raw)
    if canon in LANGUAGE_LABEL_TO_CODE:
        return LANGUAGE_LABEL_TO_CODE[canon]
    for k_lbl, k_code in LANGUAGE_LABEL_TO_CODE.items():
        if tr_text(k_lbl) == raw:
            return k_code
    return ""


TARGET_LANG_NONE = "none"
TARGET_LANG_LABEL_TO_CODE: Dict[str, str] = {
    "不翻譯（保持原語言）": TARGET_LANG_NONE,
    "繁體中文（台灣）": "zh-TW",
    "簡體中文": "zh-CN",
    "日文（日本語）": "ja",
    "英文（English）": "en",
    "韓文（한국어）": "ko",
    "粵語（廣東話）": "yue",
    "印尼文（Bahasa Indonesia）": "id",
    "德文（Deutsch）": "de",
    "法文（Français）": "fr",
}
TARGET_LANG_CODE_TO_LABEL: Dict[str, str] = {v: k for k, v in TARGET_LANG_LABEL_TO_CODE.items()}

_TARGET_LANG_PROMPT_DESC: Dict[str, str] = {
    "zh-TW": "台灣繁體中文（使用台灣慣用語與自然口語，不可出現簡體字）",
    "zh-CN": "中國大陸簡體中文（使用簡體字與自然口語）",
    "ja": "自然流暢的日文（日本語、VTuber 實況口語風格）",
    "en": "Natural conversational English suitable for VTuber clip subtitles",
    "ko": "自然流暢的韓文（한국어、實況口語風格）",
    "yue": "道地香港繁體粵語（廣東話實況口語字幕，可使用常見粵語字如 喺、唔、佢、啲、咁、咗，一律使用繁體字、不可出現簡體字）",
    "id": "自然流暢的印尼文（Bahasa Indonesia、輕鬆口語風格）",
    "de": "Natürliches, umgangssprachliches Deutsch für Livestream-Untertitel",
    "fr": "Français naturel et courant adapté aux sous-titres de stream",
    "auto_proofread": "保持每句原本的語言（切勿跨語翻譯，僅修正同音錯字、人名誤植與標點符號）",
}

GGML_MODELS_DOWNLOAD_URL = "https://huggingface.co/ggerganov/whisper.cpp/tree/main"
GGML_MODELS_RESOLVE_BASE = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main"
COHERE_MODELS_REPO_URL = "https://huggingface.co/CohereLabs/cohere-transcribe-2.0"
GGML_RECOMMENDED_MODELS: List[Tuple[str, str, str]] = [
    (
        "ggml-medium.bin",
        "約 1.5 GB",
        "【綜合首選】速度與準度最均衡，多數 4~8GB 顯卡／筆電內顯都能順跑",
    ),
    (
        "ggml-large-v2.bin",
        "約 2.9 GB",
        "【最高精準】字準最高、抗幻覺最穩（適合顯存 >= 8GB 且追求少改錯字）",
    ),
    (
        "ggml-small.bin",
        "約 466 MB",
        "【輕量快速】檔案小、秒開秒轉（適合老電腦或純 CPU 環境）",
    ),
]

_MODEL_CACHE: Dict[Tuple[str, ...], Any] = {}
_MODEL_LOCK = threading.Lock()
_CUDA_DLL_DIRECTORY_HANDLES: List[Any] = []
_CUDA_DLL_DIRECTORY_PATHS: set[str] = set()
_CT2_DLL_SCAN_CACHE: Dict[Tuple[Any, ...], Dict[str, List[str]]] = {}
_CT2_DLL_SCAN_LOCK = threading.Lock()
_CT2_ASCII_PATTERNS = {
    "cublas": re.compile(rb"(?i)cublas64_(\d+)\.dll"),
    "cudnn": re.compile(rb"(?i)cudnn(?:_[a-z0-9_]+)?64_(\d+)\.dll"),
}
_CT2_WIDE_PATTERNS = {
    kind: re.compile(
        b"\\x00".join(
            bytes((byte,))
            for byte in (pat.pattern[4:] if pat.pattern.startswith(b"(?i)") else pat.pattern)
        ),
        re.IGNORECASE,
    )
    for kind, pat in _CT2_ASCII_PATTERNS.items()
}


def _scan_ctranslate2_runtime_dll_references(binary_dir: Optional[Path] = None) -> Dict[str, List[str]]:
    """Read CUDA DLL names embedded in CTranslate2's Windows binaries without extra packages."""
    if binary_dir is None:
        try:
            import importlib.util
            module_spec = importlib.util.find_spec("ctranslate2")
            if module_spec and module_spec.origin:
                binary_dir = Path(module_spec.origin).resolve().parent
        except (ImportError, OSError, ValueError):
            binary_dir = None
    if binary_dir is None or not Path(binary_dir).is_dir():
        return {"cublas": [], "cudnn": []}
    resolved_dir = Path(binary_dir).resolve()
    try:
        binaries = sorted(
            (path for path in resolved_dir.iterdir() if path.suffix.lower() in (".dll", ".pyd")),
            key=lambda p: p.name.lower(),
        )
    except OSError:
        binaries = []
    sig_items: List[Tuple[str, int, int]] = []
    for path in binaries:
        try:
            st = path.stat()
            sig_items.append((path.name, int(st.st_size), int(st.st_mtime_ns)))
        except OSError:
            continue
    cache_key: Tuple[Any, ...] = (str(resolved_dir), tuple(sig_items))
    with _CT2_DLL_SCAN_LOCK:
        cached = _CT2_DLL_SCAN_CACHE.get(cache_key)
        if cached is not None:
            return {"cublas": list(cached["cublas"]), "cudnn": list(cached["cudnn"])}

        found: Dict[str, set[str]] = {"cublas": set(), "cudnn": set()}
        chunk_size = 2 * 1024 * 1024
        overlap = 128
        for path in binaries:
            try:
                with path.open("rb") as fh:
                    tail = b""
                    while True:
                        raw = fh.read(chunk_size)
                        if not raw:
                            break
                        data = tail + raw
                        data_lower = data.lower()
                        has_ascii = (b"cublas64_" in data_lower) or (b"cudnn" in data_lower)
                        has_wide = (b"c\x00u\x00b\x00l\x00a\x00s\x00" in data_lower) or (b"c\x00u\x00d\x00n\x00n\x00" in data_lower)
                        if has_ascii:
                            for kind, pattern in _CT2_ASCII_PATTERNS.items():
                                for match in pattern.finditer(data):
                                    found[kind].add(match.group(1).decode("ascii"))
                        if has_wide:
                            for kind, wide_pattern in _CT2_WIDE_PATTERNS.items():
                                for match in wide_pattern.finditer(data):
                                    _start, end = match.span()
                                    if end < len(data) and data[end:end + 1] == b"\x00":
                                        found[kind].add(match.group(1).decode("ascii"))
                        tail = data[-overlap:] if len(data) > overlap else data
                        # 讓出 GIL，避免背景掃描大型 DLL 時阻塞主執行緒 UI
                        time.sleep(0)
            except OSError:
                continue
        result = {key: sorted(values, key=int) for key, values in found.items()}
        _CT2_DLL_SCAN_CACHE[cache_key] = result
        return {"cublas": list(result["cublas"]), "cudnn": list(result["cudnn"])}


def resolve_required_cuda_runtime_spec(
    ctranslate2_version: Optional[str] = None,
    binary_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Resolve NVIDIA DLL and isolated wheel specs, preferring installed binary references."""
    explicit_version = ctranslate2_version is not None
    if not ctranslate2_version:
        try:
            ctranslate2_version = importlib.metadata.version("ctranslate2")
        except importlib.metadata.PackageNotFoundError as exc:
            raise RuntimeError("ctranslate2 is not installed") from exc
    match = re.match(r"^\s*(\d+)\.(\d+)(?:\.(\d+))?", str(ctranslate2_version))
    if not match:
        raise ValueError("Unsupported ctranslate2 version: %s" % ctranslate2_version)
    major, minor = int(match.group(1)), int(match.group(2))
    refs = _scan_ctranslate2_runtime_dll_references(binary_dir) if (binary_dir is not None or not explicit_version) else {"cublas": [], "cudnn": []}
    if refs["cublas"]:
        cuda_major = int(refs["cublas"][-1])
    elif major < 4:
        cuda_major = 11
    elif major == 4:
        cuda_major = 12
    else:
        cuda_major = 13
    if refs["cudnn"]:
        cudnn_major = int(refs["cudnn"][-1])
    elif major < 4 or (major == 4 and minor < 5):
        cudnn_major = 8
    else:
        cudnn_major = 9
    suffix = "cu%d" % cuda_major
    dll_names = [
        "cublas64_%d.dll" % cuda_major,
        "cublasLt64_%d.dll" % cuda_major,
        "cudnn64_%d.dll" % cudnn_major,
        "cudart64_%s.dll" % ("110" if cuda_major == 11 else str(cuda_major)),
    ]
    if cudnn_major >= 9:
        # cuDNN 9 is split into component DLLs; CT2's bundled cudnn64_9.dll
        # shim names these dependencies even when they are not PE import entries.
        dll_names.extend([
            "cudnn_ops64_%d.dll" % cudnn_major,
            "cudnn_cnn64_%d.dll" % cudnn_major,
            "cudnn_adv64_%d.dll" % cudnn_major,
            "cudnn_graph64_%d.dll" % cudnn_major,
        ])
    packages = [
        "nvidia-cublas-%s" % suffix,
        "nvidia-cudnn-%s>=%d,<%d" % (suffix, cudnn_major, cudnn_major + 1),
        "nvidia-cuda-runtime-%s" % suffix,
    ]
    if cuda_major >= 12:
        dll_names.append("nvJitLink_%d0_0.dll" % cuda_major)
        packages.append("nvidia-nvjitlink-%s" % suffix)
    return {
        "ctranslate2_version": str(ctranslate2_version),
        "cuda_major": cuda_major,
        "cudnn_major": cudnn_major,
        "dll_names": dll_names,
        "cublas_package": "nvidia-cublas-%s" % suffix,
        "cudnn_package": "nvidia-cudnn-%s>=%d,<%d" % (suffix, cudnn_major, cudnn_major + 1),
        "runtime_package": "nvidia-cuda-runtime-%s" % suffix,
        "nvjitlink_package": "nvidia-nvjitlink-%s" % suffix,
        "packages": packages,
        "source": "binary" if refs["cublas"] or refs["cudnn"] else "version_fallback",
        "binary_references": refs,
    }


def _register_cuda_dll_directories(project_root: Optional[Path] = None) -> List[str]:
    """Register isolated NVIDIA wheels first, then existing environment DLL folders."""
    registered: List[str] = []
    add_dir = getattr(os, "add_dll_directory", None)
    root = Path(project_root) if project_root is not None else Path(__file__).resolve().parent
    candidates: List[Path] = []
    isolated_root = root / "bin" / "cuda_runtime" / "nvidia"
    try:
        candidates.extend(sorted(isolated_root.glob("*/bin")))
    except OSError:
        pass
    for entry in sys.path:
        try:
            nvidia_root = Path(entry) / "nvidia"
            if not nvidia_root.is_dir():
                continue
            candidates.extend(sorted(nvidia_root.glob("*/bin")))
        except (OSError, RuntimeError):
            continue
    unique: List[Path] = []
    for path in candidates:
        try:
            key = str(path.resolve()).lower()
        except OSError:
            continue
        if key in _CUDA_DLL_DIRECTORY_PATHS or not path.is_dir():
            continue
        _CUDA_DLL_DIRECTORY_PATHS.add(key)
        unique.append(path)
        if add_dir is not None:
            try:
                _CUDA_DLL_DIRECTORY_HANDLES.append(add_dir(str(path)))
            except (OSError, RuntimeError):
                pass
    if unique:
        old_path = os.environ.get("PATH", "")
        existing = {part.rstrip("\\/").lower() for part in old_path.split(os.pathsep) if part}
        prefix = [str(path) for path in unique if str(path).rstrip("\\/").lower() not in existing]
        if prefix:
            os.environ["PATH"] = os.pathsep.join(prefix + ([old_path] if old_path else []))
        registered = [str(path) for path in unique]
    return registered


def _cuda_visible_device_tokens() -> Optional[List[str]]:
    raw = os.environ.get("CUDA_VISIBLE_DEVICES")
    if raw is None:
        return None
    values = [value.strip() for value in raw.split(",") if value.strip()]
    if not values or any(value.lower() in ("-1", "none", "null", "off", "disabled", "nodevfiles") for value in values):
        return []
    return values


def _has_visible_nvidia_hardware() -> bool:
    visible = _cuda_visible_device_tokens()
    if visible == []:
        return False
    try:
        proc = subprocess.run(
            ["nvidia-smi", "-L"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=3, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if proc.returncode != 0:
            return False
        output = (proc.stdout or b"").decode("utf-8", errors="replace")
        lines = output.splitlines()
        gpu_lines = [line for line in lines if line.strip().lower().startswith("gpu ")]
        if visible is None:
            return bool(gpu_lines)
        for token in visible:
            if token.isdigit() and any(line.lower().startswith("gpu %s:" % token) for line in gpu_lines):
                return True
            if token.lower() in output.lower():
                return True
        return False
    except Exception:
        return False


def get_nvidia_cuda_runtime_status(project_root: Optional[Path] = None) -> Dict[str, Any]:
    """Return GPU visibility, required DLL readiness, missing wheels, and install location."""
    root = Path(project_root) if project_root is not None else Path(__file__).resolve().parent
    _register_cuda_dll_directories(root)
    spec = resolve_required_cuda_runtime_spec()
    directories = [root / "bin" / "cuda_runtime" / "nvidia"]
    directories.extend(Path(entry) / "nvidia" for entry in sys.path)
    found: Dict[str, Path] = {}
    for dll_name in spec["dll_names"]:
        for nvidia_root in directories:
            try:
                matches = list(nvidia_root.glob("*/bin/%s" % dll_name))
            except OSError:
                matches = []
            if matches:
                found[dll_name] = matches[0]
                break
        if dll_name not in found and os.name == "nt":
            try:
                ctypes.WinDLL(dll_name)
                found[dll_name] = Path(dll_name)
            except (AttributeError, OSError):
                pass
        if dll_name in found and os.name == "nt":
            try:
                ctypes.WinDLL(str(found[dll_name]))
            except (AttributeError, OSError):
                found.pop(dll_name, None)
    missing_packages: List[str] = []
    providers = {
        "cublas": spec["cublas_package"],
        "cudnn": spec["cudnn_package"].split(">=")[0],
        "cudart": spec["runtime_package"],
        "nvjitlink": spec["nvjitlink_package"],
    }
    for dll_name in spec["dll_names"]:
        if dll_name in found:
            continue
        lower_name = dll_name.lower()
        package = providers["cudnn"] if lower_name.startswith("cudnn") else (
            providers["cudart"] if lower_name.startswith("cudart") else (
                providers["nvjitlink"] if lower_name.startswith("nvjitlink") else providers["cublas"]
            )
        )
        if package not in missing_packages:
            missing_packages.append(package)
    in_bin = bool(found) and all(
        str(path).lower().startswith(str(root / "bin" / "cuda_runtime").lower())
        for path in found.values()
    )
    gpu = _has_visible_nvidia_hardware()
    return {
        "has_nvidia": gpu,
        "cuda_visible": _cuda_visible_device_tokens() != [],
        "runtime_ready": not missing_packages,
        "missing_dlls": [name for name in spec["dll_names"] if name not in found],
        "missing_packages": missing_packages,
        "installed_in_bin": in_bin,
        "ctranslate2_version": spec["ctranslate2_version"],
        "spec": spec,
    }


def install_cuda_runtime(
    project_root: Optional[Path] = None,
    *,
    local_only: bool = False,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """Install matching NVIDIA wheels under bin/cuda_runtime, never into the main venv."""
    if local_only or _is_local_only_privacy_enabled():
        raise RuntimeError(t("cuda_runtime.local_only_blocked"))
    root = Path(project_root) if project_root is not None else Path(__file__).resolve().parent
    target = root / "bin" / "cuda_runtime"
    spec = resolve_required_cuda_runtime_spec()
    command = [
        sys.executable, "-m", "pip", "install", "--upgrade", "--no-deps",
        "--target", str(target),
    ] + list(spec["packages"])
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    if progress_cb:
        progress_cb(0.0, t("cuda_runtime.install_start"))
    if log_cb:
        log_cb("$ " + " ".join(command))
    proc: Optional[subprocess.Popen[str]] = None
    try:
        proc = subprocess.Popen(
            command, cwd=str(root), env=_sanitized_subprocess_env(),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
            bufsize=1, creationflags=creationflags,
        )
        last_line = ""
        last_pct = 0.0
        from progress_utils import extract_progress_percent, is_transient_progress_line
        if proc.stdout is not None:
            for raw_line in proc.stdout:
                line = raw_line.rstrip()
                if line:
                    last_line = line
                    is_prog = is_transient_progress_line(line)
                    if log_cb and not is_prog:
                        log_cb(line)
                    if progress_cb:
                        pct = extract_progress_percent(line)
                        if pct is not None:
                            last_pct = max(last_pct, min(95.0, pct))
                            progress_cb(last_pct, line)
                        elif not is_prog:
                            progress_cb(last_pct, line)
        try:
            return_code = proc.wait(timeout=600)
        except TypeError:
            return_code = proc.wait()
    except Exception:
        if progress_cb:
            progress_cb(0.0, t("cuda_runtime.install_failed"))
        raise
    finally:
        if proc is not None:
            try:
                stdout_obj = getattr(proc, "stdout", None)
                close_fn = getattr(stdout_obj, "close", None)
                if callable(close_fn):
                    close_fn()
            except Exception:
                pass
            poll_fn = getattr(proc, "poll", None)
            if callable(poll_fn) and poll_fn() is None:
                _terminate_process_tree(proc)
    if return_code != 0:
        message = t("cuda_runtime.pip_failed")
        if last_line:
            message += "\n" + last_line
        if progress_cb:
            progress_cb(0.0, t("cuda_runtime.install_failed"))
        raise RuntimeError(message)
    _register_cuda_dll_directories(root)
    with _MODEL_LOCK:
        _MODEL_CACHE.clear()
    status = get_nvidia_cuda_runtime_status(root)
    if not status.get("runtime_ready"):
        missing = ", ".join(status.get("missing_dlls") or [])
        raise RuntimeError(t("cuda_runtime.pip_failed") + ("\n" + missing if missing else ""))
    if progress_cb:
        progress_cb(100.0, t("cuda_runtime.install_complete"))
    return status


def is_cuda_runtime_load_error(exc: BaseException) -> bool:
    """Return true only for CUDA runtime/DLL load failures, not arbitrary model errors."""
    msg = str(exc).lower()
    markers = (
        "cublas64_", "cublaslt", "cudnn", "libcudart", "cudart64",
        "cuda_error", "cuda error", "cuda driver", "cuda runtime", "cannot load cuda",
        "failed to load cuda", "could not load cuda", "cuda dll", "no cuda device",
    )
    return any(marker in msg for marker in markers) and any(
        token in msg for token in ("not found", "cannot be loaded", "failed", "load", "unavailable", "error")
    )


def _normalize_whisper_device(device: str) -> str:
    value = str(device or "auto").strip().lower()
    return value if value in ("auto", "cuda", "cpu") else "auto"
_SRT_TIME_RE = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
)

# 已知 Whisper 訓練集無人聲／純音樂經典幻覺正則（不分大小寫）
_HALLUCINATION_PATTERNS = [
    re.compile(r"zither\s*harp", re.IGNORECASE),
    re.compile(r"j\.?\s*chong", re.IGNORECASE),
    re.compile(r"amara\.org", re.IGNORECASE),
    re.compile(r"(subtitles?|transcribed|captioned)\s+by\b", re.IGNORECASE),
    re.compile(r"thank\s+you\s+for\s+watching", re.IGNORECASE),
    re.compile(r"please\s+subscribe", re.IGNORECASE),
    re.compile(r"^\s*(字幕|翻譯|校對|聽打|後期|製作|出品|提供)\s*[:：]", re.IGNORECASE),
    re.compile(r"(請不吝點讚|點讚訂閱|訂閱轉發|打賞支持|明鏡與點點|李宗盛|字幕組|字幕提供|字幕由)"),
    re.compile(r"^\s*(謝謝收看|感謝收看|感謝觀看|謝謝觀看|謝謝大家觀看|ご視聴ありがとうございました|mbc\s*뉴스)[。！!.~\s]*$", re.IGNORECASE),
    re.compile(r"^\s*[\[\(（【]?\s*(music|bgm|applause|laughter|silence|音樂|掌聲|靜音|無人聲|純音樂)\s*[\]\)）】]?\s*$", re.IGNORECASE),
    re.compile(r"^[\s♪♫♬♩🎵🎶\.。,，!！?？~～\-—_]+$"),
]


def is_hallucination_text(text: str) -> bool:
    """判斷單句字幕是否為 Whisper 常見無人聲／純音樂幻覺"""
    t = (text or "").strip()
    if not t:
        return True
    for pat in _HALLUCINATION_PATTERNS:
        if pat.search(t):
            return True
    return False


def filter_hallucination_segments(
    segments: Sequence[SrtSegment],
    *,
    log: Optional[Callable[[str], None]] = None,
    allow_song_repeats: bool = False,
) -> List[SrtSegment]:
    """清除已知幻覺句、異常空碎段與連續重複鬼打牆字幕"""
    cleaned: List[SrtSegment] = []
    removed = 0
    repeat_run = 0
    last_norm = ""
    max_repeat_run = 5 if allow_song_repeats else 2

    for seg in segments:
        txt = (seg.text or "").strip()
        if is_hallucination_text(txt):
            removed += 1
            continue
        # 過濾極短純雜訊（< 0.08s 且僅 1 字）
        if (seg.end_sec - seg.start_sec) < 0.08 and len(txt) <= 1:
            removed += 1
            continue
        norm = re.sub(r"[\s，。！？,.!?]+", "", txt).lower()
        if norm and norm == last_norm:
            repeat_run += 1
            if repeat_run >= max_repeat_run:
                # 一般模式連續出現第 3 次起、含唱歌防漏句模式連續出現第 6 次起自動濾除
                removed += 1
                continue
        else:
            repeat_run = 0
            last_norm = norm
        cleaned.append(SrtSegment(seg.start_sec, max(seg.start_sec + 0.1, seg.end_sec), txt))

    if removed > 0 and log:
        log(tr_log(f"[防幻覺過濾] 已自動清除 {removed} 條無人聲幻覺／重複字幕。"))
    return cleaned


@dataclass
class SrtSegment:
    """單條 SRT 字幕片段"""

    start_sec: float
    end_sec: float
    text: str


def format_srt_timestamp(sec: float) -> str:
    """將秒數轉為標準 SRT 時間碼 HH:MM:SS,mmm"""
    sec = max(0.0, float(sec))
    total_ms = int(round(sec * 1000.0))
    ms = total_ms % 1000
    total_s = total_ms // 1000
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _parse_srt_ts(h: str, m: str, s: str, ms: str) -> float:
    ms_val = int(ms.ljust(3, "0")[:3])
    return int(h) * 3600.0 + int(m) * 60.0 + int(s) + (ms_val / 1000.0)


def parse_srt_text(content: str) -> List[SrtSegment]:
    """將 SRT 純文字解析為 SrtSegment 清單"""
    segments: List[SrtSegment] = []
    cur_start: Optional[float] = None
    cur_end: Optional[float] = None
    buf: List[str] = []

    def _flush() -> None:
        nonlocal cur_start, cur_end, buf
        if cur_start is not None and cur_end is not None and buf:
            txt = "\n".join(buf).strip()
            if txt:
                segments.append(SrtSegment(cur_start, max(cur_start + 0.1, cur_end), txt))
        cur_start = None
        cur_end = None
        buf = []

    for raw in content.splitlines():
        line = raw.strip().lstrip("\ufeff")
        if not line:
            _flush()
            continue
        m = _SRT_TIME_RE.search(line)
        if m:
            _flush()
            cur_start = _parse_srt_ts(m.group(1), m.group(2), m.group(3), m.group(4))
            cur_end = _parse_srt_ts(m.group(5), m.group(6), m.group(7), m.group(8))
            continue
        if cur_start is None:
            continue
        buf.append(line)
    _flush()
    return segments


def make_unique_srt_path(base_path: Path) -> Path:
    """若同名 SRT 已存在，自動加上編號 (2), (3)... 絕不覆蓋已產出的字幕檔"""
    if not base_path.exists():
        return base_path
    stem = base_path.stem
    suffix = base_path.suffix or ".srt"
    parent = base_path.parent
    idx = 2
    while True:
        cand = parent / f"{stem} ({idx}){suffix}"
        if not cand.exists():
            return cand
        idx += 1


_JP_KANA_RE = re.compile(r"[\u3040-\u30ff]")


def _convert_chinese_script(text: str, script: str) -> str:
    """依指定字體轉換中文：'zh-TW' 轉台灣繁體、'zh-CN' 轉簡體（支援 opencc / zhconv，自動保護日文不誤改）"""
    if not text or script not in ("zh-TW", "zh-CN"):
        return text
    # 若該句含日文平假名／片假名，屬日文句子，避免誤改日文漢字
    if _JP_KANA_RE.search(text):
        return text
    try:
        import opencc  # type: ignore

        cfg = "s2twp" if script == "zh-TW" else "tw2sp"
        return str(opencc.OpenCC(cfg).convert(text))
    except Exception:
        pass
    try:
        import zhconv  # type: ignore

        target = "zh-tw" if script == "zh-TW" else "zh-cn"
        return str(zhconv.convert(text, target))
    except Exception:
        return text


def write_segments_to_srt(
    segments: Sequence[SrtSegment],
    out_path: Path,
    *,
    to_traditional: bool = True,
    target_script: str = "",
) -> Path:
    """將字幕片段輸出為標準 UTF-8（含 BOM）SRT 檔，確保 Windows / DaVinci / PR 不亂碼"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    eff_script = target_script if target_script in ("zh-TW", "zh-CN") else ("zh-TW" if to_traditional else "")
    blocks: List[str] = []
    idx = 1
    for seg in segments:
        txt = _convert_chinese_script((seg.text or "").strip(), eff_script)
        if not txt:
            continue
        s_str = format_srt_timestamp(seg.start_sec)
        e_str = format_srt_timestamp(max(seg.start_sec + 0.1, seg.end_sec))
        blocks.append(f"{idx}\n{s_str} --> {e_str}\n{txt}\n")
        idx += 1
    out_path.write_text("\n".join(blocks), encoding="utf-8-sig")
    return out_path


def _parse_translation_json(raw_text: str, expected_count: int) -> Optional[Dict[int, str]]:
    """從 LLM 回應中強健擷取 {序號: 譯文} 對照表"""
    s = (raw_text or "").strip()
    if "```" in s:
        m = re.search(r"```(?:json)?\s*([\s\S]*?)```", s)
        if m:
            s = m.group(1).strip()
    start_b = s.find("{")
    end_b = s.rfind("}")
    if start_b != -1 and end_b > start_b:
        try:
            obj = json.loads(s[start_b : end_b + 1])
            if isinstance(obj, dict):
                out: Dict[int, str] = {}
                for k, v in obj.items():
                    if str(k).strip().isdigit() and isinstance(v, str):
                        out[int(str(k).strip())] = v.strip()
                if out:
                    return out
        except Exception:
            pass
    # 備援：解析 "1: 譯文" 或 "[1] 譯文" 逐行格式
    line_map: Dict[int, str] = {}
    for ln in s.splitlines():
        m2 = re.match(r"^\s*[\[\(]?(\d+)[\]\)]?\s*[:：\.\-]\s*(.+?)\s*$", ln)
        if m2:
            idx = int(m2.group(1))
            if 1 <= idx <= expected_count + 5:
                line_map[idx] = m2.group(2).strip()
    return line_map or None


_GLOSSARY_LANG_TAG_RE = re.compile(r"^(.+?)\[([A-Za-z\-]{2,8})\]$")


def parse_glossary_entries(
    raw_terms: Sequence[str],
    target_lang: str = "",
    *,
    strict_lang_only: bool = False,
) -> Tuple[List[str], List[Tuple[str, str]]]:
    """
    解析專名詞庫條目（支援指定目標語言）：
    - 純詞彙（如 '灰妲'）→ 加入語音辨識提詞清單
    - 通用對照（如 '灰妲=Da'）→ 所有目標語言皆套用（strict_lang_only=True 時略過，避免把外語通用詞套到中文原文）
    - 指定語言對照（如 '灰妲[en]=Da'、'甚麼[zh-TW]=什麼'）→ 僅在對應 target_lang 時套用，絕不串語言！
    """
    asr_terms: List[str] = []
    trans_pairs: List[Tuple[str, str]] = []
    seen_asr = set()
    seen_pair = set()
    eff_target = (target_lang or "").strip().lower()

    for item in raw_terms:
        s = (item or "").strip()
        if not s:
            continue
        sep = "=" if "=" in s else ("＝" if "＝" in s else ("->" if "->" in s else ""))
        if sep:
            left, right = s.split(sep, 1)
            l_raw, r_s = left.strip(), right.strip()
            pair_lang = ""
            m_tag = _GLOSSARY_LANG_TAG_RE.match(l_raw)
            if m_tag:
                l_s = m_tag.group(1).strip()
                pair_lang = m_tag.group(2).strip().lower()
            else:
                l_s = l_raw
            if l_s and l_s not in seen_asr:
                seen_asr.add(l_s)
                asr_terms.append(l_s)
            if l_s and r_s:
                if strict_lang_only:
                    matched = bool(pair_lang and eff_target and pair_lang == eff_target)
                else:
                    matched = not pair_lang or not eff_target or pair_lang == eff_target
                if matched and (l_s, r_s) not in seen_pair:
                    seen_pair.add((l_s, r_s))
                    trans_pairs.append((l_s, r_s))
        else:
            if s not in seen_asr:
                seen_asr.add(s)
                asr_terms.append(s)
    return asr_terms, trans_pairs


_CJK_TEXT_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\u3400-\u4dbf]")
_SUBTITLE_TRAILING_CJK_PUNCT_RE = re.compile(r"[，。、；]+$")
_SUBTITLE_TRAILING_CJK_AND_COMMA_RE = re.compile(r"[，。、；,]+$")


def strip_subtitle_trailing_punctuation(text: str) -> str:
    """移除影片字幕每行行尾多餘的停頓標點（，。、；與中文行尾半形 ,），完整保留句中逗號、語氣標點、省略號、破折號、成對引號與英文小數點。"""
    if not text:
        return text
    lines = str(text).splitlines()
    cleaned_lines: List[str] = []
    for raw_line in lines:
        line = raw_line.rstrip()
        if not line:
            cleaned_lines.append("")
            continue
        pat = _SUBTITLE_TRAILING_CJK_AND_COMMA_RE if _CJK_TEXT_RE.search(line) else _SUBTITLE_TRAILING_CJK_PUNCT_RE
        line = pat.sub("", line).rstrip()
        cleaned_lines.append(line)
    return "\n".join(cleaned_lines)


def _strip_segments_trailing_punctuation(segments: Sequence[SrtSegment]) -> List[SrtSegment]:
    """對轉錄產出之字幕片段套用確定性行尾停頓標點清理（不影響 lyrics_aligner 原始歌詞）。"""
    out: List[SrtSegment] = []
    for seg in segments:
        txt = strip_subtitle_trailing_punctuation(seg.text)
        if txt.strip():
            out.append(SrtSegment(seg.start_sec, seg.end_sec, txt))
    return out


def apply_text_replacements(
    segments: Sequence[SrtSegment],
    pairs: Sequence[Tuple[str, str]],
) -> List[SrtSegment]:
    """對字幕片段執行確定性單次非遞迴本機習慣換字（長詞優先，絕不發生 A↔B 迴圈或疊加污染）"""
    # 同一個原詞若出現多次，保留先定義者；排序採長詞優先
    mapping: Dict[str, str] = {}
    for s, d in pairs:
        if s and d and s != d and s not in mapping:
            mapping[s] = d
    if not mapping or not segments:
        return list(segments)
    sorted_keys = sorted(mapping.keys(), key=len, reverse=True)
    pattern = re.compile("|".join(re.escape(k) for k in sorted_keys))
    out: List[SrtSegment] = []
    for seg in segments:
        txt = pattern.sub(lambda m: mapping[m.group(0)], seg.text)
        out.append(SrtSegment(seg.start_sec, seg.end_sec, txt))
    return out


_LATIN_WORD_RE = re.compile(r"[A-Za-z]+(?:['’][A-Za-z]+)*")
_HAN_CHAR_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
_KANA_CHAR_RE = re.compile(r"[\u3040-\u30ff]")
_HANGUL_CHAR_RE = re.compile(r"[\uac00-\ud7a3]")
_NORM_STRIP_RE = re.compile(r"[\s\W_]+", re.UNICODE)

# 常見英文句子功能詞與口語動詞，用來區分「未翻英文句」與「專有名詞／品牌名／遊戲標題」
_COMMON_ENGLISH_SENTENCE_WORDS: Set[str] = {
    "i", "you", "we", "they", "he", "she", "it", "me", "us", "them",
    "my", "your", "our", "his", "her", "its", "their",
    "is", "are", "am", "was", "were", "be", "been", "being",
    "have", "has", "had", "do", "does", "did",
    "can", "could", "will", "would", "shall", "should", "may", "might", "must",
    "not", "no", "yes", "yeah", "yep", "nope",
    "the", "a", "an", "this", "that", "these", "those",
    "to", "of", "in", "on", "at", "for", "from", "with", "about", "into",
    "over", "after", "before", "between", "out", "up", "down", "off",
    "and", "or", "but", "so", "because", "if", "when", "while", "where",
    "what", "who", "whom", "which", "why", "how",
    "just", "really", "very", "too", "also", "still", "already", "now", "then",
    "here", "there", "today", "tonight", "tomorrow", "yesterday",
    "going", "gonna", "wanna", "gotta", "think", "know", "want", "like", "love",
    "need", "feel", "look", "see", "watch", "play", "playing", "make", "take",
    "give", "get", "got", "come", "go", "say", "said", "tell", "ask", "try",
    "wait", "let", "lets", "thank", "thanks", "please", "sorry", "hello", "hey",
    "guys", "everyone", "everybody", "welcome", "stream", "chat", "right", "okay",
    "actually", "maybe", "something", "anything", "nothing", "someone",
    "i'm", "you're", "we're", "they're", "it's", "that's", "there's", "here's",
    "don't", "doesn't", "didn't", "can't", "won't", "wouldn't", "shouldn't",
    "isn't", "aren't", "wasn't", "weren't", "let's", "what's", "who's",
}
_TITLE_CONNECTOR_WORDS: Set[str] = {"of", "the", "and", "in", "on", "to", "for", "a", "an", "at", "by"}


def format_segment_index_ranges(indices: Sequence[int]) -> str:
    """將 1-based 句號清單壓縮為可讀區間字串（例如 [41..50] -> '41～50' 或 '41-50'）。"""
    uniq = sorted({int(x) for x in indices if int(x) > 0})
    if not uniq:
        return ""
    lang = get_language()
    range_sep = "～" if lang in ("zh-TW", "ja") else "-"
    item_sep = "、" if lang == "zh-TW" else ", "
    parts: List[str] = []
    start = prev = uniq[0]
    for cur in uniq[1:]:
        if cur == prev + 1:
            prev = cur
        else:
            parts.append(f"{start}" if start == prev else f"{start}{range_sep}{prev}")
            start = prev = cur
    parts.append(f"{start}" if start == prev else f"{start}{range_sep}{prev}")
    return item_sep.join(parts)


def _is_latin_sentence_like(text: str) -> bool:
    """判斷字串中的拉丁字母片段是否像完整英文句子（排除縮寫、短詞與專有名詞／品牌標題）。"""
    words = _LATIN_WORD_RE.findall(text or "")
    if len(words) < 3:
        return False
    latin_chars = sum(len(w.replace("'", "").replace("’", "")) for w in words)
    if latin_chars < 10:
        return False
    lower_words = [w.lower().replace("’", "'") for w in words]
    common_hits = sum(1 for w in lower_words if w in _COMMON_ENGLISH_SENTENCE_WORDS)
    non_title_common_hits = sum(
        1 for w in lower_words if w in _COMMON_ENGLISH_SENTENCE_WORDS and w not in _TITLE_CONNECTOR_WORDS
    )
    all_upper = all(w.isupper() for w in words)
    if all_upper:
        return len(words) >= 4 and non_title_common_hits >= 2
    # 全部首字大寫（或首字大寫夾雜標題介系詞）且詞數 <= 4，若無明顯句子動詞／代名詞則視為專名或標題
    all_title_or_connector = all(
        (w[0].isupper() or w.lower() in _TITLE_CONNECTOR_WORDS) for w in words
    )
    if all_title_or_connector and len(words) <= 4 and non_title_common_hits < 2:
        return False
    if common_hits >= 1:
        return True
    has_lowercase_word = any(w.islower() and len(w) >= 2 for w in words)
    return len(words) >= 4 and has_lowercase_word


def is_suspected_untranslated_segment(
    text: str,
    target_lang: str,
    *,
    source_text: str = "",
    glossary_terms: Optional[Sequence[str]] = None,
) -> bool:
    """
    判斷單句字幕是否「疑似未翻／殘留非目標語言原文」。
    - 目標語系為中文（zh-TW / zh-CN / yue）時，重點偵測大段拉丁字母／英文句段（排除專有名詞、縮寫與品牌名）以及殘留日文假名／韓文諺文。
    - 支援 en / ja / ko / id / de / fr 跨語系殘留偵測，供批次守門與既有 SRT 局部補翻共用。
    """
    txt = (text or "").strip()
    t_lang = (target_lang or "").strip()
    if not txt or not t_lang or t_lang in (TARGET_LANG_NONE, "auto_proofread"):
        return False

    if glossary_terms:
        norm_txt = _NORM_STRIP_RE.sub("", txt).casefold()
        for term in glossary_terms:
            t_clean = _NORM_STRIP_RE.sub("", str(term or "")).casefold()
            if t_clean and norm_txt == t_clean:
                return False

    latin_words = _LATIN_WORD_RE.findall(txt)
    latin_chars = sum(len(w.replace("'", "").replace("’", "")) for w in latin_words)
    han_chars = len(_HAN_CHAR_RE.findall(txt))
    kana_chars = len(_KANA_CHAR_RE.findall(txt))
    hangul_chars = len(_HANGUL_CHAR_RE.findall(txt))

    src = (source_text or "").strip()
    has_src = bool(src)

    if t_lang in ("zh-TW", "zh-CN", "yue"):
        if latin_chars >= 10 and _is_latin_sentence_like(txt):
            latin_ratio = latin_chars / max(1.0, float(latin_chars) + float(han_chars) * 2.2)
            if han_chars == 0 or latin_ratio >= 0.72:
                if not has_src:
                    return True
                src_words = _LATIN_WORD_RE.findall(src)
                src_latin = sum(len(w.replace("'", "").replace("’", "")) for w in src_words)
                if src_latin >= 8 and len(src_words) >= 2:
                    return True
        if kana_chars >= 4 and (kana_chars >= han_chars * 0.4 or kana_chars >= 6):
            if not has_src or len(_KANA_CHAR_RE.findall(src)) >= 2:
                return True
        if hangul_chars >= 4 and hangul_chars > han_chars:
            if not has_src or len(_HANGUL_CHAR_RE.findall(src)) >= 2:
                return True
        if has_src and han_chars == 0 and _is_latin_sentence_like(src):
            if _NORM_STRIP_RE.sub("", txt).casefold() == _NORM_STRIP_RE.sub("", src).casefold():
                return True
        return False

    if t_lang == "en":
        non_latin = han_chars + kana_chars + hangul_chars
        if non_latin >= 4 and latin_chars < 6:
            return True
        return False

    if t_lang == "ja":
        if kana_chars == 0:
            if han_chars == 0 and latin_chars >= 10 and _is_latin_sentence_like(txt):
                return True
            if hangul_chars >= 4:
                return True
            if has_src and han_chars >= 6:
                if _NORM_STRIP_RE.sub("", txt).casefold() == _NORM_STRIP_RE.sub("", src).casefold():
                    return True
        return False

    if t_lang == "ko":
        if hangul_chars == 0:
            if han_chars == 0 and latin_chars >= 10 and _is_latin_sentence_like(txt):
                return True
            if kana_chars >= 4 or han_chars >= 6:
                return True
        return False

    if t_lang in ("id", "de", "fr"):
        non_latin = han_chars + kana_chars + hangul_chars
        if non_latin >= 4 and latin_chars < 6:
            return True
        return False

    return False


def find_untranslated_srt_indices(
    segments: Sequence[SrtSegment],
    target_lang: str,
    *,
    glossary_terms: Optional[Sequence[str]] = None,
) -> List[int]:
    """掃描既有 SRT 片段，回傳所有疑似未翻／殘留原文的 1-based 句號清單。"""
    found: List[int] = []
    for idx, seg in enumerate(segments, start=1):
        if is_suspected_untranslated_segment(
            seg.text,
            target_lang,
            glossary_terms=glossary_terms,
        ):
            found.append(idx)
    return found


def infer_target_lang_from_srt_path(srt_path: Path) -> str:
    """從 SRT 檔名後綴（如 foo.zh-TW.srt、foo.ja (2).srt）推斷目標語言代碼，找不到則回傳空字串。"""
    stem = re.sub(r"\s*\(\d+\)\s*$", "", srt_path.stem.strip())
    if "." not in stem:
        return ""
    cand = stem.rsplit(".", 1)[-1].strip()
    valid_codes = {c.lower(): c for c in TARGET_LANG_CODE_TO_LABEL if c != TARGET_LANG_NONE}
    return valid_codes.get(cand.lower(), "")


def _is_fatal_translation_error(exc: BaseException) -> bool:
    """判斷是否為不可透過縮批重試恢復的致命錯誤（如使用者中止、授權失敗、僅本機模式阻擋）。"""
    if isinstance(exc, urllib.error.HTTPError) and exc.code in (401, 403):
        return True
    msg = str(exc).lower()
    fatal_markers = (
        "api key", "api_key", "unauthorized", "permission_denied", "forbidden",
        "invalid_argument", "unauthenticated", "僅本機", "local-only", "local only",
        "中止字幕翻譯", "cancelled", "canceled",
    )
    return any(tok in msg for tok in fatal_markers)


def _format_batch_issue_reason(*, has_missing: bool, has_suspected: bool, has_call_error: bool) -> str:
    reasons: List[str] = []
    if has_missing:
        reasons.append(t("srt_translate.reason_missing"))
    if has_suspected:
        reasons.append(t("srt_translate.reason_suspected"))
    if has_call_error:
        reasons.append(t("srt_translate.reason_call_error"))
    if not reasons:
        reasons.append(t("srt_translate.reason_missing"))
    sep = "／" if get_language() == "zh-TW" else " / "
    return sep.join(reasons)


def translate_srt_segments(
    segments: Sequence[SrtSegment],
    target_lang: str,
    *,
    provider: str = "gemini",
    model_name: str = "gemini-2.5-flash",
    api_key: str = "",
    base_url: str = "",
    glossary_hint: str = "",
    glossary_pairs: Optional[Sequence[Tuple[str, str]]] = None,
    streamer_memory_prompt: str = "",
    batch_size: int = 40,
    context_window: int = 3,
    initial_context_lines: Optional[Sequence[str]] = None,
    segment_context_overrides: Optional[Dict[int, Sequence[str]]] = None,
    colloquial_style: bool = True,
    style_hint: str = "",
    fallback_models: Optional[Sequence[str]] = None,
    local_only: bool = False,
    cancel_event: Optional[threading.Event] = None,
    log: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    report_out: Optional[Dict[str, Any]] = None,
) -> List[SrtSegment]:
    """
    將字幕片段批次翻譯／校對為指定目標語言（zh-TW / zh-CN / ja / ko / id / en / de / fr / auto_proofread），
    內建「前文滑動視窗參考＋實況口語風格提示＋專有名詞強制對照表＋逐批完整性守門、縮批與第 2 輪保守直譯／備援路由」，
    嚴格保留原句序號與起訖時間軸。
    若提供 report_out 字典，將填入 untranslated_indices / failed_batches / retried_batches / recovered_count /
    conservative_recovered_count 等中繼資訊。
    """
    if not segments or not target_lang or target_lang == TARGET_LANG_NONE:
        if report_out is not None:
            report_out.clear()
            report_out.update({
                "target_lang": target_lang,
                "total_segments": len(segments),
                "untranslated_indices": [],
                "untranslated_ranges": "",
                "failed_batches": [],
                "retried_batches": 0,
                "recovered_count": 0,
                "conservative_recovered_count": 0,
            })
        return list(segments)

    from llm_client import (
        LLM_PROVIDER_GEMINI,
        LLM_PROVIDER_OPENAI,
        _build_genai_client_with_timeout,
        _run_with_daemon_timeout,
        assert_local_only_allowed,
        is_local_only_privacy_enabled,
    )

    is_auto_proofread = (target_lang == "auto_proofread")
    lang_desc = _TARGET_LANG_PROMPT_DESC.get(target_lang, target_lang)
    total = len(segments)
    out: List[SrtSegment] = []
    use_openai = (provider or "gemini").strip().lower() in ("openai", "openai_compat", "ollama")

    eff_local_only = bool(local_only) or is_local_only_privacy_enabled()
    if eff_local_only:
        assert_local_only_allowed(
            LLM_PROVIDER_OPENAI if use_openai else LLM_PROVIDER_GEMINI,
            base_url=base_url,
            model_name=model_name,
            local_only_override=True,
        )

    client = None
    genai_types: Any = None
    if not use_openai:
        if not api_key:
            raise RuntimeError(tr_log("尚未設定 Gemini API Key，請先在主畫面「AI 設定」填入金鑰，或改選「不翻譯」。"))
        from google import genai  # type: ignore

        try:
            from google.genai import types as _g_types  # type: ignore
            genai_types = _g_types
        except Exception:
            genai_types = None
        client = _build_genai_client_with_timeout(genai, api_key, 90.0)

    eff_ctx_window = max(0, min(6, int(context_window)))
    init_ctx_clean: List[str] = [
        str(ln).strip() for ln in (initial_context_lines or ()) if str(ln or "").strip()
    ]
    non_chat_tokens = ("embed", "rerank", "whisper", "tts", "moderation")
    eff_fallback_model = ""
    for raw_fb in (fallback_models or ()):
        cand_m = str(raw_fb or "").strip()
        if not cand_m or cand_m == model_name:
            continue
        if any(tok in cand_m.lower() for tok in non_chat_tokens):
            continue
        if eff_local_only:
            try:
                from llm_client import is_cloud_proxy_model_name

                if is_cloud_proxy_model_name(cand_m):
                    continue
            except Exception:
                pass
        eff_fallback_model = cand_m
        break

    glossary_lines: List[str] = []
    glossary_ref_terms: List[str] = []
    if glossary_pairs:
        if len(glossary_pairs) > 40 and log:
            log(tr_log(f"[警告] 專有名詞對照表共 {len(glossary_pairs)} 組，AI 翻譯 Prompt 僅注入前 40 組（其餘仍由本機規則套用）。"))
        pair_str = "；".join(f"「{src}」必須翻為「{dst}」" for src, dst in glossary_pairs[:40])
        glossary_lines.append(f"【強制專有名詞譯文對照表（最高優先，務必嚴格一致使用）】：{pair_str}")
        for src_t, dst_t in glossary_pairs:
            if src_t:
                glossary_ref_terms.append(src_t)
            if dst_t:
                glossary_ref_terms.append(dst_t)
    if glossary_hint.strip():
        glossary_lines.append(f"專有名詞／主播人名參考（請優先正確拼寫）：{glossary_hint.strip()}")
        for tok in re.split(r"[、,，;；/\n]+", glossary_hint.strip()):
            tok_s = tok.strip()
            if tok_s:
                glossary_ref_terms.append(tok_s)
    if streamer_memory_prompt and streamer_memory_prompt.strip():
        glossary_lines.append(streamer_memory_prompt.strip())
    glossary_block = ("\n".join(glossary_lines) + "\n") if glossary_lines else ""

    clean_style_hint = str(style_hint or "").strip()

    def _collect_context_lines(
        batch_start: int,
        local_first_idx: int = 0,
        resolved_in_batch: Optional[Dict[int, str]] = None,
    ) -> List[str]:
        """收集目標句段前最近 eff_ctx_window 句已譯文作為唯讀參考（不計入輸出句數）。"""
        if eff_ctx_window <= 0:
            return []
        global_idx = batch_start + local_first_idx
        if segment_context_overrides and global_idx in segment_context_overrides:
            override_lines = [
                str(x).strip() for x in segment_context_overrides[global_idx] if str(x or "").strip()
            ]
            if override_lines:
                return override_lines[-eff_ctx_window:]

        collected_rev: List[str] = []
        if resolved_in_batch and local_first_idx > 0:
            for prev_local in range(local_first_idx - 1, -1, -1):
                if len(collected_rev) >= eff_ctx_window:
                    break
                val = str(resolved_in_batch.get(prev_local) or "").strip()
                if val:
                    collected_rev.append(val)
                else:
                    break
        if len(collected_rev) < eff_ctx_window and out:
            need = eff_ctx_window - len(collected_rev)
            for prev_seg in reversed(out[-need:]):
                val = str(prev_seg.text or "").strip()
                if val:
                    collected_rev.append(val)
                    if len(collected_rev) >= eff_ctx_window:
                        break
        if len(collected_rev) < eff_ctx_window and batch_start == 0 and local_first_idx == 0 and init_ctx_clean:
            need = eff_ctx_window - len(collected_rev)
            for val in reversed(init_ctx_clean[-need:]):
                collected_rev.append(val)
                if len(collected_rev) >= eff_ctx_window:
                    break
        collected_rev.reverse()
        return collected_rev[-eff_ctx_window:]

    def _format_context_block(ctx_lines: Sequence[str]) -> str:
        if not ctx_lines:
            return ""
        safe_items = []
        for idx_c, raw_c in enumerate(ctx_lines, start=1):
            sanitized = str(raw_c).replace("{", "（").replace("}", "）").replace("\n", " ").strip()
            if sanitized:
                safe_items.append(f"  - [前句 {idx_c}] {sanitized}")
        if not safe_items:
            return ""
        if is_auto_proofread:
            header = "【前文已校對參考（僅供延續主詞、人稱與語境連貫，嚴禁將前句參考列入輸出 JSON，輸出鍵數須與下方待校對字幕完全一致）】："
        else:
            header = "【前文已譯參考（僅供延續人稱代名詞、主詞與實況語境連貫，嚴禁將前句參考列入輸出 JSON，輸出鍵數須與下方待處理字幕完全一致）】："
        return header + "\n" + "\n".join(safe_items) + "\n"

    def _build_prompt(
        sub_chunk: Sequence[SrtSegment],
        *,
        strict_retry: bool = False,
        conservative_retry: bool = False,
        context_lines: Optional[Sequence[str]] = None,
    ) -> str:
        numbered = {str(i + 1): seg.text for i, seg in enumerate(sub_chunk)}
        context_block = _format_context_block(context_lines or ())
        if conservative_retry:
            retry_note = (
                f"【保守直譯備援模式】前次翻譯仍有外語原文殘留或缺漏；本次請改採保守、忠實直譯策略，"
                f"逐句完整譯為「{lang_desc}」（句中夾雜的非專有名詞外語詞彙亦須完整譯出，嚴禁照抄外語原句或遺漏任何數字鍵名）。\n"
            )
        elif strict_retry:
            retry_note = (
                "【重要重試要求】前次輸出有遺漏鍵值或未翻譯原文；本次請逐句完整翻譯並輸出全部鍵名，嚴禁省略鍵值或直接照抄非專有名詞的外語句子。\n"
            )
        else:
            retry_note = ""

        if is_auto_proofread:
            return (
                "你是專業 VTuber 影片字幕校對師。請對以下 JSON 物件中的每一句字幕進行原文校對：\n"
                f"{glossary_block}{context_block}{retry_note}"
                "規則：\n"
                "1. **嚴格保留每句原本的語言**（日文保持日文、英文保持英文、韓文保持韓文、中文保持繁體中文），絕對不可翻譯成其他語言。\n"
                "2. 原文來自語音辨識（ASR），請結合前後文與專有名詞參考修正同音錯字、人名誤植與語意斷句。\n"
                "3. 嚴格遵守影片字幕風格：每行句尾嚴禁加上逗號（、，）與句號（。），僅保留表達語氣所需的標點（如 ？、！、…、～）。\n"
                "4. 若上方提供了「強制專有名詞譯文對照表」，僅於符合原句語系時套用指定寫法。\n"
                "5. 必須嚴格保留原本的數字鍵名（\"1\", \"2\", ...），不可增減或合併句子。\n"
                "6. 只輸出純 JSON 物件，不要加任何解釋文字。\n\n"
                f"待校對字幕：\n{json.dumps(numbered, ensure_ascii=False)}"
            )

        if conservative_retry:
            style_rule = (
                "5. 以準確完整傳達原意為第一優先，依前文參考維持人稱代名詞與主詞一致，語句自然通順；若原本已是目標語言，請修正同音錯字與語意即可。\n"
            )
        elif colloquial_style:
            extra_style = f"（補充風格：{clean_style_hint}）" if clean_style_hint else ""
            style_rule = (
                "5. 語氣採用自然流暢的 VTuber 實況口語與聊天室互動風格（貼合直播／精華切片節奏，避免生硬書面語或機翻腔，適度保留驚嘆與口語語感但不無中生有），"
                f"並依前文參考維持人稱代名詞（我／你／他／大家）與主詞連貫一致{extra_style}；若原本已是目標語言，請修正同音錯字與語意即可。\n"
            )
        else:
            extra_style = f"（補充風格：{clean_style_hint}）" if clean_style_hint else ""
            style_rule = (
                f"5. 語氣自然流暢、適合影片字幕閱讀，並依前文參考維持代名詞與主詞一致{extra_style}；若原本已是目標語言，請修正同音錯字與語意即可。\n"
            )

        return (
            f"你是專業 VTuber 影片字幕翻譯與校對師。請將以下 JSON 物件中的每一句字幕翻譯／校對為「{lang_desc}」。\n"
            f"{glossary_block}{context_block}{retry_note}"
            "規則：\n"
            "1. 原文可能來自語音辨識（ASR）而含有同音錯字或人名誤植，請先結合整段前後文與專有名詞參考還原正確原意，修正錯字後再自然翻譯。\n"
            "2. 若上方提供了「強制專有名詞譯文對照表」，凡出現對應詞彙或其同音誤植，一律必須嚴格使用指定譯文，不可自行換字。\n"
            "3. 必須嚴格保留原本的數字鍵名（\"1\", \"2\", ...），不可增減或合併句子，亦不可將前文參考句計入輸出。\n"
            "4. 只輸出純 JSON 物件，不要加任何解釋文字。\n"
            f"{style_rule}"
            "6. 嚴格遵守影片字幕風格：每行句尾嚴禁加上逗號（、，）與句號（。），僅保留表達語氣所需的標點（如 ？、！、…、～）。\n\n"
            f"待處理字幕：\n{json.dumps(numbered, ensure_ascii=False)}"
        )

    def _postprocess_text(raw_text: str) -> str:
        txt = str(raw_text or "").strip()
        if target_lang in ("zh-TW", "zh-CN"):
            txt = _convert_chinese_script(txt, target_lang)
        cleaned_t = strip_subtitle_trailing_punctuation(txt)
        return cleaned_t if cleaned_t.strip() else txt

    _retry_markers = ("429", "503", "resource_exhausted", "unavailable", "overloaded", "too many requests", "high demand")

    def _invoke_llm(
        prompt_text: str,
        *,
        temperature: float = 0.2,
        target_model: str = "",
    ) -> str:
        eff_model = (target_model or model_name).strip() or model_name
        eff_temp = max(0.0, min(1.0, float(temperature)))
        raw_resp = ""
        max_retries = 3
        for attempt in range(max_retries + 1):
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError(tr_log("使用者已中止字幕翻譯。"))
            try:
                if use_openai:
                    eff_url = (base_url or "http://localhost:11434/v1").rstrip("/")
                    if not eff_url.endswith("/chat/completions"):
                        eff_url += "/chat/completions"
                    req_body = json.dumps(
                        {
                            "model": eff_model,
                            "messages": [{"role": "user", "content": prompt_text}],
                            "temperature": eff_temp,
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                    headers = {"Content-Type": "application/json; charset=utf-8"}
                    if api_key:
                        headers["Authorization"] = f"Bearer {api_key}"
                    req = urllib.request.Request(eff_url, data=req_body, headers=headers, method="POST")
                    with urllib.request.urlopen(req, timeout=60) as resp:
                        resp_obj = json.loads(resp.read().decode("utf-8", errors="ignore"))
                    raw_resp = str((((resp_obj.get("choices") or [{}])[0]).get("message") or {}).get("content") or "")
                else:
                    assert client is not None

                    def _call_gemini(p_txt: str = prompt_text, m_id: str = eff_model, t_val: float = eff_temp) -> str:
                        if genai_types is not None:
                            try:
                                r = client.models.generate_content(
                                    model=m_id,
                                    contents=p_txt,
                                    config=genai_types.GenerateContentConfig(temperature=t_val),
                                )
                                return str(getattr(r, "text", "") or "")
                            except TypeError:
                                pass
                        r = client.models.generate_content(model=m_id, contents=p_txt)
                        return str(getattr(r, "text", "") or "")

                    try:
                        raw_resp = _run_with_daemon_timeout(
                            _call_gemini,
                            90.0,
                            tr_log(f"Gemini 字幕翻譯逾時（超過 90 秒，模型：{eff_model}）。"),
                        )
                    except TimeoutError as exc:
                        raise RuntimeError(str(exc)) from exc
                break
            except Exception as exc:
                is_transient = False
                if isinstance(exc, urllib.error.HTTPError) and exc.code in (429, 503):
                    is_transient = True
                else:
                    low_err = str(exc).lower()
                    if any(tok in low_err for tok in _retry_markers):
                        is_transient = True
                if is_transient and attempt < max_retries:
                    delay = (2.0 * (2 ** attempt)) + random.uniform(0.2, 0.8)
                    if log:
                        log(tr_log(f"[字幕翻譯] 模型暫時限流或高負載（429/503），{delay:.1f} 秒後進行第 {attempt + 1}/{max_retries} 次退避重試..."))
                    if cancel_event is not None:
                        if cancel_event.wait(timeout=delay):
                            raise RuntimeError(tr_log("使用者已中止字幕翻譯。"))
                    else:
                        time.sleep(delay)
                    continue
                raise
        return raw_resp

    def _evaluate_sub_response(
        sub_segs: Sequence[SrtSegment],
        raw_resp: str,
    ) -> Tuple[Dict[int, str], List[int], List[int]]:
        """驗證單次批次回應：回傳 (通過守門的 local_idx->譯文, 漏鍵索引, 疑似殘留原文索引)。"""
        trans_map = _parse_translation_json(raw_resp, len(sub_segs)) or {}
        ok_map: Dict[int, str] = {}
        missing_idxs: List[int] = []
        suspected_idxs: List[int] = []
        for i, seg in enumerate(sub_segs):
            raw_val = trans_map.get(i + 1)
            if raw_val is None or not str(raw_val).strip():
                missing_idxs.append(i)
                continue
            cand = _postprocess_text(str(raw_val))
            if not cand.strip():
                missing_idxs.append(i)
                continue
            if (not is_auto_proofread) and is_suspected_untranslated_segment(
                cand,
                target_lang,
                source_text=seg.text,
                glossary_terms=glossary_ref_terms,
            ):
                suspected_idxs.append(i)
                continue
            ok_map[i] = cand
        return ok_map, missing_idxs, suspected_idxs

    eff_batch = max(1, int(batch_size))
    untranslated_indices: List[int] = []
    failed_batches: List[Dict[str, Any]] = []
    retried_batches = 0
    recovered_count = 0
    conservative_recovered_count = 0
    max_shrink_rounds = 2
    fallback_model_disabled = False

    for start_i in range(0, total, eff_batch):
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError(tr_log("使用者已中止字幕翻譯。"))
        chunk = segments[start_i : start_i + eff_batch]

        if log:
            log(tr_log(f"[字幕翻譯] 正在翻譯第 {start_i + 1}～{start_i + len(chunk)} / {total} 句 → {TARGET_LANG_CODE_TO_LABEL.get(target_lang, target_lang)}..."))
        if progress_cb:
            pct = min(98.0, 50.0 + (start_i / max(1, total)) * 48.0)
            progress_cb(pct, tr_log(f"翻譯字幕中 {start_i}/{total}..."))

        batch_ctx = _collect_context_lines(start_i, 0, None)
        raw_resp = _invoke_llm(
            _build_prompt(chunk, strict_retry=False, conservative_retry=False, context_lines=batch_ctx),
            temperature=0.2,
            target_model=model_name,
        )
        resolved_map, missing_local, suspected_local = _evaluate_sub_response(chunk, raw_resp)
        missing_set: Set[int] = set(missing_local)
        suspected_set: Set[int] = set(suspected_local)
        had_call_error = False

        pending_local = sorted(missing_set | suspected_set)
        can_shrink_retry = bool(pending_local) and (len(chunk) > 1 or bool(suspected_set))
        if can_shrink_retry:
            retried_batches += 1
            initial_pending_global = [start_i + idx + 1 for idx in pending_local]
            prev_sub_bs = len(chunk)
            chunk_recovered = 0
            eff_max_rounds = 1 if len(chunk) == 1 else max_shrink_rounds
            attempted_sigs: Dict[int, Set[Tuple[int, str, str]]] = {
                idx: {(len(chunk), "normal", model_name)} for idx in pending_local
            }

            retry_round = 1
            while retry_round <= eff_max_rounds and pending_local:
                if cancel_event is not None and cancel_event.is_set():
                    raise RuntimeError(tr_log("使用者已中止字幕翻譯。"))

                # 第 1 輪（chunk > 1）：標準折半縮批重試；
                # 第 2 輪起（或單句殘留重試）：自動切換為保守逐句／微批直譯模式＋低溫（0.05/0.0）＋備援模型路由，避免同參數空轉
                is_conservative = (len(chunk) == 1) or (retry_round >= 2)
                if not is_conservative:
                    half_chunk = max(1, len(chunk) // 2)
                    sub_bs = min(len(pending_local), half_chunk)
                    if sub_bs == len(pending_local) and len(pending_local) > 1 and len(pending_local) == len(chunk):
                        sub_bs = max(1, len(pending_local) // 2)
                    round_temp = 0.15
                    active_retry_model = model_name
                    mode_tag = "strict"
                else:
                    if len(pending_local) <= 4 or retry_round >= 3:
                        sub_bs = 1
                    else:
                        sub_bs = max(1, min(2, max(1, prev_sub_bs // 2)))
                    round_temp = 0.0 if sub_bs == 1 else 0.05
                    active_retry_model = (
                        eff_fallback_model
                        if (eff_fallback_model and not fallback_model_disabled)
                        else model_name
                    )
                    mode_tag = "conservative"

                # 防空轉檢查：過濾掉已經以完全相同 (sub_bs, mode_tag, active_retry_model) 嘗試過的索引
                runnable_local = [
                    idx
                    for idx in pending_local
                    if (sub_bs, mode_tag, active_retry_model) not in attempted_sigs.setdefault(idx, set())
                ]
                if not runnable_local:
                    break
                for idx in runnable_local:
                    attempted_sigs[idx].add((sub_bs, mode_tag, active_retry_model))
                prev_sub_bs = sub_bs

                pending_global = [start_i + idx + 1 for idx in runnable_local]
                reason_txt = _format_batch_issue_reason(
                    has_missing=bool(missing_set),
                    has_suspected=bool(suspected_set),
                    has_call_error=had_call_error,
                )
                if log:
                    if is_conservative:
                        log(
                            t(
                                "srt_translate.conservative_retry_log",
                                ranges=format_segment_index_ranges(pending_global),
                                count=len(runnable_local),
                                reason=reason_txt,
                                sub_batch=sub_bs,
                                model=active_retry_model,
                                round=retry_round,
                                max_rounds=eff_max_rounds,
                            )
                        )
                    else:
                        log(
                            t(
                                "srt_translate.retry_batch_log",
                                ranges=format_segment_index_ranges(pending_global),
                                count=len(runnable_local),
                                reason=reason_txt,
                                sub_batch=sub_bs,
                                round=retry_round,
                                max_rounds=eff_max_rounds,
                            )
                        )

                next_missing: Set[int] = set()
                next_suspected: Set[int] = set()
                round_recovered = 0
                for sub_pos in range(0, len(runnable_local), sub_bs):
                    sub_local_idxs = runnable_local[sub_pos : sub_pos + sub_bs]
                    sub_segs = [chunk[idx] for idx in sub_local_idxs]
                    sub_ctx = _collect_context_lines(start_i, sub_local_idxs[0], resolved_map)
                    sub_prompt = _build_prompt(
                        sub_segs,
                        strict_retry=not is_conservative,
                        conservative_retry=is_conservative,
                        context_lines=sub_ctx,
                    )
                    try:
                        sub_resp = _invoke_llm(
                            sub_prompt,
                            temperature=round_temp,
                            target_model=active_retry_model,
                        )
                    except Exception as retry_exc:
                        if _is_fatal_translation_error(retry_exc) or (cancel_event is not None and cancel_event.is_set()):
                            raise
                        # 若備援模型路由不存在或失敗，記錄原因後自動降級回主模型保守直譯，絕不中斷整批
                        if is_conservative and active_retry_model != model_name:
                            if log:
                                log(
                                    t(
                                        "srt_translate.fallback_model_failed_log",
                                        fallback_model=active_retry_model,
                                        error=str(retry_exc)[:120],
                                        primary_model=model_name,
                                    )
                                )
                            fallback_model_disabled = True
                            active_retry_model = model_name
                            try:
                                for idx in sub_local_idxs:
                                    attempted_sigs[idx].add((sub_bs, mode_tag, model_name))
                                sub_resp = _invoke_llm(
                                    sub_prompt,
                                    temperature=round_temp,
                                    target_model=model_name,
                                )
                            except Exception as primary_exc:
                                if _is_fatal_translation_error(primary_exc) or (cancel_event is not None and cancel_event.is_set()):
                                    raise
                                if log:
                                    log(
                                        t(
                                            "srt_translate.primary_retry_failed_log",
                                            model=model_name,
                                            error=str(primary_exc)[:120],
                                        )
                                    )
                                had_call_error = True
                                next_missing.update(sub_local_idxs)
                                continue
                        else:
                            if log:
                                log(
                                    t(
                                        "srt_translate.shrink_retry_failed_log",
                                        model=active_retry_model,
                                        error=str(retry_exc)[:120],
                                    )
                                )
                            had_call_error = True
                            next_missing.update(sub_local_idxs)
                            continue

                    sub_ok, sub_miss, sub_susp = _evaluate_sub_response(sub_segs, sub_resp)
                    for k_local, val in sub_ok.items():
                        orig_local_idx = sub_local_idxs[k_local]
                        resolved_map[orig_local_idx] = val
                        chunk_recovered += 1
                        round_recovered += 1
                        if is_conservative:
                            conservative_recovered_count += 1
                    for k_local in sub_miss:
                        next_missing.add(sub_local_idxs[k_local])
                    for k_local in sub_susp:
                        next_suspected.add(sub_local_idxs[k_local])

                missing_set = next_missing
                suspected_set = next_suspected
                pending_local = sorted(missing_set | suspected_set)

                # 若第 2 輪因待重試句數較多而用了微批（sub_bs > 1），且本輪已有進展、僅剩 1～3 句頑固殘留，
                # 自動擴充最後一輪逐句（sub_bs=1）保守直譯收尾
                if (
                    retry_round == 2
                    and eff_max_rounds == 2
                    and sub_bs > 1
                    and 1 <= len(pending_local) <= 3
                    and (round_recovered > 0 or not had_call_error)
                ):
                    eff_max_rounds = 3
                retry_round += 1

            recovered_count += chunk_recovered
            if not pending_local and chunk_recovered > 0 and log:
                log(
                    t(
                        "srt_translate.retry_recovered_log",
                        ranges=format_segment_index_ranges(initial_pending_global),
                        recovered=chunk_recovered,
                    )
                )

        batch_failed_global: List[int] = []
        for i, seg in enumerate(chunk):
            if i in resolved_map:
                translated = resolved_map[i]
            else:
                batch_failed_global.append(start_i + i + 1)
                untranslated_indices.append(start_i + i + 1)
                fallback_txt = strip_subtitle_trailing_punctuation(seg.text)
                translated = fallback_txt if fallback_txt.strip() else seg.text
            out.append(SrtSegment(seg.start_sec, seg.end_sec, translated))

        if batch_failed_global:
            reason_summary = _format_batch_issue_reason(
                has_missing=bool(missing_set),
                has_suspected=bool(suspected_set),
                has_call_error=had_call_error,
            )
            failed_ranges = format_segment_index_ranges(batch_failed_global)
            failed_batches.append({
                "start_index": start_i + 1,
                "end_index": start_i + len(chunk),
                "indices": list(batch_failed_global),
                "ranges": failed_ranges,
                "missing_count": len(missing_set),
                "suspected_count": len(suspected_set),
                "reason": reason_summary,
            })
            if log:
                log(
                    t(
                        "srt_translate.batch_failed_warn",
                        ranges=failed_ranges,
                        failed=len(batch_failed_global),
                        total=len(chunk),
                        reason=reason_summary,
                    )
                )

    untranslated_sorted = sorted(set(untranslated_indices))
    untranslated_ranges = format_segment_index_ranges(untranslated_sorted)
    if report_out is not None:
        report_out.clear()
        report_out.update({
            "target_lang": target_lang,
            "total_segments": len(out),
            "untranslated_indices": untranslated_sorted,
            "untranslated_ranges": untranslated_ranges,
            "failed_batches": failed_batches,
            "retried_batches": retried_batches,
            "recovered_count": recovered_count,
            "conservative_recovered_count": conservative_recovered_count,
        })

    if untranslated_sorted and log:
        log(
            t(
                "srt_translate.summary_untranslated_warn",
                count=len(untranslated_sorted),
                total=len(out),
                ranges=untranslated_ranges,
            )
        )
    if progress_cb:
        if untranslated_sorted:
            progress_cb(
                100.0,
                t("srt_translate.progress_done_with_warn", count=len(untranslated_sorted), total=len(out)),
            )
        else:
            progress_cb(100.0, t("srt_translate.progress_done", total=len(out)))
    return out


def _make_srt_backup_path(srt_path: Path) -> Path:
    """產生不覆蓋既有檔案的 SRT 備份路徑（<stem>.bak.srt、.bak2.srt...）。"""
    cand = srt_path.with_name(f"{srt_path.stem}.bak{srt_path.suffix or '.srt'}")
    if not cand.exists():
        return cand
    idx = 2
    while True:
        cand = srt_path.with_name(f"{srt_path.stem}.bak{idx}{srt_path.suffix or '.srt'}")
        if not cand.exists():
            return cand
        idx += 1


def _write_segments_to_srt_atomic(
    segments: Sequence[SrtSegment],
    out_path: Path,
    *,
    touched_indices: Optional[Set[int]] = None,
    to_traditional: bool = True,
    target_script: str = "",
) -> Path:
    """
    以同目錄暫存檔＋os.replace 安全原子寫入標準 UTF-8（含 BOM）SRT 檔。
    若指定 touched_indices（0-based），僅對該集合內句段做字體轉換與標點清理，其餘既有句段文字與時間軸原封不動保留。
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    eff_script = target_script if target_script in ("zh-TW", "zh-CN") else ("zh-TW" if to_traditional else "")
    blocks: List[str] = []
    idx = 1
    for i, seg in enumerate(segments):
        raw_txt = (seg.text or "").strip()
        if not raw_txt:
            continue
        if touched_indices is None or i in touched_indices:
            txt = _convert_chinese_script(raw_txt, eff_script)
            cleaned = strip_subtitle_trailing_punctuation(txt)
            txt = cleaned if cleaned.strip() else txt
        else:
            txt = raw_txt
        s_str = format_srt_timestamp(seg.start_sec)
        e_str = format_srt_timestamp(max(seg.start_sec + 0.1, seg.end_sec))
        blocks.append(f"{idx}\n{s_str} --> {e_str}\n{txt}\n")
        idx += 1
    content = "\n".join(blocks)
    tmp_path = out_path.with_name(f".{out_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8-sig") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, out_path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
    return out_path


def retranslate_residual_srt_file(
    srt_path: Path,
    target_lang: str,
    *,
    provider: str = "gemini",
    model_name: str = "gemini-2.5-flash",
    api_key: str = "",
    base_url: str = "",
    glossary_hint: str = "",
    glossary_pairs: Optional[Sequence[Tuple[str, str]]] = None,
    strict_post_replacements: Optional[Sequence[Tuple[str, str]]] = None,
    streamer_memory_prompt: str = "",
    batch_size: int = 20,
    context_window: int = 3,
    colloquial_style: bool = True,
    fallback_models: Optional[Sequence[str]] = None,
    local_only: bool = False,
    create_backup: bool = True,
    target_indices: Optional[Sequence[int]] = None,
    cancel_event: Optional[threading.Event] = None,
    log: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    """
    讀取既有 .srt 字幕檔，僅挑出疑似未翻／殘留非目標語言的句段重跑翻譯（不重跑語音辨識），
    保留其餘已翻好句段與所有句段之原始時間軸，回寫前自動建立備份並以原子替換安全覆蓋。
    """
    srt_p = Path(srt_path)
    if not srt_p.is_file():
        raise FileNotFoundError(tr_log(f"找不到媒體檔案：{srt_p}"))
    t_lang = (target_lang or "").strip()
    if not t_lang or t_lang in (TARGET_LANG_NONE, "auto_proofread"):
        raise ValueError(t("srt_translate.retranslate_err_invalid_lang"))

    segments = parse_srt_text(srt_p.read_text(encoding="utf-8", errors="ignore"))
    if not segments:
        raise RuntimeError(t("srt_translate.retranslate_err_empty_srt", filename=srt_p.name))

    glossary_ref_terms: List[str] = []
    if glossary_pairs:
        for src_t, dst_t in glossary_pairs:
            if src_t:
                glossary_ref_terms.append(src_t)
            if dst_t:
                glossary_ref_terms.append(dst_t)
    if glossary_hint.strip():
        for tok in re.split(r"[、,，;；/\n]+", glossary_hint.strip()):
            tok_s = tok.strip()
            if tok_s:
                glossary_ref_terms.append(tok_s)

    if target_indices is not None:
        detected_indices = sorted({int(i) for i in target_indices if 1 <= int(i) <= len(segments)})
    else:
        detected_indices = find_untranslated_srt_indices(
            segments,
            t_lang,
            glossary_terms=glossary_ref_terms,
        )

    if not detected_indices:
        if log:
            log(t("srt_translate.retranslate_no_residual", filename=srt_p.name))
        if progress_cb:
            progress_cb(100.0, t("tab3.retranslate_status_clean"))
        return {
            "status": "clean",
            "total_segments": len(segments),
            "detected_indices": [],
            "detected_ranges": "",
            "retranslated_indices": [],
            "remaining_indices": [],
            "remaining_ranges": "",
            "backup_path": "",
            "output_path": str(srt_p),
            "failed_batches": [],
        }

    detected_ranges = format_segment_index_ranges(detected_indices)
    if log:
        log(
            t(
                "srt_translate.retranslate_start_log",
                filename=srt_p.name,
                count=len(detected_indices),
                total=len(segments),
                ranges=detected_ranges,
                target_lang=TARGET_LANG_CODE_TO_LABEL.get(t_lang, t_lang),
            )
        )

    eff_ctx_win = max(0, min(6, int(context_window)))
    detected_set = set(detected_indices)
    seg_ctx_overrides: Dict[int, List[str]] = {}
    if eff_ctx_win > 0:
        for sub_idx, global_one_based in enumerate(detected_indices):
            prev_translated: List[str] = []
            scan_pos = global_one_based - 2
            while scan_pos >= 0 and len(prev_translated) < eff_ctx_win:
                if (scan_pos + 1) not in detected_set:
                    cand_prev = str(segments[scan_pos].text or "").strip()
                    if cand_prev:
                        prev_translated.append(cand_prev)
                else:
                    # 遇到緊鄰的待補翻句時停止回溯固定原文，交由滑動視窗在執行期接續剛翻好的前句
                    if sub_idx > 0 and detected_indices[sub_idx - 1] == scan_pos + 1:
                        break
                scan_pos -= 1
            prev_translated.reverse()
            # 僅針對非連續跳躍起點（或首句）注入原 SRT 檔內緊鄰的已譯前文
            is_contiguous_with_prev = (sub_idx > 0 and detected_indices[sub_idx - 1] == global_one_based - 1)
            if prev_translated and (sub_idx == 0 or not is_contiguous_with_prev):
                seg_ctx_overrides[sub_idx] = prev_translated

    subset_segs = [segments[idx - 1] for idx in detected_indices]
    sub_report: Dict[str, Any] = {}
    retranslated_subset = translate_srt_segments(
        subset_segs,
        t_lang,
        provider=provider,
        model_name=model_name,
        api_key=api_key,
        base_url=base_url,
        glossary_hint=glossary_hint,
        glossary_pairs=glossary_pairs,
        streamer_memory_prompt=streamer_memory_prompt,
        batch_size=max(1, min(int(batch_size), 20)),
        context_window=eff_ctx_win,
        initial_context_lines=seg_ctx_overrides.get(0),
        segment_context_overrides=seg_ctx_overrides,
        colloquial_style=colloquial_style,
        fallback_models=fallback_models,
        local_only=local_only,
        cancel_event=cancel_event,
        log=log,
        progress_cb=progress_cb,
        report_out=sub_report,
    )
    if strict_post_replacements:
        retranslated_subset = apply_text_replacements(retranslated_subset, strict_post_replacements)

    sub_untranslated_pos = set(int(x) for x in (sub_report.get("untranslated_indices") or []))
    merged_segments = list(segments)
    touched_zero_based: Set[int] = set()
    retranslated_indices: List[int] = []
    remaining_indices: List[int] = []

    for sub_pos, global_idx in enumerate(detected_indices, start=1):
        orig_seg = segments[global_idx - 1]
        new_seg = retranslated_subset[sub_pos - 1]
        if sub_pos in sub_untranslated_pos:
            remaining_indices.append(global_idx)
            continue
        cleaned_txt = strip_subtitle_trailing_punctuation(new_seg.text)
        final_txt = cleaned_txt if cleaned_txt.strip() else new_seg.text
        merged_segments[global_idx - 1] = SrtSegment(orig_seg.start_sec, orig_seg.end_sec, final_txt)
        touched_zero_based.add(global_idx - 1)
        retranslated_indices.append(global_idx)

    backup_path_str = ""
    if touched_zero_based:
        if create_backup:
            bak_p = _make_srt_backup_path(srt_p)
            shutil.copy2(srt_p, bak_p)
            backup_path_str = str(bak_p)
            if log:
                log(t("srt_translate.retranslate_backup_log", backup_name=bak_p.name))
        eff_script = "zh-TW" if t_lang in ("zh-TW", "yue") else ("zh-CN" if t_lang == "zh-CN" else "")
        _write_segments_to_srt_atomic(
            merged_segments,
            srt_p,
            touched_indices=touched_zero_based,
            to_traditional=(eff_script == "zh-TW"),
            target_script=eff_script,
        )

    remaining_ranges = format_segment_index_ranges(remaining_indices)
    if remaining_indices:
        status = "partial"
        if log:
            log(
                t(
                    "srt_translate.retranslate_partial_warn",
                    filename=srt_p.name,
                    updated=len(retranslated_indices),
                    detected=len(detected_indices),
                    remaining=len(remaining_indices),
                    ranges=remaining_ranges,
                )
            )
    else:
        status = "updated"
        if log:
            log(
                t(
                    "srt_translate.retranslate_done_log",
                    filename=srt_p.name,
                    updated=len(retranslated_indices),
                    detected=len(detected_indices),
                )
            )

    return {
        "status": status,
        "total_segments": len(segments),
        "detected_indices": detected_indices,
        "detected_ranges": detected_ranges,
        "retranslated_indices": retranslated_indices,
        "remaining_indices": remaining_indices,
        "remaining_ranges": remaining_ranges,
        "backup_path": backup_path_str,
        "output_path": str(srt_p),
        "failed_batches": list(sub_report.get("failed_batches") or []),
        "retried_batches": int(sub_report.get("retried_batches") or 0),
        "recovered_count": int(sub_report.get("recovered_count") or 0),
        "conservative_recovered_count": int(sub_report.get("conservative_recovered_count") or 0),
    }


def _find_ffmpeg_bin() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    for cand in (
        Path(__file__).resolve().parent / "ffmpeg.exe",
        Path(__file__).resolve().parent / "bin" / "ffmpeg.exe",
    ):
        if cand.is_file():
            return str(cand)
    return "ffmpeg"


def _has_nvidia_cuda() -> bool:
    if _cuda_visible_device_tokens() == []:
        return False
    if os.name == "nt":
        _register_cuda_dll_directories()
        try:
            cublas_name = resolve_required_cuda_runtime_spec()["dll_names"][0]
            ctypes.WinDLL(cublas_name)
        except (AttributeError, OSError):
            return False
    try:
        import ctranslate2  # type: ignore

        return int(ctranslate2.get_cuda_device_count()) > 0
    except Exception:
        pass
    try:
        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        proc = subprocess.run(
            ["nvidia-smi", "-L"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=3,
            creationflags=creationflags,
        )
        return proc.returncode == 0 and b"GPU" in (proc.stdout or b"")
    except Exception:
        return False


def _is_constme_gpu_cli(cli_path: Path) -> bool:
    """判斷是否為 Const-me/Whisper DirectCompute 全顯卡 GPU 版 CLI（main.exe + Whisper.dll）"""
    return cli_path.name.lower() == "main.exe" and (cli_path.parent / "Whisper.dll").is_file()


def find_default_ggml_cli(custom_cli: str = "") -> Optional[Path]:
    """自動尋找本機 GGML CLI（最優先 Const-me DirectCompute 全顯卡 GPU 版，其次 whisper-cli.exe）"""
    if custom_cli and Path(custom_cli).is_file():
        return Path(custom_cli)
    base = Path(__file__).resolve().parent
    # 1. 最優先：內建 Const-me/Whisper DirectCompute GPU 版（NVIDIA / AMD / Intel 內顯全支援，僅 0.76 MB）
    gpu_candidates = [
        base / "bin" / "whisper_gpu" / "main.exe",
        base / "whisper_gpu" / "main.exe",
    ]
    for p in gpu_candidates:
        if p.is_file():
            return p
    # 2. 其次：whisper-cli.exe（系統 PATH 或專案 bin/）
    for exe in ("whisper-cli", "whisper-cli.exe", "whisper-cpp", "whisper-cpp.exe"):
        found = shutil.which(exe)
        if found:
            return Path(found)
    cpu_candidates = [
        base / "bin" / "whisper-cli.exe",
        base / "whisper-cli.exe",
        base / "whisper.cpp" / "whisper-cli.exe",
        base / "whisper.cpp" / "main.exe",
    ]
    for p in cpu_candidates:
        if p.is_file():
            return p
    return None


def detect_whisper_capabilities(
    custom_cli: str = "",
    custom_ggml_model: str = "",
    device: str = "auto",
) -> Dict[str, Any]:
    """偵測目前電腦的 Whisper 硬體與引擎可用狀態（供 UI 顯示與自動選引擎）"""
    has_fw = False
    try:
        import importlib.util

        has_fw = importlib.util.find_spec("faster_whisper") is not None
    except Exception:
        has_fw = False

    has_oai = False
    try:
        import importlib.util

        has_oai = importlib.util.find_spec("whisper") is not None
    except Exception:
        has_oai = False

    device = _normalize_whisper_device(device)
    has_cuda = False if device == "cpu" else _has_nvidia_cuda()
    cli_path = find_default_ggml_cli(custom_cli)
    ggml_model = find_default_ggml_model(custom_ggml_model)

    summary_key = ""
    summary_kwargs: Dict[str, Any] = {}
    if device == "cpu" and has_fw:
        summary_key = "whisper.device_cpu_fw_summary"
        summary = t(summary_key)
        recommended = ENGINE_FASTER_WHISPER
    elif device == "cpu" and has_oai:
        summary_key = "whisper.device_cpu_oai_summary"
        summary = t(summary_key)
        recommended = ENGINE_OPENAI_WHISPER
    elif device == "cpu":
        summary_key = "whisper.device_cpu_missing_summary"
        summary = t(summary_key)
        recommended = ENGINE_AUTO
    elif has_fw and (has_cuda or device == "cuda"):
        summary_key = "whisper.hw_cuda_fw_summary"
        summary = t(summary_key)
        recommended = ENGINE_FASTER_WHISPER
    elif cli_path is not None and ggml_model is not None:
        summary_key = "whisper.hw_ggml_summary"
        summary_kwargs = {"cli": cli_path.name, "model": ggml_model.name}
        summary = t(summary_key, **summary_kwargs)
        recommended = ENGINE_WHISPER_CPP
    elif has_fw:
        summary_key = "whisper.hw_cpu_fw_summary"
        summary = t(summary_key)
        recommended = ENGINE_FASTER_WHISPER
    elif has_oai:
        summary_key = "whisper.hw_oai_summary"
        summary = t(summary_key)
        recommended = ENGINE_OPENAI_WHISPER
    else:
        summary_key = "whisper.hw_missing_summary"
        summary = t(summary_key)
        recommended = ENGINE_AUTO

    return {
        "has_faster_whisper": has_fw,
        "has_openai_whisper": has_oai,
        "has_cuda": has_cuda,
        "ggml_cli": str(cli_path) if cli_path else "",
        "ggml_model": str(ggml_model) if ggml_model else "",
        "cohere": detect_cohere_capabilities(),
        "recommended": recommended,
        "summary": summary,
        "summary_key": summary_key,
        "summary_kwargs": summary_kwargs,
    }


def release_cached_whisper_models(log: Optional[Callable[[str], None]] = None) -> None:
    """釋放常駐記憶體／VRAM 的 Whisper 模型（維持僅駐留 1 模型防爆 RAM/VRAM 原則）"""
    import gc

    cleared = False
    with _MODEL_LOCK:
        if _MODEL_CACHE:
            _MODEL_CACHE.clear()
            cleared = True
    media_cleared = False
    try:
        from media_ops import clear_media_whisper_cache

        media_cleared = clear_media_whisper_cache(log=log)
    except Exception as exc:
        if log:
            log(tr_log(f"[記憶體管理] 清除 Step 1 Whisper 快取失敗：{exc}"))
    if cleared or media_cleared:
        gc.collect()
        try:
            import torch  # type: ignore

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass
        if log:
            log(tr_log("[記憶體管理] 已釋放先前駐留的 Whisper 模型記憶體／顯存。"))


def find_cohere_transcribe_cli(custom_cli: str = "") -> Optional[Path]:
    """尋找獨立隔離的 Cohere Transcribe 2 外部 CLI（Rust / ONNX 執行檔，或獨立隔離 Python 3.11 worker）"""
    candidates: List[Path] = []
    if custom_cli and custom_cli.strip():
        candidates.append(Path(custom_cli.strip()))
    env_cli = os.environ.get("VTCLIP_COHERE_CLI", "").strip()
    if env_cli:
        candidates.append(Path(env_cli))
    base = Path(__file__).resolve().parent
    cohere_dir = base / "bin" / "cohere_transcribe"
    exe_names = (
        "cohere-transcribe-cli.exe",
        "cohere_transcribe_rs.exe",
        "cohere_transcribe.exe",
        "main.exe",
        "cohere-transcribe-cli",
        "cohere_transcribe_rs",
    )
    for name in exe_names:
        candidates.append(cohere_dir / name)
        candidates.append(base / "bin" / name)
    for p in candidates:
        try:
            if p.is_file():
                return p
        except OSError:
            continue
    # 支援一鍵自動建置的獨立隔離 Python 3.11 環境（bin/cohere_transcribe/.venv + cohere_worker.py）
    iso_py = cohere_dir / ".venv" / "Scripts" / "python.exe"
    iso_worker = cohere_dir / "cohere_worker.py"
    if iso_py.is_file() and iso_worker.is_file():
        return iso_worker
    for cmd_name in ("cohere-transcribe-cli", "cohere_transcribe_rs", "cohere_transcribe"):
        found = shutil.which(cmd_name)
        if found:
            return Path(found)
    return None


def find_cohere_model_path(variant: str = "2b", custom_dir: str = "") -> Optional[Path]:
    """尋找 Cohere Transcribe 2（2B 或 450M Nano）本機模型目錄或權重檔"""
    is_nano = str(variant or "").strip().lower() in ("nano", "450m", ENGINE_COHERE_NANO)
    folder_names = (
        ("cohere-transcribe-2-nano", "cohere-transcribe-nano", "cohere-transcribe-450m", "nano", "450m")
        if is_nano
        else ("cohere-transcribe-2.0", "cohere-transcribe-2b", "cohere-transcribe-2", "2b", "standard")
    )
    base = Path(__file__).resolve().parent
    search_roots: List[Path] = []
    if custom_dir and custom_dir.strip():
        p_c = Path(custom_dir.strip())
        if p_c.exists():
            return p_c
    search_roots.extend([
        base / "bin" / "cohere_transcribe" / "models",
        base / "bin" / "cohere_transcribe",
        base / "models",
    ])
    for root in search_roots:
        if not root.is_dir():
            continue
        for name in folder_names:
            cand = root / name
            if cand.is_dir() and any(cand.iterdir()):
                return cand
            for ext in (".onnx", ".gguf", ".bin", ".safetensors"):
                f_cand = root / f"{name}{ext}"
                if f_cand.is_file():
                    return f_cand
    return None


def detect_cohere_capabilities(custom_cli: str = "", custom_model_dir: str = "") -> Dict[str, Any]:
    """偵測選配模組 bin/cohere_transcribe/ 與 2B / Nano 模型是否就緒"""
    cli_p = find_cohere_transcribe_cli(custom_cli)
    m_2b = find_cohere_model_path("2b", custom_model_dir)
    m_nano = find_cohere_model_path("nano", custom_model_dir)
    # The generated Python worker uses Transformers' align_word_timestamps,
    # which is decorated with a torchaudio backend requirement. Treat a missing
    # package as an incomplete install so selecting Cohere opens the repair flow.
    timestamp_runtime = True
    if cli_p is not None and cli_p.name.lower() == "cohere_worker.py":
        iso_root = cli_p.parent / ".venv"
        timestamp_runtime = any(
            (site / "torchaudio" / "__init__.py").is_file()
            for site in (
                iso_root / "Lib" / "site-packages",
                iso_root / "lib" / "python3.11" / "site-packages",
            )
        )
    return {
        "available": cli_p is not None,
        "cli": str(cli_p) if cli_p else "",
        "model_2b": str(m_2b) if m_2b else "",
        "model_nano": str(m_nano) if m_nano else "",
        "timestamp_runtime": timestamp_runtime,
    }


def download_file_with_progress(
    url: str,
    dest_path: Path,
    *,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[int, int], None]] = None,
    timeout_sec: int = 45,
) -> Path:
    """
    串流下載大型模型或執行檔（支援進度回報、取消中止與 .part 原子落盤，不破壞現有檔案）。
    progress_cb(downloaded_bytes, total_bytes)
    """
    if _is_local_only_privacy_enabled():
        raise RuntimeError(tr_log("🔒 目前已啟用「僅本機模式」，已阻擋連網下載模型或執行檔。"))
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_name(dest_path.name + ".part")
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "vtuber_clipper/2.0 (Windows; Python urllib)"},
    )
    downloaded = 0
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            if progress_cb:
                progress_cb(0, total)
            with open(part_path, "wb") as wf:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise RuntimeError(tr_log("使用者已取消下載。"))
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    wf.write(chunk)
                    downloaded += len(chunk)
                    if progress_cb:
                        progress_cb(downloaded, total)
        if not part_path.is_file() or part_path.stat().st_size == 0:
            raise RuntimeError(tr_log("下載後的檔案為空，請檢查網路連線後重試。"))
        part_path.replace(dest_path)
        return dest_path
    except Exception:
        try:
            if part_path.is_file():
                part_path.unlink()
        except OSError:
            pass
        raise


def download_ggml_model(
    filename: str,
    dest_dir: Optional[Path] = None,
    *,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[int, int], None]] = None,
) -> Path:
    """一鍵從官方 HuggingFace 下載 GGML (.bin) 模型至專案 models/ 資料夾"""
    clean_name = Path(filename).name
    target_dir = dest_dir or (Path(__file__).resolve().parent / "models")
    target_dir.mkdir(parents=True, exist_ok=True)
    dest = target_dir / clean_name
    url = f"{GGML_MODELS_RESOLVE_BASE}/{clean_name}"
    return download_file_with_progress(
        url,
        dest,
        cancel_event=cancel_event,
        progress_cb=progress_cb,
    )


def prepare_cohere_install_dir(variant: str = "nano") -> Tuple[Path, Path]:
    """確保 bin/cohere_transcribe/ 與對應模型目錄存在，回傳 (cli_dir, model_dir)"""
    base = Path(__file__).resolve().parent
    cli_dir = base / "bin" / "cohere_transcribe"
    sub = "cohere-transcribe-2-nano" if str(variant).lower() in ("nano", "450m", ENGINE_COHERE_NANO) else "cohere-transcribe-2.0"
    model_dir = cli_dir / "models" / sub
    cli_dir.mkdir(parents=True, exist_ok=True)
    model_dir.mkdir(parents=True, exist_ok=True)
    return cli_dir, model_dir


_COHERE_UV_WIN_ZIP_URL = "https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip"

_COHERE_WORKER_PY = '''"""獨立隔離子進程：執行 Cohere Transcribe 2 (2B / 450M Nano) 官方原生推論與 10ms 詞級時間軸對齊"""
import argparse
import gc
import json
import sys
from pathlib import Path


def _fmt_srt_ts(sec: float) -> str:
    sec = max(0.0, float(sec))
    ms_total = int(round(sec * 1000.0))
    ms = ms_total % 1000
    s_total = ms_total // 1000
    s = s_total % 60
    m_total = s_total // 60
    m = m_total % 60
    h = m_total // 60
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--language", default="auto")
    ap.add_argument("--variant", default="nano")
    ap.add_argument("--model", default="")
    ap.add_argument("--output-srt", default="")
    ap.add_argument("--output-json", default="")
    args = ap.parse_args()

    import soundfile as sf
    import torch
    try:
        import torchaudio  # noqa: F401 - required by align_word_timestamps in Transformers
    except Exception as exc:
        raise RuntimeError(
            "Cohere word-level subtitle timestamps require torchaudio in the isolated environment; "
            "rerun the Cohere isolated installer to repair dependencies."
        ) from exc
    from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor

    default_repo = (
        "CohereLabs/cohere-transcribe-2.0-nano"
        if args.variant.lower() in ("nano", "450m")
        else "CohereLabs/cohere-transcribe-2.0"
    )
    model_id = args.model if (args.model and Path(args.model).exists()) else default_repo
    device = "cuda:0" if torch.cuda.is_available() else "cpu"
    dtype = torch.bfloat16 if (torch.cuda.is_available() and torch.cuda.is_bf16_supported()) else (torch.float16 if torch.cuda.is_available() else torch.float32)

    processor = AutoProcessor.from_pretrained(model_id, trust_remote_code=True)
    model = AutoModelForSpeechSeq2Seq.from_pretrained(
        model_id,
        torch_dtype=dtype,
        low_cpu_mem_usage=True,
        trust_remote_code=True,
    )
    model.to(device)
    model.eval()

    audio, sr = sf.read(args.input, dtype="float32")
    if getattr(audio, "ndim", 1) > 1:
        audio = audio.mean(axis=1)
    dur = len(audio) / float(sr or 16000)

    eff_lang = None if (not args.language or args.language == "auto") else args.language
    words_out = []
    full_text = ""

    try:
        if hasattr(processor, "apply_transcription_request"):
            inputs = processor.apply_transcription_request(audio, language=eff_lang).to(model.device, dtype=model.dtype)
            with torch.inference_mode():
                outputs = model.generate(**inputs, return_alignment_logits=True)
            transcripts = processor.decode(outputs.sequences, skip_special_tokens=True)
            ts_list = processor.align_word_timestamps(
                transcripts,
                outputs.alignment_logits,
                inputs["attention_mask"],
                language=eff_lang,
                audio_chunk_index=inputs.get("audio_chunk_index"),
            )
            aligned = ts_list if isinstance(ts_list, list) else [ts_list]
            for result in aligned:
                if not isinstance(result, dict):
                    continue
                for ch in result.get("chunks") or []:
                    wt = str(ch.get("text") or "").strip()
                    ts = ch.get("timestamp") or (0.0, 0.0)
                    if wt:
                        start = float(ts[0] or 0.0)
                        end = float(ts[1] or (start + 0.1))
                        words_out.append({
                            "word": wt,
                            "start": round(start, 3),
                            "end": round(max(start + 0.01, end), 3),
                        })
            full_text = str(transcripts[0] if isinstance(transcripts, list) and transcripts else transcripts).strip()
            if full_text and not words_out:
                raise RuntimeError(
                    "Cohere returned transcription text but no word timestamps; refusing to emit one full-length subtitle."
                )
        else:
            print(
                "[Cohere][WARNING] Processor does not expose apply_transcription_request; "
                "word-level timestamps are unavailable, falling back to single-segment output.",
                flush=True,
            )
            inputs = processor(audio, sampling_rate=int(sr), return_tensors="pt")
            inputs = {k: (v.to(device=device, dtype=dtype) if hasattr(v, "is_floating_point") and v.is_floating_point() else v.to(device)) for k, v in inputs.items()}
            with torch.inference_mode():
                outputs = model.generate(**inputs)
            decoded = processor.batch_decode(outputs, skip_special_tokens=True)
            full_text = str(decoded[0] if decoded else "").strip()
    finally:
        del model
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()

    payload = {"text": full_text, "words": words_out}
    if not words_out and full_text:
        payload["segments"] = [{"start": 0.0, "end": round(max(0.5, dur), 3), "text": full_text}]

    if args.output_json:
        Path(args.output_json).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.output_srt and full_text:
        Path(args.output_srt).write_text(f"1\\n{_fmt_srt_ts(0.0)} --> {_fmt_srt_ts(max(0.5, dur))}\\n{full_text}\\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def _probe_isolated_torch_version(iso_py: Path) -> str:
    """探測隔離環境內已安裝的 torch 完整版本字串（例如 '2.6.0+cu124'）；未安裝或失敗回傳空字串。"""
    if not iso_py.is_file():
        return ""
    try:
        c_flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        proc = subprocess.run(
            [str(iso_py), "-c", "import torch; print(getattr(torch, '__version__', ''))"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            env=_sanitized_subprocess_env(),
            creationflags=c_flags,
        )
        if proc.returncode == 0:
            for line in reversed((proc.stdout or "").splitlines()):
                s = line.strip()
                if s:
                    return s
    except Exception:
        pass
    return ""


def _build_cohere_torch_install_args(
    existing_torch_version: str,
    has_nvidia_hardware: bool,
) -> Tuple[List[str], str]:
    """依既有隔離環境 torch 版本或本機 NVIDIA 硬體，組出不洗掉 GPU 版 torch 的 uv pip install 參數。"""
    ver = str(existing_torch_version or "").strip()
    m_cu = re.match(r"^([0-9]+\.[0-9]+\.[0-9]+)\+(cu[0-9]+)$", ver, re.IGNORECASE)
    if m_cu:
        cuda_tag = m_cu.group(2).lower()
        return (
            [
                "--extra-index-url",
                f"https://download.pytorch.org/whl/{cuda_tag}",
                "--index-strategy",
                "unsafe-best-match",
                f"torch=={ver}",
                f"torchaudio=={ver}",
            ],
            f"NVIDIA CUDA GPU 版（對齊既有 torch {ver}）",
        )
    m_cpu = re.match(r"^([0-9]+\.[0-9]+\.[0-9]+)\+cpu$", ver, re.IGNORECASE)
    if m_cpu and not has_nvidia_hardware:
        return (
            [
                "--extra-index-url",
                "https://download.pytorch.org/whl/cpu",
                "--index-strategy",
                "unsafe-best-match",
                f"torch=={ver}",
                f"torchaudio=={ver}",
            ],
            f"CPU 通用版（對齊既有 torch {ver}）",
        )
    if has_nvidia_hardware:
        return (
            [
                "--extra-index-url",
                "https://download.pytorch.org/whl/cu124",
                "torch",
                "torchaudio",
            ],
            "NVIDIA CUDA GPU 版（cu124）",
        )
    if re.match(r"^[0-9]+\.[0-9]+\.[0-9]+$", ver):
        return (
            [f"torch=={ver}", f"torchaudio=={ver}"],
            f"CPU 通用版（對齊既有 torch {ver}）",
        )
    return (["torch", "torchaudio"], "CPU 通用版")


def install_cohere_isolated_backend(
    variant: str = "nano",
    *,
    cancel_event: Optional[threading.Event] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
) -> Path:
    """
    全自動於 bin/cohere_transcribe/ 建立獨立隔離 Python 3.11 環境與模型權重（絕對不碰主 .venv）：
    1. 自動下載官方免安裝 uv.exe（約 15MB）
    2. 由 uv 自動下載獨立可攜式 Python 3.11 並建立 bin/cohere_transcribe/.venv
    3. 安裝 transformers / torch / torchaudio / soundfile / huggingface_hub
    4. 寫入 cohere_worker.py 並預載對應模型權重（Nano 450M 或 2B）
    """
    import zipfile

    if _is_local_only_privacy_enabled():
        raise RuntimeError(tr_log("🔒 目前已啟用「僅本機模式」，已阻擋連網安裝 Cohere 隔離環境與模型。"))

    def _log(msg: str) -> None:
        if log_cb:
            log_cb(msg)

    def _prog(pct: float, msg: str) -> None:
        if progress_cb:
            progress_cb(pct, msg)

    def _run_step(
        cmd: List[str],
        cwd: Path,
        step_name: str,
        *,
        pct_range: Optional[Tuple[float, float]] = None,
        status_prefix: str = "",
    ) -> None:
        from progress_utils import extract_progress_percent, is_transient_progress_line

        c_flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="ignore",
            env=_sanitized_subprocess_env(),
            creationflags=c_flags,
        )
        tail: List[str] = []
        best_pct = pct_range[0] if pct_range is not None else -1.0
        try:
            assert proc.stdout is not None
            for ln in proc.stdout:
                if cancel_event is not None and cancel_event.is_set():
                    _terminate_process_tree(proc)
                    raise RuntimeError(tr_log("使用者已取消安裝。"))
                s = ln.strip()
                if s:
                    tail.append(s)
                    if len(tail) > 20:
                        tail = tail[-20:]
                    is_prog = is_transient_progress_line(s)
                    if pct_range is not None:
                        raw_p = extract_progress_percent(s)
                        if raw_p is not None:
                            lo, hi = pct_range
                            mapped = lo + (hi - lo) * (max(0.0, min(100.0, raw_p)) / 100.0)
                            if mapped >= best_pct:
                                best_pct = mapped
                                label = f"{status_prefix} ({raw_p:.0f}%)" if status_prefix else s[:90]
                                _prog(min(hi, best_pct), label)
                    if not is_prog:
                        _log(f"  {s[:140]}")
            proc.wait(timeout=1800)
        finally:
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except Exception:
                pass
            if proc.poll() is None:
                _terminate_process_tree(proc)
        if proc.returncode != 0:
            raise RuntimeError(tr_log(f"{step_name}失敗（exit={proc.returncode}）：{' | '.join(tail[-4:])}"))

    is_nano = str(variant or "").strip().lower() in ("nano", "450m", ENGINE_COHERE_NANO)
    repo_id = "CohereLabs/cohere-transcribe-2.0-nano" if is_nano else "CohereLabs/cohere-transcribe-2.0"
    cli_dir, model_dir = prepare_cohere_install_dir("nano" if is_nano else "2b")
    uv_exe = cli_dir / "uv.exe"
    iso_venv = cli_dir / ".venv"
    iso_py = iso_venv / "Scripts" / "python.exe"
    worker_py = cli_dir / "cohere_worker.py"

    # 1. 下載官方免安裝 uv.exe
    if not uv_exe.is_file():
        _prog(5.0, "步驟 1/4：下載輕量獨立安裝器 uv.exe...")
        _log(tr_log("[1/4] 正在下載官方免安裝 uv.exe（不影響系統環境）..."))
        uv_zip = cli_dir / "uv_win.zip"
        try:
            download_file_with_progress(
                _COHERE_UV_WIN_ZIP_URL,
                uv_zip,
                cancel_event=cancel_event,
                progress_cb=lambda d, t: _prog(
                    5.0 + (10.0 * d / t if t > 0 else 5.0),
                    f"步驟 1/4：下載 uv.exe ({d / (1024 * 1024):.1f} MB)...",
                ),
            )
            with zipfile.ZipFile(uv_zip, "r") as zf:
                for member in zf.namelist():
                    if member.lower().endswith("uv.exe"):
                        uv_exe.write_bytes(zf.read(member))
                        break
        finally:
            try:
                uv_zip.unlink(missing_ok=True)
            except OSError:
                pass
        if not uv_exe.is_file():
            raise RuntimeError(tr_log("解壓 uv.exe 失敗，請檢查網路連線後重試。"))

    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError(tr_log("使用者已取消安裝。"))

    # 2. 建立獨立隔離 Python 3.11 虛擬環境（絕不更動主 .venv）
    if not iso_py.is_file():
        _prog(20.0, "步驟 2/4：建立獨立隔離 Python 3.11 環境...")
        _log(tr_log("[2/4] 正在建立獨立隔離環境 bin/cohere_transcribe/.venv（不碰主 Python 3.9）..."))
        _run_step([str(uv_exe), "venv", "--python", "3.11", str(iso_venv)], cli_dir, "建立隔離 Python 3.11 環境")

    # 3. 安裝 Cohere 推論相依套件（含詞級時間軸所需 torchaudio；只安裝於隔離環境）
    need_deps = True
    try:
        c_flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        chk = subprocess.run(
            [str(iso_py), "-c", "import transformers, torch, torchaudio, soundfile, huggingface_hub"],
            capture_output=True,
            timeout=20,
            env=_sanitized_subprocess_env(),
            creationflags=c_flags,
        )
        if chk.returncode == 0:
            need_deps = False
            _prog(65.0, "步驟 3/4：隔離推論套件已就緒，略過重複安裝...")
            _log(tr_log("[3/4] 偵測到隔離環境已安裝推論套件，直接跳至下載模型權重。"))
    except Exception:
        need_deps = True

    if need_deps:
        _prog(40.0, "步驟 3/4：安裝獨立隔離推論套件（初次需數分鐘）...")
        existing_torch_ver = _probe_isolated_torch_version(iso_py)
        has_nvidia_hw = _has_visible_nvidia_hardware()
        torch_args, mode_desc = _build_cohere_torch_install_args(existing_torch_ver, has_nvidia_hw)
        _log(tr_log(f"[3/4] 正在安裝隔離套件（{mode_desc}）..."))
        torch_cmd = [
            str(uv_exe), "pip", "install",
            "--python", str(iso_py),
            *torch_args,
        ]
        _run_step(
            torch_cmd,
            cli_dir,
            "安裝隔離 PyTorch / torchaudio",
            pct_range=(40.0, 58.0),
            status_prefix=tr_log("步驟 3/4：安裝隔離 PyTorch 套件"),
        )
        hf_cmd = [
            str(uv_exe), "pip", "install",
            "--python", str(iso_py),
            "transformers>=4.48",
            "accelerate",
            "soundfile",
            "huggingface_hub",
            "sentencepiece",
            "protobuf",
        ]
        _run_step(
            hf_cmd,
            cli_dir,
            "安裝隔離推論套件",
            pct_range=(58.0, 70.0),
            status_prefix=tr_log("步驟 3/4：安裝隔離推論套件"),
        )

    # 4. 寫入獨立子進程腳本並下載模型權重
    worker_py.write_text(_COHERE_WORKER_PY, encoding="utf-8")
    _prog(75.0, f"步驟 4/4：從 HuggingFace 下載 {repo_id} 權重...")
    _log(tr_log(f"[4/4] 正在下載模型權重 {repo_id} 至 {model_dir}..."))
    dl_code = (
        "from huggingface_hub import snapshot_download; "
        f"snapshot_download(repo_id={repo_id!r}, local_dir={str(model_dir)!r})"
    )
    _run_step(
        [str(iso_py), "-c", dl_code],
        cli_dir,
        f"下載模型權重 {repo_id}",
        pct_range=(75.0, 99.0),
        status_prefix=tr_log(f"步驟 4/4：下載 {repo_id} 權重"),
    )

    _prog(100.0, f"✅ Cohere Transcribe 2 ({'Nano 450M' if is_nano else '2B'}) 安裝完成！")
    _log(tr_log(f"[完成] Cohere Transcribe 2 獨立隔離後端已就緒：{worker_py}"))
    return worker_py


def merge_short_audio_segments(
    segments: Sequence[Tuple[float, float]],
    *,
    min_sec: float = COHERE_MIN_SEGMENT_SEC,
    max_gap_sec: float = 1.5,
) -> List[Tuple[float, float]]:
    """
    合併過短語音片段至 >= min_sec（預設 4.0 秒）：
    Cohere Transcribe 2 對 < 3~4 秒短音訊容易失準，推論前自動合併相鄰語音段以維持辨識準確率。
    """
    valid = sorted(
        ((max(0.0, float(s)), max(float(s), float(e))) for s, e in segments if float(e) > float(s)),
        key=lambda x: (x[0], x[1]),
    )
    if not valid:
        return []
    merged: List[List[float]] = [[valid[0][0], valid[0][1]]]
    for s, e in valid[1:]:
        cur_s, cur_e = merged[-1]
        cur_dur = cur_e - cur_s
        next_dur = e - s
        gap = s - cur_e
        if cur_dur < min_sec or (next_dur < min_sec and gap <= max_gap_sec) or gap <= 0.0:
            merged[-1][1] = max(cur_e, e)
        else:
            merged.append([s, e])
    # 若最後一段仍短於 min_sec 且前面有段落，往回併入前一段
    if len(merged) >= 2 and (merged[-1][1] - merged[-1][0]) < min_sec:
        merged[-2][1] = max(merged[-2][1], merged[-1][1])
        merged.pop()
    return [(round(a, 3), round(b, 3)) for a, b in merged]


def _ensure_wav_min_duration(wav_path: Path, out_dir: Path, min_sec: float = COHERE_MIN_SEGMENT_SEC) -> Tuple[Path, float]:
    """
    檢查 16kHz 單聲道 WAV 時長；若小於 min_sec（預設 4.0 秒），補齊尾端靜音至 min_sec，
    避免 Cohere Transcribe 2 對超短片段辨識異常。回傳 (處理後 WAV 路徑, 原始有效秒數)。
    """
    import wave

    ascii_wav = out_dir / "cohere_in_16k.wav"
    with wave.open(str(wav_path), "rb") as rf:
        n_ch = rf.getnchannels()
        sw = rf.getsampwidth()
        fr = rf.getframerate()
        n_frames = rf.getnframes()
        raw = rf.readframes(n_frames)
    orig_dur = (n_frames / float(fr)) if fr > 0 else 0.0
    need_frames = int(round(min_sec * fr)) if fr > 0 else 0
    if n_frames < need_frames and fr > 0:
        pad_frames = need_frames - n_frames
        raw = raw + (b"\x00" * (pad_frames * n_ch * sw))
    with wave.open(str(ascii_wav), "wb") as wf:
        wf.setnchannels(n_ch)
        wf.setsampwidth(sw)
        wf.setframerate(fr)
        wf.writeframes(raw)
    return ascii_wav, orig_dur


def _parse_cohere_json_output(raw_text: str, max_dur: float = 0.0) -> List[SrtSegment]:
    """解析 Cohere CLI 輸出的 JSON（支援 segments / words / text 格式）為 SrtSegment 清單"""
    try:
        data = json.loads(raw_text)
    except Exception:
        return []
    out: List[SrtSegment] = []

    def _clamp(t: float) -> float:
        t = max(0.0, float(t))
        return min(t, max_dur) if max_dur > 0.2 else t

    if isinstance(data, dict) and isinstance(data.get("segments"), list):
        for seg in data["segments"]:
            if not isinstance(seg, dict):
                continue
            txt = str(seg.get("text") or "").strip()
            if not txt:
                continue
            words = seg.get("words")
            if isinstance(words, list) and words:
                s_t = _clamp(float(words[0].get("start", seg.get("start", 0.0))))
                e_t = _clamp(float(words[-1].get("end", seg.get("end", s_t + 0.5))))
            else:
                s_t = _clamp(float(seg.get("start", 0.0)))
                e_t = _clamp(float(seg.get("end", s_t + 0.5)))
            out.append(SrtSegment(s_t, max(s_t + 0.1, e_t), txt))
        return out

    if isinstance(data, dict) and isinstance(data.get("words"), list) and data["words"]:
        # 依詞級時間軸自動斷句（遇句末標點、停頓 >= 0.6s 或長度達標即斷句；中日文不插多餘空格）
        cjk_re = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff]")

        def _join_tokens(toks: List[str]) -> str:
            res = ""
            for tk in toks:
                if not res:
                    res = tk
                elif cjk_re.search(res[-1]) or cjk_re.search(tk[0]) or tk[0] in ",.!?;:，。！？；：":
                    res += tk
                else:
                    res += " " + tk
            return res.strip()

        buf_words: List[str] = []
        seg_s: Optional[float] = None
        last_e: float = 0.0
        for w in data["words"]:
            if not isinstance(w, dict):
                continue
            wt = str(w.get("word") or w.get("text") or "").strip()
            if not wt:
                continue
            ws = _clamp(float(w.get("start", last_e)))
            we = _clamp(float(w.get("end", ws + 0.15)))
            is_cjk = bool(cjk_re.search(wt))
            max_toks = 22 if is_cjk else 14
            if seg_s is not None and ((ws - last_e) >= 0.60 or len(buf_words) >= max_toks or (buf_words and buf_words[-1][-1] in ".!?。！？")):
                out.append(SrtSegment(seg_s, max(seg_s + 0.1, last_e), _join_tokens(buf_words)))
                buf_words = []
                seg_s = None
            if seg_s is None:
                seg_s = ws
            buf_words.append(wt)
            last_e = max(last_e, we)
        if buf_words and seg_s is not None:
            out.append(SrtSegment(seg_s, max(seg_s + 0.1, last_e), _join_tokens(buf_words)))
        return out

    if isinstance(data, dict) and str(data.get("text") or "").strip():
        txt = str(data["text"]).strip()
        end_t = max(0.5, max_dur if max_dur > 0 else 4.0)
        out.append(SrtSegment(0.0, end_t, txt))
    return out


def _transcribe_via_cohere_cli(
    wav_path: Path,
    cli_path: Path,
    *,
    variant: str = "2b",
    model_path: Optional[Path] = None,
    language: str = "",
    cancel_event: Optional[threading.Event] = None,
    log: Optional[Callable[[str], None]] = None,
) -> List[SrtSegment]:
    """
    透過外部隔離子進程呼叫 Cohere Transcribe 2（Rust cohere_transcribe_rs 或 ONNX Runtime CLI）。
    - 呼叫前先釋放駐留中的 Whisper 模型（單模型駐留原則）。
    - 自動將 < 4 秒音訊補齊至 >= 4 秒，並明確傳入語系代碼。
    - 支援解析標準 .srt 或 .json（含詞級時間軸）輸出。
    """
    release_cached_whisper_models(log=log)
    bundled_worker = (Path(__file__).resolve().parent / "bin" / "cohere_transcribe" / "cohere_worker.py").resolve()
    try:
        if cli_path.resolve() == bundled_worker:
            current_worker = cli_path.read_text(encoding="utf-8")
            if current_worker != _COHERE_WORKER_PY:
                cli_path.write_text(_COHERE_WORKER_PY, encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(tr_log(f"無法更新 Cohere 隔離工作器：{exc}")) from exc
    td_path = _make_ascii_temp_dir(prefix="vt_cohere_")
    try:
        ascii_wav, orig_dur = _ensure_wav_min_duration(wav_path, td_path, min_sec=COHERE_MIN_SEGMENT_SEC)
        out_srt = td_path / "out.srt"
        out_json = td_path / "out.json"
        eff_lang = (language or "").strip().lower() or "auto"
        variant_tag = "nano" if str(variant).lower() in ("nano", "450m", ENGINE_COHERE_NANO) else "2b"

        if cli_path.suffix.lower() == ".py":
            iso_py = cli_path.parent / ".venv" / "Scripts" / "python.exe"
            if not iso_py.is_file():
                raise RuntimeError(tr_log(f"找不到隔離環境 Python：{iso_py}"))
            cmd: List[str] = [
                str(iso_py),
                str(cli_path),
                "--input", str(ascii_wav),
                "--language", eff_lang,
                "--variant", variant_tag,
                "--output-srt", str(out_srt),
                "--output-json", str(out_json),
            ]
        else:
            cmd = [
                str(cli_path),
                "--input", str(ascii_wav),
                "--language", eff_lang,
                "--variant", variant_tag,
                "--output-srt", str(out_srt),
                "--output-json", str(out_json),
            ]
        if model_path is not None and model_path.exists():
            cmd.extend(["--model", _to_win_short_path(model_path)])

        if log:
            mdl_note = f"，模型：{model_path.name}" if model_path is not None else ""
            lang_disp = "自動偵測（完整語言庫）" if eff_lang == "auto" else eff_lang
            log(tr_log(f"[Cohere Transcribe 2] 啟動隔離子進程 {cli_path.name}（版本：{variant_tag}｜語系：{lang_disp}{mdl_note}）..."))

        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        proc = subprocess.Popen(
            cmd,
            cwd=str(cli_path.parent),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="ignore",
            env=_sanitized_subprocess_env(),
            creationflags=creationflags,
        )
        out_lines: List[str] = []
        try:
            assert proc.stdout is not None
            for ln in proc.stdout:
                if cancel_event is not None and cancel_event.is_set():
                    _terminate_process_tree(proc)
                    raise RuntimeError(tr_log("使用者已中止轉錄。"))
                s = ln.strip()
                if s:
                    out_lines.append(s)
            proc.wait(timeout=600)
        finally:
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except Exception:
                pass
            if proc.poll() is None:
                _terminate_process_tree(proc)

        if proc.returncode != 0:
            tail = "\n".join(out_lines[-6:])
            raise RuntimeError(tr_log(f"Cohere Transcribe 2 子進程執行失敗（exit={proc.returncode}）：{tail}"))

        if out_json.is_file():
            segs = _parse_cohere_json_output(out_json.read_text(encoding="utf-8", errors="ignore"), max_dur=orig_dur)
            if segs:
                return segs
        if out_srt.is_file():
            segs = parse_srt_text(out_srt.read_text(encoding="utf-8", errors="ignore"))
            if segs:
                if orig_dur > 0.2:
                    segs = [
                        SrtSegment(min(s.start_sec, orig_dur), min(max(s.start_sec + 0.1, s.end_sec), orig_dur), s.text)
                        for s in segs
                        if s.start_sec < orig_dur
                    ]
                return segs
        # 若 CLI 直接將 JSON 印在 stdout
        stdout_blob = "\n".join(out_lines).strip()
        if stdout_blob.startswith("{"):
            segs = _parse_cohere_json_output(stdout_blob, max_dur=orig_dur)
            if segs:
                return segs
        raise RuntimeError(tr_log("Cohere Transcribe 2 未產出有效的 SRT 或 JSON 轉錄結果。"))
    finally:
        shutil.rmtree(td_path, ignore_errors=True)


def find_default_ggml_model(custom_model: str = "") -> Optional[Path]:
    """自動尋找可用的本機 GGML (.bin) 模型檔（優先使用者指定，其次掃描 models/、bin/、專案目錄）"""
    if custom_model and custom_model.strip():
        p = Path(custom_model.strip())
        if p.is_file():
            return p
    base = Path(__file__).resolve().parent
    prefer_names = ("ggml-medium.bin", "ggml-large-v3-turbo.bin", "ggml-large-v2.bin", "ggml-small.bin", "ggml-base.bin")
    search_dirs = [base / "models", base / "bin" / "whisper_gpu", base / "bin", base]
    for d in search_dirs:
        if not d.is_dir():
            continue
        for name in prefer_names:
            cand = d / name
            if cand.is_file():
                return cand
        any_bin = sorted(d.glob("ggml-*.bin"))
        if any_bin:
            return any_bin[0]
    return None


def _extract_wav_16k_mono(
    media_path: Path,
    out_wav: Path,
    *,
    start_sec: Optional[float] = None,
    duration_sec: Optional[float] = None,
) -> Path:
    ffmpeg_bin = _find_ffmpeg_bin()
    cmd = [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y"]
    if start_sec is not None and start_sec > 0:
        cmd.extend(["-ss", f"{start_sec:.3f}"])
    cmd.extend(["-i", str(media_path)])
    if duration_sec is not None and duration_sec > 0:
        cmd.extend(["-t", f"{duration_sec:.3f}"])
    cmd.extend(["-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(out_wav)])
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=300, creationflags=creationflags)
    if proc.returncode != 0 or not out_wav.is_file():
        err = (proc.stderr or b"").decode("utf-8", errors="ignore").strip()
        raise RuntimeError(tr_log(f"FFmpeg 抽取音訊失敗：{err or f'exit={proc.returncode}'}"))
    return out_wav


def _ensure_pyav_open_compat(av_module: Optional[Any] = None) -> bool:
    """為 PyAV 19.x 補上 av.open 執行期相容墊片，避免 faster-whisper 傳入 metadata_errors 失敗。"""
    mod = av_module
    if mod is None:
        try:
            import av as mod  # type: ignore
        except Exception:
            return False
    orig_open = getattr(mod, "open", None)
    if orig_open is None or not callable(orig_open):
        return False
    if getattr(orig_open, "_vtp_pyav_compat", False):
        return True

    drop_metadata_errors = [False]

    def _compat_open(*args: Any, **kwargs: Any) -> Any:
        if drop_metadata_errors[0] and "metadata_errors" in kwargs:
            trimmed = dict(kwargs)
            trimmed.pop("metadata_errors", None)
            return orig_open(*args, **trimmed)
        try:
            return orig_open(*args, **kwargs)
        except TypeError as exc:
            if "metadata_errors" in kwargs and "metadata_errors" in str(exc):
                drop_metadata_errors[0] = True
                trimmed = dict(kwargs)
                trimmed.pop("metadata_errors", None)
                return orig_open(*args, **trimmed)
            raise

    setattr(_compat_open, "_vtp_pyav_compat", True)
    setattr(_compat_open, "_vtp_pyav_orig_open", orig_open)
    mod.open = _compat_open
    return True


def _get_cached_faster_whisper(
    model_size: str,
    log: Optional[Callable[[str], None]] = None,
    device: str = "auto",
) -> Any:
    requested_device = _normalize_whisper_device(device)
    _ensure_pyav_open_compat()
    use_cuda = requested_device == "cuda" or (requested_device == "auto" and _has_nvidia_cuda())
    selected_device = "cuda" if use_cuda else "cpu"
    _register_cuda_dll_directories()
    key = ("faster_whisper", model_size, selected_device)
    with _MODEL_LOCK:
        cached = _MODEL_CACHE.get(key)
    if cached is not None:
        return cached
    release_cached_whisper_models(log=log)

    with _MODEL_LOCK:
        model = _MODEL_CACHE.get(key)
        if model is None:
            try:
                from faster_whisper import WhisperModel  # type: ignore
            except (ImportError, OSError) as imp_exc:
                err_low = str(imp_exc).lower()
                if (
                    os.name == "nt"
                    and not is_cuda_runtime_load_error(imp_exc)
                    and any(m in err_low for m in ("dll load failed", "specified module", "vcruntime", "msvcp", "ctranslate2"))
                ):
                    raise RuntimeError(t("whisper.vcpp_redist_hint", err=str(imp_exc))) from imp_exc
                raise

            # 避免低記憶體／低顯存電腦連續切換多個模型造成 RAM/VRAM 爆滿：僅駐留最新 1 個模型
            if _MODEL_CACHE:
                _MODEL_CACHE.clear()

            _register_cuda_dll_directories()
            if log:
                log(tr_log(f"[Whisper] 首次載入 faster-whisper ({model_size}) 模型（{selected_device}）..."))
            fw_local_only = _is_local_only_privacy_enabled()
            if use_cuda:
                model = WhisperModel(model_size, device="cuda", compute_type="float16", local_files_only=fw_local_only)
                if log:
                    log(tr_log("[Whisper] 已啟用 NVIDIA CUDA GPU (float16) 硬體加速。"))
            else:
                threads = max(2, min(8, os.cpu_count() or 4))
                model = WhisperModel(model_size, device="cpu", compute_type="int8", cpu_threads=threads, local_files_only=fw_local_only)
                if log:
                    log(tr_log(f"[Whisper] 已啟用 CPU int8 多核心模式（{threads} 執行緒，跨顯卡通用）。"))
            _MODEL_CACHE[key] = model
        return model


def _to_win_short_path(p: Path) -> str:
    """Windows 下若路徑含非 ASCII 字元，嘗試轉為 8.3 純英文短路徑以避開 C++ CLI 編碼地雷"""
    s = str(p)
    if os.name != "nt" or s.isascii():
        return s
    try:
        import ctypes

        buf = ctypes.create_unicode_buffer(1024)
        n = ctypes.windll.kernel32.GetShortPathNameW(s, buf, len(buf))
        if n > 0 and buf.value and buf.value.isascii():
            return buf.value
    except Exception:
        pass
    return s


def _make_ascii_temp_dir(prefix: str = "vt_wcpp_") -> Path:
    """建立保證純 ASCII 路徑的暫存資料夾（避免 Windows 中文使用者名稱導致 C++ CLI 讀寫失敗）"""
    sys_tmp = Path(tempfile.gettempdir())
    if str(sys_tmp).isascii():
        return Path(tempfile.mkdtemp(prefix=prefix))
    fallback_root = Path(__file__).resolve().parent / "cache"
    fallback_root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=str(fallback_root)))


def _transcribe_via_whisper_cpp(
    wav_path: Path,
    cli_path: Path,
    ggml_model: Path,
    *,
    language: str = "zh",
    initial_prompt: str = "",
    cancel_event: Optional[threading.Event] = None,
    log: Optional[Callable[[str], None]] = None,
) -> List[SrtSegment]:
    """透過 Const-me/Whisper (DirectCompute 全顯卡 GPU) 或 whisper-cli.exe 執行本機 GGML .bin 模型（完全免疫中文路徑）"""
    release_cached_whisper_models(log=log)
    td_path = _make_ascii_temp_dir(prefix="vt_wcpp_")
    try:
        is_constme = _is_constme_gpu_cli(cli_path)
        out_prefix = td_path / "out"
        # 關鍵：將子進程工作目錄 (cwd) 設為模型所在資料夾（走 Win32 Unicode CreateProcessW），
        # -m 只傳相對檔名（如 ggml-large-v2.bin），徹底避開 C++ CLI 讀取中文資料夾路徑亂碼崩潰！
        model_arg = ggml_model.name if ggml_model.name.isascii() else _to_win_short_path(ggml_model)
        ascii_wav = td_path / "in_16k.wav"
        shutil.copy2(wav_path, ascii_wav)

        if is_constme:
            # Const-me/Whisper DirectCompute GPU 版：自動使用 NVIDIA / AMD / Intel 顯卡，輸出於 <wav>.srt
            cmd = [
                str(cli_path),
                "-m",
                model_arg,
                "-f",
                str(ascii_wav),
                "-osrt",
            ]
            if language:
                cmd.extend(["-l", language])
            else:
                cmd.extend(["-l", "auto"])
            if initial_prompt:
                cmd.extend(["--prompt", initial_prompt[:220]])
            expected_srts = [Path(f"{ascii_wav}.srt"), ascii_wav.with_suffix(".srt")]
            engine_tag = "DirectCompute 全顯卡 GPU"
        else:
            threads = str(max(2, os.cpu_count() or 4))
            cmd = [
                str(cli_path),
                "-t",
                threads,
                "-m",
                model_arg,
                "-f",
                str(ascii_wav),
                "-osrt",
                "-of",
                str(out_prefix),
            ]
            if language:
                cmd.extend(["-l", language])
            else:
                cmd.extend(["-l", "auto"])
            if initial_prompt:
                cmd.extend(["--prompt", initial_prompt[:220]])
            expected_srts = [Path(f"{out_prefix}.srt")]
            engine_tag = f"whisper.cpp ({threads} 執行緒)"

        if log:
            log(tr_log(f"[Whisper GGML] 啟動 {cli_path.name} [{engine_tag}]（模型：{ggml_model.name}）..."))

        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        proc = subprocess.Popen(
            cmd,
            cwd=str(ggml_model.parent),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="ignore",
            env=_sanitized_subprocess_env(),
            creationflags=creationflags,
        )
        out_lines: List[str] = []
        try:
            assert proc.stdout is not None
            for ln in proc.stdout:
                if cancel_event is not None and cancel_event.is_set():
                    _terminate_process_tree(proc)
                    raise RuntimeError(tr_log("使用者已中止轉錄。"))
                s = ln.strip()
                if s:
                    out_lines.append(s)
            proc.wait(timeout=3600)
        finally:
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except Exception:
                pass
            if proc.poll() is None:
                _terminate_process_tree(proc)

        srt_file = next((p for p in expected_srts if p.is_file()), None)
        if proc.returncode != 0 or srt_file is None:
            tail = "\n".join(out_lines[-6:])
            raise RuntimeError(tr_log(f"本機 GGML CLI 轉錄失敗（exit={proc.returncode}）：{tail}"))
        return parse_srt_text(srt_file.read_text(encoding="utf-8", errors="ignore"))
    finally:
        shutil.rmtree(td_path, ignore_errors=True)


def transcribe_media_to_segments(
    media_path: Path,
    *,
    engine: str = ENGINE_AUTO,
    model_size: str = "large-v3-turbo",
    ggml_cli_path: str = "",
    ggml_model_path: str = "",
    language: str = "zh",
    initial_prompt: str = "",
    vad_filter: bool = True,
    start_sec: Optional[float] = None,
    duration_sec: Optional[float] = None,
    cancel_event: Optional[threading.Event] = None,
    log: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    device: str = "auto",
    device_state: Optional[Dict[str, str]] = None,
) -> List[SrtSegment]:
    """
    統一跨顯卡語音轉錄入口：依電腦硬體自動挑選最合適的引擎，回傳時間軸對齊的 SrtSegment 清單。
    """
    if not media_path.is_file():
        raise FileNotFoundError(tr_log(f"找不到媒體檔案：{media_path}"))

    # 若選用使用者自行安裝的跨世代／自訂語音模型（custom:<slug>）
    try:
        from custom_asr import get_custom_asr_model, is_custom_engine_key, transcribe_wav_with_custom_model
    except Exception:
        is_custom_engine_key = lambda _k: False  # type: ignore[assignment]
        get_custom_asr_model = lambda _k: None  # type: ignore[assignment]
        transcribe_wav_with_custom_model = None  # type: ignore[assignment]

    if is_custom_engine_key(engine):
        cm = get_custom_asr_model(engine)
        if cm is None or transcribe_wav_with_custom_model is None:
            raise RuntimeError(tr_log(f"找不到指定的自訂語音模型（{engine}），請先於「🧩 自訂模型」確認設定。"))
        eff_prompt_c = initial_prompt.strip()
        if progress_cb:
            progress_cb(5.0, tr_log(f"正在抽取音訊：{media_path.name}"))
        with tempfile.TemporaryDirectory(prefix="vt_srt_") as td:
            wav_path = _extract_wav_16k_mono(
                media_path,
                Path(td) / "audio_16k.wav",
                start_sec=start_sec,
                duration_sec=duration_sec,
            )
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError(tr_log("使用者已中止轉錄。"))
            if progress_cb:
                progress_cb(-1.0, tr_log(f"使用自訂模型「{cm.name}」轉錄中..."))
            release_cached_whisper_models(log=log)
            raw_list = transcribe_wav_with_custom_model(
                cm,
                wav_path,
                language=language,
                initial_prompt=eff_prompt_c,
                ggml_cli_path=ggml_cli_path,
                cancel_event=cancel_event,
                log=log,
            )
            segs = [
                SrtSegment(
                    start_sec=float(r["start"]),
                    end_sec=float(r["end"]),
                    text=str(r["text"]),
                )
                for r in raw_list
            ]
            segs = filter_hallucination_segments(segs, log=log, allow_song_repeats=not bool(vad_filter))
            segs = _strip_segments_trailing_punctuation(segs)
            if progress_cb:
                progress_cb(100.0, tr_log(f"完成（共 {len(segs)} 句字幕）"))
            return segs

    device = _normalize_whisper_device(device_state.get("device", device) if device_state is not None else device)
    caps = detect_whisper_capabilities(ggml_cli_path, ggml_model_path, device=device)
    valid_explicit = (
        ENGINE_FASTER_WHISPER,
        ENGINE_WHISPER_CPP,
        ENGINE_OPENAI_WHISPER,
        ENGINE_COHERE_2B,
        ENGINE_COHERE_NANO,
    )
    chosen = engine if engine in valid_explicit else caps["recommended"]

    # 若選用 Cohere Transcribe 2（選配隔離子進程）：解除事前語言白名單限制，所有語言皆可直接嘗試，
    # 僅在尚未安裝執行檔或底層執行期拋出不支援例外時，才記錄錯誤並優雅退回 Whisper
    cohere_cli: Optional[Path] = None
    cohere_model: Optional[Path] = None
    cohere_variant = "nano" if chosen == ENGINE_COHERE_NANO else "2b"
    if chosen in COHERE_ENGINES:
        cohere_cli = find_cohere_transcribe_cli()
        cohere_model = find_cohere_model_path(cohere_variant)
        if cohere_cli is None:
            if log:
                log(
                    tr_log("[Cohere Transcribe 2] 尚未安裝選配執行檔（bin/cohere_transcribe/），"
                    "已自動無縫退回原本的 Whisper 轉錄管線。")
                )
            chosen = caps["recommended"]

    # 若指定 GGML 引擎但未設定有效檔案，給出明確提示或於 auto 模式退回
    cli_p = find_default_ggml_cli(ggml_cli_path)
    mdl_p = find_default_ggml_model(ggml_model_path)
    if chosen == ENGINE_WHISPER_CPP and (cli_p is None or mdl_p is None):
        if engine == ENGINE_WHISPER_CPP:
            raise RuntimeError(
                tr_log("選擇了「本機 GGML / whisper.cpp」引擎，但尚未指定有效的 whisper-cli.exe 執行檔或 .bin 模型檔！\n"
                "請先選擇您的 .bin 模型檔（例如 ggml-large-v2.bin）與 whisper-cli.exe 路徑，或改選「自動適配（依硬體挑最快 Whisper）」。")
            )
        chosen = ENGINE_FASTER_WHISPER if caps["has_faster_whisper"] else ENGINE_OPENAI_WHISPER

    eff_prompt = initial_prompt.strip()
    if not eff_prompt and (language or "").strip().lower() in ("zh", "zh-tw"):
        eff_prompt = "以下是繁體中文的實況對話字幕，中文請一律使用台灣繁體中文，採影片字幕風格，每行句尾不加逗號與句號"

    if progress_cb:
        progress_cb(5.0, tr_log(f"正在抽取音訊：{media_path.name}"))

    with tempfile.TemporaryDirectory(prefix="vt_srt_") as td:
        wav_path = _extract_wav_16k_mono(
            media_path,
            Path(td) / "audio_16k.wav",
            start_sec=start_sec,
            duration_sec=duration_sec,
        )
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError(tr_log("使用者已中止轉錄。"))

        if chosen in COHERE_ENGINES and cohere_cli is not None:
            try:
                if progress_cb:
                    lbl_v = "Nano (450M)" if cohere_variant == "nano" else "(2B)"
                    progress_cb(-1.0, tr_log(f"使用 Cohere Transcribe 2 {lbl_v} 轉錄中..."))
                segs = _transcribe_via_cohere_cli(
                    wav_path,
                    cohere_cli,
                    variant=cohere_variant,
                    model_path=cohere_model,
                    language=language,
                    cancel_event=cancel_event,
                    log=log,
                )
                segs = filter_hallucination_segments(segs, log=log, allow_song_repeats=not bool(vad_filter))
                segs = _strip_segments_trailing_punctuation(segs)
                if progress_cb:
                    progress_cb(100.0, tr_log(f"完成（共 {len(segs)} 句字幕）"))
                return segs
            except Exception as exc:
                if cancel_event is not None and cancel_event.is_set():
                    raise
                if log:
                    log(tr_log(f"[Cohere Transcribe 2] 執行失敗（{exc}），已自動無縫退回 Whisper 引擎繼續處理..."))
                chosen = caps["recommended"]

        if chosen == ENGINE_WHISPER_CPP and cli_p is not None and mdl_p is not None:
            if progress_cb:
                progress_cb(-1.0, tr_log(f"使用 GGML ({mdl_p.name}) 轉錄中..."))
            segs = _transcribe_via_whisper_cpp(
                wav_path,
                cli_p,
                mdl_p,
                language=language,
                initial_prompt=eff_prompt,
                cancel_event=cancel_event,
                log=log,
            )
            segs = filter_hallucination_segments(segs, log=log, allow_song_repeats=not bool(vad_filter))
            segs = _strip_segments_trailing_punctuation(segs)
            if progress_cb:
                progress_cb(100.0, tr_log(f"完成（共 {len(segs)} 句字幕）"))
            return segs

        if chosen == ENGINE_FASTER_WHISPER or (chosen != ENGINE_OPENAI_WHISPER and caps["has_faster_whisper"]):
            kw: Dict[str, Any] = {
                "beam_size": 5,
                "vad_filter": bool(vad_filter),
                "word_timestamps": True,
                "no_speech_threshold": 0.6 if vad_filter else 0.88,
                "log_prob_threshold": -1.0 if vad_filter else -1.5,
                "compression_ratio_threshold": 2.4 if vad_filter else 2.6,
                "condition_on_previous_text": False,
            }
            if vad_filter:
                kw["vad_parameters"] = {
                    "threshold": 0.32,
                    "min_silence_duration_ms": 600,
                    "speech_pad_ms": 300,
                }
            kw["language"] = language.strip() if (language and language.strip()) else None
            if eff_prompt:
                kw["initial_prompt"] = eff_prompt
            def _run_fw(active_device: str) -> List[SrtSegment]:
                if progress_cb:
                    progress_cb(15.0, tr_log(f"載入 faster-whisper ({model_size}) 中..."))
                model = _get_cached_faster_whisper(model_size, log=log, device=active_device)
                seg_iter, info = model.transcribe(str(wav_path), **kw)
                total_dur = max(1.0, float(getattr(info, "duration", 0.0) or duration_sec or 1.0))
                result: List[SrtSegment] = []
                for seg in seg_iter:
                    if cancel_event is not None and cancel_event.is_set():
                        raise RuntimeError(tr_log("使用者已中止轉錄。"))
                    txt = str(seg.text or "").strip()
                    if not txt:
                        continue
                    words = getattr(seg, "words", None)
                    if words:
                        s_t = float(getattr(words[0], "start", seg.start))
                        e_t = float(getattr(words[-1], "end", seg.end))
                    else:
                        s_t, e_t = float(seg.start), float(seg.end)
                    result.append(SrtSegment(s_t, max(s_t + 0.1, e_t), txt))
                    if progress_cb:
                        pct = min(98.0, 20.0 + (e_t / total_dur) * 78.0)
                        progress_cb(pct, tr_log(f"轉錄中 {format_srt_timestamp(e_t)} ({len(result)} 句)..."))
                return result

            active_device = device_state.get("device", device) if device_state is not None else device
            try:
                out = _run_fw(active_device)
            except Exception as exc:
                if active_device == "cpu" or not is_cuda_runtime_load_error(exc):
                    raise
                release_cached_whisper_models(log=None)
                if device_state is not None:
                    device_state["device"] = "cpu"
                if log:
                    log(t("whisper.cuda_fallback_retry"))
                out = _run_fw("cpu")
            out = filter_hallucination_segments(out, log=log, allow_song_repeats=not bool(vad_filter))
            out = _strip_segments_trailing_punctuation(out)
            if progress_cb:
                progress_cb(100.0, tr_log(f"完成（共 {len(out)} 句字幕）"))
            return out

        if caps["has_openai_whisper"]:
            if progress_cb:
                progress_cb(-1.0, tr_log(f"使用 openai-whisper ({model_size}) 轉錄中..."))
            import whisper  # type: ignore

            with _MODEL_LOCK:
                key = ("openai_whisper", model_size)
                model = _MODEL_CACHE.get(key)
            if model is None:
                release_cached_whisper_models(log=log)
                loaded_model = whisper.load_model(model_size)
                with _MODEL_LOCK:
                    _MODEL_CACHE[key] = loaded_model
                    model = loaded_model
            kw = {"task": "transcribe"}
            kw["language"] = language.strip() if (language and language.strip()) else None
            if eff_prompt:
                kw["initial_prompt"] = eff_prompt
            res = model.transcribe(str(wav_path), **kw)
            out = [
                SrtSegment(float(s["start"]), float(s["end"]), str(s.get("text", "")).strip())
                for s in (res.get("segments") or [])
                if str(s.get("text", "")).strip()
            ]
            out = filter_hallucination_segments(out, log=log, allow_song_repeats=not bool(vad_filter))
            out = _strip_segments_trailing_punctuation(out)
            if progress_cb:
                progress_cb(100.0, tr_log(f"完成（共 {len(out)} 句字幕）"))
            return out

        raise RuntimeError(
            tr_log("找不到可用的 Whisper 轉錄引擎！\n"
            "• NVIDIA 顯卡或一般電腦：請執行 `pip install -r requirements-whisper.txt` 安裝 faster-whisper\n"
            "• AMD / Intel 顯卡：可下載 whisper.cpp 的 whisper-cli.exe 並搭配您的 ggml-*.bin 模型使用。")
        )
