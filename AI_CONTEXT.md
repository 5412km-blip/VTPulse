# VTPulse 專案現況與協作規範（供協作 AI 快速上手）

> **最後更新**：2026-12-24
> **專案路徑**：`D:\vtuber_clipper\`
> **品牌名稱**：**VTPulse**（向後相容既有 `downloads/`、`clips/`、`cache/`、`config.json` 路徑與結構）
> **目標平台**：Windows 10 / 11（已實機驗證；`macOS`／`Linux` 啟動腳本屬未實機測試之參考檔）
> **主虛擬環境**：`.venv\Scripts\python.exe`／`pythonw.exe`（本機目前為 Python 3.9.9；專案執行期已相容 3.9–3.13，建議新環境安裝 3.11）
> **專案地圖索引**：[PROJECT_MAP.md](PROJECT_MAP.md)（由 `scripts/gen_project_map.py` 自動生成，快速檢索目錄樹與模組職責）
> **歷史變更與驗證流水帳**：已獨立移至 [CHANGELOG.md](CHANGELOG.md)。

---

## 一、硬性開發規範（含設計理由）

1. **Python 3.9.9 語法相容（過渡期約束）**：
   - 因本機主 `.venv` 目前仍為 Python 3.9.9，程式碼暫維持 3.9 相容語法（如使用 `from __future__ import annotations`、暫不用 `match/case`）；其中 `X | None` 寫法僅限型別註解位置（且檔案須含 `from __future__ import annotations`），執行期如 `isinstance()` 或型別別名賦值仍須使用 `Optional`／`Union`。此為過渡期約束，待後續本機 `.venv` 升級至 Python 3.11 後即可解除（專案已移除 `audioop` 依賴，執行期已相容 3.9–3.13）。
   - **理由**：避免在本機現行 `.venv` 執行或回歸測試時發生語法錯誤，同時保持未來平滑升級至 3.11+ 的彈性。
2. **主 `.venv` 套件邊界（量化準則）**：
   - 凡涉及 GPU／CUDA／PyTorch／ONNX Runtime／模型權重、需原生編譯或單一套件相依體積超過約 50 MB 者，一律走 `bin/<tool>/.venv` 隔離環境；輕量純 Python 套件則須經使用者明確確認後方可評估加入主 `.venv`。
   - **理由**：防止重型 AI 框架與 CUDA 依賴汙染主環境、引發 DLL／版本衝突或膨脹基礎安裝體積。
3. **UI 穩定性與彈窗管理**：
   - 不任意更動主畫面既有按鈕位置與核心功能語意，並維持主清單既有的無勾選框拖曳連選與快捷鍵選取方式（標籤編輯核取欄等既定互動除外）；修復錯字、高 DPI 裁切與明確可用性缺陷不在此限。維持清單快捷鍵（`Ctrl+A`、`Delete`、`BackSpace`、`Ctrl+Z`、`F2`）。
   - **理由**：保護長期使用者的肌肉記憶與操作流暢度，同時不阻礙實質可用性與高 DPI 缺陷修復。
   - 所有新增或修改之一般彈窗統一呼叫 `_fit_dialog_to_content()`（並透過 `ui_theme.center_window_on_parent()` 置中）。
   - **理由**：避免 Windows 高 DPI 或四語文案長度變化造成視窗裁切或左上角閃現。
   - **獨立置頂預覽視窗例外（嚴格限定範圍）**：不可呼叫 `grab_set()` 與必須呼叫 `dlg.transient("")`（搭配 `_vtp_manual_show` 且操作回呼不觸發 `self.lift()`／`self.focus_force()`），**僅適用於**浮在外部瀏覽器之上的獨立置頂預覽視窗（例如空降微調視窗 `_open_cloud_clip_trim_dialog`），不得泛化套用至一般模態確認對話框；所有例外視窗皆須有對應自動化測試覆蓋。
   - **理由**：解除與主視窗的 Windows owner 綁定，確保視窗堆疊維持「空降預覽視窗 > 瀏覽器網頁 > VTP 主視窗」，不搶奪或遮擋瀏覽器播放頁。
4. **執行緒安全與子行程規範**：
   - 所有背景執行緒與本機橋接請求嚴禁直接讀寫 Tkinter 變數或元件，一律於主執行緒先取純 Python 值，回寫介面必須透過 `after(0, ...)`（主視窗 `withdraw()` 隱藏於系統匣期間亦不可報錯）。
   - **理由**：Tkinter 非執行緒安全，跨執行緒直碰元件會導致間歇性閃退或死鎖。
   - Windows 所有 `subprocess` 呼叫一律帶入 `CREATE_NO_WINDOW`（`0x08000000`）且禁用 `shell=True`（直播側錄另帶 `CREATE_NEW_PROCESS_GROUP`），並須通過 `tests/test_regression.py` 之 `CREATE_NO_WINDOW` 規範檢查。
   - **理由**：避免桌面端閃現主控台黑窗與防範命令注入風險。
5. **直播側錄安全停止順序**：
   - 手動停止直播側錄時，必須先標記 `user_stopped = True`、向子程序樹發送優雅中斷（`q\n`／`CTRL_BREAK_EVENT`，等待最多 5 秒）再清理殘留行程，接著掃描並以 `ffprobe` 驗證大於 512 KB 的有效檔案無損轉正為 `.mkv` 並歸庫；**嚴禁在檢查與轉正前先刪暫存檔**。
   - **理由**：確保使用者手動停止長場側錄時，已錄製的珍貴影音片段能完整封裝留存而不遺失。
6. **本機橋接與「🔒 僅本機模式」安全邊界**：
   - `local_bridge.py` 僅綁定 `127.0.0.1`，嚴格驗證 `Host`（防 DNS rebinding）與 `X-Clipper-Token`。
   - **理由**：防止區域網路或惡意網頁跨站操控本機下載與錄影流程。
   - 「🔒 僅本機模式」透過 `VTCLIP_LOCAL_ONLY_PRIVACY=1` 攔截 Gemini、非 `localhost`/`127.0.0.1` 的遠端 OpenAI 端點、Ollama `:cloud`/`-cloud`、Google 試算表與開機自動同步；同時必須誠實揭露已知邊界（無法在 Python 層攔截使用者外部自訂指令、`trust_remote_code=True` 模型自行連網或本機 Ollama 內部轉送雲端）。
   - **理由**：明確界定隱私承諾與實際防護範圍，避免誤導使用者。
7. **四國語言與文案規範**：
   - 繁中預設文案、日誌、錯誤提示與文件一律使用**台灣繁體中文（zh-TW）與全形中文標點**。
   - 新增介面文字、狀態欄、模式欄與進度列必須同步補齊 `locales/{zh-TW,en,ja,ko}.json` 四份語系檔；狀態與模式一律採**整詞精確語系 Key**（禁止子字串拆字拼接），4 個 VTuber 舉例 Key（`VTUBER_PRESERVE_ORIGINAL_KEYS`）維持原文白名單。所有改動須通過 `tests/test_regression.py` 對應檢查（四語鍵值對齊檢查、`tr_log()`／`tr_text()` AST 冪等檢查、防疊字與防偽日文檢查）。
   - **理由**：確保四語切換一致無殘字，並以自動化測試把關而非仰賴人工記憶。
8. **不可破壞的資料格式與敏感檔排除約定**：
   - 切片檔名前綴 `01_(HHMMSS-HHMMSS)標題.mp4`（多段一條龍附 `_seg01`／`_seg02`）為 `_CLIP_TS_RANGE_RE` 還原時間軸與增量補抓的相容契約；`.info.json` 內的 `_range_offset_sec` 供彈幕、字幕、熱力圖與 NLE 匯出共用同一偏移基準。
   - **理由**：維持跨版本讀取既有素材與草稿的向後相容性。
   - 嚴禁修改或提交本機個人設定與敏感檔（`config.json`、`custom_asr_models.json`、`sheet_profiles.json`、`sheet_batch_state.json`、`browser_extension/bridge_config.json`、`.gemini_api_key`、`.env`、`cookies.txt`、`streamer_memory.json`、`search_index.db`、`cache/`、`downloads/`、`clips/` 等）。
   - **理由**：防止個人憑證、API Key、Webhook 密鑰與本機工作資料外洩或被測試汙染。
9. **側錄檔絕對保護（防資料遺失）**：
   - 分頁 1 一般下載、補下載原片、一條龍或關聯下載完整 VOD 時，**一律嚴禁刪除、清空或覆寫既有側錄檔（`*_live_*.mkv` 與已登記分段）及側錄子資料夾**；同資料夾輸出檔名須自動加上不覆蓋的唯一後綴（如 `_vod` 或遞增序號），原片、側錄檔與多段區間檔完整並存並歸併於同一張直播庫卡片。
   - **理由**：長場側錄不可重來，任何下載流程皆不得波及。
10. **本機直播庫永久刪除邊界**：
   - 永久刪除僅限 `downloads/`、`clips/` 根目錄之**直屬受管子資料夾**（`_is_safe_managed_subdir()`），絕不刪除根目錄本身，也不整夾刪除外部匯入影片所在資料夾；兩場直播意外共用同一子資料夾時，僅刪除屬於被選場次的檔案（登記分段與同主檔名伴隨檔），不整夾 `rmtree`；外部影片的切片資料夾刪除同樣須通過受管子資料夾檢查。
   - 刪除失敗（`PermissionError` 等）須以可捲動彈窗列出殘留路徑，嚴禁靜默吞錯。
   - **理由**：防止標題相近、共用資料夾或外部路徑造成誤刪他場資料。
11. **對外連線與標頭安全**：
   - 所有由橋接或網頁內容取得的網址，連線前須通過 `local_bridge._is_valid_bridge_url_resolved()`（字面 IP 加 DNS 解析後內網／迴圈／link-local／保留／CGNAT 檢查），並以 `open_public_url()`／`_SafePublicRedirectHandler` 逐次檢查重導向；`referer`／`user_agent` 傳給 `yt-dlp` 前須移除控制字元並以 `--referer=<值>`／`--user-agent=<值>` 傳遞。誠實邊界：`yt-dlp` 自身下載階段的重導向由其內部處理，無法於 Python 層逐跳檢查。
   - `bin/streamlink/` 與其他 `bin/` 隔離目錄一律排除於 Git 與釋出 ZIP。
   - **理由**：降低 SSRF、DNS 重綁定與標頭注入風險。

---

## 二、三級驗證流程（依改動範圍分級執行）

驗收標準一律以**實際執行對應測試腳本全數通過（0 失敗）與自動對齊檢查為準**，不寫死會隨迭代變動的檔案數、語系 Key 數或測試總數。

- **L1（純文件／註解修改）**：
  - `D:\vtuber_clipper\.venv\Scripts\python.exe D:\vtuber_clipper\scripts\pre_release_check.py`
  - `git diff --check`（若 `git` 未加入 `PATH`，則使用 `"C:\Program Files\Git\cmd\git.exe" diff --check`）
- **L2（後端／工具／邏輯修改，未動 UI 與語系）**：
  - 對受影響 `.py` 執行 `D:\vtuber_clipper\.venv\Scripts\python.exe -m py_compile <files>`
  - `D:\vtuber_clipper\.venv\Scripts\python.exe D:\vtuber_clipper\tests\test_regression.py`
  - `D:\vtuber_clipper\.venv\Scripts\python.exe D:\vtuber_clipper\scripts\pre_release_check.py`
  - 若有動到 `browser_extension/`，加跑 `node --check`（4 支 `.js`）、JSON 解析驗證與 `node D:\vtuber_clipper\tests\test_browser_extension.js`
  - 若該次修改新增或變更了任何使用者可見字串／`tr_log()` 日誌片語，則升級走 L3
- **L3（動到 UI、四語語系、本機橋接或發版前總檢）**：
  - 全專案 `.py` 執行 `D:\vtuber_clipper\.venv\Scripts\python.exe -m py_compile`
  - `D:\vtuber_clipper\.venv\Scripts\python.exe D:\vtuber_clipper\tests\test_regression.py`
  - `D:\vtuber_clipper\.venv\Scripts\python.exe D:\vtuber_clipper\tests\test_gui_smoke.py`
  - `D:\vtuber_clipper\.venv\Scripts\python.exe D:\vtuber_clipper\scripts\pre_release_check.py`
  - 比對驗證前後 `cache/ui_crash.log` 雜湊一致（若雜湊不一致，須檢視新增內容確認是否為測試預期輸出，確認無未捕獲異常）
  - **注意**：上述測試腳本**不可並行執行**，避免共用設定檔、本機橋接埠或暫存目錄產生讀寫競態。
- **額外條件**：若動到 `rust_core/`，另執行 `cd D:\vtuber_clipper\rust_core && maturin develop --release`（或 `cargo build --release`）。

---

## 三、介面架構與五大主分頁（由左到右）

主程式為 Tkinter（`ttk`）桌面應用，採自研主題引擎 [ui_theme.py](ui_theme.py)，提供 6 套四字對齊現代主題（`明亮清新`、`沉穩黑曜`、`焦糖奶霜`、`森野大地`、`湛藍海霧`、`暮紫星塵`）與頂部工具列（系統設定、🧩 瀏覽器插件管理、本機直播庫、表格批次、關鍵字搜尋、主題切換、🌐 四語切換、`🔒 僅本機模式`），支援 Windows 系統匣背景運行（`windows_tray.py`）、單一實例 Mutex 與 `VTPulse.exe`（`vtpulse://` 協定喚醒）。

1. **🎬 直播精華剪輯**：網址載入／免載原片／多段 IN-OUT 區間管理、拆歌模式（預設上鎖防誤觸）、平行直播側錄池（預設 3 場，可於系統設定調整 1～10 場並發＋單路畫質分級＋錯峰啟動＋VOD 禮讓續傳）、Step 1 熱點預篩（Rust 加速／音訊補點／歌回聲學偵測）→ Step 2 AI 精華分析 → 無損或精準重編碼切片、試聽微調（`trim_qt.py`／`ui_trim_tk.py`／獨立置頂瀏覽器空降預覽）、NLE 時間軸匯出（FCPXML／EDL／XML）。
2. **🎙️ 人聲 / 背景分離**（`ui_vocal_sep.py` + `vocal_separator.py`）：隔離環境 `bin/audio_separator/`（RoFormer／HTDemucs），支援 OBS 多音軌自動偵測、單軌分離與無損全抽。
3. **📝 影片轉 SRT 字幕**（`whisper_engine.py` + `lyrics_aligner.py` + `custom_asr.py`）：支援 `faster-whisper`（CUDA／CPU）、`Const-me DirectCompute`、`whisper.cpp`、`openai-whisper`、隔離環境 `Cohere Transcribe 2` 與自訂 ASR；來源語言首項為 `自動偵測`；支援歌詞強制對齊、多語 AI 翻譯與專名詞庫挑選。
4. **📥 全平台純下載影片**：多平台 VOD／清單／頻道背景佇列、拖曳排序、中斷續傳與防重複檢查。
5. **🖼️ 圖片 / GIF 下載**：多網址批次圖片／GIF 抓取與社群貼文媒體擷取。

---

## 四、核心檔案索引

| 模組／路徑 | 職責 |
| --- | --- |
| `converter.py` | 主視窗 `ClipperApp`、啟動優先載入 `ui_language`、五大分頁排版、工作排程、平行直播側錄池、任務語言鎖定、空降預覽、設定讀寫與全域例外捕捉 |
| `i18n.py` / `locales/*.json` | 四語管理（`t()`、`tr_text()`、`tr_log()` 具冪等快取與防疊字保護）、四語主語系檔與 `runtime_phrases.json` 執行期片語庫 |
| `env_check.py` | 視覺化環境健檢／首次啟動精靈、10 項元件非阻塞掃描、Windows `PATH` 即時重讀、`bin/yt-dlp.exe` 與隔離版 `bin/streamlink/`（Twitch 側錄去廣告）官方單鍵下載與 SHA-256 驗證、去敏感化診斷報告 |
| `version.py` | 單一來源版號（`APP_VERSION`）、唯讀 GitHub Releases 更新檢查（經 `open_public_url()` 安全連線、濾除 `draft`/`prerelease`）、24 小時冷卻與略過版本判定（`should_auto_check_update`／`should_notify_update`） |
| `live_scheduler.py` / `ui_event_planner.py` | 預約直播側錄排程引擎（YouTube 待機室輕量直讀、分級輪詢、🚩 接力企劃批次匯入與滑動重疊交接監控、`cache/live_schedules.json` 原子持久化、Windows `ES_SYSTEM_REQUIRED` 防休眠）與「📅 企劃與預約排程」獨立視窗 |
| `vtpulse_mcp_server.py` | 獨立零依賴 MCP stdio JSON-RPC 2.0 伺服器（強制僅連 `127.0.0.1`、Token 遮罩、白名單工具（含唯讀 `vtpulse_get_highlights`，標題與摘要已清除控制字元並截斷）與預設停用 `vtpulse_stop`） |
| `bot.py` | `yt-dlp` 下載核心、`DownloadCancelToken`（子孫程序樹優雅停止＋VOD 禮讓）、`LiveRangeBlockedError`、`.part` 封裝轉正與熱點預篩 |
| `local_bridge.py` / `browser_extension/` | 僅綁 `127.0.0.1` 之本機 HTTP JSON 橋接（含 `Host` 與 `X-Clipper-Token` 驗證）與 Chrome／Edge Manifest V3 插件（四語 `_locales`、進行中直播雙層防呆鎖、看台標記與既有分頁跳轉） |
| `auth_cdp.py` | Chrome／Edge 專屬登入視窗與 CDP Cookie 讀取（暫存於使用者 `%TEMP%`，用完即刪） |
| `media_ops.py` | FFmpeg／FFprobe 媒體操作、`stream_key` 正規化、同場歸庫、無損合併、多音軌分軌與 `compute_pcm16_rms()`（無 `audioop` 依賴） |
| `whisper_engine.py` / `lyrics_aligner.py` / `custom_asr*.py` | 多引擎 ASR、依 CTranslate2 二進位動態對應 CUDA/cuDNN 與 `bin/cuda_runtime/` 隔離安裝、Cohere 隔離呼叫、歌詞對齊與自訂 ASR |
| `vocal_separator.py` / `ui_vocal_sep.py` | 人聲／背景分離核心與 UI（隔離執行、GPU 異常自動回退 CPU） |
| `llm_client.py` / `song_detector.py` | Gemini／OpenAI 相容／Ollama 客戶端、四語精華分析、API Key 白話連線測試、歌回聲學偵測與雙截圖歌詞補救 |
| `ui_vod_library.py` / `ui_tags_groups.py` / `models.py` | 本機直播庫（切片＋關聯分段）、分類資料夾多選拖曳階層操作、標籤防重複歸併與資料模型 |
| `ui_sheet_batch.py` / `sheet_sync.py` | 試算表批次排程、Apps Script 私人讀寫、唯讀白話連線測試、空降預覽連結與整詞狀態／模式對應 |
| `ui_glossary.py` / `streamer_memory.py` / `ui_keyword_search.py` / `keyword_search.py` | 專名詞庫、主播剪輯記憶與 SQLite FTS 跨場關鍵字搜尋（預覽套用與候選去重） |
| `trim_qt.py` / `ui_trim_tk.py` / `trim_shortcuts.py` | PySide6 硬體加速與 Tkinter 備援剪裁試聽視窗與快捷鍵 |
| `ui_dialogs.py` / `ui_theme.py` / `windows_tray.py` | 系統設定、進階 MCP 子視窗（三家 AI 一鍵連結／移除）、六套主題、延後顯示與系統匣 |
| `nle_export.py` / `duplicate_guard.py` / `public_extractors.py` / `mcp_client.py` | NLE 匯出、重複媒體防護、公開社群解析與外部 MCP 測試 |
| `scripts/pre_release_check.py` / `tests/*` | 開源釋出前防洩漏自檢與乾淨 ZIP 打包、回歸測試、GUI 煙霧壓測與瀏覽器插件離線測試 |
| `LICENSE` / `THIRD_PARTY_LICENSES.md` / `bin/README.md` | MIT 授權檔、第三方授權清單與 `bin/` 選配二進位分離指引 |

---

## 五、長期維護備註

- **`yt-dlp` 獨立執行檔優先**：`yt-dlp` 自 2025.10.22 起最低需要 Python 3.10+；Windows 部署與執行務必使用獨立封裝版 `yt-dlp.exe`（內嵌新版 Python，不受 `.venv` Python 3.9 限制），不可依賴 `.venv` 內的 pip 版 `yt-dlp`。
- **相容性已解耦**：已全面移除標準庫 `audioop` 依賴，核心程式碼可在 Python 3.9–3.13 正常執行；待本機 `.venv` 升級至 Python 3.11 後，可依規劃解除第 1 條的 3.9 語法過渡期約束。

## 🤝 連動多視角企劃

企劃與預約排程的「連動多視角」分頁可管理主、副視角與個別側錄策略。時間差定義為副視角片內時間減主視角片內時間，優先使用單點校準，其次使用開播或開錄 UTC。副視角可依主視角精華區間及前後緩衝集中下載。素材、collab_manifest.json 與多軌 FCPXML 集中於 downloads/collabs/<安全企劃名稱>/。主視角需指定本機素材，才能匯出時間軸。
