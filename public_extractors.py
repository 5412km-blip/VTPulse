"""
public_extractors.py - 免登入公開影片解析與匿名訪客 Cookie 模組：
- 陸抖（Douyin）：免登入領取匿名訪客 Cookie（無頭 CDP 暫存設定檔，用完即刪）＋ 行動分享頁公開 JSON 備援
- Instagram：公開貼文／Reels 嵌入頁（/embed/captioned/）免登入直連影片解析
- Facebook：公開影片／Reels／fb.watch／share 連結網頁直連 HD/SD MP4 解析
"""

from __future__ import annotations

import html as html_lib
import html.parser
import json
import logging
import math
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, List, Optional, Tuple

from auth_cdp import (
    build_sanitized_browser_env,
    cdp_http_get_json,
    cdp_ws_call,
    cleanup_temp_profile_dir,
    cookies_to_netscape,
    find_chromium_executable,
    find_free_loopback_port,
    has_valid_netscape_cookies,
    is_expected_cdp_browser,
    register_temp_profile_dir,
    sanitize_cdp_log_text,
    terminate_headless_browser_process,
)

_LOGGER = logging.getLogger("vtpulse.public_extractors")

# 匿名訪客 Cookie 與無頭公開探測快取（5~10 分鐘有效，不含任何個人帳號資料；具執行緒鎖與容量上限）
_CACHE_LOCK = threading.Lock()
_MAX_CACHE_ENTRIES = 128
_GUEST_COOKIE_CACHE: dict[str, tuple[float, str]] = {}
_GUEST_COOKIE_TTL = 600.0
_PUBLIC_PROBE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_PUBLIC_PROBE_TTL = 300.0

_MAX_PUBLIC_HTTP_BYTES = 4 * 1024 * 1024
_MAX_TITLE_LEN = 80
_MAX_DOUYIN_TITLE_LEN = 120
_MAX_UPLOADER_LEN = 80

_DOUYIN_DOMAINS = ("douyin.com", "iesdouyin.com")
_INSTAGRAM_DOMAINS = ("instagram.com",)
_FACEBOOK_DOMAINS = ("facebook.com", "fb.watch", "fb.com")

_DESKTOP_NAV_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-Dest": "document",
}

_MOBILE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


def _is_local_only_privacy_enabled() -> bool:
    """檢查是否啟用「🔒 僅本機模式」（VTCLIP_LOCAL_ONLY_PRIVACY=1）。"""
    return os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"


def _clamp_finite_float(value: Any, default: float, min_val: float, max_val: float) -> float:
    if isinstance(value, bool) or value is None:
        return float(default)
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return float(default)
    if not math.isfinite(num):
        return float(default)
    return max(float(min_val), min(float(max_val), num))


def _sanitize_public_text(value: Any, max_len: int) -> str:
    """清除控制字元（含 DEL 與 C1 控制字元）、壓縮空白並限制長度。"""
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


def _extract_http_host(url: Any) -> Optional[str]:
    """以 urlsplit 嚴格解析公開 http/https 主機名稱（拒 userinfo、反斜線、空白、控制字元與非法埠號）。"""
    if not isinstance(url, str):
        return None
    if any(ord(ch) < 32 or 0x7F <= ord(ch) <= 0x9F for ch in url):
        return None
    u = url.strip()
    if not u or "\\" in u or any(ch.isspace() for ch in u):
        return None
    try:
        parsed = urllib.parse.urlsplit(u)
    except ValueError:
        return None
    if (parsed.scheme or "").lower() not in ("http", "https"):
        return None
    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    raw_host = (parsed.hostname or "").strip().lower()
    if not raw_host or "%" in raw_host or "%" in (parsed.netloc or "") or ":" in raw_host:
        return None
    if raw_host.startswith(".") or ".." in raw_host:
        return None
    host = raw_host[:-1] if raw_host.endswith(".") else raw_host
    if not host:
        return None
    try:
        host_ascii = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None
    if not host_ascii or any(ch.isspace() or ord(ch) < 32 or ord(ch) >= 127 for ch in host_ascii):
        return None
    return host_ascii


def _host_in_domains(host: Optional[str], domains: Tuple[str, ...]) -> bool:
    if not host:
        return False
    return any(host == d or host.endswith("." + d) for d in domains)


def is_douyin_url(url: str) -> bool:
    return _host_in_domains(_extract_http_host(url), _DOUYIN_DOMAINS)


def is_instagram_url(url: str) -> bool:
    return _host_in_domains(_extract_http_host(url), _INSTAGRAM_DOMAINS)


def is_facebook_url(url: str) -> bool:
    return _host_in_domains(_extract_http_host(url), _FACEBOOK_DOMAINS)


def _is_valid_public_url(raw_url: Any) -> bool:
    """驗證網址為無控制字元、不以 '-' 開頭且通過公網 DNS 解析檢查的公開 http/https 網址。"""
    if not isinstance(raw_url, str):
        return False
    if any(ord(ch) < 32 or 0x7F <= ord(ch) <= 0x9F for ch in raw_url):
        return False
    u = raw_url.strip()
    if not u or u.startswith("-"):
        return False
    from local_bridge import _is_valid_bridge_url_resolved

    return bool(_is_valid_bridge_url_resolved(u))


def _open_public_url(req: urllib.request.Request, timeout: float = 12.0) -> Any:
    """透過 local_bridge.open_public_url() 停用系統 Proxy、啟用 IP 釘選與安全 3xx 重導向。"""
    from local_bridge import open_public_url

    return open_public_url(req, timeout=timeout)


def _read_bounded_http_text(resp: Any, max_bytes: int = _MAX_PUBLIC_HTTP_BYTES) -> str:
    """有限長度串流讀取 HTTP 回應內容（上限 4 MB），防止無界回應導致記憶體耗盡。"""
    chunks: List[bytes] = []
    total = 0
    while True:
        remain = (max_bytes + 1) - total
        if remain <= 0:
            raise ValueError("HTTP response exceeded 4 MB limit")
        chunk = resp.read(min(65536, remain))
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValueError("HTTP response exceeded 4 MB limit")
        chunks.append(chunk)
    return b"".join(chunks).decode("utf-8", errors="replace")


def _safe_origin_referer(raw_url: str) -> str:
    """由已驗證公網 URL 萃取 origin 作為 Referer（不含路徑、查詢參數或憑證）。"""
    if not _is_valid_public_url(raw_url):
        return ""
    try:
        p = urllib.parse.urlsplit(raw_url.strip())
        scheme = (p.scheme or "").lower()
        host = (p.hostname or "").strip().lower()
        if scheme not in ("http", "https") or not host:
            return ""
        port = p.port
        default_port = 443 if scheme == "https" else 80
        host_part = f"[{host}]" if ":" in host else host
        if port is not None and port != default_port:
            return f"{scheme}://{host_part}:{port}/"
        return f"{scheme}://{host_part}/"
    except ValueError:
        return ""


def _cache_get_guest(cache_key: str) -> Optional[str]:
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _GUEST_COOKIE_CACHE.get(cache_key)
        if entry is None:
            return None
        if (now - entry[0]) >= _GUEST_COOKIE_TTL:
            _GUEST_COOKIE_CACHE.pop(cache_key, None)
            return None
        return entry[1] or None


def _cache_set_guest(cache_key: str, value: str) -> None:
    now = time.monotonic()
    with _CACHE_LOCK:
        expired = [k for k, (ts, _v) in _GUEST_COOKIE_CACHE.items() if (now - ts) >= _GUEST_COOKIE_TTL]
        for k in expired:
            _GUEST_COOKIE_CACHE.pop(k, None)
        if cache_key not in _GUEST_COOKIE_CACHE and len(_GUEST_COOKIE_CACHE) >= _MAX_CACHE_ENTRIES:
            oldest = sorted(_GUEST_COOKIE_CACHE.items(), key=lambda kv: kv[1][0])
            drop_cnt = len(_GUEST_COOKIE_CACHE) - _MAX_CACHE_ENTRIES + 1
            for k, _ in oldest[:drop_cnt]:
                _GUEST_COOKIE_CACHE.pop(k, None)
        _GUEST_COOKIE_CACHE[cache_key] = (now, value)


def _cache_get_probe(cache_key: str) -> Optional[dict[str, Any]]:
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _PUBLIC_PROBE_CACHE.get(cache_key)
        if entry is None:
            return None
        if (now - entry[0]) >= _PUBLIC_PROBE_TTL:
            _PUBLIC_PROBE_CACHE.pop(cache_key, None)
            return None
        return dict(entry[1])


def _cache_set_probe(cache_key: str, value: dict[str, Any]) -> None:
    now = time.monotonic()
    with _CACHE_LOCK:
        expired = [k for k, (ts, _v) in _PUBLIC_PROBE_CACHE.items() if (now - ts) >= _PUBLIC_PROBE_TTL]
        for k in expired:
            _PUBLIC_PROBE_CACHE.pop(k, None)
        if cache_key not in _PUBLIC_PROBE_CACHE and len(_PUBLIC_PROBE_CACHE) >= _MAX_CACHE_ENTRIES:
            oldest = sorted(_PUBLIC_PROBE_CACHE.items(), key=lambda kv: kv[1][0])
            drop_cnt = len(_PUBLIC_PROBE_CACHE) - _MAX_CACHE_ENTRIES + 1
            for k, _ in oldest[:drop_cnt]:
                _PUBLIC_PROBE_CACHE.pop(k, None)
        _PUBLIC_PROBE_CACHE[cache_key] = (now, dict(value))


class _InstagramEmbedHTMLParser(html.parser.HTMLParser):
    """線性時間輕量 HTML 解析器：擷取 Instagram 嵌入頁 <video>/<source> src 與 div.Caption 文字。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.video_srcs: List[str] = []
        self._in_video = False
        self._caption_depth = 0
        self._caption_parts: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        low = tag.lower()
        attr_map = {str(k).lower(): (v or "") for k, v in attrs if k}
        if low == "video":
            self._in_video = True
            src = attr_map.get("src", "").strip()
            if src:
                self.video_srcs.append(src)
        elif low == "source" and self._in_video:
            src = attr_map.get("src", "").strip()
            if src:
                self.video_srcs.append(src)
        elif low == "div":
            if self._caption_depth > 0:
                self._caption_depth += 1
            else:
                cls_tokens = {tok.lower() for tok in attr_map.get("class", "").split()}
                if "caption" in cls_tokens and not self._caption_parts:
                    self._caption_depth = 1

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low == "video":
            self._in_video = False
        elif low == "div" and self._caption_depth > 0:
            self._caption_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._caption_depth > 0 and data:
            self._caption_parts.append(data)

    @property
    def caption_text(self) -> str:
        return " ".join(self._caption_parts)


class _FacebookPageHTMLParser(html.parser.HTMLParser):
    """線性時間輕量 HTML 解析器：擷取 Facebook 頁面 og:title 與 <title> 文字。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.og_title: str = ""
        self._in_title = False
        self._title_parts: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        low = tag.lower()
        if low == "meta" and not self.og_title:
            attr_map = {str(k).lower(): (v or "") for k, v in attrs if k}
            if attr_map.get("property", "").strip().lower() == "og:title":
                content = attr_map.get("content", "").strip()
                if content:
                    self.og_title = content
        elif low == "title" and not self._title_parts:
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title and data:
            self._title_parts.append(data)

    @property
    def title_text(self) -> str:
        return "".join(self._title_parts).strip()


def fetch_guest_cookies_via_cdp(
    target_url: str,
    cache_key: str = "douyin",
    wait_sec: float = 2.5,
) -> Optional[str]:
    """
    以完全乾淨的暫存無頭瀏覽器開啟目標公開頁面，領取平台自動簽發的「免登入匿名訪客 Cookie」
    （例如抖音的 ttwid / __ac_nonce / msToken），用完立刻刪除暫存目錄，不需使用者註冊或登入任何帳號。
    """
    if _is_local_only_privacy_enabled():
        _LOGGER.debug("Local-only privacy mode enabled; blocked fetch_guest_cookies_via_cdp.")
        return None

    if not isinstance(target_url, str) or not isinstance(cache_key, str) or not cache_key.strip():
        return None
    clean_key = cache_key.strip()
    clean_url = target_url.strip()
    if not _is_valid_public_url(clean_url):
        _LOGGER.debug("Blocked non-public target_url in fetch_guest_cookies_via_cdp.")
        return None

    eff_wait = _clamp_finite_float(wait_sec, default=2.5, min_val=0.1, max_val=15.0)

    cached = _cache_get_guest(clean_key)
    if cached:
        return cached

    found = find_chromium_executable("chrome") or find_chromium_executable("edge")
    if not found:
        return None
    label, exe_path = found

    tmp_profile = Path(tempfile.mkdtemp(prefix="vtclip_guest_"))
    register_temp_profile_dir(tmp_profile)
    port = find_free_loopback_port()
    proc: Optional[subprocess.Popen[Any]] = None
    ws_url = ""
    try:
        cmd = [
            exe_path,
            f"--user-data-dir={tmp_profile}",
            f"--remote-debugging-port={port}",
            "--remote-debugging-address=127.0.0.1",
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--mute-audio",
            "--",
            clean_url,
        ]
        _cf = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=build_sanitized_browser_env(),
            creationflags=_cf,
        )
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            try:
                ver = cdp_http_get_json(f"http://127.0.0.1:{port}/json/version", timeout=0.35, expected_port=port)
                if is_expected_cdp_browser(ver, label):
                    ws_url = str(ver.get("webSocketDebuggerUrl") or "")
                    if ws_url:
                        break
            except Exception:
                time.sleep(0.15)
        if not ws_url:
            return None

        # 等待頁面 JS 寫入匿名訪客 Cookie（定期檢查子行程是否早退）
        wait_deadline = time.monotonic() + eff_wait
        while time.monotonic() < wait_deadline:
            if proc.poll() is not None:
                return None
            rem = wait_deadline - time.monotonic()
            if rem <= 0.0:
                break
            time.sleep(min(0.2, rem))

        try:
            res = cdp_ws_call(ws_url, "Storage.getCookies", timeout=8.0, expected_port=port)
            cookies = res.get("cookies") if isinstance(res, dict) else []
        except Exception:
            pages = cdp_http_get_json(f"http://127.0.0.1:{port}/json/list", timeout=2.0, expected_port=port)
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
                return None
            res = cdp_ws_call(page_ws, "Network.getAllCookies", timeout=8.0, expected_port=port)
            cookies = res.get("cookies") if isinstance(res, dict) else []

        if not isinstance(cookies, list) or not cookies:
            return None
        netscape_txt, _ = cookies_to_netscape(cookies)
        if not has_valid_netscape_cookies(netscape_txt):
            return None
        _cache_set_guest(clean_key, netscape_txt)
        return netscape_txt
    except Exception as exc:
        _LOGGER.debug("fetch_guest_cookies_via_cdp failed: %s", sanitize_cdp_log_text(exc, max_len=200))
        return None
    finally:
        if proc is not None:
            terminate_headless_browser_process(proc, ws_url=ws_url, expected_port=port, graceful_timeout=2.0)
        cleanup_temp_profile_dir(tmp_profile)


def _unescape_json_url(raw: str) -> str:
    s = raw.strip()
    try:
        s = json.loads(f'"{s}"')
    except Exception:
        s = s.replace("\\/", "/").replace("\\u0026", "&").replace("\\u0025", "%")
    return html_lib.unescape(s).strip()


def _parse_douyin_duration_sec(raw_val: Any) -> int:
    """安全解析抖音影片片長（確保 1000 ms 為 1 秒、下限 >= 0，排除 bool/NaN/Inf）。"""
    if isinstance(raw_val, bool) or raw_val is None:
        return 0
    try:
        dur_f = float(raw_val)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(dur_f) or dur_f <= 0.0:
        return 0
    if dur_f >= 1000.0:
        return max(0, int(dur_f // 1000.0))
    return max(0, int(dur_f))


def probe_douyin_public_mobile(url: str) -> Optional[dict[str, Any]]:
    """
    免登入解析陸抖行動分享頁（iesdouyin.com）：
    跟隨短網址重導向取得影片 ID，並從行動頁 _ROUTER_DATA 擷取標題、作者與無浮水印 MP4 直連網址。
    """
    if _is_local_only_privacy_enabled():
        _LOGGER.debug("Local-only privacy mode enabled; blocked probe_douyin_public_mobile.")
        return None
    if not is_douyin_url(url):
        return None
    clean_url = url.strip()
    if not _is_valid_public_url(clean_url):
        return None

    try:
        req = urllib.request.Request(clean_url, headers=_MOBILE_HEADERS)
        with _open_public_url(req, timeout=12.0) as resp:
            final_url = str(resp.geturl() or clean_url)
            body = _read_bounded_http_text(resp)

        m_id = re.search(r"/(?:video|note)/(\d{15,22})", final_url)
        aweme_id = m_id.group(1) if m_id else ""
        final_host = _extract_http_host(final_url)
        if aweme_id and not _host_in_domains(final_host, ("iesdouyin.com",)):
            share_u = f"https://www.iesdouyin.com/share/video/{aweme_id}/"
            req2 = urllib.request.Request(share_u, headers=_MOBILE_HEADERS)
            with _open_public_url(req2, timeout=12.0) as resp2:
                body = _read_bounded_http_text(resp2)

        m_router = re.search(r"window\._ROUTER_DATA\s*=\s*", body)
        if not m_router:
            return None
        start_idx = m_router.end()
        if start_idx >= len(body) or body[start_idx] != "{":
            return None
        data, _ = json.JSONDecoder().raw_decode(body, start_idx)
        if not isinstance(data, dict):
            return None
        loader = data.get("loaderData")
        if not isinstance(loader, dict):
            return None
        item_info: dict[str, Any] = {}
        for v in loader.values():
            if not isinstance(v, dict):
                continue
            vres = v.get("videoInfoRes")
            if not isinstance(vres, dict):
                continue
            items = vres.get("item_list")
            if isinstance(items, list) and items and isinstance(items[0], dict):
                item_info = items[0]
                break
        if not item_info:
            return None

        desc = _sanitize_public_text(item_info.get("desc"), _MAX_DOUYIN_TITLE_LEN)
        author_obj = item_info.get("author")
        author = (
            _sanitize_public_text(author_obj.get("nickname"), _MAX_UPLOADER_LEN)
            if isinstance(author_obj, dict)
            else ""
        )
        video_obj = item_info.get("video")
        if not isinstance(video_obj, dict):
            return None
        dur_sec = _parse_douyin_duration_sec(video_obj.get("duration"))
        play_addr = video_obj.get("play_addr")
        if not isinstance(play_addr, dict):
            return None
        url_list = play_addr.get("url_list")
        if not isinstance(url_list, list) or not url_list:
            return None

        play_url = ""
        for cand_raw in url_list:
            if not isinstance(cand_raw, str):
                continue
            cand = cand_raw.replace("playwm", "play").strip()
            if _is_valid_public_url(cand):
                play_url = cand
                break
        if not play_url:
            return None

        title = desc or (f"抖音_{aweme_id}" if aweme_id else "抖音影片")
        uploader = _sanitize_public_text(f"抖音 ({author})" if author else "抖音", _MAX_UPLOADER_LEN)
        return {
            "title": title[:_MAX_DOUYIN_TITLE_LEN],
            "uploader": uploader,
            "duration_sec": dur_sec,
            "video_url": play_url,
            "referer": "https://www.iesdouyin.com/",
            "user_agent": _MOBILE_HEADERS["User-Agent"],
        }
    except (Exception, RecursionError) as exc:
        _LOGGER.debug("probe_douyin_public_mobile failed: %s", sanitize_cdp_log_text(exc, max_len=200))
        return None


def probe_instagram_public_embed(url: str) -> Optional[dict[str, Any]]:
    """
    免登入解析 Instagram 公開貼文／Reels 嵌入頁（/embed/captioned/）：
    擷取公開影片直連 URL、標題與作者。
    """
    if _is_local_only_privacy_enabled():
        _LOGGER.debug("Local-only privacy mode enabled; blocked probe_instagram_public_embed.")
        return None
    if not is_instagram_url(url):
        return None
    try:
        parsed_path = urllib.parse.urlsplit(url.strip()).path or ""
    except ValueError:
        return None
    m = re.search(r"/(p|reel|reels|tv)/([A-Za-z0-9_-]+)", parsed_path, re.IGNORECASE)
    if not m:
        return None
    kind = "reel" if m.group(1).lower().startswith("reel") else m.group(1).lower()
    shortcode = m.group(2)

    for suffix in ("embed/captioned/", "embed/"):
        embed_url = f"https://www.instagram.com/{kind}/{shortcode}/{suffix}"
        try:
            req = urllib.request.Request(embed_url, headers=_DESKTOP_NAV_HEADERS)
            with _open_public_url(req, timeout=12.0) as resp:
                body = _read_bounded_http_text(resp)
        except Exception as exc:
            _LOGGER.debug("probe_instagram_public_embed fetch failed: %s", sanitize_cdp_log_text(exc, max_len=200))
            continue

        parser = _InstagramEmbedHTMLParser()
        try:
            parser.feed(body)
            parser.close()
        except Exception as exc:
            _LOGGER.debug("probe_instagram_public_embed HTML parse failed: %s", sanitize_cdp_log_text(exc, max_len=200))

        video_url = ""
        for mv in re.finditer(r'"video_url"\s*:\s*"(https?:[^"]+)"', body, re.IGNORECASE):
            cand = _unescape_json_url(mv.group(1))
            if _is_valid_public_url(cand):
                video_url = cand
                break
        if not video_url:
            for raw_src in parser.video_srcs:
                cand = _unescape_json_url(raw_src)
                if _is_valid_public_url(cand):
                    video_url = cand
                    break
        if not video_url:
            continue

        author = ""
        ma = re.search(r'"username"\s*:\s*"([^"]+)"', body)
        if ma:
            author = _sanitize_public_text(ma.group(1), 60)

        title = _sanitize_public_text(parser.caption_text, _MAX_TITLE_LEN)
        if not title:
            title = _sanitize_public_text(
                f"Instagram_{author}_{shortcode}" if author else f"Instagram_{shortcode}",
                _MAX_TITLE_LEN,
            )
        uploader = _sanitize_public_text(f"Instagram (@{author})" if author else "Instagram", _MAX_UPLOADER_LEN)

        return {
            "title": title,
            "uploader": uploader,
            "duration_sec": 0,
            "video_url": video_url,
            "referer": "https://www.instagram.com/",
            "user_agent": _DESKTOP_NAV_HEADERS["User-Agent"],
        }
    return None


def probe_facebook_public_video(url: str) -> Optional[dict[str, Any]]:
    """
    免登入解析 Facebook 公開影片／Reels／fb.watch／share 頁面：
    優先擷取 browser_native_hd_url / playable_url_quality_hd，次選 SD 直連網址。
    """
    if _is_local_only_privacy_enabled():
        _LOGGER.debug("Local-only privacy mode enabled; blocked probe_facebook_public_video.")
        return None
    if not is_facebook_url(url):
        return None
    clean_url = url.strip()
    if not _is_valid_public_url(clean_url):
        return None

    try:
        req = urllib.request.Request(clean_url, headers=_DESKTOP_NAV_HEADERS)
        with _open_public_url(req, timeout=12.0) as resp:
            body = _read_bounded_http_text(resp)
    except Exception as exc:
        _LOGGER.debug("probe_facebook_public_video fetch failed: %s", sanitize_cdp_log_text(exc, max_len=200))
        return None

    video_url = ""
    for pat in (
        r'"browser_native_hd_url"\s*:\s*"(https?:[^"]+)"',
        r'"playable_url_quality_hd"\s*:\s*"(https?:[^"]+)"',
        r'"hd_src"\s*:\s*"(https?:[^"]+)"',
        r'"browser_native_sd_url"\s*:\s*"(https?:[^"]+)"',
        r'"playable_url"\s*:\s*"(https?:[^"]+)"',
        r'"sd_src"\s*:\s*"(https?:[^"]+)"',
    ):
        for mv in re.finditer(pat, body):
            cand = _unescape_json_url(mv.group(1))
            if _is_valid_public_url(cand):
                video_url = cand
                break
        if video_url:
            break
    if not video_url:
        return None

    parser = _FacebookPageHTMLParser()
    try:
        parser.feed(body)
        parser.close()
    except Exception as exc:
        _LOGGER.debug("probe_facebook_public_video HTML parse failed: %s", sanitize_cdp_log_text(exc, max_len=200))

    title = ""
    for cand_raw in (parser.og_title, parser.title_text):
        cand_t = _sanitize_public_text(cand_raw, 200)
        if cand_t and cand_t.lower() not in ("facebook", "watch", "log in or sign up to view"):
            title = re.sub(r"\s*\|\s*Facebook\s*$", "", cand_t, flags=re.IGNORECASE).strip()
            if title:
                break
    if not title:
        title = "Facebook_video"

    return {
        "title": _sanitize_public_text(title, _MAX_TITLE_LEN),
        "uploader": "Facebook",
        "duration_sec": 0,
        "video_url": video_url,
        "referer": "https://www.facebook.com/",
        "user_agent": _DESKTOP_NAV_HEADERS["User-Agent"],
    }


def probe_public_via_headless_cdp(url: str, max_wait_sec: float = 9.0) -> Optional[dict[str, Any]]:
    """
    免登入通用公開影片擷取器（陸抖／IG／FB 等前端動態渲染網站）：
    以完全乾淨的暫存無頭瀏覽器開啟公開頁面，從頁面實際載入的媒體資源與 <video> 讀取標題、片長與直連串流網址。
    內建 5 分鐘快取，確認檔名與正式下載只需開啟一次，用完立即清除暫存設定檔。
    """
    if _is_local_only_privacy_enabled():
        _LOGGER.debug("Local-only privacy mode enabled; blocked probe_public_via_headless_cdp.")
        return None
    if not isinstance(url, str):
        return None
    clean_url = url.strip()
    if not _is_valid_public_url(clean_url):
        _LOGGER.debug("Blocked non-public url in probe_public_via_headless_cdp.")
        return None

    eff_max_wait = _clamp_finite_float(max_wait_sec, default=9.0, min_val=0.5, max_val=30.0)

    cached = _cache_get_probe(clean_url)
    if cached is not None:
        return cached

    found = find_chromium_executable("chrome") or find_chromium_executable("edge")
    if not found:
        return None
    label, exe_path = found

    tmp_profile = Path(tempfile.mkdtemp(prefix="vtclip_pub_"))
    register_temp_profile_dir(tmp_profile)
    port = find_free_loopback_port()
    proc: Optional[subprocess.Popen[Any]] = None
    browser_ws = ""
    page_ws = ""
    try:
        cmd = [
            exe_path,
            f"--user-data-dir={tmp_profile}",
            f"--remote-debugging-port={port}",
            "--remote-debugging-address=127.0.0.1",
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--mute-audio",
            "--autoplay-policy=no-user-gesture-required",
            "--",
            clean_url,
        ]
        _cf = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=build_sanitized_browser_env(),
            creationflags=_cf,
        )
        boot_deadline = time.monotonic() + 10.0
        while time.monotonic() < boot_deadline:
            if proc.poll() is not None:
                break
            try:
                if not browser_ws:
                    ver = cdp_http_get_json(
                        f"http://127.0.0.1:{port}/json/version",
                        timeout=0.4,
                        expected_port=port,
                    )
                    if is_expected_cdp_browser(ver, label):
                        browser_ws = str(ver.get("webSocketDebuggerUrl") or "")
                    else:
                        time.sleep(0.15)
                        continue
                pages = cdp_http_get_json(
                    f"http://127.0.0.1:{port}/json/list",
                    timeout=0.4,
                    expected_port=port,
                )
                if isinstance(pages, list):
                    for pg in pages:
                        if isinstance(pg, dict) and pg.get("type") == "page" and pg.get("webSocketDebuggerUrl"):
                            page_ws = str(pg["webSocketDebuggerUrl"])
                            break
                if page_ws:
                    break
            except Exception:
                time.sleep(0.15)
        if not page_ws:
            return None

        js = """(() => {
            const direct = [];
            let dur = 0;
            const p = window.player;
            if (p && p.config && p.config.url) {
                const u = p.config.url;
                if (typeof u === 'string' && u.startsWith('http')) direct.push(u);
                else if (Array.isArray(u)) {
                    for (const item of u) {
                        const s = typeof item === 'string' ? item : (item && item.src);
                        if (typeof s === 'string' && s.startsWith('http')) direct.push(s);
                    }
                }
            }
            for (const v of document.querySelectorAll('video')) {
                if (v.duration && isFinite(v.duration) && v.duration > dur) dur = v.duration;
                if (v.currentSrc && v.currentSrc.startsWith('http')) direct.push(v.currentSrc);
                if (v.src && v.src.startsWith('http')) direct.push(v.src);
                for (const s of v.querySelectorAll('source')) {
                    if (s.src && s.src.startsWith('http')) direct.push(s.src);
                }
            }
            const res = performance.getEntriesByType('resource')
                .map(e => ({name: e.name || '', size: e.transferSize || e.decodedBodySize || 0}))
                .filter(r => r.name.startsWith('http'))
                .filter(r => !/uuu_265\\.mp4|aweme\\/detail|\\.(js|css|png|jpg|jpeg|webp|svg|woff|woff2|ico|json)(\\?|$)/i.test(r.name))
                .filter(r => /douyinvod|zjcdn\\.com\\/.*video|video\\/tos\\/|fbcdn\\.net.*\\.mp4|cdninstagram\\.com.*\\.mp4|mime_type=video|\\.mp4(\\?|$)/i.test(r.name));
            res.sort((a, b) => b.size - a.size);
            return JSON.stringify({
                title: document.title || '',
                href: location.href || '',
                dur: Math.round(dur || 0),
                direct,
                media: res.slice(0, 6)
            });
        })()"""

        best: Optional[dict[str, Any]] = None
        poll_deadline = time.monotonic() + eff_max_wait
        while time.monotonic() < poll_deadline:
            if proc.poll() is not None:
                break
            rem = poll_deadline - time.monotonic()
            if rem <= 0.0:
                break
            time.sleep(min(0.65, rem))
            if proc.poll() is not None:
                break
            try:
                r = cdp_ws_call(
                    page_ws,
                    "Runtime.evaluate",
                    {"expression": js, "returnByValue": True},
                    timeout=5.0,
                    expected_port=port,
                )
                if not isinstance(r, dict):
                    continue
                res_obj = r.get("result")
                if not isinstance(res_obj, dict):
                    continue
                val = res_obj.get("value")
                if not isinstance(val, str) or not val:
                    continue
                obj = json.loads(val)
                if not isinstance(obj, dict):
                    continue
            except (Exception, RecursionError) as exc:
                _LOGGER.debug("probe_public_via_headless_cdp poll failed: %s", sanitize_cdp_log_text(exc, max_len=200))
                continue

            v_url = ""
            direct_list = obj.get("direct")
            if isinstance(direct_list, list):
                for d_u in direct_list:
                    if isinstance(d_u, str) and "uuu_265.mp4" not in d_u and _is_valid_public_url(d_u):
                        v_url = d_u.strip()
                        break
            if not v_url:
                media_list = obj.get("media")
                if isinstance(media_list, list):
                    for m_item in media_list:
                        if not isinstance(m_item, dict):
                            continue
                        cand = m_item.get("name")
                        if isinstance(cand, str) and _is_valid_public_url(cand):
                            v_url = cand.strip()
                            break
            if v_url:
                raw_t = _sanitize_public_text(obj.get("title"), 200)
                raw_t = re.sub(r"\s*[-|｜]\s*(?:抖音|Instagram|Facebook)\s*$", "", raw_t, flags=re.IGNORECASE).strip()
                href_raw = obj.get("href")
                href = href_raw.strip() if isinstance(href_raw, str) and href_raw.strip() else clean_url
                if is_douyin_url(href):
                    host_lbl = "抖音"
                    ref_u = "https://www.douyin.com/"
                elif is_instagram_url(href):
                    host_lbl = "Instagram"
                    ref_u = "https://www.instagram.com/"
                elif is_facebook_url(href):
                    host_lbl = "Facebook"
                    ref_u = "https://www.facebook.com/"
                else:
                    host_lbl = "公開網頁"
                    ref_u = _safe_origin_referer(href) or _safe_origin_referer(clean_url)

                raw_dur = obj.get("dur")
                dur_sec = 0
                if not isinstance(raw_dur, bool) and isinstance(raw_dur, (int, float)):
                    try:
                        dur_f = float(raw_dur)
                        if math.isfinite(dur_f) and dur_f > 0.0:
                            dur_sec = int(dur_f)
                    except OverflowError:
                        dur_sec = 0

                best = {
                    "title": _sanitize_public_text(raw_t, _MAX_TITLE_LEN) or f"{host_lbl}_video",
                    "uploader": _sanitize_public_text(host_lbl, _MAX_UPLOADER_LEN),
                    "duration_sec": dur_sec,
                    "video_url": v_url,
                    "referer": ref_u,
                    "user_agent": _DESKTOP_NAV_HEADERS["User-Agent"],
                }
                if best["duration_sec"] > 0:
                    break
        if best is not None:
            _cache_set_probe(clean_url, best)
        return best
    except Exception as exc:
        _LOGGER.debug("probe_public_via_headless_cdp failed: %s", sanitize_cdp_log_text(exc, max_len=200))
        return None
    finally:
        if proc is not None:
            terminate_headless_browser_process(
                proc,
                ws_url=browser_ws or page_ws,
                expected_port=port,
                graceful_timeout=2.0,
            )
        cleanup_temp_profile_dir(tmp_profile)


def probe_public_social_video(url: str) -> Optional[dict[str, Any]]:
    """依網址自動路由至對應的免登入公開解析器（快速 HTML 頁優先，失敗則走無頭公開頁面擷取）"""
    if _is_local_only_privacy_enabled():
        _LOGGER.debug("Local-only privacy mode enabled; blocked probe_public_social_video.")
        return None
    if not isinstance(url, str):
        return None
    if is_douyin_url(url):
        return probe_douyin_public_mobile(url) or probe_public_via_headless_cdp(url)
    if is_instagram_url(url):
        return probe_instagram_public_embed(url) or probe_public_via_headless_cdp(url)
    if is_facebook_url(url):
        return probe_facebook_public_video(url) or probe_public_via_headless_cdp(url)
    return None
