# -*- coding: utf-8 -*-
"""
pliego.py - El pliego largo: bajarlo, limpiarlo y pegarlo.

LA FASE 9 nacio de una constatacion: el motor que decide si una licitacion
merece la pena no puede juzgar 3.000 caracteres. La descripcion que lee el
prompt viene cortada en config.MAX_CHARS_DESCRIPCION, y las clausulas que
deciden el expediente (SUBSAFE, Nivel I, radiografia, "repair welding is
not permitted") estan casi siempre mas abajo, en el HTML del pliego o en
un adjunto .docx. Se juzgaba con el resumen y se fallaba con el pliego.

Este modulo tiene dos mitades y estan separadas a proposito:

    LIMPIEZA (pura, sin imports del repositorio ni de red)
        de_html_a_texto, de_docx_a_texto, de_archivo, normalizar,
        texto_pegado. Todo es texto -> texto y se prueba con datos
        puestos a mano, sin mock de nada.

    INGESTA (texto_largo, pdf_data, pliego_data)
        baja la descripcion COMPLETA de SAM.gov y la cachea en SQLite
        por noticeId + fecha de actualizacion, para no pagar dos veces
        la misma peticion al tope diario. `pliego_data` junta esa
        descripcion con el pliego y con los PDFs adjuntos en un paquete
        que lleva `pdf_excerpt` y `full_text_head`, que es lo que se
        evalua. Los imports de sam_api, de pdf_fetcher y de store son
        perezosos DENTRO de la funcion: el modulo entero sigue
        pudiendose importar sin red, que es lo que necesitan los tests y
        lo que permite que sam_api importe de aqui la limpieza sin crear
    un ciclo.

LAS TRES REGLAS DE LA LIMPIEZA, que son lo que hace distinto a este
codigo de un `re.sub(r"<[^>]+>", "", html)`:

  1. Los saltos de linea se GUARDAN. `<p>`, `<li>`, `<br>`, `<tr>` y los
     encabezados se convierten en saltos, no se tiran a la basura: la
     numeracion de clausulas, las viñetas de los CDRL y la narrativa de
     las enmiendas se pierden si no, y sin numeracion no se puede citar
     una clausula en una pregunta al comprador.
  2. Los espacios repetidos se normalizan UNA sola vez y SOLO en
     horizontal. Es lo que hace legible un HTML con el fuente pegado a
     120 columnas sin tocar nada mas.
  3. Los identificadores NO se rompen. `N0010426QFF16`, `MIL-STD-2073`,
     `DI-MISC-80678` y `ASTM-B505` tienen que salir enteros. El unico
     peligro real es el corte de linea de MITAD del token que trae el
     fuente HTML (`MIL-STD-` en una linea y `2073` en la siguiente), y
     ese se coser de vuelta antes de normalizar. Lo que NO se hace es
     juntar lineas sin mas, porque eso borra los parrafos y con ellos
     la estructura del pliego.
"""
from __future__ import annotations

import html as _html
import io
import logging
import os
import re
import zipfile
import xml.etree.ElementTree as ET

import config

log = logging.getLogger("kyomoto.pliego")

# Extensiones que son texto de verdad y se limpian con este modulo.
EXT_RICO = (".docx", ".htm", ".html")

# Tope de caracteres del pliego largo que se guardan y se analizan. 60k
# cubre un pliego tipico con creces; mas alla solo se consume memoria y
# cuota de prompt para informacion que no se va a leer.
MAX_CHARS = 60000


# ---------------------------------------------------------------------------
# Normalizacion
# ---------------------------------------------------------------------------
# Etiquetas que abren o cierran un bloque: su contenido va en su propia
# linea. Los `<li>` se tratan aparte para poder poner la viñeta.
_BLOQUES = (
    "p", "div", "ul", "ol", "table", "tr", "section", "article",
    "blockquote", "pre", "hr", "thead", "tbody", "tfoot", "caption",
    "dl", "dt", "dd", "h1", "h2", "h3", "h4", "h5", "h6",
    "header", "footer", "main", "aside", "form", "address",
)

# "MIL-STD-" \n "2073" -> hay que coserlo. El guion a mitad de linea es la
# unica forma en que un identificador se parte dentro de un fuente HTML;
# juntar lineas a ciegas en cambio borraria los parrafos, y eso si es
# destructivo.
_RE_COSTURA = re.compile(r"(?<=[\-–—/])[ \t]*\n[ \t]*")

_RE_ESPACIOS = re.compile(r"[^\S\n]{2,}")
_RE_SALTOS = re.compile(r"\n{3,}")


def normalizar(texto) -> str:
    """
    Espacios de la fuente sin tocar ni un identificador.

    Solo se juntan espacios HORIZONTALES repetidos: un espacio entre dos
    palabras pasa a ser uno, y `MIL-STD-2073` no lleva espacios, asi que
    lo que no se puede es, ademas, romper. Los saltos de linea se
    conservan y las lineas dobles se recortan a dos.
    """
    t = str(texto or "")
    if not t:
        return ""
    t = t.replace("\r\n", "\n").replace("\r", "\n")
    t = _RE_COSTURA.sub("", t)
    t = t.replace("\u00a0", " ").replace("\u200b", "").replace("\t", " ")
    t = _RE_ESPACIOS.sub(" ", t)
    t = "\n".join(l.rstrip() for l in t.split("\n"))
    t = _RE_SALTOS.sub("\n\n", t)
    return t.strip()


def de_html_a_texto(bruto) -> str:
    """
    HTML a texto plano conservando la estructura del pliego.

    El orden de las operaciones importa y esta pensado:

        1. script, style y comentarios -> SE VAN CON SU CONTENIDO, no se
           sustituyen por espacio: un <style> de 400 lineas metiendo
           selectores CSS en medio del pliego solo ensucia el prompt.
        2. <br> y etiquetas de lista -> salto con viñeta.
        3. etiquetas de bloque -> salto de linea. De aqui salen los
           parrafos y la numeracion de clausulas.
        4. cualquier otra etiqueta -> espacio.
        5. entidades HTML -> su caracter (`&nbsp;`, `&#8226;`, `&amp;`).
        6. normalizar, que es el paso que si cuida los identificadores.
    """
    t = str(bruto or "")
    if not t.strip():
        return ""
    # Solo actua si de verdad parece HTML: aplicado a texto plano, limpiar
    # etiquetas se comeria comparaciones como "temp < 40 y > 20".
    if not re.search(r"<!doctype[^>]*>|</?\s*[a-z][\w-]*\s*/?>", t,
                     re.IGNORECASE):
        return normalizar(t)

    t = re.sub(r"<(script|style|noscript|head)\b[^>]*>.*?</\1>", "\n",
               t, flags=re.IGNORECASE | re.DOTALL)
    t = re.sub(r"<!--.*?-->", "\n", t, flags=re.DOTALL)
    t = re.sub(r"<![^>]*>", "\n", t, flags=re.IGNORECASE)
    t = re.sub(r"<\s*br\s*/?\s*>", "\n", t, flags=re.IGNORECASE)
    t = re.sub(r"<\s*li\b[^>]*>", "\n- ", t, flags=re.IGNORECASE)
    for et in _BLOQUES:
        t = re.sub(rf"</\s*{et}\s*>", "\n", t, flags=re.IGNORECASE)
        t = re.sub(rf"<\s*{et}\b[^>]*>", "\n", t, flags=re.IGNORECASE)
    # El resto de etiquetas. Se exige que tras `<` venga una LETRA: si no,
    # una comparacion pegada al HTML (`temp < 40 y > 20`) se comeria el
    # trozo entero entre `<` y el siguiente `>`.
    t = re.sub(r"<\s*/?\s*[a-z][^>]*>", " ", t)
    t = _html.unescape(t)
    # Las viñetas salen con una linea en blanco en medio: entre </li> y
    # <li> el propio fuente HTML deja un salto, y a la lista eso le pone
    # un hueco por elemento. Se junta SOLO delante de un guion, que es el
    # unico caso en que la linea en blanco no aporta nada.
    t = re.sub(r"\n[ \t]*\n[ \t]*(?=[-•]\s)", "\n", t)
    return normalizar(t)


def de_docx_a_texto(bits) -> str:
    """
    El texto de un .docx, con la stdlib y sin python-docx.

    Un .docx es un zip con `word/document.xml` dentro. No se anade la
    libreria a requirements.txt a proposito: ya estuvo retirada, y
    `zipfile` + `xml.etree` son parte de la biblioteca estandar. Los
    `<w:p>` de los parrafos y los `<w:br>` de los saltos se traducen a
    salto de linea; los `<w:t>` son el texto.

    Devuelve "" con cualquier fichero que no sea un docx valido (zip
    truncado, formato heredado .doc, PDF con extension equivocada). Nunca
    lanza: quien llama decide si "" es un problema.
    """
    if not bits:
        return ""
    try:
        with zipfile.ZipFile(io.BytesIO(bits)) as z:
            xml = z.read("word/document.xml")
    except Exception:
        return ""
    try:
        raiz = ET.fromstring(xml)
    except Exception:
        return ""
    partes: list[str] = []
    # iter() recorre en pre-orden: el <w:p> se visita ANTES que sus hijos,
    # asi que el salto sale antes que el texto del parrafo, que es el
    # orden correcto.
    for nodo in raiz.iter():
        tag = nodo.tag.rsplit("}", 1)[-1].lower() if isinstance(nodo.tag, str) else ""
        if tag == "t" and nodo.text:
            partes.append(nodo.text)
        elif tag in ("br", "cr"):
            partes.append("\n")
        elif tag == "tab":
            partes.append(" ")
        elif tag == "p":
            partes.append("\n")
    return normalizar("".join(partes))


def _decodificar(bits: bytes) -> str:
    for enc in ("utf-8", "cp1252", "latin-1"):
        try:
            return bits.decode(enc)
        except UnicodeDecodeError:
            continue
    return bits.decode("utf-8", errors="replace")


def de_archivo(bits, nombre: str, tipo_mime: str = "") -> str:
    """
    Texto de un adjunto segun lo que sea por dentro, no por su extension.

    Los .docx se abren, los .html se limpian y todo lo demas se decodifica.
    El content-type se mira porque a veces el portal no pone extension al
    final de la URL y solo se sabe del tipo de la cabecera.
    """
    if not bits:
        return ""
    n = str(nombre or "").lower()
    ext = os.path.splitext(n.split("?")[0])[1]
    tipo = str(tipo_mime or "").lower()
    if ext == ".docx":
        return de_docx_a_texto(bits)
    if ext in (".htm", ".html") or "html" in tipo:
        return de_html_a_texto(_decodificar(bits))
    return _decodificar(bits)


_RE_PARECE_HTML = re.compile(
    r"<\s*(?:!doctype|html|head|body|p|div|br|li|ul|ol|table|tr|td|th|"
    r"h[1-6]|span|b|i|strong|em|font|center|pre)\b",
    re.IGNORECASE,
)


def texto_pegado(bruto) -> str:
    """
    La entrada interna para bloques largos de especificaciones PEGADOS.

    Un correo del comprador, el CDRL copiado del portal, el cuerpo de la
    enmienda 003: texto suelto que no viene de SAM.gov ni de un adjunto y
    que se quiere juzgar con las mismas reglas que cualquier aviso.

    Se adivina si es HTML por las etiquetas que trae (si lo es, se limpia
    igual que un pliego descargado; si no, solo se normaliza) para que la
    misma comparacion de "temp < 40" no acabe convertida en "temp 40".

        friction_engine.evaluar_pegado(pliego.texto_pegado(texto))
    """
    t = str(bruto or "")
    if not t.strip():
        return ""
    if _RE_PARECE_HTML.search(t):
        return de_html_a_texto(t)
    return normalizar(t)


# ---------------------------------------------------------------------------
# Ingesta: la descripcion COMPLETA, cacheada por noticeId + actualizacion.
# ---------------------------------------------------------------------------
def fecha_actualizacion(opp: dict | None) -> str:
    """
    La marca de actualizacion del aviso, en texto.

    Va en la clave del cache por un motivo concreto: una licitacion
    enmendada cambia de texto, y la descripcion cacheada de la semana
    pasada ya no describe el mismo pliego. Sin esta marca, el cache seria
    eterno y el analisis se haria sobre un pliego que el comprador ya
    retoco.
    """
    if not isinstance(opp, dict):
        return ""
    for clave in ("updateDate", "postedDate", "date", "lastModified"):
        v = opp.get(clave)
        if v:
            return str(v).strip()
    return ""


def texto_largo(notice_id, opp: dict | None = None) -> str:
    """
    La descripcion COMPLETA de SAM.gov, sin el corte de 3.000 caracteres.

    Cacheada en SQLite por (noticeId, fecha de actualizacion), asi que un
    aviso ya analizado no vuelve a costar una peticion del tope diario,
    y un aviso ENMENDADO si la cuesta (porque el texto es otro).

    Porque se baja aqui y no en el escaner: solo la baja quien la usa.
    El escaner analiza MAX_A_GEMINI avisos por barrido, y bajar el pliego
    largo de los 40 que mira multiplicaria el gasto de descripcion por
    dos. Bajado solo para el que se va a juzgar son 4 peticiones por
    barrido, todas cacheadas despues.

    NUNCA lanza y nunca aporta basura: si la lectura esta apagada
    (config.PLIEGO_LARGO_EN_ANALISIS), no hay noticeId, no hay clave, la
    API esta caida o responde raro, devuelve "" y el juicio se hace con
    la descripcion oficial + los adjuntos, que es lo que habia antes.
    """
    if not getattr(config, "PLIEGO_LARGO_EN_ANALISIS", True):
        return ""
    nid = str(notice_id or "").strip()
    if not nid:
        return ""
    actualizado = fecha_actualizacion(opp)

    try:
        import store
        guardado = store.leer_pliego(nid, actualizado)
        if guardado is not None:
            return guardado
    except Exception:
        guardado = None  # sin cache local: se pregunta

    try:
        import sam_api
        bruto = sam_api.obtener_descripcion_larga(nid, opp)
    except Exception as e:
        log.warning("pliego: no se pudo bajar la descripcion larga de %s: %s",
                    nid[:12], e)
        return ""

    texto = normalizar(bruto)[:MAX_CHARS]
    try:
        import store
        store.cache_pliego(nid, actualizado, texto)
    except Exception:
        pass
    return texto


# ---------------------------------------------------------------------------
# INGESTA: el paquete de texto con el que se JUZGA, no con el que se resume.
#
# Porque existe: una decision sobre una licitacion no se puede tomar con los
# 3.000 caracteres que trae la descripcion de SAM. Las clausulas que descartan
# un diamante -MIL-STD-2073, Technical Data Package, SUBSAFE, First Article-
# estan casi siempre DENTRO de un PDF adjunto, muy por debajo de lo que se ve
# en la ficha. Se juzgaba con el resumen y se fallaba con el pliego, que es
# exactamente el defecto del que nacio la Fase 9; aqui se le pone nombre y
# campo al hueco que quedaba.
#
# Tres reglas, y las tres las impone la suite:
#
#   1. NUNCA lanza. Sin PDF, sin clave, con PDF_EN_ANALISIS apagado o con el
#      fetcher caido se devuelven las mismas claves con pdf_ok=False y el
#      motivo en pdf_motivo. Un extra no puede tumbar un analisis que saldria
#      bien solo con la descripcion oficial.
#   2. NUNCA inventa. Si no hay texto no hay extracto, y el que necesite una
#      cifra para decidir no la recibe: prefiere no poder afirmar a afirmar
#      de memoria.
#   3. El corte va DESPUES de normalizar(). 15.000 caracteres de la fuente
#      cruda son en la practica 15.000 huecos; limpiando primero, los 15.000
#      son 15.000 caracteres con contenido.
#
# Igual que texto_largo, los imports de red van DENTRO de la funcion, para
# que el modulo entero siga pudiendose importar sin red, que es lo que
# necesitan los tests de limpieza.
# ---------------------------------------------------------------------------
def _sin_pdf(motivo: str, tope: int, corpus: str = "") -> dict:
    """La forma exacta de un paquete de PDF ausente. Misma claves siempre."""
    return {
        "pdf_corpus": corpus,
        "pdf_excerpt": "",
        "pdf_ok": False,
        "pdf_motivo": motivo,
        "pdf_chars": 0,
        "pdf_tope": tope,
    }


def _corpus_pdf_seguro(opp) -> tuple[str, str]:
    """
    (texto crudo de los PDFs, motivo). Nunca lanza.

    El motivo distingue lo que un operador necesita saber aparte: que no
    haya PDF y que no haya clave de SAM son dos problemas distintos y se
    arreglan en dos sitios distintos.
    """
    if not getattr(config, "PDF_EN_ANALISIS", True):
        return "", "apagado"
    if not str(getattr(config, "SAM_API_KEY", "") or "").strip():
        return "", "sin_clave"
    try:
        import pdf_fetcher
        crudo = pdf_fetcher.corpus_para_analisis(opp or {})
    except Exception as e:
        log.warning("pliego: no se pudo leer el PDF adjunto (%s); se sigue "
                    "sin extracto", e)
        return "", "error:%s" % type(e).__name__
    crudo = str(crudo or "")
    if not crudo.strip():
        # Sin enlaces, sin texto extraible (PDF escaneado, todo imagen) o
        # fallo reciente ya cacheado. Para quien consume esto da igual: no
        # hay texto con el que juzgar.
        return "", "sin_pdf"
    return crudo, ""


def pdf_data(opp, tope: int | None = None) -> dict:
    """
    El texto de los PDFs adjuntos, limpio y cortado, con su parte trasera.

    `pdf_corpus` es lo que trajo el fetcher, normalizado y hasta el tope
    MAX_CORPUS del propio fetcher. `pdf_excerpt` son los primeros `tope`
    caracteres UTILES de ese texto: es el campo que hay que leer para buscar
    una clausula que este dentro del PDF pero NO en el resumen del aviso.

    `tope` por defecto es config.DIAMANTE_EXCERPT_CHARS.
    """
    if tope is None:
        tope = int(getattr(config, "DIAMANTE_EXCERPT_CHARS", 15000) or 15000)
    tope = max(0, int(tope))

    crudo, motivo = _corpus_pdf_seguro(opp)
    if motivo:
        return _sin_pdf(motivo, tope)

    limpio = normalizar(crudo)
    if not limpio:
        return _sin_pdf("sin_pdf", tope)

    excerpt = limpio[:tope]
    return {
        "pdf_corpus": limpio,
        "pdf_excerpt": excerpt,
        "pdf_ok": True,
        "pdf_motivo": "",
        "pdf_chars": len(excerpt),
        "pdf_tope": tope,
    }


def pliego_data(notice_id, opp=None, descripcion: str = "",
                tope: int | None = None) -> dict:
    """
    El paquete de texto COMPLETO, ya limpio, listo para evaluar.

    Devuelve siempre las mismas claves, vaya lo que vaya:

        notice_id       el aviso
        descripcion      la descripcion oficial de SAM, normalizada
        pliego_largo     la bajada de texto_largo ("" si esta apagada)
        pdf_corpus       el texto de los PDFs, si lo hubo
        pdf_excerpt      los primeros N caracteres utiles SOLO del PDF
        full_text_head   los primeros N caracteres utiles de TODO, que es
                         lo que se evalua: descripcion + pliego + PDF
        pdf_ok           hubo PDF y se pudo leer
        pdf_motivo       "" | apagado | sin_clave | sin_pdf | error:<Tipo>

    `full_text_head` es distinto de `pdf_excerpt` y la diferencia importa:
    si la descripcion y el pliego ya consumen casi todo el tope, lo que
    queda del PDF no cabe en `full_text_head`, y una clausula MIL-STD-2073
    que este alla abajo solo se encuentra en `pdf_excerpt`. Por eso quien
    juzga mira los dos.

    NUNCA lanza. Cada una de las tres fuentes se pide con su propio
    try/except: si el pliego largo falla, los PDFs siguen entrando, y si
    los PDFs fallan, el pliego sigue ahi.
    """
    nid = str(notice_id or "").strip()
    if tope is None:
        tope = int(getattr(config, "DIAMANTE_EXCERPT_CHARS", 15000) or 15000)
    tope = max(0, int(tope))

    desc = ""
    try:
        desc = normalizar(descripcion or "")
    except Exception as e:
        log.warning("pliego: la descripcion no se pudo normalizar (%s)", e)
        desc = str(descripcion or "")

    largo = ""
    if nid:
        try:
            largo = texto_largo(nid, opp)
        except Exception as e:
            log.warning("pliego: el pliego largo fallo para %s (%s); el "
                        "paquete sigue con lo que ya se tiene", nid[:12], e)
            largo = ""

    pdf = pdf_data(opp, tope)

    partes = [p for p in (desc, largo, pdf.get("pdf_corpus", "")) if p]
    full_head = normalizar("\n\n".join(partes))[:tope] if partes else ""

    return {
        "notice_id": nid,
        "descripcion": desc,
        "pliego_largo": largo,
        "pdf_corpus": pdf.get("pdf_corpus", ""),
        "pdf_excerpt": pdf.get("pdf_excerpt", ""),
        "full_text_head": full_head,
        "pdf_ok": bool(pdf.get("pdf_ok")),
        "pdf_motivo": str(pdf.get("pdf_motivo") or ""),
        "pdf_chars": int(pdf.get("pdf_chars") or 0),
        "pdf_tope": int(pdf.get("pdf_tope") or tope),
    }


# ---------------------------------------------------------------------------
# Fase 21: extraccion ejecutiva - "cotizar en 2 minutos"
#
# `pliego_data` NO se toca: su conjunto de claves esta fijado por la suite
# (test_diamond_engine comprueba `set(p) == claves`), asi que lo nuevo va
# en funciones aparte que cualquiera puede llamar sobre el texto que ya
# tiene. Quien necesite el paquete completo llama a pliego_data; quien
# solo quiera montar la cotizacion, a extraccion_ejecutiva.
# ---------------------------------------------------------------------------
_RE_ITEM_CLIN = re.compile(
    r"^\s*(?:CLIN\s*[:\-]?\s*|LINE\s+ITEM\s*#?\s*|ITEM\s*#?\s*)"
    r"(\d{3,4})\s*[|\-–—:]?\s*(.+?)\s*$", re.I | re.M)
_RE_CANTIDAD = re.compile(
    r"\s(\d{1,5})\s*(EA|BX|BOX|PK|PKG|PKGS|CT|SET|LOT|PCS|PIECE|PIECES|"
    r"UNITS?|RL|DR|CY|GL|LT|LB|FT|IN|YD)\b\.?\s*$", re.I)
_RE_PN = re.compile(r"\bp\s*/\s*n\.?\s*[:\-]?\s*([A-Z0-9][A-Z0-9\-/\.]{2,})",
                    re.I)
_RE_MFR = re.compile(r"\bmfr\.?\s*[:\-]?\s*([A-Z0-9][A-Z0-9 \-\.]{2,40})",
                     re.I)
_RE_MODELO = re.compile(r"\bmodel\s*(?:no|number)?\.?\s*[:\-]?\s*"
                        r"([A-Z0-9][A-Z0-9\-/\.]{1,30})", re.I)
_RE_NSN = re.compile(r"\b(\d{4}-\d{2}-\d{3}-\d{4})\b")
_RE_ZIP = re.compile(r"\b(\d{5}(?:-\d{4})?)\b")
# Un ZIP declarado a pelo ("ZIP: 87102") si lo hay, que es el unico que
# se acepta sin ciudad al lado: el primer `\d{5}` del texto suele ser un
# P/N o un NSN, y de ahi salian codigos postales inventados.
_RE_ZIP_DECLARADO = re.compile(r"\bZIP\s*(?:code)?\s*[:\-]?\s*"
                               r"(\d{5}(?:-\d{4})?)", re.I)
_RE_FOB = re.compile(r"\bFOB\s+(Destination|Origin)\b", re.I)
# La frase de envio, que es la UNICA fuente fiable del destino. Un pliego
# esta lleno de "Ciudad, ST" citados en tablas y de codigos de parte con
# letras y digitos pegados; leer el destino de cualquier coincidencia del
# texto entero daba ciudades inventadas ("ARO. FOB Destination. Ship to
# Albuquerque").
_RE_ENVIO_A = re.compile(
    r"(?:ship(?:ping)?|deliver(?:y)?)\s+(?:to|at)\s+[:\-]?\s*"
    r"([A-Z][A-Za-z\.\- ]{2,70})"
    r"|(?:destination|address|fob\s+point|ship[- ]to)\s*[:\-]\s+"
    r"([A-Z][A-Za-z\.\- ]{2,70})", re.I)
# "Ciudad, ST" con el ZIP opcional detras, dentro del MISMO trozo.
# El `\b` detras de las dos letras NO es adornante: sin el, "Gasket set,
# NSN 4820-..." se leia como la ciudad "Gasket set" en el estado "NS".
_RE_DESTINO = re.compile(
    r"\b([A-Z][A-Za-z\- ]{2,40}),\s*([A-Z]{2})\b\s*"
    r"(?:(\d{5}(?:-\d{4})?)\b)?")
_RE_LIMPIA_CIUDAD = re.compile(
    r"^(?:ship(?:ping)?\s+to|deliver(?:y)?\s+to|destination|address|at)\s+",
    re.I)
_RE_CIERRE = re.compile(
    r"(?:response\s+deadline|offers?\s+(?:due|must\s+be\s+received)|"
    r"closing\s+date|submission\s+deadline|quote\s+due)\s*[:\-]?\s*"
    r"([^\n\r|]{5,80})", re.I)
_RE_ENTREGA_DIAS = re.compile(
    r"\b(\d{1,3})\s*(?:calendar\s+|working\s+)?days?\s*"
    r"(?:ARO|after\s+receipt(?:\s+of\s+order)?)", re.I)
_RE_ENTREGA_PLAZO = re.compile(
    r"(?:delivery|deliver|shipment|ship(?:ping)?)\s+(?:within|in|after)\s+"
    r"(\d{1,3})\s*(?:calendar\s+|working\s+)?days?", re.I)

# Alertas que cambian la cotizacion de golpe.
_RE_ALERTAS: tuple[tuple[str, re.Pattern], ...] = (
    ("ALL OR NONE", re.compile(r"\ball\s+or\s+none\b", re.I)),
    ("MIL-STD", re.compile(r"\bMIL-STD-\d+", re.I)),
    ("BRAND NAME OR EQUAL", re.compile(r"brand[\s-]*name\s+or\s+equal", re.I)),
    ("MUESTRAS OBLIGATORIAS", re.compile(
        r"\bsamples?\s+(?:must|shall|are|is)?\s*(?:be\s+)?"
        r"(?:submitted|required|provided)\b", re.I)),
    ("FOB ORIGIN", re.compile(r"\bFOB\s+Origin\b", re.I)),
    ("FIRST ARTICLE", re.compile(r"\bfirst\s+article\b", re.I)),
    ("UNIDAD MINIMA / SIN CANTIDAD", re.compile(
        r"\b(?:as\s+required|as\s+needed|indefinite\s+quantity)\b", re.I)),
)


def items_limpios(texto: str) -> list[dict]:
    """
    Los items del pliego, uno por linea, con QTY, unidad e identificadores.

    Nunca lanza y siempre devuelve lista: un pliego sin CLIN no es un
    error, es un pliego que hay que leer a mano, y la diferencia entre
    `[]` y una excepcion es la diferencia entre una cotizacion tardia y
    un barrido caido.
    """
    cuerpo = str(texto or "")
    if not cuerpo.strip():
        return []
    items: list[dict] = []
    vistos: set = set()
    for m in _RE_ITEM_CLIN.finditer(cuerpo):
        clin = m.group(1)
        resto = m.group(2) or ""
        if not resto.strip() or clin in vistos:
            continue
        vistos.add(clin)
        qty = None
        unidad = ""
        mq = _RE_CANTIDAD.search(resto)
        if mq:
            try:
                qty = int(mq.group(1))
            except (TypeError, ValueError):
                qty = None
            unidad = (mq.group(2) or "").upper()
            descripcion = resto[:mq.start()].strip(" |,-–—")
        else:
            descripcion = resto.strip(" |,-–—")
        items.append({
            "clin": clin,
            "descripcion": _corta(descripcion, 160),
            "qty": qty,
            "unidad": unidad,
            "identificadores": _identificadores(descripcion),
        })
    return items


def _identificadores(texto: str) -> dict:
    """P/N, MFR, NSN y modelo que aparecen en la descripcion de un item."""
    cuerpo = str(texto or "")
    salida = {"P/N": "", "MFR": "", "NSN": "", "Modelo": ""}
    if not cuerpo:
        return salida
    mp = _RE_PN.search(cuerpo)
    if mp:
        salida["P/N"] = mp.group(1).strip(" .,;")
    mm = _RE_MFR.search(cuerpo)
    if mm:
        salida["MFR"] = mm.group(1).strip(" .,;")
    mn = _RE_NSN.search(cuerpo)
    if mn:
        salida["NSN"] = mn.group(1)
    mo = _RE_MODELO.search(cuerpo)
    if mo:
        salida["Modelo"] = mo.group(1).strip(" .,;")
    return {k: v for k, v in salida.items() if v}


def _corta(texto: str, tope: int) -> str:
    """Una linea corta y sin saltos, para que la ficha no se rompa."""
    plano = " ".join(str(texto or "").split())
    if len(plano) <= tope:
        return plano
    return plano[: max(0, tope - 3)].rstrip() + "..."


def logistica_entrega(texto: str) -> dict:
    """Ciudad, estado, ZIP y termino de envio (FOB Destination/Origin).

    El destino se lee de la FRASE de envio primero y solo luego del texto
    entero: el primer `\d{5}` de un pliego suele ser un P/N, y el primer
    "Ciudad, ST" suele ser una cita dentro de una tabla.
    """
    cuerpo = str(texto or "")
    salida = {"ciudad": "", "estado": "", "zip": "", "fob": ""}
    if not cuerpo:
        return salida

    m_envio = _RE_ENVIO_A.search(cuerpo)
    fragmento = ""
    if m_envio:
        fragmento = m_envio.group(1) or m_envio.group(2) or ""

    for base in ([fragmento] if fragmento else []) + [cuerpo]:
        mc = _RE_DESTINO.search(base)
        if not mc:
            continue
        ciudad = _RE_LIMPIA_CIUDAD.sub("", mc.group(1)).strip(" .,-")
        if len(ciudad) < 3:
            continue
        salida["ciudad"] = _corta(ciudad, 40)
        salida["estado"] = mc.group(2)
        if mc.group(3):
            salida["zip"] = mc.group(3)
        break

    if not salida["zip"]:
        mz = _RE_ZIP_DECLARADO.search(cuerpo)
        if mz:
            salida["zip"] = mz.group(1)

    mf = _RE_FOB.search(cuerpo)
    if mf:
        salida["fob"] = mf.group(1).capitalize()
    return salida


def tiempos_entrega(texto: str) -> dict:
    """Cierre exacto y plazo de entrega, en una forma que se copia."""
    cuerpo = str(texto or "")
    salida = {"cierre": "", "entrega_dias": None, "entrega_texto": ""}
    if not cuerpo:
        return salida
    mc = _RE_CIERRE.search(cuerpo)
    if mc:
        salida["cierre"] = _corta(mc.group(1), 90)
    ma = _RE_ENTREGA_DIAS.search(cuerpo) or _RE_ENTREGA_PLAZO.search(cuerpo)
    if ma:
        try:
            dias = int(ma.group(1))
        except (TypeError, ValueError):
            dias = None
        if dias and dias > 0:
            salida["entrega_dias"] = dias
            salida["entrega_texto"] = f"{dias} dias ARO"
    return salida


def alertas_rapidas(texto: str) -> list[str]:
    """Lo que cambia la cotizacion de golpe: all-or-none, MIL-STD, FOB..."""
    cuerpo = str(texto or "")
    if not cuerpo:
        return []
    return [nombre for nombre, patron in _RE_ALERTAS if patron.search(cuerpo)]


def extraccion_ejecutiva(texto: str, contexto: dict | None = None) -> dict:
    """
    El paquete para cotizar en dos minutos, ya estructurado.

        items        CLIN, descripcion corta, QTY, unidad e identificadores
        logistica    ciudad, estado, ZIP y FOB Destination/Origin
        tiempos      cierre exacto y plazo de entrega en dias ARO
        alertas      all-or-none, MIL-STD, muestras, FOB Origin, First Article
        resumen      una linea para pegar en el correo al distribuidor

    `contexto` es opcional y solo aporta lo que no esta en el texto
    (titulo, fecha de cierre ya formateada); si no se pasa, se lee todo
    del texto. Nunca lanza: es la funcion que se llama justo antes de
    escribir al distribuidor, y no puede caerse ahi.
    """
    try:
        ctx = contexto if isinstance(contexto, dict) else {}
        cuerpo = str(texto or "")
        items = items_limpios(cuerpo)
        logi = logistica_entrega(cuerpo)
        tie = tiempos_entrega(cuerpo)
        aler = alertas_rapidas(cuerpo)

        # El cierre escrito a mano manda sobre el leido del texto: una
        # fecha que ya viene formateada no se "mejora" releyendola.
        cierre = _corta(str(ctx.get("cierre") or tie["cierre"]), 90)
        tie["cierre"] = cierre

        if not logi["ciudad"] and ctx.get("destino"):
            logi["ciudad"] = _corta(str(ctx["destino"]), 40)
        if not logi["zip"] and ctx.get("zip"):
            logi["zip"] = str(ctx["zip"]).strip()[:10]

        return {
            "items": items,
            "logistica": logi,
            "tiempos": tie,
            "alertas": aler,
            "resumen": _resumen_cotizacion(items, logi, tie, aler),
        }
    except Exception as e:                       # pragma: no cover
        log.warning("pliego: la extraccion ejecutiva fallo (%s); sale vacia",
                    e)
        return {"items": [], "logistica": {"ciudad": "", "estado": "",
                                           "zip": "", "fob": ""},
                "tiempos": {"cierre": "", "entrega_dias": None,
                            "entrega_texto": ""},
                "alertas": [], "resumen": ""}


def _resumen_cotizacion(items: list, logi: dict, tie: dict,
                        aler: list) -> str:
    """Una linea: que, cuantas piezas, a donde y para cuando."""
    partes: list[str] = []
    if items:
        total = sum(1 for i in items if i.get("qty"))
        piezas = sum(int(i.get("qty") or 0) for i in items)
        if len(items) == 1:
            partes.append("1 item")
        else:
            partes.append(f"{len(items)} items")
        if piezas:
            partes.append(f"{piezas} pzas")
        elif total:
            partes.append("QTY en pliego")
    destino = ", ".join(x for x in (logi.get("ciudad"), logi.get("estado"),
                                    logi.get("zip")) if x)
    if destino:
        partes.append(f"-> {destino}")
    if tie.get("entrega_texto"):
        partes.append(tie["entrega_texto"])
    if tie.get("cierre"):
        partes.append(f"cierre {tie['cierre']}")
    if aler:
        partes.append("!" + ", ".join(aler[:3]))
    return " | ".join(partes)


# ---------------------------------------------------------------------------
# Fase 22: parser determinista del pliego.
#
# Tres problemas reales que este bloque existe para erradicar, y los tres
# son de LECTURA, no de presentacion:
#
#   1. CANTIDADES ALUCINADAS. El resumen dice 500, el CLIN dice 10 y el
#      DOR dice 500, y el bot cotiza 10 (o 500) sin decir que las tres
#      fuentes no cuadran. Aqui las tres se leen POR SEPARADO y se
#      cruzan; si discrepan, `qty_conflict` queda True con evidencia
#      literal corta, y es friction_engine quien techa el score.
#   2. ENMIENDAS SILENCIOSAS. SF 30, "Amendment 0002", "Rev. 3", "Addendum
#      2" o un cierre cambiado: si el pliego que leimos no es el vigente,
#      el RFQ sale mal y nadie se entera.
#   3. PROVEEDORES GENERICOS. Sin pistas del expediente no se puede decir
#      si Grainger sirve o no; con NSN, P/N, CAGE, marcas, JOTFOC y
#      normas en la mano, si.
#
# Nada de esto toca `pliego_data` ni `extraccion_ejecutiva`: sus conjuntos
# de claves estan fijados por la suite. Todo va en funciones nuevas y en
# un contenedor nuevo, `paquete_pliego`, que es el que llama quien quiera
# el paquete completo.
# ---------------------------------------------------------------------------

# Fila de tabla: | 0001 | descripcion | 500 | EA |
# El pliego publicado en HTML trae los CLIN en tablas, no en lineas con
# "CLIN 0001": sin esta forma la mitad de los avisos quedarian sin qty.
_RE_CLIN_TABLA = re.compile(
    r"^\s*\|?\s*(\d{3,4})\s*\|([^|\n]{3,200})\|\s*"
    r"(\d{1,9})\s*\|\s*([A-Za-z]{1,8})\s*\|", re.M)

# DOR / Delivery Order. Su cantidad manda aparte de la de los CLIN,
# porque es la linea de un orden de compra ya emitido y no la del pliego.
_RE_DOR = re.compile(
    r"\b(?:DOR|delivery\s+order)\s*[:\-]?\s*(\d{3,4})?"
    r"[^\n]{0,120}?\b(?:qty|quantity)\s*[:\-]?\s*(\d{1,9})\b", re.I)

# Resumen declarado. Se exige la palabra "total": "Quantity: 500" suelto
# en medio de una tabla es la cantidad de UNA linea, no la del pliego, y
# tratarlo como resumen inventaria conflictos en media suite.
_RE_RESUMEN_QTY = re.compile(
    r"\b(?:total\s+(?:quantity|qty)|(?:quantity|qty)\s+total|"
    r"total\s+number\s+of\s+(?:units|each))\s*[:\-]?\s*(\d{1,9})\b", re.I)

# El Ship-To con su propia cantidad: "Ship to: Killeen, TX - 500 EA".
_RE_SHIPTO_QTY = re.compile(
    r"\bship\s+to\b[^\n]{0,160}?\b(\d{1,9})\s*"
    r"(EA|EACH|UNITS?|BOX|BX|PK|SET|SETS|LOT|PCS|PIECE|PIECES)\b", re.I)

# --- Enmiendas ---
_RE_SF30 = re.compile(r"\bSF\s*[-\s]?30\b", re.I)
_RE_ENMIENDA_NUM = re.compile(
    r"\b(?:amendment|amd|addendum|mod(?:ification)?|rev(?:ision)?)"
    r"\.?\s*[:\-]?\s*#?\s*(\d{1,4})\b", re.I)
_RE_CAMBIO_FECHA = re.compile(
    r"\b(?:revised?\s+(?:response\s+)?deadline|deadline\s+changed|"
    r"closing\s+date\s+(?:changed|extended)|extended\s+to|"
    r"new\s+(?:due|closing)\s+date)\b", re.I)

# --- Entidades tecnicas ---
_RE_CAGE = re.compile(r"\bCAGE\s*(?:code)?\s*[:\-]?\s*(\d{5,6})\b", re.I)
_RE_PN_LIBRE = re.compile(
    r"\b(?:part\s+(?:number|no\.?|n\.)|p\s*/\s*n\.?)\s*[:\-]?\s*"
    r"([A-Z0-9][A-Z0-9\-/\.]{2,})", re.I)
_RE_MARCA = re.compile(
    r"\b(?:brand\s*name\s*(?:or\s*equal)?|manufacturer|mfr\.?|oem)\s*"
    r"[:\-]\s*([A-Z][A-Za-z0-9&\.\- ]{2,40})", re.I)
_RE_JOTFOC = re.compile(r"\bJOTFOC\b|\bjoint\s+off[-\s]?the[-\s]?shelf\b",
                        re.I)
_RE_NORMAS: tuple[tuple[str, re.Pattern], ...] = (
    ("MIL-STD", re.compile(r"\bMIL-STD-\d+(?:[A-Z-]*)\b", re.I)),
    ("MIL-PRF", re.compile(r"\bMIL-PRF-\w[\w-]*", re.I)),
    ("MIL-STD-129", re.compile(r"\bMIL-STD-129\b", re.I)),
    ("ASTM", re.compile(r"\bASTM[-\s]?\w[\w-]*", re.I)),
    ("DFARS", re.compile(r"\bDFARS\b|\b252\.\d{3}-\d{3}\b", re.I)),
    ("IUID", re.compile(r"\bIUID\b|252\.211-7003", re.I)),
    ("ISO", re.compile(r"\bISO\s?\d{3,4}\b", re.I)),
    ("SAE", re.compile(r"\bSAE[-\s](?:AS|AMS)\d+", re.I)),
)


def _numero(v) -> int | None:
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def clins_estructurados(texto: str) -> list[dict]:
    """
    Los CLIN del pliego con su cantidad, leidos por las TRES formas.

    Linea ("CLIN 0001 | ... | 500 EA"), fila de tabla
    ("| 0001 | ... | 500 | EA |") y DOR. Se mezclan y se deduplican por
    numero de CLIN, con la primera fuente que lo trae: si la misma linea
    aparece en dos formas, no se cuenta dos veces.

    Nunca lanza y siempre devuelve lista. Un pliego sin CLIN no es un
    error, es un pliego que hay que leer a mano.
    """
    cuerpo = str(texto or "")
    if not cuerpo.strip():
        return []
    out: list[dict] = []
    vistos: set = set()

    def _mete(clin, qty, unidad, fuente, descripcion=""):
        if clin in vistos:
            return
        vistos.add(clin)
        out.append({
            "clin": str(clin),
            "qty": qty,
            "unidad": str(unidad or "").upper(),
            "fuente": fuente,
            "descripcion": _corta(descripcion, 120),
        })

    # 1) La forma de linea, que ya existe para la extraccion ejecutiva.
    for it in items_limpios(cuerpo):
        _mete(it.get("clin"), _numero(it.get("qty")), it.get("unidad"),
              "clin", it.get("descripcion") or "")

    # 2) La forma de tabla, que es la que trae el HTML publicado.
    for m in _RE_CLIN_TABLA.finditer(cuerpo):
        _mete(m.group(1), _numero(m.group(3)), m.group(4), "tabla",
              m.group(2))

    # 3) El DOR, que es un orden ya emitido y no una linea del pliego.
    for m in _RE_DOR.finditer(cuerpo):
        clin = m.group(1) or ("DOR" + str(len(out) + 1))
        _mete(clin, _numero(m.group(2)), "", "dor", "")

    out.sort(key=lambda x: str(x["clin"]))
    return out


def conflicto_cantidad(texto: str) -> dict:
    """
    Las fuentes de cantidad cuadran? (`qty_conflict`)

    Cruza los tres lugares donde un pliego declara cuantas piezas son:

        clins     la suma de los CLIN / filas de tabla / DOR
        resumen   "Total Quantity: 500"
        shipto    "Ship to ... 500 EA"

    Regla, y es la que evita el falso positivo caro: SOLO hay conflicto
    cuando DOS fuentes presentes y con numero DISCREPAN. Con una sola
    fuente no hay nada que cruzar, y declarar conflicto ahi descartaria
    casi todos los pliegos buenos. Las que no traen numero no cuentan.

    Devuelve siempre la misma forma, con la evidencia literal corta del
    numero que mando en la fuente que gano, para que quien reciba el
    aviso pueda abrir el pliego y verlo sin reinterpretar nada.
    """
    cuerpo = str(texto or "")
    tope = int(getattr(config, "QTY_CONFLICT_EVIDENCIA_MAX", 90) or 90)
    base = {"qty_conflict": False, "detalle": "", "evidencia": "",
            "fuentes": {}, "clins": 0, "suma_clins": None,
            "resumen": None, "shipto": None, "dor": None}
    if not cuerpo.strip():
        return base

    clins = clins_estructurados(cuerpo)
    con_qty = [c for c in clins if c.get("qty")]
    suma = sum(int(c["qty"]) for c in con_qty) if con_qty else None

    m_res = _RE_RESUMEN_QTY.search(cuerpo)
    resumen = _numero(m_res.group(1)) if m_res else None

    m_shp = _RE_SHIPTO_QTY.search(cuerpo)
    shipto = _numero(m_shp.group(1)) if m_shp else None

    m_dor = _RE_DOR.search(cuerpo)
    dor = _numero(m_dor.group(2)) if m_dor else None

    fuentes: dict[str, int] = {}
    if suma is not None:
        fuentes["suma de CLIN"] = suma
    if resumen is not None:
        fuentes["resumen declarado"] = resumen
    if shipto is not None:
        fuentes["Ship-To"] = shipto
    if dor is not None and suma is None:
        # El DOR solo entra como fuente independiente cuando no hay suma
        # de CLIN: si la hay, el DOR ya esta contado dentro de ella y
        # compararlo contra si mismo daria un conflicto inventado.
        fuentes["DOR"] = dor

    salida = dict(base)
    salida.update({
        "clins": len(clins),
        "suma_clins": suma,
        "resumen": resumen,
        "shipto": shipto,
        "dor": dor,
        "fuentes": fuentes,
    })

    if len(fuentes) < 2:
        return salida

    valores = list(fuentes.values())
    if len(set(valores)) == 1:
        return salida

    # Hay conflicto: se dice QUE no cuadra, con la letra del pliego.
    orden = sorted(fuentes.items(), key=lambda kv: kv[1])
    bajo, alto = orden[0], orden[-1]
    detalle = (f"{bajo[0]} dice {bajo[1]:,} y {alto[0]} dice "
               f"{alto[1]:,}; no se cotiza hasta aclararlo")
    evidencia = _evidencia_cantidad(cuerpo, alto[1], tope)
    if not getattr(config, "QTY_CONFLICT_ACTIVO", True):
        # Apagado por entorno: se devuelve el diagnostico completo pero
        # sin la bandera, para que el dato siga siendo util en el log.
        salida.update({"qty_conflict": False,
                       "detalle": detalle + " (QTY_CONFLICT apagado)",
                       "evidencia": evidencia})
        return salida
    salida.update({"qty_conflict": True, "detalle": detalle,
                   "evidencia": evidencia})
    return salida


def _evidencia_cantidad(cuerpo: str, valor: int, tope: int) -> str:
    """
    Un trozo LITERAL (max `tope` caracteres) alrededor del numero
    discordante. Literal y corto a proposito: una parrafaseada deja de
    ser comprobable, y sin comprobar no es evidencia, es una opinion.
    """
    patron = re.compile(r"\b%s\b" % re.escape(f"{valor:,}".replace(",", "")))
    m = patron.search(cuerpo) or re.search(
        r"\b%s\b" % re.escape(f"{valor:,}"), cuerpo)
    if not m:
        return ""
    ini = max(0, m.start() - tope // 2)
    fin = min(len(cuerpo), m.end() + tope // 2)
    trozo = " ".join(cuerpo[ini:fin].split())
    if len(trozo) > tope:
        trozo = trozo[: max(0, tope - 3)].rstrip() + "..."
    return trozo


def enmiendas(texto: str) -> dict:
    """
    Las enmiendas y revisiones que el pliego declara (Fase 22).

        hay         alguna referencia a enmienda/revision/addendum
        sf30        trae el SF 30, que es el formulario de modificacion
        numeros     los numeros detectados, ordenados y sin repetir
        max         el numero mas alto (0 si no hay ninguno)
        fecha       el cierre fue cambiado / extendido
        texto       resumen literal corto, para el log y la ficha

    Un aviso con enmienda no es un aviso malo: es un aviso cuyo pliego
    vigente hay que volver a mirar antes de mandar un RFQ. Eso lo decide
    friction_engine con AMENDMENT_HOLD; aqui solo se extrae el hecho.
    """
    cuerpo = str(texto or "")
    salida = {"hay": False, "sf30": False, "numeros": [], "max": 0,
              "fecha": False, "texto": ""}
    if not cuerpo.strip():
        return salida

    sf30 = bool(_RE_SF30.search(cuerpo))
    numeros: list[int] = []
    for m in _RE_ENMIENDA_NUM.finditer(cuerpo):
        n = _numero(m.group(1))
        if n is not None and n not in numeros:
            numeros.append(n)
    numeros.sort()
    fecha = bool(_RE_CAMBIO_FECHA.search(cuerpo))
    numeros = numeros[:8]

    if not (sf30 or numeros or fecha):
        return salida

    partes: list[str] = []
    if sf30:
        partes.append("SF 30")
    if numeros:
        partes.append("Amendment " + ", ".join(f"{n:04d}" for n in numeros))
    if fecha:
        partes.append("cierre cambiado")

    salida.update({
        "hay": True,
        "sf30": sf30,
        "numeros": numeros,
        "max": max(numeros) if numeros else 0,
        "fecha": fecha,
        "texto": _corta("; ".join(partes), 90),
    })
    return salida


def entidades_tecnicas(texto: str) -> dict:
    """
    Las pistas REALES del expediente: NSN, P/N, CAGE, marcas, JOTFOC y
    normas (MIL-STD, ASTM, DFARS, IUID, ISO, SAE).

    De aqui sale la decision de proveedor: con un NSN y un P/N en la
    mano el mayorista busca y contesta; con un JOTFOC o un MIL-PRF
    obligatorio, un Grainger cualquiera no sirve y hace falta el OEM o
    su distribuidor autorizado.

    Todo es lectura literal y lista. Nada se infiere: un campo vacio
    significa "no esta escrito", que es distinto de "no existe".
    """
    cuerpo = str(texto or "")
    salida = {"nsn": [], "pn": [], "cage": [], "marcas": [],
              "jotfoc": False, "normas": []}
    if not cuerpo.strip():
        return salida

    def _todos(patron, grupo=1, tope=8):
        out = []
        for m in patron.finditer(cuerpo):
            v = str(m.group(grupo) or "").strip(" .,;:")
            if v and v not in out:
                out.append(v)
            if len(out) >= tope:
                break
        return out

    salida["nsn"] = _todos(_RE_NSN)
    salida["pn"] = _todos(_RE_PN_LIBRE, tope=8)
    salida["cage"] = _todos(_RE_CAGE, tope=4)
    salida["marcas"] = [_corta(x, 40) for x in _todos(_RE_MARCA, tope=6)]
    salida["jotfoc"] = bool(_RE_JOTFOC.search(cuerpo))

    normas: list[str] = []
    for nombre, patron in _RE_NORMAS:
        if nombre in normas:
            continue
        m = patron.search(cuerpo)
        if m:
            normas.append(nombre)
    salida["normas"] = normas
    return salida


def paquete_pliego(texto: str, contexto: dict | None = None) -> dict:
    """
    El paquete COMPLETO de lectura: lo de la Fase 21 mas lo de la 22.

        items, logistica, tiempos, alertas, resumen   (Fase 21, igual)
        cantidad     cruce CLIN / DOR / Ship-To con qty_conflict
        enmiendas    SF 30, Amendment, Rev, Addendum, cierre cambiado
        entidades    NSN, P/N, CAGE, marcas, JOTFOC, normas

    Es el contenedor nuevo, y por eso existe: `extraccion_ejecutiva` no
    puede ganar claves sin romper el contrato que ya fijo la suite. Quien
    quiera la lectura corta sigue llamando a una; quien quiera decidir,
    a esta. Nunca lanza.
    """
    try:
        base = extraccion_ejecutiva(texto, contexto)
    except Exception:                              # pragma: no cover
        base = {"items": [], "logistica": {"ciudad": "", "estado": "",
                                           "zip": "", "fob": ""},
                "tiempos": {"cierre": "", "entrega_dias": None,
                            "entrega_texto": ""},
                "alertas": [], "resumen": ""}
    cuerpo = str(texto or "")
    try:
        return dict(base, **{
            "cantidad": conflicto_cantidad(cuerpo),
            "enmiendas": enmiendas(cuerpo),
            "entidades": entidades_tecnicas(cuerpo),
        })
    except Exception as e:                         # pragma: no cover
        log.warning("pliego: el paquete completo fallo (%s); sale base", e)
        return dict(base, **{
            "cantidad": conflicto_cantidad(""),
            "enmiendas": enmiendas(""),
            "entidades": entidades_tecnicas(""),
        })


def firma_cambios(texto: str, paquete: dict | None = None) -> dict:
    """
    La firma de ESTE pliego, en tres campos (Fase 23).

        enmiendas   el conjunto de numeros + SF 30 + "cierre cambiado"
        cierre      la fecha de cierre tal como esta escrita
        texto       el cuerpo normalizado, acotado

    Son hashes cortos (16 hex) porque son identificadores y no documentos:
    dos pliegos identicos colisionan y eso es exactamente lo que se
    quiere. Sirven para una sola pregunta, que es la que el numero de
    enmienda no contesta: **sigue siendo el mismo aviso?**

    Un descartado puede cambiar de cierre o de alcance sin que aparezca
    una enmienda nueva, y ahi mirar solo el numero hace que el "ya lo
    vimos" sea falso. Con la firma, ese aviso deja de ser el mismo y
    vuelve a la mesa.

    Nunca lanza: un paquete ilegible sale con la forma vacia, que es una
    firma que nadie puede comparar y por tanto no dispara nada.
    """
    import hashlib

    def _h(valor) -> str:
        return hashlib.sha1(str(valor).encode("utf-8", "replace")
                            ).hexdigest()[:16]

    p = paquete if isinstance(paquete, dict) else {}
    enm = p.get("enmiendas") if isinstance(p.get("enmiendas"), dict) else {}
    numeros: list = []
    for n in (enm.get("numeros") or []):
        try:
            numeros.append(int(n))
        except (TypeError, ValueError):
            continue
    tie = p.get("tiempos") if isinstance(p.get("tiempos"), dict) else {}
    try:
        cuerpo = normalizar(texto)
    except Exception:                              # pragma: no cover
        cuerpo = str(texto or "")
    return {
        "enmiendas": _h("%s|%s|%s" % (
            sorted(numeros), bool(enm.get("sf30")), bool(enm.get("fecha")))),
        "cierre": _h(" ".join(str(tie.get("cierre") or "").split())),
        "texto": _h(cuerpo[:6000]),
    }

