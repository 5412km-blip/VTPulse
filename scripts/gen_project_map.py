#!/usr/bin/env python3
"""VTPulse 精簡專案地圖（PROJECT_MAP.md）自動掃描產生與同步檢查工具。

特點：
- 純 Python 標準庫實作，嚴格相容 Python 3.9.9+。
- 複用 scripts/pre_release_check.py 的排除規則與機密掃描邏輯（具等價內建備援）。
- 支援雙區標記（<!-- AUTO-MAP:START --> / <!-- AUTO-MAP:END -->），重跑時 100% 保留標記區外手動內容。
- 採確定性排序且不寫入浮動時間戳，避免無意義 Git diff。
- 寫檔前執行機密與本機絕對路徑自檢，拒絕 Symlink／Reparse Point，以同目錄暫存檔＋os.replace() 原子寫入純 UTF-8（無 BOM）LF 檔案。
"""

from __future__ import annotations

import argparse
import ast
import codecs
import fnmatch
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent

AUTO_MAP_START = "<!-- AUTO-MAP:START -->"
AUTO_MAP_END = "<!-- AUTO-MAP:END -->"
DEFAULT_OUTPUT_NAME = "PROJECT_MAP.md"
DEFAULT_MAX_LINES = 200
MAX_PUBLIC_ENTRIES = 3

# Windows FILE_ATTRIBUTE_REPARSE_POINT（涵蓋目錄 Symlink、NTFS Junction 與掛載點）
_WIN_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

# 地圖永遠排除的目錄前綴（小寫，除了 pre_release_check 規則外，整個 bin/ 與截圖資產目錄亦不展開）
_MAP_EXTRA_EXCLUDED_DIR_PREFIXES: Tuple[str, ...] = (
    "bin/",
)

# 內建備援排除清單（當 pre_release_check 無法匯入時提供等價大小寫不敏感防護）
_FALLBACK_FORBIDDEN_EXACT_PATHS: Set[str] = {
    "config.json",
    "custom_asr_models.json",
    "sheet_profiles.json",
    "sheet_batch_state.json",
    "streamer_memory.json",
    "speaker_voiceprints.json",
    "clips_drafts.json",
    "last_clips_draft.json",
    "cookies.txt",
    ".gemini_api_key",
    ".env",
    "VTPulse.exe",
    "code_artifact.md",
    "search_index.db",
    "search_index.db-wal",
    "search_index.db-shm",
    "search_index.db-journal",
    "test.py",
    "test_vod.live_chat.json",
    "虛擬機.txt",
    "browser_extension/bridge_config.json",
}

_FALLBACK_FORBIDDEN_DIR_PREFIXES: Tuple[str, ...] = (
    ".git/",
    ".venv/",
    "venv/",
    "__pycache__/",
    ".pytest_cache/",
    ".ruff_cache/",
    "build/",
    "dist/",
    "cache/",
    "downloads/",
    "clips/",
    "video_downloads/",
    "image_downloads/",
    "vocal_separated/",
    "models/",
    "chrome_profile/",
    "edge_profile/",
    "browser_profile/",
    "rust_core/target/",
    "bin/",
    "bin/whisper_gpu/",
    "bin/cohere_transcribe/",
    "bin/custom_asr/",
    "bin/audio_separator/",
    "bin/cuda_runtime/",
    "bin/streamlink/",
    "bin/diarization/",
)

_FALLBACK_FORBIDDEN_GLOBS: Tuple[str, ...] = (
    ".env.*",
    "*.corrupt",
    "*.corrupt.*",
    "search_index.db-journal",
    "*.bak",
    "*.bak.*",
    "*.tmp",
    "*.temp",
    "*.part",
    "*.ytdl",
    "*.log",
    "*.pyc",
    "*.pyo",
    "*.pyd",
    "*.so",
    "*.zip",
    "*.onnx",
    "*.safetensors",
    "*.gguf",
    "*.cookies.txt",
    "vtclip_ck_*.txt",
    "sheet_batch_state_*.json",
    "ggml-*.bin",
    "bin/*.exe",
    "bin/*.dll",
    "bin/*.so",
    "bin/*.dylib",
)

_FALLBACK_ALLOWED_EXCEPTIONS: Set[str] = {
    ".env.example",
    "browser_extension/bridge_config.example.json",
}

_FALLBACK_ALWAYS_EXCLUDED_DIR_NAMES = frozenset({"__pycache__", ".pytest_cache", ".ruff_cache"})

_FALLBACK_SECRET_PATTERNS: Tuple[Tuple[str, Any], ...] = (
    ("Google/Gemini API Key", re.compile(r"AIzaSy[0-9A-Za-z_-]{30,}")),
    ("OpenAI Project/Secret Key", re.compile(r"\bsk-(?:proj-[A-Za-z0-9_-]{20,}|[A-Za-z0-9]{20,})\b")),
    ("Anthropic API Key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b")),
    ("GitHub Personal Access Token", re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("HuggingFace Token", re.compile(r"\bhf_[A-Za-z0-9]{20,}\b")),
    ("PEM Private Key", re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")),
    ("Apps Script URL with secret", re.compile(r"script\.google\.com/macros/s/[^\s\"']+[?&]secret=[^&\s\"']+", re.IGNORECASE)),
)

# 絕對路徑自檢規則（嚴禁輸出任何本機絕對路徑）
_ABS_PATH_PATTERNS: Tuple[Tuple[str, Any], ...] = (
    ("Windows 磁碟機路徑", re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[/\\]")),
    ("UNC 網路路徑", re.compile(r"\\\\[A-Za-z0-9_.-]+\\")),
    ("POSIX 家目錄絕對路徑", re.compile(r"(?<![A-Za-z0-9_.-])/(?:Users|home|root)/[A-Za-z0-9_.-]+")),
)

# 四語主語系檔清單
_LOCALE_FILES: Tuple[Tuple[str, str], ...] = (
    ("zh-TW", "locales/zh-TW.json"),
    ("en", "locales/en.json"),
    ("ja", "locales/ja.json"),
    ("ko", "locales/ko.json"),
)

# 三平台啟動腳本
_LAUNCH_SCRIPTS: Tuple[str, ...] = (
    "00_Windows Launch Tool.bat",
    "00_macOS Launch Tool.command",
    "00_Linux Launch Tool.sh",
)

# 頂層目錄說明（僅收錄實際存在且未排除之受管目錄）
_TOP_DIR_DESCRIPTIONS: Dict[str, str] = {
    ".github": "GitHub Issue 範本與專案協作設定",
    "assets": "桌面圖示與介面音效資源",
    "browser_extension": "Chrome／Edge Manifest V3 橋接擴充套件",
    "docs": "專案靜態展示網頁與圖示資源",
    "locales": "四語主語系檔（zh-TW/en/ja/ko）與執行期片語庫",
    "rust_core": "PyO3 Rust 效能加速核心模組",
    "screenshots": "介面預覽截圖資源",
    "scripts": "專案地圖產生與開源發版自檢腳本",
    "tests": "離線回歸、GUI 煙霧、連動與瀏覽器插件測試套件",
}

# 模組分組順序與標題
_GROUP_ORDER: Tuple[Tuple[str, str], ...] = (
    ("core", "核心應用與介面框架"),
    ("media", "下載、側錄與媒體分析"),
    ("asr_audio", "字幕轉錄、音訊與語者處理"),
    ("ai_data", "AI 分析、試算表、搜尋與記憶"),
    ("planner_trim", "企劃排程、連動與試聽剪裁"),
    ("ui_views", "管理介面與彈窗元件"),
    ("bridge_env", "橋接、MCP、更新與環境"),
    ("native_scripts", "跨語言擴充、腳本、文件與測試"),
    ("other", "其他／新增模組"),
)

# 已知模組所屬分組
_MODULE_GROUP_MAP: Dict[str, str] = {
    # core
    "converter.py": "core",
    "models.py": "core",
    "i18n.py": "core",
    "version.py": "core",
    "ui_theme.py": "core",
    "windows_tray.py": "core",
    "progress_utils.py": "core",
    # media
    "bot.py": "media",
    "media_ops.py": "media",
    "public_extractors.py": "media",
    "duplicate_guard.py": "media",
    "song_detector.py": "media",
    "nle_export.py": "media",
    # asr_audio
    "whisper_engine.py": "asr_audio",
    "lyrics_aligner.py": "asr_audio",
    "custom_asr.py": "asr_audio",
    "custom_asr_dialog.py": "asr_audio",
    "vocal_separator.py": "asr_audio",
    "speaker_diarization.py": "asr_audio",
    # ai_data
    "llm_client.py": "ai_data",
    "sheet_sync.py": "ai_data",
    "keyword_search.py": "ai_data",
    "streamer_memory.py": "ai_data",
    # planner_trim
    "live_scheduler.py": "planner_trim",
    "relay_pipeline.py": "planner_trim",
    "collab_workflow.py": "planner_trim",
    "collab_ui.py": "planner_trim",
    "planner_widgets.py": "planner_trim",
    "trim_qt.py": "planner_trim",
    "ui_trim_tk.py": "planner_trim",
    "trim_shortcuts.py": "planner_trim",
    # ui_views
    "ui_dialogs.py": "ui_views",
    "ui_vod_library.py": "ui_views",
    "ui_media_folders.py": "ui_views",
    "ui_tags_groups.py": "ui_views",
    "ui_sheet_batch.py": "ui_views",
    "ui_event_planner.py": "ui_views",
    "ui_glossary.py": "ui_views",
    "ui_keyword_search.py": "ui_views",
    "ui_vocal_sep.py": "ui_views",
    "ui_voiceprints.py": "ui_views",
    # bridge_env
    "local_bridge.py": "bridge_env",
    "auth_cdp.py": "bridge_env",
    "vtpulse_mcp_server.py": "bridge_env",
    "mcp_client.py": "bridge_env",
    "env_check.py": "bridge_env",
    "app_updater.py": "bridge_env",
    # native_scripts
    "scripts/gen_project_map.py": "native_scripts",
    "scripts/pre_release_check.py": "native_scripts",
    "rust_core/src/lib.rs": "native_scripts",
}

# 內建精簡一句話職責對照表（優先於 docstring 首行）
MODULE_SUMMARIES: Dict[str, str] = {
    "converter.py": "主視窗 ClipperApp、五大分頁排版、平行側錄池與設定讀寫",
    "models.py": "精華片段、下載項目與排程資料模型定義",
    "i18n.py": "四語介面與日誌翻譯引擎（冪等快取與防疊字保護）",
    "version.py": "單一來源版號與唯讀 GitHub Releases 更新檢查",
    "ui_theme.py": "六套四字主題引擎、高 DPI 視窗置中與共用 UI 工具",
    "windows_tray.py": "Windows 系統匣背景常駐圖示與右鍵選單控制",
    "progress_utils.py": "共用進度行判定、百分比解析與 yt-dlp 日誌去洗版",
    "bot.py": "yt-dlp 下載核心、優雅停止權杖、側錄封裝與熱點預篩",
    "media_ops.py": "FFmpeg／FFprobe 媒體處理、同場歸庫、分軌與 PCM RMS",
    "public_extractors.py": "公開社群貼文圖片、GIF 與多媒體網址解析器",
    "duplicate_guard.py": "下載與切片重複媒體防護與比對檢查",
    "song_detector.py": "歌回聲學偵測、段落切分與雙截圖歌詞補救",
    "nle_export.py": "剪輯時間軸匯出（FCPXML／EDL／XML）",
    "whisper_engine.py": "多引擎 ASR 字幕轉錄、CUDA 隔離環境與翻譯管線",
    "lyrics_aligner.py": "歌詞強制對齊與字幕時間軸校準引擎",
    "custom_asr.py": "自訂隔離 ASR 引擎管理與外部命令執行",
    "custom_asr_dialog.py": "自訂 ASR 模型設定與連線測試對話框",
    "vocal_separator.py": "隔離環境人聲／背景音分離核心與 CPU 自動回退",
    "speaker_diarization.py": "隔離環境離線語者分離與 512 維聲紋向量擷取",
    "llm_client.py": "Gemini／OpenAI 相容／Ollama 客戶端與四語精華分析",
    "sheet_sync.py": "Google 試算表雙向同步、Apps Script 讀寫與狀態映射",
    "keyword_search.py": "SQLite FTS5 跨場字幕與標題關鍵字檢索引擎",
    "streamer_memory.py": "主播剪輯習慣與專名偏好持久化記憶模組",
    "live_scheduler.py": "預約直播待機室監控、接力企劃與防休眠排程引擎",
    "relay_pipeline.py": "下載完成自動接力轉錄與建索引背景狀態機",
    "collab_workflow.py": "連動多視角副機位區間下載與清單組裝流程",
    "collab_ui.py": "企劃視窗連動多視角分頁與時間差校準介面",
    "planner_widgets.py": "企劃與排程清單排序邏輯與共用視窗元件",
    "trim_qt.py": "PySide6 硬體加速剪裁試聽視窗與波形互動",
    "ui_trim_tk.py": "Tkinter 剪裁試聽備援視窗（無 PySide6 時啟用）",
    "trim_shortcuts.py": "試聽微調快捷鍵與直播區間標記對齊換算",
    "ui_dialogs.py": "系統設定、進階 MCP 一鍵連結與各式輔助彈窗",
    "ui_vod_library.py": "本機直播庫、關聯分段歸併與受管安全刪除介面",
    "ui_media_folders.py": "分頁 4／5 共用實體資料夾分類樹與安全搬移元件",
    "ui_tags_groups.py": "標籤防重複歸併與階層分類群組管理視窗",
    "ui_sheet_batch.py": "試算表批次排程、空降預覽與狀態操作介面",
    "ui_event_planner.py": "企劃與預約排程獨立管理視窗",
    "ui_glossary.py": "專名詞庫管理與匯入匯出視窗",
    "ui_keyword_search.py": "跨場關鍵字搜尋與預覽套用視窗",
    "ui_vocal_sep.py": "分頁 2 人聲／背景音分離與 OBS 多音軌抽取介面",
    "ui_voiceprints.py": "主播聲紋庫管理與樣本片段擷取視窗",
    "local_bridge.py": "僅綁 127.0.0.1 本機 HTTP 橋接與公網重導向守衛",
    "auth_cdp.py": "Chrome／Edge 專屬登入視窗與 CDP Cookie 安全擷取",
    "vtpulse_mcp_server.py": "獨立零依賴 MCP stdio JSON-RPC 2.0 伺服器",
    "mcp_client.py": "外部 MCP 伺服器連線測試與工具呼叫客戶端",
    "env_check.py": "環境健檢精靈、元件掃描與官方二進位安全安裝",
    "app_updater.py": "App 內一鍵自動更新核心、SHA-256 校驗與回滾",
    "scripts/gen_project_map.py": "專案地圖自動掃描產生器與同步比對工具",
    "scripts/pre_release_check.py": "開源釋出前防洩漏自檢、F821 檢查與乾淨 ZIP 打包",
    "rust_core/src/lib.rs": "PyO3 Rust 加速核心（熱點統計、波形計算與彈幕解析）",
}


def _load_pre_release_check() -> Optional[Any]:
    """安全延遲載入 scripts/pre_release_check.py（避免循環匯入，失敗回傳 None）。"""
    for mod_name in ("scripts.pre_release_check", "pre_release_check"):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "is_excluded_from_release"):
            return mod
    try:
        from scripts import pre_release_check as mod  # type: ignore[import-not-found]
        return mod
    except Exception:
        pass
    try:
        import pre_release_check as mod  # type: ignore[import-not-found]
        return mod
    except Exception:
        pass
    scripts_dir = str(Path(__file__).resolve().parent)
    added = False
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
        added = True
    try:
        import pre_release_check as mod  # type: ignore[import-not-found]
        return mod
    except Exception:
        return None
    finally:
        if added and scripts_dir in sys.path:
            try:
                sys.path.remove(scripts_dir)
            except ValueError:
                pass


def _is_symlink_or_reparse_point(path: Path) -> bool:
    """檢查路徑是否為 Symlink 或 Windows Reparse Point（含 NTFS Junction）。"""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    if attrs and (attrs & _WIN_FILE_ATTRIBUTE_REPARSE_POINT):
        return True
    return False


def _is_within_root(path: Path, resolved_root: Path) -> bool:
    """驗證路徑解析後是否嚴格落於 root.resolve() 範圍內。"""
    try:
        resolved = path.resolve(strict=False)
        resolved.relative_to(resolved_root)
        return True
    except (OSError, ValueError):
        return False


def _has_symlink_or_reparse_in_chain(path: Path, root: Path) -> bool:
    """檢查從 root 向下至 path 的每一層節點是否含 Symlink 或 Reparse Point。"""
    try:
        rel_parts = path.relative_to(root).parts
    except ValueError:
        return True
    cur = root
    for part in rel_parts:
        cur = cur / part
        if _is_symlink_or_reparse_point(cur):
            return True
    return False


def _fallback_is_excluded(rel_posix: str) -> bool:
    """內建大小寫不敏感排除規則備援（與 pre_release_check.py 對齊）。"""
    rel = str(rel_posix or "").replace("\\", "/").lstrip("/")
    rel_lower = rel.lower()
    allowed_lower = {p.lower() for p in _FALLBACK_ALLOWED_EXCEPTIONS}
    if rel_lower in allowed_lower:
        return False
    exact_lower = {p.lower() for p in _FALLBACK_FORBIDDEN_EXACT_PATHS}
    if rel_lower in exact_lower:
        return True
    for prefix in _FALLBACK_FORBIDDEN_DIR_PREFIXES:
        p_low = prefix.lower()
        if rel_lower == p_low.rstrip("/") or rel_lower.startswith(p_low):
            return True
    if any(part in _FALLBACK_ALWAYS_EXCLUDED_DIR_NAMES for part in rel_lower.split("/")):
        return True
    basename_lower = rel_lower.rsplit("/", 1)[-1]
    for pat in _FALLBACK_FORBIDDEN_GLOBS:
        pat_low = pat.lower()
        if fnmatch.fnmatchcase(rel_lower, pat_low) or fnmatch.fnmatchcase(basename_lower, pat_low):
            return True
    return False


def is_excluded_from_map(rel_posix: str) -> bool:
    """判斷相對 POSIX 路徑是否應排除於 PROJECT_MAP.md 之外。"""
    rel = str(rel_posix or "").replace("\\", "/").lstrip("/")
    rel_lower = rel.lower()
    if not rel_lower:
        return True
    # 地圖一律排除整個 bin/ 等隔離目錄
    for prefix in _MAP_EXTRA_EXCLUDED_DIR_PREFIXES:
        p_low = prefix.lower()
        if rel_lower == p_low.rstrip("/") or rel_lower.startswith(p_low):
            return True
    prc = _load_pre_release_check()
    if prc is not None and hasattr(prc, "is_excluded_from_release"):
        try:
            if prc.is_excluded_from_release(rel):
                return True
        except Exception:
            if _fallback_is_excluded(rel):
                return True
    else:
        if _fallback_is_excluded(rel):
            return True
    # 目錄前綴本身比對（例如 ".venv/"、"cache/"）
    dir_prefixes = (
        tuple(getattr(prc, "FORBIDDEN_DIR_PREFIXES", ()))
        if prc is not None
        else _FALLBACK_FORBIDDEN_DIR_PREFIXES
    )
    for prefix in dir_prefixes:
        p_low = str(prefix).lower()
        if rel_lower == p_low.rstrip("/") or rel_lower.startswith(p_low):
            return True
    return False


def _scan_text_for_secrets_inline(text: str) -> List[str]:
    """純記憶體掃描文字是否含疑似機密（優先複用 pre_release_check.SECRET_PATTERNS）。"""
    prc = _load_pre_release_check()
    patterns = getattr(prc, "SECRET_PATTERNS", None) if prc is not None else None
    if not patterns:
        patterns = _FALLBACK_SECRET_PATTERNS
    hits: List[str] = []
    for label, pat in patterns:
        if pat.search(text):
            hits.append(f"[疑似機密:{label}]")
    return hits


def _scan_file_for_secrets(fpath: Path) -> List[str]:
    """對即將落盤的檔案執行機密掃描（優先複用 pre_release_check.scan_text_for_secrets）。"""
    prc = _load_pre_release_check()
    if prc is not None and hasattr(prc, "scan_text_for_secrets"):
        try:
            return list(prc.scan_text_for_secrets([fpath], root=fpath.parent))
        except Exception:
            pass
    try:
        content = fpath.read_text(encoding="utf-8")
    except OSError as exc:
        return [f"[讀取失敗] {exc}"]
    return _scan_text_for_secrets_inline(content)


def _scan_text_for_absolute_paths(text: str, root: Path) -> List[str]:
    """檢查輸出內容是否不慎洩漏本機絕對路徑。"""
    hits: List[str] = []
    for label, pat in _ABS_PATH_PATTERNS:
        m = pat.search(text)
        if m:
            hits.append(f"[{label}] {m.group(0)}")
    try:
        resolved = str(root.resolve())
    except OSError:
        resolved = str(root)
    for variant in {resolved, resolved.replace("\\", "/"), resolved.replace("/", "\\")}:
        if len(variant) >= 4 and variant.lower() in text.lower():
            hits.append("[本機根目錄路徑]")
            break
    return hits


def _sanitize_cell(text: str, max_len: int = 56) -> str:
    """清理 Markdown 表格欄位文字，移除換行與管線符號並限制長度。"""
    clean = str(text or "").replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    clean = clean.replace("|", "／")
    clean = re.sub(r"\s{2,}", " ", clean).strip()
    if max_len > 0 and len(clean) > max_len:
        clean = clean[: max_len - 1].rstrip() + "…"
    return clean


def _read_app_version(root: Path) -> str:
    """以靜態 AST 解析 version.py 的 APP_VERSION（不執行匯入）。"""
    ver_path = root / "version.py"
    if not ver_path.is_file() or _is_symlink_or_reparse_point(ver_path):
        return "unknown"
    try:
        src = ver_path.read_text(encoding="utf-8-sig")
        tree = ast.parse(src, filename="version.py")
    except (OSError, SyntaxError, UnicodeError):
        return "unknown"
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == "APP_VERSION":
                    if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                        return node.value.value.strip() or "unknown"
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == "APP_VERSION":
                if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                    return node.value.value.strip() or "unknown"
    return "unknown"


def _read_locale_key_counts(root: Path) -> List[Tuple[str, int]]:
    """讀取 locales/*.json 四語鍵數。"""
    resolved_root = root.resolve()
    counts: List[Tuple[str, int]] = []
    for code, rel in _LOCALE_FILES:
        fpath = root.joinpath(*rel.split("/"))
        if (
            not fpath.is_file()
            or _has_symlink_or_reparse_in_chain(fpath, root)
            or not _is_within_root(fpath, resolved_root)
        ):
            continue
        try:
            data = json.loads(fpath.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if isinstance(data, dict):
            counts.append((code, len(data)))
    return counts


def _extract_docstring_first_line(tree: ast.Module, filename: str) -> str:
    """從模組 AST 抽取 docstring 首行並去除重複檔名前綴。"""
    doc = ast.get_docstring(tree)
    if not doc:
        return ""
    first_line = ""
    for raw_line in doc.splitlines():
        stripped = raw_line.strip()
        if stripped:
            first_line = stripped
            break
    if not first_line:
        return ""
    # 去除開頭的 "foo.py - " 或 "foo.py:" 前綴
    stem = Path(filename).name
    prefix_pat = re.compile(rf"^{re.escape(stem)}\s*[-:：—–]\s*", re.IGNORECASE)
    first_line = prefix_pat.sub("", first_line).strip()
    return _sanitize_cell(first_line, max_len=48)


def _analyze_python_file(fpath: Path, rel_posix: str) -> Tuple[int, List[str], str]:
    """以 AST 靜態解析單支 Python 檔：回傳 (行數, 公開入口清單, 一句話職責)。"""
    try:
        raw = fpath.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return 0, [], MODULE_SUMMARIES.get(rel_posix, "Python 模組")
    lines = len(raw.splitlines())
    entries: List[str] = []
    doc_line = ""
    try:
        tree = ast.parse(raw, filename=rel_posix)
        doc_line = _extract_docstring_first_line(tree, rel_posix)
        classes: List[str] = []
        funcs: List[str] = []
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
                classes.append(node.name)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("_"):
                funcs.append(f"{node.name}()")
        # 優先呈現公開類別，其次公開函式，合計最多 MAX_PUBLIC_ENTRIES 個
        entries = (classes + funcs)[:MAX_PUBLIC_ENTRIES]
    except SyntaxError:
        doc_line = "語法解析失敗"

    summary = MODULE_SUMMARIES.get(rel_posix)
    if not summary:
        if doc_line:
            summary = doc_line
        elif entries:
            summary = f"提供 {', '.join(entries[:2])} 等介面"
        else:
            summary = "Python 模組"
    return lines, entries, _sanitize_cell(summary, max_len=52)


def _analyze_rust_lib(fpath: Path, rel_posix: str) -> Tuple[int, List[str], str]:
    """輕量靜態解析 rust_core/src/lib.rs：行數、#[pyfunction]/pub fn 入口與職責。"""
    try:
        raw = fpath.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return 0, [], MODULE_SUMMARIES.get(rel_posix, "Rust 核心模組")
    lines = len(raw.splitlines())
    pyfuncs = re.findall(r"#\[pyfunction[^\]]*\]\s*(?:pub\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)", raw)
    if not pyfuncs:
        pyfuncs = re.findall(r"\bpub\s+fn\s+([A-Za-z_][A-Za-z0-9_]*)", raw)
    seen: Set[str] = set()
    entries: List[str] = []
    for name in pyfuncs:
        if name not in seen and not name.startswith("_"):
            seen.add(name)
            entries.append(f"{name}()")
        if len(entries) >= MAX_PUBLIC_ENTRIES:
            break
    summary = MODULE_SUMMARIES.get(rel_posix, "Rust PyO3 加速模組")
    return lines, entries, _sanitize_cell(summary, max_len=52)


def _classify_python_module(rel_posix: str) -> str:
    """將正式 .py 模組歸類至對應分組鍵值。"""
    if rel_posix in _MODULE_GROUP_MAP:
        return _MODULE_GROUP_MAP[rel_posix]
    if rel_posix.startswith("scripts/"):
        return "native_scripts"
    basename = rel_posix.rsplit("/", 1)[-1].lower()
    if basename.startswith("ui_") or basename.endswith("_dialog.py") or basename.endswith("_ui.py"):
        return "ui_views"
    return "other"


def _collect_project_entries(root: Path) -> Dict[str, Any]:
    """掃描專案受管檔案，回傳確定性排序的結構化掃描資料（不觸碰排除項目）。"""
    resolved_root = root.resolve()
    top_dirs: List[str] = []
    top_key_files: List[str] = []
    py_modules: List[Tuple[str, Path]] = []
    test_files: List[Tuple[str, Path]] = []
    ext_js_files: List[Tuple[str, Path]] = []
    docs_files: List[str] = []
    launch_scripts: List[str] = []
    rust_lib_path: Optional[Path] = None

    # 1. 掃描頂層項目（確定性排序）
    try:
        top_children = sorted(root.iterdir(), key=lambda p: (p.name.lower(), p.name))
    except OSError:
        top_children = []

    key_top_filenames = {
        "ai_context.md",
        "changelog.md",
        "license",
        "program_guide.md",
        "project_map.md",
        "readme.md",
        "requirements.txt",
        "requirements-whisper.txt",
        "third_party_licenses.md",
    }

    for child in top_children:
        if _is_symlink_or_reparse_point(child) or not _is_within_root(child, resolved_root):
            continue
        name = child.name
        if child.is_dir():
            if is_excluded_from_map(f"{name}/"):
                continue
            top_dirs.append(name)
        elif child.is_file():
            if is_excluded_from_map(name):
                continue
            if name in _LAUNCH_SCRIPTS:
                launch_scripts.append(name)
            elif name.lower() in key_top_filenames:
                top_key_files.append(name)

    # 2. 遞迴走訪受管目錄收集正式 .py、tests/、browser_extension/*.js、docs/、rust_core/src/lib.rs
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        cur_dir = Path(dirpath)
        rel_dir = "" if cur_dir == root else cur_dir.relative_to(root).as_posix() + "/"

        kept_dirs: List[str] = []
        for d in sorted(dirnames, key=lambda x: (x.lower(), x)):
            cand = f"{rel_dir}{d}/"
            dir_path = cur_dir / d
            if is_excluded_from_map(cand):
                continue
            if _is_symlink_or_reparse_point(dir_path) or not _is_within_root(dir_path, resolved_root):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames, key=lambda x: (x.lower(), x)):
            fpath = cur_dir / fname
            rel_posix = fpath.relative_to(root).as_posix()
            if is_excluded_from_map(rel_posix):
                continue
            if _is_symlink_or_reparse_point(fpath) or not _is_within_root(fpath, resolved_root):
                continue
            rel_low = rel_posix.lower()
            if rel_low.startswith("tests/"):
                if fname.lower().endswith((".py", ".js")):
                    test_files.append((rel_posix, fpath))
                continue
            if rel_low == "rust_core/src/lib.rs":
                rust_lib_path = fpath
                continue
            if rel_low.startswith("browser_extension/") and "/" not in rel_posix[len("browser_extension/"):]:
                if fname.lower().endswith(".js"):
                    ext_js_files.append((rel_posix, fpath))
                continue
            if rel_low.startswith("docs/"):
                docs_files.append(rel_posix)
                continue
            if fname.lower().endswith(".py"):
                py_modules.append((rel_posix, fpath))

    py_modules.sort(key=lambda item: (item[0].lower(), item[0]))
    test_files.sort(key=lambda item: (item[0].lower(), item[0]))
    ext_js_files.sort(key=lambda item: (item[0].lower(), item[0]))
    docs_files.sort(key=lambda s: (s.lower(), s))
    launch_scripts.sort(key=lambda s: (s.lower(), s))

    return {
        "top_dirs": top_dirs,
        "top_key_files": top_key_files,
        "py_modules": py_modules,
        "test_files": test_files,
        "ext_js_files": ext_js_files,
        "docs_files": docs_files,
        "launch_scripts": launch_scripts,
        "rust_lib_path": rust_lib_path,
    }


def _count_file_lines(fpath: Path) -> int:
    try:
        return len(fpath.read_text(encoding="utf-8-sig").splitlines())
    except (OSError, UnicodeError):
        return 0


def _build_module_rows(
    scan: Dict[str, Any],
) -> Tuple[Dict[str, List[Tuple[str, str, str, str]]], int, int]:
    """組裝分組模組資料列，回傳 (grouped_rows, 正式 .py 模組數, 正式 .py 總行數)。"""
    grouped: Dict[str, List[Tuple[str, str, str, str]]] = {k: [] for k, _ in _GROUP_ORDER}
    total_py_lines = 0

    for rel_posix, fpath in scan["py_modules"]:
        lines, entries, summary = _analyze_python_file(fpath, rel_posix)
        total_py_lines += lines
        entry_str = ", ".join(entries) if entries else "—"
        grp = _classify_python_module(rel_posix)
        grouped.setdefault(grp, []).append((f"`{rel_posix}`", str(lines), f"`{entry_str}`" if entries else "—", summary))

    # rust_core/src/lib.rs
    rust_lib: Optional[Path] = scan["rust_lib_path"]
    if rust_lib is not None:
        r_lines, r_entries, r_summary = _analyze_rust_lib(rust_lib, "rust_core/src/lib.rs")
        r_entry_str = f"`{', '.join(r_entries)}`" if r_entries else "—"
        grouped["native_scripts"].append(("`rust_core/src/lib.rs`", str(r_lines), r_entry_str, r_summary))

    # browser_extension/*.js
    ext_js: List[Tuple[str, Path]] = scan["ext_js_files"]
    if ext_js:
        js_lines = sum(_count_file_lines(p) for _, p in ext_js)
        js_names = ", ".join(Path(rel).name for rel, _ in ext_js[:4])
        if len(ext_js) > 4:
            js_names += f" 等 {len(ext_js)} 檔"
        grouped["native_scripts"].append((
            "`browser_extension/*.js`",
            str(js_lines),
            f"`{js_names}`",
            f"Chrome／Edge MV3 插件腳本（共 {len(ext_js)} 檔）",
        ))

    # docs/
    docs_files: List[str] = scan["docs_files"]
    if docs_files:
        doc_names = ", ".join(Path(rel).name for rel in docs_files[:3])
        grouped["native_scripts"].append((
            "`docs/`",
            f"{len(docs_files)} 檔",
            f"`{doc_names}`",
            "專案靜態展示頁與圖示資源",
        ))

    # 三平台啟動腳本
    launch_scripts: List[str] = scan["launch_scripts"]
    if launch_scripts:
        platforms: List[str] = []
        for s in launch_scripts:
            low = s.lower()
            if "windows" in low:
                platforms.append("Win `.bat`")
            elif "macos" in low:
                platforms.append("macOS `.command`")
            elif "linux" in low:
                platforms.append("Linux `.sh`")
            else:
                platforms.append(s)
        grouped["native_scripts"].append((
            "`00_* Launch Tool.*`",
            f"{len(launch_scripts)} 檔",
            " / ".join(platforms),
            "三平台環境引導與單鍵啟動腳本",
        ))

    # tests/ 彙整列
    test_files: List[Tuple[str, Path]] = scan["test_files"]
    if test_files:
        t_lines = sum(_count_file_lines(p) for _, p in test_files)
        py_cnt = sum(1 for rel, _ in test_files if rel.lower().endswith(".py"))
        js_cnt = sum(1 for rel, _ in test_files if rel.lower().endswith(".js"))
        parts: List[str] = []
        if py_cnt:
            parts.append(f"{py_cnt} `.py`")
        if js_cnt:
            parts.append(f"{js_cnt} `.js`")
        grouped["native_scripts"].append((
            "`tests/`（彙整）",
            str(t_lines),
            " + ".join(parts) if parts else f"{len(test_files)} 檔",
            "離線回歸、GUI 煙霧、連動、直播庫與瀏覽器插件測試",
        ))

    # 各組內部確定性排序
    for grp_key in grouped:
        grouped[grp_key].sort(key=lambda row: (row[0].lower(), row[0]))

    return grouped, len(scan["py_modules"]), total_py_lines


def render_auto_map(root: Path, *, compact_level: int = 0) -> Tuple[str, int]:
    """產生 <!-- AUTO-MAP:START --> 與 <!-- AUTO-MAP:END --> 之間的自動內容，回傳 (Markdown, 掃描模組數)。"""
    scan = _collect_project_entries(root)
    version_str = _read_app_version(root)
    locale_counts = _read_locale_key_counts(root)
    grouped, py_count, py_total_lines = _build_module_rows(scan)

    out: List[str] = []

    # 1. 專案速覽
    out.append("## 專案速覽")
    if locale_counts:
        loc_text = "／".join(f"{code}: `{cnt}`" for code, cnt in locale_counts)
    else:
        loc_text = "無"
    test_count = len(scan["test_files"])
    out.append(f"- **版本與環境**：`v{version_str}`｜Python 3.9.9–3.13（標準庫優先）｜正式 Python 模組 `{py_count}` 支（共 `{py_total_lines:,}` 行）｜測試檔 `{test_count}` 支")
    out.append(f"- **四語語系鍵數（`locales/*.json`）**：{loc_text}")

    # 2. 頂層目錄樹
    if compact_level == 0:
        out.append("")
        out.append("## 頂層目錄樹")
        out.append("```text")
        out.append("./")
        top_dirs: List[str] = scan["top_dirs"]
        for d in top_dirs:
            desc = _TOP_DIR_DESCRIPTIONS.get(d.lower(), "專案目錄")
            out.append(f"├── {d}/  # {desc}")
        if scan["launch_scripts"]:
            out.append(f"├── 00_* Launch Tool.*  # 三平台啟動腳本（{len(scan['launch_scripts'])} 檔）")
        top_py_count = sum(1 for rel, _ in scan["py_modules"] if "/" not in rel)
        out.append(f"└── *.py ({top_py_count} 支頂層模組) + README / AI_CONTEXT / LICENSE / requirements*.txt")
        out.append("```")
    elif compact_level == 1:
        dirs_inline = ", ".join(f"`{d}/`" for d in scan["top_dirs"])
        out.append(f"- **受管頂層目錄**：{dirs_inline}")

    # 3. 分組模組職責表
    out.append("")
    out.append("## 分組模組職責表")
    if compact_level == 0:
        for grp_key, grp_title in _GROUP_ORDER:
            rows = grouped.get(grp_key) or []
            if not rows:
                continue
            out.append("")
            out.append(f"### {grp_title}")
            out.append("| 路徑 | 行數 | 主要公開入口 | 職責 |")
            out.append("| --- | ---: | --- | --- |")
            for path_col, lines_col, entry_col, desc_col in rows:
                out.append(f"| {path_col} | {lines_col} | {entry_col} | {desc_col} |")
    elif compact_level == 1:
        out.append("| 分組 | 路徑 | 行數 | 主要公開入口 | 職責 |")
        out.append("| --- | --- | ---: | --- | --- |")
        for grp_key, grp_title in _GROUP_ORDER:
            rows = grouped.get(grp_key) or []
            for path_col, lines_col, entry_col, desc_col in rows:
                out.append(f"| {grp_title} | {path_col} | {lines_col} | {entry_col} | {desc_col} |")
    else:
        out.append("| 分組 | 涵蓋模組數 | 模組清單 |")
        out.append("| --- | ---: | --- |")
        for grp_key, grp_title in _GROUP_ORDER:
            rows = grouped.get(grp_key) or []
            if not rows:
                continue
            mods = ", ".join(r[0] for r in rows)
            out.append(f"| {grp_title} | {len(rows)} | {mods} |")

    return "\n".join(out), py_count


def _default_template(auto_body: str) -> str:
    """當 PROJECT_MAP.md 尚未建立時使用的預設範本（含雙區標記與固定維護區塊）。"""
    return (
        "# VTPulse 專案地圖（PROJECT_MAP）\n"
        "\n"
        "> 本檔標記區內由 `scripts/gen_project_map.py` 自動維護，標記區外可自由補充固定架構說明。\n"
        "\n"
        f"{AUTO_MAP_START}\n"
        f"{auto_body}\n"
        f"{AUTO_MAP_END}\n"
        "\n"
        "## 核心資料流\n"
        "- **精華剪輯主流程**：網址／本機影片（`converter.py` + `bot.py`）→ Step 1 熱點與聲學預篩（`rust_core/src/lib.rs` / `song_detector.py`）→ Step 2 AI 分析（`llm_client.py`）→ 試聽微調（`trim_qt.py` / `ui_trim_tk.py`）→ 切片輸出與 NLE 匯出（`media_ops.py` / `nle_export.py`）。\n"
        "- **直播排程與接力管線**：待機室監控（`live_scheduler.py`）→ 平行側錄池與安全轉正（`bot.py`）→ 接力轉錄／建索引（`relay_pipeline.py` → `whisper_engine.py` → `keyword_search.py`）→ 歸併至直播庫（`ui_vod_library.py`）。\n"
        "- **人聲分離與語者處理**：OBS 多音軌／影片 → 隔離環境人聲分離（`vocal_separator.py`）或離線語者分離與聲紋比對（`speaker_diarization.py` / `ui_voiceprints.py`）。\n"
        "- **外部橋接與自動化**：Chrome／Edge 插件（`browser_extension/`）或外部 AI 用戶端（`vtpulse_mcp_server.py`）→ 僅綁 `127.0.0.1` 本機 HTTP 橋接（`local_bridge.py`）→ 主執行緒 `after(0, ...)` 安全更新 UI。\n"
        "\n"
        "## 敏感檔與安全邊界\n"
        "- **敏感與本機狀態隔離**：所有個人設定、API 金鑰、Cookie、橋接配對憑證、試算表批次狀態、主播聲紋／記憶、資料庫快取、虛擬環境、隔離二進位目錄與影音素材均不納入地圖與版控（完整排除清單以 `.gitignore` 與 `scripts/pre_release_check.py` 為單一來源）。\n"
        "- **僅本機隱私與網路邊界**：啟用「🔒 僅本機模式」（`VTCLIP_LOCAL_ONLY_PRIVACY=1`）時攔截外部 AI、試算表與線上更新；對外請求須經公網 IP／DNS 驗證與安全重導向守衛，本機橋接嚴格驗證 `Host` 與 `X-Clipper-Token`。\n"
        "- **側錄與刪除安全**：一般下載絕不覆寫既有側錄檔；永久刪除僅限受管直屬子資料夾；檔案掃描與寫入一律拒絕 Symlink 與 Windows Reparse Point。\n"
        "\n"
        "## 開發與發版驗證速查\n"
        "- **更新專案地圖**：`.\\.venv\\Scripts\\python.exe scripts\\gen_project_map.py`（乾跑比對加 `--check`）\n"
        "- **L2 回歸與發版自檢**：依序執行 `tests\\test_regression.py` → `scripts\\pre_release_check.py`（勿並行）\n"
        "- **L3 完整總檢**：全專案 `py_compile` → `tests\\test_regression.py` → `tests\\test_gui_smoke.py` → `scripts\\pre_release_check.py` → `git diff --check`\n"
        "- **規範詳情**：硬性相容約束（Python 3.9.9 下限、四語對齊、`CREATE_NO_WINDOW` 等）請見 [AI_CONTEXT.md](AI_CONTEXT.md)。\n"
    )


def _replace_auto_section(existing_text: str, auto_body: str) -> Optional[str]:
    """若既有內容含成對且唯一的 AUTO-MAP 標記，僅替換標記區並 100% 保留區外文字。"""
    normalized = existing_text.replace("\r\n", "\n").replace("\r", "\n")
    start_count = normalized.count(AUTO_MAP_START)
    end_count = normalized.count(AUTO_MAP_END)
    if start_count != 1 or end_count != 1:
        return None
    start_idx = normalized.index(AUTO_MAP_START)
    end_idx = normalized.index(AUTO_MAP_END)
    if end_idx < start_idx:
        return None
    prefix = normalized[:start_idx]
    suffix = normalized[end_idx + len(AUTO_MAP_END):]
    merged = f"{prefix}{AUTO_MAP_START}\n{auto_body}\n{AUTO_MAP_END}{suffix}"
    if not merged.endswith("\n"):
        merged += "\n"
    return merged


def build_project_map_content(
    root: Path,
    existing_text: Optional[str] = None,
    *,
    max_lines: int = DEFAULT_MAX_LINES,
) -> Tuple[str, int]:
    """組裝完整 PROJECT_MAP.md 內容（純記憶體），回傳 (Markdown 文字, 掃描模組數)。"""
    last_text = ""
    last_mod_count = 0
    for compact_level in (0, 1, 2):
        auto_body, mod_count = render_auto_map(root, compact_level=compact_level)
        if existing_text is not None:
            merged = _replace_auto_section(existing_text, auto_body)
            candidate = merged if merged is not None else _default_template(auto_body)
        else:
            candidate = _default_template(auto_body)
        candidate = candidate.replace("\r\n", "\n").replace("\r", "\n")
        if not candidate.endswith("\n"):
            candidate += "\n"
        last_text = candidate
        last_mod_count = mod_count
        if max_lines <= 0 or len(candidate.splitlines()) <= max_lines:
            return candidate, mod_count

    raise ValueError(
        f"產出的專案地圖行數為 {len(last_text.splitlines())} 行，超過上限 {max_lines} 行"
    )


def _resolve_output_path(root: Path, output_path: Optional[Path]) -> Path:
    if output_path is None:
        return root / DEFAULT_OUTPUT_NAME
    if output_path.is_absolute():
        return output_path
    return root / output_path


def check_project_map_sync(
    root: Path,
    output_path: Optional[Path] = None,
    *,
    max_lines: int = DEFAULT_MAX_LINES,
) -> Tuple[bool, str]:
    """純記憶體唯讀比對 PROJECT_MAP.md 是否與專案現況同步（絕不寫入磁碟）。"""
    target = _resolve_output_path(root, output_path)
    if not os.path.lexists(str(target)):
        return False, f"{target.name} 尚未建立"
    if _is_symlink_or_reparse_point(target):
        return False, f"{target.name} 為不安全的 Symlink 或 Reparse Point"
    if not target.is_file():
        return False, f"{target.name} 不是一般檔案"

    try:
        raw_bytes = target.read_bytes()
    except OSError as exc:
        return False, f"無法讀取 {target.name}：{exc}"

    if raw_bytes.startswith(codecs.BOM_UTF8):
        return False, f"{target.name} 含 UTF-8 BOM，需重新產生純 UTF-8（無 BOM）格式"
    if b"\r" in raw_bytes:
        return False, f"{target.name} 含 CRLF／CR 換行，需重新產生純 LF 格式"

    try:
        existing_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        return False, f"{target.name} 非有效 UTF-8 編碼：{exc}"

    if (
        existing_text.count(AUTO_MAP_START) != 1
        or existing_text.count(AUTO_MAP_END) != 1
        or existing_text.index(AUTO_MAP_END) < existing_text.index(AUTO_MAP_START)
    ):
        return False, f"{target.name} 缺少成對且唯一的 AUTO-MAP 標記"

    try:
        expected_text, mod_count = build_project_map_content(
            root,
            existing_text=existing_text,
            max_lines=max_lines,
        )
    except ValueError as exc:
        return False, str(exc)

    line_count = len(existing_text.splitlines())
    if max_lines > 0 and line_count > max_lines:
        return False, f"{target.name} 行數為 {line_count} 行，超過上限 {max_lines} 行"

    if raw_bytes != expected_text.encode("utf-8"):
        return False, f"{target.name} 與專案現況不一致（已過期）"

    return True, f"{target.name} 已同步（{line_count} 行，掃描 {mod_count} 支正式 Python 模組）"


def write_project_map(
    root: Path,
    output_path: Optional[Path] = None,
    *,
    max_lines: int = DEFAULT_MAX_LINES,
) -> Tuple[Path, int, int]:
    """安全原子產生／更新 PROJECT_MAP.md，回傳 (目標路徑, 總行數, 掃描模組數)。"""
    target = _resolve_output_path(root, output_path)
    if os.path.lexists(str(target)) and _is_symlink_or_reparse_point(target):
        raise ValueError(f"拒絕寫入 Symlink 或 Reparse Point 目標：{target.name}")

    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    if _is_symlink_or_reparse_point(parent):
        raise ValueError(f"拒絕寫入 Symlink 或 Reparse Point 父目錄：{parent.name}")

    existing_text: Optional[str] = None
    if os.path.lexists(str(target)):
        if not target.is_file():
            raise ValueError(f"目標路徑不是一般檔案：{target.name}")
        existing_text = target.read_text(encoding="utf-8-sig")

    content, mod_count = build_project_map_content(
        root,
        existing_text=existing_text,
        max_lines=max_lines,
    )

    # 寫檔前純記憶體自檢（絕對路徑與機密模式）
    abs_hits = _scan_text_for_absolute_paths(content, root)
    if abs_hits:
        raise ValueError(f"產出內容含疑似本機絕對路徑，已拒絕寫入：{'; '.join(abs_hits)}")
    inline_secret_hits = _scan_text_for_secrets_inline(content)
    if inline_secret_hits:
        raise ValueError(f"產出內容含疑似機密字串，已拒絕寫入：{'; '.join(inline_secret_hits)}")

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with tmp_path.open("wb") as fh:
            fh.write(content.encode("utf-8"))

        # 對暫存檔再執行一次 pre_release_check 機密掃描自檢
        file_secret_hits = _scan_file_for_secrets(tmp_path)
        if file_secret_hits:
            raise ValueError(f"機密掃描自檢未通過，已拒絕寫入：{'; '.join(file_secret_hits)}")

        if os.path.lexists(str(target)) and _is_symlink_or_reparse_point(target):
            raise ValueError(f"拒絕覆寫 Symlink 或 Reparse Point 目標：{target.name}")

        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise

    return target, len(content.splitlines()), mod_count


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="VTPulse 精簡專案地圖（PROJECT_MAP.md）自動掃描產生與同步檢查工具"
    )
    parser.add_argument(
        "--output",
        type=str,
        default=DEFAULT_OUTPUT_NAME,
        help="輸出檔案路徑（預設為專案根目錄下 PROJECT_MAP.md）",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="僅乾跑比對是否同步，不寫入檔案；不一致回傳退出碼 1",
    )
    parser.add_argument(
        "--max-lines",
        type=int,
        default=DEFAULT_MAX_LINES,
        help=f"輸出行數上限（預設 {DEFAULT_MAX_LINES}）",
    )
    parser.add_argument(
        "--root",
        type=str,
        default=str(PROJECT_ROOT),
        help="指定掃描的專案根目錄（供隔離測試使用）",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    root = Path(args.root).resolve()
    out_path = Path(args.output)

    if args.check:
        synced, msg = check_project_map_sync(root, out_path, max_lines=args.max_lines)
        if synced:
            print(f"[PASS] {msg}")
            return 0
        print(f"[OUTDATED] {msg}")
        return 1

    try:
        written_path, line_count, mod_count = write_project_map(
            root,
            out_path,
            max_lines=args.max_lines,
        )
    except Exception as exc:
        print(f"[FAIL] 產生專案地圖失敗：{exc}", file=sys.stderr)
        return 1

    print(f"[OK] 已更新 {written_path.name}（共 {line_count} 行，掃描 {mod_count} 支正式 Python 模組）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
