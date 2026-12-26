"""lyrics_aligner.py - 已知歌詞／純文字自動對齊時間軸（Forced Alignment）模組

使用場景：歌回翻唱、朗讀或已有正確逐字稿時，使用者貼入多行純文字（一行一句），
由現有 whisper_engine 取得語音辨識時間戳後，以標準庫 difflib.SequenceMatcher
搭配單調時間軸插值演算法，將每一行精準映射到音訊時間區間並輸出標準 .srt 字幕，
全程保留使用者原始漢字／假名／標點，不讓辨識錯字覆蓋原歌詞。
"""

from __future__ import annotations

import difflib
from i18n import tr_text
from i18n import tr_log
import os
import re
import subprocess
import sys
import threading
import tkinter as tk
import unicodedata
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import Any, Callable, List, Optional, Sequence, Tuple

from whisper_engine import (
    ENGINE_AUTO,
    ENGINE_LABEL_TO_KEY,
    LANGUAGE_LABEL_TO_CODE,
    SrtSegment,
    _resolve_asr_engine_key,
    _resolve_asr_lang_code,
    transcribe_media_to_segments,
    write_segments_to_srt,
)


def _norm_char_seq(text: str) -> str:
    """正規化文字供對齊比對：NFKC、小寫、去除空白與標點符號"""
    s = unicodedata.normalize("NFKC", str(text or "")).lower()
    return re.sub(r"[\s\.,!?;:'\"`~\-_=\+\*/\\|\(\)\[\]\{\}【】「」『』《》〈〉（）！？，、。：；…—·・♪♫★☆]+", "", s)


def align_lyrics_lines_to_segments(
    lyrics_lines: Sequence[str],
    asr_segments: Sequence[SrtSegment],
    total_duration: float = 0.0,
) -> List[SrtSegment]:
    """將已知多行純文字／歌詞精準對齊至 ASR 時間戳，回傳保留原文的 SrtSegment 清單。"""
    clean_lines = [str(ln).strip() for ln in lyrics_lines if str(ln).strip()]
    if not clean_lines:
        return []

    # 1. 展開 ASR 片段為字元級時間序列 [(char, start_sec, end_sec)]
    asr_chars: List[str] = []
    asr_times: List[Tuple[float, float]] = []
    max_asr_end = 0.0
    for seg in asr_segments:
        s_t = max(0.0, float(getattr(seg, "start_sec", getattr(seg, "start", 0.0))))
        e_t = max(s_t + 0.05, float(getattr(seg, "end_sec", getattr(seg, "end", s_t + 0.1))))
        if e_t > max_asr_end:
            max_asr_end = e_t
        norm = _norm_char_seq(getattr(seg, "text", ""))
        if not norm:
            continue
        dur = e_t - s_t
        step = dur / len(norm)
        for i, ch in enumerate(norm):
            asr_chars.append(ch)
            asr_times.append((s_t + i * step, s_t + (i + 1) * step))

    eff_total = max(float(total_duration or 0.0), max_asr_end, float(len(clean_lines)) * 2.0)

    # 若 ASR 完全無有效辨識文字，退回依字數比例均分總片長
    if not asr_chars:
        weights = [max(1, len(_norm_char_seq(ln)) or len(ln)) for ln in clean_lines]
        total_w = float(sum(weights)) or 1.0
        cur = 0.0
        fallback_out: List[SrtSegment] = []
        for ln, w in zip(clean_lines, weights):
            span = max(0.4, eff_total * (w / total_w))
            fallback_out.append(SrtSegment(start_sec=cur, end_sec=cur + span, text=ln))
            cur += span
        return fallback_out

    # 2. 串接歌詞正規化字元並記錄每行起訖字元位置
    lyr_chars: List[str] = []
    line_spans: List[Tuple[int, int]] = []
    for ln in clean_lines:
        norm = _norm_char_seq(ln)
        start_i = len(lyr_chars)
        lyr_chars.extend(list(norm))
        line_spans.append((start_i, len(lyr_chars)))

    # 3. 透過 SequenceMatcher 建立「歌詞字元索引 -> ASR 字元索引」單調對應表
    sm = difflib.SequenceMatcher(None, lyr_chars, asr_chars, autojunk=False)
    lyr_to_asr: List[Optional[int]] = [None] * len(lyr_chars)
    for block in sm.get_matching_blocks():
        if block.size <= 0:
            continue
        for k in range(block.size):
            lyr_to_asr[block.a + k] = block.b + k

    # 4. 逐行根據命中的錨點估算初步 (start, end)
    anchors: List[Optional[Tuple[float, float]]] = []
    for s_idx, e_idx in line_spans:
        hits = [(i, lyr_to_asr[i]) for i in range(s_idx, e_idx) if lyr_to_asr[i] is not None]
        if not hits:
            anchors.append(None)
            continue
        first_lyr_i, first_asr_i = hits[0]
        last_lyr_i, last_asr_i = hits[-1]
        assert first_asr_i is not None and last_asr_i is not None
        t_start = asr_times[first_asr_i][0]
        t_end = asr_times[last_asr_i][1]
        # 若行首／行尾有少量未命中字元，依平均字速微調外推（最多外推 1.5 秒避免跨進間奏）
        char_len = max(1, e_idx - s_idx)
        avg_char_sec = 0.22
        if last_lyr_i > first_lyr_i and t_end > t_start:
            avg_char_sec = min(0.45, max(0.08, (t_end - t_start) / float(last_lyr_i - first_lyr_i + 1)))
        lead_miss = first_lyr_i - s_idx
        tail_miss = (e_idx - 1) - last_lyr_i
        t_start = max(0.0, t_start - min(1.5, lead_miss * avg_char_sec))
        t_end = min(eff_total, t_end + min(1.5, tail_miss * avg_char_sec))
        if t_end <= t_start + 0.35:
            t_end = min(eff_total, t_start + max(0.6, char_len * avg_char_sec))
        anchors.append((t_start, t_end))

    # 5. 對未命中行做單調平滑插值，並壓縮過長間奏（避免單句字幕橫跨 20 秒間奏）
    n_lines = len(clean_lines)
    resolved: List[Tuple[float, float]] = [(0.0, 0.0)] * n_lines
    idx = 0
    while idx < n_lines:
        if anchors[idx] is not None:
            resolved[idx] = anchors[idx]  # type: ignore[assignment]
            idx += 1
            continue
        gap_start = idx
        while idx < n_lines and anchors[idx] is None:
            idx += 1
        gap_end = idx  # [gap_start, gap_end) 皆為未命中行
        prev_t = resolved[gap_start - 1][1] if gap_start > 0 else (asr_times[0][0] if asr_times else 0.0)
        next_t = anchors[gap_end][0] if (gap_end < n_lines and anchors[gap_end] is not None) else eff_total
        if next_t <= prev_t + 0.4 * (gap_end - gap_start):
            next_t = prev_t + 1.8 * (gap_end - gap_start)
        gap_dur = next_t - prev_t
        weights = [max(1, len(_norm_char_seq(clean_lines[j])) or len(clean_lines[j])) for j in range(gap_start, gap_end)]
        total_w = float(sum(weights)) or 1.0
        # 若整段空檔遠大於合理演唱時間（可能是長間奏），將未命中句平滑貼近區間中後段（每句上限 8 秒）
        max_reasonable = sum(min(8.0, max(1.2, w * 0.32)) for w in weights)
        if gap_dur > max_reasonable * 1.6:
            cur = max(prev_t, next_t - max_reasonable) if gap_end < n_lines else prev_t
            usable = max_reasonable
        else:
            cur = prev_t
            usable = gap_dur
        for j, w in zip(range(gap_start, gap_end), weights):
            span = max(0.4, usable * (w / total_w))
            resolved[j] = (cur, cur + span)
            cur += span

    # 6. 最終單調與不重疊保證，且 100% 保留使用者原始歌詞文字
    out_segments: List[SrtSegment] = []
    prev_end = 0.0
    for ln, (s_t, e_t) in zip(clean_lines, resolved):
        s_clean = max(prev_end, s_t)
        e_clean = max(s_clean + 0.4, e_t)
        out_segments.append(SrtSegment(start_sec=s_clean, end_sec=e_clean, text=ln))
        prev_end = e_clean
    return out_segments


def run_forced_lyrics_alignment(
    media_path: Path,
    lyrics_text: str,
    output_srt_path: Path,
    *,
    engine: str = ENGINE_AUTO,
    model_size: str = "large-v3-turbo",
    language: str = "",
    ggml_cli_path: str = "",
    ggml_model_path: str = "",
    cancel_event: Optional[threading.Event] = None,
    log: Optional[Callable[[str], None]] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
) -> Tuple[List[SrtSegment], Path]:
    """執行完整「歌詞／純文字自動對齊時間軸」流程並輸出標準 .srt 檔"""
    lines = [ln.strip() for ln in (lyrics_text or "").splitlines() if ln.strip()]
    if not lines:
        raise ValueError(tr_log("請先貼入至少一行歌詞或純文字內容。"))
    if not media_path.is_file():
        raise FileNotFoundError(tr_log(f"找不到音訊或影片檔案：{media_path}"))

    # 將前幾行歌詞作為 initial_prompt，幫助 Whisper 更準確辨識該首歌的詞彙發音
    prompt_hint = " ".join(lines[:10])[:220]
    if log:
        log(tr_log(f"[歌詞對齊] 開始辨識音訊時間戳（共 {len(lines)} 行文字，引擎：{engine}）..."))

    asr_segs = transcribe_media_to_segments(
        media_path,
        engine=engine,
        model_size=model_size,
        ggml_cli_path=ggml_cli_path,
        ggml_model_path=ggml_model_path,
        language=language,
        initial_prompt=prompt_hint,
        vad_filter=True,
        cancel_event=cancel_event,
        log=log,
        progress_cb=progress_cb,
    )
    if cancel_event and cancel_event.is_set():
        raise RuntimeError(tr_log("使用者已取消對齊作業。"))

    if log:
        log(tr_log(f"[歌詞對齊] 取得 {len(asr_segs)} 段辨識時間戳，正在執行動態對齊映射..."))
    aligned = align_lyrics_lines_to_segments(lines, asr_segs)
    output_srt_path.parent.mkdir(parents=True, exist_ok=True)
    write_segments_to_srt(aligned, output_srt_path, to_traditional=False)
    if log:
        log(tr_log(f"[歌詞對齊] 完成！已輸出 {len(aligned)} 句精準對齊字幕：{output_srt_path}"))
    return aligned, output_srt_path


class LyricsAlignDialog(tk.Toplevel):
    """歌詞／純文字自動對齊時間軸（Forced Alignment）專屬對話框"""

    def __init__(self, parent: tk.Misc, app: Any) -> None:
        super().__init__(parent)
        self.app = app
        self.title(tr_text("🎵 歌詞／純文字自動對齊時間軸（Forced Alignment）"))
        self.transient(parent)
        self._running = False
        self._cancel_event = threading.Event()
        self._last_output_srt: Optional[Path] = None

        self.media_path_var = tk.StringVar()
        self.out_srt_var = tk.StringVar()
        self.status_var = tk.StringVar(value="請選擇音訊／影片檔，並在下方貼入純文字歌詞（一行一句）。")

        # 若第 1 頁已載入影片，自動預填方便使用
        v_var = getattr(app, "video_var", None)
        if v_var is not None:
            v_str = str(v_var.get() or "").strip()
            if v_str and Path(v_str).is_file():
                self.media_path_var.set(v_str)
                self._auto_fill_out_srt(Path(v_str))

        self._build_ui()
        if hasattr(app, "_fit_dialog_to_content"):
            app._fit_dialog_to_content(self, min_w=760, max_w=920, min_h=560, max_h=720)

    def _auto_fill_out_srt(self, media_p: Path) -> None:
        self.out_srt_var.set(str(media_p.with_name(f"{media_p.stem}_歌詞對齊.srt")))

    def _build_ui(self) -> None:
        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)

        # 1. 來源與輸出
        io_lf = ttk.LabelFrame(body, text="1. 來源音訊／影片與輸出字幕")
        io_lf.pack(fill="x", pady=(0, 8))

        r1 = ttk.Frame(io_lf)
        r1.pack(fill="x", padx=8, pady=(6, 4))
        ttk.Label(r1, text="來源檔案：").pack(side="left")
        ttk.Entry(r1, textvariable=self.media_path_var).pack(side="left", fill="x", expand=True, padx=(4, 6))
        ttk.Button(r1, text="選擇檔案...", command=self._choose_media).pack(side="left", padx=(0, 4))
        ttk.Button(r1, text="帶入直播頁影片", command=self._import_tab1_video).pack(side="left")

        r2 = ttk.Frame(io_lf)
        r2.pack(fill="x", padx=8, pady=(0, 6))
        ttk.Label(r2, text="輸出 SRT：").pack(side="left")
        ttk.Entry(r2, textvariable=self.out_srt_var).pack(side="left", fill="x", expand=True, padx=(4, 6))
        ttk.Button(r2, text="另存路徑...", command=self._choose_out_srt).pack(side="left")

        # 2. 歌詞純文字輸入
        txt_lf = ttk.LabelFrame(body, text="2. 貼入確定歌詞／逐字稿純文字（一行一句，將完整保留原字詞與標點）")
        txt_lf.pack(fill="both", expand=True, pady=(0, 8))

        tbar = ttk.Frame(txt_lf)
        tbar.pack(fill="x", padx=8, pady=(6, 4))
        ttk.Button(tbar, text="📄 從 .txt 檔案載入歌詞", command=self._load_lyrics_txt).pack(side="left", padx=(0, 6))
        ttk.Button(tbar, text="清空文字", command=lambda: self.lyrics_text.delete("1.0", "end")).pack(side="left")
        ttk.Label(
            tbar,
            text="提示：將延用目前字幕頁的辨識引擎、模型與語言設定；建議歌回先至第 2 頁抽純人聲再對齊更準！",
            foreground="#475569",
        ).pack(side="right")

        self.lyrics_text = scrolledtext.ScrolledText(txt_lf, height=13, wrap="word")
        self.lyrics_text.pack(fill="both", expand=True, padx=8, pady=(0, 6))

        # 3. 控制與進度
        ctrl = ttk.Frame(body)
        ctrl.pack(fill="x", pady=(0, 6))
        self.run_btn = ttk.Button(ctrl, text="★ 開始自動對齊並輸出 SRT", command=self._start_align, style="Primary.TButton")
        self.run_btn.pack(side="left", padx=(0, 6))
        self.stop_btn = ttk.Button(ctrl, text="⏹ 停止", command=self._stop_align, state="disabled", style="Danger.TButton")
        self.stop_btn.pack(side="left", padx=(0, 6))
        self.open_dir_btn = ttk.Button(ctrl, text="📂 開啟輸出資料夾", command=self._open_out_dir, state="disabled")
        self.open_dir_btn.pack(side="left", padx=(0, 6))
        self.load_sub_btn = ttk.Button(ctrl, text="🎬 載入至主頁字幕時間軸", command=self._load_to_tab1_sub, state="disabled")
        self.load_sub_btn.pack(side="left")
        ttk.Button(ctrl, text="關閉", command=self.destroy).pack(side="right")

        self.progress = ttk.Progressbar(body, mode="determinate", maximum=100)
        self.progress.pack(fill="x", pady=(0, 4))
        ttk.Label(body, textvariable=self.status_var, foreground="#334155").pack(anchor="w")

        self.bind("<Escape>", lambda _e: self.destroy() if not self._running else None)

    def _choose_media(self) -> None:
        fp = filedialog.askopenfilename(
            title="選擇要對齊歌詞的音訊或影片檔",
            filetypes=[
                ("音訊與影片", "*.mp4;*.mkv;*.mov;*.webm;*.mp3;*.wav;*.flac;*.m4a;*.ogg"),
                ("所有檔案", "*.*"),
            ],
            parent=self,
        )
        if fp:
            self.media_path_var.set(fp)
            self._auto_fill_out_srt(Path(fp))

    def _import_tab1_video(self) -> None:
        v_var = getattr(self.app, "video_var", None)
        v_str = str(v_var.get() or "").strip() if v_var is not None else ""
        if not v_str or not Path(v_str).is_file():
            messagebox.showinfo(tr_log("提示"), tr_log("第 1 頁目前尚未載入本地影片檔。"), parent=self)
            return
        self.media_path_var.set(v_str)
        self._auto_fill_out_srt(Path(v_str))

    def _choose_out_srt(self) -> None:
        fp = filedialog.asksaveasfilename(
            title="選擇輸出 SRT 字幕路徑",
            defaultextension=".srt",
            filetypes=[("SRT 字幕檔", "*.srt")],
            parent=self,
        )
        if fp:
            self.out_srt_var.set(fp)

    def _load_lyrics_txt(self) -> None:
        fp = filedialog.askopenfilename(
            title="選擇純文字歌詞檔 (.txt)",
            filetypes=[("純文字檔", "*.txt"), ("所有檔案", "*.*")],
            parent=self,
        )
        if not fp:
            return
        try:
            content = Path(fp).read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            content = Path(fp).read_text(encoding="cp950", errors="replace")
        self.lyrics_text.delete("1.0", "end")
        self.lyrics_text.insert("1.0", content)

    def _start_align(self) -> None:
        if self._running:
            return
        m_str = self.media_path_var.get().strip()
        if not m_str or not Path(m_str).is_file():
            messagebox.showwarning(tr_log("提示"), tr_log("請先選擇有效的音訊或影片檔案。"), parent=self)
            return
        lyrics = self.lyrics_text.get("1.0", "end").strip()
        if not lyrics:
            messagebox.showwarning(tr_log("提示"), tr_log("請先貼入至少一行歌詞或純文字內容。"), parent=self)
            return
        out_str = self.out_srt_var.get().strip()
        out_path = Path(out_str) if out_str else Path(m_str).with_name(f"{Path(m_str).stem}_歌詞對齊.srt")
        self.out_srt_var.set(str(out_path))

        # 在主執行緒安全取出目前字幕分頁引擎設定
        engine_lbl = self.app.srt_engine_lbl_var.get() if hasattr(self.app, "srt_engine_lbl_var") else ""
        engine_key = _resolve_asr_engine_key(engine_lbl)
        model_size = self.app.srt_model_var.get().strip() if hasattr(self.app, "srt_model_var") else "large-v3-turbo"
        lang_lbl = self.app.srt_lang_lbl_var.get() if hasattr(self.app, "srt_lang_lbl_var") else ""
        lang_code = _resolve_asr_lang_code(lang_lbl)
        ggml_cli = self.app.srt_ggml_cli_var.get().strip() if hasattr(self.app, "srt_ggml_cli_var") else ""
        ggml_model = self.app.srt_ggml_model_var.get().strip() if hasattr(self.app, "srt_ggml_model_var") else ""

        self._running = True
        self._cancel_event.clear()
        self.run_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.progress.configure(value=5)
        self.status_var.set(tr_log("正在啟動語音辨識並擷取時間戳..."))

        def _ui_log(msg: str) -> None:
            def _apply() -> None:
                if self.winfo_exists():
                    self.status_var.set(msg)
                if hasattr(self.app, "_srt_log"):
                    self.app._srt_log(msg)
            self.app.after(0, _apply)

        def _ui_prog(pct: float, msg: str) -> None:
            def _apply() -> None:
                if self.winfo_exists():
                    self.progress.configure(value=max(0.0, min(100.0, float(pct))))
                    if msg:
                        self.status_var.set(msg)
            self.app.after(0, _apply)

        def _worker() -> None:
            ok = False
            err = ""
            cnt = 0
            try:
                segs, final_p = run_forced_lyrics_alignment(
                    Path(m_str),
                    lyrics,
                    out_path,
                    engine=engine_key,
                    model_size=model_size,
                    language=lang_code,
                    ggml_cli_path=ggml_cli,
                    ggml_model_path=ggml_model,
                    cancel_event=self._cancel_event,
                    log=_ui_log,
                    progress_cb=_ui_prog,
                )
                cnt = len(segs)
                self._last_output_srt = final_p
                ok = True
            except Exception as exc:
                err = str(exc)

            def _done() -> None:
                self._running = False
                if not self.winfo_exists():
                    return
                self.run_btn.configure(state="normal")
                self.stop_btn.configure(state="disabled")
                if ok:
                    self.progress.configure(value=100)
                    self.status_var.set(tr_log(f"✅ 對齊完成！共輸出 {cnt} 句字幕：{out_path.name}"))
                    self.open_dir_btn.configure(state="normal")
                    self.load_sub_btn.configure(state="normal")
                else:
                    self.progress.configure(value=0)
                    self.status_var.set(tr_log(f"❌ 失敗／中止：{err}"))
                    if err and "取消" not in err:
                        messagebox.showerror(tr_log("對齊失敗"), err, parent=self)

            self.app.after(0, _done)

        threading.Thread(target=_worker, daemon=True).start()

    def _stop_align(self) -> None:
        self._cancel_event.set()
        self.status_var.set(tr_log("正在停止對齊作業..."))

    def _open_out_dir(self) -> None:
        if self._last_output_srt and self._last_output_srt.parent.is_dir():
            p = self._last_output_srt.parent
            if os.name == "nt":
                os.startfile(str(p))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(p)])
            else:
                subprocess.Popen(["xdg-open", str(p)])

    def _load_to_tab1_sub(self) -> None:
        if not self._last_output_srt or not self._last_output_srt.is_file():
            return
        if hasattr(self.app, "sub_var"):
            self.app.sub_var.set(str(self._last_output_srt))
        if hasattr(self.app, "notebook") and hasattr(self.app, "_vod_tab"):
            self.app.notebook.select(self.app._vod_tab)
        if hasattr(self.app, "log"):
            self.app.log(tr_log(f"[歌詞對齊] 已將對齊完成字幕載入主頁：{self._last_output_srt.name}"))
        msg = tr_log(f"✓ 已將對齊完成字幕載入第 1 頁：{self._last_output_srt.name}")
        self.status_var.set(msg)
        if hasattr(self.app, "status_var"):
            self.app.status_var.set(msg)
