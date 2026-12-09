"""Detección de códigos con formato PSN (XXXX-XXXX-XXXX) en texto de chat u OCR, y de códigos de
Xbox / Microsoft (XXXXX-XXXXX-XXXXX-XXXXX-XXXXX) en los canales que lo piden."""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, unquote, urlsplit

# Guiones que aparecen en chats y que el OCR suele devolver.
_DASHES = "-‐‑‒–—―−"
# Con letra pequeña (una tarjeta física en cámara) el OCR lee a veces el guion como un
# punto: "7KQ2-MX4P.9RTB". Se acepta solo pegado entre bloques, sin espacios; los falsos
# positivos con punto ("JamesWeb. 15Kk", enlaces) ya los paran otras reglas.
_DOTS = ".·"
_SEP = rf"(\s*[{re.escape(_DASHES)}]\s*|[{re.escape(_DOTS)}]|\s|)"
# Con lookahead para encontrar candidatos solapados: en "CODE 7KQ2-MX4P-9RTB" hay que
# probar tanto "CODE 7KQ2-MX4P" como "7KQ2-MX4P-9RTB".
_PATTERN = re.compile(
    rf"(?<![A-Z0-9])(?=(([A-Z0-9]{{4}}){_SEP}([A-Z0-9]{{4}}){_SEP}([A-Z0-9]{{4}}))(?![A-Z0-9]))"
)
_SEP_RANK = {"dash": 2, "none": 1, "space": 0}
# "Report Code: XPXV-2DJP-PH22-MRMG" (4 bloques) no es un código PSN: si hay más bloques
# pegados con guion delante o detrás, se descarta.
_LONGER_AFTER = re.compile(rf"\s*[{re.escape(_DASHES)}]\s*[A-Z0-9]")
_LONGER_BEFORE = re.compile(rf"[A-Z0-9]\s*[{re.escape(_DASHES)}]\s*$")
_URL = re.compile(r"https?://\S+|www\.\S+|\S*/\S*", re.IGNORECASE)  # y cualquier cosa con "/"
_MENTION = re.compile(r"@\w+")
# En un QR lo normal es un enlace de canje con el código dentro ("...?voucherCode=XXXXXXXXXXXX").
_QR_LINK = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_CODE_PARAMS = {"code", "codigo", "vouchercode", "voucher", "redeemcode", "redeem", "promocode", "pin"}
_CLEAR_LOWER = set("abdefghijlmnqrty")
_WORD_NUMBER = re.compile(r"^(?:[A-Z]+[0-9]+|[0-9]+[A-Z]+)$")

# Confusiones típicas del OCR. Solo se aplican si el carácter leído NO está en el
# alfabeto configurado y el sustituto sí lo está.
_CONFUSIONS = {
    "O": "0", "Q": "0", "D": "0", "I": "1", "L": "1", "Z": "2", "S": "5",
    "B": "8", "G": "6", "T": "7", "0": "O", "1": "I", "5": "S", "8": "B",
    "2": "Z", "6": "G",
}


@dataclass(frozen=True)
class Candidate:
    code: str  # siempre con guiones: XXXX-XXXX-XXXX (PSN) o XXXXX-XXXXX-XXXXX-XXXXX-XXXXX (Xbox)
    raw: str  # el texto tal cual se encontró
    sep: str  # "dash", "none", "space"


# --------------------------------------------------------------------------- #
# Xbox / Microsoft: 25 caracteres en 5 bloques de 5
# --------------------------------------------------------------------------- #
XBOX_GROUPS, XBOX_GROUP = 5, 5
_XBOX_PATTERN = re.compile(
    r"(?<![A-Z0-9])(?=(" + _SEP.join([r"([A-Z0-9]{5})"] * XBOX_GROUPS) + r")(?![A-Z0-9]))"
)


def is_xbox(code: str) -> bool:
    """¿Es un código de Xbox (5 bloques de 5), con o sin guiones?"""
    return len(code.replace("-", "")) == XBOX_GROUPS * XBOX_GROUP


def format_code(key: str) -> str:
    """Pone los guiones a un código sin ellos: 4-4-4 (PSN) o 5-5-5-5-5 (Xbox)."""
    size = XBOX_GROUP if len(key) == XBOX_GROUPS * XBOX_GROUP else 4
    return "-".join(key[i : i + size] for i in range(0, len(key), size))


def extract_xbox(text: str, require_dashes: bool = False, from_ocr: bool = False) -> list[Candidate]:
    """Códigos de Xbox en un texto. Con guiones (o con alguno que el OCR se haya comido) siempre;
    con espacios o todo junto solo si require_dashes=False. Son 25 caracteres al azar: con las mismas
    reglas que los de PSN (letras y números, sin palabras en minúscula) casi no hay falsos positivos."""
    clean = _MENTION.sub(" ", _URL.sub(" ", text))
    upper = "".join(u if len(u := c.upper()) == 1 else c for c in clean)
    found: dict[str, Candidate] = {}
    for m in _XBOX_PATTERN.finditer(upper):
        full = m.group(1)
        groups = m.groups()[1::2][:XBOX_GROUPS]
        seps = m.groups()[2::2][: XBOX_GROUPS - 1]
        real = [any(c in _DASHES for c in s) for s in seps]
        dash = [r or (s != "" and s in _DOTS) for r, s in zip(real, seps)]
        if all(dash) or (sum(real) >= 2 and all(d or s == "" for d, s in zip(dash, seps))):
            sep = "dash"  # todos con guion, o alguno que el OCR se comió
        elif all(s == "" for s in seps):
            sep = "none"
        elif all(s and not d for s, d in zip(seps, dash)):
            sep = "space"
        else:
            continue
        if require_dashes and sep != "dash":
            continue
        start, end = m.start(), m.start() + len(full)
        if _LONGER_AFTER.match(upper, end) or _LONGER_BEFORE.search(upper[max(0, start - 8) : start]):
            continue
        key = "".join(groups)
        raw = clean[start:end]
        if not (any(c.isdigit() for c in key) and any(c.isalpha() for c in key)):
            continue
        if len(set(key)) < 8 or max(key.count(c) for c in set(key)) > 6:
            continue
        if (from_ocr or sep != "dash") and any(c in _CLEAR_LOWER for c in raw):
            continue
        found.setdefault(format_code(key), Candidate(format_code(key), raw, sep))
    return list(found.values())


class CodeExtractor:
    def __init__(self, alphabet: str, require_letters_and_digits: bool = True):
        self.alphabet = set(alphabet.upper())
        self.require_mix = require_letters_and_digits

    def _normalize(self, chars: str) -> str | None:
        out = []
        for ch in chars:
            if ch not in self.alphabet:
                ch = _CONFUSIONS.get(ch, ch)
                if ch not in self.alphabet:
                    return None
            out.append(ch)
        return "".join(out)

    @staticmethod
    def _sep_kind(s1: str, s2: str) -> str:
        real = [any(c in _DASHES for c in s) for s in (s1, s2)]   # un guion de verdad
        dash = [r or (s != "" and s in _DOTS) for r, s in zip(real, (s1, s2))]  # o un punto (guion mal leído)
        if all(dash) or (any(real) and "" in (s1, s2)):
            # Los dos separadores, o un guion de verdad y el otro que se lo ha comido el OCR.
            # Un punto suelto no basta: "FORTALEZ.3ELL" (un rótulo de un juego) no es un código.
            return "dash"
        if s1 == "" and s2 == "":
            return "none"
        if s1 and s2 and not any(dash):
            return "space"
        return "mixed"  # "MAP1- HALF TIME", "ABCD EFGHIJKL": un código real no mezcla

    def _plausible(self, code12: str, raw: str, groups: tuple[str, str, str], sep: str, from_ocr: bool) -> bool:
        has_digit = any(c.isdigit() for c in code12)
        has_alpha = any(c.isalpha() for c in code12)
        if self.require_mix and not (has_digit and has_alpha):
            return False
        if len(set(code12)) < 6:  # AAAA-AAAA-1111 y similares
            return False
        if max(code12.count(c) for c in set(code12)) > 4:
            return False
        if from_ocr and any(c in _CLEAR_LOWER for c in raw):
            # Un código en pantalla está en mayúsculas; el OCR no se inventa una "e" o una "m".
            return False
        if sep != "dash":
            # Nombres de usuario: "Emmanuel1989", "KingCookie15"... llevan minúsculas.
            # (Ignoramos letras que en minúscula tienen la misma forma: c o s v w x z k p u.)
            if any(c in _CLEAR_LOWER for c in raw):
                return False
            # Palabra + número ("ABONNIERTIM1", "PLAYER2024AB"): un código real no es así.
            if _WORD_NUMBER.match(code12):
                return False
        if sep == "space":
            # "HOLA 2024 CHAT" no es un código: con espacios pedimos números en 2 grupos.
            if sum(any(c.isdigit() for c in g) for g in groups) < 2:
                return False
        return True

    def extract(self, text: str, require_dashes: bool = False, from_ocr: bool = False) -> list[Candidate]:
        """Busca códigos en un texto. require_dashes=True solo acepta XXXX-XXXX-XXXX.
        from_ocr=True aplica las reglas de pantalla (sin minúsculas claras)."""
        clean = _MENTION.sub(" ", _URL.sub(" ", text))
        # upper() carácter a carácter sin cambiar la longitud ("ß" -> "SS" descuadraría el texto)
        upper = "".join(u if len(u := c.upper()) == 1 else c for c in clean)
        options = []
        for m in _PATTERN.finditer(upper):
            full, g1, s1, g2, s2, g3 = m.groups()
            sep = self._sep_kind(s1, s2)
            if sep == "mixed" or (require_dashes and sep != "dash"):
                continue
            code12 = self._normalize(g1 + g2 + g3)
            if code12 is None:
                continue
            start, end = m.start(), m.start() + len(full)
            if _LONGER_AFTER.match(upper, end) or _LONGER_BEFORE.search(upper[max(0, start - 8) : start]):
                continue
            raw = clean[start:end]
            groups = (code12[0:4], code12[4:8], code12[8:12])
            if not self._plausible(code12, raw, groups, sep, from_ocr):
                continue
            digit_groups = sum(any(c.isdigit() for c in g) for g in groups)
            code = "-".join(groups)
            options.append(((_SEP_RANK[sep], digit_groups), start, end, Candidate(code, raw, sep)))

        # Si dos candidatos se pisan ("CODE 7KQ2 MX4P 9RTB"), gana el más creíble.
        options.sort(key=lambda o: (-o[0][0], -o[0][1], o[1]))
        taken: list[tuple[int, int]] = []
        found: dict[str, Candidate] = {}
        for _, start, end, cand in options:
            if any(start < e and s < end for s, e in taken):
                continue
            taken.append((start, end))
            found.setdefault(cand.code, cand)
        return list(found.values())

    def extract_qr(self, text: str) -> list[Candidate]:
        """Códigos en el texto de un QR. Como `extract`, y además mira dentro de los enlaces, que es
        lo que suele llevar un QR (en el chat no se mira dentro de un enlace: solo da falsos positivos).
        De un enlace se acepta:
        - un código con sus guiones en la ruta o en cualquier parámetro;
        - el valor entero de un parámetro que se llame como un código (code, voucherCode...),
          aunque vaya sin guiones: "...?voucherCode=7KQ2MX4P9RTB"."""
        found = {c.code: c for c in self.extract(text)}
        for link in _QR_LINK.findall(text):
            link = link.rstrip(".,;:!?)]}>\"'")
            parts = urlsplit(link if "://" in link else "//" + link)
            pieces: list[tuple[str | None, str]] = [(None, unquote(seg)) for seg in parts.path.split("/") if seg]
            for chunk in (parts.query, parts.fragment):
                pieces += parse_qsl(chunk) if "=" in chunk else [(None, unquote(chunk))] if chunk else []
            for key, value in pieces:
                for cand in self.extract(value, require_dashes=True):
                    found.setdefault(cand.code, cand)
                compact = re.sub(r"[\s\-]", "", value)
                if key and key.lower() in _CODE_PARAMS and len(compact) == 12 and compact.isascii() and compact.isalnum():
                    for cand in self.extract(compact):
                        found.setdefault(cand.code, cand)
        return list(found.values())
