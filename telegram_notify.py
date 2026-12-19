"""
telegram_notify.py - Envio de mensajes a Telegram sin que se pierdan.

PROBLEMAS DEL CODIGO ORIGINAL QUE ESTE MODULO ARREGLA:

1) Enviaba con parse_mode="Markdown". El texto lo genera Gemini, y el Markdown
   de Telegram es BIZOSO: solo acepta *b* _i_ `c` [t](u). Cualquier guion bajo
   o asterisco suelto (una URL, un nombre de archivo, un "10_000") hace que
   Telegram responda 400 y el mensaje se pierda. Aqui usamos HTML con escape
   correcto, que es mucho mas indulgente.

2) Telegram tiene un limite duro de 4096 caracteres por mensaje. El analisis
   de Gemini puede pasarse. Si el mensaje es largo, Telegram responde 400 por
   texto demasiado largo y el original reintentaba SIN parse_mode: fallaba de
   nuevo y el mensaje se perdia igual. Aqui dividimos en trozos de forma
   deliberada.

3) Si sendMessage falla, no se avisa. Aqui los errores quedan en el log.
"""
from __future__ import annotations

import html
import re
import textwrap
import logging

import requests

import config
import complejidad
import friction_engine

log = logging.getLogger("kyomoto.telegram")

LIMITE_TELEGRAM = 4096
RESERVA = 32  # margen para el <pre> / cierre de etiquetas

_url = "https://api.telegram.org/bot{token}/{metodo}"


def _pedir(metodo: str, payload: dict) -> dict | None:
    if not config.TELEGRAM_BOT_TOKEN:
        log.error("No hay TELEGRAM_BOT_TOKEN. No se puede enviar.")
        return None
    url = _url.format(token=config.TELEGRAM_BOT_TOKEN, metodo=metodo)
    try:
        r = requests.post(url, json=payload, timeout=20)
    except requests.RequestException as e:
        log.error("Falla de red enviando a Telegram: %s", e)
        return None
    if r.status_code != 200:
        log.error("Telegram %s -> %s", r.status_code, r.text[:300])
        return None
    try:
        return r.json()
    except ValueError:
        return None


def _corte_seguro(linea: str, corte: int, limite: int) -> int:
    """
    Ajusta un punto de corte para que no caiga DENTRO de una etiqueta HTML.

    _trocear corta en un espacio, y ese espacio puede caer dentro de un
    <a href="..."> largo. La primera mitad del trozo queda con la etiqueta sin
    cerrar y Telegram rechaza el mensaje. Si hay un "<" abierto sin cerrar en
    el punto de corte, el corte se retrasa hasta antes de ese "<".

    Garantiza devolver un valor > 0. Si no hay ningun sitio seguro (por
    ejemplo una sola linea que empieza con "<" y nunca cierra antes del
    limite), se corta en el limite aunque haya que partir la etiqueta: es un
    caso rarísimo, _sanear_html escapa el "<" roto del trozo y Telegram lo
    acepta. Lo que NO puede pasar es devolver 0, porque entonces el bucle de
    troceado no avanza y se queda colgado para siempre.
    """
    abierto = linea.rfind("<", 0, corte)
    if abierto == -1:
        return corte
    cerrado = linea.find(">", abierto, corte)
    if cerrado == -1:
        nuevo = linea.rfind(" ", 0, abierto)
        if nuevo > 0:
            return nuevo
        return min(limite, max(1, corte))
    return corte


def _trocear(texto: str, limite: int = LIMITE_TELEGRAM - RESERVA) -> list[str]:
    """Divide respetando saltos de linea y, a falta de ellos, palabras."""
    if len(texto) <= limite:
        return [texto]
    trozos, actual = [], ""
    for linea in texto.split("\n"):
        # Un bloque <pre>...</pre> se mueve ENTERO. Si se parte por la mitad,
        # el primer trozo se cierra con un </pre> sintetizado por
        # _sanear_html, el segundo arranca con las ultimas lineas del bloque
        # y el </pre> de cierre llega escapado como texto literal
        # "&lt;/pre&gt;": dentro va el correo del RFQ, que se imprimiria con
        # las dos barras a la vista. Por eso, cuando la linea abre un <pre>
        # y el trozo actual esta cerrado, se vacia ANTES de acumular: el
        # bloque arranca entero en el trozo siguiente.
        #
        # Solo se adelanta el corte, nunca se retrasa, asi que ningun trozo
        # crece por encima del limite.
        if "<pre>" in linea and actual and \
                actual.count("<pre>") == actual.count("</pre>"):
            trozos.append(actual)
            actual = ""
        while len(linea) > limite:
            corte = linea.rfind(" ", 0, limite)
            if corte <= 0:
                corte = limite
            # Un corte en un espacio puede caer dentro de una etiqueta, si la
            # linea es un <a href="..."> largo. La primera mitad quedaria con
            # la etiqueta sin cerrar y Telegram rechaza el trozo entero.
            corte = _corte_seguro(linea, corte, limite)
            if actual:
                trozos.append(actual)
                actual = ""
            trozos.append(linea[:corte])
            linea = linea[corte:].lstrip()
        if len(actual) + len(linea) + 1 > limite:
            trozos.append(actual)
            actual = linea
        else:
            actual = f"{actual}\n{linea}" if actual else linea
    if actual:
        trozos.append(actual)
    return [t for t in trozos if t.strip()]


def _chat_id_valido(chat_id) -> bool:
    """
    Dice si un chat_id sirve para mandar de verdad.

    No basta con `if not chat_id`. El fallo real que costaba un escaneo
    entero por barrido era justamente ese: un str(None) llega como la CADENA
    "None", que tiene cuatro letras y es VERDADERA en Python, asi que el
    guarda `if not` la deja pasar y el POST sale con chat_id="None". Telegram
    contesta 400 "chat not found" y el mensaje se pierde sin que nadie se
    entere.

    Un chat_id de Telegram es un entero (positivo, o negativo para grupos y
    canales) o su cadena decimal. Cualquier otra cosa esta mal, y se rechaza
    aqui en vez de gastar una llamada a la API.
    """
    if chat_id is None:
        return False
    if isinstance(chat_id, bool):          # True/False no son chat_id
        return False
    if isinstance(chat_id, int):
        return chat_id != 0
    texto = str(chat_id).strip()
    if not texto or texto.lower() in ("none", "null", "nan", "undefined"):
        return False
    return texto.lstrip("-").isdigit()


def enviar(chat_id: str, texto: str, html_mode: bool = True) -> bool:
    """Envia texto, troceado si hace falta. Nunca lanza excepcion."""
    if not _chat_id_valido(chat_id):
        log.error(
            "chat_id de destino invalido (%r). No se envio nada. Revisa "
            "TELEGRAM_CHAT_ID en Render y de donde se calcula el destino.",
            chat_id,
        )
        return False
    ok = True
    degradado = False
    for trozo in _trocear(texto):
        cuerpo = _sanear_html(trozo) if html_mode else trozo
        payload = {"chat_id": chat_id, "text": cuerpo}
        if html_mode:
            payload["parse_mode"] = "HTML"
            payload["disable_web_page_preview"] = True
        res = _pedir("sendMessage", payload)
        if res is None and html_mode:
            # Reintento en texto plano: si falla por HTML, asi al menos llega.
            # Pero se avisa, porque llega SIN negritas, SIN links y SIN
            # cursivas. Antes esto pasaba inadvertido: enviar() devolvia True
            # y el usuario recibia un bloque gris creyendo que era normal.
            log.error(
                "Telegram rechazo el HTML; se reenvia en texto plano. Llega, "
                "pero sin formato ni links. Revisa _sanear_html y las "
                "constantes de kyo.py."
            )
            plano = {"chat_id": chat_id, "text": cuerpo}
            res = _pedir("sendMessage", plano)
            degradado = True
        if res is None:
            ok = False
    return ok and not degradado


# Etiquetas que Telegram acepta en parse_mode=HTML. Todo lo demas se escapa:
# un "<" suelto es un intento de etiqueta y hace que Telegram rechace el
# mensaje ENTERO con un 400, sin enviar nada.
#
# Esto viene de un fallo real del 28-sep-2026: la firma de Kyomoto era
# "... (˶>ᴗ<˶) ⁾" y el "<" de "ᴗ<" lo leia Telegram como el inicio de una
# etiqueta. Resultado:
#   Bad Request: can't parse entities: Unsupported start tag "\u02f6)"
# La ficha no llegaba, y como enviar() reintenta en texto plano y devolvia
# True, el sistema decia "ok" mientras mandaba un bloque gris sin formato.
_ETIQUETAS_OK = re.compile(
    r"^</?([a-z][a-z0-9-]*)"
    r"(?:\s[^<>]*?)?/?>$",
    re.IGNORECASE,
)
# Las que Telegram acepta de verdad en parse_mode=HTML. Las demas, aunque
# tengan forma de etiqueta, se escapan: "unsupported start tag" tambien es un
# 400 que tira el mensaje entero.
_ETIQUETAS_TELEGRAM = {"b", "i", "u", "s", "a", "code", "pre",
                       "blockquote", "tg-spoiler"}


def _sanear_html(texto: str) -> str:
    """
    Deja el HTML en un estado que Telegram acepta, aunque el texto venga
    roto. Red de seguridad, no sustituto de _esc: los campos sueltos de
    Gemini siguen pasando por _esc, que escapa ampersand y comillas.

    Hace tres cosas:

    1. Escapa cualquier "<" que no abra una etiqueta de las que Telegram
       acepta. Ese era el fallo real: la firma "(\u02f6>\u1d17\u02f6)" traia un
       "<" suelto y Telegram rechazaba la ficha entera con
       "Unsupported start tag".
    2. Escapa tambien el ">" del mismo fragmento, para que se vea el texto tal
       cual y no dependa de que un ">" suelto sea legal.
    3. Cierra las etiquetas que se hayan quedado abiertas al final. Una "<b>"
       sin su "</b>" tambien es un 400, y aqui no se nota mirando el texto.

    No toca las entidades ya escapadas (&lt;, &gt;, &amp;): no empiezan por
    "<", y el recorrido solo mira los "<".
    """
    if "<" not in texto:
        return texto

    partes = []
    abiertas: list[str] = []
    i = 0
    largo = len(texto)
    while i < largo:
        j = texto.find("<", i)
        if j == -1:
            partes.append(texto[i:])
            break
        partes.append(texto[i:j])
        # Telegram corta en el primer ">", asi que se busca ese y no mas lejos.
        k = texto.find(">", j)
        if k == -1:
            partes.append("&lt;")
            i = j + 1
            continue

        trozo = texto[j:k + 1].strip()
        m = _ETIQUETAS_OK.match(trozo)
        nombre = (m.group(1) or "").lower() if m else ""
        cerrar = trozo.startswith("</")
        # Un "/>" final no abre nada: es un cierre disfrazado de apertura.
        auto_cierra = trozo.endswith("/>")

        if not m or nombre not in _ETIQUETAS_TELEGRAM:
            partes.append("&lt;" + texto[j + 1:k] + "&gt;")
        elif cerrar:
            if nombre in abiertas:
                # Anidamiento imperfecto como "<b>a<i>b</b>": el </b> cierra la
                # de fuera, pero la <i> de dentro se queda abierta y Telegram
                # rechaza el mensaje. Se emiten los cierres de lo que se
                # descarta antes del que cierra de verdad.
                while abiertas and abiertas[-1] != nombre:
                    partes.append(f"</{abiertas.pop()}>")
                if abiertas:
                    abiertas.pop()
                partes.append(trozo)
            else:
                partes.append("&lt;" + texto[j + 1:k] + "&gt;")
        else:
            if not auto_cierra:
                abiertas.append(nombre)
            partes.append(trozo)
        i = k + 1

    # Lo que quedo abierto se cierra aqui. Sin esto, "<b>texto" sin cierre
    # haria que Telegram rechazase el mensaje entero.
    while abiertas:
        partes.append(f"</{abiertas.pop()}>")
    return "".join(partes)


def _esc(valor) -> str:
    return html.escape(str(valor if valor is not None else ""), quote=False)


def _cantidad(valor) -> str:
    """Sin decimales si es entera. 50.0 se ve como 50, no como 50.0 EA."""
    try:
        n = float(valor)
    except (TypeError, ValueError):
        return str(valor or "")
    if n == int(n):
        return f"{int(n):,}"
    return f"{n:,.2f}"


def _usd(valor) -> str:
    if valor is None:
        return "N/E"
    return f"${valor:,.2f}"


MESES = ("ene", "feb", "mar", "abr", "may", "jun",
         "jul", "ago", "sep", "oct", "nov", "dic")


def _fecha_legible(bruto) -> tuple[str, str]:
    """
    Convierte el limite de ofertar a algo que se lee de un vistazo.

    Devuelve ("Vence en 36 dias", "4 nov 2026, 17:00 UTC-4"). El dato mas
    accionable de la ficha no puede quedar como "2026-11-04T17:00:00-04:00" en
    medio de un bloque de logistica: eso no lo lee nadie.

    Si la fecha no se puede interpretar, devuelve dos cadenas vacias y la
    ficha lo omite, en vez de ensuciar con un formato raro.
    """
    if not bruto:
        return "", ""
    from datetime import datetime, timezone

    texto = str(bruto).strip().replace("Z", "+00:00")
    dt = None
    for parseo in (datetime.fromisoformat,):
        try:
            dt = parseo(texto)
            break
        except (ValueError, TypeError):
            continue
    if dt is None:
        return "", ""

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    ahora = datetime.now(timezone.utc)
    dias = (dt - ahora).days
    # "4 nov 2026, 17:00 UTC-4" montado a mano: "%-d" (dia sin cero) es una
    # extension de glibc y NO existe en Windows, donde da
    # "ValueError: Invalid format string". Kyomoto corre en Render (Linux)
    # pero el diagnostico corre en el portatil del usuario, y una función que
    # solo funciona en un sistema no es una función.
    zona = ""
    if dt.utcoffset() is not None:
        total = int(dt.utcoffset().total_seconds() // 60)
        signo = "+" if total >= 0 else "-"
        zona = f" UTC{signo}{abs(total) // 60:02d}"
    cuando = (
        f"{dt.day} {MESES[dt.month - 1]} {dt.year}, "
        f"{dt.hour:02d}:{dt.minute:02d}{zona}"
    )

    if dias < 0:
        return "⚠️ VENCIÓ", cuando
    if dias == 0:
        return "⏰ VENCE HOY", cuando
    if dias == 1:
        return "⏰ Vence mañana", cuando
    if dias <= 10:
        return f"⏰ Vence en {dias} días", cuando
    return f"🗓️ Vence en {dias} días", cuando


def _decision(a: dict) -> str:
    """
    La linea de triage: un vistazo y sabes si abrir el enlace o no.

    Se responde la pregunta que importa al leer un aviso "¿esto me sirve?":
    cuanto queda, cuanto gano y si el margen pasa mi piso. Sin esto habia que
    leer hasta el final para decidir.
    """
    neta = a.get("ganancia_neta_usd")
    margen = a.get("margen_neto_porcentaje")
    if neta is None:
        return ""
    umbral = config.MARGEN_NETO_MIN * 100
    if margen is None:
        return f"Te quedarías <b>{_usd(neta)}</b> netos."
    pasa = "pasa tu piso" if margen >= umbral else "⚠️ por debajo de tu piso"
    return (
        f"Te quedarías <b>{_usd(neta)}</b> netos "
        f"(<b>{margen:.1f}%</b> · {pasa} del {umbral:.0f}%)"
    )


# Abreviaturas de las agencias federales de EE.UU. que mas contratos publican.
# Se usan en la linea del producto, que tiene que caber en una sola linea: el
# nombre completo ("Department of the Air Force / Wright-Patterson AFB")
# duplicaria lo que dice la linea de agencia justo debajo.
_ABREVIATURAS = {
    "department of the air force": "USAF",
    "air force": "USAF",
    "department of the navy": "USN",
    "navy": "USN",
    "naval": "USN",
    "department of the army": "ARMY",
    "army": "ARMY",
    "marine corps": "USMC",
    "department of defense": "DOD",
    "defense logistics agency": "DLA",
    "defense health agency": "DHA",
    "national security agency": "NSA",
    "space force": "USSF",
    "coast guard": "USCG",
    "general services administration": "GSA",
    "general services": "GSA",
    "department of veterans affairs": "VA",
    "department of homeland security": "DHS",
    "department of energy": "DOE",
    "department of agriculture": "USDA",
    "department of commerce": "DOC",
    "department of justice": "DOJ",
    "department of the interior": "DOI",
    "department of transportation": "DOT",
    "department of state": "DOS",
    "national aeronautics and space administration": "NASA",
    "environmental protection agency": "EPA",
    "nuclear regulatory commission": "NRC",
    "national archives and records": "NARA",
    "government publishing office": "GPO",
    "small business administration": "SBA",
    "federal communications commission": "FCC",
    "bureau of prisons": "BOP",
    "drug enforcement administration": "DEA",
    "federal bureau of investigation": "FBI",
    "national science foundation": "NSF",
}

# Palabras que no cuentan para sacar iniciales: "Department of the" no es
# informacion, es relleno.
_RELLENO = {"of", "the", "for", "and", "de", "del", "la", "of"}


def _agencia_corta(agencia) -> str:
    """
    Abreviatura de la agencia para la linea del producto.

    Tres formas, en orden:
      1. La abreviatura conocida del diccionario. Cubre lo que de verdad
         publica contratos en SAM.gov.
      2. Una sigla que ya venga entre parentesis en el propio nombre, que es
         justo como lo escribe SAM.gov: "Department of the Navy (NAVSEA)".
      3. Iniciales de las palabras con contenido. Es la red de seguridad para
         una agencia que no este en el diccionario.

    Sin esto, la linea del producto seria larguisima con el nombre entero y
    mas el nombre entero otra vez en la linea siguiente.
    """
    if not agencia:
        return "GOV"
    texto = str(agencia).strip()
    bajo = texto.lower()

    # 1) diccionario
    for nombre, abreviado in _ABREVIATURAS.items():
        if nombre in bajo:
            return abreviado

    # 2) sigla ya presente entre parentesis
    import re as _re

    m = _re.search(r"\(([A-Z][A-Z0-9&./\- ]{1,14})\)", texto)
    if m:
        return m.group(1).strip()

    # 3) iniciales de las palabras con contenido
    palabras = [
        p for p in _re.findall(r"[A-Za-z]+", bajo)
        if p not in _RELLENO
    ]
    if not palabras:
        return "GOV"
    if len(palabras) == 1:
        return palabras[0][:5].upper()
    return "".join(p[0] for p in palabras[:5]).upper()


def _descripcion_corta(a: dict) -> str:
    """
    Una sola frase con el producto, el modelo, la cantidad y la especificacion
    clave, en ese orden. Todo en un parrafo: el diseno pedido tiene una sola
    linea de descripcion, y partirla en dos obligaba a leer de un bloque al
    otro.
    """
    partes = []
    producto = (a.get("producto") or "").strip()
    if producto:
        partes.append(producto)

    modelo = (a.get("modelo_especifico") or "").strip()
    cantidad = a.get("cantidad_total")
    unidad = (a.get("unidad_medida") or "").strip()

    extras = []
    if modelo:
        extras.append(modelo)
    if cantidad and unidad:
        extras.append(f"{_cantidad(cantidad)} {unidad}")
    elif cantidad:
        extras.append(f"{_cantidad(cantidad)} unidades")

    if extras:
        if partes:
            partes[0] = f"{partes[0]} ({', '.join(extras)})"
        else:
            partes.append("(" + ", ".join(extras) + ")")

    spec = (a.get("especificacion_tecnica_clave") or "").strip()
    if spec:
        if partes:
            partes[0] += f". {spec}"
        else:
            partes.append(spec)

    return ". ".join(partes) if partes else "Sin descripcion publicada."


def _logistica(a: dict) -> str:
    """
    "Entrega Única (City, ST)" o "Multi-Entrega (X ubicaciones)", con el
    empaque detras.

    El numero de destinos es lo que multiplica el coste de la oferta: una
    entrega es un flete y tres son tres, con tres ventanas de entrega
    distintas. Antes este dato no salia en la ficha y solo se descubria al
    montar el RFQ.

    La regla de oro de las direcciones tambien ap aqui: sin ciudad ni
    estado no se afirma que sea una sola entrega ni a donde va. "Entrega
    Única (UNITED STATES)" seria exactamente el error de poner el pais
    como destino, que es lo que ya prohibe el Ship-To del RFQ. Ahi se
    dice el destino tal cual se sabe, sin prometer nada.
    """
    ents = [str(x).strip() for x in (a.get("entregas") or [])
            if str(x).strip()]
    if len(ents) > 1:
        sitio = f"Multi-Entrega ({len(ents)} ubicaciones)"
    elif ents:
        sitio = f"Entrega Única ({ents[0]})"
    else:
        # Sin la lista de direcciones no se conoce el NUMERO de entregas, y
        # sin ese numero no se puede afirmar que sea una sola: "Entrega
        # Única" seria mentir con lo mismo que ya prohibe el Ship-To del
        # RFQ. Se dice el destino tal cual se sabe.
        lugar = str(a.get("lugar_entrega") or "").strip()
        if not lugar or lugar.lower() == "no especificado":
            sitio = "Entrega: No especificada"
        else:
            # SAM.gov lo trae como "City / State / Country". Los dos
            # primeros son la ciudad y el estado, y "City, State" es como
            # se escribe una direccion de verdad: se monta asi y el pais
            # se queda fuera, que para una entrega dentro de EE.UU. no
            # anade nada y solo alarga la linea.
            partes = [p.strip() for p in lugar.split("/") if p.strip()]
            if len(partes) >= 2:
                sitio = f"Destino: {partes[0]}, {partes[1]}"
            else:
                sitio = f"Destino: {lugar}"

    emp = str(a.get("empaque") or "").strip().upper()
    if emp.startswith("MIL-STD"):
        emp_txt = emp
    elif emp == "COMERCIAL":
        emp_txt = "Comercial"
    else:
        # Aqui SI se dice que no se sabe: es el propio usuario quien tiene
        # que mirarlo en el pliego, y callarlo dejaria la linea incompleta.
        emp_txt = "No especificado"
    return f"{sitio} · Empaque: {emp_txt}"


def _usd_texto(valor) -> str:
    """
    Monto con el signo y los decimales, SIN la palabra USD detras.

    El formato pedido escribe "~$85,000.00 USD" y "$74,500.00 USD", o sea el
    texto y la unidad separadas. _usd() devuelve solo "$85,000.00", asi que
    aqui se añade el separador para poder pegarle el " USD" que pide el
    diseno sin que quede pegado.
    """
    if valor is None:
        return "N/E"
    return f"${valor:,.2f}"


_SEPARADOR = "━━━━━━━━━━━━━━━━━━━━"


def _bloque_financiero(a: dict) -> list[str]:
    """
    El resumen financiero en dos columnas alineadas.

    Etiqueta a la izquierda, cifra a la derecha, y la ganancia neta separada
    al final con una raya, porque es el unico numero que importa y el unico
    que sale cerrado.

    Va en <pre> por una razon concreta: sin <pre>, el ancho de una celda es
    el de su contenido mas largo, y en cuanto una etiqueta pasa de la
    siguiente, la cifra baja de linea. Las columnas dejan de alinearse
    justo cuando hay mas cantidad que comparar, que es cuando mas falta
    hacen. En <pre> el ancho lo fija el texto y las columnas se caen
    siempre en el mismo sitio.
    """
    presupuesto = a.get("valor_contrato_usd")
    costo = a.get("costo_total_usd")
    oferta = a.get("precio_oferta_sugerido_usd")
    margen = a.get("margen_neto_porcentaje")

    filas = [
        ("Presupuesto govt.",
         f"~{_usd_texto(presupuesto)} USD" if presupuesto is not None else "N/E"),
        ("Costo proveedor",
         f"~{_usd_texto(costo)} USD" if costo is not None else "N/E"),
        ("Precio a ofertar",
         f"{_usd_texto(oferta)} USD" if oferta is not None else "N/E"),
    ]

    L: list[str] = ["💰 <b>Resumen financiero</b>", "<pre>"]
    for etiqueta, valor in filas:
        L.append(f"{etiqueta:<17}{valor:>18}")
    L.append("\u2500" * 35)
    # El "~" no aparece en la ganancia ni en el precio ofertado: los dos se
    # calculan aqui, no salen de una estimacion del modelo. Poner "~" seria
    # mentir sobre lo unico que sale cerrado.
    L.append(f"{'GANANCIA NETA':<17}{_usd_texto(a.get('ganancia_neta_usd')):>18}")
    if margen is not None:
        L.append(f"{'Margen neto':<17}{f'{margen:.1f}%':>18}")
    L.append("</pre>")
    return L


def _bloque_escenarios(a: dict) -> list[str]:
    """
    Los tres escenarios tacticos (100% / 97% / 95% del presupuesto), con su
    precio, su ganancia neta y su margen, ya con el factoring descontado.

    Va en su PROPIO <pre>, justo DESPUES del resumen financiero. No se funde
    con el de arriba porque son dos preguntas distintas: el resumen dice lo
    que hay, la tabla dice lo que se puede hacer con ello. Mezclarlas en una
    sola tabla obligaria a leer dos cosas como si fueran la misma, y el
    lector tiene diez segundos.

    Se pone despues (nunca antes) a proposito: test_formato mide el primer
    <pre> del mensaje para comprobar que las columnas del resumen cuadran,
    y si este bloque se adelantara, esa medida se estaria haciendo sobre la
    tabla equivocada.

    Sin datos no hay bloque. Una tabla con "N/E" en cada celda no ayuda a
    decidir: estorba.
    """
    import sensibilidad

    filas = a.get("escenarios_oferta") or sensibilidad.escenarios(
        a.get("valor_contrato_usd"), a.get("costo_total_usd"))
    pintadas: list[str] = []
    for f in filas or []:
        try:
            pintadas.append(
                f"{f['pct']:g}%".ljust(9)
                + _usd_texto(f["precio"]).rjust(12)
                + _usd_texto(f["ganancia_neta"]).rjust(13)
                + f"{f['margen']:.1f}%".rjust(8))
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            # Una fila mal formada no tira el bloque entero: se salta.
            continue
    if not pintadas:
        return []

    L: list[str] = ["📊 <b>Escenarios de oferta (sensibilidad)</b>", "<pre>",
                    f"{'Escenario':<9}{'Precio':>12}"
                    f"{'Ganancia':>13}{'Margen':>8}"]
    L.extend(pintadas)
    L.append("</pre>")
    # El tipo de factoring se escribe AQUI en vez de hardcodear 3.5%: sale de
    # config, que lo lee del entorno. Si el operador cambia FACTORING_PCT,
    # la nota cambia con el y no se queda mintiendo en la ficha.
    L.append(
        f"<i>Factoring dinámico {config.FACTORING_PCT * 100:g}% descontado "
        "en cada escenario · ganancia neta sobre el precio ofertado · "
        "base: presupuesto govt.</i>")
    return L


def _bloque_precios(a: dict) -> list[str]:
    """
    El historial de adjudicaciones federales para la clase del producto.

    Va en su PROPIO <pre>, detras de los escenarios y antes de la
    estrategia: los escenarios dicen lo que se puede hacer con ESTE
    presupuesto, esto dice como se ha comportado el mercado por fuera, y
    la estrategia se decide con las dos cosas encima de la mesa.

    Sin datos no hay bloque, igual que en los escenarios. Un historial
    vacio no ayuda a decidir: estorba, y ademas ocupa uno de los trozos
    de 4096 que la ficha ya no tiene de sobra.

    La rotulacion es la mitad del trabajo aqui. Lo que devuelve la API son
    MONTOS DE CONTRATO, no precios unitarios, y una linea que diga
    "precio historico: $127,849" dejaria al cliente creyendo que esa es la
    cifra por unidad. Por eso la etiqueta es "Monto medio", la nota de
    abajo lo dice con palabras, y la comparacion va contra el presupuesto
    (que tambien es un monto de contrato) y no contra un precio unitario:
    solo asi la comparacion es de manzanas con manzanas.
    """
    d = a.get("precios_historicos")
    if not isinstance(d, dict) or not d or d.get("sin_datos"):
        return []

    def _mercado(v) -> str:
        # Sin decimales a proposito. Son agregados de una clase entera y
        # escribir "$127,849.37" promete una precision que el dato no
        # tiene: los centimos ahi son ruido con apariencia de exactitud.
        try:
            return "${:,.0f}".format(float(v))
        except (TypeError, ValueError):
            return "N/E"

    def _cortar(texto: str, limite: int) -> str:
        # Se corta en un espacio y no a lo bruto: "SISTEM COMPONEN" a
        # media palabra no se lee, y una ficha que hay que descifrar no
        # ayuda a decidir en diez segundos.
        if len(texto) <= limite:
            return texto
        corte = texto.rfind(" ", 0, limite)
        if corte < 20:
            corte = limite
        return texto[:corte].rstrip() + "…"

    def _num(v):
        # Un campo que venga como texto no puede tumbar la ficha entera:
        # se descarta ese dato y el resto se pinta igual.
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return f if f == f and abs(f) != float("inf") else None

    meses = d.get("ventana_meses") or 0
    if not isinstance(meses, (int, float)):
        meses = 0
    filas: list[tuple[str, str]] = []

    criterio = str(d.get("criterio") or "").strip()
    if criterio:
        filas.append(("Criterio", criterio))
    clase = " ".join(str(d.get("psc_nombre") or "").split())
    if clase:
        filas.append(("Clase", _cortar(clase, 56)))
    premios = _num(d.get("premios"))
    if premios:
        filas.append((f"Premios {int(meses)}m" if meses else "Premios",
                      f"{int(premios):,}"))
    media = _num(d.get("monto_medio_usd"))
    if media is not None:
        filas.append(("Monto medio", _mercado(media)))
    minimo = _num(d.get("monto_min_usd"))
    maximo = _num(d.get("monto_max_usd"))
    if minimo is not None and maximo is not None:
        filas.append(("Rango",
                      f"{_mercado(minimo)} - {_mercado(maximo)}"))

    ultimo = d.get("ultimo") if isinstance(d.get("ultimo"), dict) else {}
    monto_ultimo = _num(ultimo.get("monto_usd"))
    if monto_ultimo is not None:
        linea = _mercado(monto_ultimo)
        if ultimo.get("fecha"):
            linea += f" · {str(ultimo['fecha'])[:10]}"
        filas.append(("Último premio", linea))

    tendencia = str(d.get("tendencia") or "")
    if tendencia and tendencia != "SIN_DATOS":
        pct = _num(d.get("ultimo_vs_media_pct"))
        linea = tendencia
        if pct is not None:
            linea += f" ({pct:+.1f}% vs media)"
        filas.append(("Tendencia", linea))

    top = [str(x.get("nombre") or "").strip()
           for x in (d.get("contratistas") or [])
           if isinstance(x, dict) and str(x.get("nombre") or "").strip()]
    if top:
        filas.append(("Contratistas", _cortar(" · ".join(top[:3]), 62)))

    # La comparativa pedida: el presupuesto de ESTE aviso contra lo que el
    # gobierno paga por la clase. Los dos son montos de contrato, asi que
    # la razon significa algo. Sin media no se pinta: un "0.66x" sin que
    # haya una media detras seria un numero inventado.
    presupuesto = _num(a.get("valor_contrato_usd"))
    if presupuesto and media and media > 0:
        filas.append(("Vs presupuesto",
                      f"{_mercado(presupuesto)} "
                      f"({presupuesto / media:.2f}x la media)"))

    if not filas:
        return []

    L: list[str] = ["📈 <b>Inteligencia de Mercado (USAspending)</b>", "<pre>"]
    for etiqueta, valor in filas:
        L.append(f"{etiqueta:<17}{valor}")
    L.append("</pre>")
    L.append(
        f"<i>Montos de contrato, no precios unitarios · USAspending.gov "
        f"/ FPDS · ventana {int(meses) or '?'} meses · "
        f"fuente: {str(d.get('fuente') or 'USAspending.gov')}</i>")
    return L


def _bloque_distribuidores(d: dict) -> list[str]:
    """
    Los 3 distribuidores candidatos, cada uno con su busqueda de verificacion.

    Cada nombre lleva su enlace de Google, porque el nombre SOLO es una
    sugerencia hasta que se abre el enlace. Kyomoto no muestra ni correo ni
    telefono: no hay forma de comprobar un contacto generado por un modelo, y
    escribir a una direccion inventada hace que el cliente queme su
    reputacion con la empresa equivocada. El nombre es barato de comprobar y
    el enlace lo deja comprobar en un clic.

    Si no hay candidatos de confianza, se degrada a la busqueda general, que
    es lo que hay. Nunca se muestra un bullet vacio.
    """
    L = ["🏭 <b>Distribuidores a verificar (USA)</b>"]
    # El Ship-To, para que se vea DE DONDE sale el orden de la lista. Sin
    # esta linea el lector ve unos nombres antes que otros y no sabe si es
    # una recomendacion o una casualidad; con ella, sabe que es por region.
    _dest = d.get("destino") or {}
    _sitio = ", ".join(x for x in (_dest.get("ciudad"), _dest.get("estado"))
                       if x)
    if _sitio:
        _linea = f"📍 Ship-To: {_esc(_sitio)}"
        if _dest.get("region"):
            _linea += f" · Región: {_esc(_dest['region'])}"
        L.append(_linea)
        if d.get("ordenado_por_cercania"):
            L.append("<i>Ordenados por cercanía a la región del destino "
                     "(FOB Destination).</i>")
    candidatos = d.get("candidatos") or []
    if not candidatos:
        etiqueta, url = d["principal"]
        L.append(f'<a href="{_esc(url)}">{_esc(etiqueta)}</a>')
        L.append("")
        L.append("<i>Sin candidatos de confianza para este producto: "
                 "usa la búsqueda general.</i>")
        return L

    for n, c in enumerate(candidatos, 1):
        linea = f'{n}. <a href="{_esc(c["url"])}"><b>{_esc(c["nombre"])}</b></a>'
        if c.get("tipo"):
            linea += f' <i>({_esc(c["tipo"])})</i>'
        L.append(linea)
        if c.get("porque"):
            L.append(f'   <i>{_esc(c["porque"][:150])}</i>')

    L.append("")
    L.append("<i>Nombres sugeridos: ábrelos y confirma que venden este "
             "producto antes de escribir. Kyomoto no da correos ni teléfonos "
             "porque no puede verificarlos.</i>")
    return L


# =====================================================================
# RFQ LISTO PARA ENVIAR (COPY-PASTE)
# =====================================================================
#
# El correo va dentro de <pre>: en Telegram eso ES el bloque de codigo, se
# copia de un toque y lo que sale es texto plano. Por eso dentro del <pre>
# no se pone ni un <b> ni un <i>: si fuera asi, al pegar el correo en el
# gestor de correo llegarian las etiquetas pegadas al texto.
#
# Va dirigido al distribuidor #1 de la lista (el geo-matched de la Fase 3),
# pero sin linea "To:": Kyomoto no inventa correos, y la razon esta escrita
# en _bloque_distribuidores. Quien recibe la ficha pega la direccion que el
# mismo verifico en la web del distribuidor. Por eso no hay ni un "@" en el
# mensaje entero, que es ademas lo que comprueban test_fase3 y
# test_cadena_distribuidores.
_MESES_EN = ("January", "February", "March", "April", "May", "June",
             "July", "August", "September", "October", "November", "December")

# Mismo patron que pdf_generator._RE_NSN. No se importa ese modulo porque
# arrastra reportlab a un aviso de Telegram que tiene que salir rapido.
_RE_NSN = re.compile(r"\b(\d{4}-\d{2}-\d{3}-\d{4})\b")

# "P/N 6140-01", "PN: 12345", "Part No. AB-12". Exige un separador (":" o
# "#" o un espacio) detras de la abreviatura: sin eso, "PN" se engancharia a
# cualquier palabra que simplemente empiece por esas dos letras.
_RE_PARTE = re.compile(
    r"\b(?:P\s*/\s*N|PN|Part\s*(?:No\.?|Number))\s*(?:[:#]\s*|\s+)"
    r"([A-Za-z0-9][A-Za-z0-9._/-]{2,})", re.IGNORECASE)

# Referencias a documentos anexos: "Attachment 0002", "Attachment IV",
# "Annex B", "Exhibit 3", "Schedule A", "Addendum 2", "Statement of Work".
# Exige SIEMPRE el numero, el numero romano o la letra: sin eso, un
# "attachments are included" de camino legal en cualquier aviso de SAM.gov
# pintaria una linea de anexo en un aviso que no tiene ninguno.
_RE_ANEXO = re.compile(
    r"\b(?:Attachment\s*(?:No\.?|#|:)?\s*(?:\d{1,4}|[IVXLC]{1,7})"
    r"|Annex\s+[A-Z0-9]"
    r"|Exhibit\s+[A-Z0-9]"
    r"|Schedule\s+[A-Z0-9]"
    r"|Addendum\s+\d{1,2}"
    r"|Statement\s+of\s+Work)\b", re.IGNORECASE)

# "SOW" aparte y SENSIBLE A MAYUSCULAS: en minusculas "sow" es el verbo
# sembrar, y una licitacion de repuestos puede hablar de semillas.
_RE_SOW = re.compile(r"\bSOW\b")

# Palabras que delatan texto en castellano en un campo que debia venir en
# ingles de SAM.gov. Es la MISMA guarda que pdf_generator.texto_en_espanol y
# con el mismo umbral de DOS aciertos distintos: un texto ingles de material
# industrial puede traer una palabra de paso, y tirar por castellano un
# campo que es ingles seria peor que el problema que se arregla.
#
# NO se importa pdf_generator: arrastra reportlab a un aviso de Telegram que
# tiene que salir rapido. Igual que con _RE_NSN, se replica el patron aqui.
#
# Las voces tecnicas de la segunda mitad no estan de adorno. El prompt le
# pide a Gemini "producto en espanol claro" y de la especificacion tecnica
# no dice nada, asi que esa sale a veces en castellano, y los fixtures de
# este propio repo lo demuestran:
#
#   "Acero fundido, sellos mecanicos"     -> con la lista corta, 0 aciertos
#   "Dureza 60 HRC, acero <b>inox</b>"    -> y pasaban al correo
_RE_ESPANOL = re.compile(
    r"\b(de|del|la|el|los|las|un|una|y|o|para|que|como|"
    r"cantidad|descripci[oó]n|especificaci[oó]n|suministro|entrega|"
    r"pedido|requisitos?|pliegos?|lote|lotes|unidades?|env[ií]o|"
    r"embalaje|garant[ií]a|cl[aá]usula|n[uú]mero|"
    r"solicitud|cotizaci[oó]n|rodamientos?|expediente|licitaci[oó]n|"
    r"adquisici[oó]n|protecci[oó]n|suministros?|"
    r"acero|fundidos?|sellos?|mec[aá]nicos?|dureza|norma|empaque|militar|"
    r"bater[ií]as?|arranque|v[aá]lvulas?|mangueras?|torniller[ií]a|"
    r"soldadura|poleas?|engranajes?|frenos?|radiadores?|"
    r"fabricantes?|certificados?|certificaci[oó]n|conformidad|calidad|"
    r"inspecci[oó]n|dise[nñ]os?|clase|clases|"
    r"productos?|piezas?|precios?|costos?|"
    r"remisi[oó]n|expedici[oó]n|transporte|etiquetado|facturaci[oó]n|"
    r"aceptaci[oó]n|compra)\b", re.IGNORECASE)

# Firma del RFQ, tal cual la pidio el cliente. SIN el EIN: es un dato
# fiscal que el distribuidor no necesita para cotizar, y este correo se
# copia y pega en bandejas ajenas. La empresa se identifica igual con el
# nombre, el cargo y la ciudad, que es lo que va en la firma.
#
# El </pre> cierra justo detras de la ultima linea, que ahora es la
# ciudad. Ver el final de _bloque_rfq.
FIRMA_RFQ = ("Bastian Cordero\n"
             "Managing Member | L.A.M.B Logistics LLC\n"
             "Albuquerque, NM 87110")


def _fecha_ingles(bruto) -> str:
    """
    La fecha de cierre como va en un correo: "November 4, 2026, 17:00 UTC-04".

    No se puede reutilizar _fecha_legible, que devuelve "4 nov 2026": el RFQ
    esta en ingles comercial y una fecha en espanol en medio de un correo en
    ingles es justo lo que la politica de cero espanol no permite.

    Si la fecha no se lee, devuelve vacio y el bloque omite la linea entera.
    Una fecha mal leida es peor que ninguna, porque contra ella cotiza el
    distribuidor.
    """
    if not bruto:
        return ""
    from datetime import datetime, timezone

    texto = str(bruto).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(texto)
    except (ValueError, TypeError):
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    cuando = f"{_MESES_EN[dt.month - 1]} {dt.day}, {dt.year}"
    if dt.hour or dt.minute:
        # La hora solo si la trae el aviso. Una fecha de solo dia pinta
        # "00:00 UTC+00" y eso es ruido que el distribuidor lee como un
        # cierre a medianoche que no existe.
        zona = ""
        if dt.utcoffset() is not None:
            total = int(dt.utcoffset().total_seconds() // 60)
            signo = "+" if total >= 0 else "-"
            zona = f" UTC{signo}{abs(total) // 60:02d}"
        cuando += f", {dt.hour:02d}:{dt.minute:02d}{zona}"
    return cuando


def _fecha_cotizacion(bruto, dias: int = 5) -> str:
    """
    La fecha limite para que el distribuidor mande el precio: cierre - `dias`.

    Son cinco dias de calendario, no dos. Con dos el distribuidor responde
    el ultimo dia y no queda tiempo para terminar la oferta federal con sus
    cifras; con cinco hay margen para una ronda de preguntas. La fecha
    CONCRETA va en el correo ("by November 4, 2026"), porque un plazo
    relativo obliga al distribuidor a restar el cierre el mismo, y si el
    cierre no esta en el correo no puede restarlo.

    Devuelve "" cuando no se puede calcular, que es cuando la fecha no se
    lee o cuando ya habria pasado: una fecha limite en el pasado no es un
    plazo, es una mentira, y el distribuidor la descubre al responder.
    """
    if not bruto:
        return ""
    from datetime import datetime, timedelta, timezone

    texto = str(bruto).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(texto)
    except (ValueError, TypeError):
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    limite = dt - timedelta(days=dias)
    if limite.date() < datetime.now(timezone.utc).date():
        return ""
    return f"{_MESES_EN[limite.month - 1]} {limite.day}, {limite.year}"


def _identificador_tecnico(a: dict) -> str:
    """
    NSN o numero de parte escrito en el aviso, o el modelo exacto si no hay.

    Nada de esto se inventa: un numero de parte fabricado hace que el
    distribuidor cotice una pieza que no es, y el que pierde el tiempo es el
    cliente. Se recorre todo buscando un NSN antes que un PN, porque el NSN
    es el identificador que el proveedor puede buscar sin preguntar nada.

    OJO: NO se mira "contacto". Ese campo trae el correo del oficial de
    contratacion, y de ahi saldria un "@" que tira los tests de la ficha y,
    sobre todo, un destinatario que no es el distribuidor.
    """
    textos = [str(a.get(c) or "")
              for c in ("especificacion_tecnica_clave", "modelo_especifico",
                        "title")]

    for texto in textos:
        m = _RE_NSN.search(texto)
        if m:
            return f"NSN {m.group(1)}"
    for texto in textos:
        m = _RE_PARTE.search(texto)
        if m:
            return f"P/N {m.group(1)}"
    # El modelo tal cual, sin etiqueta inventada: es lo unico que queda y
    # sigue identificando la pieza ante el distribuidor.
    return str(a.get("modelo_especifico") or "").strip()


def _en_espanol(bruto) -> bool:
    """
    True si el texto parece estar en castellano.

    No es un traductor, es una puerta. El RFQ es un documento en ingles
    comercial que va a un distribuidor de EE.UU.: si el campo que hay que
    inyectar llega en espanol, NO se inyecta y el hueco se queda vacio,
    igual que ya se hace con la fecha que no se pudo leer. Meter una
    traduccion inventada seria peor que no meter nada, porque el mayorista
    cotizaria contra un texto que nadie en L.A.M.B. escribio.

    Umbral de DOS aciertos distintos, el mismo de
    pdf_generator.texto_en_espanol y por el mismo motivo: un texto ingles
    sobre material industrial trae palabras de paso ("Revision C", "Plan
    A"), y con un solo acierto tirar un campo ingles seria peor que dejar
    pasar un castellano.
    """
    limpio = " ".join(re.sub(r"<[^>]+>", " ", str(bruto or "")).split())
    if not limpio:
        return False
    return len(set(m.group(0).lower()
                   for m in _RE_ESPANOL.finditer(limpio))) >= 2


# Cuantos entran en una sola linea del correo. Tres, y no mas: un lote de
# veinte numeros de parte no se cotiza por un mensaje de Telegram, se
# cotiza contra su anexo, y si quedan mas de tres es justamente porque hay
# un anexo que mostrar en la linea de al lado.
_MAX_IDENTIFICADORES = 3
_MAX_ANEXOS = 2
# Caracteres por encima de los cuales "modelo_especifico" ya no puede ser un
# codigo: un modelo OEM es un token corto, y mas que eso es una frase. Se
# usa igual que el corte del titulo en el asunto.
_MAX_MODELO = 40
# Tope de columnas del bloque del correo, el mismo que el del resto del
# mensaje. Dentro de <pre> no hay wrap: una linea de 110 caracteres en un
# movil obliga a desplazar para leerla entera.
_MAX_ASUNTO = 90
# Corte de SIEMPRE del titulo dentro del asunto. El codigo y la solicitud
# van por delante y no se tocan; el titulo es el unico que cede.
_MAX_TITULO_ASUNTO = 40


def _descripcion_oficial(a: dict) -> str:
    """
    El texto oficial de la licitacion, si esta cacheado en store.

    Esta funcion existe porque el NSN de las licitaciones tecnicas no esta
    en el titulo. Un aviso de DLA o de aviacion se titula "BATTERY,
    AIRCRAFT" o "BUSHING, TUBE" y el codigo esta en el cuerpo ("NSN
    1650-01-672-3405: ..."). Hasta ahora ese cuerpo no se leia en ninguna
    parte, el campo salia con el modelo generico o vacio, y el distribuidor
    tenia que devolver el RFQ para preguntar de que pieza hablamos. La
    descripcion es "el texto de la licitacion de SAM.gov", que es justo lo
    que hay que buscar.

    POR QUE SE LEE AQUI Y NO SE GUARDA EN EL ANALISIS: el texto ya esta
    cacheado por el barrido (store.cache_descripcion) ANTES de llamar a
    analizar, y volver a meterlo en el JSON del analisis duplicaria decenas
    de kilobytes que ya estan en su sitio. Y vale para todo el que
    renderiza: el aviso del barrido, /pdf sobre un analisis guardado la
    semana pasada o una ficha suelta. Metido en el JSON, los analisis ya
    guardados no lo tendrian nunca.

    NO PUEDE TUMBAR NADA. Sin notice_id, sin store o con la base cerrada se
    devuelve "" y se sigue cotizando con lo que si esta en el aviso: un
    fallo de cache no puede tirar un mensaje que ya se analizo bien.

    El texto se devuelve CRUDO, sin depurar: quien lo parsea es
    _identificadores_tecnicos, y alli la guarda contra los correos del aviso
    esta puesta en el sitio donde de verdad falla, que es en la captura del
    codigo, no quitando texto que todavia no se sabe si es util.
    """
    nid = str(a.get("notice_id") or "").strip()
    if not nid:
        return ""
    try:
        import store
        return str(store.leer_descripcion(nid) or "")
    except Exception:
        return ""


def _es_modelo_oem(modelo: str) -> bool:
    """
    True si modelo_especifico tiene forma de codigo OEM y no de frase.

    Hace falta porque el modelo solo se pinta JUNTO a un NSN si aporta.
    "Part / Model: NSN 1650-01-672-3405, Generic Description Pending OEM"
    le daria al mayorista dos formas de llamarse a la misma pieza, y la que
    estaria delante seria la inutil. Con codigo y modelo generico se
    mantiene la prioridad del NSN; con codigo y modelo bueno, los dos.

    Dos reglas, y ninguna de las dos es un traductor:

      - Ha de llevar DIGITO. Un modelo es un numero de modelo, y los
        suyos lo llevan: "S0594DU0500-S1", "XYZ-1", "Dell Latitude 5450".
        Lo que no lo lleva es justo lo que no queremos: "Generic
        Description Pending", "Not specified", "N/A", "".
      - Nada mas largo que _MAX_MODELO. Un codigo es un token; una linea
        de media pagina es una descripcion, por muy en ingles que este.

    El castellano no se comprueba aqui: lo despacha _en_espanol en el
    momento de pintar, que es donde se decide si algo entra en un correo
    en ingles, y mezclar las dos puertas en una solo deja pasar casos.
    """
    m = str(modelo or "").strip()
    if not m or len(m) > _MAX_MODELO:
        return False
    return re.search(r"\d", m) is not None


def _identificadores_tecnicos(a: dict) -> list[str]:
    """
    TODOS los NSN y numeros de parte escritos en el aviso, no solo el primero.

    _identificador_tecnico devuelve el mejor UNO. Un aviso de consumibles o
    de repuestos trae una LISTA: un NSN y un P/N por linea, a veces tres o
    cuatro en la misma especificacion, y quedarse con el primero hace que
    el mayorista cotice la pieza A sin enterarse de que se piden B y C.

    Orden y reglas, iguales que en la version singular:

      - NSN antes que P/N. El NSN es el identificador que el proveedor
        busca sin preguntar nada, y por eso se recorre primero.
      - Cada codigo aparece UNA vez aunque este escrito en dos campos: el
        mismo "P/N AB-12345" en la especificacion y en el titulo es la
        misma pieza, y repetirlo no informa nada.
      - Si no hay ni NSN ni P/N, el modelo tal cual. Sin etiqueta
        inventada: con un hueco no se cotiza, y una descripcion vale mas
        que nada.
      - Si SI los hay, el modelo va DETRAS de ellos y solo si es un
        codigo en regla (ver _es_modelo_oem). El campo se llama Part /
        Model y las dos vistas de la misma pieza le sirven al mayorista:
        el NSN para buscarlo en su sistema, el modelo para cruzarlo con
        el del fabricante. Con un modelo que es una frase, no.
      - NUNCA se mira "contacto". Ese campo trae el correo del oficial de
        contratacion: de ahi saldria un "@" que tira los tests de la ficha
        y, sobre todo, un destinatario que no es el distribuidor.
      - Un correo tampoco vale como codigo aunque venga escrito dentro del
        texto que si se lee: la descripcion oficial trae el "Part No."
        pegado a la firma del oficial, y detras de la captura hay una "@".

    CUATRO fuentes y no tres: ademas de los tres campos cortos, la
    descripcion OFICIAL de SAM.gov (ver _descripcion_oficial). Es la que
    faltaba en las licitaciones tecnicas, porque ahi el titulo es generico
    ("BATTERY, AIRCRAFT") y el NSN solo esta en el cuerpo. Entra la
    ULTIMA: si el codigo ya esta escrito en un campo corto, ese manda.

    Se quita la puntuacion FINAL del codigo, que _RE_PARTE se come porque su
    clase de caracteres incluye el punto: "P/N AB-12345." escrito a final
    de frase entra entero, y en el correo eso se lee "P/N AB-12345., P/N
    CD-67890.", que es una referencia que el mayorista no puede buscar tal
    cual. Solo se tocan los ultimos caracteres: un punto interno sigue
    siendo parte del codigo ("MIL-PRF-8171." pierde el punto, "AB.12345"
    lo conserva).

    INVARIANTE, congelado por test: el primer elemento que devuelve esta
    funcion es lo que devuelve _identificador_tecnico, visto desde el mismo
    lado de la puntuacion, mientras las dos lean los mismos campos. Como
    aqui ademas se lee la descripcion oficial y alla no, si la descripcion
    trae un NSN que en los tres campos cortos no esta, sale el NSN aqui y
    no alla. Es el acierto, y sigue respetando la regla que comparten: el
    NSN manda sobre el P/N.
    """
    textos = [str(a.get(c) or "")
              for c in ("especificacion_tecnica_clave", "modelo_especifico",
                        "title")]
    textos.append(_descripcion_oficial(a))
    salida: list[str] = []
    vistos: set[str] = set()

    for patron, etiqueta in ((_RE_NSN, "NSN"), (_RE_PARTE, "P/N")):
        for texto in textos:
            for m in patron.finditer(texto):
                # Un correo NO es un codigo. _RE_PARTE se come la parte
                # izquierda de uno ("Part No. john.smith@af.mil" captura
                # "john.smith", porque la clase no lleva "@") y ese supuesto
                # codigo acabaria impreso en el RFQ como si fuera OEM: eso
                # es inventar un numero de parte, que es la mentira que este
                # repo no se permite, y el que pierde el tiempo buscandolo
                # despues es el mayorista. Si justo DETRAS de la captura hay
                # una "@", era un correo.
                if texto[m.end():m.end() + 1] == "@":
                    continue
                token = f"{etiqueta} {m.group(1)}".rstrip(" .,;:")
                if token and token.lower() not in vistos:
                    vistos.add(token.lower())
                    salida.append(token)

    # --- Lo que el propio analisis LEO de la descripcion y los adjuntos --
    # El "nsn" y los "numeros_parte" que trae el analisis, ya validados en
    # gemini_analyzer: el NSN tiene que tener forma 4-2-3-4 de 13 digitos
    # y los gatillos van con vocabulario cerrado. Van DETRAS de lo que
    # sale del texto oficial, que es el que manda, y ANTES del modelo:
    # si hay un NSN leido no hay razon para pintar el modelo en su lugar.
    #
 # Aportan algo que el regex de arriba no puede ver: los adjuntos. El
    # extractor solo lee la descripcion cacheada, y un NSN que esta en el
    # PDF del SOW pero no en el cuerpo del aviso solo lo trae el modelo.
    # Si la descripcion no esta cacheada (avisos antiguos), son ademas la
    # unica fuente, y sin ellos el Part / Model saldria vacio en una
    # licitacion tecnica que si tiene codigo.
    _leidos: list[tuple[str, str]] = []
    if str(a.get("nsn") or "").strip():
        _leidos.append((str(a["nsn"]).strip(), "NSN"))
    for _pn in (a.get("numeros_parte") or []):
        if str(_pn or "").strip():
            _leidos.append((str(_pn).strip(), "P/N"))
    for _valor, _etiqueta in _leidos:
        _token = f"{_etiqueta} {_valor}".rstrip(" .,;:")
        if _token.lower() not in vistos:
            vistos.add(_token.lower())
            salida.append(_token)

    modelo = str(a.get("modelo_especifico") or "").strip()

    if not salida:
        # Sin codigos el modelo es lo unico que hay, y se pinta sea o no un
        # codigo en regla: mejor una descripcion que un hueco vacio.
        if modelo:
            salida.append(modelo)
    elif modelo and _es_modelo_oem(modelo):
        # Con codigos, el modelo entra DETRAS de ellos. Los tres casos de
        # "ya esta dicho" se comprueban con las etiquetas con las que el
        # codigo habria salido antes: si la especificacion trae
        # "P/N AB-12345" y el modelo es "AB-12345" es la misma pieza, y
        # repetirla no le informa nada a nadie.
        etiquetas = (modelo.lower(), f"p/n {modelo.lower()}",
                     f"nsn {modelo.lower()}")
        if not any(e in vistos for e in etiquetas):
            salida.append(modelo)

    return salida


def _referencias_anexo(a: dict) -> list[str]:
    """
    Las referencias EXACTAS a los documentos anexos de la licitacion.

    Un lote consolidado no se describe en la tabla: la tabla dice "1 LOT" y
    el desglose entero esta en el anexo. Lo que el mayorista necesita no es
    una parrafada sobre "el documento adjunto", es el nombre con el que
    figura en SAM.gov para pedirlo o para buscarlo. Por eso se devuelve el
    texto tal cual, sin traducir y sin reinterpretar: "Attachment 0002",
    "Attachment IV", "SOW", "W519TC27QA012_Attachment0002.pdf".

    Dos fuentes, y ninguna cuesta una llamada de red:

      1. a["anexos"], los nombres de resourceLinks tal como los pone
         gemini_analyzer en el propio analisis. resourceLinks viaja ya en
         la respuesta del search, que se pide para el barrido.
      2. Las referencias escritas en los campos oficiales del aviso, que
         es por donde llegan las licitaciones que hablan del "Attachment IV"
         en el titulo.

    Los nombres de fichero NO se pasan por _en_espanol: son identificadores,
    igual que un NSN o un P/N. "Descripcion_del_servicio.pdf" traducido deja
    de ser el nombre del fichero, y un anexo al que no se puede llamar por
    su nombre no sirve de nada.
    """
    salida: list[str] = []
    vistos: set[str] = set()

    def _meter(texto: str) -> None:
        limpio = " ".join(str(texto or "").split())
        if limpio and limpio.lower() not in vistos:
            vistos.add(limpio.lower())
            salida.append(limpio)

    for crudo in (a.get("anexos") or []):
        if isinstance(crudo, str):
            _meter(crudo)
        elif isinstance(crudo, dict):
            _meter(crudo.get("nombre") or crudo.get("name")
                   or crudo.get("filename") or "")

    for campo in ("especificacion_tecnica_clave", "title",
                  "modelo_especifico"):
        texto = str(a.get(campo) or "")
        if not texto:
            continue
        for patron in (_RE_ANEXO, _RE_SOW):
            for m in patron.finditer(texto):
                _meter(m.group(0))
    return salida


def _cortar_palabra(texto: str, limite: int) -> str:
    """
    Corta en un limite, pero en el borde de una palabra.

    "Batteries, Lead-Acid, 12 Volt, Group 31," cortado a 40 a secas deja el
    asunto del correo a media frase con la coma colgando, y eso se lee como
    un error de copia. Aqui corta en el ultimo espacio y cierra con puntos.
    """
    if len(texto) <= limite:
        return texto
    corte = texto[:limite]
    espacio = corte.rfind(" ", 15)
    if espacio > 15:
        corte = corte[:espacio]
    return corte.rstrip(" ,;-.") + "..."


def _bloque_rfq(a: dict, d: dict) -> list[str]:
    """
    El RFQ en ingles comercial estadounidense, listo para copiar y pegar,
    con el distribuidor #1 de la lista.

    Se arma SOLO con datos que ya estan en la ficha: solicitud, especificacion
    tecnica, cantidad, cierre, Ship-To y el primer candidato geo-matched. No
    hay ninguna llamada a Gemini por detras, y por eso la firma, el EIN y las
    cantidades no pueden salir inventados por un modelo.

    Todo el correo, desde "Subject:" hasta "EIN: 32-0868469", va DENTRO de
    <pre> y como texto plano, para que lo que se copia sea el correo entero
    y no un monton de etiquetas HTML pegadas. FUERA del <pre> solo puede
    haber cosas del bot: el rotulo de la seccion y la nota de verificacion.
    Ni el cierre de Kyomoto, ni la mascota, ni ninguna advertencia se
    cuelan dentro, y el </pre> cierra justo detras de la firma. _trocear
    mueve el bloque entero, asi que eso se cumple aunque el mensaje pase de
    4096 y haya que trocearlo.

    Los campos tecnicos salen de datos OFICIALES y en ingles: Item del
    titulo de SAM.gov, Part / Model de los NSN y numeros de parte escritos
    en el aviso (TODOS ellos, no solo el primero) y Attachment de los
    anexos. El unico campo que puede llegar en castellano es
    especificacion_tecnica_clave, porque el prompt no le fija idioma, y si
    lo trae NO se inyecta: el hueco se queda vacio, igual que con una
    fecha ilegible.

    Nunca se pinta un campo vacio ni una linea de relleno: si falta la fecha
    se omite el cierre, si falta el destino no se nombra destino ninguno, y
    si no hay candidatos el saludo es generico. Un RFQ con datos de relleno
    hace que el distribuidor responda mal una vez y no responda a la segunda.
    """
    # --- Con quien se habla -----------------------------------------------
    candidatos = d.get("candidatos") or []
    nombre = str((candidatos[0] if candidatos else {}).get("nombre")
                 or "").strip()[:40]
    saludo = f"Dear {nombre} Sales Team," if nombre else "Dear Sales Team,"

    # --- Que se cotiza -----------------------------------------------------
    # Los cuatro campos tecnicos salen de los datos OFICIALES y en ingles.
    # El titulo lo pone SAM.gov; los identificadores y las referencias a
    # anexos son codigos, que no tienen idioma; la especificacion tecnica es
    # la UNA que puede traer castellano, porque el prompt le pide a Gemini
    # "producto en espanol claro" y de la especificacion no fija idioma. Si
    # la trae en espanol NO se inyecta: un correo en ingles con una linea en
    # castellano no lo lee el mayorista, y traducirla seria inventar el dato
    # tecnico que despues se cotiza.
    #
    # Y el corte es por borde de PALABRA y no a la letra: un [:140] deja
    # "MIL-PRF-" a media referencia, y una referencia a media no sirve para
    # buscar nada.
    # OJO: el numero de solicitud se LEE del analisis pero NO se pinta en
    # el correo. Ver el comentario del asunto mas abajo: es una decision de
    # confidencialidad de la oferta, no un dato que se haya olvidado.
    titulo = str(a.get("title") or "").strip()
    if _en_espanol(titulo):
        titulo = ""
    titulo = _cortar_palabra(titulo, 120)
    identidades = [x for x in _identificadores_tecnicos(a)
                   if not _en_espanol(x)]
    anexos = _referencias_anexo(a)
    spec = str(a.get("especificacion_tecnica_clave") or "").strip()
    if _en_espanol(spec):
        spec = ""
    spec = _cortar_palabra(spec, 140)
    fecha = _fecha_ingles(a.get("limite"))
    # La fecha en la que hay que tener el precio del distribuidor: cinco
    # dias de calendario ANTES del cierre, para que quede margen para una
    # ronda de preguntas antes de cerrar la oferta federal. Si no se puede
    # calcular (fecha ilegible, o cierre a menos de cinco dias) se queda
    # vacio y la frase cae al plazo relativo: nunca se imprime una fecha
    # que ya habria pasado.
    fecha_cot = _fecha_cotizacion(a.get("limite"))
    # El empaque, traducido al ingles comercial del correo. "NO
    # ESPECIFICADO" no se pinta: pedir un estandar sin saber cual es solo
    # consigue que el distribuidor pregunte en vez de cotizar.
    _emp_raw = str(a.get("empaque") or "").strip().upper()
    if _emp_raw.startswith("MIL-STD"):
        empaque = _emp_raw
    elif _emp_raw == "COMERCIAL":
        empaque = "Standard Commercial Packaging"
    else:
        empaque = ""

    # El campo de identificacion: hasta tres codigos, y si quedan mas se
    # dice. Callarselos al mayorista es lo que hace que cotice una pieza de
    # un lote de tres; "and 2 more" deja claro que hay mas y apunta a la
    # linea de al lado, que es justo la que nombra el anexo.
    ident = ""
    if identidades:
        ident = ", ".join(identidades[:_MAX_IDENTIFICADORES])
        resto = len(identidades) - _MAX_IDENTIFICADORES
        if resto > 0:
            ident += f", and {resto} more"

    # Las referencias a anexos, tal cual estan escritas.
    anexo_txt = ", ".join(anexos[:_MAX_ANEXOS])
    resto_anexos = len(anexos) - min(len(anexos), _MAX_ANEXOS)
    if resto_anexos > 0:
        anexo_txt += f", and {resto_anexos} more"

    cantidad = a.get("cantidad_total")
    unidad = str(a.get("unidad_medida") or "").strip()
    cantidad_txt = f"{_cantidad(cantidad)} {unidad}".strip() if cantidad else ""

    # --- A donde llega -----------------------------------------------------
    # Solo lo que la Fase 3 pudo leer del Ship-To. Sin ciudad ni estado no
    # se nombra destino: una direccion a medias hace cotizar un flete que
    # despues no se usa, y el pais solo jamas sirve de destino.
    destino = d.get("destino") or {}
    sitio = ", ".join(x for x in (destino.get("ciudad"), destino.get("estado"))
                      if x)
    region = str(destino.get("region") or "").strip()
    # La region entre parentesis DETRAS de la ciudad/estado, nunca separada
    # por coma: "Norfolk, VA, (South)" se lee como un error de tipeo y
    # "Norfolk, VA (South)" es como se escribe de verdad.
    ship_to = f"{sitio} ({region})" if (sitio and region) else sitio

    cuerpo: list[str] = []

    # --- Asunto ------------------------------------------------------------
    # CONFIDENCIALIDAD DE LA OFERTA: el numero de solicitud NO sale aqui ni
    # en el cuerpo. Es la referencia con la que cualquiera localiza la
    # licitacion en SAM.gov, y un RFQ que lo trae en el asunto le regala al
    # distribuidor la pista para ir a mirar el pliego, para cotizar en
    # directo o para saber contra quien competimos. El correo dice que es
    # para una licitacion federal de EE.UU., que es lo que al distribuidor
    # le hace falta saber para cotizar, y nada mas.
    #
    # Formato: "Wholesale RFQ - [item] [NSN/P/N]". El codigo va DETRAS y
    # sin cortar: una referencia a media no sirve para buscar nada, y
    # _cortar_palabra se llevaria por delante un guion final. Un codigo de
    # mas de _MAX_MODELO no es un codigo, y se deja fuera.
    #
    # SOLO un NSN o un P/N detectados en el texto, no el modelo. El modelo,
    # si es lo unico que hay, ya esta pintado en Part / Model, y aqui solo
    # alargaria el asunto de las licitaciones que no son tecnicas.
    asunto = "Wholesale RFQ"
    codigo_asunto = next((x for x in identidades
                          if x.startswith(("NSN ", "P/N "))
                          and len(x) <= _MAX_MODELO), "")
    if titulo:
        # El titulo cede hueco y el codigo no: un titulo mas corto no
        # identifica menos, mientras que partir el NSN deja una referencia
        # inservible. Se descuenta "Subject: " (9), el " - " que viene
        # justo detras, los 3 que _cortar_palabra suma al cerrar con "..."
        # y el hueco que se va a llevar el codigo al final de la linea.
        _hueco_codigo = (len(codigo_asunto) + 1) if codigo_asunto else 0
        hueco = _MAX_ASUNTO - 9 - len(asunto) - 3 - 3 - _hueco_codigo
        if hueco >= 12:
            asunto += f" - {_cortar_palabra(titulo, min(_MAX_TITULO_ASUNTO, hueco))}"
    if codigo_asunto:
        # Con titulo, pegado tras el; sin titulo, con su guion, o saldria
        # "Wholesale RFQ NSN 1650-01-672-3405", que se lee mal.
        _pegado = " " if len(asunto) > len("Wholesale RFQ") else " - "
        asunto += f"{_pegado}{codigo_asunto}"
    cuerpo.append(f"Subject: {asunto}")
    cuerpo.append("")
    cuerpo.append(saludo)
    cuerpo.append("")
    # La carta. Un "Requesting a quotation" a secas no distingue a una
    # empresa de otra, y el distribuidor recibe decenas: el parrafo de
    # apertura dice que es, para que y contra que licitacion, en el tono
    # con el que se escribe un RFQ entre empresas en EE.UU. La frase
    # "in support of a U.S. federal government solicitation" es la que
    # pide el cliente y es literal: sin el numero de solicitud, estas dos
    # palabras son lo unico que le dice al distribuidor de donde viene el
    # trabajo.
    cuerpo.extend(textwrap.wrap(
        "We are requesting a formal quotation for the item detailed below "
        "in support of a U.S. federal government solicitation.", width=72))
    cuerpo.append("")

    # --- Los datos, en columna --------------------------------------------
    # Se trocea la linea COMPLETA, con el etiquetado ya puesto: si se
    # troceara solo el valor, la primera linea saldria con 16 caracteres de
    # mas y se saldria de las 72 columnas del bloque.
    def campo(etiqueta: str, valor: str) -> None:
        if not valor:
            return
        linea = f"  {etiqueta.ljust(14)}{valor}"
        # break_on_hyphens=False: con el valor por defecto, textwrap parte un
        # codigo con guion justo en la columna de corte y el mayorista
        # recibe "MIL-" a final de linea y "PRF-8171" en la siguiente, que
        # es una referencia que no se puede buscar tal cual. Sin eso el
        # corte ocurre siempre en un espacio. Si un token no cabe entero en
        # la linea, textwrap lo parte igual: no cabe de otra manera.
        cuerpo.extend(textwrap.wrap(linea, width=72,
                                    subsequent_indent=" " * 16,
                                    break_on_hyphens=False) or [linea])

    # OJO: aqui NO va la linea "Solicitation:". Es la decision de
    # confidencialidad de la oferta explicada en el asunto: el numero de
    # solicitud identifica el pliego ante cualquier competidor, y el
    # correo solo tiene que decir que es para una licitacion federal.
    # "Item" y "Part / Model" son lo que al distribuidor le hace falta
    # para cotizar.
    campo("Item:", titulo)
    campo("Part / Model:", ident)
    # El empaque, junto a la especificacion, para que el distribuidor sepa
    # si tiene que envolver en MIL-STD o le basta con el comercial antes de
    # calcular el flete. Solo se pinta si se sabe: una linea de empaque
    # inventada hace cotizar un embalaje que despues no se usa.
    campo("Packaging:", empaque)
    # Justo detras de los codigos: el lector ve que se piden tres piezas y
    # a renglon seguido donde esta la lista entera. Solo se pinta si el
    # aviso trae alguna: una linea de anexo inventada haria pedir al
    # distribuidor un documento que no existe.
    campo("Attachment:", anexo_txt)
    campo("Specs:", spec)
    campo("Quantity:", cantidad_txt)
    campo("Closing:", fecha)
    campo("Ship-To:", ship_to)

    # --- Los requerimientos, en viñetas ------------------------------------
    # Viñetas y no numeracion: el proveedor tiene que poder responder punto
    # por punto, y una lista numerada se lee como un orden de ejecucion.
    # El texto va envuelto a 72 columnas con la sangria puesta por
    # textwrap, porque dentro de <pre> no hay wrap y una linea de 130
    # caracteres obliga a desplazar en movil para leerla entera.
    if sitio:
        destino_txt = ship_to
    else:
        destino_txt = "the delivery location stated in the solicitation"
    cuerpo.append("")
    cuerpo.extend(textwrap.wrap(
        "To help us prepare our offer, please provide the following:",
        width=72))
    cuerpo.append("")
    # El punto de empaque cambia segun lo que se sepa: si el aviso pide
    # MIL-STD se nombra el estandar, si es comercial se dice comercial, y
    # si no se sabe se piden LOS DOS y que el distribuidor diga cual
    # aplica. Nunca se inventa un estandar. Y siempre cabe en una o dos
    # lineas: el correo ya va apretado de las 4096 del mensaje.
    if empaque.startswith("MIL-STD"):
        punto_empaque = (f"Packaging to {empaque} with military markings "
                         "and preservation.")
    elif empaque:
        punto_empaque = "Standard commercial packaging as required."
    else:
        punto_empaque = ("Packaging compliance: Commercial or "
                         "MIL-STD-2073 / MIL-STD-129.")

    for punto in (
            "Unit and total wholesale pricing for the quantity above, "
            "including any volume or contract discounts that may apply.",
            "Current stock availability and the estimated lead time from "
            "order confirmation to shipment.",
            "Itemized ground freight charges under FOB Destination to "
            f"{destino_txt}. Please advise if freight is waived at this "
            "volume.",
            "Confirmation of technical compliance, supported by a "
            "Certificate of Conformity (CoC) or OEM traceability for "
            "technical or military spare parts.",
            # --- Los dos de cumplimiento, obligatorios -------------------
            # Son los que deciden si el producto entra en EE.UU. y como
            # llega al almacen. Sin ellos el distribuidor cotiza un precio
            # que no incluye ni el arancel ni el embalaje, y la diferencia
            # la pone L.A.M.B. al final. Van como peticion, en la misma
            # forma nominal que el resto de viñetas, y sin relleno: cada
            # linea de mas es una linea que empuja el mensaje por encima
            # de las 4096 de Telegram.
            "U.S. origin / Buy American Act (FAR 52.225-1) or TAA "
            "compliance.",
            punto_empaque):
        cuerpo.extend(textwrap.wrap(punto, width=72,
                                    initial_indent="  • ",
                                    subsequent_indent="    "))
    cuerpo.append("")
    # La frase del plazo. Con la fecha CONCRETA si se pudo calcular (apunta
    # a la linea Closing de arriba) y con el plazo relativo si no, porque
    # decir "cinco dias antes del cierre" sin poder decir el cierre deja al
    # distribuidor sin el dato que le piden. Es cinco dias y no dos: con
    # dos solo queda margen para aceptar o rechazar, no para preguntar.
    if fecha and fecha_cot:
        frase = (f"Please submit your quotation by {fecha_cot}, five (5) "
                 "days before the closing date above, so that we may "
                 "finalize our federal offer on time.")
    elif fecha:
        frase = ("Please submit your quotation at least five (5) days "
                 "before the closing date above so that we may finalize "
                 "our federal offer on time.")
    else:
        frase = ("Please submit your quotation at least five (5) days before "
                 "the solicitation closing date so that we may finalize "
                 "our federal offer on time.")
    cuerpo.extend(textwrap.wrap(frase, width=72))
    cuerpo.append("")
    cuerpo.append("Thank you for your consideration.")
    cuerpo.append("")
    cuerpo.append("Respectfully,")
    cuerpo.append("")
    # La firma va la ULTIMA: el </pre> cierra justo detras de la ultima
    # linea de la firma, que es la ciudad, y eso es lo que hace que el
    # bloque sea un recorte limpio y no arrastre nada del bot al pegarlo.
    cuerpo.extend(FIRMA_RFQ.split("\n"))

    # --- Se pinta ----------------------------------------------------------
    # Se escapa linea a linea DESPUES de trocear: si se escapara antes,
    # textwrap partiria un "&amp;" por la mitad y Telegram mostraria el
    # trozo roto.
    L: list[str] = ["✉️ <b>RFQ Listo para Enviar (Copy-Paste)</b>", "<pre>"]
    L.extend(_esc(linea) for linea in cuerpo)
    L.append("</pre>")
    L.append("<i>Dirigido al distribuidor #1 de la lista: confirma que vende "
             "el producto antes de escribir.</i>")
    return L


def _bloque_diagnostico(a: dict) -> list[str]:
    """
    El diagnostico de friccion y viabilidad (Fase 9), PRIMERO en la ficha.

    Orden, y es una decision y no un capricho: identidad (que es, de quien
    es, cuando cierra) -> diagnostico (merece la pena seguir leyendo?) ->
    producto -> cifras -> mercado -> estrategia -> RFQ. El diagnostico va
    ANTES del dinero porque es la unica linea que decide si la ficha se
    sigue leyendo entera: si el aviso es un rechazo automatico, las tres
    columnas de abajo solo hacen perder el tiempo del usuario.

    TRES reglas de forma, y las tres las impone la suite:

    1. NO usa <pre>. El primer <pre> de la ficha es la tabla financiera y
       la hay columnas contadas desde ahi (test_formato mide el PRIMER
       bloque, test_rfq_telegram fija que el de escenarios va segundo): un
       <pre> nuevo aqui desplazaria esas columnas. El bloque se compone
       con <b>, <i> y "·", que es lo que se leye bien sin monoespaciado.
    2. NO escribe "USD": la ficha cuenta cuatro, y no se puede anadir un
       quinto sin que la comprobacion deje de cuadrar.
    3. Solo se pinta si el analisis TRAE diagnostico. Un registro anterior
       a la Fase 9 (o uno cuyo motor fallo) no tiene la clave, y la
       ausencia de un dato no puede cambiar el aspecto de una ficha que
       ya funciona: si se pintara algo en vacio, saldria un bloque con
       "Veredicto: " y "Score: 0/100", que es mentir.
    """
    if not getattr(config, "DIAGNOSTICO_EN_FICHA", True):
        return []
    d = a.get("diagnostico")
    if not isinstance(d, dict) or not d.get("verdict"):
        return []

    veredicto = str(d.get("verdict") or "")
    etiqueta = friction_engine.ETIQUETAS.get(veredicto, veredicto)
    try:
        score = int(d.get("score") or 0)
    except (TypeError, ValueError):
        score = 0
    dias = d.get("days_to_deadline")
    cierre = str(dias) if isinstance(dias, (int, float)) else "sin fecha"

    L = ["🩺 <b>Diagnóstico y Viabilidad</b>",
         (f"Veredicto: <b>{_esc(etiqueta)}</b>"
          f" · Score: <b>{score}/100</b>"
          f" · Días al cierre: <b>{_esc(cierre)}</b>")]

    resumen = " ".join(str(d.get("viability_summary") or "").split())
    if resumen:
        L.append(f"Resumen rápido: <i>{_esc(resumen[:420])}</i>")

    criticas = [str(x) for x in (d.get("criticas") or []) if str(x).strip()]
    altas = [str(x) for x in (d.get("altas") or []) if str(x).strip()]
    if criticas:
        L.append("<b>Cláusulas críticas detectadas:</b>")
        L.extend(f" · {_esc(c[:90])}" for c in criticas[:4])
    elif altas:
        L.append("<b>Cláusulas de fricción alta detectadas:</b>")
        L.extend(f" · {_esc(c[:90])}" for c in altas[:4])
    else:
        L.append("Cláusulas críticas detectadas: ninguna")
    return L


def _tipo_paquete(a: dict) -> str:
    """
    `1 ÍTEM COTS` o `MULTI-ÍTEM`, para la cabecera de la ficha.

    Se decide con lo que el analisis ya trae y nada mas: si el aviso
    reporta varios numeros de parte, varios items o un kit, es un paquete
    heterogeneo. Con un solo codigo (o sin ninguno) se dice UN item, que
    es lo que hay que poder asumir para cotizar en cinco minutos.
    """
    if a.get("multiples_items") or a.get("multi_item") or a.get("kit"):
        return "MULTI-ÍTEM"
    for campo in ("numeros_parte", "items"):
        valor = a.get(campo)
        if isinstance(valor, (list, tuple)):
            if len([x for x in valor if str(x).strip()]) > 1:
                return "MULTI-ÍTEM"
    return "1 ÍTEM COTS"


def _cabecera_score(a: dict) -> list[str]:
    """
    `🎯 SCORE: 87/100 | 1 ÍTEM COTS | Total Small Business` (Fase 21).

    Es la linea que se lee en cinco segundos desde el movil antes de
    decidir si se abre el enlace. VA JUSTO DEBAJO del saludo y encima de
    todo lo demas: el numero decide, el resto lo confirma.

    SOLO se pinta cuando el diagnostico trae `score`. Un registro guardado
    antes de la Fase 9, o un analisis al que el motor de friccion no pudo
    evaluar, no tiene numero que mostrar, y la ausencia de un dato no puede
    cambiar el aspecto de una ficha que ya funciona: en esos casos se
    devuelve `[]` y la ficha sale identica a la de siempre.
    """
    diag = a.get("diagnostico")
    if not isinstance(diag, dict):
        return []
    bruto = diag.get("score")
    if isinstance(bruto, bool) or not isinstance(bruto, (int, float)):
        return []
    score = int(bruto)
    if score < 0:
        return []
    set_aside = " ".join(str(a.get("set_aside") or "").split()) \
        or "SIN SET-ASIDE"
    return [f"🎯 SCORE: <b>{score}/100</b> | {_esc(_tipo_paquete(a))} "
            f"| {_esc(set_aside[:44])}", ""]


def _tupla_corta(v, tope: int = 4) -> list[str]:
    """Una lista de cadenas legible, o []. Nunca lanza."""
    if not isinstance(v, (list, tuple)):
        return []
    out = []
    for x in v[:tope]:
        t = " ".join(str(x).split())
        if t:
            out.append(t)
    return out


def _a_num(v) -> float | None:
    """Un numero del analisis, o None si no lo es. Nunca lanza."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if v != v or abs(v) == float("inf"):
        return None
    return float(v)


def _bloque_broker(a: dict) -> list[str]:
    """
    El bloque del BROKER: compuertas, avisos y el margen con friccion.

    Va JUSTO DETRAS del diagnostico y antes del resumen financiero, que
    es donde se lee: despues de saber si el aviso merece la pena y antes
    de mirar las cifras, que es el orden en que se decide.

    CUATRO reglas de forma, y las cuatro importan:

    1. NO usa <pre>. El primer <pre> de la ficha es la tabla financiera
       y contra esa se miden las columnas (test_formato) y el orden de
       los bloques (test_rfq_telegram). Un <pre> aqui los desplazaria.
    2. NO se pinta SI NADA hay que decir. Un registro anterior a la
       Fase 22 no trae `disqualifiers`, `warnings` ni
       `margen_neto_ajustado_pct`, y con los tres ausentes se devuelve
       []: la ficha sale byte a byte igual que antes. Esa es la
       condicion para poder desplegar esto sin rehacer la suite. La
       marca de USAspending (Fase 23) es la unica razon nueva para
       abrir el bloque, y solo se dispara con el dato presente y sin
       IGCE publicado.
    3. El margen ajustado solo se muestra cuando la reserva le mueve al
       menos `TELEGRAM_MARGEN_AJUSTADO_MIN_PCT` puntos: un "con friccion
       8,4% (sin reserva 8,9%)" no es una decision, es ruido. El
       umbral es de config y en 0 muestra siempre.
    4. La referencia de USAspending se ensena CON su nombre y diciendo
       lo que no es. Es el numero que mas se confunde con el IGCE, y la
       confusion no se arregla quitandolo sino etiquetandolo.
    """
    diag = a.get("diagnostico")
    d = diag if isinstance(diag, dict) else {}
    dq = _tupla_corta(d.get("disqualifiers"), 4)
    w = _tupla_corta(d.get("warnings"), 3)

    ajustado = _a_num(a.get("margen_neto_ajustado_pct"))
    neto = _a_num(a.get("margen_neto_porcentaje"))
    try:
        umbral_margen = float(getattr(config, "TELEGRAM_MARGEN_AJUSTADO_MIN_PCT",
                                      1.0) or 0.0)
    except (TypeError, ValueError):            # pragma: no cover
        umbral_margen = 1.0
    muestra_margen = (ajustado is not None and neto is not None
                      and abs(ajustado - neto) >= umbral_margen)

    # --- Fase 23: marcar la referencia de USAspending ---
    # Cuando el aviso NO publica presupuesto, el unico numero de dinero
    # que viaja en la ficha es la media de USAspending, y es justamente
    # el que mas se confunde con el IGCE. Se ensena con su etiqueta, y
    # solo cuando no hay IGCE publicado: si lo hay, la ficha ya dice
    # "Presupuesto govt." con el dato del aviso y no hay nada que
    # desambiguar.
    usa = _a_num(a.get("usaspending_psc_median"))
    igce = _a_num(a.get("estimated_igce"))
    try:
        marcar_usa = (bool(getattr(config, "TELEGRAM_MARCAR_USASPENDING",
                                   True))
                      and usa is not None and igce is None)
    except Exception:                             # pragma: no cover
        marcar_usa = False

    if not dq and not w and not muestra_margen and not marcar_usa:
        return []

    L = ["<b>🧭 Broker</b>"]
    for m in dq:
        L.append(f"⛔ {_esc(m)}")
    for m in w:
        L.append(f"⚠️ {_esc(m)}")
    if muestra_margen:
        reserva = _a_num(a.get("reserva_friccion_usd"))
        extra = f" · reserva {_usd(reserva)}" if reserva else ""
        L.append(f"Margen con fricción: <b>{ajustado:.1f}%</b> "
                 f"(sin reserva {neto:.1f}%){extra}")
    if marcar_usa:
        fuente = str(a.get("usaspending_psc_median_fuente") or "").strip()
        L.append("<i>" + _esc(
            f"Referencia USAspending {_usd(usa)}"
            + (f" - {fuente}" if fuente else "")
            + " - no es el IGCE ni el presupuesto de esta licitación"
        ) + "</i>")

    conf = _a_num(d.get("confidence"))
    sweet = _a_num(d.get("sweet_spot"))
    pie: list[str] = []
    if conf is not None:
        pie.append(f"Confianza {conf * 100:.0f}%")
    if sweet is not None:
        pie.append(f"Sweet spot {int(sweet)}/100")
    if pie:
        L.append("<i>" + _esc(" · ".join(pie)) + "</i>")
    return L


def formatear_auditoria(cortes: list) -> str:
    """
    El aviso del canal de AUDITORIA (Fase 22): lo que cayo por compuerta.

    Es una ficha DIFERENTE de la de siempre, y a proposito: aqui no hay
    que convencer a nadie de nada, hay que poder diagnosticar en una
    lectura rapida por que un lote salio corto. Por eso va en su propio
    mensaje, con el motivo PRIMERO y el titulo solo de contexto.

    Limite: 12 cortes por mensaje, que es lo que cabe holgadamente en
    4096 caracteres con los motivos largos. Lo que no cabe queda en el
    log, que es donde se mira cuando hace falta el detalle entero.
    Nunca lanza.
    """
    try:
        items = [c for c in (cortes or []) if isinstance(c, dict)]
    except Exception:                          # pragma: no cover
        items = []
    if not items:
        return ""

    L = [f"🧾 <b>Auditoría: {len(items)} avisos no salieron</b>", ""]
    for c in items[:12]:
        nid = str(c.get("notice_id") or "")[:8]
        titulo = " ".join(str(c.get("titulo") or "").split())[:56]
        motivos = _tupla_corta(c.get("motivos"), 2)
        motivo = "; ".join(motivos)[:150] or "compuerta sin detalle"
        L.append(f"• <b>{_esc(nid)}</b> — {_esc(motivo)}")
        if titulo:
            L.append(f"   <i>{_esc(titulo)}</i>")
    if len(items) > 12:
        L.append(f"\n…y {len(items) - 12} más (ver el log)")
    L.append("")
    L.append("<i>Motivo primero, título después: esto se lee para "
             "diagnosticar, no para decidir.</i>")
    texto = "\n".join(L)
    if len(texto) >= LIMITE_TELEGRAM - RESERVA:
        texto = texto[: LIMITE_TELEGRAM - RESERVA - 3].rstrip() + "..."
    return texto


def formatear_analisis(a: dict) -> str:
    """
    La ficha, en formato ejecutivo.

    Estructura de arriba abajo, pensada para decidir en diez segundos si se
    abre el enlace o no:

        SEPARADOR
        Que es, de quien es, cuando cierra      <- identidad y urgencia
        SEPARADOR
        Producto
        SEPARADOR
        Resumen financiero en tabla             <- las cifras, alineadas
        SEPARADOR
        Estrategia, con el porque en la misma linea
        SEPARADOR
        Los 3 distribuidores, con su verificacion
        SEPARADOR
        Enlace a SAM.gov
        Cierre

    Regla de oro, y no es negociable: la cuenta se sostiene. Si el bot dice que
    vas a ofertar $74,500, la ganancia se mide contra $74,500 y no contra el
    presupuesto del gobierno, porque lo que entra a tu cuenta es lo que
    ofertaste. Medirla contra el presupuesto infla el margen y lleva a
    ofertar por debajo de tu propia ganancia.
    """
    import distribuidores
    import kyo

    # --- Fase 12: la cabecera de diamante ---
    #
    # Va PRIMERA y SOLO si el analisis la trae. La condicion mira las dos
    # claves por si un registro guardado antes de la Fase 12 no traia la
    # referencia corta: la ausencia de un dato no puede cambiar el aspecto
    # de una ficha que ya funciona.
    #
    # Sin `is_diamond`, el saludo kawaii es la primera linea exactamente
    # igual que siempre, que es lo que miden test_formato y test_fase3.
    L: list[str] = []
    _diam = a.get("diamante")
    if not isinstance(_diam, dict):
        _diam = {}
    if a.get("is_diamond") or _diam.get("is_diamond"):
        L += [
            "💎✨ <b>¡LICITACIÓN DIAMANTE DETECTADA!</b> ✨💎",
            _SEPARADOR,
            "",
        ]
        _razones = [str(x) for x in (_diam.get("razones") or [])
                    if str(x).strip()]
        if _razones:
            L.append("💎 <b>Por qué es diamante:</b>")
            L.extend(f" · {_esc(str(x)[:110])}" for x in _razones[:4])
            L.append("")
        _bonos = [str(x) for x in (_diam.get("bonos") or [])
                  if str(x).strip()]
        if _bonos:
            L.append(f"<i>Bonus: {_esc(' · '.join(_bonos[:3]))}</i>")
            L.append("")
        L += [_SEPARADOR, ""]

    L += [
        "✨ <b>¡Amo, oportunidad nueva y bien armada!</b> (≧◡≦)",
        _SEPARADOR,
        "",
    ]

    # --- Fase 21: la cabecera de SCORE ---
    # Justo debajo del saludo y encima de todo lo demas: es la unica linea
    # que decide si el enlace se abre. Vacia cuando no hay score, que es
    # el caso de los registros antiguos (ver _cabecera_score).
    L += _cabecera_score(a)

    # --- Que es, de quien, y cuanto queda ---
    # La abreviatura va delante del producto para que la linea se escanee de
    # un vistazo: "USAF - Generadores 50kW" dice mas que el nombre entero, y el
    # nombre entero va justo debajo, que es donde toca leerlo.
    #
    # Si el titulo ya empieza por esa misma abreviatura, no se antepone: sale
    # "USAF - USAF - Suministro de Repuestos", que es ruido. El nombre del
    # titulo tal cual viene de Gemini y a veces ya trae la agencia.
    _corta = _agencia_corta(a.get("agencia"))
    _titulo = str(a["title"]).strip()
    if _titulo[:len(_corta) + 1].upper().startswith(_corta + "-") or \
       _titulo[:len(_corta) + 1].upper().startswith(_corta + " "):
        L.append(f"📦 <b>{_esc(_titulo)}</b>")
    else:
        L.append(f"📦 <b>{_esc(_corta)} - {_esc(_titulo)}</b>")
    L.append(f"🏛️ {_esc(a['agencia'])}")
    L.append(f"🔢 Solicitud: <code>{_esc(a['solicitation'])}</code>")

    # La fecha sube aqui porque es lo que decide si hay tiempo de ofertar, y
    # en el formato anterior estaba debajo de todo el bloque economico.
    #
    # OJO: _fecha_legible YA devuelve su propio emoji ("⏰ Vence en 3 días",
    # "🗓️ Vence en 35 días"). Anteponer otro aqui saca "⏰ 🗓️ Vence en 35
    # días", que es un emoji pegado a otro. Se usa la cadena tal cual.
    _vence, _cuando = _fecha_legible(a.get("limite"))
    if _vence:
        L.append(f"<b>{_esc(_vence)}</b> · {_esc(_cuando)}")

    # Con la regla de +2 del 30-sep, saber si el contrato esta reservado a
    # pequenas empresas cambia la decision, y ese dato no aparecia.
    _sa = str(a.get("set_aside") or "").strip()
    if _sa and "sin set-aside" not in _sa.lower():
        L.append(f"🏷️ {_esc(_sa)}")

    # La bandera de complejidad, DEBAJO del set-aside y SIEMPRE: es el dato
    # que decide si el RFQ es una compra de catalogo o un expediente que
    # puede atascarse, y no depende de que el aviso traiga set-aside.
    #
    # La calcula complejidad.py con reglas sobre hechos que extrajo el
    # modelo, no con el juicio del modelo: una clasificacion que sale de un
    # modelo no se puede reproducir y una noche la misma licitacion puede
    # salir 🟢 y a la siguiente 🚩. El motivo va siempre, porque una
    # bandera sin motivo no se puede discutir.
    _niv, _motivo = complejidad.evaluar(a)
    L.append(f"⚠️ Nivel de Complejidad: {complejidad.ETIQUETAS[_niv]}"
             + (f" — {_esc(_motivo)}" if _motivo else ""))
    L.append(_SEPARADOR)
    L.append("")

    # --- Producto ---
    L.append("📝 <b>Producto</b>")
    L.append(_esc(_descripcion_corta(a)))
    L.append("")
    # Los codigos exactos, que es lo que el distribuidor busca en su
    # sistema antes de leer la frase de arriba. Salen de la MISMA lista que
    # el Part / Model del RFQ para que no pueda haber un NSN en la ficha y
    # otro distinto en el correo: una sola fuente, o las dos lineas se
    # contradicen y el distribuidor cotiza la que este mal.
    _codigos = [x for x in _identificadores_tecnicos(a)
                if not _en_espanol(x)]
    _nsns = ", ".join(x[4:] for x in _codigos if x.startswith("NSN "))
    _pns = ", ".join(x[4:] for x in _codigos if x.startswith("P/N "))
    # "No especificado - Verificar pliego" es literalmente lo que hay que
    # decir cuando no hay codigo: mejor mandar al pliego que inventar un
    # numero que el distribuidor buscara sin encontrar nunca.
    #
    # Las dos etiquetas van SIEMPRE, aunque una este vacia: un P/N a
    # medias hace que el distribuidor pregunte en vez de cotizar. Pero si
    # faltan los dos, se dicen en UNA linea y no en dos: son 40 caracteres
    # que la ficha ya no tiene de sobra (ver el corte de 4096 en los
    # tests), y decir "No especificado" dos veces no aporta nada.
    _falta = "No especificado - Verificar pliego"
    if _nsns or _pns:
        L.append(f"🧾 NSN: {_esc(_nsns or _falta)} · P/N: {_esc(_pns or _falta)}")
    else:
        L.append(f"🧾 NSN / P/N: {_falta}")
    # Y a donde llega, en cuantas entregas y con que empaque, que es lo
    # que decide el flete y el plazo.
    L.append(f"📍 Logística: {_esc(_logistica(a))}")
    # --- Perfil ideal ~$100k bien especificado (Fase 17) ---
    # Tres datos que el distribuidor de EE.UU. lee ANTES de decidir si
    # cotiza hoy, y que la ficha no mostraba: la marca que el aviso nombra
    # cuando escribe "Brand-Name or Equal", el plazo de entrega escrito en
    # el pliego, y el motivo concreto de viabilidad que dicto la IA. El P/N
    # exacto ya sale en la linea de NSN/P/N de arriba, que es la misma
    # fuente que usa el RFQ.
    #
    # Los tres son condicionales por CLAVE, no por valor: si el analisis
    # no los trae, la linea no existe y la ficha queda byte a byte igual
    # que antes. Eso es lo que miden las pruebas de 4096 y de orden de
    # bloques, cuyos fixtures no traen estos campos.
    _marca = " ".join(str(a.get("marca_o_equal") or "").split())
    if _marca:
        L.append(f"🏷️ Brand-Name o marca: {_esc(_marca[:180])}")
    _plazo = " ".join(str(a.get("plazo_entrega") or "").split())
    if _plazo:
        L.append(f"🚚 Plazo de entrega: {_esc(_plazo[:140])}")
    # "Resumen rápido" (mas abajo) es el veredicto de friccion_engine; este
    # es el POR QUE cotizable del propio analizador. Sin el, la ficha
    # decia que era viable sin decir nunca por que.
    _viab = " ".join(str(a.get("motivo_facilidad") or "").split())
    if _viab:
        L.append(f"✅ Viabilidad comercial: <i>{_esc(_viab[:220])}</i>")
    L.append("")
    L.append(_SEPARADOR)
    L.append("")

    # --- Diagnostico de friccion y viabilidad (Fase 9) ---
    # PRIMERO y antes de las cifras: es la linea que decide si la ficha se
    # sigue leyendo o no. Sin diagnostico no se pinta NADA, ni un separador
    # de mas, para que una ficha anterior a la Fase 9 salga byte a byte
    # igual que antes.
    _diag = _bloque_diagnostico(a)
    if _diag:
        L.extend(_diag)
        L.append("")
        L.append(_SEPARADOR)
        L.append("")

    # --- Compuertas del broker, margen ajustado y confianza (Fase 22) ---
    # Entre el diagnostico y las cifras, que es donde se decide: despues
    # de saber si el aviso merece la pena y antes de mirar el dinero.
    # Devuelve [] cuando no hay nada que decir, que es lo que mantiene
    # intacta la ficha de cualquier registro anterior a la Fase 22.
    _broker = _bloque_broker(a)
    if _broker:
        L.extend(_broker)
        L.append("")
        L.append(_SEPARADOR)
        L.append("")

    # --- Analisis financiero ---
    L.extend(_bloque_financiero(a))
    # Los escenarios van justo detras del resumen, sin separador propio:
    # son la continuacion natural de las mismas cifras (mismo presupuesto,
    # mismo costo), y un separador entre los dos los presentaria como dos
    # temas distintos cuando son la misma pregunta vista desde otro angulo.
    _escenarios = _bloque_escenarios(a)
    if _escenarios:
        L.append("")
        L.extend(_escenarios)
    # El mercado va despues de los escenarios y antes de la estrategia:
    # los escenarios son "que puedo hacer con este presupuesto", el
    # historial es "que ha pasado por fuera", y la estrategia es la
    # decision que se toma con las dos cosas a la vista. Meterlo antes de
    # las cifras separaria un dato externo de la cuenta propia.
    _mercado = _bloque_precios(a)
    if _mercado:
        L.append("")
        L.extend(_mercado)
    L.append("")
    L.append(_SEPARADOR)
    L.append("")

    # --- Estrategia de oferta ---
    # La explicacion va en la MISMA linea, entre parentesis: es el "por que" de
    # ese numero, y separarla obligaba a saltar de un bloque a otro.
    _expl = (a.get("razonamiento_oferta") or a.get("estrategia_oferta") or "").strip()
    L.append("🎯 <b>Estrategia de oferta</b>")
    # La frase de estrategia la calcula Python y empieza por "Ofertar a X USD",
    # con el precio dentro (ver gemini_analyzer.calcular_estrategia_oferta). Si
    # ademas la plantilla antepone su propio "Ofertar a X USD", el precio sale
    # dos veces seguidas:
    #
    #   Ofertar a $74,500.00 USD (Ofertar a 74,500.00 USD. Con este monto...)
    #
    # Cuando la explicacion ya trae el precio, se muestra ella sola. El texto
    # del modelo antes no lo traia y por eso se anteponia; ahora la logica es
    # la misma pero se detecta en vez de suponer.
    if _expl.lower().startswith("ofertar a"):
        L.append(_esc(_expl[:300]))
    else:
        _linea = f'· Ofertar a <b>{_usd_texto(a["precio_oferta_sugerido_usd"])} USD</b>'
        if _expl:
            _linea += f" ({_esc(_expl[:300])})"
        L.append(_linea)
    L.append(_SEPARADOR)
    L.append("")

    # --- Distribuidores ---
    d = distribuidores.para_oportunidad(
        a.get("busquedas_distribuidores") or [],
        a.get("producto") or "",
        a.get("lugar_entrega") or "",
        a.get("query_google_proveedores") or "",
        a.get("distribuidores_candidatos") or [],
    )
    L.extend(_bloque_distribuidores(d))
    L.append("")
    L.append(_SEPARADOR)
    L.append("")

    # --- Aviso que hay que leer si aplica ---
    if a.get("sin_descripcion"):
        L.append("⚠️ <i>SAM.gov no publicó descripción; las cifras con «~» son "
                 "estimaciones. Lee el aviso antes de ofertar.</i>")
        L.append("")

    # --- Enlace ---
    if a.get("ui_link"):
        L.append(f'🔗 <a href="{_esc(a["ui_link"])}"><b>Ver ficha en SAM.gov</b></a>')
    else:
        L.append("🔗 Ver ficha en SAM.gov")

    # --- RFQ listo para enviar (copy-paste) ---
    # Va como ULTIMO bloque de contenido, detras del enlace: el enlace es la
    # verificacion previa y el RFQ es la accion que se toma con la ficha en
    # la mano. El cierre de Kyomoto sigue siendo lo ultimo del mensaje.
    L.append("")
    L.append(_SEPARADOR)
    L.append("")
    # El gate de la Fase 9: el borrador solo se redacta cuando el aviso ha
    # pasado los filtros de friccion (CANDIDATE_RFQ) o cuando hay una
    # aprobacion explicita. El juicio vive en friction_engine, no aqui,
    # para que la ficha, el registro y cualquier otro consumidor decidan
    # lo mismo. Con apagado (RFQ_REQUIERE_CANDIDATO=0) se vuelve al
    # comportamiento anterior: el RFQ sale siempre.
    _puede_rfq, _motivo_rfq = (
        friction_engine.rfq_permitido(a)
        if getattr(config, "RFQ_REQUIERE_CANDIDATO", True) else (True, ""))
    if _puede_rfq:
        L.extend(_bloque_rfq(a, d))
    else:
        # Un aviso, no un hueco: el usuario tiene que saber POR QUE no hay
        # RFQ y que no es un fallo del bot.
        L.append("⏸️ <b>RFQ en pausa</b>")
        L.append(f"<i>{_esc(_motivo_rfq)}</i>")
        L.append("<i>Se habilita aprobándolo a mano o cuando el aviso "
                 "pase los filtros.</i>")

    L.append("")
    L.append(f"<i>{kyo.CIERRE}</i>")
    # Ultima red: aunque alguien escribiera un "<" a mano en una constante,
    # la ficha sale con el HTML valido. Sin esto, un solo angulo suelto
    # rechazaba el mensaje ENTERO con un 400 y la ficha no llegaba.
    return _sanear_html("\n".join(L))


def aviso_error(chat_id: str, titulo: str, detalle: str) -> None:
    cuerpo = (
        f"🚨 <b>{_esc(titulo)}</b>\n\n"
        f"<pre>{_esc(detalle[:2500])}</pre>\n\n"
        "<i>Kyomoto necesita que revises la configuracion.</i>"
    )
    enviar(chat_id, cuerpo, html_mode=True)
