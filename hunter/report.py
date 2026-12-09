"""Lo que enseña la pestaña Diagnóstico: resumen de un periodo, línea de tiempo de cada canal,
eventos, «¿qué pasaba a tal hora?» y el informe en un .zip para mandarlo."""
from __future__ import annotations

import json
import sqlite3
import statistics
import time
import zipfile
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from . import diag

GAP_S = 2.5 * diag.SAMPLE_EVERY_S  # sin muestras durante más de esto: el programa estaba apagado
LIVE = ("video", "tarde", "anuncios", "espera", "sin_video", "conectando")
NEAR_MISS = ("lectura_sin_confirmar", "lectura_dudosa")
CATEGORY_NAMES = {
    "video": "analizando el vídeo", "tarde": "analizando, pero con retraso", "anuncios": "en anuncios (sin vídeo)",
    "espera": "en directo, en espera de hueco", "sin_video": "en directo, pero sin vídeo",
    "conectando": "conectando", "offline": "offline", "solo_chat": "solo chat", "apagado": "programa apagado",
    "pausado": "en pausa",
}


def _connect(path: Path) -> sqlite3.Connection | None:
    if not path.exists():
        return None
    try:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3)
    except sqlite3.Error:
        return None


def _loads(text):
    try:
        return json.loads(text) if text else {}
    except ValueError:
        return {}


def category(c: dict) -> str:
    """En qué situación estaba un canal según una muestra."""
    if c.get("pausado"):
        return "pausado"
    if not c.get("mira_video"):
        return "solo_chat"
    st, live = c.get("estado"), c.get("en_directo_segun_twitch")
    if st == "en espera":
        return "espera" if live else "offline"
    if c.get("en_anuncios"):
        return "anuncios"
    if st == "en directo":
        return "tarde" if (c.get("retraso_s") or 0) >= 1.5 else "video"
    if live is False:
        return "offline"
    if st == "reconectando":
        return "conectando"     # tenía vídeo y se cortó: está volviendo a entrar
    if st in ("iniciando", None):
        # Entrando por primera vez (o su proceso de pantalla aún no dice nada). Solo cuenta como
        # tiempo en directo perdido si Twitch ya ha dicho que emite: recién añadido, un canal
        # offline pasaba un instante por aquí y salía con «cobertura 0 %»
        return "conectando" if live else "offline"
    return "sin_video" if live else "offline"  # Twitch dice que emite, pero el programa lo da por offline


# --------------------------------------------------------------------------- #
# Lectura de la base de datos
# --------------------------------------------------------------------------- #
def samples(cfg, since: float, until: float) -> dict[str, list[tuple[float, dict]]]:
    con = _connect(diag.db_path(cfg))
    if con is None:
        return {}
    try:
        rows = con.execute("SELECT ts, ambito, datos FROM muestras WHERE ts >= ? AND ts <= ? ORDER BY ts",
                           (since - GAP_S, until)).fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        con.close()
    out: dict[str, list] = defaultdict(list)
    for ts, scope, data in rows:
        out[scope].append((ts, _loads(data)))
    return out


def events(cfg, since: float, until: float, *, level: str = "todo", channel: str | None = None,
           text: str | None = None, kinds: tuple[str, ...] | None = None, limit: int = 400) -> list[dict]:
    con = _connect(diag.db_path(cfg))
    if con is None:
        return []
    where, args = ["ts >= ?", "ts <= ?"], [since, until]
    if level == "errores":
        where.append("nivel IN ('error', 'grave')")
    elif level == "avisos":
        where.append("nivel IN ('aviso', 'error', 'grave')")
    if channel:
        where.append("canal = ?")
        args.append(channel)
    if text:
        where.append("(mensaje LIKE ? OR detalles LIKE ?)")
        args += [f"%{text}%"] * 2
    if kinds:
        where.append(f"tipo IN ({','.join('?' for _ in kinds)})")
        args += list(kinds)
    try:
        rows = con.execute(
            f"SELECT id, ts, sesion, proceso, nivel, componente, canal, tipo, mensaje, detalles FROM eventos"
            f" WHERE {' AND '.join(where)} ORDER BY ts DESC, id DESC LIMIT ?", args + [limit]).fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        con.close()
    keys = ("id", "ts", "sesion", "proceso", "nivel", "componente", "canal", "tipo", "mensaje", "detalles")
    out = []
    for r in rows:
        e = dict(zip(keys, r))
        e["detalles"] = _loads(e["detalles"])
        e["hora"] = diag.iso(e["ts"])
        out.append(e)
    return out


def _codes(cfg, since: float, until: float) -> list[dict]:
    con = _connect(cfg.path(cfg.storage.db_path))
    if con is None:
        return []
    try:
        rows = con.execute("SELECT code, channel, source, trusted, COALESCE(confirmed_at, detected_at), latency_ms,"
                           " status FROM codes").fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        con.close()
    out = []
    for code, ch, src, trusted, when, lat, status in rows:
        try:
            ts = datetime.fromisoformat(when).timestamp() if when else None
        except ValueError:
            ts = None
        if ts is not None and since <= ts <= until:
            out.append({"codigo": code, "canal": ch, "fuente": src, "fiable": bool(trusted), "ts": ts,
                        "hora": when, "confirmacion_ms": lat, "estado": status})
    return sorted(out, key=lambda c: c["ts"])


# --------------------------------------------------------------------------- #
# Línea de tiempo y resumen
# --------------------------------------------------------------------------- #
def _spans(rows: list[tuple[float, dict]], since: float, until: float, key) -> list[tuple[float, float, str, dict]]:
    """Convierte muestras sueltas en tramos (desde, hasta, categoría). Donde no hay muestras,
    el programa estaba apagado."""
    out: list[tuple[float, float, str, dict]] = []
    cursor = since
    for i, (ts, data) in enumerate(rows):
        nxt = rows[i + 1][0] if i + 1 < len(rows) else None
        start = max(ts, since)
        end = min(nxt if nxt is not None and nxt - ts <= GAP_S else ts + diag.SAMPLE_EVERY_S, until)
        if end <= since or start >= until:
            continue
        if start - cursor > 1:
            out.append((cursor, start, "apagado", {}))
        out.append((start, end, key(data), data))
        cursor = end
    if until - cursor > 1:
        out.append((cursor, min(until, time.time()), "apagado", {}))
    return [s for s in out if s[1] > s[0]]


def timeline(cfg, since: float, until: float, rows: dict | None = None) -> dict:
    rows = rows if rows is not None else samples(cfg, since, until)
    chans = {}
    for scope, items in rows.items():
        if scope == "sistema":
            continue
        merged: list[list] = []
        for start, end, cat, _ in _spans(items, since, until, category):
            if merged and merged[-1][2] == cat and abs(merged[-1][1] - start) < 1:
                merged[-1][1] = end
            else:
                merged.append([start, end, cat])
        chans[scope] = [{"desde": round(a, 1), "hasta": round(b, 1), "estado": c} for a, b, c in merged]
    order = list(cfg.channels) + sorted(c for c in chans if c not in cfg.channels)
    on = []
    for start, end, cat, _ in _spans(rows.get("sistema", []), since, until, lambda d: "encendido"):
        if on and on[-1][2] == cat and abs(on[-1][1] - start) < 1:
            on[-1][1] = end
        else:
            on.append([start, end, cat])
    return {"desde": since, "hasta": min(until, time.time()), "nombres": CATEGORY_NAMES,
            "programa": [{"desde": round(a, 1), "hasta": round(b, 1), "estado": c} for a, b, c in on],
            "canales": [{"canal": ch, "tramos": chans[ch]} for ch in order if ch in chans]}


def _system_summary(items: list[tuple[float, dict]]) -> dict:
    def stat(key):
        vals = [d[key] for _, d in items if isinstance(d.get(key), (int, float))]
        return {"media": round(statistics.fmean(vals), 1), "maximo": round(max(vals), 1)} if vals else None

    mem = [(ts, d.get("memoria_mb_principal")) for ts, d in items if d.get("memoria_mb_principal")]
    out = {k: stat(k) for k in ("cpu_pct", "gpu_pct", "ram_pct", "red_mbps", "gpu_temp")}
    disk = [d["disco_libre_gb"] for _, d in items if d.get("disco_libre_gb") is not None]
    out["disco_libre_min_gb"] = min(disk) if disk else None
    out["memoria_programa_mb"] = {"inicio": mem[0][1], "final": mem[-1][1], "maximo": max(m for _, m in mem)} if mem else None
    out["red"] = next((f"{d['red_tipo']} {d.get('red_enlace_mbps', '?')} Mbps" for _, d in reversed(items)
                       if d.get("red_tipo")), None)
    out["con_bateria"] = any(d.get("con_bateria") for _, d in items)
    return out


def series(items: list[tuple[float, dict]], keys=("cpu_pct", "gpu_pct", "ram_pct", "red_mbps"), points: int = 360) -> dict:
    """Gráficas del PC: como mucho `points` puntos (el máximo de cada trozo, para no esconder picos)."""
    if not items:
        return {"ts": [], **{k: [] for k in keys}}
    step = max(1, len(items) // points)
    out: dict = {"ts": [], **{k: [] for k in keys}}
    for i in range(0, len(items), step):
        chunk = items[i : i + step]
        out["ts"].append(round(chunk[0][0], 1))
        for k in keys:
            vals = [d[k] for _, d in chunk if isinstance(d.get(k), (int, float))]
            out[k].append(max(vals) if vals else None)
    return out


def sessions(cfg, since: float, until: float) -> list[dict]:
    evs = events(cfg, since - 86400, until, kinds=("sesion_inicio", "sesion_fin", "programa_caido", "sesion_cortada"),
                 limit=2000)
    by: dict[str, dict] = {}
    for e in sorted(evs, key=lambda e: e["ts"]):
        sid = (e["detalles"] or {}).get("sesion") or e["sesion"]  # las caídas las apunta otro (el panel)
        if not sid:
            continue
        s = by.setdefault(sid, {"sesion": sid, "inicio": None, "fin": None, "como_acabo": None})
        if e["tipo"] == "sesion_inicio":
            s["inicio"] = e["ts"]
        elif e["tipo"] == "sesion_fin":
            s["fin"], s["como_acabo"] = e["ts"], e["mensaje"]
        elif s["fin"] is None or e["tipo"] in ("programa_caido", "sesion_cortada"):
            s["fin"] = s["fin"] or e["detalles"].get("ultimo_signo_de_vida_ts") or e["ts"]
            s["como_acabo"] = e["mensaje"]
    out = []
    for s in by.values():
        if s["inicio"] is None or (s["fin"] or until) < since or s["inicio"] > until:
            continue
        s["hora_inicio"], s["hora_fin"] = diag.iso(s["inicio"]), diag.iso(s["fin"])
        s["duracion_s"] = round((s["fin"] or time.time()) - s["inicio"])
        s["como_acabo"] = s["como_acabo"] or ("sigue en marcha" if s["fin"] is None else "?")
        out.append(s)
    return sorted(out, key=lambda s: s["inicio"], reverse=True)


def summary(cfg, since: float, until: float) -> dict:
    """Todo el resumen de un periodo: el programa, cada canal, el PC, los problemas y los errores."""
    rows = samples(cfg, since, until)
    evs = events(cfg, since, until, limit=50000)
    codes = _codes(cfg, since, until)
    per = defaultdict(lambda: {"tiempos": Counter(), "fps": [], "fps_ocr": [], "fps_pedidas": [], "retraso": [],
                               "mensajes_chat": 0})
    for scope, items in rows.items():
        if scope == "sistema":
            continue
        p = per[scope]
        for start, end, cat, data in _spans(items, since, until, category):
            dt = end - start
            secs = data.get("segundos")
            if isinstance(secs, dict) and secs and start >= since and end <= until:
                # Cada muestra trae cuánto tiempo pasó el canal en cada situación (medido cada 5 s):
                # más exacto que suponer que estuvo 30 s como en el momento de la muestra
                for k, v in secs.items():
                    if k in CATEGORY_NAMES and isinstance(v, (int, float)):
                        p["tiempos"][k] += v
            else:
                p["tiempos"][cat] += dt
            if cat in ("video", "tarde"):
                for k, dst in (("fotos_vistas_s", "fps"), ("fotos_s", "fps_ocr"), ("fotos_s_pedidas", "fps_pedidas"),
                               ("retraso_s", "retraso")):
                    if isinstance(data.get(k), (int, float)):
                        p[dst].append((data[k], dt))
            p["mensajes_chat"] += data.get("mensajes_chat") or 0
            p["a_golpes"] = p.get("a_golpes") or bool(data.get("a_golpes"))
    counts = defaultdict(Counter)
    for e in evs:
        ch, d = e["canal"], e["detalles"] or {}
        if not ch:
            continue
        if e["tipo"] in NEAR_MISS:
            counts[ch][e["tipo"]] += 1 + d.get("repeticiones_sin_apuntar", 0)
        elif e["tipo"] == "canal_estado" and d.get("ahora") == "reconectando":
            counts[ch]["reconexiones_por_retraso" if d.get("motivo") == "retraso" else "cortes"] += 1
        elif e["tipo"] == "anuncios":
            counts[ch]["pausas_de_anuncios"] += 1
        elif e["tipo"] == "problema":
            counts[ch]["problemas"] += 1
    wavg = lambda xs: round(sum(v * w for v, w in xs) / sum(w for _, w in xs), 1) if xs and sum(w for _, w in xs) else None  # noqa: E731
    channels = []
    for ch in list(cfg.channels) + sorted(c for c in per if c not in cfg.channels):
        if ch not in per and ch not in counts:
            continue
        p, t = per[ch], per[ch]["tiempos"]
        live = sum(t[c] for c in LIVE)
        video = t["video"] + t["tarde"]
        channels.append({
            "canal": ch,
            "en_directo_s": round(live), "analizando_s": round(video),
            # con menos de medio minuto en directo, un porcentaje no dice nada (y asusta sin motivo)
            "cobertura_pct": round(100 * video / live, 1) if live >= 30 else None,
            "tiempos_s": {k: round(v) for k, v in t.items() if v >= 1},
            "fotos_s": wavg(p["fps"]), "fotos_ocr_s": wavg(p["fps_ocr"]), "fotos_s_pedidas": wavg(p["fps_pedidas"]),
            "retraso_medio_s": wavg(p["retraso"]), "retraso_max_s": max((v for v, _ in p["retraso"]), default=None),
            "mensajes_chat": p["mensajes_chat"], "video_a_golpes": bool(p.get("a_golpes")),
            "codigos": sum(1 for c in codes if c["canal"] == ch and c["fiable"]),
            "codigos_no_fiables": sum(1 for c in codes if c["canal"] == ch and not c["fiable"]),
            **{k: counts[ch][k] for k in ("cortes", "reconexiones_por_retraso", "pausas_de_anuncios",
                                          "lectura_sin_confirmar", "lectura_dudosa", "problemas")},
        })
    levels = Counter(e["nivel"] for e in evs)
    grouped: dict[tuple, dict] = {}
    for e in evs:
        if e["nivel"] not in ("aviso", "error", "grave") or e["tipo"] in NEAR_MISS:
            continue
        k = (e["nivel"], e["componente"], (e["mensaje"] or "")[:110])
        g = grouped.setdefault(k, {"nivel": e["nivel"], "componente": e["componente"], "mensaje": k[2], "veces": 0,
                                   "primera": e["ts"], "ultima": e["ts"], "id": e["id"]})
        g["veces"] += 1 + (e["detalles"] or {}).get("repeticiones_sin_apuntar", 0)
        g["primera"], g["ultima"] = min(g["primera"], e["ts"]), max(g["ultima"], e["ts"])
    rank = {"grave": 0, "error": 1, "aviso": 2}
    top = sorted(grouped.values(), key=lambda g: (rank[g["nivel"]], -g["veces"]))[:40]
    problems: dict[str, dict] = {}
    for e in sorted(evs, key=lambda e: e["ts"]):
        if e["tipo"] not in ("problema", "problema_resuelto"):
            continue
        key = (e["detalles"] or {}).get("clave") or e["mensaje"]
        p = problems.setdefault(key, {"clave": key, "mensaje": e["mensaje"], "nivel": e["nivel"], "canal": e["canal"],
                                      "veces": 0, "duracion_s": 0.0, "abierto_desde": None})
        if e["tipo"] == "problema":
            p.update({"mensaje": e["mensaje"], "nivel": e["nivel"]})
            p["veces"] += 1
            p["abierto_desde"] = e["ts"]
        else:
            p["duracion_s"] += (e["detalles"] or {}).get("duracion_s") or 0
            p["abierto_desde"] = None
    for p in problems.values():
        if p["abierto_desde"]:  # sin resolver dentro del periodo
            p["duracion_s"] += min(until, time.time()) - p["abierto_desde"]
        p["duracion_s"] = round(p["duracion_s"])
        p.pop("abierto_desde")
    system = rows.get("sistema", [])
    on = sum(b - a for a, b, cat, _d in _spans(system, since, until, lambda d: "on") if cat == "on")
    sess = sessions(cfg, since, until)
    return {
        "desde": since, "hasta": min(until, time.time()), "hora_desde": diag.iso(since), "hora_hasta": diag.iso(until),
        "encendido_s": round(on),
        "sesiones": sess,
        "caidas": sum(1 for e in evs if e["tipo"] in ("programa_caido", "sesion_cortada", "proceso_caido")),
        "eventos_por_nivel": dict(levels),
        "codigos": {"fiables": sum(1 for c in codes if c["fiable"]), "no_fiables": sum(1 for c in codes if not c["fiable"]),
                    "confirmacion_mediana_ms": round(statistics.median(ms)) if (ms := [c["confirmacion_ms"] for c in codes
                                                                                      if c["fuente"] != "chat" and c["confirmacion_ms"] is not None]) else None},
        "casi_codigos": sum(counts[c][k] for c in counts for k in NEAR_MISS),
        "canales": channels,
        "pc": _system_summary(system),
        "graficas_pc": series(system),
        "problemas": sorted(problems.values(), key=lambda p: -p["duracion_s"]),
        "errores_frecuentes": top,
        "marcas": [e for e in evs if e["tipo"] == "marca"],
    }


# --------------------------------------------------------------------------- #
# ¿Qué pasaba a tal hora?
# --------------------------------------------------------------------------- #
def moment(cfg, ts: float, before_s: float = 180, after_s: float = 60) -> dict:
    """Cómo estaba cada canal y el PC en ese momento, y lo que pasó alrededor."""
    rows = samples(cfg, ts - 90, ts + 90)
    near = {}
    for scope, items in rows.items():
        best = min(items, key=lambda x: abs(x[0] - ts), default=None)
        if best and abs(best[0] - ts) <= GAP_S:
            data = dict(best[1])
            if scope != "sistema":
                data["situacion"] = CATEGORY_NAMES[category(data)]
            near[scope] = {"hora": diag.iso(best[0]), "segundos_de_diferencia": round(best[0] - ts), **data}
    evs = sorted(events(cfg, ts - before_s, ts + after_s, limit=500), key=lambda e: e["ts"])
    probs: dict[str, dict] = {}
    for e in events(cfg, ts - 86400, ts, kinds=("problema", "problema_resuelto"), limit=5000)[::-1]:
        key = (e["detalles"] or {}).get("clave") or e["mensaje"]
        if e["tipo"] == "problema":
            probs[key] = {"mensaje": e["mensaje"], "nivel": e["nivel"], "desde": e["hora"]}
        else:
            probs.pop(key, None)
    return {
        "hora": diag.iso(ts),
        "programa_encendido": "sistema" in near,
        "pc": near.pop("sistema", None),
        "canales": [{"canal": ch, **near[ch]} for ch in list(cfg.channels) + sorted(set(near) - set(cfg.channels)) if ch in near],
        "problemas_activos": list(probs.values()),
        "eventos": evs,
        "codigos": _codes(cfg, ts - 300, ts + 300),
    }


# --------------------------------------------------------------------------- #
# Informe en .zip
# --------------------------------------------------------------------------- #
def _fmt_s(s) -> str:
    s = int(s or 0)
    return f"{s // 3600} h {s % 3600 // 60:02d} min" if s >= 3600 else f"{s // 60} min {s % 60:02d} s"


def summary_text(s: dict) -> str:
    """El resumen en texto, para leerlo sin abrir el panel."""
    L = [f"INFORME DE PSN HUNTER  {s['hora_desde'][:16]}  ->  {s['hora_hasta'][:16]}", "",
         f"Encendido: {_fmt_s(s['encendido_s'])}   Caídas: {s['caidas']}   "
         f"Códigos: {s['codigos']['fiables']} fiables, {s['codigos']['no_fiables']} no fiables   "
         f"Lecturas que casi eran código: {s['casi_codigos']}",
         "Eventos: " + ", ".join(f"{n} {k}" for k, n in sorted(s["eventos_por_nivel"].items())), "", "SESIONES"]
    for x in s["sesiones"]:
        L.append(f"  {(x['hora_inicio'] or '')[:19]}  {_fmt_s(x['duracion_s']):>13}  {x['como_acabo']}")
    L += ["", "CANALES (cobertura = tiempo analizando su vídeo / tiempo que estuvo en directo)"]
    for c in s["canales"]:
        cov = f"{c['cobertura_pct']:5.1f} %" if c["cobertura_pct"] is not None else "    -  "
        L.append(f"  {c['canal']:<20} directo {_fmt_s(c['en_directo_s']):>13}  cobertura {cov}  "
                 f"fotos/s {c['fotos_s'] or '-'} de {c['fotos_s_pedidas'] or '-'}  retraso máx {c['retraso_max_s'] or 0} s  "
                 f"cortes {c['cortes']}  por retraso {c['reconexiones_por_retraso']}  anuncios {c['pausas_de_anuncios']}  "
                 f"códigos {c['codigos']}  casi {c['lectura_sin_confirmar'] + c['lectura_dudosa']}")
        lost = {k: v for k, v in c["tiempos_s"].items() if k in ("sin_video", "anuncios", "espera", "tarde")}
        if lost:
            L.append("      " + ", ".join(f"{CATEGORY_NAMES[k]}: {_fmt_s(v)}" for k, v in lost.items()))
    L += ["", "PROBLEMAS (por tiempo total)"]
    for p in s["problemas"][:30]:
        L.append(f"  [{p['nivel']}] {_fmt_s(p['duracion_s']):>13}  x{p['veces']}  {p['mensaje']}")
    L += ["", "ERRORES Y AVISOS MÁS REPETIDOS"]
    for g in s["errores_frecuentes"][:30]:
        L.append(f"  [{g['nivel']}] x{g['veces']}  {g['componente'] or '-'}: {g['mensaje']}")
    pc = s["pc"]
    L += ["", "PC"] + [f"  {k}: {v}" for k, v in pc.items() if v is not None]
    if s["marcas"]:
        L += ["", "MARCAS"] + [f"  {(m['hora'] or '')[:19]}  {m['mensaje']}" for m in s["marcas"]]
    return "\n".join(L) + "\n"


def export(cfg, since: float, until: float, checks: dict | None = None, max_log_mb: float = 60) -> Path:
    """Crea data/diagnostico/informes/informe-<fecha>.zip con todo lo que hace falta para
    entender qué pasó en ese periodo (para revisarlo tú o mandárselo a quien te ayude)."""
    out_dir = diag.files_dir(cfg) / "informes"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"informe-{datetime.now():%Y%m%d-%H%M%S}.zip"
    s = summary(cfg, since, until)
    evs = sorted(events(cfg, since, until, limit=200000), key=lambda e: e["ts"])
    rows = samples(cfg, since, until)
    dumps = lambda o: json.dumps(o, ensure_ascii=False, default=str)  # noqa: E731
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("LEEME.txt", "resumen.txt: lo más importante en texto.\nresumen.json: lo mismo, completo.\n"
                                "eventos.jsonl: todo lo que pasó, una línea por evento (con las trazas de error).\n"
                                "muestras.jsonl: cada 30 s, cómo iba cada canal y el PC.\n"
                                "linea_de_tiempo.json: en qué situación estuvo cada canal en cada momento.\n"
                                "logs/: los registros del programa. casi/: fotos de lecturas sin confirmar.\n")
        z.writestr("resumen.txt", summary_text(s))
        z.writestr("resumen.json", dumps(s))
        z.writestr("eventos.jsonl", "".join(dumps(e) + "\n" for e in evs))
        z.writestr("muestras.jsonl", "".join(dumps({"ts": ts, "hora": diag.iso(ts), "ambito": scope, **d}) + "\n"
                                             for scope, items in rows.items() for ts, d in items))
        z.writestr("linea_de_tiempo.json", dumps(timeline(cfg, since, until, rows)))
        if checks:
            z.writestr("comprobacion.json", dumps(checks))
        for name in ("estado.json", "panel.json"):
            p = cfg.path(cfg.storage.db_path).parent / name
            if p.exists():
                z.write(p, name)
        if cfg.source and Path(cfg.source).exists():
            z.write(cfg.source, "config.toml")
        logs = cfg.path("logs")
        budget = max_log_mb * 1e6
        for f in sorted(logs.glob("*.log*"), key=lambda f: f.stat().st_mtime, reverse=True) if logs.is_dir() else []:
            size = f.stat().st_size
            if f.stat().st_mtime < since - 3600 or size > budget:
                continue
            budget -= size
            z.write(f, f"logs/{f.name}")
        images = 0
        for e in evs:
            img = (e["detalles"] or {}).get("foto")
            f = diag.files_dir(cfg) / img if img else None
            if f and f.is_file() and images < 200:
                z.write(f, img)
                images += 1
    return path
