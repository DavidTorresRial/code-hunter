"""Directos de YouTube: se escriben con @ («@ibai», como los enseña YouTube) y se mira su vídeo igual
que el de Twitch. Su chat todavía no se lee."""
import pytest

from hunter.config import channel_page, is_youtube, load_config, normalize_channel, platform, stream_url
from hunter.health import find_problems
from hunter.panel import Panel
from hunter.stream import ChannelStream


@pytest.mark.parametrize("typed, name", [
    ("rubius", "rubius"),
    ("#Rubius", "rubius"),
    ("https://www.twitch.tv/rubius/videos", "rubius"),
    ("@IbaiLlanos", "@ibaillanos"),
    ("https://www.youtube.com/@LofiGirl/live", "@lofigirl"),
    ("youtube.com/@lofigirl/streams", "@lofigirl"),
    ("m.youtube.com/@Some.Name-1", "@some.name-1"),
])
def test_lo_que_se_escribe_al_anadir_un_canal(typed, name):
    assert normalize_channel(typed) == name


@pytest.mark.parametrize("typed", ["https://www.youtube.com/watch?v=4t4AQ15yj1M", "https://youtu.be/abc", "@a", "a"])
def test_lo_que_no_vale(typed):
    with pytest.raises(ValueError):
        normalize_channel(typed)


def test_direcciones_de_cada_plataforma():
    assert (is_youtube("@lofigirl"), platform("@lofigirl"), platform("rubius")) == (True, "YouTube", "Twitch")
    assert stream_url("@lofigirl") == "https://www.youtube.com/@lofigirl/live"   # el directo que tenga ahora
    assert stream_url("rubius") == "https://www.twitch.tv/rubius"
    assert channel_page("@lofigirl") == "https://www.youtube.com/@lofigirl"


def test_de_youtube_se_mira_el_video_pero_no_el_chat(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('channels = ["rubius", "@lofigirl"]\n', encoding="utf-8")
    cfg = load_config(p)
    assert cfg.screen_channels() == ["rubius", "@lofigirl"] and cfg.chat_channels() == ["rubius"]


def _commands(tmp_path, channel, low_latency=True):
    p = tmp_path / "config.toml"
    p.write_text(f'channels = ["{channel}"]\n[screen]\nlow_latency = {"true" if low_latency else "false"}\n', encoding="utf-8")
    cfg = load_config(p)
    return ChannelStream(channel, cfg.screen_for(channel), "ffmpeg", tmp_path)._commands()[0]


def test_streamlink_recibe_la_direccion_y_la_baja_latencia_de_cada_plataforma(tmp_path):
    yt = _commands(tmp_path, "@lofigirl")
    assert "https://www.youtube.com/@lofigirl/live" in yt and "--twitch-low-latency" not in yt
    assert yt[yt.index("--hls-live-edge") + 1] == "2"
    tw = _commands(tmp_path, "rubius")
    assert "https://www.twitch.tv/rubius" in tw and "--twitch-low-latency" in tw and "--hls-live-edge" not in tw
    assert "--hls-live-edge" not in _commands(tmp_path, "@lofigirl", low_latency=False)


def test_el_panel_anade_un_canal_de_youtube(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('channels = ["rubius"]\n', encoding="utf-8")
    panel = Panel(p, 8765)
    panel.change_channel("anadir", "https://www.youtube.com/@LofiGirl/live")
    assert load_config(p).channels == ["rubius", "@lofigirl"]
    yt = panel.state()["canales"][1]
    assert (yt["nombre"], yt["plataforma"], yt["url"]) == ("@lofigirl", "YouTube", "https://www.youtube.com/@lofigirl")
    with pytest.raises(ValueError, match="pausa"):                # sin vídeo no se miraría nada
        panel.change_channel("ajustar", "@lofigirl", {"video": False})
    vista = tmp_path / "data" / "vistas" / "@lofigirl.jpg"
    vista.parent.mkdir(parents=True)
    vista.write_bytes(b"x")
    assert panel.image(["vista", "@lofigirl.jpg"]) == vista      # la foto del directo, en el panel


def test_el_aviso_de_directo_sin_video_dice_la_plataforma():
    found = find_problems(channels={"@lofigirl": {"mira_video": True, "estado": "reconectando", "en_directo_segun_twitch": True}},
                          chat={}, system={}, max_lag_s=3, now=0, procs=[], ocr_on_cpu=False)
    assert "YouTube dice que está en directo" in found["sin_video:@lofigirl"]["mensaje"]
