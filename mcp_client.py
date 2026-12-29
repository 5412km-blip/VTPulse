"""輕量級 MCP (Model Context Protocol) JSON-RPC 2.0 連線測試客戶端（零額外依賴，支援 HTTP 與 Stdio）"""

from __future__ import annotations

import http.client
import ipaddress
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


MCP_PROTOCOL_VERSION = "2024-11-05"
MIN_TIMEOUT_SEC = 1.0
MAX_TIMEOUT_SEC = 60.0
DEFAULT_HTTP_TIMEOUT_SEC = 6.0
DEFAULT_STDIO_TIMEOUT_SEC = 8.0

MAX_URL_LEN = 2048
MAX_SESSION_ID_LEN = 256
MAX_HTTP_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_SSE_LINE_BYTES = 256 * 1024
MAX_STDIO_LINE_CHARS = 512 * 1024
MAX_STDIO_SKIPPED_LINES = 500
MAX_STDERR_TAIL_CHARS = 4096

MAX_SERVER_NAME_LEN = 120
MAX_SERVER_VERSION_LEN = 64
MAX_TOOL_NAME_LEN = 120
MAX_TOOLS_COUNT = 500
MAX_ERROR_MESSAGE_LEN = 300
MAX_STDERR_DISPLAY_LEN = 160

_SENSITIVE_ENV_EXACT = frozenset({
    "GEMINI_API_KEY",
    "OPENAI_API_KEY",
    "CLIPPER_OPENAI_API_KEY",
    "HF_TOKEN",
    "HUGGING_FACE_HUB_TOKEN",
})
_SENSITIVE_ENV_SUBSTRINGS = ("API_KEY", "SECRET", "TOKEN")
_SENSITIVE_ENV_PREFIXES = ("VTPULSE_",)
_BATCH_METACHARS = frozenset("&|<>^%!")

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
_WEBHOOK_RE = re.compile(
    r"(https?://script\.google(?:usercontent)?\.com/(?:a/)?macros/s/)([^/\s\"'<>]+)",
    re.IGNORECASE,
)
_SECRET_REDACT_PATTERNS: Tuple[Tuple[re.Pattern, str], ...] = (
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{12,}\b"), "<REDACTED_KEY>"),
    (re.compile(r"\bsk-[0-9A-Za-z\-_]{10,}\b"), "<REDACTED_KEY>"),
    (re.compile(r"\bhf_[0-9A-Za-z]{10,}\b"), "<REDACTED_KEY>"),
    (re.compile(r"\b(?:ghp_[0-9A-Za-z]{16,}|github_pat_[0-9A-Za-z_]{16,})\b"), "<REDACTED_KEY>"),
    (re.compile(r"(?i)(Bearer\s+)([0-9A-Za-z\-_\.]{6,})"), r"\1***"),
    (re.compile(r"(?i)((?:X-Clipper-Token|Mcp-Session-Id)['\":\s=]+)([^\s\"'<>|;,}\]]+)"), r"\1***"),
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


@dataclass
class McpTestResult:
    ok: bool
    message: str
    server_name: str = ""
    server_version: str = ""
    tools: List[str] = field(default_factory=list)
    latency_ms: int = 0


def _no_win_kwargs() -> Dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _strip_control_chars(value: Any, max_len: int) -> str:
    """移除控制字元（含 DEL 與 C1 控制字元）並截斷長度。"""
    if value is None:
        return ""
    raw = str(value)
    out_chars: List[str] = []
    for ch in raw:
        code = ord(ch)
        if ch in ("\r", "\n", "\t"):
            out_chars.append(" ")
        elif code < 32 or 0x7F <= code <= 0x9F:
            continue
        else:
            out_chars.append(ch)
    cleaned = re.sub(r"\s+", " ", "".join(out_chars)).strip()
    return cleaned[:max_len]


def _sanitize_error_text(value: Any, max_len: int = MAX_ERROR_MESSAGE_LEN) -> str:
    """去敏感化錯誤訊息與 stderr 片段：遮罩憑證、查詢金鑰、API Key／Token 與本機路徑。"""
    s = _strip_control_chars(value, max(max_len * 4, 1024))
    if not s:
        return ""
    s = _WEBHOOK_RE.sub(r"\1<REDACTED>", s)
    for pat, repl in _SECRET_REDACT_PATTERNS:
        s = pat.sub(repl, s)
    s = _QUOTED_WIN_PATH_RE.sub(lambda m: f"{m.group(1)}<LOCAL_PATH>{m.group(1)}", s)
    s = _WIN_PATH_RE.sub("<LOCAL_PATH>", s)
    s = _UNC_PATH_RE.sub("<LOCAL_PATH>", s)
    s = _UNIX_HOME_RE.sub("<LOCAL_PATH>", s)
    return s.strip()[:max_len]


def _sanitize_url_for_display(url: str, max_len: int = 200) -> str:
    """遮罩 URL 中的帳號密碼與敏感查詢參數，並清理控制字元後供錯誤訊息顯示。"""
    raw = _strip_control_chars(url, MAX_URL_LEN)
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlsplit(raw)
        netloc = parsed.netloc
        if "@" in netloc:
            _, host_part = netloc.rsplit("@", 1)
            netloc = f"<REDACTED>@{host_part}"
        query = parsed.query
        if query:
            redacted_pairs: List[str] = []
            sensitive_keys = {"api_key", "apikey", "key", "token", "secret", "access_token", "auth", "password"}
            for part in query.split("&"):
                if "=" in part:
                    k, v = part.split("=", 1)
                    if k.strip().lower() in sensitive_keys:
                        redacted_pairs.append(f"{k}=***")
                    else:
                        redacted_pairs.append(f"{k}={v}")
                else:
                    redacted_pairs.append(part)
            query = "&".join(redacted_pairs)
        rebuilt = urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, query, ""))
        return _sanitize_error_text(rebuilt, max_len=max_len)
    except Exception:
        return _sanitize_error_text(raw, max_len=max_len)


def _normalize_timeout_sec(timeout_sec: Any, default: float) -> float:
    """驗證並夾限逾時秒數為有限正數 [1.0, 60.0]（拒絕 bool / NaN / Inf）。"""
    if isinstance(timeout_sec, bool) or timeout_sec is None:
        return float(default)
    try:
        num = float(timeout_sec)
    except (TypeError, ValueError, OverflowError):
        return float(default)
    if not math.isfinite(num):
        return float(default)
    return max(MIN_TIMEOUT_SEC, min(MAX_TIMEOUT_SEC, num))


def _is_valid_session_id(val: Any) -> bool:
    """驗證 Mcp-Session-Id 標頭：非空字串、無控制字元且不超過長度上限。"""
    if not isinstance(val, str):
        return False
    if not val or len(val) > MAX_SESSION_ID_LEN:
        return False
    if val != val.strip():
        return False
    return all(ord(ch) >= 32 and not (0x7F <= ord(ch) <= 0x9F) for ch in val)


def _validate_mcp_http_url(raw_url: Any) -> Tuple[bool, str, str]:
    """以 urlsplit 大小寫不敏感驗證 http/https 網址，拒絕控制字元、非法主機與非法埠號。"""
    if not isinstance(raw_url, str):
        return False, "", "請先輸入 MCP Server 網址（例：http://127.0.0.1:8000/mcp）。"
    target = raw_url.strip(" ")
    if not target:
        return False, "", "請先輸入 MCP Server 網址（例：http://127.0.0.1:8000/mcp）。"
    if len(target) > MAX_URL_LEN:
        return False, "", f"MCP Server 網址長度超過上限（{MAX_URL_LEN} 字元）。"
    if "\\" in target or any(ch.isspace() or ord(ch) < 32 or 0x7F <= ord(ch) <= 0x9F for ch in target):
        return False, "", "HTTP 模式網址不可包含空白、反斜線或控制字元。"
    try:
        parsed = urllib.parse.urlsplit(target)
    except ValueError:
        return False, "", "HTTP 模式網址格式無效。"
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False, "", "HTTP 模式網址必須以 http:// 或 https:// 開頭。"
    try:
        port = parsed.port
    except ValueError:
        return False, "", "HTTP 模式網址埠號無效。"
    if port is not None and not (1 <= port <= 65535):
        return False, "", "HTTP 模式網址埠號必須介於 1 至 65535。"
    raw_host = (parsed.hostname or "").strip().lower()
    if not raw_host or "%" in raw_host or "%" in (parsed.netloc or ""):
        return False, "", "HTTP 模式網址缺少有效主機名稱或包含非法字元。"
    if raw_host.startswith(".") or ".." in raw_host:
        return False, "", "HTTP 模式網址主機名稱格式無效。"
    if ":" in raw_host:
        try:
            ipaddress.IPv6Address(raw_host)
        except ValueError:
            return False, "", "HTTP 模式網址 IPv6 主機格式無效。"
    else:
        host_check = raw_host[:-1] if raw_host.endswith(".") else raw_host
        if not host_check:
            return False, "", "HTTP 模式網址缺少有效主機名稱。"
        try:
            ascii_host = host_check.encode("idna").decode("ascii").lower()
        except UnicodeError:
            return False, "", "HTTP 模式網址主機名稱編碼無效。"
        if not ascii_host or any(ch.isspace() or ord(ch) < 32 or ord(ch) >= 127 for ch in ascii_host):
            return False, "", "HTTP 模式網址主機名稱包含非法字元。"
    normalized = urllib.parse.urlunsplit((scheme, parsed.netloc, parsed.path, parsed.query, parsed.fragment))
    return True, normalized, ""


def _is_loopback_http_url(url: str) -> bool:
    """判斷 HTTP(S) URL 是否指向本機回環位址（供停用系統代理判斷）。"""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    if host in ("localhost", "localhost.localdomain"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """停用全部 HTTP 3xx 重導向（攔截前關閉原始回應串流避免 Socket 洩漏）。"""

    def _block_redirect(self, req: Any, fp: Any, code: int, msg: str, headers: Any) -> Any:
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"HTTP {code} redirect blocked by policy",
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


def _is_matching_jsonrpc_response(obj: Any, expect_id: Optional[int] = None) -> bool:
    """嚴格驗證 JSON-RPC 2.0 回應物件（精確比對 id、排除 bool 與非 2.0 協定）。"""
    if not isinstance(obj, dict):
        return False
    if obj.get("jsonrpc") != "2.0":
        return False
    if "result" not in obj and "error" not in obj:
        return False
    if expect_id is not None:
        if "id" not in obj:
            return False
        resp_id = obj.get("id")
        if isinstance(resp_id, bool):
            return False
        if not isinstance(resp_id, int) or resp_id != expect_id:
            return False
    return True


def _try_parse_jsonrpc_dict(raw_json: str, expect_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    txt = (raw_json or "").lstrip("\ufeff").strip()
    if not txt:
        return None
    try:
        obj = json.loads(txt)
    except (ValueError, RecursionError):
        return None
    if _is_matching_jsonrpc_response(obj, expect_id=expect_id):
        return obj
    return None


def _extract_jsonrpc_from_sse_or_json(
    raw_text: str,
    expect_id: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """相容標準 application/json 回應與 text/event-stream (SSE) data: {...} 回應，並嚴格驗證 JSON-RPC 2.0。"""
    txt = (raw_text or "").lstrip("\ufeff").strip()
    if not txt:
        return None
    direct = _try_parse_jsonrpc_dict(txt, expect_id=expect_id)
    if direct is not None:
        return direct

    data_buf: List[str] = []
    for line in txt.splitlines():
        ln = line.lstrip("\ufeff").strip()
        if not ln:
            if data_buf:
                merged = "\n".join(data_buf).strip()
                data_buf.clear()
                if merged and merged != "[DONE]":
                    parsed = _try_parse_jsonrpc_dict(merged, expect_id=expect_id)
                    if parsed is not None:
                        return parsed
            continue
        if ln.startswith("data:"):
            payload = ln[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            parsed = _try_parse_jsonrpc_dict(payload, expect_id=expect_id)
            if parsed is not None:
                return parsed
            data_buf.append(payload)

    if data_buf:
        merged = "\n".join(data_buf).strip()
        if merged and merged != "[DONE]":
            parsed = _try_parse_jsonrpc_dict(merged, expect_id=expect_id)
            if parsed is not None:
                return parsed
    return None


def _set_response_socket_timeout(resp: Any, timeout_sec: float) -> None:
    """盡力將底層 HTTP 回應 socket timeout 同步至剩餘 deadline。"""
    eff = max(0.05, float(timeout_sec))
    try:
        fp = getattr(resp, "fp", None)
        raw = getattr(fp, "raw", None)
        sock = getattr(raw, "_sock", None)
        if sock is not None and hasattr(sock, "settimeout"):
            sock.settimeout(eff)
    except Exception:
        pass


def _read_sse_jsonrpc_response(
    resp: Any,
    expect_id: Optional[int],
    deadline: float,
    cancel_event: Optional[threading.Event] = None,
) -> Optional[Dict[str, Any]]:
    """以位元組總量與總 deadline 逐行讀取 SSE，命中目標 JSON-RPC id 即刻結束（不阻塞至 EOF）。"""
    total_bytes = 0
    data_buf: List[str] = []
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("CANCELLED")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("SSE read timed out")
        _set_response_socket_timeout(resp, min(remaining, 0.25) if cancel_event is not None else remaining)
        try:
            raw_line = resp.readline(MAX_SSE_LINE_BYTES + 1)
        except (TimeoutError, OSError) as exc:
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("CANCELLED") from exc
            if time.monotonic() >= deadline:
                raise TimeoutError("SSE read timed out") from exc
            # 若僅因取消輪詢短逾時，繼續等待直到 deadline
            if isinstance(exc, TimeoutError) or "timed out" in str(exc).lower():
                continue
            raise
        if not raw_line:
            break
        if len(raw_line) > MAX_SSE_LINE_BYTES:
            raise ValueError("MCP SSE line exceeds size limit")
        total_bytes += len(raw_line)
        if total_bytes > MAX_HTTP_RESPONSE_BYTES:
            raise ValueError("MCP SSE response exceeds 2 MB limit")

        line_str = raw_line.decode("utf-8", errors="replace").lstrip("\ufeff").strip()
        if not line_str:
            if data_buf:
                merged = "\n".join(data_buf).strip()
                data_buf.clear()
                if merged and merged != "[DONE]":
                    parsed = _try_parse_jsonrpc_dict(merged, expect_id=expect_id)
                    if parsed is not None:
                        return parsed
            continue
        if line_str.startswith("data:"):
            payload = line_str[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            parsed = _try_parse_jsonrpc_dict(payload, expect_id=expect_id)
            if parsed is not None:
                return parsed
            data_buf.append(payload)

    if data_buf:
        merged = "\n".join(data_buf).strip()
        if merged and merged != "[DONE]":
            parsed = _try_parse_jsonrpc_dict(merged, expect_id=expect_id)
            if parsed is not None:
                return parsed
    return None


def _post_http_jsonrpc(
    url: str,
    payload: Dict[str, Any],
    timeout_sec: float = DEFAULT_HTTP_TIMEOUT_SEC,
    session_id: str = "",
    *,
    deadline: Optional[float] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Tuple[Optional[Dict[str, Any]], str]:
    ok_url, target_url, url_err = _validate_mcp_http_url(url)
    if not ok_url:
        raise ValueError(url_err)
    if session_id and not _is_valid_session_id(session_id):
        raise ValueError("Invalid Mcp-Session-Id header")

    eff_timeout = _normalize_timeout_sec(timeout_sec, default=DEFAULT_HTTP_TIMEOUT_SEC)
    eff_deadline = deadline if deadline is not None else (time.monotonic() + eff_timeout)

    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("CANCELLED")
    remaining = eff_deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Connection test exceeded deadline")

    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if session_id:
        headers["Mcp-Session-Id"] = session_id

    expect_id: Optional[int] = None
    raw_req_id = payload.get("id")
    if isinstance(raw_req_id, int) and not isinstance(raw_req_id, bool):
        expect_id = raw_req_id

    local_only = os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
    handlers: List[Any] = []
    if local_only or _is_loopback_http_url(target_url):
        handlers.append(urllib.request.ProxyHandler({}))
    handlers.append(_NoRedirectHandler())
    opener = urllib.request.build_opener(*handlers)

    req = urllib.request.Request(target_url, data=body, headers=headers, method="POST")
    with opener.open(req, timeout=max(0.1, remaining)) as resp:
        raw_new_sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
        if raw_new_sid is not None and raw_new_sid != "":
            if not _is_valid_session_id(raw_new_sid):
                raise ValueError("Server returned invalid Mcp-Session-Id header")
            new_sid = raw_new_sid
        else:
            new_sid = session_id

        content_type = (resp.headers.get("Content-Type") or "").lower()
        if "text/event-stream" in content_type:
            parsed = _read_sse_jsonrpc_response(
                resp,
                expect_id=expect_id,
                deadline=eff_deadline,
                cancel_event=cancel_event,
            )
            return parsed, new_sid

        remaining_read = eff_deadline - time.monotonic()
        if remaining_read <= 0:
            raise TimeoutError("Connection test exceeded deadline")
        _set_response_socket_timeout(resp, remaining_read)
        raw_bytes = resp.read(MAX_HTTP_RESPONSE_BYTES + 1)
        if len(raw_bytes) > MAX_HTTP_RESPONSE_BYTES:
            raise ValueError("MCP HTTP response exceeds 2 MB limit")
        raw_text = raw_bytes.decode("utf-8", errors="replace")
        return _extract_jsonrpc_from_sse_or_json(raw_text, expect_id=expect_id), new_sid


def _extract_mcp_error_message(err_obj: Any) -> str:
    if isinstance(err_obj, dict):
        msg = err_obj.get("message")
        if msg is not None:
            return _sanitize_error_text(msg, max_len=200)
    return _sanitize_error_text(err_obj, max_len=200)


def _extract_tools_list(list_resp: Optional[Dict[str, Any]]) -> List[str]:
    tools: List[str] = []
    if not isinstance(list_resp, dict):
        return tools
    if list_resp.get("error") is not None:
        return tools
    res_obj = list_resp.get("result")
    if not isinstance(res_obj, dict):
        return tools
    raw_tools = res_obj.get("tools")
    if not isinstance(raw_tools, list):
        return tools
    for item in raw_tools[:MAX_TOOLS_COUNT]:
        if not isinstance(item, dict):
            continue
        raw_name = item.get("name")
        if not isinstance(raw_name, str):
            continue
        clean_name = _strip_control_chars(raw_name, MAX_TOOL_NAME_LEN)
        if clean_name:
            tools.append(clean_name)
    return tools


def test_mcp_http_connection(
    url: str,
    timeout_sec: float = DEFAULT_HTTP_TIMEOUT_SEC,
    cancel_event: Optional[threading.Event] = None,
) -> McpTestResult:
    """透過 Streamable HTTP / JSON-RPC POST 測試遠端或本機 MCP Server 連線與工具列表"""
    if cancel_event is not None and cancel_event.is_set():
        return McpTestResult(ok=False, message="已取消 MCP 連線測試。")

    ok_url, target, url_err = _validate_mcp_http_url(url)
    if not ok_url:
        return McpTestResult(ok=False, message=url_err)

    safe_target = _sanitize_url_for_display(target)
    if os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1":
        from llm_client import is_strict_loopback_url

        if not is_strict_loopback_url(target):
            return McpTestResult(
                ok=False,
                message=f"🔒 目前已啟用「僅本機模式」，已攔截非本機 MCP 端點連線：{safe_target}",
            )

    eff_timeout = _normalize_timeout_sec(timeout_sec, default=DEFAULT_HTTP_TIMEOUT_SEC)
    t0 = time.monotonic()
    deadline = t0 + eff_timeout

    try:
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "vtuber-clipper", "version": "1.0"},
            },
        }
        init_resp, sid = _post_http_jsonrpc(
            target,
            init_req,
            timeout_sec=eff_timeout,
            deadline=deadline,
            cancel_event=cancel_event,
        )
        if not init_resp:
            return McpTestResult(ok=False, message="伺服器已回應，但回傳內容非標準 MCP JSON-RPC 2.0 格式。")
        if "error" in init_resp and init_resp["error"] is not None:
            err_msg = _extract_mcp_error_message(init_resp["error"])
            return McpTestResult(ok=False, message=f"MCP initialize 拒絕：{err_msg}")

        result = init_resp.get("result")
        if not isinstance(result, dict):
            return McpTestResult(ok=False, message="MCP initialize 回應缺少有效的 result 物件。")

        raw_info = result.get("serverInfo")
        s_info = raw_info if isinstance(raw_info, dict) else {}
        s_name = _strip_control_chars(s_info.get("name"), MAX_SERVER_NAME_LEN) or "MCP Server"
        s_ver = _strip_control_chars(s_info.get("version"), MAX_SERVER_VERSION_LEN)

        if cancel_event is not None and cancel_event.is_set():
            return McpTestResult(ok=False, message="已取消 MCP 連線測試。")

        # 嘗試取得 tools/list（部分精簡 server 若不支援仍視為連線成功，但須受單一總 deadline 約束）
        tools: List[str] = []
        if deadline - time.monotonic() > 0.15:
            try:
                list_req = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
                list_resp, _ = _post_http_jsonrpc(
                    target,
                    list_req,
                    timeout_sec=eff_timeout,
                    session_id=sid,
                    deadline=deadline,
                    cancel_event=cancel_event,
                )
                tools = _extract_tools_list(list_resp)
            except RuntimeError as exc:
                if str(exc) == "CANCELLED":
                    return McpTestResult(ok=False, message="已取消 MCP 連線測試。")
            except Exception:
                pass

        ms = int((time.monotonic() - t0) * 1000)
        ver_part = f" v{s_ver}" if s_ver else ""
        return McpTestResult(
            ok=True,
            message=f"連線成功：{s_name}{ver_part}（偵測到 {len(tools)} 個工具，{ms}ms）",
            server_name=s_name,
            server_version=s_ver,
            tools=tools,
            latency_ms=ms,
        )
    except urllib.error.HTTPError as exc:
        try:
            code = getattr(exc, "code", 0)
            reason = _sanitize_error_text(getattr(exc, "reason", ""), max_len=160)
            if 300 <= int(code or 0) < 400:
                return McpTestResult(ok=False, message=f"已基於安全政策拒絕 HTTP {code} 重導向。")
            return McpTestResult(ok=False, message=f"HTTP 錯誤 {code}：{reason}")
        finally:
            try:
                exc.close()
            except Exception:
                pass
    except urllib.error.URLError as exc:
        reason = _sanitize_error_text(getattr(exc, "reason", exc), max_len=160)
        return McpTestResult(ok=False, message=f"無法連線至 {safe_target}（{reason}），請確認 MCP Server 已啟動。")
    except TimeoutError:
        return McpTestResult(ok=False, message=f"連線測試逾時（{eff_timeout:.0f}s），請確認 MCP Server 回應狀態。")
    except RuntimeError as exc:
        if str(exc) == "CANCELLED":
            return McpTestResult(ok=False, message="已取消 MCP 連線測試。")
        return McpTestResult(ok=False, message=f"連線測試失敗：{_sanitize_error_text(exc)}")
    except (http.client.HTTPException, OSError, ValueError) as exc:
        return McpTestResult(ok=False, message=f"連線測試失敗：{_sanitize_error_text(exc)}")
    except Exception as exc:
        return McpTestResult(ok=False, message=f"連線測試失敗：{_sanitize_error_text(exc)}")


def _build_sanitized_stdio_env(base_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """組建去敏感化子行程環境變數：剝離敏感金鑰／Token／VTPULSE_* 並強制注入 UTF-8 編碼。"""
    src = os.environ if base_env is None else base_env
    clean: Dict[str, str] = {}
    for k, v in src.items():
        if not isinstance(k, str) or not isinstance(v, str):
            continue
        ku = k.upper()
        if ku in _SENSITIVE_ENV_EXACT:
            continue
        if any(ku.startswith(pref) for pref in _SENSITIVE_ENV_PREFIXES):
            continue
        if any(sub in ku for sub in _SENSITIVE_ENV_SUBSTRINGS):
            continue
        clean[k] = v
    clean["PYTHONUTF8"] = "1"
    clean["PYTHONIOENCODING"] = "utf-8"
    return clean


def _split_windows_command_line(cmd_str: str) -> List[str]:
    """Windows CreateProcess / CommandLineToArgvW 相容參數解析（正確處理 --flag=\"a b\" 與反斜線路徑）。"""
    args: List[str] = []
    cur: List[str] = []
    in_quote = False
    has_token = False
    i = 0
    n = len(cmd_str)

    while i < n:
        ch = cmd_str[i]
        if ch in (" ", "\t") and not in_quote:
            if has_token:
                args.append("".join(cur))
                cur = []
                has_token = False
            i += 1
            continue

        if ch == "\\":
            bs_count = 0
            while i < n and cmd_str[i] == "\\":
                bs_count += 1
                i += 1
            if i < n and cmd_str[i] == '"':
                cur.append("\\" * (bs_count // 2))
                has_token = True
                if bs_count % 2 == 1:
                    cur.append('"')
                else:
                    in_quote = not in_quote
                i += 1
            else:
                cur.append("\\" * bs_count)
                has_token = True
            continue

        if ch == '"':
            has_token = True
            in_quote = not in_quote
            i += 1
            continue

        cur.append(ch)
        has_token = True
        i += 1

    if in_quote:
        raise ValueError("Unclosed double quote in command line")
    if has_token:
        args.append("".join(cur))
    return args


def _parse_stdio_command_line(command_line: str, *, is_windows: Optional[bool] = None) -> List[str]:
    """解析 Stdio MCP 啟動指令並拒絕空字元與換行注入。"""
    if not isinstance(command_line, str):
        raise ValueError("Command line must be a string")
    if any(ch in command_line for ch in ("\x00", "\r", "\n")):
        raise ValueError("Command line contains control characters")
    cmd_str = command_line.strip()
    if not cmd_str:
        return []
    use_win = (os.name == "nt") if is_windows is None else bool(is_windows)
    if use_win:
        args = _split_windows_command_line(cmd_str)
    else:
        args = shlex.split(cmd_str, posix=True)
    for a in args:
        if any(ch in a for ch in ("\x00", "\r", "\n")):
            raise ValueError("Command argument contains control characters")
    return args


def _is_batch_executable(exe: str, env: Dict[str, str]) -> bool:
    """檢查可執行檔本身或 PATH 解析結果是否為 Windows .bat / .cmd 批次檔。"""
    raw_low = (exe or "").strip().lower()
    if raw_low.endswith((".bat", ".cmd")):
        return True
    resolved = shutil.which(exe, path=env.get("PATH"))
    if resolved and resolved.lower().endswith((".bat", ".cmd")):
        return True
    return False


def _terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    """優雅關閉子行程並於逾時後強制清理子孫行程樹與所有 Pipe。"""
    if proc.stdin is not None:
        try:
            proc.stdin.close()
        except Exception:
            pass

    try:
        if proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=1.5)
            except Exception:
                pass

        if proc.poll() is None:
            if os.name == "nt":
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=5.0,
                        check=False,
                        **_no_win_kwargs(),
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
    finally:
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass


def test_mcp_stdio_connection(
    command_line: str,
    timeout_sec: float = DEFAULT_STDIO_TIMEOUT_SEC,
    cancel_event: Optional[threading.Event] = None,
) -> McpTestResult:
    """透過 Stdio 子進程測試本機 MCP Server（JSON-RPC 2.0 逐行收發 initialize + tools/list）"""
    if cancel_event is not None and cancel_event.is_set():
        return McpTestResult(ok=False, message="已取消 MCP 連線測試。")

    if not isinstance(command_line, str) or not command_line.strip():
        return McpTestResult(ok=False, message="請先輸入本機 MCP Server 啟動指令（例：python resolve_mcp.py）。")

    try:
        args = _parse_stdio_command_line(command_line)
    except ValueError as exc:
        return McpTestResult(ok=False, message=f"指令格式解析失敗：{_sanitize_error_text(exc)}")
    if not args:
        return McpTestResult(ok=False, message="指令不可空白。")

    child_env = _build_sanitized_stdio_env()
    if _is_batch_executable(args[0], child_env):
        for a in args:
            if any(ch in _BATCH_METACHARS for ch in a):
                return McpTestResult(
                    ok=False,
                    message="基於安全政策，呼叫 .bat/.cmd 批次檔時參數不可包含命令列元字元（& | < > ^ % !）。",
                )

    eff_timeout = _normalize_timeout_sec(timeout_sec, default=DEFAULT_STDIO_TIMEOUT_SEC)
    t0 = time.monotonic()
    deadline = t0 + eff_timeout
    proc: Optional[subprocess.Popen[str]] = None
    stderr_thread: Optional[threading.Thread] = None
    stderr_lock = threading.Lock()
    stderr_tail_parts: List[str] = []
    stderr_tail_len = 0

    def _drain_stderr(stream: Any) -> None:
        nonlocal stderr_tail_len
        try:
            while True:
                chunk = stream.read(1024)
                if not chunk:
                    break
                with stderr_lock:
                    stderr_tail_parts.append(chunk)
                    stderr_tail_len += len(chunk)
                    if stderr_tail_len > MAX_STDERR_TAIL_CHARS * 2:
                        merged = "".join(stderr_tail_parts)[-MAX_STDERR_TAIL_CHARS:]
                        stderr_tail_parts.clear()
                        stderr_tail_parts.append(merged)
                        stderr_tail_len = len(merged)
        except Exception:
            pass

    def _get_stderr_tail() -> str:
        with stderr_lock:
            merged = "".join(stderr_tail_parts)[-MAX_STDERR_TAIL_CHARS:]
        return _sanitize_error_text(merged, max_len=MAX_STDERR_DISPLAY_LEN)

    try:
        proc = subprocess.Popen(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=child_env,
            **_no_win_kwargs(),
        )
        if proc.stdin is None or proc.stdout is None or proc.stderr is None:
            return McpTestResult(ok=False, message="無法建立 Stdio MCP 子行程標準輸入／輸出管線。")

        stderr_thread = threading.Thread(target=_drain_stderr, args=(proc.stderr,), daemon=True)
        stderr_thread.start()

        proc_stdin = proc.stdin
        proc_stdout = proc.stdout

        def _read_resp_with_timeout(expect_id: int, step_deadline: float) -> Tuple[Optional[Dict[str, Any]], str]:
            box: List[Optional[Dict[str, Any]]] = [None]
            err_box: List[str] = [""]
            done_evt = threading.Event()

            def _reader() -> None:
                skipped = 0
                try:
                    while time.monotonic() < step_deadline:
                        if cancel_event is not None and cancel_event.is_set():
                            err_box[0] = "CANCELLED"
                            return
                        line = proc_stdout.readline(MAX_STDIO_LINE_CHARS + 1)
                        if not line:
                            return
                        if len(line) > MAX_STDIO_LINE_CHARS and not line.endswith("\n"):
                            err_box[0] = "MCP Server 單行輸出超過大小上限。"
                            return
                        ln = line.lstrip("\ufeff").strip()
                        if not ln.startswith("{"):
                            skipped += 1
                            if skipped > MAX_STDIO_SKIPPED_LINES:
                                err_box[0] = "MCP Server 輸出過多非 JSON-RPC 雜訊行。"
                                return
                            continue
                        obj = _try_parse_jsonrpc_dict(ln, expect_id=expect_id)
                        if obj is not None:
                            box[0] = obj
                            return
                        skipped += 1
                        if skipped > MAX_STDIO_SKIPPED_LINES:
                            err_box[0] = "MCP Server 輸出過多非目標 JSON-RPC 訊息。"
                            return
                except Exception as exc:
                    err_box[0] = _sanitize_error_text(exc)
                finally:
                    done_evt.set()

            th = threading.Thread(target=_reader, daemon=True)
            th.start()
            while not done_evt.is_set():
                if cancel_event is not None and cancel_event.is_set():
                    return None, "CANCELLED"
                rem = step_deadline - time.monotonic()
                if rem <= 0:
                    break
                done_evt.wait(min(0.05, rem))
            return box[0], err_box[0]

        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "vtuber-clipper", "version": "1.0"},
            },
        }
        proc_stdin.write(json.dumps(init_req) + "\n")
        proc_stdin.flush()

        init_resp, read_err = _read_resp_with_timeout(1, deadline)
        if read_err == "CANCELLED" or (cancel_event is not None and cancel_event.is_set()):
            return McpTestResult(ok=False, message="已取消 MCP 連線測試。")
        if read_err:
            return McpTestResult(ok=False, message=f"Stdio MCP 讀取失敗：{read_err}")
        if not init_resp:
            if proc.poll() is not None and stderr_thread is not None:
                try:
                    stderr_thread.join(timeout=0.2)
                except Exception:
                    pass
            err_tail = _get_stderr_tail()
            return McpTestResult(
                ok=False,
                message=f"等待 MCP Server 回應逾時（{eff_timeout:.0f}s）。" + (f" 錯誤輸出：{err_tail}" if err_tail else ""),
            )
        if "error" in init_resp and init_resp["error"] is not None:
            err_msg = _extract_mcp_error_message(init_resp["error"])
            return McpTestResult(ok=False, message=f"MCP initialize 拒絕：{err_msg}")

        result = init_resp.get("result")
        if not isinstance(result, dict):
            return McpTestResult(ok=False, message="MCP initialize 回應缺少有效的 result 物件。")

        raw_info = result.get("serverInfo")
        s_info = raw_info if isinstance(raw_info, dict) else {}
        s_name = _strip_control_chars(s_info.get("name"), MAX_SERVER_NAME_LEN) or "Stdio MCP Server"
        s_ver = _strip_control_chars(s_info.get("version"), MAX_SERVER_VERSION_LEN)

        # 送出 initialized 通知與 tools/list（受單一總 deadline 約束）
        tools: List[str] = []
        if deadline - time.monotonic() > 0.15:
            try:
                proc_stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
                proc_stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n")
                proc_stdin.flush()
                list_resp, list_err = _read_resp_with_timeout(2, min(deadline, time.monotonic() + 3.0))
                if list_err == "CANCELLED" or (cancel_event is not None and cancel_event.is_set()):
                    return McpTestResult(ok=False, message="已取消 MCP 連線測試。")
                tools = _extract_tools_list(list_resp)
            except Exception:
                pass

        ms = int((time.monotonic() - t0) * 1000)
        ver_part = f" v{s_ver}" if s_ver else ""
        return McpTestResult(
            ok=True,
            message=f"連線成功：{s_name}{ver_part}（偵測到 {len(tools)} 個工具，{ms}ms）",
            server_name=s_name,
            server_version=s_ver,
            tools=tools,
            latency_ms=ms,
        )
    except FileNotFoundError:
        safe_exe = _sanitize_error_text(args[0], max_len=120)
        return McpTestResult(ok=False, message=f"找不到可執行檔：{safe_exe}，請確認指令與路徑正確。")
    except Exception as exc:
        return McpTestResult(ok=False, message=f"Stdio MCP 啟動失敗：{_sanitize_error_text(exc)}")
    finally:
        if proc is not None:
            _terminate_process_tree(proc)
        if stderr_thread is not None:
            try:
                stderr_thread.join(timeout=0.5)
            except Exception:
                pass


def test_mcp_connection(
    transport: str,
    endpoint: str,
    timeout_sec: float = DEFAULT_HTTP_TIMEOUT_SEC,
    cancel_event: Optional[threading.Event] = None,
) -> McpTestResult:
    """依傳輸模式（僅接受 'http' | 'stdio'）測試 MCP Server 連線"""
    mode = (transport or "").strip().lower() if isinstance(transport, str) else ""
    if mode == "stdio":
        eff = _normalize_timeout_sec(timeout_sec, default=DEFAULT_STDIO_TIMEOUT_SEC)
        return test_mcp_stdio_connection(
            endpoint,
            timeout_sec=max(eff, DEFAULT_STDIO_TIMEOUT_SEC),
            cancel_event=cancel_event,
        )
    if mode == "http":
        return test_mcp_http_connection(
            endpoint,
            timeout_sec=timeout_sec,
            cancel_event=cancel_event,
        )
    safe_mode = _strip_control_chars(transport, 32)
    return McpTestResult(
        ok=False,
        message=f"不支援的 MCP 傳輸模式：{safe_mode or '(空)'}（僅支援 'http' 與 'stdio'）。",
    )
