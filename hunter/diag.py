"""Diagnóstico: lo que hace falta para saber, al día siguiente, qué pasó y por qué.

Todo va a data/diagnostico.db (SQLite), aparte de la lista de códigos:
- eventos: arranques y paradas (con el motivo), caídas (con el código de salida explicado y lo
  que escribió Python al morir), errores con su traza, cambios de estado de cada canal (en
  directo, cortes, anuncios, reconexiones), problemas (cuándo empiezan y cuánto duran),
  lecturas del OCR que parecían un código pero no se confirmaron, marcas que pones tú...
- muestras: cada 30 s, cómo iba cada canal (estado, fotos/s, retraso) y el PC (CPU, RAM, GPU,
  red, disco, memoria del programa).

Cualquier módulo llama a `diag.event(...)`. En el proceso principal y en el panel se escribe en
la base de datos; en los procesos de pantalla se manda al principal por la cola que ya existe.
Nada de esto puede tumbar el programa: si el diagnóstico falla, se calla y sigue."""
from __future__ import annotations

import ctypes
import faulthandler
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

DB_NAME = "diagnostico.db"
FILES_DIR = "diagnostico"
SAMPLE_EVERY_S = 30          # cada cuánto se apunta cómo va cada canal y el PC
KEEP_SAMPLES_DAYS = 30
KEEP_EVENTS_DAYS = 90
REPEAT_WINDOW_S = 60         # lo mismo repetido en este tiempo se apunta una vez (con cuántas veces)
LEVELS = ("info", "aviso", "error", "grave")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_CHANNEL_IN_TEXT = re.compile(r"^\[([a-z0-9_]{2,25})\]")

SCHEMA = """
CREATE TABLE IF NOT EXISTS eventos (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, sesion TEXT, proceso TEXT, nivel TEXT NOT NULL,
    componente TEXT, canal TEXT, tipo TEXT NOT NULL, mensaje TEXT, detalles TEXT
);
CREATE INDEX IF NOT EXISTS eventos_ts ON eventos(ts);
CREATE TABLE IF NOT EXISTS muestras (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, sesion TEXT, ambito TEXT NOT NULL, datos TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS muestras_ts ON muestras(ts);
"""


def _dumps(d) -> str:
    return json.dumps(d, ensure_ascii=False, default=lambda o: o.item() if hasattr(o, "item") else str(o))


def iso(t: float | None) -> str | None:
    from .util import iso as _iso

    return _iso(t)


def db_path(cfg) -> Path:
    return cfg.path(cfg.storage.db_path).parent / DB_NAME


def files_dir(cfg) -> Path:
    """Carpeta de las fotos del diagnóstico (lecturas sin confirmar, marcas) y de los informes."""
    return cfg.path(cfg.storage.db_path).parent / FILES_DIR


# --------------------------------------------------------------------------- #
# Dónde se escribe
# --------------------------------------------------------------------------- #
class Journal:
    """La base de datos del diagnóstico. Se puede usar desde varios hilos y varios procesos."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=5)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self._lock = threading.Lock()
        self.failures = 0

    def write_event(self, row: dict) -> None:
        with self._lock:
            self.db.execute(
                "INSERT INTO eventos (ts, sesion, proceso, nivel, componente, canal, tipo, mensaje, detalles)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (row["ts"], row.get("sesion"), row.get("proceso"), row.get("nivel") or "info", row.get("componente"),
                 row.get("canal"), row.get("tipo") or "?", row.get("mensaje"), row.get("detalles")),
            )

    def write_samples(self, ts: float, session: str | None, rows: list[tuple[str, dict]]) -> None:
        with self._lock:
            self.db.execute("BEGIN")
            try:
                self.db.executemany("INSERT INTO muestras (ts, sesion, ambito, datos) VALUES (?,?,?,?)",
                                    [(ts, session, scope, _dumps(data)) for scope, data in rows])
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise

    def prune(self, now: float | None = None) -> None:
        now = now or time.time()
        with self._lock:
            self.db.execute("DELETE FROM muestras WHERE ts < ?", (now - KEEP_SAMPLES_DAYS * 86400,))
            self.db.execute("DELETE FROM eventos WHERE ts < ?", (now - KEEP_EVENTS_DAYS * 86400,))

    def close(self) -> None:
        try:
            self.db.close()
        except Exception:
            pass


class _Remote:
    """En un proceso de pantalla: los eventos van al proceso principal por la cola."""

    def __init__(self, q):
        self.q = q

    def write_event(self, row: dict) -> None:
        self.q.put({"_tipo": "evento", **row})


_backend: Journal | _Remote | None = None
_proc = "?"
_session: str | None = None
_lock = threading.Lock()
_recent: dict[tuple, list] = {}
_guard = threading.local()
_crash_fh = None


def init_local(path: Path, proc: str, session: str | None = None) -> Journal | None:
    """Proceso principal y panel: escriben directamente en la base de datos."""
    global _backend, _proc, _session
    _proc, _session = proc, session
    try:
        _backend = Journal(path)
    except Exception as e:  # sin diagnóstico el programa sigue funcionando igual
        logging.getLogger("diag").error("No se pudo abrir el diagnóstico (%s): %s", path, e)
        _backend = None
    return _backend if isinstance(_backend, Journal) else None


def init_remote(q, proc: str, session: str | None = None) -> None:
    global _backend, _proc, _session
    _backend, _proc, _session = _Remote(q), proc, session


def journal() -> Journal | None:
    return _backend if isinstance(_backend, Journal) else None


def set_session(session: str | None) -> None:
    global _session
    _session = session


def write_row(row: dict) -> None:
    """Guarda un evento que viene ya hecho de otro proceso."""
    j = journal()
    if j is None:
        return
    try:
        j.write_event(row)
    except Exception:
        j.failures += 1


def event(kind: str, message: str, *, level: str = "info", component: str | None = None,
          channel: str | None = None, details: dict | None = None, ts: float | None = None) -> None:
    """Apunta algo que ha pasado. Nunca lanza excepciones ni se queda esperando."""
    if getattr(_guard, "busy", False) or _backend is None:
        return
    _guard.busy = True
    try:
        ts = ts or time.time()
        if channel is None and message:
            m = _CHANNEL_IN_TEXT.match(message)
            channel = m.group(1) if m else None
        key = (kind, component, channel, (message or "")[:160])
        with _lock:
            seen = _recent.get(key)
            if seen and ts - seen[0] < REPEAT_WINDOW_S:
                seen[1] += 1
                return
            repeated = seen[1] if seen else 0
            _recent[key] = [ts, 0]
            if len(_recent) > 2000:
                for k in [k for k, v in _recent.items() if ts - v[0] > REPEAT_WINDOW_S]:
                    del _recent[k]
        d = dict(details or {})
        if repeated:
            d["repeticiones_sin_apuntar"] = repeated  # veces que pasó lo mismo en el minuto anterior
        _backend.write_event({
            "ts": ts, "sesion": _session, "proceso": _proc, "nivel": level if level in LEVELS else "info",
            "componente": component, "canal": channel, "tipo": kind, "mensaje": (message or "")[:4000],
            "detalles": _dumps(d) if d else None,
        })
    except Exception:
        j = journal()
        if j is not None:
            j.failures += 1
    finally:
        _guard.busy = False


def sample(rows: list[tuple[str, dict]], ts: float | None = None) -> None:
    j = journal()
    if j is None or not rows:
        return
    try:
        j.write_samples(ts or time.time(), _session, rows)
    except Exception:
        j.failures += 1


# --------------------------------------------------------------------------- #
# Captura automática: avisos y errores del log, errores no controlados y caídas de Python
# --------------------------------------------------------------------------- #
class JournalHandler(logging.Handler):
    """Todo lo que se escribe en el log como aviso o error (con su traza) también va al diagnóstico.
    Para no apuntar algo, se escribe con extra={"diag": False}."""

    def __init__(self):
        super().__init__(logging.WARNING)

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == "diag" or getattr(record, "diag", True) is False:
            return
        try:
            level = ("grave" if record.levelno >= logging.CRITICAL else
                     "error" if record.levelno >= logging.ERROR else "aviso")
            d = {"origen": f"{Path(record.pathname).name}:{record.lineno}", "hilo": record.threadName}
            if record.exc_info and record.exc_info[0]:
                d["traza"] = "".join(traceback.format_exception(*record.exc_info))[-6000:]
            event("registro", record.getMessage(), level=level, component=record.name, details=d, ts=record.created)
        except Exception:
            pass


def install(log_dir: Path, proc: str) -> None:
    """Engancha el diagnóstico a todo el proceso. Llamar después de setup_logging()."""
    root = logging.getLogger()
    if not any(isinstance(h, JournalHandler) for h in root.handlers):
        root.addHandler(JournalHandler())
    fail = logging.getLogger("fallo")

    def hook(t, v, tb):
        if issubclass(t, KeyboardInterrupt):
            return sys.__excepthook__(t, v, tb)
        fail.critical("Error no controlado: %s", v, exc_info=(t, v, tb))

    def thread_hook(args):
        if args.exc_type is SystemExit:
            return
        fail.critical("Error no controlado en el hilo %s: %s", getattr(args.thread, "name", "?"), args.exc_value,
                      exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    sys.excepthook = hook
    threading.excepthook = thread_hook
    enable_crash_file(log_dir, proc)


def crash_file(log_dir: Path, proc: str) -> Path:
    return Path(log_dir) / f"fallos_{proc}.log"


def enable_crash_file(log_dir: Path, proc: str) -> None:
    """Si Python muere de golpe (access violation en la GPU, memoria...), deja escrito dónde estaba
    cada hilo. Cada arranque añade una cabecera; lo que haya debajo de la última es de este proceso."""
    global _crash_fh
    path = crash_file(log_dir, proc)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > 1_000_000:
            path.write_text("", encoding="utf-8")
        _crash_fh = open(path, "a", encoding="utf-8")
        _crash_fh.write(f"\n=== {proc} pid {os.getpid()} arrancado {iso(time.time())} ===\n")
        _crash_fh.flush()
        faulthandler.enable(file=_crash_fh, all_threads=True)
    except Exception:
        pass


def crash_report(log_dir: Path, proc: str) -> str | None:
    """Lo que escribió Python al morir la última vez que arrancó ese proceso (None si nada)."""
    try:
        text = crash_file(log_dir, proc).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    last = text.rsplit("\n=== ", 1)[-1]
    body = "\n".join(last.splitlines()[1:]).strip()
    return body[-6000:] or None


def tail(path: Path, lines: int = 12, max_bytes: int = 6000) -> str | None:
    """Las últimas líneas de un archivo de texto (para adjuntarlas a un evento)."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            text = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    out = "\n".join(text.splitlines()[-lines:]).strip()
    return out or None


EXIT_ALREADY_RUNNING = 75

_EXIT_CODES = {
    0: "salida normal",
    1: "error de Python, o cerrado a la fuerza (taskkill)",
    3: "abortado por una librería nativa",
    EXIT_ALREADY_RUNNING: "no arrancó porque ya había otro Code Hunter vigilando con la misma carpeta de datos",
    0xC0000005: "fallo de memoria en una librería nativa (access violation): suele venir del driver de "
                "la GPU, de DirectML o de OpenCV",
    0xC0000409: "una librería nativa se abortó a sí misma (stack buffer overrun)",
    0xC00000FD: "desbordamiento de pila",
    0xC0000374: "memoria dañada (heap corruption)",
    0xC0000017: "Windows se quedó sin memoria",
    0xC000013A: "cerrado con Ctrl+C o al cerrar su ventana",
    0xC0000142: "no pudo arrancar (fallo al iniciar una DLL): pasa si Windows se está apagando o falta memoria",
    0x40010004: "cerrado porque Windows se apagaba o se cerraba la sesión",
    0xCFFFFFFF: "la aplicación dejó de responder y Windows la cerró",
}


def explain_exit(code: int | None) -> str:
    """Código de salida de un proceso de Windows en palabras."""
    if code is None:
        return "sigue en marcha"
    if code == -15:
        return "-15: cerrado a la fuerza por el propio programa (no respondía al pedirle que parase)"
    u = code & 0xFFFFFFFF
    text = _EXIT_CODES.get(u, "código desconocido")
    return f"{code} (0x{u:08X}): {text}" if u > 255 else f"{code}: {text}"


# --------------------------------------------------------------------------- #
# El PC: CPU, memoria, red, GPU, disco, energía
# --------------------------------------------------------------------------- #
class _FILETIME(ctypes.Structure):
    _fields_ = [("lo", ctypes.c_uint32), ("hi", ctypes.c_uint32)]


class _MEMSTATUS(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_uint32), ("dwMemoryLoad", ctypes.c_uint32),
                ("ullTotalPhys", ctypes.c_uint64), ("ullAvailPhys", ctypes.c_uint64),
                ("ullTotalPageFile", ctypes.c_uint64), ("ullAvailPageFile", ctypes.c_uint64),
                ("ullTotalVirtual", ctypes.c_uint64), ("ullAvailVirtual", ctypes.c_uint64),
                ("ullAvailExtendedVirtual", ctypes.c_uint64)]


class _PROCMEM(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_uint32), ("PageFaultCount", ctypes.c_uint32),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]


class _IFROW(ctypes.Structure):  # MIB_IFROW (iphlpapi), 860 bytes
    _fields_ = [("wszName", ctypes.c_wchar * 256), ("dwIndex", ctypes.c_uint32), ("dwType", ctypes.c_uint32),
                ("dwMtu", ctypes.c_uint32), ("dwSpeed", ctypes.c_uint32), ("dwPhysAddrLen", ctypes.c_uint32),
                ("bPhysAddr", ctypes.c_ubyte * 8), ("dwAdminStatus", ctypes.c_uint32),
                ("dwOperStatus", ctypes.c_uint32), ("dwLastChange", ctypes.c_uint32),
                ("dwInOctets", ctypes.c_uint32), ("dwInUcastPkts", ctypes.c_uint32),
                ("dwInNUcastPkts", ctypes.c_uint32), ("dwInDiscards", ctypes.c_uint32),
                ("dwInErrors", ctypes.c_uint32), ("dwInUnknownProtos", ctypes.c_uint32),
                ("dwOutOctets", ctypes.c_uint32), ("dwOutUcastPkts", ctypes.c_uint32),
                ("dwOutNUcastPkts", ctypes.c_uint32), ("dwOutDiscards", ctypes.c_uint32),
                ("dwOutErrors", ctypes.c_uint32), ("dwOutQLen", ctypes.c_uint32), ("dwDescrLen", ctypes.c_uint32),
                ("bDescr", ctypes.c_ubyte * 256)]


class _POWER(ctypes.Structure):
    _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                ("BatteryLifeTime", ctypes.c_uint32), ("BatteryFullLifeTime", ctypes.c_uint32)]


_IF_ETHERNET, _IF_WIFI, _IF_UP = 6, 71, 5


def network_adapters() -> list[dict]:
    """Adaptadores de red de verdad (cable y Wi-Fi) con sus contadores de bytes recibidos."""
    try:
        iphlp = ctypes.windll.iphlpapi
        size = ctypes.c_uint32(0)
        iphlp.GetIfTable(None, ctypes.byref(size), False)
        buf = ctypes.create_string_buffer(size.value)
        if iphlp.GetIfTable(buf, ctypes.byref(size), False) != 0:
            return []
        n = ctypes.c_uint32.from_buffer(buf).value
        rows = (_IFROW * n).from_buffer(buf, 4)
    except Exception:
        return []
    out = []
    for r in rows:
        if r.dwType not in (_IF_ETHERNET, _IF_WIFI):
            continue
        descr = bytes(r.bDescr[: max(0, r.dwDescrLen - 1)]).decode("utf-8", errors="replace")
        out.append({"tipo": "Wi-Fi" if r.dwType == _IF_WIFI else "cable", "nombre": descr,
                    "conectado": r.dwOperStatus == _IF_UP, "mbps_enlace": round(r.dwSpeed / 1e6),
                    "bytes_recibidos": r.dwInOctets, "indice": r.dwIndex})
    return out


def power_status() -> dict:
    """¿Enchufado o con batería?"""
    p = _POWER()
    try:
        if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(p)):
            return {}
    except Exception:
        return {}
    return {"enchufado": {0: False, 1: True}.get(p.ACLineStatus),
            "bateria_pct": None if p.BatteryLifePercent == 255 else p.BatteryLifePercent}


def boot_time() -> float | None:
    """Hora a la que arrancó Windows."""
    try:
        k32 = ctypes.windll.kernel32
        k32.GetTickCount64.restype = ctypes.c_uint64
        return time.time() - k32.GetTickCount64() / 1000
    except Exception:
        return None


def process_memory_mb(pid: int) -> float | None:
    try:
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = ctypes.c_void_p
        h = k32.OpenProcess(0x1000 | 0x0010, False, pid)  # QUERY_LIMITED_INFORMATION | VM_READ
        if not h:
            return None
        try:
            pm = _PROCMEM()
            pm.cb = ctypes.sizeof(pm)
            if not k32.K32GetProcessMemoryInfo(ctypes.c_void_p(h), ctypes.byref(pm), pm.cb):
                return None
            return round(pm.PagefileUsage / 2**20, 1)  # memoria propia del proceso (la que crece si hay fugas)
        finally:
            k32.CloseHandle(ctypes.c_void_p(h))
    except Exception:
        return None


def gpu_status(timeout: float = 4) -> dict | None:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    try:
        out = subprocess.run(
            [exe, "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=timeout, creationflags=_NO_WINDOW).stdout
        name, util, used, total, temp = [x.strip() for x in out.splitlines()[0].split(",")]
        num = lambda s: float(s) if s.replace(".", "", 1).isdigit() else None  # noqa: E731
        return {"nombre": name, "uso_pct": num(util), "memoria_mb": num(used), "memoria_total_mb": num(total),
                "temperatura": num(temp)}
    except Exception:
        return None


class SystemProbe:
    """Cómo va el PC. Cada lectura compara con la anterior (CPU y red son ritmos)."""

    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self._cpu: tuple[int, int] | None = None
        self._net: tuple[float, dict[int, int]] | None = None

    def _cpu_pct(self) -> float | None:
        idle, kernel, user = _FILETIME(), _FILETIME(), _FILETIME()
        try:
            if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
                return None
        except Exception:
            return None
        val = lambda f: (f.hi << 32) | f.lo  # noqa: E731
        total, free = val(kernel) + val(user), val(idle)  # el tiempo del kernel ya incluye el de reposo
        prev, self._cpu = self._cpu, (total, free)
        if prev is None or total <= prev[0]:
            return None
        return round(100 * (1 - (free - prev[1]) / (total - prev[0])), 1)

    def _network(self, now: float) -> dict:
        adapters = [a for a in network_adapters() if a["conectado"]]
        counters = {a["indice"]: a["bytes_recibidos"] for a in adapters}
        prev, self._net = self._net, (now, counters)
        out: dict = {}
        if adapters:
            # Windows enseña cada adaptador varias veces (filtros): cuenta el que más recibe
            best = None
            if prev is not None and now > prev[0]:
                for a in adapters:
                    if a["indice"] in prev[1]:
                        delta = (a["bytes_recibidos"] - prev[1][a["indice"]]) % 2**32
                        if best is None or (delta, a["bytes_recibidos"]) > (best[0], best[1]["bytes_recibidos"]):
                            best = (delta, a)
            a = best[1] if best else max(adapters, key=lambda x: x["mbps_enlace"])
            out = {"red_tipo": a["tipo"], "red_enlace_mbps": a["mbps_enlace"]}
            if best:
                out["red_mbps"] = round(best[0] * 8 / 1e6 / (now - prev[0]), 1)
        return out

    def read(self, pids: dict[str, int] | None = None, gpu: bool = True) -> dict:
        now = time.time()
        d: dict = {"cpu_pct": self._cpu_pct()}
        ms = _MEMSTATUS()
        ms.dwLength = ctypes.sizeof(ms)
        try:
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                d["ram_pct"] = ms.dwMemoryLoad
                d["ram_libre_mb"] = round(ms.ullAvailPhys / 2**20)
        except Exception:
            pass
        try:
            d["disco_libre_gb"] = round(shutil.disk_usage(self.data_dir).free / 1e9, 1)
        except OSError:
            pass
        d.update(self._network(now))
        if gpu:
            g = gpu_status()
            if g:
                d.update({"gpu_pct": g["uso_pct"], "gpu_memoria_mb": g["memoria_mb"], "gpu_temp": g["temperatura"]})
        d.update({f"memoria_mb_{name}": process_memory_mb(pid) for name, pid in (pids or {}).items() if pid})
        p = power_status()
        if p.get("enchufado") is False:
            d["con_bateria"] = True
            d["bateria_pct"] = p.get("bateria_pct")
        return d


STATUS_CONTROL_C_EXIT = 0xC000013A  # código de salida de un proceso al que Windows cerró con su ventana

# Avisos de Windows a un programa de consola justo antes de matarlo (no Ctrl+C ni Ctrl+Pausa)
_CONSOLE_GOODBYES = {2: "se cerró la ventana", 5: "se cerró la sesión de Windows", 6: "Windows se apagó o se reinició"}
_console_handlers: list = []  # ctypes no guarda la referencia: sin esto Python tiraría la función


def on_console_close(fn) -> bool:
    """Llama a fn(motivo) cuando Windows va a matar el proceso porque se cierra su ventana, la sesión
    o el PC. fn corre en un hilo aparte y tiene unos 5 s: en cuanto vuelve, Windows mata el proceso.
    Sin esto el proceso muere sin poder apuntar nada y parece que se ha colgado."""
    try:
        from ctypes import wintypes

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
        def handler(kind):
            reason = _CONSOLE_GOODBYES.get(kind)
            if reason is None:
                return False  # Ctrl+C y Ctrl+Pausa siguen como siempre
            try:
                fn(reason)
            except Exception:
                pass
            return True

        if not ctypes.windll.kernel32.SetConsoleCtrlHandler(handler, True):
            return False
        _console_handlers.append(handler)
        return True
    except Exception:
        return False


def keep_awake() -> bool:
    """Pide a Windows que no se suspenda mientras el programa vigila (como hace un reproductor de
    vídeo). Se quita sola al cerrarse el programa. No evita la suspensión al cerrar la tapa."""
    try:
        return bool(ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001))
    except Exception:
        return False
