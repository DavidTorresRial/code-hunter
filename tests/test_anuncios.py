"""Anuncios del chat (los destacados en color con /announce) y registro de lo que escriben los moderadores."""
import json

import pytest

from hunter.app import ChatArchive, ModLog, handle_chat_message
from hunter.chat import parse_privmsg
from hunter.codes import CodeExtractor
from hunter.config import load_config

# Líneas tal cual las manda Twitch (tags recortadas)
ANNOUNCE = ("@badge-info=;badges=moderator/1;color=#FF0000;display-name=ModRubius;login=modrubius;"
            "msg-id=announcement;msg-param-color=PRIMARY;room-id=1;tmi-sent-ts=1795023000000;user-id=9 "
            ":tmi.twitch.tv USERNOTICE #rubius :CODIGO: 34MP-XF9A-H4RN")
RESUB = ("@badges=subscriber/12;display-name=Fulanito;login=fulanito;msg-id=resub;tmi-sent-ts=1795023000000 "
         ":tmi.twitch.tv USERNOTICE #rubius :toma ABCD-1234-EFGH")
SUB_NO_TEXT = "@badges=;display-name=Otro;login=otro;msg-id=sub :tmi.twitch.tv USERNOTICE #rubius"


def test_un_anuncio_se_lee_como_mensaje_de_su_autor():
    msg = parse_privmsg(ANNOUNCE, now=1795023000.2)
    assert msg.kind == "anuncio" and msg.channel == "rubius" and msg.login == "modrubius"
    assert msg.user == "ModRubius" and "moderator" in msg.roles and msg.text == "CODIGO: 34MP-XF9A-H4RN"
    assert msg.as_dict()["tipo"] == "anuncio"


def test_otros_avisos_con_texto_si_y_sin_texto_no():
    msg = parse_privmsg(RESUB, now=1.0)
    assert msg.kind == "resub" and msg.text == "toma ABCD-1234-EFGH" and msg.login == "fulanito"
    assert parse_privmsg(SUB_NO_TEXT) is None
    plain = parse_privmsg("@badges= :a!a@a.tmi.twitch.tv PRIVMSG #rubius :hola", now=1.0)
    assert plain.kind == "mensaje"


class Sink:
    def __init__(self):
        self.items = []

    def report(self, **kw):
        self.items.append(kw)
        return True


@pytest.fixture
def cfg(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('channels = ["rubius"]\n', encoding="utf-8")
    return load_config(p)


def test_un_codigo_en_un_anuncio_de_un_moderador_se_entrega(cfg):
    sink = Sink()
    msg = parse_privmsg(ANNOUNCE, now=1795023000.2)
    assert handle_chat_message(cfg, CodeExtractor(cfg.codes.alphabet), sink, msg) == 1
    (item,) = sink.items
    assert item["code"] == "34MP-XF9A-H4RN" and item["trusted"] is True and "anuncio" in item["author"]


def test_el_registro_guarda_lo_de_los_moderadores_y_los_anuncios(cfg):
    modlog = ModLog(cfg)
    mod = parse_privmsg("@badges=moderator/1;display-name=Mod :mod!mod@mod.tmi.twitch.tv PRIVMSG #rubius :"
                        "el código sale en 5 min", now=1795023000.0)
    boss = parse_privmsg("@badges=broadcaster/1;display-name=Rubius :rubius!r@r.tmi.twitch.tv PRIVMSG #rubius :"
                         "3G2C LD7Q 6J7C", now=1795023001.0)
    viewer = parse_privmsg("@badges=subscriber/3;display-name=Pepe :pepe!p@p.tmi.twitch.tv PRIVMSG #rubius :hola",
                           now=1795023002.0)
    official = parse_privmsg("@badges=partner/1;display-name=PlayStation :playstation!p@p.tmi.twitch.tv "
                             "PRIVMSG #rubius :regalamos códigos", now=1795023003.0)
    announce = parse_privmsg(ANNOUNCE, now=1795023004.0)
    assert [modlog.wants(m) for m in (mod, boss, viewer, official, announce)] == [True, True, False, True, True]
    for m in (mod, boss, official, announce):
        modlog.write(m, 1 if m is announce else 0)
    folder = cfg.path(cfg.storage.mod_log_dir)
    (txt,) = folder.glob("*.txt")
    lines = txt.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4 and "[rubius]  Mod (moderator): el código sale en 5 min" in lines[0]
    assert "ANUNCIO: CODIGO: 34MP-XF9A-H4RN   <- 1 código(s) nuevo(s)" in lines[3]
    rows = [json.loads(x) for x in txt.with_suffix(".jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["tipo"] for r in rows] == ["mensaje", "mensaje", "mensaje", "anuncio"] and rows[3]["codigos_nuevos"] == 1


def test_todo_el_chat_se_guarda_por_canal_y_dia(cfg):
    """De cualquiera, también de los espectadores: un archivo por canal y día, para analizarlo luego."""
    arch = ChatArchive(cfg)
    a = parse_privmsg("@badges=subscriber/3;display-name=Pepe;tmi-sent-ts=1795023000000;id=m1 "
                      ":pepe!p@p.tmi.twitch.tv PRIVMSG #rubius :MONO", now=1795023000.15)
    b = parse_privmsg("@badges=;display-name=Ana;first-msg=1 :ana!a@a.tmi.twitch.tv PRIVMSG #djmariio :hola",
                      now=1795023001.0)
    nxt = parse_privmsg("@badges= :pepe!p@p.tmi.twitch.tv PRIVMSG #rubius :al día siguiente",
                        now=1795023000.0 + 86400)
    arch.write(a)
    arch.write(b, new_codes=1)
    arch.write(parse_privmsg(ANNOUNCE, now=1795023002.0))
    arch.write(nxt)
    arch.close()
    root = cfg.path(cfg.storage.chat_log_dir)
    days = sorted(p.name for p in root.iterdir())
    assert len(days) == 2
    rubius = [json.loads(x) for x in (root / days[0] / "rubius.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["texto"] for r in rubius] == ["MONO", "CODIGO: 34MP-XF9A-H4RN"]
    assert rubius[0]["login"] == "pepe" and rubius[0]["enviado"] and rubius[0]["id"] == "m1"
    assert rubius[1]["tipo"] == "anuncio"
    (dj,) = [json.loads(x) for x in (root / days[0] / "djmariio.jsonl").read_text(encoding="utf-8").splitlines()]
    assert dj["primer_mensaje"] is True and dj["codigos_nuevos"] == 1
    assert (root / days[1] / "rubius.jsonl").read_text(encoding="utf-8").count("\n") == 1


def test_aviso_cuando_un_mod_o_el_bot_te_nombran(tmp_path):
    from hunter.app import mention_of_me

    p = tmp_path / "config.toml"
    p.write_text('channels = ["rubius"]\n[chat]\nmy_accounts = ["@MiCuenta"]\n', encoding="utf-8")
    cfg = load_config(p)
    assert cfg.chat.my_accounts == ["micuenta"]

    def say(badges, login, text):
        return parse_privmsg(f"@badges={badges};display-name={login} :{login}!{login}@x.tmi.twitch.tv "
                             f"PRIVMSG #rubius :{text}", now=1.0)

    bot = "bot-badge/1,lead_moderator/1,moderator/1"
    assert mention_of_me(cfg, say(bot, "fossabot", "@MiCuenta won the giveaway!")) == "ganador"
    assert mention_of_me(cfg, say("moderator/1", "galita_91", "@micuenta, abre susurros pls")) == "mencion"
    assert mention_of_me(cfg, say("subscriber/3", "troll", "@micuenta has ganado jaja")) is None   # un espectador no
    assert mention_of_me(cfg, say(bot, "fossabot", "@OtraCuenta won the giveaway!")) is None
    assert mention_of_me(cfg, say(bot, "fossabot", "@micuentafake won the giveaway!")) is None      # el nombre exacto
    p.write_text('channels = ["rubius"]\n', encoding="utf-8")
    assert mention_of_me(load_config(p), say(bot, "fossabot", "@micuenta won the giveaway!")) is None  # sin cuentas


def test_el_aviso_pita_y_queda_apuntado(tmp_path, escritorio_de_mentira):
    from hunter.app import alert_me

    msg = parse_privmsg("@badges=moderator/1;display-name=Fossabot :fossabot!f@f.tmi.twitch.tv PRIVMSG #rubius "
                        ":@MiCuenta won the giveaway!", now=1.0)
    alert_me("ganador", msg)
    import time
    for _ in range(50):
        if escritorio_de_mentira.abiertos:
            break
        time.sleep(0.02)
    assert escritorio_de_mentira.abiertos == [("aviso", "ganador", "¡HAS GANADO en rubius!")]
