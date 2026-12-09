"""Diagnóstico: eventos, captura de errores, problemas, resumen de un periodo e informe."""
import json
import logging
import queue
import time
import zipfile

import numpy as np
import pytest

from hunter import diag, health, report
from hunter.config import load_config
from hunter.ocr import Read
from hunter.scanner import ScreenScanner
from hunter.sink import CodeSink
from hunter.voting import MAX_READS, Voter


@pytest.fixture
def cfg(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('channels = ["uno", "dos"]\n[alert]\nenabled = false\nbeep = false\n', encoding="utf-8")
    c = load_config(p)
    diag._recent.clear()
    diag.init_local(diag.db_path(c), "prueba", session="s1")
    yield c
    j = diag.journal()
    if j:
        j.close()
    diag._backend = None


def rows(cfg, sql="SELECT tipo, nivel, canal, mensaje, detalles FROM eventos ORDER BY id"):
    return diag.journal().db.execute(sql).fetchall()


# ------------------------------------------------------------------ cierre de la ventana
def test_aviso_de_cierre_de_ventana():
    import ctypes

    seen = []
    assert diag.on_console_close(seen.append)
    handler = diag._console_handlers.pop()
    try:
        assert not handler(0) and not handler(1)  # Ctrl+C y Ctrl+Pausa no son un cierre
        assert seen == []
        assert handler(2) and handler(6)
        assert seen == ["se cerró la ventana", "Windows se apagó o se reinició"]
        diag.on_console_close(lambda reason: 1 / 0)  # un fallo al apuntar no puede romper el cierre
        assert diag._console_handlers[-1](2)
    finally:
        k32 = ctypes.windll.kernel32
        k32.SetConsoleCtrlHandler(handler, False)
        k32.SetConsoleCtrlHandler(diag._console_handlers.pop(), False)


# ------------------------------------------------------------------ eventos
def test_eventos_y_repeticiones(cfg):
    for _ in range(5):
        diag.event("prueba", "[uno] lo mismo otra vez", level="aviso")
    diag.event("prueba", "otra cosa", ts=time.time() + 61)
    diag.event("prueba", "[uno] lo mismo otra vez", ts=time.time() + 62)  # ya pasó el minuto: se apunta con la cuenta
    got = rows(cfg)
    assert [r[3] for r in got] == ["[uno] lo mismo otra vez", "otra cosa", "[uno] lo mismo otra vez"]
    assert got[0][2] == "uno" and got[0][1] == "aviso"           # el canal sale del «[canal]» del mensaje
    assert json.loads(got[2][4])["repeticiones_sin_apuntar"] == 4


def test_los_avisos_y_errores_del_log_se_apuntan_con_su_traza(cfg, tmp_path):
    handler = diag.JournalHandler()
    lg = logging.getLogger("prueba_diag")
    lg.addHandler(handler)
    try:
        lg.info("esto no")
        lg.warning("[dos] el vídeo va tarde")
        try:
            1 / 0
        except ZeroDivisionError:
            lg.exception("falló algo")
        lg.warning("no apuntar", extra={"diag": False})
    finally:
        lg.removeHandler(handler)
    got = rows(cfg)
    assert [(r[0], r[1], r[2]) for r in got] == [("registro", "aviso", "dos"), ("registro", "error", None)]
    assert "ZeroDivisionError" in json.loads(got[1][4])["traza"]


def test_en_un_proceso_de_pantalla_van_por_la_cola(tmp_path):
    q = queue.Queue()
    diag._recent.clear()
    diag.init_remote(q, "pantalla-1", session="s9")
    try:
        diag.event("canal_estado", "[uno] offline → en directo", details={"ahora": "en directo"})
        msg = q.get_nowait()
        assert msg["_tipo"] == "evento" and msg["proceso"] == "pantalla-1" and msg["sesion"] == "s9"
        assert msg["canal"] == "uno" and json.loads(msg["detalles"]) == {"ahora": "en directo"}
    finally:
        diag._backend = None


def test_codigos_de_salida_y_fallos_de_python(tmp_path):
    assert "access violation" in diag.explain_exit(3221225477)
    assert diag.explain_exit(-1073741819).split(" ", 1)[1] == diag.explain_exit(3221225477).split(" ", 1)[1]
    assert "otro Code Hunter" in diag.explain_exit(diag.EXIT_ALREADY_RUNNING)
    f = diag.crash_file(tmp_path, "pantalla-1")
    f.write_text("\n=== pantalla-1 pid 1 arrancado x ===\nFatal Python error: Segmentation fault\n"
                 "\n=== pantalla-1 pid 2 arrancado y ===\nWindows fatal exception: access violation\nThread 0x1\n",
                 encoding="utf-8")
    assert diag.crash_report(tmp_path, "pantalla-1") == "Windows fatal exception: access violation\nThread 0x1"
    f.write_text(f.read_text(encoding="utf-8") + "\n=== pantalla-1 pid 3 arrancado z ===\n", encoding="utf-8")
    assert diag.crash_report(tmp_path, "pantalla-1") is None    # el último arrancó y no ha muerto


# ------------------------------------------------------------------ problemas
def test_un_problema_cuenta_si_dura_y_se_resuelve_con_su_duracion():
    got = []
    hl = health.Health(emit=lambda kind, msg, **kw: got.append((kind, msg, kw)))
    chat_off = {"chat": {"mensaje": "Chat caído", "nivel": "error", "tras_s": 20}}
    hl.update(chat_off, now=100)
    hl.update({}, now=105)                      # un tropiezo de 5 s: no cuenta
    hl.update(chat_off, now=110)
    hl.update(chat_off, now=125)
    assert got == []
    hl.update(chat_off, now=131)                # 21 s seguidos: ahora sí
    assert got[0][0] == "problema" and hl.list(now=140)[0]["segundos"] == 30
    hl.update({}, now=200)
    hl.update({}, now=205)                      # aún no lleva 10 s resuelto
    assert len(got) == 1
    hl.update({}, now=211)
    assert got[1][0] == "problema_resuelto" and got[1][2]["details"]["duracion_s"] == 90 and not hl.active


def test_que_cuenta_como_problema():
    found = health.find_problems(
        channels={
            "uno": {"mira_video": True, "estado": "reconectando", "en_directo_segun_twitch": True},
            "dos": {"mira_video": True, "estado": "en directo", "retraso_s": 5.0, "fotos_vistas_s": 2.0, "fotos_s_pedidas": 10},
            "tres": {"mira_video": True, "estado": "en espera", "en_directo_segun_twitch": True},   # espera: es lo previsto
            "cuatro": {"mira_video": True, "estado": "offline", "en_directo_segun_twitch": False},
            "cinco": {"mira_video": True, "en_directo_segun_twitch": True},   # su proceso no dice nada de él
        },
        chat={"activado": True, "conectado": False},
        procs=[{"numero": 1, "vivo": False}, {"numero": 2, "vivo": True, "ultimo_estado_ts": 900, "reinicios_10min": 3}],
        system={"disco_libre_gb": 1.5, "con_bateria": True, "bateria_pct": 80}, max_lag_s=3, ocr_on_cpu=True, now=1000)
    assert set(found) == {"chat", "proceso:1", "proceso_mudo:2", "reinicios:2", "ocr_cpu", "sin_video:uno",
                          "sin_video:cinco", "retraso:dos", "lento:dos", "disco", "bateria"}
    assert found["disco"]["nivel"] == "error" and found["sin_video:uno"]["canal"] == "uno"
    # Vídeo a golpes (canal sin baja latencia): pocas fotos analizadas, pero no es que el PC no dé abasto
    bursty = {"mira_video": True, "estado": "en directo", "fotos_vistas_s": 2.0, "fotos_s_pedidas": 10,
              "a_golpes": True, "hueco_max_s": 2.0}
    assert not health.find_problems(channels={"x": bursty}, chat={}, procs=[], system={}, max_lag_s=3,
                                    ocr_on_cpu=False, now=1000)


# ------------------------------------------------------------------ votación y escáner
def test_la_votacion_no_crece_sin_limite_y_avisa_de_lo_que_no_confirma():
    v = Voter(min_reads=2, window_s=5)
    assert v.add("7KQ2-MX4P-9RTB", 0.9, 0, ctx="foto1") is None
    assert v.add("7KQ2-MX4P-9RTB", 0.95, 1, ctx="foto2") == "7KQ2-MX4P-9RTB"
    for t in range(2, 500):                     # sigue en pantalla mucho rato
        v.add("7KQ2-MX4P-9RTB", 0.9, t * 0.01 + 2)
    c = v._clusters[0]
    assert len(c.reads) == MAX_READS and c.total_reads == 500 and c.best_ctx == "foto2"
    assert v.add("ABCD-1234-EFGH", 0.7, 20, ctx="casi") is None      # visto una vez y desaparece
    v.has_pending(30)
    dropped = v.take_dropped()
    assert [d.consensus()[0] for d in dropped] == ["ABCD1234EFGH"] and dropped[0].best_ctx == "casi"
    assert v.take_dropped() == []               # el confirmado no cuenta como «casi»


class FakeStream:
    def __init__(self):
        self.seq = 0

    def latest(self):
        self.seq += 1
        return np.zeros((720, 1280, 3), np.uint8), self.seq, time.time()

    def info(self):
        return {}


class Reports:
    def __init__(self):
        self.items = []

    def report(self, **kw):
        self.items.append(kw)


def test_un_qr_en_pantalla_se_manda_una_vez_y_lo_dudoso_se_apunta(cfg, tmp_path):
    class Ocr:
        reads = [Read("7KQ2-MX4P-9RTB", 1.0, "7KQ2-MX4P-9RTB", (10, 10, 50, 50), "qr"),
                 Read("ABCD-1234-EFGH", 0.31, "ABCD-1234-EFGH", (100, 100, 300, 40), "dudosa")]

        def timed_scan(self, frame, ref_h=None):
            return list(self.reads), 1.0

    ocr, out = Ocr(), Reports()
    scanner = ScreenScanner({}, lambda: ocr, 1, cfg.screen, out, ocr_info={"confianza_minima": 0.5},
                            diag_dir=diag.files_dir(cfg))
    stream = FakeStream()
    scanner.add("uno", stream)
    for _ in range(5):
        scanner._process(ocr, "uno", *stream.latest())
    assert len(out.items) == 1 and out.items[0]["source"] == "qr"      # antes: uno por foto
    got = [r for r in rows(cfg) if r[0] == "lectura_dudosa"]
    assert len(got) == 1 and json.loads(got[0][4])["confianza"] == 0.31
    assert (diag.files_dir(cfg) / json.loads(got[0][4])["foto"]).is_file()


def test_lectura_sin_confirmar_con_su_foto(cfg):
    scanner = ScreenScanner({}, lambda: None, 1, cfg.screen, Reports(), diag_dir=diag.files_dir(cfg))
    v = Voter(min_reads=2, window_s=1)
    v.add("ABCD-1234-EFGH", 0.8, 0, "ABCD-1234-EFGH", ctx=np.full((60, 200, 3), 200, np.uint8))
    v.has_pending(5)
    scanner._near_miss("uno", v.take_dropped()[0])
    (kind, level, ch, msg, det), = rows(cfg)
    det = json.loads(det)
    assert (kind, level, ch) == ("lectura_sin_confirmar", "aviso", "uno") and "solo se leyó 1 vez" in msg
    assert (diag.files_dir(cfg) / det["foto"]).is_file()


# ------------------------------------------------------------------ entrega sin esperar a la foto
def test_el_codigo_se_entrega_antes_de_tener_la_foto(cfg):
    sink = CodeSink(cfg)
    assert sink.report(code="7KQ2-MX4P-9RTB", channel="uno", source="pantalla", author=None, trusted=True,
                       confidence=0.9, raw="7KQ2-MX4P-9RTB", seen_at=time.time(), box=(100, 100, 300, 40),
                       photo_pending=True)
    rec, _ = sink.details("7KQ2-MX4P-9RTB")
    assert isinstance(rec["capturas"], str)                                   # aún no hay foto
    assert sink.attach_frame("7KQ2-MX4P-9RTB", np.zeros((720, 1280, 3), np.uint8))
    rec, _ = sink.details("7KQ2-MX4P-9RTB")
    assert set(rec["capturas"]) == {"completa", "zoom"} and rec["muestra_para_la_zona"] is True
    assert not sink.attach_frame("7KQ2-MX4P-9RTB", np.zeros((10, 10, 3), np.uint8))  # solo una vez
    assert any(r[0] == "codigo" for r in rows(cfg))
    sink.close()


# ------------------------------------------------------------------ resumen e informe
def test_resumen_cobertura_linea_de_tiempo_y_momento(cfg):
    t0 = time.time() - 3600
    s = diag.SAMPLE_EVERY_S
    for i in range(40):                         # 20 min: «uno» se analiza la mitad, la otra mitad sin vídeo
        uno = {"mira_video": True, "en_directo_segun_twitch": True,
               "estado": "en directo" if i < 20 else "offline", "fotos_vistas_s": 9.5, "fotos_s_pedidas": 10}
        dos = {"mira_video": True, "en_directo_segun_twitch": False, "estado": "offline"}
        diag.sample([("uno", uno), ("dos", dos), ("sistema", {"cpu_pct": 30 + i, "ram_pct": 50})], ts=t0 + i * s)
    diag.event("problema", "[uno] Twitch dice que está en directo pero no llega su vídeo", level="error",
               details={"clave": "sin_video:uno"}, ts=t0 + 20 * s)
    diag.event("problema_resuelto", "Resuelto", details={"clave": "sin_video:uno", "duracion_s": 600}, ts=t0 + 40 * s)
    out = report.summary(cfg, t0 - 10, t0 + 40 * s)
    uno = next(c for c in out["canales"] if c["canal"] == "uno")
    assert 49 < uno["cobertura_pct"] < 51 and uno["fotos_s"] == 9.5
    assert next(c for c in out["canales"] if c["canal"] == "dos")["cobertura_pct"] is None   # nunca en directo
    assert out["problemas"][0]["duracion_s"] == 600 and 1150 < out["encendido_s"] < 1250
    tl = report.timeline(cfg, t0, t0 + 40 * s)
    assert [x["estado"] for x in tl["canales"][0]["tramos"]] == ["video", "sin_video"]
    m = report.moment(cfg, t0 + 30 * s)
    assert m["programa_encendido"] and m["canales"][0]["situacion"] == "en directo, pero sin vídeo"
    assert m["problemas_activos"][0]["mensaje"].startswith("[uno]")
    assert "COBERTURA" not in report.summary_text(out) and "cobertura" in report.summary_text(out)
    # Con los segundos medidos cada 5 s, cuentan esos y no la foto fija de cada muestra
    diag.sample([("tres", {"mira_video": True, "en_directo_segun_twitch": True, "estado": "en directo",
                           "segundos": {"conectando": 8, "video": 22}})], ts=t0 + 50 * s)
    diag.sample([("tres", {"mira_video": True, "en_directo_segun_twitch": True, "estado": "en directo",
                           "segundos": {"video": 30}})], ts=t0 + 51 * s)
    tres = next(c for c in report.summary(cfg, t0 + 50 * s, t0 + 52 * s)["canales"] if c["canal"] == "tres")
    assert tres["tiempos_s"] == {"conectando": 8, "video": 52} and tres["cobertura_pct"] == 86.7
    assert report.category({"mira_video": True, "estado": "reconectando", "en_directo_segun_twitch": True}) == "conectando"
    assert report.category({"mira_video": True, "estado": "iniciando", "en_directo_segun_twitch": False}) == "offline"
    # Recién añadido y sin saber aún si emite: no cuenta como tiempo en directo perdido
    assert report.category({"mira_video": True, "estado": "iniciando"}) == "offline"
    assert report.category({"mira_video": True}) == "offline"
    assert report.category({"mira_video": True, "en_directo_segun_twitch": True}) == "conectando"
    assert report.category({"mira_video": True, "estado": "reconectando"}) == "conectando"
    # Un instante «en directo» (1 s al añadir el canal) no da un porcentaje de cobertura
    diag.sample([("cuatro", {"mira_video": True, "estado": "offline", "segundos": {"conectando": 1, "offline": 29}})],
                ts=t0 + 60 * s)
    cuatro = next(c for c in report.summary(cfg, t0 + 60 * s, t0 + 61 * s)["canales"] if c["canal"] == "cuatro")
    assert cuatro["cobertura_pct"] is None and cuatro["en_directo_s"] == 1


def test_el_informe_lleva_todo(cfg):
    (cfg.path("logs")).mkdir(parents=True, exist_ok=True)
    (cfg.path("logs") / "hunter.log").write_text("hola\n", encoding="utf-8")
    diag.event("marca", "Marcado por ti: aquí salió uno", level="aviso")
    path = report.export(cfg, time.time() - 3600, time.time() + 1, checks={"resumen": {"ok": 1}})
    names = zipfile.ZipFile(path).namelist()
    for n in ("resumen.txt", "resumen.json", "eventos.jsonl", "muestras.jsonl", "linea_de_tiempo.json",
              "comprobacion.json", "config.toml", "logs/hunter.log"):
        assert n in names
    assert "aquí salió uno" in zipfile.ZipFile(path).read("resumen.txt").decode("utf-8")


# ------------------------------------------------------------------ varios
def test_el_config_dice_que_opcion_tiene_un_tipo_que_no_vale(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('channels = ["uno"]\n[screen]\nmin_reads = "2"\n', encoding="utf-8")
    with pytest.raises(ValueError, match=r"\[screen\] min_reads tiene que ser un número entero"):
        load_config(p)
    p.write_text('channels = ["uno"]\n[screen]\nvote_window_s = 15\n[chat]\ntrusted = ["vip", 3]\n', encoding="utf-8")
    with pytest.raises(ValueError, match=r"\[chat\] trusted"):
        load_config(p)
    p.write_text('channels = ["uno"]\n[screen]\nvote_window_s = 15\n', encoding="utf-8")
    assert isinstance(load_config(p).screen.vote_window_s, float)


def test_solo_un_programa_vigilando_por_carpeta():
    from hunter.util import single_instance

    name = f"Local\\CodeHunter-prueba-{time.time_ns()}"
    first = single_instance(name)
    assert first is not None and single_instance(name) is None


def test_lectura_del_pc(tmp_path):
    probe = diag.SystemProbe(tmp_path)
    probe.read(gpu=False)
    sum(i * i for i in range(2_000_000))      # que pase algo de tiempo de CPU entre las dos lecturas
    time.sleep(0.3)
    d = probe.read({"yo": __import__("os").getpid()}, gpu=False)
    assert 0 <= d["cpu_pct"] <= 100 and d["ram_pct"] > 0 and d["disco_libre_gb"] > 0 and d["memoria_mb_yo"] > 0
