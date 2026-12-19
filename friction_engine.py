# -*- coding: utf-8 -*-
"""
friction_engine.py - Lo que un pliego cuesta de atravesarlo.

Kyomoto ya filtra por puntuacion y por titulo, y aun asi se cuela el aviso
que en el encabezado parece una compra de catalogo y en el pliego pide
SUBSAFE, inspeccion de Nivel I o radiografia de soldadura. Esas son las
licitaciones TRAMPA: requisitos de calificacion e inspeccion que un
intermediario sin planta propia no puede satisfacer por mas dinero que
ponga, y que solo se ven leyendo el texto entero.

Tres reglas de casa, y las tres son el motivo de que este modulo exista
separado:

  1. AQUI NO CLASIFICA NINGUN MODELO. Gemini sigue detectando LOS HECHOS
     (eso ya hace); aqui se aplican IF-ELSE literales sobre el texto. Lo
     que sale de un modelo no se puede reproducir: una noche la misma
     licitacion saldria candidata y a la siguiente rechazada, y no
     habria ni forma de pincharlo con un assert.
  2. NADA DE RED. El modulo no importa sam_api, usaspending_client ni
     telegram_notify: recibe el texto y un Contexto ya preparado y
     devuelve un Diagnostico. Descarga y cache viven en pliego.py y
     sam_api.py; la ficha de Telegram unicamente pinta lo que aqui sale.
  3. TODO lo configurable son estructuras de datos: REGLAS_*, pesos,
     umbrales y etiquetas. Anadir un patron no toca logica de negocio.

DOS ESCALONES, y el motivo de no meterlo todo en el mismo cajon:

    CRITICA  -> AUTO_REJECT. Requisitos que un reseller NO puede
        satisfacer nunca: calificacion de material nuclear (SUBSAFE),
        nivel de inspeccion I / LI-SS, QMS de contrato de nivel superior,
        pruebas no destructivas de soldadura (radiografia, RT, RSS), los
        datos DI obligatorios (DI-MISC-80678 / 81020, DI-QCIC-81110),
        la prohibicion de reparar por soldadura, QALI, o disolver el
        small business set aside del que depende la oferta. Ademas la
        familia nuclear naval (DSS-SOC, TRIPER, Naval Nuclear Propulsion)
        y la de clasificacion (NOFORN, CONFIDENTIAL/SECRET con contexto,
        DD Form 254, Facility Clearance / FAR 52.204-2). No hay
        negociacion posible: el expediente no es para un intermediario.

    ALTA -> HIGH_FRICTION_REVIEW y BLOQUEA el RFQ. Friccion seria pero
        superable con canal, documentacion y tiempo: empaque militar
        (MIL-STD-2073 / 129), inspeccion de origen (incluida la de DCMA
        y QAR), distribuidor
        autorizado, CAC/PKI, GFE/GFM, DPAS/DO, DD250, CMMC, ITAR, FAT.
        Se puede tramitar, pero un borrador de RFQ "listo para enviar"
        seria mentir sobre lo rapido que es. Por eso no sale el bloque:
        sale el aviso de revision manual.

    MEDIA -> solo penaliza el score. Es el mismo 🟡 MEDIA que ya sabe
        complejidad.py (Buy American, Berry, TDP, plan de
        subcontratacion, ISO 9001): estorba, no descalifica.

Una licitacion sin texto tampoco es candidata: sin texto no hay filtros
que pasar, y habilitar el RFQ a ciegas seria exactamente el fallo que
este modulo existe para evitar.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timezone

import config

# ---------------------------------------------------------------------------
# Vocabulario: severidad de una regla y veredicto de un diagnostico.
# ---------------------------------------------------------------------------
CRITICA = "critica"
ALTA = "alta"
MEDIA = "media"
POSITIVA = "positiva"

AUTO_REJECT = "AUTO_REJECT"
HIGH_FRICTION_REVIEW = "HIGH_FRICTION_REVIEW"
CANDIDATE_RFQ = "CANDIDATE_RFQ"

VEREDICTOS = (AUTO_REJECT, HIGH_FRICTION_REVIEW, CANDIDATE_RFQ)

# El vocabulario CORTO del broker (Fase 22): REJECT | MANUAL_REVIEW |
# RFQ_READY. Es un MAPEO de los tres de arriba y no un sustituto, y la
# razon es practica: `verdict` es el contrato del dato, se guarda asi en
# SQLite y lo leen store, Telegram, hard_reject y media docena de tests.
# Cambiar los literales aqui romperia todas esas cosas a la vez; exponer
# ademas los tres nombres cortos no rompe nada y es lo que piden los
# consumidores externos.
VEREDICTOS_BROKER = {
    CANDIDATE_RFQ: "RFQ_READY",
    HIGH_FRICTION_REVIEW: "MANUAL_REVIEW",
    AUTO_REJECT: "REJECT",
}

# Lo que se pinta en la ficha. El veredicto DEL DIAGNOSTICO es el literal
# ingles (es el contrato del dato, y se guarda asi en la base); la frase
# que lee el usuario es esta, en castellano, igual que hace
# complejidad.ETIQUETAS con la bandera de complejidad.
ETIQUETAS = {
    AUTO_REJECT: "🚫 Rechazo automático",
    HIGH_FRICTION_REVIEW: "⚠️ Fricción alta - revisión manual",
    CANDIDATE_RFQ: "✅ Candidato a RFQ",
}

# Pesos. Se leen como constants y no se reparten por el codigo a proposito:
# si un dia hay que subir la penalizacion de "alta", se sube en un sitio.
PESO_CRITICA = -100   # hunde el score a cero
PESO_ALTA = -25
PESO_MEDIA = -10
PESO_POSITIVA = 8
# Tope del bonus acumulado. Con el score partiendo de 100, sin tope una
# sola licitacion con tres señales buenas borraria cualquier penalizacion
# de las medias, y el numero dejaria de significar nada.
TOPE_BONUS = 24
BONUS_AGENCIA_CIVIL = 8
BONUS_SET_ASIDE = 8
BONUS_UNIDAD_SIMPLE = 8
BONUS_MARGEN_SANO = 8
BONUS_HISTORIAL = 6
PENALIZACION_CIERRA_PRONTO = -15
PENALIZACION_FUERA_DEL_FOCO = -10

# --- Fase 21: la capa COTS (cotizar rapido) ---
#
# Tope del bonus COTS, y va APARTE de TOPE_BONUS por la misma razon que
# existe TOPE_BONUS: sin techo un aviso con cinco senales buenas borraria
# cualquier penalizacion. Pero si comparte el techo con el bonus clasico
# no hace nada, porque agencia civil (8) + set-aside (8) + unidad simple
# (8) ya llegan a 24 en el aviso bueno de siempre.
TOPE_BONUS_COTS = 40

# CLIN / line item. "CLIN 0001", "CLIN: 0002", "Line Item #3".
_RE_CLIN = re.compile(r"\bCLIN\s*[:\-]?\s*(\d{3,4})\b", re.I)
_RE_LINE_ITEM = re.compile(r"\bline\s+item\s*#?\s*(\d{1,4})\b", re.I)

# Cantidad unitaria: "50 EA", "4 BX", "10 PCS".
_RE_QTY = re.compile(
    r"\b(\d{1,5})\s*(?:EA|BX|BOX|PKG|PKGS|LOT|SET|PCS|PIECES?|UNITS?)\b",
    re.I)

# Kit heterogeneo: "kit of 11 pieces" o "11-piece kit". Dos alternativas
# con el numero en distinto grupo, de ahi el `group(1) or group(2)`.
_RE_KIT_PIEZAS = re.compile(
    r"\bkit\b[^.;\n]{0,60}?\b(\d{1,3})\s*(?:pcs|pieces|piezas|components?)\b"
    r"|\b(\d{1,3})\s*[- ](?:piece|item|part)\s+(?:kit|assembly)\b", re.I)

# Plazo de entrega exigido: "delivery within 30 days" o "30 days ARO".
# No confundir con "Net 30" (no lleva days) ni con "warranty of 365 days"
# (no lleva verbo de entrega): por eso el verbo va delante en una
# alternativa y el ARO detras en la otra.
_RE_PLAZO_ENTREGA = re.compile(
    r"(?:delivery|deliver|shipment|ship(?:ping)?|complete|performance)"
    r"\s+(?:within|in|after|of)?\s*(\d{1,3})\s*"
    r"(?:calendar\s+|working\s+)?days?\b"
    r"|\b(\d{1,3})\s*days?\s*(?:ARO|after\s+receipt(?:\s+of\s+order)?)",
    re.I)

# Los codigos que un distribuidor busca tal cual en Grainger, MSC o
# McMaster-Carr. Sin ninguno de estos, cotizar es preguntar.
_RE_IDENTIFICADORES: tuple[tuple[str, re.Pattern], ...] = (
    ("P/N", re.compile(r"\bp\s*/\s*n\b|\bpart\s*(?:number|no\.?)\b", re.I)),
    ("MFR", re.compile(r"\bmfr\b|\bmanufacturer(?:'s)?\b", re.I)),
    ("NSN", re.compile(r"\bnsn\b|\bnational\s+stock\s+number\b"
                       r"|\b\d{4}-\d{2}-\d{3}-\d{4}\b", re.I)),
    ("Modelo", re.compile(r"\bmodel\s*(?:number|no\.?)?\b", re.I)),
    ("Brand Name or Equal",
     re.compile(r"brand[\s-]*name\s+or\s+equal", re.I)),
)

# Friccion contractual: muestras antes de saber si compran, o fabricacion
# a plano/dibujo. Los dos casos en que un reseller no puede decir que si.
_RE_FRICCION_CONTRACTUAL = re.compile(
    r"\bsamples?\s+(?:must|shall|will|are|is)?\s*(?:be\s+)?"
    r"(?:submitted|required|provided|furnished)\b"
    r"|\bsubmit(?:ted)?\s+samples?\b"
    r"|pre[- ]award\s+sample"
    r"|\b(?:build|built|made|fabricat(?:e|ed))\s+(?:to|under)\s+"
    r"(?:print|drawing|prints?|spec(?:ification)?s?)\b"
    r"|\bper\s+(?:the\s+)?drawings?\s+and\s+spec(?:ification)?s?\b",
    re.I)

# --- Fase 22: senales para las compuertas del broker ---
#
# CLIN "NSP" (Not Separately Priced): una linea que no trae precio propio
# se cotiza a ojo y arrastra al resto de la tabla.
_RE_NSP = re.compile(r"\bNSP\b|\bnot\s+separately\s+priced\b", re.I)

# Mezcla suministro + servicio. Son FORMULAS de contrato de servicio, no
# "installation" a secas: esa palabra aparece dentro de la descripcion de
# un repuesto perfectamente comprable y un veto sobre ella se comeria el
# catalogo. Solo cuenta junto a CLIN numerados, que es donde la mezcla
# duele de verdad (una mitad de la tabla se cotiza y la otra no).
_RE_MEZCLA_SERVICIO = re.compile(
    r"\blabor\s+only\b|\bprovide(?:d)?\s+labor\b|\blabor\s+hours?\b"
    r"|\btime\s+and\s+materials\b|\bfield\s+services?\b"
    r"|\b(?:installation|maintenance|repair)\s+services?\b"
    r"|\bservices?\s+performed\s+(?:on|at|in)\s+site\b"
    r"|\bsystem\s+integration\b|\bfield\s+installation\b",
    re.I)

# Agencias civiles: compran bienes comerciales y no suelen arrastrar los
# requisitos de calificacion de defensa. Se mira el nombre de la agencia,
# que ya viene en el aviso, no el texto del pliego.
AGENCIAS_CIVILES = (
    "DEPARTMENT OF VETERANS AFFAIRS", "VETERANS AFFAIRS", " VA ",
    "U.S. DEPARTMENT OF AGRICULTURE", "DEPARTMENT OF AGRICULTURE",
    "UNITED STATES FOREST SERVICE", "FOREST SERVICE",
    "ENVIRONMENTAL PROTECTION AGENCY", "GENERAL SERVICES ADMINISTRATION",
    "DEPARTMENT OF HOMELAND SECURITY", "HEALTH AND HUMAN SERVICES",
    "DEPARTMENT OF THE INTERIOR", "DEPARTMENT OF TRANSPORTATION",
    "DEPARTMENT OF COMMERCE", "NATIONAL AERONAUTICS",
    "NATIONAL SCIENCE FOUNDATION", "DEPARTMENT OF EDUCATION",
    "SOCIAL SECURITY ADMINISTRATION", "DEPARTMENT OF ENERGY",
    "DEPARTMENT OF LABOR", "SMALL BUSINESS ADMINISTRATION",
    "FOOD AND DRUG ADMINISTRATION", "NASA", "GSA", "EPA", "VA", "USDA",
    "NOAA", "NIH",
)

# Unidades en las que una sola linea se cotiza sin tener que levantar una
# fabrica. El resto (KG, GALLON, LINEAR FOOT con tolerancias) ya exige
# muestreo y certificado de lote.
UNIDADES_SIMPLES = {
    "EA", "EACH", "LOT", "BOX", "BX", "PK", "PACK", "SET", "ST", "PCE",
    "PCS", "CASE", "CT", "DR", "JB", "BG", "KT",
}


@dataclass(frozen=True)
class Regla:
    """Una regla: patron, severidad y la frase que se le muestra al usuario.

    `contexto` es un patron OPCIONAL que tiene que aparecer en el texto
    para que la regla cuente. Existe por una sola razon: siglas cortas
    como RT o CAC son ambiguas fuera de su terreno ("RT" en "room
    temperature", "CAC" en cualquier sigla interna), y una regla que
    dispara con una palabra suelta acaba rechazando licitaciones que no
    tienen nada raro.
    """

    id: str
    patron: str
    severidad: str
    etiqueta: str
    contexto: str | None = None
    peso: int = 0

    def buscar(self, texto: str) -> bool:
        """True si el patron (y su contexto, si lo tiene) esta en el texto."""
        if not texto:
            return False
        if not re.search(self.patron, texto, re.IGNORECASE):
            return False
        if self.contexto and not re.search(self.contexto, texto, re.IGNORECASE):
            return False
        return True


# ---------------------------------------------------------------------------
# Las reglas. Solo datos: patron + severidad + etiqueta.
# ---------------------------------------------------------------------------

# Filtro duro. Un intermediario sin planta propia no pasa ni pagando.
CRITICAS: tuple[Regla, ...] = (
    Regla("subsafe", r"\bSUBSAFE\b", CRITICA,
          "SUBSAFE: cualificación de seguridad nuclear"),
    Regla("nivel_i", r"\bLevel\s+I\b|\bLI\s*/\s*SS\b", CRITICA,
          "Inspección de Nivel I / LI-SS"),
    Regla("higher_level_qms", r"Higher[-\s]?Level\s+Contract\s+Quality",
          CRITICA, "Higher-Level Contract Quality (QMS de contrato)"),
    Regla("radiografia", r"\bRadiograph\w*", CRITICA,
          "Radiografía de soldadura"),
    Regla("rt", r"\bRT\b", CRITICA,
          "RT: radiografía por penetración",
          contexto=r"RADIOGRAPH|NON[-\s]?DESTRUCTIVE|\bNDT\b|WELD|FILM|PENETRANT|ULTRASONIC"),
    Regla("rss", r"\bRSS\b", CRITICA,
          "RSS: ensayo no destructivo sobre soldadura",
          contexto=r"RADIOGRAPH|WELD|\bNDT\b|INSPECT|FILM|PENETRANT|SOLDER"),
    Regla("di_misc_80678", r"\bDI-MISC-80678\b", CRITICA,
          "DI-MISC-80678 obligatorio (datos de contrato)"),
    Regla("di_misc_81020", r"\bDI-MISC-81020\b", CRITICA,
          "DI-MISC-81020 obligatorio (datos de contrato)"),
    Regla("di_qcic_81110", r"\bDI-QCIC-81110\b", CRITICA,
          "DI-QCIC-81110 obligatorio (datos de calidad)"),
    Regla("soldadura_reparacion",
          r"repair\s+welding\s+is\s+not\s+permitted", CRITICA,
          "Repair welding is not Permitted"),
    Regla("qali", r"\bQALI\b", CRITICA,
          "QALI: inspección y calidad obligatorias"),
    Regla("set_aside_disuelto",
          r"dissolve\s+(?:the\s+)?small\s+business\s+set[-\s]?aside"
          r"|dissolve\s+(?:the\s+)?set[-\s]?aside", CRITICA,
          "Disuelve el small business set aside"),

    # --- Familia nuclear naval (Fase 10) ---
    # Los tres van juntos porque van juntos en el pliego: un aviso que cita
    # DSS-SOC o TRIPER es un aviso de propulsion nuclear, y esa linea de
    # trabajo no se puede cubrir comprando y revendiendo por mas margen que
    # haya en el medio.
    Regla("dss_soc", r"\bDSS[-\s]?SOC\b", CRITICA,
          "DSS-SOC: programa de seguridad de diseño naval"),
    Regla("triper", r"\bTRIPER\b", CRITICA,
          "TRIPER: requisito de inspección nuclear naval"),
    Regla("propulsion_nuclear",
          r"Naval\s+Nuclear\s+Propulsion|Naval\s+Nuclear\b"
          r"|Nuclear\s+Propulsion\s+(?:System|Plant|Program|Requirements)",
          CRITICA, "Naval Nuclear Propulsion"),

    # --- Clasificacion (Fase 10) ---
    # NOFORN y DD Form 254 no tienen doble lectura: son de un aviso
    # clasificado y punto. CONFIDENTIAL y SECRET si la tienen, porque una
    # clausula de "confidential information" es boilerplate de casi cualquier
    # contrato y rechazar por eso seria rechazar la mitad del catalogo. Por
    # eso esas dos van con `contexto`: solo cuentan junto a lenguaje de
    # clasificacion de verdad.
    Regla("noforn", r"\bNOFORN\b", CRITICA,
          "NOFORN: información clasificada, sin difusión extranjera"),
    Regla("clasificado",
          r"\b(?:TOP\s+SECRET|SECRET|CONFIDENTIAL)\b", CRITICA,
          "Información clasificada (CONFIDENTIAL / SECRET)",
          contexto=r"\bCLASSIFIED\b|\bCLASSIFICATION\b|\bNOFORN\b"
                   r"|\bDD\s+FORM\s+254\b|\bDD\s?254\b"
                   r"|\bFACILITY\s+CLEARANCE\b|\bSECURITY\s+CLEARANCE\b"
                   r"|\bCLEARANCE\s+(?:LEVEL|STATUS|REQUIRED|APPROVAL)"
                   r"|\bSECURITY\s+CLASSIFICATION|\bRELEASABLE\b"
                   r"|\bCLASSIFIED\s+INFORMATION|\bACCESS\s+TO\s+CLASSIFIED"),
    Regla("dd254", r"\bDD\s+FORM\s+254\b|\bDD\s?254\b", CRITICA,
          "DD Form 254: guía de clasificación de seguridad"),
    Regla("facility_clearance",
          r"\bFACILITY\s+CLEARANCE\b|FAR\s+52\.204-2\b", CRITICA,
          "Facility Clearance / FAR 52.204-2 (habilitación de seguridad)"),
)

# Penalizacion critica: friccion alta, pero superable con canal y tiempo.
ALTAS: tuple[Regla, ...] = (
    Regla("dpas", r"\bDPAS\b", ALTA, "DPAS: prioridad de defensa"),
    Regla("do_rated", r"\bDO[-\s]rated\b|\brated\s+DO\b|\bDO[-\s]rating\b",
          ALTA, "DO rated (prioridad de defensa)"),
    Regla("mil_std_792", r"\bMIL-STD-792\b", ALTA, "MIL-STD-792"),
    Regla("gfe_gfm",
          r"Government[-\s]Furnished\s+(?:Material|Equipment|Property)"
          r"|\bGFM\b|\bGFE\b", ALTA,
          "GFE/GFM: material o equipo proporcionado por el gobierno"),
    Regla("ecds", r"\bECDS\b", ALTA, "ECDS: entrega electrónica obligatoria"),
    Regla("pki", r"\bPKI\b", ALTA, "PKI: certificado o firma digital"),
    Regla("cac", r"\bCAC\b", ALTA, "CAC: Common Access Card para acceder",
          contexto=r"CARD|PKI|SMART|CERTIF|COMMON\s+ACCESS|LOGIN|PORTAL|CREDENTIAL|SIGNATURE|DS\s+LOGON"),
    Regla("distribuidor_autorizado",
          r"proof\s+of\s+being\s+an\s+authori[sz]ed"
          r"|proof\s+of\s+authori[sz]ation"
          r"|authori[sz]ed\s+distribu?tor"
          r"|authori[sz]ed\s+reseller"
          r"|authori[sz]ed\s+source", ALTA,
          "Prueba de ser distribuidor/fuente autorizada"),
    Regla("mil_std_2073", r"\bMIL-STD-2073\b", ALTA,
          "MIL-STD-2073: empaque militar"),
    Regla("mil_std_129", r"\bMIL-STD-129\b", ALTA,
          "MIL-STD-129: marcado y empaque militar"),
    Regla("inspeccion_origen",
          r"Government\s+Source\s+Inspection|\bSource\s+Inspection\b"
          r"|inspection\s+at\s+(?:the\s+)?(?:contractor|manufacturer|origin|plant|supplier)",
          ALTA, "Inspección de origen / Government Source Inspection"),
    Regla("ciberseguridad",
          r"\bCMMC\b|NIST\s+SP\s+800-171|DFARS\s+252\.204-7012", ALTA,
          "Ciberseguridad CMMC / NIST SP 800-171"),
    Regla("itar", r"\bITAR\b", ALTA, "ITAR: control de exportación"),
    Regla("first_article", r"first\s+article\s+(?:testing|inspection)", ALTA,
          "First Article Testing / inspección de primer artículo"),
    Regla("csi", r"critical\s+safety\s+item", ALTA, "Critical Safety Item"),
    Regla("source_approval", r"source\s+approval\s+(?:request|requirement)",
          ALTA, "Source Approval obligatorio"),
    Regla("nmr", r"non[-\s]manufacturer\s+rule", ALTA,
          "Non-Manufacturer Rule"),
    Regla("sole_source", r"sole\s+source", ALTA,
          "Adquisición de fuente única"),
    Regla("origen_defensa",
          r"\bDD\s?250\b|Joint\s+Certification\s+Program|\bJCP\b"
          r"|certificate\s+of\s+conformance\s+to\s+origin", ALTA,
          "DD250 / JCP / certificado de origen de defensa"),
    # --- Inspeccion superior en origen (Fase 10) ---
    # No descalifican como SUBSAFE lo hace, pero exigen que alguien de
    # contratacion revise y apruebe en planta algo que un reseller no
    # fabrica: es friccion seria, superable solo con canal y plazo, y por
    # eso va a ALTA y no a CRITICA.
    Regla("dcma",
          r"\bDCMA\b|Defense\s+Contract\s+Management\s+Agency", ALTA,
          "DCMA: inspección de defensa en origen"),
    Regla("qar", r"\bQAR\b|Quality\s+Assurance\s+Representative", ALTA,
          "QAR: representante de aseguramiento de calidad del gobierno",
          contexto=r"INSPECT|QUALITY|ASSURANCE|CONTRACT|GOVERNMENT"
                   r"|DCMA|SOURCE|ORIGIN|PLANT|REPRESENTATIVE"),
)

# Estorba pero no descalifica: solo penaliza el score.
MEDIAS: tuple[Regla, ...] = (
    Regla("buy_american", r"Buy\s+American", MEDIA, "Buy American Act"),
    Regla("berry", r"Berry\s+Amendment|\bBerry\s+Act\b", MEDIA,
          "Berry Amendment"),
    Regla("tdp", r"Technical\s+Data\s+Package|\bTDP\b", MEDIA,
          "Technical Data Package"),
    Regla("varias_ubicaciones",
          r"delivery\s+to\s+(?:multiple|several)\s+(?:locations|addresses|sites)"
          r"|multiple\s+delivery\s+locations", MEDIA,
          "Entrega en varias ubicaciones"),
    Regla("plan_subcontratacion",
          r"subcontracting\s+plan|FAR\s+52\.219-9", MEDIA,
          "Plan de subcontratación obligatorio"),
    Regla("iso_9001", r"\bISO\s?9001\b|\bAS9100\b", MEDIA,
          "ISO 9001 / AS9100 exigido"),
    Regla("seccion_889",
          r"section\s+889|FAR\s+52\.204-25", MEDIA,
          "Section 889 (proveedores de telecomunicaciones chinos)"),
)

# Senales buenas: el lado de la balanza que suele faltar.
POSITIVAS: tuple[Regla, ...] = (
    Regla("far_part_12", r"\bFAR\s+(?:Part\s+)?12\b", POSITIVA,
          "FAR Part 12: adquisición comercial"),
    Regla("empaque_comercial", r"Commercial\s+Packaging", POSITIVA,
          "Commercial Packaging"),
    Regla("fob_destino",
          r"FOB\s+Destination|inspection\s+at\s+destination", POSITIVA,
          "FOB Destination / inspección en destino"),
    # --- Comercial simple, que es lo que de verdad se busca (Fase 10) ---
    # Antes el lado bueno eran tres reglas y todas de contrato; ninguna
    # nombraba al producto. Un pliego que dice COTS o "commercial item" esta
    # diciendo literalmente "esto se compra en el mercado", que es la senal
    # que mas pesa para un intermediario sin planta.
    Regla("cots", r"\bCOTS\b|Commercial\s+Off[-\s]the[-\s]Shelf", POSITIVA,
          "COTS: producto comercial listo para cotizar"),
    Regla("item_comercial",
          r"\bcommercial\s+item\b"
          r"|supplies\s+available\s+in\s+the\s+commercial\s+marketplace"
          r"|\bcommercial\s+products?\b", POSITIVA,
          "Commercial item / producto disponible en el mercado"),
    Regla("entrega_directa",
          r"ship\s+direct|direct\s+delivery|delivery\s+directly"
          r"|blind\s+drop[-\s]?shipping", POSITIVA,
          "Entrega directa, sin instalación en sitio"),
)

REGLAS: tuple[Regla, ...] = CRITICAS + ALTAS + MEDIAS + POSITIVAS
_PESOS = {
    CRITICA: PESO_CRITICA,
    ALTA: PESO_ALTA,
    MEDIA: PESO_MEDIA,
    POSITIVA: PESO_POSITIVA,
}


@dataclass(frozen=True)
class Contexto:
    """Lo que NO esta en el texto pero cambia el juicio.

    Se inyecta, nunca se descarga aqui: este modulo no sabe que hay una
    API de SAM.gov detras, ni una de USAspending, ni un chat de Telegram.
    Asi el motor se prueba con datos puestos a mano y sin red.
    """

    titulo: str = ""
    agencia: str = ""
    set_aside: str = ""
    unidad: str = ""
    limite: str | None = None          # fecha de cierre, en cualquier formato
    monto: float | None = None         # valor estimado del aviso
    margen_neto: float | None = None   # margen neto ya con factoring
    historial_favorable: bool | None = None
    hoy: date | None = None
    # --- Fase 21: los metadatos que premia la capa COTS ---
    # Van AL FINAL con defecto para que cualquier Contexto() anterior siga
    # construyendose igual y un registro viejo sin estos campos no cambie
    # de aspecto.
    naics: str = ""                    # codigo o prefijo NAICS del aviso
    psc: str = ""                      # codigo de producto (PSC)
    # --- Fase 22: lo que el parser determinista ya sabia ---
    # Igual que los dos de arriba: AL FINAL y con defecto, para que un
    # Contexto() de la Fase 10 o un registro guardado antes de hoy sigan
    # construyendose y leyendose igual. Se inyectan desde pliego.py, que
    # es donde estan los hechos; aqui solo se usan.
    qty_conflict: bool = False         # CLIN / DOR / Ship-To no cuadran
    evidencia_qty: str = ""            # el trozo literal discordante
    enmienda: bool = False             # enmienda posterior a la ingesta
    enmienda_texto: str = ""           # "SF 30; Amendment 0002"


@dataclass(frozen=True)
class Diagnostico:
    """Resultado estructurado y trazable del juicio de friccion.

    Los seis primeros campos son el contrato con el resto del sistema (y
    lo que se guarda en la base); los ultimos son los cruces que pinta la
    ficha de Telegram y el gate del RFQ. Todo es JSON puro, con
    `a_dict()` / `desde_dict()` para ir y volver de store.
    """

    verdict: str
    score: int
    days_to_deadline: int | None
    matched_rules: tuple[str, ...]
    key_findings: tuple[str, ...]
    viability_summary: str
    criticas: tuple[str, ...] = ()
    altas: tuple[str, ...] = ()
    avisos: tuple[str, ...] = ()
    rfq_habilitado: bool = False
    motivo_rfq: str = ""
    # --- Fase 22: las compuertas del broker ---
    # Van AL FINAL con defecto, por la misma razon que el resto de campos
    # nuevos de este dataclass: un registro guardado antes de hoy no las
    # trae, `desde_dict` las rellena con su defecto, y la ficha de
    # Telegram no cambia de aspecto por una ausencia.
    #
    # `disqualifiers` es lo que hoy se llamaria NEEDS_DIFF / REJECT: la
    # lista de compuertas que impiden que el aviso sea RFQ_READY. La
    # tradicion a los tres verbos cortos vive en `broker_verdict`, que es
    # un MAPEO y no un sustituto: `verdict` sigue siendo el vocabulario
    # que usan store, Telegram y la suite, y cambiarlo aqui romperia las
    # tres cosas a la vez.
    disqualifiers: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    confidence: float = 0.0
    sweet_spot: int = 0

    @property
    def broker_verdict(self) -> str:
        """RFQ_READY | MANUAL_REVIEW | REJECT, el vocabulario corto."""
        return VEREDICTOS_BROKER.get(self.verdict, self.verdict)

    @property
    def descalificados(self) -> bool:
        """Hay alguna compuerta cerrada? (atajo para quien solo pinta)."""
        return bool(self.disqualifiers)

    def a_dict(self) -> dict:
        """Forma JSON segura, para store.guardar_analisis."""
        return {
            "verdict": self.verdict,
            "score": int(self.score),
            "days_to_deadline": self.days_to_deadline,
            "matched_rules": list(self.matched_rules),
            "key_findings": list(self.key_findings),
            "viability_summary": self.viability_summary,
            "criticas": list(self.criticas),
            "altas": list(self.altas),
            "avisos": list(self.avisos),
            "rfq_habilitado": bool(self.rfq_habilitado),
            "motivo_rfq": self.motivo_rfq,
            # Fase 22. Las cuatro se anaden, no se cambian: un JSON
            # guardado antes de hoy no las trae y `desde_dict` le pone el
            # defecto, de modo que reabrir un registro antiguo sigue
            # devolviendo exactamente el mismo diagnostico de siempre.
            "disqualifiers": list(self.disqualifiers),
            "warnings": list(self.warnings),
            "confidence": round(float(self.confidence), 3),
            "sweet_spot": int(self.sweet_spot),
        }

    @staticmethod
    def desde_dict(d: dict) -> "Diagnostico | None":
        """Vuelve desde lo que salio de la base. None si no hay diagnostico."""
        if not isinstance(d, dict) or not str(d.get("verdict") or "").strip():
            return None
        if d.get("verdict") not in VEREDICTOS:
            return None

        def _tupla(v) -> tuple[str, ...]:
            if isinstance(v, (list, tuple)):
                return tuple(str(x) for x in v)
            return ()

        def _conf(v) -> float:
            try:
                f = float(v)
            except (TypeError, ValueError):
                return 0.0
            if f != f or abs(f) == float("inf"):
                return 0.0
            return max(0.0, min(1.0, f))

        def _pct(v) -> int:
            try:
                n = int(v)
            except (TypeError, ValueError):
                return 0
            return max(0, min(100, n))

        dias = d.get("days_to_deadline")
        return Diagnostico(
            verdict=str(d["verdict"]),
            score=int(d.get("score") or 0),
            days_to_deadline=int(dias) if isinstance(dias, (int, float)) else None,
            matched_rules=_tupla(d.get("matched_rules")),
            key_findings=_tupla(d.get("key_findings")),
            viability_summary=str(d.get("viability_summary") or ""),
            criticas=_tupla(d.get("criticas")),
            altas=_tupla(d.get("altas")),
            avisos=_tupla(d.get("avisos")),
            rfq_habilitado=bool(d.get("rfq_habilitado")),
            motivo_rfq=str(d.get("motivo_rfq") or ""),
            disqualifiers=_tupla(d.get("disqualifiers")),
            warnings=_tupla(d.get("warnings")),
            confidence=_conf(d.get("confidence")),
            sweet_spot=_pct(d.get("sweet_spot")),
        )


# ---------------------------------------------------------------------------
# Hechos que se arrancan del texto para el resumen ejecutivo.
# ---------------------------------------------------------------------------
_RE_UNIDAD = re.compile(
    r"\b(\d{1,9}(?:[.,]\d{3})*)\s*"
    r"(EA|EACH|EACHES|LOT|LOTS|BOX|BX|PK|PACK|SET|SETS|ST|PCE|PCS|CASE|CT)\b",
    re.IGNORECASE,
)
_RE_DIAS = re.compile(
    r"\b(\d{1,4})\s+(?:calendar\s+|working\s+|business\s+)?days?\b",
    re.IGNORECASE,
)
_RE_ENTREGA_CTX = re.compile(
    r"(after|from|upon|of)\s+(receipt|award|acceptance|order|po|contract|placement)",
    re.IGNORECASE,
)
_RE_ENMIENDA_NUM = re.compile(
    r"\b(?:Amendment|AMD|Addendum|Mod)\s*0*(\d{1,3})\b", re.IGNORECASE
)
_RE_ENMIENDA_PAL = re.compile(r"\b(?:amendment|addendum|modification)\w*\b",
                              re.IGNORECASE)


def _unidades(texto: str) -> str:
    """La primera cantidad+unidad que aparezca escrita, o ""."""
    m = _RE_UNIDAD.search(texto or "")
    if not m:
        return ""
    cifra = m.group(1)
    if "," in cifra or "." in cifra:
        cifra = cifra.replace(",", "")
    return f"{cifra} {m.group(2).upper()}"


def _plazo_entrega(texto: str) -> str:
    """El plazo de entrega que este escrito, con su contexto si lo trae."""
    if not texto:
        return "plazo de entrega: no consta"
    m = _RE_DIAS.search(texto)
    if not m:
        return "plazo de entrega: no consta"
    dias = m.group(1)
    cola = texto[m.end(): m.end() + 160]
    ctx = _RE_ENTREGA_CTX.search(cola)
    if ctx:
        return f"entrega {dias} días ({ctx.group(1)} {ctx.group(2)})"
    return f"entrega {dias} días"


def _enmiendas(texto: str) -> str:
    """Si el pliego ha sido enmendado, y cuantas veces."""
    if not texto:
        return "enmiendas: sin texto que revisar"
    nums = sorted({int(n) for n in _RE_ENMIENDA_NUM.findall(texto)})
    if nums:
        vistos = ", ".join(str(n) for n in nums[:4])
        extra = "..." if len(nums) > 4 else ""
        return f"enmiendas: {len(nums)} ({vistos}{extra})"
    menciones = len(_RE_ENMIENDA_PAL.findall(texto))
    if menciones:
        return f"enmiendas: {menciones} mención(es) sin número"
    return "enmiendas: ninguna detectada"


def _pedido(texto: str, ctx: Contexto) -> str:
    """Que se pide realmente: la cantidad si esta escrita, si no el objeto."""
    u = _unidades(texto)
    if u:
        return u
    titulo = " ".join(str(ctx.titulo or "").split())
    if titulo:
        return titulo[:90]
    return "sin dato en el texto"


def _exigencia(n_crit: int, n_alta: int, n_media: int) -> str:
    if n_crit:
        return f"crítica ({n_crit} requisito(s) de calificación o inspección)"
    if n_alta:
        return f"alta ({n_alta} requisito(s) de friccion)"
    if n_media:
        return f"media ({n_media} condicion(es) que estorban)"
    return "baja: compra comercial de catálogo"


def _agencia_civil(agencia: str) -> bool:
    a = str(agencia or "").strip().upper()
    if not a:
        return False
    # Palabra entera. "VA" tiene que coincidir con "VA" o con "DEPARTMENT
    # OF VETERANS AFFAIRS", no con cualquier sitio donde aparezcan esas
    # dos letras seguidas: un bonus de agencia civil que se gana quien no
    # lo merece ensucia el score sin que se pueda ver de donde salio.
    return any(re.search(r"\b" + re.escape(s.strip()) + r"\b", a)
               for s in AGENCIAS_CIVILES)


def _unidad_simple(unidad: str) -> bool:
    u = str(unidad or "").strip().upper().rstrip(".")
    return u in UNIDADES_SIMPLES


def _a_fecha(v) -> datetime | None:
    """Cualquier formato de fecha de aviso a datetime, sin lanzar."""
    if not v:
        return None
    if isinstance(v, datetime):
        dt = v
    else:
        t = str(v).strip()
        if not t:
            return None
        dt = None
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d", "%m/%d/%Y",
                    "%m/%d/%Y %H:%M:%S"):
            try:
                dt = datetime.strptime(t[:19], fmt)
                break
            except ValueError:
                continue
        if dt is None:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _dias_al_cierre(limite, hoy) -> int | None:
    cierre = _a_fecha(limite)
    if cierre is None:
        return None
    base = hoy or datetime.now(timezone.utc)
    if isinstance(base, datetime):
        base_d = base.astimezone(timezone.utc).date() if base.tzinfo else base.date()
    else:
        base_d = base
    return (cierre.date() - base_d).days


def _mora_tiempo(dias: int | None) -> bool:
    """Cierre a menos de DIAS_MIN_CIERRE dias: aviso, no descalificacion."""
    if dias is None:
        return False
    return dias < int(getattr(config, "DIAS_MIN_CIERRE", 5))


def _fuera_del_foco(monto) -> bool:
    if monto is None:
        return False
    try:
        tope = float(getattr(config, "MONTO_SIMPLIFICADO_USD", 250000.0))
        return float(monto) > tope
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------------------
# El motor.
# ---------------------------------------------------------------------------
def puntuacion_cots(texto: str, contexto: Contexto | None = None) -> dict:
    """
    La capa COTS (Fase 21): que tan rapido se puede cotizar esto.

    Devuelve `{"bonus", "penalizacion", "motivos"}`. Es la UNICA fuente de
    verdad de la capa: `evaluar` la llama y el resto del sistema puede
    llamarla aparte para explicar el numero sin tener que reproducir la
    cuenta.

    Se calcula FUERA de `bonus` y con su propio tope, y no es un detalle:
    `TOPE_BONUS` (24) ya se come el bonus clasico en cualquier aviso bueno
    (agencia civil 8 + set-aside 8 + unidad 8 = 24), de modo que meter
    estas senales ahi dejaria media calibracion sin efecto en el justamente
    en los avisos que mas interesan.

    Todo es opcional: sin CLIN legible, sin plazo legible y sin NAICS no
    pasa nada, y el score queda igual que antes de la Fase 21.
    """
    ctx = contexto or Contexto()
    cuerpo = str(texto or "").strip()
    motivos: list[str] = []
    if not cuerpo:
        return {"bonus": 0, "penalizacion": 0, "motivos": []}

    def _suma(campo: str) -> int:
        try:
            return int(getattr(config, campo, 0))
        except (TypeError, ValueError):
            return 0

    bonus = 0
    penal = 0

    # --- 1) Identificador comercial exacto: cotizar en cinco minutos ---
    ids = identificadores_comerciales(cuerpo)
    if ids:
        n = _suma("BONUS_IDENTIFICADOR_COMERCIAL")
        bonus += n
        motivos.append(f"+{n} identificador comercial ({', '.join(ids[:4])})")

    # --- 2) Simplicidad de paquete ---
    clins = contar_clins(cuerpo)
    qty = qty_maximo(cuerpo)
    if clins == 1 or (clins == 0 and qty is not None and qty <= 5):
        n = _suma("BONUS_ITEM_UNICO")
        bonus += n
        motivos.append(f"+{n} paquete simple ({clins or 1} CLIN, QTY {qty})")
    elif 2 <= clins <= 4:
        n = _suma("BONUS_ITEMS_POCOS")
        bonus += n
        motivos.append(f"+{n} {clins} items comerciales")

    # --- 3) Complejidad de paquete: el otro lado de la moneda ---
    piezas = kit_complejo(cuerpo)
    if clins > 5 or piezas:
        n = _suma("PENAL_PAQUETE_COMPLEJO")
        penal += n
        motivos.append(
            f"{n} paquete complejo"
            + (f" ({clins} CLIN)" if clins > 5 else "")
            + (f" (kit de {piezas} piezas)" if piezas else ""))

    # --- 4) Plazo de entrega: sano premia, extremo castiga ---
    #
    # El BONUS solo cuenta cuando el pliego identifica lo que se compra
    # (CLIN o codigo): "delivery within 30 days" en un aviso sin CLIN ni
    # P/N es boilerplate de la portada, y premiarlo empujaba a 100 avisos
    # que no dicen ni que compran ni para cuando. La PENALIZACION en
    # cambio va siempre: la urgencia duele aunque el pliego no diga que
    # es, y un castigo nunca puede saturar nada.
    plazo = dias_entrega_requeridos(cuerpo)
    if plazo is not None:
        if plazo < max(1, _suma("DIAS_URGENCIA_MAX")):
            n = _suma("PENAL_URGENCIA_EXTREMA")
            penal += n
            motivos.append(f"{n} urgencia extrema ({plazo} dias)")
        elif (clins or ids) and plazo >= max(1, _suma("DIAS_LEAD_TIME_MIN")):
            n = _suma("BONUS_LEAD_TIME_SANO")
            bonus += n
            motivos.append(f"+{n} plazo sano ({plazo} dias)")

    # --- 5) NAICS favorable ---
    if naics_favorable(ctx.naics):
        n = _suma("BONUS_NAICS_FAVORABLE")
        bonus += n
        motivos.append(f"+{n} NAICS {ctx.naics} favorable")

    # --- 6) Friccion contractual ---
    clausula = friccion_contractual(cuerpo)
    if clausula:
        n = _suma("PENAL_FRICCION_CONTRACTUAL")
        penal += n
        motivos.append(f"{n} friccion contractual ({clausula})")

    bonus = max(0, min(bonus, TOPE_BONUS_COTS))
    return {"bonus": bonus, "penalizacion": penal, "motivos": motivos}


def identificadores_comerciales(texto: str) -> tuple[str, ...]:
    """
    Los codigos que un distribuidor puede buscar tal cual: P/N, MFR, NSN,
    modelo, Brand Name or Equal. Sin ninguno, cotizar es preguntar.
    """
    cuerpo = str(texto or "")
    if not cuerpo:
        return ()
    hallados: list[str] = []
    for etiqueta, patron in _RE_IDENTIFICADORES:
        m = patron.search(cuerpo)
        if m:
            hallados.append(etiqueta)
    return tuple(hallados)


def contar_clins(texto: str) -> int:
    """CLIN / line item DISTINTOS que nombra el pliego. 0 si ninguno."""
    cuerpo = str(texto or "")
    if not cuerpo:
        return 0
    clins = set(_RE_CLIN.findall(cuerpo))
    clins |= set(_RE_LINE_ITEM.findall(cuerpo))
    return len(clins)


def qty_maximo(texto: str) -> int | None:
    """La cantidad unitaria mas alta que se lee en el texto, o None."""
    cuerpo = str(texto or "")
    if not cuerpo:
        return None
    cantidades = [int(x) for x in _RE_QTY.findall(cuerpo)]
    if not cantidades:
        return None
    return max(cantidades)


def kit_complejo(texto: str) -> int:
    """
    Piezas de un kit heterogeneo, o 0 si no hay kit.

    Es la trampa logistica: un "kit de 11 piezas ceremoniales" no es una
    compra, es un proyecto con recepcion, conteo y verificacion de piezas.
    """
    cuerpo = str(texto or "")
    if not cuerpo:
        return 0
    piezas = 0
    for m in _RE_KIT_PIEZAS.finditer(cuerpo):
        bruto = m.group(1) or m.group(2)
        if not bruto:
            continue
        try:
            piezas = max(piezas, int(bruto))
        except (TypeError, ValueError):
            continue
    if piezas >= max(2, int(getattr(config, "KIT_COMPLEJO_MIN_PIEZAS", 10))):
        return piezas
    return 0


def dias_entrega_requeridos(texto: str) -> int | None:
    """
    Los dias de plazo que el pliego EXIGE, leidos del texto.

    Dos formas, que son las que aparecen de verdad: "delivery within 30
    days" y "30 days ARO". Devuelve None cuando no hay plazo legible, y
    None no premia ni castiga: no poder leer el plazo no es lo mismo que
    pedirlo para ayer.
    """
    cuerpo = str(texto or "")
    if not cuerpo:
        return None
    m = _RE_PLAZO_ENTREGA.search(cuerpo)
    if not m:
        return None
    bruto = m.group(1) or m.group(2)
    try:
        dias = int(bruto)
    except (TypeError, ValueError):
        return None
    if dias <= 0:
        return None
    return dias


def naics_favorable(naics: str) -> bool:
    """¿El NAICS esta en la lista de maquinaria/equipos/suministros?"""
    valor = str(naics or "").strip()
    if not valor:
        return False
    permitidos = getattr(config, "NAICS_FAVORABLES", ()) or ()
    return any(valor.startswith(str(p)) for p in permitidos if str(p))


def friccion_contractual(texto: str) -> str:
    """
    La clausula que obliga a fabricar o a muestras antes de saber si
    compran. Devuelve la que aparezca, o "".
    """
    cuerpo = str(texto or "")
    if not cuerpo:
        return ""
    m = _RE_FRICCION_CONTRACTUAL.search(cuerpo)
    if not m:
        return ""
    return " ".join(m.group(0).split())[:60]


# ---------------------------------------------------------------------------
# Fase 22: las COMPUERTAS del broker.
#
# Se separan de `REGLAS` a proposito, y la razon es de contrato y no de
# estetica: `REGLAS` alimenta `matched_rules`, `_PESOS` y las tres
# severidades que la suite fija valor por valor. Meter aqui una regla
# nueva cambiaria esas tres cosas y romperia la Fase 10 y la Fase 21 de
# golpe. Las compuertas devuelven SU propia lista, que viaja en campos
# nuevos del `Diagnostico`, y el score las aplica aparte.
#
# Tres salidas posibles por compuerta, y las tres son decisiones:
#
#   disqualifier   el aviso NO puede ser RFQ_READY. Su score se techa
#                  por debajo del umbral de candidato y su veredicto
#                  baja a MANUAL_REVIEW (o a REJECT si el modo lo dice).
#   warning        el aviso sigue vivo, pero con la mancha visible en la
#                  ficha. Nunca llega a 100/100.
#   penalizacion   puntos, como las reglas de siempre.
#
# Y TODO es configurable desde config: ni un numero mago en la logica.
# ---------------------------------------------------------------------------
_RE_COMPUERTA: dict = {}


def _patron_compuerta(frase: str):
    """La formula con limites de palabra a los dos lados, cacheada."""
    p = _RE_COMPUERTA.get(frase)
    if p is None:
        p = re.compile(r"(?<![A-Za-z0-9])" + re.escape(frase)
                       + r"(?![A-Za-z0-9])", re.I)
        _RE_COMPUERTA[frase] = p
    return p


def _senales_turnkey(texto: str) -> list[str]:
    """
    Las formulas de llave en mano que aparecen en el texto, en el orden
    de config.TURNKEY_SENALES y sin repetir.

    Formulas y no palabras sueltas: "design and construction" es un
    contrato de obra, "design" suelto esta en la mitad de la descripcion
    de un producto comercial. Con limites de palabra ademas, para que
    "turn-key" no se coma "turn-keyed" ni un numero de parte.
    """
    cuerpo = str(texto or "")
    if not cuerpo:
        return []
    fuera: list[str] = []
    for frase in (getattr(config, "TURNKEY_SENALES", ()) or ()):
        f = str(frase).strip()
        if not f:
            continue
        if _patron_compuerta(f).search(cuerpo) and f not in fuera:
            fuera.append(f)
    return fuera


def _min_tope(actual, nuevo):
    """El techo mas severo de los dos, ignorando los apagados (None)."""
    if actual is None:
        return nuevo
    if nuevo is None:
        return actual
    try:
        return min(int(actual), int(nuevo))
    except (TypeError, ValueError):
        return actual


def compuertas(texto: str, contexto: Contexto | None = None) -> dict:
    """
    Las cuatro compuertas de la Fase 22, ya decididas.

        TURNKEY_TRAP            diseno / demolicion / instalacion /
                                as-built / RDT / bonding / seguros
        MULTI_CLIN_COMPLEXITY   mezcla suministro+servicio o CLIN NSP
        AMENDMENT_HOLD          enmienda posterior a la ingesta inicial
        SCALE_GUARD             volumen o valor fuera del foco
        (mas QTY_CONFLICT, que viene inyectado desde pliego.py)

    Devuelve SIEMPRE la misma forma, tambien cuando todo esta apagado:

        {"disqualifiers": (...), "warnings": (...), "penalizacion": int,
         "tope_score": int|None, "senales": (...)}

    `tope_score` es un minimo a aplicar sobre el score ya calculado
    (None = sin techo). Nunca lanza: es la funcion que se llama dentro
    de `evaluar`, y una excepcion ahi dejaria todo el barrido sin
    diagnostico.
    """
    ctx = contexto or Contexto()
    cuerpo = str(texto or "")
    dq: list[str] = []
    w: list[str] = []
    pen = 0
    tope = None
    senales: list[str] = []

    try:
        # --- 1. TURNKEY_TRAP -------------------------------------------
        if getattr(config, "TURNKEY_TRAP_ACTIVO", True) and cuerpo:
            senales = _senales_turnkey(cuerpo)
            if senales:
                minimo = max(1, int(getattr(config, "TURNKEY_SENALES_MIN", 2)))
                if len(senales) >= minimo:
                    dq.append("TURNKEY_TRAP: "
                              + ", ".join(senales[:4])
                              + ("…" if len(senales) > 4 else ""))
                else:
                    # Una sola senal no descalifica (demasiado barato
                    # tumbar un aviso con una frase), pero ya no puede
                    # quedar en 100/100: es exactamente el falso
                    # positivo "1 item COTS / Optima" que hay que
                    # erradicar.
                    w.append("TURNKEY_TRAP parcial: "
                             + ", ".join(senales[:3]))
                    tope = _min_tope(
                        tope, int(getattr(config, "TURNKEY_TOPE_SCORE", 92)))

        # --- 2. MULTI_CLIN_COMPLEXITY ----------------------------------
        if getattr(config, "MULTI_CLIN_COMPLEXITY_ACTIVO", True) and cuerpo:
            clins = contar_clins(cuerpo)
            nsp = len(_RE_NSP.findall(cuerpo))
            max_clins = max(1, int(getattr(config, "MULTI_CLIN_CLINS_MAX", 6)))
            max_nsp = max(0, int(getattr(config, "MULTI_CLIN_NSP_MAX", 3)))
            motivos: list[str] = []
            if clins > max_clins:
                motivos.append(f"{clins} CLIN (tope {max_clins})")
            if nsp > max_nsp:
                motivos.append(f"{nsp} CLIN NSP (tope {max_nsp})")
            if (clins > 1 and not senales
                    and _RE_MEZCLA_SERVICIO.search(cuerpo)):
                motivos.append("suministro y servicio en el mismo pliego")
            if motivos:
                w.append("MULTI_CLIN_COMPLEXITY: " + "; ".join(motivos))
                pen += int(getattr(config, "MULTI_CLIN_PENALIZACION", -14))

        # --- 3. AMENDMENT_HOLD -----------------------------------------
        # Solo con la bandera inyectada desde fuera. Detectar "Amendment"
        # en el texto y cortar aqui reventaria la Fase 10, cuyo fixture
        # trae "Amendment 001 issued" como boilerplate: una enmienda es
        # un HECHO de ingesta (ha cambiado el pliego desde que lo
        # leimos?), no una frase, y los hechos se inyectan.
        if (getattr(config, "AMENDMENT_HOLD_ACTIVO", True)
                and ctx.enmienda):
            dq.append("AMENDMENT_HOLD: NEEDS_DIFF - "
                      + (str(ctx.enmienda_texto or "").strip()
                         or "enmienda posterior a la ingesta inicial")
                      + "; verificar el pliego vigente antes del RFQ")

        # --- 4. QTY_CONFLICT -------------------------------------------
        if ctx.qty_conflict:
            dq.append("QTY_CONFLICT: "
                      + (str(ctx.evidencia_qty or "").strip()
                         or "las fuentes de cantidad no cuadran"))
            tope = _min_tope(
                tope, int(getattr(config, "QTY_CONFLICT_TOPE_SCORE", 69)))

        # --- 5. SCALE_GUARD --------------------------------------------
        modo = str(getattr(config, "SCALE_GUARD_MODO", "alerta")
                   or "alerta").strip().lower()
        umbral_monto = 0.0
        try:
            umbral_monto = float(getattr(config, "SCALE_GUARD_MONTO_USD", 0.0)
                                 or 0.0)
        except (TypeError, ValueError):
            umbral_monto = 0.0
        if umbral_monto > 0 and ctx.monto:
            try:
                monto = float(ctx.monto)
            except (TypeError, ValueError):
                monto = 0.0
            if monto > umbral_monto:
                frase = (f"SCALE_GUARD: monto {monto:,.0f} USD por encima "
                         f"del techo de intermediacion "
                         f"({umbral_monto:,.0f} USD)")
                dq.append(frase) if modo == "descarte" else w.append(frase)

        umbral_qty = 0
        try:
            umbral_qty = int(getattr(config, "SCALE_GUARD_QTY_MAX", 0) or 0)
        except (TypeError, ValueError):
            umbral_qty = 0
        if umbral_qty > 0 and cuerpo:
            q = qty_maximo(cuerpo)
            if q and q > umbral_qty:
                frase = (f"SCALE_GUARD: {q:,} unidades por encima del "
                         f"volumen operativo ({umbral_qty:,})")
                dq.append(frase) if modo == "descarte" else w.append(frase)
    except Exception as e:                       # pragma: no cover
        # Una compuerta rota no puede tumbar el juicio entero: se anota
        # como warning y el resto de la evaluacion sigue.
        w.append(f"COMPUERTA: no se pudo evaluar ({e})")
        return {"disqualifiers": (), "warnings": tuple(w), "penalizacion": 0,
                "tope_score": None, "senales": ()}

    return {"disqualifiers": tuple(dq), "warnings": tuple(w),
            "penalizacion": int(pen), "tope_score": tope,
            "senales": tuple(senales)}


def _senal_re_solicitud(cuerpo: str, contexto) -> str:
    """
    "Reabrieron o extendieron esto" en una frase, o "" si no lo dice.

    Fase 23. Es la senal que mas se parece a "el gobierno volvio a
    publicar porque nadie le oferto": el pliego sigue vivo, el producto
    no cambio y la competencia ya fallo una vez. Ese aviso es mejor que
    su equivalente de primera convocatoria, y hasta aqui nadie lo
    distinguia.

    Se miran DOS sitios y en este orden:

      1. el cuerpo del aviso, contra las formulas de
         `SWEET_SPOT_RE_SOLICITUD_SENALES`;
      2. el texto de la enmienda, que es donde aparece "closing date
         extended" cuando el pliego se movio sin cambiar de numero.

    Devuelve la frase encontrada y no un booleano, para que el motivo que
    se ensena en `sweet_spot` pueda decir de donde salio. Nunca lanza.
    """
    ctx = contexto if contexto is not None else Contexto()
    bajo = str(cuerpo or "").lower()
    try:
        formulas = getattr(config, "SWEET_SPOT_RE_SOLICITUD_SENALES",
                           ()) or ()
    except Exception:                             # pragma: no cover
        formulas = ()
    for frase in formulas:
        patron = str(frase).strip().lower()
        if not patron:
            continue
        try:
            if re.search(r"(?<!\w)%s(?!\w)" % re.escape(patron), bajo):
                return patron
        except re.error:                          # pragma: no cover
            if patron in bajo:
                return patron
    # La enmienda solo cuenta si dice que el cierre se MOVIO HACIA
    # ATRAS: "extended" si, "Amendment 0002" no. Un aviso que cambia de
    # fecha sin mas no es una extension, es un aviso que cambio, y eso
    # ya lo cubre AMENDMENT_HOLD por otro lado.
    try:
        enm_texto = str(getattr(ctx, "enmienda_texto", "") or "")
    except Exception:                             # pragma: no cover
        enm_texto = ""
    if enm_texto and re.search(
            r"re-?solicit|extend|extension|reopen|re-open|new closing|"
            r"deadline moved|closing date moved", enm_texto, re.I):
        return "enmienda que extiende el cierre"
    return ""


def sweet_spot(texto: str, contexto: Contexto | None = None) -> dict:
    """
    El sweet spot de joyas, en su PROPIO eje de 0 a 100 (Fase 22).

        1-3 CLIN                          30
        identificador comercial claro     25
        empaque comercial / COTS          15
        entrega directa, sin obra         15
        set-aside acotado                 10
        Nonmanufacturer Rule viable        5
        re-solicitud / extension de cierre 10   (Fase 23)

    Los siete suman 110 y el eje sigue cortando en 100. Eso es a
    proposito y no un descuido: las seis primeras se repartieron para que
    el arquetipo limpio llegara a 100, y bajar una de ellas para hacer
    sitio a la nueva cambiaria un puntaje que la suite de la Fase 22 ya
    fijo. Con el corte, la senal nueva solo se nota en los avisos que
    aun no estaban en el tope, que es justo donde aporta.

    NO entra en `score` por defecto, y eso es una decision y no una
    omision: `score` esta fijado por la suite en valores concretos (90,
    85, 100) y meter un bonus nuevo ahi haria fallar la Fase 10 y la 21
    para redefinir un contrato. Con `SWEET_SPOT_EN_SCORE = True` se
    pliega, que es el switch para quien quiera un criterio unico.
    """
    ctx = contexto or Contexto()
    cuerpo = str(texto or "")
    if not cuerpo.strip():
        return {"puntos": 0, "motivos": [], "senales": []}

    puntos = 0
    motivos: list[str] = []

    clins = contar_clins(cuerpo)
    if 1 <= clins <= 3:
        puntos += 30
        motivos.append(f"{clins} CLIN")
    elif clins > 3:
        motivos.append(f"{clins} CLIN (fuera del sweet spot)")

    ids = identificadores_comerciales(cuerpo)
    if ids:
        puntos += 25
        motivos.append("identificador: " + ", ".join(ids[:3]))

    if re.search(r"\bCommercial\s+Packaging\b|\bCOTS\b"
                 r"|\bCommercial\s+Off[-\s]the[-\s]Shelf\b", cuerpo, re.I):
        puntos += 15
        motivos.append("empaque comercial / COTS")

    senales = _senales_turnkey(cuerpo)
    if not senales and not re.search(
            r"\b(?:installation|construction|demolition)\s+services?\b",
            cuerpo, re.I):
        puntos += 15
        motivos.append("entrega directa, sin obra")

    if str(ctx.set_aside or "").strip():
        puntos += 10
        motivos.append("set-aside acotado")

    if re.search(r"\bnon[-\s]?manufacturer\s+rule\b", cuerpo, re.I):
        puntos += 5
        motivos.append("Nonmanufacturer Rule")

    # --- Fase 23: re-solicitud o extension de cierre ---
    # Se evalua la ULTIMA porque es la que menos pesa y la que mas
    # facil se come un falso positivo: una palabra "extend" suelta en
    # el cuerpo no deberia valer nada, por eso el cuerpo se contra con
    # FORMULAS y solo la enmienda se mira por su texto.
    try:
        bonus_rs = int(getattr(config, "SWEET_SPOT_RE_SOLICITUD", 10) or 0)
    except (TypeError, ValueError):               # pragma: no cover
        bonus_rs = 10
    if bonus_rs > 0:
        senal_rs = _senal_re_solicitud(cuerpo, ctx)
        if senal_rs:
            puntos += bonus_rs
            motivos.append(f"re-solicitud / extension de cierre "
                           f"(+{bonus_rs}): {senal_rs}")

    return {"puntos": max(0, min(100, puntos)), "motivos": motivos,
            "senales": senales}


def _confianza(cuerpo: str, gates: dict, sweet: int, ctx: Contexto,
               n_crit: int, n_alta: int) -> float:
    """
    Cuanto se puede fiar el juicio, de 0.05 a 0.99.

    Nunca llega a 1.0 a proposito: esto es una heuristica sobre texto
    extraido, y una heuristica que se declara cierta al 100% es una
    heuristica que nadie va a revisar. Cada compuerta cerrada, cada
    aviso y cada conflicto de dato bajan la confianza; un sweet spot
    alto la sube un poco, porque ahi el texto es inequivoco.
    """
    if not cuerpo:
        return 0.10
    c = 0.95
    c -= 0.15 * len(gates.get("disqualifiers") or ())
    c -= 0.04 * len(gates.get("warnings") or ())
    if ctx.qty_conflict:
        c -= 0.10
    if ctx.enmienda:
        c -= 0.10
    if n_crit:
        c -= 0.20
    elif n_alta:
        c -= 0.10
    if sweet >= 70:
        c += 0.03
    return round(max(0.05, min(0.99, c)), 3)


def evaluar(texto: str, contexto: Contexto | None = None) -> Diagnostico:
    """
    Juzga un pliego y devuelve el diagnostico. Nunca lanza.

    `texto` es el material completo: descripcion oficial + adjuntos +
    pliego largo, todo ya limpio por pliego.py. `contexto` lleva lo que no
    esta en el texto (agencia, set-aside, monto, margen, fecha de cierre).

    El orden de la decision es fijo y deliberado:

        1. cualquier regla CRITICA  -> AUTO_REJECT (score a 0)
        2. texto vacio              -> HIGH_FRICTION_REVIEW (score a 0)
        3. cualquier compuerta      -> MANUAL_REVIEW / REJECT (Fase 22)
        4. cualquier regla ALTA     -> HIGH_FRICTION_REVIEW
        5. score >= umbral          -> CANDIDATE_RFQ
        6. en otro caso             -> HIGH_FRICTION_REVIEW

    Y el score NUNCA contradice el veredicto: si el veredicto no es
    candidato, el numero se recorta por debajo del umbral. Un ficha que
    diga "Score 99/100" y "Fricción alta - revisión manual" a la vez es
    una ficha en la que no se puede confiar.

    La Fase 22 anade `disqualifiers`, `warnings`, `confidence` y
    `sweet_spot` sin tocar ninguno de los campos de antes: un registro
    guardado sin ellos sigue devolviendo el mismo diagnostico.
    """
    ctx = contexto or Contexto()
    bruto = str(texto or "")
    cuerpo = bruto.strip()
    dias = _dias_al_cierre(ctx.limite, ctx.hoy)

    # --- 1. Que reglas disparan ---
    coincidencias: list[Regla] = [r for r in REGLAS if r.buscar(cuerpo)]

    criticas = tuple(r.etiqueta for r in coincidencias if r.severidad == CRITICA)
    altas = tuple(r.etiqueta for r in coincidencias if r.severidad == ALTA)
    medias = tuple(r.etiqueta for r in coincidencias if r.severidad == MEDIA)
    ids = tuple(r.id for r in coincidencias)

    # --- 1b. Las compuertas y el sweet spot (Fase 22) ---
    # Se calculan ANTES del score porque las dos cosas leen el mismo
    # texto que las reglas y porque el score necesita su penalizacion y
    # su techo. No tocan `matched_rules`, que sigue siendo exclusivo de
    # REGLAS.
    gates = compuertas(cuerpo, ctx)
    sweet = sweet_spot(cuerpo, ctx)

    # --- 2. Score ---
    if not cuerpo:
        score = 0
    else:
        score = 100
        bonus = 0
        for r in coincidencias:
            peso = r.peso or _PESOS.get(r.severidad, 0)
            if r.severidad == POSITIVA:
                bonus += peso
            else:
                score += peso
        # Senales que no estan en el texto sino en los metadatos.
        if _agencia_civil(ctx.agencia):
            bonus += BONUS_AGENCIA_CIVIL
        if ctx.set_aside and not criticas and not _falso_set_aside(coincidencias):
            bonus += BONUS_SET_ASIDE
        if _unidad_simple(ctx.unidad):
            bonus += BONUS_UNIDAD_SIMPLE
        if ctx.margen_neto is not None:
            try:
                if float(ctx.margen_neto) >= 100 * float(
                        getattr(config, "MARGEN_NETO_MIN", 0.12)):
                    bonus += BONUS_MARGEN_SANO
            except (TypeError, ValueError):
                pass
        if ctx.historial_favorable:
            bonus += BONUS_HISTORIAL
        score += min(bonus, TOPE_BONUS)
        # --- Fase 21: la capa COTS ---
        # Va despues del techo clasico y con el suyo propio, para que un
        # aviso bueno no se coma estas senales (ver TOPE_BONUS_COTS). El
        # clamp de 0..100 de abajo sigue mandando: esta capa no puede
        # empujar el score ni por encima de 100 ni por debajo de 0.
        cots = puntuacion_cots(cuerpo, ctx)
        score += cots["bonus"] + cots["penalizacion"]
        # --- Fase 22: sweet spot, SOLO con el switch puesto ---
        # Por defecto no entra en `score` (ver sweet_spot): `score` esta
        # fijado por la suite en valores concretos y meterle un bonus
        # nuevo aqui haria fallar la Fase 10 y la 21 para redefinir un
        # contrato. SWEET_SPOT_EN_SCORE lo pliega para quien quiera un
        # criterio unico.
        if (getattr(config, "SWEET_SPOT_EN_SCORE", False)
                and sweet["puntos"] >= max(
                    0, int(getattr(config, "SWEET_SPOT_MINIMO", 70)))):
            score += int(getattr(config, "SWEET_SPOT_BONUS", 10))
        # --- Fase 22: la penalizacion de las compuertas ---
        score += int(gates.get("penalizacion") or 0)
        if _mora_tiempo(dias):
            score += PENALIZACION_CIERRA_PRONTO
        if _fuera_del_foco(ctx.monto):
            score += PENALIZACION_FUERA_DEL_FOCO
        score = max(0, min(100, score))
        # Los TECHOS de las compuertas van DESPUES del clamp, no antes:
        # un techo de 92 o de 69 solo tiene sentido sobre el numero ya
        # normalizado, y de paso queda garantizado que una compuerta no
        # puede convivir jamas con un 100/100.
        if gates.get("tope_score") is not None:
            try:
                score = min(score, max(0, int(gates["tope_score"])))
            except (TypeError, ValueError):
                pass

    # --- 3. Veredicto ---
    avisos: list[str] = []
    if _mora_tiempo(dias):
        avisos.append(
            f"Cierre en {dias} días (menos de "
            f"{int(getattr(config, 'DIAS_MIN_CIERRE', 5))}): no da tiempo "
            "a verificar stock, empaque y envío.")
    if _fuera_del_foco(ctx.monto):
        try:
            tope = float(getattr(config, "MONTO_SIMPLIFICADO_USD", 250000.0))
            avisos.append(
                f"Monto de {ctx.monto:,.0f} USD por encima del foco de "
                f"compra simplificada ({tope:,.0f} USD).")
        except (TypeError, ValueError):
            pass

    umbral = int(getattr(config, "SCORE_CANDIDATO_MIN", 70))
    disq = tuple(gates.get("disqualifiers") or ())

    if criticas:
        verdict = AUTO_REJECT
        score = 0
    elif not cuerpo:
        verdict = HIGH_FRICTION_REVIEW
        score = 0
        avisos.insert(0, "Sin texto que evaluar (descripción y pliego vacíos).")
    elif disq:
        # Fase 22: compuerta cerrada -> NEEDS_DIFF / REJECT, nunca
        # RFQ_READY. El modo solo se aplica a TURNKEY_TRAP, que es el
        # unico caso donde el operador puede querer un cierre a pelo;
        # un conflicto de cantidad o una enmienda son dudas y las dudas
        # se revisan, no se rechazan.
        rechazar = (any(str(x).startswith("TURNKEY_TRAP")
                        for x in disq)
                    and str(getattr(config, "TURNKEY_TRAP_MODO", "review")
                            or "review").strip().lower() == "reject")
        verdict = AUTO_REJECT if rechazar else HIGH_FRICTION_REVIEW
        score = min(score, max(0, umbral - 1))
    elif altas:
        verdict = HIGH_FRICTION_REVIEW
        score = min(score, max(0, umbral - 1))
    elif score >= umbral:
        verdict = CANDIDATE_RFQ
    else:
        verdict = HIGH_FRICTION_REVIEW

    # --- 4. Hechos para el resumen ---
    hallazgos = (
        f"Qué se pide: {_pedido(cuerpo, ctx)}",
        f"Exigencia técnica/documental: {_exigencia(len(criticas), len(altas), len(medias))}",
        f"Plazos: cierre en {dias} días; {_plazo_entrega(cuerpo)}"
        if dias is not None
        else f"Plazos: fecha de cierre no legible; {_plazo_entrega(cuerpo)}",
        _enmiendas(cuerpo).capitalize(),
        f"Veredicto: {ETIQUETAS[verdict]} ({score}/100)",
    )

    habilitado = verdict == CANDIDATE_RFQ
    # El motivo, en el MISMO orden de antes: habilitado -> rechazo ->
    # sin texto -> friccion alta. La rama de compuerta se inserta entre
    # el rechazo y el resto, de modo que un aviso SIN compuertas sigue
    # recibiendo exactamente el mismo texto de siempre.
    if habilitado:
        motivo = ("Candidato a RFQ: fricción baja y score por encima "
                  "del umbral.")
    elif not cuerpo:
        motivo = ("Sin texto no se habilita el RFQ: todavía no hay nada "
                  "que evaluar.")
    elif criticas or verdict == AUTO_REJECT:
        motivo = ("Rechazo automático: requisitos que un intermediario "
                  "sin planta propia no puede satisfacer.")
    elif disq:
        motivo = ("Compuerta cerrada ("
                  + ", ".join(str(x).split(":")[0] for x in disq)
                  + "): revisar el expediente antes de sugerir RFQ.")
    else:
        motivo = "Fricción alta: revisión manual antes de redactar el RFQ."

    # La confianza se calcula al final, cuando ya se sabe todo lo demas.
    confianza = _confianza(cuerpo, gates, sweet["puntos"], ctx,
                           len(criticas), len(altas))

    return Diagnostico(
        verdict=verdict,
        score=score,
        days_to_deadline=dias,
        matched_rules=ids,
        key_findings=hallazgos,
        viability_summary=_resumen(cuerpo, ctx, verdict, dias,
                                   criticas, altas, medias),
        criticas=criticas,
        altas=altas,
        avisos=tuple(avisos),
        rfq_habilitado=habilitado,
        motivo_rfq=motivo,
        # --- Fase 22: los cuatro campos nuevos ---
        disqualifiers=disq,
        warnings=tuple(gates.get("warnings") or ()),
        confidence=confianza,
        sweet_spot=int(sweet["puntos"]),
    )


def _falso_set_aside(coincidencias: list[Regla]) -> bool:
    """El set-aside ya no vale si el pliego dice que se disuelve."""
    return any(r.id == "set_aside_disuelto" for r in coincidencias)


def _resumen(texto: str, ctx: Contexto, verdict: str,
             dias: int | None, criticas: tuple, altas: tuple,
             medias: tuple) -> str:
    """
    El analisis de viabilidad en tres frases: que se pide, que exige el
    pliego y que significa eso para un intermediario sin planta propia.

    Se arma aqui con hechos extraidos, no con un modelo: una conclusion
    que no se puede reproducir tampoco se puede testear, y este bloque es
    el primero que lee el usuario.
    """
    piezas: list[str] = []

    pedido = _pedido(texto, ctx)
    piezas.append(f"Piden {pedido}." if not pedido.startswith("sin ")
                  else "El texto no deja ver que se pide.")

    if verdict == AUTO_REJECT:
        piezas.append(
            "El pliego exige "
            + ", ".join(list(criticas)[:3])
            + (f" y {len(criticas) - 3} más" if len(criticas) > 3 else "")
            + ": requisitos de calificación e inspección que no se "
              "satisfacen comprando y revendiendo.")
        piezas.append("Veredicto: no es para un intermediario sin planta "
                      "propia; RFQ bloqueado.")
    elif verdict == HIGH_FRICTION_REVIEW:
        if not texto:
            piezas.append("No hay descripción ni pliego que leer, así que "
                          "no se puede juzgar la fricción.")
            piezas.append("Veredicto: revisión manual antes de ofertar; "
                          "RFQ en pausa.")
        else:
            lista = list(altas) or list(medias)
            piezas.append(
                "El pliego añade " + (", ".join(lista[:3])
                                      if lista else "condiciones que estorban")
                + (f" y {len(lista) - 3} más" if len(lista) > 3 else "")
                + ": se puede tramitar, pero exige canal, documentación o "
                  "inspección.")
            piezas.append("Veredicto: viable solo tras revisión manual; el "
                          "RFQ queda en pausa.")
    else:
        piezas.append("No aparecen requisitos de calificación, inspección ni "
                      "canal autorizado.")
        piezas.append("Veredicto: compra comercial que un intermediario sin "
                      "planta propia puede llevar; RFQ habilitado.")

    cola: list[str] = []
    if dias is not None:
        cola.append(f"Cierre en {dias} días")
    ent = _plazo_entrega(texto)
    if not ent.endswith("no consta"):
        cola.append(ent)
    enm = _enmiendas(texto)
    if not enm.startswith("enmiendas: ninguna"):
        cola.append(enm)
    if cola:
        piezas.append("; ".join(cola) + ".")

    return " ".join(piezas)


def evaluar_pegado(pegado: str, contexto: Contexto | None = None) -> Diagnostico:
    """
    Entrada interna para bloques largos de especificaciones PEGADOS a mano.

    Esta es la funcion que expone el motor a quien tenga texto suelto (un
    pliego copiado del portal, un correo del comprador, un CDRL) sin
    pasar por SAM.gov: normaliza el trozo y lo juzga igual que a cualquier
    otro aviso, con el MISMO motor y las MISMAS reglas.

        friction_engine.evaluar_pegado(texto_pegado_de_correo)

    Solo normaliza; no descarga, no cachea y no envia nada. El pliego se
    limpia en pliego.texto_pegado para que aqui no haya dos versiones de
    "como se limpia un texto".
    """
    try:
        import pliego
        bruto = pliego.texto_pegado(pegado)
    except Exception:
        bruto = str(pegado or "")
    return evaluar(bruto, contexto)


def rfq_permitido(a: dict) -> tuple[bool, str]:
    """
    (puede salir el bloque de RFQ?, motivo).

    Es EL gate de la Fase 9 y vive aqui y no en Telegram, para que la
    ficha, el registro y cualquier otro consumidor decidan lo mismo.

    Cuatro casos, y los cuatro son decisiones, no accidentes:

    1. `rfq_aprobado_manual` -> si. Aprobacion explicita, manda sobre el
       resto: quien revisa el expediente a mano sabe algo que el motor no.
    2. config.RFQ_APROBAR_TODO -> si. La misma aprobacion, a escala de
       despliegue, para cuando el operador quiera el RFQ siempre.
    3. Sin clave `diagnostico` -> si. "No se juzga lo que no se pudo
       evaluar": un analisis anterior a la Fase 9 (o uno que fallo) no
       puede quedar sin RFQ por un dato que nunca se calculo. Si se
       bloqueara aqui, todas las fichas antiguas y todos los tests de la
       Fase 5 se romperian por una ausencia, que es justo lo contrario
       de un juicio.
    4. Con diagnostico -> solo CANDIDATE_RFQ.
    """
    if not isinstance(a, dict):
        return True, "no es un analisis"
    if a.get("rfq_aprobado_manual"):
        return True, "aprobacion manual del operador"
    if getattr(config, "RFQ_APROBAR_TODO", False):
        return True, "aprobacion global (RFQ_APROBAR_TODO)"
    bruto = a.get("diagnostico")
    d = bruto if isinstance(bruto, Diagnostico) else Diagnostico.desde_dict(
        bruto if isinstance(bruto, dict) else {})
    if d is None:
        return True, "sin diagnostico de friccion"
    if d.verdict == CANDIDATE_RFQ:
        return True, "candidato a RFQ"
    return False, d.motivo_rfq or ETIQUETAS[d.verdict]
