"""env_check.py - 環境健檢／首次啟動精靈與去敏感化診斷報告產生器"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
import urllib.error
import urllib.request
import webbrowser
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from i18n import apply_i18n_to_widget_tree, get_language, t, tr_log
from ui_theme import THEME_PALETTES, create_scrollable_frame, resolve_theme_name
from version import (
    APP_VERSION,
    STATUS_LOCAL_ONLY,
    STATUS_UP_TO_DATE,
    STATUS_UPDATE_AVAILABLE,
    check_github_update,
)

STATUS_OK = "ok"
STATUS_WARN = "warn"
STATUS_ERROR = "error"

GROUP_REQUIRED = "required"
GROUP_OPTIONAL = "optional"

_STATUS_ICON = {
    STATUS_OK: "✅",
    STATUS_WARN: "⚠️",
    STATUS_ERROR: "❌",
}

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

_URL_YTDLP_RELEASES = "https://github.com/yt-dlp/yt-dlp/releases/latest"
_URL_YTDLP_OFFICIAL_EXE = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe"
_URL_YTDLP_OFFICIAL_SHA256 = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/SHA2-256SUMS"
_URL_STREAMLINK_RELEASES = "https://github.com/streamlink/windows-builds/releases/latest"
_URL_STREAMLINK_API_LATEST = "https://api.github.com/repos/streamlink/windows-builds/releases/latest"
_URL_FFMPEG_BUILDS = "https://www.gyan.dev/ffmpeg/builds/"
_URL_NODEJS = "https://nodejs.org/"
_URL_DENO = "https://deno.com/"


@dataclass
class EnvCheckItem:
    key: str
    group: str
    title_key: str
    status: str
    summary: str
    detail: str = ""
    version: str = ""
    action_kind: str = ""
    action_label_key: str = ""
    action_target: str = ""
    uninstall_component: str = ""
    disk_size_bytes: int = 0


# 嚴格白名單：僅允許一鍵安全卸載專案 bin/ 下之獨立隔離選配子資料夾
# 絕不包含系統共用工具（FFmpeg、Deno）或核心下載器（bin/yt-dlp.exe）
ISOLATED_UNINSTALL_WHITELIST: Dict[str, Tuple[str, ...]] = {
    "streamlink": ("bin", "streamlink"),
    "cuda_runtime": ("bin", "cuda_runtime"),
    "audio_separator": ("bin", "audio_separator"),
    "cohere_transcribe": ("bin", "cohere_transcribe"),
    "speaker_diarization": ("bin", "diarization"),
}

_ISOLATED_UNINSTALL_TITLE_KEYS: Dict[str, str] = {
    "streamlink": "env_check.item_streamlink",
    "cuda_runtime": "env_check.item_cuda",
    "audio_separator": "env_check.item_audio_separator",
    "cohere_transcribe": "env_check.item_cohere_transcribe",
    "speaker_diarization": "env_check.item_speaker_diarization",
}


def resolve_isolated_uninstall_dir(
    component: str,
    project_root: Optional[Path] = None,
) -> Path:
    """
    嚴格白名單路徑解析與雙重 resolve() 邊界驗證：
    - 僅接受 ISOLATED_UNINSTALL_WHITELIST 內鍵名，拒絕任何外部路徑、相對跳層（..）或符號連結逃逸。
    - 強制驗證目標必為 <project_root>/bin/ 之直屬隔離子資料夾。
    """
    if not isinstance(component, str):
        raise ValueError(t("env_check.uninstall_not_allowed"))
    comp = component.strip().lower()
    rel_parts = ISOLATED_UNINSTALL_WHITELIST.get(comp)
    if not rel_parts or len(rel_parts) != 2 or rel_parts[0] != "bin":
        raise ValueError(t("env_check.uninstall_not_allowed"))

    root = (Path(project_root) if project_root is not None else Path(__file__).resolve().parent).resolve()
    raw_bin = root / "bin"
    if raw_bin.is_symlink():
        raise ValueError(t("env_check.uninstall_not_allowed"))
    bin_root = raw_bin.resolve()
    try:
        bin_root.relative_to(root)
    except ValueError as exc:
        raise ValueError(t("env_check.uninstall_not_allowed")) from exc

    raw_target = root.joinpath(*rel_parts)
    if raw_target.is_symlink():
        raise ValueError(t("env_check.uninstall_not_allowed"))
    resolved_target = raw_target.resolve()
    if resolved_target == bin_root or resolved_target == root or resolved_target.parent != bin_root:
        raise ValueError(t("env_check.uninstall_not_allowed"))
    try:
        resolved_target.relative_to(bin_root)
    except ValueError as exc:
        raise ValueError(t("env_check.uninstall_not_allowed")) from exc
    return resolved_target


def compute_directory_size_bytes(directory: Path) -> int:
    """計算指定目錄實際磁碟佔用位元組數（不追蹤符號連結，避免越界或迴圈）。"""
    total = 0
    try:
        p = Path(directory)
        if not p.is_dir() or p.is_symlink():
            return 0
        for dirpath, _dirnames, filenames in os.walk(p, followlinks=False):
            for fname in filenames:
                fp = Path(dirpath) / fname
                try:
                    st = fp.lstat()
                    total += int(st.st_size)
                except OSError:
                    continue
    except OSError:
        return 0
    return total


def format_approx_disk_size(size_bytes: int) -> str:
    """將位元組數格式化為友善的四語約略空間文字（例如「約 1.8 GB」、「約 245 MB」）。"""
    val = max(0, int(size_bytes or 0))
    if val >= 1024 * 1024 * 1024:
        human = f"{val / (1024 * 1024 * 1024):.1f} GB"
    elif val >= 1024 * 1024:
        mb = val / (1024 * 1024)
        human = f"{mb:.0f} MB" if mb >= 10 else f"{mb:.1f} MB"
    elif val >= 1024:
        human = f"{val / 1024:.0f} KB"
    else:
        human = "< 1 KB" if val > 0 else "0 B"
    return t("env_check.disk_size_approx", size=human)


def _release_resident_handles_for_uninstall(component: str) -> None:
    """移除 CUDA／ASR 隔離元件前先安全釋放快取中的常駐模型句柄與 DLL 掃描快取。"""
    comp = str(component or "").strip().lower()
    if comp in ("cuda_runtime", "cohere_transcribe"):
        try:
            import whisper_engine

            whisper_engine.release_cached_whisper_models()
            if hasattr(whisper_engine, "_CT2_DLL_SCAN_CACHE"):
                whisper_engine._CT2_DLL_SCAN_CACHE.clear()
        except Exception:
            pass


def uninstall_isolated_component(
    component: Any,
    *,
    project_root: Optional[Path] = None,
    active_tasks_check: Optional[Callable[[], bool]] = None,
    is_busy: Optional[bool] = None,
    target_path_override: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    安全卸載專案 bin/ 內白名單隔離選配元件：
    1. 嚴格驗證白名單鍵名與 resolve() 位於 <project_root>/bin/ 內（絕不誤刪外部檔案）。
    2. 檢查是否有任務執行中（is_busy 或 active_tasks_check()），忙碌時拒絕移除防止鎖檔。
    3. 與安裝共用全域互斥鎖，釋放常駐模型句柄後以 rmtree 移除並回傳釋放空間與結果。
    """
    comp = str(component or "").strip().lower() if isinstance(component, str) else ""
    try:
        target_dir = resolve_isolated_uninstall_dir(comp, project_root=project_root)
    except ValueError:
        return {
            "ok": False,
            "component": sanitize_env_api_text(comp, 64),
            "status": "not_allowed",
            "freed_bytes": 0,
            "target_path": "",
            "message": t("env_check.uninstall_not_allowed"),
        }

    # 若外部測試或呼叫端額外傳入路徑覆寫，仍強制驗證其 resolve() 必須精確等於白名單目標，防路徑逃逸
    if target_path_override is not None:
        try:
            root = (Path(project_root) if project_root is not None else Path(__file__).resolve().parent).resolve()
            bin_root = (root / "bin").resolve()
            override_p = Path(target_path_override)
            if override_p.is_symlink():
                raise ValueError("symlink not allowed")
            resolved_ov = override_p.resolve()
            resolved_ov.relative_to(bin_root)
            if resolved_ov != target_dir:
                raise ValueError("path escape rejected")
        except Exception:
            return {
                "ok": False,
                "component": comp,
                "status": "not_allowed",
                "freed_bytes": 0,
                "target_path": "",
                "message": t("env_check.uninstall_not_allowed"),
            }

    busy_now = bool(is_busy) if is_busy is not None else False
    if not busy_now and callable(active_tasks_check):
        try:
            busy_now = bool(active_tasks_check())
        except Exception:
            busy_now = True
    if busy_now:
        return {
            "ok": False,
            "component": comp,
            "status": "busy",
            "freed_bytes": 0,
            "target_path": str(target_dir),
            "message": t("env_check.uninstall_busy_msg"),
        }

    if not _ENV_INSTALL_MUTEX.acquire(blocking=False):
        return {
            "ok": False,
            "component": comp,
            "status": "busy",
            "freed_bytes": 0,
            "target_path": str(target_dir),
            "message": t("env_check.uninstall_busy_msg"),
        }

    try:
        if not target_dir.exists():
            return {
                "ok": False,
                "component": comp,
                "status": "not_found",
                "freed_bytes": 0,
                "target_path": str(target_dir),
                "message": t("env_check.uninstall_not_found"),
            }
        if not target_dir.is_dir() or target_dir.is_symlink():
            return {
                "ok": False,
                "component": comp,
                "status": "not_allowed",
                "freed_bytes": 0,
                "target_path": str(target_dir),
                "message": t("env_check.uninstall_not_allowed"),
            }

        freed_bytes = compute_directory_size_bytes(target_dir)
        _release_resident_handles_for_uninstall(comp)

        def _handle_readonly(func: Callable[..., Any], path: str, _exc_info: Any) -> None:
            try:
                os.chmod(path, 0o700)
                func(path)
            except Exception:
                raise

        shutil.rmtree(str(target_dir), onerror=_handle_readonly)
        _refresh_env_caches_after_install()
        disp_name = t(_ISOLATED_UNINSTALL_TITLE_KEYS.get(comp, comp))
        size_txt = format_approx_disk_size(freed_bytes)
        return {
            "ok": True,
            "component": comp,
            "status": "removed",
            "freed_bytes": freed_bytes,
            "target_path": str(target_dir),
            "message": t("env_check.uninstall_success", name=disp_name, size=size_txt),
        }
    except Exception as exc:
        disp_name = t(_ISOLATED_UNINSTALL_TITLE_KEYS.get(comp, comp))
        return {
            "ok": False,
            "component": comp,
            "status": "failed",
            "freed_bytes": 0,
            "target_path": str(target_dir),
            "message": t("env_check.uninstall_fail_msg", name=disp_name, error=str(exc)[:180]),
        }
    finally:
        try:
            _ENV_INSTALL_MUTEX.release()
        except RuntimeError:
            pass


@dataclass
class EnvCheckReport:
    items: List[EnvCheckItem] = field(default_factory=list)
    has_required_missing: bool = False
    os_info: str = ""
    python_version: str = ""
    winget_available: bool = False


def _read_registry_path_values() -> List[str]:
    """透過標準庫 winreg 讀取 HKLM 與 HKCU 的 Path 設定值（僅於 Windows 執行）。"""
    if os.name != "nt":
        return []
    import winreg

    raw_values: List[str] = []
    targets = (
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
        (winreg.HKEY_CURRENT_USER, r"Environment"),
    )
    for hive, subkey in targets:
        try:
            with winreg.OpenKey(hive, subkey, 0, winreg.KEY_READ) as key:
                val, _vtype = winreg.QueryValueEx(key, "Path")
                if isinstance(val, str) and val.strip():
                    raw_values.append(val)
        except OSError:
            continue
    return raw_values


def refresh_windows_process_path() -> str:
    """
    即時重讀 Windows 註冊表（HKLM 與 HKCU）的 Path，並納入 WinGet Links 等常見工具路徑，
    與目前行程 os.environ['PATH'] 合併去重（保留既有專案目錄與 .venv\\Scripts 的高優先順序）。
    非 Windows 平台安全略過並回傳原 PATH。
    """
    current_path = os.environ.get("PATH", "")
    if os.name != "nt":
        return current_path

    merged: List[str] = []
    seen: set[str] = set()

    def _add_entries(raw_str: str) -> None:
        if not raw_str:
            return
        expanded = os.path.expandvars(raw_str)
        for part in expanded.split(os.pathsep):
            cleaned = part.strip().strip('"').strip()
            if not cleaned:
                continue
            norm = os.path.normcase(os.path.normpath(cleaned))
            if norm not in seen:
                seen.add(norm)
                merged.append(cleaned)

    # 1. 優先保留現有行程 PATH（維持專案目錄與 .venv\Scripts 的高優先順序）
    _add_entries(current_path)

    # 2. 合併 Windows 註冊表 HKLM 與 HKCU 的最新 Path
    for reg_val in _read_registry_path_values():
        _add_entries(reg_val)

    # 3. 納入常見 WinGet Links 與本機工具路徑（僅納入實際存在的目錄）
    extra_dirs: List[str] = []
    local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
    if local_appdata:
        extra_dirs.append(str(Path(local_appdata) / "Microsoft" / "WinGet" / "Links"))
    prog_files = os.environ.get("ProgramFiles", "").strip()
    if prog_files:
        extra_dirs.append(str(Path(prog_files) / "nodejs"))
        extra_dirs.append(str(Path(prog_files) / "ffmpeg" / "bin"))
    user_profile = os.environ.get("USERPROFILE", "").strip()
    if user_profile:
        extra_dirs.append(str(Path(user_profile) / ".deno" / "bin"))

    for d in extra_dirs:
        try:
            if Path(d).is_dir():
                _add_entries(d)
        except OSError:
            continue

    new_path = os.pathsep.join(merged)
    os.environ["PATH"] = new_path
    return new_path


def _parse_ytdlp_sha256_sums(sums_text: str, filename: str = "yt-dlp.exe") -> str:
    """從官方 SHA2-256SUMS 文字中擷取指定檔名對應的 64 碼 SHA-256 雜湊值。"""
    target_low = filename.strip().lower()
    for raw_line in str(sums_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = re.match(r"^([0-9a-fA-F]{64})\s+\*?(.+?)$", line)
        if m and m.group(2).strip().lower() == target_low:
            return m.group(1).lower()
    return ""


def download_standalone_yt_dlp(
    target_dir: Optional[Path] = None,
    *,
    progress_cb: Optional[Callable[[str], None]] = None,
    local_only: Optional[bool] = None,
    timeout_sec: float = 60.0,
    min_size_bytes: int = 1024 * 1024,
) -> Tuple[bool, str]:
    """
    從 yt-dlp 官方 GitHub Releases 單鍵下載獨立版 yt-dlp.exe 至 bin/yt-dlp.exe：
    - 嚴格遵守僅本機模式（VTCLIP_LOCAL_ONLY_PRIVACY=1 時立即攔截）。
    - 下載至 .tmp 暫存檔，驗證檔案大小、Windows PE 標頭（b'MZ'）與官方 SHA2-256SUMS 雜湊。
    - 驗證通過後以 os.replace() 原子替換目標檔（含短暫鎖檔重試），不污染主 .venv。
    """
    eff_local_only = (
        bool(local_only) if local_only is not None else False
    ) or (os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1")
    if eff_local_only:
        return False, t("env_check.ytdlp_dl_local_only")

    dest_dir = Path(target_dir) if target_dir is not None else (Path(__file__).resolve().parent / "bin")
    dest_exe = dest_dir / "yt-dlp.exe"
    tmp_exe = dest_dir / "yt-dlp.exe.tmp"

    headers = {"User-Agent": "VTPulse/2.0 (Windows; Python urllib)"}
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        if progress_cb:
            progress_cb(t("env_check.ytdlp_dl_fetching_sha"))
        sha_req = urllib.request.Request(_URL_YTDLP_OFFICIAL_SHA256, headers=headers, method="GET")
        with urllib.request.urlopen(sha_req, timeout=timeout_sec) as sha_resp:
            sha_text = sha_resp.read(256 * 1024).decode("utf-8", errors="replace")
        expected_sha = _parse_ytdlp_sha256_sums(sha_text, "yt-dlp.exe")
        if not expected_sha:
            return False, t("env_check.ytdlp_dl_sha_missing")

        if progress_cb:
            progress_cb(t("env_check.ytdlp_dl_downloading"))
        exe_req = urllib.request.Request(_URL_YTDLP_OFFICIAL_EXE, headers=headers, method="GET")
        hasher = hashlib.sha256()
        total_written = 0
        header_bytes = b""
        with urllib.request.urlopen(exe_req, timeout=timeout_sec) as resp, tmp_exe.open("wb") as fp:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                if len(header_bytes) < 2:
                    header_bytes += chunk[: 2 - len(header_bytes)]
                fp.write(chunk)
                hasher.update(chunk)
                total_written += len(chunk)

        if progress_cb:
            progress_cb(t("env_check.ytdlp_dl_verifying"))

        if total_written < int(min_size_bytes) or header_bytes != b"MZ":
            tmp_exe.unlink(missing_ok=True)
            return False, t("env_check.ytdlp_dl_invalid_pe")

        actual_sha = hasher.hexdigest().lower()
        if actual_sha != expected_sha:
            tmp_exe.unlink(missing_ok=True)
            return False, t("env_check.ytdlp_dl_sha_mismatch")

        last_err: Optional[OSError] = None
        for attempt in range(4):
            try:
                os.replace(str(tmp_exe), str(dest_exe))
                last_err = None
                break
            except OSError as exc:
                last_err = exc
                if attempt < 3:
                    time.sleep(0.08)
        if last_err is not None:
            tmp_exe.unlink(missing_ok=True)
            return False, t("env_check.ytdlp_dl_replace_failed", error=str(last_err))

        return True, t("env_check.ytdlp_dl_success")
    except Exception as exc:
        try:
            tmp_exe.unlink(missing_ok=True)
        except OSError:
            pass
        return False, t("env_check.ytdlp_dl_failed", error=str(exc)[:180])


def _safe_extract_zip_no_slip(zip_path: Path, dest_dir: Path) -> None:
    """安全解壓 ZIP 並嚴格防範 Zip Slip 路徑穿越（禁止絕對路徑、磁碟機代號與 .. 越界）。"""
    dest_root = Path(dest_dir).resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            raw_name = str(info.filename or "")
            if not raw_name:
                continue
            norm_posix = raw_name.replace("\\", "/")
            if norm_posix.startswith("/") or ":" in norm_posix.split("/")[0]:
                raise ValueError(f"Unsafe zip entry path: {raw_name}")
            parts = [p for p in norm_posix.split("/") if p and p != "."]
            if any(p == ".." for p in parts):
                raise ValueError(f"Zip Slip path traversal detected: {raw_name}")
            target_path = (dest_root / Path(*parts)).resolve() if parts else dest_root
            try:
                target_path.relative_to(dest_root)
            except ValueError as exc:
                raise ValueError(f"Zip Slip target escapes destination: {raw_name}") from exc
            if info.is_dir() or raw_name.endswith(("/", "\\")):
                target_path.mkdir(parents=True, exist_ok=True)
            else:
                target_path.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, target_path.open("wb") as dst:
                    shutil.copyfileobj(src, dst)


def _select_streamlink_portable_asset(release_data: Dict[str, Any]) -> Tuple[str, str, str]:
    """從 streamlink/windows-builds Release JSON 挑選 x86_64 可攜式 ZIP，回傳 (name, url, expected_sha256)。"""
    assets = release_data.get("assets")
    if not isinstance(assets, list):
        return "", "", ""
    picked: Optional[Dict[str, Any]] = None
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip()
        dl_url = str(asset.get("browser_download_url") or "").strip()
        low = name.lower()
        if low.endswith("x86_64.zip") and dl_url.startswith("https://"):
            picked = asset
            break
    if picked is None:
        return "", "", ""
    name = str(picked.get("name") or "").strip()
    dl_url = str(picked.get("browser_download_url") or "").strip()
    expected_sha = ""
    digest_raw = str(picked.get("digest") or "").strip()
    m_dig = re.match(r"^sha256:([0-9a-fA-F]{64})$", digest_raw, re.IGNORECASE)
    if m_dig:
        expected_sha = m_dig.group(1).lower()
    if not expected_sha:
        body_txt = str(release_data.get("body") or "")
        expected_sha = _parse_ytdlp_sha256_sums(body_txt, name)
    return name, dl_url, expected_sha


def download_standalone_streamlink(
    target_dir: Optional[Path] = None,
    *,
    progress_cb: Optional[Callable[[str], None]] = None,
    local_only: Optional[bool] = None,
    timeout_sec: float = 90.0,
) -> Tuple[bool, str]:
    """
    從官方 streamlink/windows-builds 下載最新穩定版 Windows x86_64 可攜式 ZIP 至 bin/streamlink/：
    - 嚴格遵守「🔒 僅本機模式（VTCLIP_LOCAL_ONLY_PRIVACY=1）」。
    - 若 Release 提供 SHA-256 摘要則強制驗證；解壓一律防範 Zip Slip 路徑穿越。
    - 驗證內含 streamlink.exe 後才替換至 bin/streamlink/，完全不污染主 .venv。
    """
    eff_local_only = (
        bool(local_only) if local_only is not None else False
    ) or (os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1")
    if eff_local_only:
        return False, t("env_check.streamlink_dl_local_only")

    import json as _json

    dest_dir = Path(target_dir) if target_dir is not None else (Path(__file__).resolve().parent / "bin" / "streamlink")
    parent_dir = dest_dir.parent
    tmp_zip = parent_dir / f".streamlink_dl_{os.getpid()}.zip.tmp"
    stage_dir = parent_dir / f".streamlink_stage_{os.getpid()}"
    backup_dir = parent_dir / f".streamlink_bak_{os.getpid()}"
    headers = {
        "User-Agent": "VTPulse/2.0 (Windows; Python urllib)",
        "Accept": "application/vnd.github+json",
    }
    try:
        parent_dir.mkdir(parents=True, exist_ok=True)
        if progress_cb:
            progress_cb(t("env_check.streamlink_dl_fetching_meta"))
        meta_req = urllib.request.Request(_URL_STREAMLINK_API_LATEST, headers=headers, method="GET")
        with urllib.request.urlopen(meta_req, timeout=timeout_sec) as resp:
            release_data = _json.loads(resp.read(1024 * 1024).decode("utf-8", errors="replace"))
        if not isinstance(release_data, dict):
            return False, t("env_check.streamlink_dl_asset_missing")

        asset_name, dl_url, expected_sha = _select_streamlink_portable_asset(release_data)
        if not dl_url:
            return False, t("env_check.streamlink_dl_asset_missing")

        if progress_cb:
            progress_cb(t("env_check.streamlink_dl_downloading", name=asset_name))
        dl_req = urllib.request.Request(dl_url, headers={"User-Agent": headers["User-Agent"]}, method="GET")
        hasher = hashlib.sha256()
        total_written = 0
        with urllib.request.urlopen(dl_req, timeout=timeout_sec) as resp, tmp_zip.open("wb") as fp:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                fp.write(chunk)
                hasher.update(chunk)
                total_written += len(chunk)

        if total_written < 1024 * 64:
            return False, t("env_check.streamlink_dl_invalid_zip")

        if progress_cb:
            progress_cb(t("env_check.streamlink_dl_verifying"))
        if expected_sha and hasher.hexdigest().lower() != expected_sha:
            return False, t("env_check.streamlink_dl_sha_mismatch")

        if stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)
        _safe_extract_zip_no_slip(tmp_zip, stage_dir)

        # 若可攜式 ZIP 內包有一層版本資料夾（如 streamlink-7.x.x-py313-x86_64/），自動展平至 bin/streamlink/
        top_entries = list(stage_dir.iterdir())
        effective_root = stage_dir
        if len(top_entries) == 1 and top_entries[0].is_dir():
            effective_root = top_entries[0]

        found_exe = (
            (effective_root / "bin" / "streamlink.exe").is_file()
            or (effective_root / "streamlink.exe").is_file()
        )
        if not found_exe:
            return False, t("env_check.streamlink_dl_exe_missing")

        if backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)
        had_old = dest_dir.exists()
        if had_old:
            os.replace(str(dest_dir), str(backup_dir))
        try:
            os.replace(str(effective_root), str(dest_dir))
        except Exception:
            if had_old and backup_dir.exists() and not dest_dir.exists():
                try:
                    os.replace(str(backup_dir), str(dest_dir))
                except OSError:
                    pass
            raise
        if backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)
        return True, t("env_check.streamlink_dl_success")
    except Exception as exc:
        return False, t("env_check.streamlink_dl_failed", error=str(exc)[:180])
    finally:
        try:
            tmp_zip.unlink(missing_ok=True)
        except OSError:
            pass
        if stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)


def _sanitized_probe_env() -> Dict[str, str]:
    env = os.environ.copy()
    for key in list(env):
        upper = key.upper()
        if upper in _SENSITIVE_ENV_NAMES or "API_KEY" in upper or upper.endswith("_SECRET"):
            env.pop(key, None)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _probe_cmd_first_line(cmd: List[str], timeout_sec: float = 4.0) -> str:
    c_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            env=_sanitized_probe_env(),
            creationflags=c_flags,
        )
        if proc.returncode == 0:
            for line in (proc.stdout or "").splitlines():
                s = line.strip()
                if s:
                    return s
    except Exception:
        pass
    return ""


def sanitize_diagnostic_text(text: str) -> str:
    """移除或遮罩診斷文字中的 API Key、Token、Webhook 網址、密鑰與使用者本機帳號路徑。"""
    s = str(text or "")
    if not s:
        return ""

    # 遮罩使用者家目錄與常見帳號路徑
    home_variants: List[str] = []
    for raw_home in (
        str(Path.home()),
        os.environ.get("USERPROFILE", ""),
        os.environ.get("HOME", ""),
    ):
        cleaned = raw_home.strip()
        if cleaned and len(cleaned) >= 4 and cleaned not in home_variants:
            home_variants.append(cleaned)
    for home_dir in sorted(home_variants, key=len, reverse=True):
        s = re.sub(re.escape(home_dir), "<USER_HOME>", s, flags=re.IGNORECASE)
        slash_home = home_dir.replace("\\", "/")
        if slash_home != home_dir:
            s = re.sub(re.escape(slash_home), "<USER_HOME>", s, flags=re.IGNORECASE)

    s = re.sub(r"(?i)([A-Za-z]:[\\/]+Users[\\/]+)([^\\/\s\"'<>]+)", r"\1<USER>", s)
    s = re.sub(r"(?i)(/(?:Users|home)/)([^/\s\"'<>]+)", r"\1<USER>", s)

    # 遮罩 Apps Script / Webhook ID 與敏感查詢參數
    s = re.sub(
        r"(https?://script\.google(?:usercontent)?\.com/(?:a/)?macros/s/)([^/\s\"'<>]+)",
        r"\1<REDACTED>",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(
        r"(?i)([?&](?:secret|key|api_key|apikey|token|access_token|auth|password)=)([^&\s\"'<>]+)",
        r"\1***",
        s,
    )
    s = re.sub(r"://[^/@\s]+@", "://***@", s)

    # 遮罩常見金鑰格式與鍵值對
    s = re.sub(r"\bAIza[0-9A-Za-z\-_]{12,}\b", "<REDACTED_KEY>", s)
    s = re.sub(r"\bsk-[0-9A-Za-z\-_]{10,}\b", "<REDACTED_KEY>", s)
    s = re.sub(r"\bhf_[0-9A-Za-z]{10,}\b", "<REDACTED_KEY>", s)
    s = re.sub(r"(?i)(Bearer\s+)([0-9A-Za-z\-_\.]{6,})", r"\1***", s)
    s = re.sub(
        r"""(?i)(["']?\b(?:[A-Za-z0-9_]*_)?(?:api_key|apikey|token|secret|password)["']?\s*[=:]\s*)(["']?)([^\s&'",;}\]]+)\2""",
        r"\1\2***\2",
        s,
    )
    return s


def _detect_js_runtime_info() -> Tuple[bool, str, str]:
    """回傳 (是否找到, 執行環境名稱, 版本字串)。"""
    deno_path = shutil.which("deno")
    if deno_path:
        ver_line = _probe_cmd_first_line([deno_path, "--version"])
        m = re.search(r"(\d+\.\d+(?:\.\d+)?)", ver_line)
        return True, "Deno", (m.group(1) if m else "")
    node_path = shutil.which("node")
    if not node_path:
        prog_files = os.environ.get("ProgramFiles", "")
        cands: List[Path] = []
        if prog_files:
            cands.append(Path(prog_files) / "nodejs" / "node.exe")
        cands.append(Path(r"D:\node.js\node.exe"))
        for c in cands:
            if c.is_file():
                node_path = str(c)
                break
    if node_path:
        ver_line = _probe_cmd_first_line([node_path, "--version"])
        return True, "Node.js", ver_line.lstrip("v")
    return False, "", ""


def collect_env_health_report(
    *,
    project_root: Optional[Path] = None,
    whisper_device: str = "auto",
    llm_provider: str = "gemini",
    llm_base_url: str = "",
    sheet_profiles_count: int = 0,
    sheet_has_webhook: bool = False,
) -> EnvCheckReport:
    """彙整所有必備核心與硬體／選配元件的健康狀態（純資料，可在背景執行緒安全呼叫）。"""
    import bot
    import llm_client
    import vocal_separator
    import whisper_engine

    root = Path(project_root) if project_root is not None else Path(__file__).resolve().parent
    # 掃描前先重讀 Windows 註冊表 PATH 並清除舊探測快取，確保 WinGet 新裝元件免重開即被偵測
    refresh_windows_process_path()
    try:
        bot._YTDLP_SUPPORTS_JS_RT.clear()
    except Exception:
        pass
    winget_ok = bool(os.name == "nt" and shutil.which("winget"))
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    os_info = f"{platform.system()} {platform.release()} ({platform.machine()})"

    items: List[EnvCheckItem] = []

    # 1. Python 執行環境
    items.append(
        EnvCheckItem(
            key="python",
            group=GROUP_REQUIRED,
            title_key="env_check.item_python",
            status=STATUS_OK,
            summary=t("env_check.python_ok", version=py_ver),
            detail=t("env_check.python_detail"),
            version=py_ver,
        )
    )

    # 2. yt-dlp（區分獨立版 / .venv 舊版 / 完全缺失）
    yt_bin = bot._get_yt_dlp_bin()
    yt_resolved_raw = shutil.which(yt_bin) or (yt_bin if Path(yt_bin).is_file() else "")
    if not yt_resolved_raw:
        items.append(
            EnvCheckItem(
                key="yt_dlp",
                group=GROUP_REQUIRED,
                title_key="env_check.item_ytdlp",
                status=STATUS_ERROR,
                summary=t("env_check.ytdlp_missing"),
                detail=t("env_check.ytdlp_missing_hint"),
                action_kind="download_ytdlp",
                action_label_key="env_check.btn_download_ytdlp",
                action_target=_URL_YTDLP_RELEASES,
            )
        )
    else:
        yt_ver = _probe_cmd_first_line([yt_resolved_raw, "--version"])
        is_venv_ytdlp = False
        try:
            resolved_p = Path(yt_resolved_raw).resolve()
            is_venv_ytdlp = any(part.lower() == ".venv" for part in resolved_p.parts)
        except OSError:
            pass
        if is_venv_ytdlp:
            items.append(
                EnvCheckItem(
                    key="yt_dlp",
                    group=GROUP_REQUIRED,
                    title_key="env_check.item_ytdlp",
                    status=STATUS_WARN,
                    summary=t("env_check.ytdlp_venv_warn", version=yt_ver or "unknown"),
                    detail=t("env_check.ytdlp_venv_hint"),
                    version=yt_ver,
                    action_kind="download_ytdlp",
                    action_label_key="env_check.btn_download_ytdlp",
                    action_target=_URL_YTDLP_RELEASES,
                )
            )
        else:
            items.append(
                EnvCheckItem(
                    key="yt_dlp",
                    group=GROUP_REQUIRED,
                    title_key="env_check.item_ytdlp",
                    status=STATUS_OK,
                    summary=t("env_check.ytdlp_ok", version=yt_ver or "OK"),
                    detail=t("env_check.ytdlp_ok_detail"),
                    version=yt_ver,
                )
            )

    # 3. FFmpeg 與 FFprobe
    ff_bin = bot.get_ffmpeg_bin()
    fp_bin = bot.get_ffprobe_bin()
    ff_found = Path(ff_bin).is_file() or bool(shutil.which(ff_bin))
    fp_found = Path(fp_bin).is_file() or bool(shutil.which(fp_bin))
    if ff_found and fp_found:
        ff_line = _probe_cmd_first_line([ff_bin, "-version"])
        m_ff = re.search(r"ffmpeg\s+version\s+([^\s]+)", ff_line, re.IGNORECASE)
        ff_ver = m_ff.group(1) if m_ff else ""
        items.append(
            EnvCheckItem(
                key="ffmpeg",
                group=GROUP_REQUIRED,
                title_key="env_check.item_ffmpeg",
                status=STATUS_OK,
                summary=t("env_check.ffmpeg_ok", version=ff_ver or "OK"),
                detail=t("env_check.ffmpeg_ok_detail"),
                version=ff_ver,
            )
        )
    else:
        missing_names = []
        if not ff_found:
            missing_names.append("ffmpeg")
        if not fp_found:
            missing_names.append("ffprobe")
        items.append(
            EnvCheckItem(
                key="ffmpeg",
                group=GROUP_REQUIRED,
                title_key="env_check.item_ffmpeg",
                status=STATUS_ERROR,
                summary=t("env_check.ffmpeg_missing", missing=", ".join(missing_names)),
                detail=t("env_check.ffmpeg_missing_hint"),
                action_kind="winget_ffmpeg" if winget_ok else "open_url",
                action_label_key="env_check.btn_winget_install" if winget_ok else "env_check.btn_open_download",
                action_target="Gyan.FFmpeg" if winget_ok else _URL_FFMPEG_BUILDS,
            )
        )

    # 4. JS Runtime（Deno / Node.js）
    js_found, js_name, js_ver = _detect_js_runtime_info()
    if js_found:
        ver_disp = f"{js_name} {js_ver}".strip()
        items.append(
            EnvCheckItem(
                key="js_runtime",
                group=GROUP_REQUIRED,
                title_key="env_check.item_js_runtime",
                status=STATUS_OK,
                summary=t("env_check.js_ok", runtime=ver_disp),
                detail=t("env_check.js_ok_detail"),
                version=ver_disp,
            )
        )
    else:
        items.append(
            EnvCheckItem(
                key="js_runtime",
                group=GROUP_REQUIRED,
                title_key="env_check.item_js_runtime",
                status=STATUS_WARN,
                summary=t("env_check.js_missing"),
                detail=t("env_check.js_missing_hint"),
                action_kind="winget_deno" if winget_ok else "open_url",
                action_label_key="env_check.btn_winget_install" if winget_ok else "env_check.btn_open_download",
                action_target="DenoLand.Deno" if winget_ok else _URL_NODEJS,
            )
        )

    # 5. FFmpeg 硬體編碼器
    if ff_found:
        try:
            enc_name, _enc_args, _enc_label = bot.detect_best_h264_encoder(force_refresh=True)
        except Exception:
            enc_name = "libx264"
        if enc_name and enc_name != "libx264":
            items.append(
                EnvCheckItem(
                    key="hw_encoder",
                    group=GROUP_OPTIONAL,
                    title_key="env_check.item_hw_encoder",
                    status=STATUS_OK,
                    summary=t("env_check.hw_enc_ok", encoder=enc_name),
                    detail=t("env_check.hw_enc_ok_detail"),
                    version=enc_name,
                )
            )
        else:
            items.append(
                EnvCheckItem(
                    key="hw_encoder",
                    group=GROUP_OPTIONAL,
                    title_key="env_check.item_hw_encoder",
                    status=STATUS_WARN,
                    summary=t("env_check.hw_enc_cpu"),
                    detail=t("env_check.hw_enc_cpu_detail"),
                    version="libx264",
                )
            )
    else:
        items.append(
            EnvCheckItem(
                key="hw_encoder",
                group=GROUP_OPTIONAL,
                title_key="env_check.item_hw_encoder",
                status=STATUS_WARN,
                summary=t("env_check.hw_enc_unavailable"),
                detail=t("env_check.hw_enc_cpu_detail"),
            )
        )

    # 6. NVIDIA GPU 與 Whisper CUDA 狀態
    dev_mode = str(whisper_device or "auto").strip().lower()
    try:
        cuda_status = whisper_engine.get_nvidia_cuda_runtime_status(root)
    except Exception:
        cuda_status = {"has_nvidia": False, "runtime_ready": False}
    has_nv = bool(cuda_status.get("has_nvidia"))
    rt_ready = bool(cuda_status.get("runtime_ready"))
    cuda_isolated_dir = root / "bin" / "cuda_runtime"
    cuda_isolated_exists = cuda_isolated_dir.is_dir() and not cuda_isolated_dir.is_symlink()
    cuda_disk_bytes = compute_directory_size_bytes(cuda_isolated_dir) if cuda_isolated_exists else 0
    cuda_size_suffix = (
        t("env_check.size_suffix", size=format_approx_disk_size(cuda_disk_bytes))
        if cuda_isolated_exists
        else ""
    )
    cuda_uninstall_key = "cuda_runtime" if cuda_isolated_exists else ""
    if dev_mode == "cpu":
        items.append(
            EnvCheckItem(
                key="cuda_runtime",
                group=GROUP_OPTIONAL,
                title_key="env_check.item_cuda",
                status=STATUS_WARN,
                summary=t("env_check.cuda_forced_cpu") + cuda_size_suffix,
                detail=t("env_check.cuda_forced_cpu_detail"),
                version="cpu",
                uninstall_component=cuda_uninstall_key,
                disk_size_bytes=cuda_disk_bytes,
            )
        )
    elif has_nv and rt_ready:
        ct2_ver = str(cuda_status.get("ctranslate2_version") or "")
        items.append(
            EnvCheckItem(
                key="cuda_runtime",
                group=GROUP_OPTIONAL,
                title_key="env_check.item_cuda",
                status=STATUS_OK,
                summary=t("env_check.cuda_ready") + cuda_size_suffix,
                detail=t("env_check.cuda_ready_detail"),
                version=f"CUDA ready (CT2 {ct2_ver})".strip() if ct2_ver else "CUDA ready",
                uninstall_component=cuda_uninstall_key,
                disk_size_bytes=cuda_disk_bytes,
            )
        )
    elif has_nv:
        items.append(
            EnvCheckItem(
                key="cuda_runtime",
                group=GROUP_OPTIONAL,
                title_key="env_check.item_cuda",
                status=STATUS_WARN,
                summary=t("env_check.cuda_missing_dll") + cuda_size_suffix,
                detail=t("env_check.cuda_missing_dll_detail"),
                version="NVIDIA GPU (DLL missing)",
                action_kind="install_cuda",
                action_label_key="cuda_runtime.install_button",
                uninstall_component=cuda_uninstall_key,
                disk_size_bytes=cuda_disk_bytes,
            )
        )
    else:
        items.append(
            EnvCheckItem(
                key="cuda_runtime",
                group=GROUP_OPTIONAL,
                title_key="env_check.item_cuda",
                status=STATUS_WARN,
                summary=t("env_check.cuda_no_nvidia") + cuda_size_suffix,
                detail=t("env_check.cuda_no_nvidia_detail"),
                version="No NVIDIA GPU",
                uninstall_component=cuda_uninstall_key,
                disk_size_bytes=cuda_disk_bytes,
            )
        )

    # 7. PySide6（Qt6 大畫面剪裁器）
    has_pyside6 = importlib.util.find_spec("PySide6") is not None
    items.append(
        EnvCheckItem(
            key="pyside6",
            group=GROUP_OPTIONAL,
            title_key="env_check.item_pyside6",
            status=STATUS_OK if has_pyside6 else STATUS_WARN,
            summary=t("env_check.pyside6_ok") if has_pyside6 else t("env_check.pyside6_missing"),
            detail=t("env_check.pyside6_detail"),
            version="installed" if has_pyside6 else "not installed",
        )
    )

    # 8. rust_core
    has_rust = importlib.util.find_spec("rust_core") is not None
    items.append(
        EnvCheckItem(
            key="rust_core",
            group=GROUP_OPTIONAL,
            title_key="env_check.item_rust_core",
            status=STATUS_OK if has_rust else STATUS_WARN,
            summary=t("env_check.rust_ok") if has_rust else t("env_check.rust_missing"),
            detail=t("env_check.rust_detail"),
            version="installed" if has_rust else "not installed",
        )
    )

    # 9a. 隔離人聲分離環境（bin/audio_separator/）
    sep_dir = root / "bin" / "audio_separator"
    sep_exists = sep_dir.is_dir() and not sep_dir.is_symlink()
    sep_bytes = compute_directory_size_bytes(sep_dir) if sep_exists else 0
    if sep_exists and root.resolve() == Path(__file__).resolve().parent.resolve():
        try:
            sep_ok = bool(vocal_separator.is_separator_installed())
        except Exception:
            sep_ok = False
    elif sep_exists:
        sep_ok = (sep_dir / ".venv" / "Lib" / "site-packages" / "audio_separator").is_dir()
    else:
        sep_ok = False
    if sep_ok:
        items.append(
            EnvCheckItem(
                key="audio_separator",
                group=GROUP_OPTIONAL,
                title_key="env_check.item_audio_separator",
                status=STATUS_OK,
                summary=t("env_check.audio_sep_ok", size=format_approx_disk_size(sep_bytes)),
                detail=t("env_check.audio_sep_detail"),
                version="ready",
                uninstall_component="audio_separator" if sep_exists else "",
                disk_size_bytes=sep_bytes,
            )
        )
    elif sep_exists:
        items.append(
            EnvCheckItem(
                key="audio_separator",
                group=GROUP_OPTIONAL,
                title_key="env_check.item_audio_separator",
                status=STATUS_WARN,
                summary=t("env_check.audio_sep_partial", size=format_approx_disk_size(sep_bytes)),
                detail=t("env_check.audio_sep_detail"),
                version="partial",
                uninstall_component="audio_separator",
                disk_size_bytes=sep_bytes,
            )
        )
    else:
        items.append(
            EnvCheckItem(
                key="audio_separator",
                group=GROUP_OPTIONAL,
                title_key="env_check.item_audio_separator",
                status=STATUS_WARN,
                summary=t("env_check.audio_sep_missing"),
                detail=t("env_check.audio_sep_detail"),
                version="absent",
            )
        )

    # 9b. 隔離 Cohere Transcribe 轉錄環境（bin/cohere_transcribe/）
    cohere_dir = root / "bin" / "cohere_transcribe"
    cohere_exists = cohere_dir.is_dir() and not cohere_dir.is_symlink()
    cohere_bytes = compute_directory_size_bytes(cohere_dir) if cohere_exists else 0
    if cohere_exists and root.resolve() == Path(__file__).resolve().parent.resolve():
        try:
            cohere_caps = whisper_engine.detect_cohere_capabilities()
            cohere_ok = bool(cohere_caps.get("available") and cohere_caps.get("timestamp_runtime", True))
        except Exception:
            cohere_ok = False
    elif cohere_exists:
        cohere_ok = (cohere_dir / "cohere_worker.py").is_file() or (cohere_dir / ".venv").is_dir()
    else:
        cohere_ok = False
    if cohere_ok:
        items.append(
            EnvCheckItem(
                key="cohere_transcribe",
                group=GROUP_OPTIONAL,
                title_key="env_check.item_cohere_transcribe",
                status=STATUS_OK,
                summary=t("env_check.cohere_ok", size=format_approx_disk_size(cohere_bytes)),
                detail=t("env_check.cohere_detail"),
                version="ready",
                uninstall_component="cohere_transcribe" if cohere_exists else "",
                disk_size_bytes=cohere_bytes,
            )
        )
    elif cohere_exists:
        items.append(
            EnvCheckItem(
                key="cohere_transcribe",
                group=GROUP_OPTIONAL,
                title_key="env_check.item_cohere_transcribe",
                status=STATUS_WARN,
                summary=t("env_check.cohere_partial", size=format_approx_disk_size(cohere_bytes)),
                detail=t("env_check.cohere_detail"),
                version="partial",
                uninstall_component="cohere_transcribe",
                disk_size_bytes=cohere_bytes,
            )
        )
    else:
        items.append(
            EnvCheckItem(
                key="cohere_transcribe",
                group=GROUP_OPTIONAL,
                title_key="env_check.item_cohere_transcribe",
                status=STATUS_WARN,
                summary=t("env_check.cohere_missing"),
                detail=t("env_check.cohere_detail"),
                version="absent",
            )
        )

    # 9c. 隔離離線語者分離環境（bin/diarization/）
    diar_dir = root / "bin" / "diarization"
    diar_exists = diar_dir.is_dir() and not diar_dir.is_symlink()
    diar_bytes = compute_directory_size_bytes(diar_dir) if diar_exists else 0
    diar_ok = False
    if diar_exists:
        try:
            import speaker_diarization

            diar_ok = bool(speaker_diarization.is_diarization_installed(root))
        except Exception:
            diar_ok = False
    if diar_ok:
        items.append(
            EnvCheckItem(
                key="speaker_diarization",
                group=GROUP_OPTIONAL,
                title_key="env_check.item_speaker_diarization",
                status=STATUS_OK,
                summary=t("env_check.diar_ok", size=format_approx_disk_size(diar_bytes)),
                detail=t("env_check.diar_detail"),
                version="ready",
                uninstall_component="speaker_diarization" if diar_exists else "",
                disk_size_bytes=diar_bytes,
            )
        )
    elif diar_exists:
        items.append(
            EnvCheckItem(
                key="speaker_diarization",
                group=GROUP_OPTIONAL,
                title_key="env_check.item_speaker_diarization",
                status=STATUS_WARN,
                summary=t("env_check.diar_partial", size=format_approx_disk_size(diar_bytes)),
                detail=t("env_check.diar_detail"),
                version="partial",
                action_kind="install_diarization",
                action_label_key="env_check.btn_install_diarization",
                uninstall_component="speaker_diarization",
                disk_size_bytes=diar_bytes,
            )
        )
    else:
        items.append(
            EnvCheckItem(
                key="speaker_diarization",
                group=GROUP_OPTIONAL,
                title_key="env_check.item_speaker_diarization",
                status=STATUS_WARN,
                summary=t("env_check.diar_missing"),
                detail=t("env_check.diar_detail"),
                version="absent",
                action_kind="install_diarization",
                action_label_key="env_check.btn_install_diarization",
            )
        )

    # 9.5 Streamlink（選配：Twitch 進行中直播側錄去廣告引擎）
    sl_exe = bot.find_streamlink_executable(root)
    sl_isolated_dir = root / "bin" / "streamlink"
    sl_isolated_exists = sl_isolated_dir.is_dir() and not sl_isolated_dir.is_symlink()
    sl_disk_bytes = compute_directory_size_bytes(sl_isolated_dir) if sl_isolated_exists else 0
    sl_size_suffix = (
        t("env_check.size_suffix", size=format_approx_disk_size(sl_disk_bytes))
        if sl_isolated_exists
        else ""
    )
    if sl_exe:
        sl_ver, _sl_tuple = bot.get_streamlink_version(sl_exe)
        items.append(
            EnvCheckItem(
                key="streamlink",
                group=GROUP_OPTIONAL,
                title_key="env_check.item_streamlink",
                status=STATUS_OK,
                summary=t("env_check.streamlink_ok", version=sl_ver or "OK") + sl_size_suffix,
                detail=t("env_check.streamlink_ok_detail", path=sl_exe),
                version=sl_ver or "installed",
                uninstall_component="streamlink" if sl_isolated_exists else "",
                disk_size_bytes=sl_disk_bytes,
            )
        )
    else:
        items.append(
            EnvCheckItem(
                key="streamlink",
                group=GROUP_OPTIONAL,
                title_key="env_check.item_streamlink",
                status=STATUS_WARN,
                summary=t("env_check.streamlink_missing") + sl_size_suffix,
                detail=t("env_check.streamlink_missing_hint"),
                version="not installed",
                action_kind="download_streamlink",
                action_label_key="env_check.btn_download_streamlink",
                action_target=_URL_STREAMLINK_RELEASES,
                uninstall_component="streamlink" if sl_isolated_exists else "",
                disk_size_bytes=sl_disk_bytes,
            )
        )

    # 10. 設定就緒摘要（AI 模型後端與 Google 試算表同步狀態，不含任何金鑰或網址）
    prov = (llm_provider or "gemini").strip().lower()
    if prov in ("openai_compat", "openai", "ollama"):
        has_oai_key = bool(llm_client.get_openai_api_key())
        is_local_oai = llm_client.is_strict_loopback_url(llm_base_url or llm_client.DEFAULT_OPENAI_BASE_URL)
        ai_ready = has_oai_key or is_local_oai
        ai_desc = (
            t("env_check.ai_local_ready")
            if is_local_oai
            else (t("env_check.ai_openai_ready") if has_oai_key else t("env_check.ai_not_configured"))
        )
    else:
        ai_ready = bool(llm_client.get_gemini_api_key())
        ai_desc = t("env_check.ai_gemini_ready") if ai_ready else t("env_check.ai_not_configured")

    sheet_desc = (
        t("env_check.sheet_configured", count=int(sheet_profiles_count))
        if (sheet_profiles_count > 0 or sheet_has_webhook)
        else t("env_check.sheet_not_configured")
    )
    items.append(
        EnvCheckItem(
            key="config_summary",
            group=GROUP_OPTIONAL,
            title_key="env_check.item_config_summary",
            status=STATUS_OK if ai_ready else STATUS_WARN,
            summary=t("env_check.config_summary_line", ai=ai_desc, sheet=sheet_desc),
            detail=t("env_check.config_summary_detail"),
            version=f"provider={prov}, ai_ready={ai_ready}, sheet_profiles={int(sheet_profiles_count)}",
            action_kind="open_ai_and_sheet",
        )
    )

    has_req_missing = any(it.group == GROUP_REQUIRED and it.status == STATUS_ERROR for it in items)
    return EnvCheckReport(
        items=items,
        has_required_missing=has_req_missing,
        os_info=os_info,
        python_version=py_ver,
        winget_available=winget_ok,
    )


def format_diagnostic_report(report: EnvCheckReport) -> str:
    """產出已去敏感化的純文字環境診斷報告（不含 API Key、Token、Webhook 網址或本機帳號路徑）。"""
    lines = [
        "=== VTPulse Environment Diagnostic Report ===",
        f"OS: {report.os_info}",
        f"Python: {report.python_version}",
        f"Required Missing: {'Yes' if report.has_required_missing else 'No'}",
        f"WinGet Available: {'Yes' if report.winget_available else 'No'}",
        "--- Checks ---",
    ]
    for it in report.items:
        icon = _STATUS_ICON.get(it.status, "•")
        ver_part = f" [{it.version}]" if it.version else ""
        lines.append(f"{icon} [{it.group}] {it.key}{ver_part}: {it.summary}")
    return sanitize_diagnostic_text("\n".join(lines))


# 官方白名單：僅允許透過本機橋接／MCP 單鍵補齊之安全元件（嚴禁任意指令、網址或自訂路徑）
ENV_INSTALL_WHITELIST: Tuple[str, ...] = (
    "yt_dlp",
    "streamlink",
    "ffmpeg",
    "deno",
    "cuda_runtime",
    "speaker_diarization",
)

_ACTION_KIND_TO_INSTALL_TARGET: Dict[str, str] = {
    "download_ytdlp": "yt_dlp",
    "download_streamlink": "streamlink",
    "winget_ffmpeg": "ffmpeg",
    "winget_deno": "deno",
    "install_cuda": "cuda_runtime",
    "install_diarization": "speaker_diarization",
}

_WINGET_WHITELIST_PKG_IDS: Dict[str, str] = {
    "ffmpeg": "Gyan.FFmpeg",
    "deno": "DenoLand.Deno",
}

_ENV_API_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"'<>|;,)\]]+")
_ENV_API_UNC_PATH_RE = re.compile(r"\\\\[^\s\"'<>|;,)\]]+")
_ENV_INSTALL_MUTEX = threading.Lock()


def sanitize_env_api_text(text: Any, max_len: int = 500) -> str:
    """將環境健檢／安裝回應文字嚴格去敏感化並清除控制字元（遮罩使用者路徑、實體磁碟路徑、API Key、Token 與 Webhook ID）。"""
    s = sanitize_diagnostic_text(str(text or ""))
    s = _ENV_API_WIN_PATH_RE.sub("<LOCAL_PATH>", s)
    s = _ENV_API_UNC_PATH_RE.sub("<LOCAL_PATH>", s)
    s = "".join(ch for ch in s if ord(ch) >= 32 and ord(ch) != 127)
    return s.strip()[:max_len]


def _refresh_env_caches_after_install() -> None:
    """安裝完成後即時重整 Windows 行程 PATH 並清除舊探測快取。"""
    try:
        refresh_windows_process_path()
    except Exception:
        pass
    try:
        import bot

        bot._YTDLP_SUPPORTS_JS_RT.clear()
    except Exception:
        pass


def build_env_status_summary(
    *,
    report: Optional[EnvCheckReport] = None,
    project_root: Optional[Path] = None,
    whisper_device: str = "auto",
    llm_provider: str = "gemini",
    llm_base_url: str = "",
    sheet_profiles_count: int = 0,
    sheet_has_webhook: bool = False,
    local_only: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    唯讀環境健檢摘要（供 GET /api/env_status 與 MCP vtpulse_check_env 使用）：
    - 所有 detail／summary／version 欄位皆經嚴格去敏感化與控制字元清洗。
    - 狀態欄位正規化為 ok／warn／missing，並標示是否可透過白名單單鍵安裝與對應 install_target。
    """
    eff_local_only = (
        bool(local_only) if local_only is not None else False
    ) or (os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1")

    rep = report
    if rep is None:
        rep = collect_env_health_report(
            project_root=project_root,
            whisper_device=whisper_device,
            llm_provider=llm_provider,
            llm_base_url=llm_base_url,
            sheet_profiles_count=sheet_profiles_count,
            sheet_has_webhook=sheet_has_webhook,
        )

    out_items: List[Dict[str, Any]] = []
    for it in rep.items:
        if it.status == STATUS_ERROR:
            norm_status = "missing"
        elif it.status == STATUS_WARN:
            norm_status = "warn"
        else:
            norm_status = "ok"

        install_target = _ACTION_KIND_TO_INSTALL_TARGET.get(str(it.action_kind or "").strip(), "")
        installable = bool(install_target and install_target in ENV_INSTALL_WHITELIST)
        try:
            disp_name = t(it.title_key) if it.title_key else it.key
        except Exception:
            disp_name = it.key

        detail_parts = []
        if it.summary:
            detail_parts.append(str(it.summary).strip())
        if it.detail and str(it.detail).strip() not in detail_parts:
            detail_parts.append(str(it.detail).strip())
        merged_detail = " — ".join(p for p in detail_parts if p)

        out_items.append(
            {
                "id": sanitize_env_api_text(it.key, 64),
                "name": sanitize_env_api_text(disp_name, 120),
                "group": "required" if it.group == GROUP_REQUIRED else "optional",
                "status": norm_status,
                "detail": sanitize_env_api_text(merged_detail, 500),
                "version": sanitize_env_api_text(it.version, 100),
                "installable": installable,
                "install_target": install_target if installable else "",
            }
        )

    return {
        "ok": True,
        "local_only": eff_local_only,
        "has_required_missing": bool(rep.has_required_missing),
        "os_info": sanitize_env_api_text(rep.os_info, 120),
        "python_version": sanitize_env_api_text(rep.python_version, 40),
        "winget_available": bool(rep.winget_available),
        "install_whitelist": list(ENV_INSTALL_WHITELIST),
        "count": len(out_items),
        "items": out_items,
    }


def _run_winget_whitelist_install(component: str, timeout_sec: float = 600.0) -> Tuple[bool, str]:
    """透過 WinGet 安裝嚴格白名單內的官方套件（僅 Windows、帶 CREATE_NO_WINDOW、禁用 shell=True）。"""
    pkg_id = _WINGET_WHITELIST_PKG_IDS.get(component, "")
    if not pkg_id:
        return False, "不支援的 WinGet 白名單元件。"
    if os.name != "nt":
        return False, "目前作業系統不支援 WinGet 自動安裝。"
    if not shutil.which("winget"):
        return False, "系統未偵測到 WinGet，請改由官方網站手動下載安裝。"
    c_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            [
                "winget",
                "install",
                "--id",
                pkg_id,
                "-e",
                "--accept-source-agreements",
                "--accept-package-agreements",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(10.0, float(timeout_sec)),
            env=_sanitized_probe_env(),
            creationflags=c_flags,
        )
        if proc.returncode == 0:
            return True, f"已透過 WinGet 安裝 {pkg_id}。"
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        err_line = tail[-1][:180] if tail else f"exit={proc.returncode}"
        return False, f"WinGet 安裝 {pkg_id} 失敗：{err_line}"
    except Exception as exc:
        return False, f"WinGet 安裝 {pkg_id} 失敗：{str(exc)[:180]}"


def install_env_component(
    component: Any,
    *,
    project_root: Optional[Path] = None,
    local_only: Optional[bool] = None,
    wait_timeout_sec: float = 45.0,
    on_complete: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """
    嚴格白名單一鍵補齊缺失環境元件（供 POST /api/env_install 與 MCP vtpulse_install_env_component 使用）：
    - 僅接受 ENV_INSTALL_WHITELIST 內之元件鍵名；拒絕任何自訂網址、路徑或任意指令。
    - 嚴格遵守「🔒 僅本機模式」：啟用時直接攔截拒絕，絕不發起網路下載。
    - 具備全域非阻塞安裝互斥鎖（防並發重複下載或互踩 bin/）。
    - 於背景執行緒執行安裝並設等待逾時保護，絕不阻塞主執行緒或本機橋接伺服器。
    - 完成後自動重整 PATH 並清除舊探測快取，回傳去敏感化結果。
    """
    if not isinstance(component, str):
        return {
            "ok": False,
            "component": "",
            "status": "invalid_component",
            "http_status": 400,
            "message": f"元件名稱必須為字串（允許白名單：{', '.join(ENV_INSTALL_WHITELIST)}）。",
        }
    comp = component.strip().lower()
    if comp not in ENV_INSTALL_WHITELIST:
        return {
            "ok": False,
            "component": sanitize_env_api_text(comp, 64),
            "status": "invalid_component",
            "http_status": 400,
            "message": f"不允許的環境元件名稱（僅接受官方白名單：{', '.join(ENV_INSTALL_WHITELIST)}）。",
        }

    eff_local_only = (
        bool(local_only) if local_only is not None else False
    ) or (os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1")
    if eff_local_only:
        return {
            "ok": False,
            "component": comp,
            "status": "local_only_blocked",
            "http_status": 403,
            "message": "🔒 目前已啟用「僅本機模式」，已攔截並拒絕所有網路環境下載請求。",
        }

    if not _ENV_INSTALL_MUTEX.acquire(blocking=False):
        return {
            "ok": False,
            "component": comp,
            "status": "busy",
            "http_status": 409,
            "message": "目前已有另一個環境元件安裝作業正在進行中，請稍候完成後再重試。",
        }

    root = Path(project_root) if project_root is not None else Path(__file__).resolve().parent
    done_event = threading.Event()
    result_box: Dict[str, Any] = {}

    def _worker() -> None:
        ok = False
        raw_msg = ""
        try:
            if comp == "yt_dlp":
                ok, raw_msg = download_standalone_yt_dlp(
                    target_dir=root / "bin",
                    local_only=False,
                )
            elif comp == "streamlink":
                ok, raw_msg = download_standalone_streamlink(
                    target_dir=root / "bin" / "streamlink",
                    local_only=False,
                )
            elif comp in _WINGET_WHITELIST_PKG_IDS:
                ok, raw_msg = _run_winget_whitelist_install(comp)
            elif comp == "cuda_runtime":
                import whisper_engine

                res_cuda = whisper_engine.install_cuda_runtime(
                    project_root=root,
                    local_only=False,
                )
                ok = bool(res_cuda.get("runtime_ready", True)) if isinstance(res_cuda, dict) else True
                raw_msg = (
                    "已完成 Whisper CUDA 執行期隔離安裝。"
                    if ok
                    else "CUDA 執行期安裝已完成，但尚未偵測到就緒狀態，請重新檢視環境健檢。"
                )
            elif comp == "speaker_diarization":
                import speaker_diarization

                speaker_diarization.install_diarization_backend(
                    project_root=root,
                    local_only=False,
                )
                ok = bool(speaker_diarization.is_diarization_installed(root))
                raw_msg = (
                    t("env_check.diar_install_success")
                    if ok
                    else t("env_check.diar_install_failed", error="verification failed")
                )
            else:
                ok = False
                raw_msg = "不支援的環境元件。"
            if ok:
                _refresh_env_caches_after_install()
        except Exception as exc:
            ok = False
            raw_msg = f"安裝 {comp} 失敗：{str(exc)[:180]}"
        finally:
            final_res: Dict[str, Any] = {
                "ok": bool(ok),
                "component": comp,
                "status": "installed" if ok else "failed",
                "http_status": 200 if ok else 500,
                "message": sanitize_env_api_text(raw_msg, 300),
            }
            result_box["res"] = final_res
            try:
                _ENV_INSTALL_MUTEX.release()
            except RuntimeError:
                pass
            done_event.set()
            if on_complete is not None:
                try:
                    on_complete(dict(final_res))
                except Exception:
                    pass

    worker = threading.Thread(target=_worker, daemon=True, name=f"vtp-env-install-{comp}")
    worker.start()

    eff_wait = max(0.05, float(wait_timeout_sec))
    if done_event.wait(timeout=eff_wait):
        return dict(result_box.get("res") or {
            "ok": False,
            "component": comp,
            "status": "failed",
            "http_status": 500,
            "message": "安裝程序未回傳有效結果。",
        })

    return {
        "ok": True,
        "component": comp,
        "status": "running",
        "http_status": 202,
        "message": f"元件 {comp} 安裝作業已在背景持續進行中，完成後將自動重整環境；請稍後呼叫 vtpulse_check_env 確認結果。",
    }


class EnvCheckDialog(tk.Toplevel):
    """視覺化環境健檢／首次啟動精靈（固定底部 footer ＋ 可捲動內容區 ＋ 非阻塞背景掃描）。"""

    def __init__(
        self,
        app: Any,
        *,
        preloaded_report: Optional[EnvCheckReport] = None,
        auto_triggered: bool = False,
    ) -> None:
        super().__init__(app)
        self.app = app
        self._auto_triggered = bool(auto_triggered)
        self._report: Optional[EnvCheckReport] = preloaded_report
        self._scanning = False
        self._downloading_ytdlp = False
        self._downloading_streamlink = False
        self._installing_winget = False
        self._installing_diarization = False
        self._uninstalling = False
        self._checking_update = False
        self._pending_post_notice_success = False
        self._dismiss_var = tk.BooleanVar(value=bool(getattr(app, "env_check_dismissed", False)))

        self.title(t("env_check.title"))
        self.transient(app)

        # 底部固定 footer（先 pack，確保任何高 DPI 或低解析度下按鈕永遠可見）
        footer = ttk.Frame(self)
        footer.pack(side="bottom", fill="x", padx=14, pady=(6, 10))
        self._footer = footer

        footer_top = ttk.Frame(footer)
        footer_top.pack(fill="x", pady=(0, 6))
        self.dismiss_chk = ttk.Checkbutton(
            footer_top,
            text=t("env_check.dismiss_checkbox"),
            variable=self._dismiss_var,
            command=self._on_dismiss_changed,
        )
        self.dismiss_chk.pack(anchor="w")

        footer_btns = ttk.Frame(footer)
        footer_btns.pack(fill="x")
        self.rescan_btn = ttk.Button(
            footer_btns,
            text=t("env_check.rescan_btn"),
            command=self._start_scan,
        )
        self.rescan_btn.pack(side="left")
        self.copy_btn = ttk.Button(
            footer_btns,
            text=t("env_check.copy_diag_btn"),
            command=self._copy_diagnostics,
        )
        self.copy_btn.pack(side="left", padx=(6, 0))
        self.update_btn = ttk.Button(
            footer_btns,
            text=t("env_check.check_update_btn"),
            command=self._check_update,
        )
        self.update_btn.pack(side="left", padx=(6, 0))
        self.close_btn = ttk.Button(
            footer_btns,
            text=t("env_check.close_btn"),
            command=self._on_close,
            style="Primary.TButton",
        )
        self.close_btn.pack(side="right")

        # 頂部狀態摘要列（語系切換統一由主畫面頂部工具列管理，不於子視窗重複放置）
        header = ttk.Frame(self)
        header.pack(side="top", fill="x", padx=14, pady=(10, 4))
        self.header_status_var = tk.StringVar(value=t("env_check.scanning"))
        self.header_status_lbl = ttk.Label(
            header,
            textvariable=self.header_status_var,
            wraplength=600,
            justify="left",
            font=("Microsoft JhengHei UI", 9, "bold"),
        )
        self.header_status_lbl.pack(side="left", anchor="w", fill="x", expand=True)

        # 中段可捲動內容區（沿用 ui_theme.create_scrollable_frame，含 Enter/Leave/Destroy 滾輪綁定）
        scroll_outer, content, _canvas, _scrollbar = create_scrollable_frame(self)
        self._scroll_outer = scroll_outer
        self._content = content
        self.action_prog_var = tk.DoubleVar(value=0.0)
        self._action_prog_indet = False
        self.action_prog_bar = ttk.Progressbar(
            self,
            variable=self.action_prog_var,
            maximum=100.0,
            mode="determinate",
        )
        scroll_outer.pack(fill="both", expand=True, padx=10, pady=(4, 4))

        self.protocol("WM_DELETE_WINDOW", self._on_close)

        if preloaded_report is not None:
            self._render_report(preloaded_report)
        else:
            ttk.Label(self._content, text=t("env_check.scanning"), padding=16).pack(anchor="w")
            self._start_scan()

        self.app._fit_dialog_to_content(self, min_w=640, max_w=820, min_h=440, max_h=680)

    def _set_header_status(self, text: str, *, success: bool = False) -> None:
        self.header_status_var.set(text)
        lbl = getattr(self, "header_status_lbl", None)
        if lbl is None:
            return
        try:
            if not lbl.winfo_exists():
                return
            if success:
                theme_name = ""
                try:
                    theme_name = str(getattr(self.app, "ui_theme_var", None).get() or "")
                except Exception:
                    theme_name = ""
                pal = THEME_PALETTES.get(resolve_theme_name(theme_name), {})
                lbl.configure(foreground=pal.get("success", "#16A34A"))
            else:
                lbl.configure(foreground="")
        except Exception:
            pass

    def refresh_i18n(self) -> None:
        """語系切換時即時刷新環境健檢精靈標題、按鈕與已載入項目文字。"""
        if not self.winfo_exists():
            return
        try:
            self.title(t("env_check.title"))
            self.dismiss_chk.configure(text=t("env_check.dismiss_checkbox"))
            self.rescan_btn.configure(text=t("env_check.rescan_btn"))
            self.copy_btn.configure(text=t("env_check.copy_diag_btn"))
            self.update_btn.configure(text=t("env_check.check_update_btn"))
            self.close_btn.configure(text=t("env_check.close_btn"))
            if self._report is not None:
                self._render_report(self._report)
            else:
                self._set_header_status(t("env_check.scanning"), success=False)
        except Exception:
            pass

    def _on_dismiss_changed(self) -> None:
        self.app.env_check_dismissed = bool(self._dismiss_var.get())
        try:
            self.app._save_config()
        except Exception:
            pass

    def _on_close(self) -> None:
        if self.winfo_exists():
            self.destroy()

    def _snapshot_app_inputs(self) -> Dict[str, Any]:
        """於主執行緒擷取純 Python 設定快照，避免背景執行緒直讀 Tk 變數。"""
        whisper_dev = "auto"
        llm_prov = "gemini"
        llm_url = ""
        sheet_profiles_cnt = 0
        sheet_has_wh = False
        try:
            whisper_dev = str(self.app.whisper_device_var.get() or "auto").strip()
        except Exception:
            pass
        try:
            llm_prov = str(self.app.llm_provider_var.get() or "gemini").strip()
        except Exception:
            pass
        try:
            llm_url = str(self.app.llm_base_url_var.get() or "").strip()
        except Exception:
            pass
        try:
            sheet_has_wh = bool(str(self.app.sheet_webhook_url_var.get() or "").strip())
        except Exception:
            pass
        try:
            sp_file = Path(__file__).resolve().parent / "sheet_profiles.json"
            if sp_file.is_file():
                import json

                raw = json.loads(sp_file.read_text(encoding="utf-8"))
                profs = raw.get("profiles") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
                if isinstance(profs, list):
                    sheet_profiles_cnt = len(profs)
                    if any(isinstance(p, dict) and str(p.get("webhook_url") or "").strip() for p in profs):
                        sheet_has_wh = True
        except Exception:
            pass
        return {
            "whisper_device": whisper_dev,
            "llm_provider": llm_prov,
            "llm_base_url": llm_url,
            "sheet_profiles_count": sheet_profiles_cnt,
            "sheet_has_webhook": sheet_has_wh,
        }

    def _set_action_progress(self, pct: float) -> None:
        if not self.winfo_exists() or not hasattr(self, "action_prog_bar"):
            return
        bar = self.action_prog_bar
        if not bar.winfo_manager() and hasattr(self, "_scroll_outer"):
            bar.pack(before=self._scroll_outer, fill="x", padx=14, pady=(0, 4))
        if pct < 0.0:
            if not getattr(self, "_action_prog_indet", False):
                bar.configure(mode="indeterminate")
                bar.start(12)
                self._action_prog_indet = True
        else:
            if getattr(self, "_action_prog_indet", False):
                bar.stop()
                bar.configure(mode="determinate")
                self._action_prog_indet = False
            self.action_prog_var.set(max(0.0, min(100.0, float(pct))))

    def _stop_action_progress(self) -> None:
        if not self.winfo_exists() or not hasattr(self, "action_prog_bar"):
            return
        bar = self.action_prog_bar
        if getattr(self, "_action_prog_indet", False):
            bar.stop()
            self._action_prog_indet = False
        bar.configure(mode="determinate")
        self.action_prog_var.set(0.0)
        if bar.winfo_manager():
            bar.pack_forget()

    def _start_scan(self, *, post_notice: str = "", post_notice_success: bool = False) -> None:
        if self._scanning:
            return
        self._scanning = True
        self._pending_post_notice = str(post_notice or "").strip()
        self._pending_post_notice_success = bool(post_notice_success)
        self._set_header_status(t("env_check.scanning"), success=False)
        self.rescan_btn.configure(state="disabled")
        self._set_action_progress(-1.0)
        snap = self._snapshot_app_inputs()

        def _worker() -> None:
            try:
                report = collect_env_health_report(
                    project_root=Path(__file__).resolve().parent,
                    **snap,
                )
            except Exception as exc:
                err_txt = str(exc)

                def _on_err() -> None:
                    self._scanning = False
                    if self.winfo_exists():
                        self._stop_action_progress()
                        self.rescan_btn.configure(state="normal")
                        self._set_header_status(t("env_check.scan_failed", error=err_txt), success=False)

                try:
                    self.after(0, _on_err)
                except (tk.TclError, RuntimeError):
                    pass
                return

            def _on_done() -> None:
                self._scanning = False
                if not self.winfo_exists():
                    return
                self._stop_action_progress()
                self.rescan_btn.configure(state="normal")
                self._render_report(report)

            try:
                self.after(0, _on_done)
            except (tk.TclError, RuntimeError):
                pass

        threading.Thread(target=_worker, daemon=True, name="vtp-env-check").start()

    def _render_report(self, report: EnvCheckReport) -> None:
        self._report = report
        for child in list(self._content.winfo_children()):
            child.destroy()

        err_cnt = sum(1 for it in report.items if it.status == STATUS_ERROR)
        warn_cnt = sum(1 for it in report.items if it.status == STATUS_WARN)
        ok_cnt = sum(1 for it in report.items if it.status == STATUS_OK)
        if err_cnt > 0:
            summary_line = t("env_check.summary_has_error", errors=err_cnt, warns=warn_cnt, oks=ok_cnt)
        elif warn_cnt > 0:
            summary_line = t("env_check.summary_has_warn", warns=warn_cnt, oks=ok_cnt)
        else:
            summary_line = t("env_check.summary_all_ok", oks=ok_cnt)
        post_notice = str(getattr(self, "_pending_post_notice", "") or "").strip()
        post_ok = bool(getattr(self, "_pending_post_notice_success", False))
        self._pending_post_notice = ""
        self._pending_post_notice_success = False
        if post_notice:
            self._set_header_status(f"✓ {post_notice}｜{summary_line}", success=post_ok)
        else:
            self._set_header_status(summary_line, success=False)

        req_items = [it for it in report.items if it.group == GROUP_REQUIRED]
        opt_items = [it for it in report.items if it.group == GROUP_OPTIONAL]

        self._build_group_section(t("env_check.group_required"), req_items)
        self._build_group_section(t("env_check.group_optional"), opt_items)
        try:
            apply_i18n_to_widget_tree(self._content)
        except Exception:
            pass

    def _build_group_section(self, title: str, items: List[EnvCheckItem]) -> None:
        frame = ttk.LabelFrame(self._content, text=title)
        frame.pack(fill="x", padx=6, pady=(4, 6))
        for it in items:
            row = ttk.Frame(frame)
            row.pack(fill="x", padx=8, pady=4)
            icon = _STATUS_ICON.get(it.status, "•")
            # 先 pack 右側操作按鈕，避免窄視窗或長語系文字壓縮右側按鈕導致裁切
            has_uninstall = bool(
                it.uninstall_component and it.uninstall_component in ISOLATED_UNINSTALL_WHITELIST
            )
            if it.action_kind == "open_ai_and_sheet":
                right = ttk.Frame(row)
                right.pack(side="right", anchor="n", padx=(8, 0))
                ttk.Button(
                    right,
                    text=t("env_check.btn_open_ai"),
                    command=self.app.open_api_key_dialog,
                ).pack(side="left", padx=(0, 4))
                ttk.Button(
                    right,
                    text=t("env_check.btn_open_sheet"),
                    command=self.app.open_sheet_batch_window,
                ).pack(side="left")
            elif (it.action_kind and it.action_label_key) or has_uninstall:
                right = ttk.Frame(row)
                right.pack(side="right", anchor="n", padx=(8, 0))
                if it.action_kind and it.action_label_key:
                    ttk.Button(
                        right,
                        text=t(it.action_label_key),
                        command=lambda item=it: self._run_item_action(item),
                    ).pack(side="left", padx=(0, 4) if has_uninstall else (0, 0))
                if has_uninstall:
                    ttk.Button(
                        right,
                        text=t("env_check.btn_uninstall"),
                        style="Danger.TButton",
                        command=lambda item=it: self._run_item_uninstall(item),
                    ).pack(side="left")

            left = ttk.Frame(row)
            left.pack(side="left", fill="x", expand=True)
            ttk.Label(
                left,
                text=f"{icon} {t(it.title_key)}：{it.summary}",
                wraplength=380,
                justify="left",
                font=("Microsoft JhengHei UI", 9, "bold"),
            ).pack(anchor="w")
            if it.detail:
                ttk.Label(
                    left,
                    text=it.detail,
                    wraplength=380,
                    justify="left",
                    style="Muted.TLabel",
                    font=("Microsoft JhengHei UI", 8),
                ).pack(anchor="w", padx=(18, 0))

    def _is_any_task_busy_for_uninstall(self) -> bool:
        """於主執行緒檢查是否有進行中的側錄、人聲分離、字幕轉錄、下載或環境安裝任務。"""
        if any(
            bool(getattr(self, flag, False))
            for flag in ("_downloading_ytdlp", "_downloading_streamlink", "_installing_winget", "_installing_diarization", "_uninstalling")
        ):
            return True
        try:
            if hasattr(self.app, "_has_any_active_background_task") and self.app._has_any_active_background_task():
                return True
        except Exception:
            return True
        try:
            vtab = getattr(self.app, "vocal_sep_tab", None)
            if vtab is not None and (bool(getattr(vtab, "_running", False)) or bool(getattr(vtab, "_installing", False))):
                return True
        except Exception:
            pass
        return False

    def _confirm_isolated_uninstall_dialog(
        self,
        *,
        component_name: str,
        target_path: Path,
        size_text: str,
    ) -> bool:
        """彈出唯一一次不可逆確認防呆視窗（Danger 樣式／四語文案，明確列出路徑與釋放空間）。"""
        result = [False]
        dlg = tk.Toplevel(self)
        dlg.title(t("env_check.uninstall_confirm_title"))
        dlg.transient(self)
        dlg.grab_set()
        dlg.resizable(False, False)

        box = ttk.Frame(dlg, padding=14)
        box.pack(fill="both", expand=True)
        btn_bar = ttk.Frame(box)
        btn_bar.pack(side="bottom", fill="x", pady=(12, 0))

        ttk.Label(
            box,
            text=t(
                "env_check.uninstall_confirm_msg",
                name=component_name,
                path=str(target_path),
                size=size_text,
            ),
            wraplength=460,
            justify="left",
        ).pack(anchor="w", fill="x")

        def _confirm() -> None:
            result[0] = True
            if dlg.winfo_exists():
                dlg.destroy()

        def _cancel(_event: object = None) -> None:
            result[0] = False
            if dlg.winfo_exists():
                dlg.destroy()

        ttk.Button(
            btn_bar,
            text=t("env_check.uninstall_confirm_btn"),
            style="Danger.TButton",
            command=_confirm,
        ).pack(side="left")
        cancel_btn = ttk.Button(
            btn_bar,
            text=t("dialog.btn_cancel"),
            command=_cancel,
        )
        cancel_btn.pack(side="right")
        dlg.protocol("WM_DELETE_WINDOW", _cancel)
        dlg.bind("<Escape>", _cancel)
        if hasattr(self.app, "_fit_dialog_to_content"):
            self.app._fit_dialog_to_content(dlg, min_w=440, max_w=560, min_h=200, max_h=340)
        cancel_btn.focus_set()
        self.wait_window(dlg)
        return bool(result[0])

    def _run_item_uninstall(self, item: EnvCheckItem) -> None:
        comp = str(item.uninstall_component or "").strip().lower()
        if comp not in ISOLATED_UNINSTALL_WHITELIST:
            return
        if self._uninstalling:
            return
        if self._is_any_task_busy_for_uninstall():
            busy_msg = t("env_check.uninstall_busy_msg")
            self._set_header_status(busy_msg, success=False)
            messagebox.showwarning(
                t("env_check.uninstall_busy_title"),
                busy_msg,
                parent=self,
            )
            return

        project_root = Path(__file__).resolve().parent
        try:
            target_dir = resolve_isolated_uninstall_dir(comp, project_root=project_root)
        except ValueError as exc:
            messagebox.showwarning(
                t("env_check.uninstall_fail_title"),
                str(exc),
                parent=self,
            )
            return

        if not target_dir.is_dir():
            self._start_scan(post_notice=t("env_check.uninstall_not_found"), post_notice_success=False)
            return

        disp_name = t(item.title_key) if item.title_key else comp
        size_bytes = item.disk_size_bytes if item.disk_size_bytes > 0 else compute_directory_size_bytes(target_dir)
        size_txt = format_approx_disk_size(size_bytes)

        if not self._confirm_isolated_uninstall_dialog(
            component_name=disp_name,
            target_path=target_dir,
            size_text=size_txt,
        ):
            return

        # 確認後再二次檢查一次任務狀態，避免確認期間有背景任務啟動
        if self._is_any_task_busy_for_uninstall():
            busy_msg = t("env_check.uninstall_busy_msg")
            self._set_header_status(busy_msg, success=False)
            messagebox.showwarning(
                t("env_check.uninstall_busy_title"),
                busy_msg,
                parent=self,
            )
            return

        self._uninstalling = True
        self.rescan_btn.configure(state="disabled")
        self._set_header_status(t("env_check.uninstall_running", name=disp_name), success=False)
        self._set_action_progress(-1.0)

        def _worker() -> None:
            res = uninstall_isolated_component(
                comp,
                project_root=project_root,
                is_busy=False,
            )

            def _on_done() -> None:
                self._uninstalling = False
                if not self.winfo_exists():
                    return
                self._stop_action_progress()
                self.rescan_btn.configure(state="normal")
                msg = str(res.get("message") or "")
                if res.get("ok"):
                    self._set_header_status(f"✓ {msg}", success=True)
                    if hasattr(self.app, "log"):
                        self.app.log(tr_log(f"[環境健檢] {msg}"))
                    self._start_scan(post_notice=msg, post_notice_success=True)
                else:
                    self._set_header_status(msg, success=False)
                    messagebox.showwarning(
                        t("env_check.uninstall_fail_title"),
                        msg,
                        parent=self,
                    )

            try:
                self.after(0, _on_done)
            except (tk.TclError, RuntimeError):
                self._uninstalling = False

        threading.Thread(target=_worker, daemon=True, name=f"vtp-env-uninstall-{comp}").start()

    def _run_item_action(self, item: EnvCheckItem) -> None:
        if item.action_kind == "install_cuda":
            self.app._start_cuda_runtime_installation()
            return
        if item.action_kind == "install_diarization":
            if self._installing_diarization:
                return
            local_only_now = bool(
                getattr(self.app, "local_only_privacy_var", None)
                and self.app.local_only_privacy_var.get()
            ) or (os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1")
            if local_only_now:
                msg = t("env_check.diar_install_local_only")
                self._set_header_status(msg, success=False)
                messagebox.showwarning(
                    t("env_check.diar_install_fail_title"),
                    msg,
                    parent=self,
                )
                return
            self._installing_diarization = True
            self.rescan_btn.configure(state="disabled")
            self._set_header_status(t("env_check.diar_installing"), success=False)
            self._set_action_progress(-1.0)

            def _diar_progress(pct: float, msg: str) -> None:
                def _ui_prog() -> None:
                    if self.winfo_exists():
                        if msg:
                            self.header_status_var.set(msg)
                        self._set_action_progress(pct)

                try:
                    self.after(0, _ui_prog)
                except (tk.TclError, RuntimeError):
                    pass

            def _diar_log(line: str) -> None:
                if hasattr(self.app, "log"):
                    try:
                        self.after(0, lambda s=line: self.app.log(s))
                    except (tk.TclError, RuntimeError):
                        pass

            def _diar_worker() -> None:
                try:
                    import speaker_diarization

                    speaker_diarization.install_diarization_backend(
                        log_cb=_diar_log,
                        progress_cb=_diar_progress,
                        project_root=Path(__file__).resolve().parent,
                        local_only=local_only_now,
                    )
                    ok, msg = True, t("env_check.diar_install_success")
                except Exception as exc:
                    ok, msg = False, t("env_check.diar_install_failed", error=str(exc)[:180])

                def _diar_done() -> None:
                    self._installing_diarization = False
                    if not self.winfo_exists():
                        return
                    self._stop_action_progress()
                    self.rescan_btn.configure(state="normal")
                    if ok:
                        self._set_header_status(f"✓ {msg}", success=True)
                        if hasattr(self.app, "log"):
                            self.app.log(tr_log(f"[環境健檢] {msg}"))
                        self._start_scan(post_notice=msg, post_notice_success=True)
                    else:
                        self._set_header_status(msg, success=False)
                        messagebox.showwarning(
                            t("env_check.diar_install_fail_title"),
                            msg,
                            parent=self,
                        )

                try:
                    self.after(0, _diar_done)
                except (tk.TclError, RuntimeError):
                    self._installing_diarization = False

            threading.Thread(target=_diar_worker, daemon=True, name="vtp-diar-install").start()
            return
        if item.action_kind == "download_ytdlp":
            if self._downloading_ytdlp:
                return
            self._downloading_ytdlp = True
            local_only_now = bool(getattr(self.app, "local_only_privacy_var", None) and self.app.local_only_privacy_var.get())
            self.rescan_btn.configure(state="disabled")
            self.header_status_var.set(t("env_check.ytdlp_dl_downloading"))
            self._set_action_progress(-1.0)

            def _progress(msg: str) -> None:
                from progress_utils import extract_progress_percent
                pct = extract_progress_percent(msg)

                def _ui_prog() -> None:
                    if self.winfo_exists():
                        self.header_status_var.set(msg)
                        self._set_action_progress(pct if pct is not None else -1.0)

                try:
                    self.after(0, _ui_prog)
                except (tk.TclError, RuntimeError):
                    pass

            def _dl_worker() -> None:
                try:
                    ok, msg = download_standalone_yt_dlp(
                        target_dir=Path(__file__).resolve().parent / "bin",
                        progress_cb=_progress,
                        local_only=local_only_now,
                    )
                except Exception as exc:
                    ok, msg = False, t("env_check.ytdlp_dl_failed", error=str(exc)[:180])

                def _dl_done() -> None:
                    self._downloading_ytdlp = False
                    if not self.winfo_exists():
                        return
                    self._stop_action_progress()
                    self.rescan_btn.configure(state="normal")
                    if ok:
                        refresh_windows_process_path()
                        self._set_header_status(f"✓ {msg}", success=True)
                        if hasattr(self.app, "log"):
                            self.app.log(tr_log(f"[環境健檢] {msg}"))
                        self._start_scan(post_notice=msg, post_notice_success=True)
                    else:
                        self.header_status_var.set(msg)
                        if item.action_target and messagebox.askyesno(
                            t("env_check.ytdlp_dl_fail_title"),
                            t("env_check.ytdlp_dl_fail_fallback_msg", error=msg),
                            parent=self,
                        ):
                            webbrowser.open(item.action_target)

                try:
                    self.after(0, _dl_done)
                except (tk.TclError, RuntimeError):
                    self._downloading_ytdlp = False

            threading.Thread(target=_dl_worker, daemon=True, name="vtp-ytdlp-dl").start()
            return
        if item.action_kind == "download_streamlink":
            if self._downloading_streamlink:
                return
            self._downloading_streamlink = True
            local_only_now = bool(getattr(self.app, "local_only_privacy_var", None) and self.app.local_only_privacy_var.get())
            self.rescan_btn.configure(state="disabled")
            self.header_status_var.set(t("env_check.streamlink_dl_fetching_meta"))
            self._set_action_progress(-1.0)

            def _sl_progress(msg: str) -> None:
                from progress_utils import extract_progress_percent
                pct = extract_progress_percent(msg)

                def _ui_prog() -> None:
                    if self.winfo_exists():
                        self.header_status_var.set(msg)
                        self._set_action_progress(pct if pct is not None else -1.0)

                try:
                    self.after(0, _ui_prog)
                except (tk.TclError, RuntimeError):
                    pass

            def _sl_worker() -> None:
                try:
                    ok, msg = download_standalone_streamlink(
                        target_dir=Path(__file__).resolve().parent / "bin" / "streamlink",
                        progress_cb=_sl_progress,
                        local_only=local_only_now,
                    )
                except Exception as exc:
                    ok, msg = False, t("env_check.streamlink_dl_failed", error=str(exc)[:180])

                def _sl_done() -> None:
                    self._downloading_streamlink = False
                    if not self.winfo_exists():
                        return
                    self._stop_action_progress()
                    self.rescan_btn.configure(state="normal")
                    if ok:
                        refresh_windows_process_path()
                        self._set_header_status(f"✓ {msg}", success=True)
                        if hasattr(self.app, "log"):
                            self.app.log(tr_log(f"[環境健檢] {msg}"))
                        self._start_scan(post_notice=msg, post_notice_success=True)
                    else:
                        self.header_status_var.set(msg)
                        if item.action_target and messagebox.askyesno(
                            t("env_check.streamlink_dl_fail_title"),
                            t("env_check.streamlink_dl_fail_fallback_msg", error=msg),
                            parent=self,
                        ):
                            webbrowser.open(item.action_target)

                try:
                    self.after(0, _sl_done)
                except (tk.TclError, RuntimeError):
                    self._downloading_streamlink = False

            threading.Thread(target=_sl_worker, daemon=True, name="vtp-streamlink-dl").start()
            return
        if item.action_kind == "open_url" and item.action_target:
            webbrowser.open(item.action_target)
            return
        if item.action_kind.startswith("winget_") and item.action_target:
            if getattr(self, "_installing_winget", False):
                return
            local_only_now = bool(
                getattr(self.app, "local_only_privacy_var", None)
                and self.app.local_only_privacy_var.get()
            ) or (os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1")
            if local_only_now:
                msg = t("ai.preset_local_only_msg")
                self.header_status_var.set(msg.splitlines()[0])
                messagebox.showwarning(
                    t("env_check.winget_fail_title"),
                    msg,
                    parent=self,
                )
                return
            pkg_id = item.action_target
            cmd_preview = f"winget install --id {pkg_id} -e --accept-source-agreements --accept-package-agreements"
            if not messagebox.askyesno(
                t("env_check.winget_confirm_title"),
                t("env_check.winget_confirm_msg", command=cmd_preview),
                parent=self,
            ):
                return
            self._installing_winget = True
            self.header_status_var.set(t("env_check.winget_running", pkg=pkg_id))
            self.rescan_btn.configure(state="disabled")
            self._set_action_progress(-1.0)

            def _run_winget() -> None:
                c_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
                ok = False
                err_line = ""
                try:
                    proc = subprocess.run(
                        [
                            "winget",
                            "install",
                            "--id",
                            pkg_id,
                            "-e",
                            "--accept-source-agreements",
                            "--accept-package-agreements",
                        ],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=600,
                        env=_sanitized_probe_env(),
                        creationflags=c_flags,
                    )
                    ok = proc.returncode == 0
                    if not ok:
                        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
                        err_line = tail[-1][:180] if tail else f"exit={proc.returncode}"
                except Exception as exc:
                    err_line = str(exc)[:180]

                def _finish() -> None:
                    self._installing_winget = False
                    if not self.winfo_exists():
                        return
                    self._stop_action_progress()
                    self.rescan_btn.configure(state="normal")
                    if ok:
                        refresh_windows_process_path()
                        done_msg = t("env_check.winget_done_msg", pkg=pkg_id)
                        self._set_header_status(f"✓ {done_msg}", success=True)
                        if hasattr(self.app, "log"):
                            self.app.log(tr_log(f"[環境健檢] {done_msg}"))
                        self._start_scan(post_notice=done_msg, post_notice_success=True)
                    else:
                        messagebox.showwarning(
                            t("env_check.winget_fail_title"),
                            t("env_check.winget_fail_msg", pkg=pkg_id, error=err_line),
                            parent=self,
                        )

                try:
                    self.after(0, _finish)
                except (tk.TclError, RuntimeError):
                    self._installing_winget = False

            threading.Thread(target=_run_winget, daemon=True, name="vtp-winget").start()

    def _copy_diagnostics(self) -> None:
        if self._report is None:
            return
        text = format_diagnostic_report(self._report)
        try:
            self.clipboard_clear()
            self.clipboard_append(text)
            self.update_idletasks()
            self.header_status_var.set("✓ " + t("env_check.copy_done_msg"))
        except Exception as exc:
            messagebox.showwarning(
                t("env_check.title"),
                t("env_check.copy_fail_msg", error=str(exc)),
                parent=self,
            )

    def _check_update(self) -> None:
        if self._checking_update:
            return
        local_only_now = bool(
            getattr(self.app, "local_only_privacy_var", None)
            and self.app.local_only_privacy_var.get()
        ) or (
            os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
        )
        if local_only_now:
            messagebox.showinfo(
                t("env_check.update_title"),
                t("env_check.update_local_only_msg"),
                parent=self,
            )
            return

        self._checking_update = True
        self.update_btn.configure(state="disabled")
        self.header_status_var.set(t("env_check.update_checking"))

        def _worker() -> None:
            res = check_github_update(current_version=APP_VERSION, local_only=local_only_now)

            def _done() -> None:
                self._checking_update = False
                if not self.winfo_exists():
                    return
                self.update_btn.configure(state="normal")
                if self._report is not None:
                    self._render_report(self._report)
                if res.status == STATUS_LOCAL_ONLY:
                    messagebox.showinfo(
                        t("env_check.update_title"),
                        t("env_check.update_local_only_msg"),
                        parent=self,
                    )
                elif res.status == STATUS_UPDATE_AVAILABLE:
                    if hasattr(self.app, "open_app_update_dialog"):
                        self.app.open_app_update_dialog(res, parent=self)
                    else:
                        from ui_dialogs import AppUpdateDialog

                        AppUpdateDialog(self.app, res, parent=self)
                elif res.status == STATUS_UP_TO_DATE:
                    messagebox.showinfo(
                        t("env_check.update_title"),
                        t("env_check.update_up_to_date_msg", current=res.current_version),
                        parent=self,
                    )
                else:
                    messagebox.showwarning(
                        t("env_check.update_title"),
                        t("env_check.update_error_msg", error=res.error or "unknown"),
                        parent=self,
                    )

            try:
                self.after(0, _done)
            except (tk.TclError, RuntimeError):
                pass

        threading.Thread(target=_worker, daemon=True, name="vtp-update-check").start()
