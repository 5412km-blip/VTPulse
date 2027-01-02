# VTPulse 專案地圖（PROJECT_MAP）

> 本檔標記區內由 `scripts/gen_project_map.py` 自動維護，標記區外可自由補充固定架構說明。

<!-- AUTO-MAP:START -->
## 專案速覽
- **版本與環境**：`v1.0.1`｜Python 3.9.9–3.13（標準庫優先）｜正式 Python 模組 `50` 支（共 `118,648` 行）｜測試檔 `8` 支
- **四語語系鍵數（`locales/*.json`）**：zh-TW: `2108`／en: `2108`／ja: `2108`／ko: `2108`

## 頂層目錄樹
```text
./
├── .github/  # GitHub Issue 範本與專案協作設定
├── assets/  # 桌面圖示與介面音效資源
├── browser_extension/  # Chrome／Edge Manifest V3 橋接擴充套件
├── docs/  # 專案靜態展示網頁與圖示資源
├── locales/  # 四語主語系檔（zh-TW/en/ja/ko）與執行期片語庫
├── rust_core/  # PyO3 Rust 效能加速核心模組
├── screenshots/  # 介面預覽截圖資源
├── scripts/  # 專案地圖產生與開源發版自檢腳本
├── tests/  # 離線回歸、GUI 煙霧、連動與瀏覽器插件測試套件
├── 00_* Launch Tool.*  # 三平台啟動腳本（3 檔）
└── *.py (48 支頂層模組) + README / AI_CONTEXT / LICENSE / requirements*.txt
```

## 分組模組職責表

### 核心應用與介面框架
| 路徑 | 行數 | 主要公開入口 | 職責 |
| --- | ---: | --- | --- |
| `converter.py` | 24803 | `ClipperApp, normalize_webp_action(), find_longer_vod_sibling()` | 主視窗 ClipperApp、五大分頁排版、平行側錄池與設定讀寫 |
| `i18n.py` | 1462 | `normalize_language_code(), detect_default_ui_language(), parse_startup_language_from_argv()` | 四語介面與日誌翻譯引擎（冪等快取與防疊字保護） |
| `models.py` | 701 | `HighlightClip, BatchJob, GenericDownloadTask` | 精華片段、下載項目與排程資料模型定義 |
| `progress_utils.py` | 140 | `is_transient_progress_line(), extract_progress_percent(), filter_ytdlp_tail_lines()` | 共用進度行判定、百分比解析與 yt-dlp 日誌去洗版 |
| `ui_theme.py` | 2297 | `drag_multi_select_indices(), enable_drag_multi_select(), resolve_theme_name()` | 六套四字主題引擎、高 DPI 視窗置中與共用 UI 工具 |
| `version.py` | 554 | `UpdateCheckResult, sanitize_update_error_message(), parse_semver()` | 單一來源版號與唯讀 GitHub Releases 更新檢查 |
| `windows_tray.py` | 224 | `WindowsTrayIcon` | Windows 系統匣背景常駐圖示與右鍵選單控制 |

### 下載、側錄與媒體分析
| 路徑 | 行數 | 主要公開入口 | 職責 |
| --- | ---: | --- | --- |
| `bot.py` | 7150 | `DownloadCancelledError, DownloadPausedForLiveError, LiveRangeBlockedError` | yt-dlp 下載核心、優雅停止權杖、側錄封裝與熱點預篩 |
| `duplicate_guard.py` | 280 | `next_compound_prefix(), find_existing_generic_file(), predict_media_ext()` | 下載與切片重複媒體防護與比對檢查 |
| `media_ops.py` | 3547 | `read_subtitle_window(), clear_media_whisper_cache(), transcribe_with_whisper()` | FFmpeg／FFprobe 媒體處理、同場歸庫、分軌與 PCM RMS |
| `nle_export.py` | 401 | `compute_clip_bounds(), build_clip_comment(), read_video_range_offset_sec()` | 剪輯時間軸匯出（FCPXML／EDL／XML） |
| `public_extractors.py` | 999 | `is_douyin_url(), is_instagram_url(), is_facebook_url()` | 公開社群貼文圖片、GIF 與多媒體網址解析器 |
| `song_detector.py` | 1362 | `DetectedSongSegment, format_default_song_title(), is_default_song_placeholder_title()` | 歌回聲學偵測、段落切分與雙截圖歌詞補救 |

### 字幕轉錄、音訊與語者處理
| 路徑 | 行數 | 主要公開入口 | 職責 |
| --- | ---: | --- | --- |
| `custom_asr.py` | 1087 | `CustomAsrModel, is_official_huggingface_url(), make_custom_model_id()` | 自訂隔離 ASR 引擎管理與外部命令執行 |
| `custom_asr_dialog.py` | 655 | `CustomAsrManagerDialog` | 自訂 ASR 模型設定與連線測試對話框 |
| `lyrics_aligner.py` | 475 | `LyricsAlignDialog, align_lyrics_lines_to_segments(), run_forced_lyrics_alignment()` | 歌詞強制對齊與字幕時間軸校準引擎 |
| `speaker_diarization.py` | 2428 | `DiarizedSrtSegment, get_diar_base_dir(), get_diar_venv_dir()` | 隔離環境離線語者分離與 512 維聲紋向量擷取 |
| `vocal_separator.py` | 1393 | `SepModelPreset, SeparationJob, SeparationResult` | 隔離環境人聲／背景音分離核心與 CPU 自動回退 |
| `whisper_engine.py` | 3758 | `SrtSegment, sync_custom_asr_engines(), resolve_required_cuda_runtime_spec()` | 多引擎 ASR 字幕轉錄、CUDA 隔離環境與翻譯管線 |

### AI 分析、試算表、搜尋與記憶
| 路徑 | 行數 | 主要公開入口 | 職責 |
| --- | ---: | --- | --- |
| `keyword_search.py` | 1566 | `SearchHit, prune_missing_indexed_files(), expand_zh_variants()` | SQLite FTS5 跨場字幕與標題關鍵字檢索引擎 |
| `llm_client.py` | 2202 | `get_env_secret(), save_env_secret(), get_gemini_api_key()` | Gemini／OpenAI 相容／Ollama 客戶端與四語精華分析 |
| `sheet_sync.py` | 3911 | `TimelineClassification, SheetTaskRow, is_system_sheet_name()` | Google 試算表雙向同步、Apps Script 讀寫與狀態映射 |
| `streamer_memory.py` | 728 | `StreamerProfile, StreamerMemoryStore, extract_game_type_tags_from_title()` | 主播剪輯習慣與專名偏好持久化記憶模組 |

### 企劃排程、連動與試聽剪裁
| 路徑 | 行數 | 主要公開入口 | 職責 |
| --- | ---: | --- | --- |
| `collab_ui.py` | 533 | `CollabPlannerMixin, parse_collab_time(), format_collab_time()` | 企劃視窗連動多視角分頁與時間差校準介面 |
| `collab_workflow.py` | 90 | `download_collab_ranges(), collab_tracks()` | 連動多視角副機位區間下載與清單組裝流程 |
| `live_scheduler.py` | 2745 | `ScheduledLiveItem, EventProject, WindowsSleepInhibitor` | 預約直播待機室監控、接力企劃與防休眠排程引擎 |
| `planner_widgets.py` | 215 | `PlannerTreeTooltip, PlannerRelayDrag, sort_schedule_display_items()` | 企劃與排程清單排序邏輯與共用視窗元件 |
| `relay_pipeline.py` | 1062 | `RelayItemState, RelayJob, RelayPipelineManager` | 下載完成自動接力轉錄與建索引背景狀態機 |
| `trim_qt.py` | 2090 | `WaveformTimelineWidget, VideoPreviewView, QtShortcutConfigDialog` | PySide6 硬體加速剪裁試聽視窗與波形互動 |
| `trim_shortcuts.py` | 471 | `WinImeGuard, get_effective_keymap(), normalize_event_to_combo()` | 試聽微調快捷鍵與直播區間標記對齊換算 |
| `ui_trim_tk.py` | 3182 | `ShortcutConfigDialog, ClipTrimDialog` | Tkinter 剪裁試聽備援視窗（無 PySide6 時啟用） |

### 管理介面與彈窗元件
| 路徑 | 行數 | 主要公開入口 | 職責 |
| --- | ---: | --- | --- |
| `ui_dialogs.py` | 5208 | `BatchQueueWindow, StreamerMemoryDialog, AppSettingsDialog` | 系統設定、進階 MCP 一鍵連結與各式輔助彈窗 |
| `ui_event_planner.py` | 1448 | `EventPlannerWindow, RelayBulkImportDialog` | 企劃與預約排程獨立管理視窗 |
| `ui_glossary.py` | 1993 | `WhisperGlossaryDialog` | 專名詞庫管理與匯入匯出視窗 |
| `ui_keyword_search.py` | 1821 | `KeywordSearchWindow` | 跨場關鍵字搜尋與預覽套用視窗 |
| `ui_media_folders.py` | 2556 | `MediaFolderTreePanel, validate_folder_segment(), split_media_folder_key()` | 分頁 4／5 共用實體資料夾分類樹與安全搬移元件 |
| `ui_sheet_batch.py` | 2726 | `SheetBatchWindow, translate_sheet_status(), translate_sheet_mode()` | 試算表批次排程、空降預覽與狀態操作介面 |
| `ui_tags_groups.py` | 2042 | `VodGroupManagerDialog, VodTagsEditDialog, is_group_descendant_or_self()` | 標籤防重複歸併與階層分類群組管理視窗 |
| `ui_vocal_sep.py` | 1301 | `SepQueueItem, VocalSeparatorTab, resolve_output_mode_from_flags()` | 分頁 2 人聲／背景音分離與 OBS 多音軌抽取介面 |
| `ui_vod_library.py` | 5347 | `VodLibraryWindow, resolve_vod_entry_thumbnail_source(), folder_selection_matches_groups()` | 本機直播庫、關聯分段歸併與受管安全刪除介面 |
| `ui_voiceprints.py` | 1366 | `VoiceprintLibraryDialog` | 主播聲紋庫管理與樣本片段擷取視窗 |

### 橋接、MCP、更新與環境
| 路徑 | 行數 | 主要公開入口 | 職責 |
| --- | ---: | --- | --- |
| `app_updater.py` | 1484 | `UpdateError, UpdateLocalOnlyError, UpdateSecurityError` | App 內一鍵自動更新核心、SHA-256 校驗與回滾 |
| `auth_cdp.py` | 1302 | `sanitize_cdp_log_text(), register_temp_profile_dir(), cleanup_temp_profile_dir()` | Chrome／Edge 專屬登入視窗與 CDP Cookie 安全擷取 |
| `env_check.py` | 3703 | `EnvCheckItem, EnvCheckReport, EnvCheckDialog` | 環境健檢精靈、元件掃描與官方二進位安全安裝 |
| `local_bridge.py` | 5863 | `LocalBridgeServer, acquire_single_instance_mutex(), release_single_instance_mutex()` | 僅綁 127.0.0.1 本機 HTTP 橋接與公網重導向守衛 |
| `mcp_client.py` | 1060 | `McpTestResult, test_mcp_http_connection(), test_mcp_stdio_connection()` | 外部 MCP 伺服器連線測試與工具呼叫客戶端 |
| `vtpulse_mcp_server.py` | 3752 | `BridgeClient, VTPulseMCPServer, serve_stdio()` | 獨立零依賴 MCP stdio JSON-RPC 2.0 伺服器 |

### 跨語言擴充、腳本、文件與測試
| 路徑 | 行數 | 主要公開入口 | 職責 |
| --- | ---: | --- | --- |
| `00_* Launch Tool.*` | 3 檔 | Linux `.sh` / macOS `.command` / Win `.bat` | 三平台環境引導與單鍵啟動腳本 |
| `browser_extension/*.js` | 6712 | `background.js, content.js, i18n.js, popup.js` | Chrome／Edge MV3 插件腳本（共 4 檔） |
| `docs/` | 2 檔 | `icon.png, index.html` | 專案靜態展示頁與圖示資源 |
| `rust_core/src/lib.rs` | 982 | `analyze_yt_chat_dynamic(), analyze_yt_chat_file(), parse_chat_entries()` | PyO3 Rust 加速核心（熱點統計、波形計算與彈幕解析） |
| `scripts/gen_project_map.py` | 1174 | `is_excluded_from_map(), render_auto_map(), build_project_map_content()` | 專案地圖自動掃描產生器與同步比對工具 |
| `scripts/pre_release_check.py` | 1077 | `is_excluded_from_release(), collect_release_files(), detect_unsafe_links()` | 開源釋出前防洩漏自檢、F821 檢查與乾淨 ZIP 打包 |
| `tests/`（彙整） | 37990 | 7 `.py` + 1 `.js` | 離線回歸、GUI 煙霧、連動、直播庫與瀏覽器插件測試 |

### 其他／新增模組
| 路徑 | 行數 | 主要公開入口 | 職責 |
| --- | ---: | --- | --- |
| `thumbnail_cache.py` | 914 | `ThumbnailManager, normalize_thumb_path_key(), normalize_seek_sec()` | VTPulse 列內小縮圖生成與磁碟快取模組（支援圖片／GIF／影片／資料夾／音檔，相容 Py… |
<!-- AUTO-MAP:END -->

## 核心資料流
- **精華剪輯主流程**：網址／本機影片（`converter.py` + `bot.py`）→ Step 1 熱點與聲學預篩（`rust_core/src/lib.rs` / `song_detector.py`）→ Step 2 AI 分析（`llm_client.py`）→ 試聽微調（`trim_qt.py` / `ui_trim_tk.py`）→ 切片輸出與 NLE 匯出（`media_ops.py` / `nle_export.py`）。
- **直播排程與接力管線**：待機室監控（`live_scheduler.py`）→ 平行側錄池與安全轉正（`bot.py`）→ 接力轉錄／建索引（`relay_pipeline.py` → `whisper_engine.py` → `keyword_search.py`）→ 歸併至直播庫（`ui_vod_library.py`）。
- **人聲分離與語者處理**：OBS 多音軌／影片 → 隔離環境人聲分離（`vocal_separator.py`）或離線語者分離與聲紋比對（`speaker_diarization.py` / `ui_voiceprints.py`）。
- **外部橋接與自動化**：Chrome／Edge 插件（`browser_extension/`）或外部 AI 用戶端（`vtpulse_mcp_server.py`）→ 僅綁 `127.0.0.1` 本機 HTTP 橋接（`local_bridge.py`）→ 主執行緒 `after(0, ...)` 安全更新 UI。

## 敏感檔與安全邊界
- **敏感與本機狀態隔離**：所有個人設定、API 金鑰、Cookie、橋接配對憑證、試算表批次狀態、主播聲紋／記憶、資料庫快取、虛擬環境、隔離二進位目錄與影音素材均不納入地圖與版控（完整排除清單以 `.gitignore` 與 `scripts/pre_release_check.py` 為單一來源）。
- **僅本機隱私與網路邊界**：啟用「🔒 僅本機模式」（`VTCLIP_LOCAL_ONLY_PRIVACY=1`）時攔截外部 AI、試算表與線上更新；對外請求須經公網 IP／DNS 驗證與安全重導向守衛，本機橋接嚴格驗證 `Host` 與 `X-Clipper-Token`。
- **側錄與刪除安全**：一般下載絕不覆寫既有側錄檔；永久刪除僅限受管直屬子資料夾；檔案掃描與寫入一律拒絕 Symlink 與 Windows Reparse Point。

## 開發與發版驗證速查
- **更新專案地圖**：`.\.venv\Scripts\python.exe scripts\gen_project_map.py`（乾跑比對加 `--check`）
- **L2 回歸與發版自檢**：依序執行 `tests\test_regression.py` → `scripts\pre_release_check.py`（勿並行）
- **L3 完整總檢**：全專案 `py_compile` → `tests\test_regression.py` → `tests\test_gui_smoke.py` → `scripts\pre_release_check.py` → `git diff --check`
- **規範詳情**：硬性相容約束（Python 3.9.9 下限、四語對齊、`CREATE_NO_WINDOW` 等）請見 [AI_CONTEXT.md](AI_CONTEXT.md)。
