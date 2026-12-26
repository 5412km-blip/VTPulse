"""跨世代自訂語音模型（Custom ASR）外掛管理與隔離執行模組

支援四種通用驅動，完全不污染主 .venv（Python 3.9.9）：
1. faster_whisper  : CTranslate2 / faster-whisper 相容模型（HF Repo ID 或本機資料夾）
2. ggml_bin        : 本機 GGML / whisper.cpp .bin 模型（支援本機匯入或 URL 下載，吃全顯卡 DirectCompute）
3. hf_transformers : Hugging Face Transformers 隔離環境模型（Python 3.11 + CUDA，支援 HF Token 與額外套件）
4. nemo_or_cmd     : NeMo 隔離環境模型（如 BlackBear-ASR / Parakeet / .nemo 檔）或任意自訂外部指令範本
"""

from __future__ import annotations

import json
from i18n import tr_log
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

CUSTOM_ENGINE_PREFIX = "custom:"

BACKEND_FASTER_WHISPER = "faster_whisper"
BACKEND_GGML_BIN = "ggml_bin"
BACKEND_HF_TRANSFORMERS = "hf_transformers"
BACKEND_NEMO = "nemo"
BACKEND_EXTERNAL_CMD = "external_cmd"

BACKEND_LABEL_TO_KEY: Dict[str, str] = {
    "Hugging Face Transformers（實驗性・不保證相容，隔離環境）": BACKEND_HF_TRANSFORMERS,
    "NeMo 框架（實驗性・依模型權重原生語系，不支援語系切換）": BACKEND_NEMO,
    "faster-whisper / CTranslate2（HF Repo 或本機資料夾）": BACKEND_FASTER_WHISPER,
    "本機 GGML .bin 檔（全顯卡 DirectCompute GPU）": BACKEND_GGML_BIN,
    "自訂外部指令 / Python 腳本（參數陣列執行，不經 Shell）": BACKEND_EXTERNAL_CMD,
}
BACKEND_KEY_TO_LABEL: Dict[str, str] = {v: k for k, v in BACKEND_LABEL_TO_KEY.items()}

PROJECT_ROOT = Path(__file__).resolve().parent
CUSTOM_ASR_REGISTRY_PATH = PROJECT_ROOT / "custom_asr_models.json"
CUSTOM_ASR_BASE_DIR = PROJECT_ROOT / "bin" / "custom_asr"

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_SENSITIVE_ENV_NAMES = {
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY", "CLIPPER_OPENAI_API_KEY",
    "COHERE_API_KEY", "ANTHROPIC_API_KEY", "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN",
    "HUGGINGFACEHUB_API_TOKEN",
}


def _is_local_only_privacy_enabled() -> bool:
    """回傳行程級「🔒 僅本機模式」是否啟用。"""
    return os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"


def is_official_huggingface_url(url: str) -> bool:
    """僅允許透過 HTTPS 傳送 HF Token 至官方 Hugging Face 網域（huggingface.co / hf.co 及其子網域）。"""
    raw = str(url or "").strip()
    if not raw:
        return False
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return False
    if parsed.scheme.lower() != "https":
        return False
    if "@" in (parsed.netloc or ""):
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    return host in ("huggingface.co", "hf.co") or host.endswith(".huggingface.co") or host.endswith(".hf.co")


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
                        creationflags=_CREATE_NO_WINDOW,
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
    """第三方 ASR 子程序不繼承主程式的 API／模型存取金鑰；強制注入 UTF-8，僅本機模式時注入離線旗標。"""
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


def _has_visible_nvidia_hardware() -> bool:
    """檢查本機是否有可見的 NVIDIA GPU（尊重 CUDA_VISIBLE_DEVICES，不要求主環境先裝 CUDA DLL）。"""
    try:
        from whisper_engine import _has_visible_nvidia_hardware as _we_has_nv

        return bool(_we_has_nv())
    except Exception:
        return False


def _venv_has_packages(py_exe: Path, package_names: Tuple[str, ...]) -> List[str]:
    """快速檢查隔離 venv 的 site-packages 是否齊備指定套件目錄，回傳缺項清單。"""
    venv_root = py_exe.parent.parent
    site_candidates = [venv_root / "Lib" / "site-packages"]
    if (venv_root / "lib").is_dir():
        site_candidates.extend((venv_root / "lib").glob("python*/site-packages"))
    missing: List[str] = []
    for pkg in package_names:
        found = any(
            (site / pkg).is_dir() or (site / f"{pkg}.py").is_file()
            for site in site_candidates
            if site.is_dir()
        )
        if not found:
            missing.append(pkg)
    return missing


@dataclass
class CustomAsrModel:
    model_id: str          # 例如 "custom:blackbear_asr"
    name: str              # 顯示名稱（下拉選單會顯示為「🧩 <name>」）
    backend: str           # BACKEND_*
    source: str            # HF Repo ID / .bin URL / 本機檔案或資料夾路徑
    hf_token: str = ""     # 選填：需授權模型用的 Hugging Face Token
    extra_pip: str = ""    # 選填：額外安裝的 pip 套件（空白分隔）
    custom_cmd: str = ""   # 選填：external_cmd 模式用的指令範本（{audio} {output} {lang}）
    local_path: str = ""   # 安裝／下載完成後的本機檔案或資料夾路徑
    notes: str = ""        # 備註說明
    trust_remote_code: bool = False  # HF Transformers 專用：預設關閉，需使用者明確勾選才啟用

    @property
    def engine_label(self) -> str:
        return f"🧩 {self.name}"

    def slug(self) -> str:
        raw = self.model_id
        if raw.startswith(CUSTOM_ENGINE_PREFIX):
            raw = raw[len(CUSTOM_ENGINE_PREFIX):]
        cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw).strip("_").lower()
        return cleaned or "model"


def make_custom_model_id(name: str, existing_ids: Optional[set[str]] = None) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", (name or "").strip()).strip("_").lower()
    if not slug:
        slug = "asr_model"
    base = f"{CUSTOM_ENGINE_PREFIX}{slug}"
    if not existing_ids or base not in existing_ids:
        return base
    idx = 2
    while f"{base}_{idx}" in existing_ids:
        idx += 1
    return f"{base}_{idx}"


def is_custom_engine_key(engine_key: str) -> bool:
    return str(engine_key or "").startswith(CUSTOM_ENGINE_PREFIX)


def load_custom_asr_models() -> List[CustomAsrModel]:
    if not CUSTOM_ASR_REGISTRY_PATH.is_file():
        return []
    try:
        raw = json.loads(CUSTOM_ASR_REGISTRY_PATH.read_text(encoding="utf-8"))
        items = raw.get("models", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        out: List[CustomAsrModel] = []
        seen: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            mid = str(item.get("model_id") or "").strip()
            name = str(item.get("name") or "").strip()
            backend = str(item.get("backend") or BACKEND_HF_TRANSFORMERS).strip()
            source = str(item.get("source") or "").strip()
            if not mid or not name or mid in seen:
                continue
            if not mid.startswith(CUSTOM_ENGINE_PREFIX):
                mid = f"{CUSTOM_ENGINE_PREFIX}{mid}"
            seen.add(mid)
            out.append(
                CustomAsrModel(
                    model_id=mid,
                    name=name,
                    backend=backend,
                    source=source,
                    hf_token=str(item.get("hf_token") or "").strip(),
                    extra_pip=str(item.get("extra_pip") or "").strip(),
                    custom_cmd=str(item.get("custom_cmd") or "").strip(),
                    local_path=str(item.get("local_path") or "").strip(),
                    notes=str(item.get("notes") or "").strip(),
                    trust_remote_code=bool(item.get("trust_remote_code", False)),
                )
            )
        return out
    except Exception:
        return []


def save_custom_asr_models(models: List[CustomAsrModel]) -> None:
    """以原子寫入（先寫同目錄暫存檔＋限縮權限＋fsync＋os.replace）落盤自訂模型設定檔。"""
    payload = {"version": 1, "models": [asdict(m) for m in models]}
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    CUSTOM_ASR_REGISTRY_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".custom_asr_models_",
        suffix=".tmp",
        dir=str(CUSTOM_ASR_REGISTRY_PATH.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(text)
            fp.flush()
            try:
                os.fsync(fp.fileno())
            except OSError:
                pass
        os.replace(str(tmp_path), str(CUSTOM_ASR_REGISTRY_PATH))
        try:
            os.chmod(CUSTOM_ASR_REGISTRY_PATH, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def get_custom_asr_model(model_id: str) -> Optional[CustomAsrModel]:
    for m in load_custom_asr_models():
        if m.model_id == model_id:
            return m
    return None


def upsert_custom_asr_model(model: CustomAsrModel) -> List[CustomAsrModel]:
    models = load_custom_asr_models()
    replaced = False
    for idx, cur in enumerate(models):
        if cur.model_id == model.model_id:
            models[idx] = model
            replaced = True
            break
    if not replaced:
        models.append(model)
    save_custom_asr_models(models)
    return models


def delete_custom_asr_model(model_id: str, *, remove_files: bool = False) -> List[CustomAsrModel]:
    models = load_custom_asr_models()
    target = next((m for m in models if m.model_id == model_id), None)
    kept = [m for m in models if m.model_id != model_id]
    save_custom_asr_models(kept)
    if remove_files and target is not None:
        env_dir = CUSTOM_ASR_BASE_DIR / target.slug()
        if env_dir.is_dir():
            shutil.rmtree(env_dir, ignore_errors=True)
    return kept


def _find_uv_exe() -> Optional[Path]:
    cands = [
        PROJECT_ROOT / "bin" / "cohere_transcribe" / "uv.exe",
        CUSTOM_ASR_BASE_DIR / "uv.exe",
        Path(shutil.which("uv") or ""),
    ]
    for c in cands:
        if c and c.is_file():
            return c
    return None


def _ensure_uv_exe(log: Optional[Callable[[str], None]] = None) -> Path:
    existing = _find_uv_exe()
    if existing is not None:
        return existing
    if _is_local_only_privacy_enabled():
        raise RuntimeError(tr_log("🔒 目前已啟用「僅本機模式」，已阻擋連網下載 uv.exe。"))
    CUSTOM_ASR_BASE_DIR.mkdir(parents=True, exist_ok=True)
    uv_zip = CUSTOM_ASR_BASE_DIR / "uv.zip"
    uv_exe = CUSTOM_ASR_BASE_DIR / "uv.exe"
    url = "https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip"
    if log:
        log(tr_log("[自訂模型] 正在下載獨立環境建置工具 uv.exe..."))
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=90) as resp, uv_zip.open("wb") as fp:
        shutil.copyfileobj(resp, fp)
    import zipfile

    with zipfile.ZipFile(uv_zip, "r") as zf:
        for member in zf.namelist():
            if member.lower().endswith("uv.exe"):
                with zf.open(member) as src, uv_exe.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
                break
    uv_zip.unlink(missing_ok=True)
    if not uv_exe.is_file():
        raise RuntimeError(tr_log("下載 uv.exe 失敗，請確認網路連線後重試。"))
    return uv_exe


def _get_shared_hf_venv_python() -> Optional[Path]:
    """優先重用已建置的 Python 3.11 + PyTorch CUDA 隔離環境（先看 custom_asr/hf_shared，次看 cohere_transcribe）"""
    for cand in (
        CUSTOM_ASR_BASE_DIR / "hf_shared" / ".venv" / "Scripts" / "python.exe",
        PROJECT_ROOT / "bin" / "cohere_transcribe" / ".venv" / "Scripts" / "python.exe",
    ):
        if cand.is_file():
            return cand
    return None


def _get_nemo_venv_python(model: CustomAsrModel) -> Path:
    return CUSTOM_ASR_BASE_DIR / model.slug() / ".venv" / "Scripts" / "python.exe"


def get_custom_model_install_status(model: CustomAsrModel) -> Tuple[bool, str]:
    """回傳 (是否已就緒, 狀態短文字)"""
    if model.backend == BACKEND_GGML_BIN:
        p = Path(model.local_path or model.source)
        if p.is_file():
            mb = p.stat().st_size / (1024 * 1024)
            return True, f"已就緒（{mb:.0f} MB）"
        return False, "尚未下載／找不到 .bin 檔"
    if model.backend == BACKEND_FASTER_WHISPER:
        src = model.local_path or model.source
        if src and Path(src).is_dir():
            return True, "已就緒（本機資料夾）"
        if src:
            return True, "就緒（首次執行自動快取）"
        return False, "未填寫來源"
    if model.backend == BACKEND_HF_TRANSFORMERS:
        py = _get_shared_hf_venv_python()
        if py is None:
            return False, "尚未安裝隔離環境"
        missing_pkgs = _venv_has_packages(py, ("torch", "transformers", "soundfile"))
        if missing_pkgs:
            return False, f"隔離環境缺少套件：{', '.join(missing_pkgs)}"
        if model.local_path and Path(model.local_path).is_dir():
            return True, "已安裝（本機權重）"
        return True, "環境就緒（執行時載入）"
    if model.backend == BACKEND_NEMO:
        py = _get_nemo_venv_python(model)
        worker = CUSTOM_ASR_BASE_DIR / model.slug() / "nemo_worker.py"
        if not py.is_file() or not worker.is_file():
            return False, "尚未安裝 NeMo 環境"
        missing_pkgs = _venv_has_packages(py, ("torch", "nemo", "soundfile"))
        if missing_pkgs:
            return False, f"NeMo 環境缺少套件：{', '.join(missing_pkgs)}"
        return True, "已安裝隔離環境"
    if model.backend == BACKEND_EXTERNAL_CMD:
        if model.custom_cmd.strip():
            return True, "已設定外部指令"
        return False, "尚未填寫指令範本"
    return False, "未知後端"


def _run_streamed_cmd(
    cmd: List[str],
    *,
    env: Optional[Dict[str, str]] = None,
    cwd: Optional[Path] = None,
    cancel_event: Optional[threading.Event] = None,
    log: Optional[Callable[[str], None]] = None,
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
        creationflags=_CREATE_NO_WINDOW,
    )
    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            if cancel_event is not None and cancel_event.is_set():
                _terminate_process_tree(proc)
                raise RuntimeError(tr_log("使用者已中止安裝。"))
            s = line.rstrip()
            if not s:
                continue
            if is_transient_progress_line(s):
                if progress_cb:
                    pct = extract_progress_percent(s)
                    progress_cb(pct if pct is not None else -1.0, s.strip()[:100])
                continue
            if log:
                log(s)
        try:
            return proc.wait(timeout=3600)
        except subprocess.TimeoutExpired as exc:
            _terminate_process_tree(proc)
            raise RuntimeError(tr_log("隔離子行程執行逾時（超過 60 分鐘），已強制終止。")) from exc
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass
        if proc.poll() is None:
            _terminate_process_tree(proc)


_HF_GENERIC_WORKER_PY = r'''"""通用 Hugging Face Transformers 語音轉錄獨立子進程"""
from __future__ import annotations
import argparse, json, os, sys
from pathlib import Path

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--audio", required=True)
    ap.add_argument("--source", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--lang", default="")
    ap.add_argument("--token", default="")
    ap.add_argument("--trust-remote-code", action="store_true", default=False)
    args = ap.parse_args()

    if args.token:
        os.environ["HF_TOKEN"] = args.token
        os.environ["HUGGING_FACE_HUB_TOKEN"] = args.token

    import torch
    import soundfile as sf
    from transformers import pipeline

    device = 0 if torch.cuda.is_available() else -1
    dtype = torch.float16 if torch.cuda.is_available() else torch.float32
    print(f"[HF-ASR] 載入模型：{args.source} (device={'cuda' if device == 0 else 'cpu'}, trust_remote_code={bool(args.trust_remote_code)})", flush=True)

    pipe_kwargs = {
        "task": "automatic-speech-recognition",
        "model": args.source,
        "device": device,
        "torch_dtype": dtype,
        "trust_remote_code": bool(args.trust_remote_code),
    }
    if args.token:
        pipe_kwargs["token"] = args.token
    asr = pipeline(**pipe_kwargs)

    data, sr = sf.read(args.audio, dtype="float32")
    if getattr(data, "ndim", 1) > 1:
        data = data.mean(axis=1)
    total_dur = float(len(data)) / float(sr) if sr else 0.0

    gen_kwargs = {}
    if args.lang:
        gen_kwargs["language"] = args.lang

    res = None
    attempts = []
    if gen_kwargs:
        attempts.append((True, True))
        attempts.append((True, False))
        attempts.append((False, True))
        attempts.append((False, False))
    else:
        attempts.append((True, False))
        attempts.append((False, False))

    last_exc = None
    for ts_mode, use_lang in attempts:
        try:
            call_kw = {"chunk_length_s": 30, "batch_size": 4}
            if ts_mode:
                call_kw["return_timestamps"] = True
            if use_lang and gen_kwargs:
                call_kw["generate_kwargs"] = gen_kwargs
            res = asr({"array": data, "sampling_rate": sr}, **call_kw)
            last_exc = None
            break
        except Exception as exc:
            last_exc = exc
            print(f"[HF-ASR] 參數組合 (ts={ts_mode}, lang={use_lang}) 不相容，自動改用相容模式：{exc}", flush=True)
    if last_exc is not None:
        raise last_exc

    segs = []
    if isinstance(res, dict) and isinstance(res.get("chunks"), list) and res["chunks"]:
        for ch in res["chunks"]:
            txt = str(ch.get("text") or "").strip()
            if not txt:
                continue
            ts = ch.get("timestamp") or (0.0, total_dur)
            s = float(ts[0]) if ts[0] is not None else 0.0
            e = float(ts[1]) if (len(ts) > 1 and ts[1] is not None) else min(total_dur, s + 5.0)
            if e <= s:
                e = s + 0.5
            segs.append({"start": round(s, 3), "end": round(e, 3), "text": txt})
    else:
        txt = str((res or {}).get("text") if isinstance(res, dict) else res or "").strip()
        if txt:
            print("[HF-ASR][警告] 模型未回傳詞／分段時間戳，已退回單段全時長字幕，請於輸出後微調時間軸。", flush=True)
            segs.append({"start": 0.0, "end": round(max(0.5, total_dur), 3), "text": txt})

    Path(args.output).write_text(json.dumps({"segments": segs}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[HF-ASR] 完成，共 {len(segs)} 段字幕。", flush=True)
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
'''

_NEMO_GENERIC_WORKER_PY = r'''"""通用 NVIDIA NeMo ASR（如 BlackBear-ASR / Parakeet / .nemo）獨立子進程"""
from __future__ import annotations
import argparse, json, os, sys
from pathlib import Path

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--audio", required=True)
    ap.add_argument("--source", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--lang", default="")
    ap.add_argument("--token", default="")
    args = ap.parse_args()

    if args.token:
        os.environ["HF_TOKEN"] = args.token
        os.environ["HUGGING_FACE_HUB_TOKEN"] = args.token

    import torch
    import soundfile as sf
    import nemo.collections.asr as nemo_asr

    src_p = Path(args.source)
    if args.lang:
        print(f"[NeMo-ASR] 提示：NeMo 模型依權重原生語系辨識，已忽略 --lang={args.lang}", flush=True)
    print(f"[NeMo-ASR] 載入模型：{args.source}", flush=True)
    if src_p.is_file() and src_p.suffix.lower() == ".nemo":
        model = nemo_asr.models.ASRModel.restore_from(str(src_p))
    else:
        model = nemo_asr.models.ASRModel.from_pretrained(model_name=args.source)

    if torch.cuda.is_available():
        model = model.cuda()
    model.eval()

    data, sr = sf.read(args.audio, dtype="float32")
    if getattr(data, "ndim", 1) > 1:
        data = data.mean(axis=1)
    total_dur = float(len(data)) / float(sr) if sr else 0.0

    # 長音訊每 30 秒切塊送入 NeMo，避免 VRAM 爆掉並保留時間軸
    chunk_sec = 30.0
    step_samples = int(chunk_sec * sr)
    segs = []
    tmp_dir = Path(args.output).parent
    idx = 0
    pos = 0
    while pos < len(data):
        end_pos = min(len(data), pos + step_samples)
        chunk = data[pos:end_pos]
        if len(chunk) < int(sr * 0.2):
            break
        c_wav = tmp_dir / f"nemo_chunk_{idx:04d}.wav"
        sf.write(str(c_wav), chunk, sr)
        t0 = pos / float(sr)
        t1 = end_pos / float(sr)
        try:
            hyps = model.transcribe([str(c_wav)], batch_size=1)
        except TypeError:
            hyps = model.transcribe([str(c_wav)])
        c_wav.unlink(missing_ok=True)
        txt = ""
        if hyps:
            first = hyps[0]
            txt = getattr(first, "text", None) or (first[0] if isinstance(first, (list, tuple)) and first else str(first))
            txt = str(txt or "").strip()
        if txt:
            segs.append({"start": round(t0, 3), "end": round(max(t0 + 0.3, t1), 3), "text": txt})
        pos = end_pos
        idx += 1

    Path(args.output).write_text(json.dumps({"segments": segs}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[NeMo-ASR] 完成，共 {len(segs)} 段字幕。", flush=True)
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
'''


def install_custom_asr_model(
    model: CustomAsrModel,
    *,
    cancel_event: Optional[threading.Event] = None,
    log: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
) -> CustomAsrModel:
    """下載並安裝指定自訂模型的隔離環境與權重（完全不更動主 .venv）"""
    CUSTOM_ASR_BASE_DIR.mkdir(parents=True, exist_ok=True)
    model_dir = CUSTOM_ASR_BASE_DIR / model.slug()
    model_dir.mkdir(parents=True, exist_ok=True)

    env = _sanitized_subprocess_env()
    if model.hf_token:
        # 安裝／下載階段明確授權時才把 HF Token 傳給隔離環境。
        env["HF_TOKEN"] = model.hf_token
        env["HUGGING_FACE_HUB_TOKEN"] = model.hf_token

    if model.backend == BACKEND_GGML_BIN:
        src = model.source.strip()
        if not src:
            raise ValueError(tr_log("請填寫 .bin 檔案本機路徑或下載網址。"))
        if src.lower().startswith(("http://", "https://")):
            if _is_local_only_privacy_enabled():
                raise RuntimeError(tr_log("🔒 目前已啟用「僅本機模式」，已阻擋連網下載自訂 GGML 模型。"))
            fname = Path(src.split("?")[0]).name or f"{model.slug()}.bin"
            if not fname.lower().endswith(".bin"):
                fname += ".bin"
            dst = model_dir / fname
            if log:
                log(tr_log(f"[自訂 GGML] 正在下載 {fname} → {dst} ..."))
            headers = {"User-Agent": "Mozilla/5.0"}
            if model.hf_token:
                if is_official_huggingface_url(src):
                    headers["Authorization"] = f"Bearer {model.hf_token}"
                elif log:
                    log(tr_log("[自訂 GGML] 下載網址非官方 Hugging Face HTTPS 網域，為防憑證外洩已自動省略 HF Token。"))
            req = urllib.request.Request(src, headers=headers)
            with urllib.request.urlopen(req, timeout=180) as resp, dst.open("wb") as fp:
                total = int(resp.headers.get("Content-Length") or 0)
                done = 0
                last_pct = -1
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        dst.unlink(missing_ok=True)
                        raise RuntimeError(tr_log("使用者已中止下載。"))
                    buf = resp.read(1024 * 512)
                    if not buf:
                        break
                    fp.write(buf)
                    done += len(buf)
                    if total > 0:
                        pct = int(done * 100 / total)
                        if progress_cb:
                            progress_cb(
                                float(done) * 100.0 / float(total),
                                tr_log(f"下載 {fname}：{pct}% ({done // (1024*1024)} / {total // (1024*1024)} MB)"),
                            )
                        if log and pct >= last_pct + 25:
                            last_pct = pct
                            log(tr_log(f"[自訂 GGML] 下載進度：{pct}% ({done // (1024*1024)} / {total // (1024*1024)} MB)"))
            model.local_path = str(dst)
        else:
            p = Path(src)
            if not p.is_file():
                raise FileNotFoundError(tr_log(f"找不到指定的 GGML .bin 檔案：{p}"))
            model.local_path = str(p)
        upsert_custom_asr_model(model)
        if log:
            log(tr_log(f"[自訂 GGML] 安裝完成：{model.local_path}"))
        return model

    if model.backend == BACKEND_FASTER_WHISPER:
        src = model.source.strip()
        if not src:
            raise ValueError(tr_log("請填寫 Hugging Face CTranslate2 Repo ID 或本機資料夾路徑。"))
        if Path(src).is_dir():
            model.local_path = str(Path(src))
            upsert_custom_asr_model(model)
            if log:
                log(tr_log(f"[自訂 faster-whisper] 已連結本機模型資料夾：{model.local_path}"))
            return model
        if _is_local_only_privacy_enabled():
            raise RuntimeError(tr_log("🔒 目前已啟用「僅本機模式」，已阻擋連網預載 faster-whisper 模型。"))
        if log:
            log(tr_log(f"[自訂 faster-whisper] 正在透過 huggingface_hub 預載模型：{src} ..."))
        from huggingface_hub import snapshot_download

        local_dir = snapshot_download(
            repo_id=src,
            token=model.hf_token or None,
        )
        model.local_path = str(local_dir)
        upsert_custom_asr_model(model)
        if log:
            log(tr_log(f"[自訂 faster-whisper] 下載完成：{local_dir}"))
        return model

    if model.backend == BACKEND_HF_TRANSFORMERS:
        if _is_local_only_privacy_enabled():
            raise RuntimeError(tr_log("🔒 目前已啟用「僅本機模式」，已阻擋連網安裝自訂 HF 模型與隔離環境。"))
        py = _get_shared_hf_venv_python()
        uv_exe = _ensure_uv_exe(log=log)
        if py is None:
            shared_dir = CUSTOM_ASR_BASE_DIR / "hf_shared"
            shared_dir.mkdir(parents=True, exist_ok=True)
            venv_dir = shared_dir / ".venv"
            if log:
                log(tr_log("[自訂 HF 模型] 正在建立獨立 Python 3.11 隔離環境（不影響主 .venv）..."))
            rc = _run_streamed_cmd([str(uv_exe), "venv", str(venv_dir), "--python", "3.11"], env=env, cancel_event=cancel_event, log=log, progress_cb=progress_cb)
            if rc != 0:
                raise RuntimeError(tr_log(f"建立隔離環境失敗（代碼 {rc}）。"))
            py = venv_dir / "Scripts" / "python.exe"
            has_nv_gpu = _has_visible_nvidia_hardware()
            if log:
                log(tr_log(f"[自訂 HF 模型] 正在安裝 PyTorch ({'CUDA 12.4 GPU' if has_nv_gpu else 'CPU'}) + transformers + soundfile ..."))
            pkgs = [str(uv_exe), "pip", "install", "--python", str(py)]
            if has_nv_gpu:
                pkgs.extend(["--extra-index-url", "https://download.pytorch.org/whl/cu124"])
            pkgs.extend(["torch", "transformers", "accelerate", "soundfile", "sentencepiece", "huggingface_hub"])
            rc = _run_streamed_cmd(pkgs, env=env, cancel_event=cancel_event, log=log, progress_cb=progress_cb)
            if rc != 0:
                raise RuntimeError(tr_log(f"安裝 PyTorch / transformers 失敗（代碼 {rc}）。"))
        if model.extra_pip.strip():
            extras = [p for p in model.extra_pip.strip().split() if p]
            if log:
                log(tr_log(f"[自訂 HF 模型] 正在安裝額外套件：{' '.join(extras)} ..."))
            rc = _run_streamed_cmd(
                [str(uv_exe), "pip", "install", "--python", str(py), *extras],
                env=env,
                cancel_event=cancel_event,
                log=log,
                progress_cb=progress_cb,
            )
            if rc != 0:
                raise RuntimeError(tr_log(f"安裝額外套件失敗（代碼 {rc}）。"))

        worker_p = CUSTOM_ASR_BASE_DIR / "hf_worker.py"
        worker_p.write_text(_HF_GENERIC_WORKER_PY, encoding="utf-8")

        src = model.source.strip()
        if src and not Path(src).is_dir():
            if log:
                log(tr_log(f"[自訂 HF 模型] 正在下載模型權重：{src} ..."))
            dl_code = (
                "import os, sys; from huggingface_hub import snapshot_download; "
                "p = snapshot_download(repo_id=sys.argv[1], token=os.environ.get('HF_TOKEN') or None); "
                "print('DOWNLOADED_PATH=' + p, flush=True)"
            )
            dl_lines: List[str] = []

            def _cap(line: str) -> None:
                dl_lines.append(line)
                if log:
                    log(line)

            rc = _run_streamed_cmd([str(py), "-c", dl_code, src], env=env, cancel_event=cancel_event, log=_cap, progress_cb=progress_cb)
            if rc != 0:
                raise RuntimeError(
                    tr_log(f"下載模型權重失敗（代碼 {rc}）。若為需授權模型，請先至 Hugging Face 頁面點選同意授權並填入 HF Token。")
                )
            for ln in dl_lines:
                if ln.startswith("DOWNLOADED_PATH="):
                    model.local_path = ln.split("=", 1)[1].strip()
        elif src and Path(src).is_dir():
            model.local_path = src

        upsert_custom_asr_model(model)
        if log:
            log(tr_log(f"[自訂 HF 模型] 安裝完成：{model.name}"))
        return model

    if model.backend == BACKEND_NEMO:
        if _is_local_only_privacy_enabled():
            raise RuntimeError(tr_log("🔒 目前已啟用「僅本機模式」，已阻擋連網安裝自訂 NeMo 模型與隔離環境。"))
        uv_exe = _ensure_uv_exe(log=log)
        venv_dir = model_dir / ".venv"
        py = venv_dir / "Scripts" / "python.exe"
        if not py.is_file():
            if log:
                log(tr_log(f"[自訂 NeMo] 正在為「{model.name}」建立專屬 Python 3.11 隔離環境..."))
            rc = _run_streamed_cmd([str(uv_exe), "venv", str(venv_dir), "--python", "3.11"], env=env, cancel_event=cancel_event, log=log, progress_cb=progress_cb)
            if rc != 0:
                raise RuntimeError(tr_log(f"建立 NeMo 隔離環境失敗（代碼 {rc}）。"))
        has_nv_gpu = _has_visible_nvidia_hardware()
        if log:
            log(tr_log(f"[自訂 NeMo] 正在安裝 PyTorch ({'CUDA 12.4 GPU' if has_nv_gpu else 'CPU'}) + nemo_toolkit[asr]（首次需數分鐘）..."))
        base_pkgs = [str(uv_exe), "pip", "install", "--python", str(py)]
        if has_nv_gpu:
            base_pkgs.extend(["--extra-index-url", "https://download.pytorch.org/whl/cu124"])
        base_pkgs.extend(["torch", "soundfile", "nemo_toolkit[asr]", "huggingface_hub"])
        if model.extra_pip.strip():
            base_pkgs.extend(p for p in model.extra_pip.strip().split() if p)
        rc = _run_streamed_cmd(base_pkgs, env=env, cancel_event=cancel_event, log=log, progress_cb=progress_cb)
        if rc != 0:
            raise RuntimeError(tr_log(f"安裝 NeMo 套件失敗（代碼 {rc}）。"))

        worker_p = model_dir / "nemo_worker.py"
        worker_p.write_text(_NEMO_GENERIC_WORKER_PY, encoding="utf-8")

        src = model.source.strip()
        if src and not Path(src).is_file() and not Path(src).is_dir():
            if log:
                log(tr_log(f"[自訂 NeMo] 正在預先下載權重：{src} ..."))
            dl_code = (
                "import os, sys; from huggingface_hub import snapshot_download; "
                "p = snapshot_download(repo_id=sys.argv[1], token=os.environ.get('HF_TOKEN') or None); "
                "print('DOWNLOADED_PATH=' + p, flush=True)"
            )
            rc = _run_streamed_cmd([str(py), "-c", dl_code, src], env=env, cancel_event=cancel_event, log=log, progress_cb=progress_cb)
            if rc != 0:
                raise RuntimeError(
                    tr_log(f"下載 NeMo 模型權重失敗（代碼 {rc}）。若為需授權模型（例如 BlackBear-ASR），請確認已於 Hugging Face 同意授權並填入 HF Token。")
                )
        elif src and (Path(src).is_file() or Path(src).is_dir()):
            model.local_path = src

        upsert_custom_asr_model(model)
        if log:
            log(tr_log(f"[自訂 NeMo] 安裝完成：{model.name}"))
        return model

    if model.backend == BACKEND_EXTERNAL_CMD:
        if not model.custom_cmd.strip():
            raise ValueError(tr_log("請填寫外部指令範本（可使用 {audio}、{output}、{lang} 佔位符）。"))
        upsert_custom_asr_model(model)
        if log:
            log(tr_log(f"[自訂外部指令] 已儲存設定：{model.name}"))
        return model

    raise ValueError(tr_log(f"不支援的後端類型：{model.backend}"))


def build_external_cmd_args(
    tpl: str,
    *,
    audio: str,
    output: str,
    lang: str = "",
    source: str = "",
) -> List[str]:
    """將外部指令範本安全拆成參數陣列（不經系統 Shell），再替換佔位符。"""
    raw_tokens = shlex.split(tpl, posix=(os.name != "nt"))
    if not raw_tokens:
        raise RuntimeError(tr_log("自訂外部指令範本為空。"))
    args: List[str] = []
    for tok in raw_tokens:
        if len(tok) >= 2 and ((tok[0] == '"' and tok[-1] == '"') or (tok[0] == "'" and tok[-1] == "'")):
            tok = tok[1:-1]
        tok = (
            tok.replace("{audio}", audio)
            .replace("{output}", output)
            .replace("{lang}", lang)
            .replace("{source}", source)
        )
        args.append(tok)
    return args


def transcribe_wav_with_custom_model(
    model: CustomAsrModel,
    wav_path: Path,
    *,
    language: str = "zh",
    initial_prompt: str = "",
    ggml_cli_path: str = "",
    cancel_event: Optional[threading.Event] = None,
    log: Optional[Callable[[str], None]] = None,
) -> List[Dict[str, Any]]:
    """使用自訂模型轉錄 16kHz 單聲道 WAV，回傳標準 [{'start', 'end', 'text'}, ...]"""
    extra_env: Dict[str, str] = {}
    tok = (model.hf_token or "").strip()
    if tok:
        extra_env["HF_TOKEN"] = tok
        extra_env["HUGGING_FACE_HUB_TOKEN"] = tok
    env = _sanitized_subprocess_env(extra_env or None)

    if model.backend == BACKEND_GGML_BIN:
        from whisper_engine import _transcribe_via_whisper_cpp, find_default_ggml_cli

        cli_p = find_default_ggml_cli(ggml_cli_path)
        mdl_p = Path(model.local_path or model.source)
        if cli_p is None:
            raise RuntimeError(tr_log("找不到本機 GGML 執行檔（bin/whisper_gpu/whisper-cli.exe）。"))
        if not mdl_p.is_file():
            raise FileNotFoundError(tr_log(f"找不到自訂 GGML 模型檔：{mdl_p}"))
        segs = _transcribe_via_whisper_cpp(
            wav_path,
            cli_p,
            mdl_p,
            language=language,
            initial_prompt=initial_prompt,
            cancel_event=cancel_event,
            log=log,
        )
        return [{"start": s.start_sec, "end": s.end_sec, "text": s.text} for s in segs]

    if model.backend == BACKEND_FASTER_WHISPER:
        from whisper_engine import _get_cached_faster_whisper

        src = model.local_path or model.source
        if not src:
            raise RuntimeError(tr_log(f"自訂模型「{model.name}」未指定來源路徑或 Repo ID。"))
        fw_model = _get_cached_faster_whisper(src, log=log)
        kw: Dict[str, Any] = {
            "beam_size": 5,
            "vad_filter": True,
            "vad_parameters": {
                "min_silence_duration_ms": 450,
                "speech_pad_ms": 180,
            },
        }
        if language:
            kw["language"] = language
        if initial_prompt:
            kw["initial_prompt"] = initial_prompt
        raw_iter, _info = fw_model.transcribe(str(wav_path), **kw)
        out_segs: List[Dict[str, Any]] = []
        for seg in raw_iter:
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError(tr_log("使用者已中止轉錄。"))
            txt = str(getattr(seg, "text", "") or "").strip()
            if txt:
                out_segs.append(
                    {
                        "start": float(getattr(seg, "start", 0.0)),
                        "end": float(getattr(seg, "end", 0.0)),
                        "text": txt,
                    }
                )
        return out_segs

    with tempfile.TemporaryDirectory(prefix="vt_casr_") as td:
        out_json = Path(td) / "result.json"
        if model.backend == BACKEND_HF_TRANSFORMERS:
            py = _get_shared_hf_venv_python()
            if py is None:
                raise RuntimeError(
                    tr_log(f"自訂模型「{model.name}」的隔離環境尚未安裝，請先在「🧩 自訂模型」點選「下載並安裝」。")
                )
            worker_p = CUSTOM_ASR_BASE_DIR / "hf_worker.py"
            CUSTOM_ASR_BASE_DIR.mkdir(parents=True, exist_ok=True)
            worker_p.write_text(_HF_GENERIC_WORKER_PY, encoding="utf-8")
            src = model.local_path or model.source
            cmd = [
                str(py), "-u", str(worker_p),
                "--audio", str(wav_path),
                "--source", src,
                "--output", str(out_json),
                "--lang", (language or "").strip(),
            ]
            # HF Token 僅透過子程序環境變數（env["HF_TOKEN"]）傳遞，絕不寫入命令列避免被其他行程窺視
            if model.trust_remote_code:
                cmd.append("--trust-remote-code")
            rc = _run_streamed_cmd(cmd, env=env, cancel_event=cancel_event, log=log)
            if rc != 0:
                raise RuntimeError(tr_log(f"自訂 HF 模型執行失敗（代碼 {rc}）。"))

        elif model.backend == BACKEND_NEMO:
            py = _get_nemo_venv_python(model)
            worker_p = CUSTOM_ASR_BASE_DIR / model.slug() / "nemo_worker.py"
            if not py.is_file():
                raise RuntimeError(
                    tr_log(f"自訂 NeMo 模型「{model.name}」尚未安裝隔離環境，請先在「🧩 自訂模型」點選「下載並安裝」。")
                )
            worker_p.parent.mkdir(parents=True, exist_ok=True)
            if (not worker_p.is_file()) or (worker_p.read_text(encoding="utf-8") != _NEMO_GENERIC_WORKER_PY):
                worker_p.write_text(_NEMO_GENERIC_WORKER_PY, encoding="utf-8")
            src = model.local_path or model.source
            cmd = [
                str(py), "-u", str(worker_p),
                "--audio", str(wav_path),
                "--source", src,
                "--output", str(out_json),
                "--lang", (language or "").strip(),
            ]
            # HF Token 僅透過子程序環境變數（env["HF_TOKEN"]）傳遞，絕不寫入命令列
            rc = _run_streamed_cmd(cmd, env=env, cancel_event=cancel_event, log=log)
            if rc != 0:
                raise RuntimeError(tr_log(f"自訂 NeMo 模型執行失敗（代碼 {rc}）。"))

        elif model.backend == BACKEND_EXTERNAL_CMD:
            tpl = model.custom_cmd.strip()
            if not tpl:
                raise RuntimeError(tr_log(f"自訂外部指令「{model.name}」尚未填寫指令範本。"))
            cmd_args = build_external_cmd_args(
                tpl,
                audio=str(wav_path),
                output=str(out_json),
                lang=(language or "").strip(),
                source=model.local_path or model.source,
            )
            proc = subprocess.Popen(
                cmd_args,
                shell=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                creationflags=_CREATE_NO_WINDOW,
            )
            assert proc.stdout is not None
            try:
                from progress_utils import is_transient_progress_line

                for line in proc.stdout:
                    if cancel_event is not None and cancel_event.is_set():
                        _terminate_process_tree(proc)
                        raise RuntimeError(tr_log("使用者已中止轉錄。"))
                    s = line.rstrip()
                    if s and log and not is_transient_progress_line(s):
                        log(s)
                try:
                    rc = proc.wait(timeout=3600)
                except subprocess.TimeoutExpired as exc:
                    _terminate_process_tree(proc)
                    raise RuntimeError(tr_log("自訂外部指令執行逾時（超過 60 分鐘），已強制終止。")) from exc
            finally:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
                if proc.poll() is None:
                    _terminate_process_tree(proc)
            if rc != 0:
                raise RuntimeError(tr_log(f"自訂外部指令執行失敗（代碼 {rc}）。"))
        else:
            raise ValueError(tr_log(f"不支援的後端類型：{model.backend}"))

        if not out_json.is_file():
            raise RuntimeError(tr_log(f"自訂模型未產生結果檔：{out_json}"))
        data = json.loads(out_json.read_text(encoding="utf-8"))
        raw_segs = data.get("segments", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
        out: List[Dict[str, Any]] = []
        for s in raw_segs:
            if not isinstance(s, dict):
                continue
            txt = str(s.get("text") or "").strip()
            if not txt:
                continue
            st = float(s.get("start") or 0.0)
            ed = float(s.get("end") or (st + 0.5))
            if ed <= st:
                ed = st + 0.5
            out.append({"start": st, "end": ed, "text": txt})
        return out
