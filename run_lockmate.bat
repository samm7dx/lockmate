@echo off
REM LOCKMATE — Start Backend and Frontend
REM Run this from the lockmate repository root

set PROJECT_ROOT=%~dp0
cd /d %PROJECT_ROOT%

echo ==========================================
echo LOCKMATE - Healthcare Privacy Dashboard
echo ==========================================
echo.

REM Require RAKSHA_SECRET (32+ bytes, base64 or hex)
if "%RAKSHA_SECRET%"=="" (
    echo ERROR: RAKSHA_SECRET environment variable is not set!
    echo Set a base64 or hex secret of at least 32 bytes before launching.
    echo Example ^(PowerShell^):
    echo   $bytes = New-Object byte[] 32
    echo   $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create^(^)
    echo   $rng.GetBytes^($bytes^)
    echo   $env:RAKSHA_SECRET = [Convert]::ToBase64String^($bytes^)
    echo   $rng.Dispose^(^)
    echo   [Array]::Clear^($bytes, 0, $bytes.Length^)
    exit /b 1
)

REM Prefer project .venv Python when available
set "PYTHON_EXE=python"
if exist "%PROJECT_ROOT%.venv\Scripts\python.exe" (
    set "PYTHON_EXE=%PROJECT_ROOT%.venv\Scripts\python.exe"
)

REM Ensure src package directory is importable
if defined PYTHONPATH (
    set "PYTHONPATH=%PROJECT_ROOT%src;%PYTHONPATH%"
) else (
    set "PYTHONPATH=%PROJECT_ROOT%src"
)

REM Create frontend_runs directory
if not exist frontend_runs mkdir frontend_runs

echo Starting LOCKMATE Backend API on http://127.0.0.1:8000
echo Starting LOCKMATE Frontend on http://127.0.0.1:5173
echo.
echo Press Ctrl+C in each window to stop.
echo.

REM Start backend in new window
start "LOCKMATE Backend" cmd /k "cd /d "%PROJECT_ROOT%" && "%PYTHON_EXE%" -m uvicorn secret_wards.api.server:app --host 127.0.0.1 --port 8000 --reload"

REM Wait a moment for backend to start
timeout /t 3 >nul

REM Start frontend in new window
start "LOCKMATE Frontend" cmd /k "cd /d %PROJECT_ROOT%\lockmate-frontend && npm run dev -- --host 127.0.0.1"

echo Both services starting...
echo Backend:  http://127.0.0.1:8000
echo Frontend: http://127.0.0.1:5173
echo.
echo API Health: http://127.0.0.1:8000/api/health
echo.
