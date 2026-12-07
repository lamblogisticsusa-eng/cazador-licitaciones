# -*- coding: utf-8 -*-
"""
test_fase20.py - Parametros operativos vivos (Fase 20).

Cubre las cuatro partes del encargo, sin tocar nada mas:

 1) CONFIGURACION DINAMICA
      `strategy_config.py` centraliza los parametros operativos y los
      recarga en CADA barrido, con precedencia
          variable de entorno  >  strategy_params.json  >  default
      y con el default siendo SIEMPRE el valor de config.py, asi que sin
      fichero y sin variables de entorno no cambia nada.

 2) CLIENTE GEMINI RESILIENTE
      400/404 inhabilita el modelo para el barrido y salta al siguiente
      sin bucle; el 503 espera con backoff exponencial y jitter y rota de
      modelo; el 429 rota sin cortar el ciclo.

 3) PRE-FILTRO Y MARGEN
      techo > 250.000 fuera, contrato marco / Best Value Trade-Off fuera,
      y ganancia neta < 8.000 fuera (>= 8.000 entra).

 4) PARAMETROS EN EL PROMPT
      el bloque de parametros vigentes viaja dentro del prompt de
      evaluacion, sin dejar de empezar por "Eres Kyomoto" (compatibilidad).

Se corre con `python test_fase20.py` y tambien con pytest.
"""
import ast
import json
import os
import sys
import tempfile
from contextlib import contextmanager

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
import gemini_analyzer as ga     # noqa: E402
import gemini_conn as gc         # noqa: E402
import hard_reject as hr         # noqa: E402
import scanner                   # noqa: E402
import strategy_config as sc     # noqa: E402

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


# Foto de config al arrancar: lo que se comprueba al final es que nada de
# esto se ha movido. Se captura aqui y no al final porque el punto es
# exactamente ese: que la suite no deje la casa cambiada.
_FOTO = {
    "TOPE_USD": config.TOPE_USD,
    "HARD_REJECT_MIN_GANANCIA": config.HARD_REJECT_MIN_GANANCIA,
    "FACTORING_PCT": config.FACTORING_PCT,
    "GEMINI_PAUSA_SEG": config.GEMINI_PAUSA_SEG,
    "GEMINI_MODEL": config.GEMINI_MODEL,
    "GEMINI_MODELES_ALTERNATIVOS": list(config.GEMINI_MODELES_ALTERNATIVOS),
    "MIN_USD": config.MIN_USD,
    "PUNTAJE_MINIMO": config.PUNTAJE_MINIMO,
    "MAX_NOTIFICACIONES": config.MAX_NOTIFICACIONES,
    "KYOMOTO_VERSION": config.KYOMOTO_VERSION,
}

# Los nombres que pueden aparecer en el entorno. Se guardan por si el
# operador los trae puestos: la suite los respeta y los devuelve.
_CLAVES = tuple(sc.CLAVES)


@contextmanager
def _entorno(env=None, json_params=None):
    """
    Pone overrides (env y/o strategy_params.json), los aplica y al salir
    deja TODO como estaba: entorno, fichero y las constantes de config
    que el override ha podido escribir.
    """
    viejos_config = {k: getattr(config, k, None)
                     for k in ("TOPE_USD", "HARD_REJECT_MIN_GANANCIA",
                               "FACTORING_PCT", "GEMINI_PAUSA_SEG",
                               "GEMINI_MODEL", "GEMINI_MODELES_ALTERNATIVOS")}
    viejos_env = {k: os.environ[k] for k in (env or {}) if k in os.environ}
    vieja_ruta = os.environ.get("KYOMOTO_STRATEGY_JSON")
    ruta = None
    try:
        for k, v in (env or {}).items():
            os.environ[k] = str(v)
        if json_params is not None:
            fd, ruta = tempfile.mkstemp(prefix="kyo_strategy_",
                                        suffix=".json")
            os.close(fd)
            with open(ruta, "w", encoding="utf-8") as fh:
                json.dump(json_params, fh)
            os.environ["KYOMOTO_STRATEGY_JSON"] = ruta
        sc.refrescar()
        yield ruta
    finally:
        # Primero el entorno y despues config: si se hace al reves, un
        # refrescar() intermedio volaria a escribir el override encima.
        for k in (env or {}):
            if k in viejos_env:
                os.environ[k] = viejos_env[k]
            else:
                os.environ.pop(k, None)
        if vieja_ruta is None:
            os.environ.pop("KYOMOTO_STRATEGY_JSON", None)
        else:
            os.environ["KYOMOTO_STRATEGY_JSON"] = vieja_ruta
        if ruta:
            try:
                os.remove(ruta)
            except OSError:
                pass
        for k, v in viejos_config.items():
            try:
                setattr(config, k, v)
            except Exception:
                pass
        sc.refrescar()


def _cadena_defecto():
    """La cadena que usa el programa, derivada de config en el momento."""
    principal = str(getattr(config, "GEMINI_MODEL", "") or "")
    cola = [principal] if principal else []
    for m in getattr(config, "GEMINI_MODELES_ALTERNATIVOS", ()) or ():
        m = str(m or "").strip()
        if m and m not in cola:
            cola.append(m)
    return cola


def _ficha(**sustituye):
    """
    Un aviso que pasa TODO el bloqueo duro salvo la ganancia neta.

    Set-aside de pequena empresa, cierre a 30 dias, sin clausulas de alta
    friccion ni PSC de defensa: asi el unico motivo que puede devolver
    `hard_reject` es el del umbral, que es lo que se esta midiendo.
    """
    base = {
        "title": "LAPTOPS, COMMERCIAL GRADE, 15 INCH",
        "agencia": "DEPARTMENT OF EDUCATION",
        "psc": "7010",
        "set_aside": "Total Small Business Set-Aside",
        "diagnostico": {"days_to_deadline": 30},
        "ganancia_neta_usd": 9000.0,
        "valor_contrato_usd": 120000.0,
    }
    base.update(sustituye)
    return base


# ==========================================================================
_linea("1) LOS DEFAULTS SON LOS DE SIEMPRE")

check("MAX_SAP_AMOUNT por defecto 250.000",
      sc.DEFAULTS["MAX_SAP_AMOUNT"] == 250000.0,
      "-> %r" % sc.DEFAULTS["MAX_SAP_AMOUNT"])
check("MIN_NET_PROFIT por defecto 8.000",
      sc.DEFAULTS["MIN_NET_PROFIT"] == 8000.0,
      "-> %r" % sc.DEFAULTS["MIN_NET_PROFIT"])
check("FACTORING_RATE por defecto 0,035",
      abs(sc.DEFAULTS["FACTORING_RATE"] - 0.035) < 1e-12,
      "-> %r" % sc.DEFAULTS["FACTORING_RATE"])
check("GEMINI_INTERVAL_SECONDS por defecto 8",
      sc.DEFAULTS["GEMINI_INTERVAL_SECONDS"] == 8.0,
      "-> %r" % sc.DEFAULTS["GEMINI_INTERVAL_SECONDS"])
check("sin overrides tope_compra() es config.TOPE_USD",
      sc.tope_compra() == config.TOPE_USD == 250000.0,
      "-> %r" % sc.tope_compra())
check("sin overrides ganancia_minima() es config.HARD_REJECT_MIN_GANANCIA",
      sc.ganancia_minima() == config.HARD_REJECT_MIN_GANANCIA == 8000.0,
      "-> %r" % sc.ganancia_minima())
check("sin overrides factoring_rate() es config.FACTORING_PCT",
      sc.factoring_rate() == config.FACTORING_PCT == 0.035,
      "-> %r" % sc.factoring_rate())
check("sin overrides el intervalo es config.GEMINI_PAUSA_SEG",
      sc.segundos_entre_llamadas() == config.GEMINI_PAUSA_SEG,
      "-> %r" % sc.segundos_entre_llamadas())
check("y los overrides estan vacios", sc.overrides() == {},
      "-> %r" % sc.overrides())


# ==========================================================================
_linea("2) PRECEDENCIA: env > strategy_params.json > default")

with _entorno(json_params={"MAX_SAP_AMOUNT": 150000,
                           "MIN_NET_PROFIT": 5000,
                           "FACTORING_RATE": 0.04,
                           "GEMINI_INTERVAL_SECONDS": 3}):
    check("el JSON manda sobre el default (techo)", sc.tope_compra() == 150000.0,
          "-> %r" % sc.tope_compra())
    check("el JSON manda sobre el default (ganancia)",
          sc.ganancia_minima() == 5000.0, "-> %r" % sc.ganancia_minima())
    check("el JSON manda sobre el default (factoring)",
          sc.factoring_rate() == 0.04, "-> %r" % sc.factoring_rate())
    check("el JSON manda sobre el default (intervalo)",
          sc.segundos_entre_llamadas() == 3.0,
          "-> %r" % sc.segundos_entre_llamadas())

    with _entorno(env={"MAX_SAP_AMOUNT": "120000"}):
        check("la variable de entorno manda sobre el JSON",
              sc.tope_compra() == 120000.0, "-> %r" % sc.tope_compra())
        check("... y el resto sigue leyendose del JSON",
              sc.ganancia_minima() == 5000.0,
              "-> %r" % sc.ganancia_minima())

    with _entorno(env={"MAX_SAP_AMOUNT": "no-es-un-numero"}):
        check("un env ilegible NO tira el valor del JSON: baja al siguiente "
              "nivel", sc.tope_compra() == 150000.0,
              "-> %r" % sc.tope_compra())

    with _entorno(env={"FACTORING_RATE": "7"}):
        check("un factoring fuera de rango tampoco llega",
              sc.factoring_rate() == 0.04, "-> %r" % sc.factoring_rate())

with _entorno(env={"MAX_SAP_AMOUNT": "abc"}):
    check("con env ilegible y sin JSON se va al default",
          sc.tope_compra() == 250000.0, "-> %r" % sc.tope_compra())


# ==========================================================================
_linea("3) RECARGA EN CALIENTE, SIN REINICIAR NADA")

fd, _ruta_caliente = tempfile.mkstemp(prefix="kyo_hot_", suffix=".json")
os.close(fd)


def _escribir(**params):
    # Se cambia TAMBIEN el tamano, no solo el valor: la cache de la
    # lectura se invalida por (mtime, tamano) y dos escrituras seguidas
    # con el mismo peso no tienen por que verse.
    params["_relleno"] = "x" * (10 + len(params))
    with open(_ruta_caliente, "w", encoding="utf-8") as fh:
        json.dump(params, fh)


try:
    _escribir(MAX_SAP_AMOUNT=150000)
    os.environ["KYOMOTO_STRATEGY_JSON"] = _ruta_caliente
    sc.refrescar()
    check("primer valor leido del fichero", sc.tope_compra() == 150000.0,
          "-> %r" % sc.tope_compra())

    _escribir(MAX_SAP_AMOUNT=120000)
    sc.refrescar()
    check("se relee en caliente: sin reiniciar el proceso ya vale otro",
          sc.tope_compra() == 120000.0, "-> %r" % sc.tope_compra())

    os.remove(_ruta_caliente)
    sc.refrescar()
    check("sin fichero se vuelve al default", sc.tope_compra() == 250000.0,
          "-> %r" % sc.tope_compra())
finally:
    if os.path.exists(_ruta_caliente):
        try:
            os.remove(_ruta_caliente)
        except OSError:
            pass
    os.environ.pop("KYOMOTO_STRATEGY_JSON", None)
    sc.refrescar()


# ==========================================================================
_linea("4) LOS OVERRIDE LLEGAN A config (hard_reject no puede importarlo)")

# test_hard_reject.py:867 solo admite {"__future__", "re", "config"} como
# imports de hard_reject.py, asi que el umbral no se puede leer de
# strategy_config desde ahi: se le ESCRIBE en config.
with _entorno(env={"MAX_SAP_AMOUNT": "150000", "MIN_NET_PROFIT": "9000",
                   "FACTORING_RATE": "0.04",
                   "GEMINI_INTERVAL_SECONDS": "5"}):
    check("config.TOPE_USD recibe el override", config.TOPE_USD == 150000.0,
          "-> %r" % config.TOPE_USD)
    check("config.HARD_REJECT_MIN_GANANCIA lo recibe",
          config.HARD_REJECT_MIN_GANANCIA == 9000,
          "-> %r" % config.HARD_REJECT_MIN_GANANCIA)
    check("... y MANTIENE el tipo int (el motivo imprime $9000, no $9000.0)",
          isinstance(config.HARD_REJECT_MIN_GANANCIA, int),
          "-> %r" % type(config.HARD_REJECT_MIN_GANANCIA))
    check("config.FACTORING_PCT lo recibe", config.FACTORING_PCT == 0.04,
          "-> %r" % config.FACTORING_PCT)
    check("config.GEMINI_PAUSA_SEG lo recibe",
          config.GEMINI_PAUSA_SEG == 5.0, "-> %r" % config.GEMINI_PAUSA_SEG)

check("y al salir config.TOPE_USD vuelve a 250.000",
      config.TOPE_USD == 250000.0, "-> %r" % config.TOPE_USD)
check("config.HARD_REJECT_MIN_GANANCIA vuelve a 8000",
      config.HARD_REJECT_MIN_GANANCIA == 8000,
      "-> %r" % config.HARD_REJECT_MIN_GANANCIA)
check("config.FACTORING_PCT vuelve a 0,035",
      config.FACTORING_PCT == 0.035, "-> %r" % config.FACTORING_PCT)
check("config.GEMINI_PAUSA_SEG vuelve a su valor",
      config.GEMINI_PAUSA_SEG == _FOTO["GEMINI_PAUSA_SEG"],
      "-> %r" % config.GEMINI_PAUSA_SEG)


# ==========================================================================
_linea("5) GEMINI_MODELS: VALIDA LOS OVERRIDE, NO TOCA LA CADENA BUENA")

_cadena = _cadena_defecto()
check("la cadena por defecto sigue siendo la de config",
      sc.modelos() == _cadena, "-> %r vs %r" % (sc.modelos(), _cadena))
check("... y el principal sigue fijado por las suites",
      config.GEMINI_MODEL == "gemini-3.6-flash",
      "-> %r" % config.GEMINI_MODEL)
check("... con al menos cinco modelos distintos",
      len(set(_cadena)) >= 5, "-> %r" % _cadena)

with _entorno(env={"GEMINI_MODELS":
                   " gemini-2.5-flash , gemini-2.5-flash , "
                   "gemini-2.5-flash-lite "}):
    check("normaliza: recorta espacios y quita duplicados",
          sc.modelos() == ["gemini-2.5-flash", "gemini-2.5-flash-lite"],
          "-> %r" % sc.modelos())
    check("... y respeta el orden declarado",
          sc.modelos()[0] == "gemini-2.5-flash", "-> %r" % sc.modelos())

with _entorno(env={"GEMINI_MODELS": "gemini-1.5-flash,gemini-2.5-flash"}):
    check("fuera el 1.5 (config.py:152 dice que no existe) y queda el bueno",
          sc.modelos() == ["gemini-2.5-flash"], "-> %r" % sc.modelos())

with _entorno(env={"GEMINI_MODELS": "gemini-experimental-flash"}):
    check("un modelo experimental no verificado no entra: se descarta el "
          "override entero y sigue la cadena buena",
          sc.modelos() == _cadena, "-> %r" % sc.modelos())

with _entorno(env={"GEMINI_MODELS": "no es un modelo"}):
    check("un nombre con formato invalido se ignora",
          sc.modelos() == _cadena, "-> %r" % sc.modelos())

with _entorno(env={"GEMINI_MODELS": ""}):
    check("una lista vacia se ignora en vez de dejar el bot sin modelos",
          sc.modelos() == _cadena, "-> %r" % sc.modelos())

with _entorno(json_params={"GEMINI_MODELS":
                           "gemini-2.5-flash,gemini-2.5-flash-lite"}):
    check("tambien se puede declarar en el fichero",
          sc.modelos() == ["gemini-2.5-flash", "gemini-2.5-flash-lite"],
          "-> %r" % sc.modelos())
    check("... y el override llega a config (principal + alternos)",
          config.GEMINI_MODEL == "gemini-2.5-flash"
          and config.GEMINI_MODELES_ALTERNATIVOS == ["gemini-2.5-flash-lite"],
          "-> %r/%r" % (config.GEMINI_MODEL,
                        config.GEMINI_MODELES_ALTERNATIVOS))

check("y al salir la cadena vuelve a la de siempre",
      _cadena_defecto() == _cadena, "-> %r" % _cadena_defecto())


# ==========================================================================
_linea("6) LISTAS DE BLOQUEO CONFIGURABLES")

check("contrato marco por defecto",
      sc.exclusion_marco() == list(sc.EXCLUSION_MARCO_POR_DEFECTO),
      "-> %r" % sc.exclusion_marco())
check("alta friccion por defecto",
      sc.exclusion_alta_friccion()
      == list(sc.EXCLUSION_ALTA_FRICCION_POR_DEFECTO),
      "-> %r" % sc.exclusion_alta_friccion())
check("el encargo esta cubierto completo",
      {"IDIQ", "MULTIPLE AWARD", "BPA", "REQUIREMENTS", "BEST VALUE",
       "TRADE-OFF"} <= set(sc.exclusion_marco())
      and {"FFL", "FEL", "ITAR", "FIRST ARTICLE", "IUID", "MULTI-PLANOS"}
      <= set(sc.exclusion_alta_friccion()),
      "-> %r / %r" % (sc.exclusion_marco(),
                      sc.exclusion_alta_friccion()))

with _entorno(env={"EXCLUSION_MARCO": "IDIQ,BPA"}):
    check("se puede recortar desde fuera sin tocar codigo",
          sc.exclusion_marco() == ["IDIQ", "BPA"],
          "-> %r" % sc.exclusion_marco())
    check("... y la otra lista no se toca",
          sc.exclusion_alta_friccion()
          == list(sc.EXCLUSION_ALTA_FRICCION_POR_DEFECTO),
          "-> %r" % sc.exclusion_alta_friccion())


# ==========================================================================
_linea("7) 400/404 INHABILITA, 503 ESPERA Y ROTA, 429 NO CORTA")

gc.limpiar_modelos_invalidos()
gc.marcar_invalido("modelo-que-da-404")
check("el 400/404 deja el modelo marcado como no apto",
      "modelo-que-da-404" in gc.modelos_invalidos(),
      "-> %r" % gc.modelos_invalidos())
gc.limpiar_modelos_invalidos()
check("limpiar_modelos_invalidos lo olvida (es estado del barrido, no "
      "del proceso)", not gc.modelos_invalidos(),
      "-> %r" % gc.modelos_invalidos())

_src_scan = ""
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "scanner.py"), encoding="utf-8") as _fh:
    _src_scan = _fh.read()
check("el barrido empieza olvidando los modelos del barrido anterior "
      "(disabled_models por barrido, no para siempre)",
      "gemini_conn.limpiar_modelos_invalidos()" in _src_scan)
check("... y recargando los parametros vivos",
      "strategy_config.refrescar()" in _src_scan)

# Backoff: 2 -> 4 -> 8, exacto mientras el jitter este apagado.
check("el jitter viene apagado por defecto",
      float(getattr(config, "GEMINI_BACKOFF_JITTER", 0.0)) == 0.0,
      "-> %r" % getattr(config, "GEMINI_BACKOFF_JITTER", None))
check("escalera 2s", gc._backoff(1) == 2.0, "-> %r" % gc._backoff(1))
check("escalera 4s", gc._backoff(2) == 4.0, "-> %r" % gc._backoff(2))
check("escalera 8s", gc._backoff(3) == 8.0, "-> %r" % gc._backoff(3))

_viejo_jitter = getattr(config, "GEMINI_BACKOFF_JITTER", 0.0)
try:
    config.GEMINI_BACKOFF_JITTER = 0.5
    _muestra = [gc._backoff(1) for _ in range(60)]
    check("con jitter activo la espera se mueve dentro de [+/-50%]",
          all(1.0 <= x <= 3.0 for x in _muestra),
          "-> min %.3f max %.3f" % (min(_muestra), max(_muestra)))
    check("... y de verdad varia (no es el 2,0 clavado)",
          any(abs(x - 2.0) > 1e-9 for x in _muestra),
          "-> %r" % sorted(set(_muestra))[:5])
    check("... sin bajar nunca de cero",
          all(x >= 0.0 for x in _muestra), "-> %r" % min(_muestra))
finally:
    config.GEMINI_BACKOFF_JITTER = _viejo_jitter

with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "gemini_conn.py"), encoding="utf-8") as _fh:
    _src_conn = _fh.read()
check("gemini_conn calcula la espera por el helper, no a mano",
      _src_conn.count("espera = _backoff(intento)") == 2,
      "-> %d" % _src_conn.count("espera = _backoff(intento)"))
check("gemini_conn sigue sin leer el entorno directamente",
      "getenv" not in _src_conn)
check("y el 503 sigue nombrado igual en el log",
      "Error 503 detectado" in _src_conn)


# ==========================================================================
_linea("8) PRE-FILTRO: TECHO, CONTRATO MARCO Y BEST VALUE")

check("el techo por defecto es 250.000", sc.tope_compra() == 250000.0,
      "-> %r" % sc.tope_compra())
check("250.000 exacto queda DENTRO", not (250000 > sc.tope_compra()))
check("250.001 queda FUERA", 250001 > sc.tope_compra())
check("350.000 queda FUERA", 350000 > sc.tope_compra())

with _entorno(env={"MAX_SAP_AMOUNT": "150000"}):
    check("con override el techo baja en caliente",
          sc.tope_compra() == 150000.0, "-> %r" % sc.tope_compra())
    check("... y 160.000 ya queda fuera", 160000 > sc.tope_compra())
    check("el escaner lee ese techo, no un literal",
          "tope_vivo = strategy_config.tope_compra()" in _src_scan)

check("IDIQ por noticeType se rechaza",
      sc.rechazo_estructura({"noticeType": "IDIQ"}) != "",
      "-> %r" % sc.rechazo_estructura({"noticeType": "IDIQ"}))
check("BPA por noticeType se rechaza",
      sc.rechazo_estructura({"noticeType": "BPA"}) != "",
      "-> %r" % sc.rechazo_estructura({"noticeType": "BPA"}))
check("Multiple Award por noticeType se rechaza",
      sc.rechazo_estructura({"noticeType": "Multiple Award"}) != "")
check("Requirements por noticeType se rechaza (como tipo de aviso)",
      sc.rechazo_estructura({"noticeType": "Requirements"}) != "")
check("Best Value Trade-Off por evaluationMethod se rechaza",
      sc.rechazo_estructura(
          {"evaluationMethod": "Best Value Trade-Off"}) != "",
      "-> %r" % sc.rechazo_estructura(
          {"evaluationMethod": "Best Value Trade-Off"}))
check("... aunque venga solo como Trade-Off",
      sc.rechazo_estructura({"evaluationMethod": "Trade-Off"}) != "")
check("MULTIPLE AWARD en la descripcion se rechaza",
      sc.rechazo_estructura(
          {}, "Award is a MULTIPLE AWARD delivery vehicle.") != "")
check("ITAR en la descripcion se rechaza (alta friccion)",
      sc.rechazo_estructura({}, "Subject to ITAR controls.") != "")
check("FIRST ARTICLE en la descripcion se rechaza",
      sc.rechazo_estructura({}, "First Article Testing required.") != "")

check("REQUIREMENTS en texto libre NO descarta (mataria avisos legitimos)",
      sc.rechazo_estructura(
          {}, "The Government requirements are listed below.") == "",
      "-> %r" % sc.rechazo_estructura(
          {}, "The Government requirements are listed below."))
check("el titulo NO se barre: un titulo real con IDIQ sigue pasando "
      "(test_cots.py:126)",
      sc.rechazo_estructura(
          {"title": "6640 - WSNC IDIQ Respiratory Fit Testing Equipment, "
                    "Supplies, and Annual Calib"}, "") == "",
      "-> %r" % sc.rechazo_estructura(
          {"title": "6640 - WSNC IDIQ Respiratory Fit Testing Equipment"}, ""))
check("un aviso de producto limpio pasa",
      sc.rechazo_estructura({"noticeType": "Solicitation"},
                            "Laptops, commercial grade, COTS.") == "")
check("nunca lanza con datos rotos",
      sc.rechazo_estructura(None, None) == ""
      and sc.rechazo_estructura("texto", 123) == ""
      and sc.rechazo_estructura({"noticeType": object()}, "") == "")

check("el escaner aplica el pre-filtro ANTES de gastar Gemini",
      "strategy_config.rechazo_estructura(opp, desc)" in _src_scan)
check("... con contador propio",
      "descartados_estructura" in _src_scan)
check("... con desglose por motivo en el log",
      "_estructura_por_motivo" in _src_scan)
check("... y con su tramo en el embudo",
      '"estructura"' in _src_scan)


# ==========================================================================
_linea("9) GANANCIA NETA: MENOS DE 8.000 FUERA, 8.000 O MAS DENTRO")

check("7.999 queda bloqueado",
      "por debajo de $8000" in hr.motivo_bloqueo(
          _ficha(ganancia_neta_usd=7999.0)),
      "-> %r" % hr.motivo_bloqueo(_ficha(ganancia_neta_usd=7999.0)))
check("y el motivo sigue agrupandose en el rubro de siempre",
      scanner._clave_hard_reject(
          "ganancia neta $7999.00 por debajo de $8000")
      == "ganancia neta por debajo del minimo",
      "-> %r" % scanner._clave_hard_reject(
          "ganancia neta $7999.00 por debajo de $8000"))
check("8.000 exacto PASA", hr.motivo_bloqueo(
    _ficha(ganancia_neta_usd=8000.0)) == "",
    "-> %r" % hr.motivo_bloqueo(_ficha(ganancia_neta_usd=8000.0)))
check("9.000 PASA", hr.motivo_bloqueo(
    _ficha(ganancia_neta_usd=9000.0)) == "",
    "-> %r" % hr.motivo_bloqueo(_ficha(ganancia_neta_usd=9000.0)))
check("el bloqueo duro sigue sin poder lanzar",
      isinstance(hr.motivo_bloqueo(None), str))
check("... ni con una ficha rota",
      isinstance(hr.motivo_bloqueo({"ganancia_neta_usd": "x"}), str))

with _entorno(env={"MIN_NET_PROFIT": "12000"}):
    check("con override el piso sube en caliente",
          "por debajo de $12000" in hr.motivo_bloqueo(
              _ficha(ganancia_neta_usd=9000.0)),
          "-> %r" % hr.motivo_bloqueo(_ficha(ganancia_neta_usd=9000.0)))
    check("... y 13.000 ya pasa",
          hr.motivo_bloqueo(_ficha(ganancia_neta_usd=13000.0)) == "",
          "-> %r" % hr.motivo_bloqueo(_ficha(ganancia_neta_usd=13000.0)))
    check("... manteniendo el tipo int en el mensaje",
          "$12000.0" not in hr.motivo_bloqueo(
              _ficha(ganancia_neta_usd=9000.0)),
          "-> %r" % hr.motivo_bloqueo(_ficha(ganancia_neta_usd=9000.0)))

check("y al salir el umbral vuelve a 8.000",
      config.HARD_REJECT_MIN_GANANCIA == 8000,
      "-> %r" % config.HARD_REJECT_MIN_GANANCIA)


# ==========================================================================
_linea("10) LOS PARAMETROS VIGENTES VIAJAN EN EL PROMPT")

_FICHA = {"title": "T", "solicitationNumber": "N1"}
_p = ga._construir_prompt(_FICHA, "desc", "USA")
_ANTES = "Eres Kyomoto, analista senior de abastecimiento del gobierno de EE.UU."

check("el prompt sigue empezando igual que siempre (test_pdf_fetcher:613)",
      _p.startswith(_ANTES), "-> %r" % _p[:60])
check("trae el bloque de parametros vigentes",
      "PARAMETROS OPERATIVOS VIGENTES" in _p)
check("trae el techo de compra", "USD 250,000" in _p)
check("trae la ganancia neta minima", "USD 8,000" in _p)
check("trae el factoring", "3.50%" in _p)
check("trae el intervalo entre llamadas", "8s" in _p)
check("trae las listas de exclusion",
      "IDIQ" in _p and "MULTIPLE AWARD" in _p and "MULTI-PLANOS" in _p
      and "FIRST ARTICLE" in _p)
check("dice que el corte lo aplica el codigo, no el modelo",
      "los aplica el CODIGO" in _p)
check("y que el calculo financiero sigue en Python",
      "se hacen en Python" in _p)

with _entorno(env={"MAX_SAP_AMOUNT": "150000", "MIN_NET_PROFIT": "9000",
                   "FACTORING_RATE": "0.04",
                   "GEMINI_INTERVAL_SECONDS": "5"}):
    _p2 = ga._construir_prompt(_FICHA, "desc", "USA")
    check("con override el prompt muestra el techo vivo",
          "USD 150,000" in _p2, "-> bloque: %r"
          % _p2[_p2.find("PARAMETROS"):_p2.find("PARAMETROS") + 220])
    check("... la ganancia minima viva", "USD 9,000" in _p2)
    check("... el factoring vivo", "4.00%" in _p2)
    check("... y el intervalo vivo", "5s" in _p2)
    check("sin dejar de empezar por Eres Kyomoto",
          _p2.startswith(_ANTES), "-> %r" % _p2[:60])

check("y al salir el prompt vuelve al de siempre",
      "USD 250,000" in ga._construir_prompt(_FICHA, "desc", "USA"))


# ==========================================================================
_linea("11) INTANGIBLES: NADA DE LO OTRO SE MOVIO")

for _clave, _valor in _FOTO.items():
    if _clave == "GEMINI_MODELES_ALTERNATIVOS":
        check(f"config.{_clave} sigue igual",
              list(getattr(config, _clave)) == _valor,
              "-> %r" % getattr(config, _clave))
    else:
        check(f"config.{_clave} sigue igual",
              getattr(config, _clave) == _valor,
              "-> %r" % getattr(config, _clave))

check("no se ha quedado ninguna variable de entorno colgada",
      not any(k in os.environ for k in _CLAVES),
      "-> %r" % [k for k in _CLAVES if k in os.environ])
check("ni la ruta del fichero de parametros",
      "KYOMOTO_STRATEGY_JSON" not in os.environ)
check("los defaults documentados siguen intactos",
      sc.DEFAULTS == {"MAX_SAP_AMOUNT": 250000.0,
                      "MIN_NET_PROFIT": 8000.0,
                      "FACTORING_RATE": 0.035,
                      "GEMINI_INTERVAL_SECONDS": 8.0},
      "-> %r" % sc.DEFAULTS)

# strategy_config.py no esta en la lista de test_limpieza.MODULOS, asi que
# el chequeo de definiciones duplicadas no lo cubre: se hace aqui.
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "strategy_config.py"), encoding="utf-8") as _fh:
    _arbol_sc = ast.parse(_fh.read())
_nombres_sc = [n.name for n in ast.walk(_arbol_sc)
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
check("strategy_config.py no define ninguna funcion dos veces",
      len(_nombres_sc) == len(set(_nombres_sc)),
      "-> %r" % sorted({n for n in _nombres_sc if _nombres_sc.count(n) > 1}))

print()
print("=" * 76)
if FALLA:
    print("RESULTADO: %d fallo(s)" % FALLA)
    sys.exit(1)
print("RESULTADO: parametros vivos, cliente resiliente, pre-filtro y "
      "margen en verde")
print("=" * 76)
