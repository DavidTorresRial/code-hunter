"""Lector del chat de Twitch por IRC en modo anónimo (solo lectura, sin cuenta ni token).
Una sola conexión lee todos los canales."""
from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import Counter
from dataclasses import dataclass
from typing import Awaitable, Callable

from . import diag
from .util import iso

log = logging.getLogger("chat")

HOST, PORT = "irc.chat.twitch.tv", 6697


@dataclass
class ChatMessage:
    channel: str
    user: str
    text: str
    roles: set[str]
    received_at: float
    sent_at: float | None = None  # hora a la que el servidor de Twitch envió el mensaje (tmi-sent-ts)
    msg_id: str = ""
    user_id: str = ""
    login: str = ""
    room_id: str = ""
    badges: str = ""  # tal cual: "moderator/1,subscriber/24"
    badge_info: str = ""  # p. ej. "subscriber/27" = meses suscrito
    color: str = ""
    first_msg: bool = False
    returning_chatter: bool = False
    # "mensaje" (lo normal), "anuncio" (los destacados en color que ponen el streamer y los moderadores
    # con /announce) u otro aviso de Twitch con texto escrito por la persona («resub»: al renovar la suscripción)
    kind: str = "mensaje"

    def as_dict(self) -> dict:
        return {
            "tipo": self.kind,
            "canal": self.channel,
            "usuario": self.user,
            "login": self.login,
            "user_id": self.user_id,
            "room_id": self.room_id,
            "mensaje_id": self.msg_id,
            "texto": self.text,
            "roles": sorted(self.roles - {"everyone"}),
            "insignias": self.badges,
            "info_insignias": self.badge_info,
            "color": self.color,
            "primer_mensaje_en_el_canal": self.first_msg,
            "espectador_que_vuelve": self.returning_chatter,
            "enviado_por_twitch": iso(self.sent_at) if self.sent_at else None,
            "recibido": iso(self.received_at),
            "retraso_twitch_a_nosotros_ms": (
                round((self.received_at - self.sent_at) * 1000) if self.sent_at else None
            ),
        }




def _unescape_tag(v: str) -> str:
    return (
        v.replace(r"\s", " ").replace(r"\:", ";").replace(r"\r", "\r")
        .replace(r"\n", "\n").replace("\\\\", "\\")
    )


def parse_privmsg(line: str, now: float | None = None) -> ChatMessage | None:
    """Convierte una línea IRC de Twitch en ChatMessage (o None si no trae nada escrito por alguien).
    Además de los mensajes normales (PRIVMSG) vale para los avisos de Twitch con texto (USERNOTICE): los
    anuncios destacados («/announce», solo el streamer y los moderadores) y lo que escribe quien renueva
    la suscripción. Antes esos no se leían: un código puesto en un anuncio no se veía."""
    tags: dict[str, str] = {}
    if line.startswith("@"):
        raw_tags, _, line = line[1:].partition(" ")
        for kv in raw_tags.split(";"):
            k, _, v = kv.partition("=")
            tags[k] = _unescape_tag(v)
    if not line.startswith(":"):
        return None
    prefix, _, rest = line[1:].partition(" ")
    command, _, rest = rest.partition(" ")
    if command not in ("PRIVMSG", "USERNOTICE"):
        return None
    target, _, text = rest.partition(" :")
    text = text.rstrip("\r\n")
    kind = "mensaje"
    if command == "USERNOTICE":
        if not text:
            return None  # sub, regalo, raid... sin nada escrito
        notice = tags.get("msg-id", "")
        kind = "anuncio" if notice == "announcement" else notice or "aviso"
        prefix = tags.get("login", "")  # el que lo manda es el servidor (tmi.twitch.tv): quién es va en las etiquetas
    if text.startswith("\x01ACTION ") and text.endswith("\x01"):
        text = text[8:-1]

    roles = {"everyone"}
    for badge in filter(None, tags.get("badges", "").split(",")):
        roles.add(badge.split("/", 1)[0])
    if tags.get("mod") == "1":
        roles.add("moderator")
    if tags.get("subscriber") == "1":
        roles.add("subscriber")
    if tags.get("vip") == "1":
        roles.add("vip")

    login = prefix.split("!", 1)[0]
    user = tags.get("display-name") or login
    sent_at = None
    try:
        sent_at = int(tags["tmi-sent-ts"]) / 1000
    except (KeyError, ValueError):
        pass
    return ChatMessage(
        channel=target.lstrip("#").lower(),
        user=user,
        text=text,
        roles=roles,
        received_at=now if now is not None else time.time(),
        sent_at=sent_at,
        msg_id=tags.get("id", ""),
        user_id=tags.get("user-id", ""),
        login=login,
        room_id=tags.get("room-id", ""),
        badges=tags.get("badges", ""),
        badge_info=tags.get("badge-info", ""),
        color=tags.get("color", ""),
        first_msg=tags.get("first-msg") == "1",
        returning_chatter=tags.get("returning-chatter") == "1",
        kind=kind,
    )


class TwitchChat:
    def __init__(self, channels: list[str], on_message: Callable[[ChatMessage], Awaitable[None] | None]):
        self.channels = list(channels)
        self.on_message = on_message
        self.connected = False
        self.messages = 0
        self.per_channel: Counter[str] = Counter()  # mensajes recibidos de cada canal
        self.disconnects = 0
        self.down_since: float | None = None        # desde cuándo está sin conexión (None = conectado o sin empezar)
        self._writer: asyncio.StreamWriter | None = None

    def set_channels(self, channels: list[str]) -> None:
        """Cambia los canales sin cortar la conexión: entra en los nuevos y sale de los quitados.
        Hay que llamarlo desde el hilo del bucle de asyncio."""
        old, new = set(self.channels), set(channels)
        self.channels = list(channels)
        if self._writer is None or old == new:
            return
        for cmd, names in (("PART", sorted(old - new)), ("JOIN", sorted(new - old))):
            for i in range(0, len(names), 10):
                self._writer.write(f"{cmd} {','.join('#' + c for c in names[i : i + 10])}\r\n".encode())
        log.info("Chat: ahora en %d canales", len(self.channels))

    async def run(self, stop: asyncio.Event) -> None:
        backoff = 1.0
        while not stop.is_set():
            if not self.channels:  # no se mira el chat de ningún canal: no hace falta ni conectarse
                try:
                    await asyncio.wait_for(stop.wait(), timeout=1)
                except asyncio.TimeoutError:
                    pass
                continue
            try:
                await self._session(stop)
                backoff = 1.0
            except (OSError, asyncio.TimeoutError, ConnectionError) as e:
                log.warning("Chat desconectado (%s). Reintentando en %.0fs", e, backoff)
            except Exception:  # cualquier otra cosa: se apunta y se vuelve a conectar, no se para todo
                log.exception("Error inesperado en el chat. Reintentando en %.0fs", backoff)
            self.connected = False
            if self.down_since is None and not stop.is_set():
                self.down_since = time.time()
                self.disconnects += 1
            if stop.is_set():
                break
            try:
                await asyncio.wait_for(stop.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2, 60)

    async def _session(self, stop: asyncio.Event) -> None:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(HOST, PORT, ssl=True), timeout=15
        )
        stopping = asyncio.ensure_future(stop.wait())
        try:
            nick = f"justinfan{random.randint(10000, 99999)}"
            writer.write(b"CAP REQ :twitch.tv/tags twitch.tv/commands\r\n")
            writer.write(b"PASS SCHMOOPIIE\r\n")
            writer.write(f"NICK {nick}\r\n".encode())
            for i in range(0, len(self.channels), 10):
                chunk = ",".join(f"#{c}" for c in self.channels[i : i + 10])
                writer.write(f"JOIN {chunk}\r\n".encode())
            await writer.drain()
            self.connected = True
            self._writer = writer
            log.info("Chat conectado a %d canales", len(self.channels))
            if self.down_since is not None:
                off = time.time() - self.down_since
                diag.event("chat", f"Chat conectado de nuevo tras {off:.0f} s sin conexión",
                           level="aviso" if off > 30 else "info", component="chat",
                           details={"segundos_sin_chat": round(off, 1), "desconexiones": self.disconnects})
            else:
                diag.event("chat", f"Chat conectado a {len(self.channels)} canales", component="chat")
            self.down_since = None

            while not stop.is_set():
                # Se espera a la vez una línea del chat y la orden de parar: en un chat sin
                # mensajes, esperar solo la línea dejaba el programa colgado al apagarlo
                # (hasta el siguiente PING de Twitch, cada 5 minutos).
                read = asyncio.ensure_future(reader.readline())
                done, _ = await asyncio.wait({read, stopping}, timeout=400, return_when=asyncio.FIRST_COMPLETED)
                if read not in done:
                    read.cancel()
                    if stop.is_set():
                        break
                    raise asyncio.TimeoutError("400 s sin datos del chat")
                raw = read.result()
                if not raw:
                    raise ConnectionError("el servidor cerró la conexión")
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if line.startswith("PING"):
                    writer.write(("PONG" + line[4:] + "\r\n").encode())
                    await writer.drain()
                    continue
                if " RECONNECT" in line[:80]:
                    raise ConnectionError("Twitch pidió reconectar")
                msg = parse_privmsg(line)
                if msg is None:
                    continue
                self.messages += 1
                self.per_channel[msg.channel] += 1
                try:
                    res = self.on_message(msg)
                    if asyncio.iscoroutine(res):
                        await res
                except Exception:  # un fallo al guardar un mensaje no puede cortar el chat
                    log.exception("[%s] error tratando un mensaje del chat: %r", msg.channel, msg.text[:200])
        finally:
            stopping.cancel()
            self.connected = False
            self._writer = None
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
