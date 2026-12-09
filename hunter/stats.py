"""Estadísticas de los códigos guardados y limpieza de datos (lo usan el panel y el reparto
automático de fotos por segundo)."""
from __future__ import annotations

import json
import shutil
import sqlite3
import statistics
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

from . import diag
from .config import Config

HALF_LIFE_DAYS = 7.0  # un código de hace una semana cuenta la mitad que uno de hoy


def _connect(db: Path, write: bool = False) -> sqlite3.Connection:
    if write:
        return sqlite3.connect(db, timeout=10, isolation_level=None)
    return sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)


def _when(text: str | None) -> float | None:
    try:
        return datetime.fromisoformat(text).timestamp() if text else None
    except ValueError:
        return None


def _codes(db: Path) -> list[dict]:
    if not db.exists():
        return []
    try:
        con = _connect(db)
        rows = con.execute(
            "SELECT code, channel, source, trusted, COALESCE(confirmed_at, detected_at), latency_ms, sightings,"
            " folder FROM codes").fetchall()
        con.close()
    except sqlite3.Error:
        return []
    keys = ("codigo", "canal", "fuente", "fiable", "hora", "confirmacion_ms", "visto_otra_vez", "carpeta")
    out = [dict(zip(keys, r)) for r in rows]
    for r in out:
        r["ts"] = _when(r["hora"])
    return out


# --------------------------------------------------------------- estadísticas
def channel_scores(db: Path, now: float | None = None) -> dict[str, float]:
    """Puntuación de cada canal para repartir el rendimiento: cada código fiable suma 1 el
    día que sale y va valiendo menos con el tiempo (la mitad cada semana)."""
    now = now or time.time()
    scores: Counter[str] = Counter()
    for r in _codes(db):
        if r["fiable"] and r["ts"] and r["canal"]:
            scores[r["canal"]] += 0.5 ** (max(0.0, now - r["ts"]) / 86400 / HALF_LIFE_DAYS)
    return {ch: round(s, 3) for ch, s in scores.items()}


def summary(db: Path, now: float | None = None) -> dict:
    """Todo lo que enseña la pestaña de estadísticas del panel."""
    now = now or time.time()
    codes = _codes(db)
    scores = channel_scores(db, now)
    channels: dict[str, dict] = {}
    by_hour, by_source, by_day = [0] * 24, Counter(), Counter()
    for r in codes:
        ch = channels.setdefault(r["canal"] or "?", {
            "canal": r["canal"] or "?", "total": 0, "fiables": 0, "hoy": 0, "semana": 0,
            "por_fuente": Counter(), "ultimo": None, "_ms": []})
        ch["total"] += 1
        if not r["fiable"]:
            continue
        ch["fiables"] += 1
        ch["por_fuente"][r["fuente"] or "?"] += 1
        by_source[r["fuente"] or "?"] += 1
        if r["confirmacion_ms"] is not None and r["fuente"] == "pantalla":
            ch["_ms"].append(r["confirmacion_ms"])
        if r["ts"]:
            age = now - r["ts"]
            ch["hoy"] += age < 86400
            ch["semana"] += age < 7 * 86400
            if ch["ultimo"] is None or r["hora"] > ch["ultimo"]:
                ch["ultimo"] = r["hora"]
            local = datetime.fromtimestamp(r["ts"])
            by_hour[local.hour] += 1
            by_day[local.strftime("%Y-%m-%d")] += 1
    rows = []
    for ch in channels.values():
        ms = ch.pop("_ms")
        ch["confirmacion_ms"] = round(statistics.median(ms)) if ms else None
        ch["por_fuente"] = dict(ch["por_fuente"])
        ch["puntuacion"] = scores.get(ch["canal"], 0.0)
        rows.append(ch)
    rows.sort(key=lambda c: (-c["puntuacion"], -c["fiables"], c["canal"]))
    days = [datetime.fromtimestamp(now - d * 86400).strftime("%Y-%m-%d") for d in range(13, -1, -1)]
    return {
        "total": len(codes), "fiables": sum(1 for r in codes if r["fiable"]),
        "canales": rows, "por_hora": by_hour, "por_fuente": dict(by_source),
        "por_dia": [{"dia": d, "codigos": by_day.get(d, 0)} for d in days],
    }


# ------------------------------------------------------------ empezar de cero
def fresh_start_items(cfg: Config) -> list[Path]:
    """Lo que se aparta para empezar de cero: registros, códigos y sus capturas, diagnóstico y lo
    que se regenera solo. Se quedan la configuración y las zonas (con sus muestras)."""
    st = cfg.path(cfg.storage.db_path)
    data = st.parent
    items = [cfg.path("logs"), cfg.path(cfg.storage.codes_dir), cfg.path(cfg.storage.codes_jsonl),
             cfg.path(cfg.storage.codes_txt), diag.files_dir(cfg), data / "estado.json",
             cfg.path(cfg.storage.views_dir), cfg.path(cfg.storage.mod_log_dir), cfg.path(cfg.storage.chat_log_dir)]
    for db in (st, diag.db_path(cfg)):
        items += [db.with_name(db.name + s) for s in ("", "-wal", "-shm")]
    return [p for p in items if p.exists() and (p.is_file() or any(p.iterdir()))]


def fresh_start(cfg: Config, now: float | None = None) -> dict:
    """Mueve (no borra) todo lo de fresh_start_items a copias/empezar-de-cero-FECHA, con las mismas
    rutas, y deja las carpetas vacías. Con el programa o el panel abiertos falla: Windows no deja
    mover un archivo que otro programa tiene abierto."""
    items = fresh_start_items(cfg)
    stamp = datetime.fromtimestamp(now or time.time()).strftime("%Y-%m-%d-%H%M%S")
    dest = cfg.base_dir / "copias" / f"empezar-de-cero-{stamp}"
    moved, failed = [], []
    for p in items:
        try:
            rel = p.resolve().relative_to(cfg.base_dir.resolve())
        except ValueError:
            rel = Path(p.name)
        target = dest / rel
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if p.is_dir():
                target.mkdir(exist_ok=True)
                for child in list(p.iterdir()):
                    shutil.move(str(child), str(target / child.name))
            else:
                shutil.move(str(p), str(target))
            moved.append(str(rel))
        except OSError as e:
            failed.append(f"{rel}: {e}")
    return {"copia": str(dest), "movido": moved, "no_se_pudo": failed, "bytes": _size(dest)}


# -------------------------------------------------------------------- limpieza
def _size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    total = 0
    if path.is_dir():
        for f in path.rglob("*"):
            try:
                if f.is_file():
                    total += f.stat().st_size
            except OSError:
                pass
    return total


def usage(cfg: Config) -> dict:
    """Cuánto ocupa cada cosa en el disco (en bytes) y cuántos códigos hay."""
    st = cfg.storage
    db = cfg.path(st.db_path)
    codes = _codes(db)
    diag_db, diag_files = diag.db_path(cfg), diag.files_dir(cfg)
    return {
        "codigos": {"cantidad": len(codes), "bytes": _size(cfg.path(st.codes_dir)),
                    "no_fiables": sum(1 for r in codes if not r["fiable"]),
                    "mas_antiguo": min((r["hora"] for r in codes if r["hora"]), default=None)},
        "base_de_datos": {"bytes": sum(_size(db.with_name(db.name + s)) for s in ("", "-wal", "-shm"))
                          + _size(cfg.path(st.codes_jsonl)) + _size(cfg.path(st.codes_txt))},
        "muestras_y_vistas": {"bytes": _size(cfg.path(st.zones_dir)) + _size(cfg.path(st.views_dir))},
        "registros": {"bytes": _size(cfg.path("logs"))},
        "diagnostico": {"bytes": sum(_size(diag_db.with_name(diag_db.name + s)) for s in ("", "-wal", "-shm"))
                        + _size(diag_files), "dias": diag.KEEP_SAMPLES_DAYS},
        "canales_con_codigos": sorted({r["canal"] for r in codes if r["canal"]}),
    }


def _selected(cfg: Config, older_days: float | None, channel: str | None, untrusted_only: bool,
              now: float | None = None) -> list[dict]:
    now = now or time.time()
    out = []
    for r in _codes(cfg.path(cfg.storage.db_path)):
        if channel and r["canal"] != channel:
            continue
        if untrusted_only and r["fiable"]:
            continue
        if older_days and (r["ts"] is None or now - r["ts"] < older_days * 86400):
            continue
        out.append(r)
    return out


def cleanup(cfg: Config, *, older_days: float | None = None, channel: str | None = None,
            untrusted_only: bool = False, confirm: bool = False) -> dict:
    """Borra códigos (su ficha, sus capturas y su fila en la base de datos) según los filtros.
    Sin `confirm` no borra nada: solo dice cuántos serían y cuánto ocupan."""
    rows = _selected(cfg, older_days, channel, untrusted_only)
    root = cfg.path(cfg.storage.codes_dir).resolve()
    folders = []
    for r in rows:
        f = Path(r["carpeta"]).resolve() if r["carpeta"] else None
        if f is not None and root in f.parents and f.is_dir():  # solo carpetas de códigos, nunca otra cosa
            folders.append(f)
    out = {"codigos": len(rows), "bytes": sum(_size(f) for f in folders), "borrado": False}
    if not confirm or not rows:
        return out
    gone = {r["codigo"] for r in rows}
    for f in folders:
        shutil.rmtree(f, ignore_errors=True)
    for day in root.iterdir() if root.is_dir() else ():  # carpetas de días que se han quedado vacías
        try:
            if day.is_dir() and not any(day.iterdir()):
                day.rmdir()
        except OSError:
            pass
    con = _connect(cfg.path(cfg.storage.db_path), write=True)
    try:
        con.executemany("DELETE FROM codes WHERE code = ?", [(c,) for c in gone])
        con.executemany("DELETE FROM sightings WHERE code = ?", [(c,) for c in gone])
    finally:
        con.close()
    _drop_lines(cfg.path(cfg.storage.codes_jsonl), lambda line: _json_code(line) in gone)
    _drop_lines(cfg.path(cfg.storage.codes_txt), lambda line: (line.split(" | ") + ["", ""])[1] in gone)
    out["borrado"] = True
    return out


def _json_code(line: str) -> str | None:
    try:
        return json.loads(line).get("codigo")
    except ValueError:
        return None


def _drop_lines(path: Path, drop) -> None:
    """Quita de un archivo de texto las líneas de los códigos borrados."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    except OSError:
        return
    kept = [line for line in lines if not drop(line.rstrip("\r\n"))]
    if len(kept) != len(lines):
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text("".join(kept), encoding="utf-8")
        tmp.replace(path)


def clear_logs(cfg: Config, confirm: bool = False) -> dict:
    """Vacía los registros (logs/). Los que el programa tiene abiertos se dejan a cero; los
    antiguos (hunter.log.1...) se borran."""
    logs = cfg.path("logs")
    files = [f for f in logs.glob("*.log*") if f.is_file()] if logs.is_dir() else []
    out = {"archivos": len(files), "bytes": sum(_size(f) for f in files), "borrado": False}
    if not confirm:
        return out
    for f in files:
        try:
            if f.suffix == ".log":
                with open(f, "r+b") as fh:  # abierto por el programa: se vacía sin borrarlo
                    fh.truncate(0)
            else:
                f.unlink()
        except OSError:
            pass
    out["borrado"] = True
    return out
