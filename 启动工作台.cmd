@echo off
rem Double-click to start the workbench. Drag a scene.json onto this file to open that scene.
where pwsh >nul 2>nul
if errorlevel 1 (
  echo PowerShell 7 ^(pwsh^) not found. Install it: winget install Microsoft.PowerShell
  pause
  exit /b 1
)
pwsh -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\start_workbench.ps1" %*
if errorlevel 1 pause
