"""Captura de vídeo de un canal: streamlink (baja latencia) -> ffmpeg -> frames BGR.
Solo se guarda el frame más reciente, así nunca se acumula retraso aunque el OCR vaya justo."""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np

from . import diag
from .config import ScreenCfg, is_youtube, stream_url

log = logging.getLogger("stream")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
RESYNC_EVERY_S = 60  # como mucho una reconexión por retraso por minuto y canal
LAG_HOLD_S = 8       # el retraso tiene que mantenerse este tiempo antes de reconectar
AD_SECONDS = re.compile(r"Detected advertisement break of (\d+) second")


def resolve_ffmpeg(name: str) -> str:
    path = shutil.which(name) or (name if Path(name).is_file() else None)
    if not path:
        raise FileNotFoundError(
            f"No encuentro ffmpeg ('{name}'). Instálalo (winget install Gyan.FFmpeg) "
            "o pon la ruta completa en [screen] ffmpeg del config."
        )
    return path


class LagTracker:
    """Cuánto vídeo llevamos de retraso por culpa de la red o del PC.

    ffmpeg entrega exactamente `fps` fotos por cada segundo de vídeo. Si el vídeo llega más
    despacio que el tiempo real (red saturada, PC sin fuerza), pasan más segundos de reloj
    que de vídeo y esa diferencia es retraso: crece mientras dure el atasco. Cuando el atasco
    pasa, lo pendiente llega más rápido que el tiempo real y el canal se pone al día solo
    (medido: de 15 s de retraso a 0 en unos 5 s). Se compara con el mejor momento que se ha
    visto (ir «al día»), y cuenta el mejor dato de los últimos segundos, porque Twitch entrega
    el vídeo a trompicones de ~1 s y eso no es ir tarde."""

    WINDOW_S = 6.0
    GAP_S = 8.0  # un salto así de golpe es un corte del directo (anuncios), no la red

    def __init__(self, fps: float):
        self.fps = float(fps) or 1.0
        self._lock = threading.RLock()  # las fotos llegan en un hilo y el estado se lee en otro
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.t0: float | None = None
            self.n = 0
            self.best = 0.0
            self.recent: deque[tuple[float, float]] = deque()

    def frame(self, now: float) -> None:
        with self._lock:
            if self.t0 is None:
                self.t0 = now
            drift = (now - self.t0) - self.n / self.fps
            if drift < self.best - self.GAP_S:
                self.reset()
                self.t0, drift = now, 0.0
            self.n += 1
            self.best = min(self.best, drift)
            self.recent.append((now, drift))
            while now - self.recent[0][0] > self.WINDOW_S:
                self.recent.popleft()

    def since_last(self, now: float) -> float:
        """Segundos desde la última foto recibida (0 si aún no ha llegado ninguna)."""
        with self._lock:
            return now - self.recent[-1][0] if self.recent else 0.0

    def behind(self, now: float) -> float:
        """Segundos de retraso acumulado (0 = al día)."""
        with self._lock:
            if self.t0 is None:
                return 0.0
            late = (now - self.t0) - self.n / self.fps  # como si la próxima foto llegara ahora mismo
            if now - self.recent[-1][0] < self.WINDOW_S:
                late = min(late, min(d for _, d in self.recent))
            return round(max(0.0, late - self.best), 1)


class ChannelStream(threading.Thread):
    def __init__(self, channel: str, cfg: ScreenCfg, ffmpeg: str, log_dir: Path):
        super().__init__(name=f"stream-{channel}", daemon=True)
        self.channel = channel
        self.cfg = cfg
        self.ffmpeg = ffmpeg
        self.log_dir = log_dir
        self.lag = LagTracker(cfg.fps_per_channel)
        self.state = "iniciando"
        self.frames_in = 0
        self.live_since: float | None = None  # desde cuándo recibimos vídeo sin cortes
        self.reconnects = 0
        self.resyncs = 0                      # reconexiones hechas a propósito por ir con retraso
        self.ads_since: float | None = None   # desde cuándo Twitch tiene el canal en anuncios
        self.ad_seconds = 0                   # lo que Twitch dice que dura la pausa de anuncios
        self.ad_breaks = 0
        self._resync = False
        self._resync_lag = 0.0
        self._last_resync = 0.0
        self._state_since = time.time()
        self._exits: dict = {}                # cómo acabaron streamlink y ffmpeg en la última conexión
        self._gap_max = 0.0                   # el mayor hueco entre dos fotos desde la última consulta
        self.bursty = False                   # el vídeo llega a golpes (sin baja latencia en Twitch)
        self._late_since: float | None = None  # desde cuándo va por encima del retraso permitido
        self._procs_lock = threading.Lock()
        self._lock = threading.Lock()
        self._frame: np.ndarray | None = None
        self._seq = 0
        self._frame_t = 0.0
        self._stop_ev = threading.Event()
        self._procs: list[subprocess.Popen] = []

    # --- API para el escáner -------------------------------------------------
    def latest(self) -> tuple[np.ndarray | None, int, float]:
        with self._lock:
            return self._frame, self._seq, self._frame_t

    def stop(self) -> None:
        self._stop_ev.set()
        self._kill()

    def take_max_gap(self) -> float:
        """Mayor hueco entre dos fotos desde la última vez que se preguntó (y se pone a cero)."""
        gap, self._gap_max = self._gap_max, 0.0
        return round(gap, 2)

    def behind(self) -> float:
        """Segundos de retraso acumulado del vídeo de este canal (0 = al día). Durante una
        pausa de anuncios no llega vídeo, pero eso no es ir con retraso."""
        if self.state != "en directo" or self.ads_since:
            return 0.0
        return self.lag.behind(time.time())

    def maybe_resync(self, now: float | None = None) -> float | None:
        """Si el vídeo lleva un rato con más retraso del permitido ([screen] max_lag_s), corta
        la conexión para que el canal vuelva a entrar por el directo, sin lo que tenía
        pendiente. Devuelve el retraso que llevaba, o None si no ha hecho falta.

        Solo si el retraso se mantiene LAG_HOLD_S segundos: tras un corte corto, lo pendiente
        baja más rápido que el tiempo real y el canal se pone al día solo en un par de segundos
        (medido), y reconectar entonces sería perder ~6 s sin vídeo para nada.
        Y como mucho una vez por minuto y canal: si la red o el PC no dan para más, el retraso
        vuelve a crecer y reconectar sin parar sería peor."""
        now = now or time.time()
        limit = self.cfg.max_lag_s
        late = self.lag.behind(now) if limit > 0 and self.state == "en directo" and not self.ads_since else 0.0
        if late < limit or limit <= 0:
            self._late_since = None
            return None
        if self._late_since is None:
            self._late_since = now
        if now - self._late_since < LAG_HOLD_S or now - self._last_resync < RESYNC_EVERY_S:
            return None
        self._last_resync, self._late_since = now, None
        self.resyncs += 1
        self._resync, self._resync_lag = True, late
        self._kill()  # el bucle de lectura se corta y run() vuelve a conectar enseguida
        return late

    def _on_streamlink_line(self, line: str) -> None:
        """Lo que streamlink cuenta de los anuncios de Twitch. Mientras duran, Twitch manda el
        anuncio en vez del directo y streamlink se lo salta: no llega vídeo de ese canal."""
        m = AD_SECONDS.search(line)
        if m:
            self.ad_seconds = int(m.group(1))
        if "pausing stream output" in line or "Waiting for pre-roll ads" in line:
            if not self.ads_since:
                self.ads_since = time.time()
                self.ad_breaks += 1
                log.info("[%s] Twitch está poniendo anuncios%s: no hay vídeo de este canal hasta que acaben",
                         self.channel, f" ({self.ad_seconds} s)" if self.ad_seconds else "")
        elif "Resuming stream output" in line and self.ads_since:
            took = time.time() - self.ads_since
            log.info("[%s] fin de los anuncios (%.0f s sin vídeo)", self.channel, took)
            diag.event("anuncios", f"[{self.channel}] {took:.0f} s sin vídeo por anuncios", component="video",
                       channel=self.channel, details={"segundos": round(took, 1), "anunciados_s": self.ad_seconds,
                                                      "desde": diag.iso(self.ads_since)})
            self.ads_since = None
            self.ad_seconds = 0
            self.lag.reset()  # tras el corte el vídeo vuelve por el directo: se empieza a contar de cero

    def info(self) -> dict:
        from .util import iso

        return {
            "estado": self.state,
            "retraso_acumulado_s": self.behind(),
            "en_anuncios": bool(self.ads_since),
            "pausas_de_anuncios": self.ad_breaks,
            "reconexiones_por_retraso": self.resyncs,
            "recibiendo_video_desde": iso(self.live_since),
            "fotos_recibidas_en_total": self.frames_in,
            "reconexiones": self.reconnects,
            "calidad_pedida": self.cfg.quality,
            "fotos_por_segundo_pedidas": self.cfg.fps_per_channel,
            "baja_latencia": self.cfg.low_latency,
            "decodificacion": self.cfg.hwaccel,
        }

    # --- bucle interno --------------------------------------------------------
    def _state_to(self, new: str, why: str | None = None, level: str = "info", details: dict | None = None) -> None:
        """Cambia el estado del vídeo y lo apunta en el diagnóstico (con cuánto duró el anterior)."""
        old, now = self.state, time.time()
        if old == new:
            return
        spent, self._state_since = now - self._state_since, now
        self.state = new
        diag.event("canal_estado", f"[{self.channel}] {old} → {new}" + (f" ({why})" if why else ""), level=level,
                   component="video", channel=self.channel,
                   details={"antes": old, "ahora": new, "motivo": why, "segundos_en_el_anterior": round(spent, 1),
                            **(details or {})}, ts=now)

    def _why_it_ended(self, frames: int) -> dict:
        """Lo que contaron streamlink y ffmpeg al acabar la conexión: suele decir por qué se cortó."""
        d = {"fotos_en_esta_conexion": frames, **self._exits}
        for name in ("streamlink", "ffmpeg"):
            text = diag.tail(self.log_dir / f"{name}_{self.channel}.log", 8)
            if text:
                d[f"log_{name}"] = text.rsplit("=== conexión", 1)[-1].split("\n", 1)[-1].strip() or None
        return d

    def run(self) -> None:
        while not self._stop_ev.is_set():
            t_try = time.time()
            try:
                got = self._run_once(t_try)
            except Exception:
                log.exception("[%s] error en la captura", self.channel)
                got = 0
            with self._lock:
                self._frame = None
            self.live_since = None
            if self._stop_ev.is_set():
                break
            if self._resync:  # corte hecho a propósito por ir con retraso: se vuelve a entrar ya
                self._resync = False
                self._state_to("reconectando", "retraso", "aviso", {"retraso_s": round(self._resync_lag, 1)})
                continue
            if got:
                self.reconnects += 1
            if got == 0:
                if self.state != "offline":
                    log.info("[%s] offline, se reintenta cada %.0fs", self.channel, self.cfg.offline_retry_s)
                unexpected = self.state not in ("iniciando", "offline")
                self._state_to("offline", "no se pudo volver a conectar" if unexpected else "no está en directo",
                               details=self._why_it_ended(0) if unexpected else None)
                self._stop_ev.wait(self.cfg.offline_retry_s)
            else:
                log.info("[%s] el vídeo se cortó, reconectando", self.channel)
                self._state_to("reconectando", "corte", "aviso", self._why_it_ended(got))
                self._stop_ev.wait(3)

    def _commands(self) -> tuple[list[str], list[str]]:
        c = self.cfg
        # "info" y no "warning": es el nivel en el que streamlink avisa de los anuncios
        sl = [sys.executable, "-m", "streamlink", "--stdout", "--loglevel", "info"]
        if c.low_latency:
            # Twitch tiene su modo de baja latencia; en YouTube se empieza más cerca del final del
            # directo (2 trozos en vez de 3), que es lo que más retraso quita
            sl += ["--hls-live-edge", "2"] if is_youtube(self.channel) else ["--twitch-low-latency"]
        sl += [stream_url(self.channel), c.quality]

        w, h = c.frame_width, c.frame_height
        vf = (
            f"fps={c.fps_per_channel},"
            f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"
        )
        ff = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-fflags", "nobuffer", "-flags", "low_delay"]
        if c.hwaccel and c.hwaccel != "none":
            ff += ["-hwaccel", c.hwaccel, "-extra_hw_frames", "0"]
        else:
            # Un solo hilo: con varios, ffmpeg guarda fotos en cola para repartirlas y entrega
            # cada una ~0,3 s más tarde (medido). Cuesta ~15 % de un núcleo por canal a 1080p60.
            ff += ["-threads", "1"]
        ff += ["-i", "pipe:0", "-an", "-sn", "-vf", vf, "-pix_fmt", "bgr24", "-f", "rawvideo", "pipe:1"]
        return sl, ff

    def _open_log(self, name: str):
        """Log de una conexión. Se añade al de antes (antes se borraba en cada reconexión y se
        perdía justo lo que explicaba el corte); pasado de 2 MB, el viejo pasa a .log.1."""
        path = self.log_dir / f"{name}_{self.channel}.log"
        try:
            if path.exists() and path.stat().st_size > 2_000_000:
                os.replace(path, path.with_suffix(".log.1"))
        except OSError:
            pass
        f = open(path, "ab")
        f.write(f"\n=== conexión {diag.iso(time.time())} ===\n".encode("utf-8"))
        f.flush()
        return f

    def _run_once(self, t_try: float | None = None) -> int:
        w, h = self.cfg.frame_width, self.cfg.frame_height
        frame_bytes = w * h * 3
        sl_cmd, ff_cmd = self._commands()
        self.log_dir.mkdir(parents=True, exist_ok=True)
        sl_log = self._open_log("streamlink")
        ff_log = self._open_log("ffmpeg")
        n = 0
        notes = None
        sl = ff = None
        self._exits = {}
        self.ads_since, self.ad_seconds = None, 0
        t_try = t_try or time.time()
        try:
            sl = subprocess.Popen(sl_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  creationflags=_NO_WINDOW)

            def read_notes(pipe=sl.stderr) -> None:
                """Lo que dice streamlink: al log del canal y, si habla de anuncios, al estado."""
                for raw in pipe:
                    sl_log.write(raw)
                    sl_log.flush()
                    try:
                        self._on_streamlink_line(raw.decode("utf-8", errors="replace"))
                    except Exception:
                        log.exception("[%s] no se pudo leer un aviso de streamlink", self.channel)

            with self._procs_lock:
                self._procs = [sl]
            notes = threading.Thread(target=read_notes, name=f"avisos-{self.channel}", daemon=True)
            notes.start()
            ff = subprocess.Popen(
                ff_cmd, stdin=sl.stdout, stdout=subprocess.PIPE, stderr=ff_log,
                bufsize=frame_bytes, creationflags=_NO_WINDOW,
            )
            sl.stdout.close()  # para que streamlink se cierre si ffmpeg muere
            with self._procs_lock:
                self._procs = [sl, ff]
            self.lag.reset()
            prev_t, gaps = None, deque(maxlen=60)
            self.bursty = False
            while not self._stop_ev.is_set():
                buf = ff.stdout.read(frame_bytes)
                if len(buf) < frame_bytes:
                    break
                frame = np.frombuffer(buf, np.uint8).reshape(h, w, 3)
                now = time.time()
                with self._lock:
                    self._frame = frame
                    self._seq += 1
                    self._frame_t = now
                self.lag.frame(now)
                n += 1
                self.frames_in += 1
                if prev_t is not None and not self.ads_since:
                    gap = now - prev_t
                    self._gap_max = max(self._gap_max, gap)
                    gaps.append(gap)
                    # A golpes: casi todas las fotos llegan pegadas y de vez en cuando hay un hueco de
                    # segundos. Pasa con los canales que Twitch no emite en baja latencia: el programa
                    # ve el vídeo a trozos de ~2 s y solo puede analizar unas pocas fotos de cada trozo.
                    if not self.bursty and n > 100 and len(gaps) == gaps.maxlen:
                        ordered = sorted(gaps)
                        if ordered[len(ordered) // 2] < 0.03 and ordered[-1] > 1.0:
                            self.bursty = True
                            diag.event("video_a_golpes", f"[{self.channel}] el vídeo llega a golpes (un trozo de "
                                       f"{ordered[-1]:.1f} s de vez en cuando): Twitch no le da baja latencia a este "
                                       "canal, así que se ve hasta ese tiempo más tarde y se analizan menos fotos "
                                       "por segundo. No es el PC ni la red", component="video", channel=self.channel,
                                       details={"hueco_max_s": round(ordered[-1], 2),
                                                "hueco_mediano_ms": round(ordered[len(ordered) // 2] * 1000)})
                prev_t = now
                if n == 1:
                    self.live_since = time.time()
                    self._state_to("en directo", details={"segundos_hasta_el_primer_video": round(self.live_since - t_try, 2),
                                                          "calidad": self.cfg.quality})
                    log.info("[%s] en directo, recibiendo vídeo", self.channel)
        finally:
            # Antes de cerrar nada: ¿quién se cortó primero? (si ffmpeg salió solo, fue la decodificación;
            # si fue streamlink, la conexión con Twitch)
            self._exits = {"streamlink_salio": sl.poll() if sl else None, "ffmpeg_salio": ff.poll() if ff else None}
            self._kill()
            if notes is not None:
                notes.join(timeout=3)  # acaba solo al cerrarse streamlink
            self.ads_since = None
            sl_log.close()
            ff_log.close()
        return n

    def _kill(self) -> None:
        # Se cogen y se vacían de una sola vez. Esto lo llaman dos hilos (el que lee el vídeo y
        # el que decide reconectar): si cada uno vaciara la lista al acabar, el segundo borraría
        # los procesos de la conexión siguiente y ya nadie podría cerrarlos.
        with self._procs_lock:
            procs, self._procs = self._procs, []
        for p in procs:
            if p.poll() is None:
                try:
                    p.kill()
                except OSError:
                    pass
        for p in procs:
            try:
                p.wait(timeout=5)
            except Exception:
                pass
