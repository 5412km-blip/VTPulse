🌐 [繁體中文](README.md) | **English** | [日本語](README.ja.md) | [한국어](README.ko.md)

# VTPulse — Automated VTuber Stream Highlight Clipper & Media Toolkit

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

🏠 **Official Website & Quick Download**: [https://5412km-blip.github.io/VTPulse/](https://5412km-blip.github.io/VTPulse/) | 📦 **Latest Release (Windows ZIP)**: [GitHub Releases](https://github.com/5412km-blip/VTPulse/releases/latest)

**VTPulse** (backward-compatible with the legacy `vtuber_clipper` directory structure) combines **Rust (high-speed chat/heatmap pre-filtering with seamless pure-Python fallback) + Whisper (local speech-to-text) + Gemini / OpenAI-compatible / local Ollama (semantic highlight detection) + FFmpeg (speech-aligned lossless or frame-accurate clipping)**. It features a 4-language UI (Traditional Chinese / English / Japanese / Korean) and turns YouTube, Twitch, or Bilibili stream URLs into ready-to-edit highlight clips with timestamps and catchy titles.

---

## Five Main Tabs Overview

1. **Tab 1: 🎬 Stream Highlight Clipper** — Load URLs / cloud-only mode (no full VOD download required) / multi-range IN-OUT management, singing stream song-split mode, Step 1 hotspot pre-filtering → Step 2 AI highlight analysis → lossless or frame-accurate re-encode clipping, preview & trim, and NLE timeline export (FCPXML / EDL / XML).
2. **Tab 2: 🎙️ Vocal / BGM Separation** — Integrates isolated `bin/audio_separator/` environments (BS-RoFormer / Mel-Band RoFormer / HTDemucs), beginner-friendly 5-mode output selector, same-folder output option, and OBS multi-track auto-detection with one-click lossless track extraction.
3. **Tab 3: 📝 Video to SRT Subtitles** — Multi-engine local ASR (`faster-whisper`, `Const-me DirectCompute`, `whisper.cpp`, `openai-whisper`, isolated `Cohere Transcribe 2`, and custom ASR), forced lyrics/text alignment, bilingual/multilingual AI subtitle translation, and custom glossary proofreading.
4. **Tab 4: 📥 All-Platform Video Downloader** — Background multi-task queue for VODs, playlists, and channels with resume and duplicate protection.
5. **Tab 5: 🖼️ Image / GIF Downloader** — Batch image and GIF downloading from multiple URLs.

---

## 📊 Sheet Batch & Official Google Sheets Template (For VTPulse use)

- **📋 One-Click Official Template Copy**: [Copy the Official "For VTPulse use" Google Sheet Template](https://docs.google.com/spreadsheets/d/1FiD4LWdRxlclDhR69bvoRrtjI4aFYJPGQ0ulguu6hkw/copy)
  - Clicking the link creates a personal copy directly in **your own Google Drive** for customization (the master template is view-only, so users never overwrite one another).
- **✨ Key Highlights**:
  - **Personalization-Friendly Layout**: Core headers leave `A1` blank (reserved for the `🔄 Update` button and status dropdown pills), with `B1` `直播名稱/Stream Title`, `C1` `直播日期/Stream Date`, and `D1` `時間軸/Timestamps` (one stream per row, multiline wrapped). You can freely rename headers, reorder columns, or insert custom columns in your copy—in-place updates never overwrite your existing `A`-column statuses or `B`-column hyperlinks.
  - **Built-In 4-Language 2-in-1 Apps Script (No Google Sheets API Required)**: Integrates **Live Auto-Fetch (YouTube Data API v3)** and **VTPulse Bidirectional Sync (Web App)** with automatic Traditional Chinese / English / Japanese / Korean detection (also manually switchable from the top sheet menu). Stream dates follow the spreadsheet's timezone (adjust anytime via `File → Settings`).
- **⚡ 3-Step Quick Setup**:
  1. Click the `/copy` link above to create your personal copy (or open it from VTPulse **Sheet Batch → 📑 Templates**).
  2. In your copy, go to **Extensions → Apps Script → Deploy → New deployment → Web app** (**Execute as: Me**; **Who has access: Anyone**) to get the `.../exec` URL (we recommend setting a connection secret from the top sheet menu so your spreadsheet itself can remain private).
  3. Paste the `.../exec` URL (and secret) into the Webhook field in VTPulse Sheet Batch, then click **🔌 Test Connection** to start two-way reading and writeback.
- **💾 100% Offline Alternative (Local-Only Friendly)**: Prefer not to use a Google account, or running with **🔒 Local-Only Mode (`local_only`)** enabled? Export a local `.xlsx` template with the exact same structure in one click via VTPulse **Sheet Batch → 📑 Templates**.

---

## 🚀 3-Step Quick Start (Recommended for Windows)

1. **Download & Extract**: Visit the [Official Website](https://5412km-blip.github.io/VTPulse/) or [GitHub Releases](https://github.com/5412km-blip/VTPulse/releases/latest) to download the latest `VTPulse-x.x.x.zip` (or click the green **`Code` → `Download ZIP`** button on GitHub) and extract it to a clean ASCII folder path (e.g., `C:\VTPulse`).
2. **Double-Click to Launch**: Open the folder and double-click **`00_Windows Launch Tool.bat`** at the top (it automatically sets up `.venv`, installs dependencies, and creates a `VTPulse` desktop shortcut; on macOS run `00_macOS Launch Tool.command`, on Linux run `00_Linux Launch Tool.sh`).
3. **One-Click Environment Check & AI Setup**:
   - On first launch, if any required tools are missing, follow the **Environment Check Wizard** (you can switch UI language directly at the top right of the wizard).
   - To enable AI highlight detection, click **AI Settings** → **🔑 Get Free Key**, paste your API key, click **🔌 Test Connection**, and hit **Save & Apply**.

---

## Advanced Environment & Optional Components

### 1. Required Environment & Versions
- **Python**: **Python 3.11 recommended** (supports Python 3.9–3.12 inside an isolated `.venv`).
- **yt-dlp (Standalone Executable Preferred)**:
  - `yt-dlp >= 2025.10.22` requires Python 3.10+.
  - **Windows prioritizes standalone `yt-dlp.exe`** (bundles its own Python, independent of `.venv`; place in project root, `bin/yt-dlp.exe`, WinGet, or system `PATH`).
  - macOS / Linux users are also encouraged to install standalone `yt-dlp` via Homebrew or official releases.
- **FFmpeg**: Detected from system `PATH`, WinGet, project root, or `bin/`. Automatically detects NVIDIA NVENC / AMD AMF / Intel QSV / CPU `libx264` hardware encoders.
- **Node.js or Deno**: Used for JS signature solving on YouTube 1080p and members-only streams.
- **Rust Toolchain (`cargo`, Optional)**:
  - Only required if compiling `rust_core` from source.
  - **Pure-Python Fallback**: If `rust_core` is not compiled, VTPulse automatically falls back to pure Python with full functionality.

### 2. Manual Dependency Installation (`requirements.txt`)
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt

# Optional: 60fps hardware-accelerated trim preview (falls back to built-in Tkinter trimmer)
pip install "PySide6>=6.6.0,<7.0.0"

# Optional: Build rust_core accelerator from source (requires Rust toolchain)
pip install "maturin>=1.7.0,<2.0.0"
cd rust_core
maturin develop --release
cd ..
```

### 3. Launching & API Key Storage
1. Run the launcher for your OS:
   - **Windows (Verified)**: Double-click `00_Windows Launch Tool.bat` (or run `.\.venv\Scripts\python.exe converter.py`).
   - **macOS (Experimental)**: Run `chmod +x "00_macOS Launch Tool.command"` once, then double-click it.
   - **Linux (Experimental)**: Run `chmod +x "00_Linux Launch Tool.sh" && "./00_Linux Launch Tool.sh"`.
2. Open **AI Settings** in the main window to configure Gemini, OpenAI-compatible, or local Ollama endpoints. On Windows, API keys are stored in user environment variables (`GEMINI_API_KEY`) without writing plaintext key files into the project folder.

---

## Optional `bin/` Prebuilt Binaries

Large prebuilt binaries (`bin/whisper-cli.exe`, `bin/whisper.dll`, `bin/ggml*.dll`, `bin/whisper_gpu/`, and isolated tool `.venv` folders) are excluded from Git. See [bin/README.md](bin/README.md) for download options, or use `faster-whisper` (CUDA/CPU) directly without extra binaries.

For detailed architecture and full user documentation, see [PROGRAM_GUIDE.md](PROGRAM_GUIDE.md) (Traditional Chinese).

---

## Pre-Release Privacy & Leak Check

Before sharing or pushing code, run the built-in read-only compliance check (never modifies your local `config.json` or credentials):
```powershell
python scripts/pre_release_check.py
python scripts/pre_release_check.py --export-zip release_vtpulse_src.zip
```

---

## Disclaimer & Copyright Notice

- VTPulse is intended strictly for personal clipping workflows, research, and content you are legally authorized to use.
- Users are solely responsible for complying with the Terms of Service of each platform (YouTube, Twitch, X, Instagram, Bilibili, etc.), applicable copyright laws, and the derivative-work / clipping guidelines of individual creators and VTuber agencies.
- Do not use this tool for unauthorized commercial redistribution or to bypass paywalls, DRM, or access restrictions. The maintainers assume no liability for how individual users operate this software.

---

## License & Acknowledgments

Licensed under the **MIT License** — see [LICENSE](LICENSE) and [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md) (Traditional Chinese). Built with gratitude on [yt-dlp](https://github.com/yt-dlp/yt-dlp), [FFmpeg](https://ffmpeg.org/), [faster-whisper](https://github.com/SYSTRAN/faster-whisper), [whisper.cpp](https://github.com/ggerganov/whisper.cpp), [Const-me/Whisper](https://github.com/Const-me/Whisper), [python-audio-separator](https://github.com/nomadkaraoke/python-audio-separator), [BS-RoFormer / Mel-Band RoFormer](https://github.com/ZFTurbo/Music-Source-Separation-Training), [HTDemucs](https://github.com/facebookresearch/demucs), [Cohere Transcribe](https://huggingface.co/CohereLabs), and [PySide6](https://doc.qt.io/qtforpython-6/).

- **Community Material & Voice Acknowledgments**: Special thanks to X user **彼得與狼 (@tn604000)** for building the [DaDa Voice Museum (dada-vtuber-button.vercel.app)](https://dada-vtuber-button.vercel.app) as a clip reference, and to the voice talent **灰妲 ([@ReLiveDaDa](https://www.youtube.com/@ReLiveDaDa))**. Related audio clips are included solely as a local fun Easter egg tribute and do not imply official endorsement; if any rights holder requests adjustment or removal, please let us know via GitHub Issues or contact channels.

---

## 💬 Feedback & Support

Choose any of the three direct channels below (**no GitHub account required** for the Google Form):

- 📝 **No GitHub Account: Experience Feedback & Issue Report (Google Form)** — [**Open Google Form**](https://forms.gle/W8M8junZjNhEzd7w7) (**No GitHub account or login required** — submit bug reports, questions, or suggestions right away)
- 💡 **Feature Requests & Community Q&A (GitHub Discussions)** — [**Visit GitHub Discussions**](https://github.com/5412km-blip/VTPulse/discussions) (**Browse publicly without logging in**; sign in to propose ideas, vote on features, or share workflows)
- 🐛 **Report a Bug (GitHub Issue Form)** — [**Open GitHub Issue Form**](https://github.com/5412km-blip/VTPulse/issues/new/choose) (**GitHub sign-in required** — structured bug report with OS, module, and reproduction steps for fix tracking)
