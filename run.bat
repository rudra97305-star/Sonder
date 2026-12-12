@echo off
setlocal
cd /d "%~dp0"
set "PIP_DISABLE_PIP_VERSION_CHECK=1"
set "SONDER_PYTHON=.venv310\Scripts\python.exe"
if not exist "%SONDER_PYTHON%" (
  py -3.10 -m venv .venv310
  if errorlevel 1 (
    echo Install 64-bit Python 3.10 with the Windows Python launcher and venv.
    exit /b 1
  )
)
"%SONDER_PYTHON%" -m pip --version >nul 2>&1
if errorlevel 1 "%SONDER_PYTHON%" -m ensurepip --upgrade
if errorlevel 1 exit /b 1

rem pip checks the exact versions even when reusing a previous environment.
"%SONDER_PYTHON%" -m pip install --only-binary=:all: -r requirements.txt
if errorlevel 1 exit /b 1
"%SONDER_PYTHON%" -m pip check
if errorlevel 1 (
  echo Conflicting packages. See the clean environment instructions in README.md.
  exit /b 1
)
if /i "%~1"=="--setup" exit /b 0
if /i "%~1"=="--desktop" (
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File "desktop\build.ps1"
  if errorlevel 1 exit /b 1
  start "" "outputs\Sonder.exe"
  exit /b 0
)
echo Open http://127.0.0.1:8765 for local audio, or run run.bat --desktop for the Windows app.
"%SONDER_PYTHON%" -m uvicorn app:app --host 127.0.0.1 --port 8765
