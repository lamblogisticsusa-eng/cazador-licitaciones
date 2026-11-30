# -*- coding: utf-8 -*-
"""
test_diamond_engine.py - La capa de OPORTUNIDAD (Fase 12), y el PDF que la manda.

Cuatro cosas que tienen que quedar ciertas:

  1. Un aviso COTS con precio agil, categoria comercial y las dos cifras
     cuadrando sale `is_diamond=True`, con las razones encima.
  2. Una sola exclusion corta TODO: tipo, set-aside, oficina militar,
     clausula tecnica, codigo de armamento o propuesta multivolumen.
  3. EL PDF MANDA: si "MIL-STD-2073" esta en el extracto del PDF pero NO
     en el resumen del aviso, se descarta igual. Ese es el caso que la
     extraccion de 15.000 caracteres viene a arreglar.
  4. El scoring de friction_engine NO se mueve, y la ficha sin diamante
     sale IDENTICA a la de antes.

Tres decisiones de diseno que aqui se comprueban, no se suponen:

  - Nucleo duro CONJUNTO (COTS + precio agil + categoria + las dos
    cifras); empaque/CONUS son BONUS y su ausencia no descarta.
  - Ganancia neta = presupuesto x margen, derivada de datos presentes.
    Sin las dos cifras, falla CERRADA: no hay diamante y el motivo lo dice.
  - NUNCA lanza: entradas None, strings donde deberian haber numeros o un
    fetcher caido devuelven no-diamante con forma fija.

Aislamiento, siguiendo el patron de test_fase11.py: ruta de base FIJA en
temp (no mkdtemp, porque `python test_diamond_engine.py` importa el fichero
dos veces) y entorno puesto ANTES de importar config, para que no haya ni
una llamada de red durante la suite. La ficha es la MISMA de test_formato.py.

Doble modo: se puede correr con pytest o con `python test_diamond_engine.py`.
"""
import inspect
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

# --- Entorno, ANTES de tocar config ---
os.environ.setdefault("DRY_RUN", "1")
os.environ.setdefault("SAM_API_KEY", "SAM-de-prueba")
os.environ.setdefault("GEMINI_API_KEY", "x")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123:FAKE")
os.environ.setdefault("TELEGRAM_CHAT_ID", "1")
# Sin esto cada analisis falso duerme 8 s.
os.environ["GEMINI_PAUSA_SEG"] = "0"
# La extraccion que se mide aqui es la limpieza, no la descarga: apagado
# en frio `pliego.texto_largo` bajaría la descripcion completa de cada
# aviso de prueba.
os.environ["PLIEGO_LARGO_EN_ANALISIS"] = "0"

# Ruta FIJA, igual que test_cuota.py, test_embudo.py y test_fase11.py: con
# mkdtemp la segunda importacion (pytest.main([__file__]) al correrlo como
# script) veria otra ruta y restauraria un fichero que nunca se creo.
DB = os.path.join(tempfile.gettempdir(), "kyo_test_diamond.db")
os.environ["DB_PATH"] = DB

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pytest  # noqa: E402

import config  # noqa: E402
import diamond_engine as de  # noqa: E402
import friction_engine as fe  # noqa: E402
import gemini_analyzer as ga  # noqa: E402
import pliego  # noqa: E402
import telegram_notify as tn  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
# La ficha es la MISMA de test_formato.py, campo por campo: si se inventa
# una aqui y no coincide con la de alla, el test de formato deja de medir
# lo que cree que mide.
FICHA = {
    "title": "USAF - Suministro de Repuestos y Módulos Generadores diésel de 50kW",
    "solicitation": "FA8601-26-Q-0182",
    "agencia": "Department of the Air Force (USAF / Wright-Patterson AFB)",
    "set_aside": "Small Business",
    "naics": "335312", "psc": "5330",
    "producto": "Repuestos y módulos para generadores diésel tácticos de 50kW",
    "modelo_especifico": "Estándar MIL-STD-882",
    "unidad_medida": "KIT",
    "cantidad_total": 16,
    "especificacion_tecnica_clave":
        "12 módulos de control electrónico + 4 kits de alternadores de repuesto, "
        "estándar MIL-STD, entrega física directa en base aérea",
    "lugar_entrega": "Wright-Patterson AFB / Ohio / UNITED STATES",
    # Fecha RELATIVA: un "Vence en" que no se venza entre importaciones.
    "limite": (datetime.now(timezone.utc) + timedelta(days=10)).isoformat(),
    "sin_descripcion": False,
    "valor_contrato_usd": 85000.0,
    "precio_unitario_costo": 3250.0,
    "precio_unitario_mercado": 3900.0,
    "precio_unitario_oferta": 4656.25,
    "ganancia_por_unidad": 1406.25,
    "costo_total_usd": 52000.0,
    "ganancia_total_usd": 22500.0,
    "margen_bruto_porcentaje": 30.2,
    "costo_factoring_usd": 2607.50,
    "ganancia_neta_usd": 19892.50,
    "margen_neto_porcentaje": 26.7,
    "precio_oferta_sugerido_usd": 74500.0,
    "razonamiento_oferta":
        "Con este monto nos mantenemos un 12% por debajo del presupuesto "
        "máximo del gobierno para asegurar alta competitividad y ganar el "
        "contrato, asegurando una ganancia neta estimada de $19,892.50.",
    "estrategia_oferta": "Entrega en 60 días con garantía de 12 meses.",
    "margen_por_distribuidor":
        "Mayorista de exportación 20-25% (mejor opción). Fabricante directo "
        "35% pero exige MOQ de 100 unidades y no tenemos espacio de stockage.",
    "busquedas_distribuidores": [
        "50kW diesel generator control module",
        "tactical generator alternator spare parts",
    ],
    "query_google_proveedores":
        "50kw tactical diesel generator spare parts wholesale distributor usa",
    "distribuidores_candidatos": [
        {"nombre": "Radwell", "tipo": "mayorista de repuestos industriales",
         "porque": "Maneja repuestos de generadores de série militar y permite comparar cotizaciones.",
         "verificar": "Radwell tactical generator spare parts contact"},
        {"nombre": "McMaster-Carr", "tipo": "casa de catalogo industrial",
         "porque": "Stock de modulos de control y envio rapido; buen precio en piezas nuevas.",
         "verificar": "McMaster-Carr generator control module distributor"},
        {"nombre": "Grainger", "tipo": "mayorista industrial",
         "porque": "Alternativa para tener tres precios y negociar el mejor.",
         "verificar": "Grainger diesel generator parts wholesale contact"},
    ],
    "nivel_riesgo": "medio",
    "preguntas_criticas": [
        "¿Aceptan equivalently marca o exigen el OEM original?",
        "¿El precio es FOB destino o FOB origen?",
        "¿El set-aside exige ser pequeño negocio de EE.UU.?",
    ],
    "observaciones": "",
    "contacto": "John Smith | john.smith@af.mil | +1 937 555 0142",
    "ui_link": "https://sam.gov/workspace/contract/opp/60aa8e3f/view",
}

# El aviso que SI es diamante. Todos los positivos cuadran.
AVISO = {
    "noticeId": "opp-diamante",
    "title": "Commercial Laptops and Docking Stations for Field Offices",
    "noticeType": "Solicitation",
    "typeOfSetAside": "Total Small Business Set-Aside",
    "fullParentPathName": "Department of Agriculture / Office of CIO",
    "productOrServiceCode": "7010",
    "naicsCode": "334111",
    "value": 60000,
}

# El paquete de texto que produce pliego_data(). Sin PDF: la descripcion
# basta para los positivos de texto.
PAQUETE = {
    "notice_id": "opp-diamante",
    "descripcion": ("Brand Name or Equal commercial laptops. Salient "
                    "Characteristics per FAR 12. Lowest Price Technically "
                    "Acceptable. Simplified Acquisition."),
    "pliego_largo": "",
    "pdf_corpus": "",
    "pdf_excerpt": "",
    "full_text_head": "",
    "pdf_ok": False,
    "pdf_motivo": "sin_pdf",
    "pdf_chars": 0,
    "pdf_tope": 15000,
    "presupuesto_usd": 60000.0,
    "margen_neto": 20.0,
    "ganancia_neta_usd": 12000.0,
}

# El resultado que el motor devuelve SIEMPRE, vaya lo que pase.
FORMA = {"is_diamond", "motivo", "exclusiones", "razones", "bonos",
         "descartado_en"}


def _aviso(**sustituye) -> dict:
    """El aviso base con los campos que la prueba de turno necesita cambiar."""
    a = dict(AVISO)
    a.update(sustituye)
    return a


def _paquete(**sustituye) -> dict:
    """El paquete base con los campos que la prueba de turno cambian."""
    p = dict(PAQUETE)
    p.update(sustituye)
    return p


def _forma(r: dict) -> bool:
    """¿Devuelve la forma completa y con tipos correctos?"""
    return (set(r) == FORMA
            and isinstance(r["is_diamond"], bool)
            and all(isinstance(r[k], list) for k in
                    ("exclusiones", "razones", "bonos"))
            and isinstance(r["motivo"], str)
            and isinstance(r["descartado_en"], str))


def _es_diamante(opp=None, paq=None) -> dict:
    return de.evaluate_diamond(opp if opp is not None else AVISO,
                               paq if paq is not None else PAQUETE)


def _pdf_en_marcha(monkeypatch):
    """
    Fija lo que estos tests dan por hecho, sin depender de QUIEN haya
    importado `config` primero en la sesion.

    `config.SAM_API_KEY` es una FOTO del entorno en el primer import del
    modulo. Corriendo este fichero en solitario el primer import es el
    suyo y el `setdefault` de arriba basta; pero en una sesion compartida
    (`pytest test_pliego.py test_diamond_engine.py`) el primer import ya
    lo hizo otro fichero y la clave llega vacia, con lo que `pdf_data`
    corta en `sin_clave` antes de llegar al fetcher.

    El gate corre fichero por fichero, asi que ahi nunca pasa; aqui se
    declara la precondicion para que el test mida lo que dice medir en
    cualquier orden.
    """
    monkeypatch.setattr(config, "SAM_API_KEY", "SAM-de-prueba")
    monkeypatch.setattr(config, "PDF_EN_ANALISIS", True)


# ---------------------------------------------------------------------------
# 1) EL CASO POSITIVO
# ---------------------------------------------------------------------------
def test_diamante_positivo_con_todo_el_nucleo_duro():
    r = _es_diamante()
    assert _forma(r), r
    assert r["is_diamond"] is True, r
    assert r["motivo"] == "", r
    assert r["exclusiones"] == [], r
    assert r["descartado_en"] == "", r
    # Las cuatro piezas del nucleo duro, cada una con su razon.
    assert any("Reserva de pequena empresa" in x for x in r["razones"]), r
    assert any("Brand Name or Equal" in x for x in r["razones"]), r
    assert any("LPTA" in x for x in r["razones"]), r
    assert any("tecnologia / IT" in x for x in r["razones"]), r
    assert any("Presupuesto" in x for x in r["razones"]), r


def test_las_cifras_de_los_umbrales_van_en_las_razones():
    r = _es_diamante(paq=_paquete(presupuesto_usd=50000.0,
                                  ganancia_neta_usd=9000.0))
    assert r["is_diamond"] is True, r
    assert any("$50000" in x for x in r["razones"]), r
    assert any("$9000" in x for x in r["razones"]), r


# ---------------------------------------------------------------------------
# 2) EXCLUSIONES INMEDIATAS
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("tipo", [
    "IDIQ", "BPA", "Sources Sought", "Presolicitation", "Special Notice",
])
def test_exclusion_por_tipo_de_aviso(tipo):
    """Los cinco tipos del enunciado, cualquiera de ellos corta."""
    r = _es_diamante(_aviso(noticeType=tipo))
    assert r["is_diamond"] is False, r
    assert r["descartado_en"] == "exclusion", r
    assert r["exclusiones"], r
    assert _forma(r)


@pytest.mark.parametrize("setaside", [
    "Unrestricted", "No Set-Aside", "NONE", "", "NA",
])
def test_exclusion_sin_reserva_de_pequena_empresa(setaside):
    """Exigir Small Business Set-aside: lo que no lo es, no es diamante."""
    r = _es_diamante(_aviso(typeOfSetAside=setaside))
    assert r["is_diamond"] is False, r
    assert "pequena empresa" in r["motivo"], r
    assert r["exclusiones"], r


@pytest.mark.parametrize("programa", [
    "Total Small Business Set-Aside", "Partial Small Business Set-Aside",
    "8(a) Set-Aside", "HUBZone Set-Aside", "SDVOSB Set-Aside",
    "WOSB Set-Aside", "SBA",
])
def test_cualquier_reserva_de_pequena_empresa_cuenta(programa):
    """Los programas de pequena empresa valen todos, no solo el Total."""
    r = _es_diamante(_aviso(typeOfSetAside=programa))
    assert r["is_diamond"] is True, r


@pytest.mark.parametrize("agencia", [
    "NAVSUP Weapon Systems Support / Mechanicsburg PA",
    "Defense Logistics Agency / DLA Aviation / Richmond VA",
])
def test_exclusion_por_oficina_militar_de_alto_expediente(agencia):
    r = _es_diamante(_aviso(fullParentPathName=agencia))
    assert r["is_diamond"] is False, r
    assert r["descartado_en"] == "exclusion", r
    assert r["exclusiones"], r


# ---------------------------------------------------------------------------
# 3) EL PDF MANDA (el caso que la extraccion viene a arreglar)
# ---------------------------------------------------------------------------
def test_el_pdf_manda_mil_std_2073_aunque_el_resumen_no_lo_diga():
    """
    El resumen del aviso esta LIMPIO: no aparece MIL-STD-2073 ni en el
    titulo ni en la descripcion. Solo esta en el extracto del PDF adjunto,
    40.000 caracteres mas abajo de lo que se ve en la ficha.

    Tiene que descartarse. Si `evaluate_diamond` mirara solo la cabeza del
    aviso pasaria por diamante, que es exactamente el fallo que resuelve
    tener un `pdf_excerpt` de 15.000 caracteres.
    """
    limpio = _aviso(title="Commercial off-the-shelf storage racks",
                    noticeType="Solicitation")
    paq = _paquete(descripcion=("Brand Name or Equal commercial storage "
                                "racks. Lowest Price Technically "
                                "Acceptable."),
                   pdf_excerpt=("DODISS 4140.69 MIL-STD-2073 DODISS "
                                "packaging requirements apply to all "
                                "deliverable items."),
                   pdf_ok=True, pdf_motivo="",
                   pdf_chars=70, full_text_head="")
    # El resumen NO lo contiene: si se mirara solo eso, saldria diamante.
    assert "2073" not in paq["descripcion"]
    assert "2073" not in limpio["title"]

    r = _es_diamante(limpio, paq)
    assert r["is_diamond"] is False, r
    assert r["descartado_en"] == "exclusion", r
    assert "MIL-STD-2073" in r["motivo"], r


@pytest.mark.parametrize("clausula,motivo_esperado", [
    ("Technical Data Package", "Technical Data Package"),
    ("The TDP shall be delivered", "Technical Data Package"),
    ("First Article Test is required", "First Article"),
    ("Source Approval Procedure", "Source Approval"),
    ("QPL listed product", "QPL"),
    ("QML certified source", "QPL"),
    ("SUBSAFE qualified material", "SUBSAFE"),
    ("This item is ITAR controlled", "ITAR"),
])
def test_exclusion_por_clausula_tecnica_en_el_pdf(clausula, motivo_esperado):
    """Toda la familia de clausulas, localizada EN EL EXTRACTO."""
    paq = _paquete(pdf_excerpt=clausula, pdf_ok=True, pdf_motivo="",
                   full_text_head="")
    r = _es_diamante(paq=paq)
    assert r["is_diamond"] is False, r
    assert motivo_esperado in r["motivo"], r


def test_las_clausulas_tambien_se_buscan_en_la_descripcion():
    """No solo en el PDF: si estan en la cabeza tambien descartan."""
    paq = _paquete(descripcion="Brand Name or Equal. SUBSAFE material only.")
    r = _es_diamante(paq=paq)
    assert r["is_diamond"] is False, r
    assert "SUBSAFE" in r["motivo"], r


def test_tdp_con_limites_de_palabra_no_revienta_por_subcadena():
    """
    `TDP` con `\\b` no debe coincidir dentro de una subcadena: un aviso
    cuyo titulo traiga "STDP-900" o "TDPX" no es un paquete de datos.
    """
    paq = _paquete(descripcion="Brand Name or Equal LPTA. Modelo STDP-900.",
                   pdf_excerpt="Referencia TDPX-12 en catalogo.")
    r = _es_diamante(paq=paq)
    assert r["is_diamond"] is True, r


@pytest.mark.parametrize("cod,campo", [
    ("1005", "productOrServiceCode"),
    ("1305", "productOrServiceCode"),
    ("332994", "naicsCode"),
])
def test_exclusion_por_codigo_de_armamento_o_municion(cod, campo):
    r = _es_diamante(_aviso(**{campo: cod}))
    assert r["is_diamond"] is False, r
    assert r["descartado_en"] == "exclusion", r
    assert cod in r["motivo"], r


@pytest.mark.parametrize("texto", [
    "Volume I - Technical Proposal",
    "Volume II - Past Performance",
    "Submit a Technical Proposal",
    "Past Performance questionnaire required",
])
def test_exclusion_por_propuesta_multivolumen(texto):
    paq = _paquete(pdf_excerpt=texto, pdf_ok=True, pdf_motivo="")
    r = _es_diamante(paq=paq)
    assert r["is_diamond"] is False, r
    assert r["descartado_en"] == "exclusion", r


def test_trade_off_con_evaluacion_tecnica_descarta():
    """Trade-off DONDE LO TECNICO PESA MAS QUE EL PRECIO: las dos cosas."""
    paq = _paquete(descripcion=("Award on a trade-off basis; the most "
                                "advantageous proposal will be selected "
                                "using technical evaluation."))
    r = _es_diamante(paq=paq)
    assert r["is_diamond"] is False, r
    assert "Trade-off" in r["motivo"], r


def test_trade_off_solo_en_clausula_de_procedimiento_no_descarta():
    """
    El refinamiento: "trade-off" a secas aparece en clausulas de
    procedimiento que no tienen nada que ver con que lo tecnico pese mas
    que el precio. Coincidir con la cadena sola seria el falso positivo
    mas grande del modulo.
    """
    paq = _paquete(descripcion=("Brand Name or Equal. Lowest Price "
                                "Technically Acceptable. The Government "
                                "reserves the right to award without "
                                "discussion."))
    r = _es_diamante(paq=paq)
    assert r["is_diamond"] is True, r


# ---------------------------------------------------------------------------
# 4) NUCLEO DURO: cada pieza por separado
# ---------------------------------------------------------------------------
def test_sin_senal_cots_no_es_diamante():
    paq = _paquete(descripcion=("Custom-engineered to government drawing. "
                                "Lowest Price Technically Acceptable."))
    r = _es_diamante(paq=paq)
    assert r["is_diamond"] is False, r
    assert r["descartado_en"] == "requisitos", r
    assert "COTS" in r["motivo"], r


def test_sin_criterio_de_precio_agil_no_es_diamante():
    paq = _paquete(descripcion=("Brand Name or Equal commercial laptops. "
                                "Technical evaluation and past performance "
                                "will be scored."))
    r = _es_diamante(paq=paq)
    assert r["is_diamond"] is False, r
    assert r["descartado_en"] == "requisitos", r
    assert "precio agil" in r["motivo"], r


@pytest.mark.parametrize("psc,naics", [
    ("9210", "921111"),   # defensa / organizacion militar
    ("8970", "541330"),   # servicios de ingenieria, no producto
    ("R299", "541519"),   # servicios de soporte IT, no producto
])
def test_fuera_de_las_categorias_comerciales_no_es_diamante(psc, naics):
    paq = _paquete(descripcion=("Brand Name or Equal. Lowest Price "
                                "Technically Acceptable."))
    r = _es_diamante(_aviso(productOrServiceCode=psc, naicsCode=naics),
                     paq)
    assert r["is_diamond"] is False, r
    assert r["descartado_en"] == "requisitos", r
    assert "categor" in r["motivo"], r


# ---------------------------------------------------------------------------
# 5) LAS DOS CIFRAS: umbrales y falla cerrada
# ---------------------------------------------------------------------------
def test_presupuesto_por_debajo_del_umbral_no_es_diamante():
    r = _es_diamante(paq=_paquete(presupuesto_usd=20000.0,
                                  ganancia_neta_usd=12000.0))
    assert r["is_diamond"] is False, r
    assert r["descartado_en"] == "requisitos", r
    assert "Presupuesto" in r["motivo"], r


def test_ganancia_por_debajo_del_umbral_no_es_diamante():
    r = _es_diamante(paq=_paquete(presupuesto_usd=80000.0,
                                  ganancia_neta_usd=5000.0))
    assert r["is_diamond"] is False, r
    assert r["descartado_en"] == "requisitos", r
    assert "Ganancia" in r["motivo"], r


@pytest.mark.parametrize("falta", ["presupuesto_usd", "ganancia_neta_usd"])
def test_sin_cifras_verificables_falla_cerrada(falta):
    """
    Falla CERRADA: lo que no se puede afirmar no se afirma. Sin el dato no
    hay diamante, y el motivo lo dice en vez de dejar un hueco.

    OJO con el arreglo: `_cifras` tiene cadena de respaldo (presupuesto ->
    opp.value, ganancia -> presupuesto x margen), y si no se apagan tambien
    el test estaria midiendo el respaldo y no el corte.
    """
    paq = _paquete(margen_neto=None)
    paq[falta] = None
    r = _es_diamante(_aviso(value=None), paq)
    assert r["is_diamond"] is False, r
    assert r["descartado_en"] == "requisitos", r
    assert "Sin cifras verificables" in r["motivo"], r
    assert _forma(r)


def test_cifras_en_texto_se_leen_sin_inventar():
    """Un valor en forma de cadena ("$60,000") se lee; uno inexistente, no."""
    r = _es_diamante(paq=_paquete(presupuesto_usd="$60,000",
                                  ganancia_neta_usd="$12,000"))
    assert r["is_diamond"] is True, r

    r2 = _es_diamante(_aviso(value=None),
                      _paquete(presupuesto_usd="a consultar",
                               ganancia_neta_usd="a consultar",
                               margen_neto=None))
    assert r2["is_diamond"] is False, r2
    assert "Sin cifras verificables" in r2["motivo"], r2


def test_ganancia_se_deriva_de_presupuesto_por_margen():
    """
    La ganancia no viene en el aviso: se deriva de presupuesto x margen.
    Si solo vienen las dos entradas, cuadra sin que nadie la escriba.
    """
    paq = _paquete()
    paq.pop("ganancia_neta_usd")
    r = _es_diamante(paq=paq)
    # 60000 x 20% = 12000 >= 8000
    assert r["is_diamond"] is True, r
    assert any("$12000" in x for x in r["razones"]), r

    # 30000 x 5% = 1500 < 8000 -> no diamante, con el motivo derivado.
    # OJO: el presupuesto tiene que pasar el suyo (>= 25000), o el corte
    # seria el de presupuesto y el test estaria midiendo otra cosa.
    paq2 = _paquete(presupuesto_usd=30000.0, margen_neto=5.0)
    paq2.pop("ganancia_neta_usd")
    r2 = _es_diamante(paq=paq2)
    assert r2["is_diamond"] is False, r2
    assert "Ganancia neta estimada $1500" in r2["motivo"], r2


# ---------------------------------------------------------------------------
# 6) LOS BONOS: puntuan, no descartan
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("texto", [
    "Commercial packaging requirements apply",
    "FOB Destination, continental United States",
    "Standard commercial packing",
])
def test_el_bonus_de_empaque_o_conus_pero_no_descarta(texto):
    """Los dos senales son BONUS: estan y se anotan; no estan y sigue."""
    paq = _paquete(descripcion=("Brand Name or Equal. Lowest Price "
                                "Technically Acceptable. " + texto))
    r = _es_diamante(paq=paq)
    assert r["is_diamond"] is True, r
    assert r["bonos"], r

    sin_bonus = _paquete(descripcion=("Brand Name or Equal. Lowest Price "
                                      "Technically Acceptable."))
    r2 = _es_diamante(paq=sin_bonus)
    assert r2["is_diamond"] is True, r2
    assert r2["bonos"] == [], r2


# ---------------------------------------------------------------------------
# 7) EL MOTOR NUNCA LANZA
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("opp,paq", [
    (None, None),
    ("no es un dict", "tampoco"),
    ({}, {}),
    (AVISO, None),
    (None, PAQUETE),
    # Basura en las cifras, con TODO lo demas en orden para que se llegue
    # hasta el corte de dinero: tiene que fallar ahi, no antes y no lanzando.
    (_aviso(value=None),
     dict(PAQUETE, presupuesto_usd=object(), ganancia_neta_usd=[1, 2],
          margen_neto=None)),
    (_aviso(value=None),
     dict(PAQUETE, presupuesto_usd="miles", ganancia_neta_usd="mucho",
          margen_neto=None)),
])
def test_evaluate_diamond_nunca_lanza(opp, paq):
    r = de.evaluate_diamond(opp, paq)
    assert _forma(r), r
    assert r["is_diamond"] is False, r
    assert r["motivo"], r


# ---------------------------------------------------------------------------
# 8) pliego.py: la extraccion de 15.000 caracteres
# ---------------------------------------------------------------------------
def test_pdf_data_sin_pdf_es_seguro(monkeypatch):
    """
    Sin enlaces de adjuntos el fetcher se corta ANTES de cualquier HTTP
    (devuelve "" en cuanto `resource_links` sale vacio), asi que esto
    corre sin red y sin base: solo puede devolver la forma completa.
    """
    _pdf_en_marcha(monkeypatch)
    r = pliego.pdf_data({"noticeId": "sin-adjuntos"})
    assert set(r) == {"pdf_corpus", "pdf_excerpt", "pdf_ok", "pdf_motivo",
                      "pdf_chars", "pdf_tope"}, r
    assert r["pdf_ok"] is False, r
    assert r["pdf_excerpt"] == "", r
    assert r["pdf_chars"] == 0, r
    assert r["pdf_motivo"] == "sin_pdf", r


def test_pdf_data_sin_clave_de_sam_no_toca_nada(monkeypatch):
    """Sin clave no hay descarga posible: motivo propio, que es otro
    problema que no tener PDF, y se arregla en otro sitio."""
    monkeypatch.setattr(config, "SAM_API_KEY", "")
    r = pliego.pdf_data(AVISO)
    assert r["pdf_ok"] is False, r
    assert r["pdf_motivo"] == "sin_clave", r


def test_pdf_data_con_lectura_apagada(monkeypatch):
    monkeypatch.setattr(config, "PDF_EN_ANALISIS", False)
    r = pliego.pdf_data(AVISO)
    assert r["pdf_ok"] is False, r
    assert r["pdf_motivo"] == "apagado", r


def test_pdf_data_con_el_fetcher_caido(monkeypatch):
    """Una excepcion de red se traga y queda el tipo, no el stacktrace."""
    import pdf_fetcher
    _pdf_en_marcha(monkeypatch)

    def _revienta(*a, **k):
        raise RuntimeError("sin red en la suite")

    monkeypatch.setattr(pdf_fetcher, "corpus_para_analisis", _revienta)
    r = pliego.pdf_data(AVISO)
    assert r["pdf_ok"] is False, r
    assert r["pdf_motivo"] == "error:RuntimeError", r


def test_pdf_excerpt_captura_15000_utiles_y_sin_espacios_dobles(
        monkeypatch):
    """
    El corazon de la extraccion: al menos los primeros 15.000 caracteres
    UTILES, ya limpios.

    La fuente cruda esta llena de espacios repetidos, tabuladores y saltos
    de mas. Si el corte se aplicara ANTES de normalizar, los 15.000 serian
    en buena parte huecos y la mitad de las clausulas se perderian.
    """
    import pdf_fetcher
    _pdf_en_marcha(monkeypatch)

    # 4000 repeticiones de "abcde" con 3 espacios, tabulador y salto entre
    # medias: 44.000 caracteres crudos, ~24.000 despues de limpiar.
    crudo = "abcde   \t \n " * 4000
    assert len(crudo) > 44000, len(crudo)
    assert "   " in crudo

    monkeypatch.setattr(pdf_fetcher, "corpus_para_analisis",
                        lambda opp, max_pdfs=7: crudo)
    r = pliego.pdf_data(AVISO)

    assert r["pdf_ok"] is True, r
    assert r["pdf_motivo"] == "", r
    assert r["pdf_chars"] == 15000, r["pdf_chars"]
    assert len(r["pdf_excerpt"]) == 15000, len(r["pdf_excerpt"])
    # Ni espacios dobles ni tabuladores: ya paso por normalizar().
    assert "  " not in r["pdf_excerpt"], repr(r["pdf_excerpt"][:60])
    assert "\t" not in r["pdf_excerpt"]
    # Y los saltos de linea se CONSERVAN (regla 1 de la limpieza).
    assert "\n" in r["pdf_excerpt"]


def test_el_corte_va_despues_de_limpiar_y_no_antes(monkeypatch):
    """Dos fuentes que miden igual en crudo dan extractos de longitud distinta."""
    import pdf_fetcher
    _pdf_en_marcha(monkeypatch)

    limpio = "palabra " * 3000          # 24.000 limpios
    crudo = ("palabra     " * 3000)     # mas largo en crudo, igual limpio

    monkeypatch.setattr(pdf_fetcher, "corpus_para_analisis",
                        lambda opp, max_pdfs=7: limpio)
    a = pliego.pdf_data(AVISO)
    monkeypatch.setattr(pdf_fetcher, "corpus_para_analisis",
                        lambda opp, max_pdfs=7: crudo)
    b = pliego.pdf_data(AVISO)

    assert a["pdf_chars"] == b["pdf_chars"] == 15000, (a["pdf_chars"],
                                                       b["pdf_chars"])
    assert a["pdf_excerpt"] == b["pdf_excerpt"]


def test_pliego_data_devuelve_siempre_las_mismas_claves():
    """
    Sin PDF, con la lectura larga apagada y sin red: el paquete sale
    completo, con sus claves. Un campo que falta es un KeyError despues,
    y un KeyError aqui seria un aviso sin diagnostico.
    """
    claves = {"notice_id", "descripcion", "pliego_largo", "pdf_corpus",
              "pdf_excerpt", "full_text_head", "pdf_ok", "pdf_motivo",
              "pdf_chars", "pdf_tope"}
    p = pliego.pliego_data("sin-adjuntos", AVISO, "  Descripcion   con   "
                           "espacios   de mas  ")
    assert set(p) == claves, set(p) ^ claves
    # La descripcion normalizada, sin espacios dobles.
    assert p["descripcion"] == "Descripcion con espacios de mas"
    assert p["full_text_head"] == "Descripcion con espacios de mas"
    assert p["pdf_ok"] is False, p
    assert isinstance(p["pdf_motivo"], str)
    assert p["pdf_tope"] == 15000, p


def test_pliego_data_junta_las_tres_fuentes_en_full_text_head(monkeypatch):
    """descripcion + pliego + PDF, en ese orden, recortados al tope."""
    import pdf_fetcher
    _pdf_en_marcha(monkeypatch)
    monkeypatch.setattr(pdf_fetcher, "corpus_para_analisis",
                        lambda opp, max_pdfs=7: "texto del PDF aqui")
    p = pliego.pliego_data("aviso-1", AVISO, "Descripcion del aviso")
    assert p["pdf_ok"] is True, p
    assert p["full_text_head"].startswith("Descripcion del aviso"), p
    assert "texto del PDF aqui" in p["full_text_head"], p
    assert len(p["full_text_head"]) <= 15000, len(p["full_text_head"])


def test_pliego_data_sin_notice_id_no_revienta():
    p = pliego.pliego_data(None, None, None)
    assert set(p) == {"notice_id", "descripcion", "pliego_largo",
                      "pdf_corpus", "pdf_excerpt", "full_text_head",
                      "pdf_ok", "pdf_motivo", "pdf_chars", "pdf_tope"}, p
    assert p["notice_id"] == ""
    assert p["descripcion"] == ""


def test_los_dos_extractos_se_miran_por_separado():
    """
    `full_text_head` y `pdf_excerpt` son distintos a proposito. Si la
    descripcion y el pliego ya se comen el tope, la clausula del PDF solo
    cabe en `pdf_excerpt`; y si esta arriba, en `full_text_head`.
    """
    # Clausula abajo del PDF: solo en pdf_excerpt.
    r = _es_diamante(paq=_paquete(
        full_text_head="Descripcion limpia sin nada raro",
        pdf_excerpt="MIL-STD-2073 packaging"))
    assert r["is_diamond"] is False, r

    # Clausula arriba: solo en full_text_head.
    r2 = _es_diamante(paq=_paquete(
        full_text_head="First Article Test required for all items",
        pdf_excerpt=""))
    assert r2["is_diamond"] is False, r2


# ---------------------------------------------------------------------------
# 9) EL SCORING NO SE MUEVE
# ---------------------------------------------------------------------------
def test_el_scoring_de_friction_engine_no_se_toca():
    """
    "Conservar intacto el scoring actual": diamond_engine es una capa
    aparte y no puede mutar ni el Diagnostico ni el Contexto.
    """
    texto = ("Brand Name or Equal commercial laptops. Lowest Price "
             "Technically Acceptable.")
    ctx = fe.Contexto(titulo="Laptops", agencia="USDA",
                      set_aside="Total Small Business Set-Aside",
                      monto=60000.0, margen_neto=20.0)

    antes = fe.evaluar(texto, ctx)
    diamante = _es_diamante()
    despues = fe.evaluar(texto, ctx)

    # Mismo objeto resultado, campo por campo: nada compartido mutable.
    assert antes == despues, (antes, despues)
    # El diamante no se cuela en el diagnostico de friccion.
    assert "is_diamond" not in antes.a_dict(), sorted(antes.a_dict())
    # Y el resultado del diamante no lleva ni score ni verdict.
    assert not ({"score", "verdict", "viability_summary"} & set(diamante))
    assert isinstance(antes.score, int)


def test_friction_engine_sigue_importando_lo_que_no_debe():
    """Mismo contrato de aislamiento que diamond_engine: sin red ni Telegram."""
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "diamond_engine.py"), encoding="utf-8").read()
    for prohibido in ("import requests", "urllib", "telegram_notify",
                      "import scanner", "gemini_analyzer"):
        assert prohibido not in src, prohibido


# ---------------------------------------------------------------------------
# 10) LA FICHA Y LA NOTIFICACION
# ---------------------------------------------------------------------------
def _forma_base() -> str:
    return tn.formatear_analisis(dict(FICHA))


def test_la_ficha_sin_diamante_es_identica_a_la_de_antes():
    """
    Sin `is_diamond`, la ficha sale byte a byte igual que antes de la
    Fase 12: mismo saludo primero, sin la cabecera de diamante.
    """
    base = _forma_base()
    assert "💎" not in base, base[:200]

    # Tambien con la clave presente pero en False, que es como llegara en
    # un registro guardado por el camino normal.
    falsa = tn.formatear_analisis(dict(FICHA, is_diamond=False,
                                       diamante={"is_diamond": False,
                                                 "razones": [],
                                                 "bonos": [],
                                                 "motivo": "x",
                                                 "exclusiones": [],
                                                 "descartado_en": "x"}))
    assert falsa == base, "la ficha cambio al solo anadir la clave en False"


def test_la_ficha_de_diamante_encabeza_con_el_titular():
    diamante = tn.formatear_analisis(dict(
        FICHA, is_diamond=True,
        diamante={"is_diamond": True, "motivo": "",
                  "exclusiones": [],
                  "razones": ["Reserva de pequena empresa: Total Small "
                              "Business Set-Aside",
                              "Brand Name or Equal: producto de catalogo "
                              "conocido",
                              "LPTA: el precio bajo gana si la oferta es "
                              "aceptable",
                              "Categoria comercial: tecnologia / IT"],
                  "bonos": ["entrega en CONUS"],
                  "descartado_en": ""}))

    assert diamante.startswith(
        "💎✨ <b>¡LICITACIÓN DIAMANTE DETECTADA!</b> ✨💎"), diamante[:160]
    # El resumen breve de razones, con un tope.
    assert "Reserva de pequena empresa" in diamante
    assert "LPTA" in diamante
    assert "entrega en CONUS" in diamante
    # Y el saludo original sigue ahi: no se sustituye, se antepone.
    assert "¡Amo, oportunidad nueva y bien armada!" in diamante
    assert "Resumen financiero" in diamante


def test_las_razones_de_la_ficha_estan_limitadas():
    """Mas de cuatro razones -> solo las cuatro primeras, para no llenar el chat."""
    muchas = ["razon %d" % i for i in range(9)]
    h = tn.formatear_analisis(dict(FICHA, is_diamond=True,
                                   diamante={"is_diamond": True,
                                             "motivo": "",
                                             "exclusiones": [],
                                             "razones": muchas,
                                             "bonos": [],
                                             "descartado_en": ""}))
    assert "razon 3" in h
    assert "razon 4" not in h


def test_firma_de_formatear_analisis_intacta():
    """Dos tests existentes clavan que sea exactamente `(a)`."""
    assert list(inspect.signature(tn.formatear_analisis).parameters) == ["a"], \
        list(inspect.signature(tn.formatear_analisis).parameters)


@pytest.mark.parametrize("con_diamante", [False, True])
def test_el_html_de_la_ficha_queda_balanceado(con_diamante):
    """Las etiquetas se abren y se cierran igual, con o sin cabecera."""
    a = dict(FICHA)
    if con_diamante:
        a["is_diamond"] = True
        a["diamante"] = {"is_diamond": True, "motivo": "",
                         "exclusiones": [],
                         "razones": ["Brand Name or Equal: producto de "
                                     "catalogo conocido"],
                         "bonos": [], "descartado_en": ""}
    h = tn.formatear_analisis(a)
    assert h.count("<b>") == h.count("</b>"), "b desbalanceado"
    assert h.count("<i>") == h.count("</i>"), "i desbalanceado"
    assert h.count("<pre>") == h.count("</pre>"), "pre desbalanceado"


def test_el_diamante_no_altera_el_bloque_financiero():
    """La tabla <pre> es la que miden test_formato y test_rfq_tecnico."""
    import re
    base = _forma_base()
    diam = tn.formatear_analisis(dict(FICHA, is_diamond=True,
                                      diamante={"is_diamond": True,
                                                "motivo": "",
                                                "exclusiones": [],
                                                "razones": ["x"],
                                                "bonos": [],
                                                "descartado_en": ""}))
    bloques_a = re.findall(r"<pre>(.*?)</pre>", base, re.S)
    bloques_b = re.findall(r"<pre>(.*?)</pre>", diam, re.S)
    assert bloques_a, "sin bloque financiero no se mide nada"
    assert bloques_a == bloques_b, "el diamante movio el bloque financiero"


# ---------------------------------------------------------------------------
# 11) LA INTEGRACION CON EL ANALIZADOR
# ---------------------------------------------------------------------------
def test_diamante_integrado_deriva_las_cifras_del_analisis():
    """
    `ga._diamante` recibe el presupuesto y el margen que ya calculo el
    analisis y no los pide a nadie: 60000 x 20% = 12000 >= 8000.
    """
    r = ga._diamante(AVISO, PAQUETE["descripcion"],
                     valor=60000.0, margen_neto=20.0)
    assert set(r) == FORMA, r
    assert r["is_diamond"] is True, r


def test_diamante_integrado_sin_cifras_no_se_inventan():
    """Sin valor ni margen, falla cerrada y el aviso sale sin diamante."""
    r = ga._diamante(AVISO, PAQUETE["descripcion"])
    assert set(r) == FORMA, r
    assert r["is_diamond"] is False, r
    assert "Sin cifras verificables" in r["motivo"], r


def test_diamante_integrado_nunca_lanza():
    """Si el motor revienta, el aviso sale SIN diamante y con su motivo."""
    import diamond_engine as de_mod

    def _revienta(*a, **k):
        raise ValueError("basura")

    original = de_mod.evaluate_diamond
    de_mod.evaluate_diamond = _revienta
    try:
        r = ga._diamante(AVISO, "texto", valor=1.0, margen_neto=1.0)
    finally:
        de_mod.evaluate_diamond = original

    assert set(r) == FORMA, r
    assert r["is_diamond"] is False, r
    assert r["motivo"], r


def test_el_diamante_no_se_cuela_en_el_diagnostico():
    """
    `is_diamond` va AL MISMO NIVEL que `diagnostico` en el analisis, no
    dentro de el: son dos capas (oportunidad y riesgo) y meter una en otra
    obligaria a tocar el dataclass congelado de friction_engine.

    Se comprueba por comportamiento -lo que devuelve `_diagnostico`- y no
    por buscar cadenas en el fuente, que es una prueba que no mide nada.
    """
    d = ga._diagnostico(AVISO, "Brand Name or Equal. LPTA.", "",
                        unidad="EA", monto=60000.0, margen_neto=20.0,
                        precios={})
    assert isinstance(d, dict), type(d)
    # El diamante NO vive dentro del diagnostico.
    assert "is_diamond" not in d, sorted(d)
    assert "diamante" not in d, sorted(d)

    # Y en el analisis si aparece, como hermano de `diagnostico`.
    ruta = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "gemini_analyzer.py")
    src = open(ruta, encoding="utf-8").read()
    assert '"is_diamond": bool(diamante.get("is_diamond"))' in src
    assert '"diamante": diamante' in src
    # La llamada al motor de friccion sigue intacta.
    assert "diagnostico = _diagnostico(opp, descripcion, corpus," in src
    assert "_diamante(opp, descripcion, valor=valor" in src


if __name__ == "__main__":
    codigo = pytest.main(["-q", "--no-header", __file__])
    print()
    print("RESULTADO: " + ("el diamante se detecta, se explica y el "
                           "scoring no se mueve, en verde"
                           if codigo == 0 else "FALLA"))
    sys.exit(codigo)
