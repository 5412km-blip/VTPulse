"""
nle_export.py - NLE 時間軸無損匯出模組（DaVinci Resolve / FCP 的 FCPXML 1.9 與 Premiere / 通用 CMX 3600 EDL）。
"""

from __future__ import annotations

import json
from i18n import tr_log
import os
import re
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, List, Optional

from bot import format_seconds


def compute_clip_bounds(
    clip: Any,
    global_offset_sec: float = 0.0,
    padding_sec: float = 0.0,
    video_duration: Optional[float] = None,
    max_clip_sec: float = 600.0,
) -> tuple[float, float]:
    """計算套用微調、疊算與片長防呆後的實際切片區間 (final_start, final_end)"""
    raw_start = min(clip.start_time, clip.end_time)
    raw_end = max(clip.start_time, clip.end_time)

    final_start = max(0.0, raw_start + global_offset_sec - padding_sec)
    final_end = max(final_start + 5.0, raw_end + global_offset_sec + padding_sec)

    # 防止 AI 吐出異常超長區間（預設上限 10 分鐘）
    if final_end - final_start > max_clip_sec:
        final_end = final_start + max_clip_sec

    # 防止超出影片實際總長度
    if video_duration is not None and video_duration > 0:
        final_start = min(final_start, max(0.0, video_duration - 1.0))
        final_end = min(final_end, video_duration)
        if final_end <= final_start:
            raise ValueError(tr_log(f"切片時間超出影片長度（{final_start:.1f}s ~ {final_end:.1f}s / 總長 {video_duration:.1f}s）"))

    return final_start, final_end


def build_clip_comment(clip: Any, ui_language: Optional[str] = None) -> str:
    """組合寫入 MP4 影片註解（Windows 詳細資料／剪輯軟體皆可檢視）的前因與爆點摘要（隨語系輸出）"""
    from models import format_clip_comment_localized
    return format_clip_comment_localized(clip, ui_language=ui_language)

def read_video_range_offset_sec(video_path: Path) -> float:
    """讀取局部下載影片同目錄 .info.json 記錄的實際起點偏移秒數（與彈幕／字幕／防重跑標記共用同一值）"""
    try:
        cand = video_path.with_suffix(".info.json")
        if not cand.is_file():
            infos = sorted(video_path.parent.glob("*.info.json"))
            cand = infos[0] if infos else Path()
        if cand.is_file():
            data = json.loads(cand.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(data, dict) and data.get("_range_offset_sec") is not None:
                return round(max(0.0, float(data["_range_offset_sec"])), 3)
    except Exception:
        pass
    return 0.0


def probe_video_stream_info(video_path: Path) -> dict[str, Any]:
    """透過 ffprobe 一次取得影片長度、解析度與幀率，供 NLE 時間軸匯出對齊影格"""
    info: dict[str, Any] = {
        "duration": 0.0,
        "width": 1920,
        "height": 1080,
        "fps_num": 30,
        "fps_den": 1,
    }
    try:
        try:
            from bot import get_ffprobe_bin
            ffprobe_bin = get_ffprobe_bin()
        except Exception:
            ffprobe_bin = "ffprobe"
        c_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        proc = subprocess.run(
            [
                ffprobe_bin,
                "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=width,height,r_frame_rate,avg_frame_rate:format=duration",
                "-of", "json",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=c_flags,
        )
        data = json.loads(proc.stdout or "{}")
        dur = float(data.get("format", {}).get("duration") or 0.0)
        if dur > 0:
            info["duration"] = dur
        streams = data.get("streams") or []
        if streams:
            st = streams[0]
            w = int(st.get("width") or 0)
            h = int(st.get("height") or 0)
            if w > 0 and h > 0:
                info["width"] = w
                info["height"] = h
            rate_str = str(st.get("avg_frame_rate") or st.get("r_frame_rate") or "")
            if "/" in rate_str:
                num_s, den_s = rate_str.split("/", 1)
                num, den = int(num_s), int(den_s)
                if num > 0 and den > 0 and (num / den) <= 240.0:
                    info["fps_num"] = num
                    info["fps_den"] = den
    except Exception:
        pass
    return info


def _sec_to_fcpxml_rational(sec: float, fps_num: int, fps_den: int) -> str:
    """將秒數對齊至影格邊界，轉為 FCPXML 有理數時間字串（如 1800/30s）"""
    fps = fps_num / max(1, fps_den)
    frames = max(0, int(round(max(0.0, sec) * fps)))
    return f"{frames * fps_den}/{fps_num}s"


def _sec_to_smpte(sec: float, fps: float) -> str:
    """將秒數轉為 CMX 3600 EDL 標準 HH:MM:SS:FF 時間碼"""
    fps_int = max(1, int(round(fps)))
    total_frames = max(0, int(round(max(0.0, sec) * fps_int)))
    ff = total_frames % fps_int
    total_sec = total_frames // fps_int
    ss = total_sec % 60
    mm = (total_sec // 60) % 60
    hh = total_sec // 3600
    return f"{hh:02d}:{mm:02d}:{ss:02d}:{ff:02d}"


def export_clips_to_fcpxml(
    video_path: Path,
    clips: List[Any],
    output_path: Path,
    global_offset_sec: float = 0.0,
    padding_sec: float = 0.0,
    project_name: str = "",
) -> Path:
    """
    將勾選的精華片段匯出為標準 FCPXML 1.9 時間軸（DaVinci Resolve / Final Cut Pro / Premiere 通用），
    直接指向原始直播影片並於爆點處自動加上 Marker 與前因／爆點註解，零轉檔無損接軌後製。
    """
    selected = [c for c in clips if c.selected]
    if not selected:
        raise ValueError(tr_log("沒有已勾選的精華片段可匯出時間軸。"))

    info = probe_video_stream_info(video_path)
    fps_num = int(info["fps_num"])
    fps_den = int(info["fps_den"])
    fps = fps_num / max(1, fps_den)
    width = int(info["width"])
    height = int(info["height"])
    vid_dur = float(info["duration"])
    if vid_dur <= 0:
        vid_dur = max(c.end_time for c in selected) + 10.0

    abs_video = video_path.resolve()
    media_uri = abs_video.as_uri()
    proj_title = (project_name or video_path.stem or "VTuber_Highlights").strip()
    range_offset_sec = read_video_range_offset_sec(video_path)

    fcpxml = ET.Element("fcpxml", version="1.9")
    resources = ET.SubElement(fcpxml, "resources")
    ET.SubElement(
        resources,
        "format",
        id="r1",
        name=f"FFVideoFormat{height}p{int(round(fps))}",
        frameDuration=f"{fps_den}/{fps_num}s",
        width=str(width),
        height=str(height),
    )
    asset = ET.SubElement(
        resources,
        "asset",
        id="r2",
        name=abs_video.name,
        start="0s",
        duration=_sec_to_fcpxml_rational(vid_dur, fps_num, fps_den),
        hasVideo="1",
        hasAudio="1",
        format="r1",
        audioSources="1",
        audioChannels="2",
    )
    ET.SubElement(asset, "media-rep", kind="original-media", src=media_uri)

    library = ET.SubElement(fcpxml, "library")
    event = ET.SubElement(library, "event", name=proj_title)
    project = ET.SubElement(event, "project", name=proj_title)
    sequence = ET.SubElement(
        project,
        "sequence",
        format="r1",
        tcStart="0s",
        tcFormat="NDF",
        audioLayout="stereo",
        audioRate="48k",
    )
    spine = ET.SubElement(sequence, "spine")

    timeline_cursor_frames = 0
    for idx, clip in enumerate(selected, start=1):
        eff_offset = 0.0 if clip.manual_trimmed else global_offset_sec
        eff_padding = 0.0 if clip.manual_trimmed else padding_sec
        s_sec, e_sec = compute_clip_bounds(
            clip=clip,
            global_offset_sec=eff_offset,
            padding_sec=eff_padding,
            video_duration=vid_dur if info["duration"] > 0 else None,
        )
        start_frames = max(0, int(round(s_sec * fps)))
        dur_frames = max(1, int(round((e_sec - s_sec) * fps)))
        clip_name = f"{idx:02d}_{clip.title.strip()}"
        ac = ET.SubElement(
            spine,
            "asset-clip",
            ref="r2",
            name=clip_name,
            offset=f"{timeline_cursor_frames * fps_den}/{fps_num}s",
            start=f"{start_frames * fps_den}/{fps_num}s",
            duration=f"{dur_frames * fps_den}/{fps_num}s",
            format="r1",
            tcFormat="NDF",
        )
        comment_text = build_clip_comment(clip)
        if range_offset_sec > 0.0:
            orig_span = f"原片對應時間：{format_seconds(int(s_sec + range_offset_sec))}~{format_seconds(int(e_sec + range_offset_sec))}（實際起點偏移 {range_offset_sec:.3f}s）"
            comment_text = f"{comment_text}｜{orig_span}" if comment_text else orig_span
        if comment_text:
            note_el = ET.SubElement(ac, "note")
            note_el.text = comment_text
        # 在爆點秒數處加上 Marker，方便剪輯師進 Resolve/FCP 一眼定位笑點
        if s_sec <= float(clip.peak_sec) <= e_sec:
            peak_frames = int(round(float(clip.peak_sec) * fps))
            ET.SubElement(
                ac,
                "marker",
                start=f"{peak_frames * fps_den}/{fps_num}s",
                duration=f"{fps_den}/{fps_num}s",
                value=clip.punchline.strip() or f"爆點 ({format_seconds(clip.peak_sec)})",
            )
        timeline_cursor_frames += dur_frames

    sequence.set("duration", f"{timeline_cursor_frames * fps_den}/{fps_num}s")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    xml_bytes = ET.tostring(fcpxml, encoding="utf-8", xml_declaration=False)
    header = '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n'
    output_path.write_text(header + xml_bytes.decode("utf-8"), encoding="utf-8")
    return output_path


def export_clips_to_edl(
    video_path: Path,
    clips: List[Any],
    output_path: Path,
    global_offset_sec: float = 0.0,
    padding_sec: float = 0.0,
    title: str = "",
) -> Path:
    """
    將勾選的精華片段匯出為 CMX 3600 EDL 時間軸（Premiere Pro / DaVinci Resolve / 剪映專業版通用）。
    """
    selected = [c for c in clips if c.selected]
    if not selected:
        raise ValueError(tr_log("沒有已勾選的精華片段可匯出時間軸。"))

    info = probe_video_stream_info(video_path)
    fps = int(info["fps_num"]) / max(1, int(info["fps_den"]))
    vid_dur = float(info["duration"]) if info["duration"] > 0 else None

    edl_title = re.sub(r"[\r\n]+", " ", (title or video_path.stem or "VTUBER_CLIPS")).strip()[:60]
    range_offset_sec = read_video_range_offset_sec(video_path)
    lines: List[str] = [
        f"TITLE: {edl_title}",
        "FCM: NON-DROP FRAME",
    ]
    if range_offset_sec > 0.0:
        lines.append(f"* RANGE_OFFSET_SEC: {range_offset_sec:.3f}")
    lines.append("")
    rec_cursor = 0.0
    for idx, clip in enumerate(selected, start=1):
        eff_offset = 0.0 if clip.manual_trimmed else global_offset_sec
        eff_padding = 0.0 if clip.manual_trimmed else padding_sec
        s_sec, e_sec = compute_clip_bounds(
            clip=clip,
            global_offset_sec=eff_offset,
            padding_sec=eff_padding,
            video_duration=vid_dur,
        )
        dur = max(1.0, e_sec - s_sec)
        src_in = _sec_to_smpte(s_sec, fps)
        src_out = _sec_to_smpte(e_sec, fps)
        rec_in = _sec_to_smpte(rec_cursor, fps)
        rec_out = _sec_to_smpte(rec_cursor + dur, fps)
        rec_cursor += dur

        lines.append(f"{idx:03d}  AX       AA/V  C        {src_in} {src_out} {rec_in} {rec_out}")
        lines.append(f"* FROM CLIP NAME: {video_path.name}")
        comment = build_clip_comment(clip)
        clip_label = f"{idx:02d}_{clip.title.strip()}"
        lines.append(f"* COMMENT: {clip_label}" + (f" | {comment}" if comment else ""))
        lines.append("")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(lines), encoding="utf-8")
    return output_path
