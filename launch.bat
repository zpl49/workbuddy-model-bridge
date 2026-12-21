@echo off
chcp 65001 >nul
setlocal EnableExtensions EnableDelayedExpansion

REM WorkBuddy Model Bridge one-click launcher (Windows).
REM Flow: environment check -> API key status -> start server with live log.
REM Uses bundled Python when available (runtime\python), otherwise py launcher / PATH python3.10+.

set "DIR=%~dp0"
cd /d "%DIR%" || (echo [FATAL] cannot enter project dir & pause & exit /b 1)

if not exist "%DIR%state" mkdir "%DIR%state"
set "LOG=%DIR%state\bridge.log"

echo ============================================================
echo  WorkBuddy Model Bridge (Windows)
echo  dir: %DIR%
echo ============================================================
echo.

REM ---- stage 0: environment check ----
echo [0] environment
REM Python resolution: WORKBUDDY_PYTHON -> project runtime -> WorkBuddy bundled
REM Python -> py launcher -> PATH. Works without Python on PATH.
set "PYEXE="
if defined WORKBUDDY_PYTHON if exist "%WORKBUDDY_PYTHON%" set "PYEXE=%WORKBUDDY_PYTHON%"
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
  echo   [FATAL] Python 3.10+ not found. Launch WorkBuddy once, set WORKBUDDY_PYTHON, install Python, or put one in runtime\python\.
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

set "MODEL_SRC="
for /f "delims=" %%i in ('"%PYEXE%" -c "import sys;sys.path.insert(0,'.');from backend.models import product_config_path;print(product_config_path() or '')" 2^>nul') do set "MODEL_SRC=%%i"
if defined MODEL_SRC if exist "%MODEL_SRC%" (
  echo   [OK] model source: %MODEL_SRC%
) else (
  echo   [WARN] product.json not found ^(models.json can still be edited manually^)
)
echo.

REM ---- stage 1: API key status ----
echo [1] API key
set "HASKEY="
if defined WORKBUDDY_API_KEY set "HASKEY=1"
if exist "%DIR%state\api-key.txt" set "HASKEY=1"
if defined HASKEY (
  echo   [OK] configured
) else (
  echo   [WARN] 未配置 — 启动后在 GUI 里粘贴 Key
  echo   获取: https://copilot.tencent.com/profile/
)
echo.

REM ---- stage 2: start server ----
if not defined WORKBUDDY_BRIDGE_PORT set "WORKBUDDY_BRIDGE_PORT=15723"
if not defined WORKBUDDY_BRIDGE_TIMEOUT set "WORKBUDDY_BRIDGE_TIMEOUT=300"
if not defined WORKBUDDY_BRIDGE_RETRIES set "WORKBUDDY_BRIDGE_RETRIES=2"

echo [2] starting - port %WORKBUDDY_BRIDGE_PORT% (auto-increments if busy)
echo   log: %LOG%
echo   stop: Ctrl-C
echo ------------------------------------------------------------
echo.

REM UTF-8 everywhere: console, piped stdout/stderr and state files.
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

REM Python mirrors its log to %LOG% as UTF-8; avoids PowerShell Tee-Object
REM (UTF-16LE output + NativeCommandError noise on stderr).
"%PYEXE%" -u "%DIR%bridge.py" --port %WORKBUDDY_BRIDGE_PORT% --timeout %WORKBUDDY_BRIDGE_TIMEOUT% --retries %WORKBUDDY_BRIDGE_RETRIES% --models-file "%DIR%models.json" --log-file "%LOG%"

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
