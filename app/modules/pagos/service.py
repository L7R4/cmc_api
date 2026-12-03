"""
Servicios para el módulo de Pagos.
"""
import datetime
from collections import defaultdict
from decimal import Decimal
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import and_, case, delete, func, literal, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.cbu import es_cbu_valido, es_cuit_valido, es_santander, solo_digitos
from app.modules.adelantos.queries import ESTADOS_EN_PAGO, total_adelantos_del_pago
from app.modules.arrastres.queries import (
    arrastres_por_medico_en_pago,
    concepto_arrastre_id,
    detalle_arrastres_por_medico,
)
from app.modules.compensaciones.queries import (
    ESTADOS_EN_PAGO as COMP_EN_PAGO,
    leyenda_recibo,
    totales_compensaciones_del_pago,
)
from app.modules.deducciones.helpers import _disponible_por_medico_en_pago, _medicos_en_pago
from app.modules.deducciones.service import DEDUCCIONES_EN_PAGO_AL_CIERRE
from app.db.models import (
    Ajuste,
    DeduccionAplicacion,
    Conceptos,
    DetalleLiquidacion,
    Compensacion,
    Deduccion,
    FacturacionCMC,
    Liquidacion,
    LiquidacionAdelanto,
    LiquidacionAdelantoItem,
    ListadoMedico,
    LoteAjuste,
    ObrasSociales,
    Pago,
    PagoMedico,
    Recibo,
)


def _to_dec(v) -> Decimal:
    if v is None:
        return Decimal("0")
    try:
        return Decimal(str(v)).quantize(Decimal("0.01"))
    except Exception:
        return Decimal("0")


async def _no_es_arrastre(db: AsyncSession):
    """Condición sobre Deduccion: que no sea el saldo arrastrado (9900), que no cuenta como deducción."""
    arrastre_id = await concepto_arrastre_id(db)
    if arrastre_id is None:
        return Deduccion.id.is_not(None)
    return or_(Deduccion.descuento_id.is_(None), Deduccion.descuento_id != arrastre_id)


async def recalcular_totales_pago(db: AsyncSession, pago_id: int) -> dict:
    """
    Recalcula los totales globales de un pago:
    - total_bruto: suma de brutos de todas las liquidaciones del pago, más los adelantos
    - total_adelantos: la parte de total_bruto que viene de adelantos
    - total_debitos / total_creditos: suma de ajustes de lotes en estado='L' con pago_id dado;
      los débitos incluyen el saldo arrastrado de los médicos (total_arrastres)
    - total_deduccion: suma de deducciones aplicadas al pago
    - total_neto: total_bruto - total_debitos + total_creditos - total_deduccion
    """
    # Bruto de liquidaciones
    bruto_res = await db.execute(
        select(func.coalesce(func.sum(Liquidacion.total_bruto), 0))
        .where(Liquidacion.pago_id == pago_id)
    )
    total_adelantos = _to_dec(await total_adelantos_del_pago(db, pago_id))
    total_bruto = _to_dec(bruto_res.scalar_one()) + total_adelantos

    # Débitos y créditos de ajustes en lotes liquidados (estado='L') de este pago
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
        # AP = mismo lote, ya con el pago cerrado — sigue siendo "de este pago".
        .where(LoteAjuste.pago_id == pago_id, LoteAjuste.estado.in_(["L", "AP"]))
    )
    dc_row = dc_res.first()
    total_debitos = _to_dec(dc_row.debitos if dc_row else 0)
    total_creditos = _to_dec(dc_row.creditos if dc_row else 0)

    # El saldo arrastrado de los médicos cuenta como un débito más (igual que el sistema anterior).
    # `total_debitos_os` es lo que cargaron las obras sociales, sin el arrastre: se muestra por separado.
    total_debitos_os = total_debitos
    total_arrastres = _to_dec(sum((await arrastres_por_medico_en_pago(db, pago_id)).values(), Decimal("0")))
    total_debitos += total_arrastres

    # Deducciones: pago cerrado (C o P) → suma lo efectivamente aplicado; abierto → suma lo en_pago
    pago = await db.get(Pago, pago_id)
    if pago and pago.estado in ("C", "P"):
        # Sin el saldo arrastrado: lo consumió el cierre pero no es una deducción (ya está en débitos).
        ded_res = await db.execute(
            select(func.coalesce(func.sum(DeduccionAplicacion.aplicado), 0))
            .join(Deduccion, Deduccion.id == DeduccionAplicacion.deduccion_id)
            .where(DeduccionAplicacion.pago_id == pago_id, await _no_es_arrastre(db))
        )
    else:
        ded_res = await db.execute(
            select(func.coalesce(func.sum(Deduccion.monto_aplicado_preview), 0))
            .where(Deduccion.estado == "en_pago")
        )

    total_deduccion = _to_dec(ded_res.scalar_one())

    # Las compensaciones no son producción (no están en total_bruto) pero sí suman al neto.
    comp_favor, comp_contra = await totales_compensaciones_del_pago(db, pago_id)
    total_compensaciones = _to_dec(comp_favor - comp_contra)

    total_neto = (
        total_bruto - total_debitos + total_creditos + total_compensaciones - total_deduccion
    ).quantize(Decimal("0.01"))

    # «Monto negativo próximo mes» (igual que el sistema anterior): lo que los médicos con reconocido negativo
    # (les debitaron más de lo que produjeron) dejan como deuda para el pago siguiente. En el neto de cada médico
    # esos casos valen $0, así que el total a pagar es el neto de arriba MÁS ese monto. Sólo se conoce cuando
    # el pago está cerrado (los resúmenes por médico quedan guardados al cerrar). Con el pago abierto se
    # proyecta con el mismo reconocido por médico que usan las deducciones (bruto − débitos + créditos +
    # compensaciones − arrastre), para que el total a pagar no cambie de golpe al cerrar (H-002).
    total_negativo = Decimal("0")
    total_a_pagar = total_neto
    total_arrastres_cobrado = total_arrastres
    if pago and pago.estado in ("A", "C", "P"):
        if pago.estado == "A":
            reconocido_por_medico = await _disponible_por_medico_en_pago(db, pago_id)
            neg = sum((-r for r in reconocido_por_medico.values() if r < 0), Decimal("0"))
        else:
            neg = (await db.execute(
                select(func.coalesce(func.sum(-PagoMedico.reconocido), 0))
                .where(PagoMedico.pago_id == pago_id, PagoMedico.reconocido < 0)
            )).scalar_one()
        total_negativo = _to_dec(neg).quantize(Decimal("0.01"))
        total_a_pagar = (total_neto + total_negativo).quantize(Decimal("0.01"))
        # Del saldo arrastrado que entró, lo que vuelve al mes siguiente como monto negativo no se cobra en este pago:
        # lo cobrado de verdad es la diferencia (médicos que lo pagaron con lo que produjeron este mes).
        total_arrastres_cobrado = (total_arrastres - total_negativo).quantize(Decimal("0.01"))

    if pago and pago.estado in ("C", "P"):
        # Pago histórico traído del sistema anterior: sólo tiene el resumen por médico (sin facturas, lotes
        # ni aplicaciones). Los totales salen de esos resúmenes en vez de quedar en cero.
        sin_liquidaciones = total_bruto == 0 and total_debitos_os == 0 and total_creditos == 0
        if sin_liquidaciones:
            pm = (await db.execute(
                select(
                    func.count(PagoMedico.id),
                    func.coalesce(func.sum(PagoMedico.bruto), 0),
                    func.coalesce(func.sum(PagoMedico.debitos), 0),
                    func.coalesce(func.sum(PagoMedico.creditos), 0),
                    func.coalesce(func.sum(PagoMedico.deducciones), 0),
                    func.coalesce(func.sum(PagoMedico.neto_a_pagar), 0),
                ).where(PagoMedico.pago_id == pago_id)
            )).one()
            if pm[0]:
                total_bruto = _to_dec(pm[1])
                total_debitos = total_debitos_os = _to_dec(pm[2])
                total_arrastres = total_arrastres_cobrado = Decimal("0")
                total_creditos = _to_dec(pm[3])
                total_deduccion = _to_dec(pm[4])
                total_a_pagar = total_neto = _to_dec(pm[5]).quantize(Decimal("0.01"))
            else:
                # Pago ancla de cobros históricos: no es una liquidación, sólo guarda lo cobrado de cada deuda.
                total_deduccion = Decimal("0")
                total_a_pagar = total_neto = Decimal("0.00")

    return {
        "total_bruto": total_bruto,
        "total_adelantos": total_adelantos,
        "total_compensaciones": total_compensaciones,
        "total_debitos": total_debitos,
        "total_debitos_os": total_debitos_os,
        "total_arrastres": total_arrastres,
        "total_arrastres_cobrado": total_arrastres_cobrado,
        "total_creditos": total_creditos,
        "total_deduccion": total_deduccion,
        "total_neto": total_neto,
        "total_negativo_proximo_mes": total_negativo,
        "total_a_pagar": total_a_pagar,
    }


async def socios_del_pago(db: AsyncSession, pago_id: int) -> set[int]:
    """Socios que intervienen en el pago: con producción, con débitos o créditos, o con adelantos."""
    A, I = LiquidacionAdelanto, LiquidacionAdelantoItem
    socios: set[int] = set()
    for q in (
        select(DetalleLiquidacion.medico_id).join(Liquidacion, Liquidacion.id == DetalleLiquidacion.liquidacion_id)
        .where(Liquidacion.pago_id == pago_id).distinct(),
        select(Ajuste.medico_id).join(LoteAjuste, LoteAjuste.id == Ajuste.lote_id)
        .where(LoteAjuste.pago_id == pago_id, LoteAjuste.estado.in_(["L", "AP"])).distinct(),
        select(I.medico_id).join(A, A.id == I.adelanto_id)
        .where(A.pago_id == pago_id, A.estado.in_(ESTADOS_EN_PAGO)).distinct(),
    ):
        socios.update(m for m in (await db.execute(q)).scalars().all() if m is not None)
    return socios


async def conteos_del_pago(db: AsyncSession, pago_id: int) -> dict:
    """Cuántas facturas, lotes (los que cuentan en el total) y socios tiene el pago."""
    facturas = await db.scalar(select(func.count(Liquidacion.id)).where(Liquidacion.pago_id == pago_id))
    lotes = await db.scalar(
        select(func.count(LoteAjuste.id)).where(LoteAjuste.pago_id == pago_id, LoteAjuste.estado.in_(["L", "AP"]))
    )
    return {
        "cantidad_facturas": int(facturas or 0),
        "cantidad_lotes": int(lotes or 0),
        "cantidad_socios": len(await socios_del_pago(db, pago_id)),
    }


async def vista_previa_pago(db: AsyncSession, pago_id: int) -> dict:
    """
    Vista previa resumida de un pago con tres secciones:
      - liquidaciones: facturas con totales individuales y grand-total
      - deducciones: items en_pago (pago abierto) o aplicado (pago cerrado) con grand-total
      - lotes: ajustes vinculados con totales de débito/crédito y grand-total
    """
    pago = await db.get(Pago, pago_id)
    if not pago:
        raise HTTPException(404, "Pago no encontrado")

    # ── 1. Liquidaciones ──────────────────────────────────────────────────────
    liq_rows = (await db.execute(
        select(
            Liquidacion.id.label("liquidacion_id"),
            Liquidacion.obra_social_id,
            ObrasSociales.OBRA_SOCIAL.label("obra_social_nombre"),
            Liquidacion.nro_factura,
            Liquidacion.factura_id,
            Liquidacion.factura_version,
            Liquidacion.mes_periodo,
            Liquidacion.anio_periodo,
            Liquidacion.porcentaje_pago,
            Liquidacion.total_honorarios,
            Liquidacion.total_gastos,
            Liquidacion.total_bruto,
            Liquidacion.total_debitos,
            Liquidacion.total_creditos,
            Liquidacion.total_neto,
        )
        .join(ObrasSociales, ObrasSociales.NRO_OBRASOCIAL == Liquidacion.obra_social_id)
        .where(Liquidacion.pago_id == pago_id)
        .order_by(Liquidacion.obra_social_id, Liquidacion.anio_periodo, Liquidacion.mes_periodo, Liquidacion.factura_version)
    )).mappings().all()

    # Porcentaje de pago de cada factura liquidada en este pago: lo heredan sus lotes y adelantos.
    porcentaje_por_factura = {
        r["factura_id"]: _to_dec(r["porcentaje_pago"]) for r in liq_rows if r["factura_id"] is not None
    }

    liq_items = []
    liq_tot_honorarios = liq_tot_gastos = Decimal("0")
    liq_tot_bruto = liq_tot_deb = liq_tot_cred = liq_tot_neto = Decimal("0")
    for r in liq_rows:
        honorarios = _to_dec(r["total_honorarios"])
        gastos     = _to_dec(r["total_gastos"])
        bruto      = _to_dec(r["total_bruto"])
        deb        = _to_dec(r["total_debitos"])
        cred       = _to_dec(r["total_creditos"])
        neto       = _to_dec(r["total_neto"])
        reconocido = (bruto - deb + cred).quantize(Decimal("0.01"))
        liq_items.append({
            "liquidacion_id":     r["liquidacion_id"],
            "obra_social_id":     r["obra_social_id"],
            "obra_social_nombre": r["obra_social_nombre"],
            "nro_factura":        r["nro_factura"],
            "factura_id":         r["factura_id"],
            "factura_version":    r["factura_version"],
            "mes_periodo":        r["mes_periodo"],
            "anio_periodo":       r["anio_periodo"],
            "porcentaje_pago":    _to_dec(r["porcentaje_pago"]),
            "total_honorarios":   honorarios,
            "total_gastos":       gastos,
            "total_bruto":        bruto,
            "total_debitos":      deb,
            "total_creditos":     cred,
            "total_reconocido":   reconocido,
            "total_neto":         neto,
        })
        liq_tot_honorarios += honorarios
        liq_tot_gastos     += gastos
        liq_tot_bruto      += bruto
        liq_tot_deb        += deb
        liq_tot_cred       += cred
        liq_tot_neto       += neto

    liq_tot_reconocido = (liq_tot_bruto - liq_tot_deb + liq_tot_cred).quantize(Decimal("0.01"))

    # ── 2. Deducciones agrupadas por concepto ────────────────────────────────
    pago_cerrado = pago.estado in ("C", "P")
    # Mismo criterio que recalcular_totales_pago (la tira de arriba) y que el cierre:
    #  - Cerrado (C o P): lo realmente descontado en ESTE pago, según el ledger
    #    (DeduccionAplicacion), venga la deducción de donde venga.
    #  - Abierto: todas las que están en_pago —las generadas en este pago y también las
    #    enroladas (pendientes que entraron solas)—, con su preview. Filtrar por
    #    generado_en_pago_id dejaba afuera las enroladas y el total no coincidía con la tira.
    if pago_cerrado:
        ded_query = (
            select(
                Deduccion.descuento_id,
                Conceptos.nro_colegio.label("nro_colegio"),
                Conceptos.nombre.label("descuento_nombre"),
                func.count(func.distinct(Deduccion.id)).label("cantidad_socios"),
                func.coalesce(func.sum(DeduccionAplicacion.aplicado), 0).label("total_monto"),
            )
            .select_from(DeduccionAplicacion)
            .join(Deduccion, Deduccion.id == DeduccionAplicacion.deduccion_id)
            .outerjoin(Conceptos, Conceptos.id == Deduccion.descuento_id)
            .where(DeduccionAplicacion.pago_id == pago_id, await _no_es_arrastre(db))
        )
    else:
        ded_query = (
            select(
                Deduccion.descuento_id,
                Conceptos.nro_colegio.label("nro_colegio"),
                Conceptos.nombre.label("descuento_nombre"),
                func.count(Deduccion.id).label("cantidad_socios"),
                func.coalesce(func.sum(Deduccion.monto_aplicado_preview), 0).label("total_monto"),
            )
            .outerjoin(Conceptos, Conceptos.id == Deduccion.descuento_id)
            .where(Deduccion.estado == "en_pago")
        )
    ded_rows = (await db.execute(
        ded_query.group_by(Deduccion.descuento_id, Conceptos.nro_colegio, Conceptos.nombre)
        .order_by(Conceptos.nro_colegio, Conceptos.nombre)
    )).mappings().all()

    ded_items = []
    ded_tot_monto = Decimal("0")
    for r in ded_rows:
        monto = _to_dec(r["total_monto"])
        ded_items.append({
            "descuento_id":     r["descuento_id"],
            "nro_colegio":      r["nro_colegio"],
            "descuento_nombre": r["descuento_nombre"] or "",
            "cantidad_socios":  r["cantidad_socios"],
            "total_monto":      monto,
        })
        ded_tot_monto += monto

    # ── 3. Lotes de ajuste ────────────────────────────────────────────────────
    lote_rows = (await db.execute(
        select(
            LoteAjuste.id.label("lote_id"),
            LoteAjuste.tipo,
            LoteAjuste.obra_social_id,
            ObrasSociales.OBRA_SOCIAL.label("obra_social_nombre"),
            LoteAjuste.mes_periodo,
            LoteAjuste.anio_periodo,
            LoteAjuste.estado,
            LoteAjuste.factura_id,
            LoteAjuste.total_debitos,
            LoteAjuste.total_creditos,
            LoteAjuste.refact_tipo_factura,
            LoteAjuste.refact_nro_factura,
            FacturacionCMC.nro_factura.label("nro_factura"),
        )
        .join(ObrasSociales, ObrasSociales.NRO_OBRASOCIAL == LoteAjuste.obra_social_id)
        .outerjoin(FacturacionCMC, FacturacionCMC.id_prestaciones == LoteAjuste.factura_id)
        .where(LoteAjuste.pago_id == pago_id)
        .order_by(LoteAjuste.tipo, LoteAjuste.obra_social_id)
    )).mappings().all()

    # Lo que cada lote suma o resta en honorarios y en gastos (créditos +, débitos −): el resumen lo muestra por separado.
    netos_lote: dict[int, tuple[Decimal, Decimal]] = {}
    # El porcentaje de pago es de cada ítem, no del lote: la fila del lote no lleva porcentaje.
    if lote_rows:
        for lid, h, g in (await db.execute(
            select(
                Ajuste.lote_id,
                func.coalesce(func.sum(case((Ajuste.tipo == "d", -Ajuste.honorarios), else_=Ajuste.honorarios)), 0),
                func.coalesce(func.sum(case((Ajuste.tipo == "d", -Ajuste.gastos), else_=Ajuste.gastos)), 0),
            )
            .where(Ajuste.lote_id.in_([r["lote_id"] for r in lote_rows]))
            .group_by(Ajuste.lote_id)
        )).all():
            netos_lote[lid] = (_to_dec(h), _to_dec(g))

    lote_items = []
    lote_tot_deb = lote_tot_cred = Decimal("0")
    for r in lote_rows:
        deb  = _to_dec(r["total_debitos"])
        cred = _to_dec(r["total_creditos"])
        lote_items.append({
            "lote_id":            r["lote_id"],
            "tipo":               r["tipo"],
            "obra_social_id":     r["obra_social_id"],
            "obra_social_nombre": r["obra_social_nombre"],
            "mes_periodo":        r["mes_periodo"],
            "anio_periodo":       r["anio_periodo"],
            "estado":             r["estado"],
            "nro_factura":        r["nro_factura"],
            "refact_tipo_factura": r["refact_tipo_factura"],
            "refact_nro_factura":  r["refact_nro_factura"],
            "total_honorarios":   netos_lote.get(r["lote_id"], (Decimal("0"), Decimal("0")))[0],
            "total_gastos":       netos_lote.get(r["lote_id"], (Decimal("0"), Decimal("0")))[1],
            "total_debitos":      deb,
            "total_creditos":     cred,
        })
        lote_tot_deb  += deb
        lote_tot_cred += cred

    # ── 4. Adelantos ──────────────────────────────────────────────────────────
    A, I = LiquidacionAdelanto, LiquidacionAdelantoItem
    adel_rows = (await db.execute(
        select(
            A.id.label("adelanto_id"), A.estado, A.obra_social_id, A.factura_id,
            ObrasSociales.OBRA_SOCIAL.label("obra_social_nombre"),
            FacturacionCMC.nro_factura, A.mes_periodo, A.anio_periodo,
            func.count(I.id).label("prestaciones"),
            func.count(func.distinct(I.medico_id)).label("medicos"),
            func.coalesce(func.sum(I.honorarios), 0).label("total_honorarios"),
            func.coalesce(func.sum(I.gastos), 0).label("total_gastos"),
            func.coalesce(func.sum(I.importe_total), 0).label("total_bruto"),
        )
        .select_from(A)
        .join(I, I.adelanto_id == A.id)
        .join(ObrasSociales, ObrasSociales.NRO_OBRASOCIAL == A.obra_social_id)
        .outerjoin(FacturacionCMC, FacturacionCMC.id_prestaciones == A.factura_id)
        .where(A.pago_id == pago_id, A.estado.in_(ESTADOS_EN_PAGO))
        .group_by(A.id, A.estado, A.obra_social_id, A.factura_id, ObrasSociales.OBRA_SOCIAL,
                  FacturacionCMC.nro_factura, A.mes_periodo, A.anio_periodo)
        .order_by(A.id)
    )).mappings().all()
    adel_items = [
        {
            "adelanto_id":        r["adelanto_id"],
            "estado":             r["estado"],
            "obra_social_id":     r["obra_social_id"],
            "obra_social_nombre": r["obra_social_nombre"],
            "nro_factura":        r["nro_factura"],
            "mes_periodo":        r["mes_periodo"],
            "anio_periodo":       r["anio_periodo"],
            "porcentaje_pago":    porcentaje_por_factura.get(r["factura_id"]),
            "prestaciones":       r["prestaciones"],
            "medicos":            r["medicos"],
            "total_honorarios":   _to_dec(r["total_honorarios"]),
            "total_gastos":       _to_dec(r["total_gastos"]),
            "total_bruto":        _to_dec(r["total_bruto"]),
        }
        for r in adel_rows
    ]
    adel_tot = sum((a["total_bruto"] for a in adel_items), Decimal("0")).quantize(Decimal("0.01"))

    # ── 5. Compensaciones ─────────────────────────────────────────────────────
    comp_rows = (await db.execute(
        select(Compensacion, ListadoMedico.NOMBRE.label("medico_nombre"))
        .join(ListadoMedico, ListadoMedico.ID == Compensacion.medico_id)
        .where(Compensacion.pago_id == pago_id, Compensacion.estado.in_(COMP_EN_PAGO))
        .order_by(Compensacion.id)
    )).all()
    comp_items = [
        {
            "compensacion_id": r[0].id,
            "estado":          r[0].estado,
            "medico_id":       r[0].medico_id,
            "medico_nombre":   (r.medico_nombre or "").strip(),
            "leyenda":         leyenda_recibo(r[0]),
            "importe":         _to_dec(r[0].importe),
        }
        for r in comp_rows
    ]
    comp_favor = sum((c["importe"] for c in comp_items if c["importe"] > 0), Decimal("0"))
    comp_contra = sum((-c["importe"] for c in comp_items if c["importe"] < 0), Decimal("0"))

    socios = await socios_del_pago(db, pago_id)

    totales_pago = await recalcular_totales_pago(db, pago_id)
    return {
        "pago_id":     pago.id,
        "mes":         pago.mes,
        "anio":        pago.anio,
        "cantidad_socios": len(socios),
        "descripcion": pago.descripcion,
        "estado":      pago.estado,
        # Las mismas cifras del encabezado del pago: un solo «total a pagar» en todas las solapas.
        "resumen": {
            "total_bruto":                totales_pago["total_bruto"],
            "total_debitos_os":           totales_pago["total_debitos_os"],
            "total_arrastres":            totales_pago["total_arrastres"],
            "total_arrastres_cobrado":    totales_pago["total_arrastres_cobrado"],
            "total_creditos":             totales_pago["total_creditos"],
            "total_compensaciones":       totales_pago["total_compensaciones"],
            "total_deduccion":            totales_pago["total_deduccion"],
            "total_neto":                 totales_pago["total_neto"],
            "total_negativo_proximo_mes": totales_pago["total_negativo_proximo_mes"],
            "total_a_pagar":              totales_pago["total_a_pagar"],
        },
        "liquidaciones": {
            "items": liq_items,
            "totales": {
                "total_honorarios": liq_tot_honorarios.quantize(Decimal("0.01")),
                "total_gastos":     liq_tot_gastos.quantize(Decimal("0.01")),
                "total_bruto":      liq_tot_bruto.quantize(Decimal("0.01")),
                "total_debitos":    liq_tot_deb.quantize(Decimal("0.01")),
                "total_creditos":   liq_tot_cred.quantize(Decimal("0.01")),
                "total_reconocido": liq_tot_reconocido,
                "total_neto":       liq_tot_neto.quantize(Decimal("0.01")),
            },
        },
        "deducciones": {
            "items": ded_items,
            "totales": {
                "total_monto": ded_tot_monto.quantize(Decimal("0.01")),
            },
        },
        "lotes": {
            "items": lote_items,
            "totales": {
                "total_debitos":  lote_tot_deb.quantize(Decimal("0.01")),
                "total_creditos": lote_tot_cred.quantize(Decimal("0.01")),
            },
        },
        "adelantos": {
            "items": adel_items,
            "totales": {"total_bruto": adel_tot},
        },
        "compensaciones": {
            "items": comp_items,
            "totales": {
                "a_favor":   comp_favor.quantize(Decimal("0.01")),
                "en_contra": comp_contra.quantize(Decimal("0.01")),
                "neto":      (comp_favor - comp_contra).quantize(Decimal("0.01")),
            },
        },
    }


# ================================================
# Datos de los médicos de un pago, de una sola vez
# ================================================
class _CtxPago:
    """
    Lo que necesita el resumen de varios médicos de un pago, leído con UNA consulta por tema y agrupado por médico
    (antes eran ~10 consultas por médico: con 646 socios, más de 6.000 idas a la base). Con un solo médico se arma
    igual, con ese médico: hay una sola versión de cada consulta.
    """
    def __init__(self) -> None:
        self.medicos: dict[int, ListadoMedico] = {}
        self.liq: dict[int, list] = defaultdict(list)
        self.ajustes: dict[int, list] = defaultdict(list)
        self.adelantos: dict[int, list] = defaultdict(list)
        self.compensaciones: dict[int, list] = defaultdict(list)
        self.arrastres: dict[int, list] = {}
        self.deducciones: dict[int, list] = defaultdict(list)   # por quien paga (el pagador, si lo hay)
        self.titulares: dict[int, dict] = {}
        self.cobrado_antes: dict[int, Decimal] = {}
        self.resumenes: dict[int, PagoMedico] = {}


async def _precargar_ctx(
    db: AsyncSession, pago_id: int, pago: Pago, medico_ids: set[int], con_resumenes: bool = True
) -> _CtxPago:
    ctx = _CtxPago()
    ids = list(medico_ids)
    if not ids:
        return ctx

    ctx.medicos = {
        m.ID: m for m in (await db.execute(select(ListadoMedico).where(ListadoMedico.ID.in_(ids)))).scalars().all()
    }

    # ── 1. Liquidaciones donde participó cada médico ──────────────────────────
    # DetalleLiquidacion.medico_id == listado_medico.ID
    for r in (await db.execute(
        select(
            DetalleLiquidacion.medico_id.label("medico_id"),
            Liquidacion.id.label("liq_id"),
            Liquidacion.obra_social_id,
            Liquidacion.factura_id,
            Liquidacion.nro_factura,
            Liquidacion.factura_version,
            ObrasSociales.OBRA_SOCIAL.label("obra_social_nombre"),
            Liquidacion.mes_periodo,
            Liquidacion.anio_periodo,
            func.coalesce(func.sum(DetalleLiquidacion.honorarios), 0).label("total_honorarios"),
            func.coalesce(func.sum(DetalleLiquidacion.gastos), 0).label("total_gastos"),
            func.coalesce(func.sum(DetalleLiquidacion.importe_total), 0).label("total_bruto"),
        )
        .select_from(DetalleLiquidacion)
        .join(Liquidacion, Liquidacion.id == DetalleLiquidacion.liquidacion_id)
        .join(ObrasSociales, ObrasSociales.NRO_OBRASOCIAL == Liquidacion.obra_social_id)
        .where(
            Liquidacion.pago_id == pago_id,
            DetalleLiquidacion.medico_id.in_(ids),
        )
        .group_by(
            DetalleLiquidacion.medico_id,
            Liquidacion.id,
            Liquidacion.obra_social_id,
            Liquidacion.factura_id,
            Liquidacion.nro_factura,
            Liquidacion.factura_version,
            ObrasSociales.OBRA_SOCIAL,
            Liquidacion.mes_periodo,
            Liquidacion.anio_periodo,
        )
    )).all():
        ctx.liq[r.medico_id].append(r)

    # ── 2. Ajustes individuales (un row por cada Ajuste, con contexto del lote) ──
    for r in (await db.execute(
        select(
            Ajuste.medico_id.label("medico_id"),
            Ajuste.id.label("ajuste_id"),
            Ajuste.tipo,
            Ajuste.honorarios,
            Ajuste.gastos,
            Ajuste.observacion,
            Ajuste.porcentaje_pago,
            LoteAjuste.id.label("lote_id"),
            LoteAjuste.factura_id,
            LoteAjuste.obra_social_id,
            LoteAjuste.mes_periodo,
            LoteAjuste.anio_periodo,
        )
        .select_from(Ajuste)
        .join(LoteAjuste, LoteAjuste.id == Ajuste.lote_id)
        .where(
            LoteAjuste.pago_id == pago_id,
            Ajuste.medico_id.in_(ids),
        )
        .order_by(LoteAjuste.id, Ajuste.id)
    )).all():
        ctx.ajustes[r.medico_id].append(r)

    # ── 2b. Adelantos (una fila por adelanto) ─────────────────────────────────
    A, I = LiquidacionAdelanto, LiquidacionAdelantoItem
    for r in (await db.execute(
        select(
            I.medico_id.label("medico_id"),
            A.id.label("adelanto_id"), A.obra_social_id,
            ObrasSociales.OBRA_SOCIAL.label("obra_social_nombre"),
            FacturacionCMC.nro_factura, FacturacionCMC.version.label("factura_version"),
            A.mes_periodo, A.anio_periodo,
            func.count(I.id).label("prestaciones"),
            func.coalesce(func.sum(I.honorarios), 0).label("honorarios"),
            func.coalesce(func.sum(I.gastos), 0).label("gastos"),
            func.coalesce(func.sum(I.importe_total), 0).label("importe"),
        )
        .select_from(I)
        .join(A, A.id == I.adelanto_id)
        .join(ObrasSociales, ObrasSociales.NRO_OBRASOCIAL == A.obra_social_id)
        .outerjoin(FacturacionCMC, FacturacionCMC.id_prestaciones == A.factura_id)
        .where(
            A.pago_id == pago_id,
            A.estado.in_(ESTADOS_EN_PAGO),
            I.medico_id.in_(ids),
        )
        .group_by(I.medico_id, A.id, A.obra_social_id, ObrasSociales.OBRA_SOCIAL, FacturacionCMC.nro_factura,
                  FacturacionCMC.version, A.mes_periodo, A.anio_periodo)
        .order_by(A.id)
    )).all():
        ctx.adelantos[r.medico_id].append(r)

    # ── Compensaciones ────────────────────────────────────────────────────────
    for c in (await db.execute(
        select(Compensacion)
        .where(
            Compensacion.pago_id == pago_id,
            Compensacion.estado.in_(COMP_EN_PAGO),
            Compensacion.medico_id.in_(ids),
        )
        .order_by(Compensacion.id)
    )).scalars().all():
        ctx.compensaciones[c.medico_id].append(c)

    # ── Saldo arrastrado ──────────────────────────────────────────────────────
    ctx.arrastres = await detalle_arrastres_por_medico(db, pago_id, set(ids))

    # ── 4. Deducciones agrupadas por (nro_colegio + periodo_a_aplicar) ────────
    # Lo descuenta quien paga (el pagador, si lo hay): es de quien sale la plata.
    pagador = func.coalesce(Deduccion.pagador_medico_id, Deduccion.medico_id)
    no_arrastre = await _no_es_arrastre(db)
    group_ded = (
        Conceptos.nro_colegio, Conceptos.nombre, Deduccion.medico_id, Deduccion.mes_aplicar, Deduccion.anio_aplicar, pagador,
    )
    if pago.estado in ("C", "P"):
        # Pago cerrado (C o P): usamos lo efectivamente aplicado via DeduccionAplicacion
        ded_rows = (await db.execute(
            select(
                pagador.label("pagador_id"),
                Conceptos.nro_colegio.label("nro_deduccion"),
                Conceptos.nombre.label("nombre_deduccion"),
                Deduccion.medico_id.label("titular_id"),
                Deduccion.mes_aplicar,
                Deduccion.anio_aplicar,
                func.coalesce(func.sum(DeduccionAplicacion.aplicado), 0).label("total"),
                func.coalesce(func.sum(Deduccion.calculado_total), 0).label("adeudado"),
                func.group_concat(Deduccion.id).label("ded_ids"),
            )
            .select_from(DeduccionAplicacion)
            .join(Deduccion, Deduccion.id == DeduccionAplicacion.deduccion_id)
            .outerjoin(Conceptos, Conceptos.id == Deduccion.descuento_id)
            .where(
                DeduccionAplicacion.pago_id == pago_id,
                pagador.in_(ids),
                # El saldo arrastrado no es una deducción: ya va en los débitos.
                no_arrastre,
            )
            .group_by(*group_ded)
            .order_by(Deduccion.anio_aplicar, Deduccion.mes_aplicar)
        )).all()
    else:
        # Pago abierto: todavía no se cobró nada realmente, mostramos la preview
        ded_rows = (await db.execute(
            select(
                pagador.label("pagador_id"),
                Conceptos.nro_colegio.label("nro_deduccion"),
                Conceptos.nombre.label("nombre_deduccion"),
                Deduccion.medico_id.label("titular_id"),
                Deduccion.mes_aplicar,
                Deduccion.anio_aplicar,
                func.coalesce(func.sum(Deduccion.monto_aplicado_preview), 0).label("total"),
                func.coalesce(func.sum(Deduccion.calculado_total), 0).label("adeudado"),
                func.group_concat(Deduccion.id).label("ded_ids"),
                # Para «Quitar del pago»: sólo los porcentuales automáticos (las cuotas no se quitan).
                func.group_concat(Deduccion.id).label("ids"),
                func.max(case(
                    ((Deduccion.origen == "automatico") & (Deduccion.porcentaje_aplicado > 0), 1), else_=0
                )).label("quitable"),
            )
            .select_from(Deduccion)
            .outerjoin(Conceptos, Conceptos.id == Deduccion.descuento_id)
            .where(
                # Todas las en_pago de cada médico, no sólo las generadas en este pago: las
                # cuotas y deudas pendientes que entran solas tienen generado_en_pago_id NULL
                # y quedaban fuera de la vista previa (el neto salía más alto que el real).
                pagador.in_(ids),
                Deduccion.estado == "en_pago",
            )
            .group_by(*group_ded)
            .order_by(Deduccion.anio_aplicar, Deduccion.mes_aplicar)
        )).all()
    for r in ded_rows:
        ctx.deducciones[r.pagador_id].append(r)
    todas_las_filas = list(ded_rows)

    if pago.estado in ("C", "P"):
        # Las que estaban en el pago y no alcanzaron a cobrarse (el médico no tenía con qué) también van en el
        # recibo, con cobrado 0 y el saldo que quedó, como el sistema anterior. Solo se conocen mientras se
        # cierra el pago (ver DEDUCCIONES_EN_PAGO_AL_CIERRE).
        ids_al_cierre = DEDUCCIONES_EN_PAGO_AL_CIERRE.get()
        if ids_al_cierre:
            cobradas_aca = select(DeduccionAplicacion.deduccion_id).where(DeduccionAplicacion.pago_id == pago_id)
            for r in (await db.execute(
                select(
                    pagador.label("pagador_id"),
                    Conceptos.nro_colegio.label("nro_deduccion"),
                    Conceptos.nombre.label("nombre_deduccion"),
                    Deduccion.medico_id.label("titular_id"),
                    Deduccion.mes_aplicar,
                    Deduccion.anio_aplicar,
                    literal(Decimal("0")).label("total"),
                    func.coalesce(func.sum(Deduccion.calculado_total), 0).label("adeudado"),
                    func.group_concat(Deduccion.id).label("ded_ids"),
                )
                .select_from(Deduccion)
                .outerjoin(Conceptos, Conceptos.id == Deduccion.descuento_id)
                .where(
                    Deduccion.id.in_(ids_al_cierre),
                    Deduccion.id.not_in(cobradas_aca),
                    Deduccion.estado == "pendiente",
                    pagador.in_(ids),
                    no_arrastre,
                )
                .group_by(*group_ded)
                .order_by(Deduccion.anio_aplicar, Deduccion.mes_aplicar)
            )).all():
                ctx.deducciones[r.pagador_id].append(r)
                todas_las_filas.append(r)

    # Deducciones de otro médico que este paga (el pagador): el recibo aclara por quién.
    titulares_ajenos = {r.titular_id for r in todas_las_filas if r.titular_id != r.pagador_id}
    if titulares_ajenos:
        for tid, nro, nombre in (await db.execute(
            select(ListadoMedico.ID, ListadoMedico.NRO_SOCIO, ListadoMedico.NOMBRE)
            .where(ListadoMedico.ID.in_(titulares_ajenos))
        )).all():
            ctx.titulares[tid] = {"nro_socio": nro, "nombre": nombre}

    # Lo ya cobrado de cada deducción ANTES de este pago: en pagos anteriores y en caja. El «adeudado» es lo que se
    # debía al empezar el pago (cuota − cobrado antes), como el sistema anterior: una cuota de 10.000 con 8.000
    # cobrados antes figura con adeudado 2.000, no 10.000. El saldo es adeudado − cobrado en este pago.
    ids_ded = {int(i) for r in todas_las_filas for i in str(r.ded_ids or "").split(",") if i}
    if ids_ded:
        # La caja cuenta si se cobró antes del cierre; con el pago abierto cuenta toda (ya bajó el saldo).
        caja_antes = DeduccionAplicacion.pago_id.is_(None)
        if pago.estado in ("C", "P") and pago.cierre_timestamp is not None:
            caja_antes = and_(caja_antes, DeduccionAplicacion.created_at <= pago.cierre_timestamp)
        ids_lista = list(ids_ded)
        for desde in range(0, len(ids_lista), 2000):
            for did, monto in (await db.execute(
                select(DeduccionAplicacion.deduccion_id, func.coalesce(func.sum(DeduccionAplicacion.aplicado), 0))
                .where(
                    DeduccionAplicacion.deduccion_id.in_(ids_lista[desde:desde + 2000]),
                    or_(DeduccionAplicacion.pago_id < pago_id, caja_antes),
                )
                .group_by(DeduccionAplicacion.deduccion_id)
            )).all():
                ctx.cobrado_antes[did] = _to_dec(monto)

    if con_resumenes:
        for pm in (await db.execute(
            select(PagoMedico).where(PagoMedico.pago_id == pago_id, PagoMedico.medico_id.in_(ids))
        )).scalars().all():
            ctx.resumenes.setdefault(pm.medico_id, pm)
    return ctx


# ================================================
# Refrescar detalle de un médico en un pago
# ================================================
async def refrescar_detalle_medico(
    db: AsyncSession,
    pago_id: int,
    medico_db_id: int,
    pago: Optional[Pago] = None,
    guardar: bool = True,
    ctx: Optional[_CtxPago] = None,
    flush: bool = True,
) -> dict:
    """
    Recalcula y persiste PagoMedico + Recibo para un médico en un pago.
    Con `guardar=False` sólo calcula y devuelve (lo usa la consulta de lectura).
    Devuelve {medico_db_id: {info_medico, resumen, detalle}}.

    `ctx` trae ya leídos los datos de varios médicos (ver _CtxPago); sin él se leen los de este solo.
    Con `flush=False` el llamador hace el flush de todos juntos al terminar.

    Nota: medico_db_id es ListadoMedico.ID (PK interna), no NRO_SOCIO.
    """
    if pago is None:
        pago = await db.get(Pago, pago_id)
        if not pago:
            raise HTTPException(404, "Pago no encontrado")

    if ctx is None:
        ctx = await _precargar_ctx(db, pago_id, pago, {medico_db_id}, con_resumenes=guardar)
    medico = ctx.medicos.get(medico_db_id)
    if not medico:
        raise HTTPException(404, f"Médico ID {medico_db_id} no encontrado")

    info_medico = {
        "id": medico.ID,
        "nro_socio": medico.NRO_SOCIO,
        "matricula": medico.MATRICULA_PROV,
        "nombre": medico.NOMBRE,
    }

    # ── 1. Liquidaciones donde participó el médico ────────────────────────────
    # DetalleLiquidacion.medico_id == listado_medico.ID
    liq_rows = ctx.liq.get(medico_db_id, [])

    # ── 2. Ajustes individuales del médico en este pago ──────────────────────
    # Un row por cada Ajuste (no agrupado), con contexto del lote
    ajuste_rows = ctx.ajustes.get(medico_db_id, [])

    # ── 2b. Adelantos del médico en este pago (una fila por adelanto) ─────────
    adelanto_rows = ctx.adelantos.get(medico_db_id, [])

    # ── 3. Construir mapa de liquidaciones ────────────────────────────────────
    liq_map: dict[int, dict] = {}
    factura_to_liq: dict[int, int] = {}
    os_per_to_liq: dict[tuple, int] = {}
    total_liq_honorarios = Decimal("0")
    total_liq_gastos = Decimal("0")
    total_liq_bruto = Decimal("0")

    for r in liq_rows:
        h = _to_dec(r.total_honorarios)
        g = _to_dec(r.total_gastos)
        total_liq_honorarios += h
        total_liq_gastos += g
        total_liq_bruto += _to_dec(r.total_bruto)
        liq_map[r.liq_id] = {
            "obra_social_id":   r.obra_social_id,
            "obra_social":      r.obra_social_nombre,
            "periodo":          f"{r.mes_periodo:02d}/{r.anio_periodo}",
            "nro_factura":      r.nro_factura,
            "factura_version":  r.factura_version,
            "total_honorarios": h,
            "total_gastos":     g,
            "total_bruto":      _to_dec(r.total_bruto),
            "debitos":          {"total": Decimal("0"), "detalle": []},
            "creditos":         {"total": Decimal("0"), "detalle": []},
        }
        if r.factura_id is not None:
            factura_to_liq[r.factura_id] = r.liq_id
        else:
            os_per_to_liq[(r.obra_social_id, r.mes_periodo, r.anio_periodo)] = r.liq_id

    # El adelanto es producción del médico: suma al bruto, a los honorarios y a los gastos.
    adelantos_out: list[dict] = []
    total_adelantos = Decimal("0")
    for r in adelanto_rows:
        h, g, imp = _to_dec(r.honorarios), _to_dec(r.gastos), _to_dec(r.importe)
        total_liq_honorarios += h
        total_liq_gastos += g
        total_liq_bruto += imp
        total_adelantos += imp
        adelantos_out.append({
            "adelanto_id":      r.adelanto_id,
            "obra_social_id":   r.obra_social_id,
            "obra_social":      r.obra_social_nombre,
            "nro_factura":      r.nro_factura,
            "factura_version":  r.factura_version,
            "periodo":          f"{r.mes_periodo:02d}/{r.anio_periodo}",
            "prestaciones":     r.prestaciones,
            "total_honorarios": float(h),
            "total_gastos":     float(g),
            "total":            float(imp),
        })

    # Compensaciones del médico en este pago: no son producción (no tocan bruto, honorarios ni
    # gastos, así que no pagan porcentuales); suman o restan al reconocido.
    comp_rows_med = ctx.compensaciones.get(medico_db_id, [])
    compensaciones_out = [
        {"compensacion_id": c.id, "leyenda": leyenda_recibo(c), "importe": float(_to_dec(c.importe))}
        for c in comp_rows_med
    ]
    total_compensaciones = sum((_to_dec(c.importe) for c in comp_rows_med), Decimal("0"))

    # Distribuir cada ajuste individual en la liquidación de su factura.
    # Un ajuste cuya factura no está en este pago (p. ej. un lote sin_factura o
    # el de una complementaria que se paga en otra corrida) no se descarta:
    # cuenta igual en los totales del médico y se lista aparte en
    # "otros_ajustes", para que el recibo cuadre con lo que ya se le restó del
    # disponible a la hora de calcular deducciones.
    otros_ajustes: list[dict] = []
    otros_os_ids: set[int] = set()
    for r in ajuste_rows:
        if r.factura_id is not None:
            liq_id = factura_to_liq.get(r.factura_id)
        else:
            liq_id = os_per_to_liq.get((r.obra_social_id, r.mes_periodo, r.anio_periodo))
        h = _to_dec(r.honorarios)
        g = _to_dec(r.gastos)
        if liq_id is None:
            otros_os_ids.add(r.obra_social_id)
            otros_ajustes.append({
                "ajuste_id":      r.ajuste_id,
                "lote_id":        r.lote_id,
                "obra_social_id": r.obra_social_id,
                "periodo":        f"{r.mes_periodo:02d}/{r.anio_periodo}",
                "tipo":           "debito" if r.tipo == "d" else "credito",
                "honorarios":     float(h),
                "gastos":         float(g),
                "total":          float(h + g),
                "observacion":    r.observacion,
                "porcentaje_pago": float(r.porcentaje_pago) if r.porcentaje_pago is not None else None,
            })
            continue
        item = {
            "ajuste_id":  r.ajuste_id,
            "lote_id":    r.lote_id,
            "honorarios": float(h),
            "gastos":     float(g),
            "total":      float(h + g),
            "observacion": r.observacion,
            "porcentaje_pago": float(r.porcentaje_pago) if r.porcentaje_pago is not None else None,
        }
        bucket = "debitos" if r.tipo == "d" else "creditos"
        liq_map[liq_id][bucket]["detalle"].append(item)
        liq_map[liq_id][bucket]["total"] += h + g

    # Nombres de OS para los ajustes que cayeron fuera de las liquidaciones del pago
    otros_os_nombres: dict[int, str] = {}
    if otros_os_ids:
        rows_os = (await db.execute(
            select(ObrasSociales.NRO_OBRASOCIAL, ObrasSociales.OBRA_SOCIAL)
            .where(ObrasSociales.NRO_OBRASOCIAL.in_(otros_os_ids))
        )).all()
        otros_os_nombres = {r.NRO_OBRASOCIAL: r.OBRA_SOCIAL for r in rows_os}
    for item in otros_ajustes:
        item["obra_social"] = otros_os_nombres.get(item["obra_social_id"], "")

    total_otros_debitos = sum(
        (Decimal(str(a["total"])) for a in otros_ajustes if a["tipo"] == "debito"), Decimal("0")
    )
    total_otros_creditos = sum(
        (Decimal(str(a["total"])) for a in otros_ajustes if a["tipo"] == "credito"), Decimal("0")
    )

    # Saldo arrastrado: se resta como un débito más (igual que el sistema anterior), pero se
    # muestra aparte porque no viene de una obra social.
    arrastres_items = ctx.arrastres.get(medico_db_id, [])
    total_arrastres = sum((Decimal(str(a["total"])) for a in arrastres_items), Decimal("0"))

    # Totales de ajustes y serialización del mapa
    total_debitos = total_otros_debitos + total_arrastres
    total_creditos = total_otros_creditos
    liquidaciones_out: dict[str, dict] = {}

    for liq_id, data in liq_map.items():
        deb_total  = data["debitos"]["total"]
        cred_total = data["creditos"]["total"]
        total_debitos  += deb_total
        total_creditos += cred_total
        liquidaciones_out[str(liq_id)] = {
            "obra_social":      data["obra_social"],
            "periodo":          data["periodo"],
            "total_honorarios": float(data["total_honorarios"]),
            "total_gastos":     float(data["total_gastos"]),
            "total_bruto":      float(data["total_bruto"]),
            "debitos":  {"total": float(deb_total),  "detalle": data["debitos"]["detalle"]},
            "creditos": {"total": float(cred_total), "detalle": data["creditos"]["detalle"]},
        }

    # ── 4. Deducciones agrupadas por (nro_colegio + periodo_a_aplicar) ────────
    ded_rows = ctx.deducciones.get(medico_db_id, [])
    titular_info = ctx.titulares
    cobrado_antes = ctx.cobrado_antes

    total_deducciones = Decimal("0")
    ded_detalle = []
    for r in ded_rows:
        t = _to_dec(r.total)
        total_deducciones += t
        previo = sum((cobrado_antes.get(int(i), Decimal("0")) for i in str(r.ded_ids or "").split(",") if i), Decimal("0"))
        adeudado = _to_dec(r.adeudado) - previo   # lo que se debía al empezar este pago
        mes  = r.mes_aplicar
        anio = r.anio_aplicar
        item = {
            "nro_deduccion":    r.nro_deduccion,
            "nombre_deduccion": r.nombre_deduccion or "Manual",
            "periodo_a_aplicar": f"{mes:02d}/{anio}" if mes and anio else None,
            "total": float(t),
            "adeudado": float(adeudado),
            "saldo": float(max(adeudado - t, Decimal("0"))),
        }
        if r.titular_id != medico_db_id:
            item["por_cuenta_de"] = titular_info.get(r.titular_id, {"nro_socio": None, "nombre": None})
        ids = getattr(r, "ids", None)
        if ids:
            item["ids"] = [int(i) for i in str(ids).split(",") if i]
            item["quitable"] = bool(getattr(r, "quitable", 0))
        ded_detalle.append(item)

    deducciones_out = {
        "total":   float(total_deducciones),
        "detalle": ded_detalle,
    }

    # ── 5. Resumen ────────────────────────────────────────────────────────────
    # bruto = suma de importe_total (mismo campo que usa el header del pago vía
    # Liquidacion.total_bruto/recalcular_totales_de_liquidacion) — no
    # honorarios+gastos, que puede diferir por coseguro u otros ajustes al
    # desglose que no tocan el importe ya facturado por CMC (ver diagnóstico M4).
    total_bruto  = total_liq_bruto
    reconocido   = (total_bruto + total_creditos - total_debitos + total_compensaciones).quantize(Decimal("0.01"))
    neto_a_pagar = max(reconocido - total_deducciones, Decimal("0")).quantize(Decimal("0.01"))

    resumen = {
        "honorarios":  float(total_liq_honorarios.quantize(Decimal("0.01"))),
        "gastos":      float(total_liq_gastos.quantize(Decimal("0.01"))),
        "bruto":       float(total_bruto.quantize(Decimal("0.01"))),
        "debitos":     float(total_debitos.quantize(Decimal("0.01"))),
        "arrastres":   float(total_arrastres.quantize(Decimal("0.01"))),  # incluido en debitos
        "creditos":    float(total_creditos.quantize(Decimal("0.01"))),
        "compensaciones": float(total_compensaciones.quantize(Decimal("0.01"))),
        "reconocido":  float(reconocido),
        "deducciones": float(total_deducciones.quantize(Decimal("0.01"))),
        "neto_a_pagar": float(neto_a_pagar),
    }

    otros_ajustes_out = {
        "total_debitos":  float(total_otros_debitos.quantize(Decimal("0.01"))),
        "total_creditos": float(total_otros_creditos.quantize(Decimal("0.01"))),
        "detalle": otros_ajustes,
    }

    full_doc = {
        "info_medico": info_medico,
        "resumen":     resumen,
        "detalle": {
            "liquidaciones":  liquidaciones_out,
            "adelantos":      {"total": float(total_adelantos.quantize(Decimal("0.01"))), "detalle": adelantos_out},
            "compensaciones": {"total": float(total_compensaciones.quantize(Decimal("0.01"))), "detalle": compensaciones_out},
            "arrastres":      {"total": float(total_arrastres.quantize(Decimal("0.01"))), "detalle": arrastres_items},
            "deducciones":    deducciones_out,
            "otros_ajustes":  otros_ajustes_out,
        },
    }

    if not guardar:
        return {medico_db_id: full_doc}

    # ── 6. Upsert PagoMedico ──────────────────────────────────────────────────
    existing_pm = ctx.resumenes.get(medico_db_id)

    pm_vals = dict(
        honorarios=total_liq_honorarios,
        gastos=total_liq_gastos,
        bruto=total_bruto,
        debitos=total_debitos,
        creditos=total_creditos,
        reconocido=reconocido,
        deducciones=total_deducciones,
        neto_a_pagar=neto_a_pagar,
        estado="liquidado",
        detalle_json=full_doc,
    )
    if existing_pm:
        for k, v in pm_vals.items():
            setattr(existing_pm, k, v)
    else:
        nuevo = PagoMedico(pago_id=pago_id, medico_id=medico_db_id, **pm_vals)
        db.add(nuevo)
        ctx.resumenes[medico_db_id] = nuevo

    if flush:
        await db.flush()
    return {medico_db_id: full_doc}


async def generar_recibo_medico(
    db: AsyncSession,
    pago_id: int,
    medico_db_id: int,
    pago: Optional[Pago] = None,
    pm: Optional[PagoMedico] = None,
    recibos_por_resumen: Optional[dict[int, Recibo]] = None,
    flush: bool = True,
) -> Recibo:
    """
    Crea o actualiza el Recibo de un médico en un pago a partir de su PagoMedico.
    El estado inicial es 'en_revision' (pago abierto) o 'liquidado' (pago cerrado).

    Al generar los de todo un pago, `pm` y `recibos_por_resumen` (los recibos ya existentes por pago_medico_id)
    evitan dos consultas por médico, y con `flush=False` el llamador hace un solo flush al final.
    """
    if pago is None:
        pago = await db.get(Pago, pago_id)
        if not pago:
            raise HTTPException(404, "Pago no encontrado")

    if pm is None:
        pm = (await db.execute(
            select(PagoMedico).where(
                PagoMedico.pago_id == pago_id,
                PagoMedico.medico_id == medico_db_id,
            )
        )).scalars().first()
    if not pm:
        raise HTTPException(404, f"PagoMedico no encontrado para médico {medico_db_id} en pago {pago_id}")

    estado_recibo = "liquidado" if pago.estado in ("C", "P") else "en_revision"

    if recibos_por_resumen is not None:
        existing = recibos_por_resumen.get(pm.id)
    else:
        existing = (await db.execute(
            select(Recibo).where(Recibo.pago_medico_id == pm.id)
        )).scalars().first()

    if existing and existing.estado == "emitido":
        # Un recibo emitido es el punto de no retorno: no se vuelve a tocar.
        return existing

    if existing:
        existing.total_neto        = pm.neto_a_pagar
        existing.detalle_json      = pm.detalle_json
        # La fecha de emisión se pone recién al emitir el recibo (marcar_pagado): generar o recalcular no emite.
        existing.emision_timestamp = None
        existing.estado            = estado_recibo
        recibo = existing
    else:
        recibo = Recibo(
            nro_recibo=f"{pago_id:04d}-{medico_db_id}",
            pago_id=pago_id,
            medico_id=medico_db_id,
            pago_medico_id=pm.id,
            total_neto=pm.neto_a_pagar,
            detalle_json=pm.detalle_json,
            emision_timestamp=None,
            estado=estado_recibo,
        )
        db.add(recibo)
        if recibos_por_resumen is not None:
            recibos_por_resumen[pm.id] = recibo

    if flush:
        await db.flush()
    return recibo


async def quitar_resumenes_de_ausentes(db: AsyncSession, pago_id: int, presentes: set[int]) -> int:
    """
    Borra el resumen (PagoMedico) y el recibo sin emitir de los médicos que ya no participan
    en el pago: el que salió con un lote, un adelanto o una compensación después de «Generar
    recibos». Su resumen viejo daba un recibo o una deuda falsa al cerrar (N16).
    Un recibo emitido no se toca, ni su resumen. Sin commit.
    """
    ausentes = [
        pm for pm in (await db.execute(
            select(PagoMedico).where(PagoMedico.pago_id == pago_id)
        )).scalars().all()
        if pm.medico_id not in presentes
    ]
    if not ausentes:
        return 0
    emitidos = set((await db.execute(
        select(Recibo.medico_id).where(
            Recibo.pago_id == pago_id,
            Recibo.medico_id.in_([pm.medico_id for pm in ausentes]),
            Recibo.estado.in_(["emitido", "pagado"]),
        )
    )).scalars().all())
    ausentes = [pm for pm in ausentes if pm.medico_id not in emitidos]
    if not ausentes:
        return 0
    ids = [pm.medico_id for pm in ausentes]
    await db.execute(
        delete(Recibo).where(Recibo.pago_id == pago_id, Recibo.medico_id.in_(ids))
    )
    await db.execute(
        delete(PagoMedico).where(PagoMedico.pago_id == pago_id, PagoMedico.medico_id.in_(ids))
    )
    await db.flush()
    return len(ids)


async def refrescar_todos_medicos(db: AsyncSession, pago_id: int, pago: Pago) -> dict:
    """
    Llama a refrescar_detalle_medico para cada médico que participa en el pago: con
    prestaciones o con algún ajuste (un crédito de un lote sin factura, por ejemplo).
    Antes borra el resumen de los que ya no participan.
    Devuelve {medico_db_id: {info_medico, resumen, detalle}, ...}.
    """
    presentes = await _medicos_en_pago(db, pago_id)
    await quitar_resumenes_de_ausentes(db, pago_id, presentes)
    medico_ids = sorted(presentes)

    ctx = await _precargar_ctx(db, pago_id, pago, presentes)
    result: dict = {}
    for mid in medico_ids:
        r = await refrescar_detalle_medico(db, pago_id, mid, pago=pago, ctx=ctx, flush=False)
        result.update(r)
    await db.flush()
    return result


# Archivos de la pestaña «Exportables». Cada socio con neto > 0 cae en UNO solo:
#   santander / santander_30      transferencia a su CBU de Santander (la «_30» es la de CUIT que empieza con 30)
#   otros_bancos / otros_bancos_30  transferencia a su CBU de otro banco
#   cheques                       cobra con cheque
#   observados                    tiene que transferirse y no se puede: sin CBU válido o sin CUIT válido
# Esa separación (las CUIT 30 en su propio archivo, nunca repetidas) es la del sistema anterior.
TIPOS_INFORME = ("santander", "santander_30", "otros_bancos", "otros_bancos_30", "cheques", "observados")


def _clasificar_para_informe(medio_cobro: Optional[str], cbu_santander, cbu_otro_banco, cuit) -> tuple[str, Optional[str], Optional[str], str]:
    """(tipo de archivo, motivo si es observado, CBU a usar, CUIT en 11 dígitos)."""
    cuit_limpio = solo_digitos(cuit)
    medio = medio_cobro or "cheque"
    if medio == "cheque":
        return "cheques", None, None, cuit_limpio

    if medio == "santander":
        cbu = (cbu_santander or "").strip()
        if not es_cbu_valido(cbu):
            return "observados", "Cobra por Santander y su CBU no es válido", None, cuit_limpio
        if not es_santander(cbu):
            return "observados", "El CBU de Santander no empieza con 072", None, cuit_limpio
        base = "santander"
    else:
        cbu = (cbu_otro_banco or "").strip()
        if not es_cbu_valido(cbu):
            return "observados", "Cobra por otro banco y su CBU no es válido", None, cuit_limpio
        if es_santander(cbu):
            return "observados", "El CBU de «otro banco» es de Santander", None, cuit_limpio
        base = "otros_bancos"

    if not es_cuit_valido(cuit_limpio):
        return "observados", "El CUIT está vacío o no es válido", cbu, cuit_limpio
    return (f"{base}_30" if cuit_limpio.startswith("30") else base), None, cbu, cuit_limpio


async def congelar_datos_de_cobro(db: AsyncSession, pago_id: int) -> int:
    """Copia a cada resumen del pago el CBU, el CUIT y el medio de cobro que el socio tiene ahora en su ficha (H-020).
    Se llama al marcar el pago como pagado: desde ahí los archivos del banco salen de esta copia y un archivo bajado
    días después sigue diciendo lo que se transfirió. Antes (pago cerrado sin pagar) valen los de la ficha, así una
    corrección llega al archivo antes de transferir. Sin commit. Devuelve cuántos resúmenes congeló."""
    r = await db.execute(text(
        "UPDATE pago_medico pm JOIN listado_medico m ON m.ID = pm.medico_id "
        "SET pm.cobro_medio = m.medio_cobro, pm.cobro_cbu_santander = m.cbu_santander, "
        "    pm.cobro_cbu_otro_banco = m.cbu_otro_banco, pm.cobro_cuit = m.CUIT "
        "WHERE pm.pago_id = :p"
    ), {"p": pago_id})
    return r.rowcount


async def informe_pago(db: AsyncSession, pago_id: int, tipo: str) -> dict:
    """Socios del pago que van en un archivo del banco (ver TIPOS_INFORME).

    * Solo con el pago cerrado: con el pago abierto los netos todavía se mueven.
    * Solo neto > 0: el que cobra cero no va en ningún archivo.
    * `resumen` trae la cantidad y el total de TODOS los archivos, para que la pantalla
      avise cuántos observados hay sin tener que pedirlos.
    * Pago pagado: CBU, CUIT y medio de cobro son los congelados al pagarlo (congelar_datos_de_cobro); si un
      resumen no los tiene (pagos anteriores al cambio), los de la ficha. Pago cerrado: los de la ficha.
    """
    if tipo not in TIPOS_INFORME:
        raise HTTPException(400, f"Tipo de informe inválido: {tipo}")

    pago = await db.get(Pago, pago_id)
    if not pago:
        raise HTTPException(404, "Pago no encontrado")
    if pago.estado == "A":
        raise HTTPException(409, "Cerrá el pago antes de generar los archivos del banco.")

    stmt = (
        select(
            ListadoMedico.ID.label("medico_id"),
            ListadoMedico.NRO_SOCIO.label("nro_socio"),
            ListadoMedico.NOMBRE.label("nombre"),
            # Congelados se usan los cuatro juntos (cobro_medio no es NULL); si no, los cuatro de la ficha.
            case((PagoMedico.cobro_medio.is_not(None), PagoMedico.cobro_cuit), else_=ListadoMedico.CUIT).label("cuit"),
            case((PagoMedico.cobro_medio.is_not(None), PagoMedico.cobro_cbu_santander), else_=ListadoMedico.cbu_santander).label("cbu_santander"),
            case((PagoMedico.cobro_medio.is_not(None), PagoMedico.cobro_cbu_otro_banco), else_=ListadoMedico.cbu_otro_banco).label("cbu_otro_banco"),
            func.coalesce(PagoMedico.cobro_medio, ListadoMedico.medio_cobro).label("medio_cobro"),
            PagoMedico.cobro_medio.is_not(None).label("congelado"),
            PagoMedico.neto_a_pagar.label("neto_a_pagar"),
        )
        .select_from(PagoMedico)
        .join(ListadoMedico, ListadoMedico.ID == PagoMedico.medico_id)
        .where(PagoMedico.pago_id == pago_id, PagoMedico.neto_a_pagar > 0)
        .order_by(ListadoMedico.NOMBRE)
    )
    rows = (await db.execute(stmt)).mappings().all()

    resumen = {t: {"cantidad": 0, "total": Decimal("0")} for t in TIPOS_INFORME}
    medicos = []
    for r in rows:
        destino, motivo, cbu, cuit = _clasificar_para_informe(
            r["medio_cobro"], r["cbu_santander"], r["cbu_otro_banco"], r["cuit"]
        )
        neto = _to_dec(r["neto_a_pagar"])
        resumen[destino]["cantidad"] += 1
        resumen[destino]["total"] += neto
        if destino != tipo:
            continue
        medicos.append(
            {
                "medico_id": r["medico_id"],
                "nro_socio": r["nro_socio"],
                "nombre": r["nombre"] or "",
                "cuit": cuit or None,
                "cbu": cbu,
                "medio_cobro": r["medio_cobro"],
                "neto_a_pagar": neto,
                "motivo": motivo,
            }
        )

    for t in resumen:
        resumen[t]["total"] = resumen[t]["total"].quantize(Decimal("0.01"))
    total_neto = sum((m["neto_a_pagar"] for m in medicos), Decimal("0")).quantize(Decimal("0.01"))

    return {
        "pago_id": pago_id,
        "tipo": tipo,
        # «al_pagar»: los datos de cobro son los del momento en que se marcó pagado; «ficha»: los de hoy.
        "datos_de_cobro": "al_pagar" if rows and all(r["congelado"] for r in rows) else "ficha",
        "total_neto": total_neto,
        "cantidad": len(medicos),
        "medicos": medicos,
        "resumen": resumen,
    }


async def generar_todos_recibos(
    db: AsyncSession,
    pago_id: int,
    medico_ids: Optional[list[int]] = None,
    pago: Optional[Pago] = None,
) -> list[Recibo]:
    """
    Genera/actualiza recibos para los médicos indicados (o todos si medico_ids es None).
    Copia el detalle_json desde PagoMedico al Recibo.

    Antes recalcula el resumen de cada médico, así el recibo nunca sale con montos viejos.
    No se genera recibo a un médico que no tiene prestaciones en el pago y no tiene nada
    para cobrar (por ejemplo, sólo débitos): su deuda no es un recibo.
    """
    if pago is None:
        pago = await db.get(Pago, pago_id)
        if not pago:
            raise HTTPException(404, "Pago no encontrado")

    if medico_ids:
        presentes = await _medicos_en_pago(db, pago_id)
        await quitar_resumenes_de_ausentes(db, pago_id, presentes)
        medico_ids = [mid for mid in medico_ids if mid in presentes]
        if not medico_ids:
            raise HTTPException(404, "Los médicos indicados no participan en este pago")
        ctx = await _precargar_ctx(db, pago_id, pago, set(medico_ids))
        for mid in medico_ids:
            await refrescar_detalle_medico(db, pago_id, mid, pago=pago, ctx=ctx, flush=False)
        await db.flush()
    else:
        await refrescar_todos_medicos(db, pago_id, pago)

    if medico_ids:
        stmt = select(PagoMedico).where(
            PagoMedico.pago_id == pago_id,
            PagoMedico.medico_id.in_(medico_ids),
        )
    else:
        stmt = select(PagoMedico).where(PagoMedico.pago_id == pago_id)

    pm_rows = (await db.execute(stmt)).scalars().all()
    if not pm_rows:
        raise HTTPException(404, "No se encontraron PagoMedico para los médicos indicados")

    recibos_por_resumen = {
        r.pago_medico_id: r
        for r in (await db.execute(select(Recibo).where(Recibo.pago_id == pago_id))).scalars().all()
    }
    recibos = []
    for pm in pm_rows:
        if _to_dec(pm.bruto) == 0 and _to_dec(pm.neto_a_pagar) <= 0:
            # Sin prestaciones ni nada para cobrar: si había un recibo sin emitir, se retira.
            await db.execute(
                delete(Recibo).where(Recibo.pago_medico_id == pm.id, Recibo.estado != "emitido")
            )
            continue
        recibo = await generar_recibo_medico(
            db, pago_id, pm.medico_id, pago=pago, pm=pm, recibos_por_resumen=recibos_por_resumen, flush=False
        )
        recibos.append(recibo)
    await db.flush()
    return recibos


async def recibos_desactualizados(db: AsyncSession, pago: Pago, recibos: list[Recibo]) -> set[int]:
    """
    medico_id de los recibos sin emitir de un pago ABIERTO que ya no coinciden con el pago de hoy: su resumen
    (bruto, débitos, créditos, deducciones, neto…) es otro porque después de generarlos entró o salió una
    factura, un lote, una deducción, etc., o el socio ya no participa del pago (H-006).
    Sólo lee: la pestaña Recibos lo usa para actualizarlos. Con el pago cerrado los recibos ya salen del cierre.
    """
    if pago.estado != "A":
        return set()
    borradores = [r for r in recibos if r.estado in ("en_revision", "liquidado")]
    if not borradores:
        return set()
    presentes = await _medicos_en_pago(db, pago.id)
    dentro = {r.medico_id for r in borradores} & presentes
    ctx = await _precargar_ctx(db, pago.id, pago, dentro, con_resumenes=False) if dentro else None
    viejos: set[int] = set()
    for r in borradores:
        if r.medico_id not in dentro:
            viejos.add(r.medico_id)
            continue
        doc = (await refrescar_detalle_medico(db, pago.id, r.medico_id, pago=pago, guardar=False, ctx=ctx))[r.medico_id]
        if (r.detalle_json or {}).get("resumen") != doc["resumen"]:
            viejos.add(r.medico_id)
    return viejos
