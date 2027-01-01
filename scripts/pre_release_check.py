#!/usr/bin/env python3
"""VTPulse 開源釋出前自檢與乾淨打包工具（唯讀檢查，絕不更動本機個人設定檔）。

使用方式：
  1. 僅執行開源釋出前合規與敏感資料自檢：
     python scripts/pre_release_check.py
  2. 驗證通過後輸出乾淨的開源原始碼 ZIP（嚴格排除個人設定、金鑰、快取與大型二進位）：
     python scripts/pre_release_check.py --export-zip release_vtpulse_src.zip
"""

from __future__ import annotations

import argparse
import ast
import builtins
import codecs
import fnmatch
import json
import os
import re
import shutil
import stat
import subprocess
import symtable
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Windows FILE_ATTRIBUTE_REPARSE_POINT（涵蓋目錄 Symlink、NTFS Junction 與掛載點）
_WIN_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

# 掃描非白名單文字檔的大小上限（2 MB）與已知文字檔上限（10 MB）
MAX_GENERIC_SECRET_SCAN_BYTES = 2 * 1024 * 1024
MAX_KNOWN_TEXT_SCAN_BYTES = 10 * 1024 * 1024

# Ruff 分批執行的單批上限（避免 Windows 命令列長度超限）
_RUFF_BATCH_MAX_FILES = 40
_RUFF_BATCH_MAX_CMD_CHARS = 12000
_RUFF_TIMEOUT_SEC = 60

# 嚴禁納入開源釋出包或 Git 提交的敏感／本機檔案與目錄
FORBIDDEN_EXACT_PATHS = {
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

FORBIDDEN_DIR_PREFIXES = (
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
    "bin/whisper_gpu/",
    "bin/cohere_transcribe/",
    "bin/custom_asr/",
    "bin/audio_separator/",
    "bin/cuda_runtime/",
    "bin/streamlink/",
    "bin/diarization/",
)

FORBIDDEN_GLOBS = (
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

# 允許保留於釋出包的例外白名單
ALLOWED_EXCEPTIONS = {
    ".env.example",
    "browser_extension/bridge_config.example.json",
    "bin/README.md",
    "bin/cohere_transcribe/README.md",
}

# 任何深層位置皆排除的快取目錄名（小寫比對）
_ALWAYS_EXCLUDED_DIR_NAMES = frozenset({"__pycache__", ".pytest_cache", ".ruff_cache"})

# 必須存在的開源合規核心檔案
REQUIRED_RELEASE_FILES = (
    "LICENSE",
    "README.md",
    "THIRD_PARTY_LICENSES.md",
    ".gitignore",
    "requirements.txt",
    "browser_extension/manifest.json",
    "browser_extension/bridge_config.example.json",
    "browser_extension/_locales/zh_TW/messages.json",
    "browser_extension/_locales/en/messages.json",
    "browser_extension/_locales/ja/messages.json",
    "browser_extension/_locales/ko/messages.json",
)

# 已知文字檔副檔名（非此集合的小型非二進位檔亦會於機密掃描中檢查）
TEXT_EXTENSIONS = {
    ".py",
    ".js",
    ".json",
    ".md",
    ".txt",
    ".bat",
    ".sh",
    ".command",
    ".html",
    ".css",
    ".toml",
    ".rs",
    ".yml",
    ".yaml",
    ".ini",
    ".cfg",
    ".env",
    ".example",
}

# bridge_config.example.json 允許的安全 token 佔位符（大小寫不敏感）
_SAFE_BRIDGE_TOKEN_PLACEHOLDERS = frozenset({
    "",
    "replace_with_local_bridge_token",
    "your_local_bridge_token",
    "your_token_here",
    "change_me",
    "placeholder",
    "<token>",
})

# Python 執行期自動注入的模組魔術全域變數
_MAGIC_MODULE_GLOBALS = frozenset({
    "__file__",
    "__cached__",
    "__annotations__",
    "__builtins__",
    "__path__",
    "__name__",
    "__doc__",
    "__package__",
    "__loader__",
    "__spec__",
})

SECRET_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("Google/Gemini API Key", re.compile(r"AIzaSy[0-9A-Za-z_-]{30,}")),
    ("OpenAI Project/Secret Key", re.compile(r"\bsk-(?:proj-[A-Za-z0-9_-]{20,}|[A-Za-z0-9]{20,})\b")),
    ("Anthropic API Key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b")),
    ("GitHub Personal Access Token", re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("HuggingFace Token", re.compile(r"\bhf_[A-Za-z0-9]{20,}\b")),
    ("PEM Private Key", re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")),
    ("Apps Script URL with secret", re.compile(r"script\.google\.com/macros/s/[^\s\"']+[?&]secret=[^&\s\"']+", re.IGNORECASE)),
)


def _no_win_kwargs() -> Dict[str, object]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _norm_rel(path: Path, root: Path = PROJECT_ROOT) -> str:
    return path.relative_to(root).as_posix()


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


def is_excluded_from_release(rel_posix: str) -> bool:
    rel = str(rel_posix or "").replace("\\", "/").lstrip("/")
    rel_lower = rel.lower()
    allowed_lower = {p.lower() for p in ALLOWED_EXCEPTIONS}
    if rel_lower in allowed_lower:
        return False
    forbidden_exact_lower = {p.lower() for p in FORBIDDEN_EXACT_PATHS}
    if rel_lower in forbidden_exact_lower:
        return True
    for prefix in FORBIDDEN_DIR_PREFIXES:
        if rel_lower.startswith(prefix.lower()):
            return True
    if any(part in _ALWAYS_EXCLUDED_DIR_NAMES for part in rel_lower.split("/")):
        return True
    basename_lower = rel_lower.rsplit("/", 1)[-1]
    for pat in FORBIDDEN_GLOBS:
        pat_low = pat.lower()
        if fnmatch.fnmatchcase(rel_lower, pat_low) or fnmatch.fnmatchcase(basename_lower, pat_low):
            return True
    return False


def _collect_release_scan(root: Path = PROJECT_ROOT) -> Tuple[List[Path], List[str], List[str]]:
    """單次走訪專案目錄：收集可釋出檔案、排除清單，以及偵測到的 Symlink／Junction／越界路徑。"""
    resolved_root = root.resolve()
    included: List[Path] = []
    included_seen: Set[str] = set()
    excluded_present: List[str] = []
    unsafe_links: List[str] = []
    unsafe_seen: Set[str] = set()

    forbidden_prefixes_lower = tuple(p.lower() for p in FORBIDDEN_DIR_PREFIXES)
    allowed_entries = sorted(ALLOWED_EXCEPTIONS)

    def _record_unsafe(label: str) -> None:
        if label not in unsafe_seen:
            unsafe_seen.add(label)
            unsafe_links.append(label)

    def _add_included(fpath: Path, rel_posix: str) -> None:
        key = rel_posix.lower()
        if key not in included_seen:
            included_seen.add(key)
            included.append(fpath)

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        cur_dir = Path(dirpath)
        rel_dir = "" if cur_dir == root else _norm_rel(cur_dir, root) + "/"

        pruned: List[str] = []
        for d in sorted(dirnames):
            cand = f"{rel_dir}{d}/"
            cand_lower = cand.lower()
            dir_path = cur_dir / d
            is_pruned_dir = (
                d.lower() in _ALWAYS_EXCLUDED_DIR_NAMES
                or any(cand_lower == p or cand_lower.startswith(p) for p in forbidden_prefixes_lower)
            )

            if is_pruned_dir:
                excluded_present.append(cand)
                # 剪枝時精準檢查以該目錄為前綴之 ALLOWED_EXCEPTIONS（例如 bin/cohere_transcribe/README.md）
                for exc_rel in allowed_entries:
                    if not exc_rel.lower().startswith(cand_lower):
                        continue
                    exc_path = root.joinpath(*exc_rel.split("/"))
                    if not os.path.lexists(str(exc_path)):
                        continue
                    if _has_symlink_or_reparse_in_chain(exc_path, root) or not _is_within_root(exc_path, resolved_root):
                        _record_unsafe(f"[Symlink/Reparse/越界] {exc_rel}")
                    elif exc_path.is_file():
                        _add_included(exc_path, exc_rel)
                continue

            if _is_symlink_or_reparse_point(dir_path) or not _is_within_root(dir_path, resolved_root):
                _record_unsafe(f"[Symlink/Reparse/越界] {cand}")
                excluded_present.append(cand)
                continue

            pruned.append(d)
        dirnames[:] = pruned

        for fname in sorted(filenames):
            fpath = cur_dir / fname
            rel_posix = _norm_rel(fpath, root)
            if is_excluded_from_release(rel_posix):
                excluded_present.append(rel_posix)
                continue
            if _is_symlink_or_reparse_point(fpath) or not _is_within_root(fpath, resolved_root):
                _record_unsafe(f"[Symlink/Reparse/越界] {rel_posix}")
                excluded_present.append(rel_posix)
                continue
            _add_included(fpath, rel_posix)

    return included, sorted(excluded_present), sorted(unsafe_links)


def collect_release_files(root: Path = PROJECT_ROOT) -> Tuple[List[Path], List[str]]:
    included, excluded_present, _ = _collect_release_scan(root)
    return included, excluded_present


def detect_unsafe_links(root: Path = PROJECT_ROOT) -> List[str]:
    """回傳專案可釋出範圍內偵測到的 Symlink、Windows Reparse Point 或越界路徑清單。"""
    _, _, unsafe_links = _collect_release_scan(root)
    return unsafe_links


def _read_text_for_secret_scan(fpath: Path) -> Tuple[Optional[str], Optional[str]]:
    """讀取可掃描文字內容：自動處理 UTF-16/UTF-8 BOM，並對非白名單副檔名以啟發式過濾二進位檔。"""
    is_known_text = fpath.suffix.lower() in TEXT_EXTENSIONS
    max_bytes = MAX_KNOWN_TEXT_SCAN_BYTES if is_known_text else MAX_GENERIC_SECRET_SCAN_BYTES
    try:
        st = os.lstat(fpath)
    except OSError as exc:
        return None, str(exc)
    if stat.S_ISLNK(st.st_mode) or (getattr(st, "st_file_attributes", 0) & _WIN_FILE_ATTRIBUTE_REPARSE_POINT):
        return None, "拒絕掃描 Symlink 或 Reparse Point"
    if not is_known_text and st.st_size > max_bytes:
        return None, None
    if st.st_size == 0:
        return "", None
    try:
        with fpath.open("rb") as fh:
            raw = fh.read(max_bytes)
    except OSError as exc:
        return None, str(exc)

    if raw.startswith(codecs.BOM_UTF16_LE) or raw.startswith(codecs.BOM_UTF16_BE):
        return raw.decode("utf-16", errors="replace"), None
    if raw.startswith(codecs.BOM_UTF8):
        return raw.decode("utf-8-sig", errors="replace"), None

    if not is_known_text:
        sample = raw[:8192]
        if b"\x00" in sample:
            return None, None
        non_text = sum(1 for b in sample if b < 32 and b not in (9, 10, 13, 12, 8))
        if sample and (non_text / len(sample)) > 0.10:
            return None, None

    return raw.decode("utf-8", errors="replace"), None


def scan_text_for_secrets(files: Iterable[Path], root: Path = PROJECT_ROOT) -> List[str]:
    findings: List[str] = []
    self_rel = "scripts/pre_release_check.py"
    resolved_root = root.resolve()
    for fpath in files:
        rel_posix = _norm_rel(fpath, root)
        if rel_posix.lower() == self_rel:
            continue
        if _has_symlink_or_reparse_in_chain(fpath, root) or not _is_within_root(fpath, resolved_root):
            findings.append(f"[Symlink/Reparse/越界] {rel_posix}")
            continue
        content, err = _read_text_for_secret_scan(fpath)
        if err is not None:
            findings.append(f"[讀取失敗] {rel_posix}: {err}")
            continue
        if not content:
            continue
        for label, pat in SECRET_PATTERNS:
            for match in pat.finditer(content):
                snippet = match.group(0)
                # 忽略自動化測試檔中刻意撰寫的合成假網址範例（如 /macros/s/abc/）
                if rel_posix.lower().startswith("tests/") and "/macros/s/abc/" in snippet:
                    continue
                findings.append(f"[疑似機密:{label}] {rel_posix}")
                break
    return findings


def validate_required_files(root: Path = PROJECT_ROOT) -> List[str]:
    missing: List[str] = []
    resolved_root = root.resolve()
    for rel in REQUIRED_RELEASE_FILES:
        fpath = root.joinpath(*rel.split("/"))
        if (
            not fpath.is_file()
            or _has_symlink_or_reparse_in_chain(fpath, root)
            or not _is_within_root(fpath, resolved_root)
        ):
            missing.append(rel)
    return missing


def validate_json_files(root: Path = PROJECT_ROOT) -> List[str]:
    errors: List[str] = []
    resolved_root = root.resolve()
    targets: List[str] = [
        "browser_extension/manifest.json",
        "browser_extension/bridge_config.example.json",
        "browser_extension/_locales/zh_TW/messages.json",
        "browser_extension/_locales/en/messages.json",
        "browser_extension/_locales/ja/messages.json",
        "browser_extension/_locales/ko/messages.json",
    ]
    locales_dir = root / "locales"
    if locales_dir.is_dir() and not _is_symlink_or_reparse_point(locales_dir) and _is_within_root(locales_dir, resolved_root):
        for loc_file in sorted(locales_dir.iterdir()):
            if loc_file.suffix.lower() == ".json":
                targets.append(_norm_rel(loc_file, root))

    for rel in targets:
        fpath = root.joinpath(*rel.split("/"))
        if not os.path.lexists(str(fpath)):
            continue
        if _has_symlink_or_reparse_in_chain(fpath, root) or not _is_within_root(fpath, resolved_root):
            errors.append(f"{rel}: 偵測到 Symlink、Reparse Point 或越界路徑")
            continue
        if not fpath.is_file():
            continue
        try:
            data = json.loads(fpath.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            errors.append(f"{rel}: {exc}")
            continue
        if rel.lower() == "browser_extension/bridge_config.example.json":
            if not isinstance(data, dict):
                errors.append(f"{rel}: 頂層必須為 JSON 物件")
                continue
            token_val = data.get("token", "")
            if not isinstance(token_val, str) or token_val.strip().lower() not in _SAFE_BRIDGE_TOKEN_PLACEHOLDERS:
                errors.append(f"{rel}: token 必須為空或安全佔位符，疑似殘留真實 Token")
    return errors


def _collect_target_names(node: ast.AST, out: Set[str]) -> None:
    """遞迴擷取賦值目標中的變數名稱。"""
    if isinstance(node, ast.Name):
        out.add(node.id)
    elif isinstance(node, (ast.Tuple, ast.List)):
        for elt in node.elts:
            _collect_target_names(elt, out)
    elif isinstance(node, ast.Starred):
        _collect_target_names(node.value, out)


def _collect_comp_targets(generators: List[ast.comprehension], out: Set[str]) -> None:
    for gen in generators:
        _collect_target_names(gen.target, out)


def _scan_scope_statements(
    stmts: List[ast.stmt],
    *,
    bindings: Set[str],
    declared_globals: Set[str],
    declared_nonlocals: Set[str],
    aug_and_del_refs: List[Tuple[int, str]],
    nested_nodes: List[ast.AST],
    has_star_import: List[bool],
) -> None:
    """僅走訪目前作用域的陳述式與運算式（不跨入子函式／類別定義），收集真實綁定與 del／+= 存取。"""

    def _visit_expr(expr: Optional[ast.AST]) -> None:
        if expr is None:
            return
        if isinstance(expr, ast.NamedExpr):
            _collect_target_names(expr.target, bindings)
            _visit_expr(expr.value)
            return
        if isinstance(expr, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            nested_nodes.append(expr)
            return
        for child in ast.iter_child_nodes(expr):
            _visit_expr(child)

    def _visit_stmt(stmt: ast.stmt) -> None:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            bindings.add(stmt.name)
            for dec in stmt.decorator_list:
                _visit_expr(dec)
            for d in stmt.args.defaults:
                _visit_expr(d)
            for d in stmt.args.kw_defaults:
                _visit_expr(d)
            nested_nodes.append(stmt)
            return
        if isinstance(stmt, ast.ClassDef):
            bindings.add(stmt.name)
            for dec in stmt.decorator_list:
                _visit_expr(dec)
            for base in stmt.bases:
                _visit_expr(base)
            for kw in stmt.keywords:
                _visit_expr(kw.value)
            nested_nodes.append(stmt)
            return
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                name = alias.asname or alias.name.split(".", 1)[0]
                bindings.add(name)
            return
        if isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                if alias.name == "*":
                    has_star_import[0] = True
                else:
                    bindings.add(alias.asname or alias.name)
            return
        if isinstance(stmt, ast.Global):
            declared_globals.update(stmt.names)
            return
        if isinstance(stmt, ast.Nonlocal):
            declared_nonlocals.update(stmt.names)
            return
        if isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                _collect_target_names(tgt, bindings)
            _visit_expr(stmt.value)
            return
        if isinstance(stmt, ast.AnnAssign):
            if stmt.value is not None:
                _collect_target_names(stmt.target, bindings)
                _visit_expr(stmt.value)
            return
        if isinstance(stmt, ast.AugAssign):
            if isinstance(stmt.target, ast.Name):
                aug_and_del_refs.append((stmt.lineno, stmt.target.id))
            else:
                _visit_expr(stmt.target)
            _visit_expr(stmt.value)
            return
        if isinstance(stmt, ast.Delete):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name):
                    aug_and_del_refs.append((stmt.lineno, tgt.id))
                else:
                    _visit_expr(tgt)
            return
        if isinstance(stmt, (ast.For, ast.AsyncFor)):
            _collect_target_names(stmt.target, bindings)
            _visit_expr(stmt.iter)
            for sub in stmt.body:
                _visit_stmt(sub)
            for sub in stmt.orelse:
                _visit_stmt(sub)
            return
        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                _visit_expr(item.context_expr)
                if item.optional_vars is not None:
                    _collect_target_names(item.optional_vars, bindings)
            for sub in stmt.body:
                _visit_stmt(sub)
            return
        if isinstance(stmt, ast.Try):
            for sub in stmt.body:
                _visit_stmt(sub)
            for handler in stmt.handlers:
                if handler.type is not None:
                    _visit_expr(handler.type)
                if handler.name:
                    bindings.add(handler.name)
                for sub in handler.body:
                    _visit_stmt(sub)
            for sub in stmt.orelse:
                _visit_stmt(sub)
            for sub in stmt.finalbody:
                _visit_stmt(sub)
            return
        if isinstance(stmt, (ast.If, ast.While)):
            _visit_expr(stmt.test)
            for sub in stmt.body:
                _visit_stmt(sub)
            for sub in stmt.orelse:
                _visit_stmt(sub)
            return
        for child in ast.iter_child_nodes(stmt):
            if isinstance(child, ast.stmt):
                _visit_stmt(child)
            else:
                _visit_expr(child)

    for s in stmts:
        _visit_stmt(s)


def _collect_func_arg_names(args: ast.arguments) -> Set[str]:
    names: Set[str] = set()
    for a in getattr(args, "posonlyargs", ()):
        names.add(a.arg)
    for a in args.args:
        names.add(a.arg)
    for a in args.kwonlyargs:
        names.add(a.arg)
    if args.vararg is not None:
        names.add(args.vararg.arg)
    if args.kwarg is not None:
        names.add(args.kwarg.arg)
    return names


def _analyze_module_ast_bindings_and_aug_del(
    tree: ast.Module,
    rel_posix: str,
    builtin_names: Set[str],
) -> Tuple[Set[str], List[str], bool]:
    """輕量 AST 分析：精確收集真實全域綁定（排除僅 del/+=）並捕捉 del UNDEF 與 UNDEF += 1。"""
    mod_bindings: Set[str] = set()
    mod_globals: Set[str] = set()
    mod_nonlocals: Set[str] = set()
    mod_aug_del: List[Tuple[int, str]] = []
    mod_nested: List[ast.AST] = []
    has_star = [False]

    _scan_scope_statements(
        tree.body,
        bindings=mod_bindings,
        declared_globals=mod_globals,
        declared_nonlocals=mod_nonlocals,
        aug_and_del_refs=mod_aug_del,
        nested_nodes=mod_nested,
        has_star_import=has_star,
    )

    # 先遞迴走訪所有子作用域，收集透過 global 宣告並實際賦值的模組全域名稱，並記錄各作用域檢查任務
    scope_records: List[Tuple[str, Set[str], Set[str], Set[str], List[Tuple[int, str]], Set[str]]] = []

    def _collect_nested(nodes: List[ast.AST], enclosing_bindings: Set[str]) -> None:
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                f_bind = _collect_func_arg_names(node.args)
                f_glob: Set[str] = set()
                f_nonloc: Set[str] = set()
                f_aug_del: List[Tuple[int, str]] = []
                f_nested: List[ast.AST] = []
                _scan_scope_statements(
                    node.body,
                    bindings=f_bind,
                    declared_globals=f_glob,
                    declared_nonlocals=f_nonloc,
                    aug_and_del_refs=f_aug_del,
                    nested_nodes=f_nested,
                    has_star_import=has_star,
                )
                # 函式內宣告 global 且有真實綁定者，納入模組全域定義集合
                mod_bindings.update(f_bind & f_glob)
                scope_records.append(("func", f_bind, f_glob, f_nonloc, f_aug_del, enclosing_bindings))
                _collect_nested(f_nested, enclosing_bindings | (f_bind - f_glob))
            elif isinstance(node, ast.ClassDef):
                c_bind: Set[str] = set()
                c_glob: Set[str] = set()
                c_nonloc: Set[str] = set()
                c_aug_del: List[Tuple[int, str]] = []
                c_nested: List[ast.AST] = []
                _scan_scope_statements(
                    node.body,
                    bindings=c_bind,
                    declared_globals=c_glob,
                    declared_nonlocals=c_nonloc,
                    aug_and_del_refs=c_aug_del,
                    nested_nodes=c_nested,
                    has_star_import=has_star,
                )
                mod_bindings.update(c_bind & c_glob)
                scope_records.append(("class", c_bind, c_glob, c_nonloc, c_aug_del, enclosing_bindings))
                # 類別內定義的函式看不到類別層區域變數，繼承上層 enclosing_bindings
                _collect_nested(c_nested, enclosing_bindings)
            elif isinstance(node, ast.Lambda):
                l_bind = _collect_func_arg_names(node.args)
                l_nested: List[ast.AST] = []
                for child in ast.walk(node.body):
                    if isinstance(child, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)) and child is not node:
                        l_nested.append(child)
                _collect_nested(l_nested, enclosing_bindings | l_bind)
            elif isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                comp_bind: Set[str] = set()
                _collect_comp_targets(node.generators, comp_bind)
                # 推導式內的 walrus (NamedExpr) 會綁定至外層作用域（簡化處理：已不影響 del/+=）
                _collect_nested([], enclosing_bindings | comp_bind)

    _collect_nested(mod_nested, set())

    findings: List[str] = []
    if has_star[0]:
        return mod_bindings, findings, True

    known_globals = mod_bindings | builtin_names | _MAGIC_MODULE_GLOBALS
    for lineno, name in mod_aug_del:
        if name not in known_globals:
            findings.append(f"{rel_posix}:{lineno}: 未定義名稱 {name}（F821）")

    for kind, s_bind, s_glob, s_nonloc, s_aug_del, s_enclosing in scope_records:
        for lineno, name in s_aug_del:
            if name in s_glob:
                if name not in known_globals:
                    findings.append(f"{rel_posix}:{lineno}: 未定義名稱 {name}（F821）")
            elif name in s_nonloc:
                if name not in s_enclosing:
                    findings.append(f"{rel_posix}:{lineno}: 未定義名稱 {name}（F821）")
            elif kind == "func":
                if name not in s_bind:
                    findings.append(f"{rel_posix}:{lineno}: 未定義名稱 {name}（F821）")
            else:
                # class scope
                if name not in s_bind and name not in s_enclosing and name not in known_globals:
                    findings.append(f"{rel_posix}:{lineno}: 未定義名稱 {name}（F821）")

    return mod_bindings, findings, False


def _validate_undefined_names_builtin(file_list: List[Path], root: Path = PROJECT_ROOT) -> List[str]:
    """純標準庫 symtable + 輕量 AST 未定義名稱檢查（對應 Ruff F821）。"""
    findings: List[str] = []
    builtin_names = set(dir(builtins))
    for fpath in file_list:
        rel_posix = _norm_rel(fpath, root)
        try:
            source = fpath.read_text(encoding="utf-8-sig")
            tree = ast.parse(source, filename=str(fpath))
            module_table = symtable.symtable(source, str(fpath), "exec")
        except (OSError, SyntaxError, UnicodeError) as exc:
            findings.append(f"{rel_posix}: 無法解析 Python 檔案：{exc}")
            continue

        real_module_bindings, ast_findings, has_star_import = _analyze_module_ast_bindings_and_aug_del(
            tree,
            rel_posix,
            builtin_names,
        )
        if has_star_import:
            continue

        seen_findings: Set[str] = set()
        for item in ast_findings:
            if item not in seen_findings:
                seen_findings.add(item)
                findings.append(item)

        def _walk(table: symtable.SymbolTable) -> None:
            for symbol in table.get_symbols():
                name = symbol.get_name()
                if (
                    symbol.is_global()
                    and symbol.is_referenced()
                    and name not in real_module_bindings
                    and name not in builtin_names
                    and name not in _MAGIC_MODULE_GLOBALS
                ):
                    msg = f"{rel_posix}:{table.get_lineno()}: 未定義名稱 {name}（F821）"
                    if msg not in seen_findings:
                        seen_findings.add(msg)
                        findings.append(msg)
            for child in table.get_children():
                _walk(child)

        _walk(module_table)
    return findings


def _batch_paths_for_cli(file_list: List[Path]) -> List[List[str]]:
    """依檔案數與命令列長度分批，避免 Windows 命令列超限。"""
    batches: List[List[str]] = []
    cur: List[str] = []
    cur_chars = 0
    for p in file_list:
        s = str(p)
        if cur and (len(cur) >= _RUFF_BATCH_MAX_FILES or cur_chars + len(s) + 3 > _RUFF_BATCH_MAX_CMD_CHARS):
            batches.append(cur)
            cur = []
            cur_chars = 0
        cur.append(s)
        cur_chars += len(s) + 3
    if cur:
        batches.append(cur)
    return batches


def validate_undefined_names(files: Iterable[Path], root: Path = PROJECT_ROOT) -> List[str]:
    """以 Ruff（帶 --isolated 與安全子行程參數）或標準庫 symtable + AST 檢查未定義名稱（F821）。"""
    file_list = [fpath for fpath in files if fpath.suffix.lower() == ".py"]
    if not file_list:
        return []

    ruff_bin = shutil.which("ruff")
    if ruff_bin:
        all_lines: List[str] = []
        try:
            for batch in _batch_paths_for_cli(file_list):
                proc = subprocess.run(
                    [ruff_bin, "check", "--isolated", "--select", "F821", *batch],
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=_RUFF_TIMEOUT_SEC,
                    **_no_win_kwargs(),
                )
                if proc.returncode != 0:
                    all_lines.extend(
                        line for line in (proc.stdout + "\n" + proc.stderr).splitlines() if line.strip()
                    )
            return all_lines
        except subprocess.TimeoutExpired as exc:
            return [f"ruff F821 檢查逾時（超過 {_RUFF_TIMEOUT_SEC} 秒）：{exc}"]
        except OSError:
            # ruff 無法執行時退回內建 symtable + AST 檢查，不靜默跳過
            pass

    return _validate_undefined_names_builtin(file_list, root)


def collect_python_source_files(root: Path = PROJECT_ROOT) -> List[Path]:
    """列出專案 Python 原始碼，套用釋出排除規則與 Symlink／Reparse Point 防護。"""
    sources: List[Path] = []
    resolved_root = root.resolve()
    forbidden_prefixes_lower = tuple(p.lower() for p in FORBIDDEN_DIR_PREFIXES)
    extra_excluded_dirs = {".git", ".venv", "venv", "bin", "build", "dist", "cache"} | set(_ALWAYS_EXCLUDED_DIR_NAMES)

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        cur_dir = Path(dirpath)
        rel_dir = "" if cur_dir == root else _norm_rel(cur_dir, root) + "/"
        kept: List[str] = []
        for dirname in sorted(dirnames):
            cand = f"{rel_dir}{dirname}/"
            cand_lower = cand.lower()
            dir_path = cur_dir / dirname
            if (
                dirname.lower() in extra_excluded_dirs
                or any(cand_lower == p or cand_lower.startswith(p) for p in forbidden_prefixes_lower)
            ):
                continue
            if _is_symlink_or_reparse_point(dir_path) or not _is_within_root(dir_path, resolved_root):
                continue
            kept.append(dirname)
        dirnames[:] = kept

        for name in sorted(filenames):
            if not name.lower().endswith(".py"):
                continue
            fpath = cur_dir / name
            rel_posix = _norm_rel(fpath, root)
            if is_excluded_from_release(rel_posix):
                continue
            if _is_symlink_or_reparse_point(fpath) or not _is_within_root(fpath, resolved_root):
                continue
            sources.append(fpath)
    return sorted(sources)


def export_clean_zip(files: List[Path], output_zip: Path, root: Path = PROJECT_ROOT) -> int:
    """安全原子輸出乾淨原始碼 ZIP：拒 Symlink／Reparse Point、排除自身並採暫存檔＋os.replace()。"""
    if os.path.lexists(str(output_zip)) and _is_symlink_or_reparse_point(output_zip):
        raise ValueError(f"拒絕寫入 Symlink 或 Reparse Point 目標：{output_zip}")

    output_zip.parent.mkdir(parents=True, exist_ok=True)
    if _is_symlink_or_reparse_point(output_zip.parent):
        raise ValueError(f"拒絕寫入 Symlink 或 Reparse Point 父目錄：{output_zip.parent}")

    resolved_root = root.resolve()
    out_norm = os.path.normcase(str(output_zip.resolve(strict=False)))

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{output_zip.name}.",
        suffix=".tmp",
        dir=str(output_zip.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    tmp_norm = os.path.normcase(str(tmp_path.resolve(strict=False)))

    count = 0
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for fpath in files:
                if _has_symlink_or_reparse_in_chain(fpath, root) or not _is_within_root(fpath, resolved_root):
                    continue
                fpath_norm = os.path.normcase(str(fpath.resolve(strict=False)))
                if fpath_norm == out_norm or fpath_norm == tmp_norm:
                    continue
                rel_posix = _norm_rel(fpath, root)
                if is_excluded_from_release(rel_posix):
                    continue
                if not fpath.is_file():
                    continue
                zf.write(fpath, arcname=rel_posix)
                count += 1

        if os.path.lexists(str(output_zip)) and _is_symlink_or_reparse_point(output_zip):
            raise ValueError(f"拒絕覆寫 Symlink 或 Reparse Point 目標：{output_zip}")
        os.replace(tmp_path, output_zip)
        return count
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def check_project_map_freshness(root: Path = PROJECT_ROOT) -> Tuple[bool, Optional[str]]:
    """唯讀檢查 PROJECT_MAP.md 是否與專案現況同步（非阻斷、延遲匯入、絕不寫檔）。"""
    update_cmd = r".\.venv\Scripts\python.exe scripts\gen_project_map.py"
    gen_mod = None
    scripts_dir = str(Path(__file__).resolve().parent)
    added_sys_path = False
    try:
        for mod_name in ("scripts.gen_project_map", "gen_project_map"):
            cached = sys.modules.get(mod_name)
            if cached is not None and hasattr(cached, "check_project_map_sync"):
                gen_mod = cached
                break
        if gen_mod is None:
            try:
                from scripts import gen_project_map as gen_mod  # type: ignore[import-not-found]
            except ImportError:
                if scripts_dir not in sys.path:
                    sys.path.insert(0, scripts_dir)
                    added_sys_path = True
                import gen_project_map as gen_mod  # type: ignore[import-not-found]
        synced, detail = gen_mod.check_project_map_sync(root)
    except Exception as exc:
        return (
            False,
            f"[WARN] 無法檢查 PROJECT_MAP.md 同步狀態（{exc}）；可執行 {update_cmd} 重新產生",
        )
    finally:
        if added_sys_path and scripts_dir in sys.path:
            try:
                sys.path.remove(scripts_dir)
            except ValueError:
                pass

    if synced:
        return True, None
    return (
        False,
        f"[WARN] {detail}；請執行更新指令：{update_cmd}",
    )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="VTPulse 開源釋出前自檢與乾淨打包工具")
    parser.add_argument(
        "--export-zip",
        type=str,
        default="",
        help="檢查通過後，將乾淨的開源原始碼輸出為指定 ZIP 路徑（不修改本機任何既有檔案）",
    )
    args = parser.parse_args(argv)

    print("=== VTPulse 開源釋出前合規與防洩漏自檢 ===")
    included, excluded_present, unsafe_links = _collect_release_scan(PROJECT_ROOT)
    missing_req = validate_required_files(PROJECT_ROOT)
    json_errs = validate_json_files(PROJECT_ROOT)
    secret_hits = scan_text_for_secrets(included, PROJECT_ROOT)
    python_sources = collect_python_source_files(PROJECT_ROOT)
    undefined_names = validate_undefined_names(python_sources, PROJECT_ROOT)
    map_synced, map_warn = check_project_map_freshness(PROJECT_ROOT)

    print(f"可釋出乾淨檔案數：{len(included)}")
    print(f"已自動隔離排除的本機敏感／二進位項目數：{len(excluded_present)}")
    print(f"Python 未定義名稱檢查檔案數：{len(python_sources)}（已略過虛擬環境、建置輸出、Rust target 與快取）")
    if map_synced:
        print("專案地圖同步狀態（PROJECT_MAP.md）：PASS（已同步）")
    elif map_warn:
        print(map_warn)

    ok = True
    if unsafe_links:
        ok = False
        print("\n[FAIL] 偵測到不安全的 Symlink、Windows Reparse Point 或越界路徑：")
        for u in unsafe_links:
            print(f"  - {u}")

    if missing_req:
        ok = False
        print("\n[FAIL] 缺少必要開源合規檔案：")
        for m in missing_req:
            print(f"  - {m}")

    if json_errs:
        ok = False
        print("\n[FAIL] JSON 格式與憑證安全驗證失敗：")
        for e in json_errs:
            print(f"  - {e}")

    if secret_hits:
        ok = False
        print("\n[FAIL] 可釋出檔案中偵測到疑似機密或憑證：")
        for s in secret_hits:
            print(f"  - {s}")

    if undefined_names:
        ok = False
        print("\n[FAIL] Python 靜態未定義名稱檢查失敗（F821）：")
        for name in undefined_names:
            print(f"  - {name}")

    if not ok:
        print("\n結果：FAILED（請先修正上述項目再進行開源釋出）")
        return 1

    print("\n結果：PASS（未偵測到敏感資料外洩，且所有必備開源合規檔皆齊全）")

    if args.export_zip:
        out_path = Path(os.path.abspath(args.export_zip))
        try:
            written = export_clean_zip(included, out_path, PROJECT_ROOT)
        except Exception as exc:
            print(f"\n[FAIL] 輸出乾淨釋出包失敗：{exc}")
            return 1
        print(f"已輸出乾淨釋出包：{out_path}（共 {written} 個檔案）")

    return 0


if __name__ == "__main__":
    sys.exit(main())
