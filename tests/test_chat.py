from hunter.chat import parse_privmsg


def test_parse_mensaje_de_moderador():
    line = (
        "@badge-info=;badges=moderator/1,subscriber/12;color=#FF0000;display-name=ModGuay;"
        "mod=1;subscriber=1;user-type=mod :modguay!modguay@modguay.tmi.twitch.tv "
        "PRIVMSG #micanal :el código es 3J8N-TRNE-LRA9"
    )
    m = parse_privmsg(line, now=1.0)
    assert m.channel == "micanal"
    assert m.user == "ModGuay"
    assert m.text == "el código es 3J8N-TRNE-LRA9"
    assert {"moderator", "subscriber", "everyone"} <= m.roles


def test_parse_datos_extra_del_mensaje():
    line = (
        "@badge-info=subscriber/27;badges=moderator/1,subscriber/24;color=#00FF7F;display-name=ModGuay;"
        "first-msg=0;id=abc-123;mod=1;returning-chatter=0;room-id=777;tmi-sent-ts=1763230457482;"
        "user-id=999 :modguay!modguay@modguay.tmi.twitch.tv PRIVMSG #micanal :ABCD-1234-EFGH"
    )
    m = parse_privmsg(line, now=1763230457.900)
    d = m.as_dict()
    assert d["mensaje_id"] == "abc-123" and d["user_id"] == "999" and d["room_id"] == "777"
    assert d["login"] == "modguay" and d["info_insignias"] == "subscriber/27"
    assert d["retraso_twitch_a_nosotros_ms"] == 418
    assert d["enviado_por_twitch"].startswith("20")


def test_parse_streamer_y_action():
    line = (
        "@badges=broadcaster/1;display-name=Streamer;mod=0 :streamer!streamer@streamer.tmi.twitch.tv "
        "PRIVMSG #streamer :\x01ACTION ABCD-1234-EFGH\x01"
    )
    m = parse_privmsg(line)
    assert "broadcaster" in m.roles
    assert m.text == "ABCD-1234-EFGH"


def test_ignora_lo_que_no_es_privmsg():
    assert parse_privmsg(":tmi.twitch.tv 001 justinfan123 :Welcome, GLHF!") is None
    assert parse_privmsg("PING :tmi.twitch.tv") is None
