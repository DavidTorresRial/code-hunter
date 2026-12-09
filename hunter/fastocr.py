"""OCR rápido: los mismos modelos PP-OCRv6 que RapidOCR, pero sin su capa intermedia.

Medido en este PC: la red de detección tarda ~5 ms por frame en la GPU, pero RapidOCR
gastaba 300-450 ms en preparar la imagen en Python con float64, procesar cada caja una
a una y obligar a DirectML a recompilar con cada tamaño distinto. Aquí:
- preparación con cv2.dnn.blobFromImage (C++, una llamada),
- cajas con connectedComponentsWithStats (C++),
- reconocimiento en lotes de tamaño fijo (DirectML no recompila),
- decodificación CTC vectorizada con numpy."""
from __future__ import annotations

import logging
import math
import threading
import time
from pathlib import Path

import cv2
import numpy as np

from .codes import CodeExtractor
from .config import OcrCfg
from .ocr import MAX_ASPECT, MAX_HEIGHT_FRAC, MIN_ASPECT, MIN_HEIGHT_PX, Read, find_codes, merge_line_boxes

log = logging.getLogger("ocr")

_GPU_LOCK = threading.Lock()  # DirectML no admite dos ejecuciones a la vez en el mismo proceso
DET_THRESH = 0.3
BOX_THRESH = 0.45
UNCLIP = 1.6
REC_H = 48
REC_BUCKETS = (320, 640, 1088)  # anchos fijos para el reconocimiento (hasta proporción ~22)
REC_BATCH = 8  # los lotes se rellenan a múltiplos de esto para que la forma no cambie


def ensure_models(model: str) -> tuple[Path, Path]:
    """Devuelve las rutas de los modelos ONNX. Si faltan, RapidOCR los descarga."""
    import rapidocr

    root = Path(rapidocr.__file__).parent / "models"
    det, rec = root / f"PP-OCRv6_det_{model}.onnx", root / f"PP-OCRv6_rec_{model}.onnx"
    if not (det.exists() and rec.exists()):
        from rapidocr import RapidOCR
        from rapidocr.utils.typings import ModelType, OCRVersion

        log.info("Descargando modelos de OCR (%s)...", model)
        eng = RapidOCR(params={
            "Global.log_level": "error", "Global.use_cls": False,
            "Det.ocr_version": OCRVersion("PP-OCRv6"), "Det.model_type": ModelType(model),
            "Rec.ocr_version": OCRVersion("PP-OCRv6"), "Rec.model_type": ModelType(model),
        })
        img = np.zeros((120, 480, 3), np.uint8)
        cv2.putText(img, "AB12-CD34", (20, 80), cv2.FONT_HERSHEY_SIMPLEX, 1.5, (255, 255, 255), 3)
        eng(img)  # carga (y descarga) detección y reconocimiento
    return det, rec


def _providers(device: str):
    if device == "dml":
        return [("DmlExecutionProvider", {"performance_preference": "high_performance", "device_filter": "gpu"}),
                "CPUExecutionProvider"]
    if device == "cuda":
        return [("CUDAExecutionProvider", {"cudnn_conv_algo_search": "HEURISTIC"}), "CPUExecutionProvider"]
    return ["CPUExecutionProvider"]


class FastOcr:
    def __init__(self, cfg: OcrCfg, extractor: CodeExtractor, qr: bool = True, require_dashes: bool = True):
        import onnxruntime as ort

        self.cfg = cfg
        self.extractor = extractor
        self.qr = qr
        self.require_dashes = require_dashes
        det_path, rec_path = ensure_models(cfg.model)
        if cfg.device == "cuda" and hasattr(ort, "preload_dlls"):
            try:
                ort.preload_dlls()  # carga CUDA/cuDNN instalados con pip (paquetes nvidia-*)
            except Exception as e:
                log.warning("No se pudieron precargar las DLL de CUDA: %s", e)

        so = ort.SessionOptions()
        so.log_severity_level = 3
        so.enable_mem_pattern = False  # requisito de DirectML
        so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        if cfg.cpu_threads:
            so.intra_op_num_threads = cfg.cpu_threads
        rec_device = cfg.device if cfg.rec_device == "gpu" else "cpu"
        self.det = ort.InferenceSession(str(det_path), so, providers=_providers(cfg.device))
        self.rec = ort.InferenceSession(str(rec_path), so, providers=_providers(rec_device))
        self._det_in = self.det.get_inputs()[0].name
        self._rec_in = self.rec.get_inputs()[0].name
        chars = self.rec.get_modelmeta().custom_metadata_map["character"].splitlines()
        self.chars = np.array(["", *chars, " "], dtype=object)  # 0 = blank de CTC
        self.provider = self.det.get_providers()[0]
        self.rec_provider = self.rec.get_providers()[0]
        # DirectML se cuelga con dos ejecuciones a la vez; CUDA y CPU no necesitan candado.
        self._det_lock = self.provider == "DmlExecutionProvider"
        self._rec_lock = self.rec_provider == "DmlExecutionProvider"
        self._warmup()
        log.info("OCR rápido listo: detección en %s, lectura en %s", self.provider, self.rec_provider)
        if cfg.device != "cpu" and self.provider == "CPUExecutionProvider":
            log.warning("No se pudo usar la GPU: el OCR va por CPU y será bastante más lento")

    # ------------------------------------------------------------------ util
    def _run(self, sess, name: str, x: np.ndarray, lock: bool) -> np.ndarray:
        if lock:
            with _GPU_LOCK:
                return sess.run(None, {name: x})[0]
        return sess.run(None, {name: x})[0]

    def _warmup(self) -> None:
        for w, h in ((1280, 720), (640, 360)):
            img = np.zeros((h, w, 3), np.uint8)
            cv2.putText(img, "AB12-CD34-EF56", (20, h // 2), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (255, 255, 255), 2)
            self.scan(img)
        # precompila todas las formas de lote del reconocimiento
        for bw in REC_BUCKETS:
            self._run(self.rec, self._rec_in, np.zeros((REC_BATCH, 3, REC_H, bw), np.float32), self._rec_lock)

    def _det_size(self, H: int, W: int) -> tuple[int, int]:
        side = self.cfg.det_side
        scale = side / max(H, W) if max(H, W) > side else 1.0
        return max(32, int(round(W * scale / 32)) * 32), max(32, int(round(H * scale / 32)) * 32)

    # ------------------------------------------------------------- detección
    @staticmethod
    def _shape_ok(length: float, height: float, H: int) -> bool:
        if height < MIN_HEIGHT_PX or height > H * MAX_HEIGHT_FRAC:
            return False
        return MIN_ASPECT <= length / max(height, 1) <= MAX_ASPECT

    def _candidate_regions(self, frame: np.ndarray, ref_h: int | None = None
                           ) -> list[tuple[tuple[int, int, int, int], np.ndarray]]:
        """Líneas de texto con forma de poder contener un código: (caja x,y,w,h, recorte recto).
        Las líneas inclinadas (una tarjeta sostenida con la mano) se enderezan antes de leerlas.
        `ref_h` es el alto de la pantalla entera cuando `frame` es solo una zona de ella: el
        límite de «letra demasiado grande» se mide contra la pantalla, no contra la zona."""
        H, W = frame.shape[:2]
        ref_h = ref_h or H
        dw, dh = self._det_size(H, W)
        blob = cv2.dnn.blobFromImage(frame, 1 / 127.5, (dw, dh), (127.5, 127.5, 127.5), swapRB=False, crop=False)
        prob = self._run(self.det, self._det_in, blob, self._det_lock)[0, 0]
        mask = cv2.dilate((prob > DET_THRESH).astype(np.uint8), np.ones((2, 2), np.uint8))
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        sx, sy = W / dw, H / dh
        straight: list[tuple[int, int, int, int]] = []
        tilted: list[tuple[np.ndarray, float, float]] = []
        for cnt in contours:
            x, y, w, h = cv2.boundingRect(cnt)
            if w < 3 or h < 3:
                continue
            (cx, cy), (rw, rh), ang = cv2.minAreaRect(cnt)
            length, thick = max(rw, rh), min(rw, rh)
            if thick < 2:
                continue
            # Ángulo del lado largo, entre -90 y 90 grados
            theta = ang if rw >= rh else ang + 90
            theta = (theta + 90) % 180 - 90
            if abs(theta) < 4:  # recta: caja normal (se pueden unir trozos de la misma línea)
                if float(prob[y : y + h, x : x + w].mean()) < BOX_THRESH:
                    continue
                d = (w * h * UNCLIP) / (2 * (w + h))  # "unclip" del DB: devuelve el tamaño real del texto
                x0, y0 = max(0, int((x - d) * sx)), max(0, int((y - d) * sy))
                x1, y1 = min(W, int(math.ceil((x + w + d) * sx))), min(H, int(math.ceil((y + h + d) * sy)))
                straight.append((x0, y0, x1 - x0, y1 - y0))
                continue
            # Inclinada: puntuación dentro del rectángulo girado, no de la caja recta
            box = cv2.boxPoints(((cx, cy), (rw, rh), ang)).astype(np.int32)
            sub = np.zeros((h, w), np.uint8)
            cv2.fillPoly(sub, [box - [x, y]], 1)
            if float(cv2.mean(prob[y : y + h, x : x + w], mask=sub)[0]) < BOX_THRESH:
                continue
            d = (length * thick * UNCLIP) / (2 * (length + thick))
            tilted.append((np.array([cx * sx, cy * sy]), theta, (length + 2 * d) * sx, (thick + 2 * d) * sy))

        regions: list[tuple[tuple[int, int, int, int], np.ndarray]] = []
        for x, y, w, h in merge_line_boxes(straight):
            if self._shape_ok(w, h, ref_h):
                regions.append(((x, y, w, h), frame[y : y + h, x : x + w]))
        for center, theta, length, thick in tilted:
            if not self._shape_ok(length, thick, ref_h):
                continue
            t = math.radians(theta)
            ux, uy = np.array([math.cos(t), math.sin(t)]), np.array([-math.sin(t), math.cos(t)])
            tl = center - ux * length / 2 - uy * thick / 2
            tr = center + ux * length / 2 - uy * thick / 2
            bl = center - ux * length / 2 + uy * thick / 2
            L, T = int(round(length)), int(round(thick))
            M = cv2.getAffineTransform(np.float32([tl, tr, bl]), np.float32([[0, 0], [L, 0], [0, T]]))
            crop = cv2.warpAffine(frame, M, (L, T), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
            corners = np.array([tl, tr, center + ux * length / 2 + uy * thick / 2, bl])
            bx, by = max(0, int(corners[:, 0].min())), max(0, int(corners[:, 1].min()))
            bw, bh = min(W, int(corners[:, 0].max())) - bx, min(H, int(corners[:, 1].max())) - by
            regions.append(((bx, by, bw, bh), crop))
        return regions

    # --------------------------------------------------------- reconocimiento
    def _recognize_crops(self, crops: list[np.ndarray]) -> list[tuple[str, float]]:
        items: list[tuple[int, np.ndarray]] = []
        for i, crop in enumerate(crops):
            h, w = crop.shape[:2]
            rw = max(1, min(int(math.ceil(REC_H * w / max(h, 1))), REC_BUCKETS[-1]))
            items.append((i, cv2.resize(crop, (rw, REC_H))))
        results: list[tuple[str, float]] = [("", 0.0)] * len(crops)
        # Cada llamada a la GPU tiene un coste fijo alto: todo el frame va en un solo lote,
        # con el ancho del recorte más largo (redondeado a un tamaño fijo).
        widest = max(img.shape[1] for _, img in items)
        bucket = next(b for b in REC_BUCKETS if widest <= b)
        size = REC_BATCH * math.ceil(len(items) / REC_BATCH)
        batch = np.zeros((size, 3, REC_H, bucket), np.float32)
        for k, (_, img) in enumerate(items):
            batch[k, :, :, : img.shape[1]] = (img.astype(np.float32).transpose(2, 0, 1) - 127.5) / 127.5
        preds = self._run(self.rec, self._rec_in, batch, self._rec_lock)[: len(items)]
        idx = preds.argmax(axis=2)
        conf = np.take_along_axis(preds, idx[..., None], axis=2)[..., 0]
        keep = idx != 0
        keep[:, 1:] &= idx[:, 1:] != idx[:, :-1]  # CTC: quitar repeticiones y blancos
        for k, (i, _) in enumerate(items):
            sel = keep[k]
            if sel.any():
                results[i] = ("".join(self.chars[idx[k][sel]]), float(conf[k][sel].mean()))
        return results

    # ------------------------------------------------------------------- API
    def scan(self, frame: np.ndarray, ref_h: int | None = None) -> list[Read]:
        reads: list[Read] = []
        regions = self._candidate_regions(frame, ref_h)
        if regions:
            texts = self._recognize_crops([crop for _, crop in regions])
            for (txt, score), (rect, _) in zip(texts, regions):
                # Con poca confianza no cuenta para la votación, pero si parece un código se
                # devuelve como «dudosa» para que el diagnóstico sepa que estuvo a punto
                kind = "ocr" if score >= self.cfg.min_text_score else "dudosa"
                for cand in find_codes(self.extractor, txt, self.require_dashes):
                    reads.append(Read(cand.code, score, txt, rect, kind))
        if self.qr:
            from .ocr import scan_qr

            reads.extend(scan_qr(frame, self.extractor))
        return reads

    def timed_scan(self, frame: np.ndarray, ref_h: int | None = None) -> tuple[list[Read], float]:
        t = time.perf_counter()
        reads = self.scan(frame, ref_h)
        return reads, (time.perf_counter() - t) * 1000
