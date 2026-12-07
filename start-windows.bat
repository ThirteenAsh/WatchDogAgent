@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0windows-services.ps1" start
exit /b %ERRORLEVEL%
pause