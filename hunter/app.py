"""Arranque.

Proceso principal: chat de Twitch, guardado y entrega de códigos, y el plan de qué vídeos
se miran en cada momento (prioridades, huecos, fotos por segundo y zona de cada canal).
Procesos de pantalla (uno o varios): vídeo + OCR de un grupo de canales cada uno. Reciben
el plan por una cola y lo aplican sin parar los canales que no cambian.
Se reparten en procesos porque Python solo usa un núcleo por proceso para su propio
código; así se aprovechan los 24 núcleos del i9 y la GPU a la vez."""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import math
import multiprocessing as mp
import os
import queue
import re
import sys
import threading
import time
import traceback
from collections import Counter, deque
from dataclasses import replace

import cv2
import numpy as np

from . import aviso, diag, health, report, stats, zones
from .chat import ChatMessage, TwitchChat
from .codes import CodeExtractor, extract_xbox
from .config import Config, load_config
from .metadata import StreamMetadata
from .sink import CodeSink
from .util import instance_info, instance_lock_name, iso, session_id, single_instance

log = logging.getLogger("app")
VIEW_EVERY_S = 10      # cada cuánto se guarda la foto de cada directo para el panel
SCORES_EVERY_S = 3600  # cada cuánto se recalcula qué canales merecen más fotos por segundo
LIVE_STATES = ("en directo", "reconectando")  # estados del vídeo que significan «está emitiendo»
FPS_PER_PROCESS = 20   # fotos por segundo que analiza con holgura un proceso de pantalla


def plan_screen(cfg: Config, scores: dict[str, float] | None = None) -> tuple[int, int]:
    """(procesos de pantalla, hilos de OCR por proceso)."""
    # Medido el 16-11-2026 en el i9-14900HX + RTX 5070 con directos reales a 1080p: un proceso
    # analiza 16-24 fotos por segundo (la GPU se usa de uno en uno dentro de cada proceso), y con
    # 3 procesos la GPU va al ~55-70 %. Con un solo proceso, 6 canales a 10 fotos/s se quedaban
    # en 23 de las 60 pedidas. Por eso los procesos salen de las fotos que hay que analizar.
    n = cfg.video_slots()
    cpu = os.cpu_count() or 4
    if cfg.ocr.engine == "fast":
        wanted = sum(sorted(cfg.plan_fps(scores).values(), reverse=True)[:n])  # los que se miran a la vez
        need = math.ceil(wanted / FPS_PER_PROCESS)
    else:
        need = math.ceil(n / 10)
    procs = cfg.screen.processes or max(1, min(need, 4, max(1, cpu // 6)))
    procs = max(1, min(procs, max(n, 1)))
    workers = cfg.ocr.workers or (3 if cfg.ocr.engine == "fast" else 6)
    return procs, workers


def plan_channels(cfg: Config, live: dict[str, bool | None], scores: dict[str, float] | None = None) -> dict[str, dict]:
    """Qué se hace ahora mismo con el vídeo de cada canal, por orden de prioridad (el orden
    de la lista): si se baja (`run`), con qué calidad y fotos por segundo, y qué zona se mira.

    `live` dice de cada canal si está en directo (True), offline (False) o no se sabe (None).
    Con un máximo de vídeos, los huecos son para los primeros canales que están en directo
    (o que no se sabe); el resto queda en espera. Un canal offline no ocupa hueco: sigue
    comprobando si vuelve, que no gasta nada."""
    fps = cfg.plan_fps(scores)
    slots, used, plan = cfg.video_slots(), 0, {}
    for ch in cfg.screen_channels():
        run = True
        if live.get(ch) is not False:
            run = used < slots
            used += run
        sc = cfg.screen_for(ch, fps[ch])
        plan[ch] = {"run": run, "quality": sc.quality, "fps": sc.fps_per_channel, "zone": list(cfg.channel(ch).zone),
                    "xbox": cfg.wants_xbox(ch), "min_reads": cfg.channel(ch).min_reads or cfg.screen.min_reads}
    return plan


class ModLog:
    """Todo lo que escriben en el chat los que pueden dar códigos (los roles de [chat] trusted: streamer,
    moderadores, VIP, personal de Twitch; y las cuentas de confianza), y todos los anuncios destacados.
    Un archivo por día en data/chat_mods/: AAAA-MM-DD.txt para leerlo y AAAA-MM-DD.jsonl con todos los
    datos. Así se ve cómo dan los códigos aunque lo hagan de una forma que el programa no reconozca."""

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def wants(self, msg: ChatMessage) -> bool:
        if msg.kind == "anuncio":
            return True
        roles = set(self.cfg.chat.trusted) - {"everyone"}
        return bool(msg.roles & roles) or (msg.login or msg.user or "").lower() in self.cfg.chat.trusted_users

    def write(self, msg: ChatMessage, new_codes: int = 0) -> None:
        from datetime import datetime

        try:
            folder = self.cfg.path(self.cfg.storage.mod_log_dir)
            folder.mkdir(parents=True, exist_ok=True)
            t = datetime.fromtimestamp(msg.received_at)
            roles = ",".join(sorted(msg.roles - {"everyone"})) or "cuenta de confianza"
            kind = "  ANUNCIO" if msg.kind == "anuncio" else "" if msg.kind == "mensaje" else f"  [{msg.kind}]"
            line = (f"{t:%H:%M:%S}.{t.microsecond // 1000:03d}  [{msg.channel}]  {msg.user} ({roles}){kind}: "
                    f"{msg.text}" + (f"   <- {new_codes} código(s) nuevo(s)" if new_codes else ""))
            with open(folder / f"{t:%Y-%m-%d}.txt", "a", encoding="utf-8") as f:
                f.write(line + "\n")
            with open(folder / f"{t:%Y-%m-%d}.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps({**msg.as_dict(), "codigos_nuevos": new_codes}, ensure_ascii=False) + "\n")
        except OSError as e:  # el registro nunca puede parar el chat
            log.warning("No se pudo apuntar un mensaje de %s en el registro de moderadores: %s", msg.user, e)


# Lo que dice el bot o un moderador cuando sale el ganador de un sorteo (Fossabot: «@nombre won the giveaway!»)
WIN_WORDS = ("won the giveaway", "won the raffle", "winner", "ha ganado", "has ganado", "ganador", "ganó", "gano el sorteo")
STAFF_ROLES = {"broadcaster", "moderator", "lead_moderator", "staff", "admin", "global_mod"}


def mention_of_me(cfg: Config, msg: ChatMessage) -> str | None:
    """"ganador" si el streamer, un moderador o su bot dice que una de tus cuentas ([chat] my_accounts) ha
    ganado; "mencion" si solo te nombra («@tú abre susurros»); None si no. Lo que digan los espectadores
    no cuenta: cualquiera puede escribir «@tú has ganado» para engañar."""
    if not cfg.chat.my_accounts or not (msg.roles & STAFF_ROLES or msg.kind == "anuncio"):
        return None
    low = msg.text.lower()
    for acc in cfg.chat.my_accounts:
        if re.search(rf"(?<![a-z0-9_]){re.escape(acc)}(?![a-z0-9_])", low):
            return "ganador" if any(w in low for w in WIN_WORDS) else "mencion"
    return None


def alert_me(kind: str, msg: ChatMessage) -> None:
    if kind == "ganador":
        title = f"¡HAS GANADO en {msg.channel}!"
        text = (f"{msg.user} dice: «{msg.text}»\n\nMira YA tus susurros de Twitch: un moderador te manda el código "
                f"(si tardas o los tienes cerrados, se lo dan a otro).")
    else:
        title = f"Te nombran en el chat de {msg.channel}"
        text = f"{msg.user} ({', '.join(sorted(msg.roles & STAFF_ROLES)) or msg.kind}) dice:\n\n«{msg.text}»"
    bar = "!" * 70
    log.warning("\n%s\n  %s\n  %s\n%s", bar, title, text.replace("\n", " "), bar, extra={"diag": False})
    diag.event("te_nombran", f"[{msg.channel}] {title}: {msg.text[:200]}", level="aviso", component="chat",
               channel=msg.channel, details={"tipo": kind, "quien": msg.user, "texto": msg.text})
    aviso.notify(kind, title, text)


class ChatArchive:
    """Todo el chat de todos los canales, de cualquiera: data/chat/AAAA-MM-DD/canal.jsonl, una línea por
    mensaje (hora de Twitch y de llegada, quién, insignias, tipo y texto), para analizarlo después.
    Escribe con búfer y vuelca a disco cada ~2 s: con ~2.000 mensajes por minuto, abrir el archivo en
    cada uno frenaría la lectura del chat. Ocupa ~350 bytes por mensaje (unos 35 MB por hora con 4 canales)."""
    FLUSH_S = 2.0

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.files: dict[str, object] = {}
        self.day = ""
        self.last_flush = time.time()
        self.failed = False

    def write(self, msg: ChatMessage, new_codes: int = 0) -> None:
        from datetime import datetime

        try:
            t = datetime.fromtimestamp(msg.received_at)
            day = f"{t:%Y-%m-%d}"
            if day != self.day:  # día nuevo: archivos nuevos
                self.close()
                self.day = day
            f = self.files.get(msg.channel)
            if f is None:
                folder = self.cfg.path(self.cfg.storage.chat_log_dir) / day
                folder.mkdir(parents=True, exist_ok=True)
                f = self.files[msg.channel] = open(folder / f"{msg.channel.lstrip('@')}.jsonl", "a",
                                                   encoding="utf-8", buffering=1 << 16)
            row = {"recibido": iso(msg.received_at), "enviado": iso(msg.sent_at) if msg.sent_at else None,
                   "login": msg.login, "usuario": msg.user, "insignias": msg.badges, "tipo": msg.kind,
                   "texto": msg.text, "id": msg.msg_id, "user_id": msg.user_id}
            if msg.first_msg:
                row["primer_mensaje"] = True
            if new_codes:
                row["codigos_nuevos"] = new_codes
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            if msg.received_at - self.last_flush >= self.FLUSH_S:
                self.flush()
        except OSError as e:  # el registro nunca puede parar el chat
            if not self.failed:
                self.failed = True
                log.warning("No se pudo guardar el chat en %s: %s", self.cfg.storage.chat_log_dir, e)

    def flush(self) -> None:
        self.last_flush = time.time()
        for f in self.files.values():
            try:
                f.flush()
            except OSError:
                pass

    def close(self) -> None:
        for f in self.files.values():
            try:
                f.close()
            except OSError:
                pass
        self.files = {}


def handle_chat_message(cfg: Config, extractor: CodeExtractor, sink, msg: ChatMessage, context=None) -> int:
    """Lo que se hace con cada mensaje del chat: buscar códigos y pasarlos a guardar y entregar.
    Solo se entregan los de los roles fiables ([chat] trusted); los demás se guardan como «no
    fiables» si [chat] save_untrusted lo dice. `context` es la lista de mensajes anteriores de ese
    canal (para la ficha). Devuelve cuántos códigos nuevos ha dado el mensaje.
    Está aparte para que el ensayo (selftest.py) pase por exactamente el mismo sitio."""
    trusted_roles = set(cfg.chat.trusted)
    # Una cuenta de confianza (por su nombre exacto: no se puede imitar) vale en cualquier canal
    trusted_account = (msg.login or msg.user or "").lower() in cfg.chat.trusted_users
    new = 0
    cands = extractor.extract(msg.text, require_dashes=cfg.chat.require_dashes)
    if cfg.wants_xbox(msg.channel):  # en los canales de [xbox] también cuentan los códigos de Xbox
        cands += extract_xbox(msg.text, require_dashes=cfg.chat.require_dashes)
    for cand in cands:
        trusted = "everyone" in trusted_roles or bool(msg.roles & trusted_roles) or trusted_account
        if not trusted and not cfg.chat.save_untrusted:
            continue
        roles = ",".join(sorted(msg.roles - {"everyone"}) + (["cuenta de confianza"] if trusted_account else [])
                         + ([msg.kind] if msg.kind != "mensaje" else [])) or "viewer"
        chat_info = msg.as_dict()
        chat_info.update({
            "_enviado_ts": msg.sent_at, "_recibido_ts": msg.received_at,
            "codigo_tal_cual_se_escribio": cand.raw, "formato": cand.sep,
        })
        new += bool(sink.report(
            code=cand.code, channel=msg.channel, source="chat",
            author=f"{msg.user} [{roles}]", trusted=trusted, confidence=1.0,
            raw=msg.text, seen_at=msg.received_at,
            details={"chat": chat_info, "instancia": instance_info()},
        ))
    if context is not None:
        # Contexto: los mensajes ANTERIORES al del código (se añade después)
        context.append({
            "hora": iso(msg.received_at), "usuario": msg.user,
            "roles": sorted(msg.roles - {"everyone"}), "texto": msg.text,
        })
    return new


def _status_interval(start: float, first: bool) -> float:
    # Primer estado a los 20 s, luego cada minuto los 5 primeros minutos y después cada 5 min.
    if first:
        return 20
    return 60 if time.time() - start < 300 else 300


# --------------------------------------------------------------------------- #
# Procesos de pantalla
# --------------------------------------------------------------------------- #
class QueueSink:
    """Manda los códigos confirmados al proceso principal (que es quien guarda y entrega).

    El código va primero, solo; la foto (que hay que pasar a JPEG, mandar y volver a abrir)
    va en un segundo mensaje. Así la entrega no espera a la imagen."""

    def __init__(self, q):
        self.q = q
        self._ids = itertools.count(1)

    def report(self, *, frame=None, **kw):
        if frame is None:
            self.q.put(kw)
            return True
        ref = f"{os.getpid()}-{next(self._ids)}"
        self.q.put({**kw, "_foto": ref})
        ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 90])
        self.q.put({"_tipo": "foto", "_foto": ref, "codigo": kw.get("code"), "jpg": buf.tobytes() if ok else None})
        return True

    def status(self, d: dict) -> None:
        """Estado de los canales de este proceso, para el panel."""
        self.q.put({"_tipo": "estado", **d})


def screen_process(cfg: Config, workers: int, idx: int, out_q, ctl_q, stop_ev) -> None:
    from .logs import setup_logging

    setup_logging(cfg.path("logs"), f"pantalla-{idx}.log")
    diag.init_remote(out_q, f"pantalla-{idx}", session=os.environ.get("CODE_HUNTER_SESSION"))
    diag.install(cfg.path("logs"), f"pantalla-{idx}")
    plog = logging.getLogger(f"pantalla{idx}")
    streams: dict = {}
    scanner = None
    try:
        from .ocr import make_ocr_factory
        from .scanner import ScreenScanner
        from .stream import ChannelStream, resolve_ffmpeg

        extractor = CodeExtractor(cfg.codes.alphabet, cfg.codes.require_letters_and_digits)
        ffmpeg = resolve_ffmpeg(cfg.screen.ffmpeg)
        factory = make_ocr_factory(cfg.ocr, extractor, cfg.screen.qr, cfg.screen.require_dashes)
        sink = QueueSink(out_q)
        scanner = ScreenScanner({}, factory, workers, cfg.screen, sink, diag_dir=diag.files_dir(cfg))
        engine = scanner.ocrs[0]
        scanner.ocr_info = {
            "motor": cfg.ocr.engine,
            "modelo": f"PP-OCRv6 {cfg.ocr.model}",
            "busqueda_de_texto_en": getattr(engine, "provider", None),
            "lectura_en": getattr(engine, "rec_provider", None),
            "lado_de_deteccion": cfg.ocr.det_side,
            "confianza_minima": cfg.ocr.min_text_score,
            "proceso_de_pantalla": idx,
            "hilos_de_ocr_en_este_proceso": workers,
        }
        scanner.start()
        plog.info("Proceso de pantalla %d listo con %d hilos de OCR", idx, workers)
        on_cpu = cfg.ocr.device != "cpu" and scanner.ocr_info["busqueda_de_texto_en"] == "CPUExecutionProvider"
        diag.event("pantalla_lista", f"Proceso de pantalla {idx} listo: OCR en {scanner.ocr_info['busqueda_de_texto_en']}",
                   level="error" if on_cpu else "info", component="pantalla", details=scanner.ocr_info)

        def reconcile(want: dict[str, dict]) -> None:
            """Deja los vídeos como dice el plan, tocando solo los canales que cambian."""
            for ch in list(streams):
                d, st = want.get(ch), streams[ch]
                if d and d["run"] and (st.cfg.quality, st.cfg.fps_per_channel) == (d["quality"], d["fps"]):
                    continue
                scanner.remove(ch)
                streams.pop(ch).stop()
                plog.info("[%s] %s", ch, "se deja de mirar" if not d else
                          "en espera: hay canales con más prioridad en directo" if not d["run"] else
                          "se reconecta con otros ajustes")
            for ch, d in want.items():
                scanner.set_zone(ch, d["zone"])
                scanner.set_xbox(ch, d.get("xbox", False))
                scanner.set_min_reads(ch, d.get("min_reads") or cfg.screen.min_reads)
                if d["run"] and ch not in streams:
                    sc = replace(cfg.screen, quality=d["quality"], fps_per_channel=d["fps"])
                    streams[ch] = ChannelStream(ch, sc, ffmpeg, cfg.path("logs"))
                    scanner.add(ch, streams[ch])
                    streams[ch].start()
                    plog.info("[%s] se mira su vídeo: %s, %g fotos/s, %s", ch, sc.quality.split(",")[0],
                              sc.fps_per_channel, "zona " + str(d["zone"]) if d["zone"] else "toda la pantalla")

        start = last_log = last_tick = time.time()
        next_log = start + _status_interval(start, True)
        proc_at_log: dict[str, int] = {}
        proc_at_tick: dict[str, int] = {}
        seen_at_tick: dict[str, int] = {}
        got_at_tick: dict[str, int] = {}
        view_at: dict[str, tuple[float, int]] = {}
        parent = mp.parent_process()
        while not stop_ev.is_set():
            if parent is not None and not parent.is_alive():
                # Si al programa principal lo matan de golpe no llega a avisar: sin esto, este
                # proceso se quedaría para siempre bajando vídeo que ya no mira nadie.
                plog.warning("El programa principal ha desaparecido: se cierran los vídeos de este proceso")
                break
            try:
                msg = ctl_q.get(timeout=1.0)
            except queue.Empty:
                msg = None
            if msg is not None:
                reconcile(msg["canales"])
            now = time.time()
            # Un canal que lleva un rato atrasado se reconecta para volver a entrar por el directo
            for ch, st in streams.items():
                late = st.maybe_resync(now)
                if late:
                    plog.warning("[%s] el vídeo iba %.1f s tarde: se reconecta para volver al directo%s", ch, late,
                                 f" (ya van {st.resyncs}: si sigue pasando, la red o el PC no dan para tantos "
                                 "canales a esta calidad)" if st.resyncs >= 3 else "")
            # Foto de cada directo para el panel (y para dibujar su zona), cada pocos segundos
            for ch, st in streams.items():
                frame, seq, _ = st.latest()
                t_view, seq_view = view_at.get(ch, (0.0, -1))
                if frame is not None and seq != seq_view and now - t_view >= VIEW_EVERY_S:
                    zones.save_view(cfg, ch, frame)
                    view_at[ch] = (now, seq)
            if now - last_tick < 5:
                continue
            ms = sorted(scanner.ocr_ms)
            age = sorted(scanner.age_ms)
            # Cada 5 s: estado para el panel
            dt = max(now - last_tick, 1e-6)
            last_tick = now
            canales = {}
            for ch, st in streams.items():
                done = scanner.processed[ch]
                seen = done + scanner.skipped[ch]  # fotos que se miraron (con OCR o iguales a la anterior)
                canales[ch] = {
                    "estado": st.state,
                    "fotos_s": round((done - proc_at_tick.get(ch, done)) / dt, 1),
                    "fotos_vistas_s": round((seen - seen_at_tick.get(ch, seen)) / dt, 1),
                    "fotos_recibidas_s": round((st.frames_in - got_at_tick.get(ch, st.frames_in)) / dt, 1),
                    "hueco_max_s": st.take_max_gap(),
                    "a_golpes": st.bursty,
                    "recibiendo_video_desde": iso(st.live_since),
                    "reconexiones": st.reconnects,
                    "fotos_analizadas": done,
                    "proceso": idx,
                    "fotos_s_pedidas": st.cfg.fps_per_channel,
                    "calidad": st.cfg.quality,
                    "retraso_s": st.behind(),
                    "en_anuncios": bool(st.ads_since),
                    "anuncios_s": st.ad_seconds,
                    "reconexiones_por_retraso": st.resyncs,
                }
                proc_at_tick[ch] = done
                seen_at_tick[ch] = seen
                got_at_tick[ch] = st.frames_in
            sink.status({
                "proceso": idx, "pid": os.getpid(), "hora": iso(now), "ts": now, "canales": canales,
                "ocr_ms": round(ms[len(ms) // 2]) if ms else None,
                "espera_ms": round(age[len(age) // 2]) if age else None,
                "ocr_en": scanner.ocr_info.get("busqueda_de_texto_en"),
            })
            # De vez en cuando: estado en el log
            if now < next_log:
                continue
            next_log = now + _status_interval(start, False)
            dt = max(now - last_log, 1e-6)
            last_log = now
            lines = ["Estado:"]
            if ms:
                lines.append(
                    f"  OCR: {ms[len(ms) // 2]:.0f} ms por frame; un frame tarda {age[len(age) // 2]:.0f} ms "
                    f"(p95 {age[int(len(age) * 0.95) - 1]:.0f} ms) desde que llega hasta que está analizado"
                )
            for ch, st in streams.items():
                proc = scanner.processed[ch] - proc_at_log.get(ch, 0)
                proc_at_log[ch] = scanner.processed[ch]
                late = st.behind()
                lines.append(f"  [{ch}] {st.state}, {proc / dt:.1f} frames/s analizados"
                             + (f", vídeo con {late:.1f} s de retraso" if late else "")
                             + (", en anuncios" if st.ads_since else "")
                             + (f", {st.resyncs} reconexiones por retraso" if st.resyncs else ""))
            plog.info("\n".join(lines))
    except KeyboardInterrupt:
        pass
    except Exception:
        plog.exception("El proceso de pantalla %d ha fallado", idx)
    finally:
        if scanner is not None:
            scanner.stop()
        for st in streams.values():
            st.stop()


# --------------------------------------------------------------------------- #
# Proceso principal
# --------------------------------------------------------------------------- #
def _write_state(path, state: dict) -> None:
    """Escribe data/estado.json de forma atómica (el panel nunca lee un archivo a medias)."""
    import json

    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _pid_alive(pid: int) -> bool:
    """¿Sigue vivo ese proceso? (sin os.kill, que en Windows lo mataría)."""
    try:
        import ctypes

        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return code.value == 259  # STILL_ACTIVE
    except Exception:
        return True


async def _watch_control(stop: asyncio.Event, reload: asyncio.Event, stop_file: str | None,
                         reload_file: str | None, parent_pid: int | None, why: dict | None = None) -> None:
    """Órdenes del panel. Van por archivo y no por la entrada estándar: en Windows, un hilo
    bloqueado leyendo stdin congela el arranque de los procesos hijos que la heredan."""
    from pathlib import Path

    why = why if why is not None else {}
    flag = Path(stop_file) if stop_file else None
    again = Path(reload_file) if reload_file else None
    while not stop.is_set():
        if flag is not None and flag.exists():
            log.info("Orden de parada recibida del panel")
            try:
                flag.unlink()
            except OSError:
                pass
            why.setdefault("motivo", "apagado desde el panel")
            stop.set()
            break
        if again is not None and again.exists():
            try:
                again.unlink()
            except OSError:
                pass
            reload.set()
        if parent_pid and not _pid_alive(parent_pid):
            log.warning("El panel se ha cerrado; parando")
            why.setdefault("motivo", "se cerró la ventana del panel")
            stop.set()
            break
        try:
            await asyncio.wait_for(stop.wait(), timeout=0.5)
        except asyncio.TimeoutError:
            pass


def _restart_needed(old: Config, new: Config) -> list[str]:
    """Secciones del config que han cambiado y no se pueden aplicar con el programa en marcha."""
    static = lambda s: replace(s, quality="", fps_per_channel=0, max_videos=0, auto_boost=True)  # noqa: E731
    changed = []
    if old.ocr != new.ocr:
        changed.append("[ocr]")
    if old.codes != new.codes:
        changed.append("[codes]")
    if static(old.screen) != static(new.screen):
        changed.append("[screen]")
    if old.chat.enabled != new.chat.enabled:
        changed.append("[chat] enabled")
    return changed


def _previous_session(state_path, log_dir) -> None:
    """Si la última vez el programa no llegó a pararse (apagón, reinicio de Windows, cierre a la
    fuerza, fallo grave de Python...), se apunta con todo lo que se sepa."""
    try:
        prev = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not prev.get("en_marcha"):
        return
    last, boot = prev.get("actualizado_ts"), diag.boot_time()
    crash = diag.crash_report(log_dir, "hunter")
    clues = []
    if boot and last and boot > last:
        clues.append(f"Windows se reinició o se encendió a las {iso(boot)[11:19]} del {iso(boot)[:10]}")
    if crash:
        clues.append("Python dejó escrito un fallo grave (ver detalles)")
    if not clues:
        clues.append("sin pistas: suele ser cerrar la ventana a la fuerza, matar el proceso o que se colgara el PC")
    diag.event("sesion_cortada", f"La sesión anterior se cortó sin pararse (último signo de vida: "
               f"{(prev.get('actualizado') or '?')[:19].replace('T', ' ')}). " + "; ".join(clues),
               level="grave", component="programa",
               details={"sesion": prev.get("sesion"), "ultimo_signo_de_vida": prev.get("actualizado"),
                        "ultimo_signo_de_vida_ts": last, "windows_arranco": iso(boot), "fallo_de_python": crash,
                        "codigos_esa_sesion": prev.get("codigos_esta_sesion"),
                        "problemas_al_final": prev.get("problemas")})


async def run_async(cfg: Config, duration_s: float | None = None, stop_file: str | None = None,
                    parent_pid: int | None = None, reload_file: str | None = None) -> None:
    if not cfg.channels:
        raise SystemExit("No hay canales en el config (channels = [...]).")
    t_start = time.time()
    db_path = cfg.path(cfg.storage.db_path)
    state_path = db_path.parent / "estado.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    log_dir = cfg.path("logs")
    sid = session_id(fresh=True)  # antes de lanzar los procesos de pantalla, que la heredan
    journal = diag.init_local(diag.db_path(cfg), "hunter", session=sid)
    # Un solo programa vigilando por carpeta de datos: con dos, cada código se entregaría dos veces
    instance = single_instance(instance_lock_name(db_path.parent))
    if instance is None:
        diag.event("segunda_instancia", "Se intentó arrancar otro Code Hunter con el mismo config mientras uno ya "
                   "estaba vigilando; el segundo no arranca", level="aviso", component="programa")
        print("Ya hay un Code Hunter vigilando con esta carpeta de datos (¿start.bat y el panel a la vez?). "
              "Ciérralo antes de arrancar otro.", file=sys.stderr, flush=True)
        raise SystemExit(diag.EXIT_ALREADY_RUNNING)
    _previous_session(state_path, log_dir)
    diag.install(log_dir, "hunter")
    if journal is not None:
        try:
            journal.prune()
        except Exception:
            pass
    awake = diag.keep_awake()
    why: dict = {}  # por qué se para (lo rellena quien lo pare)
    stop, reload = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda _l, c: log.error("Error en una tarea: %s", c.get("message"),
                                                       exc_info=c.get("exception")))
    if duration_s:
        loop.call_later(duration_s, lambda: (why.setdefault("motivo", f"tiempo cumplido ({duration_s:g} s)"), stop.set()))
    control_task = None
    if stop_file or parent_pid or reload_file:
        control_task = asyncio.create_task(_watch_control(stop, reload, stop_file, reload_file, parent_pid, why))
    screen_status: dict[int, dict] = {}
    extractor = CodeExtractor(cfg.codes.alphabet, cfg.codes.require_letters_and_digits)
    diag.event("sesion_inicio", f"Encendido: {len(cfg.channels)} canales", component="programa", details={
        "pid": os.getpid(), "canales": cfg.channels, "chat_de": cfg.chat_channels(), "video_de": cfg.screen_channels(),
        "max_videos": cfg.screen.max_videos, "calidad": cfg.screen.quality, "ocr": {
            "motor": cfg.ocr.engine, "dispositivo": cfg.ocr.device, "modelo": cfg.ocr.model, "min_lecturas": cfg.screen.min_reads,
            "confianza_minima": cfg.ocr.min_text_score},
        "no_se_suspende": awake, "windows_arranco": iso(diag.boot_time()), "instancia": instance_info()})

    def meta_interval() -> float:
        # Con huecos limitados hay que saber pronto si un canal en espera sigue en directo
        return min(cfg.storage.metadata_interval_s, 60) if cfg.screen.max_videos else cfg.storage.metadata_interval_s

    metadata = StreamMetadata(cfg.channels, interval_s=meta_interval())
    chat_lines: dict[str, deque] = {}

    def lines_of(ch: str) -> deque:
        return chat_lines.setdefault(ch, deque(maxlen=max(1, cfg.storage.chat_context_lines)))

    sink = CodeSink(cfg, metadata=metadata, chat_context=lambda ch: list(chat_lines.get(ch, ())))
    archive = ChatArchive(cfg) if cfg.chat.enabled and cfg.chat.save_all else None
    bye = threading.Lock()
    said_bye: list[bool] = []    # ya está apuntado que esta sesión se ha parado
    closed = threading.Event()   # el apagado ordenado ha terminado

    def farewell(exc: BaseException | None = None) -> None:
        """Deja apuntado que la sesión se ha parado y por qué. Una sola vez: si se cierra la ventana
        lo hace el aviso de Windows nada más llegar, porque puede no dar tiempo a más."""
        with bye:
            if said_bye:
                return
            said_bye.append(True)
            reason = why.get("motivo", "parado")
            failed = reason.startswith("error")
            diag.event("sesion_fin", f"Apagado: {reason}", level="grave" if failed else "info", component="programa",
                       details={"motivo": reason, "duracion_s": round(time.time() - t_start), "codigos": sink.found,
                                "traza": "".join(traceback.format_exception(exc))[-6000:] if failed and exc else None})
            _write_state(state_path, {"en_marcha": False, "parado": iso(time.time()), "actualizado_ts": time.time(),
                                      "sesion": sid, "motivo": reason, "codigos_esta_sesion": sink.found})

    def window_closed(reason: str) -> None:
        """Windows va a matar el programa (se cerró la ventana, la sesión o el PC). Corre en un hilo
        aparte y al volver se acaba todo: primero se apunta, y luego se cierra lo que dé tiempo."""
        why.setdefault("motivo", reason.replace("la ventana", "la ventana del panel") if parent_pid else reason)
        log.info("Windows avisa: %s. Parando", reason)
        farewell()
        try:
            loop.call_soon_threadsafe(stop.set)
        except RuntimeError:
            pass
        closed.wait(4)

    diag.on_console_close(window_closed)
    log.info("Sesión %s en %s (pid %d)", sid, instance_info()["equipo"], os.getpid())
    ctx = mp.get_context("spawn")
    out_q = ctx.Queue()
    mp_stop = ctx.Event()
    procs: list = []
    ctl: list = []                     # una cola de órdenes por proceso de pantalla
    sent: list[dict | None] = []       # el último plan que se le mandó a cada uno
    assign: dict[str, int] = {}        # en qué proceso está cada canal
    plan: dict[str, dict] = {}
    live_seen: dict[str, float] = {}   # cuándo vimos por última vez cada canal en directo
    scores: dict[str, float] = {}
    scores_at = 0.0
    workers = 0
    drain_stop = threading.Event()
    chat = None
    tasks = []
    started_at: dict[int, float] = {}       # cuándo arrancó cada proceso de pantalla
    dead_since: dict[int, float] = {}       # procesos caídos que esperan para volver a arrancar
    closed_with_window: dict[int, float] = {}  # procesos que murieron al cerrarse la ventana (y desde cuándo)
    deaths: dict[int, list[float]] = {}     # caídas de cada proceso (para no relanzar en bucle)

    def start_proc(i: int):
        p = ctx.Process(
            target=screen_process, args=(cfg, workers, i + 1, out_q, ctl[i], mp_stop),
            name=f"pantalla-{i + 1}", daemon=True,
        )
        p.start()
        sent[i] = None  # un proceso recién arrancado no sabe nada: se le manda el plan entero
        started_at[i] = time.time()
        return p

    def drain() -> None:
        photos: dict[str, str] = {}  # foto que se espera -> su código
        while not drain_stop.is_set():
            try:
                msg = out_q.get(timeout=0.5)
            except queue.Empty:
                continue
            except (EOFError, OSError):
                break
            try:
                kind = msg.get("_tipo")
                if kind == "estado":
                    screen_status[msg.get("proceso", 0)] = msg
                    continue
                if kind == "evento":
                    msg.pop("_tipo", None)
                    diag.write_row(msg)
                    continue
                if kind == "foto":  # la foto de un código que ya se entregó
                    code = photos.pop(msg.get("_foto"), None)
                    if code and msg.get("jpg"):
                        sink.attach_frame(code, cv2.imdecode(np.frombuffer(msg["jpg"], np.uint8), cv2.IMREAD_COLOR))
                    continue
                ref = msg.pop("_foto", None)
                jpg = msg.pop("jpg", None)  # formato antiguo: foto en el mismo mensaje
                frame = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR) if jpg else None
                if sink.report(frame=frame, photo_pending=ref is not None, **msg) and ref:
                    photos[ref] = msg["code"]
                    if len(photos) > 200:
                        photos.pop(next(iter(photos)))
            except Exception:
                log.exception("Error guardando un código")

    def stream_info(ch: str) -> dict:
        for st in list(screen_status.values()):  # copia: el hilo drain la cambia a la vez
            if ch in st.get("canales", {}):
                return st["canales"][ch]
        return {}

    def is_live(ch: str) -> bool | None:
        """¿Está en directo? (True, False o None si aún no se sabe.) Manda lo que vemos al
        bajar su vídeo; si está en espera o todavía conectando, lo que diga Twitch."""
        state = stream_info(ch).get("estado") if plan.get(ch, {}).get("run") else None
        if state in LIVE_STATES:
            live_seen[ch] = time.time()
            return True
        if state == "offline":
            live_seen.pop(ch, None)
            return False
        # Twitch tarda hasta un minuto en decir que un canal ha empezado: si lo acabamos de
        # ver en directo, sigue contando (si no, entraría y saldría de la espera sin parar).
        if time.time() - live_seen.get(ch, 0) < 120:
            return True
        return metadata.get(ch).get("en_directo")

    def apply_plan() -> None:
        """Calcula el plan de vídeos y manda a cada proceso de pantalla lo que le haya cambiado."""
        nonlocal plan, scores, scores_at
        if not procs:
            return
        now = time.time()
        if now - scores_at >= SCORES_EVERY_S:
            scores, scores_at = stats.channel_scores(db_path, now), now
        new = plan_channels(cfg, {ch: is_live(ch) for ch in cfg.screen_channels()}, scores)
        for ch, d in new.items():
            old = plan.get(ch)
            if old is None:
                continue
            if old["run"] and not d["run"]:
                log.info("[%s] en espera: los %d huecos de vídeo son para canales con más prioridad", ch, cfg.video_slots())
            elif d["run"] and not old["run"]:
                log.info("[%s] vuelve a tener hueco de vídeo", ch)
            if old["fps"] != d["fps"] and d["run"]:
                log.info("[%s] pasa de %g a %g fotos/s", ch, old["fps"], d["fps"])
        plan = new
        for ch in [c for c in assign if c not in plan]:
            del assign[ch]
        for ch in plan:  # los canales nuevos van al proceso que menos tiene
            if ch not in assign:
                load = Counter(assign.values())
                assign[ch] = min(range(len(procs)), key=lambda i: load[i])
        for i in range(len(procs)):
            part = {ch: d for ch, d in plan.items() if assign[ch] == i}
            if part != sent[i]:
                ctl[i].put({"canales": part})
                sent[i] = part

    def reload_config() -> None:
        """Vuelve a leer config.toml y aplica lo que se puede con el programa en marcha."""
        nonlocal scores_at
        try:
            new = load_config(cfg.source)
        except Exception as e:
            log.error("config.toml tiene un error y no se aplica: %s", e)
            return
        pending = _restart_needed(cfg, new)
        before = list(cfg.channels)
        cfg.__dict__.update(new.__dict__)  # el mismo objeto: lo ven el chat, la entrega y el plan
        sink.reload()
        metadata.set_channels(cfg.channels)
        metadata.interval_s = meta_interval()
        if chat is not None:
            chat.set_channels(cfg.chat_channels())
        scores_at = 0.0  # con los canales nuevos, se recalcula el reparto
        paused = cfg.paused_channels()
        log.info("Configuración aplicada: %d canales (chat de %d, vídeo de %d, %s%s)", len(cfg.channels),
                 len(cfg.chat_channels()), len(cfg.screen_channels()),
                 f"máximo {cfg.screen.max_videos} vídeos a la vez" if cfg.screen.max_videos else "sin límite de vídeos",
                 f"; en pausa: {', '.join(paused)}" if paused else "")
        if pending:
            log.warning("Para aplicar los cambios de %s hay que pulsar Reiniciar", ", ".join(pending))
        # Con más canales puede hacer falta otro proceso de pantalla: se arranca sin parar los demás
        # (antes se metían todos en los que había y no daban abasto hasta reiniciar)
        if procs and cfg.screen.enabled:
            want, _ = plan_screen(cfg, scores)
            for i in range(len(procs), want):
                ctl.append(ctx.Queue())
                sent.append(None)
                procs.append(start_proc(i))
                log.info("Con los canales nuevos hace falta otro proceso de pantalla: arrancado el %d", i + 1)
        diag.event("config_aplicada", f"Configuración aplicada: {len(cfg.channels)} canales", component="programa",
                   details={"anadidos": [c for c in cfg.channels if c not in before],
                            "quitados": [c for c in before if c not in cfg.channels], "en_pausa": paused,
                            "hace_falta_reiniciar_para": pending, "procesos_de_pantalla": len(procs)})
        apply_plan()

    monitor = health.Health()            # problemas activos: cuándo empiezan y cuánto duran
    probe = diag.SystemProbe(db_path.parent)
    last_system: dict = {}               # la última lectura del PC (CPU, RAM, GPU, red, disco...)
    screen_chs, chat_chs = cfg.screen_channels(), cfg.chat_channels()
    try:
        if cfg.screen.enabled:
            scores, scores_at = stats.channel_scores(db_path), time.time()
            nproc, workers = plan_screen(cfg, scores)
            ctl = [ctx.Queue() for _ in range(nproc)]
            sent = [None] * nproc
            log.info("Pantalla: %d proceso(s) x %d hilos de OCR para %d canales%s", nproc, workers, len(screen_chs),
                     f" (máximo {cfg.screen.max_videos} vídeos a la vez)" if cfg.screen.max_videos else "")
            procs = [start_proc(i) for i in range(nproc)]
            threading.Thread(target=drain, name="drain", daemon=True).start()
            apply_plan()
            for ch, d in plan.items():
                log.info("  %s: %g fotos/s, %s%s", ch, d["fps"], "zona " + str(d["zone"]) if d["zone"] else "toda la pantalla",
                         f", suele dar códigos ({scores[ch]:.1f} puntos)" if scores.get(ch) else "")

        if cfg.chat.enabled:
            modlog = ModLog(cfg)

            def on_message(msg: ChatMessage) -> None:
                new = handle_chat_message(cfg, extractor, sink, msg, lines_of(msg.channel))
                if msg.kind == "anuncio":
                    log.info("[%s] Anuncio de %s: %s", msg.channel, msg.user, msg.text[:200])
                if modlog.wants(msg):
                    modlog.write(msg, new)
                if archive is not None:
                    archive.write(msg, new)
                me = mention_of_me(cfg, msg)
                if me:
                    alert_me(me, msg)

            chat = TwitchChat(chat_chs, on_message)
            tasks.append(asyncio.create_task(chat.run(stop)))

        tasks.append(asyncio.create_task(metadata.run(stop)))

        log.info("Vigilando %d canales (chat de %d: %s; vídeo de %d: %s)", len(cfg.channels),
                 len(chat_chs), ", ".join(chat_chs) or "ninguno", len(screen_chs), ", ".join(screen_chs) or "ninguno")

        def check_procs(now: float) -> None:
            """Un proceso de pantalla caído se apunta (con el motivo) y se relanza; si se cae una y
            otra vez, cada vez se espera más antes de relanzarlo, para no entrar en bucle."""
            if "motivo" in why:  # el programa se está parando: que se cierren es lo normal
                return
            for i, p in enumerate(procs):
                if p.is_alive():
                    continue
                if i not in dead_since and (p.exitcode or 0) & 0xFFFFFFFF == diag.STATUS_CONTROL_C_EXIT:
                    # Lo ha cerrado Windows junto con la ventana: a este programa le llega el mismo
                    # aviso enseguida. Solo si no llega (raro) se trata como una caída cualquiera.
                    if now - closed_with_window.setdefault(i, now) < 3:
                        continue
                closed_with_window.pop(i, None)
                if i not in dead_since:
                    dead_since[i] = now
                    deaths.setdefault(i, []).append(now)
                    screen_status.pop(i + 1, None)  # su último estado ya no vale: sus canales no se miran
                    lived = now - started_at.get(i, now)
                    diag.event("proceso_caido", f"El proceso de pantalla {i + 1} se ha cerrado solo tras {lived:.0f} s: "
                               f"{diag.explain_exit(p.exitcode)}", level="grave", component="programa", details={
                                   "proceso": i + 1, "codigo_salida": p.exitcode, "vivio_s": round(lived),
                                   "canales": sorted(c for c, n in assign.items() if n == i),
                                   "fallo_de_python": diag.crash_report(log_dir, f"pantalla-{i + 1}"),
                                   "ultimas_lineas_de_su_log": diag.tail(log_dir / f"pantalla-{i + 1}.log", 15)})
                deaths[i] = [t for t in deaths[i] if now - t < 600]
                wait = 0 if len(deaths[i]) <= 1 else min(60, 5 * 2 ** (len(deaths[i]) - 2))
                if now - dead_since[i] >= wait:
                    log.warning("El proceso de pantalla %d se ha cerrado (%s); relanzando", i + 1,
                                diag.explain_exit(p.exitcode), extra={"diag": False})
                    # Cola de órdenes nueva: si murió mientras esperaba una orden (casi siempre), se quedó
                    # con el candado de lectura de la vieja y el proceso nuevo no recibiría nunca sus canales
                    ctl[i] = ctx.Queue()
                    procs[i] = start_proc(i)
                    del dead_since[i]

        def write_sample(rows: list, extra: dict, pids: dict) -> None:
            """En otro hilo (nvidia-smi tarda un poco): lee el PC y guarda la muestra."""
            nonlocal last_system
            system = {**probe.read(pids), **extra}
            last_system = system
            diag.sample(rows + [("sistema", system)])

        sample_keys = ("estado", "fotos_s", "fotos_vistas_s", "fotos_recibidas_s", "fotos_s_pedidas", "retraso_s",
                       "hueco_max_s", "a_golpes", "en_anuncios", "en_directo_segun_twitch", "mira_video", "mira_chat",
                       "reconexiones", "reconexiones_por_retraso", "proceso", "categoria", "calidad", "prioridad")

        async def supervise() -> None:
            start = time.time()
            first = True
            last_msgs = 0
            last = time.time()
            tick_msgs, tick_t = 0, time.time()
            next_status = time.time() + _status_interval(start, True)
            tick = 0
            last_sample = 0.0
            chat_at_sample: Counter[str] = Counter()
            spent: dict[str, Counter] = {}  # segundos de cada canal en cada situación desde la última muestra
            last_tick = time.time()
            wall, mono = time.time(), time.monotonic()
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), timeout=1)
                except asyncio.TimeoutError:
                    pass
                if stop.is_set():
                    break
                # ¿Ha estado el programa parado sin querer? (PC suspendido, congelado, sin CPU)
                gap_w, gap_m = time.time() - wall, time.monotonic() - mono
                wall, mono = time.time(), time.monotonic()
                if max(gap_w, gap_m) > 20:
                    diag.event("pausa", f"El programa estuvo {max(gap_w, gap_m):.0f} s sin poder funcionar (el PC se "
                               "suspendió, se congeló o no le daba CPU)", level="grave", component="programa",
                               details={"segundos_por_el_reloj": round(gap_w, 1), "segundos_monotonicos": round(gap_m, 1),
                                        "desde": iso(wall - gap_w)})
                elif abs(gap_w - gap_m) > 2:
                    diag.event("reloj", f"La hora del PC ha cambiado {gap_w - gap_m:+.1f} s de golpe", level="aviso",
                               component="programa")
                tick += 1
                if reload.is_set():  # el panel ha cambiado algo: se aplica ya
                    reload.clear()
                    try:
                        reload_config()
                    except Exception:
                        log.exception("No se pudo aplicar la configuración nueva")
                    tick = 5
                if tick < 5:
                    continue
                tick = 0
                try:  # un fallo aquí se apunta y se sigue: antes paraba todo el programa
                    check_procs(time.time())
                    apply_plan()
                except Exception:
                    log.exception("Error revisando los procesos de pantalla")
                # Estado para el panel (data/estado.json), cada 5 s
                now = time.time()
                msgs = chat.messages if chat is not None else 0
                chat_rate = (msgs - tick_msgs) / max(now - tick_t, 1e-6) * 60
                tick_msgs, tick_t = msgs, now
                chat_now, canales = set(cfg.chat_channels()), {}
                for pos, ch in enumerate(cfg.channels):
                    d = plan.get(ch)
                    info: dict = dict(stream_info(ch)) if d and d["run"] else {}
                    if d and not d["run"]:
                        info["estado"] = "en espera"
                    meta = metadata.get(ch)
                    info.update({
                        "titulo": meta.get("titulo"), "categoria": meta.get("categoria"),
                        "en_directo_segun_twitch": meta.get("en_directo"),
                        "mira_chat": ch in chat_now, "mira_video": d is not None, "pausado": cfg.channel(ch).paused,
                        "prioridad": pos + 1, "puntuacion": scores.get(ch, 0.0),
                    })
                    if d:
                        info.update({"fotos_s_pedidas": d["fps"], "zona": d["zone"] or None})
                    canales[ch] = info
                tick_s, last_tick = min(now - last_tick, 15.0), now
                for ch, info in canales.items():
                    spent.setdefault(ch, Counter())[report.category(info)] += tick_s
                statuses = list(screen_status.values())
                chat_state = {"activado": bool(chat_now), "conectado": bool(chat and chat.connected),
                              "mensajes_por_minuto": round(chat_rate)}
                try:
                    found = health.find_problems(
                        channels=canales, chat=chat_state, system=last_system, max_lag_s=cfg.screen.max_lag_s, now=now,
                        procs=[{"numero": i + 1, "vivo": p.is_alive(),
                                "ultimo_estado_ts": max((screen_status.get(i + 1) or {}).get("ts") or 0,
                                                        started_at.get(i, now) + 95),
                                "reinicios_10min": len([t for t in deaths.get(i, []) if now - t < 600])}
                               for i, p in enumerate(procs)],
                        ocr_on_cpu=cfg.ocr.device != "cpu" and any(s.get("ocr_en") == "CPUExecutionProvider" for s in statuses))
                    monitor.update(found, now)
                except Exception:
                    log.exception("Error revisando los problemas")
                pc_now = {k: last_system.get(k) for k in ("cpu_pct", "gpu_pct", "ram_pct", "red_mbps", "red_tipo",
                                                          "disco_libre_gb", "gpu_temp", "con_bateria")}
                running_now = {
                    "en_marcha": True, "sesion": sid, "pid": os.getpid(),
                    "iniciado": iso(t_start), "actualizado": iso(now), "actualizado_ts": now,
                    "codigos_esta_sesion": sink.found,
                    "chat": chat_state,
                    "pantalla": {"activada": bool(plan), "procesos": len(procs),
                                 "procesos_activos": sum(p.is_alive() for p in procs),
                                 "ocr_ms": [s.get("ocr_ms") for s in statuses],
                                 "max_videos": cfg.screen.max_videos,
                                 "videos_ahora": sum(1 for c in plan if stream_info(c).get("estado") == "en directo")},
                    "problemas": monitor.list(now),
                    "pc": pc_now,
                    "canales": canales,
                }
                with bye:
                    if said_bye:  # ya está apuntado el apagado: no volver a poner «en marcha»
                        break
                    _write_state(state_path, running_now)
                # Cada 30 s: muestra para el diagnóstico (cómo iba cada canal y el PC)
                if now - last_sample >= diag.SAMPLE_EVERY_S:
                    last_sample = now
                    per_chat = Counter(chat.per_channel) if chat is not None else Counter()
                    rows = []
                    for ch, info in canales.items():
                        row = {k: info.get(k) for k in sample_keys if info.get(k) is not None}
                        row["segundos"] = {k: round(v, 1) for k, v in spent.get(ch, {}).items()}
                        if ch in chat_now:
                            row["mensajes_chat"] = per_chat[ch] - chat_at_sample[ch]
                        rows.append((ch, row))
                    chat_at_sample = per_chat
                    spent = {}
                    extra = {"chat_conectado": chat_state["conectado"] if chat_now else None,
                             "chat_mensajes_min": chat_state["mensajes_por_minuto"], "codigos_sesion": sink.found,
                             "procesos_vivos": sum(p.is_alive() for p in procs), "procesos": len(procs),
                             "ocr_ms": [s.get("ocr_ms") for s in statuses], "problemas": len(monitor.active),
                             "fallos_del_diagnostico": journal.failures if journal else None}
                    pids = {"principal": os.getpid(), **{f"pantalla-{i + 1}": p.pid for i, p in enumerate(procs)
                                                         if p.is_alive() and p.pid}}
                    loop.run_in_executor(None, write_sample, rows, extra, pids)
                if time.time() >= next_status:
                    first = False
                    next_status = time.time() + _status_interval(start, first)
                    now = time.time()
                    parts = [f"{sink.found} códigos esta sesión"]
                    if chat is not None and chat_now:
                        rate = (chat.messages - last_msgs) / max(now - last, 1e-6) * 60
                        last_msgs = chat.messages
                        parts.append(f"chat {'conectado' if chat.connected else 'DESCONECTADO'} ({rate:.0f} mensajes/min)")
                    if procs:
                        parts.append(f"{sum(p.is_alive() for p in procs)}/{len(procs)} procesos de pantalla activos")
                    last = now
                    log.info("Estado general: %s", ", ".join(parts))

        tasks.append(asyncio.create_task(supervise()))
        if control_task is not None:
            tasks.append(control_task)
        await asyncio.gather(*tasks)
    finally:
        exc = sys.exc_info()[1]
        if "motivo" not in why:
            why["motivo"] = ("interrumpido (Ctrl+C o se cerró su ventana)" if isinstance(exc, (asyncio.CancelledError,
                                                                                             KeyboardInterrupt))
                             else f"error: {exc!r}" if exc else "parado")
        stop.set()
        for t in tasks:
            t.cancel()
        try:
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=5)
        except BaseException:
            pass
        mp_stop.set()
        for p in procs:
            p.join(timeout=20)
            if p.is_alive():
                p.terminate()
        drain_stop.set()
        monitor.close()
        if archive is not None:
            archive.close()
        farewell(exc)
        closed.set()


def run(cfg: Config, duration_s: float | None = None, stop_file: str | None = None,
        parent_pid: int | None = None, reload_file: str | None = None) -> None:
    try:
        asyncio.run(run_async(cfg, duration_s, stop_file, parent_pid, reload_file))
    except KeyboardInterrupt:
        pass
    log.info("Parado.")
