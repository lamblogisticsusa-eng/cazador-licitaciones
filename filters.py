"""
filters.py - Pre-filtro de oportunidades. Coste CERO en API de IA.

Funciona en dos fases para no malgastar cuota de Gemini:

  Fase A (solo titulo + NAICS + PSC):  descarta de golpe la mayoria del ruido.
  Fase B (titulo + NAICS + PSC + descripcion):  reordena las que pasaron.

Regla de oro: si NAICS_SERVICIOS dice que es servicio, es servicio, aunque el
titulo diga "supply". Por eso el veto de NAICS gana sobre todo lo demas.
"""
from __future__ import annotations

import re

import config
import sam_api

_NORMAL = re.compile(r"[^a-z0-9 ]+")


def _texto(valor) -> str:
    return _NORMAL.sub(" ", str(valor or "").lower())


def naics_de(opp: dict) -> str:
    """Devuelve el prefijo NAICS de 3 digitos. La API puede dar naicsCode o
    naicsCodes[] (lista), y a veces ya viene con guiones."""
    crudo = opp.get("naicsCode") or ""
    if not crudo:
        lista = opp.get("naicsCodes") or []
        crudo = lista[0] if lista else ""
    digitos = re.sub(r"\D", "", str(crudo))[:3]
    return digitos


def es_bien_por_naics(opp: dict) -> bool | None:
    """True=bien, False=servicio, None=NAICS desconocido."""
    p = naics_de(opp)
    if len(p) < 3:
        return None
    if p in config.NAICS_SERVICIOS:
        return False
    if p in config.NAICS_BIENES:
        return True
    return None


def _pais_extranjero(opp: dict) -> tuple[str, bool]:
    """
    Devuelve (pais, es_confiable) si el lugar de entrega NO es Estados Unidos.

    es_confiable=True cuando el countryCode de la API lo dice. False cuando
    solo aparece el nombre en el texto, que puede ser incidental ("fabricado
    en Alemania" en un aviso que se entrega en Ohio).
    """
    pop = opp.get("placeOfPerformance") or {}
    pais = pop.get("country")
    codigo = ""
    if isinstance(pais, dict):
        codigo = str(pais.get("code") or pais.get("name") or "").upper()
    if codigo and codigo not in ("USA", "US", "UNITED STATES", "AMERICA"):
        return codigo, True

    crudo = " ".join(
        str(pop.get(clave, "")) for clave in ("city", "country", "state")
    ).lower()
    if not crudo.strip():
        ofi = opp.get("officeAddress") or {}
        crudo = f"{ofi.get('city','')} {ofi.get('countryCode','')}".lower()

    for nombre in config.PAISES_EXTRANJEROS:
        if nombre in crudo:
            return nombre, False
    return "", False


def _coincide(texto: str, diccionario: set) -> int:
    return sum(1 for palabra in diccionario if palabra in texto)


def _es_psc_producto(psc: str) -> bool:
    """
    True si el PSC es un codigo de 4 digitos valido.

    Un PSC bien formado significa que hay una CLASIFICACION de producto o
    servicio, y en la practica de la compra tangible es lo que se ve. Se
    acepta el rango entero 1000-9999 a proposito: una lista blanca obliga a
    ir anoadiendo codigos a mano cada vez que aparece uno, y los que faltan
    son precisamente los que no se saben a escribir (piezas navales,
    material de construccion, cableado), que son los buenos para este
    negocio).
    construccion, cableado), que son los buenos para este negocio.

    No es un veto: quien llama decide el peso, y aqui son +1. Las familias
    que si son servicios (5800 software, 9710 consulting) las filtran las
    palabras del titulo y Gemini al leer la especificacion.
    """
    if not psc or len(psc) != 4 or not psc.isdigit():
        return False
    return config.PSC_MINIMO <= int(psc) <= config.PSC_MAXIMO


def _es_familia_cots_industrial(psc: str) -> bool:
    """
    True si el PSC cae en una familia de suministros industriales estandar o
    ferreteria comercial (43xx, 47xx, 48xx, 51xx, 53xx).

    Es el bypass del filtro de alta complejidad para articulos COTS de repuesto:
    rodamientos, valvulas, empaqueturas, mangueras, cables, herramientas y
    repuestos de maquinaria. El aviso compra una PIEZA de un sistema que ya
    existe, no un sistema nuevo, asi que las palabras de plataforma o armamento
    que pueda traer el titulo no son un motivo para descartar: lo que descarta a
    un negocio de reventa de repuestos es que sea servicio, o que no haya
    producto tangible.

    Fuera de esas familias (defensa, aeroespacial, naval, armamentaria) devuelve
    False y el aviso pasa por el filtro de alta complejidad normal.
    """
    prefijo = _texto(psc).strip()[:2]
    return bool(prefijo) and prefijo in config.PSC_COTS_INDUSTRIAL


# --- Exclusiones COTS Easy-Supply (10-oct-2026) ---------------------------
#
# Compiladas aqui, una vez al cargar el modulo, no en cada aviso: el filtro
# corre para cientos por barrido y no tiene sentido abrir un regex por aviso.
#
# Y llevan LIMITE DE PALABRA las siglas cortas. No por estetica: "itar" esta
# DENTRO de "military", "maritime", "similar" y "particular". Con `in` a secas,
#
#     Material must be of military CoC origin, strictly certified.
#
# matchea "itar" por el "milITARy" y descarta un aviso que habla de origen
# militar NORMAL, que es justo de los que hay que aceptar.
#
# La alternancia va de mas largo a mas corto porque en regex el orden importa:
# "dd 250" tiene que probarse antes que "dd".
import re as _re_cots


def _compilar_cots(palabras):
    ordenadas = sorted({p.strip().lower() for p in palabras if p and p.strip()},
                       key=len, reverse=True)
    if not ordenadas:
        return _re_cots.compile(r"(?!x)x")          # nunca matchea
    cuerpo = "|".join(_re_cots.escape(p) for p in ordenadas)
    return _re_cots.compile(r"(?:\b(?:" + cuerpo + r")\b)")


# v5.2.0: la exclusion de alta complejidad se restringe a las palabras SEVERAS
# de armamento pesado (config.EXCLUSION_COMPLEJIDAD_DEFENSA_SEVERA). Antes la
# lista era amplia: un aviso de plataforma militar o de municion se descartaba
# por el encabezado de la licitacion. Con la lista severa, que es la que implica
# fabricar/rediseñar un sistema de armas, un misil guiado, un nuclear, una arma
# explosiva, un warhead o la propulsión de un submarino, el filtro se mantiene
# para lo que de verdad conviene descartar, y los articulos COTS de repuesto
# (rodamientos, valvulas, empaqueturas, mangueras, cables) pasan por el bypass.
_RE_DEFENSA = _compilar_cots(config.EXCLUSION_COMPLEJIDAD_DEFENSA_SEVERA)
_RE_COMBUSTIBLE = _compilar_cots(config.EXCLUSION_COMBUSTIBLE_DEFENSA)
_RE_ORIGEN = _compilar_cots(config.EXCLUSION_CERTIFICACION_ORIGEN)

# La etiqueta que se pide en el log de descarte.
TAG_ALTA_COMPLEJIDAD = "high_complexity_defense"

# =====================================================================
# v5.0.0 - PRE-CUALIFICACION POR CAPAS
# =====================================================================
# Tres filtros por codigo que corren ANTES de la llamada a Gemini. Todo lo que
# hay aqui trabaja con lo que SAM.gov devuelve, y NUNCA lanza: un campo a None
# o un tipo raro se trata como "no lo sé", no como una excepción. Un filtro que
# revienta con un aviso raro es un filtro que ha dejado de filtrar.

import re as _re

# Servicios de taller o mantenimiento. El patron lleva (?i) DENTRO, para que
# sea autocontenido y se pueda pegar en una prueba sin banderas aparte.
_RE_MANTENIMIENTO = _re.compile(
    r"(?i)\b(repair|modification|overhaul|maintenance|reman|refurbish)\b")
_RE_ARMAMENTO = _re.compile(
    r"(?i)\b(f-15|f-16|f-22|f-35|aircraft coatings|missile|munition|warhead"
    r"|torpedo)\b")

# El campo de set-aside de SAM.gov se llama typeOfSetAside. Se aceptan los dos
# por si el analysis ya lo renombro.
_CAMPOS_SET_ASIDE = ("typeOfSetAside", "setAside", "set_aside")


def _valor_set_aside(opp: dict) -> str:
    """El set-aside del aviso, en mayusculas y sin comas sobrantes. "" si no hay."""
    if not isinstance(opp, dict):
        return ""
    for campo in _CAMPOS_SET_ASIDE:
        v = opp.get(campo)
        if v is None:
            continue
        s = _texto(v).upper().strip()
        if s:
            return s
    return ""


def set_aside_permitido(opp: dict) -> tuple[bool, str]:
    """
    ¿Puede L.A.M.B. presentarse a este aviso?

    COMPARA POR PALABRA, NO POR IGUALDAD. Y no es un detalle: SAM.gov manda
    "TOTAL SMALL BUSINESS SET-ASIDE", y el permiso es "TOTAL SMALL BUSINESS".
    Con igualdad se devolvía 0 justo al set-aside que más le conviene a una
    empresa unipersonal, que es lo que este módulo tiene que proteger.

    Un set-aside ausente o vacío NO se rechaza: hay avisos que no lo traen, y
    sin ese dato no hay motivo para descartarlos.
    """
    valor = _valor_set_aside(opp)
    # "N/A" LLEGA COMO "N A". _texto() normaliza los separadores, asi que la
    # barra ya no esta cuando se compara. Sin contemplarlo aqui, un aviso con
    # set-aside "N/A" -que es un valor perfectamente normal de SAM.gov-
    # salia con 0 puntos por no estar en la lista de permitidos.
    #
    # Ojo con lo que significa esto: un valor que no se reconoce NO se
    # rechaza por ser raro. Se rechaza solo si se reconoce como un programa de
    # certificacion al que L.A.M.B. no puede presentarse. La duda preferible.
    NA_EQUIVALENTES = ("", "NA", "N A", "N/A", "NAN", "NONE", "NONE - NO "
                       "SET-ASIDE", "NO SETASIDE", "UNRESTRICTED",
                       "FULL AND OPEN", "FULLY OPEN")
    if valor in NA_EQUIVALENTES:
        return True, valor
    plano = _re.sub(r"[^A-Z0-9 ]+", " ", valor)
    plano = " ".join(plano.split())
    for permitido in config.SET_ASIDES_PERMITIDOS:
        clave = _re.sub(r"[^A-Z0-9 ]+", " ", str(permitido).upper()).strip()
        if not clave:
            continue
        if clave in plano or plano in clave:
            return True, valor
    return False, valor


# ---------------------------------------------------------------------------
# Fase 21: pre-filtro de INGESTA.
#
# Solo lo legal o fisicamente inviable. Todo lo demas sigue puntuando y
# sigue guardandose en SQLite: el filtro marca y descarta de la ALERTA
# TEMPRANA, no borra historial, porque sin historial no se puede recalibrar
# un umbral despues sin haber perdido los datos que lo justificarian.
# ---------------------------------------------------------------------------
_RE_FRASES: dict = {}


def _patron_frase(frase: str):
    """
    La frase como patron con limites de palabra, compilada y cacheada.

    Limites de palabra y no `\b` pelado: `on-site` termina en `-`, y `\b`
    tras la `e` se cumple tambien dentro de `on-site-removal`, que es otra
    cosa. `(?<![A-Za-z0-9])` / `(?![A-Za-z0-9])` cortan limpio en ambos
    lados sin romper los guiones.
    """
    p = _RE_FRASES.get(frase)
    if p is None:
        p = _re.compile(r"(?<![A-Za-z0-9])" + _re.escape(frase)
                        + r"(?![A-Za-z0-9])", _re.I)
        _RE_FRASES[frase] = p
    return p


def exclusion_ingesta(opp: dict, descripcion: str = "") -> tuple[str, str]:
    """
    ¿Este aviso se descarta de la alerta temprana, y por que?

    Fase 21. Devuelve `("", "")` cuando el aviso sigue en juego, o
    `(ETIQUETA, detalle)` cuando no. Dos capas, y las dos son configurables
    por entorno:

      EXCLUDED_SET_ASIDE   legal: reservado a una certificacion que L.A.M.B.
                           no posee (8(a), HUBZone, SDVOSB, WOSB, EDWOSB).
                           Se apoya en `set_aside_permitido`, que es la
                           misma regla de siempre: no se reimplementa la
                           lista de permitidos, se etiqueta lo que ya
                           estaba pasando.

      EXCLUDED_SERVICE     fisico: obra civil, servicio presencial o
                           fabricacion a medida. `EXCLUDED_SERVICE_KEYWORDS`
                           trae formulas, no palabras sueltas.

    LA GUARDIA DE PRODUCTO, que es lo que evita el falso positivo caro:
    si el TITULO nombra producto (`supply`, `valves`, `fasteners`...), el
    aviso es un suministro que menciona la palabra de pasada y NO se
    descarta. "Supply of construction materials and fasteners" es PSC 4520
    y pasa; "Construction of the access road" no nombra producto y cae.
    hard_reject hace el mismo corte con SERVICIOS_BLOQUEO (formulas, nunca
    una palabra sola), y las dos capas tienen que fallar del mismo lado.
    """
    if not isinstance(opp, dict):
        return "", ""

    # --- 1) Capa legal: set-aside ---
    ok_sa, valor_sa = set_aside_permitido(opp)
    if not ok_sa:
        return (config.EXCLUDED_SET_ASIDE_TAG,
                f"set-aside '{valor_sa or '(sin dato)'}' reservado a una "
                "certificacion que L.A.M.B. no posee")

    # --- 2) Capa fisica: obra / servicio presencial / fabricacion a medida ---
    if not getattr(config, "EXCLUDED_SERVICE_ACTIVO", False):
        return "", ""
    palabras = getattr(config, "EXCLUDED_SERVICE_KEYWORDS", ()) or ()
    if not palabras:
        return "", ""

    titulo = _texto(opp.get("title"))
    cuerpo = (_texto(descripcion)
              or _texto(opp.get("description_original")))
    if not titulo and not cuerpo:
        return "", ""

    # Guardia de producto: un titulo que nombra producto es un suministro.
    if titulo and _coincide(titulo, config.PALABRAS_PRODUCTO):
        return "", ""

    combo = f"{titulo} {cuerpo}".strip()
    for frase in palabras:
        bruto = str(frase)
        # `_texto` normaliza: quita guiones y pasa a minusculas, asi que
        # "on-site" nunca casaria contra "on site installation" si solo se
        # mira la keyword tal cual. La keyword pasa por la MISMA
        # normalizacion y se prueba en las dos formas.
        if (_patron_frase(bruto).search(combo)
                or _patron_frase(_texto(bruto)).search(combo)):
            return (config.EXCLUDED_SERVICE_TAG,
                    f"keyword negativa '{bruto}'")
    return "", ""


def _bypass_aprendido(texto: str) -> str:
    """
    El token de bypass aprendido que aparece en el texto, o "" si ninguno.

    Fase 4: dynamic_whitelist_tokens lo aprende el meta-analisis de cada
    barrido (autocalibracion.py) y marca los articulos COTS legitimos cuya
    palabra ambigua los estaba hundiendo. Se compara con limites de palabra,
    no por subcadena: un token "kit" no tiene por que dispararse dentro de
    "kitchen". El mas largo va primero, para que gane el mas especifico.
    """
    tokens = config.excepciones_dinamicas()
    if not tokens:
        return ""
    bajo = texto.lower()
    for token in sorted(tokens, key=len, reverse=True):
        if re.search(r"(?<!\w)%s(?!\w)" % re.escape(token), bajo):
            return token
    return ""


def penalizaciones_patron(texto: str) -> tuple[int, list[str]]:
    """
    Penalizacion por coincidencia de patron sobre el texto del aviso.

    Devuelve (puntos, motivos). Siempre 0 si no hay nada.

    Una palabra que YA esta en TRABAJO_EN_SITIO no se penaliza dos veces: el
    mismo "repair" seria restar 20 aqui y hasta 8 alla, y un "REPAIR PARTS KIT"
    -que es justamente material que se vende- se hundiria por doble.

    Fase 4: los dos pesos salen de config.peso(), que devuelve el valor
    aprendido por la autocalibracion si hay y el estatico si no, y al final
    un token aprendido puede relajar el castigo completo. La firma no se
    mueve y sin calibracion el comportamiento es identico al de siempre.
    """
    texto = _texto(texto)
    if not texto:
        return 0, []
    puntos, motivos = 0, []
    w_mantenimiento = config.peso("PENALIZACION_MANTENIMIENTO")
    w_armamento = config.peso("PENALIZACION_ARMAMENTO")

    hallados = {m.group(1).lower() for m in _RE_MANTENIMIENTO.finditer(texto)}
    nuevos = sorted(hallados - config.PALABRAS_YA_PENALIZADAS)
    if nuevos:
        puntos += w_mantenimiento
        motivos.append("mantenimiento/taller (%s) %+d"
                       % (", ".join(nuevos[:3]), w_mantenimiento))

    armas = sorted({m.group(0).lower() for m in _RE_ARMAMENTO.finditer(texto)})
    if armas:
        puntos += w_armamento
        motivos.append("armamento/aeroespacial (%s) %+d"
                       % (", ".join(armas[:3]), w_armamento))

    # --- Bypass por calibracion (Fase 4) ---
    # Si el meta-analisis reconocio el aviso como articulo COTS legitimo
    # penalizado por una palabra ambigua, aqui se relaja el castigo y SOLO
    # aqui. Los vetos de puntuar() (-100) y el resto del motor quedan
    # intactos: la IA aprende a suavizar, no a dejar pasar defensa.
    if puntos:
        token = _bypass_aprendido(texto)
        if token:
            return 0, ["bypass COTS aprendido (%s): penalizacion por patron "
                       "relajada" % token]
    return puntos, motivos


def _psc(opp: dict) -> str:
    """Los dos primeros digitos del PSC, o "" si no lo hay."""
    v = opp.get("classificationCode")
    if v is None:
        v = opp.get("psc")
    s = _texto(v).strip()
    m = _re.match(r"(\d{2})", s)
    return m.group(1) if m else ""


def es_comercial_catalogo(opp: dict, texto: str = "") -> bool:
    """
    Commodity de catalogo: se compra en caja y se repone.

    El plazo corto NO le resta: un carton de toner con dos dias de margen se
    pide igual.
    """
    if _psc(opp) in config.PSC_COMERCIAL_CATALOGO:
        return True
    bajo = _texto(texto).lower()
    return any(p in bajo for p in config.COMERCIAL_CATALOGO_PALABRAS)


def penalizacion_urgencia(opp: dict, texto: str = "",
                          dias: int | None = None) -> tuple[int, list[str]]:
    """
    Puerta de viabilidad logistico-temporal.

    Un aviso de dos dias para unas estructuras metalicas es un no: el precio
    sale de un plano y del acero de la semana, no de un catalogo. Para un
    consumible de catalogo, dos dias son lo normal y no resta nada.
    """
    if dias is None:
        try:
            import sam_api
            dias = sam_api.dias_restantes(opp)
        except Exception:
            dias = None
    try:
        dias = int(dias)
    except (TypeError, ValueError):
        return 0, []
    if dias > config.DIAS_URGENCIA:
        return 0, []
    if es_comercial_catalogo(opp, texto):
        return 0, []
    bajo = _texto(texto).lower()
    if any(p in bajo for p in config.COTIZACION_INDUSTRIAL_PALABRAS):
        w_urgencia = config.peso("PENALIZACION_URGENCIA")
        return (w_urgencia,
                ["cotizacion a medida con %s dias de margen %+d"
                 % (dias, w_urgencia)])
    return 0, []


# ==========================================================================
#  Senales comerciales de viabilidad (Fase 14, requisito 1)
# ==========================================================================
#
# No sustituyen a lo que ya sumaba el filtro (tangible +1, COTS +2, NAICS
# de bienes +4, small business set-aside +2): cubren lo que NADIE miraba.
#
# Se detectan sobre el titulo y la descripcion CRUDA, que es lo que hay en
# la mano cuando puntuar corre. El analisis todavia no existe, y bajar esto
# al post-analisis habria costado una llamada a Gemini diaria para leer un
# dato que esta escrito a la vista en el aviso.

# NSN en formato completo 4-2-3-4, ej. 5340-00-236-1140. Es el codigo que
# el mayorista estadounidense reconoce sin tener que preguntar nada.
_RE_NS_N = re.compile(r"\b\d{4}-\d{2}-\d{3}-\d{4}\b")

# P/N por su ETIQUETA y no por el numero suelto: "12345" aparece en mil
# avisos y casi nunca es una parte, mientras que "P/N" casi nunca es otra
# cosa.
_RE_PN = re.compile(r"\b(?:p\s*/\s*n\.?|part\s*(?:number|no\.?)|"
                    r"p\.?\s*no\.?|model\s*(?:number|no\.?))\b", re.I)

# Mencion del NSN sin el formato completo ("NSN 5340"). Cuenta: quien lo
# escribe asi ya tiene el catalogo delante.
_RE_NS_N_MENCION = re.compile(r"\b(?:national\s+stock\s+number|nsn)\b", re.I)

# Especificacion comercial explicita. "commercial packaging" y "commercial
# grade" NO cuentan: lo pide tambien un pliego MIL, y ahi lo comercial es
# el embalaje, no el producto.
_RE_SPEC_COMERCIAL = re.compile(
    r"\b(?:commercial\s+(?:item|product|specification|off[- ]the[- ]shelf|"
    r"catalog\w*|available)|commercially\s+available|cots|"
    r"catalog\s+item)\b", re.I)

# "brand name or equal" y sus variantes. NO matchea "brand name only": eso
# esta en PALABRAS_CERTIFICACION_DUROS y tiene que seguir restando, porque
# dice exactamente lo contrario.
_RE_MARCA_O_EQUAL = re.compile(
    r"\b(?:brand[\s-]*name\s+or\s+equal|or\s+equal|or\s+an\s+equal)\b", re.I)

# --- Arquetipo de negocio (Fase 15, requisito 2) --------------------------
#
# Que tipo de NEGOCIO es el aviso, no si es comercial (eso ya lo dicen las
# senales de arriba). La pregunta es otra: ¿la obligacion principal es
# COMPRAR BIENES FISICOS nuevos al fabricante o distribuidor y entregarlos
# en EE.UU., o es prestar un servicio?
#
# Los que estan aqui son los arquetipos de alto valor + entrega simple que
# Kyomoto quiere encabezar: COTS / FAR Part 12, equipos industriales,
# maquinaria agraria y utilitaria, instrumentacion cientifica, equipos
# medicos, energia y generadores, vehiculos y remolques comerciales, y
# equipamiento especializado.
#
# Van como PARES (etiqueta, regex) para que el motivo diga CUAL arquetipo
# coincide, que es lo que hace util el log de /debug. Se busca con limite
# de palabra en los dos lados: sin el de la izquierda "COTS" casaria dentro
# de cualquier palabra que lo contenga.
#
# Es un BONO y no un veto, como todo lo que entra por bonos_comerciales:
# no puede revocar ninguno de los vetos de filters.puntuar, que devuelven
# antes de llegar aqui.
_ARQUETIPOS: tuple[tuple[str, re.Pattern], ...] = (
    ("FAR Part 12 / commercial item",
     re.compile(r"\bfar\s+part\s*12\b|\bcommercial\s+items?\b", re.I)),
    ("COTS",
     re.compile(r"\bcots\b|\bcommercial\s+off[-\s]the[-\s]shelf\b", re.I)),
    ("equipo industrial",
     re.compile(r"\b(?:industrial|heavy)\s+(?:equipment|machinery|supply|"
                r"supplies)\b|\bindustrial\s+plant\b", re.I)),
    ("maquinaria agraria o utilitaria",
     re.compile(r"\b(?:agricultural|farm)\s+(?:machinery|equipment|tractor)\b"
                r"|\btractor\b|\butility\s+vehicle\b|\butv\b|\batv\b", re.I)),
    ("instrumentacion cientifica",
     re.compile(r"\blaborator(?:y|ies)\s+(?:equipment|instrument|supply|"
                r"supplies)\b|\bscientific\s+(?:equipment|instrument)\b", re.I)),
    ("equipo medico",
     re.compile(r"\b(?:medical|hospital|surgical)\s+(?:equipment|device|"
                r"devices|supplies)\b", re.I)),
    ("energia o generadores",
     re.compile(r"\bgenerators?\b|\bpower\s+(?:generation|generation\s+set|"
                r"supply)\b|\bsolar\s+panels?\b|\btransfer\s+switch\b", re.I)),
    ("vehiculo o remolque comercial",
     re.compile(r"\btrailers?\b|\bsemi[-\s]?trucks?\b|\bcommercial\s+vehicles?\b"
                r"|\bflatbed\b", re.I)),
    ("equipamiento especializado",
     re.compile(r"\bspecialized\s+equipment\b|\bturnkey\s+(?:system|systems|"
                r"equipment)\b|\bpurpose[-\s]built\b", re.I)),
)


def arquetipo_comercial(texto: str) -> tuple[int, list[str]]:
    """
    (puntos, motivos) por ser el arquetipo de negocio que Kyomoto busca.

    Devuelve el PRIMER arquetipo que coincide, no todos: cuatro motivos
    distintos para el mismo aviso no explican nada mas que uno, y en el log
    de /debug lo que interesa es la categoria, no el listado.
    """
    if not texto or not texto.strip():
        return 0, []
    for etiqueta, patron in _ARQUETIPOS:
        if patron.search(texto):
            w = config.BONO_ARQUETIPO
            return w, [f"arquetipo de suministro: {etiqueta} (+{w})"]
    return 0, []


def bonos_comerciales(texto: str) -> tuple[int, list[str]]:
    """
    Bonos por senales de compra comercial. Devuelve (puntos, motivos).

    `texto` es el combo que puntuar ya arma (titulo + descripcion cruda de
    SAM, minusculas): el bloque mas completo que existe en ese momento.

    Suma, nunca resta, y jamas revoca un veto. Los que si deciden solos
    --set-aside ilegal, certificacion de origen de defensa, fecha vencida,
    aviso vacio-- devuelven ANTES de llegar aqui, y siguen mandando solos
    (esta comprobado en los tests).

    Sobre las penalizaciones BLANDAS si pueden pesar, y eso es a proposito:
    -7 de certificacion inaccesible y -5 de servicio no son vetos, estan
    declarados como "peso alto, no veto" en filters.puntuar, para que en
    caso de duda lo resuelva Gemini con la descripcion completa. Un aviso
    que cruza el piso de viabilidad sigue yendo ahi, que es el sitio donde
    se toma esa decision.
    """
    if not texto or not texto.strip():
        return 0, []

    puntos = 0
    motivos: list[str] = []

    if _RE_MARCA_O_EQUAL.search(texto):
        w = config.BONO_MARCA_O_EQUAL
        puntos += w
        motivos.append(f"marca o igual (+{w}): acepta producto comercial "
                       f"equivalente, no marca cerrada")

    if _RE_SPEC_COMERCIAL.search(texto):
        w = config.BONO_ESPEC_COMERCIAL
        puntos += w
        motivos.append(f"especificacion comercial explicita (+{w})")

    _m_ns_n = _RE_NS_N.search(texto)
    if _m_ns_n:
        codigo = f"NSN {_m_ns_n.group(0)}"
    elif _RE_NS_N_MENCION.search(texto):
        codigo = "NSN mencionado"
    elif _RE_PN.search(texto):
        codigo = "P/N"
    else:
        codigo = ""
    if codigo:
        w = config.BONO_CODIGO_IDENTIFICADO
        puntos += w
        motivos.append(f"{codigo} identificado (+{w}): cotizable sin preguntas")

    # --- Arquetipo de negocio (Fase 15, requisito 2) ---
    # Va al final, con las demas senales, y por lo mismo que ellas: suma y
    # jamas revoca un veto.
    w_arq, motivos_arq = arquetipo_comercial(texto)
    if w_arq:
        puntos += w_arq
        motivos.extend(motivos_arq)

    return puntos, motivos


# --- Perfil ideal "Alto Valor Bien Especificado ~$100k" (Fase 17) ---
#
# El tipo de compra limpia, en pares (etiqueta, regex) para que el motivo
# diga CUAL coincide, igual que _ARQUETIPOS. Se exigen DOS de las tres:
# FOB Destination a secas no distingue una compra comercial limpia de
# cualquier otro aviso, porque es una condicion de ENTREGA y no de
# ADQUISICION. Solo suma; jamas revoca un veto, que ya corrieron arriba.
_RE_ADQ: tuple[tuple[str, re.Pattern], ...] = (
    ("FAR Part 12 / commercial item",
     re.compile(r"\b(?:FAR\s*(?:PART\s*)?12(?:\(\d+\))?|commercial\s+items?)\b",
                re.I)),
    ("Firm-Fixed Price",
     re.compile(r"\b(?:firm\s*fixed\s*price|FFP)\b", re.I)),
    ("FOB Destination", re.compile(r"\bFOB\s+Destination\b", re.I)),
)


def _es_total_small_business(opp: dict) -> bool:
    """
    ¿Este aviso es un Total Small Business Set-Aside (FAR 19.502-2)?

    Solo el TOTAL. Un 8(a), un SDVOSB, un HUBZone o "SBA" a secas son
    programas de pequena empresa distintos, con reglas de competencia
    distintas, y el perfil ideal pide explicitamente el total: es el que
    deja al mercado entero de PYMEs compitiendo dentro del mismo
    set-aside, que es donde un distribuidor de catalogo cotiza sin
    pelear contra una unica firma designada.
    """
    valor = str(opp.get("typeOfSetAside") or "").strip().upper()
    return "TOTAL SMALL" in valor


def bono_perfil_ideal(opp: dict, texto: str) -> tuple[int, list[str]]:
    """
    El bonus del perfil ideal: ticket de USD 80.000 a USD 250.000 con
    prioridad a partir de USD 100.000, Total Small Business Set-Aside
    (FAR 19.5) y especificacion tecnica cerrada (marca/modelo, P/N, NSN o
    una especificacion comercial/arquetipo concreta).

    `texto` tiene que venir CRUDO (tal cual lo trae el aviso), no el
    `combo` de puntuar. Esa distincion no es cosmética: `_texto()` pasa a
    minusculas y borra toda la puntuacion, y `valor_declarado()` busca
    "$142,000" CON el signo y la coma. Leido desde `combo` no encontraba
    ningun importe, el rango nunca se cumplia y el perfil entero quedaba
    en silencio. La deteccion de claridad, en cambio, si se hace sobre el
    texto normalizado, que es el mismo que ya recorren los demas bonos.

    Tres condiciones, y las tres con datos que ya estan a mano:

      1. VALOR en rango. Se lee con valor_declarado(), la misma funcion
         que aplica el tope de TOPE_USD antes de gastar una llamada a
         Gemini, para que no haya dos lecturas distintas del mismo numero.
      2. COMPRA LIMPIA: Total Small Business Set-Aside.
      3. ESPECIFICACION CERRADA: se reutiliza bonos_comerciales() en vez
         de repetir los regex. Es la MISMA senal que ya sumo el bloque de
         arriba; aqui solo se pregunta si hubo alguna, no se vuelve a
         sumar.

    Por que un bono y no un veto: este modulo solo sabe subir el puntaje
    de un aviso que ya aguanto todos los vetos (servicio, ITAR, defensa,
    destino extranjero, fecha vencida, NAICS). Sacar un aviso valido
    exigiria mirar lo que el veto ya miro, y ahi es donde se rompen las
    oportunidades validas. Solo suma, y con maximo 10 puntos:
    PUNTAJE_MINIMO sigue mandando.

    El modulo es puro (re + config): no lee la red, no toca la base.
    """
    puntos = 0
    motivos: list[str] = []

    valor, _ = valor_declarado(str(texto or ""))
    if valor is None or not (config.PERFIL_VALOR_MIN <= valor <= config.TOPE_USD):
        return 0, []

    if not _es_total_small_business(opp):
        return 0, []

    # Normalizado AQUI y no en el caller: los regex de bonos_comerciales
    # y los arquetipos estan escritos para el texto ya pasado por _texto().
    senales, _ = bonos_comerciales(_texto(texto))
    if not senales:
        return 0, []

    puntos += config.BONO_PERFIL_IDEAL
    motivos.append(
        "perfil ideal: ticket $%s en el rango $%s-%s, Total Small Business "
        "y especificacion cerrada (+%d)"
        % (f"{valor:,.0f}", f"{config.PERFIL_VALOR_MIN:,.0f}",
           f"{config.TOPE_USD:,.0f}", config.BONO_PERFIL_IDEAL)
    )

    if valor >= config.PERFIL_VALOR_OBJETIVO:
        puntos += config.BONO_PERFIL_100K
        motivos.append(
            "ticket de $100k o mas ($%s): RFQ directo a fabricante "
            "(+%d)" % (f"{valor:,.0f}", config.BONO_PERFIL_100K)
        )

    coincidencias = [etiqueta for etiqueta, patron in _RE_ADQ
                     if patron.search(texto)]
    if len(coincidencias) >= 2:
        puntos += config.BONO_PERFIL_ADQ_COMERCIAL
        motivos.append(
            "adquisicion limpia: %s (+%d)"
            % (", ".join(coincidencias), config.BONO_PERFIL_ADQ_COMERCIAL)
        )

    return puntos, motivos


def puntuar(opp: dict, descripcion: str = "") -> tuple[int, list[str]]:
    """
    Devuelve (puntaje, motivos). Los motivos se muestran en /debug para que
    puedas ver por que Kyomoto si o no una oportunidad.
    """
    titulo = _texto(opp.get("title"))
    cuerpo = _texto(descripcion)
    # El crudo de SAM.gov tiene prioridad: es el texto oficial, y el titulo y la
    # descripcion del analysis pueden venir traducidos por Gemini.
    crudo = _texto(opp.get("description_original")) or cuerpo
    combo = " ".join(x for x in (titulo, crudo) if x)
    motivos: list[str] = []
    puntos = 0

    # --- CAPA LEGAL: set-aside. Early exit. ---
    #
    # Va PRIMERO y con salida inmediata a proposito: si la empresa no puede
    # presentarse, el resto del computo no sirve de nada y se ahorra la llamada
    # a Gemini, que es lo que esta capa persigue.
    ok_sa, valor_sa = set_aside_permitido(opp)
    if not ok_sa:
        return 0, ["Set-aside '%s' fuera de los permitidos: L.A.M.B. no puede "
                   "presentarse" % (valor_sa or "(sin dato)")]

    # --- CAPA TACTICA: penalizacion por patron ---
    p_patron, m_patron = penalizaciones_patron(combo)
    # El `or m_patron` es de la Fase 4: cuando un token aprendido relaja el
    # castigo, los puntos bajan a 0 pero el MOTIVO sigue siendo informativo
    # -/debug tiene que poder ver por que desaparecio-, y con los valores
    # estaticos penalizaciones_patron devuelve (0, []) igual que siempre,
    # asi que esta condicion no cambia nada de lo actual.
    if p_patron or m_patron:
        puntos += p_patron
        motivos.extend(m_patron)

    # --- CAPA LOGISTICA: urgencia ---
    p_urg, m_urg = penalizacion_urgencia(opp, combo)
    if p_urg:
        puntos += p_urg
        motivos.extend(m_urg)

    # --- Veto por NAICS (gana sobre todo) ---
    veredicto = es_bien_por_naics(opp)
    if veredicto is False:
        return -100, [f"NAICS {naics_de(opp)} = sector servicios, veto automatico"]
    if veredicto is True:
        puntos += 4
        motivos.append(f"NAICS {naics_de(opp)} = manufactura/comercio de bienes")
    else:
        motivos.append(f"NAICS {naics_de(opp)} = sin clasificar")

    # --- PSC ---
    # Cualquier PSC bien formado (4 digitos, 1000-9999) es senal de que hay
    # producto tangible de por medio. Antes solo sumaban los ~25 codigos de la
    # lista blanca, y se perdian los que nadie escribio ahi: 2915 (partes
    # navales), 4520 (materiales de construccion), 6010 (cableado), 8125
    # (aislamiento)... que son justo los que se compran y revenden.
    #
    # Sigue siendo un +1 y nunca un veto. El veto de servicio lo ponen las
    # palabras del titulo y Gemini, que lee la especificacion completa.
    psc = str(opp.get("classificationCode") or "").strip()
    if _es_psc_producto(psc):
        puntos += 1
        motivos.append(
            f"PSC {psc} = tangible"
            + ("" if psc in config.PSC_BIENES else " (fuera de la lista, "
               "pero todo PSC de 4 digitos cuenta)")
        )

    # --- Palabras clave ---
    hits_prod = _coincide(titulo, config.PALABRAS_PRODUCTO)
    hits_serv = _coincide(combo, config.PALABRAS_SERVICIO)

    # El titulo pesa el doble que la descripcion.
    p_titulo = _coincide(titulo, config.PALABRAS_PRODUCTO)
    if p_titulo:
        puntos += min(p_titulo * 2, 6)
        motivos.append(f"{p_titulo} termino(s) de producto en el titulo")
    elif hits_prod:
        puntos += min(hits_prod, 3)
        motivos.append(f"{hits_prod} termino(s) de producto en la descripcion")

    if hits_serv:
        # 3+ servicios distintos en el titulo = casi seguro servicio puro.
        s_titulo = _coincide(titulo, config.PALABRAS_SERVICIO)
        if s_titulo >= 3:
            return -100, [f"{s_titulo} terminos de servicio en el titulo, veto automatico"]
        puntos -= min(hits_serv * 2, 8)
        motivos.append(f"-{min(hits_serv * 2, 8)} por {hits_serv} termino(s) de servicio")

    # --- Exclusiones COTS Easy-Supply ---
    #
    # Plataformas de defensa, armamento, municion y combustible: SOLO en el
    # titulo. Son el encabezado de la licitacion; en la descripcion salen de
    # pasada, y ahi un sello EPDM para una bomba naval acabaria descartado por
    # mencionar la marina.
    #
    # Medido antes de aplicar: 0 de los 11 titulos reales del barrido del
    # 29-sep (los kits de repuestos navales, que son el nucleo del negocio) se
    # tocan, y los 12 titulos de ejemplo que si hay que excluir caen todos.
    # v5.2.0: bypass COTS para las familias de suministros industriales y
    # ferreteria comercial. Se mira el PSC antes del patron: si la familia es
    # COTS (rodamientos, valvulas, empaqueturas, mangueras, cables, repuestos),
    # la exclusion de alta complejidad se salta y el aviso pasa con su puntaje
    # completo (+2 COTS si aplica, mas abajo).
    _bypass_cots = _es_familia_cots_industrial(
        str(opp.get("classificationCode") or ""))
    _m = None if _bypass_cots else _RE_DEFENSA.search(titulo)
    if _m:
        return -100, [f"{TAG_ALTA_COMPLEJIDAD}: {titulo.strip()[:50]} "
                      f"({_m.group(0).strip()})"]
    _m = _RE_COMBUSTIBLE.search(titulo)
    if _m:
        return -100, [f"{TAG_ALTA_COMPLEJIDAD}: {titulo.strip()[:50]} "
                      f"({_m.group(0).strip()})"]

    # Certificaciones de ORIGEN de defensa: SOLO en la descripcion, que es donde
    # se exigen; en el titulo casi nunca salen. Con limite de palabra, porque
    # "itar" esta dentro de "military".
    if descripcion:
        _m = _RE_ORIGEN.search(descripcion.lower())
        if _m:
            return -100, [f"{TAG_ALTA_COMPLEJIDAD}: certificacion de origen "
                          f"exclusiva de defensa ({_m.group(0).strip()})"]

    # --- Prioridad Easy-Supply ---
    # Familias PSC donde hay distribuidor comercial abierto en EE.UU. Suma, NO
    # veta: el PSC nunca ha vetado en Kyomoto (decision del 30-sep que
    # test_ajustes.py fija) y esto no la revierte.
    _psc = str(opp.get("classificationCode") or "").strip()
    if _psc in config.PSC_COTS:
        w_cots = config.peso("COTS_PUNTOS")
        puntos += w_cots
        motivos.append(f"PSC {_psc} = producto COTS con distribuidor "
                       f"comercial en USA (+{w_cots})")

    # --- Base de trabajo ---
    if "supplies" in titulo or "materials" in titulo or "equipment" in titulo:
        puntos += 1

    # --- Descalificadores que se repiten en cada analisis real -------------
    # Se detectan aqui para no gastar una de las 10 llamadas diarias en
    # descubrir lo que ya sabemos. Peso alto, no veto: si queda duda, que lo
    # decida Gemini con la descripcion completa.

    # "or equal" queda FUERA de aqui en Fase 14: ver bonos_comerciales.
    # Es la senal de que el aviso acepta producto comercial, no una barrera.
    # "authorized distributor" sigue siendo condicionante suave.
    certs = [c for c in config.PALABRAS_CERTIFICACION if c in combo
             and c not in config.CERTS_BONIFICADOS]
    if certs:
        # "authorized distributor" es condicionante suave; las certificaciones
        # de seguridad si son un veto practico.
        duros = [c for c in certs if c in config.PALABRAS_CERTIFICACION_DUROS]
        if duros:
            puntos -= 7
            motivos.append(f"certificacion inaccesible: {duros[0][:40]}")
        else:
            puntos -= 3
            motivos.append(f"condicionante: {certs[0][:40]}")

    servicios = [s for s in config.PALABRAS_SERVICIO_OCULTO if s in combo]
    if servicios:
        puntos -= 5
        motivos.append(f"es servicio, no venta: {servicios[0][:36]}")

    pais, fiable = _pais_extranjero(opp)
    if pais and fiable:
        # El countryCode de la API lo dice: veto practico. Kyomoto despacha
        # desde Chile, no puede servir una base en Dubai.
        puntos -= 9
        motivos.append(f"DESTINO EN EL EXTRANJERO ({pais}): no despachable")
    elif pais:
        # Solo aparece en el texto; puede ser incidental ("fabricado en
        # Alemania" de algo que se entrega en Ohio). Penaliza, no veta.
        puntos -= 5
        motivos.append(f"menciona destino extranjero ({pais}): revisar")

    # --- Set-aside de small business (+2) ---
    # L.A.M.B. Logistics LLC es una small business de EE.UU. (empresa
    # unipersonal en Albuquerque, NM), asi que un set-aside para petites
    # empresas no es solo una pista: es la confirmacion de que PUEDE
    # presentarse, y de contra quien compite.
    #
    # Se busca por palabra y no por igualdad exacta porque SAM.gov manda el
    # valor completo ("Total Small Business Set-Aside"), y eso no es igual a
    # "TOTAL": con igualdad se escapaba justo el que mas le conviene.
    set_aside = str(opp.get("typeOfSetAside") or "").upper().strip()
    if set_aside and set_aside != "NA":
        _sa_tokens = set(re.split(r"[^A-Z0-9]+", set_aside)) - {""}
        _sa_texto = " " + re.sub(r"[^A-Z0-9]+", " ", set_aside) + " "
        if any(t in config.SET_ASIDE_PYME for t in _sa_tokens) or \
                any(p in _sa_texto for p in ("TOTAL SMALL", "SMALL BUSINESS", "SBA")):
            w_pyme = config.peso("SET_ASIDE_PYME_PUNTOS")
            puntos += w_pyme
            _cert = [t for t in _sa_tokens
                     if t in config.SET_ASIDE_CON_CERTIFICACION]
            if _cert:
                motivos.append(
                    f"Set-aside {set_aside} (+{w_pyme}, "
                    f"exige certificacion de propiedad)"
                )
            else:
                motivos.append(
                    f"Set-aside {set_aside} (+{w_pyme}, "
                    f"total small business: puede presentarse)"
                )

    # --- Penalizacion de mano de obra en sitio (-3) ---
    # Se pide cuando el titulo trae trabajo en sitio JUNTO a equipo pesado.
    # "Replacement" queda fuera a proposito: medirlo sobre los titulos reales
    # del barrido del 29-sep mostro que "replacement parts" y "parts kit,
    # replacement" son el nucleo del negocio (piezas navales que se compran en
    # USA), no contratos de obra. Con "replacement" dentro, la regla
    # penalizaba 5 ventas de piezas de cada 10 y dejaba pasar solo 4 de 5
    # obras reales: al reves de lo que se buscaba.
    _titulo_low = titulo.lower()
    _pesado = any(e in _titulo_low for e in config.EQUIPO_PESADO)
    _obra = any(w in _titulo_low for w in config.TRABAJO_EN_SITIO)
    _piezas = any(p in _titulo_low for p in config.VENTA_DE_PIEZAS)
    if _pesado and _obra and not _piezas:
        w_obra = config.peso("PENALIZACION_OBRA_PUNTOS")
        puntos -= w_obra
        motivos.append(
            f"-{w_obra} parece obra en sitio "
            f"(equipo pesado + trabajo en sitio)"
        )

    if False and set_aside in ("BPA", "SBA", "TOTAL", "EDWOSB", "WOSB", "HBC", "SDVOSBC", "VOSBC"):
        puntos += 1
        motivos.append(f"Set-aside {set_aside} (small business)")

    # --- Ventana para postular ---
    # 999 significa "la API no informo fecha limite" (muchos Pre-solicitation
    # y los IDV de DANFE no la traen). Eso NO es tiempo de sobra: es dato
    # ausente, asi que no se da puntos ni se penaliza.
    dias = sam_api.dias_restantes(opp)
    if dias < 0:
        return -100, ["Fecha limite ya vencida"]
    if dias >= 999:
        motivos.append("Sin fecha limite informada (verificar en SAM.gov)")
    elif dias < config.DIAS_MINIMO_PARA_POSTULAR:
        puntos -= 2
        motivos.append(f"Solo {dias} dia(s) para postular")
    elif dias > 30:
        puntos += 1
        motivos.append(f"{dias} dias para postular (holgado)")

    # --- Avisos sin descripcion: no sirve analizarlos ---
    if not descripcion.strip() and not titulo.strip():
        return -100, ["Aviso sin titulo ni descripcion"]

    # --- Senales comerciales de viabilidad (Fase 14, +) ---
    # Van al ULTIMO lugar a proposito. Es una lista de sumas: este bloque
    # no puede pisar ninguno de los vetos de arriba, que devuelven antes de
    # llegar aqui (set-aside ilegal, ITAR, servicio, destino extranjero,
    # fecha vencida, aviso vacio). Se aplica solo a quien ya aguanto todo
    # lo demas, que es exactamente el alcance que tiene.
    w_senales, motivos_senales = bonos_comerciales(combo)
    if w_senales:
        puntos += w_senales
        motivos.extend(motivos_senales)

    # --- Perfil ideal "Alto Valor Bien Especificado ~$100k" (Fase 17) ---
    # Ultimo bloque, por la misma razon que el de arriba: suma y jamas
    # revoca un veto, porque todos los vetos devuelven antes de llegar
    # aqui. Las tres condiciones (ticket en rango, Total Small Business,
    # especificacion cerrada) las evalua bono_perfil_ideal; si no se
    # cumplen las tres, devuelve (0, []) y este bloque ni se nota.
    #
    # OJO: va el texto CRUDO y NO `combo`. combo es el de siempre,
    # pasado por _texto() (minusculas, sin puntuacion), y
    # valor_declarado() necesita ver "$142,000" con su signo y su coma
    # para reconocer un importe. Con combo no encontraba ninguno, el
    # rango nunca se cumplia y el perfil entero se quedaba en silencio.
    crudo_txt = " ".join(
        str(x) for x in (opp.get("title"),
                         opp.get("description_original") or descripcion)
        if str(x or "").strip()
    )
    w_perfil, motivos_perfil = bono_perfil_ideal(opp, crudo_txt)
    if w_perfil:
        puntos += w_perfil
        motivos.extend(motivos_perfil)

    return puntos, motivos


def es_viable(opp: dict, descripcion: str = "", minimo: int | None = None) -> bool:
    minimo = config.PUNTAJE_MINIMO if minimo is None else minimo
    puntos, _ = puntuar(opp, descripcion)
    return puntos >= minimo


# Contratos grandes citada explicitamente en la descripcion. Se usan para
# descartar el tope de USD antes de gastar una llamada de Gemini.
_MONEDA = re.compile(
    r"(?:NTE|not[\s\-]?to[\s\-]?exceed(?:ed)?|estimated(?:[\s\-]?value)?|"
    r"max(?:imum)?|up[\s\-]?to|ceiling|total|contract[\s\-]?value|budget|"
    r"award|estimated[\s\-]?at|value[\s\-]?of)"
    r"[^0-9$]{0,40}\$?\s*([0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]{1,2})?|[0-9]{4,}(?:\.[0-9]{1,2})?)",
    re.IGNORECASE,
)
_MONEDA_SUELTA = re.compile(r"\$\s*([0-9][0-9,\.]{4,})")


# Palabras que anteceden a una CANTIDAD de piezas, no a un valor de contrato.
_CANTIDAD = re.compile(
    r"(quantity|qty|\bea\b|\beach\b|per\s|units?|items?|pieces?|lots?|"
    r"months?|years?|days?|weeks?|hours?|pages?|copies|boxes|pallets|"
    r"shipments?|making\s|total\s+(?:items|pieces|units|lots))",
    re.IGNORECASE,
)


def _a_numero(bruto: str) -> float | None:
    """
    Convierte el texto de un monto en float, sin inventarse un factor.

    SAM.gov escribe "85,000.00" (coma de miles, punto decimal) y casi siempre
    seguido de un punto que cierra la frase. Una regex demasiado codiciosa se
    traga ese punto final y termina intentando leer "85,000.00.": al partirlo
    por puntos salen tres trozos, no cae en la rama de los centavos y el
    numero se va a "8500000", cien veces el monto real.

    Reglas, en orden:
      - se ignoran todo menos digitos, comas y puntos
      - los separadores del final no son decimales: "85,000.00." es 85,000
      - un punto solo es decimal si lo siguen uno o dos digitos
      - las comas son siempre separadores de miles (SAM.gov es de EE.UU.)
    Devuelve None si no queda un numero usable.
    """
    s = re.sub(r"[^0-9.,]", "", bruto or "")
    # "85,000.00." -> "85,000.00"  (el punto final cierra la frase, no es decimal)
    s = s.rstrip(".,")
    if not s or not any(ch.isdigit() for ch in s):
        return None

    if "." in s:
        entero, _, decimal = s.rpartition(".")
        # Un punto con 3+ digitos detras es de miles ("1.000.000"), no decimal.
        if len(decimal) in (1, 2) and entero:
            # float() no acepta comas: hay que quitarlas SIEMPRE, tanto en la
            # parte entera como en la decimal. Sin esto "85,000.00" levanta
            # ValueError y el monto se pierde entero.
            s = f"{entero.replace(',', '')}.{decimal}"
        else:
            s = re.sub(r"[^0-9]", "", s)
    else:
        s = re.sub(r"[^0-9]", "", s)

    try:
        valor = float(s)
    except ValueError:
        return None
    return valor or None


def valor_declarado(descripcion: str) -> tuple[float | None, str]:
    """
    Extrae el valor del contrato del texto de la oportunidad.
    Devuelve (monto, fragmento). monto es None si no se encuentra nada.

    Sirve para aplicar el tope de TOPE_USD ANTES de llamar a Gemini: si el
    aviso dice "Not to Exceed USD 350,000", no tiene caso gastar una de las
    10 llamadas diarias en confirmarlo.
    """
    if not descripcion:
        return None, ""

    candidatos: list[tuple[float, str]] = []
    for patron in (_MONEDA, _MONEDA_SUELTA):
        for m in patron.finditer(descripcion):
            previo = descripcion[max(0, m.start() - 20):m.start()]
            valor = _a_numero(m.group(1))
            if valor is None:
                continue

            if valor < 1_000 or valor > 50_000_000:
                continue

            # "Estimated quantity 2,000 ; Not to Exceed 350,000.00": el 2,000 es
            # un conteo de piezas, no el contrato.
            #
            # La palabra de cantidad se busca en el texto ANTES y DENTRO del
            # match, no solo antes. Antes solo se miraba `previo`, o sea los 20
            # caracteres previos al INICIO del match, pero el match arranca en
            # la palabra clave ("Estimated quantity 2,000"), asi que "quantity"
            # quedaba dentro del match y no se veia. Resultado: "Estimated
            # quantity 2,000 units" se tomaba por un contrato de USD 2,000 y,
            # como queda bajo MIN_USD, la licitacion buena se descartaba sola.
            #
            # Solo descalifica cuando el numero es CHICO: si es grande, es
            # dinero, aunque la palabra "quantity" este cerca.
            contexto = previo + " " + m.group(0)
            if valor < 10_000 and _CANTIDAD.search(contexto):
                continue

            inicio = max(0, m.start() - 35)
            candidatos.append((valor, descripcion[inicio:m.end() + 10].strip()))

    if not candidatos:
        return None, ""
    # Con varios montos gana el mayor: "NTE 350,000" es el techo del contrato,
    # y es el numero que decide si excede tu tope.
    return max(candidatos, key=lambda x: x[0])


def clave_titulo(titulo: str) -> str:
    """
    SAM.gov duplica el mismo aviso bajo varios noticeId (los 'parts kit' de
    distintas agencias, los Pre-solicitation duplicados). Sin esta clave, los 15
    espacios de Gemini se llenan con 15 copias del mismo producto.
    """
    return _texto(titulo)[:70]


def lugar_de_entrega(opp: dict) -> str:
    pop = opp.get("placeOfPerformance") or {}
    partes = []
    ciudad = pop.get("city")
    if isinstance(ciudad, dict):
        ciudad = ciudad.get("name")
    if ciudad:
        partes.append(ciudad)
    estado = pop.get("state")
    if isinstance(estado, dict):
        estado = estado.get("name") or estado.get("code")
    if estado:
        partes.append(estado)
    pais = pop.get("country")
    if isinstance(pais, dict):
        pais = pais.get("code") or pais.get("name")
    if pais:
        partes.append(str(pais))
    if not partes:
        ofi = opp.get("officeAddress") or {}
        for clave in ("city", "state", "countryCode"):
            if ofi.get(clave):
                partes.append(str(ofi[clave]))
    return " / ".join(partes) if partes else "No especificado"
