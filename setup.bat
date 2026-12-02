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
        exit /b 1
    )
    echo Created .venv successfully.
) else (
    echo .venv already exists.
)
echo.

:: 4. Install dependencies (Playwright CDP driver only - uses existing Google Chrome)
echo [4/6] Installing Python dependencies from requirements.txt...
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
    echo ERROR: Failed to install requirements.
    exit /b 1
)
echo.

:: 5. Run unit tests if pytest is installed (dev environments)
echo [5/6] Checking unit tests...
".venv\Scripts\python.exe" -m pytest --version >nul 2>&1
if not errorlevel 1 (
    ".venv\Scripts\python.exe" -m pytest -v
    if errorlevel 1 (
        echo WARNING: Some tests failed. Check the output above.
    )
) else (
    echo Skipping tests (pytest not installed in runtime environment).
)
echo.

:: 6. Chrome Remote Debugging & Desktop Shortcut setup
echo [6/6] Checking Chrome Remote Debugging (CDP) ^& creating Desktop shortcut...
set "CHROME_EXE="
if exist "%ProgramFiles%\Google\Chrome\Application\chrome.exe" set "CHROME_EXE=%ProgramFiles%\Google\Chrome\Application\chrome.exe"
if not defined CHROME_EXE if exist "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe" set "CHROME_EXE=%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"
if not defined CHROME_EXE if exist "%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe" set "CHROME_EXE=%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"

set "CDP_READY=0"
powershell -NoProfile -ExecutionPolicy Bypass -Command "try { $r = Invoke-WebRequest -Uri 'http://127.0.0.1:9222/json/version' -TimeoutSec 2 -UseBasicParsing; if ($r.StatusCode -eq 200) { exit 0 } else { exit 1 } } catch { exit 1 }"
if not errorlevel 1 set "CDP_READY=1"

if "%CDP_READY%"=="1" (
    echo Chrome Remote Debugging is already active on port 9222!
) else if exist "%LOCALAPPDATA%\Google\Chrome\User Data\DevToolsActivePort" (
    echo Found Chrome DevToolsActivePort file. Chrome Remote Debugging appears enabled.
) else if defined CHROME_EXE (
    tasklist /FI "IMAGENAME eq chrome.exe" 2>nul | find /I "chrome.exe" >nul
    if not errorlevel 1 (
        echo Chrome is already running. Opening chrome://inspect/#remote-debugging and Priority...
        echo You can also click "Open / Connect Chrome" inside the Web UI.
        start "" "%CHROME_EXE%" "chrome://inspect/#remote-debugging" "https://priority.aman.co.il"
    ) else (
        echo Launching Chrome with --remote-debugging-port=9222...
        start "" "%CHROME_EXE%" --remote-debugging-port=9222 "https://priority.aman.co.il" "chrome://inspect/#remote-debugging"
    )
) else (
    echo WARNING: Google Chrome was not found in standard locations.
)

:: Create Desktop shortcut to launch without a terminal (using VBScript to work under PowerShell Constrained Language Mode)
set "MK_LNK=%TEMP%\mk_priority_lnk.vbs"
> "%MK_LNK%" echo Set ws = CreateObject("WScript.Shell")
>> "%MK_LNK%" echo desktop = ws.SpecialFolders("Desktop")
>> "%MK_LNK%" echo Set lnk = ws.CreateShortcut(desktop ^& "\Priority Attendance.lnk")
>> "%MK_LNK%" echo lnk.TargetPath = "%~dp0Priority Attendance.vbs"
>> "%MK_LNK%" echo lnk.WorkingDirectory = "%~dp0"
>> "%MK_LNK%" echo lnk.Description = "Priority Attendance Agent (No Terminal)"
>> "%MK_LNK%" echo lnk.Save
cscript //nologo "%MK_LNK%"
del /q "%MK_LNK%" >nul 2>&1
echo Created Desktop shortcut: Priority Attendance.lnk

echo.
echo ============================================================
echo   Setup complete! Launching UI without terminal...
echo ============================================================
start "" wscript.exe "%~dp0Priority Attendance.vbs"
exit /b 0
