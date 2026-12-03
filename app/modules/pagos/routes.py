from decimal import Decimal
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.dates import ahora_utc
from app.db.database import get_db
from app.db.models import (
    Liquidacion,
    LoteAjuste,
    Pago,
    PagoMedico,
    Recibo,
    RetencionGanancias,
)
from app.modules.deducciones.helpers import _medicos_en_pago
from app.modules.liquidacion.service import factura_en_pago, lotes_sin_cobertura, sacar_lotes_del_pago
from app.modules.pagos.schemas import (
    AvisosPagoRead,
    EditarEstadoRecibosPayload,
    EliminarRecibosPayload,
    GenerarRecibosPayload,
    InformePagoRead,
    PagoCreate,
    PagoRead,
    PagoUpdate,
    PagoVistaPreviaRead,
    ReciboRead,
    TipoInforme,
)
from app.modules.arrastres.queries import consumir_arrastres_al_cierre
from app.modules.deducciones.service import (
    aplicar_deducciones_al_cierre,
    crear_saldos_deudores,
    generar_y_recalcular_porcentuales,
    quitar_saldos_deudores_del_pago,
)
from app.modules.pagos.service import (
    congelar_datos_de_cobro,
    generar_recibo_medico,
    generar_todos_recibos,
    informe_pago,
    recalcular_totales_pago,
    recibos_desactualizados,
    _precargar_ctx,
    refrescar_detalle_medico,
    vista_previa_pago,
    conteos_del_pago,
)
from app.modules.retenciones.service import socios_ganancias_sin_cuit
from app.services.deducciones_update import (
    marcar_deducciones_aplicadas,
    revertir_deducciones_al_reabrir,
)
from app.services.lote_ajuste_update import (
    marcar_lotes_aplicados,
    revertir_lotes_al_reabrir,
)
from app.services.detalle_facturacion_update import (
    marcar_prestaciones_liquidadas,
    revertir_prestaciones_liquidadas,
)
from app.services.deducciones_rollback import rollback_deducciones_pago
from app.services.adelanto_update import (
    marcar_adelantos_aplicados,
    revertir_adelantos_al_reabrir,
    rollback_adelantos_pago,
)
from app.services.compensacion_update import (
    marcar_compensaciones_pagadas,
    revertir_compensaciones_al_reabrir,
    rollback_compensaciones_pago,
)
from app.services.lote_ajuste_rollback import rollback_lotes_pago
from app.services.liquidaciones_rollback import rollback_liquidaciones_pago, rollback_recibos_pago

router = APIRouter()


async def _pago_bloqueado(db: AsyncSession, pago_id: int) -> Pago:
    """El pago con su fila bloqueada (SELECT ... FOR UPDATE) hasta el commit, o 404. Cerrar, reabrir y marcar como
    pagado lo toman primero: dos pedidos sobre el mismo pago se hacen uno después del otro y el segundo ve el
    estado que dejó el primero."""
    pago = await db.get(Pago, pago_id, with_for_update=True, populate_existing=True)
    if not pago:
        raise HTTPException(404, "Pago no encontrado")
    return pago


def _enrich_pago(pago: Pago, totales: dict) -> PagoRead:
    return PagoRead(
        id=pago.id,
        anio=pago.anio,
        mes=pago.mes,
        descripcion=pago.descripcion,
        estado=pago.estado,
        cierre_timestamp=pago.cierre_timestamp,
        deducciones_dirty=pago.deducciones_dirty,
        total_bruto=totales["total_bruto"],
        total_debitos=totales["total_debitos"],
        total_creditos=totales["total_creditos"],
        total_neto=totales["total_neto"],
        total_deduccion=totales["total_deduccion"],
        total_adelantos=totales.get("total_adelantos", 0),
        total_compensaciones=totales.get("total_compensaciones", 0),
        total_debitos_os=totales.get("total_debitos_os", 0),
        total_arrastres=totales.get("total_arrastres", 0),
        total_arrastres_cobrado=totales.get("total_arrastres_cobrado", 0),
        total_negativo_proximo_mes=totales.get("total_negativo_proximo_mes", 0),
        total_a_pagar=totales.get("total_a_pagar", totales["total_neto"]),
    )


async def _pago_con_conteos(db: AsyncSession, pago: Pago, totales: dict) -> PagoRead:
    """Un pago solo (no el listado): además de los totales, cuántas facturas, lotes y socios tiene."""
    return _enrich_pago(pago, totales).model_copy(update=await conteos_del_pago(db, pago.id))


# ================================================
# GET /pagos — Listar pagos
# ================================================
@router.get("/", response_model=List[PagoRead])
async def listar_pagos(
    anio: Optional[int] = Query(None, ge=1900, le=3000),
    mes: Optional[int] = Query(None, ge=1, le=12),
    estado: Optional[str] = Query(None, description="A o C"),
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(Pago).order_by(Pago.anio.desc(), Pago.mes.desc(), Pago.id.desc())
    if anio is not None:
        stmt = stmt.where(Pago.anio == anio)
    if mes is not None:
        stmt = stmt.where(Pago.mes == mes)
    if estado is not None:
        stmt = stmt.where(Pago.estado == estado)
    stmt = stmt.offset(skip).limit(limit)

    pagos = (await db.execute(stmt)).scalars().all()

    result = []
    for pago in pagos:
        totales = await recalcular_totales_pago(db, pago.id)
        result.append(_enrich_pago(pago, totales))
    return result


# ================================================
# POST /pagos — Crear pago
# ================================================
@router.post("/", response_model=PagoRead, status_code=201)
async def crear_pago(payload: PagoCreate, db: AsyncSession = Depends(get_db)):
    # 409 si ya hay pago en estado='A'
    existing_open = (await db.execute(
        select(Pago.id).where(Pago.estado == "A").limit(1)
    )).first()
    if existing_open:
        raise HTTPException(
            409,
            detail={
                "reason": "pago_abierto_existe",
                "pago_id": existing_open[0],
                "message": "Ya existe un pago en estado abierto. Ciérrelo antes de crear uno nuevo.",
            },
        )

    obj = Pago(anio=payload.anio, mes=payload.mes, descripcion=payload.descripcion)
    db.add(obj)
    await db.flush()
    # Las cuotas de compensaciones cuyo mes llegó entran solas (y con ellas, las deducciones
    # pendientes de esos socios).
    await generar_y_recalcular_porcentuales(db, obj.id)
    await db.commit()
    await db.refresh(obj)

    totales = await recalcular_totales_pago(db, obj.id)
    return await _pago_con_conteos(db, obj, totales)


# ================================================
# GET /pagos/{pago_id} — Obtener pago
# ================================================
@router.get("/{pago_id}", response_model=PagoRead)
async def obtener_pago(pago_id: int, db: AsyncSession = Depends(get_db)):
    pago = await db.get(Pago, pago_id)
    if not pago:
        raise HTTPException(404, "Pago no encontrado")
    totales = await recalcular_totales_pago(db, pago_id)
    return await _pago_con_conteos(db, pago, totales)


# ================================================
# PUT /pagos/{pago_id} — Editar pago
# ================================================
@router.put("/{pago_id}", response_model=PagoRead)
async def editar_pago(pago_id: int, payload: PagoUpdate, db: AsyncSession = Depends(get_db)):
    pago = await db.get(Pago, pago_id)
    if not pago:
        raise HTTPException(404, "Pago no encontrado")
    if pago.estado != "A":
        raise HTTPException(409, "No se puede editar un pago cerrado")

    if payload.descripcion is not None:
        pago.descripcion = payload.descripcion

    await db.commit()
    await db.refresh(pago)
    totales = await recalcular_totales_pago(db, pago_id)
    return await _pago_con_conteos(db, pago, totales)


# ================================================
# DELETE /pagos/{pago_id} — Eliminar pago
# ================================================
@router.delete("/{pago_id}", status_code=204)
async def eliminar_pago(pago_id: int, db: AsyncSession = Depends(get_db)):
    pago = await db.get(Pago, pago_id)
    if not pago:
        raise HTTPException(404, "Pago no encontrado")

    # Un pago marcado P (Pagado) es un registro cerrado del todo: no se borra.
    if pago.estado == "P":
        raise HTTPException(409, "No se puede eliminar un pago marcado como pagado")

    # Un recibo emitido es un recibo pagado: no se elimina un pago que ya los tiene.
    rec_pagados = (await db.execute(
        select(func.count(Recibo.id)).where(
            Recibo.pago_id == pago_id,
            Recibo.estado.in_(["emitido", "pagado"]),
        )
    )).scalar_one()
    if rec_pagados > 0:
        raise HTTPException(
            409,
            detail={
                "reason": "recibos_pagados",
                "cantidad": rec_pagados,
                "message": "No se puede eliminar un pago con recibos emitidos.",
            },
        )

    # Un pago cerrado deja «pagadas» a sus facturas, y eso habilita los lotes de esas facturas en otros pagos.
    # Si se elimina, esos lotes pierden la cobertura: los del pago abierto salen del pago; si alguno está en un
    # pago cerrado no se puede (es inmutable), así que se frena antes de tocar nada.
    lotes_a_sacar: dict[int, list] = {}
    if pago.estado == "C":
        pagos_con_lotes = (await db.execute(
            select(LoteAjuste.pago_id).where(
                LoteAjuste.pago_id.is_not(None), LoteAjuste.pago_id != pago_id,
                LoteAjuste.factura_id.is_not(None), LoteAjuste.estado.in_(["L", "AP"]),
            ).distinct()
        )).scalars().all()
        for otro_id in pagos_con_lotes:
            # Sólo los que dependían de este pago: su factura está en él. Los lotes históricos (migrados del
            # sistema anterior) sin cobertura desde siempre no cambian por esta baja.
            sin = [
                l for l in await lotes_sin_cobertura(db, otro_id, excepto_pago_id=pago_id, estados=("L", "AP"))
                if await factura_en_pago(db, l.factura_id, pago_id)
            ]
            if not sin:
                continue
            otro = await db.get(Pago, otro_id)
            if otro and otro.estado != "A":
                raise HTTPException(
                    409,
                    f"No se puede eliminar el pago: los lotes {', '.join('#' + str(l.id) for l in sin)} del pago "
                    f"#{otro_id} (cerrado) son de facturas que sólo se pagaron en este.",
                )
            lotes_a_sacar[otro_id] = sin

    # Rollback en orden respetando FK constraints:
    # 0. Deudas de médicos que este pago dejó pendientes al cerrar (409 si ya se descontaron)
    await quitar_saldos_deudores_del_pago(db, pago_id)

    # 1. Deducciones: elimina DeduccionAplicacion, revierte estado según tipo
    await rollback_deducciones_pago(db, pago_id)

    # 2. Lotes: desvincula LoteAjuste (L → C, pago_id → NULL)
    await rollback_lotes_pago(db, pago_id)
    medicos_por_pago: dict[int, list[int]] = {
        otro_id: await sacar_lotes_del_pago(db, lotes) for otro_id, lotes in lotes_a_sacar.items()
    }

    # 3. Prestaciones CMC liquidadas (L → C) — tiene que ir ANTES de borrar las
    #    liquidaciones/detalles, porque lee detalle_liquidacion para saber cuáles.
    await revertir_prestaciones_liquidadas(db, pago_id)

    # 3b. Adelantos del pago: vuelven a «cerrado» y sin pago (después del paso 3, que los lee por pago_id)
    await rollback_adelantos_pago(db, pago_id)

    # 3c. Compensaciones del pago: vuelven a pendientes y sin pago
    await rollback_compensaciones_pago(db, pago_id)

    # 3d. La cuenta de Ganancias del pago (la FK tiene ON DELETE CASCADE; se borra explícito
    #     para no depender de eso).
    await db.execute(delete(RetencionGanancias).where(RetencionGanancias.pago_id == pago_id))

    # 4. Recibos (emitidos/pendientes): eliminar antes que Liquidacion por FK RESTRICT
    await rollback_recibos_pago(db, pago_id)

    # 5. Liquidaciones y sus detalles
    await rollback_liquidaciones_pago(db, pago_id)

    # 6. Eliminar Pago (PagoMedico se elimina por CASCADE automáticamente)
    await db.delete(pago)
    await db.flush()

    # 7. El pago abierto que perdió lotes (2) se recalcula: deducciones y resumen de los médicos de esos lotes.
    for otro_id, medico_ids in medicos_por_pago.items():
        otro = await db.get(Pago, otro_id)
        await generar_y_recalcular_porcentuales(db, otro_id)
        for medico_id in medico_ids:
            await refrescar_detalle_medico(db, otro_id, medico_id, pago=otro)
    await db.commit()
    return None


# ================================================
# POST /pagos/{pago_id}/cerrar — Cerrar pago
# ================================================
@router.post("/{pago_id}/cerrar", status_code=200)
async def cerrar_pago(pago_id: int, db: AsyncSession = Depends(get_db)):
    # Bloquea la fila del pago hasta el commit: si otra pestaña lo está cerrando, esta espera a que termine y
    # después ve el pago ya cerrado (409 claro) en vez de chocar con ella a mitad de camino.
    pago = await _pago_bloqueado(db, pago_id)
    if pago.estado != "A":
        raise HTTPException(409, "El pago ya está cerrado (puede que lo haya cerrado otra persona o pestaña). Recargá la página.")

    # 0. Dejar las deducciones al día: cuotas y deudas pendientes de los médicos del pago,
    #    porcentuales y vista previa. Antes dependía de un botón que nadie tenía a mano.
    await generar_y_recalcular_porcentuales(db, pago_id)

    # 1. Aplicar deducciones (greedy: mayor primero por médico) — marca aplicado/pendiente
    await aplicar_deducciones_al_cierre(db, pago_id)

    # 2. Red de seguridad: cualquier Deduccion en_pago que haya escapado el paso anterior
    ded_extra = await marcar_deducciones_aplicadas(db, pago_id)

    # 2b. El saldo arrastrado de los médicos se da por consumido (se restó del reconocido como un
    #     débito). Tiene que ir antes de marcar el pago como cerrado.
    arrastres_consumidos = await consumir_arrastres_al_cierre(db, pago)

    # 3. Marcar lotes: L → AP (Aplicado — inmutables desde ahora)
    lotes_info = await marcar_lotes_aplicados(db, pago_id)
    lotes_info["adelantos_aplicados"] = await marcar_adelantos_aplicados(db, pago_id)
    lotes_info["compensaciones_pagadas"] = await marcar_compensaciones_pagadas(db, pago_id)

    # 4. Marcar como liquidadas (C → L) las prestaciones CMC que este pago
    #    efectivamente liquidó — ver diagnóstico C3/A7.
    prestaciones_liquidadas = await marcar_prestaciones_liquidadas(db, pago_id)

    pago.estado = "C"
    pago.cierre_timestamp = ahora_utc()  # en UTC, como created_at (H-019)
    await db.flush()

    # 5. Resumen de cada médico con lo realmente aplicado y recibos al día (liquidado),
    #    en la misma transacción del cierre.
    try:
        await generar_todos_recibos(db, pago_id, pago=pago)
    except HTTPException as e:
        if e.status_code != 404:  # 404 = el pago no tiene ningún médico todavía
            raise

    # 6. Lo que un médico debe de más (débitos > producción) queda como deuda pendiente.
    saldos_deudores = await crear_saldos_deudores(db, pago)

    await db.commit()
    await db.refresh(pago)
    totales = await recalcular_totales_pago(db, pago_id)
    result = await _pago_con_conteos(db, pago, totales)
    return {
        **result.model_dump(),
        "cierre_info": {
            **lotes_info,
            "deducciones_aplicadas_extra": ded_extra,
            "prestaciones_liquidadas": prestaciones_liquidadas,
            "saldos_deudores": saldos_deudores,
            "arrastres_consumidos": arrastres_consumidos,
        },
    }


# ================================================
# POST /pagos/{pago_id}/reabrir — Reabrir pago
# ================================================
@router.post("/{pago_id}/reabrir", response_model=PagoRead)
async def reabrir_pago(pago_id: int, db: AsyncSession = Depends(get_db)):
    pago = await _pago_bloqueado(db, pago_id)
    if pago.estado == "A":
        raise HTTPException(409, "El pago ya está abierto (puede que lo haya reabierto otra persona o pestaña). Recargá la página.")
    if pago.estado == "P":
        raise HTTPException(409, "No se puede reabrir un pago marcado como pagado")

    # 409 si hay recibos emitidos o pagados
    rec_activos = (await db.execute(
        select(func.count(Recibo.id)).where(
            Recibo.pago_id == pago_id,
            Recibo.estado.in_(["emitido", "pagado"]),
        )
    )).scalar_one()
    if rec_activos > 0:
        raise HTTPException(409, "No se puede reabrir un pago con recibos emitidos")

    # 409 si ya hay otro pago abierto
    otro_abierto = (await db.execute(
        select(Pago.id).where(Pago.estado == "A", Pago.id != pago_id).limit(1)
    )).first()
    if otro_abierto:
        raise HTTPException(409, f"Ya existe otro pago abierto (id={otro_abierto[0]})")

    # Las deudas que dejó el cierre se rehacen al volver a cerrar (409 si ya se descontaron)
    await quitar_saldos_deudores_del_pago(db, pago_id)

    # Revertir deducciones: aplicado → en_pago (re-evaluadas en el próximo cierre)
    await revertir_deducciones_al_reabrir(db, pago_id)

    # Revertir lotes: AP → L (vuelven a "En liquidaciones")
    await revertir_lotes_al_reabrir(db, pago_id)

    # Revertir adelantos: AP → L
    await revertir_adelantos_al_reabrir(db, pago_id)

    # Revertir compensaciones: pagada → en_pago
    await revertir_compensaciones_al_reabrir(db, pago_id)

    # Revertir prestaciones CMC liquidadas: L → C (ver diagnóstico C3/A7)
    await revertir_prestaciones_liquidadas(db, pago_id)

    # Los recibos vuelven a borrador: el pago abierto puede cambiar sus montos.
    await db.execute(
        update(Recibo)
        .where(Recibo.pago_id == pago_id, Recibo.estado == "liquidado")
        .values(estado="en_revision")
    )

    pago.estado = "A"
    pago.cierre_timestamp = None
    await db.flush()
    # Las deducciones que el cierre dejó pendientes (cobradas en parte) vuelven a entrar al pago ahora, como al
    # abrirlo: si no, el total del pago reabierto salía distinto hasta el próximo refresco (H-017).
    await generar_y_recalcular_porcentuales(db, pago_id)
    await db.commit()
    await db.refresh(pago)
    totales = await recalcular_totales_pago(db, pago_id)
    return await _pago_con_conteos(db, pago, totales)


# ================================================
# POST /pagos/{pago_id}/marcar_pagado — Marcar como pagado
# ================================================
@router.post("/{pago_id}/marcar_pagado", response_model=PagoRead)
async def marcar_pagado(pago_id: int, db: AsyncSession = Depends(get_db)):
    """
    Marca el pago como P (Pagado) y emite los recibos de todos los médicos del pago de
    una vez. Terminal: desde acá no se puede reabrir (ver reabrir_pago).

    Un recibo emitido es un recibo pagado: se le paga siempre a todos juntos.
    """
    pago = await _pago_bloqueado(db, pago_id)
    if pago.estado == "P":
        raise HTTPException(409, "El pago ya está marcado como pagado (puede que lo haya hecho otra persona o pestaña). Recargá la página.")
    if pago.estado != "C":
        raise HTTPException(409, "Solo se puede marcar como pagado un pago cerrado")

    hay_recibos = (await db.execute(
        select(func.count(Recibo.id)).where(Recibo.pago_id == pago_id)
    )).scalar_one()
    if not hay_recibos:
        try:
            await generar_todos_recibos(db, pago_id, pago=pago)
        except HTTPException as e:
            if e.status_code != 404:
                raise

    ahora = ahora_utc()
    await db.execute(
        update(Recibo)
        .where(Recibo.pago_id == pago_id, Recibo.estado != "emitido")
        .values(estado="emitido", emision_timestamp=ahora)
    )
    # Los archivos del banco quedan fijos con el CBU, el CUIT y el medio de cobro de hoy (H-020).
    await congelar_datos_de_cobro(db, pago_id)

    pago.estado = "P"
    await db.commit()
    await db.refresh(pago)
    totales = await recalcular_totales_pago(db, pago_id)
    return await _pago_con_conteos(db, pago, totales)


# ================================================
# GET /pagos/{pago_id}/pago_medico_actualizado
# ================================================
@router.get("/{pago_id}/pago_medico_actualizado", status_code=200)
async def obtener_pago_actualizado(
    pago_id: int,
    medico_id: Optional[int] = Query(
        None,
        description="ID (PK interna) del médico. Si se omite, refresca y devuelve todos.",
    ),
    db: AsyncSession = Depends(get_db),
):
    """
    Resumen de uno o todos los médicos del pago. Es de lectura: no guarda nada.

    - Pago abierto: calcula con los datos de hoy (los resúmenes se guardan al generar los
      recibos y al cerrar).
    - Pago cerrado o pagado: devuelve lo guardado al cerrarlo, sin recalcular; un pago cerrado
      no cambia aunque cambien los datos de afuera. Si no hay nada guardado, calcula sin guardar.
    Devuelve {medico_id: {info_medico, resumen, detalle}}.
    """
    pago = await db.get(Pago, pago_id)
    if not pago:
        raise HTTPException(404, "Pago no encontrado")

    if pago.estado != "A":
        stmt = select(PagoMedico).where(PagoMedico.pago_id == pago_id)
        if medico_id is not None:
            stmt = stmt.where(PagoMedico.medico_id == medico_id)
        guardados = (await db.execute(stmt)).scalars().all()
        if guardados or medico_id is None:
            return {pm.medico_id: pm.detalle_json for pm in guardados if pm.detalle_json}

    if medico_id is not None:
        return await refrescar_detalle_medico(db, pago_id, medico_id, pago=pago, guardar=False)

    resultado: dict = {}
    presentes = await _medicos_en_pago(db, pago_id)
    ctx = await _precargar_ctx(db, pago_id, pago, presentes, con_resumenes=False)
    for mid in sorted(presentes):
        resultado.update(await refrescar_detalle_medico(db, pago_id, mid, pago=pago, guardar=False, ctx=ctx))
    return resultado


# ================================================
# GET /pagos/{pago_id}/vista_previa — Vista previa del pago
# ================================================
@router.get("/{pago_id}/vista_previa", response_model=PagoVistaPreviaRead)
async def vista_previa_pago_endpoint(pago_id: int, db: AsyncSession = Depends(get_db)):
    """
    Vista previa resumida del pago con tres secciones:
    - liquidaciones: facturas con totales (bruto, débitos, créditos, reconocido, neto) + grand-total
    - deducciones: items en estado 'en_pago' (abierto) o 'aplicado' (cerrado) + grand-total
    - lotes: ajustes vinculados con totales de débito/crédito + grand-total
    """
    return await vista_previa_pago(db, pago_id)


# ================================================
# GET /pagos/{pago_id}/avisos — Lo que hay que mirar antes de cerrar
# ================================================
@router.get("/{pago_id}/avisos", response_model=AvisosPagoRead)
async def avisos_pago(pago_id: int, db: AsyncSession = Depends(get_db)):
    """
    Advertencias del pago que no frenan nada pero conviene resolver antes de cerrar:
    - ganancias_sin_cuit: socios a los que se les retiene Ganancias sin un CUIT válido (H-013).
    """
    pago = await db.get(Pago, pago_id)
    if not pago:
        raise HTTPException(404, "Pago no encontrado")
    return {"ganancias_sin_cuit": await socios_ganancias_sin_cuit(db, pago)}


# ================================================
# POST /pagos/{pago_id}/recibos/generar — Generar/actualizar recibos
# ================================================
@router.post("/{pago_id}/recibos/generar", response_model=List[ReciboRead], status_code=200)
async def generar_recibos_endpoint(
    pago_id: int,
    payload: Optional[GenerarRecibosPayload] = None,
    db: AsyncSession = Depends(get_db),
):
    """
    Genera o actualiza recibos copiando el detalle_json desde PagoMedico.
    Si se envía medico_ids en el body, solo procesa esos médicos; de lo contrario, todos.
    """
    pago = await db.get(Pago, pago_id)
    if not pago:
        raise HTTPException(404, "Pago no encontrado")
    await _exigir_recibos_sin_emitir(db, pago)

    medico_ids = payload.medico_ids if payload else None
    recibos = await generar_todos_recibos(db, pago_id, medico_ids=medico_ids, pago=pago)
    await db.commit()
    for r in recibos:
        await db.refresh(r)
    return recibos


# ================================================
# GET /pagos/{pago_id}/recibos — Listar recibos
# ================================================
async def _exigir_recibos_sin_emitir(db: AsyncSession, pago: Pago) -> None:
    """409 si el pago ya está pagado o tiene algún recibo emitido: desde ahí es inmutable."""
    emitidos = (await db.execute(
        select(func.count(Recibo.id)).where(Recibo.pago_id == pago.id, Recibo.estado.in_(["emitido", "pagado"]))
    )).scalar_one()
    if pago.estado == "P" or emitidos:
        raise HTTPException(
            409,
            "Este pago ya tiene recibos emitidos: sus recibos y sus montos no se pueden modificar.",
        )


@router.get("/{pago_id}/recibos", response_model=List[ReciboRead])
async def listar_recibos(
    pago_id: int,
    medico_id: Optional[int] = Query(None, description="Filtra por ID (PK) del médico"),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(Recibo).where(Recibo.pago_id == pago_id)
    if medico_id is not None:
        stmt = stmt.where(Recibo.medico_id == medico_id)
    stmt = stmt.order_by(Recibo.medico_id)
    rows = (await db.execute(stmt)).scalars().all()
    pago = await db.get(Pago, pago_id)
    viejos = await recibos_desactualizados(db, pago, rows) if pago else set()
    return [
        ReciboRead.model_validate(r).model_copy(update={"desactualizado": r.medico_id in viejos})
        for r in rows
    ]


# ================================================
# POST /pagos/{pago_id}/recibos/emitir_todos
# ================================================
@router.post("/{pago_id}/recibos/emitir_todos", response_model=List[ReciboRead])
async def emitir_todos_recibos(pago_id: int, db: AsyncSession = Depends(get_db)):
    """
    Ya no emite: los recibos se emiten sólo con POST /pagos/{id}/marcar_pagado, que los emite
    todos y deja el pago en P en el mismo paso. Emitirlos por separado dejaba recibos emitidos con
    el pago en C: ya no se podía reabrir y el pago seguía sin figurar como pagado.
    """
    raise HTTPException(
        409,
        "Los recibos se emiten al marcar el pago como pagado (POST /pagos/{id}/marcar_pagado).",
    )


# ================================================
# PATCH /pagos/{pago_id}/recibos/estado — Editar estado de recibos (bulk)
# ================================================
@router.patch("/{pago_id}/recibos/estado", response_model=List[ReciboRead])
async def editar_estado_recibos(
    pago_id: int,
    payload: EditarEstadoRecibosPayload,
    db: AsyncSession = Depends(get_db),
):
    """
    Cambia el estado de una lista de recibos entre en_revision y liquidado.
    «emitido» se rechaza: los recibos se emiten sólo con marcar_pagado (ver emitir_todos_recibos).
    Un recibo emitido no vuelve atrás ni se toca en un pago pagado.
    """
    if payload.estado == "emitido":
        raise HTTPException(
            409,
            "Los recibos se emiten al marcar el pago como pagado (POST /pagos/{id}/marcar_pagado).",
        )
    pago = await db.get(Pago, pago_id)
    if not pago:
        raise HTTPException(404, "Pago no encontrado")
    if pago.estado == "P":
        raise HTTPException(409, "El pago ya está pagado: sus recibos no se pueden modificar.")
    rows = (await db.execute(
        select(Recibo).where(
            Recibo.pago_id == pago_id,
            Recibo.id.in_(payload.recibo_ids),
        )
    )).scalars().all()

    if not rows:
        raise HTTPException(404, "No se encontraron recibos con los IDs indicados en este pago")
    if any(r.estado == "emitido" for r in rows):
        raise HTTPException(409, "Un recibo emitido no puede volver a otro estado.")

    for recibo in rows:
        recibo.estado = payload.estado

    await db.commit()
    for r in rows:
        await db.refresh(r)
    return rows


# ================================================
# DELETE /pagos/{pago_id}/recibos — Eliminar recibos (bulk)
# ================================================
@router.delete("/{pago_id}/recibos", status_code=200)
async def eliminar_recibos(
    pago_id: int,
    payload: EliminarRecibosPayload,
    db: AsyncSession = Depends(get_db),
):
    """
    Elimina una lista de recibos por ID.
    No se pueden eliminar recibos emitidos (un recibo emitido es un recibo pagado).
    """
    rows = (await db.execute(
        select(Recibo).where(
            Recibo.pago_id == pago_id,
            Recibo.id.in_(payload.recibo_ids),
        )
    )).scalars().all()

    if not rows:
        raise HTTPException(404, "No se encontraron recibos con los IDs indicados en este pago")

    pagados = [r.id for r in rows if r.estado in ("emitido", "pagado")]
    if pagados:
        raise HTTPException(
            409,
            detail={
                "reason": "recibos_pagados",
                "recibo_ids": pagados,
                "message": "No se pueden eliminar recibos emitidos.",
            },
        )

    eliminados = [r.id for r in rows]
    for recibo in rows:
        await db.delete(recibo)
    await db.commit()
    return {"eliminados": eliminados, "total": len(eliminados)}


# ================================================
# GET /pagos/{pago_id}/informe/{tipo} — Informe por tipo de pago
# ================================================
@router.get("/{pago_id}/informe/{tipo}", response_model=InformePagoRead)
async def informe_pago_endpoint(
    pago_id: int,
    tipo: TipoInforme,
    db: AsyncSession = Depends(get_db),
):
    """
    Socios del pago que van en cada archivo del banco, según su `medio_cobro`:
    - santander / santander_30:       transferencia a su CBU de Santander (la _30, CUIT que empieza con 30)
    - otros_bancos / otros_bancos_30: transferencia a su CBU de otro banco
    - cheques:                        cobran con cheque
    - observados:                     hay que transferirles y falta un CBU o un CUIT válido
    Solo con el pago cerrado y solo neto > 0. Cada socio sale en un único archivo.
    """
    return await informe_pago(db, pago_id, tipo)
