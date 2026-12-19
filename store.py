"""
store.py - Persistencia de oportunidades ya notificadas.

AVISO IMPORTANTE sobre Render:
  El plan gratuito de Render usa un disco EFIMERA. Cada deploy, cada reinicio
  y cada spin-down borra el archivo SQLite. Eso significa que el bot "olvida"
  que ya te notifico algo y te lo vuelve a mandar.
  Opciones:
    1) Plan pagado de Render ($7/mes) -> el disco persiste.
    2) Montar un disco externo (no disponible en free).
    3) Guardar el historial en GitHub/Turso/Supabase (recomendado a futuro).
  Este modulo funciona en los 3 casos: si el archivo se pierde, simplemente
  vuelve a empezar, que es el comportamiento deseado.
"""
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import config

_lock = threading.Lock()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS licitaciones_procesadas (
    notice_id      TEXT PRIMARY KEY,
    fecha_procesado TEXT NOT NULL,
    titulo         TEXT,
    viable         INTEGER DEFAULT 0,
    puntaje        INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_procesadas_fecha ON licitaciones_procesadas(fecha_procesado);
CREATE TABLE IF NOT EXISTS etiquetas (
    notice_id TEXT PRIMARY KEY,
    archivo    TEXT,
    creado    TEXT
);
CREATE TABLE IF NOT EXISTS cache_descripciones (
    notice_id  TEXT PRIMARY KEY,
    texto      TEXT NOT NULL,
    guardado   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cache_busqueda (
    notice_id    TEXT PRIMARY KEY,
    posted_date  TEXT NOT NULL,
    datos        TEXT NOT NULL,
    guardado     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_busqueda_posted ON cache_busqueda(posted_date);
CREATE TABLE IF NOT EXISTS rangos_buscados (
    desde  TEXT NOT NULL,
    hasta  TEXT NOT NULL,
    dia    TEXT NOT NULL,
    PRIMARY KEY (desde, hasta, dia)
);
CREATE TABLE IF NOT EXISTS cache_estructura (
    notice_id TEXT PRIMARY KEY,
    datos     TEXT NOT NULL,
    modelo    TEXT,
    guardado  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cache_pliegos (
    notice_id  TEXT NOT NULL,
    actualizado TEXT NOT NULL DEFAULT '',
    texto      TEXT NOT NULL,
    guardado   TEXT NOT NULL,
    PRIMARY KEY (notice_id, actualizado)
);
"""


def _ahora() -> str:
    return datetime.now(timezone.utc).isoformat()


def _hoy() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _hace(dias: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=dias)).strftime("%Y-%m-%d")


@contextmanager
def _conexion():
    """Abre una conexion segura. El lock evita 'database is locked' cuando
    varios hilos (scheduler + escaneo manual) escriben a la vez."""
    conexion = sqlite3.connect(config.DB_PATH, timeout=30)
    try:
        conexion.execute("PRAGMA journal_mode=WAL")
        conexion.execute("PRAGMA busy_timeout=30000")
        yield conexion
        conexion.commit()
    finally:
        conexion.close()


def init_db() -> None:
    with _lock, _conexion() as c:
        c.executescript(_SCHEMA)


def ya_procesada(notice_id: str) -> bool:
    try:
        with _lock, _conexion() as c:
            fila = c.execute(
                "SELECT 1 FROM licitaciones_procesadas WHERE notice_id = ?", (notice_id,)
            ).fetchone()
            return fila is not None
    except sqlite3.Error:
        return False


def ids_procesados() -> set:
    try:
        with _lock, _conexion() as c:
            return {f[0] for f in c.execute("SELECT notice_id FROM licitaciones_procesadas")}
    except sqlite3.Error:
        return set()


def marcar(notice_id: str, titulo: str = "", viable: bool = False, puntaje: int = 0) -> None:
    try:
        with _lock, _conexion() as c:
            c.execute(
                "INSERT OR REPLACE INTO licitaciones_procesadas "
                "(notice_id, fecha_procesado, titulo, viable, puntaje) VALUES (?,?,?,?,?)",
                (notice_id, _ahora(), (titulo or "")[:300], 1 if viable else 0, puntaje),
            )
    except sqlite3.Error as e:
        print(f"[store] No se pudo guardar {notice_id}: {e}")


def limpiar() -> int:
    with _lock, _conexion() as c:
        n = c.execute("SELECT COUNT(*) FROM licitaciones_procesadas").fetchone()[0]
        c.execute("DELETE FROM licitaciones_procesadas")
        return n


def guardar_etiqueta(notice_id: str, archivo: str) -> None:
    with _lock, _conexion() as c:
        c.execute(
            "INSERT OR REPLACE INTO etiquetas (notice_id, archivo, creado) VALUES (?,?,?)",
            (notice_id, archivo, _ahora()),
        )


# Centinela para "lo pregunte y SAM.gov no tiene descripcion". Hace falta
# porque "" no sirve como marca: es falsy, asi que un "if not texto" la
# confundiria con "aun no preguntado", que es exactamente lo que pasaba.
SIN_DESCRIPCION = "\x00vacia"


def cache_descripcion(notice_id: str, texto: str) -> None:
    """Guarda la descripcion para no volver a pagarla a la API.

    La API de SAM.gov tiene tope de peticiones por dia. Como se descarto una
    oportunidad puede volver al top en el siguiente barrido, cachear evita
    gastar la cuota en el mismo texto una y otra vez.

    LA VACIA TAMBIEN SE GUARDA, y ese es el punto. Mas de la mitad de los
    avisos devuelven 404 "Description Not Found" (medido el 29-sep-2026: 24 de
    45). Antes se descartaban sin guardar, con lo cual se vuelven a pedir en
    CADA barrido, para siempre, y ademas se quedan ocupando los cupos de
    descarga de los avisos que si tienen texto. Medido ese mismo dia: cinco
    barridos seguidos, cuatro descripciones por ronda y solo una con texto, las
    cuatro siempre las mismas. El embudo no avanzaba.

    El centinela SIN_DESCRIPCION es la unica forma de distinguirla de "aun no
    se ha preguntado".
    """
    with _lock, _conexion() as c:
        c.execute(
            "INSERT OR REPLACE INTO cache_descripciones (notice_id, texto, guardado) "
            "VALUES (?,?,?)",
            (notice_id, texto if texto else SIN_DESCRIPCION, _ahora()),
        )


def leer_descripcion(notice_id: str) -> str:
    """Texto cacheado, o "" si no hay. El centinela vuelve como ""."""
    init_db()
    with _lock, _conexion() as c:
        fila = c.execute(
            "SELECT texto FROM cache_descripciones WHERE notice_id = ?", (notice_id,)
        ).fetchone()
    if not fila:
        return ""
    return "" if fila[0] == SIN_DESCRIPCION else fila[0]


def descripcion_consultada(notice_id: str) -> bool:
    """
    True si ya se le pregunto a SAM.gov por este aviso, tenga texto o no.

    Es lo que evita volver a pagar una peticion por un aviso que ya respondio
    404. Sin esto, la mitad de los avisos se repregunta en cada barrido, se
    repiten en el log y ocupan los cupos de los que si sirven.
    """
    init_db()
    with _lock, _conexion() as c:
        fila = c.execute(
            "SELECT 1 FROM cache_descripciones WHERE notice_id = ?", (notice_id,)
        ).fetchone()
    return fila is not None


def limpiar_cache() -> int:
    with _lock, _conexion() as c:
        n = c.execute("SELECT COUNT(*) FROM cache_descripciones").fetchone()[0]
        c.execute("DELETE FROM cache_descripciones")
        c.execute("DELETE FROM cache_pliegos")
        return n


# --------------------------------------------------------------------------
# Pliegos largos (Fase 9)
#
# Cache por (notice_id, fecha de actualizacion), que es la clave que
# exige el requisito: la descripcion de un aviso se guarda UNA vez por
# version del aviso. Si el comprador publica una enmienda, cambia
# updateDate, cambia la clave, y se vuelve a pagar la peticion; lo que NO
# se hace es reconsultar la misma version, que es lo que ahorra cuota.
#
# Tabla aparte de cache_descripciones a proposito: esa la llena el
# escaner con el texto CORTADO en config.MAX_CHARS_DESCRIPCION, y
# mezclarla aqui dejaria el texto largo en la mano de quien solo queria
# 3.000 caracteres, cambiandole el prompt sin avisar.
# --------------------------------------------------------------------------
SIN_PLIEGO = "\x00pliego_vacio"


def cache_pliego(notice_id: str, actualizado: str, texto: str) -> None:
    """Guarda la descripcion larga de este aviso y de ESTA version."""
    if not notice_id:
        return
    init_db()
    with _lock, _conexion() as c:
        c.execute(
            "INSERT OR REPLACE INTO cache_pliegos "
            "(notice_id, actualizado, texto, guardado) VALUES (?,?,?,?)",
            (str(notice_id), str(actualizado or ""),
             texto if texto else SIN_PLIEGO, _ahora()),
        )


def leer_pliego(notice_id: str, actualizado: str = "") -> str | None:
    """
    El pliego cacheado de esa version, "" si se guardo vacio, o None si
    NUNCA se ha preguntado.

    None y "" tienen que ser distintos, y por eso no se devuelve "" para
    las dos: "" es "SAM.gov no tiene descripcion para este aviso", que ya
    se sabe y no hay que volver a pagar; None es "todavia no se ha
    mirado", que es la unica senal para ir a la API.
    """
    if not notice_id:
        return None
    init_db()
    with _lock, _conexion() as c:
        fila = c.execute(
            "SELECT texto FROM cache_pliegos WHERE notice_id = ? "
            "AND actualizado = ?",
            (str(notice_id), str(actualizado or "")),
        ).fetchone()
    if not fila:
        return None
    return "" if fila[0] == SIN_PLIEGO else fila[0]


def pliego_consultado(notice_id: str, actualizado: str = "") -> bool:
    """Esa version del aviso ya se le pregunto a SAM.gov, tenga texto o no."""
    if not notice_id:
        return False
    init_db()
    with _lock, _conexion() as c:
        fila = c.execute(
            "SELECT 1 FROM cache_pliegos WHERE notice_id = ? "
            "AND actualizado = ?",
            (str(notice_id), str(actualizado or "")),
        ).fetchone()
    return fila is not None


def rango_buscado(desde: str, hasta: str) -> bool:
    """Ese tramo de fechas ya se consulto hoy y no hay que volver a pedirlo."""
    init_db()
    with _lock, _conexion() as c:
        f = c.execute(
            "SELECT 1 FROM rangos_buscados WHERE desde=? AND hasta=? AND dia=?",
            (desde, hasta, _hoy()),
        ).fetchone()
        return f is not None


# Centinela para "se intento estructurar y no se pudo".
#
# Sin el, un fallo se volveria a intentar en cada llamada. El caso tipico es el
# 429: sin cuota se gasta una llamada, falla, y como no se guarda el fallo, la
# SIGUIENTE tambien la gasta y tambien falla. Con el centinela, la segunda vez
# sale de la cache y es gratis.
SIN_ESTRUCTURA = "__sin_estructura__"


def guardar_estructura(notice_id: str, datos: dict, modelo: str = "") -> None:
    """Guarda el JSON validado de un aviso. datos={} guarda el centinela."""
    import json as _json
    init_db()
    texto = _json.dumps(datos, ensure_ascii=False) if datos else SIN_ESTRUCTURA
    with _lock, _conexion() as c:
        c.execute(
            "INSERT OR REPLACE INTO cache_estructura "
            "(notice_id, datos, modelo, guardado) VALUES (?,?,?,?)",
            (notice_id, texto, modelo or "", _ahora()),
        )


def leer_estructura(notice_id: str) -> tuple[dict, str, float]:
    """
    (datos, modelo, edad_minutos) de la cache. ({}, "", -1) si no hay fila.

    La EDAD importa porque el fallo tambien se cachea, y reintentarlo en cada
    llamada es lo contrario de lo que se quiere: una clave invalida hace que
    los cuatro modelos de la cola fallen uno por uno, y si eso se repite en
    cada /pdf son cuatro llamadas por cada pulsacion del usuario.

    Con la edad, quien llama decide: si el fallo es viejo (mas de
    MINUTOS_REINTENTO), se vuelve a intentar, porque un 429 de las tres de la
    madrugada a las once de la manana ya no aplica.
    """
    import json as _json
    from datetime import datetime as _dt
    init_db()
    with _lock, _conexion() as c:
        fila = c.execute(
            "SELECT datos, modelo, guardado FROM cache_estructura "
            "WHERE notice_id = ?", (notice_id,),
        ).fetchone()
    if not fila:
        return {}, "", -1.0
    try:
        edad = (_dt.now(timezone.utc)
                - _dt.fromisoformat(fila[2])).total_seconds() / 60.0
    except (ValueError, TypeError):
        edad = -1.0
    if fila[0] == SIN_ESTRUCTURA:
        return {}, "", edad
    try:
        return _json.loads(fila[0]), (fila[1] or ""), edad
    except (ValueError, TypeError):
        # JSON roto: se devuelve como si no hubiera cache y se vuelve a
        # intentar. Peor que no tener cache, pero no rompe nada.
        return {}, "", -1.0


def limpiar_cache_estructura(dias: int = 30) -> int:
    """Borra estructuras de mas de `dias` dias. Devuelve cuantas."""
    init_db()
    with _lock, _conexion() as c:
        n = c.execute(
            "DELETE FROM cache_estructura WHERE guardado < ?",
            (_hace(dias),),
        ).rowcount
    return max(0, n)


def guardar_analisis(analisis: dict) -> None:
    """
    Persiste el analisis completo de Gemini de un aviso VIABLE.

    Antes no se guardaba: store.marcar() solo anotaba el id, el titulo, si
    era viable y el puntaje. Todo lo demas (producto, cantidades, precios,
    margen) vivia en memoria durante el barrido y se perdia al terminar. Sin
    esto, /pdf no tendria de donde sacar los datos para armar la orden de
    compra.

    Se guarda como JSON y no con columnas sueltas a proposito: el esquema de
    Gemini cambia cada vez que se toca el prompt (ayer se le anadio
    query_google_proveedores). Con columnas fijas habria que migrar la tabla
    cada vez; con un TEXT que guarda el JSON, cualquier campo nuevo se
    guarda solo.

    Solo se guarda lo viable. Un descarte no genera ninguna orden de compra.
    """
    if not isinstance(analisis, dict):
        return
    import json as _json

    nid = str(analisis.get("notice_id") or "").strip()
    if not nid:
        return
    init_db()
    try:
        with _lock, _conexion() as c:
            c.execute(
                "CREATE TABLE IF NOT EXISTS analisis_guardados ("
                "  notice_id TEXT PRIMARY KEY,"
                "  fecha TEXT NOT NULL,"
                "  viable INTEGER NOT NULL DEFAULT 1,"
                "  cuerpo TEXT NOT NULL)"
            )
            c.execute(
                "INSERT OR REPLACE INTO analisis_guardados"
                "(notice_id, fecha, viable, cuerpo) VALUES (?,?,1,?)",
                (nid, _ahora(), _json.dumps(analisis, ensure_ascii=False)[:60000]),
            )
    except sqlite3.Error as e:
        print(f"[store] No se pudo guardar el analisis de {nid}: {e}")


def _leer_analisis(fila) -> dict:
    if not fila:
        return {}
    import json as _json
    try:
        return _json.loads(fila[0]) or {}
    except (ValueError, TypeError):
        return {}


def leer_analisis_id(notice_id: str) -> dict:
    """
    El analisis guardado de ESTE aviso, o {}. Nunca lanza.

    A diferencia de `analisis_recientes`, que sirve las novedades para la
    ficha `/pdf`, esta devuelve UNO concreto por su clave y sin mirar el
    `viable`: se usa para comparar el estado ACTUAL de un pliego con el
    que teniamos la vez anterior (enmiendas, cantidades), y para eso hace
    falta el registro exacto, no la lista de las ultimas.

    Se crea la tabla de la misma forma perezosa que el resto del modulo:
    `CREATE TABLE IF NOT EXISTS` sobre un esquema ya existente no lo
    toca, solo anade si falta. Un error de base no puede tumbar quien
    llame: devuelve {} y quien llama decide con lo que haya.
    """
    nid = str(notice_id or "").strip()
    if not nid:
        return {}
    init_db()
    try:
        with _lock, _conexion() as c:
            c.execute(
                "CREATE TABLE IF NOT EXISTS analisis_guardados ("
                "  notice_id TEXT PRIMARY KEY,"
                "  fecha TEXT NOT NULL,"
                "  viable INTEGER NOT NULL DEFAULT 1,"
                "  cuerpo TEXT NOT NULL)"
            )
            fila = c.execute(
                "SELECT cuerpo FROM analisis_guardados WHERE notice_id = ?",
                (nid,),
            ).fetchone()
    except sqlite3.Error:
        return {}
    return _leer_analisis(fila)


# ---------------------------------------------------------------------------
# Fase 22: MEMORIA LOCAL DE DESCARTES.
#
# Por notice_id y HUELLA del motivo, no por fecha: lo que se quiere evitar
# es re-alertar la misma basura identica barrido tras barrido, y eso
# depende de que el aviso siga cayendo por LO MISMO con el MISMO texto,
# no de cuanto tiempo ha pasado.
#
# Es una tabla NUEVA (`CREATE TABLE IF NOT EXISTS`) y no una columna
# anadida a `licitaciones_procesadas`: el esquema existente no se toca,
# y una tabla que no existia no puede romper a nadie.
#
# Solo se usan los cortes de las compuertas de la Fase 22, asi que un
# aviso que hoy se notifica sigue notificandose exactamente igual.
# ---------------------------------------------------------------------------
_DESCARTES_DDL = (
    "CREATE TABLE IF NOT EXISTS descartes_friccion ("
    "  notice_id TEXT PRIMARY KEY,"
    "  motivo    TEXT,"
    "  huella    TEXT,"
    "  fecha     TEXT)"
)


def huella_descarte(notice_id: str, motivo, contenido) -> str:
    """
    La huella de UN descarte: que aviso, que motivo y que texto.

    Se calcula aqui y no en el escaner para que el criterio este en un
    solo sitio: si un dia hay que anadir algo a la huella, se anade en un
    sitio. Hash corto (16 hex) porque es un identificador y no un
    documento; dos descartes iguales colisionan y eso es exactamente lo
    que se quiere.
    """
    import hashlib
    partes = [
        str(notice_id or "").strip().lower(),
        " ".join(str(motivo or "").split()).lower(),
        " ".join(str(contenido or "").split()).lower()[:2000],
    ]
    return hashlib.sha1("\x1f".join(partes).encode("utf-8",
                                                   "replace")).hexdigest()[:16]


def registrar_descarte(notice_id: str, motivo, huella) -> None:
    """
    Anota (o reanota) el motivo por el que cayo este aviso. Nunca lanza.

    `INSERT OR REPLACE`: el ultimo motivo manda, porque es el que se vio
    en el barrido mas reciente.
    """
    nid = str(notice_id or "").strip()
    if not nid or not str(huella or "").strip():
        return
    init_db()
    try:
        with _lock, _conexion() as c:
            c.execute(_DESCARTES_DDL)
            c.execute(
                "INSERT OR REPLACE INTO descartes_friccion"
                "(notice_id, motivo, huella, fecha) VALUES (?,?,?,?)",
                (nid, str(motivo or "")[:500], str(huella), _ahora()),
            )
    except sqlite3.Error as e:
        print(f"[store] No se pudo registrar el descarte de {nid}: {e}")


def descarte_previo(notice_id: str, huella: str) -> str:
    """
    El motivo registrado si ESTE descarte ya se vio, o "" si es nuevo.

    La comparacion es por huella y no por motivo suelto: el mismo aviso
    cayendo por lo mismo con el mismo texto es basura identica y no
    merece un segundo aviso; el mismo aviso cayendo por OTRO motivo es
    noticia nueva y hay que contarlo.
    """
    nid = str(notice_id or "").strip()
    h = str(huella or "").strip()
    if not nid or not h:
        return ""
    init_db()
    try:
        with _lock, _conexion() as c:
            c.execute(_DESCARTES_DDL)
            fila = c.execute(
                "SELECT motivo, huella FROM descartes_friccion"
                " WHERE notice_id = ?", (nid,),
            ).fetchone()
    except sqlite3.Error:
        return ""
    if not fila:
        return ""
    return str(fila[0] or "") if str(fila[1] or "") == h else ""


def limpiar_descartes(dias: int | None = None) -> int:
    """
    Borra los descartes mas viejos que `dias` (o
    config.MEMORIA_DESCARTES_DIAS). Devuelve cuantos se fueron.

    Sin este barrido la tabla crece un registro por aviso descartado por
    dia, que a un anio son miles de filas que nadie vuelve a leer.
    """
    try:
        limite = int(dias) if dias is not None else int(
            getattr(config, "MEMORIA_DESCARTES_DIAS", 30))
    except (TypeError, ValueError):            # pragma: no cover
        limite = 30
    init_db()
    try:
        with _lock, _conexion() as c:
            c.execute(_DESCARTES_DDL)
            cur = c.execute(
                "DELETE FROM descartes_friccion WHERE fecha < ?",
                (_hace(max(1, limite)),),
            )
            # Fase 23: la tabla de firmas va a la misma edad que la de los
            # descartes a la que sirve. Se borra aparte y no se suma al
            # retorno: el numero que devuelve esta funcion es "cuantos
            # descartes se limpiaron" y meter filas de firmas ahi lo
            # convertiria en otra pregunta.
            try:
                c.execute(_FIRMA_DDL)
                c.execute("DELETE FROM descartes_firma WHERE fecha < ?",
                          (_hace(max(1, limite)),))
            except sqlite3.Error:              # pragma: no cover
                pass
            return int(cur.rowcount or 0)
    except sqlite3.Error:                      # pragma: no cover
        return 0


# ---------------------------------------------------------------------------
# Fase 23: WHITELIST de `descarte_motivo`.
#
# Hallazgo abierto en la Fase 10: `_contar_descarte` saca la clave con
# `m.split(":")[0]`, asi que cualquier cadena que llegue con dos puntos se
# cuela en `DESCARTE_POR_MOTIVO`, y de ahi al resumen, al meta-analisis y
# a la ficha de Telegram. Una clave mal escrita ahi no truena: se pierde,
# y lo que no se ve no se recalibra.
#
# La lista es CERRADA y no sale por variable de entorno a proposito: una
# whitelist que se puede ampliar desde el entorno no es una whitelist, es
# una sugerencia. Quien anada un motivo nuevo tiene que anadirlo aqui, y
# ese es justo el coste que se quiere pagar.
#
# Se aplica en `scanner.escanear`, en la FRONTERA DE SALIDA, sobre
# `resumen["descarte_motivo"]`: es el diccionario que leen el
# meta-analisis, la autocalibracion y la ficha de Telegram, y es ahi
# donde una clave inventada hace dano. El contador interno
# `DESCARTE_POR_MOTIVO` se queda como estaba, que es el que depura la
# lista y el que la suite de la Fase 4 mide.
#
# Solo estas dos claves son producibles hoy: `-100 veto` es el prefijo de
# `f"-100 veto: {etiqueta}: {motivo}"` (exclusion_ingesta y
# rechazo_estructura), y `high_complexity_defense` es
# `filters.TAG_ALTA_COMPLEJIDAD`, el unico otro motivo que trae el
# separador `": "` Y una de las palabras que el contador mira.
# ---------------------------------------------------------------------------
MOTIVOS_DESCARTE_PERMITIDOS: tuple = (
    "-100 veto",
    "high_complexity_defense",
)


def validar_descarte_motivo(datos) -> tuple[dict, dict]:
    """
    (lo valido, lo rechazado) de un dict `descarte_motivo`. Nunca lanza.

    `lo valido` respeta el orden de insercion de `datos`; `lo rechazado`
    trae las claves fuera de la whitelist con su cuenta, para que lo que
    se tire se pueda VER en el log en vez de desaparecer en silencio. Un
    filtro que descarta datos sin decirlo es otro tipo de bug, y este es
    el sitio donde se pago caro la primera vez.
    """
    validos: dict = {}
    rechazados: dict = {}
    if not isinstance(datos, dict):
        return validos, rechazados
    for clave, n in datos.items():
        k = str(clave or "").strip() or "(vacia)"
        if k in MOTIVOS_DESCARTE_PERMITIDOS:
            try:
                cuenta = max(0, int(n))
            except (TypeError, ValueError):     # pragma: no cover
                cuenta = 0
            validos[k] = validos.get(k, 0) + cuenta
        else:
            rechazados[k] = rechazados.get(k, 0) + 1
    return validos, rechazados


# ---------------------------------------------------------------------------
# Fase 23: FIRMA de cambios de un descartado.
#
# La huella de `descartes_friccion` cubre motivo + titulo + producto, y
# con eso basta para no re-alertar basura identica. Lo que NO cubre es el
# pliego: un aviso descartado puede seguir cayendo por lo mismo mientras
# su cierre se mueve o le entra una enmienda, y ahi el "ya lo vimos" es
# falso -- el aviso dejo de ser el mismo aviso.
#
# Tabla NUEVA otra vez, y por la misma razon de siempre:
# `CREATE TABLE IF NOT EXISTS` no toca el esquema que ya existe, y una
# tabla que no existia no puede romper a nadie.
# ---------------------------------------------------------------------------
_FIRMA_DDL = (
    "CREATE TABLE IF NOT EXISTS descartes_firma ("
    "  notice_id TEXT PRIMARY KEY,"
    "  enmiendas TEXT,"
    "  cierre    TEXT,"
    "  texto     TEXT,"
    "  fecha     TEXT)"
)


def guardar_firma_descarte(notice_id: str, firma) -> None:
    """Guarda la firma de cambios de ESTE descarte. Nunca lanza."""
    nid = str(notice_id or "").strip()
    if not nid or not isinstance(firma, dict) or not firma:
        return
    init_db()
    try:
        with _lock, _conexion() as c:
            c.execute(_FIRMA_DDL)
            c.execute(
                "INSERT OR REPLACE INTO descartes_firma"
                " (notice_id, enmiendas, cierre, texto, fecha)"
                " VALUES (?,?,?,?,?)",
                (nid,
                 str(firma.get("enmiendas") or "")[:64],
                 str(firma.get("cierre") or "")[:64],
                 str(firma.get("texto") or "")[:64],
                 _ahora()),
            )
    except sqlite3.Error as e:
        print(f"[store] No se pudo guardar la firma de {nid}: {e}")


def firma_descarte(notice_id: str) -> dict:
    """
    La firma guardada de ESTE descarte, o {}. Nunca lanza.

    Se crea la tabla de la misma forma perezosa que el resto del modulo:
    sobre un esquema ya existente no toca nada, solo anade si falta.
    """
    nid = str(notice_id or "").strip()
    if not nid:
        return {}
    init_db()
    try:
        with _lock, _conexion() as c:
            c.execute(_FIRMA_DDL)
            fila = c.execute(
                "SELECT enmiendas, cierre, texto FROM descartes_firma"
                " WHERE notice_id = ?", (nid,),
            ).fetchone()
    except sqlite3.Error:                      # pragma: no cover
        return {}
    if not fila:
        return {}
    return {"enmiendas": str(fila[0] or ""),
            "cierre": str(fila[1] or ""),
            "texto": str(fila[2] or "")}


def campos_de_firma(nueva, previa) -> list:
    """
    Los campos que CAMBIARON entre dos firmas, en este orden. Nunca lanza.

    Solo se compara lo que las dos tienen: un campo vacio en cualquiera de
    las dos no es un cambio, es una ausencia de dato, y contar ausencia
    como novedad seria re-alertar por no haber leido el pliego.
    """
    if not isinstance(nueva, dict) or not isinstance(previa, dict):
        return []
    salen: list = []
    for campo in ("enmiendas", "cierre", "texto"):
        a = str(nueva.get(campo) or "")
        b = str(previa.get(campo) or "")
        if a and b and a != b:
            salen.append(campo)
    return salen


def analisis_recientes(limite: int = 10) -> list[dict]:
    """Los analisis viables guardados, del mas nuevo al mas viejo."""
    init_db()
    try:
        with _lock, _conexion() as c:
            c.execute(
                "CREATE TABLE IF NOT EXISTS analisis_guardados ("
                "  notice_id TEXT PRIMARY KEY,"
                "  fecha TEXT NOT NULL,"
                "  viable INTEGER NOT NULL DEFAULT 1,"
                "  cuerpo TEXT NOT NULL)"
            )
            filas = c.execute(
                "SELECT cuerpo FROM analisis_guardados "
                "WHERE viable = 1 ORDER BY fecha DESC LIMIT ?",
                (max(1, int(limite)),),
            ).fetchall()
    except sqlite3.Error:
        return []
    out = []
    for f in filas:
        a = _leer_analisis(f)
        if a:
            out.append(a)
    return out


def buscar_por_solicitud(texto: str) -> dict:
    """
    Busca un analisis guardado por numero de solicitud de SAM.gov.

    Acepta coincidencia parcial, porque el usuario puede escribirlo sin los
    guiones o con distinta capitalizacion. Con la busqueda exacta fallaria
    justo en el uso normal.
    """
    if not texto:
        return {}
    limpio = str(texto).strip().upper()
    if not limpio:
        return {}
    # Primero exacta, luego parcial: la exacta es la rapida y la correcta.
    for a in analisis_recientes(limite=60):
        if str(a.get("solicitation") or "").strip().upper() == limpio:
            return a
        if str(a.get("notice_id") or "").strip().upper() == limpio:
            return a
    for a in analisis_recientes(limite=60):
        for campo in ("solicitation", "notice_id", "title"):
            v = str(a.get(campo) or "").upper()
            if v and (limpio in v or v in limpio):
                return a
    return {}


def marcar_rango(desde: str, hasta: str) -> None:
    init_db()
    with _lock, _conexion() as c:
        c.execute(
            "INSERT OR REPLACE INTO rangos_buscados (desde, hasta, dia) VALUES (?,?,?)",
            (desde, hasta, _hoy()),
        )


def guardar_busqueda(opp: dict) -> None:
    """Cachea el aviso completo.

    Con una ventana de 10 dias la API se consulta en bloques de 2 dias: son
    5 peticiones por barrido, y con barridos cada 2 h serian 60 al dia. La
    cache hace que los tramos ya vistos cuesten 0 peticiones y que un aviso
    reanalizado tampoco.
    """
    import json as _json
    nid = opp.get("noticeId")
    posted = str(opp.get("postedDate") or "")
    if not nid or not posted:
        return
    try:
        datos = _json.dumps(opp, ensure_ascii=False)
    except (TypeError, ValueError):
        return
    with _lock, _conexion() as c:
        c.execute(
            "INSERT OR REPLACE INTO cache_busqueda (notice_id, posted_date, datos, guardado) "
            "VALUES (?,?,?,?)",
            (nid, posted, datos, _ahora()),
        )


def desde_cache(dias: int) -> list[dict]:
    """Avisos cacheados publicados dentro de la ventana de N dias."""
    return desde_cache_rango(dias, 0)


def desde_cache_rango(dias_max: int, dias_min: int = 0) -> list[dict]:
    """
    Avisos cacheados publicados entre hace(dias_max) y hace(dias_min).

    Es lo que hace posible el fetching incremental: la parte vieja de la
    ventana (que ya no cambia) sale de la base y la reciente se pide a la API.
    """
    import json as _json
    init_db()
    with _lock, _conexion() as c:
        filas = c.execute(
            "SELECT datos FROM cache_busqueda WHERE posted_date >= ? AND posted_date < ?",
            (_hace(dias_max), _hace(dias_min)),
        ).fetchall()
    salida = []
    for (crudo,) in filas:
        try:
            salida.append(_json.loads(crudo))
        except ValueError:
            continue
    return salida


def limpiar_cache_busqueda(dias: int = 30) -> int:
    init_db()
    with _lock, _conexion() as c:
        n = c.execute(
            "SELECT COUNT(*) FROM cache_busqueda WHERE posted_date < ?", (_hace(dias),)
        ).fetchone()[0]
        c.execute("DELETE FROM cache_busqueda WHERE posted_date < ?", (_hace(dias),))
        c.execute("DELETE FROM rangos_buscados WHERE dia < ?", (_hace(3),))
        return n


def total_procesadas() -> int:
    # Autoinicializable por el mismo motivo que quota.estado(): lo llama
    # texto_estado() desde los botones del menu, y en un proceso recien
    # arrancado la tabla todavia no existe.
    init_db()
    with _lock, _conexion() as c:
        return c.execute("SELECT COUNT(*) FROM licitaciones_procesadas").fetchone()[0]
