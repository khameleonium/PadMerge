@echo off
rem PadMerge: zapusk. Sam zaprosit prava administratora.
setlocal
cd /d "%~dp0"

net session >nul 2>&1
if errorlevel 1 (
    if "%~1"=="" (
        powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    ) else (
        powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -ArgumentList '%*' -Verb RunAs"
    )
    exit /b
)

cd /d "%~dp0"
"%~dp0python\python.exe" "%~dp0padmerge.py" %*
