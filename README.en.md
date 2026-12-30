🌐 [繁體中文](README.md) | **English** | [日本語](README.ja.md) | [한국어](README.ko.md)

# VTPulse — Automated VTuber Stream Highlight Clipper & Media Toolkit

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**VTPulse** (backward-compatible with the legacy `vtuber_clipper` directory structure) combines **Rust (high-speed chat/heatmap pre-filtering with seamless pure-Python fallback) + Whisper (local speech-to-text) + Gemini / OpenAI-compatible / local Ollama (semantic highlight detection) + FFmpeg (speech-aligned lossless or frame-accurate clipping)**. It features a 4-language UI (Traditional Chinese / English / Japanese / Korean) and turns YouTube, Twitch, or Bilibili stream URLs into ready-to-edit highlight clips with timestamps and catchy titles.

---

## Five Main Tabs Overview

1. **Tab 1: 🎬 Stream Highlight Clipper** — Load URLs / cloud-only mode (no full VOD download required) / multi-range IN-OUT management, singing stream song-split mode, Step 1 hotspot pre-filtering → Step 2 AI highlight analysis → lossless or frame-accurate re-encode clipping, preview & trim, and NLE timeline export (FCPXML / EDL / XML).
2. **Tab 2: 🎙️ Vocal / BGM Separation** — Integrates isolated `bin/audio_separator/` environments (BS-RoFormer / Mel-Band RoFormer / HTDemucs), beginner-friendly 5-mode output selector, same-folder output option, and OBS multi-track auto-detection with one-click lossless track extraction.
3. **Tab 3: 📝 Video to SRT Subtitles** — Multi-engine local ASR (`faster-whisper`, `Const-me DirectCompute`, `whisper.cpp`, `openai-whisper`, isolated `Cohere Transcribe 2`, and custom ASR), forced lyrics/text alignment, bilingual/multilingual AI subtitle translation, and custom glossary proofreading.
4. **Tab 4: 📥 All-Platform Video Downloader** — Background multi-task queue for VODs, playlists, and channels with resume and duplicate protection.
5. **Tab 5: 🖼️ Image / GIF Downloader** — Batch image and GIF downloading from multiple URLs.

---

## 🚀 3-Step Quick Start (Recommended for Windows)

1. **Download & Extract**: Click the green **`Code` → `Download ZIP`** button on GitHub and extract it to any folder.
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

## License & Acknowledgments

Licensed under the **MIT License** — see [LICENSE](LICENSE) and [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md) (Traditional Chinese). Built with gratitude on [yt-dlp](https://github.com/yt-dlp/yt-dlp), [FFmpeg](https://ffmpeg.org/), [faster-whisper](https://github.com/SYSTRAN/faster-whisper), [whisper.cpp](https://github.com/ggerganov/whisper.cpp), [Const-me/Whisper](https://github.com/Const-me/Whisper), [python-audio-separator](https://github.com/nomadkaraoke/python-audio-separator), [BS-RoFormer / Mel-Band RoFormer](https://github.com/ZFTurbo/Music-Source-Separation-Training), [HTDemucs](https://github.com/facebookresearch/demucs), [Cohere Transcribe](https://huggingface.co/CohereLabs), and [PySide6](https://doc.qt.io/qtforpython-6/).

- **Community Material & Voice Acknowledgments**: Special thanks to X user **彼得與狼 (@tn604000)** for building the [DaDa Voice Museum (dada-vtuber-button.vercel.app)](https://dada-vtuber-button.vercel.app) as a clip reference, and to the voice talent **灰妲 ([@ReLiveDaDa](https://www.youtube.com/@ReLiveDaDa))**. Related audio clips are included solely as a local fun Easter egg tribute and do not imply official endorsement; if any rights holder requests adjustment or removal, please let us know via GitHub Issues or contact channels.
