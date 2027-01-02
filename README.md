🌐 **繁體中文** | [English](README.en.md) | [日本語](README.ja.md) | [한국어](README.ko.md)

# VTPulse — VTuber 直播精華自動擷取與媒體工具

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

🏠 **官方介紹與快速下載頁**：[https://5412km-blip.github.io/VTPulse/](https://5412km-blip.github.io/VTPulse/) ｜ 📦 **最新版下載（Releases）**：[GitHub Releases](https://github.com/5412km-blip/VTPulse/releases/latest)

**VTPulse**（向後相容既有目錄結構 `vtuber_clipper`）結合 **Rust（彈幕極速預篩，可優雅降級為純 Python）＋ Whisper（本機語音轉錄）＋ Gemini／OpenAI 相容／本機 Ollama（語意精華判斷）＋ FFmpeg（氣口對齊無損切片）**，支援四國語言介面（繁體中文／English／日本語／한국어），可從 YouTube、Twitch、Bilibili 等平台直播網址自動產出帶時間碼與吸睛標題的精華毛片。

---

## 五大主分頁總覽

1. **分頁 1：🎬 直播精華剪輯** — 網址載入／免載原片／多段 IN-OUT 區間管理、歌回拆歌模式、Step 1 熱點預篩 → Step 2 AI 精華分析 → 無損或精準重編碼切片、試聽微調與 NLE 時間軸匯出（FCPXML／EDL／XML）。
2. **分頁 2：🎙️ 人聲 / 背景分離** — 整合隔離環境 `bin/audio_separator/`（BS-RoFormer／Mel-Band RoFormer／HTDemucs），並支援 OBS 多音軌自動偵測、單軌分離與一鍵無損全抽（排於字幕分頁之前，方便先去 BGM 再轉字幕）。
3. **分頁 3：📝 影片轉 SRT 字幕** — 支援多引擎本機 ASR（`faster-whisper`、`Const-me DirectCompute`、`whisper.cpp`、`openai-whisper`、隔離環境 `Cohere Transcribe 2` 與自訂 ASR）、歌詞／純文字強制時間軸對齊、雙語／多語 AI 字幕翻譯與專名詞庫校對。
4. **分頁 4：📥 全平台純下載影片** — 多平台 VOD／清單／頻道背景佇列下載、中斷續傳與防重複檢查。
5. **分頁 5：🖼️ 圖片 / GIF 下載** — 多網址批次圖片與 GIF 抓取。

---

## 📊 表格批次與官方國際通用 Google 試算表範本（For VTPulse use）

- **📋 官方範本一鍵建立個人副本**：[點此複製《For VTPulse use》官方試算表範本](https://docs.google.com/spreadsheets/d/1FiD4LWdRxlclDhR69bvoRrtjI4aFYJPGQ0ulguu6hkw/copy)
  - 點擊連結後會直接複製一份副本至**您自己的 Google 雲端硬碟**供自由個人化編輯（原始母版僅供檢視，使用者之間不會互相覆蓋）。
- **✨ 雙重核心特色**：
  - **高度個人化相容**：核心表頭為 `A1` 留空（保留給 `🔄 Update` 按鈕與狀態下拉選單）、`B1` `直播名稱/Stream Title`、`C1` `直播日期/Stream Date`、`D1` `時間軸/Timestamps`（一場直播佔一列、儲存格內多行換行）。支援在個人副本中改寫表頭名稱、調換欄序或穿插自訂欄位，原位回寫時絕不覆蓋既有的 `A` 欄狀態與 `B` 欄超連結。
  - **內建國際四語二合一 Apps Script（免申請 Google Sheets API）**：整合「直播自動補檔（YouTube Data API v3）」與「VTPulse 雙向同步（Web App）」，自動偵測繁中／英／日／韓語系（亦可由試算表上方選單手動切換），直播日期自動跟隨試算表時區（可至 `檔案 → 設定` 調整為當地時區）。
- **⚡ 極簡 3 步啟用流程**：
  1. 點擊上方 `/copy` 連結建立個人試算表副本（或從 VTPulse「**表格批次 → 📑 範本工具**」開啟）。
  2. 在個人副本點選「**擴充功能 → Apps Script → 部署 → 新增部署作業 → 網頁應用程式**」（**執行身分：我**；**誰可以存取：所有人**）取得 `.../exec` 網址（建議順手於試算表上方選單設定連線密鑰，無須公開試算表權限即可安全讀寫）。
  3. 將 `.../exec` 網址（與密鑰）貼回 VTPulse 表格批次視窗的 Webhook 欄，點擊「**🔌 測試連線**」通過後即可直接雙向讀寫。
- **💾 完全離線替代方案（僅本機模式友好）**：若不想綁定 Google 帳號，或已啟用「**🔒 僅本機模式（`local_only`）**」，可直接在 VTPulse「**表格批次 → 📑 範本工具**」一鍵匯出完全同結構的本機 `.xlsx` 範本離線使用。

---

## 🚀 新手 3 步懶人安裝（Windows 推薦）

1. **下載與解壓縮**：前往 [官方介紹頁](https://5412km-blip.github.io/VTPulse/) 或 [GitHub Releases](https://github.com/5412km-blip/VTPulse/releases/latest) 下載最新版 `VTPulse-x.x.x.zip`（亦可在 GitHub 頁面點擊右上角綠色 **`Code` → `Download ZIP`**），並解壓縮到純英文路徑資料夾（例如 `C:\VTPulse`）。
2. **雙擊啟動**：打開資料夾，雙擊最頂端的 **`00_Windows Launch Tool.bat`**（會自動完成安裝並在桌面建立 `VTPulse` 捷徑，之後直接點桌面圖示即可開啟；macOS 請雙擊 `00_macOS Launch Tool.command`，Linux 請於終端機執行 `00_Linux Launch Tool.sh`）。
3. **一鍵補齊與設定 AI**：
   - 首次啟動若缺少必要工具，依跳出的「**環境健檢精靈**」提示按一鍵安裝即可。
   - 要使用 AI 自動找精華時，點擊主畫面「**AI 設定**」→「**🔑 免費申請 Key**」貼上金鑰，點「**🔌 測試連線**」確認通過後按「**儲存並生效**」就能開始使用！

---

## 進階環境與選配元件說明

### 1. 必備環境與版本說明
- **Python**：**建議安裝 Python 3.11**（相容 Python 3.9–3.13，建議建立獨立虛擬環境 `.venv`）。
- **yt-dlp（獨立執行檔優先機制）**：
  - `yt-dlp` 自 `2025.10.22` 起最低要求 Python 3.10+。
  - **Windows 一律優先使用獨立封裝版 `yt-dlp.exe`**（內嵌新版 Python，不受 `.venv` Python 版本限制；支援置於專案根目錄、`bin/yt-dlp.exe`、WinGet 或系統 `PATH`），**請勿依賴 `.venv` 內的 pip 版 `yt-dlp`**。
  - macOS／Linux 亦建議優先透過 Homebrew 或官方獨立執行檔安裝 `yt-dlp`。
- **FFmpeg**：支援系統 `PATH`、WinGet 或直接將 `ffmpeg.exe`／`ffprobe.exe` 放於程式資料夾或 `bin/`，啟動時自動偵測 NVIDIA NVENC／AMD AMF／Intel QSV／CPU libx264 硬體編碼器。
- **Node.js 或 Deno**：用於下載 YouTube 1080p 與會限影片的 JS 驗證。
- **Rust 工具鏈（含 `cargo`，選配）**：
  - 僅在您要自行從原始碼編譯 `rust_core` 彈幕熱點加速模組時需要。
  - **純 Python 優雅降級**：若本機沒有預編譯 `rust_core`（亦未安裝 Rust），VTPulse 啟動與執行 Step 1 熱點預篩時會自動無縫退回純 Python 實作，所有功能皆可正常運作。

### 2. 安裝相依套件（統一使用 `requirements.txt`）
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt

# 選配：60fps 硬體加速剪裁預覽視窗（未安裝自動退回內建 Tkinter 剪裁視窗）
pip install "PySide6>=6.6.0,<7.0.0"

# 選配：從原始碼編譯 rust_core 加速模組（需要 Rust 工具鏈；略過此步仍可純 Python 正常運作）
pip install "maturin>=1.7.0,<2.0.0"
cd rust_core
maturin develop --release
cd ..
```

### 3. 啟動程式與設定 AI API Key
1. 依作業系統執行對應的一鍵啟動腳本（Python 套件皆統一自 `requirements.txt` 隔離安裝於 `.venv`；系統級依賴如 macOS Homebrew 僅在確認後安裝）：
   - **Windows（已實機驗證）**：雙擊 `00_Windows Launch Tool.bat`（或執行 `.\.venv\Scripts\python.exe converter.py`）
   - **macOS（實驗性・未實機測試）**：首次先於終端機執行 `chmod +x "00_macOS Launch Tool.command"`，之後雙擊 `00_macOS Launch Tool.command`
   - **Linux（實驗性・未實機測試）**：執行 `chmod +x "00_Linux Launch Tool.sh" && "./00_Linux Launch Tool.sh"`
2. 點擊主畫面 AI 模型旁的 **「AI 設定」** 按鈕，貼上自己的 Gemini API Key（或設定 OpenAI 相容／本機 Ollama 端點）並按下儲存。
   - Windows 會直接安全寫入使用者環境變數（`GEMINI_API_KEY`）並立即生效，專案資料夾內**不會產生任何明文金鑰檔案**。

### 🔄 既有使用者如何保留資料更新版本
1. 前往本專案 GitHub Releases 頁面，優先下載 **Assets** 內的乾淨更新壓縮檔（例如 `VTPulse-x.x.x.zip`）。
2. **完全關閉 VTPulse**（若啟用背景常駐，請由右下角系統匣右鍵結束程式，避免檔案被鎖定）。
3. **直接解壓縮覆蓋到原本的程式資料夾（切勿先刪除舊資料夾！）**；若壓縮檔最外層包了一層資料夾，請先進去全選裡面的檔案再覆蓋進來，避免解成雙層巢狀資料夾。原本的 `config.json`、`downloads/`、`clips/`、`.venv/`、`bin/` 與所有資料庫皆會完整保留（保險起見可先備份 `config.json`）。
4. 重新開啟 VTPulse；若新版有更新相依套件，重新雙擊 `00_Windows Launch Tool.bat` 同步即可（若有更新瀏覽器插件，請到擴充功能管理頁按「重新載入」）。

---

## Twitch 去廣告側錄與 SponsorBlock（選配）

- **Streamlink 去廣告側錄**：可於「🩺 環境健檢」一鍵下載官方可攜式版至隔離的 `bin/streamlink/`；Twitch 進行中直播會優先以 Streamlink 過濾廣告段並寫入抗損毀 `.mkv`，並把廣告跳接點寫成 MKV 章節與 `_ad_cuts.txt`；未安裝時自動退回 `yt-dlp`。`bin/streamlink/` 不會進入 Git 或釋出包。
- **YouTube SponsorBlock**：系統設定可選擇性略過非直播 YouTube 影片的贊助／業配段落（預設關閉）；資料來源採 CC BY-NC-SA 4.0，詳見 [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md)。

## `bin/` 選配預編譯二進位檔分離說明

為保持 Git 原始碼庫輕量與授權邊界清晰，`bin/` 內的大型預編譯執行檔與 DLL（如 `bin/whisper-cli.exe`、`bin/whisper.dll`、`bin/ggml*.dll`、`bin/llama.dll`、`bin/parakeet.dll`、`bin/SDL2.dll`、`bin/whisper_gpu/`、`bin/streamlink/` 及隔離環境目錄）皆已列入 `.gitignore`，**不直接提交至 Git 原始碼庫**。

取得方式（詳見 [bin/README.md](bin/README.md)）：
- **方式 A（推薦）**：自本專案 **GitHub Releases** 下載預編譯資源包（`bin-windows-x64.zip`）解壓至 `bin/`。
- **方式 B**：直接由上游官方專案（[Const-me/Whisper](https://github.com/Const-me/Whisper/releases)、[ggml-org/whisper.cpp](https://github.com/ggml-org/whisper.cpp/releases)）下載放置於 `bin/`。
- **方式 C**：不放置上述二進位檔亦可正常使用 `faster-whisper`（CUDA／CPU）與程式內建按需建置的隔離工具。

---

## 下載會限／私人影片設定（安全免留 `cookies.txt`）
- 在 **Firefox** 登入你的 YouTube 帳號（或使用程式內建的 Chrome／Edge 專屬登入視窗）。
- 於程式上方「YT 登入來源」選擇 **`firefox（推薦，最穩）`**，按下 **「測試 YT 登入」** 確認通過即可直接下載會限、不公開與私人影片。
- 若不需要下載會限／私人影片，可選 `不使用（僅公開／不公開）`。

---

## 影片轉 SRT 字幕與語音模型下載指南（分頁 3）

- **來源語言自動偵測與多語翻譯**：來源語言首項為 `自動偵測`（交由模型原生判定完整語言庫），支援中（繁體台灣／簡體）、日、英、韓、粵（廣東話）、印、德、法等語言辨識與雙語／多語 AI 字幕翻譯。
- **歌回拆歌整合（分頁 1 主頁／批次排程／表單批次）**：支援 `一般精華（不拆歌）`、`歌曲 ＋ 雜談精華`（時間軸互斥不算兩遍）與 `僅拆歌曲` 三種模式，具備音軌自動偵測歌曲區間與「唱中＋唱完雙截圖為主、前後報歌名為輔」自動辨識歌名，輸出自動加 `[歌曲]` 前綴。
- **不覆蓋自動編號**：使用不同模型重複轉錄同一支影片時，會自動存成 `檔名 (2).srt`、`檔名 (3).srt`，方便比對效果。
- **全電腦硬體加速適配**：
  - **NVIDIA 顯卡**：選擇「自動適配（依硬體挑最快 Whisper）」即可自動啟用 `faster-whisper (CUDA float16 / 低顯存 int8_float16)` 與 FFmpeg `h264_nvenc`。
  - **AMD 顯卡／Intel 內顯（DirectCompute 全顯卡 GPU 加速）**：無論是 Step 1 局部轉錄或 **分頁 3** 字幕產生，只要於 `bin/whisper_gpu/` 備妥二進位並放入 `.bin` 模型檔即可自動啟用 `Const-me/Whisper` DirectCompute GPU，並自動偵測 FFmpeg `h264_amf` / `h264_qsv`；無獨顯時無縫退回 CPU `int8` 多核心與 `libx264`。
  - **Cohere Transcribe 2（2B / 450M Nano）選配隔離後端**：支援透過獨立子行程呼叫 `bin/cohere_transcribe/`（不更動主 `.venv`），自動將短於 4 秒片段合併／補齊並保留台灣繁體與專名詞庫後處理；未安裝時自動無縫退回 Whisper。
  - 官方 `.bin` 模型下載頁（HuggingFace）：https://huggingface.co/ggerganov/whisper.cpp/tree/main
  - 推薦模型：
    - `ggml-medium.bin`（約 1.5 GB）：【綜合首選】速度與準度最均衡，多數 4~8GB 顯卡／筆電內顯都能順跑
    - `ggml-large-v2.bin`（約 2.9 GB）：【最高精準】字準最高、抗幻覺最穩（顯存 >= 8GB 且追求少改錯字）
    - `ggml-small.bin`（約 466 MB）：【輕量快速】檔案小、秒開秒轉（老電腦／純 CPU）
  - 下載完放進 `models/` 資料夾，或於 **分頁 3** 點選 **「本機 GGML 模型 (.bin) → 瀏覽...」** 即可自動啟用。

---

## 開源釋出／分享給他人前的安全防洩漏檢查

打包、推送 Git 或分享給他人前，請確認**絕對不要包含**以下個人資料、憑證、快取與大型二進位檔（皆已列入 `.gitignore`）：
- **金鑰與登入憑證**：`.gemini_api_key`、`.env`、`cookies.txt`、`custom_asr_models.json`（含 `hf_token`）、`browser_extension/bridge_config.json`（瀏覽器插件範本請參考不含機密的 [browser_extension/bridge_config.example.json](browser_extension/bridge_config.example.json)）
- **個人設定與工作狀態**：`config.json`、`sheet_profiles.json`（含試算表 Webhook URL 與密鑰）、`sheet_batch_state.json`、`streamer_memory.json`、`clips_drafts.json`、`last_clips_draft.json`
- **本機快取、影音成品與編譯產物**：`cache/`、`downloads/`、`clips/`、`video_downloads/`、`image_downloads/`、`vocal_separated/`、`search_index.db*`、`VTPulse.exe`、`*.bak`、`*.tmp`、`bin/*.exe`、`bin/*.dll`、`bin/whisper_gpu/`、`bin/streamlink/`（整個子樹）

專案內建唯讀自檢與乾淨打包指令碼，釋出前請先執行驗證（**絕不修改或刪除本機既有個人設定檔**）：
```powershell
# 執行開源釋出前防洩漏自檢
python scripts/pre_release_check.py

# 驗證通過後輸出不含任何個人設定與大型二進位的乾淨原始碼 ZIP
python scripts/pre_release_check.py --export-zip release_vtpulse_src.zip
```

---

## 免責與著作權聲明（Disclaimer & Copyright）

- 本工具僅供個人合法授權內容之剪輯輔助、學習研究與工作流程自動化使用。
- 使用者須自行遵守各影音平台（YouTube、Twitch、X、Instagram、Bilibili 等）之服務條款、所在地著作權法規，以及各創作者／VTuber 事務所之二次創作與剪輯規範。
- 請勿將本工具用於未經授權的營利再散布，或用於規避付費會員、DRM 數位版權保護與平台存取限制；開發者不對使用者之個人使用行為負責。

---

## 授權與開源致謝（License & Acknowledgments）

本專案採用 **MIT License** 授權釋出，詳見 [LICENSE](LICENSE)。

VTPulse 的誕生仰賴眾多優秀開源專案與社群貢獻者，特此致謝並列出各專案於本工具中負責的核心功能：

| 開源專案／模型 | 授權 | 在 VTPulse 中負責的功能 |
| :--- | :--- | :--- |
| **[yt-dlp](https://github.com/yt-dlp/yt-dlp)** | Unlicense | 全平台直播 VOD 下載、即時側錄（`.mkv` 抗損毀容器）、多段區間抓取、彈幕／字幕與影片中繼資料擷取 |
| **[FFmpeg / FFprobe](https://ffmpeg.org/)** | LGPL / GPL | 無損切片（`-c copy`）、硬體加速精準影格切片（NVENC／AMF／QSV）、多音軌偵測與無損分軌匯出、多段無損合併（concat）與音訊混音回封 |
| **[OpenAI Whisper](https://github.com/openai/whisper) / [faster-whisper](https://github.com/SYSTRAN/faster-whisper)** | MIT | CUDA GPU 與 CPU 高速語音辨識（Step 1 局部轉錄、SRT 字幕產生與歌詞時間軸對齊） |
| **[whisper.cpp](https://github.com/ggerganov/whisper.cpp) / [Const-me/Whisper](https://github.com/Const-me/Whisper)** | MIT / MPL-2.0 | GGML 模型支援與 Windows DirectCompute 跨品牌顯卡（AMD／Intel／NVIDIA）GPU 加速轉錄 |
| **[python-audio-separator](https://github.com/nomadkaraoke/python-audio-separator)** | MIT | 隔離式人聲／背景分離引擎框架，統一驅動 RoFormer、MDX-Net 與 Demucs 模型推論 |
| **[BS-RoFormer / Mel-Band RoFormer](https://github.com/ZFTurbo/Music-Source-Separation-Training)（MSST 社群）** | MIT / 模型個別授權 | 高品質人聲與伴奏分離、雙模型集成融合、去混響（De-Reverb）與去合聲處理 |
| **[HTDemucs (Meta Research)](https://github.com/facebookresearch/demucs)** | MIT | 四軌／六軌樂器（人聲、鼓、貝斯、吉他、鋼琴等）多軌音訊分離 |
| **[Cohere Transcribe](https://huggingface.co/CohereLabs)** | Apache-2.0（選配隔離） | 選配隔離環境高精度語音轉錄後端 |
| **[PySide6 (Qt for Python)](https://doc.qt.io/qtforpython-6/)** | LGPL-3.0 | 選配硬體加速試聽與時間軸微調剪裁視窗（`trim_qt.py`） |
| **[NumPy](https://numpy.org/) / [ONNX Runtime](https://onnxruntime.ai/) / [uv](https://github.com/astral-sh/uv)** | BSD-3 / MIT / Apache-2.0 | 音訊波形與熱點訊號運算、GPU 推論執行期，以及免污染主環境的獨立 AI 隔離環境建置 |

此外，本專案亦借鏡了 `zhouxiaoka/autoclip`（MIT）、`naufaljct48/youtube-heatmap-clipper`（MIT）、`mutonby/openshorts`（MIT）與 `Anil-matcha/AI-Youtube-Shorts-Generator`（MIT）等開源社群的精華剪輯理念（所有功能皆為本專案重新設計與實作）。

- **社群素材與語音致謝**：感謝 X 使用者 **彼得與狼（@tn604000）** 建置的 [灰妲語音博物館（dada-vtuber-button.vercel.app）](https://dada-vtuber-button.vercel.app) 提供片段參考，並感謝語音本尊 **灰妲（[@ReLiveDaDa](https://www.youtube.com/@ReLiveDaDa)）**。相關音效僅作本機趣味彩蛋致謝用途，非官方背書；若權利人有調整或移除需求，請透過 Issue／聯絡管道告知。

完整的第三方授權條款與再散布說明請見：[THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md)（分享含 `bin/` 二進位檔的發行包時請務必一併保留該檔案，且勿打包各選配模型權重）。

## 🤝 連動多視角

透過企劃排程管理主副視角、UTC 或單點校準，將副視角精華集中存至 downloads/collabs/，並匯出多軌 FCPXML 供後製使用。

---

## 💬 問題回報與意見回饋（Feedback & Support）

請依您的使用習慣直接選擇下方任一管道聯絡我們（**無 GitHub 帳號亦可直接回報**）：

- 📝 **免 GitHub 帳號：體驗回饋與問題回報（Google 表單）** — [**點此開啟 Google 表單**](https://forms.gle/W8M8junZjNhEzd7w7)（**免註冊／免登入 GitHub**，即可直接回報問題或分享使用建議）
- 💡 **功能許願與使用討論（GitHub Discussions）** — [**前往 GitHub Discussions**](https://github.com/5412km-blip/VTPulse/discussions)（**免登入即可公開瀏覽**問答與技巧；登入後可發起許願、投票與交流）
- 🐛 **回報 Bug（GitHub Issue 表單）** — [**填寫 GitHub Issue 表單**](https://github.com/5412km-blip/VTPulse/issues/new/choose)（**需登入 GitHub 帳號**，依引導填寫作業系統、模組與重現步驟以追蹤修復進度）
