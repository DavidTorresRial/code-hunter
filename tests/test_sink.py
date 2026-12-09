import json
from pathlib import Path

import numpy as np
import time

T0 = time.time() - 5

from hunter.config import load_config
from hunter.sink import CodeSink


class FakeMetadata:
    def get(self, channel):
        return {"en_directo": True, "titulo": "SORTEO 20€", "categoria": "Just Chatting", "emision_id": "123"}


def make_sink(tmp_path, alert=True):
    p = tmp_path / "config.toml"
    # Aviso "activado" pero sin portapapeles ni pitido: no toca nada del PC
    p.write_text(
        'channels = ["canal"]\n[alert]\n'
        f'enabled = {"true" if alert else "false"}\ncopy_to_clipboard = false\nbeep = false\n',
        encoding="utf-8",
    )
    cfg = load_config(p)
    ctx = [{"hora": "x", "usuario": "Streamer", "texto": "va el código!"}]
    return CodeSink(cfg, metadata=FakeMetadata(), chat_context=lambda ch: ctx), cfg


def test_ficha_completa_de_un_codigo_del_chat(tmp_path):
    sink, cfg = make_sink(tmp_path)
    chat = {"usuario": "ModGuay", "mensaje_id": "abc", "texto": "ABCD-1234-EFGH",
            "_enviado_ts": T0, "_recibido_ts": T0 + 0.4}
    assert sink.report(
        code="ABCD-1234-EFGH", channel="canal", source="chat", author="ModGuay [moderator]",
        trusted=True, confidence=1.0, raw="ABCD-1234-EFGH", seen_at=T0 + 0.4,
        details={"chat": chat, "instancia": {"proceso": "MainProcess", "pid": 1}},
    )
    rec, sights = sink.details("ABCD-1234-EFGH")
    assert rec["estado"] == "avisado"
    assert rec["directo"]["categoria"] == "Just Chatting"
    assert rec["retrasos_ms"]["twitch_hasta_recibirlo"] == 400
    assert rec["retrasos_ms"]["confirmado_hasta_entregado"] is not None
    assert rec["chat"]["mensaje_id"] == "abc" and "_enviado_ts" not in rec["chat"]
    assert rec["contexto_chat_anterior"][0]["texto"] == "va el código!"
    assert rec["instancia_que_lo_detecto"]["proceso"] == "MainProcess"
    assert rec["instancia_que_lo_guardo"]["pid"] > 0
    assert rec["horas"]["enviado_por_twitch"] and rec["horas"]["confirmado"]
    assert (Path(rec["carpeta"]) / "ficha.json").exists()
    assert sights == []

    # El mismo código en otro canal: no es nuevo, se apunta como "visto otra vez"
    assert not sink.report(
        code="ABCD-1234-EFGH", channel="otro", source="chat", author="x", trusted=True,
        confidence=1.0, raw="ABCD-1234-EFGH", seen_at=T0 + 1,
    )
    rec, sights = sink.details("ABCD-1234-EFGH")
    assert len(sights) == 1 and sights[0]["canal"] == "otro"
    ficha = json.loads((Path(rec["carpeta"]) / "ficha.json").read_text(encoding="utf-8"))
    assert len(ficha["visto_otra_vez"]) == 1
    eventos = [json.loads(l)["evento"] for l in cfg.path(cfg.storage.codes_jsonl).read_text(encoding="utf-8").splitlines()]
    assert eventos == ["codigo_nuevo", "visto_otra_vez"]
    assert "ABCD-1234-EFGH" in cfg.path(cfg.storage.codes_txt).read_text(encoding="utf-8")


def test_ficha_de_pantalla_con_capturas(tmp_path):
    sink, _ = make_sink(tmp_path)
    frame = np.zeros((720, 1280, 3), np.uint8)
    details = {
        "instancia": {"proceso": "pantalla-2", "hilo": "ocr-3"},
        "pantalla": {"foto": {"ocr_ms": 42.0}, "video_del_canal": {"recibiendo_video_desde": "2026-11-15T19:00:00"}},
    }
    sink.report(
        code="7KQ2-MX4P-9RTB", channel="canal", source="pantalla", author=None, trusted=True,
        confidence=np.float32(0.98), raw="CODIGO: 7KQ2-MX4P-9RTB", seen_at=T0,
        frame=frame, box=(np.int32(100), 100, 300, 40), details=details,
    )
    rec, _ = sink.details("7KQ2-MX4P-9RTB")
    assert Path(rec["capturas"]["completa"]).exists() and Path(rec["capturas"]["zoom"]).exists()
    assert rec["instancia_que_lo_detecto"]["hilo"] == "ocr-3"
    assert rec["pantalla"]["foto"]["ocr_ms"] == 42.0
    assert rec["directo"]["recibiendo_video_desde"] == "2026-11-15T19:00:00"


def test_no_fiable_no_avisa_y_luego_si(tmp_path):
    sink, _ = make_sink(tmp_path)
    kw = dict(code="ZZ12-XY34-WV56", channel="canal", source="chat", confidence=1.0, raw="ZZ12-XY34-WV56", seen_at=T0)
    assert sink.report(author="troll [viewer]", trusted=False, **kw)
    assert sink.details("ZZ12-XY34-WV56")[0]["estado"].startswith("guardado (usuario no fiable")
    assert sink.report(author="Mod [moderator]", trusted=True, **kw)  # lo repite un mod: ahora sí
    assert sink.details("ZZ12-XY34-WV56")[0]["estado"] == "avisado"
