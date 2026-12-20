"""
auth_cdp.py - Chrome / Edge 專屬登入視窗與官方 CDP Cookie 讀取模組（純標準庫 RFC 6455 WebSocket）。
"""

from __future__ import annotations

import base64
from i18n import tr_log
import contextlib
import json
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterator, List, Optional, Tuple

CDP_DEBUG_PORT = 19222
_CDP_ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_CDP_MAX_HANDSHAKE_BYTES = 64 * 1024
_CDP_MAX_FRAME_BYTES = 32 * 1024 * 1024
_CDP_COOKIE_DOMAINS = (
    "youtube.com", "google.com", "bilibili.com", "twitch.tv",
    "facebook.com", "fb.com", "x.com", "twitter.com",
    "instagram.com", "threads.net", "threads.com",
    "weibo.com", "weibo.cn", "douyin.com", "tiktok.com",
)
_CDP_COOKIE_CACHE_TTL = 300.0
_CDP_FETCH_LOCK = threading.Lock()
_TEMP_COOKIE_LOCK = threading.Lock()
_CDP_COOKIE_CACHE: dict[str, tuple[float, str, dict[str, bool], str]] = {}
_ACTIVE_TEMP_COOKIE_FILES: set[Path] = set()


def _cleanup_active_temp_cookies() -> None:
    with _TEMP_COOKIE_LOCK:
        targets = list(_ACTIVE_TEMP_COOKIE_FILES)
        _ACTIVE_TEMP_COOKIE_FILES.clear()
    for p in targets:
        try:
            if p.is_file():
                p.unlink()
        except Exception:
            pass


import atexit as _atexit
_atexit.register(_cleanup_active_temp_cookies)


def get_cdp_profile_dir(prefer: str = "chrome") -> Path:
    """回傳專屬瀏覽器隔離設定檔目錄（存於使用者本機 LocalAppData，不留存於專案資料夾內）"""
    base = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "vtuber_clipper"
    sub = "edge_profile" if "edge" in prefer.lower() else "chrome_profile"
    p = base / sub
    p.mkdir(parents=True, exist_ok=True)
    return p


def find_chromium_executable(prefer: str = "chrome") -> Optional[tuple[str, str]]:
    """尋找本機已安裝的 Chrome 或 Edge 執行檔，回傳 (顯示名稱, 執行檔路徑)"""
    chrome_cands = [
        shutil.which("chrome"),
        shutil.which("google-chrome"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        str(Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe"),
    ]
    edge_cands = [
        shutil.which("msedge"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        str(Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
    ]
    order = (
        [("Edge", edge_cands), ("Chrome", chrome_cands)]
        if "edge" in prefer.lower()
        else [("Chrome", chrome_cands), ("Edge", edge_cands)]
    )
    for label, cands in order:
        for c in cands:
            if c and Path(c).is_file():
                return label, str(Path(c))
    return None


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_get_json(url: str, timeout: float = 2.0) -> Any:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _cdp_ws_call(ws_url: str, method: str, params: Optional[dict[str, Any]] = None, timeout: float = 10.0) -> dict[str, Any]:
    """純標準庫 RFC 6455 WebSocket 客戶端，向 Chrome/Edge DevTools Protocol 發送單次 RPC 請求"""
    parsed = urllib.parse.urlsplit(ws_url)
    if (parsed.scheme or "").lower() != "ws":
        raise ValueError(tr_log(f"不安全的 CDP WebSocket 協定：{parsed.scheme or '(空)'}"))
    host = (parsed.hostname or "").strip().lower()
    if host not in _CDP_ALLOWED_HOSTS:
        raise ValueError(tr_log(f"已攔截非本機 CDP WebSocket 主機：{host or '(空)'}"))
    port = parsed.port or 80
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
    host_header = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    handshake = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host_header}\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {ws_key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n\r\n"
    ).encode("ascii")

    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        sock.settimeout(timeout)
        sock.sendall(handshake)

        # 讀取 HTTP 101 回應標頭（含大小上限防止惡意膨脹）
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise RuntimeError(tr_log("CDP WebSocket 握手意外中斷"))
            buf += chunk
            if len(buf) > _CDP_MAX_HANDSHAKE_BYTES:
                raise RuntimeError(tr_log("CDP WebSocket 握手標頭超過安全上限"))
        header_part, leftover = buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in header_part.splitlines()[0]:
            raise RuntimeError(tr_log(f"CDP WebSocket 握手失敗：{header_part.decode('utf-8', errors='replace')[:120]}"))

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
        sock.sendall(frame)

        # 讀取回應（支援分片與安全幀長上限，避免異常 64-bit 長度觸發 OOM）
        rx = bytearray(leftover)

        def _recv_exact(cnt: int) -> bytes:
            while len(rx) < cnt:
                c = sock.recv(65536)
                if not c:
                    raise RuntimeError(tr_log("CDP WebSocket 讀取中斷"))
                rx.extend(c)
            out = bytes(rx[:cnt])
            del rx[:cnt]
            return out

        msg_chunks: List[bytes] = []
        msg_total_bytes = 0
        while True:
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
                obj = json.loads(full_text)
                if obj.get("id") == 1:
                    if "error" in obj:
                        raise RuntimeError(tr_log(f"CDP 錯誤：{obj['error']}"))
                    return obj.get("result", {})
        raise RuntimeError(tr_log("未收到 CDP 回應結果"))
    finally:
        try:
            sock.close()
        except Exception:
            pass


def _cookies_to_netscape(cookies: List[dict[str, Any]]) -> tuple[str, dict[str, bool]]:
    """將 CDP Cookie 陣列篩選三平台並轉為 Netscape cookies.txt 字串，同時回報各平台登入狀態"""
    now_ts = time.time()
    lines = ["# Netscape HTTP Cookie File"]
    yt_ok = False
    bili_ok = False
    tw_ok = False

    for c in cookies:
        domain = str(c.get("domain", "")).strip()
        name = str(c.get("name", "")).strip()
        value = str(c.get("value", ""))
        if not domain or not name:
            continue
        low_d = domain.lower().lstrip(".")
        if not any(low_d == d or low_d.endswith("." + d) for d in _CDP_COOKIE_DOMAINS):
            continue

        expires = c.get("expires", -1)
        exp_int = int(expires) if isinstance(expires, (int, float)) and expires > 0 else 0
        if exp_int > 0 and exp_int < now_ts:
            continue

        if "youtube.com" in low_d and name in ("SAPISID", "__Secure-3PAPISID", "SID"):
            yt_ok = True
        elif "bilibili.com" in low_d and name == "SESSDATA":
            bili_ok = True
        elif "twitch.tv" in low_d and name == "auth-token":
            tw_ok = True

        include_sub = "TRUE" if domain.startswith(".") else "FALSE"
        path = str(c.get("path", "/") or "/")
        secure = "TRUE" if c.get("secure") else "FALSE"
        lines.append(f"{domain}\t{include_sub}\t{path}\t{secure}\t{exp_int}\t{name}\t{value}")

    return "\n".join(lines) + "\n", {"youtube": yt_ok, "bilibili": bili_ok, "twitch": tw_ok}


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def launch_cdp_login_browser(prefer: str = "chrome") -> tuple[str, Path]:
    """開啟工具專屬的 Chrome / Edge 獨立登入視窗，讓使用者登入 YouTube / B站 / 圖奇（不影響主瀏覽器）"""
    with _CDP_FETCH_LOCK:
        _CDP_COOKIE_CACHE.clear()
    found = find_chromium_executable(prefer)
    if not found:
        raise RuntimeError(tr_log("這台電腦找不到 Chrome 或 Edge 瀏覽器。"))
    label, exe_path = found
    profile_dir = get_cdp_profile_dir(label)

    # 若專屬視窗已在執行，直接提示使用者於已開啟視窗登入即可
    try:
        _http_get_json(f"http://127.0.0.1:{CDP_DEBUG_PORT}/json/version", timeout=0.8)
        return label, profile_dir
    except Exception:
        pass

    cmd = [
        exe_path,
        f"--user-data-dir={profile_dir}",
        f"--remote-debugging-port={CDP_DEBUG_PORT}",
        "--no-first-run",
        "--no-default-browser-check",
        "https://www.youtube.com",
    ]
    _cf = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=_cf)
    return label, profile_dir


def fetch_cdp_cookies(prefer: str = "chrome", use_cache: bool = True) -> tuple[str, dict[str, bool], str]:
    """
    透過 Chrome/Edge 官方 CDP 介面讀取專屬設定檔中的三平台登入 Cookie（免破解加密、免鎖檔）。
    內建記憶體快取與併發鎖，避免多場平行側錄同時喚起無頭瀏覽器搶占同一 user-data-dir。
    回傳：(Netscape cookies.txt 字串, {"youtube", "bilibili", "twitch"}, 瀏覽器顯示名稱)
    """
    cache_key = "edge" if "edge" in prefer.lower() else "chrome"
    with _CDP_FETCH_LOCK:
        if use_cache:
            cached = _CDP_COOKIE_CACHE.get(cache_key)
            if cached and (time.monotonic() - cached[0]) < _CDP_COOKIE_CACHE_TTL:
                return cached[1], dict(cached[2]), cached[3]

        found = find_chromium_executable(prefer)
        if not found:
            raise RuntimeError(tr_log("這台電腦找不到 Chrome 或 Edge 瀏覽器。"))
        label, exe_path = found
        profile_dir = get_cdp_profile_dir(label)

        temp_proc: Optional[subprocess.Popen] = None
        port = CDP_DEBUG_PORT
        ws_url = ""

        # 1. 先檢查專屬登入視窗是否正在執行（本機 localhost 回應僅需數毫秒）
        try:
            ver = _http_get_json(f"http://127.0.0.1:{port}/json/version", timeout=0.25)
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
                port = _find_free_port()
                cmd = [
                    exe_path,
                    f"--user-data-dir={profile_dir}",
                    f"--remote-debugging-port={port}",
                    "--headless=new",
                    "--disable-gpu",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "about:blank",
                ]
                _cf = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
                temp_proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=_cf)
                deadline = time.monotonic() + 12.0
                while time.monotonic() < deadline:
                    if temp_proc.poll() is not None:
                        break
                    try:
                        ver = _http_get_json(f"http://127.0.0.1:{port}/json/version", timeout=0.35)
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
                res = _cdp_ws_call(ws_url, "Storage.getCookies", timeout=10.0)
                cookies = res.get("cookies") or []
            except Exception:
                # 備援：改連第一個 page target 呼叫 Network.getAllCookies
                pages = _http_get_json(f"http://127.0.0.1:{port}/json/list", timeout=2.0)
                page_ws = next((str(p.get("webSocketDebuggerUrl", "")) for p in pages if p.get("webSocketDebuggerUrl")), "")
                if not page_ws:
                    raise
                res = _cdp_ws_call(page_ws, "Network.getAllCookies", timeout=10.0)
                cookies = res.get("cookies") or []

            netscape_txt, status = _cookies_to_netscape(cookies)
            _CDP_COOKIE_CACHE[cache_key] = (time.monotonic(), netscape_txt, dict(status), label)
            return netscape_txt, status, label
        finally:
            if temp_proc is not None:
                try:
                    temp_proc.terminate()
                    temp_proc.wait(timeout=3)
                except Exception:
                    try:
                        temp_proc.kill()
                        temp_proc.wait(timeout=2)
                    except Exception:
                        pass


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
    cookies_path: Optional[str | Path] = None,
    log: Optional[Callable[[str], None]] = None,
    fetch_fn: Optional[Callable[..., tuple[str, dict[str, bool], str]]] = None,
) -> Iterator[tuple[Optional[str], Optional[Path]]]:
    """
    統一解析登入模式：
    - cdp_chrome / cdp_edge：透過官方 CDP 讀取專屬瀏覽器登入狀態並寫入系統暫存 cookies.txt，用完立刻刪除。
    - firefox 等一般瀏覽器：直接回傳 --cookies-from-browser 名稱。
    回傳：(yt-dlp 瀏覽器名稱或 None, 暫存 cookies.txt 路徑或 None)
    """
    b = (cookies_from_browser or "").strip().lower()
    if is_cdp_browser_mode(b):
        prefer = "edge" if "edge" in b else "chrome"
        tmp_path: Optional[Path] = None
        _fetch = fetch_fn or fetch_cdp_cookies
        # 僅包覆登入狀態讀取階段，絕不可把 yield 放進 except Exception 內，
        # 否則呼叫端拋出 DownloadCancelledError 等中斷訊號會被誤判為讀取登入失敗並二次 yield 觸發 generator didn't stop after throw()。
        try:
            netscape_txt, status, label = _fetch(prefer=prefer)
            if any(status.values()):
                fd, raw_p = tempfile.mkstemp(prefix="vtclip_ck_", suffix=".txt")
                os.close(fd)
                tmp_path = Path(raw_p)
                with _TEMP_COOKIE_LOCK:
                    _ACTIVE_TEMP_COOKIE_FILES.add(tmp_path)
                try:
                    os.chmod(raw_p, 0o600)
                except OSError:
                    pass
                tmp_path.write_text(netscape_txt, encoding="utf-8")
            else:
                if log:
                    log(tr_log(f"[{label} 專屬登入] 尚未偵測到登入紀錄，將以未登入模式嘗試下載（如需會限／高畫質請先點「登入帳號」）。"))
        except (GeneratorExit, KeyboardInterrupt):
            raise
        except Exception as exc:
            if _is_manual_stop_exception(exc):
                raise
            if tmp_path is not None:
                with _TEMP_COOKIE_LOCK:
                    _ACTIVE_TEMP_COOKIE_FILES.discard(tmp_path)
                if tmp_path.is_file():
                    try:
                        tmp_path.unlink()
                    except Exception:
                        pass
                tmp_path = None
            if log:
                log(tr_log(f"[專屬瀏覽器登入] 讀取登入狀態失敗（{exc}），改以未登入模式嘗試..."))

        try:
            yield None, tmp_path
        finally:
            if tmp_path is not None:
                with _TEMP_COOKIE_LOCK:
                    _ACTIVE_TEMP_COOKIE_FILES.discard(tmp_path)
                if tmp_path.is_file():
                    try:
                        tmp_path.unlink()
                    except Exception:
                        pass
        return

    file_ck = Path(cookies_path) if (cookies_path and Path(cookies_path).is_file()) else None
    yield (b or None), file_ck
