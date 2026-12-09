"""Canales con min_reads = 1 (Rubius): un código se acepta a la primera lectura si el OCR está muy seguro."""
import time

import numpy as np
import pytest

from hunter.app import plan_channels
from hunter.config import ScreenCfg, load_config
from hunter.ocr import Read
from hunter.scanner import ScreenScanner
from hunter.voting import SURE_SCORE, Voter


def test_a_la_primera_solo_si_esta_muy_seguro():
    t = time.time()
    assert Voter(min_reads=1).add("F355-HPQJ-B5B8", 0.975, t) == "F355-HPQJ-B5B8"
    v = Voter(min_reads=1)
    assert v.add("F355-HPQJ-B5B8", SURE_SCORE - 0.1, t) is None          # dudosa: espera a la segunda
    assert v.add("F355-HPQJ-B5B8", SURE_SCORE - 0.1, t + 0.05) == "F355-HPQJ-B5B8"
    assert Voter(min_reads=2).add("F355-HPQJ-B5B8", 0.99, t) is None     # el resto de canales, como siempre


def test_config_del_canal_y_el_plan(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('channels = [{ name = "rubius", fps = 20, min_reads = 1 }, "otro"]\n', encoding="utf-8")
    cfg = load_config(p)
    assert cfg.channel("rubius").min_reads == 1
    assert 'min_reads = 1' in cfg.channel("rubius").to_toml() and "fps = 20" in cfg.channel("rubius").to_toml()
    plan = plan_channels(cfg, {})
    assert plan["rubius"]["min_reads"] == 1 and plan["rubius"]["fps"] == 20 and plan["otro"]["min_reads"] == 2
    p.write_text('channels = [{ name = "rubius", min_reads = 50 }]\n', encoding="utf-8")
    with pytest.raises(ValueError, match="min_reads"):
        load_config(p)


class OneRead:
    def timed_scan(self, view, H):
        return [Read("F355-HPQJ-B5B8", 0.975, "CODIGO:F355-HPQJ-B5B8", (1431, 756, 357, 40), "ocr")], 5.0


class Stream:
    def latest(self):
        return np.zeros((108, 192, 3), np.uint8), 1, time.time()

    def info(self):
        return {}


class Sink:
    def __init__(self):
        self.codes = []

    def report(self, **kw):
        self.codes.append(kw["code"])
        return True


def test_el_escaner_usa_las_lecturas_de_cada_canal():
    sink = Sink()
    sc = ScreenScanner({}, lambda: OneRead(), 1, ScreenCfg(min_reads=2), sink)
    sc.set_min_reads("rubius", 1)                       # se pone antes de que el canal arranque
    for ch in ("rubius", "otro"):
        sc.add(ch, Stream())
    frame = Stream().latest()[0]
    sc._process(sc.ocrs[0], "rubius", frame, 1, time.time())
    sc._process(sc.ocrs[0], "otro", frame, 1, time.time())
    assert sink.codes == ["F355-HPQJ-B5B8"]             # rubius a la primera; «otro» aún espera la segunda
