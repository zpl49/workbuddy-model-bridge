@echo off
chcp 65001 >nul
setlocal EnableExtensions EnableDelayedExpansion

REM CodeBuddy Bridge one-click launcher (Windows).
REM Flow: environment check -> API key status -> start server with live log.
REM Uses bundled Python when available (runtime\python), otherwise py launcher / PATH python3.10+.

set "DIR=%~dp0"
cd /d "%DIR%" || (echo [FATAL] cannot enter project dir & pause & exit /b 1)

if not exist "%DIR%state" mkdir "%DIR%state"
set "LOG=%DIR%state\bridge.log"

echo ============================================================
echo  CodeBuddy Bridge (Windows)
echo  dir: %DIR%
echo ============================================================
echo.

REM ---- stage 0: environment check ----
echo [0] environment
REM Python resolution: CODEBUDDY_PYTHON -> project runtime -> WorkBuddy bundled
REM Python -> py launcher -> PATH. Works without Python on PATH.
set "PYEXE="
if defined CODEBUDDY_PYTHON if exist "%CODEBUDDY_PYTHON%" set "PYEXE=%CODEBUDDY_PYTHON%"
if not defined PYEXE if exist "%DIR%runtime\python\bin\python.exe" set "PYEXE=%DIR%runtime\python\bin\python.exe"
if not defined PYEXE if exist "%DIR%runtime\python\python.exe" set "PYEXE=%DIR%runtime\python\python.exe"
if not defined PYEXE if exist "%USERPROFILE%\.workbuddy\binaries\python\versions\current\bin\python.exe" set "PYEXE=%USERPROFILE%\.workbuddy\binaries\python\versions\current\bin\python.exe"
if not defined PYEXE for /d %%d in ("%USERPROFILE%\.workbuddy\binaries\python\versions\*") do (
  if not defined PYEXE if exist "%%d\bin\python.exe" set "PYEXE=%%d\bin\python.exe"
  if not defined PYEXE if exist "%%d\python.exe" set "PYEXE=%%d\python.exe"
)
if not defined PYEXE for /f "delims=" %%i in ('py -3 -c "import sys;print(sys.executable)" 2^>nul') do if not defined PYEXE set "PYEXE=%%i"
if not defined PYEXE for /f "delims=" %%i in ('where python.exe 2^>nul ^| findstr /v /i "WindowsApps"') do if not defined PYEXE set "PYEXE=%%i"

if not defined PYEXE (
  echo   [FATAL] Python 3.10+ not found. Launch WorkBuddy once, set CODEBUDDY_PYTHON, install Python, or put one in runtime\python\.
  goto :fail
)

"%PYEXE%" -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
if errorlevel 1 (
  echo   [FATAL] Python 3.10+ required: %PYEXE%
  goto :fail
)
for /f "delims=" %%v in ('"%PYEXE%" -V 2^>^&1') do echo   [OK] Python %%v

"%PYEXE%" -c "import ast; ast.parse(open('bridge.py', encoding='utf-8').read())" >nul 2>&1
if errorlevel 1 (
  echo   [FATAL] bridge.py syntax error
  goto :fail
)
echo   [OK] bridge.py syntax

set "CLI_OUT="
for /f "delims=" %%i in ('"%PYEXE%" -c "import sys;sys.path.insert(0,'.');from backend.config import CLI_BIN;print(CLI_BIN)" 2^>nul') do set "CLI_OUT=%%i"
if not defined CLI_OUT (
  echo   [WARN] CLI not found - install WorkBuddy or set CODEBUDDY_CLI
) else (
  if exist "%CLI_OUT%" (
    echo   [OK] CLI: %CLI_OUT%
  ) else (
    echo   [WARN] CLI not found: %CLI_OUT%
  )
)
echo.

REM ---- stage 1: API key status ----
echo [1] API key
set "HASKEY="
if defined CODEBUDDY_API_KEY set "HASKEY=1"
if exist "%DIR%state\api-key.txt" set "HASKEY=1"
if defined HASKEY (
  echo   [OK] configured
) else (
  echo   [WARN] 未配置 — 启动后在 GUI 里粘贴 Key
  echo   获取: https://copilot.tencent.com/profile/
)
if not defined CODEBUDDY_INTERNET_ENVIRONMENT set "CODEBUDDY_INTERNET_ENVIRONMENT=internal"
echo.

REM ---- stage 2: start server ----
if not defined CODEBUDDY_BRIDGE_PORT set "CODEBUDDY_BRIDGE_PORT=15723"
if not defined CODEBUDDY_BRIDGE_TIMEOUT set "CODEBUDDY_BRIDGE_TIMEOUT=300"
if not defined CODEBUDDY_BRIDGE_RETRIES set "CODEBUDDY_BRIDGE_RETRIES=2"

echo [2] starting - port %CODEBUDDY_BRIDGE_PORT% (auto-increments if busy)
echo   log: %LOG%
echo   stop: Ctrl-C
echo ------------------------------------------------------------
echo.

REM PowerShell Tee-Object mirrors output to console and log file
powershell -NoProfile -Command "& '%PYEXE%' -u '%DIR%bridge.py' --port %CODEBUDDY_BRIDGE_PORT% --timeout %CODEBUDDY_BRIDGE_TIMEOUT% --retries %CODEBUDDY_BRIDGE_RETRIES% --models-file '%DIR%models.json' 2>&1 | Tee-Object -FilePath '%LOG%' -Append"

echo.
echo ------------------------------------------------------------
echo  stopped. log: %LOG%
echo  live port: %DIR%state\bridge.json
echo ------------------------------------------------------------
pause
exit /b 0

:fail
echo.
pause
exit /b 1
