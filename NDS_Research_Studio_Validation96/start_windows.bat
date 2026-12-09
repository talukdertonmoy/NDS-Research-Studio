@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
if not exist app.py (
    echo ERROR: Place this launcher inside the extracted NDS_Research_Studio folder, next to app.py.
    goto fail
)
if not exist requirements.txt goto fail
if not exist .venv\Scripts\python.exe (
    where py >nul 2>nul
    if errorlevel 1 (
        python -m venv .venv
    ) else (
        py -3 -m venv .venv
    )
    if errorlevel 1 goto fail
)
set "PY=.venv\Scripts\python.exe"
"%PY%" -c "import fastapi, uvicorn, numpy" >nul 2>nul
if errorlevel 1 (
    "%PY%" -m pip install -r requirements.txt
    if errorlevel 1 goto fail
)
if not exist instance\nds_validation96.sqlite3 (
    "%PY%" app.py init
    if errorlevel 1 goto fail
)
echo.
echo Starting NDS Research Studio.
echo Open http://127.0.0.1:8000 after Uvicorn reports that it is running.
echo Keep this window open while using the website.
echo Initial credentials, if not changed, are in instance\initial_credentials.json.
"%PY%" app.py serve
if errorlevel 1 goto fail
pause
exit /b 0
:fail
echo.
echo Startup failed. Copy or screenshot the error above for troubleshooting.
pause
exit /b 1
