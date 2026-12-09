"""Ningún test toca el PC de verdad: ni navegador, ni portapapeles, ni pitidos."""
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

# Lanzar uno de estos abre una pestaña o ventana de verdad en el navegador del PC
BROWSERS = {"chrome.exe", "msedge.exe", "brave.exe", "firefox.exe", "explorer", "explorer.exe"}


@pytest.fixture(autouse=True)
def escritorio_de_mentira(monkeypatch):
    """Devuelve lo que se habría lanzado (.lanzados) y abierto (.abiertos) en el PC de verdad."""
    import hunter.sink as sink

    fake = SimpleNamespace(lanzados=[], abiertos=[])
    real_popen = subprocess.Popen

    def popen(cmd, *args, **kwargs):
        first = cmd[0] if isinstance(cmd, (list, tuple)) else str(cmd).split()[0]
        if Path(str(first)).name.lower() in BROWSERS:
            fake.lanzados.append([str(c) for c in cmd])
            return None
        return real_popen(cmd, *args, **kwargs)  # otros programas (ffmpeg...) sí

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr("os.startfile", lambda path, *a: fake.abiertos.append(str(path)), raising=False)

    monkeypatch.setattr(sink, "_beep", lambda *a, **k: None)
    # El aviso de «te nombran en el chat»: ni pitidos ni ventanas
    monkeypatch.setattr("hunter.aviso.alarm", lambda kind, title, text: fake.abiertos.append(("aviso", kind, title)))
    monkeypatch.setattr("pyperclip.copy", lambda text: None)
    monkeypatch.setattr("webbrowser.open", lambda url, new=0: fake.abiertos.append(url) or True)
    return fake
