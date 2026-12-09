"""Hilos de OCR (en la GPU) que van revisando el frame más reciente de cada canal.
Cada hilo usa el motor de OCR del proceso; un canal nunca lo procesan dos hilos a la vez.
Los canales con un código a medio confirmar tienen prioridad.

Los canales se pueden añadir, quitar y cambiar de zona con el programa en marcha."""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Callable

import cv2
import numpy as np

from . import diag
from .codes import format_code, is_xbox
from .config import ScreenCfg
from .ocr import Read
from .stream import ChannelStream
from .util import instance_info, iso, ms_between
from .voting import Voter

log = logging.getLogger("scanner")
NEAR_MISS_COOLDOWN_S = 600   # la misma lectura sin confirmar se apunta como mucho cada 10 min
DOUBTFUL_COOLDOWN_S = 300    # y la misma lectura dudosa, cada 5 min
PHOTOS_PER_DAY = 300         # fotos del diagnóstico por proceso y día, como mucho


def crop_around(frame: np.ndarray, box, max_w: int = 900) -> np.ndarray | None:
    """Recorte de la foto alrededor de una caja de texto, con margen (para ver qué leyó el OCR)."""
    if frame is None or not box:
        return None
    H, W = frame.shape[:2]
    x, y, w, h = (int(v) for v in box)
    mx, my = max(30, w // 2), max(30, h * 2)
    crop = frame[max(0, y - my) : min(H, y + h + my), max(0, x - mx) : min(W, x + w + mx)]
    if not crop.size:
        return None
    if crop.shape[1] > max_w:
        crop = cv2.resize(crop, (max_w, round(crop.shape[0] * max_w / crop.shape[1])), interpolation=cv2.INTER_AREA)
    return crop.copy()


def zone_rect(zone, width: int, height: int) -> tuple[int, int, int, int] | None:
    """Pasa una zona [izquierda, arriba, derecha, abajo] (0-1) a píxeles (x0, y0, x1, y1).
    None si no hay zona. Nunca sale de la imagen ni queda más pequeña de 32 px."""
    if not zone:
        return None
    x0, y0 = int(zone[0] * width), int(zone[1] * height)
    x1, y1 = int(round(zone[2] * width)), int(round(zone[3] * height))
    x0, y0 = max(0, min(x0, width - 32)), max(0, min(y0, height - 32))
    return x0, y0, min(width, max(x1, x0 + 32)), min(height, max(y1, y0 + 32))


class ScreenScanner:
    def __init__(
        self,
        streams: dict[str, ChannelStream],
        ocr_factory: Callable[[], object],
        workers: int,
        cfg: ScreenCfg,
        sink,
        ocr_info: dict | None = None,
        diag_dir: Path | None = None,
    ):
        self.streams: dict[str, ChannelStream] = {}
        self.cfg = cfg
        self.sink = sink
        self.ocr_info = ocr_info or {}
        self.diag_dir = Path(diag_dir) if diag_dir else None
        self._qr_seen: dict[tuple[str, str], float] = {}
        self._noted: dict[tuple[str, str, str], list] = {}  # (tipo, canal, código) -> [hora, veces sin apuntar]
        self._photos = (None, 0)
        self._diag_lock = threading.Lock()
        self.chans: list[str] = []
        self.voters: dict[str, Voter] = {}
        self.processed: dict[str, int] = {}
        self.skipped: dict[str, int] = {}
        self.ocr_ms: deque[float] = deque(maxlen=500)
        self.age_ms: deque[float] = deque(maxlen=500)  # desde que llega el frame hasta analizado
        self._lock = threading.Lock()
        self._busy: set[str] = set()
        self._pending: dict[str, bool] = {}
        self._zones: dict[str, tuple[float, float, float, float]] = {}
        self._xbox: set[str] = set()  # canales en los que también se buscan códigos de Xbox
        self._min_reads: dict[str, int] = {}  # lecturas que necesita cada canal, si no son las de [screen]
        self._rr = 0
        self._last_seq: dict[str, int] = {}
        self._thumbs: dict[str, np.ndarray] = {}
        self._last_reads: dict[str, list[Read]] = {}
        self._last_frame: dict[str, tuple[np.ndarray, int, float]] = {}
        self._last_ocr_t: dict[str, float] = {}
        self._stop_ev = threading.Event()
        for ch, st in streams.items():
            self.add(ch, st)
        self.ocrs = [ocr_factory() for _ in range(max(1, workers))]
        self.provider = getattr(self.ocrs[0], "provider", "?")
        self._threads = [
            threading.Thread(target=self._worker, args=(ocr,), name=f"ocr-{i + 1}", daemon=True)
            for i, ocr in enumerate(self.ocrs)
        ]

    def start(self) -> None:
        for t in self._threads:
            t.start()

    def stop(self) -> None:
        self._stop_ev.set()

    # ---------------------------------------------- canales (con el programa en marcha)
    def add(self, ch: str, stream: ChannelStream) -> None:
        """Empieza a mirar un canal (o cambia su vídeo por otro: otra calidad, otras fotos/s)."""
        with self._lock:
            self.streams[ch] = stream
            if ch not in self.chans:
                self.chans.append(ch)
            self.voters.setdefault(ch, Voter(self._min_reads.get(ch, self.cfg.min_reads), self.cfg.vote_window_s))
            self.processed.setdefault(ch, 0)
            self.skipped.setdefault(ch, 0)
            self._pending.setdefault(ch, False)
            self._last_seq.pop(ch, None)  # el vídeo nuevo empieza a contar fotos desde cero

    def remove(self, ch: str) -> None:
        """Deja de mirar un canal. Su votación y sus cuentas se guardan por si vuelve."""
        with self._lock:
            self.streams.pop(ch, None)
            if ch in self.chans:
                self.chans.remove(ch)

    def set_zone(self, ch: str, zone) -> None:
        """Zona de la pantalla que se analiza en ese canal ([] o None = toda)."""
        zone = tuple(zone) if zone else None
        with self._lock:
            if self._zones.get(ch) == zone:
                return
            if zone:
                self._zones[ch] = zone
            else:
                self._zones.pop(ch, None)
            self._thumbs.pop(ch, None)      # la imagen de referencia era de otra zona
            self._last_reads.pop(ch, None)

    def set_min_reads(self, ch: str, n: int) -> None:
        """Lecturas iguales que hacen falta en ese canal para dar un código por bueno."""
        n = max(1, int(n))
        with self._lock:
            self._min_reads[ch] = n
            if ch in self.voters:
                self.voters[ch].min_reads = n

    def set_xbox(self, ch: str, on: bool) -> None:
        """Si en ese canal también cuentan los códigos de Xbox (5 bloques de 5)."""
        with self._lock:
            (self._xbox.add if on else self._xbox.discard)(ch)

    # --------------------------------------------------------------- trabajo
    def _pick(self) -> tuple[str, np.ndarray, int, float] | None:
        """Elige el siguiente canal con frame nuevo: primero los que tienen un código a
        medio confirmar, después por turnos."""
        with self._lock:
            n = len(self.chans)
            if not n:
                return None
            order = sorted(range(n), key=lambda i: (not self._pending[self.chans[i]], (i - self._rr) % n))
            self._rr = (self._rr + 1) % n
            for i in order:
                ch = self.chans[i]
                if ch in self._busy:
                    continue
                frame, seq, t_frame = self.streams[ch].latest()
                if frame is None or seq == self._last_seq.get(ch):
                    continue
                self._last_seq[ch] = seq
                self._busy.add(ch)
                return ch, frame, seq, t_frame
        return None

    def _worker(self, ocr) -> None:
        while not self._stop_ev.is_set():
            job = self._pick()
            if job is None:
                self._stop_ev.wait(0.005)
                continue
            ch, frame, seq, t_frame = job
            try:
                self._process(ocr, ch, frame, seq, t_frame)
            except Exception:
                log.exception("[%s] error procesando un frame", ch)
            finally:
                voter = self.voters[ch]
                pending = voter.has_pending(time.time())
                dropped = voter.take_dropped()
                with self._lock:
                    self._pending[ch] = pending
                    self._busy.discard(ch)
                for cluster in dropped:
                    try:
                        self._near_miss(ch, cluster)
                    except Exception:
                        log.exception("[%s] no se pudo apuntar una lectura sin confirmar", ch)

    # ------------------------------------------------------------ diagnóstico
    def _should_note(self, kind: str, ch: str, code: str, cooldown: float, now: float) -> int | None:
        """None si ya se apuntó hace poco; si no, cuántas veces se calló desde la última."""
        with self._diag_lock:
            seen = self._noted.get((kind, ch, code))
            if seen and now - seen[0] < cooldown:
                seen[1] += 1
                return None
            self._noted[(kind, ch, code)] = [now, 0]
            if len(self._noted) > 3000:
                self._noted = {k: v for k, v in self._noted.items() if now - v[0] < cooldown}
            return seen[1] if seen else 0

    def _save_photo(self, sub: str, ch: str, code: str, img, now: float) -> str | None:
        """Guarda una foto del diagnóstico y devuelve su ruta dentro de data/diagnostico/."""
        if self.diag_dir is None or img is None:
            return None
        day = datetime.fromtimestamp(now)
        with self._diag_lock:
            date, n = self._photos
            n = n if date == day.date() else 0
            if n >= PHOTOS_PER_DAY:
                return None
            self._photos = (day.date(), n + 1)
        rel = f"{sub}/{day:%Y-%m-%d}/{day:%H%M%S}_{ch}_{code}.jpg"
        path = self.diag_dir / rel
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 90])
            if not ok:
                return None
            path.write_bytes(buf.tobytes())
        except OSError:
            return None
        return rel

    def _near_miss(self, ch: str, cluster) -> None:
        """El OCR vio algo con forma de código durante un rato pero nunca lo dio por bueno."""
        cons, clear = cluster.consensus()
        code = format_code(cons)
        now = time.time()
        skipped = self._should_note("casi", ch, code, NEAR_MISS_COOLDOWN_S, now)
        if skipped is None:
            return
        n = max(cluster.total_reads, len(cluster.reads))
        why = (f"solo se leyó {n} vez y hacen falta {self.cfg.min_reads}" if n < self.cfg.min_reads else
               "las lecturas no coincidían entre sí" if not clear else "no llegó a juntar lecturas iguales suficientes")
        info = cluster.info()
        details = {
            "codigo": code, "lecturas": n, "hacen_falta": self.cfg.min_reads, "mayoria_clara": clear,
            "segundos_en_pantalla": round(cluster.last_t - cluster.first_t, 2), "mejor_confianza": round(cluster.best_score, 3),
            "lecturas_distintas": info["lecturas_distintas"], "ultimas_lecturas": info["lecturas"][-8:],
            "foto": self._save_photo("casi", ch, code, cluster.best_ctx, now),
        }
        if skipped:
            details["veces_sin_apuntar"] = skipped
        diag.event("lectura_sin_confirmar", f"[{ch}] El OCR vio {code} pero no lo confirmó: {why}", level="aviso",
                   component="pantalla", channel=ch, details=details, ts=now)

    def _doubtful(self, ch: str, r: Read, frame: np.ndarray, now: float) -> None:
        """Texto con forma de código que el OCR leyó con poca confianza (no cuenta para la votación)."""
        skipped = self._should_note("dudosa", ch, r.code, DOUBTFUL_COOLDOWN_S, now)
        if skipped is None:
            return
        minimum = self.ocr_info.get("confianza_minima")
        details = {"codigo": r.code, "confianza": round(r.score, 3), "confianza_minima": minimum, "texto_ocr": r.text,
                   "caja": list(r.box) if r.box else None,
                   "foto": self._save_photo("dudosas", ch, r.code, crop_around(frame, r.box), now)}
        if skipped:
            details["veces_sin_apuntar"] = skipped
        diag.event("lectura_dudosa", f"[{ch}] El OCR leyó {r.code} con poca confianza ({r.score:.2f}"
                   + (f" < {minimum:g})" if minimum else ")"), level="info", component="pantalla", channel=ch,
                   details=details, ts=now)

    def _process(self, ocr, ch: str, frame: np.ndarray, seq: int, t_frame: float) -> None:
        t_start = time.time()
        # Si el canal tiene zona, solo se mira ese trozo: a resolución completa (la letra
        # pequeña se lee mejor que en la pantalla entera reducida) y sin el resto de la imagen.
        H, W = frame.shape[:2]
        zone = self._zones.get(ch)
        rect = zone_rect(zone, W, H)
        view = frame if rect is None else np.ascontiguousarray(frame[rect[1]:rect[3], rect[0]:rect[2]])
        # ¿Ha cambiado algo desde la última foto que pasó por el OCR? Se mira por zonas
        # (cuadrícula de 24x12) y cuenta la zona que más ha cambiado: una tarjeta que
        # aparece en un rincón de la cámara apenas mueve la media de toda la imagen.
        thumb = cv2.resize(cv2.cvtColor(view, cv2.COLOR_BGR2GRAY), (192, 108), interpolation=cv2.INTER_AREA)
        ref = self._thumbs.get(ch)
        diff = None
        if ref is not None:
            cells = cv2.resize(cv2.absdiff(thumb, ref), (24, 12), interpolation=cv2.INTER_AREA)
            diff = float(cells.max())
        since_ocr = t_start - self._last_ocr_t.get(ch, 0.0)
        static = (
            diff is not None and self.cfg.change_threshold > 0 and diff < self.cfg.change_threshold
            and since_ocr < self.cfg.max_static_s  # aun sin cambios, se mira cada pocos segundos
        )
        if not static:
            self._thumbs[ch] = thumb
            self._last_ocr_t[ch] = t_start
        ms = 0.0
        if static:
            # Imagen igual que la anterior: no repetimos OCR, pero lo que se leyó
            # sigue en pantalla y cuenta como otra lectura.
            reads = self._last_reads.get(ch, [])
            self.skipped[ch] += 1
            if not reads:
                return
        else:
            reads, ms = ocr.timed_scan(view, H)
            if rect is not None:  # las cajas salen medidas dentro de la zona: se pasan a la pantalla entera
                reads = [r if r.box is None else
                         replace(r, box=(r.box[0] + rect[0], r.box[1] + rect[1], r.box[2], r.box[3])) for r in reads]
            self.ocr_ms.append(ms)
            self.age_ms.append((time.time() - t_frame) * 1000)
            self.processed[ch] += 1
            self._last_reads[ch] = reads
            if reads:
                self._last_frame[ch] = (frame, seq, t_frame)

        now = time.time()
        xbox_here = ch in self._xbox
        for r in reads:
            if not xbox_here and is_xbox(r.code):
                continue  # en este canal solo se buscan códigos de PSN
            if r.kind == "dudosa":
                if not static:
                    self._doubtful(ch, r, frame, now)
                continue
            if r.kind == "qr":
                # Un QR se da por bueno a la primera, pero mientras sigue en pantalla no se vuelve a
                # mandar en cada foto (antes cada foto era una captura nueva y una consulta más)
                last = self._qr_seen.get((ch, r.code))
                self._qr_seen[(ch, r.code)] = now
                if last is not None and now - last < self.cfg.vote_window_s:
                    continue
                confirmed, vote = r.code, {"tipo": "QR (texto exacto, no necesita votación)"}
            else:
                confirmed = self.voters[ch].add(r.code, r.score, now, r.text, ctx=crop_around(frame, r.box))
                vote = self.voters[ch].last_info() if confirmed else None
            if not confirmed:
                continue
            cap_frame, cap_seq, cap_t = self._last_frame.get(ch, (frame, seq, t_frame))
            h, w = cap_frame.shape[:2]
            stream = self.streams.get(ch)
            details = {"instancia": instance_info(), "pantalla": {
                "foto": {
                    "numero_de_foto_del_canal": seq,
                    "foto_de_la_captura": cap_seq,
                    "recibida": iso(t_frame),
                    "empezada_a_analizar": iso(t_start),
                    "analizada": iso(now),
                    "espera_hasta_empezar_ms": ms_between(t_frame, t_start),
                    "ocr_ms": round(ms, 1),
                    "imagen_igual_a_la_anterior": static,
                    "diferencia_con_la_anterior": None if diff is None else round(diff, 2),
                    "tamano": f"{w}x{h}",
                    "zona_analizada": list(zone) if zone else "toda la pantalla",
                },
                "lectura": {
                    "tipo": r.kind,
                    "texto_ocr_completo": r.text,
                    "confianza": round(r.score, 4),
                    "caja_x_y_ancho_alto": list(r.box) if r.box else None,
                },
                "votacion": vote,
                "video_del_canal": stream.info() if stream else None,
                "estadisticas_del_canal": {
                    "fotos_analizadas": self.processed[ch],
                    "fotos_saltadas_por_estar_quietas": self.skipped[ch],
                },
                "ocr": self.ocr_info,
            }}
            first_seen = None
            if vote and vote.get("primera_lectura"):
                first_seen = self.voters[ch].last_confirmed.first_t if self.voters[ch].last_confirmed else None
            self.sink.report(
                code=confirmed,
                channel=ch,
                source="qr" if r.kind == "qr" else "pantalla",
                author=None,
                trusted=True,
                confidence=r.score,
                raw=r.text,
                seen_at=first_seen or cap_t,
                frame=cap_frame,
                box=r.box,
                details=details,
            )
