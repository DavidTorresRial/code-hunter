from hunter.codes import CodeExtractor
from hunter.voting import Voter

FULL = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"


def codes(text, alphabet=FULL):
    return [c.code for c in CodeExtractor(alphabet).extract(text)]


def test_formatos_validos():
    assert codes("el codigo es 3J8N-TRNE-LRA9 suerte") == ["3J8N-TRNE-LRA9"]
    assert codes("3j8n-trne-lra9") == ["3J8N-TRNE-LRA9"]
    assert codes("3J8NTRNELRA9") == ["3J8N-TRNE-LRA9"]
    assert codes("3J8N — TRNE — LRA9") == ["3J8N-TRNE-LRA9"]
    assert codes("CODIGO:3J8N-TRNELRA9") == ["3J8N-TRNE-LRA9"]  # al OCR se le escapa un guion
    assert codes("3J8N TRNE LRA9") == ["3J8N-TRNE-LRA9"]
    assert codes("código: 3J8N-TRNE-LRA9!!") == ["3J8N-TRNE-LRA9"]


def test_descarta_falsos_positivos():
    assert codes("HOLA 2024 CHAT") == []  # con espacios hacen falta números en 2 grupos
    assert codes("PARA TODO MUYY") == []  # sin números
    assert codes("AAAA-AAAA-1111") == []  # poco variado
    assert codes("3J8N-TRNE-LRA9X") == []  # más largo de 12
    assert codes("mira https://x.com/3J8N-TRNE-LRA9") == []  # dentro de una URL
    assert codes("@3J8NTRNELRA9 hola") == []  # mención a un usuario
    assert codes("123456789012") == []  # solo números


def test_falsos_positivos_reales_de_directos():
    # Textos que el OCR y el chat leyeron en directos reales y NO son códigos.
    reales = [
        "MAP1- HALF TIME",
        "ennanuel1989:",
        "#e Strongllght2.42: ist das nicht komplett egal ob ich das",
        "ABONNIERTIM1.MONAT",
        "snvidae26frE",
        "Pimorcrate42",
        "1:1KinGCoKiE15] says:",
        "18.1 KinCooKIE151 says.",
        "llentseven78:",
        "Light0weaver just resubscribed for 50 months with Prime Gaming!",
        "Grüße an alle STRAßE2024XY",
    ]
    for texto in reales:
        assert codes(texto) == [], texto


def test_palabra_delante_no_se_come_el_codigo():
    assert codes("CODE 7KQ2-MX4P-9RTB") == ["7KQ2-MX4P-9RTB"]
    assert codes("CODE 7KQ2 MX4P 9RTB") == ["7KQ2-MX4P-9RTB"]
    assert codes("GIFT CODE 7KQ2MX4P9RTB GG") == ["7KQ2-MX4P-9RTB"]
    assert sorted(codes("dos: 3J8N-TRNE-LRA9 y 7KQ2-MX4P-9RTB")) == ["3J8N-TRNE-LRA9", "7KQ2-MX4P-9RTB"]


def test_pantalla_exige_guiones():
    ex = CodeExtractor(FULL)
    assert [c.code for c in ex.extract("VINAS0ZK0326", require_dashes=True)] == []
    assert [c.code for c in ex.extract("CODE 7KQ2-MX4P-9RTB", require_dashes=True)] == ["7KQ2-MX4P-9RTB"]


def test_tarjeta_fisica_guion_leido_como_punto():
    ex = CodeExtractor(FULL)
    for leido in ("7KQ2-MX4P.9RTB", "7KQ2.MX4P.9RTB", "7KQ2·MX4P-9RTB"):
        assert [c.code for c in ex.extract(leido, require_dashes=True, from_ocr=True)] == ["7KQ2-MX4P-9RTB"], leido
    # Con espacios alrededor del punto no vale (frases normales)
    assert ex.extract("7KQ2. MX4P. 9RTB", require_dashes=True, from_ocr=True) == []
    # Un punto solo, sin el otro guion, tampoco: lo leyó el OCR en un directo de Fortnite
    # el 15-11-2026 y se entregó como si fuera el código FORT-ALEZ-3ELL.
    for rotulo in ("FORTALEZ.3ELL", "7KQ2MX4P.9RTB", "7KQ2.MX4P9RTB"):
        assert ex.extract(rotulo, require_dashes=True, from_ocr=True) == [], rotulo
    # Con un guion de verdad sí vale aunque el OCR se coma el otro
    assert [c.code for c in ex.extract("7KQ2-MX4P9RTB", require_dashes=True, from_ocr=True)] == ["7KQ2-MX4P-9RTB"]


def test_pantalla_falsos_positivos_reales():
    ex = CodeExtractor(FULL)
    for texto in [
        "JamesWeb. 15Kk i Sali 14k iiSali 6053",
        "ntps/.ktok.com/ebobleytvideo/77080941.Copl ink",
        "Abcd-efgh-1234 hola",  # minúsculas claras en pantalla
        "Report Code: XPXV-2DJP-PH22-MRMG",  # 4 bloques: código de reporte de un juego
        "ID 9QWE-XPXV-2DJP-PH22",
    ]:
        assert ex.extract(texto, require_dashes=True, from_ocr=True) == [], texto
    # En el chat alguien puede escribir el código en minúsculas
    assert [c.code for c in ex.extract("3j8n-trne-lra9")] == ["3J8N-TRNE-LRA9"]
    # Y en pantalla vale si el OCR confunde letras de forma igual (c, o, s, x, z...)
    assert [c.code for c in ex.extract("7kQ2-Mx4p-9RTB", from_ocr=True)] == ["7KQ2-MX4P-9RTB"]


def test_correccion_de_confusiones_con_alfabeto_reducido():
    sin_o_ni_i = FULL.replace("O", "").replace("I", "")
    assert codes("3J8N-TRNE-LRAO", sin_o_ni_i) == ["3J8N-TRNE-LRA0"]
    assert codes("I23K-TRNE-LRA9", sin_o_ni_i) == ["123K-TRNE-LRA9"]


def test_votacion_confirma_con_dos_lecturas_iguales():
    v = Voter(min_reads=2, window_s=10)
    assert v.add("3J8N-TRNE-LRA9", 0.9, 0.0) is None
    assert v.add("3J8N-TRNE-LRA9", 0.9, 0.5) == "3J8N-TRNE-LRA9"
    assert v.add("3J8N-TRNE-LRA9", 0.9, 1.0) is None  # solo se confirma una vez


def test_votacion_corrige_un_fallo_suelto():
    v = Voter(min_reads=2, window_s=10)
    assert v.add("3J8N-TRNE-LRA9", 0.9, 0.0) is None
    assert v.add("3J8N-TRNF-LRA9", 0.9, 0.5) is None  # empate en una posición: esperar
    assert v.add("3J8N-TRNE-LRA9", 0.9, 1.0) == "3J8N-TRNE-LRA9"


def test_votacion_caduca():
    v = Voter(min_reads=2, window_s=5)
    assert v.add("3J8N-TRNE-LRA9", 0.9, 0.0) is None
    assert v.add("3J8N-TRNE-LRA9", 0.9, 30.0) is None  # la primera lectura ya caducó
    assert v.has_pending(31.0)


def test_min_reads_1_es_inmediato():
    v = Voter(min_reads=1)
    assert v.add("3J8N-TRNE-LRA9", 0.96, 0.0) == "3J8N-TRNE-LRA9"
    # con poca seguridad, a la primera no: se espera a otra lectura igual
    v = Voter(min_reads=1)
    assert v.add("3J8N-TRNE-LRA9", 0.9, 0.0) is None
    assert v.add("3J8N-TRNE-LRA9", 0.9, 0.05) == "3J8N-TRNE-LRA9"
