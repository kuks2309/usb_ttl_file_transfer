@echo off
REM Receiver launcher — opens COM port, waits for incoming file, verifies + extracts ZIPs.
REM Usage:   run_recv.bat [COM_PORT]   (default COM5)
setlocal
set "PY=C:\Users\kuks2\AppData\Local\Programs\Python\Python312\python.exe"
set "PCFT=%~dp0pcft.py"
set "OUT=%~dp0received"
set "PORT=%~1"
if "%PORT%"=="" set "PORT=COM5"

echo === pcft RECEIVER ===
echo Port    : %PORT%
echo Out dir : %OUT%
echo (Ctrl+C to stop)
echo.

"%PY%" "%PCFT%" recv --port %PORT% --baud 921600 --timeout 10 ^
       --out-dir "%OUT%" --overwrite --verify-zip --extract ^
       --continuous --wait-forever

pause
endlocal
