"""
scanner.py - Orquesta el barrido: trae, filtra, puntua, analiza y notifica.
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import autocalibracion
import complejidad
import config
import filters
import gemini_analyzer
import gemini_conn
import prioridad
import quota
import sam_api
import store
import strategy_config
import telegram_notify

log = logging.getLogger("kyomoto.scanner")

# Errores que no son culpa de Gemini y hay que reportar aunque el escaneo continue.
FALLOS_IGNORADOS = ()

# Cuantos avisos se han descartado por veto, y con que motivo. Vive aqui y
# no en el return porque el veto se aplica en dos sitios distintos (el
# pre-puntaje por titulo y el bucle con descripcion) y los dos son codigo
# suelto dentro de escanear(): leer la cuenta despues desde puntuadas daria
# cero siempre, porque los vetados nunca llegan a puntuadas.
DESCARTE_POR_MOTIVO: dict[str, int] = {}

# Log de detalle de los descartes de ESTE barrido (Fase 4).
#
# DESCARTE_POR_MOTIVO solo cuenta, y con eso alcanza para el resumen, pero no
# para saber QUE se cayo ni POR QUE, que es lo que el meta-analisis necesita
# para distinguir un veto justo de un castigo por palabra ambigua en un
# articulo COTS legitimo.
#
# Acotado a MAX_DESCARTE_LOG: un barrido con 800 descartes no arrastra 800
# lineas al pipeline de IA, y las primeras -las del pre-puntaje- son las que
# mas interesan, porque van sin descripcion y por eso son las mas propensas
# al falso positivo.
DESCARTE_LOG: list[dict] = []
MAX_DESCARTE_LOG = 120

# Fase 23: motivos que la WHITELIST RECHAZO al salir al resumen.
#
# Se llevan aparte y no dentro de DESCARTE_POR_MOTIVO a proposito: la
# lista se aplica en la FRONTERA DE SALIDA (`resumen["descarte_motivo"]`)
# y no al contar, por dos razones. Primero, porque el contador interno
# tiene contrato propio desde la Fase 4: `_contar_descarte` tiene que
# seguir apuntando lo que le llegue, que es como se depura una lista. Y
# segundo, porque lo que hay que proteger es lo que SALE, que es lo que
# luego leen el meta-analisis, la autocalibracion y la ficha de Telegram.
#
# Solo sirven para ver en el log que algo llego con un nombre que nadie
# reconoce, que es la unica forma de enterarse de que hay que anadirlo a
# `store.MOTIVOS_DESCARTE_PERMITIDOS`.
DESCARTE_MOTIVO_RECHAZADO: dict[str, int] = {}

# Fase 23: estado del PRE-FILTRO barato.
#
# Dos diccionarios y no uno, y la razon es que en modo sombra la
# diferencia entre "lo que se corto" y "lo que se habria cortado" es
# exactamente la pregunta que hay que responder: si `sombra` cuenta algo
# que `cortes` no, el pre-filtro se esta comiendo un aviso que el
# pipeline normal dejaria pasar. El flag de modo sombra vive en
# `config.PREFILTRO_SOMBRA`; estos dos son la cuenta, no el interruptor.
PREFILTRO_CORTES: dict[str, int] = {}
PREFILTRO_SOMBRA_CORTES: dict[str, int] = {}

# Desglose del embudo: de donde a donde baja el numero de avisos.
#
# Existe porque el reporte salia como caja negra. En produccion se vio:
#
#     Pasaron el filtro: 40   ->   Analizados por IA: 0
#     Barrido sin oportunidades
#
# y no estaba claro en que tramo se frenaban los 40. Cada tramo tiene su
# contador aqui, y `resumen["embudo"]` los exporta para que el mensaje los
# muestre. Sin esto, un 0 es indistinguible de "hoy no habia nada bueno".
#
# Los tramos, en el orden en que se aplican:
#   traidas       avisos que SAM.gov devolvio en la ventana
#   ya_vistos     ya estan en licitaciones_procesadas (cache / dedup)
#   naics         veto de NAICS (servicios, no venta de bienes)
#   fecha         sin fecha limite legible o ya vencido
#   sin_titulo    sin titulo
#   puntaje       pasaron los tres vetos pero no llegaron a PUNTAJE_MINIMO
#   duplicados    mismo titulo/pedido ya visto en este barrido
#   valor         fuera del rango USD MIN_USD..TOPE_USD
#   complejidad   veto de complejidad/riesgo (high_complexity_defense)
#   sin_texto     sin descripcion y sin metadatos que la cubran
#   reserva       ya tenian cupo reservado hoy (reintento tras un fallo)
#   puntuales     lo que llego de verdad al bloque de analisis
#   analizadas    lo que se sometio a Gemini
EMBUDO: dict[str, int] = {}

# Avisos ya contados en ESTE barrido.
#
# Hace falta porque cada aviso se puntua DOS veces: el pre-puntaje por titulo,
# que corre antes de bajar descripciones porque bajar una cuesta una peticion,
# y luego el bucle principal con la descripcion ya en la mano. Sin esta
# memoria, un veto que se dispara en los dos sitios suma dos.
#
# Medido con un catalogo de 12 avisos de los que 4 eran de defensa: el filtro
# estaba bien (pasaban 8, los 8 buenos) pero el log decia 8 descartes en vez
# de 4. Un contador que duplica es peor que uno que no existe, porque es el
# numero con el que se decide si el filtro funciona o esta comiendose el
# catalogo.
_DESCARTE_VISTOS: set[str] = set()


def _naics_seguro(opp: dict) -> str:
    """
    Prefijo NAICS de 3 digitos del aviso, "" si no viene.

    Existe para que el detalle del barrido -y con el, el paquete de la
    Fase 4- no pueda tumbarse por un campo raro. naics_de ya no lanza, pero
    aqui se envuelve igual porque esto corre dentro de una comprension de
    lista, donde una excepcion se llevaria el resumen entero por delante.
    """
    try:
        return str(filters.naics_de(opp) or "").strip()[:3]
    except Exception:
        return ""


def limpiar_descarte() -> None:
    """Empieza un barrido nuevo con la cuenta a cero."""
    DESCARTE_POR_MOTIVO.clear()
    DESCARTE_LOG.clear()
    DESCARTE_MOTIVO_RECHAZADO.clear()
    PREFILTRO_CORTES.clear()
    PREFILTRO_SOMBRA_CORTES.clear()
    _DESCARTE_VISTOS.clear()
    EMBUDO.clear()


def sumar(tramo: str, n: int = 1) -> None:
    """Suma `n` unidades al tramo del embudo. Nunca lanza.

    El embudo es observabilidad, no logica de negocio: un contador que no
    pueda contar tiene que quedarse corto, no tumbar el barrido.
    """
    try:
        EMBUDO[tramo] = EMBUDO.get(tramo, 0) + max(0, int(n))
    except Exception:
        pass


def _contar_descarte(motivos: list, notice_id: str = "",
                     opp: dict | None = None) -> None:
    """
    Suma una unidad al motivo de veto que corresponda, UNA vez por aviso.

    Idempotente: llamarla dos veces con el mismo notice_id no suma la segunda.

    Fase 4: si ademas llega `opp`, se guarda titulo, PSC, NAICS y motivo en
    DESCARTE_LOG, que es lo que luego se empaqueta para el meta-analisis. El
    parametro nuevo es opcional y las llamadas antiguas siguen haciendo
    exactamente lo mismo de siempre.
    """
    nid = str(notice_id or "").strip()
    if nid and nid in _DESCARTE_VISTOS:
        return
    if nid:
        _DESCARTE_VISTOS.add(nid)
    for m in motivos:
        if m.startswith("-100") or ": " in m:
            _clave = m.split(":")[0].strip()
            if "veto" in m or "high_complexity" in m or "sin titulo" in m \
                    or "Fecha limite" in m or "NAICS" in m:
                DESCARTE_POR_MOTIVO[_clave] = \
                    DESCARTE_POR_MOTIVO.get(_clave, 0) + 1
                if isinstance(opp, dict) and len(DESCARTE_LOG) < MAX_DESCARTE_LOG:
                    try:
                        naics = filters.naics_de(opp)
                    except Exception:
                        naics = ""
                    DESCARTE_LOG.append({
                        "notice_id": nid,
                        "titulo": str(opp.get("title") or "").strip()[:120],
                        "psc": str(opp.get("classificationCode") or "").strip()[:10],
                        "naics": str(naics or "").strip()[:12],
                        "motivo": str(m)[:90],
                    })
            return


def _log(txt: str) -> None:
    print(f"{datetime.now().strftime('%H:%M:%S')} {txt}", flush=True)


def _embudo_puntaje(motivos: list) -> None:
    """
    Clasifica un aviso que no llego al piso de puntaje, UNA vez.

    Se separa `complejidad` de `puntaje` porque no dicen lo mismo: `puntaje`
    es "no parece producto", mientras que `complejidad` es "parece producto
    pero es una trampa militar/naval". Que el segundo se pierda dentro del
    primero hace que un barrido con 30 trampas se lea como "30 avisos que no
    eran producto", que es exactamente la confusion que hay que evitar.

    Solo se cuenta aqui, en el bucle que recorre `candidatas` completo: el
    pre-puntaje por titulo evalua esos mismos avisos otra vez y contarlos en
    los dos sitios duplicaria el numero.
    """
    texto = " | ".join(str(m) for m in motivos)
    if "high_complexity" in texto:
        sumar("complejidad")
    else:
        sumar("puntaje")


# Nombre legible de cada tramo del embudo, en el mismo orden en que se
# aplican. Vive aqui y no en kyo.py: las etiquetas describen contadores que
# solo existen en este modulo, y separarlas seria dejar la mitad del
# vocabulario en cada archivo.
ETIQUETAS_EMBUDO: list[tuple[str, str]] = [
    ("ya_vistos", "ya analizados antes"),
    ("naics", "veto NAICS"),
    ("fecha", "fecha vencida o ilegible"),
    ("sin_titulo", "sin titulo"),
    ("puntaje", "bajo el piso de puntaje"),
    ("complejidad", "complejidad/riesgo alto"),
    ("valor", "fuera del rango USD"),
    ("estructura", "contrato marco / no por precio"),
    ("duplicados", "duplicados por titulo"),
    ("sin_texto", "sin descripcion todavia"),
    ("reserva", "cupos ya reservados hoy"),
    ("ia_pausa", "IA en pausa por fallos"),
]


def desglose_embudo(resumen: dict | None = None) -> str:
    """
    Los tramos que dejaron avisos, como una linea para el mensaje de Telegram.

    Solo los distintos de cero: un "veto NAICS x0" no explica nada, y con
    barridos cada 2 h cada linea de mas son 12 al dia de ruido. Devuelve ""
    cuando no hay nada que decir, que es lo que hace en los retornos tempranos
    (SAM caido, sin candidatos) donde todavia no corrio ningun filtro.
    """
    emb: dict = dict(EMBUDO)
    emb.update((resumen or {}).get("embudo") or {})
    partes = [
        f"{etiqueta} x{int(emb.get(clave) or 0)}"
        for clave, etiqueta in ETIQUETAS_EMBUDO
        if int(emb.get(clave) or 0)
    ]
    if not partes:
        return ""
    return "Sin analizar: " + ", ".join(partes)


def _publicar_embudo(resumen: dict) -> None:
    """
    Vuelca el desglose al resumen, en forma de dict y en forma de linea.

    Se llama antes de CADA `return resumen`, tambien en los retornos
    tempranos. Sin esto, los caminos mas interesantes -SAM caido, todos
    vetados por NAICS, nadie sobre el piso de puntaje- devuelven un resumen
    sin desglose, que es justamente donde mas hace falta saber a donde se
    fueron los avisos.
    """
    emb: dict = dict(EMBUDO)
    emb["traidas"] = resumen.get("traidas", 0)
    emb["candidatas"] = resumen.get("candidatas", 0)
    emb["puntuales"] = resumen.get("puntuales", 0)
    emb["analizadas"] = resumen.get("analizadas", 0)
    resumen["embudo"] = emb
    resumen["embudo_texto"] = desglose_embudo(resumen)


# Las etiquetas de hard_reject que traen cifras o un token variable. Se
# listan aqui y no se deducen de la frase porque el motivo esta escrito
# para un humano que lee UN aviso, con su HIMARS y sus 3 dias concretos.
_ETIQUETAS_HARD_REJECT = (
    "oficina de alto riesgo",
    "PSC de armamento o defensa",
    "palabra clave de defensa",
    "clausula de alta friccion",
    "arquetipo de servicio u obra",
    "sin Small Business Set-aside",
    "cierre demasiado pronto",
    "presupuesto no publicado",
    "sin fecha de cierre verificable",
    "sin ganancia neta verificable",
    "registro no legible",
    "no se pudo validar",
)


def _clave_hard_reject(motivo: str) -> str:
    """
    La REGLA de hard_reject que fallo, a partir de su frase completa.

    Siete avisos bloqueados con siete cifras distintas son UNA regla en el
    resumen, no siete. Lo que no se reconoce se devuelve tal cual y
    recortado: inventar una etiqueta para un motivo nuevo seria ocultarlo,
    no agruparlo.
    """
    m = str(motivo or "").strip()
    if not m:
        return ""
    if m.startswith("ganancia neta"):
        if "mayor que el contrato" in m:
            return "ganancia mayor que el contrato (cifra inflada)"
        return "ganancia neta por debajo del minimo"
    for etiqueta in _ETIQUETAS_HARD_REJECT:
        if m.startswith(etiqueta):
            return etiqueta
    return m[:60]


def resumen_ciclo(resumen: dict | None = None) -> str:
    """
    El resumen estadistico de FIN DE CICLO (Fase 15, requisito 4).

    Existe porque el reporte anterior era un numero suelto ("SAM.gov
    devueltos: 412 | Pasaron filtro: 40") y no respondia la pregunta de
    verdad: ¿por que entro o salio CADA licitacion? Aqui salen, en el
    orden en que se aplican, las descargadas, las ya vistas, las que se
    cayo cada regla de filtro, las que se cayo cada regla de hard_reject,
    y cuantas llegaron a la IA y a Telegram.

    Es observabilidad, no logica: NUNCA lanza. Un resumen que revienta
    dentro del ciclo no puede ser el motivo de que el ciclo falle, asi que
    cualquier excepcion devuelve una linea que lo dice.
    """
    try:
        r = resumen or {}
        emb: dict = dict(EMBUDO)
        emb.update(r.get("embudo") or {})
        descartes = dict(r.get("descarte_motivo") or {})
        duros = dict(r.get("hard_reject_motivo") or {})

        def _n(clave: str) -> int:
            try:
                return int(emb.get(clave) or 0)
            except (TypeError, ValueError):
                return 0

        filas: list[str] = ["=== Resumen del ciclo ==="]
        filas.append(f"Descargadas de SAM.gov: {int(r.get('traidas') or 0)}")
        filas.append(f"  ya vistas (cache): {_n('ya_vistos')}")
        for clave, etiqueta in ETIQUETAS_EMBUDO:
            if clave == "ya_vistos":
                continue
            n = _n(clave)
            if n:
                filas.append(f"  {etiqueta}: {n}")
        if descartes:
            filas.append("Descartadas por regla de filtro:")
            for k, v in sorted(descartes.items(), key=lambda kv: -kv[1]):
                filas.append(f"  {k}: {int(v)}")
        filas.append(f"Pasaron el filtro: {int(r.get('puntuales') or 0)}")
        filas.append(f"Pasaron a analisis LLM: {int(r.get('analizadas') or 0)}")
        filas.append(f"Viables dictados por la IA: {int(r.get('viables') or 0)}")
        n_duros = int(r.get("hard_reject") or 0)
        if n_duros or duros:
            filas.append(f"Descartadas por hard_reject: {n_duros}")
            for k, v in sorted(duros.items(), key=lambda kv: -kv[1]):
                filas.append(f"  {k}: {int(v)}")
        filas.append(f"Alertas Telegram: {int(r.get('notificadas') or 0)}")
        return "\n".join(filas)
    except Exception as e:  # observabilidad: jamas puede tumbar el ciclo
        return f"=== Resumen del ciclo ===\n(no disponible: {type(e).__name__})"


def _traer_candidatos(dias: int) -> tuple[list[dict], int, int]:
    """
    Fase A: trae de la API y descarta con NAICS + titulo solamente.
    No baja descripciones todavia: son la parte cara de la API.
    """
    vistos = store.ids_procesados()
    crudos: list[dict] = []
    total = 0
    ya_vistos = 0
    stats: dict = {}
    for opp in sam_api.barrer(dias, stats=stats, indice_psc=True):
        total += 1
        nid = opp.get("noticeId")
        if not nid:
            continue
        if nid in vistos:
            # Contado AQUI y no devuelto como len(vistos): lo que hace falta
            # para el embudo es "cuantos de ESTE barrido ya estaban hechos",
            # no el tamano historico de la tabla, que solo crece y nunca
            # explica nada.
            ya_vistos += 1
            continue
        # El veto por NAICS es gratis y elimina la mayoria.
        if filters.es_bien_por_naics(opp) is False:
            sumar("naics")
            continue
        if sam_api.dias_restantes(opp) < 0:
            sumar("fecha")
            continue
        if not str(opp.get("title") or "").strip():
            sumar("sin_titulo")
            continue
        crudos.append(opp)

    sumar("ya_vistos", ya_vistos)

    # Si NINGUN bloque se pudo leer, esto no es "un dia tranquilo": es SAM.gov
    # caido o la clave rechazada. Hay que decirlo, no devolver cero y sonreir.
    if stats.get("bloques_ok", 0) == 0 and stats.get("bloques_error", 0) > 0:
        raise sam_api.SamError(
            f"SAM.gov no devolvio ni un bloque de {stats['bloques_error']} "
            f"intentos. Ultimo error: {stats['errores'][0] if stats['errores'] else 'desconocido'}"
        )

    return crudos, total, ya_vistos


def _ya_sin_texto(opp: dict) -> bool:
    """Ya se consulto a SAM.gov por este aviso y respondio que no hay texto."""
    import store

    return store.descripcion_consultada(opp["noticeId"]) and not store.leer_descripcion(
        opp["noticeId"]
    )


def _sin_texto_en_ventana(candidatos: list) -> int:
    """
    Cuantos de estos candidatos ya se saben sin descripcion.

    Solo mira la ventana que se va a usar: recorrer los 600 candidatos de cada
    barrido para consultar la cache uno por uno no compensa, y aqui solo hace
    falta una estimacion para abrir la ventana un poco mas.
    """
    import store

    n = 0
    for _, o in candidatos[:60]:
        nid = o["noticeId"]
        if store.descripcion_consultada(nid) and not store.leer_descripcion(nid):
            n += 1
    return n


def _bajar_descripciones(candidatos: list[dict]) -> dict[str, str]:
    """
    Baja el texto real de los candidatos que quedan, con cache.

    Importante por cuota: la API de SAM.gov tiene tope de peticiones por dia.
    Antes Kyomoto bajaba MAX_DESCRIPCIONES (40) descripciones en cada barrido,
    y con barridos cada 2h eso son ~480 peticiones diarias solo en descripciones.
    Ahora:
      - se consulta la cache primero (cuesta 0 peticiones)
      - solo se baja lo que falta
      - lo que se baja se guarda para el siguiente barrido

    Ojo: ~50% de los avisos devuelven 404 'Description Not Found' (medido:
    24 de 45). Pasa sobre todo con Award Notice y los Pre-solicitation. Se
    maneja como texto vacio: el titulo suele bastar para el pre-filtro.
    """
    import store

    pendientes: list[dict] = []
    descripciones: dict[str, str] = {}
    sin_texto = 0
    for o in candidatos:
        nid = o["noticeId"]
        # Primero se pregunta si ya se consulto. Si ya se hizo y salio vacia
        # (SAM.gov devuelve 404 para mas de la mitad de los avisos), no se
        # vuelve a pagar la peticion: se cuenta aparte y se sigue. Antes se
        # repreguntaban en cada barrido, para siempre.
        if store.descripcion_consultada(nid):
            descripciones[nid] = store.leer_descripcion(nid)
            if not descripciones[nid]:
                sin_texto += 1
        else:
            pendientes.append(o)

    if sin_texto:
        _log(
            f"{sin_texto} de {len(candidatos)} sin descripcion en SAM.gov "
            f"(404 de la propia API; se saltan sin gastar peticiones)"
        )

    if not pendientes:
        _log(f"Las {len(descripciones)} descriciones salieron de la cache (0 peticiones)")
        return descripciones

    _log(f"Bajando {len(pendientes)} descripciones nuevas (SAM.gov tiene tope diario)")

    def bajar(o):
        # Se pasa el aviso entero: si la busqueda ya trajo el texto de la
        # descripcion, obtener_descripcion lo devuelve sin gastar una
        # peticion del tope diario. Antes se pedia siempre, y esa peticion es
        # exactamente el recurso que se agota ("SAM.gov me dijo que me calle").
        # Con la URL que trae de normal, el comportamiento es identico.
        #
        # El semaforo es el de sam_api, de 5 en 5 (MAX_DESCARGAS_CONCURRENTES).
        # Antes el pool se abria con WORKERS=8 sin ninguna limite real mas alla
        # de eso, y 8 descargas del mismo dominio a la vez es justo lo que hace
        # que GSA te tire un 429 o te bloquee la IP. Con Render, cuya IP es
        # dinamica, un bloqueo dura hasta que cambia la IP.
        with sam_api._DESCARGAS:
            return o["noticeId"], (sam_api.obtener_descripcion(o["noticeId"], o) or "")

    # El pool no puede tener mas hilos que el semaforo permite, o los
    # hilos sobrantes se quedan esperando y no hacen nada. Se deja el
    # semaforo como el limite real y el pool algo mas holgado.
    with ThreadPoolExecutor(
        max_workers=max(config.WORKERS, config.MAX_DESCARGAS_CONCURRENTES)
    ) as pool:
        for fut in as_completed({pool.submit(bajar, o): o for o in pendientes}):
            try:
                nid, texto = fut.result()
            except Exception as e:
                log.warning("descripcion fallo: %s", e)
                continue
            descripciones[nid] = texto
            store.cache_descripcion(nid, texto)

    return descripciones


def _pasa_el_bloqueo(item) -> bool:
    """
    ¿Este par (puntos, analisis) puede salir?

    Sin la clave `hard_reject` pasa, y no es una grieta sino
    retrocompatibilidad: los registros guardados antes de la Fase 13 y los
    analisis fabricados por los tests no la traen, y no poder evaluar un
    dato que todavia no existe no puede ser motivo de silenciarlos.
    Un item que no se puede leer no pasa.
    """
    try:
        a = item[1]
        motivo = str((a or {}).get("hard_reject") or "").strip()
    except Exception:
        return False
    return not motivo


def _pasa_el_score(item) -> bool:
    """
    ¿Este par (puntos, analisis) alcanza TELEGRAM_MIN_SCORE? (Fase 21)

    Misma filosofia que `_pasa_el_bloqueo`: solo se corta cuando el dato
    EXISTE y no llega. Sin `diagnostico`, sin clave `score` o con un valor
    ilegible se pasa, porque no poder leer un dato que aun no existe no
    puede ser motivo de silenciar un aviso. Umbral en 0 o negativo apaga
    la puerta y vuelve al comportamiento anterior.
    """
    try:
        a = item[1]
        # `_diag` acepta el analisis completo y el diagnostico ya
        # aplanado (Fase 22), que es como se prueba el enrutamiento.
        diag = _diag(a)
        if not diag or "score" not in diag:
            return True
        bruto = diag.get("score")
        if isinstance(bruto, bool) or not isinstance(bruto, (int, float)):
            return True
        umbral = int(getattr(config, "TELEGRAM_MIN_SCORE", 0) or 0)
    except Exception:
        return False
    if umbral <= 0:
        return True
    return int(bruto) >= umbral


def filtrar_notificables(viables: list) -> list:
    """
    Los avisos que SI pueden salir a Telegram (Fase 13).

    `viables` es lo que dicto la IA. Esto devuelve los que ademas pasan el
    bloqueo duro Y el umbral de score (Fase 21), en el MISMO orden, para
    que el recorte posterior a MAX_NOTIFICACIONES siga eligiendo por margen
    neto entre los que realmente se pueden notificar.

    Por que el filtro va ANTES de recortar y no en el bucle de envio: si
    va despues, un lote de bloqueados se come los cupos de notificacion y
    avisos sanos se quedan sin mandar sin que el tope lo diga. Un aviso
    bloqueado no ocupa plaza.
    """
    return [item for item in viables
            if _pasa_el_bloqueo(item) and _pasa_el_score(item)]


# ---------------------------------------------------------------------------
# Fase 23: PRE-FILTRO barato, antes del pliego pesado.
#
# Tres cortes que se resuelven con lo que ya esta en memoria, y el orden
# en que se aplican es el orden en que cuestan:
#
#   1) vencida              gratis (ya se comprobaba en la API);
#   2) set-aside / obra     gratis SI es solo con el titulo, y es donde
#                           de verdad se ahorran las descargas;
#   3) CLIN fuera de rango  cuesta el texto que ya se tiene.
#
# El punto 2 es el delicado, y por eso `_prefiltro_metadata` trabaja
# sobre una copia del aviso SIN `description_original`. La razon es
# aritmetica y no estetica: `filters.exclusion_ingesta(opp, desc)` mira
# `desc` o `description_original`, y ninguno de los dos esta garantizado
# de ser un subconjunto de lo que luego se descarga. Con el titulo, la
# capa que corre aqui es un SUBCONJUNTO estricto de la que corre mas
# abajo dentro del bucle, asi que:
#
#   - lo que el pre-filtro corta, el bucle lo habria cortado igual;
#   - lo que el pre-filtro deja, sigue llegando a `exclusion_ingesta`.
#
# Es decir: ahorra descargas sin cambiar NINGUN resultado. Esa es la
# garantia, y es por construccion. `PREFILTRO_SOMBRA` existe por si aun
# asi se quiere ver en produccion, barrido tras barrido, que la cuenta
# de "lo que se habria cortado" no crece por un motivo que nadie ve.
# ---------------------------------------------------------------------------
_PREDETALLE = {
    "vencida": "fecha de cierre ya pasada",
    "set_aside": "set-aside reservado a una certificacion que L.A.M.B. no posee",
    "obras": "obra civil / servicio presencial solo por el titulo",
}


def _prefiltro_metadata(opp: dict) -> str:
    """
    El motivo por el que ESTE aviso se cae solo con metadata, o "".

    Determinista, sin red, sin descargas y SIN Efectos secundarios: no
    cuenta nada ni marca nada, para que los dos sitios que la llaman (el
    filtro de descargas y el bucle de analisis) puedan decidir que hacer
    con el resultado. Nunca lanza.
    """
    if not isinstance(opp, dict):
        return ""
    try:
        if not getattr(config, "PREFILTRO_ACTIVO", True):
            return ""
        if getattr(config, "PREFILTRO_VENCIDAS", True):
            if sam_api.dias_restantes(opp) < 0:
                return "vencida"
        if not (getattr(config, "PREFILTRO_SET_ASIDE", True)
                or getattr(config, "PREFILTRO_SENAS_OBRA", True)):
            return ""
        # Copia SIN `description_original`: ver comentario arriba.
        meta = dict(opp)
        meta.pop("description_original", None)
        etiqueta, _ = filters.exclusion_ingesta(meta, "")
        if etiqueta == config.EXCLUDED_SET_ASIDE_TAG and \
                getattr(config, "PREFILTRO_SET_ASIDE", True):
            return "set_aside"
        if etiqueta == config.EXCLUDED_SERVICE_TAG and \
                getattr(config, "PREFILTRO_SENAS_OBRA", True):
            return "obras"
    except Exception:                             # pragma: no cover
        return ""
    return ""


def prefiltro_barato(opp: dict, desc: str = "") -> tuple[str, str]:
    """
    (motivo, detalle) del corte barato de ESTE aviso, o ("", "").

    Es la forma COMPLETA, metadata mas rango de CLIN. El rango de CLIN
    solo se aplica cuando ya hay texto: "0 CLIN encontrados" sobre una
    cadena vacia no es un pliego con cero lineas, es un PDF que no se
    pudo leer, y cortar ahi seria tirar avisos buenos por no haber
    podido leerlos. Con ambos limites en 0, que es el defecto, no se
    aplica ninguno.

    Nunca lanza.
    """
    if not isinstance(opp, dict):
        return "", ""
    try:
        if not getattr(config, "PREFILTRO_ACTIVO", True):
            return "", ""
    except Exception:                             # pragma: no cover
        return "", ""

    motivo = _prefiltro_metadata(opp)
    if motivo:
        return motivo, _PREDETALLE.get(motivo, motivo)

    try:
        minimo = int(getattr(config, "PREFILTRO_CLINS_MIN", 0) or 0)
        maximo = int(getattr(config, "PREFILTRO_CLINS_MAX", 0) or 0)
    except (TypeError, ValueError):               # pragma: no cover
        minimo = maximo = 0
    if (minimo or maximo) and str(desc or "").strip():
        try:
            import friction_engine as _fe
            n = int(_fe.contar_clins(desc))
        except Exception:                         # pragma: no cover
            return "", ""
        if maximo > 0 and n > maximo:
            return "clins_max", f"{n} CLIN, tope {maximo}"
        if minimo > 0 and n < minimo:
            return "clins_min", f"{n} CLIN, piso {minimo}"
    return "", ""


def _apuntar_prefiltro(motivo: str, sombra: bool) -> None:
    """Suma el corte del pre-filtro a la cuenta que corresponda."""
    if not motivo:
        return
    destino = PREFILTRO_SOMBRA_CORTES if sombra else PREFILTRO_CORTES
    destino[motivo] = destino.get(motivo, 0) + 1


def _prefiltro_en_sombra() -> bool:
    """El pre-filtro esta solo observando? Nunca lanza."""
    try:
        return bool(getattr(config, "PREFILTRO_SOMBRA", False))
    except Exception:                             # pragma: no cover
        return False


def resumen_prefiltro() -> dict:
    """
    El bloque `resumen["prefiltro"]`, con la MISMA forma siempre.

    Se publica aunque el pre-filtro este apagado, y con `activo`/`sombra`
    dentro: un resumen que desaparece cuando la funcion esta off no
    permite distinguir "no corto nada" de "no estaba encendido".
    """
    try:
        activo = bool(getattr(config, "PREFILTRO_ACTIVO", True))
        sombra = bool(getattr(config, "PREFILTRO_SOMBRA", False))
    except Exception:                             # pragma: no cover
        activo, sombra = True, False
    return {
        "activo": activo,
        "sombra": sombra,
        "cortados": sum(int(v) for v in PREFILTRO_CORTES.values()),
        "sombra_cortes": sum(int(v) for v in PREFILTRO_SOMBRA_CORTES.values()),
        "motivos": dict(PREFILTRO_CORTES),
        "motivos_sombra": dict(PREFILTRO_SOMBRA_CORTES),
    }


# ---------------------------------------------------------------------------
# Fase 22: cortes por COMPUERTA, memoria de descartes y enrutamiento.
#
# Un aviso que cae por TURNKEY_TRAP, AMENDMENT_HOLD o QTY_CONFLICT ya no
# llega a `notificables` (su score queda por debajo del umbral de la
# Fase 21, que es para lo que esta disenado). El problema es que entonces
# desaparece en silencio: no sale a Telegram, no queda en el embudo y en
# el proximo barrido vuelve a caer igual, sin que nadie se entere de que
# hay una cola de basura que se repite.
#
# Aqui se recogen esos cortes, se les pone HUELLA (aviso + motivo +
# contenido) para no re-alertar basura identica, y se mandan al canal de
# auditoria si esta configurado. Con los canales vacios, que es el
# defecto, no cambia NADA de lo que hoy sale: el corte solo se cuenta en
# el resumen y se apunta al log.
# ---------------------------------------------------------------------------


def _diag(a) -> dict:
    """
    El diagnostico de un analisis, o {}. Nunca lanza.

    Acepta DOS formas y las dos hacen falta: el analisis completo, donde
    el juicio esta en la clave `diagnostico` (que es como viaja en la
    ficha y en la base), y un `Diagnostico` ya aplanado con `a_dict()`,
    que es como se prueba aqui y como se pasa por JSON. Sin la segunda,
    `es_listo_para_rfq(D.a_dict())` devolveria siempre False y el
    enrutamiento mandaria todo al canal principal sin decir por que.
    """
    try:
        if not isinstance(a, dict):
            return {}
        d = a.get("diagnostico")
        if isinstance(d, dict) and d:
            return d
        # Un Diagnostico aplanado: tiene `verdict` y no trae `diagnostico`
        # dentro (un analisis SIEMPRE trae la clave, aunque este vacia).
        if "diagnostico" not in a and "verdict" in a:
            return a
        return {}
    except Exception:                          # pragma: no cover
        return {}


def _tupla(d: dict, clave: str) -> list[str]:
    v = d.get(clave)
    if not isinstance(v, (list, tuple)):
        return []
    return [str(x).strip() for x in v if str(x).strip()]


def descalificadores(a) -> list[str]:
    """Las compuertas cerradas de este aviso (Fase 22)."""
    return _tupla(_diag(a), "disqualifiers")


def advertencias(a) -> list[str]:
    """Los avisos del broker de este aviso (Fase 22)."""
    return _tupla(_diag(a), "warnings")


def es_listo_para_rfq(a) -> bool:
    """
    Es RFQ_READY de VERDAD? (candidato, sin compuertas, sin avisos).

    Es el criterio de enrutamiento al canal `shortlist`: un aviso con un
    solo warning no sale ahi, porque la shortlist es para lo que se puede
    mandar al cliente sin revisar nada. Los registros antiguos, que no
    traen ni `disqualifiers` ni `warnings`, cuentan como limpios: no
    poder leer un dato que aun no existe no puede ser motivo de apartar
    un aviso que hasta aqui iba solo.
    """
    try:
        d = _diag(a)
        if not d:
            return False
        if d.get("disqualifiers") or d.get("warnings"):
            return False
        if d.get("verdict") != "CANDIDATE_RFQ":
            return False
        return d.get("rfq_habilitado") is not False
    except Exception:                          # pragma: no cover
        return False


def _firma_del_analisis(a) -> dict:
    """
    La firma de cambios del pliego en ESTE analisis, o {}. Nunca lanza.

    Se busca arriba y dentro de `diagnostico` porque las dos formas
    circulan: la nueva la escribe `_analizar` en la raiz, y una llamada
    directa a `_diagnostico` solo la trae dentro. Vacio (y no None) cuando
    no hay: una firma ausente no se compara, que es distinto de un cambio.
    """
    d = a if isinstance(a, dict) else {}
    f = d.get("firma_cambios")
    if not isinstance(f, dict) or not f:
        diag = d.get("diagnostico")
        if isinstance(diag, dict):
            f = diag.get("firma_cambios")
    return f if isinstance(f, dict) and f else {}


def corte_por_friccion(viables: list, notificables: list) -> list[dict]:
    """
    Los avisos que cayeron por COMPUERTA y no salen (Fase 22).

    Devuelve una lista con la MISMA forma siempre, vacia si no hay:

        [{"notice_id", "titulo", "motivos": [...], "huella", "nuevo",
          "cambios": [...]}]

    Solo entra lo que NO sale por otra causa: si ya esta cortado por
    hard_reject, ese motivo ya se conto y contarlo dos veces ensucia el
    resumen. `nuevo` es False cuando la MEMORIA ya vio exactamente el
    mismo descarte (mismo aviso, mismo motivo, mismo texto), que es la
    condicion para no volver a avisar.

    `cambios` es de la Fase 23 y es el matiz que faltaba: los campos de
    la FIRMA del pliego (enmiendas, cierre, texto) que difieren de los
    que guardamos la vez anterior. Un descartado con `cambios` ya no es
    el mismo aviso aunque su motivo siga siendo el mismo, y por eso sale
    como `nuevo` CON la huella intacta en vez de silenciarse: el "ya lo
    vimos" era cierto para el aviso de antes, no para este. La huella se
    deja fuera de la firma a proposito, para que no haya un aviso
    re-alertado una vez entre la primera y la segunda visita.

    Nunca lanza.
    """
    salen: set = set()
    for item in (notificables or []):
        try:
            nid = str((item[1] or {}).get("notice_id") or "").strip()
        except Exception:                      # pragma: no cover
            nid = ""
        if nid:
            salen.add(nid)

    try:
        memoria = bool(getattr(config, "MEMORIA_DESCARTES_ACTIVA", True))
    except Exception:                          # pragma: no cover
        memoria = True

    out: list[dict] = []
    vistos: set = set()
    for item in (viables or []):
        try:
            a = item[1]
        except Exception:                      # pragma: no cover
            continue
        nid = str((a or {}).get("notice_id") or "").strip()
        if not nid or nid in salen or nid in vistos:
            continue
        if str((a or {}).get("hard_reject") or "").strip():
            continue
        motivos = descalificadores(a)
        if not motivos:
            continue
        vistos.add(nid)

        contenido = " ".join([
            str((a or {}).get("title") or ""),
            str((a or {}).get("producto") or ""),
            str((a or {}).get("modelo_especifico") or ""),
        ])
        # --- Fase 23: la FIRMA decide si el "ya lo vimos" sigue siendo cierto ---
        # Sin esto el silencio miraria solo titulo, producto y motivo, que
        # son tres cosas que NO cambian cuando al aviso se le mueve el
        # cierre o le entra una enmienda. Se compara contra la firma que
        # guardamos en la visita anterior y, si algo cambio, el corte sale
        # como `nuevo` aunque el motivo sea literalmente el mismo: la
        # re-evaluacion deja de depender de que aparezca un numero de
        # enmienda mayor.
        #
        # La firma NO se mete dentro de la huella a proposito. La huella
        # tiene que ser estable entre visitas, y meter un hash que en la
        # primera visita no existia cambiaria la huella del barrido 1 a la
        # del barrido 2 sin que nada hubiera cambiado: un aviso
        # re-alertado una vez por arte de magia. El diff va aparte, en
        # `cambios`, que es donde se puede leer y donde no estorba.
        firma = _firma_del_analisis(a)
        cambia: list = []
        if memoria and firma:
            try:
                previa_firma = store.firma_descarte(nid)
            except Exception:                     # pragma: no cover
                previa_firma = {}
            cambia = store.campos_de_firma(firma, previa_firma)
        huella = store.huella_descarte(nid, "|".join(motivos), contenido)
        previo = ""
        if memoria:
            try:
                previo = store.descarte_previo(nid, huella)
                store.registrar_descarte(nid, "|".join(motivos), huella)
                if firma:
                    # Se guarda SIEMPRE, tambien en la primera visita:
                    # sin registro previo no hay con que comparar en el
                    # proximo barrido y el diff no podria existir nunca.
                    store.guardar_firma_descarte(nid, firma)
            except Exception as _e:             # pragma: no cover
                _log(f"   [memoria] no se pudo registrar {nid[:8]}: {_e}")
                previo = ""
        if cambia:
            _log(f"   [firma] {nid[:8]} cambio desde la ultima ingesta: "
                 + ", ".join(cambia))
        out.append({
            "notice_id": nid,
            "titulo": str((a or {}).get("title") or "")[:90],
            "motivos": motivos,
            "huella": huella,
            # `cambia` manda sobre la huella: un descartado cuyo pliego
            # cambio es noticia nueva aunque su motivo siga identico.
            "nuevo": (not previo) or bool(cambia),
            "cambios": cambia,
        })
    return out


def _canal_para(a, chat_id: str) -> str:
    """
    Que canal recibe ESTE aviso (Fase 22).

    `TELEGRAM_CANAL_SHORTLIST` se lleva lo que es RFQ_READY sin manchas;
    todo lo demas va al canal principal de siempre. Con los dos canales
    vacios, o con `ENRUTAR_POR_VEREDICTO` apagado, devuelve `chat_id`
    literal, que es exactamente el comportamiento anterior.
    """
    try:
        if not getattr(config, "ENRUTAR_POR_VEREDICTO", True):
            return chat_id
        corto = str(getattr(config, "TELEGRAM_CANAL_SHORTLIST", "")
                    or "").strip()
        if not corto or not es_listo_para_rfq(a):
            return chat_id
        return corto
    except Exception:                          # pragma: no cover
        return chat_id


# ------------------------------------------------- CAUSA DEL FALLO DE IA
#
# Fase 16. El escaner cortaba el lote con "Google corto la cuota a mitad del
# barrido" cuando la cuota no estaba agotada: la decision se tomaba buscando
# la subcadena "429" en el mensaje de usuario, y ese mensaje imprimia
# "Sin cuota (429): ninguno" aunque no hubiera ni un solo 429. En el corte
# real del 3-dec-2026 el desglose mezclaba 400/404 de modelos que no
# existen, 503 de saturacion y 429 de ritmo, con 17 de 120 llamadas gastadas.
#
# Aqui la causa viene de la evidencia (gemini_conn), no del texto.

# El orden en que se cuentan: primero lo que corta el barrido, luego lo que
# solo merece un aviso. Es el mismo criterio que gemini_conn.causas_de_eventos.
_ORDEN_CAUSAS = (
    gemini_conn.CAUSA_CUOTA_DIARIA,
    gemini_conn.CAUSA_SATURACION,
    gemini_conn.CAUSA_CUOTA_MODELO,
    gemini_conn.CAUSA_RITMO,
    gemini_conn.CAUSA_MODELOS_INVALIDOS,
    gemini_conn.CAUSA_CREDENCIAL,
    gemini_conn.CAUSA_CORTOCIRCUITO,
    gemini_conn.CAUSA_DESCONOCIDA,
)

# Como se lee cada causa DETRAS de un conteo: "3 por saturacion temporal
# (503)". El texto va aqui y no en gemini_conn.ETIQUETA_CAUSA porque esa
# etiqueta esta pensada para una causa sola y en singular, y aqui siempre
# lleva delante un numero.
_ETIQUETA_CONTADA = {
    gemini_conn.CAUSA_CUOTA_DIARIA: "por cuota diaria (429)",
    gemini_conn.CAUSA_SATURACION: "por saturacion temporal (503)",
    gemini_conn.CAUSA_CUOTA_MODELO: "por cuota diaria de UN modelo (429 "
                                     "puntual, los demas en pie)",
    gemini_conn.CAUSA_RITMO: "por limite de ritmo (429 transitorio)",
    gemini_conn.CAUSA_MODELOS_INVALIDOS: "por modelo incompatible (400/404)",
    gemini_conn.CAUSA_CREDENCIAL: "por credencial rechazada (401)",
    gemini_conn.CAUSA_CORTOCIRCUITO: "por cortacircuito",
    gemini_conn.CAUSA_DESCONOCIDA: "sin clasificar",
}


def causas_de_fallo(err) -> list[str]:
    """
    Las causas que la excepcion ya trae decididas.

    GeminiError las lleva desde la Fase 16. Si no las trae (un error de otra
    naturaleza, o una excepcion de otra capa), se devuelve una lista vacia:
    ante la duda el escaner NO corta. Un corte indebido cuesta analisis del
    dia; no cortar cuesta unos reintentos.
    """
    causas = getattr(err, "causas", None)
    if not causas:
        unica = getattr(err, "causa", None)
        causas = [unica] if unica else []
    return [c for c in causas if c]


def es_fallo_de_servicio(causas) -> bool:
    """
    True si el fallo habla de Google o de la red, y no solo de un modelo.

    Fase 18. Un aviso cuya cadena entera devolvio 400/404 no es una caida
    del servicio: la API contesto. Contarlo igual hacia que el
    cortacircuitos de IA se armara con el servicio sano (y el cierre del
    barrido dijera "es un fallo de la API de Gemini"), y que el reporte
    contara como operativo algo que no lo es. Ese es el "inflar el conteo
    de fallos operativos como si hubiera caido el servicio".

    Una causa sola basta: si el aviso tiene ademas un 503, un 429 o una
    credencial rechazada, hay servicio fallando y se cuenta. Sin causas
    declaradas se asume servicio, que es lo conservador: el coste de no
    contar un fallo real es dejar la racha congelada, no armar una pausa
    que no toca.
    """
    if not causas:
        return True
    return any(c != gemini_conn.CAUSA_MODELOS_INVALIDOS for c in causas)


def texto_de_causas(causas: dict, descartados=None) -> str:
    """
    Una frase con el desglose: "3 por saturacion temporal (503); 1 por
    modelo incompatible (400/404); descartados: gemini-3.6-flash-lite".

    Los modelos descartados se listan aparte y con sus nombres, porque son
    los que el usuario tiene que poder identificar para decidir si los saca
    de la configuracion.
    """
    partes = []
    for c in _ORDEN_CAUSAS:
        n = int(causas.get(c) or 0)
        if n > 0:
            partes.append(f"{n} {_ETIQUETA_CONTADA.get(c, c)}")
    if descartados:
        partes.append("descartados: " + ", ".join(sorted(descartados)))
    return "; ".join(partes) or "sin causa clasificada"


def presupuesto_local() -> str:
    """
    "17/120 llamadas usadas hoy (103 libres)".

    Va en el aviso de corte a proposito: el usuario vio "Google corto la
    cuota" con el contador del dia casi entero y no habia forma de saber si
    el problema era de Google o suyo. Con esta linea se ve de un vistazo que
    el tope es de Google y no del presupuesto local.
    """
    try:
        e = quota.estado()
        return (f"{e.get('usadas', 0)}/{e.get('presupuesto', 0)} llamadas "
                f"usadas hoy ({e.get('restantes', 0)} libres)")
    except Exception:
        return "presupuesto local no disponible"


def escanear(chat_id: str, dias: int | None = None, progreso=None) -> dict:
    """
    Corrige un barrido completo. Never lanza: devuelve un resumen con
    'errores' para que main.py pueda avisarle al usuario.
    """
    limpiar_descarte()
    # Fase 4: al inicio de cada ciclo se relee la calibracion que aprendio el
    # barrido anterior (autocalibracion.refrescar). La lectura se cachea por
    # mtime, asi que aqui es un stat(); de paso fija una foto unica, de modo
    # que la primera y la ultima puntuacion de este barrido ven los mismos
    # pesos aunque alguien escriba el fichero a mitad de camino.
    autocalibracion.refrescar()
    # Fase 20: lo mismo, pero con los parametros operativos. Se recargan en
    # CADA barrido y no solo al importar, que era el problema: cambiar un
    # techo significaba tocar codigo y reiniciar el proceso. Aqui es otra
    # vez un stat, no una lectura si el fichero no ha cambiado, y lo que
    # llega de fuera (JSON o variables de entorno) manda sobre el default.
    #
    # Si algo sale mal aqui no se corta el barrido: un parametro ilegible
    # se queda en su default, que es el valor de siempre, y el ciclo sigue.
    try:
        _vivos = strategy_config.refrescar()
        if _vivos:
            _log(
                "Parametros vivos: tope USD {max:,.0f} | ganancia min USD "
                "{min:,.0f} | factoring {rate:.2f} | una llamada cada "
                "{seg:g}s | {n} modelos".format(
                    max=strategy_config.tope_compra(),
                    min=strategy_config.ganancia_minima(),
                    rate=strategy_config.factoring_rate(),
                    seg=strategy_config.segundos_entre_llamadas(),
                    n=len(strategy_config.modelos()),
                )
            )
        else:
            _log("Parametros vivos: sin overrides; se usan los defaults de "
                 "config.py")
    except Exception as _e:
        _log(f"No se pudieron recargar los parametros vivos ({_e}); "
             f"siguen los defaults")

    # Fase 20: los modelos inhabilitados son ESTADO DEL BARRIDO, no del
    # proceso. Un 400/404 significa "este modelo no sirve para esta
    # peticion", y eso se vuelve a comprobar en el siguiente barrido:
    # dejarlo marcado para siempre convertiria un modelo mal configurado
    # un martes en un modelo fuera de servicio el resto del mes.
    #
    # Se limpia AQUI y no en cada intento, asi que dentro de un barrido la
    # regla sigue siendo la de siempre: el 400/404 se marca y la cadena
    # pasa de inmediato al siguiente modelo sin reintentar en bucle.
    try:
        gemini_conn.limpiar_modelos_invalidos()
    except Exception as _e:
        _log(f"No se pudieron olvidar los modelos invalidos ({_e})")
    dias = dias or config.DIAS_DE_VENTANA
    # Si alguien usa el scanner sin pasar por main(), las tablas pueden no
    # existir. Es idempotente y barato, asi que se asegura aqui.
    quota.init()
    store.init_db()

    resumen = {
        "traidas": 0,
        "candidatas": 0,
        "puntuales": 0,
        "analizadas": 0,
        "viables": 0,
        "notificadas": 0,
        # Fase 13: los que la IA dicto viables pero la regla dura no deja
        # salir a Telegram. Se cuenta aparte de `viables` y de
        # `notificadas` a proposito: los tres responden preguntas
        # distintas (¿gusto?, ¿se puedo ofertar?, ¿salio el mensaje?) y
        # mezclarlos deja un barrido sin notificaciones indistinguible de
        # uno cuyo fallo fue el envio.
        "hard_reject": 0,
        # Fase 15: el MISMO numero, desglosado por regla. Sin esto, el
        # resumen decia "hard_reject: 7" y no cuales siete: con siete
        # reglas distintas viviendo en hard_reject, un total solo dice que
        # hubo bloqueos, no donde mirar.
        "hard_reject_motivo": {},
        "errores": [],
        "detalle_puntajes": [],
        "descartes": [],
        "analisis": [],
        "cuota": {},
        "descarte_motivo": {},
        # Fase 23: que hizo (o se abstuvo de hacer) el pre-filtro barato.
        # Se rellena en la construccion y no al final, para que tambien lo
        # lleven los retornos tempranos (SAM caido, sin candidatos): un
        # barrido corto tambien tiene que poder decir "el pre-filtro estaba
        # activo y no corto nada".
        "prefiltro": resumen_prefiltro(),
        "embudo": {},
        "ia_estado": {},
    }

    # Estado del cortacircuitos de IA (Fase 11). Se lee AQUI, y no dentro del
    # bucle de analisis, para que TODOS los retornos lo lleven: los tempranos
    # (SAM caido, sin candidatos, sin puntaje) tambien tienen que poder decir
    # que la IA estaba en pausa cuando llegaron.
    resumen["ia_estado"] = quota.ia_estado()

    def avisar(texto: str) -> None:
        if progreso:
            try:
                progreso(texto)
            except Exception:
                pass

    # ---- Fase A ----
    avisar("🔎 Consultando SAM.gov...")
    try:
        candidatas, total, ya_vistos = _traer_candidatos(dias)
    except sam_api.SamError as e:
        resumen["errores"].append(f"SAM.gov fallo: {e}")
        _log(f"SAM.gov fallo: {e}")
        _publicar_embudo(resumen)
        return resumen

    resumen["traidas"] = total
    resumen["candidatas"] = len(candidatas)
    _publicar_embudo(resumen)
    _log(f"SAM.gov: {total} avisos en {dias}d, {ya_vistos} ya vistos, {len(candidatas)} potencialmente bienes")

    if not candidatas:
        _log("Sin candidatos nuevos. Se extends la ventana en /escaneo 10")
        return resumen

    # ---- Pre-puntaje SOLO con titulo (gratis) para no gastar descripciones ----
    # Bajar la descripcion cuesta una llamada HTTP por aviso. Ordenar primero
    # por titulo garantiza que el presupuesto de MAX_DESCRIPCIONES se gaste en los
    # candidatos que de verdad parecen producto.
    provisionales = []
    for opp in candidatas:
        p, _m = filters.puntuar(opp, "")
        if p >= config.PUNTAJE_MINIMO:
            provisionales.append((p, opp))
        else:
            _contar_descarte(_m, opp.get("noticeId", ""), opp)
    provisionales.sort(key=lambda x: x[0], reverse=True)

    # Cuantas descripciones bajar. Antes era MAX_DESCRIPCIONES (40) en cada
    # barrido, y con barridos cada 2h eso reventaba el tope diario de SAM.gov.
    # Ahora se bajan solo las que pueden entrar al presupuesto de Gemini, con
    # margen: el resto espera su turno en el siguiente barrido.
    presupuesto = quota.estado()
    # Cuantos analisis van a ocurrir de verdad. Antes se calculaba con
    # MAX_A_GEMINI (4) cuando el escaneo real acababa haciendo 1 solo: se
    # pedian 8 descripciones y se usaba 1. Seis por barrido, doce barridos,
    # setenta y dos descripciones al dia para nada.
    previstos = max(1, min(
        quota.por_barrido(), config.MAX_A_GEMINI, presupuesto["restantes"]
    ))
    # Margen sobre lo previsto: parte se cae por el rango de USD y parte por
    # el filtro final, y no se avisara a Gemini de esas.
    extra = max(2, previstos // 2)

    # Se piden algunos mas de los previstos porque parte se cae por el rango
    # de USD. Y se salta a los que ya se sabe que no tienen descripcion: si no,
    # un punte alto de un aviso con 404 se lleva el cupo de uno que si tiene
    # texto, y el embudo se estanca. Medido el 29-sep: cinco barridos seguidos,
    # cuatro descripciones por ronda, una sola con texto, y siempre las
    # mismas. Cero viables por esto solo.
    holgura = _sin_texto_en_ventana(provisionales)
    ventana = provisionales[: previstos + extra + holgura]
    objetivo = [o for _, o in ventana if not _ya_sin_texto(o)][: previstos + extra]
    if holgura:
        _log(
            f"{holgura} de los primeros no tienen descripcion en SAM.gov; "
            f"se amplia la ventana para compensar"
        )
    _log(
        f"Pre-puntaje por titulo: {len(provisionales)} sobre el piso; "
        f"van a ser {previstos} analisis asi que bajo {len(objetivo)} "
        f"descripciones"
    )

    # ---- Fase 23: PRE-FILTRO, ANTES de bajar nada ----
    #
    # Bajar la descripcion cuesta una llamada HTTP por aviso y a veces la
    # descarga del pliego entero. Un aviso que se cae solo con el titulo
    # no merece ni eso. En modo sombra NO se recorta nada, que es la
    # condicion para poder comparar el barrido contra uno normal y ver
    # que el pre-filtro no se esta comiendo falsos negativos.
    #
    # El RECORTE de aqui no cuenta nada a proposito: esos avisos siguen
    # apareciendo en el bucle (que recorre `candidatas` y no `objetivo`)
    # y ahi es donde se apunta y se corta, una sola vez.
    if not _prefiltro_en_sombra():
        _antes_obj = len(objetivo)
        objetivo = [o for o in objetivo if not _prefiltro_metadata(o)]
        if len(objetivo) != _antes_obj:
            _ahorrados = _antes_obj - len(objetivo)
            _log(f"Pre-filtro: {_ahorrados} de {_antes_obj} avisos sin "
                 f"descargar por metadata")

    # ---- Fase B ----
    avisar(f"📄 Buscando descripciones de {len(objetivo)} avisos...")
    descripciones = _bajar_descripciones(objetivo)
    con_texto = sum(1 for v in descripciones.values() if v.strip())
    _log(f"Descripciones con texto real: {con_texto}/{len(descripciones)}")

    # Puntuar y quedarse con las mejores
    puntuadas = []
    descartados_por_valor = 0
    descartados_estructura = 0
    _estructura_por_motivo: dict[str, int] = {}
    _excluido_por_etiqueta: dict[str, int] = {}
    for opp in candidatas:
        desc = descripciones.get(opp["noticeId"], "")

        # --- Fase 23: pre-filtro barato, ANTES de todo lo demas ---
        #
        # Va primero porque es lo mas barato de todos: sin red, sin
        # Gemini y sin ni siquiera pasar por `exclusion_ingesta`. Lo que
        # corta aqui lo habria cortado `exclusion_ingesta` mas abajo (el
        # pre-filtro es un subconjunto estricto, ver `_prefiltro_metadata`),
        # asi que el resultado no cambia: lo unico que cambia es cuanto
        # cuesta llegar a el.
        #
        # Se cuenta en el tramo `puntaje` por la MISMA razon que el
        # pre-filtro de la Fase 21: es donde ya caian estos avisos, y
        # abrir un tramo nuevo romperia la identidad
        # `rechazos + puntuales == traidas`.
        #
        # En modo sombra NO se corta: se apunta y se sigue adelante, que
        # es justo lo que hace falta para ver en produccion si algun dia
        # se lleva por delante un aviso bueno.
        motivo_pre, detalle_pre = prefiltro_barato(opp, desc)
        if motivo_pre:
            _apuntar_prefiltro(motivo_pre, _prefiltro_en_sombra())
            if not _prefiltro_en_sombra():
                sumar("puntaje")
                _contar_descarte(
                    [f"-100 veto: prefiltro: {motivo_pre}: {detalle_pre}"],
                    opp.get("noticeId", ""), opp)
                store.marcar(opp["noticeId"], opp.get("title", ""),
                             viable=False, puntaje=0)
                _log(f"   [prefiltro] {opp.get('noticeId', '')[:12]} "
                     f"{motivo_pre}: {detalle_pre}")
                continue

        # Fase 21: pre-filtro de INGESTA. Va ANTES de puntuar y, sobre
        # todo, ANTES de gastar una llamada a Gemini: un aviso reservado
        # a SDVOSB o con obra civil no merece ni la descarga del pliego.
        #
        # Se cuenta en el tramo `puntaje` a proposito: es donde ya caian
        # estos avisos (filters.puntuar los mandaba a 0 puntos), y abrir
        # un tramo nuevo romperia la identidad
        # `rechazos + puntuales == traidas` que comprueba test_fase10.
        # Lo que si es nuevo es la ETIQUETA, que es lo que se necesita
        # para ver si esta cayendo un set-aside o una palabra de servicio.
        etiqueta_excl, motivo_excl = filters.exclusion_ingesta(opp, desc)
        if etiqueta_excl:
            sumar("puntaje")
            _excluido_por_etiqueta[etiqueta_excl] = \
                _excluido_por_etiqueta.get(etiqueta_excl, 0) + 1
            _contar_descarte([f"-100 veto: {etiqueta_excl}: {motivo_excl}"],
                             opp.get("noticeId", ""), opp)
            store.marcar(opp["noticeId"], opp.get("title", ""),
                         viable=False, puntaje=0)
            continue

        puntos, motivos = filters.puntuar(opp, desc)
        if puntos < config.PUNTAJE_MINIMO:
            _contar_descarte(motivos, opp.get("noticeId", ""), opp)
            _embudo_puntaje(motivos)
            continue

        # v5.2.0: resiliencia ante la caida del endpoint de descripciones.
        #
        # Si la descarga no pudo completarse (timeout agotado, 429/503 persistente
        # o respuesta sin texto) el aviso NO se bloquea y NO se descarta: se arma
        # un Synthetic Metadata Fallback con los campos que estan en memoria
        # (titulo, PSC, NAICS, set-aside) y, si el puntaje heuristico sigue por
        # encima del minimo operativo, se manda a Gemini con is_degraded=True.
        # Asi el barrido termina con exito y la IA hace el analisis financiero con
        # los metadatos disponibles en vez de frenar la cola del escaneo.
        degradado = False
        if not desc.strip():
            metadatos = sam_api.metadatos_sinteticos(opp)
            if metadatos is not None:
                desc = str(metadatos.get("description") or "")
                degradado = True
                puntos, motivos = filters.puntuar(opp, desc)
                if puntos < config.PUNTAJE_MINIMO_DEGRADADO:
                    _contar_descarte(motivos, opp.get("noticeId", ""), opp)
                    _embudo_puntaje(motivos)
                    continue

        # Fase 20: pre-filtro de ESTRUCTURA, tambien AQUI y tambien antes
        # de gastar una sola llamada a Gemini. El contrato marco (IDIQ,
        # BPA, Multiple Award, Requirements) y la evaluacion no por precio
        # (Best Value Trade-Off) no son el negocio: el cliente compra
        # producto comercial puntual, no un contenedor multi-anio del que
        # nunca se sabe que va a tocar.
        #
        # Se mira noticeType/evaluationMethod y la DESCRIPCION, nunca el
        # titulo: el titulo es lo que el comprador escribio, y un titulo
        # real que empieza por "6640 - WSNC IDIQ ..." no es prueba de nada
        # (test_cots.py:126 lo dice con un caso real).
        motivo_estructura = strategy_config.rechazo_estructura(opp, desc)
        if motivo_estructura:
            descartados_estructura += 1
            _estructura_por_motivo[motivo_estructura] = \
                _estructura_por_motivo.get(motivo_estructura, 0) + 1
            sumar("estructura")
            _contar_descarte([f"-100 veto: {motivo_estructura}"],
                             opp.get("noticeId", ""), opp)
            store.marcar(opp["noticeId"], opp.get("title", ""),
                         viable=False, puntaje=puntos)
            continue

        # El tope de USD se aplica AQUI, con los datos que ya tenemos, para no
        # gastar una de las 10 llamadas diarias en un contrato que dice
        # "Not to Exceed USD 350,000".
        #
        # Fase 20: el tope es VIVO (MAX_SAP_AMOUNT) y se recarga en cada
        # barrido. El default sigue siendo config.TOPE_USD, asi que sin
        # overrides el corte es exactamente el de siempre.
        tope_vivo = strategy_config.tope_compra()
        valor, fragmento = filters.valor_declarado(desc)
        if valor is not None:
            if valor > tope_vivo:
                descartados_por_valor += 1
                sumar("valor")
                store.marcar(opp["noticeId"], opp.get("title", ""), viable=False, puntaje=puntos)
                continue
            if valor < config.MIN_USD:
                descartados_por_valor += 1
                sumar("valor")
                store.marcar(opp["noticeId"], opp.get("title", ""), viable=False, puntaje=puntos)
                continue
            puntos += 2
            motivos.append(f"Valor declarado {valor:,.0f} USD dentro del rango")

        puntuadas.append((puntos, opp, desc, motivos, degradado))

    if descartados_por_valor:
        _log(
            f"{descartados_por_valor} descartados por el rango de USD "
            f"({config.MIN_USD:,.0f}-{tope_vivo:,.0f}) sin gastar Gemini"
        )
    # Fase 20: contador por rubro de los descartes de estructura. Sin
    # esto el numero solo decia "algo se cayo aqui"; con el desglose se
    # ve si estan cayendo los IDIQ de siempre o si una palabra nueva se
    # esta comiendo avisos que deberian pasar.
    if descartados_estructura:
        _log(
            f"{descartados_estructura} descartados por estructura de "
            f"contrato sin gastar Gemini: "
            + ", ".join(f"{k} x{v}" for k, v in
                        sorted(_estructura_por_motivo.items()))
        )
    # Fase 21: desglose de la ingesta legal/fisica, por la misma razon
    # que el de estructura. Sin el numero por rubro, "12 fuera" no dice si
    # estan cayendo los set-aside de siempre o una palabra nueva.
    if _excluido_por_etiqueta:
        _total_excl = sum(_excluido_por_etiqueta.values())
        _log(
            f"{_total_excl} descartados en ingesta (legal/fisico) sin "
            "gastar Gemini: "
            + ", ".join(f"{k} x{v}" for k, v in
                        sorted(_excluido_por_etiqueta.items()))
        )

    puntuadas.sort(key=lambda x: x[0], reverse=True)

    # Deduplicar por titulo: SAM.gov publica el mismo producto bajo varios
    # noticeId y sin esto los cupos de Gemini se llenan con copias.
    vistos_titulo: set[str] = set()
    sin_repetir = []
    repetidas = 0
    for item in puntuadas:
        clave = filters.clave_titulo(item[1].get("title", ""))
        if clave and clave in vistos_titulo:
            repetidas += 1
            continue
        vistos_titulo.add(clave)
        sin_repetir.append(item)
    if repetidas:
        _log(f"Se descartaron {repetidas} duplicados por titulo")
        sumar("duplicados", repetidas)
    puntuadas = sin_repetir

    resumen["puntuales"] = len(puntuadas)
    # PSC y NAICS viajan en el detalle: el meta-analisis de la Fase 4
    # distingue un falso positivo COTS de un descarte justo mirando la
    # CLASIFICACION, no solo el titulo, y sin esto no podria hacerlo.
    resumen["detalle_puntajes"] = [
        {"puntaje": p, "titulo": o.get("title", "")[:70], "motivos": m[:4],
         "psc": str(o.get("classificationCode") or "").strip(),
         "naics": _naics_seguro(o)}
        for p, o, _, m, _d in puntuadas[:12]
    ]
    # El log de descartes se publica aqui, despues de los dos bucles de
    # puntuacion, que son los unicos sitios donde se descarta. Los retornos
    # tempranos (sin candidatos, SAM caido) se quedan con la lista vacia,
    # igual que hoy se quedan con descarte_motivo vacio: no hay nada que
    # contar en esos caminos.
    resumen["descartes"] = list(DESCARTE_LOG)
    _log(f"Pasan el filtro: {len(puntuadas)} (de {len(candidatas)})")
    for p, o, _, _, _d in puntuadas[:8]:
        _log(f"   [{p:>3}] {o.get('title', '')[:78]}")

    # Los descartes por alta complejidad / defensa, con la etiqueta pedida.
    _alta = DESCARTE_POR_MOTIVO.get("high_complexity_defense", 0)
    if _alta:
        _log(f"[DROPPED] high_complexity_defense: {_alta} licitacion(es) "
             f"descartadas por plataforma militar, buque de guerra, vehiculo "
             f"blindado, armamento, municion, combustible de aviacion o "
             f"certificacion de origen exclusiva de defensa")

    if not puntuadas:
        _publicar_embudo(resumen)
        return resumen

    a_analizar = puntuadas[: config.MAX_A_GEMINI]
    avisar(f"🧠 Analizando {len(a_analizar)} con Gemini...")
    resumen["analizadas"] = len(a_analizar)

    # ---- Fase C: Gemini ----
    # El presupuesto diario manda. Si ya se gastaron las 10 llamadas, no se
    # intenta ni una mas: lo que queda espera a manana sin marcarse como visto.
    presupuesto = quota.estado()
    resumen["cuota"] = presupuesto
    resumen["sam_tope"] = sam_api.proximo_acceso()
    if sam_api.throttled():
        _log(f"SAM.gov tiene el tope diario alcanzado. Vuelve {sam_api.proximo_acceso()}")
    if presupuesto["restantes"] <= 0:
        _log(
            f"Presupuesto diario agotado ({presupuesto['usadas']}/"
            f"{presupuesto['presupuesto']}). Se reintenta tras el reinicio de Google."
        )
        resumen["errores"].append(
            f"Presupuesto de Gemini agotado hoy ({presupuesto['usadas']} llamadas). "
            f"Las {len(puntuadas)} oportunidades siguen pendientes para el "
            f"proximo barrido."
        )
        # Aqui no se sometio NADA: el 4 que decia la linea de progreso era
        # "lo que se iba a intentar", no "lo que se intento". El numero del
        # reporte tiene que ser el segundo.
        resumen["analizadas"] = 0
        _publicar_embudo(resumen)
        return resumen

    top = min(len(puntuadas), config.MAX_A_GEMINI,
              quota.por_barrido(), presupuesto["restantes"])

    # A Gemini no se le manda un aviso sin descripcion. Un titulo suelto no
    # alcanza para calcular costo por unidad ni margen: el modelo responderia
    # inventando numeros, que es peor que no responder. Se separan y se avisa
    # si con eso no alcanza para llenar los cupos.
    con_texto = [it for it in puntuadas if it[2].strip()]
    sin_texto = len(puntuadas) - len(con_texto)
    sumar("sin_texto", sin_texto)
    top = min(top, len(con_texto))
    a_analizar = con_texto[:top]
    if sin_texto:
        _log(
            f"{sin_texto} sobre el piso sin descripcion todavia (no se avisa a "
            f"Gemini: solo tienen titulo)"
        )
    if not a_analizar:
        _log("Ningun aviso con descripcion completa todavia. Se reintentara.")
        resumen["errores"].append(
            "Los avisos que pasan el filtro todavia no tienen descripcion "
            "descargada. Se reintentan en el proximo barrido."
        )
        # Igual que arriba: no se sometio nada, y el desglose de `sin_texto`
        # es el que explica por que.
        resumen["analizadas"] = 0
        _publicar_embudo(resumen)
        return resumen

    # ---- Fase 11: cortacircuitos de fallos consecutivos ----
    #
    # Se mira AQUI y no antes: es el ultimo punto en que se sabe que hay algo
    # que analizar, y justo ANTES de `quota.reservar()`. Si se pusiera antes,
    # el aviso se reservaria sin someterse y volvemos al embudo muerto de la
    # Fase 10; si se pusiera despues, se estaria llamando a Gemini para
    # comprobar que no hay que llamar a Gemini.
    ia = resumen.get("ia_estado") or quota.ia_estado()
    if ia.get("activa"):
        pend = len(a_analizar)
        _log(
            f"IA en pausa: {ia.get('consecutivos', 0)} barridos seguidos con "
            f"fallos (umbral {ia.get('umbral', 0)}); se reintenta en ~"
            f"{ia.get('minutos_restantes', 0)} min. {pend} avisos quedan "
            f"pendientes sin reservar."
        )
        resumen["errores"].append(
            f"Analisis IA en PAUSA: {ia.get('consecutivos', 0)} barridos "
            f"seguidos sin ni un analisis bueno de Gemini (umbral "
            f"{ia.get('umbral', 0)}). Se reintenta en ~"
            f"{ia.get('minutos_restantes', 0)} min en vez de a ciegas; los "
            f"{pend} avisos que pasaron el filtro siguen pendientes y NO se "
            f"marcaron como vistos."
        )
        # El tramo del embudo. Son un SUBCONJUNTO de `puntuales`, igual que
        # `sin_texto`: esos avisos pasaron el filtro, no se descartaron, solo
        # se difirieron. Por eso no entra en la identidad
        # `rechazos + puntuales == traidas`.
        sumar("ia_pausa", pend)
        resumen["analizadas"] = 0
        _publicar_embudo(resumen)
        return resumen

    resumen["analizadas"] = len(a_analizar)
    avisar(
        f"🧠 Analizando {top} con Gemini "
        f"({presupuesto['restantes']} de presupuesto libre hoy)..."
    )

    fallos_gemini: list[str] = []
    # Fase 18: de esos fallos, CUANTOS hablan del servicio (Google o la red)
    # y cuantos solo de un modelo que no sirve (400/404). `fallos_gemini` sigue
    # contando TODO, porque un aviso que no se analizo sigue sin analizarse; lo
    # que va al cortacircuitos de IA es este contador, que es el que decide si
    # se puede afirmar "la API de Gemini esta cayendo".
    fallos_servicio = 0
    viables: list[tuple[int, dict]] = []
    throttle = threading.Semaphore(max(1, config.GEMINI_WORKERS))
    corto_por_cuota = False
    # El cortacircuitos. Lo enciende SOLO un 429 de cuota diaria (ver mas
    # abajo): el resto del lote se detiene en el siguiente punto de control,
    # en vez de que cada rama descubra por su cuenta lo mismo y duerma lo suyo.
    sin_cuota = threading.Event()

    # Fase 16: que fallo y POR QUE, contado por causa y no por el texto del
    # mensaje. De aqui sale el desglose final, que antes decia "cuota
    # agotada" con 503, 400/404 y 429 de ritmo mezclados y sin un solo 429
    # diario.
    causas_fallo: dict[str, int] = {}
    # Modelos que este ciclo rechazo con 400/404: se resta el estado al
    # empezar para que el reporte hable de ESTE barrido y no del proceso.
    modelos_previos = gemini_conn.modelos_invalidos()

    def _continuar() -> bool:
        return not sin_cuota.is_set()

    def _analizar(opp: dict, desc: str, lugar: str,
                  continuar=None, degradado: bool = False,
                  puntos: int | None = None) -> dict:
        with throttle:
            r = gemini_analyzer.analizar(
                opp, desc, lugar,
                continuar=_continuar if continuar is None else continuar,
                degradado=degradado,
                puntos=puntos)
            # Fase 20: el intervalo es VIVO, se recarga en cada barrido
            # (GEMINI_INTERVAL_SECONDS). El respaldo sigue siendo
            # config.GEMINI_PAUSA_SEG, que es el default y el valor que
            # fija test_fase5: sin overrides el numero es el de siempre.
            time.sleep(strategy_config.obtener(
                "GEMINI_INTERVAL_SECONDS", config.GEMINI_PAUSA_SEG))
            return r

    with ThreadPoolExecutor(max_workers=max(1, config.GEMINI_WORKERS)) as pool:
        futuros = {}
        omitidas_reserva = 0
        for p, o, d, _m, degradado in a_analizar:
            if not quota.reservar(o["noticeId"]):
                # Ya conto hoy: o se analizo bien antes, o su reserva quedo
                # colgada tras un fallo. En el segundo caso `quota.liberar()`
                # la devuelve al abajo del mismo bucle, asi que este 0 solo
                # puede significar lo primero.
                omitidas_reserva += 1
                sumar("reserva")
                continue  # ya conto hoy
            futuros[pool.submit(_analizar, o, d,
                                filters.lugar_de_entrega(o),
                                continuar=_continuar, degradado=degradado,
                                puntos=p)] = (p, o)
        resumen["analizadas"] = len(futuros)

        # El embudo tenia que poder explicar su propio cero. Antes esto era
        # una caja negra: "Pasaron el filtro: 40 -> Analizados por IA: 0"
        # salia sin ninguna linea que dijera por que, y como `gastar_fallo()`
        # incrementa `fallidas` y no `llamadas`, la guarda de presupuesto no
        # se disparaba tampoco. Que el reporte lo diga en letras.
        if not futuros and a_analizar and omitidas_reserva == len(a_analizar):
            resumen["errores"].append(
                f"Los {len(a_analizar)} avisos mejores ya tenian cupo de Gemini "
                f"reservado hoy, asi que no se sometio ninguno. Si el barrido "
                f"anterior fallo, la reserva se libero y se reintenta en el "
                f"proximo."
            )
            _log(
                f"0 analisis: los {len(a_analizar)} candidatos ya tenian cupo "
                f"reservado hoy"
            )

        for fut in as_completed(futuros):
            puntos, opp = futuros[fut]
            nid = opp["noticeId"]
            try:
                a = fut.result()
            except gemini_analyzer.GeminiError as e:
                texto = str(e)
                fallos_gemini.append(texto)
                causas = causas_de_fallo(e) or [gemini_conn.CAUSA_DESCONOCIDA]
                for _c in causas:
                    causas_fallo[_c] = causas_fallo.get(_c, 0) + 1
                # Fase 18: un 400/404 del principio al fin no es una caida del
                # servicio y no puede sumar en el cortacircuitos de IA.
                if es_fallo_de_servicio(causas):
                    fallos_servicio += 1
                _log(f"   Gemini fallo en {nid[:8]} "
                     f"[{', '.join(causas)}]: {texto.splitlines()[0][:90]}")
                # SOLO el 429 de cuota DIARIA corta el lote, y ademas tiene que
                # ser de TODOS los modelos (Fase 18): `causas` ya trae
                # CAUSA_CUOTA_MODELO en vez de CAUSA_CUOTA_DIARIA cuando hay un
                # 429 diario solo y el resto en 503. Buscar la subcadena "429"
                # en el mensaje era el bug de la Fase 16: el mensaje la llevaba
                # aunque no hubiera ni un solo 429, asi que un 503 o seis
                # modelos incompatibles acababan leyendose como cuota agotada y
                # el resto del lote se abandonaba con mas de 100 llamadas de
                # presupuesto sin gastar.
                if gemini_conn.CAUSA_CUOTA_DIARIA in causas:
                    corto_por_cuota = True
                    # Enciende el cortacircuitos: los hilos que aun quedan se
                    # paran en su siguiente punto de control, sin gastar cuota
                    # ni dormir por un 429 que ya se sabe.
                    sin_cuota.set()
                    quota.gastar_fallo()
                # NO se marca como vista: si fallo por cuota o saturacion, este
                # aviso debe reintentarse en el proximo barrido.
                #
                # Y hay que devolverle el cupo, que es la otra mitad del mismo
                # contrato. `quota.reservar()` se llamo ANTES de someter; sin
                # `liberar()` la reserva quedaba colgada, el aviso seguia sin
                # estar en licitaciones_procesadas, volvia a pasar el filtro y
                # en el siguiente barrido `reservar()` lo rechazaba a el y a
                # todos los demas: el embudo terminaba en 0/0.
                quota.liberar(nid)
                continue
            except Exception as e:
                fallos_gemini.append(f"{type(e).__name__}: {e}")
                # Fase 18: sin causa declarada no se puede descartar que sea el
                # servicio, y el criterio conservador es contar.
                fallos_servicio += 1
                _log(f"   Error inesperado en {nid[:8]}: {e}")
                # Mismo trato que arriba: fallo inesperado no es "ya analizado".
                quota.liberar(nid)
                continue

            quota.gastar()
            if not a["viable"]:
                store.marcar(nid, opp.get("title", ""), viable=False, puntaje=puntos)
                _log(f"   [x] descartada: {a['motivo_descarte'][:70]}")
                continue

            store.marcar(nid, opp.get("title", ""), viable=True, puntaje=puntos)
            # El analisis completo se persiste aqui, y no antes, porque es el
            # unico momento en que existe entero. Sin esto, /pdf no tendria de
            # donde sacar los datos para armar la orden de compra: al terminar
            # el barrido, el analisis se iba con la memoria del proceso.
            try:
                import store as _st
                _st.guardar_analisis(a)
            except Exception as _e:
                log.warning("No se pudo guardar el analisis de %s: %s", nid[:8], _e)
            viables.append((puntos, a))
            resumen["viables"] += 1

    # Si Google se acabo de verdad por CUOTA DIARIA a mitad del barrido, se
    # abandona el resto: cada reintento solo gasta mas cuota y retrasa el dia
    # siguiente. Este `if` es el unico punto del escaner con permiso para
    # cortar, y su condicion es `corto_por_cuota`, que solo se enciende con un
    # 429 diario confirmado por gemini_conn.
    if corto_por_cuota:
        pendientes = len(futuros) - len(viables) - len(fallos_gemini)
        _log("Cuota DIARIA de Google agotada. Se abandona el resto del "
             "barrido.")
        resumen["errores"].append(
            f"Google agoto la cuota DIARIA (429) en todos los modelos "
            f"validos; Kyomoto paro las analisis que faltaban para no gastar "
            f"mas. Presupuesto local: {presupuesto_local()} (el tope es de "
            f"Google, no del bot). Se guardaron {len(viables)} viables; el "
            f"resto queda pendiente para manana."
        )
    # Bandera que lee redactar_fallo() para no decir "la cuota se agoto"
    # cuando no se agoto. Junto con `causas_fallo` es lo que hace que el
    # aviso de Telegram diga lo que paso de verdad y no lo primero que
    # encaje.
    resumen["gemini_cuota_diaria"] = bool(corto_por_cuota)
    resumen["gemini_causas"] = dict(causas_fallo)

    # ---- Fase 11: alimentar el cortacircuitos ----
    #
    # Un futuro que NO levanto excepcion es un exito, aunque el aviso salga
    # "no viable": la API respondio, que es lo que importa aqui. Y cuando el
    # cortacircuito de la Fase 9 abre por un 429, los demas futuros terminan
    # en `ErrorDeCadena` y caen en `fallos_gemini`, que es correcto: la
    # cuenta es "cuanta gente contesto", no "cuantos avisos gustaron".
    #
    # Con `futuros` vacio da 0/0, que `ia_registrar` interpreta como "sin
    # llamadas": no suma ni resetea.
    #
    # Fase 18: el segundo argumento ya NO es `len(fallos_gemini)` sino
    # `fallos_servicio`. Un barrido donde todo fallo fue 400/404 llega aqui
    # como 0 exitos y 0 fallos de servicio: no suma la racha ni la resetea,
    # que es lo correcto, porque no hubo caida. Antes sumaba, y N barridos
    # seguidos con modelos incompatibles armaban el cortacircuitos y el
    # cierre decia "es un fallo de la API de Gemini" con la API viva.
    exitos_ia = max(0, len(futuros) - len(fallos_gemini))
    resumen["ia_estado"] = quota.ia_registrar(exitos_ia, fallos_servicio)
    if resumen["ia_estado"].get("activa"):
        _log(
            f"⚠️ Cortacircuitos de IA ARMADO: "
            f"{resumen['ia_estado']['consecutivos']} barridos seguidos con "
            f"fallos (umbral {resumen['ia_estado']['umbral']}). Pausa de "
            f"{resumen['ia_estado']['minutos_restantes']} min."
        )

    # Fase 14: la clave de orden dejo de ser (margen, puntos). Ese par era
    # lexicografico y en la practica mandaba SOLO el margen neto: un aviso
    # de $500 netos al 40% salia por encima de uno de $9.000 netos al 28%,
    # que es al reves de lo que conviene a quien revende. Ahora es una
    # prioridad compuesta (prioridad.orden) que mezcla ganancia neta,
    # margen neto, dias de colchon y senales comerciales del filtro, con el
    # margen neto quedando ademas como desempate para no perder la lectura
    # de siempre.
    def _clave(item):
        puntos_previos, a = item
        neto = a.get("margen_neto_porcentaje")
        if not isinstance(neto, (int, float)):
            neto = -1.0
        return prioridad.orden(int(puntos_previos or 0), a, neto)

    viables.sort(key=_clave, reverse=True)
    for puntos, a in viables:
        neto = a.get("margen_neto_porcentaje")
        _log(
            f"   [OK] VIABLE [{puntos}] prioridad "
            f"{prioridad.prioridad(puntos, a)[0]:.0f} margen neto "
            f"{neto if isinstance(neto, (int, float)) else '?'}%: "
            f"{a['title'][:52]}"
        )
    resumen["analisis"] = [a for _, a in viables]

    # ---- Fase 13: bloqueo duro previo a la notificacion ----
    #
    # Lo que la IA dicto viable no es lo que sale: sale lo que ademas pasa
    # la regla dura. El filtro va AQUI, antes de recortar, y no dentro del
    # bucle de envio, por dos razones que son la misma: un bloqueado no
    # debe ocupar una de las MAX_NOTIFICACIONES plazas (si no, un lote de
    # defensa se come el tope y avisos sanos se quedan sin mandar), y el
    # motivo tiene que quedar en el log, que es donde se diagnostica por
    # que un barrido no notifico nada.
    #
    # El bloqueado sigue contando en `viables` y sigue en `analisis`: la IA
    # si lo juzgo viable y el analisis esta guardado. Lo que no hace es
    # salir.
    notificables = filtrar_notificables(viables)
    bloqueadas = len(viables) - len(notificables)
    if bloqueadas:
        resumen["hard_reject"] = bloqueadas
        motivos_hr: dict[str, int] = {}
        for _p, _a in viables:
            _mot = str((_a or {}).get("hard_reject") or "").strip()
            if _mot:
                _log(f"   [!] hard-reject: {_mot[:74]}")
                # Se agrupa por REGLA y no por frase: el motivo trae
                # cifras ("ganancia neta $1.200,00 por debajo de $8000"),
                # y contar frases completas daria una entrada por aviso,
                # que no explica nada. Ver _clave_hard_reject.
                _k = _clave_hard_reject(_mot)
                motivos_hr[_k] = motivos_hr.get(_k, 0) + 1
        resumen["hard_reject_motivo"] = motivos_hr

    # --- Fase 22: cortes por COMPUERTA + memoria de descartes ---
    #
    # Lo que cae por TURNKEY_TRAP, AMENDMENT_HOLD o QTY_CONFLICT ya no
    # esta en `notificables` (su score queda por debajo del umbral de la
    # Fase 21), asi que aqui es el unico sitio donde se puede contar.
    # Con los canales vacios, que es el defecto, solo se apunta al log y
    # al resumen: el envio de siempre no cambia ni un byte.
    corte_friccion: list = []
    try:
        corte_friccion = corte_por_friccion(viables, notificables)
    except Exception as _e:
        _log(f"Fase 22: no se pudo montar el corte de friccion ({_e})")
    if corte_friccion:
        _nuevos = sum(1 for x in corte_friccion if x.get("nuevo"))
        resumen["corte_friccion"] = len(corte_friccion)
        resumen["corte_friccion_nuevos"] = _nuevos
        _log(
            f"   [corte] {len(corte_friccion)} avisos por compuerta "
            f"({_nuevos} vistos por primera vez)"
        )
        for _x in corte_friccion[:12]:
            _log(f"      {_x['notice_id'][:8]}: "
                 f"{_x['motivos'][0][:74]}")
        if getattr(config, "MEMORIA_DESCARTES_ACTIVA", True):
            try:
                _borrados = store.limpiar_descartes()
                if _borrados:
                    _log(f"   [memoria] {_borrados} descartes caducados")
            except Exception as _e:             # pragma: no cover
                _log(f"   [memoria] no se pudo limpiar ({_e})")

    top = notificables[: config.MAX_NOTIFICACIONES]
    if len(notificables) > config.MAX_NOTIFICACIONES:
        _log(
            f"Tope: {len(notificables)} notificables -> notificando las "
            f"{config.MAX_NOTIFICACIONES} con mejor puntaje"
        )

    for puntos, a in top:
        _log(f"   -> notificando [{puntos}]: {a['title'][:62]}")
        if config.DRY_RUN:
            _log("      (DRY_RUN: no se envia)")
            continue
        # El pre-filtro de las 🚩 (config.FILTER_OUT_HIGH_RISK_DLA). Por
        # defecto en False, asi que en la practica aqui no pasa nada y la
        # alerta sale con su bandera para aprender a clasificarla antes de
        # decidir. Solo se omite el ENVIO: el analisis ya esta guardado,
        # que es donde esta el historial, y un filtro que borra el dato no
        # deja forma de comprobar despues que habia filtrado.
        if config.FILTER_OUT_HIGH_RISK_DLA and complejidad.riesgo_alto_dla(a):
            _log("      (FILTER_OUT_HIGH_RISK_DLA: alerta 🚩 omitida)")
            resumen["omitidas_riesgo_alto"] = (
                resumen.get("omitidas_riesgo_alto", 0) + 1)
            continue
        ok = telegram_notify.enviar(
            # Fase 22: enrutamiento por veredicto. Con los canales vacios,
            # que es el defecto, `_canal_para` devuelve `chat_id` tal cual
            # y el envio es identico al de siempre.
            _canal_para(a, chat_id),
            telegram_notify.formatear_analisis(a), html_mode=True
        )
        if ok:
            resumen["notificadas"] += 1
        else:
            resumen["errores"].append(
                f"No se pudo notificar {str(a.get('notice_id'))[:8]}"
            )

    # --- Fase 22: el canal de AUDITORIA ---
    #
    # Los cortes por compuerta, que no salen al canal principal. Solo se
    # mandan los VISTOS POR PRIMERA VEZ: la memoria de descartes es
    # justamente para no re-alertar la misma basura identica barrido tras
    # barrido, y un canal de auditoria que grita lo mismo cada dos horas
    # se termina ignorando.
    if (corte_friccion and not config.DRY_RUN
            and getattr(config, "TELEGRAM_CANAL_AUDIT", "").strip()):
        _nuevos_corte = [x for x in corte_friccion if x.get("nuevo")]
        if _nuevos_corte:
            try:
                ok_aud = telegram_notify.enviar(
                    config.TELEGRAM_CANAL_AUDIT.strip(),
                    telegram_notify.formatear_auditoria(_nuevos_corte),
                    html_mode=True,
                )
                if ok_aud:
                    resumen["auditorias"] = resumen.get("auditorias", 0) + 1
            except Exception as _e:             # pragma: no cover
                _log(f"   [auditoria] no se pudo enviar ({_e})")

    # --- Fase 23: WHITELIST en la frontera de salida ---
    # Es AQUI y no dentro de `_contar_descarte` a proposito: el contador
    # interno tiene contrato propio desde la Fase 4 (tiene que seguir
    # apuntando lo que le llegue, que es como se depura una lista), y lo
    # que hay que proteger es lo que SALE. `resumen["descarte_motivo"]`
    # es lo que leen el meta-analisis, la autocalibracion y la ficha, y
    # ahi una clave inventada hace dano. Lo rechazado NO se pierde: se
    # suma a `DESCARTE_MOTIVO_RECHAZADO` y se apunta al log, que es
    # donde se mira cuando hay que anadir un motivo nuevo a la lista.
    _dm_valido, _dm_rechazado = store.validar_descarte_motivo(
        DESCARTE_POR_MOTIVO)
    if _dm_rechazado:
        for _k, _v in _dm_rechazado.items():
            DESCARTE_MOTIVO_RECHAZADO[_k] = \
                DESCARTE_MOTIVO_RECHAZADO.get(_k, 0) + _v
        _log("[whitelist] motivos de descarte fuera de la lista permitida: "
             + ", ".join(f"{k} x{v}" for k, v in sorted(_dm_rechazado.items()))
             + " (ver store.MOTIVOS_DESCARTE_PERMITIDOS)")
    resumen["descarte_motivo"] = _dm_valido
    # El pre-filtro se vuelve a publicar aqui: la cuenta se lleno
    # DENTRO del bucle y el resumen se armo antes de el.
    resumen["prefiltro"] = resumen_prefiltro()
    # El embudo completo, en el orden en que se aplica. `puntuales` y
    # `analizadas` se meten aqui aunque tambien esten en el resumen: el
    # desglose tiene que poder leerse solo, sin cruzar dos diccionarios.
    _publicar_embudo(resumen)

    # Un solo aviso de "no salio nada" por barrido, nunca uno por nada.
    #
    # Antes no se mandaba ninguno: el resumen se iba en silencio y el usuario no
    # tenia forma de saber si el bot estaba trabajando o parado. La tentacion
    # de arreglarlo mandando un mensaje cada vez que un lote venia vacio es
    # justo lo que hay que evitar: con barrido cada 2 h, un lote vacio cada
    # vez son 12 mensajes al dia de "no hay nada", y en cuanto la cuota de
    # Gemini se agota un dia, son 12 mas. Eso es saturar el canal para no
    # decir nada.
    #
    # Aqui va UNO, y solo cuando no hubo ni un viable, y con los numeros de
    # por que no hubo: cuantos avisos se vieron, cuantos pasaron el filtro y
    # cuantos se descartaron por cada motivo. Que es lo que hace falta para
    # diagnosticar sin tener que preguntar.
    if not resumen.get("viables") and not config.DRY_RUN:
        _por_que = ""
        _dm = resumen.get("descarte_motivo") or {}
        if _dm:
            _top = sorted(_dm.items(), key=lambda kv: -kv[1])[:3]
            _por_que = ("\n\nDescartes: "
                        + ", ".join(f"{k} x{v}" for k, v in _top))
        # Desglose del embudo (Fase 10). Sin esto, "Pasaron el filtro: 40"
        # sobre "Analizados por IA: 0" no decia en que tramo se frenaban los
        # 40, y un 0 es indistinguible de "hoy no habia nada bueno". Van solo
        # los tramos que dejaron algo: los que estan en cero no explican nada.
        _emb = desglose_embudo(resumen)
        if _emb:
            _por_que += "\n\n" + _emb
        # Fase 11: si el cortacircuitos se acaba de armar EN ESTE barrido, el
        # titular tiene que decirlo. "Barrido sin oportunidades" + "No es un
        # fallo" seria mentira con la API caida, y es exactamente la confusion
        # que hay que evitar: un barrido vacio y una clave muerta se leen igual
        # si no cambia el rotulo.
        _ia = resumen.get("ia_estado") or {}
        if _ia.get("activa"):
            _titulo = "<b>Análisis IA en pausa</b>"
            _cierre = (
                "<i>Esto NO es un barrido vacio: es un fallo de la API de "
                f"Gemini ({_ia.get('consecutivos', 0)} barridos seguidos sin "
                "ni un analisis bueno). Kyomoto reintenta solo en ~"
                f"{_ia.get('minutos_restantes', 0)} min y no vuelve a gastar "
                "hasta entonces.</i>"
            )
        else:
            _titulo = "<b>Barrido sin oportunidades</b>"
            _cierre = (
                "<i>No es un fallo: Kyomoto sigue trabajando. Si pasan varios "
                "barridos igual, revisa /puntajes.</i>"
            )
        telegram_notify.enviar(
            chat_id,
            f"{_titulo}\n\n"
            f"Avisos vistos: <b>{resumen.get('traidas', 0)}</b>\n"
            f"Pasaron el filtro: <b>{resumen.get('puntuales', 0)}</b>\n"
            f"Analizados por IA: <b>{resumen.get('analizadas', 0)}</b>"
            f"{_por_que}\n\n"
            f"{_cierre}",
            html_mode=True,
        )

    if fallos_gemini:
        # Esto es lo que el codigo original se tragaba en silencio. Fase 16:
        # el aviso ya no es una lista de mensajes crudos, sino un desglose por
        # CAUSA con los modelos descartados aparte. Sin eso no se puede
        # distinguir una saturacion temporal de un modelo que ni existe, que
        # eran justo los dos casos que acababan reportados como cuota
        # agotada.
        unicos = sorted(set(fallos_gemini))
        descartados = gemini_conn.modelos_invalidos() - modelos_previos
        desglose = texto_de_causas(causas_fallo, descartados)
        if gemini_conn.CAUSA_CUOTA_DIARIA in causas_fallo:
            veredicto = "SI hubo cuota diaria"
        else:
            # Fase 18: "NO hubo cuota diaria" dejaba sin rotulo al fallo que
            # mando de verdad. El tenia que inferir la saturacion de 503 o el
            # 400/404 leyendo el desglose a mano; ahora se nombra aqui, que es
            # la linea que se lee entera sin mirar nada mas.
            dominante = next(
                (c for c in _ORDEN_CAUSAS if causas_fallo.get(c)), "")
            veredicto = (
                "NO hubo cuota diaria; fallo dominante "
                f"{_ETIQUETA_CONTADA.get(dominante, 'sin clasificar')}; "
                "no corta el barrido"
            )
        resumen["errores"].append(
            f"Gemini fallo {len(fallos_gemini)}/{len(a_analizar)} veces "
            f"[{desglose}] ({veredicto}; {presupuesto_local()}): "
            + " | ".join(unicos[:3])
        )
        _log(f"⚠️ Gemini fallo {len(fallos_gemini)} veces "
             f"[{desglose}]: {unicos[0][:200]}")

    # ---- Linea de monitoreo del ciclo completo ----
    # Los tres numeros, en el orden en que se va descartando, para saber en
    # que capa mirar cuando no llega nada:
    #   X grande y Y pequeno  -> el veto NAICS o el filtro de titulo
    #   Y grande y Z en cero   -> Gemini esta rechazando todo
    #   Z > 0 y notificadas 0  -> fallo al enviar (el bug del HTML)
    _x = resumen.get("traidas", 0)
    _y = resumen.get("puntuales", 0)
    _z = resumen.get("viables", 0)
    _conv = (_z / _y * 100) if _y else 0.0
    print(
        f"SAM.gov devueltos: {_x} | Pasaron filtro: {_y} | "
        f"Aprobados por Gemini: {_z} "
        f"(conversion {_conv:.1f}%, notificados {resumen.get('notificadas', 0)})"
    )
    # Resumen estadistico de fin de ciclo (Fase 15, requisito 4). Va
    # DESPUES de la linea compacta de siempre: aquella sirve para ver de
    # un vistazo si el ciclo rindio, y esta para saber POR QUE no lo hizo.
    # Se guarda ademas en el resumen, para que quien lo consuma (main,
    # /debug, un test) no tenga que reimprimirlo.
    resumen["resumen_ciclo"] = resumen_ciclo(resumen)
    print(resumen["resumen_ciclo"])

    return resumen


def redactar_fallo(chat_id: str, resumen: dict) -> None:
    """Si algo sale mal de verdad, avisar. Nunca fallar en silencio."""
    if config.DRY_RUN:
        return
    if resumen.get("sam_tope"):
        telegram_notify.enviar(
            chat_id,
            "🔋 <b>SAM.gov me dijo que me calle</b> (ᐢ..ᐢ)\n\n"
            "Llegue al tope de peticiones diarias de la API publica. Vuelve a "
            f"funcionar <b>{telegram_notify._esc(resumen['sam_tope'])}</b>.\n\n"
            "No es un error tuyo ni mio: es el limite del plan gratuito de "
            "SAM.gov. Kyomoto no perdio nada; lo que no vio queda pendiente "
            "para cuando vuelva.",
            html_mode=True,
        )
    if not resumen["errores"]:
        return
    cuerpo = "🚨 <b>El barrido termino con problemas</b>\n\n"
    for e in resumen["errores"][:5]:
        cuerpo += f"• <code>{telegram_notify._esc(e[:400])}</code>\n"
    # Fase 16: el "lo mas probable es la cuota" se emetia con SOLO ver la
    # palabra GEMINI en cualquier error, y era exactamente el falso positivo
    # que confundia al usuario: un 503 o un modelo inexistente acababa
    # traducido como "la cuota de Google se agoto" con el presupuesto del dia
    # casi entero sin gastar. Ahora el veredicto lo decide el escaner.
    if config.GEMINI_API_KEY and any("GEMINI" in e.upper()
                                     for e in resumen["errores"]):
        if resumen.get("gemini_cuota_diaria"):
            cuerpo += (
                "\n<b>Lo mas probable:</b> la cuota DIARIA de Google se "
                "agoto. Manda <code>/cuota</code> para ver el detalle."
            )
        else:
            cuerpo += (
                "\n<b>Nota:</b> NO fue cuota diaria de Google: el "
                "presupuesto local sigue disponible. Manda "
                "<code>/cuota</code> para ver el detalle."
            )
    telegram_notify.enviar(chat_id, cuerpo, html_mode=True)
