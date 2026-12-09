"""Zonas, prioridades, reparto de fotos por segundo, estadísticas y limpieza."""
import json
import time
from dataclasses import replace

import numpy as np
import pytest

from hunter import stats, zones
from hunter.app import plan_channels
from hunter.config import clean_zone, load_config, save_channels, set_options
from hunter.ocr import Read
from hunter.panel import Panel
from hunter.scanner import ScreenScanner, zone_rect
from hunter.sink import CodeSink


def write(tmp_path, text: str):
    p = tmp_path / "config.toml"
    p.write_text(text, encoding="utf-8")
    return p


def config(tmp_path, text: str):
    return load_config(write(tmp_path, text))


# --------------------------------------------------------------------- zonas
def test_zona_en_el_config_y_al_guardar(tmp_path):
    p = write(tmp_path, 'channels = [{ name = "a1", zone = [0.5, 0, 1, 0.4] }, "b2"]\n')
    cfg = load_config(p)
    assert cfg.channel("a1").zone == [0.5, 0.0, 1.0, 0.4] and cfg.channel("b2").zone == []
    save_channels(p, [replace(cfg.channel("a1"), chat=False), "b2"])
    assert '{ name = "a1", chat = false, zone = [0.5, 0, 1, 0.4] }' in p.read_text(encoding="utf-8")
    assert load_config(p).channel("a1").zone == [0.5, 0.0, 1.0, 0.4]


def test_zonas_que_no_valen():
    assert clean_zone([0, 0, 1, 1]) == [] and clean_zone(None) == []
    assert clean_zone([-0.2, 0.1, 1.4, 0.5]) == [0.0, 0.1, 1.0, 0.5]     # lo que se sale, se recorta
    for bad in ([0.5, 0.5, 0.52, 0.9], [0.9, 0, 0.1, 1], [0, 0, 1], "arriba", [0, 0, True, 1]):
        with pytest.raises(ValueError):
            clean_zone(bad)


def test_zona_a_pixeles():
    assert zone_rect([], 1920, 1080) is None
    assert zone_rect([0.5, 0.0, 1.0, 0.5], 1920, 1080) == (960, 0, 1920, 540)
    x0, y0, x1, y1 = zone_rect([0.99, 0.99, 1.0, 1.0], 1920, 1080)     # nunca queda en nada
    assert x1 - x0 >= 32 and y1 - y0 >= 32 and x1 <= 1920 and y1 <= 1080


class FakeStream:
    def __init__(self, frame):
        self.frame, self.seq = frame, 1

    def latest(self):
        return self.frame, self.seq, time.time()

    def info(self):
        return {"estado": "en directo"}


class FakeOcr:
    """Lee un código en (20, 10) de lo que le den y apunta el tamaño de la imagen recibida."""
    provider = "prueba"

    def __init__(self):
        self.seen = []

    def timed_scan(self, frame, ref_h=None):
        self.seen.append((frame.shape[1], frame.shape[0], ref_h))
        return [Read("7KQ2-MX4P-9RTB", 0.99, "7KQ2-MX4P-9RTB", (20, 10, 200, 30), "ocr")], 1.0


class Reports:
    def __init__(self):
        self.items = []

    def report(self, **kw):
        self.items.append(kw)


def test_el_escaner_solo_mira_la_zona_y_devuelve_la_caja_en_la_pantalla_entera(tmp_path):
    cfg = config(tmp_path, 'channels = ["a1"]\n[screen]\nmin_reads = 1\n')
    ocr, out = FakeOcr(), Reports()
    scanner = ScreenScanner({}, lambda: ocr, 1, cfg.screen, out)
    stream = FakeStream(np.zeros((1080, 1920, 3), np.uint8))
    scanner.add("a1", stream)
    scanner.set_zone("a1", [0.5, 0.25, 1.0, 0.75])
    scanner._process(ocr, "a1", *stream.latest())
    assert ocr.seen == [(960, 540, 1080)]                       # solo la zona, y sabe el alto de la pantalla
    assert out.items[0]["box"] == (980, 280, 200, 30)           # 20+960, 10+270
    assert out.items[0]["frame"].shape == (1080, 1920, 3)       # la captura sigue siendo la pantalla entera
    assert out.items[0]["details"]["pantalla"]["foto"]["zona_analizada"] == [0.5, 0.25, 1.0, 0.75]
    scanner.set_zone("a1", None)
    scanner.remove("a1")
    assert scanner._pick() is None                              # quitado: ya no se mira


def test_muestras_de_los_primeros_codigos_y_zona_sugerida(tmp_path):
    cfg = config(tmp_path, 'channels = ["a1"]\n')
    frame = np.zeros((1080, 1920, 3), np.uint8)
    for i in range(7):
        added = zones.add_sample(cfg, "a1", frame, (1400 + i * 10, 60, 300, 40), f"AAAA-BBBB-CCC{i}", time.time())
        assert added == (i < zones.MAX_SAMPLES)
    assert not zones.add_sample(cfg, "a1", frame, None, "ZZZZ-ZZZZ-ZZZ1", time.time())  # sin sitio no sirve
    found = zones.samples(cfg, "a1")
    assert len(found) == 5 and all(zones.sample_file(cfg, "a1", s["archivo"]).is_file() for s in found)
    assert zones.sample_file(cfg, "a1", "..\\..\\config.toml") is None
    x0, y0, x1, y1 = zones.suggested_zone(found)
    for s in found:                                             # todos los códigos caben dentro, con margen
        bx, by, bw, bh = s["caja"]
        assert x0 < bx and y0 < by and bx + bw < x1 and by + bh < y1
    assert (x1 - x0) * (y1 - y0) < 0.25                         # y es bastante menos que la pantalla
    zones.clear_samples(cfg, "a1")
    assert zones.samples(cfg, "a1") == [] and zones.suggested_zone([]) == []


def test_la_vista_del_directo_se_guarda_para_el_panel(tmp_path):
    cfg = config(tmp_path, 'channels = ["a1"]\n')
    zones.save_view(cfg, "a1", np.full((1080, 1920, 3), 90, np.uint8))
    assert zones.view_path(cfg, "a1").stat().st_size > 1000
    panel = Panel(cfg.source, 8765)
    assert panel.image(["vista", "a1.jpg"]).is_file()
    assert panel.image(["vista", "..", "config.toml"]) is None and panel.image(["codigo", "NOPE", "zoom.jpg"]) is None
    assert panel.state()["canales"][0]["vista_ts"] is not None


# ---------------------------------------------------------- prioridades y huecos
def test_huecos_de_video_por_prioridad(tmp_path):
    cfg = config(tmp_path, 'channels = ["uno", "dos", "tres", { name = "chat", screen = false }]\n[screen]\nmax_videos = 2\n')
    run = lambda live: {ch: d["run"] for ch, d in plan_channels(cfg, live).items()}  # noqa: E731
    assert run({}) == {"uno": True, "dos": True, "tres": False}                      # al arrancar: los dos primeros
    assert run({"uno": False, "dos": True, "tres": True}) == {"uno": True, "dos": True, "tres": True}
    # «uno» está offline: no ocupa hueco (solo comprueba si vuelve) y su sitio lo usa «tres»
    assert run({"uno": True, "dos": True, "tres": True}) == {"uno": True, "dos": True, "tres": False}
    assert run({"uno": True, "dos": False, "tres": False}) == {"uno": True, "dos": True, "tres": True}
    assert "chat" not in plan_channels(cfg, {})                                       # sin vídeo, no entra en el plan


def test_sin_limite_se_miran_todos_y_el_plan_lleva_calidad_fotos_y_zona(tmp_path):
    cfg = config(tmp_path, 'channels = ["uno", { name = "dos", quality = "720p60,best", zone = [0, 0, 0.5, 0.5] }]\n')
    plan = plan_channels(cfg, {"uno": True, "dos": True})
    assert plan["uno"] == {"run": True, "quality": "1080p60,1080p,best", "fps": 10.0, "zone": [], "xbox": False,
                           "min_reads": 2}
    assert plan["dos"] == {"run": True, "quality": "720p60,best", "fps": 10.0, "zone": [0.0, 0.0, 0.5, 0.5],
                           "xbox": False, "min_reads": 2}


def test_mas_fotos_a_los_canales_que_dan_codigos(tmp_path):
    names = ", ".join(f'"canal{i}"' for i in range(10))
    cfg = config(tmp_path, f"channels = [{names}]\n")
    assert set(cfg.plan_fps().values()) == {6.0}                                      # sin historial: a partes iguales
    fps = cfg.plan_fps({"canal3": 5.0, "canal7": 0.4})
    assert fps["canal3"] > fps["canal7"] > fps["canal0"] >= 3                         # más códigos, más fotos
    assert sum(fps.values()) <= 66                                                    # sin pasarse del presupuesto
    two = config(tmp_path, 'channels = ["a1", "b2"]\n')
    assert two.plan_fps({"a1": 3.0}) == {"a1": 15.0, "b2": 10.0}                      # con sitio de sobra, el bueno sube a 15
    fixed = config(tmp_path, 'channels = [{ name = "a1", fps = 4 }, "b2"]\n[screen]\nauto_boost = false\n')
    assert fixed.plan_fps({"b2": 9.0}) == {"a1": 4.0, "b2": 10.0}                     # lo puesto a mano manda


def test_los_procesos_de_lectura_salen_de_las_fotos_que_hay_que_analizar(tmp_path, monkeypatch):
    from hunter.app import plan_screen

    monkeypatch.setattr("os.cpu_count", lambda: 32)

    def procs(n, extra="", scores=None):
        names = ", ".join(f'"canal{i}"' for i in range(n))
        return plan_screen(config(tmp_path, f"channels = [{names}]\n{extra}"), scores)[0]

    assert [procs(n) for n in (1, 2, 3, 6, 12, 20)] == [1, 1, 2, 3, 3, 3]   # 10, 20, 30, 60, 60 y 60 fotos/s
    assert procs(2, scores={"canal0": 3.0}) == 2                             # 15 + 10 fotos/s ya no caben en uno
    assert procs(12, "[screen]\nmax_videos = 2\n") == 1                      # solo se miran 2 a la vez
    assert procs(6, "[screen]\nprocesses = 1\n") == 1                        # lo puesto a mano manda
    monkeypatch.setattr("os.cpu_count", lambda: 8)
    assert procs(6) == 1                                                     # en un PC pequeño, lo que dé


def arrive(lag, start: float, seconds: float, speed: float = 1.0) -> float:
    """Llegan fotos durante `seconds` de reloj; con speed 0.8 el vídeo llega al 80 % de velocidad."""
    step, t = 1 / (lag.fps * speed), start
    while t < start + seconds:
        lag.frame(t)
        t += step
    return t


def stream_of(tmp_path, extra: str = ""):
    from hunter.stream import ChannelStream

    cfg = config(tmp_path, f'channels = ["a1"]\n[screen]\nfps_per_channel = 10\n{extra}')
    st = ChannelStream("a1", cfg.screen_for("a1"), "ffmpeg", tmp_path)
    st.state = "en directo"
    return st


def test_un_canal_que_se_queda_atras_se_reconecta_solo(tmp_path):
    st = stream_of(tmp_path)                      # límite de fábrica: 3 s
    t = arrive(st.lag, 1000.0, 20)
    assert st.maybe_resync(t) is None             # va al día: no se toca
    t = arrive(st.lag, t, 8, speed=0.8)           # empieza a llegar despacio: 1,6 s de retraso
    assert st.maybe_resync(t) is None             # todavía por debajo del límite
    t = arrive(st.lag, t, 30, speed=0.8)          # ya son más de 7 s
    assert st.maybe_resync(t) is None             # acaba de pasarse: puede ser pasajero, se espera
    t = arrive(st.lag, t, 9, speed=0.8)           # 9 s después sigue igual de mal (o peor)
    late = st.maybe_resync(t)
    assert late >= 3 and st.resyncs == 1 and st._resync   # se corta para volver a entrar por el directo
    t = arrive(st.lag, t, 20, speed=0.8)
    assert st.maybe_resync(t) is None             # como mucho una vez por minuto
    t = arrive(st.lag, t, 45, speed=0.8)
    assert st.maybe_resync(t) >= 3 and st.resyncs == 2
    st.lag.reset()                                # al reconectar se empieza a contar de cero
    assert st.maybe_resync(arrive(st.lag, t + 200, 10)) is None


def test_un_corte_corto_se_recupera_solo_sin_reconectar(tmp_path):
    st = stream_of(tmp_path)
    t = arrive(st.lag, 0.0, 20)
    t += 5                                        # 5 s sin llegar nada
    assert st.maybe_resync(t) is None
    for _ in range(4):                            # al volver llega lo pendiente a toda velocidad
        t = arrive(st.lag, t, 0.25, speed=8)
        assert st.maybe_resync(t) is None         # aunque durante un momento marque retraso
    t = arrive(st.lag, t, 20)                     # y ya va al día otra vez
    assert st.lag.behind(t) < 1 and st.maybe_resync(t) is None and st.resyncs == 0


def test_cerrar_una_conexion_no_borra_los_procesos_de_la_siguiente(tmp_path):
    class Proc:
        def __init__(self):
            self.killed = False

        def poll(self):
            return 0 if self.killed else None

        def kill(self):
            self.killed = True

        def wait(self, timeout=None):
            st._procs = [new]                     # mientras se espera al viejo, el otro hilo ya ha reconectado

    st, old, new = stream_of(tmp_path), Proc(), Proc()
    st._procs = [old]
    st._kill()
    assert old.killed and st._procs == [new]      # los de la conexión nueva siguen apuntados...
    st._kill()
    assert new.killed                             # ...y se pueden cerrar cuando toque


def test_no_se_reconecta_si_esta_apagado_ni_si_no_hay_directo(tmp_path):
    off = stream_of(tmp_path, "max_lag_s = 0\n")
    t = arrive(off.lag, 0.0, 40, speed=0.5)
    assert off.maybe_resync(t) is None and off.maybe_resync(t + 30) is None and off.resyncs == 0
    st = stream_of(tmp_path)
    t = arrive(st.lag, 0.0, 40, speed=0.5)
    st.state = "offline"
    assert st.maybe_resync(t) is None and st.maybe_resync(t + 30) is None
    with pytest.raises(ValueError, match="max_lag_s"):
        stream_of(tmp_path, "max_lag_s = -1\n")


def test_una_pausa_de_anuncios_no_es_retraso(tmp_path):
    st = stream_of(tmp_path)
    t = arrive(st.lag, 0.0, 10)
    st._on_streamlink_line("[plugins.twitch][info] Detected advertisement break of 30 seconds")
    st._on_streamlink_line("[stream.hls][info] Filtering out segments and pausing stream output")
    assert st.ads_since and st.ad_seconds == 30 and st.ad_breaks == 1 and st.info()["en_anuncios"]
    assert st.behind() == 0.0 and st.maybe_resync(t + 40) is None    # 40 s sin vídeo, pero por anuncios
    st._on_streamlink_line("[stream.hls][info] Resuming stream output")
    assert st.ads_since is None and st.ad_seconds == 0
    assert st.maybe_resync(arrive(st.lag, t + 41, 10)) is None       # vuelve el vídeo: se cuenta de cero
    pre = stream_of(tmp_path)
    pre._on_streamlink_line("[plugins.twitch][info] Waiting for pre-roll ads to finish, be patient")
    assert pre.ads_since and pre.ad_breaks == 1                       # también los anuncios al entrar


def test_el_panel_ordena_por_prioridad_y_guarda_la_zona(tmp_path):
    p = write(tmp_path, 'channels = ["a1", "b2", "c3"]\n')
    panel = Panel(p, 8765)
    panel.change_channel("mover", "c3", {"hacia": "arriba"})
    panel.change_channel("mover", "a1", {"hacia": "ultimo"})
    assert load_config(p).channels == ["c3", "b2", "a1"]
    panel.change_channel("ajustar", "b2", {"zona": [0.6, 0.0, 1.0, 0.3]})
    assert load_config(p).channel("b2").zone == [0.6, 0.0, 1.0, 0.3]
    assert panel.zone_info("b2")["zona"] == [0.6, 0.0, 1.0, 0.3] and panel.zone_info("b2")["muestras"] == []
    panel.change_channel("ajustar", "b2", {"zona": None})
    assert 'channels = ["c3", "b2", "a1"]' in p.read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        panel.change_channel("ajustar", "b2", {"zona": [0.5, 0.5, 0.51, 0.51]})


def test_ajustes_desde_el_panel_sin_perder_comentarios(tmp_path):
    p = write(tmp_path, '# arriba\nchannels = ["a1"]\n\n[alert]\n# comentario\nbeep = true\n\n[storage]\ndb_path = "data/codes.db"\n')
    panel = Panel(p, 8765)
    panel.settings({"portapapeles": False, "pitido": False, "max_videos": 2, "calidad": "720p"})
    cfg, text = load_config(p), p.read_text(encoding="utf-8")
    assert (cfg.alert.copy_to_clipboard, cfg.alert.beep) == (False, False)
    assert (cfg.screen.max_videos, cfg.screen.quality) == (2, "720p60,720p,best")
    assert "# arriba" in text and "# comentario" in text and cfg.storage.db_path == "data/codes.db"
    for bad in ({"pitido": "si"}, {"max_videos": -1}, {"max_videos": True}, {"calidad": "8k"}, {}):
        with pytest.raises(ValueError):
            panel.settings(bad)
    set_options(p, "alert", {"beep": True})
    assert load_config(p).alert.beep is True and text.count("[alert]") == p.read_text(encoding="utf-8").count("[alert]")


# ------------------------------------------------------- estadísticas y limpieza
def filled(tmp_path):
    cfg = config(tmp_path, 'channels = ["a1", "b2"]\n[alert]\nenabled = false\n')
    sink = CodeSink(cfg)
    now = time.time()
    frame = np.zeros((360, 640, 3), np.uint8)
    for i, (ch, src, trusted, age_days) in enumerate([
            ("a1", "pantalla", True, 0), ("a1", "pantalla", True, 1), ("a1", "chat", True, 20),
            ("b2", "pantalla", True, 40), ("b2", "chat", False, 0)]):
        sink.report(code=f"AAAA-BBBB-CCC{i}", channel=ch, source=src, author=None if src == "pantalla" else "x [viewer]",
                    trusted=trusted, confidence=1.0, raw="x", seen_at=now, frame=frame if src == "pantalla" else None,
                    box=(10, 10, 100, 20) if src == "pantalla" else None)
        when = stats.datetime.fromtimestamp(now - age_days * 86400).astimezone().isoformat(timespec="milliseconds")
        sink.db.execute("UPDATE codes SET confirmed_at = ?, detected_at = ? WHERE code = ?", (when, when, f"AAAA-BBBB-CCC{i}"))
    sink.db.close()
    return cfg


def test_estadisticas_y_puntuacion(tmp_path):
    cfg = filled(tmp_path)
    db = cfg.path(cfg.storage.db_path)
    scores = stats.channel_scores(db)
    assert scores["a1"] > 1.9 > scores["b2"] > 0                          # recientes cuentan más; el no fiable, nada
    s = stats.summary(db)
    a1, b2 = s["canales"]
    assert (s["total"], s["fiables"]) == (5, 4) and a1["canal"] == "a1"
    assert (a1["hoy"], a1["semana"], a1["fiables"]) == (1, 2, 3) and a1["por_fuente"] == {"pantalla": 2, "chat": 1}
    assert (b2["total"], b2["fiables"], b2["semana"]) == (2, 1, 0)
    assert sum(s["por_hora"]) == 4 and len(s["por_dia"]) == 14 and s["por_fuente"] == {"pantalla": 3, "chat": 1}


def test_limpieza_avisa_antes_y_solo_borra_lo_pedido(tmp_path):
    cfg = filled(tmp_path)
    before = stats.usage(cfg)
    assert before["codigos"]["cantidad"] == 5 and before["codigos"]["no_fiables"] == 1 and before["codigos"]["bytes"] > 0
    preview = stats.cleanup(cfg, older_days=10)
    assert (preview["codigos"], preview["borrado"]) == (2, False) and stats.usage(cfg)["codigos"]["cantidad"] == 5
    done = stats.cleanup(cfg, older_days=10, confirm=True)
    assert done["borrado"] and stats.usage(cfg)["codigos"]["cantidad"] == 3
    left = [json.loads(line)["codigo"] for line in cfg.path(cfg.storage.codes_jsonl).read_text(encoding="utf-8").splitlines()]
    assert left == ["AAAA-BBBB-CCC0", "AAAA-BBBB-CCC1", "AAAA-BBBB-CCC4"]
    assert "AAAA-BBBB-CCC2" not in cfg.path(cfg.storage.codes_txt).read_text(encoding="utf-8")
    assert stats.cleanup(cfg, untrusted_only=True, confirm=True)["codigos"] == 1
    assert stats.cleanup(cfg, channel="b2", confirm=True)["codigos"] == 0
    assert stats.cleanup(cfg, confirm=True)["codigos"] == 2 and stats.usage(cfg)["codigos"]["cantidad"] == 0
    assert not any(cfg.path(cfg.storage.codes_dir).iterdir())            # ni carpetas vacías


def test_el_panel_limpia_y_vacia_registros(tmp_path):
    cfg = filled(tmp_path)
    panel = Panel(cfg.source, 8765)
    (cfg.path("logs") / "hunter.log").write_text("linea\n" * 100, encoding="utf-8")
    (cfg.path("logs") / "hunter.log.1").write_text("vieja\n" * 100, encoding="utf-8")
    assert panel.clean({"tipo": "codigos", "canal": "b2"}) == {"codigos": 2, "bytes": panel.clean({"tipo": "codigos", "canal": "b2"})["bytes"], "borrado": False}
    assert panel.clean({"tipo": "codigos", "canal": "b2", "confirmar": True})["borrado"] is True
    assert [c["nombre"] for c in panel.state()["canales"] if c["codigos"]] == ["a1"]
    assert panel.clean({"tipo": "registros"})["archivos"] >= 2
    panel.clean({"tipo": "registros", "confirmar": True})
    assert (cfg.path("logs") / "hunter.log").stat().st_size == 0 and not (cfg.path("logs") / "hunter.log.1").exists()
    with pytest.raises(ValueError):
        panel.clean({"tipo": "todo"})
