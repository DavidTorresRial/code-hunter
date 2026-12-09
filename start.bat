@echo off
rem Arranca Code Hunter y lo vuelve a lanzar si se cierra por un error.
cd /d "%~dp0"
title Code Hunter
:loop
".venv\Scripts\python.exe" -m hunter run
echo.
echo Code Hunter se ha cerrado. Se reinicia en 10 segundos (cierra esta ventana para pararlo del todo)...
timeout /t 10 /nobreak >nul
goto loop
