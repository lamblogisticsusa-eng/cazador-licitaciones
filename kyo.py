"""
kyo.py - La voz de Kyomoto.
Todo el texto que ve el usuario pasa por aqui, para que el tono sea siempre
kawaii sin ensuciar el resto del codigo ni los datos.
"""
from __future__ import annotations

import config

MIN = config.MIN_USD
MAX = config.TOPE_USD
HORAS = config.INTERVALO_HORAS


def _entero(valor, por_defecto: int = 0) -> int:
    """Entero defensivo: el resumen lo pueden armar los tests a mano."""
    try:
        return int(valor)
    except (TypeError, ValueError):
        return por_defecto

# Apertura segun cuantos resultados salieron.
SALUDOS = {
    "muchas": "Kyomoto se lucio hoy ✨",
    "varias": "Kyomoto trae cositas buenas ✿",
    "una": "Kyomoto te guardo una ♡",
    "ninguna": "Kyomoto sigue escaneando ✿",
}

CIERRE = (
    "Kyomoto pasandote la info para que tu llegue a tiempo "
    "(˶ ᴗ ˶) ⁾"
)

EMOCIONES = {
    "riesgo_bajo": "todo tranquilo (｡•̀ᴗ-)✧",
    "riesgo_medio": "ojo con esto, hay que revisar (’-⌒-’)",
    "riesgo_alto": "esto se ve {(°-°)} con cuidado (¬‿¬)",
    "sin_descripcion": "datos estimados por titulo, sin descripcion oficial",
}

PREGUNTA_ANTES = "Antes de ofertar, confirma esto ♡"


def saludo(cantidad: int) -> str:
    if cantidad >= 6:
        return SALUDOS["muchas"]
    if cantidad >= 2:
        return SALUDOS["varias"]
    if cantidad == 1:
        return SALUDOS["una"]
    return SALUDOS["ninguna"]


def emoji_riesgo(nivel: str) -> str:
    return EMOCIONES.get(f"riesgo_{nivel.lower()}", "")


def resumen_escaneo(r: dict) -> str:
    """Tarjeta de fin de barrido, con los numeros que importan."""
    viables = r.get("viables", 0)
    lineas = [f"{saludo(viables)}"]
    lineas.append("")
    lineas.append(f"🔎 Avisos revisados: <b>{r.get('traidas', 0)}</b> en SAM.gov")
    lineas.append(f"📦 Con producto fisico: <b>{r.get('puntuales', 0)}</b> pasaron el filtro")
    lineas.append(f"🧠 Analizados por IA: <b>{r.get('analizadas', 0)}</b>")
    # De donde a donde bajo el numero. Solo si el escanero lo trae: los
    # resumenes armados a mano (tests, /escaneo manual) no lo llevan y esta
    # linea no tiene por que existir ahi.
    _emb = str(r.get("embudo_texto") or "").strip()
    if _emb:
        lineas.append(f"<i>{_emb}</i>")
    # Fase 11: la pausa por fallos consecutivos. Sin esta linea, un barrido
    # con la API caida y uno sin oportunidades salen IGUALES, y son cosas
    # distintas: una se arregla sola con el tiempo, la otra no.
    # Solo si el escanero la trae: un resumen armado a mano no la lleva.
    _ia = r.get("ia_estado") or {}
    if _ia.get("activa"):
        lineas.append(
            f"⏸️ <b>Análisis IA en pausa</b>: "
            f"{_ia.get('consecutivos', 0)} barridos seguidos con fallos. "
            f"Reintento en ~{_ia.get('minutos_restantes', 0)} min"
        )
    lineas.append(f"💎 <b>Viables para ti: {viables}</b>")
    # Fase 17: el DESPACHO, no solo el veredicto.
    #
    # Sin estas lineas, un barrido con 3 viables y 3 bloqueados por
    # hard_reject se leia IGUAL que uno con 3 viables y 3 tarjetas
    # enviadas: la tarjeta no podia distinguir "salieron" de "no
    # salieron", y el motivo del bloqueo quedaba unicamente en el log de
    # Render (scanner._log). Los datos ya estaban en el resumen
    # (notificadas / hard_reject / hard_reject_motivo), que es lo que ya
    # imprime scanner.resumen_ciclo por consola; solo faltaba volcarlos a
    # la tarjeta.
    #
    # Se entra por CLAVE y no por valor a proposito: un resumen armado a
    # mano (los tests, /escaneo manual) no trae estas claves y la linea no
    # existe ahi, igual que ya pasa con embudo_texto e ia_estado. Y es
    # reporte puro: no cambia ningun filtro, ninguna regla de negocio ni
    # el conteo de viables.
    if "notificadas" in r:
        lineas.append(
            f"📨 Enviadas a Telegram: <b>{_entero(r.get('notificadas'))}</b>"
        )
        _bloqueadas = _entero(r.get("hard_reject"))
        if _bloqueadas:
            _motivos = r.get("hard_reject_motivo")
            _detalle = ""
            if isinstance(_motivos, dict) and _motivos:
                # De mayor a menor, para que la primera sea la que mas
                # cayo. sorted explicito: no depende de como se armo el
                # dict, y una clave no numerica no revienta el orden.
                _pares = sorted(
                    _motivos.items(),
                    key=lambda kv: (-_entero(kv[1]), str(kv[0])),
                )
                _detalle = ", ".join(
                    f"{_m} x{_n}" for _m, _n in
                    ((str(k), _entero(v)) for k, v in _pares) if _n
                )[:200]
            lineas.append(
                f"🛑 <b>{_bloqueadas} viables no salieron</b>: "
                f"bloqueo duro"
                + (f" — {_detalle}" if _detalle else "")
            )
        if config.DRY_RUN:
            lineas.append("<i>DRY_RUN activo: no se envian mensajes</i>")
    q = r.get("cuota") or {}
    if q:
        lineas.append("")
        # El separador va con "\u00b7" y NO con &nbsp;.
        #
        # Telegram, con parse_mode=HTML, solo entiende cuatro entidades:
        # &lt;, &gt;, &amp; y &quot;. Cualquier otra, &nbsp; incluida, hace que
        # el servidor conteste 400 "can't parse entities: Unsupported entity"
        # y RECHACE EL MENSAJE ENTERO. No sale un signo raro: no sale nada.
        #
        # Aca no se notaba porque main.py envuelve la llamada en un
        # try/except y reenvia en texto plano, o sea que el mensaje llegaba
        # igual... con la cadena literal "&nbsp;|&nbsp;" escrita en el chat.
        # Esa es la version visible del fallo, y es la que se reporto.
        #
        # OJO: esto NO aplica a pdf_generator.py, que tambien usa &nbsp;.
        # Ahi es reportlab, que SI la admite, y la necesita para poner el
        # telefono y el email en la misma linea. Si se toca ese archivo, el
        # PDF se rompe en lugar de arreglarse.
        lineas.append(
            f"🔋 Cuota de hoy: {q.get('usadas', 0)}/{q.get('presupuesto', 0)} \u00b7 "
            f"quedan <b>{q.get('restantes', 0)}</b>"
        )
    if not viables:
        lineas.append("")
        lineas.append(
            "<i>Hoy no salio nada que pase el filtro. Kyomoto vuelve en un rato ♡</i>"
        )
    return "\n".join(lineas)


def cabecera_ficha() -> str:
    return "✨ <b>Kyomoto encuentra una oportunidad</b> ✨"


# ==========================================================================
#  MENU
# ==========================================================================

TITULO = "🌸 <b>Kyomoto</b> · needy logistics"
SUBTITULO = (
    "Busco licitaciones de <b>compra de productos</b> en SAM.gov que puedas "
    "despachar a destino.\n"
    f"Rango: <b>USD {MIN:,.0f} – {MAX:,.0f}</b> · cada {HORAS:g} h\n"
    "Solo avisos que piensen en <i>cosas físicas</i>, no servicios (ᐢ..ᐢ)"
)
CIERRE_MENU = "Toca un boton ✿"


def saludo_menu(activo: bool) -> str:
    if activo:
        estado = "🟢 <b>Buscando activa</b> · te aviso cuando haya algo bueno"
    else:
        estado = "⏸ <b>En pausa</b> · no voy a buscar hasta que me digas"
    return f"{estado}\n\n{SUBTITULO}"


def resumen_menu(activo: bool) -> str:
    """Cuerpo del /start: saludo kawaii + estado + que hace."""
    if activo:
        linea = "Kyon~ aqui ando ✨ <b>Lista para trabajar.</b>"
    else:
        linea = "Kyon~ aqui ando ✨ <b>Estoy en pausa, amo.</b> (/on cuando quieras)"
    return f"{linea}\n\n{saludo_menu(activo)}"

