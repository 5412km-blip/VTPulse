"""vtpulse_mcp_server.py - 獨立、零第三方依賴的 VTPulse 本機 MCP 伺服器（stdio JSON-RPC 2.0）

透過只綁定 127.0.0.1 的 local_bridge.py 本機 HTTP 橋接，將嚴格白名單工具安全暴露給
Claude Desktop、Cursor 等支援 MCP（Model Context Protocol）的外部 AI 用戶端：
- 零第三方套件依賴，僅使用 Python 3.9+ 標準函式庫。
- stdout 嚴格僅輸出單行 UTF-8 JSON-RPC 2.0 訊息，所有診斷與警告皆導向 stderr。
- 目標主機強制鎖死為 127.0.0.1，動態讀取 browser_extension/bridge_config.json 的埠號與 Token，
  且所有回傳與錯誤日誌皆經過 Token 遮罩。
- vtpulse_stop 預設停用，僅於顯式指定 --allow-stop 或 VTPULSE_MCP_ALLOW_STOP=1 時啟用，
  且強制要求單一明確 stream_key（拒絕 all／萬用字元）。
"""

from __future__ import annotations

import argparse
import io
import ipaddress
import json
import math
import os
import re
import sys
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

MAX_BATCH_URLS = 50
MAX_TITLE_LEN = 200
MAX_NOTE_LEN = 500
MAX_STREAM_KEY_LEN = 200

_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")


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
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return True
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NETWORK:
        return True
    return False


def _validate_public_http_url(raw_url: Any) -> Tuple[bool, str]:
    """嚴格驗證僅允許公開 http:// 或 https:// 網址，拒絕 file://、本機路徑、控制字元與內網位址。"""
    if not isinstance(raw_url, str):
        return False, "網址必須為字串。"
    u = raw_url.strip()
    if not u:
        return False, "網址不可為空。"
    if len(u) > 2048:
        return False, "網址長度超過上限（2048 字元）。"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in u):
        return False, "網址不可包含控制字元。"
    try:
        parsed = urllib.parse.urlsplit(u)
    except ValueError:
        return False, "網址格式無效。"
    if parsed.scheme.lower() not in ("http", "https"):
        return False, "僅允許 http:// 或 https:// 公開網址（已拒絕非 HTTP 協定或本機路徑）。"
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False, "網址缺少有效主機名稱。"
    if host in ("localhost", "localhost.localdomain") or host.endswith(".localhost") or host.endswith(".local"):
        return False, "已拒絕指向本機或區域網路的網址。"
    ip_cand = host.split("%", 1)[0]
    try:
        ip_obj = ipaddress.ip_address(ip_cand)
    except ValueError:
        ip_obj = None
    if ip_obj is not None and _is_disallowed_ip(ip_obj):
        return False, "已拒絕指向本機或私有網段的 IP 位址。"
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
MAX_STREAMER_LEN = 100
MAX_SOURCE_URL_LEN = 300
VALID_LIVE_QUALITIES = ("best", "1080p", "720p", "480p", "audio_only")
VALID_ENV_INSTALL_COMPONENTS = ("yt_dlp", "streamlink", "ffmpeg", "deno", "cuda_runtime")
VALID_LIBRARY_KINDS = ("live_recording", "vod", "range", "external")

_MCP_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"'<>|;,)\]]+")
_MCP_UNC_PATH_RE = re.compile(r"\\\\[^\s\"'<>|;,)\]]+")
_MCP_UNIX_HOME_RE = re.compile(r"(?i)/(?:Users|home)/[^\s\"'<>|;,)\]]+")
_MCP_WEBHOOK_RE = re.compile(
    r"(https?://script\.google(?:usercontent)?\.com/(?:a/)?macros/s/)([^/\s\"'<>]+)",
    re.IGNORECASE,
)
_MCP_SECRET_PATTERNS = (
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{12,}\b"), "<REDACTED_KEY>"),
    (re.compile(r"\bsk-[0-9A-Za-z\-_]{10,}\b"), "<REDACTED_KEY>"),
    (re.compile(r"\bhf_[0-9A-Za-z]{10,}\b"), "<REDACTED_KEY>"),
    (re.compile(r"(?i)(Bearer\s+)([0-9A-Za-z\-_\.]{6,})"), r"\1***"),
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
    s = _MCP_WIN_PATH_RE.sub(replace_path_with, s)
    s = _MCP_UNC_PATH_RE.sub(replace_path_with, s)
    s = _MCP_UNIX_HOME_RE.sub(replace_path_with, s)
    return s.strip()[:max_len]


def _sanitize_library_payload(data: Any, max_items: int = MAX_LIBRARY_LIMIT) -> Dict[str, Any]:
    """清洗 /api/library 回傳：嚴格白名單摘要欄位、截斷長度、移除控制字元與任何本機硬碟路徑。"""
    src = data if isinstance(data, dict) else {}
    raw_items = src.get("items")
    cleaned: List[Dict[str, Any]] = []
    cap = max(1, min(int(max_items), MAX_LIBRARY_LIMIT))
    if isinstance(raw_items, list):
        for it in raw_items[:cap]:
            if not isinstance(it, dict):
                continue
            raw_url = _clean_text_strict(it.get("source_url"), MAX_SOURCE_URL_LEN)
            if raw_url and not raw_url.lower().startswith(("http://", "https://")):
                raw_url = ""
            raw_kind = _clean_text_strict(it.get("kind"), 32).lower()
            kind = raw_kind if raw_kind in VALID_LIBRARY_KINDS else "vod"
            try:
                seg_cnt = max(0, int(it.get("segment_count") or 0))
            except (TypeError, ValueError):
                seg_cnt = 0
            try:
                clip_cnt = max(0, int(it.get("clip_count") or 0))
            except (TypeError, ValueError):
                clip_cnt = 0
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
    try:
        total = max(len(cleaned), int(src.get("total", len(cleaned)) or len(cleaned)))
    except (TypeError, ValueError):
        total = len(cleaned)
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
    """清洗 /api/highlights 回傳：移除控制字元並截斷標題／摘要長度，降低外部網頁／LLM 輸出夥帶超長提示詞注入風險。"""
    src = data if isinstance(data, dict) else {}
    raw_items = src.get("highlights")
    items: List[Dict[str, Any]] = []
    if isinstance(raw_items, list):
        for it in raw_items[:MAX_HIGHLIGHT_ITEMS]:
            if not isinstance(it, dict):
                continue
            row = dict(it)
            row["title"] = _clean_text_strict(it.get("title"), MAX_TITLE_LEN)
            row["reason"] = _clean_text_strict(it.get("reason"), MAX_HIGHLIGHT_REASON_LEN)
            items.append(row)
    out = dict(src)
    out["title"] = _clean_text_strict(src.get("title"), MAX_TITLE_LEN)
    out["url"] = _clean_text_strict(src.get("url"), 2048)
    out["highlights"] = items
    out["count"] = len(items)
    return out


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
                    ca = _clean_text_strict(a, MAX_CHANNEL_NAME_LEN)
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
                "name": _clean_text_strict(ch.get("name"), MAX_CHANNEL_NAME_LEN),
                "channel_url": _clean_text_strict(ch.get("channel_url"), MAX_CHANNEL_URL_LEN),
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
            try:
                sched_ts = float(it.get("scheduled_start_ts") or 0.0)
                if not math.isfinite(sched_ts) or sched_ts < 0.0:
                    sched_ts = 0.0
            except (TypeError, ValueError):
                sched_ts = 0.0
            items_clean.append(
                {
                    "title": _clean_text_strict(it.get("title"), MAX_TITLE_LEN),
                    "status": _clean_text_strict(it.get("status"), 30),
                    "scheduled_start_ts": sched_ts,
                    "scheduled_start_time": _clean_text_strict(it.get("scheduled_start_time"), 64),
                    "url": _clean_text_strict(it.get("url"), MAX_CHANNEL_URL_LEN),
                }
            )
    return {
        "ok": bool(src.get("ok", True)),
        "channel_name": _clean_text_strict(src.get("channel_name"), MAX_CHANNEL_NAME_LEN),
        "channel_url": _clean_text_strict(src.get("channel_url"), MAX_CHANNEL_URL_LEN),
        "resolved_from": _clean_text_strict(src.get("resolved_from"), 30),
        "count": len(items_clean),
        "items": items_clean,
    }


def _sanitize_schedule_payload(data: Any) -> Dict[str, Any]:
    """清洗 /api/schedule_live 回傳摘要。"""
    src = data if isinstance(data, dict) else {}
    sched = src.get("schedule") if isinstance(src.get("schedule"), dict) else src
    out: Dict[str, Any] = {
        "ok": bool(src.get("ok", True)),
        "schedule": {
            "id": _clean_text_strict(sched.get("id"), 64),
            "url": _clean_text_strict(sched.get("url"), MAX_CHANNEL_URL_LEN),
            "mode": _clean_text_strict(sched.get("mode"), 40),
            "status": _clean_text_strict(sched.get("status"), 40),
            "title": _clean_text_strict(sched.get("title"), MAX_TITLE_LEN),
            "streamer": _clean_text_strict(sched.get("streamer"), MAX_CHANNEL_NAME_LEN),
            "quality": _clean_text_strict(sched.get("quality"), 30),
            "category": _clean_text_strict(sched.get("category"), MAX_CHANNEL_NAME_LEN),
            "scheduled_start_ts": float(sched.get("scheduled_start_ts") or 0.0),
            "scheduled_start_time": _clean_text_strict(sched.get("scheduled_start_time"), 64),
            "window_end_ts": float(sched.get("window_end_ts") or 0.0),
            "window_end_time": _clean_text_strict(sched.get("window_end_time"), 64),
        },
    }
    if src.get("local_only"):
        out["local_only"] = True
    warn = _clean_text_strict(src.get("local_only_warning"), 300)
    if warn:
        out["local_only_warning"] = warn
    return out


class BridgeClient:
    """動態讀取 bridge_config.json 並強制僅連線至 127.0.0.1 的本機橋接客戶端。"""

    def __init__(
        self,
        config_path: Optional[Path] = None,
        timeout_sec: float = BRIDGE_TIMEOUT_SEC,
    ) -> None:
        self.config_path = Path(config_path) if config_path is not None else _default_bridge_config_path()
        self.timeout_sec = float(timeout_sec)
        self._cached_sig: Optional[Tuple[int, int]] = None
        self._cached_port: int = DEFAULT_BRIDGE_PORT
        self._cached_token: str = ""
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def load_config(self) -> Tuple[int, str]:
        """動態讀取最新 port 與 token；檔案異動時自動重讀。"""
        if not self.config_path.is_file():
            raise RuntimeError(
                "VTPulse local bridge pairing file (bridge_config.json) not found. "
                "Please start VTPulse and make sure Local Bridge is enabled."
            )
        st = self.config_path.stat()
        sig = (int(st.st_mtime_ns), int(st.st_size))
        if self._cached_sig != sig:
            try:
                raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            except Exception as exc:
                raise RuntimeError(f"Failed to parse bridge_config.json: {exc}") from exc
            if not isinstance(raw, dict):
                raise RuntimeError("Invalid bridge_config.json format (expected JSON object).")
            try:
                port = int(raw.get("port", DEFAULT_BRIDGE_PORT))
            except (TypeError, ValueError) as exc:
                raise RuntimeError("Invalid port in bridge_config.json.") from exc
            if not (1024 <= port <= 65535):
                raise RuntimeError("Port in bridge_config.json must be between 1024 and 65535.")
            token = str(raw.get("token") or "").strip()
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
        """強制只向 127.0.0.1 發送本機橋接 HTTP 請求，並遮罩任何可能外洩的 Token。"""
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
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"

        req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
        eff_timeout = float(timeout_sec) if timeout_sec is not None else self.timeout_sec
        try:
            with self._opener.open(req, timeout=eff_timeout) as resp:
                raw_body = resp.read(256 * 1024).decode("utf-8", errors="replace")
                status = int(resp.status)
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            try:
                raw_body = exc.read(65536).decode("utf-8", errors="replace")
            except Exception:
                raw_body = ""
            safe_body = _mask_token(raw_body, token)
            try:
                parsed_err = json.loads(safe_body) if safe_body.strip() else {}
            except Exception:
                parsed_err = {"ok": False, "error": safe_body or f"HTTP {status}"}
            if not isinstance(parsed_err, dict):
                parsed_err = {"ok": False, "error": str(parsed_err)}
            if "error" in parsed_err:
                parsed_err["error"] = _mask_token(str(parsed_err["error"]), token)
            return status, parsed_err
        except (ConnectionRefusedError, urllib.error.URLError, TimeoutError, OSError) as exc:
            safe_err = _mask_token(str(exc), token)
            raise RuntimeError(
                f"Unable to connect to local VTPulse bridge (127.0.0.1:{port}). "
                f"Please make sure VTPulse is running ({safe_err})."
            ) from exc

        safe_body = _mask_token(raw_body, token)
        try:
            parsed = json.loads(safe_body) if safe_body.strip() else {}
        except Exception as exc:
            raise RuntimeError(f"VTPulse local bridge returned non-JSON response: {safe_body[:160]}") from exc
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
    ) -> None:
        self.bridge = bridge_client
        self.allow_stop = bool(allow_stop)

    def get_tool_definitions(self) -> List[Dict[str, Any]]:
        tools: List[Dict[str, Any]] = [
            {
                "name": "vtpulse_status",
                "description": "查詢 VTPulse 主程式連線狀態、介面語系、進行中直播側錄、Step 1 分析狀態與下載／分析排隊摘要（唯讀）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
            },
            {
                "name": "vtpulse_get_highlights",
                "description": "唯讀查詢 VTPulse 目前分頁 1 已分析出的候選精華時間軸清單（含起訖時間、標題與摘要，不含金鑰或本機敏感路徑）。",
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
                "description": "探測指定頻道目前「直播中」與「即將開播的待機室」清單（可直接輸入主播名稱／綽號或公開頻道網址，上限 20 筆）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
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
                "name": "vtpulse_install_env_component",
                "description": f"透過官方白名單單鍵補齊缺失環境元件（僅允許：{', '.join(VALID_ENV_INSTALL_COMPONENTS)}；嚴禁自訂網址、路徑或任意指令；受僅本機模式與安裝互斥鎖保護）。",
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
        ]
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
            text = payload
        else:
            text = json.dumps(payload, ensure_ascii=False, indent=2)
        return {
            "content": [{"type": "text", "text": text}],
            "isError": False,
        }

    def _tool_err(self, message: str) -> Dict[str, Any]:
        safe_msg = _mask_token(message, self.bridge._cached_token)
        return {
            "content": [{"type": "text", "text": safe_msg}],
            "isError": True,
        }

    def _call_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if name == "vtpulse_status":
            try:
                status, data = self.bridge.request_json("GET", "/api/status")
            except RuntimeError as exc:
                return self._tool_err(str(exc))
            if status >= 400 or data.get("ok") is False:
                return self._tool_err(str(data.get("error") or f"查詢狀態失敗（HTTP {status}）。"))
            return self._tool_ok(data)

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
            return self._tool_ok(data)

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
            return self._tool_ok(data)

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
            return self._tool_ok(data)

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
            return self._tool_ok(data)

        if name == "vtpulse_stop":
            if not self.allow_stop:
                return self._tool_err(
                    "已拒絕呼叫 vtpulse_stop：為防範提示詞注入誤停直播，此工具預設停用；需以 --allow-stop 或 VTPULSE_MCP_ALLOW_STOP=1 明確啟用。"
                )
            raw_key = arguments.get("stream_key")
            if not isinstance(raw_key, str):
                return self._tool_err("stream_key 必須為非空字串。")
            stream_key = raw_key.strip()
            if not stream_key or len(stream_key) > MAX_STREAM_KEY_LEN:
                return self._tool_err("stream_key 不可為空或超過長度上限。")
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in stream_key):
                return self._tool_err("stream_key 不可包含控制字元。")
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
            return self._tool_ok(data)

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
            return self._tool_ok(
                {
                    "ok": True,
                    "channel": {
                        "name": _clean_text_strict(ch_obj.get("name"), MAX_CHANNEL_NAME_LEN),
                        "channel_url": _clean_text_strict(ch_obj.get("channel_url"), MAX_CHANNEL_URL_LEN),
                        "aliases": [
                            _clean_text_strict(a, MAX_CHANNEL_NAME_LEN)
                            for a in (ch_obj.get("aliases") or [])[:MAX_CHANNEL_ALIASES]
                            if _clean_text_strict(a, MAX_CHANNEL_NAME_LEN)
                        ],
                        "updated": bool(ch_obj.get("updated", False)),
                    },
                }
            )

        if name == "vtpulse_probe_channel":
            raw_target = arguments.get("target")
            if not isinstance(raw_target, str) or not raw_target.strip():
                return self._tool_err("target 必須為非空字串（頻道網址或主播名稱／綽號）。")
            target_str = raw_target.strip()
            if "://" in target_str or target_str.lower().startswith(("http:", "https:", "file:", "ftp:")):
                ok_url, url_or_err = _validate_public_http_url(target_str)
                if not ok_url:
                    return self._tool_err(url_or_err)
                target_str = url_or_err
            else:
                target_str = _clean_text_strict(target_str, MAX_CHANNEL_NAME_LEN)
                if not target_str:
                    return self._tool_err("target 不可為空或僅包含控制字元。")
            try:
                status, data = self.bridge.request_json(
                    "POST",
                    "/api/probe_channel",
                    {"target": target_str},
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
                if "://" in t_str or t_str.lower().startswith(("http:", "https:", "file:", "ftp:")):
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
        method = msg.get("method")

        # 任何沒有 id 的 JSON-RPC 通知（含 notifications/initialized）皆靜默處理，不可回傳任何內容
        if not has_id:
            return None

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
            client_proto = str(params.get("protocolVersion") or "").strip() or DEFAULT_PROTOCOL_VERSION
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
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def handle_raw_line(self, raw_line: str) -> Optional[Dict[str, Any]]:
        """解析單行 JSON-RPC 輸入並回傳回應物件（空白行或通知回傳 None）。"""
        line = str(raw_line or "").strip()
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
            stdout.reconfigure(encoding="utf-8", line_buffering=True)
        elif hasattr(stdout, "buffer"):
            stdout = io.TextIOWrapper(stdout.buffer, encoding="utf-8", line_buffering=True)
    except Exception:
        pass
    try:
        if hasattr(stderr, "reconfigure"):
            stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    return stdin, stdout, stderr


def serve_stdio(server: VTPulseMCPServer) -> int:
    """以標準 stdio 逐行讀取 JSON-RPC 2.0 請求並輸出單行 JSON 回應。"""
    stdin, stdout, stderr = _configure_utf8_stdio()
    for raw_line in stdin:
        try:
            resp = server.handle_raw_line(raw_line)
        except Exception as exc:
            safe_exc = _mask_token(str(exc), server.bridge._cached_token)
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
            line_out = json.dumps(resp, ensure_ascii=False, separators=(",", ":"))
            stdout.write(line_out + "\n")
            stdout.flush()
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
        "--timeout",
        type=float,
        default=BRIDGE_TIMEOUT_SEC,
        help="本機橋接 HTTP 逾時秒數（預設 10 秒）。",
    )
    args = parser.parse_args(argv)

    env_allow_stop = os.environ.get("VTPULSE_MCP_ALLOW_STOP", "").strip().lower() in ("1", "true", "yes")
    allow_stop = bool(args.allow_stop or env_allow_stop)
    cfg_path = Path(args.config) if str(args.config or "").strip() else _default_bridge_config_path()

    client = BridgeClient(config_path=cfg_path, timeout_sec=max(1.0, float(args.timeout)))
    server = VTPulseMCPServer(client, allow_stop=allow_stop)
    return serve_stdio(server)


if __name__ == "__main__":
    raise SystemExit(main())
