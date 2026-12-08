@echo off
setlocal
cd /d "%~dp0"
title tele-backup - cai dat chay ngam

rem --- Tim Python (uu tien py launcher cua python.org) ---
set "PYW="
set "PY="
for /f "delims=" %%i in ('where pyw 2^>nul') do if not defined PYW set "PYW=%%i"
if defined PYW (
  set "PY=py"
) else (
  for /f "delims=" %%i in ('where pythonw 2^>nul') do if not defined PYW set "PYW=%%i"
  set "PY=python"
)
if not defined PYW (
  echo [!] Khong tim thay Python. Cai Python 3 tu python.org, nho tick "Add python.exe to PATH".
  pause
  exit /b 1
)

if not exist config.ini (
  echo [!] Chua co config.ini. Copy config.example.ini thanh config.ini, dien bot_token va chat_id truoc.
  pause
  exit /b 1
)

echo Gui tin nhan thu len Telegram...
%PY% backup.py --test
if errorlevel 1 (
  echo [!] Gui thu that bai - xem loi o tren roi sua config.ini.
  pause
  exit /b 1
)

rem --- Tao shortcut trong thu muc Startup: tu chay ngam moi lan dang nhap ---
powershell -NoProfile -ExecutionPolicy Bypass -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Startup')+'\tele-backup.lnk'); $s.TargetPath='%PYW%'; $s.Arguments=[char]34+'%~dp0backup.py'+[char]34; $s.WorkingDirectory='%~dp0'; $s.Description='tele-backup'; $s.Save()"
if errorlevel 1 (
  echo [!] Khong tao duoc shortcut Startup.
  pause
  exit /b 1
)

rem --- Tat ban dang chay (neu co) roi chay ban moi, an cua so ---
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like ('*' + '%~dp0' + 'backup.py*') } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
start "" "%PYW%" "%~dp0backup.py"

echo.
echo [OK] Xong! tele-backup dang chay ngam va se tu chay moi khi bat may.
echo      Log: %~dp0tele-backup.log
echo      Cap nhat code xong thi chay lai file nay de khoi dong lai.
echo      Go bo: chay uninstall_autostart_windows.bat
pause
