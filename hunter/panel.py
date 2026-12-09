"""Panel de control en el navegador (http://127.0.0.1:8765), solo accesible desde este PC."""
from __future__ import annotations

import json
import logging
import os
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from dataclasses import replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from . import checks, diag, report, stats, zones
from .config import (CHANNEL_RE, ChannelCfg, channel_page, clean_zone, is_youtube, load_config, normalize_channel,
                     platform, save_channels,
                     set_options)
from .sink import trial_alert
from .util import iso

log = logging.getLogger("panel")
ROOT = Path(__file__).resolve().parent.parent
STOP_TIMEOUT_S = 40
RESTART_BACKOFF_S = 10
AUDITED = {"/api/encender": "encender", "/api/apagar": "apagar", "/api/reiniciar": "reiniciar",
           "/api/canal": "cambio de canales", "/api/ajustes": "cambio de ajustes", "/api/limpiar": "limpieza de datos"}
CODE_FILES = ("zoom.jpg", "captura.jpg")  # imágenes de la carpeta de un código
# Lo que se puede activar en el panel para fiarse de un código del chat, y las insignias que cubre
CHAT_ROLE_GROUPS = {"broadcaster": ("broadcaster",), "moderator": ("moderator",), "vip": ("vip",),
                    "staff": ("staff", "admin", "global_mod"), "subscriber": ("subscriber",)}


def status_kind(estado: str | None, trusted=True) -> str:
    """Para el color del estado de un código: sent (avisado) o muted (guardado sin aviso)."""
    if not trusted:
        return "muted"
    return "sent" if (estado or "").lower().startswith("avisado") else "muted"


QUALITIES = {
    "": "",
    "1080p": "1080p60,1080p,best",
    "720p": "720p60,720p,best",
    "480p": "480p,720p,720p60,best",
}


class HunterControl:
    def __init__(self, cfg_path: Path):
        self.cfg_path = cfg_path
        self.proc: subprocess.Popen | None = None
        self.started_at: float | None = None
        self.busy: str | None = None
        self.pending_restart = False
        self.auto_restarts = 0
        self.last_exit: dict | None = None
        self._lock = threading.RLock()
        cfg = load_config(cfg_path)
        self.data_dir = cfg.path(cfg.storage.db_path).parent
        self.logs_dir = cfg.path("logs")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self._state_file = self.data_dir / "panel.json"
        self.stop_flag = self.data_dir / "parar.flag"
        self.reload_flag = self.data_dir / "recargar.flag"
        self.want_on = self._load_want()
        self._next_restart = 0.0
        # Se está cerrando la ventana: al programa le llega el mismo aviso y se para solo. Que se
        # cierre entonces no es una caída y no hay que relanzarlo.
        self.closing = False
        threading.Thread(target=self._watchdog, name="watchdog", daemon=True).start()

    def _load_want(self) -> bool:
        try:
            return bool(json.loads(self._state_file.read_text(encoding="utf-8")).get("encendido"))
        except Exception:
            return False

    def _save_want(self) -> None:
        try:
            self._state_file.write_text(json.dumps({"encendido": self.want_on}), encoding="utf-8")
        except OSError:
            pass

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def status(self) -> dict:
        return {
            "encendido": self.running(),
            "deseado": self.want_on,
            "ocupado": self.busy,
            "pid": self.proc.pid if self.running() else None,
            "desde": iso(self.started_at) if self.running() else None,
            "desde_ts": self.started_at if self.running() else None,
            "reinicios_automaticos": self.auto_restarts,
            "ultimo_cierre": self.last_exit,
        }

    def _spawn(self) -> None:
        cfg = load_config(self.cfg_path)
        if not cfg.channels:
            raise ValueError("Añade al menos un canal antes de encender")
        for flag in (self.stop_flag, self.reload_flag):
            try:
                flag.unlink()
            except OSError:
                pass
        out = open(self.logs_dir / "consola.log", "ab")
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "hunter", "--config", str(self.cfg_path), "run",
             "--stop-file", str(self.stop_flag), "--reload-file", str(self.reload_flag),
             "--parent-pid", str(os.getpid())],
            cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, env=env,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        out.close()
        self.started_at = time.time()
        log.info("Programa arrancado (pid %d)", self.proc.pid)

    def _terminate(self) -> None:
        p = self.proc
        if p is None:
            return
        if p.poll() is None:
            try:
                self.stop_flag.write_text("stop", encoding="utf-8")
            except OSError:
                pass
            try:
                p.wait(timeout=STOP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                log.warning("El programa no se ha parado a tiempo; cerrándolo a la fuerza", extra={"diag": False})
                subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True)
                try:
                    p.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
                diag.event("programa_forzado", f"El programa no se paró en {STOP_TIMEOUT_S} s y se cerró a la fuerza",
                           level="error", component="panel",
                           details={"consola": diag.tail(self.logs_dir / "consola.log", 30)})
                self._mark_stopped("cerrado a la fuerza desde el panel: no se paraba")
        self.last_exit = {"hora": iso(time.time()), "codigo_salida": p.poll(), "motivo": "apagado desde el panel"}
        self.proc = None
        self.started_at = None
        try:
            self.stop_flag.unlink()
        except OSError:
            pass
        log.info("Programa parado")

    def _mark_stopped(self, reason: str) -> dict:
        """Si el programa murió sin poder escribirlo, se deja apuntado en data/estado.json (así al
        volver a arrancar no se cuenta dos veces como «sesión cortada»). Devuelve el último estado."""
        path = self.data_dir / "estado.json"
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if state.get("en_marcha"):
            try:
                path.write_text(json.dumps({"en_marcha": False, "caido": True, "motivo": reason,
                                            "sesion": state.get("sesion"), "parado": iso(time.time()),
                                            "actualizado_ts": time.time(),
                                            "codigos_esta_sesion": state.get("codigos_esta_sesion")},
                                           ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
        return state

    def _died(self, code: int | None) -> None:
        """El programa se ha cerrado solo: se apunta todo lo que explique por qué."""
        lived = time.time() - (self.started_at or time.time())
        state = self._mark_stopped(f"se cerró solo: {diag.explain_exit(code)}")
        diag.event("programa_caido", f"El programa se cerró solo tras {lived / 60:.0f} min: {diag.explain_exit(code)}",
                   level="grave", component="panel", details={
                       "sesion": state.get("sesion"), "codigo_salida": code, "vivio_s": round(lived),
                       "ultimo_signo_de_vida_ts": state.get("actualizado_ts"),
                       "fallo_de_python": diag.crash_report(self.logs_dir, "hunter"),
                       "consola": diag.tail(self.logs_dir / "consola.log", 40),
                       "ultimas_lineas_del_registro": diag.tail(self.logs_dir / "hunter.log", 25),
                       "problemas_al_final": state.get("problemas")})

    def _in_background(self, label: str, fn) -> None:
        def job():
            try:
                fn()
            except Exception as e:
                log.error("%s: %s", label, e)
            finally:
                with self._lock:
                    self.busy = None
                    again = self.pending_restart and self.want_on
                    self.pending_restart = False
                if again:
                    self.restart()

        with self._lock:
            if self.busy:
                raise RuntimeError(f"Espera, el programa está {self.busy}")
            self.busy = label
        threading.Thread(target=job, name=label, daemon=True).start()

    def _check_free(self) -> None:
        if self.busy:
            raise RuntimeError(f"Espera un momento, el programa está {self.busy}")

    def turn_on(self) -> None:
        self._check_free()
        if not load_config(self.cfg_path).channels:
            raise ValueError("Añade al menos un canal antes de encender")
        self.want_on = True
        self._save_want()
        if not self.running():
            self._in_background("arrancando", self._spawn)

    def turn_off(self) -> None:
        self._check_free()
        self.want_on = False
        self._save_want()
        if self.running():
            self._in_background("parando", self._terminate)

    def restart(self) -> None:
        if self.busy:
            self.pending_restart = True
            return None
        if not self.running():
            return self.turn_on()

        def do():
            self._terminate()
            self._spawn()

        self._in_background("reiniciando", do)

    def reload(self) -> bool:
        if not self.running():
            return False
        try:
            self.reload_flag.write_text("recargar", encoding="utf-8")
        except OSError:
            return False
        return True

    def shutdown(self) -> None:
        with self._lock:
            self.busy = "parando"
        self._terminate()

    def _watchdog(self) -> None:
        while True:
            time.sleep(2)
            with self._lock:
                if self.closing or self.busy or not self.want_on:
                    continue
                if self.proc is not None and self.proc.poll() is not None:
                    code = self.proc.poll()
                    try:
                        self._died(code)
                    except Exception:
                        log.exception("No se pudo apuntar la caída del programa")
                    self.last_exit = {"hora": iso(time.time()), "codigo_salida": code,
                                      "explicacion": diag.explain_exit(code),
                                      "motivo": "se cerró solo; se vuelve a arrancar"}
                    log.warning("El programa se ha cerrado solo (%s); se relanza en %d s",
                                diag.explain_exit(code), RESTART_BACKOFF_S, extra={"diag": False})
                    self.proc = None
                    self.auto_restarts += 1
                    # 75 = ya había otro programa vigilando (start.bat abierto): se espera más
                    self._next_restart = time.time() + (60 if code == 75 else RESTART_BACKOFF_S)
                if self.proc is None and time.time() >= self._next_restart:
                    try:
                        self.busy = "arrancando"
                        self._spawn()
                    except Exception as e:
                        log.error("No se pudo arrancar: %s", e)
                        self._next_restart = time.time() + 30
                    finally:
                        self.busy = None


class Panel:
    def __init__(self, cfg_path: Path, port: int):
        self.cfg_path = cfg_path
        self.port = port
        self.token = secrets.token_urlsafe(18)
        self.boot = secrets.token_hex(4)
        self.control = HunterControl(cfg_path)
        self.html = ((Path(__file__).parent / "panel.html").read_text(encoding="utf-8")
                     .replace("__TOKEN__", self.token).replace("__BOOT__", self.boot))
        self._cfg: tuple[int | None, object] = (None, None)
        self.last_check: dict | None = None

    def cfg(self):
        """config.toml leído; solo se vuelve a leer si ha cambiado (el panel pregunta cada 2 s)."""
        try:
            stamp = self.cfg_path.stat().st_mtime_ns
        except OSError:
            stamp = None
        if stamp is None or self._cfg[0] != stamp:
            self._cfg = (stamp, load_config(self.cfg_path))
        return self._cfg[1]

    # ---------------------------------------------------------------- diagnóstico
    def hunter_state(self) -> dict | None:
        try:
            return json.loads((self.control.data_dir / "estado.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    @staticmethod
    def _range(q: dict) -> tuple[float, float]:
        now = time.time()
        until = float(q.get("hasta") or now)
        since = float(q.get("desde") or until - 86400)
        if since >= until:
            raise ValueError("El periodo no vale: «desde» tiene que ser antes que «hasta»")
        return since, until

    def diag_summary(self, q: dict) -> dict:
        cfg = self.cfg()
        since, until = self._range(q)
        out = report.summary(cfg, since, until)
        out["linea_de_tiempo"] = report.timeline(cfg, since, until)
        return out

    def diag_events(self, q: dict) -> dict:
        since, until = self._range(q)
        kinds = tuple(k for k in (q.get("tipos") or "").split(",") if k) or None
        evs = report.events(self.cfg(), since, until, level=q.get("nivel") or "avisos", channel=q.get("canal") or None,
                            text=(q.get("texto") or "").strip() or None, kinds=kinds,
                            limit=max(1, min(int(q.get("limite") or 300), 2000)))
        return {"eventos": evs}

    def diag_moment(self, q: dict) -> dict:
        return report.moment(self.cfg(), float(q["ts"]))

    def run_checks(self) -> dict:
        self.last_check = checks.run_all(self.cfg(), self.hunter_state(), self.control.running())
        return self.last_check

    def mark(self, body: dict) -> str:
        """«Aquí ha pasado algo»: se apunta la hora y se guarda cómo estaba todo en ese momento."""
        cfg = self.cfg()
        now = time.time()
        note = str(body.get("nota") or "").strip()[:500]
        channel = normalize_channel(body["canal"]) if body.get("canal") else None
        folder = diag.files_dir(cfg) / "marcas" / time.strftime("%Y-%m-%d/%H%M%S", time.localtime(now))
        photos = []
        for ch in cfg.channels:  # la última foto de cada directo (de hace como mucho unos segundos)
            src = zones.view_path(cfg, ch)
            if src.is_file() and now - src.stat().st_mtime < 120:
                folder.mkdir(parents=True, exist_ok=True)
                (folder / f"{ch}.jpg").write_bytes(src.read_bytes())
                photos.append(f"{folder.relative_to(diag.files_dir(cfg)).as_posix()}/{ch}.jpg")
        state = self.hunter_state() or {}
        diag.event("marca", "Marcado por ti" + (f" en {channel}" if channel else "") + (f": {note}" if note else ""),
                   level="aviso", component="tu", channel=channel,
                   details={"nota": note, "fotos": photos, "programa_encendido": self.control.running(),
                            "problemas": state.get("problemas"),
                            "canales": {c: {k: v for k, v in (i or {}).items() if k in (
                                "estado", "fotos_s", "fotos_vistas_s", "retraso_s", "en_anuncios",
                                "en_directo_segun_twitch")} for c, i in (state.get("canales") or {}).items()}},
                   ts=now)
        return f"Marcado a las {time.strftime('%H:%M:%S', time.localtime(now))}" + (
            f" con {len(photos)} fotos de los directos" if photos else "")

    def export_report(self, body: dict) -> str:
        since, until = self._range(body)
        path = report.export(self.cfg(), since, until, checks=self.last_check)
        try:
            subprocess.Popen(["explorer", "/select,", str(path)])
        except OSError:
            pass
        return str(path)

    def diag_image(self, parts: list[str]) -> Path | None:
        root = diag.files_dir(self.cfg()).resolve()
        f = (root / "/".join(parts)).resolve()
        if root in f.parents and f.suffix.lower() == ".jpg" and f.is_file():
            return f
        return None

    def state(self) -> dict:
        cfg = self.cfg()
        hunter = None
        try:
            hunter = json.loads((self.control.data_dir / "estado.json").read_text(encoding="utf-8"))
            if not hunter.get("en_marcha") or time.time() - hunter.get("actualizado_ts", 0) > 20:
                hunter = None
        except Exception:
            pass
        if not self.control.running():
            hunter = None
        by_quality = {v: k for k, v in QUALITIES.items() if k}
        counts = self._counts(cfg)
        channels = []
        for name in cfg.channels:
            ch = cfg.channel(name)
            try:
                view_ts = round(zones.view_path(cfg, name).stat().st_mtime, 1)
            except OSError:
                view_ts = None
            channels.append({
                "nombre": name, "chat": ch.chat, "video": ch.screen, "pausado": ch.paused,
                "plataforma": platform(name), "url": channel_page(name),
                "calidad": by_quality.get(ch.quality, "propia") if ch.quality else "",
                "zona": ch.zone or None, "fps": ch.fps,
                "vista_ts": view_ts, "muestras": len(zones.read_samples(cfg, name) or []),
                "codigos": counts.get(name, 0),
            })
        return {
            "arranque": self.boot,
            "control": self.control.status(),
            "programa": hunter,
            "canales": channels,
            "general": {"chat": cfg.chat.enabled, "video": cfg.screen.enabled,
                        "chat_roles": cfg.chat.trusted, "chat_cuentas": cfg.chat.trusted_users,
                        "calidad": by_quality.get(cfg.screen.quality, cfg.screen.quality.split(",")[0]),
                        "max_videos": cfg.screen.max_videos, "auto_boost": cfg.screen.auto_boost,
                        "huecos": cfg.video_slots()},
            "aviso": {"activado": cfg.alert.enabled, "pitido": cfg.alert.beep,
                      "portapapeles": cfg.alert.copy_to_clipboard},
            "codigos": self._codes(cfg),
            "chat_autores": self.chat_authors(cfg),
            "registro": self._log_tail(),
            "hora": iso(time.time()),
        }

    def _counts(self, cfg) -> dict[str, int]:
        db = cfg.path(cfg.storage.db_path)
        if not db.exists():
            return {}
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
            rows = con.execute("SELECT channel, COUNT(*) FROM codes WHERE trusted = 1 GROUP BY channel").fetchall()
            con.close()
        except sqlite3.Error:
            return {}
        return dict(rows)

    def _codes(self, cfg, n: int = 80) -> dict:
        db = cfg.path(cfg.storage.db_path)
        if not db.exists():
            return {"total": 0, "ultimos": []}
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
            total = con.execute("SELECT COUNT(*) FROM codes").fetchone()[0]
            rows = con.execute(
                "SELECT COALESCE(confirmed_at, detected_at), code, channel, source, author, status,"
                " trusted, category, sightings, latency_ms,"
                " json_extract(details, '$.chat.login'), json_extract(details, '$.chat.roles')"
                " FROM codes ORDER BY id DESC LIMIT ?", (n,),
            ).fetchall()
            con.close()
        except sqlite3.Error:
            return {"total": 0, "ultimos": []}
        keys = ("hora", "codigo", "canal", "fuente", "autor", "estado", "fiable", "categoria", "visto_otra_vez",
                "confirmacion_ms", "autor_login", "insignias")
        out = [dict(zip(keys, r)) for r in rows]
        for r in out:
            r["tipo"] = status_kind(r["estado"], r["fiable"])
            try:
                r["insignias"] = [b for b in json.loads(r["insignias"] or "[]") if b != "everyone"]
            except ValueError:
                r["insignias"] = []
        return {"total": total, "ultimos": out}

    def chat_authors(self, cfg, limit: int = 40) -> list[dict]:
        """Quién ha puesto en el chat códigos que no se entregaron por no ser de fiar: su nombre, sus
        insignias, en qué canales, cuántos y cuándo el último. Para poder fiarse de él con un clic."""
        db = cfg.path(cfg.storage.db_path)
        if not db.exists():
            return []
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
            rows = con.execute(
                "SELECT COALESCE(confirmed_at, detected_at), code, channel, author,"
                " json_extract(details, '$.chat.login'), json_extract(details, '$.chat.roles')"
                " FROM codes WHERE trusted = 0 AND source = 'chat' ORDER BY id DESC LIMIT 1000").fetchall()
            con.close()
        except sqlite3.Error:
            return []
        trusted_roles, users = set(cfg.chat.trusted), set(cfg.chat.trusted_users)
        out: dict[str, dict] = {}
        for when, code, channel, author, login, roles in rows:
            login = (login or (author or "").split(" [")[0]).lower()
            if not login:
                continue
            try:
                badges = [r for r in json.loads(roles or "[]") if r != "everyone"]
            except ValueError:
                badges = []
            a = out.setdefault(login, {"login": login, "nombre": (author or login).split(" [")[0], "insignias": [],
                                       "canales": [], "codigos": 0, "ultimo": when, "ultimo_codigo": code})
            a["codigos"] += 1
            # En cada canal puede tener otras insignias (moderador en uno, suscriptor en otro): todas
            a["insignias"] += [b for b in badges if b not in a["insignias"]]
            if channel and channel not in a["canales"]:
                a["canales"].append(channel)
        for a in out.values():
            a["de_confianza"] = a["login"] in users or bool(set(a["insignias"]) & trusted_roles)
        recent_first = sorted(out.values(), key=lambda a: a["ultimo"] or "", reverse=True)
        return sorted(recent_first, key=lambda a: a["codigos"], reverse=True)[:limit]  # los que más, y luego los últimos

    # ------------------------------------------------------------ ficha de un código
    def code_detail(self, code: str) -> dict:
        """Todo lo de un código para su ficha en el panel: la ficha.json y las imágenes que tiene
        (captura y zoom de cuando se vio)."""
        cfg = self.cfg()
        folder = self._code_folder(cfg, code)
        try:
            rec = json.loads((folder / "ficha.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            rec = None
        if rec is None:
            db = cfg.path(cfg.storage.db_path)
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
            row = con.execute("SELECT details FROM codes WHERE code = ?", (code,)).fetchone()
            con.close()
            rec = json.loads(row[0]) if row and row[0] else {"codigo": code}
        base = f"/img/codigo/{code}/"
        pics = {name: base + file + f"?t={int((folder / file).stat().st_mtime)}" if (folder / file).is_file() else None
                for name, file in (("captura", "captura.jpg"), ("zoom", "zoom.jpg"))}
        return {"ficha": rec, "tipo": status_kind(rec.get("estado"), rec.get("fiable", True)), "imagenes": pics,
                "carpeta": str(folder)}

    def _log_tail(self, lines: int = 80) -> list[str]:
        f = self.control.logs_dir / "hunter.log"
        try:
            with open(f, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - 30000))
                text = fh.read().decode("utf-8", errors="replace")
        except OSError:
            return []
        return text.splitlines()[-lines:]

    def _code_folder(self, cfg, code: str) -> Path:
        db = cfg.path(cfg.storage.db_path)
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        row = con.execute("SELECT folder FROM codes WHERE code = ?", (code,)).fetchone()
        con.close()
        if not row or not row[0]:
            raise ValueError("Ese código no tiene carpeta")
        folder = Path(row[0]).resolve()
        if cfg.path(cfg.storage.codes_dir).resolve() not in folder.parents or not folder.is_dir():
            raise ValueError("Carpeta no válida")
        return folder

    def open_code_folder(self, code: str) -> None:
        os.startfile(self._code_folder(self.cfg(), code))

    def image(self, parts: list[str]) -> Path | None:
        cfg = self.cfg()
        try:
            if len(parts) == 2 and parts[0] == "vista" and parts[1].endswith(".jpg") and CHANNEL_RE.match(parts[1][:-4]):
                return zones.view_path(cfg, parts[1][:-4])
            if len(parts) == 3 and parts[0] == "muestra" and CHANNEL_RE.match(parts[1]):
                return zones.sample_file(cfg, parts[1], parts[2])
            if len(parts) == 3 and parts[0] == "codigo" and parts[2] in CODE_FILES:
                return self._code_folder(cfg, parts[1]) / parts[2]
        except (ValueError, sqlite3.Error):
            return None
        return None

    def zone_info(self, name: str) -> dict:
        cfg = self.cfg()
        ch = normalize_channel(name)
        if ch not in cfg.channel_cfg:
            raise ValueError(f"{ch} no está en la lista")
        found = zones.samples(cfg, ch)
        view = zones.view_path(cfg, ch)
        try:
            view_ts = view.stat().st_mtime
        except OSError:
            view_ts = None
        return {
            "canal": ch, "zona": cfg.channel(ch).zone or None, "sugerida": zones.suggested_zone(found) or None,
            "muestras": [{"url": f"/img/muestra/{ch}/{s['archivo']}", "caja": s.get("caja"),
                          "codigo": s.get("codigo"), "hora": s.get("hora")} for s in found],
            "vista": f"/img/vista/{ch}.jpg?t={view_ts}" if view_ts else None,
            "vista_hora": iso(view_ts) if view_ts else None,
            "maximo_de_muestras": zones.MAX_SAMPLES,
        }

    def clear_samples(self, name: str) -> None:
        zones.clear_samples(self.cfg(), normalize_channel(name))

    def change_channel(self, action: str, name: str, opts: dict | None = None) -> bool:
        cfg = self.cfg()
        chans = dict(cfg.channel_cfg)
        opts = opts or {}
        if action in ("pausar_todos", "reanudar_todos"):
            if not chans:
                raise ValueError("No hay canales")
            chans = {c: replace(v, paused=action == "pausar_todos") for c, v in chans.items()}
            save_channels(self.cfg_path, list(chans.values()))
            log.info("Canales: %s (%d)", "todos en pausa" if action == "pausar_todos" else "todos reanudados", len(chans))
            return self.control.reload()
        ch = normalize_channel(name)
        if action == "anadir":
            if ch in chans:
                raise ValueError(f"{ch} ya está en la lista")
            chans[ch] = ChannelCfg(ch)
            what = "añadido"
        elif ch not in chans:
            raise ValueError(f"{ch} no está en la lista")
        elif action == "quitar":
            del chans[ch]
            what = "quitado"
        elif action == "mover":
            order = list(chans)
            i = order.index(ch)
            j = {"arriba": i - 1, "abajo": i + 1, "primero": 0, "ultimo": len(order) - 1}.get(str(opts.get("hacia")))
            if j is None:
                raise ValueError("Movimiento desconocido")
            j = max(0, min(len(order) - 1, j))
            order.insert(j, order.pop(i))
            chans = {c: chans[c] for c in order}
            what = f"prioridad {j + 1}"
        elif action == "ajustar":
            new = replace(chans[ch])
            if isinstance(opts.get("chat"), bool):
                new.chat = opts["chat"]
            if isinstance(opts.get("video"), bool):
                new.screen = opts["video"]
            if "calidad" in opts:
                if opts["calidad"] not in QUALITIES:
                    raise ValueError("Calidad no válida")
                new.quality = QUALITIES[opts["calidad"]]
            if "zona" in opts:
                new.zone = clean_zone(opts["zona"])
            if is_youtube(ch) and not new.screen:
                raise ValueError(f"De {ch} (YouTube) solo se mira el vídeo: para dejar de mirarlo, ponlo en pausa")
            if not new.chat and not new.screen:
                raise ValueError(f"Para no mirar ni el chat ni el vídeo de {ch}, ponlo en pausa o quítalo de la lista")
            chans[ch] = new
            what = "ajustado"
        elif action in ("pausar", "reanudar"):
            # Deja de mirarlo (o vuelve a mirarlo) sin perder su prioridad, su zona ni su calidad
            chans[ch] = replace(chans[ch], paused=action == "pausar")
            what = "en pausa" if action == "pausar" else "reanudado"
        else:
            raise ValueError("Acción desconocida")
        channels = list(chans.values())
        save_channels(self.cfg_path, channels)
        log.info("Canales: %s %s (%d en total)", what, ch, len(channels))
        if self.control.running() and not channels:
            self.control.turn_off()
            return True
        return self.control.reload()

    def settings(self, body: dict) -> bool:
        cfg = self.cfg()
        alert, screen, chat = {}, {}, {}
        if isinstance(body.get("chat_rol"), dict):
            # Insignias de las que fiarse en el chat. «staff» va con las antiguas del personal de Twitch.
            role, on = str(body["chat_rol"].get("rol", "")), body["chat_rol"].get("si")
            group = CHAT_ROLE_GROUPS.get(role)
            if group is None or not isinstance(on, bool):
                raise ValueError("Rol del chat desconocido")
            roles = [r for r in cfg.chat.trusted if r not in group] + (list(group) if on else [])
            chat["trusted"] = roles
        if "chat_cuenta_anadir" in body:
            login = normalize_channel(str(body["chat_cuenta_anadir"]).lstrip("@"))
            if is_youtube(login):
                raise ValueError("Pon el nombre de usuario de Twitch de la cuenta")
            chat["trusted_users"] = list(dict.fromkeys([*cfg.chat.trusted_users, login]))
        if "chat_cuenta_quitar" in body:
            login = str(body["chat_cuenta_quitar"]).strip().lower()
            chat["trusted_users"] = [u for u in cfg.chat.trusted_users if u != login]
        for key, opt in (("pitido", "beep"), ("portapapeles", "copy_to_clipboard")):
            if key in body:
                if not isinstance(body[key], bool):
                    raise ValueError(f"«{key}» tiene que ser sí o no")
                alert[opt] = body[key]
        if "auto_boost" in body:
            if not isinstance(body["auto_boost"], bool):
                raise ValueError("«auto_boost» tiene que ser sí o no")
            screen["auto_boost"] = body["auto_boost"]
        if "max_videos" in body:
            n = body["max_videos"]
            if isinstance(n, bool) or not isinstance(n, int) or not 0 <= n <= 60:
                raise ValueError("El máximo de vídeos tiene que ser un número de 0 a 60")
            screen["max_videos"] = n
        if "calidad" in body:
            if not QUALITIES.get(body["calidad"]):
                raise ValueError("Calidad no válida")
            screen["quality"] = QUALITIES[body["calidad"]]
        if not alert and not screen and not chat:
            raise ValueError("No hay nada que cambiar")
        if alert:
            set_options(self.cfg_path, "alert", alert)
        if screen:
            set_options(self.cfg_path, "screen", screen)
        if chat:
            set_options(self.cfg_path, "chat", chat)
        log.info("Ajustes cambiados: %s", {**alert, **screen, **chat})
        return self.control.reload()

    def test_alert(self) -> dict:
        return trial_alert(self.cfg())

    def clean(self, body: dict) -> dict:
        cfg = self.cfg()
        confirm = body.get("confirmar") is True
        if body.get("tipo") == "registros":
            out = stats.clear_logs(cfg, confirm)
        elif body.get("tipo") == "codigos":
            days = body.get("dias") or 0
            if isinstance(days, bool) or not isinstance(days, (int, float)) or days < 0:
                raise ValueError("Los días tienen que ser un número")
            channel = normalize_channel(body["canal"]) if body.get("canal") else None
            out = stats.cleanup(cfg, older_days=days or None, channel=channel,
                                untrusted_only=body.get("no_fiables") is True, confirm=confirm)
        else:
            raise ValueError("No sé qué hay que limpiar")
        if out.get("borrado"):
            log.info("Limpieza: %s", {k: v for k, v in {**body, **out}.items() if k != "confirmar"})
        return out


def _make_handler(panel: Panel):
    allowed_hosts = {f"127.0.0.1:{panel.port}", f"localhost:{panel.port}"}

    class Handler(BaseHTTPRequestHandler):
        server_version = "CodeHunterPanel"

        def log_message(self, fmt, *args):
            pass

        def _send(self, code: int, body: bytes, ctype: str, cache: str = "no-store") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, data: dict) -> None:
            self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _host_ok(self) -> bool:
            return self.headers.get("Host", "") in allowed_hosts

        def do_GET(self):
            if not self._host_ok():
                return self._json(HTTPStatus.FORBIDDEN, {"error": "host no permitido"})
            url = urlsplit(self.path)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            try:
                if url.path in ("/", "/index.html"):
                    return self._send(HTTPStatus.OK, panel.html.encode("utf-8"), "text/html; charset=utf-8")
                if url.path == "/api/estado":
                    return self._json(HTTPStatus.OK, panel.state())
                if url.path == "/api/estadisticas":
                    cfg = panel.cfg()
                    return self._json(HTTPStatus.OK, stats.summary(cfg.path(cfg.storage.db_path)))
                if url.path == "/api/datos":
                    return self._json(HTTPStatus.OK, stats.usage(panel.cfg()))
                if url.path == "/api/zona":
                    return self._json(HTTPStatus.OK, panel.zone_info(query.get("canal", "")))
                if url.path == "/api/codigo":
                    return self._json(HTTPStatus.OK, panel.code_detail(query.get("codigo", "").strip().upper()))
                if url.path == "/api/diag/resumen":
                    return self._json(HTTPStatus.OK, panel.diag_summary(query))
                if url.path == "/api/diag/eventos":
                    return self._json(HTTPStatus.OK, panel.diag_events(query))
                if url.path == "/api/diag/momento":
                    return self._json(HTTPStatus.OK, panel.diag_moment(query))
                if url.path == "/api/diag/comprobacion":
                    return self._json(HTTPStatus.OK, {"comprobacion": panel.last_check})
                if url.path.startswith("/img/diag/"):
                    f = panel.diag_image([unquote(p) for p in url.path.split("/")[3:]])
                    if f is not None:
                        return self._send(HTTPStatus.OK, f.read_bytes(), "image/jpeg", "private, max-age=3600")
                    return self._json(HTTPStatus.NOT_FOUND, {"error": "no hay imagen"})
                if url.path.startswith("/img/"):
                    f = panel.image([unquote(p) for p in url.path.split("/")[2:]])
                    if f is not None and f.is_file():
                        kind = "image/png" if f.suffix.lower() == ".png" else "image/jpeg"
                        return self._send(HTTPStatus.OK, f.read_bytes(), kind, "private, max-age=3600")
                    return self._json(HTTPStatus.NOT_FOUND, {"error": "no hay imagen"})
            except ValueError as e:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            except Exception as e:
                log.exception("Error en el panel")
                return self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(e)})
            self._json(HTTPStatus.NOT_FOUND, {"error": "no existe"})

        def do_POST(self):
            if not self._host_ok() or not secrets.compare_digest(self.headers.get("X-Token", ""), panel.token):
                return self._json(HTTPStatus.FORBIDDEN, {"error": "no autorizado"})
            try:
                length = min(int(self.headers.get("Content-Length") or 0), 10_000)
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("Petición mal formada")
                c = panel.control
                ok = {"ok": True}
                if self.path == "/api/encender":
                    c.turn_on()
                elif self.path == "/api/apagar":
                    c.turn_off()
                elif self.path == "/api/reiniciar":
                    c.restart()
                elif self.path == "/api/canal":
                    ok["en_caliente"] = panel.change_channel(str(body.get("accion", "")), str(body.get("canal", "")), body)
                elif self.path == "/api/muestras/borrar":
                    panel.clear_samples(str(body.get("canal", "")))
                elif self.path == "/api/ajustes":
                    ok["en_caliente"] = panel.settings(body)
                elif self.path == "/api/limpiar":
                    ok.update(panel.clean(body))
                elif self.path == "/api/probar":
                    ok["aviso"] = panel.test_alert()
                elif self.path == "/api/abrir":
                    panel.open_code_folder(str(body.get("codigo", "")))
                elif self.path == "/api/diag/comprobar":
                    ok["comprobacion"] = panel.run_checks()
                elif self.path == "/api/diag/marca":
                    ok["mensaje"] = panel.mark(body)
                elif self.path == "/api/diag/informe":
                    ok["archivo"] = panel.export_report(body)
                else:
                    return self._json(HTTPStatus.NOT_FOUND, {"error": "no existe"})
                if self.path in AUDITED:  # lo que cambias desde el panel también queda apuntado
                    diag.event("accion", f"Desde el panel: {AUDITED[self.path]}", component="panel",
                               details={k: v for k, v in body.items() if k != "confirmar" and len(str(v)) < 300})
                return self._json(HTTPStatus.OK, ok)
            except (ValueError, RuntimeError) as e:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            except Exception as e:
                log.exception("Error en el panel")
                return self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(e)})

    return Handler


def _open_panel(cfg_path: Path, url: str) -> None:
    log.info("Abriendo el panel en %s", url)
    webbrowser.open(url)


class _Server(ThreadingHTTPServer):
    # En Windows, SO_REUSEADDR deja abrir dos servidores en el mismo puerto: con dos paneles a la
    # vez habría dos programas vigilando y cada código se entregaría dos veces
    allow_reuse_address = False


def serve(cfg_path: Path, port: int = 8765, open_browser: bool = True) -> None:
    url = f"http://127.0.0.1:{port}"
    cfg = load_config(cfg_path)
    diag.init_local(diag.db_path(cfg), "panel")
    diag.install(cfg.path("logs"), "panel")
    try:
        httpd = _Server(("127.0.0.1", port), None)
    except OSError:
        log.warning("El puerto %d ya está en uso: el panel ya está abierto (o lo usa otro programa)", port,
                    extra={"diag": False})
        if open_browser:
            _open_panel(cfg_path, url)
        raise SystemExit(f"El panel ya está abierto en {url}. No hace falta abrirlo dos veces.")
    panel = Panel(cfg_path, port)
    httpd.RequestHandlerClass = _make_handler(panel)
    diag.event("panel", f"Panel abierto en {url}", component="panel", details={"pid": os.getpid()})
    log.info("Panel en %s  (cierra esta ventana o pulsa Ctrl+C para salir)", url)
    if panel.control.want_on:
        log.info("Estaba encendido la última vez: arrancando el programa")
    if open_browser:
        threading.Timer(0.5, lambda: _open_panel(cfg_path, url)).start()

    def window_closed(reason: str) -> None:
        """Windows va a matar el panel (se cerró la ventana, la sesión o el PC): se deja apuntado."""
        panel.control.closing = True
        log.info("Cerrando el panel: %s", reason)
        diag.event("panel", f"Panel cerrado: {reason}", component="panel")

    diag.on_console_close(window_closed)
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        log.info("Cerrando el panel...")
        diag.event("panel", "Panel cerrado", component="panel")
        httpd.server_close()
        panel.control.shutdown()