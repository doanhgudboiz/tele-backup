@echo off
setlocal
title tele-backup - go chay ngam

del "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\tele-backup.lnk" 2>nul

rem --- Tat tien trinh tele-backup dang chay ---
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like ('*' + '%~dp0' + 'backup.py*') } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"

echo [OK] Da tat tele-backup va bo chay cung Windows.
echo      Muon chay lai: install_autostart_windows.bat
pause
