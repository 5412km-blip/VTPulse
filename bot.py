"""
bot.py - 負責透過 yt-dlp 下載直播影片、彈幕紀錄與 CC 字幕，
並呼叫 rust_core 進行高熱度時間軸預篩與相鄰熱點合併。
"""

from __future__ import annotations

import argparse
import atexit
import collections
from i18n import t, tr_log
import base64
import concurrent.futures
import contextlib
import hashlib
import html as html_lib
import http.cookiejar
import json
import math
import os
import re
import shutil
import socket
import sqlite3
import stat
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime


def _win_no_window_kwargs() -> dict:
    """Windows 下隱藏 subprocess 黑窗，確保背景運行（pythonw.exe）不閃爍命令列視窗"""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}
from pathlib import Path
from typing import Any, Callable, Iterator, List, Mapping, Optional, Sequence, Tuple

_MAX_M3U8_HTTP_BYTES = 10 * 1024 * 1024
_MAX_HTML_HTTP_BYTES = 4 * 1024 * 1024
_MAX_API_JSON_BYTES = 2 * 1024 * 1024
_MAX_IMAGE_HTTP_BYTES = 50 * 1024 * 1024


def _is_local_only_privacy_enabled() -> bool:
    """檢查是否啟用「🔒 僅本機模式」（VTCLIP_LOCAL_ONLY_PRIVACY=1）。"""
    return os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"


def _assert_network_allowed() -> None:
    """若已啟用「🔒 僅本機模式」，主動阻斷所有外部網路連線與遠端認證入口。"""
    if _is_local_only_privacy_enabled():
        raise RuntimeError(tr_log("已啟用「🔒 僅本機模式」，已封鎖所有外部網路連線。"))


def _read_bounded_response(resp: Any, max_bytes: int, *, label: str = "HTTP 回應") -> bytes:
    """以有限上限讀取 HTTP 回應，超過上限立即中止避免記憶體耗盡。"""
    raw = resp.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise RuntimeError(tr_log(f"{label}超過安全大小上限（{max_bytes} bytes）。"))
    return raw


def _build_tool_subprocess_env(base_env: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """建構外部工具子行程環境變數：剝離 API Key／Token／Secret／Cookie 等機密鍵並固定 UTF-8 編碼。"""
    clean = build_sanitized_browser_env(base_env)
    clean["PYTHONUTF8"] = "1"
    clean["PYTHONIOENCODING"] = "utf-8"
    return clean


def _is_safe_tool_executable(path: Path) -> bool:
    """驗證外部工具執行檔為絕對路徑一般檔案、Windows 限 .exe，且非符號連結或 NTFS 重解析點。"""
    return is_safe_executable_file(path)


def _safe_rmtree_no_reparse(root_dir: Path) -> bool:
    """遞迴刪除暫存資料夾，遇符號連結或 Windows NTFS 接合點一律拒絕遞迴其內容。"""
    p = Path(root_dir)
    if is_symlink_or_reparse_point(p):
        return False
    try:
        if not p.exists():
            return True
        if not p.is_dir():
            return False
    except OSError:
        return False

    ok = True
    try:
        with os.scandir(str(p)) as it:
            entries = list(it)
    except OSError:
        return False

    for entry in entries:
        ep = Path(entry.path)
        if is_symlink_or_reparse_point(ep):
            ok = False
            continue
        try:
            if entry.is_dir(follow_symlinks=False):
                if not _safe_rmtree_no_reparse(ep):
                    ok = False
            else:
                ep.unlink()
        except OSError:
            ok = False
    if ok:
        try:
            p.rmdir()
        except OSError:
            return False
    return ok


def _sanitize_bot_error_text(value: Any, max_len: int = 300) -> str:
    """透過共用脫敏器遮罩錯誤與 stderr 內的本機路徑、金鑰、Token 與 Cookie。"""
    return sanitize_cdp_log_text(value, max_len=max_len)

try:
    import rust_core  # type: ignore[import-not-found]
except Exception:
    rust_core = None  # type: ignore[assignment]

_YTDLP_PCT_RE = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%")
_YTDLP_FRAG_RE = re.compile(r"\(frag(?:ment)?\s+(\d+)\s*/\s*(\d+)\)", re.IGNORECASE)


def _parse_generic_download_progress(line: str) -> Optional[tuple[float, str]]:
    """Parse yt-dlp progress without assuming a known total size."""
    if "[Merger]" in line or "[ExtractAudio]" in line or "[VideoRemuxer]" in line:
        return -1.0, tr_log("正在合併／轉存檔案...")
    if not line.startswith("[download]"):
        return None
    match = _YTDLP_PCT_RE.search(line)
    if match:
        pct = max(0.0, min(100.0, float(match.group(1))))
        return pct, tr_log("下載中")
    frag = _YTDLP_FRAG_RE.search(line)
    if frag and int(frag.group(2)) > 0:
        pct = min(100.0, 100.0 * int(frag.group(1)) / int(frag.group(2)))
        return pct, tr_log("下載中")
    detail = line[len("[download]"):].strip()
    return -1.0, f"{tr_log('下載中')} {detail}".strip()

_MEAN_VOL_RE = re.compile(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB")
_MAX_VOL_RE = re.compile(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB")
_YT_VIDEO_ID_RE = re.compile(
    r"(?:v=|youtu\.be/|/live/|/shorts/|/embed/)([A-Za-z0-9_-]{11})"
)
_BILI_VIDEO_ID_RE = re.compile(
    r"bilibili\.com/(?:video|bangumi/play)/((?:BV[0-9A-Za-z]{10})|(?:av\d+))",
    re.IGNORECASE,
)
_TWITCH_VOD_ID_RE = re.compile(r"twitch\.tv/videos/(\d+)", re.IGNORECASE)
_URL_IN_TEXT_RE = re.compile(
    r"https?://[^\s<>\"'`「」『』【】（）〔〕《》〈〉，。、；：！？\u3000-\u303f\uff00-\uffef\u4e00-\u9fff]+"
)
_BARE_DOMAIN_URL_RE = re.compile(
    r"(?<![\w@/.])(?:www\.|v\.douyin\.com/|youtu\.be/|b23\.tv/|x\.com/|twitter\.com/|"
    r"instagram\.com/|threads\.com/|threads\.net/|tiktok\.com/|twitch\.tv/|"
    r"bilibili\.com/|facebook\.com/|fb\.watch/|weibo\.com/|xhslink\.com/)"
    r"[^\s<>\"'`「」『』【】（）〔〕《》〈〉，。、；：！？\u3000-\u303f\uff00-\uffef\u4e00-\u9fff]+",
    re.IGNORECASE,
)


def _clean_extracted_url(url: str) -> str:
    """移除網址尾端因貼在中文／英文分享文案中而誤帶的標點符號"""
    u = url.strip()
    while u and u[-1] in ".,;:!?>]}'\"":
        u = u[:-1]
    while u.endswith(")") and u.count(")") > u.count("("):
        u = u[:-1]
    return u


def extract_urls_from_text(raw: str) -> List[str]:
    """
    從任意多行文字或社群 App 分享文案（如抖音、小紅書、B站、IG、Threads、X）
    自動擷取不重複的合法網址清單，自動濾掉前後文案、標籤與多餘提示字。
    """
    seen: set[str] = set()
    urls: List[str] = []

    def _add(candidate: str) -> None:
        cleaned = _clean_extracted_url(candidate)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            urls.append(cleaned)

    for line in (raw or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        # 若為明確註解行（純 # 註解或 `# https://...` 註解掉的網址）則跳過
        if re.match(r"^#\s*(?:https?://|$)", stripped, re.IGNORECASE):
            continue
        found = _URL_IN_TEXT_RE.findall(stripped)
        if found:
            for m in found:
                _add(m)
            continue
        if stripped.startswith("#"):
            continue
        bare = _BARE_DOMAIN_URL_RE.findall(stripped)
        for m in bare:
            _add("https://" + m)
    return urls


def extract_first_url(raw: str) -> str:
    """從單行或多行分享文案擷取第一個網址；若無則回傳空字串"""
    urls = extract_urls_from_text(raw)
    return urls[0] if urls else ""


def is_twitch_vod_url(url: str) -> bool:
    return bool(_TWITCH_VOD_ID_RE.search(url.strip()))


class DownloadCancelledError(RuntimeError):
    """使用者中途手動停止下載時拋出的專用例外"""


class DownloadPausedForLiveError(DownloadCancelledError):
    """一般 VOD 下載因禮讓進行中直播側錄而暫停（完整保留 .part / .ytdl 斷點檔待續傳）"""


class LiveRangeBlockedError(ValueError):
    """進行中直播夾帶時間區間下載時，由後端防呆鎖主動攔截拋出"""


class DownloadCancelToken:
    """跨執行緒下載中止控制器：一般下載立即終止，直播即時側錄則優先發送優雅中斷等待容器封檔"""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._cancel_settled = threading.Event()
        self._cancel_settled.set()
        self._lock = threading.Lock()
        self._procs: List[subprocess.Popen] = []
        self._graceful_live: bool = False
        self._paused_for_live: bool = False
        self._user_stopped: bool = False

    def wait_cancel_settled(self, timeout: float = 8.0) -> bool:
        """等待正在進行的優雅取消程序（寫入 'q' / CTRL_BREAK_EVENT 與寫尾）結束，避免工作執行緒搶先關 Pipe。"""
        return self._cancel_settled.wait(timeout=max(0.0, float(timeout)))

    def is_cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def user_stopped(self) -> bool:
        with self._lock:
            return self._user_stopped

    def set_graceful_live(self, enabled: bool) -> None:
        with self._lock:
            self._graceful_live = bool(enabled)

    @property
    def is_graceful_live(self) -> bool:
        with self._lock:
            return self._graceful_live

    @property
    def is_paused_for_live(self) -> bool:
        with self._lock:
            return self._paused_for_live

    def pause_for_live(self) -> None:
        """優雅暫停當前 VOD 下載以禮讓優先直播側錄（保留 .part / .ytdl 斷點檔不刪除）。"""
        with self._lock:
            self._paused_for_live = True
        self.cancel()

    def register_proc(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs.append(proc)
            graceful = self._graceful_live
        if self._event.is_set():
            self._kill_proc(proc, graceful=graceful)

    def unregister_proc(self, proc: subprocess.Popen) -> None:
        with self._lock:
            if proc in self._procs:
                self._procs.remove(proc)

    @staticmethod
    def _list_descendant_pids_win(root_pid: int) -> List[int]:
        """使用 Windows Toolhelp32 API 列出指定 PID 的所有子孫程序 PID（純標準庫、零黑窗）。"""
        if os.name != "nt" or root_pid <= 0:
            return []
        try:
            import ctypes
            from ctypes import wintypes

            TH32CS_SNAPPROCESS = 0x00000002

            class PROCESSENTRY32W(ctypes.Structure):
                _fields_ = [
                    ("dwSize", wintypes.DWORD),
                    ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                    ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wintypes.DWORD),
                    ("szExeFile", wintypes.WCHAR * 260),
                ]

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
            if snap == wintypes.HANDLE(-1).value:
                return []
            children_map: dict[int, List[int]] = {}
            try:
                pe = PROCESSENTRY32W()
                pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
                if k32.Process32FirstW(snap, ctypes.byref(pe)):
                    while True:
                        ppid = int(pe.th32ParentProcessID)
                        pid = int(pe.th32ProcessID)
                        children_map.setdefault(ppid, []).append(pid)
                        if not k32.Process32NextW(snap, ctypes.byref(pe)):
                            break
            finally:
                k32.CloseHandle(snap)

            descendants: List[int] = []
            stack = list(children_map.get(root_pid, []))
            seen = {root_pid}
            while stack:
                cur = stack.pop()
                if cur in seen:
                    continue
                seen.add(cur)
                descendants.append(cur)
                stack.extend(children_map.get(cur, []))
            return descendants
        except Exception:
            return []

    @staticmethod
    def _get_proc_creation_time_win(pid: int) -> Optional[int]:
        """查詢 Windows 程序建立時間（100ns tick），用於等待後驗證 PID 未被系統重用。"""
        if os.name != "nt" or pid <= 0:
            return None
        try:
            import ctypes
            from ctypes import wintypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return None
            try:
                ct = wintypes.FILETIME()
                et = wintypes.FILETIME()
                kt = wintypes.FILETIME()
                ut = wintypes.FILETIME()
                if not k32.GetProcessTimes(
                    handle,
                    ctypes.byref(ct),
                    ctypes.byref(et),
                    ctypes.byref(kt),
                    ctypes.byref(ut),
                ):
                    return None
                return (int(ct.dwHighDateTime) << 32) | int(ct.dwLowDateTime)
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return None

    @classmethod
    def _kill_proc(cls, proc: subprocess.Popen, graceful: bool = False) -> None:
        initial_descendants = cls._list_descendant_pids_win(proc.pid) if os.name == "nt" else []
        initial_ctimes: dict[int, Optional[int]] = (
            {pid: cls._get_proc_creation_time_win(pid) for pid in initial_descendants}
            if os.name == "nt" and initial_descendants
            else {}
        )
        if proc.poll() is not None and not initial_descendants:
            return
        if graceful:
            # 直播即時側錄：優先發送優雅中斷（寫入 'q' 或 CTRL_BREAK_EVENT／SIGINT），最多等待 5 秒讓容器寫完檔尾
            try:
                if proc.stdin is not None:
                    try:
                        proc.stdin.write("q\n")
                        proc.stdin.flush()
                    except Exception:
                        pass
                if os.name == "nt":
                    import signal as _sig
                    ctrl_brk = getattr(_sig, "CTRL_BREAK_EVENT", None)
                    if ctrl_brk is not None and proc.poll() is None:
                        try:
                            proc.send_signal(ctrl_brk)
                        except Exception:
                            pass
                else:
                    import signal as _sig
                    try:
                        proc.send_signal(_sig.SIGINT)
                    except Exception:
                        pass
                if proc.poll() is None:
                    proc.wait(timeout=5.0)
                # 等待子孫程序（如 yt-dlp 產生的 ffmpeg）一併收尾最多 2 秒（使用單調時鐘）
                if os.name == "nt" and initial_descendants:
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline:
                        still_alive = [
                            p for p in cls._list_descendant_pids_win(proc.pid)
                            if p in initial_ctimes
                        ]
                        if not still_alive:
                            break
                        time.sleep(0.15)
            except Exception:
                pass
        # 強制清除仍存活的父程序或已驗證建立時間一致之孤兒子孫程序（避免等待後 PID 重用誤殺）
        try:
            if os.name == "nt":
                pids_to_kill: List[int] = []
                if proc.poll() is None:
                    pids_to_kill.append(proc.pid)
                    pids_to_kill.extend(cls._list_descendant_pids_win(proc.pid))
                for orig_pid, orig_ctime in initial_ctimes.items():
                    if orig_pid in pids_to_kill:
                        continue
                    cur_ctime = cls._get_proc_creation_time_win(orig_pid)
                    if orig_ctime is not None and cur_ctime is not None and cur_ctime == orig_ctime:
                        pids_to_kill.append(orig_pid)
                seen_k: set[int] = set()
                taskkill_exe = get_system_taskkill_exe()
                kill_env = _build_tool_subprocess_env()
                for kpid in pids_to_kill:
                    if kpid in seen_k or kpid <= 0:
                        continue
                    seen_k.add(kpid)
                    if taskkill_exe is not None:
                        subprocess.run(
                            [str(taskkill_exe), "/F", "/T", "/PID", str(kpid)],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            env=kill_env,
                            timeout=5,
                            **_win_no_window_kwargs(),
                        )
                    elif kpid == proc.pid and proc.poll() is None:
                        proc.kill()
            else:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=3)
        except Exception:
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass

    def cancel(self) -> None:
        with self._lock:
            if not self._paused_for_live:
                self._user_stopped = True
            targets = list(self._procs)
            graceful = self._graceful_live
            self._cancel_settled.clear()
        self._event.set()
        try:
            for p in targets:
                self._kill_proc(p, graceful=graceful)
        finally:
            self._cancel_settled.set()


_GUEST_COOKIE_LOCK = threading.Lock()
_ACTIVE_GUEST_COOKIE_FILES: set[Path] = set()


def _cleanup_active_guest_cookies() -> None:
    with _GUEST_COOKIE_LOCK:
        targets = list(_ACTIVE_GUEST_COOKIE_FILES)
        _ACTIVE_GUEST_COOKIE_FILES.clear()
    for p in targets:
        try:
            secure_remove_temp_cookie_file(p, retries=2, base_delay=0.02)
        except Exception:
            pass


atexit.register(_cleanup_active_guest_cookies)


@contextlib.contextmanager
def _temp_guest_cookie_file(cookie_text: str) -> Iterator[Path]:
    """安全建立訪客暫存 Cookie 檔（os.fdopen 獨占寫入＋Windows DACL 收緊＋防重解析點安全刪除）。"""
    fd, raw_g = tempfile.mkstemp(prefix="vtclip_guestck_", suffix=".txt")
    tmp_g = Path(raw_g)
    with _GUEST_COOKIE_LOCK:
        _ACTIVE_GUEST_COOKIE_FILES.add(tmp_g)
    try:
        tighten_cookie_file_acl(tmp_g)
        try:
            fh = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        with fh:
            fh.write(cookie_text)
            fh.flush()
        tighten_cookie_file_acl(tmp_g)
        yield tmp_g
    finally:
        with _GUEST_COOKIE_LOCK:
            _ACTIVE_GUEST_COOKIE_FILES.discard(tmp_g)
        secure_remove_temp_cookie_file(tmp_g)


def _finish_proc_safely(proc: subprocess.Popen, wait_timeout: float = 10.0) -> Optional[int]:
    """安全關閉 stdin／stdout／stderr 並於有限逾時內回收子行程，避免取消或異常中斷後 proc.wait() 永久卡死。"""
    for attr in ("stdin", "stdout", "stderr"):
        stream = getattr(proc, attr, None)
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass
    try:
        return proc.wait(timeout=wait_timeout)
    except subprocess.TimeoutExpired:
        DownloadCancelToken._kill_proc(proc, graceful=False)
        try:
            return proc.wait(timeout=5.0)
        except Exception:
            return proc.poll()


def _run_subprocess_cancellable(
    cmd: List[str],
    *,
    cancel_token: Optional[DownloadCancelToken] = None,
    timeout: Optional[float] = None,
    text: bool = True,
) -> subprocess.CompletedProcess:
    """執行支援 DownloadCancelToken 取消與逾時強制終止的子行程（Windows 一律帶 CREATE_NO_WINDOW）。"""
    if cancel_token is not None and cancel_token.is_cancelled():
        raise DownloadCancelledError("使用者已中途停止下載。")
    popen_kw: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "env": _build_tool_subprocess_env(),
        **_win_no_window_kwargs(),
    }
    if text:
        popen_kw.update({"text": True, "encoding": "utf-8", "errors": "replace"})
    proc = subprocess.Popen(cmd, **popen_kw)
    if cancel_token is not None:
        cancel_token.register_proc(proc)
    try:
        out, err = proc.communicate(timeout=timeout)
        return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
    except subprocess.TimeoutExpired:
        DownloadCancelToken._kill_proc(proc, graceful=False)
        try:
            proc.communicate(timeout=5.0)
        except Exception:
            pass
        raise
    except Exception:
        if proc.poll() is None:
            DownloadCancelToken._kill_proc(proc, graceful=False)
            try:
                proc.wait(timeout=5.0)
            except Exception:
                pass
        raise
    finally:
        if cancel_token is not None:
            cancel_token.unregister_proc(proc)


_LIVE_RANGE_UNSUPPORTED_MSG = (
    "🔒 已攔截：進行中直播的時間軸尚未固定，不支援分段區間下載；"
    "請先用「Alt+M」暫存時間點（關台後再批次下載），或改按「直接下載影片」進行整場側錄。"
)


def _live_popen_kwargs() -> dict[str, Any]:
    """直播即時側錄專用 Popen 參數：隱藏視窗並建立獨立程序群組，以便優雅送出 CTRL_BREAK_EVENT 而不影響主程式。"""
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        return {"creationflags": flags}
    return {}


_NON_LIVE_SOCIAL_POST_RE = re.compile(
    r"https?://(?:www\.|mobile\.)?(?:"
    r"(?:x\.com|twitter\.com)/(?:[^/?#]+/status|i/status)/\d+"
    r"|(?:threads\.net|threads\.com)/"
    r"|instagram\.com/(?:p|reel|reels)/"
    r"|tiktok\.com/[^/?#]+/video/\d+"
    r"|facebook\.com/(?:reel|share/r)/"
    r")",
    re.IGNORECASE,
)


def is_non_live_social_post_url(url: str) -> bool:
    """判斷是否為 X/Twitter 貼文影片、Threads、IG Reel、TikTok 等非直播串流網址（可直接走一般 VOD 快速通道）。"""
    u = str(url or "").strip()
    if not u:
        return False
    return bool(_NON_LIVE_SOCIAL_POST_RE.search(u))


def _detect_is_live_stream(
    url: str,
    cookies_from_browser: Optional[str] = None,
    cookies_path: Optional[str | Path] = None,
) -> bool:
    """快速檢查網址是否為正在進行中的直播（is_live == True），非直播社群貼文直接略過探測，逾時／失敗安全退回 False。"""
    if is_non_live_social_post_url(url):
        return False
    try:
        meta = probe_vod_metadata(
            url=url,
            download_dir=Path(tempfile.gettempdir()),
            cookies_from_browser=cookies_from_browser,
            cookies_path=cookies_path,
            timeout_sec=15,
        )
        return bool(meta.get("is_live"))
    except Exception:
        return False


_LIVE_MIN_VALID_BYTES = 512 * 1024  # 直播側錄須大於 512 KB 並具有效影音串流才視為有效存檔


def _probe_has_valid_media_streams(media_path: Path) -> bool:
    """透過 ffprobe 確認檔案具備至少一條有效視訊或音訊串流。"""
    if not media_path.is_file():
        return False
    try:
        ffprobe_bin = get_ffprobe_bin()
    except Exception:
        return False
    try:
        res = subprocess.run(
            [
                ffprobe_bin,
                "-v", "error",
                "-print_format", "json",
                "-show_streams",
                str(media_path),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_build_tool_subprocess_env(),
            timeout=10,
            **_win_no_window_kwargs(),
        )
        if res.returncode != 0:
            return False
        data = json.loads(res.stdout or "{}")
        streams = data.get("streams") or []
        still_image_codecs = {"png", "mjpeg", "webp", "bmp", "gif", "tiff"}
        for s in streams:
            if not isinstance(s, dict):
                continue
            ctype = str(s.get("codec_type") or "").lower()
            if ctype == "audio":
                return True
            if ctype == "video":
                cname = str(s.get("codec_name") or "").lower()
                disp = s.get("disposition") if isinstance(s.get("disposition"), dict) else {}
                if cname in still_image_codecs or disp.get("attached_pic") or disp.get("still_image"):
                    continue
                return True
        return False
    except FileNotFoundError:
        return False
    except Exception as exc:
        import logging

        logging.getLogger("vtpulse").warning("[警告] ffprobe 探測媒體串流失敗（%s）：%s", media_path.name, exc)
        return False


_VIDEO_MEDIA_EXTS = frozenset({".mp4", ".mkv", ".ts", ".mov", ".webm", ".flv", ".m4v"})


def _is_protected_live_recording_file(path: Path) -> bool:
    """判斷是否為應絕對保護的既有直播側錄檔（嚴禁在下載原片或暫存清理時刪除或覆寫）。"""
    try:
        if path.suffix.lower() not in _VIDEO_MEDIA_EXTS:
            return False
        if "_live_" in path.stem.lower():
            return True
        if path.suffix.lower() in (".mkv", ".ts"):
            return True
        if (path.parent / ".vtpulse_live_stream").is_file():
            return True
    except OSError:
        return False
    return False


def _resolve_non_overwriting_video_target(
    target_dir: Path,
    desired_stem: str,
    suffix: str,
    *,
    suffix_tag: str = "_vod",
) -> Path:
    """
    產生絕不覆蓋既有影片／側錄檔的唯一輸出路徑：
    - 若 target_dir/<desired_stem><suffix> 不存在，直接使用。
    - 若已存在同名檔案，改用 <desired_stem>_vod<suffix> 或遞增序號，嚴禁覆寫既有檔案。
    """
    cand = target_dir / f"{desired_stem}{suffix}"
    if not cand.exists():
        return cand
    tagged = target_dir / f"{desired_stem}{suffix_tag}{suffix}"
    if not tagged.exists():
        return tagged
    idx = 2
    while True:
        numbered = target_dir / f"{desired_stem}{suffix_tag}_{idx}{suffix}"
        if not numbered.exists():
            return numbered
        idx += 1


def _cleanup_invalid_live_part_files(
    candidates: List[Path], extra_files: Optional[List[Path]] = None, *, manual_stop: bool = False
) -> None:
    """僅清理手動停止後、沒有分軌伴隨檔的極小無效暫存。"""
    if not manual_stop:
        return
    paths = set(candidates + (extra_files or []))
    def is_track(name: str) -> bool:
        name = name.lower()
        return bool(re.search(r"\.f\d+\.", name) or ".ytdl" in name or ".part-frag" in name)

    # 先檢查整批及所有所在目錄，避免清掉任何可供復原的分軌。
    try:
        if any(is_track(p.name) for p in paths):
            return
        for parent in {p.parent for p in paths}:
            if any(is_track(sibling.name) for sibling in parent.iterdir()):
                return
    except OSError:
        return
    for p in paths:
        try:
            if (p.name.lower().endswith(".part") and not p.is_symlink() and p.is_file()
                    and p.stat().st_size <= 64 * 1024 and not _probe_has_valid_media_streams(p)):
                p.unlink()
        except OSError:
            pass


def cleanup_verified_mkv_fragments(final_path: Path) -> None:
    """僅清理已驗證合併檔的同名片段與續傳索引。"""
    if final_path.suffix.lower() != ".mkv":
        return
    if re.search(r"\.f\d+$|\.temp$", final_path.stem, re.IGNORECASE):
        return
    try:
        if not final_path.is_file() or final_path.stat().st_size <= _LIVE_MIN_VALID_BYTES:
            return
        if not _probe_has_valid_media_streams(final_path):
            return
        stem = re.escape(final_path.stem)
        pattern = re.compile(r"^" + stem + r"(?:\.f\d+)?\.(?:mkv|m4a|webm|mp4)(?:\.part-Frag\d+\.part|(?:\.part)?\.ytdl)$", re.IGNORECASE)
        for candidate in final_path.parent.iterdir():
            if candidate != final_path and pattern.fullmatch(candidate.name) and candidate.is_file():
                try:
                    candidate.unlink()
                except OSError:
                    pass
    except OSError:
        return


def _finalize_live_recorded_part_file(
    candidates: List[Path],
    log: Optional[Callable[[str], None]] = None,
    min_bytes: int = _LIVE_MIN_VALID_BYTES,
    verify_streams: bool = True,
    *,
    manual_stop: bool = False,
) -> Optional[Path]:
    """
    安全收尾順序：
    1. 先逐一檢查大於 512 KB 且具備有效影音串流的 .mkv / .mkv.part / .ts.part，絕不先刪暫存檔。
    2. 找到有效檔案立即將 .mkv.part / .ts.part 重新命名為正式檔，並清理殘留 .ytdl。
    3. 找不到有效檔案時，僅於手動停止後清理無分軌伴隨檔的極小無效暫存。
    """
    ordered = sorted(
        [p for p in candidates if p.is_file()],
        key=lambda p: p.stat().st_size if p.exists() else 0,
        reverse=True,
    )
    for p in ordered:
        try:
            if p.stat().st_size <= min_bytes:
                continue
        except OSError:
            continue
        if verify_streams and not _probe_has_valid_media_streams(p):
            continue
        name_low = p.name.lower()
        final_path: Optional[Path] = None
        if name_low.endswith(".mkv.part") or name_low.endswith(".ts.part"):
            target = p.with_name(p.name[:-5])
            try:
                final_target = (
                    target
                    if not target.exists()
                    else _resolve_non_overwriting_video_target(
                        target.parent, target.stem, target.suffix, suffix_tag="_live"
                    )
                )
                p.replace(final_target)
                final_path = final_target
                if log:
                    log(tr_log(f"[直播側錄] 已將側錄暫存檔安全封裝為：{final_target.name}"))
            except OSError:
                final_path = p
        elif name_low.endswith(".mp4.part"):
            # YouTube HLS 直播預設寫入 .mp4.part（MPEG-TS／fMP4）；優先無損重封裝為 .mkv 確保時間軸完整可拖曳
            target_mkv = p.with_name(p.name[:-9] + ".mkv")
            remux_target = (
                target_mkv
                if not target_mkv.exists()
                else _resolve_non_overwriting_video_target(
                    p.parent, target_mkv.stem, ".mkv", suffix_tag="_live"
                )
            )
            remux_ok = False
            try:
                ff_bin = get_ffmpeg_bin()
                res = subprocess.run(
                    [ff_bin, "-y", "-hide_banner", "-loglevel", "error", "-i", str(p), "-c", "copy", str(remux_target)],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    env=_build_tool_subprocess_env(),
                    timeout=60,
                    **_win_no_window_kwargs(),
                )
                if res.returncode == 0 and remux_target.is_file() and remux_target.stat().st_size > min_bytes and _probe_has_valid_media_streams(remux_target):
                    remux_ok = True
                    final_path = remux_target
                    try:
                        p.unlink()
                    except OSError:
                        pass
                    if log:
                        log(tr_log(f"[直播側錄] 已將 .mp4.part 串流無損封裝為：{remux_target.name}"))
                elif remux_target.is_file():
                    try:
                        remux_target.unlink()
                    except OSError:
                        pass
            except Exception:
                pass
            if not remux_ok:
                target_mp4 = p.with_name(p.name[:-5])
                try:
                    final_mp4 = (
                        target_mp4
                        if not target_mp4.exists()
                        else _resolve_non_overwriting_video_target(
                            target_mp4.parent, target_mp4.stem, target_mp4.suffix, suffix_tag="_live"
                        )
                    )
                    p.replace(final_mp4)
                    final_path = final_mp4
                    if log:
                        log(tr_log(f"[直播側錄] 已將側錄暫存檔安全轉正為：{final_mp4.name}"))
                except OSError:
                    final_path = p
        elif p.suffix.lower() in (".mkv", ".ts", ".mp4"):
            final_path = p

        if final_path is not None:
            cleanup_verified_mkv_fragments(final_path)
            return final_path

    _cleanup_invalid_live_part_files(ordered, manual_stop=manual_stop)
    return None


_YT_CHANNEL_RE = re.compile(
    r"youtube\.com/(?:@[^/?#]+|channel/UC[A-Za-z0-9_-]+|c/[^/?#]+|user/[^/?#]+)(?:/(?:videos|streams|shorts|playlists|featured)?)?(?:\?.*)?$",
    re.IGNORECASE,
)


def detect_yt_collection_url(url: str) -> str:
    """
    偵測 YouTube 網址是否屬於播放清單或整個頻道：
    - 'channel': 整個頻道網址（@handle / channel/UC... / c/... / user/...）
    - 'playlist_only': 純播放清單網址（/playlist?list=...）
    - 'video_in_playlist': 單支影片但帶有 list= 播放清單參數（排除 Radio/Mix RD...）
    - 'single': 一般單支影片或非 YT 網址
    """
    u = (url or "").strip()
    low = u.lower()
    if "youtube.com" not in low and "youtu.be" not in low:
        return "single"
    if _YT_CHANNEL_RE.search(u):
        return "channel"
    parsed = urllib.parse.urlsplit(u)
    qs = urllib.parse.parse_qs(parsed.query)
    list_ids = qs.get("list") or []
    list_id = list_ids[0].strip() if list_ids else ""
    if parsed.path.rstrip("/").lower() == "/playlist" and list_id:
        return "playlist_only"
    if list_id and not list_id.upper().startswith("RD"):
        return "video_in_playlist"
    return "single"


def strip_yt_playlist_param(url: str) -> str:
    """移除 YouTube 網址中的 list= 與 index= 參數，轉為純單支影片網址"""
    parsed = urllib.parse.urlsplit(url.strip())
    qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    for k in ("list", "index", "start_radio"):
        qs.pop(k, None)
    new_query = urllib.parse.urlencode(qs, doseq=True)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_query, parsed.fragment))


def parse_time_to_sec(text: str) -> Optional[int]:
    """
    將使用者輸入的時間字串解析為整數秒數（空字串回傳 None）：
    - 支援精簡純數字自動左補零為 HHMMSS：
      * 1~2 碼：秒數（例：30 → 000030 = 30 秒）
      * 3~6 碼：左補 0 成 6 碼 HHMMSS（例：0100 → 000100 = 1 分 0 秒；1230 → 001230 = 12 分 30 秒；10230 → 010230）
    - 支援冒號格式：HH:MM:SS（例 01:30:00）或 MM:SS（例 45:30）。
    """
    s = (text or "").strip().replace("：", ":")
    if not s:
        return None
    if s.isdigit():
        if len(s) > 6:
            raise ValueError(tr_log(f"時間數字過長：「{text}」，最多 6 碼（HHMMSS，例 013000）。"))
        if len(s) <= 2:
            return int(s)
        padded = s.zfill(6)
        hh = int(padded[0:2])
        mm = int(padded[2:4])
        ss = int(padded[4:6])
        return hh * 3600 + mm * 60 + ss
    parts = s.split(":")
    if len(parts) not in (2, 3) or not all(p.strip().isdigit() for p in parts):
        raise ValueError(tr_log(f"時間格式錯誤：「{text}」，請輸入 30、0100、01:30 或 01:30:00。"))
    nums = [int(p.strip()) for p in parts]
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    return nums[0] * 3600 + nums[1] * 60 + nums[2]


def parse_multi_time_ranges(
    start_text: str,
    end_text: str = "",
) -> List[tuple[Optional[int], Optional[int]]]:
    """
    解析單段或複數時間軸下載範圍：
    - 若開始留空、結束有值：自動視為 000000 到結束時間，回傳 [(0, end_sec)]
    - 若 start_text 含逗號／頓號／分號或 `-`/`~`（例：`-0100, 0200-0330`）：一次解析為複數 [(s, e), ...]
    - 皆留空回傳 []（代表完整下載）
    """
    raw_s = (start_text or "").strip()
    raw_e = (end_text or "").strip()
    if not raw_s and not raw_e:
        return []

    # 支援在開始欄直接輸入多段簡寫，例如 "30-0100, 0200-0330" 或 "-0100、0200~0330"
    if any(ch in raw_s for ch in (",", "，", "、", ";", "；", "-", "~", "～")):
        chunks = [c.strip() for c in re.split(r"[,，、;；]+", raw_s) if c.strip()]
        ranges: List[tuple[Optional[int], Optional[int]]] = []
        for ch in chunks:
            m = re.split(r"[-~～]", ch, maxsplit=1)
            if len(m) != 2:
                raise ValueError(tr_log(f"多段時間格式錯誤：「{ch}」，請使用「開始-結束」（例：30-0100, 0200-0330）。"))
            s_val = parse_time_to_sec(m[0])
            e_val = parse_time_to_sec(m[1])
            if s_val is None and e_val is None:
                continue
            if s_val is None and e_val is not None:
                s_val = 0
            if s_val is not None and e_val is not None and e_val <= s_val:
                raise ValueError(tr_log(f"分段「{ch}」的結束時間必須大於開始時間。"))
            ranges.append((s_val, e_val))
        return ranges

    s_sec = parse_time_to_sec(raw_s)
    e_sec = parse_time_to_sec(raw_e)
    if s_sec is None and e_sec is not None:
        s_sec = 0
    if s_sec is not None and e_sec is not None and e_sec <= s_sec:
        raise ValueError(tr_log("結束時間必須大於開始時間。"))
    return [(s_sec, e_sec)]


def build_download_section_arg(start_sec: Optional[int], end_sec: Optional[int]) -> Optional[str]:
    """組合 yt-dlp --download-sections 參數（如 '*3600-10800'、'*3600-inf'、'*0-7200'）"""
    if start_sec is None and end_sec is None:
        return None
    s = max(0, int(start_sec)) if start_sec is not None else 0
    if end_sec is not None:
        e = int(end_sec)
        if e <= s:
            raise ValueError(tr_log(f"結束時間 ({format_seconds(e)}) 必須大於開始時間 ({format_seconds(s)})。"))
        return f"*{s}-{e}"
    return f"*{s}-inf"


def format_bytes_human(num_bytes: int) -> str:
    """將位元組數轉為易讀的 GB / MB 字串"""
    n = max(0, int(num_bytes))
    if n >= 1024 ** 3:
        return f"{n / (1024 ** 3):.2f} GB"
    return f"{n / (1024 ** 2):.0f} MB"


def check_disk_space(
    target_path: str | Path,
    required_bytes: int,
    safety_margin_bytes: int = 200 * 1024 * 1024,
) -> tuple[bool, int, int]:
    """
    檢查目標路徑所在磁碟的可用空間是否足夠存放所需大小＋安全緩衝。
    回傳：(是否足夠, 目前剩餘 bytes, 預估需要 bytes)
    """
    p = Path(target_path).resolve()
    probe = p if p.exists() else p.parent
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    usage = shutil.disk_usage(str(probe))
    needed = max(0, int(required_bytes)) + max(0, int(safety_margin_bytes))
    return usage.free >= needed, int(usage.free), needed


def estimate_vod_download_bytes(
    duration_sec: int = 0,
    filesize_bytes: int = 0,
    video_only: bool = False,
) -> int:
    """估算下載直播素材所需磁碟空間（含 yt-dlp 影音合併暫存餘裕）"""
    if filesize_bytes > 0:
        # 影音合併過程短暫需要約 1.25 倍空間
        base = int(filesize_bytes * 1.25)
    elif duration_sec > 0:
        # 1080p60 直播約 0.85 MB/s (~3 GB/小時)
        base = int(duration_sec * 850_000)
    else:
        base = 2 * (1024 ** 3)  # 無法取得片長時保底抓 2 GB
    chat_extra = 0 if video_only else (50 * 1024 * 1024)
    return max(300 * 1024 * 1024, base + chat_extra)


def extract_video_id(url: str) -> Optional[str]:
    """從 YouTube / Bilibili / Twitch VOD 網址擷取唯一影片 ID，若非已知格式則回傳 None"""
    u = url.strip()
    m_yt = _YT_VIDEO_ID_RE.search(u)
    if m_yt:
        return m_yt.group(1)
    m_bili = _BILI_VIDEO_ID_RE.search(u)
    if m_bili:
        return m_bili.group(1)
    m_tw = _TWITCH_VOD_ID_RE.search(u)
    if m_tw:
        return m_tw.group(1)
    return None


def _normalize_vid_for_match(vid: str) -> str:
    """正規化影片 ID 以便跨平台比對（例如 Twitch 的 v123456 與 123456）"""
    v = vid.strip()
    if len(v) > 1 and v[0] in ("v", "V") and v[1:].isdigit():
        return v[1:]
    return v


def find_existing_downloaded_vod(download_dir: str | Path, url: str) -> Optional[dict[str, Any]]:
    """
    下載前檢查 downloads/ 是否已經下載過同一支網址（比對 .info.json 的 video_id 或 webpage_url）。
    若已存在有效 .mp4，回傳與 download_vod_assets 相同結構的素材字典，免去重複下載。
    """
    base = Path(download_dir)
    if not base.is_dir():
        return None
    target_vid = extract_video_id(url)
    norm_target_vid = _normalize_vid_for_match(target_vid) if target_vid else ""
    clean_url = url.strip().rstrip("/")

    for sub in sorted(base.iterdir()):
        if not sub.is_dir():
            continue
        info_files = list(sub.glob("*.info.json"))
        if not info_files:
            continue
        info_file = info_files[0]
        try:
            data = json.loads(info_file.read_text(encoding="utf-8", errors="ignore"))
            if not isinstance(data, dict):
                continue
        except Exception:
            continue

        existing_vid = str(data.get("id", "")).strip()
        existing_url = str(data.get("webpage_url", "")).strip().rstrip("/")
        matched = False
        if norm_target_vid and existing_vid and _normalize_vid_for_match(existing_vid) == norm_target_vid:
            matched = True
        elif clean_url and existing_url and clean_url == existing_url:
            matched = True
        if not matched:
            continue

        def _nonempty_file(p: Optional[Path]) -> bool:
            try:
                return bool(p and p.is_file() and p.stat().st_size > 0)
            except OSError:
                return False

        video_file = next((p for p in sub.glob("*.mp4") if _nonempty_file(p)), None)
        chat_candidates = (
            list(sub.glob("*.live_chat.json"))
            + list(sub.glob("*.twitch_chat.jsonl"))
            + list(sub.glob("*.danmaku.xml"))
            + list(sub.glob("*.xml"))
        )
        chat_file = next((p for p in chat_candidates if _nonempty_file(p)), None)
        has_video = _nonempty_file(video_file)
        has_chat = _nonempty_file(chat_file)
        if not has_video and not has_chat:
            continue

        sub_candidates = list(sub.glob("*.vtt")) + list(sub.glob("*.srt"))
        sub_file = sub_candidates[0] if sub_candidates else None
        vod_title = str(data.get("title", "")).strip() or sub.name
        mmdd = extract_mmdd_from_info(data)
        return {
            "video": video_file if has_video else None,
            "chat": chat_file if has_chat else None,
            "subtitle": sub_file,
            "info_json": info_file,
            "title": vod_title,
            "upload_mmdd": mmdd,
            "video_id": existing_vid or (target_vid or ""),
            "folder_name": sub.name,
            "folder_path": sub,
            "missing_video": not has_video,
            "missing_chat": not has_chat,
        }
    return None


def _sanitize_http_header_value(value: Any, max_len: int = 512) -> str:
    """縱深防禦：移除 \\r、\\n、\\0 與所有控制字元後再傳給 yt-dlp 或 HTTP 標頭（橋接層已清洗，此處實作第二層）。"""
    raw = str(value or "")
    cleaned = "".join(ch for ch in raw if ord(ch) >= 32 and ord(ch) != 127)
    return cleaned.strip()[:max_len].strip()


def _build_ytdlp_custom_header_args(referer: str = "", user_agent: str = "") -> List[str]:
    """組出安全的 --referer=<值> / --user-agent=<值> 參數（單一 argv，避免值被當作選項解讀）。"""
    args: List[str] = []
    safe_ref = _sanitize_http_header_value(referer, 2048)
    safe_ua = _sanitize_http_header_value(user_agent, 512)
    if safe_ref and safe_ref.lower().startswith(("http://", "https://")):
        args.append(f"--referer={safe_ref}")
    if safe_ua:
        args.append(f"--user-agent={safe_ua}")
    return args


def _url_head_ok(url: str, timeout: float = 6.0) -> bool:
    """快速發送 HEAD 探測指定分段 URL 是否仍存在於 CDN（200 OK）"""
    if _is_local_only_privacy_enabled():
        return False
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "Mozilla/5.0"})
    try:
        from local_bridge import open_public_url as _open_public_url

        with _open_public_url(req, timeout=timeout) as resp:
            return 200 <= getattr(resp, "status", 200) < 300
    except Exception:
        return False


def rewrite_twitch_m3u8_unmuted(
    m3u8_text: str,
    base_url: str,
    probe_fn: Optional[Callable[[str], bool]] = None,
) -> tuple[str, int, int]:
    """
    比照 TwitchLink 解除靜音原理，解析 Twitch VOD 的 .m3u8 清單：
    將 -muted.ts 分段探測並替換回 -unmuted.ts（或無 -muted 的原始 .ts），
    並補齊絕對網址供 FFmpeg 直接無損合併下載。
    回傳：(改寫後的 m3u8 內容, 原靜音分段數, 成功解除靜音的分段數)
    """
    checker = probe_fn or _url_head_ok
    lines = m3u8_text.splitlines()
    muted_indices: List[int] = []
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "-muted." in stripped:
            muted_indices.append(idx)

    if not muted_indices:
        return m3u8_text, 0, 0

    # 先探測第一個靜音分段，確認 CDN 上使用哪種未靜音命名（-unmuted.ts 或移除 -muted）
    sample_raw = lines[muted_indices[0]].strip()
    sample_abs = urllib.parse.urljoin(base_url, sample_raw)
    cand_unmuted = sample_abs.replace("-muted.", "-unmuted.")
    cand_plain = sample_abs.replace("-muted.", ".")

    replacement_mode: Optional[str] = None
    if checker(cand_unmuted):
        replacement_mode = "-unmuted."
    elif checker(cand_plain):
        replacement_mode = "."

    if replacement_mode is None:
        return m3u8_text, len(muted_indices), 0

    out_lines: List[str] = []
    unmuted_ok = 0
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            out_lines.append(line)
            continue
        abs_url = urllib.parse.urljoin(base_url, stripped)
        if "-muted." in abs_url:
            out_lines.append(abs_url.replace("-muted.", replacement_mode))
            unmuted_ok += 1
        else:
            out_lines.append(abs_url)

    return "\n".join(out_lines) + "\n", len(muted_indices), unmuted_ok


def try_download_twitch_unmuted(
    url: str,
    output_mp4: Path,
    cookies_from_browser: Optional[str] = None,
    cookies_path: Optional[str | Path] = None,
    start_sec: Optional[int] = None,
    end_sec: Optional[int] = None,
    cancel_token: Optional[DownloadCancelToken] = None,
    log: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
) -> bool:
    """
    針對 Twitch VOD 嘗試抓取未靜音原始分段（比照 TwitchLink Unmute 機制）：
    1. 透過 yt-dlp -g 取得最高畫質 m3u8 清單網址
    2. 檢查是否含 -muted.ts，並探測 CDN 是否仍保留 -unmuted.ts / 原始 .ts
    3. 若存在未靜音分段，透過 FFmpeg 直接無損合併為 output_mp4 並回傳 True；
       否則回傳 False，交回一般 yt-dlp 流程下載。
    """
    _assert_network_allowed()
    yt_dlp_bin = _get_yt_dlp_bin()
    with resolve_browser_auth(cookies_from_browser, cookies_path, log=log) as (eff_browser, eff_ck_path):
        cmd = [yt_dlp_bin, *_get_js_runtime_args(), "-g", "-f", "best"]
        if eff_browser:
            cmd.extend(["--cookies-from-browser", eff_browser])
        elif eff_ck_path and eff_ck_path.is_file():
            cmd.extend(["--cookies", str(eff_ck_path)])
        cmd.extend(["--", url])

        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=_build_tool_subprocess_env(),
                timeout=30,
                **_win_no_window_kwargs(),
            )
            if proc.returncode != 0:
                return False
            m3u8_url = next((ln.strip() for ln in proc.stdout.splitlines() if ln.strip().startswith("http")), "")
            if not m3u8_url or ".m3u8" not in m3u8_url.lower():
                return False

            from local_bridge import _is_valid_bridge_url_resolved, open_public_url as _open_public_url

            if not _is_valid_bridge_url_resolved(m3u8_url):
                return False
            req = urllib.request.Request(m3u8_url, headers={"User-Agent": "Mozilla/5.0"})
            with _open_public_url(req, timeout=15) as resp:
                m3u8_text = _read_bounded_response(resp, _MAX_M3U8_HTTP_BYTES, label="Twitch m3u8 清單").decode(
                    "utf-8", errors="replace"
                )
        except Exception:
            return False

    rewritten, muted_cnt, unmuted_cnt = rewrite_twitch_m3u8_unmuted(m3u8_text, m3u8_url)
    if muted_cnt == 0:
        if log:
            log(tr_log("[Twitch Unmute] 此 VOD 無版權靜音段落，使用一般高速下載。"))
        return False
    if unmuted_cnt == 0:
        if log:
            log(tr_log(f"[Twitch Unmute] 偵測到 {muted_cnt} 個靜音分段，但 Twitch CDN 已清除未靜音原始檔，改為一般模式下載。"))
        return False

    if log:
        log(tr_log(f"[Twitch Unmute] 成功偵測到未靜音原始分段！正在透過 FFmpeg 還原 {unmuted_cnt}/{muted_cnt} 個靜音段落..."))
    if progress_cb:
        progress_cb(10.0, tr_log(f"正在下載 Twitch 未靜音原始檔（還原 {unmuted_cnt} 段）..."))

    tmp_m3u8 = output_mp4.with_suffix(".unmuted.m3u8")
    try:
        tmp_m3u8.write_text(rewritten, encoding="utf-8")
        ff_cmd = [
            get_ffmpeg_bin(), "-y",
            "-hide_banner",
            "-loglevel", "warning",
            "-protocol_whitelist", "file,http,https,tcp,tls,crypto",
        ]
        if start_sec is not None and start_sec > 0:
            ff_cmd.extend(["-ss", str(int(start_sec))])
        ff_cmd.extend(["-i", str(tmp_m3u8)])
        if end_sec is not None:
            dur = max(1, int(end_sec) - max(0, int(start_sec or 0)))
            ff_cmd.extend(["-t", str(dur)])
        ff_cmd.extend([
            "-c", "copy",
            "-bsf:a", "aac_adtstoasc",
            str(output_mp4),
        ])
        try:
            ff_proc = _run_subprocess_cancellable(
                ff_cmd,
                cancel_token=cancel_token,
                timeout=7200.0,
            )
        except subprocess.TimeoutExpired:
            if log:
                log(tr_log("[Twitch Unmute] FFmpeg 合併未靜音清單逾時，自動退回一般 yt-dlp 下載。"))
            return False
        if cancel_token is not None and cancel_token.is_cancelled():
            raise DownloadCancelledError("使用者已中途停止下載。")
        if ff_proc.returncode == 0 and output_mp4.is_file() and output_mp4.stat().st_size > 0:
            if log:
                log(tr_log(f"[Twitch Unmute] 未靜音原始影片下載完成：{output_mp4.name}"))
            if progress_cb:
                progress_cb(95.0, tr_log("Twitch 未靜音原始檔下載完成！"))
            return True
        if log:
            log(tr_log("[Twitch Unmute] FFmpeg 合併未靜音清單失敗，自動退回一般 yt-dlp 下載。"))
        return False
    finally:
        if tmp_m3u8.is_file():
            try:
                tmp_m3u8.unlink()
            except Exception:
                pass


def download_twitch_chat(
    url: str,
    output_path: Path,
    log: Optional[Callable[[str], None]] = None,
) -> Optional[Path]:
    """透過 chat-downloader 下載 Twitch VOD 聊天室並存為統一 JSONL 格式供 Rust 解析"""
    _assert_network_allowed()
    try:
        from chat_downloader import ChatDownloader
    except ImportError:
        if log:
            log(tr_log("[Twitch 聊天室] 未安裝 chat-downloader，將改由音軌突波自動備援。"))
        return None

    if log:
        log(tr_log("[Twitch 聊天室] 正在透過 chat-downloader 下載 VOD 聊天室紀錄..."))
    try:
        chat = ChatDownloader().get_chat(url)
        written = 0
        with output_path.open("w", encoding="utf-8") as fh:
            for item in chat:
                sec = item.get("time_in_seconds")
                if sec is None or sec < 0:
                    continue
                msg = str(item.get("message", "") or "").strip()
                if not msg:
                    continue
                author = ""
                if isinstance(item.get("author"), dict):
                    author = str(item["author"].get("name", "") or "")
                emotes = item.get("emotes")
                emote_cnt = len(emotes) if isinstance(emotes, list) else 0
                record = {
                    "offset_sec": round(float(sec), 2),
                    "author": author,
                    "message": msg,
                    "emote_count": emote_cnt,
                }
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                written += 1
        if written > 0:
            if log:
                log(tr_log(f"[Twitch 聊天室] 下載完成，共 {written} 則留言（{output_path.name}）。"))
            return output_path
        if output_path.is_file():
            output_path.unlink()
        return None
    except Exception as exc:
        if log:
            safe_exc = _sanitize_bot_error_text(exc, max_len=240)
            log(tr_log(f"[Twitch 聊天室] 無法取得聊天室紀錄（{safe_exc}），將自動改由音軌突波備援。"))
        if output_path.is_file():
            try:
                output_path.unlink()
            except Exception:
                pass
        return None


_WIN_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})


def sanitize_download_title(title: str, max_len: int = 70) -> str:
    """清理直播標題作為跨平台／Windows 安全資料夾與檔名（防路徑穿越、工具旗標前綴與 Windows 保留裝置名稱）"""
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t\x00]+', "_", str(title or ""))
    # 消除任何殘留的雙點路徑穿越序列
    cleaned = re.sub(r"\.{2,}", "_", cleaned)
    # 去除首尾空白、句點，並避免開頭為連字號 '-' 被外部工具解析為命令列旗標
    cleaned = cleaned.strip(" .").lstrip("- ").strip(" .")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" .")
    if cleaned:
        stem, dot, rest = cleaned.partition(".")
        if stem.upper() in _WIN_RESERVED_NAMES:
            cleaned = f"{stem}_{dot}{rest}" if dot else f"{stem}_"
    return cleaned


@dataclass
class HotspotCluster:
    """合併相鄰高熱度區間後的單一熱點群組"""
    peak_sec: int          # 該群組彈幕最密集的秒數
    peak_count: int        # 該峰值區間的加權熱度分數
    start_sec: int         # 群組起始秒數
    end_sec: int           # 群組結束秒數
    total_count: int       # 群組內累計加權分數
    sample_chats: List[str] = field(default_factory=list)  # 當下代表性彈幕抽樣
    audio_peak_db: Optional[float] = None                  # 該處最大音量 (dB)
    audio_mean_db: Optional[float] = None                  # 該處平均音量 (dB)
    heatmap_score: Optional[float] = None                  # YouTube 最多人重播熱力值 (0.0~1.0)


def extract_mmdd_from_info(info_data: dict[str, Any]) -> str:
    """從 yt-dlp .info.json 擷取直播月份與日期（MMDD），若無則回傳今天日期"""
    for ts_key in ("release_timestamp", "timestamp"):
        ts_val = info_data.get(ts_key)
        if isinstance(ts_val, (int, float)) and ts_val > 0:
            try:
                return datetime.fromtimestamp(ts_val).strftime("%m%d")
            except (OSError, OverflowError, ValueError):
                pass
    upload_date = str(info_data.get("upload_date", "")).strip()
    if len(upload_date) == 8 and upload_date.isdigit():
        return upload_date[4:8]
    return datetime.now().strftime("%m%d")


def _read_dir_video_id(folder: Path) -> Optional[str]:
    """讀取既有下載資料夾內 .info.json 紀錄的影片 ID，用於比對是否為不同網址"""
    if not folder.is_dir():
        return None
    for info_f in folder.glob("*.info.json"):
        try:
            data = json.loads(info_f.read_text(encoding="utf-8", errors="ignore"))
            vid = str(data.get("id", "")).strip()
            if vid:
                return vid
            web_url = str(data.get("webpage_url", "")).strip()
            if web_url:
                extracted = extract_video_id(web_url)
                if extracted:
                    return extracted
        except Exception:
            continue
    return None


def _vod_audio_fallback_path(
    folder: Path,
    folder_name: str,
    start_sec: Optional[int] = None,
    end_sec: Optional[int] = None,
) -> Path:
    """回傳依通用下載器 60 字元規則產生的同場備援音訊路徑。"""
    safe_name = sanitize_download_title(str(folder_name or "").strip())
    base_stem = sanitize_download_title(f"{safe_name}_audio")[:60]
    if start_sec is not None or end_sec is not None:
        range_prefix = format_range_prefix(start_sec, end_sec)
        audio_stem = sanitize_download_title(f"{range_prefix}{base_stem[:52]}")[:60]
    else:
        audio_stem = base_stem
    return folder / f"{audio_stem}.mp3"


def _vod_audio_fallback_paths(
    folder: Path,
    folder_name: str,
    start_sec: Optional[int] = None,
    end_sec: Optional[int] = None,
) -> List[Path]:
    """列出同場備援音訊及下載器自動加上的數字重名檔。"""
    expected = _vod_audio_fallback_path(folder, folder_name, start_sec, end_sec)
    if not folder.is_dir():
        return []
    if start_sec is not None or end_sec is not None:
        return sorted(
            path for path in folder.iterdir()
            if path.is_file()
            and path.suffix.lower() == ".mp3"
            and (path.stem == expected.stem or re.fullmatch(rf"{re.escape(expected.stem)}_\d+", path.stem))
        )
    safe_name = sanitize_download_title(str(folder_name or "").strip())
    base_stem = sanitize_download_title(f"{safe_name}_audio")[:60]
    range_prefix_pattern = re.compile(r"^\(\d{4,6}-(?:\d{4,6}|END)\)")

    def _is_ranged_fallback(stem: str) -> bool:
        match = range_prefix_pattern.match(stem)
        if not match:
            return False
        expected_stem = sanitize_download_title(f"{match.group(0)}{base_stem[:52]}")[:60]
        return stem == expected_stem or re.fullmatch(rf"{re.escape(expected_stem)}_\d+", stem) is not None
    return sorted(
        path for path in folder.iterdir()
        if path.is_file()
        and path.suffix.lower() == ".mp3"
        and (
            path.stem == base_stem
            or re.fullmatch(rf"{re.escape(base_stem)}_\d+", path.stem)
            or _is_ranged_fallback(path.stem)
        )
    )


def find_vod_audio_fallback(
    folder: str | Path,
    folder_name: str,
    start_sec: Optional[int] = None,
    end_sec: Optional[int] = None,
) -> Optional[Path]:
    """找出同場已完成且非空的備援音訊，避免免載模式重複下載。"""
    for path in _vod_audio_fallback_paths(Path(folder), folder_name, start_sec, end_sec):
        try:
            if path.stat().st_size > 0:
                return path
        except OSError:
            continue
    return None


def resolve_unique_vod_name(
    parent_dir: Path,
    base_name: str,
    cur_vid: str,
    mmdd: str,
    max_len: int = 70,
) -> str:
    """
    若 parent_dir/base_name 已存在且屬於不同網址（不同 video_id），
    自動在名稱前面加上月份與日期（MMDD_）；若同日仍同名則附加序號防撞。
    """
    def _has_audio_fallback(folder: Path) -> bool:
        return bool(_vod_audio_fallback_paths(folder, folder.name))

    # 舊版最多將檔名截成 60 字元；若找到唯一相符的音訊資料夾，沿用它以便完整原片下載後清理備援音訊。
    truncated_matches = [
        d for d in (parent_dir.iterdir() if parent_dir.is_dir() else [])
        if d.is_dir()
        and len(d.name) >= 55
        and base_name.startswith(d.name)
        and not _read_dir_video_id(d)
        and _has_audio_fallback(d)
    ]
    if len(truncated_matches) == 1:
        return truncated_matches[0].name

    cand = parent_dir / base_name
    if not cand.exists():
        return base_name
    existing_vid = _read_dir_video_id(cand)
    if cur_vid and existing_vid == cur_vid:
        return base_name
    if not existing_vid and _has_audio_fallback(cand):
        return base_name

    # 不同網址但同名 -> 前面加上 MMDD_
    prefix_date = f"{mmdd}_"
    trimmed_base = base_name[: max(1, max_len - len(prefix_date))].rstrip(" .")
    dated_name = f"{prefix_date}{trimmed_base}"
    dated_dir = parent_dir / dated_name
    if (
        not dated_dir.exists()
        or (cur_vid and _read_dir_video_id(dated_dir) == cur_vid)
        or (not _read_dir_video_id(dated_dir) and _has_audio_fallback(dated_dir))
    ):
        return dated_name

    for seq in range(2, 100):
        seq_name = f"{dated_name}_{seq}"
        seq_dir = parent_dir / seq_name
        if not seq_dir.exists() or (cur_vid and _read_dir_video_id(seq_dir) == cur_vid):
            return seq_name
    return f"{dated_name}_{cur_vid[:6]}" if cur_vid else dated_name


def format_seconds(sec: int) -> str:
    """將秒數格式化為 HH:MM:SS"""
    sec = max(0, int(sec))
    mins, s = divmod(sec, 60)
    hrs, m = divmod(mins, 60)
    return f"{hrs:02d}:{m:02d}:{s:02d}"


_AUTH_REQUIRED_MARKERS = (
    "join this channel to get access",
    "members-only",
    "available to this channel's members",
    "private video",
    "sign in to confirm",
    "requires payment",
)
_BROWSER_NOT_FOUND_MARKERS = (
    "could not find",
)
_BROWSER_LOCK_MARKERS = (
    "could not copy",
    "failed to decrypt",
    "dpapi",
    "permission denied",
)


def _iter_safe_path_dirs(*, deprioritize_dir_norm: str = "") -> Iterator[Path]:
    """迭代 PATH 中的安全絕對目錄：排除空值、`.`、相對路徑、符號連結／重解析點與目前工作目錄（CWD）。"""
    path_env = str(os.environ.get("PATH") or "")
    if not path_env:
        return
    try:
        cwd_norm = os.path.normcase(str(Path.cwd().resolve()))
    except OSError:
        cwd_norm = ""

    for raw_entry in path_env.split(os.pathsep):
        entry = raw_entry.strip().strip('"')
        if not entry or entry in (".", "./", ".\\"):
            continue
        entry_path = Path(entry)
        if not entry_path.is_absolute():
            continue
        if is_symlink_or_reparse_point(entry_path):
            continue
        try:
            entry_norm = os.path.normcase(str(entry_path.resolve()))
        except OSError:
            continue
        if cwd_norm and entry_norm == cwd_norm:
            continue
        if deprioritize_dir_norm and entry_norm == deprioritize_dir_norm:
            continue
        yield entry_path


def _resolve_tool_bin(
    name: str,
    env_var: str,
    extra_candidates: List[Path],
    *,
    deprioritize_venv: bool = False,
) -> str:
    """跨電腦自動尋找外部工具執行檔（環境變數 → 專案目錄 → 安全系統 PATH（可延後 .venv） → 常見安裝路徑 → venv 備援）"""
    env_val = os.environ.get(env_var, "").strip()
    if env_val:
        p_env = Path(env_val)
        if _is_safe_tool_executable(p_env):
            return str(p_env)

    exe_name = f"{name}.exe" if os.name == "nt" else name
    app_dir = Path(__file__).resolve().parent
    local_cands: List[Path] = [
        app_dir / exe_name,
        app_dir / "bin" / exe_name,
        app_dir / "tools" / exe_name,
        app_dir / name / exe_name,
        app_dir / name / "bin" / exe_name,
    ]
    for p in local_cands:
        if _is_safe_tool_executable(p):
            return str(p)

    venv_dir = Path(sys.executable).resolve().parent
    venv_dir_norm = os.path.normcase(str(venv_dir))
    for entry_path in _iter_safe_path_dirs(deprioritize_dir_norm=venv_dir_norm if deprioritize_venv else ""):
        cand = entry_path / exe_name
        if _is_safe_tool_executable(cand):
            return str(cand)

    for p in extra_candidates:
        if _is_safe_tool_executable(p):
            return str(p)

    venv_cand = venv_dir / exe_name
    if _is_safe_tool_executable(venv_cand):
        return str(venv_cand)
    return name


def _nonempty_abs_env_path(var_name: str) -> Optional[Path]:
    raw = str(os.environ.get(var_name) or "").strip()
    if not raw:
        return None
    p = Path(raw)
    return p if p.is_absolute() else None


def _get_yt_dlp_bin() -> str:
    local_appdata = _nonempty_abs_env_path("LOCALAPPDATA")
    extras: List[Path] = []
    if local_appdata is not None:
        extras.append(local_appdata / "Microsoft" / "WinGet" / "Links" / "yt-dlp.exe")
    extras.extend([
        Path(r"C:\yt-dlp\yt-dlp.exe"),
        Path(r"C:\Program Files\yt-dlp\yt-dlp.exe"),
    ])
    return _resolve_tool_bin("yt-dlp", "VTCLIP_YTDLP_BIN", extras, deprioritize_venv=True)


def get_ffmpeg_bin() -> str:
    local_appdata = _nonempty_abs_env_path("LOCALAPPDATA")
    extras: List[Path] = []
    if local_appdata is not None:
        extras.append(local_appdata / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe")
    extras.extend([
        Path(r"C:\Program Files\ffmpeg\bin\ffmpeg.exe"),
        Path(r"C:\ffmpeg\bin\ffmpeg.exe"),
    ])
    return _resolve_tool_bin("ffmpeg", "VTCLIP_FFMPEG_BIN", extras)


def get_ffprobe_bin() -> str:
    local_appdata = _nonempty_abs_env_path("LOCALAPPDATA")
    extras: List[Path] = []
    if local_appdata is not None:
        extras.append(local_appdata / "Microsoft" / "WinGet" / "Links" / "ffprobe.exe")
    extras.extend([
        Path(r"C:\Program Files\ffmpeg\bin\ffprobe.exe"),
        Path(r"C:\ffmpeg\bin\ffprobe.exe"),
    ])
    return _resolve_tool_bin("ffprobe", "VTCLIP_FFPROBE_BIN", extras)


_STREAMLINK_VER_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")


def find_streamlink_executable(project_root: Optional[Path] = None) -> Optional[str]:
    """
    尋找隔離版或系統版 Streamlink 執行檔（套用絕對路徑／Windows .exe／防重解析點／排除 CWD 與相對 PATH 檢核）：
    1. 環境變數 VTCLIP_STREAMLINK_BIN
    2. 專案隔離目錄 bin/streamlink/bin/streamlink.exe 與 bin/streamlink/streamlink.exe
    3. 安全系統 PATH 中的 streamlink.exe
    """
    env_override = os.environ.get("VTCLIP_STREAMLINK_BIN", "").strip()
    if env_override:
        p_env = Path(env_override)
        if _is_safe_tool_executable(p_env):
            return str(p_env)

    try:
        root = Path(project_root).resolve() if project_root is not None else Path(__file__).resolve().parent
    except OSError:
        root = Path(__file__).resolve().parent
    exe_name = "streamlink.exe" if os.name == "nt" else "streamlink"
    candidates: List[Path] = [
        root / "bin" / "streamlink" / "bin" / exe_name,
        root / "bin" / "streamlink" / exe_name,
    ]
    for cand in candidates:
        if _is_safe_tool_executable(cand):
            return str(cand)

    for entry_path in _iter_safe_path_dirs():
        cand = entry_path / exe_name
        if _is_safe_tool_executable(cand):
            return str(cand)
    return None


def parse_streamlink_version(version_output: str) -> Optional[Tuple[int, int, int]]:
    """解析 streamlink --version 輸出為 (major, minor, patch) 版本元組。"""
    s = str(version_output or "").strip()
    if not s:
        return None
    m = _STREAMLINK_VER_RE.search(s)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)


def get_streamlink_version(
    streamlink_bin: Optional[str] = None,
    timeout_sec: float = 4.0,
) -> Tuple[str, Optional[Tuple[int, int, int]]]:
    """輕量查詢 Streamlink 版本（帶 CREATE_NO_WINDOW、剝離機密之 UTF-8 環境變數與短逾時）。"""
    exe = streamlink_bin or find_streamlink_executable()
    if not exe:
        return "", None
    c_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    env = _build_tool_subprocess_env()
    try:
        proc = subprocess.run(
            [exe, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            env=env,
            creationflags=c_flags,
        )
        raw = (proc.stdout or proc.stderr or "").strip()
        first_line = next((ln.strip() for ln in raw.splitlines() if ln.strip()), "")
        parsed = parse_streamlink_version(first_line)
        ver_str = f"{parsed[0]}.{parsed[1]}.{parsed[2]}" if parsed else first_line
        return ver_str, parsed
    except Exception:
        return "", None


def streamlink_needs_disable_ads_flag(version_tuple: Optional[Tuple[int, int, int]]) -> bool:
    """
    Streamlink 7.5.0 以上版本已預設強制啟用 Twitch 廣告過濾並棄用 --twitch-disable-ads。
    僅在偵測到明確舊版 (< 7.5.0) 時才補上 --twitch-disable-ads。
    """
    if version_tuple is None:
        return False
    return tuple(version_tuple[:3]) < (7, 5, 0)


def is_twitch_live_channel_url(url: str) -> bool:
    """判斷網址是否為 Twitch 頻道直播網址（排除 VOD 與 Clip）。"""
    u = str(url or "").strip()
    if not u or is_twitch_vod_url(u):
        return False
    if "/clip/" in u.lower() or "clips.twitch.tv" in u.lower():
        return False
    return bool(extract_twitch_channel_name(u))


def is_youtube_url(url: str) -> bool:
    """判斷網址是否屬於 YouTube（含 youtube.com / youtu.be）。"""
    low = str(url or "").strip().lower()
    return ("youtube.com/" in low) or ("youtu.be/" in low)


LIVE_QUALITY_PRESETS: Tuple[str, ...] = ("best", "1080p", "720p", "480p", "audio_only")


def normalize_live_quality_preset(quality: Any) -> str:
    """正規化直播側錄單路畫質分級（預設 'best'）。"""
    raw = str(quality or "").strip().lower()
    if raw in LIVE_QUALITY_PRESETS:
        return raw
    if raw in ("audio", "audio-only", "mp3", "m4a"):
        return "audio_only"
    if raw in ("1080", "1080p60"):
        return "1080p"
    if raw in ("720", "720p60"):
        return "720p"
    if raw in ("480", "480p60"):
        return "480p"
    return "best"


def get_streamlink_quality_spec(live_quality: str = "best") -> str:
    """回傳 Streamlink 對應的畫質挑選字串。"""
    q = normalize_live_quality_preset(live_quality)
    if q == "1080p":
        return "1080p60,1080p,best"
    if q == "720p":
        return "720p60,720p,best"
    if q == "480p":
        return "480p60,480p,best"
    if q == "audio_only":
        return "audio_only"
    return "best"


def get_ytdlp_live_format_spec(live_quality: str = "best") -> str:
    """回傳 yt-dlp 進行中直播側錄對應的 -f 畫質格式字串。"""
    q = normalize_live_quality_preset(live_quality)
    if q == "1080p":
        return "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best"
    if q == "720p":
        return "bestvideo[height<=720]+bestaudio/best[height<=720]/best"
    if q == "480p":
        return "bestvideo[height<=480]+bestaudio/best[height<=480]/best"
    if q == "audio_only":
        return "bestaudio/best"
    return "bestvideo+bestaudio/best"


def build_streamlink_twitch_cmd(
    streamlink_bin: str,
    url: str,
    version_tuple: Optional[Tuple[int, int, int]] = None,
    *,
    live_quality: str = "best",
) -> List[str]:
    """
    組合 Twitch 直播側錄用的 Streamlink 指令：
    - 7.5.0+ 已預設強制啟用廣告過濾並棄用 --twitch-disable-ads，故僅 < 7.5.0 才附帶該旗標。
    - 不使用 --twitch-low-latency，避免 mid-roll 廣告插播時停滯或濾除不完全。
    """
    cmd: List[str] = [str(streamlink_bin)]
    if streamlink_needs_disable_ads_flag(version_tuple):
        cmd.append("--twitch-disable-ads")
    cmd.extend([
        str(url),
        get_streamlink_quality_spec(live_quality),
        "--stdout",
        "--retry-streams", "5",
        "--retry-max", "5",
    ])
    return cmd


class TwitchAdCutTracker:
    """
    精準追蹤 Twitch 直播去廣告側錄的「影片相對時間碼」（避免牆上時間與成片時間漂移）：
    - 片頭廣告（Pre-roll）：尚未寫入正片資料時標記 video_sec=0.0，且片頭等待時間不計入正片起點。
    - 片中廣告（Mid-roll）：扣抵累計的廣告暫停總秒數 accumulated_paused_sec，確保後續切點不偏移。
    """

    def __init__(self) -> None:
        self.stream_data_start_monotonic: Optional[float] = None
        self.accumulated_paused_sec: float = 0.0
        self._active_pause: Optional[dict[str, Any]] = None
        self.ad_cuts: List[dict[str, Any]] = []

    def mark_stream_data_started(self, now_monotonic: float) -> None:
        """記錄首次有正片串流資料寫入管線的基準時間點（片頭廣告暫停期間不提前鎖定）。"""
        if self.stream_data_start_monotonic is None and self._active_pause is None:
            self.stream_data_start_monotonic = float(now_monotonic)

    def on_ad_pause(
        self,
        now_monotonic: float,
        wall_time: Optional[str] = None,
        *,
        has_video_data: Optional[bool] = None,
    ) -> None:
        """偵測到 Streamlink 濾除廣告並暫停輸出時呼叫。"""
        if self._active_pause is not None:
            return
        now_f = float(now_monotonic)
        if has_video_data is True and self.stream_data_start_monotonic is None:
            self.stream_data_start_monotonic = now_f
        is_preroll = (self.stream_data_start_monotonic is None) and (not bool(has_video_data))
        if is_preroll:
            video_sec = 0.0
        else:
            base = self.stream_data_start_monotonic if self.stream_data_start_monotonic is not None else now_f
            video_sec = max(0.0, (now_f - base) - self.accumulated_paused_sec)
        self._active_pause = {
            "pause_monotonic": now_f,
            "video_sec": round(video_sec, 3),
            "wall_time": str(wall_time or time.strftime("%H:%M:%S")),
            "is_preroll": bool(is_preroll),
        }

    def on_ad_resume(self, now_monotonic: float) -> Optional[dict[str, Any]]:
        """偵測到 Streamlink 恢復正片輸出（或使用者於廣告期間按停止）時結算該次跳接點。"""
        now_f = float(now_monotonic)
        if self._active_pause is None:
            if self.stream_data_start_monotonic is None:
                self.stream_data_start_monotonic = now_f
            return None
        cur = self._active_pause
        self._active_pause = None
        skipped_sec = max(1, int(round(max(0.0, now_f - float(cur["pause_monotonic"])))))
        is_preroll = bool(cur["is_preroll"])
        if is_preroll:
            # 片頭廣告結束當下才作為正片起點，避免片頭等待秒數造成後續所有片中廣告時間碼偏移
            self.stream_data_start_monotonic = now_f
        else:
            self.accumulated_paused_sec += float(skipped_sec)
        event: dict[str, Any] = {
            "video_sec": float(cur["video_sec"]),
            "skipped_sec": int(skipped_sec),
            "wall_time": str(cur["wall_time"]),
            "is_preroll": is_preroll,
        }
        self.ad_cuts.append(event)
        return event

    def finalize(self, now_monotonic: float) -> List[dict[str, Any]]:
        """錄製結束時結算可能尚未結束的廣告暫停，回傳完整跳接事件清單。"""
        if self._active_pause is not None:
            self.on_ad_resume(now_monotonic)
        return list(self.ad_cuts)


def _escape_ffmetadata_value(text: str) -> str:
    """依 FFmpeg FFMETADATA1 規格跳脫特殊字元（\\、=、;、#、換行）。"""
    s = str(text or "")
    s = s.replace("\\", "\\\\")
    s = s.replace("=", "\\=").replace(";", "\\;").replace("#", "\\#")
    s = s.replace("\r", "").replace("\n", "\\\n")
    return s


def build_ffmetadata_ad_chapters(
    ad_cuts: Sequence[dict[str, Any]],
    total_duration_sec: float = 0.0,
) -> str:
    """
    依廣告跳接事件產生標準 FFMETADATA1（TIMEBASE=1/1000）章節清單：
    - 若 ad_cuts 為空則回傳空字串。
    - 確保章節 START 嚴格單調遞增、無重疊且每段 END 銜接下一段 START 或影片總長。
    """
    if not ad_cuts:
        return ""
    from i18n import t as _t

    preroll_events = [ev for ev in ad_cuts if bool(ev.get("is_preroll")) or float(ev.get("video_sec") or 0.0) <= 0.0]
    midroll_events = [ev for ev in ad_cuts if not (bool(ev.get("is_preroll")) or float(ev.get("video_sec") or 0.0) <= 0.0)]
    midroll_events.sort(key=lambda ev: float(ev.get("video_sec") or 0.0))

    chapters: List[Tuple[int, str]] = []
    if preroll_events:
        preroll_total_sec = sum(max(1, int(ev.get("skipped_sec") or 1)) for ev in preroll_events)
        chapters.append((0, _t("ad_cuts.chapter_preroll", sec=preroll_total_sec)))
    else:
        chapters.append((0, _t("ad_cuts.chapter_main_start")))

    for idx, ev in enumerate(midroll_events, start=1):
        raw_ms = int(round(max(0.0, float(ev.get("video_sec") or 0.0)) * 1000.0))
        prev_ms = chapters[-1][0]
        start_ms = max(prev_ms + 1000, raw_ms)
        skipped_s = max(1, int(ev.get("skipped_sec") or 1))
        chapters.append((start_ms, _t("ad_cuts.chapter_midroll", index=idx, sec=skipped_s)))

    total_ms = max(
        chapters[-1][0] + 1000,
        int(round(max(0.0, float(total_duration_sec or 0.0)) * 1000.0)),
    )

    lines: List[str] = [";FFMETADATA1"]
    for i, (start_ms, title) in enumerate(chapters):
        end_ms = chapters[i + 1][0] if (i + 1 < len(chapters)) else total_ms
        if end_ms <= start_ms:
            end_ms = start_ms + 1000
        lines.extend([
            "",
            "[CHAPTER]",
            "TIMEBASE=1/1000",
            f"START={start_ms}",
            f"END={end_ms}",
            f"title={_escape_ffmetadata_value(title)}",
        ])
    return "\n".join(lines) + "\n"


def format_ad_cuts_report(mkv_name: str, ad_cuts: Sequence[dict[str, Any]]) -> str:
    """產生同資料夾 <stem>_ad_cuts.txt 的 UTF-8 廣告跳接文字紀錄。"""
    from i18n import t as _t

    total_skipped = sum(max(1, int(ev.get("skipped_sec") or 1)) for ev in ad_cuts)
    lines: List[str] = [
        _t("ad_cuts.txt_header_file", name=mkv_name),
        _t("ad_cuts.txt_header_summary", count=len(ad_cuts), total_sec=total_skipped),
        "-" * 60,
    ]
    for idx, ev in enumerate(ad_cuts, start=1):
        v_sec = max(0, int(round(float(ev.get("video_sec") or 0.0))))
        skipped_s = max(1, int(ev.get("skipped_sec") or 1))
        wall = str(ev.get("wall_time") or "--:--:--")
        is_pre = bool(ev.get("is_preroll"))
        line_key = "ad_cuts.txt_line_preroll" if is_pre else "ad_cuts.txt_line_midroll"
        lines.append(
            _t(
                line_key,
                index=idx,
                video_time=format_seconds(v_sec),
                wall_time=wall,
                sec=skipped_s,
            )
        )
    return "\n".join(lines) + "\n"


def _probe_media_duration_sec(media_path: Path, timeout_sec: float = 10.0) -> float:
    """以 ffprobe 取得影片總長度（秒），失敗時安全回傳 0.0。"""
    if not media_path.is_file():
        return 0.0
    try:
        fp_bin = get_ffprobe_bin()
        res = subprocess.run(
            [
                fp_bin,
                "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(media_path),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_build_tool_subprocess_env(),
            timeout=timeout_sec,
            **_win_no_window_kwargs(),
        )
        if res.returncode == 0:
            raw = (res.stdout or "").strip()
            if raw:
                val = float(raw)
                if val > 0:
                    return val
    except Exception:
        pass
    return 0.0


def inject_mkv_ad_cut_chapters(
    mkv_path: Path,
    ad_cuts: Sequence[dict[str, Any]],
    *,
    total_duration_sec: Optional[float] = None,
    log: Optional[Callable[[str], None]] = None,
) -> Tuple[bool, Optional[Path]]:
    """
    將廣告跳接點無損寫入 MKV 章節（FFmpeg -c copy）並於同目錄產出 <stem>_ad_cuts.txt：
    - 若 ad_cuts 為空，直接略過不做任何重封裝，也不產出文字檔。
    - 零損壞安全替換：暫存檔須 >512 KB 且通過 _probe_has_valid_media_streams() 才以 os.replace() 替換原檔；
      若失敗則清除暫存檔並完整保留原始 MKV。
    """
    if not ad_cuts or not mkv_path.is_file():
        return False, None

    dur_sec = (
        float(total_duration_sec)
        if total_duration_sec is not None
        else _probe_media_duration_sec(mkv_path)
    )
    ffmeta_text = build_ffmetadata_ad_chapters(ad_cuts, total_duration_sec=dur_sec)
    if not ffmeta_text:
        return False, None

    parent_dir = mkv_path.parent
    stem = mkv_path.stem
    meta_tmp = parent_dir / f".{stem}_{uuid.uuid4().hex[:6]}.ffmetadata.tmp"
    tmp_mkv = parent_dir / f".{stem}_{uuid.uuid4().hex[:6]}_chapters.mkv"
    txt_path = parent_dir / f"{stem}_ad_cuts.txt"

    injected_ok = False
    try:
        meta_tmp.write_text(ffmeta_text, encoding="utf-8")
        ff_bin = get_ffmpeg_bin()
        cmd = [
            ff_bin,
            "-hide_banner",
            "-loglevel", "warning",
            "-y",
            "-i", str(mkv_path),
            "-i", str(meta_tmp),
            "-map", "0",
            "-map_metadata", "0",
            "-map_chapters", "1",
            "-c", "copy",
            str(tmp_mkv),
        ]
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_build_tool_subprocess_env(),
            timeout=120.0,
            **_win_no_window_kwargs(),
        )
        if (
            proc.returncode == 0
            and tmp_mkv.is_file()
            and tmp_mkv.stat().st_size > _LIVE_MIN_VALID_BYTES
            and _probe_has_valid_media_streams(tmp_mkv)
        ):
            os.replace(str(tmp_mkv), str(mkv_path))
            injected_ok = True
    except Exception:
        injected_ok = False
    finally:
        try:
            meta_tmp.unlink(missing_ok=True)
        except OSError:
            pass
        if tmp_mkv.exists():
            try:
                tmp_mkv.unlink(missing_ok=True)
            except OSError:
                pass

    if not injected_ok:
        return False, None

    try:
        txt_path.write_text(format_ad_cuts_report(mkv_path.name, ad_cuts), encoding="utf-8")
    except OSError:
        txt_path = None  # type: ignore[assignment]

    if log:
        from i18n import t as _t
        log(
            _t(
                "log.twitch_ad_chapters_written",
                count=len(ad_cuts),
                txt_name=(txt_path.name if txt_path is not None else ""),
            )
        )
    return True, txt_path


def record_twitch_live_with_streamlink(
    url: str,
    target_part_path: Path,
    *,
    streamlink_bin: Optional[str] = None,
    live_quality: str = "best",
    cancel_token: Optional[DownloadCancelToken] = None,
    log: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
) -> Tuple[int, str, Optional[Path]]:
    """
    使用 Streamlink 濾除 Twitch 廣告並透過 stdout 管線串接 FFmpeg 寫入抗損毀 .mkv.part：
    - 嚴格套用 CREATE_NO_WINDOW、PYTHONUTF8=1、PYTHONIOENCODING=utf-8。
    - 監看 Streamlink stderr 並精準追蹤廣告跳接的影片相對時間碼，輸出四語廣告濾除／恢復提示。
    - 收到停止訊號時先停 Streamlink 供流、再等待 FFmpeg 最多 5 秒完成 MKV 封尾，絕不先刪暫存檔。
    - 若有廣告跳接，於轉正後無損寫入 MKV 章節並產出同目錄 <stem>_ad_cuts.txt。
    - 回傳 (returncode, combined_stderr, finalized_mkv_path_or_None)。
    """
    _assert_network_allowed()
    sl_bin = streamlink_bin or find_streamlink_executable()
    if not sl_bin:
        return 1, "streamlink not found", None
    ff_bin = get_ffmpeg_bin()
    ver_str, ver_tuple = get_streamlink_version(sl_bin)
    sl_cmd = build_streamlink_twitch_cmd(sl_bin, url, version_tuple=ver_tuple, live_quality=live_quality)
    target_part_path.parent.mkdir(parents=True, exist_ok=True)
    ff_cmd = [
        ff_bin,
        "-hide_banner",
        "-loglevel", "warning",
        "-y",
        "-i", "pipe:0",
        "-c", "copy",
        "-f", "matroska",
        str(target_part_path),
    ]

    env = _build_tool_subprocess_env()
    popen_kw = _live_popen_kwargs()

    if log:
        from i18n import t as _t
        log(_t("log.streamlink_twitch_start", version=ver_str or "OK"))

    sl_proc: Optional[subprocess.Popen] = None
    ff_proc: Optional[subprocess.Popen] = None
    ff_stderr_thread: Optional[threading.Thread] = None
    ff_stderr_buf: collections.deque = collections.deque(maxlen=64)
    stderr_lines: List[str] = []
    ad_tracker = TwitchAdCutTracker()

    def _drain_ff_stderr(stream: Any) -> None:
        try:
            for raw_b in stream:
                if isinstance(raw_b, bytes):
                    txt = raw_b.decode("utf-8", errors="replace").strip()
                else:
                    txt = str(raw_b).strip()
                if txt:
                    ff_stderr_buf.append(txt[:240])
        except Exception:
            pass

    def _has_written_video_data() -> bool:
        try:
            return target_part_path.is_file() and target_part_path.stat().st_size > 4096
        except OSError:
            return False

    try:
        sl_proc = subprocess.Popen(
            sl_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            **popen_kw,
        )
        ff_proc = subprocess.Popen(
            ff_cmd,
            stdin=sl_proc.stdout,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=env,
            **popen_kw,
        )
        # 背景排空 ff_proc.stderr 至有界緩衝，杜絕 Windows 4 KB Pipe 緩衝區填滿導致長台側錄死鎖
        if ff_proc.stderr is not None:
            ff_stderr_thread = threading.Thread(
                target=_drain_ff_stderr,
                args=(ff_proc.stderr,),
                name="vtpulse-ff-stderr-drain",
                daemon=True,
            )
            ff_stderr_thread.start()
        # 關閉父行程對 sl_proc.stdout 的參照，確保 ff_proc 結束時管線正確關閉
        if sl_proc.stdout is not None:
            try:
                sl_proc.stdout.close()
            except Exception:
                pass
        if cancel_token is not None:
            cancel_token.set_graceful_live(True)
            cancel_token.register_proc(sl_proc)
            cancel_token.register_proc(ff_proc)

        if progress_cb:
            progress_cb(-1.0, tr_log("🔴 直播即時側錄中（MKV，按停止即可安全存檔）..."))

        assert sl_proc.stderr is not None
        for raw_bytes in sl_proc.stderr:
            if cancel_token is not None and cancel_token.is_cancelled():
                break
            if isinstance(raw_bytes, bytes):
                line = raw_bytes.decode("utf-8", errors="replace").strip()
            else:
                line = str(raw_bytes).strip()
            if not line:
                continue
            stderr_lines.append(line)
            now_mono = time.monotonic()
            has_data = _has_written_video_data()
            if has_data:
                ad_tracker.mark_stream_data_started(now_mono)
            low_line = line.lower()
            if "filtering out segments" in low_line or "pausing stream output" in low_line:
                ad_tracker.on_ad_pause(now_mono, has_video_data=has_data)
                if log:
                    from i18n import t as _t
                    log(_t("log.twitch_ad_filtering"))
                if progress_cb:
                    from i18n import t as _t
                    progress_cb(-1.0, _t("log.twitch_ad_filtering_short"))
            elif "resuming stream output" in low_line:
                ad_tracker.on_ad_resume(now_mono)
                if log:
                    from i18n import t as _t
                    log(_t("log.twitch_ad_resumed"))
                if progress_cb:
                    progress_cb(-1.0, tr_log("🔴 直播即時側錄中（MKV，按停止即可安全存檔）..."))

        # 若由外部觸發取消，先等待 _kill_proc 完成優雅訊號與寫尾，避免搶先關閉 Pipe
        if cancel_token is not None and cancel_token.is_cancelled():
            cancel_token.wait_cancel_settled(timeout=8.0)

        # 先停止 Streamlink 供流，讓 FFmpeg 收到 pipe EOF 自然寫完 MKV 檔尾
        if sl_proc.poll() is None:
            DownloadCancelToken._kill_proc(sl_proc, graceful=True)
        _finish_proc_safely(sl_proc, wait_timeout=5.0)

        # 等待 FFmpeg 最多 5 秒完成 MKV 檔尾封裝
        if ff_proc.poll() is None:
            try:
                ff_proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                DownloadCancelToken._kill_proc(ff_proc, graceful=True)
        _finish_proc_safely(ff_proc, wait_timeout=3.0)
        if ff_stderr_thread is not None:
            ff_stderr_thread.join(timeout=1.5)
    except Exception as exc:
        if sl_proc is not None and sl_proc.poll() is None:
            DownloadCancelToken._kill_proc(sl_proc, graceful=False)
        if ff_proc is not None and ff_proc.poll() is None:
            DownloadCancelToken._kill_proc(ff_proc, graceful=False)
        if sl_proc is not None:
            _finish_proc_safely(sl_proc, wait_timeout=3.0)
        if ff_proc is not None:
            _finish_proc_safely(ff_proc, wait_timeout=3.0)
        if ff_stderr_thread is not None:
            ff_stderr_thread.join(timeout=1.0)
        stderr_lines.append(_sanitize_bot_error_text(exc, max_len=240))
    finally:
        if cancel_token is not None:
            if sl_proc is not None:
                cancel_token.unregister_proc(sl_proc)
            if ff_proc is not None:
                cancel_token.unregister_proc(ff_proc)

    # 嚴禁先刪暫存檔！先檢查 >512KB 且經 ffprobe 驗收有效影音串流後將 .mkv.part 轉正為 .mkv
    saved_mkv = _finalize_live_recorded_part_file(
        [target_part_path], log=log, manual_stop=bool(cancel_token and cancel_token.user_stopped)
    )
    combined_err = "\n".join(stderr_lines)
    if saved_mkv is not None and saved_mkv.is_file() and saved_mkv.stat().st_size > _LIVE_MIN_VALID_BYTES:
        recorded_cuts = ad_tracker.finalize(time.monotonic())
        if recorded_cuts:
            inject_mkv_ad_cut_chapters(saved_mkv, recorded_cuts, log=log)
        return 0, combined_err, saved_mkv

    # 若未寫入任何有效影片（開錄前失敗或未滿 512KB），清理無效殘留檔並回報失敗以便呼叫端退回 yt-dlp
    _cleanup_invalid_live_part_files(
        [target_part_path], manual_stop=bool(cancel_token and cancel_token.user_stopped)
    )
    sl_rc = sl_proc.returncode if (sl_proc is not None and sl_proc.returncode is not None) else 1
    return (sl_rc if sl_rc != 0 else 1), combined_err, None


_BEST_H264_ENCODER_CACHE: Optional[Tuple[str, List[str], str]] = None


def detect_best_h264_encoder(
    force_refresh: bool = False,
    log: Optional[Callable[[str], None]] = None,
) -> Tuple[str, List[str], str]:
    """
    自動探測本機 FFmpeg 最快的可用 H.264 編碼器（NVIDIA NVENC → AMD AMF → Intel QSV → CPU libx264）。
    透過 0.1 秒極短合成影格實測驗證驅動與硬體真正可用（而非只看 ffmpeg -encoders 名單），
    探測結果會快取於記憶體，確保各種品牌顯卡與無獨顯電腦都能自動加速且永不報錯。
    回傳：(encoder_name, ffmpeg_video_args, human_label)
    """
    global _BEST_H264_ENCODER_CACHE
    if _BEST_H264_ENCODER_CACHE is not None and not force_refresh:
        return _BEST_H264_ENCODER_CACHE

    ff_bin = get_ffmpeg_bin()
    c_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    candidates: List[Tuple[str, List[str], str]] = []
    if sys.platform == "darwin":
        candidates.append(
            ("h264_videotoolbox", ["-c:v", "h264_videotoolbox", "-q:v", "65"], "Apple VideoToolbox 硬體編碼")
        )
    else:
        candidates.extend([
            ("h264_nvenc", ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "21", "-b:v", "0"], "NVIDIA NVENC 硬體編碼"),
            ("h264_amf", ["-c:v", "h264_amf", "-quality", "balanced", "-rc", "cqp", "-qp_i", "21", "-qp_p", "21"], "AMD AMF 硬體編碼"),
            ("h264_qsv", ["-c:v", "h264_qsv", "-preset", "veryfast", "-global_quality", "22"], "Intel QSV 硬體編碼"),
        ])
    for enc_name, enc_args, label in candidates:
        probe_cmd = [
            ff_bin, "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
            "-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.1:r=10",
            "-pix_fmt", "yuv420p",
            *enc_args,
            "-f", "null", "-",
        ]
        try:
            proc = subprocess.run(
                probe_cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                env=_build_tool_subprocess_env(),
                timeout=6,
                creationflags=c_flags,
            )
            if proc.returncode == 0:
                _BEST_H264_ENCODER_CACHE = (enc_name, list(enc_args), label)
                if log:
                    log(tr_log(f"[硬體加速] 已偵測並啟用 FFmpeg {label}（{enc_name}）。"))
                return _BEST_H264_ENCODER_CACHE
        except Exception:
            continue

    fallback = ("libx264", ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"], "CPU libx264 通用編碼")
    _BEST_H264_ENCODER_CACHE = fallback
    if log:
        log(tr_log("[硬體加速] 未偵測到可用 GPU 硬體編碼器，自動使用 CPU libx264（通用相容）。"))
    return fallback


def check_runtime_dependencies() -> List[str]:
    """啟動時檢查 yt-dlp、ffmpeg 與 JS Runtime 是否可用，若在新電腦缺少或退回舊版則回傳友善提醒"""
    missing: List[str] = []
    yt = _get_yt_dlp_bin()
    yt_found = _is_safe_tool_executable(Path(yt))
    if not yt_found:
        missing.append("找不到 yt-dlp（影片下載引擎），請執行：winget install yt-dlp.yt-dlp 或將 yt-dlp.exe 放進程式資料夾。")
    else:
        try:
            yt_resolved = Path(yt).resolve()
            if any(part.lower() == ".venv" for part in yt_resolved.parts):
                missing.append(t("log.ytdlp_venv_fallback_warn"))
        except OSError:
            pass
        if not _get_js_runtime_args():
            missing.append(t("log.ytdlp_js_runtime_missing_warn"))
    ff = get_ffmpeg_bin()
    if not _is_safe_tool_executable(Path(ff)):
        missing.append("找不到 FFmpeg（影音合併／轉檔引擎），請執行：winget install Gyan.FFmpeg 或將 ffmpeg.exe 放進程式資料夾。")
    return missing


def cleanup_stale_temp_dirs(folders: List[Path], max_age_hours: float = 24.0) -> int:
    """清理舊影音暫存資料夾及逾六小時的暫存登入 Cookie 檔（全面防範符號連結與 NTFS 接合點）。"""
    cutoff = time.time() - max(0.0, max_age_hours) * 3600.0
    removed = 0
    for folder in folders:
        if not folder or is_symlink_or_reparse_point(folder) or not folder.is_dir():
            continue
        try:
            for p in folder.iterdir():
                if is_symlink_or_reparse_point(p) or not p.is_dir():
                    continue
                if not (p.name.startswith(".merge_tmp_") or p.name.startswith(".avfix_")):
                    continue
                try:
                    st = os.lstat(str(p))
                    if st.st_mtime <= cutoff:
                        if _safe_rmtree_no_reparse(p):
                            removed += 1
                except OSError:
                    pass
        except OSError:
            pass
    # 瀏覽器登入流程及公開影片回退會建立短效 Cookie 檔；異常結束時 finally
    # 可能無法執行，因此只清理系統暫存目錄中超過六小時的專用檔名。
    cookie_cutoff = time.time() - 6 * 3600.0
    try:
        temp_root = Path(tempfile.gettempdir())
        if not is_symlink_or_reparse_point(temp_root) and temp_root.is_dir():
            for pattern in ("vtclip_ck_*.txt", "vtclip_guestck_*.txt"):
                for cookie_file in temp_root.glob(pattern):
                    if is_symlink_or_reparse_point(cookie_file):
                        continue
                    try:
                        st = os.lstat(str(cookie_file))
                        if stat.S_ISREG(st.st_mode) and st.st_mtime <= cookie_cutoff:
                            if secure_remove_temp_cookie_file(cookie_file, retries=2, base_delay=0.02):
                                removed += 1
                    except OSError:
                        pass
    except OSError:
        pass
    return removed


_YTDLP_SUPPORTS_JS_RT: dict[str, bool] = {}


def _yt_dlp_supports_js_runtimes(yt_bin: str) -> bool:
    if yt_bin in _YTDLP_SUPPORTS_JS_RT:
        return _YTDLP_SUPPORTS_JS_RT[yt_bin]
    ok = False
    try:
        proc = subprocess.run(
            [yt_bin, "--help"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_build_tool_subprocess_env(),
            timeout=6,
            **_win_no_window_kwargs(),
        )
        ok = "--js-runtimes" in (proc.stdout or "")
    except Exception:
        ok = False
    _YTDLP_SUPPORTS_JS_RT[yt_bin] = ok
    return ok


def _get_js_runtime_args() -> List[str]:
    """自動偵測本機已安裝的 JS Runtime（deno / node，僅接受安全絕對路徑執行檔），於 yt-dlp 支援 --js-runtimes 時附加"""
    if not _yt_dlp_supports_js_runtimes(_get_yt_dlp_bin()):
        return []
    deno_extras: List[Path] = []
    local_appdata = _nonempty_abs_env_path("LOCALAPPDATA")
    user_profile = _nonempty_abs_env_path("USERPROFILE")
    if local_appdata is not None:
        deno_extras.append(local_appdata / "Microsoft" / "WinGet" / "Links" / "deno.exe")
    if user_profile is not None:
        deno_extras.append(user_profile / ".deno" / "bin" / "deno.exe")
    deno_bin = _resolve_tool_bin("deno", "VTCLIP_DENO_BIN", deno_extras)
    if _is_safe_tool_executable(Path(deno_bin)):
        return ["--js-runtimes", f"deno:{deno_bin}"]

    node_extras: List[Path] = []
    prog_files = _nonempty_abs_env_path("ProgramFiles")
    if prog_files is not None:
        node_extras.append(prog_files / "nodejs" / "node.exe")
    if local_appdata is not None:
        node_extras.append(local_appdata / "Microsoft" / "WinGet" / "Links" / "node.exe")
    node_bin = _resolve_tool_bin("node", "VTCLIP_NODE_BIN", node_extras)
    if _is_safe_tool_executable(Path(node_bin)):
        return ["--js-runtimes", f"node:{node_bin}"]
    return []


def _check_firefox_platform_logins() -> Optional[tuple[bool, str]]:
    """
    以唯讀暫存快照快速檢查 Firefox 的 cookies.sqlite，一次回報 YouTube / B站 / 圖奇登入狀態。
    若找不到 Firefox 設定檔則回傳 None，交由後續 yt-dlp 檢查回報。
    """
    appdata = os.environ.get("APPDATA", "")
    local_appdata = os.environ.get("LOCALAPPDATA", "")
    search_roots: List[Path] = []
    if appdata:
        search_roots.append(Path(appdata) / "Mozilla" / "Firefox" / "Profiles")
    if local_appdata:
        pkg_dir = Path(local_appdata) / "Packages"
        if pkg_dir.is_dir():
            for p in pkg_dir.glob("Mozilla.Firefox_*"):
                search_roots.append(p / "LocalCache" / "Roaming" / "Mozilla" / "Firefox" / "Profiles")

    cookie_dbs: List[Path] = []
    for root in search_roots:
        if root.is_dir():
            cookie_dbs.extend(root.glob("*/cookies.sqlite"))
    if not cookie_dbs:
        return None

    # 挑選最新更新的設定檔資料庫
    cookie_dbs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    db_src = cookie_dbs[0]
    now_ts = int(time.time())

    try:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            db_copy = td_path / "cookies.sqlite"
            shutil.copy2(db_src, db_copy)
            for ext in ("-wal", "-shm"):
                side = db_src.with_name(db_src.name + ext)
                if side.is_file():
                    shutil.copy2(side, td_path / side.name)

            conn = sqlite3.connect(str(db_copy))
            try:
                cur = conn.cursor()
                cur.execute(
                    "SELECT COUNT(*) FROM moz_cookies WHERE host LIKE '%youtube.com%' "
                    "AND name IN ('SAPISID', '__Secure-3PAPISID', 'SID') AND (expiry = 0 OR expiry > ?)",
                    (now_ts,),
                )
                yt_ok = (cur.fetchone() or (0,))[0] > 0

                cur.execute(
                    "SELECT COUNT(*) FROM moz_cookies WHERE host LIKE '%bilibili.com%' "
                    "AND name = 'SESSDATA' AND (expiry = 0 OR expiry > ?)",
                    (now_ts,),
                )
                bili_ok = (cur.fetchone() or (0,))[0] > 0

                cur.execute(
                    "SELECT COUNT(*) FROM moz_cookies WHERE host LIKE '%twitch.tv%' "
                    "AND name = 'auth-token' AND (expiry = 0 OR expiry > ?)",
                    (now_ts,),
                )
                tw_ok = (cur.fetchone() or (0,))[0] > 0
            finally:
                conn.close()
    except Exception:
        return None

    any_ok = yt_ok or bili_ok or tw_ok
    summary = (
        f"Firefox 瀏覽器三平台登入狀態（免存 cookies.txt）：\n"
        f"• YouTube：{'已登入 ✅' if yt_ok else '未登入 ❌'}\n"
        f"• B 站 (Bilibili)：{'已登入 ✅' if bili_ok else '未登入 ❌'}\n"
        f"• 圖奇 (Twitch)：{'已登入 ✅' if tw_ok else '未登入 ❌'}"
    )
    if not any_ok:
        summary += "\n\n請先在 Firefox 登入需要下載權限的平台後再試。"
    return any_ok, summary


from auth_cdp import (  # noqa: E402
    CDP_DEBUG_PORT,
    build_sanitized_browser_env,
    fetch_cdp_cookies,
    find_chromium_executable,
    get_cdp_profile_dir,
    get_system_taskkill_exe,
    has_warm_cdp_cookie_cache,
    is_cdp_browser_mode,
    is_safe_executable_file,
    is_symlink_or_reparse_point,
    launch_cdp_login_browser,
    resolve_browser_auth as _auth_resolve_browser_auth,
    sanitize_cdp_log_text,
    secure_remove_temp_cookie_file,
    tighten_cookie_file_acl,
)
from public_extractors import (  # noqa: E402
    fetch_guest_cookies_via_cdp,
    is_douyin_url,
    is_facebook_url,
    is_instagram_url,
    probe_public_social_video,
)


@contextlib.contextmanager
def resolve_browser_auth(
    cookies_from_browser: Optional[str] = None,
    cookies_path: Optional[str | Path] = None,
    log: Optional[Callable[[str], None]] = None,
) -> Iterator[tuple[Optional[str], Optional[Path]]]:
    with _auth_resolve_browser_auth(
        cookies_from_browser=cookies_from_browser,
        cookies_path=cookies_path,
        log=log,
        fetch_fn=fetch_cdp_cookies,
    ) as res:
        yield res


def test_browser_yt_login(browser: str) -> tuple[bool, str]:
    """
    測試指定瀏覽器的登入狀態（Firefox 與 Chrome/Edge 專屬模式皆可一次檢測 YouTube / B站 / 圖奇三平台；免存 cookies.txt）。
    回傳 (是否至少有一個平台已登入, 中文說明訊息)。
    """
    _assert_network_allowed()
    b = browser.strip().lower()
    if not b:
        return False, "目前設定為「不使用登入」，僅能下載公開或不公開影片。"

    if is_cdp_browser_mode(b):
        prefer = "edge" if "edge" in b else "chrome"
        try:
            _, status, label = fetch_cdp_cookies(prefer=prefer, use_cache=False)
        except Exception as exc:
            safe_exc = _sanitize_bot_error_text(exc, max_len=240)
            return False, f"檢查 {prefer.upper()} 專屬登入失敗：{safe_exc}"
        any_ok = any(status.values())
        summary = (
            f"{label} 專屬登入視窗三平台狀態（免裝其他瀏覽器、無明文 cookies.txt）：\n"
            f"• YouTube：{'已登入 ✅' if status['youtube'] else '未登入 ❌'}\n"
            f"• B 站 (Bilibili)：{'已登入 ✅' if status['bilibili'] else '未登入 ❌'}\n"
            f"• 圖奇 (Twitch)：{'已登入 ✅' if status['twitch'] else '未登入 ❌'}"
        )
        if not any_ok:
            summary += f"\n\n請點選旁邊的「登入帳號」按鈕，在跳出的 {label} 視窗中登入所需平台後再試。"
        return any_ok, summary

    if b == "firefox":
        ff_res = _check_firefox_platform_logins()
        if ff_res is not None:
            return ff_res

    cmd = [
        _get_yt_dlp_bin(),
        *_get_js_runtime_args(),
        "--cookies-from-browser", b,
        "--flat-playlist",
        "--playlist-items", "1",
        "--skip-download",
        "--print", "%(title)s",
        "https://www.youtube.com/playlist?list=WL",
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_build_tool_subprocess_env(),
            timeout=30,
            **_win_no_window_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return False, f"讀取 {b} 登入狀態逾時，請確認網路連線或稍後重試。"
    except Exception as exc:
        safe_exc = _sanitize_bot_error_text(exc, max_len=240)
        return False, f"執行 yt-dlp 測試失敗：{safe_exc}"

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    combined = f"{stdout}\n{stderr}".lower()
    safe_stderr_tail = _sanitize_bot_error_text(stderr.splitlines()[-1] if stderr else "", max_len=240)

    if any(m in combined for m in _BROWSER_NOT_FOUND_MARKERS):
        return (
            False,
            f"這台電腦找不到 {b} 的設定檔（尚未安裝或尚未開啟過 {b}）。\n"
            f"請先安裝並開啟 {b} 登入 YouTube，或改選其他瀏覽器。\n"
            f"詳細訊息：{safe_stderr_tail}",
        )
    if any(m in combined for m in _BROWSER_LOCK_MARKERS):
        return (
            False,
            f"無法讀取 {b} 的瀏覽器憑證（Windows 新版 Chrome/Edge 常因加密或鎖檔受限）。\n"
            f"建議改用 Firefox 登入 YouTube 後，於選單選擇 firefox！\n詳細訊息：{safe_stderr_tail}",
        )
    if "you need to be logged in" in combined or "sign in" in combined or "login required" in combined:
        return False, f"已讀取 {b}，但該瀏覽器目前尚未登入 YouTube，請先於 {b} 登入後再試。"
    if proc.returncode == 0:
        return True, f"成功讀取 {b} 的 YouTube 登入狀態！現在可直接下載會限、不公開與私人影片（免存 cookies.txt）。"
    raw_tail = stderr.splitlines()[-1] if stderr else (stdout.splitlines()[-1] if stdout else "未知錯誤")
    tail = _sanitize_bot_error_text(raw_tail, max_len=240) or "未知錯誤"
    return False, f"測試 {b} 登入失敗：{tail}"


def _probe_html_page_metadata(url: str, download_dir: str | Path) -> Optional[dict[str, Any]]:
    """
    輕量 HTML 中繼資料探測備援（針對 Threads 或 yt-dlp 暫時讀不到資訊的網頁）：
    快速擷取 og:title / <title>、來源網站／帳號，並對 Threads 影片 HEAD 取得真實檔案大小。
    """
    _assert_network_allowed()
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "document",
            },
        )
        from local_bridge import open_public_url as _open_public_url

        with _open_public_url(req, timeout=12) as resp:
            final_url = resp.geturl()
            html_txt = _read_bounded_response(resp, _MAX_HTML_HTTP_BYTES, label="網頁 HTML").decode(
                "utf-8", errors="ignore"
            )
    except Exception:
        return None

    m_title = (
        re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']', html_txt, re.IGNORECASE)
        or re.search(r'<meta[^>]+name=["\']twitter:title["\'][^>]+content=["\']([^"\']+)["\']', html_txt, re.IGNORECASE)
        or re.search(r"<title[^>]*>(.*?)</title>", html_txt, re.IGNORECASE | re.DOTALL)
    )
    raw_title = html_lib.unescape(m_title.group(1)).strip() if m_title else ""
    raw_title = re.sub(r"\s+", " ", raw_title)
    if not raw_title:
        return None

    parsed = urllib.parse.urlsplit(final_url)
    host = parsed.netloc.replace("www.", "")
    m_site = re.search(r'<meta[^>]+property=["\']og:site_name["\'][^>]+content=["\']([^"\']+)["\']', html_txt, re.IGNORECASE)
    uploader = html_lib.unescape(m_site.group(1)).strip() if m_site else host
    m_handle = re.search(r"/@([A-Za-z0-9._-]+)", final_url)
    if m_handle and m_handle.group(1) not in uploader:
        uploader = f"{uploader} (@{m_handle.group(1)})"

    # 若為 Threads 且頁面內含 video_versions，快速 HEAD 取得真實檔案大小
    filesize_bytes = 0
    if "threads.com" in final_url.lower() or "threads.net" in final_url.lower():
        m_code = re.search(r"/post/([A-Za-z0-9_-]+)", final_url)
        post_code = m_code.group(1) if m_code else ""
        vid_u = ""
        if post_code:
            for m_c in re.finditer(rf'"code"\s*:\s*"{re.escape(post_code)}"', html_txt):
                win = html_txt[max(0, m_c.start() - 3000) : min(len(html_txt), m_c.end() + 3000)]
                mv = re.search(r'"video_versions"\s*:\s*\[\s*\{[^}]*?"url"\s*:\s*"([^"]+)"', win)
                if mv:
                    vid_u = mv.group(1)
                    break
        if not vid_u:
            mv = re.search(r'"video_versions"\s*:\s*\[\s*\{[^}]*?"url"\s*:\s*"([^"]+)"', html_txt)
            if mv:
                vid_u = mv.group(1)
        if vid_u:
            vid_u = vid_u.replace(r"\/", "/").replace(r"\u0026", "&").replace("&amp;", "&")
            try:
                from local_bridge import open_public_url as _open_public_url

                hreq = urllib.request.Request(vid_u, method="HEAD", headers={"User-Agent": "Mozilla/5.0"})
                with _open_public_url(hreq, timeout=4) as hresp:
                    cl = hresp.headers.get("Content-Length")
                    if cl and cl.isdigit():
                        filesize_bytes = int(cl)
            except Exception:
                pass

    safe_title = sanitize_download_title(raw_title) or "video"
    expected_folder = resolve_unique_vod_name(Path(download_dir), safe_title, cur_vid="", mmdd=datetime.now().strftime("%m%d"))
    return {
        "title": raw_title,
        "uploader": uploader,
        "duration_sec": 0,
        "filesize_bytes": filesize_bytes,
        "video_id": "",
        "upload_mmdd": datetime.now().strftime("%m%d"),
        "expected_folder": expected_folder,
        "expected_filename": f"{expected_folder}.mp4",
    }


def probe_vod_metadata(
    url: str,
    download_dir: str | Path,
    cookies_from_browser: Optional[str] = None,
    cookies_path: Optional[str | Path] = None,
    timeout_sec: int = 35,
) -> dict[str, Any]:
    """
    下載前快速探測網址中繼資料（不下載影片），取得標題、頻道、片長與預期存檔資料夾／檔名；
    針對 Threads 或 yt-dlp 無法直接讀取的網站，自動備援從網頁 HTML 擷取真實標題與大小。
    """
    _assert_network_allowed()
    url = extract_first_url(url) or url.strip()
    # Threads 直接走輕量 HTML 探測，免等 yt-dlp 報錯（速度快且免登入即可讀到正確中文標題）
    if "threads.com" in url.lower() or "threads.net" in url.lower():
        html_meta = _probe_html_page_metadata(url, download_dir)
        if html_meta is not None:
            return html_meta

    yt_dlp_bin = _get_yt_dlp_bin()

    def _run_probe_cmd(eff_b: Optional[str], eff_ck: Optional[Path]) -> subprocess.CompletedProcess:
        cmd = [
            yt_dlp_bin,
            *_get_js_runtime_args(),
            "--dump-single-json",
            "--no-download",
            "--no-playlist",
            "--no-warnings",
            "--no-check-formats",
            "--ignore-no-formats-error",
        ]
        # 僅探測檔名與中繼資料時，跳過 YouTube HLS/DASH 串流清單解析以加速 2~3 倍
        if "youtube.com" in url.lower() or "youtu.be" in url.lower():
            cmd.extend(["--extractor-args", "youtube:skip=hls,dash"])
        if eff_b:
            cmd.extend(["--cookies-from-browser", eff_b])
        elif eff_ck is not None:
            cmd.extend(["--cookies", str(eff_ck)])
        cmd.extend(["--", url])
        return subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_build_tool_subprocess_env(),
            timeout=timeout_sec,
            **_win_no_window_kwargs(),
        )

    # 效能最佳化：若為 CDP 專屬瀏覽器但目前沒有熱快取、且目標為一般公開可讀網站（非抖音／IG／微博），
    # 先以公開模式直接探測（省去背景冷啟動無頭 Chrome 的 3~5 秒），僅於失敗時才喚起 CDP 認證重試
    low_u = url.lower()
    always_auth_site = any(d in low_u for d in ("douyin.com", "instagram.com", "weibo.com", "weibo.cn", "facebook.com"))
    cdp_warm = False
    if is_cdp_browser_mode(cookies_from_browser):
        prefer_cdp = "edge" if "edge" in (cookies_from_browser or "").lower() else "chrome"
        cdp_warm = has_warm_cdp_cookie_cache(prefer_cdp)

    proc: Optional[subprocess.CompletedProcess] = None
    if is_cdp_browser_mode(cookies_from_browser) and (not cdp_warm) and (not always_auth_site):
        proc = _run_probe_cmd(None, None)

    if proc is None or proc.returncode != 0 or not (proc.stdout or "").strip():
        with resolve_browser_auth(cookies_from_browser, cookies_path) as (eff_browser, eff_ck_path):
            has_auth = bool(eff_browser or eff_ck_path)
            if has_auth or proc is None:
                proc = _run_probe_cmd(eff_browser, eff_ck_path)
                if proc.returncode != 0 and has_auth:
                    low_err = (proc.stderr or "").lower()
                    if not any(m in low_err for m in _AUTH_REQUIRED_MARKERS):
                        proc = _run_probe_cmd(None, None)

    if proc.returncode != 0 or not (proc.stdout or "").strip():
        # 1. 免登入公開解析備援（陸抖行動分享頁 / IG 公開嵌入頁 / FB 公開頁）
        pub_info = probe_public_social_video(url)
        if pub_info is not None:
            p_title = str(pub_info.get("title") or "video").strip()
            p_folder = sanitize_download_title(p_title) or "video"
            return {
                "title": p_title,
                "uploader": str(pub_info.get("uploader") or "公開影片"),
                "duration_sec": int(pub_info.get("duration_sec") or 0),
                "filesize_bytes": 0,
                "is_live": False,
                "video_id": "",
                "upload_mmdd": datetime.now().strftime("%m%d"),
                "expected_folder": p_folder,
                "expected_filename": f"{p_folder}.mp4",
            }
        # 2. 陸抖匿名訪客 Cookie 備援（免登入帳號，背景領取訪客 Cookie 重試 yt-dlp）
        if is_douyin_url(url):
            guest_ck = fetch_guest_cookies_via_cdp(url, cache_key="douyin")
            if guest_ck:
                with _temp_guest_cookie_file(guest_ck) as tmp_g:
                    proc = _run_probe_cmd(None, tmp_g)
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            html_meta = _probe_html_page_metadata(url, download_dir)
            if html_meta is not None:
                return html_meta
            err_tail = (proc.stderr or "").strip().splitlines()
            msg = _sanitize_bot_error_text(err_tail[-1] if err_tail else "", max_len=240) or "無法取得影片資訊"
            raise RuntimeError(tr_log(f"探測影片資訊失敗：{msg}"))

    # 取最後一行合法 JSON（避免偶發前置輸出干擾）
    info_data: dict[str, Any] = {}
    for line in reversed(proc.stdout.splitlines()):
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            info_data = json.loads(s)
            break
    if not info_data:
        raise RuntimeError(tr_log("探測直播資訊失敗：yt-dlp 未回傳有效的 JSON 資料。"))

    title = str(info_data.get("title", "")).strip() or "未命名直播"
    uploader = str(info_data.get("uploader") or info_data.get("channel") or "").strip()
    duration_sec = int(info_data.get("duration") or 0)
    filesize_bytes = int(info_data.get("filesize") or info_data.get("filesize_approx") or 0)
    cur_vid = str(info_data.get("id", "")).strip() or extract_video_id(url) or ""
    mmdd = extract_mmdd_from_info(info_data)
    safe_title = sanitize_download_title(title) if title else ""
    base_name = safe_title or cur_vid or "vod"
    expected_folder = resolve_unique_vod_name(Path(download_dir), base_name, cur_vid=cur_vid, mmdd=mmdd)

    return {
        "title": title,
        "uploader": uploader,
        "duration_sec": duration_sec,
        "filesize_bytes": filesize_bytes,
        "is_live": bool(info_data.get("is_live")),
        "video_id": cur_vid,
        "upload_mmdd": mmdd,
        "expected_folder": expected_folder,
        "expected_filename": f"{expected_folder}.mp4",
    }


def download_missing_vod_assets(
    url: str,
    existing: dict[str, Any],
    cookies_from_browser: Optional[str] = None,
    cookies_path: Optional[str | Path] = None,
    cancel_token: Optional[DownloadCancelToken] = None,
    log: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
) -> dict[str, Any]:
    """
    當本機已下載過同網址但「有缺其中之一（缺原片或缺彈幕）」時，
    僅自動補下載缺少的那一項並歸檔至原資料夾，絕不重下已存在的檔案。
    """
    _assert_network_allowed()
    result = dict(existing)
    folder_name = str(result.get("folder_name") or "").strip()
    folder_path = Path(result["folder_path"]) if result.get("folder_path") else None
    if not folder_path or not folder_path.is_dir():
        return result

    missing_video = bool(result.get("missing_video"))
    missing_chat = bool(result.get("missing_chat"))
    if not missing_video and not missing_chat:
        return result

    yt_dlp_bin = _get_yt_dlp_bin()
    with contextlib.ExitStack() as stack:
        eff_browser, eff_cookies = stack.enter_context(resolve_browser_auth(cookies_from_browser, cookies_path, log=log))
        browser_name = eff_browser or ""
        has_file_cookies = bool(eff_cookies and eff_cookies.is_file())
        cookies_path = eff_cookies
        has_auth = bool(browser_name or has_file_cookies)

        def _auth_args(use_auth: bool) -> List[str]:
            if not use_auth:
                return []
            if browser_name:
                return ["--cookies-from-browser", browser_name]
            if has_file_cookies and cookies_path is not None:
                return ["--cookies", str(cookies_path)]
            return []

        # 1. 若缺原始影片，只補下載影片（不動既有彈幕）
        if missing_video:
            target_mp4 = folder_path / f"{folder_name}.mp4"
            if log:
                log(tr_log(f"[自動補齊] 偵測到「{folder_name}」缺少原始影片，開始自動補下載原片..."))
            if progress_cb:
                progress_cb(5.0, tr_log("自動補下載缺少的原始影片..."))

            got_unmuted = False
            if is_twitch_vod_url(url):
                got_unmuted = try_download_twitch_unmuted(
                    url=url,
                    output_mp4=target_mp4,
                    cookies_from_browser=browser_name or None,
                    cookies_path=cookies_path,
                    cancel_token=cancel_token,
                    log=log,
                    progress_cb=progress_cb,
                )

            if not got_unmuted:
                tmp_prefix = f"_patch_v_{int(time.time())}"
                out_tpl = str(folder_path / f"{tmp_prefix}.%(ext)s")

                def _run_vid(use_auth: bool) -> int:
                    if cancel_token is not None and cancel_token.is_cancelled():
                        raise DownloadCancelledError("使用者已中途停止下載。")
                    cmd = [
                        yt_dlp_bin,
                        *_get_js_runtime_args(),
                        "--newline",
                        "--ignore-errors",
                        "--concurrent-fragments", "8",
                        "-f", "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
                        "--merge-output-format", "mp4",
                        "-o", out_tpl,
                        *_auth_args(use_auth),
                        "--",
                        url,
                    ]
                    proc = subprocess.Popen(
                        cmd,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        env=_build_tool_subprocess_env(),
                        **_win_no_window_kwargs(),
                    )
                    if cancel_token is not None:
                        cancel_token.register_proc(proc)
                    try:
                        assert proc.stdout is not None
                        for raw_line in proc.stdout:
                            if cancel_token is not None and cancel_token.is_cancelled():
                                break
                            line = raw_line.strip()
                            if not line:
                                continue
                            if progress_cb:
                                m = _YTDLP_PCT_RE.search(line)
                                if m:
                                    pct = float(m.group(1))
                                    progress_cb(pct, tr_log(f"自動補下載原片... {pct:.1f}%"))
                        rc_val = _finish_proc_safely(proc, wait_timeout=15.0)
                        return int(rc_val) if rc_val is not None else -1
                    except Exception:
                        if proc.poll() is None:
                            DownloadCancelToken._kill_proc(proc, graceful=False)
                        _finish_proc_safely(proc, wait_timeout=5.0)
                        raise
                    finally:
                        if cancel_token is not None:
                            cancel_token.unregister_proc(proc)

                rc = _run_vid(use_auth=has_auth)
                if cancel_token is not None and cancel_token.is_cancelled():
                    raise DownloadCancelledError("使用者已中途停止下載。")
                if rc != 0 and has_auth:
                    rc = _run_vid(use_auth=False)
                if cancel_token is not None and cancel_token.is_cancelled():
                    raise DownloadCancelledError("使用者已中途停止下載。")

                dl_mp4 = next(folder_path.glob(f"{tmp_prefix}*.mp4"), None)
                if dl_mp4 and dl_mp4.is_file():
                    # 嚴禁刪除或覆寫資料夾內既有影片／側錄檔；若目標已存在則自動產生不覆蓋的唯一檔名
                    final_target = _resolve_non_overwriting_video_target(
                        folder_path,
                        folder_name,
                        dl_mp4.suffix or ".mp4",
                        suffix_tag="_vod",
                    )
                    dl_mp4.replace(final_target)
                    target_mp4 = final_target

            if target_mp4.is_file() and target_mp4.stat().st_size > 0:
                result["video"] = target_mp4
                result["missing_video"] = False
                if log:
                    log(tr_log(f"[自動補齊] 已成功補齊原始影片：{target_mp4.name}"))

        # 2. 若缺彈幕檔，只補抓彈幕（順便補 CC 字幕，完全不重下影片）
        if missing_chat:
            if log:
                log(tr_log(f"[自動補齊] 偵測到「{folder_name}」缺少彈幕檔，開始自動補抓彈幕..."))
            if progress_cb:
                progress_cb(60.0, tr_log("自動補抓缺少的彈幕檔..."))

            chat_out: Optional[Path] = None
            if is_twitch_vod_url(url):
                chat_out = download_twitch_chat(
                    url=url,
                    output_path=folder_path / f"{folder_name}.twitch_chat.jsonl",
                    log=log,
                )
            else:
                tmp_prefix = f"_patch_c_{int(time.time())}"
                out_tpl = str(folder_path / f"{tmp_prefix}.%(ext)s")

                def _run_chat(use_auth: bool) -> int:
                    cmd = [
                        yt_dlp_bin,
                        *_get_js_runtime_args(),
                        "--skip-download",
                        "--ignore-errors",
                        "--write-subs",
                        "--sub-langs", "live_chat,danmaku,zh-Hant,zh-TW,zh,ja,en",
                        "-o", out_tpl,
                        *_auth_args(use_auth),
                        "--",
                        url,
                    ]
                    try:
                        proc = _run_subprocess_cancellable(
                            cmd,
                            cancel_token=cancel_token,
                            timeout=300.0,
                        )
                        return proc.returncode
                    except subprocess.TimeoutExpired:
                        return -1

                rc = _run_chat(use_auth=has_auth)
                if rc != 0 and has_auth:
                    _run_chat(use_auth=False)

                dl_chat = (
                    next(folder_path.glob(f"{tmp_prefix}*.live_chat.json"), None)
                    or next(folder_path.glob(f"{tmp_prefix}*.danmaku.xml"), None)
                    or next(folder_path.glob(f"{tmp_prefix}*.xml"), None)
                )
                if dl_chat and dl_chat.is_file():
                    if dl_chat.name.endswith(".live_chat.json"):
                        ext = ".live_chat.json"
                    elif dl_chat.name.endswith(".danmaku.xml"):
                        ext = ".danmaku.xml"
                    else:
                        ext = dl_chat.suffix
                    dst_chat = folder_path / f"{folder_name}{ext}"
                    if dst_chat.is_file():
                        dst_chat.unlink()
                    dl_chat.replace(dst_chat)
                    chat_out = dst_chat

                # 若順手補抓到 CC 字幕也一併歸檔
                if not result.get("subtitle"):
                    sub_cands = list(folder_path.glob(f"{tmp_prefix}*.vtt")) + list(folder_path.glob(f"{tmp_prefix}*.srt"))
                    if sub_cands:
                        src_sub = sub_cands[0]
                        sub_suffix = src_sub.name[len(tmp_prefix) :]
                        dst_sub = folder_path / f"{folder_name}{sub_suffix}"
                        if dst_sub.is_file():
                            dst_sub.unlink()
                        src_sub.replace(dst_sub)
                        result["subtitle"] = dst_sub
                    for leftover in list(folder_path.glob(f"{tmp_prefix}*")):
                        try:
                            if leftover.is_file():
                                leftover.unlink()
                        except Exception:
                            pass

            if chat_out and chat_out.is_file():
                result["chat"] = chat_out
                result["missing_chat"] = False
                if log:
                    log(tr_log(f"[自動補齊] 已成功補齊彈幕檔：{chat_out.name}"))
            elif log:
                log(tr_log("[自動補齊] 此直播來源目前沒有可用的重播彈幕檔，後續將自動以音軌突波備援。"))

    if result.get("video") and not result.get("missing_video"):
        cleanup_vod_audio_fallback(
            result.get("folder_path") or folder_path,
            folder_name,
            log=log,
        )

    if progress_cb:
        progress_cb(100.0, tr_log("缺檔自動補齊完成！"))
    return result


def _fmt_hhmmss_compact(sec: int) -> str:
    s = max(0, int(sec))
    m, r = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}{m:02d}{r:02d}"


def _fmt_time_compact(sec: int, use_6digit: bool = False) -> str:
    """依是否超過 1 小時自動回傳 6 碼 HHMMSS 或 4 碼 MMSS"""
    s = max(0, int(sec))
    if use_6digit or s >= 3600:
        return _fmt_hhmmss_compact(s)
    m, r = divmod(s, 60)
    return f"{m:02d}{r:02d}"


def format_range_prefix(
    start_sec: Optional[int],
    end_sec: Optional[int],
    video_duration_sec: Optional[int] = None,
) -> str:
    """
    產出時間軸前綴：
    - 影片長度未滿 1 小時且範圍皆未滿 1 小時：4 碼 MMSS（例 (0030-0100)、(0000-0100)、(0030-END)）
    - 影片長度達 1 小時以上（或任一端點 >= 3600 秒）：6 碼 HHMMSS（例 (000030-010230)）
    - 未設範圍回傳空字串
    """
    if start_sec is None and end_sec is None:
        return ""
    use_6digit = (
        (video_duration_sec is not None and video_duration_sec >= 3600)
        or ((start_sec or 0) >= 3600)
        or ((end_sec or 0) >= 3600)
    )
    s_tag = _fmt_time_compact(start_sec or 0, use_6digit=use_6digit)
    e_tag = _fmt_time_compact(end_sec, use_6digit=use_6digit) if end_sec is not None else "END"
    return f"({s_tag}-{e_tag})"


def format_merged_range_prefix(
    segments: List[tuple[Optional[int], Optional[int]]],
    video_duration_sec: Optional[int] = None,
    compound_index: int = 1,
) -> str:
    """產出多段合併輸出的檔名前綴：第 1 個為 (複合)，之後依序為 (複合2)、(複合3)..."""
    if not segments:
        return ""
    if len(segments) == 1:
        return format_range_prefix(segments[0][0], segments[0][1], video_duration_sec=video_duration_sec)
    return "(複合)" if compound_index <= 1 else f"(複合{compound_index})"


def find_overlapping_segments(
    segments: List[tuple[Optional[int], Optional[int]]],
) -> List[tuple[int, int, tuple[Optional[int], Optional[int]], tuple[Optional[int], Optional[int]]]]:
    """
    檢查複數時間軸分段是否存在重複或重疊（相鄰端點如 0030-0100 與 0100-0200 不算重疊）。
    回傳 [(1-based idx_a, 1-based idx_b, seg_a, seg_b), ...]
    """
    overlaps: List[tuple[int, int, tuple[Optional[int], Optional[int]], tuple[Optional[int], Optional[int]]]] = []
    inf_end = float("inf")
    n = len(segments)
    for i in range(n):
        s1 = float(segments[i][0] or 0)
        e1 = float(segments[i][1]) if segments[i][1] is not None else inf_end
        for j in range(i + 1, n):
            s2 = float(segments[j][0] or 0)
            e2 = float(segments[j][1]) if segments[j][1] is not None else inf_end
            if s1 < e2 and s2 < e1:
                overlaps.append((i + 1, j + 1, segments[i], segments[j]))
    return overlaps


def merge_overlapping_segments(
    segments: List[tuple[Optional[int], Optional[int]]],
) -> List[tuple[Optional[int], Optional[int]]]:
    """將重疊或相鄰的時間軸分段合併為不重複的有序片段清單（刪除重複時段以平順銜接）"""
    if not segments:
        return []
    ordered = sorted(segments, key=lambda x: (x[0] or 0, float("inf") if x[1] is None else x[1]))
    merged: List[tuple[Optional[int], Optional[int]]] = [ordered[0]]
    for s_val, e_val in ordered[1:]:
        cur_s = s_val or 0
        prev_s, prev_e = merged[-1]
        if prev_e is None:
            continue
        if cur_s <= prev_e:
            new_e = None if e_val is None else max(prev_e, e_val)
            merged[-1] = (prev_s, new_e)
        else:
            merged.append((s_val, e_val))
    return merged


def check_segments_exceed_duration(
    segments: List[tuple[Optional[int], Optional[int]]],
    video_duration_sec: Optional[int],
) -> tuple[List[tuple[int, tuple[Optional[int], Optional[int]]]], List[tuple[int, tuple[Optional[int], Optional[int]]]]]:
    """
    檢查分段時間是否超過影片總長度：
    回傳 (start_exceeded, end_exceeded)
    - start_exceeded: 開始時間 >= 影片總長度的分段 [(1-based idx, seg), ...]
    - end_exceeded: 開始時間正常但結束時間 > 影片總長度的分段 [(1-based idx, seg), ...]
    """
    if not segments or not video_duration_sec or video_duration_sec <= 0:
        return [], []
    start_bad: List[tuple[int, tuple[Optional[int], Optional[int]]]] = []
    end_bad: List[tuple[int, tuple[Optional[int], Optional[int]]]] = []
    for idx, seg in enumerate(segments, start=1):
        s_val = seg[0] or 0
        e_val = seg[1]
        if s_val >= video_duration_sec:
            start_bad.append((idx, seg))
        elif e_val is not None and e_val > video_duration_sec:
            end_bad.append((idx, seg))
    return start_bad, end_bad


def _check_av_duration_ok(fpath: Path) -> tuple[bool, float, float]:
    """用 ffprobe 檢查 MP4 的影像與音訊長度是否一致，偵測遠端串流音軌提早截斷"""
    try:
        out = subprocess.check_output(
            [
                get_ffprobe_bin(), "-v", "error",
                "-show_entries", "stream=codec_type,duration",
                "-of", "json", str(fpath),
            ],
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_build_tool_subprocess_env(),
            timeout=10,
            **_win_no_window_kwargs(),
        )
        data = json.loads(out or "{}")
        v_dur = 0.0
        a_dur = 0.0
        has_audio = False
        for st in data.get("streams") or []:
            ctype = st.get("codec_type")
            dur = float(st.get("duration") or 0.0)
            if ctype == "video":
                v_dur = max(v_dur, dur)
            elif ctype == "audio":
                has_audio = True
                a_dur = max(a_dur, dur)
        if v_dur > 5.0 and has_audio and a_dur > 0.0 and a_dur < v_dur - 3.0:
            return False, v_dur, a_dur
        return True, v_dur, a_dur
    except Exception as exc:
        import logging

        logging.getLogger("vtpulse").warning("[警告] ffprobe 音畫時長檢查異常（%s）：%s", fpath.name, exc)
        return True, 0.0, 0.0


def _local_ffmpeg_cut(
    src_file: Path,
    dst_file: Path,
    start_sec: Optional[int],
    end_sec: Optional[int],
    audio_only: bool = False,
    cancel_token: Optional[DownloadCancelToken] = None,
) -> bool:
    """從已完整下載的本機影片無損裁切指定時間段（保證音畫完整對齊）"""
    cmd = [get_ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "warning"]
    if start_sec is not None and start_sec > 0:
        cmd.extend(["-ss", str(int(start_sec))])
    cmd.extend(["-i", str(src_file)])
    if end_sec is not None:
        dur = max(1, int(end_sec) - max(0, int(start_sec or 0)))
        cmd.extend(["-t", str(dur)])
    cmd.extend(["-c", "copy"])
    if not audio_only:
        cmd.extend(["-movflags", "+faststart"])
    cmd.append(str(dst_file))
    try:
        proc = _run_subprocess_cancellable(cmd, cancel_token=cancel_token, timeout=600.0)
    except subprocess.TimeoutExpired:
        return False
    return proc.returncode == 0 and dst_file.is_file() and dst_file.stat().st_size > 0


def concat_media_segments(
    segment_files: List[Path],
    output_path: Path,
    audio_only: bool = False,
    cancel_token: Optional[DownloadCancelToken] = None,
    log: Optional[Callable[[str], None]] = None,
) -> Path:
    """使用 FFmpeg concat 將多段已下載的影音片段依序合併為單一檔案（優先無損 -c copy，失敗自動重編碼保底）"""
    if not segment_files:
        raise RuntimeError(tr_log("沒有可合併的片段檔案。"))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    list_file = segment_files[0].parent / f"concat_{uuid.uuid4().hex[:8]}.txt"
    lines = []
    for f in segment_files:
        escaped = str(f.resolve()).replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
    list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _run_ffmpeg(cmd: List[str]) -> tuple[int, str]:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_build_tool_subprocess_env(),
            **_win_no_window_kwargs(),
        )
        if cancel_token is not None:
            cancel_token.register_proc(proc)
        try:
            out, _ = proc.communicate(timeout=1800)
            return proc.returncode, out or ""
        except subprocess.TimeoutExpired:
            DownloadCancelToken._kill_proc(proc, graceful=False)
            try:
                proc.communicate(timeout=5)
            except Exception:
                pass
            return -1, "FFmpeg 合併逾時"
        except Exception:
            if proc.poll() is None:
                DownloadCancelToken._kill_proc(proc, graceful=False)
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
            raise
        finally:
            if cancel_token is not None:
                cancel_token.unregister_proc(proc)

    try:
        copy_cmd = [
            get_ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "warning",
            "-f", "concat", "-safe", "0", "-i", str(list_file),
            "-c", "copy",
        ]
        if not audio_only:
            copy_cmd.extend(["-movflags", "+faststart"])
        copy_cmd.append(str(output_path))
        rc, out_txt = _run_ffmpeg(copy_cmd)
        if cancel_token is not None and cancel_token.is_cancelled():
            raise DownloadCancelledError("使用者已中途停止合併。")
        if rc == 0 and output_path.is_file() and output_path.stat().st_size > 0:
            return output_path

        if log:
            log(tr_log("[多段合併] 無損串接不相容，自動改用相容模式重新編碼合併..."))
        enc_name, enc_args, enc_label = (
            ("libmp3lame", ["-c:a", "libmp3lame", "-q:a", "2"], "MP3")
            if audio_only
            else detect_best_h264_encoder(log=log)
        )
        reenc_cmd = [
            get_ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "warning",
            "-f", "concat", "-safe", "0", "-i", str(list_file),
        ]
        if audio_only:
            reenc_cmd.extend(enc_args)
        else:
            reenc_cmd.extend([
                *enc_args,
                "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
            ])
        reenc_cmd.append(str(output_path))
        rc2, out_txt2 = _run_ffmpeg(reenc_cmd)
        if cancel_token is not None and cancel_token.is_cancelled():
            raise DownloadCancelledError("使用者已中途停止合併。")
        # 若硬體編碼器對特定色彩格式片源不相容，自動無縫退回 CPU libx264 保底
        if (not audio_only) and enc_name != "libx264" and (rc2 != 0 or not output_path.is_file() or output_path.stat().st_size == 0):
            if log:
                log(tr_log(f"[多段合併] {enc_label} 編碼失敗，自動退回 CPU libx264 重試..."))
            cpu_cmd = [
                get_ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "warning",
                "-f", "concat", "-safe", "0", "-i", str(list_file),
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
                str(output_path),
            ]
            rc2, out_txt2 = _run_ffmpeg(cpu_cmd)
            if cancel_token is not None and cancel_token.is_cancelled():
                raise DownloadCancelledError("使用者已中途停止合併。")
        if rc2 != 0 or not output_path.is_file() or output_path.stat().st_size == 0:
            raise RuntimeError(tr_log(f"FFmpeg 合併多段失敗：\n{(out_txt2 or out_txt)[-500:]}"))
        return output_path
    finally:
        try:
            list_file.unlink(missing_ok=True)
        except Exception:
            pass


_SUB_TS_LINE_RE = re.compile(
    r"(?P<s>(?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{3})\s*-->\s*(?P<e>(?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{3})(?P<rest>.*)"
)


def _parse_sub_ts_to_sec(ts: str) -> float:
    norm = ts.strip().replace(",", ".")
    parts = norm.split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    return 0.0


def _fmt_sub_ts(sec: float, *, comma: bool) -> str:
    s = max(0.0, float(sec))
    ms_total = int(round(s * 1000))
    ms = ms_total % 1000
    sec_total = ms_total // 1000
    h = sec_total // 3600
    m = (sec_total % 3600) // 60
    ss = sec_total % 60
    sep = "," if comma else "."
    return f"{h:02d}:{m:02d}:{ss:02d}{sep}{ms:03d}"


def detect_actual_range_start_sec(
    video_path: Optional[Path],
    start_sec: Optional[float],
    end_sec: Optional[float] = None,
    full_duration: Optional[float] = None,
    log: Optional[Callable[[str], None]] = None,
) -> float:
    """
    透過 ffprobe 實測局部下載影片的真實片長與起始 PTS，推算輸出首格對應原片的實際起點秒數：
    - 若容器有精準 Edit List（如 YouTube DASH MP4，實測誤差 0.00s），回傳 start_sec (+ 正殘餘 start_time)
    - 若容器無 Edit List 而從前一個關鍵影格多帶數秒進來（actual_dur > requested_dur + 0.35s），
      自動反推真實起點 end_sec - actual_dur，將彈幕／字幕／熱力圖／章節／NLE 偏移誤差壓在 0.5 秒內。
    """
    req_s = max(0.0, float(start_sec or 0.0))
    if not video_path or not video_path.is_file():
        return round(req_s, 3)
    try:
        fp = get_ffprobe_bin()
        c_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        proc = subprocess.run(
            [
                fp, "-v", "error",
                "-show_entries", "format=start_time,duration:stream=codec_type,start_time,duration",
                "-of", "json", str(video_path),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_build_tool_subprocess_env(),
            timeout=15,
            creationflags=c_flags,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return round(req_s, 3)
        info = json.loads(proc.stdout)
        streams = info.get("streams") or []
        v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
        fmt = info.get("format") or {}
        actual_dur = float((v_stream or {}).get("duration") or fmt.get("duration") or 0.0)
        v_start = float((v_stream or {}).get("start_time") or fmt.get("start_time") or 0.0)
        if actual_dur <= 0.0:
            return round(req_s, 3)

        actual_start = req_s
        if end_sec is not None and float(end_sec) > req_s:
            req_dur = float(end_sec) - req_s
            if actual_dur > req_dur + 0.35:
                actual_start = max(0.0, float(end_sec) - actual_dur)
            elif v_start > 0.05:
                actual_start = req_s + v_start
        elif full_duration is not None and float(full_duration) > req_s:
            req_dur = float(full_duration) - req_s
            if actual_dur > req_dur + 0.35:
                actual_start = max(0.0, float(full_duration) - actual_dur)
            elif v_start > 0.05:
                actual_start = req_s + v_start
        actual_start = round(actual_start, 3)
        if log and abs(actual_start - req_s) >= 0.1:
            log(
                tr_log(f"[實際起點校正] 請求起點 {req_s:.2f}s，實測輸出影片對應原片起點 {actual_start:.2f}s"
                f"（偏差 {actual_start - req_s:+.2f}s），所有時間軸將統一扣除 {actual_start:.2f}s。")
            )
        return actual_start
    except Exception:
        return round(req_s, 3)


def trim_and_shift_subtitle_file(
    sub_path: Path,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
    log: Optional[Callable[[str], None]] = None,
) -> int:
    """局部範圍下載時，將 .vtt / .srt 字幕檔裁切至 [start_sec, end_sec] 並減去實際起點 start_sec 對齊 00:00:00"""
    if not sub_path or not sub_path.is_file():
        return 0
    s0 = round(max(0.0, float(start_sec or 0.0)), 3)
    e0 = float(end_sec) if end_sec is not None else float("inf")
    if s0 <= 0.0 and end_sec is None:
        return 0
    is_srt = sub_path.suffix.lower() == ".srt"
    raw = sub_path.read_text(encoding="utf-8-sig", errors="replace")
    if not is_srt and "NOTE vt_range_offset=" in raw[:240]:
        return 0
    blocks = re.split(r"\r?\n\r?\n+", raw.strip())
    kept_blocks: List[str] = []
    if not is_srt:
        kept_blocks.append(f"WEBVTT\n\nNOTE vt_range_offset={s0:.3f}")
    cue_no = 0
    for blk in blocks:
        lines = blk.splitlines()
        if not lines:
            continue
        if not is_srt and lines[0].strip().upper().startswith("WEBVTT"):
            continue
        ts_idx = -1
        m_ts = None
        for i, ln in enumerate(lines):
            m = _SUB_TS_LINE_RE.match(ln.strip())
            if m:
                ts_idx = i
                m_ts = m
                break
        if ts_idx < 0 or m_ts is None:
            continue
        cs = _parse_sub_ts_to_sec(m_ts.group("s"))
        ce = _parse_sub_ts_to_sec(m_ts.group("e"))
        if ce <= s0 or cs >= e0:
            continue
        ns = max(0.0, cs - s0)
        ne = max(ns + 0.05, min(ce, e0) - s0)
        text_lines = lines[ts_idx + 1 :]
        if not any(t.strip() for t in text_lines):
            continue
        cue_no += 1
        ts_str = f"{_fmt_sub_ts(ns, comma=is_srt)} --> {_fmt_sub_ts(ne, comma=is_srt)}{m_ts.group('rest')}"
        if is_srt:
            kept_blocks.append("\n".join([str(cue_no), ts_str, *text_lines]))
        else:
            kept_blocks.append("\n".join([ts_str, *text_lines]))
    out_text = "\n\n".join(kept_blocks) + "\n"
    sub_path.write_text(out_text, encoding="utf-8")
    if log:
        log(tr_log(f"[範圍對齊] 已將字幕 {sub_path.name} 平移對齊至 00:00:00（保留 {cue_no} 句）。"))
    return cue_no


def trim_and_shift_info_heatmap(
    info_path: Path,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
    log: Optional[Callable[[str], None]] = None,
) -> int:
    """局部範圍下載時，同步將 .info.json 內的 YouTube 熱力圖（heatmap）與章節時間軸減去實際起點 start_sec 對齊 00:00:00"""
    if not info_path or not info_path.is_file():
        return 0
    s0 = round(max(0.0, float(start_sec or 0.0)), 3)
    e0 = float(end_sec) if end_sec is not None else float("inf")
    if s0 <= 0.0 and end_sec is None:
        return 0
    try:
        data = json.loads(info_path.read_text(encoding="utf-8", errors="ignore"))
        if not isinstance(data, dict):
            return 0
    except Exception:
        return 0
    # 冪等防護：已套用過局部偏移的 .info.json 絕不重複扣第二次
    if "_range_offset_sec" in data:
        return 0
    changed = False
    kept_hm = 0
    hm = data.get("heatmap")
    if isinstance(hm, list) and hm:
        new_hm = []
        for item in hm:
            if not isinstance(item, dict):
                continue
            hs = float(item.get("start_time") or 0.0)
            he = float(item.get("end_time") or 0.0)
            if he <= s0 or hs >= e0:
                continue
            ni = dict(item)
            ni["start_time"] = round(max(0.0, hs - s0), 3)
            ni["end_time"] = round(max(ni["start_time"] + 0.1, min(he, e0) - s0), 3)
            new_hm.append(ni)
        data["heatmap"] = new_hm
        kept_hm = len(new_hm)
        changed = True
    chaps = data.get("chapters")
    if isinstance(chaps, list) and chaps:
        new_ch = []
        for ch in chaps:
            if not isinstance(ch, dict):
                continue
            cs = float(ch.get("start_time") or 0.0)
            ce = float(ch.get("end_time") or 0.0)
            if ce <= s0 or cs >= e0:
                continue
            nc = dict(ch)
            nc["start_time"] = round(max(0.0, cs - s0), 3)
            nc["end_time"] = round(max(nc["start_time"] + 0.1, min(ce, e0) - s0), 3)
            new_ch.append(nc)
        data["chapters"] = new_ch
        changed = True
    if end_sec is not None:
        data["duration"] = max(1, int(end_sec - s0))
        changed = True
    elif data.get("duration"):
        data["duration"] = max(1, int(float(data["duration"]) - s0))
        changed = True
    data["_range_offset_sec"] = s0
    if changed or s0 > 0.0:
        info_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        if log and kept_hm > 0:
            log(tr_log(f"[範圍對齊] 已將 YouTube 熱力圖與章節平移對齊至 00:00:00（保留 {kept_hm} 段熱力圖）。"))
    return kept_hm


def trim_and_shift_chat_file(
    chat_path: Path,
    start_sec: Optional[int] = None,
    end_sec: Optional[int] = None,
    log: Optional[Callable[[str], None]] = None,
) -> int:
    """
    當使用「指定範圍下載」時，將彈幕檔（YouTube .live_chat.json / Twitch .twitch_chat.jsonl / B站 .danmaku.xml）
    裁切至 [start_sec, end_sec] 並把時間軸減去 start_sec 對齊至 00:00:00，讓 Rust 預篩與切出的範圍影片 100% 同步。
    回傳保留的有效彈幕筆數。
    """
    if not chat_path or not chat_path.is_file():
        return 0
    s_sec = max(0, int(start_sec or 0))
    e_sec = int(end_sec) if end_sec is not None else None
    if s_sec == 0 and e_sec is None:
        return 0

    name_low = chat_path.name.lower()
    kept = 0
    tmp_path = chat_path.with_name(chat_path.name + ".trimtmp")

    try:
        if name_low.endswith(".xml"):
            raw = chat_path.read_text(encoding="utf-8", errors="ignore")

            def _repl_d(match: re.Match) -> str:
                nonlocal kept
                p_attr = match.group(1)
                body = match.group(2)
                parts = p_attr.split(",")
                try:
                    t = float(parts[0])
                except (ValueError, IndexError):
                    return ""
                if t < s_sec or (e_sec is not None and t > e_sec):
                    return ""
                parts[0] = f"{max(0.0, t - s_sec):.3f}"
                kept += 1
                return f'<d p="{",".join(parts)}">{body}</d>'

            out_xml = re.sub(r'<d\s+p="([^"]+)">(.*?)</d>', _repl_d, raw, flags=re.DOTALL)
            tmp_path.write_text(out_xml, encoding="utf-8")
        elif name_low.endswith(".twitch_chat.jsonl"):
            with chat_path.open("r", encoding="utf-8", errors="ignore") as fin, tmp_path.open("w", encoding="utf-8") as fout:
                for line in fin:
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        obj = json.loads(s)
                    except Exception:
                        continue
                    t = obj.get("offset_sec", obj.get("time_in_seconds"))
                    if t is None:
                        continue
                    tf = float(t)
                    if tf < s_sec or (e_sec is not None and tf > e_sec):
                        continue
                    shifted = round(max(0.0, tf - s_sec), 3)
                    obj["offset_sec"] = shifted
                    if "time_in_seconds" in obj:
                        obj["time_in_seconds"] = shifted
                    fout.write(json.dumps(obj, ensure_ascii=False) + "\n")
                    kept += 1
        else:
            # YouTube .live_chat.json (JSONL)
            s_ms = s_sec * 1000
            e_ms = e_sec * 1000 if e_sec is not None else None
            with chat_path.open("r", encoding="utf-8", errors="ignore") as fin, tmp_path.open("w", encoding="utf-8") as fout:
                for line in fin:
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        obj = json.loads(s)
                    except Exception:
                        continue
                    rcia = obj.get("replayChatItemAction")
                    if not isinstance(rcia, dict):
                        continue
                    off_raw = rcia.get("videoOffsetTimeMsec")
                    if off_raw is None:
                        continue
                    try:
                        off_ms = int(float(off_raw))
                    except (ValueError, TypeError):
                        continue
                    if off_ms < s_ms or (e_ms is not None and off_ms > e_ms):
                        continue
                    rcia["videoOffsetTimeMsec"] = str(max(0, off_ms - s_ms))
                    fout.write(json.dumps(obj, ensure_ascii=False) + "\n")
                    kept += 1

        tmp_path.replace(chat_path)
        if log:
            rng_str = f"{format_seconds(s_sec)} ~ {format_seconds(e_sec) if e_sec is not None else t('range.tail')}"
            log(tr_log(f"[範圍對齊] 已將彈幕裁切並平移至指定範圍（{rng_str}），保留 {kept} 筆有效彈幕。"))
        return kept
    except Exception as exc:
        if tmp_path.is_file():
            try:
                tmp_path.unlink()
            except Exception:
                pass
        if log:
            log(tr_log(f"[警告] 彈幕範圍裁切平移失敗：{exc}"))
        return 0


def _cleanup_new_entries(root_dir: Path, before_paths: set[Path]) -> int:
    """下載被中途停止時，清除本次新產生的半截檔案／.part 暫存檔與空資料夾，恢復下載前狀態"""
    removed = 0
    if not root_dir.is_dir():
        return 0
    # 先清檔案，再由深到淺清掉空的新建資料夾
    all_now = sorted(root_dir.rglob("*"), key=lambda p: len(p.parts), reverse=True)
    for p in all_now:
        if p in before_paths:
            continue
        if _is_protected_live_recording_file(p):
            continue
        try:
            if p.is_file() or p.is_symlink():
                p.unlink()
                removed += 1
            elif p.is_dir():
                if not any(p.iterdir()):
                    p.rmdir()
        except Exception:
            pass
    return removed


def download_vod_audio_only(
    url: str,
    output_dir: str | Path,
    prefix: str = "vod",
    cookies_from_browser: Optional[str] = None,
    cookies_path: Optional[str | Path] = None,
    start_sec: Optional[int] = None,
    end_sec: Optional[int] = None,
    cancel_token: Optional[DownloadCancelToken] = None,
    log: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
) -> Optional[Path]:
    """
    免載整片模式專用：僅下載輕量純音訊檔（.m4a，4 小時約 150MB，比 8GB 影片小 40 倍），
    供無彈幕且無熱力圖時掃描全片音量突波，或無 CC 字幕時進行 Whisper 語音轉錄。
    """
    _assert_network_allowed()
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    existing_audio = find_vod_audio_fallback(out_dir, prefix, start_sec=start_sec, end_sec=end_sec)
    if existing_audio is not None:
        if log:
            from i18n import t as _t
            log(_t("log.cloud_audio_fallback_reuse", name=existing_audio.name))
        return existing_audio
    res = download_generic_video(
        url=url,
        output_dir=out_dir,
        quality_label="僅下載音訊 (MP3)",
        cookies_from_browser=cookies_from_browser,
        cookies_path=cookies_path,
        start_sec=start_sec,
        end_sec=end_sec,
        allow_playlist=False,
        custom_filename=f"{prefix}_audio",
        cancel_token=cancel_token,
        log=log,
        progress_cb=progress_cb,
    )
    f = res.get("file")
    return Path(f) if f and Path(f).is_file() else None


def cleanup_vod_audio_fallback(
    folder_path: str | Path,
    folder_name: str,
    log: Optional[Callable[[str], None]] = None,
    start_sec: Optional[int] = None,
    end_sec: Optional[int] = None,
) -> bool:
    """完整原片已可用時，刪除同場次雲端剪輯流程留下的備援音訊。"""
    folder = Path(folder_path)
    if not str(folder_name or "").strip():
        return False
    audio_paths = _vod_audio_fallback_paths(folder, folder_name, start_sec, end_sec)
    if not audio_paths:
        return False
    removed = False
    for audio_path in audio_paths:
        try:
            audio_path.unlink()
            removed = True
            if log:
                log(tr_log(f"[備援音訊清理] 同場完整影片已下載，已刪除：{audio_path.name}"))
        except OSError as exc:
            if log:
                log(tr_log(f"[備援音訊清理] 無法刪除 {audio_path.name}：{exc}"))
    return removed


def download_remote_clip_segment(
    url: str,
    output_dir: str | Path,
    start_sec: float,
    end_sec: float,
    index: int,
    title: str,
    cookies_from_browser: Optional[str] = None,
    cookies_path: Optional[str | Path] = None,
    video_duration_sec: Optional[int] = None,
    cancel_token: Optional[DownloadCancelToken] = None,
    log: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
) -> Path:
    """
    免載整片（雲端直切）專用：直接從遠端串流無損擷取指定 [start_sec, end_sec] 片段為精華 Clip，
    檔名格式與本機切片完全一致（如 01_(001551-001848)標題.mp4），並內建音軌完整度自動修復。
    """
    _assert_network_allowed()
    s_int = max(0, int(round(start_sec)))
    e_int = max(s_int + 1, int(round(end_sec)))
    s_tag = _fmt_hhmmss_compact(s_int)
    e_tag = _fmt_hhmmss_compact(e_int)
    safe_title = sanitize_download_title(title, max_len=55) or f"clip_{index:02d}"
    clip_stem = f"{index:02d}_({s_tag}-{e_tag}){safe_title}"

    res = download_generic_video(
        url=url,
        output_dir=Path(output_dir),
        quality_label="最高畫質 MP4（預設）",
        cookies_from_browser=cookies_from_browser,
        cookies_path=cookies_path,
        start_sec=s_int,
        end_sec=e_int,
        video_duration_sec=video_duration_sec,
        allow_playlist=False,
        custom_filename=clip_stem,
        cancel_token=cancel_token,
        log=log,
        progress_cb=progress_cb,
    )
    out_f = Path(res["file"])
    if not out_f.is_file():
        raise RuntimeError(tr_log(f"雲端直切未產出有效影片：{clip_stem}"))
    return out_f


_YTDLP_UNMERGED_STREAM_RE = re.compile(r"\.f\d{2,4}\.(?:mp4|m4a|webm|mkv|opus|aac)$", re.IGNORECASE)


def _is_ytdlp_unmerged_stream_file(path: Path) -> bool:
    """判斷是否為 yt-dlp 尚未合併的單軌暫存檔（如 .f299.mp4、.f140.m4a、.temp.mp4、.part、.ytdl）"""
    name = path.name.lower()
    if name.endswith((".part", ".ytdl", ".temp.mp4", ".temp.mkv", ".temp.webm")):
        return True
    return bool(_YTDLP_UNMERGED_STREAM_RE.search(path.name))


def download_vod_assets(
    url: str,
    output_dir: str | Path,
    prefix: str = "vod",
    cookies_path: Optional[str | Path] = None,
    cookies_from_browser: Optional[str] = None,
    download_video: bool = True,
    download_chat: bool = True,
    start_sec: Optional[int] = None,
    end_sec: Optional[int] = None,
    is_live_hint: Optional[bool] = None,
    live_from_start: bool = False,
    prefer_streamlink_twitch: bool = True,
    youtube_sponsorblock: bool = False,
    live_quality: str = "best",
    cancel_token: Optional[DownloadCancelToken] = None,
    log: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
) -> dict[str, Optional[Path]]:
    """
    使用 yt-dlp 下載直播影片、聊天室彈幕 (.live_chat.json) 與 CC 字幕 (.vtt/.srt)。
    若來源為正在進行中的直播，自動切換為 MKV 抗損毀串流錄製模式，並支援按停止優雅存檔。
    支援透過 --cookies-from-browser 直接讀取瀏覽器登入狀態（免存明文 cookies.txt）。
    回傳實際找到的檔案路徑字典：{"video", "chat", "subtitle", "title", "upload_mmdd", "video_id", "folder_name"}。
    """
    _assert_network_allowed()
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_template = str(out_dir / f"{prefix}.%(ext)s")

    yt_dlp_bin = _get_yt_dlp_bin()
    raw_browser = (cookies_from_browser or "").strip().lower()
    auth_label = f"瀏覽器 {raw_browser}" if raw_browser else "cookies.txt"
    section_arg = build_download_section_arg(start_sec, end_sec)

    # 偵測是否為正在進行中的直播（若呼叫端未提供提示則快速探測一次）
    is_live_stream = bool(is_live_hint) if is_live_hint is not None else _detect_is_live_stream(
        url, cookies_from_browser=cookies_from_browser, cookies_path=cookies_path
    )
    live_record_mode = bool(is_live_stream and download_video and not section_arg)
    live_range_mode = bool(is_live_stream and download_video and section_arg)

    if live_record_mode:
        if log:
            log(tr_log("偵測到正在進行中的直播，已切換為抗損毀串流錄製模式（MKV），可隨時按停止安全存檔。"))
        if cancel_token is not None:
            cancel_token.set_graceful_live(True)
    elif live_range_mode:
        if log:
            log(_LIVE_RANGE_UNSUPPORTED_MSG)
        raise LiveRangeBlockedError(_LIVE_RANGE_UNSUPPORTED_MSG)

    with resolve_browser_auth(cookies_from_browser, cookies_path, log=log) as (eff_browser, eff_cookies):
        browser_name = eff_browser or ""
        has_file_cookies = bool(eff_cookies and eff_cookies.is_file())
        eff_ck = eff_cookies
        has_auth = bool(browser_name or has_file_cookies)

        def _run_yt_dlp(use_auth: bool, use_live_from_start: bool = False) -> tuple[int, str]:
            cmd = [
                yt_dlp_bin,
                *_get_js_runtime_args(),
                "--encoding", "utf-8",
                "--newline",
                "--ignore-errors",
                "--continue",
                "--retries", "10",
                "--fragment-retries", "10",
                "--retry-sleep", "fragment:exp=1:10",
                "--file-access-retries", "5",
                "--write-info-json",
            ]
            if download_chat and not live_record_mode:
                cmd.extend([
                    "--write-subs",
                    "--sub-langs", "live_chat,danmaku,zh-Hant,zh-TW,zh,ja,en",
                ])
            cmd.extend(["-o", out_template])
            if download_video:
                if live_record_mode:
                    # 直播即時側錄：移除 --concurrent-fragments 採循序穩定串流，啟用 --hls-use-mpegts 與 MKV 抗損毀容器
                    cmd.extend([
                        "-f", get_ytdlp_live_format_spec(live_quality),
                        "--hls-use-mpegts",
                        "--merge-output-format", "mkv",
                        "--remux-video", "mkv",
                    ])
                    if use_live_from_start:
                        cmd.append("--live-from-start")
                else:
                    if not live_range_mode:
                        cmd.extend(["--concurrent-fragments", "4"])
                    cmd.extend([
                        "-f", "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
                        "--merge-output-format", "mp4",
                    ])
                    if live_range_mode and use_live_from_start:
                        cmd.append("--live-from-start")
                    if section_arg:
                        # 使用無損串流裁切（不加 --force-keyframes-at-cuts），避免 CPU 重編碼過慢導致遠端音軌逾時中斷
                        cmd.extend(["--download-sections", section_arg])
                    if youtube_sponsorblock and (not is_live_stream) and is_youtube_url(url):
                        cmd.extend(["--sponsorblock-remove", "sponsor,selfpromo,interaction"])
            else:
                cmd.append("--skip-download")
            if use_auth:
                if browser_name:
                    cmd.extend(["--cookies-from-browser", browser_name])
                elif has_file_cookies and eff_ck is not None:
                    cmd.extend(["--cookies", str(eff_ck)])
            cmd.extend(["--", url])

            popen_kw = _live_popen_kwargs() if live_record_mode else _win_no_window_kwargs()
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE if live_record_mode else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=_build_tool_subprocess_env(),
                **popen_kw,
            )
            if cancel_token is not None:
                cancel_token.register_proc(proc)
            output_lines: List[str] = []
            try:
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    if cancel_token is not None and cancel_token.is_cancelled():
                        break
                    line = raw_line.strip()
                    if not line:
                        continue
                    output_lines.append(line)
                    if progress_cb:
                        if live_record_mode:
                            progress_cb(-1.0, tr_log("🔴 直播即時側錄中（MKV，按停止即可安全存檔）..."))
                        else:
                            m = _YTDLP_PCT_RE.search(line)
                            if m:
                                pct = float(m.group(1))
                                progress_cb(pct, tr_log(f"下載中... {pct:.1f}%"))
                            elif "[Merger]" in line:
                                progress_cb(99.0, tr_log("正在合併影片與音訊..."))
                if live_record_mode and cancel_token is not None and cancel_token.is_cancelled():
                    # 直播側錄手動停止：不搶先關 stdin／stdout，先等待 _kill_proc 完成優雅送 'q'/CTRL_BREAK 與寫尾
                    cancel_token.wait_cancel_settled(timeout=8.0)
                    if proc.poll() is None:
                        DownloadCancelToken._kill_proc(proc, graceful=True)
                _finish_proc_safely(proc, wait_timeout=10.0)
            except Exception:
                if proc.poll() is None:
                    DownloadCancelToken._kill_proc(proc, graceful=False)
                _finish_proc_safely(proc, wait_timeout=5.0)
                raise
            finally:
                if cancel_token is not None:
                    cancel_token.unregister_proc(proc)
            return proc.returncode if proc.returncode is not None else -1, "\n".join(output_lines)

        if cancel_token is not None and cancel_token.is_cancelled():
            raise DownloadCancelledError("使用者已中途停止下載。")

        if progress_cb:
            progress_cb(
                0.0,
                tr_log("🔴 準備開始直播即時側錄（MKV）..." if live_record_mode else "準備透過 yt-dlp 下載..."),
            )

        # 若為 Twitch VOD 且需要下載影片，優先比照 TwitchLink 嘗試抓取未靜音原始檔
        unmuted_mp4_ready = False
        if download_video and not is_live_stream and is_twitch_vod_url(url):
            unmuted_target = out_dir / f"{prefix}.mp4"
            unmuted_mp4_ready = try_download_twitch_unmuted(
                url=url,
                output_mp4=unmuted_target,
                cookies_from_browser=browser_name or None,
                cookies_path=eff_ck,
                start_sec=start_sec,
                end_sec=end_sec,
                cancel_token=cancel_token,
                log=log,
                progress_cb=progress_cb,
            )
            if unmuted_mp4_ready:
                download_video = False  # 影片已抓好未靜音原檔，yt-dlp 只需補抓 .info.json 與字幕

        want_from_start = bool((live_record_mode and live_from_start) or live_range_mode)
        streamlink_handled = False
        returncode = 1
        combined_output = ""
        if live_record_mode and prefer_streamlink_twitch and is_twitch_live_channel_url(url):
            sl_exe = find_streamlink_executable()
            if sl_exe:
                sl_part = out_dir / f"{prefix}.mkv.part"
                sl_rc, sl_err, sl_saved = record_twitch_live_with_streamlink(
                    url=url,
                    target_part_path=sl_part,
                    streamlink_bin=sl_exe,
                    live_quality=live_quality,
                    cancel_token=cancel_token,
                    log=log,
                    progress_cb=progress_cb,
                )
                if sl_saved is not None and sl_saved.is_file():
                    returncode = 0
                    combined_output = sl_err
                    streamlink_handled = True
                elif cancel_token is not None and cancel_token.is_cancelled():
                    raise DownloadCancelledError("⏹ 已手動停止直播側錄（尚未寫入有效影音內容）。")
                else:
                    if log:
                        from i18n import t as _t
                        raw_reason = sl_err.strip().splitlines()[-1][:160] if sl_err.strip() else f"exit={sl_rc}"
                        reason = _sanitize_bot_error_text(raw_reason, max_len=160) or f"exit={sl_rc}"
                        log(_t("log.streamlink_fallback_ytdlp", reason=reason))

        if not streamlink_handled:
            returncode, combined_output = _run_yt_dlp(use_auth=has_auth, use_live_from_start=want_from_start)

        # 若直播側錄開啟 --live-from-start 失敗（且非使用者停止），自動退回從當前進度錄製
        if (not streamlink_handled) and live_record_mode and live_from_start and returncode != 0 and not (cancel_token and cancel_token.is_cancelled()):
            if log:
                log(tr_log("[直播側錄] 此直播不支援從開台起點錄製（--live-from-start），自動改從目前進度開始錄製..."))
            returncode, combined_output = _run_yt_dlp(use_auth=has_auth, use_live_from_start=False)

        # 直播中按區間下載失敗防呆：不進行無效重試，直接回報明確提示
        if live_range_mode and returncode != 0 and not (cancel_token and cancel_token.is_cancelled()):
            if log:
                log(_LIVE_RANGE_UNSUPPORTED_MSG)
            raise RuntimeError(_LIVE_RANGE_UNSUPPORTED_MSG)

        live_stopped_saved = False
        if cancel_token is not None and cancel_token.is_cancelled():
            if streamlink_handled and sl_saved is not None and sl_saved.is_file():
                live_stopped_saved = True
                returncode = 0
                if log:
                    log(tr_log(f"⏹ 已手動停止直播側錄，影片已安全存檔：{sl_saved.name}"))
            elif live_record_mode or cancel_token.is_graceful_live:
                # 嚴禁在檢查與還原 .mkv.part 前清除暫存檔！先檢查 >512KB 且具有效影音串流之檔案並轉正
                recorded_cands = sorted(
                    [p for p in out_dir.glob(f"{prefix}*") if p.is_file() and p.name.lower().endswith((".mkv", ".ts", ".mp4", ".mkv.part", ".ts.part", ".mp4.part"))],
                    key=lambda p: p.stat().st_size if p.exists() else 0,
                    reverse=True,
                )
                saved_live = _finalize_live_recorded_part_file(
                    recorded_cands, log=log, manual_stop=bool(cancel_token and cancel_token.user_stopped)
                )
                if saved_live is not None and saved_live.is_file() and saved_live.stat().st_size > _LIVE_MIN_VALID_BYTES:
                    live_stopped_saved = True
                    returncode = 0
                    if log:
                        log(tr_log(f"⏹ 已手動停止直播側錄，影片已安全存檔：{saved_live.name}"))
                else:
                    _cleanup_invalid_live_part_files(
                        recorded_cands,
                        extra_files=[p for p in out_dir.glob(f"{prefix}*") if p.is_file() and p.name.lower().endswith((".part", ".ytdl"))],
                        manual_stop=cancel_token.user_stopped,
                    )
                    raise DownloadCancelledError("⏹ 已手動停止直播側錄（尚未寫入有效影音內容）。")
            elif cancel_token.is_paused_for_live:
                raise DownloadPausedForLiveError("已暫停 VOD 下載（保留 .part／.ytdl 斷點進度），等待直播側錄完成後自動續傳。")
            else:
                for leftover in list(out_dir.glob(f"{prefix}*")):
                    try:
                        if leftover.is_file() and not _is_protected_live_recording_file(leftover):
                            leftover.unlink()
                    except Exception:
                        pass
                raise DownloadCancelledError("使用者已中途停止下載，暫存檔已自動清除。")

        # 若帶入登入憑證失敗：先區分是否為「找不到瀏覽器」「瀏覽器鎖檔」或「會限/私人權限不足」，避免誤覆蓋真正錯誤
        if returncode != 0 and has_auth and not live_range_mode and not live_stopped_saved:
            low_out = combined_output.lower()
            if browser_name and any(m in low_out for m in _BROWSER_NOT_FOUND_MARKERS):
                if log:
                    log(tr_log(f"[yt-dlp] 找不到 {browser_name} 的瀏覽器設定檔，請確認已安裝並開啟過 {browser_name}。"))
            elif browser_name and any(m in low_out for m in _BROWSER_LOCK_MARKERS):
                if log:
                    log(
                        tr_log(f"[yt-dlp] 無法讀取 {browser_name} 登入憑證（Chrome/Edge 在 Windows 常受系統加密限制），"
                        "建議於選單改選「chrome（專屬登入）」並點「登入帳號」。")
                    )
            elif any(m in low_out for m in _AUTH_REQUIRED_MARKERS):
                if log:
                    log(
                        tr_log(f"[yt-dlp] 此影片需要會限或私人權限，但目前 {auth_label} 尚未登入、憑證已過期，"
                        "或該帳號沒有此頻道的會員／觀看權限。")
                    )
            else:
                if log:
                    first_tail = "\n".join(
                        _sanitize_bot_error_text(ln, max_len=240)
                        for ln in combined_output.strip().splitlines()[-5:]
                    )
                    log(tr_log(f"[yt-dlp] 帶入 {auth_label} 下載失敗：\n{first_tail}\n改為不帶登入憑證自動重試..."))
                if progress_cb:
                    progress_cb(0.0, tr_log("不帶登入憑證自動重試下載中..."))
                returncode, combined_output = _run_yt_dlp(use_auth=False, use_live_from_start=False)

    if log and combined_output.strip():
        from progress_utils import filter_ytdlp_tail_lines

        tail = filter_ytdlp_tail_lines(combined_output, returncode=returncode, max_lines=10)
        if tail:
            safe_tail = "\n".join(_sanitize_bot_error_text(ln, max_len=260) for ln in tail.splitlines())
            log(f"[yt-dlp]\n{safe_tail}")

    # 嚴格排除 yt-dlp 未合併分軌檔（如 .f299.mp4、.temp.mp4），支援 .mp4 / .mkv / .ts（直播抗損毀錄製容器）
    vid_candidates = [
        p for ext in ("mp4", "mkv", "ts")
        for p in out_dir.glob(f"{prefix}*.{ext}")
        if not _is_ytdlp_unmerged_stream_file(p)
    ]
    video_file = vid_candidates[0] if vid_candidates else None
    unmerged_leftovers = [p for p in out_dir.glob(f"{prefix}*") if p.is_file() and _is_ytdlp_unmerged_stream_file(p)]
    if video_file is not None:
        cleanup_verified_mkv_fragments(video_file)
    if download_video and video_file is None and unmerged_leftovers:
        if returncode == 0:
            returncode = 1

    raw_chat_candidates = (
        list(out_dir.glob(f"{prefix}*.live_chat.json"))
        + list(out_dir.glob(f"{prefix}*.danmaku.xml"))
        + list(out_dir.glob(f"{prefix}*.xml"))
    )
    chat_file = None
    for cf in raw_chat_candidates:
        try:
            if cf.is_file() and cf.stat().st_size > 0:
                chat_file = cf
                break
            elif cf.is_file() and cf.stat().st_size == 0:
                cf.unlink(missing_ok=True)
        except OSError:
            continue

    sub_candidates = list(out_dir.glob(f"{prefix}*.vtt")) + list(out_dir.glob(f"{prefix}*.srt"))
    _lang_priority = ("zh-Hant", "zh-TW", "zh-Hans", "zh", "ja", "en")

    def _sub_sort_key(p: Path) -> tuple[int, str]:
        name = p.name
        for idx, lang in enumerate(_lang_priority):
            if f".{lang}." in name:
                return (idx, name)
        return (len(_lang_priority), name)

    sub_candidates.sort(key=_sub_sort_key)
    sub_file = sub_candidates[0] if sub_candidates else None
    info_file = next(out_dir.glob(f"{prefix}*.info.json"), None)
    vod_title = ""
    vod_uploader = ""
    info_data: dict[str, Any] = {}
    if info_file and info_file.is_file():
        try:
            parsed = json.loads(info_file.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(parsed, dict):
                info_data = parsed
                vod_title = str(info_data.get("title", "")).strip()
                vod_uploader = str(info_data.get("uploader") or info_data.get("channel") or "").strip()
        except Exception as info_exc:
            if log:
                safe_info_exc = _sanitize_bot_error_text(info_exc, max_len=240)
                log(tr_log(f"[警告] 解析下載資訊檔 {info_file.name} 失敗：{safe_info_exc}"))
            vod_title = ""
            vod_uploader = ""

    if returncode != 0 and not (video_file or chat_file or sub_file):
        safe_out = "\n".join(
            _sanitize_bot_error_text(ln, max_len=260)
            for ln in combined_output.strip().splitlines()[-12:]
        )
        raise RuntimeError(tr_log(f"yt-dlp 執行失敗 (exit {returncode})：\n{safe_out}"))

    # 依直播標題建立專屬子資料夾，若不同網址但同名則自動在前面加上月份與日期（MMDD_）
    cur_vid = str(info_data.get("id", "")).strip() or extract_video_id(url) or ""
    mmdd = extract_mmdd_from_info(info_data)
    safe_title = sanitize_download_title(vod_title) if vod_title else ""
    base_name = safe_title or cur_vid or prefix
    if section_arg:
        s_tag = _fmt_hhmmss_compact(start_sec or 0)
        e_tag = _fmt_hhmmss_compact(end_sec) if end_sec is not None else "END"
        base_name = f"{base_name[:52]}_({s_tag}-{e_tag})"
    folder_name = resolve_unique_vod_name(out_dir, base_name, cur_vid=cur_vid, mmdd=mmdd)
    target_dir = out_dir / folder_name
    target_dir.mkdir(parents=True, exist_ok=True)
    file_stem = folder_name

    def _move_and_rename(path: Optional[Path], *, protect_existing_video: bool = False) -> Optional[Path]:
        if not path or not path.is_file():
            return path
        if path.name.startswith(prefix):
            suffix_part = path.name[len(prefix):]
        else:
            suffix_part = path.suffix
        target = target_dir / f"{file_stem}{suffix_part}"
        if target == path:
            return path
        if protect_existing_video and target.exists():
            # 同資料夾已存在同名影片／側錄檔時，嚴禁覆寫，自動加上唯一不覆蓋後綴
            target = _resolve_non_overwriting_video_target(
                target_dir,
                file_stem,
                suffix_part,
                suffix_tag="_vod",
            )
        try:
            path.replace(target)
            return target
        except OSError as exc:
            if log:
                safe_exc = _sanitize_bot_error_text(exc, max_len=240)
                log(tr_log(f"[警告] 無法移動 {path.name} 至 {target.name}：{safe_exc}"))
            return path

    video_file = _move_and_rename(video_file, protect_existing_video=True)
    chat_file = _move_and_rename(chat_file)
    sub_file = _move_and_rename(sub_file)
    info_file = _move_and_rename(info_file)
    # 僅追蹤本次下載搬入的新字幕檔（避免掃描並誤平移同資料夾既有舊字幕）
    moved_subs: List[Path] = []
    if sub_file and sub_file.is_file():
        moved_subs.append(sub_file)
    # 一併整理同組其他語系字幕檔，避免根目錄殘留暫存檔
    for extra_sub in list(out_dir.glob(f"{prefix}*.vtt")) + list(out_dir.glob(f"{prefix}*.srt")):
        moved_p = _move_and_rename(extra_sub)
        if moved_p and moved_p.is_file() and moved_p not in moved_subs:
            moved_subs.append(moved_p)

    # 若為 Twitch VOD 且尚無彈幕檔（且非僅下載影片模式），自動透過 chat-downloader 抓取聊天室
    if download_chat and chat_file is None and is_twitch_vod_url(url):
        tw_chat_path = target_dir / f"{file_stem}.twitch_chat.jsonl"
        chat_file = download_twitch_chat(url, tw_chat_path, log=log)

    # 若為範圍下載，以 .info.json 的 _range_offset_sec 作為整組單一標記（防重複平移），
    # 先實測輸出影片實際對應原片起點 actual_start，再統一平移彈幕、本次字幕、熱力圖與章節
    if section_arg:
        already_shifted = False
        if info_file and info_file.is_file():
            try:
                _cur_info = json.loads(info_file.read_text(encoding="utf-8", errors="ignore"))
                already_shifted = isinstance(_cur_info, dict) and ("_range_offset_sec" in _cur_info)
            except Exception:
                already_shifted = False
        if not already_shifted:
            full_dur = float(info_data.get("duration") or 0.0) or None
            actual_start = detect_actual_range_start_sec(
                video_file,
                start_sec=start_sec,
                end_sec=end_sec,
                full_duration=full_dur,
                log=log,
            )
            if chat_file and chat_file.is_file():
                trim_and_shift_chat_file(chat_file, start_sec=actual_start, end_sec=end_sec, log=log)
            for sf in moved_subs:
                trim_and_shift_subtitle_file(sf, start_sec=actual_start, end_sec=end_sec, log=log)
            if info_file and info_file.is_file():
                trim_and_shift_info_heatmap(info_file, start_sec=actual_start, end_sec=end_sec, log=log)

    if video_file and video_file.is_file() and not section_arg:
        cleanup_vod_audio_fallback(target_dir, folder_name, log=log)

    if progress_cb:
        progress_cb(100.0, tr_log("下載完成！"))

    return {
        "video": video_file,
        "chat": chat_file,
        "subtitle": sub_file,
        "info_json": info_file,
        "title": vod_title,
        "uploader": vod_uploader,
        "upload_mmdd": mmdd,
        "video_id": cur_vid,
        "folder_name": folder_name,
        "folder_path": target_dir,
        "is_live": is_live_stream,
        "live_stopped_saved": live_stopped_saved,
    }


GENERIC_QUALITY_MAP = {
    "最高畫質 MP4（預設）": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
    "1080p MP4": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best[height<=1080]/best",
    "720p MP4": "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720][ext=mp4]/best[height<=720]/best",
    "480p MP4": "bestvideo[height<=480][ext=mp4]+bestaudio[ext=m4a]/best[height<=480][ext=mp4]/best[height<=480]/best",
    "僅下載音訊 (MP3)": "bestaudio/best",
}


def _download_direct_social_video(
    pub_info: dict[str, Any],
    output_dir: Path,
    start_sec: Optional[int] = None,
    end_sec: Optional[int] = None,
    video_duration_sec: Optional[int] = None,
    audio_only: bool = False,
    custom_filename: str = "",
    cancel_token: Optional[DownloadCancelToken] = None,
    log: Optional[Callable[[str], None]] = None,
) -> Optional[Path]:
    """透過 FFmpeg 直接下載免登入公開解析出的社群影片直連 URL（抖音／IG／FB，含 SSRF／標頭 CRLF／協定白名單防護）"""
    _assert_network_allowed()
    from local_bridge import _is_valid_bridge_url_resolved

    video_url = str(pub_info.get("video_url") or "").strip()
    if (
        not video_url
        or video_url.startswith("-")
        or not video_url.lower().startswith(("http://", "https://"))
        or not _is_valid_bridge_url_resolved(video_url)
    ):
        return None
    safe_custom = sanitize_download_title(custom_filename)[:76] if custom_filename.strip() else ""
    stem = safe_custom if safe_custom else (sanitize_download_title(str(pub_info.get("title") or "")) or f"video_{int(time.time())}")
    tag_prefix = format_range_prefix(start_sec, end_sec, video_duration_sec=video_duration_sec or int(pub_info.get("duration_sec") or 0) or None)
    if tag_prefix and not stem.startswith(tag_prefix) and not stem.startswith("(複合"):
        stem = f"{tag_prefix}{stem[:52]}"
    out_path = _unique_save_path(output_dir, stem, ".mp3" if audio_only else ".mp4")

    ua = _sanitize_http_header_value(pub_info.get("user_agent") or "", 512) or "Mozilla/5.0"
    ref = _sanitize_http_header_value(pub_info.get("referer") or "", 2048)
    if ref and not ref.lower().startswith(("http://", "https://")):
        ref = ""
    hdr = f"User-Agent: {ua}\r\n" + (f"Referer: {ref}\r\n" if ref else "")
    if log:
        log(tr_log(f"[免登入公開解析] 已取得直連串流，下載至 {out_path.name}..."))

    cmd = [
        get_ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "warning",
        "-protocol_whitelist", "http,https,tcp,tls,crypto",
    ]
    if start_sec is not None and start_sec > 0:
        cmd.extend(["-ss", str(int(start_sec))])
    cmd.extend(["-headers", hdr, "-i", video_url])
    if end_sec is not None:
        dur = max(1, int(end_sec) - max(0, int(start_sec or 0)))
        cmd.extend(["-t", str(dur)])
    if audio_only:
        cmd.extend(["-vn", "-c:a", "libmp3lame", "-q:a", "2"])
    else:
        cmd.extend(["-c", "copy", "-movflags", "+faststart"])
    cmd.append(str(out_path))

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_build_tool_subprocess_env(),
        **_win_no_window_kwargs(),
    )
    if cancel_token is not None:
        cancel_token.register_proc(proc)
    try:
        proc.communicate(timeout=240)
    except subprocess.TimeoutExpired:
        DownloadCancelToken._kill_proc(proc, graceful=False)
        try:
            proc.communicate(timeout=5)
        except Exception:
            pass
        out_path.unlink(missing_ok=True)
        return None
    except Exception:
        if proc.poll() is None:
            DownloadCancelToken._kill_proc(proc, graceful=False)
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
        raise
    finally:
        if cancel_token is not None:
            cancel_token.unregister_proc(proc)
    if cancel_token is not None and cancel_token.is_cancelled():
        out_path.unlink(missing_ok=True)
        raise DownloadCancelledError("使用者已中途停止下載。")
    if proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 10_000:
        return out_path
    out_path.unlink(missing_ok=True)
    return None


def _try_download_threads_fallback(
    url: str,
    output_dir: Path,
    start_sec: Optional[int] = None,
    end_sec: Optional[int] = None,
    audio_only: bool = False,
    custom_filename: str = "",
    cancel_token: Optional[DownloadCancelToken] = None,
    log: Optional[Callable[[str], None]] = None,
) -> Optional[Path]:
    """
    當 yt-dlp 無法直接解析 Threads（threads.com / threads.net / /share/...）時，
    補上瀏覽器導覽標頭抓取頁面內嵌 JSON 的 video_versions 直連 MP4，並透過 FFmpeg 下載。
    """
    _assert_network_allowed()
    from local_bridge import _is_valid_bridge_url_resolved, open_public_url as _open_public_url

    if not _is_valid_bridge_url_resolved(url):
        return None
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "document",
            },
        )
        with _open_public_url(req, timeout=20) as resp:
            final_url = resp.geturl()
            html = _read_bounded_response(resp, _MAX_HTML_HTTP_BYTES, label="Threads 網頁").decode(
                "utf-8", errors="ignore"
            )
    except Exception:
        return None

    # 嘗試從轉址後網址取得貼文 code（如 /post/DgNg8oDozP5），優先鎖定主貼文對應的 video_versions
    m_code = re.search(r"/post/([A-Za-z0-9_-]+)", final_url)
    post_code = m_code.group(1) if m_code else ""

    video_url = ""
    if post_code:
        # 在含該 post_code 的 JSON 片段附近尋找非空 video_versions
        for m_c in re.finditer(rf'"code"\s*:\s*"{re.escape(post_code)}"', html):
            win = html[max(0, m_c.start() - 3000) : min(len(html), m_c.end() + 3000)]
            mv = re.search(r'"video_versions"\s*:\s*\[\s*\{[^}]*?"url"\s*:\s*"([^"]+)"', win)
            if mv:
                video_url = mv.group(1)
                break

    if not video_url:
        m_vid = (
            re.search(r'"video_versions"\s*:\s*\[\s*\{[^}]*?"url"\s*:\s*"([^"]+)"', html)
            or re.search(r'<meta[^>]+property=["\']og:video["\'][^>]+content=["\']([^"\']+)["\']', html, re.IGNORECASE)
        )
        if m_vid:
            video_url = m_vid.group(1)

    if not video_url:
        return None

    video_url = video_url.replace(r"\/", "/").replace(r"\u0026", "&").replace("&amp;", "&").strip()
    if (
        not video_url
        or video_url.startswith("-")
        or not video_url.lower().startswith(("http://", "https://"))
        or not _is_valid_bridge_url_resolved(video_url)
    ):
        return None
    safe_custom = sanitize_download_title(custom_filename)[:60] if custom_filename.strip() else ""
    if safe_custom:
        stem = safe_custom
    else:
        m_title = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']', html, re.IGNORECASE)
        raw_title = html_lib.unescape(m_title.group(1)) if m_title else ""
        stem = sanitize_download_title(raw_title) if raw_title else (f"threads_{post_code}" if post_code else f"threads_{int(time.time())}")
    tag_prefix = format_range_prefix(start_sec, end_sec)
    if tag_prefix and not stem.startswith(tag_prefix):
        stem = f"{tag_prefix}{stem[:52]}"
    out_path = _unique_save_path(output_dir, stem, ".mp3" if audio_only else ".mp4")

    if log:
        log(tr_log(f"[Threads 專用解析] 已擷取原檔直連網址，透過 FFmpeg 下載至 {out_path.name}..."))
    cmd = [
        get_ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "warning",
        "-protocol_whitelist", "http,https,tcp,tls,crypto",
    ]
    if start_sec is not None and start_sec > 0:
        cmd.extend(["-ss", str(int(start_sec))])
    cmd.extend([
        "-headers",
        "User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36\r\nReferer: https://www.threads.com/\r\n",
        "-i",
        video_url,
    ])
    if end_sec is not None:
        dur = max(1, int(end_sec) - max(0, int(start_sec or 0)))
        cmd.extend(["-t", str(dur)])
    if audio_only:
        cmd.extend(["-vn", "-c:a", "libmp3lame", "-q:a", "2", str(out_path)])
    else:
        cmd.extend(["-c", "copy", str(out_path)])
    try:
        proc = _run_subprocess_cancellable(cmd, cancel_token=cancel_token, timeout=240.0)
    except subprocess.TimeoutExpired:
        out_path.unlink(missing_ok=True)
        return None
    if cancel_token is not None and cancel_token.is_cancelled():
        out_path.unlink(missing_ok=True)
        raise DownloadCancelledError("使用者已中途停止下載。")
    if proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
        return out_path
    out_path.unlink(missing_ok=True)
    return None


_FAST_FAIL_YTDLP_MARKERS = (
    "unsupported url",
    "no video formats found",
    "no media",
    "this is not a video",
    "invalid media",
    "requested format is not available",
)
_TIMEOUT_YTDLP_MARKERS = (
    "timed out",
    "read timeout",
    "connect timeout",
    "socket timeout",
)
_MAJOR_PLATFORM_HOSTS_FOR_HEADER = (
    "youtube.com", "youtu.be", "twitch.tv", "bilibili.com", "b23.tv",
    "x.com", "twitter.com", "instagram.com", "facebook.com", "fb.watch",
    "tiktok.com", "douyin.com", "threads.net", "threads.com",
    "nicovideo.jp", "vimeo.com", "dailymotion.com", "weibo.com",
)


def _should_attach_custom_http_headers(url: str) -> bool:
    """主流影音平台維持 yt-dlp 原生標頭；僅非主流網站或直連內嵌串流附加自訂 Referer／User-Agent。"""
    try:
        host = (urllib.parse.urlsplit(str(url or "").strip()).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if not host:
        return False
    return not any(host == dom or host.endswith("." + dom) for dom in _MAJOR_PLATFORM_HOSTS_FOR_HEADER)


def _is_fast_fail_ytdlp_error(output_text: str) -> bool:
    low = str(output_text or "").lower()
    return any(m in low for m in _FAST_FAIL_YTDLP_MARKERS)


def format_generic_download_error(output_text: str) -> str:
    """將 yt-dlp 常見錯誤（Unsupported URL／No video formats found／逾時等）轉為明確四語失敗原因（並脫敏敏感資訊與路徑）。"""
    raw = str(output_text or "").strip()
    low = raw.lower()
    tail_lines = [
        _sanitize_bot_error_text(ln, max_len=260)
        for ln in raw.splitlines()[-5:]
        if ln.strip()
    ]
    tail = "\n".join(ln for ln in tail_lines if ln) if tail_lines else "未知錯誤"
    if "unsupported url" in low:
        return tr_log(f"不支援此網址或目標不是可下載的影片頁面（Unsupported URL）：\n{tail}")
    if "no video formats found" in low or "no media" in low:
        return tr_log(f"頁面中找不到可下載的影片格式（可能為圖片或非影音頁面）：\n{tail}")
    if any(m in low for m in _TIMEOUT_YTDLP_MARKERS):
        return tr_log(f"下載連線逾時，已中止任務以避免佇列卡住：\n{tail}")
    return tr_log(f"下載失敗（部分平台如 IG／FB／微博／抖音需先在頂部點「登入帳號」登入該平台）：\n{tail}")


def probe_is_live_stream(
    url: str,
    cookies_from_browser: Optional[str] = None,
    timeout_sec: float = 20.0,
    cancel_token: Optional[DownloadCancelToken] = None,
) -> tuple[bool, dict[str, Any]]:
    """快速前置探測網址是否為正在進行中的直播（is_live == True），零黑窗、支援取消與逾時保護且不下載檔案。"""
    _assert_network_allowed()
    target = str(url or "").strip()
    if not target or is_non_live_social_post_url(target):
        return False, {}
    if cancel_token is not None and cancel_token.is_cancelled():
        raise DownloadCancelledError("使用者已中途停止下載。")
    try:
        with resolve_browser_auth(cookies_from_browser, None) as (eff_browser, eff_cookies):
            cmd = [
                _get_yt_dlp_bin(),
                *_get_js_runtime_args(),
                "--no-playlist",
                "--skip-download",
                "--dump-single-json",
                "--no-warnings",
                "--no-check-formats",
                "--ignore-no-formats-error",
                "--socket-timeout", "10",
                "--retries", "1",
            ]
            low_target = target.lower()
            if "youtube.com" in low_target or "youtu.be" in low_target:
                cmd.extend(["--extractor-args", "youtube:skip=hls,dash"])
            if eff_browser:
                cmd.extend(["--cookies-from-browser", eff_browser])
            elif eff_cookies is not None:
                cmd.extend(["--cookies", str(eff_cookies)])
            cmd.extend(["--", target])
            if cancel_token is not None:
                proc = _run_subprocess_cancellable(
                    cmd,
                    cancel_token=cancel_token,
                    timeout=timeout_sec,
                    text=True,
                )
            else:
                proc = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=_build_tool_subprocess_env(),
                    timeout=timeout_sec,
                    **_win_no_window_kwargs(),
                )
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            return False, {}
        data: dict[str, Any] = {}
        for line in reversed(proc.stdout.strip().splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                data = json.loads(line)
                break
        if not isinstance(data, dict):
            return False, {}
        is_live = bool(data.get("is_live")) or str(data.get("live_status") or "").lower() == "is_live"
        meta = {
            "title": str(data.get("title") or "").strip(),
            "uploader": str(data.get("uploader") or data.get("channel") or "").strip(),
            "live_session_id": str(data.get("id") or data.get("display_id") or "").strip(),
            "is_live": is_live,
        }
        return is_live, meta
    except (DownloadCancelledError, KeyboardInterrupt):
        raise
    except Exception:
        return False, {}


def download_generic_video(
    url: str,
    output_dir: str | Path,
    quality_label: str = "最高畫質 MP4（預設）",
    cookies_from_browser: Optional[str] = None,
    cookies_path: Optional[str | Path] = None,
    start_sec: Optional[int] = None,
    end_sec: Optional[int] = None,
    segments: Optional[List[tuple[Optional[int], Optional[int]]]] = None,
    video_duration_sec: Optional[int] = None,
    allow_playlist: bool = False,
    custom_filename: str = "",
    is_live_hint: Optional[bool] = None,
    live_from_start: bool = False,
    prefer_streamlink_twitch: bool = True,
    youtube_sponsorblock: bool = False,
    live_quality: str = "best",
    cancel_token: Optional[DownloadCancelToken] = None,
    log: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    referer: str = "",
    user_agent: str = "",
) -> dict[str, Any]:
    """
    全平台純下載影片引擎：支援 YouTube / B站 / Twitch / FB / X(Twitter) / IG / Threads / 微博 / 抖音等，
    支援畫質選擇、僅音訊 MP3、指定時間範圍下載（--download-sections）、多段下載並合併輸出、
    YouTube 播放清單／整個頻道自動建資料夾下載，以及中途停止並自動清理還原至下載前狀態。
    """
    _assert_network_allowed()
    url = extract_first_url(url) or url.strip()
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    audio_only = quality_label == "僅下載音訊 (MP3)"

    # 若指定複數時間軸且為合併輸出模式：依序下載各段至暫存資料夾後以 FFmpeg 合併為單一檔案
    if segments and len(segments) >= 2 and not allow_playlist:
        if is_live_hint is True:
            if log:
                log(_LIVE_RANGE_UNSUPPORTED_MSG)
            raise LiveRangeBlockedError(_LIVE_RANGE_UNSUPPORTED_MSG)
        tmp_dir = out_dir / f".merge_tmp_{uuid.uuid4().hex[:8]}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        seg_files: List[Path] = []
        total_segs = len(segments)
        ext_out = ".mp3" if audio_only else ".mp4"
        try:
            for idx_s, (seg_s, seg_e) in enumerate(segments, start=1):
                if cancel_token is not None and cancel_token.is_cancelled():
                    raise DownloadCancelledError("使用者已中途停止下載。")
                seg_lbl = format_range_prefix(seg_s, seg_e)
                if log:
                    log(tr_log(f"[多段合併 {idx_s}/{total_segs}] 下載分段 {seg_lbl}..."))

                def _seg_prog(pct: float, msg: str, _i: int = idx_s) -> None:
                    if progress_cb:
                        overall = ((_i - 1) + (pct / 100.0)) / total_segs * 88.0 if pct >= 0 else -1.0
                        progress_cb(overall, tr_log(f"分段 {_i}/{total_segs}：{msg}"))

                res_seg = download_generic_video(
                    url=url,
                    output_dir=tmp_dir,
                    quality_label=quality_label,
                    cookies_from_browser=cookies_from_browser,
                    cookies_path=cookies_path,
                    start_sec=seg_s,
                    end_sec=seg_e,
                    segments=None,
                    allow_playlist=False,
                    custom_filename=f"seg_{idx_s:02d}",
                    is_live_hint=is_live_hint,
                    prefer_streamlink_twitch=prefer_streamlink_twitch,
                    youtube_sponsorblock=youtube_sponsorblock,
                    cancel_token=cancel_token,
                    log=log,
                    progress_cb=_seg_prog,
                    referer=referer,
                    user_agent=user_agent,
                )
                f_seg = Path(res_seg["file"])
                if not f_seg.is_file():
                    raise RuntimeError(tr_log(f"分段 {idx_s} 未產出有效檔案。"))
                seg_files.append(f_seg)

            if progress_cb:
                progress_cb(90.0, tr_log(f"正在合併 {total_segs} 個分段為單一檔案..."))
            merged_prefix = format_merged_range_prefix(segments, video_duration_sec=video_duration_sec)
            raw_base = sanitize_download_title(custom_filename)[:76] if custom_filename.strip() else ""
            if not raw_base:
                raw_base = f"{merged_prefix}merged_video"
            elif not raw_base.startswith("(複合"):
                raw_base = f"{merged_prefix}{raw_base[:66]}"
            out_merged = out_dir / f"{raw_base}{ext_out}"
            if out_merged.exists():
                body = re.sub(r"^\(複合\d*\)", "", raw_base)
                idx_c = 2
                while True:
                    cand = out_dir / f"(複合{idx_c}){body}{ext_out}"
                    if not cand.exists():
                        out_merged = cand
                        break
                    idx_c += 1
            concat_media_segments(
                segment_files=seg_files,
                output_path=out_merged,
                audio_only=audio_only,
                cancel_token=cancel_token,
                log=log,
            )
            if progress_cb:
                progress_cb(100.0, tr_log("多段合併完成！"))
            return {
                "file": out_merged,
                "files": [out_merged],
                "folder": out_merged.parent,
                "title": out_merged.stem,
                "is_live": False,
            }
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    fmt_str = GENERIC_QUALITY_MAP.get(quality_label, GENERIC_QUALITY_MAP["最高畫質 MP4（預設）"])
    section_arg = build_download_section_arg(start_sec, end_sec)

    yt_dlp_bin = _get_yt_dlp_bin()
    tag_prefix = format_range_prefix(start_sec, end_sec, video_duration_sec=video_duration_sec) if section_arg else ""

    safe_custom = sanitize_download_title(custom_filename)[:76] if custom_filename.strip() else ""

    # 針對 Threads（yt-dlp 不支援 threads.com），優先直接走內建專用解析，免去 yt-dlp 重試浪費時間
    if (not allow_playlist) and ("threads.net" in url.lower() or "threads.com" in url.lower()):
        if progress_cb:
            progress_cb(15.0, tr_log("正在透過 Threads 專用解析下載..."))
        fb_file = _try_download_threads_fallback(
            url=url,
            output_dir=out_dir,
            start_sec=start_sec,
            end_sec=end_sec,
            audio_only=audio_only,
            custom_filename=custom_filename,
            cancel_token=cancel_token,
            log=log,
        )
        if fb_file is not None:
            if progress_cb:
                progress_cb(100.0, tr_log("下載完成！"))
            return {"file": fb_file, "files": [fb_file], "folder": fb_file.parent, "title": fb_file.stem, "is_live": False}

    # 針對 Twitch VOD 最高畫質，優先沿用 TwitchLink 未靜音原檔下載機制
    if not allow_playlist and not audio_only and is_twitch_vod_url(url) and quality_label == "最高畫質 MP4（預設）":
        try:
            meta = probe_vod_metadata(url, out_dir, cookies_from_browser=cookies_from_browser, cookies_path=cookies_path)
            tw_name = safe_custom or sanitize_download_title(str(meta.get("title") or "twitch_vod"))
            tw_base = tw_name if (not tag_prefix or tw_name.startswith(tag_prefix)) else f"{tag_prefix}{tw_name[:52]}"
            tw_out = _unique_save_path(out_dir, tw_base, ".mp4")
            if try_download_twitch_unmuted(
                url=url,
                output_mp4=tw_out,
                cookies_from_browser=cookies_from_browser,
                cookies_path=cookies_path,
                start_sec=start_sec,
                end_sec=end_sec,
                log=log,
                progress_cb=progress_cb,
                cancel_token=cancel_token,
            ):
                return {"file": tw_out, "files": [tw_out], "title": tw_out.stem, "is_live": False}
        except DownloadCancelledError:
            raise
        except Exception:
            pass

    expected_live_stem: Optional[str] = None
    if allow_playlist:
        folder_tpl = safe_custom if safe_custom else "%(playlist_title,channel,uploader|youtube_collection).60s"
        out_template = str(
            out_dir
            / folder_tpl
            / f"%(playlist_index&{{:02d}}_|)s{tag_prefix}%(title).60s.%(ext)s"
        )
    elif safe_custom:
        collision_exts = (".mp3", ".mp3.part") if audio_only else (".mkv", ".ts", ".mp4", ".mkv.part", ".ts.part", ".mp4.part")
        cust_base = (
            safe_custom
            if (
                not tag_prefix
                or safe_custom.startswith(tag_prefix)
                or safe_custom.startswith("(複合")
                or bool(re.match(r"^\d+_\(", safe_custom))
            )
            else f"{tag_prefix}{safe_custom[:52]}"
        )
        unique_base = _unique_media_stem(out_dir, cust_base, collision_exts)
        expected_live_stem = unique_base
        out_template = str(out_dir / f"{unique_base}.%(ext)s")
    else:
        out_template = str(out_dir / f"{tag_prefix}%(title).60s.%(ext)s")

    before_snapshot = set(out_dir.rglob("*"))
    before_files = set(out_dir.iterdir())

    # 偵測是否為正在進行中的直播（非播放清單時啟用直播即時側錄或區間防呆）
    is_live_stream = False
    if not allow_playlist:
        is_live_stream = bool(is_live_hint) if is_live_hint is not None else _detect_is_live_stream(
            url, cookies_from_browser=cookies_from_browser, cookies_path=cookies_path
        )
    live_record_mode = bool(is_live_stream and not audio_only and not section_arg and not allow_playlist)
    live_range_mode = bool(is_live_stream and bool(section_arg) and not allow_playlist)
    if live_record_mode:
        if log:
            log(tr_log("偵測到正在進行中的直播，已切換為抗損毀串流錄製模式（MKV），可隨時按停止安全存檔。"))
        if cancel_token is not None:
            cancel_token.set_graceful_live(True)
    elif live_range_mode:
        if log:
            log(_LIVE_RANGE_UNSUPPORTED_MSG)
        raise LiveRangeBlockedError(_LIVE_RANGE_UNSUPPORTED_MSG)

    with resolve_browser_auth(cookies_from_browser, cookies_path, log=log) as (eff_browser, eff_cookies):
        has_auth = bool(eff_browser or (eff_cookies and eff_cookies.is_file()))

        def _run_dl(use_auth: bool, use_live_from_start: bool = False) -> tuple[int, str, List[Path]]:
            cmd = [
                yt_dlp_bin,
                *_get_js_runtime_args(),
                "--encoding", "utf-8",
                "--newline",
                "--socket-timeout", "20",
                "--retries", "3",
                "--fragment-retries", "3",
                "--extractor-retries", "2",
            ]
            if not live_record_mode and not live_range_mode:
                cmd.extend(["--concurrent-fragments", "4"])
            if _should_attach_custom_http_headers(url):
                cmd.extend(_build_ytdlp_custom_header_args(referer, user_agent))
            cmd.extend([
                "--yes-playlist" if allow_playlist else "--no-playlist",
                "--windows-filenames",
                "-f", get_ytdlp_live_format_spec(live_quality) if live_record_mode else fmt_str,
                "-o", out_template,
                "--print", "after_move:filepath",
            ])
            if allow_playlist:
                cmd.append("--ignore-errors")
            if audio_only:
                cmd.extend(["-x", "--audio-format", "mp3", "--audio-quality", "0"])
            elif live_record_mode:
                cmd.extend(["--hls-use-mpegts", "--merge-output-format", "mkv", "--remux-video", "mkv"])
                if use_live_from_start:
                    cmd.append("--live-from-start")
            else:
                cmd.extend(["--merge-output-format", "mp4"])
                if live_range_mode and use_live_from_start:
                    cmd.append("--live-from-start")
            if section_arg:
                # 採無損串流裁切（移除 --force-keyframes-at-cuts），速度提升 5~10 倍且避免重編碼拖慢導致音軌中斷
                cmd.extend(["--download-sections", section_arg])
            if youtube_sponsorblock and (not is_live_stream) and is_youtube_url(url):
                cmd.extend(["--sponsorblock-remove", "sponsor,selfpromo,interaction"])
            if use_auth:
                if eff_browser:
                    cmd.extend(["--cookies-from-browser", eff_browser])
                elif eff_cookies is not None:
                    cmd.extend(["--cookies", str(eff_cookies)])
            cmd.extend(["--", url])

            popen_kw = _live_popen_kwargs() if live_record_mode else _win_no_window_kwargs()
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE if live_record_mode else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=_build_tool_subprocess_env(),
                **popen_kw,
            )
            if cancel_token is not None:
                cancel_token.register_proc(proc)
            lines: List[str] = []
            saved_list: List[Path] = []
            try:
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    if cancel_token is not None and cancel_token.is_cancelled():
                        break
                    line = raw_line.strip()
                    if not line:
                        continue
                    lines.append(line)
                    if progress_cb:
                        if live_record_mode:
                            progress_cb(-1.0, tr_log("🔴 直播即時側錄中（MKV，按停止即可安全存檔）..."))
                        else:
                            progress = _parse_generic_download_progress(line)
                            if progress is not None:
                                progress_cb(*progress)
                            elif "Downloading item " in line:
                                progress_cb(-1.0, tr_log("正在解析影片資訊..."))
                    cand = Path(line)
                    if cand.is_file():
                        try:
                            cand.resolve().relative_to(out_dir.resolve())
                            saved_list.append(cand)
                        except ValueError:
                            pass
                if live_record_mode and cancel_token is not None and cancel_token.is_cancelled():
                    cancel_token.wait_cancel_settled(timeout=8.0)
                    if proc.poll() is None:
                        DownloadCancelToken._kill_proc(proc, graceful=True)
                _finish_proc_safely(proc, wait_timeout=10.0)
            except Exception:
                if proc.poll() is None:
                    DownloadCancelToken._kill_proc(proc, graceful=False)
                _finish_proc_safely(proc, wait_timeout=5.0)
                raise
            finally:
                if cancel_token is not None:
                    cancel_token.unregister_proc(proc)
            return proc.returncode if proc.returncode is not None else -1, "\n".join(lines), saved_list

        if cancel_token is not None and cancel_token.is_cancelled():
            raise DownloadCancelledError("使用者已中途停止下載。")

        if progress_cb:
            progress_cb(
                0.0,
                tr_log("🔴 準備開始直播即時側錄（MKV）..."
                if live_record_mode
                else ("準備下載清單／頻道..." if allow_playlist else "準備下載影片...")),
            )
        want_from_start = bool((live_record_mode and live_from_start) or live_range_mode)
        streamlink_handled = False
        rc = 1
        out_txt = ""
        saved_list: List[Path] = []
        if live_record_mode and prefer_streamlink_twitch and is_twitch_live_channel_url(url):
            sl_exe = find_streamlink_executable()
            if sl_exe:
                sl_stem = expected_live_stem or f"twitch_live_{uuid.uuid4().hex[:6]}"
                sl_part = out_dir / f"{sl_stem}.mkv.part"
                sl_rc, sl_err, sl_saved = record_twitch_live_with_streamlink(
                    url=url,
                    target_part_path=sl_part,
                    streamlink_bin=sl_exe,
                    live_quality=live_quality,
                    cancel_token=cancel_token,
                    log=log,
                    progress_cb=progress_cb,
                )
                if sl_saved is not None and sl_saved.is_file():
                    rc = 0
                    out_txt = sl_err
                    saved_list = [sl_saved]
                    streamlink_handled = True
                elif cancel_token is not None and cancel_token.is_cancelled():
                    raise DownloadCancelledError("⏹ 已手動停止直播側錄（尚未寫入有效影音內容）。")
                else:
                    if log:
                        from i18n import t as _t
                        raw_reason = sl_err.strip().splitlines()[-1][:160] if sl_err.strip() else f"exit={sl_rc}"
                        reason = _sanitize_bot_error_text(raw_reason, max_len=160) or f"exit={sl_rc}"
                        log(_t("log.streamlink_fallback_ytdlp", reason=reason))

        if not streamlink_handled:
            rc, out_txt, saved_list = _run_dl(use_auth=has_auth, use_live_from_start=want_from_start)

        if (not streamlink_handled) and live_record_mode and live_from_start and rc != 0 and not saved_list and not (cancel_token and cancel_token.is_cancelled()):
            if log:
                log(tr_log("[直播側錄] 此直播不支援從開台起點錄製（--live-from-start），自動改從目前進度開始錄製..."))
            rc, out_txt, saved_list = _run_dl(use_auth=has_auth, use_live_from_start=False)

        if live_range_mode and rc != 0 and not saved_list and not (cancel_token and cancel_token.is_cancelled()):
            if log:
                log(_LIVE_RANGE_UNSUPPORTED_MSG)
            raise RuntimeError(_LIVE_RANGE_UNSUPPORTED_MSG)

        def _finalize_or_raise_on_live_cancel() -> Path:
            # 嚴禁先刪暫存檔！先檢查 >512KB 且具有效影音串流之檔案並將 .mkv.part 轉正
            new_cands = sorted(
                [
                    p for p in out_dir.rglob("*")
                    if p.is_file() and p not in before_snapshot and p not in before_files
                    and p.name.lower().endswith((".mkv", ".ts", ".mp4", ".mkv.part", ".ts.part", ".mp4.part"))
                    and (not expected_live_stem or p.name.startswith(expected_live_stem))
                ],
                key=lambda p: p.stat().st_size if p.exists() else 0,
                reverse=True,
            )
            saved_live = _finalize_live_recorded_part_file(
                new_cands, log=log, manual_stop=bool(cancel_token and cancel_token.user_stopped)
            )
            if saved_live is not None and saved_live.is_file() and saved_live.stat().st_size > _LIVE_MIN_VALID_BYTES:
                if log:
                    log(tr_log(f"⏹ 已手動停止直播側錄，影片已安全存檔：{saved_live.name}"))
                return saved_live
            extra_parts = [
                p for p in out_dir.rglob("*")
                if p.is_file() and p not in before_snapshot and p not in before_files
                and p.name.lower().endswith((".part", ".ytdl"))
                and (not expected_live_stem or p.name.startswith(expected_live_stem))
            ]
            _cleanup_invalid_live_part_files(
                new_cands, extra_files=extra_parts, manual_stop=bool(cancel_token and cancel_token.user_stopped)
            )
            raise DownloadCancelledError("⏹ 已手動停止直播側錄（尚未寫入有效影音內容）。")

        live_stopped_saved = False
        if cancel_token is not None and cancel_token.is_cancelled():
            if streamlink_handled and saved_list:
                live_stopped_saved = True
                rc = 0
                if log:
                    log(tr_log(f"⏹ 已手動停止直播側錄，影片已安全存檔：{saved_list[-1].name}"))
            elif live_record_mode or cancel_token.is_graceful_live:
                saved_live = _finalize_or_raise_on_live_cancel()
                saved_list = [saved_live]
                live_stopped_saved = True
                rc = 0
            elif cancel_token.is_paused_for_live:
                raise DownloadPausedForLiveError("已暫停 VOD 下載（保留 .part／.ytdl 斷點進度），等待直播側錄完成後自動續傳。")
            else:
                _cleanup_new_entries(out_dir, before_snapshot)
                raise DownloadCancelledError("使用者已中途停止下載，已清理暫存檔並恢復下載前狀態。")

        if rc != 0 and has_auth and not saved_list and not live_range_mode and not live_stopped_saved:
            low_out = out_txt.lower()
            if not any(m in low_out for m in _AUTH_REQUIRED_MARKERS) and not _is_fast_fail_ytdlp_error(out_txt):
                if log:
                    log(tr_log("[全平台下載] 帶入登入狀態失敗，改以公開模式自動重試..."))
                rc, out_txt, saved_list = _run_dl(use_auth=False, use_live_from_start=False)
                if cancel_token is not None and cancel_token.is_cancelled():
                    if live_record_mode or cancel_token.is_graceful_live:
                        saved_live = _finalize_or_raise_on_live_cancel()
                        saved_list = [saved_live]
                        live_stopped_saved = True
                        rc = 0
                    elif cancel_token.is_paused_for_live:
                        raise DownloadPausedForLiveError("已暫停 VOD 下載（保留 .part／.ytdl 斷點進度），等待直播側錄完成後自動續傳。")
                    else:
                        _cleanup_new_entries(out_dir, before_snapshot)
                        raise DownloadCancelledError("使用者已中途停止下載，已清理暫存檔並恢復下載前狀態。")

    saved_file: Optional[Path] = saved_list[-1] if saved_list else None
    if saved_file is None:
        new_files = sorted(
            [p for p in out_dir.rglob("*") if p.is_file() and p not in before_snapshot and p not in before_files],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if new_files:
            saved_file = new_files[0]
            saved_list = new_files
    # 若 yt-dlp 回報 has already been downloaded 且 rc == 0，直接回傳該既有檔案，不誤報下載失敗
    if saved_file is None and rc == 0 and out_txt:
        m_already = re.search(r"\[download\]\s+(.+?)\s+has already been downloaded", out_txt)
        if m_already:
            existing_cand = Path(m_already.group(1).strip())
            if existing_cand.is_file():
                saved_file = existing_cand
                saved_list = [existing_cand]

    # 免登入公開解析備援（陸抖／IG／FB：當 yt-dlp 未登入被擋時自動走公開頁或匿名訪客 Cookie）
    if (not allow_playlist) and (rc != 0 or saved_file is None) and (
        is_douyin_url(url) or is_instagram_url(url) or is_facebook_url(url)
    ):
        pub_info = probe_public_social_video(url)
        if pub_info is not None:
            pub_file = _download_direct_social_video(
                pub_info=pub_info,
                output_dir=out_dir,
                start_sec=start_sec,
                end_sec=end_sec,
                video_duration_sec=video_duration_sec,
                audio_only=audio_only,
                custom_filename=custom_filename,
                cancel_token=cancel_token,
                log=log,
            )
            if pub_file is not None:
                if progress_cb:
                    progress_cb(100.0, tr_log("下載完成！"))
                return {"file": pub_file, "files": [pub_file], "folder": pub_file.parent, "title": pub_file.stem, "is_live": False}

        if is_douyin_url(url) and cookies_path is None:
            if log:
                log(tr_log("[陸抖免登入] 正在背景領取匿名訪客 Cookie 重新嘗試下載..."))
            guest_ck = fetch_guest_cookies_via_cdp(url, cache_key="douyin")
            if guest_ck:
                try:
                    with _temp_guest_cookie_file(guest_ck) as tmp_g:
                        g_res = download_generic_video(
                            url=url,
                            output_dir=out_dir,
                            quality_label=quality_label,
                            cookies_from_browser=None,
                            cookies_path=tmp_g,
                            start_sec=start_sec,
                            end_sec=end_sec,
                            segments=None,
                            video_duration_sec=video_duration_sec,
                            allow_playlist=False,
                            custom_filename=custom_filename,
                            cancel_token=cancel_token,
                            log=log,
                            progress_cb=progress_cb,
                        )
                        return g_res
                except DownloadCancelledError:
                    raise
                except Exception:
                    pass

    # Threads 專用解析（yt-dlp 目前不支援 threads.com，直接走內建解析）
    if (not allow_playlist) and (rc != 0 or saved_file is None) and ("threads.net" in url.lower() or "threads.com" in url.lower()):
        fb_file = _try_download_threads_fallback(
            url=url,
            output_dir=out_dir,
            start_sec=start_sec,
            end_sec=end_sec,
            audio_only=audio_only,
            custom_filename=custom_filename,
            cancel_token=cancel_token,
            log=log,
        )
        if fb_file is not None:
            if progress_cb:
                progress_cb(100.0, tr_log("下載完成！"))
            return {"file": fb_file, "files": [fb_file], "folder": fb_file.parent, "title": fb_file.stem, "is_live": False}

    if log and out_txt.strip():
        from progress_utils import filter_ytdlp_tail_lines

        tail = filter_ytdlp_tail_lines(out_txt, returncode=rc, max_lines=8)
        if tail:
            safe_tail = "\n".join(_sanitize_bot_error_text(ln, max_len=260) for ln in tail.splitlines())
            log(tr_log(f"[全平台下載]\n{safe_tail}"))

    if (rc != 0 and not saved_list) or saved_file is None:
        raise RuntimeError(format_generic_download_error(out_txt))

    # 分段下載音軌完整性保底檢查：若遠端串流偶發音軌提早截斷，自動改抓完整暫存檔並於本機無損裁切修復
    if section_arg and (not audio_only) and (not allow_playlist) and saved_file.is_file():
        av_ok, v_dur, a_dur = _check_av_duration_ok(saved_file)
        if not av_ok:
            if log:
                log(
                    tr_log(f"[音軌自動修復] 偵測到遠端分段音軌提早結束（音訊 {a_dur:.1f}s / 影像 {v_dur:.1f}s），"
                    "自動改由本機完整無損裁切補齊音軌...")
                )
            fix_tmp = out_dir / f".avfix_{uuid.uuid4().hex[:8]}"
            fix_tmp.mkdir(parents=True, exist_ok=True)
            try:
                full_res = download_generic_video(
                    url=url,
                    output_dir=fix_tmp,
                    quality_label=quality_label,
                    cookies_from_browser=cookies_from_browser,
                    cookies_path=cookies_path,
                    start_sec=None,
                    end_sec=None,
                    segments=None,
                    allow_playlist=False,
                    custom_filename="full_src",
                    cancel_token=cancel_token,
                    log=log,
                    progress_cb=progress_cb,
                )
                full_src = Path(full_res["file"])
                fixed_dst = fix_tmp / f"fixed{saved_file.suffix}"
                if full_src.is_file() and _local_ffmpeg_cut(full_src, fixed_dst, start_sec, end_sec, audio_only=False):
                    shutil.move(str(fixed_dst), str(saved_file))
                    if log:
                        log(tr_log(f"[音軌自動修復] 已完成音畫完整修復：{saved_file.name}"))
            except Exception as fix_exc:
                if log:
                    safe_fix = _sanitize_bot_error_text(fix_exc, max_len=240)
                    log(tr_log(f"[音軌自動修復] 修復嘗試未完成（保留原檔）：{safe_fix}"))
            finally:
                shutil.rmtree(fix_tmp, ignore_errors=True)

    if progress_cb:
        progress_cb(100.0, tr_log("下載完成！"))
    return {
        "file": saved_file,
        "files": saved_list or [saved_file],
        "folder": saved_file.parent,
        "title": saved_file.parent.name if allow_playlist else saved_file.stem,
        "is_live": bool(is_live_stream),
    }


_MIME_TO_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/avif": ".avif",
}


def convert_webp_file(
    src_path: str | Path,
    target_format: str = "png",
    output_dir: Optional[str | Path] = None,
    delete_original: bool = False,
) -> Path:
    """
    將 .webp 檔案轉換為 PNG（保留透明背景）或 JPEG（透明區域自動補白底）。
    優先使用本機 FFmpeg（零額外套件依賴），若遇動態 WebP 亦會輸出首幀或透過 Pillow 備援。
    """
    src = Path(src_path)
    if not src.is_file():
        raise FileNotFoundError(tr_log(f"找不到來源檔案：{src}"))

    fmt = target_format.strip().lower()
    if fmt in ("jpeg", "jpg"):
        ext = ".jpg"
        is_jpg = True
    else:
        ext = ".png"
        is_jpg = False

    out_parent = Path(output_dir) if output_dir else src.parent
    out_parent.mkdir(parents=True, exist_ok=True)
    out_path = out_parent / f"{src.stem}{ext}"
    if out_path.resolve() == src.resolve():
        out_path = out_parent / f"{src.stem}_converted{ext}"

    # 嘗試使用 FFmpeg 轉換
    cmd = [get_ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "error", "-i", str(src), "-frames:v", "1"]
    if is_jpg:
        # 透明背景自動補白底，避免轉 JPEG 變黑底
        cmd.extend([
            "-filter_complex",
            "color=white:s=16x16[bg];[bg][0:v]scale2ref[bg2][fg];[bg2][fg]overlay=shortest=1:format=auto,format=yuvj420p",
            "-q:v", "2",
            str(out_path),
        ])
    else:
        cmd.append(str(out_path))

    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_build_tool_subprocess_env(),
        timeout=60,
        **_win_no_window_kwargs(),
    )
    if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        # 若 FFmpeg 不支援某些動態 WebP，改試 Pillow（若有安裝）
        try:
            from PIL import Image  # type: ignore

            with Image.open(src) as im:
                if is_jpg:
                    rgba = im.convert("RGBA")
                    bg = Image.new("RGB", rgba.size, (255, 255, 255))
                    bg.paste(rgba, mask=rgba.split()[3])
                    bg.save(out_path, "JPEG", quality=95)
                else:
                    im.save(out_path, "PNG")
        except Exception as exc:
            err_detail = (proc.stderr or "").strip() or str(exc)
            raise RuntimeError(tr_log(f"轉換 {src.name} 失敗：{err_detail}")) from exc

    if delete_original and src.is_file() and out_path.is_file():
        try:
            src.unlink()
        except Exception:
            pass
    return out_path


def _build_cookie_opener(cookies_file: Optional[Path]) -> urllib.request.OpenerDirector:
    from local_bridge import _SafePublicRedirectHandler

    handlers: List[Any] = [
        urllib.request.ProxyHandler({}),
        _SafePublicRedirectHandler(),
    ]
    if cookies_file and not is_symlink_or_reparse_point(cookies_file) and cookies_file.is_file():
        try:
            cj = http.cookiejar.MozillaCookieJar()
            cj.load(str(cookies_file), ignore_discard=True, ignore_expires=True)
            handlers.append(urllib.request.HTTPCookieProcessor(cj))
        except Exception:
            pass
    return urllib.request.build_opener(*handlers)


def _unique_media_stem(out_dir: Path, stem: str, exts: Sequence[str]) -> str:
    """回傳在 out_dir 中與指定全部副檔名（含 .mkv/.ts/.mp4）皆不重名的唯一主檔名。"""
    safe = sanitize_download_title(stem)[:60] or f"media_{int(time.time())}"
    cand_stem = safe
    idx = 2
    while any((out_dir / f"{cand_stem}{ext}").exists() for ext in exts):
        cand_stem = f"{safe}_{idx}"
        idx += 1
    return cand_stem


def _unique_save_path(out_dir: Path, stem: str, ext: str) -> Path:
    safe = sanitize_download_title(stem)[:60] or f"image_{int(time.time())}"
    cand = out_dir / f"{safe}{ext}"
    idx = 2
    while cand.exists():
        cand = out_dir / f"{safe}_{idx}{ext}"
        idx += 1
    return cand


def _mp4_to_gif(mp4_path: Path, gif_path: Path) -> bool:
    """透過 FFmpeg 雙階段調色盤將社群短動圖（如 X/Twitter GIF MP4）無損畫質轉成 .gif"""
    cmd = [
        get_ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(mp4_path),
        "-vf", "fps=15,scale='min(720,iw)':-1:flags=lanczos,split[s0][s1];[s0]palettegen[p];[s1][p]paletteuse",
        str(gif_path),
    ]
    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        env=_build_tool_subprocess_env(),
        timeout=120,
        **_win_no_window_kwargs(),
    )
    return proc.returncode == 0 and gif_path.is_file() and gif_path.stat().st_size > 0


_X_STATUS_RE = re.compile(
    r"(?:x\.com|twitter\.com)/[^/]+/status/(\d+)(?:/(photo|video)/(\d+))?",
    re.IGNORECASE,
)


def _fetch_x_status_media(url: str, opener: urllib.request.OpenerDirector, headers: dict[str, str]) -> Optional[List[tuple[str, str]]]:
    """
    針對 X / Twitter 單篇推文網址，透過 fxtwitter / vxtwitter JSON API 精準取得「該篇推文本身」的媒體清單，
    回傳 [(media_type, media_url), ...]（media_type 為 'gif' | 'photo' | 'video'），
    徹底杜絕抓到封面縮圖、重複尺寸圖或其他推薦推文的圖片。
    """
    _assert_network_allowed()
    from local_bridge import _is_valid_bridge_url_resolved

    m = _X_STATUS_RE.search(url)
    if not m:
        return None
    tweet_id = m.group(1)
    only_index = int(m.group(3)) if m.group(3) else None
    safe_ua = _sanitize_http_header_value(headers.get("User-Agent") or "", 512) or "Mozilla/5.0"

    items: List[tuple[str, str]] = []
    # 1. 優先查詢 api.fxtwitter.com
    fx_url = f"https://api.fxtwitter.com/status/{tweet_id}"
    try:
        if not _is_valid_bridge_url_resolved(fx_url):
            raise ValueError("Blocked non-public X API endpoint")
        req = urllib.request.Request(fx_url, headers={"User-Agent": safe_ua})
        with opener.open(req, timeout=15) as resp:
            raw_fx = _read_bounded_response(resp, _MAX_API_JSON_BYTES, label="fxtwitter API")
            data = json.loads(raw_fx.decode("utf-8", errors="replace"))
        media = (data.get("tweet") or {}).get("media") or {}
        raw_list = media.get("all") or []
        if not raw_list:
            for p in media.get("photos") or []:
                raw_list.append({"type": "photo", "url": p.get("url")})
            for v in media.get("videos") or []:
                raw_list.append({"type": v.get("type") or "video", "url": v.get("url")})
        for entry in raw_list:
            u = str(entry.get("url") or "").strip()
            t = str(entry.get("type") or "photo").lower()
            if not u or not _is_valid_bridge_url_resolved(u):
                continue
            if t == "gif" or "tweet_video" in u.lower():
                items.append(("gif", u))
            elif t == "photo":
                if "pbs.twimg.com/media/" in u and "name=" not in u:
                    u = f"{u}{'&' if '?' in u else '?'}name=orig"
                items.append(("photo", u))
            elif t == "video":
                items.append(("video", u))
    except Exception:
        items = []

    # 2. 備援查詢 api.vxtwitter.com
    if not items:
        vx_url = f"https://api.vxtwitter.com/status/{tweet_id}"
        try:
            if not _is_valid_bridge_url_resolved(vx_url):
                raise ValueError("Blocked non-public X API endpoint")
            req = urllib.request.Request(vx_url, headers={"User-Agent": safe_ua})
            with opener.open(req, timeout=15) as resp:
                raw_vx = _read_bounded_response(resp, _MAX_API_JSON_BYTES, label="vxtwitter API")
                data = json.loads(raw_vx.decode("utf-8", errors="replace"))
            for entry in data.get("media_extended") or []:
                u = str(entry.get("url") or "").strip()
                t = str(entry.get("type") or "image").lower()
                if not u or not _is_valid_bridge_url_resolved(u):
                    continue
                if t == "gif" or "tweet_video" in u.lower():
                    items.append(("gif", u))
                elif t in ("image", "photo"):
                    items.append(("photo", u))
                else:
                    items.append(("video", u))
        except Exception:
            items = []

    if not items:
        return None
    if only_index is not None and 1 <= only_index <= len(items):
        return [items[only_index - 1]]
    return items


def _canonical_media_key(u: str) -> str:
    """移除縮圖尺寸與 query 參數，避免同一張圖因不同參數重複下載"""
    sp = urllib.parse.urlsplit(u)
    return f"{sp.netloc.lower()}{sp.path}"


_YT_ID_11_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_THUMB_AVATAR_EXCLUDE_RE = re.compile(
    r"(?:yt3\.ggpht\.com|yt3\.googleusercontent\.com|pbs\.twimg\.com/profile_images|"
    r"pbs\.twimg\.com/profile_banners|"
    r"static-cdn\.jtvnw\.net/jtv_user_pictures|i\d*\.hdslb\.com/bfs/face|"
    r"avatars\.githubusercontent\.com|/(?:avatar|profile_images|user_pictures)/)",
    re.I,
)
_TWITCH_GENERIC_LOGO_RE = re.compile(
    r"(?:"
    r"ttv-static-metadata|"
    r"twitch[_-]?logo|"
    r"static\.twitchcdn\.net/assets/|"
    r"static-cdn\.jtvnw\.net/jtv_user_pictures/xarth/|"
    r"jtvnw\.net/[^?#]*(?:default[_-]?share|og[_-]?image|twitch[_-]?share)"
    r")",
    re.I,
)


def _is_twitch_generic_logo_url(url: str) -> bool:
    """判斷是否為 Twitch 全站預設紫色 Logo 或通用分享圖，絕不可存為封面或頭像。"""
    return bool(_TWITCH_GENERIC_LOGO_RE.search(str(url or "").strip()))


def _is_twitch_profile_image_url(url: str) -> bool:
    """嚴格判斷是否為 Twitch 頻道頭像（必須為 jtv_user_pictures/...profile_image... 且非全站預設 Logo）。"""
    u = str(url or "").strip()
    if not u or _is_twitch_generic_logo_url(u):
        return False
    low = u.lower()
    return ("jtv_user_pictures" in low) and ("profile_image" in low)


def _extract_youtube_video_id_strict(url: str) -> Optional[str]:
    """嚴格擷取 YouTube 11 碼影片 ID（支援 watch / youtu.be / shorts / live / embed）。"""
    try:
        sp = urllib.parse.urlsplit(str(url or "").strip())
    except ValueError:
        return None
    host = (sp.hostname or "").lower().rstrip(".")
    path = sp.path or ""
    if host == "youtu.be" or host.endswith(".youtu.be"):
        seg = path.strip("/").split("/")[0] if path.strip("/") else ""
        return seg if _YT_ID_11_RE.match(seg) else None
    if host == "youtube.com" or host.endswith(".youtube.com"):
        qs = urllib.parse.parse_qs(sp.query)
        v_list = qs.get("v") or []
        if v_list and _YT_ID_11_RE.match(v_list[0]):
            return v_list[0]
        m = re.match(r"^/(?:shorts|live|embed|v)/([A-Za-z0-9_-]{11})(?:[/?#]|$)", path)
        if m:
            return m.group(1)
    return None


def _probe_public_image_url(
    image_url: str,
    *,
    referer: str = "",
    user_agent: str = "",
    timeout_sec: float = 3.0,
) -> bool:
    """短逾時確認公開 http(s):// 圖片網址回傳 HTTP 2xx 且 Content-Type 為 image/*（防 SSRF 與重導向繞過）。"""
    _assert_network_allowed()
    from local_bridge import _SafePublicRedirectHandler, _is_valid_bridge_url, _is_valid_bridge_url_resolved

    target = str(image_url or "").strip()
    if not target or not _is_valid_bridge_url_resolved(target):
        return False
    safe_ua = _sanitize_http_header_value(user_agent, 512) or (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    headers = {
        "User-Agent": safe_ua,
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }
    safe_ref = _sanitize_http_header_value(referer, 2048)
    if safe_ref and _is_valid_bridge_url(safe_ref):
        headers["Referer"] = safe_ref
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _SafePublicRedirectHandler())
    eff_timeout = max(0.5, min(float(timeout_sec), 5.0))
    try:
        req = urllib.request.Request(target, headers=headers, method="HEAD")
        with opener.open(req, timeout=eff_timeout) as resp:
            status = getattr(resp, "status", 200)
            ct = str(resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            return (200 <= int(status) < 300) and ct.startswith("image/")
    except urllib.error.HTTPError as exc:
        if exc.code == 405:
            try:
                get_headers = dict(headers)
                get_headers["Range"] = "bytes=0-0"
                req_get = urllib.request.Request(target, headers=get_headers, method="GET")
                with opener.open(req_get, timeout=eff_timeout) as resp:
                    status = getattr(resp, "status", 200)
                    ct = str(resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                    return (200 <= int(status) < 300) and ct.startswith("image/")
            except Exception:
                return False
        return False
    except Exception:
        return False


def resolve_video_thumbnail_url(
    url: str,
    *,
    candidate_thumbnail_url: str = "",
    referer: str = "",
    user_agent: str = "",
    cookies_from_browser: Optional[str] = None,
    cookies_path: Optional[str | Path] = None,
    timeout_sec: float = 12.0,
) -> tuple[str, str]:
    """
    三層影片封面圖片解析器，回傳 (最佳封面圖片網址, 影片標題)：
    1. YouTube 專屬高畫質推導：maxresdefault.jpg -> sddefault.jpg -> hqdefault.jpg（驗證 200 且 image/*）。
    2. 驗證插件端 DOM / Meta 探測傳入的 candidate_thumbnail_url（防 SSRF 且確認 image/*）。
    3. 本機 yt-dlp --dump-single-json --skip-download 備援（挑解析度最高之有效圖片）。
    三層皆無有效封面時回傳 ("", "")。
    """
    _assert_network_allowed()
    from local_bridge import _is_valid_bridge_url

    target = str(url or "").strip()
    if _THUMB_AVATAR_EXCLUDE_RE.search(target) or _THUMB_AVATAR_EXCLUDE_RE.search(str(candidate_thumbnail_url or "")):
        raise ValueError(t("bridge.thumbnail_avatar"))
    if not candidate_thumbnail_url and _YT_CHANNEL_RE.search(target):
        raise ValueError(t("bridge.thumbnail_channel"))
    if not target or not _is_valid_bridge_url(target):
        return "", ""

    # 第一層：YouTube 專屬最高畫質推導
    yt_vid = _extract_youtube_video_id_strict(target)
    if yt_vid:
        for variant in ("maxresdefault.jpg", "sddefault.jpg", "hqdefault.jpg"):
            cand = f"https://i.ytimg.com/vi/{yt_vid}/{variant}"
            if _probe_public_image_url(cand, user_agent=user_agent, timeout_sec=3.0):
                return cand, ""

    # 第二層：插件端傳入之 DOM / Meta 封面候選驗證（排除頭像與 Twitch 通用紫色 Logo）
    cand_thumb = str(candidate_thumbnail_url or "").strip()
    if (
        cand_thumb
        and _is_valid_bridge_url(cand_thumb)
        and not _THUMB_AVATAR_EXCLUDE_RE.search(cand_thumb)
        and not _is_twitch_generic_logo_url(cand_thumb)
    ):
        if _probe_public_image_url(cand_thumb, referer=referer or target, user_agent=user_agent, timeout_sec=3.0):
            return cand_thumb, ""

    # 第三層：本機 yt-dlp 中繼資料備援（Bilibili / Twitch / X / IG / TikTok / 手動貼上網址等）
    yt_title = ""
    try:
        with resolve_browser_auth(cookies_from_browser, cookies_path) as (eff_browser, eff_cookies):
            cmd = [
                _get_yt_dlp_bin(),
                *_get_js_runtime_args(),
                "--no-playlist",
                "--skip-download",
                "--dump-single-json",
                "--no-warnings",
                "--no-check-formats",
                "--ignore-no-formats-error",
                "--socket-timeout", "10",
                "--retries", "1",
            ]
            if _should_attach_custom_http_headers(target):
                if referer and _is_valid_bridge_url(referer):
                    cmd.extend(_build_ytdlp_custom_header_args(referer, ""))
                if user_agent:
                    cmd.extend(_build_ytdlp_custom_header_args("", user_agent))
            if eff_browser:
                cmd.extend(["--cookies-from-browser", eff_browser])
            elif eff_cookies is not None:
                cmd.extend(["--cookies", str(eff_cookies)])
            cmd.extend(["--", target])
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=_build_tool_subprocess_env(),
                timeout=timeout_sec,
                **_win_no_window_kwargs(),
            )
        if proc.returncode == 0 and (proc.stdout or "").strip():
            data: dict[str, Any] = {}
            for line in reversed(proc.stdout.strip().splitlines()):
                s = line.strip()
                if s.startswith("{") and s.endswith("}"):
                    data = json.loads(s)
                    break
            if isinstance(data, dict):
                yt_title = str(data.get("title") or "").strip()
                ranked: List[tuple[int, int, str]] = []
                raw_thumbs = data.get("thumbnails")
                if isinstance(raw_thumbs, list):
                    for idx_t, item in enumerate(raw_thumbs):
                        if not isinstance(item, dict):
                            continue
                        tu = str(item.get("url") or "").strip()
                        if (
                            not tu
                            or not _is_valid_bridge_url(tu)
                            or _THUMB_AVATAR_EXCLUDE_RE.search(tu)
                            or _is_twitch_generic_logo_url(tu)
                        ):
                            continue
                        w = int(item.get("width") or 0)
                        h = int(item.get("height") or 0)
                        pref = int(item.get("preference") or 0)
                        ranked.append((w * h, pref * 1000 + idx_t, tu))
                ranked.sort(key=lambda x: (x[0], x[1]), reverse=True)
                main_thumb = str(data.get("thumbnail") or "").strip()
                ordered_urls = [u for _, _, u in ranked]
                if (
                    main_thumb
                    and _is_valid_bridge_url(main_thumb)
                    and not _THUMB_AVATAR_EXCLUDE_RE.search(main_thumb)
                    and not _is_twitch_generic_logo_url(main_thumb)
                ):
                    if main_thumb not in ordered_urls:
                        ordered_urls.append(main_thumb)
                for tu in ordered_urls[:5]:
                    if _probe_public_image_url(tu, referer=referer or target, user_agent=user_agent, timeout_sec=3.0):
                        return tu, yt_title
    except Exception:
        pass

    # Twitch 直播預覽圖備援（僅在開台直播時回傳 200 image/*；離線 404 則不回傳假圖）
    tw_ch = extract_twitch_channel_name(target)
    if tw_ch:
        for res_tag in ("1920x1080", "1280x720"):
            live_prev = f"https://static-cdn.jtvnw.net/previews-ttv/live_user_{tw_ch.lower()}-{res_tag}.jpg"
            if _probe_public_image_url(live_prev, referer=referer or target, user_agent=user_agent, timeout_sec=3.0):
                return live_prev, yt_title

    return "", ""


_TWITCH_AVATAR_CDN_RE = re.compile(
    r"^(https?://static-cdn\.jtvnw\.net/jtv_user_pictures/.+-profile_image-)(\d+)x(\d+)(\.(?:png|jpe?g|webp))(?:\?.*)?$",
    re.I,
)
_TWITCH_AVATAR_IN_HTML_RE = re.compile(
    r"https?://static-cdn\.jtvnw\.net/jtv_user_pictures/[^\"'\s<>]+-profile_image-\d+x\d+\.(?:png|jpe?g|webp)",
    re.I,
)
_TWITCH_NON_CHANNEL_PATHS = frozenset({
    "directory", "downloads", "jobs", "p", "search", "settings", "subscriptions",
    "videos", "clip", "clips", "moderator", "popout", "u", "wallet", "inventory",
    "drops", "turbo", "prime", "login", "signup", "about", "store", "friends",
    "messages", "payments", "broadcast", "manager", "dashboard", "activate",
})


def extract_twitch_channel_name(url: str) -> str:
    """從 Twitch 頻道首頁網址擷取頻道名稱（排除 /videos/、/clip/、/directory/ 等非頻道頁）。"""
    try:
        sp = urllib.parse.urlsplit(str(url or "").strip())
    except ValueError:
        return ""
    host = (sp.hostname or "").lower().rstrip(".")
    if host not in ("twitch.tv", "www.twitch.tv", "m.twitch.tv"):
        return ""
    parts = [p for p in (sp.path or "").split("/") if p]
    if not parts:
        return ""
    if len(parts) > 2:
        return ""
    if len(parts) == 2 and parts[1].lower() not in ("home", "about"):
        return ""
    cand = parts[0].strip()
    if not cand or cand.lower() in _TWITCH_NON_CHANNEL_PATHS:
        return ""
    if not re.match(r"^[A-Za-z0-9_]{2,32}$", cand):
        return ""
    return cand


def resolve_twitch_avatar_high_res_url(
    url: str,
    *,
    referer: str = "",
    user_agent: str = "",
    timeout_sec: float = 3.0,
) -> str:
    """
    Twitch CDN 頭像網址高畫質自動升格（600x600 -> 300x300 -> 原網址）：
    - 已達 >= 600x600 時直接回傳原網址不重複探測。
    - 探測時嚴格套用公開 http(s):// 防 SSRF 與重導向檢查，失敗則優雅退回原網址。
    """
    _assert_network_allowed()
    from local_bridge import _is_valid_bridge_url

    raw = str(url or "").strip()
    if not raw or not _is_valid_bridge_url(raw):
        return raw
    m = _TWITCH_AVATAR_CDN_RE.match(raw)
    if not m:
        return raw
    prefix, w_str, h_str, ext = m.groups()
    try:
        cur_w, cur_h = int(w_str), int(h_str)
    except ValueError:
        return raw
    if cur_w >= 600 and cur_h >= 600:
        return raw

    candidates: List[str] = []
    if cur_w < 600 or cur_h < 600:
        candidates.append(f"{prefix}600x600{ext}")
    if cur_w < 300 or cur_h < 300:
        candidates.append(f"{prefix}300x300{ext}")

    for cand in candidates:
        if _probe_public_image_url(cand, referer=referer, user_agent=user_agent, timeout_sec=timeout_sec):
            return cand
    return raw


def resolve_twitch_channel_avatar_url(
    channel_url: str,
    *,
    user_agent: str = "",
    timeout_sec: float = 6.0,
) -> tuple[str, str]:
    """從 Twitch 頻道首頁安全擷取頭像（og:image 或 profile_image）並自動升格高畫質，回傳 (avatar_url, channel_name)。"""
    _assert_network_allowed()
    from local_bridge import _SafePublicRedirectHandler, _is_valid_bridge_url, _is_valid_bridge_url_resolved

    target = str(channel_url or "").strip()
    channel = extract_twitch_channel_name(target)
    if not channel or not _is_valid_bridge_url_resolved(target):
        return "", ""

    safe_ua = _sanitize_http_header_value(user_agent, 512) or (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    headers = {
        "User-Agent": safe_ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,zh-TW;q=0.8",
    }
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _SafePublicRedirectHandler())
    eff_timeout = max(1.0, min(float(timeout_sec), 10.0))
    html_text = ""
    try:
        req = urllib.request.Request(target, headers=headers, method="GET")
        with opener.open(req, timeout=eff_timeout) as resp:
            raw_bytes = resp.read(512 * 1024)
            html_text = raw_bytes.decode("utf-8", errors="ignore")
    except Exception:
        return "", channel

    if not html_text:
        return "", channel

    cand_urls: List[str] = []
    # 1. 優先檢索 <meta property="og:image" content="...">（只接受 jtv_user_pictures/...profile_image...，過濾全站紫色 Logo）
    for m in re.finditer(r"<meta\b[^>]*property=[\"']og:image[\"'][^>]*>", html_text, re.I):
        tag = m.group(0)
        cm = re.search(r"content=[\"']([^\"']+)[\"']", tag, re.I)
        if cm:
            u = cm.group(1).strip()
            if _is_valid_bridge_url(u) and _is_twitch_profile_image_url(u):
                cand_urls.append(u)
    # 2. 次之檢索頁面中的 static-cdn.jtvnw.net/jtv_user_pictures/...-profile_image-...
    for m in _TWITCH_AVATAR_IN_HTML_RE.finditer(html_text):
        u = m.group(0).strip()
        if _is_valid_bridge_url(u) and _is_twitch_profile_image_url(u) and u not in cand_urls:
            cand_urls.append(u)

    for raw_cand in cand_urls[:4]:
        upgraded = resolve_twitch_avatar_high_res_url(
            raw_cand, referer=target, user_agent=user_agent, timeout_sec=3.0
        )
        if upgraded and _is_valid_bridge_url(upgraded):
            return upgraded, channel
    return "", channel


def download_image_or_gif(
    url: str,
    output_dir: str | Path,
    webp_action: str = "png",
    custom_filename: str = "",
    cookies_from_browser: Optional[str] = None,
    cookies_path: Optional[str | Path] = None,
    cancel_token: Optional[DownloadCancelToken] = None,
    log: Optional[Callable[[str], None]] = None,
    referer: str = "",
    user_agent: str = "",
) -> List[Path]:
    """
    下載圖片與 GIF（支援直連圖片/GIF/WebP 與社群貼文頁如 X / IG / Threads / FB / 微博）：
    - webp_action: 'png'（若為 WebP 直接轉 PNG 下載）| 'jpg'（轉 JPEG）| 'keep'（保留原檔）
    回傳實際儲存的檔案路徑清單（精準去重，不重複抓取縮圖，支援中途停止還原）。
    """
    _assert_network_allowed()
    from local_bridge import _is_valid_bridge_url_resolved

    url = extract_first_url(url) or url.strip()
    if not url or not _is_valid_bridge_url_resolved(url):
        raise ValueError(tr_log("不允許的圖片或網頁網址（僅允許公開 http/https 網址）。"))
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    before_snapshot = set(out_dir.rglob("*"))

    def _check_cancel() -> None:
        if cancel_token is not None and cancel_token.is_cancelled():
            _cleanup_new_entries(out_dir, before_snapshot)
            raise DownloadCancelledError("使用者已中途停止下載，已清理暫存檔並恢復下載前狀態。")

    _check_cancel()
    headers = {
        "User-Agent": _sanitize_http_header_value(user_agent, 512) or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        "Accept": "image/avif,image/webp,image/apng,image/*,text/html;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
    }
    safe_ref = _sanitize_http_header_value(referer, 2048)
    if safe_ref and safe_ref.lower().startswith(("http://", "https://")):
        headers["Referer"] = safe_ref

    safe_custom = sanitize_download_title(custom_filename)[:60] if custom_filename.strip() else ""

    saved_files: List[Path] = []
    with resolve_browser_auth(cookies_from_browser, cookies_path, log=log) as (_eff_b, eff_ck):
        opener = _build_cookie_opener(eff_ck)

        def _download_direct(media_url: str, fallback_stem: str, force_gif: bool = False) -> Optional[Path]:
            _check_cancel()
            if not media_url or not _is_valid_bridge_url_resolved(media_url):
                return None
            req = urllib.request.Request(media_url, headers=headers)
            with opener.open(req, timeout=25) as resp:
                ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                raw = _read_bounded_response(resp, _MAX_IMAGE_HTTP_BYTES, label="圖片／媒體下載")
            _check_cancel()
            if not raw:
                return None

            ext = _MIME_TO_EXT.get(ctype, "")
            if not ext:
                url_path = urllib.parse.urlsplit(media_url).path
                suf = Path(url_path).suffix.lower()
                if suf in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".mp4"):
                    ext = ".jpg" if suf == ".jpeg" else suf
            if not ext and ctype.startswith("video/"):
                ext = ".mp4"
            if not ext:
                return None

            url_stem = Path(urllib.parse.urlsplit(media_url).path).stem
            stem = safe_custom if safe_custom else (url_stem if (url_stem and len(url_stem) >= 3) else fallback_stem)
            dst = _unique_save_path(out_dir, stem, ext)
            dst.write_bytes(raw)

            # 若抓到的是社群無聲動圖 MP4（如 X/Twitter tweet_video），直接轉成單一張 .gif 並刪掉暫存 mp4
            if ext == ".mp4" and (force_gif or "tweet_video" in media_url.lower() or "gif" in media_url.lower()):
                gif_dst = dst.with_suffix(".gif")
                if _mp4_to_gif(dst, gif_dst):
                    try:
                        dst.unlink()
                    except Exception:
                        pass
                    return gif_dst

            # 若為 WebP 且使用者設定直接轉 PNG / JPEG 下載
            if ext == ".webp" and webp_action in ("png", "jpg"):
                converted = convert_webp_file(dst, target_format=webp_action, output_dir=out_dir, delete_original=True)
                if log:
                    log(tr_log(f"  -> [WebP 自動轉檔] {dst.name} => {converted.name}"))
                return converted
            return dst

        # 1. X / Twitter 單篇推文：優先使用精準 API，只抓該推文本身的媒體（絕不重複或抓到封面縮圖）
        x_media = _fetch_x_status_media(url, opener, headers)
        if x_media:
            m_id = _X_STATUS_RE.search(url)
            base_stem = f"x_{m_id.group(1)}" if m_id else f"x_{int(time.time())}"
            seen_keys: set[str] = set()
            for idx, (mtype, mu) in enumerate(x_media, start=1):
                ckey = _canonical_media_key(mu)
                if ckey in seen_keys:
                    continue
                seen_keys.add(ckey)
                try:
                    f = _download_direct(mu, f"{base_stem}_{idx}", force_gif=(mtype == "gif"))
                    if f is not None:
                        saved_files.append(f)
                except Exception:
                    continue
            if saved_files:
                return saved_files

        # 2. 直連圖片／GIF 或一般 HTML 網頁
        req0 = urllib.request.Request(url, headers=headers)
        with opener.open(req0, timeout=25) as resp0:
            ctype0 = (resp0.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            max_b0 = _MAX_IMAGE_HTTP_BYTES if ctype0.startswith("image/") else _MAX_HTML_HTTP_BYTES
            data0 = _read_bounded_response(resp0, max_b0, label="圖片／網頁下載")

        if ctype0.startswith("image/"):
            ext = _MIME_TO_EXT.get(ctype0, ".png")
            url_stem = safe_custom if safe_custom else (Path(urllib.parse.urlsplit(url).path).stem or f"image_{int(time.time())}")
            dst = _unique_save_path(out_dir, url_stem, ext)
            dst.write_bytes(data0)
            if ext == ".webp" and webp_action in ("png", "jpg"):
                dst = convert_webp_file(dst, target_format=webp_action, output_dir=out_dir, delete_original=True)
                if log:
                    log(tr_log(f"  -> [WebP 自動轉檔] 已轉存為 {dst.name}"))
            saved_files.append(dst)
            return saved_files

        html = data0.decode("utf-8", errors="ignore")
        m_title = re.search(r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
        page_stem = sanitize_download_title(m_title.group(1)) if m_title else f"media_{int(time.time())}"

        # 若 HTML 含 tweet_video 動圖，只抓第一支唯一動圖，不再額外抓取封面靜態縮圖
        gif_matches = re.findall(r'https?://video\.twimg\.com/tweet_video/[A-Za-z0-9_-]+\.mp4', html)
        if gif_matches:
            seen_g: set[str] = set()
            for mu in gif_matches:
                ckey = _canonical_media_key(mu)
                if ckey in seen_g:
                    continue
                seen_g.add(ckey)
                f = _download_direct(mu, page_stem, force_gif=True)
                if f is not None:
                    saved_files.append(f)
                    break
            if saved_files:
                return saved_files

        # 一般網頁：只取不重複的 og:image / twitter:image 主圖（最多 1 張，避免把縮圖與同圖抓多次）
        meta_urls: List[str] = []
        for pat in (
            r'<meta[^>]+property=["\']og:image(?::secure_url)?["\'][^>]+content=["\']([^"\']+)["\']',
            r'<meta[^>]+name=["\']twitter:image(?::src)?["\'][^>]+content=["\']([^"\']+)["\']',
        ):
            for m in re.finditer(pat, html, re.IGNORECASE):
                meta_urls.append(m.group(1).replace("&amp;", "&").replace("\\/", "/"))

        seen_keys = set()
        for mu in meta_urls:
            if not mu.startswith("http"):
                continue
            if any(skip in mu.lower() for skip in ("profile_images", "favicon", "emoji", "/icon", "tweet_video_thumb")) or _is_twitch_generic_logo_url(mu):
                continue
            ckey = _canonical_media_key(mu)
            if ckey in seen_keys:
                continue
            seen_keys.add(ckey)
            try:
                f = _download_direct(mu, page_stem)
                if f is not None:
                    saved_files.append(f)
                    break
            except Exception:
                continue

    if not saved_files:
        raise RuntimeError(
            tr_log("找不到可下載的圖片或 GIF（部分社群貼文需先在頂部點「登入帳號」登入該平台，或請右鍵「複製圖片位址」貼上）。")
        )
    return saved_files


_PY_REACTION_KW = (
    "笑死", "救命", "哭啊", "好耶", "太神", "傻眼", "破防", "真假", "可愛", "好可愛",
    "大爆笑", "崩潰", "😂", "🤣", "👏", "🔥",
)


def _py_extract_chat_events(chat_json_path: str | Path) -> List[Tuple[int, str, int]]:
    """純 Python 彈幕解析備援（跨電腦未編譯 rust_core 時使用），支援 YouTube JSONL 與 B站 XML"""
    p = Path(chat_json_path)
    if not p.is_file():
        return []
    events: List[Tuple[int, str, int]] = []
    if p.suffix.lower() == ".xml":
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
            for m in re.finditer(r'<d\s+p="([^"]+)"[^>]*>([^<]+)</d>', text):
                parts = m.group(1).split(",")
                if parts:
                    sec = int(float(parts[0]))
                    if sec >= 0:
                        events.append((sec, html_lib.unescape(m.group(2)).strip(), 0))
        except Exception:
            pass
        return events

    try:
        with p.open("r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                s = line.strip()
                if not s or not s.startswith("{"):
                    continue
                try:
                    obj = json.loads(s)
                except Exception:
                    continue
                if "time_in_seconds" in obj:
                    sec = int(float(obj.get("time_in_seconds") or 0))
                    msg = str(obj.get("message") or "").strip()
                    if sec >= 0 and msg:
                        events.append((sec, msg, max(0, int(obj.get("emote_count") or 0))))
                    continue
                replay = obj.get("replayChatItemAction")
                if isinstance(replay, dict):
                    ms = replay.get("videoOffsetTimeMsec")
                    if ms is None:
                        continue
                    sec = int(int(ms) // 1000)
                    if sec < 0:
                        continue
                    msg_parts: List[str] = []
                    emote_count = 0
                    for act in replay.get("actions") or []:
                        item = (act.get("addChatItemAction") or {}).get("item") or {}
                        renderer = (
                            item.get("liveChatTextMessageRenderer")
                            or item.get("liveChatPaidMessageRenderer")
                            or {}
                        )
                        for run in (renderer.get("message") or {}).get("runs") or []:
                            if "text" in run:
                                msg_parts.append(str(run["text"]))
                            elif "emoji" in run:
                                emote_count += 1
                                shortcuts = (run["emoji"] or {}).get("shortcuts") or []
                                if shortcuts:
                                    msg_parts.append(str(shortcuts[0]))
                    msg = "".join(msg_parts).strip()
                    if msg:
                        events.append((sec, msg, emote_count))
    except Exception:
        pass
    return events


def _py_analyze_chat_buckets(
    chat_json_path: str | Path,
    multiplier: float = 2.5,
    top_k: int = 30,
    fixed_threshold: Optional[int] = None,
) -> List[Tuple[int, int, List[str]]]:
    """純 Python 10 秒滑動視窗彈幕熱點預篩備援（無需 rust_core 即可於任意電腦執行）"""
    events = _py_extract_chat_events(chat_json_path)
    if not events:
        return []
    buckets: dict[int, List[str]] = {}
    scores: dict[int, float] = {}
    for sec, msg, emote_count in events:
        b = (sec // 10) * 10
        low = msg.lower()
        w = 1.0
        if any(k in low for k in _PY_REACTION_KW):
            w += 1.0
        emote_matches = len(re.findall(r":[A-Za-z0-9_-]+:", msg))
        w += min(max(emote_matches, emote_count), 3) * 0.75
        if re.search(r"[?？!！]{2,}", msg):
            w += 0.75
        scores[b] = scores.get(b, 0) + w
        lst = buckets.setdefault(b, [])
        if len(lst) < 8:
            lst.append(msg[:60])

    if not scores:
        return []
    if fixed_threshold is not None:
        thresh = max(1, int(fixed_threshold))
        hits = [(b, int(round(sc)), buckets.get(b, [])) for b, sc in sorted(scores.items()) if sc >= thresh]
        return hits

    vals = list(scores.values())
    baseline = max(3.0, statistics.median(vals))
    thresh = max(6.0, baseline * max(1.2, float(multiplier)))
    def _local_ratio(bucket: int, score: float) -> float:
        local_base = (scores.get(bucket - 10, 0.0) + scores.get(bucket + 10, 0.0)) / 2.0
        return score / max(1.0, local_base)

    ranked = sorted(
        [(b, sc, buckets.get(b, [])) for b, sc in scores.items()
         if sc >= thresh or _local_ratio(b, sc) >= max(2.0, float(multiplier))],
        key=lambda x: (_local_ratio(x[0], x[1]), x[1]),
        reverse=True,
    )
    if not ranked:
        ranked = sorted(
            [(b, sc, buckets.get(b, [])) for b, sc in scores.items()],
            key=lambda x: x[1],
            reverse=True,
        )
    picked = ranked[: max(1, int(top_k) * 3)]
    picked.sort(key=lambda x: x[0])
    return [(b, int(round(sc)), samples) for b, sc, samples in picked]


def scan_hotspots_dynamic(
    chat_json_path: str | Path,
    multiplier: float = 2.5,
    top_k: int = 30,
) -> List[Tuple[int, int, List[str]]]:
    """
    使用目前更新版 Python 引擎（新版反應權重 + 局部突波）。
    回傳 [(秒數, 加權熱度分數, 彈幕抽樣清單), ...]。
    """
    # Python 版為目前最新邏輯，避免舊版已載入的 .pyd 遮蔽更新。
    return _py_analyze_chat_buckets(chat_json_path, multiplier=multiplier, top_k=top_k)


def scan_hotspots(chat_json_path: str | Path, threshold: int = 15) -> List[Tuple[int, int, List[str]]]:
    """
    優先呼叫 Rust 原生模組極速掃描彈幕熱點；若未編譯 rust_core 則自動使用純 Python 備援。
    回傳 [(秒數, 彈幕數, 彈幕抽樣清單), ...]。
    """
    if rust_core is None or not hasattr(rust_core, "analyze_yt_chat_file"):
        return _py_analyze_chat_buckets(chat_json_path, fixed_threshold=threshold)
    raw = list(rust_core.analyze_yt_chat_file(str(chat_json_path), int(threshold)))
    normalized: List[Tuple[int, int, List[str]]] = []
    for item in raw:
        if len(item) >= 3:
            normalized.append((int(item[0]), int(item[1]), list(item[2])))
        else:
            normalized.append((int(item[0]), int(item[1]), []))
    return normalized


def load_youtube_heatmap(video_or_info_path: Path) -> List[dict[str, float]]:
    """
    從影片同目錄的 yt-dlp *.info.json 讀取 YouTube「最多人重播（Most Replayed）」熱力圖資料。
    回傳依 start_time 排序的 [{"start_time": float, "end_time": float, "value": float}, ...]；若無則回傳 []。
    """
    p = Path(video_or_info_path)
    candidates: List[Path] = []
    if p.is_file() and p.name.endswith(".info.json"):
        candidates.append(p)
    elif p.is_file():
        same_stem = p.with_suffix(".info.json")
        if same_stem.is_file():
            candidates.append(same_stem)
        candidates.extend(sorted(p.parent.glob("*.info.json")))
    elif p.is_dir():
        candidates.extend(sorted(p.glob("*.info.json")))

    seen: set[Path] = set()
    for cand in candidates:
        if cand in seen or not cand.is_file():
            continue
        seen.add(cand)
        try:
            data = json.loads(cand.read_text(encoding="utf-8", errors="ignore"))
            raw_hm = data.get("heatmap")
            if not isinstance(raw_hm, list) or not raw_hm:
                continue
            cleaned: List[dict[str, float]] = []
            for item in raw_hm:
                if not isinstance(item, dict):
                    continue
                st = float(item.get("start_time") or 0.0)
                et = float(item.get("end_time") or st)
                val = max(0.0, min(1.0, float(item.get("value") or 0.0)))
                if et > st:
                    cleaned.append({"start_time": st, "end_time": et, "value": val})
            if cleaned:
                cleaned.sort(key=lambda x: x["start_time"])
                return cleaned
        except Exception:
            continue
    return []


def extract_heatmap_hotspots(
    heatmap: List[dict[str, float]],
    top_k: int = 12,
    min_value: float = 0.45,
) -> List[Tuple[int, int, List[str]]]:
    """將 YouTube 重播熱力圖峰值轉為與彈幕掃描相容的 [(秒數, 熱度分, 標記文字), ...]"""
    if not heatmap:
        return []
    strong = [h for h in heatmap if h["value"] >= min_value]
    if not strong:
        strong = sorted(heatmap, key=lambda x: x["value"], reverse=True)[: max(3, top_k)]
    strong.sort(key=lambda x: x["value"], reverse=True)
    picked = strong[: max(top_k * 3, 18)]
    out: List[Tuple[int, int, List[str]]] = []
    for h in picked:
        mid = int(round((h["start_time"] + h["end_time"]) * 0.5))
        pct = int(round(h["value"] * 100))
        out.append((mid, max(10, pct), [f"[YouTube 最多人重播熱點 (熱度 {pct}%)]"]))
    out.sort(key=lambda x: x[0])
    return out


def fuse_heatmap_into_clusters(
    clusters: List[HotspotCluster],
    heatmap: List[dict[str, float]],
    top_k: int = 10,
    merge_gap_sec: int = 45,
) -> tuple[List[HotspotCluster], int]:
    """
    將 YouTube 重播熱力圖融合進現有熱點群組：
    1. 對既有彈幕／音軌熱點附上 heatmap_score 並依重播熱度適度加權
    2. 補入「彈幕未覆蓋但觀眾高頻重播」的獨立高光片段
    回傳 (融合後群組清單, 新補入的高重播熱點數)
    """
    if not heatmap:
        return list(clusters), 0

    def _max_hm_in_window(s_sec: int, e_sec: int) -> float:
        lo = float(s_sec - 15)
        hi = float(e_sec + 15)
        best = 0.0
        for h in heatmap:
            if h["end_time"] >= lo and h["start_time"] <= hi:
                if h["value"] > best:
                    best = h["value"]
        return best

    fused = list(clusters)
    for c in fused:
        hm_val = _max_hm_in_window(c.start_sec, c.end_sec)
        if hm_val > 0.0:
            c.heatmap_score = round(hm_val, 3)
            c.total_count = int(round(c.total_count * (1.0 + 0.45 * hm_val)))
            c.peak_count = int(round(c.peak_count * (1.0 + 0.35 * hm_val)))
            if hm_val >= 0.55:
                tag = f"[YouTube 重播熱度 {int(round(hm_val * 100))}%]"
                if tag not in c.sample_chats:
                    c.sample_chats.append(tag)

    min_v = 0.58 if fused else 0.35
    hm_raw = extract_heatmap_hotspots(heatmap, top_k=max(top_k, 10), min_value=min_v)
    hm_clusters = merge_hotspots(hm_raw, merge_gap_sec=merge_gap_sec, top_k=max(top_k, 10))
    ref_base = max((c.total_count for c in fused), default=100)
    added = 0
    for hc in hm_clusters:
        hm_val = _max_hm_in_window(hc.start_sec, hc.end_sec)
        hc.heatmap_score = round(hm_val, 3) if hm_val > 0 else None
        overlaps = any(
            not (hc.end_sec + merge_gap_sec < ec.start_sec or hc.start_sec - merge_gap_sec > ec.end_sec)
            for ec in fused
        )
        if not overlaps:
            if fused:
                hc.total_count = max(hc.total_count, int(ref_base * (0.65 + 0.35 * hm_val)))
            fused.append(hc)
            added += 1

    if len(fused) > top_k:
        fused = select_top_k_balanced(fused, top_k=top_k)
    fused.sort(key=lambda x: x.peak_sec)
    return fused, added


def select_top_k_balanced(
    clusters: List[HotspotCluster],
    top_k: int,
    segment_sec: int = 3600,
) -> List[HotspotCluster]:
    """
    長台平衡 Top-K 選擇（每小時保底 1 名 ＋ 剩餘名額全場自由競爭）：
    1. 每個「確實有過門檻且非靜音離席」的 1 小時區段，保底選出該區段分數最高的 1 個熱點，
       避免長台後半場因同接下降或前半場爆量而被淹沒；
    2. 若某時段完全沒有過門檻熱點，則不硬塞水段落；
    3. 剩餘名額全部由全場候選點依分數自由競爭，確保前半場連續神回不會被平淡時段擠掉。
    """
    if top_k <= 0 or len(clusters) <= top_k:
        return sorted(clusters, key=lambda c: c.start_sec)

    by_seg: dict[int, List[HotspotCluster]] = {}
    for c in clusters:
        seg = max(0, c.peak_sec) // max(60, segment_sec)
        by_seg.setdefault(seg, []).append(c)

    # 階段 1：每個有有效熱點的時段保底取 1 名（排除近靜音離席點）
    guaranteed: List[HotspotCluster] = []
    for seg_list in by_seg.values():
        valid = [c for c in seg_list if c.audio_mean_db is None or c.audio_mean_db >= -45.0]
        if not valid:
            continue
        best = max(valid, key=lambda c: (c.peak_count, c.total_count))
        guaranteed.append(best)

    if len(guaranteed) >= top_k:
        guaranteed.sort(key=lambda c: (c.peak_count, c.total_count), reverse=True)
        selected = guaranteed[:top_k]
    else:
        selected = list(guaranteed)
        picked_ids = {id(c) for c in selected}
        # 階段 2：剩餘名額全場自由競爭
        rest = [c for c in clusters if id(c) not in picked_ids]
        rest.sort(key=lambda c: (c.peak_count, c.total_count), reverse=True)
        selected.extend(rest[: top_k - len(selected)])

    selected.sort(key=lambda c: c.start_sec)
    return selected


def merge_hotspots(
    hotspots: List[Tuple[Any, ...]],
    merge_gap_sec: int = 90,
    top_k: int = 8,
) -> List[HotspotCluster]:
    """
    將相鄰（間距 <= merge_gap_sec 秒）的熱點區間合併成同一個事件群組，
    並彙整代表性彈幕抽樣供 Gemini 判斷笑點脈絡。
    """
    if not hotspots:
        return []

    def _unpack(pt: Tuple[Any, ...]) -> Tuple[int, int, List[str]]:
        if len(pt) >= 3:
            return int(pt[0]), int(pt[1]), list(pt[2])
        return int(pt[0]), int(pt[1]), []

    sorted_pts = sorted((_unpack(p) for p in hotspots), key=lambda x: x[0])
    clusters: List[HotspotCluster] = []

    cur_start, cur_count, cur_samples = sorted_pts[0]
    cur_end = cur_start
    cur_peak_sec = cur_start
    cur_peak_count = cur_count
    cur_total = cur_count
    cur_peak_samples = list(cur_samples[:10])
    cur_all_samples = list(cur_samples[:12])

    def _build_samples(peak_s: List[str], all_s: List[str]) -> List[str]:
        """優先保留峰值秒數當下的代表性彈幕，再補齊同群組其他抽樣"""
        merged: List[str] = []
        seen: set[str] = set()
        for msg in peak_s + all_s:
            if msg not in seen:
                seen.add(msg)
                merged.append(msg)
            if len(merged) >= 12:
                break
        return merged

    for sec, count, samples in sorted_pts[1:]:
        if sec - cur_end <= merge_gap_sec:
            cur_end = sec
            cur_total += count
            if len(cur_all_samples) < 12:
                for s in samples:
                    if len(cur_all_samples) >= 12:
                        break
                    cur_all_samples.append(s)
            if count > cur_peak_count:
                cur_peak_count = count
                cur_peak_sec = sec
                cur_peak_samples = list(samples[:10])
        else:
            clusters.append(
                HotspotCluster(
                    peak_sec=cur_peak_sec,
                    peak_count=cur_peak_count,
                    start_sec=cur_start,
                    end_sec=cur_end,
                    total_count=cur_total,
                    sample_chats=_build_samples(cur_peak_samples, cur_all_samples),
                )
            )
            cur_start = cur_end = cur_peak_sec = sec
            cur_peak_count = cur_total = count
            cur_peak_samples = list(samples[:10])
            cur_all_samples = list(samples[:12])

    clusters.append(
        HotspotCluster(
            peak_sec=cur_peak_sec,
            peak_count=cur_peak_count,
            start_sec=cur_start,
            end_sec=cur_end,
            total_count=cur_total,
            sample_chats=_build_samples(cur_peak_samples, cur_all_samples),
        )
    )

    # 長台平衡 Top-K（每小時保底 1 名 ＋ 剩餘名額全場自由競爭）
    return select_top_k_balanced(clusters, top_k=top_k)


def measure_audio_volume(
    video_path: str | Path,
    center_sec: int,
    radius_sec: int = 20,
) -> tuple[Optional[float], Optional[float]]:
    """
    透過 FFmpeg volumedetect 快速量測指定時間前後的 (mean_db, max_db)。
    僅讀取局部 40 秒音軌，單點耗時約 0.1~0.2 秒。
    """
    start_s = max(0, int(center_sec - radius_sec))
    dur_s = max(5, int(radius_sec * 2))
    cmd = [
        get_ffmpeg_bin(),
        "-hide_banner",
        "-ss", str(start_s),
        "-t", str(dur_s),
        "-i", str(video_path),
        "-vn",
        "-af", "volumedetect",
        "-f", "null",
        "-",
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_build_tool_subprocess_env(),
            timeout=60,
            **_win_no_window_kwargs(),
        )
        stderr = proc.stderr or ""
        m_mean = _MEAN_VOL_RE.search(stderr)
        m_max = _MAX_VOL_RE.search(stderr)
        mean_db = float(m_mean.group(1)) if m_mean else None
        max_db = float(m_max.group(1)) if m_max else None
        return mean_db, max_db
    except Exception:
        return None, None


def count_chat_lines(chat_json_path: str | Path, limit: int = 200) -> int:
    """快速估算彈幕檔有效訊息筆數（支援 JSONL 與 B 站 XML，最多讀到 limit 筆即停）"""
    p = Path(chat_json_path)
    if not p.is_file():
        return 0
    try:
        if p.suffix.lower() == ".xml":
            text = p.read_text(encoding="utf-8", errors="ignore")
            return min(limit, text.count("<d "))
        cnt = 0
        with p.open("r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if line.strip():
                    cnt += 1
                    if cnt >= limit:
                        break
        return cnt
    except OSError:
        return 0


def scan_audio_hotspots(
    video_path: str | Path,
    bucket_sec: int = 5,
    top_k: int = 30,
    min_spike_db: float = 3.0,
    edge_skip_sec: int = 15,
    log: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    video_duration: Optional[float] = None,
) -> List[Tuple[int, int, List[str]]]:
    """
    全片音軌音量突波掃描（無彈幕或冷門小台自動備援）：
    透過 FFmpeg 將音軌以 4kHz 單聲道 PCM 串流解碼，計算每 bucket_sec 秒的 RMS 音量能量，
    抓出主播突然大笑、尖叫、破防或語氣劇烈起伏的高能量區間。
    回傳格式與 scan_hotspots_dynamic 相同：[(秒數, 突波分數, 抽樣說明), ...]。
    """
    vp = Path(video_path)
    if not vp.is_file():
        return []

    sample_rate = 4000
    bytes_per_sample = 2
    eff_bucket = max(1, int(bucket_sec))
    chunk_size = sample_rate * bytes_per_sample * eff_bucket

    total_dur = float(video_duration or 0.0)
    if total_dur <= 0.0 and progress_cb is not None:
        try:
            from media_ops import get_video_duration

            total_dur = float(get_video_duration(vp) or 0.0)
        except Exception:
            total_dur = 0.0

    cmd = [
        get_ffmpeg_bin(),
        "-hide_banner",
        "-loglevel", "error",
        "-i", str(vp),
        "-vn",
        "-ac", "1",
        "-ar", str(sample_rate),
        "-f", "s16le",
        "pipe:1",
    ]

    if log:
        log(tr_log("[音軌突波備援] 正在以 FFmpeg 快速掃描整場音軌音量突波..."))
    if progress_cb:
        progress_cb(0.0, tr_log("音軌突波掃描中..."))

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=_build_tool_subprocess_env(),
        **_win_no_window_kwargs(),
    )
    assert proc.stdout is not None

    from media_ops import compute_pcm16_rms

    bucket_dbs: List[float] = []
    aborted = False
    last_reported_pct = -5.0
    try:
        while True:
            chunk = proc.stdout.read(chunk_size)
            if not chunk:
                break
            # s16le 需對齊偶數位元組
            if len(chunk) % 2 == 1:
                chunk = chunk[:-1]
            if len(chunk) < sample_rate * bytes_per_sample:
                # 忽略尾端不足 1 秒的殘片
                continue
            rms = compute_pcm16_rms(chunk)
            db = 20.0 * math.log10(rms / 32768.0) if rms > 0 else -96.0
            bucket_dbs.append(db)
            if progress_cb and total_dur > 0.0:
                read_sec = len(bucket_dbs) * eff_bucket
                pct = min(98.0, (read_sec / total_dur) * 100.0)
                if pct - last_reported_pct >= 2.0:
                    last_reported_pct = pct
                    progress_cb(pct, tr_log(f"音軌突波掃描中 ({int(read_sec)}s / {int(total_dur)}s)..."))
    except Exception:
        aborted = True
        raise
    finally:
        if aborted and proc.poll() is None:
            DownloadCancelToken._kill_proc(proc, graceful=False)
        _finish_proc_safely(proc, wait_timeout=10.0)
    if progress_cb and bucket_dbs:
        progress_cb(100.0, tr_log("音軌突波掃描完成"))

    if not bucket_dbs:
        return []

    active_dbs = [d for d in bucket_dbs if d > -45.0]
    if not active_dbs:
        return []

    baseline_db = statistics.median(active_dbs)
    total_buckets = len(bucket_dbs)
    skip_buckets = (edge_skip_sec // bucket_sec) if (total_buckets * bucket_sec > edge_skip_sec * 4) else 0

    strict_candidates: List[Tuple[float, int, float]] = []
    fallback_candidates: List[Tuple[float, int, float]] = []

    for i in range(skip_buckets, total_buckets - skip_buckets):
        db = bucket_dbs[i]
        if db <= -45.0:
            continue
        lo = max(0, i - 3)
        hi = min(total_buckets, i + 4)
        neighbors = [bucket_dbs[j] for j in range(lo, hi) if j != i and bucket_dbs[j] > -60.0]
        local_avg = sum(neighbors) / len(neighbors) if neighbors else baseline_db

        above_base = db - baseline_db
        local_jump = max(0.0, db - local_avg)
        raw_score = above_base + 0.6 * local_jump

        if above_base >= min_spike_db or (above_base >= 1.5 and local_jump >= 4.0):
            strict_candidates.append((raw_score, i, db))
        elif above_base > 0.5:
            fallback_candidates.append((raw_score, i, db))

    chosen = strict_candidates if strict_candidates else fallback_candidates
    if not chosen:
        return []

    chosen.sort(key=lambda x: x[0], reverse=True)
    if top_k > 0 and len(chosen) > top_k:
        chosen = chosen[:top_k]

    results: List[Tuple[int, int, List[str]]] = []
    for raw_score, idx, db in chosen:
        sec = idx * bucket_sec
        above_base = db - baseline_db
        score_int = max(1, int(round(raw_score * 10)))
        results.append(
            (
                sec,
                score_int,
                [f"[音軌音量突波] 主播音量明顯飆升 ({db:.1f} dB，高於全場中位數 +{above_base:.1f} dB)"],
            )
        )

    results.sort(key=lambda x: x[0])
    if log:
        log(
            tr_log(f"[音軌突波備援] 全片掃描完成（基準音量 {baseline_db:.1f} dB，"
            f"共偵測到 {len(results)} 個高能量音軌突波區間）。")
        )
    return results


def merge_audio_fallback_clusters(
    chat_clusters: List[HotspotCluster],
    audio_clusters: List[HotspotCluster],
    merge_gap_sec: int = 90,
    top_k: int = 8,
) -> List[HotspotCluster]:
    """將音軌突波群組補入少量彈幕熱點清單（避開重複時間段）並依時間排序"""
    combined = list(chat_clusters)
    for ac in audio_clusters:
        if top_k > 0 and len(combined) >= top_k:
            break
        overlaps = any(
            not (ac.end_sec + merge_gap_sec < cc.start_sec or ac.start_sec - merge_gap_sec > cc.end_sec)
            for cc in combined
        )
        if not overlaps:
            combined.append(ac)
    combined.sort(key=lambda c: c.start_sec)
    return combined


def rerank_clusters_with_audio(
    clusters: List[HotspotCluster],
    video_path: str | Path,
    top_k: int = 8,
    log: Optional[Callable[[str], None]] = None,
) -> List[HotspotCluster]:
    """
    多模態雙重確認：以 FFmpeg 快速量測各候選熱點的音軌音量，
    主播大笑／驚呼（音量高於平均基準或 max >= -10 dB）給予加權，
    近乎靜音（mean < -45 dB，如待機／離席）則降權，再取 Top-K 並按時間排序。
    """
    vp = Path(video_path)
    if not clusters or not vp.is_file():
        return clusters[:top_k] if (top_k > 0 and len(clusters) > top_k) else clusters

    mean_vals: List[float] = []
    max_workers = min(4, max(1, len(clusters)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        results = list(pool.map(lambda cl: measure_audio_volume(vp, cl.peak_sec, radius_sec=20), clusters))

    for c, (mean_db, max_db) in zip(clusters, results):
        c.audio_mean_db = mean_db
        c.audio_peak_db = max_db
        if mean_db is not None and mean_db > -60.0:
            mean_vals.append(mean_db)

    baseline_mean = sum(mean_vals) / len(mean_vals) if mean_vals else -25.0

    scored: List[tuple[float, HotspotCluster]] = []
    for c in clusters:
        factor = 1.0
        if c.audio_mean_db is not None:
            if c.audio_mean_db < -45.0:
                factor = 0.35  # 幾乎靜音（離席／待機／純聊天室自嗨）大幅降權
            elif c.audio_mean_db >= baseline_mean + 2.5 or (c.audio_peak_db is not None and c.audio_peak_db >= -8.0):
                factor = 1.35  # 主播明顯大笑、驚呼或高音量互動加權
        new_score = c.peak_count * factor
        c.peak_count = int(round(new_score))
        scored.append((new_score, c))

    if log:
        log(tr_log(f"[音量驗證] 基準平均音量 {baseline_mean:.1f} dB，已完成 {len(clusters)} 個候選熱點雙重驗證。"))

    return select_top_k_balanced([c for _, c in scored], top_k=top_k)


def main() -> None:
    parser = argparse.ArgumentParser(description="VTuber 直播素材下載與 Rust 彈幕熱點預篩工具")
    parser.add_argument("--url", help="YouTube 直播存檔網址（選填，有給才會下載）")
    parser.add_argument("--chat", default="test_vod.live_chat.json", help="彈幕 JSON 檔案路徑")
    parser.add_argument("--out-dir", default=".", help="下載輸出資料夾")
    parser.add_argument("--cookies", default="cookies.txt", help="yt-dlp cookies 檔案路徑")
    parser.add_argument("--threshold", type=int, default=15, help="每 10 秒彈幕熱度門檻")
    parser.add_argument("--merge-gap", type=int, default=30, help="相鄰熱點合併間隔（秒）")
    parser.add_argument("--skip-video", action="store_true", help="僅下載彈幕與字幕，不下載影片")
    args = parser.parse_args()

    chat_path = Path(args.chat)

    if args.url:
        print(f"開始下載素材：{args.url}")
        assets = download_vod_assets(
            url=args.url,
            output_dir=args.out_dir,
            cookies_path=args.cookies,
            download_video=not args.skip_video,
        )
        print(f"下載完成：{assets}")
        if assets["chat"]:
            chat_path = assets["chat"]

    if not chat_path.is_file():
        raise FileNotFoundError(tr_log(f"找不到彈幕檔案：{chat_path}"))

    raw_hotspots = scan_hotspots(chat_path, threshold=args.threshold)
    clusters = merge_hotspots(raw_hotspots, merge_gap_sec=args.merge_gap)

    print(f"原始熱點區間數：{len(raw_hotspots)}，合併後獨立事件數：{len(clusters)}")
    for idx, c in enumerate(clusters, start=1):
        print(
            f"  [{idx:02d}] 峰值 {format_seconds(c.peak_sec)} ({c.peak_sec}s, {c.peak_count} 則) | "
            f"區間 {format_seconds(c.start_sec)} ~ {format_seconds(c.end_sec)} | 總彈幕 {c.total_count}"
        )


if __name__ == "__main__":
    main()

def download_collab_highlight(url, output_dir, output_stem, start_sec, end_sec,
                              *, local_only=False, **kwargs):
    """Download one collaboration range and preserve its source-time offset."""
    if local_only or os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1":
        raise ValueError("Local-only mode is enabled")
    import math
    start = max(0, int(math.floor(start_sec)))
    end = int(math.ceil(end_sec))
    result = download_generic_video(
        url=url, output_dir=output_dir, custom_filename=output_stem,
        start_sec=start, end_sec=end, **kwargs)
    path = Path(result["file"])
    info = path.with_suffix(".info.json")
    data = {}
    if info.is_file():
        try:
            data = json.loads(info.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            data = {}
    if not isinstance(data, dict):
        data = {}
    data["_range_offset_sec"] = float(start)
    info.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return result
