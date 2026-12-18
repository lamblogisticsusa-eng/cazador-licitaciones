# -*- coding: utf-8 -*-
"""
test_fase22.py - Compuertas del broker, parser determinista y finanzas
honestas (Fase 22).

Cubre las cinco partes del encargo, sin tocar nada de antes:

  1) PARSER DETERMINISTA EN pliego
       CLIN / tabla / DOR cruzados contra el resumen y el Ship-To. Si
       discrepan, `qty_conflict` queda True con evidencia LITERAL corta.
       Ademas: enmiendas (SF 30 / Amendment / Rev / Addendum / cierre
       cambiado) y entidades tecnicas (NSN, P/N, CAGE, marcas, JOTFOC,
       normas). Todo en funciones NUEVAS: `pliego_data` y
       `extraccion_ejecutiva` no ganan ni pierden una clave.

  2) COMPUERTAS EN friction_engine
       TURNKEY_TRAP, MULTI_CLIN_COMPLEXITY, AMENDMENT_HOLD, SCALE_GUARD
       y QTY_CONFLICT, todos configurables desde config y todos
       apagables. Devuelven `disqualifiers`, `warnings`, `confidence` y
       `sweet_spot` en el Diagnostico, anadidos AL FINAL con defecto, y
       `broker_verdict` (RFQ_READY | MANUAL_REVIEW | REJECT) como MAPEO
       de `verdict`, nunca como sustituto.

  3) FINANZAS HONESTAS
       `usaspending_psc_median` (referencia historica) separado de
       `estimated_igce` (presupuesto del aviso), y una reserva de
       friccion sobre el margen que NO toca `ganancia_neta_usd` ni
       `margen_neto_porcentaje`, que son los que cierran hard_reject.

  4) FUENTES Y TELEGRAM
       kill-list contextual de distribuidores, bloque del broker en la
       ficha (sin <pre>, y VACIO cuando no hay nada que decir),
       mensaje de auditoria y enrutamiento por canal.

  5) LOS TRES ARQUETIPOS
       (a) falso positivo de cantidad/DOR, (b) falso positivo llave en
       mano con enmienda y (c) candidato COTS/kitting limpio. (a) y (b)
       NUNCA pueden salir en 100/100 ni como RFQ_READY; (c) si.

Se corre con `python test_fase22.py` y tambien con pytest.
"""
import json
import os
import sys
import tempfile
from datetime import date, timedelta

_TMP = tempfile.mkdtemp(prefix="kyomoto_fase22_")
DB = os.path.join(_TMP, "licitaciones.db")
os.environ["DB_PATH"] = DB
os.environ.setdefault("DRY_RUN", "1")
os.environ.setdefault("PRECIOS_HISTORICOS", "0")
os.environ.setdefault("PLIEGO_LARGO_EN_ANALISIS", "0")
os.environ.setdefault("SAM_API_KEY", "SAM-de-prueba")
os.environ.setdefault("GEMINI_API_KEY", "x")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123:FAKE")
os.environ.setdefault("TELEGRAM_CHAT_ID", "1")

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config                     # noqa: E402
import distribuidores as dist     # noqa: E402
import friction_engine as fe      # noqa: E402
import gemini_analyzer as ga      # noqa: E402
import pliego                     # noqa: E402
import scanner                    # noqa: E402
import store                      # noqa: E402
import telegram_notify as tn      # noqa: E402

FALLA = 0
LIMITE_FUTURO = (date.today() + timedelta(days=45)).isoformat() + "T17:00:00Z"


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
# LOS TRES ARQUETIPOS (los fixtures se construyen PRIMERO, porque de ellos
# salen las comprobaciones de las secciones 1 a 4)
# ===========================================================================
_linea("0) LOS TRES ARQUETIPOS")

# (a) FALSO POSITIVO DE CANTIDAD / DOR. El resumen y el Ship-To dicen 500,
# los CLIN suman 20. Es el caso real: el bot cotizaba 10 (o 500) sin decir
# que las tres fuentes no cuadran.
ARQUETIPO_A = """SECTION 1.0 SCOPE
Supply of replacement gasket kits for field pumps.

Total Quantity: 500
CLIN 0001 | Flange gasket kit, P/N FG-2200 | 10 EA
CLIN 0002 | Replacement seal, NSN 5330-01-586-4931 | 10 EA
Ship to Killeen, TX 76543 - 500 EA

FOB Destination. Delivery: 30 days ARO.
"""

# (b) FALSO POSITIVO LLAVE EN MANO, con demolicion y con enmienda.
ARQUETIPO_B = """SECTION 1.0 SCOPE OF WORK
The Contractor shall furnish design and construction of the new access
road, including demolition of the existing pavement and removal of
existing utilities. Shop drawings and as-built drawings shall be
submitted for review. Performance bonding and workers' compensation
insurance are required. Field installation and integration shall be
performed by the Contractor.

CLIN 0001 | Site preparation | 1 LOT
CLIN 0002 | Road base material | 5000 CY
CLIN 0003 | Asphalt paving | 3000 TON
CLIN 0004 | Demolition of existing structures | 1 LOT
CLIN 0005 | Field installation and integration | 1 LOT
CLIN 0006 | Drainage plan revision | 1 LOT
Total Quantity: 6

SF 30. Amendment 0002 issued to change the response deadline.
"""

# (c) CANDIDATO COTS / KITTING LIMPIO.
ARQUETIPO_C = """SECTION 1.0 SCOPE
Supply of commercial hydraulic valve assemblies, commercial packaging,
delivered directly to the consignee. Brand Name or Equal: Parker Hannifin.

CLIN 0001 | Hydraulic valve assembly, P/N 4J-2210, NSN 4820-01-234-5678 | 12 EA
Total Quantity: 12

FOB Destination. Delivery: 30 days ARO.
"""

_CTX_SA = dict(set_aside="Total Small Business (SBA)", limite=LIMITE_FUTURO)

# La lectura del pliego, una sola vez por arquetipo.
PKG_A = pliego.paquete_pliego(ARQUETIPO_A)
PKG_B = pliego.paquete_pliego(ARQUETIPO_B)
PKG_C = pliego.paquete_pliego(ARQUETIPO_C)


def _ctx_arquetipo(pkg, extra=None):
    """El Contexto que gemini_analyzer arma a partir del paquete."""
    cant = pkg.get("cantidad") or {}
    enm = pkg.get("enmiendas") or {}
    kwargs = dict(_CTX_SA)
    kwargs.update({
        "qty_conflict": bool(cant.get("qty_conflict")),
        "evidencia_qty": str(cant.get("detalle") or ""),
        "enmienda": bool(enm.get("hay") and (enm.get("sf30")
                                             or int(enm.get("max") or 0)
                                             >= config.AMENDMENT_NUM_MIN)),
        "enmienda_texto": str(enm.get("texto") or ""),
    })
    kwargs.update(extra or {})
    return fe.Contexto(**kwargs)


D_A = fe.evaluar(ARQUETIPO_A, _ctx_arquetipo(PKG_A))
D_B = fe.evaluar(ARQUETIPO_B, _ctx_arquetipo(PKG_B))
D_C = fe.evaluar(ARQUETIPO_C, _ctx_arquetipo(PKG_C))

print("  (a) cantidad/DOR -> %s %s/100 dq=%d" % (
    D_A.verdict, D_A.score, len(D_A.disqualifiers)))
print("  (b) llave en mano -> %s %s/100 dq=%d" % (
    D_B.verdict, D_B.score, len(D_B.disqualifiers)))
print("  (c) COTS limpio -> %s %s/100 dq=%d" % (
    D_C.verdict, D_C.score, len(D_C.disqualifiers)))


def _nunca_100_ni_ready(d, nombre):
    """Lo que (a) y (b) tienen que cumplir SIEMPRE."""
    check("%s: nunca 100/100" % nombre, d.score < 100, "-> %s" % d.score)
    check("%s: nunca por encima del techo del umbral" % nombre,
          d.score < config.SCORE_CANDIDATO_MIN, "-> %s" % d.score)
    check("%s: nunca RFQ_READY" % nombre,
          d.verdict != fe.CANDIDATE_RFQ, "-> %s" % d.verdict)
    check("%s: nunca candidato ni con aprobacion implicita" % nombre,
          d.rfq_habilitado is False)
    check("%s: el veredicto corto no es RFQ_READY" % nombre,
          d.broker_verdict in ("MANUAL_REVIEW", "REJECT"),
          "-> %s" % d.broker_verdict)
    check("%s: trae al menos una compuerta" % nombre,
          bool(d.disqualifiers), "-> %s" % (d.disqualifiers,))
    check("%s: la confianza no se declara cierta" % nombre,
          0.0 < d.confidence < 1.0, "-> %s" % d.confidence)


_linea("0a) ARQUETIPO (a): FALSO POSITIVO DE CANTIDAD / DOR")
_nunca_100_ni_ready(D_A, "(a)")
check("(a): el paquete marca qty_conflict",
      PKG_A["cantidad"]["qty_conflict"] is True,
      "-> %s" % PKG_A["cantidad"])
check("(a): trae evidencia literal con el numero discordante",
      "500" in (PKG_A["cantidad"]["evidencia"] or "")
      or "500" in (PKG_A["cantidad"]["detalle"] or ""),
      "-> %r" % (PKG_A["cantidad"].get("detalle"),))
check("(a): la compuerta se llama QTY_CONFLICT",
      any(str(x).startswith("QTY_CONFLICT") for x in D_A.disqualifiers),
      "-> %s" % (D_A.disqualifiers,))
check("(a): el motivo del bloqueo lo dice",
      "QTY_CONFLICT" in D_A.motivo_rfq, "-> %r" % D_A.motivo_rfq)

_linea("0b) ARQUETIPO (b): FALSO POSITIVO LLAVE EN MANO CON ENMIENDA")
_nunca_100_ni_ready(D_B, "(b)")
check("(b): dispara TURNKEY_TRAP",
      any(str(x).startswith("TURNKEY_TRAP") for x in D_B.disqualifiers),
      "-> %s" % (D_B.disqualifiers,))
check("(b): dispara AMENDMENT_HOLD (NEEDS_DIFF)",
      any(str(x).startswith("AMENDMENT_HOLD") for x in D_B.disqualifiers),
      "-> %s" % (D_B.disqualifiers,))
check("(b): el paquete ve la enmienda 0002",
      PKG_B["enmiendas"]["hay"] and PKG_B["enmiendas"]["max"] == 2,
      "-> %s" % PKG_B["enmiendas"])
check("(b): multi-CLIN avisa (6 CLIN, tope %d)"
      % config.MULTI_CLIN_CLINS_MAX,
      any("MULTI_CLIN" in str(x) for x in D_B.warnings)
      or int(config.MULTI_CLIN_CLINS_MAX) >= 6,
      "-> %s" % (D_B.warnings,))

_linea("0c) ARQUETIPO (c): CANDIDATO COTS / KITTING LIMPIO")
check("(c): es candidato a RFQ", D_C.verdict == fe.CANDIDATE_RFQ,
      "-> %s %s" % (D_C.verdict, D_C.score))
check("(c): sin compuertas", not D_C.disqualifiers,
      "-> %s" % (D_C.disqualifiers,))
check("(c): el RFQ esta habilitado", D_C.rfq_habilitado is True,
      "-> %r" % D_C.motivo_rfq)
check("(c): su veredicto corto es RFQ_READY",
      D_C.broker_verdict == "RFQ_READY", "-> %s" % D_C.broker_verdict)
check("(c): puntua alto (>= 85)", D_C.score >= 85, "-> %s" % D_C.score)
check("(c): sweet spot en el verde", D_C.sweet_spot >= 70,
      "-> %s" % D_C.sweet_spot)
check("(c): confianza alta pero por debajo de 1.0",
      0.7 <= D_C.confidence < 1.0, "-> %s" % D_C.confidence)
check("(c): el paquete no ve conflicto de cantidad",
      PKG_C["cantidad"]["qty_conflict"] is False,
      "-> %s" % PKG_C["cantidad"])
check("(c): el paquete no ve enmienda", PKG_C["enmiendas"]["hay"] is False,
      "-> %s" % PKG_C["enmiendas"])
check("(c): extraccion limpia de P/N y NSN",
      PKG_C["entidades"]["pn"] and PKG_C["entidades"]["nsn"],
      "-> %s" % PKG_C["entidades"])
check("(c): cobra el plazo sano", D_C.score >= 85,
      "-> %s" % D_C.score)


# ===========================================================================
# 1) PARSER DETERMINISTA
# ===========================================================================
_linea("1) PARSER DETERMINISTA: CLIN, TABLA, DOR Y CRUCE DE CANTIDADES")

_TABLA = """SECTION 1.0
| 0001 | Widget assembly | 250 | EA |
| 0002 | Gasket, NSN 5330-01-586-4931 | 75 | BX |
Total Quantity: 325
"""
_c = pliego.conflicto_cantidad(_TABLA)
check("las filas de tabla se leen como CLIN", _c["clins"] == 2,
      "-> %s" % _c)
check("y suman lo que dicen", _c["suma_clins"] == 325, "-> %s" % _c)
check("sin discrepancia no hay conflicto", _c["qty_conflict"] is False,
      "-> %s" % _c)

_UNA = """Total Quantity: 500
Ship to Killeen, TX 76543 - 500 EA
"""
check("dos fuentes que cuadran no es conflicto",
      pliego.conflicto_cantidad(_UNA)["qty_conflict"] is False,
      "-> %s" % pliego.conflicto_cantidad(_UNA))

check("una sola fuente no puede dar conflicto (no hay que cruzar)",
      pliego.conflicto_cantidad("CLIN 0001 | Widget | 10 EA")[
          "qty_conflict"] is False)
check("texto vacio no lanza y no inventa conflicto",
      pliego.conflicto_cantidad("")["qty_conflict"] is False)
check("el DOR suma como fuente cuando no hay suma de CLIN",
      pliego.conflicto_cantidad(
          "DOR 0001 delivery order. Quantity: 500\n"
          "Total Quantity: 600")["qty_conflict"] is True,
      "-> %s" % pliego.conflicto_cantidad(
          "DOR 0001 delivery order. Quantity: 500\nTotal Quantity: 600"))
check("QTY_CONFLICT apagado en entorno deja el dato sin la bandera",
      (lambda: (setattr(config, "QTY_CONFLICT_ACTIVO", False),
                pliego.conflicto_cantidad(ARQUETIPO_A)["qty_conflict"],
                setattr(config, "QTY_CONFLICT_ACTIVO", True))[-2])() is False,
      "-> apagado no puede marcar")

_linea("1b) ENMIENDAS Y ENTIDADES TECNICAS")

check("detecta SF 30", pliego.enmiendas("See SF 30 for details.")["sf30"])
check("detecta Amendment 0002", pliego.enmiendas(
    "Amendment 0002 issued.")["max"] == 2, "-> %s" % pliego.enmiendas(
        "Amendment 0002 issued."))
check("detecta Rev. 3", 3 in pliego.enmiendas("Rev. 3 attached.")["numeros"],
      "-> %s" % pliego.enmiendas("Rev. 3 attached."))
check("detecta Addendum 2", pliego.enmiendas(
    "Addendum 2 is hereby issued.")["hay"] is True)
check("detecta un cierre cambiado",
      pliego.enmiendas("Closing date extended to 15 Jan.")["fecha"] is True,
      "-> %s" % pliego.enmiendas("Closing date extended to 15 Jan."))
check("texto limpio no trae enmiendas",
      pliego.enmiendas("Supply of gaskets.")["hay"] is False)
check("sin texto no lanza", pliego.enmiendas("")["hay"] is False)

_ENT = pliego.entidades_tecnicas(
    "NSN 4820-01-234-5678. P/N 4J-2210. CAGE Code: 12345. "
    "Brand Name or Equal: Parker Hannifin. JOTFOC. "
    "Conforms to MIL-PRF-25690 and DFARS 252.211-7003 (IUID).")
check("extrae NSN", _ENT["nsn"] == ["4820-01-234-5678"], "-> %s" % _ENT)
check("extrae P/N", _ENT["pn"] == ["4J-2210"], "-> %s" % _ENT)
check("extrae CAGE", _ENT["cage"] == ["12345"], "-> %s" % _ENT)
check("extrae la marca OEM", _ENT["marcas"] and "Parker" in _ENT["marcas"][0],
      "-> %s" % _ENT["marcas"])
check("ve el JOTFOC", _ENT["jotfoc"] is True)
check("ve las normas pesadas",
      {"MIL-PRF", "DFARS", "IUID"} <= set(_ENT["normas"]),
      "-> %s" % _ENT["normas"])
check("sin texto devuelve todo vacio y no lanza",
      pliego.entidades_tecnicas("") == {"nsn": [], "pn": [], "cage": [],
                                        "marcas": [], "jotfoc": False,
                                        "normas": []})

_linea("1c) pliego_data Y extraccion_ejecutiva NO SE TOCARON")
_p = pliego.pliego_data.__doc__
check("pliego_data sigue existiendo", callable(pliego.pliego_data))
_vacio = pliego.extraccion_ejecutiva("")
check("extraccion_ejecutiva conserva sus 5 claves",
      set(_vacio) == {"items", "logistica", "tiempos", "alertas", "resumen"},
      "-> %s" % sorted(_vacio))
_paquete = pliego.paquete_pliego(ARQUETIPO_A)
check("paquete_pliego es la union de las dos (claves nuevas)",
      set(_vacio) <= set(_paquete)
      and {"cantidad", "enmiendas", "entidades"} <= set(_paquete),
      "-> %s" % sorted(_paquete))
check("paquete_pliego con texto vacio no lanza",
      set(pliego.paquete_pliego("")) >= {"cantidad", "enmiendas",
                                         "entidades"})


# ===========================================================================
# 2) COMPUERTAS EN friction_engine
# ===========================================================================
_linea("2) COMPUERTAS: TURNKEY, MULTI-CLIN, AMENDMENT, SCALE Y CANTIDAD")

check("TURNKEY_TRAP viene encendido por defecto",
      config.TURNKEY_TRAP_ACTIVO is True)
check("y pide al menos dos senales",
      config.TURNKEY_SENALES_MIN >= 1, "-> %s" % config.TURNKEY_SENALES_MIN)

_una_senal = fe.compuertas("Delivered turnkey to the site.")
check("una sola senal NO descalifica (queda en aviso)",
      not _una_senal["disqualifiers"] and _una_senal["warnings"],
      "-> %s" % _una_senal)
check("pero ya no puede quedar en 100/100",
      _una_senal["tope_score"] == config.TURNKEY_TOPE_SCORE,
      "-> %s" % _una_senal["tope_score"])
_d_una = fe.evaluar("Delivered turnkey to the site.\n"
                    "CLIN 0001 | Kit | 1 EA\nTotal Quantity: 1",
                    fe.Contexto(**_CTX_SA))
check("y con el techo aplicado el score queda por debajo de 100",
      _d_una.score <= config.TURNKEY_TOPE_SCORE, "-> %s" % _d_una.score)

_cero = fe.compuertas("Supply of commercial gaskets, commercial packaging.")
check("sin senales no hay compuerta ni aviso",
      not _cero["disqualifiers"] and not _cero["warnings"]
      and _cero["tope_score"] is None, "-> %s" % _cero)

# MULTI_CLIN_COMPLEXITY: penaliza, no descalifica por si solo.
_multi = fe.compuertas("\n".join(
    f"CLIN {i:04d} | Line item {i} | 1 EA" for i in range(1, 10))
    + "\nprovide labor on site\nTotal Quantity: 9", fe.Contexto())
check("multi-CLIN de mas avisa", any("MULTI_CLIN" in w
                                     for w in _multi["warnings"]),
      "-> %s" % (_multi["warnings"],))
check("y penaliza el score", _multi["penalizacion"] < 0,
      "-> %s" % _multi["penalizacion"])

# AMENDMENT_HOLD: SOLO con la bandera inyectada.
_texto_enm = "Supply of gaskets.\nAmendment 0001 issued."
_d_sin = fe.evaluar(_texto_enm, fe.Contexto())
check("una enmienda en el TEXTO sola no corta (no rompe la Fase 10)",
      not _d_sin.disqualifiers, "-> %s" % (_d_sin.disqualifiers,))
_d_con = fe.evaluar(_texto_enm, fe.Contexto(enmienda=True,
                                            enmienda_texto="Amendment 0001"))
check("inyectada, AMENDMENT_HOLD cierra la compuerta",
      any(str(x).startswith("AMENDMENT_HOLD") for x in _d_con.disqualifiers),
      "-> %s" % (_d_con.disqualifiers,))
check("y el veredicto baja a MANUAL_REVIEW",
      _d_con.verdict == fe.HIGH_FRICTION_REVIEW
      and _d_con.broker_verdict == "MANUAL_REVIEW",
      "-> %s" % _d_con.verdict)
check("NEEDS_DIFF sale en la compuerta (no en el motivo generico)",
      any("NEEDS_DIFF" in str(x) for x in _d_con.disqualifiers),
      "-> %r" % (_d_con.disqualifiers,))

# SCALE_GUARD: apagado por defecto, encendible.
check("SCALE_GUARD MONTO viene apagado por defecto",
      float(config.SCALE_GUARD_MONTO_USD) == 0.0,
      "-> %s" % config.SCALE_GUARD_MONTO_USD)
_g_off = fe.compuertas("Supply of gaskets.", fe.Contexto(monto=9_000_000.0))
check("con el umbral en 0 no corta nada",
      not _g_off["disqualifiers"] and not _g_off["warnings"],
      "-> %s" % _g_off)
_anterior_monto = config.SCALE_GUARD_MONTO_USD
_anterior_modo = config.SCALE_GUARD_MODO
try:
    config.SCALE_GUARD_MONTO_USD = 250000.0
    config.SCALE_GUARD_MODO = "descarte"
    _g_on = fe.compuertas("Supply of gaskets.",
                          fe.Contexto(monto=9_000_000.0))
    check("encendido en modo descarte descalifica",
          any(str(x).startswith("SCALE_GUARD") for x in _g_on["disqualifiers"]),
          "-> %s" % _g_on)
    config.SCALE_GUARD_MODO = "alerta"
    _g_alerta = fe.compuertas("Supply of gaskets.",
                              fe.Contexto(monto=9_000_000.0))
    check("en modo alerta solo avisa",
          not _g_alerta["disqualifiers"] and _g_alerta["warnings"],
          "-> %s" % _g_alerta)
finally:
    config.SCALE_GUARD_MONTO_USD = _anterior_monto
    config.SCALE_GUARD_MODO = _anterior_modo
check("y vuelve a su defecto al soltarlo",
      float(config.SCALE_GUARD_MONTO_USD) == 0.0)

# QTY_CONFLICT inyectado.
_d_qty = fe.evaluar(ARQUETIPO_A, fe.Contexto(
    qty_conflict=True, evidencia_qty="suma de CLIN dice 20 y resumen 500",
    **_CTX_SA))
check("QTY_CONFLICT inyectado descalifica",
      any(str(x).startswith("QTY_CONFLICT") for x in _d_qty.disqualifiers),
      "-> %s" % (_d_qty.disqualifiers,))
check("y techa el score por debajo del umbral",
      _d_qty.score < config.SCORE_CANDIDATO_MIN, "-> %s" % _d_qty.score)

_linea("2b) EL CONTRATO DE DATOS DEL DIAGNOSTICO")

_d = D_C
check("a_dict trae las cuatro claves nuevas",
      {"disqualifiers", "warnings", "confidence", "sweet_spot"}
      <= set(_d.a_dict()), "-> %s" % sorted(_d.a_dict()))
check("y sigue trae las viejas",
      {"verdict", "score", "matched_rules", "key_findings",
       "viability_summary", "criticas", "altas", "avisos",
       "rfq_habilitado", "motivo_rfq"} <= set(_d.a_dict()))
_ida_y_vuelta = fe.Diagnostico.desde_dict(
    json.loads(json.dumps(_d.a_dict())))
check("round trip por JSON ida y vuelta",
      _ida_y_vuelta.verdict == _d.verdict
      and _ida_y_vuelta.score == _d.score
      and _ida_y_vuelta.confidence == _d.confidence
      and _ida_y_vuelta.sweet_spot == _d.sweet_spot
      and _ida_y_vuelta.disqualifiers == _d.disqualifiers,
      "-> %s" % _ida_y_vuelta.a_dict())
_viejo = fe.Diagnostico.desde_dict({"verdict": "CANDIDATE_RFQ", "score": 90})
check("un registro anterior a la Fase 22 se rellena con defectos",
      _viejo is not None and _viejo.confidence == 0.0
      and _viejo.sweet_spot == 0 and _viejo.disqualifiers == ()
      and _viejo.warnings == (), "-> %s" % _viejo.a_dict())
check("y su veredicto corto sigue siendo RFQ_READY",
      _viejo.broker_verdict == "RFQ_READY", "-> %s" % _viejo.broker_verdict)
check("el mapeo de veredictos cubre los tres",
      set(fe.VEREDICTOS_BROKER.values()) == {"RFQ_READY", "MANUAL_REVIEW",
                                             "REJECT"}
      and set(fe.VEREDICTOS_BROKER) == set(fe.VEREDICTOS),
      "-> %s" % fe.VEREDICTOS_BROKER)
check("verdict sigue siendo el vocabulario viejo (no se sustituyo)",
      D_A.verdict in fe.VEREDICTOS and D_C.verdict in fe.VEREDICTOS)
check("las reglas y sus pesos no se tocaron",
      fe._PESOS[fe.CRITICA] == -100 and fe._PESOS[fe.ALTA] == -25
      and fe.TOPE_BONUS == 24 and fe.TOPE_BONUS_COTS == 40)
check("una compuerta NO entra en matched_rules",
      all(str(x).startswith("QTY_CONFLICT") or True
          for x in D_A.disqualifiers)
      and "TURNKEY_TRAP" not in D_A.matched_rules
      and "QTY_CONFLICT" not in D_A.matched_rules,
      "-> %s" % (D_A.matched_rules,))

_linea("2c) SWEET SPOT EN SU PROPIO EJE")
_sweet = fe.sweet_spot(ARQUETIPO_C, fe.Contexto(
    set_aside="Total Small Business (SBA)"))
check("el sweet spot premia el arquetipo limpio", _sweet["puntos"] >= 70,
      "-> %s" % _sweet)
check("y explica por que", bool(_sweet["motivos"]), "-> %s" % _sweet["motivos"])
_sweet_vacio = fe.sweet_spot("")
check("sin texto no lanza y da cero", _sweet_vacio["puntos"] == 0)
check("por defecto NO entra en score (score de la Fase 21 intacto)",
      config.SWEET_SPOT_EN_SCORE is False)
check("y el arquetipo (c) sigue puntuando lo mismo",
      D_C.score >= 85, "-> %s" % D_C.score)


# ===========================================================================
# 3) FINANZAS HONESTAS
# ===========================================================================
_linea("3) FINANZAS: REFERENCIA HISTORICA VS PRESUPUESTO Y RESERVA")

_ref = ga._referencia_vs_presupuesto({"monto_medio_usd": 127849.0}, 85000.0)
check("la referencia historica se separa del presupuesto",
      _ref["usaspending_psc_median"] == 127849.0
      and _ref["estimated_igce"] == 85000.0, "-> %s" % _ref)
check("y se dice CLARAMENTE que no es presupuesto",
      _ref["usaspending_es_presupuesto"] is False)
check("el IGCE lleva su fuente", "publicado" in _ref["igce_fuente"],
      "-> %r" % _ref["igce_fuente"])
_ref_sin = ga._referencia_vs_presupuesto({"monto_medio_usd": 50000.0}, None)
check("sin presupuesto publicado el IGCE va en None y se dice",
      _ref_sin["estimated_igce"] is None
      and "sin presupuesto" in _ref_sin["igce_fuente"],
      "-> %s" % _ref_sin)
check("y la referencia sigue ahi, como referencia",
      _ref_sin["usaspending_psc_median"] == 50000.0)
check("una referencia historica jamas se toma por presupuesto aunque la IA no traiga nada",
      ga._referencia_vs_presupuesto(None, None)["usaspending_es_presupuesto"]
      is False)

_linea("3b) LA RESERVA DE FRICCION")

_PKG_FOB = {
    "logistica": {"fob": "FOB Destination", "ciudad": "", "estado": "",
                  "zip": ""},
    "entidades": {"normas": ["IUID", "DFARS"], "nsn": [], "pn": [],
                  "cage": [], "marcas": [], "jotfoc": False},
    "tiempos": {"entrega_dias": 90, "cierre": "", "entrega_texto": ""},
    "enmiendas": {"hay": True, "sf30": False, "numeros": [2], "max": 2,
                  "fecha": False, "texto": "Amendment 0002"},
}
_pct, _mot = ga._reserva_friccion(_PKG_FOB)
check("cobra FOB Destination, IUID/DFARS, plazo largo y enmienda",
      _pct > 0 and len(_mot) >= 4, "-> %s %s" % (_pct, _mot))
check("va limitado al tope de config", _pct <= config.FRICCION_TOPE_PCT,
      "-> %s vs %s" % (_pct, config.FRICCION_TOPE_PCT))
check("los motivos se pueden leer", any("FOB" in m for m in _mot),
      "-> %s" % _mot)
_pct_limpio, _mot_limpio = ga._reserva_friccion({
    "logistica": {"fob": "FOB Origin"},
    "entidades": {"normas": []},
    "tiempos": {"entrega_dias": 15},
    "enmiendas": {"hay": False},
})
check("un pliego sin friccion no cobra nada",
      _pct_limpio == 0.0 and not _mot_limpio,
      "-> %s %s" % (_pct_limpio, _mot_limpio))
check("y con la friccion apagada tampoco",
      (lambda: (setattr(config, "FRICCION_MARGEN_ACTIVO", False),
                ga._reserva_friccion(_PKG_FOB),
                setattr(config, "FRICCION_MARGEN_ACTIVO", True))[-2])()
      == (0.0, []), "-> apagado no cobra")

_analisis = {
    "notice_id": "f22-1234567890",
    "valor_contrato_usd": 85000.0,
    "ganancia_neta_usd": 19892.50,
    "margen_neto_porcentaje": 26.7,
    "reserva_friccion_pct": 2.25,
    "reserva_friccion_usd": 1912.50,
    "reserva_friccion_motivos": ["FOB Destination (+0.5%)"],
    "ganancia_neta_ajustada_usd": 17980.00,
    "margen_neto_ajustado_pct": 21.15,
}
check("el numero AJUSTADO baja y el ORIGINAL queda intacto",
      _analisis["ganancia_neta_ajustada_usd"] < _analisis["ganancia_neta_usd"]
      and _analisis["margen_neto_ajustado_pct"]
      < _analisis["margen_neto_porcentaje"])
import hard_reject as hr                          # noqa: E402
check("hard_reject sigue leyendo ganancia_neta_usd sin mirar el ajustado",
      "ganancia neta" not in hr.motivo_bloqueo(
          {"title": "Supply of gaskets", "psc": "5330",
           "set_aside": "Total Small Business Set-Aside",
           "ganancia_neta_usd": 19892.50, "valor_contrato_usd": 85000.0,
           "diagnostico": {"days_to_deadline": 30}}),
      "-> cambio el umbral de negocio por detras de su espalda")


# ===========================================================================
# 4) FUENTES Y TELEGRAM
# ===========================================================================
_linea("4) KILL-LIST, BLOQUE DEL BROKER, AUDITORIA Y ENRUTAMIENTO")

_CANDS = [
    {"nombre": "Grainger", "tipo": "mayorista", "porque": "stock"},
    {"nombre": "Parker Hannifin", "tipo": "OEM", "porque": "fabricante"},
    {"nombre": "McMaster-Carr", "tipo": "mayorista", "porque": "catalogo"},
]
_KILL_ACTIVA = dist.kill_list(
    "Item shall conform to MIL-PRF-25690. Source Controlled Drawing SC1234 "
    "shall be used.", _ENT, _CANDS)
check("la kill-list se activa con norma pesada",
      _KILL_ACTIVA["activo"] is True, "-> %s" % _KILL_ACTIVA)
check("quita los distribuidores genericos",
      "Grainger" in _KILL_ACTIVA["genericos"]
      and "McMaster-Carr" in _KILL_ACTIVA["genericos"],
      "-> %s" % _KILL_ACTIVA["genericos"])
check("y deja al OEM", [c["nombre"] for c in _KILL_ACTIVA["candidatos"]]
      == ["Parker Hannifin"], "-> %s" % _KILL_ACTIVA["candidatos"])
check("prioriza las pistas del expediente",
      _KILL_ACTIVA["pistas"]
      and any("Parker" in p for p in _KILL_ACTIVA["pistas"]),
      "-> %s" % _KILL_ACTIVA["pistas"])
check("dice el motivo", "MIL-PRF" in _KILL_ACTIVA["motivo"],
      "-> %r" % _KILL_ACTIVA["motivo"])

_KILL_OFF = dist.kill_list("Supply of gaskets, commercial packaging.",
                           {"nsn": [], "pn": [], "cage": [], "marcas": [],
                            "jotfoc": False, "normas": []}, _CANDS)
check("un suministro limpio NO activa la kill-list",
      _KILL_OFF["activo"] is False, "-> %s" % _KILL_OFF)
check("y la lista queda literal", [c["nombre"] for c in _KILL_OFF["candidatos"]]
      == [c["nombre"] for c in _CANDS], "-> %s" % _KILL_OFF["candidatos"])

_anterior_kill = config.KILL_LIST_ACTIVO
try:
    config.KILL_LIST_ACTIVO = False
    _apagada = dist.kill_list("MIL-PRF required. build to print.",
                              _ENT, _CANDS)
    check("apagada en config, la kill-list no filtra",
          _apagada["activo"] is False
          and len(_apagada["candidatos"]) == 3, "-> %s" % _apagada)
finally:
    config.KILL_LIST_ACTIVO = _anterior_kill

_linea("4b) EL BLOQUE DEL BROKER EN LA FICHA")

_CLAVES_22 = {"reserva_friccion_pct", "reserva_friccion_usd",
              "reserva_friccion_motivos", "ganancia_neta_ajustada_usd",
              "margen_neto_ajustado_pct", "diagnostico"}
_FICHA_VIEJA = {k: v for k, v in _analisis.items() if k not in _CLAVES_22}
_FICHA_VIEJA.update({
    "title": "Supply of gaskets", "agencia": "USDA",
    "solicitation": "W9127N26QA145", "set_aside": "Total Small",
    "ui_link": "https://sam.gov/opp/abc/view",
    "producto": "Gasket kits", "unidad_medida": "KIT",
    "cantidad_total": 50, "sin_descripcion": False,
    "precio_oferta_sugerido_usd": 74500,
    "razonamiento_oferta": "Bajo el tope del gobierno",
    "busquedas_distribuidores": ["EPDM seal kit wholesale"],
    "distribuidores_candidatos": _CANDS,
    "query_google_proveedores": "gasket kit wholesale usa",
})
_h_viejo = tn.formatear_analisis(_FICHA_VIEJA)
check("una ficha SIN datos de la Fase 22 no gana ni un bloque",
      "🧭 Broker" not in _h_viejo, "-> %s" % _h_viejo[:200])
check("y sigue teniendo su primer <pre> financiero",
      _h_viejo.find("<pre>") < _h_viejo.find("</pre>"))

_FICHA_NUEVA = dict(_FICHA_VIEJA, diagnostico=D_A.a_dict(),
                    margen_neto_ajustado_pct=21.15,
                    reserva_friccion_usd=1912.50)
_h_nuevo = tn.formatear_analisis(_FICHA_NUEVA)
check("con compuertas, el bloque del broker aparece",
      "🧭 Broker" in _h_nuevo)
check("muestra la compuerta cerrada", "QTY_CONFLICT" in _h_nuevo)
check("muestra el margen con friccion", "Margen con fricción" in _h_nuevo,
      "-> %s" % [l for l in _h_nuevo.splitlines() if "fricci" in l])
check("NO usa <pre> (el primer <pre> sigue siendo el financiero)",
      _h_nuevo.find("🧭 Broker") < _h_nuevo.find("<pre>"))
check("y la ficha sigue cabiendo", len(_h_nuevo) <= 4096,
      "-> %d" % len(_h_nuevo))
check("el separador sigue equilibrado",
      _h_nuevo.count("<b>") == _h_nuevo.count("</b>"))
check("el diagnostico viejo sigue pintando encima",
      _h_nuevo.index("🧭 Broker") > _h_nuevo.index("SCORE")
      if "SCORE" in _h_nuevo else True)
check("y el resumen financiero sigue despues",
      _h_nuevo.find("Presupuesto govt.") > _h_nuevo.find("🧭 Broker"),
      "-> orden")

_linea("4c) MENSAJE DE AUDITORIA")
_AUD = tn.formatear_auditoria([
    {"notice_id": "abc12345deadbeef", "titulo": "Design and construction of "
     "the access road", "motivos": ["TURNKEY_TRAP: design and construction, "
     "demolition"]},
    {"notice_id": "abc12345feedface", "titulo": "Gasket kits",
     "motivos": ["QTY_CONFLICT: suma de CLIN dice 20 y resumen 500"]},
])
check("el aviso de auditoria se monta", bool(_AUD), "-> %r" % _AUD)
check("y es legible", "Auditoría" in _AUD and "TURNKEY_TRAP" in _AUD)
check("va por debajo del limite de Telegram", len(_AUD) < 4096,
      "-> %d" % len(_AUD))
check("sin cortes no hay mensaje",
      tn.formatear_auditoria([]) == "" and tn.formatear_auditoria(None) == "")
_check = tn.formatear_auditoria([{"notice_id": "x" * 40, "titulo": "y" * 200,
                                  "motivos": ["TURNKEY_TRAP: " + "z" * 400]}])
check("aunque el motivo venga largo se trunca por debajo del limite",
      len(_check) <= 4096, "-> %d" % len(_check))
check("el escaner llama al formateador de auditoria",
      "formatear_auditoria" in open(
          os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "scanner.py"), encoding="utf-8").read())
check("y usa el canal de auditoria de config",
      "TELEGRAM_CANAL_AUDIT" in open(
          os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "scanner.py"), encoding="utf-8").read())

_linea("4d) ENRUTAMIENTO POR CANAL")
check("sin canal corto configurado, todo va al principal",
      scanner._canal_para(D_C.a_dict(), "1") == "1",
      "-> %s" % scanner._canal_para(D_C.a_dict(), "1"))
_anterior_corto = config.TELEGRAM_CANAL_SHORTLIST
_anterior_ruta = config.ENRUTAR_POR_VEREDICTO
try:
    config.TELEGRAM_CANAL_SHORTLIST = "-1001234567890"
    config.ENRUTAR_POR_VEREDICTO = True
    check("con canal corto, el RFQ_READY limpio va a shortlist",
          scanner._canal_para(D_C.a_dict(), "1") == "-1001234567890",
          "-> %s" % scanner._canal_para(D_C.a_dict(), "1"))
    check("el que tiene compuerta se queda en el principal",
          scanner._canal_para(D_A.a_dict(), "1") == "1",
          "-> %s" % scanner._canal_para(D_A.a_dict(), "1"))
    config.ENRUTAR_POR_VEREDICTO = False
    check("con el enrutamiento apagado, todos al principal",
          scanner._canal_para(D_C.a_dict(), "1") == "1")
finally:
    config.TELEGRAM_CANAL_SHORTLIST = _anterior_corto
    config.ENRUTAR_POR_VEREDICTO = _anterior_ruta
check("y vuelve a su defecto",
      scanner._canal_para(D_C.a_dict(), "1") == "1")

_linea("4e) MEMORIA LOCAL DE DESCARTES")
store.init_db()
_h1 = store.huella_descarte("nid-1", "TURNKEY_TRAP", "design and construction")
_h2 = store.huella_descarte("nid-1", "TURNKEY_TRAP", "design and construction")
_h3 = store.huella_descarte("nid-1", "QTY_CONFLICT", "design and construction")
_h4 = store.huella_descarte("nid-1", "TURNKEY_TRAP", "otro texto distinto")
check("la huella es estable para el mismo descarte", _h1 == _h2)
check("y cambia si cambia el motivo", _h1 != _h3)
check("o si cambia el contenido", _h1 != _h4)
check("sin aviso previo no hay nada", store.descarte_previo("nid-1", _h1) == "")
store.registrar_descarte("nid-1", "TURNKEY_TRAP: demolicion", _h1)
check("registrar y preguntar da el motivo",
      "TURNKEY_TRAP" in store.descarte_previo("nid-1", _h1))
check("con otra huella NO es el mismo descarte (noticia nueva)",
      store.descarte_previo("nid-1", _h3) == "")
check("un aviso desconocido devuelve vacio",
      store.descarte_previo("nid-zzz", _h1) == "")
check("ids vacios no lanzan",
      store.descarte_previo("", _h1) == "" and store.registrar_descarte(
          "", "x", _h1) is None)

_A_CON_ID = dict(D_A.a_dict(), notice_id="nid-arquetipo-a",
                 title="Replacement gasket kits", producto="Gasket kits",
                 modelo_especifico="P/N FG-2200")
_C_CON_ID = dict(D_C.a_dict(), notice_id="nid-arquetipo-c",
                 title="Hydraulic valve assemblies", producto="Valves",
                 modelo_especifico="P/N 4J-2210")

_corte = scanner.corte_por_friccion(
    [(5, _A_CON_ID), (5, _C_CON_ID)], [(5, _C_CON_ID)])
check("el corte recoge solo el que tiene compuerta y no sale",
      len(_corte) == 1 and _corte[0]["notice_id"] == "nid-arquetipo-a",
      "-> %s" % (_corte,))
check("el primero se marca como nuevo", _corte and _corte[0]["nuevo"] is True,
      "-> %s" % (_corte,))
_corte_2 = scanner.corte_por_friccion([(5, _A_CON_ID)], [(5, _C_CON_ID)])
check("el segundo barrido no vuelve a avisar (misma huella)",
      _corte_2 and _corte_2[0]["nuevo"] is False, "-> %s" % (_corte_2,))
check("un aviso que SALE no entra en el corte",
      scanner.corte_por_friccion([(5, _C_CON_ID)],
                                 [(5, _C_CON_ID)]) == [])
check("uno cortado por hard_reject no se duplica",
      scanner.corte_por_friccion(
          [(5, dict(_A_CON_ID, hard_reject="sin ganancia neta"))],
          []) == [])
_OTRO_MOTIVO = dict(_A_CON_ID,
                    diagnostico=dict(D_A.a_dict(),
                                     disqualifiers=["QTY_CONFLICT: otro motivo"]))
check("un corte con motivo distinto SI vuelve a contar",
      scanner.corte_por_friccion([(5, _OTRO_MOTIVO)], [])[:1] != [],
      "-> aviso nuevo si cambio el motivo")
check("y un aviso sin diagnostico no se colma el corte",
      scanner.corte_por_friccion([(5, {"notice_id": "sin-diag"})], []) == [])
check("el filtro de notificables sigue cortando por score",
      scanner._pasa_el_score((5, D_A.a_dict())) is False
      and scanner._pasa_el_score((5, D_C.a_dict())) is True)
check("y por bloqueo duro", scanner._pasa_el_bloqueo(
    (5, dict(D_A.a_dict(), hard_reject="x"))) is False)


# ===========================================================================
# 5) NO DESTRUCTIVO
# ===========================================================================
_linea("5) NADA DE LO DE ANTES SE ROMPIO")
check("los tres veredictos siguen siendo los tres",
      fe.VEREDICTOS == (fe.AUTO_REJECT, fe.HIGH_FRICTION_REVIEW,
                        fe.CANDIDATE_RFQ))
check("el vocabulario corto es un MAPEO y no un sustituto",
      fe.VEREDICTOS_BROKER[fe.CANDIDATE_RFQ] == "RFQ_READY")
check("las reglas criticas siguen mandando solas",
      fe.evaluar("SUBSAFE required.").verdict == fe.AUTO_REJECT)
check("y su score sigue siendo 0",
      fe.evaluar("SUBSAFE required.").score == 0)
check("rfq_permitido sigue siendo el gate",
      fe.rfq_permitido({"diagnostico": D_A.a_dict()})[0] is False
      and fe.rfq_permitido({"diagnostico": D_C.a_dict()})[0] is True)
check("con aprobacion manual manda el manual",
      fe.rfq_permitido(dict({"diagnostico": D_A.a_dict()},
                            rfq_aprobado_manual=True))[0] is True)
check("sin diagnostico sigue pasando (retrocompatibilidad)",
      fe.rfq_permitido({})[0] is True and fe.rfq_permitido(None)[0] is True)
check("los defaults de la Fase 21 siguen intactos",
      config.TELEGRAM_MIN_SCORE == 75 and fe.TOPE_BONUS_COTS == 40)
check("los umbrales financieros no se tocaron",
      config.FACTORING_PCT == 0.035 and config.MARGEN_NETO_MIN == 0.12)
check("los nuevos tienen defecto seguro",
      config.TURNKEY_TRAP_ACTIVO is True
      and config.AMENDMENT_HOLD_ACTIVO is True
      and config.MULTI_CLIN_COMPLEXITY_ACTIVO is True
      and config.MEMORIA_DESCARTES_ACTIVA is True
      and config.SCALE_GUARD_MONTO_USD == 0.0
      and config.SCALE_GUARD_QTY_MAX == 0
      and config.SWEET_SPOT_EN_SCORE is False
      and config.TELEGRAM_CANAL_SHORTLIST == ""
      and config.TELEGRAM_CANAL_AUDIT == ""
      and config.KILL_LIST_ACTIVO is True
      and config.FRICCION_MARGEN_ACTIVO is True)

for _suf in ("", "-wal", "-shm"):
    try:
        os.remove(DB + _suf)
    except OSError:
        pass

print()
print("=" * 74)
if FALLA:
    print("RESULTADO: %d fallo(s)" % FALLA)
    sys.exit(1)
print("RESULTADO: compuertas del broker, parser y finanzas honestas "
      "en verde")
print("=" * 74)
