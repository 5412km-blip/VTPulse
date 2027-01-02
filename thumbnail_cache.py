"""VTPulse 列內小縮圖生成與磁碟快取模組（支援圖片／GIF／影片／資料夾／音檔，相容 Python 3.9.9）。

設計重點：
1. 統一輸出 80×45（16:9）RGBA PNG，等比例縮放並居中補透明邊，確保 Treeview 清單對齊不變形。
2. 零檔案鎖定：圖片先以 read_bytes() 讀入記憶體後立即關閉控制代碼，經 Pillow BytesIO 或 FFmpeg pipe:0
   縮圖；快取圖檔以記憶體 bytes 載入 PhotoImage，確保 Windows 下刪除或搬移原檔永不遇鎖檔。
3. 影片透過專案既有 FFmpeg 解析機制於背景子程序擷取單格（優先 -ss 00:00:01，失敗退回 -ss 00:00:00），
   強制帶入 CREATE_NO_WINDOW、嚴禁 shell=True，並設逾時保護。
4. 磁碟快取集中於 cache/thumbnails/，以正規化路徑＋檔案大小＋mtime_ns 雜湊命名，內建 800 張上限自動淘汰。
5. 背景執行緒池上限 2 worker、路徑去重、提供 invalidate_thumbnail(path) 與 shutdown() 優雅中止。
"""

from __future__ import annotations

import hashlib
import io
import math
import os
import struct
import subprocess
import tempfile
import threading
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

THUMB_WIDTH = 80
THUMB_HEIGHT = 45
DEFAULT_MAX_CACHE_FILES = 800
DEFAULT_FFMPEG_TIMEOUT = 8.0
DEFAULT_MAX_MEM_ITEMS = 400
MAX_IMAGE_READ_BYTES = 64 * 1024 * 1024  # 單張圖片讀入記憶體上限 64 MB，避免超大異常檔撐爆記憶體

IMAGE_EXTS: Set[str] = {
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".bmp",
    ".gif",
    ".tif",
    ".tiff",
    ".jfif",
}

VIDEO_EXTS: Set[str] = {
    ".mp4",
    ".mkv",
    ".webm",
    ".mov",
    ".ts",
    ".flv",
    ".avi",
    ".m4v",
    ".wmv",
    ".mpg",
    ".mpeg",
}

AUDIO_EXTS: Set[str] = {
    ".mp3",
    ".m4a",
    ".wav",
    ".flac",
    ".ogg",
    ".opus",
    ".aac",
    ".wma",
}

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PLACEHOLDER_CACHE: Dict[Tuple[str, bool], bytes] = {}
_PLACEHOLDER_LOCK = threading.Lock()
_DEFAULT_MANAGER: Optional["ThumbnailManager"] = None


def normalize_thumb_path_key(path: Path) -> str:
    """將路徑正規化為跨大小寫一致的比對鍵值。"""
    try:
        resolved = path.resolve(strict=False)
    except OSError:
        resolved = path
    return os.path.normcase(str(resolved))


def normalize_seek_sec(seek_sec: Optional[float]) -> Optional[float]:
    """將指定抽幀秒數正規化為 0.5 秒精度（無效或 None 回傳 None，負值夾限至 0.0）。"""
    if seek_sec is None:
        return None
    try:
        val = float(seek_sec)
    except (TypeError, ValueError):
        return None
    if math.isnan(val) or math.isinf(val):
        return None
    if val < 0.0:
        val = 0.0
    return round(val * 2.0) / 2.0


def make_thumb_request_key(path: Path, seek_sec: Optional[float] = None) -> str:
    """組合縮圖請求與記憶體快取去重鍵（未指定 seek_sec 時與舊版路徑鍵 100% 一致）。"""
    base = normalize_thumb_path_key(path)
    norm_seek = normalize_seek_sec(seek_sec)
    if norm_seek is None:
        return base
    return f"{base}@t={norm_seek:.1f}"


COVER_IMAGE_EXTS: Tuple[str, ...] = (".webp", ".jpg", ".jpeg", ".png")


def find_local_cover_image(
    search_dirs: Sequence[Path],
    *,
    stem_hints: Sequence[str] = (),
    allow_any_in_dedicated_dirs: Sequence[Path] = (),
) -> Optional[Path]:
    """
    純本機尋找現成封面圖（.webp/.jpg/.jpeg/.png），嚴絕連網：
    1. 優先在 search_dirs 尋找與 stem_hints 同名前綴的封面圖。
    2. 其次在專屬於該場直播的 allow_any_in_dedicated_dirs 尋找任何封面圖。
    """
    seen_dirs: Set[str] = set()
    clean_stems = [str(s).strip().casefold() for s in stem_hints if str(s or "").strip()]

    for d in search_dirs:
        if d is None:
            continue
        try:
            if not d.is_dir():
                continue
            dkey = normalize_thumb_path_key(d)
        except OSError:
            continue
        if dkey in seen_dirs:
            continue
        seen_dirs.add(dkey)
        for stem in clean_stems:
            for ext in COVER_IMAGE_EXTS:
                cand = d / f"{stem}{ext}"
                try:
                    if cand.is_file() and cand.stat().st_size > 0:
                        return cand
                except OSError:
                    continue
        if clean_stems:
            try:
                entries = sorted(d.iterdir(), key=lambda p: p.name.casefold())
            except OSError:
                entries = []
            for entry in entries:
                if entry.suffix.lower() not in COVER_IMAGE_EXTS:
                    continue
                low_stem = entry.stem.casefold()
                if any(low_stem == st or low_stem.startswith(st + ".") or low_stem.startswith(st + "_") for st in clean_stems):
                    try:
                        if entry.is_file() and entry.stat().st_size > 0:
                            return entry
                    except OSError:
                        continue

    seen_ded: Set[str] = set()
    for d in allow_any_in_dedicated_dirs:
        if d is None:
            continue
        try:
            if not d.is_dir():
                continue
            dkey = normalize_thumb_path_key(d)
        except OSError:
            continue
        if dkey in seen_ded:
            continue
        seen_ded.add(dkey)
        try:
            entries = sorted(d.iterdir(), key=lambda p: p.name.casefold())
        except OSError:
            continue
        for ext in COVER_IMAGE_EXTS:
            for entry in entries:
                if entry.name.startswith(".") or entry.suffix.lower() != ext:
                    continue
                try:
                    if entry.is_file() and entry.stat().st_size > 0:
                        return entry
                except OSError:
                    continue
    return None


def classify_media_kind(path: Optional[Path]) -> str:
    """判斷路徑對應的媒體類型：missing / folder / image / video / audio。"""
    if path is None or str(path) in ("", "."):
        return "missing"
    try:
        if not path.exists():
            return "missing"
        if path.is_dir():
            return "folder"
    except OSError:
        return "missing"
    ext = path.suffix.lower()
    if ext in IMAGE_EXTS:
        return "image"
    if ext in VIDEO_EXTS:
        return "video"
    if ext in AUDIO_EXTS:
        return "audio"
    return "video"


def find_folder_preview_target(folder: Path) -> Optional[Path]:
    """於資料夾內尋找第一張圖片（優先）或第一個影片作為代表縮圖來源（最多深入一層子資料夾）。"""
    try:
        if not folder.is_dir():
            return None
        entries = sorted(folder.iterdir(), key=lambda p: p.name.casefold())
    except OSError:
        return None

    first_video: Optional[Path] = None
    subdirs: List[Path] = []
    for entry in entries:
        if entry.name.startswith("."):
            continue
        try:
            if entry.is_file():
                ext = entry.suffix.lower()
                if ext in IMAGE_EXTS:
                    return entry
                if first_video is None and ext in VIDEO_EXTS:
                    first_video = entry
            elif entry.is_dir():
                subdirs.append(entry)
        except OSError:
            continue

    if first_video is not None:
        return first_video

    for sub in subdirs[:8]:
        try:
            sub_entries = sorted(sub.iterdir(), key=lambda p: p.name.casefold())
        except OSError:
            continue
        for entry in sub_entries:
            if entry.name.startswith("."):
                continue
            try:
                if entry.is_file():
                    ext = entry.suffix.lower()
                    if ext in IMAGE_EXTS:
                        return entry
                    if first_video is None and ext in VIDEO_EXTS:
                        first_video = entry
            except OSError:
                continue

    return first_video


def _default_ffmpeg_bin() -> str:
    try:
        from bot import get_ffmpeg_bin
        return str(get_ffmpeg_bin() or "").strip()
    except Exception:
        return ""


def _no_window_kwargs() -> Dict[str, object]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


# ── 零依賴純 Python PNG 占位圖繪製器（支援亮／暗主題適配） ──────────────────

def _encode_rgba_png(width: int, height: int, rgba: bytearray) -> bytes:
    """將 RGBA bytearray 編碼為標準 PNG 位元組（純標準庫 zlib + struct）。"""
    stride = width * 4
    rows = bytearray()
    for y in range(height):
        rows.append(0)  # Filter type 0 (None)
        start = y * stride
        rows.extend(rgba[start : start + stride])

    def _chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(rows), level=6)
    return _PNG_SIGNATURE + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _blend_pixel(
    buf: bytearray,
    width: int,
    height: int,
    x: int,
    y: int,
    color: Tuple[int, int, int, int],
) -> None:
    if x < 0 or y < 0 or x >= width or y >= height:
        return
    idx = (y * width + x) * 4
    sa = color[3]
    if sa >= 255:
        buf[idx] = color[0]
        buf[idx + 1] = color[1]
        buf[idx + 2] = color[2]
        buf[idx + 3] = 255
        return
    if sa <= 0:
        return
    da = buf[idx + 3]
    inv = 255 - sa
    out_a = sa + (da * inv) // 255
    if out_a <= 0:
        return
    buf[idx] = (color[0] * sa + buf[idx] * inv) // 255
    buf[idx + 1] = (color[1] * sa + buf[idx + 1] * inv) // 255
    buf[idx + 2] = (color[2] * sa + buf[idx + 2] * inv) // 255
    buf[idx + 3] = min(255, out_a)


def _fill_rect(
    buf: bytearray,
    w: int,
    h: int,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    color: Tuple[int, int, int, int],
) -> None:
    for yy in range(max(0, y0), min(h, y1)):
        for xx in range(max(0, x0), min(w, x1)):
            _blend_pixel(buf, w, h, xx, yy, color)


def _fill_circle(
    buf: bytearray,
    w: int,
    h: int,
    cx: int,
    cy: int,
    radius: int,
    color: Tuple[int, int, int, int],
) -> None:
    r2 = radius * radius
    for yy in range(max(0, cy - radius), min(h, cy + radius + 1)):
        dy = yy - cy
        for xx in range(max(0, cx - radius), min(w, cx + radius + 1)):
            dx = xx - cx
            if dx * dx + dy * dy <= r2:
                _blend_pixel(buf, w, h, xx, yy, color)


def _draw_rounded_card(
    buf: bytearray,
    w: int,
    h: int,
    bg: Tuple[int, int, int, int],
    border: Tuple[int, int, int, int],
    radius: int = 5,
) -> None:
    r2 = radius * radius
    for y in range(h):
        for x in range(w):
            dx = 0
            dy = 0
            if x < radius:
                dx = radius - x
            elif x >= w - radius:
                dx = x - (w - radius - 1)
            if y < radius:
                dy = radius - y
            elif y >= h - radius:
                dy = y - (h - radius - 1)
            dist2 = dx * dx + dy * dy
            if dist2 > r2:
                continue
            is_border = (
                x == 0
                or y == 0
                or x == w - 1
                or y == h - 1
                or (dx > 0 and dy > 0 and dist2 >= (radius - 1) * (radius - 1))
            )
            _blend_pixel(buf, w, h, x, y, border if is_border else bg)


def get_placeholder_png_bytes(kind: str, is_dark: bool = False) -> bytes:
    """回傳指定媒體類型的 80×45 預設占位圖 PNG 位元組（依亮／暗主題適配並快取）。"""
    norm_kind = kind if kind in ("video", "image", "audio", "folder", "missing") else "video"
    cache_key = (norm_kind, bool(is_dark))
    with _PLACEHOLDER_LOCK:
        hit = _PLACEHOLDER_CACHE.get(cache_key)
        if hit is not None:
            return hit

    w, h = THUMB_WIDTH, THUMB_HEIGHT
    buf = bytearray(w * h * 4)

    if is_dark:
        bg = (39, 39, 46, 255)
        border = (68, 68, 80, 255)
        fg_main = (186, 194, 212, 255)
        fg_accent = (96, 165, 250, 255)
        fg_warn = (248, 113, 113, 255)
        fg_folder = (251, 191, 36, 255)
    else:
        bg = (238, 242, 247, 255)
        border = (203, 213, 225, 255)
        fg_main = (100, 116, 139, 255)
        fg_accent = (37, 99, 235, 255)
        fg_warn = (220, 38, 38, 255)
        fg_folder = (217, 119, 6, 255)

    _draw_rounded_card(buf, w, h, bg, border, radius=5)

    cx, cy = w // 2, h // 2
    if norm_kind == "video":
        # 居中播放三角圖示
        tri_h = 16
        tri_w = 13
        x_start = cx - 5
        y_top = cy - tri_h // 2
        for dy in range(tri_h + 1):
            half = tri_h / 2.0
            span = int(round((1.0 - abs(dy - half) / half) * tri_w))
            for dx in range(max(1, span)):
                _blend_pixel(buf, w, h, x_start + dx, y_top + dy, fg_accent)
    elif norm_kind == "image":
        # 相框＋太陽＋山景
        _fill_rect(buf, w, h, cx - 13, cy - 10, cx + 13, cy - 8, fg_main)
        _fill_rect(buf, w, h, cx - 13, cy + 8, cx + 13, cy + 10, fg_main)
        _fill_rect(buf, w, h, cx - 13, cy - 10, cx - 11, cy + 10, fg_main)
        _fill_rect(buf, w, h, cx + 11, cy - 10, cx + 13, cy + 10, fg_main)
        _fill_circle(buf, w, h, cx - 6, cy - 4, 2, fg_accent)
        for row in range(8):
            y = cy + 7 - row
            _fill_rect(buf, w, h, cx - 10 + row, y, cx + 2 - row, y + 1, fg_main)
        for row in range(6):
            y = cy + 7 - row
            _fill_rect(buf, w, h, cx - 1 + row, y, cx + 10 - row, y + 1, fg_accent)
    elif norm_kind == "audio":
        # 雙八分音符
        _fill_rect(buf, w, h, cx - 4, cy - 10, cx + 10, cy - 7, fg_accent)
        _fill_rect(buf, w, h, cx - 4, cy - 10, cx - 2, cy + 6, fg_accent)
        _fill_rect(buf, w, h, cx + 8, cy - 10, cx + 10, cy + 4, fg_accent)
        _fill_circle(buf, w, h, cx - 6, cy + 6, 3, fg_accent)
        _fill_circle(buf, w, h, cx + 6, cy + 4, 3, fg_accent)
    elif norm_kind == "folder":
        # 資料夾輪廓
        _fill_rect(buf, w, h, cx - 13, cy - 10, cx - 2, cy - 6, fg_folder)
        _fill_rect(buf, w, h, cx - 13, cy - 6, cx + 13, cy + 9, fg_folder)
    else:
        # 遺失（紅色叉號）
        for offset in range(-7, 8):
            for thick in (-1, 0, 1):
                _blend_pixel(buf, w, h, cx + offset + thick, cy + offset, fg_warn)
                _blend_pixel(buf, w, h, cx + offset + thick, cy - offset, fg_warn)

    png_bytes = _encode_rgba_png(w, h, buf)
    with _PLACEHOLDER_LOCK:
        _PLACEHOLDER_CACHE[cache_key] = png_bytes
    return png_bytes


# ── 圖片與影片縮圖實際解碼器（嚴格零鎖檔與無黑窗） ─────────────────────────

def _generate_image_thumb_with_pillow(raw_bytes: bytes) -> Optional[bytes]:
    """透過 Pillow 從記憶體 BytesIO 生成 80×45 置中縮圖 PNG；未安裝 Pillow 時回傳 None。"""
    try:
        from PIL import Image, ImageOps  # type: ignore
    except Exception:
        return None
    try:
        with io.BytesIO(raw_bytes) as bio:
            with Image.open(bio) as img:
                try:
                    img.seek(0)
                except Exception:
                    pass
                try:
                    img = ImageOps.exif_transpose(img)
                except Exception:
                    pass
                rgba = img.convert("RGBA")
                resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", getattr(Image, "ANTIALIAS", 1))
                rgba.thumbnail((THUMB_WIDTH, THUMB_HEIGHT), resample)
                canvas = Image.new("RGBA", (THUMB_WIDTH, THUMB_HEIGHT), (0, 0, 0, 0))
                ox = (THUMB_WIDTH - rgba.width) // 2
                oy = (THUMB_HEIGHT - rgba.height) // 2
                canvas.paste(rgba, (ox, oy), rgba)
                out = io.BytesIO()
                canvas.save(out, format="PNG", optimize=True)
                data = out.getvalue()
                return data if data.startswith(_PNG_SIGNATURE) else None
    except Exception:
        return None


def _generate_image_thumb_with_ffmpeg_bytes(
    raw_bytes: bytes,
    ffmpeg_bin: str,
    timeout: float = DEFAULT_FFMPEG_TIMEOUT,
) -> Optional[bytes]:
    """無 Pillow 時以 FFmpeg pipe:0 將記憶體圖片位元組縮為 80×45 PNG（完全不觸碰原檔路徑）。"""
    if not ffmpeg_bin or not raw_bytes:
        return None
    vf = (
        f"scale={THUMB_WIDTH}:{THUMB_HEIGHT}:force_original_aspect_ratio=decrease,"
        f"pad={THUMB_WIDTH}:{THUMB_HEIGHT}:(ow-iw)/2:(oh-ih)/2:color=0x00000000"
    )
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        "pipe:0",
        "-frames:v",
        "1",
        "-vf",
        vf,
        "-f",
        "image2pipe",
        "-vcodec",
        "png",
        "pipe:1",
    ]
    try:
        proc = subprocess.run(
            cmd,
            input=raw_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            shell=False,
            **_no_window_kwargs(),
        )
        if proc.returncode == 0 and proc.stdout and proc.stdout.startswith(_PNG_SIGNATURE):
            return proc.stdout
    except Exception:
        pass
    return None


def _generate_video_thumb_with_ffmpeg(
    video_path: Path,
    ffmpeg_bin: str,
    timeout: float = DEFAULT_FFMPEG_TIMEOUT,
    seek_sec: Optional[float] = None,
) -> Optional[bytes]:
    """透過 FFmpeg 背景子程序擷取影片單格縮圖（-ss 一律置於 -i 之前快速定位；失敗自動退回 00:00:00）。"""
    if not ffmpeg_bin:
        return None
    vf = (
        f"scale={THUMB_WIDTH}:{THUMB_HEIGHT}:force_original_aspect_ratio=decrease,"
        f"pad={THUMB_WIDTH}:{THUMB_HEIGHT}:(ow-iw)/2:(oh-ih)/2:color=0x00000000"
    )
    norm_seek = normalize_seek_sec(seek_sec)
    if norm_seek is not None:
        seek_targets: List[str] = [f"{norm_seek:.3f}"]
        if norm_seek > 0.0:
            seek_targets.append("00:00:00")
    else:
        seek_targets = ["00:00:01", "00:00:00"]

    for seek_ts in seek_targets:
        cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            seek_ts,
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-vf",
            vf,
            "-f",
            "image2pipe",
            "-vcodec",
            "png",
            "pipe:1",
        ]
        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                shell=False,
                **_no_window_kwargs(),
            )
            if proc.returncode == 0 and proc.stdout and proc.stdout.startswith(_PNG_SIGNATURE):
                return proc.stdout
        except Exception:
            continue
    return None


# ── 縮圖快取與非同步執行緒池管理員 ──────────────────────────────────────────

class ThumbnailManager:
    """管理 80×45 縮圖磁碟快取、記憶體快取、去重派發與上限淘汰。"""

    def __init__(
        self,
        cache_dir: Optional[Path] = None,
        *,
        max_cache_files: int = DEFAULT_MAX_CACHE_FILES,
        max_workers: int = 2,
        ffmpeg_bin_getter: Optional[Callable[[], str]] = None,
        ffmpeg_timeout: float = DEFAULT_FFMPEG_TIMEOUT,
    ) -> None:
        self.cache_dir = (
            Path(cache_dir)
            if cache_dir is not None
            else (Path(__file__).resolve().parent / "cache" / "thumbnails")
        )
        self.max_cache_files = max(1, int(max_cache_files))
        self.ffmpeg_bin_getter = ffmpeg_bin_getter or _default_ffmpeg_bin
        self.ffmpeg_timeout = max(1.0, float(ffmpeg_timeout))

        self._lock = threading.RLock()
        self._closed = False
        self._mem_cache: Dict[str, bytes] = {}
        self._path_to_cache_file: Dict[str, Path] = {}
        self._inflight: Dict[str, List[Callable[[str, bytes, bool], None]]] = {}
        self._executor: Optional[ThreadPoolExecutor] = ThreadPoolExecutor(
            max_workers=max(1, min(2, int(max_workers))),
            thread_name_prefix="vtp-thumb",
        )
        global _DEFAULT_MANAGER
        _DEFAULT_MANAGER = self

    def _compute_cache_file(
        self,
        media_path: Path,
        seek_sec: Optional[float] = None,
    ) -> Optional[Path]:
        """以正規化路徑＋檔案大小＋mtime_ns（＋選填 seek_sec）計算對應磁碟快取 PNG 路徑。"""
        try:
            st = media_path.stat()
        except OSError:
            return None
        norm = normalize_thumb_path_key(media_path)
        norm_seek = normalize_seek_sec(seek_sec)
        if norm_seek is not None:
            sig = f"{norm}|{st.st_size}|{st.st_mtime_ns}|{THUMB_WIDTH}x{THUMB_HEIGHT}|t={norm_seek:.1f}"
        else:
            sig = f"{norm}|{st.st_size}|{st.st_mtime_ns}|{THUMB_WIDTH}x{THUMB_HEIGHT}"
        digest = hashlib.sha256(sig.encode("utf-8", errors="replace")).hexdigest()[:24]
        return self.cache_dir / f"{digest}.png"

    def _write_cache_file_atomic(self, cache_file: Path, png_bytes: bytes) -> None:
        """以同目錄暫存檔原子寫入磁碟快取，並執行上限淘汰。"""
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".thumb_", suffix=".tmp", dir=str(self.cache_dir))
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(png_bytes)
                os.replace(tmp_name, str(cache_file))
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                return
            self.prune_disk_cache()
        except OSError:
            pass

    def prune_disk_cache(self) -> int:
        """若磁碟快取 PNG 超過 max_cache_files，依修改時間淘汰最舊檔案；回傳刪除數量。"""
        try:
            if not self.cache_dir.is_dir():
                return 0
            entries: List[Tuple[int, Path]] = []
            for fp in self.cache_dir.iterdir():
                if fp.suffix.lower() != ".png":
                    continue
                try:
                    st = fp.stat()
                    entries.append((int(st.st_mtime_ns), fp))
                except OSError:
                    continue
            overflow = len(entries) - self.max_cache_files
            if overflow <= 0:
                return 0
            entries.sort(key=lambda item: item[0])
            removed = 0
            for _mt, fp in entries[:overflow]:
                try:
                    fp.unlink()
                    removed += 1
                except OSError:
                    continue
            return removed
        except OSError:
            return 0

    def _remember_mem_cache(self, path_key: str, png_bytes: bytes, cache_file: Optional[Path]) -> None:
        with self._lock:
            if len(self._mem_cache) >= DEFAULT_MAX_MEM_ITEMS:
                oldest_key = next(iter(self._mem_cache), None)
                if oldest_key is not None:
                    self._mem_cache.pop(oldest_key, None)
            self._mem_cache[path_key] = png_bytes
            if cache_file is not None:
                self._path_to_cache_file[path_key] = cache_file

    def get_or_create_thumbnail_bytes(
        self,
        path: Path,
        *,
        is_dark: bool = False,
        seek_sec: Optional[float] = None,
    ) -> Tuple[bytes, bool]:
        """
        同步取得指定路徑（檔案或資料夾，影片可選指定 seek_sec）的 80×45 PNG 位元組。
        回傳：(png_bytes, is_placeholder)。
        """
        kind = classify_media_kind(path)
        if kind in ("missing", "audio"):
            return get_placeholder_png_bytes(kind, is_dark=is_dark), True

        target = path
        if kind == "folder":
            found = find_folder_preview_target(path)
            if found is None:
                return get_placeholder_png_bytes("folder", is_dark=is_dark), True
            target = found
            kind = classify_media_kind(target)
            if kind in ("missing", "audio"):
                return get_placeholder_png_bytes("folder", is_dark=is_dark), True

        eff_seek = normalize_seek_sec(seek_sec) if kind == "video" else None
        req_key = make_thumb_request_key(path, eff_seek)
        cache_file = self._compute_cache_file(target, seek_sec=eff_seek)
        if cache_file is not None and cache_file.is_file():
            try:
                cached_bytes = cache_file.read_bytes()
                if cached_bytes.startswith(_PNG_SIGNATURE):
                    try:
                        os.utime(cache_file, None)
                    except OSError:
                        pass
                    self._remember_mem_cache(req_key, cached_bytes, cache_file)
                    return cached_bytes, False
            except OSError:
                pass

        png_bytes: Optional[bytes] = None
        if kind == "image":
            try:
                st_size = target.stat().st_size
                if 0 < st_size <= MAX_IMAGE_READ_BYTES:
                    raw = target.read_bytes()
                    png_bytes = _generate_image_thumb_with_pillow(raw)
                    if png_bytes is None:
                        ff_bin = str(self.ffmpeg_bin_getter() or "").strip()
                        png_bytes = _generate_image_thumb_with_ffmpeg_bytes(
                            raw, ff_bin, timeout=self.ffmpeg_timeout
                        )
            except OSError:
                png_bytes = None
        elif kind == "video":
            ff_bin = str(self.ffmpeg_bin_getter() or "").strip()
            png_bytes = _generate_video_thumb_with_ffmpeg(
                target, ff_bin, timeout=self.ffmpeg_timeout, seek_sec=eff_seek
            )

        if png_bytes and png_bytes.startswith(_PNG_SIGNATURE):
            if cache_file is not None:
                self._write_cache_file_atomic(cache_file, png_bytes)
            self._remember_mem_cache(req_key, png_bytes, cache_file)
            return png_bytes, False

        return get_placeholder_png_bytes(kind, is_dark=is_dark), True

    def request_thumbnail(
        self,
        path: Path,
        on_ready: Callable[[str, bytes, bool], None],
        *,
        is_dark: bool = False,
        seek_sec: Optional[float] = None,
    ) -> None:
        """非同步請求縮圖（去重鍵含 seek_sec），完成後於背景執行緒呼叫 on_ready(req_key, png_bytes, is_placeholder)。"""
        req_key = make_thumb_request_key(path, seek_sec)
        with self._lock:
            if self._closed or self._executor is None:
                return
            mem_hit = self._mem_cache.get(req_key)
            if mem_hit is not None:
                pass
            else:
                if req_key in self._inflight:
                    self._inflight[req_key].append(on_ready)
                    return
                self._inflight[req_key] = [on_ready]
                executor = self._executor

        if mem_hit is not None:
            try:
                on_ready(req_key, mem_hit, False)
            except Exception:
                pass
            return

        def _worker() -> None:
            with self._lock:
                if self._closed:
                    self._inflight.pop(req_key, None)
                    return
            try:
                png_bytes, is_ph = self.get_or_create_thumbnail_bytes(
                    path, is_dark=is_dark, seek_sec=seek_sec
                )
            except Exception:
                png_bytes = get_placeholder_png_bytes(classify_media_kind(path), is_dark=is_dark)
                is_ph = True
            with self._lock:
                callbacks = self._inflight.pop(req_key, [])
                closed = self._closed
            if closed:
                return
            for cb in callbacks:
                try:
                    cb(req_key, png_bytes, is_ph)
                except Exception:
                    pass

        try:
            executor.submit(_worker)
        except RuntimeError:
            with self._lock:
                self._inflight.pop(req_key, None)

    def invalidate_thumbnail(self, path: Path, *, seek_sec: Optional[float] = None) -> None:
        """檔案被刪除或搬移時，立即清除記憶體快取並刪除對應磁碟舊縮圖（未指定 seek_sec 時清除該檔全部時間點）。"""
        norm_seek = normalize_seek_sec(seek_sec)
        if norm_seek is not None:
            exact_key = make_thumb_request_key(path, norm_seek)

            def _matches(k: str) -> bool:
                return k == exact_key
        else:
            target_key = normalize_thumb_path_key(path)
            prefix_dir = target_key.rstrip("\\/") + os.sep
            prefix_ts = target_key + "@t="

            def _matches(k: str) -> bool:
                return k == target_key or k.startswith(prefix_ts) or k.startswith(prefix_dir)

        files_to_remove: List[Path] = []
        with self._lock:
            for k in [k for k in list(self._mem_cache.keys()) if _matches(k)]:
                self._mem_cache.pop(k, None)
            for k in [k for k in list(self._path_to_cache_file.keys()) if _matches(k)]:
                cf = self._path_to_cache_file.pop(k, None)
                if cf is not None:
                    files_to_remove.append(cf)
            for k in [k for k in list(self._inflight.keys()) if _matches(k)]:
                self._inflight.pop(k, None)

        for cf in files_to_remove:
            try:
                if cf.is_file():
                    cf.unlink()
            except OSError:
                pass

    def invalidate_many(self, paths: Sequence[Path]) -> None:
        for p in paths:
            self.invalidate_thumbnail(p)

    def shutdown(self) -> None:
        """優雅中止縮圖背景執行緒池並釋放記憶體快取。"""
        with self._lock:
            self._closed = True
            self._inflight.clear()
            self._mem_cache.clear()
            executor = self._executor
            self._executor = None
        if executor is not None:
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except TypeError:
                executor.shutdown(wait=False)
            except Exception:
                pass


def invalidate_thumbnail(path: Path) -> None:
    """模組級便利函式：清除目前作用中 ThumbnailManager 的指定路徑縮圖快取。"""
    mgr = _DEFAULT_MANAGER
    if mgr is not None:
        mgr.invalidate_thumbnail(path)
