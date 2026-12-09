import pytest

from hunter.config import load_config, normalize_channel, save_channels


def test_normalize_channel():
    assert normalize_channel("ElXokas") == "elxokas"
    assert normalize_channel("#ibai") == "ibai"
    assert normalize_channel("https://www.twitch.tv/Some_User?sr=a") == "some_user"
    assert normalize_channel("twitch.tv/canal/videos") == "canal"
    for bad in ("", "a", "con espacio", "x" * 30, "<script>"):
        with pytest.raises(ValueError):
            normalize_channel(bad)


def test_save_channels_conserva_comentarios(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(
        '# comentario de arriba\nchannels = ["a1", "b2"]\n\n[screen]\n# otro comentario\nfps_per_channel = 3\n',
        encoding="utf-8",
    )
    save_channels(p, ["a1", "b2", "nuevo_canal"])
    text = p.read_text(encoding="utf-8")
    assert "# comentario de arriba" in text and "# otro comentario" in text
    assert load_config(p).channels == ["a1", "b2", "nuevo_canal"]
    assert load_config(p).screen.fps_per_channel == 3
    save_channels(p, [])
    assert load_config(p).channels == []


def test_save_channels_lista_en_varias_lineas(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('channels = [\n  "a1",\n  "b2",\n]\n[chat]\nenabled = true\n', encoding="utf-8")
    save_channels(p, ["zz"])
    assert load_config(p).channels == ["zz"]
    assert load_config(p).chat.enabled is True
