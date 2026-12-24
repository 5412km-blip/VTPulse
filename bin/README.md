# `bin/` 選配預編譯二進位檔與隔離環境說明

為保持 Git 原始碼庫輕量並清楚區隔第三方授權，本資料夾內的大型預編譯執行檔、DLL 與隔離虛擬環境皆已列入 `.gitignore`，**不會直接提交至 Git 原始碼庫**。

## 取得方式

1. **GitHub Releases 預編譯資源包（推薦）**：於本專案 GitHub Releases 頁面下載對應版本的 `bin-windows-x64.zip` 並解壓至本目錄。
2. **自行從上游官方 Release 取得**：
   - **Const-me/Whisper DirectCompute GPU（AMD／Intel／NVIDIA 全顯卡加速）**：下載自 [Const-me/Whisper](https://github.com/Const-me/Whisper/releases)，將 `main.exe`、`Whisper.dll`、`lz4.txt` 放於 `bin/whisper_gpu/`。
   - **whisper.cpp / ggml CLI（本機備援語音轉錄）**：下載自 [ggml-org/whisper.cpp](https://github.com/ggml-org/whisper.cpp/releases)，將 `whisper-cli.exe`、`whisper.dll`、`ggml*.dll`、`SDL2.dll` 等放於 `bin/`。
3. **隔離式重型 AI 工具（於主程式內按需自動建置）**：
   - `bin/audio_separator/`：人聲／背景分離隔離環境（BS-RoFormer／HTDemucs）
   - `bin/cohere_transcribe/`：Cohere Transcribe 2 隔離轉錄環境
   - `bin/custom_asr/`：使用者自訂 ASR 模型隔離環境
   - `bin/streamlink/`：選配 Twitch 直播側錄去廣告引擎（官方 `streamlink/windows-builds` 可攜式版），由環境健檢一鍵下載；整個子樹（含 `.exe`、`.dll`、`.py`、`.txt`、`.json`）皆已列入 `.gitignore` 與釋出包排除清單，不隨原始碼庫或釋出包散佈。
   - `bin/cuda_runtime/`：由 Whisper 分頁或系統設定一鍵下載與 CTranslate2 版本相符的 NVIDIA CUDA 執行 DLL。僅本機模式會阻擋下載；目錄不隨附於原始碼庫或釋出包。此 NVIDIA 專有套件可能需要下載數百 MB，使用前請檢視 NVIDIA CUDA／cuDNN 授權。

> 若未放置上述預編譯檔，VTPulse 仍可透過 `faster-whisper`（CUDA／CPU）正常運作，不會導致啟動失敗。
> 若您要將包含 `bin/` 預編譯檔的發行包分享給他人，請務必一併保留專案根目錄的 [THIRD_PARTY_LICENSES.md](../THIRD_PARTY_LICENSES.md)。
