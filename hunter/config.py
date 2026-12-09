"""Carga de config.toml en dataclasses con valores por defecto."""
from __future__ import annotations

import json
import re
import tomllib
import typing
from dataclasses import dataclass, field, fields, replace
from pathlib import Path


@dataclass
class CodesCfg:
    alphabet: str = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    require_letters_and_digits: bool = True


# Cuentas oficiales de Twitch y de empresas grandes de videojuegos que pueden regalar códigos en el
# chat de otros canales (en su propio canal ya son de fiar por ser el streamer). Son los nombres de
# usuario de sus canales oficiales; si alguno no encaja, se quita en el panel (Ajustes).
OFFICIAL_ACCOUNTS = (
    "twitch", "twitchgaming", "twitchrivals",                 # Twitch
    "playstation", "xbox", "nintendo",                        # consolas
    "ubisoft", "riotgames", "rockstargames", "bethesda",      # editoras
    "thegameawards", "summergamefest",                        # eventos
)


@dataclass
class ChatCfg:
    enabled: bool = True
    # Insignias del chat de las que fiarse. «staff» es la del personal de Twitch (la pone Twitch y no
    # se puede falsificar); «admin» y «global_mod» son las antiguas del personal.
    trusted: list[str] = field(default_factory=lambda: ["broadcaster", "moderator", "vip", "staff", "admin", "global_mod"])
    # Cuentas concretas de las que fiarse en cualquier canal, por su nombre de usuario exacto
    trusted_users: list[str] = field(default_factory=lambda: list(OFFICIAL_ACCOUNTS))
    save_untrusted: bool = True
    require_dashes: bool = False
    save_all: bool = True  # guardar todo el chat de todos (data/chat/AAAA-MM-DD/canal.jsonl) para analizarlo
    # Tus cuentas de Twitch: si el streamer, un moderador o su bot te nombra (has ganado un sorteo,
    # «abre susurros»...), el programa pita y saca un aviso encima de todo
    my_accounts: list[str] = field(default_factory=list)


FPS_BUDGET = 60
MIN_FPS = 3
BOOST_FPS = 15


@dataclass
class ChannelCfg:
    name: str
    chat: bool = True
    screen: bool = True
    quality: str = ""
    fps: float = 0
    zone: list[float] = field(default_factory=list)
    paused: bool = False  # en pausa: sigue en la lista con sus ajustes, pero no se mira nada de él
    # Lecturas iguales que hacen falta para dar por bueno un código de su pantalla (0 = las de [screen]).
    # Con 1, se acepta a la primera solo si el OCR está muy seguro (si no, se espera a la segunda).
    min_reads: int = 0

    def is_default(self) -> bool:
        return self == ChannelCfg(self.name)

    def to_toml(self) -> str:
        if self.is_default():
            return f'"{self.name}"'
        parts = [f'name = "{self.name}"']
        if self.paused:
            parts.append("paused = true")
        if not self.chat:
            parts.append("chat = false")
        if not self.screen:
            parts.append("screen = false")
        if self.quality:
            parts.append(f'quality = "{self.quality}"')
        if self.fps:
            parts.append(f"fps = {self.fps:g}")
        if self.min_reads:
            parts.append(f"min_reads = {self.min_reads}")
        if self.zone:
            parts.append("zone = [" + ", ".join(f"{v:.3f}".rstrip("0").rstrip(".") or "0" for v in self.zone) + "]")
        return "{ " + ", ".join(parts) + " }"


def clean_zone(zone) -> list[float]:
    if not zone:
        return []
    if not isinstance(zone, (list, tuple)) or len(zone) != 4 or any(
            isinstance(v, bool) or not isinstance(v, (int, float)) for v in zone):
        raise ValueError("La zona son 4 números: [izquierda, arriba, derecha, abajo], de 0 a 1")
    x0, y0, x1, y1 = (min(1.0, max(0.0, round(float(v), 3))) for v in zone)
    if x1 - x0 < MIN_ZONE or y1 - y0 < MIN_ZONE:
        raise ValueError("La zona es demasiado pequeña (mínimo un 5 % de ancho y de alto)")
    if (x0, y0, x1, y1) == (0.0, 0.0, 1.0, 1.0):
        return []
    return [x0, y0, x1, y1]


MIN_ZONE = 0.05


@dataclass
class ScreenCfg:
    enabled: bool = True
    quality: str = "1080p60,1080p,best"
    fps_per_channel: float = 0
    frame_width: int = 1920
    frame_height: int = 1080
    hwaccel: str = "none"
    ffmpeg: str = "ffmpeg"
    low_latency: bool = True
    min_reads: int = 2
    vote_window_s: float = 15
    change_threshold: float = 6
    max_static_s: float = 1.0
    offline_retry_s: float = 60
    qr: bool = True
    require_dashes: bool = True
    processes: int = 0
    max_videos: int = 0
    auto_boost: bool = True
    max_lag_s: float = 3.0


@dataclass
class OcrCfg:
    engine: str = "fast"
    device: str = "dml"
    model: str = "tiny"
    det_side: int = 1280
    min_text_score: float = 0.5
    rec_device: str = "gpu"
    workers: int = 0
    cpu_threads: int = 1


@dataclass
class AlertCfg:
    """Qué pasa cuando se confirma un código: se copia al portapapeles y suena un aviso."""
    enabled: bool = True
    copy_to_clipboard: bool = True
    beep: bool = True


@dataclass
class XboxCfg:
    """Códigos con formato de Xbox / Microsoft (XXXXX-XXXXX-XXXXX-XXXXX-XXXXX): solo se buscan en estos
    canales (vídeo y chat), para no gastar OCR ni dar falsos positivos en los demás."""
    channels: list[str] = field(default_factory=list)


@dataclass
class StorageCfg:
    db_path: str = "data/codes.db"
    codes_dir: str = "data/codigos"
    codes_txt: str = "data/codigos.txt"
    codes_jsonl: str = "data/codigos.jsonl"
    metadata_interval_s: float = 300
    chat_context_lines: int = 15
    zones_dir: str = "data/zonas"
    views_dir: str = "data/vistas"
    # Todo lo que escriben en el chat los que pueden dar códigos, y todos los anuncios (un archivo por día)
    mod_log_dir: str = "data/chat_mods"
    chat_log_dir: str = "data/chat"  # todo el chat, si [chat] save_all


@dataclass
class Config:
    channels: list[str] = field(default_factory=list)
    codes: CodesCfg = field(default_factory=CodesCfg)
    chat: ChatCfg = field(default_factory=ChatCfg)
    screen: ScreenCfg = field(default_factory=ScreenCfg)
    ocr: OcrCfg = field(default_factory=OcrCfg)
    alert: AlertCfg = field(default_factory=AlertCfg)
    xbox: XboxCfg = field(default_factory=XboxCfg)
    storage: StorageCfg = field(default_factory=StorageCfg)
    base_dir: Path = Path(".")
    channel_cfg: dict[str, ChannelCfg] = field(default_factory=dict)
    source: Path | None = None

    def path(self, p: str) -> Path:
        q = Path(p)
        return q if q.is_absolute() else self.base_dir / q

    def channel(self, name: str) -> ChannelCfg:
        return self.channel_cfg.get(name) or ChannelCfg(name)

    def chat_channels(self) -> list[str]:
        """Los chats que se leen. Solo de Twitch: el chat de YouTube todavía no se lee."""
        return [c for c in self.channels if self.chat.enabled and self.channel(c).chat and not self.channel(c).paused
                and not is_youtube(c)]

    def screen_channels(self) -> list[str]:
        return [c for c in self.channels if self.screen.enabled and self.channel(c).screen and not self.channel(c).paused]

    def wants_xbox(self, name: str) -> bool:
        """¿Se buscan también códigos de Xbox en este canal?"""
        return name in self.xbox.channels

    def paused_channels(self) -> list[str]:
        return [c for c in self.channels if self.channel(c).paused]

    def video_slots(self) -> int:
        n = len(self.screen_channels())
        return min(n, self.screen.max_videos) if self.screen.max_videos > 0 else n

    def auto_fps(self) -> float:
        return float(max(MIN_FPS, min(10, FPS_BUDGET // max(1, self.video_slots()))))

    def plan_fps(self, scores: dict[str, float] | None = None) -> dict[str, float]:
        chans = self.screen_channels()
        scores = scores if (scores and self.screen.auto_boost) else {}
        weight = {c: 1 + min(4.0, max(0.0, scores.get(c, 0.0))) / 2 for c in chans}
        total = sum(weight.values()) * self.video_slots() / max(1, len(chans))
        out = {}
        for c in chans:
            fixed = self.channel(c).fps or self.screen.fps_per_channel
            if fixed:
                out[c] = float(fixed)
                continue
            top = BOOST_FPS if scores.get(c, 0) > 0 else 10
            out[c] = float(max(MIN_FPS, min(top, int(FPS_BUDGET * weight[c] / max(total, 1e-9)))))
        return out

    def screen_for(self, name: str, fps: float | None = None) -> ScreenCfg:
        ch = self.channel(name)
        return replace(
            self.screen,
            quality=ch.quality or self.screen.quality,
            fps_per_channel=fps or ch.fps or self.screen.fps_per_channel or self.auto_fps(),
        )


_KIND_TEXT = {bool: "sí o no (true / false)", int: "un número entero", float: "un número", str: "un texto entre comillas"}


def _checked(value, kind, where: str):
    """Comprueba el tipo de una opción (y pasa los enteros a decimal donde toca)."""
    origin = typing.get_origin(kind)
    if origin is list:
        (inner,) = typing.get_args(kind)
        if not isinstance(value, list):
            raise ValueError(f"{where} tiene que ser una lista de {'números' if inner is float else 'textos'}")
        return [_checked(v, inner, where) for v in value]
    if kind is float and isinstance(value, int) and not isinstance(value, bool):
        return float(value)
    if kind in _KIND_TEXT and (not isinstance(value, kind) or (kind is not bool and isinstance(value, bool))):
        raise ValueError(f"{where} tiene que ser {_KIND_TEXT[kind]} (ahora vale {value!r})")
    return value


def _fill(cls, data: dict, section: str, check_types: bool = True):
    known = {f.name for f in fields(cls)}
    unknown = set(data) - known
    if unknown:
        raise ValueError(f"Opciones desconocidas en [{section}]: {', '.join(sorted(unknown))}")
    if check_types:
        hints = typing.get_type_hints(cls)
        data = {k: _checked(v, hints[k], f"[{section}] {k}") for k, v in data.items()}
    return cls(**data)


def _channels(items) -> dict[str, ChannelCfg]:
    if not isinstance(items, list):
        raise ValueError("channels tiene que ser una lista: channels = [\"canal1\", \"canal2\"]")
    out: dict[str, ChannelCfg] = {}
    for item in items:
        data = {"name": item} if isinstance(item, str) else item
        if not isinstance(data, dict) or not isinstance(data.get("name"), str):
            raise ValueError(f'Canal mal escrito en channels: {item!r}. Es "canal" o {{ name = "canal", chat = false }}')
        name = data["name"].strip().lower().lstrip("#")
        if not name:
            continue
        ch = _fill(ChannelCfg, {**data, "name": name}, f"channels: {name}", check_types=False)
        for key, kind in (("chat", bool), ("screen", bool), ("paused", bool), ("quality", str), ("fps", (int, float)),
                          ("min_reads", int)):
            if not isinstance(getattr(ch, key), kind) or (kind is not bool and isinstance(getattr(ch, key), bool)):
                raise ValueError(f"Canal {name}: «{key}» tiene un valor que no vale")
        if not 0 <= ch.min_reads <= 10:
            raise ValueError(f"Canal {name}: min_reads va de 1 a 10 (0 = el de [screen])")
        try:
            ch.zone = clean_zone(ch.zone)
        except ValueError as e:
            raise ValueError(f"Canal {name}: {e}") from None
        out[name] = ch
    return out


def load_config(path: str | Path) -> Config:
    path = Path(path)
    raw = tomllib.loads(path.read_text(encoding="utf-8-sig"))

    channel_cfg = _channels(raw.pop("channels", []))
    channels = list(channel_cfg)
    sections = {
        "codes": CodesCfg,
        "chat": ChatCfg,
        "screen": ScreenCfg,
        "ocr": OcrCfg,
        "alert": AlertCfg,
        "xbox": XboxCfg,
        "storage": StorageCfg,
    }
    kwargs = {}
    for name, cls in sections.items():
        kwargs[name] = _fill(cls, raw.pop(name, {}), name)
    if raw:
        raise ValueError(f"Secciones desconocidas en el config: {', '.join(sorted(raw))}")

    cfg = Config(channels=channels, channel_cfg=channel_cfg, base_dir=path.resolve().parent,
                 source=path.resolve(), **kwargs)
    if cfg.screen.fps_per_channel < 0 or any(c.fps < 0 for c in channel_cfg.values()):
        raise ValueError("Las fotos por segundo no pueden ser negativas (0 = automático)")
    if isinstance(cfg.screen.max_videos, bool) or not isinstance(cfg.screen.max_videos, int) or cfg.screen.max_videos < 0:
        raise ValueError("[screen] max_videos tiene que ser un número entero (0 = sin límite)")
    lag = cfg.screen.max_lag_s
    if isinstance(lag, bool) or not isinstance(lag, (int, float)) or lag < 0:
        raise ValueError("[screen] max_lag_s tiene que ser un número de segundos (0 = no reconectar nunca)")
    cfg.codes.alphabet = "".join(dict.fromkeys(cfg.codes.alphabet.upper()))
    cfg.chat.trusted = [t.lower() for t in cfg.chat.trusted]
    if not isinstance(cfg.chat.trusted_users, list) or not all(isinstance(u, str) for u in cfg.chat.trusted_users):
        raise ValueError('[chat] trusted_users tiene que ser una lista de nombres: ["twitch", "playstation"]')
    cfg.chat.trusted_users = list(dict.fromkeys(u.strip().lower().lstrip("@") for u in cfg.chat.trusted_users if u.strip()))
    cfg.chat.my_accounts = list(dict.fromkeys(u.strip().lower().lstrip("@") for u in cfg.chat.my_accounts if u.strip()))
    if cfg.ocr.device not in ("dml", "cuda", "cpu"):
        raise ValueError('[ocr] device tiene que ser "dml", "cuda" o "cpu"')
    if cfg.ocr.model not in ("tiny", "small"):
        raise ValueError('[ocr] model tiene que ser "tiny" o "small"')
    if cfg.ocr.rec_device not in ("cpu", "gpu"):
        raise ValueError('[ocr] rec_device tiene que ser "cpu" o "gpu"')
    if cfg.ocr.engine not in ("fast", "rapidocr"):
        raise ValueError('[ocr] engine tiene que ser "fast" o "rapidocr"')
    cfg.xbox.channels = list(dict.fromkeys(c.strip().lower().lstrip("#") for c in cfg.xbox.channels if c.strip()))
    return cfg


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return f"{value:g}"
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{json.dumps(str(k), ensure_ascii=False)} = {_toml_value(v)}"
                                for k, v in value.items()) + " }" if value else "{}"
    return json.dumps(str(value), ensure_ascii=False)


def set_options(path: str | Path, section: str, values: dict) -> None:
    path = Path(path)
    text = path.read_text(encoding="utf-8-sig")
    head = re.compile(rf"^\[{re.escape(section)}\][ \t]*$", re.MULTILINE)
    if not head.search(text):
        text = text.rstrip("\n") + f"\n\n[{section}]\n"
    start = head.search(text).end()
    nxt = re.search(r"^\[", text[start:], re.MULTILINE)
    end = start + nxt.start() if nxt else len(text)
    body = text[start:end]
    for key, value in values.items():
        line = f"{key} = {_toml_value(value)}"
        pat = re.compile(rf"^{re.escape(key)}[ \t]*=.*$", re.MULTILINE)
        if pat.search(body):
            body = pat.sub(lambda _m: line, body, count=1)
        else:
            body = "\n" + line + (body if body.startswith("\n") else "\n" + body)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text[:start] + body + text[end:], encoding="utf-8")
    load_config(tmp)
    tmp.replace(path)


# Un canal de Twitch es su nombre («rubius»); uno de YouTube, su identificador con @ («@ibai»),
# como lo enseña YouTube. La @ no puede salir en un nombre de Twitch, así que nunca se confunden.
CHANNEL_RE = re.compile(r"^(?:[a-z0-9_]{2,25}|@[a-z0-9._-]{3,30})$")
_YOUTUBE_HANDLE = re.compile(r"^(?:https?://)?(?:www\.|m\.)?youtube\.com/(@[^/?#\s]+)")
_YOUTUBE_OTHER = re.compile(r"^(?:https?://)?(?:www\.|m\.)?(?:youtube\.com|youtu\.be)/")


def is_youtube(channel: str) -> bool:
    return channel.startswith("@")


def platform(channel: str) -> str:
    return "YouTube" if is_youtube(channel) else "Twitch"


def stream_url(channel: str) -> str:
    """Lo que se le pasa a streamlink: el directo de ese canal (en YouTube, el que tenga ahora)."""
    return f"https://www.youtube.com/{channel}/live" if is_youtube(channel) else f"https://www.twitch.tv/{channel}"


def channel_page(channel: str) -> str:
    return f"https://www.youtube.com/{channel}" if is_youtube(channel) else f"https://www.twitch.tv/{channel}"


def normalize_channel(name: str) -> str:
    """Lo que se escribe o se pega en «Añadir canal»: un nombre o enlace de Twitch, o un @canal o
    enlace de canal de YouTube."""
    raw = name.strip().lower()
    youtube = _YOUTUBE_HANDLE.match(raw)
    if youtube:
        name = youtube.group(1)
    elif _YOUTUBE_OTHER.match(raw):
        raise ValueError("De YouTube, pega el enlace del canal (youtube.com/@nombre), no el de un vídeo: "
                         "con el canal se mira cualquier directo que haga")
    elif raw.startswith("@"):
        name = raw
    else:
        name = re.sub(r"^(https?://)?(www\.|m\.)?twitch\.tv/", "", raw).split("/")[0].split("?")[0].lstrip("#")
    if not CHANNEL_RE.match(name):
        raise ValueError(f"«{name}» no es un canal de YouTube válido (@nombre)" if name.startswith("@")
                         else f"«{name}» no es un nombre de canal de Twitch válido")
    return name


def save_channels(path: str | Path, channels: list[str | ChannelCfg]) -> None:
    path = Path(path)
    text = path.read_text(encoding="utf-8-sig")
    items = [(c if isinstance(c, ChannelCfg) else ChannelCfg(c)).to_toml() for c in channels]
    if any(i.startswith("{") for i in items):
        line = "channels = [\n" + "".join(f"  {i},\n" for i in items) + "]"
    else:
        line = "channels = [" + ", ".join(items) + "]"
    span = _channels_span(text)
    new = text[:span[0]] + line + text[span[1]:] if span else line + "\n" + text
    tmp = path.with_suffix(".tmp")
    tmp.write_text(new, encoding="utf-8")
    load_config(tmp)
    tmp.replace(path)


def _channels_span(text: str) -> tuple[int, int] | None:
    m = re.search(r"^channels[ \t]*=[ \t]*\[", text, re.MULTILINE)
    if not m:
        return None
    depth, i, quote = 1, m.end(), None
    while i < len(text) and depth:
        c = text[i]
        if quote:
            quote = None if c == quote else quote
        elif c in "\"'":
            quote = c
        elif c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
        i += 1
    return (m.start(), i) if depth == 0 else None