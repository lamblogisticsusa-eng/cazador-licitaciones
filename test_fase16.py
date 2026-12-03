"""
test_fase16.py - Un 503 o un modelo inexistente NO es cuota agotada.

LO QUE SE VIO EN EL ESCANEO REAL DEL 3-dec-2026

    Google corto la cuota a mitad del barrido
    ... 17 de 120 llamadas gastadas ...

El aviso era falso. La decision se tomaba buscando la subcadena "429" en el
MENSAJE de usuario, y ese mensaje imprimia "Sin cuota (429): ninguno" aunque
no hubiera ni un solo 429: el desglose real mezclaba modelos que devolvian
400/404 (no existen para esta cuenta), 503 de saturacion y 429 de ritmo.
Con mas de 100 llamadas de presupuesto sin gastar, el lote se abandonaba.

QUE SE COMPRUEBA
  1) La causa se calcula desde la EVIDENCIA (los eventos), no del texto
  2) 400/404 -> se descartan y el barrido sigue, sin gastar intentos de mas
  3) El sondeo models.list cachea la lista real y solo acepta generateContent
  4) 503 -> se reintenta rotando de modelo y sigue analizando
  5) 429 -> se distingue ritmo (transitorio) de diario (el unico que corta)
  6) El escaner solo corta con cuota diaria, y el aviso lleva el presupuesto
  7) El mensaje de Telegram dice lo que paso de verdad
"""
import io
import os
import sys
import tempfile
import time

DB = os.path.join(tempfile.gettempdir(), "kyo_test_fase16.db")
for s in ("", "-wal", "-shm"):
    try:
        os.remove(DB + s)
    except OSError:
        pass

os.environ["DB_PATH"] = DB
os.environ["DRY_RUN"] = "1"
os.environ["SAM_API_KEY"] = "SAM-de-prueba"
os.environ["TELEGRAM_BOT_TOKEN"] = "123:FAKE"
os.environ["TELEGRAM_CHAT_ID"] = "1"
os.environ["GEMINI_API_KEY"] = "x"
# Sin esperas reales: el backoff, la pausa diaria y la de ritmo se miden en
# milisegundos aqui. GEMINI_PAUSA_RITMO_SEG=0 apaga del todo la pausa nueva.
os.environ["GEMINI_ESPERA_BACKOFF_SEG"] = "0.05"
os.environ["GEMINI_PAUSA_SEG"] = "0.05"
os.environ["GEMINI_PAUSA_RITMO_SEG"] = "0"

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
import gemini_analyzer as ga
import gemini_conn as gc
import scanner

JSON_OK = ('{"viable": false, "motivo_descarte": "prueba", '
           '"producto": "x"}')

ERR_503 = ("503 UNAVAILABLE. {'error': {'code': 503, 'message': "
           "'This model is currently experiencing high demand.', "
           "'status': 'UNAVAILABLE'}}")
ERR_400 = ("400 INVALID_ARGUMENT. {'error': {'code': 400, 'message': "
           "'Request contains an invalid argument.', "
           "'status': 'INVALID_ARGUMENT'}}")
ERR_404 = ("404 NOT_FOUND. {'error': {'code': 404, 'message': "
           "'models/gemini-3.6-flash-lite is not found for API version "
           "v1beta', 'status': 'NOT_FOUND'}}")
# Diario: habla de tope del plan y de "limit: 20", sin una sola palabra de
# minutos. Es el 429 que SI corta el barrido.
ERR_429_DIARIO = ("429 RESOURCE_EXHAUSTED. {'error': {'code': 429, 'message': "
                  "'You exceeded your current quota. * Quota exceeded for "
                  "metric: generativelanguage.googleapis.com/"
                  "generate_content_free_tier_requests, limit: 20, model: "
                  "gemini-3.8-flash'}}")
# Ritmo: el nombre del limite pegado, con minutos dentro. Se cura esperando.
ERR_429_RITMO = ("429 RESOURCE_EXHAUSTED. {'error': {'code': 429, 'message': "
                 "'Quota exceeded for metric: generativelanguage.googleapis."
                 "com/generate_content_free_tier_requests, limit "
                 "GenerateContentRequestsPerMinute and limit "
                 "GenerateContentRequestsPerMinute of project X'}}")

principal = config.GEMINI_MODEL
alternos = [m for m in config.GEMINI_MODELES_ALTERNATIVOS if m]


class _R:
    def __init__(self, t):
        self.text = t


class _M:
    """Solo generate_content: como el del resto de suites. Sin `list`, que
    es lo que hace que el sondeo de modelos se retire en silencio."""

    def __init__(self, guion):
        self.guion = guion
        self.usados = []

    def generate_content(self, model=None, contents=None, config=None, **k):
        self.usados.append(model)
        fallo = self.guion.get(model)
        if fallo:
            raise Exception(fallo)
        return _R(JSON_OK)


class _C:
    def __init__(self, guion):
        self.models = _M(guion)


def _analizar(guion):
    """(resultado, error, modelos_usados) con un doble que falla por modelo."""
    cliente = _C(guion)
    original = ga._get_cliente
    ga._get_cliente = lambda: cliente
    o = {"noticeId": "x", "title": "T", "solicitationNumber": "S"}
    try:
        r = ga.analizar(o, "desc", "USA")
        return r, None, cliente.models.usados
    except ga.GeminiError as e:
        return None, e, cliente.models.usados
    finally:
        ga._get_cliente = original


def _reiniciar():
    """Estado limpio entre secciones: sin modelos marcados ni cache."""
    gc.limpiar_modelos_invalidos()
    gc.limpiar_cache_modelos()


_reiniciar()


print("=" * 74)
print("1) LA CAUSA SE CALCULA DESDE LA EVIDENCIA, NO DEL TEXTO DEL AVISO")
print("=" * 74)


def _ev(*clases_textos):
    return [{"clase": c, "modelo": "m", "texto": t, "intento": 1}
            for c, t in clases_textos]


_casos = [
    ("Solo 503", _ev(("503", ERR_503)), [gc.CAUSA_SATURACION]),
    ("Solo 400", _ev(("400", ERR_400)), [gc.CAUSA_MODELOS_INVALIDOS]),
    ("Solo 404", _ev(("404", ERR_404)), [gc.CAUSA_MODELOS_INVALIDOS]),
    ("429 de ritmo", _ev(("429", ERR_429_RITMO)), [gc.CAUSA_RITMO]),
    ("429 diario", _ev(("429", ERR_429_DIARIO)), [gc.CAUSA_CUOTA_DIARIA]),
]
for nombre, eventos, esperado in _casos:
    salidas = gc.causas_de_eventos(eventos)
    cadena_ev = gc.ErrorDeCadena("x", eventos, None)
    check("%s -> %s" % (nombre, esperado[0]), salidas == esperado,
          "-> %r" % (salidas,))
    check("  Y es_cuota_diaria coincide",
          gc.es_cuota_diaria(cadena_ev)
          == (esperado[0] == gc.CAUSA_CUOTA_DIARIA),
          "-> %r" % (salidas,))

# El caso real del 3-dec: 400 + 503 + 429 de ritmo, sin ni un 429 diario.
_mixto = _ev(("400", ERR_400), ("503", ERR_503),
             ("429", ERR_429_RITMO), ("404", ERR_404))
_mixtas = gc.causas_de_eventos(_mixto)
print("  Desglose del caso real (400+503+429ritmo+404): %r" % (_mixtas,))
check("Enumera las tres causas presentes",
      set(_mixtas) == {gc.CAUSA_MODELOS_INVALIDOS, gc.CAUSA_SATURACION,
                       gc.CAUSA_RITMO}, "-> %r" % (_mixtas,))
check("Y NO dice cuota diaria", gc.CAUSA_CUOTA_DIARIA not in _mixtas,
      "-> %r" % (_mixtas,))

# Un ErrorDeCadena de verdad, con el motivo del cortacircuito.
_cadena = gc.ErrorDeCadena("cortacircuito: otro aviso ya confirmo que se "
                           "acabo la cuota de Google", [], None)
check("El cortacircuito se reconoce por su motivo",
      gc.causa_de_cadena(_cadena) == gc.CAUSA_CORTOCIRCUITO,
      "-> %r" % gc.causa_de_cadena(_cadena))
_cadena_429 = gc.ErrorDeCadena("x", _ev(("429", ERR_429_DIARIO)), None)
check("es_cuota_diaria solo con el 429 diario",
      gc.es_cuota_diaria(_cadena_429) is True)
_cadena_503 = gc.ErrorDeCadena("x", _ev(("503", ERR_503)), None)
check("es_cuota_diaria es False con solo 503",
      gc.es_cuota_diaria(_cadena_503) is False)

print()
print("  Y la lista de modelos que quedan activa en esta configuracion:")
print("    principal : %s" % principal)
print("    alternos  : %s" % ", ".join(alternos))
print("    respaldo  : %s" % config.GEMINI_MODELO_RESPALDO)
check("Hay al menos tres alternos", len(alternos) >= 3, "-> %d" % len(alternos))
check("El principal no esta repetido en los alternos",
      principal not in alternos)


print()
print("=" * 74)
print("2) UN 400/404 DESCARTA EL MODELO Y NO CORTA EL BARRIDO")
print("=" * 74)
_reiniciar()

_todos = [principal] + alternos
_r, _err, _usados = _analizar({m: ERR_404 for m in _todos})
check("La cadena entera de 404 termina en GeminiError", _err is not None,
      "-> %r" % (_r,))
check("La causa es 'modelo invalido', no cuota",
      getattr(_err, "causa", None) == gc.CAUSA_MODELOS_INVALIDOS,
      "-> %r" % getattr(_err, "causa", None))
check("Y en NINGUN caso aparece cuota diaria",
      gc.CAUSA_CUOTA_DIARIA not in getattr(_err, "causas", []),
      "-> %r" % getattr(_err, "causas", None))
_cuerpo = str(_err)
check("El mensaje no promete reinicio a medianoche",
      "00:00" not in _cuerpo, "-> %r" % _cuerpo[:160])
check("El mensaje habla de 400/404 y de que no es la cuota",
      "400" in _cuerpo and "cuota" in _cuerpo.lower(),
      "-> %r" % _cuerpo[:200])
check("Cada modelo solo se intento dos veces",
      all(_usados.count(m) <= 2 for m in set(_usados)),
      "-> %r" % _usados)

print()
print("  Se marcan y se mandan al FONTO, nunca se borran de la cadena:")
gc.limpiar_modelos_invalidos()
gc.marcar_invalido("modelo-que-no-existe")
check("Queda registrado en el proceso",
      "modelo-que-no-existe" in gc.modelos_invalidos())
_cola = ["bueno-1", "bueno-2", "modelo-que-no-existe"]
gc.limpiar_cache_modelos()
_filtrada = gc.filtrar_cola(_cola, cliente=_C({}))
check("Se queda el mismo numero de modelos", len(_filtrada) == len(_cola),
      "-> %r" % (_filtrada,))
check("Y el marcado va DETRAS de los buenos",
      _filtrada[-1] == "modelo-que-no-existe", "-> %r" % (_filtrada,))
check("Los buenos conservan su orden",
      _filtrada[:2] == ["bueno-1", "bueno-2"], "-> %r" % (_filtrada,))
gc.marcar_invalido("bueno-1")
gc.marcar_invalido("bueno-2")
_filtrada = gc.filtrar_cola(_cola, cliente=_C({}))
check("Con TODO marcado se conserva la cadena original (nunca vacia)",
      _filtrada == _cola, "-> %r" % (_filtrada,))
gc.limpiar_modelos_invalidos()
check("limpiar_modelos_invalidos lo deja como estaba",
      gc.modelos_invalidos() == set())
_reiniciar()


print()
print("=" * 74)
print("3) EL SONDEO models.list GUARDA LA LISTA REAL EN MEMORIA")
print("=" * 74)


class _Mod:
    def __init__(self, name, acciones=None):
        self.name = name
        if acciones is not None:
            self.supported_actions = acciones


class _Listado:
    """Cliente doble con models.list(): es lo que el sondeo necesita."""

    def __init__(self, nombres, falla=False, solo_generate=True):
        self.llamadas = 0
        self._nombres = nombres
        self._falla = falla
        self._solo = solo_generate

        class _L:
            def __init__(self, exterior):
                self._ext = exterior

            def list(self):
                self._ext.llamadas += 1
                if self._ext._falla:
                    raise RuntimeError("503 UNAVAILABLE")
                out = []
                for n in self._ext._nombres:
                    acc = (["generateContent"] if self._ext._solo
                           else ["countTokens"])
                    out.append(_Mod(n, acc))
                return out

        self.models = _L(self)


class _SinListado:
    """El doble tipico de esta suite: solo generate_content."""

    def __init__(self):
        self.models = _M({})


gc.limpiar_cache_modelos()
_cliente_lista = _Listado(["models/gemini-3.6-flash", "models/gemini-3.5-flash-lite",
                          "models/gemini-3.8-flash", "models/gemini-flash-latest"])
_nombres = gc.modelos_validos(cliente=_cliente_lista)
print("  models.list() devolvio: %r" % (_nombres,))
check("Quita el prefijo 'models/'",
      _nombres == ["gemini-3.6-flash", "gemini-3.5-flash-lite",
                   "gemini-3.8-flash", "gemini-flash-latest"],
      "-> %r" % (_nombres,))
check("La primera llamada hizo el sondeo", _cliente_lista.llamadas == 1,
      "-> %d" % _cliente_lista.llamadas)
_nombres2 = gc.modelos_validos(cliente=_cliente_lista)
check("La segunda SALE DEL CACHE y no vuelve a llamar",
      _cliente_lista.llamadas == 1 and _nombres2 == _nombres,
      "-> llamadas=%d" % _cliente_lista.llamadas)

gc.limpiar_cache_modelos()
_solo_uno = _Listado(["models/gemini-3.6-flash"])
_filtrada = gc.filtrar_cola([principal, alternos[0], "gemini-que-no-existe"],
                            cliente=_solo_uno)
print("  filtrar_cola con la API diciendo que solo existe el principal:")
print("    -> %r" % (_filtrada,))
check("Se quedan solo los que la API reconoce", _filtrada == [principal],
      "-> %r" % (_filtrada,))

gc.limpiar_cache_modelos()
_sinsoporta = _Listado(["models/gemini-3.6-flash"], solo_generate=False)
_nombres_ns = gc.modelos_validos(cliente=_sinsoporta)
_filtrada = gc.filtrar_cola([principal, alternos[0]], cliente=_sinsoporta)
check("Un modelo sin generateContent no se acepta en la lista",
      _nombres_ns is None, "-> %r" % (_nombres_ns,))
check("Y al no haber NINGUNO util la cadena se conserva entera",
      _filtrada == [principal, alternos[0]], "-> %r" % (_filtrada,))

gc.limpiar_cache_modelos()
_nada = gc.filtrar_cola([principal, alternos[0]], cliente=_Listado([]))
check("Lista vacia => sin informacion => cadena original",
      _nada == [principal, alternos[0]], "-> %r" % (_nada,))

gc.limpiar_cache_modelos()
_roto = gc.modelos_validos(cliente=_Listado(["models/x"], falla=True))
check("Si el sondeo falla devuelve None (se sigue como estaba)", _roto is None,
      "-> %r" % (_roto,))
_filtrada = gc.filtrar_cola([principal, alternos[0]],
                            cliente=_Listado(["models/x"], falla=True))
check("Y la cadena no se toca",
      _filtrada == [principal, alternos[0]], "-> %r" % (_filtrada,))

gc.limpiar_cache_modelos()
check("Un doble sin models.list no revienta y no filtra",
      gc.modelos_validos(cliente=_SinListado()) is None)

gc.limpiar_cache_modelos()
_viejo = config.GEMINI_SONDEAR_MODELOS
try:
    config.GEMINI_SONDEAR_MODELOS = False
    check("GEMINI_SONDEAR_MODELOS=0 apaga el sondeo",
          gc.modelos_validos(cliente=_Listado(["models/gemini-3.6-flash"]))
          is None)
finally:
    config.GEMINI_SONDEAR_MODELOS = _viejo
_reiniciar()


print()
print("=" * 74)
print("4) UN 503 ROTA DE MODELO Y EL ANALISIS SIGUE")
print("=" * 74)
_reiniciar()

_r, _err, _usados = _analizar({principal: ERR_503})
print("  Probados: %s" % " -> ".join(_usados))
check("Empieza por el configurado", _usados[0] == principal, "-> %r" % _usados)
check("Cambia de modelo tras el 503", len(_usados) > 1, "-> %r" % _usados)
check("Y termina con exito, sin lanzar nada",
      isinstance(_r, dict) and _err is None, "-> %r" % _err)

_r, _err, _usados = _analizar({m: ERR_503 for m in _todos})
check("Con todos saturados si lanza", _err is not None)
check("La causa es saturacion",
      getattr(_err, "causa", None) == gc.CAUSA_SATURACION,
      "-> %r" % getattr(_err, "causa", None))
check("Y NO es cuota diaria",
      gc.CAUSA_CUOTA_DIARIA not in getattr(_err, "causas", []),
      "-> %r" % getattr(_err, "causas", None))
_cuerpo = str(_err)
check("Dice que es transitorio y que no se pierde nada",
      ("transitoria" in _cuerpo or "temporal" in _cuerpo)
      and "no se pierde" in _cuerpo, "-> %r" % _cuerpo[:240])
check("Nombra los modelos que probo",
      all(m in _cuerpo for m in _todos), "-> falta alguno")
check("No manda a copiar la clave", "copia tu clave" not in _cuerpo.lower())
_reiniciar()


print()
print("=" * 74)
print("5) EL 429 NO DA POSITIVO FALSO DE CUOTA DIARIA")
print("=" * 74)
_reiniciar()

_r, _err, _usados = _analizar({m: ERR_429_RITMO for m in _todos})
print("  429 de RITMO en todos los modelos -> causa=%r"
      % getattr(_err, "causa", None))
check("La causa es 'limite de ritmo'",
      getattr(_err, "causa", None) == gc.CAUSA_RITMO,
      "-> %r" % getattr(_err, "causa", None))
check("Y NO cuota diaria",
      gc.CAUSA_CUOTA_DIARIA not in getattr(_err, "causas", []),
      "-> %r" % getattr(_err, "causas", None))
_cuerpo = str(_err)
check("El mensaje dice que NO es cuota",
      "NO es cuota" in _cuerpo, "-> %r" % _cuerpo[:240])
check("Y no promete reinicio a medianoche",
      "00:00" not in _cuerpo, "-> %r" % _cuerpo[:240])
check("Nombra los modelos del bloque como tope de ritmo",
      "Tope de ritmo (429)" in _cuerpo, "-> %r" % _cuerpo[:240])
_reiniciar()

_r, _err, _usados = _analizar({m: ERR_429_DIARIO for m in _todos})
print("  429 DIARIO en todos los modelos -> causa=%r"
      % getattr(_err, "causa", None))
check("Ese SI es cuota diaria",
      getattr(_err, "causa", None) == gc.CAUSA_CUOTA_DIARIA,
      "-> %r" % getattr(_err, "causa", None))
_cuerpo = str(_err)
check("Y el mensaje si habla del reinicio",
      "00:00" in _cuerpo, "-> %r" % _cuerpo[:200])
_reiniciar()


print()
print("=" * 74)
print("6) EL ESCANER SOLO CORTA CON CUOTA DIARIA")
print("=" * 74)

_src = io.open(scanner.__file__, encoding="utf-8").read()
check("Ya no decide por la subcadena '429' en el mensaje",
      'if "429" in texto' not in _src)
check("Ya no decide por RESOURCE_EXHAUSTED",
      "RESOURCE_EXHAUSTED" not in _src)
check("Decide con la causa de gemini_conn",
      "gemini_conn.CAUSA_CUOTA_DIARIA in causas" in _src)
check("El aviso de corte lleva el presupuesto local",
      "presupuesto_local()" in _src)
check("El aviso de corte sigue diciendo que para las analisis",
      "paro las" in _src)
check("Y que lo que falta queda pendiente",
      "queda pendiente" in _src)

_e = ga.GeminiError("x", causa=gc.CAUSA_SATURACION)
_e.causas = [gc.CAUSA_SATURACION]
check("scanner.causas_de_fallo lee la causa de la excepcion",
      scanner.causas_de_fallo(_e) == [gc.CAUSA_SATURACION],
      "-> %r" % scanner.causas_de_fallo(_e))
_e2 = ga.GeminiError("x")
check("Sin causa declarada no se corta (lista vacia)",
      scanner.causas_de_fallo(_e2) == [], "-> %r" % scanner.causas_de_fallo(_e2))
check("Una excepcion ajena tampoco aporta causa",
      scanner.causas_de_fallo(ValueError("x")) == [])

_texto = scanner.texto_de_causas(
    {gc.CAUSA_SATURACION: 3, gc.CAUSA_MODELOS_INVALIDOS: 1},
    {"gemini-3.6-flash-lite"})
print("  Desglose: %s" % _texto)
check("Cuenta por causa", "3 por saturacion temporal (503)" in _texto,
      "-> %r" % _texto)
check("Y lista los modelos descartados con su nombre",
      "gemini-3.6-flash-lite" in _texto, "-> %r" % _texto)
check("Sin causas no revienta",
      scanner.texto_de_causas({}, []) == "sin causa clasificada")

_presu = scanner.presupuesto_local()
print("  Presupuesto local: %s" % _presu)
check("Se puede leer el contador del dia",
      "/" in _presu and "llamadas" in _presu, "-> %r" % _presu)


print()
print("=" * 74)
print("7) EL MENSAJE DE TELEGRAM DICE LO QUE PASO DE VERDAD")
print("=" * 74)

_parrafos = {
    gc.CAUSA_CUOTA_DIARIA: ga._parrafo_de_causa([gc.CAUSA_CUOTA_DIARIA]),
    gc.CAUSA_RITMO: ga._parrafo_de_causa([gc.CAUSA_RITMO]),
    gc.CAUSA_SATURACION: ga._parrafo_de_causa([gc.CAUSA_SATURACION]),
    gc.CAUSA_MODELOS_INVALIDOS: ga._parrafo_de_causa(
        [gc.CAUSA_MODELOS_INVALIDOS]),
    gc.CAUSA_CORTOCIRCUITO: ga._parrafo_de_causa([gc.CAUSA_CORTOCIRCUITO]),
}
for causa, texto in _parrafos.items():
    print("  [%s] %s" % (causa, texto.split(".")[0]))
    check("  %s siempre dice que no se pierde nada"
          % causa, "no se pierde" in texto, "-> %r" % texto)

check("Solo el 429 diario promete reinicio a medianoche",
      "00:00" in _parrafos[gc.CAUSA_CUOTA_DIARIA]
      and all("00:00" not in t
              for k, t in _parrafos.items()
              if k != gc.CAUSA_CUOTA_DIARIA))
check("El de ritmo dice claramente que NO es cuota",
      "NO es cuota" in _parrafos[gc.CAUSA_RITMO])
check("El cortacircuito menciona el 429 que lo encendio",
      "429" in _parrafos[gc.CAUSA_CORTOCIRCUITO])

check("La etiqueta del bloque 429 distingue ritmo de cuota",
      ga._etiqueta_bloque_429([gc.CAUSA_RITMO]) == "Tope de ritmo (429)"
      and ga._etiqueta_bloque_429([gc.CAUSA_CUOTA_DIARIA])
      == "Sin cuota (429)")

# redactar_fallo: el "lo mas probable es la cuota" se emitia con solo ver la
# palabra GEMINI en cualquier error.
capturas = []
_enviar_orig = scanner.telegram_notify.enviar
_dry_orig = scanner.config.DRY_RUN
scanner.config.DRY_RUN = False
scanner.telegram_notify.enviar = (
    lambda chat, txt, html_mode=False: capturas.append(txt))
try:
    scanner.redactar_fallo("1", {
        "errores": ["Gemini fallo 1/2 veces [1 saturacion temporal (503)]"],
        "gemini_cuota_diaria": False,
    })
    scanner.redactar_fallo("1", {
        "errores": ["Gemini fallo 1/2 veces [1 cuota diaria (429)]"],
        "gemini_cuota_diaria": True,
    })
finally:
    scanner.telegram_notify.enviar = _enviar_orig
    scanner.config.DRY_RUN = _dry_orig

print("  Aviso sin cuota diaria: %s"
      % [l for l in capturas[0].splitlines() if "Nota" in l or "Lo mas" in l])
check("Cuando NO hubo cuota diaria lo dice claro",
      "NO fue cuota diaria" in capturas[0], "-> %r" % capturas[0][-260:])
check("Y no afirma que se agoto",
      "se agoto" not in capturas[0].lower(), "-> %r" % capturas[0][-260:])
check("Cuando SI hubo cuota diaria lo dice",
      "cuota DIARIA de Google se agoto" in capturas[1],
      "-> %r" % capturas[1][-260:])

_reiniciar()
print()
if FALLA:
    print("RESULTADO: %d fallo(s)" % FALLA)
    sys.exit(1)
print("=" * 74)
print("RESULTADO: la causa real manda, y el barrido no se corta por error")
print("=" * 74)
