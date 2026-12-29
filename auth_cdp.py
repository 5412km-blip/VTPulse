"""
auth_cdp.py - Chrome / Edge 專屬登入視窗與官方 CDP Cookie 讀取模組（純標準庫 RFC 6455 WebSocket）。
"""

from __future__ import annotations

import atexit as _atexit
import base64
import contextlib
import hashlib
import hmac
import json
import math
import os
import re
import shutil
import socket
import stat
import struct
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterator, List, Mapping, Optional, Tuple, Union

from i18n import tr_log

CDP_CHROME_DEBUG_PORT = 19222
CDP_EDGE_DEBUG_PORT = 19223
CDP_DEBUG_PORT = CDP_CHROME_DEBUG_PORT  # 向後相容別名（Chrome 預設埠）

_CDP_ALLOWED_HOSTS = frozenset({"127.0.0.1"})
_CDP_MAX_HANDSHAKE_BYTES = 64 * 1024
_CDP_MAX_HTTP_JSON_BYTES = 2 * 1024 * 1024
_CDP_MAX_FRAME_BYTES = 32 * 1024 * 1024
_CDP_MAX_EVENT_FRAMES = 512
_CDP_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_WIN_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
_MAX_COOKIE_EXPIRES_TS = 253402300799  # 9999-12-31T23:59:59Z

_CDP_COOKIE_DOMAINS = (
    "youtube.com", "google.com", "bilibili.com", "twitch.tv",
    "facebook.com", "fb.com", "x.com", "twitter.com",
    "instagram.com", "threads.net", "threads.com",
    "weibo.com", "weibo.cn", "douyin.com", "tiktok.com",
)
_CDP_COOKIE_CACHE_TTL = 300.0
_STALE_COOKIE_CLEANUP_INTERVAL_SEC = 300.0
_STALE_COOKIE_MAX_AGE_SEC = 3600.0

_CDP_FETCH_LOCK = threading.Lock()
_TEMP_COOKIE_LOCK = threading.Lock()
_TEMP_PROFILE_LOCK = threading.Lock()
_STALE_CLEANUP_LOCK = threading.Lock()
_LAST_STALE_CLEANUP_MONO = 0.0

_CDP_COOKIE_CACHE: dict[str, tuple[float, str, dict[str, bool], str]] = {}
_ACTIVE_TEMP_COOKIE_FILES: set[Path] = set()
_ACTIVE_TEMP_PROFILE_DIRS: set[Path] = set()

_SENSITIVE_ENV_EXACT = frozenset({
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
_SENSITIVE_ENV_PREFIXES = (
    "VTPULSE_",
    "CLIPPER_",
    "AUTH_",
)
_SENSITIVE_ENV_SUBSTRINGS = (
    "API_KEY",
    "APIKEY",
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "CREDENTIAL",
    "COOKIE",
    "PRIVATE_KEY",
    "OAUTH",
)

_QUOTED_WIN_PATH_RE = re.compile(r"(['\"])[A-Za-z]:[\\/][^'\"\r\n<>|]+\1")
_WIN_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]"
    r"(?:(?:[^:\\/\r\n\"'<>|;,()\[\]]|\([^\\/\r\n\"'<>|;,()]+\)|\[[^\\/\r\n\"'<>|;,\[\]]+\])+[\\/])*"
    r"[^\s:\\/\"'<>|;,)\]]+"
    r"(?:[ \t]+[^\s:\\/\"'<>|;,)\]]+\.[A-Za-z0-9]{1,8})*[\\/]?"
)
_UNC_PATH_RE = re.compile(
    r"\\\\[^\s\\/'\"<>|;,)\]]+"
    r"(?:[\\/](?:(?:[^:\\/\r\n\"'<>|;,()\[\]]|\([^\\/\r\n\"'<>|;,()]+\)|\[[^\\/\r\n\"'<>|;,\[\]]+\])+[\\/])*"
    r"[^\s:\\/\"'<>|;,)\]]+(?:[ \t]+[^\s:\\/\"'<>|;,)\]]+\.[A-Za-z0-9]{1,8})*[\\/]?)?"
)
_UNIX_HOME_RE = re.compile(
    r"(?i)/(?:Users|home)/(?:[^:/\r\n\"'<>|;,()\[\]]+/)*[^\s:/\"'<>|;,)\]]+[\\/]?"
)
_CDP_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{12,}\b"), "<REDACTED_KEY>"),
    (re.compile(r"\bsk-(?:proj-|ant-)?[0-9A-Za-z\-_]{10,}\b"), "<REDACTED_KEY>"),
    (re.compile(r"\bhf_[0-9A-Za-z]{10,}\b"), "<REDACTED_KEY>"),
    (re.compile(r"\b(?:gh[pousr]_[0-9A-Za-z]{16,}|github_pat_[0-9A-Za-z_]{16,})\b"), "<REDACTED_KEY>"),
    (re.compile(r"(?i)(Bearer\s+)[^\s\"'<>|;,}\]]+"), r"\1<REDACTED>"),
    (re.compile(r"(?i)(\b(?:Set-)?Cookie\s*[:=]\s*)([^\r\n\"'<>|}\]]+)"), r"\1<REDACTED>"),
    (re.compile(r"(?i)(\b(?:Proxy-)?Authorization\s*[:=]\s*)(?:(?:Basic|Bearer|Token|Digest)\s+)?[^\s,\"'<>|}\]]+"), r"\1<REDACTED>"),
    (re.compile(r"(?i)(\bX-Clipper-Token['\":\s=]+)[^\s\"'<>|;,}\]]+"), r"\1<REDACTED>"),
    (re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*://)([^:@/\s\"'<>]+):([^@/\s\"'<>]+)@"), r"\1<REDACTED>@"),
    (
        re.compile(
            r"(?i)([?&](?:access_token|refresh_token|id_token|token|api_key|apikey|key|secret|password|passwd|auth|sig|signature|session|cookie)=)[^&\s\"'<>]+"
        ),
        r"\1<REDACTED>",
    ),
    (
        re.compile(
            r"""(?i)(["']?\b(?:[A-Za-z0-9_]*_)?(?:api_key|apikey|token|secret|password|passwd|cookie|sessdata|sapisid|auth-token)\b["']?\s*[=:]\s*)(["']?)([^\s&'",;}\]]+)\2"""
        ),
        r"\1\2<REDACTED>\2",
    ),
)


def sanitize_cdp_log_text(value: Any, max_len: int = 300) -> str:
    """去敏感化 CDP 日誌與錯誤訊息：移除控制字元，遮罩金鑰／Token／Cookie／URL 帳密與本機路徑。"""
    if value is None:
        return ""
    raw = str(value)
    if not raw:
        return ""
    out_chars: List[str] = []
    limit = max(max_len * 4, 1024)
    for ch in raw[:limit]:
        code = ord(ch)
        if ch in ("\r", "\n", "\t"):
            out_chars.append(" ")
        elif code < 32 or 0x7F <= code <= 0x9F:
            continue
        else:
            out_chars.append(ch)
    s = re.sub(r"\s+", " ", "".join(out_chars)).strip()
    if not s:
        return ""
    for pat, repl in _CDP_SECRET_PATTERNS:
        s = pat.sub(repl, s)
    s = _QUOTED_WIN_PATH_RE.sub(lambda m: f"{m.group(1)}<LOCAL_PATH>{m.group(1)}", s)
    s = _WIN_PATH_RE.sub("<LOCAL_PATH>", s)
    s = _UNC_PATH_RE.sub("<LOCAL_PATH>", s)
    s = _UNIX_HOME_RE.sub("<LOCAL_PATH>", s)
    return s.strip()[:max_len]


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


def _tighten_cookie_file_acl(path: Path) -> None:
    """收緊暫存 Cookie 檔案權限（延遲匯入 local_bridge 收緊 Windows DACL，非 Windows 設 0600）。"""
    try:
        from local_bridge import _tighten_file_acl_best_effort

        _tighten_file_acl_best_effort(path)
        return
    except Exception:
        pass
    if os.name != "nt":
        try:
            os.chmod(str(path), 0o600)
        except OSError:
            pass


def _secure_remove_temp_cookie_file(
    path: Path,
    *,
    retries: int = 4,
    base_delay: float = 0.04,
) -> bool:
    """安全刪除暫存 Cookie 檔：拒絕符號連結／重解析點、短退避重試，若仍鎖檔則 best-effort 截斷清空。"""
    p = Path(path)
    with _TEMP_COOKIE_LOCK:
        _ACTIVE_TEMP_COOKIE_FILES.discard(p)

    if _is_symlink_or_reparse_point(p):
        return False

    for attempt in range(max(1, int(retries))):
        try:
            st = os.lstat(str(p))
        except FileNotFoundError:
            return True
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode):
            return False
        attrs = getattr(st, "st_file_attributes", 0)
        if attrs and (attrs & _WIN_FILE_ATTRIBUTE_REPARSE_POINT):
            return False
        if not stat.S_ISREG(st.st_mode):
            return False
        try:
            p.unlink()
            return True
        except FileNotFoundError:
            return True
        except OSError:
            if attempt + 1 < retries:
                time.sleep(base_delay * (attempt + 1))

    # 檔案仍被鎖定無法立即刪除時，best-effort 截斷清空避免殘留明文 Cookie
    try:
        if not _is_symlink_or_reparse_point(p):
            st = os.lstat(str(p))
            if stat.S_ISREG(st.st_mode):
                with open(p, "wb") as fh:
                    fh.truncate(0)
                    fh.flush()
    except OSError:
        pass
    return False


def _cleanup_stale_temp_cookie_files(
    *,
    max_age_sec: float = _STALE_COOKIE_MAX_AGE_SEC,
    force: bool = False,
    temp_dir: Optional[Path] = None,
) -> int:
    """清理系統暫存目錄中超過指定時間的舊殘留 vtclip_ck_*.txt 檔案（略過使用中與符號連結）。"""
    global _LAST_STALE_CLEANUP_MONO
    now_mono = time.monotonic()
    if not force:
        with _STALE_CLEANUP_LOCK:
            if (now_mono - _LAST_STALE_CLEANUP_MONO) < _STALE_COOKIE_CLEANUP_INTERVAL_SEC:
                return 0
            _LAST_STALE_CLEANUP_MONO = now_mono

    base = Path(temp_dir) if temp_dir is not None else Path(tempfile.gettempdir())
    if _is_symlink_or_reparse_point(base) or not base.is_dir():
        return 0

    with _TEMP_COOKIE_LOCK:
        active_snapshot = set(_ACTIVE_TEMP_COOKIE_FILES)

    now_wall = time.time()
    removed = 0
    try:
        for cand in base.glob("vtclip_ck_*.txt"):
            if cand in active_snapshot:
                continue
            if _is_symlink_or_reparse_point(cand):
                continue
            try:
                st = os.lstat(str(cand))
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if (now_wall - st.st_mtime) < max_age_sec:
                continue
            if _secure_remove_temp_cookie_file(cand, retries=2, base_delay=0.02):
                removed += 1
    except OSError:
        pass
    return removed


def _cleanup_active_temp_cookies() -> None:
    with _TEMP_COOKIE_LOCK:
        targets = list(_ACTIVE_TEMP_COOKIE_FILES)
        _ACTIVE_TEMP_COOKIE_FILES.clear()
    for p in targets:
        try:
            _secure_remove_temp_cookie_file(p, retries=2, base_delay=0.02)
        except Exception:
            pass


def register_temp_profile_dir(profile_dir: Path) -> None:
    """註冊無頭瀏覽器暫存設定檔目錄以供程式結束時 atexit 兜底清理。"""
    p = Path(profile_dir)
    with _TEMP_PROFILE_LOCK:
        _ACTIVE_TEMP_PROFILE_DIRS.add(p)


def cleanup_temp_profile_dir(
    profile_dir: Path,
    *,
    retries: int = 5,
    base_delay: float = 0.08,
) -> bool:
    """安全移除無頭瀏覽器暫存設定檔目錄（拒符號連結／重解析點並含短退避重試）。"""
    p = Path(profile_dir)
    with _TEMP_PROFILE_LOCK:
        _ACTIVE_TEMP_PROFILE_DIRS.discard(p)

    if _is_symlink_or_reparse_point(p):
        return False

    for attempt in range(max(1, int(retries))):
        try:
            if not p.exists():
                return True
        except OSError:
            return False
        if _is_symlink_or_reparse_point(p):
            return False
        try:
            shutil.rmtree(p)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            if attempt + 1 < retries:
                time.sleep(base_delay * (attempt + 1))

    try:
        shutil.rmtree(p, ignore_errors=True)
        return not p.exists()
    except OSError:
        return False


def _cleanup_active_temp_profiles() -> None:
    with _TEMP_PROFILE_LOCK:
        targets = list(_ACTIVE_TEMP_PROFILE_DIRS)
        _ACTIVE_TEMP_PROFILE_DIRS.clear()
    for p in targets:
        try:
            cleanup_temp_profile_dir(p, retries=2, base_delay=0.03)
        except Exception:
            pass


_atexit.register(_cleanup_active_temp_cookies)
_atexit.register(_cleanup_active_temp_profiles)


def build_sanitized_browser_env(base_env: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """組建瀏覽器子行程環境變數：剝離 API Key、Token、Secret、Password、VTPULSE_* 與 CLIPPER_* 等機密鍵。"""
    src = os.environ if base_env is None else base_env
    clean: dict[str, str] = {}
    for k, v in src.items():
        if not isinstance(k, str) or not isinstance(v, str):
            continue
        ku = k.upper()
        if ku in _SENSITIVE_ENV_EXACT:
            continue
        if any(ku.startswith(pref) for pref in _SENSITIVE_ENV_PREFIXES):
            continue
        if ku.endswith("_AUTH"):
            continue
        if any(sub in ku for sub in _SENSITIVE_ENV_SUBSTRINGS):
            continue
        clean[k] = v
    return clean


def _get_system_taskkill_exe() -> Optional[Path]:
    """取得 Windows System32\\taskkill.exe 絕對路徑（不受 PATH／WINDIR 劫持並拒絕符號連結）。"""
    if os.name != "nt":
        return None
    win_dir: Optional[Path] = None
    try:
        from local_bridge import _get_system_windows_dir

        win_dir = _get_system_windows_dir()
    except Exception:
        win_dir = None
    if win_dir is None:
        win_dir = Path(r"C:\Windows")
    cand = win_dir / "System32" / "taskkill.exe"
    try:
        if cand.is_absolute() and not _is_symlink_or_reparse_point(cand) and cand.is_file():
            return cand
    except OSError:
        return None
    return None


def get_cdp_debug_port(prefer: str = "chrome") -> int:
    """依目標瀏覽器回傳分離的預設 CDP 本機偵錯埠（Chrome 19222、Edge 19223）。"""
    return CDP_EDGE_DEBUG_PORT if "edge" in str(prefer or "").lower() else CDP_CHROME_DEBUG_PORT


def is_expected_cdp_browser(ver: Any, expected_label: str) -> bool:
    """驗證 /json/version 回傳之 Browser 欄位與預期瀏覽器（Chrome / Edge）身分相符。"""
    if not isinstance(ver, Mapping):
        return False
    browser_str = str(ver.get("Browser") or "").strip().lower()
    if not browser_str:
        return False
    is_edge_browser = ("edg/" in browser_str) or ("edge/" in browser_str)
    if "edge" in str(expected_label or "").lower():
        return is_edge_browser
    return (("chrome/" in browser_str) or ("chromium/" in browser_str)) and not is_edge_browser


def get_cdp_profile_dir(prefer: str = "chrome") -> Path:
    """回傳專屬瀏覽器隔離設定檔目錄（存於使用者本機 LocalAppData，拒絕符號連結與 NTFS 重解析點）。"""
    raw_local = str(os.environ.get("LOCALAPPDATA") or "").strip()
    root_base = Path(raw_local) if (raw_local and Path(raw_local).is_absolute()) else Path(tempfile.gettempdir())
    base = root_base / "vtuber_clipper"
    sub = "edge_profile" if "edge" in str(prefer or "").lower() else "chrome_profile"
    p = base / sub

    for target in (base, p):
        if _is_symlink_or_reparse_point(target):
            raise RuntimeError("Refusing to use symlink or reparse point as browser profile directory")

    p.mkdir(parents=True, exist_ok=True)

    for target in (base, p):
        if _is_symlink_or_reparse_point(target):
            raise RuntimeError("Refusing to use symlink or reparse point as browser profile directory")
    if not p.is_dir():
        raise RuntimeError("Browser profile path is not a valid directory")
    return p


def _nonempty_abs_env_dir(var_name: str) -> Optional[Path]:
    raw = str(os.environ.get(var_name) or "").strip()
    if not raw:
        return None
    p = Path(raw)
    if not p.is_absolute():
        return None
    return p


def _is_safe_executable_file(path: Path) -> bool:
    """驗證瀏覽器執行檔為絕對路徑一般檔案、Windows 下必為 .exe，且非符號連結或 NTFS 重解析點。"""
    p = Path(path)
    if not p.is_absolute():
        return False
    if os.name == "nt" and p.suffix.lower() != ".exe":
        return False
    if _is_symlink_or_reparse_point(p):
        return False
    try:
        st = os.lstat(str(p))
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    return True


def _query_winreg_app_path(exe_name: str) -> Optional[Path]:
    """唯讀查詢 Windows 登錄檔 App Paths（使用 winreg.KEY_READ，不寫入登錄檔）。"""
    if os.name != "nt":
        return None
    try:
        import winreg  # type: ignore
    except Exception:
        return None
    subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, subkey, 0, winreg.KEY_READ) as key:
                val, _ = winreg.QueryValueEx(key, "")
                if isinstance(val, str):
                    raw = val.strip().strip('"')
                    if raw:
                        cand = Path(raw)
                        if _is_safe_executable_file(cand):
                            return cand
        except OSError:
            continue
    return None


def _find_exe_in_safe_path(exe_names: Tuple[str, ...]) -> Optional[Path]:
    """在 PATH 中安全搜尋執行檔：排除空項目、`.`、相對路徑與目前工作目錄（CWD），Windows 僅接受 .exe。"""
    raw_path = str(os.environ.get("PATH") or "")
    if not raw_path:
        return None
    try:
        cwd_norm = os.path.normcase(str(Path.cwd().resolve()))
    except OSError:
        cwd_norm = ""

    for raw_entry in raw_path.split(os.pathsep):
        entry = raw_entry.strip().strip('"')
        if not entry or entry in (".", "./", ".\\"):
            continue
        dir_path = Path(entry)
        if not dir_path.is_absolute():
            continue
        if _is_symlink_or_reparse_point(dir_path):
            continue
        try:
            if cwd_norm and os.path.normcase(str(dir_path.resolve())) == cwd_norm:
                continue
        except OSError:
            continue
        for name in exe_names:
            if os.name == "nt" and not name.lower().endswith(".exe"):
                continue
            cand = dir_path / name
            if _is_safe_executable_file(cand):
                return cand
    return None


def find_chromium_executable(prefer: str = "chrome") -> Optional[tuple[str, str]]:
    """尋找本機已安裝的 Chrome 或 Edge 執行檔（固定系統路徑優先、唯讀 App Paths 次之、安全 PATH 備援）。"""
    pf = _nonempty_abs_env_dir("PROGRAMFILES")
    pf86 = _nonempty_abs_env_dir("PROGRAMFILES(X86)")
    local_app = _nonempty_abs_env_dir("LOCALAPPDATA")

    chrome_fixed: List[Path] = []
    edge_fixed: List[Path] = []
    for base in (pf, pf86, local_app):
        if base is not None:
            chrome_fixed.append(base / "Google" / "Chrome" / "Application" / "chrome.exe")
    for base in (pf86, pf, local_app):
        if base is not None:
            edge_fixed.append(base / "Microsoft" / "Edge" / "Application" / "msedge.exe")

    chrome_spec = ("Chrome", chrome_fixed, "chrome.exe", ("chrome.exe",) if os.name == "nt" else ("google-chrome", "chrome"))
    edge_spec = ("Edge", edge_fixed, "msedge.exe", ("msedge.exe",) if os.name == "nt" else ("microsoft-edge", "msedge"))
    order = [edge_spec, chrome_spec] if "edge" in str(prefer or "").lower() else [chrome_spec, edge_spec]

    for label, fixed_cands, reg_name, path_names in order:
        for cand in fixed_cands:
            if _is_safe_executable_file(cand):
                return label, str(cand)
        reg_cand = _query_winreg_app_path(reg_name)
        if reg_cand is not None:
            return label, str(reg_cand)
        path_cand = _find_exe_in_safe_path(path_names)
        if path_cand is not None:
            return label, str(path_cand)
    return None


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """停用全部 HTTP 3xx 重導向（攔截前關閉原始回應串流避免 Socket 洩漏）。"""

    def _block_redirect(self, req: Any, fp: Any, code: int, msg: str, headers: Any) -> Any:
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass
        raise urllib.error.HTTPError(
            getattr(req, "full_url", ""),
            code,
            f"HTTP {code} redirect blocked for CDP endpoint",
            headers,
            None,
        )

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        return self._block_redirect(req, fp, code, msg, headers)

    def http_error_302(self, req: Any, fp: Any, code: int, msg: str, headers: Any) -> Any:
        return self._block_redirect(req, fp, code, msg, headers)

    http_error_301 = http_error_302
    http_error_303 = http_error_302
    http_error_307 = http_error_302
    http_error_308 = http_error_302


_NO_PROXY_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    _NoRedirectHandler(),
)


def _validate_positive_timeout(timeout: Any, *, max_val: float = 120.0) -> float:
    if isinstance(timeout, bool) or timeout is None:
        raise ValueError("CDP timeout must be a finite positive number")
    try:
        val = float(timeout)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("CDP timeout must be a finite positive number") from exc
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError("CDP timeout must be a finite positive number")
    return min(val, max_val)


def _validate_port_number(port: Any) -> int:
    if isinstance(port, bool) or port is None:
        raise ValueError("Invalid CDP port")
    try:
        p = int(port)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Invalid CDP port") from exc
    if not (1 <= p <= 65535):
        raise ValueError("Invalid CDP port")
    return p


def _validate_cdp_http_url(url: Any, expected_port: Optional[int] = None) -> tuple[str, int]:
    if not isinstance(url, str) or not url:
        raise ValueError("CDP HTTP URL must be a non-empty string")
    if any(ord(ch) <= 32 or ord(ch) >= 127 for ch in url):
        raise ValueError("CDP HTTP URL contains invalid characters")
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme or "").lower() != "http":
        raise ValueError("CDP HTTP URL must use http scheme")
    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        raise ValueError("CDP HTTP URL must not contain userinfo")
    if "%" in (parsed.netloc or "") or "[" in (parsed.netloc or "") or "]" in (parsed.netloc or ""):
        raise ValueError("CDP HTTP URL host must be 127.0.0.1")
    host = (parsed.hostname or "").strip().lower()
    if host not in _CDP_ALLOWED_HOSTS:
        raise ValueError("CDP HTTP URL host must be 127.0.0.1")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid CDP HTTP port") from exc
    if port is None or not (1 <= port <= 65535):
        raise ValueError("CDP HTTP URL requires an explicit valid port")
    if expected_port is not None and port != _validate_port_number(expected_port):
        raise ValueError("CDP HTTP URL port mismatch")
    path = parsed.path or "/"
    if not path.startswith("/"):
        raise ValueError("CDP HTTP URL path must start with '/'")
    return url, int(port)


def _validate_cdp_ws_url(ws_url: Any, expected_port: Optional[int] = None) -> tuple[str, int, str]:
    if not isinstance(ws_url, str) or not ws_url:
        raise ValueError(tr_log("不安全的 CDP WebSocket 協定：(空)"))
    if any(ord(ch) <= 32 or ord(ch) >= 127 for ch in ws_url):
        raise ValueError("CDP WebSocket URL contains control, whitespace, or non-ASCII characters")
    parsed = urllib.parse.urlsplit(ws_url)
    if (parsed.scheme or "").lower() != "ws":
        raise ValueError(tr_log(f"不安全的 CDP WebSocket 協定：{parsed.scheme or '(空)'}"))
    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        raise ValueError("CDP WebSocket URL must not contain userinfo")
    if "%" in (parsed.netloc or "") or "[" in (parsed.netloc or "") or "]" in (parsed.netloc or ""):
        raise ValueError(tr_log(f"已攔截非本機 CDP WebSocket 主機：{parsed.hostname or '(空)'}"))
    host = (parsed.hostname or "").strip().lower()
    if host not in _CDP_ALLOWED_HOSTS:
        raise ValueError(tr_log(f"已攔截非本機 CDP WebSocket 主機：{host or '(空)'}"))
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid CDP WebSocket port") from exc
    if port is None or not (1 <= port <= 65535):
        raise ValueError("CDP WebSocket URL requires an explicit valid port")
    if expected_port is not None and port != _validate_port_number(expected_port):
        raise ValueError("CDP WebSocket URL port mismatch")
    path = parsed.path or "/"
    if not path.startswith("/"):
        raise ValueError("CDP WebSocket path must start with '/'")
    if parsed.query:
        path = f"{path}?{parsed.query}"
    if any(ord(ch) <= 32 or ord(ch) >= 127 for ch in path):
        raise ValueError("CDP WebSocket path contains invalid characters")
    return host, int(port), path


def _http_get_json(url: str, timeout: float = 2.0, expected_port: Optional[int] = None) -> Any:
    safe_url, _port = _validate_cdp_http_url(url, expected_port=expected_port)
    eff_timeout = _validate_positive_timeout(timeout)
    req = urllib.request.Request(safe_url, headers={"Accept": "application/json"})
    with _NO_PROXY_OPENER.open(req, timeout=eff_timeout) as resp:
        status = getattr(resp, "status", None)
        if status is None and hasattr(resp, "getcode"):
            status = resp.getcode()
        if status is not None and int(status) != 200:
            raise RuntimeError(f"CDP HTTP endpoint returned unexpected status {status}")
        raw = resp.read(_CDP_MAX_HTTP_JSON_BYTES + 1)
        if len(raw) > _CDP_MAX_HTTP_JSON_BYTES:
            raise RuntimeError("CDP HTTP JSON response exceeds size limit")
        try:
            return json.loads(raw.decode("utf-8", errors="replace"))
        except (ValueError, RecursionError) as exc:
            raise RuntimeError(f"Invalid CDP JSON response: {sanitize_cdp_log_text(exc, max_len=120)}") from exc


def _cdp_ws_call(
    ws_url: str,
    method: str,
    params: Optional[dict[str, Any]] = None,
    timeout: float = 10.0,
    expected_port: Optional[int] = None,
) -> dict[str, Any]:
    """純標準庫 RFC 6455 WebSocket 客戶端，向 Chrome/Edge DevTools Protocol 發送單次 RPC 請求"""
    host, port, path = _validate_cdp_ws_url(ws_url, expected_port=expected_port)
    eff_timeout = _validate_positive_timeout(timeout)
    deadline = time.monotonic() + eff_timeout

    def _remaining() -> float:
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            raise TimeoutError("CDP WebSocket operation timed out")
        return rem

    ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
    expected_accept = base64.b64encode(
        hashlib.sha1((ws_key + _CDP_WS_GUID).encode("ascii")).digest()
    ).decode("ascii")
    host_header = f"{host}:{port}"
    handshake = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host_header}\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {ws_key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n\r\n"
    ).encode("ascii")

    sock = socket.create_connection((host, port), timeout=_remaining())
    try:
        sock.settimeout(_remaining())
        sock.sendall(handshake)

        # 讀取 HTTP 101 回應標頭（含大小上限與總 deadline）
        buf = b""
        while b"\r\n\r\n" not in buf:
            sock.settimeout(_remaining())
            chunk = sock.recv(4096)
            if not chunk:
                raise RuntimeError(tr_log("CDP WebSocket 握手意外中斷"))
            buf += chunk
            if len(buf) > _CDP_MAX_HANDSHAKE_BYTES:
                raise RuntimeError(tr_log("CDP WebSocket 握手標頭超過安全上限"))
        header_part, leftover = buf.split(b"\r\n\r\n", 1)
        header_lines = header_part.decode("iso-8859-1", errors="replace").split("\r\n")
        status_line = header_lines[0] if header_lines else ""
        status_parts = status_line.split(" ", 2)
        if len(status_parts) < 2 or not status_parts[0].upper().startswith("HTTP/1.") or status_parts[1] != "101":
            safe_code = sanitize_cdp_log_text(status_parts[1] if len(status_parts) >= 2 else "invalid", max_len=24)
            raise RuntimeError(tr_log(f"CDP WebSocket 握手失敗：HTTP {safe_code}"))

        resp_headers: dict[str, str] = {}
        for line in header_lines[1:]:
            if ":" in line:
                hk, hv = line.split(":", 1)
                lk = hk.strip().lower()
                if lk in resp_headers:
                    resp_headers[lk] = f"{resp_headers[lk]}, {hv.strip()}"
                else:
                    resp_headers[lk] = hv.strip()

        upgrade_val = resp_headers.get("upgrade", "").strip().lower()
        conn_tokens = {tok.strip().lower() for tok in resp_headers.get("connection", "").split(",") if tok.strip()}
        accept_val = resp_headers.get("sec-websocket-accept", "").strip()
        if (
            upgrade_val != "websocket"
            or "upgrade" not in conn_tokens
            or not accept_val
            or not hmac.compare_digest(accept_val, expected_accept)
        ):
            raise RuntimeError(tr_log("CDP WebSocket 握手失敗：RFC 6455 驗證未通過"))

        # 送出 client-to-server masked text frame
        payload = json.dumps({"id": 1, "method": method, "params": params or {}}).encode("utf-8")
        mask = os.urandom(4)
        frame = bytearray([0x81])
        n = len(payload)
        if n < 126:
            frame.append(0x80 | n)
        elif n < 65536:
            frame.append(0x80 | 126)
            frame.extend(struct.pack("!H", n))
        else:
            frame.append(0x80 | 127)
            frame.extend(struct.pack("!Q", n))
        frame.extend(mask)
        frame.extend(bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))
        sock.settimeout(_remaining())
        sock.sendall(frame)

        # 讀取回應（支援分片、安全幀長上限、事件幀次數上限與總 deadline）
        rx = bytearray(leftover)

        def _recv_exact(cnt: int) -> bytes:
            while len(rx) < cnt:
                sock.settimeout(_remaining())
                c = sock.recv(65536)
                if not c:
                    raise RuntimeError(tr_log("CDP WebSocket 讀取中斷"))
                rx.extend(c)
            out = bytes(rx[:cnt])
            del rx[:cnt]
            return out

        msg_chunks: List[bytes] = []
        msg_total_bytes = 0
        frames_seen = 0
        while True:
            _remaining()
            frames_seen += 1
            if frames_seen > _CDP_MAX_EVENT_FRAMES:
                raise RuntimeError("CDP WebSocket exceeded maximum frame count")
            b1, b2 = _recv_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            plen = b2 & 0x7F
            if plen == 126:
                plen = struct.unpack("!H", _recv_exact(2))[0]
            elif plen == 127:
                plen = struct.unpack("!Q", _recv_exact(8))[0]
            if plen > _CDP_MAX_FRAME_BYTES:
                raise RuntimeError(tr_log(f"CDP WebSocket 幀長度超過安全上限（{plen} bytes）"))
            rmask = _recv_exact(4) if masked else b""
            data = _recv_exact(plen)
            if masked:
                data = bytes(b ^ rmask[i % 4] for i, b in enumerate(data))
            if opcode == 0x8:  # Close
                break
            if opcode in (0x9, 0xA):  # Ping/Pong
                continue
            msg_total_bytes += len(data)
            if msg_total_bytes > _CDP_MAX_FRAME_BYTES:
                raise RuntimeError(tr_log("CDP WebSocket 訊息總長度超過安全上限"))
            msg_chunks.append(data)
            if fin:
                full_text = b"".join(msg_chunks).decode("utf-8", errors="replace")
                msg_chunks.clear()
                msg_total_bytes = 0
                try:
                    obj = json.loads(full_text)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(obj, dict):
                    continue
                resp_id = obj.get("id")
                if not isinstance(resp_id, bool) and resp_id == 1:
                    if "error" in obj and obj["error"] is not None:
                        safe_err = sanitize_cdp_log_text(obj["error"], max_len=200)
                        raise RuntimeError(tr_log(f"CDP 錯誤：{safe_err}"))
                    res_obj = obj.get("result")
                    return res_obj if isinstance(res_obj, dict) else {}
        raise RuntimeError(tr_log("未收到 CDP 回應結果"))
    finally:
        try:
            sock.close()
        except Exception:
            pass


def _domain_matches(low_domain: str, target_domain: str) -> bool:
    return low_domain == target_domain or low_domain.endswith("." + target_domain)


def _has_forbidden_netscape_chars(value: str) -> bool:
    return any(ch in value for ch in ("\r", "\n", "\t", "\x00"))


def _cookies_to_netscape(cookies: List[dict[str, Any]]) -> tuple[str, dict[str, bool]]:
    """將 CDP Cookie 陣列篩選白名單網域並轉為 Netscape cookies.txt 字串，同時回報三平台登入狀態"""
    now_ts = time.time()
    lines = ["# Netscape HTTP Cookie File"]
    yt_ok = False
    bili_ok = False
    tw_ok = False

    if not isinstance(cookies, (list, tuple)):
        return "\n".join(lines) + "\n", {"youtube": False, "bilibili": False, "twitch": False}

    for c in cookies:
        if not isinstance(c, dict):
            continue
        raw_domain = c.get("domain")
        raw_name = c.get("name")
        if not isinstance(raw_domain, str) or not isinstance(raw_name, str):
            continue
        raw_val = c.get("value", "")
        raw_path = c.get("path", "/")
        value = "" if raw_val is None else (raw_val if isinstance(raw_val, str) else str(raw_val))
        path = "/" if (raw_path is None or raw_path == "") else (raw_path if isinstance(raw_path, str) else str(raw_path))

        if (
            _has_forbidden_netscape_chars(raw_domain)
            or _has_forbidden_netscape_chars(raw_name)
            or _has_forbidden_netscape_chars(value)
            or _has_forbidden_netscape_chars(path)
        ):
            continue

        domain = raw_domain.strip()
        name = raw_name.strip()
        if not domain or not name or any(ch.isspace() for ch in domain):
            continue
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in (domain + name + path)):
            continue

        low_d = domain.lower().lstrip(".")
        if not any(_domain_matches(low_d, d) for d in _CDP_COOKIE_DOMAINS):
            continue

        expires = c.get("expires", -1)
        exp_int = 0
        if not isinstance(expires, bool) and isinstance(expires, (int, float)):
            try:
                exp_f = float(expires)
            except OverflowError:
                exp_f = 0.0
            if math.isfinite(exp_f) and exp_f > 0.0:
                exp_int = min(int(exp_f), _MAX_COOKIE_EXPIRES_TS)
        if exp_int > 0 and exp_int < now_ts:
            continue

        if _domain_matches(low_d, "youtube.com") and name in ("SAPISID", "__Secure-3PAPISID", "SID"):
            yt_ok = True
        elif _domain_matches(low_d, "bilibili.com") and name == "SESSDATA":
            bili_ok = True
        elif _domain_matches(low_d, "twitch.tv") and name == "auth-token":
            tw_ok = True

        include_sub = "TRUE" if domain.startswith(".") else "FALSE"
        secure = "TRUE" if bool(c.get("secure")) else "FALSE"
        lines.append(f"{domain}\t{include_sub}\t{path}\t{secure}\t{exp_int}\t{name}\t{value}")

    return "\n".join(lines) + "\n", {"youtube": yt_ok, "bilibili": bili_ok, "twitch": tw_ok}


def has_valid_netscape_cookies(netscape_txt: Any) -> bool:
    """檢查 Netscape cookies.txt 字串是否至少包含一條有效 7 欄 Cookie 紀錄。"""
    if not isinstance(netscape_txt, str) or not netscape_txt:
        return False
    for line in netscape_txt.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) == 7 and parts[0].strip() and parts[5].strip():
            return True
    return False


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def terminate_headless_browser_process(
    proc: Optional[subprocess.Popen[Any]],
    *,
    ws_url: str = "",
    expected_port: Optional[int] = None,
    graceful_timeout: float = 2.0,
) -> None:
    """優雅關閉無頭瀏覽器（先 best-effort CDP Browser.close，逾時再於 Windows 用 System32\\taskkill.exe 回收子行程樹）。"""
    if proc is None:
        return
    try:
        if proc.poll() is None and ws_url:
            try:
                _cdp_ws_call(ws_url, "Browser.close", timeout=1.5, expected_port=expected_port)
            except Exception:
                pass
            try:
                proc.wait(timeout=max(0.2, float(graceful_timeout)))
            except Exception:
                pass

        if proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=3.0)
            except Exception:
                pass

        if proc.poll() is None:
            pid = getattr(proc, "pid", None)
            if os.name == "nt" and isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                taskkill_exe = _get_system_taskkill_exe()
                if taskkill_exe is not None:
                    try:
                        subprocess.run(
                            [str(taskkill_exe), "/F", "/T", "/PID", str(pid)],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=5.0,
                            check=False,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                        )
                    except Exception:
                        pass
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=2.0)
            except Exception:
                pass
    except Exception:
        pass


# 供 public_extractors.py、bot.py 等同專案模組使用的清晰共用介面（#106 / #112 / #113）
cdp_http_get_json = _http_get_json
cdp_ws_call = _cdp_ws_call
cookies_to_netscape = _cookies_to_netscape
find_free_loopback_port = _find_free_port
is_symlink_or_reparse_point = _is_symlink_or_reparse_point
tighten_cookie_file_acl = _tighten_cookie_file_acl
secure_remove_temp_cookie_file = _secure_remove_temp_cookie_file
get_system_taskkill_exe = _get_system_taskkill_exe
is_safe_executable_file = _is_safe_executable_file


def has_warm_cdp_cookie_cache(prefer: str = "chrome") -> bool:
    """執行緒安全檢查指定瀏覽器的 CDP Cookie 記憶體快取是否仍於有效 TTL 內（統一使用 time.monotonic()）。"""
    cache_key = "edge" if "edge" in str(prefer or "").lower() else "chrome"
    with _CDP_FETCH_LOCK:
        cached = _CDP_COOKIE_CACHE.get(cache_key)
        return bool(cached and (time.monotonic() - cached[0]) < _CDP_COOKIE_CACHE_TTL)


def launch_cdp_login_browser(prefer: str = "chrome", port: Optional[int] = None) -> tuple[str, Path]:
    """開啟工具專屬的 Chrome / Edge 獨立登入視窗，讓使用者登入各支援平台（不影響主瀏覽器）"""
    with _CDP_FETCH_LOCK:
        _CDP_COOKIE_CACHE.clear()
    found = find_chromium_executable(prefer)
    if not found:
        raise RuntimeError(tr_log("這台電腦找不到 Chrome 或 Edge 瀏覽器。"))
    label, exe_path = found
    profile_dir = get_cdp_profile_dir(label)
    eff_port = _validate_port_number(port) if port is not None else get_cdp_debug_port(label)

    # 若對應瀏覽器專屬視窗已在執行且身分相符，直接沿用
    try:
        ver = _http_get_json(f"http://127.0.0.1:{eff_port}/json/version", timeout=0.8, expected_port=eff_port)
        if is_expected_cdp_browser(ver, label):
            return label, profile_dir
    except Exception:
        pass

    cmd = [
        exe_path,
        f"--user-data-dir={profile_dir}",
        f"--remote-debugging-port={eff_port}",
        "--remote-debugging-address=127.0.0.1",
        "--no-first-run",
        "--no-default-browser-check",
        "--",
        "https://www.youtube.com",
    ]
    _cf = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=build_sanitized_browser_env(),
        creationflags=_cf,
    )
    return label, profile_dir


def fetch_cdp_cookies(
    prefer: str = "chrome",
    use_cache: bool = True,
    port: Optional[int] = None,
) -> tuple[str, dict[str, bool], str]:
    """
    透過 Chrome/Edge 官方 CDP 介面讀取專屬設定檔中的登入 Cookie（免破解加密、免鎖檔）。
    內建記憶體快取（依實際瀏覽器分流）與併發鎖，避免多場平行側錄同時喚起無頭瀏覽器搶占同一 user-data-dir。
    回傳：(Netscape cookies.txt 字串, {"youtube", "bilibili", "twitch"}, 瀏覽器顯示名稱)
    """
    with _CDP_FETCH_LOCK:
        found = find_chromium_executable(prefer)
        if not found:
            raise RuntimeError(tr_log("這台電腦找不到 Chrome 或 Edge 瀏覽器。"))
        label, exe_path = found
        cache_key = "edge" if "edge" in label.lower() else "chrome"

        if use_cache:
            cached = _CDP_COOKIE_CACHE.get(cache_key)
            if cached and (time.monotonic() - cached[0]) < _CDP_COOKIE_CACHE_TTL:
                return cached[1], dict(cached[2]), cached[3]

        profile_dir = get_cdp_profile_dir(label)

        temp_proc: Optional[subprocess.Popen[Any]] = None
        eff_port = _validate_port_number(port) if port is not None else get_cdp_debug_port(label)
        ws_url = ""

        # 1. 先檢查專屬登入視窗是否正在執行（驗證 Browser 身分與目標瀏覽器相符）
        try:
            ver = _http_get_json(f"http://127.0.0.1:{eff_port}/json/version", timeout=0.25, expected_port=eff_port)
            if is_expected_cdp_browser(ver, label):
                ws_url = str(ver.get("webSocketDebuggerUrl") or "")
        except Exception:
            ws_url = ""

        # 2. 若未開啟且從未建立過專屬設定檔，直接回傳空狀態（避免平白啟動無頭 Chrome 拖慢 3~5 秒）
        if not ws_url and not (profile_dir / "Default").exists():
            empty_status = {"youtube": False, "bilibili": False, "twitch": False}
            _CDP_COOKIE_CACHE[cache_key] = (time.monotonic(), "", dict(empty_status), label)
            return "", empty_status, label

        # 3. 若未開啟但已有設定檔，於背景以無頭模式暫時啟動同一設定檔讀取 Cookie
        try:
            if not ws_url:
                eff_port = _find_free_port()
                cmd = [
                    exe_path,
                    f"--user-data-dir={profile_dir}",
                    f"--remote-debugging-port={eff_port}",
                    "--remote-debugging-address=127.0.0.1",
                    "--headless=new",
                    "--disable-gpu",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--",
                    "about:blank",
                ]
                _cf = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
                temp_proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=build_sanitized_browser_env(),
                    creationflags=_cf,
                )
                deadline = time.monotonic() + 12.0
                while time.monotonic() < deadline:
                    if temp_proc.poll() is not None:
                        break
                    try:
                        ver = _http_get_json(
                            f"http://127.0.0.1:{eff_port}/json/version",
                            timeout=0.35,
                            expected_port=eff_port,
                        )
                        if is_expected_cdp_browser(ver, label):
                            ws_url = str(ver.get("webSocketDebuggerUrl") or "")
                            if ws_url:
                                break
                    except Exception:
                        time.sleep(0.15)

            if not ws_url:
                raise RuntimeError(
                    tr_log(f"無法連線至專屬 {label} 設定檔（若您剛開啟過其他同設定檔視窗請先關閉，或按「登入帳號」重新開啟）。")
                )
            # 優先呼叫瀏覽器層級 Storage.getCookies（涵蓋所有網域）
            try:
                res = _cdp_ws_call(ws_url, "Storage.getCookies", timeout=10.0, expected_port=eff_port)
                cookies = res.get("cookies") if isinstance(res, dict) else []
            except Exception:
                # 備援：改連第一個 page target 呼叫 Network.getAllCookies
                pages = _http_get_json(
                    f"http://127.0.0.1:{eff_port}/json/list",
                    timeout=2.0,
                    expected_port=eff_port,
                )
                page_ws = ""
                if isinstance(pages, list):
                    page_ws = next(
                        (
                            str(p.get("webSocketDebuggerUrl", ""))
                            for p in pages
                            if isinstance(p, dict) and p.get("webSocketDebuggerUrl")
                        ),
                        "",
                    )
                if not page_ws:
                    raise
                res = _cdp_ws_call(page_ws, "Network.getAllCookies", timeout=10.0, expected_port=eff_port)
                cookies = res.get("cookies") if isinstance(res, dict) else []

            netscape_txt, status = _cookies_to_netscape(cookies if isinstance(cookies, list) else [])
            _CDP_COOKIE_CACHE[cache_key] = (time.monotonic(), netscape_txt, dict(status), label)
            return netscape_txt, status, label
        finally:
            if temp_proc is not None:
                terminate_headless_browser_process(
                    temp_proc,
                    ws_url=ws_url,
                    expected_port=eff_port,
                    graceful_timeout=2.0,
                )


def is_cdp_browser_mode(browser: Optional[str]) -> bool:
    return (browser or "").strip().lower() in ("cdp_chrome", "cdp_edge")


def _is_manual_stop_exception(exc: BaseException) -> bool:
    """判斷是否為使用者主動停止／產生器終止訊號，絕不可吞掉或降級重試。"""
    if isinstance(exc, (GeneratorExit, KeyboardInterrupt)):
        return True
    cls_name = type(exc).__name__
    if cls_name in ("DownloadCancelledError", "DownloadPausedForLiveError", "StopRequested"):
        return True
    msg = str(exc)
    return ("已停止" in msg) or ("中途停止" in msg)


@contextlib.contextmanager
def resolve_browser_auth(
    cookies_from_browser: Optional[str] = None,
    cookies_path: Optional[Union[str, Path]] = None,
    log: Optional[Callable[[str], None]] = None,
    fetch_fn: Optional[Callable[..., tuple[str, dict[str, bool], str]]] = None,
) -> Iterator[tuple[Optional[str], Optional[Path]]]:
    """
    統一解析登入模式：
    - cdp_chrome / cdp_edge：透過官方 CDP 讀取專屬瀏覽器登入狀態並獨占寫入收緊權限之暫存 cookies.txt，用完立刻刪除。
    - firefox 等一般瀏覽器：直接回傳 --cookies-from-browser 名稱。
    回傳：(yt-dlp 瀏覽器名稱或 None, 暫存 cookies.txt 路徑或 None)
    """
    b = (cookies_from_browser or "").strip().lower() if isinstance(cookies_from_browser, str) else ""
    if is_cdp_browser_mode(b):
        prefer = "edge" if "edge" in b else "chrome"
        tmp_path: Optional[Path] = None
        _fetch = fetch_fn or fetch_cdp_cookies
        try:
            _cleanup_stale_temp_cookie_files()
            # 僅包覆登入狀態讀取階段，絕不可把 yield 放進 except Exception 內，
            # 否則呼叫端拋出 DownloadCancelledError 等中斷訊號會被誤判為讀取登入失敗並二次 yield 觸發 generator didn't stop after throw()。
            try:
                netscape_txt, _status, label = _fetch(prefer=prefer)
                if has_valid_netscape_cookies(netscape_txt):
                    fd, raw_p = tempfile.mkstemp(prefix="vtclip_ck_", suffix=".txt")
                    tmp_path = Path(raw_p)
                    with _TEMP_COOKIE_LOCK:
                        _ACTIVE_TEMP_COOKIE_FILES.add(tmp_path)
                    _tighten_cookie_file_acl(tmp_path)
                    try:
                        fh = os.fdopen(fd, "w", encoding="utf-8")
                    except BaseException:
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                        raise
                    with fh:
                        fh.write(netscape_txt)
                        fh.flush()
                    _tighten_cookie_file_acl(tmp_path)
                else:
                    if log:
                        log(tr_log(f"[{label} 專屬登入] 尚未偵測到登入紀錄，將以未登入模式嘗試下載（如需會限／高畫質請先點「登入帳號」）。"))
            except (GeneratorExit, KeyboardInterrupt):
                raise
            except Exception as exc:
                if _is_manual_stop_exception(exc):
                    raise
                if tmp_path is not None:
                    _secure_remove_temp_cookie_file(tmp_path)
                    tmp_path = None
                if log:
                    safe_exc = sanitize_cdp_log_text(exc, max_len=240)
                    log(tr_log(f"[專屬瀏覽器登入] 讀取登入狀態失敗（{safe_exc}），改以未登入模式嘗試..."))

            yield None, tmp_path
        finally:
            if tmp_path is not None:
                _secure_remove_temp_cookie_file(tmp_path)
        return

    file_ck: Optional[Path] = None
    if cookies_path is not None and cookies_path != "":
        try:
            cand = Path(cookies_path)
            if not _is_symlink_or_reparse_point(cand):
                st = os.lstat(str(cand))
                if stat.S_ISREG(st.st_mode):
                    file_ck = cand
        except (OSError, ValueError, TypeError):
            file_ck = None
    yield (b or None), file_ck
