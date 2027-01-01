"""vtpulse_mcp_server.py - 獨立、零第三方依賴的 VTPulse 本機 MCP 伺服器（stdio JSON-RPC 2.0）

透過只綁定 127.0.0.1 的 local_bridge.py 本機 HTTP 橋接，將嚴格白名單工具安全暴露給
Claude Desktop、Cursor 等支援 MCP（Model Context Protocol）的外部 AI 用戶端：
- 零第三方套件依賴，僅使用 Python 3.9+ 標準函式庫。
- stdout 嚴格僅輸出單行 UTF-8 JSON-RPC 2.0 訊息，所有診斷與警告皆導向 stderr。
- 目標主機強制鎖死為 127.0.0.1，動態讀取 browser_extension/bridge_config.json 的埠號與 Token，
  且所有回傳與錯誤日誌皆經過 Token 遮罩。
- vtpulse_stop 預設停用，僅於顯式指定 --allow-stop 或 VTPULSE_MCP_ALLOW_STOP=1 時啟用，
  且強制要求單一明確 stream_key（拒絕 all／萬用字元）。
- 寫入／觸發型剪輯與分析管線工具（vtpulse_load_vod、vtpulse_edit_highlights、
  vtpulse_run_analysis、vtpulse_export_clips）預設停用，僅於顯式指定 --allow-pipeline
  或 VTPULSE_MCP_ALLOW_PIPELINE=1 時啟用，且嚴禁刪除實體檔案或指定任意輸出路徑。
"""

from __future__ import annotations

import argparse
import http.client
import io
import ipaddress
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SERVER_NAME = "vtpulse"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
DEFAULT_BRIDGE_PORT = 17865
BRIDGE_HOST = "127.0.0.1"
BRIDGE_TIMEOUT_SEC = 10.0
MIN_BRIDGE_TIMEOUT_SEC = 1.0
MAX_BRIDGE_TIMEOUT_SEC = 300.0
MIN_LAUNCH_WAIT_SEC = 1.0
MAX_LAUNCH_WAIT_SEC = 20.0
DEFAULT_LAUNCH_WAIT_SEC = 10.0
LAUNCH_POLL_INTERVAL_SEC = 0.5
_DISALLOWED_LAUNCH_SUFFIXES = frozenset({".bat", ".cmd", ".ps1", ".vbs", ".js", ".wsf"})
MAX_BRIDGE_CONFIG_BYTES = 64 * 1024
MAX_BRIDGE_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_JSONRPC_LINE_CHARS = 1024 * 1024
MAX_PROTOCOL_VERSION_LEN = 64
MAX_GLOSSARY_DEPTH = 5

MAX_BATCH_URLS = 50
MAX_TITLE_LEN = 200
MAX_NOTE_LEN = 500
MAX_STREAM_KEY_LEN = 200

_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_NAT64_WELL_KNOWN_NETWORK = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_USE_NETWORK = ipaddress.ip_network("64:ff9b:1::/48")
_NUMERIC_HOST_SEGMENT_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|[0-9]+)$")
_WIN_RESERVED_DEVICE_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
})
_STREAM_KEY_PREFIX_RE = re.compile(r"^[a-z][a-z0-9_-]{1,23}\Z")
_STREAM_KEY_UNSAFE_CHARS_RE = re.compile(r'[\x00-\x1f\x7f<>|"*?]')
_URL_SCHEME_PREFIX_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*:")


def _default_bridge_config_path() -> Path:
    env_cfg = os.environ.get("VTPULSE_BRIDGE_CONFIG", "").strip()
    if env_cfg:
        return Path(env_cfg)
    return Path(__file__).resolve().parent / "browser_extension" / "bridge_config.json"


def _mask_token(text: str, token: str = "") -> str:
    """遮罩文字中可能夾帶的本機橋接 Token，避免外洩給外部 AI 或日誌。"""
    s = str(text or "")
    if not s:
        return ""
    tok = str(token or "").strip()
    if tok and len(tok) >= 4:
        s = s.replace(tok, "***")
    return s


def _is_disallowed_ip(ip_obj: Any) -> bool:
    """檢查 IP 是否為非公網位址（與 local_bridge.py 對齊：not is_global 疊加封鎖 site-local、內嵌 IPv4、NAT64 與 CGNAT）。"""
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


def _try_parse_nonstandard_ipv4(host: str) -> Optional[ipaddress.IPv4Address]:
    """解析可能用於繞過 SSRF 檢查的十進位／十六進位／八進位／簡寫 IPv4 位址。"""
    parts = host.split(".")
    if not parts or len(parts) > 4:
        return None
    nums: List[int] = []
    for seg in parts:
        if not seg:
            return None
        try:
            if seg.startswith(("0x", "0X")):
                val = int(seg, 16)
            elif len(seg) > 1 and seg.startswith("0") and all(ch in "01234567" for ch in seg):
                val = int(seg, 8)
            elif seg.isdigit():
                val = int(seg, 10)
            else:
                return None
        except ValueError:
            return None
        if val < 0:
            return None
        nums.append(val)
    try:
        if len(nums) == 1:
            addr_int = nums[0]
        elif len(nums) == 2:
            if nums[0] > 0xFF or nums[1] > 0xFFFFFF:
                return None
            addr_int = (nums[0] << 24) | nums[1]
        elif len(nums) == 3:
            if nums[0] > 0xFF or nums[1] > 0xFF or nums[2] > 0xFFFF:
                return None
            addr_int = (nums[0] << 24) | (nums[1] << 16) | nums[2]
        else:
            if any(v > 0xFF for v in nums):
                return None
            addr_int = (nums[0] << 24) | (nums[1] << 16) | (nums[2] << 8) | nums[3]
        if 0 <= addr_int <= 0xFFFFFFFF:
            return ipaddress.IPv4Address(addr_int)
    except ValueError:
        return None
    return None


def _is_ambiguous_nonstandard_ipv4(host: str) -> bool:
    """判定主機名稱是否為有歧義的非標準 IPv4（八進位／十六進位／整數／簡寫／前導零／純數字 TLD）。"""
    if _try_parse_nonstandard_ipv4(host) is not None:
        return True
    parts = host.split(".")
    if not parts or any(not seg for seg in parts):
        return True
    if len(parts) <= 4 and all(_NUMERIC_HOST_SEGMENT_RE.match(seg) for seg in parts):
        return True
    if _NUMERIC_HOST_SEGMENT_RE.match(parts[-1]):
        return True
    return False


def _is_scheme_like_target(raw_target: str) -> bool:
    s = str(raw_target or "").strip()
    if not s:
        return False
    return bool("://" in s or s.startswith("//") or _URL_SCHEME_PREFIX_RE.match(s))


def _is_windows_reserved_device_name(name: str) -> bool:
    base = str(name or "").strip().rstrip(". ").split(".", 1)[0].upper()
    return base in _WIN_RESERVED_DEVICE_NAMES


def _clamp_timeout_sec(value: Any, default: float = BRIDGE_TIMEOUT_SEC) -> float:
    """將逾時秒數驗證為有限數值並夾限於 [1.0, 300.0]。"""
    if isinstance(value, bool) or value is None:
        return float(default)
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return float(default)
    if not math.isfinite(num):
        return float(default)
    return max(MIN_BRIDGE_TIMEOUT_SEC, min(MAX_BRIDGE_TIMEOUT_SEC, num))


def _safe_nonneg_int(
    value: Any,
    default: int = 0,
    *,
    min_val: int = 0,
    max_val: Optional[int] = None,
) -> int:
    """安全轉換非負整數（拒 bool、捕轉型例外與 NaN/Inf）。"""
    if value is None or isinstance(value, bool):
        num = default
    else:
        try:
            if isinstance(value, float) and not math.isfinite(value):
                num = default
            else:
                num = int(value)
        except (TypeError, ValueError, OverflowError):
            num = default
    if num < min_val:
        num = min_val
    if max_val is not None and num > max_val:
        num = max_val
    return num


def _safe_finite_float(
    value: Any,
    default: float = 0.0,
    *,
    min_val: Optional[float] = None,
    max_val: Optional[float] = None,
    ndigits: Optional[int] = None,
) -> float:
    """安全轉換有限浮點數（拒 bool、捕轉型例外與 NaN/Inf）。"""
    if value is None or isinstance(value, bool):
        num = float(default)
    else:
        try:
            num = float(value)
        except (TypeError, ValueError, OverflowError):
            num = float(default)
    if not math.isfinite(num):
        num = float(default)
    if min_val is not None and num < min_val:
        num = min_val
    if max_val is not None and num > max_val:
        num = max_val
    if ndigits is not None:
        num = round(num, ndigits)
    return num


def _is_valid_jsonrpc_id(val: Any) -> bool:
    if val is None or isinstance(val, str):
        return True
    if isinstance(val, bool):
        return False
    if isinstance(val, int):
        return True
    if isinstance(val, float):
        return math.isfinite(val)
    return False


def _validate_public_http_url(raw_url: Any) -> Tuple[bool, str]:
    """嚴格驗證僅允許公開 http:// 或 https:// 網址（與 local_bridge.py 對齊：拒控制字元、空白、反斜線、userinfo、Zone ID、非法埠與歧義／私有 IP）。"""
    if not isinstance(raw_url, str):
        return False, "網址必須為字串。"
    u = raw_url.strip()
    if not u:
        return False, "網址不可為空。"
    if len(u) > 2048:
        return False, "網址長度超過上限（2048 字元）。"
    if "\\" in u:
        return False, "網址不可包含反斜線。"
    if any(ch.isspace() or ord(ch) < 32 or 0x7F <= ord(ch) <= 0x9F for ch in u):
        return False, "網址不可包含空白或控制字元。"
    try:
        parsed = urllib.parse.urlsplit(u)
    except ValueError:
        return False, "網址格式無效。"
    if parsed.scheme.lower() not in ("http", "https"):
        return False, "僅允許 http:// 或 https:// 公開網址（已拒絕非 HTTP 協定或本機路徑）。"
    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        return False, "網址不可包含帳號密碼（userinfo）。"
    try:
        port = parsed.port
    except ValueError:
        return False, "網址埠號無效。"
    if port is not None and not (1 <= port <= 65535):
        return False, "網址埠號必須介於 1 至 65535。"
    raw_host = (parsed.hostname or "").strip().lower()
    if not raw_host or "%" in raw_host or "%" in (parsed.netloc or ""):
        return False, "網址缺少有效主機名稱或包含非法 Zone ID。"
    if raw_host.startswith(".") or ".." in raw_host:
        return False, "網址主機名稱格式無效。"
    host = raw_host[:-1] if raw_host.endswith(".") else raw_host
    if not host:
        return False, "網址缺少有效主機名稱。"
    if ":" in host:
        try:
            ip6 = ipaddress.IPv6Address(host)
        except ValueError:
            return False, "網址 IPv6 主機格式無效。"
        if _is_disallowed_ip(ip6):
            return False, "已拒絕指向本機或私有網段的 IP 位址。"
        return True, u
    try:
        host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return False, "網址主機名稱編碼無效。"
    if not host or any(ch.isspace() or ord(ch) < 32 or ord(ch) >= 127 for ch in host):
        return False, "網址主機名稱包含非法字元。"
    if host in ("localhost", "localhost.localdomain") or host.endswith(".localhost") or host.endswith(".local"):
        return False, "已拒絕指向本機或區域網路的網址。"
    try:
        ip_v4 = ipaddress.IPv4Address(host)
    except ValueError:
        ip_v4 = None
    if ip_v4 is not None:
        if _is_disallowed_ip(ip_v4):
            return False, "已拒絕指向本機或私有網段的 IP 位址。"
        return True, u
    if _is_ambiguous_nonstandard_ipv4(host):
        return False, "已拒絕非標準或有歧義的數值型 IP 主機位址。"
    return True, u


def _parse_finite_non_neg_float(value: Any, field_name: str) -> Tuple[bool, float, str]:
    if isinstance(value, bool) or value is None:
        return False, 0.0, f"欄位 {field_name} 必須為有效數字。"
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return False, 0.0, f"欄位 {field_name} 必須為有效數字。"
    if not math.isfinite(num) or num < 0.0:
        return False, 0.0, f"欄位 {field_name} 不可為負數或非有限數值。"
    return True, num, ""


def _clean_text_field(value: Any, max_len: int) -> str:
    if value is None:
        return ""
    s = "".join(ch for ch in str(value) if ord(ch) >= 32 or ch in ("\t", " "))
    return s.strip()[:max_len]


def _clean_text_strict(value: Any, max_len: int) -> str:
    """移除所有控制字元（含 Tab、DEL）後截斷。"""
    if value is None:
        return ""
    s = "".join(ch for ch in str(value) if ord(ch) >= 32 and ord(ch) != 127)
    return s.strip()[:max_len]


MAX_HIGHLIGHT_REASON_LEN = 500
MAX_HIGHLIGHT_ITEMS = 200
MAX_CHANNEL_NAME_LEN = 100
MAX_CHANNEL_URL_LEN = 300
MAX_CHANNEL_ALIASES = 10
MAX_CHANNEL_LIST_ITEMS = 200
MAX_PROBE_ITEMS = 20
MAX_LIBRARY_LIMIT = 200
DEFAULT_LIBRARY_LIMIT = 50
MAX_SEARCH_TRANSCRIPTS_LIMIT = 100
DEFAULT_SEARCH_TRANSCRIPTS_LIMIT = 20
MAX_TRANSCRIPT_LIMIT = 200
DEFAULT_TRANSCRIPT_LIMIT = 80
MAX_TRANSCRIPT_TEXT_LEN = 500
MAX_SEARCH_TEXT_LEN = 300
MAX_STREAMER_LEN = 100
MAX_SOURCE_URL_LEN = 300
VALID_LIVE_QUALITIES = ("best", "1080p", "720p", "480p", "audio_only")
VALID_ENV_INSTALL_COMPONENTS = ("yt_dlp", "streamlink", "ffmpeg", "deno", "cuda_runtime")
VALID_LIBRARY_KINDS = ("live_recording", "vod", "range", "external")
VALID_TRANSCRIPT_SOURCES = ("all", "subtitle", "chat")
VALID_HIGHLIGHT_EDIT_ACTIONS = ("add", "update", "remove")
VALID_ANALYSIS_MODES = ("default", "hotspot_only", "songs_only", "songs_and_highlights")
VALID_EXPORT_FORMATS = ("clips", "fcpxml", "edl")
VALID_STEM_MODES = ("both", "vocals", "instrumental")
VALID_AUDIO_OUTPUT_FORMATS = ("wav", "flac", "mp3")
VALID_DIARIZE_OUTPUT_MODES = ("merged", "per_speaker", "both")
VALID_TRANSLATE_TARGETS = ("zh-TW", "zh-CN", "ja", "en", "ko", "yue", "id", "de", "fr", "none")
VALID_GLOSSARY_ACTIONS = ("list", "add_group", "add_entries")
VALID_MEMORY_ACTIONS = ("get", "append_notes", "add_terms")
VALID_PROJECT_MODES = ("relay", "collab")
MAX_GLOSSARY_ENTRIES_BATCH = 200
MAX_GLOSSARY_ENTRY_LEN = 120
MAX_MEMORY_NOTES_LEN = 1000
MAX_MEMORY_TERMS_BATCH = 100
MAX_PROJECT_MEMBERS = 50
MAX_RELAY_STREAM_KEYS = 20
VALID_RELAY_ON_ERROR = ("continue", "stop")
PIPELINE_TOOL_NAMES = (
    "vtpulse_load_vod",
    "vtpulse_edit_highlights",
    "vtpulse_run_analysis",
    "vtpulse_export_clips",
    "vtpulse_separate_vocals",
    "vtpulse_transcribe",
    "vtpulse_create_relay_or_collab",
    "vtpulse_start_relay",
    "vtpulse_cancel_relay",
    "vtpulse_install_env_component",
)

_MCP_QUOTED_WIN_PATH_RE = re.compile(r"(['\"])[A-Za-z]:[\\/][^'\"\r\n<>|]+\1")
_MCP_WIN_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]"
    r"(?:(?:[^:\\/\r\n\"'<>|;,()\[\]]|\([^\\/\r\n\"'<>|;,()]+\)|\[[^\\/\r\n\"'<>|;,\[\]]+\])+[\\/])*"
    r"[^\s:\\/\"'<>|;,)\]]+"
    r"(?:[ \t]+[^\s:\\/\"'<>|;,)\]]+\.[A-Za-z0-9]{1,8})*[\\/]?"
)
_MCP_UNC_PATH_RE = re.compile(
    r"\\\\[^\s\\/'\"<>|;,)\]]+"
    r"(?:[\\/](?:(?:[^:\\/\r\n\"'<>|;,()\[\]]|\([^\\/\r\n\"'<>|;,()]+\)|\[[^\\/\r\n\"'<>|;,\[\]]+\])+[\\/])*"
    r"[^\s:\\/\"'<>|;,)\]]+(?:[ \t]+[^\s:\\/\"'<>|;,)\]]+\.[A-Za-z0-9]{1,8})*[\\/]?)?"
)
_MCP_UNIX_HOME_RE = re.compile(
    r"(?i)/(?:Users|home)/(?:[^:/\r\n\"'<>|;,()\[\]]+/)*[^\s:/\"'<>|;,)\]]+[\\/]?"
)
_MCP_WEBHOOK_RE = re.compile(
    r"(https?://script\.google(?:usercontent)?\.com/(?:a/)?macros/s/)([^/\s\"'<>]+)",
    re.IGNORECASE,
)
_MCP_SECRET_PATTERNS = (
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{12,}\b"), "<REDACTED_KEY>"),
    (re.compile(r"\bsk-[0-9A-Za-z\-_]{10,}\b"), "<REDACTED_KEY>"),
    (re.compile(r"\bhf_[0-9A-Za-z]{10,}\b"), "<REDACTED_KEY>"),
    (re.compile(r"(?i)(Bearer\s+)([0-9A-Za-z\-_\.]{6,})"), r"\1***"),
    (re.compile(r"(?i)(X-Clipper-Token['\":\s=]+)([^\s\"'<>|;,}\]]+)"), r"\1***"),
    (re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*://)([^:@/\s\"'<>]+):([^@/\s\"'<>]+)@"), r"\1<REDACTED>@"),
    (
        re.compile(r"(?i)([?&](?:secret|key|api_key|apikey|token|access_token|auth|password)=)([^&\s\"'<>]+)"),
        r"\1***",
    ),
    (
        re.compile(
            r"""(?i)(["']?\b(?:[A-Za-z0-9_]*_)?(?:api_key|apikey|token|secret|password)["']?\s*[=:]\s*)(["']?)([^\s&'",;}\]]+)\2"""
        ),
        r"\1\2***\2",
    ),
)


def _sanitize_no_sensitive_or_path(value: Any, max_len: int, *, replace_path_with: str = "<LOCAL_PATH>") -> str:
    """移除控制字元，並遮罩任何本機實體磁碟路徑、API Key、Token 與 Webhook ID。"""
    s = _clean_text_strict(value, max_len * 2)
    if not s:
        return ""
    s = _MCP_WEBHOOK_RE.sub(r"\1<REDACTED>", s)
    for pat, repl in _MCP_SECRET_PATTERNS:
        s = pat.sub(repl, s)
    if replace_path_with:
        s = _MCP_QUOTED_WIN_PATH_RE.sub(lambda m: f"{m.group(1)}{replace_path_with}{m.group(1)}", s)
    else:
        s = _MCP_QUOTED_WIN_PATH_RE.sub("", s)
    s = _MCP_WIN_PATH_RE.sub(replace_path_with, s)
    s = _MCP_UNC_PATH_RE.sub(replace_path_with, s)
    s = _MCP_UNIX_HOME_RE.sub(replace_path_with, s)
    return s.strip()[:max_len]


def _sanitize_recursive_payload(obj: Any, token: str = "", *, _depth: int = 0) -> Any:
    """遞迴清洗直傳工具回傳資料：遮罩 Token、憑證、本機磁碟路徑並阻擋 NaN/Inf。"""
    if _depth >= 12:
        return "<TRUNCATED>"
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else 0.0
    if isinstance(obj, str):
        return _sanitize_no_sensitive_or_path(_mask_token(obj, token), 2048)
    if isinstance(obj, (list, tuple)):
        return [_sanitize_recursive_payload(it, token, _depth=_depth + 1) for it in obj[:500]]
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in list(obj.items())[:200]:
            ck = _clean_text_strict(k, 100)
            if not ck:
                continue
            out[ck] = _sanitize_recursive_payload(v, token, _depth=_depth + 1)
        return out
    return _sanitize_no_sensitive_or_path(_mask_token(str(obj), token), 500)


def _validate_logical_stream_key(raw_key: Any, *, field_name: str = "stream_key") -> Tuple[bool, str]:
    """嚴格驗證邏輯 stream_key（與 local_bridge.py 對齊：允許 yt:/tw_live:/bili_live:/queue:/x:<digits>，拒絕路徑、ADS、保留裝置名與控制字元）。"""
    if not isinstance(raw_key, str):
        return False, f"{field_name} 必須為非空字串。"
    s = raw_key.strip()
    if not s or len(s) > MAX_STREAM_KEY_LEN:
        return False, f"{field_name} 不可為空或超過長度上限（{MAX_STREAM_KEY_LEN} 字元）。"
    if _STREAM_KEY_UNSAFE_CHARS_RE.search(s) or any(ord(ch) < 32 or ord(ch) == 127 for ch in s):
        return False, f"{field_name} 不可包含控制字元或不安全符號。"
    if s in (".", "..") or "\\" in s or "/" in s or ".." in s:
        return False, f"基於安全護欄，{field_name} 僅接受邏輯識別碼，禁止傳入本機磁碟路徑或目錄符號。"
    if _MCP_WIN_PATH_RE.search(s) or _MCP_UNC_PATH_RE.search(s) or _MCP_UNIX_HOME_RE.search(s):
        return False, f"基於安全護欄，{field_name} 禁止包含任何本機磁碟路徑。"
    if _is_windows_reserved_device_name(s):
        return False, f"基於安全護欄，{field_name} 禁止使用 Windows 保留裝置名稱。"
    if ":" in s:
        if "$" in s or "::" in s or s.startswith(":") or s.endswith(":"):
            return False, f"基於安全護欄，{field_name} 包含非法冒號或 ADS 語法。"
        parts = s.split(":")
        if len(parts) > 3:
            return False, f"基於安全護欄，{field_name} 命名空間格式無效。"
        prefix = parts[0]
        if len(prefix) == 1:
            if prefix != "x" or len(parts) != 2 or not parts[1].isascii() or not parts[1].isdigit():
                return False, f"基於安全護欄，{field_name} 禁止包含磁碟機代號或單字元前綴。"
        else:
            if not _STREAM_KEY_PREFIX_RE.match(prefix) or _is_windows_reserved_device_name(prefix):
                return False, f"基於安全護欄，{field_name} 命名空間前綴格式無效。"
            for seg in parts[1:]:
                if not seg or any(ch.isspace() for ch in seg) or _is_windows_reserved_device_name(seg):
                    return False, f"基於安全護欄，{field_name} 區段包含空白或保留裝置名稱。"
    return True, s


def _validate_logical_glossary_category(
    raw_cat: Any,
    *,
    field_name: str = "category",
    max_len: int = 120,
    max_depth: int = MAX_GLOSSARY_DEPTH,
) -> Tuple[bool, str]:
    """嚴格驗證邏輯專名詞庫階層分類（允許有限層數的 ' / ' 分隔，每段嚴禁空段、前導／尾隨 /、\\、..、:、$、控制字元與 Windows 保留裝置名）。"""
    if not isinstance(raw_cat, str):
        return False, f"{field_name} 必須為非空字串。"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_cat):
        return False, f"{field_name} 不可包含控制字元。"
    s = raw_cat.strip()
    if not s or len(s) > max_len:
        return False, f"{field_name} 不可為空或超過長度上限（{max_len} 字元）。"
    if s.startswith("/") or s.endswith("/") or "\\" in s or ".." in s or ":" in s or "$" in s:
        return False, f"{field_name} 格式無效（不可包含磁碟路徑、斜線起訖、冒號或目錄穿越符號）。"
    raw_segments = s.split(" / ")
    if not raw_segments or len(raw_segments) > max_depth:
        return False, f"{field_name} 階層層數超過上限（最多 {max_depth} 層）。"
    clean_segments: List[str] = []
    for raw_seg in raw_segments:
        seg = raw_seg.strip()
        if not seg or seg in (".", "..") or "/" in seg or "\\" in seg or ".." in seg or ":" in seg or "$" in seg:
            return False, f"{field_name} 包含空階層段、非法斜線或目錄穿越符號（母子階層僅允許以 ' / ' 分隔）。"
        if _is_windows_reserved_device_name(seg):
            return False, f"{field_name} 階層名稱不可使用 Windows 保留裝置名稱。"
        clean_segments.append(seg)
    normalized = " / ".join(clean_segments)
    if len(normalized) > max_len:
        return False, f"{field_name} 超過長度上限（{max_len} 字元）。"
    return True, normalized


def _sanitize_search_transcripts_payload(data: Any, max_items: int = MAX_SEARCH_TRANSCRIPTS_LIMIT) -> Dict[str, Any]:
    """清洗 /api/search_transcripts 回傳：嚴格白名單欄位、清除控制字元與本機路徑。"""
    src = data if isinstance(data, dict) else {}
    raw_items = src.get("items")
    cleaned: List[Dict[str, Any]] = []
    cap = _safe_nonneg_int(max_items, default=MAX_SEARCH_TRANSCRIPTS_LIMIT, min_val=1, max_val=MAX_SEARCH_TRANSCRIPTS_LIMIT)
    if isinstance(raw_items, list):
        for it in raw_items[:cap]:
            if not isinstance(it, dict):
                continue
            s_val = _safe_finite_float(it.get("start_sec"), default=0.0, min_val=0.0, ndigits=2)
            e_val = _safe_finite_float(it.get("end_sec"), default=s_val, min_val=s_val, ndigits=2)
            raw_src = _clean_text_strict(it.get("source"), 20).lower()
            norm_src = "chat" if raw_src == "chat" else "subtitle"
            cleaned.append(
                {
                    "stream_key": _sanitize_no_sensitive_or_path(it.get("stream_key"), MAX_STREAM_KEY_LEN, replace_path_with=""),
                    "title": _sanitize_no_sensitive_or_path(it.get("title"), MAX_TITLE_LEN, replace_path_with=""),
                    "streamer": _sanitize_no_sensitive_or_path(it.get("streamer"), MAX_STREAMER_LEN, replace_path_with=""),
                    "start_sec": s_val,
                    "end_sec": e_val,
                    "source": norm_src,
                    "text": _sanitize_no_sensitive_or_path(it.get("text"), MAX_SEARCH_TEXT_LEN, replace_path_with=""),
                }
            )
    total = _safe_nonneg_int(src.get("total"), default=len(cleaned), min_val=len(cleaned))
    return {
        "ok": True,
        "query": _sanitize_no_sensitive_or_path(src.get("query"), MAX_TITLE_LEN, replace_path_with=""),
        "count": len(cleaned),
        "total": total,
        "items": cleaned,
    }


def _sanitize_transcript_payload(data: Any, max_items: int = MAX_TRANSCRIPT_LIMIT) -> Dict[str, Any]:
    """清洗 /api/transcript 回傳：嚴格白名單欄位、清除控制字元與任何本機實體路徑。"""
    src = data if isinstance(data, dict) else {}
    raw_segs = src.get("segments")
    cleaned: List[Dict[str, Any]] = []
    cap = _safe_nonneg_int(max_items, default=MAX_TRANSCRIPT_LIMIT, min_val=1, max_val=MAX_TRANSCRIPT_LIMIT)
    if isinstance(raw_segs, list):
        for seg in raw_segs[:cap]:
            if not isinstance(seg, dict):
                continue
            s_val = _safe_finite_float(seg.get("start_sec"), default=0.0, min_val=0.0, ndigits=2)
            e_val = _safe_finite_float(seg.get("end_sec"), default=s_val, min_val=s_val, ndigits=2)
            cleaned.append(
                {
                    "start_sec": s_val,
                    "end_sec": e_val,
                    "text": _sanitize_no_sensitive_or_path(seg.get("text"), MAX_TRANSCRIPT_TEXT_LEN, replace_path_with=""),
                }
            )
    total_segs = _safe_nonneg_int(src.get("total_segments"), default=len(cleaned), min_val=len(cleaned))
    return {
        "ok": True,
        "stream_key": _sanitize_no_sensitive_or_path(src.get("stream_key"), MAX_STREAM_KEY_LEN, replace_path_with=""),
        "total_segments": total_segs,
        "returned_count": len(cleaned),
        "has_more": bool(src.get("has_more", False)),
        "segments": cleaned,
    }


def _sanitize_load_vod_payload(data: Any) -> Dict[str, Any]:
    """清洗 /api/load_vod 回傳摘要（絕不含本機硬碟路徑）。"""
    src = data if isinstance(data, dict) else {}
    clips_cnt = _safe_nonneg_int(src.get("clips_count"), default=0, min_val=0)
    return {
        "ok": bool(src.get("ok", True)),
        "stream_key": _sanitize_no_sensitive_or_path(src.get("stream_key"), MAX_STREAM_KEY_LEN, replace_path_with=""),
        "title": _sanitize_no_sensitive_or_path(src.get("title"), MAX_TITLE_LEN, replace_path_with=""),
        "streamer": _sanitize_no_sensitive_or_path(src.get("streamer"), MAX_STREAMER_LEN, replace_path_with=""),
        "has_video": bool(src.get("has_video", False)),
        "has_chat": bool(src.get("has_chat", False)),
        "has_subtitle": bool(src.get("has_subtitle", False)),
        "clips_count": clips_cnt,
    }


def _sanitize_run_analysis_payload(data: Any) -> Dict[str, Any]:
    """清洗 /api/run_analysis 回傳摘要（絕不含本機路徑或金鑰）。"""
    src = data if isinstance(data, dict) else {}
    return {
        "ok": bool(src.get("ok", True)),
        "queued": bool(src.get("queued", True)),
        "mode": _clean_text_strict(src.get("mode"), 40),
        "effective_mode": _clean_text_strict(src.get("effective_mode"), 40),
        "local_only": bool(src.get("local_only", False)),
        "fallback_reason": _clean_text_strict(src.get("fallback_reason"), 60),
        "message": _sanitize_no_sensitive_or_path(src.get("message"), 300, replace_path_with=""),
    }


def _sanitize_export_clips_payload(data: Any) -> Dict[str, Any]:
    """清洗 /api/export_clips 回傳摘要（僅保留邏輯檔名，嚴禁任何硬碟路徑）。"""
    src = data if isinstance(data, dict) else {}
    raw_fn = _sanitize_no_sensitive_or_path(src.get("filename"), MAX_TITLE_LEN, replace_path_with="")
    if raw_fn:
        raw_fn = os.path.basename(raw_fn.replace("\\", "/"))
    out: Dict[str, Any] = {
        "ok": bool(src.get("ok", True)),
        "queued": bool(src.get("queued", False)),
        "format": _clean_text_strict(src.get("format"), 20),
        "status": _clean_text_strict(src.get("status"), 40),
        "filename": raw_fn,
        "message": _sanitize_no_sensitive_or_path(src.get("message"), 300, replace_path_with=""),
    }
    if "selected_count" in src:
        out["selected_count"] = _safe_nonneg_int(src.get("selected_count"), default=0, min_val=0)
    if "exported_count" in src:
        out["exported_count"] = _safe_nonneg_int(src.get("exported_count"), default=0, min_val=0)
    return out


def _sanitize_separate_vocals_payload(data: Any) -> Dict[str, Any]:
    """清洗 /api/separate_vocals 回傳摘要（僅保留邏輯檔名，絕不含硬碟路徑）。"""
    src = data if isinstance(data, dict) else {}
    raw_fn = _sanitize_no_sensitive_or_path(src.get("filename"), MAX_TITLE_LEN, replace_path_with="")
    if raw_fn:
        raw_fn = os.path.basename(raw_fn.replace("\\", "/"))
    return {
        "ok": bool(src.get("ok", True)),
        "queued": bool(src.get("queued", True)),
        "stream_key": _sanitize_no_sensitive_or_path(src.get("stream_key"), MAX_STREAM_KEY_LEN, replace_path_with=""),
        "filename": raw_fn,
        "stem_mode": _clean_text_strict(src.get("stem_mode"), 20),
        "output_format": _clean_text_strict(src.get("output_format"), 10),
        "dereverb": bool(src.get("dereverb", False)),
        "local_only": bool(src.get("local_only", False)),
        "message": _sanitize_no_sensitive_or_path(src.get("message"), 300, replace_path_with=""),
    }


def _sanitize_transcribe_payload(data: Any) -> Dict[str, Any]:
    """清洗 /api/transcribe 回傳摘要（僅保留邏輯檔名與設定，絕不含硬碟路徑）。"""
    src = data if isinstance(data, dict) else {}
    raw_fn = _sanitize_no_sensitive_or_path(src.get("filename"), MAX_TITLE_LEN, replace_path_with="")
    if raw_fn:
        raw_fn = os.path.basename(raw_fn.replace("\\", "/"))
    spk = _safe_nonneg_int(src.get("speakers"), default=2, min_val=2, max_val=6)
    out: Dict[str, Any] = {
        "ok": bool(src.get("ok", True)),
        "queued": bool(src.get("queued", True)),
        "stream_key": _sanitize_no_sensitive_or_path(src.get("stream_key"), MAX_STREAM_KEY_LEN, replace_path_with=""),
        "filename": raw_fn,
        "glossary_category": _sanitize_no_sensitive_or_path(src.get("glossary_category"), 120, replace_path_with=""),
        "diarize_enabled": bool(src.get("diarize_enabled", False)),
        "diarize_fallback": bool(src.get("diarize_fallback", False)),
        "speakers": spk,
        "diarize_output_mode": _clean_text_strict(src.get("diarize_output_mode"), 20) or "merged",
        "translate_target": _clean_text_strict(src.get("translate_target"), 20),
        "local_only": bool(src.get("local_only", False)),
        "message": _sanitize_no_sensitive_or_path(src.get("message"), 300, replace_path_with=""),
    }
    notice = _sanitize_no_sensitive_or_path(src.get("notice"), 300, replace_path_with="")
    if notice:
        out["notice"] = notice
    return out


def _sanitize_glossary_list_payload(data: Any) -> Dict[str, Any]:
    """清洗 GET /api/glossary 回傳：嚴格白名單欄位、移除控制字元與任何路徑。"""
    src = data if isinstance(data, dict) else {}
    raw_groups = src.get("groups")
    cleaned: List[Dict[str, Any]] = []
    if isinstance(raw_groups, list):
        for g in raw_groups[:200]:
            if not isinstance(g, dict):
                continue
            raw_entries = g.get("entries")
            entries_clean: List[str] = []
            if isinstance(raw_entries, list):
                for e in raw_entries[:MAX_GLOSSARY_ENTRIES_BATCH]:
                    ce = _sanitize_no_sensitive_or_path(e, MAX_GLOSSARY_ENTRY_LEN, replace_path_with="")
                    if ce:
                        entries_clean.append(ce)
            cnt = _safe_nonneg_int(g.get("entry_count"), default=len(entries_clean), min_val=len(entries_clean))
            cleaned.append(
                {
                    "category": _sanitize_no_sensitive_or_path(g.get("category"), 120, replace_path_with=""),
                    "name": _sanitize_no_sensitive_or_path(g.get("name"), 100, replace_path_with=""),
                    "parent": _sanitize_no_sensitive_or_path(g.get("parent"), 100, replace_path_with=""),
                    "scope": _clean_text_strict(g.get("scope"), 32),
                    "enabled": bool(g.get("enabled", True)),
                    "entry_count": cnt,
                    "entries": entries_clean,
                }
            )
    return {
        "ok": True,
        "count": len(cleaned),
        "groups": cleaned,
    }


def _sanitize_glossary_edit_payload(data: Any) -> Dict[str, Any]:
    """清洗 POST /api/glossary/edit 回傳摘要。"""
    src = data if isinstance(data, dict) else {}
    raw_entries = src.get("entries")
    entries_clean: List[str] = []
    if isinstance(raw_entries, list):
        for e in raw_entries[:MAX_GLOSSARY_ENTRIES_BATCH]:
            ce = _sanitize_no_sensitive_or_path(e, MAX_GLOSSARY_ENTRY_LEN, replace_path_with="")
            if ce:
                entries_clean.append(ce)
    return {
        "ok": bool(src.get("ok", True)),
        "action": _clean_text_strict(src.get("action"), 20),
        "category": _sanitize_no_sensitive_or_path(src.get("category"), 120, replace_path_with=""),
        "added_count": _safe_nonneg_int(src.get("added_count"), default=0, min_val=0),
        "total_entries": _safe_nonneg_int(src.get("total_entries"), default=len(entries_clean), min_val=len(entries_clean)),
        "entries": entries_clean,
    }


def _sanitize_streamer_memory_payload(data: Any) -> Dict[str, Any]:
    """清洗 GET /api/streamer_memory 與 POST /api/streamer_memory/update 回傳（零磁碟路徑）。"""
    src = data if isinstance(data, dict) else {}
    if "streamers" in src and isinstance(src.get("streamers"), list) and "streamer" not in src:
        names = [
            _sanitize_no_sensitive_or_path(n, MAX_STREAMER_LEN, replace_path_with="")
            for n in src["streamers"][:200]
            if _sanitize_no_sensitive_or_path(n, MAX_STREAMER_LEN, replace_path_with="")
        ]
        return {"ok": True, "count": len(names), "streamers": names}

    raw_top = src.get("top_terms")
    top_terms = [
        _sanitize_no_sensitive_or_path(t_item, 60, replace_path_with="")
        for t_item in (raw_top if isinstance(raw_top, list) else [])[:40]
        if _sanitize_no_sensitive_or_path(t_item, 60, replace_path_with="")
    ]
    raw_counts = src.get("term_counts")
    term_counts: Dict[str, int] = {}
    if isinstance(raw_counts, dict):
        for k, v in list(raw_counts.items())[:60]:
            ck = _sanitize_no_sensitive_or_path(k, 60, replace_path_with="")
            if ck:
                term_counts[ck] = _safe_nonneg_int(v, default=0, min_val=0)
    pos_clips: List[Dict[str, Any]] = []
    if isinstance(src.get("positive_clips"), list):
        for c in src["positive_clips"][:20]:
            if isinstance(c, dict):
                pos_clips.append(
                    {
                        "title": _sanitize_no_sensitive_or_path(c.get("title"), 100, replace_path_with=""),
                        "summary": _sanitize_no_sensitive_or_path(c.get("summary"), 160, replace_path_with=""),
                        "duration": _safe_nonneg_int(c.get("duration"), default=0, min_val=0),
                    }
                )
    neg_clips: List[Dict[str, Any]] = []
    if isinstance(src.get("negative_clips"), list):
        for c in src["negative_clips"][:20]:
            if isinstance(c, dict):
                neg_clips.append(
                    {
                        "title": _sanitize_no_sensitive_or_path(c.get("title"), 100, replace_path_with=""),
                        "summary": _sanitize_no_sensitive_or_path(c.get("summary"), 160, replace_path_with=""),
                    }
                )
    cal_raw = src.get("trim_calibration")
    cal_clean: Optional[Dict[str, Any]] = None
    if isinstance(cal_raw, dict):
        cal_clean = {
            "start_delta": _safe_finite_float(cal_raw.get("start_delta"), default=0.0),
            "end_delta": _safe_finite_float(cal_raw.get("end_delta"), default=0.0),
            "sample_count": _safe_nonneg_int(cal_raw.get("sample_count"), default=0, min_val=0),
        }
    out: Dict[str, Any] = {
        "ok": bool(src.get("ok", True)),
        "streamer": _sanitize_no_sensitive_or_path(src.get("streamer"), MAX_STREAMER_LEN, replace_path_with=""),
        "custom_notes": _sanitize_no_sensitive_or_path(src.get("custom_notes"), 2000, replace_path_with=""),
        "top_terms": top_terms,
        "term_counts": term_counts,
        "positive_clips": pos_clips,
        "negative_clips": neg_clips,
        "trim_sample_count": _safe_nonneg_int(src.get("trim_sample_count"), default=0, min_val=0),
        "trim_calibration": cal_clean,
    }
    if src.get("action"):
        out["action"] = _clean_text_strict(src.get("action"), 20)
    return out


def _sanitize_relay_or_collab_payload(data: Any) -> Dict[str, Any]:
    """清洗 POST /api/schedules/relay_or_collab 回傳摘要（絕不含實體磁碟路徑）。"""
    src = data if isinstance(data, dict) else {}
    proj = src.get("project") if isinstance(src.get("project"), dict) else {}
    raw_members = proj.get("members") if isinstance(proj.get("members"), list) else []
    cleaned_members: List[Dict[str, Any]] = []
    for m in raw_members[:MAX_PROJECT_MEMBERS]:
        if not isinstance(m, dict):
            continue
        m_url = _sanitize_no_sensitive_or_path(m.get("url"), MAX_SOURCE_URL_LEN, replace_path_with="")
        if m_url and not m_url.lower().startswith(("http://", "https://")):
            m_url = ""
        cleaned_members.append(
            {
                "id": _clean_text_strict(m.get("id"), 64),
                "name": _sanitize_no_sensitive_or_path(m.get("name"), MAX_STREAMER_LEN, replace_path_with=""),
                "url": m_url,
                "order": _safe_nonneg_int(m.get("order"), default=0, min_val=0),
                "role": _clean_text_strict(m.get("role"), 40),
                "start_time": _clean_text_strict(m.get("start_time"), 64),
                "status": _clean_text_strict(m.get("status"), 40),
            }
        )
    proj_out: Dict[str, Any] = {
        "id": _clean_text_strict(proj.get("id"), 64),
        "title": _sanitize_no_sensitive_or_path(proj.get("title"), 120, replace_path_with=""),
        "project_type": _clean_text_strict(proj.get("project_type"), 20),
        "member_count": len(cleaned_members),
        "members": cleaned_members,
    }
    if proj.get("anchor_item_id"):
        proj_out["anchor_item_id"] = _clean_text_strict(proj.get("anchor_item_id"), 64)
    if proj.get("folder_name"):
        fn = _sanitize_no_sensitive_or_path(proj.get("folder_name"), 100, replace_path_with="")
        proj_out["folder_name"] = os.path.basename(fn.replace("\\", "/")) if fn else ""

    out: Dict[str, Any] = {
        "ok": bool(src.get("ok", True)),
        "mode": _clean_text_strict(src.get("mode"), 20),
        "project": proj_out,
        "message": _sanitize_no_sensitive_or_path(src.get("message"), 300, replace_path_with=""),
    }
    if src.get("local_only"):
        out["local_only"] = True
    warn = _sanitize_no_sensitive_or_path(src.get("local_only_warning"), 300, replace_path_with="")
    if warn:
        out["local_only_warning"] = warn
    return out


def _sanitize_library_payload(data: Any, max_items: int = MAX_LIBRARY_LIMIT) -> Dict[str, Any]:
    """清洗 /api/library 回傳：嚴格白名單摘要欄位、截斷長度、移除控制字元與任何本機硬碟路徑。"""
    src = data if isinstance(data, dict) else {}
    raw_items = src.get("items")
    cleaned: List[Dict[str, Any]] = []
    cap = _safe_nonneg_int(max_items, default=MAX_LIBRARY_LIMIT, min_val=1, max_val=MAX_LIBRARY_LIMIT)
    if isinstance(raw_items, list):
        for it in raw_items[:cap]:
            if not isinstance(it, dict):
                continue
            raw_url = _sanitize_no_sensitive_or_path(it.get("source_url"), MAX_SOURCE_URL_LEN, replace_path_with="")
            if raw_url and not raw_url.lower().startswith(("http://", "https://")):
                raw_url = ""
            raw_kind = _clean_text_strict(it.get("kind"), 32).lower()
            kind = raw_kind if raw_kind in VALID_LIBRARY_KINDS else "vod"
            seg_cnt = _safe_nonneg_int(it.get("segment_count"), default=0, min_val=0)
            clip_cnt = _safe_nonneg_int(it.get("clip_count"), default=0, min_val=0)
            cleaned.append(
                {
                    "stream_key": _sanitize_no_sensitive_or_path(it.get("stream_key"), MAX_STREAM_KEY_LEN, replace_path_with=""),
                    "title": _sanitize_no_sensitive_or_path(it.get("title"), MAX_TITLE_LEN, replace_path_with=""),
                    "streamer": _sanitize_no_sensitive_or_path(it.get("streamer"), MAX_STREAMER_LEN, replace_path_with=""),
                    "source_url": raw_url,
                    "date": _clean_text_strict(it.get("date"), 32),
                    "kind": kind,
                    "segment_count": seg_cnt,
                    "clip_count": clip_cnt,
                }
            )
    total = _safe_nonneg_int(src.get("total"), default=len(cleaned), min_val=len(cleaned))
    return {
        "ok": True,
        "count": len(cleaned),
        "total": total,
        "items": cleaned,
    }


def _sanitize_env_status_payload(data: Any) -> Dict[str, Any]:
    """清洗 /api/env_status 回傳：嚴格去敏感化（遮罩本機路徑、API Key、Token、Webhook ID）。"""
    src = data if isinstance(data, dict) else {}
    raw_items = src.get("items")
    cleaned: List[Dict[str, Any]] = []
    if isinstance(raw_items, list):
        for it in raw_items[:50]:
            if not isinstance(it, dict):
                continue
            raw_status = _clean_text_strict(it.get("status"), 20).lower()
            if raw_status == "error":
                norm_status = "missing"
            elif raw_status in ("ok", "warn", "missing"):
                norm_status = raw_status
            else:
                norm_status = "warn"
            raw_target = _clean_text_strict(it.get("install_target"), 64).lower()
            valid_target = raw_target if raw_target in VALID_ENV_INSTALL_COMPONENTS else ""
            installable = bool(it.get("installable")) and bool(valid_target)
            cleaned.append(
                {
                    "id": _clean_text_strict(it.get("id"), 64),
                    "name": _sanitize_no_sensitive_or_path(it.get("name"), 120),
                    "group": _clean_text_strict(it.get("group"), 20) or "optional",
                    "status": norm_status,
                    "detail": _sanitize_no_sensitive_or_path(it.get("detail"), 500),
                    "version": _sanitize_no_sensitive_or_path(it.get("version"), 100),
                    "installable": installable,
                    "install_target": valid_target if installable else "",
                }
            )
    return {
        "ok": True,
        "local_only": bool(src.get("local_only", False)),
        "has_required_missing": bool(src.get("has_required_missing", False)),
        "os_info": _sanitize_no_sensitive_or_path(src.get("os_info"), 120),
        "python_version": _sanitize_no_sensitive_or_path(src.get("python_version"), 40),
        "winget_available": bool(src.get("winget_available", False)),
        "install_whitelist": list(VALID_ENV_INSTALL_COMPONENTS),
        "count": len(cleaned),
        "items": cleaned,
    }


def _sanitize_env_install_payload(data: Any, fallback_component: str = "") -> Dict[str, Any]:
    """清洗 /api/env_install 回傳摘要（去除敏感路徑與 Token）。"""
    src = data if isinstance(data, dict) else {}
    comp = _clean_text_strict(src.get("component") or fallback_component, 64).lower()
    if comp not in VALID_ENV_INSTALL_COMPONENTS:
        comp = fallback_component if fallback_component in VALID_ENV_INSTALL_COMPONENTS else ""
    return {
        "ok": bool(src.get("ok", False)),
        "component": comp,
        "status": _clean_text_strict(src.get("status"), 40) or ("installed" if src.get("ok") else "failed"),
        "message": _sanitize_no_sensitive_or_path(src.get("message") or src.get("error"), 300),
    }


def _sanitize_highlights_payload(data: Any) -> Dict[str, Any]:
    """清洗 /api/highlights 回傳：嚴格欄位白名單、有限數值轉換、移除控制字元與敏感路徑。"""
    src = data if isinstance(data, dict) else {}
    raw_items = src.get("highlights")
    items: List[Dict[str, Any]] = []
    if isinstance(raw_items, list):
        for seq_idx, it in enumerate(raw_items[:MAX_HIGHLIGHT_ITEMS], start=1):
            if not isinstance(it, dict):
                continue
            s_val = _safe_finite_float(it.get("start_sec"), default=0.0, min_val=0.0, ndigits=2)
            e_val = _safe_finite_float(it.get("end_sec"), default=s_val, min_val=s_val, ndigits=2)
            items.append(
                {
                    "index": _safe_nonneg_int(it.get("index"), default=seq_idx, min_val=1),
                    "start_sec": s_val,
                    "end_sec": e_val,
                    "start_time": _clean_text_strict(it.get("start_time"), 32),
                    "end_time": _clean_text_strict(it.get("end_time"), 32),
                    "title": _sanitize_no_sensitive_or_path(it.get("title"), MAX_TITLE_LEN, replace_path_with=""),
                    "reason": _sanitize_no_sensitive_or_path(it.get("reason"), MAX_HIGHLIGHT_REASON_LEN, replace_path_with=""),
                    "selected": bool(it.get("selected", True)),
                }
            )
    title_clean = _sanitize_no_sensitive_or_path(src.get("title"), MAX_TITLE_LEN, replace_path_with="")
    hl_title_raw = src.get("highlights_title")
    hl_title_clean = _sanitize_no_sensitive_or_path(
        hl_title_raw if hl_title_raw is not None else title_clean,
        MAX_TITLE_LEN,
        replace_path_with="",
    )
    hl_stream_key = _clean_text_strict(src.get("highlights_stream_key"), MAX_STREAM_KEY_LEN)
    active_task_key = _clean_text_strict(src.get("active_task_stream_key"), MAX_STREAM_KEY_LEN)
    if "highlights_match_active_task" in src and isinstance(src.get("highlights_match_active_task"), bool):
        match_active = bool(src["highlights_match_active_task"])
    else:
        match_active = (not active_task_key) or (bool(hl_stream_key) and hl_stream_key == active_task_key)
    return {
        "ok": bool(src.get("ok", True)),
        "title": title_clean,
        "url": _sanitize_no_sensitive_or_path(src.get("url"), 2048, replace_path_with=""),
        "highlights_stream_key": hl_stream_key,
        "highlights_title": hl_title_clean,
        "active_task_stream_key": active_task_key,
        "highlights_match_active_task": match_active,
        "highlights": items,
        "count": len(items),
    }


def _sanitize_status_payload(data: Any, token: str = "") -> Dict[str, Any]:
    """清洗 /api/status 回傳，並保證場次對照白名單欄位型別與去敏感化一致。"""
    cleaned = _sanitize_recursive_payload(data, token)
    if not isinstance(cleaned, dict):
        cleaned = {"ok": True}
    src = data if isinstance(data, dict) else {}
    hl_stream_key = _clean_text_strict(src.get("highlights_stream_key"), MAX_STREAM_KEY_LEN)
    hl_title = _sanitize_no_sensitive_or_path(src.get("highlights_title"), MAX_TITLE_LEN, replace_path_with="")
    active_task_key = _clean_text_strict(src.get("active_task_stream_key"), MAX_STREAM_KEY_LEN)
    if "highlights_match_active_task" in src and isinstance(src.get("highlights_match_active_task"), bool):
        match_active = bool(src["highlights_match_active_task"])
    else:
        match_active = (not active_task_key) or (bool(hl_stream_key) and hl_stream_key == active_task_key)
    cleaned["highlights_stream_key"] = hl_stream_key
    cleaned["highlights_title"] = hl_title
    cleaned["active_task_stream_key"] = active_task_key
    cleaned["highlights_match_active_task"] = match_active
    return cleaned


def _resolve_launch_command(project_root: Optional[Path] = None) -> Optional[List[str]]:
    """嚴格白名單解析本機 VTPulse 啟動指令（禁止 .bat、禁止 symlink、不接受任何外部參數）。"""
    root = Path(project_root).resolve() if project_root is not None else Path(__file__).resolve().parent
    exe_candidate = root / "VTPulse.exe"
    try:
        if exe_candidate.is_file() and not exe_candidate.is_symlink():
            if exe_candidate.suffix.lower() not in _DISALLOWED_LAUNCH_SUFFIXES:
                return [str(exe_candidate)]
    except OSError:
        pass

    converter_py = root / "converter.py"
    try:
        if not converter_py.is_file() or converter_py.is_symlink():
            return None
    except OSError:
        return None

    py_candidates: List[Path] = [
        root / ".venv" / "Scripts" / "pythonw.exe",
    ]
    if sys.executable:
        try:
            sys_py = Path(sys.executable).resolve()
            py_candidates.append(sys_py.parent / "pythonw.exe")
            py_candidates.append(sys_py)
        except OSError:
            pass

    for py_bin in py_candidates:
        try:
            if not py_bin.is_file() or py_bin.is_symlink():
                continue
            if py_bin.suffix.lower() in _DISALLOWED_LAUNCH_SUFFIXES:
                continue
            return [str(py_bin), str(converter_py)]
        except OSError:
            continue
    return None


def _spawn_vtpulse_app(cmd: List[str], cwd: Path) -> None:
    """以背景獨立行程安全啟動 VTPulse（強制 shell=False、全 DEVNULL 避免繼承 MCP stdio 管線卡死）。"""
    if not cmd:
        raise RuntimeError("No whitelisted VTPulse launch target was found.")
    first_suffix = Path(cmd[0]).suffix.lower()
    if first_suffix in _DISALLOWED_LAUNCH_SUFFIXES:
        raise RuntimeError("Refusing to launch batch or script target.")
    popen_kwargs: Dict[str, Any] = {
        "cwd": str(cwd),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        "shell": False,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
    else:
        popen_kwargs["start_new_session"] = True
    subprocess.Popen(cmd, **popen_kwargs)


def _sanitize_channels_payload(data: Any) -> Dict[str, Any]:
    """清洗 /api/channels 回傳：移除控制字元、截斷名稱與網址，嚴格白名單欄位避免洩漏本機路徑。"""
    src = data if isinstance(data, dict) else {}
    raw_channels = src.get("channels")
    cleaned: List[Dict[str, Any]] = []
    if isinstance(raw_channels, list):
        for ch in raw_channels[:MAX_CHANNEL_LIST_ITEMS]:
            if not isinstance(ch, dict):
                continue
            raw_aliases = ch.get("aliases")
            aliases_clean: List[str] = []
            if isinstance(raw_aliases, list):
                for a in raw_aliases[:MAX_CHANNEL_ALIASES]:
                    ca = _sanitize_no_sensitive_or_path(a, MAX_CHANNEL_NAME_LEN, replace_path_with="")
                    if ca:
                        aliases_clean.append(ca)
            raw_sources = ch.get("sources")
            sources_clean: List[str] = []
            if isinstance(raw_sources, list):
                for s in raw_sources[:5]:
                    cs = _clean_text_strict(s, 30)
                    if cs:
                        sources_clean.append(cs)
            entry: Dict[str, Any] = {
                "name": _sanitize_no_sensitive_or_path(ch.get("name"), MAX_CHANNEL_NAME_LEN, replace_path_with=""),
                "channel_url": _sanitize_no_sensitive_or_path(ch.get("channel_url"), MAX_CHANNEL_URL_LEN, replace_path_with=""),
                "aliases": aliases_clean,
            }
            if sources_clean:
                entry["sources"] = sources_clean
            cleaned.append(entry)
    return {
        "ok": True,
        "count": len(cleaned),
        "channels": cleaned,
    }


def _sanitize_probe_channel_payload(data: Any) -> Dict[str, Any]:
    """清洗 /api/probe_channel 回傳：移除控制字元、截斷外部直播標題至 200 字並限制 20 筆，降低提示詞注入風險。"""
    src = data if isinstance(data, dict) else {}
    raw_items = src.get("items")
    items_clean: List[Dict[str, Any]] = []
    if isinstance(raw_items, list):
        for it in raw_items[:MAX_PROBE_ITEMS]:
            if not isinstance(it, dict):
                continue
            sched_ts = _safe_finite_float(it.get("scheduled_start_ts"), default=0.0, min_val=0.0)
            items_clean.append(
                {
                    "title": _sanitize_no_sensitive_or_path(it.get("title"), MAX_TITLE_LEN, replace_path_with=""),
                    "status": _clean_text_strict(it.get("status"), 30),
                    "scheduled_start_ts": sched_ts,
                    "scheduled_start_time": _clean_text_strict(it.get("scheduled_start_time"), 64),
                    "url": _sanitize_no_sensitive_or_path(it.get("url"), MAX_CHANNEL_URL_LEN, replace_path_with=""),
                }
            )
    def _clean_video_list(raw: Any, cap: int) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        if isinstance(raw, list):
            for v in raw[:cap]:
                if not isinstance(v, dict):
                    continue
                out.append(
                    {
                        "video_id": _clean_text_strict(v.get("video_id"), 40),
                        "stream_key": _sanitize_no_sensitive_or_path(v.get("stream_key"), MAX_STREAM_KEY_LEN, replace_path_with=""),
                        "title": _sanitize_no_sensitive_or_path(v.get("title"), MAX_TITLE_LEN, replace_path_with=""),
                        "url": _sanitize_no_sensitive_or_path(v.get("url"), MAX_CHANNEL_URL_LEN, replace_path_with=""),
                        "duration_text": _clean_text_strict(v.get("duration_text"), 20),
                        "published_text": _clean_text_strict(v.get("published_text"), 60),
                        "status": _clean_text_strict(v.get("status"), 30),
                    }
                )
        return out

    return {
        "ok": bool(src.get("ok", True)),
        "channel_name": _sanitize_no_sensitive_or_path(src.get("channel_name"), MAX_CHANNEL_NAME_LEN, replace_path_with=""),
        "channel_url": _sanitize_no_sensitive_or_path(src.get("channel_url"), MAX_CHANNEL_URL_LEN, replace_path_with=""),
        "resolved_from": _clean_text_strict(src.get("resolved_from"), 30),
        "count": len(items_clean),
        "items": items_clean,
        "recent_vods": _clean_video_list(src.get("recent_vods"), 50),
        "matched_videos": _clean_video_list(src.get("matched_videos"), 30),
    }


def _sanitize_schedule_payload(data: Any) -> Dict[str, Any]:
    """清洗 /api/schedule_live 回傳摘要。"""
    src = data if isinstance(data, dict) else {}
    sched = src.get("schedule") if isinstance(src.get("schedule"), dict) else src
    out: Dict[str, Any] = {
        "ok": bool(src.get("ok", True)),
        "schedule": {
            "id": _clean_text_strict(sched.get("id"), 64),
            "url": _sanitize_no_sensitive_or_path(sched.get("url"), MAX_CHANNEL_URL_LEN, replace_path_with=""),
            "mode": _clean_text_strict(sched.get("mode"), 40),
            "status": _clean_text_strict(sched.get("status"), 40),
            "title": _sanitize_no_sensitive_or_path(sched.get("title"), MAX_TITLE_LEN, replace_path_with=""),
            "streamer": _sanitize_no_sensitive_or_path(sched.get("streamer"), MAX_CHANNEL_NAME_LEN, replace_path_with=""),
            "quality": _clean_text_strict(sched.get("quality"), 30),
            "category": _sanitize_no_sensitive_or_path(sched.get("category"), MAX_CHANNEL_NAME_LEN, replace_path_with=""),
            "scheduled_start_ts": _safe_finite_float(sched.get("scheduled_start_ts"), default=0.0, min_val=0.0),
            "scheduled_start_time": _clean_text_strict(sched.get("scheduled_start_time"), 64),
            "window_end_ts": _safe_finite_float(sched.get("window_end_ts"), default=0.0, min_val=0.0),
            "window_end_time": _clean_text_strict(sched.get("window_end_time"), 64),
        },
    }
    if src.get("local_only"):
        out["local_only"] = True
    warn = _sanitize_no_sensitive_or_path(src.get("local_only_warning"), 300, replace_path_with="")
    if warn:
        out["local_only_warning"] = warn
    return out


def _sanitize_relay_evidence(raw_ev: Any) -> Dict[str, Any]:
    """清洗磁碟實測下載證據（嚴格白名單，絕不暴露任何本機磁碟路徑）。"""
    ev = raw_ev if isinstance(raw_ev, dict) else {}
    sb = _safe_nonneg_int(ev.get("size_bytes"), default=0, min_val=0)
    sm = _safe_finite_float(
        ev.get("size_mb") if ev.get("size_mb") is not None else (sb / (1024.0 * 1024.0)),
        default=0.0,
        min_val=0.0,
        ndigits=2,
    )
    streak = _safe_nonneg_int(ev.get("missing_streak"), default=0, min_val=0)
    return {
        "file_observed": bool(ev.get("file_observed", False)),
        "active_temp_file": bool(ev.get("active_temp_file", False)),
        "size_bytes": sb,
        "size_mb": sm,
        "size_growing": bool(ev.get("size_growing", False)),
        "last_observed_at": _clean_text_strict(ev.get("last_observed_at"), 64),
        "download_history_matched": bool(ev.get("download_history_matched", False)),
        "has_active_download": bool(ev.get("has_active_download", False)),
        "missing_streak": streak,
        "diagnosis": _clean_text_strict(ev.get("diagnosis"), 60),
    }


def _sanitize_relay_job(raw_job: Any) -> Dict[str, Any]:
    """清洗單筆自動接力管線作業摘要（去敏感化、零本機磁碟路徑）。"""
    job = raw_job if isinstance(raw_job, dict) else {}
    raw_items = job.get("items")
    clean_items: List[Dict[str, Any]] = []
    if isinstance(raw_items, list):
        for it in raw_items[:MAX_RELAY_STREAM_KEYS]:
            if not isinstance(it, dict):
                continue
            prog = _safe_finite_float(it.get("progress"), default=0.0, min_val=0.0, max_val=100.0, ndigits=1)
            raw_hits = it.get("search_hits")
            clean_hits: List[Dict[str, Any]] = []
            if isinstance(raw_hits, list):
                for h in raw_hits[:50]:
                    if not isinstance(h, dict):
                        continue
                    hs = _safe_finite_float(h.get("start_sec"), default=0.0, min_val=0.0, ndigits=2)
                    he = _safe_finite_float(h.get("end_sec"), default=hs, min_val=hs, ndigits=2)
                    clean_hits.append(
                        {
                            "stream_key": _sanitize_no_sensitive_or_path(h.get("stream_key"), MAX_STREAM_KEY_LEN, replace_path_with=""),
                            "title": _sanitize_no_sensitive_or_path(h.get("title"), MAX_TITLE_LEN, replace_path_with=""),
                            "streamer": _sanitize_no_sensitive_or_path(h.get("streamer"), MAX_STREAMER_LEN, replace_path_with=""),
                            "start_sec": hs,
                            "end_sec": he,
                            "source": "chat" if _clean_text_strict(h.get("source"), 20).lower() == "chat" else "subtitle",
                            "text": _sanitize_no_sensitive_or_path(h.get("text"), MAX_SEARCH_TEXT_LEN, replace_path_with=""),
                        }
                    )
            clean_items.append(
                {
                    "stream_key": _sanitize_no_sensitive_or_path(it.get("stream_key"), MAX_STREAM_KEY_LEN, replace_path_with=""),
                    "status": _clean_text_strict(it.get("status"), 40),
                    "progress": prog,
                    "error": _sanitize_no_sensitive_or_path(it.get("error"), 240, replace_path_with=""),
                    "note": _sanitize_no_sensitive_or_path(it.get("note"), 240, replace_path_with=""),
                    "deduped": bool(it.get("deduped", False)),
                    "evidence": _sanitize_relay_evidence(it.get("evidence")),
                    "search_hits": clean_hits,
                }
            )
    overall_prog = _safe_finite_float(job.get("progress"), default=0.0, min_val=0.0, max_val=100.0, ndigits=1)
    return {
        "job_id": _clean_text_strict(job.get("job_id"), 64),
        "status": _clean_text_strict(job.get("status"), 40),
        "progress": overall_prog,
        "glossary_category": _sanitize_no_sensitive_or_path(job.get("glossary_category"), 120, replace_path_with=""),
        "diarize_enabled": bool(job.get("diarize_enabled", False)),
        "search_query": _sanitize_no_sensitive_or_path(job.get("search_query"), MAX_TITLE_LEN, replace_path_with=""),
        "on_error": "stop" if _clean_text_strict(job.get("on_error"), 20).lower() == "stop" else "continue",
        "items": clean_items,
    }


def _sanitize_relay_status_payload(data: Any) -> Dict[str, Any]:
    """清洗 GET /api/relay/status 回傳（支援單一 job_id 或最近任務摘要）。"""
    src = data if isinstance(data, dict) else {}
    if isinstance(src.get("job"), dict):
        return {
            "ok": bool(src.get("ok", True)),
            "job": _sanitize_relay_job(src.get("job")),
        }
    raw_jobs = src.get("jobs")
    clean_jobs: List[Dict[str, Any]] = []
    if isinstance(raw_jobs, list):
        for j in raw_jobs[:10]:
            if isinstance(j, dict):
                clean_jobs.append(_sanitize_relay_job(j))
    latest = _sanitize_relay_job(src.get("latest_job")) if isinstance(src.get("latest_job"), dict) else (clean_jobs[0] if clean_jobs else None)
    return {
        "ok": bool(src.get("ok", True)),
        "count": len(clean_jobs),
        "latest_job": latest,
        "jobs": clean_jobs,
    }


def _sanitize_relay_start_payload(data: Any) -> Dict[str, Any]:
    src = data if isinstance(data, dict) else {}
    out: Dict[str, Any] = {
        "ok": bool(src.get("ok", True)),
        "job_id": _clean_text_strict(src.get("job_id"), 64),
        "status": _clean_text_strict(src.get("status"), 40),
        "job": _sanitize_relay_job(src.get("job")),
        "message": _sanitize_no_sensitive_or_path(src.get("message"), 300, replace_path_with=""),
    }
    if src.get("local_only"):
        out["local_only"] = True
    return out


def _sanitize_relay_cancel_payload(data: Any) -> Dict[str, Any]:
    src = data if isinstance(data, dict) else {}
    cancelled_cnt = _safe_nonneg_int(src.get("cancelled_items"), default=0, min_val=0)
    return {
        "ok": bool(src.get("ok", True)),
        "cancelled_items": cancelled_cnt,
        "job": _sanitize_relay_job(src.get("job")),
        "message": _sanitize_no_sensitive_or_path(src.get("message"), 300, replace_path_with=""),
    }


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """嚴格禁止所有 3xx HTTP 重導向，防止跳出 127.0.0.1 並外洩 X-Clipper-Token。"""

    def _block_redirect(self, req: Any, fp: Any, code: int, msg: str, headers: Any) -> Any:
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass
        raise urllib.error.HTTPError(
            req.full_url,
            int(code),
            "Redirect blocked for local bridge",
            headers,
            None,
        )

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        return self._block_redirect(req, fp, code, msg, headers)

    def http_error_302(self, req: Any, fp: Any, code: int, msg: str, headers: Any) -> Any:
        return self._block_redirect(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


class BridgeClient:
    """動態讀取 bridge_config.json 並強制僅連線至 127.0.0.1 的本機橋接客戶端。"""

    def __init__(
        self,
        config_path: Optional[Path] = None,
        timeout_sec: float = BRIDGE_TIMEOUT_SEC,
    ) -> None:
        self.config_path = Path(config_path) if config_path is not None else _default_bridge_config_path()
        self.timeout_sec = _clamp_timeout_sec(timeout_sec)
        self._cached_sig: Optional[Tuple[int, int]] = None
        self._cached_port: int = DEFAULT_BRIDGE_PORT
        self._cached_token: str = ""
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirectHandler(),
        )

    def load_config(self) -> Tuple[int, str]:
        """動態讀取最新 port 與 token；檔案異動時自動重讀（拒 Symlink、限 64 KB、支援 UTF-8 BOM 與 Windows 暫態重試）。"""
        try:
            if self.config_path.is_symlink():
                raise RuntimeError("Refusing to read bridge_config.json via symbolic link.")
            if not self.config_path.is_file():
                raise RuntimeError(
                    "VTPulse local bridge pairing file (bridge_config.json) not found. "
                    "Please start VTPulse and make sure Local Bridge is enabled."
                )
            st = self.config_path.stat()
        except RuntimeError:
            raise
        except OSError as exc:
            raise RuntimeError("Failed to access bridge_config.json.") from exc

        if int(st.st_size) > MAX_BRIDGE_CONFIG_BYTES:
            raise RuntimeError("bridge_config.json exceeds maximum allowed size (64 KB).")

        sig = (int(st.st_mtime_ns), int(st.st_size))
        if self._cached_sig != sig:
            raw_bytes: Optional[bytes] = None
            last_os_err: Optional[OSError] = None
            for attempt in range(3):
                try:
                    if self.config_path.is_symlink():
                        raise RuntimeError("Refusing to read bridge_config.json via symbolic link.")
                    with open(self.config_path, "rb") as fh:
                        raw_bytes = fh.read(MAX_BRIDGE_CONFIG_BYTES + 1)
                    last_os_err = None
                    break
                except RuntimeError:
                    raise
                except PermissionError as exc:
                    last_os_err = exc
                    if attempt < 2:
                        time.sleep(0.02)
                except OSError as exc:
                    last_os_err = exc
                    break
            if last_os_err is not None or raw_bytes is None:
                raise RuntimeError("Failed to read bridge_config.json.") from last_os_err
            if len(raw_bytes) > MAX_BRIDGE_CONFIG_BYTES:
                raise RuntimeError("bridge_config.json exceeds maximum allowed size (64 KB).")
            try:
                raw = json.loads(raw_bytes.decode("utf-8-sig"))
            except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError) as exc:
                raise RuntimeError("Failed to parse bridge_config.json (invalid JSON).") from exc
            if not isinstance(raw, dict):
                raise RuntimeError("Invalid bridge_config.json format (expected JSON object).")
            raw_port = raw.get("port", DEFAULT_BRIDGE_PORT)
            if isinstance(raw_port, bool):
                raise RuntimeError("Invalid port in bridge_config.json.")
            try:
                port = int(raw_port)
            except (TypeError, ValueError) as exc:
                raise RuntimeError("Invalid port in bridge_config.json.") from exc
            if not (1024 <= port <= 65535):
                raise RuntimeError("Port in bridge_config.json must be between 1024 and 65535.")
            raw_token = raw.get("token")
            if not isinstance(raw_token, str):
                raise RuntimeError("Missing valid local bridge token in bridge_config.json. Please restart VTPulse.")
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_token):
                raise RuntimeError("Invalid local bridge token in bridge_config.json (control characters are forbidden).")
            token = raw_token.strip()
            if not token:
                raise RuntimeError("Missing valid local bridge token in bridge_config.json. Please restart VTPulse.")
            self._cached_port = port
            self._cached_token = token
            self._cached_sig = sig
        return self._cached_port, self._cached_token

    def request_json(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        timeout_sec: Optional[float] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        """強制只向 127.0.0.1 發送本機橋接 HTTP 請求，禁用重導向並遮罩任何可能外洩的 Token 與本機路徑。"""
        port, token = self.load_config()
        clean_path = "/" + str(path or "").lstrip("/")
        url = f"http://{BRIDGE_HOST}:{port}{clean_path}"
        headers = {
            "Accept": "application/json",
            "X-Clipper-Token": token,
            "Host": f"{BRIDGE_HOST}:{port}",
        }
        data: Optional[bytes] = None
        if payload is not None:
            try:
                data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            except (TypeError, ValueError, UnicodeEncodeError) as exc:
                safe_err = _sanitize_no_sensitive_or_path(_mask_token(str(exc), token), 300)
                raise RuntimeError(f"Failed to encode local bridge request payload: {safe_err}") from exc
            headers["Content-Type"] = "application/json; charset=utf-8"

        eff_timeout = _clamp_timeout_sec(timeout_sec, default=self.timeout_sec) if timeout_sec is not None else self.timeout_sec
        try:
            req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
            with self._opener.open(req, timeout=eff_timeout) as resp:
                raw_bytes = resp.read(MAX_BRIDGE_RESPONSE_BYTES + 1)
                status = int(resp.status)
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            try:
                if 300 <= status < 400:
                    raise RuntimeError(
                        f"VTPulse local bridge returned unexpected redirect (HTTP {status}); redirects are blocked."
                    ) from exc
                try:
                    raw_body = exc.read(65536).decode("utf-8", errors="replace")
                except Exception:
                    raw_body = ""
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            masked_body = _mask_token(raw_body, token)
            try:
                parsed_err = json.loads(masked_body) if masked_body.strip() else {"ok": False, "error": f"HTTP {status}"}
            except (json.JSONDecodeError, ValueError, RecursionError):
                safe_txt = _sanitize_no_sensitive_or_path(masked_body, 300)
                parsed_err = {"ok": False, "error": safe_txt or f"HTTP {status}"}
            if not isinstance(parsed_err, dict):
                safe_txt = _sanitize_no_sensitive_or_path(_mask_token(str(parsed_err), token), 300)
                parsed_err = {"ok": False, "error": safe_txt or f"HTTP {status}"}
            else:
                parsed_err = _sanitize_recursive_payload(parsed_err, token)
                if "error" in parsed_err:
                    parsed_err["error"] = _sanitize_no_sensitive_or_path(_mask_token(str(parsed_err["error"]), token), 600)
            return status, parsed_err
        except (
            ConnectionRefusedError,
            urllib.error.URLError,
            http.client.HTTPException,
            TimeoutError,
            OSError,
            ValueError,
            UnicodeEncodeError,
        ) as exc:
            safe_err = _sanitize_no_sensitive_or_path(_mask_token(str(exc), token), 300)
            raise RuntimeError(
                f"Unable to connect to local VTPulse bridge (127.0.0.1:{port}). "
                f"Please make sure VTPulse is running ({safe_err})."
            ) from exc

        if len(raw_bytes) > MAX_BRIDGE_RESPONSE_BYTES:
            raise RuntimeError("VTPulse local bridge response exceeded maximum allowed size (2 MB).")
        raw_body = raw_bytes.decode("utf-8", errors="replace")
        safe_body = _mask_token(raw_body, token)
        try:
            parsed = json.loads(safe_body) if safe_body.strip() else {}
        except (json.JSONDecodeError, ValueError, RecursionError) as exc:
            safe_snippet = _sanitize_no_sensitive_or_path(safe_body[:200], 160)
            raise RuntimeError(f"VTPulse local bridge returned non-JSON response: {safe_snippet}") from exc
        if not isinstance(parsed, dict):
            parsed = {"ok": True, "data": parsed}
        return status, parsed


class VTPulseMCPServer:
    """MCP stdio JSON-RPC 2.0 協定處理器與白名單工具路由。"""

    def __init__(
        self,
        bridge_client: BridgeClient,
        *,
        allow_stop: bool = False,
        allow_pipeline: bool = False,
    ) -> None:
        self.bridge = bridge_client
        self.allow_stop = bool(allow_stop)
        self.allow_pipeline = bool(allow_pipeline)

    def get_tool_definitions(self) -> List[Dict[str, Any]]:
        tools: List[Dict[str, Any]] = [
            {
                "name": "vtpulse_launch_app",
                "description": "安全喚醒本機 VTPulse 主程式（無須 --allow-pipeline）。會先檢查本機橋接是否已在運行（不重複開啟）；若尚未開啟則從本機白名單位置背景啟動並輪詢等待就緒。不接受任何路徑或外部命令參數，僅可選填 wait_sec（1~20 秒，預設 10 秒）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "wait_sec": {
                            "type": "number",
                            "minimum": 1,
                            "maximum": 20,
                            "default": 10.0,
                            "description": "啟動後等待本機橋接就緒的最長秒數（1.0 至 20.0，預設 10.0）。",
                        },
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "vtpulse_status",
                "description": "查詢 VTPulse 主程式連線狀態、介面語系、進行中直播側錄、Step 1 分析狀態與下載／分析排隊摘要（唯讀）。另含 highlights_stream_key、highlights_title、active_task_stream_key 與 highlights_match_active_task：當 highlights_match_active_task 為 false 時，代表分頁 1 目前候選清單仍屬於先前場次、剛排入的新場尚未產出結果。",
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
            },
            {
                "name": "vtpulse_get_highlights",
                "description": "唯讀查詢 VTPulse 目前分頁 1 已分析出的候選精華時間軸清單（含起訖時間、標題與摘要，不含金鑰或本機敏感路徑）。另回傳 highlights_stream_key、highlights_title、active_task_stream_key 與 highlights_match_active_task：當 highlights_match_active_task 為 false 時，代表目前清單屬於先前場次、新場尚未產出結果，切勿誤將舊場片段當成新場結果。",
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
            },
            {
                "name": "vtpulse_send_url",
                "description": "將單一公開影片或直播網址（僅允許 http/https）排入 VTPulse。支援 analyze_no_download（免下載完整影片原片，僅抓取彈幕／字幕／必要音訊並執行 Step 1 AI 精華時間分析，不自動切片）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "url": {
                            "type": "string",
                            "description": "公開影片或直播網址（僅支援 http:// 或 https://）。",
                        },
                        "action": {
                            "type": ["string", "null"],
                            "enum": ["download_video", "load_stream", "analyze_no_download", "download_media", None],
                            "default": "download_video",
                            "description": "處理動作：analyze_no_download（免下載完整影片原片，僅抓取彈幕／字幕／必要音訊並執行 Step 1 AI 精華時間分析，不自動切片）、download_video（直接下載影片／側錄）、load_stream（直播精華一條龍載入）、download_media（下載圖片／GIF）。",
                        },
                        "mode": {
                            "type": ["string", "null"],
                            "enum": ["direct", "configure", None],
                            "default": "direct",
                            "description": "執行模式：direct（背景直接排入）或 configure（開啟主畫面設定）。",
                        },
                        "title": {
                            "type": ["string", "null"],
                            "description": "選填標題提示（最多 200 字元，可省略或傳 null）。",
                        },
                    },
                    "required": ["url"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "vtpulse_send_range",
                "description": "將指定影片網址的起訖時間區間（秒數）排入 VTPulse 區間下載。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "url": {
                            "type": "string",
                            "description": "公開影片網址（僅支援 http:// 或 https://）。",
                        },
                        "start_sec": {
                            "type": "number",
                            "minimum": 0,
                            "description": "起始秒數（非負數）。",
                        },
                        "end_sec": {
                            "type": "number",
                            "exclusiveMinimum": 0,
                            "description": "結束秒數（必須大於 start_sec）。",
                        },
                        "action": {
                            "type": "string",
                            "enum": ["download_video", "load_stream"],
                            "default": "download_video",
                            "description": "處理動作（預設 download_video）。",
                        },
                        "mode": {
                            "type": "string",
                            "enum": ["direct", "configure"],
                            "default": "direct",
                            "description": "執行模式（預設 direct）。",
                        },
                        "note": {
                            "type": "string",
                            "description": "選填備註（最多 500 字元）。",
                        },
                    },
                    "required": ["url", "start_sec", "end_sec"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "vtpulse_send_urls_batch",
                "description": f"批次排入多筆公開影片／媒體網址至 VTPulse（僅允許 http/https，單次上限 {MAX_BATCH_URLS} 筆）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "urls": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                            "maxItems": MAX_BATCH_URLS,
                            "description": f"公開 http/https 網址清單（最多 {MAX_BATCH_URLS} 筆）。",
                        },
                        "action": {
                            "type": "string",
                            "enum": ["download_video", "download_media", "load_stream"],
                            "default": "download_video",
                            "description": "批次處理動作（預設 download_video）。",
                        },
                    },
                    "required": ["urls"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "vtpulse_add_marker",
                "description": "在 VTPulse 中新增看台時間點標記或起訖區間標記（僅允許 http/https 網址）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "url": {
                            "type": "string",
                            "description": "對應的公開影片或直播網址。",
                        },
                        "timestamp_sec": {
                            "type": "number",
                            "minimum": 0,
                            "description": "單點時間標記秒數（若提供 start_sec 與 end_sec 則可省略）。",
                        },
                        "start_sec": {
                            "type": "number",
                            "minimum": 0,
                            "description": "區間標記起始秒數（須與 end_sec 一併提供）。",
                        },
                        "end_sec": {
                            "type": "number",
                            "exclusiveMinimum": 0,
                            "description": "區間標記結束秒數（必須大於 start_sec）。",
                        },
                        "note": {
                            "type": "string",
                            "description": "選填標記備註（最多 500 字元）。",
                        },
                        "pre_sec": {
                            "type": "number",
                            "minimum": 0,
                            "description": "單點標記往前預留秒數（選填）。",
                        },
                        "post_sec": {
                            "type": "number",
                            "minimum": 0,
                            "description": "單點標記往後延伸秒數（選填）。",
                        },
                    },
                    "required": ["url"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "vtpulse_list_channels",
                "description": "唯讀查詢常剪主播清單（彙整本機主播別名簿、預約排程與本機直播庫中可辨識的主播名稱與頻道網址，上限 200 筆，支援關鍵字篩選）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": ["string", "null"],
                            "description": "選填關鍵字篩選（比對主播名稱、綽號或頻道網址）。",
                        },
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "vtpulse_save_channel",
                "description": "儲存或更新常剪主播的名稱、綽號清單與公開頻道網址至本機別名簿（僅允許公開 http/https 網址）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": MAX_CHANNEL_NAME_LEN,
                            "description": "主播名稱（必填，最多 100 字元）。",
                        },
                        "channel_url": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": MAX_CHANNEL_URL_LEN,
                            "description": "公開頻道網址（必填，僅支援 http:// 或 https://，最多 300 字元）。",
                        },
                        "aliases": {
                            "type": ["array", "null"],
                            "items": {"type": "string"},
                            "maxItems": MAX_CHANNEL_ALIASES,
                            "description": f"選填綽號清單（最多 {MAX_CHANNEL_ALIASES} 個）。",
                        },
                    },
                    "required": ["name", "channel_url"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "vtpulse_probe_channel",
                "description": "探測指定頻道的「直播中」、「即將開播的待機室」與「最新已結束直播存檔」（可直接輸入主播名稱／綽號或公開頻道網址）。不傳 query 時，一次回傳 items（直播中／待機室，上限 20 筆）與 recent_vods（最新已結束直播，預設 5 筆）；要往回找較早場次可調高 vod_limit（最多 50）。若使用者指定要找過往某個主題／遊戲／企劃的直播（例如「聖誕」「歌回」「Minecraft」），請直接傳入 query 搜尋該頻道歷史影片，從 matched_videos 挑出正確網址後，再與 vtpulse_list_library 比對或呼叫 vtpulse_send_url。唯讀工具，輸出已去敏感化，不含本機路徑或 Token。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "include_vods": {
                            "type": "boolean",
                            "description": "是否附上最新已結束直播（recent_vods），預設 true。",
                        },
                        "vod_limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 50,
                            "description": "回傳筆數上限：無 query 預設 5（最多 50）；有 query 預設 10（最多 30）。",
                        },
                        "query": {
                            "type": "string",
                            "maxLength": 100,
                            "description": "選填關鍵字：在該頻道內搜尋過往直播／影片，結果在 matched_videos（僅 YouTube 頻道）。",
                        },
                        "target": {
                            "type": "string",
                            "minLength": 1,
                            "description": "頻道網址或已儲存的主播名稱／綽號。",
                        },
                    },
                    "required": ["target"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "vtpulse_schedule_live",
                "description": "建立預約直播側錄或頻道時間窗排程並立即納入 VTPulse 背景輪詢（支援單場待機室網址或口頭主播名稱／頻道網址）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "url": {
                            "type": ["string", "null"],
                            "description": "單場待機室／直播公開網址（與 target 至少擇一提供）。",
                        },
                        "target": {
                            "type": ["string", "null"],
                            "description": "主播名稱／綽號或公開頻道網址（與 url 至少擇一提供）。",
                        },
                        "title": {
                            "type": ["string", "null"],
                            "description": "選填排程標題（最多 200 字元）。",
                        },
                        "start_time": {
                            "type": ["string", "null"],
                            "description": "選填預定開播時間（ISO-8601 或 YYYY-MM-DD HH:MM 本機時間）。",
                        },
                        "end_time": {
                            "type": ["string", "null"],
                            "description": "選填監控結束時間（供頻道時間窗使用，ISO-8601 或 YYYY-MM-DD HH:MM）。",
                        },
                        "quality": {
                            "type": ["string", "null"],
                            "enum": ["best", "1080p", "720p", "480p", "audio_only", None],
                            "description": "選填側錄畫質預設（best、1080p、720p、480p、audio_only；省略則採用系統預設值）。",
                        },
                        "category": {
                            "type": ["string", "null"],
                            "description": "選填直播庫分類資料夾名稱。",
                        },
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "vtpulse_list_library",
                "description": "唯讀查詢本機已下載／已側錄直播庫清單（彙整直播庫索引與下載歷史，去重並依最新時間排序，不含任何本機硬碟路徑）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": ["string", "null"],
                            "description": "選填關鍵字篩選（比對標題、主播、stream_key／影片 ID 或來源網址）。",
                        },
                        "limit": {
                            "type": ["integer", "null"],
                            "minimum": 1,
                            "maximum": MAX_LIBRARY_LIMIT,
                            "default": DEFAULT_LIBRARY_LIMIT,
                            "description": f"選填回傳筆數上限（預設 {DEFAULT_LIBRARY_LIMIT}，上限 {MAX_LIBRARY_LIMIT}）。",
                        },
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "vtpulse_check_env",
                "description": "唯讀環境健檢：回傳必備與選配元件狀態、是否啟用僅本機模式（local_only），以及可透過白名單單鍵安裝之項目（已嚴格去敏感化，不含路徑或金鑰）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
            },
            {
                "name": "vtpulse_search_transcripts",
                "description": "唯讀跨場關鍵字搜尋本機直播庫的字幕與聊天室彈幕（複用 search_index.db 全文索引，可選限定單場 stream_key 與來源類型，不含任何本機磁碟路徑）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": MAX_TITLE_LEN,
                            "description": "必填搜尋關鍵字（支援空白 AND、| OR 與繁簡互通）。",
                        },
                        "stream_key": {
                            "type": ["string", "null"],
                            "description": "選填邏輯 stream_key（限定搜尋單場直播；嚴禁傳入磁碟路徑）。",
                        },
                        "source": {
                            "type": ["string", "null"],
                            "enum": ["all", "subtitle", "chat", None],
                            "default": "all",
                            "description": "選填搜尋來源：all（字幕＋彈幕，預設）、subtitle（僅字幕／逐字稿）、chat（僅聊天室彈幕）。",
                        },
                        "limit": {
                            "type": ["integer", "null"],
                            "minimum": 1,
                            "maximum": MAX_SEARCH_TRANSCRIPTS_LIMIT,
                            "default": DEFAULT_SEARCH_TRANSCRIPTS_LIMIT,
                            "description": f"選填回傳筆數上限（預設 {DEFAULT_SEARCH_TRANSCRIPTS_LIMIT}，上限 {MAX_SEARCH_TRANSCRIPTS_LIMIT}）。",
                        },
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "vtpulse_get_transcript",
                "description": "唯讀依邏輯 stream_key 讀取該場次的字幕／逐字稿分段（支援時間區間篩選與 offset/limit 分頁，不含任何本機磁碟路徑）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "stream_key": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": MAX_STREAM_KEY_LEN,
                            "description": "必填邏輯 stream_key（可由 vtpulse_list_library 或 vtpulse_search_transcripts 取得；嚴禁傳入磁碟路徑）。",
                        },
                        "start_sec": {
                            "type": ["number", "null"],
                            "minimum": 0,
                            "description": "選填起始秒數（非負數）。",
                        },
                        "end_sec": {
                            "type": ["number", "null"],
                            "exclusiveMinimum": 0,
                            "description": "選填結束秒數（若與 start_sec 並用須嚴格大於 start_sec）。",
                        },
                        "offset": {
                            "type": ["integer", "null"],
                            "minimum": 0,
                            "default": 0,
                            "description": "選填分頁起始偏移量（預設 0）。",
                        },
                        "limit": {
                            "type": ["integer", "null"],
                            "minimum": 1,
                            "maximum": MAX_TRANSCRIPT_LIMIT,
                            "default": DEFAULT_TRANSCRIPT_LIMIT,
                            "description": f"選填單頁筆數上限（預設 {DEFAULT_TRANSCRIPT_LIMIT}，上限 {MAX_TRANSCRIPT_LIMIT}）。",
                        },
                    },
                    "required": ["stream_key"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "vtpulse_glossary",
                "description": "查詢或新增 Whisper 專名詞庫分組與詞條（action='list' 唯讀查詢預設開啟；'add_group'／'add_entries' 寫入需啟用 --allow-pipeline；不接受任意檔案路徑匯入，單次上限 200 筆）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": list(VALID_GLOSSARY_ACTIONS),
                            "description": "操作類型：list（唯讀查詢分組與詞條）、add_group（新增分組，需 --allow-pipeline）、add_entries（追加詞條至既有分組，需 --allow-pipeline）。",
                        },
                        "category": {
                            "type": ["string", "null"],
                            "maxLength": 120,
                            "description": "詞庫分類名稱（list 選填篩選；add_group／add_entries 必填；支援以 ' / ' 指定母子階層）。",
                        },
                        "entries": {
                            "type": ["array", "null"],
                            "items": {"type": "string"},
                            "maxItems": MAX_GLOSSARY_ENTRIES_BATCH,
                            "description": f"詞條字串清單（add_entries 必填、add_group 選填，單次上限 {MAX_GLOSSARY_ENTRIES_BATCH} 筆）。",
                        },
                    },
                    "required": ["action"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "vtpulse_streamer_memory",
                "description": "查詢或補充主播專屬記憶（常見梗詞、剪裁偏好與備註；action='get' 唯讀查詢預設開啟，'append_notes'／'add_terms' 寫入需啟用 --allow-pipeline；不暴露實體路徑）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": list(VALID_MEMORY_ACTIONS),
                            "description": "操作類型：get（唯讀查詢，省略 streamer 則回傳主播名單）、append_notes（追加備註，需 --allow-pipeline）、add_terms（補充常見梗詞，需 --allow-pipeline）。",
                        },
                        "streamer": {
                            "type": ["string", "null"],
                            "maxLength": MAX_STREAMER_LEN,
                            "description": "主播名稱（get 時選填；append_notes／add_terms 時必填）。",
                        },
                        "notes": {
                            "type": ["string", "null"],
                            "maxLength": MAX_MEMORY_NOTES_LEN,
                            "description": "要追加的備註文字（append_notes 時必填，最多 1000 字元）。",
                        },
                        "terms": {
                            "type": ["array", "null"],
                            "items": {"type": "string"},
                            "maxItems": MAX_MEMORY_TERMS_BATCH,
                            "description": f"要補充的主播專屬梗詞陣列（add_terms 時必填，上限 {MAX_MEMORY_TERMS_BATCH} 筆）。",
                        },
                    },
                    "required": ["action"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "vtpulse_get_relay_status",
                "description": "唯讀查詢「下載完成 → 自動接力轉錄／建索引」接力作業進度、可選關鍵字命中摘要，以及各 stream_key 的實際磁碟下載證據（是否觀察到檔案／.part 成長／not_started_or_missing，不含任何本機磁碟路徑）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "job_id": {
                            "type": ["string", "null"],
                            "maxLength": 64,
                            "description": "選填接力作業 ID（省略則回傳最近任務摘要）。",
                        },
                    },
                    "additionalProperties": False,
                },
            },
        ]
        if self.allow_pipeline:
            tools.extend(
                [
                    {
                        "name": "vtpulse_install_env_component",
                        "description": f"透過官方白名單單鍵補齊缺失環境元件（僅允許：{', '.join(VALID_ENV_INSTALL_COMPONENTS)}；嚴禁自訂網址、路徑或任意指令；受僅本機模式、安裝互斥鎖與 --allow-pipeline 保護）。",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "component": {
                                    "type": "string",
                                    "enum": list(VALID_ENV_INSTALL_COMPONENTS),
                                    "description": f"官方白名單元件鍵名（僅允許：{', '.join(VALID_ENV_INSTALL_COMPONENTS)}）。",
                                },
                            },
                            "required": ["component"],
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "vtpulse_load_vod",
                        "description": "依邏輯 stream_key 將本機直播庫對應場次的影片與配對素材安全載入至分頁 1（若分頁 1 正在下載／分析／切片則拒絕並回報忙碌；需啟用 --allow-pipeline）。",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "stream_key": {
                                    "type": "string",
                                    "minLength": 1,
                                    "maxLength": MAX_STREAM_KEY_LEN,
                                    "description": "欲載入之邏輯 stream_key（嚴禁傳入本機磁碟路徑）。",
                                },
                            },
                            "required": ["stream_key"],
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "vtpulse_edit_highlights",
                        "description": "新增、更新或從清單移除分頁 1 候選精華列（action: add/update/remove，1-based index，絕不刪除任何磁碟實體檔案；需啟用 --allow-pipeline）。",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "action": {
                                    "type": "string",
                                    "enum": list(VALID_HIGHLIGHT_EDIT_ACTIONS),
                                    "description": "編輯動作：add（新增）、update（依 index 修改）、remove（僅從清單移除該列，不刪磁碟檔）。",
                                },
                                "index": {
                                    "type": ["integer", "null"],
                                    "minimum": 1,
                                    "description": "1-based 精華索引（action 為 update 或 remove 時必填）。",
                                },
                                "start_sec": {
                                    "type": ["number", "null"],
                                    "minimum": 0,
                                    "description": "起始秒數（add 時必填；update 時選填）。",
                                },
                                "end_sec": {
                                    "type": ["number", "null"],
                                    "exclusiveMinimum": 0,
                                    "description": "結束秒數（必須嚴格大於 start_sec；add 時必填；update 時選填）。",
                                },
                                "title": {
                                    "type": ["string", "null"],
                                    "maxLength": MAX_TITLE_LEN,
                                    "description": "候選精華標題（add 時必填；update 時選填）。",
                                },
                                "reason": {
                                    "type": ["string", "null"],
                                    "maxLength": MAX_HIGHLIGHT_REASON_LEN,
                                    "description": "選填精華摘要／理由。",
                                },
                                "selected": {
                                    "type": ["boolean", "null"],
                                    "description": "是否勾選輸出（add 預設 true；update 選填）。",
                                },
                            },
                            "required": ["action"],
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "vtpulse_run_analysis",
                        "description": "非同步啟動分頁 1 Step 1 分析（支援 default／hotspot_only／songs_only／songs_and_highlights；嚴格遵守「🔒 僅本機模式」護欄；需啟用 --allow-pipeline）。",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "mode": {
                                    "type": ["string", "null"],
                                    "enum": list(VALID_ANALYSIS_MODES) + [None],
                                    "default": "default",
                                    "description": "分析模式：default（預設）、hotspot_only（免 AI 純熱點）、songs_only（僅拆歌曲）、songs_and_highlights（歌曲＋雜談精華）。",
                                },
                            },
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "vtpulse_export_clips",
                        "description": "觸發分頁 1 Step 2 輸出：clips（已勾選候選精華切片）、fcpxml 或 edl（NLE 時間軸匯出至系統預設目錄，不接受自訂輸出路徑，僅回傳邏輯檔名；需啟用 --allow-pipeline）。",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "format": {
                                    "type": ["string", "null"],
                                    "enum": list(VALID_EXPORT_FORMATS) + [None],
                                    "default": "clips",
                                    "description": "輸出格式：clips（預設，背景執行切片）、fcpxml（DaVinci Resolve / FCP 時間軸）、edl（Premiere / 通用 EDL）。",
                                },
                            },
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "vtpulse_separate_vocals",
                        "description": "依邏輯 stream_key（或分頁 2 既有邏輯佇列索引 queue:1..N）排入分頁 2 人聲／背景分離佇列（需啟用 --allow-pipeline；已安裝本機隔離引擎時可於僅本機模式離線執行，絕不偷連網路安裝引擎）。",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "stream_key": {
                                    "type": "string",
                                    "minLength": 1,
                                    "maxLength": MAX_STREAM_KEY_LEN,
                                    "description": "邏輯 stream_key 或分頁 2 邏輯佇列索引（如 yt:abc 或 queue:1；嚴禁磁碟路徑）。",
                                },
                                "stem_mode": {
                                    "type": ["string", "null"],
                                    "enum": list(VALID_STEM_MODES) + [None],
                                    "description": "選填輸出音軌：both（人聲＋背景）、vocals（僅人聲）、instrumental（僅背景／伴奏）。",
                                },
                                "output_format": {
                                    "type": ["string", "null"],
                                    "enum": list(VALID_AUDIO_OUTPUT_FORMATS) + [None],
                                    "description": "選填音訊格式：wav、flac、mp3。",
                                },
                                "dereverb": {
                                    "type": ["boolean", "null"],
                                    "description": "選填是否啟用二階段串接去混響（De-Reverb）。",
                                },
                            },
                            "required": ["stream_key"],
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "vtpulse_transcribe",
                        "description": "依邏輯 stream_key 排入分頁 3 影片轉 SRT 字幕／離線語者分離佇列（需啟用 --allow-pipeline；語者引擎未安裝時安全降級並提示；僅本機模式禁止遠端 LLM 挑詞庫或遠端翻譯）。",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "stream_key": {
                                    "type": "string",
                                    "minLength": 1,
                                    "maxLength": MAX_STREAM_KEY_LEN,
                                    "description": "必填邏輯 stream_key（嚴禁傳入本機磁碟路徑）。",
                                },
                                "glossary_category": {
                                    "type": ["string", "null"],
                                    "maxLength": 120,
                                    "description": "選填專名詞庫分類名稱（支援以 ' / ' 指定母子階層；省略則依既有自動／覆寫邏輯）。",
                                },
                                "diarize_enabled": {
                                    "type": ["boolean", "null"],
                                    "description": "選填是否啟用離線語者分離。",
                                },
                                "speakers": {
                                    "type": ["integer", "null"],
                                    "minimum": 2,
                                    "maximum": 6,
                                    "description": "選填講者人數（2～6）。",
                                },
                                "diarize_output_mode": {
                                    "type": ["string", "null"],
                                    "enum": list(VALID_DIARIZE_OUTPUT_MODES) + [None],
                                    "description": "選填語者分離輸出模式：merged（合併單檔）、per_speaker（分軌獨立檔）、both（兩者皆輸出）。",
                                },
                                "translate_target": {
                                    "type": ["string", "null"],
                                    "enum": list(VALID_TRANSLATE_TARGETS) + [None],
                                    "description": "選填目標翻譯語言代碼（如 zh-TW、en、ja、ko 等；僅本機模式下遠端翻譯會被阻擋）。",
                                },
                            },
                            "required": ["stream_key"],
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "vtpulse_create_relay_or_collab",
                        "description": "批次建立接力企劃排程（relay）或連動多視角企劃（collab，自動寫入受管目錄 collab_manifest.json）；僅允許公開 http(s):// 網址，不接受自訂磁碟路徑（需啟用 --allow-pipeline）。",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "mode": {
                                    "type": "string",
                                    "enum": list(VALID_PROJECT_MODES),
                                    "description": "企劃模式：relay（接力企劃）或 collab（連動多視角企劃）。",
                                },
                                "title": {
                                    "type": "string",
                                    "minLength": 1,
                                    "maxLength": 120,
                                    "description": "企劃標題（必填）。",
                                },
                                "members": {
                                    "type": "array",
                                    "minItems": 1,
                                    "maxItems": MAX_PROJECT_MEMBERS,
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "name": {
                                                "type": "string",
                                                "minLength": 1,
                                                "maxLength": MAX_STREAMER_LEN,
                                                "description": "成員／主播名稱（必填）。",
                                            },
                                            "url": {
                                                "type": "string",
                                                "description": "公開 http:// 或 https:// 待機室／直播網址（必填，拒絕內網 IP 與 file://）。",
                                            },
                                            "start_utc": {
                                                "type": ["string", "number", "null"],
                                                "description": "選填預定開播 UTC／ISO-8601 時間或 Unix 秒數。",
                                            },
                                            "role": {
                                                "type": ["string", "null"],
                                                "maxLength": 40,
                                                "description": "選填角色（collab 支援 anchor 主視角／companion 副視角）。",
                                            },
                                            "order": {
                                                "type": ["integer", "null"],
                                                "minimum": 1,
                                                "description": "選填棒次順序（1-based，relay 接力用）。",
                                            },
                                        },
                                        "required": ["name", "url"],
                                        "additionalProperties": False,
                                    },
                                    "description": f"企劃成員陣列（1～{MAX_PROJECT_MEMBERS} 筆）。",
                                },
                            },
                            "required": ["mode", "title", "members"],
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "vtpulse_start_relay",
                        "description": "建立「下載完成 → 自動接力分頁 3 轉 SRT → 更新 search_index.db 全文索引（可選關鍵字檢索）」背景接力管線任務，立即回傳 job_id 與磁碟實測下載證據（單槽互斥防 VRAM 過載，嚴守僅本機模式；需啟用 --allow-pipeline）。",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "stream_keys": {
                                    "type": "array",
                                    "minItems": 1,
                                    "maxItems": MAX_RELAY_STREAM_KEYS,
                                    "items": {"type": "string"},
                                    "description": f"有序邏輯 stream_key 清單（必填，1～{MAX_RELAY_STREAM_KEYS} 筆；嚴禁傳入本機磁碟路徑）。",
                                },
                                "glossary_category": {
                                    "type": ["string", "null"],
                                    "maxLength": 120,
                                    "description": "選填專名詞庫分類名稱（支援以 ' / ' 指定母子階層）。",
                                },
                                "diarize_enabled": {
                                    "type": ["boolean", "null"],
                                    "default": False,
                                    "description": "選填是否啟用離線語者分離。",
                                },
                                "search_query": {
                                    "type": ["string", "null"],
                                    "maxLength": MAX_TITLE_LEN,
                                    "description": "選填索引完成後自動執行的本機關鍵字檢索詞（例如「可愛」）。",
                                },
                                "on_error": {
                                    "type": ["string", "null"],
                                    "enum": list(VALID_RELAY_ON_ERROR) + [None],
                                    "default": "continue",
                                    "description": "選填單場失敗時策略：continue（記錄原因並續跑下一場，預設）或 stop（中止後續場次）。",
                                },
                            },
                            "required": ["stream_keys"],
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "vtpulse_cancel_relay",
                        "description": "取消指定接力作業尚未開始的接力步驟（絕不刪除任何已下載影片或已產出 SRT 字幕檔；需啟用 --allow-pipeline）。",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "job_id": {
                                    "type": "string",
                                    "minLength": 1,
                                    "maxLength": 64,
                                    "description": "必填接力作業 job_id。",
                                },
                            },
                            "required": ["job_id"],
                            "additionalProperties": False,
                        },
                    },
                ]
            )
        if self.allow_stop:
            tools.append(
                {
                    "name": "vtpulse_stop",
                    "description": "停止指定單一 stream_key 的進行中任務（需明確提供單一 stream_key，不支援全部停止或萬用字元）。",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "stream_key": {
                                "type": "string",
                                "minLength": 1,
                                "description": "欲停止之單一任務 stream_key（不可為空、all 或含萬用字元）。",
                            },
                        },
                        "required": ["stream_key"],
                        "additionalProperties": False,
                    },
                }
            )
        return tools

    def _tool_ok(self, payload: Any) -> Dict[str, Any]:
        if isinstance(payload, str):
            text = _sanitize_no_sensitive_or_path(_mask_token(payload, self.bridge._cached_token), 8192)
        else:
            text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
        return {
            "content": [{"type": "text", "text": text}],
            "isError": False,
        }

    def _tool_err(self, message: str) -> Dict[str, Any]:
        safe_msg = _mask_token(message, self.bridge._cached_token)
        safe_msg = _sanitize_no_sensitive_or_path(safe_msg, 600)
        if not safe_msg:
            safe_msg = "操作失敗（詳細原因已去敏感化）。"
        return {
            "content": [{"type": "text", "text": safe_msg}],
            "isError": True,
        }

    def _ping_bridge_once(self, *, force_reload: bool = False, timeout_sec: float = 1.5) -> bool:
        """對 127.0.0.1 發送 GET /api/ping 檢查 VTPulse 是否已連線就緒。"""
        if force_reload:
            self.bridge._cached_sig = None
        try:
            status, data = self.bridge.request_json("GET", "/api/ping", timeout_sec=timeout_sec)
        except RuntimeError:
            return False
        return bool(200 <= status < 300 and isinstance(data, dict) and data.get("ok") is True)

    def _call_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if name == "vtpulse_launch_app":
            unknown_keys = [k for k in arguments.keys() if k != "wait_sec"]
            if unknown_keys:
                return self._tool_err("vtpulse_launch_app 不接受任何路徑、命令或未知參數（僅允許選填 wait_sec）。")
            raw_wait = arguments.get("wait_sec")
            if raw_wait is None:
                wait_sec = DEFAULT_LAUNCH_WAIT_SEC
            else:
                if isinstance(raw_wait, bool):
                    return self._tool_err("wait_sec 必須為有效有限數值（1.0 至 20.0）。")
                try:
                    w_num = float(raw_wait)
                except (TypeError, ValueError, OverflowError):
                    return self._tool_err("wait_sec 必須為有效有限數值（1.0 至 20.0）。")
                if not math.isfinite(w_num):
                    return self._tool_err("wait_sec 必須為有效有限數值（1.0 至 20.0）。")
                wait_sec = max(MIN_LAUNCH_WAIT_SEC, min(MAX_LAUNCH_WAIT_SEC, w_num))

            if self._ping_bridge_once(force_reload=True, timeout_sec=1.5):
                return self._tool_ok(
                    {
                        "ok": True,
                        "already_running": True,
                        "launched": False,
                        "ready": True,
                    }
                )

            project_root = Path(__file__).resolve().parent
            cmd = _resolve_launch_command(project_root)
            if not cmd:
                return self._tool_err("找不到本機白名單可啟動目標（VTPulse.exe 或 converter.py）。")
            try:
                _spawn_vtpulse_app(cmd, cwd=project_root)
            except Exception as exc:
                return self._tool_err(f"啟動 VTPulse 失敗：{exc}")

            deadline = time.monotonic() + wait_sec
            ready = False
            while time.monotonic() < deadline:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(LAUNCH_POLL_INTERVAL_SEC, remaining))
                if self._ping_bridge_once(force_reload=True, timeout_sec=1.5):
                    ready = True
                    break

            msg = (
                "VTPulse 已啟動並連線就緒。"
                if ready
                else "已送出 VTPulse 啟動指令，但尚未在等待時間內完成初始化，請稍候再呼叫 vtpulse_status 確認。"
            )
            return self._tool_ok(
                {
                    "ok": True,
                    "already_running": False,
                    "launched": True,
                    "ready": ready,
                    "message": _sanitize_no_sensitive_or_path(msg, 300),
                }
            )

        if name == "vtpulse_status":
            try:
                status, data = self.bridge.request_json("GET", "/api/status")
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"查詢狀態失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_status_payload(data, self.bridge._cached_token))

        if name == "vtpulse_get_highlights":
            try:
                status, data = self.bridge.request_json("GET", "/api/highlights")
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"查詢候選精華失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_highlights_payload(data))

        if name == "vtpulse_send_url":
            ok_url, url_or_err = _validate_public_http_url(arguments.get("url"))
            if not ok_url:
                return self._tool_err(url_or_err)
            raw_action = arguments.get("action")
            action = str(raw_action).strip() if raw_action is not None and str(raw_action).strip() else "download_video"
            if action not in ("download_video", "load_stream", "analyze_no_download", "download_media"):
                return self._tool_err("不支援的 action 參數（僅允許 download_video、load_stream、analyze_no_download、download_media）。")
            raw_mode = arguments.get("mode")
            mode = str(raw_mode).strip().lower() if raw_mode is not None and str(raw_mode).strip() else "direct"
            if mode not in ("direct", "configure"):
                return self._tool_err("不支援的 mode 參數（僅允許 direct 或 configure）。")
            payload: Dict[str, Any] = {
                "url": url_or_err,
                "action": action,
                "mode": mode,
            }
            raw_title = arguments.get("title")
            title = _clean_text_field(raw_title, MAX_TITLE_LEN) if raw_title is not None else ""
            if title:
                payload["title"] = title
            try:
                status, data = self.bridge.request_json("POST", "/api/send_url", payload)
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"排入網址失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_recursive_payload(data, self.bridge._cached_token))

        if name == "vtpulse_send_range":
            ok_url, url_or_err = _validate_public_http_url(arguments.get("url"))
            if not ok_url:
                return self._tool_err(url_or_err)
            ok_s, start_sec, err_s = _parse_finite_non_neg_float(arguments.get("start_sec"), "start_sec")
            if not ok_s:
                return self._tool_err(err_s)
            ok_e, end_sec, err_e = _parse_finite_non_neg_float(arguments.get("end_sec"), "end_sec")
            if not ok_e:
                return self._tool_err(err_e)
            if end_sec <= start_sec:
                return self._tool_err("end_sec 必須嚴格大於 start_sec。")
            action = str(arguments.get("action") or "download_video").strip()
            if action not in ("download_video", "load_stream"):
                return self._tool_err("不支援的 action 參數（僅允許 download_video 或 load_stream）。")
            mode = str(arguments.get("mode") or "direct").strip().lower()
            if mode not in ("direct", "configure"):
                return self._tool_err("不支援的 mode 參數（僅允許 direct 或 configure）。")
            payload = {
                "url": url_or_err,
                "action": action,
                "mode": mode,
                "start_sec": start_sec,
                "end_sec": end_sec,
            }
            note = _clean_text_field(arguments.get("note"), MAX_NOTE_LEN)
            if note:
                payload["note"] = note
            try:
                status, data = self.bridge.request_json("POST", "/api/send_range", payload)
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"排入區間失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_recursive_payload(data, self.bridge._cached_token))

        if name == "vtpulse_send_urls_batch":
            raw_urls = arguments.get("urls")
            if not isinstance(raw_urls, list) or not raw_urls:
                return self._tool_err("urls 必須為非空陣列。")
            if len(raw_urls) > MAX_BATCH_URLS:
                return self._tool_err(f"單次批次上限為 {MAX_BATCH_URLS} 筆網址（目前傳入 {len(raw_urls)} 筆），請分批送出。")
            validated_urls: List[str] = []
            for idx, item in enumerate(raw_urls, start=1):
                ok_u, u_or_err = _validate_public_http_url(item)
                if not ok_u:
                    return self._tool_err(f"第 {idx} 筆網址無效：{u_or_err}")
                validated_urls.append(u_or_err)
            action = str(arguments.get("action") or "download_video").strip()
            if action not in ("download_video", "download_media", "load_stream"):
                return self._tool_err("不支援的 action 參數（僅允許 download_video、download_media、load_stream）。")
            payload = {
                "urls": validated_urls,
                "action": action,
            }
            try:
                status, data = self.bridge.request_json("POST", "/api/send_urls_batch", payload)
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"批次排入失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_recursive_payload(data, self.bridge._cached_token))

        if name == "vtpulse_add_marker":
            ok_url, url_or_err = _validate_public_http_url(arguments.get("url"))
            if not ok_url:
                return self._tool_err(url_or_err)
            has_range = arguments.get("start_sec") is not None or arguments.get("end_sec") is not None
            payload = {"url": url_or_err}
            if has_range:
                if arguments.get("start_sec") is None or arguments.get("end_sec") is None:
                    return self._tool_err("區間標記必須同時提供 start_sec 與 end_sec。")
                ok_s, start_sec, err_s = _parse_finite_non_neg_float(arguments.get("start_sec"), "start_sec")
                if not ok_s:
                    return self._tool_err(err_s)
                ok_e, end_sec, err_e = _parse_finite_non_neg_float(arguments.get("end_sec"), "end_sec")
                if not ok_e:
                    return self._tool_err(err_e)
                if end_sec <= start_sec:
                    return self._tool_err("區間標記的 end_sec 必須嚴格大於 start_sec。")
                payload["start_sec"] = start_sec
                payload["end_sec"] = end_sec
                payload["timestamp_sec"] = start_sec
            else:
                ok_t, ts_sec, err_t = _parse_finite_non_neg_float(arguments.get("timestamp_sec"), "timestamp_sec")
                if not ok_t:
                    return self._tool_err(err_t)
                payload["timestamp_sec"] = ts_sec

            note = _clean_text_field(arguments.get("note"), MAX_NOTE_LEN)
            if note:
                payload["note"] = note
            for opt_key in ("pre_sec", "post_sec"):
                if arguments.get(opt_key) is not None:
                    ok_opt, opt_val, err_opt = _parse_finite_non_neg_float(arguments.get(opt_key), opt_key)
                    if not ok_opt:
                        return self._tool_err(err_opt)
                    payload[opt_key] = opt_val
            try:
                status, data = self.bridge.request_json("POST", "/api/add_marker", payload)
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"新增標記失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_recursive_payload(data, self.bridge._cached_token))

        if name == "vtpulse_stop":
            if not self.allow_stop:
                return self._tool_err(
                    "已拒絕呼叫 vtpulse_stop：為防範提示詞注入誤停直播，此工具預設停用；需以 --allow-stop 或 VTPULSE_MCP_ALLOW_STOP=1 明確啟用。"
                )
            raw_key = arguments.get("stream_key")
            ok_sk, sk_or_err = _validate_logical_stream_key(raw_key, field_name="stream_key")
            if not ok_sk:
                return self._tool_err(sk_or_err)
            stream_key = sk_or_err
            if stream_key.lower() in ("all", "vod") or "*" in stream_key or "?" in stream_key:
                return self._tool_err(
                    "基於安全護欄，vtpulse_stop 僅允許停止單一明確 stream_key，禁止使用 all、vod 或萬用字元。"
                )
            try:
                status, data = self.bridge.request_json("POST", "/api/stop", {"target": stream_key})
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"停止任務失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_recursive_payload(data, self.bridge._cached_token))

        if name == "vtpulse_list_channels":
            raw_q = arguments.get("query")
            query_str = _clean_text_strict(raw_q, MAX_CHANNEL_NAME_LEN) if raw_q is not None else ""
            path = "/api/channels"
            if query_str:
                path = f"/api/channels?query={urllib.parse.quote(query_str, safe='')}"
            try:
                status, data = self.bridge.request_json("GET", path)
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"查詢主播清單失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_channels_payload(data))

        if name == "vtpulse_save_channel":
            raw_name = arguments.get("name")
            if not isinstance(raw_name, str):
                return self._tool_err("name 必須為非空字串。")
            clean_name = _clean_text_strict(raw_name, MAX_CHANNEL_NAME_LEN)
            if not clean_name:
                return self._tool_err("name（主播名稱）不可為空。")
            ok_url, url_or_err = _validate_public_http_url(arguments.get("channel_url"))
            if not ok_url:
                return self._tool_err(url_or_err)
            if len(url_or_err) > MAX_CHANNEL_URL_LEN:
                return self._tool_err(f"channel_url 長度超過上限（{MAX_CHANNEL_URL_LEN} 字元）。")
            payload = {
                "name": clean_name,
                "channel_url": url_or_err,
            }
            if "aliases" in arguments and arguments.get("aliases") is not None:
                raw_aliases = arguments.get("aliases")
                if not isinstance(raw_aliases, list):
                    return self._tool_err("aliases 必須為字串陣列。")
                if len(raw_aliases) > MAX_CHANNEL_ALIASES:
                    return self._tool_err(f"aliases 最多僅允許 {MAX_CHANNEL_ALIASES} 個綽號。")
                clean_aliases: List[str] = []
                for idx, item in enumerate(raw_aliases, start=1):
                    if not isinstance(item, str):
                        return self._tool_err(f"aliases 第 {idx} 項必須為字串。")
                    ca = _clean_text_strict(item, MAX_CHANNEL_NAME_LEN)
                    if ca:
                        clean_aliases.append(ca)
                payload["aliases"] = clean_aliases
            try:
                status, data = self.bridge.request_json("POST", "/api/channels", payload)
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"儲存主播設定失敗（HTTP {status}）。"))
            ch_obj = data.get("channel") if isinstance(data.get("channel"), dict) else {}
            raw_ch_aliases = ch_obj.get("aliases")
            safe_ch_aliases: List[str] = []
            if isinstance(raw_ch_aliases, list):
                for a in raw_ch_aliases[:MAX_CHANNEL_ALIASES]:
                    ca = _sanitize_no_sensitive_or_path(a, MAX_CHANNEL_NAME_LEN, replace_path_with="")
                    if ca:
                        safe_ch_aliases.append(ca)
            return self._tool_ok(
                {
                    "ok": True,
                    "channel": {
                        "name": _sanitize_no_sensitive_or_path(ch_obj.get("name"), MAX_CHANNEL_NAME_LEN, replace_path_with=""),
                        "channel_url": _sanitize_no_sensitive_or_path(ch_obj.get("channel_url"), MAX_CHANNEL_URL_LEN, replace_path_with=""),
                        "aliases": safe_ch_aliases,
                        "updated": bool(ch_obj.get("updated", False)),
                    },
                }
            )

        if name == "vtpulse_probe_channel":
            raw_target = arguments.get("target")
            if not isinstance(raw_target, str) or not raw_target.strip():
                return self._tool_err("target 必須為非空字串（頻道網址或主播名稱／綽號）。")
            target_str = raw_target.strip()
            if _is_scheme_like_target(target_str):
                ok_url, url_or_err = _validate_public_http_url(target_str)
                if not ok_url:
                    return self._tool_err(url_or_err)
                target_str = url_or_err
            else:
                target_str = _clean_text_strict(target_str, MAX_CHANNEL_NAME_LEN)
                if not target_str:
                    return self._tool_err("target 不可為空或僅包含控制字元。")
            probe_body: Dict[str, Any] = {"target": target_str}
            if "include_vods" in arguments and arguments.get("include_vods") is not None:
                if not isinstance(arguments["include_vods"], bool):
                    return self._tool_err("include_vods 必須為布林值。")
                probe_body["include_vods"] = arguments["include_vods"]
            if arguments.get("vod_limit") is not None:
                vl = arguments["vod_limit"]
                if isinstance(vl, bool) or not isinstance(vl, int):
                    return self._tool_err("vod_limit 必須為整數。")
                probe_body["vod_limit"] = max(1, min(50, vl))
            if arguments.get("query") is not None:
                if not isinstance(arguments["query"], str):
                    return self._tool_err("query 必須為字串。")
                probe_body["query"] = _clean_text_strict(arguments["query"], 100)
            try:
                status, data = self.bridge.request_json(
                    "POST",
                    "/api/probe_channel",
                    probe_body,
                    timeout_sec=max(self.bridge.timeout_sec, 20.0),
                )
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"探測頻道失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_probe_channel_payload(data))

        if name == "vtpulse_schedule_live":
            raw_url = arguments.get("url")
            raw_target = arguments.get("target")
            has_url = raw_url is not None and str(raw_url).strip() != ""
            has_target = raw_target is not None and str(raw_target).strip() != ""
            if not has_url and not has_target:
                return self._tool_err("請至少提供 url（單場待機室／直播網址）或 target（主播名稱／頻道網址）。")
            payload = {}
            if has_url:
                ok_url, url_or_err = _validate_public_http_url(raw_url)
                if not ok_url:
                    return self._tool_err(url_or_err)
                payload["url"] = url_or_err
            if has_target:
                if not isinstance(raw_target, str):
                    return self._tool_err("target 必須為字串。")
                t_str = raw_target.strip()
                if _is_scheme_like_target(t_str):
                    ok_t, t_or_err = _validate_public_http_url(t_str)
                    if not ok_t:
                        return self._tool_err(t_or_err)
                    payload["target"] = t_or_err
                else:
                    clean_t = _clean_text_strict(t_str, MAX_CHANNEL_NAME_LEN)
                    if not clean_t:
                        return self._tool_err("target 不可為空或僅包含控制字元。")
                    payload["target"] = clean_t
            if arguments.get("title") is not None:
                clean_title = _clean_text_strict(arguments.get("title"), MAX_TITLE_LEN)
                if clean_title:
                    payload["title"] = clean_title
            for time_key in ("start_time", "end_time"):
                if arguments.get(time_key) is not None and str(arguments.get(time_key)).strip() != "":
                    payload[time_key] = _clean_text_strict(arguments.get(time_key), 64)
            raw_quality = arguments.get("quality")
            if raw_quality is not None and str(raw_quality).strip() != "":
                q_str = str(raw_quality).strip().lower()
                if q_str not in VALID_LIVE_QUALITIES:
                    return self._tool_err(
                        f"不支援的 quality 參數（僅允許 {', '.join(VALID_LIVE_QUALITIES)}）。"
                    )
                payload["quality"] = q_str
            if arguments.get("category") is not None:
                clean_cat = _clean_text_strict(arguments.get("category"), MAX_CHANNEL_NAME_LEN)
                if clean_cat:
                    payload["category"] = clean_cat
            try:
                status, data = self.bridge.request_json("POST", "/api/schedule_live", payload)
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"建立預約排程失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_schedule_payload(data))

        if name == "vtpulse_list_library":
            raw_q = arguments.get("query")
            if raw_q is not None and not isinstance(raw_q, str):
                return self._tool_err("query 必須為字串或 null。")
            query_str = _clean_text_strict(raw_q, MAX_TITLE_LEN) if raw_q is not None else ""
            raw_limit = arguments.get("limit")
            if raw_limit is None:
                limit_val = DEFAULT_LIBRARY_LIMIT
            elif isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
                return self._tool_err(f"limit 必須為介於 1 至 {MAX_LIBRARY_LIMIT} 的整數。")
            else:
                if raw_limit < 1 or raw_limit > MAX_LIBRARY_LIMIT:
                    return self._tool_err(f"limit 必須介於 1 至 {MAX_LIBRARY_LIMIT}。")
                limit_val = raw_limit
            qs_parts = [f"limit={limit_val}"]
            if query_str:
                qs_parts.append(f"query={urllib.parse.quote(query_str, safe='')}")
            path = f"/api/library?{'&'.join(qs_parts)}"
            try:
                status, data = self.bridge.request_json("GET", path)
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"查詢已下載直播庫失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_library_payload(data, max_items=limit_val))

        if name == "vtpulse_check_env":
            try:
                status, data = self.bridge.request_json(
                    "GET",
                    "/api/env_status",
                    timeout_sec=max(self.bridge.timeout_sec, 20.0),
                )
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"查詢環境健檢失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_env_status_payload(data))

        if name == "vtpulse_search_transcripts":
            raw_q = arguments.get("query")
            if not isinstance(raw_q, str) or not raw_q.strip():
                return self._tool_err("query 必須為非空字串。")
            query_str = _clean_text_strict(raw_q, MAX_TITLE_LEN)
            if not query_str:
                return self._tool_err("query 不可為空或僅包含控制字元。")
            raw_sk = arguments.get("stream_key")
            sk_str = ""
            if raw_sk is not None and str(raw_sk).strip() != "":
                ok_sk, sk_or_err = _validate_logical_stream_key(raw_sk)
                if not ok_sk:
                    return self._tool_err(sk_or_err)
                sk_str = sk_or_err
            raw_src = arguments.get("source")
            source_str = str(raw_src).strip().lower() if (raw_src is not None and str(raw_src).strip()) else "all"
            if source_str not in VALID_TRANSCRIPT_SOURCES:
                return self._tool_err(
                    f"不支援的 source 參數（僅允許 {', '.join(VALID_TRANSCRIPT_SOURCES)}）。"
                )
            raw_limit = arguments.get("limit")
            if raw_limit is None:
                limit_val = DEFAULT_SEARCH_TRANSCRIPTS_LIMIT
            elif isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
                return self._tool_err(f"limit 必須為介於 1 至 {MAX_SEARCH_TRANSCRIPTS_LIMIT} 的整數。")
            elif raw_limit < 1 or raw_limit > MAX_SEARCH_TRANSCRIPTS_LIMIT:
                return self._tool_err(f"limit 必須介於 1 至 {MAX_SEARCH_TRANSCRIPTS_LIMIT}。")
            else:
                limit_val = raw_limit
            qs_parts = [
                f"query={urllib.parse.quote(query_str, safe='')}",
                f"source={urllib.parse.quote(source_str, safe='')}",
                f"limit={limit_val}",
            ]
            if sk_str:
                qs_parts.append(f"stream_key={urllib.parse.quote(sk_str, safe='')}")
            path = f"/api/search_transcripts?{'&'.join(qs_parts)}"
            try:
                status, data = self.bridge.request_json(
                    "GET",
                    path,
                    timeout_sec=max(self.bridge.timeout_sec, 20.0),
                )
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"跨場關鍵字搜尋失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_search_transcripts_payload(data, max_items=limit_val))

        if name == "vtpulse_get_transcript":
            ok_sk, sk_or_err = _validate_logical_stream_key(arguments.get("stream_key"))
            if not ok_sk:
                return self._tool_err(sk_or_err)
            start_val: Optional[float] = None
            end_val: Optional[float] = None
            if arguments.get("start_sec") is not None:
                ok_s, s_num, err_s = _parse_finite_non_neg_float(arguments.get("start_sec"), "start_sec")
                if not ok_s:
                    return self._tool_err(err_s)
                start_val = s_num
            if arguments.get("end_sec") is not None:
                ok_e, e_num, err_e = _parse_finite_non_neg_float(arguments.get("end_sec"), "end_sec")
                if not ok_e:
                    return self._tool_err(err_e)
                if e_num <= 0.0:
                    return self._tool_err("end_sec 必須大於 0。")
                end_val = e_num
            if start_val is not None and end_val is not None and end_val <= start_val:
                return self._tool_err("end_sec 必須嚴格大於 start_sec。")
            raw_offset = arguments.get("offset")
            if raw_offset is None:
                offset_val = 0
            elif isinstance(raw_offset, bool) or not isinstance(raw_offset, int) or raw_offset < 0:
                return self._tool_err("offset 必須為大於或等於 0 的整數。")
            else:
                offset_val = raw_offset
            raw_limit = arguments.get("limit")
            if raw_limit is None:
                limit_val = DEFAULT_TRANSCRIPT_LIMIT
            elif isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
                return self._tool_err(f"limit 必須為介於 1 至 {MAX_TRANSCRIPT_LIMIT} 的整數。")
            elif raw_limit < 1 or raw_limit > MAX_TRANSCRIPT_LIMIT:
                return self._tool_err(f"limit 必須介於 1 至 {MAX_TRANSCRIPT_LIMIT}。")
            else:
                limit_val = raw_limit
            qs_parts = [
                f"stream_key={urllib.parse.quote(sk_or_err, safe='')}",
                f"offset={offset_val}",
                f"limit={limit_val}",
            ]
            if start_val is not None:
                qs_parts.append(f"start_sec={start_val}")
            if end_val is not None:
                qs_parts.append(f"end_sec={end_val}")
            path = f"/api/transcript?{'&'.join(qs_parts)}"
            try:
                status, data = self.bridge.request_json("GET", path)
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"讀取逐字稿失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_transcript_payload(data, max_items=limit_val))

        if name == "vtpulse_get_relay_status":
            raw_jid = arguments.get("job_id")
            jid_str = ""
            if raw_jid is not None and str(raw_jid).strip():
                jid_str = _clean_text_strict(raw_jid, 64)
                if "\\" in jid_str or "/" in jid_str or ".." in jid_str:
                    return self._tool_err("job_id 格式無效（不可包含路徑符號）。")
            path = "/api/relay/status"
            if jid_str:
                path += f"?job_id={urllib.parse.quote(jid_str, safe='')}"
            try:
                status, data = self.bridge.request_json("GET", path)
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"查詢接力管線狀態失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_relay_status_payload(data))

        if name in PIPELINE_TOOL_NAMES and not self.allow_pipeline:
            return self._tool_err(
                f"已拒絕呼叫 {name}：寫入／觸發型剪輯與分析管線工具預設關閉。"
                "請至 VTPulse「系統設定 → 進階 MCP」勾選「允許外部 AI 操控剪輯與分析管線（--allow-pipeline）」並重新寫入設定檔後再使用。"
            )

        if name == "vtpulse_load_vod":
            ok_sk, sk_or_err = _validate_logical_stream_key(arguments.get("stream_key"))
            if not ok_sk:
                return self._tool_err(sk_or_err)
            try:
                status, data = self.bridge.request_json("POST", "/api/load_vod", {"stream_key": sk_or_err})
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"載入直播場次失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_load_vod_payload(data))

        if name == "vtpulse_edit_highlights":
            raw_act = arguments.get("action")
            act = str(raw_act or "").strip().lower()
            if act not in VALID_HIGHLIGHT_EDIT_ACTIONS:
                return self._tool_err(
                    f"不支援的 action 參數（僅允許 {', '.join(VALID_HIGHLIGHT_EDIT_ACTIONS)}）。"
                )
            payload: Dict[str, Any] = {"action": act}
            if act in ("update", "remove"):
                raw_idx = arguments.get("index")
                if isinstance(raw_idx, bool) or not isinstance(raw_idx, int) or raw_idx < 1:
                    return self._tool_err("index 必須為大於或等於 1 的整數（1-based）。")
                payload["index"] = raw_idx
            if act in ("add", "update"):
                if arguments.get("start_sec") is not None:
                    ok_s, s_num, err_s = _parse_finite_non_neg_float(arguments.get("start_sec"), "start_sec")
                    if not ok_s:
                        return self._tool_err(err_s)
                    payload["start_sec"] = s_num
                if arguments.get("end_sec") is not None:
                    ok_e, e_num, err_e = _parse_finite_non_neg_float(arguments.get("end_sec"), "end_sec")
                    if not ok_e:
                        return self._tool_err(err_e)
                    if e_num <= 0.0:
                        return self._tool_err("end_sec 必須大於 0。")
                    payload["end_sec"] = e_num
                if (
                    "start_sec" in payload
                    and "end_sec" in payload
                    and payload["end_sec"] <= payload["start_sec"]
                ):
                    return self._tool_err("end_sec 必須嚴格大於 start_sec。")
                if act == "add":
                    if "start_sec" not in payload or "end_sec" not in payload:
                        return self._tool_err("新增候選精華時必須同時提供 start_sec 與 end_sec。")
                    clean_title = _clean_text_strict(arguments.get("title"), MAX_TITLE_LEN)
                    if not clean_title:
                        return self._tool_err("新增候選精華時必須提供非空 title。")
                    payload["title"] = clean_title
                    payload["reason"] = _clean_text_strict(arguments.get("reason"), MAX_HIGHLIGHT_REASON_LEN)
                    raw_sel = arguments.get("selected")
                    if raw_sel is None:
                        payload["selected"] = True
                    elif isinstance(raw_sel, bool):
                        payload["selected"] = raw_sel
                    else:
                        return self._tool_err("selected 必須為布林值。")
                else:
                    if arguments.get("title") is not None:
                        clean_title = _clean_text_strict(arguments.get("title"), MAX_TITLE_LEN)
                        if not clean_title:
                            return self._tool_err("更新候選精華時 title 不可為空。")
                        payload["title"] = clean_title
                    if arguments.get("reason") is not None:
                        payload["reason"] = _clean_text_strict(arguments.get("reason"), MAX_HIGHLIGHT_REASON_LEN)
                    if arguments.get("selected") is not None:
                        if not isinstance(arguments.get("selected"), bool):
                            return self._tool_err("selected 必須為布林值。")
                        payload["selected"] = bool(arguments.get("selected"))
            try:
                status, data = self.bridge.request_json("POST", "/api/highlights/edit", payload)
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"編輯候選精華清單失敗（HTTP {status}）。"))
            sanitized = _sanitize_highlights_payload(data)
            sanitized["action"] = act
            return self._tool_ok(sanitized)

        if name == "vtpulse_run_analysis":
            raw_mode = arguments.get("mode")
            mode_str = str(raw_mode).strip().lower() if (raw_mode is not None and str(raw_mode).strip()) else "default"
            if mode_str not in VALID_ANALYSIS_MODES:
                return self._tool_err(
                    f"不支援的 mode 參數（僅允許 {', '.join(VALID_ANALYSIS_MODES)}）。"
                )
            try:
                status, data = self.bridge.request_json("POST", "/api/run_analysis", {"mode": mode_str})
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"啟動 Step 1 分析失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_run_analysis_payload(data))

        if name == "vtpulse_export_clips":
            for forbidden_k in ("output_path", "output_dir", "path", "dir", "dest", "destination"):
                if forbidden_k in arguments and arguments[forbidden_k] is not None:
                    return self._tool_err("基於安全護欄，vtpulse_export_clips 不接受自訂輸出路徑參數。")
            raw_fmt = arguments.get("format")
            fmt_str = str(raw_fmt).strip().lower() if (raw_fmt is not None and str(raw_fmt).strip()) else "clips"
            if fmt_str not in VALID_EXPORT_FORMATS:
                return self._tool_err(
                    f"不支援的 format 參數（僅允許 {', '.join(VALID_EXPORT_FORMATS)}）。"
                )
            try:
                status, data = self.bridge.request_json(
                    "POST",
                    "/api/export_clips",
                    {"format": fmt_str},
                    timeout_sec=max(self.bridge.timeout_sec, 30.0),
                )
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"匯出切片或時間軸失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_export_clips_payload(data))

        if name == "vtpulse_glossary":
            for forbidden_k in ("file", "file_path", "import_path", "path", "dir"):
                if forbidden_k in arguments and arguments[forbidden_k] is not None:
                    return self._tool_err("基於安全護欄，vtpulse_glossary 不接受任意檔案匯入路徑。")
            g_act = str(arguments.get("action") or "").strip().lower()
            if g_act not in VALID_GLOSSARY_ACTIONS:
                return self._tool_err(
                    f"不支援的 action 參數（僅允許 {', '.join(VALID_GLOSSARY_ACTIONS)}）。"
                )
            if g_act == "list":
                raw_cat = arguments.get("category")
                cat_q = _clean_text_strict(raw_cat, 120) if raw_cat is not None else ""
                path = "/api/glossary"
                if cat_q:
                    path = f"/api/glossary?category={urllib.parse.quote(cat_q, safe='')}"
                try:
                    status, data = self.bridge.request_json("GET", path)
                except RuntimeError as exc:
                    return self._tool_err(str(exc))
                if status >= 400 or data.get("ok") is False:
                    return self._tool_err(str(data.get("error") or f"查詢專名詞庫失敗（HTTP {status}）。"))
                return self._tool_ok(_sanitize_glossary_list_payload(data))

            if not self.allow_pipeline:
                return self._tool_err(
                    f"已拒絕呼叫 vtpulse_glossary (action={g_act})：詞庫寫入操作預設關閉。"
                    "請至 VTPulse「系統設定 → 進階 MCP」勾選「允許外部 AI 操控剪輯與分析管線（--allow-pipeline）」並重新寫入設定檔後再使用。"
                )
            raw_cat = arguments.get("category")
            ok_cat, cat_or_err = _validate_logical_glossary_category(raw_cat, field_name="category", max_len=120)
            if not ok_cat:
                return self._tool_err(cat_or_err)
            cat_clean = cat_or_err
            raw_entries = arguments.get("entries")
            clean_entries: List[str] = []
            if raw_entries is not None:
                if not isinstance(raw_entries, list):
                    return self._tool_err("entries 必須為字串陣列。")
                if len(raw_entries) > MAX_GLOSSARY_ENTRIES_BATCH:
                    return self._tool_err(f"單次最多僅允許新增 {MAX_GLOSSARY_ENTRIES_BATCH} 筆詞條。")
                for idx, item in enumerate(raw_entries, start=1):
                    if not isinstance(item, str):
                        return self._tool_err(f"entries 第 {idx} 項必須為字串。")
                    ce = _sanitize_no_sensitive_or_path(item, MAX_GLOSSARY_ENTRY_LEN, replace_path_with="")
                    if ce:
                        clean_entries.append(ce)
            if g_act == "add_entries" and not clean_entries:
                return self._tool_err("add_entries 必須提供至少 1 筆有效詞條。")
            try:
                status, data = self.bridge.request_json(
                    "POST",
                    "/api/glossary/edit",
                    {"action": g_act, "category": cat_clean, "entries": clean_entries},
                )
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"更新專名詞庫失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_glossary_edit_payload(data))

        if name == "vtpulse_streamer_memory":
            m_act = str(arguments.get("action") or "").strip().lower()
            if m_act not in VALID_MEMORY_ACTIONS:
                return self._tool_err(
                    f"不支援的 action 參數（僅允許 {', '.join(VALID_MEMORY_ACTIONS)}）。"
                )
            raw_st = arguments.get("streamer")
            st_clean = _clean_text_strict(raw_st, MAX_STREAMER_LEN) if raw_st is not None else ""
            if st_clean and ("\\" in st_clean or "/" in st_clean or ".." in st_clean):
                return self._tool_err("streamer 不可包含磁碟路徑或斜線。")

            if m_act == "get":
                path = "/api/streamer_memory"
                if st_clean:
                    path = f"/api/streamer_memory?streamer={urllib.parse.quote(st_clean, safe='')}"
                try:
                    status, data = self.bridge.request_json("GET", path)
                except RuntimeError as exc:
                    return self._tool_err(str(exc))
                if status >= 400 or data.get("ok") is False:
                    return self._tool_err(str(data.get("error") or f"查詢主播記憶失敗（HTTP {status}）。"))
                return self._tool_ok(_sanitize_streamer_memory_payload(data))

            if not self.allow_pipeline:
                return self._tool_err(
                    f"已拒絕呼叫 vtpulse_streamer_memory (action={m_act})：主播記憶寫入操作預設關閉。"
                    "請至 VTPulse「系統設定 → 進階 MCP」勾選「允許外部 AI 操控剪輯與分析管線（--allow-pipeline）」並重新寫入設定檔後再使用。"
                )
            if not st_clean:
                return self._tool_err("streamer 必須為非空字串。")
            payload = {"action": m_act, "streamer": st_clean}
            if m_act == "append_notes":
                raw_notes = arguments.get("notes")
                if not isinstance(raw_notes, str):
                    return self._tool_err("append_notes 必須提供非空字串 notes。")
                clean_notes = _sanitize_no_sensitive_or_path(raw_notes, MAX_MEMORY_NOTES_LEN, replace_path_with="")
                if not clean_notes:
                    return self._tool_err("notes 不可為空或僅包含控制字元。")
                payload["notes"] = clean_notes
            else:
                raw_terms = arguments.get("terms")
                if not isinstance(raw_terms, list) or not raw_terms or len(raw_terms) > MAX_MEMORY_TERMS_BATCH:
                    return self._tool_err(f"add_terms 必須提供 1～{MAX_MEMORY_TERMS_BATCH} 筆詞條陣列。")
                clean_terms: List[str] = []
                for idx, item in enumerate(raw_terms, start=1):
                    if not isinstance(item, str):
                        return self._tool_err(f"terms 第 {idx} 項必須為字串。")
                    ct = _sanitize_no_sensitive_or_path(item, 60, replace_path_with="")
                    if ct:
                        clean_terms.append(ct)
                if not clean_terms:
                    return self._tool_err("terms 必須包含至少 1 筆有效詞條。")
                payload["terms"] = clean_terms
            try:
                status, data = self.bridge.request_json("POST", "/api/streamer_memory/update", payload)
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"更新主播記憶失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_streamer_memory_payload(data))

        if name == "vtpulse_separate_vocals":
            for forbidden_k in ("output_path", "output_dir", "input_path", "file_path", "path", "dir"):
                if forbidden_k in arguments and arguments[forbidden_k] is not None:
                    return self._tool_err("基於安全護欄，vtpulse_separate_vocals 不接受本機磁碟路徑參數。")
            ok_sk, sk_or_err = _validate_logical_stream_key(arguments.get("stream_key"))
            if not ok_sk:
                return self._tool_err(sk_or_err)
            payload = {"stream_key": sk_or_err}
            if arguments.get("stem_mode") is not None and str(arguments.get("stem_mode")).strip() != "":
                sm = str(arguments.get("stem_mode")).strip().lower()
                if sm not in VALID_STEM_MODES:
                    return self._tool_err(f"不支援的 stem_mode 參數（僅允許 {', '.join(VALID_STEM_MODES)}）。")
                payload["stem_mode"] = sm
            if arguments.get("output_format") is not None and str(arguments.get("output_format")).strip() != "":
                of = str(arguments.get("output_format")).strip().lower()
                if of not in VALID_AUDIO_OUTPUT_FORMATS:
                    return self._tool_err(
                        f"不支援的 output_format 參數（僅允許 {', '.join(VALID_AUDIO_OUTPUT_FORMATS)}）。"
                    )
                payload["output_format"] = of
            if arguments.get("dereverb") is not None:
                if not isinstance(arguments.get("dereverb"), bool):
                    return self._tool_err("dereverb 必須為布林值。")
                payload["dereverb"] = bool(arguments.get("dereverb"))
            try:
                status, data = self.bridge.request_json("POST", "/api/separate_vocals", payload)
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"排入人聲分離失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_separate_vocals_payload(data))

        if name == "vtpulse_transcribe":
            for forbidden_k in ("output_path", "output_dir", "input_path", "file_path", "path", "dir"):
                if forbidden_k in arguments and arguments[forbidden_k] is not None:
                    return self._tool_err("基於安全護欄，vtpulse_transcribe 不接受本機磁碟路徑參數。")
            ok_sk, sk_or_err = _validate_logical_stream_key(arguments.get("stream_key"))
            if not ok_sk:
                return self._tool_err(sk_or_err)
            payload = {"stream_key": sk_or_err}
            if arguments.get("glossary_category") is not None and str(arguments.get("glossary_category")).strip() != "":
                ok_gc, gc_or_err = _validate_logical_glossary_category(
                    arguments.get("glossary_category"),
                    field_name="glossary_category",
                    max_len=120,
                )
                if not ok_gc:
                    return self._tool_err(gc_or_err)
                payload["glossary_category"] = gc_or_err
            if arguments.get("diarize_enabled") is not None:
                if not isinstance(arguments.get("diarize_enabled"), bool):
                    return self._tool_err("diarize_enabled 必須為布林值。")
                payload["diarize_enabled"] = bool(arguments.get("diarize_enabled"))
            if arguments.get("speakers") is not None:
                raw_spk = arguments.get("speakers")
                if isinstance(raw_spk, bool) or not isinstance(raw_spk, int) or not (2 <= raw_spk <= 6):
                    return self._tool_err("speakers 必須為 2 至 6 之間的整數。")
                payload["speakers"] = raw_spk
            if arguments.get("diarize_output_mode") is not None and str(arguments.get("diarize_output_mode")).strip() != "":
                dom = str(arguments.get("diarize_output_mode")).strip().lower()
                if dom not in VALID_DIARIZE_OUTPUT_MODES:
                    return self._tool_err(
                        f"不支援的 diarize_output_mode 參數（僅允許 {', '.join(VALID_DIARIZE_OUTPUT_MODES)}）。"
                    )
                payload["diarize_output_mode"] = dom
            if arguments.get("translate_target") is not None and str(arguments.get("translate_target")).strip() != "":
                tt = _clean_text_strict(arguments.get("translate_target"), 20)
                if tt not in VALID_TRANSLATE_TARGETS:
                    return self._tool_err(
                        f"不支援的 translate_target 語言代碼（允許：{', '.join(VALID_TRANSLATE_TARGETS)}）。"
                    )
                if tt != "none":
                    payload["translate_target"] = tt
            try:
                status, data = self.bridge.request_json("POST", "/api/transcribe", payload)
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"排入轉 SRT 字幕失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_transcribe_payload(data))

        if name == "vtpulse_create_relay_or_collab":
            for forbidden_k in ("output_path", "output_dir", "folder_path", "path", "dir", "dest"):
                if forbidden_k in arguments and arguments[forbidden_k] is not None:
                    return self._tool_err("基於安全護欄，vtpulse_create_relay_or_collab 不接受自訂磁碟路徑參數。")
            p_mode = str(arguments.get("mode") or "").strip().lower()
            if p_mode not in VALID_PROJECT_MODES:
                return self._tool_err(f"不支援的 mode 參數（僅允許 {', '.join(VALID_PROJECT_MODES)}）。")
            raw_title = arguments.get("title")
            if not isinstance(raw_title, str) or not raw_title.strip():
                return self._tool_err("title 必須為非空字串。")
            clean_title = _sanitize_no_sensitive_or_path(raw_title, 120, replace_path_with="")
            if not clean_title or ".." in clean_title:
                return self._tool_err("title 不可為空或包含不合法目錄符號。")
            raw_members = arguments.get("members")
            if not isinstance(raw_members, list) or not raw_members:
                return self._tool_err("members 必須為非空陣列。")
            if len(raw_members) > MAX_PROJECT_MEMBERS:
                return self._tool_err(f"members 單次上限為 {MAX_PROJECT_MEMBERS} 筆。")
            clean_members: List[Dict[str, Any]] = []
            for idx, mem in enumerate(raw_members, start=1):
                if not isinstance(mem, dict):
                    return self._tool_err(f"members 第 {idx} 項必須為物件。")
                m_name = _sanitize_no_sensitive_or_path(mem.get("name"), MAX_STREAMER_LEN, replace_path_with="")
                if not m_name:
                    return self._tool_err(f"members 第 {idx} 項缺少有效 name。")
                ok_u, u_or_err = _validate_public_http_url(mem.get("url"))
                if not ok_u:
                    return self._tool_err(f"members 第 {idx} 項網址無效：{u_or_err}")
                row: Dict[str, Any] = {"name": m_name, "url": u_or_err}
                if mem.get("start_utc") is not None and str(mem.get("start_utc")).strip() != "":
                    row["start_utc"] = _clean_text_strict(mem.get("start_utc"), 64)
                if mem.get("role") is not None and str(mem.get("role")).strip() != "":
                    row["role"] = _clean_text_strict(mem.get("role"), 40)
                if mem.get("order") is not None:
                    raw_ord = mem.get("order")
                    if isinstance(raw_ord, bool) or not isinstance(raw_ord, int) or raw_ord < 1:
                        return self._tool_err(f"members 第 {idx} 項的 order 必須為大於或等於 1 的整數。")
                    row["order"] = raw_ord
                clean_members.append(row)
            try:
                status, data = self.bridge.request_json(
                    "POST",
                    "/api/schedules/relay_or_collab",
                    {"mode": p_mode, "title": clean_title, "members": clean_members},
                )
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"建立企劃排程失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_relay_or_collab_payload(data))

        if name == "vtpulse_start_relay":
            for forbidden_k in ("output_path", "output_dir", "folder_path", "path", "dir", "dest", "file_path"):
                if forbidden_k in arguments and arguments[forbidden_k] is not None:
                    return self._tool_err("基於安全護欄，vtpulse_start_relay 不接受本機磁碟路徑參數。")
            raw_keys = arguments.get("stream_keys")
            if not isinstance(raw_keys, list) or not raw_keys:
                return self._tool_err("stream_keys 必須為非空字串陣列。")
            if len(raw_keys) > MAX_RELAY_STREAM_KEYS:
                return self._tool_err(f"stream_keys 單次上限為 {MAX_RELAY_STREAM_KEYS} 筆。")
            clean_keys: List[str] = []
            for idx, item in enumerate(raw_keys, start=1):
                ok_sk, sk_or_err = _validate_logical_stream_key(item, field_name=f"stream_keys[{idx}]")
                if not ok_sk:
                    return self._tool_err(sk_or_err)
                clean_keys.append(sk_or_err)
            raw_on_err = arguments.get("on_error")
            on_err_str = str(raw_on_err).strip().lower() if (raw_on_err is not None and str(raw_on_err).strip()) else "continue"
            if on_err_str not in VALID_RELAY_ON_ERROR:
                return self._tool_err(f"不支援的 on_error 參數（僅允許 {', '.join(VALID_RELAY_ON_ERROR)}）。")
            raw_diar = arguments.get("diarize_enabled")
            if raw_diar is not None and not isinstance(raw_diar, bool):
                return self._tool_err("diarize_enabled 必須為布林值。")
            raw_gcat = arguments.get("glossary_category")
            clean_gcat = ""
            if raw_gcat is not None and str(raw_gcat).strip() != "":
                ok_gc, gc_or_err = _validate_logical_glossary_category(
                    raw_gcat,
                    field_name="glossary_category",
                    max_len=120,
                )
                if not ok_gc:
                    return self._tool_err(gc_or_err)
                clean_gcat = gc_or_err
            payload_relay: Dict[str, Any] = {
                "stream_keys": clean_keys,
                "glossary_category": clean_gcat,
                "diarize_enabled": bool(raw_diar) if raw_diar is not None else False,
                "search_query": _sanitize_no_sensitive_or_path(arguments.get("search_query"), MAX_TITLE_LEN, replace_path_with=""),
                "on_error": on_err_str,
            }
            try:
                status, data = self.bridge.request_json("POST", "/api/relay/start", payload_relay)
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"啟動自動接力管線失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_relay_start_payload(data))

        if name == "vtpulse_cancel_relay":
            raw_jid = arguments.get("job_id")
            if not isinstance(raw_jid, str) or not raw_jid.strip():
                return self._tool_err("job_id 必須為非空字串。")
            jid_str = _clean_text_strict(raw_jid, 64)
            if not jid_str or "\\" in jid_str or "/" in jid_str or ".." in jid_str:
                return self._tool_err("job_id 格式無效（不可包含路徑符號）。")
            try:
                status, data = self.bridge.request_json("POST", "/api/relay/cancel", {"job_id": jid_str})
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"取消自動接力管線失敗（HTTP {status}）。"))
            return self._tool_ok(_sanitize_relay_cancel_payload(data))

        if name == "vtpulse_install_env_component":
            raw_comp = arguments.get("component")
            if not isinstance(raw_comp, str) or not raw_comp.strip():
                return self._tool_err(
                    f"component 必須為官方白名單字串（允許：{', '.join(VALID_ENV_INSTALL_COMPONENTS)}）。"
                )
            comp = raw_comp.strip().lower()
            if comp not in VALID_ENV_INSTALL_COMPONENTS:
                return self._tool_err(
                    f"已拒絕非白名單環境元件（僅允許：{', '.join(VALID_ENV_INSTALL_COMPONENTS)}，嚴禁自訂網址、路徑或任意指令）。"
                )
            try:
                status, data = self.bridge.request_json(
                    "POST",
                    "/api/env_install",
                    {"component": comp},
                    timeout_sec=max(self.bridge.timeout_sec, 60.0),
                )
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            cleaned = _sanitize_env_install_payload(data, fallback_component=comp)
            if status >= 400 or not cleaned["ok"]:
                return self._tool_err(
                    cleaned["message"] or str(data.get("error") or f"安裝環境元件失敗（HTTP {status}）。")
                )
            return self._tool_ok(cleaned)

        return self._tool_err(f"不支援或未授權的工具名稱：{name}")

    def handle_message(self, msg: Any) -> Optional[Dict[str, Any]]:
        """處理單筆已解析的 JSON-RPC 2.0 訊息；通知類訊息回傳 None（絕不輸出）。"""
        if not isinstance(msg, dict):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request: message must be a JSON object."},
            }

        has_id = "id" in msg
        req_id = msg.get("id")

        # 任何沒有 id 的 JSON-RPC 通知（含 notifications/initialized）皆靜默處理，不可回傳任何內容
        if not has_id:
            return None

        if not _is_valid_jsonrpc_id(req_id):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request: id must be a string, number, or null."},
            }

        if msg.get("jsonrpc") != "2.0":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32600, "message": "Invalid Request: jsonrpc must be '2.0'."},
            }

        try:
            method = msg.get("method")
            if not isinstance(method, str) or not method.strip():
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32600, "message": "Invalid Request: missing method."},
                }

            params = msg.get("params")
            if params is None:
                params = {}
            if not isinstance(params, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "Invalid params: expected JSON object."},
                }

            if method == "initialize":
                raw_proto = params.get("protocolVersion")
                if raw_proto is None:
                    client_proto = DEFAULT_PROTOCOL_VERSION
                elif not isinstance(raw_proto, str):
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32602, "message": "Invalid params: protocolVersion must be a string."},
                    }
                else:
                    stripped_proto = raw_proto.strip()
                    if len(stripped_proto) > MAX_PROTOCOL_VERSION_LEN:
                        return {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {
                                "code": -32602,
                                "message": f"Invalid params: protocolVersion exceeds maximum length ({MAX_PROTOCOL_VERSION_LEN}).",
                            },
                        }
                    client_proto = _clean_text_strict(stripped_proto, MAX_PROTOCOL_VERSION_LEN) or DEFAULT_PROTOCOL_VERSION
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": client_proto,
                        "capabilities": {"tools": {}},
                        "serverInfo": {
                            "name": SERVER_NAME,
                            "version": SERVER_VERSION,
                        },
                    },
                }

            if method == "ping":
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}

            if method == "tools/list":
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"tools": self.get_tool_definitions()},
                }

            if method == "tools/call":
                tool_name = params.get("name")
                if not isinstance(tool_name, str) or not tool_name.strip():
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32602, "message": "Invalid params: missing tool name."},
                    }
                tool_args = params.get("arguments")
                if tool_args is None:
                    tool_args = {}
                if not isinstance(tool_args, dict):
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32602, "message": "Invalid params: arguments must be a JSON object."},
                    }
                call_result = self._call_tool(tool_name.strip(), tool_args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": call_result,
                }

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {_clean_text_strict(method, 100)}"},
            }
        except Exception as exc:
            safe_exc = _sanitize_no_sensitive_or_path(_mask_token(str(exc), self.bridge._cached_token), 300)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32603, "message": f"Internal error: {safe_exc}"},
            }

    def handle_raw_line(self, raw_line: str) -> Optional[Dict[str, Any]]:
        """解析單行 JSON-RPC 輸入並回傳回應物件（空白行或通知回傳 None）。"""
        raw_str = str(raw_line or "")
        if len(raw_str.rstrip("\r\n")) > MAX_JSONRPC_LINE_CHARS:
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request: JSON-RPC line exceeds maximum allowed length (1 MB)."},
            }
        line = raw_str.lstrip("\ufeff").strip()
        if not line:
            return None
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError as exc:
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc.msg}"},
            }
        except RecursionError:
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error: JSON nesting depth exceeded."},
            }
        return self.handle_message(parsed)


def _configure_utf8_stdio() -> Tuple[Any, Any, Any]:
    """確保 stdin／stdout／stderr 在 Windows 下強制採用 UTF-8，避免中文標題或備註發生編碼錯誤。"""
    stdin = sys.stdin
    stdout = sys.stdout
    stderr = sys.stderr
    try:
        if hasattr(stdin, "reconfigure"):
            stdin.reconfigure(encoding="utf-8", errors="replace")
        elif hasattr(stdin, "buffer"):
            stdin = io.TextIOWrapper(stdin.buffer, encoding="utf-8", errors="replace")
    except Exception:
        pass
    try:
        if hasattr(stdout, "reconfigure"):
            stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True, newline="\n")
        elif hasattr(stdout, "buffer"):
            stdout = io.TextIOWrapper(stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True, newline="\n")
    except Exception:
        pass
    try:
        if hasattr(stderr, "reconfigure"):
            stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    return stdin, stdout, stderr


def serve_stdio(server: VTPulseMCPServer) -> int:
    """以標準 stdio 逐行讀取 JSON-RPC 2.0 請求並輸出單行 JSON 回應（含單行上限與優雅斷線處理）。"""
    stdin, stdout, stderr = _configure_utf8_stdio()
    while True:
        raw_line = stdin.readline(MAX_JSONRPC_LINE_CHARS + 1)
        if not raw_line:
            break
        oversized = False
        if len(raw_line) > MAX_JSONRPC_LINE_CHARS:
            if not raw_line.endswith("\n"):
                oversized = True
                while True:
                    chunk = stdin.readline(65536)
                    if not chunk or chunk.endswith("\n"):
                        break
            elif len(raw_line.rstrip("\r\n")) > MAX_JSONRPC_LINE_CHARS:
                oversized = True

        if oversized:
            resp: Optional[Dict[str, Any]] = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {
                    "code": -32600,
                    "message": "Invalid Request: JSON-RPC line exceeds maximum allowed length (1 MB).",
                },
            }
        else:
            try:
                resp = server.handle_raw_line(raw_line)
            except Exception as exc:
                safe_exc = _sanitize_no_sensitive_or_path(
                    _mask_token(str(exc), server.bridge._cached_token),
                    300,
                )
                try:
                    stderr.write(f"[vtpulse-mcp] unhandled error: {safe_exc}\n")
                    stderr.flush()
                except Exception:
                    pass
                resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32603, "message": f"Internal error: {safe_exc}"},
                }
        if resp is not None:
            try:
                line_out = json.dumps(resp, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            except (TypeError, ValueError):
                fallback_id = resp.get("id") if isinstance(resp, dict) and _is_valid_jsonrpc_id(resp.get("id")) else None
                line_out = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": fallback_id,
                        "error": {"code": -32603, "message": "Internal error: failed to serialize response."},
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            try:
                stdout.write(line_out + "\n")
                stdout.flush()
            except BrokenPipeError:
                return 0
            except OSError as exc:
                if getattr(exc, "errno", None) in (22, 32):
                    return 0
                raise
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="VTPulse 本機 MCP 伺服器（stdio JSON-RPC 2.0，僅連線至 127.0.0.1 本機橋接）"
    )
    parser.add_argument(
        "--config",
        default="",
        help="指定 bridge_config.json 路徑（預設為 browser_extension/bridge_config.json）。",
    )
    parser.add_argument(
        "--allow-stop",
        action="store_true",
        default=False,
        help="顯式啟用 vtpulse_stop 工具（預設停用，啟用後亦僅允許指定單一 stream_key）。",
    )
    parser.add_argument(
        "--allow-pipeline",
        action="store_true",
        default=False,
        help="顯式啟用剪輯、分析與環境安裝等寫入／觸發型管線工具（預設停用）。",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=BRIDGE_TIMEOUT_SEC,
        help="本機橋接 HTTP 逾時秒數（預設 10 秒，有效範圍 1～300 秒）。",
    )
    args = parser.parse_args(argv)

    env_allow_stop = os.environ.get("VTPULSE_MCP_ALLOW_STOP", "").strip().lower() in ("1", "true", "yes")
    env_allow_pipeline = os.environ.get("VTPULSE_MCP_ALLOW_PIPELINE", "").strip().lower() in ("1", "true", "yes")
    allow_stop = bool(args.allow_stop or env_allow_stop)
    allow_pipeline = bool(args.allow_pipeline or env_allow_pipeline)
    cfg_path = Path(args.config) if str(args.config or "").strip() else _default_bridge_config_path()

    eff_timeout = _clamp_timeout_sec(args.timeout, default=BRIDGE_TIMEOUT_SEC)
    client = BridgeClient(config_path=cfg_path, timeout_sec=eff_timeout)
    server = VTPulseMCPServer(client, allow_stop=allow_stop, allow_pipeline=allow_pipeline)
    return serve_stdio(server)


if __name__ == "__main__":
    raise SystemExit(main())
