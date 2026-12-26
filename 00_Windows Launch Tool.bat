@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "VENV_DIR=%~dp0.venv"
set "VENV_PY=%~dp0.venv\Scripts\python.exe"
set "VENV_PYW=%~dp0.venv\Scripts\pythonw.exe"
set "UV_EXE="
set "USE_UV_PIP=0"
set "SYS_PY_EXE="
set "SYS_PY_ARG="
set "FOUND_UNSUPPORTED_PY=0"

REM ========================================================
REM  Layer 1: Existing .venv integrity & version auto-heal
REM ========================================================
if exist "%VENV_PY%" (
    "%VENV_PY%" -c "import sys; sys.exit(0 if (3, 9) <= sys.version_info[:2] <= (3, 12) else 1)" >nul 2>nul
    if not errorlevel 1 goto :check_tools_and_launch
    echo [WARN] Existing .venv is broken or uses an unsupported Python version ^(supported: 3.9 - 3.12^).
    echo [WARN] Removing invalid .venv and rebuilding automatically...
    call :cleanup_venv
    if errorlevel 1 goto :abort_with_pause
) else (
    if exist "%VENV_DIR%" (
        echo [WARN] Incomplete .venv directory detected ^(missing Scripts\python.exe^).
        echo [WARN] Cleaning up leftover .venv and rebuilding automatically...
        call :cleanup_venv
        if errorlevel 1 goto :abort_with_pause
    )
)

echo ========================================================
echo  VTPulse - First-time Environment Auto Setup
echo  Recommended Python: 3.11 ^(supported: 3.9 - 3.12^)
echo ========================================================
echo.

call :warn_non_ascii_path

REM ========================================================
REM  Layer 2: System Python detection (strict 3.9 - 3.12)
REM ========================================================
call :detect_system_python
if defined SYS_PY_EXE goto :create_venv_with_sys_py

if "%FOUND_UNSUPPORTED_PY%"=="1" (
    echo [INFO] Detected system Python outside the supported 3.9 - 3.12 range ^(e.g. 3.13 / 3.14 / 3.15 or ^<3.9^).
    echo [INFO] VTPulse will automatically set up an isolated Python 3.11 environment alongside it.
    echo [INFO] Your existing system Python will NOT be removed or modified.
) else (
    echo [INFO] No compatible system Python ^(3.9 - 3.12^) was found.
    echo [INFO] VTPulse will automatically set up an isolated Python 3.11 environment.
)
echo.

REM ========================================================
REM  Layer 3: Standalone Python 3.11 via uv (zero pollution)
REM ========================================================
call :find_uv
if not defined UV_EXE call :install_uv
if defined UV_EXE (
    echo [1/3] Creating isolated Python 3.11 virtual environment ^(.venv^) with uv...
    "%UV_EXE%" venv --python 3.11 --seed "%VENV_DIR%"
    if not errorlevel 1 (
        call :verify_venv_python
        if not errorlevel 1 (
            set "USE_UV_PIP=1"
            goto :install_packages
        )
    )
    echo [WARN] uv failed to create a valid Python 3.11 .venv. Cleaning up and trying Windows native fallback...
    call :cleanup_venv
)

REM ========================================================
REM  Layer 4: Native Windows fallback (py install -> winget)
REM ========================================================
where py >nul 2>nul
if not errorlevel 1 (
    py install --help >nul 2>nul
    if not errorlevel 1 (
        echo [1/3] Trying Python Install Manager: py install 3.11 ^(side-by-side^)...
        py install 3.11
        call :detect_system_python
        if defined SYS_PY_EXE goto :create_venv_with_sys_py
    )
)

where winget >nul 2>nul
if not errorlevel 1 (
    echo [1/3] Trying winget user-scope side-by-side install: Python 3.11...
    winget install -e --id Python.Python.3.11 --scope user --accept-package-agreements --accept-source-agreements
    if not errorlevel 1 (
        call :detect_system_python
        if defined SYS_PY_EXE goto :create_venv_with_sys_py
        echo.
        echo [INFO] Python 3.11 was installed via winget, but Windows has not refreshed its environment yet.
        echo [INFO] Please close this window and double-click the launcher again.
        echo [INFO] Your existing Python ^(if any^) was kept intact.
        goto :abort_with_pause
    )
    call :detect_system_python
    if defined SYS_PY_EXE goto :create_venv_with_sys_py
)

echo.
echo [ERROR] Could not provision a compatible Python ^(3.9 - 3.12^) automatically.
echo [INFO]  You do NOT need to uninstall your existing Python 3.13 / 3.14 / 3.15.
echo [INFO]  Please install Python 3.11.9 side-by-side from:
echo         https://www.python.org/downloads/release/python-3119/
echo [INFO]  Then double-click this launcher again.
goto :abort_with_pause

:create_venv_with_sys_py
if defined SYS_PY_ARG (
    echo [1/3] Creating virtual environment ^(.venv^) with %SYS_PY_EXE% %SYS_PY_ARG%...
    "%SYS_PY_EXE%" %SYS_PY_ARG% -m venv "%VENV_DIR%"
) else (
    echo [1/3] Creating virtual environment ^(.venv^) with "%SYS_PY_EXE%"...
    "%SYS_PY_EXE%" -m venv "%VENV_DIR%"
)
if errorlevel 1 goto :venv_create_failed
call :verify_venv_python
if errorlevel 1 goto :venv_create_failed
goto :install_packages

:venv_create_failed
echo.
echo [ERROR] Failed to create a valid virtual environment ^(.venv^).
echo [ERROR] Cleaning up incomplete .venv and aborting setup.
call :cleanup_venv
echo [INFO]  You do NOT need to uninstall your existing Python 3.13 / 3.14 / 3.15.
echo [INFO]  Please check your network/antivirus, or install Python 3.11.9 side-by-side from:
echo         https://www.python.org/downloads/release/python-3119/
goto :abort_with_pause

:install_packages
echo [2/3] Installing required Python packages from requirements.txt...
if "%USE_UV_PIP%"=="1" (
    call :install_req_with_uv
) else (
    call :install_req_with_pip
)

echo [2.5/3] Installing optional PySide6 hardware-accelerated trim preview...
if "%USE_UV_PIP%"=="1" (
    call :install_pyside6_with_uv
) else (
    call :install_pyside6_with_pip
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
if exist "%VENV_PYW%" (
    start "" /B "%VENV_PYW%" "%~dp0converter.py" %*
    exit /b 0
)
if not exist "%VENV_PY%" (
    echo [ERROR] Virtual environment Python executable is missing: "%VENV_PY%"
    echo [ERROR] Please re-run this launcher to rebuild .venv.
    goto :abort_with_pause
)
start "" /B "%VENV_PY%" "%~dp0converter.py" %*
exit /b 0

REM ========================================================
REM  Subroutines
REM ========================================================

:abort_with_pause
if not defined VTPULSE_NO_PAUSE pause
exit /b 1

:cleanup_venv
if not exist "%VENV_DIR%" exit /b 0
rmdir /s /q "%VENV_DIR%" >nul 2>nul
if exist "%VENV_DIR%" (
    echo [ERROR] Could not remove invalid .venv directory. Please close any running VTPulse/Python processes and retry.
    exit /b 1
)
exit /b 0

:verify_venv_python
if not exist "%VENV_PY%" exit /b 1
"%VENV_PY%" -c "import sys; sys.exit(0 if (3, 9) <= sys.version_info[:2] <= (3, 12) else 1)" >nul 2>nul
exit /b %errorlevel%

:warn_non_ascii_path
where powershell >nul 2>nul
if errorlevel 1 exit /b 0
set "VTP_ROOT=%~dp0"
powershell -NoProfile -Command "if ([System.Text.Encoding]::UTF8.GetByteCount($env:VTP_ROOT) -ne $env:VTP_ROOT.Length) { exit 1 } else { exit 0 }" >nul 2>nul
if errorlevel 1 (
    echo [WARN] Project path contains non-ASCII characters.
    echo        If native packages behave unexpectedly later, consider moving this folder to an ASCII-only path ^(e.g. C:\VTPulse^).
    echo.
)
exit /b 0

:detect_system_python
set "SYS_PY_EXE="
set "SYS_PY_ARG="
set "FOUND_UNSUPPORTED_PY=0"

where py >nul 2>nul
if not errorlevel 1 (
    call :try_py_launcher 3.11
    call :try_py_launcher 3.12
    call :try_py_launcher 3.10
    call :try_py_launcher 3.9
    if defined SYS_PY_EXE exit /b 0
    call py -c "import sys; sys.exit(0)" >nul 2>nul
    if not errorlevel 1 set "FOUND_UNSUPPORTED_PY=1"
)

where python >nul 2>nul
if not errorlevel 1 (
    call python -c "import sys; sys.exit(0 if (3, 9) <= sys.version_info[:2] <= (3, 12) else 1)" >nul 2>nul
    if not errorlevel 1 (
        set "SYS_PY_EXE=python"
        set "SYS_PY_ARG="
        exit /b 0
    )
    call python -c "import sys; sys.exit(0)" >nul 2>nul
    if not errorlevel 1 set "FOUND_UNSUPPORTED_PY=1"
)

call :try_python_exe "%LocalAppData%\Programs\Python\Python311\python.exe"
call :try_python_exe "%LocalAppData%\Programs\Python\Python312\python.exe"
call :try_python_exe "%LocalAppData%\Programs\Python\Python310\python.exe"
call :try_python_exe "%LocalAppData%\Programs\Python\Python39\python.exe"
call :try_python_exe "%ProgramFiles%\Python311\python.exe"
call :try_python_exe "%ProgramFiles%\Python312\python.exe"
exit /b 0

:try_py_launcher
if defined SYS_PY_EXE exit /b 0
call py -%~1 -c "import sys; sys.exit(0 if (3, 9) <= sys.version_info[:2] <= (3, 12) else 1)" >nul 2>nul
if not errorlevel 1 (
    set "SYS_PY_EXE=py"
    set "SYS_PY_ARG=-%~1"
)
exit /b 0

:try_python_exe
if defined SYS_PY_EXE exit /b 0
if not exist "%~1" exit /b 0
"%~1" -c "import sys; sys.exit(0 if (3, 9) <= sys.version_info[:2] <= (3, 12) else 1)" >nul 2>nul
if not errorlevel 1 (
    set "SYS_PY_EXE=%~1"
    set "SYS_PY_ARG="
)
exit /b 0

:find_uv
set "UV_EXE="
if exist "%~dp0bin\uv.exe" set "UV_EXE=%~dp0bin\uv.exe"
if defined UV_EXE exit /b 0
if exist "%~dp0bin\audio_separator\uv.exe" set "UV_EXE=%~dp0bin\audio_separator\uv.exe"
if defined UV_EXE exit /b 0
if exist "%~dp0bin\cohere_transcribe\uv.exe" set "UV_EXE=%~dp0bin\cohere_transcribe\uv.exe"
if defined UV_EXE exit /b 0
if exist "%~dp0bin\custom_asr\uv.exe" set "UV_EXE=%~dp0bin\custom_asr\uv.exe"
if defined UV_EXE exit /b 0
where uv >nul 2>nul
if not errorlevel 1 (
    for /f "delims=" %%U in ('where uv 2^>nul') do call :set_uv_if_empty "%%~U"
)
if defined UV_EXE exit /b 0
if exist "%USERPROFILE%\.local\bin\uv.exe" set "UV_EXE=%USERPROFILE%\.local\bin\uv.exe"
if defined UV_EXE exit /b 0
if exist "%USERPROFILE%\.cargo\bin\uv.exe" set "UV_EXE=%USERPROFILE%\.cargo\bin\uv.exe"
exit /b 0

:set_uv_if_empty
if not defined UV_EXE if exist "%~1" set "UV_EXE=%~1"
exit /b 0

:install_uv
where powershell >nul 2>nul
if errorlevel 1 exit /b 1
echo [1/3] Installing official uv ^(portable Python 3.11 manager^)...
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
call :find_uv
if defined UV_EXE exit /b 0

echo [INFO] Official uv installer did not yield uv.exe; trying direct standalone zip into bin\uv.exe...
if not exist "%~dp0bin" mkdir "%~dp0bin" >nul 2>nul
set "VTP_UV_DEST=%~dp0bin\uv.exe"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$arch = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { 'aarch64' } else { 'x86_64' }; $url = 'https://github.com/astral-sh/uv/releases/latest/download/uv-' + $arch + '-pc-windows-msvc.zip'; $zip = Join-Path $env:TEMP ('vtp_uv_' + $PID + '.zip'); $dir = Join-Path $env:TEMP ('vtp_uv_' + $PID); try { Invoke-WebRequest -Uri $url -OutFile $zip -UseBasicParsing; Expand-Archive -Path $zip -DestinationPath $dir -Force; $exe = Get-ChildItem -Path $dir -Recurse -Filter 'uv.exe' | Select-Object -First 1; if ($exe) { Copy-Item -Path $exe.FullName -Destination $env:VTP_UV_DEST -Force } } finally { Remove-Item -Path $zip,$dir -Recurse -Force -ErrorAction SilentlyContinue }"
call :find_uv
exit /b 0

:install_req_with_uv
"%UV_EXE%" pip install --python "%VENV_PY%" -r "%~dp0requirements.txt"
if not errorlevel 1 exit /b 0
echo [WARN] uv pip install failed; falling back to standard pip...
call :install_req_with_pip
exit /b 0

:install_req_with_pip
"%VENV_PY%" -m pip install --upgrade pip
"%VENV_PY%" -m pip install -r "%~dp0requirements.txt"
if errorlevel 1 (
    echo [WARN] Some packages in requirements.txt failed to install. Continuing with fallback mode...
)
exit /b 0

:install_pyside6_with_uv
"%UV_EXE%" pip install --python "%VENV_PY%" "PySide6>=6.6.0,<7.0.0"
if not errorlevel 1 exit /b 0
call :install_pyside6_with_pip
exit /b 0

:install_pyside6_with_pip
"%VENV_PY%" -m pip install "PySide6>=6.6.0,<7.0.0"
if errorlevel 1 (
    echo [INFO] Optional PySide6 skipped; built-in Tkinter trim preview will be used automatically.
)
exit /b 0
