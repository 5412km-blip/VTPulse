"""VTPulse 集中式多國語言（i18n）管理模組

支援四國語言：
- zh-TW：繁體中文（預設與安全退回基準）
- en   ：English
- ja   ：日本語
- ko   ：한국어

設計原則：
1. 所有語系字串集中存放於 locales/<lang>.json（UTF-8），四語 Key 集合 100% 一致。
2. 嚴格分離「內部邏輯代碼」與「介面顯示文字」，切至任何語系均不影響拆歌、ASR 自動偵測、
   表格批次狀態篩選、僅本機模式與 config.json 讀寫。
3. 提供遞迴 Tkinter 介面即時翻譯器 apply_i18n_to_widget_tree()，支援主視窗、所有子視窗
   與系統匣選單免重啟即時切換語系。
"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent
LOCALES_DIR = PROJECT_ROOT / "locales"

DEFAULT_LANGUAGE = "zh-TW"
SUPPORTED_LANGUAGES: Tuple[str, ...] = ("zh-TW", "en", "ja", "ko")

# 允許保留原文的 VTuber 特殊舉例 Key 白名單（翻譯後會失去原梗或專有名詞意義）
VTUBER_PRESERVE_ORIGINAL_KEYS: Set[str] = {
    "example.streamer_names",
    "example.glossary_hint",
    "example.glossary_folder",
    "example.group_priority_uploader",
    "example.group_priority_title",
    "example.group_priority_list",
}

UI_LANGUAGE_LABELS: Dict[str, str] = {
    "zh-TW": "繁體中文",
    "en": "English",
    "ja": "日本語",
    "ko": "한국어",
}
UI_LANGUAGE_LABEL_TO_CODE: Dict[str, str] = {v: k for k, v in UI_LANGUAGE_LABELS.items()}

_LOCK = threading.RLock()
_CURRENT_LANG: str = DEFAULT_LANGUAGE
_CATALOGS: Dict[str, Dict[str, str]] = {}
_ZH_REVERSE_INDEX: Dict[str, str] = {}
_ANY_TO_ZH_INDEX: Dict[str, str] = {}
_ANY_INDEX_BUILT: bool = False
_LISTENERS: List[Callable[[str], None]] = []


def normalize_language_code(lang_code: Optional[str]) -> str:
    """將任意語系字串或顯示名稱正規化為支援的語系代碼，預設退回 zh-TW。"""
    raw = str(lang_code or "").strip()
    if not raw:
        return DEFAULT_LANGUAGE
    if raw in SUPPORTED_LANGUAGES:
        return raw
    if raw in UI_LANGUAGE_LABEL_TO_CODE:
        return UI_LANGUAGE_LABEL_TO_CODE[raw]
    low = raw.lower().replace("_", "-")
    if low in ("zh", "zh-tw", "zh-hant", "tc", "tw"):
        return "zh-TW"
    if low.startswith("en"):
        return "en"
    if low.startswith("ja") or low == "jp":
        return "ja"
    if low.startswith("ko") or low == "kr":
        return "ko"
    return DEFAULT_LANGUAGE


def detect_default_ui_language(
    raw_locale: Optional[str] = None,
    win_lang_id: Optional[int] = None,
) -> str:
    """首次啟動無 config.json 時自動偵測系統語系：繁中(TW/HK/MO)->zh-TW、日->ja、韓->ko、其餘一律 en。"""
    import os

    if raw_locale is None and win_lang_id is None and os.name == "nt":
        try:
            import ctypes
            win_lang_id = int(ctypes.windll.kernel32.GetUserDefaultUILanguage() or 0)
        except Exception:
            win_lang_id = None

    if win_lang_id is not None and int(win_lang_id) > 0:
        lid = int(win_lang_id) & 0xFFFF
        # 0x0404 zh-TW, 0x0C04 zh-HK, 0x1404 zh-MO, 0x7C04 zh-Hant
        if lid in (0x0404, 0x0C04, 0x1404, 0x7C04):
            return "zh-TW"
        primary = lid & 0x03FF
        if primary == 0x11:  # LANG_JAPANESE
            return "ja"
        if primary == 0x12:  # LANG_KOREAN
            return "ko"
        return "en"

    loc_str = raw_locale
    if loc_str is None:
        try:
            import locale as _locale
            loc_str = (_locale.getdefaultlocale()[0] or "").strip()
        except Exception:
            loc_str = ""
        if not loc_str:
            for env_key in ("LC_ALL", "LC_MESSAGES", "LANG"):
                val = str(os.environ.get(env_key) or "").strip()
                if val:
                    loc_str = val
                    break

    cleaned = str(loc_str or "").strip().lower()
    if "." in cleaned:
        cleaned = cleaned.split(".", 1)[0]
    if "@" in cleaned:
        cleaned = cleaned.split("@", 1)[0]
    cleaned = cleaned.replace("_", "-")
    if not cleaned:
        return "en"
    if (
        cleaned in ("zh-tw", "zh-hk", "zh-mo", "zh-hant")
        or cleaned.startswith("zh-hant-")
        or "traditional" in cleaned
    ):
        return "zh-TW"
    if cleaned == "ja" or cleaned.startswith("ja-"):
        return "ja"
    if cleaned == "ko" or cleaned.startswith("ko-"):
        return "ko"
    return "en"


def parse_startup_language_from_argv(argv: Optional[List[str]] = None) -> Optional[str]:
    """從命令列或 vtpulse://open?lang=ko 協定參數解析明確指定的啟動語系；未指定或無效時回傳 None。"""
    import sys as _sys
    from urllib.parse import parse_qs, urlparse

    args = list(_sys.argv[1:]) if argv is None else list(argv)

    def _match_explicit_lang(raw_val: str) -> Optional[str]:
        raw = str(raw_val or "").strip()
        if not raw:
            return None
        if raw in SUPPORTED_LANGUAGES:
            return raw
        if raw in UI_LANGUAGE_LABEL_TO_CODE:
            return UI_LANGUAGE_LABEL_TO_CODE[raw]
        low = raw.lower().replace("_", "-")
        if low in ("zh", "zh-tw", "zh-hant", "tc", "tw"):
            return "zh-TW"
        if low.startswith("en"):
            return "en"
        if low.startswith("ja") or low == "jp":
            return "ja"
        if low.startswith("ko") or low == "kr":
            return "ko"
        return None

    i = 0
    while i < len(args):
        tok = str(args[i] or "").strip()
        if not tok:
            i += 1
            continue
        low_tok = tok.lower()
        if low_tok.startswith("vtpulse://"):
            try:
                qs = parse_qs(urlparse(tok).query)
                for key in ("lang", "ui_language", "uiLang"):
                    vals = qs.get(key)
                    if vals:
                        matched = _match_explicit_lang(vals[0])
                        if matched:
                            return matched
            except Exception:
                pass
        elif low_tok.startswith("--lang=") or low_tok.startswith("--ui-language="):
            matched = _match_explicit_lang(tok.split("=", 1)[1])
            if matched:
                return matched
        elif low_tok in ("--lang", "--ui-language") and i + 1 < len(args):
            matched = _match_explicit_lang(args[i + 1])
            if matched:
                return matched
            i += 1
        i += 1
    return None


def resolve_startup_ui_language(
    config_path: Optional[Path] = None,
    *,
    argv: Optional[List[str]] = None,
    raw_locale: Optional[str] = None,
    win_lang_id: Optional[int] = None,
) -> str:
    """
    解析啟動時應採用的介面語系：
    0. 若命令列或 vtpulse:// 協定明確帶入 lang/ui_language（如韓語 popup 啟動），優先採用。
    1. 若 config.json 已存在且含有非空 ui_language，永遠以 config.json 為準（不被系統語系覆蓋）。
    2. 若為首次啟動（無 config.json 或尚未寫入 ui_language），則自動偵測作業系統語系。
    """
    if argv is not None:
        argv_lang = parse_startup_language_from_argv(argv)
        if argv_lang:
            return argv_lang
    cfg_p = Path(config_path) if config_path is not None else (PROJECT_ROOT / "config.json")
    try:
        if cfg_p.is_file():
            raw_cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
            if isinstance(raw_cfg, dict):
                saved_lang = str(raw_cfg.get("ui_language") or "").strip()
                if saved_lang:
                    return normalize_language_code(saved_lang)
    except Exception:
        pass
    return detect_default_ui_language(raw_locale=raw_locale, win_lang_id=win_lang_id)


def _load_catalog(lang_code: str) -> Dict[str, str]:
    code = normalize_language_code(lang_code)
    with _LOCK:
        if code in _CATALOGS:
            return _CATALOGS[code]
        fp = LOCALES_DIR / f"{code}.json"
        data: Dict[str, str] = {}
        if fp.is_file():
            try:
                loaded = json.loads(fp.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = {str(k): str(v) for k, v in loaded.items()}
            except Exception:
                data = {}
        _CATALOGS[code] = data
        if code == DEFAULT_LANGUAGE:
            _ZH_REVERSE_INDEX.clear()
            for k, v in data.items():
                if v and v not in _ZH_REVERSE_INDEX:
                    _ZH_REVERSE_INDEX[v] = k
                sv = v.strip()
                if sv and sv not in _ZH_REVERSE_INDEX:
                    _ZH_REVERSE_INDEX[sv] = k
        return data


def reload_catalogs() -> None:
    """清除快取並重新載入所有語系檔。"""
    global _ANY_INDEX_BUILT, _RUNTIME_PHRASES_CACHE, _RUNTIME_PHRASES_RE
    with _LOCK:
        _CATALOGS.clear()
        _ZH_REVERSE_INDEX.clear()
        _ANY_TO_ZH_INDEX.clear()
        _ANY_INDEX_BUILT = False
        _RUNTIME_PHRASES_CACHE = None
        _RUNTIME_PHRASES_RE = None
        for _b in _TR_LOG_OUTPUT_CACHE.values():
            _b.clear()
        cur_lang = _CURRENT_LANG
    _load_catalog(DEFAULT_LANGUAGE)
    _load_catalog(cur_lang)


def _ensure_any_to_zh_index() -> None:
    global _ANY_INDEX_BUILT
    with _LOCK:
        if _ANY_INDEX_BUILT:
            return
        zh_cat = _load_catalog(DEFAULT_LANGUAGE)
        _ANY_TO_ZH_INDEX.clear()
        for code in SUPPORTED_LANGUAGES:
            cat = _load_catalog(code)
            for k, v in cat.items():
                zh_v = zh_cat.get(k)
                if not zh_v or not v:
                    continue
                if v not in _ANY_TO_ZH_INDEX:
                    _ANY_TO_ZH_INDEX[v] = zh_v
                sv = v.strip()
                if sv and sv not in _ANY_TO_ZH_INDEX:
                    _ANY_TO_ZH_INDEX[sv] = zh_v.strip()
        _ANY_INDEX_BUILT = True


def to_canonical_zh(text: str) -> str:
    """將任意語系的 UI 顯示文字還原為標準 zh-TW 原文（用於 Combobox / 狀態內部邏輯比對）。"""
    if not isinstance(text, str) or not text:
        return text
    _ensure_any_to_zh_index()
    with _LOCK:
        hit = _ANY_TO_ZH_INDEX.get(text)
        if hit:
            return hit
        stripped = text.strip()
        if stripped:
            hit2 = _ANY_TO_ZH_INDEX.get(stripped)
            if hit2:
                return hit2
    return text


def get_language() -> str:
    """取得目前作用中的 UI 語系代碼。"""
    with _LOCK:
        return _CURRENT_LANG


def set_language(lang_code: str) -> str:
    """切換目前作用中的 UI 語系並通知已註冊監聽器。"""
    global _CURRENT_LANG
    code = normalize_language_code(lang_code)
    _load_catalog(DEFAULT_LANGUAGE)
    _load_catalog(code)
    with _LOCK:
        _CURRENT_LANG = code
        listeners = list(_LISTENERS)
    for cb in listeners:
        try:
            cb(code)
        except Exception:
            pass
    return code


def register_language_listener(callback: Callable[[str], None]) -> None:
    with _LOCK:
        if callback not in _LISTENERS:
            _LISTENERS.append(callback)


def t(key: str, /, **kwargs: Any) -> str:
    """依目前語系回傳翻譯字串；若缺鍵則安全退回 zh-TW，再缺則回傳原 key。"""
    return t_for_lang(key, None, **kwargs)


def t_for_lang(key: str, /, lang: Optional[str] = None, **kwargs: Any) -> str:
    """依指定語系（None 時採目前作用中語系）回傳翻譯字串；若缺鍵則退回 zh-TW。"""
    target_lang = normalize_language_code(lang) if lang is not None else get_language()
    cur_cat = _load_catalog(target_lang)
    val = cur_cat.get(key)
    if val is None or val == "":
        zh_cat = _load_catalog(DEFAULT_LANGUAGE)
        val = zh_cat.get(key, key)
    if kwargs:
        try:
            return val.format(**kwargs)
        except Exception:
            return val
    return val


def tr_text(raw_text: str, *, _allow_log_fallback: bool = True, _lang: Optional[str] = None) -> str:
    """將繁中 UI 原文精準轉譯為目前語系（保留前後空白，未命中則原樣回傳）。"""
    if not isinstance(raw_text, str) or not raw_text:
        return raw_text
    lang = normalize_language_code(_lang) if _lang is not None else get_language()
    if lang == DEFAULT_LANGUAGE:
        return raw_text
    _load_catalog(DEFAULT_LANGUAGE)
    cur_cat = _load_catalog(lang)

    with _LOCK:
        key = _ZH_REVERSE_INDEX.get(raw_text)
    if key:
        translated = cur_cat.get(key)
        if translated:
            return translated

    stripped = raw_text.strip()
    if stripped and stripped != raw_text:
        with _LOCK:
            key2 = _ZH_REVERSE_INDEX.get(stripped)
        if key2:
            translated2 = cur_cat.get(key2)
            if translated2:
                lead_len = len(raw_text) - len(raw_text.lstrip())
                trail_len = len(raw_text) - len(raw_text.rstrip())
                lead = raw_text[:lead_len] if lead_len > 0 else ""
                trail = raw_text[len(raw_text) - trail_len :] if trail_len > 0 else ""
                return f"{lead}{translated2}{trail}"

    # 動態計數與常見狀態範本翻譯
    m_bq = re.match(r"^批次排程佇列 \((\d+)\)$", stripped)
    if m_bq:
        n = m_bq.group(1)
        return {"en": f"Batch Queue ({n})", "ja": f"一括キュー ({n})", "ko": f"배치 대기열 ({n})"}.get(lang, raw_text)
    m_mr = re.match(r"^📋 多段區間 \((\d+)\)$", stripped)
    if m_mr:
        n = m_mr.group(1)
        return {"en": f"📋 Multi-Range ({n})", "ja": f"📋 複数区間 ({n})", "ko": f"📋 다중 구간 ({n})"}.get(lang, raw_text)
    m_seg = re.match(r"^📼 關聯錄影分段 / 區間 \((\d+)\)$", stripped)
    if m_seg:
        n = m_seg.group(1)
        rep = {"en": f"📼 Segments / Ranges ({n})", "ja": f"📼 関連セグメント / 区間 ({n})", "ko": f"📼 관련 녹화 세그먼트 / 구간 ({n})"}.get(lang, stripped)
        return raw_text.replace(stripped, rep)
    m_ov = re.match(r"^整場直播熱點總覽（總長 ([^｜]+)｜共 (\d+) 支候選，已勾選 (\d+) 支｜點擊跳選、雙擊剪裁）$", stripped)
    if m_ov:
        dur, tot, sel = m_ov.group(1), m_ov.group(2), m_ov.group(3)
        return {
            "en": f"Stream Hotspot Overview (Total {dur} | {tot} candidates, {sel} selected | Click to jump, double-click to trim)",
            "ja": f"配信盛り上がり一覧（総長 {dur}｜候補 {tot} 件・選択 {sel} 件｜クリックで移動、ダブルクリックで微調整）",
            "ko": f"방송 하이라이트 개요 (전체 {dur} | 후보 {tot}개, 선택 {sel}개 | 클릭 이동, 더블클릭 정밀 컷)",
        }.get(lang, raw_text)
    m_run_sel = re.match(r"^★ 執行選中項目 \((\d+)\)$", stripped)
    if m_run_sel:
        n = m_run_sel.group(1)
        return {"en": f"★ Run Selected ({n})", "ja": f"★ 選択項目を実行 ({n})", "ko": f"★ 선택 항목 실행 ({n})"}.get(lang, raw_text)
    m_resume = re.match(r"^▶ 接續跑未完成 \((\d+)\)$", stripped)
    if m_resume:
        n = m_resume.group(1)
        return {"en": f"▶ Resume Pending ({n})", "ja": f"▶ 未完了を再開 ({n})", "ko": f"▶ 미완료 이어하기 ({n})"}.get(lang, raw_text)
    m_dirty_wh = re.match(r"^☁️ 回寫變更內容 \((\d+)\)$", stripped)
    if m_dirty_wh:
        n = m_dirty_wh.group(1)
        return {"en": f"☁️ Push Modified ({n})", "ja": f"☁️ 変更分を書込 ({n})", "ko": f"☁️ 변경 사항 기록 ({n})"}.get(lang, raw_text)
    m_sel_wh = re.match(r"^☁️ 回寫選中列 \((\d+)\)$", stripped)
    if m_sel_wh:
        n = m_sel_wh.group(1)
        return {"en": f"☁️ Push Selected ({n})", "ja": f"☁️ 選択行を書込 ({n})", "ko": f"☁️ 선택 행 기록 ({n})"}.get(lang, raw_text)
    m_del_files = re.match(r"^🗑 刪除對應切片檔案（共 (\d+) 個檔）$", stripped)
    if m_del_files:
        n = m_del_files.group(1)
        return {
            "en": f"🗑 Delete Clip Files ({n} files)",
            "ja": f"🗑 対応切り抜きファイルを削除（計 {n} 件）",
            "ko": f"🗑 해당 클립 파일 삭제 (총 {n}개)",
        }.get(lang, raw_text)

    # 右鍵選單常見動態目標名稱模板（資料夾名稱、指派對象）
    m_sub = re.match(r"^＋ 在「(.+)」底下新增子資料夾\.\.\.$", stripped)
    if m_sub:
        g = m_sub.group(1)
        return {
            "en": f"+ Add Subfolder under \"{g}\"...",
            "ja": f"＋ 「{g}」にサブフォルダを追加...",
            "ko": f"+ \"{g}\" 아래 하위 폴더 추가...",
        }.get(lang, raw_text)
    m_ren = re.match(r"^✏️ 重新命名「(.+)」\.\.\.$", stripped)
    if m_ren:
        g = m_ren.group(1)
        return {
            "en": f"✏️ Rename \"{g}\"...",
            "ja": f"✏️ 「{g}」の名前を変更...",
            "ko": f"✏️ \"{g}\" 이름 변경...",
        }.get(lang, raw_text)
    m_col = re.match(r"^🎨 變更「(.+)」顏色\.\.\.$", stripped)
    if m_col:
        g = m_col.group(1)
        return {
            "en": f"🎨 Change Color of \"{g}\"...",
            "ja": f"🎨 「{g}」の色を変更...",
            "ko": f"🎨 \"{g}\" 색상 변경...",
        }.get(lang, raw_text)
    m_dfol = re.match(r"^🗑 刪除「(.+)」資料夾$", stripped)
    if m_dfol:
        g = m_dfol.group(1)
        return {
            "en": f"🗑 Delete Folder \"{g}\"",
            "ja": f"🗑 「{g}」フォルダを削除",
            "ko": f"🗑 \"{g}\" 폴더 삭제",
        }.get(lang, raw_text)
    m_assign = re.match(r"^📁 (.+)（指派至此資料夾）$", stripped)
    if m_assign:
        g = m_assign.group(1)
        return {
            "en": f"📁 {g} (Assign to Folder)",
            "ja": f"📁 {g}（このフォルダに分類）",
            "ko": f"📁 {g} (이 폴더에 지정)",
        }.get(lang, raw_text)

    # 帶多選後綴的右鍵選單（例如「📂 開啟所在資料夾（共 3 項）」或「📋 複製整列...（共 2 筆）　Ctrl+C」）
    m_suf = re.match(r"^(.+?)（(?:共|已選) (\d+) (項|筆|場|個|支)）(.*)$", stripped)
    if m_suf:
        base_txt, cnt_s, _unit, tail_txt = m_suf.groups()
        base_map = {
            "打開資料夾": ("Open Folder", "フォルダを開く", "폴더 열기"),
            "📂 開啟所在資料夾": ("📂 Open Folder", "📂 フォルダを開く", "📂 폴더 열기"),
            "複製原連結": ("Copy Original URL", "元 URL をコピー", "원본 URL 복사"),
            "在瀏覽器中打開連結": ("Open URL in Browser", "ブラウザで開く", "브라우저에서 열기"),
            "刪除檔案": ("Delete File", "ファイルを削除", "파일 삭제"),
            "🏷️ 管理標籤": ("🏷️ Manage Tags", "🏷️ タグ管理", "🏷️ 태그 관리"),
            "★ 寫入主播記憶": ("★ Save to Memory", "★ メモリに登録", "★ 메모리에 저장"),
            "從清單移除／取消載入（不刪檔）": ("Remove from List (Keep Files)", "一覧から除外（ファイル保持）", "목록에서 제거 (파일 유지)"),
            "📋 複製整列（時間 / 發言者 / 命中內容）": ("📋 Copy Full Row (Time / Speaker / Text)", "📋 行全体をコピー（時刻・発言者・内容）", "📋 전체 행 복사 (시간 / 발언자 / 내용)"),
            "📋 僅複製時間": ("📋 Copy Time Only", "📋 時刻のみコピー", "📋 시간만 복사"),
            "📋 僅複製發言者": ("📋 Copy Speaker Only", "📋 発言者のみコピー", "📋 발언자만 복사"),
            "📋 僅複製命中內容": ("📋 Copy Matched Text Only", "📋 一致内容のみコピー", "📋 일치 내용만 복사"),
            "＋ 加入候選精華清單": ("+ Add to Highlight Candidates", "＋ 切り抜き候補に追加", "+ 하이라이트 후보에 추가"),
            "📁 移至分類資料夾": ("📁 Move to Folder", "📁 分類フォルダへ移動", "📁 분류 폴더로 이동"),
            "🗑 僅刪除原始影片（保留彈幕與切片）": ("🗑 Delete Original Video Only (Keep Chat & Clips)", "🗑 元動画のみ削除（チャット・切抜保持）", "🗑 원본 영상만 삭제 (채팅·클립 유지)"),
            "🗑 刪除影片＋彈幕（保留切片與主播資訊）": ("🗑 Delete Video + Chat (Keep Clips)", "🗑 動画＋チャット削除（切抜保持）", "🗑 영상 + 채팅 삭제 (클립 유지)"),
            "🧹 將剩餘下載檔案全數刪除（僅保留切片）": ("🧹 Delete All Remaining Downloads (Keep Clips Only)", "🧹 残りの保存ファイルを全削除（切抜のみ保持）", "🧹 남은 다운로드 파일 전체 삭제 (클립만 유지)"),
            "🗑 僅刪除所有切片（保留原片）": ("🗑 Delete All Clips Only (Keep Original)", "🗑 全切り抜きのみ削除（元動画保持）", "🗑 모든 클립만 삭제 (원본 유지)"),
            "⚠️ 刪除整場直播（原片＋彈幕＋切片全刪）": ("⚠️ Delete Entire Stream (Video + Chat + Clips)", "⚠️ 配信を完全削除（元動画＋チャット＋切抜）", "⚠️ 전체 방송 삭제 (원본 + 채팅 + 클립)"),
            "▶ 播放選中切片": ("▶ Play Selected Clip", "▶ 選択切り抜きを再生", "▶ 선택 클립 재생"),
            "🗑 刪除選中切片檔案": ("🗑 Delete Selected Clip File", "🗑 選択切り抜きファイルを削除", "🗑 선택 클립 파일 삭제"),
        }
        idx_map = {"en": 0, "ja": 1, "ko": 2}
        if lang in idx_map:
            li = idx_map[lang]
            if base_txt in base_map:
                base_tr = base_map[base_txt][li]
            else:
                cand_tr = tr_text(base_txt, _allow_log_fallback=False, _lang=lang)
                base_tr = cand_tr if cand_tr != base_txt else ""
            if base_tr:
                cnt_fmt = {
                    "en": f" ({cnt_s})",
                    "ja": f"（計 {cnt_s} 件）",
                    "ko": f" (총 {cnt_s}개)",
                }[lang]
                return f"{base_tr}{cnt_fmt}{tail_txt}"
    else:
        # 處理沒有 suffix 時（suffix == ""）也命中 base_map 的選單項目
        _single_menu_map = {
            "📂 開啟所在資料夾": ("📂 Open Folder", "📂 フォルダを開く", "📂 폴더 열기"),
            "刪除檔案": ("Delete File", "ファイルを削除", "파일 삭제"),
            "從清單移除／取消載入（不刪檔）": ("Remove from List (Keep Files)", "一覧から除外（ファイル保持）", "목록에서 제거 (파일 유지)"),
            "📋 複製整列（時間 / 發言者 / 命中內容）　Ctrl+C": ("📋 Copy Full Row (Time / Speaker / Text)\u3000Ctrl+C", "📋 行全体をコピー（時刻・発言者・内容）　Ctrl+C", "📋 전체 행 복사 (시간 / 발언자 / 내용)　Ctrl+C"),
            "＋ 加入候選精華清單": ("+ Add to Highlight Candidates", "＋ 切り抜き候補に追加", "+ 하이라이트 후보에 추가"),
            "📁 移至分類資料夾": ("📁 Move to Folder", "📁 分類フォルダへ移動", "📁 분류 폴더로 이동"),
            "🗑 僅刪除原始影片（保留彈幕與切片）": ("🗑 Delete Original Video Only (Keep Chat & Clips)", "🗑 元動画のみ削除（チャット・切抜保持）", "🗑 원본 영상만 삭제 (채팅·클립 유지)"),
            "🗑 刪除影片＋彈幕（保留切片與主播資訊）": ("🗑 Delete Video + Chat (Keep Clips)", "🗑 動画＋チャット削除（切抜保持）", "🗑 영상 + 채팅 삭제 (클립 유지)"),
            "🧹 將剩餘下載檔案全數刪除（僅保留切片）": ("🧹 Delete All Remaining Downloads (Keep Clips Only)", "🧹 残りの保存ファイルを全削除（切抜のみ保持）", "🧹 남은 다운로드 파일 전체 삭제 (클립만 유지)"),
            "🗑 僅刪除所有切片（保留原片）": ("🗑 Delete All Clips Only (Keep Original)", "🗑 全切り抜きのみ削除（元動画保持）", "🗑 모든 클립만 삭제 (원본 유지)"),
            "⚠️ 刪除整場直播（原片＋彈幕＋切片全刪）": ("⚠️ Delete Entire Stream (Video + Chat + Clips)", "⚠️ 配信を完全削除（元動画＋チャット＋切抜）", "⚠️ 전체 방송 삭제 (원본 + 채팅 + 클립)"),
            "🗑 刪除選中切片檔案": ("🗑 Delete Selected Clip File", "🗑 選択切り抜きファイルを削除", "🗑 선택 클립 파일 삭제"),
        }
        if stripped in _single_menu_map and lang in ("en", "ja", "ko"):
            li = {"en": 0, "ja": 1, "ko": 2}[lang]
            return _single_menu_map[stripped][li]
    m_vod_cnt = re.match(r"^共找到 (\d+) 場舊直播、(\d+) 支已切精華$", stripped)
    if m_vod_cnt:
        a, b = m_vod_cnt.group(1), m_vod_cnt.group(2)
        return {
            "en": f"Found {a} archived streams, {b} clips",
            "ja": f"保存済み配信 {a} 件・切り抜き {b} 本",
            "ko": f"저장된 방송 {a}개, 클립 {b}개",
        }.get(lang, raw_text)
    m_gl_cnt = re.match(
        r"^目前共啟用 (\d+) 個自訂專有名詞（將自動與本場主播名合併餵給 Whisper）$",
        stripped,
    )
    if m_gl_cnt:
        n = m_gl_cnt.group(1)
        return {
            "en": f"{n} custom glossary terms enabled (auto-merged with streamer name for Whisper)",
            "ja": f"現在 {n} 個の固有名詞が有効です（配信者名と自動で統合して Whisper に渡します）",
            "ko": f"현재 {n}개의 사용자 지정 용어 활성화됨 (스트리머 이름과 함께 Whisper에 자동 반영)",
        }.get(lang, raw_text)
    m_br_run = re.match(r"^狀態：運作中，監聽 ([^。]+)。?$", stripped)
    if m_br_run:
        addr = m_br_run.group(1)
        return {
            "en": f"Status: Running, listening on {addr}.",
            "ja": f"状態：稼働中（{addr} で待機中）。",
            "ko": f"상태: 실행 중 ({addr} 수신 대기).",
        }.get(lang, raw_text)
    if stripped == "彈幕：無（自動啟用音軌突波備援）":
        return {
            "en": "Chat: None (audio-spike fallback enabled)",
            "ja": "チャット：なし（音声スパイク検出に自動切替）",
            "ko": "채팅: 없음 (오디오 피크 자동 대체 활성화)",
        }.get(lang, raw_text)
    if stripped.startswith("彈幕："):
        rest = stripped[3:]
        if "｜CC字幕：" in rest:
            c_part, s_part = rest.split("｜CC字幕：", 1)
            c_disp = (
                {"en": "None (audio-spike fallback enabled)", "ja": "なし（音声スパイク検出に自動切替）", "ko": "없음 (오디오 피크 자동 대체)"}.get(lang, c_part)
                if c_part == "無（自動啟用音軌突波備援）"
                else c_part
            )
            return {
                "en": f"Chat: {c_disp} | CC Subtitles: {s_part}",
                "ja": f"チャット：{c_disp}｜CC字幕：{s_part}",
                "ko": f"채팅: {c_disp} | CC 자막: {s_part}",
            }.get(lang, raw_text)
        pfx = {"en": "Chat: ", "ja": "チャット：", "ko": "채팅: "}.get(lang, "彈幕：")
        return f"{pfx}{rest}"
    if stripped.startswith("直播："):
        rest = stripped[3:]
        pfx = {"en": "Stream: ", "ja": "配信：", "ko": "방송: "}.get(lang, "直播：")
        return f"{pfx}{rest}"
    m_sc1 = re.match(r"^僅貼給已選取的 (\d+) 支 Clip$", stripped)
    if m_sc1:
        n = m_sc1.group(1)
        return {
            "en": f"Selected {n} clip(s) only",
            "ja": f"選択中の {n} 本のクリップのみ適用",
            "ko": f"선택한 {n}개 클립에만 적용",
        }.get(lang, raw_text)
    m_sc2 = re.match(r"^整場直播與全部 (\d+) 支 Clip 一起修改$", stripped)
    if m_sc2:
        n = m_sc2.group(1)
        return {
            "en": f"Entire stream & all {n} clip(s)",
            "ja": f"配信全体と全 {n} 本のクリップに適用",
            "ko": f"전체 방송 및 모든 {n}개 클립에 적용",
        }.get(lang, raw_text)
    m_trim_t = re.match(r"^聲畫同步預覽與剪裁 - 第 (\d+) 支精華$", stripped)
    if m_trim_t:
        n = m_trim_t.group(1)
        return {
            "en": f"Preview & Trim - Clip #{n}",
            "ja": f"プレビュー・微調整 - 切り抜き #{n}",
            "ko": f"미리보기 및 정밀 컷 - 클립 #{n}",
        }.get(lang, raw_text)
    m_inst = re.match(r"^一鍵自動安裝：(.+)$", stripped)
    if m_inst:
        n = m_inst.group(1)
        return {"en": f"One-Click Install: {n}", "ja": f"ワンクリック導入：{n}", "ko": f"원클릭 자동 설치: {n}"}.get(lang, raw_text)
    m_srtp = re.match(r"^SRT 字幕預覽 - (.+)$", stripped)
    if m_srtp:
        n = m_srtp.group(1)
        return {"en": f"SRT Preview - {n}", "ja": f"SRT 字幕プレビュー - {n}", "ko": f"SRT 자막 미리보기 - {n}"}.get(lang, raw_text)
    m_cdp = re.match(r"^已開啟 (.+) 專屬登入視窗$", stripped)
    if m_cdp:
        n = m_cdp.group(1)
        return {"en": f"{n} Isolated Login Window Opened", "ja": f"{n} 専用ログインウィンドウを開きました", "ko": f"{n} 전용 로그인 창 열림"}.get(lang, raw_text)
    m_erng = re.match(r"^✏️ 修改區間 #(\d+)（IN / OUT）$", stripped)
    if m_erng:
        n = m_erng.group(1)
        return {"en": f"✏️ Edit Range #{n} (IN / OUT)", "ja": f"✏️ 区間 #{n} を編集（IN / OUT）", "ko": f"✏️ 구간 #{n} 수정 (IN / OUT)"}.get(lang, raw_text)
    m_erow = re.match(r"^編輯 / 檢視第 (\d+) 列詳情$", stripped)
    if m_erow:
        n = m_erow.group(1)
        return {"en": f"Edit / View Row #{n} Details", "ja": f"第 {n} 行の詳細を編集・表示", "ko": f"{n}번째 행 상세 보기 / 편집"}.get(lang, raw_text)
    m_sim = re.match(r"^偵測到相似(.+)$", stripped)
    if m_sim:
        n = m_sim.group(1)
        return {"en": f"Similar {n} Detected", "ja": f"類似する{n}を検出", "ko": f"유사한 {n} 감지됨"}.get(lang, raw_text)
    m_drag_h = re.match(r"^(.+)（可拖曳／Ctrl 多選管理）$", stripped)
    if m_drag_h:
        n = m_drag_h.group(1)
        return {"en": f"{n} (Drag / Ctrl multi-select)", "ja": f"{n}（ドラッグ／Ctrl 複数選択）", "ko": f"{n} (드래그 / Ctrl 다중 선택)"}.get(lang, raw_text)
    if stripped.startswith("架構：") and "｜" in stripped:
        parts = [p.strip() for p in stripped.split("｜")]
        if len(parts) >= 2:
            arch = parts[0].replace("架構：", "").strip()
            stems = parts[1].replace(" 軌：", " stems: ").strip()
            if lang == "en":
                return f"Arch: {arch} | {stems}"
            if lang == "ja":
                return f"構成：{arch}｜{parts[1].replace(' 軌：', ' トラック：')}"
            if lang == "ko":
                return f"구조: {arch} | {parts[1].replace(' 軌：', ' 트랙: ')}"
    m_sh_rest = re.match(r"^\[([^\]]+)\]\s*已還原 (\d+) 列進度（檔案庫：(\d+) 場已有切片、(\d+) 場已有原片）", stripped)
    if m_sh_rest:
        pname, rows, clips_n, vods_n = m_sh_rest.groups()
        if lang == "en":
            return f"[{pname}] Restored {rows} rows (Library: {clips_n} clipped, {vods_n} VODs) | Double-click done rows to load"
        if lang == "ja":
            return f"[{pname}] {rows} 行の進捗を復元（ライブラリ：切抜済 {clips_n}・元動画 {vods_n}）｜ダブルクリックで開く"
        if lang == "ko":
            return f"[{pname}] {rows}개 행 진행 상태 복원 (라이브러리: 클립 {clips_n}개, 원본 {vods_n}개) | 더블클릭으로 열기"
    if stripped.startswith("🏆 極致字準"):
        if lang == "en":
            return "🏆 Max Accuracy (Ready): Best for English & fast speech with natural punctuation; slower speed."
        if lang == "ja":
            return "🏆 最高精度（準備完了）：英語・早口発話と句読点に最適。処理速度はやや低速です。"
        if lang == "ko":
            return "🏆 최고 정확도 (준비됨): 영어 및 빠른 발화·문장부호에 최적, 속도는 다소 느립니다."
    return raw_text


# ── 執行日誌四語轉換層（保留路徑、URL、時間碼與專有名詞） ────────────────────

_LOG_TAG_MAP: Dict[str, Tuple[str, str, str]] = {
    "[系統設定]": ("[Settings]", "[システム設定]", "[시스템 설정]"),
    "[設定]": ("[Settings]", "[設定]", "[설정]"),
    "[語言切換]": ("[Language]", "[言語切替]", "[언어 변경]"),
    "[下載]": ("[Download]", "[ダウンロード]", "[다운로드]"),
    "[直播下載]": ("[Stream DL]", "[配信保存]", "[방송 다운로드]"),
    "[直播側錄]": ("[Live Rec]", "[ライブ録画]", "[라이브 녹화]"),
    "[平行直播側錄]": ("[Parallel Live Rec]", "[並列ライブ録画]", "[병렬 라이브 녹화]"),
    "[停止下載]": ("[Stop Download]", "[ダウンロード停止]", "[다운로드 중지]"),
    "[側錄池]": ("[Live Pool]", "[録画プール]", "[녹화 풀]"),
    "[AI 設定]": ("[AI Settings]", "[AI 設定]", "[AI 설정]"),
    "[環境提醒]": ("[Env Notice]", "[環境通知]", "[환경 알림]"),
    "[Whisper GPU]": ("[Whisper GPU]", "[Whisper GPU]", "[Whisper GPU]"),
    "[Cohere 安裝]": ("[Cohere Install]", "[Cohere 導入]", "[Cohere 설치]"),
    "[GGML 模型]": ("[GGML Model]", "[GGML モデル]", "[GGML 모델]"),
    "[清除剩餘進度]": ("[Clear Remaining]", "[残り進捗クリア]", "[남은 진행률 지우기]"),
    "[批次排程]": ("[Batch Queue]", "[一括スケジュール]", "[배치 대기열]"),
    "[預先下載]": ("[Prefetch]", "[事前ダウンロード]", "[사전 다운로드]"),
    "[清單]": ("[List]", "[リスト]", "[목록]"),
    "[停止]": ("[Stop]", "[停止]", "[중지]"),
    "[表格批次]": ("[Sheet Batch]", "[シート一括]", "[시트 일괄]"),
    "[表格批次失敗]": ("[Sheet Failed]", "[シート失敗]", "[시트 실패]"),
    "[表格批次 Webhook]": ("[Sheet Webhook]", "[シート Webhook]", "[시트 Webhook]"),
    "[瀏覽器插件]": ("[Extension]", "[拡張機能]", "[확장 프로그램]"),
    "[瀏覽器插件停止]": ("[Extension Stop]", "[拡張停止]", "[확장 중지]"),
    "[專屬瀏覽器登入]": ("[Isolated Login]", "[専用ログイン]", "[전용 로그인]"),
    "[拆歌模式]": ("[Song Split]", "[歌枠モード]", "[노래 분리]"),
    "[自動偵測預設]": ("[Auto Preset]", "[自動プリセット]", "[자동 프리셋]"),
    "[本機直播庫]": ("[VOD Library]", "[配信ライブラリ]", "[방송 라이브러리]"),
    "[僅本機模式]": ("[Local-Only]", "[ローカル限定]", "[로컬 전용]"),
    "[語音辨識]": ("[ASR]", "[音声認識]", "[음성 인식]"),
    "[人聲分離]": ("[Vocal Sep]", "[ボーカル分離]", "[보컬 분리]"),
    "[AI 分析]": ("[AI Analysis]", "[AI 解析]", "[AI 분석]"),
    "[詞庫]": ("[Glossary]", "[用語辞書]", "[용어집]"),
    "[主播記憶]": ("[Memory]", "[メモリ]", "[메모리]"),
    "[停止分析]": ("[Stop Scan]", "[解析停止]", "[분석 중지]"),
    "[候選清單]": ("[Candidates]", "[候補一覧]", "[후보 목록]"),
    "[復原 Ctrl+Z]": ("[Undo Ctrl+Z]", "[元に戻す Ctrl+Z]", "[실행 취소 Ctrl+Z]"),
    "[試聽剪裁]": ("[Trim]", "[微調整]", "[정밀 컷]"),
    "[下載佇列]": ("[DL Queue]", "[保存キュー]", "[다운로드 대기열]"),
    "[熱點預篩]": ("[Hotspot]", "[盛り上がり検出]", "[하이라이트 스캔]"),
    "[快取]": ("[Cache]", "[キャッシュ]", "[캐시]"),
    "[拖放]": ("[Drop]", "[ドラッグ＆ドロップ]", "[드래그 앤 드롭]"),
    "[自動分類]": ("[Auto-Group]", "[自動分類]", "[자동 분류]"),
    "[環境健檢]": ("[Env Check]", "[環境チェック]", "[환경 점검]"),
    "[MCP 設定]": ("[MCP Settings]", "[MCP 設定]", "[MCP 설정]"),
    "[無損分軌完成]": ("[Track Split Done]", "[音声抽出完了]", "[트랙 추출 완료]"),
    "[字幕]": ("[Subtitle]", "[字幕]", "[자막]"),
    "[歌回]": ("[Singing]", "[歌枠]", "[노래 방송]"),
    "[免載整片自動備援]": ("[No-VOD Audio Fallback]", "[元動画省略・音声フォールバック]", "[원본 생략 오디오 폴백]"),
    "[錯誤]": ("[Error]", "[エラー]", "[오류]"),
    "[警告]": ("[Warning]", "[警告]", "[경고]"),
    "[失敗]": ("[Failed]", "[失敗]", "[실패]"),
    "[成功]": ("[Success]", "[成功]", "[성공]"),
    "[完成]": ("[Done]", "[完了]", "[완료]"),
}

_LOG_PHRASE_MAP: List[Tuple[str, str, str, str]] = [
    ("已儲存", "Saved", "保存しました", "저장됨"),
    ("已完成", "Completed", "完了しました", "완료됨"),
    ("已取消", "Cancelled", "キャンセルしました", "취소됨"),
    ("已停止", "Stopped", "停止しました", "중지됨"),
    ("已跳過", "Skipped", "スキップしました", "건너뜀"),
    ("下載完成", "Download completed", "ダウンロード完了", "다운로드 완료"),
    ("下載失敗", "Download failed", "ダウンロード失敗", "다운로드 실패"),
    ("開始下載", "Starting download", "ダウンロード開始", "다운로드 시작"),
    ("正在下載", "Downloading", "ダウンロード中", "다운로드 중"),
    ("正在分析", "Analyzing", "解析中", "분석 중"),
    ("正在停止分析...", "Stopping analysis...", "解析を停止中...", "분석 중지 중..."),
    ("正在掃描", "Scanning", "スキャン中", "스캔 중"),
    ("正在轉錄", "Transcribing", "文字起こし中", "전사 중"),
    ("正在切片", "Exporting clips", "切り抜き出力中", "클립 내보내는 중"),
    ("開始執行", "Starting", "実行開始", "실행 시작"),
    ("已加入背景佇列", "Added to background queue", "バックグラウンドキューに追加しました", "백그라운드 대기열에 추가됨"),
    ("已加入下載佇列", "Added to download queue", "ダウンロードキューに追加しました", "다운로드 대기열에 추가됨"),
    ("已自動歸入本機直播庫", "Auto-archived to VOD Library", "配信ライブラリに自動登録しました", "로컬 방송 라이브러리에 자동 저장됨"),
    ("已歸入本機直播庫", "Archived to VOD Library", "配信ライブラリに登録しました", "로컬 방송 라이브러리에 저장됨"),
    ("已自動套用", "Auto-applied", "自動適用しました", "자동 적용됨"),
    ("已套用情境預設", "Applied preset", "プリセットを適用しました", "프리셋 적용됨"),
    ("並自動儲存", "and auto-saved", "し自動保存しました", "및 자동 저장됨"),
    ("已解鎖拆歌選單", "Song split unlocked", "歌枠メニューのロックを解除しました", "노래 분리 잠금 해제됨"),
    ("已自動重設為「一般精華」並重新上鎖防誤觸", "Reset to Standard and re-locked", "通常モードに戻し再ロックしました", "일반 모드로 초기화 후 다시 잠금"),
    ("目前有任務執行中，新語言已儲存，將於任務結束後自動套用。", "Tasks are running. New language saved and will apply once tasks finish.", "処理中のタスクがあります。言語設定を保存し、完了後に自動適用します。", "진행 중인 작업이 있어 새 언어를 저장했습니다. 작업 종료 후 자동 적용됩니다."),
    ("已切換為「自動依標題偵測」，載入或下載影片時將自動套用對應情境。", "Switched to Auto by Title; preset will auto-apply when loading videos.", "タイトル自動判定に切り替えました。動画読込時に自動適用されます。", "제목 자동 감지로 전환되었습니다. 영상 로드 시 자동 적용됩니다."),
    ("已啟動本機橋接伺服器", "Local bridge server started", "ローカルブリッジサーバーを起動しました", "로컬 브리지 서버 시작됨"),
    ("已開啟獨立登入視窗", "Opened isolated login window", "専用ログインウィンドウを開きました", "전용 로그인 창 열림"),
    ("已回寫", "Written back", "書き込み完了", "기록 완료"),
    ("批次完成", "Batch completed", "一括処理完了", "일괄 처리 완료"),
    ("任務完成", "Task completed", "タスク完了", "작업 완료"),
    ("請先開啟", "Please open", "先に開いてください：", "먼저 열어주세요: "),
    ("無法讀取", "Failed to read", "読み込みに失敗：", "읽기 실패: "),
    ("找不到檔案", "File not found", "ファイルが見つかりません", "파일을 찾을 수 없음"),
    ("逾時", "Timed out", "タイムアウト", "시간 초과"),
    ("請先選取", "Please select", "先に選択してください：", "먼저 선택하세요: "),
    ("請先輸入", "Please enter", "先に入力してください：", "먼저 입력하세요: "),
    ("確定要刪除", "Are you sure you want to delete", "削除してもよろしいですか：", "정말 삭제하시겠습니까: "),
    ("確定要永久移除", "Permanently remove", "完全に削除してもよろしいですか：", "영구적으로 제거하시겠습니까: "),
    ("名稱重複", "Duplicate Name", "名前が重複しています", "중복된 이름"),
    ("已存在", "already exists", "はすでに存在します", "이미 존재합니다"),
    ("操作完成", "Operation completed", "操作が完了しました", "작업이 완료되었습니다"),
    ("開啟失敗", "Failed to open", "開けませんでした", "열기 실패"),
    ("儲存失敗", "Failed to save", "保存に失敗しました", "저장 실패"),
    ("載入失敗", "Failed to load", "読み込みに失敗しました", "불러오기 실패"),
    ("成功", "Succeeded", "成功", "성공"),
    ("失敗", "Failed", "失敗", "실패"),
]


_RUNTIME_PHRASES_CACHE: Optional[Dict[str, Tuple[str, str, str]]] = None
_RUNTIME_PHRASES_RE: Optional[re.Pattern] = None
_VTUBER_PROTECT_WORDS: Tuple[str, ...] = ("灰妲", "熙歌180", "熙歌145", "露恰超可愛", "露恰可愛", "古拉", "特別企劃", "日語歌回", "暗影詩章")
_TR_LOG_OUTPUT_CACHE: Dict[str, Set[str]] = {"en": set(), "ja": set(), "ko": set()}
_TR_LOG_CACHE_MAX = 8192
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_JA_KANA_RE = re.compile(r"[\u3040-\u30ff]")
# 現代日文新字體中絕不出現的台灣繁體獨有字形（用於區分「已翻譯日文」與「未翻譯繁中」）
_TW_ONLY_FOR_JA_RE = re.compile(
    r"[這們與點顯關錄區覽繼續檢聲體壓傳轉變實據圍總當從讓將畫圖寫讀賣廣廳廠廢戰戲擴攝數斷會樣樂權歸氣沒淨滿營獨產發盡礦稱穩繪聽肅腦舉萬藏號蟲裝觀覺譯證讚賴踐輕輛辭邊醫釋鐵險隱雙雜驅驗髮齊齒龍龜處訊檔裡鈕篩嗎呢吧喔呀啦嘛儲刪籤]"
)
_DUP_EN_RE = re.compile(r"\b([A-Za-z]{2,})\s+\1\b", re.IGNORECASE)
_DUP_KATA_RE = re.compile(r"([\u30a0-\u30ff]{2,})\1")
_DUP_KO_RE = re.compile(r"([\uac00-\ud7a3]{2,})\1")
_DUP_CJK_WORD_RE = re.compile(r"([\u4e00-\u9fff]{2,})\1")


def _collapse_adjacent_duplicates(text: str, lang_code: str) -> str:
    """移除因片語邊界相接偶發產生的連續重複詞（防疊字安全網，支援三連詞收斂）。"""
    out = text
    for _ in range(3):
        prev = out
        if lang_code == "en":
            out = _DUP_EN_RE.sub(r"\1", out)
        elif lang_code == "ja":
            out = _DUP_KATA_RE.sub(r"\1", out)
            out = _DUP_CJK_WORD_RE.sub(r"\1", out)
        elif lang_code == "ko":
            out = _DUP_KO_RE.sub(r"\1", out)
        if out == prev:
            break
    return out


def _remember_tr_log_output(lang_code: str, out: str) -> None:
    with _LOCK:
        bucket = _TR_LOG_OUTPUT_CACHE.get(lang_code)
        if bucket is None:
            return
        if len(bucket) >= _TR_LOG_CACHE_MAX:
            bucket.clear()
        bucket.add(out)


def _get_runtime_phrases() -> Tuple[Dict[str, Tuple[str, str, str]], Optional[re.Pattern]]:
    global _RUNTIME_PHRASES_CACHE, _RUNTIME_PHRASES_RE
    with _LOCK:
        if _RUNTIME_PHRASES_CACHE is not None:
            return _RUNTIME_PHRASES_CACHE, _RUNTIME_PHRASES_RE
        table: Dict[str, Tuple[str, str, str]] = {}
        fp = LOCALES_DIR / "runtime_phrases.json"
        if fp.is_file():
            try:
                raw = json.loads(fp.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        if isinstance(k, str) and k and isinstance(v, (list, tuple)) and len(v) >= 3:
                            table[k] = (str(v[0]), str(v[1]), str(v[2]))
            except Exception:
                pass
        for k, v in _LOG_TAG_MAP.items():
            if k not in table:
                table[k] = v
        for zh_p, en_p, ja_p, ko_p in _LOG_PHRASE_MAP:
            if zh_p not in table:
                table[zh_p] = (en_p, ja_p, ko_p)
        # 依字長由長到短排序，確保長片語與整句優先命中
        if table:
            ordered = sorted(table.keys(), key=len, reverse=True)
            pattern = re.compile("|".join(re.escape(k) for k in ordered))
        else:
            pattern = None
        _RUNTIME_PHRASES_CACHE = table
        _RUNTIME_PHRASES_RE = pattern
        return table, pattern


def tr_log(msg: str) -> str:
    """將輸出至 UI 日誌框／提示框／狀態欄的訊息依目前語系轉換（具冪等性，保留路徑、URL、時間碼與 VTuber 專有名詞）。"""
    lang = get_language()
    if not isinstance(msg, str) or not msg or lang == DEFAULT_LANGUAGE:
        return msg
    idx_map = {"en": 0, "ja": 1, "ko": 2}
    li = idx_map.get(lang)
    if li is None:
        return msg

    # 0. 冪等性早退保護：已翻譯過的輸出再次傳入時直接原樣回傳，絕不二次拆字造成疊字
    with _LOCK:
        if msg in _TR_LOG_OUTPUT_CACHE.get(lang, ()):
            return msg
    if lang in ("en", "ko") and not _CJK_CHAR_RE.search(msg):
        return msg
    if lang == "ja":
        if not _CJK_CHAR_RE.search(msg):
            return msg
        if _JA_KANA_RE.search(msg) and not _TW_ONLY_FOR_JA_RE.search(msg):
            return msg
        ja_cat = _load_catalog("ja")
        if msg in ja_cat.values() or msg.strip() in ja_cat.values():
            return msg

    # 1. 先嘗試精準字典命中
    direct = tr_text(msg, _allow_log_fallback=False, _lang=lang)
    if direct != msg:
        _remember_tr_log_output(lang, direct)
        return direct

    # 2. 保護 URL、Windows 磁碟路徑與白名單 VTuber 專有名詞不被替換
    protected: List[str] = []

    def _mask(m: re.Match) -> str:
        protected.append(m.group(0))
        return f"__VTP_KEEP_{len(protected) - 1}__"

    out = re.sub(r"https?://\S+|[A-Za-z]:\\[^\s\"'<>|）)]+", _mask, msg)
    for vw in _VTUBER_PROTECT_WORDS:
        if vw in out:
            protected.append(vw)
            out = out.replace(vw, f"__VTP_KEEP_{len(protected) - 1}__")

    # 3. 單次掃描套用最長優先四語片語庫
    table, pattern = _get_runtime_phrases()
    if pattern is not None:
        def _rep(m: re.Match) -> str:
            entry = table.get(m.group(0))
            if not entry:
                return m.group(0)
            rep = entry[li]
            # 英文相鄰單詞間補適當空白，避免連在一起
            if li == 0 and rep and rep[0].isalnum():
                return " " + rep
            return rep

        out = pattern.sub(_rep, out)
        if li == 0:
            out = re.sub(r" {2,}", " ", out)
            out = re.sub(r"\(\s+", "(", out)
            out = re.sub(r"\[\s+", "[", out)
            out = re.sub(r"「\s+", "「", out)
            out = out.strip()
        out = _collapse_adjacent_duplicates(out, lang)

    # 4. 還原被保護的 URL、路徑與專有名詞
    for i, orig in enumerate(protected):
        out = out.replace(f"__VTP_KEEP_{i}__", orig)
    _remember_tr_log_output(lang, out)
    return out


# ── 內建出廠預設項目四語集中對照表（Canonical Key ↔ 四語顯示名） ─────────────
# 設計原則：
# 1. 內部資料結構與 config.json 一律保存 Canonical（舊版繁中基準名），完全向下相容既有設定與直播庫。
# 2. UI 層顯示時透過 localize_builtin_name / localize_builtin_path 依目前語系即時轉換。
# 3. UI 層寫回或篩選時透過 canonicalize_builtin_name / canonicalize_builtin_path 還原為 Canonical，
#    確保切換語言時絕不重複建立多個不同語言版本的預設資料夾／分類／標籤／詞庫。
# 4. 凡不在下表內的使用者自訂名稱（或使用者改名後的新名稱）一律原樣保留，絕不覆蓋或翻譯。

BUILTIN_DEFAULTS_I18N: Dict[str, Dict[str, Dict[str, str]]] = {
    "vod_group": {
        "主播": {
            "zh-TW": "主播",
            "en": "Streamers",
            "ja": "配信者",
            "ko": "스트리머",
        },
        "雜談精華": {
            "zh-TW": "雜談精華",
            "en": "Chatting Highlights",
            "ja": "雑談切り抜き",
            "ko": "잡담 하이라이트",
        },
        "歌回": {
            "zh-TW": "歌回",
            "en": "Karaoke",
            "ja": "歌枠",
            "ko": "노래방",
        },
        "遊戲實況": {
            "zh-TW": "遊戲實況",
            "en": "Gaming",
            "ja": "ゲーム実況",
            "ko": "게임 방송",
        },
    },
    "tag": {
        "雜談": {
            "zh-TW": "雜談",
            "en": "Chatting",
            "ja": "雑談",
            "ko": "잡담",
        },
        "歌回": {
            "zh-TW": "歌回",
            "en": "Karaoke",
            "ja": "歌枠",
            "ko": "노래방",
        },
        "恐遊": {
            "zh-TW": "恐遊",
            "en": "Horror",
            "ja": "ホラゲー",
            "ko": "공포게임",
        },
        "聯動": {
            "zh-TW": "聯動",
            "en": "Collab",
            "ja": "コラボ",
            "ko": "합방",
        },
        "連動": {
            "zh-TW": "連動",
            "en": "Collab",
            "ja": "コラボ",
            "ko": "합방",
        },
        "企劃": {
            "zh-TW": "企劃",
            "en": "Special Event",
            "ja": "企画",
            "ko": "기획",
        },
        "凸待": {
            "zh-TW": "凸待",
            "en": "Call-in",
            "ja": "凸待ち",
            "ko": "돌발 통화",
        },
        "會限": {
            "zh-TW": "會限",
            "en": "Members-Only",
            "ja": "メン限",
            "ko": "멤버십 전용",
        },
        "快打旋風6": {
            "zh-TW": "快打旋風6",
            "en": "Street Fighter 6",
            "ja": "スト6",
            "ko": "스트리트 파이터 6",
        },
        "工作台": {
            "zh-TW": "工作台",
            "en": "Study / Work",
            "ja": "作業枠",
            "ko": "작업 방송",
        },
        "繪圖": {
            "zh-TW": "繪圖",
            "en": "Drawing",
            "ja": "お絵描き",
            "ko": "그림 방송",
        },
        "抽獎": {
            "zh-TW": "抽獎",
            "en": "Giveaway",
            "ja": "抽選",
            "ko": "추첨",
        },
    },
    "glossary_group": {
        "日常通用詞庫": {
            "zh-TW": "日常通用詞庫",
            "en": "Daily General Glossary",
            "ja": "日常・汎用辞書",
            "ko": "일상 공용 용어집",
        },
        "個人主播名詞庫": {
            "zh-TW": "個人主播名詞庫",
            "en": "Streamer Glossary",
            "ja": "配信者固有名詞辞書",
            "ko": "스트리머 고유 용어집",
        },
        "遊戲名詞庫": {
            "zh-TW": "遊戲名詞庫",
            "en": "Gaming Glossary",
            "ja": "ゲーム用語辞書",
            "ko": "게임 용어집",
        },
    },
    "shortcut_preset": {
        "DaVinci Resolve（達芬奇）": {
            "zh-TW": "DaVinci Resolve（達芬奇）",
            "en": "DaVinci Resolve",
            "ja": "DaVinci Resolve",
            "ko": "DaVinci Resolve",
        },
        "Premiere Pro（PR）": {
            "zh-TW": "Premiere Pro（PR）",
            "en": "Premiere Pro (PR)",
            "ja": "Premiere Pro (PR)",
            "ko": "Premiere Pro (PR)",
        },
        "Final Cut Pro（FCP）": {
            "zh-TW": "Final Cut Pro（FCP）",
            "en": "Final Cut Pro (FCP)",
            "ja": "Final Cut Pro (FCP)",
            "ko": "Final Cut Pro (FCP)",
        },
        "剪映（CapCut）": {
            "zh-TW": "剪映（CapCut）",
            "en": "CapCut",
            "ja": "CapCut",
            "ko": "CapCut",
        },
        "自訂（Custom）": {
            "zh-TW": "自訂（Custom）",
            "en": "Custom",
            "ja": "カスタム",
            "ko": "사용자 지정",
        },
    },
    "palette_color": {
        "薄荷綠": {"zh-TW": "薄荷綠", "en": "Mint Green", "ja": "ミントグリーン", "ko": "민트 그린"},
        "櫻花粉": {"zh-TW": "櫻花粉", "en": "Sakura Pink", "ja": "さくらピンク", "ko": "사쿠라 핑크"},
        "天空藍": {"zh-TW": "天空藍", "en": "Sky Blue", "ja": "スカイブルー", "ko": "스카이 블루"},
        "奶油黃": {"zh-TW": "奶油黃", "en": "Cream Yellow", "ja": "クリームイエロー", "ko": "크림 옐로우"},
        "薰衣草": {"zh-TW": "薰衣草", "en": "Lavender", "ja": "ラベンダー", "ko": "라벤더"},
        "蜜桃橘": {"zh-TW": "蜜桃橘", "en": "Peach Orange", "ja": "ピーチオレンジ", "ko": "피치 오렌지"},
        "水青色": {"zh-TW": "水青色", "en": "Aqua Cyan", "ja": "アクアシアン", "ko": "아쿠아 시안"},
        "銀灰色": {"zh-TW": "銀灰色", "en": "Silver Gray", "ja": "シルバーグレー", "ko": "실버 그레이"},
    },
}

_BUILTIN_REVERSE_MAP: Dict[str, Dict[str, str]] = {}
for _cat, _entries in BUILTIN_DEFAULTS_I18N.items():
    _rev: Dict[str, str] = {}
    for _canon, _langs in _entries.items():
        _rev[_canon] = _canon
        _rev[_canon.lower()] = _canon
        for _lval in _langs.values():
            if _lval not in _rev:
                _rev[_lval] = _canon
            if _lval.lower() not in _rev:
                _rev[_lval.lower()] = _canon
    _BUILTIN_REVERSE_MAP[_cat] = _rev

DEFAULT_DAILY_GLOSSARY_TERMS_BY_LANG: Dict[str, str] = {
    "zh-TW": "SC, 歌回, 雜談, 連動, 降落, 精華",
    "en": "Super Chat, Karaoke, Chatting, Collab, Raid, Highlights",
    "ja": "スパチャ, 歌枠, 雑談, コラボ, レイド, 切り抜き",
    "ko": "슈퍼챗, 노래방, 잡담, 합방, 레이드, 하이라이트",
}


def _normalize_term_list_signature(raw_terms: str) -> Tuple[str, ...]:
    s = str(raw_terms or "").replace("，", ",").replace("、", ",").replace("\n", ",")
    return tuple(tok.strip().lower() for tok in s.split(",") if tok.strip())


_DEFAULT_DAILY_GLOSSARY_SIGNATURES: Set[Tuple[str, ...]] = {
    _normalize_term_list_signature(v) for v in DEFAULT_DAILY_GLOSSARY_TERMS_BY_LANG.values()
}


def is_builtin_default_glossary_terms(raw_terms: str) -> bool:
    """判斷一段詞庫詞彙是否恰好為尚未客製化的出廠預設日常詞組（支援四語任一版本辨識）。"""
    sig = _normalize_term_list_signature(raw_terms)
    return bool(sig) and sig in _DEFAULT_DAILY_GLOSSARY_SIGNATURES


def localize_builtin_glossary_terms(raw_terms: str, *, lang: Optional[str] = None) -> str:
    """若為出廠預設詞組，依目前語系回傳對應四語版本；若使用者已自訂則原樣回傳。"""
    if not is_builtin_default_glossary_terms(raw_terms):
        return raw_terms
    code = normalize_language_code(lang) if lang is not None else get_language()
    return DEFAULT_DAILY_GLOSSARY_TERMS_BY_LANG.get(code, DEFAULT_DAILY_GLOSSARY_TERMS_BY_LANG[DEFAULT_LANGUAGE])


def canonicalize_builtin_glossary_terms(raw_terms: str) -> str:
    """若為任一語系的出廠預設詞組，正規化回 Canonical 預設字串儲存；自訂內容原樣保留。"""
    if not is_builtin_default_glossary_terms(raw_terms):
        return raw_terms
    return DEFAULT_DAILY_GLOSSARY_TERMS_BY_LANG[DEFAULT_LANGUAGE]


def is_builtin_name(category: str, name: str) -> bool:
    s = str(name or "").strip()
    if not s:
        return False
    rev = _BUILTIN_REVERSE_MAP.get(category)
    return bool(rev and (s in rev or s.lower() in rev))


def canonicalize_builtin_name(category: str, display_name: str) -> str:
    """將內建預設項目的任一語系顯示名還原為 Canonical 名稱；非內建自訂名稱原樣回傳。"""
    s = str(display_name or "").strip()
    if not s:
        return display_name
    rev = _BUILTIN_REVERSE_MAP.get(category)
    if not rev:
        return display_name
    return rev.get(s) or rev.get(s.lower()) or display_name


def localize_builtin_name(category: str, raw_name: str, *, lang: Optional[str] = None) -> str:
    """將內建預設項目依目標語系轉換為顯示名；非內建自訂名稱原樣回傳。"""
    s = str(raw_name or "").strip()
    if not s:
        return raw_name
    canon = canonicalize_builtin_name(category, s)
    entries = BUILTIN_DEFAULTS_I18N.get(category)
    if not entries or canon not in entries:
        return raw_name
    code = normalize_language_code(lang) if lang is not None else get_language()
    return entries[canon].get(code, canon)


def localize_builtin_path(
    category: str,
    path: str,
    *,
    sep: str = " / ",
    lang: Optional[str] = None,
) -> str:
    """將多層群組路徑中屬於出廠預設的層級節點在地化，自訂子節點（如主播名）原樣保留。"""
    s = str(path or "").strip()
    if not s:
        return path
    parts = [p.strip() for p in s.split(sep)]
    localized = [localize_builtin_name(category, p, lang=lang) for p in parts]
    return sep.join(localized)


def canonicalize_builtin_path(
    category: str,
    display_path: str,
    *,
    sep: str = " / ",
) -> str:
    """將多層群組顯示路徑中屬於出廠預設的層級節點正規化回 Canonical，自訂節點原樣保留。"""
    s = str(display_path or "").strip()
    if not s:
        return display_path
    parts = [p.strip() for p in s.split(sep)]
    canon = [canonicalize_builtin_name(category, p) for p in parts]
    return sep.join(canon)


# ── 內部邏輯代碼正規化（嚴格分離顯示文字與核心業務邏輯） ──────────────────

def normalize_song_split_code(raw_mode: str) -> str:
    """將任意語系的拆歌模式顯示文字或代碼正規化為穩定內部代碼：none / songs_and_chat / songs_only。"""
    s = str(raw_mode or "").strip()
    low = s.lower()
    if low in ("none", "songs_and_chat", "songs_only"):
        return low
    if "僅拆歌曲" in s or "songs only" in low or "歌枠のみ" in s or "曲のみ" in s or "노래만" in s:
        return "songs_only"
    if (
        "歌曲 ＋ 雜談精華" in s
        or "歌曲+雜談" in s
        or "songs + highlights" in low
        or "歌＋雑談" in s
        or "노래 + 하이라이트" in s
    ):
        return "songs_and_chat"
    return "none"


def normalize_asr_lang_code(raw_val: str) -> str:
    """將任意語系的 ASR 來源語言下拉顯示文字或代碼正規化為標準代碼（自動偵測一律回傳 ''）。"""
    s = str(raw_val or "").strip()
    low = s.lower()
    if not s or low in ("auto", "auto detect", "自動偵測", "自動検出", "자동 감지"):
        return ""
    for code in ("zh-TW", "zh-CN", "zh", "ja", "en", "ko", "yue", "id", "de", "fr"):
        if low == code.lower() or f"({code.lower()})" in low or f"（{code.lower()}）" in low:
            return code
    return s


def normalize_sheet_review_code(raw_status: str) -> str:
    """將任意語系的試算表審核狀態正規化為穩定內部代碼：keep / skip / pending。"""
    s = str(raw_status or "").strip()
    low = s.lower()
    if low in ("keep", "ok", "yes", "approved", "保留", "採用", "残す", "유지", "보관"):
        return "keep"
    if low in ("skip", "no", "ignored", "drop", "略過", "跳過", "スキップ", "除外", "건너뛰기", "제외"):
        return "skip"
    return "pending"


# ── Tkinter 遞迴即時多語套用器 ───────────────────────────────────────────────

def _apply_menu_i18n(menu: Any) -> None:
    try:
        end_idx = menu.index("end")
    except Exception:
        return

    if end_idx is None:
        return
    orig_map: Dict[int, str] = getattr(menu, "_vtp_i18n_orig_menu_labels", None) or {}
    if not hasattr(menu, "_vtp_i18n_orig_menu_labels"):
        setattr(menu, "_vtp_i18n_orig_menu_labels", orig_map)
    for i in range(int(end_idx) + 1):
        try:
            mtype = menu.type(i)
            if mtype in ("command", "checkbutton", "radiobutton", "cascade"):
                if i not in orig_map:
                    orig_map[i] = to_canonical_zh(str(menu.entrycget(i, "label") or ""))
                new_lbl = tr_text(orig_map[i])
                if new_lbl:
                    menu.entryconfigure(i, label=new_lbl)
        except Exception:
            continue


def apply_i18n_to_widget_tree(widget: Any) -> None:
    """遞迴套用目前語系至視窗標題、所有按鈕／標籤／分頁／表格標頭與選單。"""
    if widget is None:
        return
    try:
        if hasattr(widget, "winfo_exists") and not widget.winfo_exists():
            return
    except Exception:
        return

    explicit_key = getattr(widget, "_vtp_i18n_key", None)
    if explicit_key:
        try:
            widget.configure(text=t(str(explicit_key)))
        except Exception:
            pass
        try:
            for child in widget.winfo_children():
                apply_i18n_to_widget_tree(child)
        except Exception:
            pass
        return

    # 1. 視窗標題（Tk / Toplevel）：一律先正規化為繁中基準原文，避免在非繁中啟動時把外語標題鎖死為原文
    if hasattr(widget, "title") and callable(widget.title):
        try:
            cur_title = str(widget.title() or "")
            orig_title = getattr(widget, "_vtp_i18n_orig_title", None)
            last_title = getattr(widget, "_vtp_i18n_last_title", None)
            if orig_title is None:
                if cur_title:
                    orig_title = to_canonical_zh(cur_title)
                    setattr(widget, "_vtp_i18n_orig_title", orig_title)
            elif last_title is not None and cur_title and cur_title != last_title:
                orig_title = to_canonical_zh(cur_title)
                setattr(widget, "_vtp_i18n_orig_title", orig_title)
            if orig_title:
                new_title = tr_text(orig_title)
                setattr(widget, "_vtp_i18n_last_title", new_title)
                if new_title != cur_title:
                    widget.title(new_title)
        except Exception:
            pass

    cls_name = ""
    try:
        cls_name = str(widget.winfo_class() or "")
    except Exception:
        pass

    # 2. Notebook 分頁標題
    if cls_name == "TNotebook":
        try:
            tabs = widget.tabs()
            orig_tabs: Dict[str, str] = getattr(widget, "_vtp_i18n_orig_tabs", None) or {}
            if not hasattr(widget, "_vtp_i18n_orig_tabs"):
                setattr(widget, "_vtp_i18n_orig_tabs", orig_tabs)
            for tab_id in tabs:
                if tab_id not in orig_tabs:
                    orig_tabs[tab_id] = to_canonical_zh(str(widget.tab(tab_id, "text") or ""))
                widget.tab(tab_id, text=tr_text(orig_tabs[tab_id]))
        except Exception:
            pass

    # 3. Treeview 欄位標頭
    elif cls_name == "Treeview":
        try:
            cols = list(widget.cget("columns") or ())
            orig_heads: Dict[str, str] = getattr(widget, "_vtp_i18n_orig_headings", None) or {}
            if not hasattr(widget, "_vtp_i18n_orig_headings"):
                setattr(widget, "_vtp_i18n_orig_headings", orig_heads)
            for col in ("#0", *cols):
                try:
                    if col not in orig_heads:
                        h_txt = str(widget.heading(col, "text") or "")
                        if h_txt:
                            orig_heads[col] = to_canonical_zh(h_txt)
                    if col in orig_heads:
                        widget.heading(col, text=tr_text(orig_heads[col]))
                except Exception:
                    continue
        except Exception:
            pass

    # 4. Menu 選單
    elif cls_name == "Menu":
        _apply_menu_i18n(widget)

    # 4.5. Combobox 下拉式選單（同步更新 values 清單與目前選中值，保留使用者選項不重置）
    elif cls_name == "TCombobox":
        try:
            if not getattr(widget, "_vtp_i18n_skip", False):
                cur_vals = tuple(str(v) for v in (widget.cget("values") or ()))
                last_applied_vals = getattr(widget, "_vtp_i18n_last_combo_values", None)
                orig_vals = getattr(widget, "_vtp_i18n_orig_combo_values", None)
                if orig_vals is None or (last_applied_vals is not None and cur_vals != last_applied_vals):
                    orig_vals = tuple(to_canonical_zh(v) for v in cur_vals)
                    setattr(widget, "_vtp_i18n_orig_combo_values", orig_vals)
                if orig_vals:
                    new_vals = tuple(tr_text(v) for v in orig_vals)
                    setattr(widget, "_vtp_i18n_last_combo_values", new_vals)
                    if new_vals != cur_vals:
                        widget.configure(values=new_vals)

                cur_val = str(widget.get() or "")
                if cur_val:
                    canon_cur = to_canonical_zh(cur_val)
                    new_cur = tr_text(canon_cur)
                    if new_cur != cur_val:
                        tv_name = str(widget.cget("textvariable") or "").strip()
                        if tv_name:
                            widget.tk.globalsetvar(tv_name, new_cur)
                        else:
                            widget.set(new_cur)
        except Exception:
            pass

    # 5. 一般文字元件（Label / Button / Checkbutton / Radiobutton / LabelFrame）
    elif cls_name in (
        "Label",
        "TLabel",
        "Button",
        "TButton",
        "Checkbutton",
        "TCheckbutton",
        "Radiobutton",
        "TRadiobutton",
        "Labelframe",
        "TLabelframe",
    ):
        try:
            # 若元件有綁定 textvariable 且為動態資料顯示，不覆蓋其 text
            has_tv = False
            try:
                has_tv = bool(str(widget.cget("textvariable") or "").strip())
            except Exception:
                has_tv = False
            if not has_tv:
                orig_txt = getattr(widget, "_vtp_i18n_orig_text", None)
                cur_txt = str(widget.cget("text") or "")
                last_applied_txt = getattr(widget, "_vtp_i18n_last_text", None)
                if orig_txt is None:
                    if cur_txt:
                        orig_txt = to_canonical_zh(cur_txt)
                        setattr(widget, "_vtp_i18n_orig_text", orig_txt)
                elif last_applied_txt is not None and cur_txt and cur_txt != last_applied_txt:
                    # 元件文字曾被動態更新（例如自動分類燈、解鎖拆歌按鈕），同步更新基準原文
                    orig_txt = to_canonical_zh(cur_txt)
                    setattr(widget, "_vtp_i18n_orig_text", orig_txt)
                if orig_txt:
                    new_txt = tr_text(orig_txt)
                    setattr(widget, "_vtp_i18n_last_text", new_txt)
                    if new_txt != cur_txt:
                        widget.configure(text=new_txt)
            elif cls_name in ("Label", "TLabel", "Button", "TButton", "Checkbutton", "TCheckbutton", "Radiobutton", "TRadiobutton"):
                # 對於綁定 textvariable 的狀態標籤或動態切換按鈕，命中字典時亦即時翻譯
                tv_name = str(widget.cget("textvariable") or "").strip()
                if tv_name:
                    cur_v = str(widget.tk.globalgetvar(tv_name) or "")
                    canon_v = to_canonical_zh(cur_v)
                    new_v = tr_text(canon_v)
                    if new_v != cur_v:
                        widget.tk.globalsetvar(tv_name, new_v)
        except Exception:
            pass

    # 遞迴子元件
    try:
        for child in widget.winfo_children():
            apply_i18n_to_widget_tree(child)
    except Exception:
        pass
