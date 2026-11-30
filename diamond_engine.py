# -*- coding: utf-8 -*-
"""
diamond_engine.py - La licitacion que SI merece la pena.

QUE ES Y QUE NO ES, porque lo segundo importa mas que lo primero:

    NO es un segundo scoring. No toca friction_engine, no corrige un
    verdict, no sube ni baja un score, y no puede salvar a un aviso que
    el motor de friccion haya rechazado: un AUTO_REJECT nunca llega a
    notificarse, y por mucho diamante que sea ahi no se le ve. El diamante
    solo puede anadir una cabecera encima de una ficha que ya iba a salir.

    ES un filtro de OPORTUNIDAD por encima del filtro de RIESGO. Mientras
    friction_engine pregunta "que tan peligroso es atravesar este pliego",
    aqui se pregunta "que tan rentable y simple es vendelo": COTS, precio
    agil, categoria comercial y, sobre todo, que las dos cifras cuadren.

LAS EXCLUSIONES VAN ANTES QUE LOS REQUISITOS, y no es un capricho de
orden: si un aviso trae "MIL-STD-2073" en un PDF, da igual que venga con
LPTA, con COTS y con un presupuesto de un millon. Esa clausula sola lo
descalifica, y comprobarla primero ahorra el juicio de los demas.

Y AQUI ES DONDE MANDA EL PDF: el "resumen inicial" del aviso -lo que
sale en la ficha- rara vez menciona "Technical Data Package" o "First
Article Test"; esa frase vive en el anexo, 40.000 caracteres mas abajo.
Por eso el barrido de exclusiones lee `pdf_excerpt`, que es justamente
lo que la Fase 12 pasa de pliego.py antes de evaluar.

Nunca importa red, ni Telegram, ni el analizador: solo `re`, `config` y
`filters`. Mismo contrato de aislamiento que friction_engine.

    evaluate_diamond(opportunity, pliego_data) -> dict

Devuelve SIEMPRE la misma forma, vaya lo que pase: un exception dentro
de aqui se traga en el llamador, pero la funcion en si no lanza.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import config

__all__ = ["evaluate_diamond"]

# Donde se descarto. "exclusion" = ya no hace falta mirar nada mas.
# "requisitos" = paso todas las exclusiones y no llego al nucleo duro.
# "" = es diamante.
DESCARTADO_EXCLUSION = "exclusion"
DESCARTADO_REQUISITOS = "requisitos"


# ---------------------------------------------------------------------------
# 1) EXCLUSIONES INMEDIATAS
# ---------------------------------------------------------------------------
# Tipos de aviso que no son una compra de producto: son fases previas o
# vehiculos. "Sources Sought" es una consulta de mercado, "Presolicitation"
# ni siquiera tiene precio todavia, y IDIQ/BPA son el contenedor, no el
# pedido: el dinero llega despues, por ordenes, y contra esa promesa no se
# cotiza.
#
# Se mira en tipo Y en titulo, porque SAM.gov clasifica mal: un aviso de
# Sources Sought a menudo viene como "Solicitation" y solo el titulo lo
# dice.
EXCLUSIONES_TIPO = (
    ("idiq", "IDIQ: es un contenedor, no un pedido concreto",
     r"\bIDIQ\b"),
    ("bpa", "BPA: acuerdo marco, el pedido llega despues por ordenes",
     r"\bBPA\b"),
    ("sources_sought", "Sources Sought: consulta de mercado, no compra",
     r"\bSources\s+Sought\b"),
    ("presolicitation", "Presolicitation: aun no hay precio ni pliego",
     r"\bPresolicitation\b"),
    ("special_notice", "Special Notice: anuncio administrativo, no compra",
     r"\bSpecial\s+Notice\b"),
)

# Oficinas cuyo catalogo es pieza militar de alto expediente. No es un
# juicio sobre la agencia: es que NAVSUP WSS y DLA Aviation compran
# repuestos de sistemas que arrastran calificacion, TDP y aprobacion de
# fuente, y eso no es un negocio de caja rapida.
EXCLUSIONES_AGENCIA = (
    ("navsup_wss", "NAVSUP Weapon Systems Support: piezas de sistema militar",
     r"NAVSUP\s+Weapon\s+Systems\s+Support"),
    ("dla_aviation", "DLA Aviation: logistica de repuesto aeronautico",
     r"DLA\s+Aviation"),
)

# El corazon del descarte. Estas son las clausulas que convierten un
# "parecia comercial" en un expediente de doce meses, y estan casi todas
# DENTRO de un PDF adjunto.
#
# Los limites de palabra no son cosmeticos: sin ellos "TDP" coincidiria
# dentro de cualquier subcadena de tres letras, y "QPL" dentro de "QPLEX".
EXCLUSIONES_TEXTO = (
    ("mil_std_2073", "MIL-STD-2073: embalaje militar con requisitos de ensayo",
     r"\bMIL[\s-]*STD[\s-]*2073\b"),
    ("tdp", "Technical Data Package: el paquete de datos de un sistema",
     r"\b(?:Technical\s+Data\s+Package|TDP)\b"),
    ("first_article", "First Article: ensayo de primera pieza",
     r"\bFirst\s+Article\b"),
    ("source_approval", "Source Approval: aprobacion de fuente ante DLA",
     r"\bSource\s+Approval\b"),
    ("qpl_qml", "QPL/QML: lista de productos o fabricantes cualificados",
     r"\b(?:QPL|QML)\b"),
    ("subsafe", "SUBSAFE: clasificacion de seguridad de buques",
     r"\bSUBSAFE\b"),
    ("itar", "ITAR: control de transferencia a defensa, exportacion cerrada",
     r"\bITAR\b"),
)

# PSC 1005 = artilleria de boca; PSC 1305 = municion hasta 50 mm;
# NAICS 332994 = fabricacion de municion de armas cortas. Comprar y
# revender eso exige licencia de fabricante de defensa, no una empresa
# de suministro comercial.
PSC_ARMAMENTO = ("1005", "1305")
NAICS_ARMAMENTO = ("332994",)

# Tecnicas de entrega que el enunciado pide descartar. OJO con "Trade-off":
# se descarta SOLO si ademas habla de evaluacion tecnica, porque "trade-off"
# suelta en clausulas de procedimiento que no tienen nada que ver con que
# lo tecnico pese mas que el precio. Un `in "trade-off"` a secas seria el
# falso positivo mas grande de todo el modulo.
EXCLUSIONES_PROPUESTA = (
    ("volumen", "Propuesta multivolumen: entrega separada por volumenes",
     r"\bVolume\s+(?:I{1,3}|IV|1|2|3|4)\b"),
    ("technical_proposal", "Technical Proposal: evaluacion tecnica escrita",
     r"\bTechnical\s+Proposal\b"),
    ("past_performance", "Past Performance questionnaire: cuestionario previo",
     r"\bPast\s+Performance\s+questionnaire\b"),
)
RE_EVALUACION_TECNICA = re.compile(
    r"\b(?:technical\s+evaluation|best\s+value|most\s+advantageous|"
    r"trade[\s-]?off\s+basis)\b", re.I)
RE_TRADE_OFF = re.compile(r"\btrade[\s-]?off\b", re.I)


# ---------------------------------------------------------------------------
# 2) REQUISITOS POSITIVOS: EL NUCLEO DURO (todos a la vez)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Senal:
    """Una senal positiva. `id` identifica, `motivo` es lo que se dice al usuario."""
    id: str
    motivo: str
    patron: re.Pattern


COTS = (
    Senal("brand_name", "Brand Name or Equal: producto de catalogo conocido",
          re.compile(r"\bBrand\s+Name\s+or\s+Equal\b", re.I)),
    Senal("salient", "Salient Characteristics: el producto se describe por "
                     "caracteristicas comerciales",
          re.compile(r"\bSalient\s+Characteristics\b", re.I)),
    Senal("commercial_item", "Commercial Item segun FAR 12: compra comercial "
                            "expresa",
          re.compile(r"\bCommercial\s+Item\b", re.I)),
    Senal("far_12", "FAR Part 12: adquisicion comercial (precio de catalogo)",
          re.compile(r"\bFAR\s*(?:Part\s*)?12\b", re.I)),
    Senal("far_13", "FAR Part 13: adquisicion simplificada",
          re.compile(r"\bFAR\s*(?:Part\s*)?13\b", re.I)),
    Senal("lote_comercial", "Lote claro de producto comercial, sin "
                           "ingenieria a medida",
          re.compile(r"\b(?:commercially\s+available|catalog(?:ue)?\s+item|"
                     r"off[\s-]the[\s-]shelf|COTS)\b", re.I)),
)

PRECIO_AGIL = (
    Senal("lpta", "LPTA: el precio bajo gana si la oferta es aceptable",
          re.compile(r"\b(?:LPTA|Lowest\s+Price\s+Technically\s+Acceptable)\b",
                     re.I)),
    Senal("price_only", "Price only: la decision es de precio",
          re.compile(r"\bPrice\s+only\b", re.I)),
    Senal("simplified", "Simplified Acquisition: procedimiento corto",
          re.compile(r"\bSimplified\s+Acquisition\b", re.I)),
)

# Categoria comercial valida, por PSC o por palabra. Los PSC son la via
# fiable: SAM.gov los pone siempre y no dependen de que el comprador
# redacte bien la descripcion. Las palabras cubren los avisos donde el
# codigo viene vacio o es un "combo" de servicio.
CATEGORIAS = (
    ("tecnologia", "tecnologia / IT",
     (r"\b(?:7010|7021|7025|7030|7050|7061|7027)\b",
      r"\b(?:software|laptop|notebook|desktop\s+comput|server|network(?:ing)?|"
      r"switch|router|hardware|information\s+technology|"
      r"computer\s+peripheral)\b")),
    ("maquinaria", "maquinaria / vehiculos / agro",
     (r"\b(?:2610|2910|2920|3439|4210|7810|7830|7850|2915)\b",
      r"\b(?:tractor|forklift|truck|vehicle|engine|mower|agricultur|"
      r"construction\s+equipment|loader|excavator)\b")),
    ("energia", "energia / bombas / HVAC",
     (r"\b(?:4010|4110|4120|4210|4310|4820)\b",
      r"\b(?:hvac|chiller|boiler|pump|compressor|transformer|generatore?r|"
      r"air\s+condition|ventilation|fuel|solar)\b")),
    ("herramientas", "herramientas / equipamiento comercial",
     (r"\b(?:5120|5130|5180|5210|5220)\b",
      r"\b(?:hand\s+tool|power\s+tool|drill|wrench|socket|cutting\s+tool|"
      r"commercial\s+equipment|workbench)\b")),
)

# Senales BONUS. Se puntuan pero su ausencia NO descarta, y la decision
# esta tomada y documentada: la mayoria de los avisos de SAM no escribe
# "CONUS" ni "commercial packaging" en una compra que si lo es, y exigirlo
# habria convertido el filtro en un buscador de frases exactas.
BONOS = (
    ("empaque", "empaque comercial estandar",
     re.compile(r"\b(?:commercial\s+packaging|commercial\s+packing|"
                r"standard\s+packing|standard\s+commercial\s+packing|"
                r"packaged\s+for\s+commercial)\b", re.I)),
    ("conus", "entrega en CONUS",
     re.compile(r"\b(?:CONUS|Continental\s+United\s+States|"
                r"FOB\s+Destination)\b", re.I)),
)


# ---------------------------------------------------------------------------
# Utilidades puras
# ---------------------------------------------------------------------------
def _txt(v) -> str:
    return " ".join(str(v or "").split())


def _leer_set_aside(opp: dict) -> str:
    """
    El set-aside del aviso. Claves que lee filters.CAMPOS_SET_ASIDE.

    Se lee aqui en vez de llamar a `filters.set_aside_permitido` y tirar su
    booleano a la basura: esa funcion responde OTRA pregunta ("puede LAMB
    presentarse"), y de paso devuelve True para Unrestricted y para N/A,
    que para un diamante son exactamente el NO.
    """
    if not isinstance(opp, dict):
        return ""
    for campo in ("typeOfSetAside", "setAside", "set_aside"):
        s = _txt(opp.get(campo))
        if s:
            return s.upper()
    return ""


def _es_set_aside_pequena_empresa(valor: str) -> bool:
    """
    ¿Este valor es, positivamente, una reserva de pequena empresa?

    Coincidencia POSITIVA, no negativa: lo que no se reconoce como programa
    de pequena empresa NO es reserva, y un diamante exige reserva. Con una
    comprobacion negativa ("no es Unrestricted"), cualquier cadena rara que
    SAM.gov empiece a mandar mañana entraria por la ventana.
    """
    plano = re.sub(r"[^A-Z0-9]+", " ", valor.upper())
    plano = " ".join(plano.split())
    if not plano:
        return False
    return any(
        token in plano
        for token in (
            "SMALL BUSINESS", "TOTAL SMALL BUSINESS", "PARTIAL SMALL BUSINESS",
            "8 A", "HUBZONE", "HUB ZONE", "WOSB", "EDWOSB", "SDVOSB", "VOSB",
            "WOMEN OWNED", "SERVICE DISABLED", "SBA",
        )
    )


def _moneda(v) -> float | None:
    """Un numero de dinero de lo que venga. None si no hay: nada de inventar."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        m = re.search(r"\d[\d,]*(?:\.\d+)?", v)
        if not m:
            return None
        try:
            return float(m.group(0).replace(",", ""))
        except ValueError:
            return None
    return None


def _cifras(opportunity: dict, pliego_data: dict) -> tuple[float | None,
                                                           float | None]:
    """
    (presupuesto, ganancia neta), en USD.

    El presupuesto puede venir del aviso o del paquete. La ganancia NO
    viene nunca en el aviso: se deriva de presupuesto x margen neto, que
    es el dato que ya trae el analisis. Si falta alguno de los dos, no
    hay cifra, y sin cifra no se puede afirmar que pasa el umbral.
    """
    presupuesto = _moneda((pliego_data or {}).get("presupuesto_usd"))
    if presupuesto is None:
        presupuesto = _moneda((opportunity or {}).get("value"))
    if presupuesto is None:
        presupuesto = _moneda((opportunity or {}).get("estimatedAmount"))

    ganancia = _moneda((pliego_data or {}).get("ganancia_neta_usd"))
    if ganancia is None:
        margen = _moneda((pliego_data or {}).get("margen_neto"))
        if margen is not None and presupuesto is not None:
            ganancia = presupuesto * margen / 100.0
    return presupuesto, ganancia


def _bloques_texto(opportunity: dict, pliego_data: dict) -> tuple[str, str]:
    """
    (titulo+descripcion, extracto del PDF).

    Se mantienen SEPARADOS a proposito. El primer bloque es lo que el
    comprador quiso decir; el segundo es lo que el comprador anexo. Un
    diamante se descarta por lo que hay en el segundo aunque el primero
    cuente una historia perfectamente limpia, y si se funden en una sola
    cadena el extracto se come el tope y la clausula se pierde.
    """
    opp = opportunity or {}
    datos = pliego_data or {}
    cabeza = "\n".join(p for p in (
        _txt(opp.get("title")),
        _txt(datos.get("descripcion")),
        _txt(datos.get("full_text_head")),
    ) if p)
    pdf = "\n".join(p for p in (
        _txt(datos.get("pdf_excerpt")),
        _txt(datos.get("pdf_corpus")),
    ) if p)
    return cabeza, pdf


# ---------------------------------------------------------------------------
# El juicio
# ---------------------------------------------------------------------------
@dataclass
class _Resultado:
    is_diamond: bool = False
    motivo: str = ""
    exclusiones: list[str] = field(default_factory=list)
    razones: list[str] = field(default_factory=list)
    bonos: list[str] = field(default_factory=list)
    descartado_en: str = ""

    def a_dict(self) -> dict:
        return {
            "is_diamond": bool(self.is_diamond),
            "motivo": str(self.motivo),
            "exclusiones": list(self.exclusiones),
            "razones": list(self.razones),
            "bonos": list(self.bonos),
            "descartado_en": str(self.descartado_en),
        }


def _excluir(r: _Resultado, motivo: str) -> None:
    r.exclusiones.append(motivo)
    if not r.motivo:
        r.motivo = motivo
        r.descartado_en = DESCARTADO_EXCLUSION


def evaluate_diamond(opportunity: dict, pliego_data: dict) -> dict:
    """
    ¿Es esta la licitacion diamante? `is_diamond` + el por que, siempre.

    Orden, y el orden es la decision:

        1. exclusiones inmediatas (tipo, agencia, armamento, texto/PDF,
           propuesta multivolumen)  -> si alguna cuadra, se corta AQUI
        2. set-aside de pequena empresa exigido
        3. nucleo duro CONJUNTO: COTS + precio agil + categoria comercial
           + presupuesto >= DIAMANTE_PRESUPUESTO_MIN
           + ganancia >= DIAMANTE_GANANCIA_MIN
        4. empaque/CONUS como BONUS: puntuan, no descartan

    NUNCA lanza. Un dict que no es dict, un None en cualquier sitio o una
    cadena donde deberia haber un numero se traga y se devuelve un no
    diamante con motivo, porque una excepcion aqui llegaria hasta la
    notificacion y tumbaria un barrido entero por un dato mal formado.
    """
    r = _Resultado()
    try:
        opp = opportunity if isinstance(opportunity, dict) else {}
        datos = pliego_data if isinstance(pliego_data, dict) else {}

        cabeza, pdf = _bloques_texto(opp, datos)
        cuerpo = (cabeza + "\n" + pdf).lower()
        # El cuerpo en su forma original tambien: los codigos PSC y NAICS
        # se comparan enteros y no en minusculas sueltas.
        bruto = cabeza + "\n" + pdf
        # Y la parte administrativa del aviso, que es donde viven los
        # codigos y la oficina.
        admin = "\n".join(p for p in (
            _txt(opp.get("noticeType")),
            _txt(opp.get("type")),
            _txt(opp.get("fullParentPathName")),
            _txt(opp.get("psc")),
            _txt(opp.get("productOrServiceCode")),
            _txt(opp.get("naicsCode")),
        ) if p)

        # --- 1a) tipo de aviso ---
        tipo = "\n".join(p for p in (
            _txt(opp.get("noticeType")),
            _txt(opp.get("type")),
        ) if p)
        for _id, motivo, patron in EXCLUSIONES_TIPO:
            rx = re.compile(patron, re.I)
            if rx.search(tipo) or rx.search(cabeza):
                _excluir(r, motivo)
                return r.a_dict()

        # --- 1b) oficina ---
        agencia = _txt(opp.get("fullParentPathName"))
        for _id, motivo, patron in EXCLUSIONES_AGENCIA:
            if re.search(patron, agencia, re.I):
                _excluir(r, motivo)
                return r.a_dict()

        # --- 1c) armamento, por codigo, ANTES del texto ---
        psc = {_txt(opp.get("productOrServiceCode")),
               _txt(opp.get("psc"))} - {""}
        naics = {_txt(opp.get("naicsCode"))} - {""}
        if psc & set(PSC_ARMAMENTO) or naics & set(NAICS_ARMAMENTO):
            _excluir(r, "Codigo de armamento o municion "
                        "(PSC %s / NAICS %s)" % (
                            ", ".join(sorted(psc & set(PSC_ARMAMENTO))) or "-",
                            ", ".join(sorted(naics & set(NAICS_ARMAMENTO)))
                            or "-"))
            return r.a_dict()

        # --- 1d) clausulas de complejidad, EN EL PDF TAMBIEN ---
        # Este es el bloque que el PDF decide: busca en cabeza (que trae
        # full_text_head) Y en el extracto del PDF por separado.
        for _id, motivo, patron in EXCLUSIONES_TEXTO:
            rx = re.compile(patron, re.I)
            if rx.search(cabeza) or rx.search(pdf):
                _excluir(r, motivo)
                return r.a_dict()

        # --- 1e) propuesta multivolumen / evaluacion tecnica ---
        for _id, motivo, patron in EXCLUSIONES_PROPUESTA:
            if re.search(patron, cuerpo, re.I):
                _excluir(r, motivo)
                return r.a_dict()
        if RE_TRADE_OFF.search(cabeza) or RE_TRADE_OFF.search(pdf):
            if RE_EVALUACION_TECNICA.search(bruto):
                _excluir(r, "Trade-off donde lo tecnico pesa mas que el "
                            "precio: evaluacion tecnica exigida")
                return r.a_dict()

        # --- 2) set-aside de pequena empresa: OBLIGATORIO ---
        valor_sa = _leer_set_aside(opp)
        if not _es_set_aside_pequena_empresa(valor_sa):
            _excluir(r, "Sin reserva de pequena empresa (set-aside: %s)" %
                        (valor_sa or "sin declarar"))
            return r.a_dict()
        r.razones.append("Reserva de pequena empresa: %s" %
                         _txt(valor_sa).title())

        # --- 3) el nucleo duro, CONJUNTO ---
        #
        # OJO con lo que se hace con `r.razones` en los cortes: NO se
        # vacia. Las senales que si cuadraron se quedan, porque "llego
        # hasta aqui, falto solo el presupuesto" es diagnostico y "falto
        # todo" no lo es. Y quien consume el resultado solo las lee si
        # `is_diamond` es True, asi que conservarlas no puede liar la
        # alerta.
        if not any(s.patron.search(bruto) for s in COTS):
            r.motivo = "Sin senal COTS: no es claramente producto comercial"
            r.descartado_en = DESCARTADO_REQUISITOS
            return r.a_dict()
        r.razones.extend(s.motivo for s in COTS if s.patron.search(bruto))

        if not any(s.patron.search(bruto) for s in PRECIO_AGIL):
            r.motivo = ("Sin criterio de precio agil (LPTA / Simplified "
                        "Acquisition): habria que evaluar tecnicamente")
            r.descartado_en = DESCARTADO_REQUISITOS
            return r.a_dict()
        r.razones.extend(s.motivo for s in PRECIO_AGIL
                         if s.patron.search(bruto))

        hay_categoria = False
        for _id, etiqueta, patrones in CATEGORIAS:
            if any(re.search(p, bruto, re.I) or re.search(p, admin, re.I)
                   for p in patrones):
                hay_categoria = True
                r.razones.append("Categoria comercial: %s" % etiqueta)
        if not hay_categoria:
            r.motivo = "Fuera de las categorias comerciales de LAMB"
            r.descartado_en = DESCARTADO_REQUISITOS
            return r.a_dict()

        # --- 3b) las dos cifras ---
        presupuesto, ganancia = _cifras(opp, datos)
        min_presu = float(getattr(config, "DIAMANTE_PRESUPUESTO_MIN", 25000))
        min_gan = float(getattr(config, "DIAMANTE_GANANCIA_MIN", 8000))

        if presupuesto is None or ganancia is None:
            # Falla CERRADA: si no se puede afirmar que las cifras cuadran,
            # no se afirma. Preferible dejar pasar un diamante por un dato
            # ausente que regalar un diamante con un presupuesto inventado.
            r.motivo = ("Sin cifras verificables: presupuesto %s, "
                        "ganancia %s" % (
                            "desconocido" if presupuesto is None else
                            "$%s" % round(presupuesto),
                            "no derivable" if ganancia is None else
                            "$%s" % round(ganancia)))
            r.descartado_en = DESCARTADO_REQUISITOS
            return r.a_dict()
        if presupuesto < min_presu:
            r.motivo = ("Presupuesto $%s por debajo del umbral de $%s" % (
                round(presupuesto), round(min_presu)))
            r.descartado_en = DESCARTADO_REQUISITOS
            return r.a_dict()
        if ganancia < min_gan:
            r.motivo = ("Ganancia neta estimada $%s por debajo del umbral "
                        "de $%s" % (round(ganancia), round(min_gan)))
            r.descartado_en = DESCARTADO_REQUISITOS
            return r.a_dict()
        r.razones.append("Presupuesto $%s · ganancia estimada $%s" % (
            round(presupuesto), round(ganancia)))

        # --- 4) bonus: puntuan, no descartan ---
        for _id, etiqueta, rx in BONOS:
            if rx.search(bruto) or rx.search(cabeza):
                r.bonos.append(etiqueta)

        r.is_diamond = True
        r.motivo = ""
        r.descartado_en = ""
        return r.a_dict()

    except Exception as e:                      # pragma: no cover
        # Un modulo de extra no puede tumbar el barrido. Se devuelve el no
        # diamante con el motivo, y el resto del analisis sigue igual.
        return {
            "is_diamond": False,
            "motivo": "diamond_engine no pudo evaluar: %s" % type(e).__name__,
            "exclusiones": [],
            "razones": [],
            "bonos": [],
            "descartado_en": DESCARTADO_REQUISITOS,
        }
