"""app_updater.py - VTPulse App 內一鍵自動更新安全核心（純標準庫實作，零額外依賴）。

核心安全邊界：
1. 強制遵守「🔒 僅本機模式」（啟用時立即拒絕所有外網更新請求）。
2. 下載與重導向嚴格限定為 https:// 且屬於 GitHub 官方網域白名單，並結合 DNS 私網 IP 防護。
3. 串流分塊下載至 cache/update_staging/<tag>/update.zip.part，支援隨時取消與自動清理。
4. 支援 SHA-256 校驗（有校驗檔時強制比對）與合法 ZIP 結構驗證。
5. 安全解壓防範 Zip-Slip、絕對路徑與符號連結逃逸，自動剝除單層頂層資料夾，驗證核心檔案存在。
6. 受保護個人資料、金鑰、環境與大型目錄（config.json、.venv/、bin/、downloads/ 等）於解壓與覆蓋雙階段一律強制跳過。
7. 獨立交棒更新小助手（無 shell=True，Windows 帶 CREATE_NO_WINDOW／DETACHED_PROCESS）等待主程式結束後逐檔覆蓋，中途失敗自動回滾並寫入 cache/update_error.log，成功後自動依 requirements.txt 變動與否重新啟動 VTPulse。
"""

from __future__ import annotations

from dataclasses import dataclass
import fnmatch
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import urllib.error
from urllib.parse import urlsplit
import urllib.request
import zipfile

from i18n import t
from version import APP_VERSION, is_local_only_privacy_enabled

ALLOWED_UPDATE_HOSTS = frozenset({
    "github.com",
    "api.github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "codeload.github.com",
})

MAX_UPDATE_ARCHIVE_BYTES = 512 * 1024 * 1024  # 512 MB 安全上限
MAX_CHECKSUM_BYTES = 256 * 1024  # 256 KB
DOWNLOAD_CHUNK_BYTES = 64 * 1024
DEFAULT_REQUIRED_CORE_FILES: Tuple[str, ...] = ("converter.py", "version.py")

# 受保護個人資料、環境與大型目錄強制排除清單（與 .gitignore／scripts/pre_release_check.py 對齊）
PROTECTED_EXACT_FILES = frozenset({
    "config.json",
    "speaker_voiceprints.json",
    "streamer_memory.json",
    "sheet_profiles.json",
    "sheet_batch_state.json",
    "clips_drafts.json",
    "last_clips_draft.json",
    ".gemini_api_key",
    ".env",
    "cookies.txt",
    "custom_asr_models.json",
    "browser_extension/bridge_config.json",
})

PROTECTED_DIR_PREFIXES: Tuple[str, ...] = (
    ".venv/",
    "venv/",
    "bin/",
    "cache/",
    "downloads/",
    "clips/",
    "video_downloads/",
    "image_downloads/",
    "vocal_separated/",
    ".git/",
    "models/",
    "chrome_profile/",
    "edge_profile/",
    "browser_profile/",
    "__pycache__/",
)

PROTECTED_GLOBS: Tuple[str, ...] = (
    "search_index.db*",
    ".env.*",
    "*.cookies.txt",
    "vtclip_ck_*.txt",
    "sheet_batch_state_*.json",
)

PROTECTED_ALLOWED_EXCEPTIONS = frozenset({
    ".env.example",
    "browser_extension/bridge_config.example.json",
})

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SAFE_TAG_RE = re.compile(r"[^0-9A-Za-z._-]+")


class UpdateError(RuntimeError):
    """自動更新一般錯誤。"""


class UpdateLocalOnlyError(UpdateError):
    """因啟用「🔒 僅本機模式」而遭攔截。"""


class UpdateSecurityError(UpdateError):
    """因網域白名單、SSRF、Zip-Slip 或符號連結安全檢查失敗而遭攔截。"""


class UpdateCancelledError(UpdateError):
    """使用者主動取消更新。"""


class UpdateVerificationError(UpdateError):
    """SHA-256 校驗、ZIP 結構或核心檔案驗證失敗。"""


@dataclass(frozen=True)
class StagedUpdate:
    """已驗證並安全解壓至暫存區的更新內容摘要。"""

    tag: str
    staging_root: Path
    payload_dir: Path
    zip_path: Path
    file_count: int
    skipped_protected: Tuple[str, ...]
    stripped_root_prefix: str = ""
    sha256_verified: bool = False


@dataclass(frozen=True)
class ApplyUpdateResult:
    """更新套用結果摘要。"""

    updated_files: Tuple[str, ...]
    skipped_protected: Tuple[str, ...]
    requirements_changed: bool


def sanitize_staging_tag(tag: str) -> str:
    """將版本標籤轉為安全的單層暫存資料夾名稱。"""
    cleaned = _SAFE_TAG_RE.sub("_", str(tag or "").strip()).strip("._-")
    if not cleaned or cleaned in (".", ".."):
        return "latest"
    return cleaned[:64]


def is_git_checkout(app_dir: Path) -> bool:
    """檢查目標程式目錄是否為 Git 工作區（存在 .git 目錄或 worktree 檔案）。"""
    try:
        return (Path(app_dir) / ".git").exists()
    except OSError:
        return False


def format_bytes_human(num_bytes: int) -> str:
    """將位元組數格式化為人類易讀的 KB／MB 字串。"""
    val = max(0, int(num_bytes or 0))
    if val < 1024:
        return f"{val} B"
    if val < 1024 * 1024:
        return f"{val / 1024.0:.1f} KB"
    return f"{val / (1024.0 * 1024.0):.1f} MB"


def is_protected_update_path(rel_posix: str) -> bool:
    """判斷相對路徑是否屬於絕不可覆蓋或刪除的受保護本機資料／環境路徑。"""
    norm = str(rel_posix or "").replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.strip("/")
    if not norm:
        return True
    low = norm.lower()
    if low in PROTECTED_ALLOWED_EXCEPTIONS:
        return False
    if low in PROTECTED_EXACT_FILES:
        return True
    for prefix in PROTECTED_DIR_PREFIXES:
        bare = prefix.rstrip("/")
        if low == bare or low.startswith(prefix):
            return True
    parts = low.split("/")
    if "__pycache__" in parts or ".git" in parts:
        return True
    basename = parts[-1]
    for pat in PROTECTED_GLOBS:
        if fnmatch.fnmatch(low, pat) or fnmatch.fnmatch(basename, pat):
            return True
    return False


def is_allowed_github_update_url(raw_url: str, *, check_dns: bool = True) -> bool:
    """檢查網址是否為合法 https:// GitHub 官方網域白名單且通過公開位址／DNS 私網 IP 防護。"""
    url = str(raw_url or "").strip()
    if not url or any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme.lower() != "https":
        return False
    if parsed.username or parsed.password:
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if host not in ALLOWED_UPDATE_HOSTS:
        return False
    try:
        import local_bridge

        if check_dns:
            if not local_bridge._is_valid_bridge_url_resolved(url):
                return False
        else:
            if not local_bridge._is_valid_bridge_url(url):
                return False
    except ImportError:
        pass
    return True


class _SafeGitHubRedirectHandler(urllib.request.HTTPRedirectHandler):
    """每次 HTTP 重導向皆強制驗證目的地屬於 GitHub 官方 HTTPS 白名單與公開 IP。"""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        if not is_allowed_github_update_url(newurl, check_dns=True):
            raise UpdateSecurityError(t("update_dlg.err_untrusted_url"))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_github_url(
    url: str,
    *,
    timeout: float = 30.0,
    user_agent: str = "",
    opener: Optional[Callable[[urllib.request.Request, float], Any]] = None,
) -> Any:
    """以 GitHub 白名單＋DNS 私網防護安全開啟 HTTPS 連線。"""
    if not is_allowed_github_update_url(url, check_dns=True):
        raise UpdateSecurityError(t("update_dlg.err_untrusted_url"))
    ua = user_agent or f"VTPulse/{APP_VERSION}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": ua,
            "Accept": "*/*",
        },
        method="GET",
    )
    if opener is not None:
        return opener(req, float(timeout))
    safe_opener = urllib.request.build_opener(_SafeGitHubRedirectHandler())
    return safe_opener.open(req, timeout=float(timeout))


def compute_file_sha256(path: Path) -> str:
    """串流計算單一檔案的 SHA-256 小寫十六進位雜湊值。"""
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        while True:
            chunk = fh.read(DOWNLOAD_CHUNK_BYTES)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def parse_sha256_for_asset(checksum_text: str, asset_name: str = "") -> Optional[str]:
    """從 SHA256SUMS 或單檔 .sha256 內容解析對應資產的 64 字元 SHA-256 雜湊值。"""
    raw = str(checksum_text or "").strip()
    if not raw:
        return None
    target_name = Path(str(asset_name or "").strip()).name.lower() if asset_name else ""
    candidates: List[Tuple[str, str]] = []
    for raw_line in raw.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        digest = parts[0].strip()
        if not _SHA256_HEX_RE.match(digest):
            continue
        fname = ""
        if len(parts) > 1:
            fname = parts[1].strip().lstrip("*").strip()
            if fname.startswith("./"):
                fname = fname[2:]
        candidates.append((digest.lower(), fname))

    if not candidates:
        return None
    if target_name:
        for digest, fname in candidates:
            if fname and Path(fname).name.lower() == target_name:
                return digest
        if len(candidates) == 1 and not candidates[0][1]:
            return candidates[0][0]
        return None
    if len(candidates) == 1:
        return candidates[0][0]
    return None


def _cleanup_file_silent(path: Path) -> None:
    try:
        if path.is_file() or path.is_symlink():
            path.unlink()
    except OSError:
        pass


def download_update_archive(
    download_url: str,
    staging_dir: Path,
    *,
    asset_name: str = "update.zip",
    expected_size: int = 0,
    sha256_url: str = "",
    expected_sha256: str = "",
    local_only: Optional[bool] = None,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[int, int], None]] = None,
    status_cb: Optional[Callable[[str], None]] = None,
    timeout: float = 30.0,
    opener: Optional[Callable[[urllib.request.Request, float], Any]] = None,
) -> Tuple[Path, bool]:
    """安全串流下載更新壓縮檔至暫存區，完成 SHA-256（若有）與 ZIP 完整性驗證。

    回傳 `(zip_path, sha256_verified)`。取消或任何錯誤時皆立即清理 `.part` 暫存檔。
    """
    if is_local_only_privacy_enabled(local_only):
        raise UpdateLocalOnlyError(t("update_dlg.err_local_only"))

    if not is_allowed_github_update_url(download_url, check_dns=True):
        raise UpdateSecurityError(t("update_dlg.err_untrusted_url"))

    expected_digest = str(expected_sha256 or "").strip().lower()
    if expected_digest and not _SHA256_HEX_RE.match(expected_digest):
        raise UpdateVerificationError(t("update_dlg.err_sha_missing"))

    if not expected_digest and sha256_url:
        if not is_allowed_github_update_url(sha256_url, check_dns=True):
            raise UpdateSecurityError(t("update_dlg.err_untrusted_url"))
        if status_cb:
            status_cb(t("update_dlg.status_fetching_sha"))
        if cancel_event is not None and cancel_event.is_set():
            raise UpdateCancelledError(t("update_dlg.status_cancelled"))
        try:
            with _open_github_url(sha256_url, timeout=min(float(timeout), 20.0), opener=opener) as resp:
                raw_sha = resp.read(MAX_CHECKSUM_BYTES + 1)
        except UpdateError:
            raise
        except Exception as exc:
            raise UpdateError(str(exc)) from exc
        if len(raw_sha) > MAX_CHECKSUM_BYTES:
            raise UpdateVerificationError(t("update_dlg.err_sha_missing"))
        parsed_sha = parse_sha256_for_asset(raw_sha.decode("utf-8", errors="replace"), asset_name)
        if not parsed_sha:
            raise UpdateVerificationError(t("update_dlg.err_sha_missing"))
        expected_digest = parsed_sha

    staging_root = Path(staging_dir)
    staging_root.mkdir(parents=True, exist_ok=True)
    part_path = staging_root / "update.zip.part"
    final_zip_path = staging_root / "update.zip"
    _cleanup_file_silent(part_path)

    hasher = hashlib.sha256()
    downloaded = 0
    total_bytes = max(0, int(expected_size or 0))
    try:
        if cancel_event is not None and cancel_event.is_set():
            raise UpdateCancelledError(t("update_dlg.status_cancelled"))
        with _open_github_url(download_url, timeout=float(timeout), opener=opener) as resp:
            headers = getattr(resp, "headers", None)
            if headers is not None:
                raw_cl = headers.get("Content-Length") if hasattr(headers, "get") else None
                try:
                    cl_val = int(raw_cl) if raw_cl is not None else 0
                except (TypeError, ValueError):
                    cl_val = 0
                if cl_val > 0:
                    total_bytes = cl_val
            if total_bytes > MAX_UPDATE_ARCHIVE_BYTES:
                raise UpdateVerificationError(t("update_dlg.err_size_exceeded"))

            if progress_cb:
                progress_cb(0, total_bytes)

            with part_path.open("wb") as out_fh:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise UpdateCancelledError(t("update_dlg.status_cancelled"))
                    chunk = resp.read(DOWNLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    if downloaded > MAX_UPDATE_ARCHIVE_BYTES:
                        raise UpdateVerificationError(t("update_dlg.err_size_exceeded"))
                    out_fh.write(chunk)
                    hasher.update(chunk)
                    if progress_cb:
                        progress_cb(downloaded, total_bytes)

        if cancel_event is not None and cancel_event.is_set():
            raise UpdateCancelledError(t("update_dlg.status_cancelled"))

        if downloaded <= 0 or not part_path.is_file():
            raise UpdateVerificationError(t("update_dlg.err_invalid_zip"))

        if status_cb:
            status_cb(t("update_dlg.status_verifying"))

        sha_verified = False
        if expected_digest:
            actual_digest = hasher.hexdigest().lower()
            if not hmac.compare_digest(actual_digest, expected_digest):
                raise UpdateVerificationError(t("update_dlg.err_sha_mismatch"))
            sha_verified = True

        # 無論是否有 SHA-256 校驗檔，皆強制驗證合法 ZIP 結構
        if not zipfile.is_zipfile(part_path):
            raise UpdateVerificationError(t("update_dlg.err_invalid_zip"))
        try:
            with zipfile.ZipFile(part_path, "r") as zf:
                bad_member = zf.testzip()
                if bad_member is not None:
                    raise UpdateVerificationError(t("update_dlg.err_invalid_zip"))
        except zipfile.BadZipFile as exc:
            raise UpdateVerificationError(t("update_dlg.err_invalid_zip")) from exc

        os.replace(str(part_path), str(final_zip_path))
        return final_zip_path, sha_verified
    except Exception:
        _cleanup_file_silent(part_path)
        _cleanup_file_silent(final_zip_path)
        raise


def _validate_and_split_zip_member(info: zipfile.ZipInfo) -> Optional[List[str]]:
    """檢查單一 ZIP 成員安全性（防 Zip-Slip、絕對路徑、磁碟機代號與符號連結），回傳安全路徑片段。"""
    mode = (int(getattr(info, "external_attr", 0)) >> 16) & 0o170000
    if stat.S_ISLNK(mode):
        raise UpdateSecurityError(t("update_dlg.err_zip_unsafe", name=info.filename))

    raw_name = str(info.filename or "")
    if "\x00" in raw_name:
        raise UpdateSecurityError(t("update_dlg.err_zip_unsafe", name=raw_name))
    if raw_name.startswith(("/", "\\")):
        raise UpdateSecurityError(t("update_dlg.err_zip_unsafe", name=raw_name))

    normalized = raw_name.replace("\\", "/")
    if re.match(r"^[A-Za-z]:", normalized):
        raise UpdateSecurityError(t("update_dlg.err_zip_unsafe", name=raw_name))

    parts: List[str] = []
    for seg in normalized.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            raise UpdateSecurityError(t("update_dlg.err_zip_unsafe", name=raw_name))
        if ":" in seg and len(parts) == 0:
            raise UpdateSecurityError(t("update_dlg.err_zip_unsafe", name=raw_name))
        parts.append(seg)
    if not parts:
        return None
    return parts


def stage_update_zip(
    zip_path: Path,
    payload_dir: Path,
    *,
    tag: str = "",
    sha256_verified: bool = False,
    cancel_event: Optional[threading.Event] = None,
    required_core_files: Sequence[str] = DEFAULT_REQUIRED_CORE_FILES,
) -> StagedUpdate:
    """安全解壓更新壓縮檔至 payload_dir，自動剝除單一頂層資料夾並排除所有受保護路徑。"""
    src_zip = Path(zip_path)
    dst_payload = Path(payload_dir)
    if not src_zip.is_file() or not zipfile.is_zipfile(src_zip):
        raise UpdateVerificationError(t("update_dlg.err_invalid_zip"))

    if dst_payload.exists():
        shutil.rmtree(dst_payload, ignore_errors=True)
    dst_payload.mkdir(parents=True, exist_ok=True)
    dst_root_resolved = dst_payload.resolve()

    skipped_protected: List[str] = []
    extracted_count = 0
    stripped_prefix = ""

    try:
        with zipfile.ZipFile(src_zip, "r") as zf:
            file_entries: List[Tuple[zipfile.ZipInfo, List[str]]] = []
            for info in zf.infolist():
                if cancel_event is not None and cancel_event.is_set():
                    raise UpdateCancelledError(t("update_dlg.status_cancelled"))
                parts = _validate_and_split_zip_member(info)
                if not parts:
                    continue
                if parts[0] == "__MACOSX" or parts[-1] == ".DS_Store":
                    continue
                if info.is_dir():
                    continue
                file_entries.append((info, parts))

            if not file_entries:
                raise UpdateVerificationError(t("update_dlg.err_invalid_zip"))

            # 自動偵測是否所有檔案都包在同一個頂層資料夾內（例如 GitHub zipball 或 VTPulse-x.x.x/）
            top_names = {parts[0] for _info, parts in file_entries}
            if len(top_names) == 1 and all(len(parts) >= 2 for _info, parts in file_entries):
                stripped_prefix = next(iter(top_names))

            for info, parts in file_entries:
                if cancel_event is not None and cancel_event.is_set():
                    raise UpdateCancelledError(t("update_dlg.status_cancelled"))
                rel_parts = parts[1:] if stripped_prefix else parts
                if not rel_parts:
                    continue
                rel_posix = "/".join(rel_parts)

                # 受保護資料與環境強制排除，絕不解壓至 payload
                if is_protected_update_path(rel_posix):
                    skipped_protected.append(rel_posix)
                    continue

                dest_path = (dst_root_resolved / Path(*rel_parts)).resolve()
                try:
                    dest_path.relative_to(dst_root_resolved)
                except ValueError as exc:
                    raise UpdateSecurityError(t("update_dlg.err_zip_unsafe", name=info.filename)) from exc

                dest_path.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as z_in, dest_path.open("wb") as f_out:
                    shutil.copyfileobj(z_in, f_out, length=DOWNLOAD_CHUNK_BYTES)
                extracted_count += 1

        # 驗證核心檔案必備存在
        missing_core = [
            req_name for req_name in required_core_files
            if not (dst_root_resolved / req_name).is_file()
        ]
        if missing_core:
            raise UpdateVerificationError(
                t("update_dlg.err_missing_core", files=", ".join(missing_core))
            )

        return StagedUpdate(
            tag=sanitize_staging_tag(tag or src_zip.parent.name),
            staging_root=src_zip.parent,
            payload_dir=dst_root_resolved,
            zip_path=src_zip,
            file_count=extracted_count,
            skipped_protected=tuple(sorted(set(skipped_protected))),
            stripped_root_prefix=stripped_prefix,
            sha256_verified=bool(sha256_verified),
        )
    except Exception:
        shutil.rmtree(dst_payload, ignore_errors=True)
        raise


def _copy_file_atomic_with_retry(src: Path, dst: Path, retries: int = 8, delay_sec: float = 0.2) -> None:
    """以同目錄暫存檔＋原子替換覆蓋目標檔案，並針對短暫鎖定提供重試。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = dst.with_name(f".{dst.name}.vtp_upd_{os.getpid()}.tmp")
    try:
        shutil.copy2(str(src), str(tmp_dst))
        last_exc: Optional[OSError] = None
        for attempt in range(max(1, int(retries))):
            try:
                os.replace(str(tmp_dst), str(dst))
                last_exc = None
                break
            except PermissionError as exc:
                last_exc = exc
                if attempt + 1 < retries:
                    time.sleep(delay_sec)
        if last_exc is not None:
            raise last_exc
    finally:
        _cleanup_file_silent(tmp_dst)


def _write_update_error_log(error_log_path: Path, message: str) -> None:
    try:
        error_log_path.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with error_log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] {message.rstrip()}\n")
    except OSError:
        pass


def apply_staged_update(
    payload_dir: Path,
    app_dir: Path,
    backup_dir: Path,
    *,
    error_log_path: Optional[Path] = None,
    copy_fn: Optional[Callable[[Path, Path], None]] = None,
) -> ApplyUpdateResult:
    """將暫存區檔案逐一安全覆蓋至程式根目錄；覆蓋前先備份舊檔，失敗時自動完整回滾並寫入錯誤日誌。"""
    src_root = Path(payload_dir).resolve()
    dst_root = Path(app_dir).resolve()
    bak_root = Path(backup_dir).resolve()
    err_log = Path(error_log_path) if error_log_path is not None else (dst_root / "cache" / "update_error.log")
    do_copy = copy_fn or _copy_file_atomic_with_retry

    if bak_root.exists():
        shutil.rmtree(bak_root, ignore_errors=True)
    bak_root.mkdir(parents=True, exist_ok=True)

    # 比對舊版與新版 requirements.txt 雜湊是否有變動
    old_req = dst_root / "requirements.txt"
    new_req = src_root / "requirements.txt"
    old_req_hash = compute_file_sha256(old_req) if old_req.is_file() else ""
    new_req_hash = compute_file_sha256(new_req) if new_req.is_file() else ""
    requirements_changed = bool(new_req_hash and new_req_hash != old_req_hash)

    staged_files: List[Tuple[str, Path]] = []
    skipped_protected: List[str] = []
    for dirpath, dirnames, filenames in os.walk(src_root):
        dirnames.sort()
        for fname in sorted(filenames):
            fpath = Path(dirpath) / fname
            rel_posix = fpath.relative_to(src_root).as_posix()
            if is_protected_update_path(rel_posix):
                skipped_protected.append(rel_posix)
                continue
            staged_files.append((rel_posix, fpath))

    backed_up: List[Tuple[Path, Path]] = []  # (target_in_app, backup_copy)
    created_files: List[Path] = []
    updated_rels: List[str] = []

    try:
        for rel_posix, src_file in staged_files:
            dst_file = (dst_root / Path(*rel_posix.split("/"))).resolve()
            try:
                dst_file.relative_to(dst_root)
            except ValueError as exc:
                raise UpdateSecurityError(f"Unsafe target path: {rel_posix}") from exc

            if dst_file.exists():
                bak_file = bak_root / Path(*rel_posix.split("/"))
                bak_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(str(dst_file), str(bak_file))
                backed_up.append((dst_file, bak_file))
            else:
                created_files.append(dst_file)

            do_copy(src_file, dst_file)
            updated_rels.append(rel_posix)
    except Exception as exc:
        rollback_errors: List[str] = []
        # 1. 移除本次新建的檔案
        for new_f in reversed(created_files):
            try:
                if new_f.is_file():
                    new_f.unlink()
            except OSError as rb_exc:
                rollback_errors.append(f"unlink {new_f}: {rb_exc}")
        # 2. 還原所有已備份的舊檔
        for orig_f, bak_f in reversed(backed_up):
            try:
                if bak_f.is_file():
                    _copy_file_atomic_with_retry(bak_f, orig_f, retries=5, delay_sec=0.1)
            except Exception as rb_exc:
                rollback_errors.append(f"restore {orig_f}: {rb_exc}")

        detail = f"Auto-update failed and rolled back: {exc!r}"
        if rollback_errors:
            detail += " | rollback_errors=" + "; ".join(rollback_errors)
        _write_update_error_log(err_log, detail)
        raise UpdateError(str(exc)) from exc

    return ApplyUpdateResult(
        updated_files=tuple(updated_rels),
        skipped_protected=tuple(sorted(set(skipped_protected))),
        requirements_changed=requirements_changed,
    )


def resolve_relaunch_command(
    app_dir: Path,
    *,
    requirements_changed: bool,
    platform_name: Optional[str] = None,
    fallback_python: Optional[str] = None,
) -> List[str]:
    """決定更新完成後的重新啟動指令（絕不依賴 shell=True）。"""
    root = Path(app_dir).resolve()
    plat = (platform_name or sys.platform).lower()
    converter_py = root / "converter.py"

    if requirements_changed:
        if plat.startswith("win"):
            bat_path = root / "00_Windows Launch Tool.bat"
            if bat_path.is_file():
                return ["cmd.exe", "/c", str(bat_path)]
        elif plat == "darwin":
            mac_cmd = root / "00_macOS Launch Tool.command"
            if mac_cmd.is_file():
                return ["/bin/bash", str(mac_cmd)]
        else:
            linux_sh = root / "00_Linux Launch Tool.sh"
            if linux_sh.is_file():
                return ["/bin/bash", str(linux_sh)]

    if plat.startswith("win"):
        venv_pyw = root / ".venv" / "Scripts" / "pythonw.exe"
        venv_py = root / ".venv" / "Scripts" / "python.exe"
        launcher_exe = root / "VTPulse.exe"
        if venv_pyw.is_file() and converter_py.is_file():
            return [str(venv_pyw), str(converter_py)]
        if venv_py.is_file() and converter_py.is_file():
            return [str(venv_py), str(converter_py)]
        if launcher_exe.is_file():
            return [str(launcher_exe)]
        return [str(fallback_python or sys.executable), str(converter_py)]

    venv_posix_py = root / ".venv" / "bin" / "python"
    if venv_posix_py.is_file() and converter_py.is_file():
        return [str(venv_posix_py), str(converter_py)]
    return [str(fallback_python or sys.executable), str(converter_py)]


_DETACHED_HELPER_SCRIPT = r'''#!/usr/bin/env python3
"""VTPulse detached auto-update helper (pure stdlib, self-contained)."""
import ctypes
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time


def _write_error_log(log_path: Path, message: str) -> None:
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] {message.rstrip()}\n")
    except OSError:
        pass


def _is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        SYNCHRONIZE = 0x00100000
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        try:
            k32 = ctypes.windll.kernel32
            handle = k32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong(0)
                if k32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return int(exit_code.value) == STILL_ACTIVE
                return False
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _wait_for_parent_exit(pid: int, timeout_sec: float = 20.0) -> bool:
    deadline = time.monotonic() + max(0.5, float(timeout_sec))
    while time.monotonic() < deadline:
        if not _is_pid_running(pid):
            time.sleep(0.3)
            return True
        time.sleep(0.2)
    return not _is_pid_running(pid)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            buf = fh.read(65536)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest().lower()


def _is_protected(rel_posix: str, exact_set, prefixes, globs, exceptions) -> bool:
    norm = str(rel_posix or "").replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.strip("/")
    if not norm:
        return True
    low = norm.lower()
    if low in exceptions:
        return False
    if low in exact_set:
        return True
    for pfx in prefixes:
        if low == pfx.rstrip("/") or low.startswith(pfx):
            return True
    parts = low.split("/")
    if "__pycache__" in parts or ".git" in parts:
        return True
    base = parts[-1]
    for pat in globs:
        if fnmatch.fnmatch(low, pat) or fnmatch.fnmatch(base, pat):
            return True
    return False


def _copy_atomic(src: Path, dst: Path, retries: int = 10, delay_sec: float = 0.2) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = dst.with_name(f".{dst.name}.vtp_upd_{os.getpid()}.tmp")
    try:
        shutil.copy2(str(src), str(tmp_dst))
        last_exc = None
        for idx in range(max(1, retries)):
            try:
                os.replace(str(tmp_dst), str(dst))
                last_exc = None
                break
            except PermissionError as exc:
                last_exc = exc
                if idx + 1 < retries:
                    time.sleep(delay_sec)
        if last_exc is not None:
            raise last_exc
    finally:
        try:
            if tmp_dst.exists():
                tmp_dst.unlink()
        except OSError:
            pass


def _resolve_relaunch(app_dir: Path, requirements_changed: bool, fallback_python: str):
    converter_py = app_dir / "converter.py"
    if requirements_changed:
        if sys.platform == "win32":
            bat = app_dir / "00_Windows Launch Tool.bat"
            if bat.is_file():
                return ["cmd.exe", "/c", str(bat)]
        elif sys.platform == "darwin":
            mac = app_dir / "00_macOS Launch Tool.command"
            if mac.is_file():
                return ["/bin/bash", str(mac)]
        else:
            lin = app_dir / "00_Linux Launch Tool.sh"
            if lin.is_file():
                return ["/bin/bash", str(lin)]
    if sys.platform == "win32":
        pyw = app_dir / ".venv" / "Scripts" / "pythonw.exe"
        py = app_dir / ".venv" / "Scripts" / "python.exe"
        exe = app_dir / "VTPulse.exe"
        if pyw.is_file() and converter_py.is_file():
            return [str(pyw), str(converter_py)]
        if py.is_file() and converter_py.is_file():
            return [str(py), str(converter_py)]
        if exe.is_file():
            return [str(exe)]
        return [fallback_python or sys.executable, str(converter_py)]
    venv_py = app_dir / ".venv" / "bin" / "python"
    if venv_py.is_file() and converter_py.is_file():
        return [str(venv_py), str(converter_py)]
    return [fallback_python or sys.executable, str(converter_py)]


def main() -> int:
    if len(sys.argv) < 2:
        return 1
    job_path = Path(sys.argv[1])
    job = json.loads(job_path.read_text(encoding="utf-8"))

    parent_pid = int(job.get("parent_pid") or 0)
    wait_timeout = float(job.get("wait_timeout_sec") or 20.0)
    app_dir = Path(job["app_dir"]).resolve()
    payload_dir = Path(job["payload_dir"]).resolve()
    staging_root = Path(job["staging_root"]).resolve()
    backup_dir = Path(job["backup_dir"]).resolve()
    error_log = Path(job["error_log_path"]).resolve()
    fallback_python = str(job.get("fallback_python") or sys.executable)

    exact_set = set(job.get("protected_exact") or [])
    prefixes = tuple(job.get("protected_prefixes") or [])
    globs = tuple(job.get("protected_globs") or [])
    exceptions = set(job.get("protected_exceptions") or [])

    if parent_pid > 0:
        exited = _wait_for_parent_exit(parent_pid, timeout_sec=wait_timeout)
        if not exited:
            _write_error_log(error_log, f"Parent PID {parent_pid} did not exit within {wait_timeout}s; proceeding cautiously.")

    old_req = app_dir / "requirements.txt"
    new_req = payload_dir / "requirements.txt"
    old_req_hash = _sha256_file(old_req) if old_req.is_file() else ""
    new_req_hash = _sha256_file(new_req) if new_req.is_file() else ""
    req_changed = bool(new_req_hash and new_req_hash != old_req_hash)

    if backup_dir.exists():
        shutil.rmtree(backup_dir, ignore_errors=True)
    backup_dir.mkdir(parents=True, exist_ok=True)

    backed_up = []
    created_files = []
    try:
        for dirpath, dirnames, filenames in os.walk(payload_dir):
            dirnames.sort()
            for fname in sorted(filenames):
                src_file = Path(dirpath) / fname
                rel_posix = src_file.relative_to(payload_dir).as_posix()
                if _is_protected(rel_posix, exact_set, prefixes, globs, exceptions):
                    continue
                dst_file = (app_dir / Path(*rel_posix.split("/"))).resolve()
                dst_file.relative_to(app_dir)
                if dst_file.exists():
                    bak_file = backup_dir / Path(*rel_posix.split("/"))
                    bak_file.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(str(dst_file), str(bak_file))
                    backed_up.append((dst_file, bak_file))
                else:
                    created_files.append(dst_file)
                _copy_atomic(src_file, dst_file)
    except Exception as exc:
        rb_errs = []
        for new_f in reversed(created_files):
            try:
                if new_f.is_file():
                    new_f.unlink()
            except OSError as e:
                rb_errs.append(f"unlink {new_f}: {e}")
        for orig_f, bak_f in reversed(backed_up):
            try:
                if bak_f.is_file():
                    _copy_atomic(bak_f, orig_f, retries=5, delay_sec=0.1)
            except Exception as e:
                rb_errs.append(f"restore {orig_f}: {e}")
        msg = f"Detached updater failed and rolled back: {exc!r}"
        if rb_errs:
            msg += " | rollback_errors=" + "; ".join(rb_errs)
        _write_error_log(error_log, msg)
        return 1

    # 清理暫存區（盡力清除 payload、backup、zip、job 與自身）
    for cleanup_target in (payload_dir, backup_dir, staging_root / "update.zip", staging_root / "update.zip.part", job_path):
        try:
            if cleanup_target.is_dir():
                shutil.rmtree(cleanup_target, ignore_errors=True)
            elif cleanup_target.exists():
                cleanup_target.unlink()
        except OSError:
            pass

    relaunch_cmd = _resolve_relaunch(app_dir, req_changed, fallback_python)
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["VTPULSE_NO_PAUSE"] = "1"
    popen_kwargs = {
        "cwd": str(app_dir),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        c_nw = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        c_det = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        c_grp = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        popen_kwargs["creationflags"] = c_nw | c_det | c_grp
    else:
        popen_kwargs["start_new_session"] = True

    try:
        subprocess.Popen(relaunch_cmd, **popen_kwargs)
    except Exception as exc:
        _write_error_log(error_log, f"Update applied but relaunch failed ({relaunch_cmd}): {exc!r}")

    try:
        self_script = Path(__file__).resolve()
        if self_script.is_file():
            self_script.unlink()
        if staging_root.is_dir() and not any(staging_root.iterdir()):
            staging_root.rmdir()
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def _pick_helper_python(app_dir: Path) -> str:
    """挑選用來執行獨立更新小助手的 Python 執行檔。"""
    root = Path(app_dir).resolve()
    if sys.platform == "win32":
        for cand in (
            root / ".venv" / "Scripts" / "pythonw.exe",
            root / ".venv" / "Scripts" / "python.exe",
        ):
            if cand.is_file():
                return str(cand)
        exe = Path(sys.executable)
        pyw = exe.with_name("pythonw.exe")
        if pyw.is_file():
            return str(pyw)
        return str(exe)
    venv_py = root / ".venv" / "bin" / "python"
    if venv_py.is_file():
        return str(venv_py)
    return str(sys.executable)


def launch_detached_updater(
    staged: StagedUpdate,
    *,
    app_dir: Path,
    parent_pid: Optional[int] = None,
    wait_timeout_sec: float = 20.0,
) -> subprocess.Popen:
    """寫出獨立更新小助手腳本並以脫離主程式的方式啟動（絕不使用 shell=True）。"""
    root = Path(app_dir).resolve()
    staging_root = Path(staged.staging_root).resolve()
    staging_root.mkdir(parents=True, exist_ok=True)

    helper_script = staging_root / "_vtpulse_apply_update.py"
    job_path = staging_root / "_vtpulse_update_job.json"
    backup_dir = staging_root / "backup"
    error_log_path = root / "cache" / "update_error.log"

    helper_script.write_text(_DETACHED_HELPER_SCRIPT, encoding="utf-8")
    job_payload: Dict[str, Any] = {
        "parent_pid": int(os.getpid() if parent_pid is None else parent_pid),
        "wait_timeout_sec": float(wait_timeout_sec),
        "app_dir": str(root),
        "payload_dir": str(Path(staged.payload_dir).resolve()),
        "staging_root": str(staging_root),
        "backup_dir": str(backup_dir),
        "error_log_path": str(error_log_path),
        "fallback_python": str(sys.executable),
        "protected_exact": sorted(PROTECTED_EXACT_FILES),
        "protected_prefixes": list(PROTECTED_DIR_PREFIXES),
        "protected_globs": list(PROTECTED_GLOBS),
        "protected_exceptions": sorted(PROTECTED_ALLOWED_EXCEPTIONS),
    }
    job_path.write_text(json.dumps(job_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    helper_python = _pick_helper_python(root)
    cmd = [helper_python, str(helper_script), str(job_path)]
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    popen_kwargs: Dict[str, Any] = {
        "cwd": str(staging_root),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        c_nw = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        c_det = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        c_grp = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        popen_kwargs["creationflags"] = c_nw | c_det | c_grp
    else:
        popen_kwargs["start_new_session"] = True

    return subprocess.Popen(cmd, **popen_kwargs)
