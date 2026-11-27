@echo off
REM One-time setup for zenspyder. Put this next to zenspyder.py and double-click it.
cd /d "%~dp0"
where py >nul 2>nul && (set PY=py -3) || (set PY=python)

echo [1/3] Installing Python packages...
%PY% -m pip install --upgrade aiohttp lxml tldextract brotli playwright || goto :fail

echo [2/3] Installing headless Chromium (for -hl mode)...
%PY% -m playwright install chromium || echo   (Chromium install failed - everything except -hl still works)

echo [3/3] Quick self-test...
%PY% zenspyder.py -u https://example.com -d 1 || goto :fail

echo.
echo Done. Example:  %PY% zenspyder.py -u https://yoursite.com -d 3 -kf -j -o out.jsonl
pause
exit /b 0

:fail
echo.
echo Setup failed. Make sure Python 3.10+ is installed and on PATH (python.org, tick "Add to PATH").
pause
exit /b 1
