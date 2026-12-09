@echo off
rem Abre el panel de control de Code Hunter en el navegador (http://127.0.0.1:8765).
rem Mientras esta ventana este abierta, el panel funciona. Al cerrarla se para todo.
cd /d "%~dp0"
title Code Hunter - panel
if not exist ".venv\Scripts\python.exe" (
  echo Falta instalar. Ejecuta primero setup.bat
  pause
  exit /b 1
)
if not exist config.toml copy config.example.toml config.toml >nul
".venv\Scripts\python.exe" -m hunter panel %*
