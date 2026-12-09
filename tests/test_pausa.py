"""Canales en pausa: siguen en la lista con sus ajustes, pero no se mira ni su chat ni su vídeo."""
import pytest

from hunter import report
from hunter.config import load_config, save_channels
from hunter.panel import Panel


@pytest.fixture
def cfg_path(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('channels = [\n  "rubius",\n  { name = "elxokas", quality = "720p60,720p,best", zone = [0.7, 0.58, 1, 0.76] },\n'
                 '  "gabziliaa",\n]\n', encoding="utf-8")
    return p


def test_un_canal_en_pausa_no_se_mira_pero_conserva_todo(cfg_path):
    panel = Panel(cfg_path, 8765)
    panel.change_channel("pausar", "elxokas")
    cfg = load_config(cfg_path)
    assert cfg.channels == ["rubius", "elxokas", "gabziliaa"]            # sigue en su sitio (prioridad 2)
    assert "elxokas" not in cfg.chat_channels() and "elxokas" not in cfg.screen_channels()
    assert cfg.paused_channels() == ["elxokas"] and cfg.video_slots() == 2  # su hueco de vídeo queda para los demás
    ch = cfg.channel("elxokas")
    assert (ch.quality, ch.zone, ch.chat, ch.screen) == ("720p60,720p,best", [0.7, 0.58, 1.0, 0.76], True, True)
    assert "paused = true" in cfg_path.read_text(encoding="utf-8")
    assert [c["pausado"] for c in panel.state()["canales"]] == [False, True, False]
    panel.change_channel("reanudar", "elxokas")
    cfg = load_config(cfg_path)
    assert cfg.paused_channels() == [] and "elxokas" in cfg.screen_channels()
    assert "paused" not in cfg_path.read_text(encoding="utf-8")


def test_pausar_y_reanudar_todos(cfg_path):
    panel = Panel(cfg_path, 8765)
    panel.change_channel("pausar_todos", "")
    cfg = load_config(cfg_path)
    assert cfg.paused_channels() == cfg.channels and cfg.chat_channels() == [] and cfg.screen_channels() == []
    panel.change_channel("reanudar_todos", "")
    assert load_config(cfg_path).paused_channels() == []


def test_la_pausa_se_guarda_y_se_lee_del_config(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('channels = [{ name = "rubius", paused = true }, "elxokas"]\n', encoding="utf-8")
    cfg = load_config(p)
    assert cfg.paused_channels() == ["rubius"] and cfg.screen_channels() == ["elxokas"]
    save_channels(p, list(cfg.channel_cfg.values()))
    assert load_config(p).paused_channels() == ["rubius"]
    p.write_text('channels = [{ name = "rubius", paused = "si" }]\n', encoding="utf-8")
    with pytest.raises(ValueError, match="paused"):
        load_config(p)


def test_en_el_diagnostico_sale_como_en_pausa():
    assert report.category({"pausado": True, "mira_video": False, "en_directo_segun_twitch": True}) == "pausado"
    assert report.category({"mira_video": False}) == "solo_chat"
