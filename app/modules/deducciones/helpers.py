from decimal import ROUND_HALF_UP, ROUND_DOWN, Decimal
import datetime

from alembic.environment import Optional
from fastapi import HTTPException
from sqlalchemy import case, func, select, update, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    Ajuste,
    Deduccion,
    Conceptos,
    DetalleLiquidacion,
    Liquidacion,
    ListadoMedico,
    LoteAjuste,
    SocioDescuento,
)
from app.db.models.liquidacion import Pago
from app.modules.adelantos.queries import adelantos_por_medico_en_pago
from app.modules.arrastres.queries import arrastres_por_medico_en_pago
from app.modules.compensaciones.queries import compensaciones_por_medico_en_pago
from app.modules.deducciones.schemas import (
    DeduccionHistorialItem,
    DeduccionRead,
    SocioDescuentoRead,
)

#region Constantes

TWOPLACES = Decimal("0.01")

# nro_colegio de descuentos con base de cálculo especial
NRO_COLEGIO_CONTRIB_HONORARIOS = 100  # base = honorarios netos del médico (producción + créditos − débitos)
NRO_COLEGIO_CONTRIB_GASTOS = 101      # base = gastos netos del médico (ídem)
# Deuda de un médico que cobra menos de lo que debe (débitos > producción): la crea el
# cierre del pago como deducción pendiente. Va en `cuota_nro` el id del pago que la originó.
NRO_COLEGIO_SALDO_DEUDOR = 9900
NRO_COLEGIO_IMPUESTO_LEY = 102        # Imp. Ley 25413
NRO_COLEGIO_JUZGADO = 110             # Juzgado: porcentaje del socio sobre el total neto
# Retenciones que el Colegio practica como agente: base = producción neta de débitos y créditos.
NRO_COLEGIO_INGRESOS_BRUTOS = 200     # D.G.R. (Ingresos Brutos), 2%
NRO_COLEGIO_GANANCIAS = 300           # AFIP (Ganancias), con escala: app/modules/retenciones
NRO_COLEGIO_RETENCIONES: frozenset[int] = frozenset({NRO_COLEGIO_INGRESOS_BRUTOS, NRO_COLEGIO_GANANCIAS})

# nro_colegio (no descuento_id/PK) con prioridad fija de cobro cuando el
# disponible no alcanza. nro_colegio es el número que asigna el Colegio y es
# estable entre entornos; descuento_id es un autoincrement de la base sin
# garantía de coincidir entre local y producción (ver diagnóstico M7).
# Orden del sistema anterior (calcular_deducciones): contribuciones → Ley 25413 → Juzgado →
# D.G.R. → Ganancias → el resto (cuotas y servicios), éste último por período y después por código.
ORDEN_PRIORITARIOS: tuple[int, ...] = (
    NRO_COLEGIO_CONTRIB_HONORARIOS, NRO_COLEGIO_CONTRIB_GASTOS, NRO_COLEGIO_IMPUESTO_LEY,
    NRO_COLEGIO_JUZGADO, NRO_COLEGIO_INGRESOS_BRUTOS, NRO_COLEGIO_GANANCIAS,
)
NRO_COLEGIO_PRIORITARIOS: frozenset[int] = frozenset(ORDEN_PRIORITARIOS)

#endregion


def ordenar_deducciones_por_prioridad(
    deds: list["Deduccion"], nro_colegio_map: dict[int, int]
) -> list["Deduccion"]:
    """
    Orden de cobro cuando el disponible del pagador no alcanza para todo, el del sistema
    anterior (decidido el 1/11/2026): los descuentos de ORDEN_PRIORITARIOS primero, en ese
    orden; el resto por período (año y mes de aplicación) ascendente, después por nro_colegio
    y, a igualdad, por id. Usado tanto por la vista previa como por el cierre real (ver
    diagnóstico M2) para que no diverjan.

    nro_colegio_map: {Conceptos.id (== Deduccion.descuento_id): Conceptos.nro_colegio},
    a cargo del llamador (una sola query por corrida, no por pagador).
    """
    def nro_colegio(d: "Deduccion") -> Optional[int]:
        return nro_colegio_map.get(d.descuento_id) if d.descuento_id else None

    prioritarios = sorted(
        (d for d in deds if nro_colegio(d) in NRO_COLEGIO_PRIORITARIOS),
        key=lambda d: (ORDEN_PRIORITARIOS.index(nro_colegio(d)), d.id),
    )
    resto = sorted(
        (d for d in deds if nro_colegio(d) not in NRO_COLEGIO_PRIORITARIOS),
        key=lambda d: (d.anio_aplicar or 9999, d.mes_aplicar or 99, nro_colegio(d) or 999999, d.id),
    )
    return prioritarios + resto


async def _nro_colegio_map_de_deducciones(
    db: AsyncSession, deds: list["Deduccion"]
) -> dict[int, int]:
    """
    {Conceptos.id: Conceptos.nro_colegio} para los descuento_id presentes en
    `deds`. Una sola query por corrida — a cargo del llamador antes de agrupar
    por pagador, no repetirla por cada grupo.
    """
    desc_ids = list({d.descuento_id for d in deds if d.descuento_id})
    if not desc_ids:
        return {}
    rows = (await db.execute(
        select(Conceptos.id, Conceptos.nro_colegio).where(Conceptos.id.in_(desc_ids))
    )).all()
    return {r.id: r.nro_colegio for r in rows if r.nro_colegio is not None}


#region Helper base de calculo de socios

async def _base_bruto_por_medico_en_pago(
    db: AsyncSession, pago_id: int
) -> dict[int, Decimal]:
    """
    Suma de DetalleLiquidacion.importe_total más los adelantos del pago
    por médico (listado_medico.ID) de un pago específico.
    """

    q = await db.execute(
        select(
            DetalleLiquidacion.medico_id.label("medico_db_id"),
            func.coalesce(func.sum(DetalleLiquidacion.importe_total), 0),
        )
        .select_from(DetalleLiquidacion)
        .join(Liquidacion, Liquidacion.id == DetalleLiquidacion.liquidacion_id)
        .where(Liquidacion.pago_id == pago_id)
        .group_by(DetalleLiquidacion.medico_id)
    )
    out = {int(med_id): Decimal(suma or 0) for med_id, suma in q}
    # El adelanto es producción del médico: suma a todas las bases como una factura.
    for med_id, a in (await adelantos_por_medico_en_pago(db, pago_id)).items():
        out[med_id] = out.get(med_id, Decimal("0")) + a["importe"]
    return out


async def _honorarios_por_medico_en_pago(
    db: AsyncSession, pago_id: int
) -> dict[int, Decimal]:
    """
    Suma de DetalleLiquidacion.honorarios 
    por médico (listado_medico.ID) de un pago específico.
    """

    q = await db.execute(
        select(
            DetalleLiquidacion.medico_id.label("medico_db_id"),
            func.coalesce(func.sum(DetalleLiquidacion.honorarios), 0),
        )
        .select_from(DetalleLiquidacion)
        .join(Liquidacion, Liquidacion.id == DetalleLiquidacion.liquidacion_id)
        .where(Liquidacion.pago_id == pago_id)
        .group_by(DetalleLiquidacion.medico_id)
    )
    out = {int(med_id): Decimal(suma or 0) for med_id, suma in q}
    for med_id, a in (await adelantos_por_medico_en_pago(db, pago_id)).items():
        out[med_id] = out.get(med_id, Decimal("0")) + a["honorarios"]
    return out


async def _gastos_por_medico_en_pago(
    db: AsyncSession, pago_id: int
) -> dict[int, Decimal]:
    """
    Suma de DetalleLiquidacion.gastos 
    por médico (listado_medico.ID) de un pago específico.
    """
    q = await db.execute(
        select(
            DetalleLiquidacion.medico_id.label("medico_db_id"),
            func.coalesce(func.sum(DetalleLiquidacion.gastos), 0),
        )
        .select_from(DetalleLiquidacion)
        .join(Liquidacion, Liquidacion.id == DetalleLiquidacion.liquidacion_id)
        .where(Liquidacion.pago_id == pago_id)
        .group_by(DetalleLiquidacion.medico_id)
    )
    out = {int(med_id): Decimal(suma or 0) for med_id, suma in q}
    for med_id, a in (await adelantos_por_medico_en_pago(db, pago_id)).items():
        out[med_id] = out.get(med_id, Decimal("0")) + a["gastos"]
    return out


async def _base_retenciones_por_medico_en_pago(
    db: AsyncSession, pago_id: int
) -> dict[int, dict[str, Decimal]]:
    """
    Base de las retenciones (Ingresos Brutos y Ganancias) por médico:
    {medico_id: {"honorarios", "gastos", "importe"}}, cada uno = lo producido en el pago
    (facturas + adelantos) − débitos + créditos de los lotes liquidados.

    Es la base del sistema anterior, que restaba los débitos y sumaba los créditos de la obra
    social. Las compensaciones no cuentan: no son producción.
    """
    hon = await _honorarios_por_medico_en_pago(db, pago_id)
    gas = await _gastos_por_medico_en_pago(db, pago_id)
    imp = await _base_bruto_por_medico_en_pago(db, pago_id)
    aj = (await db.execute(
        select(
            Ajuste.medico_id,
            func.coalesce(func.sum(case((Ajuste.tipo == "c", Ajuste.honorarios), else_=-Ajuste.honorarios)), 0),
            func.coalesce(func.sum(case((Ajuste.tipo == "c", Ajuste.gastos), else_=-Ajuste.gastos)), 0),
        )
        .select_from(Ajuste)
        .join(LoteAjuste, LoteAjuste.id == Ajuste.lote_id)
        .where(LoteAjuste.pago_id == pago_id, LoteAjuste.estado == "L")
        .group_by(Ajuste.medico_id)
    )).all()
    neto_aj = {int(m): (Decimal(h or 0), Decimal(g or 0)) for m, h, g in aj}
    # Saldo arrastrado: el sistema anterior lo restaba como un débito más, y lo cargaba a los
    # honorarios (los gastos no se tocan). Baja la base de 100, 102, D.G.R. y Ganancias.
    arr = await arrastres_por_medico_en_pago(db, pago_id)
    cero = Decimal("0")
    out: dict[int, dict[str, Decimal]] = {}
    for m in set(hon) | set(gas) | set(imp) | set(neto_aj) | set(arr):
        dh, dg = neto_aj.get(m, (cero, cero))
        a = arr.get(m, cero)
        out[m] = {
            "honorarios": hon.get(m, cero) + dh - a,
            "gastos": gas.get(m, cero) + dg,
            "importe": imp.get(m, cero) + dh + dg - a,
        }
    return out


async def _medicos_en_pago(db: AsyncSession, pago_id: int) -> set[int]:
    """Médicos que participan en el pago: con prestaciones (detalle), con algún ajuste en
    un lote del pago o con un adelanto. Un médico con sólo un crédito de un lote sin factura
    participa igual."""
    con_detalle = (await db.execute(
        select(DetalleLiquidacion.medico_id)
        .select_from(DetalleLiquidacion)
        .join(Liquidacion, Liquidacion.id == DetalleLiquidacion.liquidacion_id)
        .where(Liquidacion.pago_id == pago_id)
        .distinct()
    )).scalars().all()
    con_ajuste = (await db.execute(
        select(Ajuste.medico_id)
        .select_from(Ajuste)
        .join(LoteAjuste, LoteAjuste.id == Ajuste.lote_id)
        .where(LoteAjuste.pago_id == pago_id, LoteAjuste.estado.in_(["L", "AP"]))
        .distinct()
    )).scalars().all()
    con_adelanto = await adelantos_por_medico_en_pago(db, pago_id)
    con_compensacion = await compensaciones_por_medico_en_pago(db, pago_id)
    # Con un saldo arrastrado también (como en la liquidación del sistema anterior): queda con
    # reconocido negativo y el cierre vuelve a dejarle la deuda.
    con_arrastre = await arrastres_por_medico_en_pago(db, pago_id)
    return (
        {int(m) for m in con_detalle} | {int(m) for m in con_ajuste}
        | set(con_adelanto) | set(con_compensacion) | set(con_arrastre)
    )


async def _ajustes_por_medico_en_pago(
    db: AsyncSession, pago_id: int
) -> tuple[dict[int, Decimal], dict[int, Decimal]]:
    """
    Débitos y créditos de ajustes liquidados (estado='L') por médico.
    Devuelve (deb_map, cred_map) donde cada valor es la suma de
    honorarios + gastos del ajuste para ese médico.
    """
    qaj = await db.execute(
        select(
            Ajuste.medico_id,
            func.coalesce(
                func.sum(case((Ajuste.tipo == "d", Ajuste.honorarios + Ajuste.gastos), else_=0)), 0
            ),
            func.coalesce(
                func.sum(case((Ajuste.tipo == "c", Ajuste.honorarios + Ajuste.gastos), else_=0)), 0
            ),
        )
        .select_from(Ajuste)
        .join(LoteAjuste, LoteAjuste.id == Ajuste.lote_id)
        .where(LoteAjuste.pago_id == pago_id, LoteAjuste.estado == "L")
        .group_by(Ajuste.medico_id)
    )
    deb_map: dict[int, Decimal] = {}
    cred_map: dict[int, Decimal] = {}
    for med, deb, cred in qaj:
        deb_map[int(med)] = Decimal(deb or 0)
        cred_map[int(med)] = Decimal(cred or 0)
    # Las compensaciones del pago pesan en el disponible igual que un crédito (+) o un débito (−):
    # una a favor sirve para pagar las deudas y cuotas del socio. NO suben el bruto, así que no
    # pagan contribuciones ni impuestos.
    for med, neto in (await compensaciones_por_medico_en_pago(db, pago_id)).items():
        if neto >= 0:
            cred_map[med] = cred_map.get(med, Decimal("0")) + neto
        else:
            deb_map[med] = deb_map.get(med, Decimal("0")) - neto
    return deb_map, cred_map


def base_neta_del_descuento(nro_colegio: int, base: Optional[dict[str, Decimal]]) -> Decimal:
    """
    Base de un descuento porcentual, como el sistema anterior: el NETO del médico en el pago
    (producción + créditos − débitos de los lotes liquidados), nunca negativo.
      - Contribución s/honorarios (100) → honorarios netos
      - Contribución s/gastos (101)     → gastos netos
      - Ley 25413, D.G.R., Juzgado y el resto de los porcentuales → honorarios + gastos netos
    `base` es la fila de _base_retenciones_por_medico_en_pago (None si el médico no tiene nada).
    Como en el sistema anterior, si el total neto del médico no es mayor que 0 no se le calcula
    ninguna deducción, aunque sus honorarios o sus gastos sueltos sean positivos.
    """
    if not base or base["importe"] <= 0:
        return Decimal("0")
    if nro_colegio == NRO_COLEGIO_CONTRIB_HONORARIOS:
        monto = base["honorarios"]
    elif nro_colegio == NRO_COLEGIO_CONTRIB_GASTOS:
        monto = base["gastos"]
    else:
        monto = base["importe"]
    return max(monto, Decimal("0"))


async def _disponible_por_medico_en_pago(
    db: AsyncSession, pago_id: int
) -> dict[int, Decimal]:
    """
    Disponible neto por médico = bruto − débitos de ajustes + créditos de ajustes − saldo arrastrado.
    Combina _base_bruto_por_medico_en_pago y _ajustes_por_medico_en_pago.
    """
    bruto_map = await _base_bruto_por_medico_en_pago(db, pago_id)
    deb_map, cred_map = await _ajustes_por_medico_en_pago(db, pago_id)
    arr_map = await arrastres_por_medico_en_pago(db, pago_id)

    out: dict[int, Decimal] = {}
    for k in set(bruto_map) | set(deb_map) | set(cred_map) | set(arr_map):
        out[k] = (
            bruto_map.get(k, Decimal("0"))
            - deb_map.get(k, Decimal("0"))
            + cred_map.get(k, Decimal("0"))
            - arr_map.get(k, Decimal("0"))
        )
    return out

#endregion 


#region Helpers de descuentos

async def _get_descuento(db: AsyncSession, desc_id: int) -> Conceptos:
    """
    
    Devuelve el Descuento o lanza ValueError si no existe.
    
    """
    obj = await db.scalar(select(Conceptos).where(Conceptos.id == desc_id))
    if not obj:
        raise ValueError("Descuento inexistente")
    return obj


async def _medicos_para_descuento(db: AsyncSession, desc_id: int) -> list[tuple[int, bool]]:
    """
    Todos los médicos asignados al descuento (sin fecha_baja)
    """
    res = await db.execute(
        select(SocioDescuento.medico_id, SocioDescuento.paga_por_caja).where(
            SocioDescuento.descuento_id == desc_id,
            SocioDescuento.fecha_baja.is_(None),
        )
    )
    return list({(m, bool(p)) for m, p in res.all()})


def importe_efectivo(
    desc: "Conceptos", porcentaje_propio: Optional[Decimal], monto_propio: Optional[Decimal]
) -> tuple[Decimal, Decimal]:
    """(precio, porcentaje) que rigen para un socio en un concepto: lo propio de su asignación si
    lo tiene, si no lo del concepto. Con porcentaje propio manda ese porcentaje y no hay precio;
    con monto propio (y sin porcentaje propio) manda ese monto y no hay porcentaje."""
    if porcentaje_propio is not None and porcentaje_propio > 0:
        return Decimal("0"), Decimal(str(porcentaje_propio))
    if monto_propio is not None and monto_propio > 0:
        return Decimal(str(monto_propio)), Decimal("0")
    return (Decimal(str(getattr(desc, "precio", 0) or 0)),
            Decimal(str(getattr(desc, "porcentaje", 0) or 0)))


async def _importes_propios_de_descuento(
    db: AsyncSession, desc_id: int
) -> dict[int, tuple[Optional[Decimal], Optional[Decimal]]]:
    """{medico_id: (porcentaje_propio, monto_propio)} de las asignaciones activas del concepto
    que tienen algún importe propio. Las demás no figuran (rigen los del concepto)."""
    res = await db.execute(
        select(SocioDescuento.medico_id, SocioDescuento.porcentaje_propio, SocioDescuento.monto_propio).where(
            SocioDescuento.descuento_id == desc_id,
            SocioDescuento.fecha_baja.is_(None),
            (SocioDescuento.porcentaje_propio.is_not(None)) | (SocioDescuento.monto_propio.is_not(None)),
        )
    )
    return {int(m): (p, mo) for m, p, mo in res.all()}


async def _multiplicadores_de_descuento(db: AsyncSession, desc_id: int) -> dict[int, int]:
    """{medico_id: multiplicador} de las asignaciones activas del concepto con multiplicador > 1.
    Las demás no figuran (se cobra una vez)."""
    res = await db.execute(
        select(SocioDescuento.medico_id, SocioDescuento.multiplicador).where(
            SocioDescuento.descuento_id == desc_id,
            SocioDescuento.fecha_baja.is_(None),
            SocioDescuento.multiplicador > 1,
        )
    )
    return {int(m): int(n) for m, n in res.all()}


async def _pagadores_de_descuento(db: AsyncSession, desc_id: int) -> dict[int, int]:
    """{medico_id: pagador_medico_id} de las asignaciones activas del descuento que tienen
    pagador (otro médico, de cuya liquidación sale el descuento). Las demás no figuran."""
    res = await db.execute(
        select(SocioDescuento.medico_id, SocioDescuento.pagador_medico_id).where(
            SocioDescuento.descuento_id == desc_id,
            SocioDescuento.fecha_baja.is_(None),
            SocioDescuento.pagador_medico_id.is_not(None),
        )
    )
    return {int(m): int(p) for m, p in res.all()}


def _calc_monto(
    p_base: Decimal, precio: Decimal | None, porcentaje: Decimal | None
) -> tuple[Decimal, Decimal | None]:
    """
    
    Calcula el monto a descontar según porcentaje o precio fijo.
    Prioridad: porcentaje > precio fijo.
      - Si el descuento tiene porcentaje → monto = base * porcentaje / 100
      - Si tiene precio fijo → monto = precio
      - Si ambos son 0 → monto = 0 (el médico se omite en bulk_generar_descuento)
    Devuelve (monto, porcentaje_usado_o_None).
    
    """
    if porcentaje and porcentaje > 0:
        m = (p_base * porcentaje / Decimal(100)).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
        return (m, porcentaje)
    if precio and precio > 0:
        p = precio.quantize(TWOPLACES, rounding=ROUND_HALF_UP)
        return (p, None)
    return (Decimal(0), None)
#endregion ---------------------------------------------------------------------------


#region Enrich — conversión de modelos ORM a schemas de respuesta

async def _enrich_socio(db: AsyncSession, socio: SocioDescuento) -> SocioDescuentoRead:
    """
    
    Construye SocioDescuentoRead enriquecido con datos del médico, pagador y descuento.
    
    """
    medico = await db.get(ListadoMedico, socio.medico_id)
    desc = await db.get(Conceptos, socio.descuento_id)
    pagador = await db.get(ListadoMedico, socio.pagador_medico_id) if socio.pagador_medico_id else None

    return SocioDescuentoRead(
        id=socio.id,
        medico_id=socio.medico_id,
        medico_nombre=getattr(medico, "NOMBRE", None),
        medico_nro_socio=getattr(medico, "NRO_SOCIO", None),
        descuento_id=socio.descuento_id,
        descuento_nombre=getattr(desc, "nombre", None),
        descuento_precio=getattr(desc, "precio", None),
        descuento_porcentaje=getattr(desc, "porcentaje", None),
        porcentaje_propio=socio.porcentaje_propio,
        monto_propio=socio.monto_propio,
        multiplicador=socio.multiplicador or 1,
        pagador_medico_id=socio.pagador_medico_id,
        pagador_nombre=getattr(pagador, "NOMBRE", None),
        pagador_nro_socio=getattr(pagador, "NRO_SOCIO", None),
        fecha_alta=socio.fecha_alta,
        fecha_baja=socio.fecha_baja,
        paga_por_caja=socio.paga_por_caja,
    )


async def _enrich_deduccion(db: AsyncSession, ded: Deduccion) -> DeduccionRead:
    """
    
    Resuelve el nombre del descuento con una query individual.
    Usar para respuestas de un solo ítem (crear, patch).
    Para listas usar enrich_many (una sola query batch).
    
    """
    desc = await db.scalar(select(Conceptos).where(Conceptos.id == ded.descuento_id)) if ded.descuento_id else None
    return DeduccionRead(
        id=ded.id,
        medico_id=ded.medico_id,
        descuento_id=ded.descuento_id,
        descuento_nombre=desc.nombre if desc else "",
        origen=ded.origen,
        estado=ded.estado,
        paga_por_caja=bool(ded.paga_por_caja),
        monto_total=ded.monto_total,
        monto_cuota=ded.monto_cuota,
        calculado_total=ded.calculado_total,
        monto_aplicado=ded.monto_aplicado,
        monto_aplicado_preview=ded.monto_aplicado_preview,
        cuotas_total=ded.cuotas_total,
        cuota_nro=ded.cuota_nro,
        cuotificado=ded.cuotificado,
        mes_aplicar=ded.mes_aplicar,
        anio_aplicar=ded.anio_aplicar,
        pagador_medico_id=ded.pagador_medico_id,
        generado_en_pago_id=ded.generado_en_pago_id,
        created_at=ded.created_at,
    )


async def enrich_many(db: AsyncSession, deds: list[Deduccion]) -> list[DeduccionRead]:
    """
    
    Carga todos los nombres de descuento de una vez (IN clause) en lugar de
    una query por ítem. Usar siempre que se devuelva más de un ítem.
    
    """
    desc_ids = list({d.descuento_id for d in deds if d.descuento_id})
    rows = (await db.execute(select(Conceptos).where(Conceptos.id.in_(desc_ids)))).scalars().all() if desc_ids else []
    nombre_map = {d.id: d.nombre for d in rows}
    result = []
    for ded in deds:
        result.append(DeduccionRead(
            id=ded.id,
            medico_id=ded.medico_id,
            descuento_id=ded.descuento_id,
            descuento_nombre=nombre_map.get(ded.descuento_id, "") if ded.descuento_id else "",
            origen=ded.origen,
            estado=ded.estado,
            paga_por_caja=bool(ded.paga_por_caja),
            monto_total=ded.monto_total,
            monto_cuota=ded.monto_cuota,
            calculado_total=ded.calculado_total,
            monto_aplicado=ded.monto_aplicado,
            monto_aplicado_preview=ded.monto_aplicado_preview,
            cuotas_total=ded.cuotas_total,
            cuota_nro=ded.cuota_nro,
            cuotificado=ded.cuotificado,
            mes_aplicar=ded.mes_aplicar,
            anio_aplicar=ded.anio_aplicar,
            pagador_medico_id=ded.pagador_medico_id,
            generado_en_pago_id=ded.generado_en_pago_id,
            created_at=ded.created_at,
        ))
    return result


async def _ded_to_historial(db: AsyncSession, ded: Deduccion) -> DeduccionHistorialItem:
    """
    
    Convierte una Deduccion a DeduccionHistorialItem (vista enriquecida).
    A diferencia de _enrich_deduccion, este schema incluye:
      - nombre del médico (join a ListadoMedico)
      - saldo_pendiente calculado (calculado_total − monto_aplicado)
      - estado derivado: si la deducción manual está vencida (período pasado
        y aún pendiente), devuelve estado='vencida' en lugar de 'pendiente'
    Usado por la lista de deducciones paginado, el export y los endpoints de detalle.
    
    """
    row = (await db.execute(
        select(
            Conceptos.nombre.label("desc_nombre"),
            ListadoMedico.NOMBRE.label("med_nombre"),
        )
        .select_from(ListadoMedico)
        .outerjoin(Conceptos, Conceptos.id == ded.descuento_id)
        .where(ListadoMedico.ID == ded.medico_id)
        .limit(1)
    )).first()

    desc_nombre = row.desc_nombre if row else ""
    med_nombre = row.med_nombre if row else ""

    est = ded.estado
    if (
        ded.origen == "manual"
        and est == "pendiente"
        and ded.mes_aplicar is not None
        and ded.anio_aplicar is not None
        and _es_vencida(ded.mes_aplicar, ded.anio_aplicar)
    ):
        est = "vencida"

    return DeduccionHistorialItem(
        id=ded.id,
        origen=ded.origen,
        paga_por_caja=bool(ded.paga_por_caja),
        medico_id=ded.medico_id,
        medico_nombre=med_nombre,
        descuento_id=ded.descuento_id,
        descuento_nombre=desc_nombre,
        monto=ded.calculado_total,
        saldo_pendiente=ded.calculado_total - ded.monto_aplicado,
        monto_aplicado=ded.monto_aplicado,
        monto_aplicado_preview=ded.monto_aplicado_preview,
        mes_periodo=ded.mes_aplicar,
        anio_periodo=ded.anio_aplicar,
        estado=est,
        cuota_nro=ded.cuota_nro,
        cuotas_total=ded.cuotas_total,
        generado_en_pago_id=ded.generado_en_pago_id,
        created_at=ded.created_at,
    )

#endregion


#region Manejo de errores de ítems de deducción

_ERRORES_ITEM = {
    "not_found":              (404, "Ítem no encontrado"),
    "mismo_estado":           (409, "El ítem ya está en ese estado"),
    "pago_cerrado":           (409, "El pago asociado está cerrado"),
    "no_pago_abierto":        (409, "No hay pago abierto al que asignar"),
    "no_editable:aplicado":   (409, "El ítem ya fue aplicado y no puede modificarse"),
    "no_editable:cancelado":  (409, "El ítem está cancelado y no puede modificarse"),
    "cobrada_en_pago":        (409, "Esta deducción se cobró en un pago (o viene cobrada del sistema anterior), no por caja: "
                                    "no se puede volver a pendiente. Para corregirla, cargá una deducción nueva."),
}


def _handle_item_error(exc: ValueError) -> None:
    """Convierte un ValueError del service layer en HTTPException con código apropiado."""
    msg = str(exc)
    if msg.startswith("pago_cerrado:"):
        raise HTTPException(
            status_code=409,
            detail=f"Esta deducción ya se descontó en el pago {msg.split(':', 1)[1]}, que está cerrado: "
                   "no se puede editar ni eliminar. Para corregirla, cargá un crédito o una deducción nueva.",
        )
    entry = _ERRORES_ITEM.get(msg)
    if entry is None:
        for key, val in _ERRORES_ITEM.items():
            if msg.startswith(key):
                entry = val
                break
    if entry:
        raise HTTPException(status_code=entry[0], detail=entry[1])
    raise HTTPException(status_code=400, detail=msg)

#endregion


#region Helpers pequeños y específicos usados en service.py 

def _advance_month(mes: int, anio: int) -> tuple[int, int]:
    if mes == 12:
        return 1, anio + 1
    return mes + 1, anio


def _floor2(value: Decimal) -> Decimal:
    return (value * 100).to_integral_value(rounding=ROUND_DOWN) / 100


def _es_vencida(mes: int, anio: int) -> bool:
    hoy = datetime.date.today()
    return (anio, mes) < (hoy.year, hoy.month)


async def _get_open_pago(db: AsyncSession) -> Optional[Pago]:
    return await db.scalar(select(Pago).where(Pago.estado == "A").limit(1))


#endregion 

