@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0windows-services.ps1" stop
exit /b %ERRORLEVEL%
pause