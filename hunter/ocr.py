"""OCR de pantalla optimizado para encontrar SOLO códigos:
1) detector de texto (barato) sobre el frame reducido,
2) se juntan las cajas de una misma línea y se descartan las que no tienen forma de código,
3) el reconocimiento (lo caro) solo se ejecuta sobre esos pocos recortes,
4) regex de formato PSN. Además se buscan códigos QR."""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

import cv2
import numpy as np

from .codes import CodeExtractor, extract_xbox
from .config import OcrCfg

log = logging.getLogger("ocr")

# Forma de una línea que puede contener un código (ancho / alto de la caja).
# "CÓDIGO PSN: XXXX-XXXX-XXXX" sale ~12; las líneas más largas suelen ser chat superpuesto,
# que ya lee el lector de chat con el texto exacto.
MIN_ASPECT, MAX_ASPECT = 3.0, 22.0
MIN_HEIGHT_PX = 8
MAX_HEIGHT_FRAC = 0.25


@dataclass
class Read:
    code: str
    score: float
    text: str
    box: tuple[int, int, int, int] | None  # x, y, w, h
    kind: str  # "ocr", "qr" o "dudosa" (parece un código pero el OCR no está seguro: no vota)


def merge_line_boxes(rects: list[tuple[int, int, int, int]]) -> list[tuple[int, int, int, int]]:
    """Une cajas de la misma línea separadas por poco espacio (p. ej. '3J8N  TRNE  LRA9')."""
    rects = sorted(rects, key=lambda r: (r[1] + r[3] / 2, r[0]))
    merged: list[list[int]] = []
    for x, y, w, h in rects:
        for m in merged:
            mx, my, mw, mh = m
            overlap = min(y + h, my + mh) - max(y, my)
            same_line = overlap > 0.6 * min(h, mh) and max(h, mh) < 1.6 * min(h, mh)
            gap = max(x - (mx + mw), mx - (x + w))
            if same_line and gap < 2.5 * max(h, mh):
                nx, ny = min(x, mx), min(y, my)
                m[:] = [nx, ny, max(x + w, mx + mw) - nx, max(y + h, my + mh) - ny]
                break
        else:
            merged.append([x, y, w, h])
    return [tuple(m) for m in merged]


def find_codes(extractor: CodeExtractor, txt: str, require_dashes: bool) -> list:
    """Códigos de una línea leída por el OCR: los de PSN y los de Xbox. Los de Xbox salen en todos
    los canales; el escáner descarta los de los canales que no los piden ([xbox] channels)."""
    return (extractor.extract(txt, require_dashes=require_dashes, from_ocr=True)
            + extract_xbox(txt, require_dashes=require_dashes, from_ocr=True))


def make_ocr_factory(cfg: OcrCfg, extractor: CodeExtractor, qr: bool, require_dashes: bool):
    """Devuelve una función que da un motor de OCR a cada hilo.
    - "fast": un único motor compartido por todos los hilos del proceso (los modelos se
      cargan una vez en la GPU; con uno por hilo se llenaba la memoria de vídeo).
    - "rapidocr": el motor antiguo, uno por hilo."""
    cv2.setNumThreads(1)  # sin esto OpenCV lanza hilos en cada llamada y se pisan entre sí
    if cfg.engine == "fast":
        from .fastocr import FastOcr

        shared = FastOcr(cfg, extractor, qr=qr, require_dashes=require_dashes)
        return lambda: shared
    return lambda: ScreenOcr(cfg, extractor, qr=qr, require_dashes=require_dashes)


def scan_qr(frame: np.ndarray, extractor: CodeExtractor) -> list[Read]:
    """Códigos dentro de QR (texto exacto, no necesita votación). El QR puede llevar el código tal
    cual o un enlace de canje con el código dentro."""
    import zxingcpp

    out = []
    try:
        results = zxingcpp.read_barcodes(frame, formats=zxingcpp.BarcodeFormat.QRCode)
    except Exception:
        return out
    for r in results:
        text = r.text or ""
        box = None
        try:
            pos = r.position
            xs = [pos.top_left.x, pos.top_right.x, pos.bottom_left.x, pos.bottom_right.x]
            ys = [pos.top_left.y, pos.top_right.y, pos.bottom_left.y, pos.bottom_right.y]
            box = (min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))
        except Exception:
            pass
        for cand in extractor.extract_qr(text):
            out.append(Read(cand.code, 1.0, text, box, "qr"))
    return out


_GPU_LOCK = threading.Lock()


def _serialize_gpu_calls() -> None:
    """DirectML se cuelga (access violation) si dos hilos ejecutan modelos a la vez,
    aunque sean sesiones distintas. La parte de GPU es muy corta (~6 ms), así que la
    hacemos de uno en uno y el resto del trabajo (CPU) sigue en paralelo."""
    from rapidocr.inference_engine.onnxruntime import main as ort_main

    cls = ort_main.OrtInferSession
    if getattr(cls, "_hunter_locked", False):
        return
    original = cls.__call__

    def locked_call(self, input_content):
        is_dml = getattr(self, "_hunter_is_dml", None)
        if is_dml is None:
            is_dml = self.session.get_providers()[0] == "DmlExecutionProvider"
            self._hunter_is_dml = is_dml
        if not is_dml:  # las sesiones de CPU sí pueden ir en paralelo
            return original(self, input_content)
        with _GPU_LOCK:
            return original(self, input_content)

    cls.__call__ = locked_call
    cls._hunter_locked = True


def _force_dml_high_performance() -> None:
    """En portátiles con gráfica integrada + NVIDIA, DirectML puede coger la integrada
    (7 veces más lenta en las pruebas). Pedimos explícitamente la GPU de alto rendimiento.
    RapidOCR pasaría estas opciones como DictConfig y ONNX Runtime las rechazaría, así que
    sustituimos su método por uno que devuelve un dict normal."""
    try:
        from rapidocr.inference_engine.onnxruntime import provider_config as pc

        pc.ProviderConfig.dml_ep_cfg = lambda self: {
            "performance_preference": "high_performance",
            "device_filter": "gpu",
        }
    except Exception:
        log.warning("No se pudo forzar la GPU de alto rendimiento en DirectML")


class ScreenOcr:
    def __init__(self, cfg: OcrCfg, extractor: CodeExtractor, qr: bool = True, require_dashes: bool = True):
        from rapidocr import RapidOCR
        from rapidocr.utils.typings import ModelType, OCRVersion

        self.cfg = cfg
        self.extractor = extractor
        self.qr = qr
        self.require_dashes = require_dashes
        base = {
            "Global.log_level": "error",
            "Global.use_cls": False,
            "Det.limit_type": "max",
            "Det.limit_side_len": cfg.det_side,
            "Det.ocr_version": OCRVersion("PP-OCRv6"),
            "Det.model_type": ModelType(cfg.model),
            "Rec.ocr_version": OCRVersion("PP-OCRv6"),
            "Rec.model_type": ModelType(cfg.model),
        }

        def engine_params(device: str, cpu_threads: int | None) -> dict:
            p = dict(base)
            if device == "dml":
                p["EngineConfig.onnxruntime.use_dml"] = True
                _force_dml_high_performance()
                _serialize_gpu_calls()
            elif device == "cuda":
                p["EngineConfig.onnxruntime.use_cuda"] = True
                try:
                    import onnxruntime as ort

                    ort.preload_dlls()
                except Exception:
                    pass
            if cpu_threads:
                p["EngineConfig.onnxruntime.intra_op_num_threads"] = cpu_threads
            return p

        # Detección (una pasada por frame, tamaño fijo) en la GPU. El reconocimiento son
        # muchos recortes de tamaños distintos: DirectML los procesa mal y de uno en uno,
        # así que por defecto va a la CPU, donde varios hilos trabajan en paralelo.
        rec_device = cfg.device if cfg.rec_device == "gpu" else "cpu"
        log.info("Cargando OCR (modelo %s, detección en %s, lectura en %s)... la primera vez descarga los modelos",
                 cfg.model, cfg.device, rec_device)
        self.det_engine = RapidOCR(params=engine_params(cfg.device, None))
        if rec_device == cfg.device:
            self.rec_engine = self.det_engine
        else:
            self.rec_engine = RapidOCR(params=engine_params(rec_device, cfg.cpu_threads))
        self._warmup()
        self.provider = self._provider(self.det_engine.text_det)
        self.rec_provider = self._provider(self.rec_engine.text_rec)
        log.info("OCR listo: detección en %s, lectura en %s", self.provider, self.rec_provider)
        if cfg.device != "cpu" and self.provider == "CPUExecutionProvider":
            log.warning("No se pudo usar la GPU: el OCR va por CPU y será bastante más lento")

    def _warmup(self) -> None:
        img = np.zeros((360, 640, 3), np.uint8)
        cv2.putText(img, "AB12-CD34-EF56", (40, 200), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (255, 255, 255), 2)
        self.scan(img)

    @staticmethod
    def _provider(model) -> str:
        try:
            return model.session.session.get_providers()[0]
        except Exception:
            return "desconocido"

    def _candidate_rects(self, frame: np.ndarray, ref_h: int | None = None) -> list[tuple[int, int, int, int]]:
        H, W = frame.shape[:2]
        det = self.det_engine(frame, use_det=True, use_cls=False, use_rec=False)
        boxes = getattr(det, "boxes", None)
        if boxes is None or len(boxes) == 0:
            return []
        rects = [cv2.boundingRect(np.asarray(b, dtype=np.int32)) for b in boxes]
        out = []
        for x, y, w, h in merge_line_boxes(rects):
            if h < MIN_HEIGHT_PX or h > (ref_h or H) * MAX_HEIGHT_FRAC:
                continue
            if not (MIN_ASPECT <= w / max(h, 1) <= MAX_ASPECT):
                continue
            pad = max(2, h // 6)
            x0, y0 = max(0, x - pad), max(0, y - pad)
            x1, y1 = min(W, x + w + pad), min(H, y + h + pad)
            out.append((x0, y0, x1 - x0, y1 - y0))
        return out

    def scan(self, frame: np.ndarray, ref_h: int | None = None) -> list[Read]:
        reads: list[Read] = []
        rects = self._candidate_rects(frame, ref_h)
        if rects:
            crops = [frame[y : y + h, x : x + w] for x, y, w, h in rects]
            try:
                rec = self.rec_engine.recognize_txt(crops)
                txts, scores = rec.txts or (), rec.scores or ()
            except Exception:
                txts, scores = (), ()
            for txt, score, rect in zip(txts, scores, rects):
                kind = "ocr" if score >= self.cfg.min_text_score else "dudosa"  # «dudosa» no vota
                for cand in find_codes(self.extractor, txt, self.require_dashes):
                    reads.append(Read(cand.code, float(score), txt, rect, kind))
        if self.qr:
            reads.extend(scan_qr(frame, self.extractor))
        return reads

    def timed_scan(self, frame: np.ndarray, ref_h: int | None = None) -> tuple[list[Read], float]:
        t = time.perf_counter()
        reads = self.scan(frame, ref_h)
        return reads, (time.perf_counter() - t) * 1000
