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
import fnmatch
import json
import os
import re
import shutil
import sys
import symtable
import subprocess
import zipfile
from pathlib import Path
from typing import Iterable, List, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent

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
    "browser_extension/bridge_config.example.json",
    "bin/README.md",
    "bin/cohere_transcribe/README.md",
}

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

# 掃描可釋出文字檔中的疑似機密特徵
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
}

SECRET_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("Google/Gemini API Key", re.compile(r"AIzaSy[0-9A-Za-z_-]{30,}")),
    ("OpenAI-style Secret Key", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("HuggingFace Token", re.compile(r"\bhf_[A-Za-z0-9]{20,}\b")),
    ("Apps Script URL with secret", re.compile(r"script\.google\.com/macros/s/[^\s\"']+[?&]secret=[^&\s\"']+", re.IGNORECASE)),
)


def _norm_rel(path: Path, root: Path = PROJECT_ROOT) -> str:
    return path.relative_to(root).as_posix()


def is_excluded_from_release(rel_posix: str) -> bool:
    if rel_posix in ALLOWED_EXCEPTIONS:
        return False
    if rel_posix in FORBIDDEN_EXACT_PATHS:
        return True
    for prefix in FORBIDDEN_DIR_PREFIXES:
        if rel_posix.startswith(prefix):
            return True
    if any(part == "__pycache__" for part in rel_posix.split("/")):
        return True
    basename = rel_posix.rsplit("/", 1)[-1]
    for pat in FORBIDDEN_GLOBS:
        if fnmatch.fnmatch(rel_posix, pat) or fnmatch.fnmatch(basename, pat):
            return True
    return False


def collect_release_files(root: Path = PROJECT_ROOT) -> Tuple[List[Path], List[str]]:
    included: List[Path] = []
    excluded_present: List[str] = []

    for dirpath, dirnames, filenames in os.walk(root):
        cur_dir = Path(dirpath)
        rel_dir = "" if cur_dir == root else _norm_rel(cur_dir, root) + "/"

        # 跳過明確排除的大型／敏感目錄以加快掃描
        pruned: List[str] = []
        for d in list(dirnames):
            cand = f"{rel_dir}{d}/"
            if d == "__pycache__" or any(cand == p or cand.startswith(p) for p in FORBIDDEN_DIR_PREFIXES):
                excluded_present.append(cand)
            else:
                pruned.append(d)
        dirnames[:] = sorted(pruned)

        for fname in sorted(filenames):
            fpath = cur_dir / fname
            rel_posix = _norm_rel(fpath, root)
            if is_excluded_from_release(rel_posix):
                excluded_present.append(rel_posix)
            else:
                included.append(fpath)

    return included, sorted(excluded_present)


def scan_text_for_secrets(files: Iterable[Path], root: Path = PROJECT_ROOT) -> List[str]:
    findings: List[str] = []
    self_rel = "scripts/pre_release_check.py"
    for fpath in files:
        rel_posix = _norm_rel(fpath, root)
        if rel_posix == self_rel:
            continue
        if fpath.suffix.lower() not in TEXT_EXTENSIONS:
            continue
        try:
            content = fpath.read_text(encoding="utf-8", errors="ignore")
        except OSError as exc:
            findings.append(f"[讀取失敗] {rel_posix}: {exc}")
            continue
        for label, pat in SECRET_PATTERNS:
            for match in pat.finditer(content):
                snippet = match.group(0)
                # 忽略自動化測試檔中刻意撰寫的合成假網址範例（如 /macros/s/abc/）
                if rel_posix.startswith("tests/") and "/macros/s/abc/" in snippet:
                    continue
                findings.append(f"[疑似機密:{label}] {rel_posix}")
                break
    return findings


def validate_required_files(root: Path = PROJECT_ROOT) -> List[str]:
    missing: List[str] = []
    for rel in REQUIRED_RELEASE_FILES:
        if not (root / rel).is_file():
            missing.append(rel)
    return missing


def validate_json_files(root: Path = PROJECT_ROOT) -> List[str]:
    errors: List[str] = []
    targets = [
        "browser_extension/manifest.json",
        "browser_extension/bridge_config.example.json",
        "browser_extension/_locales/zh_TW/messages.json",
        "browser_extension/_locales/en/messages.json",
        "browser_extension/_locales/ja/messages.json",
        "browser_extension/_locales/ko/messages.json",
    ]
    for rel in targets:
        fpath = root / rel
        if not fpath.is_file():
            continue
        try:
            json.loads(fpath.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"{rel}: {exc}")
    return errors


def validate_undefined_names(files: Iterable[Path], root: Path = PROJECT_ROOT) -> List[str]:
    """以標準庫 AST/symtable 檢查 Python 檔案中的未定義全域名稱（對應 Ruff F821）。"""
    file_list = [fpath for fpath in files if fpath.suffix.lower() == ".py"]
    ruff_bin = shutil.which("ruff")
    if ruff_bin:
        proc = subprocess.run(
            [ruff_bin, "check", "--select", "F821", *[str(p) for p in file_list]],
            cwd=str(root), capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if proc.returncode == 0:
            return []
        return [line for line in (proc.stdout + proc.stderr).splitlines() if line.strip()]

    findings: List[str] = []
    builtin_names = set(dir(builtins))
    for fpath in file_list:
        rel_posix = _norm_rel(fpath, root)
        try:
            source = fpath.read_text(encoding="utf-8")
            ast.parse(source, filename=str(fpath))
            module_table = symtable.symtable(source, str(fpath), "exec")
        except (OSError, SyntaxError, UnicodeError) as exc:
            findings.append(f"{rel_posix}: 無法解析 Python 檔案：{exc}")
            continue
        module_bound_names = {
            symbol.get_name()
            for symbol in module_table.get_symbols()
            if symbol.is_assigned() or symbol.is_imported() or symbol.is_parameter()
        }

        def _walk(table: symtable.SymbolTable) -> None:
            for symbol in table.get_symbols():
                if (
                    symbol.is_global()
                    and symbol.is_referenced()
                    and not symbol.is_declared_global()
                    and symbol.get_name() not in module_bound_names
                    and symbol.get_name() not in builtin_names
                    # Python injects this magic module global; it has no source assignment.
                    and symbol.get_name() != "__file__"
                ):
                    findings.append(f"{rel_posix}:{table.get_lineno()}: 未定義名稱 {symbol.get_name()}（F821）")
            for child in table.get_children():
                _walk(child)

        _walk(module_table)
    return findings


def collect_python_source_files(root: Path = PROJECT_ROOT) -> List[Path]:
    """列出專案 Python 原始碼，排除虛擬環境、建置輸出、隔離元件與快取目錄。"""
    sources: List[Path] = []
    excluded_dirs = {".git", ".venv", "venv", "bin", "build", "dist", "cache", "__pycache__"}
    for dirpath, dirnames, filenames in os.walk(root):
        cur_dir = Path(dirpath)
        rel_dir = cur_dir.relative_to(root).as_posix()
        kept: List[str] = []
        for dirname in dirnames:
            rel_child = f"{rel_dir}/{dirname}".strip("/")
            if dirname in excluded_dirs or rel_child == "rust_core/target":
                continue
            kept.append(dirname)
        dirnames[:] = kept
        sources.extend(cur_dir / name for name in filenames if name.endswith(".py"))
    return sorted(sources)


def export_clean_zip(files: List[Path], output_zip: Path, root: Path = PROJECT_ROOT) -> int:
    output_zip.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fpath in files:
            rel_posix = _norm_rel(fpath, root)
            if is_excluded_from_release(rel_posix):
                continue
            zf.write(fpath, arcname=rel_posix)
            count += 1
    return count


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="VTPulse 開源釋出前自檢與乾淨打包工具")
    parser.add_argument(
        "--export-zip",
        type=str,
        default="",
        help="檢查通過後，將乾淨的開源原始碼輸出為指定 ZIP 路徑（不修改本機任何既有檔案）",
    )
    args = parser.parse_args(argv)

    print("=== VTPulse 開源釋出前合規與防洩漏自檢 ===")
    included, excluded_present = collect_release_files(PROJECT_ROOT)
    missing_req = validate_required_files(PROJECT_ROOT)
    json_errs = validate_json_files(PROJECT_ROOT)
    secret_hits = scan_text_for_secrets(included, PROJECT_ROOT)
    python_sources = collect_python_source_files(PROJECT_ROOT)
    undefined_names = validate_undefined_names(python_sources, PROJECT_ROOT)

    print(f"可釋出乾淨檔案數：{len(included)}")
    print(f"已自動隔離排除的本機敏感／二進位項目數：{len(excluded_present)}")
    print(f"Python 未定義名稱檢查檔案數：{len(python_sources)}（已略過虛擬環境、建置輸出、Rust target 與快取）")

    ok = True
    if missing_req:
        ok = False
        print("\n[FAIL] 缺少必要開源合規檔案：")
        for m in missing_req:
            print(f"  - {m}")

    if json_errs:
        ok = False
        print("\n[FAIL] JSON 格式驗證失敗：")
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
        out_path = Path(args.export_zip).resolve()
        written = export_clean_zip(included, out_path, PROJECT_ROOT)
        print(f"已輸出乾淨釋出包：{out_path}（共 {written} 個檔案）")

    return 0


if __name__ == "__main__":
    sys.exit(main())
