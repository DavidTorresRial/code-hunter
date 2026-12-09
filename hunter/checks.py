"""Comprobación previa: todo lo que se puede revisar antes del día en que tiene que funcionar.

Cada comprobación devuelve {"nombre", "estado": "ok" | "aviso" | "mal", "detalle"}. No cambia
nada del PC: solo mira y, si algo está mal, dice qué hacer."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import diag
from .config import stream_url

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _r(nombre: str, estado: str, detalle: str) -> dict:
    return {"nombre": nombre, "estado": estado, "detalle": detalle}


def _run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    return subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=_NO_WINDOW, env=env,
                          stdin=subprocess.DEVNULL)


def ntp_offset(server: str = "time.windows.com", timeout: float = 3) -> float:
    """Segundos que va adelantado el reloj de internet respecto al del PC (positivo = PC atrasado)."""
    msg = b"\x1b" + 47 * b"\0"
    t1 = time.time()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        s.sendto(msg, (server, 123))
        data, _ = s.recvfrom(48)
    t4 = time.time()

    def stamp(off: int) -> float:
        sec, frac = struct.unpack("!II", data[off : off + 8])
        return sec - 2208988800 + frac / 2**32

    return ((stamp(32) - t1) + (stamp(40) - t4)) / 2


# --------------------------------------------------------------------------- comprobaciones
def check_config(cfg) -> dict:
    from .config import load_config

    load_config(cfg.source)
    n, video, chat = len(cfg.channels), len(cfg.screen_channels()), len(cfg.chat_channels())
    if not n:
        return _r("Configuración", "mal", "No hay ningún canal en la lista")
    return _r("Configuración", "ok", f"{n} canales: vídeo de {video}, chat de {chat}"
              + (f", máximo {cfg.screen.max_videos} vídeos a la vez" if cfg.screen.max_videos else ""))


def check_ffmpeg(cfg) -> dict:
    from .stream import resolve_ffmpeg

    path = resolve_ffmpeg(cfg.screen.ffmpeg)
    out = _run([path, "-hide_banner", "-version"], 15).stdout.decode("utf-8", "replace").splitlines()
    return _r("ffmpeg", "ok", (out[0] if out else path)[:120])


def check_streamlink() -> dict:
    p = _run([sys.executable, "-m", "streamlink", "--version"], 30)
    text = (p.stdout or p.stderr).decode("utf-8", "replace").strip()
    return _r("streamlink", "ok" if p.returncode == 0 else "mal", text[:120] or f"código {p.returncode}")


def _channel_live(ch: str) -> tuple[str, bool | None, str]:
    try:
        p = _run([sys.executable, "-m", "streamlink", "--json", stream_url(ch)], 40)
        d = json.loads(p.stdout.decode("utf-8", "replace") or "{}")
    except subprocess.TimeoutExpired:
        return ch, None, "no contesta (40 s)"
    except ValueError:
        return ch, None, "respuesta rara de streamlink"
    if d.get("streams"):
        best = [q for q in d["streams"] if q not in ("worst", "best")]
        return ch, True, ", ".join(best[-3:])
    err = str(d.get("error") or "")
    return ch, False if "No playable streams" in err or not err else None, err[:120]


def check_channels(cfg) -> dict:
    chans = cfg.channels[:40]
    if not chans:
        return _r("Canales", "aviso", "No hay canales")
    with ThreadPoolExecutor(6) as ex:
        res = list(ex.map(_channel_live, chans))
    live = [c for c, ok, _ in res if ok]
    bad = [f"{c} ({why})" for c, ok, why in res if ok is None]
    text = (f"{len(live)} en directo ahora" + (f": {', '.join(live)}" if live else "")
            + f"; {sum(1 for _, ok, _ in res if ok is False)} offline")
    if bad:
        return _r("Canales", "mal", text + ". No se pudo comprobar: " + "; ".join(bad))
    return _r("Canales", "ok", text)


def check_chat(cfg) -> dict:
    if not cfg.chat_channels():
        return _r("Chat de Twitch", "ok", "No se mira el chat de ningún canal")
    t = time.time()
    raw = socket.create_connection(("irc.chat.twitch.tv", 6697), timeout=10)
    with ssl.create_default_context().wrap_socket(raw, server_hostname="irc.chat.twitch.tv") as s:
        s.settimeout(10)
        s.sendall(b"PASS SCHMOOPIIE\r\nNICK justinfan" + str(int(t) % 90000 + 10000).encode() + b"\r\n")
        buf = b""
        while b" 001 " not in buf:
            chunk = s.recv(4096)
            if not chunk:
                return _r("Chat de Twitch", "mal", "El servidor del chat cerró la conexión")
            buf += chunk
    return _r("Chat de Twitch", "ok", f"Conecta en {1000 * (time.time() - t):.0f} ms")


def check_clock() -> dict:
    off = None
    for server in ("time.windows.com", "pool.ntp.org"):
        try:
            off = ntp_offset(server)
            break
        except OSError:
            continue
    if off is None:
        return _r("Hora del PC", "aviso", "No se pudo comparar con la hora de internet")
    side = "atrasado" if off > 0 else "adelantado"
    text = f"El reloj del PC va {abs(off):.2f} s {side}"
    if abs(off) < 1:
        return _r("Hora del PC", "ok", text)
    return _r("Hora del PC", "aviso", text + ". No afecta a la detección, pero las horas de las fichas y el retraso "
              "de Twitch salen desplazados. Se arregla en Configuración de Windows → Hora → «Sincronizar ahora».")


def check_disk(cfg) -> dict:
    free = shutil.disk_usage(cfg.path(cfg.storage.db_path).parent).free / 1e9
    state = "mal" if free < 2 else "aviso" if free < 10 else "ok"
    return _r("Disco", state, f"{free:.0f} GB libres")


def check_gpu(cfg) -> dict:
    g = diag.gpu_status()
    import onnxruntime as ort

    providers = ort.get_available_providers()
    want = {"dml": "DmlExecutionProvider", "cuda": "CUDAExecutionProvider"}.get(cfg.ocr.device)
    name = f"{g['nombre']} ({g['temperatura']:g} °C, {g['uso_pct']:g} % de uso)" if g else "sin nvidia-smi"
    if want and want not in providers:
        return _r("GPU para el OCR", "mal", f"{name}. ONNX Runtime no ofrece {want}: el OCR iría por CPU")
    return _r("GPU para el OCR", "ok", f"{name}; motor {want or 'CPU'}")


def check_models(cfg) -> dict:
    if cfg.ocr.engine != "fast":
        return _r("Modelos de OCR", "ok", "Motor rapidocr: los gestiona él")
    spec = importlib.util.find_spec("rapidocr")
    if spec is None or not spec.origin:
        return _r("Modelos de OCR", "mal", "No está instalado rapidocr")
    root = Path(spec.origin).parent / "models"
    missing = [n for n in (f"PP-OCRv6_det_{cfg.ocr.model}.onnx", f"PP-OCRv6_rec_{cfg.ocr.model}.onnx")
               if not (root / n).exists()]
    if missing:
        return _r("Modelos de OCR", "aviso", f"Faltan {', '.join(missing)}: se descargan al encender (hace falta internet)")
    return _r("Modelos de OCR", "ok", f"PP-OCRv6 {cfg.ocr.model}")


def check_network() -> dict:
    probe = diag.SystemProbe(Path("."))
    probe.read(gpu=False)
    time.sleep(1.0)
    d = probe.read(gpu=False)
    if not d.get("red_tipo"):
        return _r("Red", "mal", "No hay ningún adaptador de red conectado")
    text = f"Por {d['red_tipo']} ({d['red_enlace_mbps']} Mbps de enlace)"
    if d["red_tipo"] == "Wi-Fi":
        return _r("Red", "aviso", text + ". Por Wi-Fi caben menos vídeos a la vez: mejor el cable o la banda de 5 GHz")
    return _r("Red", "ok", text)


def check_power() -> dict:
    p = diag.power_status()
    if p.get("enchufado") is False:
        pct = p.get("bateria_pct")
        return _r("Energía", "mal" if pct is not None and pct < 50 else "aviso",
                  f"El portátil va con batería ({pct} %): enchúfalo" if pct is not None else "Va con batería: enchúfalo")
    return _r("Energía", "ok", "Enchufado. Mientras vigila, el programa no deja que Windows se suspenda "
              "(cerrar la tapa sí lo suspende, según cómo lo tengas en Windows)")


def check_folders(cfg) -> dict:
    for d in (cfg.path(cfg.storage.db_path).parent, cfg.path("logs"), cfg.path(cfg.storage.codes_dir)):
        d.mkdir(parents=True, exist_ok=True)
        probe = d / ".prueba_escritura"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    return _r("Carpetas", "ok", "Se puede escribir en data/ y logs/")


def check_program(state: dict | None, running: bool) -> dict:
    if not running or not state:
        return _r("Programa", "aviso", "Está apagado: enciéndelo antes de que empiece lo importante")
    probs = state.get("problemas") or []
    if probs:
        return _r("Programa", "mal" if any(p["nivel"] in ("error", "grave") for p in probs) else "aviso",
                  "En marcha, con problemas: " + "; ".join(p["mensaje"] for p in probs[:5]))
    return _r("Programa", "ok", "En marcha y sin problemas")


def run_all(cfg, state: dict | None = None, running: bool = False) -> dict:
    jobs = [
        ("Configuración", lambda: check_config(cfg)), ("ffmpeg", lambda: check_ffmpeg(cfg)),
        ("streamlink", check_streamlink), ("Canales en Twitch", lambda: check_channels(cfg)),
        ("Chat de Twitch", lambda: check_chat(cfg)), ("Hora del PC", check_clock), ("Disco", lambda: check_disk(cfg)),
        ("GPU para el OCR", lambda: check_gpu(cfg)), ("Modelos de OCR", lambda: check_models(cfg)),
        ("Red", check_network), ("Energía", check_power),
        ("Carpetas", lambda: check_folders(cfg)), ("Programa", lambda: check_program(state, running)),
    ]

    def safe(item):
        name, fn = item
        t = time.time()
        try:
            r = fn()
        except Exception as e:
            r = _r(name, "mal", f"{type(e).__name__}: {e}"[:300])
        r["ms"] = round(1000 * (time.time() - t))
        return r

    t0 = time.time()
    with ThreadPoolExecutor(8) as ex:
        results = list(ex.map(safe, jobs))
    count = {k: sum(1 for r in results if r["estado"] == k) for k in ("ok", "aviso", "mal")}
    out = {"hora": diag.iso(t0), "ts": t0, "segundos": round(time.time() - t0, 1), "resumen": count,
           "resultados": results}
    level = "error" if count["mal"] else "aviso" if count["aviso"] else "info"
    diag.event("comprobacion", f"Comprobación previa: {count['ok']} bien, {count['aviso']} avisos, {count['mal']} mal",
               level=level, component="comprobacion", details=out)
    return out
