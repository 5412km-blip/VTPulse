#!/usr/bin/env bash
set -u

# Move to the project directory (handles spaces in folder/file names)
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR" || exit 1

# Ensure Homebrew PATH is available on Apple Silicon & Intel Macs
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

# Helper: always list packages and ask user confirmation before modifying system Homebrew
confirm_brew_install() {
    local pkgs="$*"
    echo
    echo "[Homebrew Notice] The following system-level packages are missing:"
    echo "  -> $pkgs"
    echo "Installing them uses Homebrew (system-level), unlike Python packages which stay inside .venv."
    read -r -p "Run 'brew install $pkgs' now? [y/N]: " ans
    case "$ans" in
        [yY]|[yY][eE][sS])
            brew install $pkgs
            return $?
            ;;
        *)
            echo "[Skipped] Skipped Homebrew install for: $pkgs"
            return 1
            ;;
    esac
}

VENV_DIR="$SCRIPT_DIR/.venv"
VENV_PY="$VENV_DIR/bin/python"
UV_BIN=""
USE_UV_PIP=0
SYS_PY=""

check_venv_python() {
    [ -x "$VENV_PY" ] && "$VENV_PY" -c "import sys; raise SystemExit(0 if (3, 9) <= sys.version_info[:2] <= (3, 12) else 1)" >/dev/null 2>&1
}

detect_system_python() {
    SYS_PY=""
    local cand
    for cand in python3.11 python3.12 python3.10 python3.9 python3; do
        if command -v "$cand" >/dev/null 2>&1; then
            if "$cand" -c "import sys, venv, tkinter; raise SystemExit(0 if (3, 9) <= sys.version_info[:2] <= (3, 12) else 1)" >/dev/null 2>&1; then
                SYS_PY="$cand"
                return 0
            fi
        fi
    done
    return 1
}

find_uv() {
    UV_BIN=""
    local cand
    for cand in \
        "$SCRIPT_DIR/bin/uv" \
        "$SCRIPT_DIR/bin/audio_separator/uv" \
        "$SCRIPT_DIR/bin/cohere_transcribe/uv" \
        "$SCRIPT_DIR/bin/custom_asr/uv"; do
        if [ -x "$cand" ]; then
            UV_BIN="$cand"
            return 0
        fi
    done
    if command -v uv >/dev/null 2>&1; then
        UV_BIN="$(command -v uv)"
        return 0
    fi
    for cand in "$HOME/.local/bin/uv" "$HOME/.cargo/bin/uv"; do
        if [ -x "$cand" ]; then
            UV_BIN="$cand"
            return 0
        fi
    done
    return 1
}

install_uv() {
    if command -v curl >/dev/null 2>&1; then
        echo "[1/3] Installing official uv (isolated Python 3.11 manager)..."
        curl -LsSf https://astral.sh/uv/install.sh | sh || true
    fi
    find_uv
}

# Layer 1: Existing .venv integrity & version auto-heal
if ! check_venv_python; then
    if [ -e "$VENV_DIR" ]; then
        echo "[WARN] Existing .venv is incomplete or uses an unsupported Python version (supported: 3.9 - 3.12)."
        echo "[WARN] Removing invalid .venv and rebuilding automatically..."
        rm -rf "$VENV_DIR"
    fi

    echo "========================================================"
    echo " VTPulse (macOS - Experimental) - First-time Auto Setup"
    echo " Recommended Python: 3.11 (compatible with 3.9 - 3.12)"
    echo "========================================================"
    echo

    VENV_CREATED=0

    # Layer 2: System Python detection (strict 3.9 - 3.12 with venv + tkinter)
    if detect_system_python; then
        echo "[1/3] Creating virtual environment (.venv) with $SYS_PY..."
        if "$SYS_PY" -m venv "$VENV_DIR" && check_venv_python; then
            VENV_CREATED=1
        else
            echo "[ERROR] Failed to create a valid .venv with $SYS_PY."
            rm -rf "$VENV_DIR"
            read -r -p "Press Enter to close..."
            exit 1
        fi
    else
        echo "[INFO] No compatible system Python (3.9 - 3.12 with venv & tkinter) found."
        echo "[INFO] VTPulse will automatically provision an isolated Python 3.11 environment via uv."
        echo "[INFO] Your existing system Python will NOT be removed or modified."

        # Layer 3: Standalone Python 3.11 via uv
        if find_uv || install_uv; then
            echo "[1/3] Creating isolated Python 3.11 virtual environment (.venv) with uv..."
            if "$UV_BIN" venv --python 3.11 --seed "$VENV_DIR" && check_venv_python; then
                VENV_CREATED=1
                USE_UV_PIP=1
            else
                echo "[WARN] uv failed to create a valid Python 3.11 .venv. Cleaning up and trying Homebrew fallback..."
                rm -rf "$VENV_DIR"
            fi
        fi
    fi

    # Layer 4: Native macOS fallback (interactive Homebrew confirmation)
    if [ "$VENV_CREATED" -eq 0 ]; then
        if command -v brew >/dev/null 2>&1; then
            if confirm_brew_install python@3.11 python-tk@3.11; then
                export PATH="/opt/homebrew/opt/python@3.11/bin:/usr/local/opt/python@3.11/bin:$PATH"
                if detect_system_python; then
                    echo "[1/3] Creating virtual environment (.venv) with $SYS_PY..."
                    if "$SYS_PY" -m venv "$VENV_DIR" && check_venv_python; then
                        VENV_CREATED=1
                    else
                        echo "[ERROR] Failed to create a valid .venv with $SYS_PY."
                        rm -rf "$VENV_DIR"
                        read -r -p "Press Enter to close..."
                        exit 1
                    fi
                fi
            fi
        fi
    fi

    if [ "$VENV_CREATED" -eq 0 ] || ! check_venv_python; then
        rm -rf "$VENV_DIR"
        echo "[ERROR] Could not provision a compatible Python (3.9 - 3.12; Python 3.11 recommended)."
        echo "Please install Homebrew (https://brew.sh) and run: brew install python@3.11 python-tk@3.11 ffmpeg yt-dlp"
        read -r -p "Press Enter to close..."
        exit 1
    fi

    echo "[2/3] Installing required Python packages from requirements.txt..."
    if [ "$USE_UV_PIP" -eq 1 ] && [ -n "$UV_BIN" ]; then
        if ! "$UV_BIN" pip install --python "$VENV_PY" -r "$SCRIPT_DIR/requirements.txt"; then
            echo "[WARN] uv pip install failed; falling back to standard pip..."
            "$VENV_PY" -m pip install --upgrade pip
            "$VENV_PY" -m pip install -r "$SCRIPT_DIR/requirements.txt" || {
                echo "[WARN] Some packages in requirements.txt failed to install. Continuing with fallback mode..."
            }
        fi
    else
        "$VENV_PY" -m pip install --upgrade pip
        "$VENV_PY" -m pip install -r "$SCRIPT_DIR/requirements.txt" || {
            echo "[WARN] Some packages in requirements.txt failed to install. Continuing with fallback mode..."
        }
    fi

    echo "[2.5/3] Installing optional PySide6 hardware-accelerated trim preview..."
    if [ "$USE_UV_PIP" -eq 1 ] && [ -n "$UV_BIN" ]; then
        if ! "$UV_BIN" pip install --python "$VENV_PY" "PySide6>=6.6.0,<7.0.0"; then
            "$VENV_PY" -m pip install "PySide6>=6.6.0,<7.0.0" || {
                echo "[INFO] Optional PySide6 skipped; built-in Tkinter trim preview will be used automatically."
            }
        fi
    else
        "$VENV_PY" -m pip install "PySide6>=6.6.0,<7.0.0" || {
            echo "[INFO] Optional PySide6 skipped; built-in Tkinter trim preview will be used automatically."
        }
    fi

    echo "[INFO] Note: If precompiled rust_core is not present, VTPulse automatically falls back to pure Python."
fi

# Pre-launch guardrail: ensure .venv Python exists
if [ ! -x "$VENV_PY" ]; then
    echo "[ERROR] Virtual environment Python executable is missing: $VENV_PY"
    echo "[ERROR] Please re-run this launcher to rebuild .venv."
    read -r -p "Press Enter to close..."
    exit 1
fi

# Check FFmpeg & standalone yt-dlp (prefer Homebrew/standalone binary over pip yt-dlp)
if ! command -v ffmpeg >/dev/null 2>&1 && [ ! -x "$SCRIPT_DIR/ffmpeg" ] && [ ! -x "$SCRIPT_DIR/bin/ffmpeg" ]; then
    if command -v brew >/dev/null 2>&1; then
        confirm_brew_install ffmpeg || true
    else
        echo "[WARN] FFmpeg not found. Please install it via Homebrew: brew install ffmpeg"
    fi
fi

if ! command -v yt-dlp >/dev/null 2>&1 && [ ! -x "$SCRIPT_DIR/yt-dlp" ] && [ ! -x "$SCRIPT_DIR/bin/yt-dlp" ] && [ ! -x "$SCRIPT_DIR/.venv/bin/yt-dlp" ]; then
    if command -v brew >/dev/null 2>&1; then
        confirm_brew_install yt-dlp || true
    fi
    if ! command -v yt-dlp >/dev/null 2>&1; then
        if "$VENV_PY" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >/dev/null 2>&1; then
            "$VENV_PY" -m pip install -U yt-dlp || true
        else
            echo "[WARN] yt-dlp not found. Note: yt-dlp >= 2025.10.22 requires Python 3.10+; please install standalone yt-dlp via Homebrew."
        fi
    fi
fi

# Verify tkinter availability on macOS
if ! "$VENV_PY" -c "import tkinter" >/dev/null 2>&1; then
    echo "[ERROR] Python tkinter module is missing on macOS."
    echo "Please run: brew install python-tk@3.11 (matching your Python version) and retry."
    read -r -p "Press Enter to close..."
    exit 1
fi

export PATH="$SCRIPT_DIR/.venv/bin:$PATH"
"$VENV_PY" "$SCRIPT_DIR/converter.py" "$@"
RC=$?
if [ "$RC" -ne 0 ]; then
    echo
    echo "[ERROR] Program exited abnormally (code $RC)."
    read -r -p "Press Enter to close..."
fi
exit "$RC"
