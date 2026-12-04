# -*- coding: utf-8 -*-
"""
test_fase18.py - Modelos incompatibles y diagnostico de cuota diaria.

Dos correcciones acotadas sobre v5.3.0 (3f5d4b4), sin tocar nada mas:

 1) UN 400/404 ES DEL MODELO, NO DEL SERVICIO
      - se marca como no apto en TODAS las entradas (llamar() no lo hacia);
      - un fallo que es solo de modelos NO suma en el cortacircuitos de IA,
        que es el que acababa armado con Google viva y el cierre diciendo
        "es un fallo de la API de Gemini".

 2) "CUOTA DIARIA AGOTADA" SE RESERVA PARA CUANDO LO ES
      - un unico 429 puntual ya no etiqueta todo el ciclo: hace falta que
        TODOS los modelos que contestaron hayan quedado en 429 diario;
      - si alguno quedo en 503, en 400/404 o en 429 de ritmo, la causa que
        sale es CAUSA_CUOTA_MODELO y el veredicto nombra el fallo que mando.

LO QUE NO SE TOCA: el perfil ideal ~$100k, las reglas financieras, el
esquema SQLite y el servidor. La seccion 5 los comprueba.

Se corre con `python test_fase18.py` y tambien con pytest.
"""
import io
import os
import sys
import tempfile
from contextlib import contextmanager

DB = os.path.join(tempfile.gettempdir(), "kyo_test_fase18.db")
for _s in ("", "-wal", "-shm"):
    try:
        os.remove(DB + _s)
    except OSError:
        pass

os.environ["DB_PATH"] = DB
os.environ.setdefault("DRY_RUN", "1")
os.environ.setdefault("PRECIOS_HISTORICOS", "0")
os.environ.setdefault("PLIEGO_LARGO_EN_ANALISIS", "0")
os.environ.setdefault("SAM_API_KEY", "SAM-de-prueba")
os.environ.setdefault("GEMINI_API_KEY", "x")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123:FAKE")
os.environ.setdefault("TELEGRAM_CHAT_ID", "1")
# Sin esto el analisis falso duerme 8 s por llamada y la suite se cuelga.
os.environ["GEMINI_PAUSA_SEG"] = "0"

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config          # noqa: E402
import gemini_analyzer as ga   # noqa: E402
import gemini_conn as gc       # noqa: E402
import quota                   # noqa: E402
import scanner                 # noqa: E402
import store                   # noqa: E402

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


# Mismos textos que test_fase16: los reconoce es_limite_por_minuto_texto y
# clasificar, que son las dos piezas que deciden si un 429 es de ritmo o de
# tope diario.
ERR_503 = ("503 UNAVAILABLE. {'error': {'code': 503, 'message': "
           "'This model is currently experiencing high demand.', "
           "'status': 'UNAVAILABLE'}}")
ERR_400 = ("400 INVALID_ARGUMENT. {'error': {'code': 400, 'message': "
           "'Request contains an invalid argument.', "
           "'status': 'INVALID_ARGUMENT'}}")
ERR_404 = ("404 NOT_FOUND. {'error': {'code': 404, 'message': "
           "'models/gemini-3.6-flash-lite is not found for API version "
           "v1beta', 'status': 'NOT_FOUND'}}")
ERR_429_DIARIO = ("429 RESOURCE_EXHAUSTED. {'error': {'code': 429, 'message': "
                  "'You exceeded your current quota. * Quota exceeded for "
                  "metric: generativelanguage.googleapis.com/"
                  "generate_content_free_tier_requests, limit: 20, model: "
                  "gemini-3.8-flash'}}")
ERR_429_RITMO = ("429 RESOURCE_EXHAUSTED. {'error': {'code': 429, 'message': "
                 "'Quota exceeded for metric: generativelanguage.googleapis."
                 "com/generate_content_free_tier_requests, limit "
                 "GenerateContentRequestsPerMinute and limit "
                 "GenerateContentRequestsPerMinute of project X'}}")


def _ev(*pares):
    """(clase, modelo, texto) en el orden dado -> lista de eventos."""
    return [{"clase": c, "modelo": m, "texto": t, "intento": 1}
            for c, m, t in pares]


# ==========================================================================
_linea("1) LA CUOTA DIARIA SE DECLARA SOLO CUANDO ES DE TODOS LOS MODELOS")

_todos_dia = _ev(*[("429", "m%d" % i, ERR_429_DIARIO) for i in range(3)])
check("Tres modelos en 429 diario si es cuota diaria",
      gc.cuota_diaria_confirmada(_todos_dia) is True)
check("Sin eventos no se puede afirmar nada (y no se corta)",
      gc.cuota_diaria_confirmada([]) is False)
check("Un solo 503 ya no es cuota diaria",
      gc.cuota_diaria_confirmada(_ev(("503", "m1", ERR_503))) is False)

_uno_dia_dos_503 = _ev(("429", "m1", ERR_429_DIARIO),
                       ("503", "m2", ERR_503),
                       ("503", "m3", ERR_503))
check("El caso del encargo: un 429 diario y el resto saturado, NO confirmado",
      gc.cuota_diaria_confirmada(_uno_dia_dos_503) is False)

check("Un 429 diario con otro de ritmo tampoco confirma",
      gc.cuota_diaria_confirmada(
          _ev(("429", "m1", ERR_429_DIARIO),
              ("429", "m2", ERR_429_RITMO))) is False)
check("Un 429 diario con un 400 tampoco confirma",
      gc.cuota_diaria_confirmada(
          _ev(("429", "m1", ERR_429_DIARIO),
              ("400", "m2", ERR_400))) is False)
check("Cuenta el ULTIMO evento de cada modelo: 503 y luego 429 diario, si",
      gc.cuota_diaria_confirmada(
          _ev(("503", "m1", ERR_503),
              ("429", "m1", ERR_429_DIARIO),
              ("429", "m2", ERR_429_DIARIO))) is True)
check("Y el reves (429 diario y luego 503) no",
      gc.cuota_diaria_confirmada(
          _ev(("429", "m1", ERR_429_DIARIO),
              ("503", "m1", ERR_503))) is False)

print()
print("  Eso cambia la CAUSA que viaja en la excepcion:")

_casos = [
    ("Todo 429 diario", _todos_dia, [gc.CAUSA_CUOTA_DIARIA]),
    ("Un 429 diario + dos 503", _uno_dia_dos_503,
     [gc.CAUSA_SATURACION, gc.CAUSA_CUOTA_MODELO]),
    ("Un 429 diario + uno de ritmo",
     _ev(("429", "m1", ERR_429_DIARIO), ("429", "m2", ERR_429_RITMO)),
     [gc.CAUSA_CUOTA_MODELO, gc.CAUSA_RITMO]),
    ("Solo 429 diario de un modelo", _ev(("429", "m1", ERR_429_DIARIO)),
     [gc.CAUSA_CUOTA_DIARIA]),
    ("Sin ni un 429 diario",
     _ev(("400", "m1", ERR_400), ("503", "m2", ERR_503),
         ("429", "m2", ERR_429_RITMO), ("404", "m3", ERR_404)),
     None),
]
for nombre, evs, esperado in _casos:
    got = gc.causas_de_eventos(evs)
    print("    %-30s -> %s" % (nombre, got))
    if esperado is None:
        check("      %s sin cuota diaria" % nombre,
              gc.CAUSA_CUOTA_DIARIA not in got
              and gc.CAUSA_CUOTA_MODELO not in got, "-> %r" % (got,))
    else:
        check("      %s" % nombre, got == esperado, "-> %r" % (got,))

check("El 429 diario de UN modelo ya NO es cuota diaria",
      gc.CAUSA_CUOTA_DIARIA not in gc.causas_de_eventos(_uno_dia_dos_503))
check("Y si lo es, es la que MANDA (peso 0)",
      gc.causas_de_eventos(_todos_dia) == [gc.CAUSA_CUOTA_DIARIA])

print()
print("  Y es_cuota_diaria, que es la unica condicion con permiso para")
print("  abandonar el lote:")
_cadena_mala = gc.ErrorDeCadena("x", _uno_dia_dos_503, None)
_cadena_buena = gc.ErrorDeCadena("x", _todos_dia, None)
check("Con 503 de por medio devuelve False",
      gc.es_cuota_diaria(_cadena_mala) is False)
check("Con todos en 429 diario devuelve True",
      gc.es_cuota_diaria(_cadena_buena) is True)
check("causa_de_cadena nombra la saturacion, no la cuota",
      gc.causa_de_cadena(_cadena_mala) == gc.CAUSA_SATURACION,
      "-> %r" % gc.causa_de_cadena(_cadena_mala))


# ==========================================================================
_linea("2) LA CAUSA NUEVA TIENE ETIQUETA, PESO, PARRAFO Y DESGLOSE")

check("Existe y tiene etiqueta propia",
      bool(gc.ETIQUETA_CAUSA.get(gc.CAUSA_CUOTA_MODELO)),
      "-> %r" % gc.ETIQUETA_CAUSA.get(gc.CAUSA_CUOTA_MODELO))
check("La etiqueta no promete medianoche",
      "00:00" not in gc.ETIQUETA_CAUSA.get(gc.CAUSA_CUOTA_MODELO, ""))

orden = gc._PESO_CAUSA
check("Cuota diaria sigue siendo la unica que corta (peso 0)",
      orden[gc.CAUSA_CUOTA_DIARIA] == 0)
check("Saturacion manda sobre la cuota parcial de un modelo",
      orden[gc.CAUSA_SATURACION] < orden[gc.CAUSA_CUOTA_MODELO],
      "-> %r" % orden)
check("La cuota parcial manda sobre el ritmo",
      orden[gc.CAUSA_CUOTA_MODELO] < orden[gc.CAUSA_RITMO], "-> %r" % orden)
check("Y el orden de siempre entre el resto se conserva",
      orden[gc.CAUSA_RITMO] < orden[gc.CAUSA_MODELOS_INVALIDOS]
      < orden[gc.CAUSA_CORTOCIRCUITO]
      < orden[gc.CAUSA_DESCONOCIDA], "-> %r" % orden)

check("scanner la cuenta en su orden de desglose",
      gc.CAUSA_CUOTA_MODELO in scanner._ORDEN_CAUSAS
      and scanner._ORDEN_CAUSAS.index(gc.CAUSA_CUOTA_MODELO)
      == scanner._ORDEN_CAUSAS.index(gc.CAUSA_SATURACION) + 1,
      "-> %r" % (scanner._ORDEN_CAUSAS,))
check("scanner la sabe leer detras de un conteo",
      "429" in scanner._ETIQUETA_CONTADA.get(gc.CAUSA_CUOTA_MODELO, ""),
      "-> %r" % scanner._ETIQUETA_CONTADA.get(gc.CAUSA_CUOTA_MODELO))

_desglose = scanner.texto_de_causas(
    {gc.CAUSA_SATURACION: 3, gc.CAUSA_CUOTA_MODELO: 1}, None)
print("  Desglose: %s" % _desglose)
check("Nombra la saturacion primero", "3 por saturacion temporal (503)"
      in _desglose, "-> %r" % _desglose)
check("Y la cuota parcial aparte, diciendo que los demas estan en pie",
      "por cuota diaria de UN modelo" in _desglose, "-> %r" % _desglose)
check("El desglose de la Fase 16 sigue igual",
      scanner.texto_de_causas({gc.CAUSA_SATURACION: 3,
                               gc.CAUSA_MODELOS_INVALIDOS: 1}, None)
      == "3 por saturacion temporal (503); "
         "1 por modelo incompatible (400/404)",
      "-> %r" % scanner.texto_de_causas(
          {gc.CAUSA_SATURACION: 3, gc.CAUSA_MODELOS_INVALIDOS: 1}, None))

_parrafo_nuevo = ga._parrafo_de_causa([gc.CAUSA_CUOTA_MODELO])
_parrafo_viejo = ga._parrafo_de_causa([gc.CAUSA_CUOTA_DIARIA])
print("  [cuota_modelo] %s" % _parrafo_nuevo.split(".")[0])
check("El parrafo nuevo tambien dice que no se pierde nada",
      "no se pierde" in _parrafo_nuevo, "-> %r" % _parrafo_nuevo)
check("Y NO promete reinicio a medianoche, que es el punto",
      "00:00" not in _parrafo_nuevo, "-> %r" % _parrafo_nuevo)
check("El de cuota diaria de verdad sigue prometiendo 00:00",
      "00:00" in _parrafo_viejo, "-> %r" % _parrafo_viejo)
check("Etiqueta del bloque 429 distingue los dos casos",
      ga._etiqueta_bloque_429([gc.CAUSA_CUOTA_MODELO])
      == "Cuota de UN modelo (429)",
      "-> %r" % ga._etiqueta_bloque_429([gc.CAUSA_CUOTA_MODELO]))
check("Y la de la Fase 16 no se mueve",
      ga._etiqueta_bloque_429([gc.CAUSA_CUOTA_DIARIA]) == "Sin cuota (429)"
      and ga._etiqueta_bloque_429([gc.CAUSA_RITMO])
      == "Tope de ritmo (429)")


# ==========================================================================
_linea("3) LLAMAR() TAMBIEN MARCA EL MODELO 400/404")

_probados: list[str] = []
_orig_llamar_una_vez = gc._llamar_una_vez


def _guion_malo(genai, types, modelo, prompt, timeout_ms, **cfg):
    _probados.append(modelo)
    if modelo == "malo":
        raise RuntimeError(ERR_404)
    return '{"ok": true}'


gc.limpiar_modelos_invalidos()
gc.limpiar_cache_modelos()
gc._llamar_una_vez = _guion_malo
try:
    _probados.clear()
    _t, _m = gc.llamar("p", "W18", modelo="malo", respaldo="bueno",
                       cadena=["malo", "bueno"], max_intentos=1,
                       dormir=lambda s: None)
    check("La primera llamada pruebo los dos", _probados == ["malo", "bueno"],
          "-> %r" % (_probados,))
    check("... y devolvio el bueno", _m == "bueno", "-> %r" % _m)
    check("El 404 dejo el modelo marcado como no apto",
          "malo" in gc.modelos_invalidos(),
          "-> %r" % gc.modelos_invalidos())
    check("Y el bueno NO", "bueno" not in gc.modelos_invalidos(),
          "-> %r" % gc.modelos_invalidos())

    _probados.clear()
    try:
        gc.llamar("p", "W18", modelo="malo", respaldo="bueno",
                  cadena=["malo", "bueno"], max_intentos=1,
                  dormir=lambda s: None)
    except Exception:
        pass
    check("En la siguiente cadena NO se gasta ni una peticion en el marcado",
          _probados == ["bueno"], "-> %r" % (_probados,))
finally:
    gc._llamar_una_vez = _orig_llamar_una_vez
    gc.limpiar_modelos_invalidos()
    gc.limpiar_cache_modelos()


# ==========================================================================
_linea("4) UN FALLO SOLO DE MODELOS NO ALIMENTA EL CORTACIRCUITOS")

check("scanner sabe distinguirlo",
      scanner.es_fallo_de_servicio([gc.CAUSA_MODELOS_INVALIDOS]) is False)
check("Solo 404 cuenta igual que 400",
      scanner.es_fallo_de_servicio([gc.CAUSA_MODELOS_INVALIDOS] * 4) is False)
check("Con un 503 de por medio SI es fallo de servicio",
      scanner.es_fallo_de_servicio(
          [gc.CAUSA_SATURACION, gc.CAUSA_MODELOS_INVALIDOS]) is True)
check("Con un 429 de por medio SI",
      scanner.es_fallo_de_servicio(
          [gc.CAUSA_CUOTA_MODELO, gc.CAUSA_MODELOS_INVALIDOS]) is True)
check("El cortacircuito de otro aviso SI",
      scanner.es_fallo_de_servicio([gc.CAUSA_CORTOCIRCUITO]) is True)
check("Sin causa declarada se asume servicio (lo conservador)",
      scanner.es_fallo_de_servicio([]) is True)


# --- Integracion: escanear() con la red y Gemini falsos -------------------
def _titulo(i):
    return ("PARTS KIT,SECTOR %d physical goods replacement "
            "equipment assembly" % i)


def _aviso(i):
    return {
        "noticeId": "nid%03d" % i,
        "title": _titulo(i),
        "naicsCode": "332999",
        "typeOfSetAside": "",
        "postedDate": "2026-11-01",
        "description": (
            "<p>Adquisicion de %d KIT para %s. "
            "Requiere entrega fisica en base. "
            "Not to exceed USD %s.00.</p>"
            % (20 + i, _titulo(0), format(40_000 + i * 500, ","))
        ),
    }


def _barrer(*a, **k):
    return (_aviso(i) for i in range(30))


def _bajar(candidatos):
    return {
        o["noticeId"]: ("Adquisicion de 40 KIT para %s con entrega fisica "
                        "directa. Not to exceed USD 40,000.00. "
                        "Se requiere distribuidor con stock en USA."
                        % _titulo(0))
        for o in candidatos
    }


def _analizar_con(causas):
    def _falso(opp, desc, lugar, continuar=None, degradado=False,
               puntos=None):
        raise ga.GeminiError("falso fallo de Gemini",
                             causa=causas[0], causas=list(causas))
    return _falso


@contextmanager
def _red_falsa(analizar):
    orig = (scanner.sam_api.barrer, scanner._bajar_descripciones,
            scanner.gemini_analyzer.analizar)
    scanner.sam_api.barrer = _barrer
    scanner._bajar_descripciones = _bajar
    scanner.gemini_analyzer.analizar = analizar
    try:
        yield
    finally:
        (scanner.sam_api.barrer, scanner._bajar_descripciones,
         scanner.gemini_analyzer.analizar) = orig


@contextmanager
def _base_propia():
    anterior = config.DB_PATH
    config.DB_PATH = DB
    for suf in ("", "-wal", "-shm"):
        try:
            os.remove(DB + suf)
        except OSError:
            pass
    try:
        store.init_db()
        quota.init()
        yield
    finally:
        config.DB_PATH = anterior


with _base_propia(), _red_falsa(
        _analizar_con([gc.CAUSA_MODELOS_INVALIDOS])):
    _res_modelos = scanner.escanear("1")

print("  Racha tras un barrido que solo fallo por 400/404: %s"
      % _res_modelos["ia_estado"])
check("NO suma la racha del cortacircuitos",
      _res_modelos["ia_estado"].get("consecutivos") == 0,
      "-> %r" % _res_modelos["ia_estado"])
check("... ni arma la pausa, que es lo que decia 'la API esta cayendo'",
      _res_modelos["ia_estado"].get("activa") is False,
      "-> %r" % _res_modelos["ia_estado"])
check("Pero el fallo SI se reporta (no se esconde)",
      bool(_res_modelos["errores"]), "-> %r" % _res_modelos["errores"])
check("Y dice que NO hubo cuota diaria",
      any("NO hubo cuota diaria" in e for e in _res_modelos["errores"]),
      "-> %r" % _res_modelos["errores"])
check("El veredicto nombra el fallo que mando",
      any("fallo dominante" in e and "400/404" in e
          for e in _res_modelos["errores"]),
      "-> %r" % _res_modelos["errores"])
check("Y no se encendio el corte por cuota",
      _res_modelos.get("gemini_cuota_diaria") is False,
      "-> %r" % _res_modelos.get("gemini_cuota_diaria"))

with _base_propia(), _red_falsa(_analizar_con([gc.CAUSA_SATURACION])):
    _res_503 = scanner.escanear("1")

print("  Racha tras un barrido con 503 de verdad: %s"
      % _res_503["ia_estado"])
check("Un fallo de servicio SI suma la racha",
      _res_503["ia_estado"].get("consecutivos") == 1,
      "-> %r" % _res_503["ia_estado"])
check("Y el veredicto nombra la saturacion",
      any("saturacion temporal (503)" in e
          for e in _res_503["errores"]),
      "-> %r" % _res_503["errores"])
check("Que tampoco es cuota diaria",
      _res_503.get("gemini_cuota_diaria") is False,
      "-> %r" % _res_503.get("gemini_cuota_diaria"))

with _base_propia(), _red_falsa(
        _analizar_con([gc.CAUSA_SATURACION, gc.CAUSA_MODELOS_INVALIDOS])):
    _res_mixed = scanner.escanear("1")
check("Mezcla de 503 y 400/404: cuenta como servicio (un 503 basta)",
      _res_mixed["ia_estado"].get("consecutivos") == 1,
      "-> %r" % _res_mixed["ia_estado"])


# ==========================================================================
_linea("5) INTANGIBLES: NADA DE LO OTRO SE MOVIO")

_src_scanner = io.open(scanner.__file__, encoding="utf-8").read()
_src_conn = io.open(gc.__file__, encoding="utf-8").read()

check("El escaner sigue decidiendo por la causa de gemini_conn",
      "gemini_conn.CAUSA_CUOTA_DIARIA in causas" in _src_scanner)
check("Y sigue ensenando el presupuesto local en el aviso de corte",
      "presupuesto_local()" in _src_scanner)
check("El corte sigue yendo por el contador confirmado",
      "quota.ia_registrar(exitos_ia, fallos_servicio)" in _src_scanner)
check("La constante de la Fase 16 conserva su valor",
      gc.CAUSA_CUOTA_DIARIA == "cuota_diaria")
check("Y su comentario de 'el unico que corta el barrido'",
      "el unico que corta el barrido" in _src_conn)
check("causas_de_eventos solo declara cuota diaria confirmada",
      "cuota_diaria_confirmada(eventos)" in _src_conn)
check("El escaner sigue sin decidir por la subcadena '429'",
      'if "429" in texto' not in _src_scanner)

# Reglas financieras y de puntuaje, leidas de config tal como estan.
check("Margen neto minimo 12%", config.MARGEN_NETO_MIN == 0.12,
      "-> %r" % config.MARGEN_NETO_MIN)
check("Tope USD 250.000", config.TOPE_USD == 250000.0,
      "-> %r" % config.TOPE_USD)
check("Piso USD 5.000", config.MIN_USD == 5000.0,
      "-> %r" % config.MIN_USD)
check("PUNTAJE_MINIMO sigue en 6", config.PUNTAJE_MINIMO == 6,
      "-> %r" % config.PUNTAJE_MINIMO)
check("PUNTAJE_MINIMO_SIN_PRESUPUESTO sigue en 12",
      config.PUNTAJE_MINIMO_SIN_PRESUPUESTO == 12,
      "-> %r" % config.PUNTAJE_MINIMO_SIN_PRESUPUESTO)
check("MAX_NOTIFICACIONES sigue en 10", config.MAX_NOTIFICACIONES == 10,
      "-> %r" % config.MAX_NOTIFICACIONES)
check("Presupuesto diario de Gemini sigue en 20",
      config.PRESUPUESTO_GEMINI_DIARIO == 20,
      "-> %r" % config.PRESUPUESTO_GEMINI_DIARIO)
check("Perfil ideal sigue en los 100k",
      config.PERFIL_VALOR_MIN == 80000.0
      and config.PERFIL_VALOR_OBJETIVO == 100000.0,
      "-> %r/%r" % (config.PERFIL_VALOR_MIN, config.PERFIL_VALOR_OBJETIVO))

check("El filtro duro sigue en su sitio",
      callable(getattr(scanner, "filtrar_notificables", None)))
check("Y el desglose del embudo tambien",
      callable(getattr(scanner, "desglose_embudo", None)))
check("ia_registrar sigue con la misma firma",
      callable(getattr(quota, "ia_registrar", None)))

print()
print("=" * 74)
if FALLA:
    print("RESULTADO: %d fallo(s)" % FALLA)
    sys.exit(1)
print("RESULTADO: modelos incompatibles y cuota diaria bien diagnosticados")
print("=" * 74)
