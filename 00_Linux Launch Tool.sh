#!/usr/bin/env bash
set -u

# Move to the project directory (handles spaces in folder/file names)
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR" || exit 1

VENV_PY="$SCRIPT_DIR/.venv/bin/python"

if [ ! -x "$VENV_PY" ]; then
    echo "========================================================"
    echo " VTPulse (Linux - Experimental) - First-time Auto Setup"
    echo " Recommended Python: 3.11 (compatible with 3.9 - 3.12)"
    echo "========================================================"
    echo

    SYS_PY=""
    for cand in python3.11 python3.12 python3.10 python3.9 python3; do
        if command -v "$cand" >/dev/null 2>&1; then
            if "$cand" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)" >/dev/null 2>&1; then
                SYS_PY="$cand"
                break
            fi
        fi
    done

    if [ -z "$SYS_PY" ]; then
        echo "[ERROR] Python 3.9+ not found (Python 3.11 recommended)."
        echo "Debian/Ubuntu: sudo apt update && sudo apt install -y python3 python3-venv python3-tk ffmpeg"
        echo "Fedora:        sudo dnf install -y python3 python3-tkinter ffmpeg"
        echo "Arch:          sudo pacman -S python tk ffmpeg"
        read -r -p "Press Enter to close..."
        exit 1
    fi

    echo "[1/3] Creating virtual environment (.venv) with $SYS_PY..."
    "$SYS_PY" -m venv "$SCRIPT_DIR/.venv" || {
        echo "[ERROR] Failed to create .venv (on Debian/Ubuntu, install python3-venv first)."
        read -r -p "Press Enter to close..."
        exit 1
    }

    echo "[2/3] Installing required Python packages from requirements.txt..."
    "$VENV_PY" -m pip install --upgrade pip
    "$VENV_PY" -m pip install -r "$SCRIPT_DIR/requirements.txt" || {
        echo "[WARN] Some packages in requirements.txt failed to install. Continuing with fallback mode..."
    }

    echo "[2.5/3] Installing optional PySide6 hardware-accelerated trim preview..."
    "$VENV_PY" -m pip install "PySide6>=6.6.0,<7.0.0" || {
        echo "[INFO] Optional PySide6 skipped; built-in Tkinter trim preview will be used automatically."
    }

    echo "[INFO] Note: If precompiled rust_core is not present, VTPulse automatically falls back to pure Python."
fi

# Check FFmpeg & standalone yt-dlp (prefer standalone binary over pip yt-dlp, especially on Python 3.9)
if ! command -v ffmpeg >/dev/null 2>&1 && [ ! -x "$SCRIPT_DIR/ffmpeg" ] && [ ! -x "$SCRIPT_DIR/bin/ffmpeg" ]; then
    echo "[WARN] FFmpeg not found in PATH."
    echo "  Debian/Ubuntu: sudo apt install -y ffmpeg"
    echo "  Fedora:        sudo dnf install -y ffmpeg"
    echo "  Arch:          sudo pacman -S ffmpeg"
fi

if ! command -v yt-dlp >/dev/null 2>&1 && [ ! -x "$SCRIPT_DIR/yt-dlp" ] && [ ! -x "$SCRIPT_DIR/bin/yt-dlp" ] && [ ! -x "$SCRIPT_DIR/.venv/bin/yt-dlp" ]; then
    if "$VENV_PY" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >/dev/null 2>&1; then
        echo "[Setup] Standalone yt-dlp not found. Installing yt-dlp into .venv (Python 3.10+)..."
        "$VENV_PY" -m pip install -U yt-dlp || true
    else
        echo "[WARN] yt-dlp not found. Note: yt-dlp >= 2025.10.22 requires Python 3.10+; please install standalone yt-dlp binary into PATH or ./bin/yt-dlp."
    fi
fi

# Verify tkinter availability on Linux
if ! "$VENV_PY" -c "import tkinter" >/dev/null 2>&1; then
    echo "[ERROR] Python tkinter module is missing."
    echo "  Debian/Ubuntu: sudo apt install -y python3-tk"
    echo "  Fedora:        sudo dnf install -y python3-tkinter"
    echo "  Arch:          sudo pacman -S tk"
    read -r -p "Press Enter to close..."
    exit 1
fi

export PATH="$SCRIPT_DIR/.venv/bin:$PATH"
"$VENV_PY" "$SCRIPT_DIR/converter.py"
RC=$?
if [ "$RC" -ne 0 ]; then
    echo
    echo "[ERROR] Program exited abnormally (code $RC)."
    read -r -p "Press Enter to close..."
fi
exit "$RC"
