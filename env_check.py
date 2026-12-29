"""env_check.py - 環境健檢／首次啟動精靈與去敏感化診斷報告產生器"""

from __future__ import annotations

import hashlib
import importlib.util
import ipaddress
import logging
import math
import os
import platform
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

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

_SENSITIVE_ENV_NAMES = frozenset({
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENAI_API_KEY",
    "CLIPPER_OPENAI_API_KEY",
    "COHERE_API_KEY",
    "ANTHROPIC_API_KEY",
    "HF_TOKEN",
    "HUGGING_FACE_HUB_TOKEN",
    "HUGGINGFACEHUB_API_TOKEN",
})

_SENSITIVE_ENV_SUBSTRINGS = (
    "TOKEN",
    "SECRET",
    "APIKEY",
    "API_KEY",
    "PASSWORD",
    "PASSWD",
    "CREDENTIAL",
    "COOKIE",
    "PRIVATE_KEY",
    "AUTH",
)

_SENSITIVE_ENV_PREFIXES = (
    "VTPULSE_",
    "CLIPPER_",
)

_ENV_CHECK_LOGGER = logging.getLogger("vtpulse.env_check")

_URL_YTDLP_RELEASES = "https://github.com/yt-dlp/yt-dlp/releases/latest"
_URL_YTDLP_OFFICIAL_EXE = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe"
_URL_YTDLP_OFFICIAL_SHA256 = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/SHA2-256SUMS"
_URL_STREAMLINK_RELEASES = "https://github.com/streamlink/windows-builds/releases/latest"
_URL_STREAMLINK_API_LATEST = "https://api.github.com/repos/streamlink/windows-builds/releases/latest"
_URL_FFMPEG_BUILDS = "https://www.gyan.dev/ffmpeg/builds/"
_URL_NODEJS = "https://nodejs.org/"
_URL_DENO = "https://deno.com/"

_OFFICIAL_DOWNLOAD_HOSTS = frozenset({
    "github.com",
    "api.github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "github-releases.githubusercontent.com",
})
_CROSS_ORIGIN_STRIP_HEADERS = frozenset({
    "authorization",
    "proxy-authorization",
    "cookie",
    "x-clipper-token",
})
_MAX_OFFICIAL_REDIRECTS = 5
_YTDLP_MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024
_STREAMLINK_MAX_DOWNLOAD_BYTES = 250 * 1024 * 1024
_ZIP_MAX_TOTAL_BYTES = 512 * 1024 * 1024
_ZIP_MAX_FILE_BYTES = 256 * 1024 * 1024
_ZIP_MAX_FILES = 8000
_WIN_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
_WIN_RESERVED_DEVICE_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_CGNAT_NETWORK = ipaddress.IPv4Network("100.64.0.0/10")
_NAT64_WELL_KNOWN_NETWORK = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL_USE_NETWORK = ipaddress.IPv6Network("64:ff9b:1::/48")


def _normalize_timeout_sec(
    value: Any,
    default: float,
    *,
    min_val: float = 0.05,
    max_val: float = 600.0,
) -> float:
    """驗證並夾限逾時秒數為有限正數（拒絕 bool / None / NaN / Inf / 非正數）。"""
    if isinstance(value, bool) or value is None:
        return float(default)
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return float(default)
    if not math.isfinite(num) or num <= 0.0:
        return float(default)
    return max(float(min_val), min(float(max_val), num))


def _is_symlink_or_reparse_point(path: Path) -> bool:
    """檢查路徑是否為符號連結或 Windows 重解析點（含 NTFS 目錄接合點 Junction）。"""
    p = Path(path)
    try:
        if p.is_symlink():
            return True
    except OSError:
        return True
    try:
        st = os.lstat(str(p))
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    if attrs and (attrs & _WIN_FILE_ATTRIBUTE_REPARSE_POINT):
        return True
    return False


def _is_disallowed_ip(ip_obj: Any) -> bool:
    """檢查 IP 是否為非公網位址（封鎖私有、迴環、鏈路本地、CGNAT、NAT64、site-local 等）。"""
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None and _is_disallowed_ip(ip_obj.ipv4_mapped):
            return True
        if ip_obj.sixtofour is not None and _is_disallowed_ip(ip_obj.sixtofour):
            return True
        if ip_obj.teredo is not None:
            teredo_server, teredo_client = ip_obj.teredo
            if _is_disallowed_ip(teredo_server) or _is_disallowed_ip(teredo_client):
                return True
        if ip_obj in _NAT64_WELL_KNOWN_NETWORK or ip_obj in _NAT64_LOCAL_USE_NETWORK:
            return True
        if getattr(ip_obj, "is_site_local", False):
            return True
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NETWORK:
        return True
    if not getattr(ip_obj, "is_global", False):
        return True
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return True
    return False


def _host_resolves_to_disallowed_ip(host: str) -> bool:
    """以 DNS 解析檢查主機 IP（Fail-Closed：解析失敗或任一結果落於私有／迴環／非公網即拒絕）。"""
    raw_h = str(host or "").strip().lower()
    if not raw_h or "%" in raw_h or raw_h.startswith(".") or ".." in raw_h:
        return True
    h = raw_h[:-1] if raw_h.endswith(".") else raw_h
    if not h:
        return True
    try:
        import local_bridge

        if hasattr(local_bridge, "_host_resolves_to_disallowed_ip"):
            return bool(local_bridge._host_resolves_to_disallowed_ip(h))
    except Exception:
        pass
    try:
        infos = socket.getaddrinfo(h, None, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return True
    if not infos:
        return True
    for info in infos:
        try:
            addr = str(info[4][0]).split("%", 1)[0]
            ip_obj = ipaddress.ip_address(addr)
        except (ValueError, IndexError, TypeError):
            return True
        if _is_disallowed_ip(ip_obj):
            return True
    return False


def _url_origin_tuple(raw_url: str) -> Tuple[str, str, int]:
    try:
        p = urllib.parse.urlsplit(str(raw_url or "").strip())
        scheme = (p.scheme or "").lower()
        host = (p.hostname or "").rstrip(".").lower()
        port = p.port if p.port is not None else (443 if scheme == "https" else 80)
        return scheme, host, int(port)
    except ValueError:
        return "", "", 0


def _validate_official_https_url(raw_url: str, *, check_dns: bool = True) -> bool:
    """驗證網址必為官方下載白名單 HTTPS 網址，並可選執行 Fail-Closed IP／DNS 防護。"""
    u = str(raw_url or "").strip()
    if not u or "\\" in u:
        return False
    if any(ch.isspace() or ord(ch) < 32 or 0x7F <= ord(ch) <= 0x9F for ch in u):
        return False
    try:
        parsed = urllib.parse.urlsplit(u)
    except ValueError:
        return False
    if (parsed.scheme or "").lower() != "https":
        return False
    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port is not None and port != 443:
        return False
    raw_host = (parsed.hostname or "").strip().lower()
    if not raw_host or "%" in raw_host or "%" in (parsed.netloc or ""):
        return False
    if raw_host.startswith(".") or ".." in raw_host:
        return False
    host = raw_host[:-1] if raw_host.endswith(".") else raw_host
    try:
        host_ascii = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return False
    if host_ascii not in _OFFICIAL_DOWNLOAD_HOSTS:
        return False
    if check_dns and _host_resolves_to_disallowed_ip(host_ascii):
        return False
    return True


class _OfficialHttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    """官方下載專用重導向守門員：最多 5 跳、攔截前關 fp、強制 HTTPS 官方白名單與 DNS/IP 檢查、跨 origin 清機密標頭。"""

    max_redirections = _MAX_OFFICIAL_REDIRECTS
    max_repeats = 2

    @staticmethod
    def _close_fp(fp: Any) -> None:
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass

    def redirect_request(
        self,
        req: Any,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Any:
        visited = getattr(req, "redirect_dict", None)
        if isinstance(visited, dict) and sum(int(v) for v in visited.values()) >= self.max_redirections:
            self._close_fp(fp)
            raise urllib.error.URLError("Too many redirects")

        old_url = str(getattr(req, "full_url", "") or "")
        resolved_newurl = urllib.parse.urljoin(old_url, str(newurl or "").strip())
        if not _validate_official_https_url(resolved_newurl, check_dns=True):
            self._close_fp(fp)
            raise urllib.error.URLError("Blocked untrusted redirect target")

        new_req = super().redirect_request(req, fp, code, msg, headers, resolved_newurl)
        if new_req is None:
            return None

        if _url_origin_tuple(old_url) != _url_origin_tuple(resolved_newurl):
            for hdr_map in (
                getattr(new_req, "headers", None),
                getattr(new_req, "unredirected_hdrs", None),
            ):
                if isinstance(hdr_map, dict):
                    for k in list(hdr_map.keys()):
                        if str(k).lower() in _CROSS_ORIGIN_STRIP_HEADERS:
                            hdr_map.pop(k, None)
        return new_req


def _build_official_https_opener() -> urllib.request.OpenerDirector:
    """建立受控的官方 HTTPS 下載 OpenerDirector。"""
    return urllib.request.build_opener(_OfficialHttpsRedirectHandler())


_OFFICIAL_HTTPS_OPENER = _build_official_https_opener()


def _open_official_https_url(req: urllib.request.Request, *, timeout: float) -> Any:
    """以官方白名單驗證＋受控重導向 Opener 開啟 HTTPS 下載請求。"""
    target_url = str(getattr(req, "full_url", req) or "")
    if not _validate_official_https_url(target_url, check_dns=True):
        raise urllib.error.URLError("Blocked untrusted official download URL")
    return _OFFICIAL_HTTPS_OPENER.open(req, timeout=timeout)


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
    - 僅接受 ISOLATED_UNINSTALL_WHITELIST 內鍵名，拒絕任何外部路徑、相對跳層（..）、符號連結或 Windows 重解析點（含 NTFS Junction）。
    - 強制驗證 bin_root == raw_bin.resolve() 且 resolved_target == (bin_root / rel_parts[1])。
    """
    if not isinstance(component, str):
        raise ValueError(t("env_check.uninstall_not_allowed"))
    comp = component.strip().lower()
    rel_parts = ISOLATED_UNINSTALL_WHITELIST.get(comp)
    if not rel_parts or len(rel_parts) != 2 or rel_parts[0] != "bin":
        raise ValueError(t("env_check.uninstall_not_allowed"))

    root = (Path(project_root) if project_root is not None else Path(__file__).resolve().parent).resolve()
    raw_bin = root / "bin"
    if _is_symlink_or_reparse_point(raw_bin):
        raise ValueError(t("env_check.uninstall_not_allowed"))
    bin_root = raw_bin.resolve()
    if bin_root != raw_bin:
        raise ValueError(t("env_check.uninstall_not_allowed"))
    try:
        bin_root.relative_to(root)
    except ValueError as exc:
        raise ValueError(t("env_check.uninstall_not_allowed")) from exc

    raw_target = root.joinpath(*rel_parts)
    if _is_symlink_or_reparse_point(raw_target):
        raise ValueError(t("env_check.uninstall_not_allowed"))
    resolved_target = raw_target.resolve()
    expected_target = bin_root / rel_parts[1]
    if (
        resolved_target != expected_target
        or resolved_target == bin_root
        or resolved_target == root
        or resolved_target.parent != bin_root
    ):
        raise ValueError(t("env_check.uninstall_not_allowed"))
    try:
        resolved_target.relative_to(bin_root)
    except ValueError as exc:
        raise ValueError(t("env_check.uninstall_not_allowed")) from exc
    return resolved_target


def compute_directory_size_bytes(directory: Path) -> int:
    """計算指定目錄實際磁碟佔用位元組數（不追蹤符號連結與 Windows 重解析點，避免越界或迴圈）。"""
    total = 0
    try:
        p = Path(directory)
        if not p.is_dir() or _is_symlink_or_reparse_point(p):
            return 0
        for dirpath, dirnames, filenames in os.walk(p, followlinks=False):
            # 原地剪枝：排除符號連結與 Windows NTFS 接合點／重解析點
            dirnames[:] = [
                d for d in dirnames if not _is_symlink_or_reparse_point(Path(dirpath) / d)
            ]
            for fname in filenames:
                fp = Path(dirpath) / fname
                try:
                    if _is_symlink_or_reparse_point(fp):
                        continue
                    st = fp.lstat()
                    if stat.S_ISREG(st.st_mode):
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


def _safe_rmtree_no_reparse(target_dir: Path) -> None:
    """安全遞迴刪除目錄：絕不進入符號連結或 Windows 重解析點（NTFS Junction），且 chmod 前強制覆驗非重解析點。"""
    cur = Path(target_dir)
    if _is_symlink_or_reparse_point(cur):
        raise PermissionError("Refusing to traverse symlink or reparse point")

    def _remove_entry(path: Path) -> None:
        if _is_symlink_or_reparse_point(path):
            # 僅移除連結／接合點本身，絕不遞迴進入目標且絕不對連結執行 chmod
            try:
                os.unlink(str(path))
            except (PermissionError, IsADirectoryError, OSError):
                os.rmdir(str(path))
            return
        try:
            st = os.lstat(str(path))
        except FileNotFoundError:
            return
        if stat.S_ISDIR(st.st_mode):
            with os.scandir(str(path)) as it:
                children = [Path(ent.path) for ent in it]
            for ch in children:
                _remove_entry(ch)
            try:
                os.rmdir(str(path))
            except PermissionError:
                if _is_symlink_or_reparse_point(path):
                    raise PermissionError("Refusing to chmod symlink or reparse point")
                os.chmod(str(path), 0o700)
                os.rmdir(str(path))
        else:
            try:
                os.unlink(str(path))
            except PermissionError:
                if _is_symlink_or_reparse_point(path):
                    raise PermissionError("Refusing to chmod symlink or reparse point")
                os.chmod(str(path), 0o700)
                os.unlink(str(path))

    _remove_entry(cur)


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
    1. 嚴格驗證白名單鍵名、非重解析點與 resolve() 精確等於 <project_root>/bin/<comp>（絕不誤刪外部檔案）。
    2. 檢查是否有任務執行中（is_busy 或 active_tasks_check()），忙碌時拒絕移除防止鎖檔。
    3. 與安裝共用全域互斥鎖，釋放常駐模型句柄後安全移除並回傳相對路徑、釋放空間與去敏感化結果。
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

    safe_rel_target = "/".join(ISOLATED_UNINSTALL_WHITELIST[comp])

    # 若外部測試或呼叫端額外傳入路徑覆寫，仍強制驗證其非重解析點且 resolve() 精確等於白名單目標，防路徑逃逸
    if target_path_override is not None:
        try:
            root = (Path(project_root) if project_root is not None else Path(__file__).resolve().parent).resolve()
            raw_bin = root / "bin"
            if _is_symlink_or_reparse_point(raw_bin):
                raise ValueError("bin reparse point not allowed")
            bin_root = raw_bin.resolve()
            if bin_root != raw_bin:
                raise ValueError("bin path mismatch")
            override_p = Path(target_path_override)
            if _is_symlink_or_reparse_point(override_p):
                raise ValueError("symlink or reparse point not allowed")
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
            "target_path": safe_rel_target,
            "message": t("env_check.uninstall_busy_msg"),
        }

    if not _ENV_INSTALL_MUTEX.acquire(blocking=False):
        return {
            "ok": False,
            "component": comp,
            "status": "busy",
            "freed_bytes": 0,
            "target_path": safe_rel_target,
            "message": t("env_check.uninstall_busy_msg"),
        }

    try:
        # 取得鎖後再次驗證路徑非符號連結／重解析點，防 TOCTOU
        try:
            target_dir = resolve_isolated_uninstall_dir(comp, project_root=project_root)
        except ValueError:
            return {
                "ok": False,
                "component": comp,
                "status": "not_allowed",
                "freed_bytes": 0,
                "target_path": "",
                "message": t("env_check.uninstall_not_allowed"),
            }
        if not target_dir.exists():
            return {
                "ok": False,
                "component": comp,
                "status": "not_found",
                "freed_bytes": 0,
                "target_path": safe_rel_target,
                "message": t("env_check.uninstall_not_found"),
            }
        if not target_dir.is_dir() or _is_symlink_or_reparse_point(target_dir):
            return {
                "ok": False,
                "component": comp,
                "status": "not_allowed",
                "freed_bytes": 0,
                "target_path": "",
                "message": t("env_check.uninstall_not_allowed"),
            }

        freed_bytes = compute_directory_size_bytes(target_dir)
        _release_resident_handles_for_uninstall(comp)
        _safe_rmtree_no_reparse(target_dir)
        _refresh_env_caches_after_install()
        disp_name = t(_ISOLATED_UNINSTALL_TITLE_KEYS.get(comp, comp))
        size_txt = format_approx_disk_size(freed_bytes)
        return {
            "ok": True,
            "component": comp,
            "status": "removed",
            "freed_bytes": freed_bytes,
            "target_path": safe_rel_target,
            "message": t("env_check.uninstall_success", name=disp_name, size=size_txt),
        }
    except Exception as exc:
        disp_name = t(_ISOLATED_UNINSTALL_TITLE_KEYS.get(comp, comp))
        safe_err = sanitize_env_api_text(exc, 180)
        return {
            "ok": False,
            "component": comp,
            "status": "failed",
            "freed_bytes": 0,
            "target_path": safe_rel_target,
            "message": t("env_check.uninstall_fail_msg", name=disp_name, error=safe_err),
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


def _make_unique_temp_suffix() -> str:
    """產生含 PID、執行緒 ID 與隨機十六進位 Token 的唯一暫存識別碼，防並發互踩。"""
    return f"{os.getpid()}_{threading.get_ident()}_{secrets.token_hex(4)}"


def _remaining_deadline_timeout(deadline: float, per_call_cap: float) -> float:
    rem = deadline - time.monotonic()
    if rem <= 0.0:
        raise TimeoutError("Download timed out")
    return max(0.05, min(per_call_cap, rem))


def download_standalone_yt_dlp(
    target_dir: Optional[Path] = None,
    *,
    progress_cb: Optional[Callable[[str], None]] = None,
    local_only: Optional[bool] = None,
    timeout_sec: float = 60.0,
    total_timeout_sec: Optional[float] = None,
    min_size_bytes: int = 1024 * 1024,
    max_size_bytes: int = _YTDLP_MAX_DOWNLOAD_BYTES,
) -> Tuple[bool, str]:
    """
    從 yt-dlp 官方 GitHub Releases 單鍵下載獨立版 yt-dlp.exe 至 bin/yt-dlp.exe：
    - 嚴格遵守僅本機模式（VTCLIP_LOCAL_ONLY_PRIVACY=1 時立即攔截）。
    - 全程經受控 HTTPS 官方白名單與重導向守門員下載，限制大小上限與總逾時。
    - 寫入具唯一名稱之 .tmp 暫存檔、拒絕符號連結／重解析點、驗證 PE 標頭（b'MZ'）與官方 SHA2-256SUMS，
      fsync 後以 os.replace() 原子替換目標檔（含短暫鎖檔重試），不污染主 .venv。
    """
    eff_local_only = (
        bool(local_only) if local_only is not None else False
    ) or (os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1")
    if eff_local_only:
        return False, t("env_check.ytdlp_dl_local_only")

    eff_timeout = _normalize_timeout_sec(timeout_sec, 60.0, min_val=0.05, max_val=300.0)
    eff_total_timeout = (
        _normalize_timeout_sec(total_timeout_sec, eff_timeout * 2.0, min_val=0.05, max_val=600.0)
        if total_timeout_sec is not None
        else max(eff_timeout, eff_timeout * 2.0)
    )
    eff_max_bytes = max(int(min_size_bytes), int(max_size_bytes))
    deadline = time.monotonic() + eff_total_timeout

    dest_dir = Path(target_dir) if target_dir is not None else (Path(__file__).resolve().parent / "bin")
    dest_exe = dest_dir / "yt-dlp.exe"
    tmp_exe = dest_dir / f".yt-dlp.exe.{_make_unique_temp_suffix()}.tmp"

    headers = {"User-Agent": "VTPulse/2.0 (Windows; Python urllib)"}
    try:
        if _is_symlink_or_reparse_point(dest_dir):
            return False, t("env_check.ytdlp_dl_failed", error="unsafe target directory")
        dest_dir.mkdir(parents=True, exist_ok=True)
        if _is_symlink_or_reparse_point(dest_dir) or _is_symlink_or_reparse_point(dest_exe) or _is_symlink_or_reparse_point(tmp_exe):
            return False, t("env_check.ytdlp_dl_failed", error="unsafe symlink or reparse point")

        if progress_cb:
            progress_cb(t("env_check.ytdlp_dl_fetching_sha"))
        sha_req = urllib.request.Request(_URL_YTDLP_OFFICIAL_SHA256, headers=headers, method="GET")
        with _open_official_https_url(sha_req, timeout=_remaining_deadline_timeout(deadline, eff_timeout)) as sha_resp:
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
        with _open_official_https_url(exe_req, timeout=_remaining_deadline_timeout(deadline, eff_timeout)) as resp, tmp_exe.open("wb") as fp:
            while True:
                if time.monotonic() > deadline:
                    raise TimeoutError("Download timed out")
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                if total_written + len(chunk) > eff_max_bytes:
                    raise ValueError("Download size exceeds safety limit")
                if len(header_bytes) < 2:
                    header_bytes += chunk[: 2 - len(header_bytes)]
                fp.write(chunk)
                hasher.update(chunk)
                total_written += len(chunk)
            fp.flush()
            try:
                os.fsync(fp.fileno())
            except OSError:
                pass

        if progress_cb:
            progress_cb(t("env_check.ytdlp_dl_verifying"))

        if total_written < int(min_size_bytes) or header_bytes != b"MZ":
            tmp_exe.unlink(missing_ok=True)
            return False, t("env_check.ytdlp_dl_invalid_pe")

        actual_sha = hasher.hexdigest().lower()
        if actual_sha != expected_sha:
            tmp_exe.unlink(missing_ok=True)
            return False, t("env_check.ytdlp_dl_sha_mismatch")

        if _is_symlink_or_reparse_point(dest_dir) or _is_symlink_or_reparse_point(dest_exe) or _is_symlink_or_reparse_point(tmp_exe):
            tmp_exe.unlink(missing_ok=True)
            return False, t("env_check.ytdlp_dl_failed", error="unsafe symlink or reparse point")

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
            return False, t("env_check.ytdlp_dl_replace_failed", error=sanitize_env_api_text(last_err, 180))

        return True, t("env_check.ytdlp_dl_success")
    except Exception as exc:
        try:
            tmp_exe.unlink(missing_ok=True)
        except OSError:
            pass
        return False, t("env_check.ytdlp_dl_failed", error=sanitize_env_api_text(exc, 180))


def _is_windows_reserved_segment(segment: str) -> bool:
    """檢查單一路徑段是否為 Windows 保留裝置名（CON/PRN/AUX/NUL/COM1..9/LPT1..9）。"""
    cleaned = segment.rstrip(" .")
    if not cleaned:
        return True
    stem = cleaned.split(".", 1)[0].upper()
    return stem in _WIN_RESERVED_DEVICE_NAMES


def _safe_extract_zip_no_slip(
    zip_path: Path,
    dest_dir: Path,
    *,
    max_total_bytes: int = _ZIP_MAX_TOTAL_BYTES,
    max_file_bytes: int = _ZIP_MAX_FILE_BYTES,
    max_files: int = _ZIP_MAX_FILES,
) -> None:
    """
    安全解壓 ZIP 並嚴格防範：
    - Zip Slip 路徑穿越（絕對路徑、磁碟機代號、.. 越界）
    - Zip Bomb（總解壓位元組數、單檔位元組數與檔案數量上限，實際串流計數）
    - NTFS ADS（:）、NUL／控制字元、Windows 保留裝置名（CON/PRN/AUX/NUL/COM1..9/LPT1..9）
    - ZIP Unix symlink／特殊裝置節點與目標端符號連結／重解析點
    """
    dest_p = Path(dest_dir)
    if _is_symlink_or_reparse_point(dest_p):
        raise ValueError("Unsafe destination symlink or reparse point")
    dest_root = dest_p.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    if _is_symlink_or_reparse_point(dest_root):
        raise ValueError("Unsafe destination symlink or reparse point")

    total_extracted = 0
    file_count = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            raw_name = str(info.filename or "")
            if not raw_name:
                continue
            if "\x00" in raw_name or any(ord(ch) < 32 for ch in raw_name):
                raise ValueError(f"Unsafe control character in zip entry: {sanitize_env_api_text(raw_name, 120)}")
            if ":" in raw_name:
                raise ValueError(f"Unsafe NTFS ADS or drive colon in zip entry: {sanitize_env_api_text(raw_name, 120)}")

            # 拒絕 ZIP Unix symlink（0o120000）與非一般檔案／目錄的特殊裝置節點
            unix_mode = (int(info.external_attr) >> 16) & 0o170000
            if unix_mode == 0o120000:
                raise ValueError(f"Refusing symlink entry in zip: {sanitize_env_api_text(raw_name, 120)}")
            if unix_mode not in (0, 0o100000, 0o040000):
                raise ValueError(f"Refusing special file mode in zip: {sanitize_env_api_text(raw_name, 120)}")

            norm_posix = raw_name.replace("\\", "/")
            if norm_posix.startswith("/"):
                raise ValueError(f"Unsafe absolute zip entry path: {sanitize_env_api_text(raw_name, 120)}")
            parts = [p for p in norm_posix.split("/") if p and p != "."]
            if any(p == ".." for p in parts):
                raise ValueError(f"Zip Slip path traversal detected: {sanitize_env_api_text(raw_name, 120)}")
            for seg in parts:
                if ":" in seg or "\x00" in seg or _is_windows_reserved_segment(seg):
                    raise ValueError(f"Unsafe zip path segment: {sanitize_env_api_text(raw_name, 120)}")

            target_path = (dest_root / Path(*parts)).resolve() if parts else dest_root
            try:
                target_path.relative_to(dest_root)
            except ValueError as exc:
                raise ValueError(f"Zip Slip target escapes destination: {sanitize_env_api_text(raw_name, 120)}") from exc

            if info.is_dir() or raw_name.endswith(("/", "\\")):
                if _is_symlink_or_reparse_point(target_path):
                    raise ValueError("Refusing to extract into symlink or reparse point")
                target_path.mkdir(parents=True, exist_ok=True)
                continue

            file_count += 1
            if file_count > int(max_files):
                raise ValueError("Zip entry count exceeds safety limit")
            if int(info.file_size or 0) > int(max_file_bytes):
                raise ValueError("Zip entry declared size exceeds safety limit")

            target_path.parent.mkdir(parents=True, exist_ok=True)
            if _is_symlink_or_reparse_point(target_path.parent) or _is_symlink_or_reparse_point(target_path):
                raise ValueError("Refusing to write to symlink or reparse point")

            written_this_file = 0
            with zf.open(info, "r") as src, target_path.open("wb") as dst:
                while True:
                    chunk = src.read(64 * 1024)
                    if not chunk:
                        break
                    written_this_file += len(chunk)
                    total_extracted += len(chunk)
                    if written_this_file > int(max_file_bytes):
                        raise ValueError("Zip entry uncompressed size exceeds safety limit")
                    if total_extracted > int(max_total_bytes):
                        raise ValueError("Zip total uncompressed size exceeds safety limit")
                    dst.write(chunk)


def _select_streamlink_portable_asset(release_data: Dict[str, Any]) -> Tuple[str, str, str]:
    """從 streamlink/windows-builds Release JSON 挑選 x86_64 可攜式 ZIP（urlsplit 嚴格官方白名單），回傳 (name, url, expected_sha256)。"""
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
        if low.endswith("x86_64.zip") and _validate_official_https_url(dl_url, check_dns=False):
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


def _find_streamlink_checksum_asset_url(release_data: Dict[str, Any], asset_name: str) -> Tuple[str, str]:
    """在 Release assets 中尋找對應官方白名單 checksum 資產，回傳 (checksum_asset_name, url)。"""
    assets = release_data.get("assets")
    if not isinstance(assets, list) or not asset_name:
        return "", ""
    target_low = asset_name.strip().lower()
    preferred_names = (
        f"{target_low}.sha256",
        f"{target_low}.sha256sum",
        "sha256sums",
        "sha2-256sums",
        "sha256sums.txt",
        "checksums.txt",
        "checksums.sha256",
    )
    fallback_pair: Tuple[str, str] = ("", "")
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        cname = str(asset.get("name") or "").strip()
        curl = str(asset.get("browser_download_url") or "").strip()
        clow = cname.lower()
        if not cname or not _validate_official_https_url(curl, check_dns=False):
            continue
        if clow in preferred_names:
            return cname, curl
        if not fallback_pair[1] and (clow.endswith(".sha256") or clow.endswith(".sha256sum") or "sha256" in clow):
            fallback_pair = (cname, curl)
    return fallback_pair


def _parse_single_or_multi_sha256(text: str, asset_name: str, *, allow_bare_hash: bool = False) -> str:
    found = _parse_ytdlp_sha256_sums(text, asset_name)
    if found:
        return found
    if allow_bare_hash:
        for raw_line in str(text or "").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            m = re.match(r"^([0-9a-fA-F]{64})(?:\s|$)", line)
            if m:
                return m.group(1).lower()
            break
    return ""


def download_standalone_streamlink(
    target_dir: Optional[Path] = None,
    *,
    progress_cb: Optional[Callable[[str], None]] = None,
    local_only: Optional[bool] = None,
    timeout_sec: float = 90.0,
    total_timeout_sec: Optional[float] = None,
    max_size_bytes: int = _STREAMLINK_MAX_DOWNLOAD_BYTES,
) -> Tuple[bool, str]:
    """
    從官方 streamlink/windows-builds 下載最新穩定版 Windows x86_64 可攜式 ZIP 至 bin/streamlink/：
    - 嚴格遵守「🔒 僅本機模式（VTCLIP_LOCAL_ONLY_PRIVACY=1）」。
    - 全程經受控 HTTPS 官方白名單與重導向守門員下載，限制大小上限與總逾時。
    - 強制要求有效 SHA-256 摘要（Fail-Closed：依序檢查 asset digest／body／checksum 資產，缺失即拒裝）。
    - 解壓嚴格防範 Zip Slip、Zip Bomb、NTFS ADS、保留裝置名與 symlink；驗證 streamlink.exe 為 b'MZ' PE 執行檔。
    - 替換含短暫鎖檔重試，finally 確實清理暫存檔與未回滾之備份目錄。
    """
    eff_local_only = (
        bool(local_only) if local_only is not None else False
    ) or (os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1")
    if eff_local_only:
        return False, t("env_check.streamlink_dl_local_only")

    import json as _json

    eff_timeout = _normalize_timeout_sec(timeout_sec, 90.0, min_val=0.05, max_val=300.0)
    eff_total_timeout = (
        _normalize_timeout_sec(total_timeout_sec, eff_timeout * 2.0, min_val=0.05, max_val=600.0)
        if total_timeout_sec is not None
        else max(eff_timeout, eff_timeout * 2.0)
    )
    eff_max_bytes = max(1024 * 64, int(max_size_bytes))
    deadline = time.monotonic() + eff_total_timeout

    dest_dir = Path(target_dir) if target_dir is not None else (Path(__file__).resolve().parent / "bin" / "streamlink")
    parent_dir = dest_dir.parent
    uniq = _make_unique_temp_suffix()
    tmp_zip = parent_dir / f".streamlink_dl_{uniq}.zip.tmp"
    stage_dir = parent_dir / f".streamlink_stage_{uniq}"
    backup_dir = parent_dir / f".streamlink_bak_{uniq}"
    headers = {
        "User-Agent": "VTPulse/2.0 (Windows; Python urllib)",
        "Accept": "application/vnd.github+json",
    }
    swapped_old_to_backup = False
    try:
        if _is_symlink_or_reparse_point(parent_dir) or _is_symlink_or_reparse_point(dest_dir):
            return False, t("env_check.streamlink_dl_failed", error="unsafe target path")
        parent_dir.mkdir(parents=True, exist_ok=True)
        if _is_symlink_or_reparse_point(parent_dir) or _is_symlink_or_reparse_point(dest_dir):
            return False, t("env_check.streamlink_dl_failed", error="unsafe target path")

        if progress_cb:
            progress_cb(t("env_check.streamlink_dl_fetching_meta"))
        meta_req = urllib.request.Request(_URL_STREAMLINK_API_LATEST, headers=headers, method="GET")
        with _open_official_https_url(meta_req, timeout=_remaining_deadline_timeout(deadline, eff_timeout)) as resp:
            release_data = _json.loads(resp.read(1024 * 1024).decode("utf-8", errors="replace"))
        if not isinstance(release_data, dict):
            return False, t("env_check.streamlink_dl_asset_missing")

        asset_name, dl_url, expected_sha = _select_streamlink_portable_asset(release_data)
        if not dl_url:
            return False, t("env_check.streamlink_dl_asset_missing")

        if not expected_sha:
            cs_name, cs_url = _find_streamlink_checksum_asset_url(release_data, asset_name)
            if cs_url:
                cs_req = urllib.request.Request(cs_url, headers={"User-Agent": headers["User-Agent"]}, method="GET")
                with _open_official_https_url(cs_req, timeout=_remaining_deadline_timeout(deadline, eff_timeout)) as cs_resp:
                    cs_text = cs_resp.read(256 * 1024).decode("utf-8", errors="replace")
                expected_sha = _parse_single_or_multi_sha256(
                    cs_text,
                    asset_name,
                    allow_bare_hash=cs_name.lower().startswith(asset_name.lower()),
                )

        # Fail-Closed：完整檢查 digest／body／checksum 資產後仍無有效 SHA-256 即拒裝
        if not expected_sha or not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
            return False, t("env_check.streamlink_dl_sha_mismatch")

        if progress_cb:
            progress_cb(t("env_check.streamlink_dl_downloading", name=asset_name))
        dl_req = urllib.request.Request(dl_url, headers={"User-Agent": headers["User-Agent"]}, method="GET")
        hasher = hashlib.sha256()
        total_written = 0
        if _is_symlink_or_reparse_point(tmp_zip):
            return False, t("env_check.streamlink_dl_failed", error="unsafe temp path")
        with _open_official_https_url(dl_req, timeout=_remaining_deadline_timeout(deadline, eff_timeout)) as resp, tmp_zip.open("wb") as fp:
            while True:
                if time.monotonic() > deadline:
                    raise TimeoutError("Download timed out")
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                if total_written + len(chunk) > eff_max_bytes:
                    raise ValueError("Download size exceeds safety limit")
                fp.write(chunk)
                hasher.update(chunk)
                total_written += len(chunk)
            fp.flush()
            try:
                os.fsync(fp.fileno())
            except OSError:
                pass

        if total_written < 1024 * 64:
            return False, t("env_check.streamlink_dl_invalid_zip")

        if progress_cb:
            progress_cb(t("env_check.streamlink_dl_verifying"))
        if hasher.hexdigest().lower() != expected_sha:
            return False, t("env_check.streamlink_dl_sha_mismatch")

        if stage_dir.exists():
            _safe_rmtree_no_reparse(stage_dir)
        _safe_extract_zip_no_slip(tmp_zip, stage_dir)

        # 若可攜式 ZIP 內包有一層版本資料夾（如 streamlink-7.x.x-py313-x86_64/），自動展平至 bin/streamlink/
        top_entries = list(stage_dir.iterdir())
        effective_root = stage_dir
        if len(top_entries) == 1 and top_entries[0].is_dir() and not _is_symlink_or_reparse_point(top_entries[0]):
            effective_root = top_entries[0]

        exe_candidates = [
            effective_root / "bin" / "streamlink.exe",
            effective_root / "streamlink.exe",
        ]
        found_exe: Optional[Path] = None
        for cand in exe_candidates:
            if cand.is_file() and not _is_symlink_or_reparse_point(cand):
                found_exe = cand
                break
        if found_exe is None:
            return False, t("env_check.streamlink_dl_exe_missing")
        with found_exe.open("rb") as exe_fp:
            pe_hdr = exe_fp.read(2)
        if pe_hdr != b"MZ":
            return False, t("env_check.streamlink_dl_failed", error="invalid PE header")

        if _is_symlink_or_reparse_point(dest_dir) or _is_symlink_or_reparse_point(backup_dir):
            return False, t("env_check.streamlink_dl_failed", error="unsafe symlink or reparse point")
        if backup_dir.exists():
            _safe_rmtree_no_reparse(backup_dir)

        def _replace_with_retry(src_p: Path, dst_p: Path) -> None:
            last_exc: Optional[OSError] = None
            for attempt in range(4):
                try:
                    os.replace(str(src_p), str(dst_p))
                    return
                except OSError as exc:
                    last_exc = exc
                    if attempt < 3:
                        time.sleep(0.1)
            if last_exc is not None:
                raise last_exc

        if dest_dir.exists():
            _replace_with_retry(dest_dir, backup_dir)
            swapped_old_to_backup = True
        try:
            _replace_with_retry(effective_root, dest_dir)
        except Exception:
            if swapped_old_to_backup and backup_dir.exists() and not dest_dir.exists():
                try:
                    _replace_with_retry(backup_dir, dest_dir)
                    swapped_old_to_backup = False
                except OSError:
                    pass
            raise
        if backup_dir.exists():
            try:
                _safe_rmtree_no_reparse(backup_dir)
            except OSError:
                pass
            swapped_old_to_backup = False
        return True, t("env_check.streamlink_dl_success")
    except Exception as exc:
        return False, t("env_check.streamlink_dl_failed", error=sanitize_env_api_text(exc, 180))
    finally:
        try:
            tmp_zip.unlink(missing_ok=True)
        except OSError:
            pass
        if stage_dir.exists():
            try:
                _safe_rmtree_no_reparse(stage_dir)
            except OSError:
                shutil.rmtree(stage_dir, ignore_errors=True)
        # 清理未被回滾之 backup_dir（若 dest_dir 不存在則優先嘗試回滾，絕不刪除唯一備份）
        if backup_dir.exists():
            if not dest_dir.exists() and swapped_old_to_backup:
                try:
                    os.replace(str(backup_dir), str(dest_dir))
                except OSError:
                    pass
            elif dest_dir.exists():
                try:
                    _safe_rmtree_no_reparse(backup_dir)
                except OSError:
                    shutil.rmtree(backup_dir, ignore_errors=True)


def _sanitized_probe_env() -> Dict[str, str]:
    env = os.environ.copy()
    for key in list(env):
        upper = key.upper()
        if (
            upper in _SENSITIVE_ENV_NAMES
            or any(sub in upper for sub in _SENSITIVE_ENV_SUBSTRINGS)
            or any(upper.startswith(pref) for pref in _SENSITIVE_ENV_PREFIXES)
        ):
            env.pop(key, None)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _probe_cmd_first_line(cmd: List[str], timeout_sec: float = 4.0) -> str:
    c_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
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


_DIAG_APPS_SCRIPT_RE = re.compile(
    r"(https?://script\.google(?:usercontent)?\.com/(?:a/(?:[^/\s\"'<>]+/)?)?macros/s/)([^/\s\"'<>]+)",
    re.IGNORECASE,
)
_DIAG_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:secret|key|api_key|apikey|token|access_token|auth|password|sig|signature|x-amz-signature|x-amz-credential|x-amz-security-token|client_secret|refresh_token)=)([^&\s\"'<>]+)"
)
_DIAG_AUTH_HEADER_RE = re.compile(
    r"(?i)(\bAuthorization\s*[:=]\s*(?:(?:Bearer|Basic|Token|Digest)\s+)?)([^\s\"'<>|;,}\]]+)"
)
_DIAG_COOKIE_HEADER_RE = re.compile(
    r"(?i)(\b(?:Set-)?Cookie\s*[:=]\s*)([^\r\n\"'<>|}\]]+)"
)
_DIAG_QUOTED_WIN_PATH_RE = re.compile(r"(['\"])[A-Za-z]:[\\/][^'\"\r\n<>|]+\1")
_DIAG_WIN_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]"
    r"(?:(?:[^:\\/\r\n\"'<>|;,()\[\]]|\([^\\/\r\n\"'<>|;,()]+\)|\[[^\\/\r\n\"'<>|;,\[\]]+\])+[\\/])*"
    r"[^\s:\\/\"'<>|;,)\]]+"
    r"(?:[ \t]+[^\s:\\/\"'<>|;,)\]]+\.[A-Za-z0-9]{1,8})*[\\/]?"
)
_DIAG_UNC_PATH_RE = re.compile(
    r"\\\\[^\s\\/'\"<>|;,)\]]+"
    r"(?:[\\/](?:(?:[^:\\/\r\n\"'<>|;,()\[\]]|\([^\\/\r\n\"'<>|;,()]+\)|\[[^\\/\r\n\"'<>|;,\[\]]+\])+[\\/])*"
    r"[^\s:\\/\"'<>|;,)\]]+(?:[ \t]+[^\s:\\/\"'<>|;,)\]]+\.[A-Za-z0-9]{1,8})*[\\/]?)?"
)
_DIAG_UNIX_HOME_RE = re.compile(
    r"(?i)/(?:Users|home)/(?:[^:/\r\n\"'<>|;,()\[\]]+/)*[^\s:/\"'<>|;,)\]]+[\\/]?"
)


def sanitize_diagnostic_text(text: str) -> str:
    """移除或遮罩診斷文字中的 API Key、Token、GitHub PAT、Authorization/Cookie、Webhook 網址與專案／家目錄路徑。"""
    s = str(text or "")
    if not s:
        return ""

    # 優先替換專案根目錄與使用者家目錄（由長到短，避免巢狀路徑殘留）
    path_replacements: List[Tuple[str, str]] = []
    seen_norm: Set[str] = set()

    def _add_path_replacement(raw_path: str, token: str) -> None:
        cleaned = str(raw_path or "").strip()
        if len(cleaned) < 4:
            return
        for variant in (cleaned, cleaned.replace("\\", "/")):
            low = variant.lower()
            if low not in seen_norm:
                seen_norm.add(low)
                path_replacements.append((variant, token))

    try:
        _add_path_replacement(str(Path(__file__).resolve().parent), "<PROJECT_ROOT>")
    except (RuntimeError, OSError):
        pass

    home_raws: List[str] = []
    try:
        home_raws.append(str(Path.home()))
    except (RuntimeError, OSError):
        pass
    home_raws.append(os.environ.get("USERPROFILE", ""))
    home_raws.append(os.environ.get("HOME", ""))
    for raw_home in home_raws:
        _add_path_replacement(raw_home, "<USER_HOME>")

    for target_path, repl_token in sorted(path_replacements, key=lambda kv: len(kv[0]), reverse=True):
        s = re.sub(re.escape(target_path), repl_token, s, flags=re.IGNORECASE)

    # 遮罩含空白與一般格式的使用者帳號路徑段（線性時間，無 ReDoS）
    s = re.sub(r"(?i)([A-Za-z]:[\\/]+Users[\\/]+)([^\\/\r\n\"'<>|]+?)([\\/])", r"\1<USER>\3", s)
    s = re.sub(r"(?i)([A-Za-z]:[\\/]+Users[\\/]+)([^\\/\s\"'<>|]+)", r"\1<USER>", s)
    s = re.sub(r"(?i)(/(?:Users|home)/)([^/\r\n\"'<>|]+?)(/)", r"\1<USER>\3", s)
    s = re.sub(r"(?i)(/(?:Users|home)/)([^/\s\"'<>|]+)", r"\1<USER>", s)

    # 遮罩 Apps Script（含 Workspace /a/<domain>/macros/s/...）與敏感查詢參數／URL 帳密
    s = _DIAG_APPS_SCRIPT_RE.sub(r"\1<REDACTED>", s)
    s = _DIAG_QUERY_SECRET_RE.sub(r"\1***", s)
    s = re.sub(r"://[^/@\s]+@", "://***@", s)

    # 遮罩常見金鑰、GitHub PAT、Authorization、Cookie、Bearer 與鍵值對
    s = re.sub(r"\bAIza[0-9A-Za-z\-_]{12,}\b", "<REDACTED_KEY>", s)
    s = re.sub(r"\bsk-[0-9A-Za-z\-_]{10,}\b", "<REDACTED_KEY>", s)
    s = re.sub(r"\bhf_[0-9A-Za-z]{10,}\b", "<REDACTED_KEY>", s)
    s = re.sub(r"\b(?:gh[pousr]_[0-9A-Za-z]{16,}|github_pat_[0-9A-Za-z_]{16,})\b", "<REDACTED_KEY>", s)
    s = re.sub(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----", "<REDACTED_KEY>", s)
    s = _DIAG_AUTH_HEADER_RE.sub(r"\1***", s)
    s = _DIAG_COOKIE_HEADER_RE.sub(r"\1***", s)
    s = re.sub(r"(?i)(Bearer\s+)([0-9A-Za-z\-_\.]{6,})", r"\1***", s)
    s = re.sub(r"(?i)(X-Clipper-Token['\":\s=]+)([^\s\"'<>|;,}\]]+)", r"\1***", s)
    s = re.sub(
        r"""(?i)(["']?\b(?:[A-Za-z0-9_]*_)?(?:api_key|apikey|token|secret|password|passwd)["']?\s*[=:]\s*)(["']?)([^\s&'",;}\]]+)\2""",
        r"\1\2***\2",
        s,
    )
    return s


def _resolve_winget_exe() -> str:
    """安全解析 Windows WinGet 執行檔路徑：優先 %LOCALAPPDATA%\\Microsoft\\WindowsApps\\winget.exe，並拒 CWD 劫持與非 .exe。"""
    if os.name != "nt":
        return ""
    local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
    if local_appdata:
        try:
            cand = Path(local_appdata) / "Microsoft" / "WindowsApps" / "winget.exe"
            if cand.is_file() and cand.suffix.lower() == ".exe":
                return str(cand)
        except OSError:
            pass
    found = shutil.which("winget.exe")
    if not found:
        return ""
    try:
        found_p = Path(found).resolve()
        if not found_p.is_file() or found_p.suffix.lower() != ".exe":
            return ""
        cwd_p = Path.cwd().resolve()
        if os.path.normcase(str(found_p.parent)) == os.path.normcase(str(cwd_p)):
            return ""
        return str(found_p)
    except OSError:
        return ""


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
        if prog_files:
            cand = Path(prog_files) / "nodejs" / "node.exe"
            if cand.is_file():
                node_path = str(cand)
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
    try:
        refresh_windows_process_path()
    except Exception:
        pass
    try:
        bot._YTDLP_SUPPORTS_JS_RT.clear()
    except Exception:
        pass
    winget_ok = bool(os.name == "nt" and _resolve_winget_exe())
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    os_info = f"{platform.system()} {platform.release()} ({platform.machine()})"
    bin_dir_safe = not _is_symlink_or_reparse_point(root / "bin")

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

    # 2. yt-dlp（區分獨立版 / .venv 舊版 / 完全缺失，單項容錯隔離）
    try:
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
    except Exception as exc:
        items.append(
            EnvCheckItem(
                key="yt_dlp",
                group=GROUP_REQUIRED,
                title_key="env_check.item_ytdlp",
                status=STATUS_WARN,
                summary=t("env_check.scan_failed", error=sanitize_env_api_text(exc, 120)),
                detail=t("env_check.ytdlp_missing_hint"),
                action_kind="download_ytdlp",
                action_label_key="env_check.btn_download_ytdlp",
                action_target=_URL_YTDLP_RELEASES,
            )
        )

    # 3. FFmpeg 與 FFprobe（單項容錯隔離）
    ff_found = False
    try:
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
    except Exception as exc:
        ff_found = False
        items.append(
            EnvCheckItem(
                key="ffmpeg",
                group=GROUP_REQUIRED,
                title_key="env_check.item_ffmpeg",
                status=STATUS_WARN,
                summary=t("env_check.scan_failed", error=sanitize_env_api_text(exc, 120)),
                detail=t("env_check.ffmpeg_missing_hint"),
                action_kind="winget_ffmpeg" if winget_ok else "open_url",
                action_label_key="env_check.btn_winget_install" if winget_ok else "env_check.btn_open_download",
                action_target="Gyan.FFmpeg" if winget_ok else _URL_FFMPEG_BUILDS,
            )
        )

    # 4. JS Runtime（Deno / Node.js，單項容錯隔離）
    try:
        js_found, js_name, js_ver = _detect_js_runtime_info()
    except Exception as exc:
        js_found, js_name, js_ver = False, "", ""
        items.append(
            EnvCheckItem(
                key="js_runtime",
                group=GROUP_REQUIRED,
                title_key="env_check.item_js_runtime",
                status=STATUS_WARN,
                summary=t("env_check.scan_failed", error=sanitize_env_api_text(exc, 120)),
                detail=t("env_check.js_missing_hint"),
                action_kind="winget_deno" if winget_ok else "open_url",
                action_label_key="env_check.btn_winget_install" if winget_ok else "env_check.btn_open_download",
                action_target="DenoLand.Deno" if winget_ok else _URL_NODEJS,
            )
        )
    else:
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
    cuda_isolated_exists = bin_dir_safe and cuda_isolated_dir.is_dir() and not _is_symlink_or_reparse_point(cuda_isolated_dir)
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
    sep_exists = bin_dir_safe and sep_dir.is_dir() and not _is_symlink_or_reparse_point(sep_dir)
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
    cohere_exists = bin_dir_safe and cohere_dir.is_dir() and not _is_symlink_or_reparse_point(cohere_dir)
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
    diar_exists = bin_dir_safe and diar_dir.is_dir() and not _is_symlink_or_reparse_point(diar_dir)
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

    # 9.5 Streamlink（選配：Twitch 進行中直播側錄去廣告引擎，單項容錯隔離）
    sl_isolated_dir = root / "bin" / "streamlink"
    sl_isolated_exists = bin_dir_safe and sl_isolated_dir.is_dir() and not _is_symlink_or_reparse_point(sl_isolated_dir)
    sl_disk_bytes = compute_directory_size_bytes(sl_isolated_dir) if sl_isolated_exists else 0
    sl_size_suffix = (
        t("env_check.size_suffix", size=format_approx_disk_size(sl_disk_bytes))
        if sl_isolated_exists
        else ""
    )
    try:
        sl_exe = bot.find_streamlink_executable(root)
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
    except Exception as exc:
        items.append(
            EnvCheckItem(
                key="streamlink",
                group=GROUP_OPTIONAL,
                title_key="env_check.item_streamlink",
                status=STATUS_WARN,
                summary=t("env_check.scan_failed", error=sanitize_env_api_text(exc, 120)) + sl_size_suffix,
                detail=t("env_check.streamlink_missing_hint"),
                version="probe_error",
                action_kind="download_streamlink",
                action_label_key="env_check.btn_download_streamlink",
                action_target=_URL_STREAMLINK_RELEASES,
                uninstall_component="streamlink" if sl_isolated_exists else "",
                disk_size_bytes=sl_disk_bytes,
            )
        )

    # 10. 設定就緒摘要（AI 模型後端與 Google 試算表同步狀態，不含任何金鑰或網址，單項容錯隔離）
    prov = (llm_provider or "gemini").strip().lower()
    sheet_desc = (
        t("env_check.sheet_configured", count=int(sheet_profiles_count))
        if (sheet_profiles_count > 0 or sheet_has_webhook)
        else t("env_check.sheet_not_configured")
    )
    try:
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
    except Exception as exc:
        items.append(
            EnvCheckItem(
                key="config_summary",
                group=GROUP_OPTIONAL,
                title_key="env_check.item_config_summary",
                status=STATUS_WARN,
                summary=t("env_check.scan_failed", error=sanitize_env_api_text(exc, 120)),
                detail=t("env_check.config_summary_detail"),
                version=f"provider={prov}, ai_ready=False, sheet_profiles={int(sheet_profiles_count)}",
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

_ENV_INSTALL_MUTEX = threading.Lock()
_LAST_ENV_INSTALL_LOCK = threading.Lock()
_LAST_ENV_INSTALL_RESULT: Optional[Dict[str, Any]] = None


def get_last_env_install_result() -> Optional[Dict[str, Any]]:
    """回傳最近一次 install_env_component 的去敏感化安裝結果快照（無紀錄時回傳 None）。"""
    with _LAST_ENV_INSTALL_LOCK:
        return dict(_LAST_ENV_INSTALL_RESULT) if _LAST_ENV_INSTALL_RESULT is not None else None


def sanitize_env_api_text(text: Any, max_len: int = 500) -> str:
    """將環境健檢／安裝回應文字嚴格去敏感化並清除控制字元（含空白 Windows／UNC 路徑、API Key、Token 與 Webhook ID）。"""
    raw = str(text or "")
    if not raw:
        return ""
    # 先遮罩完整 Windows／UNC／Unix 家目錄路徑（含空白段），避免先套 <USER> 標籤後阻斷完整路徑匹配
    s = _DIAG_QUOTED_WIN_PATH_RE.sub(lambda m: f"{m.group(1)}<LOCAL_PATH>{m.group(1)}", raw)
    s = _DIAG_WIN_PATH_RE.sub("<LOCAL_PATH>", s)
    s = _DIAG_UNC_PATH_RE.sub("<LOCAL_PATH>", s)
    s = _DIAG_UNIX_HOME_RE.sub("<LOCAL_PATH>", s)
    s = sanitize_diagnostic_text(s)
    out_chars: List[str] = []
    for ch in s:
        if ch in ("\r", "\n", "\t"):
            out_chars.append(" ")
        elif ord(ch) >= 32 and ord(ch) != 127:
            out_chars.append(ch)
    return "".join(out_chars).strip()[:max_len]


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
    """透過 WinGet 安裝嚴格白名單內的官方套件（僅 Windows、完整 .exe 解析、帶 --source winget／CREATE_NO_WINDOW／stdin=DEVNULL、禁用 shell=True）。"""
    comp = str(component or "").strip().lower()
    pkg_id = _WINGET_WHITELIST_PKG_IDS.get(comp, "")
    if not pkg_id:
        return False, "不支援的 WinGet 白名單元件。"
    if os.name != "nt":
        return False, "目前作業系統不支援 WinGet 自動安裝。"
    winget_exe = _resolve_winget_exe()
    if not winget_exe:
        return False, "系統未偵測到 WinGet，請改由官方網站手動下載安裝。"
    c_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
    eff_timeout = _normalize_timeout_sec(timeout_sec, 600.0, min_val=10.0, max_val=1800.0)
    try:
        proc = subprocess.run(
            [
                winget_exe,
                "install",
                "--id",
                pkg_id,
                "-e",
                "--source",
                "winget",
                "--accept-source-agreements",
                "--accept-package-agreements",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=eff_timeout,
            env=_sanitized_probe_env(),
            creationflags=c_flags,
        )
        if proc.returncode == 0:
            return True, f"已透過 WinGet 安裝 {pkg_id}。"
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        err_line = sanitize_env_api_text(tail[-1], 180) if tail else f"exit={proc.returncode}"
        return False, f"WinGet 安裝 {pkg_id} 失敗：{err_line}"
    except Exception as exc:
        return False, f"WinGet 安裝 {pkg_id} 失敗：{sanitize_env_api_text(exc, 180)}"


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
    - 具備全域非阻塞安裝互斥鎖（防並發重複下載或互踩 bin/，啟動失敗必釋放鎖）。
    - 於背景執行緒執行安裝並設有限正數等待逾時保護；完成結果同步寫入去敏感化模組狀態與安全日誌。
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

    eff_wait = _normalize_timeout_sec(wait_timeout_sec, 45.0, min_val=0.05, max_val=300.0)

    if not _ENV_INSTALL_MUTEX.acquire(blocking=False):
        return {
            "ok": False,
            "component": comp,
            "status": "busy",
            "http_status": 409,
            "message": "目前已有另一個環境元件安裝作業正在進行中，請稍候完成後再重試。",
        }

    done_event = threading.Event()
    result_box: Dict[str, Any] = {}

    try:
        root = Path(project_root) if project_root is not None else Path(__file__).resolve().parent

        def _worker() -> None:
            global _LAST_ENV_INSTALL_RESULT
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
                    # Fail-Closed：僅當回傳 dict 明確標示 runtime_ready=True 時判定成功
                    ok = bool(res_cuda.get("runtime_ready", False)) if isinstance(res_cuda, dict) else False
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
                raw_msg = f"安裝 {comp} 失敗：{sanitize_env_api_text(exc, 180)}"
            finally:
                safe_msg = sanitize_env_api_text(raw_msg, 300)
                final_res: Dict[str, Any] = {
                    "ok": bool(ok),
                    "component": comp,
                    "status": "installed" if ok else "failed",
                    "http_status": 200 if ok else 500,
                    "message": safe_msg,
                }
                result_box["res"] = final_res
                with _LAST_ENV_INSTALL_LOCK:
                    _LAST_ENV_INSTALL_RESULT = {
                        **final_res,
                        "finished_at": time.time(),
                    }
                try:
                    if ok:
                        _ENV_CHECK_LOGGER.info("[env_install] component=%s status=installed msg=%s", comp, safe_msg)
                    else:
                        _ENV_CHECK_LOGGER.warning("[env_install] component=%s status=failed msg=%s", comp, safe_msg)
                except Exception:
                    pass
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
    except Exception as exc:
        try:
            _ENV_INSTALL_MUTEX.release()
        except RuntimeError:
            pass
        safe_err = sanitize_env_api_text(exc, 180)
        fail_res: Dict[str, Any] = {
            "ok": False,
            "component": comp,
            "status": "failed",
            "http_status": 500,
            "message": f"啟動 {comp} 安裝背景作業失敗：{safe_err}",
        }
        with _LAST_ENV_INSTALL_LOCK:
            _LAST_ENV_INSTALL_RESULT = {
                **fail_res,
                "finished_at": time.time(),
            }
        try:
            _ENV_CHECK_LOGGER.warning("[env_install] component=%s status=start_failed msg=%s", comp, safe_err)
        except Exception:
            pass
        return fail_res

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
        self._busy_op_count = 0
        self._item_action_buttons: List[ttk.Button] = []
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

    def _is_local_only_now(self) -> bool:
        """同時檢查主程式 Tk 變數與環境變數 VTCLIP_LOCAL_ONLY_PRIVACY。"""
        tk_local = False
        try:
            var = getattr(getattr(self, "app", None), "local_only_privacy_var", None)
            if var is not None:
                tk_local = bool(var.get())
        except Exception:
            tk_local = False
        env_local = os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
        return bool(tk_local or env_local)

    def _set_item_buttons_state(self, state: str) -> None:
        for btn in list(getattr(self, "_item_action_buttons", ()) or ()):
            try:
                if btn.winfo_exists():
                    btn.configure(state=state)
            except Exception:
                pass

    def _is_busy_now(self) -> bool:
        if int(getattr(self, "_busy_op_count", 0)) > 0:
            return True
        return any(
            bool(getattr(self, flag, False))
            for flag in (
                "_scanning",
                "_downloading_ytdlp",
                "_downloading_streamlink",
                "_installing_winget",
                "_installing_diarization",
                "_uninstalling",
            )
        )

    def _begin_busy_op(self, *, indeterminate: bool = True) -> None:
        self._busy_op_count = int(getattr(self, "_busy_op_count", 0)) + 1
        rescan_btn = getattr(self, "rescan_btn", None)
        if rescan_btn is not None:
            try:
                if rescan_btn.winfo_exists():
                    rescan_btn.configure(state="disabled")
            except Exception:
                pass
        self._set_item_buttons_state("disabled")
        if indeterminate:
            try:
                self._set_action_progress(-1.0)
            except Exception:
                pass

    def _end_busy_op(self) -> None:
        cur = max(0, int(getattr(self, "_busy_op_count", 0)) - 1)
        self._busy_op_count = cur
        if cur > 0 or bool(getattr(self, "_scanning", False)):
            return
        try:
            if not self.winfo_exists():
                return
        except Exception:
            return
        try:
            self._stop_action_progress()
        except Exception:
            pass
        rescan_btn = getattr(self, "rescan_btn", None)
        if rescan_btn is not None:
            try:
                if rescan_btn.winfo_exists():
                    rescan_btn.configure(state="normal")
            except Exception:
                pass
        self._set_item_buttons_state("normal")

    def _show_busy_warning(self) -> None:
        busy_msg = t("env_check.uninstall_busy_msg")
        try:
            self._set_header_status(busy_msg, success=False)
        except Exception:
            if hasattr(self, "header_status_var"):
                self.header_status_var.set(busy_msg)
        messagebox.showwarning(
            t("env_check.uninstall_busy_title"),
            busy_msg,
            parent=self,
        )

    def refresh_i18n(self) -> None:
        """語系切換時即時刷新標題、按鈕，並在未掃描／未忙碌時觸發非阻塞重掃使 summary／detail 同步為新語系。"""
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
            if not self._is_busy_now():
                self._start_scan()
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
        if getattr(self, "_scanning", False):
            return
        self._scanning = True
        self._pending_post_notice = str(post_notice or "").strip()
        self._pending_post_notice_success = bool(post_notice_success)
        self._set_header_status(t("env_check.scanning"), success=False)
        self._begin_busy_op(indeterminate=True)
        snap = self._snapshot_app_inputs()

        def _worker() -> None:
            try:
                report = collect_env_health_report(
                    project_root=Path(__file__).resolve().parent,
                    **snap,
                )
            except Exception as exc:
                err_txt = sanitize_env_api_text(exc, 180)

                def _on_err() -> None:
                    self._scanning = False
                    self._end_busy_op()
                    if self.winfo_exists():
                        self._set_header_status(t("env_check.scan_failed", error=err_txt), success=False)

                try:
                    self.after(0, _on_err)
                except (tk.TclError, RuntimeError):
                    self._scanning = False
                    self._busy_op_count = max(0, int(getattr(self, "_busy_op_count", 0)) - 1)
                return

            def _on_done() -> None:
                self._scanning = False
                self._end_busy_op()
                if not self.winfo_exists():
                    return
                self._render_report(report)

            try:
                self.after(0, _on_done)
            except (tk.TclError, RuntimeError):
                self._scanning = False
                self._busy_op_count = max(0, int(getattr(self, "_busy_op_count", 0)) - 1)

        try:
            threading.Thread(target=_worker, daemon=True, name="vtp-env-check").start()
        except Exception as exc:
            self._scanning = False
            self._end_busy_op()
            if self.winfo_exists():
                self._set_header_status(
                    t("env_check.scan_failed", error=sanitize_env_api_text(exc, 180)),
                    success=False,
                )

    def _render_report(self, report: EnvCheckReport) -> None:
        self._report = report
        self._item_action_buttons = []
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
        busy_now = self._is_busy_now()
        if not hasattr(self, "_item_action_buttons") or self._item_action_buttons is None:
            self._item_action_buttons = []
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
                    act_btn = ttk.Button(
                        right,
                        text=t(it.action_label_key),
                        command=lambda item=it: self._run_item_action(item),
                        state="disabled" if busy_now else "normal",
                    )
                    act_btn.pack(side="left", padx=(0, 4) if has_uninstall else (0, 0))
                    self._item_action_buttons.append(act_btn)
                if has_uninstall:
                    uninst_btn = ttk.Button(
                        right,
                        text=t("env_check.btn_uninstall"),
                        style="Danger.TButton",
                        command=lambda item=it: self._run_item_uninstall(item),
                        state="disabled" if busy_now else "normal",
                    )
                    uninst_btn.pack(side="left")
                    self._item_action_buttons.append(uninst_btn)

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
        if self._is_busy_now() or _ENV_INSTALL_MUTEX.locked():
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
        self._begin_busy_op(indeterminate=True)
        self._set_header_status(t("env_check.uninstall_running", name=disp_name), success=False)

        def _worker() -> None:
            res = uninstall_isolated_component(
                comp,
                project_root=project_root,
                is_busy=False,
            )

            def _on_done() -> None:
                self._uninstalling = False
                self._end_busy_op()
                if not self.winfo_exists():
                    return
                msg = sanitize_env_api_text(res.get("message") or "", 300)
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
                self._busy_op_count = max(0, int(getattr(self, "_busy_op_count", 0)) - 1)

        try:
            threading.Thread(target=_worker, daemon=True, name=f"vtp-env-uninstall-{comp}").start()
        except Exception as exc:
            self._uninstalling = False
            self._end_busy_op()
            err_msg = sanitize_env_api_text(exc, 180)
            self._set_header_status(err_msg, success=False)
            messagebox.showwarning(t("env_check.uninstall_fail_title"), err_msg, parent=self)

    def _run_item_action(self, item: EnvCheckItem) -> None:
        if item.action_kind == "install_cuda":
            if self._is_busy_now() or _ENV_INSTALL_MUTEX.locked():
                self._show_busy_warning()
                return
            self.app._start_cuda_runtime_installation()
            return
        if item.action_kind == "install_diarization":
            if getattr(self, "_installing_diarization", False):
                return
            local_only_now = self._is_local_only_now()
            if local_only_now:
                msg = t("env_check.diar_install_local_only")
                self._set_header_status(msg, success=False)
                messagebox.showwarning(
                    t("env_check.diar_install_fail_title"),
                    msg,
                    parent=self,
                )
                return
            if self._is_busy_now() or not _ENV_INSTALL_MUTEX.acquire(blocking=False):
                self._show_busy_warning()
                return
            self._installing_diarization = True
            self._begin_busy_op(indeterminate=True)
            self._set_header_status(t("env_check.diar_installing"), success=False)
            project_root = Path(__file__).resolve().parent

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
                ok = False
                msg = ""
                try:
                    import speaker_diarization

                    speaker_diarization.install_diarization_backend(
                        log_cb=_diar_log,
                        progress_cb=_diar_progress,
                        project_root=project_root,
                        local_only=local_only_now,
                    )
                    ok = bool(speaker_diarization.is_diarization_installed(project_root))
                    if ok:
                        _refresh_env_caches_after_install()
                        msg = t("env_check.diar_install_success")
                    else:
                        msg = t("env_check.diar_install_failed", error="verification failed")
                except Exception as exc:
                    ok, msg = False, t("env_check.diar_install_failed", error=sanitize_env_api_text(exc, 180))
                finally:
                    try:
                        _ENV_INSTALL_MUTEX.release()
                    except RuntimeError:
                        pass

                def _diar_done() -> None:
                    self._installing_diarization = False
                    self._end_busy_op()
                    if not self.winfo_exists():
                        return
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
                    self._busy_op_count = max(0, int(getattr(self, "_busy_op_count", 0)) - 1)

            try:
                threading.Thread(target=_diar_worker, daemon=True, name="vtp-diar-install").start()
            except Exception as exc:
                try:
                    _ENV_INSTALL_MUTEX.release()
                except RuntimeError:
                    pass
                self._installing_diarization = False
                self._end_busy_op()
                err_msg = t("env_check.diar_install_failed", error=sanitize_env_api_text(exc, 180))
                self._set_header_status(err_msg, success=False)
                messagebox.showwarning(t("env_check.diar_install_fail_title"), err_msg, parent=self)
            return
        if item.action_kind == "download_ytdlp":
            if getattr(self, "_downloading_ytdlp", False):
                return
            local_only_now = self._is_local_only_now()
            if local_only_now:
                msg = t("env_check.ytdlp_dl_local_only")
                try:
                    self._set_header_status(msg, success=False)
                except Exception:
                    if hasattr(self, "header_status_var"):
                        self.header_status_var.set(msg)
                messagebox.showwarning(
                    t("env_check.ytdlp_dl_fail_title"),
                    msg,
                    parent=self,
                )
                return
            if self._is_busy_now() or not _ENV_INSTALL_MUTEX.acquire(blocking=False):
                self._show_busy_warning()
                return
            self._downloading_ytdlp = True
            self._begin_busy_op(indeterminate=True)
            self.header_status_var.set(t("env_check.ytdlp_dl_downloading"))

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
                ok = False
                msg = ""
                try:
                    ok, msg = download_standalone_yt_dlp(
                        target_dir=Path(__file__).resolve().parent / "bin",
                        progress_cb=_progress,
                        local_only=local_only_now,
                    )
                except Exception as exc:
                    ok, msg = False, t("env_check.ytdlp_dl_failed", error=sanitize_env_api_text(exc, 180))
                finally:
                    try:
                        _ENV_INSTALL_MUTEX.release()
                    except RuntimeError:
                        pass

                def _dl_done() -> None:
                    self._downloading_ytdlp = False
                    self._end_busy_op()
                    if not self.winfo_exists():
                        return
                    if ok:
                        _refresh_env_caches_after_install()
                        self._set_header_status(f"✓ {msg}", success=True)
                        if hasattr(self.app, "log"):
                            self.app.log(tr_log(f"[環境健檢] {msg}"))
                        self._start_scan(post_notice=msg, post_notice_success=True)
                    else:
                        safe_msg = sanitize_env_api_text(msg, 300)
                        self.header_status_var.set(safe_msg)
                        if self._is_local_only_now():
                            messagebox.showwarning(
                                t("env_check.ytdlp_dl_fail_title"),
                                safe_msg,
                                parent=self,
                            )
                        elif (
                            item.action_target
                            and str(item.action_target).startswith("https://")
                            and messagebox.askyesno(
                                t("env_check.ytdlp_dl_fail_title"),
                                t("env_check.ytdlp_dl_fail_fallback_msg", error=safe_msg),
                                parent=self,
                            )
                        ):
                            webbrowser.open(item.action_target)

                try:
                    self.after(0, _dl_done)
                except (tk.TclError, RuntimeError):
                    self._downloading_ytdlp = False
                    self._busy_op_count = max(0, int(getattr(self, "_busy_op_count", 0)) - 1)

            try:
                threading.Thread(target=_dl_worker, daemon=True, name="vtp-ytdlp-dl").start()
            except Exception as exc:
                try:
                    _ENV_INSTALL_MUTEX.release()
                except RuntimeError:
                    pass
                self._downloading_ytdlp = False
                self._end_busy_op()
                err_msg = t("env_check.ytdlp_dl_failed", error=sanitize_env_api_text(exc, 180))
                self.header_status_var.set(err_msg)
                messagebox.showwarning(t("env_check.ytdlp_dl_fail_title"), err_msg, parent=self)
            return
        if item.action_kind == "download_streamlink":
            if getattr(self, "_downloading_streamlink", False):
                return
            local_only_now = self._is_local_only_now()
            if local_only_now:
                msg = t("env_check.streamlink_dl_local_only")
                try:
                    self._set_header_status(msg, success=False)
                except Exception:
                    if hasattr(self, "header_status_var"):
                        self.header_status_var.set(msg)
                messagebox.showwarning(
                    t("env_check.streamlink_dl_fail_title"),
                    msg,
                    parent=self,
                )
                return
            if self._is_busy_now() or not _ENV_INSTALL_MUTEX.acquire(blocking=False):
                self._show_busy_warning()
                return
            self._downloading_streamlink = True
            self._begin_busy_op(indeterminate=True)
            self.header_status_var.set(t("env_check.streamlink_dl_fetching_meta"))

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
                ok = False
                msg = ""
                try:
                    ok, msg = download_standalone_streamlink(
                        target_dir=Path(__file__).resolve().parent / "bin" / "streamlink",
                        progress_cb=_sl_progress,
                        local_only=local_only_now,
                    )
                except Exception as exc:
                    ok, msg = False, t("env_check.streamlink_dl_failed", error=sanitize_env_api_text(exc, 180))
                finally:
                    try:
                        _ENV_INSTALL_MUTEX.release()
                    except RuntimeError:
                        pass

                def _sl_done() -> None:
                    self._downloading_streamlink = False
                    self._end_busy_op()
                    if not self.winfo_exists():
                        return
                    if ok:
                        _refresh_env_caches_after_install()
                        self._set_header_status(f"✓ {msg}", success=True)
                        if hasattr(self.app, "log"):
                            self.app.log(tr_log(f"[環境健檢] {msg}"))
                        self._start_scan(post_notice=msg, post_notice_success=True)
                    else:
                        safe_msg = sanitize_env_api_text(msg, 300)
                        self.header_status_var.set(safe_msg)
                        if self._is_local_only_now():
                            messagebox.showwarning(
                                t("env_check.streamlink_dl_fail_title"),
                                safe_msg,
                                parent=self,
                            )
                        elif (
                            item.action_target
                            and str(item.action_target).startswith("https://")
                            and messagebox.askyesno(
                                t("env_check.streamlink_dl_fail_title"),
                                t("env_check.streamlink_dl_fail_fallback_msg", error=safe_msg),
                                parent=self,
                            )
                        ):
                            webbrowser.open(item.action_target)

                try:
                    self.after(0, _sl_done)
                except (tk.TclError, RuntimeError):
                    self._downloading_streamlink = False
                    self._busy_op_count = max(0, int(getattr(self, "_busy_op_count", 0)) - 1)

            try:
                threading.Thread(target=_sl_worker, daemon=True, name="vtp-streamlink-dl").start()
            except Exception as exc:
                try:
                    _ENV_INSTALL_MUTEX.release()
                except RuntimeError:
                    pass
                self._downloading_streamlink = False
                self._end_busy_op()
                err_msg = t("env_check.streamlink_dl_failed", error=sanitize_env_api_text(exc, 180))
                self.header_status_var.set(err_msg)
                messagebox.showwarning(t("env_check.streamlink_dl_fail_title"), err_msg, parent=self)
            return
        if item.action_kind == "open_url" and item.action_target:
            if self._is_local_only_now():
                msg = t("ai.preset_local_only_msg")
                if hasattr(self, "header_status_var"):
                    self.header_status_var.set(msg.splitlines()[0])
                messagebox.showwarning(
                    t("env_check.title"),
                    msg,
                    parent=self,
                )
                return
            if str(item.action_target).startswith("https://"):
                webbrowser.open(item.action_target)
            return
        if item.action_kind.startswith("winget_"):
            if getattr(self, "_installing_winget", False):
                return
            if self._is_local_only_now():
                msg = t("ai.preset_local_only_msg")
                if hasattr(self, "header_status_var"):
                    self.header_status_var.set(msg.splitlines()[0])
                messagebox.showwarning(
                    t("env_check.winget_fail_title"),
                    msg,
                    parent=self,
                )
                return
            comp = _ACTION_KIND_TO_INSTALL_TARGET.get(str(item.action_kind or "").strip(), "")
            pkg_id = _WINGET_WHITELIST_PKG_IDS.get(comp, "")
            if not pkg_id:
                messagebox.showwarning(
                    t("env_check.winget_fail_title"),
                    t("env_check.winget_fail_msg", pkg=sanitize_env_api_text(item.action_target, 64), error="not in whitelist"),
                    parent=self,
                )
                return
            if self._is_busy_now() or _ENV_INSTALL_MUTEX.locked():
                self._show_busy_warning()
                return
            cmd_preview = f"winget install --id {pkg_id} -e --source winget --accept-source-agreements --accept-package-agreements"
            if not messagebox.askyesno(
                t("env_check.winget_confirm_title"),
                t("env_check.winget_confirm_msg", command=cmd_preview),
                parent=self,
            ):
                return
            if self._is_local_only_now():
                msg = t("ai.preset_local_only_msg")
                if hasattr(self, "header_status_var"):
                    self.header_status_var.set(msg.splitlines()[0])
                messagebox.showwarning(t("env_check.winget_fail_title"), msg, parent=self)
                return
            if self._is_busy_now() or not _ENV_INSTALL_MUTEX.acquire(blocking=False):
                self._show_busy_warning()
                return
            self._installing_winget = True
            self._begin_busy_op(indeterminate=True)
            self.header_status_var.set(t("env_check.winget_running", pkg=pkg_id))

            def _run_winget() -> None:
                ok = False
                err_line = ""
                try:
                    ok, res_msg = _run_winget_whitelist_install(comp, timeout_sec=600.0)
                    if not ok:
                        err_line = sanitize_env_api_text(res_msg, 180)
                except Exception as exc:
                    err_line = sanitize_env_api_text(exc, 180)
                finally:
                    try:
                        _ENV_INSTALL_MUTEX.release()
                    except RuntimeError:
                        pass

                def _finish() -> None:
                    self._installing_winget = False
                    self._end_busy_op()
                    if not self.winfo_exists():
                        return
                    if ok:
                        _refresh_env_caches_after_install()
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
                    self._busy_op_count = max(0, int(getattr(self, "_busy_op_count", 0)) - 1)

            try:
                threading.Thread(target=_run_winget, daemon=True, name="vtp-winget").start()
            except Exception as exc:
                try:
                    _ENV_INSTALL_MUTEX.release()
                except RuntimeError:
                    pass
                self._installing_winget = False
                self._end_busy_op()
                messagebox.showwarning(
                    t("env_check.winget_fail_title"),
                    t("env_check.winget_fail_msg", pkg=pkg_id, error=sanitize_env_api_text(exc, 180)),
                    parent=self,
                )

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
                t("env_check.copy_fail_msg", error=sanitize_env_api_text(exc, 180)),
                parent=self,
            )

    def _check_update(self) -> None:
        if getattr(self, "_checking_update", False):
            return
        local_only_now = self._is_local_only_now()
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
            res: Any = None
            unexpected_err = ""
            try:
                res = check_github_update(current_version=APP_VERSION, local_only=local_only_now)
            except Exception as exc:
                unexpected_err = sanitize_env_api_text(exc, 180) or "unknown"

            def _done() -> None:
                self._checking_update = False
                if not self.winfo_exists():
                    return
                self.update_btn.configure(state="normal")
                if self._report is not None:
                    self._render_report(self._report)
                if unexpected_err or res is None:
                    messagebox.showwarning(
                        t("env_check.update_title"),
                        t("env_check.update_error_msg", error=unexpected_err or "unknown"),
                        parent=self,
                    )
                    return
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
                    safe_err = sanitize_env_api_text(res.error or "unknown", 180) or "unknown"
                    messagebox.showwarning(
                        t("env_check.update_title"),
                        t("env_check.update_error_msg", error=safe_err),
                        parent=self,
                    )

            try:
                self.after(0, _done)
            except (tk.TclError, RuntimeError):
                self._checking_update = False

        try:
            threading.Thread(target=_worker, daemon=True, name="vtp-update-check").start()
        except Exception as exc:
            self._checking_update = False
            try:
                if self.winfo_exists():
                    self.update_btn.configure(state="normal")
            except Exception:
                pass
            messagebox.showwarning(
                t("env_check.update_title"),
                t("env_check.update_error_msg", error=sanitize_env_api_text(exc, 180)),
                parent=self,
            )
