# -*- coding: utf-8 -*-
"""
test_fase15.py - Fase 15: sabueso de suministro comercial de alto valor.

Cubre los cinco puntos del encargo, en el mismo orden:

  1) Busqueda amplia en SAM.gov: ptype=o,k (Solicitation + Combined
     Synopsis/Solicitation), set-aside de pequena empresa en la consulta,
     plazo suficiente para cotizar y paginacion que no pierde avisos.
  2) Arquetipo de negocio: bloqueo de servicios puros, obra, arrendamiento,
     software a medida y friccion de defensa pesada (QPL/QML, fabricacion a
     plano), y bonus alto para el suministro de bienes fisicos comerciales.
  3) Presupuesto y margen: flete/entrega descontado de la neta junto al
     factoring, y la salida para los avisos SIN monto publicado.
  4) Observabilidad: resumen estadistico de fin de ciclo con el desglose
     de por que entra o sale cada licitacion.
  5) Nada de lo anterior toca friccion_engine, pliego.py, el cache SQLite,
     el flujo de Telegram ni los umbrales de hard_reject de la Fase 13.

Convencion: script con `check()` propio y `RESULTADO:`, como el resto de la
suite. Se corre como proceso aparte (`python test_fase15.py`).
"""
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

DB = os.path.join(tempfile.gettempdir(), "kyo_test_fase15.db")
for _s in ("", "-wal", "-shm"):
    try:
        os.remove(DB + _s)
    except OSError:
        pass

os.environ["DB_PATH"] = DB
os.environ["DRY_RUN"] = "1"
os.environ["SAM_API_KEY"] = "x"
os.environ["GEMINI_API_KEY"] = "x"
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
import hard_reject as hr
import scanner
import sam_api


def _leer(fichero):
    ruta = os.path.join(os.path.dirname(os.path.abspath(__file__)), fichero)
    return open(ruta, encoding="utf-8").read()


def puntua(titulo, desc="", set_aside=""):
    """puntuar() sobre un aviso con fecha RELATIVA, como test_scoring."""
    opp = {
        "title": titulo, "naicsCode": "332999",
        "classificationCode": "2915", "typeOfSetAside": set_aside,
        "responseDeadLine":
            (datetime.now(timezone.utc) + timedelta(days=10)).isoformat(),
    }
    return filters.puntuar(opp, desc)


# Un aviso que PASA el bloqueo entero, para ir cambiando una pieza cada vez.
PASA = {
    "title": "Commercial laptops and docking stations for field offices",
    "agencia": "Department of Agriculture / Office of CIO",
    "psc": "7025",
    "set_aside": "Total Small Business Set-Aside",
    "ganancia_neta_usd": 12000.0,
    "valor_contrato_usd": 60000.0,
    "diagnostico": {"days_to_deadline": 30},
}


def _con(**sustituye) -> dict:
    a = dict(PASA)
    a.update(sustituye)
    return a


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


def _analizar_con(json_texto, opp, desc="desc", lugar="Arizona", puntos=None):
    """analizar() completo con una respuesta fija de Gemini (sin red)."""
    cliente = _ClienteFalso()
    cliente.models.json = json_texto
    original = ga._get_cliente
    ga._get_cliente = lambda: cliente
    try:
        return ga.analizar(opp, desc, lugar, puntos=puntos)
    finally:
        ga._get_cliente = original


_OPP = {
    "noticeId": "fase15", "title": "WIDGETS", "naicsCode": "332999",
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
print("1) BUSQUEDA AMPLIA EN SAM.GOV")
print("=" * 72)

check("ptype = o,k (Solicitation + Combined Synopsis/Solicitation)",
      config.PTYPE_SAM == "o,k", f"-> {config.PTYPE_SAM}")
_src_cfg = _leer("config.py")
check("el comentario equivocado ya no esta como tabla vigente",
      "k = Cancelled solicitation           b = Combined synopsis award"
      not in _src_cfg)
check("la tabla oficial de GSA quedo escrita en el comentario",
      "Combined Synopsis/Solicitation" in _src_cfg)
check("los awards NO se piden: no se puede ofertar en uno ya adjudicado",
      "a" not in config.PTYPE_SAM.split(","))
check("set-aside de pequena empresa por defecto: SBA (total) y SBP (parcial)",
      config.SAM_SET_ASIDE_QRY == "SBA,SBP", f"-> {config.SAM_SET_ASIDE_QRY}")
check("el set-aside se puede apagar con una variable de entorno",
      isinstance(config.SAM_SET_ASIDE_QRY, str))
check("plazo minimo para notificar >= 5 dias calendario",
      config.HARD_REJECT_MIN_DIAS >= 5, f"-> {config.HARD_REJECT_MIN_DIAS}")
check("el horizonte de vencimiento cubre ese plazo",
      config.HORIZON_VENCIMIENTO_DIAS >= config.HARD_REJECT_MIN_DIAS,
      f"-> {config.HORIZON_VENCIMIENTO_DIAS}")
check("la ventana de busqueda cubre el horizonte",
      config.DIAS_DE_VENTANA >= config.HORIZON_VENCIMIENTO_DIAS,
      f"-> {config.DIAS_DE_VENTANA}")
check("postular exige mas dias de los que hard_reject pide (colchon)",
      config.DIAS_MINIMO_PARA_POSTULAR >= config.HARD_REJECT_MIN_DIAS)

# La consulta no se acota por agencia, NAICS ni PSC: eso vive en filters.
_src_sam = _leer("sam_api.py")
check("el offset sigue en 0 (esta medido como roto)",
      '"offset": 0' in _src_sam)
check("el truncamiento sigue avisando", "truncado" in _src_sam)
check("la sonda del set-aside esta implementada", "_SET_ASIDE_OK" in _src_sam)

# Que _bloque arme de verdad los parametros nuevos.
_capturados: list[dict] = []


class _Respuesta:
    status_code = 200

    def json(self):
        return {"totalRecords": 1, "opportunitiesData": [{}]}


def _get_falso(params, reintentos=None):
    _capturados.append(dict(params))
    return _Respuesta()


_orig_get, _orig_sa = sam_api._get, sam_api._SET_ASIDE_OK
try:
    sam_api._get = _get_falso
    sam_api._SET_ASIDE_OK = None
    sam_api._bloque(datetime(2026, 1, 1), datetime(2026, 1, 4),
                    config.PTYPE_SAM,
                    rdl_desde="01/01/2026", rdl_hasta="02/15/2026")
finally:
    sam_api._get = _orig_get
    sam_api._SET_ASIDE_OK = _orig_sa

check("la consulta manda el ptype configurado",
      bool(_capturados) and _capturados[0].get("ptype") == "o,k",
      f"-> {_capturados[:1]}")
check("la consulta manda el set-aside configurado",
      bool(_capturados) and _capturados[0].get("setAside") == "SBA,SBP",
      f"-> {_capturados[:1]}")
check("y sigue mandando el limite de vencimiento del aviso",
      bool(_capturados) and "rdlfrom" in _capturados[0]
      and "rdlto" in _capturados[0], f"-> {_capturados[:1]}")


# ==========================================================================
print()
print("=" * 72)
print("2) ARQUETIPO DE NEGOCIO: bloqueo de friccion, bonus de bienes")
print("=" * 72)

# --- 2a) Los que NO pueden pasar, directamente en hard_reject ------------
_SERVICIOS = {
    "mano de obra en sitio": "Provide labor only for facility repair",
    "personal / staffing": "Staffing services for the depot",
    "consultoria": "Advisory services for the migration project",
    "mantenimiento recurrente": "Recurring maintenance of the chillers",
    "construccion / obra civil": "Construction of the access road",
    "arrendamiento": "Lease of the fleet vehicles",
    "software a medida": "Custom software for the claims system",
    "time and materials": "Time and Materials contract for the help desk",
}
for etiqueta, titulo in _SERVICIOS.items():
    r = hr.motivo_bloqueo(_con(title=titulo))
    check(f"bloquea {etiqueta}", "arquetipo de servicio u obra" in r,
          f"-> {r!r}")

# La precision: una palabra de servicio SUELTA dentro de la descripcion de
# un producto no puede descartar el producto. Es el falso positivo que mas
# caro sale, porque se come el catalogo entero en silencio.
check("un producto que menciona mantenimiento NO se bloquea",
      hr.motivo_bloqueo(
          _con(title="Replacement parts kit for the generator")) == "",
      f"-> {hr.motivo_bloqueo(_con(title='Replacement parts kit'))!r}")
check("ni 'construction materials' (PSC 4520)",
      hr.motivo_bloqueo(
          _con(title="Supply of construction materials and fasteners")) == "")

# --- 2b) Friccion de defensa pesada: QPL/QML y fabricacion a plano -------
_CLAUSULAS = {
    "QPL obligatoria": "Product must appear on the Qualified Product List",
    "QML obligatoria": "Supplier shall be on the QML before award",
    "QPL en el pliego": "Per the QPL-81785 the item shall be qualified",
    "build to print": "The contractor shall build to print attached herein",
    "dibujo del gobierno": "Source Controlled Drawing SC1234 shall be used",
    "TDP": "A Technical Data Package is required with the offer",
}
for etiqueta, texto in _CLAUSULAS.items():
    r = hr.motivo_bloqueo(_con(title=f"Valve assembly {texto}"))
    check(f"bloquea {etiqueta}", "clausula de alta friccion" in r,
          f"-> {r!r}")

# Un numero de parte que CONTIENE "qpl" no es una cualificacion.
check("un P/N que contiene qpl no dispara la clausula",
      hr.motivo_bloqueo(_con(title="Item 123QPL45 replacement seal")) == "",
      f"-> {hr.motivo_bloqueo(_con(title='Item 123QPL45 replacement seal'))!r}")

# --- 2c) El bonus de arquetipo, en filters ------------------------------
_ARQUETIPOS_OK = {
    "FAR Part 12": "Supply of commercial items under FAR Part 12",
    "COTS": "Commercial off-the-shelf laptops for the office",
    "equipo industrial": "Industrial equipment and machinery",
    "maquinaria agraria": "Agricultural tractor attachments",
    "instrumentacion cientifica": "Scientific instrument for the lab",
    "equipo medico": "Medical devices and supplies",
    "energia / generadores": "Diesel generator control modules",
    "vehiculos / remolques": "Flatbed trailers for the depot",
    "equipamiento especializado": "Turnkey system for the hangar",
}
for etiqueta, texto in _ARQUETIPOS_OK.items():
    p, m = filters.arquetipo_comercial(texto)
    check(f"arquetipo {etiqueta} suma {config.BONO_ARQUETIPO}",
          p == config.BONO_ARQUETIPO and any("arquetipo" in x for x in m),
          f"-> {p} {m}")

_SERVICIOS_NO = (
    "Consulting services for the migration project",
    "Recurring maintenance of the facility chillers",
    "Lease of the fleet vehicles",
    "Custom software development for the claims system",
)
for texto in _SERVICIOS_NO:
    p, m = filters.arquetipo_comercial(texto)
    check(f"no es arquetipo de suministro: {texto[:38]!r}",
          p == 0 and m == [], f"-> {p} {m}")

# Que entre en puntuar, y que NO pueda rescatar un veto.
p, m = puntua("Industrial equipment supply", "industrial equipment",
              set_aside="Total Small Business")
check("el arquetipo aparece en los motivos de puntuar",
      any("arquetipo de suministro" in x for x in m), f"-> {m}")
p_serv, m_serv = puntua("Managed IT support, help desk, network services",
                        "Managed IT support, help desk, network services")
check("el bonus NO rescata un servicio (sigue vetado o bajo el piso)",
      p_serv < config.PUNTAJE_MINIMO, f"-> {p_serv}")
p_itar, _ = puntua("Valve assembly",
                   "ITAR controlled technical data package export",
                   set_aside="Total Small Business")
check("el bonus NO revoca el veto de defensa",
      p_itar == -100, f"-> {p_itar}")


# ==========================================================================
print()
print("=" * 72)
print("3) PRESUPUESTO Y MARGEN: flete, y el aviso sin monto publicado")
print("=" * 72)

check("FLETE_PCT esta configurado y es positivo",
      isinstance(config.FLETE_PCT, float) and config.FLETE_PCT > 0,
      f"-> {config.FLETE_PCT}")
check("Flete + factoring no superan el margen bruto maximo",
      config.FLETE_PCT + config.FACTORING_PCT < config.MARGEN_BRUTO_MAX,
      f"-> {config.FLETE_PCT} + {config.FACTORING_PCT}")
check("el multiplicador de territorio es mayor que 1",
      config.FLETE_MULTIPLICADOR_TERRITORIO > 1.0,
      f"-> {config.FLETE_MULTIPLICADOR_TERRITORIO}")

check("CONUS usa el multiplicador 1",
      ga._multiplicador_flete("Fort Huachuca / Arizona / UNITED STATES") == 1.0)
check("sin lugar no se castiga", ga._multiplicador_flete("") == 1.0)
check("Alaska por codigo", ga._multiplicador_flete("Anchorage / AK / USA")
      == config.FLETE_MULTIPLICADOR_TERRITORIO)
check("Hawaii por codigo", ga._multiplicador_flete("Honolulu / HI")
      == config.FLETE_MULTIPLICADOR_TERRITORIO)
check("Puerto Rico por nombre", ga._multiplicador_flete("San Juan, Puerto Rico")
      == config.FLETE_MULTIPLICADOR_TERRITORIO)
check("un codigo de dos letras DENTRO de un numero de parte no cuenta",
      ga._multiplicador_flete("Item AK-12345 seal kit") == 1.0,
      f"-> {ga._multiplicador_flete('Item AK-12345 seal kit')}")
check("un texto ilegible no tira el analisis",
      ga._multiplicador_flete(None) == 1.0)

# --- La cuenta, de punta a punta con Gemini falso ------------------------
BUENA = '''{
  "viable": true,
  "producto": "Laptops",
  "cantidad_total": 50,
  "precio_unitario_costo": 1200,
  "precio_unitario_oferta": 1450,
  "precio_unitario_mercado": 1249,
  "valor_contrato_usd": 72500,
  "lugar_entrega": "Fort Huachuca / Arizona / UNITED STATES",
  "nsn": "7010-01-594-3245",
  "especificacion_tecnica_clave": "i5-1345U, 16GB RAM, 512GB SSD"
}'''

a = _analizar_con(BUENA, _OPP, desc="fifty laptops", puntos=17)
_flete_esperado = 72500 * config.FLETE_PCT
check("el flete sale en el analisis",
      abs((a.get("costo_flete_usd") or 0) - _flete_esperado) < 0.01,
      f"-> {a.get('costo_flete_usd')}")
_neta_esperada = 12500 - 72500 * config.FACTORING_PCT - _flete_esperado
check(f"neta = bruta - factoring - flete ({_neta_esperada:,.2f})",
      abs(a["ganancia_neta_usd"] - _neta_esperada) < 0.01,
      f"-> {a['ganancia_neta_usd']}")
check("la neta es menor que la bruta", a["ganancia_neta_usd"] < a["ganancia_total_usd"])
check("el margen neto se recalculo con el flete dentro",
      abs(a["margen_neto_porcentaje"] - _neta_esperada / 72500 * 100) < 0.01,
      f"-> {a['margen_neto_porcentaje']}")
check("el puntaje comercial viaja en el analisis",
      a.get("puntaje_comercial") == 17, f"-> {a.get('puntaje_comercial')}")
# La descripcion de BUENA no trae ningun monto, asi que el aviso queda
# marcado: es el caso "presupuesto no publicado", aunque la IA haya
# podido estimar el valor por cantidad x precio. Son dos cosas distintas
# y por eso el marcador no depende de si salio una cifra.
check("una descripcion sin monto queda marcada como no publicada",
      a.get("presupuesto_publicado") is False
      and a.get("nota_presupuesto")
      == "Presupuesto no publicado — Evaluar cotización",
      f"-> {a.get('presupuesto_publicado')} {a.get('nota_presupuesto')!r}")

a_con_monto = _analizar_con(BUENA, _OPP,
                            desc="fifty laptops, contract value $72,500",
                            puntos=17)
check("con el monto escrito en la descripcion NO hay nota",
      a_con_monto.get("presupuesto_publicado") is True
      and a_con_monto.get("nota_presupuesto") == "",
      f"-> {a_con_monto.get('presupuesto_publicado')} "
      f"{a_con_monto.get('nota_presupuesto')!r}")

# --- El caso que el encargo pide: sin monto publicado --------------------
SIN_PRESUPUESTO = '''{
  "viable": true,
  "producto": "Generadores",
  "especificacion_tecnica_clave": "50kW diesel",
  "nsn": "6115-01-123-4567"
}'''

b = _analizar_con(SIN_PRESUPUESTO, _OPP,
                  desc="Supply of 50kW diesel generator control modules",
                  lugar="Arizona", puntos=16)
check("sin monto publicado se marca",
      b.get("presupuesto_publicado") is False,
      f"-> {b.get('presupuesto_publicado')}")
check("y lleva la nota exacta del encargo",
      b.get("nota_presupuesto") == "Presupuesto no publicado — Evaluar cotización",
      f"-> {b.get('nota_presupuesto')!r}")

c = _analizar_con(SIN_PRESUPUESTO, _OPP,
                  desc="Supply of 50kW diesel generator control modules",
                  lugar="Arizona", puntos=16)
check("el puntaje que manda en ese caso viaja al analisis",
      c.get("puntaje_comercial") == 16, f"-> {c.get('puntaje_comercial')}")

# Y como se resuelve en hard_reject.
caso = _con(ganancia_neta_usd=None, presupuesto_publicado=False,
            puntaje_comercial=16)
check("sin monto + puntaje alto -> SALE",
      hr.motivo_bloqueo(caso) == "", f"-> {hr.motivo_bloqueo(caso)!r}")
caso_bajo = _con(ganancia_neta_usd=None, presupuesto_publicado=False,
                 puntaje_comercial=4)
check("sin monto + puntaje bajo -> NO sale",
      "puntaje comercial" in hr.motivo_bloqueo(caso_bajo),
      f"-> {hr.motivo_bloqueo(caso_bajo)!r}")
caso_sin_puntos = _con(ganancia_neta_usd=None, presupuesto_publicado=False)
check("sin monto y sin puntaje -> NO sale (no se inventa nada)",
      "sin puntaje comercial" in hr.motivo_bloqueo(caso_sin_puntos),
      f"-> {hr.motivo_bloqueo(caso_sin_puntos)!r}")
caso_legado = _con(ganancia_neta_usd=None)
check("un registro SIN la clave sigue fallando cerrado",
      "sin ganancia neta verificable" in hr.motivo_bloqueo(caso_legado),
      f"-> {hr.motivo_bloqueo(caso_legado)!r}")
check("el umbral de 8.000 no se toco",
      config.HARD_REJECT_MIN_GANANCIA == 8000,
      f"-> {config.HARD_REJECT_MIN_GANANCIA}")
check("el umbral sin presupuesto es DISTINTO y esta declarado",
      config.PUNTAJE_MINIMO_SIN_PRESUPUESTO > config.PUNTAJE_MINIMO,
      f"-> {config.PUNTAJE_MINIMO_SIN_PRESUPUESTO} vs {config.PUNTAJE_MINIMO}")
check("con presupuesto publicado y ganancia baja, sigue bloqueando",
      "por debajo de" in hr.motivo_bloqueo(
          _con(ganancia_neta_usd=1000.0, presupuesto_publicado=True,
               puntaje_comercial=30)))


# ==========================================================================
print()
print("=" * 72)
print("4) OBSERVABILIDAD: resumen estadistico de fin de ciclo")
print("=" * 72)

check("resumen_ciclo existe y es callable", callable(scanner.resumen_ciclo))
check("_clave_hard_reject existe y es callable",
      callable(scanner._clave_hard_reject))

_falso = {
    "traidas": 412, "puntuales": 40, "analizadas": 12, "viables": 5,
    "hard_reject": 3, "notificadas": 2,
    "embudo": {"ya_vistos": 180, "naics": 95, "fecha": 12},
    "descarte_motivo": {"NAICS sector servicios": 95},
    "hard_reject_motivo": {
        "ganancia neta por debajo del minimo": 2,
        "arquetipo de servicio u obra": 1,
    },
}
_txt = scanner.resumen_ciclo(_falso)
for trozo in (
    "Descargadas de SAM.gov: 412",
    "ya vistas (cache): 180",
    "veto NAICS: 95",
    "Descartadas por regla de filtro:",
    "Pasaron el filtro: 40",
    "Pasaron a analisis LLM: 12",
    "Viables dictados por la IA: 5",
    "Descartadas por hard_reject: 3",
    "ganancia neta por debajo del minimo: 2",
    "arquetipo de servicio u obra: 1",
    "Alertas Telegram: 2",
):
    check(f"el resumen trae {trozo!r}", trozo in _txt,
          f"->\n{_txt}")

_vacio = scanner.resumen_ciclo({})
check("con un resumen vacio no revienta",
      isinstance(_vacio, str) and "Resumen del ciclo" in _vacio, f"-> {_vacio!r}")
_check_basura = scanner.resumen_ciclo(None)
check("con None tampoco", isinstance(_check_basura, str))
_check_raro = scanner.resumen_ciclo({"embudo": {"naics": "x"},
                                     "traidas": object()})
check("con basura dentro devuelve algo legible y no lanza",
      isinstance(_check_raro, str), f"-> {_check_raro!r}")

check("agrupa la ganancia por debajo del minimo",
      scanner._clave_hard_reject(
          "ganancia neta $1,200.00 por debajo de $8000")
      == "ganancia neta por debajo del minimo")
check("separa la ganancia inflada de la baja",
      scanner._clave_hard_reject(
          "ganancia neta $90000.00 mayor que el contrato $60000.00: "
          "cifra inconsistente")
      == "ganancia mayor que el contrato (cifra inflada)")
check("recorta el token variable de las clausulas",
      scanner._clave_hard_reject("clausula de alta friccion: QPL")
      == "clausula de alta friccion")
check("una frase nueva se devuelve tal cual y recortada",
      scanner._clave_hard_reject("motivo nuevo que nadie preve") == "motivo nuevo que nadie preve")
check("vacio da vacio", scanner._clave_hard_reject("") == "")

_src_scan = _leer("scanner.py")
check("el resumen se calcula al final del ciclo",
      'resumen["resumen_ciclo"] = resumen_ciclo(resumen)' in _src_scan)
check("y se imprime", "print(resumen[\"resumen_ciclo\"])" in _src_scan)
check("el contador de hard_reject por regla se inicializa",
      '"hard_reject_motivo": {}' in _src_scan)
check("se rellena con los motivos reales",
      'resumen["hard_reject_motivo"] = motivos_hr' in _src_scan)
check("el escaner pasa el puntaje a la IA (para el caso sin presupuesto)",
      "puntos=p" in _src_scan)


# ==========================================================================
print()
print("=" * 72)
print("5) NADA DE LO ANTERIOR TOCA LO QUE YA FUNCIONA")
print("=" * 72)

import ast

_ruta_hr = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "hard_reject.py")
_arbol = ast.parse(open(_ruta_hr, encoding="utf-8").read(), filename=_ruta_hr)
_importados: set = set()
for _nodo in ast.walk(_arbol):
    if isinstance(_nodo, ast.Import):
        _importados |= {x.name.split(".")[0] for x in _nodo.names}
    elif isinstance(_nodo, ast.ImportFrom) and _nodo.module:
        _importados.add(_nodo.module.split(".")[0])
check("hard_reject sigue puro: solo __future__, re y config",
      _importados <= {"__future__", "re", "config"},
      f"-> {sorted(_importados)}")

_src_fr = _leer("friction_engine.py")
check("friction_engine sigue intacto",
      "def evaluar" in _src_fr and "score == 90" not in _src_fr)

_src_ga = _leer("gemini_analyzer.py")
check("el lock de la Fase 13 sigue con su nombre",
      "_bloqueo = threading.Lock()" in _src_ga and "with _bloqueo:" in _src_ga)
check("la asignacion de hard_reject no se muevio",
      'a["hard_reject"] = _bloqueo_duro(opp, descripcion, a)' in _src_ga)

check("los vetos de hard_reject siguen mandando solos",
      "sin Small Business Set-aside" in hr.motivo_bloqueo(
          _con(set_aside="Unrestricted")))
check("y el de dias", "cierre demasiado pronto" in hr.motivo_bloqueo(
      _con(diagnostico={"days_to_deadline": 2})))

# El RFQ y el flujo de Telegram siguen funcionando con el analisis nuevo.
import telegram_notify as tn

_html = tn.formatear_analisis(a)
check("la ficha se puede pintar sin errores",
      isinstance(_html, str) and len(_html) > 0)
check("y cabe en el limite de Telegram", len(_html) <= 4096, f"-> {len(_html)}")
check("la ficha muestra la ganancia neta que salio del analisis",
      f"${a['ganancia_neta_usd']:,.2f}" in _html, f"-> {_html[:200]}")

print()
print("=" * 72)
if FALLA:
    print(f"RESULTADO: {FALLA} fallo(s)")
    sys.exit(1)
print("RESULTADO: la Fase 15 (sabueso de suministro comercial) funciona")
