@echo off
REM Sender launcher.
REM Usage:
REM   run_send.bat <file>             -> uses default COM3
REM   run_send.bat <file> <COM_PORT>
REM   (or drag-and-drop a file onto run_send.bat)
setlocal
set "PY=C:\Users\kuks2\AppData\Local\Programs\Python\Python312\python.exe"
set "PCFT=%~dp0pcft.py"

if "%~1"=="" (
  echo Usage: run_send.bat ^<file^> [COM_PORT]
  echo        Or drag-and-drop a file onto this .bat
  pause
  exit /b 1
)

set "FILE=%~1"
set "PORT=%~2"
if "%PORT%"=="" set "PORT=COM3"

echo === pcft SENDER ===
echo Port : %PORT%
echo File : %FILE%
echo.

"%PY%" "%PCFT%" send --port %PORT% --baud 921600 --chunk 16384 --timeout 10 --file "%FILE%"

echo.
pause
endlocal
