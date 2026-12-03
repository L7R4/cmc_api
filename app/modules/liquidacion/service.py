# app/modules/liquidacion/service.py
"""
Servicios para el módulo de liquidaciones.
"""
import datetime
import json
import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException
from sqlalchemy import and_, case, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.db.models import (
    Ajuste,
    DeduccionAplicacion,
    Deduccion,
    Conceptos,
    DetalleLiquidacion,
    DetalleFacturacionCMC,
    FacturacionCMC,
    ListadoMedico,
    Liquidacion,
    LiquidacionAdelantoItem,
    LoteAjuste,
    ObrasSociales,
    Pago,
    PagoMedico,
    Recibo,
)
from app.modules.medicos.busqueda import criterio_socio


# ==============================
# Helpers
# ==============================

def _dec(v) -> float:
    if v is None:
        return 0.0
    if isinstance(v, Decimal):
        return float(v)
    return float(v)


def to_dec(x) -> Decimal:
    try:
        return Decimal(str(x or "0")).quantize(Decimal("0.01"))
    except Exception:
        return Decimal("0")


# De qué columna de `detalle_facturacion` sale honorarios/gastos para la liquidación,
# según el ROL que cumplió el socio en esa fila (`tpo_funcion` legacy). Antes era una
# cadena if/elif cuyo `else` se comportaba igual que 'H' — cualquier letra no
# contemplada (o basura en la columna) se liquidaba en silencio como si fuera el
# médico principal. Reemplazada por esta tabla explícita + `observados` (ver más abajo)
# para que agregar un rol sea una línea y una letra desconocida sea RUIDOSA, no muda.
_REPARTO_POR_FUNCION: dict[str, tuple[Optional[str], Optional[str]]] = {
    "H":  ("honorarios", None),      # médico / cirujano
    "HG": ("honorarios", "gastos"),  # médico + gastos en la misma fila
    "G":  (None,         "gastos"),  # sólo gastos
    "A":  ("ayudante",   None),      # ayudante
    "P":  ("honorarios", None),      # pediatra — honorarios de SU propio código
}


def repartir_honorarios_gastos(
    df: DetalleFacturacionCMC,
    reparto: Optional[tuple[Optional[str], Optional[str]]] = None,
) -> tuple[Decimal, Decimal]:
    """(honorarios, gastos) que le tocan a quien cobra esta fila de `detalle_facturacion`.

    Lo usan las facturas (`detalle_liquidacion`) y los adelantos: tiene que dar lo mismo.
    En `detalle_facturacion` honorarios/gastos/ayudante son el valor de UNA unidad y
    importe_total = (h + g + a − coseguro) × cantidad × sesión. El desglose del pago
    tiene que escalar igual: si no, la suma de honorarios + gastos queda por debajo
    del bruto (factura 1091: $29,0 M contra $39,0 M) y las deducciones que se calculan
    sobre honorarios o sobre gastos toman una base más chica que la real.
    Una función que no se conoce se reparte como 'H' (ver `build_detalles_from_cmc`).
    """
    if reparto is None:
        reparto = _REPARTO_POR_FUNCION.get((df.tpo_funcion or "H").upper(), _REPARTO_POR_FUNCION["H"])
    col_hon, col_gas = reparto
    multiplicador = Decimal(df.cantidad or 1) * Decimal(df.sesion or 1)
    honorarios = to_dec(getattr(df, col_hon)) * multiplicador if col_hon else Decimal("0")
    gastos = to_dec(getattr(df, col_gas)) * multiplicador if col_gas else Decimal("0")
    # Manda lo PAGADO (`importe_total`). Hay filas en que se paga menos que el valor de la unidad por
    # cantidad × sesión: un total cargado a mano (`manual` = 'M', p. ej. OSSIMRA-Boreal 06/2026), una
    # segunda práctica al 75 % o una sesión de más que no se reconoce. Si se dejaban así, las
    # contribuciones sobre honorarios (la 100) tomaban una base mayor que lo cobrado y el desglose no
    # sumaba el bruto. Se reparte como el sistema anterior (ver `_reparto_de_lo_pagado`).
    pagado = to_dec(getattr(df, "importe_total", None))
    if pagado > 0 and honorarios + gastos - pagado > Decimal("0.02"):
        honorarios, gastos = _reparto_de_lo_pagado(honorarios, gastos, pagado, multiplicador)
    return honorarios, gastos


def _reparto_de_lo_pagado(
    honorarios: Decimal, gastos: Decimal, pagado: Decimal, unidades: Decimal
) -> tuple[Decimal, Decimal]:
    """(honorarios, gastos) de una fila que se cobró por menos que honorarios + gastos (ya × unidades).

    Regla del sistema anterior (convención con que se cargan las facturas en `liquidacion_detalles`:
    fact_gastos = gastos × sesión × cantidad, fact_honorarios = total − fact_gastos):

    - Si lo pagado es justo el valor de menos unidades (cantidad 2 que se cobra como 1), se liquidan
      esas unidades: honorarios y gastos de cada una, sin tocar.
    - Si no, los gastos quedan enteros y lo que falta sale de los honorarios, aunque den negativos
      (honorarios 4.912,50 + gastos 4.000 cobrado 2.612,50 → −1.387,50 / 4.000).

    Una fila sin gastos queda toda en honorarios y una sin honorarios, toda en gastos.
    """
    dos = Decimal("0.01")
    if gastos == 0:
        return pagado, Decimal("0.00")
    if honorarios == 0:
        return Decimal("0.00"), pagado
    if unidades > 1:
        por_unidad_h, por_unidad_g = honorarios / unidades, gastos / unidades
        cobradas = (pagado / (por_unidad_h + por_unidad_g)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        if 1 <= cobradas < unidades:
            h = (por_unidad_h * cobradas).quantize(dos, rounding=ROUND_HALF_UP)
            g = (por_unidad_g * cobradas).quantize(dos, rounding=ROUND_HALF_UP)
            if abs(h + g - pagado) <= Decimal("0.02"):
                return pagado - g, g
    return pagado - gastos, gastos


def condicion_ajustes_de_liquidacion(liq: Liquidacion) -> list:
    """Condiciones sobre LoteAjuste: los ajustes que le tocan a esta liquidación.

    Los ajustes pertenecen al pago por `pago_id` (el operador pasa el lote a L y queda
    en el pago abierto). Dentro del pago, un lote con factura se muestra en la
    liquidación de esa factura; si esa factura no está en el pago, o el lote no tiene
    factura (sin_factura), no se atribuye a ninguna liquidación, pero igual cuenta en
    los totales del pago y de cada médico. Una liquidación anterior a `factura_id`
    (NULL) conserva el criterio viejo: obra social + período, sólo lotes sin factura.
    """
    conds = [LoteAjuste.pago_id == liq.pago_id]
    if liq.factura_id is not None:
        conds.append(LoteAjuste.factura_id == liq.factura_id)
    else:
        conds += [
            LoteAjuste.factura_id.is_(None),
            LoteAjuste.obra_social_id == liq.obra_social_id,
            LoteAjuste.mes_periodo == liq.mes_periodo,
            LoteAjuste.anio_periodo == liq.anio_periodo,
        ]
    return conds



# ================================================
# Porcentaje de pago de la factura (IOSCOR 98 / 98,4 %, el resto 100 %)
# ================================================
PORCENTAJE_PAGO_MIN = Decimal("0.01")
PORCENTAJE_PAGO_MAX = Decimal("200")
# Más de 100 sólo como último recurso para conciliar un resto que nada justifica; la pantalla lo avisa.

# honorarios y gastos se multiplican por separado y se redondean al centavo (como el sistema anterior);
# el resto del importe (coseguro, ayudante no repartido) se multiplica aparte.
_SQL_DETALLE_LIQUIDADO = """
    UPDATE detalle_liquidacion SET
        honorarios = ROUND(honorarios_facturado * CAST(:p AS DECIMAL(7,2)) / 100, 2),
        gastos = ROUND(gastos_facturado * CAST(:p AS DECIMAL(7,2)) / 100, 2),
        importe_total = ROUND(honorarios_facturado * CAST(:p AS DECIMAL(7,2)) / 100, 2)
                      + ROUND(gastos_facturado * CAST(:p AS DECIMAL(7,2)) / 100, 2)
                      + ROUND((importe_facturado - honorarios_facturado - gastos_facturado) * CAST(:p AS DECIMAL(7,2)) / 100, 2)
    WHERE liquidacion_id = :liq
"""


def validar_porcentaje_pago(valor) -> Decimal:
    try:
        p = Decimal(str(valor)).quantize(Decimal("0.01"))
    except Exception:
        raise HTTPException(422, "El porcentaje de pago no es un número")
    if p < PORCENTAJE_PAGO_MIN or p > PORCENTAJE_PAGO_MAX:
        raise HTTPException(422, f"El porcentaje de pago tiene que estar entre {PORCENTAJE_PAGO_MIN} y {PORCENTAJE_PAGO_MAX}")
    return p


async def _aplicar_porcentaje_a_ajustes(db: AsyncSession, porcentaje: Decimal, filtro: str, params: dict) -> None:
    """Multiplica por el porcentaje los ajustes que cumplen `filtro` (sobre lote_ajuste `l`), partiendo siempre de lo cargado."""
    await db.execute(text(
        "UPDATE ajuste a JOIN lote_ajuste l ON l.id = a.lote_id "
        "SET a.honorarios_facturado = COALESCE(a.honorarios_facturado, a.honorarios), "
        "    a.gastos_facturado = COALESCE(a.gastos_facturado, a.gastos) "
        f"WHERE {filtro}"
    ), params)
    await db.execute(text(
        "UPDATE ajuste a JOIN lote_ajuste l ON l.id = a.lote_id "
        "SET a.honorarios = ROUND(a.honorarios_facturado * CAST(:p AS DECIMAL(7,2)) / 100, 2), "
        "    a.gastos = ROUND(a.gastos_facturado * CAST(:p AS DECIMAL(7,2)) / 100, 2) "
        f"WHERE {filtro}"
    ), {**params, "p": str(porcentaje)})


async def recalcular_totales_de_lotes(db: AsyncSession, lote_ids) -> None:
    """Deja `total_debitos` y `total_creditos` de cada lote igual a la suma de sus ajustes ahora. Se llama cada vez que
    cambia el IMPORTE de los ajustes sin pasar por cargar o editar un ítem: al aplicarse o restaurarse el porcentaje de
    pago de un ítem. Si no, el encabezado, el listado y la vista previa mostraban lo cargado mientras el pago tomaba
    lo pagado (H-005). Sólo hace flush."""
    ids = sorted({int(i) for i in lote_ids})
    if not ids:
        return
    sumas = {
        int(lid): (Decimal(str(d or 0)), Decimal(str(c or 0)))
        for lid, d, c in (await db.execute(
            select(
                Ajuste.lote_id,
                func.sum(case((Ajuste.tipo == "d", Ajuste.honorarios + Ajuste.gastos), else_=0)),
                func.sum(case((Ajuste.tipo == "c", Ajuste.honorarios + Ajuste.gastos), else_=0)),
            ).where(Ajuste.lote_id.in_(ids)).group_by(Ajuste.lote_id)
        )).all()
    }
    for lote in (await db.execute(
        select(LoteAjuste).where(LoteAjuste.id.in_(ids)).execution_options(populate_existing=True)
    )).scalars().all():
        deb, cred = sumas.get(lote.id, (Decimal("0"), Decimal("0")))
        lote.total_debitos = deb
        lote.total_creditos = cred
    await db.flush()


async def restaurar_ajustes_facturados(
    db: AsyncSession, *, pago_id: Optional[int] = None, lote_id: Optional[int] = None, factura_id: Optional[int] = None,
) -> None:
    """Devuelve a los ajustes lo que se cargó (antes del porcentaje de pago). Se llama cuando el lote sale del pago,
    el pago se elimina o la factura sale del pago."""
    filtros = ["a.honorarios_facturado IS NOT NULL"]
    params: dict = {}
    if lote_id is not None:
        filtros.append("l.id = :lote")
        params["lote"] = lote_id
    if pago_id is not None:
        filtros.append("l.pago_id = :pago")
        params["pago"] = pago_id
    if factura_id is not None:
        filtros.append("l.factura_id = :fac")
        params["fac"] = factura_id
    await db.execute(text(
        "UPDATE ajuste a JOIN lote_ajuste l ON l.id = a.lote_id "
        "SET a.honorarios = a.honorarios_facturado, a.gastos = a.gastos_facturado, "
        "    a.honorarios_facturado = NULL, a.gastos_facturado = NULL "
        f"WHERE {' AND '.join(filtros)}"
    ), params)
    # Los lotes afectados vuelven a mostrar lo cargado (ver recalcular_totales_de_lotes).
    cond = []
    if lote_id is not None:
        cond.append(LoteAjuste.id == lote_id)
    if pago_id is not None:
        cond.append(LoteAjuste.pago_id == pago_id)
    if factura_id is not None:
        cond.append(LoteAjuste.factura_id == factura_id)
    if cond:
        await recalcular_totales_de_lotes(db, (await db.execute(select(LoteAjuste.id).where(*cond))).scalars().all())


async def aplicar_porcentaje_pago(db: AsyncSession, liq: Liquidacion, porcentaje) -> list[int]:
    """Fija el porcentaje de pago de la liquidación y lo aplica a sus renglones (NO a los ajustes de su factura:
    cada ajuste lleva su propio porcentaje).

    Siempre parte de lo facturado, así que cambiarlo varias veces no acumula redondeos. Devuelve los médicos
    (listado_medico.ID) cuyo monto cambió, para refrescar su recibo. No recalcula totales ni deducciones.
    """
    p = validar_porcentaje_pago(porcentaje)
    liq.porcentaje_pago = p
    await db.execute(text(
        "UPDATE detalle_liquidacion SET honorarios_facturado = honorarios, gastos_facturado = gastos, importe_facturado = importe_total "
        "WHERE liquidacion_id = :liq AND honorarios_facturado IS NULL"
    ), {"liq": liq.id})
    await db.execute(text(_SQL_DETALLE_LIQUIDADO), {"liq": liq.id, "p": str(p)})
    medicos = set((await db.execute(
        select(DetalleLiquidacion.medico_id).where(DetalleLiquidacion.liquidacion_id == liq.id).distinct()
    )).scalars().all())
    await db.flush()
    return sorted(int(m) for m in medicos)


async def aplicar_porcentaje_a_lote(db: AsyncSession, lote: LoteAjuste) -> None:
    """Cuando un lote entra al pago (C -> L), cada ajuste con un porcentaje propio (ajuste.porcentaje_pago) distinto
    de 100 se multiplica por él; los demás quedan como se cargaron. Vale para lotes con y sin factura: el ajuste NO
    toma el porcentaje que tenga la factura en el pago. Al salir el lote del pago se restauran (restaurar_ajustes_facturados)."""
    if lote.pago_id is None:
        return
    distintos = (await db.execute(
        select(Ajuste.porcentaje_pago).where(Ajuste.lote_id == lote.id, Ajuste.porcentaje_pago.is_not(None)).distinct()
    )).scalars().all()
    for p in distintos:
        if Decimal(p) != Decimal("100"):
            await _aplicar_porcentaje_a_ajustes(
                db, Decimal(p), "l.id = :lote AND a.porcentaje_pago = CAST(:ap AS DECIMAL(6,2))",
                {"lote": lote.id, "ap": str(Decimal(p))},
            )
    await recalcular_totales_de_lotes(db, [lote.id])


async def porcentaje_pago_sugerido(db: AsyncSession, obra_social_id: int) -> Decimal:
    """El último porcentaje con que se pagó una factura de esta obra social (100 si nunca se pagó)."""
    p = await db.scalar(
        select(Liquidacion.porcentaje_pago).where(Liquidacion.obra_social_id == obra_social_id)
        .order_by(Liquidacion.id.desc()).limit(1)
    )
    return Decimal(p) if p is not None else Decimal("100.00")


# ================================================
# Cobertura de los lotes: un lote con factura sólo puede estar en un pago si su factura
# está en ese pago o ya fue pagada (está en un pago cerrado o pagado)
# ================================================
async def factura_en_pago(db: AsyncSession, factura_id: int, pago_id: int) -> bool:
    """¿La factura tiene su liquidación en ese pago?"""
    return (await db.execute(
        select(Liquidacion.id).where(Liquidacion.pago_id == pago_id, Liquidacion.factura_id == factura_id).limit(1)
    )).first() is not None


async def factura_pagada(
    db: AsyncSession, factura_id: int, *, excepto_pago_id: Optional[int] = None, tambien_excepto: Optional[int] = None,
) -> bool:
    """¿La factura ya fue pagada, es decir, está en un pago cerrado (C) o pagado (P)?

    `excepto_pago_id` deja afuera el pago en cuestión (para ver si la factura se pagó en OTRO) y
    `tambien_excepto` un segundo pago, el que está por eliminarse.
    """
    stmt = (
        select(Liquidacion.id)
        .join(Pago, Pago.id == Liquidacion.pago_id)
        .where(Liquidacion.factura_id == factura_id, Pago.estado.in_(["C", "P"]))
    )
    for excluido in (excepto_pago_id, tambien_excepto):
        if excluido is not None:
            stmt = stmt.where(Liquidacion.pago_id != excluido)
    return (await db.execute(stmt.limit(1))).first() is not None


async def factura_habilita_lote(
    db: AsyncSession, factura_id: int, pago_id: int, *, excepto_pago_id: Optional[int] = None,
) -> bool:
    """¿Un lote de esa factura puede estar en el pago? Sí si la factura está en ese pago o ya fue pagada en otro."""
    if await factura_en_pago(db, factura_id, pago_id):
        return True
    return await factura_pagada(db, factura_id, excepto_pago_id=pago_id, tambien_excepto=excepto_pago_id)


async def lotes_sin_cobertura(
    db: AsyncSession, pago_id: int, *, factura_id: Optional[int] = None, excepto_pago_id: Optional[int] = None,
    estados: tuple[str, ...] = ("L",),
) -> list[LoteAjuste]:
    """Los lotes con factura del pago cuya factura ya no está en el pago ni fue pagada en otro.

    `factura_id` limita a una factura (cuando se la acaba de sacar del pago) y `excepto_pago_id` es un pago
    que se considera ya eliminado (no cuenta como pago de la factura).
    """
    stmt = select(LoteAjuste).where(
        LoteAjuste.pago_id == pago_id, LoteAjuste.estado.in_(estados), LoteAjuste.factura_id.is_not(None),
    )
    if factura_id is not None:
        stmt = stmt.where(LoteAjuste.factura_id == factura_id)
    lotes = (await db.execute(stmt.order_by(LoteAjuste.id))).scalars().all()
    habilitada: dict[int, bool] = {}
    sin: list[LoteAjuste] = []
    for lote in lotes:
        if lote.factura_id not in habilitada:
            habilitada[lote.factura_id] = await factura_habilita_lote(
                db, lote.factura_id, pago_id, excepto_pago_id=excepto_pago_id
            )
        if not habilitada[lote.factura_id]:
            sin.append(lote)
    return sin


async def sacar_lotes_del_pago(db: AsyncSession, lotes: list[LoteAjuste]) -> list[int]:
    """Saca los lotes del pago: vuelven a «cerrado», sin pago, y sus ajustes recuperan lo cargado (sin porcentaje).

    Devuelve los médicos (listado_medico.ID) con ajustes en esos lotes, para refrescar su resumen.
    Sólo hace flush: el commit queda a cargo del llamador.
    """
    if not lotes:
        return []
    ids = [l.id for l in lotes]
    medicos = sorted(int(m) for m in (await db.execute(
        select(Ajuste.medico_id).where(Ajuste.lote_id.in_(ids)).distinct()
    )).scalars().all())
    for lote in lotes:
        await restaurar_ajustes_facturados(db, lote_id=lote.id)
        lote.pago_id = None
        lote.estado = "C"
    await db.flush()
    return medicos


# ================================================
# Poblar detalles de liquidación desde detalle_facturacion (CMC)
# ================================================
async def build_detalles_from_cmc(db: AsyncSession, liquidacion_id: int) -> dict:
    """Copia las prestaciones cerradas de la factura al detalle de la liquidación.

    Devuelve el resumen de la carga para mostrárselo al operador:
    `total` (prestaciones cerradas de la factura), `cargadas`, `ya_liquidadas` (estaban en
    otra liquidación), `sin_medico` (socios que no están en el padrón, descartadas),
    `importe_cero` (descartadas), `reservadas` (están en un adelanto y las paga ese adelanto) y
    `funcion_desconocida` (se cargaron igual como 'H').
    """
    resumen: dict = {
        "total": 0, "cargadas": 0, "ya_liquidadas": 0,
        "importe_cero": 0, "sin_medico": [], "funcion_desconocida": 0,
        "reservadas": 0, "importe_reservado": "0.00", "adelantos_reservantes": [],
    }
    liq = (await db.execute(
        select(Liquidacion).where(Liquidacion.id == liquidacion_id)
    )).scalars().first()
    if not liq:
        return resumen

    anio, mes, os_id = int(liq.anio_periodo), int(liq.mes_periodo), int(liq.obra_social_id)
    periodo = f"{anio}{mes:02d}"
    cod_obr = str(os_id)

    filtros = [
        DetalleFacturacionCMC.cod_obr == cod_obr,
        DetalleFacturacionCMC.periodo == periodo,
        # Prestaciones del Colegio cerradas (A→C). Los 'L' históricos de CMC
        # quedan como histórico ya liquidado (decisión del negocio).
        DetalleFacturacionCMC.estado == "C",
    ]
    if liq.factura_id is not None:
        # Sólo las prestaciones de ESTA factura: la versión de la prestación es la de
        # la factura (original = 1, complementarias = 2, 3…).
        version = (await db.execute(
            select(FacturacionCMC.version).where(FacturacionCMC.id_prestaciones == liq.factura_id)
        )).scalar_one_or_none()
        if version is not None:
            filtros.append(DetalleFacturacionCMC.version == version)

    cmc_rows = (await db.execute(select(DetalleFacturacionCMC).where(*filtros))).scalars().all()

    resumen["total"] = len(cmc_rows)
    if not cmc_rows:
        return resumen

    # Cargar de una vez todos los médicos involucrados para evitar N+1
    cod_meds = {r.cod_med for r in cmc_rows}
    medico_map: dict[str, int] = {}
    lm_rows = (await db.execute(
        select(ListadoMedico.NRO_SOCIO, ListadoMedico.ID).where(
            ListadoMedico.NRO_SOCIO.in_([int(c) for c in cod_meds if c is not None])
        )
    )).all()
    for nro_socio, lm_id in lm_rows:
        medico_map[str(nro_socio)] = lm_id

    # Prestaciones ya liquidadas en CUALQUIER Liquidacion (no solo esta), para
    # no volver a pagarlas si se crea una segunda liquidación del mismo
    # OS+período en otro pago, y para que una complementaria solo traiga las
    # filas nuevas de detalle_facturacion (las de la versión anterior ya
    # están acá y quedan excluidas). Ver diagnóstico C3.
    candidate_ids = [df.id_detalle_prestaciones for df in cmc_rows]
    existing_cmc = set((await db.execute(
        select(DetalleLiquidacion.cmc_detalle_id)
        .where(DetalleLiquidacion.cmc_detalle_id.in_(candidate_ids))
    )).scalars().all())

    # Prestaciones reservadas por un adelanto (en cualquier estado): las paga el adelanto,
    # la factura entra sin ellas. Si el adelanto se elimina, quedan libres otra vez.
    reservadas = {
        int(det_id): int(adel_id)
        for det_id, adel_id in (await db.execute(
            select(LiquidacionAdelantoItem.detalle_facturacion_id, LiquidacionAdelantoItem.adelanto_id)
            .where(LiquidacionAdelantoItem.detalle_facturacion_id.in_(candidate_ids))
        )).all()
    }
    importe_reservado = Decimal("0")

    observados: list[dict] = []

    for df in cmc_rows:
        if df.id_detalle_prestaciones in existing_cmc:
            resumen["ya_liquidadas"] += 1
            continue
        if df.id_detalle_prestaciones in reservadas:
            resumen["reservadas"] += 1
            importe_reservado += to_dec(df.importe_total)
            continue

        # cod_med es BIGINT en detalle_facturacion: el driver lo devuelve int aunque el modelo
        # diga String, y medico_map se arma con claves str. Sin el str() ninguna fila
        # encontraba a su médico y la factura entraba al pago vacía.
        medico_id = medico_map.get(str(df.cod_med))
        if medico_id is None:
            observados.append({
                "cmc_detalle_id": df.id_detalle_prestaciones,
                "cod_med": df.cod_med,
                "razon": "medico_no_encontrado",
            })
            continue

        funcion = (df.tpo_funcion or "H").upper()
        reparto = _REPARTO_POR_FUNCION.get(funcion)
        if reparto is None:
            # Antes esto caía al `else` de arriba y se liquidaba como 'H' sin que
            # quedara ningún rastro. Ahora se observa y SE LIQUIDA IGUAL como 'H' (no
            # se descarta la fila: preferible pagarla al monto por defecto, visible en
            # el reporte, a dejar de pagarla en silencio). Ver auditoría 2026-09-17:
            # así se descubrió 'A2' (27 filas, $19,3M) cayendo acá — ver migración de
            # datos que lo normalizó a 'A' antes de este cambio.
            observados.append({
                "cmc_detalle_id": df.id_detalle_prestaciones,
                "cod_med": df.cod_med,
                "razon": "tpo_funcion_desconocido",
                "tpo_funcion": df.tpo_funcion,
            })
            reparto = _REPARTO_POR_FUNCION["H"]
        honorarios, gastos = repartir_honorarios_gastos(df, reparto)

        importe_total = to_dec(df.importe_total)
        if importe_total <= 0:
            observados.append({
                "cmc_detalle_id": df.id_detalle_prestaciones,
                "cod_med": df.cod_med,
                "razon": "importe_cero_o_negativo",
            })
            continue

        detalle_item = DetalleLiquidacion(
            liquidacion_id=liq.id,
            medico_id=medico_id,
            obra_social_id=os_id,
            prestacion_id=None,
            fuente="cmc",
            cmc_detalle_id=df.id_detalle_prestaciones,
            pagado=Decimal("0"),
            honorarios=honorarios,
            gastos=gastos,
            importe_total=importe_total,
            fecha_practica=df.fecha_practica,
            codigo_prestacion_cmc=df.cod_nom,
            nro_orden_cmc=df.nro_orden,
            paciente_nombre_cmc=df.nom_ape_p,
            paciente_nro_afiliado_cmc=df.dni_p,
            sesion_cmc=df.sesion or 1,
            cantidad_cmc=df.cantidad or 1,
            porcentaje_cmc=df.porc or 100,
        )
        db.add(detalle_item)
        existing_cmc.add(df.id_detalle_prestaciones)
        resumen["cargadas"] += 1

    await db.flush()

    if observados:
        print(f"[build_detalles_from_cmc] Observaciones en liq {liquidacion_id}: {json.dumps(observados)}")

    resumen["importe_reservado"] = str(importe_reservado)
    resumen["adelantos_reservantes"] = sorted(set(reservadas.values()))
    resumen["sin_medico"] = sorted({int(o["cod_med"]) for o in observados if o["razon"] == "medico_no_encontrado"})
    resumen["sin_medico_cantidad"] = sum(1 for o in observados if o["razon"] == "medico_no_encontrado")
    resumen["importe_cero"] = sum(1 for o in observados if o["razon"] == "importe_cero_o_negativo")
    resumen["funcion_desconocida"] = sum(1 for o in observados if o["razon"] == "tpo_funcion_desconocido")
    return resumen


# ================================================
# Recalcular totales de una liquidación (OS)
# ================================================
async def recalcular_totales_de_liquidacion(db: AsyncSession, liquidacion_id: int) -> None:
    liq = (await db.execute(
        select(Liquidacion).where(Liquidacion.id == liquidacion_id)
    )).scalars().first()
    if not liq:
        return

    # Bruto: suma de importes de detalles (y desglose honorarios/gastos)
    bruto_res = await db.execute(
        select(
            func.coalesce(func.sum(DetalleLiquidacion.importe_total), 0).label("bruto"),
            func.coalesce(func.sum(DetalleLiquidacion.honorarios), 0).label("honorarios"),
            func.coalesce(func.sum(DetalleLiquidacion.gastos), 0).label("gastos"),
        )
        .where(DetalleLiquidacion.liquidacion_id == liquidacion_id)
    )
    bruto_row = bruto_res.first()
    total_bruto = to_dec(bruto_row.bruto)
    total_honorarios = to_dec(bruto_row.honorarios)
    total_gastos = to_dec(bruto_row.gastos)

    # DCs de ajustes en lotes en estado='L' del pago, para esta OS+período
    dc_res = await db.execute(
        select(
            func.coalesce(
                func.sum(case((Ajuste.tipo == "d", Ajuste.honorarios + Ajuste.gastos), else_=0)), 0
            ).label("debitos"),
            func.coalesce(
                func.sum(case((Ajuste.tipo == "c", Ajuste.honorarios + Ajuste.gastos), else_=0)), 0
            ).label("creditos"),
        )
        .select_from(Ajuste)
        .join(LoteAjuste, LoteAjuste.id == Ajuste.lote_id)
        .where(
            *condicion_ajustes_de_liquidacion(liq),
            # AP = mismo lote, ya con el pago cerrado — sigue siendo "de este pago".
            LoteAjuste.estado.in_(["L", "AP"]),
        )
    )
    dc_row = dc_res.first()
    sum_debitos = to_dec(dc_row.debitos if dc_row else 0)
    sum_creditos = to_dec(dc_row.creditos if dc_row else 0)

    liq.total_honorarios = total_honorarios
    liq.total_gastos = total_gastos
    liq.total_bruto = total_bruto
    liq.total_debitos = sum_debitos
    liq.total_creditos = sum_creditos
    liq.total_neto = total_bruto - sum_debitos + sum_creditos

    await db.flush()


# ================================================
# Vista enriquecida de detalles de una liquidación
# ================================================
async def vista_detalles_liquidacion(
    db: AsyncSession,
    liquidacion_id: int,
    medico_id: Optional[int] = None,
    search: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], int]:
    DL = DetalleLiquidacion
    LM = aliased(ListadoMedico)

    filters = [DL.liquidacion_id == liquidacion_id]

    if medico_id is not None:
        filters.append(DL.medico_id == medico_id)

    # El médico se busca con el criterio compartido de todos los buscadores de socio (ver medicos/busqueda.py):
    # sólo números -> N° de socio, nombre y matrícula; con letras -> nombre y matrícula; primero lo exacto.
    # El código de prestación sigue siendo otra manera de encontrar el renglón y va al final.
    criterio = criterio_socio(search, nro=LM.NRO_SOCIO, nombre=LM.NOMBRE, matricula=LM.MATRICULA_PROV)
    if criterio is not None:
        s = search.strip()
        por_codigo = DL.codigo_prestacion_cmc == s if s.isdigit() else DL.codigo_prestacion_cmc.like(f"%{s}%")
        filters.append(or_(criterio.condicion, por_codigo))

    stmt_base = (
        select(
            DL.id.label("det_id"),
            DL.medico_id.label("socio"),
            LM.NOMBRE.label("nombreSocio"),
            LM.NRO_SOCIO.label("matri"),
            DL.nro_orden_cmc.label("nroOrden_cmc"),
            DL.fecha_practica.label("fecha_cmc"),
            DL.codigo_prestacion_cmc.label("codigo_cmc"),
            DL.paciente_nro_afiliado_cmc.label("nroAfiliado_cmc"),
            DL.paciente_nombre_cmc.label("afiliado_cmc"),
            DL.sesion_cmc.label("sesion_cmc"),
            DL.cantidad_cmc.label("cantidad_cmc"),
            DL.porcentaje_cmc.label("porcentaje_cmc"),
            func.coalesce(DL.honorarios, 0).label("honorarios"),
            func.coalesce(DL.gastos, 0).label("gastos"),
            func.coalesce(DL.importe_total, 0).label("importe_total"),
            func.coalesce(DL.pagado, 0).label("pagado"),
            DL.obra_social_id.label("obra_social_id"),
        )
        .select_from(DL)
        .outerjoin(LM, LM.ID == DL.medico_id)
        .where(and_(*filters))
        .order_by(*(criterio.orden if criterio is not None else []), DL.id)
    )

    base_rows = (await db.execute(stmt_base)).mappings().all()
    if not base_rows:
        return [], 0

    # Obtener la liquidación para saber pago_id, os, período
    liq = (await db.execute(
        select(Liquidacion).where(Liquidacion.id == liquidacion_id)
    )).scalars().first()

    # Ajustes de los lotes del pago (L, o AP con el pago cerrado) que le tocan a esta factura
    ajuste_map: dict[int, list[dict[str, Any]]] = {}
    if liq and liq.pago_id:
        stmt_aj = (
            select(
                Ajuste.id.label("ajuste_id"),
                Ajuste.medico_id.label("medico_id"),
                Ajuste.tipo.label("tipo"),
                Ajuste.honorarios.label("honorarios"),
                Ajuste.gastos.label("gastos"),
                (Ajuste.honorarios + Ajuste.gastos).label("total"),
                Ajuste.observacion.label("obs"),
            )
            .select_from(Ajuste)
            .join(LoteAjuste, LoteAjuste.id == Ajuste.lote_id)
            .where(
                *condicion_ajustes_de_liquidacion(liq),
                LoteAjuste.estado.in_(["L", "AP"]),
            )
            .order_by(Ajuste.id)
        )
        aj_rows = (await db.execute(stmt_aj)).mappings().all()

        # Agrupar por medico_id para luego matchear con filas de detalles
        med_ajuste_map: dict[int, list[dict]] = {}
        for a in aj_rows:
            med_id = int(a["medico_id"])
            tipo = (a["tipo"] or "").lower()
            tipo_ui = "D" if tipo == "d" else "C" if tipo == "c" else None
            if not tipo_ui:
                continue
            med_ajuste_map.setdefault(med_id, []).append({
                "ajuste_id": int(a["ajuste_id"]),
                "tipo": tipo_ui,
                "honorarios": float(Decimal(str(a["honorarios"] or "0"))),
                "gastos": float(Decimal(str(a["gastos"] or "0"))),
                "total": float(Decimal(str(a["total"] or "0"))),
                "obs": a["obs"] or None,
            })

        # Asignar por det_id agrupando por medico_id del detalle
        for r in base_rows:
            det_id = int(r["det_id"])
            med_id = int(r["socio"])
            ajuste_map[det_id] = med_ajuste_map.get(med_id, [])

    out: List[Dict[str, Any]] = []
    # Los ajustes (débitos/créditos) son por médico, no por prestación — sumarlos
    # en cada fila los contaría una vez por cada prestación del médico (ver
    # diagnóstico M1). Se imputan al total una sola vez, en la primera fila
    # del médico; debitos_creditos_list se sigue mostrando en todas las filas
    # como contexto informativo.
    medicos_con_ajuste_contado: set[int] = set()
    for r in base_rows:
        importe_total = Decimal(str(r["importe_total"] or "0"))
        pagado = Decimal(str(r["pagado"] or "0"))

        fecha = str(r["fecha_cmc"]) if r["fecha_cmc"] is not None else ""
        codigo = r["codigo_cmc"] or ""
        nroAfiliado = r.get("nroAfiliado_cmc") or None
        afiliado = r.get("afiliado_cmc") or None
        nroOrden = r.get("nroOrden_cmc")
        cantidad = int(r.get("sesion_cmc") or 1)
        cant_trat = int(r.get("cantidad_cmc") or 1)
        porcentaje = float(r.get("porcentaje_cmc") or 100)

        xCant = f"{cantidad}-{cant_trat}"
        det_id = int(r["det_id"])
        med_id = int(r["socio"])
        aj_list = ajuste_map.get(det_id, [])

        if aj_list and med_id not in medicos_con_ajuste_contado:
            medicos_con_ajuste_contado.add(med_id)
            sum_c = sum(Decimal(str(aj["total"] or 0)) for aj in aj_list if aj["tipo"] == "C")
            sum_d = sum(Decimal(str(aj["total"] or 0)) for aj in aj_list if aj["tipo"] == "D")
        else:
            sum_c = sum_d = Decimal("0")

        total = importe_total + sum_c - sum_d

        out.append({
            "det_id": det_id,
            "socio": r["socio"],
            "nombreSocio": (r["nombreSocio"] or "").strip(),
            "matri": r["matri"],
            "nroOrden": nroOrden,
            "fecha": fecha,
            "codigo": codigo,
            "nroAfiliado": nroAfiliado,
            "afiliado": afiliado,
            "xCant": xCant,
            "porcentaje": porcentaje,
            "honorarios": float(r["honorarios"] or 0),
            "gastos": float(r["gastos"] or 0),
            "coseguro": 0.0,
            "importe_total": float(importe_total),
            "pagado": float(pagado),
            "debitos_creditos_list": aj_list,
            "total": float(total),
        })

    return out, len(out)


# ================================================
# Detalle completo de un recibo/preview para un médico en un pago
# ================================================
async def detalle_recibo_medico(
    db: AsyncSession,
    pago_id: int,
    medico_id: int,  # listado_medico.ID
    recibo: Optional["Recibo"] = None,
) -> Dict[str, Any]:
    """
    Desglose completo para un médico en un pago:
    - Por cada liquidación del pago donde el médico tiene detalles: bruto, ajustes, reconocido
    - Deducciones aplicadas
    - Totales y neto a pagar
    """
    lm = await db.get(ListadoMedico, medico_id)
    if not lm:
        raise HTTPException(404, "Médico no encontrado")
    nro_socio = int(lm.NRO_SOCIO)

    pago_medico = (await db.execute(
        select(PagoMedico).where(
            PagoMedico.pago_id == pago_id,
            PagoMedico.medico_id == medico_id,
        )
    )).scalars().first()

    liquidaciones = (await db.execute(
        select(Liquidacion).where(Liquidacion.pago_id == pago_id)
    )).scalars().all()

    os_ids = list({liq.obra_social_id for liq in liquidaciones})
    os_rows = (await db.execute(
        select(ObrasSociales.NRO_OBRASOCIAL, ObrasSociales.OBRA_SOCIAL)
        .where(ObrasSociales.NRO_OBRASOCIAL.in_(os_ids))
    )).all()
    os_nombre_map = {r.NRO_OBRASOCIAL: r.OBRA_SOCIAL for r in os_rows}

    liq_items = []
    for liq in liquidaciones:
        detalles = (await db.execute(
            select(DetalleLiquidacion).where(
                DetalleLiquidacion.liquidacion_id == liq.id,
                DetalleLiquidacion.medico_id == medico_id,
            )
        )).scalars().all()

        if not detalles:
            continue

        bruto = sum(Decimal(str(d.importe_total or 0)) for d in detalles)

        # Ajustes del lote en estado='L' del pago para esa OS+período y médico
        aj_rows = (await db.execute(
            select(
                Ajuste.id.label("aj_id"),
                Ajuste.tipo,
                Ajuste.honorarios,
                Ajuste.gastos,
                (Ajuste.honorarios + Ajuste.gastos).label("total"),
                Ajuste.observacion,
                Ajuste.id_atencion,
                DetalleFacturacionCMC.cod_nom.label("codigo"),
                DetalleFacturacionCMC.fecha_practica.label("fecha"),
            )
            .select_from(Ajuste)
            .join(LoteAjuste, LoteAjuste.id == Ajuste.lote_id)
            .outerjoin(DetalleFacturacionCMC,
                       DetalleFacturacionCMC.id_detalle_prestaciones == Ajuste.id_atencion)
            .where(
                LoteAjuste.pago_id == pago_id,
                LoteAjuste.obra_social_id == liq.obra_social_id,
                LoteAjuste.mes_periodo == liq.mes_periodo,
                LoteAjuste.anio_periodo == liq.anio_periodo,
                # AP = mismo lote, ya con el pago cerrado — sigue siendo "de este pago".
                LoteAjuste.estado.in_(["L", "AP"]),
                Ajuste.medico_id == medico_id,
            )
            .order_by(Ajuste.tipo, Ajuste.id)
        )).mappings().all()

        debitos: list[dict] = []
        creditos: list[dict] = []
        total_d = Decimal("0")
        total_c = Decimal("0")

        for aj in aj_rows:
            total = to_dec(aj["total"])
            entry = {
                "ajuste_id": int(aj["aj_id"]),
                "id_atencion": aj["id_atencion"],
                "codigo_prestacion": aj["codigo"],
                "fecha": str(aj["fecha"]) if aj["fecha"] else None,
                "honorarios": float(to_dec(aj["honorarios"])),
                "gastos": float(to_dec(aj["gastos"])),
                "total": float(total),
                "motivo": aj["observacion"],
            }
            if aj["tipo"] == "d":
                debitos.append(entry)
                total_d += total
            else:
                creditos.append(entry)
                total_c += total

        liq_items.append({
            "liquidacion_id": liq.id,
            "obra_social_id": liq.obra_social_id,
            "obra_social_nombre": os_nombre_map.get(liq.obra_social_id, ""),
            "mes_periodo": liq.mes_periodo,
            "anio_periodo": liq.anio_periodo,
            "nro_factura": liq.nro_factura,
            "bruto": float(bruto),
            "debitos": debitos,
            "total_debitos": float(total_d),
            "creditos": creditos,
            "total_creditos": float(total_c),
            "reconocido": float(bruto + total_c - total_d),
        })

    # Deducciones aplicadas.
    # DeduccionAplicacion ya no tiene concepto_tipo/concepto_id/medico_id
    # (esquema anterior) — el nombre del concepto y el médico se resuelven
    # vía Deduccion, mismo join que ya usa pagos/service.py para el recibo
    # normal (ver diagnóstico A6).
    apl_rows = (await db.execute(
        select(
            DeduccionAplicacion.aplicado,
            Deduccion.descuento_id,
            Conceptos.nro_colegio.label("nro_colegio"),
            Conceptos.nombre.label("concepto_nombre"),
        )
        .select_from(DeduccionAplicacion)
        .join(Deduccion, Deduccion.id == DeduccionAplicacion.deduccion_id)
        .outerjoin(Conceptos, Conceptos.id == Deduccion.descuento_id)
        .where(
            DeduccionAplicacion.pago_id == pago_id,
            Deduccion.medico_id == medico_id,
        )
    )).all()

    deducciones: list[dict] = []
    total_deducciones = Decimal("0")
    for apl in apl_rows:
        aplicado = to_dec(apl.aplicado)
        deducciones.append({
            "descuento_id": apl.descuento_id,
            # Número del concepto para el Colegio (no el id de la tabla): el cliente arma «300 AFIP».
            "nro_colegio": apl.nro_colegio,
            "nombre": apl.concepto_nombre or (
                f"Concepto #{apl.descuento_id}" if apl.descuento_id else "Deducción manual"
            ),
            "aplicado": float(aplicado),
        })
        total_deducciones += aplicado

    # Totales
    if pago_medico:
        total_bruto      = float(pago_medico.bruto)
        total_debitos    = float(pago_medico.debitos)
        total_creditos   = float(pago_medico.creditos)
        total_reconocido = float(pago_medico.reconocido)
        neto_a_pagar     = float(pago_medico.neto_a_pagar)
    else:
        total_bruto      = sum(l["bruto"] for l in liq_items)
        total_debitos    = sum(l["total_debitos"] for l in liq_items)
        total_creditos   = sum(l["total_creditos"] for l in liq_items)
        total_reconocido = total_bruto + total_creditos - total_debitos
        neto_a_pagar     = max(0.0, total_reconocido - float(total_deducciones))

    return {
        "medico": {
            "id": medico_id,
            "nro_socio": nro_socio,
            "nombre": lm.NOMBRE,
        },
        "recibo": {
            "id": recibo.id if recibo else None,
            "nro_recibo": recibo.nro_recibo if recibo else None,
            "emision_timestamp": recibo.emision_timestamp if recibo else None,
            "estado": recibo.estado if recibo else None,
        },
        "liquidaciones": liq_items,
        "deducciones": deducciones,
        "total_bruto": total_bruto,
        "total_debitos": total_debitos,
        "total_creditos": total_creditos,
        "total_reconocido": total_reconocido,
        "total_deducciones": float(total_deducciones),
        "neto_a_pagar": neto_a_pagar,
    }
