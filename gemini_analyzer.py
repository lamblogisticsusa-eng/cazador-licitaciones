"""
gemini_analyzer.py - Evaluacion de la oportunidad con Gemini.

DIFERENCIA CRITICA CON EL CODIGO ORIGINAL:

El original hacia esto:

    try:
        response = ai_client.models.generate_content(...)
        return response.text
    except Exception as e:
        print(f"Error al invocar Gemini: {e}")
        return "NO_VIABLE"        # <-- AQUI

Traducido: si la API de Google fallaba (por ejemplo, 401 por clave invalida,
cuota agotada o error de red), el bot lo tomaba como "esta oportunidad no me
sirve" y se quedaba en silencio para siempre. Por eso Kyomoto no respondia:
no era que no encontrara licitaciones, era que NUNCA podia evaluarlas.

Aqui los errores de Gemini se propagan como GeminiError y se reportan a
Telegram. "No es viable" y "no pude preguntar" son dos cosas distintas.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time

import config
import filters
import sensibilidad
import complejidad

log = logging.getLogger("kyomoto.gemini")

_cliente = None
_bloqueo = threading.Lock()

ESQUEMA = {
    "viable": "bool",
    "motivo_descarte": "str",
    # --- Que se compra, a nivel de unidad ---
    "producto": "str",
    "modelo_especifico": "str",
    "unidad_medida": "EA|LOT|CJ|KIT|PAIR|SET|CAJA|OTRO",
    "cantidad_total": "num",
    "especificacion_tecnica_clave": "str",
    "lugar_entrega": "str",
    # --- Extraccion tecnica y de cumplimiento ---
    # Todo esto se LEE de la descripcion y de los adjuntos, y si no esta
    # escrito va vacio. Un NSN o un numero de parte inventados hacen que el
    # distribuidor cotice una pieza equivocada, que es la mentira que este
    # repo no se permite: por eso son campos de lectura, no de juicio.
    "nsn": "str",
    "numeros_parte": "[str]",
    "fuente_aprobada": "str",
    "empaque": "str",
    "entregas": "[str]",
    "notas_descarga": "str",
    # Perfil ideal "Alto Valor Bien Especificado ~$100k" (Fase 17).
    #
    # `marca_o_equal` es la marca/modelo que el aviso nombra cuando escribe
    # "Brand-Name or Equal" o exige una marca concreta; vacio si no la
    # nombra. `plazo_entrega` es el plazo de entrega (lead time) escrito en
    # el aviso o en los adjuntos, en UNA frase corta; vacio si no esta
    # escrito. Los dos se LEEN del texto: un NSN o una marca inventados
    # hacen que el RFQ pida algo que el pliego no dice, que es exactamente
    # el error que ya prohibe nsn/numeros_parte.
    "marca_o_equal": "str",
    "plazo_entrega": "str",
    # Los gatillos de riesgo, con el vocabulario CERRADO que se le lista en
    # el prompt. La clasificacion (🚩/🟡/🟢) no la hace el modelo: la
    # calcula complejidad.py a partir de estos hechos, para que sea
    # reproducible y testeable. Ver el docstring de ese modulo.
    "cumple": "[str]",
    # --- Precio por unidad ---
    "precio_unitario_costo": "num|null",
    "precio_unitario_mercado": "num|null",
    "precio_unitario_oferta": "num|null",
    "ganancia_por_unidad": "num|null",
    # --- Totales del contrato ---
    "valor_contrato_usd": "num|null",
    "costo_total_usd": "num|null",
    "ganancia_total_usd": "num|null",
    "margen_bruto_porcentaje": "num|null",
    "costo_factoring_usd": "num|null",
    "margen_neto_porcentaje": "num|null",
    "precio_oferta_sugerido_usd": "num|null",
    # --- Como se consigue ese margen ---
    "estrategia_oferta": "str",
    # Facilidad de suplido como intermediario. Nuevo el 10-oct-2026.
    "facilidad_comercializacion":
        "OPORTUNIDAD COTS ALTA PROBABILIDAD|COTS|NO APTA",
    "motivo_facilidad": "str",
    "margen_por_distribuidor": "str",
    "busquedas_distribuidores": "[str]",
    "query_google_proveedores": "str",
    "distribuidores_candidatos": "[{nombre,tipo,porque,verificar}]",
    "nivel_riesgo": "bajo|medio|alto",
    "preguntas_criticas": "[str]",
    "observaciones": "str",
}


class GeminiError(Exception):
    """
    Fallo de analisis con la causa REAL ya decidida.

    Fase 16: hasta aqui el escaner decidia si abandonar el barrido buscando
    la subcadena "429" en el mensaje de usuario, y ese mensaje imprimia
    "Sin cuota (429): ninguno" aunque no hubiera ni un solo 429. El
    resultado fue un barrido cortado por "Google corto la cuota" con mas de
    100 llamadas de presupuesto sin gastar.

    `causa` es el rotulo que manda (gemini_conn.CAUSA_*) y `causas` el
    desglose completo, en el mismo orden que usa el escaner: primero lo que
    corta el lote, despues lo que solo merece un aviso. Ambos son None por
    defecto, y None significa "no lo se": el escaner no corta ante la duda.
    """
    causa: str | None = None
    causas: list[str] | None = None

    def __init__(self, mensaje, causa: str | None = None,
                 causas: list[str] | None = None):
        super().__init__(mensaje)
        if causa is not None:
            self.causa = causa
        if causas is not None:
            self.causas = list(causas)


def _get_cliente():
    global _cliente
    if _cliente is not None:
        return _cliente
    if not config.GEMINI_API_KEY:
        raise GeminiError(
            "GEMINI_API_KEY no esta configurada. Ve a Render > Environment."
        )
    try:
        from google import genai
    except ImportError as e:
        raise GeminiError(f"google-genai no esta instalado: {e}") from e
    with _bloqueo:
        if _cliente is None:
            try:
                _cliente = genai.Client(api_key=config.GEMINI_API_KEY)
            except Exception as e:
                raise GeminiError(f"No se pudo crear el cliente de Gemini: {e}") from e
    return _cliente


_SIN_PENSAR = None


def _construir_config(sin_pensar: bool = False):
    """
    Config de la llamada a Gemini.

    `sin_pensar=True` omite el campo thinking_budget. Hace falta porque
    algunos modelos lo rechazan con 400 INVALID_ARGUMENT: medido el
    29-sep-2026 con gemini-3.5-flash-lite, que acepta response_mime_type y
    temperature pero no thinking_budget=0.

    Y ese modelo era justamente el unico con cuota libre ese dia, asi que
    sin esto el bot se quedaba sin nada que analizar. Cuando un 400 sale de aqui,
    se reintenta una vez sin el campo: se pierde un poco de razonamiento pero
    se desbloquea el modelo entero.
    """
    global _SIN_PENSAR
    from google.genai import types

    if sin_pensar:
        try:
            return types.GenerateContentConfig(
                temperature=config.GEMINI_TEMPERATURE,
                response_mime_type="application/json",
                max_output_tokens=config.GEMINI_MAX_OUTPUT_TOKENS,
            )
        except Exception:
            return types.GenerateContentConfig(
                max_output_tokens=config.GEMINI_MAX_OUTPUT_TOKENS
            )

    try:
        return types.GenerateContentConfig(
            temperature=config.GEMINI_TEMPERATURE,
            response_mime_type="application/json",
            max_output_tokens=config.GEMINI_MAX_OUTPUT_TOKENS,
            thinking_config=types.ThinkingConfig(
                thinking_budget=config.GEMINI_THINKING_BUDGET
            ),
        )
    except Exception:
        # Si la version instalada de google-genai no conoce thinking_config,
        # se sigue sin el en vez de reventar.
        return types.GenerateContentConfig(
            temperature=config.GEMINI_TEMPERATURE,
            response_mime_type="application/json",
            max_output_tokens=config.GEMINI_MAX_OUTPUT_TOKENS,
        )


def verificar_api() -> dict:
    """
    Prueba de humo. Recorre la MISMA cadena de modelos que usa analizar() Y
    CON LA MISMA CONFIG, para que el resultado refleje lo que de verdad pasara
    en un barrido.

    Importante: usa _construir_config(), no un dict a mano. El 28-sep-2026 el
    smoke test mandaba config={"max_output_tokens": 2048} mientras el escaneo
    real mandaba la config completa con response_mime_type y thinking_config.
    Resultado: gemini-3.5-flash-lite pasaba el smoke test con "OK" y devolvia
    400 INVALID_ARGUMENT con el prompt de verdad. Un test que usa una config
    distinta no prueba lo que dice probar.
    """
    if not config.GEMINI_API_KEY:
        return {"ok": False, "detalle": "GEMINI_API_KEY no esta configurada"}

    cola = [config.GEMINI_MODEL] + [
        m for m in config.GEMINI_MODELES_ALTERNATIVOS
        if m and m != config.GEMINI_MODEL
    ]
    # Tambien por gemini_conn, con la misma cadena y la misma politica. Un
    # smoke test que dice "todo bien" mientras el barrido se cairia es peor que
    # no tenerlo: da una falsa confianza.
    #
    # max_intentos=1 porque aqui no se reintenta a proposito: el objetivo es
    # RECOGER INFORMACION de cada modelo, no conseguir una respuesta. Si
    # reintentara, un 503 transitorio haria que el informe tardara 2+4+8
    # segundos por modelo para decir lo mismo.
    import gemini_conn
    try:
        _t, modelo_ok, _r = gemini_conn.consultar_gemini_con_fallback(  # noqa: E501
            'Responde solo con la palabra OK, en JSON: {"ok": true}',
            contrato="smoke-test",
            thinking_budget=config.GEMINI_THINKING_BUDGET,
            config_extra={
                "temperature": config.GEMINI_TEMPERATURE,
                "response_mime_type": "application/json",
                "max_output_tokens": config.GEMINI_MAX_OUTPUT_TOKENS,
            },
            cola=cola,
            respaldo=config.GEMINI_MODELO_RESPALDO,
            max_intentos=1,
            cliente=_get_cliente(),
            devolver_respuesta=True,
            reintentar_sin_thinking=False,
            modulo="gemini_analyzer",
        )
        if modelo_ok == config.GEMINI_MODEL:
            return {"ok": True, "detalle": f"OK - {modelo_ok} responde",
                    "modelo": modelo_ok}
        # El principal estaba caido pero hay respaldo: es una nota, no un fallo.
        caidos = [e for e in getattr(_r, "eventos", [])]
        return {
            "ok": True,
            "detalle": (f"OK via {modelo_ok} "
                        f"({config.GEMINI_MODEL} no responde)"),
            "modelo": modelo_ok,
            "degradado": True,
            "avisos": caidos,
        }
    except gemini_conn.ErrorDeCadena as cadena:
        sin_cuota = cadena.modelos_de("429")
        caidos = cadena.modelos_de("503") + cadena.modelos_de("red")
        incompatibles = (cadena.modelos_de("400")
                          + cadena.modelos_de("404"))
        if any(e.get("clase") == "401" for e in cadena.eventos):
            return {"ok": False,
                    "detalle": f"401: {cadena.texto_ultimo()[:200]}"}

    return {
        "ok": False,
        "detalle": (
            "Ningun modelo de la lista sirve ahora mismo.\n"
            f"Sin cuota (429): {', '.join(sin_cuota) or 'ninguno'}. "
            f"Saturados (503): {', '.join(caidos) or 'ninguno'}. "
            f"Incompatibles (400): {', '.join(incompatibles) or 'ninguno'}.\n"
            "La cuota se reinicia a medianoche del Pacifico y es POR MODELO."
        ),
        "saturado": bool(caidos),
        "incompatible": bool(incompatibles),
        "cuota": bool(sin_cuota),
    }


def _detalle_de_cuota(texto_error: str) -> str:
    """
    Saca de la respuesta de Google el dato que sirve: cuanto es el tope y de
    que metrica se trata.

    Sin esto, el usuario solo lee "se agoto la cuota" y no tiene por donde
    empezar. Google lo dice muy claro en el 429:

        * Quota exceeded for metric:
          generativelanguage.googleapis.com/generate_content_free_tier_requests,
          limit: 20, model: gemini-3.8-flash

    El "limit: 20" es el tope real del plan gratis, medido el 29-sep-2026. Vale
    la pena repetirselo tal cual, porque "el plan gratis son 20 al dia" es la
    informacion que convierte un misterio en una decision.
    """
    if not texto_error:
        return ""
    tope = re.search(r"limit:\s*([0-9][0-9,]*)", texto_error)
    metrica = re.search(r"Quota exceeded for metric:\s*([A-Za-z0-9_./-]+)", texto_error)
    espera = re.search(r"Please retry in ([0-9.]+)s", texto_error)

    partes = ["Lo que dice Google:"]
    if tope:
        partes.append(f"   · Tope del plan gratis: {tope.group(1)} llamadas al dia.")
    if metrica:
        # El nombre de la metrica es largo y no le dice nada a un usuario
        # normal; solo se guarda en el log para diagnosticar.
        log.info("Metrica de cuota agotada: %s", metrica.group(1))
    if espera:
        partes.append(f"   · Google sugiere reintentar en {float(espera.group(1)):.0f}s.")
    if len(partes) == 1:
        return ""
    return "\n".join(partes) + "\n"


def _etiqueta_bloque_429(causas) -> str:
    """
    Como se titula el bloque de modelos que contestaron 429.

    Antes decia "Sin cuota (429)" siempre, tambien cuando el 429 era de
    RITMO. Un tope por minuto no es cuota: decirlo como cuota es como se
    llego a informar "Google corto la cuota" con el presupuesto del dia casi
    entero sin gastar.
    """
    import gemini_conn
    if gemini_conn.CAUSA_CUOTA_DIARIA in (causas or []):
        return "Sin cuota (429)"
    if gemini_conn.CAUSA_CUOTA_MODELO in (causas or []):
        # Fase 18: un 429 diario de UN modelo, con el resto en pie, no es
        # "sin cuota" del conjunto. Titularlo igual que el caso de arriba
        # volvia a meter al usuario en la confusion que arreglo la Fase 16.
        return "Cuota de UN modelo (429)"
    if gemini_conn.CAUSA_RITMO in (causas or []):
        return "Tope de ritmo (429)"
    return "Sin cuota (429)"


def _parrafo_de_causa(causas) -> str:
    """
    La ultima linea del aviso, segun lo que de verdad paso.

    Cada rama termina diciendo que no se pierde nada, que es lo que el
    usuario necesita saber en cualquier caso; lo que cambia es SI hay que
    esperar a medianoche, SI se cura solo en unos segundos o SI es un
    modelo que no sirve. Esa distincion es justamente la que faltaba.
    """
    import gemini_conn
    causas = list(causas or [])

    if gemini_conn.CAUSA_CUOTA_DIARIA in causas:
        return ("La cuota DIARIA se agota POR MODELO y se reinicia a las "
                "00:00 del Pacifico (~03:00 Chile). NO es tu clave ni el "
                "codigo: es el tope del plan gratis. Kyomoto reintentara "
                "en el proximo barrido y lo que no se analice no se pierde.")

    if gemini_conn.CAUSA_CUOTA_MODELO in causas:
        # Fase 18: aqui NO se promete medianoche, porque no hay nada que
        # esperar a medianoche: los demas modelos contestaron con 503, con
        # tope de ritmo o con un 400/404, que se arreglan solos o cambiando
        # de modelo. Prometer "00:00" ahi era el diagnostico falso que se
        # estaba corrigiendo.
        return ("UN solo modelo se quedo sin cuota diaria; los demas "
                "contestaron con saturacion (503), tope de ritmo u otro "
                "problema, NO con la cuota del dia agotada. NO es tu clave "
                "ni el codigo. Kyomoto seguira con el siguiente aviso y lo "
                "que no se analice no se pierde.")

    if gemini_conn.CAUSA_RITMO in causas:
        return ("Google limito el RITMO (tope por minuto o por tokens). "
                "NO es cuota ni se gasto el presupuesto del dia: el tope "
                "se relaja solo en unos segundos. NO es tu clave ni el "
                "codigo. Kyomoto seguira con el siguiente aviso y lo que "
                "no se analice no se pierde.")

    if gemini_conn.CAUSA_CORTOCIRCUITO in causas:
        return ("Otro aviso del mismo barrido ya habia confirmado el 429 "
                "de Google, asi que este no volvio a llamar. NO es tu "
                "clave ni el codigo. Kyomoto reintentara en el proximo "
                "barrido y lo que no se analice no se pierde.")

    if gemini_conn.CAUSA_SATURACION in causas:
        return ("Es la saturacion de Google, que es transitoria y "
                "cambia cada hora. NO es tu clave ni el codigo. Kyomoto "
                "reintentara en el proximo barrido y lo que no se analice "
                "no se pierde.")

    if gemini_conn.CAUSA_MODELOS_INVALIDOS in causas:
        return ("Ningun modelo de la lista acepta la peticion (400/404), "
                "que es un problema del modelo y no de tu clave ni de la "
                "cuota. Kyomoto los ha dejado al final de la cola y "
                "reintentara en el proximo barrido: lo que no se analice "
                "no se pierde.")

    return ("Fallo sin clasificar de Google. NO es tu clave ni el codigo. "
            "Kyomoto reintentara en el proximo barrido y lo que no se "
            "analice no se pierde.")


def _modelos_sin_cuota(probados: list) -> str:
    """
    Dice QUE modelos se quedaron sin cuota, no solo que "se agoto".

    El tope es por modelo, asi que puede pasar que 3.8-flash y flash-latest no
    respondan y 3.5-flash-lite si. Decirlo es la diferencia entre un misterio
    y un diagnostico: el usuario puede ir a /cuota y entender que hay que
    esperar a medianoche del Pacifico, no cambiar nada.
    """
    if not probados:
        return ""
    # Sin repetir: un mismo modelo puede anotarse dos veces si dio 429 al
    # primer intento y al reintentar sin thinking_budget, y al usuario le
    # pareceria que hay dos iguales en la lista.
    unicos = list(dict.fromkeys(probados))
    lineas = ["Modelos que ya agotaron su cuota hoy: " + ", ".join(unicos) + "."]
    return "\n".join(lineas) + "\n"


def _bloque_adjuntos(corpus: str) -> str:
    """
    La seccion del prompt con el texto de los PDFs adjuntos. "" si no hay.

    Va DETRAS de la descripcion oficial y no dentro de ella: son dos
    fuentes distintas y el modelo tiene que poder distinguirlas. Si la
    descripcion esta vacia el prompt ya lo dice con el aviso de
    "*** NO DISPONIBLE ***", y el adjunto sigue ahi igual, que es
    justamente el caso en el que mas aporta.
    """
    t = str(corpus or "").strip()
    if not t:
        return ""
    return ("\n\nDOCUMENTOS ADJUNTOS DE SAM.GOV\n"
            "Texto extraido de los pliegos, SOW y anexos que el comprador\n"
            "publico con la licitacion. Es la fuente AUTORITATIVA para los\n"
            "codigos: si un NSN, un numero de parte, un CAGE o una norma de\n"
            "empaque aparece aqui, manda sobre lo que diga la descripcion\n"
            "corta. Copialos tal cual, sin completarlos ni corregirlos.\n"
            "\n" + t)


def _bloque_precios(precios: dict) -> str:
    """
    La seccion del prompt con el historial de adjudicaciones. "" si no hay.

    Va DETRAS de los adjuntos, como tercera fuente aparte: los adjuntos
    dicen que pidio este comprador en ESTA licitacion, y esto dice que ha
    pagado el gobierno por esta clase en los ultimos tres anos. Son
    preguntas distintas y el modelo no debe mezclarlas.

    Lo mas importante de este bloque es lo que PROHIBE. USAspending no
    publica precios unitarios: publica montos de contrato. Si el modelo
    coge el monto medio de una clase y lo escribe en
    `precio_unitario_mercado`, la ficha ensena al cliente un numero que no
    significa nada y encima con cuatro cifras de apariencia exacta. Por eso
    la advertencia va escrita en el prompt, no en un comentario del
    codigo: el modelo no lee comentarios.
    """
    d = precios if isinstance(precios, dict) else {}
    if not d or d.get("sin_datos"):
        return ""

    def _f(v, dec=0):
        try:
            return "{:,.{}f}".format(float(v), dec)
        except (TypeError, ValueError):
            return "N/D"

    lineas = [
        "",
        "",
        "INTELIGENCIA DE PRECIOS HISTORICOS (USAspending.gov)",
        "Historial publico de adjudicaciones federales de EE.UU. para la",
        "clase de producto en cuestion.",
        "",
        "  Criterio de busqueda:  %s" % str(d.get("criterio") or "N/D"),
        "  Clase:                 %s" % (str(d.get("psc_nombre") or "")
                                         .strip() or "N/D"),
        "  Ventana:               %s meses (%s a %s)"
        % (d.get("ventana_meses") or "N/D", d.get("desde") or "?",
           d.get("hasta") or "?"),
        "  Premios registrados:   %s" % _f(d.get("premios")),
        "  Monto total:           USD %s" % _f(d.get("monto_total_usd")),
        "  Monto medio:           USD %s" % _f(d.get("monto_medio_usd")),
        "  Monto minimo:          USD %s" % _f(d.get("monto_min_usd")),
        "  Monto maximo:          USD %s" % _f(d.get("monto_max_usd")),
    ]
    # Todo lo que viene de un tercero se verifica antes de usarlo: una
    # cache corrupta o una respuesta que cambie de forma no puede tumbar
    # el analisis entero por una linea del prompt.
    ultimo = d.get("ultimo")
    ultimo = ultimo if isinstance(ultimo, dict) else {}
    if ultimo:
        lineas.append(
            "  Ultimo premio:         USD %s el %s (%s)"
            % (_f(ultimo.get("monto_usd")), ultimo.get("fecha") or "sin fecha",
               (str(ultimo.get("contratista") or "").strip()
                .replace("\n", " ") or "sin contratista")))
    tendencia = str(d.get("tendencia") or "")
    if tendencia and tendencia != "SIN_DATOS":
        try:
            pct = float(d.get("ultimo_vs_media_pct") or 0)
        except (TypeError, ValueError):
            pct = 0.0
        lineas.append(
            "  Tendencia:             %s (%+.1f%% vs la media de la ventana)"
            % (tendencia, pct))
    top = d.get("contratistas") or []
    if top:
        lineas.append("  Mayores adjudicaciones: "
                      + "; ".join(str(x.get("nombre") or "").strip()
                                  for x in top[:3] if isinstance(x, dict)))

    lineas += [
        "",
        "IMPORTANTE, y esto gobierna todo lo anterior: son MONTOS DE",
        "CONTRATO, no precios unitarios. USAspending no publica precio por",
        "unidad, publica cuanto se obligo en cada adjudicacion. NO copies",
        "el monto medio ni el maximo en `precio_unitario_mercado`: ese",
        "numero es el promedio de contratos completos, no de unidades.",
        "Sirven para otra cosa: decir si la clase se compra, cada cuanto,",
        "quien se la lleva y en que rango se mueven los montos. Si el",
        "presupuesto de este aviso queda muy por debajo del rango, lo mas",
        "probable es que sea una parte de un contrato mayor, y eso conviene",
        "decirlo en `observaciones` en vez de inventar un precio.",
    ]
    return "\n".join(lineas)


def _construir_prompt(opp: dict, descripcion: str, lugar: str,
                      corpus: str = "", precios: dict = None) -> str:
    # `corpus` y `precios` son opcionales y llegan vacios por defecto a
    # proposito: las suites que construyen el prompt con tres o cuatro
    # argumentos reciben el MISMO texto de antes, byte a byte. Los
    # adjuntos y el historial son anadidos, no cambios de forma.
    adjuntos_txt = _bloque_adjuntos(corpus)
    precios_txt = _bloque_precios(precios)
    # Fase 20: los parametros vigentes viajan DENTRO del prompt para que el
    # diagnostico del modelo sea coherente con el corte que aplica el
    # codigo. El corte y el calculo financiero siguen siendo de Python:
    # aqui solo se le dicen al modelo que numeros mandan, para que no
    # apruebe lo que el codigo va a descartar.
    #
    # Si el modulo no esta disponible o revienta, el bloque sale vacio y el
    # prompt es EXACTAMENTE el de antes: el bloque es un anadido, no una
    # dependencia, y un fallo aqui no puede dejar a un aviso sin analizar.
    try:
        import strategy_config
        params_txt = strategy_config.bloque_prompt()
    except Exception:
        params_txt = ""
    return f"""
Eres Kyomoto, analista senior de abastecimiento del gobierno de EE.UU.
{params_txt}
Evalua esta oportunidad de CONTRATACION DE PRODUCTOS FISICOS para mi cliente:
una empresa unipersonal en CHILE que compra en Estados Unidos y despacha
directamente al destino de entrega. NO realiza instalaciones,
NO presta servicios, NO tiene personal en obra.

REGLA PRINCIPAL

  Si es una COMPRA o SUMINISTRO de PRODUCTO FISICO por menos de
  USD {config.TOPE_USD:,.0f}, la respuesta es viable = true.

  Ese es el negocio: revender producto fisico al gobierno de EE.UU. que se
  compra en Estados Unidos. Todo lo demas son detalles que se resuelven
  comprando bien.

LO QUE SI DESCALIFICA (viable = false)

  1. Que NO haya producto fisico que revender: consultoria, personal, TI,
     software, mantenimiento, construccion, limpieza, transporte o alquiler.
     Incluye los IDIQ de servicios y los contratos donde lo principal es una
     prestacion y no una entrega de cosas.
  2. Que el valor supere USD {config.TOPE_USD:,.0f} o sea menor a USD {config.MIN_USD:,.0f}.
  3. Que exija INSTALACION en obra, licencia local, o que el proveedor sea
     residente o establecido en EE.UU. Eso no lo puede hacer un proveedor
     que compra en USA y despacha desde Chile.
  4. Que la entrega sea fuera de Estados Unidos.
  5. Que la fecha limite para presentar oferta ya vencio.
  6. Que el margen NETO (despues de factoring) quede por debajo de
     {config.MARGEN_NETO_MIN * 100:.0f}%. Este es el filtro de negocio de verdad: por debajo de eso no
     vale la pena ofertar.

LO QUE YA NO DESCALIFICA (importante: antes si lo hacia)

  - "Entrega fisica directa en [base, instalacion, puerto]". ES LO NORMAL.
    Comprar en USA y mandar al destino es exactamente lo que hace este
    cliente. Antes esto se confundia con "presencia en obra" y se
    descartaba la oportunidad, y con ella casi todas las piezas de repuesto,
    que son el nucleo del negocio. Medido el 29-sep-2026: de 12 analisis
    reales, uno se descarto solo por "entrega fisica".
  - "Empaque militar", "MIL-STD", "gradiente militar", "packed for extended
    storage", "preservacion a largo plazo". Es la ESPECIFICACION DEL
    PRODUCTO, no una barrera para venderlo. El proveedor compra en USA y
    recibe el producto como venga.
  - Que el placo o el manual este en ingles.
  - Que exija certificacion de calidad del FABRICANTE (ISO 9001, AS9100).
    Se compra a un distribuidor que ya la tiene.
  - Que sea un IDIQ o un contrato multiple de entrega. Es la forma mas
    comun de comprar en el gobierno de EE.UU.

  Ante la duda, si hay producto fisico y el margen sale, es viable = true.
  Descartar de mas deja dinero sobre la mesa.

PERFIL IDEAL (premialo, no lo descartes)

  Hay un tipo de licitacion que conviene encabezar, y es la que cumple
  ESTAS tres cosas a la vez:

    1. VALOR entre USD {config.PERFIL_VALOR_MIN:,.0f} y
       USD {config.TOPE_USD:,.0f}, con prioridad a partir de
       USD {config.PERFIL_VALOR_OBJETIVO:,.0f}. Es el rango donde el
       pedido vale el trabajo de cotizar y aun cabe en el tope.
    2. COMPRA LIMPIA: Total Small Business Set-Aside (FAR 19.5), adquisicion
       comercial FAR Part 12, Firm-Fixed Price y FOB Destination. Nada de
       servicios continuos, obras, IDIQ abierto sin cantidad firme ni
       requisitos militares pesados (esos ya los cubren los vetos de
       arriba; aqui solo se pide que NO los tenga).
    3. ESPECIFICACION CERRADA: el texto nombra marca y modelo, o trae Part
       Number (P/N), NSN, o especificaciones salientes concretas
       ("Brand-Name or Equal", equipamiento cientifico, laboratorio,
       instrumentacion, optica, electronica industrial o maquinaria
       comercial). Con codigo, el fabricante o distribuidor de EE.UU.
       cotiza HOY; sin codigo solo contesta preguntas.

  Por que premiarlo: con especificacion cerrada se puede pedir RFQ
  DIRECTO al fabricante o distribuidor en Estados Unidos (ver bloque RFQ),
  que es la via mas rapida de precio firme. Cuando encuentres una,
  marcala en la ficha:

    - `marca_o_equal`: si el aviso escribe "Brand-Name or Equal" o nombra
      una marca/modelo concreta, ponla tal cual ("Brand-Name or Equal:
      Fluke 87V"). Si no la nombra, "".
    - `plazo_entrega`: si el aviso o los adjuntos dicen un plazo de
      entrega (days after award, delivery lead time, "entrega en 30
      dias"), ponlo en una frase corta en ingles. Si no lo dicen, "".
      NO lo inventes: un plazo inventado hace que el distribuidor
      prometa una fecha que no puede cumplir.
    - `especificacion_tecnica_clave` y `numeros_parte`: ahi va el P/N o
      la NSN exacta, que es con lo que se arma el RFQ.

  Que NO hace falta para ser ideal: descripcion completa, precio
  publicado, ni que el pliego este en ingles. Lo que hace falta es
  producto fisico, valor en el rango y codigo que identifique que se
  compra.

MODELO ECONOMICO (esto es lo mas importante, hazlo bien)

Mi cliente es una empresa unipersonal en CHILE que:
  - compra el producto en ESTADOS UNIDOS a un distribuidor
  - lo revende al gobierno de EE.UU.
  - NO tiene capital: usa factoring dentro de USA, que cobra un
    {config.FACTORING_PCT * 100:.1f}% del valor del contrato
  - necesita un margen BRUTO entre {config.MARGEN_BRUTO_MIN * 100:.0f}% y
    {config.MARGEN_BRUTO_MAX * 100:.0f}% para que el negocio valga la pena

Razona por UNIDADES, no por contrato. Ejemplo del razonamiento correcto:
  "50 laptops modelo X" -> 50 unidades x $1,200 de costo = $60,000 invertido
  -> se ofrece a $1,320 unitario = $66,000
  -> $6,000 de ganancia bruta (16.7%)
  -> factoring 3.5% sobre $66,000 = $2,310
  -> ganancia neta $3,690 (11.2% del valor del contrato)
  -> si el margen neto queda bajo {config.MARGEN_NETO_MIN * 100:.0f}%, no ofertar

Cuando la cantidad o el precio no estén en el aviso, ESTIMA a partir del
valor del contrato y de la especificacion, y dilo. Es preferible un numero
razonado que un null.

SI ES VIABLE, ENTREGA:

  producto                      : que se compra, en espanol claro
  modelo_especifico              : marca y modelo exacto, o "" si no se indica
  unidad_medida                 : EA | LOT | CJ | KIT | PAIR | SET | CAJA | OTRO
  cantidad_total                : numero de unidades. Sin "comas" ni texto.
  especificacion_tecnica_clave  : 3-5 datos tecnicos que hay que cumplir
  lugar_entrega                 : ciudad / estado, o "No especificado"
  nsn                          : el National Stock Number EXACTO, con su
                                  formato 4-2-3-4 de 13 digitos
                                  (1650-01-123-4567), SOLO si esta escrito
                                  en la descripcion o en los adjuntos.
                                  Si no esta, "". NUNCA lo deduzcas ni lo
                                  completes: un NSN fabricado hace que el
                                  distribuidor cotice una pieza equivocada
                                  y pierda el tiempo buscandola.
  numeros_parte                 : los numeros de parte OEM EXACTOS que
                                  aparezcan en la descripcion o en los
                                  DOCUMENTOS ADJUNTOS (etiquetas "P/N",
                                  "Part Number", "Part No."). Copiados
                                  tal cual, sin completarlos ni
                                  corregirlos. Lista vacia [] si no hay
                                  ninguno.
  fuente_aprobada               : el fabricante aprobado / "approved
                                  source", o el CAGE de 5 caracteres si eso
                                  es lo unico que trae, en la descripcion o
                                  en los adjuntos. "" si no se indica.
  empaque                       : UNO de estos cuatro valores, literal:
                                    "MIL-STD-2073" | "MIL-STD-129" |
                                    "COMERCIAL" | "NO ESPECIFICADO"
                                  COMERCIAL cuando pide "standard
                                  commercial packaging" o cuando no pide
                                  nada de empaque militar. NO ESPECIFICADO
                                  solo cuando habla de empaque pero no
                                  dice cual es. Mira la descripcion y los
                                  DOCUMENTOS ADJUNTOS: ahi suele estar
                                  escrito el "MIL-STD-2073".
  entregas                      : las direcciones de entrega EXACTAS que
                                  aparezcan en la descripcion o en los
                                  adjuntos, cada una como "City, ST". Una
                                  sola si es entrega unica. Lista vacia si
                                  no hay ninguna escrita.
  notas_descarga                : si en la descripcion o en los adjuntos
                                  menciona loading dock, forklift,
                                  liftgate, descarga o restriccion de
                                  acceso, en UNA frase en ingles. "" si no
                                  menciona nada.
  marca_o_equal                 : si el aviso o los adjuntos escriben
                                  "Brand-Name or Equal" o nombra una marca
                                  y modelo concretos, pon la frase tal cual
                                  con la marca ("Brand-Name or Equal:
                                  Fluke 87V"). "" si no nombra ninguna.
                                  NO lo deduzcas de un P/N: una marca que
                                  no esta escrita no se inventa.
  plazo_entrega                 : si el aviso o los adjuntos dicen un
                                  plazo de entrega (delivery lead time,
                                  days after award, "delivery in 30 days"),
                                  UNA frase corta en ingles con ese plazo.
                                  "" si no lo dicen. NO lo inventes: un
                                  plazo inventado hace que el distribuidor
                                  prometa una fecha que no puede cumplir.
  cumple                        : SOLO valores de esta lista cerrada, y
                                  SOLO los que esten escritos en la
                                  descripcion o en los adjuntos:
                                    "FIRST ARTICLE TESTING",
                                    "CRITICAL SAFETY ITEM", "ITAR",
                                    "SOURCE APPROVAL REQUEST",
                                    "NON-MANUFACTURER RULE",
                                    "MIL-STD-2073", "MIL-STD-129",
                                    "BUY AMERICAN ACT", "FAR 52.225-1",
                                    "BERRY AMENDMENT"
                                  Lista vacia [] si no hay ninguno. NO los
                                  infieras por el nombre de la agencia ni
                                  por lo que es habitual en defensa: si no
                                  esta escrito, no esta en la lista. Se
                                  escriben en mayusculas tal cual.
  valor_contrato_usd            : mejor estimacion del valor total
  precio_unitario_costo         : lo que cuesta COMPRAR una unidad en USA
  precio_unitario_mercado       : precio de catalogo de una unidad
  precio_unitario_oferta        : por que unidad hay que ofrecer
  ganancia_por_unidad           : oferta - costo, por unidad
  costo_total_usd               : cantidad x precio_unitario_costo
  ganancia_total_usd            : cantidad x ganancia_por_unidad
  margen_bruto_porcentaje       : ganancia_total / valor_contrato * 100
  costo_factoring_usd           : valor_contrato * {config.FACTORING_PCT:.3f}
  margen_neto_porcentaje        : (ganancia_total - factoring) / valor * 100
  precio_oferta_sugerido_usd    : total a ofertar (cantidad x unitario)
  estrategia_oferta           : NO LA REDACTES. Kyomoto la escribe en Python,
                                  calculada con las cifras finales, y la
                                  sobreescribe a lo que pongas aqui. Pon ""
                                  y listo. Si escribes un porcentaje de
                                  descuento aqui, casi seguro no va a cuadrar
                                  con el que calcula el codigo, y la ficha
                                  mostraria dos cifras distintas para la misma
                                  cuenta. Kyomoto recalcula los totales con
                                  cantidad x precio unitario porque no confia
                                  en los que das tu, y el texto de la
                                  estrategia tiene que salir de esos mismos
                                  numeros recalculados.
  razonamiento_oferta          : UNA frase que explique el monto ofertado.
                                 Debe decir cuantos por ciento queda POR
                                 DEBAJO del presupuesto del gobierno, y
                                 cuanto se lleva el margen neto.
                                 Ejemplo: "Con este monto nos mantenemos un
                                 12% por debajo del presupuesto maximo del
                                 gobierno para asegurar alta competitividad
                                 y ganar el contrato, asegurando una ganancia
                                 neta estimada de $22,500.00."
  busquedas_distribuidores      : 3-5 terminos EN INGLES con el sustantivo
                                  tecnico del producto y el modelo, sin
                                  palabras de instruccion.
                                  Ej: "Dell Latitude 5450 wholesale distributor"

  query_google_proveedores      : UN solo termino de busqueda en ingles, el
                                  MEJOR posible para encontrar
                                  DISTRIBUIDORES de este producto concreto
                                  en Google. Este es el que se convierte en
                                  el enlace de la ficha, asi que tiene que
                                  ser preciso, no generico:
                                    - Usa lo que dice la ESPECIFICACION y no
                                      el titulo: el tamano, el material, la
                                      norma, el accionamiento. Si el titulo
                                      dice "FIRE PUMP VALVES" y la
                                      especificacion dice "6 inch cast
                                      steel gate valve, ASTM A216, 150 psi",
                                      el termino es "6 inch cast steel gate
                                      valve wholesale distributor", no
                                      "fire pump valves".
                                    - Incluye "wholesale" o "distributor":
                                      el cliente compra a un MAYORISTA, no al
                                      fabricante, y ahi esta el margen.
                                    - Anade "usa" o "united states": se
                                      compra en Estados Unidos.
                                    - Sin comillas, sin comas y sin
                                      palabras de instruccion ("como
                                      comprar", "precio"). Solo el
                                      termino.
                                    - De 3 a 10 palabras.
  distributors_candidatos        : hasta 3 DISTRIBUIDORES REALES de Estados
                                  Unidos que conoces de nombre y que de verdad
                                  manejan esta clase de producto. Para cada
                                  uno:
                                    - nombre      : el nombre comercial, como
                                                    lo escribe la empresa
                                                    ("Grainger", "McMaster-Carr",
                                                    "Radwell")
                                    - tipo        : que vende y por que sirve
                                                    aqui (mayorista
                                                    industrial, casa de
                                                    catalogo, distribuidor
                                                    naval...)
                                    - porque      : 1 frase, por que este y no
                                                    otro
                                    - verificar   : UNA busqueda en Google, en
                                                    ingles, para confirmar que
                                                    existe, que vende esto y
                                                    sacar su contacto real

                                  REGLAS DURA. LEELAS ANTES DE CONTESTAR:
                                    - NUNCA inventes una direccion de correo, un
                                      telefono ni un sitio web. NO hay campo
                                      para eso a proposito. Kyomoto lo prohibe
                                      en el modulo distribuidores porque un
                                      correo inventado hace que el cliente
                                      escriba a una empresa equivocada y
                                      queme su reputacion. Si no sabes el
                                      correo, no lo pongas: no hay sitio donde
                                      ponerlo.
                                    - SOLO empresas que de verdad hayas visto
                                      en tu entrenamiento. Es preferible
                                      devolver 1 con certeza que devolver 3
                                      inventadas.
                                    - Si no estas seguro de que una empresa
                                      maneja ESTE producto, no la incluyas.
                                    - Si no se te ocurre ninguna con
                                      confianza, devuelve una lista vacia. Es
                                      una respuesta valida y preferible a
                                      inventar.
                                  NO se verifica nada automaticamente: la
                                  busqueda de "verificar" es la que hace el
                                  usuario, en un clic, antes de escribir a
                                  nadie. Por eso el nombre es lo unico que
                                  se muestra como dato.
                                 compre, con el rango en cada caso:
                                 - catalogo grande: 15-20% bruto
                                 - mayorista/importador: 20-25% bruto
                                 - fabricante directo: 25-35% bruto
                                 Di explicitamente cual conviene para ESTE
                                 producto y por que.
  facilidad_comercializacion  : evalua la FACILIDAD DE COMERCIALIZACION, es
                                  decir si este producto se puede suplir
                                  como intermediario/distribuidor comercial en
                                  EE.UU., que es el negocio de L.A.M.B.:
                                    - NO APTA: requiere fabricacion a medida,
                                      trazabilidad aeroespacial militar o
                                      licencias especiales de defensa (ITAR,
                                      JCP, DD250, certificado de origen
                                      estricto). Ejemplos: pernos y-sheet de
                                      titanio aeroespacial con cadena de
                                      custodia, "unico proveedor aprobado",
                                      planos del cliente.
                                    - OPORTUNIDAD COTS ALTA PROBABILIDAD: se
                                      puede cotizar y adquirir mediante
                                      distribuidores o mayoristas comerciales
                                      estandar en EE.UU. con entrega directa.
                                      Ejemplos: guantes nitrilo, sellos
                                      EPDM, filtros, herramientas, laptops,
                                     Retry jabones y suministros de
                                      limpieza.
                                    - COTS: esta a medio camino, se compra
                                      en un distribuidor pero con alguna
                                 una condicion (cantidad minima alta,
                                      una medida o Norma especial, entrega
                                      solo a contratistas).
                                  Elige UNA de las tres, en mayusculas y
                                  sin explicar mas en este campo.

  motivo_facilidad            : 1 frase de POR QUE has elegido esa etiqueta.
                                  Sin esto, el modelo elige entre las tres sin
                                  explicar y no hay forma de comprobar si ha
                                  entendido el criterio. Si el producto es
                                  NO APTA por una certificacion de origen,
                                  nombrala aqui.

  nivel_riesgo                  : bajo | medio | alto
  preguntas_criticas            : 3-5 preguntas que DEBO hacer antes de ofertar
  observaciones                 : 1-2 frases de advertencia

FORMATO DE SALIDA: SOLO un objeto JSON valido, sin markdown, sin ```.
El objeto tiene que llegar COMPLETO: cierra todas las llaves y todos los
valores antes de terminar, no cortes a mitad de un campo, no dejes nada
despues del cierre final, no anadas comentarios ni texto explicativo.
Si no te queda espacio para todo, prefiere dejar una clave con su valor
por defecto antes que dejar el objeto a medias: un JSON a medias no se
puede leer y el aviso entero se pierde.
Las claves son exactamente:
{json.dumps(ESQUEMA, indent=2, ensure_ascii=False)}

Ejemplo, bidding 50 laptops:
{{"viable": true, "motivo_descarte": "",
  "producto": "Laptops para Answer Key Kiosks",
  "modelo_especifico": "Dell Latitude 5450",
  "unidad_medida": "EA", "cantidad_total": 50,
  "especificacion_tecnica_clave": "i5-1345U, 16GB RAM, 512GB SSD",
  "lugar_entrega": "Fort Huachuca / Arizona / UNITED STATES",
  "nsn": "", "numeros_parte": [], "fuente_aprobada": "",
  "empaque": "COMERCIAL", "entregas": ["Fort Huachuca, Arizona"],
  "notas_descarga": "", "cumple": [],
  "valor_contrato_usd": 66000,
  "precio_unitario_costo": 1200, "precio_unitario_mercado": 1249,
  "precio_unitario_oferta": 1320, "ganancia_por_unidad": 120,
  "costo_total_usd": 60000, "ganancia_total_usd": 6000,
  "margen_bruto_porcentaje": 9.1,
  "costo_factoring_usd": 2310, "margen_neto_porcentaje": 5.6,
  "precio_oferta_sugerido_usd": 66000,
  "facilidad_comercializacion": "OPORTUNIDAD COTS ALTA PROBABILIDAD",
  "motivo_facilidad": "Laptop de catalogo: se compra a CDW o Insight sin condiciones y con entrega en 5 dias.",
  "busquedas_distribuidores": ["Dell Latitude 5450 wholesale distributor usa"],
    "query_google_proveedores": "laptop dell latitude 5450 wholesale distributor usa",
  "distribuidores_candidatos": [
    {{"nombre": "McMaster-Carr", "tipo": "casa de catalogo industrial",
     "porque": "Stock enorme y envio el mismo dia; se paga al catalogo, no a precio de contrato.",
     "verificar": "McMaster-Carr laptops dell contact sales"}},
    {{"nombre": "CDW", "tipo": "mayorista IT para empresas",
     "porque": "Volumen grande y cuenta corporativa; buen precio en lotes de 50 en adelante.",
     "verificar": "CDW dell latitude business sales contact"}},
    {{"nombre": "Insight", "tipo": "mayorista IT",
     "porque": "Alternativa a CDW, util para tener dos cotizaciones en paralelo.",
     "verificar": "Insight dell laptop volume pricing contact"}}],
  "nivel_riesgo": "medio", "preguntas_criticas": ["..."], "observaciones": ""}}
(NOTA: ese ejemplo sale con margen neto bajo y por tanto seria viable=false.
 Sirve solo para mostrar la forma, no el resultado esperado.)

DATOS DE LA OPORTUNIDAD
  Titulo:        {opp.get('title', 'sin titulo')}
  Numero:        {opp.get('solicitationNumber', 'N/A')}
  NAICS:         {opp.get('naicsCode', 'N/A')}   (PSC: {opp.get('classificationCode', 'N/A')})
  Adjudicacion:  {opp.get('baseType', 'N/A')} / {opp.get('typeOfSetAsideDescription', 'sin set-aside')}
  Publicado:     {opp.get('postedDate', 'N/A')}
  Limite:        {opp.get('responseDeadLine', 'N/A')}
  Lugar entrega: {lugar}
  Enlace:        {opp.get('uiLink', '')}

DESCRIPCION OFICIAL
{descripcion if descripcion.strip() else "*** NO DISPONIBLE *** (SAM.gov respondio 404 'Description Not Found' para este aviso. Evalua SOLO con el titulo y los metadatos, y baja la certeza de tus estimaciones. Si el titulo no alcanza para saber si es producto fisico, marca viable=false.)"}{adjuntos_txt}{precios_txt}
""".strip()


def _extraer_json(texto: str) -> dict:
    """Tolerante: quita cercas de markdown y busca el primer objeto JSON.

    v5.2.1: la respuesta de la IA puede salir como ARRAY de objetos JSON (por
    ejemplo cuando se le evalua con un Synthetic Metadata Fallback y el modelo
    se desborda de formato). Se normaliza a dict tomando el primer elemento
    valido, ANTES de que el llamador haga .get() sobre una lista y reviente con
    "AttributeError: 'list' object has no attribute 'get'".
    """
    if not texto:
        raise GeminiError("Gemini devolvio respuesta vacia")
    limpio = texto.strip()
    limpio = re.sub(r"^```(?:json)?|```$", "", limpio, flags=re.MULTILINE).strip()
    datos = None
    try:
        datos = json.loads(limpio)
    except json.JSONDecodeError:
        datos = None
    if not isinstance(datos, dict) and isinstance(datos, list) and len(datos) > 0:
        datos = datos[0]
    if not isinstance(datos, dict):
        inicio = limpio.find("{")
        fin = limpio.rfind("}")
        if inicio == -1 or fin <= inicio:
            raise GeminiError(f"Gemini no devolvio JSON: {limpio[:300]}")
        try:
            datos = json.loads(limpio[inicio:fin + 1])
        except json.JSONDecodeError as e:
            raise GeminiError(f"JSON ilegible de Gemini: {e} | {limpio[:300]}")
    if not isinstance(datos, dict):
        raise GeminiError(
            f"Gemini devolvio JSON que no es un objeto: {type(datos).__name__} | {str(datos)[:300]}")
    return datos


# Fase 19: cuantas veces se vuelve a llamar cuando el modelo devuelve el
# JSON vacio, cortado o ilegible. Esto NO es politica de transporte (esa
# vive en gemini_conn: backoff, cambio de modelo, reintento sin
# thinking_budget). Aqui solo se reintenta el PARSEO, que es cuando el
# modelo se salto el formato o se quedo sin tokens para cerrar el objeto:
# un fallo del MODELO, no de la red, y que una segunda pasada suele arreglar.
REINTENTOS_JSON = 2


def _finish_reason(respuesta) -> str:
    """El finish_reason del primer candidato, o "desconocido".

    El SDK lo devuelve como enumerado, asi que se pasa a str para poder
    registrarlo tal cual. Es lo que distingue de un vistazo un corte por
    limite de tokens (MAX_TOKENS) de un cierre normal (STOP) o de un
    bloqueo de seguridad, que son tres cosas muy distintas para el usuario.
    """
    try:
        candidatos = getattr(respuesta, "candidates", None) or [None]
        motivo = getattr(candidatos[0], "finish_reason", None)
        return str(motivo) if motivo is not None else "desconocido"
    except Exception:
        return "desconocido"


def _consultar_json(llamar, max_reintentos: int = REINTENTOS_JSON):
    """
    Llama a Gemini (via el callable `llamar`) y devuelve
    (texto, modelo_usado, respuesta, datos) con el JSON ya parseado.

    Si el JSON sale vacio, incompleto o ilegible se vuelve a llamar hasta
    `max_reintentos` veces ANTES de rendirse. El caso real es el modelo
    cortado a mitad de un campo o escribiendo algo que no es JSON: la
    segunda pasada, con la misma config y temperatura 0, sale bien casi
    siempre, y sin esto el aviso entero se daba por perdido.

    Los fallos de TRANSPORTE (429/503/red) no se tocan aqui: suben tal cual
    hasta el except de analizar(), que es el que sabe contarlos y dar el
    aviso de cuota al usuario. Solo se reintenta lo que parsea mal.
    """
    ultimo_error = None
    for vuelta in range(max_reintentos + 1):
        texto, modelo_usado, respuesta = llamar()
        motivo = _finish_reason(respuesta)
        try:
            crudo = respuesta.text
        except Exception:
            crudo = ""
        if crudo is None:
            raise GeminiError(f"Gemini no genero contenido (finish_reason={motivo})")
        try:
            datos = _extraer_json(crudo)
        except GeminiError as err:
            ultimo_error = err
            if vuelta >= max_reintentos:
                raise
            log.warning(
                "JSON ilegible de Gemini (finish_reason=%s, modelo=%s, "
                "intento %d/%d): se vuelve a llamar. %s",
                motivo, modelo_usado, vuelta + 1, max_reintentos, err)
            continue
        if "MAX_TOKENS" in motivo:
            log.warning(
                "Gemini corto la respuesta por limite de tokens "
                "(finish_reason=%s, modelo=%s): subir GEMINI_MAX_OUTPUT_TOKENS",
                motivo, modelo_usado)
        return crudo, modelo_usado, respuesta, datos
    raise ultimo_error  # no alcanzable: el bucle siempre sale por arriba


def _num(valor):
    if valor in (None, "", "null", "N/A"):
        return None
    if isinstance(valor, (int, float)):
        return float(valor)
    limpio = re.sub(r"[^0-9.\-]", "", str(valor))
    try:
        return float(limpio)
    except ValueError:
        return None


def _corpus_pdf(opp: dict) -> str:
    """
    El texto de los PDFs adjuntos de este aviso, para el prompt.

    Nunca lanza y nunca devuelve basura. Sin adjuntos, sin clave, con la
    lectura apagada (config.PDF_EN_ANALISIS) o con la descarga caida,
    devuelve "" y el analisis sigue con la descripcion oficial, que es lo
    que hacia antes de la Fase 7.

    Se llama DENTRO de analizar y no en el escaner, a proposito: quien
    arma el prompt es quien sabe que le falta, y no hay una segunda
    ocasion para anadirle los pliegos.
    """
    if not getattr(config, "PDF_EN_ANALISIS", True):
        return ""
    try:
        import pdf_fetcher
        return pdf_fetcher.corpus_para_analisis(opp or {})
    except Exception as e:
        log.warning("analisis: no se pudieron leer los adjuntos (%s); se "
                    "sigue solo con la descripcion oficial", e)
        return ""


# La forma que queda en el analisis cuando no se pudo consultar nada. Se
# devuelve COMPLETA y no {}: quien la consuma (el prompt y la ficha) tiene
# una sola estructura que mirar, y "no hay historial de esta clase" es una
# respuesta, no un error que haya que tragarse.
_SIN_PRECIOS = {"sin_datos": True, "fuente": "USAspending.gov",
                "motivo": "no se consulto"}


def _precios_historicos(opp: dict, descripcion: str, corpus: str) -> dict:
    """
    El historial de adjudicaciones para ESTE aviso, para el prompt y para
    la ficha.

    Se llama DENTRO de analizar, entre los adjuntos y el prompt, y no en el
    escaner: quien arma el prompt es quien sabe que le falta, y aqui no hay
    una segunda ocasion para anadirle el mercado. Ademas el NSN muchas
    veces sale justamente del corpus de la Fase 7, que solo existe dentro
    de esta funcion.

    Nunca lanza. Con la consulta apagada (config.PRECIOS_HISTORICOS), sin
    codigo NSN ni PSC, sin httpx o con la API caida devuelve la forma
    vacia y el analisis sigue. Un servicio de terceros no puede tumbar un
    escaneo entero por no contestar.
    """
    if not getattr(config, "PRECIOS_HISTORICOS", True):
        return dict(_SIN_PRECIOS, motivo="consulta desactivada")
    try:
        import usaspending_client
        datos = usaspending_client.precios_del_aviso(opp or {},
                                                     descripcion or "",
                                                     corpus or "")
    except Exception as e:
        log.warning("analisis: no se pudo consultar el historial de precios "
                    "(%s); se sigue sin el bloque de mercado", e)
        return dict(_SIN_PRECIOS, motivo="consulta fallida")
    if not isinstance(datos, dict):
        return dict(_SIN_PRECIOS, motivo="respuesta ilegible")
    return datos


def _pliego_largo(opp: dict, descripcion: str) -> str:
    """
    El pliego COMPLETO, solo cuando la descripcion llego CORTADA.

    Es la bajada de la Fase 9 (pliego.texto_largo) y el condicion de aqui
    es deliberado: si lo que se tiene mide menos que
    config.MAX_CHARS_DESCRIPCION, la descripcion NO estaba cortada, y
    volver a pedirla seria pagar una peticion del tope diario por el
    mismo texto. Solo se paga cuando hay motivos para creer que hay mas
    texto abajo, que es justo cuando las clausulas que deciden el
    expediente (SUBSAFE, Nivel I, radiografia) estan.

    El coste queda ademas acotado: el escaner baja 40 descripciones por
    barrido, pero aqui solo se llama desde analizar(), que se ejecuta como
    mucho MAX_A_GEMINI veces, y cada bajada se cachea por noticeId +
    fecha de actualizacion.

    Nunca lanza y nunca aporta basura: con la lectura apagada, sin
    noticeId o con la API caida devuelve "" y el juicio se hace con la
    descripcion oficial mas los adjuntos, que es lo que habia antes.
    """
    if not getattr(config, "PLIEGO_LARGO_EN_ANALISIS", True):
        return ""
    if len(str(descripcion or "")) < config.MAX_CHARS_DESCRIPCION:
        return ""
    nid = (opp or {}).get("noticeId")
    if not nid:
        return ""
    try:
        import pliego
        return pliego.texto_largo(nid, opp or {})
    except Exception as e:
        log.warning("analisis: no se pudo bajar el pliego largo de %s (%s); "
                    "el diagnostico se hace con lo que ya se tiene", nid, e)
        return ""


def _historial_favorable(precios) -> bool | None:
    """
    Si la clase se compra, se compra seguido y no esta cayendo.

    None cuando no hay datos, y None NO es False: "no se pudo consultar"
    no es "el mercado esta mal", y penalizar lo primero por lo segundo
    lleva a descartar aviso por un fallo de red.
    """
    if not isinstance(precios, dict) or precios.get("sin_datos", True):
        return None
    try:
        premios = int(precios.get("premios") or 0)
    except (TypeError, ValueError):
        return None
    if premios < 3:
        return None
    return str(precios.get("tendencia") or "").upper() != "BAJA"


def _texto_de(opp: dict, descripcion: str, corpus: str) -> str:
    """
    El texto COMPLETO del que se lee el pliego. Nunca lanza.

    Existe porque tres sitios necesitan exactamente el mismo texto y no
    pueden permitirse discrepar: `_paquete_de` (que arma el paquete),
    `_diagnostico` (que juzga) y `_analizar` (que firma). Cada uno con su
    propia expresion de "uno a uno", el mismo pliego saldria leido dos
    veces distinto en un barrido con la cache del pliego a medias, y la
    firma de la Fase 23 estaria comparando textos que no son el mismo.
    """
    a = opp if isinstance(opp, dict) else {}
    return "\n\n".join(
        p for p in (
            str(descripcion or "").strip(),
            str(corpus or "").strip(),
            _pliego_largo(a, descripcion),
        ) if p
    )


def _firma_de(opp: dict, descripcion: str, corpus: str,
              paquete: dict | None = None) -> dict | None:
    """
    La firma de cambios de ESTE pliego, o None. Nunca lanza.

    `None` y no {}: sin firma no se compara nada, que es la forma de
    decir "no se pudo leer" sin que eso parezca un cambio.
    """
    try:
        import pliego
        return pliego.firma_cambios(_texto_de(opp, descripcion, corpus),
                                    paquete)
    except Exception as e:                        # pragma: no cover
        log.info("firma de cambios: no se pudo calcular (%s)", e)
        return None


def _dias_al_cierre(opp: dict) -> int | None:
    """
    Dias hasta el cierre, o None si el aviso no trae fecha utilizable.

    Se devuelve None (y no 999) cuando no hay fecha: la ausencia de una
    fecha no es "queda mucho tiempo", es "no se sabe", y meterla en una
    cuenta de "enmienda tardia" daria un si por un no.
    """
    try:
        import sam_api
        d = int(sam_api.dias_restantes(opp if isinstance(opp, dict) else {}))
    except Exception:                             # pragma: no cover
        return None
    return None if d >= 999 else d


def _paquete_de(opp: dict, descripcion: str, corpus: str) -> dict:
    """
    El paquete de LECTURA del pliego (Fase 22). Nunca lanza.

    Es el mismo texto que arma `_diagnostico` (descripcion + corpus +
    pliego largo) leido por `pliego.paquete_pliego`: cantidades
    cruzadas, enmiendas y entidades tecnicas. Se calcula una sola vez en
    `_analizar` y se pasa a los dos consumidores, para que el diagnostico
    y la ficha no puedan decir dos cosas distintas sobre el mismo
    documento.

    Si algo falla se devuelve la forma vacia completa: un paquete sin
    leer es un aviso sin pruebas, no un aviso roto.
    """
    try:
        import pliego
        return pliego.paquete_pliego(_texto_de(opp, descripcion, corpus))
    except Exception as e:
        log.info("paquete de pliego: no se pudo leer (%s); sale vacio", e)
    try:
        import pliego
        return pliego.paquete_pliego("")
    except Exception:                          # pragma: no cover
        return {
            "items": [], "logistica": {"ciudad": "", "estado": "", "zip": "",
                                       "fob": ""},
            "tiempos": {"cierre": "", "entrega_dias": None,
                        "entrega_texto": ""},
            "alertas": [], "resumen": "",
            "cantidad": {"qty_conflict": False, "detalle": "", "evidencia": "",
                         "fuentes": {}, "clins": 0, "suma_clins": None,
                         "resumen": None, "shipto": None, "dor": None},
            "enmiendas": {"hay": False, "sf30": False, "numeros": [], "max": 0,
                          "fecha": False, "texto": ""},
            "entidades": {"nsn": [], "pn": [], "cage": [], "marcas": [],
                          "jotfoc": False, "normas": []},
        }


def _analisis_previo(opp: dict) -> dict:
    """
    El analisis que ya tenemos de ESTE aviso, o {}. Nunca lanza.

    Se usa para una sola cosa y es la que importa: saber si la enmienda
    que acabamos de ver es POSTERIOR a nuestra ingesta inicial. Sin este
    comparativo solo se puede mirar el numero de la enmienda, que es una
    aproximacion; con el, es un hecho.

    `store` se importa dentro de la funcion y con try: este modulo no
    tiene por que saber que hay una base detras, y una base caida no
    puede tumbar el analisis de un aviso.
    """
    nid = str((opp or {}).get("noticeId") or "").strip()
    if not nid:
        return {}
    try:
        import store
        previo = store.leer_analisis_id(nid)
        return previo if isinstance(previo, dict) else {}
    except Exception:                          # pragma: no cover
        return {}


def _enmienda_posterior(opp: dict, enm: dict,
                        firma: dict | None = None) -> tuple[bool, str]:
    """
    Hay enmienda POSTERIOR a la ingesta inicial? (AMENDMENT_HOLD)

    Cuatro pruebas, de la mas fuerte a la mas debil, y las cuatro en este
    orden a proposito:

    0. (Fase 23) Teniamos analisis previo y la FIRMA del pliego cambio en
       enmiendas, cierre o texto: eso es un cambio REAL, medido sobre el
       documento y no sobre un numero. Es la prueba mas fuerte porque no
       depende de que el parser haya encontrado una "Amendment 0002": un
       cierre que se mueve sin que aparezca enmienda nueva cuenta, y un
       aviso que se reabrio con el mismo numero de enmienda tambien.
    1. Teniamos un analisis previo y el conjunto de enmiendas CRECIO:
       eso es, literalmente, una enmienda posterior a nuestra ingesta.
    2. Teniamos analisis previo y el conjunto NO cambio: no hay diff
       nuevo, y volver a marcarlo cada barrido seria re-alertar basura
       identica, que es justo lo que no se quiere.
    3. No hay analisis previo (primera vez que vemos el aviso): se juzga
       por el numero. `AMENDMENT_NUM_MIN` (2 por defecto) separa
       "Amendment 0001", que es casi siempre la primera modificacion que
       trae el propio posting, de una enmienda de verdad. El SF 30 y un
       cierre cambiado cuentan siempre.

    `firma` es opcional: sin ella la prueba 0 no existe y se cae
    directamente a las de siempre, que es el comportamiento anterior
    byte a byte.

    Devuelve (bandera, texto literal corto) y nunca lanza.
    """
    if not isinstance(enm, dict) or not enm.get("hay"):
        return False, ""
    try:
        minimo = int(getattr(config, "AMENDMENT_NUM_MIN", 2))
    except (TypeError, ValueError):            # pragma: no cover
        minimo = 2

    actual = set()
    for n in (enm.get("numeros") or []):
        try:
            actual.add(int(n))
        except (TypeError, ValueError):
            continue
    sf30 = bool(enm.get("sf30"))
    fecha = bool(enm.get("fecha"))
    maximo = max(actual) if actual else 0

    previo = _analisis_previo(opp)
    if previo:
        # --- Fase 23: la FIRMA, antes que el numero ---
        # Comparar el documento contra el documento que guardamos. Es la
        # unica prueba que no depende de haber encontrado un "Amendment":
        # un cierre que se mueve, o un texto que cambia de alcance, se
        # ven aqui aunque no exista enmienda nueva. Solo se compara si
        # las DOS firmas estan: sin la previa no hay diff que calcular,
        # y sin la actual no se pudo leer el pliego.
        try:
            import store as _store
            previa_firma = previo.get("firma_cambios")
            previa_firma = previa_firma if isinstance(previa_firma, dict) \
                else {}
            dif = _store.campos_de_firma(firma, previa_firma)
        except Exception:                         # pragma: no cover
            dif = []
        if dif:
            _que = ", ".join(
                {"enmiendas": "conjunto de enmiendas",
                 "cierre": "fecha de cierre",
                 "texto": "texto clave"}.get(c, c) for c in dif)
            return True, (f"cambio real desde la ultima ingesta: {_que}"
                          " (diff de firma, no solo de numero)")
        enm_previa = previo.get("enmiendas")
        enm_previa = enm_previa if isinstance(enm_previa, dict) else {}
        nums_previos = set()
        for n in (enm_previa.get("numeros") or []):
            try:
                nums_previos.add(int(n))
            except (TypeError, ValueError):
                continue
        nuevo = (actual - nums_previos) or (sf30 and not enm_previa.get("sf30"))
        if nuevo:
            faltan = ", ".join(f"{n:04d}" for n in sorted(nuevo))
            return True, (f"enmienda {faltan} posterior a la ingesta inicial"
                          + ("; SF 30" if sf30 else ""))
        # Analisis previo y sin novedad: no hay diff nuevo.
        return False, ""

    partes: list[str] = []
    if sf30:
        partes.append("SF 30")
    if maximo >= minimo:
        partes.append(f"Amendment {maximo:04d}")
    if fecha:
        partes.append("cierre cambiado")
    if not partes:
        return False, ""
    return True, ("; ".join(partes)
                  + " (sin registro previo: verificar el pliego vigente)")


def _senal_carga(texto: str) -> str:
    """
    La senal de carga pesada o voluminosa que aparece en el texto, o "".

    Devuelve la FRASE encontrada y no un booleano, porque el motivo de la
    reserva tiene que poder leerse en la ficha: "carga pesada
    'oversized'" explica de donde sale el descuento, "carga pesada" no.

    Se busca con limites de palabra, no por subcadena: un token "ltl" no
    tiene por que dispararse dentro de ninguna otra palabra, y una frase
    de dos palabras solo casaria si aparece entera.

    Nunca lanza: un patron mal formado cae al `in` de respaldo y un texto
    vacio devuelve "".
    """
    cuerpo = str(texto or "").lower()
    if not cuerpo.strip():
        return ""
    try:
        senales = getattr(config, "FRICCION_CARGA_SENALES", ()) or ()
    except Exception:                             # pragma: no cover
        senales = ()
    for frase in senales:
        patron = str(frase).strip().lower()
        if not patron:
            continue
        try:
            if re.search(r"(?<!\w)%s(?!\w)" % re.escape(patron), cuerpo):
                return patron
        except re.error:                          # pragma: no cover
            if patron in cuerpo:
                return patron
    return ""


def _reserva_friccion(pkg: dict, valor=None, texto: str = "",
                      dias_cierre: int | None = None) -> tuple[float, list[str]]:
    """
    La reserva de friccion sobre el margen ESTIMADO (Fase 22).

    El factoring (3,5%) es el UNICO coste fijo y conocido; el resto del
    margen de un intermediario se lo comen la friccion logistica y
    normativa, que no es un porcentaje fijo sino algo que se puede LEER
    del pliego: FOB Destination hay que transportarlo, IUID/DFARS hay que
    etiquetar y documentar, un plazo largo inmoviliza capital, y una
    enmienda obliga a rehacer la cotizacion.

    Devuelve (porcentaje, motivos). El porcentaje va limitado a
    `FRICCION_TOPE_PCT` para que la reserva no se come el margen entero:
    esto es un colchon, no un veto. `ganancia_neta_usd` y
    `margen_neto_porcentaje` NO se tocan (son los que cierran
    hard_reject, prioridad y el diamante); lo que sale aqui es
    `ganancia_neta_ajustada_usd` y `margen_neto_ajustado_pct`, que son
    los numeros que se ensenan y se juzgan a partir de ahora.

    Dos parametros nuevos, los dos opcionales y los dos con el mismo
    criterio: sin ellos la funcion cobra EXACTAMENTE lo de antes, que es
    lo que permite que la suite de la Fase 22 siga midiendo lo mismo.

        texto   el cuerpo del pliego, para ver la CARGA. El paquete no
                la trae: `logistica.fob` dice quien paga el flete, no
                cuanto pesa. Fob Destination sobre cajas de repuestos no
                cuesta lo mismo que sobre una paleta de 2 m3, y aplicar
                el mismo porcentaje a los dos es redondear hacia arriba
                en el mejor caso y mentir en el peor.
        dias_cierre   dias hasta el cierre. Solo se usa para la
                enmienda TARDIA, que es cuando rehacer la cotizacion
                cuesta mas: con el cierre a la vista, mover la fecha
                obliga a reofertar con poco margen de maniobra. None
                (sin fecha utilizable) no cobra nada: ausencia de dato
                no es dato. Se llama `dias_cierre` y no `dias` porque
                mas abajo ya hay un `dias` local, que es el de entrega;
                nombrarlo igual seria pisar el plazo logistico por
                detras de su espalda.

    Nunca lanza.
    """
    if not getattr(config, "FRICCION_MARGEN_ACTIVO", True):
        return 0.0, []
    d = pkg if isinstance(pkg, dict) else {}

    def _pct(nombre: str) -> float:
        try:
            v = float(getattr(config, nombre, 0.0) or 0.0)
        except (TypeError, ValueError):        # pragma: no cover
            return 0.0
        return max(0.0, v)

    pct = 0.0
    motivos: list[str] = []

    logistica = d.get("logistica") if isinstance(d.get("logistica"), dict) \
        else {}
    fob = str(logistica.get("fob") or "").strip().lower()
    # "Destination", "FOB Destination" o "fob destination" cuentan igual:
    # el lector de pliego guarda el grupo capturado con la primera letra
    # en mayuscula, y quien monto el paquete a mano puede traer la frase
    # entera. Que la comparacion dependa de la forma exacta seria dejar
    # el descuento al azar del formato.
    if "destination" in fob:
        v = _pct("FRICCION_FOB_DESTINO_PCT")
        if v:
            pct += v
            motivos.append(f"FOB Destination (+{v:g}%)")
        # --- Fase 23: el Destination cuesta mas con carga pesada ---
        # El mismo "FOB Destination" no mueve lo mismo si lo que hay que
        # mover es una caja de repuestos o una paleta de 2 m3. Se cobra
        # el extra solo encima de Destination: en Origin el flete ya lo
        # paga el vendedor y el intermediario no asume ese riesgo.
        v_carga = _pct("FRICCION_FOB_CARGA_PESADA_PCT")
        if v_carga:
            carga = _senal_carga(texto)
            if carga:
                pct += v_carga
                motivos.append(f"carga pesada/voluminosa '{carga[:26]}' "
                               f"(+{v_carga:g}%)")

    ent = d.get("entidades") if isinstance(d.get("entidades"), dict) else {}
    normas = [str(x).upper() for x in (ent.get("normas") or [])]
    if "IUID" in normas or "DFARS" in normas:
        v = _pct("FRICCION_IUID_DFARS_PCT")
        if v:
            pct += v
            motivos.append("IUID / DFARS (+%g%%)" % v)

    tiempos = d.get("tiempos") if isinstance(d.get("tiempos"), dict) else {}
    dias = tiempos.get("entrega_dias")
    try:
        dias_n = int(dias) if dias is not None else 0
    except (TypeError, ValueError):
        dias_n = 0
    tope_dias = int(getattr(config, "FRICCION_PLAZO_LARGO_DIAS", 60) or 60)
    if dias_n > 0 and tope_dias > 0 and dias_n >= tope_dias:
        v = _pct("FRICCION_PLAZO_LARGO_PCT")
        if v:
            pct += v
            motivos.append(f"plazo {dias_n} dias (+{v:g}%)")

    enm = d.get("enmiendas") if isinstance(d.get("enmiendas"), dict) else {}
    if enm.get("hay"):
        v = _pct("FRICCION_ENMIENDA_PCT")
        if v:
            pct += v
            motivos.append("enmienda pendiente (+%g%%)" % v)
        # --- Fase 23: enmienda TARDIA, con el cierre ya a la vista ---
        # Una modificacion cuando falta una semana para cerrar obliga a
        # rehacer la cotizacion y a reofertar con muy poco margen de
        # maniobra: es cuando la enmienda cuesta de verdad. Sin fecha
        # utilizable no se cobra nada, porque "no se sabe cuando cierra"
        # no es "cierra pronto".
        if dias_cierre is not None:
            try:
                umbral_t = int(getattr(config,
                                       "FRICCION_ENMIENDA_TARDIA_DIAS",
                                       7) or 0)
            except (TypeError, ValueError):       # pragma: no cover
                umbral_t = 7
            v_t = _pct("FRICCION_ENMIENDA_TARDIA_PCT")
            try:
                cierre_en = int(dias_cierre)
            except (TypeError, ValueError):       # pragma: no cover
                cierre_en = -1
            if v_t and umbral_t > 0 and 0 <= cierre_en <= umbral_t:
                pct += v_t
                motivos.append(f"enmienda con cierre a {cierre_en} dias "
                               f"(+{v_t:g}%)")

    tope = _pct("FRICCION_TOPE_PCT")
    if tope > 0 and pct > tope:
        motivos.append(f"tope de reserva {tope:g}% (iba por {pct:g}%)")
        pct = tope
    return round(pct, 3), motivos


def _referencia_vs_presupuesto(precios: dict, valor=None) -> dict:
    """
    Separa DOS numeros que no son el mismo y que antes se leian igual.

        usaspending_psc_median  lo que ha pagado el mercado por esta
                                clase en los ultimos 36 meses. Es una
                                REFERENCIA HISTORICA y nunca un
                                presupuesto: no dice cuanto pone el
                                gobierno en ESTA licitacion, ni cuanto
                                cuesta la pieza, porque USAspending
                                publica montos de contrato agregados y
                                no precios unitarios.
        estimated_igce          el presupuesto de ESTA licitacion: el
                                monto publicado en el aviso. Si no lo
                                publicaron, va None y se dice que no
                                esta publicado.

    La separacion es el requisito entero: con las dos cifras mezcladas
    en un solo campo, el margen se calculaba contra una media de
    contratos de tres anios y salia un porcentaje que no significaba
    nada.

    La clave lleva `_median` porque es la ranura de la referencia
    historica en el contrato de datos; el valor que hay de verdad en
    USAspending es `monto_medio_usd`, la MEDIA de montos de contrato de
    la clase, y `usaspending_es_presupuesto = False` es lo que impide
    leerla como IGCE aunque alguien solo mire la clave.
    """
    ref = None
    fuente = "USAspending.gov - monto medio de contrato por clase (36 meses)"
    try:
        ref = _num((precios or {}).get("monto_medio_usd"))
    except Exception:                          # pragma: no cover
        ref = None

    presupuesto = None
    if valor:
        try:
            v = float(valor)
            presupuesto = v if v > 0 else None
        except (TypeError, ValueError):
            presupuesto = None

    if presupuesto is not None:
        igce_fuente = "publicado en el aviso"
    else:
        igce_fuente = "sin presupuesto publicado (evaluar cotizacion)"

    return {
        "usaspending_psc_median": ref,
        "usaspending_psc_median_fuente": fuente if ref is not None else "",
        "usaspending_es_presupuesto": False,
        "estimated_igce": presupuesto,
        "igce_fuente": igce_fuente,
    }


def _diagnostico(opp: dict, descripcion: str, corpus: str, *,
                 unidad: str = "", monto=None, margen_neto=None,
                 precios=None, paquete: dict | None = None) -> dict:
    """
    El juicio de friccion y viabilidad (Fase 9), ya en su forma JSON.

    Va en el analisis y NO solo en el mensaje, por la misma razon que los
    escenarios y el historial de precios de la Fase 8: quien lo guarde, lo
    reenvie o lo reabra no tiene que volver a montarlo, y la ficha y el
    registro no pueden decir dos cosas distintas.

    Aqui NO se juzga con Gemini. Los hechos los extrae el modelo (eso ya
    hace) y las reglas las aplica friction_engine en Python, igual que
    hace complejidad.py con la bandera de complejidad: un veredicto que
    sale de un modelo no se puede reproducir, no se puede testear, y una
    noche la misma licitacion saldria candidata y a la siguiente
    rechazada.

    Si algo falla devuelve {} y no una excepcion: un analisis sin
    diagnostico es una ficha sin bloque y con el RFQ habilitado, que es
    lo que pasaba antes de la Fase 9. Un KeyError en la ficha por una
    clave que un registro antiguo no trae seria un fallo sin motivo.
    """
    try:
        import friction_engine
        a = opp if isinstance(opp, dict) else {}
        # Mismo texto que arman `_paquete_de` y `_analizar`, sacado de la
        # MISMA funcion (Fase 23): con tres expresiones distintas el
        # mismo pliego saldria leido dos veces distintas y la firma estaria
        # comparando textos que no son el mismo texto.
        texto = _texto_de(a, descripcion, corpus)
        # --- Fase 22: lo que el parser determinista ya sabia ---
        # El paquete viene de fuera si quien llama lo calculo (es el
        # caso real: `_analizar` lo calcula una vez y lo comparte); si
        # llega vacio se calcula aqui, para que las llamadas directas
        # de la suite sigan recibiendo el diagnostico completo.
        pkg = paquete if isinstance(paquete, dict) and paquete else _paquete_de(
            a, descripcion, corpus)
        cant = pkg.get("cantidad") if isinstance(pkg.get("cantidad"), dict) \
            else {}
        enm = pkg.get("enmiendas") if isinstance(pkg.get("enmiendas"), dict) \
            else {}
        # --- Fase 23: la firma con la que se compara este pliego ---
        # Se calcula aqui con el MISMO texto y el MISMO paquete que van a
        # salir en el analisis, para que el diff que se juzga abajo sea el
        # diff de exactamente el documento que se esta guardando.
        firma = _firma_de(a, descripcion, corpus, pkg)
        enm_hay, enm_texto = _enmienda_posterior(a, enm, firma)
        contexto = friction_engine.Contexto(
            titulo=str(a.get("title") or ""),
            agencia=str(a.get("fullParentPathName") or ""),
            set_aside=str(a.get("typeOfSetAsideDescription")
                          or a.get("typeOfSetAside") or ""),
            unidad=unidad,
            limite=a.get("responseDeadLine") or None,
            monto=monto,
            margen_neto=margen_neto,
            historial_favorable=_historial_favorable(precios),
            naics=str(a.get("naicsCode") or ""),
            psc=str(a.get("classificationCode") or ""),
            qty_conflict=bool(cant.get("qty_conflict")),
            evidencia_qty=str(cant.get("detalle") or "")
            or str(cant.get("evidencia") or ""),
            enmienda=bool(enm_hay),
            enmienda_texto=str(enm_texto or enm.get("texto") or ""),
        )
        salida = friction_engine.evaluar(texto, contexto).a_dict()
        # La lectura viaja con el juicio, para que Telegram y el registro
        # no tengan que recomputarla ni discrepar sobre el mismo pliego.
        salida["pliego"] = pkg
        return salida
    except Exception as e:
        log.warning("analisis: el motor de friccion no pudo evaluar (%s); "
                    "el aviso sale sin diagnostico", e)
        return {}


def _diamante(opp: dict, descripcion: str, valor=None,
              margen_neto=None) -> dict:
    """
    La capa de OPORTUNIDAD (Fase 12), paralela a la de RIESGO.

    `_diagnostico` responde "que tan peligroso es atravesar este pliego";
    esta responde "que tan rentable y simple es venderlo". Son dos
    preguntas, y por eso el resultado se guarda AL MISMO NIVEL en el
    analisis y no dentro de `diagnostico`: meterlo ahi seria decir que el
    diamante es un subtipo del juicio de friccion, y ademas obligaria a
    tocar el dataclass congelado de friction_engine, que es justo lo que
    no se puede tocar sin romper la suite.

    El paquete de texto se monta AQUI y se desecha al salir: 15.000
    caracteres de PDF no van a guardarlos en el analisis ni en SQLite,
    que es donde estarian en cuatro copias por barrido. Lo que viaja es
    el veredicto, no la prueba.

    Las dos cifras no las trae el aviso y no se inventan: el presupuesto
    ya salio del analisis (`valor`) y la ganancia es valor x margen. Si
    falta cualquiera de los dos, diamond_engine falla cerrado y devuelve
    no diamante, que es lo que toca.

    NUNCA lanza: si algo falla, el aviso sale sin diamante, igual que sale
    a veces sin diagnostico.
    """
    try:
        import pliego
        import diamond_engine

        nid = str((opp or {}).get("noticeId") or "")
        datos = pliego.pliego_data(nid, opp, descripcion)

        try:
            monto = None if valor is None else float(valor)
        except (TypeError, ValueError):
            monto = None
        try:
            neto = None if margen_neto is None else float(margen_neto)
        except (TypeError, ValueError):
            neto = None
        if monto is not None and monto > 0:
            datos["presupuesto_usd"] = monto
        if neto is not None and monto is not None and monto > 0:
            datos["margen_neto"] = neto
            datos["ganancia_neta_usd"] = monto * neto / 100.0

        return diamond_engine.evaluate_diamond(opp or {}, datos)
    except Exception as e:
        log.warning("analisis: el motor de diamantes no pudo evaluar (%s); "
                    "el aviso sale sin diamante", e)
        return {"is_diamond": False, "motivo": "no se pudo evaluar",
                "exclusiones": [], "razones": [], "bonos": [],
                "descartado_en": ""}


def _bloqueo_duro(opp: dict, descripcion: str, a: dict) -> str:
    """
    El bloqueo duro previo a la notificacion (Fase 13), o "" si pasa.

    OJO CON EL NOMBRE: `_bloqueo` YA ESTABA USADO en este modulo, linea 39,
    como `threading.Lock()` que serializa `_get_cliente`. Definir aqui una
    funcion llamada `_bloqueo` la sombrea, `with _bloqueo:` del linea 112
    recibe una funcion en vez del lock, y verificar_api() revienta con
    TypeError. No es un nombre cualquiera: es el lock.

    Se calcula AQUI y no en el escaner por una razon sencilla: este es el
    unico sitio donde el texto ya esta en la mano. El escaner solo tiene
    el analisis normalizado, que no trae la descripcion entera ni el
    extracto del PDF, y sin esos dos no se barre una clausula que este 40
    caracteres mas abajo del resumen.

    Ademas el paquete ya lo pidio `_diamante` dos lineas mas arriba, asi
    que esto es una lectura de cache, no una descarga nueva. Y el paquete
    se desecha aqui igual que alla: 15.000 caracteres de texto no se
    guardan en el analisis ni en SQLite, lo que viaja es el veredicto.

    NUNCA lanza: si el pliego no se puede leer, el bloqueo sigue
    funcionando con titulo y descripcion, que es la parte que no depende
    de la red.
    """
    try:
        import hard_reject
    except Exception as e:
        log.warning("analisis: no se pudo cargar el bloqueo duro (%s); "
                    "el aviso sale sin evaluar", e)
        return ""

    # `a` es el analisis recien construido, pero esto es una puerta de
    # salida: si llega algo que no es un dict, se evalua como vacio y
    # hard_reject lo bloquea, que es lo que toca. Lo que NO puede pasar es
    # que un AttributeError de aqui se convierta en un aviso sin evaluar
    # por el camino contrario.
    if not isinstance(a, dict):
        a = {}
    partes = [str(a.get("title") or ""), str(descripcion or "")]
    try:
        import pliego
        nid = str((opp or {}).get("noticeId") or "")
        datos = pliego.pliego_data(nid, opp, descripcion)
        # Los DOS extractos, a proposito: full_text_head se come el tope
        # con la descripcion y el pliego, y una clausula del PDF que este
        # mas abajo solo cabe en pdf_excerpt. Mirar uno solo deja pasar
        # exactamente el caso que la Fase 12 vino a arreglar.
        partes.append(str(datos.get("full_text_head") or ""))
        partes.append(str(datos.get("pdf_excerpt") or ""))
    except Exception as e:
        log.warning("analisis: no se pudo leer el texto del pliego para el "
                    "bloqueo duro de %s (%s)",
                    str((opp or {}).get("noticeId"))[:12], e)

    return hard_reject.motivo_bloqueo(a, "\n".join(partes))


def _multiplicador_flete(lugar) -> float:
    """
    1.0 para entrega en el CONUS, `FLETE_MULTIPLICADOR_TERRITORIO` para
    Alaska, Hawaii y los territorios.

    Se mira el LUGAR DE ENTREGA, no el pais del aviso: la pregunta es
    cuanto cuesta mover la caja hasta donde la piden, y esa es una
    direccion, no una nacionalidad. Un aviso que se entrega en Honolulu
    cuesta el doble de mover que el mismo aviso entregado en Albuquerque,
    aunque los dos sean de una agencia estadounidense.

    Un lugar vacio o ilegible devuelve 1.0: sin destino no hay motivo para
    castigar, y el porcentaje base ya esta aplicado.
    """
    texto = str(lugar or "")
    if not texto.strip():
        return 1.0
    try:
        segmentos = [s.strip().upper() for s in re.split(r"[/,;|\n]+", texto)]
        # Codigos de dos letras como segmento propio ("Honolulu / HI / USA").
        # Se exige ser un segmento entero: "AK" suelto dentro de un numero
        # de parte no es Alaska.
        if any(s in ("AK", "HI", "PR", "GU", "VI", "AS", "MP") for s in segmentos):
            return config.FLETE_MULTIPLICADOR_TERRITORIO
        plano = re.sub(r"\s+", " ", re.sub(r"[^A-Z0-9 ]+", " ", texto.upper()))
        if re.search(r"\b(?:ALASKA|HAWAII|PUERTO RICO|GUAM|VIRGIN ISLANDS?"
                     r"|AMERICAN SAMOA|NORTHERN MARIANA)\b", plano):
            return config.FLETE_MULTIPLICADOR_TERRITORIO
    except Exception:
        return 1.0
    return 1.0


def analizar(
    opp: dict,
    descripcion: str,
    lugar: str = "",
    continuar=None,
    degradado: bool = False,
    puntos: int | None = None,
) -> dict:
    """
    Devuelve el analisis ya normalizado.
    Lanza GeminiError si la API falla (NUNCA confunde fallo con "no viable").

    `continuar` es un callback opcional que devuelve bool. Se consulta antes
    de cada intento: en False, la funcion se rinde al instante, sin llamar a
    Google y sin esperar. Lo usa el escaner para propagar el cortacircuitos:
    cuando un hilo recibe un 429, los demas se enteran por aqui en vez de
    descubrir por su cuenta el mismo 429 y dormir cada uno lo suyo.

    `degradado` marca el analisis como salido de un Synthetic Metadata
    Fallback: la descripcion oficial no pudo descargarse y se evaluo con los
    metadatos del aviso. Las cifras financieras que salgan de ahi son de una
    fuente degradada, no de la licitacion.

    `puntos` es el puntaje que filters.puntuar dio al aviso ANTES de llamar
    a la IA (Fase 15, requisito 3). No se recalcula aqui: se pasa ya
    calculado porque el escaner lo tiene y volver a puntuarlo dentro daria
    dos cuentas distintas para el mismo aviso. Se guarda en
    `a["puntaje_comercial"]` y es con lo que hard_reject decide si un
    aviso SIN presupuesto publicado merece salir. Opcional: sin el, los
    avisos sin monto siguen bloqueados por fallo cerrado, que es el
    comportamiento de siempre.
    """
    # La llamada sale por gemini_conn. La politica de TRANSPORTE (backoff,
    # cambio de modelo, el reintento sin thinking_budget) vive ahi, para
    # que /pdf y el barrido hagan lo mismo ante un 503.
    #
    # Y aqui se queda ademas el reintento de PARSEO (Fase 19): si el
    # modelo devuelve el JSON vacio, cortado o ilegible, _consultar_json
    # vuelve a llamar dos veces antes de rendirse. Ese fallo es del MODELO,
    # no de la red, y reintentarlo dentro del nucleo solo lo repartiria entre
    # /pdf, el barrido y el analisis sin que nadie supiera por que.
    #
    # Lo que SI se queda aqui es el TEXTO PARA EL USUARIO, que es de este
    # modulo y de ningun otro: el aviso largo que explica cuantos modelos se
    # quedaron sin cuota, cuantos solo saturados, y que el aviso no se marca
    # como visto para que el proximo barrido lo recoja. El nucleo devuelve los
    # datos; el que los cuenta sigue siendo quien debe saber a quien le habla.
    #
    # _get_cliente() se sigue usando, y es a proposito: seis suites sustituyen
    # ESA funcion para meter su doble. Si la llamada se fabricara su propio
    # cliente, esas seis dejarian de probar nada y seguirian en verde.
    cliente = _get_cliente()
    # Los pliegos van al prompt, no a la descripcion: la descripcion es lo
    # que SAM.gov escribe, y el adjunto es lo que el comprador publico. El
    # modelo recibe las dos fuentes separadas para poder saber de donde
    # sale cada codigo.
    corpus = _corpus_pdf(opp)
    # El mercado va DESPUES de los adjuntos, por el mismo motivo: la Fase 7
    # puede ser la que descubre el NSN, y sin ese NSN no hay clase por la
    # que consultar. Son tres fuentes separadas (lo que pide el comprador,
    # el pliego, lo que ha pagado el gobierno) y el prompt las presenta
    # como tales.
    precios = _precios_historicos(opp, descripcion, corpus)
    prompt = _construir_prompt(opp, descripcion,
                               lugar or filters.lugar_de_entrega(opp),
                               corpus, precios)

    # El 503 es por MODELO, no por la cuenta. Medido el 28-sep-2026:
    #   gemini-3.8-flash  OK 5,1s        gemini-3.6-flash    OK 4,2s
    #   gemini-3.7-flash  503 saturado    gemini-3.5-flash   OK 26,1s
    # Por eso se prueban alternativas en vez de esperar: los picos duran
    # minutos y hay modelos libres casi siempre.
    cola = [config.GEMINI_MODEL] + [
        m for m in config.GEMINI_MODELES_ALTERNATIVOS
        if m and m != config.GEMINI_MODEL
    ]

    import gemini_conn

    def _llamar_ia():
        """La llamada a Gemini, tal cual. _consultar_json la vuelve a
        invocar si el modelo devuelve el JSON vacio, cortado o ilegible."""
        return gemini_conn.consultar_gemini_con_fallback(
            prompt,
            contrato=(opp or {}).get("solicitationNumber", ""),
            thinking_budget=config.GEMINI_THINKING_BUDGET,
            config_extra={
                "temperature": config.GEMINI_TEMPERATURE,
                "response_mime_type": "application/json",
                "max_output_tokens": config.GEMINI_MAX_OUTPUT_TOKENS,
            },
            cola=cola,
            respaldo=config.GEMINI_MODELO_RESPALDO,
            # OJO: esto son intentos POR MODELO, no el total de la cola.
            # Antes un solo bucle recorria los dos, asi que el numero grande
            # (len(cola)+1) servia para que cuadrase. Pasado tal cual aqui
            # multiplicaba: 6 modelos x 7 intentos x (2+4+8+16+32+64) son
            # horas de sueño, y test_resiliencia se colgaba a los 900s.
            max_intentos=config.MAX_REINTENTOS,
            esperar=time.sleep,
            continuar=continuar,
            cliente=cliente,
            devolver_respuesta=True,
            modulo="gemini_analyzer",
        )

    try:
        # El texto, el modelo y el JSON parseado salen de aqui, con los
        # reintentos de JSON ya aplicados. Lo que sigue abajo no cambia.
        (texto, modelo_usado,
         respuesta, datos) = _consultar_json(_llamar_ia)
    except gemini_conn.ErrorDeCadena as cadena:
        # El nucleo devuelve la EVIDENCIA, no el mensaje. Aqui se cuenta.
        ya_probados = cadena.modelos_de("429")
        saturados = cadena.modelos_de("503") + cadena.modelos_de("red")
        incompatibles = cadena.modelos_de("400") + cadena.modelos_de("404")
        texto_err = cadena.texto_ultimo()

        # Fase 16: la causa se decide AQUI, desde la evidencia, y viaja en la
        # propia excepcion. El escaner no vuelve a mirar el texto: mira
        # `causas` y solo abandona el lote si esta el 429 DIARIO.
        causas_lista = gemini_conn.causas_de_eventos(cadena.eventos,
                                                     cadena.motivo)

        if any(e.get("clase") == "401" for e in cadena.eventos):
            raise GeminiError(
                "Google respondio 401: no reconoce GEMINI_API_KEY como "
                "credencial valida para la API de Gemini.\n"
                "1. La clave se copio incompleta (~53 caracteres con un punto; "
                "un solo caracter mal da 401). Copiala con el boton de copiar.\n"
                "2. La clave tiene restriccion de IP. Render usa IPs dinamicas, "
                "asi que una clave restringida a tu IP local falla ahi.\n"
                "3. La API Generative Language no esta habilitada.\n"
                "Verificalo sin escribirla: python probar_clave.py",
                causa=gemini_conn.CAUSA_CREDENCIAL,
                causas=causas_lista,
            ) from cadena.ultimo

        # SOLO si hubo un 429 diario. Antes entraba aqui con cualquier 429,
        # incluido el de ritmo, que se cura esperando unos segundos y no
        # merece ni el aviso de facturacion ni el corte del barrido.
        if (ya_probados and len(ya_probados) >= len(cola)
                and gemini_conn.CAUSA_CUOTA_DIARIA in causas_lista):
            raise GeminiError(
                "Se agotaron TODOS los modelos de la lista (429).\n"
                "Tu clave SI funciona: esto es el tope del plan gratis, no "
                "un error del codigo. Se reinicia a las 00:00 del "
                "Pacifico (~03:00 hora de Chile).\n"
                + _detalle_de_cuota(texto_err)
                + _modelos_sin_cuota(ya_probados)
                + "\n\nCOMO SOLUCIONARLO\n"
                "   1. Activa facturacion en https://aistudio.google.com "
                "(Settings > Billing). Eso quita el tope gratis de "
                f"{config.PRESUPUESTO_GEMINI_DIARIO}/dia y el bot puede "
                "analizar todo lo que encuentre. Con flash cuesta "
                "centimos.\n"
                "   2. Si no quieres pagar, baja "
                f"PRESUPUESTO_GEMINI_DIARIO (hoy "
                f"{config.PRESUPUESTO_GEMINI_DIARIO}) y acepta fewer "
                "licitaciones al dia.\n"
                "   3. O usa otra cuenta de Google con su propia cuota.\n"
                "Nada se pierde: los avisos NO se marcan como vistos, "
                "asi que lo que no alcanzo queda pendiente para el "
                "proximo barrido.",
                causa=gemini_conn.CAUSA_CUOTA_DIARIA,
                causas=causas_lista,
            ) from cadena.ultimo

        if incompatibles and len(incompatibles) >= len(cola):
            raise GeminiError(
                "Ningun modelo de la lista acepta la peticion (400 "
                "INVALID_ARGUMENT): " + "; ".join(
                    "%s: no acepta la peticion" % m for m in incompatibles)
                + ".\nNo es tu clave ni un problema de cuota. Suele ser que el "
                "modelo no admite alguna opcion de la config. Prueba: "
                "python sondear_modelos.py",
                causa=gemini_conn.CAUSA_MODELOS_INVALIDOS,
                causas=causas_lista,
            ) from cadena.ultimo

        raise GeminiError(
            "Ningun modelo de la lista sirve ahora mismo.\n"
            "   · " + _etiqueta_bloque_429(causas_lista) + ": "
            + (", ".join(dict.fromkeys(ya_probados)) or "ninguno")
            + "\n   · Sin respuesta (503): "
            + (", ".join(dict.fromkeys(saturados)) or "ninguno")
            + "\n   · No aceptan la peticion: "
            + (", ".join(dict.fromkeys(incompatibles)) or "ninguno")
            + "\n\n" + _parrafo_de_causa(causas_lista),
            causa=causas_lista[0],
            causas=causas_lista,
        ) from cadena.ultimo

    if modelo_usado != config.GEMINI_MODEL:
        log.info("Va con %s: el de verdad iba saturado", modelo_usado)

    # `texto`, `respuesta` y `datos` ya vienen de _consultar_json, que es
    # quien lee .text, quien deja el finish_reason en el log y quien
    # reintenta si el modelo se queda a mitad del objeto. Aqui no se
    # parsea nada mas: si el JSON no salio, ya se ha vuelto a llamar las
    # veces que tocan y el error que sube es el ultimo de verdad.

    if not isinstance(datos.get("viable"), bool):
        raise GeminiError(f"Gemini no devolvio el campo booleano 'viable': {texto[:200]}")

    # --- Lo que la IA dice ---
    cantidad = _num(datos.get("cantidad_total"))
    pu_costo = _num(datos.get("precio_unitario_costo"))
    pu_oferta = _num(datos.get("precio_unitario_oferta"))
    pu_mercado = _num(datos.get("precio_unitario_mercado"))
    valor = _num(datos.get("valor_contrato_usd"))

    # --- Lo que se recalcula aqui ---
    # Se desconfia de los totales: si vienen mal, la ficha ensena al cliente
    # una economia que no existe. Con cantidad y precio unitario se rehace
    # toda la cuenta, que es ademas la que el usuario revisa.
    #
    # --- Flete / entrega (Fase 15, requisito 3) ---
    # Se calcula ANTES de las dos ramas porque las dos lo necesitan, y con
    # la misma base que el factoring: el precio ofertado. Si no hay valor
    # no hay flete que descontar, y entonces la cuenta queda exactamente
    # como antes -sin valor no hay nada que restar, que es ademas lo que
    # dispara la rama de presupuesto no publicado mas abajo.
    _lugar_flete = str(datos.get("lugar_entrega") or lugar or "")
    _mult_flete = _multiplicador_flete(_lugar_flete)
    flete = (valor * config.FLETE_PCT * _mult_flete) if valor else None
    if flete:
        log.info(
            "Flete estimado para %s: %.2f%% sobre %.2f = %.2f (x%s por destino)",
            str(opp.get("noticeId"))[:8], config.FLETE_PCT * 100, valor, flete,
            _mult_flete,
        )

    if cantidad and cantidad > 0 and pu_costo and pu_oferta:
        if not valor:
            valor = pu_oferta * cantidad
        ganancia_unidad = pu_oferta - pu_costo
        costo_total = pu_costo * cantidad
        ganancia_total = ganancia_unidad * cantidad
        margen_bruto = (ganancia_total / valor * 100) if valor else None
        factoring = valor * config.FACTORING_PCT if valor else None
        # En esta rama `valor` siempre acaba siendo positivo, asi que
        # factoring y flete llegan juntos o ninguno de los dos.
        ganancia_neta = ((ganancia_total - factoring - flete)
                         if factoring is not None else None)
        margen_neto = (ganancia_neta / valor * 100) if valor and ganancia_neta is not None else None
    else:
        # Sin unidades no se puede hacer la cuenta por unidad: se usa lo que
        # haya dado la IA y se marca como poco verificable (Fase 14).
        ganancia_unidad = None
        costo_total = _num(datos.get("costo_total_usd"))
        ganancia_total = _num(datos.get("ganancia_total_usd"))
        margen_bruto = _num(datos.get("margen_bruto_porcentaje"))
        factoring = valor * config.FACTORING_PCT if valor else _num(datos.get("costo_factoring_usd"))
        # Fase 14: esta rama devolvia `ganancia_total_usd` como si fuera
        # neta. Era la bruta, con el factoring sin descontar, y con ella se
        # decidia el orden de salida y se cruzaba el umbral de hard_reject:
        # un aviso de $8.000 brutos entraba como si fueran $8.000 netos y
        # encima encabezaba la lista. Se descuenta aqui con el mismo
        # criterio que la rama de arriba.
        if ganancia_total is not None and factoring is not None:
            # Fase 15: el flete entra en la misma linea. Sin valor no hay
            # flete (`flete` es None) y se resta 0, que es lo que toca: lo
            # que no se puede calcular no se inventa, y el umbral de
            # hard_reject sigue pidiendo la neta completa igual que antes.
            ganancia_neta = ganancia_total - factoring - (flete or 0.0)
        else:
            ganancia_neta = None
        if valor and ganancia_neta is not None:
            # El margen se recalcula en vez de tomarse tal cual de la IA,
            # que es exactamente el numero que en el caso de arriba estaba
            # inventado.
            margen_neto = ganancia_neta / valor * 100
        else:
            # Sin valor no hay margen que calcular. La que dio la IA queda
            # como unica referencia, y por eso esta estimacion sale marcada
            # de baja certeza mas abajo.
            margen_neto = _num(datos.get("margen_neto_porcentaje"))

    # --- Presupuesto publicado o no (Fase 15, requisito 3) ---
    #
    # La pregunta es "¿el GOBIERNO puso monto en el aviso?", no "¿pudimos
    # calcular una ganancia?". Son cosas distintas y de eso depende el
    # motivo que hard_reject devuelve: si el monto esta publicado y no se
    # pudo calcular, el fallo es de estimacion y se bloquea; si el monto no
    # esta publicado, no hay nada que calcular y manda el puntaje comercial.
    #
    # Se miran las TRES fuentes que pueden traerlo, y basta una: el texto
    # de la descripcion, el campo `value` del search, y la propia estimacion
    # de la IA. Si ninguna dice nada, es que no lo publicaron.
    # Cualquier excepcion deja `True`, que es el fallo cerrado de siempre:
    # sin dato no se afirma que el presupuesto falta.
    presupuesto_publicado = True
    try:
        _monto_publicado, _ = filters.valor_declarado(str(descripcion or ""))
        presupuesto_publicado = _monto_publicado is not None
        if not presupuesto_publicado:
            try:
                _v_opp = float(str((opp or {}).get("value") or 0) or 0)
            except (TypeError, ValueError):
                _v_opp = 0.0
            presupuesto_publicado = _v_opp > 0
    except Exception as e:
        log.info("presupuesto: no se pudo determinar si esta publicado (%s)", e)
        presupuesto_publicado = True

    # El precio de oferta final, tal y como sale en la ficha, y la frase de
    # estrategia calculada con el. Se hacen aqui y no en la linea del return
    # porque la frase la necesitan los dos, y sacarla en el return hacia
    # imposible compararla con nada.
    oferta_final = _num(datos.get("precio_oferta_sugerido_usd")) or valor
    estrategia, _pct_descuento = calcular_estrategia_oferta(valor, oferta_final)
    if estrategia:
        log.info(
            "Estrategia calculada en Python para %s: %.2f%% de descuento",
            str(opp.get("noticeId"))[:8], _pct_descuento
            if _pct_descuento is not None else float("nan"),
        )

    # --- Certeza de la estimacion (Fase 14, requisito 2) ---
    # Se calcula aqui y no en el filtro porque las cuatro preguntas solo se
    # pueden responder con el analisis ya montado: si la cuenta salio del
    # recalculo o de la IA, que codigos trajo el aviso, y que descuento
    # salio de la estrategia de arriba.
    _recalculado = bool(cantidad and cantidad > 0 and pu_costo and pu_oferta)
    _tiene_codigo = bool(_nsn(datos.get("nsn"))) or bool(
        _lista(datos.get("numeros_parte")))
    _tiene_detalle = bool(str(
        datos.get("especificacion_tecnica_clave") or "").strip())
    certeza_financiera, certeza_motivos = _certeza_financiera(
        _recalculado, _tiene_codigo, _tiene_detalle, _pct_descuento)
    if certeza_motivos:
        log.info(
            "Certeza financiera %s para %s: %s", certeza_financiera,
            str(opp.get("noticeId"))[:8], "; ".join(certeza_motivos))

    # --- Fase 22: la LECTURA del pliego, calculada UNA sola vez ---
    #
    # Se calcula aqui y no dos veces abajo: el diagnostico y la ficha
    # tienen que mirar el MISMO documento, y dos llamadas independientes
    # a la cache del pliego son dos oportunidades de que discrepen en un
    # barrido con la API a medias.
    paquete = _paquete_de(opp, descripcion, corpus)

    # --- Fase 23: el mismo texto, leido una sola vez ---
    # Se reutiliza abajo para la FIRMA de cambios y para la reserva de
    # friccion. `_pliego_largo` se cachea por noticeId + fecha, asi que
    # la segunda llamada es un acierto de cache y no una bajada: lo que
    # no se puede permitir es que la firma y el paquete hayan leido dos
    # textos distintos en el mismo barrido.
    texto_completo = _texto_de(opp, descripcion, corpus)
    firma_cambios = _firma_de(opp, descripcion, corpus, paquete)

    # --- Fase 22: reserva de friccion sobre el margen estimado ---
    #
    # El factoring es el unico coste fijo; el resto (FOB Destination,
    # IUID/DFARS, plazo largo, enmienda) se LEE del pliego y se aparta.
    # `ganancia_neta_usd` y `margen_neto_porcentaje` quedan intactos:
    # contra ellos cierran hard_reject, prioridad y el diamante, y
    # cambiarlos aqui seria cambiar el filtro de negocio por detras de su
    # espalda. Lo nuevo son `ganancia_neta_ajustada_usd` y
    # `margen_neto_ajustado_pct`, que son los que se ensenan.
    reserva_pct, reserva_motivos = (0.0, [])
    try:
        reserva_pct, reserva_motivos = _reserva_friccion(
            paquete, valor, texto=texto_completo,
            dias_cierre=_dias_al_cierre(opp))
    except Exception as e:                     # pragma: no cover
        log.info("reserva de friccion: no se pudo calcular (%s)", e)
    reserva_usd = None
    if valor and reserva_pct:
        try:
            reserva_usd = float(valor) * reserva_pct / 100.0
        except (TypeError, ValueError):
            reserva_usd = None
    ganancia_ajustada = None
    if ganancia_neta is not None:
        ganancia_ajustada = ganancia_neta - (reserva_usd or 0.0)
    margen_ajustado = None
    if valor and ganancia_ajustada is not None:
        try:
            margen_ajustado = ganancia_ajustada / float(valor) * 100.0
        except (TypeError, ValueError, ZeroDivisionError):
            margen_ajustado = None
    if reserva_motivos:
        log.info(
            "Reserva de friccion %s%% (%s) para %s: margen neto %.1f%% -> "
            "ajustado %s", reserva_pct, "; ".join(reserva_motivos),
            str(opp.get("noticeId"))[:8], margen_neto or 0.0,
            f"{margen_ajustado:.1f}%" if margen_ajustado is not None else "?")

    # --- Fase 22: la referencia historica NO es el presupuesto ---
    ref_fin = _referencia_vs_presupuesto(precios, valor)

    # --- Fase 22: kill-list contextual de distribuidores ---
    #
    # Se decide AQUI, con el texto y las entidades del expediente ya
    # leidos, y no en Telegram: quitar un proveedor es una decision de
    # contenido y tiene que viajar en el analisis, igual que el
    # diagnostico. Con el pliego pidiendo fabricacion especial o norma
    # pesada, los mayoristas genericos se van y entran las pistas del
    # propio expediente (OEM, P/N, NSN, CAGE). Apagado con
    # KILL_LIST_ACTIVO = False es la lista de siempre, literal.
    kill = {"activo": False, "motivo": "", "senales": [], "genericos": [],
            "candidatos": _candidatos(datos.get("distribuidores_candidatos")),
            "pistas": []}
    try:
        import distribuidores as _dist
        entidades_pkg = paquete.get("entidades") \
            if isinstance(paquete.get("entidades"), dict) else {}
        kill = _dist.kill_list(
            texto="\n\n".join(
                p for p in (str(descripcion or "").strip(),
                            str(corpus or "").strip()) if p),
            entidades=entidades_pkg,
            candidatos=_candidatos(datos.get("distribuidores_candidatos")),
            producto=_limpiar_ia(datos.get("producto"))[:80],
        )
        if kill.get("activo"):
            log.info(
                "Kill-list activa para %s (%s); quitados: %s",
                str(opp.get("noticeId"))[:8], kill.get("motivo"),
                ", ".join(kill.get("genericos") or []) or "nada")
    except Exception as e:                      # pragma: no cover
        log.info("kill-list: no se pudo evaluar (%s); sale la lista de siempre",
                 e)

    # --- Diagnostico de friccion y viabilidad (Fase 9) ---
    #
    # Se calcula aqui y no en Telegram porque es un JUICIO con reglas, no
    # una presentacion: tiene que viajar en el analisis, y porque lo que
    # decide si el RFQ se redacta o no no puede vivir en el modulo que
    # pinta mensajes. Se hace al final porque necesita tres datos que solo
    # existen a estas alturas: el margen neto ya calculado, la unidad
    # normalizada y el historial de la Fase 8.
    unidad_medida = _limpiar_ia(datos.get("unidad_medida"))[:20].upper() or "EA"
    diagnostico = _diagnostico(opp, descripcion, corpus,
                               unidad=unidad_medida,
                               monto=valor,
                               margen_neto=margen_neto,
                               precios=precios,
                               paquete=paquete)
    # Fase 12: la capa de oportunidad, calculada aparte y con su propio
    # paquete de texto. `diagnostico` de arriba queda IDENTICO: si este
    # bloque revienta, el aviso sale con diagnostico y sin diamante.
    diamante = _diamante(opp, descripcion, valor=valor,
                         margen_neto=margen_neto)

    a = {
        "notice_id": opp.get("noticeId"),
        "viable": bool(datos["viable"]),
        "motivo_descarte": _limpiar_ia(datos.get("motivo_descarte"))[:300],
        # v5.2.0: resiliencia. Se marca cuando el analisis salio de un Synthetic
        # Metadata Fallback (la descripcion oficial no pudo descargarse) o cuando
        # la propia llamada llego sin texto. Los consumidores lo leen para saber
        # que las cifras financieras son de una fuente degradada, no oficial.
        "is_degraded": bool(degradado) or not bool(str(descripcion or "").strip()),
        "sin_descripcion": not bool(descripcion.strip()),
        "producto": _limpiar_ia(datos.get("producto"))[:400],
        "modelo_especifico": _limpiar_ia(datos.get("modelo_especifico"))[:120],
        "unidad_medida": unidad_medida,
        "cantidad_total": cantidad,
        "especificacion_tecnica_clave": _limpiar_ia(datos.get("especificacion_tecnica_clave"))[:700],
        "lugar_entrega": _limpiar_ia(datos.get("lugar_entrega")) or lugar or "No especificado",
        # --- Extraccion tecnica y de cumplimiento ---
        # Campos de LECTURA: lo que dice la descripcion o los adjuntos. Si
        # no esta escrito, va vacio. Un NSN o un P/N inventados hacen que
        # el distribuidor cotice una pieza equivocada, y esa es la unica
        # mentira que este bot no se permite.
        "nsn": _nsn(datos.get("nsn")),
        "numeros_parte": [_limpiar_ia(x)[:60]
                          for x in _lista(datos.get("numeros_parte"))][:6],
        "fuente_aprobada": _limpiar_ia(datos.get("fuente_aprobada"))[:120],
        "empaque": _empaque(datos.get("empaque")),
        "entregas": _direcciones(datos.get("entregas")),
        "notas_descarga": _limpiar_ia(datos.get("notas_descarga"))[:200],
        # Fase 17, perfil ideal ~$100k: marca "Brand-Name or Equal" y plazo
        # de entrega. Van al fichero porque son los dos datos con los que
        # el distribuidor decide si cotiza hoy; vacio si el aviso no los
        # trae, igual que nsn/numeros_parte.
        "marca_o_equal": _limpiar_ia(datos.get("marca_o_equal"))[:200],
        "plazo_entrega": _limpiar_ia(datos.get("plazo_entrega"))[:200],
        # Se guarda YA canonizado: solo pueden entrar los nombres del
        # vocabulario cerrado de complejidad.py. Guardar lo que el modelo
        # dijo con sus propias palabras seria dar por bueno algo que aun
        # no se ha entendido, y encima no se podria comprobar despues.
        "cumple": complejidad.canonizar(datos.get("cumple")),
        # Unidad
        "precio_unitario_costo": pu_costo,
        "precio_unitario_mercado": pu_mercado,
        "precio_unitario_oferta": pu_oferta,
        "ganancia_por_unidad": ganancia_unidad,
        # Totales
        "valor_contrato_usd": valor,
        "costo_total_usd": costo_total,
        "ganancia_total_usd": ganancia_total,
        "margen_bruto_porcentaje": margen_bruto,
        "costo_factoring_usd": factoring,
        "ganancia_neta_usd": ganancia_neta,
        "margen_neto_porcentaje": margen_neto,
        # --- Fase 22: el margen con la friccion apartada ---
        # Los dos de arriba NO cambian: son los que usan hard_reject,
        # prioridad y el diamante. Estos dos son el numero que se ensena
        # y el que se juzga a partir de ahora, con la reserva de friccion
        # (FOB Destination, IUID/DFARS, plazo largo, enmienda) descontada
        # de una vez.
        "reserva_friccion_pct": (None if not reserva_pct else reserva_pct),
        "reserva_friccion_usd": reserva_usd,
        "reserva_friccion_motivos": reserva_motivos,
        "ganancia_neta_ajustada_usd": ganancia_ajustada,
        "margen_neto_ajustado_pct": margen_ajustado,
        # --- Fase 22: referencia historica VS presupuesto del aviso ---
        # Dos numeros que NO son el mismo y que antes se leian igual.
        # `usaspending_psc_median` es lo que ha pagado el mercado por
        # esta clase en 36 meses (una REFERENCIA); `estimated_igce` es lo
        # que pone el gobierno en ESTA licitacion. Con la primera
        # tratada como presupuesto salian margenes contra una media de
        # tres anios, que es un numero sin sentido.
        **ref_fin,
        # La lectura determinista del pliego, para que Telegram y el
        # registro no la recomputen ni discrepen sobre el mismo documento.
        "pliego": paquete,
        # --- Fase 23: la FIRMA de ese mismo pliego ---
        # Tres hashes (enmiendas, cierre, texto) con los que se decide,
        # en el siguiente barrido, si un aviso descartado sigue siendo el
        # mismo aviso. Es el dato con el que `corte_por_friccion` deja de
        # confiar solo en el numero de enmienda, y con el que
        # `_enmienda_posterior` ve un cambio real aunque no haya
        # "Amendment" nuevo. None (y no {}) cuando no se pudo leer: sin
        # firma no se compara nada, que no es lo mismo que un cambio.
        "firma_cambios": firma_cambios,
        # --- Fase 15: flete, presupuesto publicado y puntaje comercial ---
        # Los tres viajan en el analisis por la misma razon que los
        # escenarios y el diagnostico: son datos con los que se DECIDE
        # (hard_reject) y con los que se EXPLICA (Telegram), y no pueden
        # depender de que alguien los vuelva a montar desde fuera.
        "costo_flete_usd": flete,
        "multiplicador_flete": _mult_flete,
        "presupuesto_publicado": bool(presupuesto_publicado),
        "nota_presupuesto": ("" if presupuesto_publicado else
                             "Presupuesto no publicado — Evaluar cotización"),
        # None (y no 0) cuando el escaner no paso el puntaje: un 0 seria
        # decir "puntaje cero", que es una afirmacion y no una ausencia.
        "puntaje_comercial": (None if puntos is None else int(puntos)),
        "precio_oferta_sugerido_usd": oferta_final,
        # --- Fase 14: certeza de la estimacion ---
        # Va en el analisis por la misma razon que los escenarios y el
        # diagnostico: es el dato con el que prioridad decide el orden de
        # salida, y no puede depender de que alguien lo vuelva a montar.
        # 'desconocida' no existe aqui porque este campo solo se escribe
        # desde _analizar; prioridad lo trata como "media", o sea sin
        # castigo, para que un registro legado no baje de golpe.
        "certeza_financiera": certeza_financiera,
        "certeza_motivos": certeza_motivos,
        # Los tres escenarios tacticos (100% / 97% / 95% del presupuesto),
        # ya con el factoring descontado y el margen contra el precio
        # ofertado. Se calcula aqui, y no solo en el mensaje de Telegram,
        # para que el dato viaje en el propio analisis: quien lo guarde, lo
        # imprima en el PDF o lo reenvie no tiene que recomputarlo, y la
        # cuenta no puede divergir entre el mensaje y el registro.
        "escenarios_oferta": sensibilidad.escenarios(valor, costo_total),
        # El historial de adjudicaciones federales para la clase de este
        # producto (Fase 8). Va en el analisis y no solo en el mensaje por
        # la misma razon que los escenarios: quien lo guarde, lo imprima en
        # el PDF o lo reenvie no tiene que volver a consultar la API, y la
        # ficha y el registro no pueden decir dos cosas distintas. Cuando
        # no hay datos lleva su forma vacia con `sin_datos` y su motivo,
        # que es mas informativo que la ausencia de la clave.
        "precios_historicos": precios,
        # El diagnostico de friccion y viabilidad (Fase 9). Va en el
        # analisis por la misma razon que los escenarios y el historial:
        # es el dato con el que se decide si el RFQ se redacta, y no puede
        # depender de que alguien vuelva a montarlo. Trae su forma entera
        # (verdict, score, days_to_deadline, matched_rules, key_findings,
        # viability_summary) y, con ella, el gate del RFQ.
        "diagnostico": diagnostico,
        # --- Fase 12: el diamante ---
        #
        # A MISMO NIVEL que `diagnostico`, no dentro, y la razon es de
        # diseno y no de comodidad: una es "que tan peligroso es
        # atravesar este pliego" y la otra "que tan rentable y simple es
        # venderlo". Meter una dentro de otra mezclaria dos capas y
        # obligaria a tocar el dataclass congelado de friction_engine.
        #
        # `is_diamond` es la referencia corta que lee el pinta-mensajes y
        # `diamante` el detalle (motivo, razones, bonos, exclusiones);
        # ambas se escriben UNA vez aqui, al construir, para que no haya
        # dos estados que divergir.
        "is_diamond": bool(diamante.get("is_diamond")),
        "diamante": diamante,
        # Los dos campos de estrategia se SOBRESCRIBEN con la frase calculada
        # en Python. No es que se ignoren lo que dice el modelo: es que lo que
        # dice no puede ser correcto, porque sus cifras se corrigen mas arriba
        # (L792-815). La frase se arma con oferta_final y valor, que son
        # exactamente los numeros que salen en la ficha.
        "facilidad_comercializacion": _facilidad(datos.get("facilidad_comercializacion")),
        "motivo_facilidad": _limpiar_ia(datos.get("motivo_facilidad"))[:250],
        "estrategia_oferta": estrategia,
        "razonamiento_oferta": estrategia,
        "busquedas_distribuidores": _lista(datos.get("busquedas_distribuidores")),
    # El termino optimizado para el enlace de la ficha. Se limpian comillas y
    # comas antes de guardarlo: si se cuela una comilla en el termino, el
    # enlace de Google se rompe, y con ella la unica ayuda que tiene el
    # usuario para localizar un proveedor.
    "query_google_proveedores": _limpiar_ia(
        str(datos.get("query_google_proveedores") or "").replace('"', "").replace(",", " ")
    )[:90].strip(),
        "distribuidores_candidatos": kill.get("candidatos")
        if isinstance(kill, dict) else
        _candidatos(datos.get("distribuidores_candidatos")),
        # Fase 22: que se filtro y por que, para que la ficha pueda
        # decir "se quitaron 2 genericos porque el pliego pide MIL-PRF"
        # en vez de ensenar una lista mas corta sin explicacion.
        "kill_list": kill,
        "margen_por_distribuidor": _limpiar_ia(datos.get("margen_por_distribuidor"))[:600],
        "nivel_riesgo": _limpiar_ia(datos.get("nivel_riesgo") or "medio").lower()[:10],
        "preguntas_criticas": _lista(datos.get("preguntas_criticas")),
        "observaciones": _limpiar_ia(datos.get("observaciones"))[:400],
        "naics": opp.get("naicsCode", ""),
        "psc": opp.get("classificationCode", ""),
        "solicitation": opp.get("solicitationNumber", "N/A"),
        "set_aside": opp.get("typeOfSetAsideDescription") or opp.get("typeOfSetAside") or "sin set-aside",
        "limite": opp.get("responseDeadLine", "N/A"),
        "posted": opp.get("postedDate", "N/A"),
        "agencia": opp.get("fullParentPathName", "N/A"),
        "contacto": _contacto(opp),
        "ui_link": opp.get("uiLink", ""),
        "title": opp.get("title", ""),
        # Los anexos, por su nombre exacto. resourceLinks viene ya en la
        # respuesta del search, asi que esto no cuesta una llamada, y es lo
        # que le permite al RFQ apuntar al documento por el nombre con el
        # que figura en SAM.gov en vez de hablar de "el adjunto".
        "anexos": _anexos(opp),
    }

    # --- Fase 13: bloqueo duro previo a la notificacion ---
    #
    # Va AL MISMO NIVEL que `viable`, `diagnostico` y `diamante`, y por la
    # misma razon: son capas distintas. `viable` es lo que dicto la IA,
    # `hard_reject` es lo que decide la regla dura, y el escaner lee las
    # dos para decidir si hay envio. Meterlo dentro de `diagnostico` seria
    # decir que es un subtipo del juicio de friccion, y meterlo en
    # `viable` borraria la diferencia entre "la IA dijo que no" y "esto no
    # se puede ofertar", que es justamente la diferencia que interesa
    # despues, cuando hay que explicar por que no llego ningun aviso.
    #
    # Se calcula DESPUES de construir `a` porque las reglas leen sus
    # campos (psc, set_aside, dias, ganancia); y despues de `_diamante`
    # porque asi el paquete de texto ya esta en cache y esto no descarga
    # nada. Se guarda solo el motivo, nunca el texto.
    a["hard_reject"] = _bloqueo_duro(opp, descripcion, a)
    return a


# Las tres categorias de facilidad de comercializacion. El orden va de la
# mas especifica a la menos especifica, y no es estetico: "COTS" esta DENTRO de
# "OPORTUNIDAD COTS ALTA PROBABILIDAD". Si se probara "COTS" primero, TODO
# acabaria como COTS y se perderia la distincion entre la mejor categoria y la
# intermedia, que es justo lo que el usuario necesita para priorizar.
_FACILIDADES = (
    "OPORTUNIDAD COTS ALTA PROBABILIDAD",
    "COTS",
    "NO APTA",
)

# El rasgo que distingue cada una. Se busca el rasgo y no la etiqueta entera
# porque el modelo no siempre devuelve la etiqueta literal: a veces omite
# "OPORTUNIDAD", a veces en minusculas, a veces con un punto o un guion al
# final. Medido:
#
#     "COTS ALTA PROBABILIDAD"  -> con etiqueta entera daba "COTS"   <- mal
#     "cots alta probabilidad"  -> con etiqueta entera daba "COTS"   <- mal
#
# Con rasgo, los dos dan la categoria correcta. El orden es de mas especifica
# a menos especifica: "NO APTA" primero, "ALTA PROBABILIDAD" despues, y
# "COTS" al final porque es la mas ambigua y esta contenida en las otras dos.
_RASGOS = (
    ("NO APTA", "NO APTA"),
    ("ALTA PROBABILIDAD", "OPORTUNIDAD COTS ALTA PROBABILIDAD"),
    ("COTS", "COTS"),
)


def _facilidad(valor) -> str:
    """
    Normaliza la etiqueta de facilidad de comercializacion.

    El modelo la devuelve en formatos variaciones (minusculas, con guiones, y a
    veces sin la palabra "OPORTUNIDAD" delante). Sin normalizar, eso acabaria
    en la ficha como texto suelto que el usuario no sabe interpretar.

    Se decide por el rasgo distintivo de cada categoria. Ante una etiqueta que
    no sea ninguna de las tres se devuelve "COTS", que es el valor intermedio:
    ni se pierde la oportunidad ni se promete alta probabilidad sin pruebas.
    """
    texto = str(valor or "").strip().upper()
    if not texto:
        return "COTS"
    for rasgo, etiqueta in _RASGOS:
        if rasgo in texto:
            return etiqueta
    return "COTS"


def _certeza_financiera(recalculado: bool, tiene_codigo: bool,
                        tiene_detalle: bool,
                        pct_descuento: float | None) -> tuple[str, list[str]]:
    """
    Que tan defendible es la cifra financiera de un analisis.

    Devuelve ('alta' | 'media' | 'baja', motivos). Es la respuesta al
    segundo punto de Fase 14: no basta con que la ganancia neta supere el
    umbral, hace falta que se pueda justificar delante de uno mismo.

    Cuatro preguntas con peso igual, a proposito: ninguna salva a las
    demas. Tres o mas flojas -> baja; una o dos -> media; ninguna -> alta.

    NO es un veto. El veto lo sigue poniendo hard_reject (Fase 13) sobre la
    ganancia neta, y un veto jamas llega aqui. Esto solo baja la prioridad
    (prioridad.penalizacion_certeza), de modo que una estimacion floja pero
    legal se VE en la lista, en vez de desaparecer sin que nadie se entere
    de por que no aparecio.
    """
    motivos: list[str] = []
    flojos = 0

    if not recalculado:
        flojos += 1
        motivos.append("sin cantidad/precio unitario: la cifra la dio la IA "
                       "y no se pudo recalcular")

    if not tiene_codigo:
        flojos += 1
        motivos.append("sin P/N ni NSN: no se puede cotizar sin preguntar")

    if not tiene_detalle:
        flojos += 1
        motivos.append("sin especificacion tecnica que respalde el precio")

    if pct_descuento is not None and pct_descuento <= 0:
        flojos += 1
        motivos.append("ofertar al 100% del techo: la ganancia no tiene "
                       "margen de descuento")

    if flojos >= 3:
        return "baja", motivos
    if flojos >= 1:
        return "media", motivos
    return "alta", []


def calcular_estrategia_oferta(presupuesto, precio_ofertar) -> tuple[str, float | None]:
    """
    La frase de estrategia de oferta, calculada aqui y no por el modelo.

    Devuelve (texto, porcentaje). El porcentaje es None cuando no hay con que
    comparar, y en ese caso el texto es el del tope, que no inventa cifras.

    Se calcula DESPUES de la respuesta del modelo, a proposito, con los mismos
    numeros que se imprimen en la ficha. La razon esta en el docstring del
    modulo: antes de la llamada el precio de oferta no existe, y calcularlo
    antes haria que el texto y la tabla contasen cosas distintas.

    El formato del porcentaje es el de la ficha (coma de miles, punto decimal,
    como "$74,500.00"), no el del castellano, porque en esta ficha todos los
    importes van asi y mezclar los dos formatos en la misma pantalla es peor
    que la falta de tilde en "por debajo".
    """
    # Sin numero legible no hay nada que comparar. Se cae al texto del tope en
    # vez de devolver "":
    #
    # - devolver "" dejaba la ficha con la linea de estrategia pelada, sin el
    #   porque entre parentesis, que es justo la parte util
    # - tratar la oferta ausente como 0.0 producia "Ofertar a 0.00 USD...
    #   100% por debajo", que es un absurdo: 100% de descuento significa
    #   regalar el contrato, no que falte el dato
    #
    # Un modelo puede devolver null, "", "N/A" o una lista donde se espera un
    # numero. Nada de eso es un cero.
    try:
        if presupuesto is None or precio_ofertar is None:
            raise TypeError("falta un numero")
        tope = float(presupuesto)
        oferta = float(precio_ofertar)
    except (TypeError, ValueError):
        return (
            "Ofertar al tope del presupuesto estimado del gobierno para "
            "maximizar el margen: el aviso no publica las dos cifras con las "
            "que comparar el descuento.",
            None,
        )

    if tope <= 0:
        # Sin presupuesto no hay descuento que calcular. Se dice el tope, que
        # es lo unico cierto, en vez de inventar un porcentaje.
        return (
            "Ofertar al tope del presupuesto estimado del gobierno para "
            "maximizar el margen, ya que el aviso no publica un presupuesto "
            "con el cual comparar el descuento.",
            None,
        )

    descuento_absoluto = tope - oferta
    porcentaje = round((descuento_absoluto / tope) * 100, 2)

    if porcentaje == 0:
        return (
            "Ofertar al tope del presupuesto estimado del gobierno para "
            "maximizar el margen, ya que este monto iguala el presupuesto "
            "publicado y no deja descuento alguno.",
            porcentaje,
        )

    if porcentaje < 0:
        # Ofertar por encima del techo. La formula daria "-8.5% por debajo",
        # que es un absurdo en la ficha. Se dice lo que pasa y cuanto.
        return (
            f"Ofertar a {oferta:,.2f} USD. ATENCION: este monto supera el "
            f"presupuesto estimado del gobierno ({tope:,.2f} USD) en un "
            f"{abs(porcentaje):.2f}%. Una oferta por encima del techo no "
            f"tiene sentido: revisar el precio antes de presentarla.",
            porcentaje,
        )

    return (
        f"Ofertar a {oferta:,.2f} USD. Con este monto nos mantenemos un "
        f"{porcentaje:.2f}% por debajo del presupuesto estimado del gobierno "
        f"para asegurar alta competitividad y ganar el contrato.",
        porcentaje,
    )


def _candidatos(valor) -> list[dict]:
    """
    Los 3 distribuidores candidatos que pide Gemini, limpios y con tope.

    Se descartan los que llegan sin nombre, porque un candidato sin nombre no
    es un candidato: no hay nada que verificar ni que buscar. El campo
    "verificar" se reconstruye SI FALTA a partir del nombre, con la misma
    logica que usa distribuidores.py. Asi una ficha con el campo vacio
    degrada a "buscar el nombre", que es lo unico que se puede hacer, en vez
    de quedarse sin nada.

    NUNCA se acepta aqui un correo ni un telefono. Aunque el modelo los
    mande, se descartan en silencio: Kyomoto no muestra contactos que no
    puede verificar, y un correo inventado hace que el cliente escriba a
    una empresa equivocada.
    """
    if not isinstance(valor, list):
        return []
    salida: list[dict] = []
    vistos: set[str] = set()
    # Se recorre la lista ENTERA y el tope se aplica al final, no antes.
    # Con `valor[:3]` primero, un modelo que mandara tres entradas malas
    # (una sin nombre, otra repetida, otra con basura) mas una buena
    # quarta se quedaba con cero candidatos, y la ficha caia a la busqueda
    # general habiendole dado una buena. El limite es de lo que SALE bien,
    # no de lo que llega.
    for crudo in valor:
        if len(salida) >= 3:
            break
        if not isinstance(crudo, dict):
            continue
        nombre = _limpiar_ia(str(crudo.get("nombre") or ""))[:80].strip()
        if len(nombre) < 2:
            continue
        clave = nombre.lower()
        if clave in vistos:
            continue
        vistos.add(clave)
        verificar = str(crudo.get("verificar") or "").replace('"', "").replace(",", " ")
        verificar = re.sub(r"\s+", " ", verificar).strip()[:90]
        if not verificar:
            verificar = f"{nombre} {str(crudo.get('tipo') or '').strip()} contact usa".strip()
        salida.append({
            "nombre": nombre,
            "tipo": _limpiar_ia(str(crudo.get("tipo") or ""))[:80].strip(),
            "porque": _limpiar_ia(str(crudo.get("porque") or ""))[:200].strip(),
            "verificar": verificar,
        })
    return salida


def _lista(valor) -> list[str]:
    if valor is None:
        return []
    if isinstance(valor, str):
        partes = [p.strip(" -*\t") for p in re.split(r"[\n;]+", valor)]
        return [_limpiar_ia(p) for p in partes if p][:8]
    if isinstance(valor, (list, tuple)):
        return [_limpiar_ia(v) for v in valor if str(v).strip()][:8]
    return []


def _limpiar_ia(valor) -> str:
    """
    Gemini escribe markdown (*negrita*, _cursiva_, `codigo`) y aunque en modo
    HTML de Telegram no rompe el envio, se ve feo: el usuario lee asteriscos
    sueltos en la pantalla. Aqui se quitan las marcas y se deja el texto plano.
    """
    texto = str(valor or "")
    texto = re.sub(r"\*\*(.+?)\*\*", r"\1", texto)
    texto = re.sub(r"(?<!\w)\*([^*\n]+)\*(?!\w)", r"\1", texto)
    texto = re.sub(r"(?<!\w)_([^_\n]+)_(?!\w)", r"\1", texto)
    texto = re.sub(r"`{1,3}([^`\n]+)`{1,3}", r"\1", texto)
    texto = texto.replace("`", "")
    return texto.strip()


def _nsn(bruto) -> str:
    """
    El NSN en su formato 4-2-3-4, o "" si no tiene forma de NSN.

    Un NSN son 13 digitos. Si vienen pegados (1650011234567) se les ponen
    las rayas, que es arreglar el FORMATO y no inventar el numero. Si no
    hay 13 digitos seguidos con forma de NSN, no hay NSN, y devolver el
    texto tal cual dejaria en el RFQ una referencia que el distribuidor
    buscaria sin encontrar.

    Se busca con limites de palabra dentro de lo que llegue, porque el
    modelo a veces devuelve "NSN 1650-01-123-4567 (see attachment)" y el
    numero, que es lo unico que sirve, esta ahi dentro.
    """
    t = str(bruto or "").strip().upper()
    if t.startswith("NSN"):
        t = t[3:].strip(" :")
    m = re.search(r"\b\d{4}-\d{2}-\d{3}-\d{4}\b", t)
    if m:
        return m.group(0)
    m = re.search(r"\b\d{13}\b", t)
    if m:
        d = m.group(0)
        return f"{d[:4]}-{d[4:6]}-{d[6:9]}-{d[9:]}"
    return ""


# Las cuatro formas que se le piden al modelo, y a las que se reduce todo
# lo que devuelva. "MIL-STD-2073-1" cuenta como MIL-STD-2073: el -1 es la
# revision, no otro estandar.
_EMPAQUE = ("MIL-STD-2073", "MIL-STD-129", "COMERCIAL", "NO ESPECIFICADO")


def _empaque(bruto) -> str:
    """
    El estandar de empaque, reducido a los valores que se le pidieron.

    Si el modelo dice "MIL-STD" sin numero se queda en MIL-STD, que es lo
    que pone el aviso: inventar el 2073 o el 129 seria decidir por el
    distribuidor cual de los dos tiene que cumplir.
    """
    t = _limpiar_ia(bruto).upper()
    if not t:
        return "NO ESPECIFICADO"
    m = re.search(r"MIL[\s-]*STD[\s-]*\d+", t)
    if m:
        return m.group(0).replace(" ", "-")
    if "MIL-STD" in t or "MIL STD" in t:
        return "MIL-STD"
    if "COMMERCIAL" in t or "COMERCIAL" in t:
        return "COMERCIAL"
    for v in _EMPAQUE:
        if v in t:
            return v
    return "NO ESPECIFICADO"


def _direcciones(valor) -> list[str]:
    """
    Las direcciones de entrega, una por linea y sin inventar ninguna.

    Solo se aceptan las que traen ciudad Y estado ("Albuquerque, NM"): una
    linea sin estado no sirve para saber a donde se envia, que es lo
    unico que le importa al distribuidor al leer este campo.
    """
    if isinstance(valor, str):
        valor = [valor]
    if not isinstance(valor, (list, tuple)):
        return []
    fuera: list[str] = []
    for bruto in valor:
        linea = " ".join(str(bruto or "").split())
        if not linea or len(linea) > 90:
            continue
        # Ciudad, ST  |  City, State  |  City/ST
        partes = re.split(r"[,/]| - ", linea)
        if len([p for p in partes if p.strip()]) < 2:
            continue
        if linea not in fuera:
            fuera.append(linea)
    return fuera[:8]


def _contacto(opp: dict) -> str:
    poc = opp.get("pointOfContact") or []
    if isinstance(poc, dict):
        poc = [poc]
    for p in poc:
        if isinstance(p, dict) and p.get("fullName"):
            partes = [p["fullName"]]
            if p.get("email"):
                partes.append(p["email"])
            if p.get("phone"):
                partes.append(p["phone"])
            return " | ".join(str(x) for x in partes if x)
    return "N/A"


def _anexos(opp: dict) -> list[str]:
    """
    Los nombres de los documentos anexos, tal cual figuran en SAM.gov.

    resourceLinks es "Direct URL to download attachments in the
    opportunity", segun la spec oficial de GSA, y viaja YA en la respuesta
    del search que se pide para el barrido: leerlo no cuesta ni una llamada
    de red. Lo que no cuesta nada es precisamente lo que faltaba, y sin el
    nombre del anexo no hay manera de apuntar a el, que es justamente donde
    va el desglose de un lote consolidado.

    Se delega en adjuntos.resource_links, que es quien ya sabe que
    resourceLinks ha venido como lista de cadenas o como lista de objetos
    con "href" o "rel", y que a veces trae rutas relativas. Duplicar esa
    lectura aqui seria tener dos versiones de la misma logica.

    Devuelve el nombre del fichero y no la URL entera: lo que se pinta es
    una referencia que el distribuidor va a buscar, y una URL firmada deja
    de servir en cuanto se manda el correo.

    Nunca lanza: si adjuntos no se puede importar o el aviso viene sin
    anexos, no hay nada que nombrar, y eso no puede tumbar un analisis que
    de todas formas ha salido bien.
    """
    try:
        import adjuntos
        urls = adjuntos.resource_links(opp)
    except Exception:
        return []
    nombres: list[str] = []
    for url in urls or []:
        nombre = str(url or "").split("?")[0].rsplit("/", 1)[-1].strip()
        if nombre and nombre not in nombres:
            nombres.append(nombre)
    # Diez es un tope de cortesia, no un limite de negocio: ningun RFQ pinta
    # mas de dos, pero el analisis se guarda entero y un aviso con cuarenta
    # adjuntos no tiene por que meter cuarenta rutas en el JSON.
    return nombres[:10]
