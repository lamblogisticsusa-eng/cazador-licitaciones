"""
test_fase17.py - Perfil ideal ~$100k bien especificado, y un despacho que
no se queda callado.

TRENCAS, EN EL MISMO ORDEN EN QUE SE PIDIERON

 1) DIAGNOSTICO: el ciclo anterior termino con "Viables para ti: 3" y sin
    una sola tarjeta individual. El recorrido completo (scanner.py:1093 ->
    filtrar_notificables -> bucle de envio -> kyo.resumen_escaneo) mostro
    que kyo.resumen_escaneo NUNCA imprimia `notificadas`, `hard_reject` ni
    `hard_reject_motivo`, y que ETIQUETAS_EMBUDO se detiene en
    `analizadas`: el tramo post-IA no existia en la tarjeta. Los datos ya
    estaban en el resumen y ya los imprimia scanner.resumen_ciclo por
    consola; solo faltaba volcarlos a Telegram. El bloqueo era silencioso
    para el usuario, no para el log.

 2) BOOST: las licitaciones de USD 80.000 a USD 250.000 (prioridad a
    partir de USD 100.000), Total Small Business Set-Aside (FAR 19.5) y
    especificacion tecnica cerrada (marca/modelo, P/N, NSN o una
    especificacion comercial/arquetipo concreta) suben de puntaje en
    filters.puntuar y de posicion en prioridad.prioridad. Solo suman: los
    vetos de filters.puntuar, hard_reject y las formulas financieras no
    se tocan.

 3) PROMPT Y TARJA: el analizador premia ese perfil, extrae
    `marca_o_equal` y `plazo_entrega`, y la ficha de Telegram muestra la
    marca "Brand-Name or Equal", el plazo de entrega y el motivo concreto
    de viabilidad.

Convencion: script con `check()` propio y `RESULTADO:`, como el resto de la
suite. Se corre como proceso aparte (`python test_fase17.py`).
"""
import os
import sys
import tempfile

DB = os.path.join(tempfile.gettempdir(), "kyo_test_fase17.db")
for _s in ("", "-wal", "-shm"):
    try:
        os.remove(DB + _s)
    except OSError:
        pass

os.environ["DB_PATH"] = DB
os.environ["DRY_RUN"] = "0"
os.environ["SAM_API_KEY"] = "SAM-de-prueba"
os.environ["TELEGRAM_BOT_TOKEN"] = "123:FAKE"
os.environ["TELEGRAM_CHAT_ID"] = "1"
os.environ["GEMINI_API_KEY"] = "x"

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

FALLA = 0


def check(nombre, cond, extra=""):
    global FALLA
    if cond:
        print("  OK    %s" % nombre)
    else:
        FALLA += 1
        print("  FALLA %s %s" % (nombre, extra))


import config
import filters
import gemini_analyzer as ga
import gemini_conn as gc
import kyo
import prioridad
import store
import telegram_notify as tn

# Emojis en escapes: el archivo queda en ASCII puro y la comprobacion es
# la misma. \U0001F4E8 = el de mensajes, \U0001F6D1 = ALTO.
_E_ENVIADO = "\U0001F4E8"
_E_ALTO = "\U0001F6D1"

IDEAL = {
    "title": "Fluke 87V Digital Multimeter, Brand-Name or Equal",
    "typeOfSetAside": "Total Small Business Set-Aside",
    "classificationCode": "6625",
    "naicsCode": "334515",
}
DESC = ("Brand-Name or Equal: Fluke 87V. P/N FLK-87V. Firm Fixed Price, "
        "FOB Destination, FAR Part 12 commercial item. "
        "Contract value $142,000. Delivery 30 days ARO.")


# ==========================================================================
print("=" * 72)
print("1) EL PERFIL IDEAL SUMA EN filters.puntuar, Y SOLO SI CUMPLE LAS 3")
print("=" * 72)

b_ideal, m_ideal = filters.bono_perfil_ideal(IDEAL, DESC)
check("el perfil completo da 5 + 3 + 2",
      b_ideal == config.BONO_PERFIL_IDEAL + config.BONO_PERFIL_100K
      + config.BONO_PERFIL_ADQ_COMERCIAL, "-> %d" % b_ideal)
check("  y lo dice en los motivos",
      any("perfil ideal" in x for x in m_ideal), "-> %s" % m_ideal)
check("  y nombra la adquisicion limpia",
      any("adquisicion limpia" in x for x in m_ideal), "-> %s" % m_ideal)
check("  y las tres senales de compra que coincidieron",
      any("FAR Part 12" in x and "Firm-Fixed Price" in x
          and "FOB Destination" in x for x in m_ideal), "-> %s" % m_ideal)

b_90, _ = filters.bono_perfil_ideal(IDEAL, DESC.replace("$142,000", "$95,000"))
check("entre 80k y 100k da 5 + 2 (sin el tramo de 100k)",
      b_90 == config.BONO_PERFIL_IDEAL + config.BONO_PERFIL_ADQ_COMERCIAL,
      "-> %d" % b_90)
check("el tramo de 100k pesa de verdad",
      b_ideal - b_90 == config.BONO_PERFIL_100K,
      "-> %d" % (b_ideal - b_90))

check("un SBA a secas no es Total Small Business",
      filters.bono_perfil_ideal(dict(IDEAL, typeOfSetAside="SBA"), DESC)[0] == 0)
check("un 8(a) tampoco",
      filters.bono_perfil_ideal(dict(IDEAL, typeOfSetAside="8(a)"), DESC)[0] == 0)
check("fuera del rango no suma (bajo)",
      filters.bono_perfil_ideal(
          IDEAL, DESC.replace("$142,000", "$48,000"))[0] == 0)
check("fuera del rango no suma (encima del tope)",
      filters.bono_perfil_ideal(
          IDEAL, DESC.replace("$142,000", "$420,000"))[0] == 0)
check("sin especificacion cerrada no suma",
      filters.bono_perfil_ideal(
          IDEAL, "Suministro generico sin codigo. $142,000.")[0] == 0)
check("una sola senal de adquisicion no suma",
      filters.bono_perfil_ideal(
          IDEAL, "Brand-Name or Equal: Fluke 87V. $142,000.")[0]
      == config.BONO_PERFIL_IDEAL + config.BONO_PERFIL_100K)

# El texto tiene que entrar CRUDO. _texto() pasa a minusculas y borra la
# puntuacion, y valor_declarado() necesita ver "$142,000" con su signo y su
# coma: leido desde `combo` no encontraba ningun importe y el perfil
# entero se quedaba en silencio. Este es el bug que se encontro escribiendo
# la prueba.
check("valor_declarado lee el importe del texto crudo",
      (filters.valor_declarado(DESC)[0] or 0) == 142000.0,
      "-> %s" % (filters.valor_declarado(DESC),))
check("... pero NO del texto normalizado (por eso el caller manda el crudo)",
      filters.valor_declarado(filters._texto(DESC))[0] is None,
      "-> %s" % (filters.valor_declarado(filters._texto(DESC)),))

p_ideal = filters.puntuar(dict(IDEAL), DESC)
p_sin_sa = filters.puntuar(dict(IDEAL, typeOfSetAside=""), DESC)
p_sin_adq, _ = filters.puntuar(
    dict(IDEAL), "Brand-Name or Equal: Fluke 87V. $142,000.")
check("puntuar sube con el perfil completo",
      p_ideal[0] > p_sin_adq, "-> %s vs %s" % (p_ideal[0], p_sin_adq))
check("quita el set-aside y se cae",
      p_sin_sa[0] < p_ideal[0], "-> %s vs %s" % (p_sin_sa[0], p_ideal[0]))
check("el motivo del perfil llega a /debug",
      any("perfil ideal" in x for x in p_ideal[1]), "-> %s" % p_ideal[1])
check("los vetos siguen mandando: un servicio sigue fuera",
      filters.puntuar(
          {"title": "Managed IT support services",
           "typeOfSetAside": "Total Small Business Set-Aside",
           "naicsCode": sorted(config.NAICS_SERVICIOS)[0]},
          "Managed IT support help desk. Contract value $142,000.")[0]
      < config.PUNTAJE_MINIMO)
check("un valor alto solo, sin set-aside ni codigo, no dispara el perfil",
      filters.bono_perfil_ideal(
          dict(IDEAL, typeOfSetAside=""),
          "Suministro generico. Contract value $142,000.")[0] == 0)


# ==========================================================================
print()
print("=" * 72)
print("2) LA PRIORIDAD EN EL RANKING SUBE, SIN ROMPER EL 0..100")
print("=" * 72)


def ficha(valor, sa="Total Small Business", nsn="6625-01-234-5678"):
    return {
        "valor_contrato_usd": valor, "set_aside": sa, "nsn": nsn,
        "numeros_parte": [], "modelo_especifico": "",
        "ganancia_neta_usd": 12000.0, "margen_neto_porcentaje": 22.0,
        "diagnostico": {"days_to_deadline": 30},
        "certeza_financiera": "alta",
    }


bp_142, mp_142 = prioridad.bono_perfil_ideal(ficha(142000))
check("prioridad premia el ticket de 142k",
      bp_142 == config.PRIORIDAD_PERFIL_IDEAL + config.PRIORIDAD_PERFIL_100K,
      "-> %s" % bp_142)
check("prioridad premia un ticket de 90k con menos",
      prioridad.bono_perfil_ideal(ficha(90000))[0]
      == config.PRIORIDAD_PERFIL_IDEAL)
check("sin Total Small Business no suma",
      prioridad.bono_perfil_ideal(ficha(142000, sa="8(a)"))[0] == 0.0)
check("fuera del rango no suma",
      prioridad.bono_perfil_ideal(ficha(400000))[0] == 0.0)
check("sin NSN/P/N/modelo no suma",
      prioridad.bono_perfil_ideal(ficha(142000, nsn=""))[0] == 0.0)
check("numeros_parte vacio NO cuenta como codigo escrito",
      prioridad.bono_perfil_ideal(
          dict(ficha(142000, nsn=""), numeros_parte=[]))[0] == 0.0)
check("numeros_parte con algo SI cuenta",
      prioridad.bono_perfil_ideal(
          dict(ficha(142000, nsn=""), numeros_parte=["AB-123"]))[0] > 0.0)
check("un analisis sin valor no revienta",
      prioridad.bono_perfil_ideal(
          {"set_aside": "Total Small Business"})[0] == 0.0)

con = prioridad.prioridad(8, ficha(142000))
sin = prioridad.prioridad(8, dict(ficha(142000), valor_contrato_usd=400000))
check("el ranking sube con el perfil", con[0] > sin[0],
      "-> %s vs %s" % (con[0], sin[0]))
check("la prioridad sigue en 0..100", 0.0 <= con[0] <= 100.0, "-> %s" % con[0])
check("el motivo de perfil aparece en la fila de log",
      any("perfil ideal" in x for x in con[1]), "-> %s" % con[1])
check("y no tapa el desglose de siempre",
      any("ganancia neta" in x for x in con[1])
      and any("margen neto" in x for x in con[1]), "-> %s" % con[1])
check("sin perfil el numero no cambia",
      prioridad.prioridad(8, dict(ficha(400000), valor_contrato_usd=400000))[0]
      == sin[0])
check("orden() lo refleja en la clave de orden",
      prioridad.orden(8, ficha(142000), 12000.0)
      > prioridad.orden(8, dict(ficha(142000), valor_contrato_usd=400000),
                        12000.0))
check("prioridad.prioridad sigue devolviendo par (numero, motivos)",
      isinstance(con, tuple) and len(con) == 2
      and isinstance(con[0], float) and isinstance(con[1], list),
      "-> %r" % (type(con),))
check("los pesos siguen sumando 100 (no se tocaron)",
      config.PRIORIDAD_PESO_GANANCIA + config.PRIORIDAD_PESO_MARGEN
      + config.PRIORIDAD_PESO_DIAS == 100)


# ==========================================================================
print()
print("=" * 72)
print("3) EL DESPACHO DEJA DE SER SILENCIOSO")
print("=" * 72)

R = {"traidas": 40, "puntuales": 9, "analizadas": 6, "viables": 3,
     "notificadas": 0, "hard_reject": 3,
     "cuota": {"usadas": 1, "presupuesto": 3, "restantes": 2},
     "hard_reject_motivo": {"ganancia neta por debajo del minimo": 2,
                            "arquetipo de servicio u obra": 1}}
t = kyo.resumen_escaneo(R)
check("la tarjeta dice cuantas salieron",
      "Enviadas a Telegram" in t, "-> %r" % t)
check("la tarjeta dice cuantas NO salieron",
      "3 viables no salieron" in t, "-> %r" % t)
check("la tarjeta trae el emoji de enviado",
      _E_ENVIADO in t, "-> %r" % t)
check("la tarjeta trae el emoji de aviso",
      _E_ALTO in t, "-> %r" % t)
check("y desglosa por regla, de mayor a menor",
      "ganancia neta por debajo del minimo x2" in t
      and t.find("ganancia neta por debajo del minimo x2")
      < t.find("arquetipo de servicio u obra x1"), "-> %r" % t)
check("sin bloqueos no avisa de bloqueos",
      "viables no salieron" not in kyo.resumen_escaneo(
          dict(R, hard_reject=0, hard_reject_motivo={})))
check("todas enviadas se lee como tal",
      "Enviadas a Telegram: <b>3</b>" in kyo.resumen_escaneo(
          dict(R, hard_reject=0, hard_reject_motivo={}, notificadas=3)))
check("un resumen armado a mano no gana lineas nuevas",
      "Enviadas" not in kyo.resumen_escaneo({"traidas": 1, "viables": 2}))
check("un hard_reject_motivo que no es dict no revienta",
      "viables no salieron" in kyo.resumen_escaneo(
          dict(R, hard_reject_motivo="garbage")))
check("una cifra sucia no revienta",
      "Enviadas a Telegram" in kyo.resumen_escaneo(
          dict(R, notificadas=None)))
check("las etiquetas de <b> quedan balanceadas",
      t.count("<b>") == t.count("</b>"), "-> %r" % t)
check("sin &nbsp; (Telegram rechazaria el mensaje entero)",
      "&nbsp;" not in t)
check("la linea sigue despues de 'Analizados por IA'",
      t.find("Analizados por IA") < t.find("Enviadas a Telegram"),
      "-> %r" % t)
check("y antes de la cuota",
      t.find("Enviadas a Telegram") < t.find("Cuota de hoy"),
      "-> %r" % t)

# Con DRY_RUN el envio se salta en silencio: esa linea es la unica forma
# de verlo desde el chat.
_dry = config.DRY_RUN
try:
    config.DRY_RUN = True
    t_dry = kyo.resumen_escaneo(R)
finally:
    config.DRY_RUN = _dry
check("DRY_RUN queda a la vista en la tarjeta",
      "DRY_RUN activo" in t_dry, "-> %r" % t_dry)
check("y sin DRY_RUN no aparece",
      "DRY_RUN activo" not in kyo.resumen_escaneo(R))


# ==========================================================================
print()
print("=" * 72)
print("4) EL PROMPT DEL ANALIZADOR PREMIA EL PERFIL")
print("=" * 72)

_prompt = ga._construir_prompt(
    {"noticeId": "x", "title": "T"}, "desc", "Albuquerque, NM")
check("trae la seccion PERFIL IDEAL", "PERFIL IDEAL" in _prompt)
check("  y pide el rango de valor con los numeros de config",
      "%s" % "{:,.0f}".format(config.PERFIL_VALOR_MIN) in _prompt
      and "%s" % "{:,.0f}".format(config.PERFIL_VALOR_OBJETIVO) in _prompt
      and "%s" % "{:,.0f}".format(config.TOPE_USD) in _prompt)
check("  y nombra Total Small Business Set-Aside (FAR 19.5)",
      "Total Small Business Set-Aside" in _prompt)
check("  y nombra FAR Part 12, Firm-Fixed Price y FOB Destination",
      "FAR Part 12" in _prompt and "Firm-Fixed Price" in _prompt
      and "FOB Destination" in _prompt)
check("  y nombra P/N, NSN y Brand-Name or Equal",
      "Part Number" in _prompt and "NSN" in _prompt
      and "Brand-Name or Equal" in _prompt)
check("  y dice que se puede pedir RFQ directo a fabricante/distribuidor",
      "RFQ" in _prompt and "fabricante" in _prompt)
check("  y prohibe inventar el plazo", "NO lo inventes" in _prompt)
check("  y prohibe deducir la marca de un P/N",
      "NO lo deduzcas de un P/N" in _prompt)
check("pide marca_o_equal en el ESQUEMA", "marca_o_equal" in ga.ESQUEMA)
check("pide plazo_entrega en el ESQUEMA", "plazo_entrega" in ga.ESQUEMA)
check("los dos se describen en la lista de salida",
      "marca_o_equal" in _prompt and "plazo_entrega" in _prompt)
check("no se perdio motivo_facilidad (lo exige test_cots)",
      "motivo_facilidad" in _prompt)
check("no se perdio el tope de config",
      "{:,.0f}".format(config.TOPE_USD) in _prompt)
check("no se perdio el modelo economico",
      "MODELO ECONOMICO" in _prompt)
check("no se perdio la regla principal",
      "REGLA PRINCIPAL" in _prompt)
check("no se perdio LO QUE SI DESCALIFICA",
      "LO QUE SI DESCALIFICA" in _prompt)
check("el modulo sigue sin red ni telegram",
      "import telegram" not in open(ga.__file__, encoding="utf-8").read())


# ==========================================================================
print()
print("=" * 72)
print("5) LA TARJETA DE TELEGRAM MUESTRA MARCA, PLAZO Y MOTIVO")
print("=" * 72)


def ficha_completa(**extra):
    f = {
        "notice_id": "F17-TEST", "viable": True, "motivo_descarte": "",
        "is_degraded": False, "sin_descripcion": False,
        "title": "Fluke 87V Multimeter", "producto": "Multimetro digital",
        "modelo_especifico": "87V", "unidad_medida": "EA",
        "cantidad_total": 100,
        "especificacion_tecnica_clave": "NSN 6140-01-234-5678",
        "lugar_entrega": "Norfolk, VA", "nsn": "6140-01-234-5678",
        "numeros_parte": ["FLK-87V"], "fuente_aprobada": "",
        "empaque": "COMERCIAL", "entregas": ["Norfolk, VA"],
        "notas_descarga": "", "cumple": [],
        "precio_unitario_costo": 500.0, "precio_unitario_mercado": 700.0,
        "precio_unitario_oferta": 745.0, "ganancia_por_unidad": 245.0,
        "valor_contrato_usd": 142000.0, "costo_total_usd": 50000.0,
        "ganancia_total_usd": 24500.0, "margen_bruto_porcentaje": 32.9,
        "costo_factoring_usd": 2607.5, "ganancia_neta_usd": 21892.5,
        "margen_neto_porcentaje": 24.3,
        "precio_oferta_sugerido_usd": 74500.0, "escenarios_oferta": [],
        "precios_historicos": {"sin_datos": True},
        "facilidad_comercializacion": "COTS", "motivo_facilidad": "",
        "estrategia_oferta": "Ofertar a 74500 USD",
        "razonamiento_oferta": "Ofertar 12% bajo el presupuesto.",
        "busquedas_distribuidores": ["multimeter"],
        "query_google_proveedores": "fluke 87v wholesale usa",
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
        "naics": "334515", "psc": "6625", "solicitation": "W560",
        "set_aside": "Total Small Business", "limite": "2026-12-20",
        "posted": "2026-11-01", "agencia": "Department of the Army",
        "contacto": "a@b.mil", "ui_link": "https://x", "anexos": [],
        "marca_o_equal": "", "plazo_entrega": "",
    }
    f.update(extra)
    return f


H = tn.formatear_analisis(ficha_completa(
    marca_o_equal="Brand-Name or Equal: Fluke 87V",
    plazo_entrega="Delivery 30 days ARO",
    motivo_facilidad="Marca de catalogo: se pide a Grainger con precio firme.",
))
check("muestra la marca Brand-Name or Equal",
      "Brand-Name or Equal: Fluke 87V" in H, "-> falta")
check("muestra el plazo de entrega",
      "Plazo de entrega" in H and "30 days ARO" in H)
check("muestra el motivo concreto de viabilidad",
      "Viabilidad comercial" in H
      and "Marca de catalogo: se pide a Grainger" in H)
check("sigue mostrando el estimado de valor",
      "Presupuesto govt." in H and "142,000" in H)
check("sigue mostrando el P/N exacto",
      "P/N: FLK-87V" in H, "-> %r" % [l for l in H.splitlines()
                                      if "P/N" in l][:2])
check("sigue mostrando el set-aside", "Total Small Business" in H)

V = tn.formatear_analisis(ficha_completa())
check("sin marca no aparece la linea",
      "Brand-Name or Equal: Fluke" not in V)
check("sin plazo no aparece la linea", "Plazo de entrega" not in V)
check("sin motivo no aparece la linea", "Viabilidad comercial" not in V)
check("los tres son condicionales: la ficha base no crece",
      len(V) < len(H), "-> %d vs %d" % (len(V), len(H)))
check("cabe en el limite de Telegram", len(H) < 4096, "-> %d" % len(H))
check("<pre> equilibrado", H.count("<pre>") == H.count("</pre>"))
_check = H.find("<pre>")
_check_fin = H.find("</pre>")
check("la tabla financiera sigue siendo el PRIMER bloque <pre>",
      _check != -1 and _check < _check_fin
      and "Presupuesto govt." in H[_check:_check_fin],
      "-> %r" % H[_check:_check_fin][:80])
check("ninguna linea de ese primer bloque pasa de 90 columnas",
      not [l for l in H[_check:_check_fin].splitlines() if len(l) > 90],
      "-> %r" % [l for l in H[_check:_check_fin].splitlines()
                 if len(l) > 90][:1])


# ==========================================================================
print()
print("=" * 72)
print("6) LO INTOCABLE SIGUE INTACTO")
print("=" * 72)

check("gemini_conn.CAUSA_CUOTA_DIARIA sigue ahi", bool(gc.CAUSA_CUOTA_DIARIA))
check("gemini_conn no se toco en esta fase",
      "Fase 17" not in open(gc.__file__, encoding="utf-8").read())
check("hard_reject sigue bloqueando un servicio",
      bool(__import__("hard_reject").motivo_bloqueo(
          {"title": "Managed IT support services",
           "naicsCode": "541519", "typeOfSetAside": ""})))
check("filtrar_notificables sigue en el escaner",
      callable(__import__("scanner").filtrar_notificables))
check("TOPE_USD sigue en 250,000", config.TOPE_USD == 250000.0,
      "-> %s" % config.TOPE_USD)
check("MIN_USD sigue en 5,000", config.MIN_USD == 5000.0,
      "-> %s" % config.MIN_USD)
check("factoring sigue en 3.5%", abs(config.FACTORING_PCT - 0.035) < 1e-9,
      "-> %s" % config.FACTORING_PCT)
check("margen neto minimo sigue en 12%",
      config.MARGEN_NETO_MIN == 0.12, "-> %s" % config.MARGEN_NETO_MIN)
check("PUNTAJE_MINIMO sigue en 6", config.PUNTAJE_MINIMO == 6,
      "-> %s" % config.PUNTAJE_MINIMO)
check("el filtro de DLA sigue apagado",
      config.FILTER_OUT_HIGH_RISK_DLA is False)
check("el tope de notificaciones sigue en 10",
      config.MAX_NOTIFICACIONES == 10, "-> %s" % config.MAX_NOTIFICACIONES)

_imports_prioridad = [l.strip() for l in open(prioridad.__file__,
                                              encoding="utf-8")
                      if l.startswith(("import ", "from "))]
check("prioridad.py sigue importando solo config (test_prioridad lo fija)",
      _imports_prioridad == ["from __future__ import annotations",
                             "import config"],
      "-> %r" % _imports_prioridad)

# El esquema SQLite, columna por columna. El analisis se guarda como JSON
# en una sola columna, y por eso un campo nuevo del esquema de Gemini no
# exige migrar nada: se guarda solo. Se comprueba guardando uno con los
# campos NUEVOS de la Fase 17 y mirando las columnas despues.
store.init_db()
store.guardar_analisis({
    "notice_id": "fase17-schema-probe", "viable": True,
    "marca_o_equal": "Brand-Name or Equal: Fluke 87V",
    "plazo_entrega": "Delivery 30 days ARO",
})
import sqlite3
with sqlite3.connect(DB) as c:
    cols = [r[1] for r in c.execute(
        "PRAGMA table_info(analisis_guardados)").fetchall()]
    cols_proc = [r[1] for r in c.execute(
        "PRAGMA table_info(licitaciones_procesadas)").fetchall()]
    tablas = sorted(r[0] for r in c.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall())
    cuerpo = c.execute(
        "SELECT cuerpo FROM analisis_guardados WHERE notice_id=?",
        ("fase17-schema-probe",)).fetchone()
check("la tabla analisis_guardados conserva sus 4 columnas",
      cols == ["notice_id", "fecha", "viable", "cuerpo"], "-> %r" % cols)
check("licitaciones_procesadas conserva sus 5 columnas",
      cols_proc == ["notice_id", "fecha_procesado", "titulo", "viable",
                    "puntaje"], "-> %r" % cols_proc)
check("los campos nuevos se guardan sin tocar el esquema",
      bool(cuerpo) and "marca_o_equal" in cuerpo[0]
      and "plazo_entrega" in cuerpo[0], "-> %r" % (cuerpo or [""])[0][:120])
check("no se creo ninguna tabla de esta fase",
      not [t for t in tablas if "fase17" in t or "perfil" in t],
      "-> %r" % tablas)
check("siguen las tablas de siempre",
      all(t in tablas for t in ("licitaciones_procesadas", "etiquetas",
                                "cache_descripciones", "cache_busqueda",
                                "rangos_buscados", "cache_estructura",
                                "cache_pliegos", "analisis_guardados")),
      "-> %r" % tablas)

_src_punto = open(filters.__file__, encoding="utf-8").read()
check("los vetos de filters.puntuar siguen devolviendo antes del bono",
      _src_punto.index("return -100") < _src_punto.index(
          "bono_perfil_ideal(opp, crudo_txt)"))
check("no se anyadio red a filters",
      "import requests" not in _src_punto
      and "urllib" not in _src_punto)

print()
if FALLA:
    print("RESULTADO: %d fallo(s)" % FALLA)
    sys.exit(1)
print("=" * 74)
print("RESULTADO: perfil ~$100k premiado, despacho visible, intocables firmes")
print("=" * 74)
