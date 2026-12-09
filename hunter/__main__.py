"""Uso:
  python -m hunter panel               # panel de control en el navegador
  python -m hunter                     # arranca la vigilancia directamente (usa config.toml)
  python -m hunter list                # últimos códigos guardados
  python -m hunter show ABCD-1234-EFGH # ficha completa de un código
  python -m hunter test-image foto.png # prueba el OCR con una captura
  python -m hunter test-text "texto"   # prueba la detección en un texto
  python -m hunter test-alert          # prueba el aviso (portapapeles + pitido) con un código falso
  python -m hunter empezar-de-cero     # aparta registros, códigos y diagnóstico en copias/ (con el panel cerrado)
  python -m hunter comprobar           # comprobación previa (red, Twitch, chat, GPU, disco...)
  python -m hunter informe --horas 24  # resumen del diagnóstico y .zip con todo
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .logs import setup_logging


def main() -> None:
    ap = argparse.ArgumentParser(prog="hunter", description="Detecta códigos en directos de Twitch y YouTube (chat y pantalla)")
    ap.add_argument("--config", default="config.toml", help="ruta del config (por defecto config.toml)")
    sub = ap.add_subparsers(dest="cmd")
    p_run = sub.add_parser("run", help="arrancar la vigilancia (por defecto)")
    p_run.add_argument("--for", dest="duration", type=float, default=None,
                       help="parar sola después de N segundos (para pruebas)")
    p_run.add_argument("--stop-file", default=None,
                       help="parar en cuanto exista este archivo (lo usa el panel)")
    p_run.add_argument("--parent-pid", type=int, default=None,
                       help="parar si este proceso (el panel) se cierra")
    p_run.add_argument("--reload-file", default=None,
                       help="volver a leer config.toml en cuanto exista este archivo (lo usa el panel)")
    p_panel = sub.add_parser("panel", help="abrir el panel de control en el navegador")
    p_panel.add_argument("--port", type=int, default=8765)
    p_panel.add_argument("--no-browser", action="store_true", help="no abrir el navegador al arrancar")
    p_list = sub.add_parser("list", help="ver los últimos códigos guardados")
    p_list.add_argument("-n", type=int, default=20)
    p_img = sub.add_parser("test-image", help="probar el OCR con una imagen")
    p_img.add_argument("image")
    p_txt = sub.add_parser("test-text", help="probar la detección en un texto")
    p_txt.add_argument("text")
    sub.add_parser("test-alert", help="probar el aviso (portapapeles + pitido) con un código falso")
    p_fresh = sub.add_parser("empezar-de-cero", help="apartar en copias/ los registros, los códigos y el diagnóstico "
                                                      "para que el panel empiece limpio (con el panel cerrado)")
    p_fresh.add_argument("--si", action="store_true", help="hacerlo (sin esto solo dice lo que apartaría)")
    p_show = sub.add_parser("show", help="ver la ficha completa de un código")
    p_show.add_argument("code")
    p_rep = sub.add_parser("informe", help="resumen del diagnóstico y .zip con todo (sin abrir el panel)")
    p_rep.add_argument("--horas", type=float, default=24, help="cuántas horas hacia atrás (por defecto 24)")
    sub.add_parser("comprobar", help="comprobación previa: red, Twitch, chat, GPU, disco, hora, batería...")
    args = ap.parse_args()

    from .config import load_config

    cfg_path = Path(args.config)
    if not cfg_path.exists():
        sys.exit(f"No existe {cfg_path}. Copia config.example.toml como config.toml y edítalo.")
    cfg = load_config(cfg_path)
    setup_logging(cfg.path("logs"), "panel.log" if args.cmd == "panel" else "hunter.log")

    from .codes import CodeExtractor

    extractor = CodeExtractor(cfg.codes.alphabet, cfg.codes.require_letters_and_digits)

    if args.cmd in (None, "run"):
        from .app import run

        run(cfg, getattr(args, "duration", None), getattr(args, "stop_file", None), getattr(args, "parent_pid", None),
            getattr(args, "reload_file", None))
    elif args.cmd == "panel":
        from .panel import serve

        serve(cfg_path.resolve(), args.port, open_browser=not args.no_browser)
    elif args.cmd == "list":
        from .sink import CodeSink

        rows = CodeSink(cfg).recent(args.n)
        if not rows:
            print("Todavía no hay códigos.")
        for conf_at, det_at, code, ch, src, author, trusted, lat, cat, sights, status in rows:
            when = (conf_at or det_at or "")[:23].replace("T", " ")
            flag = "" if trusted else "  [no fiable]"
            extra = f"  visto otra vez x{sights}" if sights else ""
            lat_s = f"{lat / 1000:5.2f}s" if lat is not None else "   - "
            print(f"{when}  {code}  {ch:<15} {src:<8} {(author or '-')[:28]:<28} {(cat or '-')[:22]:<22} "
                  f"{lat_s}  {status or ''}{flag}{extra}")
        print("\nFicha completa de un código:  python -m hunter show CODIGO")
    elif args.cmd == "show":
        import json

        from .sink import CodeSink

        rec, sights = CodeSink(cfg).details(args.code.strip().upper())
        if rec is None:
            sys.exit(f"No hay ningún código {args.code} guardado.")
        rec = dict(rec)
        if sights:
            rec["visto_otra_vez"] = sights
        print(json.dumps(rec, ensure_ascii=False, indent=2))
    elif args.cmd == "test-alert":
        import time

        from .sink import TEST_CODE, trial_alert

        for k, v in trial_alert(cfg).items():
            print(f"  {k}: {v}")
        print(f"Aviso de prueba con el código falso {TEST_CODE}: no se guarda nada.")
        time.sleep(1.5)  # deja sonar el pitido
    elif args.cmd == "empezar-de-cero":
        import logging
        import socket

        from . import stats
        from .util import instance_lock_name, single_instance

        lock = single_instance(instance_lock_name(cfg.path(cfg.storage.db_path).parent))  # noqa: F841
        if lock is None:
            sys.exit("La vigilancia está en marcha. Cierra el panel (se para todo) y vuelve a ejecutar esto.")
        with socket.socket() as s:
            s.settimeout(0.5)
            if s.connect_ex(("127.0.0.1", 8765)) == 0:
                sys.exit("El panel está abierto. Ciérralo (su ventana negra) y vuelve a ejecutar esto.")
        items = stats.fresh_start_items(cfg)
        if not items:
            sys.exit("No hay nada que apartar: ya está todo de cero.")
        print("Se apartará a copias\\ (no se borra nada):")
        for p in items:
            print(f"  {stats._size(p) / 1e6:7.2f} MB  {p.relative_to(cfg.base_dir)}")
        print("Se quedan: config.toml y las zonas de cada canal")
        if not args.si:
            print("\nPara hacerlo: .venv\\Scripts\\python -m hunter empezar-de-cero --si")
            return
        root = logging.getLogger()  # este mismo comando tiene abierto logs\hunter.log: se suelta antes de moverlo
        for handler in root.handlers[:]:
            handler.close()
            root.removeHandler(handler)
        out = stats.fresh_start(cfg)
        print(f"\nApartado en {out['copia']} ({out['bytes'] / 1e6:.1f} MB).")
        for line in out["no_se_pudo"]:
            print("  NO se pudo mover:", line)
        print("Listo: al abrir el panel empieza de cero." if not out["no_se_pudo"]
              else "Algo seguía abierto: cierra todo y vuelve a ejecutarlo.")
    elif args.cmd == "informe":
        import time

        from . import report

        until = time.time()
        since = until - args.horas * 3600
        print(report.summary_text(report.summary(cfg, since, until)))
        print("Informe completo:", report.export(cfg, since, until))
    elif args.cmd == "comprobar":
        from . import checks, diag

        diag.init_local(diag.db_path(cfg), "consola")
        out = checks.run_all(cfg)
        for r in out["resultados"]:
            print(f"  {'OK   ' if r['estado'] == 'ok' else 'AVISO' if r['estado'] == 'aviso' else 'MAL  '}  "
                  f"{r['nombre']}: {r['detalle']}")
    elif args.cmd == "test-text":
        found = extractor.extract(args.text)
        print("\n".join(f"{c.code}   (leído como '{c.raw}')" for c in found) or "Ningún código.")
    elif args.cmd == "test-image":
        import cv2

        from .ocr import make_ocr_factory

        img = cv2.imread(args.image)
        if img is None:
            sys.exit(f"No se pudo abrir {args.image}")
        ocr = make_ocr_factory(cfg.ocr, extractor, cfg.screen.qr, cfg.screen.require_dashes)()
        reads, ms = ocr.timed_scan(img)
        reads, ms = ocr.timed_scan(img)  # la segunda vez da el tiempo real
        print(f"{ms:.0f} ms en {ocr.provider}")
        for r in reads:
            print(f"{r.code}  [{r.kind}] confianza {r.score:.3f}  texto '{r.text}'  caja {r.box}")
        if not reads:
            print("Ningún código en la imagen.")


if __name__ == "__main__":
    main()
