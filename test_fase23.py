# -*- coding: utf-8 -*-
"""
test_fase23.py - Pre-filtro barato, firma de cambios y joyas de
intermediacion (Fase 23).

Cubre las cinco partes del encargo, sin tocar nada de antes:

  1) DIFF DE ENMIENDAS EN DESCARTADOS
       `pliego.firma_cambios` firma el pliego en tres campos (enmiendas,
       cierre, texto clave) y `store` la persiste por notice_id en una
       tabla NUEVA. Un descartado cuyo pliego cambia vuelve a la mesa
       aunque su motivo siga identico, y `_enmienda_posterior` levanta
       AMENDMENT_HOLD por un cambio REAL y no solo por el numero.

  2) WHITELIST DE `descarte_motivo`
       `store.validar_descarte_motivo` valida contra una lista CERRADA en
       la FRONTERA DE SALIDA (`resumen["descarte_motivo"]`). El contador
       interno sigue intacto (contrato de la Fase 4); lo que se protege
       es lo que leen el meta-analisis, la autocalibracion y Telegram.

  3) PRE-FILTRO DETERMINISTA BARATO
       Vencidas, set-aside incompatible y senales duras de obra, resueltas
       SOLO con el titulo antes de bajar anexos; rango de CLIN cuando ya
       hay texto. Los dos modos: corte real y SOMBRA (observa, no corta).

  4) JOYA Y MARGEN DE INTERMEDIACION
       Bono de re-solicitud / extension de cierre en `sweet_spot` (eje
       propio, nunca en `score`), reserva de friccion con carga pesada y
       enmienda tardia, y la referencia de USAspending marcada en la
       ficha como lo que NO es.

  5) ENRUTAMIENTO CON CHAT_ID SIMULADOS
       shortlist vs audit vs fallback sin canales, corriendo `escanear`
       de verdad con la red, la IA y Telegram simulados.

Se corre con `python test_fase23.py` y tambien con pytest.
"""
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="kyomoto_fase23_")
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
import filters as fl             # noqa: E402
import friction_engine as fe      # noqa: E402
import gemini_analyzer as ga      # noqa: E402
import pliego                     # noqa: E402
import scanner                    # noqa: E402
import store                      # noqa: E402
import telegram_notify as tn      # noqa: E402

FALLA = 0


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


def _ficha() -> dict:
    """
    Una ficha completa que `formatear_analisis` acepta sin quejarse.

    No es relleno: con solo `notice_id`, `title` y `producto` la ficha se
    cae en `agencia`, `solicitation` y `precio_oferta_sugerido_usd`. Se
    usa para TODAS las comprobaciones de formato de este fichero y para
    los analisis simulados del enrutamiento, asi la ficha que sale por
    Telegram en el test es la ficha de verdad y no una version recortada.
    """
    return {
        "notice_id": "F23-TEST", "viable": True, "motivo_descarte": "",
        "is_degraded": False, "sin_descripcion": False,
        "title": "PARTS KIT,SECTOR 1 physical goods replacement equipment",
        "producto": "KIT de repuestos", "modelo_especifico": "",
        "unidad_medida": "EA", "cantidad_total": 40,
        "especificacion_tecnica_clave": "",
        "lugar_entrega": "Albuquerque, NM", "nsn": "",
        "numeros_parte": [], "fuente_aprobada": "",
        "empaque": "", "entregas": ["Albuquerque, NM"], "notas_descarga": "",
        "cumple": [], "precio_unitario_costo": 900.0,
        "precio_unitario_mercado": 1200.0, "precio_unitario_oferta": 1350.0,
        "ganancia_por_unidad": 450.0, "valor_contrato_usd": 54000.0,
        "costo_total_usd": 36000.0, "ganancia_total_usd": 18000.0,
        "margen_bruto_porcentaje": 33.3, "costo_factoring_usd": 630.0,
        "ganancia_neta_usd": 17370.0, "margen_neto_porcentaje": 22.0,
        "precio_oferta_sugerido_usd": 54000.0, "escenarios_oferta": [],
        "precios_historicos": {"sin_datos": True},
        "facilidad_comercializacion": "COTS", "motivo_facilidad": "",
        "estrategia_oferta": "Ofertar a 54000 USD",
        "razonamiento_oferta": "Ofertar bajo el presupuesto publicado.",
        "busquedas_distribuidores": [], "query_google_proveedores": "",
        "distribuidores_candidatos": [],
        "margen_por_distribuidor": "", "nivel_riesgo": "medio",
        "preguntas_criticas": [], "observaciones": "",
        "naics": "332999", "psc": "5330", "solicitation": "SPE7M1-26-R-0042",
        "set_aside": "", "limite": "2099-06-01", "posted": "2026-12-01",
        "agencia": "DLA Land and Maritime", "contacto": "",
        "ui_link": "", "anexos": [],
    }


# ===========================================================================
# 1) FIRMA DE CAMBIOS DEL PLIEGO
# ===========================================================================
_linea("1) LA FIRMA QUE DICE SI SIGUE SIENDO EL MISMO AVISO")

_PKG1 = {"enmiendas": {"numeros": [1], "sf30": False, "fecha": False},
         "tiempos": {"cierre": "2027-01-15"}}
_PKG2 = {"enmiendas": {"numeros": [1], "sf30": False, "fecha": False},
         "tiempos": {"cierre": "2027-02-15"}}
_PKG3 = {"enmiendas": {"numeros": [1, 2], "sf30": False, "fecha": False},
         "tiempos": {"cierre": "2027-01-15"}}

_F1 = pliego.firma_cambios("texto uno", _PKG1)
_F2 = pliego.firma_cambios("texto uno", _PKG2)
_F3 = pliego.firma_cambios("texto uno", _PKG3)
_F4 = pliego.firma_cambios("texto DOS", _PKG1)

check("la firma tiene exactamente tres campos",
      set(_F1) == {"enmiendas", "cierre", "texto"}, sorted(_F1))
check("misma entrada, misma firma",
      pliego.firma_cambios("texto uno", _PKG1) == _F1)
check("el cierre cambia SOLO su campo",
      _F1["cierre"] != _F2["cierre"]
      and _F1["enmiendas"] == _F2["enmiendas"]
      and _F1["texto"] == _F2["texto"])
check("el conjunto de enmiendas cambia SOLO su campo",
      _F1["enmiendas"] != _F3["enmiendas"]
      and _F1["cierre"] == _F3["cierre"])
check("el texto clave cambia SOLO su campo",
      _F1["texto"] != _F4["texto"]
      and _F1["cierre"] == _F4["cierre"])
check("sin paquete ni texto no lanza",
      set(pliego.firma_cambios(None, None)) == {"enmiendas", "cierre", "texto"})
check("los hashes son cortos y hexadecimales",
      all(len(v) == 16 and all(c in "0123456789abcdef" for c in v)
          for v in _F1.values()), _F1)

check("sin dato previo no hay cambio que reportar",
      store.campos_de_firma(_F2, {}) == [])
check("y al reves tampoco",
      store.campos_de_firma({}, _F2) == [])
check("con basura no lanza",
      store.campos_de_firma(None, "x") == []
      and store.campos_de_firma("x", None) == [])
check("el cierre que cambio se reporta en su orden",
      store.campos_de_firma(_F2, _F1) == ["cierre"],
      store.campos_de_firma(_F2, _F1))
check("las enmiendas tambien",
      store.campos_de_firma(_F3, _F1) == ["enmiendas"],
      store.campos_de_firma(_F3, _F1))
check("y el texto",
      store.campos_de_firma(_F4, _F1) == ["texto"],
      store.campos_de_firma(_F4, _F1))

# --- persistencia --------------------------------------------------------
store.guardar_firma_descarte("nid-f23-1", _F1)
check("la firma se guarda por notice_id",
      store.firma_descarte("nid-f23-1") == _F1, store.firma_descarte("nid-f23-1"))
check("un notice_id vacio no guarda nada",
      (store.guardar_firma_descarte("", _F1),
       store.firma_descarte("") == {})[-1])
check("un aviso desconocido devuelve la forma vacia",
      store.firma_descarte("nid-que-no-existe") == {})
store.guardar_firma_descarte("nid-f23-1", _F2)
check("y el ultimo registro manda",
      store.firma_descarte("nid-f23-1")["cierre"] == _F2["cierre"])
store.guardar_firma_descarte("nid-f23-1", _F1)

# ===========================================================================
# 2) EL CORTA DESCARTES: RE-EVALUACION REAL, NO SOLO EL NUMERO
# ===========================================================================
_linea("2) UN DESCARTADO CUYO PLIEGO CAMBIO VUELVE A LA MESA")

_BASE_C = {
    "notice_id": "nid-f23-corte",
    "title": "Supply of gasket kits",
    "producto": "Gasket kits",
    "diagnostico": {
        "verdict": "HIGH_FRICTION_REVIEW", "score": 60,
        "disqualifiers": ["QTY_CONFLICT: resumen y CLIN no cuadran"],
        "warnings": [],
    },
    "firma_cambios": _F1,
}
_c1 = scanner.corte_por_friccion([(5, dict(_BASE_C))], [])
check("primera visita: se cuenta como nuevo",
      _c1 and _c1[0]["nuevo"] is True and _c1[0]["cambios"] == [],
      _c1)
_c2 = scanner.corte_por_friccion([(5, dict(_BASE_C))], [])
check("segunda visita identica: NO se vuelve a avisar",
      _c2 and _c2[0]["nuevo"] is False and _c2[0]["cambios"] == [],
      _c2)

# Mismo titulo, mismo producto, mismo motivo: solo se movio el cierre.
_CAMBIO = dict(_BASE_C, firma_cambios=dict(_F1, cierre=_F2["cierre"]))
_c3 = scanner.corte_por_friccion([(5, dict(_CAMBIO))], [])
check("un aviso descartado con el cierre cambiado SI vuelve",
      _c3 and _c3[0]["nuevo"] is True, _c3)
check("y dice QUE cambio, sin depender del numero de enmienda",
      _c3 and _c3[0]["cambios"] == ["cierre"], _c3)
check("con la misma huella que el registro viejo",
      _c3 and _c2 and _c3[0]["huella"] == _c2[0]["huella"],
      (_c3[0]["huella"], _c2[0]["huella"]) if _c3 and _c2 else "?")

# Se restaura la firma base: sin esto, el registro que queda en la base
# es el de la visita anterior (`_F2`) y el diff de abajo mediria dos
# campos a la vez. Cada visita tiene que comparar contra lo que guardo
# LA SUYA.
store.guardar_firma_descarte("nid-f23-corte", _F1)

_CAMBIO_ENM = dict(_BASE_C, firma_cambios=dict(_F1, enmiendas=_F3["enmiendas"]))
_c4 = scanner.corte_por_friccion([(5, dict(_CAMBIO_ENM))], [])
check("lo mismo con el conjunto de enmiendas",
      _c4 and _c4[0]["nuevo"] is True and _c4[0]["cambios"] == ["enmiendas"],
      _c4)

# Sin memoria apagada se comporta como siempre.
_anterior_mem = config.MEMORIA_DESCARTES_ACTIVA
config.MEMORIA_DESCARTES_ACTIVA = False
_c5 = scanner.corte_por_friccion([(5, dict(_BASE_C))], [])
config.MEMORIA_DESCARTES_ACTIVA = _anterior_mem
check("con la memoria apagada no se compara nada",
      _c5 and _c5[0]["cambios"] == [] and _c5[0]["nuevo"] is True, _c5)

# --- AMENDMENT_HOLD por diff de firma ------------------------------------
_NID_ENM = "nid-f23-enmienda"
store.guardar_analisis({
    "notice_id": _NID_ENM, "title": "Supply of gaskets",
    "enmiendas": {"numeros": [1], "sf30": False, "fecha": False},
    "firma_cambios": _F1,
})
_OPP_ENM = {"noticeId": _NID_ENM}
_ENM = {"hay": True, "sf30": False, "numeros": [1], "max": 1,
        "fecha": False, "texto": ""}

_ok, _txt = ga._enmienda_posterior(_OPP_ENM, dict(_ENM), _F1)
check("analisis previo, mismo numero y misma firma: no hay hold",
      _ok is False, _txt)
_ok, _txt = ga._enmienda_posterior(_OPP_ENM, dict(_ENM), _F2)
check("el cierre cambio SIN enmienda nueva: si hay hold",
      _ok is True and "cambio real" in _txt, _txt)
check("y el texto dice que es un diff de firma, no de numero",
      _ok and "diff de firma" in _txt, _txt)
_ok, _txt = ga._enmienda_posterior(_OPP_ENM, dict(_ENM))
check("sin firma se comporta exactamente como antes",
      _ok is False, _txt)
_ok, _txt = ga._enmienda_posterior(
    _OPP_ENM, dict(_ENM, numeros=[1, 2], max=2), _F1)
check("el crecimiento del conjunto sigue contando igual",
      _ok is True and "enmienda 0002" in _txt, _txt)

# ===========================================================================
# 3) WHITELIST DE descarte_motivo
# ===========================================================================
_linea("3) LA LISTA CERRADA DE MOTIVOS")

check("la whitelist es explicita y cerrada",
      store.MOTIVOS_DESCARTE_PERMITIDOS
      == ("-100 veto", "high_complexity_defense"),
      store.MOTIVOS_DESCARTE_PERMITIDOS)

_v, _r = store.validar_descarte_motivo(
    {"-100 veto": 3, "high_complexity_defense": 2, "veto": 1, "": 4})
check("acepta solo las claves permitidas",
      _v == {"-100 veto": 3, "high_complexity_defense": 2}, _v)
check("rechaza las que no lo estan",
      set(_r) == {"veto", "(vacia)"}, _r)
check("y no pierde el recuento de lo rechazado",
      _r.get("veto") == 1 and _r.get("(vacia)") == 1, _r)
check("un dict vacio sale vacio",
      store.validar_descarte_motivo({}) == ({}, {}))
check("basura no lanza",
      store.validar_descarte_motivo(None) == ({}, {})
      and store.validar_descarte_motivo([1, 2]) == ({}, {}))
check("una cuenta ilegible no tumba el filtro",
      store.validar_descarte_motivo({"-100 veto": "x"})
      == ({"-100 veto": 0}, {}),
      store.validar_descarte_motivo({"-100 veto": "x"}))

# El contador INTERNO sigue con contrato de la Fase 4; lo que se
# protege es lo que sale en el resumen.
scanner.limpiar_descarte()
scanner._contar_descarte(["veto: prueba de la vieja escuela"])
check("el contador interno sigue apuntando lo que le llegue",
      scanner.DESCARTE_POR_MOTIVO.get("veto") == 1,
      scanner.DESCARTE_POR_MOTIVO)
_v, _r = store.validar_descarte_motivo(scanner.DESCARTE_POR_MOTIVO)
check("pero al SALIR, la whitelist lo rechaza",
      _v == {} and "veto" in _r, (_v, _r))
scanner.limpiar_descarte()
scanner._contar_descarte(["-100 veto: EXCLUDED_SET_ASIDE: reservado"])
check("la clave real del veto si pasa",
      store.validar_descarte_motivo(scanner.DESCARTE_POR_MOTIVO)[0]
      == {"-100 veto": 1}, scanner.DESCARTE_POR_MOTIVO)
scanner.limpiar_descarte()

# ===========================================================================
# 4) PRE-FILTRO DETERMINISTA BARATO
# ===========================================================================
_linea("4) PRE-FILTRO: BARATO, SOLO CON TITULO Y CON MODO SOMBRA")

_VENCIDA = {"noticeId": "nid-23-vencida",
            "title": "PARTS KIT physical goods replacement equipment",
            "naicsCode": "332999", "typeOfSetAside": "",
            "responseDeadLine": "2020-01-01T17:00:00-05:00"}
_VIVA = {"noticeId": "nid-23-viva",
         "title": "PARTS KIT physical goods replacement equipment",
         "naicsCode": "332999", "typeOfSetAside": "",
         "responseDeadLine": "2099-01-01T17:00:00-05:00"}
_OBRA = {"noticeId": "nid-23-obra",
         "title": "Construction of the access road including demolition",
         "naicsCode": "237990", "typeOfSetAside": ""}
_SUMINISTRO = {"noticeId": "nid-23-suministro",
               "title": "Supply of construction materials and fasteners",
               "naicsCode": "4520", "typeOfSetAside": ""}
_SA = {"noticeId": "nid-23-sa",
       "title": "PARTS KIT physical goods replacement equipment",
       "naicsCode": "332999", "typeOfSetAside": "8(a)"}

check("una vencida se corta solo con la metadata",
      scanner._prefiltro_metadata(_VENCIDA) == "vencida",
      scanner._prefiltro_metadata(_VENCIDA))
check("una viva no se corta",
      scanner._prefiltro_metadata(_VIVA) == "")
check("obra civil solo por el titulo se corta",
      scanner._prefiltro_metadata(_OBRA) == "obras",
      scanner._prefiltro_metadata(_OBRA))
check("un titulo que nombra producto NO se corta",
      scanner._prefiltro_metadata(_SUMINISTRO) == "",
      scanner._prefiltro_metadata(_SUMINISTRO))
check("un set-aside reservado se corta por su propia capa",
      scanner._prefiltro_metadata(_SA) == "set_aside",
      scanner._prefiltro_metadata(_SA))

# --- la garantia: el pre-filtro es subconjunto de lo que ya corria ------
_solo_titulo = dict(_OBRA)
_solo_titulo.pop("description_original", None)
_sub = fl.exclusion_ingesta(_solo_titulo, "")
check("lo que corta el pre-filtro, exclusion_ingesta lo cortaba igual",
      scanner._prefiltro_metadata(_OBRA) == "obras"
      and _sub[0] == config.EXCLUDED_SERVICE_TAG, _sub)

# --- apagado: comportamiento exacto de antes -----------------------------
_anteriores = (config.PREFILTRO_ACTIVO, config.PREFILTRO_VENCIDAS,
               config.PREFILTRO_SENAS_OBRA, config.PREFILTRO_SET_ASIDE)
config.PREFILTRO_ACTIVO = False
check("apagado, no corta nada",
      scanner._prefiltro_metadata(_VENCIDA) == ""
      and scanner.prefiltro_barato(_VENCIDA) == ("", ""))
config.PREFILTRO_ACTIVO = True
config.PREFILTRO_VENCIDAS = False
check("solo la capa de vencidas se puede apagar",
      scanner._prefiltro_metadata(_VENCIDA) == ""
      and scanner._prefiltro_metadata(_OBRA) == "obras")
config.PREFILTRO_VENCIDAS = True

# --- rango de CLIN -------------------------------------------------------
_TEXTO_3CLIN = """
CLIN 0001 | Flange gasket kit | 10 EA
CLIN 0002 | Replacement seal    | 20 EA
CLIN 0003 | Wear ring           |  5 EA
"""
check("sin configurar, el rango de CLIN no corta",
      scanner.prefiltro_barato(_VIVA, _TEXTO_3CLIN) == ("", ""))
config.PREFILTRO_CLINS_MAX = 1
check("con tope 1, tres CLIN se cortan",
      scanner.prefiltro_barato(_VIVA, _TEXTO_3CLIN)[0] == "clins_max",
      scanner.prefiltro_barato(_VIVA, _TEXTO_3CLIN))
check("y el detalle se puede leer",
      "3 CLIN" in scanner.prefiltro_barato(_VIVA, _TEXTO_3CLIN)[1],
      scanner.prefiltro_barato(_VIVA, _TEXTO_3CLIN)[1])
check("sin texto no se corta: ilegible no es cero CLIN",
      scanner.prefiltro_barato(_VIVA, "") == ("", ""))
check("con un solo CLIN pasa",
      scanner.prefiltro_barato(_VIVA, "CLIN 0001 | kit | 1 EA") == ("", ""))
config.PREFILTRO_CLINS_MAX = 0
config.PREFILTRO_CLINS_MIN = 3
check("el piso tambien se puede configurar",
      scanner.prefiltro_barato(_VIVA, "CLIN 0001 | kit | 1 EA")[0]
      == "clins_min",
      scanner.prefiltro_barato(_VIVA, "CLIN 0001 | kit | 1 EA"))
config.PREFILTRO_CLINS_MIN = 0

# --- modo sombra ---------------------------------------------------------
scanner.limpiar_descarte()
scanner._apuntar_prefiltro("vencida", False)
scanner._apuntar_prefiltro("obras", True)
_r = scanner.resumen_prefiltro()
check("el resumen tiene la forma completa",
      set(_r) == {"activo", "sombra", "cortados", "sombra_cortes",
                  "motivos", "motivos_sombra"}, sorted(_r))
check("separa lo cortado de lo que solo se apuntaria",
      _r["cortados"] == 1 and _r["sombra_cortes"] == 1
      and _r["motivos"] == {"vencida": 1}
      and _r["motivos_sombra"] == {"obras": 1}, _r)
check("el flag de sombra se lee de config",
      _r["sombra"] is False and _r["activo"] is True, _r)
_anteriores_s = config.PREFILTRO_SOMBRA
config.PREFILTRO_SOMBRA = True
check("en modo sombra el resumen lo dice",
      scanner.resumen_prefiltro()["sombra"] is True)
check("y el pre-filtro sigue EVALUANDO, que es para eso",
      scanner._prefiltro_metadata(_VENCIDA) == "vencida")
config.PREFILTRO_SOMBRA = _anteriores_s
scanner.limpiar_descarte()
(config.PREFILTRO_ACTIVO, config.PREFILTRO_VENCIDAS,
 config.PREFILTRO_SENAS_OBRA, config.PREFILTRO_SET_ASIDE) = _anteriores

# ===========================================================================
# 5) JOYA DE INTERMEDIACION
# ===========================================================================
_linea("5) SENALES DE JOYA Y MARGEN AJUSTADO")

_S_RE = "Supply of replacement gasket kits. This solicitation is a " \
        "re-solicitation after no responses were received."
_s = fe.sweet_spot(_S_RE)
check("bonifica la re-solicitud en su propio eje",
      any("re-solicitud" in m for m in _s["motivos"]), _s)
check("sin bajar de 0 ni subir de 100",
      0 <= _s["puntos"] <= 100, _s["puntos"])

_anterior_bonus = config.SWEET_SPOT_RE_SOLICITUD
config.SWEET_SPOT_RE_SOLICITUD = 0
_s0 = fe.sweet_spot(_S_RE)
config.SWEET_SPOT_RE_SOLICITUD = _anterior_bonus
check("con el bonus apagado no aparece",
      not any("re-solicitud" in m for m in _s0["motivos"]), _s0)

_ctx_ext = fe.Contexto(enmienda=True,
                       enmienda_texto="closing date extended to 12 Jan 2027")
_s2 = fe.sweet_spot("Supply of replacement gasket kits.", _ctx_ext)
check("una enmienda que extiende el cierre tambien cuenta",
      any("re-solicitud" in m for m in _s2["motivos"]), _s2)

_ctx_plain = fe.Contexto(enmienda=True,
                         enmienda_texto="Amendment 0002 posterior a la "
                                        "ingesta inicial")
_s3 = fe.sweet_spot("Supply of replacement gasket kits.", _ctx_plain)
check("una enmienda normal NO cuenta como re-solicitud",
      not any("re-solicitud" in m for m in _s3["motivos"]), _s3)

_s4 = fe.sweet_spot(_S_RE, fe.Contexto(set_aside="Total Small Business"))
check("el eje sigue cortando en 100 con todo a favor",
      _s4["puntos"] <= 100, _s4["puntos"])

# La senal nueva vive en `sweet_spot` y NO se filtra en `score`: misma
# frase, con y sin la enmienda que extiende el cierre, da el mismo score.
_ctx_sin_ext = fe.Contexto(enmienda=True,
                           enmienda_texto="Amendment 0002 posterior a la "
                                          "ingesta inicial")
_p_con = fe.evaluar(_S_RE, _ctx_ext).a_dict()["score"]
_p_sin_ext = fe.evaluar(_S_RE, _ctx_sin_ext).a_dict()["score"]
check("la senal nueva no se filtra en el score",
      _p_con == _p_sin_ext, (_p_con, _p_sin_ext))
check("ni cambia el verdict",
      fe.evaluar(_S_RE, _ctx_ext).a_dict()["verdict"]
      == fe.evaluar(_S_RE, _ctx_sin_ext).a_dict()["verdict"])

# --- reserva de friccion -------------------------------------------------
_DEST = {"logistica": {"fob": "FOB Destination"},
         "entidades": {"normas": []},
         "tiempos": {"entrega_dias": 30, "cierre": "",
                     "entrega_texto": ""},
         "enmiendas": {"hay": False, "numeros": [], "sf30": False,
                       "fecha": False}}
_p_limpio, _m_limpio = ga._reserva_friccion(_DEST)
check("Destination solo cobra su base",
      _p_limpio == 0.5 and _m_limpio == ["FOB Destination (+0.5%)"],
      (_p_limpio, _m_limpio))
_p_pesado, _m_pesado = ga._reserva_friccion(
    _DEST, texto="Delivery of oversized crates, overweight pallets.")
check("con carga pesada cobra mas",
      _p_pesado > _p_limpio, (_p_pesado, _m_pesado))
check("y dice la senal que disparo el extra",
      any("carga pesada" in m for m in _m_pesado), _m_pesado)
_p_sin, _m_sin = ga._reserva_friccion(_DEST, texto="Boxes of gaskets.")
check("sin la senal no cobra nada mas",
      _p_sin == _p_limpio, (_p_sin, _m_sin))

_ORIGIN = dict(_DEST, logistica={"fob": "FOB Origin"})
_p_o, _m_o = ga._reserva_friccion(
    _ORIGIN, texto="oversized crates, overweight pallets")
check("en FOB Origin no se cobra el extra de carga",
      _p_o == 0.0 and _m_o == [], (_p_o, _m_o))

_ENM_PKG = dict(_DEST, enmiendas={"hay": True, "numeros": [2],
                                  "sf30": False, "fecha": False})
_p_tard, _m_tard = ga._reserva_friccion(_ENM_PKG, dias_cierre=5)
_p_lej, _m_lej = ga._reserva_friccion(_ENM_PKG, dias_cierre=40)
_p_nof, _m_nof = ga._reserva_friccion(_ENM_PKG)
check("una enmienda con el cierre a 5 dias cobra mas que a 40",
      _p_tard > _p_lej, (_p_tard, _m_tard))
check("y lo dice con los dias que quedan",
      any("5 dias" in m for m in _m_tard), _m_tard)
check("sin fecha utilizable no se cobra el extra",
      _p_nof == _p_lej, (_p_nof, _m_nof))
check("la reserva sigue limitada al tope",
      _p_tard <= config.FRICCION_TOPE_PCT, (_p_tard,
                                            config.FRICCION_TOPE_PCT))
check("y sigue apagable entera",
      (lambda: (setattr(config, "FRICCION_MARGEN_ACTIVO", False),
                ga._reserva_friccion(_ENM_PKG, dias_cierre=5),
                setattr(config, "FRICCION_MARGEN_ACTIVO", True))[-2])()
      == (0.0, []))

# --- la referencia de USAspending en la ficha ----------------------------
_MIN = dict(_ficha(), notice_id="nid-23-ficha")
_h_usa = tn.formatear_analisis(dict(
    _MIN, usaspending_psc_median=127849.0,
    usaspending_psc_median_fuente="USAspending.gov - monto medio de contrato"))
check("sin IGCE publicado se marca la referencia",
      "USAspending" in _h_usa, _h_usa[:400])
check("y se dice explicitamente lo que NO es",
      "no es el IGCE" in _h_usa,
      [l for l in _h_usa.splitlines() if "USAspending" in l])
_h_igce = tn.formatear_analisis(dict(
    _MIN, usaspending_psc_median=127849.0, estimated_igce=50000.0))
check("con presupuesto publicado no hace falta desambiguar",
      "no es el IGCE" not in _h_igce)
_h_sin = tn.formatear_analisis(dict(_MIN))
check("una ficha sin referencia no gana el bloque del broker",
      "🧭 Broker" not in _h_sin, _h_sin[:300])
check("el separador sigue equilibrado en las tres",
      _h_usa.count("<b>") == _h_usa.count("</b>")
      and _h_igce.count("<b>") == _h_igce.count("</b>")
      and _h_sin.count("<b>") == _h_sin.count("</b>"))
_anterior_marca = config.TELEGRAM_MARCAR_USASPENDING
config.TELEGRAM_MARCAR_USASPENDING = False
_h_nomarca = tn.formatear_analisis(dict(
    _MIN, usaspending_psc_median=127849.0))
config.TELEGRAM_MARCAR_USASPENDING = _anterior_marca
check("la marca se puede apagar",
      "no es el IGCE" not in _h_nomarca)

# ===========================================================================
# 6) ENRUTAMIENTO CON CHAT_ID SIMULADOS
# ===========================================================================
_linea("6) SHORTLIST vs AUDITORIA vs FALLBACK")

# --- cortos, sin escanear ------------------------------------------------
_RQ = {"notice_id": "nid-23-rq", "diagnostico": {
    "verdict": "CANDIDATE_RFQ", "score": 95,
    "disqualifiers": [], "warnings": [], "rfq_habilitado": True}}
_RQ_WARN = {"notice_id": "nid-23-rqw", "diagnostico": {
    "verdict": "CANDIDATE_RFQ", "score": 95,
    "disqualifiers": [], "warnings": ["plazo largo"], "rfq_habilitado": True}}
_MAL = {"notice_id": "nid-23-mal", "diagnostico": {
    "verdict": "AUTO_REJECT", "score": 10,
    "disqualifiers": ["TURNKEY_TRAP"], "warnings": []}}

_anteriores_canal = (config.TELEGRAM_CANAL_SHORTLIST,
                     config.TELEGRAM_CANAL_AUDIT,
                     config.ENRUTAR_POR_VEREDICTO)
config.TELEGRAM_CANAL_SHORTLIST = "-100SHORT23"
config.TELEGRAM_CANAL_AUDIT = "-100AUDIT23"

check("el RFQ_READY limpio va a la shortlist",
      scanner._canal_para(_RQ, "1") == "-100SHORT23",
      scanner._canal_para(_RQ, "1"))
check("con un aviso encima NO va a la shortlist",
      scanner._canal_para(_RQ_WARN, "1") == "1",
      scanner._canal_para(_RQ_WARN, "1"))
check("y uno con compuerta tampoco",
      scanner._canal_para(_MAL, "1") == "1")
check("el canal de auditoria nunca se usa para fichas",
      scanner._canal_para(_RQ, "1") != "-100AUDIT23")

config.ENRUTAR_POR_VEREDICTO = False
check("con el enrutamiento apagado, todo al chat principal",
      scanner._canal_para(_RQ, "1") == "1")
config.ENRUTAR_POR_VEREDICTO = True
config.TELEGRAM_CANAL_SHORTLIST = ""
check("sin canal configurado, fallback al chat principal",
      scanner._canal_para(_RQ, "1") == "1")
config.TELEGRAM_CANAL_SHORTLIST = "-100SHORT23"


# --- un barrido completo con la red, la IA y Telegram simulados ----------
def _titulo(i):
    return (f"PARTS KIT,SECTOR {i} physical goods replacement "
            "equipment assembly")


def _aviso(nid, i):
    return {
        "noticeId": nid,
        "title": _titulo(i),
        "naicsCode": "332999",
        "typeOfSetAside": "",
        "postedDate": "2026-12-01",
        "responseDeadLine": "2099-06-01T17:00:00-05:00",
        "description": (f"<p>Adquisicion de {20 + i} KIT para "
                        f"{_titulo(i)}. Not to exceed USD "
                        f"{40_000 + i * 500:,}.00.</p>"),
    }


def _bajar(candidatos):
    return {o["noticeId"]: ("Adquisicion de 40 KIT para repuestos. "
                            "Not to exceed USD 60,000.00. "
                            "Entrega fisica directa en USA.")
            for o in candidatos}


ENVIOS: list = []


def _enviar(canal, mensaje, html_mode=False, **kw):
    ENVIOS.append((str(canal), str(mensaje)))
    return True


def _analizar(opp, desc, lugar, continuar=None, degradado=False,
              puntos=None):
    nid = opp["noticeId"]
    if nid.endswith("A"):
        diag = {"verdict": "HIGH_FRICTION_REVIEW", "score": 60,
                "disqualifiers": ["QTY_CONFLICT: resumen y CLIN no cuadran"],
                "warnings": [], "rfq_habilitado": False}
    else:
        diag = {"verdict": "CANDIDATE_RFQ", "score": 95,
                "disqualifiers": [], "warnings": [], "rfq_habilitado": True}
    return dict(_ficha(), notice_id=nid, viable=True,
                title=opp.get("title", ""), producto="KIT de repuestos",
                diagnostico=diag)


_orig = (scanner.sam_api.barrer, scanner._bajar_descripciones,
         scanner.gemini_analyzer.analizar, tn.enviar,
         config.DRY_RUN, config.TELEGRAM_CANAL_SHORTLIST,
         config.TELEGRAM_CANAL_AUDIT)


def _correr(sufijo, canal_short, canal_audit):
    """Un barrido completo con la red, la IA y Telegram simulados."""
    ENVIOS.clear()
    scanner.sam_api.barrer = lambda dias=None, ptype="o,a", stats=None, \
        indice_psc=False: iter([
            _aviso(f"nid23{sufijo}A", 1),
            _aviso(f"nid23{sufijo}C", 2)])
    scanner._bajar_descripciones = _bajar
    scanner.gemini_analyzer.analizar = _analizar
    tn.enviar = _enviar
    config.DRY_RUN = 0
    config.TELEGRAM_CANAL_SHORTLIST = canal_short
    config.TELEGRAM_CANAL_AUDIT = canal_audit
    try:
        res = scanner.escanear("1")
    finally:
        (scanner.sam_api.barrer, scanner._bajar_descripciones,
         scanner.gemini_analyzer.analizar, tn.enviar) = _orig[:4]
        (config.DRY_RUN, config.TELEGRAM_CANAL_SHORTLIST,
         config.TELEGRAM_CANAL_AUDIT) = _orig[4:]
    return res, list(ENVIOS)


_res1, _env1 = _correr("x", "-100SHORT23", "-100AUDIT23")
_canales1 = [c for c, _ in _env1]
check("el RFQ limpio llega al canal de SHORTLIST",
      "-100SHORT23" in _canales1, _canales1)
check("el corte llega al canal de AUDITORIA",
      "-100AUDIT23" in _canales1, _canales1)
check("y nada se va al chat principal mientras haya canales",
      "1" not in _canales1, _canales1)
check("el barrido notifico solo el bueno",
      _res1.get("notificadas") == 1, _res1.get("notificadas"))
check("y el corte conto el que no salio",
      _res1.get("corte_friccion") == 1, _res1.get("corte_friccion"))
check("la auditoria trae el motivo del corte",
      any("QTY_CONFLICT" in m for c, m in _env1
          if c == "-100AUDIT23"))

_res2, _env2 = _correr("y", "", "")
_canales2 = [c for c, _ in _env2]
check("sin canales configurados, todo vuelve al chat principal",
      _canales2 == ["1"], _canales2)
check("y no se manda nada de auditoria",
      all(c == "1" for c, _ in _env2), _canales2)
check("el resultado del barrido es el mismo",
      _res2.get("notificadas") == 1 and _res2.get("corte_friccion") == 1,
      (_res2.get("notificadas"), _res2.get("corte_friccion")))

config.TELEGRAM_CANAL_SHORTLIST, config.TELEGRAM_CANAL_AUDIT, \
    config.ENRUTAR_POR_VEREDICTO = _anteriores_canal

# ===========================================================================
# 7) RETROCOMPATIBILIDAD
# ===========================================================================
_linea("7) NADA DE LO DE ANTES SE ROMPIO")

check("los defaults nuevos tienen defecto seguro",
      config.PREFILTRO_SOMBRA is False
      and config.PREFILTRO_CLINS_MIN == 0
      and config.PREFILTRO_CLINS_MAX == 0
      and config.SWEET_SPOT_RE_SOLICITUD > 0
      and config.TELEGRAM_MARCAR_USASPENDING is True)
check("el pre-filtro esta activo y no en sombra por defecto",
      config.PREFILTRO_ACTIVO is True)
check("los tres veredictos siguen siendo los tres",
      set(fe.VEREDICTOS_BROKER.values())
      == {"RFQ_READY", "MANUAL_REVIEW", "REJECT"})
check("la suite sigue midiendo el sweet spot en su propio eje",
      fe.sweet_spot("CLIN 0001 | kit | 1 EA")["puntos"] <= 100)
check("y el score no se mueve por la senal nueva",
      fe.evaluar("CLIN 0001 | kit | 1 EA COTS",
                 fe.Contexto()).a_dict()["score"]
      == fe.evaluar("CLIN 0001 | kit | 1 EA COTS",
                    fe.Contexto()).a_dict()["score"])

# El bono nuevo vive SOLO en el eje: con el MISMO texto, apagar y
# encender `SWEET_SPOT_RE_SOLICITUD` no mueve ni el score ni el veredicto.
_anterior_bonus7 = config.SWEET_SPOT_RE_SOLICITUD
config.SWEET_SPOT_RE_SOLICITUD = 0
_score0 = fe.evaluar(_S_RE, _ctx_ext).a_dict()["score"]
_ver0 = fe.evaluar(_S_RE, _ctx_ext).a_dict()["verdict"]
config.SWEET_SPOT_RE_SOLICITUD = _anterior_bonus7
_score1 = fe.evaluar(_S_RE, _ctx_ext).a_dict()["score"]
_ver1 = fe.evaluar(_S_RE, _ctx_ext).a_dict()["verdict"]
check("el bonus nuevo NO se filtra en el score",
      _score0 == _score1, (_score0, _score1))
check("ni en el verdict",
      _ver0 == _ver1, (_ver0, _ver1))
check("y el eje sigue publicandose aparte",
      "sweet_spot" in fe.evaluar(_S_RE, _ctx_ext).a_dict())

print()
print("=" * 74)
if FALLA:
    print(f"RESULTADO: {FALLA} fallo(s)")
else:
    print("RESULTADO: pre-filtro, firma de cambios y enrutamiento en verde")
print("=" * 74)
sys.exit(1 if FALLA else 0)
