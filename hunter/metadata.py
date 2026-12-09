"""Datos de cada directo (título, categoría, ID de emisión, si está en directo), consultados
con streamlink cada pocos minutos para añadirlos a la ficha de cada código."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import time

from . import diag
from .config import platform, stream_url
from .util import iso

log = logging.getLogger("metadata")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class StreamMetadata:
    def __init__(self, channels: list[str], interval_s: float = 300, parallel: int = 4):
        self.channels = channels
        self.interval_s = interval_s
        self.parallel = parallel
        self._data: dict[str, dict] = {}
        self._history: dict[str, list[dict]] = {ch: [] for ch in channels}
        self._wake: asyncio.Event | None = None
        self.failures: dict[str, int] = {}  # consultas seguidas que han fallado, por canal

    def set_channels(self, channels: list[str]) -> None:
        """Cambia la lista de canales con el programa en marcha (y los consulta ya)."""
        self.channels = list(channels)
        for ch in channels:
            self._history.setdefault(ch, [])
        if self._wake is not None:
            self._wake.set()

    def get(self, channel: str) -> dict:
        d = dict(self._data.get(channel, {}))
        hist = self._history.get(channel) or []
        if hist:
            d["cambios_de_titulo_o_categoria_recientes"] = hist[-5:]
        return d

    async def run(self, stop: asyncio.Event) -> None:
        sem = asyncio.Semaphore(self.parallel)
        self._wake = asyncio.Event()
        stopping = asyncio.ensure_future(stop.wait())
        try:
            while not stop.is_set():
                self._wake.clear()
                await asyncio.gather(*(self._fetch(ch, sem) for ch in list(self.channels)), return_exceptions=True)
                # Hasta la siguiente consulta, salvo que se pare o cambie la lista de canales
                waking = asyncio.ensure_future(self._wake.wait())
                await asyncio.wait({stopping, waking}, timeout=self.interval_s, return_when=asyncio.FIRST_COMPLETED)
                waking.cancel()
        finally:
            stopping.cancel()

    async def _fetch(self, channel: str, sem: asyncio.Semaphore) -> None:
        async with sem:
            url = stream_url(channel)  # Twitch o YouTube: streamlink da lo mismo de los dos
            env = dict(os.environ, PYTHONIOENCODING="utf-8")
            try:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "streamlink", "--json", url,
                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=env, creationflags=_NO_WINDOW,
                )
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=60)
                d = json.loads(out.decode("utf-8", errors="replace") or "{}")
            except (asyncio.TimeoutError, OSError, ValueError) as e:
                log.debug("[%s] no se pudieron leer los datos del directo: %s", channel, e)
                n = self.failures[channel] = self.failures.get(channel, 0) + 1
                if n == 3:  # una suelta pasa; tres seguidas ya es un problema (red, Twitch o streamlink)
                    diag.event("datos_directo", f"[{channel}] tres consultas seguidas a {platform(channel)} han fallado: {e!r}",
                               level="aviso", component="metadata", channel=channel)
                return
            if self.failures.pop(channel, 0) >= 3:
                diag.event("datos_directo", f"[{channel}] se vuelven a leer los datos del directo", component="metadata",
                           channel=channel)
            meta = d.get("metadata") or {}
            new = {
                "en_directo": bool(d.get("streams")),
                "titulo": meta.get("title"),
                "categoria": meta.get("category"),
                "emision_id": meta.get("id"),
                "streamer": meta.get("author"),
                "calidades_disponibles": list((d.get("streams") or {}).keys()),
                "consultado": iso(time.time()),
            }
            old = self._data.get(channel)
            if old and (old.get("titulo"), old.get("categoria")) != (new["titulo"], new["categoria"]) and new["en_directo"]:
                self._history.setdefault(channel, []).append(
                    {"hora": new["consultado"], "titulo": new["titulo"], "categoria": new["categoria"]}
                )
            self._data[channel] = new
