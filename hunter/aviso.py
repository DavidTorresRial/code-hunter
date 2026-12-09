"""Avisos que no se pueden perder: pitidos y una ventana encima de todo (aunque estés en un juego)."""
from __future__ import annotations

import threading
import time

_open = threading.Event()

# Pitidos por tipo de aviso: (tandas, notas)
PATTERNS = {
    "ganador": (4, (1200, 1600, 2000)),
    "susurro": (3, (1500, 1900)),
    "mencion": (1, (1200, 1600, 2000)),
}


def alarm(kind: str, title: str, text: str) -> None:
    """Pita y saca una ventana encima de todo. Si ya hay una abierta, solo pita. Llamar en otro hilo:
    la ventana espera a que la cierres."""
    rounds, notes = PATTERNS.get(kind, (1, (1500,)))
    try:
        import winsound
        for _ in range(rounds):
            for freq in notes:
                winsound.Beep(freq, 150)
            time.sleep(0.15)
    except Exception:
        pass
    if _open.is_set():
        return
    _open.set()
    try:
        import ctypes
        # MB_ICONINFORMATION | MB_SYSTEMMODAL | MB_TOPMOST
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x40 | 0x1000 | 0x40000)
    except Exception:
        pass
    finally:
        _open.clear()


def notify(kind: str, title: str, text: str) -> None:
    """El aviso en otro hilo: quien lo llama sigue a lo suyo."""
    threading.Thread(target=lambda: alarm(kind, title, text), name="aviso", daemon=True).start()
