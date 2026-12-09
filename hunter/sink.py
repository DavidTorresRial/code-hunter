"""Destino de los códigos confirmados: ficha completa en disco y en SQLite, capturas y aviso al usuario.

Cada código nuevo deja una carpeta con su ficha (ficha.json), la captura del directo con el código
marcado y un zoom, una fila en codes.db y una línea en codigos.txt / codigos.jsonl. Si el código ya
se conocía, se apunta como «visto otra vez» con su hora, canal y fuente.

Esta versión pública solo detecta y avisa (portapapeles + pitido). No abre tiendas ni canjea nada.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

import cv2
import numpy as np

from . import diag, zones
from .config import Config, channel_page
from .util import instance_info, iso, ms_between

log = logging.getLogger("codes")

CODE_COLUMNS = {
    "channel": "TEXT", "source": "TEXT", "author": "TEXT", "trusted": "INTEGER", "confidence": "REAL",
    "raw": "TEXT", "detected_at": "TEXT", "latency_ms": "INTEGER", "handed_off": "INTEGER DEFAULT 0",
    "status": "TEXT", "seen_at": "TEXT", "confirmed_at": "TEXT", "handed_off_at": "TEXT",
    "title": "TEXT", "category": "TEXT", "instance": "TEXT", "folder": "TEXT",
    "sightings": "INTEGER DEFAULT 0", "details": "TEXT",
}
SIGHTINGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS sightings (
    id INTEGER PRIMARY KEY, code TEXT NOT NULL, seen_at TEXT, channel TEXT, source TEXT,
    author TEXT, raw TEXT, details TEXT
)"""
SIGHTING_REPEAT_S = 60


def _json_default(o):
    if hasattr(o, "item"):
        return o.item()
    if isinstance(o, (set, tuple)):
        return list(o)
    return str(o)


def _dumps(d: dict, indent: int | None = None) -> str:
    return json.dumps(d, ensure_ascii=False, indent=indent, default=_json_default)


class CodeSink:
    def __init__(self, cfg: Config, metadata=None, chat_context: Callable[[str], list] | None = None):
        self.cfg = cfg
        self.metadata = metadata
        self.chat_context = chat_context
        st = cfg.storage
        self.db_path = cfg.path(st.db_path)
        self.codes_dir = cfg.path(st.codes_dir)
        self.txt = cfg.path(st.codes_txt)
        self.jsonl = cfg.path(st.codes_jsonl)
        for p in (self.db_path.parent, self.codes_dir, self.txt.parent, self.jsonl.parent):
            p.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.db_path, check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS codes (id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL)")
        have = {r[1] for r in self.db.execute("PRAGMA table_info(codes)")}
        for col, typ in CODE_COLUMNS.items():
            if col not in have:
                self.db.execute(f"ALTER TABLE codes ADD COLUMN {col} {typ}")
        self.db.execute(SIGHTINGS_SCHEMA)
        self._lock = threading.Lock()
        self._last_sighting: dict[tuple[str, str, str], float] = {}
        self._photos: dict[str, tuple] = {}
        self.found = 0

    def reload(self) -> None:
        """Se llama cuando cambia config.toml; el destino no guarda nada que haya que recalcular."""

    def report(
        self, *, code: str, channel: str, source: str, author: str | None, trusted: bool,
        confidence: float, raw: str, seen_at: float,
        frame: np.ndarray | None = None, box: tuple[int, int, int, int] | None = None,
        details: dict | None = None, photo_pending: bool = False,
    ) -> bool:
        t_confirm = time.time()
        with self._lock:
            row = self.db.execute("SELECT trusted, folder FROM codes WHERE code = ?", (code,)).fetchone()
            if row is not None and (row[0] or not trusted):
                self._sighting(code, channel, source, author, raw, t_confirm, details, row[1])
                return False

            folder = self._folder(t_confirm, channel, code)

            if trusted and self.cfg.alert.enabled:
                handoff = self._notify(code)
            else:
                handoff = {"hecha": False, "motivo": "usuario no fiable" if not trusted else "aviso desactivado"}

            record = self._record(code, channel, source, author, trusted, confidence, raw,
                                  seen_at, t_confirm, handoff, details or {})
            record["carpeta"] = str(folder)
            wants_sample = trusted and source in ("pantalla", "qr")
            if photo_pending:
                record["capturas"] = "pendientes: llegan justo después de la entrega"
                for k in [k for k, v in self._photos.items() if t_confirm - v[0] > 120]:
                    del self._photos[k]
                self._photos[code] = (t_confirm, folder, box, wants_sample, channel)
            else:
                record["capturas"] = self._save_captures(folder, frame, box)
                if wants_sample:
                    try:
                        record["muestra_para_la_zona"] = zones.add_sample(self.cfg, channel, frame, box, code, t_confirm)
                    except Exception:
                        log.exception("No se pudo guardar la muestra de la zona")
            record["horas"]["ficha_guardada"] = iso(time.time())
            (folder / "ficha.json").write_text(_dumps(record, indent=2), encoding="utf-8")
            with open(self.jsonl, "a", encoding="utf-8") as f:
                f.write(_dumps({"evento": "codigo_nuevo", **record}) + "\n")
            self._save_db(record, row is not None)
            self._append_txt(record)
            self.found += 1

        self._announce(record)
        diag.event("codigo", f"[{channel}] Código {code} ({source}{'' if trusted else ', no fiable'})",
                   component="entrega", channel=channel,
                   details={"codigo": code, "fuente": source, "fiable": trusted, "autor": author,
                            "confianza": record["confianza"], "retrasos_ms": record["retrasos_ms"],
                            "entregado": bool(handoff.get("hecha")), "carpeta": record["carpeta"]})
        return True

    def attach_frame(self, code: str, frame: np.ndarray | None) -> bool:
        item = self._photos.pop(code, None)
        if item is None or frame is None:
            return False
        t_confirm, folder, box, wants_sample, channel = item
        caps = self._save_captures(folder, frame, box)
        sample = None
        if wants_sample:
            try:
                sample = zones.add_sample(self.cfg, channel, frame, box, code, t_confirm)
            except Exception:
                log.exception("No se pudo guardar la muestra de la zona")
        with self._lock:
            ficha = folder / "ficha.json"
            try:
                rec = json.loads(ficha.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return False
            rec["capturas"] = caps
            if wants_sample:
                rec["muestra_para_la_zona"] = sample
            rec.setdefault("horas", {})["capturas_guardadas"] = iso(time.time())
            ficha.write_text(_dumps(rec, indent=2), encoding="utf-8")
            db_rec = {k: v for k, v in rec.items() if k != "visto_otra_vez"}
            self.db.execute("UPDATE codes SET details = ? WHERE code = ?", (_dumps(db_rec), code))
        return True

    def close(self) -> None:
        try:
            self.db.close()
        except Exception:
            pass

    def recent(self, n: int = 20) -> list[tuple]:
        with self._lock:
            return self.db.execute(
                "SELECT confirmed_at, detected_at, code, channel, source, author, trusted, latency_ms,"
                " category, sightings, status FROM codes ORDER BY id DESC LIMIT ?", (n,),
            ).fetchall()

    def details(self, code: str) -> tuple[dict | None, list[dict]]:
        with self._lock:
            row = self.db.execute("SELECT details FROM codes WHERE code = ?", (code,)).fetchone()
            sights = self.db.execute(
                "SELECT details FROM sightings WHERE code = ? ORDER BY id", (code,)
            ).fetchall()
        rec = json.loads(row[0]) if row and row[0] else None
        return rec, [json.loads(s[0]) for s in sights if s[0]]

    def _record(self, code, channel, source, author, trusted, confidence, raw,
                seen_at, t_confirm, handoff, details) -> dict:
        chat = details.get("chat")
        sent = chat.get("_enviado_ts") if chat else None
        handed_ts = handoff.get("_ts")
        estado = "avisado" if handoff.get("hecha") else (
            "guardado (usuario no fiable, sin aviso)" if not trusted else "guardado (aviso desactivado)")
        directo = self.metadata.get(channel) if self.metadata else None
        if directo is not None and "pantalla" in details:
            directo["recibiendo_video_desde"] = (details["pantalla"].get("video_del_canal") or {}).get(
                "recibiendo_video_desde")
        return {
            "codigo": code,
            "estado": estado,
            "fiable": trusted,
            "fuente": source,
            "canal": channel,
            "url_canal": channel_page(channel),
            "autor": author,
            "texto_original": raw,
            "confianza": round(float(confidence), 4),
            "horas": {
                "enviado_por_twitch": iso(sent),
                "visto_por_primera_vez": iso(seen_at),
                "confirmado": iso(t_confirm),
                "entregado": iso(handed_ts),
            },
            "retrasos_ms": {
                "twitch_hasta_recibirlo": ms_between(sent, chat.get("_recibido_ts")) if chat else None,
                "visto_hasta_confirmado": ms_between(seen_at, t_confirm),
                "confirmado_hasta_entregado": ms_between(t_confirm, handed_ts),
                "total_desde_twitch_hasta_entregado": ms_between(sent, handed_ts),
            },
            "entrega": {k: v for k, v in handoff.items() if not k.startswith("_")},
            "directo": directo,
            "chat": {k: v for k, v in chat.items() if not k.startswith("_")} if chat else None,
            "contexto_chat_anterior": self.chat_context(channel) if self.chat_context else None,
            "pantalla": details.get("pantalla"),
            "instancia_que_lo_detecto": details.get("instancia"),
            "instancia_que_lo_guardo": instance_info(),
            "configuracion": {
                "min_lecturas": self.cfg.screen.min_reads,
                "exigir_guiones_en_pantalla": self.cfg.screen.require_dashes,
                "roles_fiables_en_chat": self.cfg.chat.trusted,
                "canales_vigilados": len(self.cfg.channels),
            },
        }

    def _folder(self, t: float, channel: str, code: str) -> Path:
        dt = datetime.fromtimestamp(t)
        folder = self.codes_dir / f"{dt:%Y-%m-%d}" / f"{dt:%H-%M-%S}.{dt.microsecond // 1000:03d}_{channel}_{code}"
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def _save_captures(self, folder: Path, frame, box) -> dict | None:
        if frame is None:
            return None
        out = {}
        try:
            img = np.array(frame, copy=True)
            if box:
                x, y, w, h = (int(v) for v in box)
                cv2.rectangle(img, (x, y), (x + w, y + h), (0, 255, 0), 3)
                H, W = frame.shape[:2]
                mx, my = max(20, w // 3), max(20, h)
                crop = frame[max(0, y - my) : min(H, y + h + my), max(0, x - mx) : min(W, x + w + mx)]
                if crop.size:
                    zoom = cv2.resize(crop, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
                    cv2.imwrite(str(folder / "zoom.jpg"), zoom, [cv2.IMWRITE_JPEG_QUALITY, 95])
                    out["zoom"] = str(folder / "zoom.jpg")
            cv2.imwrite(str(folder / "captura.jpg"), img, [cv2.IMWRITE_JPEG_QUALITY, 90])
            out["completa"] = str(folder / "captura.jpg")
        except Exception:
            log.exception("No se pudo guardar la captura")
        return out

    def _save_db(self, r: dict, existed: bool) -> None:
        directo = r.get("directo") or {}
        inst = r.get("instancia_que_lo_detecto") or r.get("instancia_que_lo_guardo") or {}
        values = {
            "channel": r["canal"], "source": r["fuente"], "author": r["autor"], "trusted": int(r["fiable"]),
            "confidence": r["confianza"], "raw": (r["texto_original"] or "")[:500],
            "detected_at": r["horas"]["confirmado"], "latency_ms": r["retrasos_ms"]["visto_hasta_confirmado"],
            "handed_off": int(bool(r["entrega"].get("hecha"))), "status": r["estado"],
            "seen_at": r["horas"]["visto_por_primera_vez"], "confirmed_at": r["horas"]["confirmado"],
            "handed_off_at": r["horas"]["entregado"], "title": directo.get("titulo"),
            "category": directo.get("categoria"),
            "instance": f"{inst.get('proceso')} pid {inst.get('pid')} {inst.get('hilo')}",
            "folder": r["carpeta"], "details": _dumps(r),
        }
        cols = list(values)
        if existed:
            sets = ", ".join(f"{c} = ?" for c in cols)
            self.db.execute(f"UPDATE codes SET {sets} WHERE code = ?", [values[c] for c in cols] + [r["codigo"]])
        else:
            self.db.execute(
                f"INSERT INTO codes (code, {', '.join(cols)}) VALUES (?, {', '.join('?' for _ in cols)})",
                [r["codigo"]] + [values[c] for c in cols],
            )

    def _append_txt(self, r: dict) -> None:
        d = r.get("directo") or {}
        parts = [
            r["horas"]["confirmado"], r["codigo"], r["canal"], r["fuente"], r["autor"] or "-",
            d.get("categoria") or "-", r["estado"],
            f"visto->confirmado {r['retrasos_ms']['visto_hasta_confirmado']} ms", r["carpeta"],
        ]
        with open(self.txt, "a", encoding="utf-8") as f:
            f.write(" | ".join(str(p) for p in parts) + "\n")

    def _sighting(self, code, channel, source, author, raw, t, details, folder) -> None:
        key = (code, channel, source)
        if t - self._last_sighting.get(key, 0) < SIGHTING_REPEAT_S:
            return
        self._last_sighting[key] = t
        d = details or {}
        chat = d.get("chat")
        entry = {
            "hora": iso(t), "canal": channel, "fuente": source, "autor": author, "texto": raw,
            "chat": {k: v for k, v in chat.items() if not k.startswith("_")} if chat else None,
            "instancia": d.get("instancia"),
        }
        self.db.execute(
            "INSERT INTO sightings (code, seen_at, channel, source, author, raw, details) VALUES (?,?,?,?,?,?,?)",
            (code, entry["hora"], channel, source, author, (raw or "")[:500], _dumps(entry)),
        )
        self.db.execute("UPDATE codes SET sightings = COALESCE(sightings, 0) + 1 WHERE code = ?", (code,))
        with open(self.jsonl, "a", encoding="utf-8") as f:
            f.write(_dumps({"evento": "visto_otra_vez", "codigo": code, **entry}) + "\n")
        if folder:
            ficha = Path(folder) / "ficha.json"
            try:
                rec = json.loads(ficha.read_text(encoding="utf-8"))
                rec.setdefault("visto_otra_vez", []).append(entry)
                ficha.write_text(_dumps(rec, indent=2), encoding="utf-8")
            except Exception:
                pass
        log.info("Código ya conocido visto otra vez: %s en %s (%s)", code, channel, source)

    def _copy(self, code: str, out: dict) -> bool:
        try:
            import pyperclip
            pyperclip.copy(code)
            out["copiado_al_portapapeles"] = True
        except Exception as e:
            out["copiado_al_portapapeles"] = False
            out["error_portapapeles"] = str(e)
            log.warning("No se pudo copiar al portapapeles: %s", e)
        return out["copiado_al_portapapeles"]

    def _notify(self, code: str) -> dict:
        """Aviso al usuario: portapapeles y pitido. Es lo único que se hace con un código confirmado."""
        a = self.cfg.alert
        out: dict = {"hecha": True}
        if a.copy_to_clipboard:
            self._copy(code, out)
        if a.beep:
            threading.Thread(target=_beep, daemon=True).start()
        out["pitido"] = a.beep
        out["_ts"] = time.time()
        return out

    def _announce(self, r: dict) -> None:
        d = r.get("directo") or {}
        if not r["fiable"]:
            log.info("Código de usuario no fiable guardado (no se entrega): %s en %s de %s",
                     r["codigo"], r["canal"], r["autor"])
            return
        bar = "=" * 70
        lines = [
            bar,
            f"  CÓDIGO NUEVO:  {r['codigo']}      ({r['estado']})",
            f"  canal: {r['canal']}  |  fuente: {r['fuente']}" + (f"  |  autor: {r['autor']}" if r["autor"] else ""),
        ]
        if d.get("categoria") or d.get("titulo"):
            lines.append(f"  directo: {d.get('categoria') or '-'}  |  {(d.get('titulo') or '')[:70]}")
        rt = r["retrasos_ms"]
        entregado = rt["confirmado_hasta_entregado"]
        lines.append(
            f"  visto {r['horas']['visto_por_primera_vez']}  |  confirmado en {rt['visto_hasta_confirmado']} ms"
            + (f"  |  avisado en {entregado} ms" if entregado is not None else "  |  sin aviso")
        )
        lines.append(f"  ficha: {r['carpeta']}")
        lines.append(bar)
        log.warning("\n" + "\n".join(lines), extra={"diag": False})


TEST_CODE = "TEST-1234-ABCD"


def trial_alert(cfg: Config) -> dict:
    """Aviso de prueba con un código falso (botón «Probar aviso» del panel y `python -m hunter test-alert`).
    No se apunta nada en las fichas ni en el registro de códigos."""
    out: dict = {"codigo": TEST_CODE}
    if cfg.alert.copy_to_clipboard:
        try:
            import pyperclip
            pyperclip.copy(TEST_CODE)
            out["copiado_al_portapapeles"] = True
        except Exception as e:
            out["copiado_al_portapapeles"] = False
            out["error_portapapeles"] = str(e)
    if cfg.alert.beep:
        _beep()
    out["pitido"] = cfg.alert.beep
    return out


def _beep() -> None:
    try:
        import winsound
        for _ in range(3):
            winsound.Beep(1800, 180)
            time.sleep(0.07)
    except Exception:
        print("", end="", flush=True)
