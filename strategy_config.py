"""
strategy_config.py - Parametros operativos VIVOS de Kyomoto (Fase 20).

POR QUE EXISTE ESTE MODULO

Los parametros que deciden si un aviso sale o no vivian repartidos entre
`config.py`, `hard_reject.py` y `scanner.py`, y todos se leian UNA sola
vez, al importar el modulo. Cambiar un techo significaba tocar codigo,
replegar y reiniciar el proceso.

Este modulo centraliza esos parametros y los vuelve a leer en CADA
barrido, con un orden de precedencia claro y un default seguro:

    variable de entorno   >   strategy_params.json   >   default

El default de cada parametro es SIEMPRE el valor que ya usa `config.py`
(250.000 de tope, 8.000 de ganancia minima, 3,5% de factoring, 8s entre
llamadas), asi que sin fichero y sin variables de entorno el
comportamiento es byte a byte el de antes: cero cambios para quien no
configure nada. Esa es la compatibilidad hacia atras exigida.

POR QUE NO ES UN PAQUETE `config/`

El enunciado proponia `config/strategy.py`. No se puede: Python resuelve
los paquetes ANTES que los modulos, y un directorio `config/` en la raiz
sombraeria `config.py`, dejando `import config` apuntando a un paquete
sin las constantes y rompiendo el programa entero. De ahi el nombre
`strategy_config.py` y el fichero `strategy_params.json` en la raiz.

QUE SE PUEDE CAMBIAR EN CALIENTE

    MAX_SAP_AMOUNT            tope maximo de Simplified Acquisition
    MIN_NET_PROFIT            ganancia neta minima para aprobar
    FACTORING_RATE            tipo de factoring
    GEMINI_INTERVAL_SECONDS   segundos entre llamadas a Gemini
    GEMINI_MODELS             cadena ordenada de modelos
    EXCLUSION_MARCO           contratos marco / evaluacion no por precio
    EXCLUSION_ALTA_FRICCION   clausulas que convierten COTS en programa

El corte y el calculo financiero siguen siendo DETERMINISTAS en Python:
este modulo solo decide que numeros y que listas estan vigentes, nunca
si un aviso es viable.

SIN IMPORTS CIRCULARES

Solo se importa `config`. Los call sites (`scanner`, `hard_reject`,
`gemini_analyzer`, `sensibilidad`) importan ESTE modulo, nunca al reves.
"""

import json
import logging
import os
import re
import threading

import config

log = logging.getLogger("kyomoto.strategy")

# Fichero de parametros. Se puede apuntar a otro con esta variable, que es
# lo que usan las pruebas para no tocar el de la raiz.
RUTA_JSON = "strategy_params.json"
RUTA_ENV = "KYOMOTO_STRATEGY_JSON"

# Orden de precedencia, documentado aqui y comprobado en test_fase20.py:
#   1. variable de entorno (override explicito)
#   2. strategy_params.json
#   3. default (el valor de config.py)
CLAVES = (
    "MAX_SAP_AMOUNT",
    "MIN_NET_PROFIT",
    "FACTORING_RATE",
    "GEMINI_INTERVAL_SECONDS",
    "GEMINI_MODELS",
    "EXCLUSION_MARCO",
    "EXCLUSION_ALTA_FRICCION",
)

# Defaults documentados. En la practica los call sites pasan ademas un
# `respaldo` leido de `config.py`, que es donde el valor vive de verdad y
# donde las suites existentes lo fijan.
DEFAULTS = {
    "MAX_SAP_AMOUNT": 250000.0,
    "MIN_NET_PROFIT": 8000.0,
    "FACTORING_RATE": 0.035,
    "GEMINI_INTERVAL_SECONDS": 8.0,
}

# ------------------------------------------------------- listas de bloqueo
#
# Defaults de la Fase 20. Son ADDITIVAS: no sustituyen a
# hard_reject.PALABRAS_BLOQUEO ni a CLAUSULAS_BLOQUEO, que siguen intactas
# y se siguen aplicando. Esta lista es la del enunciado, configurable desde
# fuera para poder ampliarla o recortarla sin tocar codigo.
#
# PRECISION SOBRE `REQUIREMENTS`: es una palabra demasiado comun en texto
# libre ("the Government's requirements") como para vetarla donde
# aparezca. Por eso solo se mira en el CAMPO noticeType, donde SAM.gov la
# usa como tipo de aviso (Requirements Contract = contrato marco). El
# resto de tokens si se barre en descripcion y pliego, con limites de
# palabra.
SOLO_ESTRUCTURA = frozenset({"REQUIREMENTS"})

EXCLUSION_MARCO_POR_DEFECTO = (
    "IDIQ",
    "MULTIPLE AWARD",
    "BPA",
    "REQUIREMENTS",
    "BEST VALUE",
    "TRADE-OFF",
    "PEL",
)

EXCLUSION_ALTA_FRICCION_POR_DEFECTO = (
    "FFL",
    "FEL",
    "ITAR",
    "FIRST ARTICLE",
    "IUID",
    "MULTI-PLANOS",
)

# Campos estructurados de SAM.gov en los que se mira la forma del contrato.
CAMPOS_ESTRUCTURA = ("noticeType", "evaluationMethod", "typeOfContract")

# Modelos que NUNCA se admiten en un override. La decision de la Fase 20
# (y el motivo por el que la validacion no se aplica al default) es que la
# cadena por defecto es la que esta MEDIDA y fijada por las suites:
# config.py:152 documenta que `gemini-1.5-flash` no existe, y los
# experimentales/preview no estan verificados. Si un override trae uno de
# estos, se descarta entero y se sigue con la cadena buena.
_MODELO_RE = re.compile(r"^gemini-[a-z0-9]+(?:[-.][a-z0-9]+)*$")
_MALOS_TOKENS = ("experimental", "preview", "nightly", "canary",
                 "internal", "unstable")
_MALOS_PREFIJOS = ("gemini-1.5", "gemini-1.0", "imagen-", "aqa-",
                   "text-embedding", "embedding-")

_lock = threading.Lock()
_cache_json = {"firma": None, "datos": {}}
_cache_overrides = {"firma": None, "datos": {}}
# Avisos ya dichos, para no imprimir el mismo WARNING en cada `obtener()`.
# `overrides()` se llama muchas veces por barrido (una por parametro y por
# aviso) y el log tiene que decir la cosa una vez, no mil.
_ya_dicho: set = set()


def _avisar(clave: str, valor, texto: str) -> None:
    """WARNING una sola vez por (clave, valor)."""
    clave_aviso = (clave, str(valor))
    if clave_aviso in _ya_dicho:
        return
    _ya_dicho.add(clave_aviso)
    log.warning(texto, clave, valor)


# ------------------------------------------------------------ construccion
def _ruta() -> str:
    """El fichero de parametros, con su variable de entorno por encima."""
    return str(os.getenv(RUTA_ENV, "") or RUTA_JSON)


def _leer_json() -> dict:
    """
    Lee strategy_params.json. Cachea por (mtime, tamano), que es un stat
    y no una lectura: releerlo en cada barrido no cuesta nada.

    Un fichero ausente, ilegible o que no sea un objeto JSON no es un
    error: se trata como "sin overrides" y mandan los defaults. Un
    parametro suelto mal escrito no tira el resto del fichero.
    """
    ruta = _ruta()
    try:
        st = os.stat(ruta)
        firma = (st.st_mtime_ns, st.st_size)
    except OSError:
        with _lock:
            _cache_json["firma"] = None
            _cache_json["datos"] = {}
        return {}
    with _lock:
        if _cache_json["firma"] == firma:
            return dict(_cache_json["datos"])
    try:
        with open(ruta, encoding="utf-8") as fh:
            crudo = json.load(fh)
    except Exception as e:
        log.warning("strategy_params.json ilegible (%s); se usan los "
                    "defaults", e)
        crudo = None
    datos = crudo if isinstance(crudo, dict) else {}
    with _lock:
        _cache_json["firma"] = firma
        _cache_json["datos"] = datos
    return dict(datos)


def _env(nombre: str):
    """El valor de la variable de entorno, o None si no esta seteada.

    OJO: se comprueba la PRESENCIA, no la verdad. `GEMINI_MODELS=` con el
    valor vacio esta seteada y tiene que contar como override (y luego
    invalidarse), no como si no existiera.
    """
    return os.environ[nombre] if nombre in os.environ else None


def _a_lista(valor) -> list:
    """Un override en forma de cadena o de lista, a lista limpia."""
    if isinstance(valor, str):
        crudo = valor.replace("\n", ",").split(",")
    elif isinstance(valor, (list, tuple)):
        crudo = list(valor)
    else:
        return []
    fuera = []
    for item in crudo:
        t = str(item).strip().upper()
        if t and t not in fuera:
            fuera.append(t)
    return fuera


def _a_numero(valor, piso, techo):
    """Valida un override numerico. Fuera de rango o ilegible -> None."""
    try:
        n = float(str(valor).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None
    if not (piso <= n <= techo):
        return None
    return n


def _modelos_admitidos(valor) -> list:
    """
    Normaliza y valida una cadena de modelos.

    Se aplica SOLO a los overrides (JSON o env), nunca al default: la
    cadena por defecto es la que esta medida y la que fijan las suites,
    y rechazarla dejaria el bot sin nada con que llamar.
    """
    if isinstance(valor, str):
        crudo = [m for m in valor.replace("\n", ",").split(",")]
    elif isinstance(valor, (list, tuple)):
        crudo = list(valor)
    else:
        return []
    fuera = []
    for item in crudo:
        m = str(item).strip()
        if not m:
            continue
        bajo = m.lower()
        if not _MODELO_RE.match(bajo):
            _avisar("GEMINI_MODELS", m,
                    "strategy: %s -> modelo con formato invalido: %r")
            continue
        if any(bajo.startswith(p) for p in _MALOS_PREFIJOS) or \
                any(t in bajo for t in _MALOS_TOKENS):
            _avisar("GEMINI_MODELS", m,
                    "strategy: %s -> modelo no verificado/experimental: %r")
            continue
        if m not in fuera:
            fuera.append(m)
    return fuera


def cadena_modelos_por_defecto() -> list:
    """La cadena que ya usa el programa, derivada de config en el momento."""
    principal = str(getattr(config, "GEMINI_MODEL", "") or "")
    alternos = getattr(config, "GEMINI_MODELES_ALTERNATIVOS", ()) or ()
    cola = [principal] if principal else []
    for m in alternos:
        m = str(m or "").strip()
        if m and m not in cola:
            cola.append(m)
    return cola


def _validar(clave: str, valor):
    """Devuelve el valor ya normalizado, o None si hay que ignorarlo."""
    if clave in ("MAX_SAP_AMOUNT", "MIN_NET_PROFIT", "FACTORING_RATE",
                 "GEMINI_INTERVAL_SECONDS"):
        rangos = {
            "MAX_SAP_AMOUNT": (1.0, 1e12),
            "MIN_NET_PROFIT": (0.0, 1e12),
            "FACTORING_RATE": (0.0, 0.999),
            "GEMINI_INTERVAL_SECONDS": (0.0, 3600.0),
        }
        piso, techo = rangos[clave]
        n = _a_numero(valor, piso, techo)
        if n is None:
            _avisar(clave, valor, "strategy: %s invalido (%r); se ignora")
        return n
    if clave == "GEMINI_MODELS":
        lista = _modelos_admitidos(valor)
        if not lista:
            _avisar(clave, valor,
                    "strategy: %s quedo vacio tras validar (%r); se ignora")
        return lista or None
    if clave in ("EXCLUSION_MARCO", "EXCLUSION_ALTA_FRICCION"):
        lista = _a_lista(valor)
        if not lista:
            _avisar(clave, valor,
                    "strategy: %s quedo vacio tras validar (%r); se ignora")
        return lista or None
    return None


def overrides() -> dict:
    """
    Los parametros que alguien ha puesto EXPLICITAMENTE, ya validados.

    Es la suma de JSON y env, con env mandando sobre JSON. Los que no
    estan seteados no aparecen: para ellos esta `obtener()`, que es quien
    pone el default.
    """
    datos = _leer_json()
    # Firma de la cache: lo que puede cambiar el resultado es el fichero
    # (mtime/tamano) y las variables de entorno de estas claves. Mismo
    # estado, mismo dict resuelto, sin revalidar en cada aviso.
    firma = (_cache_json.get("firma"),
             tuple(_env(c) for c in CLAVES))
    with _lock:
        if _cache_overrides["firma"] == firma:
            return dict(_cache_overrides["datos"])

    salida = {}
    for clave in CLAVES:
        # Precedencia por NIVEL, no por simple asignacion: si el env esta
        # seteado pero no vale, se salta al JSON y NO al default. Un
        # `MAX_SAP_AMOUNT=abc` a medias no deberia silenciar el techo que
        # hay en el fichero.
        for valor in (_env(clave), datos.get(clave, None)):
            if valor is None:
                continue
            limpio = _validar(clave, valor)
            if limpio is not None:
                salida[clave] = limpio
                break
    with _lock:
        _cache_overrides["firma"] = firma
        _cache_overrides["datos"] = salida
    return dict(salida)


def obtener(clave: str, respaldo=None):
    """
    El valor vigente de un parametro.

    Precedencia: env > strategy_params.json > `respaldo` (que normalmente
    es el atributo de config.py) > DEFAULTS. Nunca lanza: un parametro
    que no se puede leer devuelve el respaldo, que es el valor de antes.
    """
    try:
        v = overrides().get(clave, None)
    except Exception as e:
        log.warning("strategy: no se pudo leer %s (%s)", clave, e)
        v = None
    if v is not None:
        return v
    if respaldo is not None:
        return respaldo
    return DEFAULTS.get(clave)


# Donde aterriza cada parametro dentro de `config.py` cuando alguien lo ha
# puesto EXPLICITAMENTE (JSON o variable de entorno).
#
# No es un capricho: es la unica forma de que `hard_reject`, `sensibilidad`,
# `filters` y el prompt -que leen `config.*` directamente- trabajen con los
# mismos numeros que este modulo. `hard_reject` ademas NO PUEDE importarlo:
# test_hard_reject.py:867 solo admite {"__future__", "re", "config"}.
#
# SIN override no se escribe NADA, y el comportamiento por defecto es byte a
# byte el de antes, que es lo que exige la compatibilidad hacia atras.
SINCRONIZA = {
    "MAX_SAP_AMOUNT": "TOPE_USD",
    "MIN_NET_PROFIT": "HARD_REJECT_MIN_GANANCIA",
    "FACTORING_RATE": "FACTORING_PCT",
    "GEMINI_INTERVAL_SECONDS": "GEMINI_PAUSA_SEG",
}

# El valor ORIGINAL de cada destino, captado ANTES de la primera escritura.
#
# Sin esto el default se envenena: `tope_compra()` usa `config.TOPE_USD`
# como respaldo, y si la propia sincronizacion lo ha cambiado a 150.000,
# al irse el override el "default" sigue midiendo 150.000. Se guarda la
# PRIMERA vez que se escribe -que es la unica en que config todavia esta
# limpio- y se restaura exactamente cuando el override desaparece.
_NO = object()
_BASE: dict = {}
_ESCRITO: set = set()


def _sincroniza(vivos: dict) -> list:
    """
    Vuelca los overrides vigentes a `config` y devuelve lo que ha cambiado.

    Idempotente. Sin override no solo no se escribe: se DESHACE lo que la
    sincronizacion anterior hubiera escrito, para que `config` vuelva a ser
    el default de siempre. Devuelve la lista de cambios para que el log del
    barrido pueda decirlos.
    """
    tocados = []

    def _restaurar(destino: str, etiqueta: str) -> None:
        """Vuelve a poner el valor original de `config`."""
        if destino not in _ESCRITO:
            return
        viejo = _BASE.get(destino, _NO)
        if viejo is not _NO and getattr(config, destino, None) != viejo:
            setattr(config, destino, viejo)
            tocados.append(f"{destino}={etiqueta}")
        _ESCRITO.discard(destino)

    for clave, destino in SINCRONIZA.items():
        if clave not in vivos:
            _restaurar(destino, "<default>")
            continue
        valor = vivos[clave]
        # El TIPO de config se respeta: HARD_REJECT_MIN_GANANCIA es int y
        # el motivo que imprime hard_reject es "por debajo de $8000", no
        # "por debajo de $8000.0". Cambiarle el tipo cambiaria el texto de
        # un log que ya esta agrupado por _clave_hard_reject.
        actual = getattr(config, destino, None)
        if isinstance(actual, int) and not isinstance(actual, bool):
            try:
                if float(valor).is_integer():
                    valor = int(valor)
            except (TypeError, ValueError):
                pass
        if destino not in _ESCRITO:
            # Primera escritura: aqui config todavia no ha sido tocado por
            # este modulo, asi que lo que hay es de verdad el default.
            _BASE[destino] = actual
            _ESCRITO.add(destino)
        if actual == valor:
            continue
        try:
            setattr(config, destino, valor)
            tocados.append(f"{destino}={valor}")
        except Exception as e:
            log.warning("strategy: no se pudo sincronizar %s (%s)", destino, e)

    # GEMINI_MODELS es el caso especial: en config son DOS constantes, la
    # principal y la cola de alternos, y las dos viajan juntas para que la
    # cadena no se quede a medias (principal nuevo con alternos viejos).
    cola = vivos.get("GEMINI_MODELS")
    if isinstance(cola, list) and cola:
        principal, alternos = cola[0], list(cola[1:])
        if "GEMINI_MODELS" not in _ESCRITO:
            _BASE["GEMINI_MODEL"] = getattr(config, "GEMINI_MODEL", None)
            _BASE["GEMINI_MODELES_ALTERNATIVOS"] = list(
                getattr(config, "GEMINI_MODELES_ALTERNATIVOS", []) or [])
            _ESCRITO.add("GEMINI_MODELS")
        if getattr(config, "GEMINI_MODEL", None) != principal:
            config.GEMINI_MODEL = principal
            tocados.append(f"GEMINI_MODEL={principal}")
        viejos = list(getattr(config, "GEMINI_MODELES_ALTERNATIVOS", []) or [])
        if viejos != alternos:
            config.GEMINI_MODELES_ALTERNATIVOS = alternos
            tocados.append("GEMINI_MODELES_ALTERNATIVOS")
    else:
        if "GEMINI_MODELS" in _ESCRITO:
            if _BASE.get("GEMINI_MODEL") is not None:
                config.GEMINI_MODEL = _BASE["GEMINI_MODEL"]
            if _BASE.get("GEMINI_MODELES_ALTERNATIVOS") is not None:
                config.GEMINI_MODELES_ALTERNATIVOS = list(
                    _BASE["GEMINI_MODELES_ALTERNATIVOS"])
            _ESCRITO.discard("GEMINI_MODELS")
            tocados.append("GEMINI_MODELS=<default>")
    return tocados


def refrescar() -> dict:
    """
    Se llama AL INICIO DE CADA BARRIDO.

    Fuerza la relectura del JSON (stat, no lectura si no cambio), aplica
    los overrides vigentes y devuelve el diccionario de parametros vivos
    para poder loguearlo. Es equivalente a `cargar()` en el enunciado: la
    idea es que el barrido arranque con los parametros del momento, no con
    los del import.

    Nunca lanza: un fichero ilegible se queda en los defaults y el
    barrido sigue.
    """
    try:
        _leer_json()
        vivos = overrides()
        _sincroniza(vivos)
        return vivos
    except Exception as e:
        log.warning("strategy: no se pudieron recargar los parametros (%s); "
                    "siguen los defaults", e)
        return {}


# --------------------------------------------------------------- utilidades
def segundos_entre_llamadas() -> float:
    """GEMINI_INTERVAL_SECONDS, con el default de config.py."""
    return float(obtener("GEMINI_INTERVAL_SECONDS",
                         getattr(config, "GEMINI_PAUSA_SEG", 8.0)))


def tope_compra() -> float:
    """MAX_SAP_AMOUNT, con el default de config.TOPE_USD (250.000)."""
    return float(obtener("MAX_SAP_AMOUNT",
                         getattr(config, "TOPE_USD", 250000.0)))


def ganancia_minima() -> float:
    """MIN_NET_PROFIT, con el default de config.HARD_REJECT_MIN_GANANCIA."""
    return float(obtener("MIN_NET_PROFIT",
                         getattr(config, "HARD_REJECT_MIN_GANANCIA", 8000)))


def factoring_rate() -> float:
    """FACTORING_RATE, con el default de config.FACTORING_PCT (0.035)."""
    return float(obtener("FACTORING_RATE",
                         getattr(config, "FACTORING_PCT", 0.035)))


def modelos() -> list:
    """La cadena de modelos vigente, ya normalizada y validada."""
    v = obtener("GEMINI_MODELS")
    if isinstance(v, list) and v:
        return list(v)
    return cadena_modelos_por_defecto()


def exclusion_marco() -> list:
    v = obtener("EXCLUSION_MARCO")
    return list(v) if isinstance(v, list) and v else list(
        EXCLUSION_MARCO_POR_DEFECTO)


def exclusion_alta_friccion() -> list:
    v = obtener("EXCLUSION_ALTA_FRICCION")
    return list(v) if isinstance(v, list) and v else list(
        EXCLUSION_ALTA_FRICCION_POR_DEFECTO)


_regex_cache: dict = {}


def _limites(token: str) -> re.Pattern:
    """El regex de un token, con fronteras de palabra a los dos lados.

    Se cachea: `rechazo_estructura` barre siete tokens por aviso y
    recompilarlos en cada uno era puro trabajo repetido.
    """
    pat = _regex_cache.get(token)
    if pat is None:
        pat = re.compile(r"\b%s\b" % re.escape(token), re.IGNORECASE)
        _regex_cache[token] = pat
    return pat


def _barre(texto: str, tokens) -> str:
    """El primer token que aparezca en `texto`, o ""."""
    if not texto:
        return ""
    for t in tokens:
        try:
            if _limites(t).search(texto):
                return t
        except re.error:
            continue
    return ""


def en_bloqueo(texto: str, lista: list | None = None) -> str:
    """Token de `lista` presente en `texto`, o "". Para pruebas y fichas."""
    return _barre(str(texto or ""), lista if lista is not None
                  else exclusion_marco() + exclusion_alta_friccion())


def rechazo_estructura(opp: dict, descripcion: str = "") -> str:
    """
    Motivo por el que este aviso es un contrato marco o de evaluacion no
    por precio, o "" si no lo es.

    PRECISION SOBRE EL TITULO, que es lo que hace falta para no romper
    nada: aqui NO se mira `title`. `test_cots.py:126` exige que un titulo
    real que empieza por "6640 - WSNC IDIQ ..." siga pasando el veto de
    titulo, y tiene razon: el titulo de SAM.gov es lo que el comprador
    escribio, no la forma juridica del contrato. La forma del contrato
    esta en `noticeType`, en `evaluationMethod` y en la descripcion, que
    es donde se comprueba.

    Nunca lanza: un aviso que no se puede leer no se descarta por esto.
    """
    try:
        opp = opp if isinstance(opp, dict) else {}
        estructura = [str(opp.get(c) or "") for c in CAMPOS_ESTRUCTURA]
        texto_estructura = " \n ".join(estructura)
        for token in exclusion_marco():
            if token in SOLO_ESTRUCTURA:
                # Solo como TIPO de aviso, nunca en texto libre.
                if _limites(token).search(texto_estructura):
                    return f"contrato marco ({token})"
            elif _limites(token).search(texto_estructura):
                return f"contrato marco ({token})"
        # El resto del contrato marco y toda la alta friccion: descripcion
        # y texto del pliego, con limites de palabra y sin tocar el titulo.
        todo = " \n ".join([str(descripcion or ""),
                            str(opp.get("description") or "")])
        hit = _barre(todo, [t for t in exclusion_marco()
                            if t not in SOLO_ESTRUCTURA])
        if hit:
            return f"contrato marco ({hit})"
        hit = _barre(todo, exclusion_alta_friccion())
        if hit:
            return f"alta friccion ({hit})"
    except Exception as e:
        log.warning("strategy: no se pudo evaluar la estructura (%s)", e)
    return ""


def parametros_vigentes() -> dict:
    """Foto de todo lo vigente, para el log, la ficha y el prompt."""
    return {
        "MAX_SAP_AMOUNT": tope_compra(),
        "MIN_NET_PROFIT": ganancia_minima(),
        "FACTORING_RATE": factoring_rate(),
        "GEMINI_INTERVAL_SECONDS": segundos_entre_llamadas(),
        "GEMINI_MODELS": modelos(),
        "EXCLUSION_MARCO": exclusion_marco(),
        "EXCLUSION_ALTA_FRICCION": exclusion_alta_friccion(),
        "fuente_json": _ruta() if os.path.exists(_ruta()) else "",
    }


def bloque_prompt() -> str:
    """
    El bloque de parametros que viaja DENTRO del prompt de evaluacion.

    Se inyecta para que el diagnostico del modelo sea coherente con el
    corte que aplica el codigo. El corte y el calculo financiero siguen
    siendo de Python: aqui solo se le dice al modelo que numeros mandan,
    para que no apruebe lo que el codigo va a descartar.
    """
    p = parametros_vigentes()
    marco = ", ".join(p["EXCLUSION_MARCO"])
    friccion = ", ".join(p["EXCLUSION_ALTA_FRICCION"])
    modelos_txt = ", ".join(p["GEMINI_MODELS"])
    return (
        "\nPARAMETROS OPERATIVOS VIGENTES (se recargan en cada barrido)\n"
        "\n"
        f"  Tope de compra (Simplified Acquisition): USD "
        f"{p['MAX_SAP_AMOUNT']:,.0f}\n"
        f"  Ganancia neta minima para aprobar:       USD "
        f"{p['MIN_NET_PROFIT']:,.0f}\n"
        f"  Factoring sobre el precio ofertado:      "
        f"{p['FACTORING_RATE'] * 100:.2f}%\n"
        f"  Intervalo entre llamadas a la IA:        "
        f"{p['GEMINI_INTERVAL_SECONDS']:g}s\n"
        f"  Cadena de modelos: {modelos_txt}\n"
        "\n"
        "  Contratos marco y evaluacion no por precio (viable = false):\n"
        f"    {marco}\n"
        "  Alta friccion sobre producto comercial (viable = false):\n"
        f"    {friccion}\n"
        "\n"
        "  Estos numeros los aplica el CODIGO, no tu. Sirven para que tu\n"
        "  diagnostico sea coherente con ellos: no apruebes nada por\n"
        "  encima del tope ni por debajo de la ganancia minima. El corte\n"
        "  y el calculo financiero se hacen en Python de todas formas.\n"
    )
