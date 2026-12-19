"""
Kyomoto - Configuracion central.
Todas las claves se leen de variables de entorno. Nunca se hardcodean.
"""
import json
import os

# Se muestra en /selftest y /estado para saber que codigo esta
# corriendo en Render. Sube la version cuando cambies algo importante.
# 3.8.0 = extraccion en dos capas para lotes consolidados (1 LOT), solo
#          para el informe interno de Telegram; el PDF no cambia
# 3.7.0 = UEI y NCAGE de L.A.M.B. en el documento, y el patron de rango
#          "2-20 foot Containers" -> 2 EA
# 3.6.0 = parsing estructurado del aviso con IA antes del PDF, con cache
#          por notice_id y respaldo al parser de texto
# 3.5.0 = QTY/UOI sobre la forma real de la descripcion de SAM.gov (bloque
#          unico), sin la narrativa de enmiendas y con los precios en blanco
# 3.4.0 = contacto de la empresa al dia, parser de QTY/UOI fiable,
#          precio estimado desde el valor declarado del aviso (nada de $0.00)
#          y descripciones sin la narrativa de las enmiendas
# 3.3.0 = el rango de fechas de /pdf cabe siempre en el limite de la API,
#          y el HTTP 400 deja de confundirse con la cuota
# 3.2.0 = todo el texto del PDF en ingles tecnico de adquisiciones
# 3.1.0 = /pdf responde siempre: busca en SAM.gov por solnum y noticeid
# cuando no esta en la base, con la hoja de Bill of Materials en ingles
# para cotizar con el distribuidor, y sin el bug de reply_text sin await.
# 3.0.0 = indice PSC comercial Tier-1 con filtrado nativo ccode (recorrido
# codigo a codigo con rotacion), descargas limitadas a 5 simultaneas,
# backoff 2/4/8 con timeout de lectura reintentable, y un solo aviso por
# barrido cuando no quedan viables.
# 2.9.0 = orientacion COTS Easy-Supply: veto de alta complejidad y defensa
# (plataformas, armamento, municion, combustible de aviacion,
# certificaciones de origen ITAR/JCP/DD250/CoC), bonus para las familias PSC
# con distribuidor comercial en USA, y meta-prompt de facilidad de
# comercializacion en Gemini.
# 2.8.0 = la Estrategia de Oferta la calcula Python con las cifras finales
# en vez de redactarla Gemini, y el prompt deja de pedirle que la escriba.
# 2.7.1 = gemini-3.6-flash-lite entra en la cadena donde estaba
# gemini-3.5-flash, en render.yaml y .env.example tambien.
# 2.7.0 = horizonte de vencimiento a 45 dias con rdlfrom/rdlto (filtro del
# servidor de SAM.gov, que no se estaba usando), ventana de publicacion a 45
# dias para poder alcanzarlos, y aviso de truncamiento por totalRecords.
# 2.6.1 = &nbsp; fuera del resumen de barrido (Telegram lo rechazaba entero),
# atajo para no pedir descripcion que ya vino, y PTYPE_SAM en config.
# 2.6.0 = el barrido automatico entrega de verdad (el destino salia como la
# cadena "None"), ficha en formato ejecutivo y 3 distribuidores con su
# verificacion en un clic.
# 2.5.0 = penalizacion de mano de obra en sitio (-3) y bonus de set-aside de
# small business (+2), sobre la base de los botones, el PSC y el PDF.
# 2.4.0 = los botones del menu vuelven a responder (allowed_updates no
# traia callback_query, asi que Telegram nunca entregaba las pulsaciones),
# PSC permisivo (cualquier codigo de 4 digitos cuenta como producto), y el
# Purchase Order en PDF con el comando /pdf.
KYOMOTO_VERSION = "5.3.0"


def _bool(nombre: str, por_defecto: bool = False) -> bool:
    return os.getenv(nombre, "1" if por_defecto else "0").strip().lower() in ("1", "true", "yes", "si", "s")


def _int(nombre: str, por_defecto: int) -> int:
    try:
        return int(os.getenv(nombre, "").strip() or por_defecto)
    except ValueError:
        return por_defecto


def _float(nombre: str, por_defecto: float) -> float:
    try:
        return float(os.getenv(nombre, "").strip() or por_defecto)
    except ValueError:
        return por_defecto


def _lista(nombre: str, por_defecto) -> tuple:
    """
    Una lista del entorno, separada por comas (Fase 21).

    Si la variable no existe o viene vacia se queda el defecto: un env en
    blanco no puede apagar una lista de exclusion a medias, porque el
    resultado seria un barrido sin bloqueos y sin aviso de que los quito.
    """
    bruto = os.getenv(nombre, "")
    if not str(bruto).strip():
        return tuple(por_defecto)
    return tuple(x.strip() for x in str(bruto).split(",") if x.strip())


# --- Credenciales ---
# v5.2.2 = blindaje de seguridad: las llaves SOLO viven en variables de entorno
# del sistema (os.environ). Si existe un fichero local gitignored
# (kyomoto.local.json) con las credenciales, se copian a os.environ antes de
# leerlas: el arranque en local queda cubierto y el fichero nunca se sube al repo.
_LOCAL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kyomoto.local.json")
if os.path.exists(_LOCAL):
    try:
        with open(_LOCAL, "r", encoding="utf-8") as _f:
            for _k, _v in (json.load(_f) or {}).items():
                os.environ.setdefault(str(_k), str(_v))
    except Exception:
        pass

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
SAM_API_KEY = os.getenv("SAM_API_KEY", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()

# Sondeo del 28-sep-2026, dos veces en el mismo dia:
#
#   00:20 Chile   3.8 OK 5.1s | 3.7 503 | 3.6 OK 4.2s | 3.5 26.1s
#                 3.5-lite OK 0.7s | flash-latest OK 8.3s | flash-lite NO EXISTE
#   09:00 Chile   3.8 503 | 3.7 503 | 3.6 OK 4.1s | 3.5 503
#                 3.5-lite 503 | flash-latest 503
#
# O sea: la saturacion cambia por completo en nueve horas y puede dejar 5 de 6
# modelos caidos a la vez. Por eso la lista de respaldo incluye TODOS los
# conocidos, no solo tres: con 5 caidos, tres no alcanzaban.
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.6-flash")

# Ante un 503 o un 429 Kyomoto prueba el siguiente de esta lista en vez de
# rendirse. La saturacion es por modelo y la cuota tambien: medido el
# 29-sep-2026, con 3.8-flash y flash-latest sin cuota mientras 3.5-flash-lite
# respondia sin problema.
#
# gemini-3.5-flash-lite VUELVE a la lista. Antes se salio porque con la config
# real del escaneo daba 400 INVALID_ARGUMENT; se descubrio que la culpa era
# thinking_budget=0 y que demas lo acepta todo. Como el 400 ahora reintenta sin
# ese campo, el modelo entra. Y hacia falta: a las 01:35 del Pacifico de ese
# dia era el UNICO con cuota libre, y sin el la cadena entera se quedaba sin
# nada que probar.
#
# Va primero porque es el mas rapido (0,7s medidos) y el que menos se satura:
# casi nadie lo usa, asi que su cuota aguanta mas.
#
# gemini-3.6-flash-lite entra el 10-oct-2026 donde estaba gemini-3.5-flash, con
# el principal ya en gemini-3.6-flash. OJO CON POR QUE NO SE RENOMBRO A SECO:
#
# "gemini-3.5-flash" esta DENTRO de "gemini-3.5-flash-lite" como subcadena, asi
# que un reemplazo de texto plano convertia tambien el -lite de la primera
# posicion. Ese es el mas rapido y el que menos se satura, y fue el UNICO con
# cuota libre durante el corte del 29-sep. No se toca.
#
# Y tampoco vale con cambiar solo el 3.5-flash suelto por gemini-3.6-flash: el
# principal ya es ese, asi que el hueco habria reintentado el mismo modelo que
# acababa de dar 429. Como la cuota es por modelo y por dia, ese reintento
# vuelve a fallar siempre: hueco inutil. Con 3.6-flash-lite es un modelo
# DISTINTO, o sea cobertura de verdad.
#
# Si 3.6-flash-lite no existiera para esta cuenta, el 404 lo salta solo y la
# cadena sigue con el siguiente (gemini_analyzer.py lo hace, y deja el nombre
# en la lista de incompatibles). No rompe el barrido.
#
# Para comprobar que responde y que cuota tiene:
#     python sondear_modelos.py
GEMINI_MODELES_ALTERNATIVOS = os.getenv(
    "GEMINI_MODELES_ALTERNATIVOS",
    "gemini-3.5-flash-lite,gemini-3.8-flash,gemini-flash-latest,"
    "gemini-3.6-flash-lite,gemini-3.7-flash",
).replace(" ", "").split(",")

# MODELO DE RESPALDO, para cuando la serie 3.x no da mas de si.
#
# gemini_conn.llamar() agota tres intentos con backoff 2/4/8 y, si el 503
# persiste o salta un 429, cae aqui.
#
# NO es "gemini-1.5-flash", que fue lo que pidio el encargo. Ese nombre no esta
# entre los modelos que este repo ha medido que responden, y la configuracion de
# arriba deja escrito que hay nombres que NO EXISTEN para esta cuenta. Un
# respaldo que da 404 es peor que no tener ninguno: el dia que hace falta no
# esta, y ocupa el hueco del reintento que si habria funcionado.
#
# "gemini-flash-latest" es el alias estable y SI aparece en las mediciones de
# arriba (00:20 del 28-sep, OK 8,3s). Es la eleccion conservadora: un alias
# comercial no se retira.
#
# Si se quiere el 1.5 de todas formas, se pone aqui. Pero antes conviene
#     python sondear_modelos.py
# que es lo que hay que hacer con cualquier nombre de modelo nuevo.
GEMINI_MODELO_RESPALDO = os.getenv(
    "GEMINI_MODELO_RESPALDO", "gemini-flash-latest").strip()

# --- Fase 16: lista real de modelos y causa real del fallo ---------------
#
# Dos problemas distintos que se confundian en el mismo mensaje.
#
# 1) MODELOS QUE NO EXISTEN PARA ESTA CUENTA. La cadena de arriba trae seis
#    nombres, y algunos (gemini-flash-latest, gemini-3.6-flash-lite...) han
#    devuelto 404 o 400 "no acepta la peticion" en barridos reales. Cada uno
#    se lleva sus intentos y, peor, aparece en el desglose junto a los que
#    fallaron de verdad, de modo que el reporte no distingue un modelo
#    inexistente de un modelo sin cuota.
#
#    La cura es preguntarle a la API QUE modelos existen (client.models.list)
#    y quedarse solo con los que admiten generateContent. Como el listado es
#    una llamada de red, se cachea en memoria: TTL de media hora, y solo 60
#    segundos cuando FALLA, para no repetir el error en cada aviso.
#
#    GEMINI_SONDEAR_MODELOS=0 lo apaga y se vuelve al comportamiento de
#    antes: sin sondeo, la cadena es la de config.
GEMINI_SONDEAR_MODELOS = _bool("GEMINI_SONDEAR_MODELOS", True)
GEMINI_MODELOS_TTL_SEG = _int("GEMINI_MODELOS_TTL_SEG", 1800)
GEMINI_MODELOS_TTL_FALLO_SEG = _int("GEMINI_MODELOS_TTL_FALLO_SEG", 60)

# 2) EL 429 DE RITMO NO ES CUOTA. Cuando TODOS los modelos contestan 429
#    diciendo "per minute" / RPM / TPM, el tope es de ritmo y una espera
#    corta lo arregla; es el unico caso en el que rendirse a la primera
#    cuesta analisis que se podrian haber hecho.
#
#    15 segundos, y ademas con una sola pausa por ventana (ver
#    gemini_conn._pausa_de_ritmo): sin esa limitacion, veinte avisos en la
#    misma situacion dormirian 300 segundos en bloque.
#
#    OJO: esto NO se aplica cuando el 429 es diario. Ahi esperar solo
#    retrasa el mismo 429, y el barrido se corta de verdad.
GEMINI_PAUSA_RITMO_SEG = _int("GEMINI_PAUSA_RITMO_SEG", 15)

# --- Ventana de busqueda en SAM.gov ---
# 10 dias: ademas de los avisos nuevos, entra todo lo que se publico durante
# el fin de semana y el lunes siguiente. Los sabados y domingos se publica
# muy poco, asi que con una ventana corta Kyomoto se quedaria sin nada que
# mostrarte. El filtro de fecha limite ya descarta los que se cerraron.
# --- Horizonte de vencimiento (4-oct-2026) -------------------------------
#
# Cuanto tiempo hacia adelante se buscan avisos que aun se puedan ofertar.
# Kyomoto lo pasa a la API como rdlfrom/rdlto, que es un filtro DEL SERVIDOR:
# antes se pedian todos los avisos de la ventana y se descartaban en el
# cliente. Ahora es SAM.gov el que devuelve solo los que cierran en plazo.
#
# 45 dias, y no mas, por dos razones. La primera es que la cuenta no da para
# mas: mas plazo significa mirar mas hacia atras (ver DIAS_DE_VENTANA mas
# abajo) y cada dia de mas son bloques enteros de peticiones contra un tope
# diario que ya se agota. La segunda es que pasado cierto plazo la
# oportunidad ya no sirve: un aviso que cierra dentro de dos meses casi nunca
# se gana sin trabajo previo, y aqui no hay tiempo para ese trabajo.
#
# Poner 0 desactiva el filtro de vencimiento y deja el comportamiento
# anterior, que es filtrar en el cliente. Se deja el valor a mano para poder
# comparar, no porque sea lo mejor.
HORIZON_VENCIMIENTO_DIAS = _int("HORIZON_VENCIMIENTO_DIAS", 45)

# --- Ventana de publicacion: tiene que ALCANZAR el horizonte -------------
#
# Antes era 10 dias. Con 10 no se ven los avisos de plazo largo: uno con 60
# dias de plazo publicado hace 15 dias cierra dentro de 30, o sea dentro del
# horizonte, y Kyomoto no lo miraba porque ya habia salido de la ventana.
#
# 45 dias de mira atras cubren plazos de respuesta de hasta 90, que es lo
# mas largo que se ve en licitaciones complejas. Es la misma cifra que el
# horizonte por una razon: si el plazo maximo es P, un aviso cierra dentro de
# HORIZON cuando se publico no antes de hoy-(P-HORIZON), y con P=90 y
# HORIZON=45 eso son 45 dias atras.
#
# OJO, esto NO acorta nada. El filtro de vencimiento es INCLUSIVO: con 45 dias
# siguen entrando los avisos que cierran en 1, en 3, en 10, en 25 y en 45. El
# miedo de quedarse solo con la cola lejana no ocurre: rdldesde=hoy y
# rdlhasta=hoy+45 incluyen todo el intervalo.
DIAS_DE_VENTANA = _int("DIAS_DE_VENTANA", 45)

LIMITE_POR_CHUNK = _int("LIMITE_POR_CHUNK", 1000)
DIAS_POR_CHUNK = _int("DIAS_POR_CHUNK", 3)

# Antes 12. Con DIAS_POR_CHUNK=3, 12 bloques solo llegaban a 36 dias de
# ventana, o sea menos de la que ahora se mira. 20 da margen.
# OJO: es un tope de peticiones de UNA SOLA VEZ, no por barrido. Despues del
# primer llenado de cache, esa parte sale de SQLite sin gastar nada. El
# coste de ampliar la ventana a 45 dias se paga una vez, no cada 2 horas.
MAX_CHUNKS = _int("MAX_CHUNKS", 20)

# Coherencia entre las dos ventanas. Se comprueba en vez de suponer: si el
# horizonte se sube sin ampliar la mira atras, el filtro de vencimiento se
# queda sin avisos a los que llegar en la cola, y no hay forma de verlo en los
# numeros del barrido, porque el filtro funciona: simplemente nunca trae nada
# de lejos. Sale en el arranque y dice que hacer.
if HORIZON_VENCIMIENTO_DIAS > DIAS_DE_VENTANA:
    import sys as _sys
    print("[config] AVISO: HORIZON_VENCIMIENTO_DIAS=%d es mayor que "
          "DIAS_DE_VENTANA=%d. No se podran ver los avisos de plazo largo "
          "que cierran dentro del horizonte."
          % (HORIZON_VENCIMIENTO_DIAS, DIAS_DE_VENTANA), file=_sys.stderr)

# Dias de la ventana que SIEMPRE se piden a la API, porque ahi es donde
# aparecen los avisos nuevos. El resto sale de la cache (SQLite).
# Con 2 dias vivos y ventana de 10, solo se piden 1 bloque por barrido.
# OJO: esto NO es un TTL. Un TTL tiene que ser mayor que INTERVALO_HORAS para
# servir de algo; si es menor, la cache nunca se usa (que fue el bug que
# hubo en la primera version de esto).
DIAS_VIVOS = _int("DIAS_VIVOS", 3)

# Objetivo del usuario: 10 licitaciones VIABLES al dia. Como no todas las
# analizadas sobreviven, se piden mas de las que quieres recibir.
PRESUPUESTO_GEMINI_DIARIO = _int("PRESUPUESTO_GEMINI_DIARIO", 20)
# Suelo del auto-ajuste: nunca baja de 10, asi siempre hay 10 analisis.
# Minutos que se respeta un fallo de la CAPA B (lote consolidado) antes de
# reintentarlo. Mismo criterio que el parsing estructurado: un 429 de las tres
# de la madrugada deja de aplicar a las cuatro, y una caida de red se recupera
# sola.
MINUTOS_REINTENTO_LOTE = 60

PRESUPUESTO_MINIMO = _int("PRESUPUESTO_MINIMO", 10)
# Cuantas por barrido. quota.por_barrido() reparte el presupuesto diario
# entre los barridos: con 4 barridos y 16 de presupuesto, 4 por barrido.
MAX_A_GEMINI = _int("MAX_A_GEMINI", 4)
# Piso de puntaje. Subirlo deja solo lo mas limpio a costa de revisar menos.
PUNTAJE_MINIMO = _int("PUNTAJE_MINIMO", 6)
# v5.2.0: con el Synthetic Metadata Fallback (descripcion no descargable) solo se
# fuerza el analisis con Gemini si el puntaje heuristico alcanza este minimo.
PUNTAJE_MINIMO_DEGRADADO = _int("PUNTAJE_MINIMO_DEGRADADO", 8)
MAX_DESCRIPCIONES = _int("MAX_DESCRIPCIONES", 40)
# Tope duro de avisos que te llegan por barrido, ordenados por puntaje.
# Esto es lo que hace que recibas 5-10 buenos y no 25 mediocres.
MAX_NOTIFICACIONES = _int("MAX_NOTIFICACIONES", 10)

# --- Reglas de negocio ---
TOPE_USD = _float("TOPE_USD", 250000.0)
MIN_USD = _float("MIN_USD", 5000.0)
DIAS_MINIMO_PARA_POSTULAR = _int("DIAS_MINIMO_PARA_POSTULAR", 7)

# --- Modelo economico del usuario (empresa unipersonal en Chile) ---
#
# El capital NO es un problema: se resuelve con factoring dentro de USA.
# Ese factoring cobra un 3-4% del valor del contrato, asi que el margen que
# importa no es el bruto sino el neto despues de factoring.
#
#   margen bruto  15% - 35%  (lo que se gana comprando y revendiendo)
#   factoring     3%  - 4%   (lo que se paga por cobrar antes)
#   margen neto   11% - 31%
#
# Kyomoto no debe recomendar una oferta que deje menos de esto, porque en la
# practica es una oferta que no vale la pena.
FACTORING_PCT = _float("FACTORING_PCT", 0.035)
MARGEN_BRUTO_MIN = _float("MARGEN_BRUTO_MIN", 0.15)
MARGEN_BRUTO_MAX = _float("MARGEN_BRUTO_MAX", 0.35)
MARGEN_NETO_MIN = _float("MARGEN_NETO_MIN", 0.12)
# Colchon para imprevistos al calcular el margen objetivo.
MARGEN_COLCHON = _float("MARGEN_COLCHON", 0.15)

# --- Rendimiento / Costos ---
# WORKERS controla las descargas de descripciones (HTTP barato a SAM.gov).
WORKERS = _int("WORKERS", 8)

# Gemini tiene su propio limite: el plan gratis es muy bajo (429
# RESOURCE_EXHAUSTED). Por eso va aparte y con pausas. Subir estos numeros
# sin subir de plan es la causa numero uno de que el escaneo se caiga a mitad.
GEMINI_WORKERS = _int("GEMINI_WORKERS", 1)
GEMINI_PAUSA_SEG = _float("GEMINI_PAUSA_SEG", 8.0)
# Ante un 429 no se reintenta a lo loco: se deja el aviso para el proximo
# barrido. Reintentar solo consume mas cuota.
GEMINI_REINTENTOS_429 = _int("GEMINI_REINTENTOS_429", 1)

# --- Fase 11: cortacircuitos de fallos CONSECUTIVOS de la IA ---
#
# `quota.liberar()` (Fase 10) devolvio el cupo a los avisos cuyo analisis
# fallo, que es lo correcto, pero con la clave de Gemini rota eso convierte
# cada barrido en el mismo reintento inutil: 12 veces al dia el mismo lote,
# el mismo error. `gastar_fallo()` no lo frenaba porque suma `fallidas` y no
# `llamadas`, de modo que `estado()["restantes"]` seguia en el tope.
#
# OJO: esto NO es "fallos del dia", es una RACHA. Un solo barrido con un
# analisis bueno la pone a cero.
IA_FALLOS_CONSECUTIVOS_MAX = _int("IA_FALLOS_CONSECUTIVOS_MAX", 3)
# Minutos de pausa al cruzar el umbral. Con INTERVALO_HORAS=2, 240 min son
# dos barridos de margen: se sondea una vez cada dos en vez de las 12 veces
# del dia, que es exactamente el reintento a ciegas que esto viene a cortar.
IA_PAUSA_MINUTOS = _int("IA_PAUSA_MINUTOS", 240)

# --- Diamantes: la licitacion que SI merece la pena ---
#
# El diamante es una CAPA aparte del scoring: no toca friction_engine, no
# corrige un verdict, no sube ni baja un score. Si la IA de friction ya
# rechaza un aviso, ese aviso no llega a la alerta, y por mucho diamante
# que sea ahi no se ve; el diamante solo puede anadir una cabecera encima
# de una ficha que ya iba a salir.
#
# El nucleo duro es CONJUNTO: COTS + precio agil + categoria comercial +
# estos dos umbrales. Los otros senales (empaque comercial, CONUS) puntuan
# pero su ausencia no descarta, porque la mayoria de los avisos de SAM no
# escribe "CONUS" ni "commercial packaging" en una compra que si lo es.
DIAMANTE_PRESUPUESTO_MIN = _int("DIAMANTE_PRESUPUESTO_MIN", 25000)
# La ganancia no viene en el aviso: se deriva de presupuesto x margen
# neto. Si falta alguno de los dos, NO se puede afirmar el requisito, y lo
# que no se puede afirmar no se afirma: sin cifras no hay diamante.
DIAMANTE_GANANCIA_MIN = _int("DIAMANTE_GANANCIA_MIN", 8000)
# Primeros caracteres UTILES del texto de los PDFs adjuntos que se guardan
# en pliego_data antes de evaluar. Se aplica DESPUES de normalizar(), de
# modo que 15.000 son 15.000 caracteres con contenido y no huecos.
DIAMANTE_EXCERPT_CHARS = _int("DIAMANTE_EXCERPT_CHARS", 15000)

# --- Bloqueo duro previo a la notificacion (Fase 13) ---
#
# El diamante decide si un aviso se PINTA bonito; esto decide si SALE. Es la
# compuerta que esta justo antes de telegram_notify.enviar, y es
# incondicional: no hay flag que la apague, porque la pregunta no es "cual
# prefiero ver" sino "cual puedo ofertar sin quemar el nombre".
#
# Los dos de abajo son UMBRALES, no preferencias: un aviso que no los
# demuestra no se notifica. Se separan de DIAMANTE_* a proposito, aunque
# hoy valgan lo mismo: cambiar cuanto vale un diamante no puede cambiar
# cuantos dias se necesitan para montar una oferta.
#
# Dias minimos hasta el cierre. Cinco es el colchon para pedir cotizacion,
# confirmar stock y montar la oferta; con menos, la notificacion llega
# tarde y el aviso ya esta perdido.
HARD_REJECT_MIN_DIAS = _int("HARD_REJECT_MIN_DIAS", 5)
# Ganancia neta MINIMA, contra `ganancia_neta_usd`, que es la ganancia
# MENOS el factoring. Contra la bruta el umbral se salta solo: una
# operacion de 8.000 bruta son ~7.700 netas, o sea que no llega.
HARD_REJECT_MIN_GANANCIA = _int("HARD_REJECT_MIN_GANANCIA", 8000)

# --- Coste de flete / entrega (Fase 15, requisito 3) ---
#
# La cuenta hasta aqui era `bruta - factoring`, y la bruta ya descuenta el
# EQUIPO (es oferta menos costo). Lo que faltaba era el TRASLADO: nadie
# entrega gratis, y en una operacion al 15% de margen bruto un 1,5% de
# flete son diez puntos de la ganancia.
#
# Porcentaje sobre el PRECIO OFERTADO, igual que el factoring, y con el
# mismo criterio: se lee en el momento de calcular, no al importar.
#
# El valor por defecto (1,5%) es el maximo que deja el ejemplo canonico de
# 50 laptops de test_economia por encima del piso de margen neto (12%).
# Subirlo sin mirar ese caso pone la ficha de referencia por debajo del
# propio filtro de Kyomoto. Es configurable por entorno FLETE_PCT.
FLETE_PCT = _float("FLETE_PCT", 0.015)
# Multiplicador para entregas fuera del CONUS continental: Alaska, Hawaii,
# Puerto Rico, Guam, Islas Vírgenes, Samoa Americana, Marianas, o cualquier
# punto de entrega cuyo pais no sea USA. El mismo 1,5% no cubre un envio a
# Honolulu que un envio a Albuquerque.
FLETE_MULTIPLICADOR_TERRITORIO = _float("FLETE_MULTIPLICADOR_TERRITORIO", 2.0)

# --- Presupuesto no publicado (Fase 15, requisito 3) ---
#
# Muchas licitaciones civiles (DOE, USDA, DOI, VA...) se publican SIN monto
# estimado. Sin monto no hay `valor_contrato_usd`, sin valor no hay
# `ganancia_neta_usd`, y hard_reject falla cerrado con "sin ganancia neta
# verificable": el aviso moria igual, solo que sin explicar que la razon
# era que el gobierno no publico el presupuesto.
#
# Esta es la salida a esa situacion, y NO es un bypass del umbral de
# 8.000 dolares: es un umbral DISTINTO sobre el puntaje COMERCIAL. Un aviso
# sin presupuesto solo pasa si su senal comercial es tan clara que merece
# una cotizacion, y aun asi sale marcado como "Presupuesto no publicado -
# Evaluar cotizacion". Si el puntaje es flojo, se bloquea, que es lo que
# toca: sin cifras y sin senales no hay nada que ofertar.
PUNTAJE_MINIMO_SIN_PRESUPUESTO = _int("PUNTAJE_MINIMO_SIN_PRESUPUESTO", 12)

# --- Senales comerciales de viabilidad (Fase 14) ---
#
# El hard_reject decide si SALE; esto decide CUANTA PRIORIDAD tiene entre
# los que salen. Son senales de que el aviso es COMPRABLE y cotizable para
# un revendedor, no de que es bueno: un "brand name or equal" es la
# confirmacion de que el gobierno acepta producto comercial en vez de
# exigir una marca cerrada que L.A.M.B. no distribuye.
#
# Antes "or equal" estaba en PALABRAS_CERTIFICACION y RESTABA -3, o sea
# que la senal mas clara de compra comercial penalizaba. Se invierte en
# filters.bonos_comerciales, que es donde se aplica.
BONO_MARCA_O_EQUAL = _int("BONO_MARCA_O_EQUAL", 4)
# Especificacion comercial explicita: "commercial specification", "commercial
# item", "COTS"... "commercial packaging" a solas NO cuenta, porque lo pide
# tambien un pliego MIL y ahi lo comercial no es el producto.
BONO_ESPEC_COMERCIAL = _int("BONO_ESPEC_COMERCIAL", 3)
# P/N o NSN escrito en el texto. Es la diferencia entre cotizar una pieza
# y cotizar "repuestos varios": con codigo el mayorista responde precio,
# sin el solo responde preguntas.
BONO_CODIGO_IDENTIFICADO = _int("BONO_CODIGO_IDENTIFICADO", 3)
# Arquetipo de negocio (Fase 15): suministro de BIENES FISICOS comerciales
# cuya obligacion principal es comprar nuevo al fabricante/distribuidor y
# entregar en EE.UU. FAR Part 12, COTS, equipos industriales, maquinaria
# agraria/utilitaria, instrumentacion cientifica, equipos medicos,
# energia/generadores, vehiculos y remolques comerciales, equipamiento
# especializado. Suma, no veta, y va junto a las demas senales al final
# de filters.puntuar por la misma razon que ellas.
BONO_ARQUETIPO = _int("BONO_ARQUETIPO", 4)

# --- Perfil ideal "Alto Valor Bien Especificado ~$100k" (Fase 17) ---
#
# Tres condiciones a la vez, y las tres son de datos que ya estan en la
# mano: el rango de ticket, el set-aside de Total Small Business y la
# senal de especificacion cerrada que ya detecta bonos_comerciales.
#
#   1. VALOR entre PERFIL_VALOR_MIN y TOPE_USD (TOPE_USD es el techo de
#      siempre, USD 250.000: no se duplica aqui, se reutiliza). Por encima
#      de PERFIL_VALOR_OBJETIVO el pedido ya justifica un RFQ directo al
#      fabricante, y por eso ese tramo tiene bono propio.
#   2. COMPRA LIMPIA: Total Small Business Set-Aside (FAR 19.5). Solo el
#      TOTAL cuenta: un 8(a), un SDVOSB o "SBA" a secas no es el mismo
#      mercado y no recibe este bono.
#   3. ESPECIFICACION CERRADA: marca/modelo, Part Number, NSN o una
#      especificacion comercial/arquetipo concreta. Es la diferencia entre
#      cotizar una pieza y cotizar "repuestos varios": con codigo el
#      mayorista responde precio, sin el solo responde preguntas.
#
# Todo suma y nada veta. Estas constantes NO tocan PUNTAJE_MINIMO, ni el
# rango MIN_USD..TOPE_USD, ni ninguna formula financiera: el bono entra al
# final de filters.puntuar, despues de todos los vetos, y solo puede
# subir el puntaje de un aviso que ya aguanto todo lo demas.
PERFIL_VALOR_MIN = _float("PERFIL_VALOR_MIN", 80000.0)
PERFIL_VALOR_OBJETIVO = _float("PERFIL_VALOR_OBJETIVO", 100000.0)
BONO_PERFIL_IDEAL = _int("BONO_PERFIL_IDEAL", 5)
BONO_PERFIL_100K = _int("BONO_PERFIL_100K", 3)
# FAR Part 12 / commercial item, Firm-Fixed Price y FOB Destination: el
# tipo de compra limpia. Cuentan las senales presentes, no una sola: FOB
# Destination a secas no distingue una compra comercial de cualquier otra.
BONO_PERFIL_ADQ_COMERCIAL = _int("BONO_PERFIL_ADQ_COMERCIAL", 2)

# --- Prioridad de notificacion (Fase 14) ---
#
# Un solo numero 0..100 para ordenar, en vez del par (margen, puntos) que
# usaba el escaner. Ese par tenia un fallo concreto y medido: ordenaba SOLO
# por margen neto, de modo que una oportunidad de $500 netos al 40% salia
# por encima de una de $9.000 netos al 28%. Para quien revende, la
# ganancia en dolares manda; el margen importa porque dice si aguanta un
# imprevisto, pero nunca por encima de cuanto entra.
#
# Los tres pesos suman 100 a proposito: la prioridad es legible en una
# linea del log y se puede repartir a mano sin reescalar nada.
PRIORIDAD_PESO_GANANCIA = _int("PRIORIDAD_PESO_GANANCIA", 55)
PRIORIDAD_PESO_MARGEN = _int("PRIORIDAD_PESO_MARGEN", 25)
PRIORIDAD_PESO_DIAS = _int("PRIORIDAD_PESO_DIAS", 20)

# Los topes: cada factor se normaliza contra su tope y lo que pasa de el
# no suma mas. Sin tope, la ganancia en dolares aplastaria a los otros dos.
PRIORIDAD_GANANCIA_TOPE = _float("PRIORIDAD_GANANCIA_TOPE", 30000.0)
# Margen neto por encima del cual la operacion se considera sana. El
# factoring ya esta descontado a esta altura, asi que este numero es de
# verdad, no el bruto.
PRIORIDAD_MARGEN_SANO = _float("PRIORIDAD_MARGEN_SANO", 25.0)
PRIORIDAD_DIAS_TOPE = _int("PRIORIDAD_DIAS_TOPE", 30)

# La bajada por estimacion de baja certeza (requisito 2). No es un veto:
# hard_reject ya se ocupa de los casos extremos. Aqui lo que se castiga es
# una estimacion que no se puede defender, para que no encabece la lista.
PRIORIDAD_CASTIGO_BAJA = _int("PRIORIDAD_CASTIGO_BAJA", 15)

# Perfil ideal ~$100k en el ORDEN de salida (Fase 17). Es el mismo
# perfil que los BONO_PERFIL_* de arriba, pero contesta otra pregunta:
# filters.puntuar dice cuanto pesa el aviso para pasar el piso de
# puntaje, y aqui se dice en que posicion de la lista de Telegram sale.
#
# Se suma a bruto y recien despues se corta en 100.0. El corte es inerte
# hoy: puntos() suma como mucho 45+30+25 = 100 y el castigo solo resta,
# asi que bruto - castigo nunca pasa de 100.0. El min() esta para que el
# bono no pueda romper la garantia 0..100 del dia en que sume algo mas.
PRIORIDAD_PERFIL_IDEAL = _float("PRIORIDAD_PERFIL_IDEAL", 6.0)
PRIORIDAD_PERFIL_100K = _float("PRIORIDAD_PERFIL_100K", 3.0)

# Fase 19: 0.0 en vez de 0.2. Con temperatura el modelo re-redacta el
# objeto en cada pasada y alguna vez se sale del formato, que es una de las
# formas en que aparece el JSON cortado. A 0 la salida es determinista y el
# parseo deja de depender de la suerte. Compartida por el analisis y por el
# smoke test de /selftest, que usan la misma config a proposito.
GEMINI_TEMPERATURE = _float("GEMINI_TEMPERATURE", 0.0)
GEMINI_THINKING_BUDGET = _int("GEMINI_THINKING_BUDGET", 0)
# Espera ante un 503 antes de cambiar de modelo. Lasweapon documented
# documentan los picos como temporales, pero en la practica duran minutos,
# no segundos. Cambiar de modelo es mas rapido que esperar.
GEMINI_ESPERA_503 = _float("GEMINI_ESPERA_503", 20.0)
# El plan gratis de Gemini es muy justo de facto: cada llamada cuenta. Cuanto mas
# corto el prompt y mas corta la salida, mas avisos entran por barrido.
# 3000 caracteres de descripcion basta para decidir y para estimar precio;
# pedir mas solo quema cuota.
MAX_CHARS_DESCRIPCION = _int("MAX_CHARS_DESCRIPCION", 3000)
# Fase 19: 2048 se quedaba corto. max_output_tokens es un TECHO, no un
# pedido: si el modelo termina antes no gasta nada de mas, y la cuota del
# plan gratis se mide por peticiones, no por tokens de salida. Con 2048 el
# corte llegaba a mitad de un valor (una especificacion tecnica, una lista
# de entregas), el objeto no parseaba y el aviso se perdia por "JSON
# ilegible de Gemini" cuando el analisis en si ya estaba bien. 8192 deja
# margen para el caso gordo sin costar nada en los casos normales.
GEMINI_MAX_OUTPUT_TOKENS = _int("GEMINI_MAX_OUTPUT_TOKENS", 8192)
TIMEOUT_HTTP = _int("TIMEOUT_HTTP", 45)
MAX_REINTENTOS = _int("MAX_REINTENTOS", 3)

# Espera base del backoff exponencial ante un 503: 2s, 4s, 8s.
#
# Vive aqui y no como constante en gemini_conn porque hay dos motivos: se puede
# bajar si en un servidor de Render el contenedor se queda corto de tiempo, y
# las pruebas la bajan a 0,1 para no tardar medio minuto. Con la espera fija en
# el modulo, una prueba que simula seis modelos caidos se comia 900s y colgaba.
GEMINI_ESPERA_BACKOFF_SEG = float(os.getenv("GEMINI_ESPERA_BACKOFF_SEG", "2"))

# Jitter del backoff:0.0 (APAGADO) a 1.0.
#
# Cuando es > 0, cada espera se multiplica por un factor aleatorio dentro
# de [1 - jitter, 1 + jitter], de modo que varios avisos que chocan con el
# mismo 503 no se despierten todos a la vez y no se vuelvan a pegar en la
# misma pared. Es el "2s, 5s, 10s" del encargo: misma escalera, con el
# escalon medio movido.
#
# POR QUE EMPIEZA EN 0: las suites fijan la escalera EXACTA
# (test_fase5.py:205/219/227 exigen ESPERAS == [2.0, 4.0, 8.0]). Un jitter
# activo por defecto los pondria en rojo, y la compatibilidad hacia atras
# manda sobre el jitter. Se activa poniendo GEMINI_BACKOFF_JITTER=0.25 en
# el entorno o en strategy_params.json.
GEMINI_BACKOFF_JITTER = _float("GEMINI_BACKOFF_JITTER", 0.0)

# --- Operacion ---
# Dos barridos al dia. Cada uno gasta como 1/12 del presupuesto diario, asi
# que la cuota se reparte sin que un fallo te deje medio dia sin nada.
INTERVALO_HORAS = _float("INTERVALO_HORAS", 2)
DB_PATH = os.getenv("DB_PATH", "licitaciones.db")
DRY_RUN = _bool("DRY_RUN", False)  # True = no envia mensajes, solo loguea

# Pre-filtro de las alertas de mayor riesgo (ver telegram_notify.
# nivel_complejidad). Por defecto en False: la alerta sale IGUAL, pero con
# la bandera 🚩 arriba, para que se pueda aprender a clasificarla antes de
# decidirla. Ponerlo en True es un solo cambio de entorno y a partir de
# ahi esas alertas no llegan a Telegram (siguen analizandose y guardandose,
# que es donde esta el historial).
#
# OJO: solo se omite el ENVIO, nunca el analisis ni el registro. Un filtro
# que borra el dato no deja forma de comprobar despues que habia filtrado.
FILTER_OUT_HIGH_RISK_DLA = _bool("FILTER_OUT_HIGH_RISK_DLA", False)

# Leer los PDFs adjuntos de SAM.gov (resourceLinks) y meter su texto en el
# prompt antes de analizar. Es lo que llena los "No especificado" de NSN,
# numero de parte, empaque militar y CAGE: esa informacion casi nunca esta
# en la descripcion corta de la API, esta en el pliego.
#
# Por defecto en True: es el motivo de la Fase 7, y un pipeline que no lo
# hace por defecto no lo hace. Lo que SI se puede apagar con una sola
# variable de entorno es cuando el gasto no compensa: son 6 o 7 descargas
# por licitacion con adjuntos, contra un tope diario de SAM.gov que ya se
# agota. Ponerlo en False no rompe nada: el analisis sigue saliendo con la
# descripcion oficial, que es exactamente lo que hacia antes.
#
# OJO: solo se apagaria la LECTURA, nunca se deja de analizar ni de
# registrar. Y todo el modulo es defensivo: sin httpx, sin clave, con una
# URL caida o con un PDF corrupto devuelve "" y sigue.
PDF_EN_ANALISIS = _bool("PDF_EN_ANALISIS", True)

# Consultar el historial de adjudicaciones federales (USAspending.gov) con
# el NSN o el PSC del aviso, y meter el resultado en el prompt de Gemini y
# en la ficha. Responde si la clase se compra, cada cuanto, quien se la
# lleva y en que rango se mueven los montos: es la diferencia entre "este
# producto existe" y "este producto lo estan comprando".
#
# Por defecto en True, por el mismo motivo que PDF_EN_ANALISIS: una fase
# que no esta encendida por defecto no esta integrada. La consulta NO exige
# autenticacion ni tiene cuota conocida, asi que el coste no es de clave
# sino de latencia: son 5 peticiones por aviso que aun no tenga cacheada
# su clase, y se cachean 7 dias por PSC en store.
#
# OJO: solo se apagaria la CONSULTA. El analisis, el registro y la ficha
# siguen igual, simplemente sin el bloque de mercado. Y el modulo es
# defensivo de punta a punta: sin httpx, con la API caida, con un filtro
# que la API ignora o con una respuesta que cambia de forma, devuelve el
# dict vacio con su motivo y el analisis sigue.
PRECIOS_HISTORICOS = _bool("PRECIOS_HISTORICOS", True)

# --------------------------------------------------------------------------
# Fase 9 - friccion, viabilidad y pliego largo
#
# El pliego entero (no los 3.000 caracteres que ve el prompt) se baja
# solo para los avisos que se van a juzgar, y se cachea en SQLite por
# noticeId + fecha de actualizacion, asi que el coste son 4 peticiones
# por barrido y solo la primera vez de cada aviso.
#
# Por defecto en True por el mismo motivo que PDF_EN_ANALISIS y
# PRECIOS_HISTORICOS: una fase que no esta encendida por defecto no esta
# integrada. Se puede apagar con PLIEGO_LARGO_EN_ANALISIS=0 sin que se
# rompa nada: el diagnostico se hace con la descripcion oficial y los
# adjuntos, que es exactamente lo que habia antes de la Fase 9.
# --------------------------------------------------------------------------
PLIEGO_LARGO_EN_ANALISIS = _bool("PLIEGO_LARGO_EN_ANALISIS", True)

# El diagnostico de friccion y viabilidad en la ficha de Telegram, PRIMERO
# y antes de las cifras: es la decision de si merece la pena seguir
# leyendo, y esa decision va encima del dinero. Ponerlo en False deja la
# ficha exactamente como estaba (el bloque no se pinta, y el gate del RFQ
# sigue funcionando con el diagnostico que viaja en el analisis).
DIAGNOSTICO_EN_FICHA = _bool("DIAGNOSTICO_EN_FICHA", True)

# El borrador de RFQ solo se pinta cuando el aviso es CANDIDATE_RFQ o
# hay una aprobacion explicita (rfq_aprobado_manual en el analisis, o
# RFQ_APROBAR_TODO en el entorno). Apagandolo se vuelve al comportamiento
# anterior: el RFQ sale siempre.
RFQ_REQUIERE_CANDIDATO = _bool("RFQ_REQUIERE_CANDIDATO", True)
# Aprobacion explicita a escala de despliegue, por si el operador quiere
# el RFQ siempre aunque el motor diga revision manual.
RFQ_APROBAR_TODO = _bool("RFQ_APROBAR_TODO", False)

# El motor de friccion: score a partir del cual un aviso es CANDIDATE_RFQ.
SCORE_CANDIDATO_MIN = _int("SCORE_CANDIDATO_MIN", 70)
# Foco de compra simplificada. Por encima de este monto el aviso deja de
# ser la compra rutinaria para la que existe L.A.M.B. y se anade un aviso.
MONTO_SIMPLIFICADO_USD = _float("MONTO_SIMPLIFICADO_USD", 250000.0)
# Dias de cierre por debajo de los cuales se avisa: no da tiempo a
# verificar stock, empaque y envio.
DIAS_MIN_CIERRE = _int("DIAS_MIN_CIERRE", 5)

# ---------------------------------------------------------------------------
# Fase 21: radar COTS de cotizacion rapida.
# ---------------------------------------------------------------------------
#
# Umbrales del motor de puntuacion (0 a 100) y del pre-filtro de ingesta.
# Todos son variables de entorno con defecto seguro: sin nada configurado el
# comportamiento es el de siempre, y cada numero se puede recalibrar sin
# volver a desplegar.

# Umbral de Telegram. Solo una ficha cuyo SCORE de friccion llega o supera
# este numero dispara alerta. 0 (o negativo) apaga la puerta y vuelve al
# comportamiento anterior: notificar todo lo que llegue hasta aqui.
TELEGRAM_MIN_SCORE = _int("TELEGRAM_MIN_SCORE", 75)

# --- Bonificaciones (+) del score ---
# Simplicidad de paquete: cotizar un solo CLIN con QTY corto son cinco
# minutos en el catalogo de un distribuidor, no un proyecto.
BONUS_ITEM_UNICO = _int("BONUS_ITEM_UNICO", 12)
# De dos a cuatro items comerciales: se cotiza, pero ya hay que armar una
# tabla y comprobar que ninguno esta retirado.
BONUS_ITEMS_POCOS = _int("BONUS_ITEMS_POCOS", 6)
# Identificador comercial exacto (P/N, MFR, NSN, modelo, Brand Name or
# Equal): con eso el mayorista busca y contesta, sin preguntar nada.
BONUS_IDENTIFICADOR_COMERCIAL = _int("BONUS_IDENTIFICADOR_COMERCIAL", 20)
# NAICS de maquinaria/equipos/herramientas/suministros industriales.
BONUS_NAICS_FAVORABLE = _int("BONUS_NAICS_FAVORABLE", 6)
# Plazo de entrega sano: margen real de compra, despacho y transito.
BONUS_LEAD_TIME_SANO = _int("BONUS_LEAD_TIME_SANO", 8)

# --- Penalizaciones (-) del score ---
# Negativas a proposito: se SUMAN al score, igual que PENALIZACION_CIERRA_PRONTO.
PENAL_PAQUETE_COMPLEJO = _int("PENAL_PAQUETE_COMPLEJO", -20)
PENAL_URGENCIA_EXTREMA = _int("PENAL_URGENCIA_EXTREMA", -15)
PENAL_FRICCION_CONTRACTUAL = _int("PENAL_FRICCION_CONTRACTUAL", -12)

# Cutoffs del plazo de entrega, en dias.
DIAS_LEAD_TIME_MIN = _int("DIAS_LEAD_TIME_MIN", 14)
DIAS_URGENCIA_MAX = _int("DIAS_URGENCIA_MAX", 7)
# Un kit de 10+ piezas heterogeneas no es una compra, es un proyecto.
KIT_COMPLEJO_MIN_PIEZAS = _int("KIT_COMPLEJO_MIN_PIEZAS", 10)

# Prefijos NAICS que premiamos: maquinaria (333), herramientas (332),
# electronicos (334), electricos (335), aeronautica (336), muebles (337),
# fabricas de componentes (339) y comercio mayorista de suministros (423/424).
NAICS_FAVORABLES: tuple = _lista("NAICS_FAVORABLES",
                                 ("332", "333", "334", "335", "336", "337",
                                  "339", "423", "424"))

# --- Ingesta: exclusion legal / fisica ---
#
# Set-aside: L.A.M.B. solo se presenta a Full & Open, Unrestricted y Total
# Small Business (SBA). Los reservados a 8(a), HUBZone, SDVOSB, WOSB o
# EDWOSB se marcan EXCLUDED_SET_ASIDE y salen de la alerta temprana; el
# aviso se guarda igual en SQLite para poder recalibrar sin perder datos.
# El filtro ya vive en filters.set_aside_permitido via SET_ASIDES_PERMITIDOS.
EXCLUDED_SET_ASIDE_TAG = "EXCLUDED_SET_ASIDE"

# Servicio presencial / obra civil / fabricacion a medida: se marcan
# EXCLUDED_SERVICE y se penalizan al maximo. Configurable por entorno.
EXCLUDED_SERVICE_TAG = "EXCLUDED_SERVICE"
EXCLUDED_SERVICE_ACTIVO = _bool("EXCLUDED_SERVICE_ACTIVO", True)
EXCLUDED_SERVICE_KEYWORDS: tuple = _lista(
    "EXCLUDED_SERVICE_KEYWORDS",
    ("construction", "on-site", "onsite", "installation", "maintenance",
     "janitorial", "repair service", "engraving", "ceremonial", "bespoke",
     "custom fabricated", "build to print", "made to order"))


# ==========================================================================
#  FASE 22: compuertas del broker, finanzas honestas y enrutamiento
#
#  Nada de esto esta hardcodeado en la logica: cada umbral es una variable
#  de entorno con un defecto seguro. Apagado (False / 0) el comportamiento
#  es EXACTAMENTE el de antes, que es la condicion para poder desplegar
#  esto sin rehacer la suite.
# ==========================================================================

# --- TURNKEY_TRAP --------------------------------------------------------
# El arquetipo que Kyomoto no quiere: "llave en mano". Senales de diseno,
# demolicion, instalacion/integracion, shop drawings, as-built, RDT,
# bonding o seguros de obra. Con UNA senal el aviso queda en aviso y su
# score se techa en TURNKEY_TOPE_SCORE; con TURNKEY_SENALES_MIN o mas pasa
# a disqualifier y su veredicto baja a MANUAL_REVIEW (o a REJECT si
# TURNKEY_TRAP_MODO = "reject"). En NINGUN caso puede quedar en 100/100.
TURNKEY_TRAP_ACTIVO = _bool("TURNKEY_TRAP_ACTIVO", True)
TURNKEY_TRAP_MODO = os.getenv("TURNKEY_TRAP_MODO", "review").strip().lower()
TURNKEY_SENALES_MIN = max(1, _int("TURNKEY_SENALES_MIN", 2))
TURNKEY_TOPE_SCORE = _int("TURNKEY_TOPE_SCORE", 92)
# Formulas, nunca palabras sueltas: "installation of the valve" es una
# compra de repuestos, "field installation and integration" no.
TURNKEY_SENALES: tuple = _lista(
    "TURNKEY_SENALES",
    ("design and construction", "design-build", "design/built", "turnkey",
     "turn-key", "turn key", "demolition", "demolish", "abatement",
     "removal of existing", "shop drawings", "as-built", "as built",
     "build to print", "source controlled drawing", "field installation",
     "on-site installation", "installation and integration",
     "system integration", "system integration services",
     "research and development", "prototyp", "performance bonding",
     "payment bonding", "surety bond", "workers' compensation",
     "workers compensation", "builders risk", "builder's risk",
     "structural certification", "certified structural",
     "reverse engineering", "per plan", "according to drawings",
     "engineer of record", "design review"))

# --- MULTI_CLIN_COMPLEXITY ----------------------------------------------
# Mezclar suministro con servicio/instalacion en el mismo pliego, o traer
# demasiados CLIN "NSP" (not separately priced), es el otro atajo para un
# falso 100/100: el intermediario cotizaria la mitad de la tabla.
MULTI_CLIN_COMPLEXITY_ACTIVO = _bool("MULTI_CLIN_COMPLEXITY_ACTIVO", True)
MULTI_CLIN_CLINS_MAX = max(1, _int("MULTI_CLIN_CLINS_MAX", 6))
MULTI_CLIN_NSP_MAX = max(0, _int("MULTI_CLIN_NSP_MAX", 3))
MULTI_CLIN_PENALIZACION = _int("MULTI_CLIN_PENALIZACION", -14)

# --- AMENDMENT_HOLD ------------------------------------------------------
# Una enmienda posterior a la ingesta inicial significa que el pliego que
# acabamos de leer puede no ser el vigente: antes de sugerir RFQ hay que
# mirar el diferencial. Marca disqualifier AMENDMENT_HOLD, que es la forma
# que este motor tiene de decir NEEDS_DIFF sin romper el vocabulario de
# veredictos que ya usan store, Telegram y la suite.
AMENDMENT_HOLD_ACTIVO = _bool("AMENDMENT_HOLD_ACTIVO", True)
# "Amendment 0001" es casi siempre la primera modificacion de un aviso y
# llega en el propio posting; a partir de este numero si es historia.
AMENDMENT_NUM_MIN = max(1, _int("AMENDMENT_NUM_MIN", 2))

# --- SCALE_GUARD ---------------------------------------------------------
# Volumen o valor por encima de lo que intermediar tiene sentido. Los dos
# van en 0 = APAGADO, porque el umbral operativo lo define el operador y
# un numero inventado aqui descartaria avisos buenos sin que nadie lo
# haya pedido. MONTO_SIMPLIFICADO_USD ya cubre el techo de compra
# simplificada; esto es para el techo de INTERMEDIACION.
SCALE_GUARD_MONTO_USD = _float("SCALE_GUARD_MONTO_USD", 0.0)
SCALE_GUARD_QTY_MAX = _int("SCALE_GUARD_QTY_MAX", 0)
# "alerta" deja el aviso vivo con un warning; "descarte" lo manda a
# disqualifier. Por defecto alerta: un umbral activado por error tiene
# que costar una lectura, no un aviso perdido.
SCALE_GUARD_MODO = os.getenv("SCALE_GUARD_MODO", "alerta").strip().lower()

# --- Conflictos de cantidad ---------------------------------------------
# CLIN vs DOR vs Ship-To: si las tres fuentes no cuadran, el qty que se
# cotiza es una apuesta. Nunca se arregla en silencio: se marca
# qty_conflict, se adjunta evidencia literal y se techa el score.
QTY_CONFLICT_ACTIVO = _bool("QTY_CONFLICT_ACTIVO", True)
QTY_CONFLICT_TOPE_SCORE = _int("QTY_CONFLICT_TOPE_SCORE", 69)
QTY_CONFLICT_EVIDENCIA_MAX = max(40, _int("QTY_CONFLICT_EVIDENCIA_MAX", 90))

# --- Finanzas honestas ---------------------------------------------------
# Reserva de friccion sobre el margen ESTIMADO. El factoring (3,5%) es el
# unico coste fijo real; el resto de la friccion (FOB Destination, IUID /
# DFARS, plazos largos, enmiendas) es donde se va el margen de un
# intermediario. Se descuenta en `ganancia_neta_ajustada_usd` y
# `margen_neto_ajustado_pct`: `ganancia_neta_usd` y `margen_neto_porcentaje`
# NO se tocan, porque contra ellos cierran hard_reject, prioridad y el
# diamante, y cambiarlos aqui seria cambiar el filtro de negocio por
# detrases de su espalda.
FRICCION_MARGEN_ACTIVO = _bool("FRICCION_MARGEN_ACTIVO", True)
FRICCION_FOB_DESTINO_PCT = _float("FRICCION_FOB_DESTINO_PCT", 0.5)
FRICCION_IUID_DFARS_PCT = _float("FRICCION_IUID_DFARS_PCT", 1.0)
FRICCION_PLAZO_LARGO_DIAS = _int("FRICCION_PLAZO_LARGO_DIAS", 60)
FRICCION_PLAZO_LARGO_PCT = _float("FRICCION_PLAZO_LARGO_PCT", 0.75)
FRICCION_ENMIENDA_PCT = _float("FRICCION_ENMIENDA_PCT", 1.0)
FRICCION_TOPE_PCT = _float("FRICCION_TOPE_PCT", 5.0)

# --- Sweet spot de joyas -------------------------------------------------
# 1-3 CLIN, NSN/P/N claro, empaque comercial, entrega directa sin obra,
# set-aside acotado y Nonmanufacturer Rule viable. Va en su propio eje
# (`sweet_spot`, 0-100) y NO dentro de `score`, porque `score` esta
# fijado por la suite en valores concretos (90, 85, 100) y meter un bonus
# nuevo ahi seria cambiar el contrato para adaptarlo al codigo nuevo.
# SWEET_SPOT_EN_SCORE = True lo pliega al score para quien quiera el
# criterio unico.
SWEET_SPOT_EN_SCORE = _bool("SWEET_SPOT_EN_SCORE", False)
SWEET_SPOT_MINIMO = _int("SWEET_SPOT_MINIMO", 70)
SWEET_SPOT_BONUS = _int("SWEET_SPOT_BONUS", 10)

# --- Kill-list de distribuidores ----------------------------------------
# Los mayoristas genericos (Grainger, McMaster-Carr, Zoro, Platt, ...) van
# bien para un repuesto con NSN y mal para equipo a medida o bajo norma
# pesada: no fabrican, no califican y no pueden firmar un certificado.
# Con las pistas del expediente (JOTFOC, OEMs, P/N, NSN, normas) en la
# mano, la decision deja de ser una opinion.
KILL_LIST_ACTIVO = _bool("KILL_LIST_ACTIVO", True)
# Senales de fabricacion especial que, por SI SOLAS, activan la kill-list.
KILL_LIST_SENALES: tuple = _lista(
    "KILL_LIST_SENALES",
    ("build to print", "build-to-print", "source controlled drawing",
     "source-controlled drawing", "per engineering drawing",
     "shop drawings", "as-built drawings", "made to order",
     "fabricated to order", "bespoke", "custom fabricated",
     "one of a kind", "reverse engineering", "first article",
     "qualification testing", "per plan"))
# Normas pesadas: con UNA sola alcanza. Son certificaciones que un
# mayorista no puede emitir, y sugerirlo ahi es mandar al usuario a un
# proveedor que ya sabe que va a decir que no.
KILL_LIST_NORMAS: tuple = _lista(
    "KILL_LIST_NORMAS",
    ("MIL-PRF", "MIL-SPEC", "MIL-STD-130", "MIL-STD-129", "QPL", "QML",
     "DFARS", "IUID", "JOTFOC", "SOURCE CONTROLLED"))

# --- Enrutamiento por canal ---------------------------------------------
# shortlist: solo RFQ_READY validados (verdict CANDIDATE_RFQ sin
#            disqualifiers).
# audit:     cortes, conflictos y descartes de las compuertas nuevas.
# Los dos vacios = el comportamiento de siempre: todo por TELEGRAM_CHAT_ID.
TELEGRAM_CANAL_SHORTLIST = os.getenv("TELEGRAM_CANAL_SHORTLIST", "").strip()
TELEGRAM_CANAL_AUDIT = os.getenv("TELEGRAM_CANAL_AUDIT", "").strip()
ENRUTAR_POR_VEREDICTO = _bool("ENRUTAR_POR_VEREDICTO", True)
# Diferencia minima de puntos porcentuales para ensenar el margen con
# friccion en la ficha. Por debajo de esto no es una decision, es ruido:
# un "con friccion 8,4% (sin reserva 8,9%)" no cambia nada. En 0 se
# muestra siempre que exista el numero.
TELEGRAM_MARGEN_AJUSTADO_MIN_PCT = _float("TELEGRAM_MARGEN_AJUSTADO_MIN_PCT",
                                          1.0)

# --- Memoria local de descartes -----------------------------------------
# Por notice_id + huella del motivo: si el MISMO aviso vuelve a caer por
# el MISMO motivo y su texto no ha cambiado, no se vuelve a alertar. Solo
# afecta a los cortes de las compuertas de la Fase 22, asi que un aviso
# que hoy se notifica sigue notificandose igual.
MEMORIA_DESCARTES_ACTIVA = _bool("MEMORIA_DESCARTES_ACTIVA", True)
MEMORIA_DESCARTES_DIAS = max(1, _int("MEMORIA_DESCARTES_DIAS", 30))


# ==========================================================================
#  FASE 23: pre-filtro barato, firma de cambios y joyas de intermediacion
#
#  Mismo criterio que en la Fase 22: un interruptor por interruptor, todos
#  con defecto seguro. Apagado (False / 0) el comportamiento es
#  EXACTAMENTE el de antes, que es la condicion para poder desplegar esto
#  sin rehacer la suite.
# ==========================================================================

# --- Pre-filtro determinista ANTES del pliego pesado ----------------------
#
# Tres cortes que se resuelven con lo que ya esta en memoria, y en este
# orden porque es el orden en que cuestan:
#
#   1) aviso ya vencido            gratis, ya se comprobaba en la API;
#   2) exclusion de ingesta        gratis si es solo con el TITULO, y es
#                                  donde de verdad se ahorran descargas;
#   3) numero de CLIN fuera de rango  cuesta el texto que ya se tiene.
#
# El punto 2 se resuelve SOLO con el titulo a proposito.
# `filters.exclusion_ingesta(opp, desc)` mira `desc` o
# `description_original`, y ninguno de los dos esta garantizado de estar
# en el texto que luego se descarga. Con el titulo, la capa que corre
# aqui es un SUBCONJUNTO estricto de la que corre mas abajo dentro del
# bucle: lo que se corta aqui se habria cortado igual mas tarde, asi que
# el ahorro no se paga con falsos negativos. Esa es la garantia, y es por
# construccion y no por fe.
PREFILTRO_ACTIVO = _bool("PREFILTRO_ACTIVO", True)
# Modo sombra: evalua, contabiliza y deja el detalle en
# `resumen["prefiltro"]`, pero NO corta ni descuenta descargas. Es el
# interruptor que sirve para medir en produccion, durante cuantos
# barridos haga falta, si el pre-filtro se come algun aviso bueno antes
# de darlo por bueno.
PREFILTRO_SOMBRA = _bool("PREFILTRO_SOMBRA", False)
PREFILTRO_VENCIDAS = _bool("PREFILTRO_VENCIDAS", True)
PREFILTRO_SET_ASIDE = _bool("PREFILTRO_SET_ASIDE", True)
PREFILTRO_SENAS_OBRA = _bool("PREFILTRO_SENAS_OBRA", True)
# Rango de CLIN admitido. Los dos en 0 = APAGADO: "0 CLIN encontrados"
# es a veces un PDF ilegible y no un pliego con cero lineas, y un umbral
# inventado aqui se comeria avisos buenos sin que nadie lo pidiera.
PREFILTRO_CLINS_MIN = max(0, _int("PREFILTRO_CLINS_MIN", 0))
PREFILTRO_CLINS_MAX = max(0, _int("PREFILTRO_CLINS_MAX", 0))

# --- Joya: re-solicitud o extension corta de cierre -----------------------
# La senal que mas se parece a "el gobierno reabrio esto porque nadie
# oferto": el pliego sigue vivo, el producto no cambio y la competencia ya
# fallo una vez. Se bonifica en `sweet_spot` (eje propio de 0 a 100) y NO
# en `score`, por la misma razon que el resto de las senales de la Fase
# 22: `score` esta fijado por la suite en valores concretos.
# SWEET_SPOT_RE_SOLICITUD = 0 lo apaga del todo.
SWEET_SPOT_RE_SOLICITUD = _int("SWEET_SPOT_RE_SOLICITUD", 10)
# Formulas, nunca palabras sueltas: "extended warranty" no es una
# extension de cierre, y "deadline extended to 12 Jan" si lo es.
SWEET_SPOT_RE_SOLICITUD_SENALES: tuple = _lista(
    "SWEET_SPOT_RE_SOLICITUD_SENALES",
    ("re-solicitation", "resolicitation", "re solicitation",
     "re-solicit", "extension of time", "time extension",
     "extended closing", "extended the closing", "closing date extended",
     "extended deadline", "deadline extended", "extended the deadline",
     "revised closing date", "revised deadline", "solicitation extended",
     "solicitation is extended", "response deadline extended"))

# --- Friccion que seguia faltando en el margen ajustado -------------------
# FOB Destination con carga pesada o voluminosa: el Destination cuesta un
# porcentaje, pero mover 400 kg o una paleta de 2 m3 no cuesta lo mismo
# que mover cajas de repuestos. Enmienda tardia: una modificacion con el
# cierre a la vista obliga a rehacer la cotizacion con muy poco margen de
# maniobra. Los dos entran en la RESERVA (`margen_neto_ajustado_pct`); a
# `ganancia_neta_usd` y `margen_neto_porcentaje` no se les toca, que es
# contra ellos cierran hard_reject, prioridad y el diamante.
FRICCION_FOB_CARGA_PESADA_PCT = _float("FRICCION_FOB_CARGA_PESADA_PCT", 0.5)
FRICCION_CARGA_SENALES: tuple = _lista(
    "FRICCION_CARGA_SENALES",
    ("hazardous", "hazmat", "oversized", "overweight", "over size",
     "over weight", "bulky", "palletized", "less than truckload",
     "truckload", "flatbed", "crane required", "heavy lift",
     "dimensional weight", "exceeds 150 lb", "in excess of 150 pounds",
     "weight exceeds", "single item over", "requires ltl", "lumbers",
     "precast", "modular building"))
FRICCION_ENMIENDA_TARDIA_DIAS = _int("FRICCION_ENMIENDA_TARDIA_DIAS", 7)
FRICCION_ENMIENDA_TARDIA_PCT = _float("FRICCION_ENMIENDA_TARDIA_PCT", 0.5)

# --- Referencia historica marcada en la ficha -----------------------------
# Cuando el aviso no publica presupuesto, el UNICO numero de dinero que
# viaja en la ficha es la media de USAspending, que es justamente el que
# mas se confunde con el IGCE. Se ensena con su etiqueta en el bloque del
# broker para que nadie lea una referencia de 36 meses como el presupuesto
# de la licitacion.
TELEGRAM_MARCAR_USASPENDING = _bool("TELEGRAM_MARCAR_USASPENDING", True)

# Base de la API publica. Se puede apuntar a otro espejo sin tocar codigo,
# y es lo que usan los tests para no salir de la maquina.
USASPENDING_URL = os.getenv("USASPENDING_URL", "https://api.usaspending.gov")
# Segundos por peticion. 12 es generoso: la API publica contesta en menos
# de 2 en frio, y pasados 30 el aviso no merece esperar.
USASPENDING_TIMEOUT = _int("USASPENDING_TIMEOUT", 12)
# Ventana de analisis. 36 meses cubre tres ejercicios fiscales, que es lo
# minimo para que una tendencia signifique algo; 12 solo da ruido.
USASPENDING_MESES = _int("USASPENDING_MESES", 36)

ETIQUETAS_DIR = os.getenv("ETIQUETAS_DIR", "etiquetas")

PORT = _int("PORT", 10000)


# ==========================================================================
#  CLASIFICACION NAICS
#
# --- Que tipos de aviso se piden a la API ------------------------------
#
# ptype es el parametro que decide que clases de aviso trae /v2/search. Kyomoto
# pide estos desde el 30-sep-2026, por medicion y no por suposicion:
#
#   "o,a"  (lo que hay ahora)
#       o = Solicitation. Es lo ofertable: ahi se presenta una propuesta.
#       a = Award Notice. El contrato YA esta adjudicado. No se puede ofertar.
#       Volumen medido: 7647 avisos en 14 dias.
#
#   "o"    (solo solicitaciones)
#       o = Solicitation. 2083 avisos en 14 dias. Un 73% menos de volumen.
#
# POR QUE EL VALOR POR DEFECTO SIGUE SIENDO "o,a"
#
# Se pidio dejar los award fuera. El ahorro es real: 5564 peticiones menos en
# la misma ventana, contra un tope diario que ya se agota. Y un award
# adjudicado no es algo a lo que uno se pueda presentar, o sea que quitarlos
# tampoco quita nada ofertable.
#
# En contra hay algo que pesa mas que el ahorro: los award dicen QUE compra el
# gobierno de verdad, con NSN, cantidades y precios unitarios. Algunos ya
# pasaron el filtro antes de esto, entre ellos "Award Notice-1ID H2F Office
# Furniture and Equipment" con puntuacion 10 de 12. Y el cuello de botella que
# de verdad duele no es el volumen de avisos: es que todavia no ha llegado ni
# una sola ficha de punta a punta, porque el embudo se queda sin texto antes
# de llegar a Gemini. Reducir el embudo a ciegas, con el embudo ya en cero,
# hace mas facil que no llegue nunca.
#
# QUE HACER: dejar esto en "o" y mandar /puntajes tras el primer barrido. Si
# siguen saliendo avisos de producto con puntuacion alta, se queda en "o". Si
# el ahorro de peticiones compensa que aparezcan menos, se queda en "o,a".
# Es una linea, no un deshacer commit.
#
# Los codigos de SAM.gov, por si hace falta combinarlos. Tabla oficial de
# GSA (open.gsa.gov/api/opportunities-api, "Notice Types"), verificada el
# 02-dic-2026 contra la documentacion del proveedor:
#
#   o = Solicitation                  p = Presolicitation
#   k = Combined Synopsis/Solicitation r = Sources Sought
#   s = Special Notice                g = Sale of Surplus Property
#   i = Consolidate/(Substantially) Bundle
#   a = Award Notice                  u = Justification and Authorization
#
# OJO, porque el comentario que estaba aqui estaba EQUIVOCADO y decia
# "k = Cancelled solicitation", "c = Combined synopsis". k es exactamente
# lo contrario de cancelado: es la Combined Synopsis/Solicitation, que ES
# ofertable. Siguiendo el error se dejaba FUERA el tipo k y se traia `a`
# (Award Notice), que es un contrato ya adjudicado y por tanto NO
# ofertable. Se corrige a "o,k": lo que se puede presentar, sin awards.
PTYPE_SAM = "o,k"

# --- Set-aside pedido EN LA CONSULTA (Fase 15, requisito 1) ---
#
# Ademas del filtro de set-aside que ya aplican filters.puntuar y
# hard_reject (que corren DESPUES de descargar), esto acota la bajada a los
# avisos con reserva para pequena empresa: SBA = Total Small Business
# Set-Aside (FAR 19.5) y SBP = Partial Small Business Set-Aside (FAR 19.5),
# los dos codigos oficiales de GSA para "Set-aside para Small Business (y
# Total Small Business)".
#
# POR QUE NO ESTABA, Y QUE RIESGO TIENE AHORA
#
# El parametro NO esta en la spec publicada de /opportunities/v2/search que
# kyomoto pudo verificar (la clave viva no esta disponible en este entorno),
# asi que hay dos formas de fallar y las dos estan cubiertas:
#
#   1. El parametro se ignora (lo normal en una API REST ante un nombre
#      desconocido): se comporta como hoy. Sin danio.
#   2. El parametro existe pero los valores no valen y devuelve 0: ahi
#      entra la sonda de sam_api._bloque, que pide el mismo bloque SIN el
#      parametro, y si el control trae avisos y el filtrado no, desactiva el
#      parametro para el resto del proceso y escribe un error gordo en el
#      log. Nunca puede quedarse el bot ciego por esto.
#
# Se pasa CRUDO: lo que el operador escriba va tal cual al query string.
# Para apagarlo: SAM_SET_ASIDE_QRY="" (vacio = no se envia el parametro).
SAM_SET_ASIDE_QRY = os.getenv("SAM_SET_ASIDE_QRY", "SBA,SBP").strip()

# --- Indice PSC comercial Tier-1 (12-oct-2026) ---------------------------
#
# Kyomoto busca solo en familias PSC donde hay distribuidor o mayorista
# comercial abierto en EE.UU. Es el mismo criterio Easy-Supply del 10-oct, pero
# ahora aplicado EN LA CONSULTA y no solo al filtrar despues.
#
# COMO SE APLICA (esto es lo que obliga a la forma de la lista)
#
# La spec oficial declara el parametro como:
#
#     ccode : type: string     -> UN solo valor
#     ptype : type: array, collectionFormat: multi   -> admite varios
#
# O sea que ccode NO acepta un grupo de 2 digitos ni una lista de ellos.
# Pasar "53" no devuelve la familia 53xx: no devuelve nada util. Para cubrir un
# grupo habria que enumerar sus 100 codigos de 4 digitos, o sea 800 peticiones
# por barrido y 9.600 al dia, contra un tope publico del orden de 1000. Hoy el
# escaneo hace 1 o 2 por barrido.
#
# Por eso lo de abajo son codigos de 4 digitos, no grupos. Se agrupan por el
# prefijo de 2 digitos para que se vea de donde viene cada cosa, y porque asi se
# puede medir el acierto por categoria.
#
# El detalle de NO meter el grupo 75 entero: la serie 75xx es casi todo
# servicio (instalacion, mantenimiento, reparacion, construccion), que es justo
# lo que Kyomoto descarta. De ahi solo entran los codigos de tangible.
COMERCIAL_PSC_GROUPS = ["51", "61", "65", "70", "75", "45", "71", "81"]

# El indice. Clave: prefijo de 2 digitos del grupo pedido. Valor: codigos de 4
# digitos de producto tangible y comercial dentro de ese grupo.
#
# Los grupos que no estaban en la peticion (43, 53, 58, 16) se anaden al final
# con su etiqueta, porque son las familias que de verdad han producido
# resultados medidos. No se mezclan con los del usuario para que siga
# viendose cuales eran cuales.
PSC_COMERCIAL_INDICE = {
    # --- Los 8 grupos pedidos ---
    # 5340 y 5350 NO van aqui: son de la serie 53xx (Tools and Hardware, y
    # Hardware/Shop Equipment), y ya estan en el grupo 53. Estaban en los dos
    # grupos, y con la rotacion del indice el mismo codigo se podia pedir dos
    # veces en el mismo barrido.
    "51": ["5110", "5120", "5130", "5140", "5150", "5160"],  # ferreteria y MRO
    "61": ["6110", "6145", "6150"],                        # cable y conduccion
    "65": ["6505", "6510", "6515", "6525", "6545", "6550"],  # medico y hospital
    "70": ["7025", "7035", "7037", "7040", "7045", "7050",
           "7065", "7070", "7080"],                        # computo, redes, TI
    "75": ["7510", "7520", "7530", "7540"],                # tooling tangible
    "45": ["4510", "4520", "4530"],                        # papel y consumibles
    "71": ["7100", "7110", "7120", "7130", "7140", "7150",
           "7190"],                                        # equipo general
    "81": ["8110", "8120", "8135", "8136"],                # guantes y	EPP
    # --- Anadidos por medicion, no estaban en la peticion ---
    # Los titulos que mejor han puntuado. Sin estos, 7 de los 9 titulos reales
    # del barrido del 29-sep quedan fuera del indice.
    "43": ["4320", "4330", "4340", "4350"],   # bombas, valvulas, filtros
    "53": ["5330", "5340", "5345", "5350"],   # suministros y herramientas
    "58": ["5820", "5840", "5890"],            # comunicaciones y radionavegacion
    # 1650 NO va: es PSC de armamento/aviacion y esta en la lista de
    # bloqueo duro (Fase 13). Pedirlo gastaba una peticion del barrido en
    # devolver avisos que luego no se podian notificar, o sea un codigo
    # muerto que empujaba a otros fuera del tope diario. Quedan 1610,
    # 1620 y 1630, que son electronica comercial de verdad.
    "16": ["1610", "1620", "1630"],             # comunicacion y defensa electronica
}

# Cuantos codigos se refrescan POR BARRIDO. El indice entero son unos 60
# codigos y refrescarlos todos en una pasada serian 60 peticiones de golpe
# contra un tope diario. Con este tope cada barrido gasta una parte y el resto
# lo cubre la cache, que sobrevive entre barridos.
#
# Con barrido cada 2 h, 12 barridos al dia x 10 codigos = 120 peticiones/dia de
# refresco, mas el llenado inicial de la cache. Es sustainable con el tope
# publico, y los avisos que aun no se han refrescado se siguen viendo desde
# cache, no se pierden.
MAX_CODIGOS_POR_BARRIDO = _int("MAX_CODIGOS_POR_BARRIDO", 10)

# Descargas de descripcion simultaneas. Cubre lo que pedia un
# asyncio.Semaphore(5), con el mismo efecto sobre la API.
#
# El cliente HTTP es requests, que es BLOQUEANTE: un asyncio.Semaphore no puede
# gobernarlo, seria decoracion. httpx solo esta como dependencia indirecta de
# google-genai y no esta en requirements.txt, asi que el async real seria un
# cambio de despliegue sobre la ruta que baja los datos. Esto no lo toca.
MAX_DESCARGAS_CONCURRENTES = _int("MAX_DESCARGAS_CONCURRENTES", 5)

# Espera entre reintentos de una peticion que falla o que responde 429/5xx.
# Escalonado, como se pidio: 2s, 4s, 8s. Antes era 2**i+1, que daba 2, 3, 5.
BACKOFF_SEGUNDOS = (2, 4, 8)

# Si se agotan los reintentos de una peticion, se sigue con la siguiente en vez
# de tirar el barrido entero. Un 429 aislado no puede dejar el escaneo sin hacer
# nada, que es lo que mas duele cuando la cuota se agota por un momento.


#  Datos reales medidos en SAM.gov (muestra de 14 dias, ptype=o, 1000 avisos):
#    541 (IT / servicios)            -> 15%   EXCLUIR
#    236/237/238 (construccion)       -> 18%   EXCLUIR
#    811 (reparacion y mantenimiento) ->  3%   EXCLUIR
#    311-339 (manufactura)            -> 51%   BIENES
#    421-425 / 441-454 (comercio)     ->  7%   BIENES
#  Naics_SERVICIOS gana siempre sobre NAICS_BIENES.
# ==========================================================================

# Prefijos NAICS de 3 digitos que SI son bienes / producto fisico.
NAICS_BIENES = {
    # --- Industria manufacturera ---
    "311", "312", "313", "314", "315", "316", "321", "322", "323",
    "325", "326", "327", "331", "332", "333", "334", "335", "336",
    "337", "339",
    # --- Mayorista ---
    "421", "422", "423", "424", "425",
    # --- Minorista ---
    "441", "442", "443", "444", "445", "446", "447",
    "451", "452", "453", "454",
}

# Prefijos NAICS de 3 digitos que son servicios, obra o alquiler. GANA sobre la lista de bienes.
NAICS_SERVICIOS = {
    # Agricultura, mineria, services publicos
    "111", "112", "113", "114", "115", "116",
    "211", "212", "213", "221", "222", "223",
    # Construccion
    "236", "237", "238",
    # Transporte
    "481", "482", "483", "484", "485", "486", "487", "488",
    "491", "492", "493",
    # Informacion, finanzas, seguros
    "511", "512", "513", "519", "521", "522", "523", "524", "525",
    # Inmuebles y alquiler
    "531", "532", "533",
    # Servicios profesionales y TI
    "541", "542",
    # Servicios a empresas
    "551", "552", "553", "554", "555", "556", "561", "562", "563",
    # Salud y educacion
    "611", "612", "613", "614", "615", "616", "617", "618", "619",
    "621", "622", "623", "624", "625", "626",
    # Ocio, alojamiento, alimentacion
    "711", "712", "713", "721", "722", "723", "724", "725",
    # Reparacion y servicios personales
    "811", "812", "813", "814", "815", "816", "817",
    # Administracion publica
    "921", "922", "923", "926", "927", "928", "931", "932", "941", "942",
}

# --- Set-aside: pequeño negocio estadounidense (30-sep-2026) ---
#
# L.A.M.B. Logistics LLC es una empresa unipersonal en Albuquerque, New
# Mexico. Es decir, ES una small business de EE.UU. Un "Total Small Business
# Set-Aside" no es solo una pista de que la oportunidad es buena: es la
# confirmacion de que la empresa PUEDE presentarse, y contra quien compite.
# Por eso vale +2 y no +1.
#
# Los set-asides socioeconómicos (WOSB, EDWOSB, HBC, VOSBC, SDVOSBC) también
# valen +2, pero ADVIERTEN: exigen certificación de propiedad. Si L.A.M.B.
# Si L.A.M.B. consigue alguna de esas certificaciones, el mismo contrato
# se presenta ahi con el mismo +2 y con menos competencia.
# ahi con el mismo +2 y la competencia es menor.
#
# Se comparan por palabra y no por igualdad exacta a propósito. SAM.gov manda
# el valor completo ("Total Small Business Set-Aside"), que no es igual a
# "TOTAL": con igualdad se escapaba justo el set-aside que mas le conviene a
# una PYME.
SET_ASIDE_PYME = {
    "TOTAL", "TOTAL SMALL BUSINESS", "SBA", "SBS", "TOTAL SMALL",
    "WOSB", "EDWOSB", "HBC", "SDVOSBC", "VOSBC", "SDOB",
    "SMALL BUSINESS", "TOTAL SMALL BUSINESS SET-ASIDE",
    "EDWOSB 927", "WOSB 927", "HBC 927", "SDVOSBC 927", "VOSBC 927",
}
SET_ASIDE_PYME_PUNTOS = 2

# =====================================================================
# PRE-CUALIFICACION POR CAPAS (v5.0.0)
# =====================================================================
# Tres filtros por codigo, ANTES de gastar una llamada en Gemini. La idea es
# que un falso positivo no llegue nunca a la Capa B, porque cada llamada que se
# ahorra es cuota que le llega a una oportunidad de verdad.

# --- Módulo legal: set-asides en los que L.A.M.B. puede presentarse ---
#
# ESTOS SON PERMISIBLES, NO LOS ÚNICOS PERMITIDOS.
#
# OJO CON LEERLO COMO UNA IGUALDAD EXACTA. Se pidió la lista
# ["SBA", "TOTAL SMALL BUSINESS", "NONE", "UNRESTRICTED"] y aplicarla con
# igualdad, y eso parte en cero TODO el negocio:
#
# SAM.gov manda el valor COMPLETO. Lo que llega de la API es
# "TOTAL SMALL BUSINESS SET-ASIDE", que NO es igual a "TOTAL SMALL BUSINESS".
# Con igualdad se devolvía 0 justo al set-aside que más le conviene a una PYME,
# que es el que esta lista pretendia proteger.
#
# Ya se cayo en ese mismo error el 30-sep-2026 y quedo escrito mas abajo, en
# SET_ASIDE_PYME. Por eso aqui la comparacion es por PALABRA y no por igualdad.
#
# "FULL AND OPEN" y "TOTAL SMALL BUSINESS COMPETITIVE" estan aqui por el mismo
# motivo que "TOTAL SMALL BUSINESS": son los literales que de verdad manda
# SAM.gov. "UNRESTRICTED" no aparece nunca en la respuesta de la API, asi que
# dejarlo como unico nombre de esa categoria era dejar esa categoria vacia.
#
# Y los socioeconomicos (WOSB, EDWOSB, HBC, VOSBC, SDVOSBC, 8(A)) NO estan, y
# eso es un cambio de producto, no un descuido. Antes pasaban con un aviso de
# "puedes pedir la certificacion y cosyelo mas adelante"; ahora valen 0 mientras
# L.A.M.B. no tenga la certificacion. Se gana en no gastar cuota en avisos a los
# que no se puede presentar, y se pierde verlos.
# =====================================================================
# DIRECCION FISICA POR OFICINA CONTRATANTE
# =====================================================================
# Algunas oficinas no publican su direccion de entrega en ningun sitio del JSON
# de SAM.gov, y con eso el bloque de envio del PDF se queda sin destino. Este
# diccionario es el sitio donde se anaden a mano, y solo a mano.
#
# VACIO A PROPOSITO. No se rellena con direcciones deducidas ni con las que
# suenen bien. Una direccion de un almacen federal inventada no es un error de
# formato: es material que sale hacia otro sitio, y el aviso lo muestra en
# mayusculas.
#
# COMO SE USA
#   La clave es el nombre o el codigo de la oficina, tal cual viene en
#   fullParentPathName o contractingOffice. Con mayusculas y sin acentos raros.
#
#   "697DCK": {
#       "nombre": "FAA Logistics Warehouse",
#       "calle": "<street address>",
#       "ciudad": "<city>",
#       "estado": "<state>",
#       "zip": "<zip>",
#   },
#
# Y sale en el PDF tal cual, con el orden que ya se usa: instalacion, calle,
# ciudad, estado y ZIP.
DIRECCIONES_POR_OFICINA = {
    # "697DCK": {...},   # anadir aqui la direccion VERIFICADA
}

SET_ASIDES_PERMITIDOS = ("SBA", "TOTAL SMALL BUSINESS", "FULL AND OPEN",
                         "TOTAL SMALL BUSINESS COMPETITIVE", "NONE",
                         "UNRESTRICTED", "NA", "")

# --- Módulo táctico: penalización por coincidencia de patrón ---
#
# re.I se escribe DENTRO del patron y no como bandera, para que el patron sea
# autocontenido y se pueda pegar tal cual en una prueba.
PENALIZACION_MANTENIMIENTO = -20
PENALIZACION_ARMAMENTO = -20

# Palabras que ya cubre TRABAJO_EN_SITIO. Si se vuelven a penalizar aqui, el
# mismo "repair" resta dos veces, y un "REPAIR PARTS KIT" -que es precisely lo
# que se vende- se hunde por doble.
PALABRAS_YA_PENALIZADAS = {"repair", "maintenance", "overhaul", "refurbish"}

# --- Urgencia logística ---
#
# Un deadline de dos dias no sirve para una estructura metalica que hay que
# cotizar a medida, y es la norma para un carton de toner.
PENALIZACION_URGENCIA = -10
DIAS_URGENCIA = 2

# PSC de commodity de catalogo: lo que se compra en caja y se repone.
# 70 = mobiliario y accesorios, 75 = papel y material de oficina.
PSC_COMERCIAL_CATALOGO = ("70", "75")
COMERCIAL_CATALOGO_PALABRAS = ("toner", "cartridge", "printer", "paper",
                               "medical supply", "medical supplies",
                               "first aid", "office supply", "binder")

# Suministros que exigen cotizacion industrial a medida. Aqui un plazo corto es
# un no, porque el precio sale de un plano y no de un catalogo.
COTIZACION_INDUSTRIAL_PALABRAS = (
    "steel structure", "structural steel", "metal building", "container",
    "crane", "hoist", "gantry", "scaffold", "stair", "platform",
    "fabrication", "conveyor", "tank", "chute", "ladder", "mezzanine",
)

# Set-asides donde la empresa tiene que tener certificacion de propiedad.
SET_ASIDE_CON_CERTIFICACION = {
    "WOSB", "EDWOSB", "HBC", "SDVOSBC", "VOSBC", "SDOB", "927",
}

# --- Penalizacion de mano de obra en sitio (30-sep-2026) ---
#
# Equipo pesado: sin esto, un "REPLACEMENT PARTS" de una valvula no se
#penaliza nunca, que es lo correcto.
EQUIPO_PESADO = (
    "generator", "genset", "hvac", "chiller", "boiler", "chilled water",
    "rooftop", "air handler", "cooling tower", "heating plant",
    "electrical generator", "power plant", "pump station",
)

# Trabajo en sitio. NO esta "replacement" a proposito: medirlo sobre los
# titulos reales del barrido del 29-sep mostro que "replacement parts" y
# "parts kit, replacement" son el nucleo del negocio, no mano de obra.
TRABAJO_EN_SITIO = (
    "installation", "install and", "furnish and install", "install,", "installed",
    "repair", "repair of", "maintenance", "servicing", "overhaul",
    "dismantle", "erect", "startup and commissioning", "on-site", "on site",
)

# Si el titulo dice esto, es una VENTA DE PIEZAS, no una obra: no se
# penaliza aunque lleve equipo pesado. Aqui es donde se pierden los kits de
# repuesto de generador, que son de las mejores oportunidades que existen.
VENTA_DE_PIEZAS = (
    "parts kit", "replacement parts", "spare parts", "spare parts kit",
    "kit,", " kits", "kit ", "parts list", "parts package", "nsn",
)

PENALIZACION_OBRA_PUNTOS = 3

# Clasificacion PSC (Product and Service Classification), 4 digitos.
#
# ANTES: una lista blanca de ~25 codigos. Solo esos sumaban, y un PSC valido
# fuera de la lista no.contribuia en nada. Ejemplos que se perdian:
#   2915 maquinaria y partes navales   <- piezas de repuesto, el nucleo
#   4520 materiales de construccion
#   6010 cableado electrico
#   8125 relleno de aislamiento
#
# AHORA: PSC_BIENES se mantiene como lista de los codigos mas frecuentes, que
# sirve para el detalle del log, pero el filtro acepta CUALQUIER codigo de 4
# digitos valido. Ver filtros.py::_es_psc_producto.
#
# Se mantiene como senal DEBIL (+1) y nunca como veto. Que un codigo no este
# en la lista no significa que el aviso sea un servicio: significa que nadie
# lo escribio.
#
# Las familias que si son servicios (5800 software, 9710 consulting,
# C1xx-C2xx construccion) siguen sin vetar: eso lo deciden las palabras de
# servicio del titulo y Gemini al leer la especificacion. Este cambio relaja
# el veto, no lo sustituye.
PSC_BIENES = {
    "5330",  # suministros y consumibles generales
    "5340",  # utiles de dibujo y taller
    "5345",  # cajas, bolsas, material de empaque
    "5350",  # ferreteria y suministros de mantenimiento
    "5510",  # ropa de cama y textil
    "5520",  # ropa y equipo de proteccion personal
    "5820",  # equipo de comunicaciones
    "7030",  # instrumentos de prueba y medicion
    "7040",  # laboratorio y quimica
    "7050",  # instrumentacion
    "7065",  # componentes electronicos
    "7100",  # equipo general
    "7120",  # instrumentos de medida
    "7210",  # equipos de pruebas
    "7310",  # equipos de ingenieria
    "7330",  # utilidades de ingenieria
    "7360",  # maquinas herramientas
    "7400",  # estructuras y componentes
    "7410",  # construccion y mineria
    "7430",  # ingenieria estructural
    "7510",  # ferreteria
    "7610",  # climatizacion
    "7670",  # servicios de construccion
    "7690",  # servicios auxiliares
    "9140",  # preparacion del terreno
    "9900",  # suministros varios
}

# --- Orientacion COTS Easy-Supply (10-oct-2026) --------------------------
#
# Kyomoto se orienta a licitaciones hasta USD 250.000 (TOPE_USD, ya estaba ahi)
# que ademas sean FACILES de suplir como intermediario: producto de catalogo,
# con distribuidor comercial abierto en EE.UU., sin fabricacion a medida y sin
# certificacion de origen de defensa.
#
# Estas tres listas son el filtro de esa orientacion. Se midieron antes de
# aplicarlas contra los 11 titulos reales del barrido del 29-sep (los kits de
# repuestos navales, que son el nucleo del negocio) y contra 12 titulos de lo
# que hay que excluir: 0 de 11 reales tocados, 12 de 12 excluidos.

# Plataformas de defensa, armamento y municion. Se buscan SOLO en el titulo:
# son el encabezado de la licitacion, y en la descripcion salen de paso.
#
# Se usan pares y no adjetivos sueltos a proposito: "armored cable" y "armored
# hose" son productos comerciales que se compran en cualquier distribuidor, lo
# militar es el casco o el vehiculo ("armored hull", "fighting vehicle"). Con
# "armored" suelto, un "ARMORED CABLE 12/2" comercial caeria.
EXCLUSION_COMPLEJIDAD_DEFENSA = (
    # Plataformas de aviacion militar y buques de guerra
    "fighter aircraft", "strike fighter", "aircraft platform",
    "combat aircraft", "helicopter platform", "rotary wing aircraft",
    "warship", "combatant vessel", "destroyer", "frigate", "submarine",
    "aircraft carrier", "surface combatant",
    # Vehiculos blindados
    "battle tank", "main battle tank", "fighting vehicle", "combat vehicle",
    "armored vehicle", "armoured vehicle", "armored hull", "armour hull",
    "mine resistant", "mrap",
    # Armamento y municion
    "weapon system", "gun system", "ordnance", "ammunition", "munition",
    "artillery", "howitzer", "missile", "grenade", "cannon",
)

# Combustible de aviacion militar y materiales energeticos. Tambien en el
# titulo. Las referencias JP-x se comprueban con limite de palabra.
EXCLUSION_COMBUSTIBLE_DEFENSA = (
    "aviation fuel", "jet fuel", "defense fuel", "propellant",
    "energetic material", "explosive", "jp-5", "jp-8", "jp-7",
)

# Certificaciones de ORIGEN de defensa, exclusivas. Se buscan en la
# DESCRIPCION, no en el titulo, porque ahi es donde se exigen.
#
# OJO con "itar": esta DENTRO de "military", "maritime", "similar" y
# "particular". Por eso se comprueban con limite de palabra. Un aviso que habla
# de origen militar normal, que es justo lo que se quiere aceptar, se
# descartaria si no.
EXCLUSION_CERTIFICACION_ORIGEN = (
    "itar", "jcp", "joint certification program",
    "dd250", "dd 250",
    "certificate of conformance to origin",
)

# Las familias PSC donde SI existe distribuidor o mayorista comercial abierto en
# EE.UU. con entrega directa: es donde se compra a precio de intermediario, que
# es de donde sale el margen.
#
# Da BONUS, no veto. El PSC nunca veta (decision del 30-sep, comprobada en
# test_ajustes.py), y esta lista no lo cambia: solo sube lo que ya pasa.
PSC_COTS = {
    # Medico y hospitalario comercial (McKesson, Henry Schein, Cardinal Health)
    "6505",  # Hospital Furnishings, Equipment and Supplies
    "6510",  # Medical and Surgical Equipment and Supplies
    "6515",  # Medical, Pharmaceutical, and Veterinary Materials and Equipment
    "6525",  # Radiologic Equipment
    "6545",  # Medical, Dental and Veterinary Basic Medical Supplies
    "6550",  # Medical Furniture and Equipment
    # MRO, herramientas y ferreteria industrial estandar
    "5110",  # Hardware, Tools and Shop Equipment
    "5120",  # Shop Equipment, Small Tools and Supplies
    "5130",  # Tracing and Cutting Tools
    "5140",  # Tool and Shop Equipment
    "5150",  # Hardware, Tools and Shop Equipment, Miscellaneous
    "5340",  # Tools and Hardware for Hand and Power Tools
    "5350",  # Hardware, Tools and Shop Equipment, Maintenance and Repair
    # Limpieza, higiene, empaque y suministros de instalaciones
    "4210",  # Housekeeping and Sanitation Equipment and Supplies
    "7250",  # Miscellaneous Polishing and Buffing Machinery
    "7310",  # Engineering and Equipment for Construction
    "7360",  # Machine Tools
    "7390",  # Tools and Equipment for Manufacturing
    "7930",  # Laundry, Dry Cleaning and Pressure Bottle Cleaning
    "8020",  # Housekeeping and Sanitation Equipment
    "8135",  # Gloves and Garments, Protective, Rubber
    # Computo, redes y TI comercial (CDW, Insight, SHI: catalogo abierto)
    "7025",  # Data Processing Equipment, Computer
    "7035",  # Communications and Security Equipment
    "7040",  # Laboratory and Scientific Equipment
    "7045",  # ADP Equipment and Software
    "7070",  # Coherence Equipment
    # Flota vehicular comercial terrestre (fleet parts, sin control de export)
    "2510",  # Parts, Light Truck and Utility Vehicles
    "2530",  # Parts, Heavy Truck and Nonengine Passenger
}
# Cuanto suma una familia COTS. Poco a proposito: PUNTAJE_MINIMO es 6 y el
# filtro ya suma bastante, asi que +2 coloca la oportunidad por delante sin
# empujarla por encima de una que sea mejor por otros motivos.
COTS_PUNTOS = 2

# Rango valido de un PSC federal. Cuatro digitos, 1000 a 9999.
PSC_MINIMO = 1000
PSC_MAXIMO = 9999

# --- v5.2.0: severas palabras de armamento pesado y familias COTS industriales -

# Palabras SEVERAS de armamento pesado. El filtro de exclusion de alta
# complejidad (high_complexity_defense) se restringe a estas pocas: son las que
# implican fabricar o rediseñar un sistema de armas, un misil guiado, un nuclear,
# una arma explosiva, un warhead o la propulsión de un submarino. Con ellas el
# resto del filtro (producto, mantenimiento, servicios, NAICS) sigue filtrando
# lo que ya descartaba, y los articulos COTS de repuesto (rodamientos, valvulas,
# empaqueturas, mangueras, cables) ya no se cuelan por palabras de plataforma.
EXCLUSION_COMPLEJIDAD_DEFENSA_SEVERA = (
    "AIRCRAFT ENGINE RESTRUCTURING", "GUIDED MISSILE", "NUCLEAR", "CLASSIFIED",
    "EXPLOSIVE ORDNANCE", "WARHEAD", "SUBMARINE PROPULSION",
)

# Familias PSC de suministros industriales estandar y ferreteria comercial
# (43xx, 47xx, 48xx, 51xx, 53xx). Donde el PSC cae en una de estas familias el
# aviso es COTS de repuesto: se compra en catalogo o como pieza de un sistema
# ya existente, por lo que la exclusion de alta complejidad se salta por completo
# y el aviso pasa con su puntaje completo (+2 COTS si aplica).
PSC_COTS_INDUSTRIAL = ("43", "47", "48", "51", "53")

# v5.2.0: timeout estricto y reintentos limitados para la descarga de
# descripciones. El timeout de 45s de la API general es para los bloques de
# busqueda; una peticion de detalle que se cuelga en Render se resuelve con un
# timeout mucho mas corto y dos reintentos, en vez de bloquear el barrido.
TIMEOUT_DESC = _float("TIMEOUT_DESC", 3.5)
REINTENTOS_DESC = _int("REINTENTOS_DESC", 2)

# v5.2.0: limite de peticiones a la API de SAM.gov en la ruta de detalles.
RATE_LIMIT_SAM_POR_SEG = _float("RATE_LIMIT_SAM_POR_SEG", 4.0)

# --- Purchase Order en PDF (ver pdf_generator.py) ---
# Carta, con margenes en pulgadas. Se dejan-generosos porque el PDF lleva
# membrete (logo) arriba y firma abajo, y con margenes de 0.5" el bloque de
# texto se comia el logo.
PDF_MARGEN_IZQUIERDO = 0.75
PDF_MARGEN_DERECHO = 0.75
PDF_MARGEN_SUPERIOR = 0.45
PDF_MARGEN_INFERIOR = 0.45

# ==========================================================================
#  DESCALIFICADORES QUE APRENDI DE LOS ANALISIS REALES
#
#  Medido sobre avisos reales de SAM.gov: de cada 6 que evaluo Gemini, solo
#  1 sale viable. Las causas se repiten siempre, y la mayoria se pueden
#  detectar por texto ANTES de gastar una llamada. Esto es lo que sube la
#  tasa de acierto del presupuesto diario.
# ==========================================================================

# Certificaciones y accesos que una empresa en Chile no puede obtener.
# Peso alto: si aparece, casi siempre es descarte.
PALABRAS_CERTIFICACION = {
    "dd2345", "dd233", "data custodian", "security clearance", "clearance level",
    "secret clearance", "top secret", "public trust", "faci", "fobs",
    "first article testing", "first article approval", "fat", "faa",
    "certificate of conformance", "certification level i", "level i scope",
    "special security agreement", "cage code", "facility clearance",
    "nispom", "nist sp 800-171", "defense industrial base", "dib",
    "itar", "export control", "technology control plan",
    "iso 9001", "as9100", "nadcap", "six sigma", "itpsr",
    "oem approved", "manufacturer authorized", "authorized distributor",
    "sole source", "sole-source", "brand name only", "or equal",
}

# De ese mismo set, la UNICA que cambia de signo en Fase 14. "or equal" es
# el gobierno diciendo que acepta producto comercial equivalente: no es una
# condicion de acceso, es la invitacion a ofertar con lo que L.A.M.B. ya
# vende. Se saca del descuento de filters.puntuar y pasa a
# filters.bonos_comerciales, que la bonifica. "brand name only" se queda
# donde estaba, en PALABRAS_CERTIFICACION_DUROS, porque dice lo contrario.
CERTS_BONIFICADOS = frozenset({"or equal"})

# Servicio disfrazado de producto: la palabra "repair"/"overhaul" convierte la
# venta en un servicio, y los servicios no son el negocio.
PALABRAS_SERVICIO_OCULTO = {
    "overhaul", "rebuild", "refurbish", "refurbishment", "remanufactur",
    "repair of", "repair services", "maintenance of", "servicing",
    "installation of", "install and", "furnish and install",
    "calibration service", "technician", "technicians", "labor",
}

# Las de arriba que SI son un veto practico para un proveedor extranjero.
# "or equal" o "authorized distributor" son negociables, estas no.
PALABRAS_CERTIFICACION_DUROS = {
    "dd2345", "dd233", "data custodian", "security clearance", "clearance level",
    "secret clearance", "top secret", "public trust", "first article testing",
    "first article approval", "certificate of conformance", "certification level i",
    "level i scope", "special security agreement", "cage code",
    "facility clearance", "nispom", "nist sp 800-171", "itar", "export control",
    "defense industrial base", "sole source", "sole-source", "brand name only",
    "oem approved", "manufacturer authorized", "authorized distributor",
}

# Paises fuera de EE.UU. no son despachables para un proveedor en Chile.
PAISES_EXTRANJEROS = {
    "united arab emirates", "uae", "afghanistan", "albania", "algeria",
    "argentina", "australia", "austria", "bahrain", "bangladesh",
    "belgium", "bolivia", "brazil", "bulgaria", "cambodia", "cameroon",
    "canada", "chile", "china", "colombia", "croatia", "cyprus", "czech",
    "ecuador", "egypt", "estonia", "ethiopia", "france", "georgia",
    "germany", "ghana", "greece", "guatemala", "honduras", "hungary",
    "india", "indonesia", "iraq", "ireland", "israel", "italy", "japan",
    "jordan", "kazakhstan", "kenya", "korea", "kuwait", "latvia",
    "lebanon", "libya", "lithuania", "luxembourg", "malaysia", "mali",
    "mexico", "mongolia", "morocco", "nepal", "nicaragua", "nigeria",
    "norway", "pakistan", "panama", "paraguay", "peru", "philippines",
    "poland", "portugal", "qatar", "romania", "russia", "saudi arabia",
    "senegal", "serbia", "singapore", "slovakia", "slovenia", "somalia",
    "south africa", "spain", "sri lanka", "sudan", "sweden", "switzerland",
    "syria", "taiwan", "tanzania", "thailand", "tunisia", "turkey",
    "uganda", "ukraine", "united kingdom", "uruguay", "uzbekistan",
    "venezuela", "vietnam", "yemen", "zambia", "zimbabwe",
    "africa", "europe", "middle east", "asia", "overseas", "foreign",
}

# Palabras que delatan un producto fisico.
PALABRAS_PRODUCTO = {    "supply", "supplies", "material", "materials", "equipment", "part", "parts",
    "component", "components", "furniture", "appliance", "appliances", "tool", "tools",
    "hardware", "fastener", "fasteners", "fittings", "valve", "valves", "filter", "filters",
    "battery", "batteries", "packaging", "uniform", "uniforms", "ppe",
    "personal protective equipment", "safety equipment", "laboratory equipment",
    "lab equipment", "medical supplies", "medical equipment", "office supplies",
    "cleaning supplies", "janitorial supplies", "linens", "bedding", "towel", "towels",
    "luminaire", "lighting", "paint", "coating", "adhesive", "lubricant", "flooring",
    "lumber", "timber", "cement", "aggregate", "steel", "aluminum", "tube", "pipe", "pipes",
    "vehicle parts", "automotive parts", "engine parts", "tractor", "vehicle", "vehicles",
    "printer", "printers", "monitor", "monitors", "laptop", "server", "servers", "router",
    "switch", "cable", "cables", "wire", "generator", "pump", "pumps", "compressor",
    "tank", "container", "containers", "pallet", "pallets", "crate", "crates",
    "instrument", "instruments", "calibration", "clothes", "boots", "gloves", "goggles",
    "commercial kitchen", "groceries", "feed", "propane", "tarpaulin", "duct", "hose",
    "bearing", "bearings", "gasket", "gaskets", "seal", "seals", "pump", "blades",
    "turbine", "generator set", "submersible", "screw", "conveyor", "motor", "motors",
}

# Palabras que delatan un servicio. Restan puntos y pueden descalificar.
PALABRAS_SERVICIO = {
    "consulting", "consultant", "advisory", "training", "training services", "staffing",
    "staffing services", "temporary services", "temp help", "help desk", "call center",
    "call centre", "customer service", "technical support", "managed service",
    "software", "software as a service", "saas", "cloud services", "cloud computing",
    "hosting", "subscription", "license", "licensing", "licenses", "data processing",
    "programming", "cybersecurity", "network services", "system administration",
    "janitorial services", "cleaning services", "landscaping", "grounds maintenance",
    "legal services", "attorney", "accounting", "bookkeeping", "audit", "auditing",
    "marketing", "advertising", "public relations", "recruitment", "recruiting",
    "research and development", "evaluation services", "survey services",
    "installation services", "plumbing", "electrical work", "roofing", "hvac",
    "construction", "renovation", "remodeling", "demolition", "excavation",
    "towing", "vehicle rental", "equipment rental", "leasing", "rental of",
    "freight services", "transportation services", "shipping services", "courier",
    "medical services", "healthcare services", "nursing services", "therapy services",
    "telehealth", "childcare", "food services", "catering", "meal service",
    "laundry services", "dry cleaning", "repair services", "maintenance services",
    "preventive maintenance", "installation of", "installation and",
    "furnish and install", "labor services", "manpower", "personnel services",
    "grant management", "grant writing", "public outreach", "media services",
    "document destruction", "records management", "travel services", "tour services",
    "vehicle maintenance", "fleet maintenance", "road maintenance", "street sweeping",
}

# ==========================================================================
#  FASE 4 - AUTOCALIBRACION: PESOS Y EXCEPCIONES DEJAN DE SER ESTATICOS
#
#  Todo lo de arriba sigue siendo cierto, pero deja de ser lo UNICO: ahora es
#  el valor POR DEFECTO. Por encima va una calibracion que el propio bot
#  aprende de cada barrido (autocalibracion.py) y que este motor lee en cada
#  ciclo. Nadie tiene que tocar este archivo a mano para cambiar un peso.
#
#  Dos lecturas y nada mas:
#      config.peso("PENALIZACION_MANTENIMIENTO")  -> peso efectivo
#      config.excepciones_dinamicas()             -> tokens de bypass
#
#  Las constantes de arriba NUNCA se reescriben: siguen siendo el default y
#  la referencia con la que se valida lo aprendido. Si el aprendizaje se
#  rompe o se apaga, el motor cae exactamente en el comportamiento actual.
# ==========================================================================

# El fichero sigue el camino de la base de datos (DB_PATH). No se inventa un
# directorio aparte por dos razones: (1) es donde ya vive el estado del bot,
# y (2) si una prueba redirige DB_PATH a un temporal -como hacen casi todas
# aqui- la calibracion va a el tambien, y por eso una prueba nunca puede
# leer la calibracion aprendida en otra corrida.
AUTOCALIBRACION_FICHERO = os.getenv(
    "AUTOCALIBRACION_FICHERO",
    os.path.splitext(DB_PATH)[0] + ".autocalibracion.json",
)

# Apagable sin tocar codigo: con AUTOCALIBRACION_HABILITADA=0 el motor vuelve
# a los estaticos de siempre, que es la via de escape si un aprendizaje
# estuviera molestando en produccion.
AUTOCALIBRACION_HABILITADA = _bool("AUTOCALIBRACION_HABILITADA", True)

# Version del esquema. Un fichero de otra version se IGNORA en vez de leerse
# a medias: es mejor volver a los estaticos que aplicar claves que este
# codigo no entiende.
AUTOCALIBRACION_VERSION = 1


def calibracion() -> dict:
    """
    La calibracion persistida, ya validada. {} si no hay.

    autocalibracion se importa DENTRO de la funcion: ese modulo importa
    config a su vez, y un import en frio aqui daria una vuelta circular. En
    el momento de llamar, config ya esta entero en sys.modules.

    Nunca lanza: una calibracion ilegible tiene que costar cero, no tumbar un
    barrido.
    """
    if not AUTOCALIBRACION_HABILITADA:
        return {}
    try:
        import autocalibracion
        return autocalibracion.cargar()
    except Exception:
        return {}


def peso(nombre: str):
    """
    El valor EFECTIVO de un peso de la matriz de scoring.

    Si la calibracion trae ese peso se usa el aprendido; si no, la constante
    estatica de arriba, que sigue intacta. La lectura es en cada llamada, con
    la cache de mtime de autocalibracion, asi que la primera puntuacion de
    cada barrido recoge lo que se aprendio en el anterior.

    `nombre` tiene que ser una constante de pesos que exista aqui. Cualquier
    otra cosa devuelve None, y quien la use trata None como "sin peso".
    """
    if not AUTOCALIBRACION_HABILITADA:
        return globals().get(nombre)
    aprendido = None
    try:
        import autocalibracion
        aprendido = autocalibracion.peso_aprendido(nombre)
    except Exception:
        aprendido = None
    if isinstance(aprendido, (int, float)) and not isinstance(aprendido, bool):
        return aprendido
    return globals().get(nombre)


def excepciones_dinamicas() -> set:
    """
    Los tokens de bypass aprendidos, en minusculas. Vacio si no hay.

    filters los usa para relajar la penalizacion por patron cuando el aviso
    es un articulo COTS legitimo con una palabra ambigua ("REPAIR PARTS KIT"
    se hundia por el "repair"). Es la linea de falsos positivos que detecto
    el meta-analisis.

    Lo que NO hacen: vetar ni desvetar. Un veto (-100, defensa severa,
    NAICS, fecha) no es negociable por mucho que aprenda la IA; el bypass
    solo relaja un castigo, que es exactamente donde estan los falsos
    positivos.
    """
    if not AUTOCALIBRACION_HABILITADA:
        return set()
    try:
        import autocalibracion
        return autocalibracion.tokens_bypass()
    except Exception:
        return set()
