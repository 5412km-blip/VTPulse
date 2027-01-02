# 開源致謝與第三方授權條款（Third-Party Licenses & Acknowledgments）

本專案 **VTPulse**（向後相容目錄名 `vtuber_clipper`）本身採用 **MIT License**（詳見根目錄 [LICENSE](LICENSE)），並在開發過程中受惠於多個優秀的開源社群專案與工具。以下依「**概念借鏡與靈感致謝**」、「**選配預編譯二進位檔（發行包／手動放置於 `bin/`）**」以及「**外部相依套件與系統工具**」三大類，完整列出各專案來源與其授權條款（License），以遵守所有開源授權規範。

---

## 一、概念借鏡與靈感致謝（未複製原專案程式碼）

下列開源專案為本工具提供了寶貴的功能設計靈感。本專案僅借鏡其架構概念，所有對應功能皆依據 VTuber 長直播場景從零重新設計與撰寫，未直接複製原專案程式碼：

| 專案名稱 | 作者／來源 | 授權條款 | 本專案借鏡與重新實作之功能 |
| :--- | :--- | :--- | :--- |
| **AutoClip** | [zhouxiaoka/autoclip](https://github.com/zhouxiaoka/autoclip) | MIT License | 1. 專業剪輯軟體 NLE 時間軸匯出（自行撰寫 `nle_export.py`，支援 `.fcpxml` 與 `.edl`）<br>2. LLM 多後端支援（自行實作 OpenAI 相容介面／本機 Ollama 與 503 退避備援鏈）<br>3. 門檻自動降級保底機制（多維度 Graceful Fallback）<br>4. 整場直播熱點總覽條（Tkinter Canvas 視覺化）<br>5. FFmpeg 硬體編碼器自動探測（`detect_best_h264_encoder`，自動偵測 `h264_nvenc` / `h264_amf` / `h264_qsv` 並無縫退回 `libx264`） |
| **YouTube Heatmap Clipper** | [naufaljct48/youtube-heatmap-clipper](https://github.com/naufaljct48/youtube-heatmap-clipper) | MIT License | 1. 讀取 YouTube「最多人重播（Most Replayed）」熱力圖（`*.info.json` 內 `heatmap` 欄位）<br>2. 將重播熱力曲線融合進彈幕／音軌熱點加權，並疊加繪製於主畫面熱點總覽條 |
| **OpenShorts** | [mutonby/openshorts](https://github.com/mutonby/openshorts) | MIT License | 多模態 AI 剪輯流程、本地與雲端 LLM 切換及 MCP 自動化介面設計靈感參考 |
| **AI YouTube Shorts Generator** | [Anil-matcha/AI-Youtube-Shorts-Generator](https://github.com/Anil-matcha/AI-Youtube-Shorts-Generator) | MIT License | 輕量本機開源 Whisper ＋ LLM 自動剪輯管線設計靈感參考 |

---

## 二、選配預編譯二進位檔（`bin/` 目錄，不直接提交至 Git 原始碼庫）

為維持原始碼庫輕量與授權邊界清晰，`bin/` 內的大型預編譯執行檔與 DLL（已列入 `.gitignore`）**不直接提交於 Git 原始碼庫**，改以 GitHub Releases 預編譯資源包或官方專案頁面下載放置。若您建立含 `bin/` 二進位檔的發行包並分享給他人，**請務必一併保留本檔案**，以符合下列元件之散佈授權要求：

### 1. Const-me/Whisper（DirectCompute 全顯卡 GPU 加速版）
- **對應檔案**：`bin/whisper_gpu/main.exe`、`bin/whisper_gpu/Whisper.dll`
- **原始專案**：https://github.com/Const-me/Whisper
- **授權條款**：**Mozilla Public License 2.0（MPL-2.0）**
- **合規說明**：本專案僅原封不動使用官方發布之預編譯執行檔，未修改其原始碼。依 MPL-2.0 條款，使用者可隨時透過上述 GitHub 網址取得對應之完整原始碼與授權全文（https://www.mozilla.org/en-US/MPL/2.0/）。

### 2. LZ4 Library（由 Const-me/Whisper 內含）
- **對應檔案**：`bin/whisper_gpu/lz4.txt`
- **版權聲明**：Copyright (c) 2011-2020, Yann Collet
- **授權條款**：**BSD 2-Clause License**（授權全文保留於 `bin/whisper_gpu/lz4.txt`）

### 3. whisper.cpp / ggml（本機備援語音轉錄引擎）
- **對應檔案**：`bin/whisper-cli.exe`、`bin/whisper.dll`、`bin/ggml*.dll`、`bin/llama.dll`、`bin/parakeet.dll`
- **原始專案**：https://github.com/ggml-org/whisper.cpp （以及 ggml 相關專案）
- **授權條款**：**MIT License**
- **版權聲明**：Copyright (c) Georgi Gerganov and contributors.

### 4. Simple DirectMedia Layer（SDL2）
- **對應檔案**：`bin/SDL2.dll`
- **原始專案**：https://github.com/libsdl-org/SDL
- **授權條款**：**zlib License**

### 5. Streamlink（選配 Twitch 直播側錄去廣告引擎）
- **對應檔案**：`bin/streamlink/bin/streamlink.exe`（或 `bin/streamlink/` 官方可攜式目錄）
- **原始專案**：https://github.com/streamlink/streamlink （Windows 可攜式發行版：https://github.com/streamlink/windows-builds）
- **授權條款**：**BSD 2-Clause License**
- **合規說明**：本專案僅透過外部子行程呼叫使用者自行下載或由環境健檢單鍵下載之官方原封不動可攜式發行檔，未修改其原始碼，亦不內嵌於 Git 原始碼庫。

### 6. SponsorBlock（選配 YouTube 贊助／業配片段標記資料來源）
- **對應功能**：系統設定「YouTube VOD／一般下載略過 SponsorBlock 廣告與業配段落」選配開關（預設關閉）。
- **資料來源**：https://sponsor.ajay.app/ （專案：https://github.com/ajayyy/SponsorBlock）
- **授權條款**：SponsorBlock 資料庫採 **CC BY-NC-SA 4.0**（姓名標示－非商業性－相同方式分享），資料由 Ajay Ramachandran 與社群貢獻者提供。
- **合規說明**：本專案不內建、不重新散布 SponsorBlock 資料庫；僅在使用者主動啟用該選配開關、且下載非直播之 YouTube 影片時，由 `yt-dlp`（`--sponsorblock-remove`）向 SponsorBlock 公開 API 查詢該影片的公開片段標記。僅限非商業用途，使用者須自行遵守其資料使用條款與授權。

---

## 三、外部相依套件與系統工具（未隨附於程式碼庫，由使用者端環境安裝）

本專案透過獨立子行程呼叫或 Python 虛擬環境（`requirements.txt` 與隔離子環境）載入以下開源專案，感謝各開發團隊的貢獻。
（註：Windows 系統匣背景運行由 `windows_tray.py` 純以 `ctypes` 呼叫原生 Win32 API 實作，不依賴任何第三方系統匣或影像套件。）

Whisper GPU 一鍵安裝會依主 `.venv` 內的 CTranslate2 版本，按需從 PyPI 下載 NVIDIA CUDA wheel 至 `bin/cuda_runtime/`。這些套件不會隨原始碼或釋出包散佈，屬 NVIDIA 專有軟體；使用者安裝前應自行檢視並遵守 [NVIDIA CUDA EULA](https://docs.nvidia.com/cuda/eula/index.html) 與 [cuDNN 授權](https://docs.nvidia.com/deeplearning/cudnn/latest/reference/eula.html)。

| 專案名稱 | 來源網址 | 授權條款 | 用途 |
| :--- | :--- | :--- | :--- |
| **yt-dlp** | https://github.com/yt-dlp/yt-dlp | The Unlicense | 多平台直播、影片、彈幕與中繼資料下載（優先使用獨立封裝版 `yt-dlp.exe`） |
| **FFmpeg** | https://ffmpeg.org/ | LGPL v2.1+ / GPL v2+（依安裝建置而定） | 影片無損切片、音軌抽離與氣口對齊（以獨立子行程呼叫） |
| **google-genai** | https://github.com/googleapis/python-genai | Apache License 2.0 | Gemini 雲端 AI 語意精華判斷與字幕校對翻譯 |
| **NumPy** | https://numpy.org/ | BSD 3-Clause License | 歌回歌曲區間聲學特徵向量化自動偵測（`song_detector.py`） |
| **zhconv** | https://github.com/gumblex/zhconv | MIT License | 中文繁簡轉換與關鍵字繁簡互通搜尋（確保預設輸出台灣繁體中文） |
| **chat-downloader** | https://github.com/xenova/chat-downloader | MIT License | Twitch VOD 聊天室彈幕下載 |
| **requests** | https://github.com/psf/requests | Apache License 2.0 | HTTP 網路相容層（`chat-downloader` 等核心依賴） |
| **websocket-client** | https://github.com/websocket-client/websocket-client | Apache License 2.0 | WebSocket 連線相容層（CDP 與即時串流依賴） |
| **faster-whisper** | https://github.com/SYSTRAN/faster-whisper | MIT License | NVIDIA GPU / CPU 高速語音轉錄與字級時間軸 |
| **PyAV (`av`)** | https://github.com/PyAV-Org/PyAV | BSD 3-Clause License | `faster-whisper` 音訊解碼相容依賴（`requirements.txt` 鎖定 `av<19`） |
| **Silero VAD** | https://github.com/snakers4/silero-vad | MIT License | 語音端點偵測（VAD），由 `faster-whisper` 與轉錄管線呼叫以過濾靜音段 |
| **OpenAI Whisper** | https://github.com/openai/whisper | MIT License | 語音辨識模型架構與開源權重 |
| **PySide6 (Qt for Python)** | https://wiki.qt.io/Qt_for_Python | LGPL v3 | 選配之 60fps 硬體加速剪裁預覽視窗（未安裝時自動退回內建 Tkinter） |
| **Pillow (`PIL`)** | https://github.com/python-pillow/Pillow | MIT-CMU License | 選配圖片縮圖解碼加速（`thumbnail_cache.py` 軟匯入；未安裝時自動由 FFmpeg／純標準庫處理） |
| **PyO3 / maturin** | https://github.com/PyO3/pyo3 | Apache-2.0 / MIT | 選配編譯本專案自製之 `rust_core` 加速擴充模組（未編譯時自動降級為純 Python） |
| **serde_json** | https://github.com/serde-rs/json | MIT / Apache-2.0 | `rust_core` 彈幕 JSON 高速解析核心依賴（`rust_core/Cargo.toml`） |
| **uv** | https://github.com/astral-sh/uv | Apache-2.0 / MIT | 選配快速建立獨立 AI 隔離環境（`bin/cohere_transcribe/`、`bin/audio_separator/`、`bin/custom_asr/`） |
| **Cohere Transcribe 2 (2B / 450M Nano)** | https://huggingface.co/CohereLabs/cohere-transcribe-2.0 | Apache License 2.0 | 選配隔離語音轉錄後端（透過獨立隔離子行程於 `bin/cohere_transcribe/` 呼叫，未安裝時自動無縫退回 Whisper） |
| **NVIDIA CUDA Runtime / cuBLAS / cuDNN / NVJitLink wheels** | https://pypi.org/project/nvidia-cublas-cu12/ | NVIDIA 專有授權（依套件與版本的授權文件為準） | Whisper GPU 加速按需下載至 `bin/cuda_runtime/`；不安裝到主 `.venv`，亦不包含於原始碼與釋出包 |
| **ONNX Runtime** | https://github.com/microsoft/onnxruntime | MIT License | 選配隔離子行程推論執行時期（供外部轉錄／分離隔離環境獨立使用） |
| **python-audio-separator** | https://github.com/nomadkaraoke/python-audio-separator | MIT License | 選配隔離人聲／背景分離引擎（安裝於 `bin/audio_separator/.venv`，不污染主環境） |
| **Music-Source-Separation-Training (MSST) / BS-RoFormer / Mel-Band-RoFormer** | https://github.com/ZFTurbo/Music-Source-Separation-Training | MIT License | 選配人聲分離、去混響、降噪與去合聲模型架構與權重（經由 `audio-separator` 按需下載於 `bin/audio_separator/models/`） |
| **Demucs (HTDemucs v4)** | https://github.com/adefossez/demucs | MIT License | 選配四軌／六軌樂器分離模型（經由 `audio-separator` 整合呼叫） |
| **PyTorch / torchaudio** | https://pytorch.org/ | BSD 3-Clause License | 選配隔離子環境（`bin/cohere_transcribe/`、`bin/audio_separator/`、`bin/custom_asr/`）之深度學習推論框架 |
| **soundfile (libsndfile)** | https://github.com/bastibe/python-soundfile | BSD 3-Clause / LGPL v2.1+ | 雙模型集成波形融合與無損音檔讀寫（隔離環境使用） |
| **sherpa-onnx** | https://github.com/k2-fsa/sherpa-onnx | Apache License 2.0 | 選配離線語者分離（Speaker Diarization）與聲紋抽取推論引擎（隔離於 `bin/diarization/.venv`，免 PyTorch） |
| **pyannote/segmentation-3.0** | https://github.com/k2-fsa/sherpa-onnx/releases/tag/speaker-segmentation-models | MIT License | 選配離線語者切分模型權重（免 Token 開源轉換版，按需下載至 `bin/diarization/models/`） |
| **3D-Speaker CAM++ / ERes2Net** | https://github.com/modelscope/3D-Speaker | Apache License 2.0 | 選配離線中英雙語聲紋特徵模型權重（按需下載至 `bin/diarization/models/`） |

---

## 四、社群素材與語音致謝（Community Material & Voice Acknowledgments）

- **社群素材與語音致謝**：感謝 X 使用者 **彼得與狼（@tn604000）** 建置的 [灰妲語音博物館（dada-vtuber-button.vercel.app）](https://dada-vtuber-button.vercel.app) 提供片段參考，並感謝語音本尊 **灰妲（[@ReLiveDaDa](https://www.youtube.com/@ReLiveDaDa)）**。相關音效（`assets/sfx/`）僅作本機趣味彩蛋致謝用途，**不適用本專案之 MIT License 授權**，所有語音權利均歸原權利人所有且不代表官方背書；若權利人有任何調整或移除需求，請透過 Issue／聯絡管道告知，我們將立即配合處理。

---

## MIT License 通用條款摘要（適用於本專案及上述 MIT 授權元件）

```text
Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
