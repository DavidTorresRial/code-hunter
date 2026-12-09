"""Problemas que se están dando ahora mismo, para el panel y para el diagnóstico.

`find_problems` mira el estado del programa y dice qué va mal; `Health` lleva la cuenta de
cuándo empieza cada problema, cuándo se resuelve y cuánto ha durado (y lo apunta en el
diagnóstico). Un problema tiene que mantenerse unos segundos para contar: así un tropiezo
de un instante no llena el registro."""
from __future__ import annotations

import time

from . import diag
from .config import platform

RESOLVE_AFTER_S = 10  # un problema se da por resuelto cuando lleva este tiempo sin darse


def _dur(s: float) -> str:
    s = int(s)
    return f"{s // 3600} h {s % 3600 // 60} min" if s >= 3600 else f"{s // 60} min {s % 60} s" if s >= 60 else f"{s} s"


class Health:
    def __init__(self, emit=None):
        self.emit = emit or diag.event
        self.active: dict[str, dict] = {}    # problemas ya avisados
        self._pending: dict[str, float] = {}  # vistos, pero aún no el tiempo suficiente
        self._gone: dict[str, float] = {}     # avisados que han dejado de darse

    def update(self, found: dict[str, dict], now: float | None = None) -> None:
        """`found`: clave -> {"mensaje", "nivel", "canal", "tras_s", "detalles"}."""
        now = now or time.time()
        for key, p in found.items():
            self._gone.pop(key, None)
            if key in self.active:
                self.active[key].update({k: v for k, v in p.items() if k in ("mensaje", "detalles")})
                continue
            first = self._pending.setdefault(key, now)
            if now - first < p.get("tras_s", 0):
                continue
            self._pending.pop(key, None)
            self.active[key] = {**p, "desde": first}
            self.emit("problema", p["mensaje"], level=p.get("nivel", "aviso"), component="salud",
                      channel=p.get("canal"), details={"clave": key, **(p.get("detalles") or {})}, ts=now)
        for key in [k for k in self._pending if k not in found]:
            del self._pending[key]
        for key in [k for k in self.active if k not in found]:
            gone = self._gone.setdefault(key, now)
            if now - gone < RESOLVE_AFTER_S:
                continue
            p = self.active.pop(key)
            del self._gone[key]
            took = gone - p["desde"]
            self.emit("problema_resuelto", f"Resuelto tras {_dur(took)}: {p['mensaje']}", level="info",
                      component="salud", channel=p.get("canal"),
                      details={"clave": key, "duracion_s": round(took, 1), "desde": diag.iso(p["desde"])}, ts=now)

    def close(self, now: float | None = None) -> None:
        """Al parar: los problemas que seguían abiertos se cierran con su duración."""
        now = now or time.time()
        for key, p in list(self.active.items()):
            took = now - p["desde"]
            self.emit("problema_resuelto", f"Seguía al parar el programa ({_dur(took)}): {p['mensaje']}",
                      level="info", component="salud", channel=p.get("canal"),
                      details={"clave": key, "duracion_s": round(took, 1), "al_parar": True}, ts=now)
        self.active.clear()

    def list(self, now: float | None = None) -> list[dict]:
        now = now or time.time()
        order = {"grave": 0, "error": 1, "aviso": 2, "info": 3}
        items = [{"clave": k, "mensaje": p["mensaje"], "nivel": p.get("nivel", "aviso"), "canal": p.get("canal"),
                  "desde": diag.iso(p["desde"]), "segundos": round(now - p["desde"])} for k, p in self.active.items()]
        return sorted(items, key=lambda x: (order.get(x["nivel"], 9), -x["segundos"]))


def find_problems(*, channels: dict[str, dict], chat: dict, procs: list[dict], system: dict,
                  max_lag_s: float, ocr_on_cpu: bool, now: float | None = None) -> dict[str, dict]:
    """Qué va mal ahora mismo.

    - channels: canal -> el estado que va a estado.json (estado, en_directo_segun_twitch,
      fotos_vistas_s, fotos_s_pedidas, retraso_s, en_anuncios, mira_video...).
    - chat: {"activado", "conectado"}.
    - procs: por proceso de pantalla {"numero", "vivo", "ultimo_estado_ts", "reinicios_10min"}.
    - system: la última muestra del PC (SystemProbe.read)."""
    now = now or time.time()
    out: dict[str, dict] = {}
    if chat.get("activado") and not chat.get("conectado"):
        out["chat"] = {"mensaje": "El chat de Twitch está desconectado: no se ven los códigos del chat",
                       "nivel": "error", "tras_s": 20}
    for p in procs:
        n = p["numero"]
        if not p.get("vivo"):
            out[f"proceso:{n}"] = {"mensaje": f"El proceso de pantalla {n} está caído: sus canales no se miran",
                                   "nivel": "error"}
        elif p.get("ultimo_estado_ts") and now - p["ultimo_estado_ts"] > 25:
            out[f"proceso_mudo:{n}"] = {"mensaje": f"El proceso de pantalla {n} no responde desde hace "
                                                   f"{now - p['ultimo_estado_ts']:.0f} s", "nivel": "error"}
        if p.get("reinicios_10min", 0) >= 3:
            out[f"reinicios:{n}"] = {"mensaje": f"El proceso de pantalla {n} se ha caído {p['reinicios_10min']} "
                                                "veces en 10 minutos", "nivel": "grave"}
    if ocr_on_cpu:
        out["ocr_cpu"] = {"mensaje": "El OCR va por la CPU en vez de la GPU: lee muchas menos fotos por segundo",
                          "nivel": "error"}
    for ch, c in channels.items():
        if not c.get("mira_video") or c.get("estado") == "en espera":
            continue
        state, live = c.get("estado"), c.get("en_directo_segun_twitch")
        if live and not c.get("en_anuncios") and state != "en directo":
            out[f"sin_video:{ch}"] = {"mensaje": f"[{ch}] {platform(ch)} dice que está en directo pero no llega su vídeo "
                                                 f"(estado: {state or 'sin noticias de su proceso de pantalla'})",
                                      "nivel": "error", "canal": ch, "tras_s": 60}
        if state != "en directo" or c.get("en_anuncios"):
            continue
        lag = c.get("retraso_s") or 0
        if max_lag_s and lag >= max_lag_s:
            out[f"retraso:{ch}"] = {"mensaje": f"[{ch}] el vídeo va {lag:.1f} s tarde", "nivel": "aviso",
                                    "canal": ch, "tras_s": 15, "detalles": {"retraso_s": lag}}
        seen, wanted = c.get("fotos_vistas_s"), c.get("fotos_s_pedidas")
        # Si el vídeo llega a golpes (canal sin baja latencia en Twitch), analizar pocas fotos es lo
        # normal y no es culpa del PC: eso se cuenta aparte, no como problema
        smooth = not c.get("a_golpes") and (c.get("hueco_max_s") or 0) < 1.0
        if seen is not None and wanted and seen < 0.6 * wanted and smooth:
            out[f"lento:{ch}"] = {"mensaje": f"[{ch}] no da abasto: analiza {seen:.1f} de {wanted:g} fotos/s",
                                  "nivel": "aviso", "canal": ch, "tras_s": 30,
                                  "detalles": {"fotos_vistas_s": seen, "fotos_s_pedidas": wanted}}
    disk = system.get("disco_libre_gb")
    if disk is not None and disk < 5:
        out["disco"] = {"mensaje": f"Queda poco disco: {disk:g} GB libres", "nivel": "error" if disk < 2 else "aviso"}
    if (system.get("ram_pct") or 0) >= 92:
        out["memoria"] = {"mensaje": f"La memoria del PC está al {system['ram_pct']} %", "nivel": "aviso", "tras_s": 30}
    if system.get("con_bateria"):
        pct = system.get("bateria_pct")
        out["bateria"] = {"mensaje": "El portátil va con batería" + (f" ({pct} %)" if pct is not None else ""),
                          "nivel": "error" if pct is not None and pct < 25 else "aviso"}
    if (system.get("gpu_temp") or 0) >= 90:
        out["gpu_temp"] = {"mensaje": f"La GPU está a {system['gpu_temp']:g} °C", "nivel": "aviso", "tras_s": 60}
    return out
