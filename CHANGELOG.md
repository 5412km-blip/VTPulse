# VTPulse 變更與驗證紀錄（CHANGELOG）

> 本檔案收錄自 `AI_CONTEXT.md` 拆分移出的各時期功能演進、問題修復與驗證流水帳。
> **注意**：各筆紀錄中載明之 `.py` 檔案數、四語語系 Key 數、JSON 數與測試通過筆數皆為**當時數據**，僅供歷史追溯，不作為現行驗收門檻；現行開發規範與分級驗證流程請見 [AI_CONTEXT.md](AI_CONTEXT.md)。

---

## 2026-12-28

### 本週異動封盤、靜默略過收斂與全站邊界強化

- **字幕翻譯守門、滑動前文視窗與局部補翻強化（`whisper_engine.py`、`converter.py`）**：
  - 第 2 輪保守逐句／微批直譯重試補上備援模型與主模型異常日誌，避免靜默吞錯；`retranslate_residual_srt_file()` 回傳字典透傳 `retried_batches`、`recovered_count`、`conservative_recovered_count`。
  - 修正分頁 3 多語同時輸出與語者分軌（`split`）時局部補翻錯開最後一檔的問題，新增 `untranslated_srts`／`untranslated_srt` 精準追蹤殘留目標檔，並在補翻完成後即時更新清單列狀態與刷新 `srt_tree`；統一 `converter.py` 設定持久化處改用 `_resolve_asr_lang_code()`。
- **分頁 4 搬家至分頁 1 與下載歷史同步強化（`media_ops.py`、`converter.py`）**：
  - 搬家完成後自動自原分頁 4 下載歷史移除並同步直播庫索引；`_finish_generic_move_to_tab1()` 補齊伴隨檔搬移錯誤（`error:...`）明確警告日誌與摘要，`_is_generic_path_downloading()` 納入 `"下載中..."` 與 `"已暫停"` 狀態防誤搬。
- **Win32 原生 `WM_DROPFILES` 拖放防護與邊界提示（`ui_theme.py`、`converter.py`）**：
  - `_poll_drop_queue()` 於 `window.after(0, ...)` 排程失敗時安全放回佇列並通知 `on_error`，防止靜默丟包；`collect_droppable_paths()` 將未展開子資料夾計入 `skipped`；分頁 1 多檔拖入與分頁 4／5 拖放改給出明確日誌提示。
- **櫻霧粉霞主題、空降微調亮燈置頂與瀏覽器外掛降級提示（`ui_theme.py`、`converter.py`、`browser_extension/popup.js`、`browser_extension/i18n.js`）**：
  - `style_tk_widget_tree()` 更新 `tk.Canvas` 底色時動態納入全體主題 `bg`／`card` 色碼（補齊櫻霧粉霞 `#fdf5f7` 與明亮清新 `#f8fafc`），修正切至深色主題殘留粉紅底塊問題。
  - 空降微調視窗「📌 亮燈置頂」改為先確認 `attributes("-topmost", ...)` 成功再翻轉狀態與同步燈號，並透過 `refresh_theme`／`refresh_i18n` 與 `_vtp_i18n_skip` 確保跨主題／跨語系零狀態分裂；外掛 `refreshStatus()` 退回 `bridge.ping` 時於置頂任務卡顯示明確降級提示。

---

## 2026-12-26

### 全專案深度體檢修補、MCP 擴充、免 AI 純熱點總覽條與 Qt 剪裁自訂快捷鍵

- **免 AI 純熱點自動降級與全片熱點總覽條互動選段（`converter.py`、`models.py`）**：未設定 AI API Key 或處於「🔒 僅本機模式」且無本機 Ollama／LM Studio 時，Step 1 自動以 `build_hotspot_only_clips()` 產出熱點候選片段；全片熱點總覽條支援滑鼠點擊與拖曳直接建立剪裁區間並連動預覽，分頁 3 新增專名詞庫群組覆寫選單與多段進度條強化。
- **Qt 剪裁自訂快捷鍵、預覽影格保護與雙剪裁器對齊（`trim_qt.py`、`ui_trim_tk.py`、`converter.py`）**：Qt6 獨立剪裁視窗補齊自訂快捷鍵對話框、關閉彈窗後防黑屏影格刷新、`jump_start` 正確跳至 `start_sec`、`Esc` 安全停播關閉，以及取消關閉時仍透過 `result.json` 持久化異動鍵位；Tkinter 剪裁備援補齊「還原預設」四語按鈕、`_fit_dialog_to_content()` 自適應與保留精準／無損切片提示。
- **MCP 伺服器擴充至 13 支白名單工具與契約修補（`vtpulse_mcp_server.py`、`local_bridge.py`、`converter.py`、`env_check.py`）**：新增常剪主播別名管理（`vtpulse_list_channels`／`vtpulse_save_channel`）、頻道探測（`vtpulse_probe_channel`）、預約排程（`vtpulse_schedule_live`，省略畫質改用系統預設值並於僅本機模式回報 `local_only_warning`）、本機直播庫唯讀摘要（`vtpulse_list_library`）與環境健檢／白名單官方元件安裝（`vtpulse_check_env`／`vtpulse_install_env_component`）；修補 `_get_bridge_highlights_snapshot()` 改讀 `HighlightClip.start_time`/`end_time` 並以 `format_clip_summary()` 產出摘要。
- **四語 ASR 統一管線、SSRF 補洞、僅本機模式與連動／快捷鍵收斂（`whisper_engine.py`、`media_ops.py`、`local_bridge.py`、`env_check.py`、`collab_ui.py`、`bot.py`、`ui_sheet_batch.py`、`ui_theme.py`、`scripts/pre_release_check.py`）**：
  - 抽出共用四語解析 `_resolve_asr_engine_key()`／`_resolve_asr_lang_code()` 修復英／日／韓介面下 10 處 ASR 引擎與語言查表失效，並將分頁 1 `media_ops.transcribe_with_whisper()` 統一委派至 `whisper_engine.transcribe_media_to_segments()`（完整支援 `custom:*`、GGML 參數、PyAV 19 墊片與 `local_files_only=True`）。
  - 橋接 `preflight_video_download_url()` 與 `/api/send_url`、`/api/send_range`（含 `thumbnail_url`）、`/api/send_urls_batch` 全面升級為 `_is_valid_bridge_url_resolved()` 防 DNS 解析私網 IP 繞過；環境健檢精靈補上 WinGet 安裝僅本機攔截並修正 `_check_update()` 屬性名；補齊 Windows 4 處 `subprocess.Popen` 之 `CREATE_NO_WINDOW` 與發版自檢排除 `bin/`、`dist/`、`cache/`。
  - 補齊 `_snapshot_pipeline_params()` 背景執行緒快照、`download_vod_assets()` 直播畫質傳遞、移除 CUDA 安裝尾部重複執行緒；修補連動多視角「自動粗對齊」與「切換主視角」偏移量優先序、開錄 `live_quality` 傳遞與 `record_utc` 偏移重算，並統一各主要清單 `Ctrl+A`／`<Delete>`／`<BackSpace>` 與彈窗 `transient`／`grab_set`／固定底列規範。

---

## 2026-12-24

### 背景更新檢查、直播排程與連動多視角企劃

- **啟動背景靜默檢查更新與新手友善更新引導（`version.py`、`converter.py`、`ui_dialogs.py`、`env_check.py`）**：新增啟動後延遲 2.5 秒背景檢查、24 小時冷卻、略過版本與自動檢查設定，過濾 Draft／Pre-release 並遵守僅本機模式。新增 `AppUpdateDialog` 固定底列更新引導，提供更新摘要、保留資料庫的四步覆蓋教學與開啟程式資料夾入口。
- **彈性平行直播側錄池、預約側錄排程引擎與 Windows 防休眠（`live_scheduler.py`、`ui_event_planner.py`、`bot.py`、`media_ops.py`、`ui_dialogs.py`、`converter.py`）**：並發上限可調整為 1～10 場，預設 3 場。支援五級單路畫質、2.5 秒錯峰啟動與開錄 UTC 時間戳。新增預約排程、待機室與頻道時間窗分級輪詢、YouTube 待機室直讀及 Windows 防休眠。
- **🚩 接力企劃自動化模式（`live_scheduler.py`、`ui_event_planner.py`、`converter.py`）**：支援批次抽取網址、探測並依開播時間排序，透過滑動重疊交接監控提前追蹤下一棒。錄製完成後依企劃分類並加上棒次前綴，保留同場歸併。
- **🤝 連動多視角企劃與多軌 FCPXML 匯出（`collab_workflow.py`、`collab_ui.py`、`nle_export.py`、`ui_vod_library.py`）**：支援主副視角混合側錄與精華下載，優先使用單點校準，亦可依開播／開錄 UTC 粗對齊。時間差定義為副視角時間減主視角時間。精華集中於 `downloads/collabs/<安全企劃名稱>/`，包含 `collab_manifest.json` 與 `.vtpulse_collab_dir`，並可匯出多軌 FCPXML。
- **驗證紀錄**：`APP_VERSION` 維持 `1.0.0`，四語各 1,215 個 Key。提供的當時驗證數據為 Python 編譯 48 支、回歸 262 / 262、GUI 129 / 129、連動測試 7 / 7、連動 GUI 與釋出自檢通過。上述完整 L3 數據尚待本輪獨立核實。

### 安全複查修補、刪除邊界加固、MCP 清洗、文件同步與測試設定隔離修正
- **`bin/streamlink/` 排除規則補齊（`.gitignore`、`scripts/pre_release_check.py`、`bin/README.md`、`README.md`）**：將 `bin/streamlink/` 整個子樹納入 Git 忽略與釋出 ZIP 排除清單（`FORBIDDEN_DIR_PREFIXES`），避免環境健檢下載的可攜式執行檔與相依檔案誤進版控或發行包。
- **SSRF DNS 解析後檢查與 `bot.py` 標頭縱深防禦（`local_bridge.py`、`bot.py`）**：新增 `_host_resolves_to_disallowed_ip()`、`_is_valid_bridge_url_resolved()` 與 `open_public_url()`，於連線前及 `_SafePublicRedirectHandler` 每次重導向前驗證解析後 IP 不落於私有／迴圈／link-local／保留／CGNAT 網段，並將 `bot.py` 5 處裸 `urlopen` 統一收斂至 `open_public_url()`；`referer`／`user_agent` 傳給 `yt-dlp` 前再次移除控制字元並改用 `--referer=<值>`／`--user-agent=<值>` 傳遞。
- **本機直播庫刪除邊界加固（`ui_vod_library.py`）**：共用同一 `downloads/` 子資料夾時僅刪除被選場次所屬影片與同主檔名伴隨檔、絕不整夾誤刪他場；外部影片永久刪除流程刪除 `clip_dir` 前強制通過 `_is_safe_managed_subdir()` 檢查。
- **MCP 輸出清洗與授權／文件同步（`vtpulse_mcp_server.py`、`THIRD_PARTY_LICENSES.md`、`AI_CONTEXT.md`、`PROGRAM_GUIDE.md`、`README.md`）**：`vtpulse_get_highlights` 回傳標題（200 字）、摘要（500 字）與項目數（200 筆）皆移除控制字元並截斷；`THIRD_PARTY_LICENSES.md` 補上 SponsorBlock（CC BY-NC-SA 4.0）授權說明；三份核心文件統一 Python 相容版本為 3.9–3.13（建議 3.11）並補齊 Streamlink、SponsorBlock、插件權限隱私與硬性規範。
- **回歸與 GUI 煙霧測試本機設定隔離修正（`tests/test_regression.py`、`tests/test_gui_smoke.py`）**：修補 `test_regression.py` 實例化 `ClipperApp()` 時漏 patch `write_bridge_pairing_config` 導致覆寫本機 `bridge_config.json` 的缺口；`test_gui_smoke.py` 改為將 `CONFIG_PATH` 完整隔離至 `TemporaryDirectory`、修正 `_save_config` 攔截名稱並移除 `finally` 無條件覆寫真實設定檔，徹底消除本機設定與配對檔汙染。
- **當時驗證數據**：全專案 Python 編譯 40 支、回歸 245 / 245、GUI 煙霧 126 / 126、`pre_release_check.py` PASS、`git diff --check` 通過；`config.json`、`browser_extension/bridge_config.json` 與 `cache/ui_crash.log` 驗證前後 SHA-256 雜湊 100% 一致。

### 直播庫防覆寫與徹底清理、全專案彈窗防擠出、Twitch 去廣告側錄與章節標記、剪裁預覽防連點
- **本機直播庫開啟資料夾（`ui_vod_library.py`）**：主清單工具列與關聯分段右鍵選單支援透過 `explorer /select,` 直接開啟素材、精華與分段資料夾並精準選取檔案。
- **側錄檔保護與同場歸併修復（`bot.py`、`converter.py`、`media_ops.py`、`ui_vod_library.py`）**：修復「先直播側錄 → 結束後一條龍」重複建卡，並建立側錄檔保護與不覆蓋唯一輸出檔名機制，確保下載完整原片或補載原片時絕不覆寫或刪除既有 `*_live_*.mkv`，原片、側錄檔與多段區間檔完整並存並歸併於同一張直播庫卡片。
- **剪裁預覽防連點與單實例喚醒（`converter.py`、`ui_keyword_search.py`、`trim_qt.py`）**：候選清單與關鍵字搜尋剪裁預覽補上啟動鎖、600ms 去抖動、單實例前景喚醒與即時載入回饋，避免連點重複開啟多個預覽視窗。
- **全專案彈窗「固定底列優先 ＋ 長內容可捲動」總體檢（`ui_theme.py`、`ui_vod_library.py`、`ui_dialogs.py`、`converter.py`、`env_check.py`、`ui_tags_groups.py`、`ui_glossary.py`、`ui_sheet_batch.py`、`ui_keyword_search.py`、`ui_trim_tk.py`）**：強化工作區高度夾限（88% 高、92% 寬）與 20+ 彈窗固定底列佈局，包含多筆長路徑「第二次確認永久刪除」等動態視窗全面改為可捲動清單，確保按鈕永不被擠出可視區。
- **Twitch 免費帳號去廣告側錄、MKV 章節標記與 SponsorBlock（`bot.py`、`env_check.py`、`ui_dialogs.py`、`converter.py`、`THIRD_PARTY_LICENSES.md`）**：隔離整合 `bin/streamlink/` ＋ FFmpeg 無損 `.mkv.part` 管線（支援優雅停止轉正、版本自適應旗標與開錄失敗無縫退回 `yt-dlp`）、環境健檢官方單鍵下載（含 SHA-256 驗證、防 Zip Slip 與僅本機模式攔截）、精準影片時間碼追蹤與無損 MKV 廣告跳接章節寫入（同步輸出 `_ad_cuts.txt`），以及系統設定選配 YouTube VOD SponsorBlock 開關。
- **永久刪除徹底清理與媒體存在狀態即時同步（`ui_vod_library.py`、`media_ops.py`、`converter.py`、`bot.py`、`keyword_search.py`）**：永久刪除整場直播時連同所有分段受管目錄、`.live_chat.json` 與關聯 `clips/` 一併清理並同步清除草稿與搜尋索引（遇 `PermissionError` 明確回報殘留路徑、不靜默吞錯），並修正 0 位元組空彈幕檔不誤判為已存在；程式內刪除或外部檔案總管刪除後，透過 `<FocusIn>` 去抖動與分頁切換即時同步直播庫、分頁 1、分頁 4 影片歷史及分頁 5 圖片／GIF 歷史與預覽區。
- **當時驗證數據**：主程式四語各 1,045 個 Key 對齊；全專案 Python 編譯 40 支、回歸 238 / 238、GUI 煙霧 126 / 126、`pre_release_check.py` PASS、`git diff --check` 通過；`cache/ui_crash.log` 與 `config.json` 驗證前後 SHA-256 雜湊完全一致。

---

## 2026-12-23

### 系統設定防呆、內嵌影片／封面下載、右鍵精簡與 Twitch 頭像／Logo 過濾修復
- **系統設定變更偵測與全面關閉防呆（`ui_dialogs.py`、`ui_sheet_batch.py`、`ui_tags_groups.py`、`ui_trim_tk.py`、`ui_theme.py`、`converter.py`）**：系統設定實作 Dirty State（未修改時儲存鍵鎖定、有異動亮起、改回原值再鎖定）與未儲存關閉確認防呆，並統一各設定與管理視窗關閉防護流程。
- **內嵌影片偵測與單頁解除右鍵鎖（`browser_extension/`、`local_bridge.py`、`converter.py`、`bot.py`）**：支援跨框架 DOM 與 `webRequest` 網路串流嗅探（HLS/DASH/MP4）與防盜鏈標頭透傳，Popup 新增內嵌媒體候選清單與單頁解除右鍵封鎖按鈕，並攔截誤對頭像／靜態圖片發起的影片下載。
- **影片封面下載分支（`browser_extension/`、`local_bridge.py`、`converter.py`、`bot.py`）**：新增右鍵與 Popup「下載影片封面」動作，採三層解析（YouTube 高畫質推導 → DOM/Meta 封面驗證 → `yt-dlp --dump-single-json` 備援）銜接圖片下載佇列並嚴格防 SSRF。
- **右鍵選單前綴精簡（`browser_extension/i18n.js`）**：四語右鍵子選單移除重複的 `VTPulse:` 前綴，維持簡潔辨識度。
- **直播一條龍狀態修復（`converter.py`）**：修正直播一條龍／橋接狀態單一真實來源，避免誤顯示分頁 1 殘留舊檔名。
- **Twitch 高畫質頭像、側邊欄排除與通用紫色 Logo 過濾（`bot.py`、`browser_extension/background.js`、`browser_extension/content.js`、`browser_extension/popup.js`）**：支援穿透開台紅框遮罩與自動升格頭像（`600x600` → `300x300`）；`content.js` 頻道頁頭像偵測排除左側追隨欄（`side-nav`）其他實況主頭像並鎖定主區塊；全鏈路加入 Twitch 通用紫色 Logo 黑名單過濾（`ttv-static-metadata`、`twitch_logo` 等），下載封面時改以 `yt-dlp` 真實縮圖或直播預覽圖（`previews-ttv/live_user_<channel>-1920x1080.jpg`）為準，頭像只接受 `jtv_user_pictures/...profile_image...`，並防止一般頁面抓取誤存 `*.jpg` 假圖。
- **yt-dlp UTF-8 編碼修復與直播防誤判（`bot.py`）**：`yt-dlp` 下載指令統一帶入 `--encoding utf-8`，並確保 Twitch 頻道直播側錄絕不被改寫為頭像圖片及補強靜態圖片偽 MKV 串流攔截。
- **當時驗證數據**：全專案 Python 編譯 40 支、插件 4 支 `.js` 與 11 份 JSON 語法驗證及插件回歸 24 / 24、Python 回歸 226 / 226、GUI 煙霧 121 / 121、`pre_release_check.py` PASS、`git diff --check` 通過；`cache/ui_crash.log` 與 `config.json` 驗證前後 SHA-256 雜湊完全一致。

---

## 2026-12-20

### 程式碼審查 #01–#48 修補與封盤
- **審查總覽**：完成全專案多階段程式碼審查封盤，累計 48 項（嚴重度分布：HIGH 5 項、MEDIUM 36 項、LOW 7 項），共修補 46 項（HIGH 5／MEDIUM 36／LOW 5）；`#03`（停止回傳契約）與 `#07`（標記浮點參數邊界）經上下游原始碼核對判定已有防護、標記不修。全程維持 Python 3.9 語法下限與最小侵入原則。
- **橋接（`local_bridge.py`、`converter.py`）**：為 HTTP Handler 補上 socket 逾時與連線異常回收，7 處 500 回應改回固定四語文案並遮罩日誌敏感資訊；修正 `/api/send_urls_batch` 全敗狀態碼、`request_seek` 鎖內讀取與 Windows 同埠防互踩；移除背景執行緒直觸 `_sheet_window.winfo_exists()` 並為直播探測補上短期 TTL 快取（`#01`、`#02`、`#04`–`#06`、`#08`、`#09`）。
- **MCP（`vtpulse_mcp_server.py`、`ui_dialogs.py`）**：本機橋接請求改用 `ProxyHandler({})` 繞過系統代理、`vtpulse_stop` 封鎖 `"vod"` 批次停止保留字、數值解析補抓 `OverflowError`；修正 Codex TOML 解析讓 `[[...]]` 陣列錶標頭正確切斷區段邊界，避免更新或移除時誤刪後續設定（`#10`–`#12`、`#19`）。
- **環境健檢與認證（`env_check.py`、`auth_cdp.py`）**：補強診斷報告敏感鍵值遮罩、下載目錄建立異常時還原 UI 與 WinGet 防連點鎖；本機 CDP 探測改繞過系統代理，無頭瀏覽器輪詢納入 `try...finally` 並補 `wait` 回收，逾時與 TTL 改用 `time.monotonic()`（`#13`–`#18`）。
- **下載與側錄（`bot.py`、`converter.py`）**：補強直播側錄公開重試路徑手動停止時之 `.mkv.part` 轉正保護、多段直播攔截與子行程串流關閉；停止平行側錄改先銷毀對話框再於背景非阻塞派發取消，啟動側錄改先持鎖檢查重複與 3 場上限再建資料夾並於異常時回滾名額（`#20`–`#24`）。
- **插件（`browser_extension/popup.js`、`browser_extension/content.js`）**：`persistRangeForTarget()` 補上序列化與焦點／自我寫入保護，避免手動輸入 IN／OUT 被 `storage.onChanged` 覆蓋；看台標記列改走佇列寫入並套用 50 筆上限裁切，放寬 `seekPollTimer` 支援 YouTube SPA 切換頁（`#25`–`#27`）。
- **媒體與 LLM／試算表（`media_ops.py`、`llm_client.py`、`sheet_sync.py`）**：`extract_single_audio_track()` 攔截同路徑自我覆蓋、`.clipper_history.json` 改以同目錄暫存檔＋`os.replace()` 原子寫入、媒體中繼資料快取補上執行緒鎖與有界淘汰；`fetch_gemini_models()` 補上原生逾時與 daemon 逾時保護，強化 LLM 與試算表例外錯誤訊息的敏感資訊遮罩（`#28`–`#33`）。
- **語音與字幕（`whisper_engine.py`）**：CUDA 執行期安裝補上子行程 `wait` 逾時與 `finally` 串流／行程回收，跨版本偵測 `cublas64_` 以支援 CUDA 11／12／13 自動降級 CPU int8；啟動 GGML 與自訂隔離後端前先釋放常駐模型以維持單模型駐留原則（`#34`–`#36`）。
- **直播庫與搜尋（`keyword_search.py`、`ui_vod_library.py`）**：SQLite `LIKE` 查詢補上 `%`／`_` 萬用字元跳脫，增量索引改先完成解析再於同一交易內刪除重建並於異常時回滾；直播庫關閉時取消待執行焦點重刷計時器與拖曳殘影，並補上焦點重刷與拖曳索引越界保護（`#37`–`#40`）。
- **人聲分離（`vocal_separator.py`、`ui_vocal_sep.py`）**：獨立工具下載解壓補上暫存清理、PE 標頭驗證與原子替換，成品改名改用 `os.replace()`，影片回封與混音補上同路徑自我覆蓋攔截；背景 `after(0, ...)` 補上視窗存在檢查、批次執行快照佇列，並過濾 `NaN`／`Inf` 浮點輸入（`#41`–`#44`）。
- **剪裁器（`trim_qt.py`、`ui_trim_tk.py`）**：修正 `trim_qt.main()` 缺圖示檔時的未初始化變數錯誤並將結果 JSON 改為原子寫入；修正 Tkinter 剪裁單支輸出例外路徑之延遲閉包 `NameError`，關閉時取消滾輪波形重載計時器並補上播放子行程回收（`#45`–`#48`）。
- **當時驗證數據**：全專案 Python 編譯 40 支、回歸 220 / 220（另含瀏覽器插件回歸 16 / 16）、GUI 煙霧 120 / 120、`pre_release_check.py` PASS；`cache/ui_crash.log` SHA-256 驗證前後一致。

### 階段三：精簡系統設定並收整 MCP 工具至「進階／選用整合（MCP）」子視窗
- **精簡「系統設定」主視窗（`AppSettingsDialog`）**：移出原本直接暴露的 MCP JSON-RPC 連線設定與測試區塊，避免新手開啟系統設定看到技術欄位；於底部按鈕列與「🩺 環境健檢」同級新增低調入口 **「🧪 進階選用（MCP）」**。
- **獨立「進階／選用整合（MCP）」子視窗（`AdvancedMcpDialog`）**：沿用 `_fit_dialog_to_content()` 與 `create_scrollable_frame()`（固定底部 footer＋可捲動內容區＋動態滾輪綁定），頂部標註「選配進階功能，一般使用者可略過」；內分：
  - **區塊 A（VTPulse MCP 伺服器）**：強制將 `pythonw.exe` 轉為 `python.exe` 並補齊 `cwd`；自動偵測並總覽 3 大本機 AI 用戶端：**Claude Desktop**（Windows 依序偵測 2026 MSIX `%LOCALAPPDATA%\Claude-Data\claude_*\`、舊版 MSIX `Packages\Claude_*\`（略過 `.user-data-left.*`）與標準 `%APPDATA%\Claude\`）、**Google Antigravity**（優先 `~/.gemini/config/mcp_config.json`，次之舊版 `~/.gemini/antigravity/mcp_config.json`）與 **ChatGPT Desktop／Codex**（`$CODEX_HOME/config.toml` 或 `~/.codex/config.toml`，以純 Python 3.9 標準庫安全讀寫 TOML、不依賴 `tomllib`）；提供 **⚡ 一鍵連結全部已偵測到的 AI**／**🗑️ 一鍵全部移除**（未安裝者自動略過、自動建立 `.vtpulse.bak` 備份、完整保留其他 MCP 伺服器與註解、原檔損壞時絕不覆蓋、原子替換），下方保留單一目標選擇／寫入／移除、`--allow-stop` 預設關閉勾選框與無 Token 範本預覽／複製，附誠實隱私邊界說明。
  - **區塊 B（外部 MCP 用戶端連線測試・實驗性）**：完整承接既有 `mcp_client.py` HTTP/SSE／Stdio 測試與 `config.json` 向後相容儲存。
- **當時驗證數據**：主程式四語各 925 個 Key 對齊；全專案 Python 編譯 41 支、回歸 197 / 197、GUI 煙霧 116 / 116（四語像素防裁切與 800×600 低解析度夾限全通過）、`pre_release_check.py` PASS、`git diff --check` 通過；`config.json` 與 `cache/ui_crash.log` 雜湊前後一致。

### 階段二：獨立零依賴 VTPulse MCP 伺服器（`vtpulse_mcp_server.py`）
- **零依賴 stdio JSON-RPC 2.0 伺服器**：僅用 Python 3.9+ 標準庫實作，強制 UTF-8 stdio（`stdout` 僅輸出單行 JSON-RPC，診斷日誌全導向 `stderr`），支援 `initialize`、`notifications/initialized`（靜默零輸出）、`ping`、`tools/list`、`tools/call` 與標準 JSON-RPC 錯誤碼（`-32700`／`-32600`／`-32601`／`-32602`）。
- **本機橋接安全對接**：主機強制寫死 `127.0.0.1`，動態重讀 `browser_extension/bridge_config.json`（支援 `--config`／`VTPULSE_BRIDGE_CONFIG` 覆寫供測試注入），夾帶 `X-Clipper-Token` 並於所有回應與錯誤輸出嚴格遮罩 Token；未改動 `local_bridge.py`、主程式 GUI 與語系檔。
- **白名單工具與防提示詞注入護欄**：對接 `vtpulse_status`、`vtpulse_send_url`、`vtpulse_send_range`、`vtpulse_send_urls_batch`（上限 50 筆）、`vtpulse_add_marker`（全部嚴格驗證公開 `http(s)://`，拒絕 `file://`／內網 IP／控制字元），以及**預設停用**的 `vtpulse_stop`（僅顯式指定 `--allow-stop` 或 `VTPULSE_MCP_ALLOW_STOP=1` 時開放，且強制單一明確 `stream_key`、拒絕 `all` 與萬用字元）。
- **誠實隱私邊界**：MCP 伺服器只連線至本機 `127.0.0.1` 且絕不傳送金鑰／Token 給外部 AI；但工具回傳給雲端 AI 用戶端（如 Claude Desktop）的直播狀態與標題資訊，仍會由該用戶端送往對應 AI 供應商處理。
- **當時驗證數據**：全專案 Python 編譯 41 支、回歸 192 / 192（含真實子程序 UTF-8 stdio 測試）、GUI 煙霧 104 / 104、`pre_release_check.py` PASS、`git diff --check` 通過；`config.json` 與 `cache/ui_crash.log` 雜湊前後一致。

### 階段一：環境健檢／首次啟動精靈 ＋ API Key 與試算表白話測試
- **視覺化環境健檢／首次啟動精靈（`env_check.py`）**：沿用 `_fit_dialog_to_content()` 與 `create_scrollable_frame()`（固定底部 footer＋中段可捲動內容區＋`<Enter>`／`<Leave>`／`<Destroy>` 滾輪綁定），開啟後於背景執行緒非阻塞掃描 10 項必備與選配元件（Python、`yt-dlp` 獨立版／`.venv` 舊版／缺失、`FFmpeg`/`FFprobe`、JS Runtime、FFmpeg 硬體編碼器、NVIDIA GPU／Whisper CUDA、`PySide6`、`rust_core`、隔離 AI 後端、AI 與試算表設定摘要），並提供去敏感化診斷報告複製（嚴格遮罩金鑰、Token、Webhook ID 與本機帳號路徑）與安全輔助操作。於 `config.json` 新增向後相容欄位 `env_check_dismissed`，首次啟動僅在任一必備項缺失（❌）時自動彈出一次；系統設定底部亦提供「🩺 環境健檢」入口。
- **新手無痛安裝補強（`env_check.py`）**：
  - `refresh_windows_process_path()` 透過標準庫 `winreg` 即時重讀 `HKLM`／`HKCU` 註冊表 `Path` 並納入 WinGet Links，合併去重寫回行程 `PATH`（保留既有 `.venv\Scripts` 高優先順序）；每次掃描／重新掃描或 WinGet 安裝完成後自動重讀並清除舊探測快取，免重開主程式即刻生效。
  - `download_standalone_yt_dlp()` 支援官方 GitHub Releases 單鍵下載獨立版 `yt-dlp.exe` 至 `bin/yt-dlp.exe`（嚴守僅本機模式攔截、驗證檔案大小與 Windows PE 標頭 `b"MZ"`、比對官方 `SHA2-256SUMS` 並以 `os.replace()` 原子替換，失敗立即刪除 `.tmp` 且提供手動下載頁退路）。
- **API Key 白話連線測試（`llm_client.test_llm_connection()`＋`converter.py`）**：於「AI 模型後端與 API Key 設定」新增「🔌 測試連線」按鈕，直接讀取當下表單欄位發送零 token 成本探測（絕不提前呼叫 `_save_config()`），嚴格遵守「🔒 僅本機模式」攔截，輸出四語白話分類（成功耗時、僅本機攔截、未填金鑰、401/403 權限錯、429 額度不足、404 端點／模型不存在、Ollama 連線被拒、網路逾時／DNS／SSL），並全程遮罩金鑰。
- **試算表唯讀白話連線測試（`sheet_sync.test_sheet_connection()`＋`ui_sheet_batch.py`）**：於表單批次設定列新增「🔌 測試連線」按鈕，純唯讀（`doGet`／公開匯出）探測目前欄位設定且不覆寫設定檔或試算表，嚴格遵守「🔒 僅本機模式」攔截與密鑰遮罩，白話分類涵蓋成功（含可讀取列數）、網址格式錯、401/403 權限拒、密鑰錯、找不到工作表頁籤與網路逾時。
- **當時驗證數據**：主程式四語各 860 個 Key 對齊；全專案 Python 編譯 40 支、回歸 191 / 191、GUI 煙霧 104 / 104（四語像素防裁切全通過）、`pre_release_check.py` PASS、`git diff --check` 通過；`config.json` 與 `cache/ui_crash.log` 雜湊前後一致。

### 第二波跨環境防呆加固（H2～H5＋M1～M3）
- **H2 移除 `audioop`**：全專案正式 `.py` 零 `import audioop`，由 `media_ops.compute_pcm16_rms()`（優先 NumPy、無 NumPy 退回標準庫 `array('h')`）提供與 `audioop.rms(chunk, 2)` 等價計算，支援 Python 3.13+；`00_Windows Launch Tool.bat` 補上無 `winget` 且缺 FFmpeg／yt-dlp 時的非阻斷警告。
- **H3 FFmpeg 硬體編碼失敗自動回退**：`media_ops.cut_clip_lossless()` 改擷取 FFmpeg stderr（UTF-8），當 `h264_nvenc`／`h264_amf`／`h264_qsv` 失敗時記錄四語警告並自動改用 CPU `libx264` 重試，同批次切片透過 `encoder_state` 避免後續段落重複撞牆。
- **H4 全子程序 UTF-8 保護**：`whisper_engine.py`、`vocal_separator.py`、`custom_asr.py` 統一注入 `PYTHONUTF8=1` 與 `PYTHONIOENCODING=utf-8`，`probe_separator_env()` 改保留 `probe_error`。
- **H5 `audio_separator` GPU 異常自動回退 CPU**：內建 worker 在 `load_model()`／`separate()` 遇 CUDA／ONNX GPU 載入或執行期異常時自動停用 GPU provider 並切換 CPU 重試。
- **M1～M3 加固**：`custom_asr.py` 執行 NeMo 前自動同步 `nemo_worker.py`、HF／NeMo 安裝改依可見 NVIDIA 硬體挑選 CUDA 或 CPU PyTorch、補強套件存在檢查與無時間戳降級警告；`bot.check_runtime_dependencies()` 針對 `.venv` 舊 `yt-dlp` 與缺少 Deno／Node.js 發出四語非阻斷提醒；`converter._atomic_write_text()` 新增 4 次 × 50ms 鎖檔重試；`song_detector.py`／`media_ops.py` 補上例外警告日誌；`whisper_engine.py` 遇非 CUDA Windows DLL 載入失敗附帶 VC++ 2015–2022 Redistributable 提示。
- **當時驗證數據**：主程式四語各 737 個 Key 對齊；全專案 Python 編譯 39 支、插件 12 / 12、回歸 186 / 186、GUI 煙霧 92 / 92、`pre_release_check.py` PASS；`config.json` 與 `cache/ui_crash.log` 雜湊前後一致。

### Cohere 詞級時間戳相依與單段字幕修復（H1）
- 根因：內建 Cohere worker 呼叫 Transformers `align_word_timestamps()`，此方法需要隔離環境內的 `torchaudio`；舊安裝流程未安裝／檢查它，而 worker 將對齊例外吞掉並輸出覆蓋整段音訊的單一 cue。
- 安裝／修復流程只在 `bin/cohere_transcribe/.venv` 安裝與 Torch 相容的 `torchaudio`，已就緒檢查也納入此依賴。選用 Cohere 時若缺少時間戳套件會開啟既有一鍵安裝／修復視窗，並在狀態中清楚顯示缺項。
- 內建 worker 每次執行前會同步為主程式目前版本；不再吞掉時間戳對齊例外。若辨識有文字但沒有任何詞級時間戳，就回報失敗並讓既有主程式自動退回 Whisper，避免錯誤地宣告成功並輸出整段單 cue。錯誤訊息、修復標題及依賴狀態已同步四語。
- **CUDA 版本對齊與補裝保護（H1）**：補裝前先探測 `bin/cohere_transcribe/.venv` 既有 `torch` 版本（如 `2.6.0+cu124`），若已有 `+cuXXX` 則鎖定原版本並優先使用 `--index-url https://download.pytorch.org/whl/<cuXXX>` 搭配 `--extra-index-url https://pypi.org/simple` 補裝同版 `torchaudio`，絕不洗成 CPU 版；全新安裝改依 `_has_visible_nvidia_hardware()` 判定（與主環境 `cublas64_12.dll` 脫鉤），並為 `whisper_engine.py` 子程序統一注入 `PYTHONUTF8=1` 與 `PYTHONIOENCODING=utf-8`。
- **當時驗證數據**：主程式四語各 733 個 Key 對齊；全專案 Python 編譯 39 支、插件語法／JSON 與 12 / 12 測試通過、回歸 182 / 182、GUI 煙霧 92 / 92（四語像素防裁切全通過）、`pre_release_check.py` PASS；`config.json` 與 `cache/ui_crash.log` 雜湊前後一致，未修改本機 `bin/cohere_transcribe/.venv`。

---

## 2026-12-19

### Whisper NVIDIA GPU 一鍵隔離安裝
- 優先掃描已安裝 CTranslate2 Windows `.dll`／`.pyd` 內嵌的 CUDA／cuDNN DLL 名稱，再以版本規則回退：CTranslate2 `<4.0` 對應 CUDA 11／cuDNN 8；`4.0–4.4` 對應 CUDA 12／cuDNN 8；`>=4.5` 的 4.x 對應 CUDA 12／cuDNN 9。主 `.venv` 的 CTranslate2 4.9.1 二進位參照 `cublas64_12.dll`，所附 `cudnn64_9.dll` shim 參照 cuDNN 9 元件（含 `cudnn_ops64_9.dll`、`cudnn_cnn64_9.dll`、`cudnn_adv64_9.dll`、`cudnn_graph64_9.dll`）。未來若二進位參照 CUDA 13，會依參照名稱動態對應 `cu13`。
- 優先掛載 `bin/cuda_runtime/nvidia/*/bin`，再掛載現有 `site-packages/nvidia/*/bin`；保留 `os.add_dll_directory()` handles 並更新行程 `PATH`。執行期狀態會尊重 `CUDA_VISIBLE_DEVICES`，核對所需 DLL 是否存在且可載入。
- 由介面按需以 `sys.executable -m pip` 將 cuBLAS、cuDNN、CUDA Runtime 與 NVJitLink wheel 安裝到 `bin/cuda_runtime/`，不碰主 `.venv`；Windows 子程序隱藏視窗。安裝完成後清除 Whisper 模型快取並即時刷新狀態。僅本機模式會在啟動子程序前拒絕下載。
- 啟動引導只在偵測到 NVIDIA、缺少執行期 DLL、裝置不是 CPU、未啟用僅本機模式且使用者未停用提醒時出現；測試可用 `VTPULSE_SKIP_CUDA_RUNTIME_PROMPT=1` 或 `VTPULSE_TEST_MODE=1` 跳過。分頁 3 與系統設定可隨時查看狀態並一鍵補裝。
- `bin/cuda_runtime/` 已加入 `.gitignore` 與釋出排除清單。NVIDIA wheel 屬專有授權且下載量較大，目錄不隨原始碼或釋出包散佈；授權資訊已補入第三方授權文件。
- **當時驗證數據**：CTranslate2 4.9.1；主程式四語各 730 個 Key 對齊；Python 編譯 39 支、回歸 180 / 180、GUI 92 / 92、瀏覽器插件 12 / 12、`pre_release_check.py` PASS。未執行實際 pip 下載；`config.json` 未變更。受限權限下初次 GUI smoke 曾造成 `cache/ui_crash.log` 新增 loopback 權限拒絕與輸出編碼例外；以正常本機權限重跑已通過。

### 高 DPI 彈窗與 Whisper CUDA 執行期回退
- `_fit_dialog_to_content()` 和共用 Toplevel idle prepare 依 Windows 工作區夾限至約 90% 寬、85% 高並置中；內容超出時允許視窗縮放。可捲動區使用 Canvas／Scrollbar，滑鼠滾輪只在游標進入區域時綁定，離開或銷毀時解除。空降微調視窗保留 `_vtp_manual_show`、`show=False`、`position="top_right"`、`transient("")` 與置頂自管流程。
- AI 模型後端與 API Key 視窗使用固定 footer 與可捲動內容；模型偵測結果只更新視窗候選狀態，不在偵測階段寫入設定。未儲存時關閉會提供儲存、放棄或返回選項。
- 系統設定新增 `whisper_device`：`auto`（預設）、`cuda`、`cpu`；舊版 `config.json` 缺少欄位時仍採 `auto`。CPU 模式跳過 CUDA 偵測；Windows 在偵測前註冊現存 NVIDIA wheel DLL 目錄並檢查 `cublas64_12.dll`。停用值 `CUDA_VISIBLE_DEVICES` 視為無可見 CUDA。
- faster-whisper CUDA 執行期錯誤偵測涵蓋模型建構、轉錄呼叫與 generator 消耗；只對 CUDA／cuBLAS／cuDNN DLL 載入錯誤清除快取、將本次工作裝置狀態鎖定 CPU int8、記錄四語訊息並重試原區段。一般例外不自動改以 CPU 重跑。此功能不要求在主 `.venv` 安裝額外 CUDA 套件。
- 四語新增 AI 設定、Whisper 裝置與 CUDA 回退 Key；新增離線 CUDA fallback 與按鈕可視區檢查。
- **當時驗證數據**：主程式四語各 711 個 Key 對齊；全專案 Python 編譯 39 支、回歸 170 / 170、GUI 80 / 80、`pre_release_check.py` PASS；`config.json` 未變更，`cache/ui_crash.log` SHA-256 前後一致。

---

## 2026-12-18

### 空降微調視窗延後到瀏覽器前景後單次現身
- 首次開啟時先保持 Toplevel 隱藏，完成 transient、置頂、標題列主題／圖示、元件、單次 i18n、單次 idle 量測與單次右上角 geometry；等待插件 ACK 及 Chrome／Edge 前景移交（或開啟備援網址）後才執行唯一一次 `deiconify()`。
- `_fit_dialog_to_content(position="top_right")` 在同一次量測中直接算出最終右上 geometry，避免先置中再覆寫位置。DWM 標題列套色不再額外呼叫 `update_idletasks()`。移除顯示後重設 transient／topmost 的延遲 timer；自管視窗的共用 idle 與 Map 掛鉤不會重複顯示、定位或套樣式。
- 已開啟視窗若可見，雙擊或切換候選只更新欄位並跳轉瀏覽器；隱藏／最小化時才在瀏覽器移交完成後恢復顯示。候選 Treeview 的雙擊只有一個事件綁定。
- 新增離線事件順序回歸，逐項記錄 transient、置頂、樣式／圖示、i18n、量測、geometry、瀏覽器移交及唯一顯示的先後，並確認顯示後沒有二次重繪設定。
- **當時驗證數據**：主程式四語各 698 個 Key 對齊；插件 12 / 12、全專案 Python 編譯 39 支、回歸 162 / 162、GUI 68 / 68（四語防裁切全通過）、`pre_release_check.py` PASS；插件 JS 語法與本機 JSON／JSONL 格式檢查通過，`cache/ui_crash.log` 前後 SHA-256 相同。

### 系統設定全內容置中、既有瀏覽器前景移交與空降單次顯示
- 系統設定移除固定最大高度；建構及翻譯完成後量測第 1 至第 5 區與底部按鈕的真實需求尺寸。內容可容納時完整展開；超出工作區時才夾限並保留捲動，最後相對可見父視窗或工作區置中後一次顯示。
- 插件命中既有影片分頁時先 `tabs.update(..., {active:true})`，再以 `windows.update(..., {focused:true})` 聚焦所屬視窗；不設定 `state:"normal"`，避免最大化視窗被還原。ACK 附帶 `tab_title` 與 `window_focused`。主程式在送出命令前呼叫標準庫 Win32 `AllowSetForegroundWindow(ASFW_ANY)`，收到命中 ACK 後按分頁標題尋找 Chrome／Edge 視窗，僅最小化時 `SW_RESTORE`，再 `SetForegroundWindow`。空降視窗仍維持置頂；只有關閉後主程式才回前景。
- 自管顯示的系統設定與空降微調視窗標記 `_vtp_manual_show`，略過共用 idle hook 的二次定位／顯示。空降視窗移除重複手動 `withdraw()`；可見時切換候選只更新內容，隱藏或最小化才重新顯示。Treeview 僅有一個 `<Double-1>` 綁定。
- **當時驗證數據**：插件回歸 12 / 12、Python 編譯 39 支、回歸 152 / 152、GUI 68 / 68、`pre_release_check.py` PASS；185 份 JSON 及插件 JS 語法通過，`cache/ui_crash.log` 驗證前後 SHA-256 一致。

### 實機問題修正：空降翻譯、彈窗置中、關閉焦點與音檔草稿
- 空降微調快捷提示及上一段／下一段使用 dotted i18n key，呼叫端改用 `t()`，避免 `tr_text()` 將 key 原樣顯示；四語逐 key 驗證翻譯值不等於原始 key。另將過長的副歌補救辨識設定說明改成四語精簡翻譯，避免設定視窗裁切。
- 一般 `Toplevel` 不再因呼叫端曾設尺寸便跳過置中；隱藏期間套用樣式／i18n、量測後相對可見父視窗置中，否則置中於螢幕工作區。空降視窗仍以自訂 geometry 放在工作區右上且 `transient("")`、置頂；插件時間標記仍固定網頁右上。
- 空降視窗操作與同步期間不抬升主視窗；套用、取消、Esc 或關閉後才短暫置頂並恢復主視窗前景，隨即解除置頂。
- 草稿路徑原已把存在的 `.mp3` 視為有效檔案；實際缺口是主視窗關閉流程未主動保存，且載入本機來源時未回填原網址。現在關閉／完全結束前保存候選草稿，存在的本機音訊檔照常還原影片路徑、候選區間及來源網址；只有記錄路徑不存在才清除自動還原指標。
- **當時驗證數據**：主程式 locale 四語各 695 個 Key 對齊；插件語法與 185 份 JSON（含逐行 JSON 的 live chat）通過；插件回歸 11 / 11、Python 編譯 39 支、回歸 149 / 149、GUI 68 / 68（含四語像素防裁切）、`pre_release_check.py` PASS，`cache/ui_crash.log` 驗證前後 SHA-256 一致。

### 候選精華單頁審核與彈窗延後顯示
- 本機橋接新增受 Token 驗證的 `/api/seek_next` 短輪詢與 `/api/seek_ack`。插件以 YouTube／Twitch／Bilibili／X 的正規化影片識別碼尋找既有分頁，`content.js` 直接設定播放器時間並播放；主程式最多等候 780 ms，成功 ACK 不另開分頁，逾時或無匹配分頁才用瀏覽器開啟時間連結。伺服器停止 Event 會喚醒 ACK 等待與輪詢。
- 空降微調視窗重用同一個 Toplevel 與控制項；切換前先驗證、保存目前 IN／OUT，再更新候選編號、標題、時間和片長。新增四語上一段／下一段按鈕，保留視窗位置與 Chrome 焦點。
- `ui_theme.install_toplevel_auto_prepare()` 在主程式啟動時為所有後續 Toplevel 安裝延後顯示：建構時立即 withdraw，idle 階段一次套用主題／i18n、量測、幾何定位後才 deiconify。已明確設定幾何的工具提示與空降視窗保留自訂位置；`_fit_dialog_to_content()` 支援隱藏狀態下完成最終定位後顯示。
- **當時驗證數據**：主程式 locale 四語各 695 個 Key、插件 i18n 四語各 168 個 Key；回歸 146 / 146、GUI 68 / 68（四語像素防裁切全通過）、插件 11 / 11；全專案編譯及 `pre_release_check.py` PASS，`cache/ui_crash.log` 前後 SHA-256 相同。

### 空降微調快捷同步與分析音檔輸出影像
- 新增受 `X-Clipper-Token` 保護的 `POST /api/cloud_trim_point`；Chrome 播放頁 `Alt+I / Alt+O` 會在 1 秒內嘗試同步至已開啟且影片 ID 相符的空降微調視窗，未同步時仍寫入插件原有 `chrome.storage.local` 草稿。橋接回寫 Tk 欄位透過 `after(0, ...)`，OUT 不大於 IN 時拒絕套用。
- 空降微調支援 `HH:MM:SS`、`MM:SS`、秒數和 3–6 位數字簡碼；Enter 套用、Esc 關閉，並預設放在工作區右上方。
- `media_ops.has_video_stream()` 以純音訊副檔名快速排除，其他容器用 FFprobe 排除封面軌。Step 2 有來源網址而本機僅有分析音檔時改走遠端影像區段下載；純本機音檔仍走音訊切片。
- **當時驗證數據**：插件語法／JSON 檢查通過，插件回歸 10 項通過；Python 編譯通過，釋出自檢 PASS（完整回歸與 GUI 驗證隨後於同日「候選精華單頁審核」輪次以一般本機權限補齊）。

---

## 2026-12-17

### 清空素材與啟動草稿還原防護
- 分頁 1「清空影片與清單」會立即清空 `cache/clips_drafts.json` 的 `last_vod_key` 啟動還原指標並寫回 `config.json`；只解除自動還原，不刪除原片，也不覆寫各場 `drafts` 草稿內容。
- 啟動還原先檢查草稿 `video_path`：只有欄位明確非空且本機檔案不存在時才略過還原並清除 `last_vod_key`；免載原片的純網址草稿 `video_path` 為空，不會被誤判。聊天室／字幕伴隨檔若單獨失效，只清除失效欄位並保留其餘草稿。
- GUI 煙霧測試的標籤管理視窗需要直播資料夾上下文；測試以固定資料夾名建立該情境，避免無載入直播時產品依設計提示並返回，卻被誤報為視窗建立失敗。
- **當時驗證數據**：回歸 142 / 142、GUI 68 / 68（四語像素防裁切全數通過）、`pre_release_check.py` PASS；`cache/ui_crash.log` 驗證前後雜湊一致。

### 分類資料夾多選、批次刪除與拖曳階層操作
- 「管理分類資料夾」與本機直播庫左側分類樹均使用 extended 多選，支援 Ctrl 單筆加減選、Shift 範圍選取、Ctrl+A、拖曳連選及 Delete 批次刪除；內建「全部直播／未分類」節點會由操作索引過濾，不會被刪除或搬移。
- 從已選自建資料夾列起拖會搬移／排序全部已選資料夾；從未選列、空白區或按 Ctrl／Shift 起拖則連選。目標資料夾以列中央表示移入，上下邊緣表示同層排序，空白區表示拉至頂層；循環搬移會拒絕。右側直播清單拖入左側分類仍維持原有歸類流程。
- 左側分類樹多選篩選採聯集；選取「全部直播」即顯示全部，並可與「未分類」或自建分類合併篩選。批次刪除使用獨立四語確認 Key，分類刪除只調整設定與直播映射，不刪除實體檔案。
- **當時驗證數據**：新增 17 個四語 Key，主程式語系各 690 個 Key 對齊；全專案 39 支 Python 編譯通過；回歸 142 / 142、GUI 68 / 68（含四語像素防裁切）、`pre_release_check.py` PASS，`cache/ui_crash.log` 雜湊未變。

### 本機直播庫拖曳、確認文案與磁碟同步
- 共用 Treeview／Listbox 拖曳選取在拖曳釋放時攔截 Tk 原生 release，避免原生選取流程覆寫連選結果；直播清單僅在游標進入左側分類樹時切換為搬移模式，放開仍保留連選範圍。
- 刪除確認按鈕改用明確語系 Key，區分「確認刪除」與「僅移除紀錄」，避免字面「確認」被反向翻譯誤配為登入測試；按鈕可隨語系更新。
- 直播庫重新整理及視窗重新取得焦點時重掃磁碟；已登記側錄僅保留存在的分段，所有原片／分段、標記資料夾及精華均消失時清除失效設定登記。外部匯入影片仍保留離線提示。
- **當時驗證數據**：新增 2 個四語 Key，四語主程式語系各 673 個 Key 對齊；全專案 39 支 Python 編譯通過；回歸 135 / 135、GUI 68 / 68（含四語像素防裁切）、`pre_release_check.py` PASS，`cache/ui_crash.log` 雜湊一致。

### 拖曳連選與素材畫面重置
- `ui_theme.enable_drag_multi_select()` 提供 Treeview／Listbox 共用左鍵拖曳範圍選取，門檻 5 px，Ctrl 拖曳採加選；單擊、雙擊與表頭操作仍交由 Tk 原生事件。
- 已掛載清單：分頁 1 候選精華與多段區間；分頁 4 下載佇列／下載歷史；分頁 5 圖片下載歷史；字幕工作清單；人聲分離音軌；表格批次；關鍵字結果；本機直播庫直播、候選切片及關聯分段；專名詞庫（保留資料夾名稱欄拖曳重排）；標籤編輯（保留核取欄單擊切換）；批次任務，以及主播記憶正負向詞庫 Listbox。
- 下載佇列僅拖曳最左側順序欄排序，其他欄位可拖曳連選；直播庫直播清單內拖曳連選，拖入左側分類樹才搬移分類。直播庫資料夾樹與主播選擇 Listbox 維持 browse；標籤分類階層管理維持單選。
- 分頁 1「清空影片與清單」只卸載畫面狀態，流程執行中會攔截；先解除舊場草稿綁定，不呼叫草稿儲存、不刪除檔案，也不停止直播側錄池、下載佇列或插件橋接。
- **當時驗證數據**：新增 4 個四語 Key，四份語系各 671 個 Key 對齊；全專案 39 支 Python 編譯通過；回歸 132 / 132、GUI 68 / 68（含四語像素防裁切）、`pre_release_check.py` PASS，`cache/ui_crash.log` 雜湊一致。
