"""De quién se fía un código del chat: insignias (la del personal de Twitch incluida) y cuentas concretas."""
import pytest

from hunter.app import handle_chat_message
from hunter.chat import parse_privmsg
from hunter.codes import CodeExtractor
from hunter.config import load_config
from hunter.panel import Panel


class Sink:
    def __init__(self):
        self.items = []

    def report(self, **kw):
        self.items.append(kw)
        return True


def say(badges: str, login: str, text: str = "toma ABCD-1234-EFGH", channel: str = "micanal"):
    return parse_privmsg(f"@badges={badges};display-name={login.title()} :{login}!{login}@{login}.tmi.twitch.tv "
                         f"PRIVMSG #{channel} :{text}", now=1.0)


def trusted_of(cfg, msg) -> bool:
    sink = Sink()
    handle_chat_message(cfg, CodeExtractor(cfg.codes.alphabet, cfg.codes.require_letters_and_digits), sink, msg)
    (item,) = sink.items
    return item["trusted"], item["author"]


@pytest.fixture
def cfg(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('channels = ["micanal"]\n', encoding="utf-8")
    return load_config(p)


def test_el_personal_de_twitch_es_de_fiar(cfg):
    """La insignia «staff» la pone Twitch a sus empleados: nadie más puede llevarla."""
    ok, author = trusted_of(cfg, say("staff/1", "algunempleado"))
    assert ok and "staff" in author
    assert trusted_of(cfg, say("admin/1", "viejoadmin"))[0]          # insignias antiguas del personal


def test_una_cuenta_de_confianza_vale_en_cualquier_canal(cfg):
    ok, author = trusted_of(cfg, say("", "twitch", channel="otrocanal"))  # sin ninguna insignia
    assert ok and "cuenta de confianza" in author


def test_las_cuentas_oficiales_vienen_de_serie(cfg):
    """Twitch y empresas grandes que pueden regalar códigos en el chat de otros canales."""
    assert {"twitch", "twitchgaming", "playstation", "xbox", "nintendo"} <= set(cfg.chat.trusted_users)
    ok, author = trusted_of(cfg, say("partner/1", "playstation", channel="rubius"))
    assert ok and "cuenta de confianza" in author


def test_un_espectador_cualquiera_no(cfg):
    assert trusted_of(cfg, say("subscriber/12", "fulanito"))[0] is False
    assert trusted_of(cfg, say("", "twitch_fake"))[0] is False        # parecido no vale: el nombre exacto


def test_quien_pone_codigos_sin_ser_de_fiar_se_ve_y_se_puede_fiar(tmp_path):
    """Un código con formato válido de cualquiera se guarda sin aviso, con quién lo puso y qué es."""
    from hunter.sink import CodeSink

    p = tmp_path / "config.toml"
    p.write_text('channels = ["micanal"]\n[alert]\nenabled = false\n', encoding="utf-8")
    cfg = load_config(p)
    sink = CodeSink(cfg)
    ext = CodeExtractor(cfg.codes.alphabet, cfg.codes.require_letters_and_digits)
    handle_chat_message(cfg, ext, sink, say("subscriber/12,premium/1", "fulanito", "ABCD-1234-EFGH"))
    handle_chat_message(cfg, ext, sink, say("subscriber/12", "fulanito", "WXYZ-5678-QRST", channel="otrocanal"))
    handle_chat_message(cfg, ext, sink, say("moderator/1", "elmod", "MNOP-9012-JKLM"))
    sink.close()
    panel = Panel(p, 8765)
    st = panel.state()
    (a,) = st["chat_autores"]                                   # el moderador es de fiar: no sale
    assert (a["login"], a["codigos"], a["de_confianza"]) == ("fulanito", 2, False)
    assert set(a["insignias"]) == {"subscriber", "premium"} and set(a["canales"]) == {"micanal", "otrocanal"}
    row = next(k for k in st["codigos"]["ultimos"] if k["codigo"] == "ABCD-1234-EFGH")
    assert (row["fiable"], row["autor_login"], row["tipo"]) == (0, "fulanito", "muted")   # guardado, sin aviso
    assert "subscriber" in row["insignias"]
    panel.settings({"chat_cuenta_anadir": a["login"]})
    assert panel.state()["chat_autores"][0]["de_confianza"] is True
    assert "fulanito" in load_config(p).chat.trusted_users


def test_las_cuentas_de_confianza_en_el_config(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('channels = ["a"]\n[chat]\ntrusted_users = ["@PlayStation", " twitch ", "twitch"]\n', encoding="utf-8")
    assert load_config(p).chat.trusted_users == ["playstation", "twitch"]
    p.write_text('channels = ["a"]\n[chat]\ntrusted_users = "twitch"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="trusted_users"):
        load_config(p)


def test_el_panel_cambia_de_quien_se_fia(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('# mis canales\nchannels = ["a"]\n\n[chat]\ntrusted = ["broadcaster", "moderator", "vip"]\n'
                 'trusted_users = ["twitch"]\n', encoding="utf-8")
    panel = Panel(p, 8765)
    panel.settings({"chat_rol": {"rol": "staff", "si": True}})
    assert set(load_config(p).chat.trusted) == {"broadcaster", "moderator", "vip", "staff", "admin", "global_mod"}
    panel.settings({"chat_rol": {"rol": "vip", "si": False}})
    assert "vip" not in load_config(p).chat.trusted
    panel.settings({"chat_cuenta_anadir": "https://www.twitch.tv/PlayStation"})
    panel.settings({"chat_cuenta_quitar": "twitch"})
    assert load_config(p).chat.trusted_users == ["playstation"]
    g = panel.state()["general"]
    assert g["chat_cuentas"] == ["playstation"] and "staff" in g["chat_roles"]
    assert "# mis canales" in p.read_text(encoding="utf-8")       # sin perder los comentarios
    panel.settings({"chat_cuenta_anadir": "@Ibai"})                # como se menciona a alguien en el chat
    assert load_config(p).chat.trusted_users == ["playstation", "ibai"]
    for bad in ({"chat_rol": {"rol": "rey", "si": True}}, {"chat_cuenta_anadir": "https://www.youtube.com/@ibai"},
                {"chat_cuenta_anadir": "a b"}):
        with pytest.raises(ValueError):
            panel.settings(bad)
