@echo off
setlocal EnableExtensions
title Local AI Studio

rem ------------------------------------------------------------------
rem  Local AI Studio - self-bootstrapping one-click launcher (Windows)
rem    * creates backend\.venv and installs requirements on first run
rem    * fetches a portable Node.js into .tools\node when needed
rem    * rebuilds frontend\dist when missing, stale, or --rebuild given
rem    * skips duplicate backends: if /api/health already answers,
rem      it just opens the browser instead of starting a second copy
rem    * starts the FastAPI backend and opens http://127.0.0.1:8000
rem  Only prerequisite: Python 3.10+ on PATH (or the "py" launcher).
rem ------------------------------------------------------------------

cd /d "%~dp0"

if "%LOCAL_AI_STUDIO_HOST%"=="" set "LOCAL_AI_STUDIO_HOST=127.0.0.1"
if "%LOCAL_AI_STUDIO_PORT%"=="" set "LOCAL_AI_STUDIO_PORT=8000"
set "APP_URL=http://%LOCAL_AI_STUDIO_HOST%:%LOCAL_AI_STUDIO_PORT%"

set "BACKEND_PY=%~dp0backend\.venv\Scripts\python.exe"
set "NODE_DIR=%~dp0.tools\node"
set "NPM_CMD=%NODE_DIR%\npm.cmd"

set "REBUILD=0"
if /i "%~1"=="--rebuild" set "REBUILD=1"

echo ============================================================
echo  Local AI Studio
echo  App:     %APP_URL%
echo  API doc: %APP_URL%/api/docs
echo ============================================================

rem ---- pre-flight: warm up the SearXNG container (quiet, background) ------
rem Silent Docker check: if Docker is alive, start las-searxng right away
rem (all output suppressed) so the container is already warm by the time of
rem the first web search. The launcher does not wait for this command.
where docker >nul 2>nul
if not errorlevel 1 start "" /b cmd /c "docker info >nul 2>&1 && docker compose up -d searxng >nul 2>&1"

rem ---- pre-flight: warm up the Crawl4AI server (quiet, background) --------
rem Probe the crawler's /health (port 11235, same default as searxng_crawl.py);
rem when it is down, start crawl4ai_server.py without a window (/b) with its
rem output in crawl4ai_server.log. Python: .crawl4ai_venv first, the backend
rem venv as a fallback. The launcher does not wait — by the first search the
rem server is already warm (Chromium cold start takes tens of seconds).
set "CRAWL_PY=%~dp0.crawl4ai_venv\Scripts\python.exe"
if not exist "%CRAWL_PY%" set "CRAWL_PY=%~dp0backend\.venv\Scripts\python.exe"
set "CRAWL_UP=0"
where curl.exe >nul 2>nul
if not errorlevel 1 (
    curl.exe -sf -o nul --max-time 2 "http://127.0.0.1:11235/health"
    if not errorlevel 1 set "CRAWL_UP=1"
)
if exist "%~dp0crawl4ai_server.py" if "%CRAWL_UP%"=="0" start "" /b "%CRAWL_PY%" "%~dp0crawl4ai_server.py" >> "%~dp0crawl4ai_server.log" 2>&1

rem ---- 0. duplicate guard: backend already running? -----------------
rem curl.exe ships with Windows 10 1803+. If it is missing or the
rem request fails, we simply assume "not running" and continue.
set "ALREADY_RUNNING=0"
where curl.exe >nul 2>nul
if not errorlevel 1 (
    curl.exe -sf -o nul --max-time 2 "%APP_URL%/api/health"
    if not errorlevel 1 set "ALREADY_RUNNING=1"
)
if "%ALREADY_RUNNING%"=="1" (
    echo.
    echo [info] Backend is already running at %APP_URL%.
    if "%REBUILD%"=="1" goto :build_frontend
    echo Opening the browser - no duplicate process will be started.
    start "" "%APP_URL%"
    exit /b 0
)

rem ---- 1. backend virtualenv: auto-create when missing --------------
if exist "%BACKEND_PY%" goto :venv_ready

echo.
echo [setup] backend\.venv not found - creating the virtual environment...

set "PYTHON_CMD="
python -c "import sys; sys.exit(0 if sys.version_info[:2] >= (3, 10) else 1)" >nul 2>nul
if not errorlevel 1 set "PYTHON_CMD=python"
if not defined PYTHON_CMD (
    py -3 -c "import sys; sys.exit(0 if sys.version_info[:2] >= (3, 10) else 1)" >nul 2>nul
    if not errorlevel 1 set "PYTHON_CMD=py -3"
)
if not defined PYTHON_CMD (
    echo.
    echo [ERROR] Python 3.10+ was not found on this system.
    echo         Install it from https://www.python.org/downloads/
    echo         ^(tick "Add python.exe to PATH" during installation^)
    echo         and run this script again.
    echo.
    pause
    exit /b 1
)

echo [setup] using %PYTHON_CMD%
%PYTHON_CMD% -m venv backend\.venv
if errorlevel 1 (
    echo [ERROR] Failed to create backend\.venv
    pause
    exit /b 1
)

echo [setup] installing backend dependencies (this may take a few minutes)...
"%BACKEND_PY%" -m pip install --upgrade pip >nul
"%BACKEND_PY%" -m pip install -r backend\requirements.txt
if errorlevel 1 (
    echo [ERROR] pip install -r backend\requirements.txt failed
    pause
    exit /b 1
)
echo [setup] backend environment ready.

:venv_ready

rem ---- 2. portable Node.js: auto-download when missing --------------
if exist "%NPM_CMD%" goto :node_ready

echo.
echo [setup] portable Node.js not found - downloading into .tools\node ...
"%BACKEND_PY%" "%~dp0scripts\setup_node.py"
if errorlevel 1 (
    echo [ERROR] scripts\setup_node.py failed
    pause
    exit /b 1
)
if not exist "%NPM_CMD%" (
    echo [ERROR] Portable Node.js still missing after setup: %NPM_CMD%
    pause
    exit /b 1
)

:node_ready

rem ---- 3. frontend build: missing / stale / --rebuild ---------------
set "NEED_BUILD=0"
if "%REBUILD%"=="1" set "NEED_BUILD=1"
if not exist "frontend\dist\index.html" set "NEED_BUILD=1"

if "%NEED_BUILD%"=="0" (
    rem Rebuild when any source file is newer than the built index.html.
    powershell -NoProfile -Command ^
        "$dist = Get-Item 'frontend\dist\index.html';" ^
        "$srcs = Get-ChildItem -Recurse -File 'frontend\src' -ErrorAction SilentlyContinue;" ^
        "$srcs += Get-Item 'frontend\package.json','frontend\index.html','frontend\vite.config.ts','frontend\tsconfig.json' -ErrorAction SilentlyContinue;" ^
        "$stale = $srcs | Where-Object { $_.LastWriteTime -gt $dist.LastWriteTime };" ^
        "if ($stale) { exit 1 } else { exit 0 }"
    if errorlevel 1 set "NEED_BUILD=1"
)

if "%NEED_BUILD%"=="0" (
    if "%ALREADY_RUNNING%"=="1" (
        echo Opening the browser - no duplicate process will be started.
        start "" "%APP_URL%"
        exit /b 0
    )
    goto :start_backend
)

:build_frontend
echo.
if "%REBUILD%"=="1" (
    echo [build] --rebuild requested - rebuilding the frontend...
) else (
    echo [build] frontend\dist is missing or stale - building the frontend...
)

set "PATH=%NODE_DIR%;%PATH%"

pushd frontend
if not exist "node_modules" (
    echo [build] installing frontend dependencies...
    call "%NPM_CMD%" install
    if errorlevel 1 (
        popd
        echo [ERROR] npm install failed
        pause
        exit /b 1
    )
)
echo [build] npm run build ...
call "%NPM_CMD%" run build
if errorlevel 1 (
    popd
    echo [ERROR] Frontend build failed
    pause
    exit /b 1
)
popd

if not exist "frontend\dist\index.html" (
    echo [ERROR] Build finished but frontend\dist\index.html is still missing
    pause
    exit /b 1
)

if "%ALREADY_RUNNING%"=="1" (
    echo.
    echo [info] Backend is already running - the fresh build will be served
    echo        on page refresh. Opening the browser, no duplicate started.
    start "" "%APP_URL%"
    exit /b 0
)

:start_backend

rem ---- 4. start the backend in a minimized window --------------------
echo.
echo [run] starting the backend on %APP_URL% ...
pushd backend
start "Local AI Studio - backend" /min "%BACKEND_PY%" run.py
popd
if errorlevel 1 (
    echo [ERROR] Could not start the backend
    pause
    exit /b 1
)

rem ---- 5. wait for /health, then open the default browser ------------
"%BACKEND_PY%" "%~dp0scripts\wait_and_open.py" "%APP_URL%"
if errorlevel 1 pause

echo.
echo Backend log: the minimized window "Local AI Studio - backend" (close it to stop).
endlocal