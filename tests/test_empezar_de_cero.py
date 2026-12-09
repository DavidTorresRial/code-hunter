"""Empezar de cero: se aparta (no se borra) lo acumulado y el panel arranca limpio."""
import pytest

from hunter import diag, stats
from hunter.config import load_config
from hunter.panel import Panel
from hunter.sink import CodeSink


@pytest.fixture
def lived(tmp_path):
    """Una carpeta del programa después de un día de uso."""
    p = tmp_path / "config.toml"
    p.write_text('channels = ["canal"]\n[alert]\nenabled = false\n', encoding="utf-8")
    cfg = load_config(p)
    sink = CodeSink(cfg)
    sink.report(code="AAAA-1111-BBB1", channel="canal", source="chat", author="m [moderator]", trusted=True,
                confidence=1.0, raw="AAAA-1111-BBB1", seen_at=0)
    sink.close()
    (cfg.path("logs")).mkdir(exist_ok=True)
    (cfg.path("logs") / "hunter.log").write_text("ayer\n", encoding="utf-8")
    diag.db_path(cfg).write_bytes(b"x")
    (diag.files_dir(cfg) / "marcas").mkdir(parents=True)
    (diag.files_dir(cfg) / "marcas" / "foto.jpg").write_bytes(b"x")
    (cfg.path(cfg.storage.zones_dir) / "canal").mkdir(parents=True)
    (cfg.path(cfg.storage.zones_dir) / "canal" / "muestra.jpg").write_bytes(b"x")
    return cfg


def test_se_aparta_todo_lo_acumulado_y_se_queda_la_configuracion(lived):
    cfg = lived
    out = stats.fresh_start(cfg)
    assert out["no_se_pudo"] == [] and out["bytes"] > 0
    copy = cfg.base_dir / "copias"
    (dest,) = copy.iterdir()
    assert (dest / "logs" / "hunter.log").read_text(encoding="utf-8") == "ayer\n"
    assert (dest / "data" / "codes.db").exists() and (dest / "data" / "diagnostico" / "marcas" / "foto.jpg").exists()
    assert list(cfg.path(cfg.storage.codes_dir).rglob("ficha.json")) == []          # la carpeta queda vacía
    assert not cfg.path(cfg.storage.db_path).exists() and not cfg.path("logs/hunter.log").exists()
    # se quedan: la configuración y las zonas elegidas de cada canal
    assert cfg.source.exists() and (cfg.path(cfg.storage.zones_dir) / "canal" / "muestra.jpg").exists()
    assert Panel(cfg.source, 8765).state()["codigos"] == {"total": 0, "ultimos": []}  # el panel, de cero
    assert stats.fresh_start_items(cfg) == []


def test_un_archivo_abierto_se_dice_y_no_se_pierde_nada(lived):
    log = lived.path("logs") / "hunter.log"
    with open(log, encoding="utf-8"):                # como el programa con su registro abierto
        out = stats.fresh_start(lived)
    if not out["no_se_pudo"]:
        pytest.skip("este sistema deja mover archivos abiertos")
    assert any("hunter.log" in x for x in out["no_se_pudo"]) and log.exists()
    assert not lived.path(lived.storage.db_path).exists()  # lo demás sí se apartó; al repetirlo se completa
    assert [p.name for p in stats.fresh_start_items(lived)] == ["logs"]
