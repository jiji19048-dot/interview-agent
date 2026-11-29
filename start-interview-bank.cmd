@echo off
set "BANK_LAUNCHER=%~dp0scripts\run-local.ps1"
if not exist "%BANK_LAUNCHER%" (
  echo Interview Bank launcher was not found.
  pause
  exit /b 1
)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%BANK_LAUNCHER%" %*
if errorlevel 1 pause
