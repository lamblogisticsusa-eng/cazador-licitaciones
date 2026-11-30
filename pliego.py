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
