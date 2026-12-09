"""Votación entre frames: un código de pantalla solo se da por bueno cuando varias
lecturas coinciden carácter a carácter. Así se corrigen los fallos sueltos del OCR."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from .codes import format_code
from .util import iso


def _slack(length: int) -> int:
    """Caracteres que puede fallar una lectura y seguir contando: los códigos de Xbox (25) tienen el
    doble de letras que los de PSN (12), así que el doble de sitios donde el OCR puede fallar una."""
    return 1 if length <= 12 else 2


def hamming(a: str, b: str) -> int:
    return sum(x != y for x, y in zip(a, b)) + abs(len(a) - len(b))


MAX_READS = 60  # lecturas que se guardan por código (antes crecía sin límite si el código seguía en pantalla)
# Con min_reads = 1 un código se acepta a la primera solo si el OCR lo leyó con esta confianza o más; si
# no, se espera a una segunda lectura igual. Los de Rubius (18-11-2026) salían con 0,95-0,98.
SURE_SCORE = 0.93


@dataclass
class _Cluster:
    reads: list[tuple[str, float, float, str]] = field(default_factory=list)  # código, confianza, hora, texto
    first_t: float = 0.0
    last_t: float = 0.0
    emitted: bool = False
    total_reads: int = 0          # todas las lecturas, aunque solo se guarden las últimas MAX_READS
    best_score: float = -1.0
    best_ctx: object = None       # lo que acompaña a la mejor lectura (el recorte de la foto, para el diagnóstico)

    def consensus(self) -> tuple[str, bool]:
        """Devuelve (código por mayoría, si cada posición tiene una mayoría clara)."""
        length = len(self.reads[0][0])
        chars, clear = [], True
        for i in range(length):
            weights: Counter[str] = Counter()
            for code, score, _t, _txt in self.reads:
                weights[code[i]] += 1 + score * 1e-3  # el score solo desempata
            ranked = weights.most_common(2)
            chars.append(ranked[0][0])
            if len(ranked) > 1 and int(ranked[0][1]) <= int(ranked[1][1]):
                clear = False
        return "".join(chars), clear

    def info(self) -> dict:
        cons, _ = self.consensus()
        distinct = Counter(code for code, *_ in self.reads)
        return {
            "lecturas_totales": max(self.total_reads, len(self.reads)),
            "primera_lectura": iso(self.first_t),
            "ultima_lectura": iso(self.last_t),
            "lecturas_distintas": {format_code(k): n for k, n in distinct.most_common()},
            "lecturas_iguales_al_resultado": sum(1 for code, *_ in self.reads if code == cons),
            "lecturas": [
                {"hora": iso(t), "leido": format_code(c), "confianza": round(s, 4), "texto_ocr": txt}
                for c, s, t, txt in self.reads[-20:]
            ],
        }


class Voter:
    def __init__(self, min_reads: int = 2, window_s: float = 15, max_dist: int = 2):
        self.min_reads = max(1, int(min_reads))
        self.window_s = window_s
        self.max_dist = max_dist
        self._clusters: list[_Cluster] = []
        self.last_confirmed: _Cluster | None = None
        self._dropped: list[_Cluster] = []  # lecturas que caducaron sin llegar a confirmarse

    def _expire(self, now: float) -> None:
        keep = []
        for c in self._clusters:
            if now - c.last_t <= self.window_s:
                keep.append(c)
            elif not c.emitted and len(self._dropped) < 50:
                self._dropped.append(c)
        self._clusters = keep

    def take_dropped(self) -> list[_Cluster]:
        """Grupos de lecturas que se han olvidado sin confirmar ningún código (para el diagnóstico:
        «el OCR vio algo parecido a un código, pero no lo bastante claro»)."""
        out, self._dropped = self._dropped, []
        return out

    def has_pending(self, now: float) -> bool:
        """Hay algún código leído que aún no se ha confirmado."""
        self._expire(now)
        return any(not c.emitted for c in self._clusters)

    def add(self, code: str, score: float, now: float, text: str = "", ctx: object = None) -> str | None:
        """Añade una lectura. Devuelve el código confirmado (una sola vez) o None.
        `ctx` se guarda con la mejor lectura de cada grupo (no influye en la votación)."""
        self._expire(now)
        key = code.replace("-", "")
        limit = self.max_dist * _slack(len(key))
        best, best_d = None, limit + 1
        for c in self._clusters:
            d = hamming(key, c.consensus()[0])
            if d < best_d:
                best, best_d = c, d
        if best is None:
            best = _Cluster(first_t=now)
            self._clusters.append(best)
        best.reads.append((key, score, now, text))
        if len(best.reads) > MAX_READS:
            del best.reads[0]
        best.total_reads += 1
        best.last_t = now
        if ctx is not None and score > best.best_score:
            best.best_score, best.best_ctx = score, ctx

        if best.emitted:
            return None
        cons, clear = best.consensus()
        support = sum(1 for k, *_ in best.reads if hamming(k, cons) <= _slack(len(cons)))
        need = self.min_reads
        if need == 1 and not any(k == cons and s >= SURE_SCORE for k, s, *_ in best.reads):
            need = 2  # a la primera solo si está muy seguro de esa lectura exacta
        if clear and support >= need:
            best.emitted = True
            self.last_confirmed = best
            return format_code(cons)
        return None

    def last_info(self) -> dict:
        return self.last_confirmed.info() if self.last_confirmed else {}
