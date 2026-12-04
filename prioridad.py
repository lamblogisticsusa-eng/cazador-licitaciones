# -*- coding: utf-8 -*-
"""
Prioridad de notificacion: un solo numero para ordenar el embudo de salida.

Por que existe
--------------

El escaner ordenaba los notificables por (margen neto, puntos previos). Es
un par lexicografico, y en la practica eso significa "ordena por margen neto
y ya": un aviso de $500 netos al 40% quedaba por encima de uno de $9.000
netos al 28%. Para quien revende, el margen dice si la operacion aguanta un
imprevisto; la ganancia en dolares dice si vale la pena hacerla. Los dos
importan, y por encima de ellos manda lo que entra.

Este modulo traduce los tres factores a un numero 0..100 y devuelve el par
(motivo, clave) que el escaner pasa a sorted().

Es modulo puro: importa config y nada mas. No habla con Telegram, no toca
la red, no lee la base. Toda la data sale del analisis ya montado, que es
lo unico que hay en el momento de ordenar.

Division de trabajo con hard_reject.py
---------------------------------------

hard_reject decide si un aviso SALE (veto duro, antes de la ventana de
notificacion). prioridad decide EN QUE ORDEN salen los que ya salieron. Son
capas distintas y no se sustituyen: un veto jamas llega aqui, y quien llega
aqui ya supero el umbral de ganancia neta.

Baja certeza tampoco es veto (requisito 2): no mata la oportunidad, la baja
en la cola. Distinguir las dos cosas es lo que permite que una estimacion
floja pero legal se vea, en vez de desaparecer sin que nadie se entere.
"""
from __future__ import annotations

import config

# Campos que puede traer el analisis de una estimacion, tal como los lee aqui.
# Los nombres son los de gemini_analyzer; si alguno no llega (aviso
# legado, analisis parcial), el factor neutro deja el numero donde estaba
# en vez de hundir el aviso por falta de datos.
_CAMPO_GANANCIA = "ganancia_neta_usd"
_CAMPO_MARGEN = "margen_neto_porcentaje"
_CAMPO_DIAS = "days_to_deadline"
_CAMPO_CERTESA = "certeza_financiera"

# Bajas por falta de numero. El valor aportado por cada factor, limitado a
# su tope. Un factor desconocido aporta 0 pero no descuenta: el aviso pierde
# lo que valdria su lujo, no algo que nunca sumo.
def _fraccion(valor, tope: float) -> float:
    """valor/tope en [0, 1]. No numerico aporta 0 y no truena."""
    try:
        v = float(valor)
    except (TypeError, ValueError):
        return 0.0
    if tope <= 0 or v != v:  # v != v es el nan, mas barato que importar math
        return 0.0
    if v <= 0:
        return 0.0
    return min(v / tope, 1.0)


def ganancia(a: dict) -> float:
    """Ganancia neta en dolares, jamas negativa. 0 si no esta."""
    try:
        v = float(a.get(_CAMPO_GANANCIA))
    except (TypeError, ValueError):
        return 0.0
    return max(v, 0.0)


def margen(a: dict) -> float:
    """Margen neto en porcentaje, ya con el factoring descontado."""
    try:
        v = float(a.get(_CAMPO_MARGEN))
    except (TypeError, ValueError):
        return 0.0
    return max(v, 0.0)


def dias(a: dict) -> float:
    """
    Dias de colchon hasta el cierre.

    El dato lo calcula friction_engine y viaja DENTRO de `diagnostico`
    (Fase 9), no en la raiz. Se busca ahi y luego en la raiz, porque una
    ficha armada a mano --en un test o en un registro legado-- puede
    traerlo suelto, y el orden no deberia depender de como este anidado el
    registro.
    """
    v = None
    diag = a.get("diagnostico")
    if isinstance(diag, dict):
        v = diag.get(_CAMPO_DIAS)
    if v is None:
        v = a.get(_CAMPO_DIAS)
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0.0
    return max(f, 0.0)


def certeza(a: dict) -> str:
    """'alta' | 'media' | 'baja' | 'desconocida'."""
    v = a.get(_CAMPO_CERTESA)
    if not isinstance(v, str) or not v.strip():
        return "desconocida"
    return v.strip().lower()


def puntos(ganancia_usd: float, margen_pct: float, dias_: float) -> float:
    """
    El numero 0..100. Cuanto mas alto, antes sale en la lista de Telegram.

    Tres terminos normalizados contra su tope, con los pesos de config. Cada
    factor se corta en su tope: mas alla de $30.000 netos, de un 25% de
    margen o de 30 dias, el aviso no gana mas por seguir aumentando. Sin ese
    corte la ganancia, que esta medida en dolares, se comeria entero al
    resto.

    weights.sum() no se comprueba aqui a proposito: config.peso() ya
    valida los pesos que salen de la autocalibracion, y estos cuatro vienen
    fijos.
    """
    base = (
        _fraccion(ganancia_usd, config.PRIORIDAD_GANANCIA_TOPE) * config.PRIORIDAD_PESO_GANANCIA
        + _fraccion(margen_pct, config.PRIORIDAD_MARGEN_SANO) * config.PRIORIDAD_PESO_MARGEN
        + _fraccion(dias_, config.PRIORIDAD_DIAS_TOPE) * config.PRIORIDAD_PESO_DIAS
    )
    return base


def penalizacion_certeza(a: dict) -> tuple[float, list[str]]:
    """
    La bajada por estimacion de baja certeza, y el motivo para enseñarlo.

    Devuelve (puntos, motivos) con la misma forma que prioridad(): una lista
    y no un string suelto, para que quien la consuma pueda llamar extend()
    en los dos casos sin tener que mirar el tipo.

    Solo castiga cuando el analisis dijo 'baja'. 'desconocida' no se toca:
    un aviso legado sin ese campo no merece una penalizacion por no tener un
    dato que el sistema no ha calculado todavia, y castigarlo habria sido
    hundir el 100% del historial de un plumazo.
    """
    c = certeza(a)
    if c == "baja":
        return float(config.PRIORIDAD_CASTIGO_BAJA), [
            "estimacion de baja certeza (sin codigo ni detalle claro): "
            "no encabeza la lista"
        ]
    return 0.0, []


def _escrito(valor) -> bool:
    """
    ¿Este campo del analisis trae algo escrito?

    `numeros_parte` es una LISTA, y `str([])` es "[]", que es truthy: sin
    esta funcion una lista vacia contaria como "hay codigo" y el bonus se
    daria sin que nadie haya escrito un numero de parte. Un texto vacio o
    de espacios tampoco cuenta.
    """
    if isinstance(valor, (list, tuple)):
        return any(str(x).strip() for x in valor)
    return bool(str(valor or "").strip())


def bono_perfil_ideal(a: dict) -> tuple[float, list[str]]:
    """
    Bonus de ORDEN para el perfil ideal "Alto Valor Bien Especificado
    ~$100k".

    Es el MISMO perfil que filters.bono_perfil_ideal, pero contesta otra
    pregunta y se lee de otros datos:

      * filters.puntuar decide CUANTO PESA el aviso para pasar el piso de
        puntaje, y se lee del aviso crudo (opp + texto).
      * aqui se decide EN QUE POSICION de la lista de Telegram sale, y se
        lee del analisis ya montado, que es lo unico que hay cuando se
        ordena.

    No hay doble conteo: el puntaje de filters.puntuar entra por
    `puntos_previos`, que prioridad() solo ESCRIBE en los motivos, y el
    numero que se ordena sale de puntos(ganancia, margen, dias), que no lo
    mira. Son dos canales distintos para dos preguntas distintas, la misma
    division que ya separa hard_reject (si SALE) de prioridad (en que
    ORDEN sale).

    Sin imports nuevos: todo sale de config y de los campos que el
    analisis ya trae. La deteccion es por campo estructurado y no por
    regex, por la misma razon por la que este modulo es puro: aqui no hay
    texto crudo que buscar.

    Devuelve (0.0, []) en cuanto una condicion falla. Es un bonus, no un
    veto: jamas resta y no puede sacar a nadie de la lista. Las tres
    condiciones son las del perfil:

      1. VALOR entre PERFIL_VALOR_MIN y TOPE_USD.
      2. Total Small Business Set-Aside (FAR 19.502-2).
      3. Especificacion cerrada: NSN, P/N o modelo escrito. Sin codigo no
         se puede pedir RFQ directo al fabricante, que es justo lo que
         hace valer la pena este perfil.
    """
    valor = a.get("valor_contrato_usd")
    if isinstance(valor, bool) or not isinstance(valor, (int, float)):
        return 0.0, []
    if not (config.PERFIL_VALOR_MIN <= float(valor) <= config.TOPE_USD):
        return 0.0, []

    # Mismo criterio que filters._es_total_small_business, aqui leido del
    # analisis en vez del aviso crudo: un 8(a), un SDVOSB o "SBA" a secas
    # no es el mercado total de PYMEs que pide el perfil.
    if "TOTAL SMALL" not in str(a.get("set_aside") or "").strip().upper():
        return 0.0, []

    if not any(_escrito(x) for x in (a.get("nsn"), a.get("numeros_parte"),
                                     a.get("modelo_especifico"))):
        return 0.0, []

    bonus = float(config.PRIORIDAD_PERFIL_IDEAL)
    motivo = "perfil ideal ~$100k bien especificado"
    if float(valor) >= config.PERFIL_VALOR_OBJETIVO:
        bonus += float(config.PRIORIDAD_PERFIL_100K)
        motivo = ("perfil ideal ~$100k bien especificado "
                  "(ticket $%s)" % f"{valor:,.0f}")
    return bonus, [motivo]


def prioridad(puntos_previos: int, a: dict) -> tuple[float, list[str]]:
    """
    (prioridad 0..100, motivos) para un aviso ya notificable.

    `puntos_previos` es el puntaje de filters.puntuar, que ya trae los
    bonos comerciales de Fase 14 sumados. No se reimplementa aqui: el mismo
    factor (una especificacion comercial con P/N) no se dos veces, uno en
    el filtro y otro aqui.

    Los motivos llevan el desglose para que la fila de log del escaner diga
    como se llego al numero. Siempre se devuelven, tambien cuando la
    prioridad es maxima, porque esas filas son lo que hace auditable el
    orden el dia que alguien pregunte por que salio antes el segundo.
    """
    g = ganancia(a)
    m = margen(a)
    d = dias(a)

    bruto = puntos(g, m, d)
    castigo, motivo_castigo = penalizacion_certeza(a)
    # Fase 17: el bonus del perfil ideal ~$100k. Se suma ANTES del corte
    # en 100.0. Ese corte es inerte hoy -puntos() suma como mucho
    # 45+30+25 = 100 y el castigo solo resta- y esta para que el bono no
    # pueda romper la garantia 0..100 del dia en que sume algo mas.
    bonus_perfil, motivos_perfil = bono_perfil_ideal(a)
    final = min(max(bruto + bonus_perfil - castigo, 0.0), 100.0)

    motivos: list[str] = [
        "ganancia neta $%s (topa en $%s)" % (
            f"{g:,.0f}", f"{config.PRIORIDAD_GANANCIA_TOPE:,.0f}"),
        "margen neto %.1f%% (sano desde %.0f%%)" % (
            m, config.PRIORIDAD_MARGEN_SANO),
        "%s dias de colchon (topan en %s)" % (
            f"{d:.0f}", config.PRIORIDAD_DIAS_TOPE),
        "senales del filtro: %s pts" % int(puntos_previos),
    ]
    motivos.extend(motivos_perfil)
    if motivo_castigo:
        motivos.extend(motivo_castigo)
    return final, motivos


def orden(puntos_previos: int, a: dict, neto: float) -> tuple[float, float, float, int]:
    """
    La clave de orden completa: (prioridad, ganancia neta, margen neto,
    puntos previos), de mayor a menor.

    El escaner extrae el margen neto el mismo y se lo pasa aqui, en vez de
    que este modulo vuelva a leer `margen_neto_porcentaje` del dict. La
    razon es de capas: quien decide el orden es el escaner, y el es el que
    tiene que poder mirar el campo; este modulo solo hace la cuenta.

    El margen neto entra DESPUES de la prioridad y de la ganancia, y no
    antes, a proposito: es el desempate que ya usaba el escaner. Dos avisos
    con la misma prioridad y la misma ganancia se resuelven por margen,
    que es lo que siempre se miro, y ninguno se mueve por el capricho del
    orden de llegada de los futuros.

    El margen neto -1.0 significa "no lo dio": queda el ultimo de sus
    empates, que es donde siempre acabo.
    """
    p, _motivos = prioridad(puntos_previos, a)
    try:
        m = float(neto)
    except (TypeError, ValueError):
        m = -1.0
    if m != m:  # nan
        m = -1.0
    return (p, ganancia(a), m, int(puntos_previos or 0))


def clave(item) -> tuple:
    """
    Igual que `orden`, pero leyendo el margen neto del propio analisis.

    Es la entrada comoda para tests y para cualquier consumidor que tenga
    el par (puntos, a) a la mano y no quiera extraer nada. El escaner no
    la usa: el escaner llama a `orden` con el campo ya extraido.
    """
    puntos_previos, a = item
    neto = a.get(_CAMPO_MARGEN)
    if not isinstance(neto, (int, float)):
        neto = -1.0
    return orden(int(puntos_previos or 0), a, neto)
