"""
歌回歌曲區間自動偵測與歌單時間軸解析模組。

設計原則：
1. 零 AI 額度、純本機高速運算：透過單次 FFmpeg 降採樣串流（8kHz mono s16le）＋ NumPy 向量化特徵
   （能量占空比、短時動態穩定度、相對音量、低頻伴奏能量比）自動辨識歌回中的完整歌曲區間。
2. 若本機 `.info.json` 已附帶 YouTube 章節（chapters）或資訊欄歌單時間軸，優先採用精準時間軸，
   無時間軸時自動切換至音軌偵測。
3. 所有外部依賴（numpy / ffmpeg）皆具備防呆與優雅降級，不阻斷主程式流程。
"""

from __future__ import annotations

import json
from i18n import get_language, tr_log
import math
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, List, Optional


@dataclass
class DetectedSongSegment:
    """偵測到的單首歌曲區間"""
    start_sec: float
    end_sec: float
    title: str
    source: str  # "info_chapters" | "info_description" | "audio_auto"
    confidence: float = 0.0
    note: str = ""


_SONG_PLACEHOLDER_PREFIXES = ("歌回歌曲", "Karaoke Song", "歌枠ソング", "노래방 곡")
_SONG_TAG_PREFIXES = ("[歌曲]", "[Song]", "[歌]", "[노래]")


def _resolve_song_ui_lang(ui_language: Optional[str] = None) -> str:
    code = str(ui_language or "").strip().lower()
    if not code:
        try:
            code = str(get_language() or "").strip().lower()
        except Exception:
            code = "zh-tw"
    if code.startswith("en"):
        return "en"
    if code.startswith("ja"):
        return "ja"
    if code.startswith("ko"):
        return "ko"
    return "zh-TW"


def format_default_song_title(idx: int, ui_language: Optional[str] = None) -> str:
    lang = _resolve_song_ui_lang(ui_language)
    if lang == "en":
        return f"Karaoke Song {idx:02d}"
    if lang == "ja":
        return f"歌枠ソング {idx:02d}"
    if lang == "ko":
        return f"노래방 곡 {idx:02d}"
    return f"歌回歌曲 {idx:02d}"


def is_default_song_placeholder_title(title: str) -> bool:
    s = str(title or "").strip()
    return any(s.startswith(p) for p in _SONG_PLACEHOLDER_PREFIXES)


def format_song_source_note(kind: str, ui_language: Optional[str] = None, **kwargs: Any) -> str:
    lang = _resolve_song_ui_lang(ui_language)
    if kind == "info_chapters":
        return {
            "en": "Source: YouTube Chapters",
            "ja": "出典：YouTube チャプター",
            "ko": "출처: YouTube 챕터",
        }.get(lang, "來源：YouTube 章節時間軸")
    if kind == "info_description":
        return {
            "en": "Source: Description Setlist",
            "ja": "出典：概要欄セトリ",
            "ko": "출처: 설명란 세트리스트",
        }.get(lang, "來源：資訊欄歌單時間軸")
    if kind == "audio_auto":
        dur_m = int(kwargs.get("dur_m", 0))
        dur_s = int(kwargs.get("dur_s", 0))
        conf_pct = int(kwargs.get("conf_pct", 0))
        intro_gain = int(kwargs.get("intro_gain", 0))
        if lang == "en":
            gain_txt = f" | Intro +{intro_gain}s" if intro_gain >= 2 else ""
            return f"Auto-detected song ({dur_m}:{dur_s:02d} | Conf {conf_pct}%{gain_txt})"
        if lang == "ja":
            gain_txt = f"｜イントロ +{intro_gain}s" if intro_gain >= 2 else ""
            return f"音声自動検出曲（{dur_m}:{dur_s:02d}｜信頼度 {conf_pct}%{gain_txt}）"
        if lang == "ko":
            gain_txt = f" | 인트로 +{intro_gain}s" if intro_gain >= 2 else ""
            return f"오디오 자동 감지 곡 ({dur_m}:{dur_s:02d} | 신뢰도 {conf_pct}%{gain_txt})"
        gain_txt = f"｜前奏回溯 +{intro_gain}s" if intro_gain >= 2 else ""
        return f"音軌自動偵測歌曲（片長 {dur_m}:{dur_s:02d}｜信心 {conf_pct}%{gain_txt}）"
    return {
        "en": "Karaoke song clip",
        "ja": "歌枠ソング切り抜き",
        "ko": "노래방 곡 클립",
    }.get(lang, "歌回歌曲切片")


# 過濾 YouTube 章節／資訊欄中明顯屬於非歌曲（雜談、開場、結尾、SC）的標題
_NON_SONG_CHAPTER_KEYWORDS = (
    "開場", "開台", "待機", "雜談", "閒聊", "聊天", "談話", "互動",
    "mc", "talk", "chat", "intro", "outro", "ending", "opening",
    "結尾", "收尾", "晚安", "早安", "道別", "感謝", "sc", "superchat",
    "讀sc", "唸sc", "工商", "宣傳", "公告", "預告", "休息", "喝水",
    "中場", "過場", "降落", "ed", "op待機", "試音", "調音", "準備",
)

_TIMESTAMP_LINE_RE = re.compile(
    r"(?:^|[\s\[\(【（・\-•])(\d{1,2}:\d{2}(?::\d{2})?)(?:[\s\]\)】）\-~～:：]+)(.+?)$"
)


def _no_win_popen_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def _parse_hms_to_sec(ts: str) -> Optional[int]:
    parts = ts.strip().split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 2:
        m, s = nums
        if 0 <= s < 60 and m >= 0:
            return m * 60 + s
    elif len(nums) == 3:
        h, m, s = nums
        if 0 <= m < 60 and 0 <= s < 60 and h >= 0:
            return h * 3600 + m * 60 + s
    return None


def _is_non_song_title(title: str) -> bool:
    low = title.strip().lower()
    if not low:
        return True
    for kw in _NON_SONG_CHAPTER_KEYWORDS:
        if kw in low:
            return True
    return False


def _find_info_json_near(probe_path: Optional[Path]) -> Optional[Path]:
    if probe_path is None:
        return None
    try:
        p = Path(probe_path)
    except Exception:
        return None
    if p.is_file() and p.name.endswith(".info.json"):
        return p
    search_dir = p if p.is_dir() else p.parent
    if not search_dir.is_dir():
        return None
    if p.is_file():
        cand = p.with_suffix(".info.json")
        if cand.is_file():
            return cand
        # 處理 xxx_audio.m4a -> xxx.info.json
        stem = p.stem
        for suffix in ("_audio", "_chat"):
            if stem.endswith(suffix):
                cand2 = search_dir / f"{stem[:-len(suffix)]}.info.json"
                if cand2.is_file():
                    return cand2
    infos = sorted(search_dir.glob("*.info.json"))
    return infos[0] if infos else None


def extract_songs_from_info_json(
    probe_path: Optional[Path],
    video_duration: Optional[float] = None,
    min_song_sec: float = 75.0,
    max_song_sec: float = 540.0,
    log: Optional[Callable[[str], None]] = None,
    ui_language: Optional[str] = None,
) -> List[DetectedSongSegment]:
    """
    嘗試從 `.info.json` 讀取 YouTube 章節或資訊欄歌單時間軸。
    僅在辨識到 >= 2 首有效歌曲區間時回傳，否則回傳空清單以交由音軌自動偵測處理。
    """
    info_path = _find_info_json_near(probe_path)
    if not info_path or not info_path.is_file():
        return []
    try:
        data = json.loads(info_path.read_text(encoding="utf-8", errors="ignore"))
        if not isinstance(data, dict):
            return []
    except Exception as exc:
        if log:
            log(tr_log(f"[歌回拆歌] 讀取 .info.json 章節資料失敗（{info_path.name}）：{exc}"))
        else:
            import logging

            logging.getLogger("vtpulse").warning("[歌回拆歌] 讀取 .info.json 失敗（%s）：%s", info_path.name, exc)
        return []

    total_dur = float(video_duration or data.get("duration") or 0.0)

    # 1) 優先檢查 YouTube chapters
    chapters = data.get("chapters")
    if isinstance(chapters, list) and len(chapters) >= 2:
        segs: List[DetectedSongSegment] = []
        for ch in chapters:
            if not isinstance(ch, dict):
                continue
            title = str(ch.get("title") or "").strip()
            s_t = float(ch.get("start_time") or 0.0)
            e_t = float(ch.get("end_time") or 0.0)
            dur = e_t - s_t
            if dur < min_song_sec or dur > max_song_sec:
                continue
            if _is_non_song_title(title):
                continue
            segs.append(
                DetectedSongSegment(
                    start_sec=round(s_t, 2),
                    end_sec=round(e_t, 2),
                    title=title,
                    source="info_chapters",
                    confidence=0.98,
                    note=format_song_source_note("info_chapters", ui_language=ui_language),
                )
            )
        if len(segs) >= 2:
            if log:
                log(tr_log(f"[歌回拆歌] 從 YouTube 章節讀取到 {len(segs)} 首歌曲時間軸（免音軌掃描）。"))
            return segs

    # 2) 次選檢查資訊欄 description 時間軸
    desc = str(data.get("description") or "")
    if desc:
        entries: List[tuple[int, str]] = []
        for line in desc.splitlines():
            m = _TIMESTAMP_LINE_RE.search(line.strip())
            if not m:
                continue
            sec = _parse_hms_to_sec(m.group(1))
            label = m.group(2).strip(" -–—|:：/\\")
            if sec is not None and label:
                entries.append((sec, label))
        entries.sort(key=lambda x: x[0])
        if len(entries) >= 3:
            segs = []
            for idx, (s_sec, label) in enumerate(entries):
                if _is_non_song_title(label):
                    continue
                if idx + 1 < len(entries):
                    e_sec = float(entries[idx + 1][0])
                elif total_dur > s_sec + min_song_sec:
                    e_sec = min(total_dur, float(s_sec) + 270.0)
                else:
                    continue
                dur = e_sec - float(s_sec)
                if dur < min_song_sec or dur > max_song_sec:
                    continue
                segs.append(
                    DetectedSongSegment(
                        start_sec=round(float(s_sec), 2),
                        end_sec=round(e_sec, 2),
                        title=label,
                        source="info_description",
                        confidence=0.90,
                        note=format_song_source_note("info_description", ui_language=ui_language),
                    )
                )
            if len(segs) >= 2:
                if log:
                    log(tr_log(f"[歌回拆歌] 從資訊欄時間軸解析到 {len(segs)} 首歌曲。"))
                return segs

    return []


def _moving_average(arr: Any, window: int) -> Any:
    import numpy as np

    if window <= 1 or len(arr) == 0:
        return arr.astype(np.float32, copy=True)
    kernel = np.ones(window, dtype=np.float32) / float(window)
    pad_l = window // 2
    pad_r = window - 1 - pad_l
    padded = np.pad(arr, (pad_l, pad_r), mode="edge")
    return np.convolve(padded, kernel, mode="valid")


def _extract_segments_hysteresis(
    smooth_score: Any,
    hi_thr: float,
    lo_thr: float,
    merge_gap_sec: int,
    min_song_sec: float,
    max_song_sec: float,
    *,
    sec_db: Any = None,
    active_ratio: Any = None,
    bgm_floor_db: float = -48.0,
    bridge_max_gap_sec: int = 32,
) -> List[tuple[int, int, float]]:
    """使用雙門檻遲滯法從每秒音樂分數序列中切出候選歌曲區間，並支援安靜 Bridge／弱音間奏智能橋接"""
    import numpy as np

    n = len(smooth_score)
    if n == 0:
        return []

    raw_segs: List[tuple[int, int]] = []
    i = 0
    while i < n:
        if smooth_score[i] >= hi_thr:
            s = i
            while s > 0 and smooth_score[s - 1] >= lo_thr:
                s -= 1
            e = i
            while e + 1 < n and smooth_score[e + 1] >= lo_thr:
                e += 1
            raw_segs.append((s, e + 1))
            i = e + 1
        else:
            i += 1

    if not raw_segs:
        return []

    def _is_quiet_bridge(gap_s: int, gap_e: int) -> bool:
        """判斷兩個高能唱歌段之間的 16~32 秒低谷，是歌曲內安靜 Bridge／清唱間奏，還是真正換歌／雜談"""
        if sec_db is None or active_ratio is None or gap_e <= gap_s:
            return False
        g_db = sec_db[gap_s:gap_e]
        g_act = active_ratio[gap_s:gap_e]
        # 若中間出現 >= 4 秒連續靜音，多半是切歌空檔而非同一首歌的間奏
        silent_streak = 0
        max_silent = 0
        for v in g_db:
            if float(v) <= bgm_floor_db:
                silent_streak += 1
                if silent_streak > max_silent:
                    max_silent = silent_streak
            else:
                silent_streak = 0
        if max_silent >= 4:
            return False
        audible_ratio = float(np.mean(g_db > bgm_floor_db))
        mean_act = float(np.mean(g_act))
        # 輕伴奏／純吉他／鋼琴清唱 Bridge：持續有聲且不像說話頻繁停頓
        return audible_ratio >= 0.65 and mean_act >= 0.50

    # 合併短暫間奏／清唱停頓，以及較長的安靜 Bridge（如《春泥棒》中段吉他清彈）造成的相鄰片段
    merged: List[tuple[int, int]] = [raw_segs[0]]
    for s, e in raw_segs[1:]:
        ps, pe = merged[-1]
        gap = s - pe
        if gap <= merge_gap_sec:
            merged[-1] = (ps, max(pe, e))
        elif gap <= bridge_max_gap_sec and (max(pe, e) - ps) <= max_song_sec and _is_quiet_bridge(pe, s):
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))

    results: List[tuple[int, int, float]] = []
    for s, e in merged:
        dur = float(e - s)
        if dur < min_song_sec:
            continue
        if dur > max_song_sec:
            # 若單段過長（可能是連續串燒未停頓），仍保留但不超過上限過多（超過 15 分鐘多為全場高音量雜訊）
            if dur > max_song_sec * 1.65:
                continue
        avg_conf = float(smooth_score[s:e].mean()) if e > s else 0.0
        results.append((s, e, avg_conf))
    return results


def _refine_song_boundaries(
    core_s: int,
    core_e: int,
    *,
    sec_db: Any,
    sub_db: Any = None,
    active_ratio: Any,
    cv: Any,
    bass_score: Any,
    short_music: Any,
    bgm_floor_db: float,
    min_bound: int,
    max_bound: int,
    max_lookback_sec: int = 55,
    max_lookahead_sec: int = 35,
) -> tuple[int, int]:
    """
    從 15 秒平滑找出的核心開唱段 [core_s, core_e]，改用 1 秒解析度精準回溯「前奏 BGM 第一音」
    （含純木吉他／鋼琴等比主歌小 15~22 dB 的輕柔前奏）與往後延伸「尾奏淡出點」。
    """
    import numpy as np

    n = len(sec_db)
    lo_limit = max(0, min_bound, core_s - max_lookback_sec)
    hi_limit = min(n, max_bound, core_e + max_lookahead_sec)

    # 以該首歌曲核心段中位數音量為基準，計算輕柔前奏（木吉他／鋼琴獨奏）的動態門檻
    s_c = max(0, min(n - 1, core_s))
    e_c = max(s_c + 1, min(n, core_e))
    core_db = float(np.median(sec_db[s_c:e_c]))
    intro_floor_db = max(-50.0, min(bgm_floor_db, core_db - 22.0))

    def _is_bgm_sec(idx: int) -> bool:
        if idx < 0 or idx >= n:
            return False
        s_db = float(sec_db[idx])
        if s_db <= intro_floor_db:
            return False
        act = float(active_ratio[idx])
        c_val = float(cv[idx])
        b_sc = float(bass_score[idx])
        sm = float(short_music[idx])
        # 1) 輕柔前奏／純木吉他撥弦／鋼琴獨奏（以 100ms 相對底噪重新計算有聲占空比，不受大聲歌回拉高全場門檻影響）
        if sub_db is not None:
            soft_act = float(np.mean(sub_db[idx] > intro_floor_db))
            if soft_act >= 0.50 and c_val <= 0.85:
                return True
        # 2) 連續伴奏（占空比高且動態不像說話忽高忽低）
        if act >= 0.55 and c_val <= 0.75:
            return True
        # 3) 明顯低頻伴奏／鼓點進來
        if b_sc >= 0.30 and act >= 0.45:
            return True
        # 4) 3 秒短時綜合音樂分數已達伴奏水準
        if sm >= 0.28 and act >= 0.45:
            return True
        return False

    # 1. 往前精準回溯前奏起點（允許跨過最多 2 秒前奏小休止，遇 >=3 秒靜音空檔或斷續說話即停）
    refined_s = core_s
    miss_streak = 0
    for t in range(core_s - 1, lo_limit - 1, -1):
        if _is_bgm_sec(t):
            refined_s = t
            miss_streak = 0
        else:
            miss_streak += 1
            if miss_streak >= 3:
                break

    # 2. 往後精準延伸尾奏淡出點（允許跨過最多 2 秒尾奏停頓）
    refined_e = core_e
    miss_streak = 0
    for t in range(core_e, hi_limit):
        if _is_bgm_sec(t):
            refined_e = t + 1
            miss_streak = 0
        else:
            miss_streak += 1
            if miss_streak >= 3:
                break

    return refined_s, refined_e


def detect_songs_from_audio(
    media_path: Path,
    ffmpeg_bin: Optional[str] = None,
    min_song_sec: float = 75.0,
    max_song_sec: float = 540.0,
    merge_gap_sec: int = 16,
    pad_before_sec: float = 2.0,
    pad_after_sec: float = 2.5,
    log: Optional[Callable[[str], None]] = None,
    ui_language: Optional[str] = None,
    video_duration: Optional[float] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
) -> List[DetectedSongSegment]:
    """
    透過 FFmpeg 8kHz 單聲道串流＋NumPy 多特徵融合，自動偵測歌回影片／音訊中的所有歌曲區間。

    每秒萃取 4 項聲學特徵：
    - active_ratio：100ms 子窗格高於動態底噪的比例（唱歌為連續聲波牆，說話多停頓）
    - stability：100ms 子窗格 RMS 的平穩度（唱歌／伴奏能量包絡較連續，說話忽高忽低）
    - rel_energy：相對於全場中位數的音量抬升（開唱通常高於純講話底噪）
    - bass_ratio：60~260Hz 低頻伴奏能量佔比（伴奏樂器顯著高於純人聲說話）
    """
    if not media_path or not media_path.is_file():
        return []

    try:
        import numpy as np
    except Exception as exc:
        if log:
            log(tr_log(f"[歌回拆歌] 缺少 numpy 無法執行音軌歌曲偵測：{exc}"))
        return []

    ff = ffmpeg_bin or shutil.which("ffmpeg") or "ffmpeg"
    sr = 8000
    chunk_sec = 60  # 每次處理 60 秒（約 960KB PCM），極省記憶體且 NumPy 向量化極快
    bytes_per_sec = sr * 2
    chunk_bytes = bytes_per_sec * chunk_sec

    cmd = [
        ff,
        "-hide_banner",
        "-loglevel", "error",
        "-nostdin",
        "-i", str(media_path),
        "-vn",
        "-ac", "1",
        "-ar", str(sr),
        "-f", "s16le",
        "-",
    ]

    sec_rms_list: List[Any] = []
    sec_sub_rms_list: List[Any] = []
    sec_bass_list: List[Any] = []
    sec_mid_list: List[Any] = []

    # 預先計算 1 秒 FFT 的頻率區間索引（8000 samples -> rfft 4001 bins，每 bin = 1 Hz）
    # bass: 60~260 Hz；vocal/music mid: 260~3600 Hz
    bass_sl = slice(60, 261)
    mid_sl = slice(260, 3601)

    proc: Optional[subprocess.Popen[bytes]] = None
    total_dur = float(video_duration or 0.0)
    if total_dur <= 0.0 and progress_cb is not None:
        try:
            from media_ops import get_video_duration

            total_dur = float(get_video_duration(media_path) or 0.0)
        except Exception:
            total_dur = 0.0
    read_secs = 0
    if progress_cb:
        progress_cb(0.0, tr_log("掃描歌回音軌中..."))
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **_no_win_popen_kwargs(),
        )
        assert proc.stdout is not None
        leftover = b""
        while True:
            raw = proc.stdout.read(chunk_bytes)
            if not raw:
                break
            buf = leftover + raw
            full_secs = len(buf) // bytes_per_sec
            if full_secs <= 0:
                leftover = buf
                continue
            use_len = full_secs * bytes_per_sec
            leftover = buf[use_len:]
            read_secs += full_secs

            samples = np.frombuffer(buf[:use_len], dtype=np.int16).astype(np.float32) / 32768.0
            # reshape -> (full_secs, 8000)
            frames = samples.reshape(full_secs, sr)

            # 1) 每秒整體 RMS
            s_rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
            sec_rms_list.append(s_rms)

            # 2) 每秒切 10 格（每格 100ms = 800 samples）計算子窗格 RMS
            sub = frames.reshape(full_secs, 10, sr // 10)
            sub_rms = np.sqrt(np.mean(sub * sub, axis=2) + 1e-12)
            sec_sub_rms_list.append(sub_rms)

            # 3) FFT 頻帶能量（低頻伴奏 vs 中頻人聲樂器）
            spec = np.abs(np.fft.rfft(frames, axis=1))
            power = spec * spec
            bass_e = np.sum(power[:, bass_sl], axis=1)
            mid_e = np.sum(power[:, mid_sl], axis=1) + 1e-12
            sec_bass_list.append(bass_e)
            sec_mid_list.append(mid_e)

            if progress_cb and total_dur > 0.0:
                pct = min(98.0, (read_secs / total_dur) * 100.0)
                progress_cb(pct, tr_log(f"掃描歌回音軌中 ({read_secs}s / {int(total_dur)}s)..."))

        proc.wait(timeout=30)
        if progress_cb and sec_rms_list:
            progress_cb(100.0, tr_log("歌回音軌掃描完成"))
    except Exception as exc:
        if proc is not None:
            try:
                proc.kill()
            except Exception:
                pass
        if log:
            log(tr_log(f"[歌回拆歌] FFmpeg 音軌掃描異常：{exc}"))
        return []

    if not sec_rms_list:
        return []

    sec_rms = np.concatenate(sec_rms_list)
    sub_rms = np.concatenate(sec_sub_rms_list, axis=0)  # (N, 10)
    bass_e = np.concatenate(sec_bass_list)
    mid_e = np.concatenate(sec_mid_list)
    total_sec = len(sec_rms)
    if total_sec < int(min_song_sec):
        return []

    # 轉換為 dB 與正規化特徵（自適應全場音量）
    sec_db = 20.0 * np.log10(sec_rms + 1e-7)
    sub_db = 20.0 * np.log10(sub_rms + 1e-7)

    # 排除純靜音片段，估算主播一般「有聲」基準
    non_silent = sec_db[sec_db > -58.0]
    if len(non_silent) < 30:
        return []
    p25_db = float(np.percentile(non_silent, 25))
    p50_db = float(np.percentile(non_silent, 50))
    p85_db = float(np.percentile(non_silent, 85))
    db_span = max(4.0, p85_db - p25_db)

    # 特徵 1：100ms 占空比（高於「靜音／停頓門檻」的比例）
    active_thr_db = max(-48.0, p25_db - 4.0)
    active_ratio = np.mean(sub_db > active_thr_db, axis=1).astype(np.float32)
    # 0.55 以下像斷續說話 -> 0；0.95 以上像連續唱歌伴奏 -> 1
    active_score = np.clip((active_ratio - 0.55) / 0.40, 0.0, 1.0)

    # 特徵 2：100ms 音量包絡平穩度（1 - CV）
    sub_mean = np.mean(sub_rms, axis=1) + 1e-7
    sub_std = np.std(sub_rms, axis=1)
    cv = sub_std / sub_mean
    # 說話 CV 常 > 0.75，伴奏歌曲常在 0.15 ~ 0.48
    stability_score = np.clip((0.78 - cv) / 0.52, 0.0, 1.0)
    # 若該秒整體幾乎是靜音，平穩度不該拿高分
    stability_score = np.where(sec_db > active_thr_db, stability_score, 0.0)

    # 特徵 3：相對能量（高於全場中位數附近代表開唱／伴奏進來）
    energy_score = np.clip((sec_db - (p50_db - 1.5)) / (db_span * 0.9), 0.0, 1.0)

    # 特徵 4：低頻伴奏能量比（60~260Hz / 總能量）
    bass_ratio = bass_e / (bass_e + mid_e + 1e-12)
    br_p30 = float(np.percentile(bass_ratio[sec_db > -55.0], 30))
    br_p85 = float(np.percentile(bass_ratio[sec_db > -55.0], 85))
    br_span = max(0.06, br_p85 - br_p30)
    bass_score = np.clip((bass_ratio - br_p30) / br_span, 0.0, 1.0)
    bass_score = np.where(sec_db > active_thr_db, bass_score, 0.0)

    # 綜合每秒音樂分數
    music_score = (
        0.35 * active_score
        + 0.30 * stability_score
        + 0.20 * energy_score
        + 0.15 * bass_score
    ).astype(np.float32)

    # 15 秒平滑用於鎖定核心開唱段；3 秒短平滑用於精準回溯前奏／延伸尾奏
    smooth = _moving_average(music_score, window=15)
    short_music = _moving_average(music_score, window=3)
    bgm_floor_db = max(-52.0, p25_db - 6.0)

    # 自適應雙門檻（預設 hi=0.58, lo=0.42；若整場常駐大聲 BGM 導致過高比例命中，自動拉高門檻）
    hi_thr = 0.58
    lo_thr = 0.42
    raw_hit_ratio = float(np.mean(smooth >= hi_thr))
    if raw_hit_ratio > 0.78:
        # 整場背景音樂極大，改用高百分位切出真正「開唱」的區間
        hi_thr = float(np.percentile(smooth, 72))
        lo_thr = max(0.45, hi_thr - 0.12)
    elif raw_hit_ratio < 0.04:
        # 清唱或伴奏極輕微的歌回，稍微放寬門檻（但不低於基本防誤判下限）
        hi_thr = max(0.48, float(np.percentile(smooth, 82)))
        lo_thr = max(0.36, hi_thr - 0.12)

    segs = _extract_segments_hysteresis(
        smooth_score=smooth,
        hi_thr=hi_thr,
        lo_thr=lo_thr,
        merge_gap_sec=merge_gap_sec,
        min_song_sec=min_song_sec,
        max_song_sec=max_song_sec,
        sec_db=sec_db,
        active_ratio=active_ratio,
        bgm_floor_db=bgm_floor_db,
        bridge_max_gap_sec=32,
    )

    # 第一道防線：排除片頭／片尾「純循環待機 BGM」（貼近開頭或結尾且音量／中頻動態極度平坦無起伏）
    mid_db = 10.0 * np.log10(mid_e + 1e-12)
    filtered_segs: List[tuple[int, int, float]] = []
    for s_sec, e_sec, conf in segs:
        s_i = max(0, min(total_sec - 1, int(s_sec)))
        e_i = max(s_i + 1, min(total_sec, int(e_sec)))
        seg_db_std = float(np.std(sec_db[s_i:e_i]))
        seg_mid_std = float(np.std(mid_db[s_i:e_i]))
        # 片頭待機（直播總長 >= 10 分鐘、從前 20 秒內就開始播且音軌動態極平坦）
        if total_sec >= 600 and s_sec <= 20 and (seg_db_std < 2.8 or seg_mid_std < 2.8):
            if log:
                log(
                    tr_log(f"[歌回拆歌] 已自動排除疑似片頭待機 BGM（{s_sec // 60:02d}:{s_sec % 60:02d} ~ "
                    f"{e_sec // 60:02d}:{e_sec % 60:02d}，動態波動 {seg_db_std:.1f} dB 過於平坦）。")
                )
            continue
        # 片尾謝幕／待機（貼近全片最後 15 秒且音軌極度平坦）
        if total_sec >= 600 and e_sec >= total_sec - 15 and seg_db_std < 2.4:
            if log:
                log(
                    tr_log(f"[歌回拆歌] 已自動排除疑似片尾待機 BGM（{s_sec // 60:02d}:{s_sec % 60:02d} ~ "
                    f"{e_sec // 60:02d}:{e_sec % 60:02d}，動態波動 {seg_db_std:.1f} dB 過於平坦）。")
                )
            continue
        filtered_segs.append((s_sec, e_sec, conf))

    # 逐首進行 1 秒解析度前奏回溯＋尾奏延伸，完整包住前奏 BGM 第一音與尾韻
    out: List[DetectedSongSegment] = []
    for idx, (core_s, core_e, conf) in enumerate(filtered_segs, start=1):
        prev_bound = int(out[-1].end_sec) if out else 0
        next_bound = int(filtered_segs[idx][0]) if idx < len(filtered_segs) else total_sec
        ref_s, ref_e = _refine_song_boundaries(
            core_s,
            core_e,
            sec_db=sec_db,
            sub_db=sub_db,
            active_ratio=active_ratio,
            cv=cv,
            bass_score=bass_score,
            short_music=short_music,
            bgm_floor_db=bgm_floor_db,
            min_bound=prev_bound,
            max_bound=next_bound,
        )
        # 精準起訖點外再留乾淨氣口緩衝（預設前 2.0s、後 2.5s）
        adj_s = max(float(prev_bound), float(ref_s) - pad_before_sec)
        adj_e = min(float(total_sec), float(ref_e) + pad_after_sec)
        # 避免與前一首重疊
        if out and adj_s < out[-1].end_sec:
            mid_pt = round((out[-1].end_sec + adj_s) / 2.0, 2)
            out[-1].end_sec = mid_pt
            adj_s = mid_pt
        dur_m, dur_s = divmod(int(adj_e - adj_s), 60)
        intro_gain = max(0, int(core_s - ref_s))
        out.append(
            DetectedSongSegment(
                start_sec=round(adj_s, 2),
                end_sec=round(adj_e, 2),
                title=format_default_song_title(idx, ui_language=ui_language),
                source="audio_auto",
                confidence=round(conf, 3),
                note=format_song_source_note(
                    "audio_auto",
                    ui_language=ui_language,
                    dur_m=dur_m,
                    dur_s=dur_s,
                    conf_pct=int(round(conf * 100)),
                    intro_gain=intro_gain,
                ),
            )
        )

    if log:
        log(
            tr_log(f"[歌回拆歌] 音軌自動偵測完成（全片 {total_sec // 60}m{total_sec % 60:02d}s，"
            f"門檻 {hi_thr:.2f}/{lo_thr:.2f}）：共偵測到 {len(out)} 首歌曲。")
        )
    return out


def detect_song_segments(
    media_path: Optional[Path],
    info_probe_path: Optional[Path] = None,
    video_duration: Optional[float] = None,
    ffmpeg_bin: Optional[str] = None,
    log: Optional[Callable[[str], None]] = None,
    ui_language: Optional[str] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
) -> List[DetectedSongSegment]:
    """
    歌回歌曲區間統一入口：
    1. 優先嘗試讀取 `.info.json` 內的 YouTube 章節或資訊欄歌單（若 >= 2 首有效歌曲）
    2. 無時間軸時自動執行全片音軌歌曲區間偵測
    """
    songs = extract_songs_from_info_json(
        probe_path=info_probe_path or media_path,
        video_duration=video_duration,
        log=log,
        ui_language=ui_language,
    )
    if songs:
        if progress_cb:
            progress_cb(100.0, tr_log("已讀取歌單時間軸"))
        return songs
    if media_path is not None and media_path.is_file():
        return detect_songs_from_audio(
            media_path=media_path,
            ffmpeg_bin=ffmpeg_bin,
            log=log,
            ui_language=ui_language,
            video_duration=video_duration,
            progress_cb=progress_cb,
        )
    return []


_VIDEO_FILE_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".flv", ".ts", ".m4v"}


def grab_song_frame_jpeg(
    video_path: Optional[Path],
    sec: float,
    width: int = 1280,
    ffmpeg_bin: Optional[str] = None,
) -> Optional[bytes]:
    """
    透過 FFmpeg 在歌曲進行中擷取單張高清晰 JPEG 畫面（1280px 寬、高畫質 q=2，約 90~150KB），
    供多模態 AI 精準讀取淺色底白字或小字體的日文歌名字卡／播放器標題。
    若來源為純音訊檔或擷取失敗則回傳 None。
    """
    if video_path is None or not video_path.is_file():
        return None
    if video_path.suffix.lower() not in _VIDEO_FILE_EXTS:
        return None
    ff = ffmpeg_bin or shutil.which("ffmpeg") or "ffmpeg"
    cmd = [
        ff,
        "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-ss", f"{max(0.0, sec):.2f}",
        "-i", str(video_path),
        "-vframes", "1", "-an", "-sn",
        "-vf", f"scale=w={max(640, int(width))}:h=-2:force_original_aspect_ratio=decrease",
        "-q:v", "2",
        "-f", "image2pipe", "-vcodec", "mjpeg", "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=10, **_no_win_popen_kwargs())
        if proc.returncode == 0 and proc.stdout and len(proc.stdout) > 512:
            return proc.stdout
    except Exception:
        pass
    return None


SONG_TITLE_SYSTEM_PROMPT = """你是一個專業的 VTuber 歌回剪輯助手。你的任務是判斷每段音軌偵測區間「是否真的是主播在唱歌」，並辨識正確歌名。
每段最多會提供「2 張畫面截圖（進行中＋結束後）」與「開唱前／唱完後的報歌名逐字稿」，請嚴格遵守以下規則：

0. 【首要過濾 — 排除待機／非歌曲畫面】：
   - 如果圖 A（進行中截圖）明顯是「直播片頭待機畫面（例如 Starting Soon / Loading / 待機中 / 準備中 / 倒數計時 / 即將開始）」、「片尾謝幕待機畫面（Ending / Thanks for watching / 下次見 / 感謝收看）」、「休息／離席畫面（BRB / 休息中）」，或明顯只是純雜談 BGM 而非正在唱歌，請務必標記 `"is_song": false`，`title` 留空，並在 `source` 寫明原因（例如 `"片頭待機畫面"`、`"片尾畫面"`）。
   - 真正主播正在唱歌的片段請標記 `"is_song": true`。

1. 【主要依據 — 雙時間點畫面截圖（請嚴格依以下視覺優先級判讀）】：
   - **第一優先：獨立的「正在播放（Now Playing）」播放器主標題區**
     - 許多歌回畫面左側／角落會有音樂播放器 UI（帶有 `⏮ ⏸ ⏭` 播放控制鍵、專輯封面或進度條），其正上方／正中央顯示的單一歌名就是「當下正在唱的歌」！
     - **只要畫面有獨立的播放器當前歌名區，請直接以圖 A 該播放器主標題的歌名為準**（仔細辨認淺色背景上的細白色日文漢字，如「櫂」、「晴る」、「夕凪、某、花惑い」），不要被下方的已唱完歷史清單干擾！
   - **第二優先（僅在畫面沒有獨立播放器主標題時）：對比圖 A 與圖 B 的累計歌單清單**
     - 有些主播只放編號累計歌單（1. A / 2. B / 3. C），而且等唱完才把歌名補打上去。此時請對比圖 A（唱中）與圖 B（唱完後約 10 秒），取**圖 B 歌單最底端新出現的那一行**（或有箭頭／反白標示的那一首），切勿抄寫上方已唱過的舊歌。
   - **無法確認時請留空**：若畫面歌名欄被遮擋、模糊到無法辨認，或圖 A/B 皆未更新該首歌名，請將 `title` 留空字串 `""`（系統會自動交由副歌歌詞二次辨識），**絕對不要隨便抄歷史歌單裡的舊歌名**！

2. 【輔助依據 — 開唱前／唱完後口頭報歌名逐字稿】：
   - 用來**雙重確認**截圖上的歌名（避免看錯歌單上一首／下一首），或在畫面無字卡、字卡被遮擋、純音訊無截圖時，從主播開唱前（「下一首是 XXX」）或唱完後（「剛剛唱的是 XXX」）的口頭介紹推斷歌名。
   - 逐字稿為語音辨識結果，可能有同音錯字，請依常見動漫歌／流行歌／Vocaloid 歌名自動修正。

3. 【嚴禁編造與盲猜熱門歌】：
   - 如果是歌曲，但畫面字卡因**白字配淺色／高光底、字體過小、只有單一筆畫複雜漢字而無法 100% 看清每個字**，且逐字稿也沒明確報出歌名，請務必將 `"is_song": true` 且 `title` 留空字串 `""`！
   - **絕對禁止**因為直播標題寫了特定歌手專場（例如ヨルシカ／Yorushika、米津玄師、Ado 等）就自行猜測該歌手最紅的代表作（例如亂猜「言って。」、「Lemon」）來填空！留空後系統會自動啟動副歌歌詞二次辨識，寧可留空也絕不猜錯。

請務必只回傳純 JSON 陣列（不要加 markdown 圍欄），格式如下（`confidence` 填 `"high"` 或 `"low"`；`frames_consistent` 填 `true` 或 `false`，僅當「圖 A 唱中」與「圖 B 唱完」兩張圖皆清楚呈現且讀到完全一致的同一歌名時才填 `true`，否則填 `false`）：
[
  {"index": 1, "is_song": false, "title": "", "source": "片頭待機畫面", "confidence": "high", "frames_consistent": true},
  {"index": 2, "is_song": true, "title": "紅蓮華", "source": "畫面字卡", "confidence": "high", "frames_consistent": true},
  {"index": 3, "is_song": true, "title": "櫂", "source": "畫面字卡", "confidence": "low", "frames_consistent": false},
  {"index": 4, "is_song": true, "title": "", "source": "無法辨識", "confidence": "low", "frames_consistent": false}
]"""


def _parse_song_title_json(raw_text: str) -> dict[int, tuple[bool, str, str]]:
    """從 AI 回傳文字解析 {index: (is_song, title, source)}（附帶 [低信心]／[雙圖不一致] 標記供二次覆核判斷）"""
    txt = str(raw_text or "").strip()
    if not txt:
        return {}
    # 剝除可能的 ```json ... ``` 圍欄
    m = re.search(r"\[[\s\S]*\]", txt)
    if m:
        txt = m.group(0)
    try:
        arr = json.loads(txt)
    except Exception:
        return {}
    if not isinstance(arr, list):
        return {}
    out: dict[int, tuple[bool, str, str]] = {}
    for item in arr:
        if not isinstance(item, dict):
            continue
        try:
            idx = int(item.get("index", 0))
        except Exception:
            continue
        if idx <= 0:
            continue
        is_song_raw = item.get("is_song", True)
        is_song = bool(is_song_raw) if isinstance(is_song_raw, bool) else str(is_song_raw).strip().lower() not in ("false", "0", "no")
        title = str(item.get("title") or "").strip()
        src = str(item.get("source") or "").strip() or "AI 辨識"
        conf = str(item.get("confidence") or "high").strip().lower()
        fc_raw = item.get("frames_consistent", True)
        frames_consistent = (
            bool(fc_raw)
            if isinstance(fc_raw, bool)
            else str(fc_raw).strip().lower() not in ("false", "0", "no")
        )
        if not is_song:
            out[idx] = (False, "", src or "非歌曲／待機畫面")
            continue
        if title:
            # 清理多餘前綴與換行
            title = re.sub(r"[\r\n]+", " ", title).strip()
            for _pfx in _SONG_TAG_PREFIXES:
                if title.startswith(_pfx):
                    title = title[len(_pfx):].strip()
                    break
            if title and not is_default_song_placeholder_title(title):
                if conf == "low" and "[低信心]" not in src:
                    src = f"{src}[低信心]"
                if not frames_consistent and "[雙圖不一致]" not in src:
                    src = f"{src}[雙圖不一致]"
                out[idx] = (True, title[:55], src)
    return out


def identify_song_titles_batch(
    items: List[dict[str, Any]],
    *,
    vod_title: str = "",
    streamer_memory_prompt: str = "",
    provider: str = "gemini",
    api_key: str = "",
    base_url: str = "",
    model_order: Optional[List[str]] = None,
    timeout_sec: int = 60,
    batch_size: int = 4,
    log: Optional[Callable[[str], None]] = None,
) -> dict[int, tuple[bool, str, str]]:
    """
    批次辨識歌曲名稱與過濾待機／非歌曲畫面（1 為主：唱中＋唱完後雙截圖；3 為輔：開唱前＋唱完後報歌名逐字稿）。
    items 每筆格式：
      {"index": int, "start_label": str, "end_label": str,
       "jpeg": Optional[bytes], "post_jpeg": Optional[bytes],
       "pre_transcript": str, "post_transcript": str}
    回傳：{index: (is_song, title, source_label)}
    """
    if not items:
        return {}
    from llm_client import (
        LLM_PROVIDER_GEMINI,
        LLM_PROVIDER_OPENAI,
        assert_local_only_allowed,
        is_local_only_privacy_enabled,
    )

    provider_key = (provider or LLM_PROVIDER_GEMINI).strip().lower()
    use_openai = provider_key in ("openai", "openai_compat", "ollama", LLM_PROVIDER_OPENAI)
    if not use_openai and not api_key:
        return {}

    models = [m for m in (model_order or []) if str(m).strip()]
    if not models:
        models = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"] if not use_openai else ["gpt-4o-mini"]

    if is_local_only_privacy_enabled():
        safe_models: List[str] = []
        for m_name in models:
            try:
                assert_local_only_allowed(
                    LLM_PROVIDER_OPENAI if use_openai else LLM_PROVIDER_GEMINI,
                    base_url=base_url,
                    model_name=m_name,
                )
                safe_models.append(m_name)
            except Exception:
                continue
        if not safe_models:
            assert_local_only_allowed(
                LLM_PROVIDER_OPENAI if use_openai else LLM_PROVIDER_GEMINI,
                base_url=base_url,
                model_name=models[0],
            )
        models = safe_models

    results: dict[int, tuple[bool, str, str]] = {}
    eff_batch = max(1, min(6, int(batch_size)))
    chunks = [items[i : i + eff_batch] for i in range(0, len(items), eff_batch)]

    for c_no, chunk in enumerate(chunks, start=1):
        batch_hint = f"（第 {c_no}/{len(chunks)} 批，{len(chunk)} 首）" if len(chunks) > 1 else f"（共 {len(chunk)} 首）"
        prev_titles = [
            f"#{k} {v[1]}"
            for k, v in sorted(results.items())
            if v[0] and v[1]
        ]
        prev_titles_line = (
            "【本場先前已唱過的歌單（若畫面為累計歌單，請勿重複抄寫這些舊歌）】：\n"
            + "、".join(prev_titles)
            if prev_titles
            else ""
        )
        if use_openai:
            import base64
            import urllib.request

            content_parts: List[dict[str, Any]] = []
            if vod_title.strip():
                content_parts.append({"type": "text", "text": f"【直播標題】：{vod_title.strip()}"})
            if streamer_memory_prompt and streamer_memory_prompt.strip():
                content_parts.append({"type": "text", "text": streamer_memory_prompt.strip()})
            if prev_titles_line:
                content_parts.append({"type": "text", "text": prev_titles_line})
            for it in chunk:
                idx = int(it["index"])
                pre_txt = str(it.get("pre_transcript") or "").strip() or "（無）"
                post_txt = str(it.get("post_transcript") or "").strip() or "（無）"
                content_parts.append({
                    "type": "text",
                    "text": (
                        f"=== 歌曲 #{idx}（{it.get('start_label', '')} ~ {it.get('end_label', '')}）===\n"
                        f"【開唱前報歌名逐字稿】：{pre_txt}\n"
                        f"【唱完後報歌名逐字稿】：{post_txt}"
                    ),
                })
                jpg = it.get("jpeg")
                if isinstance(jpg, (bytes, bytearray)) and len(jpg) > 0:
                    b64 = base64.b64encode(bytes(jpg)).decode("ascii")
                    content_parts.append({"type": "text", "text": f"（歌曲 #{idx} 圖 A：歌曲進行中截圖）"})
                    content_parts.append({
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                    })
                post_jpg = it.get("post_jpeg")
                if isinstance(post_jpg, (bytes, bytearray)) and len(post_jpg) > 0:
                    b64_p = base64.b64encode(bytes(post_jpg)).decode("ascii")
                    content_parts.append({"type": "text", "text": f"（歌曲 #{idx} 圖 B：唱完後補打歌單截圖）"})
                    content_parts.append({
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{b64_p}"},
                    })

            url = base_url.rstrip("/") + "/chat/completions"
            headers = {"Content-Type": "application/json"}
            if api_key.strip():
                headers["Authorization"] = f"Bearer {api_key.strip()}"

            for m_name in models[:4]:
                try:
                    assert_local_only_allowed(
                        LLM_PROVIDER_OPENAI,
                        base_url=base_url,
                        model_name=m_name,
                    )
                    if log:
                        log(tr_log(f"[歌名辨識] 呼叫 {m_name}{batch_hint}..."))
                    payload = {
                        "model": m_name,
                        "temperature": 0.1,
                        "messages": [
                            {"role": "system", "content": SONG_TITLE_SYSTEM_PROMPT},
                            {"role": "user", "content": content_parts},
                        ],
                    }
                    req = urllib.request.Request(
                        url,
                        data=json.dumps(payload).encode("utf-8"),
                        headers=headers,
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=max(20, int(timeout_sec))) as resp:
                        body = json.loads(resp.read().decode("utf-8", errors="ignore"))
                    msg = (((body.get("choices") or [{}])[0]).get("message") or {}).get("content") or ""
                    parsed = _parse_song_title_json(str(msg))
                    results.update(parsed)
                    break
                except Exception as exc:
                    if log:
                        log(tr_log(f"[歌名辨識] 模型 {m_name} 失敗（{str(exc)[:80]}），嘗試下一個..."))
                    continue
        else:
            try:
                from google import genai
                from google.genai import types as genai_types
            except Exception as exc:
                if log:
                    log(tr_log(f"[歌名辨識] 缺少 google-genai 套件，跳過自動命名：{exc}"))
                return results

            import concurrent.futures
            import time

            assert_local_only_allowed(LLM_PROVIDER_GEMINI, model_name=models[0])
            client = genai.Client(api_key=api_key)
            parts: List[Any] = []
            if vod_title.strip():
                parts.append(f"【直播標題】：{vod_title.strip()}\n")
            if streamer_memory_prompt and streamer_memory_prompt.strip():
                parts.append(streamer_memory_prompt.strip() + "\n")
            if prev_titles_line:
                parts.append(prev_titles_line + "\n")
            for it in chunk:
                idx = int(it["index"])
                pre_txt = str(it.get("pre_transcript") or "").strip() or "（無）"
                post_txt = str(it.get("post_transcript") or "").strip() or "（無）"
                parts.append(
                    f"\n=== 歌曲 #{idx}（{it.get('start_label', '')} ~ {it.get('end_label', '')}）===\n"
                    f"【開唱前報歌名逐字稿】：{pre_txt}\n"
                    f"【唱完後報歌名逐字稿】：{post_txt}\n"
                )
                jpg = it.get("jpeg")
                if isinstance(jpg, (bytes, bytearray)) and len(jpg) > 0:
                    parts.append(f"【歌曲 #{idx} 圖 A：歌曲進行中截圖】：")
                    parts.append(genai_types.Part.from_bytes(data=bytes(jpg), mime_type="image/jpeg"))
                post_jpg = it.get("post_jpeg")
                if isinstance(post_jpg, (bytes, bytearray)) and len(post_jpg) > 0:
                    parts.append(f"【歌曲 #{idx} 圖 B：唱完後約 10 秒截圖（對比是否補打歌名）】：")
                    parts.append(genai_types.Part.from_bytes(data=bytes(post_jpg), mime_type="image/jpeg"))

            for m_idx, m_name in enumerate(models[:6]):
                max_att = 2 if m_idx < 2 else 1
                ok = False
                for att in range(1, max_att + 1):
                    try:
                        if log:
                            retry_s = "（503 退避重試）" if att > 1 else ""
                            log(tr_log(f"[歌名辨識] 呼叫 {m_name}{batch_hint}{retry_s}..."))

                        def _do_call(tm: str = m_name) -> str:
                            is_gemma = tm.lower().startswith("gemma")
                            if is_gemma:
                                resp = client.models.generate_content(
                                    model=tm,
                                    contents=[SONG_TITLE_SYSTEM_PROMPT] + parts,
                                    config=genai_types.GenerateContentConfig(temperature=0.1),
                                )
                            else:
                                resp = client.models.generate_content(
                                    model=tm,
                                    contents=parts,
                                    config=genai_types.GenerateContentConfig(
                                        system_instruction=SONG_TITLE_SYSTEM_PROMPT,
                                        response_mime_type="application/json",
                                        temperature=0.1,
                                    ),
                                )
                            return str(resp.text or "") if resp is not None else ""

                        ex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
                        fut = ex.submit(_do_call)
                        try:
                            raw_txt = fut.result(timeout=max(20, int(timeout_sec)))
                        finally:
                            ex.shutdown(wait=False)

                        parsed = _parse_song_title_json(raw_txt)
                        results.update(parsed)
                        ok = True
                        break
                    except Exception as exc:
                        err_s = str(exc)
                        is_503 = ("503" in err_s) or ("UNAVAILABLE" in err_s) or ("429" in err_s)
                        if is_503 and att < max_att:
                            time.sleep(2.5)
                            continue
                        if log:
                            log(tr_log(f"[歌名辨識] 模型 {m_name} 失敗（{err_s[:80]}），切換下一個..."))
                        break
                if ok:
                    break

    return results


SONG_LYRICS_FALLBACK_PROMPT = """你是一個專業的 VTuber 歌回歌名辨識與覆核助手。
這些歌曲在第一輪「畫面字卡」辨識中沒有抓到歌名，或是因畫面淺底白字模糊／重複歌名而需要透過「中段副歌約 25 秒的真實語音辨識歌詞」進行覆核糾正。

請遵守以下規則：
1. **以真實副歌歌詞為最高依據**：歌詞來自本機語音辨識（可能含少量同音錯字，如日文「甲斐／貝」實際為「櫂」、「越えて」實際為「漕いで」），請結合常見華語流行歌、日文動漫歌、ヨルシカ/Yorushika、Vocaloid、英文金曲辨識出**真正唱的那首正式原歌名**（切勿把單句歌詞當成歌名！）。
2. **精準覆核第一輪畫面暫判**：
   - 若【第一輪畫面暫判】明顯與副歌歌詞不符，或只是模糊誤認字（例如把「櫂」看成「檣／左右／言って」），請直接修正為副歌歌詞對應的正確正式歌名！
   - 若【第一輪畫面暫判】本身已經是正確正式歌名、且與副歌歌詞吻合（例如《夕凪、某、花惑い》的歌詞包含「夏を待つ」），請**保留第一輪正式歌名**，不要改寫成其中一句歌詞。
3. **遇到語音幻覺時勿亂猜**：若歌詞逐字稿只是「字幕視聴ありがとうございました」等明顯語音辨識幻覺或空字串，請將 `title` 留空字串 `""`（系統會安全保留原本的畫面辨識結果）。

請務必只回傳純 JSON 陣列（不要加 markdown 圍欄），格式如下：
[
  {"index": 3, "is_song": true, "title": "櫂", "source": "副歌歌詞覆核"},
  {"index": 7, "is_song": true, "title": "", "source": "無法辨識"}
]"""


def identify_song_titles_by_lyrics_batch(
    items: List[dict[str, Any]],
    *,
    vod_title: str = "",
    streamer_memory_prompt: str = "",
    provider: str = "gemini",
    api_key: str = "",
    base_url: str = "",
    model_order: Optional[List[str]] = None,
    timeout_sec: int = 45,
    log: Optional[Callable[[str], None]] = None,
) -> dict[int, tuple[bool, str, str]]:
    """
    第二輪按需補救（純文字、極低 Token）：僅對第一輪畫面未抓到歌名的少數歌曲，
    送出主歌／副歌 25 秒歌詞逐字稿請 AI 單次批次辨識歌名，絕不重傳圖片。
    """
    if not items:
        return {}
    from llm_client import (
        LLM_PROVIDER_GEMINI,
        LLM_PROVIDER_OPENAI,
        assert_local_only_allowed,
        is_local_only_privacy_enabled,
    )

    provider_key = (provider or LLM_PROVIDER_GEMINI).strip().lower()
    use_openai = provider_key in ("openai", "openai_compat", "ollama", LLM_PROVIDER_OPENAI)
    if not use_openai and not api_key:
        return {}

    models = [m for m in (model_order or []) if str(m).strip()]
    if not models:
        models = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"] if not use_openai else ["gpt-4o-mini"]

    if is_local_only_privacy_enabled():
        safe_models: List[str] = []
        for m_name in models:
            try:
                assert_local_only_allowed(
                    LLM_PROVIDER_OPENAI if use_openai else LLM_PROVIDER_GEMINI,
                    base_url=base_url,
                    model_name=m_name,
                )
                safe_models.append(m_name)
            except Exception:
                continue
        if not safe_models:
            assert_local_only_allowed(
                LLM_PROVIDER_OPENAI if use_openai else LLM_PROVIDER_GEMINI,
                base_url=base_url,
                model_name=models[0],
            )
        models = safe_models

    lines: List[str] = []
    if vod_title.strip():
        lines.append(f"【直播標題】：{vod_title.strip()}")
    if streamer_memory_prompt and streamer_memory_prompt.strip():
        lines.append(streamer_memory_prompt.strip())
    for it in items:
        idx = int(it["index"])
        lyrics = str(it.get("lyrics_transcript") or "").strip() or "（無）"
        pre_t = str(it.get("pre_transcript") or "").strip() or "（無）"
        post_t = str(it.get("post_transcript") or "").strip() or "（無）"
        first_t = str(it.get("first_round_title") or "").strip()
        first_line = f"【第一輪畫面暫判（可能看錯，請以副歌歌詞為準覆核）】：{first_t}\n" if first_t else ""
        lines.append(
            f"\n=== 歌曲 #{idx}（{it.get('start_label', '')} ~ {it.get('end_label', '')}）===\n"
            f"{first_line}"
            f"【副歌／中段歌詞逐字稿】：{lyrics}\n"
            f"【開唱前報歌名】：{pre_t}\n"
            f"【唱完後報歌名】：{post_t}"
        )
    user_text = "\n".join(lines)

    if use_openai:
        import urllib.request

        url = base_url.rstrip("/") + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        if api_key.strip():
            headers["Authorization"] = f"Bearer {api_key.strip()}"
        for m_name in models[:4]:
            try:
                assert_local_only_allowed(
                    LLM_PROVIDER_OPENAI,
                    base_url=base_url,
                    model_name=m_name,
                )
                if log:
                    log(tr_log(f"[歌詞補救] 呼叫 {m_name}（單次純文字補救 {len(items)} 首）..."))
                payload = {
                    "model": m_name,
                    "temperature": 0.1,
                    "messages": [
                        {"role": "system", "content": SONG_LYRICS_FALLBACK_PROMPT},
                        {"role": "user", "content": user_text},
                    ],
                }
                req = urllib.request.Request(
                    url,
                    data=json.dumps(payload).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=max(20, int(timeout_sec))) as resp:
                    body = json.loads(resp.read().decode("utf-8", errors="ignore"))
                msg = (((body.get("choices") or [{}])[0]).get("message") or {}).get("content") or ""
                return _parse_song_title_json(str(msg))
            except Exception as exc:
                if log:
                    log(tr_log(f"[歌詞補救] 模型 {m_name} 失敗（{str(exc)[:80]}），嘗試下一個..."))
                continue
        return {}

    try:
        from google import genai
        from google.genai import types as genai_types
    except Exception:
        return {}

    import concurrent.futures

    assert_local_only_allowed(LLM_PROVIDER_GEMINI, model_name=models[0])
    client = genai.Client(api_key=api_key)
    for m_name in models[:5]:
        try:
            if log:
                log(tr_log(f"[歌詞補救] 呼叫 {m_name}（單次純文字補救 {len(items)} 首）..."))

            def _do_call(tm: str = m_name) -> str:
                is_gemma = tm.lower().startswith("gemma")
                if is_gemma:
                    resp = client.models.generate_content(
                        model=tm,
                        contents=[SONG_LYRICS_FALLBACK_PROMPT, user_text],
                        config=genai_types.GenerateContentConfig(temperature=0.1),
                    )
                else:
                    resp = client.models.generate_content(
                        model=tm,
                        contents=[user_text],
                        config=genai_types.GenerateContentConfig(
                            system_instruction=SONG_LYRICS_FALLBACK_PROMPT,
                            response_mime_type="application/json",
                            temperature=0.1,
                        ),
                    )
                return str(resp.text or "") if resp is not None else ""

            ex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            fut = ex.submit(_do_call)
            try:
                raw_txt = fut.result(timeout=max(20, int(timeout_sec)))
            finally:
                ex.shutdown(wait=False)
            return _parse_song_title_json(raw_txt)
        except Exception as exc:
            if log:
                log(tr_log(f"[歌詞補救] 模型 {m_name} 失敗（{str(exc)[:80]}），切換下一個..."))
            continue
    return {}
