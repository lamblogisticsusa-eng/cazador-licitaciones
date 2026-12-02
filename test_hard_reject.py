# -*- coding: utf-8 -*-
"""
test_hard_reject.py - el bloqueo duro previo a la notificacion (Fase 13).

Lo que hay que poder decir despues de leer esto:

  1. NADA de la lista dura sale a Telegram. Cada oficina, cada PSC, cada
     palabra clave y cada clausula tiene su prueba, y ademas el caso REAL
     que se colo: HIMARS, filtros ENVG/AN/PVS con FAT/TDP/MIL-PRF,
     valvulas B-1 de DLA Aviation y bombas/motores navales de NAVSUP WSS.
  2. Los TRES minimos se exigen de verdad: set-aside de pequena empresa,
     5 dias hasta el cierre y $8.000 de ganancia NETA (no bruta).
  3. FALLA CERRADA. Sin cifras verificables no hay envio, y el motor
     NUNCA lanza con ninguna entrada.
  4. Un bloqueado no ocupa plaza: si los 10 mejores estan bloqueados,
     se notifican los otros, no se queda el canal en silencio.
  5. NUNCA sale "Score: 100/100" ni "OPTIMA" de un bloqueado: la ficha
     SI lo pintaria, y por eso la prueba es que el filtro lo quita.
  6. La consulta a SAM.gov no esta sesgada a defensa: no pide ningun PSC
     bloqueado, no restringe set-aside ni agencia, y sigue trayendo
     familias civiles.

Aislamiento, siguiendo el patron de test_fase11.py y test_diamond_engine.py:
ruta de base FIJA en temp (no mkdtemp: `python test_hard_reject.py` importa
el fichero dos veces) y entorno ANTES de importar config. La ficha es la
MISMA de test_formato.py.

Doble modo: pytest o `python test_hard_reject.py`.
"""
import inspect
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

# --- Entorno, ANTES de tocar config ---
os.environ.setdefault("DRY_RUN", "1")
os.environ.setdefault("SAM_API_KEY", "SAM-de-prueba")
os.environ.setdefault("GEMINI_API_KEY", "x")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123:FAKE")
os.environ.setdefault("TELEGRAM_CHAT_ID", "1")
os.environ["GEMINI_PAUSA_SEG"] = "0"
# Nada de esto prueba la descarga: la lectura larga se apaga en frio.
os.environ["PLIEGO_LARGO_EN_ANALISIS"] = "0"

# Ruta FIJA: con mkdtemp la segunda importacion veria otra ruta.
DB = os.path.join(tempfile.gettempdir(), "kyo_test_hard_reject.db")
os.environ["DB_PATH"] = DB

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pytest  # noqa: E402

import complejidad  # noqa: E402
import config  # noqa: E402
import filters  # noqa: E402
import friction_engine as fe  # noqa: E402
import gemini_analyzer as ga  # noqa: E402
import hard_reject as hr  # noqa: E402
import sam_api  # noqa: E402
import scanner  # noqa: E402
import telegram_notify as tn  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
# La ficha de test_formato.py, campo por campo. Hace falta entera porque
# `formatear_analisis` accede por clave y una que falte es un KeyError,
# no una ficha mas corta.
FICHA = {
    "title": "USAF - Suministro de Repuestos y Módulos Generadores diésel de 50kW",
    "solicitation": "FA8601-26-Q-0182",
    "agencia": "Department of the Air Force (USAF / Wright-Patterson AFB)",
    "set_aside": "Small Business",
    "naics": "335312", "psc": "5330",
    "producto": "Repuestos y módulos para generadores diésel tácticos de 50kW",
    "modelo_especifico": "Estándar MIL-STD-882",
    "unidad_medida": "KIT",
    "cantidad_total": 16,
    "especificacion_tecnica_clave":
        "12 módulos de control electrónico + 4 kits de alternadores de repuesto, "
        "estándar MIL-STD, entrega física directa en base aérea",
    "lugar_entrega": "Wright-Patterson AFB / Ohio / UNITED STATES",
    "limite": (datetime.now(timezone.utc) + timedelta(days=10)).isoformat(),
    "sin_descripcion": False,
    "valor_contrato_usd": 85000.0,
    "precio_unitario_costo": 3250.0,
    "precio_unitario_mercado": 3900.0,
    "precio_unitario_oferta": 4656.25,
    "ganancia_por_unidad": 1406.25,
    "costo_total_usd": 52000.0,
    "ganancia_total_usd": 22500.0,
    "margen_bruto_porcentaje": 30.2,
    "costo_factoring_usd": 2607.50,
    "ganancia_neta_usd": 19892.50,
    "margen_neto_porcentaje": 26.7,
    "precio_oferta_sugerido_usd": 74500.0,
    "razonamiento_oferta":
        "Con este monto nos mantenemos un 12% por debajo del presupuesto "
        "máximo del gobierno para asegurar alta competitividad y ganar el "
        "contrato, asegurando una ganancia neta estimada de $19,892.50.",
    "estrategia_oferta": "Entrega en 60 días con garantía de 12 meses.",
    "margen_por_distribuidor":
        "Mayorista de exportación 20-25% (mejor opción). Fabricante directo "
        "35% pero exige MOQ de 100 unidades y no tenemos espacio de stockage.",
    "busquedas_distribuidores": ["50kW diesel generator control module"],
    "query_google_proveedores":
        "50kw tactical diesel generator spare parts wholesale distributor usa",
    "distribuidores_candidatos": [
        {"nombre": "Radwell", "tipo": "mayorista de repuestos industriales",
         "porque": "Maneja repuestos de generadores de serie militar.",
         "verificar": "Radwell tactical generator spare parts contact"},
        {"nombre": "McMaster-Carr", "tipo": "casa de catalogo industrial",
         "porque": "Stock de modulos de control y envio rapido.",
         "verificar": "McMaster-Carr generator control module distributor"},
        {"nombre": "Grainger", "tipo": "mayorista industrial",
         "porque": "Alternativa para tener tres precios y negociar el mejor.",
         "verificar": "Grainger diesel generator parts wholesale contact"},
    ],
    "nivel_riesgo": "medio",
    "preguntas_criticas": [
        "¿Aceptan equivalently marca o exigen el OEM original?",
        "¿El precio es FOB destino o FOB origen?",
        "¿El set-aside exige ser pequeño negocio de EE.UU.?",
    ],
    "observaciones": "",
    "contacto": "John Smith | john.smith@af.mil | +1 937 555 0142",
    "ui_link": "https://sam.gov/workspace/contract/opp/60aa8e3f/view",
}

# Un aviso que PASA el bloqueo entero, para ir cambiando una pieza cada vez.
PASA = {
    "title": "Commercial laptops and docking stations for field offices",
    "agencia": "Department of Agriculture / Office of CIO",
    "psc": "7025",
    "set_aside": "Total Small Business Set-Aside",
    "ganancia_neta_usd": 12000.0,
    "valor_contrato_usd": 60000.0,
    "diagnostico": {"days_to_deadline": 30},
}


def _con(**sustituye) -> dict:
    """El aviso que pasa, con los campos que la prueba de turno cambia."""
    a = dict(PASA)
    a.update(sustituye)
    return a


def _motivo(a=None, texto: str = "") -> str:
    return hr.motivo_bloqueo(PASA if a is None else a, texto)


# ---------------------------------------------------------------------------
# 1) EL CASO LIMPIO
# ---------------------------------------------------------------------------
def test_un_aviso_comercial_completo_pasa():
    assert hr.motivo_bloqueo(PASA) == ""
    assert hr.rechazado(PASA) is False
    # Y la forma: string, nunca None ni bool.
    assert isinstance(hr.motivo_bloqueo(PASA), str)


# ---------------------------------------------------------------------------
# 2) OFICINAS Y COMANDOS DE ALTO RIESGO
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("agencia", [
    "NAVSUP Weapon Systems Support / Mechanicsburg PA",
    "NAVSUP WSS / Mechanicsburg",
    "Defense Logistics Agency / DLA Aviation / Richmond VA",
    "Defense Logistics Agency / DLA Land and Maritime / Columbus OH",
    "ACC-RSA / Redstone Arsenal",
])
def test_cada_oficina_de_alto_riesgo_se_bloquea(agencia):
    r = _motivo(_con(agencia=agencia))
    assert "oficina de alto riesgo" in r, r
    assert hr.rechazado(_con(agencia=agencia)) is True


def test_las_oficinas_tambien_se_barran_en_el_texto_del_pliego():
    """"NAVSUP WSS" en la descripcion descarta aunque el campo diga otra cosa."""
    r = _motivo(_con(), texto="Awarded under NAVSUP WSS blanket purchase.")
    assert "oficina de alto riesgo" in r, r


# ---------------------------------------------------------------------------
# 3) PSC DE ARMAMENTO, AVIACION O VISION NOCTURNA
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("psc", ["1440", "1650", "5855"])
def test_cada_psc_bloqueado_se_bloquea(psc):
    r = _motivo(_con(psc=psc))
    assert "PSC de armamento" in r, r
    assert psc in r, r


def test_el_psc_con_limites_de_palabra_no_casa_dentro_de_otro_codigo():
    """51650 no es 1650, y 14401 no es 1440."""
    assert hr.motivo_bloqueo(_con(psc="51650")) == ""
    assert hr.motivo_bloqueo(_con(psc="14401")) == ""


def test_un_psc_bloqueado_en_el_texto_no_descarta():
    """El PSC se mira en el CAMPO: "1650" suelto en una descripcion es un
    numero de parte, y descartar por eso seria descartar medio catalogo."""
    r = _motivo(_con(), texto="Part number 1650 replacement kit")
    assert r == "", r


# ---------------------------------------------------------------------------
# 4) PALABRAS CLAVE DE ARMAMENTO, OPTICA O AERONAVES
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("palabra", [
    "HIMARS", "ENVG", "AN/PVS", "NIGHT VISION",
    "LIGHT INTERFERENCE FILTER", "GUIDED MISSILE", "LAUNCHERS",
    "WEAPON SYSTEMS", "B-1",
])
def test_cada_palabra_clave_se_bloquea_en_el_texto(palabra):
    for donde, texto in (("titulo", palabra),
                         ("descripcion", f"Supply of {palabra} units"),
                         ("pliego", f"Per the PWS, {palabra} is required")):
        r = _motivo(_con(), texto=texto)
        assert "palabra clave de defensa" in r, (palabra, donde, r)
        assert palabra in r, (palabra, donde, r)


def test_el_caso_real_que_se_colo_himars_con_filtros_envg():
    """Lo que llego hoy: un titulo limpio con HIMARS y ENVG dentro."""
    r = _motivo(
        _con(title="Optical filters, various"),
        texto=("SUPPORT FOR HIMARS LAUNCHERS. Includes ENVG and AN/PVS "
               "NIGHT VISION devices with LIGHT INTERFERENCE FILTER."),
    )
    assert "palabra clave de defensa" in r, r


def test_b1_con_limite_de_palabra_no_casa_dentro_de_otra_parte():
    """B-1 es el unico token corto: sin limites casaria en "XB-1"."""
    assert "B-1" in _motivo(_con(title="Valvula B-1 para DLA"))
    # XB-1 no es el B-1 de la regla: pasa.
    assert hr.motivo_bloqueo(_con(title="Kit modelo XB-1")) == ""


# ---------------------------------------------------------------------------
# 5) CLAUSULAS Y ESTANDARES DE ALTA FRICCION
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("clausula", [
    "FIRST ARTICLE", "52.209-3", "52.209-4",
    "SOURCE APPROVAL", "APPROVED SOURCE",
    "TECHNICAL DATA PACKAGE", "LIMITED TDP",
    "MIL-PRF-", "MIL-STD-2073", "MIL-STD-130", "252.211-7003",
])
def test_cada_clausula_se_bloquea_en_descripcion_y_en_el_pliego(clausula):
    """Las clausulas casi nunca estan en el resumen: estan en el PDF."""
    for donde, texto in (("descripcion", f"Required: {clausula} applies."),
                         ("pliego", f"Section 1.4 {clausula} of the PWS.")):
        r = _motivo(_con(), texto=texto)
        assert "clausula de alta friccion" in r, (clausula, donde, r)
        assert clausula in r, (clausula, donde, r)


def test_el_caso_real_de_los_filtros_con_fat_tdp_mil_prf():
    """Filtros ENVG/AN/PVS con FAT, TDP y MIL-PRF dentro del pliego."""
    r = _motivo(
        _con(title="Optical filters, various"),
        texto=("First Article Test required. Technical Data Package (TDP) "
               "shall be delivered. Conforms to MIL-PRF-25690."),
    )
    assert "clausula de alta friccion" in r, r


def test_un_numero_de_parte_que_parece_clausula_no_descarta():
    """52.209-3 con el punto escapado: "52x209-3" no es la clausula."""
    r = _motivo(_con(), texto="Drawing revision 52x209-3")
    assert r == "", r


# ---------------------------------------------------------------------------
# 6) SET-ASIDE OBLIGATORIO
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("valor", [
    "No Set aside used", "Unrestricted", "NONE", "", None, "Full and Open",
    "N/A", "sin set-aside",
])
def test_sin_reserva_de_pequena_empresa_no_sale(valor):
    r = _motivo(_con(set_aside=valor))
    assert "sin Small Business Set-aside" in r, r


@pytest.mark.parametrize("valor", [
    "Total Small Business Set-Aside", "Partial Small Business Set-Aside",
    "8(a) Set-Aside", "HUBZone Set-Aside", "SDVOSB Set-Aside",
    "WOSB Set-Aside", "SBA", "EDWOSB",
])
def test_cualquier_reserva_de_pequena_empresa_cuenta(valor):
    assert hr.motivo_bloqueo(_con(set_aside=valor)) == "", valor


def test_no_se_reutiliza_filters_porque_ese_permite_lo_que_aqui_no():
    """
    filters.set_aside_permitido devuelve True para Unrestricted y N/A:
    para L.A.M.B. presentarse, lo que no reconoce no es un motivo de
    descartar. Para NOTIFICAR es justo al reves. Comprobado aqui para que
    nadie lo "arregle" unificando los dos.
    """
    ok, _ = filters.set_aside_permitido({"typeOfSetAside": "Unrestricted"})
    assert ok is True
    assert "sin Small Business Set-aside" in hr.motivo_bloqueo(
        _con(set_aside="Unrestricted"))


# ---------------------------------------------------------------------------
# 7) DIAS HASTA EL CIERRE
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("dias", [0, 1, 2, 3, 4])
def test_con_menos_de_5_dias_no_sale(dias):
    r = _motivo(_con(diagnostico={"days_to_deadline": dias}))
    assert "cierre demasiado pronto" in r, r
    assert str(dias) in r, r


@pytest.mark.parametrize("dias", [5, 6, 30, 120])
def test_con_5_dias_o_mas_si_sale(dias):
    assert hr.motivo_bloqueo(
        _con(diagnostico={"days_to_deadline": dias})) == "", dias


def test_sin_fecha_de_cierre_falla_cerrada():
    """No se puede demostrar los dias: no se envia, no se adivina."""
    for diag in ({"days_to_deadline": None}, {}, None, "pronto"):
        r = _motivo(_con(diagnostico=diag))
        assert "sin fecha de cierre verificable" in r, (diag, r)


# ---------------------------------------------------------------------------
# 8) GANANCIA NETA
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("ganancia", [0, 1, 7999.0, 7999.99])
def test_por_debajo_de_8000_no_sale(ganancia):
    r = _motivo(_con(ganancia_neta_usd=ganancia))
    assert "por debajo de" in r, r
    assert "8000" in r, r


@pytest.mark.parametrize("ganancia", [8000.0, 8001.0, 12000.0, 50000.0])
def test_con_8000_o_mas_si_sale(ganancia):
    assert hr.motivo_bloqueo(_con(ganancia_neta_usd=ganancia)) == "", ganancia


def test_se_mide_contra_la_neta_y_no_contra_la_bruta():
    """
    EL RIESGO REAL: 8.000 BRUTOS son ~7.700 netos tras el factoring, o
    sea que una operacion a la justa no llega. Si el umbral se midiera
    contra la bruta, el filtro dejaria pasar justo las que no rentan.
    """
    # 8.000 bruta con factoring -> menos de 8.000 netas -> bloqueado.
    bruta = 8000.0
    factoring = bruta * config.FACTORING_PCT
    neta = bruta - factoring
    assert neta < 8000, neta
    r = _motivo(_con(ganancia_neta_usd=neta))
    assert "por debajo de" in r, r
    # Con la bruta pasaria: por eso el campo es `ganancia_neta_usd`.
    assert hr.motivo_bloqueo(_con(ganancia_neta_usd=bruta,
                                  valor_contrato_usd=99999.0)) == ""


def test_sin_ganancia_falla_cerrada():
    for v in (None, "a consultar", "", [1], True, object()):
        r = _motivo(_con(ganancia_neta_usd=v))
        assert "sin ganancia neta verificable" in r, (v, r)


def test_una_ganancia_mayor_que_el_contrato_es_un_numero_inflado():
    r = _motivo(_con(ganancia_neta_usd=90000.0, valor_contrato_usd=60000.0))
    assert "inconsistente" in r, r
    # Sin valor no hay contra que comparar, pero el umbral de arriba ya
    # se cumplio: no se bloquea por una comprobacion imposible de hacer.
    assert hr.motivo_bloqueo(_con(ganancia_neta_usd=12000.0,
                                  valor_contrato_usd=None)) == ""


def test_los_dos_de_la_ficha_pasan():
    """La ficha de test_formato: 19.892,50 netos contra 85.000 de contrato."""
    r = hr.motivo_bloqueo(dict(
        FICHA, diagnostico={"days_to_deadline": 30}))
    # La ficha trae set_aside "Small Business" y la fecha relativa.
    assert r == "", r


# ---------------------------------------------------------------------------
# 9) NUNCA LANZA, Y FALLA CERRADA
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("entrada", [
    None, "no es un dict", 42, [], (), {"foo": "bar"}, {"diagnostico": None},
])
def test_nunca_lanza_con_entradas_basura(entrada):
    r = hr.motivo_bloqueo(entrada)
    assert isinstance(r, str) and r, repr(r)
    assert hr.rechazado(entrada) is True


@pytest.mark.parametrize("campo,valor", [
    ("title", None), ("title", object()), ("agencia", 12345),
    ("psc", []), ("set_aside", object()),
    ("ganancia_neta_usd", object()), ("valor_contrato_usd", object()),
    ("diagnostico", "roto"), ("diagnostico", {"days_to_deadline": []}),
])
def test_nunca_lanza_con_valores_torcidos(campo, valor):
    a = _con(**{campo: valor})
    r = hr.motivo_bloqueo(a)
    assert isinstance(r, str), r


def test_si_no_se_puede_evaluar_no_se_envia():
    """Fallar al validar no puede convertirse en un envio."""
    assert hr.rechazado(None) is True


# ---------------------------------------------------------------------------
# 10) EL FILTRADO: LOS BLOQUEADOS NO OCUPAN PLAZA
# ---------------------------------------------------------------------------
def test_el_filtro_quita_los_bloqueados_y_conserva_el_orden():
    viables = [
        (9, _con(hard_reject="")),
        (8, _con(hard_reject="oficina de alto riesgo: DLA AVIATION")),
        (7, _con(hard_reject="")),
        (6, _con(hard_reject="PSC de armamento o defensa: 1650")),
        (5, _con(hard_reject="")),
    ]
    fuera = scanner.filtrar_notificables(viables)
    assert [p for p, _ in fuera] == [9, 7, 5], fuera
    # El orden relativo se conserva: luego se recorta por el.
    assert fuera == [viables[i] for i in (0, 2, 4)]


def test_un_bloqueado_no_ocupa_una_plaza_de_notificacion():
    """
    Los 10 primeros bloqueados NO pueden comerse MAX_NOTIFICACIONES: si
    el filtro va despues del recorte, el aviso 11 no sale y el canal
    queda en silencio sin que nadie se entere de por que.
    """
    bloqueados = [(100 - i, _con(hard_reject="palabra clave de defensa: HIMARS"))
                  for i in range(config.MAX_NOTIFICACIONES)]
    sanos = [(10, _con(hard_reject="")), (9, _con(hard_reject=""))]

    # El orden en que lo hace el escaner.
    notificables = scanner.filtrar_notificables(bloqueados + sanos)
    top = notificables[: config.MAX_NOTIFICACIONES]

    assert len(top) == 2, top
    assert [p for p, _ in top] == [10, 9], top
    # Y sin el filtro, ese mismo lote daria 10 notificaciones todas bloqueadas.
    assert len((bloqueados + sanos)[: config.MAX_NOTIFICACIONES]) == \
        config.MAX_NOTIFICACIONES


def test_un_registro_anterior_sin_la_clave_sigue_pasando():
    """Retrocompatibilidad: la ausencia de un dato que aun no existe no
    puede ser motivo de silenciar un aviso."""
    sin_clave = _con()
    assert "hard_reject" not in sin_clave
    assert scanner.filtrar_notificables([(5, sin_clave)]) == [(5, sin_clave)]


def test_un_registro_ilegible_no_pasa():
    assert scanner.filtrar_notificables([(5, "no es dict")]) == []


def test_el_escaner_aplica_el_filtro_antes_de_enviar():
    """La compuerta esta en el camino, y ANTES de telegram_notify.enviar."""
    src = inspect.getsource(scanner.escanear)
    i_filtro = src.find("filtrar_notificables(viables)")
    i_recorte = src.find("top = notificables[")
    i_envio = src.find("telegram_notify.enviar")
    assert i_filtro > 0, "el escaner no aplica el filtro"
    assert i_recorte > i_filtro, "el filtro va despues del recorte"
    assert i_envio > i_recorte, "el envio no es despues del filtro"
    # Y el motivo queda en el log, que es donde se diagnostica.
    assert "hard-reject" in src


def test_el_resumen_cuenta_los_bloqueados_aparte():
    src = inspect.getsource(scanner.escanear)
    assert '"hard_reject": 0' in src, "el resumen no inicializa el contador"
    assert 'resumen["hard_reject"] = bloqueadas' in src


# ---------------------------------------------------------------------------
# 11) NUNCA SALE "100/100" NI "OPTIMA" DE UN BLOQUEADO
# ---------------------------------------------------------------------------
def _analisis_100_optima() -> dict:
    """Una ficha que SI pintaria 100/100 y OPTIMA, tal cual."""
    a = dict(FICHA)
    a["diagnostico"] = {"verdict": fe.VEREDICTOS[0] if hasattr(fe, "VEREDICTOS")
                        else "CANDIDATE_RFQ", "score": 100,
                        "days_to_deadline": 30, "matched_rules": [],
                        "key_findings": [], "motivo_rfq": ""}
    a["cumple"] = []
    a["entregas"] = []
    return a


def test_la_ficha_de_un_bloqueado_si_pintaria_100_y_optima():
    """Justo por eso el filtro tiene que quitarselo: la ficha no distingue."""
    a = _analisis_100_optima()
    a["agencia"] = "NAVSUP Weapon Systems Support / Mechanicsburg PA"
    a["hard_reject"] = hr.motivo_bloqueo(a)

    html = tn.formatear_analisis(a)
    # La ficha, mirada en solitario, lo pintaria optimo...
    assert "100/100" in html, html[:400]
    assert complejidad.evaluar(a)[0] == complejidad.OPTIMA, \
        complejidad.evaluar(a)
    # ...pero nunca llega a formatearse: el filtro lo quita antes.
    assert a["hard_reject"], "tenia que estar bloqueado"
    assert scanner.filtrar_notificables([(100, a)]) == []


def test_un_bloqueado_no_llega_al_bucle_de_envio():
    """El motivo de bloqueo no es decorativo: sale en el log y no en el envio."""
    a = _analisis_100_optima()
    a["ganancia_neta_usd"] = 1000.0          # por debajo del minimo
    a["set_aside"] = "No Set aside used"
    a["hard_reject"] = hr.motivo_bloqueo(a)
    assert "sin Small Business Set-aside" in a["hard_reject"]

    assert scanner.filtrar_notificables([(100, a)]) == []
    # Y el motivo es accionable: dice cual de las dos reglas fallo.
    assert "8000" in hr.motivo_bloqueo(_con(ganancia_neta_usd=1000.0))


# ---------------------------------------------------------------------------
# 12) LA CONSULTA A SAM.GOV (requisito 3)
# ---------------------------------------------------------------------------
def test_el_indice_no_pide_ningun_psc_bloqueado():
    """
    Pedir un PSC bloqueado gastaba una peticion del barrido en devolver
    avisos que luego no se podian notificar: codigo muerto que empujaba a
    otros fuera del tope diario.
    """
    plano = [c for grupo in config.PSC_COMERCIAL_INDICE.values()
             for c in grupo]
    assert plano, "el indice esta vacio"
    solapados = sorted(set(plano) & set(hr.PSC_BLOQUEADO))
    assert not solapados, f"el indice pide PSC bloqueados: {solapados}"


def test_el_indice_sigue_cubriendo_familias_civiles():
    """No esta sesgado a repuestos militares de DoD."""
    grupos = set(config.PSC_COMERCIAL_INDICE)
    civiles = {"51", "61", "65", "70", "75", "45", "71", "81"}
    assert civiles <= grupos, sorted(civiles - grupos)
    assert len(grupos) >= 8, sorted(grupos)
    # Y ninguna familia es de armamento: 10 (munición) y 15 (aeronaves)
    # no estan, que es lo que habria si la consulta fuera militar.
    assert not any(g in ("10", "13", "14", "15") for g in grupos), \
        sorted(grupos)


def test_la_consulta_no_restringe_agencia_naics_ni_psc(monkeypatch):
    """
    La consulta NO puede acotarse por agencia, NAICS ni PSC: esos filtros
    viven en el pipeline (filters.puntuar), y meterlos en el query string
    haria que un aviso se cayera ANTES de que nadie lo puntuara, sin que
    aparezca en ningun embudo.

    CAMBIO DE LA FASE 15: antes este test tambien prohibia `setAside`, y
    esa parte se retira a proposito. El requerimiento pide acotar la bajada
    a los Small Business Set-aside (SBA/SBP), y hacerlo EN LA CONSULTA es
    lo que ahorra la llamada a Gemini: el filtro de set-aside de
    filters.puntuar corre despues de descargar, o sea que sin esto el
    aviso sin reserva ya se bajo, ya se pago y solo luego se descarta.

    Lo que SI sigue prohibido aqui es lo de siempre, y es lo que este
    test protege de verdad: agency, naics y psc. El comportamiento del
    set-aside se comprueba en el test de al lado.
    """
    capturadas: list[dict] = []
    # La sonda del set-aside deja estado en el modulo la primera vez que
    # ve un bloque vacio; se fuerza a None para que el resultado del test
    # no dependa de en que orden se ejecute.
    monkeypatch.setattr(sam_api, "_SET_ASIDE_OK", None)

    class _R:
        status_code = 200

        def json(self):
            return {"totalRecords": 0, "opportunitiesData": []}

    def _get_falso(params, reintentos=None):
        capturadas.append(dict(params))
        return _R()

    monkeypatch.setattr(sam_api, "_get", _get_falso)
    list(sam_api.barrer(dias=6, indice_psc=True))

    assert capturadas, "no se hizo ninguna peticion"
    prohibidas = {"agency", "naics", "psc"}
    for p in capturadas:
        tocadas = sorted(k for k in p if k.lower() in prohibidas)
        assert not tocadas, f"la consulta restringe {tocadas}: {sorted(p)}"


def test_la_consulta_pide_set_aside_de_pequena_empresa(monkeypatch):
    """El acotado por set-aside va EN LA CONSULTA, con los codigos oficiales.

    SBA = Total Small Business Set-Aside (FAR 19.5) y SBP = Partial Small
    Business Set-Aside (FAR 19.5): los dos codigos de GSA para "Set-aside
    para Small Business (y Total Small Business)".
    """
    capturadas: list[dict] = []
    monkeypatch.setattr(sam_api, "_SET_ASIDE_OK", None)
    monkeypatch.setattr(sam_api.config, "SAM_SET_ASIDE_QRY", "SBA,SBP")

    class _R:
        status_code = 200

        def json(self):
            return {"totalRecords": 3, "opportunitiesData": [{}, {}, {}]}

    def _get_falso(params, reintentos=None):
        capturadas.append(dict(params))
        return _R()

    monkeypatch.setattr(sam_api, "_get", _get_falso)
    list(sam_api.barrer(dias=6, indice_psc=True))

    assert capturadas, "no se hizo ninguna peticion"
    con_set_aside = [p for p in capturadas if "setAside" in p]
    assert con_set_aside, f"la consulta no pide set-aside: {sorted(capturadas[0])}"
    for p in con_set_aside:
        assert p["setAside"] == "SBA,SBP"


def test_sin_set_aside_configurado_no_se_envia_el_parametro(monkeypatch):
    """`SAM_SET_ASIDE_QRY=""` deja la consulta exactamente como siempre.

    Es la palanca de apagado, y tiene que ser real: si el operador la
    pone vacia, no puede quedar ningun parametro colgando en el query
    string, porque nadie sabria por que la consulta cambio de comportamiento.
    """
    capturadas: list[dict] = []
    monkeypatch.setattr(sam_api, "_SET_ASIDE_OK", None)
    monkeypatch.setattr(sam_api.config, "SAM_SET_ASIDE_QRY", "")

    class _R:
        status_code = 200

        def json(self):
            return {"totalRecords": 1, "opportunitiesData": [{}]}

    def _get_falso(params, reintentos=None):
        capturadas.append(dict(params))
        return _R()

    monkeypatch.setattr(sam_api, "_get", _get_falso)
    list(sam_api.barrer(dias=6, indice_psc=True))

    assert capturadas, "no se hizo ninguna peticion"
    assert all("setAside" not in p for p in capturadas), sorted(capturadas[0])


def test_la_sonda_apaga_el_set_aside_si_filtra_a_cero(monkeypatch):
    """EL RIESGO REAL: un parametro mal escrito devuelve 0 avisos sin error.

    Si el bloque filtrado sale vacio y el mismo bloque SIN el parametro
    trae avisos, el set-aside se desactiva y se avisa con log.error. Sin
    esto, un nombre de parametro equivocado dejaria el bot ciego y todos
    los barridos dirian "sin oportunidades" sin nunca decir por que.
    """
    monkeypatch.setattr(sam_api, "_SET_ASIDE_OK", None)
    monkeypatch.setattr(sam_api.config, "SAM_SET_ASIDE_QRY", "CODIGO_QUE_NO_EXISTE")
    llamadas: list[dict] = []

    class _R:
        status_code = 200

        def __init__(self, datos):
            self._datos = datos

        def json(self):
            return self._datos

    def _get_falso(params, reintentos=None):
        llamadas.append(dict(params))
        if "setAside" in params:
            return _R({"totalRecords": 0, "opportunitiesData": []})
        return _R({"totalRecords": 7, "opportunitiesData": [{}] * 7})

    monkeypatch.setattr(sam_api, "_get", _get_falso)
    lote, total = sam_api._bloque(
        datetime(2026, 1, 1), datetime(2026, 1, 4), "o")

    assert sam_api._SET_ASIDE_OK is False, "la sonda no desactivo el parametro"
    assert total == 7 and len(lote) == 7, (total, len(lote))
    assert len(llamadas) == 2, "el control se pidio una sola vez"
    assert "setAside" in llamadas[0] and "setAside" not in llamadas[1]

    # Y a partir de ahi ya no se vuelve a enviar.
    llamadas.clear()
    list(sam_api.barrer(dias=6, indice_psc=True))
    assert all("setAside" not in p for p in llamadas), sorted(llamadas[0])


def test_el_filtro_de_acceso_deja_pasar_la_reserva_de_pequena_empresa():
    """Las convocatorias comerciales con Small Business SI llegan.

    Aqui se separan DOS cosas que se pueden confundir:

      * `hard_reject` pregunta "¿es este un set-aside de pequena empresa?".
      * `filters.set_aside_permitido` pregunta "¿puede L.A.M.B. presentarse?".

    La segunda es una regla de ELEGIBILIDAD que ya existia: en
    `config.SET_ASIDES_PERMITIDOS` solo estan los programas que L.A.M.B.
    puede presentar (Small Business, SBA, abierto), y 8(a)/HUBZone/SDVOSB
    se quedan fuera porque exigen una certificacion que no se tiene. NO es
    un sesgo militar ni un filtro nuevo, y el bloqueo duro no lo toca: la
    prueba de abajo es que sigue comportandose igual que antes.
    """
    for v in ("Total Small Business Set-Aside", "Total Small Business",
              "SBA", "Unrestricted", "N/A", "", None):
        ok, _ = filters.set_aside_permitido({"typeOfSetAside": v})
        assert ok, v

    # Los que exigen certificacion extra siguen fuera, igual que antes.
    for v in ("8(a) Set-Aside", "HUBZone Set-Aside", "SDVOSB Set-Aside"):
        ok, _ = filters.set_aside_permitido({"typeOfSetAside": v})
        assert not ok, v


def test_el_bloqueo_no_deja_pasar_un_set_aside_de_pequena_empresa_falso():
    """Y la capa DURA, que es la que decide si se notifica, exige el token."""
    assert hr.motivo_bloqueo(_con(set_aside="Total Small Business")) == ""
    assert "sin Small Business Set-aside" in hr.motivo_bloqueo(
        _con(set_aside="No Set aside used"))


# ---------------------------------------------------------------------------
# 13) INTEGRACION CON EL ANALIZADOR
# ---------------------------------------------------------------------------
def test_el_bloqueo_lee_el_titulo_y_la_descripcion():
    """`_bloqueo_duro` funciona aunque el pliego no se pueda leer."""
    a = _con(title="Guided missile canisters, spare")
    assert "palabra clave de defensa" in ga._bloqueo_duro({}, "", a)


def test_el_bloqueo_lee_el_texto_del_pliego(monkeypatch):
    """Y lee el extracto del PDF, que es donde estan las clausulas."""
    import pliego
    datos = dict(notice_id="x", descripcion="", pliego_largo="",
                 pdf_corpus="", full_text_head="",
                 pdf_excerpt="MIL-STD-2073 packaging required",
                 pdf_ok=True, pdf_motivo="", pdf_chars=20, pdf_tope=15000)
    monkeypatch.setattr(pliego, "pliego_data",
                        lambda nid, opp=None, desc="", **k: dict(datos))
    a = _con()
    assert "MIL-STD-2073" in ga._bloqueo_duro({"noticeId": "x"}, "", a)


def test_el_bloqueo_nunca_lanza():
    """Ni con el pliego roto ni con la entrada basura."""
    assert isinstance(ga._bloqueo_duro(None, None, None), str)
    assert isinstance(ga._bloqueo_duro({}, "", "no dict"), str)
    # Con `pliego_data` revientando, sigue bloqueando por titulo.
    import pliego

    def _revienta(*a, **k):
        raise RuntimeError("sin red")

    orig = pliego.pliego_data
    pliego.pliego_data = _revienta
    try:
        r = ga._bloqueo_duro({"noticeId": "x"}, "",
                             _con(title="HIMARS launchers"))
    finally:
        pliego.pliego_data = orig
    assert "palabra clave de defensa" in r, r


def test_el_lock_de_gemini_no_esta_sombreado():
    """
    REGRESION DEL BUG REAL DE ESTA FASE.

    La funcion nueva se llamo `_bloqueo` al principio, y en este modulo
    `_bloqueo` YA ERA el `threading.Lock()` de la linea 39 que serializa
    `_get_cliente`. Definir una funcion con ese nombre la sombrea, la linea
    112 (`with _bloqueo:`) recibe una funcion en vez del lock, y
    `verificar_api()` revienta con:

        TypeError: 'function' object does not support the context manager protocol

    Solo salia en el gate, porque ahi `GEMINI_API_KEY` esta puesta y
    `verificar_api` recorre la cadena de modelos de verdad; con la clave
    ausente sale antes por la linea 185 y el bug no se ve. Por eso la
    comprobacion es directa y no depende de la red.
    """
    import threading

    # `threading.Lock` es una FACTORY, no un tipo: `isinstance(x,
    # threading.Lock)` lanza TypeError. El tipo real es el de un lock nuevo.
    tipo_lock = type(threading.Lock())
    assert isinstance(ga._bloqueo, tipo_lock), \
        f"_bloqueo tiene que seguir siendo el lock, es {type(ga._bloqueo)}"
    # La funcion nueva vive debajo, con otro nombre.
    assert callable(ga._bloqueo_duro)
    assert ga._bloqueo_duro is not ga._bloqueo

    # Y el lock sigue funcionando como lock: entrar y salir.
    with ga._bloqueo:
        pass

    # Que `_get_cliente` siga pudiendo construir un cliente (es lo que
    # protege el lock) sin TypeError.
    cliente = ga._get_cliente()
    assert cliente is not None


def test_el_analisis_lleva_la_clave_al_mismo_nivel_que_viable():
    """Y no dentro de `diagnostico`, que es capa de riesgo y no de envio."""
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "gemini_analyzer.py"), encoding="utf-8").read()
    assert 'a["hard_reject"] = _bloqueo_duro(opp, descripcion, a)' in src
    assert "return a" in src
    # La llamada al motor de friccion sigue intacta.
    assert "diagnostico = _diagnostico(opp, descripcion, corpus," in src
    # Y el lock de la linea 39 sigue intacto y con su nombre original.
    assert "_bloqueo = threading.Lock()" in src
    assert "with _bloqueo:" in src


# ---------------------------------------------------------------------------
# 14) EL SCORING NO SE MUEVE
# ---------------------------------------------------------------------------
def test_el_scoring_de_friction_engine_no_se_toca():
    """hard_reject es una capa aparte: no muta el Diagnostico ni el Contexto."""
    texto = ("Brand Name or Equal commercial laptops. Lowest Price "
             "Technically Acceptable.")
    ctx = fe.Contexto(titulo="Laptops", agencia="USDA",
                      set_aside="Total Small Business Set-Aside",
                      monto=60000.0, margen_neto=20.0)
    antes = fe.evaluar(texto, ctx)
    hr.motivo_bloqueo(_con(hard_reject="x"))
    despues = fe.evaluar(texto, ctx)
    assert antes == despues, (antes, despues)
    assert "hard_reject" not in antes.a_dict(), sorted(antes.a_dict())


def test_hard_reject_es_un_modulo_puro():
    """Ni red, ni store, ni Gemini, ni Telegram: solo `re` y `config`.

    Se mira el ARBOL de importaciones y no el texto del fichero, porque el
    docstring menciona `telegram_notify.enviar` para explicar donde corre
    la capa, y leer el texto daria un falso positivo por una palabra que
    esta explicando, no usando.
    """
    import ast
    ruta = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "hard_reject.py")
    arbol = ast.parse(open(ruta, encoding="utf-8").read(), filename=ruta)
    importados: set = set()
    for nodo in ast.walk(arbol):
        if isinstance(nodo, ast.Import):
            importados |= {a.name.split(".")[0] for a in nodo.names}
        elif isinstance(nodo, ast.ImportFrom) and nodo.module:
            importados.add(nodo.module.split(".")[0])
    permitidos = {"__future__", "re", "config"}
    assert importados <= permitidos, sorted(importados - permitidos)


def test_hard_reject_esta_en_la_lista_de_limpieza():
    """Hereda el chequeo de definiciones duplicadas."""
    import test_limpieza
    assert "hard_reject.py" in test_limpieza.MODULOS


def test_los_umbrales_vienen_de_config_y_son_sobreescribibles():
    assert config.HARD_REJECT_MIN_DIAS == 5, config.HARD_REJECT_MIN_DIAS
    assert config.HARD_REJECT_MIN_GANANCIA == 8000, \
        config.HARD_REJECT_MIN_GANANCIA
    # Y estan separados de DIAMANTE_*: son preguntas distintas.
    assert config.DIAMANTE_GANANCIA_MIN == 8000


if __name__ == "__main__":
    codigo = pytest.main(["-q", "--no-header", __file__])
    print()
    print("RESULTADO: " + ("el bloqueo duro corta lo que hay que cortar "
                           "y deja pasar lo que si se puede ofertar, en verde"
                           if codigo == 0 else "FALLA"))
    sys.exit(codigo)
