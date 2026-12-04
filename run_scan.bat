@echo off
setlocal
cd /d "%~dp0" || exit /b 1
set "PYTHONIOENCODING=utf-8"
".venv\Scripts\accdet.exe" scan --out out --log-file "out\scan.log" %*
exit /b %ERRORLEVEL%
