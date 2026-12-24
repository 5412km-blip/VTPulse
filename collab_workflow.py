"""Collaboration download and timeline assembly."""
from pathlib import Path
from live_scheduler import (
    build_collab_highlight_stem, compute_collab_member_offset, ensure_collab_dir,
    map_anchor_ranges_to_member, write_collab_manifest,
)
from bot import download_collab_highlight, DownloadCancelledError, LiveRangeBlockedError


def download_collab_ranges(manager, project, base_dir, *, local_only=False,
                           cancel_token=None, browser=None, progress=None):
    if local_only:
        raise ValueError("Local-only mode is enabled")
    members = manager.list_project_items(project.id)
    anchor = next((m for m in members if m.id == project.anchor_item_id), None)
    if anchor is None:
        raise ValueError("Anchor required")
    directory = ensure_collab_dir(project, base_dir)
    results = []
    for member in members:
        if member.id == anchor.id or member.capture_strategy != "vod_highlights":
            continue
        offset, source = compute_collab_member_offset(anchor, member)
        if source == "unset":
            results.append((member.id, "offset_unset"))
            continue
        for row in map_anchor_ranges_to_member(project.highlight_ranges, offset, project.highlight_padding_sec):
            if cancel_token and cancel_token.is_cancelled():
                write_collab_manifest(directory, project, manager.list_project_items(project.id))
                return results
            if row["skipped"]:
                continue
            if any(c.get("highlight_index") == row["highlight_index"] and
                   c.get("anchor_start") == row["anchor_start"] and c.get("anchor_end") == row["anchor_end"]
                   and Path(c.get("path", "")).is_file() for c in member.downloaded_clips):
                continue
            stem = build_collab_highlight_stem(row["highlight_index"], member.streamer or member.title or member.id,
                                              row["dl_start"], row["dl_end"], row["title"])
            if member.quality == "audio_only":
                quality = "僅下載音訊 (MP3)"
            else:
                quality = {"720p": "720p MP4", "1080p": "1080p MP4", "480p": "480p MP4"}.get(member.quality, "最高畫質 MP4（預設）")
            try:
                res = download_collab_highlight(
                    member.url, directory, stem, row["dl_start"], row["dl_end"],
                    local_only=local_only, cancel_token=cancel_token, cookies_from_browser=browser,
                    quality_label=quality, live_quality=member.quality)
                clip = dict(row, path=str(res["file"]))
                # The downloader requests whole seconds.
                clip["dl_start"] = float(int(row["dl_start"]))
                member.downloaded_clips.append(clip)
                manager.update_collab_item(member.id, downloaded_clips=member.downloaded_clips,
                                           offset_sec=offset, offset_source=source)
                results.append((member.id, "downloaded"))
            except DownloadCancelledError:
                write_collab_manifest(directory, project, manager.list_project_items(project.id))
                return results
            except LiveRangeBlockedError:
                results.append((member.id, "still_live"))
                break
            except Exception as exc:
                results.append((member.id, str(exc)))
                break
            finally:
                write_collab_manifest(directory, project, manager.list_project_items(project.id))
                if progress:
                    progress(member.id, len(results))
    write_collab_manifest(directory, project, manager.list_project_items(project.id))
    return results


def collab_tracks(project, members):
    tracks = []
    for lane, member in enumerate(sorted(members, key=lambda m: m.id != project.anchor_item_id)):
        anchor = next((m for m in members if m.id == project.anchor_item_id), None)
        offset = 0.0 if lane == 0 or anchor is None else compute_collab_member_offset(anchor, member)[0]
        for clip in member.downloaded_clips:
            path = Path(clip.get("path") or "")
            if not path.is_file():
                continue
            start = float(clip.get("dl_start") or 0)
            end = float(clip.get("dl_end") or 0)
            if end <= start:
                from nle_export import probe_video_stream_info
                end = float(probe_video_stream_info(path)["duration"])
            if end <= start:
                continue
            tracks.append(dict(path=path, lane=lane, timeline_start_sec=start-offset,
                               source_start_sec=0, duration_sec=end-start))
    return tracks
