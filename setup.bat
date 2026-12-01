@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0"

echo ============================================================
echo   Priority Attendance Agent - Full Setup ^& Chrome Setup
echo ============================================================
echo.

:: 1. Fix PowerShell Execution Policy for CurrentUser so .venv\Scripts\activate works
echo [1/6] Configuring PowerShell execution policy (RemoteSigned for CurrentUser)...
powershell -NoProfile -ExecutionPolicy Bypass -Command "try { Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned -Force; Write-Host 'PowerShell ExecutionPolicy updated.' } catch { Write-Host 'Warning: Could not update ExecutionPolicy:' $_ }"
echo.

:: 2. Check Python
echo [2/6] Checking Python installation...
where python >nul 2>&1
if errorlevel 1 (
    echo ERROR: Python was not found in PATH.
    echo Please install Python 3.11+ from https://www.python.org/downloads/ and check "Add Python to PATH".
    pause
    exit /b 1
)
python --version
echo.

:: 3. Create .venv if missing
echo [3/6] Setting up virtual environment (.venv)...
if not exist ".venv\Scripts\python.exe" (
    python -m venv .venv
    if errorlevel 1 (
        echo ERROR: Failed to create .venv.
        pause
        exit /b 1
    )
    echo Created .venv successfully.
) else (
    echo .venv already exists.
)
echo.

:: 4. Install dependencies and Playwright
echo [4/6] Installing Python dependencies from requirements.txt...
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
    echo ERROR: Failed to install requirements.
    pause
    exit /b 1
)

echo Ensuring Playwright browser/driver is installed...
".venv\Scripts\python.exe" -m playwright install chromium
echo.

:: 5. Run unit tests to verify environment
echo [5/6] Running tests (pytest)...
".venv\Scripts\python.exe" -m pytest -v
if errorlevel 1 (
    echo WARNING: Some tests failed. Check the output above.
)
echo.

:: 6. Chrome Remote Debugging & Permissions setup
echo [6/6] Checking Chrome Remote Debugging (CDP) ^& permissions...
set "CHROME_EXE="
if exist "%ProgramFiles%\Google\Chrome\Application\chrome.exe" set "CHROME_EXE=%ProgramFiles%\Google\Chrome\Application\chrome.exe"
if not defined CHROME_EXE if exist "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe" set "CHROME_EXE=%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"
if not defined CHROME_EXE if exist "%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe" set "CHROME_EXE=%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"

if not defined CHROME_EXE (
    echo WARNING: Google Chrome was not found in standard locations.
    echo Please install Chrome and enable Remote Debugging at chrome://inspect/#remote-debugging
    goto :done
)

set "CDP_READY=0"
powershell -NoProfile -ExecutionPolicy Bypass -Command "try { $r = Invoke-WebRequest -Uri 'http://127.0.0.1:9222/json/version' -TimeoutSec 2 -UseBasicParsing; if ($r.StatusCode -eq 200) { exit 0 } else { exit 1 } } catch { exit 1 }"
if not errorlevel 1 set "CDP_READY=1"

if "%CDP_READY%"=="1" (
    echo Chrome Remote Debugging is already active on port 9222!
    goto :done
)

if exist "%LOCALAPPDATA%\Google\Chrome\User Data\DevToolsActivePort" (
    echo Found Chrome DevToolsActivePort file. Chrome Remote Debugging appears enabled.
    goto :done
)

tasklist /FI "IMAGENAME eq chrome.exe" 2>nul | find /I "chrome.exe" >nul
if not errorlevel 1 (
    echo Chrome is currently running WITHOUT Remote Debugging enabled.
    echo To grant CDP access, either:
    echo   [Y] Close Chrome and relaunch it with --remote-debugging-port=9222
    echo   [N] Keep Chrome open and open chrome://inspect/#remote-debugging to allow it manually
    choice /C YN /M "Restart Chrome with Remote Debugging enabled?"
    if errorlevel 2 (
        echo Opening chrome://inspect/#remote-debugging and Priority...
        start "" "%CHROME_EXE%" "chrome://inspect/#remote-debugging" "https://priority.aman.co.il"
        echo In Chrome, turn ON "Discover network targets / Remote debugging" and approve the permission prompt if shown.
        goto :done
    )
    echo Closing existing Chrome windows...
    taskkill /F /IM chrome.exe >nul 2>&1
    timeout /t 2 /nobreak >nul
)

echo Launching Chrome with --remote-debugging-port=9222...
start "" "%CHROME_EXE%" --remote-debugging-port=9222 "https://priority.aman.co.il" "chrome://inspect/#remote-debugging"
echo.
echo IMPORTANT:
echo   1. Log in to Priority (https://priority.aman.co.il) in the opened Chrome window.
echo   2. If Chrome asks to allow Remote Debugging, click Allow / Approve.
echo   3. On Chrome 136+, if port 9222 is blocked on the default profile, enable
echo      the toggle on chrome://inspect/#remote-debugging.

:done
echo.
echo ============================================================
echo   Setup complete!
echo ============================================================
echo.
choice /C YN /M "Start the Priority Attendance Web UI (server.py) now?"
if errorlevel 2 (
    echo You can start it anytime with: .venv\Scripts\python.exe server.py
    pause
    exit /b 0
)

echo Starting server.py...
".venv\Scripts\python.exe" server.py
pause
