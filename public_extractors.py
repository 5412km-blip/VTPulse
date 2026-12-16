"""
public_extractors.py - 免登入公開影片解析與匿名訪客 Cookie 模組：
- 陸抖（Douyin）：免登入領取匿名訪客 Cookie（無頭 CDP 暫存設定檔，用完即刪）＋ 行動分享頁公開 JSON 備援
- Instagram：公開貼文／Reels 嵌入頁（/embed/captioned/）免登入直連影片解析
- Facebook：公開影片／Reels／fb.watch／share 連結網頁直連 HD/SD MP4 解析
"""

from __future__ import annotations

import html as html_lib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

from auth_cdp import (
    _cdp_ws_call,
    _cookies_to_netscape,
    _find_free_port,
    _http_get_json,
    find_chromium_executable,
)

# 匿名訪客 Cookie 與無頭公開探測快取（5~10 分鐘有效，不含任何個人帳號資料）
_GUEST_COOKIE_CACHE: dict[str, tuple[float, str]] = {}
_GUEST_COOKIE_TTL = 600.0
_PUBLIC_PROBE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_PUBLIC_PROBE_TTL = 300.0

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


def is_douyin_url(url: str) -> bool:
    low = (url or "").lower()
    return "douyin.com" in low or "iesdouyin.com" in low


def is_instagram_url(url: str) -> bool:
    return "instagram.com" in (url or "").lower()


def is_facebook_url(url: str) -> bool:
    low = (url or "").lower()
    return "facebook.com" in low or "fb.watch" in low or "fb.com" in low


def fetch_guest_cookies_via_cdp(
    target_url: str,
    cache_key: str = "douyin",
    wait_sec: float = 2.5,
) -> Optional[str]:
    """
    以完全乾淨的暫存無頭瀏覽器開啟目標公開頁面，領取平台自動簽發的「免登入匿名訪客 Cookie」
    （例如抖音的 ttwid / __ac_nonce / msToken），用完立刻刪除暫存目錄，不需使用者註冊或登入任何帳號。
    """
    cached = _GUEST_COOKIE_CACHE.get(cache_key)
    if cached and (time.time() - cached[0]) < _GUEST_COOKIE_TTL and cached[1]:
        return cached[1]

    found = find_chromium_executable("chrome") or find_chromium_executable("edge")
    if not found:
        return None
    _label, exe_path = found

    tmp_profile = Path(tempfile.mkdtemp(prefix="vtclip_guest_"))
    port = _find_free_port()
    proc: Optional[subprocess.Popen] = None
    try:
        cmd = [
            exe_path,
            f"--user-data-dir={tmp_profile}",
            f"--remote-debugging-port={port}",
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--mute-audio",
            target_url,
        ]
        _cf = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=_cf)
        ws_url = ""
        deadline = time.time() + 10.0
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            try:
                ver = _http_get_json(f"http://127.0.0.1:{port}/json/version", timeout=0.35)
                ws_url = str(ver.get("webSocketDebuggerUrl") or "")
                if ws_url:
                    break
            except Exception:
                time.sleep(0.15)
        if not ws_url:
            return None

        # 等待頁面 JS 寫入匿名訪客 Cookie
        time.sleep(wait_sec)
        try:
            res = _cdp_ws_call(ws_url, "Storage.getCookies", timeout=8.0)
            cookies = res.get("cookies") or []
        except Exception:
            pages = _http_get_json(f"http://127.0.0.1:{port}/json/list", timeout=2.0)
            page_ws = next((str(p.get("webSocketDebuggerUrl", "")) for p in pages if p.get("webSocketDebuggerUrl")), "")
            if not page_ws:
                return None
            res = _cdp_ws_call(page_ws, "Network.getAllCookies", timeout=8.0)
            cookies = res.get("cookies") or []

        if not cookies:
            return None
        netscape_txt, _ = _cookies_to_netscape(cookies)
        if netscape_txt.count("\n") <= 2:
            return None
        _GUEST_COOKIE_CACHE[cache_key] = (time.time(), netscape_txt)
        return netscape_txt
    except Exception:
        return None
    finally:
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        shutil.rmtree(tmp_profile, ignore_errors=True)


def _unescape_json_url(raw: str) -> str:
    s = raw.strip()
    try:
        s = json.loads(f'"{s}"')
    except Exception:
        s = s.replace("\\/", "/").replace("\\u0026", "&").replace("\\u0025", "%")
    return html_lib.unescape(s).strip()


def probe_douyin_public_mobile(url: str) -> Optional[dict[str, Any]]:
    """
    免登入解析陸抖行動分享頁（iesdouyin.com）：
    跟隨短網址重導向取得影片 ID，並從行動頁 _ROUTER_DATA 擷取標題、作者與無浮水印 MP4 直連網址。
    """
    try:
        req = urllib.request.Request(url, headers=_MOBILE_HEADERS)
        with urllib.request.urlopen(req, timeout=12) as resp:
            final_url = resp.geturl() or url
            body = resp.read().decode("utf-8", errors="replace")

        m_id = re.search(r"/(?:video|note)/(\d{15,22})", final_url)
        aweme_id = m_id.group(1) if m_id else ""
        if aweme_id and "iesdouyin.com" not in final_url.lower():
            share_u = f"https://www.iesdouyin.com/share/video/{aweme_id}/"
            req2 = urllib.request.Request(share_u, headers=_MOBILE_HEADERS)
            with urllib.request.urlopen(req2, timeout=12) as resp2:
                body = resp2.read().decode("utf-8", errors="replace")

        m_router = re.search(r"window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", body, re.DOTALL)
        if not m_router:
            return None
        data = json.loads(m_router.group(1))
        loader = data.get("loaderData") or {}
        item_info: dict[str, Any] = {}
        for v in loader.values():
            if isinstance(v, dict) and isinstance(v.get("videoInfoRes"), dict):
                items = v["videoInfoRes"].get("item_list") or []
                if items and isinstance(items[0], dict):
                    item_info = items[0]
                    break
        if not item_info:
            return None

        desc = str(item_info.get("desc") or "").strip()
        author = str((item_info.get("author") or {}).get("nickname") or "").strip()
        video_obj = item_info.get("video") or {}
        dur_ms = int(video_obj.get("duration") or 0)
        url_list = (video_obj.get("play_addr") or {}).get("url_list") or []
        if not url_list:
            return None
        play_url = str(url_list[0]).replace("playwm", "play")
        return {
            "title": desc or (f"抖音_{aweme_id}" if aweme_id else "抖音影片"),
            "uploader": f"抖音 ({author})" if author else "抖音",
            "duration_sec": dur_ms // 1000 if dur_ms > 1000 else dur_ms,
            "video_url": play_url,
            "referer": "https://www.iesdouyin.com/",
            "user_agent": _MOBILE_HEADERS["User-Agent"],
        }
    except Exception:
        return None


def probe_instagram_public_embed(url: str) -> Optional[dict[str, Any]]:
    """
    免登入解析 Instagram 公開貼文／Reels 嵌入頁（/embed/captioned/）：
    擷取公開影片直連 URL、標題與作者。
    """
    m = re.search(r"instagram\.com/(p|reel|reels|tv)/([A-Za-z0-9_-]+)", url, re.IGNORECASE)
    if not m:
        return None
    kind = "reel" if m.group(1).lower().startswith("reel") else m.group(1).lower()
    shortcode = m.group(2)

    for suffix in ("embed/captioned/", "embed/"):
        embed_url = f"https://www.instagram.com/{kind}/{shortcode}/{suffix}"
        try:
            req = urllib.request.Request(embed_url, headers=_DESKTOP_NAV_HEADERS)
            with urllib.request.urlopen(req, timeout=12) as resp:
                body = resp.read().decode("utf-8", errors="replace")
        except Exception:
            continue

        video_url = ""
        for pat in (
            r'"video_url"\s*:\s*"(https?:[^"]+)"',
            r'<video[^>]+src=["\'](https?://[^"\']+)["\']',
        ):
            mv = re.search(pat, body, re.IGNORECASE)
            if mv:
                cand = _unescape_json_url(mv.group(1))
                if cand.startswith("http"):
                    video_url = cand
                    break
        if not video_url:
            continue

        author = ""
        ma = re.search(r'"username"\s*:\s*"([^"]+)"', body)
        if ma:
            author = ma.group(1).strip()
        title = ""
        mt = re.search(r'<div[^>]+class="Caption"[^>]*>(.*?)</div>', body, re.DOTALL | re.IGNORECASE)
        if mt:
            title = re.sub(r"<[^>]+>", " ", mt.group(1))
            title = html_lib.unescape(re.sub(r"\s+", " ", title)).strip()[:80]
        if not title:
            title = f"Instagram_{author}_{shortcode}" if author else f"Instagram_{shortcode}"

        return {
            "title": title,
            "uploader": f"Instagram (@{author})" if author else "Instagram",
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
    try:
        req = urllib.request.Request(url, headers=_DESKTOP_NAV_HEADERS)
        with urllib.request.urlopen(req, timeout=12) as resp:
            body = resp.read().decode("utf-8", errors="replace")
    except Exception:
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
        mv = re.search(pat, body)
        if mv:
            cand = _unescape_json_url(mv.group(1))
            if cand.startswith("http"):
                video_url = cand
                break
    if not video_url:
        return None

    title = ""
    for tpat in (
        r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:title["\']',
        r"<title[^>]*>([^<]+)</title>",
    ):
        mt = re.search(tpat, body, re.IGNORECASE)
        if mt and mt.group(1).strip():
            cand_t = html_lib.unescape(mt.group(1).strip())
            if cand_t.lower() not in ("facebook", "watch", "log in or sign up to view"):
                title = re.sub(r"\s*\|\s*Facebook\s*$", "", cand_t, flags=re.IGNORECASE).strip()
                break
    if not title:
        title = "Facebook_video"

    return {
        "title": title[:80],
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
    cache_key = url.strip()
    cached = _PUBLIC_PROBE_CACHE.get(cache_key)
    if cached and (time.time() - cached[0]) < _PUBLIC_PROBE_TTL:
        return dict(cached[1])

    found = find_chromium_executable("chrome") or find_chromium_executable("edge")
    if not found:
        return None
    _label, exe_path = found

    tmp_profile = Path(tempfile.mkdtemp(prefix="vtclip_pub_"))
    port = _find_free_port()
    proc: Optional[subprocess.Popen] = None
    try:
        cmd = [
            exe_path,
            f"--user-data-dir={tmp_profile}",
            f"--remote-debugging-port={port}",
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--mute-audio",
            "--autoplay-policy=no-user-gesture-required",
            url,
        ]
        _cf = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=_cf)
        page_ws = ""
        boot_deadline = time.time() + 10.0
        while time.time() < boot_deadline:
            if proc.poll() is not None:
                break
            try:
                pages = _http_get_json(f"http://127.0.0.1:{port}/json/list", timeout=0.4)
                for pg in pages:
                    if pg.get("type") == "page" and pg.get("webSocketDebuggerUrl"):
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
        poll_deadline = time.time() + max_wait_sec
        while time.time() < poll_deadline:
            time.sleep(0.65)
            try:
                r = _cdp_ws_call(page_ws, "Runtime.evaluate", {"expression": js, "returnByValue": True}, timeout=5.0)
                val = (r.get("result") or {}).get("value")
                if not val:
                    continue
                obj = json.loads(val)
            except Exception:
                continue

            v_url = ""
            for d_u in obj.get("direct") or []:
                if isinstance(d_u, str) and d_u.startswith("http") and "uuu_265.mp4" not in d_u:
                    v_url = d_u
                    break
            if not v_url:
                for m_item in obj.get("media") or []:
                    cand = str(m_item.get("name") or "")
                    if cand.startswith("http"):
                        v_url = cand
                        break
            if v_url:
                raw_t = str(obj.get("title") or "").strip()
                raw_t = re.sub(r"\s*[-|｜]\s*(?:抖音|Instagram|Facebook)\s*$", "", raw_t, flags=re.IGNORECASE).strip()
                href = str(obj.get("href") or url)
                host_lbl = "抖音" if is_douyin_url(href) else ("Instagram" if is_instagram_url(href) else ("Facebook" if is_facebook_url(href) else "公開網頁"))
                ref_u = "https://www.douyin.com/" if is_douyin_url(href) else ("https://www.instagram.com/" if is_instagram_url(href) else "https://www.facebook.com/")
                best = {
                    "title": raw_t[:80] or f"{host_lbl}_video",
                    "uploader": host_lbl,
                    "duration_sec": int(obj.get("dur") or 0),
                    "video_url": v_url,
                    "referer": ref_u,
                    "user_agent": _DESKTOP_NAV_HEADERS["User-Agent"],
                }
                if best["duration_sec"] > 0:
                    break
        if best is not None:
            _PUBLIC_PROBE_CACHE[cache_key] = (time.time(), dict(best))
        return best
    except Exception:
        return None
    finally:
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        shutil.rmtree(tmp_profile, ignore_errors=True)


def probe_public_social_video(url: str) -> Optional[dict[str, Any]]:
    """依網址自動路由至對應的免登入公開解析器（快速 HTML 頁優先，失敗則走無頭公開頁面擷取）"""
    if is_douyin_url(url):
        return probe_douyin_public_mobile(url) or probe_public_via_headless_cdp(url)
    if is_instagram_url(url):
        return probe_instagram_public_embed(url) or probe_public_via_headless_cdp(url)
    if is_facebook_url(url):
        return probe_facebook_public_video(url) or probe_public_via_headless_cdp(url)
    return None
