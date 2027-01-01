"""VTPulse 本機瀏覽器橋接伺服器（僅使用 Python 標準函式庫）。"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import ipaddress
from collections import deque
from i18n import get_language, to_canonical_zh, tr_log
import json
import math
import os
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import ctypes
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence
from urllib.parse import parse_qs, urlsplit

DEFAULT_BRIDGE_PORT = 17865
MAX_REQUEST_BYTES = 64 * 1024
MAX_BATCH_URLS = 50
SINGLE_INSTANCE_MUTEX_NAME = "Local\\VTuberClipper_MainWindow_2026"
LIVE_RANGE_BLOCKED_MSG = (
    "🔒 已攔截：進行中直播的時間軸尚未固定，不支援分段區間下載；"
    "請先用「Alt+M」暫存時間點（關台後再批次下載），或改按「直接下載影片」進行整場側錄。"
)

_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_NAT64_WELL_KNOWN_NETWORK = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_USE_NETWORK = ipaddress.ip_network("64:ff9b:1::/48")

_BRIDGE_I18N: dict[str, dict[str, str]] = {
    "zh-TW": {
        "live_range_blocked": LIVE_RANGE_BLOCKED_MSG,
        "port_range": "埠號必須介於 1024 至 65535。",
        "invalid_length": "請求長度格式錯誤。",
        "empty_or_too_large": "請求內容為空或超過大小限制。",
        "invalid_json": "請求內容不是有效的 JSON。",
        "json_must_be_obj": "請求內容必須是 JSON 物件。",
        "invalid_token": "本機 Token 不正確。",
        "status_read_failed": "無法讀取主程式任務狀態。",
        "not_found": "找不到 API 路徑。",
        "lang_not_enabled": "此版本尚未啟用遠端語系切換功能。",
        "lang_switch_failed": "主程式無法切換介面語系。",
        "cloud_trim_failed": "主程式無法套用空降剪裁時間點。",
        "stop_not_enabled": "主程式尚未啟用遠端停止功能。",
        "stop_failed": "主程式無法執行停止指令。",
        "stop_sent": "已送出停止指令。",
        "focus_failed": "主程式無法還原視窗。",
        "unsupported_batch_action": "不支援的批次操作類型。",
        "batch_urls_required": "請提供至少一筆有效網址。",
        "batch_too_many": "單次批次最多僅允許排入 {max_urls} 筆網址，請分批送出。",
        "batch_no_valid_urls": "清單中沒有有效的 http／https 網址。",
        "batch_queued_part": "已排入 {count} 筆背景任務",
        "batch_skipped_part": "略過重複 {count} 筆",
        "batch_failed_part": "失敗 {count} 筆",
        "invalid_public_url": "請提供有效的公開網頁網址（不可包含控制字元或指向本機／內網位址）。",
        "unsupported_action": "不支援的操作類型。",
        "unsupported_mode": "不支援的下載模式。",
        "range_format_err": "下載範圍格式錯誤：{detail}",
        "start_lt_zero": "下載開始時間不可小於零秒。",
        "end_le_zero": "下載結束時間必須大於零秒。",
        "end_le_start": "下載結束時間必須大於開始時間。",
        "range_required": "請至少提供有效的開始／結束時間或多段區間清單。",
        "ranges_must_be_list": "多段下載範圍必須為陣列格式。",
        "ranges_too_many": "單次多段區間不可超過 50 段。",
        "range_item_invalid": "多段範圍項目格式錯誤。",
        "range_item_time_err": "多段範圍時間格式錯誤：{detail}",
        "range_item_bounds_err": "多段範圍每段皆須具備有效起訖時間且結束大於開始。",
        "cannot_process_url": "主程式無法處理此網址。",
        "timestamp_invalid": "時間戳記必須是零以上的秒數。",
        "marker_offset_invalid": "標記前後秒數格式錯誤。",
        "marker_offset_neg": "標記前後秒數不可為負數。",
        "marker_failed": "主程式無法接收此時間標記。",
        "time_invalid": "時間格式無效。",
        "time_not_finite": "時間必須是有效數字。",
        "time_fmt_hint": "時間格式必須為 HH:MM:SS、MM:SS 或純秒數。",
        "time_bad_chars": "時間格式包含無效字元。",
        "time_neg_or_invalid": "時間不可為負數或無效數值。",
        "sec_lt_60": "秒數必須小於 60。",
        "min_sec_lt_60": "分鐘與秒數必須小於 60。",
        "launcher_rebuild_outdated": "[啟動器] 偵測到舊版 VTPulse.exe（目前版本：{current}，目標版本：{target}），正在自動重新編譯更新...",
        "launcher_csc_missing": "[啟動器] 找不到 Windows 內建 .NET Framework 編譯器 csc.exe，略過 VTPulse.exe 編譯。",
        "launcher_compile_failed": "[啟動器] 編譯 VTPulse.exe 失敗（結束碼：{code}）：{detail}",
        "launcher_replace_locked": "[啟動器] VTPulse.exe 目前正在使用中，無法立即覆蓋更新（{error}），將於下次關閉後重試。",
        "launcher_build_exception": "[啟動器] 編譯 VTPulse.exe 時發生例外：{error}",
        "shortcut_created": "[啟動器] 已自動於桌面建立 VTPulse 捷徑：{path}",
        "shortcut_failed": "[啟動器] 略過自動建立桌面捷徑（不影響主程式使用）：{error}",
        "target_is_image": "目標網址為圖片或非影音靜態資源（{detail}），請改用「下載圖片／GIF」功能。",
        "thumbnail_not_found": "找不到可下載的影片封面圖片。",
        "channels_not_enabled": "主程式尚未啟用主播頻道管理與預約排程橋接功能。",
        "channels_read_failed": "無法讀取本機主播清單。",
        "channel_save_failed": "無法儲存主播頻道設定。",
        "probe_channel_failed": "探測頻道直播與待機室時發生錯誤。",
        "schedule_live_failed": "建立預約直播排程時發生錯誤。",
        "target_required": "請提供有效的頻道網址或主播名稱／綽號。",
        "invalid_quality_preset": "不支援的畫質預設（僅允許 best、1080p、720p、480p、audio_only）。",
        "library_not_enabled": "主程式尚未啟用本機直播庫查詢橋接功能。",
        "library_read_failed": "無法讀取本機直播庫清單。",
        "env_not_enabled": "主程式尚未啟用環境健檢與元件安裝橋接功能。",
        "env_check_failed": "執行環境健檢時發生錯誤。",
        "env_install_failed": "安裝環境元件時發生錯誤。",
        "env_component_invalid": "不允許的環境元件名稱（僅接受官方白名單）。",
        "env_local_only_blocked": "🔒 目前已啟用「僅本機模式」，已攔截並拒絕所有網路環境下載請求。",
        "env_install_busy": "目前已有另一個環境元件安裝作業正在進行中，請稍候完成後再重試。",
        "transcript_not_enabled": "主程式尚未啟用跨場搜尋與逐字稿讀取橋接功能。",
        "transcript_search_failed": "執行跨場關鍵字搜尋時發生錯誤。",
        "transcript_read_failed": "讀取該場次字幕／逐字稿時發生錯誤。",
        "query_required": "請提供非空的搜尋關鍵字。",
        "invalid_transcript_source": "不支援的搜尋來源（僅允許 all、subtitle、chat）。",
        "invalid_stream_key": "無效的 stream_key（不可包含本機磁碟路徑、斜線或控制字元）。",
        "stream_not_found": "本機直播庫中找不到對應的 stream_key 場次。",
        "pipeline_not_enabled": "主程式尚未啟用分頁 1 剪輯與分析管線橋接功能。",
        "load_vod_failed": "載入直播場次至分頁 1 時發生錯誤。",
        "highlights_edit_failed": "更新分頁 1 候選精華清單時發生錯誤。",
        "invalid_edit_action": "不支援的編輯動作（僅允許 add、update、remove）。",
        "invalid_highlight_index": "index 必須為大於或等於 1 的整數。",
        "highlight_title_required": "新增候選精華時必須提供非空標題。",
        "run_analysis_failed": "啟動 Step 1 分析時發生錯誤。",
        "invalid_analysis_mode": "不支援的分析模式（僅允許 default、hotspot_only、songs_only、songs_and_highlights）。",
        "export_clips_failed": "執行 Step 2 切片或匯出時間軸時發生錯誤。",
        "invalid_export_format": "不支援的輸出格式（僅允許 clips、fcpxml、edl）。",
        "custom_output_path_forbidden": "基於安全規範，不接受自訂輸出路徑參數。",
        "vsep_not_enabled": "主程式尚未啟用人聲／背景分離橋接功能。",
        "vsep_failed": "排入人聲／背景分離佇列時發生錯誤。",
        "invalid_stem_mode": "不支援的輸出音軌模式（僅允許 both、vocals、instrumental）。",
        "invalid_output_format": "不支援的音訊輸出格式（僅允許 wav、flac、mp3）。",
        "transcribe_not_enabled": "主程式尚未啟用轉 SRT 字幕與語者分離橋接功能。",
        "transcribe_failed": "排入轉 SRT 字幕佇列時發生錯誤。",
        "invalid_speakers_count": "speakers 必須為 2 至 6 之間的整數。",
        "invalid_diarize_output_mode": "不支援的語者分離輸出模式（僅允許 merged、per_speaker、both）。",
        "invalid_translate_target": "不支援的目標翻譯語言代碼。",
        "glossary_not_enabled": "主程式尚未啟用專名詞庫橋接功能。",
        "glossary_read_failed": "讀取專名詞庫清單時發生錯誤。",
        "glossary_edit_failed": "更新專名詞庫時發生錯誤。",
        "invalid_glossary_action": "不支援的詞庫操作（僅允許 add_group、add_entries）。",
        "glossary_category_required": "請提供有效的詞庫分類名稱。",
        "glossary_entries_invalid": "entries 必須為非空字串陣列。",
        "glossary_entries_too_many": "單次最多僅允許新增 200 筆詞條。",
        "memory_not_enabled": "主程式尚未啟用主播記憶橋接功能。",
        "memory_read_failed": "讀取主播記憶資料時發生錯誤。",
        "memory_update_failed": "更新主播記憶資料時發生錯誤。",
        "invalid_memory_action": "不支援的主播記憶操作（僅允許 append_notes、add_terms）。",
        "streamer_required": "請提供有效的主播名稱。",
        "memory_notes_required": "append_notes 操作必須提供非空備註文字。",
        "memory_terms_invalid": "add_terms 操作必須提供非空詞條陣列（單次上限 100 筆）。",
        "relay_collab_not_enabled": "主程式尚未啟用接力／連動企劃建立橋接功能。",
        "relay_collab_failed": "建立接力或連動企劃時發生錯誤。",
        "invalid_project_mode": "不支援的企劃模式（僅允許 relay 或 collab）。",
        "project_title_required": "請提供非空的企劃標題。",
        "project_members_required": "請提供至少 1 筆有效的成員資料（上限 50 筆）。",
        "project_member_invalid": "成員資料格式錯誤（每項皆須具備非空 name 與公開 http(s):// url）。",
        "relay_not_enabled": "主程式尚未啟用自動接力管線橋接功能。",
        "relay_start_failed": "建立自動接力管線任務時發生錯誤。",
        "relay_status_failed": "查詢自動接力管線狀態時發生錯誤。",
        "relay_cancel_failed": "取消自動接力管線任務時發生錯誤。",
        "relay_stream_keys_invalid": "stream_keys 必須為非空邏輯 stream_key 字串陣列（禁止路徑或控制字元）。",
        "relay_stream_keys_too_many": "單次自動接力最多僅允許 20 筆 stream_key。",
        "relay_job_id_required": "請提供有效的接力作業 job_id。",
        "relay_job_not_found": "找不到對應的接力作業 job_id。",
        "relay_invalid_on_error": "不支援的 on_error 策略（僅允許 continue 或 stop）。",
        "media_folders_not_enabled": "主程式尚未啟用實體子資料夾管理橋接功能。",
        "media_folders_read_failed": "讀取實體子資料夾清單時發生錯誤。",
        "media_folders_create_failed": "建立實體子資料夾時發生錯誤。",
        "invalid_media_scope": "不支援的資料夾範圍（僅允許 image 或 video）。",
        "invalid_media_folder": "無效的資料夾路徑（最多 5 層，禁止路徑穿越、非法字元、控制字元與 Windows 保留名稱）。",
    },
    "en": {
        "live_range_blocked": (
            "🔒 Blocked: Live stream timelines are not fixed yet, so range download is unavailable. "
            "Use Alt+M to save timestamps for later, or click Direct Download for full MKV live recording."
        ),
        "port_range": "Port must be between 1024 and 65535.",
        "invalid_length": "Invalid Content-Length header.",
        "empty_or_too_large": "Request body is empty or exceeds the size limit.",
        "invalid_json": "Request body is not valid JSON.",
        "json_must_be_obj": "Request body must be a JSON object.",
        "invalid_token": "Invalid local bridge token.",
        "status_read_failed": "Unable to read main app task status.",
        "not_found": "API endpoint not found.",
        "lang_not_enabled": "Remote language switching is not enabled in this build.",
        "lang_switch_failed": "Main app failed to switch UI language.",
        "cloud_trim_failed": "Main app failed to apply cloud trim point.",
        "stop_not_enabled": "Remote stop is not enabled in the main app.",
        "stop_failed": "Main app failed to execute stop command.",
        "stop_sent": "Stop signal sent.",
        "focus_failed": "Main app could not restore its window.",
        "unsupported_batch_action": "Unsupported batch action type.",
        "batch_urls_required": "Please provide at least one valid URL.",
        "batch_too_many": "At most {max_urls} URLs are allowed per batch.",
        "batch_no_valid_urls": "No valid public http/https URLs found in the list.",
        "batch_queued_part": "Queued {count} background task(s)",
        "batch_skipped_part": "skipped {count} duplicate(s)",
        "batch_failed_part": "failed {count}",
        "invalid_public_url": "Please provide a valid public http/https URL (no control characters or local/private network addresses).",
        "unsupported_action": "Unsupported action type.",
        "unsupported_mode": "Unsupported download mode.",
        "range_format_err": "Invalid range format: {detail}",
        "start_lt_zero": "Start time cannot be negative.",
        "end_le_zero": "End time must be greater than zero.",
        "end_le_start": "End time must be greater than start time.",
        "range_required": "Please provide a valid start/end time or range list.",
        "ranges_must_be_list": "Multi-range payload must be an array.",
        "ranges_too_many": "At most 50 ranges are allowed per request.",
        "range_item_invalid": "Invalid range entry format.",
        "range_item_time_err": "Invalid range entry time format: {detail}",
        "range_item_bounds_err": "Each range must have valid start/end times with end > start.",
        "cannot_process_url": "Main app could not process this URL.",
        "timestamp_invalid": "Timestamp must be a non-negative number of seconds.",
        "marker_offset_invalid": "Invalid marker pre/post seconds format.",
        "marker_offset_neg": "Marker pre/post seconds cannot be negative.",
        "marker_failed": "Main app could not accept this timestamp marker.",
        "time_invalid": "Invalid time format.",
        "time_not_finite": "Time must be a finite number.",
        "time_fmt_hint": "Time format must be HH:MM:SS, MM:SS, or seconds.",
        "time_bad_chars": "Time contains invalid characters.",
        "time_neg_or_invalid": "Time cannot be negative or invalid.",
        "sec_lt_60": "Seconds must be less than 60.",
        "min_sec_lt_60": "Minutes and seconds must be less than 60.",
        "launcher_rebuild_outdated": "[Launcher] Outdated VTPulse.exe detected (current: {current}, target: {target}); rebuilding automatically...",
        "launcher_csc_missing": "[Launcher] Windows built-in .NET Framework compiler (csc.exe) not found; skipping VTPulse.exe build.",
        "launcher_compile_failed": "[Launcher] Failed to compile VTPulse.exe (exit code: {code}): {detail}",
        "launcher_replace_locked": "[Launcher] VTPulse.exe is currently in use and could not be replaced ({error}); will retry on next launch.",
        "launcher_build_exception": "[Launcher] Exception while building VTPulse.exe: {error}",
        "shortcut_created": "[Launcher] Created VTPulse desktop shortcut: {path}",
        "shortcut_failed": "[Launcher] Skipped desktop shortcut creation (app continues normally): {error}",
        "target_is_image": "Target URL is an image or non-video static resource ({detail}). Please use Download Image / GIF instead.",
        "thumbnail_not_found": "No downloadable video thumbnail found.",
        "channels_not_enabled": "Channel management and live scheduling bridge endpoints are not enabled in the main app.",
        "channels_read_failed": "Unable to read local channel list.",
        "channel_save_failed": "Unable to save channel alias settings.",
        "probe_channel_failed": "Failed to probe channel live streams and waiting rooms.",
        "schedule_live_failed": "Failed to create live recording schedule.",
        "target_required": "Please provide a valid channel URL or streamer name/alias.",
        "invalid_quality_preset": "Unsupported quality preset (allowed: best, 1080p, 720p, 480p, audio_only).",
        "library_not_enabled": "Local VOD library bridge endpoint is not enabled in the main app.",
        "library_read_failed": "Unable to read local VOD library list.",
        "env_not_enabled": "Environment check and component install bridge endpoints are not enabled in the main app.",
        "env_check_failed": "Failed to collect environment health status.",
        "env_install_failed": "Failed to install environment component.",
        "env_component_invalid": "Invalid environment component name (only official whitelist targets are allowed).",
        "env_local_only_blocked": "🔒 Blocked: Local-Only Privacy Mode is enabled; all network environment downloads are rejected.",
        "env_install_busy": "Another environment component installation is already in progress. Please wait and retry.",
        "transcript_not_enabled": "Transcript search and read bridge endpoints are not enabled in the main app.",
        "transcript_search_failed": "Failed to search transcripts across local streams.",
        "transcript_read_failed": "Failed to read transcript segments for this stream.",
        "query_required": "Please provide a non-empty search query.",
        "invalid_transcript_source": "Unsupported search source (allowed: all, subtitle, chat).",
        "invalid_stream_key": "Invalid stream_key (local disk paths, slashes, and control characters are forbidden).",
        "stream_not_found": "No matching stream found in the local library for the given stream_key.",
        "pipeline_not_enabled": "Tab 1 editing and analysis pipeline bridge endpoints are not enabled in the main app.",
        "load_vod_failed": "Failed to load the stream into Tab 1.",
        "highlights_edit_failed": "Failed to update Tab 1 highlight candidates.",
        "invalid_edit_action": "Unsupported edit action (allowed: add, update, remove).",
        "invalid_highlight_index": "index must be an integer >= 1.",
        "highlight_title_required": "A non-empty title is required when adding a highlight.",
        "run_analysis_failed": "Failed to start Step 1 analysis.",
        "invalid_analysis_mode": "Unsupported analysis mode (allowed: default, hotspot_only, songs_only, songs_and_highlights).",
        "export_clips_failed": "Failed to export clips or NLE timeline.",
        "invalid_export_format": "Unsupported export format (allowed: clips, fcpxml, edl).",
        "custom_output_path_forbidden": "Custom output paths are not allowed for security reasons.",
        "vsep_not_enabled": "Vocal separation bridge endpoint is not enabled in the main app.",
        "vsep_failed": "Failed to queue vocal separation task.",
        "invalid_stem_mode": "Unsupported stem_mode (allowed: both, vocals, instrumental).",
        "invalid_output_format": "Unsupported output_format (allowed: wav, flac, mp3).",
        "transcribe_not_enabled": "Transcription and speaker diarization bridge endpoint is not enabled in the main app.",
        "transcribe_failed": "Failed to queue SRT transcription task.",
        "invalid_speakers_count": "speakers must be an integer between 2 and 6.",
        "invalid_diarize_output_mode": "Unsupported diarize_output_mode (allowed: merged, per_speaker, both).",
        "invalid_translate_target": "Unsupported translate_target language code.",
        "glossary_not_enabled": "Glossary bridge endpoints are not enabled in the main app.",
        "glossary_read_failed": "Failed to read glossary groups.",
        "glossary_edit_failed": "Failed to update glossary.",
        "invalid_glossary_action": "Unsupported glossary action (allowed: add_group, add_entries).",
        "glossary_category_required": "Please provide a valid glossary category name.",
        "glossary_entries_invalid": "entries must be a non-empty array of strings.",
        "glossary_entries_too_many": "At most 200 glossary entries are allowed per request.",
        "memory_not_enabled": "Streamer memory bridge endpoints are not enabled in the main app.",
        "memory_read_failed": "Failed to read streamer memory.",
        "memory_update_failed": "Failed to update streamer memory.",
        "invalid_memory_action": "Unsupported streamer memory action (allowed: append_notes, add_terms).",
        "streamer_required": "Please provide a valid streamer name.",
        "memory_notes_required": "append_notes requires non-empty notes text.",
        "memory_terms_invalid": "add_terms requires a non-empty array of terms (max 100).",
        "relay_collab_not_enabled": "Relay/collab project creation bridge endpoint is not enabled in the main app.",
        "relay_collab_failed": "Failed to create relay or collab project.",
        "invalid_project_mode": "Unsupported project mode (allowed: relay, collab).",
        "project_title_required": "Please provide a non-empty project title.",
        "project_members_required": "Please provide 1 to 50 valid member entries.",
        "project_member_invalid": "Invalid member entry (each member requires non-empty name and a public http(s):// url).",
        "relay_not_enabled": "Auto relay pipeline bridge endpoints are not enabled in the main app.",
        "relay_start_failed": "Failed to start auto relay pipeline job.",
        "relay_status_failed": "Failed to read auto relay pipeline status.",
        "relay_cancel_failed": "Failed to cancel auto relay pipeline job.",
        "relay_stream_keys_invalid": "stream_keys must be a non-empty array of logical stream_key strings (no disk paths or control characters).",
        "relay_stream_keys_too_many": "At most 20 stream_keys are allowed per relay job.",
        "relay_job_id_required": "Please provide a valid relay job_id.",
        "relay_job_not_found": "No relay job found for the specified job_id.",
        "relay_invalid_on_error": "Unsupported on_error policy (allowed: continue, stop).",
        "media_folders_not_enabled": "Media folder management bridge endpoints are not enabled in the main app.",
        "media_folders_read_failed": "Failed to read media folders list.",
        "media_folders_create_failed": "Failed to create media folder.",
        "invalid_media_scope": "Unsupported media folder scope (allowed: image, video).",
        "invalid_media_folder": "Invalid folder path (max 5 levels; path traversal, invalid/control characters, and Windows reserved names are forbidden).",
    },
    "ja": {
        "live_range_blocked": (
            "🔒 ブロック済み：配信中はタイムラインが確定していないため区間保存できません。"
            "Alt+M でタイムスタンプを記録するか、「動画をそのまま保存」で丸ごと録画してください。"
        ),
        "port_range": "ポート番号は 1024〜65535 の範囲で指定してください。",
        "invalid_length": "Content-Length の形式が無効です。",
        "empty_or_too_large": "リクエストが空、またはサイズ上限を超えています。",
        "invalid_json": "リクエスト内容が有効な JSON ではありません。",
        "json_must_be_obj": "リクエスト内容は JSON オブジェクトである必要があります。",
        "invalid_token": "ローカル Token が正しくありません。",
        "status_read_failed": "メインアプリのタスク状態を取得できませんでした。",
        "not_found": "API パスが見つかりません。",
        "lang_not_enabled": "このバージョンではリモート言語切替が有効になっていません。",
        "lang_switch_failed": "メインアプリで UI 言語を切り替えられませんでした。",
        "cloud_trim_failed": "メインアプリでクラウド切り抜きポイントを適用できませんでした。",
        "stop_not_enabled": "メインアプリでリモート停止機能が有効になっていません。",
        "stop_failed": "メインアプリで停止コマンドを実行できませんでした。",
        "stop_sent": "停止コマンドを送信しました。",
        "focus_failed": "メインアプリのウィンドウを復元できませんでした。",
        "unsupported_batch_action": "未対応のバッチ操作タイプです。",
        "batch_urls_required": "有効な URL を 1 件以上指定してください。",
        "batch_too_many": "1 回のバッチで登録できる URL は最大 {max_urls} 件までです。",
        "batch_no_valid_urls": "リストに有効な公開 http/https URL がありません。",
        "batch_queued_part": "{count} 件のバックグラウンドタスクを登録しました",
        "batch_skipped_part": "重複 {count} 件をスキップ",
        "batch_failed_part": "失敗 {count} 件",
        "invalid_public_url": "有効な公開 http/https URL を指定してください（制御文字・ローカル／プライベート IP は不可）。",
        "unsupported_action": "未対応の操作タイプです。",
        "unsupported_mode": "未対応のダウンロードモードです。",
        "range_format_err": "区間形式エラー：{detail}",
        "start_lt_zero": "開始時刻は 0 秒以上にしてください。",
        "end_le_zero": "終了時刻は 0 秒より大きくしてください。",
        "end_le_start": "終了時刻は開始時刻より後にしてください。",
        "range_required": "有効な開始／終了時刻または区間リストを指定してください。",
        "ranges_must_be_list": "複数区間は配列形式で指定してください。",
        "ranges_too_many": "1 回に指定できる区間は最大 50 件までです。",
        "range_item_invalid": "区間項目の形式が無効です。",
        "range_item_time_err": "区間項目の時刻形式エラー：{detail}",
        "range_item_bounds_err": "各区間は有効な開始・終了時刻（終了 > 開始）が必要です。",
        "cannot_process_url": "メインアプリでこの URL を処理できませんでした。",
        "timestamp_invalid": "タイムスタンプは 0 以上の秒数にしてください。",
        "marker_offset_invalid": "マーカー前後秒数の形式が無効です。",
        "marker_offset_neg": "マーカー前後秒数は負にできません。",
        "marker_failed": "メインアプリでこのタイムスタンプを受信できませんでした。",
        "time_invalid": "時刻形式が無効です。",
        "time_not_finite": "時刻は有効な数値にしてください。",
        "time_fmt_hint": "時刻は HH:MM:SS、MM:SS、または秒数で指定してください。",
        "time_bad_chars": "時刻に無効な文字が含まれています。",
        "time_neg_or_invalid": "時刻に負の数または無効な値は指定できません。",
        "sec_lt_60": "秒は 60 未満にしてください。",
        "min_sec_lt_60": "分と秒は 60 未満にしてください。",
        "launcher_rebuild_outdated": "[ランチャー] 旧版の VTPulse.exe を検出しました（現在：{current}、最新：{target}）。自動で再ビルドします...",
        "launcher_csc_missing": "[ランチャー] Windows 標準の .NET Framework コンパイラ（csc.exe）が見つからないため、VTPulse.exe のビルドをスキップします。",
        "launcher_compile_failed": "[ランチャー] VTPulse.exe のコンパイルに失敗しました（終了コード：{code}）：{detail}",
        "launcher_replace_locked": "[ランチャー] VTPulse.exe が使用中のため上書きできませんでした（{error}）。次回起動時に再試行します。",
        "launcher_build_exception": "[ランチャー] VTPulse.exe のビルド中に例外が発生しました：{error}",
        "shortcut_created": "[ランチャー] デスクトップに VTPulse のショートカットを作成しました：{path}",
        "shortcut_failed": "[ランチャー] デスクトップショートカットの作成をスキップしました（起動には影響しません）：{error}",
        "target_is_image": "対象 URL は画像または動画以外の静的リソース（{detail}）です。「画像 / GIF を保存」をご利用ください。",
        "thumbnail_not_found": "保存可能な動画サムネイル画像が見つかりませんでした。",
        "channels_not_enabled": "メインアプリでチャンネル管理および予約録画ブリッジ機能が有効になっていません。",
        "channels_read_failed": "ローカルチャンネル一覧を読み込めませんでした。",
        "channel_save_failed": "チャンネル設定を保存できませんでした。",
        "probe_channel_failed": "チャンネルの配信・待機枠の検出中にエラーが発生しました。",
        "schedule_live_failed": "予約録画スケジュールの登録に失敗しました。",
        "target_required": "有効なチャンネル URL または配信者名／別名を指定してください。",
        "invalid_quality_preset": "未対応の画質プリセットです（best、1080p、720p、480p、audio_only のみ対応）。",
        "library_not_enabled": "メインアプリでローカル配信ライブラリ照会ブリッジ機能が有効になっていません。",
        "library_read_failed": "ローカル配信ライブラリ一覧を読み込めませんでした。",
        "env_not_enabled": "メインアプリで環境チェックおよびコンポーネント導入ブリッジ機能が有効になっていません。",
        "env_check_failed": "環境チェックの実行中にエラーが発生しました。",
        "env_install_failed": "環境コンポーネントの導入中にエラーが発生しました。",
        "env_component_invalid": "許可されていない環境コンポーネント名です（公式ホワイトリストのみ対応）。",
        "env_local_only_blocked": "🔒 ブロック済み：ローカル専用モードが有効なため、ネットワーク経由の環境ダウンロードを拒否しました。",
        "env_install_busy": "別の環境コンポーネント導入が進行中です。完了後に再試行してください。",
        "transcript_not_enabled": "メインアプリで文字起こし検索・取得ブリッジ機能が有効になっていません。",
        "transcript_search_failed": "文字起こし・コメントの横断検索中にエラーが発生しました。",
        "transcript_read_failed": "字幕・文字起こしの読み込み中にエラーが発生しました。",
        "query_required": "検索キーワードを指定してください。",
        "invalid_transcript_source": "未対応の検索対象です（all、subtitle、chat のみ対応）。",
        "invalid_stream_key": "stream_key の形式が無効です（ローカルパスや制御文字は指定できません）。",
        "stream_not_found": "指定された stream_key に一致する配信が見つかりません。",
        "pipeline_not_enabled": "メインアプリで編集・解析パイプラインのブリッジ機能が有効になっていません。",
        "load_vod_failed": "配信アーカイブの読み込み中にエラーが発生しました。",
        "highlights_edit_failed": "ハイライト候補リストの編集に失敗しました。",
        "invalid_edit_action": "未対応の編集操作です（add、update、remove のみ対応）。",
        "invalid_highlight_index": "index は 1 以上の整数で指定してください。",
        "highlight_title_required": "ハイライトのタイトルを入力してください。",
        "run_analysis_failed": "Step 1 解析の開始中にエラーが発生しました。",
        "invalid_analysis_mode": "未対応の解析モードです（default、hotspot_only、songs_only、songs_and_highlights のみ対応）。",
        "export_clips_failed": "クリップまたはタイムラインの出力中にエラーが発生しました。",
        "invalid_export_format": "未対応の出力形式です（clips、fcpxml、edl のみ対応）。",
        "custom_output_path_forbidden": "セキュリティ保護のため、カスタム出力パスの指定は許可されていません。",
        "vsep_not_enabled": "メインアプリでボーカル分離ブリッジ機能が有効になっていません。",
        "vsep_failed": "ボーカル分離キューへの登録中にエラーが発生しました。",
        "invalid_stem_mode": "未対応の出力トラック指定です（both、vocals、instrumental のみ対応）。",
        "invalid_output_format": "未対応の音声出力形式です（wav、flac、mp3 のみ対応）。",
        "transcribe_not_enabled": "メインアプリで SRT 文字起こし・話者分離ブリッジ機能が有効になっていません。",
        "transcribe_failed": "SRT 文字起こしキューへの登録中にエラーが発生しました。",
        "invalid_speakers_count": "speakers は 2〜6 の整数で指定してください。",
        "invalid_diarize_output_mode": "未対応の話者分離出力モードです（merged、per_speaker、both のみ対応）。",
        "invalid_translate_target": "未対応の翻訳先言語コードです。",
        "glossary_not_enabled": "メインアプリで専門用語辞書ブリッジ機能が有効になっていません。",
        "glossary_read_failed": "専門用語辞書の読み込み中にエラーが発生しました。",
        "glossary_edit_failed": "専門用語辞書の更新中にエラーが発生しました。",
        "invalid_glossary_action": "未対応の辞書操作です（add_group、add_entries のみ対応）。",
        "glossary_category_required": "有効な辞書カテゴリ名を指定してください。",
        "glossary_entries_invalid": "entries は空でない文字列配列で指定してください。",
        "glossary_entries_too_many": "1 回に追加できる語句は最大 200 件までです。",
        "memory_not_enabled": "メインアプリで配信者メモリブリッジ機能が有効になっていません。",
        "memory_read_failed": "配信者メモリの読み込み中にエラーが発生しました。",
        "memory_update_failed": "配信者メモリの更新中にエラーが発生しました。",
        "invalid_memory_action": "未対応の配信者メモリ操作です（append_notes、add_terms のみ対応）。",
        "streamer_required": "有効な配信者名を指定してください。",
        "memory_notes_required": "append_notes では空でないメモ文字列が必要です。",
        "memory_terms_invalid": "add_terms では空でない語句配列が必要です（最大 100 件）。",
        "relay_collab_not_enabled": "メインアプリでリレー／コラボ企画作成ブリッジ機能が有効になっていません。",
        "relay_collab_failed": "リレーまたはコラボ企画の作成中にエラーが発生しました。",
        "invalid_project_mode": "未対応の企画モードです（relay または collab のみ対応）。",
        "project_title_required": "空でない企画タイトルを指定してください。",
        "project_members_required": "有効なメンバーを 1〜50 件指定してください。",
        "project_member_invalid": "メンバー情報の形式が無効です（各項目に空でない name と公開 http(s):// url が必要です）。",
        "relay_not_enabled": "メインアプリで自動リレーパイプラインのブリッジ機能が有効になっていません。",
        "relay_start_failed": "自動リレーパイプラインの開始中にエラーが発生しました。",
        "relay_status_failed": "自動リレーパイプラインの状態取得中にエラーが発生しました。",
        "relay_cancel_failed": "自動リレーパイプラインのキャンセル中にエラーが発生しました。",
        "relay_stream_keys_invalid": "stream_keys は空でない論理 stream_key 配列で指定してください（パスや制御文字は不可）。",
        "relay_stream_keys_too_many": "1 回の自動リレーで指定できる stream_key は最大 20 件までです。",
        "relay_job_id_required": "有効なリレー作業の job_id を指定してください。",
        "relay_job_not_found": "指定された job_id のリレー作業が見つかりません。",
        "relay_invalid_on_error": "未対応の on_error 方針です（continue または stop のみ対応）。",
        "media_folders_not_enabled": "メインアプリでフォルダ管理ブリッジ機能が有効になっていません。",
        "media_folders_read_failed": "フォルダ一覧の読み込み中にエラーが発生しました。",
        "media_folders_create_failed": "フォルダの作成中にエラーが発生しました。",
        "invalid_media_scope": "未対応のフォルダ種別です（image または video のみ対応）。",
        "invalid_media_folder": "フォルダパスが無効です（最大 5 階層、パス走査・禁止文字・制御文字・Windows 予約名は使用できません）。",
    },
    "ko": {
        "live_range_blocked": (
            "🔒 차단됨: 진행 중인 라이브는 타임라인이 고정되지 않아 구간 다운로드가 불가합니다. "
            "Alt+M으로 타임스탬프를 저장하거나 '영상 바로 다운로드'로 전체 녹화를 진행하세요."
        ),
        "port_range": "포트 번호는 1024에서 65535 사이여야 합니다.",
        "invalid_length": "요청 길이 형식이 올바르지 않습니다.",
        "empty_or_too_large": "요청 본문이 비어 있거나 크기 제한을 초과했습니다.",
        "invalid_json": "요청 본문이 유효한 JSON이 아닙니다.",
        "json_must_be_obj": "요청 본문은 JSON 객체여야 합니다.",
        "invalid_token": "로컬 Token이 올바르지 않습니다.",
        "status_read_failed": "메인 앱 작업 상태를 읽을 수 없습니다.",
        "not_found": "API 경로를 찾을 수 없습니다.",
        "lang_not_enabled": "이 버전에서는 원격 언어 전환이 활성화되어 있지 않습니다.",
        "lang_switch_failed": "메인 앱에서 UI 언어를 전환할 수 없습니다.",
        "cloud_trim_failed": "메인 앱에서 클라우드 트림 지점을 적용할 수 없습니다.",
        "stop_not_enabled": "메인 앱에서 원격 중지 기능이 활성화되어 있지 않습니다.",
        "stop_failed": "메인 앱에서 중지 명령을 실행할 수 없습니다.",
        "stop_sent": "중지 명령을 보냈습니다.",
        "focus_failed": "메인 앱 창을 복원할 수 없습니다.",
        "unsupported_batch_action": "지원하지 않는 일괄 작업 유형입니다.",
        "batch_urls_required": "유효한 URL을 1개 이상 입력하세요.",
        "batch_too_many": "한 번의 일괄 요청에는 최대 {max_urls}개의 URL만 허용됩니다.",
        "batch_no_valid_urls": "목록에 유효한 공개 http/https URL이 없습니다.",
        "batch_queued_part": "백그라운드 작업 {count}건 등록",
        "batch_skipped_part": "중복 {count}건 건너뜀",
        "batch_failed_part": "실패 {count}건",
        "invalid_public_url": "유효한 공개 http/https URL을 입력하세요 (제어 문자 및 로컬/사설 IP 불가).",
        "unsupported_action": "지원하지 않는 작업 유형입니다.",
        "unsupported_mode": "지원하지 않는 다운로드 모드입니다.",
        "range_format_err": "다운로드 구간 형식 오류: {detail}",
        "start_lt_zero": "시작 시간은 0초 이상이어야 합니다.",
        "end_le_zero": "종료 시간은 0초보다 커야 합니다.",
        "end_le_start": "종료 시간은 시작 시간보다 커야 합니다.",
        "range_required": "유효한 시작/종료 시간 또는 구간 목록을 입력하세요.",
        "ranges_must_be_list": "다중 구간은 배열 형식이어야 합니다.",
        "ranges_too_many": "한 번에 최대 50개 구간까지만 허용됩니다.",
        "range_item_invalid": "구간 항목 형식이 올바르지 않습니다.",
        "range_item_time_err": "구간 항목 시간 형식 오류: {detail}",
        "range_item_bounds_err": "각 구간은 유효한 시작/종료 시간(종료 > 시작)이 필요합니다.",
        "cannot_process_url": "메인 앱에서 이 URL을 처리할 수 없습니다.",
        "timestamp_invalid": "타임스탬프는 0 이상의 초 단위여야 합니다.",
        "marker_offset_invalid": "마커 전후 초 형식이 올바르지 않습니다.",
        "marker_offset_neg": "마커 전후 초는 음수가 될 수 없습니다.",
        "marker_failed": "메인 앱에서 이 타임스탬프를 수신할 수 없습니다.",
        "time_invalid": "시간 형식이 올바르지 않습니다.",
        "time_not_finite": "시간은 유효한 숫자여야 합니다.",
        "time_fmt_hint": "시간 형식은 HH:MM:SS, MM:SS 또는 초 단위여야 합니다.",
        "time_bad_chars": "시간에 올바르지 않은 문자가 포함되어 있습니다.",
        "time_neg_or_invalid": "시간은 음수이거나 올바르지 않은 값일 수 없습니다.",
        "sec_lt_60": "초는 60 미만이어야 합니다.",
        "min_sec_lt_60": "분과 초는 60 미만이어야 합니다.",
        "launcher_rebuild_outdated": "[런처] 구버전 VTPulse.exe를 감지했습니다(현재: {current}, 대상: {target}). 자동으로 다시 빌드합니다...",
        "launcher_csc_missing": "[런처] Windows 기본 .NET Framework 컴파일러(csc.exe)를 찾을 수 없어 VTPulse.exe 빌드를 건너뜁니다.",
        "launcher_compile_failed": "[런처] VTPulse.exe 컴파일 실패(종료 코드: {code}): {detail}",
        "launcher_replace_locked": "[런처] VTPulse.exe가 사용 중이어서 덮어쓸 수 없습니다({error}). 다음 실행 시 다시 시도합니다.",
        "launcher_build_exception": "[런처] VTPulse.exe 빌드 중 예외 발생: {error}",
        "shortcut_created": "[런처] 바탕화면에 VTPulse 바로가기를 생성했습니다: {path}",
        "shortcut_failed": "[런처] 바탕화면 바로가기 생성을 건너뛰었습니다(앱 사용에는 영향 없음): {error}",
        "target_is_image": "대상 URL은 이미지 또는 비영상 정적 리소스({detail})입니다. '이미지 / GIF 다운로드' 기능을 이용해 주세요.",
        "thumbnail_not_found": "다운로드할 수 있는 영상 썸네일 이미지를 찾을 수 없습니다.",
        "channels_not_enabled": "메인 앱에서 채널 관리 및 예약 녹화 브리지 기능이 활성화되어 있지 않습니다.",
        "channels_read_failed": "로컬 채널 목록을 읽을 수 없습니다.",
        "channel_save_failed": "채널 설정을 저장할 수 없습니다.",
        "probe_channel_failed": "채널 라이브 및 대기방 탐색 중 오류가 발생했습니다.",
        "schedule_live_failed": "예약 녹화 일정을 등록하지 못했습니다.",
        "target_required": "유효한 채널 URL 또는 스트리머 이름/별칭을 입력하세요.",
        "invalid_quality_preset": "지원하지 않는 화질 프리셋입니다 (best, 1080p, 720p, 480p, audio_only만 허용).",
        "library_not_enabled": "메인 앱에서 로컬 라이브러리 조회 브리지 기능이 활성화되어 있지 않습니다.",
        "library_read_failed": "로컬 라이브러리 목록을 읽을 수 없습니다.",
        "env_not_enabled": "메인 앱에서 환경 점검 및 구성 요소 설치 브리지 기능이 활성화되어 있지 않습니다.",
        "env_check_failed": "환경 상태를 점검하는 중 오류가 발생했습니다.",
        "env_install_failed": "환경 구성 요소를 설치하는 중 오류가 발생했습니다.",
        "env_component_invalid": "허용되지 않은 환경 구성 요소 이름입니다 (공식 화이트리스트만 허용).",
        "env_local_only_blocked": "🔒 차단됨: 로컬 전용 모드가 활성화되어 네트워크 환경 다운로드 요청을 거부했습니다.",
        "env_install_busy": "다른 환경 구성 요소 설치가 이미 진행 중입니다. 완료 후 다시 시도하세요.",
        "transcript_not_enabled": "메인 앱에서 자막 검색 및 조회 브리지 기능이 활성화되어 있지 않습니다.",
        "transcript_search_failed": "로컬 방송 자막·채팅 검색 중 오류가 발생했습니다.",
        "transcript_read_failed": "해당 방송의 자막·대본을 읽는 중 오류가 발생했습니다.",
        "query_required": "검색어를 입력하세요.",
        "invalid_transcript_source": "지원하지 않는 검색 대상입니다 (all, subtitle, chat만 허용).",
        "invalid_stream_key": "올바르지 않은 stream_key입니다 (로컬 경로, 슬래시 및 제어 문자는 허용되지 않습니다).",
        "stream_not_found": "로컬 라이브러리에서 해당 stream_key 방송을 찾을 수 없습니다.",
        "pipeline_not_enabled": "메인 앱에서 탭 1 편집·분석 파이프라인 브리지 기능이 활성화되어 있지 않습니다.",
        "load_vod_failed": "방송 항목을 탭 1에 불러오는 중 오류가 발생했습니다.",
        "highlights_edit_failed": "탭 1 하이라이트 후보 목록을 수정하는 중 오류가 발생했습니다.",
        "invalid_edit_action": "지원하지 않는 편집 작업입니다 (add, update, remove만 허용).",
        "invalid_highlight_index": "index는 1 이상의 정수여야 합니다.",
        "highlight_title_required": "하이라이트를 추가할 때는 비어 있지 않은 제목이 필요합니다.",
        "run_analysis_failed": "Step 1 분석을 시작하는 중 오류가 발생했습니다.",
        "invalid_analysis_mode": "지원하지 않는 분석 모드입니다 (default, hotspot_only, songs_only, songs_and_highlights만 허용).",
        "export_clips_failed": "클립 또는 NLE 타임라인 내보내기 중 오류가 발생했습니다.",
        "invalid_export_format": "지원하지 않는 내보내기 형식입니다 (clips, fcpxml, edl만 허용).",
        "custom_output_path_forbidden": "보안 정책상 사용자 지정 출력 경로는 허용되지 않습니다.",
        "vsep_not_enabled": "메인 앱에서 보컬 분리 브리지 기능이 활성화되어 있지 않습니다.",
        "vsep_failed": "보컬 분리 대기열에 등록하는 중 오류가 발생했습니다.",
        "invalid_stem_mode": "지원하지 않는 스템 모드입니다 (both, vocals, instrumental만 허용).",
        "invalid_output_format": "지원하지 않는 오디오 출력 형식입니다 (wav, flac, mp3만 허용).",
        "transcribe_not_enabled": "메인 앱에서 SRT 자막 변환·화자 분리 브리지 기능이 활성화되어 있지 않습니다.",
        "transcribe_failed": "SRT 자막 변환 대기열에 등록하는 중 오류가 발생했습니다.",
        "invalid_speakers_count": "speakers는 2에서 6 사이의 정수여야 합니다.",
        "invalid_diarize_output_mode": "지원하지 않는 화자 분리 출력 모드입니다 (merged, per_speaker, both만 허용).",
        "invalid_translate_target": "지원하지 않는 번역 대상 언어 코드입니다.",
        "glossary_not_enabled": "메인 앱에서 전문 용어집 브리지 기능이 활성화되어 있지 않습니다.",
        "glossary_read_failed": "전문 용어집 목록을 읽는 중 오류가 발생했습니다.",
        "glossary_edit_failed": "전문 용어집을 수정하는 중 오류가 발생했습니다.",
        "invalid_glossary_action": "지원하지 않는 용어집 작업입니다 (add_group, add_entries만 허용).",
        "glossary_category_required": "유효한 용어집 분류 이름을 입력하세요.",
        "glossary_entries_invalid": "entries는 비어 있지 않은 문자열 배열이어야 합니다.",
        "glossary_entries_too_many": "한 번에 최대 200개의 용어만 추가할 수 있습니다.",
        "memory_not_enabled": "메인 앱에서 스트리머 메모리 브리지 기능이 활성화되어 있지 않습니다.",
        "memory_read_failed": "스트리머 메모리를 읽는 중 오류가 발생했습니다.",
        "memory_update_failed": "스트리머 메모리를 업데이트하는 중 오류가 발생했습니다.",
        "invalid_memory_action": "지원하지 않는 스트리머 메모리 작업입니다 (append_notes, add_terms만 허용).",
        "streamer_required": "유효한 스트리머 이름을 입력하세요.",
        "memory_notes_required": "append_notes 작업에는 비어 있지 않은 메모 텍스트가 필요합니다.",
        "memory_terms_invalid": "add_terms 작업에는 비어 있지 않은 용어 배열이 필요합니다 (최대 100개).",
        "relay_collab_not_enabled": "메인 앱에서 릴레이/합방 기획 생성 브리지 기능이 활성화되어 있지 않습니다.",
        "relay_collab_failed": "릴레이 또는 합방 기획을 생성하는 중 오류가 발생했습니다.",
        "invalid_project_mode": "지원하지 않는 기획 모드입니다 (relay 또는 collab만 허용).",
        "project_title_required": "비어 있지 않은 기획 제목을 입력하세요.",
        "project_members_required": "유효한 멤버 항목을 1~50개 입력하세요.",
        "project_member_invalid": "멤버 항목 형식이 올바르지 않습니다 (각 항목에 비어 있지 않은 name과 공개 http(s):// url 필요).",
        "relay_not_enabled": "메인 앱에서 자동 릴레이 파이프라인 브리지 기능이 활성화되어 있지 않습니다.",
        "relay_start_failed": "자동 릴레이 파이프라인 작업을 시작하는 중 오류가 발생했습니다.",
        "relay_status_failed": "자동 릴레이 파이프라인 상태를 조회하는 중 오류가 발생했습니다.",
        "relay_cancel_failed": "자동 릴레이 파이프라인 작업을 취소하는 중 오류가 발생했습니다.",
        "relay_stream_keys_invalid": "stream_keys는 비어 있지 않은 논리 stream_key 문자열 배열이어야 합니다 (경로·제어 문자 불가).",
        "relay_stream_keys_too_many": "한 번의 자동 릴레이에는 최대 20개의 stream_key만 허용됩니다.",
        "relay_job_id_required": "유효한 릴레이 작업 job_id를 입력하세요.",
        "relay_job_not_found": "해당 job_id의 릴레이 작업을 찾을 수 없습니다.",
        "relay_invalid_on_error": "지원하지 않는 on_error 정책입니다 (continue 또는 stop만 허용).",
        "media_folders_not_enabled": "메인 앱에서 폴더 관리 브리지 기능이 활성화되어 있지 않습니다.",
        "media_folders_read_failed": "폴더 목록을 읽는 중 오류가 발생했습니다.",
        "media_folders_create_failed": "폴더를 생성하는 중 오류가 발생했습니다.",
        "invalid_media_scope": "지원하지 않는 폴더 범위입니다 (image 또는 video만 허용).",
        "invalid_media_folder": "유효하지 않은 폴더 경로입니다 (최대 5단계, 경로 탐색·금지 문자·제어 문자·Windows 예약 이름 불가).",
    },
}


def _bt(key: str, **kwargs: Any) -> str:
    """依目前主程式語系回傳本機橋接四語訊息。"""
    try:
        lang = get_language()
    except Exception:
        lang = "zh-TW"
    table = _BRIDGE_I18N.get(lang) or _BRIDGE_I18N["zh-TW"]
    tmpl = table.get(key) or _BRIDGE_I18N["zh-TW"].get(key) or key
    if kwargs:
        try:
            return tmpl.format(**kwargs)
        except Exception:
            return tmpl
    return tmpl


def acquire_single_instance_mutex(name: str = SINGLE_INSTANCE_MUTEX_NAME) -> tuple[Optional[int], bool]:
    """Windows 專用單一實例鎖；回傳 (Mutex handle, 是否已存在)。"""
    if os.name != "nt":
        return None, False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    ctypes.set_last_error(0)
    handle = kernel32.CreateMutexW(None, 0, name)
    err = ctypes.get_last_error()
    if not handle:
        if err == 5:  # ERROR_ACCESS_DENIED：既有實例已持有同名 Mutex
            return None, True
        return None, False
    already_exists = err == 183  # ERROR_ALREADY_EXISTS
    if already_exists:
        try:
            kernel32.CloseHandle(ctypes.c_void_p(int(handle)))
        except Exception:
            pass
        return None, True
    return int(handle), False


def release_single_instance_mutex(handle: Optional[int]) -> None:
    if os.name != "nt" or not handle:
        return
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        kernel32.CloseHandle(ctypes.c_void_p(handle))
    except Exception:
        pass


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """停用所有 HTTP 重導向，確保本機喚醒請求僅直送 127.0.0.1。"""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass
        raise urllib.error.HTTPError(
            str(getattr(req, "full_url", "") or ""), code, msg, headers, None
        )


def wake_existing_instance(
    config_path: Path,
    window_title: str,
    ui_language: Optional[str] = None,
) -> bool:
    """優先透過已驗證的 localhost API 喚醒，失敗時使用 Win32 視窗備援；若帶入啟動語系則同步切換。"""
    try:
        pairing = json.loads(Path(config_path).read_text(encoding="utf-8"))
        if isinstance(pairing, dict):
            raw_port = pairing.get("port", DEFAULT_BRIDGE_PORT)
            raw_token = pairing.get("token")
            if (
                not isinstance(raw_port, bool)
                and isinstance(raw_token, str)
                and raw_token.strip()
            ):
                port = int(raw_port)
                token = raw_token.strip()
                if 1024 <= port <= 65535:
                    opener = urllib.request.build_opener(
                        urllib.request.ProxyHandler({}),
                        _NoRedirectHandler(),
                    )
                    if ui_language:
                        try:
                            lang_req = urllib.request.Request(
                                "http://127.0.0.1:{}/api/set_language".format(port),
                                data=json.dumps({"ui_language": str(ui_language)}).encode("utf-8"),
                                headers={"Content-Type": "application/json", "X-Clipper-Token": token},
                                method="POST",
                            )
                            with opener.open(lang_req, timeout=2.0):
                                pass
                        except Exception:
                            pass
                    allow_any_process_foreground_window()
                    request = urllib.request.Request(
                        "http://127.0.0.1:{}/api/focus".format(port),
                        data=b"{}",
                        headers={"Content-Type": "application/json", "X-Clipper-Token": token},
                        method="POST",
                    )
                    with opener.open(request, timeout=1.5) as response:
                        if 200 <= getattr(response, "status", 0) < 300:
                            return True
    except Exception:
        pass
    if os.name == "nt":
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            enum_proc = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_ssize_t)
            user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
            user32.FindWindowW.restype = ctypes.c_void_p
            user32.EnumWindows.argtypes = [enum_proc, ctypes.c_ssize_t]
            user32.EnumWindows.restype = ctypes.c_int
            user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
            user32.GetWindowTextLengthW.restype = ctypes.c_int
            user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
            user32.GetWindowTextW.restype = ctypes.c_int
            user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
            user32.IsWindowVisible.restype = ctypes.c_int
            user32.IsIconic.argtypes = [ctypes.c_void_p]
            user32.IsIconic.restype = ctypes.c_int
            user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
            user32.ShowWindow.restype = ctypes.c_int
            user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
            user32.SetForegroundWindow.restype = ctypes.c_int

            target_hwnd: Optional[int] = None
            exact_hwnd = user32.FindWindowW(None, window_title)
            if exact_hwnd and user32.IsWindowVisible(ctypes.c_void_p(int(exact_hwnd))):
                target_hwnd = int(exact_hwnd)
            if target_hwnd is None:
                found_exact: list[int] = []
                found_prefix: list[int] = []

                def _visit_vtpulse(hwnd: int, _lparam: int) -> int:
                    try:
                        if not user32.IsWindowVisible(hwnd):
                            return 1
                        length = user32.GetWindowTextLengthW(hwnd)
                        if length <= 0:
                            return 1
                        title_buf = ctypes.create_unicode_buffer(length + 1)
                        user32.GetWindowTextW(hwnd, title_buf, length + 1)
                        title = title_buf.value
                        if title == window_title:
                            found_exact.append(int(hwnd))
                            return 0
                        if title.startswith("VTPulse"):
                            found_prefix.append(int(hwnd))
                    except Exception:
                        return 1
                    return 1

                cb = enum_proc(_visit_vtpulse)
                user32.EnumWindows(cb, 0)
                if found_exact:
                    target_hwnd = found_exact[0]
                elif found_prefix:
                    target_hwnd = found_prefix[0]
            if target_hwnd:
                hwnd_ptr = ctypes.c_void_p(target_hwnd)
                if not user32.IsWindowVisible(hwnd_ptr):
                    return False
                if user32.IsIconic(hwnd_ptr):
                    user32.ShowWindow(hwnd_ptr, 9)  # SW_RESTORE 僅用於最小化視窗
                return bool(user32.SetForegroundWindow(hwnd_ptr))
        except Exception:
            pass
    return False


def allow_any_process_foreground_window() -> bool:
    """Allow the browser process to accept the foreground handoff for a seek request."""
    if os.name != "nt":
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.AllowSetForegroundWindow.argtypes = [ctypes.c_uint]
        user32.AllowSetForegroundWindow.restype = ctypes.c_int
        return bool(user32.AllowSetForegroundWindow(0xFFFFFFFF))  # ASFW_ANY
    except Exception:
        return False


def focus_browser_window(tab_title: str = "") -> bool:
    """Raise the browser window matching an acknowledged tab title, restoring only if minimized."""
    if os.name != "nt":
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        enum_proc = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_ssize_t)
        user32.EnumWindows.argtypes = [enum_proc, ctypes.c_ssize_t]
        user32.EnumWindows.restype = ctypes.c_int
        user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int
        user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
        user32.IsWindowVisible.restype = ctypes.c_int
        user32.IsIconic.argtypes = [ctypes.c_void_p]
        user32.IsIconic.restype = ctypes.c_int
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.ShowWindow.restype = ctypes.c_int
        user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        user32.SetForegroundWindow.restype = ctypes.c_int
        wanted = str(tab_title or "").strip().casefold()
        candidates: list[tuple[int, int]] = []

        def visit(hwnd: int, _lparam: int) -> int:
            try:
                if not user32.IsWindowVisible(hwnd):
                    return 1
                cls_buf = ctypes.create_unicode_buffer(256)
                cls_len = user32.GetClassNameW(hwnd, cls_buf, 256)
                if cls_len <= 0 or cls_buf.value != "Chrome_WidgetWin_1":
                    return 1
                length = user32.GetWindowTextLengthW(hwnd)
                if length <= 0:
                    return 1
                title_buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, title_buf, length + 1)
                title = title_buf.value
                low = title.casefold()
                is_browser = any(name in low for name in ("google chrome", "microsoft edge", "chromium", "brave"))
                if not is_browser:
                    return 1
                title_match = bool(wanted and wanted in low)
                candidates.append((0 if title_match else 1, int(hwnd)))
            except Exception:
                return 1
            return 1

        callback = enum_proc(visit)
        user32.EnumWindows(callback, 0)
        if not candidates:
            return False
        # 穩定排序：僅依優先級排序，保留 EnumWindows 原生 Z-order
        candidates.sort(key=lambda item: item[0])
        hwnd = ctypes.c_void_p(candidates[0][1])
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE only for minimized windows
        return bool(user32.SetForegroundWindow(hwnd))
    except Exception:
        return False


_VTPULSE_LAUNCHER_VERSION = "1.3.0.0"

_VTPULSE_LAUNCHER_CS = r'''using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;

[assembly: AssemblyTitle("VTPulse")]
[assembly: AssemblyProduct("VTPulse")]
[assembly: AssemblyDescription("VTPulse")]
[assembly: AssemblyCompany("VTPulse")]
[assembly: AssemblyVersion("__VTPULSE_LAUNCHER_VERSION__")]
[assembly: AssemblyFileVersion("__VTPULSE_LAUNCHER_VERSION__")]

internal static class Program
{
    private const uint MB_OK = 0x00000000;
    private const uint MB_ICONERROR = 0x00000010;
    private const uint MB_ICONWARNING = 0x00000030;

    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = false)]
    private static extern int MessageBoxW(IntPtr hWnd, string lpText, string lpCaption, uint uType);

    private static void ShowMessage(string text, uint flags)
    {
        try
        {
            MessageBoxW(IntPtr.Zero, text, "VTPulse 啟動器", MB_OK | flags);
        }
        catch
        {
        }
    }

    private static string QuoteArg(string arg)
    {
        if (string.IsNullOrEmpty(arg))
        {
            return "\"\"";
        }
        bool needQuotes = false;
        for (int i = 0; i < arg.Length; i++)
        {
            char c = arg[i];
            if (char.IsWhiteSpace(c) || c == '"')
            {
                needQuotes = true;
                break;
            }
        }
        if (!needQuotes)
        {
            return arg;
        }
        StringBuilder sb = new StringBuilder();
        sb.Append('"');
        int backslashes = 0;
        for (int i = 0; i < arg.Length; i++)
        {
            char c = arg[i];
            if (c == '\\')
            {
                backslashes++;
            }
            else if (c == '"')
            {
                sb.Append('\\', backslashes * 2 + 1);
                sb.Append('"');
                backslashes = 0;
            }
            else
            {
                if (backslashes > 0)
                {
                    sb.Append('\\', backslashes);
                    backslashes = 0;
                }
                sb.Append(c);
            }
        }
        if (backslashes > 0)
        {
            sb.Append('\\', backslashes * 2);
        }
        sb.Append('"');
        return sb.ToString();
    }

    private static string JoinArgs(string[] args)
    {
        if (args == null || args.Length == 0)
        {
            return string.Empty;
        }
        StringBuilder sb = new StringBuilder();
        for (int i = 0; i < args.Length; i++)
        {
            if (i > 0)
            {
                sb.Append(' ');
            }
            sb.Append(QuoteArg(args[i]));
        }
        return sb.ToString();
    }

    private static bool HasUnsafeArgChars(string[] args)
    {
        if (args == null)
        {
            return false;
        }
        for (int i = 0; i < args.Length; i++)
        {
            string a = args[i];
            if (string.IsNullOrEmpty(a))
            {
                continue;
            }
            if (a.IndexOf('\r') >= 0 || a.IndexOf('\n') >= 0 || a.IndexOf('\0') >= 0)
            {
                return true;
            }
        }
        return false;
    }

    [STAThread]
    private static int Main(string[] args)
    {
        string baseDir = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\', '/');
        if (baseDir.Length == 2 && baseDir[1] == ':')
        {
            baseDir += "\\";
        }
        try
        {
            string converterPy = Path.Combine(baseDir, "converter.py");
            string venvPythonw = Path.Combine(baseDir, ".venv", "Scripts", "pythonw.exe");
            string venvPython = Path.Combine(baseDir, ".venv", "Scripts", "python.exe");
            string targetExe = File.Exists(venvPythonw) ? venvPythonw : (File.Exists(venvPython) ? venvPython : null);

            if (!string.IsNullOrEmpty(targetExe) && File.Exists(converterPy))
            {
                if (HasUnsafeArgChars(args))
                {
                    ShowMessage(
                        "啟動參數包含不安全的控制字元（換行或空字元），基於安全考量已拒絕啟動。",
                        MB_ICONERROR
                    );
                    return 1;
                }
                string forwarded = JoinArgs(args);
                string fullArgs = string.IsNullOrEmpty(forwarded)
                    ? QuoteArg(converterPy)
                    : (QuoteArg(converterPy) + " " + forwarded);
                ProcessStartInfo psi = new ProcessStartInfo();
                psi.FileName = targetExe;
                psi.Arguments = fullArgs;
                psi.WorkingDirectory = baseDir;
                psi.UseShellExecute = false;
                psi.CreateNoWindow = true;
                psi.WindowStyle = ProcessWindowStyle.Hidden;
                Process.Start(psi);
                return 0;
            }

            // 僅當主程式 converter.py 仍在同目錄（例如尚未建立 .venv 的首次安裝情境）時，才退回無參數啟動批次安裝腳本；嚴禁將外部參數轉傳給 .bat 防止 cmd.exe 命令注入。
            string batPath = Path.Combine(baseDir, "00_Windows Launch Tool.bat");
            if (File.Exists(converterPy) && File.Exists(batPath))
            {
                if (args != null && args.Length > 0)
                {
                    ShowMessage(
                        "尚未偵測到 .venv 執行環境，將先無參數開啟「00_Windows Launch Tool.bat」進行初始化。\n\n"
                        + "基於安全考量，初始化期間不會將外部命令列／vtpulse:// 協定參數轉傳給批次檔，請於安裝完成後再重新操作一次。",
                        MB_ICONWARNING
                    );
                }
                ProcessStartInfo psi = new ProcessStartInfo();
                psi.FileName = batPath;
                psi.WorkingDirectory = baseDir;
                psi.UseShellExecute = true;
                Process.Start(psi);
                return 0;
            }

            ShowMessage(
                "無法啟動 VTPulse：在目前資料夾找不到主程式（converter.py）或啟動環境（.venv／00_Windows Launch Tool.bat）。\n\n"
                + "目前位置：\n" + baseDir + "\n\n"
                + "請勿將 VTPulse.exe 單獨移動或複製到桌面！\n"
                + "請將 VTPulse.exe 放回原本解壓縮的完整 VTPulse 資料夾，再對它按右鍵選擇「建立捷徑」（或「傳送到 → 桌面（建立捷徑）」）。",
                MB_ICONERROR
            );
            return 1;
        }
        catch (Exception ex)
        {
            ShowMessage(
                "啟動 VTPulse 時發生未預期的錯誤：\n" + ex.Message + "\n\n"
                + "目前位置：\n" + baseDir + "\n\n"
                + "請確認 VTPulse.exe 位於原本的專案資料夾內，或改點擊資料夾內的「00_Windows Launch Tool.bat」檢視詳細訊息。",
                MB_ICONERROR
            );
            return 1;
        }
    }
}
'''


def _get_system_windows_dir() -> Path:
    """透過 kernel32.GetSystemWindowsDirectoryW 取得真實 Windows 系統目錄（不受 WINDIR 篡改）。"""
    if sys.platform == "win32":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetSystemWindowsDirectoryW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint]
            kernel32.GetSystemWindowsDirectoryW.restype = ctypes.c_uint
            buf = ctypes.create_unicode_buffer(512)
            length = kernel32.GetSystemWindowsDirectoryW(buf, len(buf))
            if length >= len(buf):
                buf = ctypes.create_unicode_buffer(length + 1)
                length = kernel32.GetSystemWindowsDirectoryW(buf, len(buf))
            if 0 < length < len(buf) and buf.value.strip():
                return Path(buf.value.strip())
        except Exception:
            pass
    return Path(r"C:\Windows")


def _find_windows_csc_exe() -> Optional[Path]:
    """尋找 Windows 內建的 .NET Framework csc.exe（鎖定系統目錄防 PATH/WINDIR 劫持）。"""
    if sys.platform != "win32":
        return None
    win_dir = _get_system_windows_dir()
    candidates = [
        win_dir / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe",
        win_dir / "Microsoft.NET" / "Framework" / "v4.0.30319" / "csc.exe",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


def _find_windows_powershell_exe() -> Optional[Path]:
    """尋找 Windows 內建 powershell.exe 絕對路徑（鎖定系統目錄防 PATH 劫持）。"""
    win_dir = _get_system_windows_dir()
    candidates = [
        win_dir / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe",
        win_dir / "Sysnative" / "WindowsPowerShell" / "v1.0" / "powershell.exe",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


class _VS_FIXEDFILEINFO(ctypes.Structure):
    _fields_ = [
        ("dwSignature", ctypes.c_uint32),
        ("dwStrucVersion", ctypes.c_uint32),
        ("dwFileVersionMS", ctypes.c_uint32),
        ("dwFileVersionLS", ctypes.c_uint32),
        ("dwProductVersionMS", ctypes.c_uint32),
        ("dwProductVersionLS", ctypes.c_uint32),
        ("dwFileFlagsMask", ctypes.c_uint32),
        ("dwFileFlags", ctypes.c_uint32),
        ("dwFileOS", ctypes.c_uint32),
        ("dwFileType", ctypes.c_uint32),
        ("dwFileSubtype", ctypes.c_uint32),
        ("dwFileDateMS", ctypes.c_uint32),
        ("dwFileDateLS", ctypes.c_uint32),
    ]


def _read_pe_file_version(exe_path: Path) -> Optional[str]:
    """透過 Windows version.dll 讀取 PE 執行檔的 FileVersion（如 '1.1.0.0'），非 Windows 或失敗回傳 None。"""
    if sys.platform != "win32" or not exe_path.is_file():
        return None
    try:
        version_dll = ctypes.WinDLL("version", use_last_error=True)
        version_dll.GetFileVersionInfoSizeW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_uint32)]
        version_dll.GetFileVersionInfoSizeW.restype = ctypes.c_uint32
        version_dll.GetFileVersionInfoW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
        version_dll.GetFileVersionInfoW.restype = ctypes.c_int
        version_dll.VerQueryValueW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_uint32),
        ]
        version_dll.VerQueryValueW.restype = ctypes.c_int

        dummy = ctypes.c_uint32(0)
        size = version_dll.GetFileVersionInfoSizeW(str(exe_path), ctypes.byref(dummy))
        if not size:
            return None
        buf = ctypes.create_string_buffer(size)
        if not version_dll.GetFileVersionInfoW(str(exe_path), 0, size, buf):
            return None
        ptr = ctypes.c_void_p()
        val_len = ctypes.c_uint32(0)
        if not version_dll.VerQueryValueW(buf, "\\", ctypes.byref(ptr), ctypes.byref(val_len)):
            return None
        if not ptr.value or val_len.value < ctypes.sizeof(_VS_FIXEDFILEINFO):
            return None
        info = ctypes.cast(ptr, ctypes.POINTER(_VS_FIXEDFILEINFO)).contents
        if info.dwSignature != 0xFEEF04BD:
            return None
        major = (info.dwFileVersionMS >> 16) & 0xFFFF
        minor = info.dwFileVersionMS & 0xFFFF
        build = (info.dwFileVersionLS >> 16) & 0xFFFF
        rev = info.dwFileVersionLS & 0xFFFF
        return f"{major}.{minor}.{build}.{rev}"
    except Exception:
        return None


def _emit_launcher_log(log: Optional[Callable[[str], None]], message: str) -> None:
    if log is not None:
        try:
            log(message)
            return
        except Exception:
            pass
    try:
        sys.stderr.write(message + "\n")
    except Exception:
        pass


_LAUNCHER_BUILD_LOCK = threading.Lock()


def build_vtpulse_launcher_exe(
    project_root: Path,
    force: bool = False,
    log: Optional[Callable[[str], None]] = None,
) -> Optional[Path]:
    """利用 Windows 內建 csc.exe 編譯無主控台原生啟動器 VTPulse.exe（執行緒安全、防 csc.rsp 干擾與路徑脫敏）。"""
    if sys.platform != "win32":
        return None
    root = Path(project_root).resolve()
    exe_path = root / "VTPulse.exe"
    with _LAUNCHER_BUILD_LOCK:
        if not force and exe_path.is_file() and exe_path.stat().st_size > 2048:
            cur_ver = _read_pe_file_version(exe_path)
            if cur_ver == _VTPULSE_LAUNCHER_VERSION:
                return exe_path
            _emit_launcher_log(
                log,
                _bt(
                    "launcher_rebuild_outdated",
                    current=cur_ver or "unknown",
                    target=_VTPULSE_LAUNCHER_VERSION,
                ),
            )
        csc_exe = _find_windows_csc_exe()
        if csc_exe is None:
            _emit_launcher_log(log, _bt("launcher_csc_missing"))
            return exe_path if exe_path.is_file() else None
        tmp_cs: Optional[Path] = None
        tmp_exe: Optional[Path] = None
        try:
            cs_source = _VTPULSE_LAUNCHER_CS.replace(
                "__VTPULSE_LAUNCHER_VERSION__", _VTPULSE_LAUNCHER_VERSION
            )
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".cs", prefix="vtpulse_launcher_", encoding="utf-8-sig", delete=False
            ) as f:
                f.write(cs_source)
                tmp_cs = Path(f.name)
            tmp_exe = root / f"VTPulse.{os.getpid()}.{threading.get_ident()}.exe.tmp"
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            csc_args = [
                str(csc_exe),
                "/nologo",
                "/noconfig",
                "/reference:System.dll",
                "/utf8output",
                "/codepage:65001",
                "/target:winexe",
                "/optimize+",
            ]
            ico_path = root / "assets" / "vtpulse.ico"
            if ico_path.is_file():
                csc_args.append(f"/win32icon:{ico_path}")
            csc_args.extend([f"/out:{tmp_exe}", str(tmp_cs)])
            res = subprocess.run(
                csc_args,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                creationflags=creationflags,
            )
            if res.returncode == 0 and tmp_exe.is_file() and tmp_exe.stat().st_size > 2048:
                last_perm_exc: Optional[PermissionError] = None
                for attempt in range(5):
                    try:
                        os.replace(str(tmp_exe), str(exe_path))
                        return exe_path
                    except PermissionError as exc:
                        last_perm_exc = exc
                        if attempt < 4:
                            time.sleep(0.05 * (attempt + 1))
                if last_perm_exc is not None:
                    _emit_launcher_log(
                        log,
                        _bt(
                            "launcher_replace_locked",
                            error=_sanitize_bridge_log_text(str(last_perm_exc)),
                        ),
                    )
                    return exe_path if exe_path.is_file() else None
            detail = _sanitize_bridge_log_text((res.stderr or res.stdout or "").strip())
            if len(detail) > 400:
                detail = detail[:400] + "..."
            _emit_launcher_log(
                log,
                _bt("launcher_compile_failed", code=res.returncode, detail=detail or "no compiler output"),
            )
        except Exception as exc:
            _emit_launcher_log(
                log,
                _bt("launcher_build_exception", error=_sanitize_bridge_log_text(str(exc))),
            )
        finally:
            for p in (tmp_cs, tmp_exe):
                if p is not None and p.exists():
                    try:
                        p.unlink()
                    except OSError:
                        pass
        return exe_path if exe_path.is_file() else None


def register_vtpulse_url_protocol(
    project_root: Path,
    log: Optional[Callable[[str], None]] = None,
) -> bool:
    """於目前 Windows 使用者登錄檔註冊 vtpulse:// 通訊協定（免系統管理員權限，絕不將 .bat 註冊為處理器）。"""
    if sys.platform != "win32":
        return False
    try:
        import winreg  # type: ignore
    except Exception as exc:
        if log:
            log(tr_log(f"[警告] 無法匯入 winreg，略過 vtpulse:// 通訊協定註冊：{exc}"))
        return False
    try:
        root = Path(project_root).resolve()
        converter_py = root / "converter.py"
        venv_pythonw = root / ".venv" / "Scripts" / "pythonw.exe"
        venv_python = root / ".venv" / "Scripts" / "python.exe"

        launcher_exe = build_vtpulse_launcher_exe(root, log=log)
        if launcher_exe is not None and launcher_exe.is_file():
            cmd_str = f'"{launcher_exe}" "%1"'
        elif venv_pythonw.is_file() and converter_py.is_file():
            cmd_str = f'"{venv_pythonw}" "{converter_py}" "%1"'
        elif venv_python.is_file() and converter_py.is_file():
            cmd_str = f'"{venv_python}" "{converter_py}" "%1"'
        elif converter_py.is_file():
            py_exe = Path(sys.executable)
            pyw = py_exe.with_name("pythonw.exe")
            use_py = pyw if pyw.is_file() else py_exe
            cmd_str = f'"{use_py}" "{converter_py}" "%1"'
        else:
            return False

        base_key = r"Software\Classes\vtpulse"
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base_key) as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, "URL:VTPulse Protocol")
            winreg.SetValueEx(k, "URL Protocol", 0, winreg.REG_SZ, "")
            winreg.SetValueEx(k, "FriendlyTypeName", 0, winreg.REG_SZ, "VTPulse")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base_key + r"\Application") as k_app:
            winreg.SetValueEx(k_app, "ApplicationName", 0, winreg.REG_SZ, "VTPulse")
            winreg.SetValueEx(k_app, "ApplicationDescription", 0, winreg.REG_SZ, "VTPulse")
        if launcher_exe is not None and launcher_exe.is_file():
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base_key + r"\DefaultIcon") as k_ico:
                winreg.SetValueEx(k_ico, "", 0, winreg.REG_SZ, f'"{launcher_exe}",0')
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base_key + r"\shell\open\command") as k_cmd:
            winreg.SetValueEx(k_cmd, "", 0, winreg.REG_SZ, cmd_str)
        return True
    except Exception as exc:
        if log:
            log(tr_log(f"[警告] 註冊 vtpulse:// 通訊協定失敗（可能受防毒軟體或系統原則阻擋）：{exc}"))
        return False


def _resolve_windows_desktop_dir() -> Optional[Path]:
    """透過 Windows Shell API（SHGetFolderPathW，支援 OneDrive 重導向桌面）取得真實桌面路徑。"""
    if sys.platform != "win32":
        return None
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.SHGetFolderPathW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_wchar_p,
        ]
        shell32.SHGetFolderPathW.restype = ctypes.c_long
        buf = ctypes.create_unicode_buffer(1024)
        # CSIDL_DESKTOPDIRECTORY = 0x0010, SHGFP_TYPE_CURRENT = 0
        hr = shell32.SHGetFolderPathW(None, 0x0010, None, 0, buf)
        if hr == 0 and buf.value.strip():
            return Path(buf.value.strip())
    except Exception:
        pass
    try:
        ps_exe = _find_windows_powershell_exe()
        if ps_exe is None:
            return None
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        ps_cmd = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "$OutputEncoding = [System.Text.Encoding]::UTF8; "
            "[Environment]::GetFolderPath('Desktop')"
        )
        res = subprocess.run(
            [
                str(ps_exe),
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                ps_cmd,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=creationflags,
        )
        out = (res.stdout or "").strip()
        if res.returncode == 0 and out:
            return Path(out)
    except Exception:
        pass
    return None


def _resolve_linux_desktop_dir(home: Path) -> Path:
    """解析 ~/.config/user-dirs.dirs 中的 XDG_DESKTOP_DIR，無設定則退回 ~/Desktop。"""
    user_dirs = home / ".config" / "user-dirs.dirs"
    if user_dirs.is_file():
        try:
            for raw_line in user_dirs.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or not line.startswith("XDG_DESKTOP_DIR="):
                    continue
                val = line.split("=", 1)[1].strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                    val = val[1:-1]
                val = val.replace("$HOME", str(home)).replace("${HOME}", str(home))
                if val:
                    return Path(val)
        except OSError:
            pass
    return home / "Desktop"


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _posix_single_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def _desktop_exec_quote(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
    )
    return f'"{escaped}"'


def _write_shortcut_marker(marker: Path) -> None:
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("1\n", encoding="utf-8")
    except OSError:
        pass


def ensure_desktop_shortcut_once(
    project_root: Path,
    log: Optional[Callable[[str], None]] = None,
    *,
    desktop_dir: Optional[Path] = None,
    marker_path: Optional[Path] = None,
    platform_override: Optional[str] = None,
    home_dir: Optional[Path] = None,
) -> bool:
    """
    跨平台（Windows／macOS／Linux）首次啟動自動建立桌面捷徑，僅執行一次並尊重使用者刪除。
    任何權限不足或無桌面目錄情境皆安全略過並記錄一行日誌，絕不阻斷主程式啟動。
    """
    root = Path(project_root).resolve()
    plat = (platform_override or sys.platform).lower()
    marker = Path(marker_path) if marker_path is not None else (root / "cache" / ".desktop_shortcut_created")
    if marker.is_file():
        return False

    home = Path(home_dir) if home_dir is not None else Path.home()
    try:
        if desktop_dir is not None:
            desk: Optional[Path] = Path(desktop_dir)
        elif plat.startswith("win"):
            desk = _resolve_windows_desktop_dir()
        elif plat == "darwin":
            desk = home / "Desktop"
        elif plat.startswith("linux"):
            desk = _resolve_linux_desktop_dir(home)
        else:
            return False

        if desk is None or not desk.is_dir():
            return False

        if plat.startswith("win"):
            shortcut_path = desk / "VTPulse.lnk"
            if shortcut_path.exists():
                _write_shortcut_marker(marker)
                return False
            exe_target = root / "VTPulse.exe"
            bat_target = root / "00_Windows Launch Tool.bat"
            target_path = exe_target if exe_target.is_file() else bat_target
            if not target_path.is_file():
                return False
            ps_exe = _find_windows_powershell_exe()
            if ps_exe is None:
                _emit_launcher_log(log, _bt("shortcut_failed", error="powershell.exe not found"))
                return False
            ico_path = root / "assets" / "vtpulse.ico"
            icon_loc = (
                f"{ico_path},0"
                if ico_path.is_file()
                else (f"{exe_target},0" if exe_target.is_file() else "")
            )
            # 以環境變數傳入路徑並搭配靜態 PowerShell 腳本，杜絕 Unicode 智慧引號與特殊字元注入
            ps_script = (
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                "$OutputEncoding = [System.Text.Encoding]::UTF8; "
                "$ws = New-Object -ComObject WScript.Shell; "
                "$sc = $ws.CreateShortcut($env:VTPULSE_SC_PATH); "
                "$sc.TargetPath = $env:VTPULSE_SC_TARGET; "
                "$sc.WorkingDirectory = $env:VTPULSE_SC_WORKDIR; "
                "if ($env:VTPULSE_SC_ICON) { $sc.IconLocation = $env:VTPULSE_SC_ICON }; "
                "$sc.Save()"
            )
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            env = os.environ.copy()
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            env["VTPULSE_SC_PATH"] = str(shortcut_path)
            env["VTPULSE_SC_TARGET"] = str(target_path)
            env["VTPULSE_SC_WORKDIR"] = str(root)
            env["VTPULSE_SC_ICON"] = icon_loc
            res = subprocess.run(
                [
                    str(ps_exe),
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-Command",
                    ps_script,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                env=env,
                creationflags=creationflags,
            )
            if res.returncode != 0 or not shortcut_path.is_file():
                err = _sanitize_bridge_log_text(
                    (res.stderr or res.stdout or f"exit={res.returncode}").strip()
                )
                _emit_launcher_log(log, _bt("shortcut_failed", error=err[:240]))
                return False
            _write_shortcut_marker(marker)
            _emit_launcher_log(log, _bt("shortcut_created", path=str(shortcut_path)))
            return True

        if plat == "darwin":
            shortcut_path = desk / "VTPulse.command"
            if shortcut_path.exists():
                _write_shortcut_marker(marker)
                return False
            mac_target = root / "00_macOS Launch Tool.command"
            if mac_target.is_file():
                try:
                    os.chmod(mac_target, 0o755)
                except OSError:
                    pass
            content = (
                "#!/bin/bash\n"
                f"exec {_posix_single_quote(str(mac_target))} \"$@\"\n"
            )
            shortcut_path.write_bytes(content.encode("utf-8"))
            try:
                os.chmod(shortcut_path, 0o755)
            except OSError:
                pass
            _write_shortcut_marker(marker)
            _emit_launcher_log(log, _bt("shortcut_created", path=str(shortcut_path)))
            return True

        if plat.startswith("linux"):
            shortcut_path = desk / "VTPulse.desktop"
            if shortcut_path.exists():
                _write_shortcut_marker(marker)
                return False
            linux_target = root / "00_Linux Launch Tool.sh"
            if linux_target.is_file():
                try:
                    os.chmod(linux_target, 0o755)
                except OSError:
                    pass
            icon_file = root / "assets" / "vtpulse.png"
            if not icon_file.is_file():
                icon_file = root / "assets" / "vtpulse.ico"
            lines = [
                "[Desktop Entry]",
                "Type=Application",
                "Name=VTPulse",
                f"Path={root}",
                f"Exec={_desktop_exec_quote(str(linux_target))}",
                "Terminal=true",
            ]
            if icon_file.is_file():
                lines.append(f"Icon={icon_file}")
            shortcut_path.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
            try:
                os.chmod(shortcut_path, 0o755)
            except OSError:
                pass
            _write_shortcut_marker(marker)
            _emit_launcher_log(log, _bt("shortcut_created", path=str(shortcut_path)))
            return True
    except Exception as exc:
        _emit_launcher_log(log, _bt("shortcut_failed", error=str(exc)))
    return False


def generate_bridge_token() -> str:
    """產生適合本機擴充功能使用的高熵隨機 Token。"""
    import secrets

    return secrets.token_urlsafe(32)


_PAIRING_CONFIG_LOCK = threading.Lock()


def _tighten_file_acl_best_effort(path: Path) -> None:
    """盡力將本機配對檔權限收緊為僅當前使用者（及 Windows SYSTEM/Administrators）可存取。"""
    try:
        if os.name != "nt":
            os.chmod(str(path), 0o600)
            return
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

        kernel32.GetCurrentProcess.argtypes = []
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p

        advapi32.OpenProcessToken.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        advapi32.OpenProcessToken.restype = ctypes.c_int
        advapi32.GetTokenInformation.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        advapi32.GetTokenInformation.restype = ctypes.c_int
        advapi32.ConvertSidToStringSidW.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        advapi32.ConvertSidToStringSidW.restype = ctypes.c_int
        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_uint32),
        ]
        advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = ctypes.c_int
        advapi32.GetSecurityDescriptorDacl.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_int),
        ]
        advapi32.GetSecurityDescriptorDacl.restype = ctypes.c_int
        advapi32.SetNamedSecurityInfoW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        advapi32.SetNamedSecurityInfoW.restype = ctypes.c_uint32

        token_handle = ctypes.c_void_p()
        sid_str_ptr = ctypes.c_void_p()
        sd_ptr = ctypes.c_void_p()
        try:
            # TOKEN_QUERY = 0x0008, TokenUser = 1
            if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token_handle)):
                return
            needed = ctypes.c_uint32(0)
            advapi32.GetTokenInformation(token_handle, 1, None, 0, ctypes.byref(needed))
            if not needed.value:
                return
            info_buf = ctypes.create_string_buffer(needed.value)
            if not advapi32.GetTokenInformation(token_handle, 1, info_buf, needed.value, ctypes.byref(needed)):
                return
            # TOKEN_USER 首欄位即 PSID（指標大小）
            user_sid = ctypes.c_void_p.from_buffer(info_buf)
            if not user_sid.value:
                return
            if not advapi32.ConvertSidToStringSidW(user_sid, ctypes.byref(sid_str_ptr)) or not sid_str_ptr.value:
                return
            sid_text = ctypes.wstring_at(sid_str_ptr.value)
            if not sid_text:
                return
            sddl = f"D:P(A;;FA;;;{sid_text})(A;;FA;;;SY)(A;;FA;;;BA)"
            # SDDL_REVISION_1 = 1
            if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                sddl, 1, ctypes.byref(sd_ptr), None
            ) or not sd_ptr.value:
                return
            dacl_present = ctypes.c_int(0)
            dacl_ptr = ctypes.c_void_p()
            dacl_defaulted = ctypes.c_int(0)
            if not advapi32.GetSecurityDescriptorDacl(
                sd_ptr,
                ctypes.byref(dacl_present),
                ctypes.byref(dacl_ptr),
                ctypes.byref(dacl_defaulted),
            ) or not dacl_present.value:
                return
            # SE_FILE_OBJECT = 1, DACL_SECURITY_INFORMATION = 0x4, PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
            advapi32.SetNamedSecurityInfoW(
                str(path),
                1,
                0x80000004,
                None,
                None,
                dacl_ptr,
                None,
            )
        finally:
            if sid_str_ptr.value:
                kernel32.LocalFree(sid_str_ptr)
            if sd_ptr.value:
                kernel32.LocalFree(sd_ptr)
            if token_handle.value:
                kernel32.CloseHandle(token_handle)
    except Exception:
        pass


def write_bridge_pairing_config(
    config_path: Path,
    port: int,
    token: str,
    ui_language: Optional[str] = None,
) -> None:
    """以 UTF-8 執行緒安全原子更新擴充功能使用的本機配對檔（驗證埠號與 Token、拒 symlink、fsync 並收緊權限）。"""
    import time as _time

    if isinstance(port, bool):
        raise ValueError(_bt("port_range"))
    try:
        port_int = int(port)
    except (TypeError, ValueError) as exc:
        raise ValueError(_bt("port_range")) from exc
    if not (1024 <= port_int <= 65535):
        raise ValueError(_bt("port_range"))

    if not isinstance(token, str) or not token.strip():
        raise ValueError(_bt("invalid_token"))
    token_str = token.strip()

    try:
        from i18n import get_language as _get_lang
        cur_lang = ui_language or _get_lang()
    except Exception:
        cur_lang = ui_language or "zh-TW"

    path = Path(config_path)
    if path.is_symlink() or path.parent.is_symlink():
        raise OSError("Refusing to write bridge pairing config via symlink")
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {"port": port_int, "token": token_str, "ui_language": str(cur_lang)},
        ensure_ascii=False,
        indent=2,
    )
    with _PAIRING_CONFIG_LOCK:
        if path.is_symlink():
            raise OSError("Refusing to write bridge pairing config via symlink")
        temp_path = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            with open(temp_path, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            _tighten_file_acl_best_effort(temp_path)
            if path.is_symlink():
                raise OSError("Refusing to write bridge pairing config via symlink")
            last_exc: Optional[OSError] = None
            for _ in range(5):
                try:
                    os.replace(str(temp_path), str(path))
                    last_exc = None
                    break
                except PermissionError as exc:
                    last_exc = exc
                    _time.sleep(0.02)
            if last_exc is not None:
                raise last_exc
            _tighten_file_acl_best_effort(path)
        finally:
            try:
                if temp_path.exists():
                    temp_path.unlink()
            except OSError:
                pass


def _is_disallowed_ip(ip_obj: Any) -> bool:
    """檢查 IP 是否為非公網位址（not is_global 疊加封鎖 site-local、內嵌 IPv4、NAT64 與 CGNAT）。"""
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None and _is_disallowed_ip(ip_obj.ipv4_mapped):
            return True
        if ip_obj.sixtofour is not None and _is_disallowed_ip(ip_obj.sixtofour):
            return True
        if ip_obj.teredo is not None:
            teredo_server, teredo_client = ip_obj.teredo
            if _is_disallowed_ip(teredo_server) or _is_disallowed_ip(teredo_client):
                return True
        if ip_obj in _NAT64_WELL_KNOWN_NETWORK or ip_obj in _NAT64_LOCAL_USE_NETWORK:
            return True
        if getattr(ip_obj, "is_site_local", False):
            return True
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NETWORK:
        return True
    if not getattr(ip_obj, "is_global", False):
        return True
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return True
    return False


def _try_parse_nonstandard_ipv4(host: str) -> Optional[ipaddress.IPv4Address]:
    """解析可能用於繞過 SSRF 檢查的十進位／十六進位／八進位／簡寫 IPv4 位址。"""
    parts = host.split(".")
    if not parts or len(parts) > 4:
        return None
    nums: list[int] = []
    for seg in parts:
        if not seg:
            return None
        try:
            if seg.startswith(("0x", "0X")):
                val = int(seg, 16)
            elif len(seg) > 1 and seg.startswith("0") and all(ch in "01234567" for ch in seg):
                val = int(seg, 8)
            elif seg.isdigit():
                val = int(seg, 10)
            else:
                return None
        except ValueError:
            return None
        if val < 0:
            return None
        nums.append(val)
    try:
        if len(nums) == 1:
            addr_int = nums[0]
        elif len(nums) == 2:
            if nums[0] > 0xFF or nums[1] > 0xFFFFFF:
                return None
            addr_int = (nums[0] << 24) | nums[1]
        elif len(nums) == 3:
            if nums[0] > 0xFF or nums[1] > 0xFF or nums[2] > 0xFFFF:
                return None
            addr_int = (nums[0] << 24) | (nums[1] << 16) | nums[2]
        else:
            if any(v > 0xFF for v in nums):
                return None
            addr_int = (nums[0] << 24) | (nums[1] << 16) | (nums[2] << 8) | nums[3]
        if 0 <= addr_int <= 0xFFFFFFFF:
            return ipaddress.IPv4Address(addr_int)
    except ValueError:
        return None
    return None


_NUMERIC_HOST_SEGMENT_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|[0-9]+)$")


def _is_ambiguous_nonstandard_ipv4(host: str) -> bool:
    """判定主機名稱是否為有歧義的非標準 IPv4（八進位／十六進位／整數／簡寫／前導零／純數字 TLD）。"""
    if _try_parse_nonstandard_ipv4(host) is not None:
        return True
    parts = host.split(".")
    if not parts or any(not seg for seg in parts):
        return True
    # 任何 1..4 段全為數字／十六進位（含前導零如 08.8.8.8、簡寫 1.1、整數 16843009）
    if len(parts) <= 4 and all(_NUMERIC_HOST_SEGMENT_RE.match(seg) for seg in parts):
        return True
    # 合法網域 TLD 不可全為數字或 0x 十六進位
    if _NUMERIC_HOST_SEGMENT_RE.match(parts[-1]):
        return True
    return False


def _is_valid_bridge_url(raw_url: str) -> bool:
    """檢查橋接傳入之目標網址是否為合法公開 http/https 網址（嚴格拒控制字元、空白、反斜線、userinfo、Zone ID、非法埠與歧義 IP）。"""
    u = str(raw_url or "").strip()
    if not u or "\\" in u:
        return False
    if any(ch.isspace() or ord(ch) < 32 or 0x7F <= ord(ch) <= 0x9F for ch in u):
        return False
    try:
        parsed = urlsplit(u)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    raw_host = (parsed.hostname or "").strip().lower()
    if not raw_host or "%" in raw_host or "%" in (parsed.netloc or ""):
        return False
    if raw_host.startswith(".") or ".." in raw_host:
        return False
    host = raw_host[:-1] if raw_host.endswith(".") else raw_host
    if not host:
        return False
    if ":" in host:
        try:
            ip_obj = ipaddress.IPv6Address(host)
        except ValueError:
            return False
        return not _is_disallowed_ip(ip_obj)
    try:
        host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return False
    if not host or any(ch.isspace() or ord(ch) < 32 or ord(ch) >= 127 for ch in host):
        return False
    if host in ("localhost", "localhost.localdomain") or host.endswith(".localhost") or host.endswith(".local"):
        return False
    try:
        ip_v4 = ipaddress.IPv4Address(host)
        return not _is_disallowed_ip(ip_v4)
    except ValueError:
        pass
    if _is_ambiguous_nonstandard_ipv4(host):
        return False
    return True


def _resolve_public_host_ips(host: str) -> list[str]:
    """解析主機並回傳已驗證的公網 IP 清單；失敗、為空或任一結果落入禁止網段即回傳空清單（fail-closed）。"""
    raw_h = str(host or "").strip().lower()
    if not raw_h or "%" in raw_h or raw_h.startswith(".") or ".." in raw_h:
        return []
    h = raw_h[:-1] if raw_h.endswith(".") else raw_h
    if not h:
        return []
    if ":" in h:
        try:
            ip6 = ipaddress.IPv6Address(h)
        except ValueError:
            return []
        return [] if _is_disallowed_ip(ip6) else [str(ip6)]
    try:
        h_ascii = h.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return []
    if not h_ascii or h_ascii in ("localhost", "localhost.localdomain") or h_ascii.endswith(".localhost") or h_ascii.endswith(".local"):
        return []
    try:
        ip4 = ipaddress.IPv4Address(h_ascii)
        return [] if _is_disallowed_ip(ip4) else [str(ip4)]
    except ValueError:
        pass
    if _is_ambiguous_nonstandard_ipv4(h_ascii):
        return []
    try:
        infos = socket.getaddrinfo(h_ascii, None, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return []
    if not infos:
        return []
    verified_ips: list[str] = []
    seen: set[str] = set()
    for info in infos:
        try:
            sockaddr = info[4]
            addr = str(sockaddr[0]).split("%", 1)[0]
            ip_obj = ipaddress.ip_address(addr)
        except (ValueError, IndexError, TypeError):
            return []
        if _is_disallowed_ip(ip_obj):
            return []
        ip_str = str(ip_obj)
        if ip_str not in seen:
            seen.add(ip_str)
            verified_ips.append(ip_str)
    return verified_ips


def _host_resolves_to_disallowed_ip(host: str) -> bool:
    """以 DNS 解析結果檢查主機（fail-closed：解析失敗、結果為空或任一 IP 落於非公網即拒絕）。"""
    return len(_resolve_public_host_ips(host)) == 0


def _is_valid_bridge_url_resolved(raw_url: str) -> bool:
    """_is_valid_bridge_url() 加上 fail-closed DNS 解析後公網 IP 檢查（連線前與每次重導向前使用）。"""
    if not _is_valid_bridge_url(raw_url):
        return False
    try:
        host = urlsplit(str(raw_url).strip()).hostname or ""
    except ValueError:
        return False
    return not _host_resolves_to_disallowed_ip(host)


_STATIC_NON_VIDEO_EXTS = frozenset({
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg", ".avif", ".ico", ".bmp", ".tif", ".tiff",
    ".css", ".js", ".mjs", ".woff", ".woff2", ".ttf", ".otf", ".eot", ".map", ".pdf", ".zip",
})
_VIDEO_MEDIA_EXTS = frozenset({
    ".mp4", ".m3u8", ".mpd", ".webm", ".mkv", ".mov", ".m4v", ".ts", ".flv",
    ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".flac",
})
_KNOWN_VIDEO_PLATFORM_HOSTS = (
    "youtube.com", "youtu.be", "twitch.tv", "bilibili.com", "b23.tv",
    "x.com", "twitter.com", "instagram.com", "facebook.com", "fb.watch",
    "tiktok.com", "douyin.com", "threads.net", "threads.com",
    "nicovideo.jp", "vimeo.com", "dailymotion.com", "weibo.com",
)
_KNOWN_AVATAR_IMAGE_HOST_RE = re.compile(
    r"(?:^|\.)(?:yt3\.ggpht\.com|yt3\.googleusercontent\.com|i\.ytimg\.com|"
    r"pbs\.twimg\.com/profile_images|abs\.twimg\.com|"
    r"static-cdn\.jtvnw\.net/jtv_user_pictures|i\d*\.hdslb\.com/bfs/face|"
    r"avatars\.githubusercontent\.com)",
    re.I,
)
_BLOCKED_MEDIA_MIME_PREFIXES = ("image/", "font/")
_BLOCKED_MEDIA_MIMES = frozenset({
    "text/css",
    "text/javascript",
    "application/javascript",
    "application/x-javascript",
    "application/ecmascript",
    "application/pdf",
    "application/zip",
    "application/x-zip-compressed",
    "application/font-woff",
    "application/font-woff2",
})


def _sanitize_bridge_header_str(value: Any, max_len: int = 512) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    cleaned = "".join(ch for ch in raw if ord(ch) >= 32 and ord(ch) != 127)
    return cleaned[:max_len].strip()


MAX_BRIDGE_URL_LEN = 2048


def _validate_bridge_url_with_cache(
    raw_url: Any,
    *,
    local_only: bool = False,
    dns_cache: Optional[dict[str, bool]] = None,
    deadline: Optional[float] = None,
    max_len: int = MAX_BRIDGE_URL_LEN,
) -> bool:
    """驗證公開網址（含長度上限、僅本機模式免外連 DNS、主機 DNS 去重快取與總時間預算）。"""
    if not isinstance(raw_url, str):
        return False
    u = raw_url.strip()
    if not u or len(u) > max_len:
        return False
    if not _is_valid_bridge_url(u):
        return False
    if local_only:
        return True
    try:
        host = (urlsplit(u).hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return False
    if not host:
        return False
    if dns_cache is not None and host in dns_cache:
        return dns_cache[host]
    if deadline is not None and time.monotonic() >= deadline:
        return False
    ok = not _host_resolves_to_disallowed_ip(host)
    if dns_cache is not None:
        dns_cache[host] = ok
    return ok


def _extract_optional_http_headers(
    body: Mapping[str, Any],
    *,
    local_only: bool = False,
    dns_cache: Optional[dict[str, bool]] = None,
    deadline: Optional[float] = None,
) -> tuple[str, str]:
    """萃取並驗證選填的防盜鏈 referer／page_url（含 DNS SSRF 檢核與僅本機模式免外連）與 user_agent。"""
    raw_ref_val = body.get("referer") if body.get("referer") is not None else body.get("page_url")
    raw_ref = raw_ref_val.strip() if isinstance(raw_ref_val, str) else ""
    referer = (
        raw_ref
        if (
            raw_ref
            and _validate_bridge_url_with_cache(
                raw_ref,
                local_only=local_only,
                dns_cache=dns_cache,
                deadline=deadline,
                max_len=MAX_BRIDGE_URL_LEN,
            )
        )
        else ""
    )
    user_agent = _sanitize_bridge_header_str(body.get("user_agent"), max_len=512)
    return referer, user_agent


def is_major_video_platform_url(raw_url: str) -> bool:
    try:
        host = (urlsplit(str(raw_url or "").strip()).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if not host:
        return False
    return any(host == dom or host.endswith("." + dom) for dom in _KNOWN_VIDEO_PLATFORM_HOSTS)


def _is_blocked_non_video_content_type(content_type: str) -> bool:
    mime = str(content_type or "").split(";", 1)[0].strip().lower()
    if not mime:
        return False
    if mime in _BLOCKED_MEDIA_MIMES:
        return True
    return any(mime.startswith(pfx) for pfx in _BLOCKED_MEDIA_MIME_PREFIXES)


class _BlockedPublicURLError(urllib.error.URLError):
    """目標網址或重導向目的地違反公開網址／SSRF 防護規則。"""


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """將 TCP 連線釘選至已驗證公網 IP，保留原始 Host 標頭以防 DNS Rebinding TOCTOU。"""

    def __init__(self, host: str, *args: Any, pinned_ips: Sequence[str] = (), **kwargs: Any) -> None:
        self._pinned_ips: tuple[str, ...] = tuple(pinned_ips)
        super().__init__(host, *args, **kwargs)

    def connect(self) -> None:
        if not self._pinned_ips:
            raise _BlockedPublicURLError("No verified public IP available")
        last_err: Optional[OSError] = None
        for ip in self._pinned_ips:
            try:
                self.sock = socket.create_connection((ip, self.port), self.timeout, self.source_address)
                return
            except OSError as exc:
                last_err = exc
        if last_err is not None:
            raise last_err
        raise _BlockedPublicURLError("No verified public IP available")


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """將 TLS/TCP 連線釘選至已驗證公網 IP，保留原始網域作為 TLS SNI 與 Host 標頭。"""

    def __init__(self, host: str, *args: Any, pinned_ips: Sequence[str] = (), **kwargs: Any) -> None:
        self._pinned_ips: tuple[str, ...] = tuple(pinned_ips)
        super().__init__(host, *args, **kwargs)

    def connect(self) -> None:
        if not self._pinned_ips:
            raise _BlockedPublicURLError("No verified public IP available")
        last_err: Optional[OSError] = None
        raw_sock: Optional[socket.socket] = None
        for ip in self._pinned_ips:
            try:
                raw_sock = socket.create_connection((ip, self.port), self.timeout, self.source_address)
                break
            except OSError as exc:
                last_err = exc
        if raw_sock is None:
            if last_err is not None:
                raise last_err
            raise _BlockedPublicURLError("No verified public IP available")
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
        except Exception:
            try:
                raw_sock.close()
            except OSError:
                pass
            raise


class _PinnedPublicHTTPHandler(urllib.request.HTTPHandler):
    """將 HTTP 連線釘選至當次驗證通過之公網 IP，消除 DNS Rebinding TOCTOU。"""

    def http_open(self, req: Any) -> Any:
        target = str(getattr(req, "full_url", "") or "")
        if not _is_valid_bridge_url(target):
            raise _BlockedPublicURLError("Blocked non-public URL")
        parsed = urlsplit(target)
        ips = _resolve_public_host_ips(parsed.hostname or "")
        if not ips:
            raise _BlockedPublicURLError("Blocked non-public URL")

        def _conn_factory(host: str, **kwargs: Any) -> _PinnedHTTPConnection:
            return _PinnedHTTPConnection(host, pinned_ips=ips, **kwargs)

        return self.do_open(_conn_factory, req)


class _PinnedPublicHTTPSHandler(urllib.request.HTTPSHandler):
    """將 HTTPS 連線釘選至當次驗證通過之公網 IP 並維持原始 SNI 驗證。"""

    def https_open(self, req: Any) -> Any:
        target = str(getattr(req, "full_url", "") or "")
        if not _is_valid_bridge_url(target):
            raise _BlockedPublicURLError("Blocked non-public URL")
        parsed = urlsplit(target)
        ips = _resolve_public_host_ips(parsed.hostname or "")
        if not ips:
            raise _BlockedPublicURLError("Blocked non-public URL")

        def _conn_factory(host: str, **kwargs: Any) -> _PinnedHTTPSConnection:
            return _PinnedHTTPSConnection(host, pinned_ips=ips, **kwargs)

        return self.do_open(
            _conn_factory,
            req,
            context=self._context,
            check_hostname=self._check_hostname,
        )


def _url_origin_tuple(raw_url: str) -> tuple[str, str, int]:
    parsed = urlsplit(str(raw_url or ""))
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower().rstrip(".")
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, host, int(port)


_CROSS_ORIGIN_STRIP_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie"})


class _SafePublicRedirectHandler(urllib.request.HTTPRedirectHandler):
    """在 HTTP 重導向前驗證公開 URL、阻擋 HTTPS 降級、跨 origin 清機密標頭、保留 HEAD 並限制次數。"""

    max_redirections = 5
    max_repeats = 2

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        if not _is_valid_bridge_url_resolved(newurl):
            if fp is not None:
                try:
                    fp.close()
                except Exception:
                    pass
            raise _BlockedPublicURLError("Blocked non-public redirect target")

        old_url = str(getattr(req, "full_url", "") or "")
        old_origin = _url_origin_tuple(old_url)
        new_origin = _url_origin_tuple(newurl)
        if old_origin[0] == "https" and new_origin[0] != "https":
            if fp is not None:
                try:
                    fp.close()
                except Exception:
                    pass
            raise _BlockedPublicURLError("Blocked HTTPS downgrade redirect")

        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None

        try:
            orig_method = str(req.get_method() or "").upper()
        except Exception:
            orig_method = ""
        if orig_method == "HEAD":
            new_req.method = "HEAD"

        if old_origin != new_origin:
            for hdr_map in (
                getattr(new_req, "headers", None),
                getattr(new_req, "unredirected_hdrs", None),
            ):
                if isinstance(hdr_map, dict):
                    for k in list(hdr_map.keys()):
                        if str(k).lower() in _CROSS_ORIGIN_STRIP_HEADERS:
                            hdr_map.pop(k, None)
        return new_req


def _build_public_url_opener() -> urllib.request.OpenerDirector:
    """建立停用系統 Proxy、具備公網 IP 釘選與安全重導向防護的公開連線 opener。"""
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _PinnedPublicHTTPHandler(),
        _PinnedPublicHTTPSHandler(),
        _SafePublicRedirectHandler(),
    )


def open_public_url(req: Any, timeout: float = 10.0) -> Any:
    """對外連線前驗證目標為公開網址（含 fail-closed DNS），並以無 Proxy、IP 釘選與安全重導向 opener 開啟。"""
    target = str(getattr(req, "full_url", req) or "")
    if not _is_valid_bridge_url_resolved(target):
        raise _BlockedPublicURLError("Blocked non-public URL")
    opener = _build_public_url_opener()
    return opener.open(req, timeout=timeout)


def preflight_video_download_url(
    url: str,
    *,
    referer: str = "",
    user_agent: str = "",
    timeout_sec: float = 3.0,
    probe_network: bool = True,
    local_only: Optional[bool] = None,
    dns_cache: Optional[dict[str, bool]] = None,
    deadline: Optional[float] = None,
) -> tuple[bool, str]:
    """
    影片下載入列前媒體類型預檢（第二層防呆）：
    1. 攔截圖片／靜態資源副檔名黑名單與已知社群頭像特徵。
    2. 僅本機模式時停用外連 DNS 與主動 HTTP 探測，僅執行離線語法／靜態規則檢查。
    3. 對無副檔名且非已知影音平台的直連網址，執行短逾時 HEAD（405 時改安全 GET bytes=0-0）探測 Content-Type。
       明確回傳 image/*、text/css、application/javascript、font/* 等非影音且非 HTML 類型時直接拒絕。
       重導向至非公開位址或 HTTPS 降級時，顯式捕捉 _BlockedPublicURLError 並立即拒絕。
    """
    eff_local_only = (
        bool(local_only)
        if local_only is not None
        else (os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1")
    )
    u = str(url or "").strip()
    if not _validate_bridge_url_with_cache(
        u,
        local_only=eff_local_only,
        dns_cache=dns_cache,
        deadline=deadline,
        max_len=MAX_BRIDGE_URL_LEN,
    ):
        return False, _bt("invalid_public_url")
    parsed = urlsplit(u)
    path_low = (parsed.path or "").lower()
    ext = os.path.splitext(path_low)[1]
    if ext in _STATIC_NON_VIDEO_EXTS:
        return False, _bt("target_is_image", detail=ext)
    qs = parse_qs(parsed.query)
    for k in ("format", "ext"):
        for v in qs.get(k, ()):
            if f".{str(v).strip().lower()}" in _STATIC_NON_VIDEO_EXTS:
                return False, _bt("target_is_image", detail=f".{str(v).strip().lower()}")
    host_path = f"{(parsed.hostname or '').lower()}{parsed.path or ''}"
    if _KNOWN_AVATAR_IMAGE_HOST_RE.search(host_path):
        return False, _bt("target_is_image", detail="image/avatar")

    if eff_local_only or not probe_network:
        return True, ""
    if is_major_video_platform_url(u) or ext in _VIDEO_MEDIA_EXTS:
        return True, ""

    eff_timeout = max(0.5, min(float(timeout_sec), 5.0))
    if deadline is not None:
        rem = deadline - time.monotonic()
        if rem <= 0.05:
            return True, ""
        eff_timeout = max(0.2, min(eff_timeout, rem))

    headers = {
        "User-Agent": user_agent or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    }
    if referer and _validate_bridge_url_with_cache(
        referer,
        local_only=eff_local_only,
        dns_cache=dns_cache,
        deadline=deadline,
        max_len=MAX_BRIDGE_URL_LEN,
    ):
        headers["Referer"] = referer
    opener = _build_public_url_opener()
    ct = ""
    try:
        req = urllib.request.Request(u, headers=headers, method="HEAD")
        with opener.open(req, timeout=eff_timeout) as resp:
            ct = str(resp.headers.get("Content-Type") or "")
    except _BlockedPublicURLError:
        return False, _bt("invalid_public_url")
    except urllib.error.HTTPError as exc:
        try:
            err_code = exc.code
            err_ct = str(exc.headers.get("Content-Type") or "") if exc.headers else ""
        finally:
            try:
                exc.close()
            except Exception:
                pass
        if err_code == 405:
            try:
                get_headers = dict(headers)
                get_headers["Range"] = "bytes=0-0"
                req_get = urllib.request.Request(u, headers=get_headers, method="GET")
                with opener.open(req_get, timeout=eff_timeout) as resp:
                    ct = str(resp.headers.get("Content-Type") or "")
            except _BlockedPublicURLError:
                return False, _bt("invalid_public_url")
            except urllib.error.HTTPError as exc2:
                try:
                    ct = str(exc2.headers.get("Content-Type") or "") if exc2.headers else ""
                finally:
                    try:
                        exc2.close()
                    except Exception:
                        pass
            except Exception:
                ct = ""
        else:
            ct = err_ct
    except Exception:
        ct = ""

    if _is_blocked_non_video_content_type(ct):
        mime_short = ct.split(";", 1)[0].strip().lower()
        return False, _bt("target_is_image", detail=mime_short)
    return True, ""


def _host_matches_domain(host: str, domain: str) -> bool:
    """主網域邊界比對（僅符合 domain 本身或 .domain 子網域，防子字串偽造）。"""
    return host == domain or host.endswith("." + domain)


def _seek_video_key(raw_url: str) -> str:
    """以平台影片識別碼建立穩定鍵，略過追蹤參數並以主網域邊界比對防止偽造。"""
    try:
        parsed = urlsplit(str(raw_url or ""))
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        path = parsed.path.strip("/")
        query = parse_qs(parsed.query)
        if not host:
            return ""
        if _host_matches_domain(host, "youtube.com"):
            video_id = (query.get("v") or [""])[0].strip()
            if not video_id and path:
                parts = path.split("/")
                if len(parts) > 1 and parts[0] in ("shorts", "live", "embed"):
                    video_id = parts[1].strip()
            return "youtube:" + video_id if video_id else ""
        if _host_matches_domain(host, "youtu.be"):
            video_id = path.split("/", 1)[0].strip() if path else ""
            return "youtube:" + video_id if video_id else ""
        if _host_matches_domain(host, "twitch.tv"):
            match = re.search(r"(?:^|/)videos/(\d+)", path)
            if match:
                return "twitch:" + match.group(1)
            match = re.search(r"(?:^|/)clip/([^/]+)", path)
            return "twitch-clip:" + match.group(1) if match else ""
        if host == "live.bilibili.com":
            room_id = path.split("/", 1)[0].strip() if path else ""
            return "bilibili-live:" + room_id if room_id else ""
        if _host_matches_domain(host, "bilibili.com"):
            match = re.search(r"(BV[0-9A-Za-z]+|av\d+)", path, re.I)
            return "bilibili:" + match.group(1) if match else ""
        if _host_matches_domain(host, "x.com") or _host_matches_domain(host, "twitter.com"):
            match = re.search(r"/status/(\d+)", "/" + path)
            return "x:" + match.group(1) if match else ""
    except Exception:
        pass
    return ""


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def parse_bridge_time_to_sec(value: Any) -> Optional[float]:
    """解析橋接請求中的時間值（支援純秒數數字／字串、MM:SS、HH:MM:SS，相容全形冒號，防溢位與非有限數）。"""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(_bt("time_invalid"))
    if isinstance(value, (int, float)):
        try:
            sec_num = float(value)
        except OverflowError as exc:
            raise ValueError(_bt("time_not_finite")) from exc
        if not math.isfinite(sec_num):
            raise ValueError(_bt("time_not_finite"))
        return sec_num
    raw = str(value).strip().replace("：", ":")
    if not raw:
        return None
    if ":" in raw:
        parts = raw.split(":")
        if len(parts) not in (2, 3):
            raise ValueError(_bt("time_fmt_hint"))
        try:
            nums = [float(p.strip()) for p in parts]
        except (ValueError, OverflowError) as exc:
            raise ValueError(_bt("time_bad_chars")) from exc
        if any((not math.isfinite(n)) or n < 0 for n in nums):
            raise ValueError(_bt("time_neg_or_invalid"))
        if len(nums) == 2:
            if nums[1] >= 60:
                raise ValueError(_bt("sec_lt_60"))
            total = nums[0] * 60.0 + nums[1]
            if not math.isfinite(total):
                raise ValueError(_bt("time_not_finite"))
            return total
        if nums[1] >= 60 or nums[2] >= 60:
            raise ValueError(_bt("min_sec_lt_60"))
        total = nums[0] * 3600.0 + nums[1] * 60.0 + nums[2]
        if not math.isfinite(total):
            raise ValueError(_bt("time_not_finite"))
        return total
    try:
        sec = float(raw)
    except OverflowError as exc:
        raise ValueError(_bt("time_not_finite")) from exc
    except ValueError as exc:
        raise ValueError(_bt("time_fmt_hint")) from exc
    if not math.isfinite(sec):
        raise ValueError(_bt("time_not_finite"))
    return sec


_SENSITIVE_LOG_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"AIza[0-9A-Za-z_\-]{20,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bsk-[0-9A-Za-z_\-]{16,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bhf_[0-9A-Za-z]{16,}"), "[REDACTED_KEY]"),
    (re.compile(r"(?i)(Bearer\s+)\S+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(X-Clipper-Token['\":\s=]+)\S+"), r"\1[REDACTED]"),
    (re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*://)([^:@/\s]+):([^@/\s]+)@"), r"\1<redacted>@"),
    (
        re.compile(
            r"(?i)([?&](?:access_token|refresh_token|id_token|token|api_key|apikey|key|secret|password|passwd|auth|sig|signature|session|cookie)=)[^&\s\"']+"
        ),
        r"\1[REDACTED]",
    ),
    (re.compile(r'([A-Za-z]:[\\/]Users[\\/])[^\\/\s"\']+'), r"\1<user>"),
    (re.compile(r'(/home/|/Users/)[^/\s"\']+'), r"\1<user>"),
)

_BRIDGE_LOG_PATH: Path = Path(__file__).resolve().parent / "cache" / "local_bridge.log"
_BRIDGE_LOG_MAX_BYTES: int = 512 * 1024
_BRIDGE_LOG_LOCK = threading.Lock()


def _sanitize_bridge_log_text(text: str, token: str = "") -> str:
    """遮罩本機橋接錯誤日誌中的 Token、金鑰、URL 帳密、敏感查詢參數與本機使用者路徑。"""
    masked = str(text or "")
    if token:
        masked = masked.replace(token, "[REDACTED_TOKEN]")
    for pattern, repl in _SENSITIVE_LOG_PATTERNS:
        masked = pattern.sub(repl, masked)
    return masked


def _append_bridge_log_file(msg: str) -> None:
    """將去敏感化後的橋接錯誤寫入受大小上限保護的獨立本機日誌檔（不觸碰 cache/ui_crash.log）。"""
    log_path = Path(_BRIDGE_LOG_PATH)
    max_bytes = max(4096, int(_BRIDGE_LOG_MAX_BYTES))
    with _BRIDGE_LOG_LOCK:
        try:
            if log_path.is_symlink() or log_path.parent.is_symlink():
                return
            log_path.parent.mkdir(parents=True, exist_ok=True)
            encoded = msg.encode("utf-8", errors="replace")
            if log_path.is_file() and log_path.stat().st_size + len(encoded) > max_bytes:
                keep_bytes = max(1024, max_bytes // 2)
                raw = log_path.read_bytes()
                trimmed = raw[-keep_bytes:] if len(raw) > keep_bytes else raw
                nl = trimmed.find(b"\n")
                if nl >= 0 and nl + 1 < len(trimmed):
                    trimmed = trimmed[nl + 1:]
                with open(log_path, "wb") as fh:
                    fh.write(trimmed)
                    fh.write(encoded)
                    fh.flush()
            else:
                with open(log_path, "ab") as fh:
                    fh.write(encoded)
                    fh.flush()
        except Exception:
            pass


def _log_bridge_exception(
    endpoint: str,
    exc: BaseException,
    token: str = "",
    *,
    force_file: bool = False,
) -> None:
    """於伺服器端記錄去敏感化後的例外摘要；確保 stderr flush，無主控台或必要時寫入獨立上限日誌檔。"""
    try:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        detail = _sanitize_bridge_log_text(str(exc), token=token)
        msg = f"[{ts}] [local_bridge] {endpoint} raised {type(exc).__name__}: {detail}\n"
        wrote_stderr = False
        if sys.stderr is not None:
            try:
                sys.stderr.write(msg)
                sys.stderr.flush()
                wrote_stderr = True
            except Exception:
                wrote_stderr = False
        if (not wrote_stderr) or force_file:
            _append_bridge_log_file(msg)
    except Exception:
        pass


_CHROME_EXT_ORIGIN_RE = re.compile(r"^chrome-extension://[a-p]{32}\Z")
_MOZ_EXT_ORIGIN_RE = re.compile(
    r"^moz-extension://[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)
_WIN_RESERVED_DEVICE_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
})
_STREAM_KEY_PREFIX_RE = re.compile(r"^[a-z][a-z0-9_-]{1,23}\Z")
_STREAM_KEY_UNSAFE_CHARS_RE = re.compile(r'[\x00-\x1f\x7f<>|"*?]')
_URL_SCHEME_PREFIX_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*:")
_BRIDGE_EXTRA_PATH_MASK_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"'<>|;,)\]]+"), "<local_path>"),
    (re.compile(r"\\\\[^\s\"'<>|;,)\]]+"), "<local_path>"),
)
_CANONICAL_BRIDGE_LANGUAGES: dict[str, str] = {
    "zh-tw": "zh-TW",
    "en": "en",
    "ja": "ja",
    "ko": "ko",
}
_MAX_BRIDGE_QUERY_LEN = 200
_MAX_BRIDGE_STREAM_KEY_LEN = 200
_MAX_BRIDGE_BATCH_BUDGET_SEC = 8.0


def _extract_valid_extension_origin(headers: Any) -> Optional[str]:
    """嚴格驗證單一瀏覽器擴充套件 Origin（防多重 Origin、CRLF 折疊注入與任意第三方擴充套件反射）。"""
    if headers is None:
        return None
    if hasattr(headers, "get_all"):
        raw_list = headers.get_all("Origin") or []
    else:
        val = headers.get("Origin")
        raw_list = [val] if val is not None else []
    if len(raw_list) != 1:
        return None
    raw_origin = str(raw_list[0])
    if "\r" in raw_origin or "\n" in raw_origin:
        return None
    origin = raw_origin.strip()
    if not (_CHROME_EXT_ORIGIN_RE.match(origin) or _MOZ_EXT_ORIGIN_RE.match(origin)):
        return None
    env_allow = str(os.environ.get("VTPULSE_ALLOWED_EXTENSION_IDS") or "").strip()
    if env_allow:
        ext_id = origin.split("://", 1)[1].lower()
        allowed_ids = {part.strip().lower() for part in env_allow.split(",") if part.strip()}
        if ext_id not in allowed_ids:
            return None
    return origin


def _is_windows_reserved_device_name(name: str) -> bool:
    base = str(name or "").strip().rstrip(". ").split(".", 1)[0].upper()
    return base in _WIN_RESERVED_DEVICE_NAMES


def _validate_bridge_stream_key(value: Any, *, max_len: int = _MAX_BRIDGE_STREAM_KEY_LEN) -> Optional[str]:
    """驗證邏輯 stream_key（保留 yt:/tw_live:/bili_live:/queue:/x:<digits> 等命名空間，拒磁碟機相對路徑、ADS、保留裝置名與控制字元）。"""
    if not isinstance(value, str):
        return None
    sk = value.strip()
    if not sk or len(sk) > max_len:
        return None
    if sk in (".", "..") or ".." in sk or "/" in sk or "\\" in sk:
        return None
    if _STREAM_KEY_UNSAFE_CHARS_RE.search(sk) or any(ord(c) < 32 or ord(c) == 127 for c in sk):
        return None
    if _is_windows_reserved_device_name(sk):
        return None
    if ":" in sk:
        if "$" in sk or "::" in sk or sk.startswith(":") or sk.endswith(":"):
            return None
        parts = sk.split(":")
        if len(parts) > 3:
            return None
        prefix = parts[0]
        if len(prefix) == 1:
            # 僅允許合法單字母平台前綴 x:<digits>，全面封堵 C:foo、D:bar 等磁碟機相對路徑
            if prefix != "x" or len(parts) != 2 or not parts[1].isascii() or not parts[1].isdigit():
                return None
        else:
            if not _STREAM_KEY_PREFIX_RE.match(prefix) or _is_windows_reserved_device_name(prefix):
                return None
            for seg in parts[1:]:
                if not seg or any(ch.isspace() for ch in seg) or _is_windows_reserved_device_name(seg):
                    return None
    return sk


def _validate_bridge_identifier(value: Any, *, max_len: int = 120) -> Optional[str]:
    """驗證寫入／佇列端點共用的邏輯識別字（封堵 /、\\、..、^[A-Za-z]:、:／ADS、保留裝置名與控制字元）。"""
    if not isinstance(value, str):
        return None
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        return None
    s = value.strip()
    if not s or len(s) > max_len:
        return None
    if s in (".", "..") or ".." in s or "/" in s or "\\" in s:
        return None
    if ":" in s or "$" in s:
        return None
    if _is_windows_reserved_device_name(s):
        return None
    return s


def _validate_bridge_glossary_category(
    value: Any,
    *,
    max_len: int = 120,
    max_depth: int = 5,
) -> Optional[str]:
    """驗證邏輯專名詞庫階層分類（允許有限層數的 ' / ' 分隔，嚴禁空段、前導／尾隨 /、\\、..、:、$、控制字元與 Windows 保留裝置名）。"""
    if not isinstance(value, str):
        return None
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        return None
    s = value.strip()
    if not s or len(s) > max_len:
        return None
    if s.startswith("/") or s.endswith("/") or "\\" in s or ".." in s or ":" in s or "$" in s:
        return None
    raw_segments = s.split(" / ")
    if not raw_segments or len(raw_segments) > max_depth:
        return None
    clean_segments: list[str] = []
    for raw_seg in raw_segments:
        seg = raw_seg.strip()
        if not seg or seg in (".", "..") or "/" in seg or "\\" in seg or ".." in seg or ":" in seg or "$" in seg:
            return None
        if _is_windows_reserved_device_name(seg):
            return None
        clean_segments.append(seg)
    normalized = " / ".join(clean_segments)
    if len(normalized) > max_len:
        return None
    return normalized


def _is_scheme_like_target(raw_target: str) -> bool:
    s = str(raw_target or "").strip()
    if not s:
        return False
    return bool("://" in s or s.startswith("//") or _URL_SCHEME_PREFIX_RE.match(s))


def _safe_int_field(
    value: Any,
    default: int = 0,
    *,
    min_val: Optional[int] = None,
    max_val: Optional[int] = None,
) -> int:
    if value is None or isinstance(value, bool):
        num = default
    else:
        try:
            num = int(value)
        except (TypeError, ValueError, OverflowError):
            num = default
    if min_val is not None and num < min_val:
        num = min_val
    if max_val is not None and num > max_val:
        num = max_val
    return num


def _sanitize_bridge_error_message(raw_msg: Any, fallback: str, token: str = "", *, max_len: int = 300) -> str:
    """遮罩對外錯誤訊息中的 Token、金鑰、URL 帳密與任何本機磁碟／UNC 路徑。"""
    masked = _sanitize_bridge_log_text(str(raw_msg or ""), token=token)
    for pat, repl in _BRIDGE_EXTRA_PATH_MASK_PATTERNS:
        masked = pat.sub(repl, masked)
    masked = "".join(ch for ch in masked if ord(ch) >= 32 and ord(ch) != 127).strip()
    if not masked:
        return fallback
    return masked[:max_len]


def _sanitize_bridge_response_obj(obj: Any, token: str = "", *, _depth: int = 0) -> Any:
    """遞迴去敏感化橋接回應內容中的機密字樣與本機使用者路徑，避免回呼誤將敏感資訊直接暴露。"""
    if _depth > 8:
        return obj
    if isinstance(obj, str):
        return _sanitize_bridge_log_text(obj, token=token)
    if isinstance(obj, list):
        return [_sanitize_bridge_response_obj(it, token=token, _depth=_depth + 1) for it in obj]
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            key_str = str(k)
            if key_str in ("error", "message", "detail", "notice", "warning", "local_only_warning") and isinstance(v, str):
                out[key_str] = _sanitize_bridge_error_message(v, "", token=token, max_len=500)
            else:
                out[key_str] = _sanitize_bridge_response_obj(v, token=token, _depth=_depth + 1)
        return out
    return obj


def _finalize_bridge_response(
    raw_res: Any,
    *,
    default_ok_code: int = 200,
    token: str = "",
    default_error: str = "",
    map_busy: bool = True,
    map_conflict: bool = True,
    map_not_found: bool = True,
    map_locked: bool = False,
) -> tuple[int, dict[str, Any]]:
    """統一解析回呼結果、映射 HTTP 狀態碼（含 local_only_blocked -> 403）、對齊 ok 與狀態碼並去敏感化。"""
    if not isinstance(raw_res, Mapping):
        err_msg = _sanitize_bridge_error_message(default_error, default_error or "Internal error", token=token)
        return 500, {"ok": False, "error": err_msg}
    res: dict[str, Any] = dict(raw_res)
    explicit_http = res.pop("http_status", None)
    status_tag = str(res.get("status") or "").strip().lower()
    raw_ok = res.get("ok")

    if isinstance(explicit_http, int) and not isinstance(explicit_http, bool) and 200 <= explicit_http <= 599:
        http_code = explicit_http
    elif (
        res.get("local_only_blocked")
        or status_tag == "local_only_blocked"
        or (raw_ok is False and bool(res.get("local_only")))
    ):
        http_code = 403
    elif map_locked and res.get("locked"):
        http_code = 409
    elif map_not_found and res.get("not_found"):
        http_code = 404
    elif map_busy and (res.get("busy") or status_tag == "busy"):
        http_code = 409
    elif map_conflict and res.get("conflict"):
        http_code = 409
    elif status_tag == "invalid_component":
        http_code = 400
    elif status_tag == "running" and raw_ok is not False:
        http_code = 202
    elif raw_ok is False:
        http_code = 400
    else:
        http_code = default_ok_code

    # 強制維持 ok 與 HTTP 狀態碼語意一致（非 2xx 絕不可回 ok=True）
    if http_code >= 400:
        res["ok"] = False
    elif raw_ok is False:
        http_code = 400
        res["ok"] = False
    else:
        res["ok"] = True

    if not res["ok"] and not str(res.get("error") or "").strip():
        res["error"] = str(res.get("message") or default_error or "Request failed")

    sanitized = _sanitize_bridge_response_obj(res, token=token)
    return http_code, sanitized


def _is_bridge_local_only(bridge: "LocalBridgeServer") -> bool:
    """檢查目前是否啟用「僅本機模式」（同時讀取環境變數與主程式狀態快照）。"""
    if os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1":
        return True
    try:
        snap = bridge.get_status()
        if isinstance(snap, Mapping) and bool(snap.get("local_only")):
            return True
    except Exception:
        pass
    return False


def _is_skipped_send_message(text: str) -> bool:
    if not text:
        return False
    canon_msg = to_canonical_zh(text)
    low_msg = text.lower()
    return (
        "已存在" in canon_msg
        or "已在" in canon_msg
        or "略過" in canon_msg
        or "already" in low_msg
        or "skipped" in low_msg
        or "スキップ" in text
        or "건너" in text
    )


def _interpret_send_url_result(
    result: Any,
    *,
    token: str = "",
    default_error: str = "",
) -> tuple[bool, int, dict[str, Any], bool]:
    """解析 on_send_url 回傳值：(是否成功, HTTP 狀態碼, 去敏感化回應 dict, 是否為略過重複)。"""
    if result is None or result is True:
        return True, 202, {"ok": True, "queued": True}, False
    if result is False:
        return False, 400, {"ok": False, "queued": False, "error": default_error}, False
    if isinstance(result, tuple) and len(result) >= 1 and isinstance(result[0], bool):
        ok_flag = result[0]
        raw_msg = str(result[1]).strip() if len(result) >= 2 and result[1] is not None else ""
        if not ok_flag:
            err = _sanitize_bridge_error_message(raw_msg, default_error, token=token)
            return False, 400, {"ok": False, "queued": False, "error": err}, False
        safe_msg = _sanitize_bridge_error_message(raw_msg, "", token=token, max_len=500)
        body: dict[str, Any] = {"ok": True, "queued": True}
        if safe_msg:
            body["message"] = safe_msg
        return True, 202, body, _is_skipped_send_message(raw_msg)
    if isinstance(result, Mapping):
        code, body = _finalize_bridge_response(
            result,
            default_ok_code=202,
            token=token,
            default_error=default_error,
        )
        if not body.get("ok"):
            body["queued"] = False
            return False, code, body, False
        is_skip = bool(body.get("skipped")) or _is_skipped_send_message(str(body.get("message") or ""))
        body.setdefault("queued", not is_skip)
        return True, code, body, is_skip
    if isinstance(result, str):
        raw_s = result.strip()
        safe_s = _sanitize_bridge_error_message(raw_s, "", token=token, max_len=500)
        body = {"ok": True, "queued": True}
        if safe_s:
            body["message"] = safe_s
        return True, 202, body, _is_skipped_send_message(raw_s)
    return True, 202, {"ok": True, "queued": True}, False


class _LoopbackThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True
    block_on_close = False
    max_concurrent_connections = 32

    def __init__(
        self,
        server_address: tuple[str, int],
        RequestHandlerClass: type[BaseHTTPRequestHandler],
        bind_and_activate: bool = True,
    ) -> None:
        self._conn_sem = threading.BoundedSemaphore(max(1, int(self.max_concurrent_connections)))
        super().__init__(server_address, RequestHandlerClass, bind_and_activate=bind_and_activate)

    def server_bind(self) -> None:
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()

    def _process_request_guarded(self, request: Any, client_address: Any) -> None:
        try:
            self.process_request_thread(request, client_address)
        finally:
            try:
                self._conn_sem.release()
            except ValueError:
                pass

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._conn_sem.acquire(blocking=False):
            try:
                request.settimeout(0.2)
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Connection: close\r\n"
                    b"Content-Type: application/json; charset=utf-8\r\n"
                    b"Content-Length: 43\r\n\r\n"
                    b'{"ok":false,"error":"Too many connections"}'
                )
            except Exception:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            t = threading.Thread(
                target=self._process_request_guarded,
                args=(request, client_address),
                daemon=self.daemon_threads,
            )
            t.start()
        except Exception:
            try:
                self._conn_sem.release()
            except ValueError:
                pass
            self.shutdown_request(request)


def _validate_bridge_media_scope(raw_scope: Any, *, default: str = "image") -> str:
    """白名單驗證資料夾範圍參數（僅接受 image 與 video）。"""
    if raw_scope is None or raw_scope == "":
        return default
    if not isinstance(raw_scope, str):
        raise ValueError(_bt("invalid_media_scope"))
    scope = raw_scope.strip().lower()
    if scope not in ("image", "video"):
        raise ValueError(_bt("invalid_media_scope"))
    return scope


def _validate_bridge_media_folder(raw_folder: Any, *, allow_empty: bool = True) -> str:
    """共用 ui_media_folders 嚴格規則驗證橋接請求中的目標資料夾路徑。"""
    if raw_folder is None:
        if allow_empty:
            return ""
        raise ValueError(_bt("invalid_media_folder"))
    if not isinstance(raw_folder, str):
        raise ValueError(_bt("invalid_media_folder"))
    if raw_folder == "":
        if allow_empty:
            return ""
        raise ValueError(_bt("invalid_media_folder"))
    if len(raw_folder) > 640:
        raise ValueError(_bt("invalid_media_folder"))
    from ui_media_folders import MAX_MEDIA_FOLDER_DEPTH, normalize_media_folder_key

    return normalize_media_folder_key(raw_folder, allow_empty=allow_empty, max_depth=MAX_MEDIA_FOLDER_DEPTH)


_BRIDGE_FOLDER_COLOR_HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


def _sanitize_bridge_folder_colors(raw_colors: Any, valid_folders: Sequence[str]) -> dict[str, str]:
    """嚴格過濾橋接回傳的資料夾顏色對照表：僅保留現存合法資料夾與 #RRGGBB 色碼，絕不外洩磁碟路徑。"""
    if not isinstance(raw_colors, Mapping):
        return {}
    valid_lookup: dict[str, str] = {}
    for folder in valid_folders:
        if isinstance(folder, str) and folder.strip():
            valid_lookup[folder.casefold()] = folder
    if not valid_lookup:
        return {}
    cleaned: dict[str, str] = {}
    for raw_k, raw_v in raw_colors.items():
        if not isinstance(raw_k, str) or not isinstance(raw_v, str):
            continue
        hex_val = raw_v.strip()
        if not _BRIDGE_FOLDER_COLOR_HEX_RE.match(hex_val):
            continue
        try:
            canon_k = _validate_bridge_media_folder(raw_k, allow_empty=False)
        except ValueError:
            continue
        matched = valid_lookup.get(canon_k.casefold())
        if not matched:
            continue
        cleaned[matched] = hex_val.upper()
        if len(cleaned) >= 500:
            break
    return cleaned


class LocalBridgeServer:
    """以背景執行緒提供只綁定 127.0.0.1 的小型 JSON API。"""

    def __init__(
        self,
        port: int,
        token: str,
        get_status: Callable[[], Mapping[str, Any]],
        on_send_url: Callable[[dict[str, Any]], Any],
        on_add_marker: Callable[[dict[str, Any]], Any],
        on_focus: Optional[Callable[[], Any]] = None,
        on_open_settings: Optional[Callable[[], Any]] = None,
        get_detailed_status: Optional[Callable[[], Mapping[str, Any]]] = None,
        on_stop_task: Optional[Callable[[dict[str, Any]], Any]] = None,
        on_set_language: Optional[Callable[[dict[str, Any]], Any]] = None,
        check_live_url: Optional[Callable[[str], bool]] = None,
        on_cloud_trim_point: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
        get_highlights: Optional[Callable[[], Mapping[str, Any]]] = None,
        on_list_channels: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
        on_save_channel: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
        on_probe_channel: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
        on_schedule_live: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
        on_list_library: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
        on_check_env: Optional[Callable[[], Mapping[str, Any]]] = None,
        on_install_env_component: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
        on_search_transcripts: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
        on_get_transcript: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
        on_load_vod: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
        on_edit_highlights: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
        on_run_analysis: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
        on_export_clips: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
        on_separate_vocals: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
        on_transcribe: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
        on_list_glossary: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
        on_edit_glossary: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
        on_get_streamer_memory: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
        on_update_streamer_memory: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
        on_create_relay_or_collab: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
        on_start_relay: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
        on_get_relay_status: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
        on_cancel_relay: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
        on_list_media_folders: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
        on_create_media_folder: Optional[Callable[[dict[str, Any]], Mapping[str, Any]]] = None,
    ) -> None:
        self.port = int(port) if not isinstance(port, bool) else -1
        self.token = str(token or "").strip()
        self.get_status = get_status
        self.get_detailed_status = get_detailed_status or get_status
        self.on_send_url = on_send_url
        self.on_add_marker = on_add_marker
        self.on_focus = on_focus
        self.on_open_settings = on_open_settings
        self.on_stop_task = on_stop_task
        self.on_set_language = on_set_language
        self.check_live_url = check_live_url
        self.on_cloud_trim_point = on_cloud_trim_point
        self.get_highlights = get_highlights
        self.on_list_channels = on_list_channels
        self.on_save_channel = on_save_channel
        self.on_probe_channel = on_probe_channel
        self.on_schedule_live = on_schedule_live
        self.on_list_library = on_list_library
        self.on_check_env = on_check_env
        self.on_install_env_component = on_install_env_component
        self.on_search_transcripts = on_search_transcripts
        self.on_get_transcript = on_get_transcript
        self.on_load_vod = on_load_vod
        self.on_edit_highlights = on_edit_highlights
        self.on_run_analysis = on_run_analysis
        self.on_export_clips = on_export_clips
        self.on_separate_vocals = on_separate_vocals
        self.on_transcribe = on_transcribe
        self.on_list_glossary = on_list_glossary
        self.on_edit_glossary = on_edit_glossary
        self.on_get_streamer_memory = on_get_streamer_memory
        self.on_update_streamer_memory = on_update_streamer_memory
        self.on_create_relay_or_collab = on_create_relay_or_collab
        self.on_start_relay = on_start_relay
        self.on_get_relay_status = on_get_relay_status
        self.on_cancel_relay = on_cancel_relay
        self.on_list_media_folders = on_list_media_folders
        self.on_create_media_folder = on_create_media_folder
        self._server: Optional[_LoopbackThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self.last_error = ""
        self._shutdown_event = threading.Event()
        self._seek_lock = threading.Lock()
        self._seek_cond = threading.Condition(self._seek_lock)
        self._seek_commands: Any = deque()
        self._seek_acks: dict[str, dict[str, Any]] = {}
        self._seek_seq = 0

    @property
    def running(self) -> bool:
        with self._lock:
            return self._server is not None and self._thread is not None and self._thread.is_alive()

    def _serve_forever_guarded(self, server: _LoopbackThreadingHTTPServer) -> None:
        try:
            server.serve_forever(poll_interval=0.25)
        except Exception as exc:
            with self._lock:
                self.last_error = _sanitize_bridge_log_text(str(exc), token=self.token)
            _log_bridge_exception("serve_forever", exc, self.token, force_file=True)

    def start(self) -> bool:
        with self._lock:
            if self._server is not None and self._thread is not None and self._thread.is_alive():
                return True
            if not (1024 <= self.port <= 65535):
                self.last_error = _bt("port_range")
                return False
            if not self.token:
                self.last_error = _bt("invalid_token")
                return False
            server: Optional[_LoopbackThreadingHTTPServer] = None
            try:
                self._shutdown_event.clear()
                server = _LoopbackThreadingHTTPServer(("127.0.0.1", self.port), self._make_handler())
                server.timeout = 0.5
                thread = threading.Thread(
                    target=self._serve_forever_guarded,
                    args=(server,),
                    name="VTuberClipperLocalBridge",
                    daemon=True,
                )
                thread.start()
            except Exception as exc:
                self.last_error = _sanitize_bridge_log_text(str(exc), token=self.token)
                _log_bridge_exception("start", exc, self.token)
                if server is not None:
                    try:
                        server.server_close()
                    except Exception:
                        pass
                return False
            self._server = server
            self._thread = thread
            self.last_error = ""
            return True

    def stop(self) -> None:
        with self._lock:
            self._shutdown_event.set()
            with self._seek_cond:
                for entry in self._seek_acks.values():
                    entry["event"].set()
                self._seek_cond.notify_all()
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None
            same_thread = thread is not None and threading.current_thread() is thread
            if server is not None:
                if not same_thread:
                    try:
                        server.shutdown()
                    except Exception:
                        pass
                try:
                    server.server_close()
                except Exception:
                    pass
            if thread is not None and not same_thread and thread.is_alive():
                thread.join(timeout=2.0)

    def request_seek(self, payload: Mapping[str, Any], timeout: float = 0.65) -> dict[str, Any]:
        """排入單頁跳轉並短暫等待插件 ACK；使用 Condition 與顯式 ACK 旗標避免空回應誤判逾時。"""
        with self._seek_cond:
            if self._shutdown_event.is_set():
                return {"tab_found": False, "shutdown": True}
            self._seek_seq += 1
            seq = str(self._seek_seq)
            ack_event = threading.Event()
            ack_entry: dict[str, Any] = {"event": ack_event, "acked": False, "result": {}}
            self._seek_acks[seq] = ack_entry
            command = dict(payload)
            command["seq"] = seq
            self._seek_commands.append(command)
            self._seek_cond.notify_all()
        result_copy: Optional[dict[str, Any]] = None
        acked = False
        try:
            ack_event.wait(max(0.0, min(float(timeout), 0.8)))
        finally:
            with self._seek_cond:
                acked = bool(ack_entry["acked"])
                if acked:
                    result_copy = dict(ack_entry["result"])
                self._seek_acks.pop(seq, None)
                try:
                    self._seek_commands.remove(command)
                except ValueError:
                    pass
        if self._shutdown_event.is_set() and not acked:
            return {"tab_found": False, "shutdown": True}
        if acked and result_copy is not None:
            return result_copy
        return {"tab_found": False, "timeout": True}

    def poll_seek(self, timeout: float = 0.5, video_id: str = "") -> Optional[dict[str, Any]]:
        deadline = time.monotonic() + max(0.0, min(float(timeout), 0.6))
        requested = str(video_id or "")
        with self._seek_cond:
            while not self._shutdown_event.is_set():
                if requested and self._seek_commands:
                    for idx, queued in enumerate(self._seek_commands):
                        target_key = _seek_video_key(str(queued.get("url") or ""))
                        if target_key == requested:
                            command = queued
                            del self._seek_commands[idx]
                            return command
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._seek_cond.wait(timeout=remaining)
        return None

    def acknowledge_seek(self, seq: str, result: Mapping[str, Any]) -> bool:
        with self._seek_cond:
            entry = self._seek_acks.get(str(seq))
            if not entry:
                return False
            entry["result"].update(dict(result))
            entry["acked"] = True
            entry["event"].set()
            return True

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "VTuberClipperBridge/1"
            sys_version = ""
            timeout = 5.0

            def log_message(self, _format: str, *args: Any) -> None:
                return

            def parse_request(self) -> bool:
                # Host 驗證必須早於 GET／POST／OPTIONS 分流，阻止 DNS rebinding
                # 與多重 Host／userinfo／路徑繞過。
                if not super().parse_request():
                    return False
                if hasattr(self.headers, "get_all"):
                    raw_hosts = self.headers.get_all("Host") or []
                else:
                    h_val = self.headers.get("Host")
                    raw_hosts = [h_val] if h_val is not None else []
                if len(raw_hosts) != 1:
                    self.send_error(403, "Forbidden: invalid Host header")
                    return False
                raw_host_str = str(raw_hosts[0])
                if "\r" in raw_host_str or "\n" in raw_host_str:
                    self.send_error(403, "Forbidden: invalid Host header")
                    return False
                host_val = raw_host_str.strip().lower()
                port_int = int(bridge.port)
                allowed_hosts = {
                    "127.0.0.1",
                    "localhost",
                    f"127.0.0.1:{port_int}",
                    f"localhost:{port_int}",
                }
                if host_val not in allowed_hosts:
                    self.send_error(403, "Forbidden: invalid Host header")
                    return False
                return True

            def _cors_headers(self) -> None:
                origin = _extract_valid_extension_origin(self.headers)
                if origin is not None:
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header("Vary", "Origin")
                    self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                    self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Clipper-Token")
                    if self.headers.get("Access-Control-Request-Private-Network", "").strip().lower() == "true":
                        self.send_header("Access-Control-Allow-Private-Network", "true")

            def _send_json(self, status: int, body: Mapping[str, Any]) -> None:
                payload = json.dumps(dict(body), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                self.send_response(status)
                self._cors_headers()
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def _read_json(self) -> Optional[dict[str, Any]]:
                if hasattr(self.headers, "get_all"):
                    te_vals = self.headers.get_all("Transfer-Encoding") or []
                    cl_vals = self.headers.get_all("Content-Length") or []
                else:
                    te_v = self.headers.get("Transfer-Encoding")
                    te_vals = [te_v] if te_v is not None else []
                    cl_v = self.headers.get("Content-Length")
                    cl_vals = [cl_v] if cl_v is not None else []
                if te_vals or len(cl_vals) != 1:
                    self.close_connection = True
                    self._send_json(400, {"ok": False, "error": _bt("invalid_length")})
                    return None
                raw_cl = str(cl_vals[0]).strip()
                if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit():
                    self.close_connection = True
                    self._send_json(400, {"ok": False, "error": _bt("invalid_length")})
                    return None
                length = int(raw_cl)
                if length <= 0 or length > MAX_REQUEST_BYTES:
                    self.close_connection = True
                    self._send_json(413, {"ok": False, "error": _bt("empty_or_too_large")})
                    return None
                req_timeout = float(getattr(self, "timeout", 5.0) or 5.0)
                deadline = time.monotonic() + max(0.05, req_timeout)
                chunks: list[bytes] = []
                received = 0
                log_path = urlsplit(self.path).path or "/"
                conn = getattr(self, "connection", None)
                try:
                    while received < length:
                        remaining_time = deadline - time.monotonic()
                        if remaining_time <= 0:
                            raise socket.timeout("Request body read deadline exceeded")
                        if conn is not None and hasattr(conn, "settimeout"):
                            conn.settimeout(remaining_time)
                        to_read = min(8192, length - received)
                        if hasattr(self.rfile, "read1"):
                            chunk = self.rfile.read1(to_read)
                        else:
                            chunk = self.rfile.read(to_read)
                        if not chunk:
                            break
                        chunks.append(chunk)
                        received += len(chunk)
                except (socket.timeout, TimeoutError, OSError) as exc:
                    self.close_connection = True
                    _log_bridge_exception(log_path, exc, bridge.token)
                    return None
                finally:
                    if conn is not None and hasattr(conn, "settimeout"):
                        try:
                            conn.settimeout(req_timeout)
                        except OSError:
                            pass
                raw = b"".join(chunks)
                if len(raw) != length:
                    self.close_connection = True
                    try:
                        self._send_json(400, {"ok": False, "error": _bt("invalid_length")})
                    except OSError:
                        pass
                    return None
                try:
                    value = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
                    self._send_json(400, {"ok": False, "error": _bt("invalid_json")})
                    return None
                if not isinstance(value, dict):
                    self._send_json(400, {"ok": False, "error": _bt("json_must_be_obj")})
                    return None
                return value

            def _authorized(self) -> bool:
                supplied = self.headers.get("X-Clipper-Token", "")
                if supplied and hmac.compare_digest(supplied.encode("utf-8"), bridge.token.encode("utf-8")):
                    return True
                self._send_json(403, {"ok": False, "error": _bt("invalid_token")})
                return False

            def do_OPTIONS(self) -> None:
                if _extract_valid_extension_origin(self.headers) is None:
                    self.send_error(403)
                    return
                self.send_response(204)
                self._cors_headers()
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self) -> None:
                path = urlsplit(self.path).path
                if path == "/api/seek_next":
                    if not self._authorized():
                        return
                    requested_video_id = str((parse_qs(urlsplit(self.path).query).get("video_key") or [""])[0])
                    command = bridge.poll_seek(0.5, requested_video_id)
                    self._send_json(200, {"ok": True, "command": command})
                    return
                if path == "/api/ping":
                    try:
                        raw_status = dict(bridge.get_status())
                    except Exception:
                        raw_status = {"connected": True, "version": "dev", "busy": False}
                    # Ping 不回傳目前直播標題、網址或其他工作內容。
                    status = {
                        "ok": True,
                        "connected": bool(raw_status.get("connected", True)),
                        "version": str(raw_status.get("version") or "dev"),
                        "busy": bool(raw_status.get("busy", False)),
                    }
                    self._send_json(200, status)
                    return

                if path == "/api/status":
                    if not self._authorized():
                        return
                    try:
                        detail = dict(bridge.get_detailed_status())
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("status_read_failed")})
                        return
                    active_lives = detail.get("active_lives")
                    if not isinstance(active_lives, list):
                        active_lives = []
                    active_vod = detail.get("active_vod")
                    if active_vod is not None and not isinstance(active_vod, dict):
                        active_vod = None
                    queued_count = _safe_int_field(detail.get("queued_count"), 0, min_val=0)
                    try:
                        cur_ui_lang = str(detail.get("ui_language") or get_language())
                    except Exception:
                        cur_ui_lang = str(detail.get("ui_language") or "zh-TW")
                    queued_urls = detail.get("queued_urls")
                    if not isinstance(queued_urls, list):
                        queued_urls = []
                    active_analysis = detail.get("active_analysis")
                    if active_analysis is not None and not isinstance(active_analysis, dict):
                        active_analysis = None
                    hl_stream_key = "".join(
                        ch for ch in str(detail.get("highlights_stream_key") or "")
                        if ord(ch) >= 32 and ord(ch) != 127
                    ).strip()[:200]
                    hl_title = "".join(
                        ch for ch in str(detail.get("highlights_title") or "")
                        if ord(ch) >= 32 and ord(ch) != 127
                    ).strip()[:200]
                    active_task_key = "".join(
                        ch for ch in str(detail.get("active_task_stream_key") or "")
                        if ord(ch) >= 32 and ord(ch) != 127
                    ).strip()[:200]
                    if isinstance(detail.get("highlights_match_active_task"), bool):
                        hl_match_active = bool(detail["highlights_match_active_task"])
                    else:
                        hl_match_active = (not active_task_key) or (bool(hl_stream_key) and hl_stream_key == active_task_key)
                    self._send_json(
                        200,
                        _sanitize_bridge_response_obj(
                            {
                                "ok": True,
                                "connected": bool(detail.get("connected", True)),
                                "busy": bool(detail.get("busy", False) or active_lives or active_vod),
                                "language_locked": bool(detail.get("language_locked", False)),
                                "active_lives": active_lives,
                                "active_vod": active_vod,
                                "queued_count": queued_count,
                                "queued_urls": queued_urls[:10],
                                "active_analysis": active_analysis,
                                "highlights_stream_key": hl_stream_key,
                                "highlights_title": hl_title,
                                "active_task_stream_key": active_task_key,
                                "highlights_match_active_task": hl_match_active,
                                "ui_language": cur_ui_lang,
                            },
                            token=bridge.token,
                        ),
                    )
                    return

                if path == "/api/highlights":
                    if not self._authorized():
                        return
                    if bridge.get_highlights is None:
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "url": "",
                                "title": "",
                                "highlights_stream_key": "",
                                "highlights_title": "",
                                "active_task_stream_key": "",
                                "highlights_match_active_task": True,
                                "count": 0,
                                "highlights": [],
                            },
                        )
                        return
                    try:
                        snap = dict(bridge.get_highlights())
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("status_read_failed")})
                        return
                    items = snap.get("highlights")
                    if not isinstance(items, list):
                        items = []
                    hl_stream_key = "".join(
                        ch for ch in str(snap.get("highlights_stream_key") or "")
                        if ord(ch) >= 32 and ord(ch) != 127
                    ).strip()[:200]
                    hl_title = "".join(
                        ch for ch in str(snap.get("highlights_title") if snap.get("highlights_title") is not None else (snap.get("title") or ""))
                        if ord(ch) >= 32 and ord(ch) != 127
                    ).strip()[:200]
                    active_task_key = "".join(
                        ch for ch in str(snap.get("active_task_stream_key") or "")
                        if ord(ch) >= 32 and ord(ch) != 127
                    ).strip()[:200]
                    if isinstance(snap.get("highlights_match_active_task"), bool):
                        hl_match_active = bool(snap["highlights_match_active_task"])
                    else:
                        hl_match_active = (not active_task_key) or (bool(hl_stream_key) and hl_stream_key == active_task_key)
                    self._send_json(
                        200,
                        _sanitize_bridge_response_obj(
                            {
                                "ok": True,
                                "url": str(snap.get("url") or ""),
                                "title": str(snap.get("title") or ""),
                                "highlights_stream_key": hl_stream_key,
                                "highlights_title": hl_title,
                                "active_task_stream_key": active_task_key,
                                "highlights_match_active_task": hl_match_active,
                                "count": len(items),
                                "highlights": items,
                            },
                            token=bridge.token,
                        ),
                    )
                    return

                if path == "/api/channels":
                    if not self._authorized():
                        return
                    if bridge.on_list_channels is None:
                        self._send_json(501, {"ok": False, "error": _bt("channels_not_enabled")})
                        return
                    qs = parse_qs(urlsplit(self.path).query)
                    query_str = str((qs.get("query") or [""])[0] or "").strip()
                    if len(query_str) > _MAX_BRIDGE_QUERY_LEN:
                        self._send_json(400, {"ok": False, "error": _bt("query_required")})
                        return
                    try:
                        res = dict(bridge.on_list_channels({"query": query_str}))
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("channels_read_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("channels_read_failed")})
                        return
                    raw_channels = res.get("channels")
                    if not isinstance(raw_channels, list):
                        raw_channels = []
                    self._send_json(
                        200,
                        _sanitize_bridge_response_obj(
                            {
                                "ok": True,
                                "count": len(raw_channels),
                                "channels": raw_channels[:200],
                            },
                            token=bridge.token,
                        ),
                    )
                    return

                if path == "/api/library":
                    if not self._authorized():
                        return
                    if bridge.on_list_library is None:
                        self._send_json(501, {"ok": False, "error": _bt("library_not_enabled")})
                        return
                    qs = parse_qs(urlsplit(self.path).query)
                    query_str = str((qs.get("query") or [""])[0] or "").strip()
                    if len(query_str) > _MAX_BRIDGE_QUERY_LEN:
                        self._send_json(400, {"ok": False, "error": _bt("query_required")})
                        return
                    raw_limit = (qs.get("limit") or ["50"])[0]
                    limit_val = _safe_int_field(raw_limit, 50, min_val=1, max_val=200)
                    try:
                        res = dict(bridge.on_list_library({"query": query_str, "limit": limit_val}))
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("library_read_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("library_read_failed")})
                        return
                    raw_items = res.get("items")
                    if not isinstance(raw_items, list):
                        raw_items = []
                    sliced_items = raw_items[:limit_val]
                    total_val = _safe_int_field(res.get("total"), len(raw_items), min_val=len(sliced_items))
                    self._send_json(
                        200,
                        _sanitize_bridge_response_obj(
                            {
                                "ok": True,
                                "count": len(sliced_items),
                                "total": total_val,
                                "items": sliced_items,
                            },
                            token=bridge.token,
                        ),
                    )
                    return

                if path == "/api/env_status":
                    if not self._authorized():
                        return
                    if bridge.on_check_env is None:
                        self._send_json(501, {"ok": False, "error": _bt("env_not_enabled")})
                        return
                    try:
                        raw_res = bridge.on_check_env()
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("env_check_failed")})
                        return
                    if isinstance(raw_res, Mapping) and raw_res.get("ok") is False and "http_status" not in raw_res:
                        raw_res = dict(raw_res)
                        raw_res["http_status"] = 500
                    http_code, safe_res = _finalize_bridge_response(
                        raw_res,
                        default_ok_code=200,
                        token=bridge.token,
                        default_error=_bt("env_check_failed"),
                    )
                    self._send_json(http_code, safe_res)
                    return

                if path == "/api/search_transcripts":
                    if not self._authorized():
                        return
                    if bridge.on_search_transcripts is None:
                        self._send_json(501, {"ok": False, "error": _bt("transcript_not_enabled")})
                        return
                    qs = parse_qs(urlsplit(self.path).query)
                    query_str = str((qs.get("query") or [""])[0] or "").strip()
                    if not query_str or len(query_str) > _MAX_BRIDGE_QUERY_LEN:
                        self._send_json(400, {"ok": False, "error": _bt("query_required")})
                        return
                    raw_sk = str((qs.get("stream_key") or [""])[0] or "").strip()
                    stream_key_str = ""
                    if raw_sk:
                        valid_sk = _validate_bridge_stream_key(raw_sk)
                        if valid_sk is None:
                            self._send_json(400, {"ok": False, "error": _bt("invalid_stream_key")})
                            return
                        stream_key_str = valid_sk
                    source_str = str((qs.get("source") or ["all"])[0] or "all").strip().lower()
                    if source_str not in ("all", "subtitle", "chat"):
                        self._send_json(400, {"ok": False, "error": _bt("invalid_transcript_source")})
                        return
                    raw_limit = (qs.get("limit") or ["20"])[0]
                    limit_val = _safe_int_field(raw_limit, 20, min_val=1, max_val=100)
                    try:
                        res = dict(
                            bridge.on_search_transcripts(
                                {
                                    "query": query_str,
                                    "stream_key": stream_key_str,
                                    "source": source_str,
                                    "limit": limit_val,
                                }
                            )
                        )
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("transcript_search_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("transcript_search_failed")})
                        return
                    raw_items = res.get("items")
                    if not isinstance(raw_items, list):
                        raw_items = []
                    sliced = raw_items[:limit_val]
                    total_val = _safe_int_field(res.get("total"), len(raw_items), min_val=len(sliced))
                    self._send_json(
                        200,
                        _sanitize_bridge_response_obj(
                            {
                                "ok": True,
                                "query": str(res.get("query") or query_str),
                                "count": len(sliced),
                                "total": total_val,
                                "items": sliced,
                            },
                            token=bridge.token,
                        ),
                    )
                    return

                if path == "/api/transcript":
                    if not self._authorized():
                        return
                    if bridge.on_get_transcript is None:
                        self._send_json(501, {"ok": False, "error": _bt("transcript_not_enabled")})
                        return
                    qs = parse_qs(urlsplit(self.path).query)
                    stream_key_str = _validate_bridge_stream_key((qs.get("stream_key") or [""])[0])
                    if stream_key_str is None:
                        self._send_json(400, {"ok": False, "error": _bt("invalid_stream_key")})
                        return
                    raw_start = (qs.get("start_sec") or [None])[0]
                    raw_end = (qs.get("end_sec") or [None])[0]
                    start_val: Optional[float] = None
                    end_val: Optional[float] = None
                    try:
                        if raw_start is not None and str(raw_start).strip() != "":
                            start_val = float(raw_start)
                            if not math.isfinite(start_val) or start_val < 0.0:
                                raise ValueError(_bt("start_lt_zero"))
                        if raw_end is not None and str(raw_end).strip() != "":
                            end_val = float(raw_end)
                            if not math.isfinite(end_val) or end_val <= 0.0:
                                raise ValueError(_bt("end_le_zero"))
                        if start_val is not None and end_val is not None and end_val <= start_val:
                            raise ValueError(_bt("end_le_start"))
                    except (ValueError, OverflowError) as exc:
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("time_invalid"), bridge.token)},
                        )
                        return
                    offset_val = _safe_int_field((qs.get("offset") or ["0"])[0], 0, min_val=0)
                    limit_val = _safe_int_field((qs.get("limit") or ["80"])[0], 80, min_val=1, max_val=200)
                    try:
                        res = dict(
                            bridge.on_get_transcript(
                                {
                                    "stream_key": stream_key_str,
                                    "start_sec": start_val,
                                    "end_sec": end_val,
                                    "offset": offset_val,
                                    "limit": limit_val,
                                }
                            )
                        )
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("transcript_read_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("transcript_read_failed")})
                        return
                    if res.get("not_found") or res.get("http_status") == 404:
                        err_txt = _sanitize_bridge_error_message(res.get("error"), _bt("stream_not_found"), bridge.token)
                        self._send_json(404, {"ok": False, "error": err_txt})
                        return
                    if res.get("local_only_blocked") or res.get("http_status") == 403:
                        err_txt = _sanitize_bridge_error_message(res.get("error"), _bt("env_local_only_blocked"), bridge.token)
                        self._send_json(403, {"ok": False, "error": err_txt})
                        return
                    if res.get("ok") is False:
                        err_txt = _sanitize_bridge_error_message(res.get("error"), _bt("transcript_read_failed"), bridge.token)
                        self._send_json(400, {"ok": False, "error": err_txt})
                        return
                    raw_segs = res.get("segments")
                    if not isinstance(raw_segs, list):
                        raw_segs = []
                    sliced_segs = raw_segs[:limit_val]
                    self._send_json(
                        200,
                        _sanitize_bridge_response_obj(
                            {
                                "ok": True,
                                "stream_key": str(res.get("stream_key") or stream_key_str),
                                "total_segments": _safe_int_field(res.get("total_segments"), len(raw_segs), min_val=0),
                                "returned_count": _safe_int_field(res.get("returned_count"), len(sliced_segs), min_val=0),
                                "has_more": bool(res.get("has_more", False)),
                                "segments": sliced_segs,
                            },
                            token=bridge.token,
                        ),
                    )
                    return

                if path == "/api/glossary":
                    if not self._authorized():
                        return
                    if bridge.on_list_glossary is None:
                        self._send_json(501, {"ok": False, "error": _bt("glossary_not_enabled")})
                        return
                    qs = parse_qs(urlsplit(self.path).query)
                    cat_str = _sanitize_bridge_header_str((qs.get("category") or [""])[0], max_len=120)
                    try:
                        raw_res = bridge.on_list_glossary({"category": cat_str})
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("glossary_read_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("glossary_read_failed")})
                        return
                    http_code, safe_res = _finalize_bridge_response(
                        raw_res,
                        default_ok_code=200,
                        token=bridge.token,
                        default_error=_bt("glossary_read_failed"),
                    )
                    self._send_json(http_code, safe_res)
                    return

                if path == "/api/streamer_memory":
                    if not self._authorized():
                        return
                    if bridge.on_get_streamer_memory is None:
                        self._send_json(501, {"ok": False, "error": _bt("memory_not_enabled")})
                        return
                    qs = parse_qs(urlsplit(self.path).query)
                    streamer_str = _sanitize_bridge_header_str((qs.get("streamer") or [""])[0], max_len=100)
                    try:
                        raw_res = bridge.on_get_streamer_memory({"streamer": streamer_str})
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("memory_read_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("memory_read_failed")})
                        return
                    http_code, safe_res = _finalize_bridge_response(
                        raw_res,
                        default_ok_code=200,
                        token=bridge.token,
                        default_error=_bt("memory_read_failed"),
                    )
                    self._send_json(http_code, safe_res)
                    return

                if path == "/api/relay/status":
                    if not self._authorized():
                        return
                    if bridge.on_get_relay_status is None:
                        self._send_json(501, {"ok": False, "error": _bt("relay_not_enabled")})
                        return
                    qs = parse_qs(urlsplit(self.path).query)
                    raw_jid = str((qs.get("job_id") or [""])[0] or "").strip()
                    jid_str = ""
                    if raw_jid:
                        valid_jid = _validate_bridge_identifier(raw_jid, max_len=64)
                        if valid_jid is None:
                            self._send_json(400, {"ok": False, "error": _bt("relay_job_id_required")})
                            return
                        jid_str = valid_jid
                    try:
                        raw_res = bridge.on_get_relay_status({"job_id": jid_str})
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("relay_status_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("relay_status_failed")})
                        return
                    http_code, safe_res = _finalize_bridge_response(
                        raw_res,
                        default_ok_code=200,
                        token=bridge.token,
                        default_error=_bt("relay_job_not_found") if isinstance(raw_res, Mapping) and (raw_res.get("not_found") or raw_res.get("http_status") == 404) else _bt("relay_status_failed"),
                    )
                    self._send_json(http_code, safe_res)
                    return

                if path == "/api/media_folders":
                    if not self._authorized():
                        return
                    if bridge.on_list_media_folders is None:
                        self._send_json(501, {"ok": False, "error": _bt("media_folders_not_enabled")})
                        return
                    qs = parse_qs(urlsplit(self.path).query)
                    raw_scope = (qs.get("scope") or ["image"])[0]
                    try:
                        scope_val = _validate_bridge_media_scope(raw_scope, default="image")
                    except ValueError as exc:
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("invalid_media_scope"), bridge.token)},
                        )
                        return
                    try:
                        raw_res = bridge.on_list_media_folders({"scope": scope_val})
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("media_folders_read_failed"), bridge.token)},
                        )
                        return
                    except OSError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("media_folders_read_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("media_folders_read_failed")})
                        return
                    raw_folders = raw_res.get("folders") if isinstance(raw_res, Mapping) else raw_res
                    if not isinstance(raw_folders, list):
                        raw_folders = []
                    clean_folders: list[str] = []
                    for item in raw_folders:
                        if not isinstance(item, str):
                            continue
                        try:
                            clean_folders.append(_validate_bridge_media_folder(item, allow_empty=False))
                        except ValueError:
                            continue
                        if len(clean_folders) >= 500:
                            break
                    raw_colors = raw_res.get("folder_colors") if isinstance(raw_res, Mapping) else {}
                    clean_colors = _sanitize_bridge_folder_colors(raw_colors, clean_folders)
                    self._send_json(
                        200,
                        _sanitize_bridge_response_obj(
                            {
                                "ok": True,
                                "scope": scope_val,
                                "count": len(clean_folders),
                                "folders": clean_folders,
                                "folder_colors": clean_colors,
                            },
                            token=bridge.token,
                        ),
                    )
                    return

                self._send_json(404, {"ok": False, "error": _bt("not_found")})

            def do_POST(self) -> None:
                path = urlsplit(self.path).path
                if path not in (
                    "/api/send_url",
                    "/api/send_range",
                    "/api/send_urls_batch",
                    "/api/add_marker",
                    "/api/focus",
                    "/api/open_settings",
                    "/api/stop",
                    "/api/set_language",
                    "/api/cloud_trim_point",
                    "/api/seek_ack",
                    "/api/channels",
                    "/api/probe_channel",
                    "/api/schedule_live",
                    "/api/env_install",
                    "/api/load_vod",
                    "/api/highlights/edit",
                    "/api/run_analysis",
                    "/api/export_clips",
                    "/api/separate_vocals",
                    "/api/transcribe",
                    "/api/glossary/edit",
                    "/api/streamer_memory/update",
                    "/api/schedules/relay_or_collab",
                    "/api/relay/start",
                    "/api/relay/cancel",
                    "/api/media_folders",
                ):
                    self._send_json(404, {"ok": False, "error": _bt("not_found")})
                    return
                if not self._authorized():
                    return
                body = self._read_json()
                if body is None:
                    return
                local_only_now = _is_bridge_local_only(bridge)
                if path == "/api/media_folders":
                    if bridge.on_create_media_folder is None:
                        self._send_json(501, {"ok": False, "error": _bt("media_folders_not_enabled")})
                        return
                    try:
                        scope_val = _validate_bridge_media_scope(body.get("scope"), default="image")
                        canon_folder = _validate_bridge_media_folder(body.get("folder"), allow_empty=False)
                    except ValueError as exc:
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("invalid_media_folder"), bridge.token)},
                        )
                        return
                    try:
                        raw_res = bridge.on_create_media_folder({"scope": scope_val, "folder": canon_folder})
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("invalid_media_folder"), bridge.token)},
                        )
                        return
                    except FileExistsError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            409,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("media_folders_create_failed"), bridge.token)},
                        )
                        return
                    except OSError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("media_folders_create_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("media_folders_create_failed")})
                        return
                    created_folder = canon_folder
                    raw_folders: Any = []
                    if isinstance(raw_res, Mapping):
                        if isinstance(raw_res.get("folder"), str) and raw_res["folder"].strip():
                            try:
                                created_folder = _validate_bridge_media_folder(raw_res["folder"], allow_empty=False)
                            except ValueError:
                                created_folder = canon_folder
                        raw_folders = raw_res.get("folders") or []
                    elif isinstance(raw_res, str) and raw_res.strip():
                        created_folder = raw_res.strip()
                    clean_folders_post: list[str] = []
                    if isinstance(raw_folders, list):
                        for item in raw_folders:
                            if not isinstance(item, str):
                                continue
                            try:
                                clean_folders_post.append(_validate_bridge_media_folder(item, allow_empty=False))
                            except ValueError:
                                continue
                            if len(clean_folders_post) >= 500:
                                break
                    raw_colors_post = raw_res.get("folder_colors") if isinstance(raw_res, Mapping) else {}
                    clean_colors_post = _sanitize_bridge_folder_colors(raw_colors_post, clean_folders_post)
                    self._send_json(
                        200,
                        _sanitize_bridge_response_obj(
                            {
                                "ok": True,
                                "scope": scope_val,
                                "folder": created_folder,
                                "count": len(clean_folders_post),
                                "folders": clean_folders_post,
                                "folder_colors": clean_colors_post,
                            },
                            token=bridge.token,
                        ),
                    )
                    return

                if path == "/api/env_install":
                    if bridge.on_install_env_component is None:
                        self._send_json(501, {"ok": False, "error": _bt("env_not_enabled")})
                        return
                    comp_clean = _validate_bridge_identifier(body.get("component"), max_len=64)
                    if comp_clean is None:
                        self._send_json(
                            400,
                            {
                                "ok": False,
                                "component": "",
                                "status": "invalid_component",
                                "message": _bt("env_component_invalid"),
                                "error": _bt("env_component_invalid"),
                            },
                        )
                        return
                    try:
                        raw_res = bridge.on_install_env_component({"component": comp_clean})
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        safe_msg = _sanitize_bridge_error_message(exc, _bt("env_component_invalid"), bridge.token)
                        self._send_json(
                            400,
                            {
                                "ok": False,
                                "component": "",
                                "status": "invalid_component",
                                "message": safe_msg,
                                "error": safe_msg,
                            },
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            500,
                            {
                                "ok": False,
                                "component": "",
                                "status": "failed",
                                "message": _bt("env_install_failed"),
                                "error": _bt("env_install_failed"),
                            },
                        )
                        return
                    if isinstance(raw_res, Mapping) and raw_res.get("ok") is False and "http_status" not in raw_res:
                        tag_low = str(raw_res.get("status") or "").strip().lower()
                        if tag_low not in ("invalid_component", "local_only_blocked", "busy") and not raw_res.get("local_only_blocked") and not raw_res.get("busy"):
                            raw_res = dict(raw_res)
                            raw_res["http_status"] = 500
                    http_code, safe_res = _finalize_bridge_response(
                        raw_res,
                        default_ok_code=200,
                        token=bridge.token,
                        default_error=_bt("env_install_failed"),
                    )
                    self._send_json(http_code, safe_res)
                    return
                if path == "/api/load_vod":
                    if bridge.on_load_vod is None:
                        self._send_json(501, {"ok": False, "error": _bt("pipeline_not_enabled")})
                        return
                    sk_str = _validate_bridge_stream_key(body.get("stream_key"))
                    if sk_str is None:
                        self._send_json(400, {"ok": False, "error": _bt("invalid_stream_key")})
                        return
                    try:
                        raw_res = bridge.on_load_vod({"stream_key": sk_str})
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("load_vod_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("load_vod_failed")})
                        return
                    http_code, safe_res = _finalize_bridge_response(
                        raw_res,
                        default_ok_code=200,
                        token=bridge.token,
                        default_error=_bt("load_vod_failed"),
                    )
                    self._send_json(http_code, safe_res)
                    return
                if path == "/api/highlights/edit":
                    if bridge.on_edit_highlights is None:
                        self._send_json(501, {"ok": False, "error": _bt("pipeline_not_enabled")})
                        return
                    act = str(body.get("action") or "").strip().lower()
                    if act not in ("add", "update", "remove"):
                        self._send_json(400, {"ok": False, "error": _bt("invalid_edit_action")})
                        return
                    clean_payload: dict[str, Any] = {"action": act}
                    if act in ("update", "remove"):
                        raw_idx = body.get("index")
                        if isinstance(raw_idx, bool) or not isinstance(raw_idx, int) or raw_idx < 1:
                            self._send_json(400, {"ok": False, "error": _bt("invalid_highlight_index")})
                            return
                        clean_payload["index"] = raw_idx
                    if act in ("add", "update"):
                        if "start_sec" in body and body["start_sec"] is not None:
                            if not _is_finite_number(body["start_sec"]) or float(body["start_sec"]) < 0.0:
                                self._send_json(400, {"ok": False, "error": _bt("start_lt_zero")})
                                return
                            clean_payload["start_sec"] = float(body["start_sec"])
                        if "end_sec" in body and body["end_sec"] is not None:
                            if not _is_finite_number(body["end_sec"]) or float(body["end_sec"]) <= 0.0:
                                self._send_json(400, {"ok": False, "error": _bt("end_le_zero")})
                                return
                            clean_payload["end_sec"] = float(body["end_sec"])
                        if (
                            "start_sec" in clean_payload
                            and "end_sec" in clean_payload
                            and clean_payload["end_sec"] <= clean_payload["start_sec"]
                        ):
                            self._send_json(400, {"ok": False, "error": _bt("end_le_start")})
                            return
                        if "selected" in body and body["selected"] is not None:
                            if not isinstance(body["selected"], bool):
                                self._send_json(400, {"ok": False, "error": _bt("highlights_edit_failed")})
                                return
                            clean_payload["selected"] = body["selected"]
                        if act == "add":
                            if "start_sec" not in clean_payload or "end_sec" not in clean_payload:
                                self._send_json(400, {"ok": False, "error": _bt("range_required")})
                                return
                            raw_t = _sanitize_bridge_header_str(body.get("title"), max_len=200)
                            if not raw_t:
                                self._send_json(400, {"ok": False, "error": _bt("highlight_title_required")})
                                return
                            clean_payload["title"] = raw_t
                            clean_payload["reason"] = _sanitize_bridge_header_str(body.get("reason"), max_len=500)
                            clean_payload.setdefault("selected", True)
                        else:
                            if "title" in body and body["title"] is not None:
                                raw_t = _sanitize_bridge_header_str(body.get("title"), max_len=200)
                                if not raw_t:
                                    self._send_json(400, {"ok": False, "error": _bt("highlight_title_required")})
                                    return
                                clean_payload["title"] = raw_t
                            if "reason" in body and body["reason"] is not None:
                                clean_payload["reason"] = _sanitize_bridge_header_str(body.get("reason"), max_len=500)
                    try:
                        raw_res = bridge.on_edit_highlights(clean_payload)
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("highlights_edit_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("highlights_edit_failed")})
                        return
                    http_code, safe_res = _finalize_bridge_response(
                        raw_res,
                        default_ok_code=200,
                        token=bridge.token,
                        default_error=_bt("highlights_edit_failed"),
                    )
                    self._send_json(http_code, safe_res)
                    return
                if path == "/api/run_analysis":
                    if bridge.on_run_analysis is None:
                        self._send_json(501, {"ok": False, "error": _bt("pipeline_not_enabled")})
                        return
                    mode_str = str(body.get("mode") or "default").strip().lower() or "default"
                    if mode_str not in ("default", "hotspot_only", "songs_only", "songs_and_highlights"):
                        self._send_json(400, {"ok": False, "error": _bt("invalid_analysis_mode")})
                        return
                    try:
                        raw_res = bridge.on_run_analysis({"mode": mode_str})
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("run_analysis_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("run_analysis_failed")})
                        return
                    http_code, safe_res = _finalize_bridge_response(
                        raw_res,
                        default_ok_code=202,
                        token=bridge.token,
                        default_error=_bt("run_analysis_failed"),
                    )
                    self._send_json(http_code, safe_res)
                    return
                if path == "/api/export_clips":
                    if bridge.on_export_clips is None:
                        self._send_json(501, {"ok": False, "error": _bt("pipeline_not_enabled")})
                        return
                    for forbidden_k in ("output_path", "output_dir", "path", "dir", "dest", "destination"):
                        if forbidden_k in body and body[forbidden_k] is not None:
                            self._send_json(400, {"ok": False, "error": _bt("custom_output_path_forbidden")})
                            return
                    fmt_str = str(body.get("format") or "clips").strip().lower() or "clips"
                    if fmt_str not in ("clips", "fcpxml", "edl"):
                        self._send_json(400, {"ok": False, "error": _bt("invalid_export_format")})
                        return
                    try:
                        raw_res = bridge.on_export_clips({"format": fmt_str})
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("export_clips_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("export_clips_failed")})
                        return
                    default_code = 202 if (isinstance(raw_res, Mapping) and raw_res.get("queued")) else 200
                    http_code, safe_res = _finalize_bridge_response(
                        raw_res,
                        default_ok_code=default_code,
                        token=bridge.token,
                        default_error=_bt("export_clips_failed"),
                    )
                    self._send_json(http_code, safe_res)
                    return
                if path == "/api/separate_vocals":
                    if bridge.on_separate_vocals is None:
                        self._send_json(501, {"ok": False, "error": _bt("vsep_not_enabled")})
                        return
                    for forbidden_k in ("output_path", "output_dir", "input_path", "file_path", "path", "dir"):
                        if forbidden_k in body and body[forbidden_k] is not None:
                            self._send_json(400, {"ok": False, "error": _bt("custom_output_path_forbidden")})
                            return
                    sk_str = _validate_bridge_stream_key(body.get("stream_key"))
                    if sk_str is None:
                        self._send_json(400, {"ok": False, "error": _bt("invalid_stream_key")})
                        return
                    clean_vsep: dict[str, Any] = {"stream_key": sk_str}
                    if body.get("stem_mode") is not None and str(body.get("stem_mode")).strip() != "":
                        sm = str(body.get("stem_mode")).strip().lower()
                        if sm not in ("both", "vocals", "instrumental"):
                            self._send_json(400, {"ok": False, "error": _bt("invalid_stem_mode")})
                            return
                        clean_vsep["stem_mode"] = sm
                    if body.get("output_format") is not None and str(body.get("output_format")).strip() != "":
                        of = str(body.get("output_format")).strip().lower()
                        if of not in ("wav", "flac", "mp3"):
                            self._send_json(400, {"ok": False, "error": _bt("invalid_output_format")})
                            return
                        clean_vsep["output_format"] = of
                    if body.get("dereverb") is not None:
                        if not isinstance(body.get("dereverb"), bool):
                            self._send_json(400, {"ok": False, "error": _bt("vsep_failed")})
                            return
                        clean_vsep["dereverb"] = bool(body.get("dereverb"))
                    try:
                        raw_res = bridge.on_separate_vocals(clean_vsep)
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("vsep_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("vsep_failed")})
                        return
                    http_code, safe_res = _finalize_bridge_response(
                        raw_res,
                        default_ok_code=202,
                        token=bridge.token,
                        default_error=_bt("vsep_failed"),
                    )
                    self._send_json(http_code, safe_res)
                    return
                if path == "/api/transcribe":
                    if bridge.on_transcribe is None:
                        self._send_json(501, {"ok": False, "error": _bt("transcribe_not_enabled")})
                        return
                    for forbidden_k in ("output_path", "output_dir", "input_path", "file_path", "path", "dir"):
                        if forbidden_k in body and body[forbidden_k] is not None:
                            self._send_json(400, {"ok": False, "error": _bt("custom_output_path_forbidden")})
                            return
                    sk_str = _validate_bridge_stream_key(body.get("stream_key"))
                    if sk_str is None:
                        self._send_json(400, {"ok": False, "error": _bt("invalid_stream_key")})
                        return
                    clean_tr: dict[str, Any] = {"stream_key": sk_str}
                    if body.get("glossary_category") is not None and str(body.get("glossary_category")).strip() != "":
                        gc = _validate_bridge_glossary_category(body.get("glossary_category"), max_len=120)
                        if gc is None:
                            self._send_json(400, {"ok": False, "error": _bt("glossary_category_required")})
                            return
                        clean_tr["glossary_category"] = gc
                    if body.get("diarize_enabled") is not None:
                        if not isinstance(body.get("diarize_enabled"), bool):
                            self._send_json(400, {"ok": False, "error": _bt("transcribe_failed")})
                            return
                        clean_tr["diarize_enabled"] = bool(body.get("diarize_enabled"))
                    if body.get("speakers") is not None:
                        raw_spk = body.get("speakers")
                        if isinstance(raw_spk, bool) or not isinstance(raw_spk, int) or not (2 <= raw_spk <= 6):
                            self._send_json(400, {"ok": False, "error": _bt("invalid_speakers_count")})
                            return
                        clean_tr["speakers"] = raw_spk
                    if body.get("diarize_output_mode") is not None and str(body.get("diarize_output_mode")).strip() != "":
                        dom = str(body.get("diarize_output_mode")).strip().lower()
                        if dom not in ("merged", "per_speaker", "both"):
                            self._send_json(400, {"ok": False, "error": _bt("invalid_diarize_output_mode")})
                            return
                        clean_tr["diarize_output_mode"] = dom
                    if body.get("translate_target") is not None and str(body.get("translate_target")).strip() != "":
                        tt = _sanitize_bridge_header_str(body.get("translate_target"), max_len=20)
                        allowed_langs = {"zh-TW", "zh-CN", "ja", "en", "ko", "yue", "id", "de", "fr", "none"}
                        if tt not in allowed_langs:
                            self._send_json(400, {"ok": False, "error": _bt("invalid_translate_target")})
                            return
                        if tt != "none":
                            clean_tr["translate_target"] = tt
                    try:
                        raw_res = bridge.on_transcribe(clean_tr)
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("transcribe_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("transcribe_failed")})
                        return
                    http_code, safe_res = _finalize_bridge_response(
                        raw_res,
                        default_ok_code=202,
                        token=bridge.token,
                        default_error=_bt("transcribe_failed"),
                    )
                    self._send_json(http_code, safe_res)
                    return
                if path == "/api/glossary/edit":
                    if bridge.on_edit_glossary is None:
                        self._send_json(501, {"ok": False, "error": _bt("glossary_not_enabled")})
                        return
                    for forbidden_k in ("file", "file_path", "import_path", "path", "dir"):
                        if forbidden_k in body and body[forbidden_k] is not None:
                            self._send_json(400, {"ok": False, "error": _bt("custom_output_path_forbidden")})
                            return
                    g_act = str(body.get("action") or "").strip().lower()
                    if g_act not in ("add_group", "add_entries"):
                        self._send_json(400, {"ok": False, "error": _bt("invalid_glossary_action")})
                        return
                    cat = _validate_bridge_glossary_category(body.get("category"), max_len=120)
                    if cat is None:
                        self._send_json(400, {"ok": False, "error": _bt("glossary_category_required")})
                        return
                    raw_entries = body.get("entries")
                    clean_entries: list[str] = []
                    if raw_entries is not None:
                        if not isinstance(raw_entries, list):
                            self._send_json(400, {"ok": False, "error": _bt("glossary_entries_invalid")})
                            return
                        if len(raw_entries) > 200:
                            self._send_json(400, {"ok": False, "error": _bt("glossary_entries_too_many")})
                            return
                        for it in raw_entries:
                            if not isinstance(it, str):
                                self._send_json(400, {"ok": False, "error": _bt("glossary_entries_invalid")})
                                return
                            c_it = _sanitize_bridge_header_str(it, max_len=120)
                            if c_it:
                                clean_entries.append(c_it)
                    if g_act == "add_entries" and not clean_entries:
                        self._send_json(400, {"ok": False, "error": _bt("glossary_entries_invalid")})
                        return
                    try:
                        raw_res = bridge.on_edit_glossary(
                            {"action": g_act, "category": cat, "entries": clean_entries}
                        )
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("glossary_edit_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("glossary_edit_failed")})
                        return
                    http_code, safe_res = _finalize_bridge_response(
                        raw_res,
                        default_ok_code=200,
                        token=bridge.token,
                        default_error=_bt("glossary_edit_failed"),
                    )
                    self._send_json(http_code, safe_res)
                    return
                if path == "/api/streamer_memory/update":
                    if bridge.on_update_streamer_memory is None:
                        self._send_json(501, {"ok": False, "error": _bt("memory_not_enabled")})
                        return
                    m_act = str(body.get("action") or "").strip().lower()
                    if m_act not in ("append_notes", "add_terms"):
                        self._send_json(400, {"ok": False, "error": _bt("invalid_memory_action")})
                        return
                    streamer_name = _validate_bridge_identifier(body.get("streamer"), max_len=100)
                    if streamer_name is None:
                        self._send_json(400, {"ok": False, "error": _bt("streamer_required")})
                        return
                    clean_mem: dict[str, Any] = {"action": m_act, "streamer": streamer_name}
                    if m_act == "append_notes":
                        raw_notes = body.get("notes")
                        if not isinstance(raw_notes, str):
                            self._send_json(400, {"ok": False, "error": _bt("memory_notes_required")})
                            return
                        clean_notes = _sanitize_bridge_header_str(raw_notes, max_len=1000)
                        if not clean_notes:
                            self._send_json(400, {"ok": False, "error": _bt("memory_notes_required")})
                            return
                        clean_mem["notes"] = clean_notes
                    else:
                        raw_terms = body.get("terms")
                        if not isinstance(raw_terms, list) or not raw_terms or len(raw_terms) > 100:
                            self._send_json(400, {"ok": False, "error": _bt("memory_terms_invalid")})
                            return
                        clean_terms: list[str] = []
                        for tm in raw_terms:
                            if not isinstance(tm, str):
                                self._send_json(400, {"ok": False, "error": _bt("memory_terms_invalid")})
                                return
                            c_tm = _sanitize_bridge_header_str(tm, max_len=60)
                            if c_tm:
                                clean_terms.append(c_tm)
                        if not clean_terms:
                            self._send_json(400, {"ok": False, "error": _bt("memory_terms_invalid")})
                            return
                        clean_mem["terms"] = clean_terms
                    try:
                        raw_res = bridge.on_update_streamer_memory(clean_mem)
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("memory_update_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("memory_update_failed")})
                        return
                    http_code, safe_res = _finalize_bridge_response(
                        raw_res,
                        default_ok_code=200,
                        token=bridge.token,
                        default_error=_bt("memory_update_failed"),
                    )
                    self._send_json(http_code, safe_res)
                    return
                if path == "/api/schedules/relay_or_collab":
                    if bridge.on_create_relay_or_collab is None:
                        self._send_json(501, {"ok": False, "error": _bt("relay_collab_not_enabled")})
                        return
                    for forbidden_k in ("output_path", "output_dir", "folder_path", "path", "dir", "dest"):
                        if forbidden_k in body and body[forbidden_k] is not None:
                            self._send_json(400, {"ok": False, "error": _bt("custom_output_path_forbidden")})
                            return
                    p_mode = str(body.get("mode") or "").strip().lower()
                    if p_mode not in ("relay", "collab"):
                        self._send_json(400, {"ok": False, "error": _bt("invalid_project_mode")})
                        return
                    p_title = _validate_bridge_identifier(body.get("title"), max_len=120)
                    if p_title is None:
                        self._send_json(400, {"ok": False, "error": _bt("project_title_required")})
                        return
                    raw_members = body.get("members")
                    if not isinstance(raw_members, list) or not raw_members or len(raw_members) > 50:
                        self._send_json(400, {"ok": False, "error": _bt("project_members_required")})
                        return
                    dns_cache: dict[str, bool] = {}
                    dns_deadline = time.monotonic() + _MAX_BRIDGE_BATCH_BUDGET_SEC
                    clean_members: list[dict[str, Any]] = []
                    for mem in raw_members:
                        if not isinstance(mem, dict):
                            self._send_json(400, {"ok": False, "error": _bt("project_member_invalid")})
                            return
                        m_name = _validate_bridge_identifier(mem.get("name"), max_len=100)
                        raw_m_url = mem.get("url")
                        m_url = raw_m_url.strip() if isinstance(raw_m_url, str) else ""
                        if (
                            m_name is None
                            or not m_url
                            or not _validate_bridge_url_with_cache(
                                m_url,
                                local_only=local_only_now,
                                dns_cache=dns_cache,
                                deadline=dns_deadline,
                                max_len=MAX_BRIDGE_URL_LEN,
                            )
                        ):
                            self._send_json(400, {"ok": False, "error": _bt("project_member_invalid")})
                            return
                        m_row: dict[str, Any] = {"name": m_name, "url": m_url}
                        if mem.get("start_utc") is not None and str(mem.get("start_utc")).strip() != "":
                            m_row["start_utc"] = _sanitize_bridge_header_str(mem.get("start_utc"), max_len=64)
                        if mem.get("role") is not None and str(mem.get("role")).strip() != "":
                            m_row["role"] = _sanitize_bridge_header_str(mem.get("role"), max_len=40)
                        if mem.get("order") is not None:
                            raw_ord = mem.get("order")
                            if isinstance(raw_ord, bool) or not isinstance(raw_ord, int) or not (1 <= raw_ord <= 50):
                                self._send_json(400, {"ok": False, "error": _bt("project_member_invalid")})
                                return
                            m_row["order"] = raw_ord
                        clean_members.append(m_row)
                    try:
                        raw_res = bridge.on_create_relay_or_collab(
                            {"mode": p_mode, "title": p_title, "members": clean_members}
                        )
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("relay_collab_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("relay_collab_failed")})
                        return
                    http_code, safe_res = _finalize_bridge_response(
                        raw_res,
                        default_ok_code=201,
                        token=bridge.token,
                        default_error=_bt("relay_collab_failed"),
                    )
                    self._send_json(http_code, safe_res)
                    return
                if path == "/api/relay/start":
                    if bridge.on_start_relay is None:
                        self._send_json(501, {"ok": False, "error": _bt("relay_not_enabled")})
                        return
                    for forbidden_k in ("output_path", "output_dir", "folder_path", "path", "dir", "dest", "file_path"):
                        if forbidden_k in body and body[forbidden_k] is not None:
                            self._send_json(400, {"ok": False, "error": _bt("custom_output_path_forbidden")})
                            return
                    raw_keys = body.get("stream_keys")
                    if not isinstance(raw_keys, list) or not raw_keys:
                        self._send_json(400, {"ok": False, "error": _bt("relay_stream_keys_invalid")})
                        return
                    if len(raw_keys) > 20:
                        self._send_json(400, {"ok": False, "error": _bt("relay_stream_keys_too_many")})
                        return
                    clean_keys: list[str] = []
                    for item in raw_keys:
                        if not isinstance(item, str):
                            self._send_json(400, {"ok": False, "error": _bt("relay_stream_keys_invalid")})
                            return
                        sk = _validate_bridge_stream_key(item)
                        if sk is None:
                            self._send_json(400, {"ok": False, "error": _bt("invalid_stream_key")})
                            return
                        clean_keys.append(sk)
                    raw_on_err = body.get("on_error")
                    on_err_val = "continue"
                    if raw_on_err is not None and str(raw_on_err).strip() != "":
                        on_err_val = str(raw_on_err).strip().lower()
                        if on_err_val not in ("continue", "stop"):
                            self._send_json(400, {"ok": False, "error": _bt("relay_invalid_on_error")})
                            return
                    raw_diarize = body.get("diarize_enabled")
                    if raw_diarize is not None and not isinstance(raw_diarize, bool):
                        self._send_json(400, {"ok": False, "error": _bt("relay_start_failed")})
                        return
                    clean_gcat = ""
                    if body.get("glossary_category") is not None and str(body.get("glossary_category")).strip() != "":
                        valid_gcat = _validate_bridge_glossary_category(body.get("glossary_category"), max_len=120)
                        if valid_gcat is None:
                            self._send_json(400, {"ok": False, "error": _bt("glossary_category_required")})
                            return
                        clean_gcat = valid_gcat
                    clean_relay_req: dict[str, Any] = {
                        "stream_keys": clean_keys,
                        "glossary_category": clean_gcat,
                        "diarize_enabled": bool(raw_diarize) if raw_diarize is not None else False,
                        "search_query": _sanitize_bridge_header_str(body.get("search_query"), max_len=200),
                        "on_error": on_err_val,
                    }
                    try:
                        raw_res = bridge.on_start_relay(clean_relay_req)
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("relay_start_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("relay_start_failed")})
                        return
                    http_code, safe_res = _finalize_bridge_response(
                        raw_res,
                        default_ok_code=202,
                        token=bridge.token,
                        default_error=_bt("relay_start_failed"),
                    )
                    self._send_json(http_code, safe_res)
                    return
                if path == "/api/relay/cancel":
                    if bridge.on_cancel_relay is None:
                        self._send_json(501, {"ok": False, "error": _bt("relay_not_enabled")})
                        return
                    jid = _validate_bridge_identifier(body.get("job_id"), max_len=64)
                    if jid is None:
                        self._send_json(400, {"ok": False, "error": _bt("relay_job_id_required")})
                        return
                    try:
                        raw_res = bridge.on_cancel_relay({"job_id": jid})
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("relay_cancel_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("relay_cancel_failed")})
                        return
                    http_code, safe_res = _finalize_bridge_response(
                        raw_res,
                        default_ok_code=200,
                        token=bridge.token,
                        default_error=_bt("relay_job_not_found") if isinstance(raw_res, Mapping) and (raw_res.get("not_found") or raw_res.get("http_status") == 404) else _bt("relay_cancel_failed"),
                    )
                    self._send_json(http_code, safe_res)
                    return
                if path == "/api/channels":
                    if bridge.on_save_channel is None:
                        self._send_json(501, {"ok": False, "error": _bt("channels_not_enabled")})
                        return
                    for forbidden_k in ("output_path", "output_dir", "folder_path", "file_path", "path", "dir", "dest"):
                        if forbidden_k in body and body[forbidden_k] is not None:
                            self._send_json(400, {"ok": False, "error": _bt("custom_output_path_forbidden")})
                            return
                    ch_name = _validate_bridge_identifier(body.get("name"), max_len=100)
                    if ch_name is None:
                        self._send_json(400, {"ok": False, "error": _bt("streamer_required")})
                        return
                    raw_url_val = body.get("channel_url")
                    raw_url = raw_url_val.strip() if isinstance(raw_url_val, str) else ""
                    if not raw_url or not _validate_bridge_url_with_cache(
                        raw_url,
                        local_only=local_only_now,
                        max_len=300,
                    ):
                        self._send_json(400, {"ok": False, "error": _bt("invalid_public_url")})
                        return
                    clean_ch: dict[str, Any] = {
                        "name": ch_name,
                        "channel_url": raw_url,
                    }
                    if "aliases" in body and body["aliases"] is not None:
                        raw_aliases = body["aliases"]
                        if not isinstance(raw_aliases, list) or len(raw_aliases) > 10:
                            self._send_json(400, {"ok": False, "error": _bt("channel_save_failed")})
                            return
                        clean_aliases: list[str] = []
                        for al in raw_aliases:
                            if not isinstance(al, str):
                                self._send_json(400, {"ok": False, "error": _bt("channel_save_failed")})
                                return
                            c_al = _sanitize_bridge_header_str(al, max_len=100)
                            if c_al:
                                clean_aliases.append(c_al)
                        clean_ch["aliases"] = clean_aliases
                    try:
                        raw_res = bridge.on_save_channel(clean_ch)
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("channel_save_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("channel_save_failed")})
                        return
                    http_code, safe_res = _finalize_bridge_response(
                        raw_res,
                        default_ok_code=200,
                        token=bridge.token,
                        default_error=_bt("channel_save_failed"),
                    )
                    self._send_json(http_code, safe_res)
                    return
                if path == "/api/probe_channel":
                    if bridge.on_probe_channel is None:
                        self._send_json(501, {"ok": False, "error": _bt("channels_not_enabled")})
                        return
                    for forbidden_k in ("output_path", "output_dir", "folder_path", "file_path", "path", "dir", "dest"):
                        if forbidden_k in body and body[forbidden_k] is not None:
                            self._send_json(400, {"ok": False, "error": _bt("custom_output_path_forbidden")})
                            return
                    raw_target_val = body.get("target")
                    if not isinstance(raw_target_val, str) or not raw_target_val.strip():
                        self._send_json(400, {"ok": False, "error": _bt("target_required")})
                        return
                    raw_target = raw_target_val.strip()
                    if local_only_now:
                        self._send_json(
                            403,
                            {
                                "ok": False,
                                "local_only": True,
                                "local_only_blocked": True,
                                "error": _bt("env_local_only_blocked"),
                            },
                        )
                        return
                    if _is_scheme_like_target(raw_target):
                        if not _validate_bridge_url_with_cache(
                            raw_target,
                            local_only=False,
                            max_len=MAX_BRIDGE_URL_LEN,
                        ):
                            self._send_json(400, {"ok": False, "error": _bt("invalid_public_url")})
                            return
                        clean_target = raw_target
                    else:
                        valid_target = _validate_bridge_identifier(raw_target, max_len=100)
                        if valid_target is None:
                            self._send_json(400, {"ok": False, "error": _bt("target_required")})
                            return
                        clean_target = valid_target
                    include_vods_val = body.get("include_vods", True)
                    if include_vods_val is None:
                        include_vods_val = True
                    if not isinstance(include_vods_val, bool):
                        self._send_json(400, {"ok": False, "error": _bt("probe_channel_failed")})
                        return
                    raw_query_val = body.get("query")
                    if raw_query_val is None:
                        raw_query_val = ""
                    if not isinstance(raw_query_val, str):
                        self._send_json(400, {"ok": False, "error": _bt("probe_channel_failed")})
                        return
                    clean_query_val = "".join(
                        ch for ch in raw_query_val if ord(ch) >= 32 and ord(ch) != 127
                    ).strip()[:100]
                    raw_vod_limit = body.get("vod_limit")
                    if raw_vod_limit is not None and (
                        isinstance(raw_vod_limit, bool) or not isinstance(raw_vod_limit, int)
                    ):
                        self._send_json(400, {"ok": False, "error": _bt("probe_channel_failed")})
                        return
                    if clean_query_val:
                        vod_limit_val = 10 if raw_vod_limit is None else max(1, min(30, raw_vod_limit))
                    else:
                        vod_limit_val = 5 if raw_vod_limit is None else max(1, min(50, raw_vod_limit))
                    try:
                        raw_res = bridge.on_probe_channel(
                            {
                                "target": clean_target,
                                "include_vods": include_vods_val,
                                "vod_limit": vod_limit_val,
                                "query": clean_query_val,
                            }
                        )
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("probe_channel_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("probe_channel_failed")})
                        return
                    http_code, safe_res = _finalize_bridge_response(
                        raw_res,
                        default_ok_code=200,
                        token=bridge.token,
                        default_error=_bt("probe_channel_failed"),
                    )
                    self._send_json(http_code, safe_res)
                    return
                if path == "/api/schedule_live":
                    if bridge.on_schedule_live is None:
                        self._send_json(501, {"ok": False, "error": _bt("channels_not_enabled")})
                        return
                    for forbidden_k in ("output_path", "output_dir", "folder_path", "file_path", "path", "dir", "dest"):
                        if forbidden_k in body and body[forbidden_k] is not None:
                            self._send_json(400, {"ok": False, "error": _bt("custom_output_path_forbidden")})
                            return
                    raw_url_val = body.get("url")
                    raw_target_val = body.get("target")
                    if raw_url_val is not None and not isinstance(raw_url_val, str):
                        self._send_json(400, {"ok": False, "error": _bt("invalid_public_url")})
                        return
                    if raw_target_val is not None and not isinstance(raw_target_val, str):
                        self._send_json(400, {"ok": False, "error": _bt("target_required")})
                        return
                    raw_url = raw_url_val.strip() if isinstance(raw_url_val, str) else ""
                    raw_target = raw_target_val.strip() if isinstance(raw_target_val, str) else ""
                    if not raw_url and not raw_target:
                        self._send_json(400, {"ok": False, "error": _bt("target_required")})
                        return
                    sched_dns_cache: dict[str, bool] = {}
                    clean_sched: dict[str, Any] = {}
                    if raw_url:
                        if not _validate_bridge_url_with_cache(
                            raw_url,
                            local_only=local_only_now,
                            dns_cache=sched_dns_cache,
                            max_len=MAX_BRIDGE_URL_LEN,
                        ):
                            self._send_json(400, {"ok": False, "error": _bt("invalid_public_url")})
                            return
                        clean_sched["url"] = raw_url
                    if raw_target:
                        if _is_scheme_like_target(raw_target):
                            if not _validate_bridge_url_with_cache(
                                raw_target,
                                local_only=local_only_now,
                                dns_cache=sched_dns_cache,
                                max_len=MAX_BRIDGE_URL_LEN,
                            ):
                                self._send_json(400, {"ok": False, "error": _bt("invalid_public_url")})
                                return
                            clean_sched["target"] = raw_target
                        else:
                            valid_t = _validate_bridge_identifier(raw_target, max_len=100)
                            if valid_t is None:
                                self._send_json(400, {"ok": False, "error": _bt("target_required")})
                                return
                            clean_sched["target"] = valid_t
                    raw_quality = body.get("quality")
                    if raw_quality is not None and str(raw_quality).strip():
                        if not isinstance(raw_quality, str):
                            self._send_json(400, {"ok": False, "error": _bt("invalid_quality_preset")})
                            return
                        q_val = raw_quality.strip().lower()
                        if q_val not in ("best", "1080p", "720p", "480p", "audio_only"):
                            self._send_json(400, {"ok": False, "error": _bt("invalid_quality_preset")})
                            return
                        clean_sched["quality"] = q_val
                    if body.get("title") is not None:
                        if not isinstance(body.get("title"), str):
                            self._send_json(400, {"ok": False, "error": _bt("schedule_live_failed")})
                            return
                        c_title = _sanitize_bridge_header_str(body.get("title"), max_len=200)
                        if c_title:
                            clean_sched["title"] = c_title
                    for tk_name in ("start_time", "end_time"):
                        tv = body.get(tk_name)
                        if tv is not None and str(tv).strip() != "":
                            if isinstance(tv, bool) or not isinstance(tv, (str, int, float)):
                                self._send_json(400, {"ok": False, "error": _bt("time_invalid")})
                                return
                            if isinstance(tv, (int, float)) and not _is_finite_number(tv):
                                self._send_json(400, {"ok": False, "error": _bt("time_not_finite")})
                                return
                            clean_sched[tk_name] = _sanitize_bridge_header_str(tv, max_len=64)
                    if body.get("category") is not None and str(body.get("category")).strip() != "":
                        valid_cat = _validate_bridge_identifier(body.get("category"), max_len=100)
                        if valid_cat is None:
                            self._send_json(400, {"ok": False, "error": _bt("schedule_live_failed")})
                            return
                        clean_sched["category"] = valid_cat
                    try:
                        raw_res = bridge.on_schedule_live(clean_sched)
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("schedule_live_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("schedule_live_failed")})
                        return
                    http_code, safe_res = _finalize_bridge_response(
                        raw_res,
                        default_ok_code=201,
                        token=bridge.token,
                        default_error=_bt("schedule_live_failed"),
                    )
                    self._send_json(http_code, safe_res)
                    return
                if path == "/api/set_language":
                    if bridge.on_set_language is None:
                        self._send_json(501, {"ok": False, "error": _bt("lang_not_enabled")})
                        return
                    raw_lang = (
                        body.get("ui_language")
                        if body.get("ui_language") is not None
                        else (body.get("lang") if body.get("lang") is not None else body.get("language"))
                    )
                    if not isinstance(raw_lang, str):
                        self._send_json(400, {"ok": False, "error": _bt("lang_switch_failed")})
                        return
                    canonical_lang = _CANONICAL_BRIDGE_LANGUAGES.get(raw_lang.strip().lower())
                    if not canonical_lang:
                        self._send_json(400, {"ok": False, "error": _bt("lang_switch_failed")})
                        return
                    try:
                        res = bridge.on_set_language({"ui_language": canonical_lang})
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("lang_switch_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("lang_switch_failed")})
                        return
                    if isinstance(res, Mapping):
                        http_code, safe_res = _finalize_bridge_response(
                            res,
                            default_ok_code=200,
                            token=bridge.token,
                            default_error=_bt("lang_switch_failed"),
                            map_locked=True,
                        )
                        self._send_json(http_code, safe_res)
                    elif res is False:
                        self._send_json(400, {"ok": False, "error": _bt("lang_switch_failed")})
                    else:
                        self._send_json(200, {"ok": True, "language_locked": False})
                    return
                if path == "/api/cloud_trim_point":
                    raw_url_val = body.get("url")
                    url = raw_url_val.strip() if isinstance(raw_url_val, str) else ""
                    action = str(body.get("action") or "").strip().lower()
                    raw_time = body.get("time_sec")
                    if (
                        not _validate_bridge_url_with_cache(
                            url,
                            local_only=local_only_now,
                            max_len=MAX_BRIDGE_URL_LEN,
                        )
                        or action not in ("in", "out")
                        or not _is_finite_number(raw_time)
                    ):
                        self._send_json(400, {"ok": False, "error": _bt("timestamp_invalid")})
                        return
                    time_sec = float(raw_time)
                    if not (0.0 <= time_sec < 1e9):
                        self._send_json(400, {"ok": False, "error": _bt("timestamp_invalid")})
                        return
                    if bridge.on_cloud_trim_point is None:
                        self._send_json(200, {"ok": True, "synced": False})
                        return
                    try:
                        raw_res = bridge.on_cloud_trim_point({"url": url, "action": action, "time_sec": time_sec})
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("cloud_trim_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("cloud_trim_failed")})
                        return
                    if isinstance(raw_res, Mapping):
                        http_code, safe_res = _finalize_bridge_response(
                            raw_res,
                            default_ok_code=200,
                            token=bridge.token,
                            default_error=_bt("cloud_trim_failed"),
                        )
                        self._send_json(http_code, safe_res)
                    elif raw_res is False:
                        self._send_json(400, {"ok": False, "error": _bt("cloud_trim_failed")})
                    elif raw_res is None:
                        self._send_json(200, {"ok": True, "synced": False})
                    else:
                        _log_bridge_exception(
                            path,
                            TypeError(f"Unexpected on_cloud_trim_point return type: {type(raw_res).__name__}"),
                            bridge.token,
                        )
                        self._send_json(500, {"ok": False, "error": _bt("cloud_trim_failed")})
                    return
                if path == "/api/seek_ack":
                    raw_tf = body.get("tab_found")
                    raw_wf = body.get("window_focused")
                    if raw_tf is not None and not isinstance(raw_tf, bool):
                        self._send_json(400, {"ok": False, "error": _bt("invalid_json")})
                        return
                    if raw_wf is not None and not isinstance(raw_wf, bool):
                        self._send_json(400, {"ok": False, "error": _bt("invalid_json")})
                        return
                    seq = _sanitize_bridge_header_str(body.get("seq"), max_len=64)
                    raw_tab_id = body.get("tab_id")
                    if raw_tab_id is not None and (isinstance(raw_tab_id, bool) or not isinstance(raw_tab_id, int)):
                        self._send_json(400, {"ok": False, "error": _bt("invalid_json")})
                        return
                    result = {
                        "tab_found": bool(raw_tf) if raw_tf is not None else False,
                        "tab_id": raw_tab_id,
                        "tab_title": _sanitize_bridge_header_str(body.get("tab_title"), max_len=300),
                        "window_focused": bool(raw_wf) if raw_wf is not None else False,
                    }
                    accepted = bridge.acknowledge_seek(seq, result)
                    self._send_json(200, {"ok": True, "accepted": accepted})
                    return
                if path == "/api/stop":
                    if bridge.on_stop_task is None:
                        self._send_json(501, {"ok": False, "error": _bt("stop_not_enabled")})
                        return
                    raw_target_val = body.get("target")
                    if not isinstance(raw_target_val, str) or not raw_target_val.strip():
                        self._send_json(400, {"ok": False, "error": _bt("invalid_stream_key")})
                        return
                    target_raw = raw_target_val.strip()
                    if target_raw.lower() in ("all", "vod"):
                        target = target_raw.lower()
                    elif target_raw.startswith(("http://", "https://")):
                        if len(target_raw) > MAX_BRIDGE_URL_LEN or not _is_valid_bridge_url(target_raw):
                            self._send_json(400, {"ok": False, "error": _bt("invalid_stream_key")})
                            return
                        target = target_raw
                    else:
                        valid_sk = _validate_bridge_stream_key(target_raw)
                        if valid_sk is None:
                            self._send_json(400, {"ok": False, "error": _bt("invalid_stream_key")})
                            return
                        target = valid_sk
                    try:
                        stop_res = bridge.on_stop_task({"target": target})
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("stop_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("stop_failed")})
                        return
                    if isinstance(stop_res, Mapping):
                        http_code, safe_res = _finalize_bridge_response(
                            stop_res,
                            default_ok_code=200,
                            token=bridge.token,
                            default_error=_bt("stop_failed"),
                        )
                        self._send_json(http_code, safe_res)
                    elif stop_res is False:
                        self._send_json(400, {"ok": False, "error": _bt("stop_failed")})
                    elif isinstance(stop_res, str) and stop_res.strip():
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "message": _sanitize_bridge_error_message(stop_res, _bt("stop_sent"), bridge.token, max_len=500),
                            },
                        )
                    else:
                        self._send_json(200, {"ok": True, "message": _bt("stop_sent")})
                    return
                if path in ("/api/focus", "/api/open_settings"):
                    cb = bridge.on_open_settings if path == "/api/open_settings" else bridge.on_focus
                    if cb is None:
                        self._send_json(501, {"ok": False, "error": _bt("focus_failed")})
                        return
                    try:
                        cb_res = cb()
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(
                            400,
                            {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("focus_failed"), bridge.token)},
                        )
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("focus_failed")})
                        return
                    if isinstance(cb_res, Mapping):
                        http_code, safe_res = _finalize_bridge_response(
                            cb_res,
                            default_ok_code=202,
                            token=bridge.token,
                            default_error=_bt("focus_failed"),
                        )
                        if safe_res.get("ok"):
                            safe_res.setdefault("queued", True)
                        self._send_json(http_code, safe_res)
                    elif cb_res is False:
                        self._send_json(500, {"ok": False, "error": _bt("focus_failed")})
                    else:
                        self._send_json(202, {"ok": True, "queued": True})
                    return

                # 支援多網址批次下載（/api/send_urls_batch 或 /api/send_url 帶入 urls 陣列）
                if path == "/api/send_urls_batch" or (path == "/api/send_url" and isinstance(body.get("urls"), list)):
                    action = str(body.get("action") or "download_video").strip()
                    if action not in ("download_video", "download_media", "load_stream"):
                        self._send_json(400, {"ok": False, "error": _bt("unsupported_batch_action")})
                        return
                    raw_urls = body.get("urls")
                    if not isinstance(raw_urls, list) or not raw_urls:
                        self._send_json(400, {"ok": False, "error": _bt("batch_urls_required")})
                        return
                    if len(raw_urls) > MAX_BATCH_URLS:
                        self._send_json(400, {"ok": False, "error": _bt("batch_too_many", max_urls=MAX_BATCH_URLS)})
                        return
                    batch_dns_cache: dict[str, bool] = {}
                    batch_deadline = time.monotonic() + _MAX_BRIDGE_BATCH_BUDGET_SEC
                    valid_urls: list[str] = []
                    seen_urls: set[str] = set()
                    queued_cnt = 0
                    skipped_cnt = 0
                    failed_cnt = 0
                    client_reject_cnt = 0
                    server_error_cnt = 0
                    local_only_reject_cnt = 0
                    for item in raw_urls:
                        if not isinstance(item, str):
                            failed_cnt += 1
                            client_reject_cnt += 1
                            continue
                        u = item.strip()
                        if not u or len(u) > MAX_BRIDGE_URL_LEN or not _validate_bridge_url_with_cache(
                            u,
                            local_only=local_only_now,
                            dns_cache=batch_dns_cache,
                            deadline=batch_deadline,
                            max_len=MAX_BRIDGE_URL_LEN,
                        ):
                            failed_cnt += 1
                            client_reject_cnt += 1
                            continue
                        if u in seen_urls:
                            skipped_cnt += 1
                            continue
                        seen_urls.add(u)
                        valid_urls.append(u)
                    if not valid_urls:
                        self._send_json(
                            400,
                            {
                                "ok": False,
                                "queued": False,
                                "queued_count": 0,
                                "skipped_count": skipped_cnt,
                                "failed_count": failed_cnt,
                                "error": _bt("batch_no_valid_urls"),
                            },
                        )
                        return
                    referer, user_agent = _extract_optional_http_headers(
                        body,
                        local_only=local_only_now,
                        dns_cache=batch_dns_cache,
                        deadline=batch_deadline,
                    )
                    for u in valid_urls:
                        if action in ("download_video", "load_stream"):
                            ok_pre, _err_pre = preflight_video_download_url(
                                u,
                                referer=referer,
                                user_agent=user_agent,
                                timeout_sec=2.0,
                                probe_network=not local_only_now,
                                local_only=local_only_now,
                                dns_cache=batch_dns_cache,
                                deadline=batch_deadline,
                            )
                            if not ok_pre:
                                failed_cnt += 1
                                client_reject_cnt += 1
                                continue
                        sub_payload: dict[str, Any] = {"url": u, "action": action, "mode": "direct", "title": ""}
                        if referer:
                            sub_payload["referer"] = referer
                        if user_agent:
                            sub_payload["user_agent"] = user_agent
                        try:
                            res_item = bridge.on_send_url(sub_payload)
                            ok_item, item_code, _item_body, item_skipped = _interpret_send_url_result(
                                res_item,
                                token=bridge.token,
                                default_error=_bt("cannot_process_url"),
                            )
                            if not ok_item:
                                failed_cnt += 1
                                if item_code == 403:
                                    local_only_reject_cnt += 1
                                    client_reject_cnt += 1
                                elif item_code >= 500:
                                    server_error_cnt += 1
                                else:
                                    client_reject_cnt += 1
                            elif item_skipped:
                                skipped_cnt += 1
                            else:
                                queued_cnt += 1
                        except ValueError as exc:
                            _log_bridge_exception(path, exc, bridge.token)
                            failed_cnt += 1
                            client_reject_cnt += 1
                        except Exception as exc:
                            _log_bridge_exception(path, exc, bridge.token)
                            failed_cnt += 1
                            server_error_cnt += 1
                    parts = [_bt("batch_queued_part", count=queued_cnt)]
                    if skipped_cnt:
                        parts.append(_bt("batch_skipped_part", count=skipped_cnt))
                    if failed_cnt:
                        parts.append(_bt("batch_failed_part", count=failed_cnt))
                    cur_lang = get_language()
                    sep = "，" if cur_lang == "zh-TW" else ("、" if cur_lang == "ja" else ", ")
                    end_mark = "。" if cur_lang in ("zh-TW", "ja") else "."
                    msg = sep.join(parts) + end_mark
                    all_failed = queued_cnt == 0 and skipped_cnt == 0 and failed_cnt > 0
                    resp_payload: dict[str, Any] = {
                        "ok": not all_failed,
                        "queued": queued_cnt > 0,
                        "queued_count": queued_cnt,
                        "skipped_count": skipped_cnt,
                        "failed_count": failed_cnt,
                        "message": msg,
                    }
                    if all_failed:
                        resp_payload["error"] = msg
                        if server_error_cnt > 0:
                            fail_status = 500
                        elif local_only_reject_cnt == failed_cnt:
                            fail_status = 403
                        else:
                            fail_status = 400
                        self._send_json(fail_status, resp_payload)
                    else:
                        self._send_json(202, resp_payload)
                    return

                raw_url_val = body.get("url")
                url = raw_url_val.strip() if isinstance(raw_url_val, str) else ""
                single_dns_cache: dict[str, bool] = {}
                if not url or not _validate_bridge_url_with_cache(
                    url,
                    local_only=local_only_now,
                    dns_cache=single_dns_cache,
                    max_len=MAX_BRIDGE_URL_LEN,
                ):
                    self._send_json(400, {"ok": False, "error": _bt("invalid_public_url")})
                    return

                if path in ("/api/send_url", "/api/send_range"):
                    action = str(body.get("action") or ("download_video" if path == "/api/send_range" else "")).strip()
                    if action not in ("load_stream", "analyze_no_download", "download_video", "download_media", "download_thumbnail"):
                        self._send_json(400, {"ok": False, "error": _bt("unsupported_action")})
                        return
                    default_mode = "direct" if (path == "/api/send_range" or action in ("analyze_no_download", "download_thumbnail")) else "configure"
                    mode = str(body.get("mode") or default_mode).strip().lower()
                    if mode not in ("direct", "configure"):
                        self._send_json(400, {"ok": False, "error": _bt("unsupported_mode")})
                        return
                    referer, user_agent = _extract_optional_http_headers(
                        body,
                        local_only=local_only_now,
                        dns_cache=single_dns_cache,
                    )
                    clean_send_payload: dict[str, Any] = {
                        "url": url,
                        "action": action,
                        "mode": mode,
                    }
                    if body.get("title") is not None:
                        clean_title = _sanitize_bridge_header_str(body.get("title"), max_len=300)
                        if clean_title:
                            clean_send_payload["title"] = clean_title
                    if body.get("note") is not None:
                        clean_note = _sanitize_bridge_header_str(body.get("note"), max_len=500)
                        if clean_note:
                            clean_send_payload["note"] = clean_note
                    if referer:
                        clean_send_payload["referer"] = referer
                    if user_agent:
                        clean_send_payload["user_agent"] = user_agent
                    if body.get("custom_filename") is not None:
                        valid_cfn = _validate_bridge_identifier(body.get("custom_filename"), max_len=120)
                        if valid_cfn is not None:
                            clean_send_payload["custom_filename"] = valid_cfn
                    if "folder" in body and body.get("folder") is not None:
                        try:
                            clean_folder = _validate_bridge_media_folder(body.get("folder"), allow_empty=True)
                        except ValueError as exc:
                            self._send_json(
                                400,
                                {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("invalid_media_folder"), bridge.token)},
                            )
                            return
                        if clean_folder:
                            clean_send_payload["folder"] = clean_folder
                    for bool_key in ("auto_pipeline", "auto_load"):
                        if bool_key in body and body[bool_key] is not None:
                            if not isinstance(body[bool_key], bool):
                                self._send_json(400, {"ok": False, "error": _bt("unsupported_action")})
                                return
                            clean_send_payload[bool_key] = body[bool_key]
                    raw_thumb_val = body.get("thumbnail_url")
                    raw_thumb = raw_thumb_val.strip() if isinstance(raw_thumb_val, str) else ""
                    if raw_thumb and _validate_bridge_url_with_cache(
                        raw_thumb,
                        local_only=local_only_now,
                        dns_cache=single_dns_cache,
                        max_len=MAX_BRIDGE_URL_LEN,
                    ):
                        clean_send_payload["thumbnail_url"] = raw_thumb
                    if action in ("download_video", "load_stream"):
                        ok_pre, err_pre = preflight_video_download_url(
                            url,
                            referer=referer,
                            user_agent=user_agent,
                            probe_network=not local_only_now,
                            local_only=local_only_now,
                            dns_cache=single_dns_cache,
                        )
                        if not ok_pre:
                            self._send_json(400, {"ok": False, "error": err_pre})
                            return

                    # 相容 start_time / end_time（HH:MM:SS、MM:SS 或秒數）與既有 start_sec / end_sec
                    raw_start = body.get("start_sec") if body.get("start_sec") is not None else body.get("start_time")
                    raw_end = body.get("end_sec") if body.get("end_sec") is not None else body.get("end_time")
                    try:
                        parsed_start = parse_bridge_time_to_sec(raw_start)
                        parsed_end = parse_bridge_time_to_sec(raw_end)
                    except (ValueError, OverflowError) as exc:
                        safe_detail = _sanitize_bridge_error_message(exc, _bt("time_invalid"), bridge.token)
                        self._send_json(400, {"ok": False, "error": _bt("range_format_err", detail=safe_detail)})
                        return
                    if parsed_start is not None and (not math.isfinite(parsed_start) or parsed_start < 0):
                        self._send_json(400, {"ok": False, "error": _bt("start_lt_zero")})
                        return
                    if parsed_end is not None and (not math.isfinite(parsed_end) or parsed_end <= 0):
                        self._send_json(400, {"ok": False, "error": _bt("end_le_zero")})
                        return
                    if parsed_start is not None and parsed_end is not None and parsed_end <= parsed_start:
                        self._send_json(400, {"ok": False, "error": _bt("end_le_start")})
                        return
                    raw_ranges = body.get("ranges")
                    if path == "/api/send_range" and parsed_start is None and parsed_end is None and not raw_ranges:
                        self._send_json(400, {"ok": False, "error": _bt("range_required")})
                        return
                    if parsed_start is not None:
                        clean_send_payload["start_sec"] = parsed_start
                    if parsed_end is not None:
                        clean_send_payload["end_sec"] = parsed_end
                    if raw_ranges is not None:
                        if not isinstance(raw_ranges, list):
                            self._send_json(400, {"ok": False, "error": _bt("ranges_must_be_list")})
                            return
                        if len(raw_ranges) > 50:
                            self._send_json(400, {"ok": False, "error": _bt("ranges_too_many")})
                            return
                        norm_ranges: list[dict[str, Any]] = []
                        for item in raw_ranges:
                            if isinstance(item, dict):
                                rs_raw = item.get("start_sec") if item.get("start_sec") is not None else item.get("start_time")
                                re_raw = item.get("end_sec") if item.get("end_sec") is not None else item.get("end_time")
                            elif isinstance(item, (list, tuple)) and len(item) == 2:
                                rs_raw, re_raw = item[0], item[1]
                            else:
                                self._send_json(400, {"ok": False, "error": _bt("range_item_invalid")})
                                return
                            try:
                                rs_v = parse_bridge_time_to_sec(rs_raw)
                                re_v = parse_bridge_time_to_sec(re_raw)
                            except (ValueError, OverflowError) as exc:
                                safe_detail = _sanitize_bridge_error_message(exc, _bt("time_invalid"), bridge.token)
                                self._send_json(400, {"ok": False, "error": _bt("range_item_time_err", detail=safe_detail)})
                                return
                            if (
                                rs_v is None
                                or re_v is None
                                or not math.isfinite(rs_v)
                                or not math.isfinite(re_v)
                                or rs_v < 0
                                or re_v <= rs_v
                            ):
                                self._send_json(400, {"ok": False, "error": _bt("range_item_bounds_err")})
                                return
                            normalized: dict[str, Any] = {"start_sec": rs_v, "end_sec": re_v}
                            if isinstance(item, dict) and item.get("note") is not None:
                                r_note = _sanitize_bridge_header_str(item.get("note"), max_len=500)
                                if r_note:
                                    normalized["note"] = r_note
                            norm_ranges.append(normalized)
                        clean_send_payload["ranges"] = norm_ranges
                    has_range_req = bool(
                        parsed_start is not None
                        or parsed_end is not None
                        or (isinstance(clean_send_payload.get("ranges"), list) and len(clean_send_payload["ranges"]) > 0)
                    )
                    if has_range_req and bridge.check_live_url is not None:
                        try:
                            is_live_blocked = bool(bridge.check_live_url(url))
                        except Exception as exc:
                            _log_bridge_exception(path, exc, bridge.token)
                            self._send_json(503, {"ok": False, "error": _bt("cannot_process_url")})
                            return
                        if is_live_blocked:
                            self._send_json(400, {"ok": False, "error": _bt("live_range_blocked")})
                            return
                    try:
                        result = bridge.on_send_url(clean_send_payload)
                    except ValueError as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        safe_msg = _sanitize_bridge_error_message(exc, _bt("cannot_process_url"), bridge.token)
                        self._send_json(400, {"ok": False, "error": safe_msg})
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("cannot_process_url")})
                        return
                    _ok_s, status_code, result_body, _is_skip = _interpret_send_url_result(
                        result,
                        token=bridge.token,
                        default_error=_bt("cannot_process_url"),
                    )
                    self._send_json(status_code, result_body)
                    return

                clean_marker: dict[str, Any] = {"url": url}
                if body.get("title") is not None:
                    clean_marker["title"] = _sanitize_bridge_header_str(body.get("title"), max_len=300)
                if body.get("note") is not None:
                    clean_marker["note"] = _sanitize_bridge_header_str(body.get("note"), max_len=500)
                marker_has_range = body.get("start_sec") is not None or body.get("end_sec") is not None
                if marker_has_range:
                    if body.get("start_sec") is None or body.get("end_sec") is None:
                        self._send_json(400, {"ok": False, "error": _bt("range_item_bounds_err")})
                        return
                    if not _is_finite_number(body["start_sec"]) or not _is_finite_number(body["end_sec"]):
                        self._send_json(400, {"ok": False, "error": _bt("range_item_bounds_err")})
                        return
                    m_start = float(body["start_sec"])
                    m_end = float(body["end_sec"])
                    if m_start < 0 or m_end <= m_start:
                        self._send_json(400, {"ok": False, "error": _bt("range_item_bounds_err")})
                        return
                    clean_marker["start_sec"] = m_start
                    clean_marker["end_sec"] = m_end
                for created_key in ("in_created_at", "out_created_at", "created_at"):
                    if created_key in body and body[created_key] is not None:
                        if not _is_finite_number(body[created_key]) or float(body[created_key]) < 0:
                            self._send_json(400, {"ok": False, "error": _bt("timestamp_invalid")})
                            return
                        clean_marker[created_key] = float(body[created_key])
                timestamp = body.get("timestamp_sec")
                if timestamp is None:
                    timestamp = body.get("time_sec")
                if timestamp is None and marker_has_range:
                    timestamp = clean_marker.get("start_sec")
                if not _is_finite_number(timestamp) or float(timestamp) < 0:
                    self._send_json(400, {"ok": False, "error": _bt("timestamp_invalid")})
                    return
                clean_marker["timestamp_sec"] = float(timestamp)
                for key in ("pre_sec", "post_sec"):
                    if key in body and body[key] is not None:
                        if not _is_finite_number(body[key]):
                            self._send_json(400, {"ok": False, "error": _bt("marker_offset_invalid")})
                            return
                        offset_val = float(body[key])
                        if offset_val < 0:
                            self._send_json(400, {"ok": False, "error": _bt("marker_offset_neg")})
                            return
                        clean_marker[key] = offset_val
                try:
                    mk_res = bridge.on_add_marker(clean_marker)
                except ValueError as exc:
                    _log_bridge_exception(path, exc, bridge.token)
                    self._send_json(
                        400,
                        {"ok": False, "error": _sanitize_bridge_error_message(exc, _bt("marker_failed"), bridge.token)},
                    )
                    return
                except Exception as exc:
                    _log_bridge_exception(path, exc, bridge.token)
                    self._send_json(500, {"ok": False, "error": _bt("marker_failed")})
                    return
                if isinstance(mk_res, Mapping):
                    http_code, safe_res = _finalize_bridge_response(
                        mk_res,
                        default_ok_code=202,
                        token=bridge.token,
                        default_error=_bt("marker_failed"),
                    )
                    if safe_res.get("ok"):
                        safe_res.setdefault("queued", True)
                    self._send_json(http_code, safe_res)
                elif mk_res is False:
                    self._send_json(400, {"ok": False, "error": _bt("marker_failed")})
                else:
                    self._send_json(202, {"ok": True, "queued": True})

        return Handler


BROWSER_EXTENSION_CORE_FILES: tuple[str, ...] = (
    "manifest.json",
    "popup.js",
    "content.js",
    "background.js",
    "popup.html",
    "i18n.js",
)
MAX_EXTENSION_CORE_FILE_BYTES: int = 2 * 1024 * 1024
MAX_EXTENSION_FINGERPRINT_CACHE_BYTES: int = 64 * 1024
_EXT_FINGERPRINT_LOCK = threading.Lock()


def _read_bounded_regular_file(path: Path, max_bytes: int, *, root_dir: Optional[Path] = None) -> Optional[bytes]:
    """安全讀取一般檔案（拒絕 symlink、檢核目錄邊界與單檔大小上限；讀取失敗回傳 None）。"""
    try:
        if path.is_symlink() or not path.is_file():
            return None
        if root_dir is not None:
            resolved_root = root_dir.resolve()
            resolved_file = path.resolve()
            if resolved_root not in resolved_file.parents and resolved_file != resolved_root:
                return None
        st = path.stat()
        if st.st_size > max_bytes:
            return None
        with open(path, "rb") as fh:
            raw = fh.read(max_bytes + 1)
        if len(raw) > max_bytes:
            return None
        return raw
    except OSError:
        return None


def compute_browser_extension_fingerprint(ext_dir: Path) -> str:
    """計算 browser_extension/ 核心檔案的純本機合併指紋（version:sha256前16碼），零網路請求、拒 symlink 與超限檔且不產殘缺雜湊。"""
    ext_path = Path(ext_dir)
    if ext_path.is_symlink() or not ext_path.is_dir():
        return ""
    version = ""
    manifest_path = ext_path / "manifest.json"
    if manifest_path.is_symlink():
        return ""
    if manifest_path.exists():
        manifest_bytes = _read_bounded_regular_file(
            manifest_path, MAX_EXTENSION_CORE_FILE_BYTES, root_dir=ext_path
        )
        if manifest_bytes is None:
            return ""
        try:
            manifest_data = json.loads(manifest_bytes.decode("utf-8-sig"))
            if isinstance(manifest_data, dict):
                version = str(manifest_data.get("version") or "").strip()
        except Exception:
            version = ""
    hasher = hashlib.sha256()
    found_any = False
    for rel_name in BROWSER_EXTENSION_CORE_FILES:
        file_path = ext_path / rel_name
        if file_path.is_symlink():
            return ""
        if not file_path.exists():
            continue
        raw = _read_bounded_regular_file(
            file_path, MAX_EXTENSION_CORE_FILE_BYTES, root_dir=ext_path
        )
        if raw is None:
            # 單檔存在但讀取失敗／超限時絕不跳過，避免產出殘缺雜湊導致誤判
            return ""
        found_any = True
        hasher.update(rel_name.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(raw)
        hasher.update(b"\x00")
    if not found_any:
        return ""
    digest16 = hasher.hexdigest()[:16]
    return f"{version}:{digest16}" if version else digest16


def load_browser_extension_fingerprint(cache_path: Path) -> str:
    """讀取上次紀錄的瀏覽器插件指紋（拒 symlink、限大小、容忍 UTF-8 BOM）；若無效則回傳空字串。"""
    p = Path(cache_path)
    if p.is_symlink() or p.parent.is_symlink() or not p.is_file():
        return ""
    raw = _read_bounded_regular_file(p, MAX_EXTENSION_FINGERPRINT_CACHE_BYTES)
    if raw is None:
        return ""
    try:
        data = json.loads(raw.decode("utf-8-sig"))
        if isinstance(data, dict):
            return str(data.get("fingerprint") or "").strip()
    except Exception:
        pass
    return ""


def save_browser_extension_fingerprint(cache_path: Path, fingerprint: str) -> bool:
    """以執行緒安全、唯一暫存檔與 fsync 原子寫入方式儲存瀏覽器插件基準指紋（拒 symlink）。"""
    fp = str(fingerprint or "").strip()
    if not fp:
        return False
    p = Path(cache_path)
    if p.is_symlink() or p.parent.is_symlink():
        return False
    with _EXT_FINGERPRINT_LOCK:
        if p.is_symlink() or p.parent.is_symlink():
            return False
        tmp_path = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}.tmp")
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            if p.is_symlink() or p.parent.is_symlink():
                return False
            payload = {"fingerprint": fp, "updated_at": round(time.time(), 3)}
            encoded = json.dumps(payload, ensure_ascii=False, indent=2)
            with open(tmp_path, "w", encoding="utf-8") as fh:
                fh.write(encoded)
                fh.flush()
                os.fsync(fh.fileno())
            if p.is_symlink():
                return False
            os.replace(str(tmp_path), str(p))
            return True
        except OSError:
            return False
        finally:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass


def check_browser_extension_fingerprint_change(
    ext_dir: Path,
    cache_path: Path,
    *,
    auto_save_baseline: bool = True,
) -> tuple[bool, str, str]:
    """
    比對瀏覽器插件目前磁碟指紋與上次紀錄基準：
    - 首次無基準紀錄：若 auto_save_baseline=True 則靜默寫入基準，回傳 (False, "", current_fp)。
    - 指紋未變動：回傳 (False, prev_fp, current_fp)。
    - 指紋已變動：回傳 (True, prev_fp, current_fp)（不主動覆寫，待提醒確認後再更新基準）。
    """
    current_fp = compute_browser_extension_fingerprint(ext_dir)
    if not current_fp:
        return False, "", ""
    prev_fp = load_browser_extension_fingerprint(cache_path)
    if not prev_fp:
        if auto_save_baseline:
            save_browser_extension_fingerprint(cache_path, current_fp)
        return False, "", current_fp
    if prev_fp == current_fp:
        return False, prev_fp, current_fp
    return True, prev_fp, current_fp
