# -*- coding: utf-8 -*-
"""
test_fase21.py - Radar COTS de cotizacion rapida (Fase 21).

Cubre las cinco partes del encargo, sin tocar nada mas:

  1) PRE-FILTRO NO DESTRUCTIVO EN INGESTA
       `filters.exclusion_ingesta` marca EXCLUDED_SET_ASIDE (8(a),
       HUBZone, SDVOSB, WOSB, EDWOSB) y EXCLUDED_SERVICE (obra civil,
       servicio presencial, fabricacion a medida) y sale de la alerta
       temprana SIN borrar nada: el aviso sigue contando en el embudo y
       sigue guardandose en SQLite. Un titulo que nombra producto no se
       descarta por mencionar la palabra de pasada.

  2) MOTOR DE PUNTUACION 0..100 EN friction_engine
       bonus por simplicidad de paquete, identificador comercial exacto,
       NAICS favorable y plazo sano; penalizacion por paquete complejo,
       urgencia extrema y friccion contractual.

  3) EXTRACCION EJECUTIVA EN pliego
       items limpios (CLIN, QTY, unidad, P/N, MFR, NSN), logistica
       (ciudad / estado / ZIP / FOB), tiempos (cierre + dias ARO) y
       alertas rapidas.

  4) NOTIFICACION ULTRA SMOOTH
       TELEGRAM_MIN_SCORE (default 75) como compuerta en
       scanner.filtrar_notificables, y la cabecera
       `SCORE: XX/100 | item | set-aside` en la ficha.

  5) INTANGIBLES
       el conjunto de claves de pliego_data no cambia, el entorno no se
       filtra entre tests y los defaults de config siguen intactos.

Se corre con `python test_fase21.py` y tambien con pytest.
"""
import os
import sys
from datetime import date

os.environ.setdefault("DRY_RUN", "1")
os.environ.setdefault("PRECIOS_HISTORICOS", "0")
os.environ.setdefault("PLIEGO_LARGO_EN_ANALISIS", "0")
os.environ.setdefault("SAM_API_KEY", "SAM-de-prueba")
os.environ.setdefault("GEMINI_API_KEY", "x")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123:FAKE")
os.environ.setdefault("TELEGRAM_CHAT_ID", "1")

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config                    # noqa: E402
import filters                   # noqa: E402
import friction_engine as fe     # noqa: E402
import pliego                    # noqa: E402
import scanner                   # noqa: E402
import telegram_notify as tn     # noqa: E402

FALLA = 0
HOY = date(2026, 12, 1)


def check(nombre, cond, extra=""):
    global FALLA
    if cond:
        print("  OK    %s" % nombre)
    else:
        FALLA += 1
        print("  FALLA %s %s" % (nombre, extra))


def _linea(titulo):
    print()
    print("=" * 74)
    print(titulo)
    print("=" * 74)


# ===========================================================================
# 1) PRE-FILTRO DE INGESTA
# ===========================================================================
_linea("1) INGESTA: EXCLUDED_SET_ASIDE Y EXCLUDED_SERVICE")

_CERRADOS = ("8(a)", "HUBZone", "SDVOSB", "WOSB", "EDWOSB")
for _sa in _CERRADOS:
    _et, _mot = filters.exclusion_ingesta(
        {"title": "Supply of replacement parts", "typeOfSetAside": _sa}, "")
    check(f"set-aside {_sa} se marca EXCLUDED_SET_ASIDE",
          _et == "EXCLUDED_SET_ASIDE" and _mot, "-> %r %r" % (_et, _mot))

_ABIERTOS = ("Unrestricted", "Full and Open",
             "Total Small Business Set-Aside (SBA)", "")
for _sa in _ABIERTOS:
    _et, _mot = filters.exclusion_ingesta(
        {"title": "Supply of replacement parts", "typeOfSetAside": _sa}, "")
    check(f"set-aside {_sa or '(sin dato)'} deja pasar",
          _et == "" and _mot == "", "-> %r %r" % (_et, _mot))

# Servicio / obra: el titulo NO nombra producto, asi que manda la keyword.
_SERVICIO = {
    "obra civil": ("Construction of the access road", "construction"),
    "mantenimiento": ("Recurring maintenance of the chillers", "maintenance"),
    "instalacion en sitio": ("On-site installation at the facility",
                             "on-site"),
    "janitorial": ("Janitorial services for the depot", "janitorial"),
    "ceremonial / a medida": ("Bespoke ceremonial display cases",
                              "ceremonial"),
}
for _nombre, (_titulo, _kw) in _SERVICIO.items():
    _et, _mot = filters.exclusion_ingesta(
        {"title": _titulo, "typeOfSetAside": "Total Small Business"}, "")
    check(f"servicio: {_nombre} se marca EXCLUDED_SERVICE",
          _et == "EXCLUDED_SERVICE" and _kw in _mot,
          "-> %r %r" % (_et, _mot))

_et, _mot = filters.exclusion_ingesta(
    {"title": "Bespoke hand-made presentation cases"}, "")
check("bespoke suelto tambien cuenta",
      _et == "EXCLUDED_SERVICE" and "bespoke" in _mot,
      "-> %r %r" % (_et, _mot))

# LA GUARDIA: un titulo que nombra producto no se come por la keyword.
_GUARDIA = (
    ("Supply of construction materials and fasteners",
     "PSC 4520, es producto"),
    ("Replacement parts kit for the generator", "repuestos"),
    ("Supply of janitorial supplies for the office", "suministro"),
)
for _titulo, _nota in _GUARDIA:
    _et, _mot = filters.exclusion_ingesta(
        {"title": _titulo, "typeOfSetAside": "Total Small Business"}, "")
    check(f"guardia de producto: {_nota} NO se descarta",
          _et == "" and _mot == "", "-> %r %r" % (_et, _mot))

# La keyword vive en la descripcion, no solo en el titulo.
_et, _mot = filters.exclusion_ingesta(
    {"title": "Facility support at the depot",
     "typeOfSetAside": "Total Small Business"},
    "Scope includes recurring maintenance of the chillers.")
check("la keyword de servicio se busca tambien en la descripcion",
      _et == "EXCLUDED_SERVICE" and "maintenance" in _mot,
      "-> %r %r" % (_et, _mot))

# Se puede apagar por entorno.
_act = config.EXCLUDED_SERVICE_ACTIVO
config.EXCLUDED_SERVICE_ACTIVO = False
check("EXCLUDED_SERVICE_ACTIVO=False apaga la capa",
      filters.exclusion_ingesta(
          {"title": "Construction of the access road"}, "") == ("", ""))
config.EXCLUDED_SERVICE_ACTIVO = _act

# El listado de palabras es configurable y por defecto trae las del encargo.
_defecto = ("construction", "on-site", "installation", "maintenance",
            "janitorial", "repair service", "engraving", "ceremonial",
            "bespoke", "custom fabricated")
check("EXCLUDED_SERVICE_KEYWORDS trae las keywords del encargo",
      all(k in config.EXCLUDED_SERVICE_KEYWORDS for k in _defecto),
      "-> %r" % (config.EXCLUDED_SERVICE_KEYWORDS,))
check("y la etiqueta es la que pide el encargo",
      config.EXCLUDED_SET_ASIDE_TAG == "EXCLUDED_SET_ASIDE"
      and config.EXCLUDED_SERVICE_TAG == "EXCLUDED_SERVICE")

# El helper que lee listas del entorno: presente usa el env, ausente o
# vacio se queda en el defecto.
_antes_env = os.environ.get("EXCLUDED_SERVICE_KEYWORDS")
try:
    os.environ["EXCLUDED_SERVICE_KEYWORDS"] = "uno, dos , ,tres"
    check("_lista lee el entorno por comas",
          config._lista("EXCLUDED_SERVICE_KEYWORDS", ("x",))
          == ("uno", "dos", "tres"))
    os.environ["EXCLUDED_SERVICE_KEYWORDS"] = "   "
    check("_lista con env vacio se queda en el defecto",
          config._lista("EXCLUDED_SERVICE_KEYWORDS", ("x",)) == ("x",))
    del os.environ["EXCLUDED_SERVICE_KEYWORDS"]
    check("_lista sin env se queda en el defecto",
          config._lista("EXCLUDED_SERVICE_KEYWORDS", ("x",)) == ("x",))
finally:
    if _antes_env is None:
        os.environ.pop("EXCLUDED_SERVICE_KEYWORDS", None)
    else:
        os.environ["EXCLUDED_SERVICE_KEYWORDS"] = _antes_env

check("TELEGRAM_MIN_SCORE por defecto 75",
      config.TELEGRAM_MIN_SCORE == 75, "-> %r" % config.TELEGRAM_MIN_SCORE)


# ===========================================================================
# 2) MOTOR DE PUNTUACION 0..100
# ===========================================================================
_linea("2) PUNTUACION: BONUS Y PENALIZACIONES COTS")

IDEAL = (
    "COTS commercial item per FAR Part 12. Commercial Packaging. "
    "FOB Destination. Ship direct. "
    "CLIN 0001 Hydraulic valve, 1/2 in, P/N 4J-2210, MFR Parker, "
    "NSN 4820-01-234-5678. "
    "Delivery within 30 days ARO."
)
_CTX_IDEAL = fe.Contexto(
    titulo="Hydraulic valves", agencia="Department of the Army",
    set_aside="Total Small Business", unidad="EA",
    limite="2026-12-20", hoy=HOY, monto=100000.0, margen_neto=24.0,
    naics="333241", psc="4820",
)

d_ideal = fe.evaluar(IDEAL, _CTX_IDEAL)
check("licitacion ideal puntua >= 85", d_ideal.score >= 85,
      "-> %d" % d_ideal.score)
check("y sale CANDIDATE_RFQ con RFQ habilitado",
      d_ideal.verdict == fe.CANDIDATE_RFQ and d_ideal.rfq_habilitado,
      "-> %r" % d_ideal.verdict)
check("nunca pasa de 100", d_ideal.score <= 100, "-> %d" % d_ideal.score)

# Cada bonus, por separado y sin que nadie se coma a nadie.
_p = fe.puntuacion_cots(IDEAL, _CTX_IDEAL)
check("el bonus de identificador comercial aparece",
      any("identificador comercial" in m for m in _p["motivos"]),
      "-> %r" % _p["motivos"])
check("el bonus de paquete simple aparece",
      any("paquete simple" in m for m in _p["motivos"]),
      "-> %r" % _p["motivos"])
check("el bonus de plazo sano aparece",
      any("plazo sano" in m for m in _p["motivos"]),
      "-> %r" % _p["motivos"])
check("el bonus de NAICS favorable aparece",
      any("NAICS 333241" in m for m in _p["motivos"]),
      "-> %r" % _p["motivos"])
check("y la capa COTS respeta su propio tope",
      0 <= _p["bonus"] <= fe.TOPE_BONUS_COTS,
      "-> %d" % _p["bonus"])

check("NAICS 333241 (maquinaria) es favorable",
      fe.naics_favorable("333241") is True)
check("NAICS 541611 (servicios) no lo es",
      fe.naics_favorable("541611") is False)
check("sin NAICS tampoco", fe.naics_favorable("") is False)

# --- LA TRAMPA: 11 items ceremoniales / a medida ---
TRAMPA = "\n".join(
    [f"CLIN {i:04d} Ceremonial plaque, bespoke brass, custom fabricated."
     for i in range(1, 12)]
) + "\nDelivery within 5 days ARO. Samples must be submitted prior to award."
d_trampa = fe.evaluar(TRAMPA, fe.Contexto(
    titulo="Ceremonial plaques", limite="2026-12-20", hoy=HOY,
    naics="339999"))
check("la trampa puntua BAJO", d_trampa.score < config.TELEGRAM_MIN_SCORE,
      "-> %d vs umbral %d" % (d_trampa.score, config.TELEGRAM_MIN_SCORE))
check("y no es candidata a RFQ",
      d_trampa.verdict != fe.CANDIDATE_RFQ
      or not d_trampa.rfq_habilitado, "-> %r" % d_trampa.verdict)
_pt = fe.puntuacion_cots(TRAMPA, fe.Contexto(naics="339999"))
check("el paquete complejo esta castigado",
      any("paquete complejo" in m for m in _pt["motivos"]),
      "-> %r" % _pt["motivos"])
check("la urgencia extrema esta castigada",
      any("urgencia extrema" in m for m in _pt["motivos"]),
      "-> %r" % _pt["motivos"])
check("la friccion contractual (muestras) esta castigada",
      any("friccion contractual" in m for m in _pt["motivos"]),
      "-> %r" % _pt["motivos"])

# Penalizaciones individuales.
_check_pen = fe.puntuacion_cots(
    "CLIN 0001 A\nCLIN 0002 B\nCLIN 0003 C\nCLIN 0004 D\nCLIN 0005 E\n"
    "CLIN 0006 F\n", fe.Contexto())
check("mas de 5 CLIN penaliza",
      _check_pen["penalizacion"] < 0, "-> %r" % _check_pen)
_check_urg = fe.puntuacion_cots(
    "CLIN 0001 Valve. Delivery within 3 days ARO.", fe.Contexto())
check("entrega en menos de 7 dias penaliza",
      _check_urg["penalizacion"] < 0, "-> %r" % _check_urg)
_check_kit = fe.puntuacion_cots(
    "Assortment kit of 12 pieces, mixed hardware.", fe.Contexto())
check("kit de 10+ piezas penaliza",
      _check_kit["penalizacion"] < 0, "-> %r" % _check_kit)

# Retrocompatibilidad: el caso fijado por la Fase 10 no se mueve.
check("un texto sin senales COTS sigue en 90",
      fe.evaluar("Buy American Act applies to this procurement.",
                 None).score == 90,
      "-> %d" % fe.evaluar("Buy American Act applies to this procurement.",
                           None).score)
check("texto vacio sigue en 0", fe.evaluar("", None).score == 0)
check("Contexto() sin naics/psc sigue construyendose",
      fe.Contexto().naics == "" and fe.Contexto().psc == "")


# ===========================================================================
# 3) EXTRACCION EJECUTIVA EN pliego
# ===========================================================================
_linea("3) PLIEGO: P/N, ZIP, ARO Y ALERTAS")

_PLIEGO = """SECTION 1.0 SCOPE
CLIN 0001 | Hydraulic valve, 1/2 in, P/N 4J-2210, MFR Parker, Model D1VW | 10 EA
CLIN 0002 | Gasket set, NSN 4820-01-234-5678 | 5 BX
SECTION 2.0 TERMS
Response Deadline: 2026-12-20 14:00 ET
Delivery within 30 days ARO. FOB Destination.
Ship to Albuquerque, NM 87102.
All or None. MIL-STD-2073 packaging.
"""
ext = pliego.extraccion_ejecutiva(_PLIEGO)

check("saca los dos CLIN", len(ext["items"]) == 2,
      "-> %r" % ext["items"])
if ext["items"]:
    _i0 = ext["items"][0]
    check("QTY exacto y unidad", _i0["qty"] == 10 and _i0["unidad"] == "EA",
          "-> %r" % _i0)
    check("extrae el P/N", _i0["identificadores"].get("P/N") == "4J-2210",
          "-> %r" % _i0["identificadores"])
    check("extrae el MFR", _i0["identificadores"].get("MFR") == "Parker",
          "-> %r" % _i0["identificadores"])
    check("y el titulo del item es corto y sin saltos",
          "\n" not in _i0["descripcion"] and len(_i0["descripcion"]) <= 161,
          "-> %r" % _i0["descripcion"])
if len(ext["items"]) > 1:
    check("extrae el NSN del segundo item",
          ext["items"][1]["identificadores"].get("NSN")
          == "4820-01-234-5678", "-> %r" % ext["items"])

check("ciudad de destino", ext["logistica"]["ciudad"] == "Albuquerque",
      "-> %r" % ext["logistica"])
check("estado", ext["logistica"]["estado"] == "NM",
      "-> %r" % ext["logistica"])
check("ZIP", ext["logistica"]["zip"] == "87102",
      "-> %r" % ext["logistica"])
check("termino de envio FOB", ext["logistica"]["fob"] == "Destination",
      "-> %r" % ext["logistica"])
check("el ZIP no sale de un numero de parte",
      ext["logistica"]["zip"] != "4J-221"
      and "2210" not in ext["logistica"]["zip"],
      "-> %r" % ext["logistica"])

check("fecha de cierre exacta con su franja horaria",
      "2026-12-20" in ext["tiempos"]["cierre"]
      and "14:00" in ext["tiempos"]["cierre"]
      and ext["tiempos"]["cierre"].endswith("ET"),
      "-> %r" % ext["tiempos"])
check("plazo de entrega en dias ARO", ext["tiempos"]["entrega_dias"] == 30,
      "-> %r" % ext["tiempos"])
check("y en texto listo para copiar",
      ext["tiempos"]["entrega_texto"] == "30 dias ARO",
      "-> %r" % ext["tiempos"])

check("alerta ALL OR NONE", "ALL OR NONE" in ext["alertas"],
      "-> %r" % ext["alertas"])
check("alerta MIL-STD", "MIL-STD" in ext["alertas"],
      "-> %r" % ext["alertas"])
check("resumen de una linea para el correo",
      isinstance(ext["resumen"], str) and " | " in ext["resumen"],
      "-> %r" % ext["resumen"])

# Nunca lanza y siempre devuelve las mismas claves.
_vacio = pliego.extraccion_ejecutiva("")
check("texto vacio devuelve estructura completa",
      set(_vacio) == {"items", "logistica", "tiempos", "alertas", "resumen"}
      and _vacio["items"] == [] and _vacio["resumen"] == "",
      "-> %r" % _vacio)
check("None tampoco lanza",
      pliego.extraccion_ejecutiva(None)["items"] == [])
check("un texto sin nada no inventa ciudad ni ZIP",
      pliego.extraccion_ejecutiva("Nothing to see here.")["logistica"]
      == {"ciudad": "", "estado": "", "zip": "", "fob": ""})

# El contexto opcional aporta lo que no esta en el texto.
_ext_ctx = pliego.extraccion_ejecutiva(
    "CLIN 0001 Widget | 2 EA", {"cierre": "2026-12-20 14:00 ET",
                                "destino": "Killeen, TX", "zip": "76543"})
check("el cierre del contexto manda",
      _ext_ctx["tiempos"]["cierre"] == "2026-12-20 14:00 ET",
      "-> %r" % _ext_ctx["tiempos"])
check("y el destino del contexto rellena el hueco",
      _ext_ctx["logistica"]["ciudad"] == "Killeen, TX"
      and _ext_ctx["logistica"]["zip"] == "76543",
      "-> %r" % _ext_ctx["logistica"])

# pliego_data NO se toca: su conjunto de claves sigue siendo el de siempre.
_p = pliego.pliego_data(None, None, None)
check("pliego_data conserva exactamente sus claves",
      set(_p) == {"notice_id", "descripcion", "pliego_largo", "pdf_corpus",
                  "pdf_excerpt", "full_text_head", "pdf_ok", "pdf_motivo",
                  "pdf_chars", "pdf_tope"}, "-> %r" % sorted(_p))


# ===========================================================================
# 4) TELEGRAM MIN SCORE Y LA CABECERA
# ===========================================================================
_linea("4) NOTIFICACION: UMBRAL Y CABECERA")


def _ficha() -> dict:
    """Una ficha minima que formatear_analisis acepta sin quejarse."""
    return {
        "notice_id": "F21-TEST", "viable": True, "motivo_descarte": "",
        "is_degraded": False, "sin_descripcion": False,
        "title": "Válvulas hidráulicas 12V", "producto": "Válvulas",
        "modelo_especifico": "", "unidad_medida": "EA", "cantidad_total": 100,
        "especificacion_tecnica_clave": "NSN 4820-01-234-5678",
        "lugar_entrega": "Albuquerque, NM", "nsn": "4820-01-234-5678",
        "numeros_parte": ["4J-2210"], "fuente_aprobada": "",
        "empaque": "", "entregas": ["Albuquerque, NM"], "notas_descarga": "",
        "cumple": [], "precio_unitario_costo": 500.0,
        "precio_unitario_mercado": 700.0, "precio_unitario_oferta": 745.0,
        "ganancia_por_unidad": 245.0, "valor_contrato_usd": 74500.0,
        "costo_total_usd": 50000.0, "ganancia_total_usd": 24500.0,
        "margen_bruto_porcentaje": 32.9, "costo_factoring_usd": 2607.5,
        "ganancia_neta_usd": 21892.5, "margen_neto_porcentaje": 24.3,
        "precio_oferta_sugerido_usd": 74500.0, "escenarios_oferta": [],
        "precios_historicos": {"sin_datos": True},
        "facilidad_comercializacion": "COTS", "motivo_facilidad": "",
        "estrategia_oferta": "Ofertar a 74500 USD",
        "razonamiento_oferta": "Ofertar 12% bajo el presupuesto.",
        "busquedas_distribuidores": ["valvulas"],
        "query_google_proveedores": "valvulas",
        "distribuidores_candidatos": [
            {"nombre": "Grainger", "tipo": "mayorista", "porque": "stock",
             "verificar": "Grainger"},
            {"nombre": "McMaster", "tipo": "casa", "porque": "stock",
             "verificar": "McMaster"},
            {"nombre": "Radwell", "tipo": "mayorista MRO", "porque": "stock",
             "verificar": "Radwell"},
        ],
        "margen_por_distribuidor": "", "nivel_riesgo": "medio",
        "preguntas_criticas": [], "observaciones": "",
        "naics": "333241", "psc": "4820", "solicitation": "W560",
        "set_aside": "Total Small Business", "limite": "2026-12-20",
        "posted": "2026-11-01", "agencia": "Department of the Army",
        "contacto": "a@b.mil", "ui_link": "https://x", "anexos": [],
    }


_fichas = [
    (5, {"diagnostico": {"score": 50}}, "bajo el umbral"),
    (90, {"diagnostico": {"score": 90}}, "por encima del umbral"),
    (80, {"diagnostico": {"score": 75}}, "justo en el umbral"),
    (70, {"diagnostico": {"days_to_deadline": 30}}, "sin clave score"),
    (60, {}, "sin diagnostico"),
    (10, "no es dict", "ficha ilegible"),
]
for _puntos, _reg, _nota in _fichas:
    _fuera = scanner.filtrar_notificables([(_puntos, _reg)])
    if _nota in ("bajo el umbral",):
        check(f"TELEGRAM_MIN_SCORE 75 deja fuera: {_nota}",
              _fuera == [], "-> %r" % _fuera)
    elif _nota in ("ficha ilegible",):
        check(f"TELEGRAM_MIN_SCORE deja fuera: {_nota}",
              _fuera == [], "-> %r" % _fuera)
    else:
        check(f"TELEGRAM_MIN_SCORE deja pasar: {_nota}",
              _fuera == [(_puntos, _reg)], "-> %r" % _fuera)

# El orden se conserva, que es lo que MAX_NOTIFICACIONES necesita.
_lote = [(90, {"diagnostico": {"score": 90}}),
         (50, {"diagnostico": {"score": 50}}),
         (80, {"diagnostico": {"score": 80}})]
check("conserva el orden relativo",
      [p for p, _ in scanner.filtrar_notificables(_lote)] == [90, 80],
      "-> %r" % scanner.filtrar_notificables(_lote))

# El umbral es configurable y 0 lo apaga.
_antes = config.TELEGRAM_MIN_SCORE
try:
    config.TELEGRAM_MIN_SCORE = 40
    check("umbral configurable a la baja",
          scanner.filtrar_notificables([(30, {"diagnostico": {"score": 35}})])
          == [] and
          scanner.filtrar_notificables(
              [(30, {"diagnostico": {"score": 45}})]) != [])
    config.TELEGRAM_MIN_SCORE = 0
    check("umbral 0 apaga la compuerta",
          scanner.filtrar_notificables(
              [(5, {"diagnostico": {"score": 1}})]) != [])
    config.TELEGRAM_MIN_SCORE = -1
    check("umbral negativo tambien la apaga",
          scanner.filtrar_notificables(
              [(5, {"diagnostico": {"score": 1}})]) != [])
finally:
    config.TELEGRAM_MIN_SCORE = _antes

# El bloqueo duro sigue mandando solo: no se doblega ante el score.
check("un hard_reject sigue fuera aunque el score sea 100",
      scanner.filtrar_notificables(
          [(100, dict(_ficha(),
                      hard_reject="palabra clave de defensa: HIMARS",
                      diagnostico={"score": 100}))]) == [])

# --- LA CABECERA ---
_h_con = tn.formatear_analisis(dict(_ficha(), diagnostico={
    "verdict": "CANDIDATE_RFQ", "score": 87, "days_to_deadline": 30,
    "matched_rules": [], "key_findings": [], "viability_summary": "",
    "criticas": [], "altas": [], "avisos": [], "rfq_habilitado": True,
    "motivo_rfq": ""}))
check("la cabecera de SCORE aparece",
      "SCORE: <b>87/100</b>" in _h_con, "-> falta")
check("trae el tipo de paquete y el set-aside",
      "1 ÍTEM COTS" in _h_con and "Total Small Business" in _h_con,
      "-> %r" % [l for l in _h_con.splitlines() if "SCORE" in l])
check("va debajo del saludo y encima del producto",
      _h_con.find("¡Amo, oportunidad") < _h_con.find("SCORE: <b>87")
      < _h_con.find("📦"), "-> %d" % _h_con.find("SCORE: <b>87"))
check("y el RFQ sigue pintandose",
      "RFQ Listo para Enviar" in _h_con or "RFQ en pausa" in _h_con)

_h_sin = tn.formatear_analisis(dict(_ficha(), diagnostico={
    "days_to_deadline": 30}))
check("sin clave score no hay cabecera", "SCORE: <b>" not in _h_sin)
_h_nada = tn.formatear_analisis(dict(_ficha()))
check("sin diagnostico tampoco", "SCORE: <b>" not in _h_nada)
check("y la ficha vieja sale byte a byte igual",
      _h_sin == tn.formatear_analisis(
          dict(_ficha(), diagnostico={"days_to_deadline": 30})))

# MULTI-ITEM cuando el aviso trae varios numeros de parte.
check("varios numeros de parte se leen como MULTI-ITEM",
      tn._tipo_paquete({"numeros_parte": ["A-1", "B-2"]}) == "MULTI-ÍTEM")
check("un solo numero es 1 ITEM COTS",
      tn._tipo_paquete({"numeros_parte": ["A-1"]}) == "1 ÍTEM COTS")
check("sin datos se asume 1 ITEM COTS",
      tn._tipo_paquete({}) == "1 ÍTEM COTS")

# La compuerta esta ANTES del recorte y del envio (mismo orden de siempre).
_src = ""
try:
    import inspect as _inspect
    _src = _inspect.getsource(scanner.escanear)
except Exception:
    _src = ""
check("filtrar_notificables sigue antes del recorte y del envio",
      _src.find("filtrar_notificables(viables)") > 0
      and _src.find("top = notificables[")
      > _src.find("filtrar_notificables(viables)")
      and _src.find("telegram_notify.enviar")
      > _src.find("top = notificables["), "-> fuente")

# El embudo NO gana tramos nuevos: la identidad rechazos + puntuales ==
# traidas que protege test_fase10 depende de que no los haya.
_tramos = [k for k, _ in scanner.ETIQUETAS_EMBUDO]
check("ETIQUETAS_EMBUDO no gana tramos nuevos",
      "excluded_set_aside" not in _tramos
      and "excluded_service" not in _tramos, "-> %r" % _tramos)
check("pero el tramo por el que se cuentan sigue ahi", "puntaje" in _tramos)


# ===========================================================================
# 5) INTANGIBLES
# ===========================================================================
_linea("5) INTANGIBLES")

check("no se creo ningun strategy_params.json en vivo",
      not os.path.exists(os.path.join(
          os.path.dirname(os.path.abspath(__file__)),
          "strategy_params.json")))
_env_malas = [k for k in os.environ
              if k in ("EXCLUDED_SERVICE_KEYWORDS", "TELEGRAM_MIN_SCORE",
                       "NAICS_FAVORABLES")]
check("el test no dejo variables de entorno filtradas",
      _env_malas == [], "-> %r" % _env_malas)
check("los defaults de config siguen intactos",
      config.PUNTAJE_MINIMO == 6 and config.MAX_NOTIFICACIONES == 10
      and config.TELEGRAM_MIN_SCORE == 75,
      "-> %r %r %r" % (config.PUNTAJE_MINIMO, config.MAX_NOTIFICACIONES,
                       config.TELEGRAM_MIN_SCORE))

# hard_reject sigue ahi y sigue cortando lo que siempre corto: la capa
# nueva no se lo comio ni le cambio las formulas. Se monta sobre el mismo
# aviso PASA que usa test_fase15, para que solo cambie el titulo.
import hard_reject as hr                             # noqa: E402
_BASE_HR = {
    "title": "Commercial laptops and docking stations for field offices",
    "agencia": "Department of Agriculture / Office of CIO",
    "psc": "7025",
    "set_aside": "Total Small Business Set-Aside",
    "ganancia_neta_usd": 12000.0,
    "valor_contrato_usd": 60000.0,
    "diagnostico": {"days_to_deadline": 30},
}
check("hard_reject sigue pasando un suministro limpio",
      hr.motivo_bloqueo(dict(_BASE_HR,
                             title="Supply of construction materials and "
                                   "fasteners")) == "",
      "-> %r" % hr.motivo_bloqueo(dict(
          _BASE_HR, title="Supply of construction materials and fasteners")))
check("y sigue cortando el servicio presencial",
      "servicio" in hr.motivo_bloqueo(dict(
          _BASE_HR, title="Recurring maintenance of the chillers")),
      "-> %r" % hr.motivo_bloqueo(dict(
          _BASE_HR, title="Recurring maintenance of the chillers")))

print()
print("=" * 76)
if FALLA:
    print("RESULTADO: %d fallo(s)" % FALLA)
    sys.exit(1)
print("RESULTADO: radar COTS (ingesta, puntuacion, pliego y Telegram) "
      "en verde")
print("=" * 76)
