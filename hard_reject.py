# -*- coding: utf-8 -*-
"""
hard_reject.py - el bloqueo duro previo a la notificacion (Fase 13).

Hay dos formas de que un aviso no llegue a Telegram: que la IA lo declare
no viable, o que AQUI se diga que no pasa. Esta es la segunda, y manda:
corre despues del analisis y antes de `telegram_notify.enviar`, dentro de
`scanner.filtrar_notificables`, y no se puede saltar con un score alto.

Por que un modulo aparte y no dentro de los que ya existen:

  * `filters.puntuar` vive ANTES del analisis y solo ve el aviso crudo; a
    aqui hacen falta el resultado (dias al cierre, ganancia neta).
  * `friction_engine` es un motor de riesgo congelado por tests. Meterle
    una regla de negocio lo convertiria en algo que ya no es, y el score
    dejaria de significar solo riesgo.
  * `diamond_engine` responde "cuanto vale y de simple es venderlo"; esta
    capa responde "sale o no sale", que es otra pregunta y otro umbral.
    Que hoy ambos tiren de 8.000 no los hace la misma cosa.

MODULO PURO: ni red, ni store, ni Gemini, ni Telegram. Solo `re` y
`config`. Por eso se prueba en frio, y por eso `motivo_bloqueo` NUNCA
lanza: si un aviso no se puede evaluar, no se notifica, que es
exactamente el sentido de existir de esta capa.

DOS DECISIONES QUE ESTAN ESCRITAS AQUI Y NO SE DISCUTEN:

  1. FALLA CERRADA. Sin fecha de cierre verificable, o sin ganancia neta
     verificable, no hay notificacion: lo que no se puede afirmar no se
     afirma. Un aviso sin esas dos cifras no puede demostrar los dias ni
     los dolares, y mandarlo seria confiar en el silencio.
     LA UNICA EXCEPCION es el presupuesto no publicado (Fase 15, requisito
     3): si el gobierno no puso monto, no hay cifra que demostrar, y ahi
     manda el puntaje COMERCIAL en vez de la ganancia. No es un bypass del
     umbral de 8.000: es otro umbral distinto, sobre otra pregunta, y el
     aviso sale ademas marcado como "Presupuesto no publicado - Evaluar
     cotizacion". Ver `_motivo`, seccion 2c.
  2. GANANCIA NETA, NO BRUTA. El umbral se mide contra
     `ganancia_neta_usd`, que en gemini_analyzer es
     `ganancia_total - factoring - flete`. Ademas se comprueba que no
     supere el valor del contrato: una ganancia mayor que el contrato es
     un numero inflado, y un numero inflado no es un umbral, es un error.
"""
from __future__ import annotations

import re

import config


# ---------------------------------------------------------------------------
# 1) Las tablas del bloqueo
# ---------------------------------------------------------------------------
# Oficinas y comandos de alto riesgo o defensa pesada. Se buscan en el
# campo de agencia Y en el texto completo: "NAVSUP WSS" aparece en el
# titulo de los avisos que la oficina publica, y descartar solo por el
# campo dejaria pasar los que la traen escrita en la descripcion.
OFICINAS_ALTO_RIESGO = (
    "NAVSUP WEAPON SYSTEMS SUPPORT",
    "NAVSUP WSS",
    "DLA AVIATION",
    "DLA LAND",
    "ACC-RSA",
)

# PSC de armamento, aviacion o vision nocturna militar. Se comprueba en el
# CAMPO `psc`, no en el texto: un codigo de 4 digitos suelto en una
# descripcion es un numero de parte, y descartar por eso seria descartar
# medio catalogo comercial.
PSC_BLOQUEADO = ("1440", "1650", "5855")

# Palabras clave de armamento, optica/vision nocturna o aeronaves militares.
# Van en titulo, descripcion o texto del pliego.
PALABRAS_BLOQUEO = (
    "HIMARS",
    "ENVG",
    "AN/PVS",
    "NIGHT VISION",
    "LIGHT INTERFERENCE FILTER",
    "GUIDED MISSILE",
    "LAUNCHERS",
    "WEAPON SYSTEMS",
    "B-1",
)

# Clausulas, estandares o requisitos de alta friccion. Van en la
# descripcion o en el texto extraido del pliego, que es donde estan: el
# resumen de SAM.gov nunca trae el 52.209-3, esta en el PDF.
#
# Fase 15: se anaden los dos que faltaban del requerimiento, la
# calificacion QPL/QML OBLIGATORIA y la fabricacion a plano (build to
# print). Los dos son exactamente el mismo problema que "FIRST ARTICLE" y
# "TECHNICAL DATA PACKAGE": convierten comprar un producto comercial en
# presentar un programa industrial.
CLAUSULAS_BLOQUEO = (
    "FIRST ARTICLE",
    "52.209-3",
    "52.209-4",
    "SOURCE APPROVAL",
    "APPROVED SOURCE",
    "TECHNICAL DATA PACKAGE",
    "LIMITED TDP",
    "MIL-PRF-",
    "MIL-STD-2073",
    "MIL-STD-130",
    "252.211-7003",
    # --- Fase 15: calificacion obligatoria y fabricacion a plano ---
    "QUALIFIED PRODUCT LIST",
    "QUALIFIED MANUFACTURER LIST",
    "QPL",
    "QML",
    "SOURCE CONTROLLED DRAWING",
    "BUILD TO PRINT",
    "BUILD-TO-PRINT",
    "MANUFACTURE TO PRINT",
    "MANUFACTURED TO PRINT",
)

# --- Servicios puros, obra y friccion operativa (Fase 15, requisito 2) ----
#
# El arquetipo que Kyomoto NO quiere: contratos cuya obligacion principal es
# prestar personas, tiempo o obra, no entregar bienes fisicos nuevos.
#
# PRECISION SOBRE VOLUMEN, a proposito. Aqui NO entra "maintenance",
# "installation", "construction" ni "consulting" a solas: esas palabras
# aparecen dentro de la descripcion de un producto perfectamente comprable
# ("spares for the maintenance of the generator", "construction materials"
# en el PSC 4520), y un veto sobre una palabra suelta se comeria el
# catalogo entero. Solo entran FORMULAS de contrato de servicio, que no
# pueden escribirse en una orden de compra de productos.
#
# filters.puntuar ya se ocupa del relleno de servicio (NAICS de servicios
# = veto, tres terminos de servicio en el titulo = veto, -5 por oculto).
# Esto es la capa de despues, para el que llego hasta aqui con el texto
# completo del pliego en la mano.
SERVICIOS_BLOQUEO = (
    # Mano de obra y personal
    "LABOR ONLY",
    "MANPOWER",
    "PERSONNEL SERVICES",
    "STAFFING SERVICES",
    "TIME AND MATERIALS",
    "LABOR HOUR",
    "LABOR HOURS",
    # Consultoria y soporte
    "CONSULTING SERVICES",
    "ADVISORY SERVICES",
    "MANAGEMENT SUPPORT",
    "IT SUPPORT SERVICES",
    "HELP DESK SUPPORT",
    "SYSTEM INTEGRATION SERVICES",
    # Servicios recurrentes en sitio
    "RECURRING MAINTENANCE",
    "ONGOING MAINTENANCE",
    "MAINTENANCE SERVICES",
    "MAINTENANCE CONTRACT",
    "JANITORIAL",
    "CUSTODIAL",
    "LANDSCAPING",
    "SNOW REMOVAL",
    # Obra civil
    "CONSTRUCTION OF",
    "CONSTRUCTION SERVICES",
    "CIVIL WORKS",
    "PUBLIC WORKS",
    "PAVEMENT REPAIR",
    "ROADWAY REPAIR",
    "RENOVATION OF",
    "BUILDING REPAIR",
    # Arrendamientos
    "LEASE OF",
    "LEASE AGREEMENT",
    "RENTAL OF EQUIPMENT",
    # Software a medida
    "SOFTWARE DEVELOPMENT",
    "DEVELOP SOFTWARE",
    "CUSTOM SOFTWARE",
    "SOFTWARE AS A SERVICE",
    "HELPDESK SOFTWARE",
)


# Tokens que necesitan limites de palabra a los dos lados.
#
# `B-1` es el caso original: sin limites `\bB-1\b` pasaria a casar dentro
# de cualquier parte que lo traiga ("XB-1"), y con ellos solo matchea como
# token suelto, que es como lo escribe SAM.gov en un titulo de valvula.
#
# Fase 15: `QPL` y `QML` entran en la misma lista por el motivo contrario
# pero igual de importante: son cadenas de TRES letras, y sin limites
# casarian dentro de numeros de parte, codigos y cualquier texto raro.
# Con limites, "QPL-81785" SI matchea (el guion es frontera) y "123QPL45"
# no, que es exactamente la distincion que hace falta.
#
# El resto son cadenas largas y distintivas, donde casar el substring basta
# y es mas permisivo con las variantes de espaciado: "MIL-PRF-" termina en
# guion, y darle `\b` al final dejaria de matchear "MIL-PRF-81785", porque
# la frontera despues de un guion no existe si viene un espacio.
_CON_LIMITES = frozenset({"B-1", "QPL", "QML"})


def _patron(token: str) -> re.Pattern:
    """
    El regex de un token, en cualquier mayuscula.
    """
    if token in _CON_LIMITES:
        return re.compile(r"\b%s\b" % re.escape(token), re.I)
    return re.compile(re.escape(token), re.I)


# Tuplas (token, regex) para poder devolver el TOKEN en el motivo y no el
# pattern compilado, que con re.escape sale lleno de barras y no se lee.
_PALABRAS = tuple((t, _patron(t)) for t in PALABRAS_BLOQUEO)
_CLAUSULAS = tuple((t, _patron(t)) for t in CLAUSULAS_BLOQUEO)
_OFICINAS = tuple((t, _patron(t)) for t in OFICINAS_ALTO_RIESGO)
_SERVICIOS = tuple((t, _patron(t)) for t in SERVICIOS_BLOQUEO)

# El PSC con limites de palabra: "1650" no puede casar dentro de "51650".
_PSC = re.compile(r"\b(?:%s)\b" % "|".join(re.escape(c) for c in PSC_BLOQUEADO),
                  re.I)

# --- Set-aside obligatorio -------------------------------------------------
#
# COINCIDENCIA POSITIVA, no negativa. Un valor que no se reconoce NO es
# reserva: "No Set aside used", "Unrestricted" o un campo vacio tienen que
# dar False, y solo un programa de pequena empresa con nombre reconocido
# da True.
#
# Se normaliza antes de comparar, igual que hace filters: SAM.gov manda
# "TOTAL SMALL BUSINESS SET-ASIDE" y "8(a)" llega con parentesis y
# guion. `[^A-Z0-9]+ -> espacio` deja "8 A SET ASIDE" y "TOTAL SMALL
# BUSINESS SET ASIDE", que es con lo que se compara.
#
# Nota: NO se llama a filters.set_aside_permitido, porque esa funcion
# devuelve True para Unrestricted y N/A -que es justo lo que AQUI hay que
# rechazar-.
_SET_ASIDE_PYME = (
    re.compile(r"\bSMALL BUSINESS\b", re.I),
    # Con `\b` a los dos lados: sin el de la derecha "8 A" casaria dentro
    # de "8 AVG" y cualquier texto raro pasaria por reserva.
    re.compile(r"\b8\s*A\b", re.I),
    re.compile(r"\bHUB\s*ZONE\b", re.I),
    re.compile(r"\b(?:ED)?WOSB\b", re.I),
    re.compile(r"\bSDVOSB\b", re.I),
    re.compile(r"\bVOSB\b", re.I),
    re.compile(r"\bSBA\b", re.I),
)


# ---------------------------------------------------------------------------
# 2) Lectores de dato
# ---------------------------------------------------------------------------
def _campo(a, *ruta: str):
    """Baja por una ruta de claves devolviendo None si algo falta."""
    v = a
    for k in ruta:
        if not isinstance(v, dict):
            return None
        v = v.get(k)
    return v


def _moneda(v) -> float | None:
    """
    Un numero de dinero, o None si no lo es.

    NUNCA inventa: "a consultar" da None, no 0. Y un bool no vale, porque
    `isinstance(True, int)` es True y `True` como dolares seria un aviso
    con ganancia de un dolar contado como numero.
    """
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        limpio = re.sub(r"[^0-9.\-]", "", v.strip())
        if not limpio or limpio in ("-", ".", "-."):
            return None
        try:
            return float(limpio)
        except ValueError:
            return None
    return None


def _entero(v) -> int | None:
    n = _moneda(v)
    return None if n is None else int(n)


def _set_aside_pyme(valor) -> bool:
    """¿Este set-aside es un programa de pequena empresa reconocido?"""
    if valor is None:
        return False
    plano = re.sub(r"[^A-Z0-9]+", " ", str(valor).upper())
    plano = " ".join(plano.split())
    if not plano:
        return False
    return any(p.search(plano) for p in _SET_ASIDE_PYME)


# ---------------------------------------------------------------------------
# 3) El juicio
# ---------------------------------------------------------------------------
def _motivo(a: dict, texto: str) -> str:
    """El motivo del bloqueo, o "" si el aviso pasa. Puede lanzar; lo envuelve `motivo_bloqueo`."""
    titulo = str(a.get("title") or "")
    agencia = str(a.get("agencia") or "")
    psc = str(a.get("psc") or "")

    # El texto que se barre. El titulo y la agencia se meten AQUI y no solo
    # en sus campos: `texto` lo compone quien llama y a veces trae solo el
    # pliego, y un HIMARS en el titulo tiene que descartarse igual.
    haystack = "\n".join((titulo, agencia, str(texto or "")))

    # --- 1a) Oficinas y comandos de alto riesgo ---------------------------
    for token, p in _OFICINAS:
        if p.search(haystack):
            return f"oficina de alto riesgo: {token}"

    # --- 1b) PSC de armamento, aviacion o vision nocturna -----------------
    m_psc = _PSC.search(psc) if psc else None
    if m_psc:
        return f"PSC de armamento o defensa: {m_psc.group(0)}"

    # --- 1c) Palabras clave de armamento, optica o aeronaves --------------
    for token, p in _PALABRAS:
        if p.search(haystack):
            return f"palabra clave de defensa: {token}"

    # --- 1d) Clausulas y estandares de alta friccion ----------------------
    for token, p in _CLAUSULAS:
        if p.search(haystack):
            return f"clausula de alta friccion: {token}"

    # --- 1e) Servicios puros, obra, arrendamiento, software a medida ------
    # Fase 15. Van las FORMULAS de contrato de servicio, nunca una palabra
    # suelta: ver SERVICIOS_BLOQUEO por que "maintenance" o "construction"
    # a solas descartarian productos legitimos.
    for token, p in _SERVICIOS:
        if p.search(haystack):
            return f"arquetipo de servicio u obra: {token}"

    # --- 2a) Set-aside obligatorio ---------------------------------------
    if not _set_aside_pyme(a.get("set_aside")):
        detalle = str(a.get("set_aside") or "").strip()[:40]
        if detalle:
            return f"sin Small Business Set-aside (viene: {detalle})"
        return "sin Small Business Set-aside"

    # --- 2b) Dias hasta el cierre ----------------------------------------
    dias = _entero(_campo(a, "diagnostico", "days_to_deadline"))
    if dias is None:
        # Falla cerrada: sin fecha no se pueden demostrar los dias.
        return "sin fecha de cierre verificable"
    if dias < config.HARD_REJECT_MIN_DIAS:
        return (f"cierre demasiado pronto: {dias} dias "
                f"(minimo {config.HARD_REJECT_MIN_DIAS})")

    # --- 2c) Ganancia neta ------------------------------------------------
    ganancia = _moneda(a.get("ganancia_neta_usd"))
    if ganancia is None:
        # --- Presupuesto no publicado (Fase 15, requisito 3) ---
        #
        # Muchas licitaciones civiles (DOE, USDA, DOI, VA...) llegan SIN
        # monto estimado. Sin monto no hay valor, sin valor no hay ganancia
        # calculable, y aqui se devolvia "sin ganancia neta verificable":
        # el aviso moria, pero la causa real -que el gobierno no publico
        # el presupuesto- no aparecia en ningun log.
        #
        # Esta rama NO relaja el umbral de 8.000 dolares: lo sustituye por
        # otro distinto sobre el puntaje COMERCIAL, que es lo unico que
        # queda cuando no hay cifras. Un aviso sin presupuesto y con senal
        # comercial floja sigue bloqueado, que es lo que toca.
        #
        # La condicion es `is False` y no `not`: los registros antiguos y
        # los analisis de los tests no traen la clave, y a ellos les sigue
        # correspondiendo el fallo cerrado de siempre.
        if a.get("presupuesto_publicado") is False:
            puntos = _entero(a.get("puntaje_comercial"))
            umbral = config.PUNTAJE_MINIMO_SIN_PRESUPUESTO
            if puntos is not None and puntos >= umbral:
                return ""
            if puntos is None:
                return ("presupuesto no publicado y sin puntaje comercial "
                        "que lo respalde")
            return (f"presupuesto no publicado y puntaje comercial {puntos} "
                    f"por debajo de {umbral}")
        return "sin ganancia neta verificable"
    if ganancia < config.HARD_REJECT_MIN_GANANCIA:
        return (f"ganancia neta ${ganancia:.2f} por debajo de "
                f"${config.HARD_REJECT_MIN_GANANCIA}")

    # Inconsistencia: una ganancia mayor que el contrato es un numero
    # inflado. Solo se aplica si el valor existe y es positivo; sin valor
    # no hay contra que comparar, y el umbral de arriba ya se cumplio.
    valor = _moneda(a.get("valor_contrato_usd"))
    if valor and ganancia > valor:
        return (f"ganancia neta ${ganancia:.2f} mayor que el contrato "
                f"${valor:.2f}: cifra inconsistente")

    return ""


def motivo_bloqueo(a, texto: str = "") -> str:
    """
    El motivo por el que `a` NO debe notificarse, o "" si pasa el bloqueo.

    Es la unica puerta de entrada a esta capa. NUNCA lanza: si `a` no es
    un dict, o si algo dentro revienta, devuelve un motivo y el aviso se
    queda sin notificar. Un error aqui no puede convertirse en un envio.
    """
    try:
        if not isinstance(a, dict):
            return "registro no legible: no se puede validar"
        return _motivo(a, str(texto or ""))
    except Exception as e:
        return f"no se pudo validar ({type(e).__name__}: {e})"[:200]


def rechazado(a, texto: str = "") -> bool:
    """True si hay que bloquearlo. Atajo legible para los puntos de envio."""
    return bool(motivo_bloqueo(a, texto))
