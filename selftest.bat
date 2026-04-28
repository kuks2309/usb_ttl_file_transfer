@echo off
:: Same-PC self-test using two USB-TTL adapters cross-wired (COM3 to COM5).
:: Spawns receiver in a new window, then runs sender in this one.
setlocal
set "PY=C:\Users\kuks2\AppData\Local\Programs\Python\Python312\python.exe"
set "PCFT=%~dp0pcft.py"
set "OUT=%~dp0received"

if "%~1"=="" (
  echo Usage: selftest.bat [file_to_send]
  echo Example: selftest.bat "C:\path\to\some.zip"
  pause
  exit /b 1
)

start "pcft RECEIVER (COM5)" cmd /k "%PY%" "%PCFT%" recv --port COM5 --baud 921600 --timeout 10 --out-dir "%OUT%" --overwrite --verify-zip --extract --continuous --wait-forever

:: give receiver a moment to open the port
timeout /t 2 /nobreak >nul

"%PY%" "%PCFT%" send --port COM3 --baud 921600 --chunk 16384 --timeout 10 --file "%~1"

echo.
echo (Receiver window stays open - close it manually when done)
pause
endlocal
