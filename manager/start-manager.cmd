@echo off
setlocal
cd /d "%~dp0"
set "CONSOLE=%~dp0..\mcp\.venv\Scripts\python.exe"
set "WINDOW=%~dp0..\mcp\.venv\Scripts\pythonw.exe"
if not exist "%CONSOLE%" goto fallback
if not exist "%WINDOW%" goto fallback
"%CONSOLE%" -B -c "import sys, tkinter; sys.exit(sys.version_info < (3,11))" >nul 2>&1
if errorlevel 1 goto failed
start "" "%WINDOW%" -B "%~dp0manager.py"
if errorlevel 1 goto failed
exit /b 0

:fallback
if not exist "%~dp0manager.json" goto failed
where pyw.exe >nul 2>&1
if errorlevel 1 goto failed
py -3 -B -c "import sys, tkinter; sys.exit(sys.version_info < (3,11))" >nul 2>&1
if errorlevel 1 goto failed
start "" pyw -3 -B "%~dp0manager.py"
if errorlevel 1 goto failed
exit /b 0

:failed
echo VidInspect MCP Manager could not start.
echo Set up ..\mcp\.venv with Python 3.11+ and Tkinter, or check manager.json and the Python launcher.
echo See README.md in the Manager directory.
pause
exit /b 1
