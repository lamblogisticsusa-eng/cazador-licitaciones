"""
gemini_conn.py - El unico sitio por el que se habla con Gemini.

POR QUE ESTE MODULO EXISTE

Habia cinco llamadas a generate_content repartidas por cinco ficheros, cada una
con su propia idea de reintentar: una hacia backoff 2/4/8 para SAM.gov (que no
es lo mismo), otra dormia 2**intento, otra no dormia nada. Y NINGUNA tenia un
timeout de red estricto, que es lo que en un contenedor de Render produce un
hilo colgado: la peticion espera, la espera no es de red, y el hilo se queda
tomado sin que nadie sepa por que.

Aqui hay una sola respuesta a las tres preguntas que se REPITEN en cada sitio:
cuanto se reintenta, con que espera, y a quien se cae cuando ya no hay mas
reintentos que probar.

REGLAS, Y POR QUE SON ESTAS Y NO OTRAS

503 Y 429 NO SON LO MISMO, Y CONFUNDIRLOS ES UN ERROR CARO.

    503 Service Unavailable -> Saturacion transitoria. El mismo modelo puede
        funcionar en 30 segundos. Aqui SI ayuda reintentar, y con espera
        creciente para no repetir la estampida que lo provoco.

    429 Resource Exhausted -> Cuota agotada PARA ESE MODELO Y ESE DIA. Reintentar
        el mismo modelo no puede funcionar nunca, solo gasta los segundos de
        otra persona y los tuyos. Asi que un 429 NO se reintenta: se cambia de
        modelo de inmediato.

Confundirlos produce el fallo clasico: tres reintentos contra un modelo sin
cuota, 2+4+8 = 14 segundos de espera, y luego el mismo 429. Catorce segundos por
aviso, en un barrido que va por la lista de Telegram.

Y DENTRO DEL 429 HAY DOS TOPES DISTINTOS, QUE ES LO ULTIMO QUE NO SE SEPARABA.

El repo ya lo sabia en otra parte: cual_es_el_limite.py pregunta al mensaje de
Google si dice "per minute" o si dice "per day", y el diagnostico que imprime
es literal:

    "es un tope POR MINUTO -> se arregla bajando el ritmo, no cambiando de plan"
    "es un tope POR DIA    -> ninguna optimizacion de codigo lo quita"

Esa misma division es la que aqui decide si se duerme o no (ver
es_limite_por_minuto):

    por minuto -> ES RITMO. Bajar el ritmo un rato es justamente la cura, y
                  esperar 2/4/8 ES bajar el ritmo. Este es el UNICO 429 que se
                  reintenta, con la misma escala y los mismos tres intentos
                  que el 503.
    por dia    -> ES CUOTA. La espera solo retrasa el mismo 429, asi que se
                  cambia de modelo sin dormir, como siempre y con razon.

Sin senal explicita en el mensaje el caso por defecto es el DE SIEMPRE:
cambiar de modelo sin dormir. No es una omision, es el comportamiento que
midieron y fijaron las pruebas de este repo, y el que cuesta cero segundos
el dia que la cuota diaria se acaba de verdad.

LA ESPERA

2s, 4s, 8s. Es la escala del encargo y coincide con la que ya usa SAM.gov, que
esta medida. Ojo con el coste agregado: 14 segundos POR AVISO bloqueando el
hilo. En /pdf es aceptable (un usuario esperando), en el barrido se suma. Por
eso la espera es inyectable, para que un test no tarde 14 segundos reales.

EL MODELO DE RESPALDO

Es configurable con GEMINI_MODELO_RESPALDO, y el valor por defecto NO es
gemini-1.5-flash.

El encargo pedia 1.5-flash. Ese nombre no esta en la lista de modelos que este
repo ha medido que responden (config.GEMINI_MODELES_ALTERNATIVOS, con anotaciones
del 28 y 29-sep-2026), y la propia configuracion deja escrito que hay nombres de
modelo que NO EXISTEN para esta cuenta. Un respaldo que devuelve 404 es peor que
no tener ninguno, porque el dia que hace falta no esta, y ademas ocupa el sitio
del primer reintento que si habria funcionado.

Asi que el mecanismo es exactamente el pedido, y el modelo se decide por
configuracion. Si de verdad quieres 1.5-flash, se pone en la variable de
entorno y listo; pero conviene medirlo antes con sondear_modelos.py, que es lo
que hay que hacer con cualquier nombre de modelo nuevo.

FORMATO DE LOS LOGS

Se escribe la marca de tiempo DENTRO del mensaje, no se deja al handler de
logging. Asi el formato pedido se cumple este donde este el log, en vez de
depender de una configuracion que otro dia alguien cambia y nadie comprueba.
"""
import logging
import os
import random
import re
import threading
import time

import config

log = logging.getLogger("kyomoto.gemini_conn")

# El nombre del modelo de respaldo sale de config, que lo lee del entorno.
# Ver la cabecera del modulo antes de cambiarlo.
MODELO_RESPALDO = str(getattr(config, "GEMINI_MODELO_RESPALDO", "") or
                      "gemini-flash-latest")

MAX_INTENTOS = 3           # El encargo: tres.
# El encargo fija 2s -> 4s -> 8s. Sale de config para que se pueda bajar sin
# tocar codigo: en un contenedor de Render el margen es distinto, y una prueba
# que simula seis modelos caidos tardaria 900s con la espera clavada.
ESPERA_BASE = float(getattr(config, "GEMINI_ESPERA_BACKOFF_SEG", 2) or 2)
TIMEOUT_MS = 15_000        # El encargo: 15 segundos por peticion.


def _backoff(intento: int) -> float:
    """
    La espera de la escalera 2s -> 4s -> 8s, con jitter si esta activado.

    Fase 20: el jitter reparte los avisos que chocan con el mismo 503 para
    que no se despierten todos a la vez y no se vuelvan a pegar en la misma
    pared. Por defecto GEMINI_BACKOFF_JITTER es 0.0 y el resultado es
    EXACTAMENTE la escalera de siempre, que es lo que fijan las suites
    (test_fase5.py:205/219/227 exigen [2.0, 4.0, 8.0]). Con 0.25 el primer
    escalon sale entre 1,5s y 2,5s en vez de clavado en 2,0s.

    Nunca lanza: una configuracion ilegible se comporta como jitter=0,
    que es la escalera de antes.
    """
    espera = ESPERA_BASE * (2 ** (intento - 1))
    try:
        jitter = float(getattr(config, "GEMINI_BACKOFF_JITTER", 0.0) or 0.0)
    except Exception:
        return espera
    if jitter <= 0:
        return espera
    jitter = min(jitter, 1.0)
    return max(0.0, espera * (1.0 + random.uniform(-jitter, jitter)))


def _marca() -> str:
    return time.strftime("[%Y-%m-%d %H:%M:%S]")


# ------------------------------------------------------------------ CLASIFICAR
def clasificar(exc: BaseException) -> str:
    """
    Que clase de fallo es. Devuelve una de:

        "503"  saturacion transitoria, se reintenta
        "429"  cuota agotada, NO se reintenta, se cambia de modelo
        "404"  el modelo no existe para esta cuenta, se salta
        "400"  peticion invalida, reintentar es perder el tiempo
        "401"  credencial no reconocida, es fatal, no se cambia de modelo
        "red"  timeout o conexion, se reintenta
        "otro" cualquier otra cosa

    Se mira primero el TIPO de la excepcion y despues el texto, porque Google
    cambia los mensajes entre versiones y los tipos se mantienen. Un
    ServiceUnavailable dice 503 en el nombre y en el texto; un
    RESOURCE_EXHAUSTED dice 429 en el texto y a veces no en el tipo.
    """
    nombre = type(exc).__name__.lower()
    texto = str(exc)

    # El 503 primero: ServiceUnavailable y Unavailable son el mismo fallo, y
    # "unavailable" aparece tambien dentro de otros nombres.
    # El CODIGO primero, y es lo primero de todo. google.genai lo pone en
    # .code, y es el dato mas fiable: el texto del error lo cambia Google entre
    # versiones, el codigo no. Antes solo se miraba el texto, asi que un
    # ClientError(503) cuyo mensaje no llevara el "503" dentro se clasificaba
    # como "otro" y se reintentaba en vez de cambiar de modelo.
    codigo = getattr(exc, "code", None)
    if not isinstance(codigo, int):
        codigo = getattr(exc, "status_code", None)
    if not isinstance(codigo, int):
        resp = getattr(exc, "response", None)
        codigo = getattr(resp, "status_code", None)
    if isinstance(codigo, int):
        if codigo == 503:
            return "503"
        if codigo == 429:
            return "429"
        if codigo == 404:
            return "404"
        if codigo == 400:
            return "400"
        if codigo == 401:
            return "401"
        if codigo in (408, 504):
            return "red"

    if "serviceunavailable" in nombre or "unavailable" in nombre:
        return "503"
    if "resourceexhausted" in nombre:
        return "429"
    if "notfound" in nombre or "404" in texto:
        return "404"
    if "deadline" in nombre or "timeout" in nombre or "timeout" in texto.lower():
        return "red"
    if "429" in texto or "RESOURCE_EXHAUSTED" in texto or "quota" in texto.lower():
        return "429"
    if "401" in texto or "UNAUTHENTICATED" in texto or "unauthenticated" in texto.lower():
        # El 401 es FATAL: la credencial esta mal y ningun modelo de la lista la
        # va a arreglar. Antes solo se reconocia por .code, y un RuntimeError
        # con el texto de Google se colaba por el otro lado.
        return "401"
    if "503" in texto or "Service Unavailable" in texto:
        return "503"
    if "400" in texto or "INVALID_ARGUMENT" in texto:
        return "400"
    if ("connection" in nombre or "connection" in texto.lower()
            or "temporarily" in texto.lower()):
        return "red"
    return "otro"


# ------------------------------------------------------- TIPO DE TOPE DEL 429
# Dos 429 distintos, una sola pregunta, y la respuesta cambia la politica de
# reintentos. Ver la cabecera del modulo.
#
# Se mira el texto del error porque es donde Google escribe el nombre del
# limite: GenerateContentRequestsPerMinute, GenerateContentTokensPerMinute,
# o bien "per day" / "current quota" cuando el tope es diario.
#
# La tolerancia a CamelCase y a sin-espacios no es capricho: Google escribe el
# nombre del limite pegado ("...RequestsPerMinute"), y pasado a minusculas
# queda "generatecontentrequestsperminute", que contiene "perminute" sin
# separador. Por eso los separadores son opcionales ([\s_\-]* con asterisco):
# cubre "per minute", "per_minute", "per-minute" y "PerMinute" a la vez.
_RE_429_RITMO = re.compile(
    r"per[\s_\-]*minute"
    r"|requests[\s_\-]*per[\s_\-]*minute"
    r"|tokens[\s_\-]*per[\s_\-]*minute"
    r"|rate[\s_\-]*limit"
    r"|too[\s_\-]*many[\s_\-]*requests"
    r"|\brpm\b|\btpm\b",
    re.IGNORECASE)


def es_limite_por_minuto_texto(texto) -> bool:
    """
    Igual que es_limite_por_minuto, pero sobre el TEXTO ya leido.

    Existe porque la evidencia de un ErrorDeCadena viaja como cadena: cada
    evento guarda str(exc)[:200], no la excepcion. Sin esta variante tendria
    que reconstruir la excepcion para volver a clasificarla, y eso es perder
    el dato original para recuperar algo que ya se tenia.

    False tambien con texto vacio o ilegible, que es el caso por defecto de
    siempre: sin evidencia de que sea ritmo, se asume cuota.
    """
    if not texto:
        return False
    try:
        return bool(_RE_429_RITMO.search(str(texto)))
    except Exception:
        return False


def es_limite_por_minuto(exc: BaseException) -> bool:
    """
    True si el 429 es de RITMO (tope por minuto) y no de cuota diaria.

    Es la misma distincion que ya usa cual_es_el_limite.py, que es la
    herramienta de este repo para saber por que se cayo la cuota, y con el
    mismo criterio: si el mensaje habla de minutos, esperar arregla; si no,
    esperar solo retrasa.

    False tambien cuando no hay mensaje (o no se puede leer), que es el caso
    por defecto: sin evidencia de que sea ritmo, se mantiene el de siempre,
    cambiar de modelo sin dormir. Un falso negativo cuesta un salto de
    modelo; un falso positivo cuesta 14 segundos por aviso.
    """
    try:
        texto = str(exc)
    except Exception:
        return False
    return es_limite_por_minuto_texto(texto)


# ------------------------------------------------------- CAUSA DEL FALLO
#
# POR QUE EXISTE ESTE BLOQUE
#
# El barrido cortaba con "Google corto la cuota a mitad del barrido" cuando
# la cuota no estaba agotada. La razon es concreta: la decision se tomaba
# buscando la subcadena "429" en el MENSAJE de usuario, y ese mensaje
# imprimia "Sin cuota (429): ninguno" aunque no hubiera ni un solo 429. Un
# 503 solo, o seis modelos que no aceptan la peticion, terminaba leyendose
# como cuota agotada y el resto del lote se abandonaba con mas de 100
# llamadas de presupuesto sin gastar.
#
# Aqui la causa se calcula una sola vez, desde la EVIDENCIA (los eventos que
# recoge ErrorDeCadena), no desde el texto que se le manda al usuario. El
# que llama guarda el resultado y el escaner decide con el.
#
# El orden importa: si hubo un 429 diario, ese es el motivo que manda, aunque
# encima haya 503. Si no lo hubo, la causa NUNCA puede ser cuota diaria.
CAUSA_CUOTA_DIARIA = "cuota_diaria"   # 429 de tope diario: el barrido se corta
# Fase 18. El 429 diario de UN SOLO modelo, con el resto del lote fallando
# por 503, por 400/404 o por tope de ritmo. Eso NO es la cuota del dia
# agotada: hay modelos en pie. Antes los dos casos eran indistinguibles y el
# escaner cortaba todo el barrido con la frase "en todos los modelos
# validos", que era mentira.
CAUSA_CUOTA_MODELO = "cuota_modelo"   # 429 diario de un modelo: NO corta
CAUSA_RITMO = "ritmo"                 # 429 de tope por minuto: espera y sigue
CAUSA_SATURACION = "saturacion"       # 503 o red: transitorio, se reintenta
CAUSA_MODELOS_INVALIDOS = "modelos_invalidos"  # 400/404: el modelo no sirve
CAUSA_CREDENCIAL = "credencial"       # 401: la clave, fatal
CAUSA_CORTOCIRCUITO = "cortocircuito"  # otro aviso ya lo habia confirmado
CAUSA_DESCONOCIDA = "desconocida"

# Como se le cuenta cada causa a un usuario que no lee codigo. Se separa del
# calculo a proposito: cambiar una frase no puede cambiar la decision.
ETIQUETA_CAUSA = {
    CAUSA_CUOTA_DIARIA: "cuota diaria agotada (429)",
    CAUSA_CUOTA_MODELO: "cuota diaria de UN solo modelo (429 puntual)",
    CAUSA_RITMO: "limite de ritmo por minuto/tokens (429 transitorio)",
    CAUSA_SATURACION: "saturacion temporal de Google (503)",
    CAUSA_MODELOS_INVALIDOS: "modelos que no aceptan la peticion (400/404)",
    CAUSA_CREDENCIAL: "credencial rechazada (401)",
    CAUSA_CORTOCIRCUITO: "cortacircuito ya encendido por otro aviso",
    CAUSA_DESCONOCIDA: "fallo sin clasificar",
}

# Gravedad de cada causa. El numero NO es un puntaje: solo fija quien va
# primero cuando conviven varias, y por tanto quien queda en causas[0], que
# es el rotulo que viaja en GeminiError.causa.
_PESO_CAUSA = {
    CAUSA_CUOTA_DIARIA: 0,     # el unico que corta el barrido
    CAUSA_CREDENCIAL: 1,       # sin clave no hay nada que probar
    CAUSA_SATURACION: 2,       # 503: manda sobre cualquier 429 parcial
    CAUSA_CUOTA_MODELO: 3,     # un modelo sin cuota, con los demas en pie
    CAUSA_RITMO: 4,
    CAUSA_MODELOS_INVALIDOS: 5,
    CAUSA_CORTOCIRCUITO: 6,
    CAUSA_DESCONOCIDA: 7,
}


def cuota_diaria_confirmada(eventos) -> bool:
    """
    True SOLO si TODOS los modelos que contestaron quedaron en 429 DIARIO.

    Fase 18. Un unico 429 que no pareciera de ritmo bastaba para que
    `causas_de_eventos` devolviera CAUSA_CUOTA_DIARIA, y con esa causa el
    escaner cortaba TODO el barrido, gastaba el contador de fallos y mandaba
    "Google agoto la cuota DIARIA (429) en todos los modelos validos". Con
    cinco modelos saturados (503) y uno solo sin cuota, el diagnostico
    correcto es saturacion, no cuota.

    La regla es por MODELO y con su ULTIMO evento: un modelo que termino en
    503, en 400/404 o en un 429 de RITMO sigue en pie, asi que no hay
    agotamiento diario del conjunto. Sin eventos no se puede afirmar nada y
    devuelve False: ante la duda el escaner no corta, que es el criterio de
    siempre (ver es_cuota_diaria).
    """
    ultimo: dict[str, tuple[str, str]] = {}
    for e in eventos or []:
        e = e or {}
        ultimo[str(e.get("modelo") or "")] = (
            str(e.get("clase") or ""),
            str(e.get("texto") or ""),
        )
    if not ultimo:
        return False
    for clase, texto in ultimo.values():
        if clase != "429" or es_limite_por_minuto_texto(texto):
            return False
    return True


def causas_de_eventos(eventos, motivo: str = "") -> list[str]:
    """
    Las causas presentes en una cadena agotada, ordenadas por gravedad.

    Devuelve una LISTA y no un solo valor porque en la practica conviven: el
    barrido del 3-dec mezclo modelos que no aceptan la peticion (400), 503 de
    saturacion y 429 de ritmo, sin ni un 429 diario. Reducirlo a un solo
    rotulo es exactamente lo que hacia que el reporte mintiera.

    El orden es el de la decision que toma el escaner: primero lo que corta
    el barrido, despues lo que solo merece un aviso.

    Fase 18: el 429 diario NO se declara a la ligera. Si algun modelo que
    contesto no quedo en 429 diario, la causa que sale es CAUSA_CUOTA_MODELO
    y no CAUSA_CUOTA_DIARIA, que es la unica con permiso para cortar. Ver
    cuota_diaria_confirmada.
    """
    salidas: list[str] = []
    ritmo = False
    cuota_diaria = False
    for e in eventos or []:
        clase = str((e or {}).get("clase") or "")
        if clase == "401":
            salidas.append(CAUSA_CREDENCIAL)
        elif clase == "429":
            if es_limite_por_minuto_texto((e or {}).get("texto", "")):
                ritmo = True
            else:
                cuota_diaria = True
        elif clase in ("503", "red"):
            salidas.append(CAUSA_SATURACION)
        elif clase in ("400", "404"):
            salidas.append(CAUSA_MODELOS_INVALIDOS)
    if cuota_diaria:
        # Fase 18: el 429 diario solo es la CUOTA DIARIA del ciclo cuando
        # TODOS los modelos que contestaron quedaron en 429 diario. Si
        # alguno quedo en 503, en 400/404 o en 429 de ritmo, hay modelos en
        # pie y el fallo dominante es de otra naturaleza: ponerle el rotulo
        # de cuota DIARIA ahi era exactamente el falso positivo que cortaba
        # el barrido entero y lo reportaba como agotamiento diario.
        salidas.append(
            CAUSA_CUOTA_DIARIA if cuota_diaria_confirmada(eventos)
            else CAUSA_CUOTA_MODELO)
    if ritmo:
        salidas.append(CAUSA_RITMO)
    # El motivo que genera consultar_gemini_con_fallback es literalmente
    # "cortacircuito: ...", con A. Sin buscar las dos grafias el motivo no se
    # reconocia y la causa salia como "desconocida".
    motivo_bajo = str(motivo or "").lower()
    if "cortacircuito" in motivo_bajo or "cortocircuito" in motivo_bajo:
        salidas.append(CAUSA_CORTOCIRCUITO)
    if not salidas:
        salidas.append(CAUSA_DESCONOCIDA)
    # Orden por GRAVEDAD y no por aparicion: `causas[0]` es la causa que
    # manda, y con ella se rellena GeminiError.causa. Si el orden fuera el de
    # los eventos, un 400 anterior a un 429 diario dejaria el 429 diario en
    # segundo plano y el escaner no cortaria el lote aunque la cuota este
    # realmente agotada.
    salidas.sort(key=lambda c: _PESO_CAUSA.get(c, len(_PESO_CAUSA)))
    # Sin repetir y manteniendo el orden: `list(dict.fromkeys(...))` es la
    # forma canonica de este repo de deduplicar conservando la primera
    # aparicion.
    return list(dict.fromkeys(salidas))


def causa_de_cadena(cadena) -> str:
    """La causa que PRIMERO hay que contar de una ErrorDeCadena."""
    if cadena is None:
        return CAUSA_DESCONOCIDA
    causas = causas_de_eventos(getattr(cadena, "eventos", None),
                               getattr(cadena, "motivo", ""))
    return causas[0]


def es_cuota_diaria(cadena) -> bool:
    """
    True SOLO si la cadena se acabo por tope diario de Google.

    Es la unica condicion con la que el escaner tiene permiso para abandonar
    el lote. Un 503 no, un 400/404 no, y un 429 de ritmo tampoco: esos tres
    se arreglan solos o cambiando de modelo, y cortar por ellos dejo barridos
    enteros sin analizar con el presupuesto del dia intacto.

    Fase 18: tampoco basta con que APAREZCA un 429 diario. Hace falta que
    todos los modelos que contestaron hayan quedado en 429 diario; con un
    429 diario solo y el resto en 503 la respuesta es False, que es el caso
    que se reportaba como "cuota DIARIA agotada en todos los modelos".
    """
    return CAUSA_CUOTA_DIARIA in causas_de_eventos(
        getattr(cadena, "eventos", None), getattr(cadena, "motivo", ""))


def desglose_de_eventos(eventos) -> dict:
    """
    Conteo por clase para el mensaje: {"503": 3, "429": 1, "400": 2, ...}

    Ademas separa el 429 en diario y de ritmo, que es la distincion que el
    usuario necesita ver para saber si le toca esperar a medianoche o si el
    problema se resuelve solo en unos segundos.
    """
    out: dict = {"503": 0, "red": 0, "429": 0, "429_ritmo": 0,
                 "429_diario": 0, "400": 0, "404": 0, "401": 0, "otro": 0}
    for e in eventos or []:
        clase = str((e or {}).get("clase") or "otro")
        if clase == "429":
            if es_limite_por_minuto_texto((e or {}).get("texto", "")):
                out["429_ritmo"] += 1
            else:
                out["429_diario"] += 1
            out["429"] += 1
        elif clase in out:
            out[clase] += 1
        else:
            out["otro"] += 1
    return out


# ------------------------------------------------------------------ LOGS
def _log_reintento(contrato: str, intento: int, espera: float) -> None:
    log.warning(
        "%s [WARNING] Error 503 detectado en Solicitud [%s]. Aplicando "
        "backoff exponencial. Intento %s/%s.", _marca(), contrato, intento,
        MAX_INTENTOS)


def _log_reintento_429(contrato: str, intento: int, espera: float,
                        max_intentos: int) -> None:
    """
    El mismo escalon de backoff, pero para el 429 de tope POR MINUTO.

    Va en una funcion aparte y no se reutiliza _log_reintento porque ese
    mensaje dice "Error 503", y aqui no hay 503. Quien lee el log tiene que
    distinguir si se espero por saturacion o por ritmo, que son dos problemas
    con dos soluciones distintas: una se cura cambiando de modelo y la otra
    bajandole el ritmo.
    """
    log.warning(
        "%s [WARNING] Error 429 (tope por minuto) detectado en Solicitud [%s]. "
        "Aplicando backoff exponencial. Intento %s/%s.", _marca(), contrato,
        intento, max_intentos)


def _log_respaldo(contrato: str, modelo: str) -> None:
    log.info(
        "%s [INFO] Reintentos agotados para serie 3.x en Licitacion [%s]. "
        "Transicionando a modelo de respaldo estable (%s) para asegurar "
        "continuidad del barrido.", _marca(), contrato, modelo)


def _log_fin(contrato: str, modelo: str, clase: str) -> None:
    log.info("%s [INFO] Solicitud [%s] respondida por [%s] via %s.",
             _marca(), contrato, modelo, clase)


# ------------------------------------------------------------------ CLIENTE
def _cliente(genai, types, timeout_ms: int):
    """
    El cliente, con timeout de red ESTRICTO.

    Va en HttpOptions del cliente y no en el GenerateContentConfig de la
    llamada, porque es una opcion de transporte y no del modelo. Sin esto, una
    peticion puede quedarse esperando en un servidor de Render sin que nada la
    corte, y el hilo queda tomado.
    """
    try:
        http = types.HttpOptions(timeout=int(timeout_ms))
        return genai.Client(api_key=config.GEMINI_API_KEY, http_options=http)
    except Exception:
        # Si esta version del SDK no acepta http_options, se sigue sin el. Un
        # cliente sin timeout es peor que nada, pero romper la llamada entera
        # seria peor todavia.
        return genai.Client(api_key=config.GEMINI_API_KEY)


# ------------------------------------------------------- LISTA DE MODELOS
#
# QUE HACE
#
# Pregunta a la API cuales modelos existen para esta cuenta y cuales admiten
# generateContent, y con eso recorta la cadena antes de gastar un solo
# intento. Es la diferencia entre "probamos seis nombres y tres no existen"
# y "probamos los tres que existen".
#
# POR QUE SE CACHEA
#
# Es una llamada de red y el barrido hace una peticion por aviso. TTL de
# media hora, que es mas que suficiente: la lista de modelos de una cuenta no
# cambia en un barrido. Cuando el sondeo FALLA se recuerda solo un minuto,
# para que un corte de red momentaneo no deje la cadena sin filtrar hasta el
# fin del dia, pero tampoco para que cada aviso reintente la lista.
#
# POR QUE SE FILTRA SIEMPRE HACIA DELANTE Y NUNCA HACIA CERO
#
# Dos guardas, y las dos importan:
#
#   · Si de la configuracion NO aparece ni un modelo en la lista, la lista no
#     habla nuestro idioma (nombres alias, SDK raro, respuesta a medias) y
#     filtrar con ella dejaria la cadena vacia. Se ignora y se sigue con la
#     cadena de siempre.
#   · Si TODO quedaria fuera, se vuelve a la cadena original. Una cadena sin
#     modelos es peor que una cadena con nombres dudosos: la primera no
#     analiza nada aunque haya cuota.
#
# Ademas, un modelo que ya rechazo la peticion en ESTE proceso se manda al
# FINAL de la cadena en vez de sacarlo. Sacarlo romperia el contrato de las
# pruebas existentes (que exigen ver a todos los modelos nombrados cuando
# todos fallan), y moverlo al fondo consigue lo que de verdad importa: que
# los modelos buenos se prueben primero y los rotos no consuman intentos
# mientras quede uno sano.
_LOCK_MODELOS = threading.Lock()
_CACHE_MODELOS: dict = {"en": 0.0, "nombres": None, "ttl": 0.0, "hay": False}
_MODELOS_INVALIDOS: set[str] = set()
# Puesta a True por cada 400/404: obliga a volver a preguntar la lista en la
# siguiente cadena, que es cuando el sondeo puede aportar algo nuevo.
_SONDEO_PENDIENTE = False


def marcar_invalido(modelo) -> None:
    """Anota un modelo que rechazo la peticion (400/404) en este proceso."""
    nombre = str(modelo or "").strip()
    if not nombre:
        return
    with _LOCK_MODELOS:
        if nombre not in _MODELOS_INVALIDOS:
            _MODELOS_INVALIDOS.add(nombre)
            log.info("%s [INFO] Modelo [%s] marcado como no usable en este "
                     "proceso (400/404).", _marca(), nombre)


def modelos_invalidos() -> set[str]:
    """Copia de los modelos marcados, para quien quiera reportarlos."""
    with _LOCK_MODELOS:
        return set(_MODELOS_INVALIDOS)


def limpiar_modelos_invalidos() -> None:
    """Vacia la marca. Para pruebas y para un arranque limpio."""
    global _SONDEO_PENDIENTE
    with _LOCK_MODELOS:
        _MODELOS_INVALIDOS.clear()
        _SONDEO_PENDIENTE = True


def limpiar_cache_modelos() -> None:
    """Borra el cache del sondeo. Para pruebas."""
    global _SONDEO_PENDIENTE
    with _LOCK_MODELOS:
        _CACHE_MODELOS.update(en=0.0, nombres=None, ttl=0.0, hay=False)
        _SONDEO_PENDIENTE = True


def _nombres_con_generate_content(respuesta) -> list[str]:
    """
    Los nombres de la respuesta que SI admiten generateContent.

    Tolera las dos formas que ha tenido el SDK:
      · supported_actions=["generateContent"]
      · supported_generation_methods=["generateContent"]

    Y un modelo sin ninguno de los dos campos se ACEPTA: no poder juzgarlo no
    es lo mismo que saber que no sirve. Quien filtra es quien tiene la
    evidencia.
    """
    salidas: list[str] = []
    try:
        iterable = respuesta if respuesta is not None else []
        for m in iterable:
            nombre = str(getattr(m, "name", "") or "")
            if not nombre and isinstance(m, str):
                nombre = m
            nombre = nombre.split("/")[-1].strip()
            if not nombre:
                continue
            acciones = (getattr(m, "supported_actions", None)
                        or getattr(m, "supported_generation_methods", None))
            if acciones:
                try:
                    vistos = {str(a).replace("_", "").replace("-", "").lower()
                              for a in acciones}
                except TypeError:
                    vistos = set()
                if vistos and not any("generatecontent" in a for a in vistos):
                    continue
            salidas.append(nombre)
    except Exception as e:
        log.info("%s [INFO] No se pudo leer la lista de modelos: %s",
                 _marca(), e)
        return []
    return list(dict.fromkeys(salidas))


def modelos_validos(cliente=None, refrescar: bool = False) -> list[str] | None:
    """
    Modelos que esta cuenta puede llamar, cacheados en memoria.

    Devuelve None cuando NO HAY INFORMACION utilizable: sondeo apagado, sin
    metodo models.list, llamada fallida o lista vacia. None significa
    "sigue como estabas", nunca "no hay modelos": filtrar con una lista
    desconocida dejaria el barrido sin nada que probar.
    """
    # OJO: el global va ANTES de la primera lectura de la variable. Python
    # prohibe usar un nombre por encima de su declaracion global en el mismo
    # bloque, y eso revienta al IMPORTAR, no en tiempo de ejecucion.
    global _SONDEO_PENDIENTE
    if not getattr(config, "GEMINI_SONDEAR_MODELOS", True):
        return None
    with _LOCK_MODELOS:
        cache = dict(_CACHE_MODELOS)
        pendiente = _SONDEO_PENDIENTE
    if (cache["hay"] and not refrescar and not pendiente
            and time.time() - cache["en"] < cache["ttl"]):
        nombres = cache["nombres"]
        return list(nombres) if nombres else None

    nombres = None
    try:
        el = cliente
        if el is None:
            from google import genai
            from google.genai import types
            el = _cliente(genai, types, TIMEOUT_MS)
        listar = getattr(getattr(el, "models", None), "list", None)
        if callable(listar):
            nombres = _nombres_con_generate_content(listar())
    except Exception as e:
        log.info("%s [INFO] No se pudo sondear la lista de modelos: %s",
                 _marca(), e)
        nombres = None

    with _LOCK_MODELOS:
        _SONDEO_PENDIENTE = False
        if nombres:
            _CACHE_MODELOS.update(en=time.time(), nombres=list(nombres),
                                  ttl=float(getattr(
                                      config, "GEMINI_MODELOS_TTL_SEG", 1800)),
                                  hay=True)
        else:
            _CACHE_MODELOS.update(
                en=time.time(), nombres=None, hay=True,
                ttl=float(getattr(config, "GEMINI_MODELOS_TTL_FALLO_SEG", 60)))
    if nombres:
        log.info("%s [INFO] Modelos que admiten generateContent: %s",
                 _marca(), ", ".join(nombres))
    return list(nombres) if nombres else None


def filtrar_cola(cola, cliente=None, refrescar: bool = False) -> list[str]:
    """
    La cadena que conviene probar, con los que no sirven fuera o al fondo.

    Nunca devuelve una cadena vacia: si el filtro dejaria todo fuera, gana la
    cadena original. Ver la cabecera del bloque de arriba.
    """
    original = [m for m in (cola or []) if m]
    if not original:
        return original
    vivos = list(original)

    disponibles = modelos_validos(cliente=cliente, refrescar=refrescar)
    if disponibles:
        conjunto = set(disponibles)
        coinciden = [m for m in vivos if m in conjunto]
        # Solo se confia en la lista si al menos un nombre de NUESTRA cadena
        # aparece en ella. Si no aparece ninguno, la lista no describe esta
        # configuracion y filtrar con ella seria un tiro en el pie.
        if coinciden:
            fuera = [m for m in vivos if m not in conjunto]
            if fuera:
                log.info("%s [INFO] Fuera de la cadena por no existir para "
                         "esta cuenta: %s", _marca(), ", ".join(fuera))
            vivos = coinciden

    marcados = [m for m in vivos if m in modelos_invalidos()]
    if marcados:
        vivos = ([m for m in vivos if m not in modelos_invalidos()]
                 + marcados)

    if not vivos:
        return list(original)
    return vivos


def _llamar_una_vez(genai, types, modelo: str, prompt: str,
                    timeout_ms: int, **cfg):
    """Una peticion. No reintenta, no captura:propaga el fallo."""
    cliente = _cliente(genai, types, timeout_ms)
    respuesta = cliente.models.generate_content(
        model=modelo,
        contents=prompt,
        config=types.GenerateContentConfig(**cfg),
    )
    return str(getattr(respuesta, "text", "") or "")


# ------------------------------------------------------------------ LLAMADA
def llamar(prompt: str, contrato: str = "", *,
           modelo: str = "", respaldo: str = "", cadena=None,
           max_intentos: int = MAX_INTENTOS,
           espera_base: float = ESPERA_BASE,
           timeout_ms: int = TIMEOUT_MS,
           dormir=None, **cfg) -> tuple[str, str]:
    """
    Llama a un modelo con reintentos, y cae al de respaldo si hace falta.

    Devuelve (texto, modelo_que_respondio). Lanza la ultima excepcion si no hay
    NI el modelo principal NI el de respaldo.

    503 y "red" se reintentan con 2/4/8, porque son transitorios y el mismo
    modelo puede responder un momento despues.

    Un 429 se reintenta SOLO si el mensaje dice que el tope es por minuto
    (es_limite_por_minuto): ahi esperar es bajar el ritmo, que es la cura.
    Si el tope es diario, o el mensaje no lo dice, NO se reintenta: la cuota
    es de ese modelo para ese dia, repetirlo no puede funcionar.

    Un 404 es que el modelo no existe. Un 400 es que la peticion esta mal y da
    igual cuantas veces se mande.

    En esos casos se va al de respaldo de inmediato, que es lo que evita
    perder catorce segundos por aviso.
    """
    dormir = dormir or time.sleep
    principal = modelo or config.GEMINI_MODEL
    suplente = respaldo or MODELO_RESPALDO
    contrato = contrato or "sin-numero"

    try:
        from google import genai
        from google.genai import types
    except ImportError as e:
        log.warning("%s [WARNING] Solicitud [%s]: el SDK de Gemini no esta "
                    "instalado (%s).", _marca(), contrato, e)
        raise

    # Si el modelo de respaldo coincide con el principal, no hay cadena: se
    # reintentaria el mismo modelo dos veces y se Sumarian las esperas.
    if suplente == principal:
        suplente = ""

    # La cola. "cadena" es la lista completa de modelos conocidos que se prueban
    # en orden; si no se pasa, son dos: el principal y el de respaldo. La cadena
    # se mantiene porque ya estaba, y porque un 429 es cuota POR MODELO: si el
    # principal se ha quedado sin, hay mas donde mirar antes de rendirse.
    #
    # El de respaldo va SIEMPRE el ultimo, y es el unico al que se le llama
    # "respaldo" en el log, para que el mensaje del encargo signifique algo.
    cola = [m for m in (cadena or [principal]) if m]
    if suplente and suplente not in cola:
        cola.append(suplente)
    if not suplente and len(cola) == 1 and cola[0] != principal:
        cola.insert(0, principal)
    # Los que esta cuenta no puede llamar se sacan aqui y no en el llamador:
    # esta funcion es la que decide el orden, y un sondeo repartido por los
    # call sites acabaria haciendo uno distinto en cada sitio.
    cola = filtrar_cola(cola)

    ultima = None
    # Igual que en consultar_gemini_con_fallback: un SOLO bloque de backoff por
    # llamada, en el primer modelo que aguante el 429 de ritmo. Ver ahi.
    indice_dormido_429 = None
    for indice, modelo_prueba in enumerate(cola):
        etapa = "principal" if modelo_prueba == principal else "cadena"
        if etapa == "cadena" and modelo_prueba == suplente:
            etapa = "respaldo"
            _log_respaldo(contrato, modelo_prueba)
        elif etapa == "cadena":
            log.info("%s [INFO] Solicitud [%s]: [%s] no sirve, se prueba [%s].",
                     _marca(), contrato, cola[indice - 1], modelo_prueba)
        reintentar = True
        for intento in range(1, max_intentos + 1):
            try:
                texto = _llamar_una_vez(genai, types, modelo_prueba, prompt,
                                        timeout_ms, **cfg)
                if texto.strip():
                    _log_fin(contrato, modelo_prueba, etapa)
                    return texto, modelo_prueba
                ultima = RuntimeError(
                    "Solicitud [%s]: %s devolvio una respuesta vacia"
                    % (contrato, modelo_prueba))
            except Exception as e:
                ultima = e
                clase = clasificar(e)
                # El UNICO 429 que si tiene remedio: tope por minuto. Esperar
                # 2/4/8 ES bajar el ritmo, que es lo que pide el problema, y
                # se insiste con el MISMO modelo. Ver es_limite_por_minuto.
                if (clase == "429" and es_limite_por_minuto(e)
                        and indice_dormido_429 in (None, indice)
                        and intento < max_intentos):
                    if indice_dormido_429 is None:
                        indice_dormido_429 = indice
                    espera = espera_base * (2 ** (intento - 1))
                    _log_reintento_429(contrato, intento, espera,
                                       max_intentos)
                    try:
                        dormir(espera)
                    except Exception:
                        pass
                    continue
                if clase == "429" and es_limite_por_minuto(e):
                    # Se agoto el backoff de este modelo, o ya se duerme en
                    # otro. En cualquiera de los dos hace falta pasar al
                    # siguiente, y "intento" es lo que de verdad ocurrio aqui:
                    # tres en el que durmio y uno en el que no.
                    log.warning(
                        "%s [WARNING] Solicitud [%s]: 429 (tope por minuto) "
                        "en [%s] tras %s intento(s). Cambio de modelo.",
                        _marca(), contrato, modelo_prueba, intento)
                    break
                # Cuota diaria, peticion invalida o modelo inexistente: insistir
                # es perder el tiempo. Se registra y se pasa al respaldo.
                if clase in ("429", "400", "404", "401"):
                    # Fase 18: un 400/404 es del MODELO, no del servicio. Se
                    # marca aqui, igual que en consultar_gemini_con_fallback,
                    # para que la siguiente cadena lo deje al fondo en vez de
                    # volver a gastar una peticion en el. Antes lo marcaba solo
                    # esa otra entrada, y los que llaman a esta funcion
                    # (capa_b, estructurador, lote_consolidado) lo
                    # reintentaban en cada llamada.
                    if clase in ("400", "404"):
                        marcar_invalido(modelo_prueba)
                    log.warning(
                        "%s [WARNING] Solicitud [%s]: %s en [%s] (intento "
                        "%s/%s). No se reintenta un %s.", _marca(), contrato,
                        clase, modelo_prueba, intento, max_intentos, clase)
                    break
                if not reintentar:
                    break
                if intento >= max_intentos:
                    log.warning(
                        "%s [WARNING] Solicitud [%s]: %s persiste en [%s] tras "
                        "%s intentos.", _marca(), contrato, clase,
                        modelo_prueba, max_intentos)
                    break
                espera = espera_base * (2 ** (intento - 1))
                _log_reintento(contrato, intento, espera)
                try:
                    dormir(espera)
                except Exception:
                    pass

    if ultima is not None:
        raise ultima
    raise RuntimeError(
        "Solicitud [%s]: no hay modelo disponible. Se probaron: %s"
        % (contrato, ", ".join(cola) or "(ninguno)"))


class ErrorDeCadena(Exception):
    """
    Se agoto la cola de modelos. NO lleva el mensaje de usuario: lleva los
    DATOS, y es quien los componga el modulo que llamo.

    El motivo es que cada modulo tiene su propio texto para el usuario y sus
    propios contadores. Un unico "fallo de Gemini" aqui obligaria a todos a
    inventar el suyo, y el de un barrido completo es largo de verdad: explica
    cuantos modelos se quedaron sin cuota, cuantos solo saturados, y avisa de
    que el aviso no se marca como visto para que el proximo barrido lo recoja.

    Asi que aqui solo se junta la evidencia:

        eventos  [{"clase": "429", "modelo": "...", "texto": "..."}, ...]
        ultimo   la ultima excepcion, con su tipo y su mensaje

    Y el que llama decide que le cuenta a su usuario.
    """

    def __init__(self, motivo: str, eventos=None, ultimo=None):
        super().__init__(motivo)
        self.motivo = motivo
        self.eventos = list(eventos or [])
        self.ultimo = ultimo

    def modelos_de(self, clase: str) -> list[str]:
        """Los modelos que fallaron de una clase concreta, sin repetir."""
        return list(dict.fromkeys(e.get("modelo", "") for e in self.eventos
                                  if e.get("clase") == clase))

    def texto_ultimo(self) -> str:
        return str(self.ultimo) if self.ultimo is not None else ""


def _config_con_thinking(types, extra: dict, presupuesto, sin_pensar: bool):
    """
    El GenerateContentConfig, con o sin thinking_budget.

    El presupuesto se mete como ESTRUCTURA, no dentro del prompt. Va en la
    config de la llamada porque es ahi donde el modelo lo recibe, y porque
    ponerlo en el prompt no lo limita: solo se lo cuenta como texto.

    Y se mete aqui y no en el modulo que llama, por un motivo concreto: asi el
    modelo de respaldo hereda el limite sin que nadie tenga que acordarse. Si
    el limite se construyera arriba, el dia que se anadiera un modelo nuevo se
    podria olvidar, y ese modelo se comeria el presupuesto entero.
    """
    cfg = dict(extra or {})
    if sin_pensar or presupuesto is None:
        cfg.pop("thinking_config", None)
        return types.GenerateContentConfig(**cfg)
    try:
        cfg["thinking_config"] = types.ThinkingConfig(
            thinking_budget=int(presupuesto))
    except Exception:
        # SDK sin ThinkingConfig, o sin ese campo: se sigue sin el limite
        # explicito en vez de reventar. Es una degradacion, no un fallo: el
        # modelo sigue trabajando, solo que pensando mas.
        cfg.pop("thinking_config", None)
    return types.GenerateContentConfig(**cfg)


def consultar_gemini_con_fallback(prompt: str, contrato: str = "", *,
                                   thinking_budget=None, config_extra=None,
                                   cola=None, respaldo: str = "",
                                   max_intentos: int = MAX_INTENTOS,
                                   esperar=None, continuar=None,
                                   reintentar_sin_thinking: bool = True,
                                   cliente=None, devolver_respuesta: bool = False,
                                   modulo: str = "gemini_conn"):
    """
    LA ENTRADA UNICA. Devuelve (texto, modelo) o levanta ErrorDeCadena.

    Aqui vive toda la politica y en ningun otro sitio:

      · 503 y red -> reintento con backoff 2/4/8, y luego al siguiente modelo
      · 429       -> dos casos. Tope POR MINUTO: backoff 2/4/8 sobre el MISMO
                    modelo, hasta max_intentos, porque bajar el ritmo lo
                    arregla. Tope DIARIO o sin senal: directo al siguiente,
                    sin dormir, que es como siempre: la cuota es por modelo y
                    por dia e insistir no puede funcionar
      · 400       -> un reintento del MISMO modelo sin thinking_budget, que es el
                    fallo mas frecuente y el mas facil de arreglar. UNA vez
                    sola, o seria un bucle infinito
      · 404       -> al siguiente, anotado como incompatible
      · 401       -> nada de reintentar ni de cambiar. La clave esta mal y
                    ningun modelo la va a arreglar

    `continuar` es el cortacircuito. Se consulta ANTES de llamar y ANTES de
    dormir, nunca despues: si otro aviso ya confirmo que la cuota se agoto,
    este no deberia ni despertarse para comprobarlo.
    """
    esperar = esperar or time.sleep
    contrato = contrato or "sin-numero"
    # El cliente se puede INYECTAR, y esa es la via por la que las pruebas
    # meten un doble: seis suites sustituyen gemini_analyzer._get_cliente() y
    # dependen de que la llamada salga por ahi. Si este modulo se fabricara su
    # propio cliente sin mirar, esas seis dejarian de probar nada y seguirian
    # dando verde sin comprobar nada. Por eso el cliente entra por parametro.
    _cliente_inyectado = cliente is not None
    cola = [m for m in (cola or [config.GEMINI_MODEL]) if m]
    if respaldo and respaldo not in cola:
        cola.append(respaldo)
    # Fase 16: fuera los que esta cuenta no puede llamar (sondeo de
    # models.list) y al FONDO los que ya rechazaron la peticion en este
    # proceso. Se hace aqui, una sola vez, antes del primer intento: el
    # objetivo es que un modelo que no existe no consuma ni un intento ni
    # aparezca en el desglose como si hubiera fallado de verdad.
    cola = filtrar_cola(cola, cliente=cliente)
    extra = dict(config_extra or {})
    eventos: list[dict] = []

    try:
        from google import genai
        from google.genai import types
    except ImportError as e:
        raise ErrorDeCadena("el SDK de Gemini no esta instalado: %s" % e)

    ultimo = None
    indice = 0
    # Un SOLO bloque de backoff por llamada, y en el primero que aguanta el 429
    # de ritmo. El encargo pide tres intentos con 2/4/8 "antes de ceder" y
    # despues "una pasada rapida con un modelo secundario": aplicar catorce
    # segundos a cada uno de los seis modelos de la cadena darian 84s y no una
    # pasada rapida. Si el tope es de cuenta, los demas modelos veran el mismo
    # 429 al instante.
    indice_dormido_429 = None
    while indice < len(cola):
        modelo = cola[indice]
        sin_pensar = False
        for intento in range(1, max(1, max_intentos) + 1):
            if continuar is not None and not continuar():
                raise ErrorDeCadena(
                    "cortocircuito: otro aviso ya confirmo que se acabo la "
                    "cuota de Google", eventos, ultimo)
            try:
                # El timeout de red se fija al construir el cliente. Un
                # cliente INYECTADO viene con el suyo, si viene: no se toca,
                # porque si lo creo aqui perderia el doble de la prueba.
                el = (cliente if _cliente_inyectado
                      else _cliente(genai, types, TIMEOUT_MS))
                respuesta = el.models.generate_content(
                    model=modelo,
                    contents=prompt,
                    config=_config_con_thinking(types, extra,
                                                thinking_budget, sin_pensar),
                )
                texto = str(getattr(respuesta, "text", "") or "")
                if texto.strip():
                    if modelo != cola[0]:
                        log.info("%s [INFO] Responde [%s] a traves de [%s].",
                                 _marca(), contrato, modelo)
                    if devolver_respuesta:
                        return texto, modelo, respuesta
                    return texto, modelo
                ultimo = RuntimeError(
                    "Solicitud [%s]: %s devolvio vacio" % (contrato, modelo))
            except Exception as e:
                ultimo = e
                clase = clasificar(e)
                eventos.append({"clase": clase, "modelo": modelo,
                                "texto": str(e)[:200],
                                "intento": intento})
                if clase == "401":
                    raise ErrorDeCadena(
                        "401: Google no reconoce la credencial", eventos,
                        ultimo) from e
                if clase == "400" and reintentar_sin_thinking                         and not sin_pensar and thinking_budget is not None:
                    sin_pensar = True
                    log.info(
                        "%s [INFO] Solicitud [%s]: [%s] rechazo la peticion "
                        "(400). Reintento el MISMO modelo sin thinking_budget "
                        "(%s).", _marca(), contrato, modelo, thinking_budget)
                    continue
                if clase == "400" and reintentar_sin_thinking \
                        and not sin_pensar and thinking_budget is None:
                    sin_pensar = True
                    continue
                # 429 de tope POR MINUTO: el unico 429 que una espera puede
                # arreglar, porque el tope se mide por llamadas y no por dia.
                # Mismo escalon 2/4/8, mismos intentos y el MISMO modelo. Ver
                # es_limite_por_minuto antes de tocar esto.
                if clase == "429" and es_limite_por_minuto(e):
                    # (None, indice) significa: todavia no se ha dormido por
                    # 429 en esta llamada, o se esta dormiendo en el mismo
                    # modelo. En cuanto se pasa al siguiente, cede.
                    if (indice_dormido_429 in (None, indice)
                            and intento < max_intentos):
                        if indice_dormido_429 is None:
                            indice_dormido_429 = indice
                        # El cortacircuito se mira ANTES de dormir, igual que
                        # en el 503: si otro aviso ya confirmo la cuota, este
                        # no gasta ni un segundo mas durmiendo.
                        if continuar is not None and not continuar():
                            raise ErrorDeCadena(
                                "cortacircuito antes de la espera del 429",
                                eventos, ultimo)
                        espera = _backoff(intento)
                        _log_reintento_429(contrato, intento, espera,
                                           max_intentos)
                        try:
                            esperar(espera)
                        except Exception:
                            pass
                        continue
                    if indice + 1 < len(cola):
                        log.warning(
                            "%s [WARNING] Solicitud [%s]: 429 (tope por "
                            "minuto) en [%s] tras %s intento(s). Cambio a [%s].",
                            _marca(), contrato, modelo, intento,
                            cola[indice + 1])
                    break
                if clase in ("429", "400", "404"):
                    # Fase 16: llegar aqui con un 400 o un 404 significa que el
                    # modelo rechazo la peticion DOS veces (la segunda ya sin
                    # thinking_budget) o que directamente no existe. Ese es el
                    # momento de dejar de gastar intentos en el: se marca, y a
                    # partir de la siguiente cadena va al fondo de la cola.
                    #
                    # Solo aqui y no antes: un 400 al primer intento todavia
                    # puede ser thinking_budget, que es un problema de la
                    # peticion y no del modelo, y tirar un modelo por eso es
                    # el error que ya se cometio una vez.
                    if clase in ("400", "404"):
                        marcar_invalido(modelo)
                    if indice + 1 < len(cola):
                        log.warning(
                            "%s [WARNING] Solicitud [%s]: %s en [%s]. Cambio "
                            "a [%s].", _marca(), contrato, clase, modelo,
                            cola[indice + 1])
                    break
                # 503 o fallo de red: transitorio, se insiste con espera.
                if intento < max_intentos:
                    if continuar is not None and not continuar():
                        raise ErrorDeCadena(
                            "cortocircuito antes de la espera", eventos,
                            ultimo)
                    espera = _backoff(intento)
                    log.warning(
                        "%s [WARNING] Error 503 detectado en Solicitud [%s]. "
                        "Aplicando backoff exponencial. Intento %s/%s.",
                        _marca(), contrato, intento, max_intentos)
                    try:
                        esperar(espera)
                    except Exception:
                        pass
                    continue
                break
        indice += 1
        if indice < len(cola):
            # El punto de transicion a contingencia. El modulo que llama decide
            # si esto merece un mensaje propio o solo una linea en el log.
            _log_contingencia(contrato, cola[indice], modulo)

    # La cola se acabo, y hay DOS motivos distintos que no se deben confundir
    # ni en la espera ni en el mensaje. Ver causas_de_eventos.
    #
    #   · Cuota DIARIA -> la pausa de siempre (GEMINI_PAUSA_SEG x 3). Mientras
    #     un aviso duerme, los demas pueden leer el cortacircuito y abandonar
    #     el lote sin gastar su propia cuota en descubrir lo mismo.
    #
    #   · Tope de RITMO (429 por minuto o por tokens) -> NO es cuota: no hay
    #     nada que reponer a medianoche y una espera corta basta para que el
    #     siguiente aviso entre. Antes este caso se etiquetaba igual que el de
    #     arriba, y el barrido se cortaba con mas de 100 llamadas de
    #     presupuesto sin gastar.
    #
    #   · Saturacion (503) o modelos invalidos (400/404) -> no se duerme:
    #     esperar no repone nada y solo alarga el fallo.
    causas_finales = causas_de_eventos(eventos)
    if CAUSA_CUOTA_DIARIA in causas_finales:
        pausa = float(getattr(config, "GEMINI_PAUSA_SEG", 0) or 0) * 3
        if pausa > 0:
            log.warning("%s [WARNING] Solicitud [%s]: la cola entera se quedo "
                        "sin cuota. Pausa %.0fs antes de rendirse.",
                        _marca(), contrato, pausa)
            try:
                esperar(pausa)
            except Exception:
                pass
    elif CAUSA_RITMO in causas_finales:
        _pausa_de_ritmo(esperar, contrato)

    raise ErrorDeCadena(
        "Se agotaron los %d modelos de la cola" % len(cola), eventos, ultimo)


# La ultima pausa de ritmo, con su ventana. Sin este candado, veinte avisos
# en la misma situacion dormirian veinte veces seguidas y el barrido se
# alargaria mas de lo que gana.
_ULTIMA_PAUSA_RITMO = 0.0
_LOCK_PAUSA_RITMO = threading.Lock()


def _pausa_de_ritmo(esperar, contrato: str) -> None:
    """
    Pausa corta cuando TODO fallo por tope de ritmo, una vez por ventana.

    Es el "pausa corta y reintenta" del encargo, aplicado en el sitio donde
    se sabe que la cola entera se acabo. Se limita a una pausa por
    GEMINI_PAUSA_RITMO_SEG para que un lote grande no se convierta en media
    hora de sueno acumulado: la idea es darle al limite de ritmo tiempo de
    bajar, no esperar a que se cure.
    """
    global _ULTIMA_PAUSA_RITMO
    pausa = float(getattr(config, "GEMINI_PAUSA_RITMO_SEG", 0) or 0)
    if pausa <= 0:
        return
    with _LOCK_PAUSA_RITMO:
        ahora = time.time()
        if ahora - _ULTIMA_PAUSA_RITMO < pausa:
            return
        _ULTIMA_PAUSA_RITMO = ahora
    log.warning(
        "%s [WARNING] Solicitud [%s]: 429 de RITMO (no de cuota) en toda la "
        "cola. Pausa %.0fs y el siguiente aviso vuelve a probar.",
        _marca(), contrato, pausa)
    try:
        esperar(pausa)
    except Exception:
        pass


def _log_contingencia(contrato: str, modelo: str, modulo: str) -> None:
    log.info(
        "%s [INFO] Modulo %s transicionando a politica de contingencia para "
        "contrato [%s]: [%s].", _marca(), modulo, contrato, modelo)


def limpiar_cache(clave: str) -> None:
    """
    Quita el centinela de fallo de la cache para esta clave.

    Se llama cuando la llamadaha tenido exito. Sin esto, un fallo anterior
    quedaarchivado y el siguiente /pdf lee "fallo cacheado" y se rinde sin
    volver a preguntar, aunque la API este bien.
    """
    if not clave:
        return
    try:
        import store
        store.guardar_estructura(clave, {}, "")
        log.info("%s [INFO] Cache de fallo limpiada para [%s].",
                 _marca(), clave[:40])
    except Exception as e:
        log.warning("%s [WARNING] No se pudo limpiar la cache de [%s]: %s",
                    _marca(), clave[:40], e)