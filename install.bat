@echo off
setlocal EnableExtensions
title TVCast - Install
cd /d "%~dp0"

echo ==================================================
echo   TVCast - installing dependencies for Windows
echo ==================================================
echo.

where winget >nul 2>nul
if errorlevel 1 (
    echo [!] winget was not found.
    echo     Install "App Installer" from Microsoft Store, or install manually:
    echo       - Python 3.13  https://www.python.org/downloads/windows/
    echo       - ffmpeg      https://www.gyan.dev/ffmpeg/builds/
    echo       - yt-dlp      https://github.com/yt-dlp/yt-dlp/releases
    echo       - deno        https://deno.com/
    echo     Then add them to PATH and run run.bat.
    pause
    exit /b 1
)

call :install "Python.Python.3.13" "Python 3.13"
call :install "Gyan.FFmpeg"        "ffmpeg + ffprobe"
call :install "yt-dlp.yt-dlp"      "yt-dlp"
call :install "DenoLand.Deno"      "deno"

rem --- Python packages required on Windows (zoneinfo needs tzdata) ---
echo [*] Installing Python package: tzdata ...
set "PATH=%LOCALAPPDATA%\Programs\Python\Python313;%LOCALAPPDATA%\Programs\Python\Python313\Scripts;%LOCALAPPDATA%\Programs\Python\Launcher;%PATH%"
py -3 -m pip install --upgrade --quiet tzdata 2>nul
if errorlevel 1 python -m pip install --upgrade --quiet tzdata 2>nul
if errorlevel 1 echo     [!] Could not install tzdata. After reopening this window run: pip install tzdata

echo.
echo Done. Close this window, then double-click run.bat.
pause
exit /b 0

:install
echo [*] Installing %~2 ...
winget install --id %~1 -e --source winget --accept-package-agreements --accept-source-agreements --silent
if errorlevel 1 echo     [!] Could not install %~2 ^(maybe already installed^)
echo.
exit /b 0
