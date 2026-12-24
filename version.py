"""version.py - VTPulse 單一來源版號與唯讀 GitHub Releases 更新檢查。"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
import re
import time
from typing import Callable, Mapping, Optional, Tuple
import urllib.error
import urllib.request

APP_VERSION = "1.0.0"
GITHUB_REPO = "5412km-blip/VTPulse"
GITHUB_RELEASES_API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
GITHUB_RELEASES_PAGE_URL = f"https://github.com/{GITHUB_REPO}/releases"
UPDATE_CHECK_COOLDOWN_SEC = 86400
MAX_RELEASE_NOTES_LEN = 2500

STATUS_UPDATE_AVAILABLE = "update_available"
STATUS_UP_TO_DATE = "up_to_date"
STATUS_LOCAL_ONLY = "local_only"
STATUS_ERROR = "error"

_SEMVER_RE = re.compile(
    r"^\s*[vV]?(?P<core>\d+(?:\.\d+)*)(?:-(?P<pre>[0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?\s*$"
)


@dataclass(frozen=True)
class UpdateCheckResult:
    """唯讀更新檢查結果（絕不自動下載或覆寫本機檔案）。"""

    status: str
    current_version: str
    latest_version: str = ""
    release_url: str = GITHUB_RELEASES_PAGE_URL
    release_name: str = ""
    error: str = ""
    release_notes: str = ""


def parse_semver(version_text: str) -> Optional[Tuple[Tuple[int, ...], Tuple[Tuple[int, object], ...]]]:
    """
    解析語意化版本字串，支援 `v` 前綴與預發布標籤（如 `v1.2.3-beta.1`）。
    回傳 `(core_tuple, prerelease_key)`；無法解析時回傳 None。
    """
    raw = str(version_text or "").strip()
    if not raw:
        return None
    m = _SEMVER_RE.match(raw)
    if not m:
        return None
    core_parts = [int(p) for p in m.group("core").split(".")]
    while len(core_parts) < 3:
        core_parts.append(0)
    pre_raw = m.group("pre") or ""
    if not pre_raw:
        # 正式版排序高於任何預發布版
        return (tuple(core_parts), ())
    pre_tokens = []
    for tok in pre_raw.split("."):
        if tok.isdigit():
            pre_tokens.append((0, int(tok)))
        else:
            pre_tokens.append((1, tok.lower()))
    return (tuple(core_parts), tuple(pre_tokens))


def compare_semver(current: str, latest: str) -> Optional[int]:
    """
    比對兩個語意化版本：
    - 回傳 -1：current < latest（有新版本）
    - 回傳 0：current == latest（已是最新）
    - 回傳 1：current > latest（本機版本較新）
    - 回傳 None：任一方非有效版本字串
    """
    p_cur = parse_semver(current)
    p_lat = parse_semver(latest)
    if p_cur is None or p_lat is None:
        return None

    cur_core, cur_pre = p_cur
    lat_core, lat_pre = p_lat
    max_len = max(len(cur_core), len(lat_core))
    cur_padded = cur_core + (0,) * (max_len - len(cur_core))
    lat_padded = lat_core + (0,) * (max_len - len(lat_core))

    if cur_padded < lat_padded:
        return -1
    if cur_padded > lat_padded:
        return 1

    # 核心版號相同時，無預發布標籤（正式版）大於有預發布標籤
    if not cur_pre and not lat_pre:
        return 0
    if not cur_pre and lat_pre:
        return 1
    if cur_pre and not lat_pre:
        return -1
    if cur_pre < lat_pre:
        return -1
    if cur_pre > lat_pre:
        return 1
    return 0


def is_local_only_privacy_enabled(local_only: Optional[bool] = None) -> bool:
    """判斷是否啟用「🔒 僅本機模式」。"""
    if local_only is not None:
        return bool(local_only)
    return os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"


def _sanitize_release_notes(raw_body: object, max_len: int = MAX_RELEASE_NOTES_LEN) -> str:
    """清理 GitHub Release body 異常控制字元並加上合理長度上限。"""
    if raw_body is None:
        return ""
    text = str(raw_body).replace("\r\n", "\n").replace("\r", "\n").replace("\t", "  ")
    cleaned = "".join(ch for ch in text if ch == "\n" or (ord(ch) >= 32 and ord(ch) != 127))
    cleaned = cleaned.strip()
    if not cleaned:
        return ""
    if max_len > 0 and len(cleaned) > max_len:
        return cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def should_auto_check_update(
    auto_check_enabled: bool,
    local_only: Optional[bool],
    last_check_ts: float,
    now_ts: Optional[float] = None,
    cooldown_sec: float = UPDATE_CHECK_COOLDOWN_SEC,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """判斷開機背景是否應執行靜默更新檢查（尊重開關、僅本機模式、測試旗標與 24 小時冷卻）。"""
    if not bool(auto_check_enabled):
        return False
    env_map = env if env is not None else os.environ
    if str(env_map.get("VTPULSE_TEST_MODE", "")).strip() == "1":
        return False
    if str(env_map.get("VTPULSE_SKIP_UPDATE_CHECK", "")).strip() == "1":
        return False
    if local_only is not None:
        if bool(local_only):
            return False
    else:
        if str(env_map.get("VTCLIP_LOCAL_ONLY_PRIVACY", "")).strip() == "1":
            return False
    cur_ts = time.time() if now_ts is None else float(now_ts)
    try:
        last_ts = float(last_check_ts or 0.0)
    except (TypeError, ValueError):
        last_ts = 0.0
    try:
        cd = max(0.0, float(cooldown_sec))
    except (TypeError, ValueError):
        cd = float(UPDATE_CHECK_COOLDOWN_SEC)
    if last_ts > 0.0 and (cur_ts - last_ts) < cd:
        return False
    return True


def should_notify_update(
    result: UpdateCheckResult,
    skipped_version: str = "",
    *,
    is_manual: bool = False,
) -> bool:
    """判斷檢查結果是否應彈出更新引導視窗（手動檢查一律繞過 skipped_version）。"""
    if not isinstance(result, UpdateCheckResult) or result.status != STATUS_UPDATE_AVAILABLE:
        return False
    if is_manual:
        return True
    skipped = str(skipped_version or "").strip()
    if skipped and result.latest_version:
        cmp_skip = compare_semver(result.latest_version, skipped)
        if cmp_skip == 0:
            return False
    return True


def _default_https_json_fetcher(url: str, timeout: float, user_agent: str) -> dict:
    if not str(url or "").lower().startswith("https://"):
        raise ValueError("https_required")
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": user_agent,
        },
        method="GET",
    )
    try:
        from local_bridge import open_public_url as _open_public_url
    except ImportError:
        _open_public_url = None
    if _open_public_url is not None:
        with _open_public_url(req, timeout=float(timeout)) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    else:
        with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("invalid_json_object")
    return data


def check_github_update(
    current_version: str = APP_VERSION,
    *,
    local_only: Optional[bool] = None,
    timeout: float = 6.0,
    api_url: str = GITHUB_RELEASES_API_URL,
    fetcher: Optional[Callable[[str, float, str], dict]] = None,
) -> UpdateCheckResult:
    """
    查詢 GitHub Releases 最新版（唯讀提示，不自動下載或覆寫任何本機檔案）。
    在「🔒 僅本機模式」下立即回傳 STATUS_LOCAL_ONLY，不發出任何外網請求。
    """
    cur = str(current_version or APP_VERSION).strip() or APP_VERSION
    if is_local_only_privacy_enabled(local_only):
        return UpdateCheckResult(
            status=STATUS_LOCAL_ONLY,
            current_version=cur,
            release_url=GITHUB_RELEASES_PAGE_URL,
        )

    fetch_fn = fetcher or _default_https_json_fetcher
    ua = f"VTPulse/{cur}"
    try:
        payload = fetch_fn(api_url, timeout, ua)
    except urllib.error.HTTPError as exc:
        if getattr(exc, "code", None) == 404:
            # 尚未建立任何 GitHub Release 時視為已是最新，不視為錯誤
            return UpdateCheckResult(
                status=STATUS_UP_TO_DATE,
                current_version=cur,
                latest_version=cur,
                release_url=GITHUB_RELEASES_PAGE_URL,
            )
        return UpdateCheckResult(
            status=STATUS_ERROR,
            current_version=cur,
            release_url=GITHUB_RELEASES_PAGE_URL,
            error=f"HTTP {getattr(exc, 'code', '')}".strip(),
        )
    except Exception as exc:
        return UpdateCheckResult(
            status=STATUS_ERROR,
            current_version=cur,
            release_url=GITHUB_RELEASES_PAGE_URL,
            error=str(exc)[:180],
        )

    if not isinstance(payload, dict):
        return UpdateCheckResult(
            status=STATUS_ERROR,
            current_version=cur,
            release_url=GITHUB_RELEASES_PAGE_URL,
            error="invalid_payload",
        )

    tag_name = str(payload.get("tag_name") or "").strip()
    release_name = str(payload.get("name") or tag_name).strip()
    release_notes = _sanitize_release_notes(payload.get("body"))
    html_url = str(payload.get("html_url") or "").strip()
    if not html_url.lower().startswith("https://"):
        html_url = GITHUB_RELEASES_PAGE_URL

    if payload.get("draft") is True or payload.get("prerelease") is True:
        return UpdateCheckResult(
            status=STATUS_UP_TO_DATE,
            current_version=cur,
            latest_version=cur,
            release_url=html_url,
            release_name=release_name,
            release_notes=release_notes,
        )

    if not tag_name:
        return UpdateCheckResult(
            status=STATUS_ERROR,
            current_version=cur,
            release_url=html_url,
            error="missing_tag_name",
        )

    cmp_val = compare_semver(cur, tag_name)
    if cmp_val is None:
        return UpdateCheckResult(
            status=STATUS_ERROR,
            current_version=cur,
            latest_version=tag_name,
            release_url=html_url,
            release_name=release_name,
            error="unparseable_version",
            release_notes=release_notes,
        )

    if cmp_val < 0:
        return UpdateCheckResult(
            status=STATUS_UPDATE_AVAILABLE,
            current_version=cur,
            latest_version=tag_name.lstrip("vV"),
            release_url=html_url,
            release_name=release_name,
            release_notes=release_notes,
        )

    return UpdateCheckResult(
        status=STATUS_UP_TO_DATE,
        current_version=cur,
        latest_version=tag_name.lstrip("vV"),
        release_url=html_url,
        release_name=release_name,
        release_notes=release_notes,
    )
