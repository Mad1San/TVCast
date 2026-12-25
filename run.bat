@echo off
setlocal EnableExtensions
chcp 65001 >nul
title TVCast
cd /d "%~dp0"

rem --- Add common install locations to PATH ---
set "PATH=%LOCALAPPDATA%\Programs\Python\Python313;%LOCALAPPDATA%\Programs\Python\Python313\Scripts;%LOCALAPPDATA%\Programs\Python\Launcher;%LOCALAPPDATA%\Microsoft\WinGet\Links;%PATH%"

rem --- Locate ffmpeg inside the winget (Gyan) package, if present ---
for /d %%D in ("%LOCALAPPDATA%\Microsoft\WinGet\Packages\Gyan.FFmpeg*") do (
    if exist "%%~fD\bin\ffmpeg.exe" set "PATH=%%~fD\bin;%PATH%"
    for /d %%E in ("%%~fD\ffmpeg-*") do (
        if exist "%%~fE\bin\ffmpeg.exe" set "PATH=%%~fE\bin;%PATH%"
    )
)

rem --- Detect the LAN IPv4 address that has a default gateway ---
set "TVCAST_HOST="
for /f "usebackq delims=" %%I in (`powershell -NoProfile -Command "(Get-NetIPConfiguration ^| Where-Object { $_.IPv4DefaultGateway -ne $null }).IPv4Address.IPAddress ^| Select-Object -First 1"`) do set "TVCAST_HOST=%%I"
if defined TVCAST_HOST (
    echo TVCAST_HOST=%TVCAST_HOST%
) else (
    echo [!] Could not detect LAN IP, falling back to hostname.
)

rem --- fontconfig: map Helvetica to Arial so drawtext works ---
if exist "%~dp0windows-fonts.conf" set "FONTCONFIG_FILE=%~dp0windows-fonts.conf"

rem --- Find Python ---
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (
    where python >nul 2>nul && set "PY=python"
)
if not defined PY (
    echo [!] Python not found. Run install.bat first.
    pause
    exit /b 1
)

rem --- Dependency checks ---
where ffmpeg >nul 2>nul
if errorlevel 1 (
    echo [!] ffmpeg not found. Run install.bat, then reopen this window.
    pause
    exit /b 1
)
where ffprobe >nul 2>nul || echo [!] ffprobe not found - direct mp4 may fail.
where yt-dlp  >nul 2>nul || echo [!] yt-dlp not found - YouTube/Twitch will fail.

echo.
echo Starting TVCast server...
echo Panel: http://localhost:7730
echo Press Ctrl+C to stop.
echo.

start "" "http://localhost:7730"
%PY% app.py
pause
