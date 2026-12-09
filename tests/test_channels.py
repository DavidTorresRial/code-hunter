import pytest

from hunter.config import ChannelCfg, load_config, save_channels
from hunter.panel import Panel
from hunter.stream import LagTracker


def write(tmp_path, text: str):
    p = tmp_path / "config.toml"
    p.write_text(text, encoding="utf-8")
    return p


def test_cada_canal_elige_que_se_mira(tmp_path):
    cfg = load_config(write(tmp_path, '''
channels = [
  "Todo",
  { name = "solochat", screen = false },
  { name = "#SoloVideo", chat = false, quality = "720p60,720p,best", fps = 5 },
]
[screen]
quality = "1080p60,best"
'''))
    assert cfg.channels == ["todo", "solochat", "solovideo"]
    assert cfg.chat_channels() == ["todo", "solochat"]
    assert cfg.screen_channels() == ["todo", "solovideo"]
    assert cfg.screen_for("todo").quality == "1080p60,best"
    assert cfg.screen_for("solovideo").quality == "720p60,720p,best"
    assert cfg.screen_for("solovideo").fps_per_channel == 5
    assert cfg.screen_for("todo").fps_per_channel == 10  # automático: pocos canales, muchas fotos


def test_lo_general_manda_sobre_el_canal(tmp_path):
    cfg = load_config(write(tmp_path, 'channels = ["a1", "b2"]\n[chat]\nenabled = false\n[screen]\nfps_per_channel = 4\n'))
    assert cfg.chat_channels() == []
    assert cfg.screen_channels() == ["a1", "b2"]
    assert cfg.screen_for("a1").fps_per_channel == 4


def test_fotos_automaticas_bajan_al_anadir_canales(tmp_path):
    def auto(n):
        names = ", ".join(f'"canal{i}"' for i in range(n))
        return load_config(write(tmp_path, f"channels = [{names}]\n")).auto_fps()

    assert [auto(n) for n in (1, 6, 10, 20, 40)] == [10, 10, 6, 3, 3]


@pytest.mark.parametrize("bad", [
    'channels = [{ chat = false }]',
    'channels = [{ name = "a1", chat = "no" }]',
    'channels = [{ name = "a1", fps = -1 }]',
    'channels = [{ name = "a1", color = "rojo" }]',
    'channels = "a1"',
])
def test_canales_mal_escritos(tmp_path, bad):
    with pytest.raises(ValueError):
        load_config(write(tmp_path, bad + "\n"))


def test_guardar_conserva_los_ajustes_y_los_comentarios(tmp_path):
    p = write(tmp_path, '# arriba\nchannels = ["a1"]\n\n[screen]\n# comentario\nquality = "best"\n')
    save_channels(p, [ChannelCfg("a1"), ChannelCfg("b2", chat=False, quality="720p60,720p,best"), "c3"])
    text = p.read_text(encoding="utf-8")
    assert '{ name = "b2", chat = false, quality = "720p60,720p,best" }' in text
    assert "# arriba" in text and "# comentario" in text
    cfg = load_config(p)
    assert cfg.channels == ["a1", "b2", "c3"] and cfg.chat_channels() == ["a1", "c3"]
    assert cfg.screen.quality == "best"
    save_channels(p, ["a1"])  # sin ajustes vuelve a la lista de una línea
    assert 'channels = ["a1"]' in p.read_text(encoding="utf-8")
    assert load_config(p).screen.quality == "best"


def test_el_panel_cambia_los_ajustes_de_un_canal(tmp_path):
    p = write(tmp_path, 'channels = ["a1", "b2"]\n')
    panel = Panel(p, 8765)
    panel.change_channel("ajustar", "b2", {"chat": False, "calidad": "720p"})
    panel.change_channel("anadir", "c3")
    cfg = load_config(p)
    assert cfg.chat_channels() == ["a1", "c3"] and cfg.screen_for("b2").quality == "720p60,720p,best"
    shown = {c["nombre"]: c for c in panel.state()["canales"]}
    assert (shown["b2"]["chat"], shown["b2"]["video"], shown["b2"]["calidad"]) == (False, True, "720p")
    assert (shown["a1"]["chat"], shown["a1"]["video"], shown["a1"]["calidad"]) == (True, True, "")
    panel.change_channel("ajustar", "b2", {"chat": True, "calidad": ""})
    assert 'channels = ["a1", "b2", "c3"]' in p.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="quítalo de la lista"):
        panel.change_channel("ajustar", "a1", {"chat": False, "video": False})
    with pytest.raises(ValueError, match="Calidad"):
        panel.change_channel("ajustar", "a1", {"calidad": "8k"})
    panel.change_channel("quitar", "a1")
    assert load_config(p).channels == ["b2", "c3"]


def frames(lag: LagTracker, start: float, seconds: float, speed: float = 1.0) -> float:
    """Llegan fotos durante `seconds` de reloj; con speed 0.5 el vídeo llega a mitad de velocidad."""
    step = 1 / (lag.fps * speed)
    t = start
    while t < start + seconds:
        lag.frame(t)
        t += step
    return t


def test_retraso_del_video():
    lag = LagTracker(fps=10)
    assert lag.behind(100.0) == 0.0
    t = frames(lag, 100.0, 0.4, speed=8)   # al conectar llega de golpe lo que había pendiente
    t = frames(lag, t, 20, speed=1.0)      # y luego va al día
    assert lag.behind(t) == 0.0
    t = frames(lag, t, 20, speed=0.8)      # la red no da: 20 s de reloj traen 16 s de vídeo
    assert 2.5 <= lag.behind(t) <= 4.2     # mientras crece va con cautela: cuenta lo mejor de los últimos 6 s
    t = frames(lag, t, 20, speed=1.0)      # vuelve a su ritmo sin ponerse al día: el retraso se mantiene
    assert 3.8 <= lag.behind(t) <= 4.2
    assert lag.behind(t + 10) >= 13        # y si deja de llegar vídeo, crece
    t = frames(lag, t, 1, speed=8)         # cuando por fin llega lo pendiente de golpe, se pone al día
    assert lag.behind(frames(lag, t, 10)) < 0.5


def test_un_corte_del_directo_no_cuenta_como_retraso():
    lag = LagTracker(fps=10)
    t = frames(lag, 0.0, 10)
    for _ in range(300):                   # tras unos anuncios, ffmpeg rellena 30 s de golpe
        lag.frame(t)
    t = frames(lag, t, 10)
    assert lag.behind(t) == 0.0
