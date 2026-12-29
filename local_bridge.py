"""VTPulse 本機瀏覽器橋接伺服器（僅使用 Python 標準函式庫）。"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
from collections import deque
from i18n import get_language, to_canonical_zh, tr_log
import json
import math
import os
import re
import socket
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
from typing import Any, Callable, Mapping, Optional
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
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel32.CreateMutexW(None, False, name)
    if not handle:
        return None, False
    already_exists = ctypes.get_last_error() == 183
    return int(handle), already_exists


def release_single_instance_mutex(handle: Optional[int]) -> None:
    if os.name != "nt" or not handle:
        return
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle(ctypes.c_void_p(handle))
    except Exception:
        pass


def wake_existing_instance(
    config_path: Path,
    window_title: str,
    ui_language: Optional[str] = None,
) -> bool:
    """優先透過已驗證的 localhost API 喚醒，失敗時使用 Win32 視窗備援；若帶入啟動語系則同步切換。"""
    try:
        pairing = json.loads(Path(config_path).read_text(encoding="utf-8"))
        port = int(pairing.get("port", DEFAULT_BRIDGE_PORT))
        token = str(pairing.get("token") or "")
        if ui_language:
            try:
                lang_req = urllib.request.Request(
                    "http://127.0.0.1:{}/api/set_language".format(port),
                    data=json.dumps({"ui_language": str(ui_language)}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-Clipper-Token": token},
                    method="POST",
                )
                with urllib.request.urlopen(lang_req, timeout=2.0):
                    pass
            except Exception:
                pass
        request = urllib.request.Request(
            "http://127.0.0.1:{}/api/focus".format(port),
            data=b"{}",
            headers={"Content-Type": "application/json", "X-Clipper-Token": token},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=1.5) as response:
            if 200 <= response.status < 300:
                return True
    except Exception:
        pass
    if os.name == "nt":
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
            user32.FindWindowW.restype = ctypes.c_void_p
            user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
            user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
            hwnd = user32.FindWindowW(None, window_title)
            if hwnd:
                user32.ShowWindow(ctypes.c_void_p(hwnd), 9)
                user32.SetForegroundWindow(ctypes.c_void_p(hwnd))
                return True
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
        user32.AllowSetForegroundWindow.restype = ctypes.c_bool
        return bool(user32.AllowSetForegroundWindow(0xFFFFFFFF))  # ASFW_ANY
    except Exception:
        return False


def focus_browser_window(tab_title: str = "") -> bool:
    """Raise the browser window matching an acknowledged tab title, restoring only if minimized."""
    if os.name != "nt":
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_ssize_t)
        user32.EnumWindows.argtypes = [enum_proc, ctypes.c_ssize_t]
        user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
        user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
        user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
        user32.IsIconic.argtypes = [ctypes.c_void_p]
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        wanted = str(tab_title or "").strip().casefold()
        candidates: list[tuple[int, int]] = []

        def visit(hwnd: int, _lparam: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            title_buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, title_buf, length + 1)
            title = title_buf.value
            low = title.casefold()
            is_browser = any(name in low for name in ("google chrome", "microsoft edge", "chromium", "brave"))
            if not is_browser:
                return True
            title_match = bool(wanted and wanted in low)
            candidates.append((0 if title_match else 1, int(hwnd)))
            return True

        callback = enum_proc(visit)
        user32.EnumWindows(callback, 0)
        if not candidates:
            return False
        candidates.sort()
        hwnd = ctypes.c_void_p(candidates[0][1])
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE only for minimized windows
        return bool(user32.SetForegroundWindow(hwnd))
    except Exception:
        return False


_VTPULSE_LAUNCHER_VERSION = "1.2.0.0"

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

    [STAThread]
    private static int Main(string[] args)
    {
        string baseDir = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\', '/');
        try
        {
            string converterPy = Path.Combine(baseDir, "converter.py");
            string venvPythonw = Path.Combine(baseDir, ".venv", "Scripts", "pythonw.exe");
            string venvPython = Path.Combine(baseDir, ".venv", "Scripts", "python.exe");
            string targetExe = File.Exists(venvPythonw) ? venvPythonw : (File.Exists(venvPython) ? venvPython : null);

            if (!string.IsNullOrEmpty(targetExe) && File.Exists(converterPy))
            {
                StringBuilder argBuilder = new StringBuilder();
                argBuilder.Append(QuoteArg(converterPy));
                if (args != null)
                {
                    for (int i = 0; i < args.Length; i++)
                    {
                        argBuilder.Append(' ');
                        argBuilder.Append(QuoteArg(args[i]));
                    }
                }
                ProcessStartInfo psi = new ProcessStartInfo();
                psi.FileName = targetExe;
                psi.Arguments = argBuilder.ToString();
                psi.WorkingDirectory = baseDir;
                psi.UseShellExecute = false;
                psi.CreateNoWindow = true;
                psi.WindowStyle = ProcessWindowStyle.Hidden;
                Process.Start(psi);
                return 0;
            }

            // 僅當主程式 converter.py 仍在同目錄（例如尚未建立 .venv 的首次安裝情境）時，才退回啟動批次安裝腳本，避免與 .bat 互叫形成無窮迴圈。
            string batPath = Path.Combine(baseDir, "00_Windows Launch Tool.bat");
            if (File.Exists(converterPy) && File.Exists(batPath))
            {
                string forwardedArgs = JoinArgs(args);
                if (!string.IsNullOrEmpty(forwardedArgs))
                {
                    ShowMessage(
                        "尚未偵測到 .venv 執行環境，將先開啟「00_Windows Launch Tool.bat」進行初始化並嘗試轉傳啟動參數。\n\n"
                        + "若首次安裝過程中需要重新啟動視窗，原本的命令列／vtpulse:// 協定參數可能會在重開後遺失，請於安裝完成後再操作一次。",
                        MB_ICONWARNING
                    );
                }
                ProcessStartInfo psi = new ProcessStartInfo();
                psi.FileName = batPath;
                if (!string.IsNullOrEmpty(forwardedArgs))
                {
                    psi.Arguments = forwardedArgs;
                }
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


def _find_windows_csc_exe() -> Optional[Path]:
    """尋找 Windows 內建的 .NET Framework csc.exe。"""
    if sys.platform != "win32":
        return None
    win_dir = Path(os.environ.get("WINDIR") or r"C:\Windows")
    candidates = [
        win_dir / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe",
        win_dir / "Microsoft.NET" / "Framework" / "v4.0.30319" / "csc.exe",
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
        version_dll.GetFileVersionInfoW.restype = ctypes.c_bool
        version_dll.VerQueryValueW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_uint32),
        ]
        version_dll.VerQueryValueW.restype = ctypes.c_bool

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


def build_vtpulse_launcher_exe(
    project_root: Path,
    force: bool = False,
    log: Optional[Callable[[str], None]] = None,
) -> Optional[Path]:
    """利用 Windows 內建 csc.exe 編譯無主控台原生啟動器 VTPulse.exe（支援版本標記自動安全重編與清楚日誌）。"""
    if sys.platform != "win32":
        return None
    root = Path(project_root).resolve()
    exe_path = root / "VTPulse.exe"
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
        tmp_exe = root / "VTPulse.exe.tmp"
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        csc_args = [
            str(csc_exe),
            "/nologo",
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
            try:
                os.replace(str(tmp_exe), str(exe_path))
                return exe_path
            except PermissionError as exc:
                _emit_launcher_log(log, _bt("launcher_replace_locked", error=str(exc)))
                return exe_path if exe_path.is_file() else None
        detail = (res.stderr or res.stdout or "").strip()
        if len(detail) > 400:
            detail = detail[:400] + "..."
        _emit_launcher_log(
            log,
            _bt("launcher_compile_failed", code=res.returncode, detail=detail or "no compiler output"),
        )
    except Exception as exc:
        _emit_launcher_log(log, _bt("launcher_build_exception", error=str(exc)))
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
    """於目前 Windows 使用者登錄檔註冊 vtpulse:// 通訊協定（免系統管理員權限）。"""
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
        bat_launcher = root / "00_Windows Launch Tool.bat"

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
        elif bat_launcher.is_file():
            cmd_str = f'"{bat_launcher}" "%1"'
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
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        res = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "[Environment]::GetFolderPath('Desktop')",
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
            ico_path = root / "assets" / "vtpulse.ico"
            icon_loc = str(ico_path) if ico_path.is_file() else (f"{exe_target},0" if exe_target.is_file() else "")
            ps_lines = [
                "$ws = New-Object -ComObject WScript.Shell",
                f"$sc = $ws.CreateShortcut({_ps_quote(str(shortcut_path))})",
                f"$sc.TargetPath = {_ps_quote(str(target_path))}",
                f"$sc.WorkingDirectory = {_ps_quote(str(root))}",
            ]
            if icon_loc:
                ps_lines.append(f"$sc.IconLocation = {_ps_quote(icon_loc)}")
            ps_lines.append("$sc.Save()")
            ps_script = "; ".join(ps_lines)
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            env = os.environ.copy()
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            res = subprocess.run(
                [
                    "powershell.exe",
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
                err = (res.stderr or res.stdout or f"exit={res.returncode}").strip()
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


def write_bridge_pairing_config(
    config_path: Path,
    port: int,
    token: str,
    ui_language: Optional[str] = None,
) -> None:
    """以 UTF-8 執行緒安全原子更新擴充功能使用的本機配對檔（含主程式目前語系）。"""
    import time as _time
    try:
        from i18n import get_language as _get_lang
        cur_lang = ui_language or _get_lang()
    except Exception:
        cur_lang = ui_language or "zh-TW"

    path = Path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {"port": int(port), "token": str(token), "ui_language": str(cur_lang)},
        ensure_ascii=False,
        indent=2,
    )
    with _PAIRING_CONFIG_LOCK:
        temp_path = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            temp_path.write_text(payload, encoding="utf-8")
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
        except OSError:
            try:
                if temp_path.exists():
                    temp_path.unlink()
            except OSError:
                pass
            raise


def _is_disallowed_ip(ip_obj: Any) -> bool:
    """檢查 IP 是否屬於迴圈、RFC 1918 內網、Link-Local、CGNAT、保留或未指定位址。"""
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return True
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NETWORK:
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


def _is_valid_bridge_url(raw_url: str) -> bool:
    """檢查橋接傳入之目標網址是否為合法公開 http/https 網址（阻擋控制字元注入、內網 IP 與 IPv6 映射迴圈 SSRF）。"""
    u = str(raw_url or "").strip()
    if not u or any(ord(ch) < 32 or ord(ch) == 127 for ch in u):
        return False
    try:
        parsed = urlsplit(u)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    if host in ("localhost", "localhost.localdomain") or host.endswith(".localhost") or host.endswith(".local"):
        return False
    ip_candidate = host.split("%", 1)[0]
    try:
        ip_obj = ipaddress.ip_address(ip_candidate)
    except ValueError:
        ip_obj = _try_parse_nonstandard_ipv4(ip_candidate)
    if ip_obj is not None:
        return not _is_disallowed_ip(ip_obj)
    return True


def _host_resolves_to_disallowed_ip(host: str) -> bool:
    """以 DNS 解析結果再次檢查：任一解析位址落於內網／迴圈／link-local／保留／CGNAT 即視為不允許。

    字面 IP 已由 _is_valid_bridge_url() 檢查，不重複解析；解析失敗時回傳 False（後續實際連線同樣會解析失敗而無法連出）。
    """
    h = str(host or "").strip().lower().rstrip(".")
    if not h:
        return True
    ip_candidate = h.split("%", 1)[0]
    try:
        ipaddress.ip_address(ip_candidate)
        return False
    except ValueError:
        pass
    if _try_parse_nonstandard_ipv4(ip_candidate) is not None:
        return False
    try:
        infos = socket.getaddrinfo(h, None, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return False
    for info in infos:
        try:
            sockaddr = info[4]
            addr = str(sockaddr[0]).split("%", 1)[0]
            ip_obj = ipaddress.ip_address(addr)
        except (ValueError, IndexError, TypeError):
            continue
        if _is_disallowed_ip(ip_obj):
            return True
    return False


def _is_valid_bridge_url_resolved(raw_url: str) -> bool:
    """_is_valid_bridge_url() 加上 DNS 解析後內網 IP 檢查（連線前與每次重導向前使用）。"""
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


def _extract_optional_http_headers(body: Mapping[str, Any]) -> tuple[str, str]:
    """萃取並驗證選填的防盜鏈 referer／page_url 與 user_agent（非法值安全忽略以維持向後相容）。"""
    raw_ref = str(body.get("referer") or body.get("page_url") or "").strip()
    referer = raw_ref if (raw_ref and _is_valid_bridge_url(raw_ref)) else ""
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


class _SafePublicRedirectHandler(urllib.request.HTTPRedirectHandler):
    """在 HTTP 重導向前再次驗證目的地為合法公開 URL，防止 SSRF 繞過。"""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        if not _is_valid_bridge_url_resolved(newurl):
            raise ValueError("Blocked non-public redirect target")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_public_url(req: Any, timeout: float = 10.0) -> Any:
    """對外連線前驗證目標為公開網址（含 DNS 解析後 IP），並以會逐次檢查重導向的安全 opener 開啟。"""
    target = str(getattr(req, "full_url", req) or "")
    if not _is_valid_bridge_url_resolved(target):
        raise urllib.error.URLError("Blocked non-public URL")
    opener = urllib.request.build_opener(_SafePublicRedirectHandler())
    return opener.open(req, timeout=timeout)


def preflight_video_download_url(
    url: str,
    *,
    referer: str = "",
    user_agent: str = "",
    timeout_sec: float = 3.0,
    probe_network: bool = True,
) -> tuple[bool, str]:
    """
    影片下載入列前媒體類型預檢（第二層防呆）：
    1. 攔截圖片／靜態資源副檔名黑名單與已知社群頭像特徵。
    2. 對無副檔名且非已知影音平台的直連網址，執行短逾時 HEAD（405 時改安全 GET bytes=0-0）探測 Content-Type。
       明確回傳 image/*、text/css、application/javascript、font/* 等非影音且非 HTML 類型時直接拒絕。
    """
    u = str(url or "").strip()
    if not _is_valid_bridge_url_resolved(u):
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

    if not probe_network:
        return True, ""
    if is_major_video_platform_url(u) or ext in _VIDEO_MEDIA_EXTS:
        return True, ""

    headers = {
        "User-Agent": user_agent or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    }
    if referer and _is_valid_bridge_url(referer):
        headers["Referer"] = referer
    opener = urllib.request.build_opener(_SafePublicRedirectHandler())
    eff_timeout = max(0.5, min(float(timeout_sec), 5.0))
    ct = ""
    try:
        req = urllib.request.Request(u, headers=headers, method="HEAD")
        with opener.open(req, timeout=eff_timeout) as resp:
            ct = str(resp.headers.get("Content-Type") or "")
    except urllib.error.HTTPError as exc:
        if exc.code == 405:
            try:
                get_headers = dict(headers)
                get_headers["Range"] = "bytes=0-0"
                req_get = urllib.request.Request(u, headers=get_headers, method="GET")
                with opener.open(req_get, timeout=eff_timeout) as resp:
                    ct = str(resp.headers.get("Content-Type") or "")
            except Exception:
                ct = ""
        else:
            ct = str(exc.headers.get("Content-Type") or "") if exc.headers else ""
    except Exception:
        ct = ""

    if _is_blocked_non_video_content_type(ct):
        mime_short = ct.split(";", 1)[0].strip().lower()
        return False, _bt("target_is_image", detail=mime_short)
    return True, ""


def _seek_video_key(raw_url: str) -> str:
    """以平台影片識別碼建立穩定鍵，略過追蹤參數。"""
    try:
        parsed = urlsplit(str(raw_url or ""))
        host = (parsed.hostname or "").lower()
        path = parsed.path.strip("/")
        query = parse_qs(parsed.query)
        if "youtube.com" in host:
            video_id = (query.get("v") or [""])[0]
            if not video_id and path:
                parts = path.split("/")
                if len(parts) > 1 and parts[0] in ("shorts", "live", "embed"):
                    video_id = parts[1]
            return "youtube:" + video_id if video_id else ""
        if "youtu.be" in host:
            return "youtube:" + (path.split("/")[0] if path else "")
        if "twitch.tv" in host:
            match = re.search(r"(?:^|/)videos/(\d+)", path)
            if match:
                return "twitch:" + match.group(1)
            match = re.search(r"(?:^|/)clip/([^/]+)", path)
            return "twitch-clip:" + match.group(1) if match else ""
        if host.startswith("live.bilibili.com"):
            return "bilibili-live:" + (path.split("/")[0] if path else "")
        if "bilibili.com" in host:
            match = re.search(r"(BV[0-9A-Za-z]+|av\d+)", path, re.I)
            return "bilibili:" + match.group(1) if match else ""
        if host in ("x.com", "www.x.com", "twitter.com", "www.twitter.com"):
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
    """解析橋接請求中的時間值（支援純秒數數字／字串、MM:SS、HH:MM:SS，相容全形冒號）。"""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(_bt("time_invalid"))
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)):
            raise ValueError(_bt("time_not_finite"))
        return float(value)
    raw = str(value).strip().replace("：", ":")
    if not raw:
        return None
    if ":" in raw:
        parts = raw.split(":")
        if len(parts) not in (2, 3):
            raise ValueError(_bt("time_fmt_hint"))
        try:
            nums = [float(p.strip()) for p in parts]
        except ValueError as exc:
            raise ValueError(_bt("time_bad_chars")) from exc
        if any((not math.isfinite(n)) or n < 0 for n in nums):
            raise ValueError(_bt("time_neg_or_invalid"))
        if len(nums) == 2:
            if nums[1] >= 60:
                raise ValueError(_bt("sec_lt_60"))
            return nums[0] * 60.0 + nums[1]
        if nums[1] >= 60 or nums[2] >= 60:
            raise ValueError(_bt("min_sec_lt_60"))
        return nums[0] * 3600.0 + nums[1] * 60.0 + nums[2]
    try:
        sec = float(raw)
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
    (re.compile(r'([A-Za-z]:\\Users\\)[^\\/\s"\']+'), r"\1<user>"),
    (re.compile(r'(/home/|/Users/)[^/\s"\']+'), r"\1<user>"),
)


def _sanitize_bridge_log_text(text: str, token: str = "") -> str:
    """遮罩本機橋接錯誤日誌中的 Token、金鑰與本機使用者路徑。"""
    masked = str(text or "")
    if token:
        masked = masked.replace(token, "[REDACTED_TOKEN]")
    for pattern, repl in _SENSITIVE_LOG_PATTERNS:
        masked = pattern.sub(repl, masked)
    return masked


def _log_bridge_exception(endpoint: str, exc: BaseException, token: str = "") -> None:
    """於伺服器端記錄去敏感化後的例外摘要（無主控台環境安全忽略）。"""
    try:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        detail = _sanitize_bridge_log_text(str(exc), token=token)
        msg = f"[{ts}] [local_bridge] {endpoint} raised {type(exc).__name__}: {detail}\n"
        if sys.stderr is not None:
            sys.stderr.write(msg)
    except Exception:
        pass


class _LoopbackThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True
    block_on_close = False

    def server_bind(self) -> None:
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()


class LocalBridgeServer:
    """以背景執行緒提供只綁定 127.0.0.1 的小型 JSON API。"""

    def __init__(
        self,
        port: int,
        token: str,
        get_status: Callable[[], Mapping[str, Any]],
        on_send_url: Callable[[dict[str, Any]], Any],
        on_add_marker: Callable[[dict[str, Any]], None],
        on_focus: Optional[Callable[[], None]] = None,
        on_open_settings: Optional[Callable[[], None]] = None,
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
    ) -> None:
        self.port = int(port)
        self.token = str(token)
        self.get_status = get_status
        self.get_detailed_status = get_detailed_status or get_status
        self.on_send_url = on_send_url
        self.on_add_marker = on_add_marker
        self.on_focus = on_focus or (lambda: None)
        self.on_open_settings = on_open_settings or self.on_focus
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
        self._server: Optional[_LoopbackThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self.last_error = ""
        self._shutdown_event = threading.Event()
        self._seek_lock = threading.Lock()
        self._seek_event = threading.Event()
        self._seek_commands: Any = deque()
        self._seek_acks: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
        self._seek_seq = 0

    @property
    def running(self) -> bool:
        return self._server is not None and self._thread is not None and self._thread.is_alive()

    def start(self) -> bool:
        with self._lock:
            if self.running:
                return True
            if not 1024 <= self.port <= 65535:
                self.last_error = _bt("port_range")
                return False
            server: Optional[_LoopbackThreadingHTTPServer] = None
            try:
                self._shutdown_event.clear()
                server = _LoopbackThreadingHTTPServer(("127.0.0.1", self.port), self._make_handler())
                server.timeout = 0.5
                thread = threading.Thread(
                    target=server.serve_forever,
                    kwargs={"poll_interval": 0.25},
                    name="VTuberClipperLocalBridge",
                    daemon=True,
                )
                thread.start()
            except OSError as exc:
                self.last_error = str(exc)
                try:
                    if server is not None:
                        server.server_close()
                except Exception:
                    pass
                return False
            self._server = server
            self._thread = thread
            self.last_error = ""
            return True

    def stop(self) -> None:
        self._shutdown_event.set()
        self._seek_event.set()
        with self._seek_lock:
            for ack_event, _result in self._seek_acks.values():
                ack_event.set()
        with self._lock:
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def request_seek(self, payload: Mapping[str, Any], timeout: float = 0.65) -> dict[str, Any]:
        """排入單頁跳轉並短暫等待插件 ACK；停止時 Event 立即解除等待。"""
        if self._shutdown_event.is_set():
            return {"tab_found": False, "shutdown": True}
        with self._seek_lock:
            self._seek_seq += 1
            seq = str(self._seek_seq)
            ack_event = threading.Event()
            ack_result: dict[str, Any] = {}
            self._seek_acks[seq] = (ack_event, ack_result)
            command = dict(payload)
            command["seq"] = seq
            self._seek_commands.append(command)
            self._seek_event.set()
        result_copy: Optional[dict[str, Any]] = None
        try:
            ack_event.wait(max(0.0, min(float(timeout), 0.8)))
        finally:
            with self._seek_lock:
                if ack_result:
                    result_copy = dict(ack_result)
                self._seek_acks.pop(seq, None)
                try:
                    self._seek_commands.remove(command)
                except ValueError:
                    pass
                if not self._seek_commands:
                    self._seek_event.clear()
        if self._shutdown_event.is_set():
            return {"tab_found": False, "shutdown": True}
        return result_copy if result_copy else {"tab_found": False, "timeout": True}

    def poll_seek(self, timeout: float = 0.5, video_id: str = "") -> Optional[dict[str, Any]]:
        deadline = time.monotonic() + max(0.0, min(float(timeout), 0.6))
        while not self._shutdown_event.is_set():
            with self._seek_lock:
                if self._seek_commands:
                    requested = str(video_id or "")
                    for idx, queued in enumerate(self._seek_commands):
                        target_key = _seek_video_key(str(queued.get("url") or ""))
                        if requested and target_key == requested:
                            command = queued
                            del self._seek_commands[idx]
                            if not self._seek_commands:
                                self._seek_event.clear()
                            return command
                    self._seek_event.clear()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self._seek_event.wait(min(remaining, 0.05))
        return None

    def acknowledge_seek(self, seq: str, result: Mapping[str, Any]) -> bool:
        with self._seek_lock:
            entry = self._seek_acks.get(str(seq))
            if not entry:
                return False
            event, stored = entry
            stored.update(dict(result))
            event.set()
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
                # 透過攻擊者網域把瀏覽器請求導向本機橋接服務。
                if not super().parse_request():
                    return False
                raw_host = str(self.headers.get("Host") or "").strip()
                try:
                    parsed_host = urlsplit("//" + raw_host)
                    host_name = (parsed_host.hostname or "").lower()
                    host_port = parsed_host.port
                except ValueError:
                    host_name = ""
                    host_port = -1
                allowed_host = host_name in ("127.0.0.1", "localhost")
                allowed_port = host_port in (None, int(bridge.port))
                if not raw_host or not allowed_host or not allowed_port:
                    self.send_error(403, "Forbidden: invalid Host header")
                    return False
                return True

            def _cors_headers(self) -> None:
                origin = self.headers.get("Origin", "")
                if origin.startswith("chrome-extension://") or origin.startswith("moz-extension://"):
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header("Vary", "Origin")
                    self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                    self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Clipper-Token")
                    if self.headers.get("Access-Control-Request-Private-Network", "").lower() == "true":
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
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except (TypeError, ValueError):
                    self._send_json(400, {"ok": False, "error": _bt("invalid_length")})
                    return None
                if length <= 0 or length > MAX_REQUEST_BYTES:
                    self._send_json(413, {"ok": False, "error": _bt("empty_or_too_large")})
                    return None
                try:
                    raw = self.rfile.read(length)
                    value = json.loads(raw.decode("utf-8"))
                except (socket.timeout, TimeoutError, OSError) as exc:
                    self.close_connection = True
                    _log_bridge_exception(self.path, exc, bridge.token)
                    return None
                except (UnicodeDecodeError, json.JSONDecodeError):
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
                origin = self.headers.get("Origin", "")
                if not (origin.startswith("chrome-extension://") or origin.startswith("moz-extension://")):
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
                    try:
                        queued_count = max(0, int(detail.get("queued_count") or 0))
                    except (TypeError, ValueError):
                        queued_count = 0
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
                    self._send_json(
                        200,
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
                            "ui_language": cur_ui_lang,
                        },
                    )
                    return

                if path == "/api/highlights":
                    if not self._authorized():
                        return
                    if bridge.get_highlights is None:
                        self._send_json(200, {"ok": True, "url": "", "title": "", "count": 0, "highlights": []})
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
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "url": str(snap.get("url") or ""),
                            "title": str(snap.get("title") or ""),
                            "count": len(items),
                            "highlights": items,
                        },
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
                    try:
                        res = dict(bridge.on_list_channels({"query": query_str}))
                    except ValueError as exc:
                        safe_msg = _sanitize_bridge_log_text(str(exc), token=bridge.token).strip()
                        self._send_json(400, {"ok": False, "error": safe_msg or _bt("channels_read_failed")})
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
                        {
                            "ok": True,
                            "count": len(raw_channels),
                            "channels": raw_channels[:200],
                        },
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
                    raw_limit = (qs.get("limit") or ["50"])[0]
                    try:
                        limit_val = int(raw_limit)
                    except (TypeError, ValueError):
                        limit_val = 50
                    limit_val = max(1, min(limit_val, 200))
                    try:
                        res = dict(bridge.on_list_library({"query": query_str, "limit": limit_val}))
                    except ValueError as exc:
                        safe_msg = _sanitize_bridge_log_text(str(exc), token=bridge.token).strip()
                        self._send_json(400, {"ok": False, "error": safe_msg or _bt("library_read_failed")})
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("library_read_failed")})
                        return
                    raw_items = res.get("items")
                    if not isinstance(raw_items, list):
                        raw_items = []
                    sliced_items = raw_items[:limit_val]
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "count": len(sliced_items),
                            "total": int(res.get("total", len(raw_items)) or len(sliced_items)),
                            "items": sliced_items,
                        },
                    )
                    return

                if path == "/api/env_status":
                    if not self._authorized():
                        return
                    if bridge.on_check_env is None:
                        self._send_json(501, {"ok": False, "error": _bt("env_not_enabled")})
                        return
                    try:
                        res = dict(bridge.on_check_env())
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("env_check_failed")})
                        return
                    res["ok"] = bool(res.get("ok", True))
                    self._send_json(200 if res["ok"] else 500, res)
                    return

                if path == "/api/search_transcripts":
                    if not self._authorized():
                        return
                    if bridge.on_search_transcripts is None:
                        self._send_json(501, {"ok": False, "error": _bt("transcript_not_enabled")})
                        return
                    qs = parse_qs(urlsplit(self.path).query)
                    query_str = str((qs.get("query") or [""])[0] or "").strip()
                    if not query_str:
                        self._send_json(400, {"ok": False, "error": _bt("query_required")})
                        return
                    stream_key_str = str((qs.get("stream_key") or [""])[0] or "").strip()
                    if stream_key_str and (
                        "\\" in stream_key_str
                        or "/" in stream_key_str
                        or ".." in stream_key_str
                        or any(ord(c) < 32 or ord(c) == 127 for c in stream_key_str)
                        or re.match(r"^[A-Za-z]:$", stream_key_str)
                    ):
                        self._send_json(400, {"ok": False, "error": _bt("invalid_stream_key")})
                        return
                    source_str = str((qs.get("source") or ["all"])[0] or "all").strip().lower()
                    if source_str not in ("all", "subtitle", "chat"):
                        self._send_json(400, {"ok": False, "error": _bt("invalid_transcript_source")})
                        return
                    raw_limit = (qs.get("limit") or ["20"])[0]
                    try:
                        limit_val = int(raw_limit)
                    except (TypeError, ValueError):
                        limit_val = 20
                    limit_val = max(1, min(limit_val, 100))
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
                        safe_msg = _sanitize_bridge_log_text(str(exc), token=bridge.token).strip()
                        self._send_json(400, {"ok": False, "error": safe_msg or _bt("transcript_search_failed")})
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("transcript_search_failed")})
                        return
                    raw_items = res.get("items")
                    if not isinstance(raw_items, list):
                        raw_items = []
                    sliced = raw_items[:limit_val]
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "query": str(res.get("query") or query_str),
                            "count": len(sliced),
                            "total": int(res.get("total", len(raw_items)) or len(sliced)),
                            "items": sliced,
                        },
                    )
                    return

                if path == "/api/transcript":
                    if not self._authorized():
                        return
                    if bridge.on_get_transcript is None:
                        self._send_json(501, {"ok": False, "error": _bt("transcript_not_enabled")})
                        return
                    qs = parse_qs(urlsplit(self.path).query)
                    stream_key_str = str((qs.get("stream_key") or [""])[0] or "").strip()
                    if (
                        not stream_key_str
                        or len(stream_key_str) > 200
                        or "\\" in stream_key_str
                        or "/" in stream_key_str
                        or ".." in stream_key_str
                        or any(ord(c) < 32 or ord(c) == 127 for c in stream_key_str)
                        or re.match(r"^[A-Za-z]:$", stream_key_str)
                    ):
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
                    except ValueError as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    raw_offset = (qs.get("offset") or ["0"])[0]
                    try:
                        offset_val = max(0, int(raw_offset))
                    except (TypeError, ValueError):
                        offset_val = 0
                    raw_limit = (qs.get("limit") or ["80"])[0]
                    try:
                        limit_val = int(raw_limit)
                    except (TypeError, ValueError):
                        limit_val = 80
                    limit_val = max(1, min(limit_val, 200))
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
                        safe_msg = _sanitize_bridge_log_text(str(exc), token=bridge.token).strip()
                        self._send_json(400, {"ok": False, "error": safe_msg or _bt("transcript_read_failed")})
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("transcript_read_failed")})
                        return
                    if res.get("not_found") or res.get("http_status") == 404:
                        self._send_json(404, {"ok": False, "error": str(res.get("error") or _bt("stream_not_found"))})
                        return
                    if res.get("ok") is False:
                        self._send_json(400, {"ok": False, "error": str(res.get("error") or _bt("transcript_read_failed"))})
                        return
                    raw_segs = res.get("segments")
                    if not isinstance(raw_segs, list):
                        raw_segs = []
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "stream_key": str(res.get("stream_key") or stream_key_str),
                            "total_segments": int(res.get("total_segments", len(raw_segs)) or 0),
                            "returned_count": int(res.get("returned_count", len(raw_segs)) or 0),
                            "has_more": bool(res.get("has_more", False)),
                            "segments": raw_segs[:limit_val],
                        },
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
                        res = dict(bridge.on_list_glossary({"category": cat_str}))
                    except ValueError as exc:
                        safe_msg = _sanitize_bridge_log_text(str(exc), token=bridge.token).strip()
                        self._send_json(400, {"ok": False, "error": safe_msg or _bt("glossary_read_failed")})
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("glossary_read_failed")})
                        return
                    res["ok"] = bool(res.get("ok", True))
                    self._send_json(200 if res["ok"] else 400, res)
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
                        res = dict(bridge.on_get_streamer_memory({"streamer": streamer_str}))
                    except ValueError as exc:
                        safe_msg = _sanitize_bridge_log_text(str(exc), token=bridge.token).strip()
                        self._send_json(400, {"ok": False, "error": safe_msg or _bt("memory_read_failed")})
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("memory_read_failed")})
                        return
                    explicit_http = res.pop("http_status", None)
                    if isinstance(explicit_http, int) and 200 <= explicit_http <= 599:
                        http_code = explicit_http
                    elif res.get("not_found"):
                        http_code = 404
                    else:
                        http_code = 200 if res.get("ok", True) else 400
                    res["ok"] = bool(res.get("ok", http_code < 400))
                    self._send_json(http_code, res)
                    return

                if path == "/api/relay/status":
                    if not self._authorized():
                        return
                    if bridge.on_get_relay_status is None:
                        self._send_json(501, {"ok": False, "error": _bt("relay_not_enabled")})
                        return
                    qs = parse_qs(urlsplit(self.path).query)
                    jid_str = _sanitize_bridge_header_str((qs.get("job_id") or [""])[0], max_len=64)
                    if jid_str and ("\\" in jid_str or "/" in jid_str or ".." in jid_str):
                        self._send_json(400, {"ok": False, "error": _bt("relay_job_id_required")})
                        return
                    try:
                        res = dict(bridge.on_get_relay_status({"job_id": jid_str}))
                    except ValueError as exc:
                        safe_msg = _sanitize_bridge_log_text(str(exc), token=bridge.token).strip()
                        self._send_json(400, {"ok": False, "error": safe_msg or _bt("relay_status_failed")})
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("relay_status_failed")})
                        return
                    explicit_http = res.pop("http_status", None)
                    if isinstance(explicit_http, int) and 200 <= explicit_http <= 599:
                        http_code = explicit_http
                    elif res.get("not_found"):
                        http_code = 404
                    else:
                        http_code = 200 if res.get("ok", True) else 400
                    res["ok"] = bool(res.get("ok", http_code < 400))
                    if http_code == 404 and not res.get("error"):
                        res["error"] = _bt("relay_job_not_found")
                    self._send_json(http_code, res)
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
                ):
                    self._send_json(404, {"ok": False, "error": _bt("not_found")})
                    return
                if not self._authorized():
                    return
                body = self._read_json()
                if body is None:
                    return
                if path == "/api/env_install":
                    if bridge.on_install_env_component is None:
                        self._send_json(501, {"ok": False, "error": _bt("env_not_enabled")})
                        return
                    raw_comp = body.get("component")
                    if not isinstance(raw_comp, str) or not raw_comp.strip():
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
                        res = dict(bridge.on_install_env_component({"component": raw_comp.strip()}))
                    except ValueError as exc:
                        safe_msg = _sanitize_bridge_log_text(str(exc), token=bridge.token).strip()
                        self._send_json(
                            400,
                            {
                                "ok": False,
                                "component": "",
                                "status": "invalid_component",
                                "message": safe_msg or _bt("env_component_invalid"),
                                "error": safe_msg or _bt("env_component_invalid"),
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
                    explicit_http = res.pop("http_status", None)
                    status_tag = str(res.get("status") or "")
                    ok_flag = bool(res.get("ok", False))
                    if isinstance(explicit_http, int) and 200 <= explicit_http <= 599:
                        http_code = explicit_http
                    elif status_tag == "invalid_component":
                        http_code = 400
                    elif status_tag == "local_only_blocked":
                        http_code = 403
                    elif status_tag == "busy":
                        http_code = 409
                    elif status_tag == "running":
                        http_code = 202
                    else:
                        http_code = 200 if ok_flag else 500
                    if not ok_flag and not res.get("error"):
                        res["error"] = str(res.get("message") or _bt("env_install_failed"))
                    self._send_json(http_code, res)
                    return
                if path == "/api/load_vod":
                    if bridge.on_load_vod is None:
                        self._send_json(501, {"ok": False, "error": _bt("pipeline_not_enabled")})
                        return
                    raw_sk = body.get("stream_key")
                    sk_str = str(raw_sk).strip() if isinstance(raw_sk, str) else ""
                    if (
                        not sk_str
                        or len(sk_str) > 200
                        or "\\" in sk_str
                        or "/" in sk_str
                        or ".." in sk_str
                        or any(ord(c) < 32 or ord(c) == 127 for c in sk_str)
                        or re.match(r"^[A-Za-z]:$", sk_str)
                    ):
                        self._send_json(400, {"ok": False, "error": _bt("invalid_stream_key")})
                        return
                    try:
                        res = dict(bridge.on_load_vod({"stream_key": sk_str}))
                    except ValueError as exc:
                        safe_msg = _sanitize_bridge_log_text(str(exc), token=bridge.token).strip()
                        self._send_json(400, {"ok": False, "error": safe_msg or _bt("load_vod_failed")})
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("load_vod_failed")})
                        return
                    explicit_http = res.pop("http_status", None)
                    if isinstance(explicit_http, int) and 200 <= explicit_http <= 599:
                        http_code = explicit_http
                    elif res.get("not_found"):
                        http_code = 404
                    elif res.get("busy"):
                        http_code = 409
                    else:
                        http_code = 200 if res.get("ok", True) else 400
                    res["ok"] = bool(res.get("ok", http_code < 400))
                    self._send_json(http_code, res)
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
                            clean_payload["selected"] = True if body.get("selected") is None else bool(body.get("selected"))
                        else:
                            if "title" in body and body["title"] is not None:
                                raw_t = _sanitize_bridge_header_str(body.get("title"), max_len=200)
                                if not raw_t:
                                    self._send_json(400, {"ok": False, "error": _bt("highlight_title_required")})
                                    return
                                clean_payload["title"] = raw_t
                            if "reason" in body and body["reason"] is not None:
                                clean_payload["reason"] = _sanitize_bridge_header_str(body.get("reason"), max_len=500)
                            if "selected" in body and body["selected"] is not None:
                                clean_payload["selected"] = bool(body["selected"])
                    try:
                        res = dict(bridge.on_edit_highlights(clean_payload))
                    except ValueError as exc:
                        safe_msg = _sanitize_bridge_log_text(str(exc), token=bridge.token).strip()
                        self._send_json(400, {"ok": False, "error": safe_msg or _bt("highlights_edit_failed")})
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("highlights_edit_failed")})
                        return
                    explicit_http = res.pop("http_status", None)
                    if isinstance(explicit_http, int) and 200 <= explicit_http <= 599:
                        http_code = explicit_http
                    elif res.get("not_found"):
                        http_code = 404
                    else:
                        http_code = 200 if res.get("ok", True) else 400
                    res["ok"] = bool(res.get("ok", http_code < 400))
                    self._send_json(http_code, res)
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
                        res = dict(bridge.on_run_analysis({"mode": mode_str}))
                    except ValueError as exc:
                        safe_msg = _sanitize_bridge_log_text(str(exc), token=bridge.token).strip()
                        self._send_json(400, {"ok": False, "error": safe_msg or _bt("run_analysis_failed")})
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("run_analysis_failed")})
                        return
                    explicit_http = res.pop("http_status", None)
                    if isinstance(explicit_http, int) and 200 <= explicit_http <= 599:
                        http_code = explicit_http
                    elif res.get("busy"):
                        http_code = 409
                    else:
                        http_code = 202 if res.get("ok", True) else 400
                    res["ok"] = bool(res.get("ok", http_code < 400))
                    self._send_json(http_code, res)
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
                        res = dict(bridge.on_export_clips({"format": fmt_str}))
                    except ValueError as exc:
                        safe_msg = _sanitize_bridge_log_text(str(exc), token=bridge.token).strip()
                        self._send_json(400, {"ok": False, "error": safe_msg or _bt("export_clips_failed")})
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("export_clips_failed")})
                        return
                    explicit_http = res.pop("http_status", None)
                    if isinstance(explicit_http, int) and 200 <= explicit_http <= 599:
                        http_code = explicit_http
                    elif res.get("busy"):
                        http_code = 409
                    elif res.get("ok", True):
                        http_code = 202 if res.get("queued") else 200
                    else:
                        http_code = 400
                    res["ok"] = bool(res.get("ok", http_code < 400))
                    self._send_json(http_code, res)
                    return
                if path == "/api/separate_vocals":
                    if bridge.on_separate_vocals is None:
                        self._send_json(501, {"ok": False, "error": _bt("vsep_not_enabled")})
                        return
                    for forbidden_k in ("output_path", "output_dir", "input_path", "file_path", "path", "dir"):
                        if forbidden_k in body and body[forbidden_k] is not None:
                            self._send_json(400, {"ok": False, "error": _bt("custom_output_path_forbidden")})
                            return
                    raw_sk = body.get("stream_key")
                    sk_str = str(raw_sk).strip() if isinstance(raw_sk, str) else ""
                    if (
                        not sk_str
                        or len(sk_str) > 200
                        or "\\" in sk_str
                        or "/" in sk_str
                        or ".." in sk_str
                        or any(ord(c) < 32 or ord(c) == 127 for c in sk_str)
                        or re.match(r"^[A-Za-z]:$", sk_str)
                    ):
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
                        res = dict(bridge.on_separate_vocals(clean_vsep))
                    except ValueError as exc:
                        safe_msg = _sanitize_bridge_log_text(str(exc), token=bridge.token).strip()
                        self._send_json(400, {"ok": False, "error": safe_msg or _bt("vsep_failed")})
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("vsep_failed")})
                        return
                    explicit_http = res.pop("http_status", None)
                    if isinstance(explicit_http, int) and 200 <= explicit_http <= 599:
                        http_code = explicit_http
                    elif res.get("not_found"):
                        http_code = 404
                    elif res.get("busy"):
                        http_code = 409
                    elif res.get("local_only_blocked"):
                        http_code = 403
                    else:
                        http_code = 202 if res.get("ok", True) else 400
                    res["ok"] = bool(res.get("ok", http_code < 400))
                    self._send_json(http_code, res)
                    return
                if path == "/api/transcribe":
                    if bridge.on_transcribe is None:
                        self._send_json(501, {"ok": False, "error": _bt("transcribe_not_enabled")})
                        return
                    for forbidden_k in ("output_path", "output_dir", "input_path", "file_path", "path", "dir"):
                        if forbidden_k in body and body[forbidden_k] is not None:
                            self._send_json(400, {"ok": False, "error": _bt("custom_output_path_forbidden")})
                            return
                    raw_sk = body.get("stream_key")
                    sk_str = str(raw_sk).strip() if isinstance(raw_sk, str) else ""
                    if (
                        not sk_str
                        or len(sk_str) > 200
                        or "\\" in sk_str
                        or "/" in sk_str
                        or ".." in sk_str
                        or any(ord(c) < 32 or ord(c) == 127 for c in sk_str)
                        or re.match(r"^[A-Za-z]:$", sk_str)
                    ):
                        self._send_json(400, {"ok": False, "error": _bt("invalid_stream_key")})
                        return
                    clean_tr: dict[str, Any] = {"stream_key": sk_str}
                    if body.get("glossary_category") is not None and str(body.get("glossary_category")).strip() != "":
                        gc = _sanitize_bridge_header_str(body.get("glossary_category"), max_len=120)
                        if gc:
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
                        res = dict(bridge.on_transcribe(clean_tr))
                    except ValueError as exc:
                        safe_msg = _sanitize_bridge_log_text(str(exc), token=bridge.token).strip()
                        self._send_json(400, {"ok": False, "error": safe_msg or _bt("transcribe_failed")})
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("transcribe_failed")})
                        return
                    explicit_http = res.pop("http_status", None)
                    if isinstance(explicit_http, int) and 200 <= explicit_http <= 599:
                        http_code = explicit_http
                    elif res.get("not_found"):
                        http_code = 404
                    elif res.get("busy"):
                        http_code = 409
                    elif res.get("local_only_blocked"):
                        http_code = 403
                    else:
                        http_code = 202 if res.get("ok", True) else 400
                    res["ok"] = bool(res.get("ok", http_code < 400))
                    self._send_json(http_code, res)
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
                    cat = _sanitize_bridge_header_str(body.get("category"), max_len=120)
                    if not cat or "\\" in cat or ".." in cat or re.match(r"^[A-Za-z]:", cat):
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
                        res = dict(
                            bridge.on_edit_glossary(
                                {"action": g_act, "category": cat, "entries": clean_entries}
                            )
                        )
                    except ValueError as exc:
                        safe_msg = _sanitize_bridge_log_text(str(exc), token=bridge.token).strip()
                        self._send_json(400, {"ok": False, "error": safe_msg or _bt("glossary_edit_failed")})
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("glossary_edit_failed")})
                        return
                    explicit_http = res.pop("http_status", None)
                    if isinstance(explicit_http, int) and 200 <= explicit_http <= 599:
                        http_code = explicit_http
                    elif res.get("not_found"):
                        http_code = 404
                    elif res.get("conflict"):
                        http_code = 409
                    else:
                        http_code = 200 if res.get("ok", True) else 400
                    res["ok"] = bool(res.get("ok", http_code < 400))
                    self._send_json(http_code, res)
                    return
                if path == "/api/streamer_memory/update":
                    if bridge.on_update_streamer_memory is None:
                        self._send_json(501, {"ok": False, "error": _bt("memory_not_enabled")})
                        return
                    m_act = str(body.get("action") or "").strip().lower()
                    if m_act not in ("append_notes", "add_terms"):
                        self._send_json(400, {"ok": False, "error": _bt("invalid_memory_action")})
                        return
                    streamer_name = _sanitize_bridge_header_str(body.get("streamer"), max_len=100)
                    if not streamer_name or "\\" in streamer_name or "/" in streamer_name or ".." in streamer_name:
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
                        res = dict(bridge.on_update_streamer_memory(clean_mem))
                    except ValueError as exc:
                        safe_msg = _sanitize_bridge_log_text(str(exc), token=bridge.token).strip()
                        self._send_json(400, {"ok": False, "error": safe_msg or _bt("memory_update_failed")})
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("memory_update_failed")})
                        return
                    explicit_http = res.pop("http_status", None)
                    if isinstance(explicit_http, int) and 200 <= explicit_http <= 599:
                        http_code = explicit_http
                    else:
                        http_code = 200 if res.get("ok", True) else 400
                    res["ok"] = bool(res.get("ok", http_code < 400))
                    self._send_json(http_code, res)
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
                    p_title = _sanitize_bridge_header_str(body.get("title"), max_len=120)
                    if not p_title or ".." in p_title:
                        self._send_json(400, {"ok": False, "error": _bt("project_title_required")})
                        return
                    raw_members = body.get("members")
                    if not isinstance(raw_members, list) or not raw_members or len(raw_members) > 50:
                        self._send_json(400, {"ok": False, "error": _bt("project_members_required")})
                        return
                    clean_members: list[dict[str, Any]] = []
                    for mem in raw_members:
                        if not isinstance(mem, dict):
                            self._send_json(400, {"ok": False, "error": _bt("project_member_invalid")})
                            return
                        m_name = _sanitize_bridge_header_str(mem.get("name"), max_len=100)
                        m_url = str(mem.get("url") or "").strip()
                        if not m_name or not m_url or len(m_url) > 2048 or not _is_valid_bridge_url_resolved(m_url):
                            self._send_json(400, {"ok": False, "error": _bt("project_member_invalid")})
                            return
                        m_row: dict[str, Any] = {"name": m_name, "url": m_url}
                        if mem.get("start_utc") is not None and str(mem.get("start_utc")).strip() != "":
                            m_row["start_utc"] = _sanitize_bridge_header_str(mem.get("start_utc"), max_len=64)
                        if mem.get("role") is not None and str(mem.get("role")).strip() != "":
                            m_row["role"] = _sanitize_bridge_header_str(mem.get("role"), max_len=40)
                        if mem.get("order") is not None:
                            raw_ord = mem.get("order")
                            if isinstance(raw_ord, bool) or not isinstance(raw_ord, int) or raw_ord < 1:
                                self._send_json(400, {"ok": False, "error": _bt("project_member_invalid")})
                                return
                            m_row["order"] = raw_ord
                        clean_members.append(m_row)
                    try:
                        res = dict(
                            bridge.on_create_relay_or_collab(
                                {"mode": p_mode, "title": p_title, "members": clean_members}
                            )
                        )
                    except ValueError as exc:
                        safe_msg = _sanitize_bridge_log_text(str(exc), token=bridge.token).strip()
                        self._send_json(400, {"ok": False, "error": safe_msg or _bt("relay_collab_failed")})
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("relay_collab_failed")})
                        return
                    explicit_http = res.pop("http_status", None)
                    if isinstance(explicit_http, int) and 200 <= explicit_http <= 599:
                        http_code = explicit_http
                    else:
                        http_code = 201 if res.get("ok", True) else 400
                    res["ok"] = bool(res.get("ok", http_code < 400))
                    self._send_json(http_code, res)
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
                        sk = item.strip()
                        if (
                            not sk
                            or len(sk) > 200
                            or "\\" in sk
                            or "/" in sk
                            or ".." in sk
                            or any(ord(c) < 32 or ord(c) == 127 for c in sk)
                            or re.match(r"^[A-Za-z]:$", sk)
                        ):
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
                    clean_relay_req: dict[str, Any] = {
                        "stream_keys": clean_keys,
                        "glossary_category": _sanitize_bridge_header_str(body.get("glossary_category"), max_len=120),
                        "diarize_enabled": bool(body.get("diarize_enabled", False)),
                        "search_query": _sanitize_bridge_header_str(body.get("search_query"), max_len=200),
                        "on_error": on_err_val,
                    }
                    try:
                        res = dict(bridge.on_start_relay(clean_relay_req))
                    except ValueError as exc:
                        safe_msg = _sanitize_bridge_log_text(str(exc), token=bridge.token).strip()
                        self._send_json(400, {"ok": False, "error": safe_msg or _bt("relay_start_failed")})
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("relay_start_failed")})
                        return
                    explicit_http = res.pop("http_status", None)
                    if isinstance(explicit_http, int) and 200 <= explicit_http <= 599:
                        http_code = explicit_http
                    elif res.get("conflict"):
                        http_code = 409
                    else:
                        http_code = 202 if res.get("ok", True) else 400
                    res["ok"] = bool(res.get("ok", http_code < 400))
                    self._send_json(http_code, res)
                    return
                if path == "/api/relay/cancel":
                    if bridge.on_cancel_relay is None:
                        self._send_json(501, {"ok": False, "error": _bt("relay_not_enabled")})
                        return
                    jid = _sanitize_bridge_header_str(body.get("job_id"), max_len=64)
                    if not jid or "\\" in jid or "/" in jid or ".." in jid:
                        self._send_json(400, {"ok": False, "error": _bt("relay_job_id_required")})
                        return
                    try:
                        res = dict(bridge.on_cancel_relay({"job_id": jid}))
                    except ValueError as exc:
                        safe_msg = _sanitize_bridge_log_text(str(exc), token=bridge.token).strip()
                        self._send_json(400, {"ok": False, "error": safe_msg or _bt("relay_cancel_failed")})
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("relay_cancel_failed")})
                        return
                    explicit_http = res.pop("http_status", None)
                    if isinstance(explicit_http, int) and 200 <= explicit_http <= 599:
                        http_code = explicit_http
                    elif res.get("not_found"):
                        http_code = 404
                    else:
                        http_code = 200 if res.get("ok", True) else 400
                    res["ok"] = bool(res.get("ok", http_code < 400))
                    if http_code == 404 and not res.get("error"):
                        res["error"] = _bt("relay_job_not_found")
                    self._send_json(http_code, res)
                    return
                if path == "/api/channels":
                    if bridge.on_save_channel is None:
                        self._send_json(501, {"ok": False, "error": _bt("channels_not_enabled")})
                        return
                    raw_url = str(body.get("channel_url") or "").strip()
                    if not raw_url or len(raw_url) > 300 or not _is_valid_bridge_url_resolved(raw_url):
                        self._send_json(400, {"ok": False, "error": _bt("invalid_public_url")})
                        return
                    try:
                        res = dict(bridge.on_save_channel(body))
                    except ValueError as exc:
                        safe_msg = _sanitize_bridge_log_text(str(exc), token=bridge.token).strip()
                        self._send_json(400, {"ok": False, "error": safe_msg or _bt("channel_save_failed")})
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("channel_save_failed")})
                        return
                    res["ok"] = bool(res.get("ok", True))
                    self._send_json(200 if res["ok"] else 400, res)
                    return
                if path == "/api/probe_channel":
                    if bridge.on_probe_channel is None:
                        self._send_json(501, {"ok": False, "error": _bt("channels_not_enabled")})
                        return
                    raw_target = str(body.get("target") or "").strip()
                    if not raw_target:
                        self._send_json(400, {"ok": False, "error": _bt("target_required")})
                        return
                    if (
                        "://" in raw_target
                        or raw_target.lower().startswith(("http:", "https:", "file:", "ftp:"))
                    ) and not _is_valid_bridge_url_resolved(raw_target):
                        self._send_json(400, {"ok": False, "error": _bt("invalid_public_url")})
                        return
                    try:
                        res = dict(bridge.on_probe_channel(body))
                    except ValueError as exc:
                        safe_msg = _sanitize_bridge_log_text(str(exc), token=bridge.token).strip()
                        self._send_json(400, {"ok": False, "error": safe_msg or _bt("probe_channel_failed")})
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("probe_channel_failed")})
                        return
                    ok_flag = bool(res.get("ok", True))
                    self._send_json(200 if ok_flag else 400, res)
                    return
                if path == "/api/schedule_live":
                    if bridge.on_schedule_live is None:
                        self._send_json(501, {"ok": False, "error": _bt("channels_not_enabled")})
                        return
                    raw_url = str(body.get("url") or "").strip()
                    raw_target = str(body.get("target") or "").strip()
                    if not raw_url and not raw_target:
                        self._send_json(400, {"ok": False, "error": _bt("target_required")})
                        return
                    if raw_url and not _is_valid_bridge_url_resolved(raw_url):
                        self._send_json(400, {"ok": False, "error": _bt("invalid_public_url")})
                        return
                    if raw_target and (
                        "://" in raw_target
                        or raw_target.lower().startswith(("http:", "https:", "file:", "ftp:"))
                    ) and not _is_valid_bridge_url_resolved(raw_target):
                        self._send_json(400, {"ok": False, "error": _bt("invalid_public_url")})
                        return
                    raw_quality = body.get("quality")
                    if raw_quality is not None and str(raw_quality).strip():
                        q_val = str(raw_quality).strip().lower()
                        if q_val not in ("best", "1080p", "720p", "480p", "audio_only"):
                            self._send_json(400, {"ok": False, "error": _bt("invalid_quality_preset")})
                            return
                    try:
                        res = dict(bridge.on_schedule_live(body))
                    except ValueError as exc:
                        safe_msg = _sanitize_bridge_log_text(str(exc), token=bridge.token).strip()
                        self._send_json(400, {"ok": False, "error": safe_msg or _bt("schedule_live_failed")})
                        return
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("schedule_live_failed")})
                        return
                    ok_flag = bool(res.get("ok", True))
                    res["ok"] = ok_flag
                    self._send_json(201 if ok_flag else 400, res)
                    return
                if path == "/api/set_language":
                    if bridge.on_set_language is None:
                        self._send_json(501, {"ok": False, "error": _bt("lang_not_enabled")})
                        return
                    try:
                        res = bridge.on_set_language(body)
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("lang_switch_failed")})
                        return
                    if isinstance(res, dict):
                        status_code = 409 if res.get("locked") else (200 if res.get("ok", True) else 400)
                        self._send_json(status_code, res)
                    else:
                        self._send_json(200, {"ok": True, "language_locked": False})
                    return
                if path == "/api/cloud_trim_point":
                    url = str(body.get("url") or "").strip()
                    action = str(body.get("action") or "").strip().lower()
                    try:
                        time_sec = float(body.get("time_sec"))
                    except (TypeError, ValueError):
                        time_sec = -1
                    if (not _is_valid_bridge_url(url) or action not in ("in", "out")
                            or not 0 <= time_sec < 1e9):
                        self._send_json(400, {"ok": False, "error": _bt("timestamp_invalid")})
                        return
                    try:
                        result = bridge.on_cloud_trim_point({"url": url, "action": action, "time_sec": time_sec}) if bridge.on_cloud_trim_point else {"ok": True, "synced": False}
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("cloud_trim_failed")})
                        return
                    self._send_json(200 if result.get("ok", True) else 400, result)
                    return
                if path == "/api/seek_ack":
                    seq = str(body.get("seq") or "")
                    result = {
                        "tab_found": bool(body.get("tab_found")),
                        "tab_id": body.get("tab_id"),
                        "tab_title": str(body.get("tab_title") or ""),
                        "window_focused": bool(body.get("window_focused")),
                    }
                    accepted = bridge.acknowledge_seek(seq, result)
                    self._send_json(200, {"ok": True, "accepted": accepted})
                    return
                if path == "/api/stop":
                    if bridge.on_stop_task is None:
                        self._send_json(501, {"ok": False, "error": _bt("stop_not_enabled")})
                        return
                    target = str(body.get("target") or "all").strip() or "all"
                    try:
                        stop_res = bridge.on_stop_task({"target": target})
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("stop_failed")})
                        return
                    resp_body: dict[str, Any] = {"ok": True}
                    if isinstance(stop_res, Mapping):
                        resp_body.update(dict(stop_res))
                        resp_body["ok"] = True
                    elif isinstance(stop_res, str) and stop_res.strip():
                        resp_body["message"] = stop_res.strip()
                    else:
                        resp_body["message"] = _bt("stop_sent")
                    self._send_json(200, resp_body)
                    return
                if path in ("/api/focus", "/api/open_settings"):
                    try:
                        (bridge.on_open_settings if path == "/api/open_settings" else bridge.on_focus)()
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        self._send_json(500, {"ok": False, "error": _bt("focus_failed")})
                        return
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
                    valid_urls: list[str] = []
                    seen_urls: set[str] = set()
                    for item in raw_urls:
                        u = str(item or "").strip()
                        if _is_valid_bridge_url_resolved(u) and u not in seen_urls:
                            seen_urls.add(u)
                            valid_urls.append(u)
                    if not valid_urls:
                        self._send_json(400, {"ok": False, "error": _bt("batch_no_valid_urls")})
                        return
                    referer, user_agent = _extract_optional_http_headers(body)
                    queued_cnt = 0
                    skipped_cnt = 0
                    failed_cnt = 0
                    for u in valid_urls:
                        if action in ("download_video", "load_stream"):
                            ok_pre, _err_pre = preflight_video_download_url(
                                u, referer=referer, user_agent=user_agent
                            )
                            if not ok_pre:
                                failed_cnt += 1
                                continue
                        sub_payload: dict[str, Any] = {"url": u, "action": action, "mode": "direct", "title": ""}
                        if referer:
                            sub_payload["referer"] = referer
                        if user_agent:
                            sub_payload["user_agent"] = user_agent
                        try:
                            res_msg = bridge.on_send_url(sub_payload)
                            canon_msg = to_canonical_zh(res_msg) if isinstance(res_msg, str) else ""
                            low_msg = res_msg.lower() if isinstance(res_msg, str) else ""
                            if isinstance(res_msg, str) and (
                                "已存在" in canon_msg
                                or "已在" in canon_msg
                                or "略過" in canon_msg
                                or "already" in low_msg
                                or "skipped" in low_msg
                                or "スキップ" in res_msg
                                or "건너" in res_msg
                            ):
                                skipped_cnt += 1
                            else:
                                queued_cnt += 1
                        except Exception as exc:
                            _log_bridge_exception(path, exc, bridge.token)
                            failed_cnt += 1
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
                    self._send_json(500 if all_failed else 202, resp_payload)
                    return

                url = str(body.get("url") or "").strip()
                if not _is_valid_bridge_url_resolved(url):
                    self._send_json(400, {"ok": False, "error": _bt("invalid_public_url")})
                    return

                if path in ("/api/send_url", "/api/send_range"):
                    action = str(body.get("action") or ("download_video" if path == "/api/send_range" else "")).strip()
                    if action not in ("load_stream", "analyze_no_download", "download_video", "download_media", "download_thumbnail"):
                        self._send_json(400, {"ok": False, "error": _bt("unsupported_action")})
                        return
                    body["action"] = action
                    default_mode = "direct" if (path == "/api/send_range" or action in ("analyze_no_download", "download_thumbnail")) else "configure"
                    mode = str(body.get("mode") or default_mode).strip().lower()
                    if mode not in ("direct", "configure"):
                        self._send_json(400, {"ok": False, "error": _bt("unsupported_mode")})
                        return
                    body["mode"] = mode
                    referer, user_agent = _extract_optional_http_headers(body)
                    if referer:
                        body["referer"] = referer
                    else:
                        body.pop("referer", None)
                    if user_agent:
                        body["user_agent"] = user_agent
                    else:
                        body.pop("user_agent", None)
                    raw_thumb = str(body.get("thumbnail_url") or "").strip()
                    if raw_thumb and _is_valid_bridge_url_resolved(raw_thumb):
                        body["thumbnail_url"] = raw_thumb
                    else:
                        body.pop("thumbnail_url", None)
                    if action in ("download_video", "load_stream"):
                        ok_pre, err_pre = preflight_video_download_url(
                            url, referer=referer, user_agent=user_agent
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
                    except ValueError as exc:
                        self._send_json(400, {"ok": False, "error": _bt("range_format_err", detail=exc)})
                        return
                    if parsed_start is not None and parsed_start < 0:
                        self._send_json(400, {"ok": False, "error": _bt("start_lt_zero")})
                        return
                    if parsed_end is not None and parsed_end <= 0:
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
                        body["start_sec"] = parsed_start
                    if parsed_end is not None:
                        body["end_sec"] = parsed_end
                    if raw_ranges is not None:
                        if not isinstance(raw_ranges, list):
                            self._send_json(400, {"ok": False, "error": _bt("ranges_must_be_list")})
                            return
                        if len(raw_ranges) > 50:
                            self._send_json(400, {"ok": False, "error": _bt("ranges_too_many")})
                            return
                        norm_ranges: list[dict[str, float]] = []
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
                            except ValueError as exc:
                                self._send_json(400, {"ok": False, "error": _bt("range_item_time_err", detail=exc)})
                                return
                            if rs_v is None or re_v is None or rs_v < 0 or re_v <= rs_v:
                                self._send_json(400, {"ok": False, "error": _bt("range_item_bounds_err")})
                                return
                            normalized = {"start_sec": rs_v, "end_sec": re_v}
                            if isinstance(item, dict) and str(item.get("note") or "").strip():
                                normalized["note"] = str(item.get("note")).strip()[:500]
                            norm_ranges.append(normalized)
                        body["ranges"] = norm_ranges
                    has_range_req = bool(
                        parsed_start is not None
                        or parsed_end is not None
                        or (isinstance(body.get("ranges"), list) and len(body["ranges"]) > 0)
                    )
                    if has_range_req and bridge.check_live_url is not None:
                        try:
                            if bridge.check_live_url(url):
                                self._send_json(400, {"ok": False, "error": _bt("live_range_blocked")})
                                return
                        except Exception:
                            pass
                    try:
                        result = bridge.on_send_url(body)
                    except Exception as exc:
                        _log_bridge_exception(path, exc, bridge.token)
                        if isinstance(exc, ValueError):
                            safe_msg = _sanitize_bridge_log_text(str(exc), token=bridge.token).strip()
                            self._send_json(400, {"ok": False, "error": safe_msg or _bt("cannot_process_url")})
                        else:
                            self._send_json(500, {"ok": False, "error": _bt("cannot_process_url")})
                        return
                    result_body = {"ok": True, "queued": True}
                    if isinstance(result, str) and result.strip():
                        result_body["message"] = result.strip()
                    self._send_json(202, result_body)
                    return

                marker_has_range = body.get("start_sec") is not None or body.get("end_sec") is not None
                if marker_has_range:
                    if body.get("start_sec") is None or body.get("end_sec") is None:
                        self._send_json(400, {"ok": False, "error": _bt("range_item_bounds_err")})
                        return
                    if not _is_finite_number(body["start_sec"]) or not _is_finite_number(body["end_sec"]):
                        self._send_json(400, {"ok": False, "error": _bt("range_item_bounds_err")})
                        return
                    body["start_sec"] = float(body["start_sec"])
                    body["end_sec"] = float(body["end_sec"])
                    if body["start_sec"] < 0 or body["end_sec"] <= body["start_sec"]:
                        self._send_json(400, {"ok": False, "error": _bt("range_item_bounds_err")})
                        return
                for created_key in ("in_created_at", "out_created_at"):
                    if created_key in body:
                        if not _is_finite_number(body[created_key]) or float(body[created_key]) < 0:
                            self._send_json(400, {"ok": False, "error": _bt("timestamp_invalid")})
                            return
                        body[created_key] = float(body[created_key])
                timestamp = body.get("timestamp_sec")
                if timestamp is None:
                    timestamp = body.get("time_sec")
                if timestamp is None and marker_has_range:
                    timestamp = body.get("start_sec")
                if not _is_finite_number(timestamp) or float(timestamp) < 0:
                    self._send_json(400, {"ok": False, "error": _bt("timestamp_invalid")})
                    return
                body["timestamp_sec"] = float(timestamp)
                for key in ("pre_sec", "post_sec"):
                    if key in body:
                        if not _is_finite_number(body[key]):
                            self._send_json(400, {"ok": False, "error": _bt("marker_offset_invalid")})
                            return
                        if float(body[key]) < 0:
                            self._send_json(400, {"ok": False, "error": _bt("marker_offset_neg")})
                            return
                try:
                    bridge.on_add_marker(body)
                except Exception:
                    self._send_json(500, {"ok": False, "error": _bt("marker_failed")})
                    return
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


def compute_browser_extension_fingerprint(ext_dir: Path) -> str:
    """計算 browser_extension/ 核心檔案的純本機合併指紋（version:sha256前16碼），零網路請求。"""
    ext_path = Path(ext_dir)
    if not ext_path.is_dir():
        return ""
    version = ""
    manifest_path = ext_path / "manifest.json"
    if manifest_path.is_file():
        try:
            manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(manifest_data, dict):
                version = str(manifest_data.get("version") or "").strip()
        except Exception:
            version = ""
    hasher = hashlib.sha256()
    found_any = False
    for rel_name in BROWSER_EXTENSION_CORE_FILES:
        file_path = ext_path / rel_name
        if not file_path.is_file():
            continue
        try:
            raw = file_path.read_bytes()
        except OSError:
            continue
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
    """讀取上次紀錄的瀏覽器插件指紋；若檔案不存在或格式無效則回傳空字串。"""
    p = Path(cache_path)
    if not p.is_file():
        return ""
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return str(data.get("fingerprint") or "").strip()
    except Exception:
        pass
    return ""


def save_browser_extension_fingerprint(cache_path: Path, fingerprint: str) -> bool:
    """以原子寫入方式儲存瀏覽器插件基準指紋。"""
    fp = str(fingerprint or "").strip()
    if not fp:
        return False
    p = Path(cache_path)
    tmp_path = p.with_suffix(p.suffix + ".tmp")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {"fingerprint": fp, "updated_at": round(time.time(), 3)}
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, p)
        return True
    except OSError:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        return False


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
