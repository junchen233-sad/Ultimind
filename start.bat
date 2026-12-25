@echo off
title Ultimind
cd /d "%~dp0"
wsl -- bash -lc "cd \"$(wslpath -u '%~dp0.')\" && ./start.sh"
echo.
echo Ultimind stopped. Press any key to close.
pause >nul
