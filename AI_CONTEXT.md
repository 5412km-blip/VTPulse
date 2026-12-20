# VTPulse 專案現況總覽（供協作 AI 快速上手）

> **最後更新**：2026-12-20
> **專案路徑**：`D:\vtuber_clipper\`  
> **品牌名稱**：**VTPulse**（向後相容既有 `downloads/`、`clips/`、`cache/`、`config.json` 路徑與結構）  
> **目標平台**：Windows 10 / 11（已實機驗證；`macOS`／`Linux` 啟動腳本屬未實機測試之參考檔）  
> **主虛擬環境**：**Python 3.9.9（`.venv\Scripts\python.exe`／`pythonw.exe`）**

---

## 一、硬性開發規範（修改前必讀）

1. **Python 3.9.9 嚴格相容**：
   - 禁止使用 Python 3.10+ 語法（如 `match/case`，或未加 `from __future__ import annotations` 的 `str | None`）。
   - **嚴禁在主 `.venv` 安裝新的第三方大型套件**；選配重型 AI 工具一律隔離於 `bin/<tool>/.venv`。
2. **UI、視窗層級與執行緒安全**：
   - 維持主畫面既有核心按鈕與開關文案穩定，不隨意更動既有習慣動線。
   - 所有新增或修改之彈窗統一呼叫 `_fit_dialog_to_content()`（並透過 `ui_theme.center_window_on_parent()` 置中）。
   - **獨立置頂預覽視窗規範**：需要浮在外部瀏覽器網頁之上的視窗（如 `converter.py` 的 `_open_cloud_clip_trim_dialog` 瀏覽器空降預覽），必須明確呼叫 `dlg.transient("")` 解除與主視窗的 Windows owner 綁定、**不可呼叫 `dlg.transient(self)` 或 `dlg.grab_set()`**，且點擊／拖曳／更新／關閉回呼絕不可觸發 `self.lift()` 或 `self.focus_force()`，確保視窗層級維持「空降預覽視窗 > 瀏覽器網頁 > VTP 主視窗」。
   - 維持清單快捷鍵（`Ctrl+A`、`Delete`、`BackSpace`、`Ctrl+Z`、`F2`）。
   - **所有背景執行緒與本機橋接請求**，嚴禁直接讀寫 Tkinter 變數或元件，一律於主執行緒先取純 Python 值，回寫介面必須透過 `after(0, ...)`（主視窗 `withdraw()` 隱藏於系統匣運行期間不可報錯）。
   - Windows 所有 `subprocess` 呼叫一律帶入 `CREATE_NO_WINDOW`（`0x08000000`），徹底零 CMD 黑窗；直播側錄另帶 `CREATE_NEW_PROCESS_GROUP`（`0x00000200`）。
3. **四國語言與文案規範**：
   - 繁中預設文案、日誌、錯誤提示與文件一律使用**台灣繁體中文（zh-TW）與全形中文標點**。
   - 新增介面文字、狀態欄、模式欄與進度列必須同步補齊 `locales/zh-TW.json`、`en.json`、`ja.json`、`ko.json` 四份語系檔，狀態與模式一律採**整詞精確語系 Key**（禁止靠子字串拆字拼接），確保 `en`/`ko` 零殘留中文、`ja` 零偽日文、四語零疊字且 `tr_log()`／`tr_text()` 100% 冪等。
   - 4 個 VTuber 特殊舉例 Key（`VTUBER_PRESERVE_ORIGINAL_KEYS`）維持原文白名單。
4. **每次修改後必跑驗證**：
   - 全專案 `.py`（目前 41 支：根目錄 36 支＋`tests/` 2 支＋`scripts/` 1 支＋`bin/` 工作器 2 支）通過 `D:\vtuber_clipper\.venv\Scripts\python.exe -m py_compile`；釋出自檢亦會對這些原始碼執行 F821 未定義名稱檢查（排除虛擬環境、build、`rust_core/target/` 與 `__pycache__/`）。
   - `browser_extension/` 內 4 支 `.js` 通過 `node --check`，`manifest.json`、`bridge_config.example.json` 與 `_locales/*/messages.json` 通過 JSON 格式解析。
   - `node D:\vtuber_clipper\tests\test_browser_extension.js`（目前 **12 / 12 通過**）；插件 `i18n.js` 四語各 **168 個 Key**，主程式四語各 **925 個 Key**。
   - 若動到 `rust_core/`，需執行 `cd D:\vtuber_clipper\rust_core && maturin develop --release`（或 `cargo build --release`）重新編譯 Rust 加速模組。
   - 執行全套回歸測試：`D:\vtuber_clipper\.venv\Scripts\python.exe D:\vtuber_clipper\tests\test_regression.py`（最新 **199 / 199 通過**）。
   - 執行全套 GUI 煙霧壓測：`D:\vtuber_clipper\.venv\Scripts\python.exe D:\vtuber_clipper\tests\test_gui_smoke.py`（最新 **116 / 116 通過**，含環境健檢精靈、進階 MCP 子視窗、CUDA 安裝引導四語 footer 與按鈕可視檢查）。
   - 確認 `cache/ui_crash.log` 無新增未捕獲例外。

---

## 二、介面架構與五大主分頁（由左到右）

主程式為 Tkinter（`ttk`）桌面應用，採自研主題引擎 [ui_theme.py](file:///D:/vtuber_clipper/ui_theme.py)，支援 **6 套四字對齊現代主題**（四語顯示名稱與內部鍵值分離，含 Windows 原生深淺標題列與圓角卡片分組）：
- `輕鬆明亮（Light Pro）`、`舒適黑暗（Dark Pro）`、`溫潤奶油（Warm Cream，咖啡可可 #6B5344／淺拿鐵選取 #E6DCD2）`、`自然大地（Earth Tone）`、`悠閒海藍（Ocean Blue，#F0F4F8／#2B6CB0／#D9E6F2）`、`質感暮紫（Modern Purple）`。

### 五大主分頁順序
1. **🎬 直播精華剪輯**（主流程）：網址載入／免載原片／多段 IN-OUT 區間管理（右鍵／雙擊編輯＋自動排序合併＋`⚡ 套用並載入`／`★ 套用並一條龍`）、拆歌模式（預設上鎖防誤觸，解鎖後可選歌回／僅拆歌，完成後自動上鎖歸位）、Step 1 熱點預篩（Rust 加速 `rust_core`／音訊補點／歌回聲學偵測＋雙截圖與歌詞補救）→ Step 2 AI 精華分析（Gemini／OpenAI 相容／本機 Ollama，輸出語系隨 UI 語言自動同步）→ 無損或精準重編碼切片、試聽微調（`trim_qt.py` PySide6 硬體加速／`ui_trim_tk.py` 內建備援／無本機原片自動開啟獨立置頂瀏覽器空降預覽視窗）、NLE 時間軸匯出（FCPXML／EDL／XML）。
2. **🎙️ 人聲 / 背景分離**（`ui_vocal_sep.py` + `vocal_separator.py`）：排在字幕頁之前（先去 BGM 再轉字幕）。整合隔離環境 `bin/audio_separator/`（BS-RoFormer／Mel-Band RoFormer／HTDemucs 預設方案），並支援 **OBS 多音軌（`.mkv`／`.mp4`／`.mka`）自動偵測、指定單軌分離與一鍵無損抽出全部音軌**（`COPY`／`FLAC`／`WAV`／`MP3`）。
3. **📝 影片轉 SRT 字幕**（`whisper_engine.py` + `lyrics_aligner.py` + `custom_asr.py`）：
   - 支援多種 ASR 引擎：`faster-whisper`（CUDA／CPU）、`Const-me DirectCompute` 全顯卡 GPU、`whisper.cpp`、`openai-whisper`、隔離環境 `Cohere Transcribe 2`（已解除語言白名單限制）與使用者自訂 ASR 模型（無 `shell=True`、`trust_remote_code` 預設關閉、不經命令列傳遞 `HF_TOKEN`）。
   - 來源語言首項為純文字 **`自動偵測`**（後端一律傳 `None`／`auto`，交由模型原生判定完整語言庫，不限制於介面常用語言）。
   - 支援 **🎵 歌詞／純文字對齊時間軸（Forced Alignment）**、雙語／多語 AI 字幕翻譯（完整相容 `gemini`、`openai` 與 `openai_compat`）與專名詞庫智慧挑選。
4. **📥 全平台純下載影片**：支援多平台 VOD／清單／頻道下載、背景多任務佇列（支援拖曳排序、中斷續傳、防重複下載檢查，X／Twitter 貼文影片走快速通道不阻塞 UI）。
5. **🖼️ 圖片 / GIF 下載**：支援多網址批次圖片／GIF 抓取。

### 頂部共用工具與系統匣
- 工具列提供：系統設定、🧩 瀏覽器插件管理、本機直播庫、表格批次、關鍵字搜尋、主題切換、🌐 四語切換（任務進行中自動上鎖）、`🔒 僅本機模式`（右側附說明問號）。
- 支援**關閉主視窗改為背景運行（`windows_tray.py`）**、Windows 單一實例 Mutex、全域與 Tkinter 例外捕捉（寫入 `cache/ui_crash.log`）、無主控台原生啟動器 `VTPulse.exe`（由 `csc.exe /target:winexe` 編譯並綁定 `assets/vtpulse.ico` 與 `HKCU\Software\Classes\vtpulse` 協定，瀏覽器喚醒顯示「要開啟 VTPulse 嗎？」）。

---

## 三、核心模組總表（根目錄 34 支 `.py`＋測試 2 支＋語系與插件）

| 模組 | 職責 |
| --- | --- |
| `converter.py` | 主視窗 `ClipperApp`、啟動優先載入 `ui_language`、五大分頁排版、工作排程、平行直播側錄池、任務語言鎖定、獨立置頂瀏覽器空降預覽（`transient("")`）、設定讀寫、全域例外捕捉 |
| `i18n.py` | 集中式四國語言（`zh-TW` / `en` / `ja` / `ko`）管理、`t()`、`tr_text()`、`tr_log()`（具 `_TR_LOG_OUTPUT_CACHE` 冪等保護與相鄰重複詞安全網）、`to_canonical_zh()`、`apply_i18n_to_widget_tree()`、`VTUBER_PRESERVE_ORIGINAL_KEYS` |
| `locales/*.json` | `zh-TW.json`、`en.json`、`ja.json`、`ko.json`（各 **925 個 Key**，100% 鍵值對齊）與 `runtime_phrases.json`（**1,477 條**執行期日誌四語片語庫） |
| `env_check.py` | 視覺化環境健檢／首次啟動精靈（固定底部 footer＋可捲動內容區、背景非阻塞掃描、10 項必備與選配元件偵測、Windows 註冊表 `PATH` 即時重讀、`bin/yt-dlp.exe` 官方單鍵下載與 SHA-256 驗證、去敏感化診斷報告複製） |
| `vtpulse_mcp_server.py` | 獨立零依賴 MCP stdio JSON-RPC 2.0 伺服器（強制僅連 `127.0.0.1` 本機橋接、動態重讀 `bridge_config.json`、Token 遮罩、嚴格白名單工具與預設停用 `vtpulse_stop` 之防提示詞注入護欄） |
| `bot.py` | `yt-dlp` 下載核心、`DownloadCancelToken`（Toolhelp32 子孫程序樹優雅停止＋VOD 禮讓暫停）、`LiveRangeBlockedError`、`.mp4.part`／`.mkv.part` 封裝轉正與 `ffprobe` 驗證、熱點預篩與偏移對齊 |
| `auth_cdp.py` | Chrome／Edge 專屬登入視窗與 CDP Cookie 讀取（`resolve_browser_auth` 安全產生器，絕不吞掉手動停止例外；暫存 `vtclip_ck_*.txt` 寫於目前使用者專屬 `%TEMP%` 目錄，用完即刪＋`atexit` 清理） |
| `local_bridge.py` | 只綁定 `127.0.0.1` 的本機 HTTP JSON 橋接（Host 防 DNS rebinding、`X-Clipper-Token` 驗證、`VTPulse.exe` 編譯與 `vtpulse://` 註冊），提供 `/api/ping`、`/api/status`（含 `ui_language` 與 `language_locked`）、`/api/set_language`（任務中回 409）、`/api/stop`、`/api/send_url`、`/api/send_range`、`/api/send_urls_batch`、`/api/add_marker`、`/api/focus`、`/api/open_settings` |
| `media_ops.py` | FFmpeg／FFprobe 媒體操作、跨平台 `stream_key` 正規化、同場直播自動歸庫（`register_stream_recording_to_library`）、`scan_local_vod_library`（排除一般 `video_downloads/` 與 `image_downloads/` 下載素材，但放行已登記且具 `stream_key` 的歷史直播側錄紀錄）、無損分段合併、多音軌偵測與分軌匯出、Step 1 Whisper 局部快取清理 |
| `whisper_engine.py` | 多引擎 ASR 轉錄、依 CTranslate2 版本對應的 NVIDIA CUDA/cuDNN 執行期偵測與 `bin/cuda_runtime/` 隔離安裝、模型單一駐留與 VRAM 釋放、Cohere Transcribe 2 隔離 CLI、AI 字幕翻譯 |
| `lyrics_aligner.py` | 已知歌詞／純文字強制時間軸對齊（保留原文、平滑補齊間奏、輸出 `.srt`） |
| `vocal_separator.py` / `ui_vocal_sep.py` | 人聲／背景分離核心與分頁 UI（RoFormer／HTDemucs 隔離執行、多音軌指定與全抽） |
| `song_detector.py` | 歌回歌曲區間聲學偵測（NumPy 8kHz 串流）、資訊欄／章節歌單解析 |
| `llm_client.py` | Gemini／OpenAI 相容／本機 Ollama 統一客戶端、`build_batch_system_prompt()` 四語輸出指令、AI 精華分析、歌名雙截圖與歌詞補救、AI 智慧挑詞庫（含行程級 `VTCLIP_LOCAL_ONLY_PRIVACY` 守門） |
| `custom_asr.py` / `custom_asr_dialog.py` | 自訂 ASR 模型管理（HF／NeMo／外部指令參數陣列、隔離環境變數剝離敏感金鑰） |
| `ui_vod_library.py` | 本機直播庫（雙分頁：`已切好的精華切片`＋`關聯錄影分段 / 區間`、單段載入、無損合併全部段落；刪除僅涵蓋已登記素材與具 `.vtpulse_live_stream` 標記的專屬側錄資料夾） |
| `ui_tags_groups.py` / `models.py` | 主播與遊戲／類型標籤管理、相似度防重複歸併（防版本代數如 `快打旋風` vs `快打旋風6` 及中文短詞誤併）、資料結構定義 |
| `ui_sheet_batch.py` / `sheet_sync.py` | Google 試算表批次排程、Apps Script `doGet`/`doPost` 私人讀寫與 403 自動降級、空降預覽超連結、`translate_sheet_status()`／`translate_sheet_mode()` 整詞對應（禁止拆字拼接） |
| `ui_glossary.py` / `streamer_memory.py` | 專名詞庫與主播剪輯記憶 |
| `ui_keyword_search.py` / `keyword_search.py` | SQLite FTS 本機逐字稿關鍵字搜尋 |
| `trim_qt.py` / `ui_trim_tk.py` / `trim_shortcuts.py` | PySide6 硬體加速與 Tkinter 備援剪裁試聽視窗 |
| `ui_dialogs.py` / `ui_theme.py` / `windows_tray.py` | 共用對話框、六套主題引擎、Windows 系統匣 |
| `nle_export.py` / `duplicate_guard.py` / `public_extractors.py` / `mcp_client.py` | NLE 時間軸匯出、重複媒體防護、公開社群網址解析、MCP 測試 |
| `test.py` | 11 行輕量快速啟動煙霧測試腳本（正式回歸測試位於 `tests/`） |
| `browser_extension/` | Chrome／Edge Manifest V3 插件（`manifest.json` 採 `default_locale: "zh_TW"` 與 `_locales/{zh_TW,en,ja,ko}/messages.json` 四語中繼資料、`bridge_config.example.json` 範本、`background.js`、`content.js`、`popup.html`、`popup.js`、`i18n.js`、`icons/`） |
| `scripts/pre_release_check.py` | 開源釋出前唯讀合規／防洩漏自檢與乾淨原始碼 ZIP 打包工具（自動排除個人設定、金鑰、快取與 `bin/` 大型二進位） |
| `LICENSE` / `THIRD_PARTY_LICENSES.md` / `bin/README.md` | 專案主 MIT 授權檔（2026）、與 `requirements.txt` 對齊的第三方授權清單、`bin/` 選配預編譯二進位分離與下載指引 |
| `tests/test_regression.py` / `tests/test_gui_smoke.py` / `tests/test_browser_extension.js` | 回歸測試（最新 **162 項**，含四語防疊字／防偽日文／冪等性、Payload 斷言、冷啟動、草稿還原、視窗前景順序、關鍵字搜尋待新增 Qt／Tk 預覽與候選去重）、GUI 煙霧壓測（**68 項**，含四語像素防裁切）及插件離線測試（**12 項**，涵蓋既有分頁啟用與前景聚焦、直播標記直送、插件備份與斷線備援） |

---

## 四、近期核心機制與重要行為約定

### 1. 四國語言即時切換與插件雙向同步架構
- **啟動優先順序**：`converter.py` 於任何啟動日誌輸出前優先讀取 `config.json` 的 `ui_language` 並呼叫 `i18n.set_language(...)`。
- **任務進行中雙端鎖定**：只要有直播側錄、VOD／影片／圖片下載、Step 1/2、人聲分離、轉字幕或表格批次在執行，主程式語言下拉選單自動上鎖（`state="disabled"`），並透過 `GET /api/status` 回傳 `language_locked: true` 同步鎖定瀏覽器插件語言選單；若插件嘗試呼叫 `POST /api/set_language` 則回傳 HTTP `409`。
- **三端雙向即時連動**：主程式與插件彈窗任一端切換語言後，透過 `/api/set_language`、`/api/status` 與 `chrome.storage.local` 雙向同步；已開啟的 YouTube／Twitch／X 網頁由 `content.js` 監聽 `chrome.storage.onChanged` 與 `chrome.runtime.onMessage` 免重整即時重繪全部注入元件。
- **AI 輸出語系連動與草稿隔離**：`llm_client.build_batch_system_prompt()` 依目前介面語系切換對應語言的 System Instruction 與 JSON 範例；`clips_drafts.json` 以 `(vod_key, ui_language)` 隔離草稿，避免跨語系殘留舊標題。
- **防疊字、防偽日文與 100% 冪等**：表格批次狀態欄、模式欄與頂部即時進度列全面走整詞 Key（`sheet.status_*`、`sheet.mode_*`、`sheet.stage_*`）；`tr_log()` 內建輸出快取與語系早退，確保重複呼叫結果完全一致。

### 2. 瀏覽器空降預覽獨立置頂層級
- 無本機原片（或已刪除原片）時，雙擊候選精華自動在瀏覽器空降該秒數並開啟「🌐 瀏覽器空降預覽與 IN / OUT 微調」（`_open_cloud_clip_trim_dialog`）。
- 該視窗強制呼叫 `dlg.transient("")`（不綁定父視窗）、維持 `-topmost=True`、不呼叫 `grab_set()`，拖曳／點擊／關閉絕不抬升 VTP 主視窗，確保視窗堆疊維持「空降預覽視窗 > 瀏覽器網頁 > VTP 主視窗」。

### 3. 關鍵字搜尋預覽與候選去重
- 搜尋結果雙擊先開本機剪裁或瀏覽器空降預覽；只有確認套用才將片段加入候選，取消／關閉不新增、不改動原項目。若命中對應現有候選，預覽以既有 IN／OUT 為起點並在套用時原地更新。
- 「加入候選精華清單」仍可直接加入；同場以正規化來源句＋命中錨點（容差 1 秒）或 IN／OUT 近似區間（各容差 1 秒）防重，單筆選回既有項，多選批次去重並回報新增／略過數量。
- 命中來源句與時間錨點隨 `clips_drafts.json` 保存；跨場切換先保存原場草稿，再載入目標場次草稿，避免搜尋結果覆蓋其他直播的候選清單。
- 本機影像搜尋命中優先使用 `trim_qt.py` 流暢播放器；Qt6 不可用或啟動失敗才退回 Tk 剪裁器。兩者都以暫存片段預覽，套用才提交。
- Tk 備援剪裁器使用工作區夾限置中，預覽畫布維持 16:9 並依視窗配置調整；1080p 工作區目標約 832 × 468，FFmpeg 擷取尺寸跟隨畫布。

### 3. 平行直播側錄池、安全停止順序與 VOD 禮讓續傳
- **平行直播側錄池（最多 3 場並發）**：每場錄影存放於 `downloads/<日期_安全標題_stream_key 摘要>/` 專屬資料夾；同一 `stream_key` 中斷重錄時重用該資料夾，並以 `.vtpulse_live_stream` 標記供刪除功能精準識別。側錄使用 `--hls-use-mpegts` 抗斷電；同時自動優雅暫停正在下載的 VOD（完整保留 `.part`／`.ytdl` 斷點檔），待所有直播側錄結束歸零後自動喚醒 VOD 續傳。舊版根目錄與 `video_downloads/` 中已登記的側錄仍維持可讀取。
- **手動停止安全收尾順序（嚴禁先刪暫存檔）**：
  1. 標記 `user_stopped = True`，抓取 Windows 子孫程序 PID 樹，發送 `q\n`＋`CTRL_BREAK_EVENT` 等待最多 5 秒，再以 `taskkill /F /T` 清除任何殘留孤兒 `yt-dlp`／`ffmpeg`。
  2. 掃描 `.mkv`、`.ts`、`.mp4`、`.mkv.part`、`.ts.part`、`.mp4.part`：只要 **大於 512 KB** 且通過 `ffprobe` 有效視／音訊串流驗證，立即無損轉正為 `.mkv`（`.mp4.part` 經 `FFmpeg -c copy` 封裝為可拖曳 `.mkv`），清除殘留 `.ytdl`，並自動呼叫 `_register_stream_file_to_library()` 歸入本機直播庫。
  3. 僅在確認無任何大於 512 KB 有效檔案時，才清理 0 位元組空檔並輸出中性提示 `⏹ 已手動停止直播側錄（尚未寫入有效影音內容）。`（絕不誤報紅字 `[錯誤]` 或 `[失敗]`）。

### 4. 進行中直播分段下載「雙層防呆鎖」與插件操作
- **前端鎖（插件）**：透過 `GET_PAGE_LIVE_STATUS`（含 `scripting` 免重整備援）偵測直播狀態；直播中保留插件快捷鍵、IN / OUT 清單暫存與僅整場側錄的直接下載按鈕，鎖定區間下載按鈕並顯示「`🔒 直播中鎖定區間下載（關台轉檔後自動解鎖）`」。快捷鍵為 `Alt+I / O` 設定 IN / OUT（只暫存於插件；編輯時更新該段）、`Alt+A` 加入多段清單、`Alt+M` 循環設定 IN → OUT 並自動加入清單、`Alt+Shift+M` 開啟文字備註標記列。
- **後端鎖（橋接＋核心）**：`local_bridge.py`（回傳 HTTP `400`）與 `bot.py`（拋出 `LiveRangeBlockedError`）在啟動 `yt-dlp --download-sections` 前直接攔截。
- **彈窗連續貼上與停止面板**：彈窗網址欄預設留空（空值自動抓目前作用中分頁；手動貼上送出後自動清空並聚焦方便連續輸入，支援 `Enter` 送出）；頂部整合即時停止面板支援依 `stream_key` 精準停止單場直播或全部停止。

### 5. 看台區段標記、側錄分段校正與剪裁防呆
- `Alt+Shift+M` 標記列維持單點備註標記；區段 IN 保留備註並記錄建立時間，直播 Out 將 `{start_sec, end_sec, note}` 傳入主程式候選清單，同時合併備份至該網址的插件多段清單。主程式未連線時仍保留插件備份並提示；VOD Out 維持區間下載請求。
- 待匯入區段標記保存 IN／OUT 建立時間。載入已登記的 `live_record` 側錄分段時，依 `recorded_at` 與實際片長將直播牆上時間校正為分段相對秒數，並保留屬於其他分段的標記。
- Qt 與 Tk 剪裁視窗會把起訖與播放位置限制在目前影片片長內；原標記超出分段時顯示四語提醒，避免播放器定位至片尾外。

### 6. 「🔒 僅本機模式」保護範圍（誠實邊界）
- 開啟後透過行程級環境變數 `VTCLIP_LOCAL_ONLY_PRIVACY=1` 與各模組守門，攔截 Gemini API、非 `localhost`/`127.0.0.1` 的遠端 OpenAI 端點（以 `urlsplit` 解析 `hostname` 完全比對）、Ollama `:cloud`/`-cloud` 代理模型、Google 試算表讀取與 Webhook 回寫、以及啟動自動同步模型清單。
- **已知邊界（不可過度宣稱）**：無法在 Python 層攔截使用者自行啟用的外部自訂指令、`trust_remote_code=True` 模型程式碼自行連網、或本機 Ollama 伺服器內部轉送雲端之行為。

### 7. 不可破壞的資料格式約定與維護備註
- **切片檔名前綴**：`01_(HHMMSS-HHMMSS)標題.mp4`（多段一條龍附 `_seg01`／`_seg02`）為 `_CLIP_TS_RANGE_RE` 還原時間軸與增量補抓的關鍵格式。
- **局部下載偏移**：`.info.json` 內的 `_range_offset_sec` 供彈幕、字幕、熱力圖與 NLE 匯出共用同一偏移基準。
- **敏感檔案（分享專案時務必排除）**：`config.json`、`custom_asr_models.json`（含 `hf_token`）、`sheet_profiles.json`（含 Webhook 網址與密鑰）、`sheet_batch_state.json`、`browser_extension/bridge_config.json`、`.gemini_api_key`、`.env`、`cookies.txt`、`streamer_memory.json`、`search_index.db`、專屬瀏覽器登入設定檔、`cache/`、`downloads/`、`clips/`、`video_downloads/`、`image_downloads/`、`vocal_separated/`。
- **長期維護備註**：
  - Python 3.9 已達官方支援終點（EOL），且 **`yt-dlp` 自 2025.10.22 起最低需要 Python 3.10**；部署時務必使用獨立封裝版 `yt-dlp.exe`（內嵌新版 Python，不受 `.venv` Python 3.9 限制，本機路徑為 `D:\yt-dlp\yt-dlp.EXE`），不可依賴 `.venv` 內的 pip 版 `yt-dlp`。
  - 已全面移除標準庫 `audioop` 依賴（改由 `media_ops.compute_pcm16_rms()` 以 NumPy／標準庫 `array('h')` 計算），原生相容 Python 3.13+。

### 8. 拖曳連選與素材畫面重置（2026-12-17）
- `ui_theme.enable_drag_multi_select()` 提供 Treeview／Listbox 共用左鍵拖曳範圍選取，門檻 5 px，Ctrl 拖曳採加選；單擊、雙擊與表頭操作仍交由 Tk 原生事件。
- 已掛載清單：分頁 1 候選精華與多段區間；分頁 4 下載佇列／下載歷史；分頁 5 圖片下載歷史；字幕工作清單；人聲分離音軌；表格批次；關鍵字結果；本機直播庫直播、候選切片及關聯分段；專名詞庫（保留資料夾名稱欄拖曳重排）；標籤編輯（保留核取欄單擊切換）；批次任務，以及主播記憶正負向詞庫 Listbox。
- 下載佇列僅拖曳最左側順序欄排序，其他欄位可拖曳連選；直播庫直播清單內拖曳連選，拖入左側分類樹才搬移分類。直播庫資料夾樹與主播選擇 Listbox 是單一選擇器，維持 browse；標籤分類階層管理也維持單選，方便選定一個節點後執行階層操作。
- 分頁 1「清空影片與清單」只卸載畫面狀態，流程執行中會攔截；先解除舊場草稿綁定，不呼叫草稿儲存、不刪除檔案，也不停止直播側錄池、下載佇列或插件橋接。
- 新增 `ui.clear_loaded_media`、`ui.clear_loaded_media_busy`、`log.loaded_media_cleared`、`ui.queue_drag_hint` 四語 Key；四份語系各 **671 個 Key** 且完全對齊。加入 Treeview／Listbox 拖曳範圍、Ctrl 加選、點擊門檻及保留雙擊回呼測試，以及安全重置離線測試。
- 2026-12-17 驗證：全專案 **39 支 Python 編譯通過**；回歸 **132 / 132**、GUI **68 / 68**（含四語像素防裁切）、`pre_release_check.py` PASS；驗證前後 `cache/ui_crash.log` 雜湊一致。

### 9. 本機直播庫拖曳、確認文案與磁碟同步（2026-12-17）
- 共用 Treeview／Listbox 拖曳選取在拖曳釋放時攔截 Tk 原生 release，避免原生選取流程覆寫連選結果；直播清單僅在游標進入左側分類樹時切換為搬移模式，放開仍保留連選範圍。
- 刪除確認按鈕改用明確語系 Key，區分「確認刪除」與「僅移除紀錄」，避免字面「確認」被反向翻譯誤配為登入測試；按鈕可隨語系更新。
- 直播庫重新整理及視窗重新取得焦點時重掃磁碟；已登記側錄僅保留存在的分段，所有原片／分段、標記資料夾及精華均消失時清除失效設定登記。外部匯入影片仍保留離線提示。
- 新增 2 個四語 Key，四語主程式語系各 **673 個 Key** 且完全對齊；離線回歸新增拖曳分流、刪除按鈕多語與磁碟失效清理案例。
- 2026-12-17 驗證：全專案 **39 支 Python 編譯通過**；回歸 **135 / 135**、GUI **68 / 68**（含四語像素防裁切）、`pre_release_check.py` PASS；驗證前後 `cache/ui_crash.log` 雜湊一致。

### 10. 分類資料夾多選、批次刪除與拖曳階層操作（2026-12-17）
- 「管理分類資料夾」與本機直播庫左側分類樹均使用 extended 多選，支援 Ctrl 單筆加減選、Shift 範圍選取、Ctrl+A、拖曳連選及 Delete 批次刪除；內建「全部直播／未分類」節點會由操作索引過濾，不會被刪除或搬移。
- 從已選自建資料夾列起拖會搬移／排序全部已選資料夾；從未選列、空白區或按 Ctrl／Shift 起拖則連選。目標資料夾以列中央表示移入，上下邊緣表示同層排序，空白區表示拉至頂層；循環搬移會拒絕。右側直播清單拖入左側分類仍維持原有歸類流程。
- 左側分類樹多選篩選採聯集；選取「全部直播」即顯示全部，並可與「未分類」或自建分類合併篩選。批次刪除使用獨立四語確認 Key，分類刪除只調整設定與直播映射，不刪除實體檔案。
- 新增 17 個四語 Key，主程式語系各 **690 個 Key** 且完全對齊；回歸新增多選過濾、批次刪除、拖曳搬移／循環防護、聯集篩選及原有直播拖曳歸類測試。
- 2026-12-17 驗證：全專案 **39 支 Python 編譯通過**；回歸 **142 / 142**、GUI **68 / 68**（含四語像素防裁切）、`pre_release_check.py` PASS；四語各 **690 個 Key** 完全對齊，`cache/ui_crash.log` 雜湊未變。

### 11. 清空素材與啟動草稿還原防護（2026-12-17）
- 分頁 1「清空影片與清單」會立即清空 `cache/clips_drafts.json` 的 `last_vod_key` 啟動還原指標並寫回 `config.json`；只解除自動還原，不刪除原片，也不覆寫各場 `drafts` 草稿內容。
- 啟動還原先檢查草稿 `video_path`：只有欄位明確非空且本機檔案不存在時才略過還原並清除 `last_vod_key`；免載原片的純網址草稿 `video_path` 為空，不會被誤判。聊天室／字幕伴隨檔若單獨失效，只清除失效欄位並保留其餘草稿。
- GUI 煙霧測試的標籤管理視窗需要直播資料夾上下文；測試以固定資料夾名建立該情境，避免無載入直播時產品依設計提示並返回，卻被誤報為視窗建立失敗。
- 2026-12-17 驗證：回歸 **142 / 142**、GUI **68 / 68**（四語像素防裁切全數通過）、`pre_release_check.py` PASS；`cache/ui_crash.log` 驗證前後雜湊一致。


### 12. 空降微調快捷同步與分析音檔輸出影像（2026-12-18）
- 新增受 `X-Clipper-Token` 保護的 `POST /api/cloud_trim_point`；Chrome 播放頁 `Alt+I / Alt+O` 會在 1 秒內嘗試同步至已開啟且影片 ID 相符的空降微調視窗，未同步時仍寫入插件原有 `chrome.storage.local` 草稿。橋接回寫 Tk 欄位透過 `after(0, ...)`，OUT 不大於 IN 時拒絕套用。
- 空降微調支援 `HH:MM:SS`、`MM:SS`、秒數和 3–6 位數字簡碼；Enter 套用、Esc 關閉，並預設放在工作區右上方。
- `media_ops.has_video_stream()` 以純音訊副檔名快速排除，其他容器用 FFprobe 排除封面軌。Step 2 有來源網址而本機僅有分析音檔時改走遠端影像區段下載；純本機音檔仍走音訊切片。
- 本次離線驗證：插件語法／JSON 檢查通過，插件回歸 10 項通過；Python 編譯通過。完整回歸及 GUI 測試在受限環境遭本機 loopback socket（WinError 10013）與暫存目錄原子替換 ACL 阻擋，GUI 為 61 項通過、8 項失敗；釋出自檢 PASS。
- 此項為第一階段交接時的待辦；後續完成紀錄見第 13 節。


### 13. 候選精華單頁審核與彈窗延後顯示（2026-12-18）
- 本機橋接新增受 Token 驗證的 `/api/seek_next` 短輪詢與 `/api/seek_ack`。插件以 YouTube／Twitch／Bilibili／X 的正規化影片識別碼尋找既有分頁，`content.js` 直接設定播放器時間並播放；主程式最多等候 780 ms，成功 ACK 不另開分頁，逾時或無匹配分頁才用瀏覽器開啟時間連結。伺服器停止 Event 會喚醒 ACK 等待與輪詢。
- 空降微調視窗重用同一個 Toplevel 與控制項；切換前先驗證、保存目前 IN／OUT，再更新候選編號、標題、時間和片長。新增四語上一段／下一段按鈕，保留視窗位置與 Chrome 焦點。
- `ui_theme.install_toplevel_auto_prepare()` 在主程式啟動時為所有後續 Toplevel 安裝延後顯示：建構時立即 withdraw，idle 階段一次套用主題／i18n、量測、幾何定位後才 deiconify。已明確設定幾何的工具提示與空降視窗保留自訂位置；`_fit_dialog_to_content()` 支援隱藏狀態下完成最終定位後顯示。
- 本輪完成的一般本機權限驗證：主程式 locale 四語各 **695 個 Key**、插件 i18n 四語各 **168 個 Key**；回歸 **146 / 146**、GUI **68 / 68**（四語像素防裁切全通過）、插件 **11 / 11**；全專案編譯及 `pre_release_check.py` PASS。`cache/ui_crash.log` 前後 SHA-256 相同。

### 14. 實機問題修正：空降翻譯、彈窗置中、關閉焦點與音檔草稿（2026-12-18）
- 空降微調快捷提示及上一段／下一段使用 dotted i18n key，呼叫端改用 `t()`，避免 `tr_text()` 將 key 原樣顯示；四語逐 key 驗證翻譯值不等於原始 key。另將過長的副歌補救辨識設定說明改成四語精簡翻譯，避免設定視窗裁切。
- 一般 `Toplevel` 不再因呼叫端曾設尺寸便跳過置中；隱藏期間套用樣式／i18n、量測後相對可見父視窗置中，否則置中於螢幕工作區。空降視窗仍以自訂 geometry 放在工作區右上且 `transient("")`、置頂；插件時間標記仍固定網頁右上。
- 空降視窗操作與同步期間不抬升主視窗；套用、取消、Esc 或關閉後才短暫置頂並恢復主視窗前景，隨即解除置頂。
- 草稿路徑原已把存在的 `.mp3` 視為有效檔案；實際缺口是主視窗關閉流程未主動保存，且載入本機來源時未回填原網址。現在關閉／完全結束前保存候選草稿，存在的本機音訊檔照常還原影片路徑、候選區間及來源網址；只有記錄路徑不存在才清除自動還原指標。
- 最終驗證：主程式 locale 四語各 **695 個 Key** 且完全對齊；插件語法與 **185 份 JSON**（含逐行 JSON 的 live chat）通過；插件回歸 **11 / 11**、Python 編譯 **39 支**、回歸 **149 / 149**、GUI **68 / 68**（含四語像素防裁切）、`pre_release_check.py` PASS。驗證前後 `cache/ui_crash.log` SHA-256 均為 `056EADC9CCB927F3CD4139DE2CC477E424F0C87943DB9781E0D6F35A8C0BACFE`。

### 15. 系統設定全內容置中、既有瀏覽器前景移交與空降單次顯示（2026-12-18）
- 系統設定移除固定最大高度；建構及翻譯完成後量測第 1 至第 5 區與底部按鈕的真實需求尺寸。內容可容納時完整展開；超出工作區時才夾限並保留捲動，最後相對可見父視窗或工作區置中後一次顯示。
- 插件命中既有影片分頁時先 `tabs.update(..., {active:true})`，再以 `windows.update(..., {focused:true})` 聚焦所屬視窗；不設定 `state:"normal"`，避免最大化視窗被還原。ACK 附帶 `tab_title` 與 `window_focused`。主程式在送出命令前呼叫標準庫 Win32 `AllowSetForegroundWindow(ASFW_ANY)`，收到命中 ACK 後按分頁標題尋找 Chrome／Edge 視窗，僅最小化時 `SW_RESTORE`，再 `SetForegroundWindow`。空降視窗仍維持置頂；只有關閉後主程式才回前景。
- 自管顯示的系統設定與空降微調視窗標記 `_vtp_manual_show`，略過共用 idle hook 的二次定位／顯示。空降視窗移除重複手動 `withdraw()`；可見時切換候選只更新內容，隱藏或最小化才重新顯示。Treeview 僅有一個 `<Double-1>` 綁定。
- 本輪一般本機權限驗證：插件回歸 **12 / 12**、Python 編譯 **39 支**、回歸 **152 / 152**、GUI **68 / 68**、`pre_release_check.py` PASS；185 份 JSON 及插件 JS 語法通過。`cache/ui_crash.log` 驗證前後 SHA-256 一致。

### 16. 空降微調視窗延後到瀏覽器前景後單次現身（2026-12-18）
- 首次開啟時先保持 Toplevel 隱藏，完成 transient、置頂、標題列主題／圖示、元件、單次 i18n、單次 idle 量測與單次右上角 geometry；等待插件 ACK 及 Chrome／Edge 前景移交（或開啟備援網址）後才執行唯一一次 `deiconify()`。
- `_fit_dialog_to_content(position="top_right")` 在同一次量測中直接算出最終右上 geometry，避免先置中再覆寫位置。DWM 標題列套色不再額外呼叫 `update_idletasks()`。移除顯示後重設 transient／topmost 的延遲 timer；自管視窗的共用 idle 與 Map 掛鉤不會重複顯示、定位或套樣式。
- 已開啟視窗若可見，雙擊或切換候選只更新欄位並跳轉瀏覽器；隱藏／最小化時才在瀏覽器移交完成後恢復顯示。候選 Treeview 的雙擊只有一個事件綁定。
- 新增離線事件順序回歸，逐項記錄 transient、置頂、樣式／圖示、i18n、量測、geometry、瀏覽器移交及唯一顯示的先後，並確認顯示後沒有二次重繪設定。
- 本輪驗證：主程式四語各 **698 個 Key** 且完全對齊；插件 **12 / 12**、全專案 Python 編譯 **39 支**、回歸 **162 / 162**、GUI **68 / 68**（四語防裁切全通過）、`pre_release_check.py` PASS；插件 JavaScript 語法與本機 JSON／JSONL 格式檢查通過。`cache/ui_crash.log` 前後 SHA-256 相同。

### 17. 高 DPI 彈窗與 Whisper CUDA 執行期回退（2026-12-19）
- `_fit_dialog_to_content()` 和共用 Toplevel idle prepare 依 Windows 工作區夾限至約 90% 寬、85% 高並置中；內容超出時允許視窗縮放。可捲動區使用 Canvas／Scrollbar，滑鼠滾輪只在游標進入區域時綁定，離開或銷毀時解除。空降微調視窗保留 `_vtp_manual_show`、`show=False`、`position="top_right"`、`transient("")` 與置頂自管流程。
- AI 模型後端與 API Key 視窗使用固定 footer 與可捲動內容；模型偵測結果只更新視窗候選狀態，不在偵測階段寫入設定。未儲存時關閉會提供儲存、放棄或返回選項。
- 系統設定新增 `whisper_device`：`auto`（預設）、`cuda`、`cpu`；舊版 `config.json` 缺少欄位時仍採 `auto`。CPU 模式跳過 CUDA 偵測；Windows 在偵測前註冊現存 NVIDIA wheel DLL 目錄並檢查 `cublas64_12.dll`。停用值 `CUDA_VISIBLE_DEVICES` 視為無可見 CUDA。
- faster-whisper CUDA 執行期錯誤偵測涵蓋模型建構、轉錄呼叫與 generator 消耗；只對 CUDA／cuBLAS／cuDNN DLL 載入錯誤清除快取、將本次工作裝置狀態鎖定 CPU int8、記錄四語訊息並重試原區段。一般例外不自動改以 CPU 重跑。此功能不要求在主 `.venv` 安裝額外 CUDA 套件。
- 四語新增 AI 設定、Whisper 裝置與 CUDA 回退 Key；新增離線 CUDA fallback 與按鈕可視區檢查。
- 最終驗證：主程式四語各 **711 個 Key** 且完全對齊；全專案 Python 編譯 **39 支**、回歸 **170 / 170**、GUI **80 / 80**、`pre_release_check.py` PASS；`config.json` 未變更，`cache/ui_crash.log` SHA-256 前後一致。

### 18. Whisper NVIDIA GPU 一鍵隔離安裝（2026-12-19）
- 優先掃描已安裝 CTranslate2 Windows `.dll`／`.pyd` 內嵌的 CUDA／cuDNN DLL 名稱，再以版本規則回退：CTranslate2 `<4.0` 對應 CUDA 11／cuDNN 8；`4.0–4.4` 對應 CUDA 12／cuDNN 8；`>=4.5` 的 4.x 對應 CUDA 12／cuDNN 9。主 `.venv` 的 CTranslate2 **4.9.1** 二進位參照 `cublas64_12.dll`，所附 `cudnn64_9.dll` shim 參照 cuDNN 9 元件（含 `cudnn_ops64_9.dll`、`cudnn_cnn64_9.dll`、`cudnn_adv64_9.dll`、`cudnn_graph64_9.dll`）。未來若二進位參照 CUDA 13，會依參照名稱動態對應 `cu13`。
- 優先掛載 `bin/cuda_runtime/nvidia/*/bin`，再掛載現有 `site-packages/nvidia/*/bin`；保留 `os.add_dll_directory()` handles 並更新行程 PATH。執行期狀態會尊重 `CUDA_VISIBLE_DEVICES`，核對所需 DLL 是否存在且可載入。
- 由介面按需以 `sys.executable -m pip` 將 cuBLAS、cuDNN、CUDA Runtime 與 NVJitLink wheel 安裝到 `bin/cuda_runtime/`，不碰主 `.venv`；Windows 子程序隱藏視窗。安裝完成後清除 Whisper 模型快取並即時刷新狀態。僅本機模式會在啟動子程序前拒絕下載。
- 啟動引導只在偵測到 NVIDIA、缺少執行期 DLL、裝置不是 CPU、未啟用僅本機模式且使用者未停用提醒時出現；測試可用 `VTPULSE_SKIP_CUDA_RUNTIME_PROMPT=1` 或 `VTPULSE_TEST_MODE=1` 跳過。分頁 3 與系統設定可隨時查看狀態並一鍵補裝。
- `bin/cuda_runtime/` 已加入 `.gitignore` 與釋出排除清單。NVIDIA wheel 屬專有授權且下載量較大，目錄不隨原始碼或釋出包散佈；授權資訊已補入第三方授權文件。
- 最近驗證：CTranslate2 **4.9.1**；主程式四語各 **730 個 Key** 且對齊；Python 編譯 **39 支**、回歸 **180 / 180**、GUI **92 / 92**、瀏覽器插件 **12 / 12**、`pre_release_check.py` PASS。未執行實際 pip 下載；`config.json` 未變更。本次受限權限下初次 GUI smoke 造成 `cache/ui_crash.log` 新增 loopback 權限拒絕與輸出編碼例外；以正常本機權限重跑 GUI smoke 已通過。

### 19. Cohere 詞級時間戳相依與單段字幕修復（2026-12-20）
- 根因：內建 Cohere worker 呼叫 Transformers `align_word_timestamps()`，此方法需要隔離環境內的 `torchaudio`；舊安裝流程未安裝／檢查它，而 worker 將對齊例外吞掉並輸出覆蓋整段音訊的單一 cue。
- 安裝／修復流程只在 `bin/cohere_transcribe/.venv` 安裝與 Torch 相容的 `torchaudio`，已就緒檢查也納入此依賴。選用 Cohere 時若缺少時間戳套件會開啟既有一鍵安裝／修復視窗，並在狀態中清楚顯示缺項。
- 內建 worker 每次執行前會同步為主程式目前版本；不再吞掉時間戳對齊例外。若辨識有文字但沒有任何詞級時間戳，就回報失敗並讓既有主程式自動退回 Whisper，避免錯誤地宣告成功並輸出整段單 cue。錯誤訊息、修復標題及依賴狀態已同步四語。
- **CUDA 版本對齊與補裝保護（H1）**：補裝前先探測 `bin/cohere_transcribe/.venv` 既有 `torch` 版本（如 `2.6.0+cu124`），若已有 `+cuXXX` 則鎖定原版本並優先使用 `--index-url https://download.pytorch.org/whl/<cuXXX>` 搭配 `--extra-index-url https://pypi.org/simple` 補裝同版 `torchaudio`，絕不洗成 CPU 版；全新安裝改依 `_has_visible_nvidia_hardware()` 判定（與主環境 `cublas64_12.dll` 脫鉤），並為 `whisper_engine.py` 子程序統一注入 `PYTHONUTF8=1` 與 `PYTHONIOENCODING=utf-8`。
- 2026-12-20 驗證：主程式四語各 **733 個 Key** 100% 對齊；全專案 Python 編譯 **39 支**、插件語法／JSON 與 **12 / 12** 測試通過、回歸 **182 / 182**、GUI 煙霧 **92 / 92**（四語像素防裁切全通過）、`pre_release_check.py` PASS；`config.json` 與 `cache/ui_crash.log` 雜湊前後一致，未修改本機 `bin/cohere_transcribe/.venv`。

### 20. 第二波跨環境防呆加固（H2～H5＋M1～M3，2026-12-20）
- **H2 移除 `audioop`**：全專案正式 `.py` 零 `import audioop`，由 `media_ops.compute_pcm16_rms()`（優先 NumPy、無 NumPy 退回標準庫 `array('h')`）提供與 `audioop.rms(chunk, 2)` 等價計算，支援 Python 3.13+；`00_Windows Launch Tool.bat` 補上無 `winget` 且缺 FFmpeg／yt-dlp 時的非阻斷警告。
- **H3 FFmpeg 硬體編碼失敗自動回退**：`media_ops.cut_clip_lossless()` 改擷取 FFmpeg stderr（UTF-8），當 `h264_nvenc`／`h264_amf`／`h264_qsv` 失敗時記錄四語警告並自動改用 CPU `libx264` 重試，同批次切片透過 `encoder_state` 避免後續段落重複撞牆。
- **H4 全子程序 UTF-8 保護**：`whisper_engine.py`、`vocal_separator.py`、`custom_asr.py` 統一注入 `PYTHONUTF8=1` 與 `PYTHONIOENCODING=utf-8`，`probe_separator_env()` 改保留 `probe_error`。
- **H5 `audio_separator` GPU 異常自動回退 CPU**：內建 worker 在 `load_model()`／`separate()` 遇 CUDA／ONNX GPU 載入或執行期異常時自動停用 GPU provider 並切換 CPU 重試。
- **M1～M3 加固**：`custom_asr.py` 執行 NeMo 前自動同步 `nemo_worker.py`、HF／NeMo 安裝改依可見 NVIDIA 硬體挑選 CUDA 或 CPU PyTorch、補強套件存在檢查與無時間戳降級警告；`bot.check_runtime_dependencies()` 針對 `.venv` 舊 `yt-dlp` 與缺少 Deno／Node.js 發出四語非阻斷提醒；`converter._atomic_write_text()` 新增 4 次 × 50ms 鎖檔重試；`song_detector.py`／`media_ops.py` 補上例外警告日誌；`whisper_engine.py` 遇非 CUDA Windows DLL 載入失敗附帶 VC++ 2015–2022 Redistributable 提示。
- 2026-12-20 第二波驗證：主程式四語各 **737 個 Key** 100% 對齊；全專案 Python 編譯 **39 支**、插件 **12 / 12**、回歸 **186 / 186**、GUI 煙霧 **92 / 92**、`pre_release_check.py` PASS；`config.json` 與 `cache/ui_crash.log` 雜湊前後一致。

### 21. 階段一：環境健檢／首次啟動精靈 ＋ API Key 與試算表白話測試（2026-12-20）
- **視覺化環境健檢／首次啟動精靈（`env_check.py`）**：沿用 `_fit_dialog_to_content()` 與 `create_scrollable_frame()`（固定底部 footer＋中段可捲動內容區＋`<Enter>`／`<Leave>`／`<Destroy>` 滾輪綁定），開啟後於背景執行緒非阻塞掃描 10 項必備與選配元件（Python、`yt-dlp` 獨立版／`.venv` 舊版／缺失、`FFmpeg`/`FFprobe`、JS Runtime、FFmpeg 硬體編碼器、NVIDIA GPU／Whisper CUDA、`PySide6`、`rust_core`、隔離 AI 後端、AI 與試算表設定摘要），並提供去敏感化診斷報告複製（嚴格遮罩金鑰、Token、Webhook ID 與本機帳號路徑）與安全輔助操作。於 `config.json` 新增向後相容欄位 `env_check_dismissed`，首次啟動僅在任一必備項缺失（❌）時自動彈出一次；系統設定底部亦提供「🩺 環境健檢」入口。
- **新手無痛安裝補強（`env_check.py`）**：
  - `refresh_windows_process_path()` 透過標準庫 `winreg` 即時重讀 `HKLM`／`HKCU` 註冊表 `Path` 並納入 WinGet Links，合併去重寫回行程 `PATH`（保留既有 `.venv\Scripts` 高優先順序）；每次掃描／重新掃描或 WinGet 安裝完成後自動重讀並清除舊探測快取，免重開主程式即刻生效。
  - `download_standalone_yt_dlp()` 支援官方 GitHub Releases 單鍵下載獨立版 `yt-dlp.exe` 至 `bin/yt-dlp.exe`（嚴守僅本機模式攔截、驗證檔案大小與 Windows PE 標頭 `b"MZ"`、比對官方 `SHA2-256SUMS` 並以 `os.replace()` 原子替換，失敗立即刪除 `.tmp` 且提供手動下載頁退路）。
- **API Key 白話連線測試（`llm_client.test_llm_connection()`＋`converter.py`）**：於「AI 模型後端與 API Key 設定」新增「🔌 測試連線」按鈕，直接讀取當下表單欄位發送零 token 成本探測（絕不提前呼叫 `_save_config()`），嚴格遵守「🔒 僅本機模式」攔截，輸出四語白話分類（成功耗時、僅本機攔截、未填金鑰、401/403 權限錯、429 額度不足、404 端點／模型不存在、Ollama 連線被拒、網路逾時／DNS／SSL），並全程遮罩金鑰。
- **試算表唯讀白話連線測試（`sheet_sync.test_sheet_connection()`＋`ui_sheet_batch.py`）**：於表單批次設定列新增「🔌 測試連線」按鈕，純唯讀（`doGet`／公開匯出）探測目前欄位設定且不覆寫設定檔或試算表，嚴格遵守「🔒 僅本機模式」攔截與密鑰遮罩，白話分類涵蓋成功（含可讀取列數）、網址格式錯、401/403 權限拒、密鑰錯、找不到工作表頁籤與網路逾時。
- 2026-12-20 階段一＋補強驗證：主程式四語各 **860 個 Key** 100% 對齊；全專案 Python 編譯 **40 支**、回歸 **191 / 191**、GUI 煙霧 **104 / 104**（四語像素防裁切全通過）、`pre_release_check.py` PASS、`git diff --check` 通過；`config.json` 與 `cache/ui_crash.log` 雜湊前後一致。

### 22. 階段二：獨立零依賴 VTPulse MCP 伺服器（`vtpulse_mcp_server.py`，2026-12-20）
- **零依賴 stdio JSON-RPC 2.0 伺服器**：僅用 Python 3.9+ 標準庫實作，強制 UTF-8 stdio（`stdout` 僅輸出單行 JSON-RPC，診斷日誌全導向 `stderr`），支援 `initialize`、`notifications/initialized`（靜默零輸出）、`ping`、`tools/list`、`tools/call` 與標準 JSON-RPC 錯誤碼（`-32700`／`-32600`／`-32601`／`-32602`）。
- **本機橋接安全對接**：主機強制寫死 `127.0.0.1`，動態重讀 `browser_extension/bridge_config.json`（支援 `--config`／`VTPULSE_BRIDGE_CONFIG` 覆寫供測試注入），夾帶 `X-Clipper-Token` 並於所有回應與錯誤輸出嚴格遮罩 Token；未改動 `local_bridge.py`、主程式 GUI 與語系檔。
- **白名單工具與防提示詞注入護欄**：對接 `vtpulse_status`、`vtpulse_send_url`、`vtpulse_send_range`、`vtpulse_send_urls_batch`（上限 50 筆）、`vtpulse_add_marker`（全部嚴格驗證公開 `http(s)://`，拒絕 `file://`／內網 IP／控制字元），以及**預設停用**的 `vtpulse_stop`（僅顯式指定 `--allow-stop` 或 `VTPULSE_MCP_ALLOW_STOP=1` 時開放，且強制單一明確 `stream_key`、拒絕 `all` 與萬用字元）。
- **誠實隱私邊界**：MCP 伺服器只連線至本機 `127.0.0.1` 且絕不傳送金鑰／Token 給外部 AI；但工具回傳給雲端 AI 用戶端（如 Claude Desktop）的直播狀態與標題資訊，仍會由該用戶端送往對應 AI 供應商處理。
- 2026-12-20 階段二驗證：全專案 Python 編譯 **41 支**、回歸 **192 / 192**（含真實子程序 UTF-8 stdio 測試）、GUI 煙霧 **104 / 104**、`pre_release_check.py` PASS、`git diff --check` 通過；`config.json` 與 `cache/ui_crash.log` 雜湊前後一致。

### 23. 階段三：精簡系統設定並收整 MCP 工具至「進階／選用整合（MCP）」子視窗（2026-12-20）
- **精簡「系統設定」主視窗（`AppSettingsDialog`）**：移出原本直接暴露的 MCP JSON-RPC 連線設定與測試區塊，避免新手開啟系統設定看到技術欄位；於底部按鈕列與「🩺 環境健檢」同級新增低調入口 **「🧪 進階選用（MCP）」**。
- **獨立「進階／選用整合（MCP）」子視窗（`AdvancedMcpDialog`）**：沿用 `_fit_dialog_to_content()` 與 `create_scrollable_frame()`（固定底部 footer＋可捲動內容區＋動態滾輪綁定），頂部標註「選配進階功能，一般使用者可略過」；內分 **區塊 A（VTPulse MCP 伺服器）**（強制將 `pythonw.exe` 轉為 `python.exe` 並補齊 `cwd`；自動偵測並總覽 3 大本機 AI 用戶端：**Claude Desktop**（Windows 依序偵測 2026 MSIX `%LOCALAPPDATA%\Claude-Data\claude_*\`、舊版 MSIX `Packages\Claude_*\`（略過 `.user-data-left.*`）與標準 `%APPDATA%\Claude\`）、**Google Antigravity**（優先 `~/.gemini/config/mcp_config.json`，次之舊版 `~/.gemini/antigravity/mcp_config.json`）與 **ChatGPT Desktop／Codex**（`$CODEX_HOME/config.toml` 或 `~/.codex/config.toml`，以純 Python 3.9 標準庫安全讀寫 TOML、不依賴 `tomllib`）；提供 **⚡ 一鍵連結全部已偵測到的 AI**／**🗑️ 一鍵全部移除**（未安裝者自動略過、自動建立 `.vtpulse.bak` 備份、完整保留其他 MCP 伺服器與註解、原檔損壞時絕不覆蓋、原子替換），下方保留單一目標選擇／寫入／移除、`--allow-stop` 預設關閉勾選框與無 Token 範本預覽／複製，附誠實隱私邊界說明）與 **區塊 B（外部 MCP 用戶端連線測試・實驗性）**（完整承接既有 `mcp_client.py` HTTP/SSE／Stdio 測試與 `config.json` 向後相容儲存）。
- 2026-12-20 階段三＋三家 AI 一鍵全連驗證：主程式四語各 **925 個 Key** 100% 對齊；全專案 Python 編譯 **41 支**、回歸 **197 / 197**、GUI 煙霧 **116 / 116**（四語像素防裁切與 800×600 低解析度夾限全通過）、`pre_release_check.py` PASS、`git diff --check` 通過；`config.json` 與 `cache/ui_crash.log` 雜湊前後一致。
