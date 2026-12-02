# -*- coding: utf-8 -*-
"""
test_prioridad.py - Fase 14: que salgan primero las licitaciones que valen.

Cubre los cinco puntos del encargo, en el mismo orden:

  1) Senales comerciales de viabilidad en filters.puntuar (bonos) y la
     inversion de "or equal", que antes RESTABA -3.
  2) Ganancia neta con factoring descontado en la rama de respaldo (que
     devolvia la BRUTA) y certeza de la estimacion.
  3) Orden de salida por prioridad compuesta, no por (margen, puntos).
  4) El RFQ refleja item, cantidad, destino y fecha de cierre.
  5) Nada de lo anterior toca friccion_engine ni hard_reject.

Convencion: script con `check()` propio y `RESULTADO:`, como el resto de la
suite. Se corre como proceso aparte (`python test_prioridad.py`).
"""
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

DB = os.path.join(tempfile.gettempdir(), "kyo_test_prioridad.db")
for _s in ("", "-wal", "-shm"):
    try:
        os.remove(DB + _s)
    except OSError:
        pass

os.environ["DB_PATH"] = DB
os.environ["DRY_RUN"] = "1"
os.environ["SAM_API_KEY"] = "x"
os.environ["GEMINI_API_KEY"] = "x"
# Sin esto el analisis economico se rellena con precios de USAspending.
os.environ["PRECIOS_HISTORICOS"] = "0"
os.environ["PLIEGO_LARGO_EN_ANALISIS"] = "0"
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

FALLA = 0


def check(nombre, cond, extra=""):
    global FALLA
    if cond:
        print(f"  OK    {nombre}")
    else:
        FALLA += 1
        print(f"  FALLA {nombre} {extra}")


import config
import filters
import gemini_analyzer as ga
import prioridad
import telegram_notify as tn
import distribuidores


# ==========================================================================
#  Utilidades
# ==========================================================================
def puntua(titulo, desc="", set_aside=""):
    """puntuar() sobre un aviso con fecha RELATIVA, como test_scoring."""
    opp = {
        "title": titulo, "naicsCode": "332999",
        "classificationCode": "2915", "typeOfSetAside": set_aside,
        "responseDeadLine":
            (datetime.now(timezone.utc) + timedelta(days=10)).isoformat(),
    }
    return filters.puntuar(opp, desc)


def _campo(cuerpo, etiqueta):
    """El valor de un campo del RFQ, con los trozos de textwrap unidos."""
    for linea in cuerpo.split("\n"):
        g = linea.strip()
        if g.startswith(etiqueta):
            return g[len(etiqueta):].strip()
    return ""


class _RespuestaFalsa:
    def __init__(self, texto):
        self.text = texto


class _ModelosFalsos:
    def __init__(self):
        self.json = "{}"
        self.texto_prompt = ""

    def generate_content(self, model=None, contents=None, config=None):
        self.texto_prompt = contents if isinstance(contents, str) else str(contents)
        return _RespuestaFalsa(self.json)


class _ClienteFalso:
    def __init__(self):
        self.models = _ModelosFalsos()


def _analizar_con(json_texto, opp, desc="desc", lugar="Arizona"):
    """analizar() completo con una respuesta fija de Gemini (sin red)."""
    cliente = _ClienteFalso()
    cliente.models.json = json_texto
    original = ga._get_cliente
    ga._get_cliente = lambda: cliente
    try:
        return ga.analizar(opp, desc, lugar)
    finally:
        ga._get_cliente = original


_OPP = {
    "noticeId": "abc123", "title": "WIDGETS", "naicsCode": "332999",
    "classificationCode": "2915", "solicitationNumber": "W911RZ26Q0001",
    "typeOfSetAside": "SBA",
    "responseDeadLine":
        (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
    "postedDate": (datetime.now(timezone.utc) - timedelta(days=5)).isoformat(),
    "fullParentPathName": "DEPT OF DEFENSE.ARMY",
    "uiLink": "https://sam.gov/x",
    "pointOfContact": [{"fullName": "Jane", "email": "j@d.army.mil"}],
}


# ==========================================================================
print("=" * 72)
print("1) SENALES COMERCIALES: los bonos nuevos")
print("=" * 72)

# --- 1.1 funcion pura -----------------------------------------------------
b, m = filters.bonos_comerciales("")
check("Texto vacio no da nada", b == 0 and m == [], f"-> {b} {m}")

b, m = filters.bonos_comerciales("brand name or equal")
check("brand name or equal suma BONO_MARCA_O_EQUAL",
      b >= config.BONO_MARCA_O_EQUAL, f"-> {b} {m}")
check("  y lo explica en los motivos", any("marca o igual" in x for x in m),
      f"-> {m}")

b, m = filters.bonos_comerciales("or equal")
check("'or equal' suelto tambien cuenta", b >= config.BONO_MARCA_O_EQUAL,
      f"-> {b} {m}")

b, m = filters.bonos_comerciales("brand name only")
check("'brand name NO bonifica: es lo contrario",
      b == 0 and not m, f"-> {b} {m}")

b, m = filters.bonos_comerciales("commercial specification for widgets")
check("Especificacion comercial explicita suma",
      b >= config.BONO_ESPEC_COMERCIAL, f"-> {b} {m}")

b, m = filters.bonos_comerciales("commercial packaging required")
check("'commercial packaging' NO suma (lo pide tambien un pliego MIL)",
      b == 0 and not m, f"-> {b} {m}")

b, m = filters.bonos_comerciales("NSN 5340-00-236-1140 bracket")
check("NSN en formato 4-2-3-4 suma como codigo",
      b >= config.BONO_CODIGO_IDENTIFICADO, f"-> {b} {m}")
check("  y nombra el codigo exacto",
      any("5340-00-236-1140" in x for x in m), f"-> {m}")

b, m = filters.bonos_comerciales("replacement part number 12345")
check("P/N etiquetado suma", b >= config.BONO_CODIGO_IDENTIFICADO,
      f"-> {b} {m}")

b, m = filters.bonos_comerciales("spare parts for the field")
check("Un titulo sin ninguna senal no suma nada", b == 0 and m == [],
      f"-> {b} {m}")

b, m = filters.bonos_comerciales(
    "brand name or equal commercial specification NSN 5340-00-236-1140")
check("Los tres bonos a la vez llegan al maximo declarado (+10)",
      b == (config.BONO_MARCA_O_EQUAL + config.BONO_ESPEC_COMERCIAL
            + config.BONO_CODIGO_IDENTIFICADO), f"-> {b}")

# --- 1.2 inversion de "or equal" dentro de puntuar ------------------------
# Mismo aviso, una sola frase de diferencia: asi el descuento viejo y el
# bono nuevo se comparan sobre la misma base, sin mezclar dos titulos.
_T_BASE = "ROTARY PUMP, HEAVY DUTY"
_T_IGUAL = "BRAND NAME OR EQUAL, ROTARY PUMP, HEAVY DUTY"

SIN_IGUAL, motivos_sin = puntua(_T_BASE)
CON_IGUAL, motivos_igual = puntua(_T_IGUAL)

check("'or equal' ya NO resta: sube exactamente su bono",
      CON_IGUAL == SIN_IGUAL + config.BONO_MARCA_O_EQUAL,
      f"-> base {SIN_IGUAL} vs {CON_IGUAL} (esperado "
      f"{SIN_IGUAL + config.BONO_MARCA_O_EQUAL})")
check("  y el motivo es de BONO, no de 'condicionante'",
      any("marca o igual" in x for x in motivos_igual), f"-> {motivos_igual}")
check("  y no aparece el motivo viejo de condicionante",
      not any(x.startswith("condicionante") for x in motivos_igual),
      f"-> {motivos_igual}")
check("  y el aviso sin la frase no gana esos puntos",
      not any("marca o igual" in x for x in motivos_sin), f"-> {motivos_sin}")

SOLO_DURA, motivos_dura = puntua("BRAND NAME ONLY, ROTARY PUMP")
check("'brand name only' sigue siendo duro (nunca bonifica)",
      any("certificacion inaccesible" in x for x in motivos_dura)
      and not any("marca o igual" in x for x in motivos_dura),
      f"-> {motivos_dura}")

# Los bonos suman sobre lo BLANDO, pero no convierten en viable un aviso
# con una certificacion inaccesible: esa sigue restando y sigue bajo el
# piso que decide si se gasta una llamada a Gemini.
CON_DURO, motivos_duro = puntua(
    "CAGE CODE, BRAND NAME OR EQUAL, ROTARY PUMP, HEAVY DUTY")
check("La certificacion inaccesible deja el aviso MAS abajo que sin ella",
      CON_DURO < CON_IGUAL, f"-> {CON_DURO} vs {CON_IGUAL}")
check("  y sigue por debajo del piso de viabilidad",
      CON_DURO < config.PUNTAJE_MINIMO,
      f"-> {CON_DURO} vs {config.PUNTAJE_MINIMO}")
check("  con la certificacion en los motivos",
      any("certificacion inaccesible" in x for x in motivos_duro),
      f"-> {motivos_duro}")

# --- 1.3 el veto legal sigue mandando por delante -------------------------
VETO, motivos_veto = puntua(
    "brand name or equal commercial specification NSN 5340-00-236-1140",
    set_aside="8(a)")
check("Los bonos NO compensan un set-aside ilegal para L.A.M.B.: sigue 0",
      VETO == 0, f"-> {VETO} {motivos_veto}")

# --- 1.4 el small business set-aside ya estaba, y sigue -------------------
SA, motivos_sa = puntua("ROTARY PUMP, HEAVY DUTY",
                        set_aside="Total Small Business")
check("Small Business Set-aside sigue sumando su bono de siempre",
      SA == SIN_IGUAL + config.SET_ASIDE_PYME_PUNTOS,
      f"-> {SIN_IGUAL} + {config.SET_ASIDE_PYME_PUNTOS} = {SA}")
check("  con el mismo motivo de siempre",
      any("total small business" in x for x in motivos_sa), f"-> {motivos_sa}")

print()


# ==========================================================================
print("=" * 72)
print("2) PRIORIDAD: gana quien entra mas, no quien tiene mejor porcentaje")
print("=" * 72)

# El caso que manda el usuario, montado a mano: el mismo aviso, la misma
# fecha, la misma certeza. Solo cambian la ganancia y el margen.
AVISO_POCO = {
    "ganancia_neta_usd": 500.0, "margen_neto_porcentaje": 40.0,
    "diagnostico": {"days_to_deadline": 21}, "certeza_financiera": "alta",
}
AVISO_BASTANTE = {
    "ganancia_neta_usd": 9000.0, "margen_neto_porcentaje": 28.0,
    "diagnostico": {"days_to_deadline": 21}, "certeza_financiera": "alta",
}

p_poco, _ = prioridad.prioridad(9, AVISO_POCO)
p_bueno, _ = prioridad.prioridad(8, AVISO_BASTANTE)
check("La prioridad es 0..100 y finita",
      0.0 <= p_bueno <= 100.0 and 0.0 <= p_poco <= 100.0,
      f"-> {p_poco} / {p_bueno}")
check("Manda el de $9.000 netos aunque tenga MENOS margen y MENOS puntos",
      p_bueno > p_poco, f"-> poco {p_poco:.2f} vs bueno {p_bueno:.2f}")

# La clave vieja, para dejar escrito por que se cambio.
def _clave_viejo(puntos, a):
    neto = a.get("margen_neto_porcentaje")
    if not isinstance(neto, (int, float)):
        neto = -1.0
    return (neto, puntos)


orden_viejo = sorted(
    [(9, AVISO_POCO), (8, AVISO_BASTANTE)], key=lambda x: _clave_viejo(*x),
    reverse=True)
check("La clave vieja lo tenia AL REVES (esto es lo que se corrigio)",
      orden_viejo[0][1] is AVISO_POCO, "-> la vieja ponia al de $500 primero")

# Y el orden real, con la clave que usa el escaner.
orden_nuevo = sorted(
    [(9, AVISO_POCO), (8, AVISO_BASTANTE)], key=prioridad.clave,
    reverse=True)
check("La clave nueva pone primero el de $9.000",
      orden_nuevo[0][1] is AVISO_BASTANTE)

# --- monotonia y pesos ----------------------------------------------------
mas_ganancia = dict(AVISO_BASTANTE, ganancia_neta_usd=25000.0)
check("Mas ganancia neta nunca baja la prioridad",
      prioridad.prioridad(8, mas_ganancia)[0] >= p_bueno,
      f"-> {prioridad.prioridad(8, mas_ganancia)[0]:.2f} vs {p_bueno:.2f}")

mas_margen = dict(AVISO_BASTANTE, margen_neto_porcentaje=45.0)
check("Mejor margen nunca baja la prioridad",
      prioridad.prioridad(8, mas_margen)[0] >= p_bueno)

mas_dias = dict(AVISO_BASTANTE,
                diagnostico={"days_to_deadline": 30})
check("Mas colchon de dias nunca baja la prioridad",
      prioridad.prioridad(8, mas_dias)[0] >= p_bueno)

check("Los tres pesos suman 100 (la prioridad es legible en una linea)",
      config.PRIORIDAD_PESO_GANANCIA + config.PRIORIDAD_PESO_MARGEN
      + config.PRIORIDAD_PESO_DIAS == 100,
      f"-> {config.PRIORIDAD_PESO_GANANCIA}+{config.PRIORIDAD_PESO_MARGEN}"
      f"+{config.PRIORIDAD_PESO_DIAS}")

check("La ganancia pesa mas que el margen, que es el punto del encargo",
      config.PRIORIDAD_PESO_GANANCIA > config.PRIORIDAD_PESO_MARGEN,
      f"-> {config.PRIORIDAD_PESO_GANANCIA} vs "
      f"{config.PRIORIDAD_PESO_MARGEN}")

# --- los datos ausentes no hunden al aviso --------------------------------
SIN_DATO = {"diagnostico": {"days_to_deadline": 10}}
p_sin, motivos_sin = prioridad.prioridad(8, SIN_DATO)
check("Un aviso sin ningun dato numerico no da negativo",
      p_sin >= 0.0, f"-> {p_sin}")
check("  y dice por que le falta todo", len(motivos_sin) >= 3,
      f"-> {motivos_sin}")

MALFORMADO = {"ganancia_neta_usd": "nada", "margen_neto_porcentaje": None,
              "diagnostico": None}
check("Tipos raros no revientan la calculadora",
      prioridad.prioridad(0, MALFORMADO)[0] >= 0.0)

check("Un margen neto no numerico se trata como ausente (-1)",
      prioridad.clave((10, {"margen_neto_porcentaje": "x"}))[2] == -1.0)

# --- la baja certeza baja, pero no mata -----------------------------------
ALTA = dict(AVISO_BASTANTE, certeza_financiera="alta")
BAJA = dict(AVISO_BASTANTE, certeza_financiera="baja")
p_alta, _ = prioridad.prioridad(8, ALTA)
p_baja, motivos_baja = prioridad.penalizacion_certeza(BAJA)
check("La baja certeza resta exactamente el castigo configurado",
      abs((p_alta - prioridad.prioridad(8, BAJA)[0])
          - config.PRIORIDAD_CASTIGO_BAJA) < 1e-9,
      f"-> {p_alta:.2f} vs {prioridad.prioridad(8, BAJA)[0]:.2f}")
check("  y el motivo lo explica",
      any("baja certeza" in x for x in motivos_baja), f"-> {motivos_baja}")

SIN_CAMPO = dict(AVISO_BASTANTE)
SIN_CAMPO.pop("certeza_financiera", None)
check("Un registro LEGADO sin el campo no se castiga",
      abs(prioridad.penalizacion_certeza(SIN_CAMPO)[0]) < 1e-9)

check("Media no se castiga (solo 'baja')",
      abs(prioridad.penalizacion_certeza(
          dict(AVISO_BASTANTE, certeza_financiera="media"))[0]) < 1e-9)

# --- el desempate es el margen neto de siempre ----------------------------
EMPATE_A = dict(AVISO_BASTANTE, ganancia_neta_usd=9000.0,
                margen_neto_porcentaje=30.0)
EMPATE_B = dict(AVISO_BASTANTE, ganancia_neta_usd=9000.0,
                margen_neto_porcentaje=12.0)
check("A igual prioridad y ganancia, gana el mejor margen (desempate)",
      prioridad.clave((8, EMPATE_A))[2] > prioridad.clave((8, EMPATE_B))[2],
      "-> el margen neto dejo de ser la jerarquia y es el desempate")

# --- los dias viven dentro de diagnostico ---------------------------------
check("days_to_deadline se lee dentro de diagnostico (Fase 9)",
      prioridad.dias({"diagnostico": {"days_to_deadline": 7}}) == 7.0)
check("  y tambien en la raiz, por si el registro viene plano",
      prioridad.dias({"days_to_deadline": 5}) == 5.0)
check("Dias negativos (cierre vencido) no empujan la prioridad hacia abajo",
      prioridad.dias({"diagnostico": {"days_to_deadline": -3}}) == 0.0)
check("Dias ausentes dan 0, no un error",
      prioridad.dias({}) == 0.0)

print()


# ==========================================================================
print("=" * 72)
print("3) LA RAMA DE RESPALDO NO PUEDE DEVOLVER LA GANANCIA BRUTA")
print("=" * 72)

# Sin cantidad ni precio unitario no hay cuenta por unidad: es exactamente
# la rama que hasta Fase 14 devolvia `ganancia_total_usd` como si fuera
# neta, con el factoring sin descontar.
FALLBACK = '''{
  "viable": true,
  "producto": "Repuestos varios",
  "valor_contrato_usd": 50000,
  "costo_total_usd": 40000,
  "ganancia_total_usd": 10000,
  "margen_bruto_porcentaje": 20.0,
  "costo_factoring_usd": 1750,
  "margen_neto_porcentaje": 19.6
}'''

a = _analizar_con(FALLBACK, _OPP, desc="repuestos para el escuadron")

check("La ganancia NETA es menor que la bruta (el factoring se descuento)",
      a["ganancia_neta_usd"] is not None
      and a["ganancia_neta_usd"] < a["ganancia_total_usd"],
      f"-> neta {a['ganancia_neta_usd']} vs bruta {a['ganancia_total_usd']}")

# Fase 15: la neta es ya BRUTA - factoring - flete, con el mismo flete
# que aplico gemini_analyzer (lugar="Arizona" -> CONUS -> multiplicador 1).
_flete = 50000 * config.FLETE_PCT * a.get("multiplicador_flete", 1.0)
_esperado = 10000 - 50000 * config.FACTORING_PCT - _flete
check(f"neta = bruta - factoring - flete ({_esperado:,.2f})",
      abs(a["ganancia_neta_usd"] - _esperado) < 0.01,
      f"-> {a['ganancia_neta_usd']}")

check("El margen neto se RECALCULO y no se quedo con el de la IA (19.6)",
      abs(a["margen_neto_porcentaje"] - _esperado / 50000 * 100) < 0.01,
      f"-> {a['margen_neto_porcentaje']}")

check("La certeza de esta estimacion es BAJA (no hay codigo ni detalle)",
      a.get("certeza_financiera") == "baja",
      f"-> {a.get('certeza_financiera')} {a.get('certeza_motivos')}")

check("  y los motivos estan escritos para leerlos",
      isinstance(a.get("certeza_motivos"), list)
      and len(a.get("certeza_motivos") or []) >= 3,
      f"-> {a.get('certeza_motivos')}")

# Y la rama buena, que no se toca: sigue cuadrando igual que siempre.
BUENA = '''{
  "viable": true,
  "producto": "Laptops",
  "cantidad_total": 50,
  "precio_unitario_costo": 1200,
  "precio_unitario_oferta": 1450,
  "precio_unitario_mercado": 1249,
  "valor_contrato_usd": 72500,
  "nsn": "7010-01-594-3245",
  "especificacion_tecnica_clave": "i5-1345U, 16GB RAM, 512GB SSD"
}'''

b = _analizar_con(BUENA, _OPP, desc="fifty laptops")
# Fase 15: la rama buena resta factoring Y flete. El flete se recalcula
# desde config para que el test sobreviva a un cambio de FLETE_PCT.
_b_flete = 72500 * config.FLETE_PCT * b.get("multiplicador_flete", 1.0)
check("La rama buena sigue restando factoring y flete",
      abs(b["ganancia_neta_usd"]
          - (12500 - 72500 * config.FACTORING_PCT - _b_flete)) < 0.01,
      f"-> {b['ganancia_neta_usd']}")
# Aqui la oferta ES el techo (72,500 = 50 x 1,450), o sea que no hay
# margen de descuento: es justo el caso que el encargo dice bajar de
# prioridad. No se esconde, se marca.
check("  y la certeza es MEDIA: la oferta es el 100% del techo",
      b.get("certeza_financiera") == "media",
      f"-> {b.get('certeza_financiera')} {b.get('certeza_motivos')}")
check("  con el motivo del techo escrito",
      any("100%" in x for x in (b.get("certeza_motivos") or [])),
      f"-> {b.get('certeza_motivos')}")
check("  y los campos nuevos existen en el analisis",
      "certeza_financiera" in b and "certeza_motivos" in b)

# Ofertando POR DEBAJO del techo, la misma estimacion queda limpia.
CON_MARGEN = BUENA.replace("}", ', "precio_oferta_sugerido_usd": 65000}')
c = _analizar_con(CON_MARGEN, _OPP, desc="fifty laptops")
check("Con margen de descuento la certeza es ALTA",
      c.get("certeza_financiera") == "alta",
      f"-> {c.get('certeza_financiera')} {c.get('certeza_motivos')}")
check("  y sin motivos de alerta",
      not (c.get("certeza_motivos") or []),
      f"-> {c.get('certeza_motivos')}")

print()


# ==========================================================================
print("=" * 72)
print("4) EL RFQ REFLEJA ITEM, CANTIDAD, DESTINO Y CIERRE")
print("=" * 72)

FICHA = {
    "title": "Batteries, Lead-Acid, 12 Volt, Group 31, Heavy Duty",
    "producto": "Baterias 12V Grupo 31",
    "lugar_entrega": "Norfolk / VA / USA",
    "limite": (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
    "valor_contrato_usd": 85000.0,
    "unidad_medida": "EA", "cantidad_total": 500,
    "especificacion_tecnica_clave": "12V, Group 31, 1000 CCA, 200 min reserve",
    "busquedas_distribuidores": ["battery group 31 wholesale"],
    "distribuidores_candidatos": [
        {"nombre": "Grainger", "tipo": "mayorista industrial",
         "porque": "stock", "verificar": "Grainger batteries"},
    ],
}

d = distribuidores.para_oportunidad(
    FICHA["busquedas_distribuidores"], FICHA["producto"],
    FICHA["lugar_entrega"], "", FICHA["distribuidores_candidatos"])
rfq = "\n".join(tn._bloque_rfq(FICHA, d))

_item = _campo(rfq, "Item:")
check("El RFQ nombra el ITEM", FICHA["title"][:20] in _item,
      f"-> {repr(_item)}")

_cant = _campo(rfq, "Quantity:")
check("El RFQ dice CANTIDAD y unidad", _cant.startswith("500"),
      f"-> {repr(_cant)}")
check("  y la unidad es la del aviso (EA)", "EA" in _cant,
      f"-> {repr(_cant)}")

_cierre = _campo(rfq, "Closing:")
check("El RFQ trae la FECHA DE CIERRE", bool(_cierre), "-> vacio")
check("  en formato fecha legible",
      any(x in _cierre for x in ("2026", "2027", "Jan", "Feb", "Mar", "Apr",
                                 "May", "Jun", "Jul", "Aug", "Sep", "Oct",
                                 "Nov", "Dec")), f"-> {repr(_cierre)}")

_dest = _campo(rfq, "Ship-To:")
check("El RFQ trae el DESTINO", "Norfolk" in _dest, f"-> {repr(_dest)}")

check("El distribuidor #1 es uno de los candidatos",
      any(x.get("nombre", "") in rfq for x in FICHA["distribuidores_candidatos"]),
      "-> no aparece ningun candidato")
check("El asunto no suelta el numero de solicitud (confidencialidad)",
      "W911RZ26Q0001" not in rfq)
check("El RFQ va entero dentro de <pre>", "<pre>" in rfq and "</pre>" in rfq)

print()


# ==========================================================================
print("=" * 72)
print("5) INVARIANTES: nada de lo anterior toca las capas viejas")
print("=" * 72)

import inspect
import scanner

_codigo = inspect.getsource(scanner.escanear)
check("El escaner sigue leyendo margen_neto_porcentaje (regla de embudo)",
      "margen_neto_porcentaje" in _codigo)
check("  y sigue ordenando descendente", "reverse=True" in _codigo)
check("  y su clave pasa por prioridad.orden",
      "prioridad.orden" in _codigo)

_imports = [l.strip() for l in open(prioridad.__file__, encoding="utf-8")
            if l.startswith(("import ", "from "))]
check("El modulo nuevo es puro: solo importa config",
      _imports == ["from __future__ import annotations", "import config"],
      f"-> {_imports}")

import hard_reject
check("hard_reject sigue existiendo y sigue vetando",
      hard_reject.rechazado({"title": "HIMARS launcher parts"}))
check("  y el umbral de ganancia no se movio",
      config.HARD_REJECT_MIN_GANANCIA == 8000)
check("  ni el de dias",
      config.HARD_REJECT_MIN_DIAS == 5)

import friction_engine
check("friction_engine sigue presente y con su API",
      hasattr(friction_engine, "evaluar") and hasattr(friction_engine, "rfq_permitido"))

print()
print("=" * 72)
if FALLA:
    print(f"RESULTADO: {FALLA} fallo(s)")
    sys.exit(1)
print("RESULTADO: prioridad, certeza y orden funcionan")
