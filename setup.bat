@echo off
rem Instala Code Hunter: crea el entorno de Python e instala las dependencias.
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
  echo Falta Python 3.11 o superior: https://www.python.org/downloads/  ^(marca "Add to PATH"^)
  pause
  exit /b 1
)
where ffmpeg >nul 2>nul
if errorlevel 1 (
  echo Falta ffmpeg. Instalalo con:  winget install Gyan.FFmpeg
  echo y vuelve a abrir esta ventana.
  pause
  exit /b 1
)

if not exist .venv (
  echo Creando entorno de Python...
  python -m venv .venv || goto :error
)
echo Instalando dependencias ^(tarda un par de minutos la primera vez^)...
".venv\Scripts\python.exe" -m pip install --upgrade pip >nul
".venv\Scripts\python.exe" -m pip install -r requirements.txt || goto :error

if not exist config.toml copy config.example.toml config.toml >nul

echo.
echo Listo. Abre panel.bat para encenderlo y elegir los canales.
pause
exit /b 0

:error
echo.
echo Ha fallado la instalacion. Si el error habla de rutas o archivos que no existen,
echo mueve esta carpeta a una ruta corta ^(por ejemplo C:\code-hunter^) y vuelve a probar.
pause
exit /b 1
