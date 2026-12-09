"""Utilidades comunes: hora exacta, sesión e identificación de la instancia que hace cada cosa."""
from __future__ import annotations

import multiprocessing
import os
import platform
import socket
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

APP_VERSION = "1.4.0"
_SESSION_ENV = "CODE_HUNTER_SESSION"


def iso(t: float | None) -> str | None:
    if t is None:
        return None
    try:
        return datetime.fromtimestamp(t, tz=timezone.utc).astimezone().isoformat(timespec="milliseconds")
    except (OSError, OverflowError, ValueError):
        return datetime.fromtimestamp(t, tz=timezone.utc).isoformat(timespec="milliseconds")


def ms_between(a: float | None, b: float | None) -> int | None:
    if a is None or b is None:
        return None
    return round((b - a) * 1000)


def session_id(fresh: bool = False) -> str:
    sid = None if fresh else os.environ.get(_SESSION_ENV)
    if not sid:
        sid = f"{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
        os.environ[_SESSION_ENV] = sid
    return sid


def instance_lock_name(data_dir: Path) -> str:
    """Nombre del cerrojo de Windows de una instancia por carpeta de datos (la de codes.db)."""
    import hashlib

    return "Local\\CodeHunter-" + hashlib.sha1(str(Path(data_dir).resolve()).lower().encode()).hexdigest()[:16]


def single_instance(name: str):
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = wintypes.HANDLE
    k32.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    handle = k32.CreateMutexW(None, False, name)
    if not handle:
        return "sin-reserva"
    if ctypes.get_last_error() == 183:
        k32.CloseHandle(handle)
        return None
    return handle


def instance_info() -> dict:
    return {
        "sesion": session_id(),
        "equipo": socket.gethostname(),
        "proceso": multiprocessing.current_process().name,
        "pid": os.getpid(),
        "hilo": threading.current_thread().name,
        "version_programa": APP_VERSION,
        "python": platform.python_version(),
        "hora_local": iso(time.time()),
    }