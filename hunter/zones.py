"""Lo que hace falta para elegir en el panel la zona de la pantalla que se mira en cada canal:

- muestras: la foto del directo de los primeros códigos de cada canal, con el sitio exacto
  donde estaba el código (data/zonas/<canal>/). Sirven para ver dónde los pone ese streamer.
- vistas: la última foto de cada directo (data/vistas/<canal>.jpg). Se queda guardada
  cuando el canal se va offline, así que la zona se puede dibujar en cualquier momento."""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from pathlib import Path

import cv2
import numpy as np

from .config import Config, clean_zone
from .util import iso

log = logging.getLogger("zones")
MAX_SAMPLES = 5
SAMPLE_W = 1280  # ancho de las muestras (de sobra para dibujar una zona)
VIEW_W = 960     # ancho de las vistas del panel


def _dir(cfg: Config, ch: str) -> Path:
    return cfg.path(cfg.storage.zones_dir) / ch


def _write(path: Path, data: bytes) -> None:
    """Escribe de golpe, para que el panel nunca lea una foto o una lista a medias."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _jpg(frame: np.ndarray, width: int, quality: int) -> bytes | None:
    h, w = frame.shape[:2]
    if w > width:
        frame = cv2.resize(frame, (width, round(h * width / w)), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, quality])
    return buf.tobytes() if ok else None


# ------------------------------------------------------------------ muestras
def read_samples(cfg: Config, ch: str) -> list[dict] | None:
    """Las muestras guardadas de un canal, o None si aún no se ha creado su lista."""
    try:
        return json.loads((_dir(cfg, ch) / "muestras.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _save_samples(cfg: Config, ch: str, samples: list[dict]) -> None:
    _write(_dir(cfg, ch) / "muestras.json", json.dumps(samples, ensure_ascii=False, indent=1).encode("utf-8"))


def add_sample(cfg: Config, ch: str, frame: np.ndarray | None, box, code: str, when: float) -> bool:
    """Guarda la foto de uno de los primeros códigos de un canal (hasta MAX_SAMPLES)."""
    if frame is None or not box:
        return False
    samples = read_samples(cfg, ch) or []
    if len(samples) >= MAX_SAMPLES or any(s.get("codigo") == code for s in samples):
        return False
    data = _jpg(frame, SAMPLE_W, 85)
    if data is None:
        return False
    used = {s.get("archivo") for s in samples}
    name = next(f"muestra_{i}.jpg" for i in range(1, MAX_SAMPLES + 2) if f"muestra_{i}.jpg" not in used)
    H, W = frame.shape[:2]
    x, y, w, h = (float(v) for v in box)
    _write(_dir(cfg, ch) / name, data)
    samples.append({"archivo": name, "codigo": code, "hora": iso(when),
                    "caja": [round(x / W, 4), round(y / H, 4), round(w / W, 4), round(h / H, 4)]})
    _save_samples(cfg, ch, samples)
    return True


def samples(cfg: Config, ch: str) -> list[dict]:
    """Muestras de un canal. La primera vez, si el canal ya tenía códigos guardados de antes
    de que existieran las muestras, se sacan de las capturas de sus fichas."""
    found = read_samples(cfg, ch)
    if found is not None:
        return found
    found = []
    db = cfg.path(cfg.storage.db_path)
    rows = []
    if db.exists():
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
            rows = con.execute(
                "SELECT code, confirmed_at, folder, details FROM codes WHERE channel = ? AND trusted = 1"
                " AND source IN ('pantalla', 'qr') ORDER BY id LIMIT 30", (ch,)).fetchall()
            con.close()
        except sqlite3.Error:
            rows = []
    for code, when, folder, details in rows:
        if len(found) >= MAX_SAMPLES:
            break
        try:
            screen = json.loads(details or "{}").get("pantalla") or {}
            box = (screen.get("lectura") or {}).get("caja_x_y_ancho_alto")
            W, H = (int(v) for v in (screen.get("foto") or {}).get("tamano", "").split("x"))
            img = cv2.imdecode(np.frombuffer((Path(folder) / "captura.jpg").read_bytes(), np.uint8), cv2.IMREAD_COLOR)
            data = _jpg(img, SAMPLE_W, 85) if img is not None and box else None
        except (OSError, ValueError, TypeError):
            continue
        if data is None:
            continue
        name = f"muestra_{len(found) + 1}.jpg"
        _write(_dir(cfg, ch) / name, data)
        x, y, w, h = box
        found.append({"archivo": name, "codigo": code, "hora": when,
                      "caja": [round(x / W, 4), round(y / H, 4), round(w / W, 4), round(h / H, 4)]})
    _save_samples(cfg, ch, found)
    return found


def clear_samples(cfg: Config, ch: str) -> None:
    """Borra las muestras de un canal: los próximos códigos volverán a guardarse como muestra."""
    for s in read_samples(cfg, ch) or []:
        try:
            (_dir(cfg, ch) / s["archivo"]).unlink()
        except (OSError, KeyError):
            pass
    _save_samples(cfg, ch, [])


def sample_file(cfg: Config, ch: str, name: str) -> Path | None:
    """Ruta de una muestra, solo si está en la lista de ese canal (nada de rutas raras)."""
    if any(s.get("archivo") == name for s in read_samples(cfg, ch) or []):
        return _dir(cfg, ch) / name
    return None


def suggested_zone(found: list[dict]) -> list[float]:
    """Zona que cubre todos los sitios donde han salido códigos, con margen alrededor:
    el código puede moverse un poco y la letra necesita aire para leerse bien."""
    boxes = [s["caja"] for s in found if s.get("caja")]
    if not boxes:
        return []
    x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
    x1, y1 = max(b[0] + b[2] for b in boxes), max(b[1] + b[3] for b in boxes)
    # El margen sale del tamaño de un código (el mediano), no de lo separados que estén entre sí
    wide, tall = sorted(b[2] for b in boxes)[len(boxes) // 2], sorted(b[3] for b in boxes)[len(boxes) // 2]
    mx, my = max(0.05, wide * 0.4), max(0.06, tall * 1.5)
    try:
        return clean_zone([x0 - mx, y0 - my, x1 + mx, y1 + my])
    except ValueError:
        return []


# -------------------------------------------------------------------- vistas
def view_path(cfg: Config, ch: str) -> Path:
    return cfg.path(cfg.storage.views_dir) / f"{ch}.jpg"


def save_view(cfg: Config, ch: str, frame: np.ndarray) -> None:
    """Guarda la foto más reciente del directo de un canal para verla en el panel."""
    data = _jpg(frame, VIEW_W, 78)
    if data is not None:
        try:
            _write(view_path(cfg, ch), data)
        except OSError:
            pass  # el panel la estaba leyendo justo ahora: ya saldrá la siguiente
