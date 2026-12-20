@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

if exist "%~dp0.venv\Scripts\python.exe" goto :check_tools_and_launch

echo ========================================================
echo  VTPulse - First-time Environment Auto Setup
echo  Recommended Python: 3.11 (supported: 3.9 - 3.12)
echo ========================================================
echo.

set "SYS_PY="
where py >nul 2>nul
if not errorlevel 1 (
    for %%V in (3.11 3.12 3.10 3.9) do (
        if not defined SYS_PY (
            py -%%V --version >nul 2>nul
            if not errorlevel 1 set "SYS_PY=py -%%V"
        )
    )
)
if not defined SYS_PY (
    where python >nul 2>nul
    if not errorlevel 1 (
        python -c "import sys; sys.exit(0 if (3,9) <= sys.version_info[:2] <= (3,12) else 1)" >nul 2>nul
        if not errorlevel 1 (
            set "SYS_PY=python"
        ) else (
            echo [ERROR] Unsupported Python version detected ^(e.g. 3.13+ or ^<3.9^).
            echo         Please install Python 3.11 ^(supported: 3.9 - 3.12^) and run again.
            pause
            exit /b 1
        )
    )
)

if not defined SYS_PY (
    echo [1/3] Python 3 not found. Installing recommended Python 3.11 via winget...
    where winget >nul 2>nul
    if not errorlevel 1 (
        winget install -e --id Python.Python.3.11 --accept-package-agreements --accept-source-agreements
        echo.
        echo Python 3.11 installed. Please close this window and double-click the launcher again.
        pause
        exit /b 0
    ) else (
        echo [ERROR] Python 3 not found and winget is unavailable. Please install Python 3.11 ^(or 3.9-3.12^) first.
        pause
        exit /b 1
    )
)

echo [1/3] Creating virtual environment (.venv) with %SYS_PY%...
%SYS_PY% -m venv "%~dp0.venv"
if errorlevel 1 (
    echo [ERROR] Failed to create .venv.
    pause
    exit /b 1
)

echo [2/3] Installing required Python packages from requirements.txt...
"%~dp0.venv\Scripts\python.exe" -m pip install --upgrade pip
"%~dp0.venv\Scripts\python.exe" -m pip install -r "%~dp0requirements.txt"
if errorlevel 1 (
    echo [WARN] Some packages in requirements.txt failed to install. Continuing with fallback mode...
)

echo [2.5/3] Installing optional PySide6 hardware-accelerated trim preview...
"%~dp0.venv\Scripts\python.exe" -m pip install "PySide6>=6.6.0,<7.0.0"
if errorlevel 1 (
    echo [INFO] Optional PySide6 skipped; built-in Tkinter trim preview will be used automatically.
)

echo [INFO] Note: If precompiled rust_core is not present, VTPulse automatically falls back to pure Python.

:check_tools_and_launch
set "NEED_FF=1"
where ffmpeg >nul 2>nul && set "NEED_FF=0"
if exist "%~dp0ffmpeg.exe" set "NEED_FF=0"
if exist "%~dp0bin\ffmpeg.exe" set "NEED_FF=0"
if exist "%LOCALAPPDATA%\Microsoft\WinGet\Links\ffmpeg.exe" set "NEED_FF=0"

REM Prefer standalone yt-dlp.exe (bundled Python, independent of .venv Python version)
set "NEED_YT=1"
if exist "%~dp0yt-dlp.exe" set "NEED_YT=0"
if exist "%~dp0bin\yt-dlp.exe" set "NEED_YT=0"
if exist "%LOCALAPPDATA%\Microsoft\WinGet\Links\yt-dlp.exe" set "NEED_YT=0"
where yt-dlp >nul 2>nul && set "NEED_YT=0"

if "%NEED_FF%"=="1" (
    where winget >nul 2>nul
    if not errorlevel 1 (
        echo [Setup] FFmpeg not found. Installing via winget...
        winget install -e --id Gyan.FFmpeg --accept-package-agreements --accept-source-agreements
    ) else (
        echo [WARN] FFmpeg not found and winget is unavailable. Please install FFmpeg or place ffmpeg.exe into this folder.
    )
)
if "%NEED_YT%"=="1" (
    where winget >nul 2>nul
    if not errorlevel 1 (
        echo [Setup] Standalone yt-dlp.exe not found. Installing via winget...
        winget install -e --id yt-dlp.yt-dlp --accept-package-agreements --accept-source-agreements
    ) else (
        echo [WARN] Standalone yt-dlp.exe not found and winget is unavailable. Please install yt-dlp.exe or place it into this folder.
    )
)

if exist "%~dp0VTPulse.exe" (
    start "" /B "%~dp0VTPulse.exe" %*
    exit /b 0
)
if exist "%~dp0.venv\Scripts\pythonw.exe" (
    start "" /B "%~dp0.venv\Scripts\pythonw.exe" "%~dp0converter.py" %*
    exit /b 0
)
start "" /B "%~dp0.venv\Scripts\python.exe" "%~dp0converter.py" %*
exit /b 0
