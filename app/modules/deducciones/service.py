import datetime
from collections import defaultdict
from contextvars import ContextVar
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import List, Optional

from fastapi import HTTPException
from sqlalchemy import and_, case, delete, false, func, not_, or_, select, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.orm.util import identity_key

from app.db.models import (
    Ajuste,
    Deduccion,
    DeduccionAplicacion,
    Conceptos,
    DetalleLiquidacion,
    Liquidacion,
    ListadoMedico,
    LoteAjuste,
    Pago,
    PagoMedico,
    RetencionGanancias,
    SocioDescuento,
)
from app.modules.deducciones.schemas import (
    ConteoEstado,
    DeduccionCobroItem,
    DeduccionCreate,
    DeduccionHistorialItem,
    DeduccionHistorialPage,
    DeduccionItemEliminarResponse,
    DeduccionPorPagoResponse,
    DeduccionRead,
    DeduccionesAplicadasResponse,
    DeshacerConceptosResponse,
    TopDeudorItem,
)

from app.modules.deducciones.helpers import (
    _advance_month,
    _base_bruto_por_medico_en_pago,
    _base_retenciones_por_medico_en_pago,
    _calc_monto,
    _ded_to_historial,
    _disponible_por_medico_en_pago,
    _enrich_deduccion,
    _es_vencida,
    _floor2,
    _get_open_pago,
    _medicos_en_pago,
    _medicos_para_descuento,
    _nro_colegio_map_de_deducciones,
    _pagadores_de_descuento,
    base_neta_del_descuento,
    importe_efectivo,
    _importes_propios_de_descuento,
    enrich_many,
    NRO_COLEGIO_CONTRIB_GASTOS,
    NRO_COLEGIO_CONTRIB_HONORARIOS,
    NRO_COLEGIO_INGRESOS_BRUTOS,
    NRO_COLEGIO_SALDO_DEUDOR,
    ordenar_deducciones_por_prioridad,
)
from app.modules.arrastres.queries import concepto_arrastre_id
from app.modules.retenciones.service import recalcular_retencion_ganancias
from app.services.compensacion_update import enrolar_cuotas_del_mes


TWOPLACES = Decimal("0.01")


# =============================================================================
# Auto-enrolamiento de deducciones pendientes (manual + automático)
# =============================================================================
async def auto_enrolar_pendientes(db: AsyncSession, pago: Pago) -> dict:
    """
    Sincroniza el enrolamiento de deducciones pendientes según los médicos que
    participan en el pago (tienen detalles en liquidaciones del pago).

    - Enrola (pendiente → en_pago): paga_por_caja=False, period <= pago,
      medico_id o pagador_medico_id está en el pago. No toca generado_en_pago_id.
    - Desenrola (en_pago → pendiente): generado_en_pago_id IS NULL,
      paga_por_caja=False, ni medico_id ni pagador_medico_id está en el pago.
    """
    medicos_en_pago: set[int] = await _medicos_en_pago(db, pago.id)

    # El saldo arrastrado (9900) no es una deducción del pago: se resta del reconocido como un
    # débito (ver app/modules/arrastres/queries.py). Nunca se enrola; si alguna quedó en_pago
    # de antes, vuelve a pendiente.
    arrastre_id = await concepto_arrastre_id(db)
    if arrastre_id is not None:
        await db.execute(
            update(Deduccion)
            .where(Deduccion.descuento_id == arrastre_id, Deduccion.estado == "en_pago")
            .values(estado="pendiente", generado_en_pago_id=None)
        )
    no_es_arrastre = (
        Deduccion.descuento_id.is_(None) if arrastre_id is None
        else or_(Deduccion.descuento_id.is_(None), Deduccion.descuento_id != arrastre_id)
    )

    # Desenrolar auto-enroladas cuyo médico/pagador ya no participa en el pago
    if medicos_en_pago:
        filtro_desenrolar = and_(
            Deduccion.estado == "en_pago",
            Deduccion.paga_por_caja == False,
            Deduccion.generado_en_pago_id.is_(None),
            ~Deduccion.medico_id.in_(medicos_en_pago),
            or_(
                Deduccion.pagador_medico_id.is_(None),
                ~Deduccion.pagador_medico_id.in_(medicos_en_pago),
            ),
        )
    else:
        # Sin médicos en el pago → desenrolar todas las auto-enroladas
        filtro_desenrolar = and_(
            Deduccion.estado == "en_pago",
            Deduccion.paga_por_caja == False,
            Deduccion.generado_en_pago_id.is_(None),
        )
    await db.execute(update(Deduccion).where(filtro_desenrolar).values(estado="pendiente"))

    if not medicos_en_pago:
        return {"cantidad": 0, "ids": []}

    # Enrolar pendientes cuyo médico o pagador está en el pago
    ids: list[int] = list(
        (await db.execute(
            select(Deduccion.id).where(
                and_(
                    Deduccion.paga_por_caja == False,
                    Deduccion.estado == "pendiente",
                    no_es_arrastre,
                    or_(
                        Deduccion.anio_aplicar < pago.anio,
                        and_(
                            Deduccion.anio_aplicar == pago.anio,
                            Deduccion.mes_aplicar <= pago.mes,
                        ),
                    ),
                    or_(
                        Deduccion.medico_id.in_(medicos_en_pago),
                        Deduccion.pagador_medico_id.in_(medicos_en_pago),
                    ),
                )
            )
        )).scalars().all()
    )
    if ids:
        await db.execute(
            update(Deduccion)
            .where(Deduccion.id.in_(ids))
            .values(estado="en_pago")
        )
    return {"cantidad": len(ids), "ids": ids}


# =============================================================================
# Refrescar deducciones del pago abierto
# =============================================================================

def _es_porcentual_del_pago(pago: Pago):
    """Porcentual automático que nació en este pago (ver ya_existen en
    _auto_generar_deducciones_porcentuales). Las de pagos anteriores que quedaron pendientes
    ya tienen su monto, calculado sobre la producción de aquel pago."""
    return and_(
        Deduccion.origen == "automatico",
        Deduccion.porcentaje_aplicado > 0,
        or_(
            Deduccion.generado_en_pago_id == pago.id,
            Deduccion.cuota_nro == pago.id,
            # Anteriores a la regla de una por pago (cuota_nro 0, una por mes).
            and_(
                Deduccion.cuota_nro == 0,
                Deduccion.mes_aplicar == pago.mes,
                Deduccion.anio_aplicar == pago.anio,
            ),
        ),
    )


async def recalcular_automaticas_porcentuales(db: AsyncSession, pago_id: int) -> dict:
    """
    Recalcula calculado_total de las deducciones automáticas en_pago que usan porcentaje y
    nacieron en este pago. Una porcentual pendiente de un pago anterior no se toca: ya tiene
    su monto (el de aquel pago) y recalcularla con la base de este la cobraba dos veces (N15).
    La base es siempre el NETO del médico, como el sistema anterior (ver base_neta_del_descuento):
      - NRO_COLEGIO_CONTRIB_HONORARIOS → honorarios + créditos − débitos
      - NRO_COLEGIO_CONTRIB_GASTOS     → gastos + créditos − débitos
      - resto (Ley 25413, D.G.R., Juzgado…) → honorarios + gastos netos (con adelantos)
    La que da $0 (el socio no tiene base en este pago) se borra: si no, quedaba pendiente y en
    el pago siguiente se cobraba junto con la nueva. Vuelve a crearse si la base aparece.
    Devuelve {"cantidad": int, "ids": list[int], "eliminadas": int} con las deducciones cuyo
    calculado_total cambió y las que se borraron por quedar en $0.
    """
    pago = await db.get(Pago, pago_id)
    if not pago:
        return {"cantidad": 0, "ids": [], "eliminadas": 0}

    deds_auto = (await db.execute(
        select(Deduccion).where(
            Deduccion.estado == "en_pago",
            _es_porcentual_del_pago(pago),
        )
    )).scalars().all()

    if not deds_auto:
        return {"cantidad": 0, "ids": [], "eliminadas": 0}

    desc_ids = list({d.descuento_id for d in deds_auto if d.descuento_id})
    desc_rows = (await db.execute(
        select(Conceptos).where(Conceptos.id.in_(desc_ids))
    )).scalars().all()
    desc_map = {d.id: d for d in desc_rows}

    ret_map = await _base_retenciones_por_medico_en_pago(db, pago_id)

    # Porcentaje propio vigente de cada socio (Juzgado…): si lo cambiaron con el pago abierto, la
    # deducción de este pago lo toma (el porcentaje_aplicado es sólo la foto de cuando se generó).
    propios = {
        (int(m), int(d)): Decimal(str(p))
        for m, d, p in (await db.execute(
            select(SocioDescuento.medico_id, SocioDescuento.descuento_id, SocioDescuento.porcentaje_propio).where(
                SocioDescuento.descuento_id.in_(desc_ids),
                SocioDescuento.fecha_baja.is_(None),
                SocioDescuento.porcentaje_propio > 0,
            )
        )).all()
    }

    ids_recalculadas: list[int] = []
    eliminadas = 0
    for ded in deds_auto:
        if not ded.descuento_id:
            continue
        desc = desc_map.get(ded.descuento_id)
        if not desc:
            continue
        propio = propios.get((ded.medico_id, ded.descuento_id))
        if propio is not None and ded.porcentaje_aplicado != propio:
            ded.porcentaje_aplicado = propio
        base = base_neta_del_descuento(int(desc.nro_colegio or 0), ret_map.get(ded.medico_id))

        # Medio centavo hacia arriba, como el sistema anterior al guardar el importe (el redondeo por
        # defecto de Decimal, mitad al par, daba un centavo menos: 2.231.205,55 x 30 % = 669.361,665).
        nuevo = (base * ded.porcentaje_aplicado / Decimal(100)).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
        if nuevo <= 0 and ded.generado_en_pago_id == pago_id and not ded.monto_aplicado:
            await db.delete(ded)
            eliminadas += 1
            continue
        if nuevo != ded.calculado_total:
            ded.calculado_total = nuevo
            ids_recalculadas.append(ded.id)

    return {"cantidad": len(ids_recalculadas), "ids": ids_recalculadas, "eliminadas": eliminadas}


async def _auto_generar_deducciones_porcentuales(db: AsyncSession, pago: Pago) -> dict:
    """
    Crea deducciones automáticas para descuentos con porcentaje > 0 que no tengan
    una deduccion activa en el período del pago.

    - aplica_a_todos=True : genera para todos los médicos con bruto > 0 en el pago (o neto > 0 por créditos sin factura)
      (misma lógica que bulk_generar_descuento).
    - aplica_a_todos=False: genera solo para los médicos en socio_descuento.
    - Porcentaje propio del socio (socio_descuento.porcentaje_propio, p. ej. Juzgado): reemplaza al
      del concepto para ese socio, y el concepto entra aunque su porcentaje sea 0.

    En los dos casos, sólo a quien tiene producción en este pago: un socio asignado que no
    produjo quedaba con un porcentual en $0 pendiente que se cobraba en el pago siguiente (N15).

    Se crean con calculado_total=0 como placeholder;
    recalcular_automaticas_porcentuales las actualiza con el bruto real.
    """
    # Conceptos con porcentaje propio en alguna asignación activa (Juzgado: su porcentaje es 0 y
    # cada socio tiene el suyo) entran igual que los de porcentaje general.
    con_propio = select(SocioDescuento.descuento_id).where(
        SocioDescuento.fecha_baja.is_(None), SocioDescuento.porcentaje_propio > 0
    )
    desc_rows = (await db.execute(
        select(Conceptos).where(or_(Conceptos.porcentaje > 0, Conceptos.id.in_(con_propio)))
    )).scalars().all()

    if not desc_rows:
        return {"cantidad": 0, "ids": []}

    bruto_map = await _base_bruto_por_medico_en_pago(db, pago.id)
    con_produccion = {mid for mid, bruto in bruto_map.items() if bruto > 0}
    # Como en el sistema anterior, un crédito sin factura (un adelanto sin prestación) también es base de las
    # contribuciones: el socio cuyo único ingreso en el pago es ese crédito las paga. Si lo neto (producción +
    # créditos − débitos) no es positivo no hay base, y no se genera nada (N15).
    con_produccion |= {mid for mid, base in (await _base_retenciones_por_medico_en_pago(db, pago.id)).items() if base["importe"] > 0}

    creados: list[Deduccion] = []

    for desc in desc_rows:
        if getattr(desc, "aplica_a_todos", False):
            # Todos los médicos con bruto > 0 en este pago, paga_por_caja=False
            med_tuples: list[tuple[int, bool]] = [(mid, False) for mid in sorted(con_produccion)]
        else:
            med_tuples = [
                (mid, caja) for mid, caja in await _medicos_para_descuento(db, desc.id)
                if mid in con_produccion
            ]

        if not med_tuples:
            continue

        # Porcentaje de cada socio: el propio si lo tiene, si no el del concepto. Quien queda sin
        # porcentaje (concepto en 0 y sin propio, o con monto propio fijo) no lleva porcentual.
        propios = {} if getattr(desc, "aplica_a_todos", False) else await _importes_propios_de_descuento(db, desc.id)
        porc_de = {mid: importe_efectivo(desc, *propios.get(mid, (None, None)))[1] for mid, _ in med_tuples}
        med_tuples = [(mid, caja) for mid, caja in med_tuples if porc_de[mid] > 0]
        if not med_tuples:
            continue

        med_ids = [m for m, _ in med_tuples]
        pagadores = {} if getattr(desc, "aplica_a_todos", False) else await _pagadores_de_descuento(db, desc.id)

        # Los porcentuales se descuentan en CADA pago (un segundo pago del mes, por ejemplo uno
        # que lleva solo un adelanto, también paga sus contribuciones). Ya existe la de este pago
        # si está marcada con su id, esté como esté: si el operador la quitó (cancelada o
        # eliminada) no vuelve a aparecer en este pago.
        ya_existen: set[int] = set(
            (await db.execute(
                select(Deduccion.medico_id).where(
                    Deduccion.descuento_id == desc.id,
                    Deduccion.medico_id.in_(med_ids),
                    or_(
                        and_(Deduccion.origen == "automatico", Deduccion.cuota_nro == pago.id),
                        Deduccion.generado_en_pago_id == pago.id,
                        # Anteriores a esta regla (cuota_nro 0, una por mes) y todavía sin cerrar.
                        and_(
                            Deduccion.cuota_nro == 0,
                            Deduccion.mes_aplicar == pago.mes,
                            Deduccion.anio_aplicar == pago.anio,
                            Deduccion.estado.in_(["pendiente", "en_pago", "cancelado"]),
                        ),
                    ),
                )
            )).scalars().all()
        )

        for mid, paga_caja in med_tuples:
            if mid in ya_existen:
                continue
            ded = Deduccion(
                medico_id=mid,
                descuento_id=desc.id,
                calculado_total=Decimal("0.00"),
                porcentaje_aplicado=porc_de[mid],
                monto_aplicado=Decimal("0.00"),
                origen="automatico",
                paga_por_caja=paga_caja,
                pagador_medico_id=pagadores.get(mid),
                estado="pendiente" if paga_caja else "en_pago",
                # Id del pago: marca de a qué pago pertenece (ver ya_existen) y mantiene única la
                # clave (médico, concepto, mes, año, cuota, estado) cuando hay dos pagos en un mes.
                cuota_nro=pago.id,
                mes_aplicar=pago.mes,
                anio_aplicar=pago.anio,
                generado_en_pago_id=None if paga_caja else pago.id,
            )
            db.add(ded)
            creados.append(ded)

    if creados:
        await db.flush()

    return {"cantidad": len(creados), "ids": [d.id for d in creados]}


async def _actualizar_columna_por_id(
    db: AsyncSession,
    columna: str,
    valores: dict[int, Decimal],
    sumar: bool = False,
    lote: int = 500,
) -> None:
    """
    Una columna de Deduccion con un valor distinto por fila, en UN update por tanda (CASE) en vez de uno por
    deducción. Con `sumar=True` el valor se suma al actual. Un update del ORM con la sincronización por defecto
    compara su criterio contra TODOS los objetos de la sesión; hecho una vez por deducción, el cierre de un pago
    con miles de deducciones tardaba la mitad del tiempo en eso. Acá no se sincroniza y los objetos que ya están
    cargados se actualizan en memoria con el mismo valor que quedó en la base.
    """
    if not valores:
        return
    col = getattr(Deduccion, columna)
    ids = list(valores)
    for i in range(0, len(ids), lote):
        trozo = ids[i:i + lote]
        por_fila = case({k: valores[k] for k in trozo}, value=Deduccion.id, else_=0)
        await db.execute(
            update(Deduccion)
            .where(Deduccion.id.in_(trozo))
            .values({columna: (col + por_fila) if sumar else por_fila})
            .execution_options(synchronize_session=False)
        )
    mapa = db.sync_session.identity_map
    for ded_id, valor in valores.items():
        obj = mapa.get(identity_key(Deduccion, ded_id))
        if obj is None or columna not in obj.__dict__:
            continue
        set_committed_value(obj, columna, (obj.__dict__[columna] + valor) if sumar else valor)


async def _recalcular_montos_aplicados_en_pago(db: AsyncSession, pago_id: int) -> None:
    """
    Recalcula monto_aplicado_preview de todas las deducciones en_pago del pago
    usando el orden del sistema anterior por pagador, sin cambiar estado ni crear
    registros DeduccionAplicacion. Es la función de 'preview': muestra cuánto
    se descontaría a cada médico con el disponible actual si se cerrara ahora.

    monto_aplicado_preview es descartable y se resetea en cada corrida.
    monto_aplicado (sin sufijo) NUNCA se toca acá — es el ledger real de lo
    ya cobrado (via DeduccionAplicacion), y aplicar_deducciones_al_cierre lo
    usa como base para saber cuánto falta cobrar. Mezclarlos hacía que el
    cierre contara la preview como si ya fuera plata cobrada (ver diagnóstico
    C2: una deducción podía quedar 'aplicado' habiendo cobrado solo una
    fracción de calculado_total).
    """
    # Resetear solo la preview — monto_aplicado (ledger real) queda intacto.
    await db.execute(
        update(Deduccion)
        .where(
            Deduccion.estado == "en_pago",
        )
        .values(monto_aplicado_preview=Decimal("0.00"))
    )
    await db.flush()

    # populate_existing=True fuerza recargar desde DB, ignorando el identity map
    # (necesario cuando recalcular_automaticas_porcentuales acaba de actualizar
    # calculado_total via bulk UPDATE — los objetos en memoria pueden estar stale)
    deds = (await db.execute(
        select(Deduccion)
        .where(
            Deduccion.estado == "en_pago",
        )
        .execution_options(populate_existing=True)
    )).scalars().all()

    if not deds:
        return

    disponible_map = await _disponible_por_medico_en_pago(db, pago_id)
    nro_colegio_map = await _nro_colegio_map_de_deducciones(db, deds)

    by_pagador: dict[int, list[Deduccion]] = defaultdict(list)
    for ded in deds:
        pagador = ded.pagador_medico_id if ded.pagador_medico_id is not None else ded.medico_id
        by_pagador[pagador].append(ded)

    previews: dict[int, Decimal] = {}
    for pagador_id, pagador_deds in by_pagador.items():
        disponible = disponible_map.get(pagador_id, Decimal("0"))
        if disponible <= Decimal("0"):
            continue

        # Mismo criterio que usa el cierre real — ver ordenar_deducciones_por_prioridad (M2, M7).
        ordered_deds = ordenar_deducciones_por_prioridad(pagador_deds, nro_colegio_map)

        restante = disponible

        for ded in ordered_deds:
            saldo = ded.calculado_total - ded.monto_aplicado
            if saldo <= Decimal("0") or restante <= Decimal("0"):
                continue
            tomar = min(saldo, restante)
            restante -= tomar
            previews[ded.id] = tomar

    await _actualizar_columna_por_id(db, "monto_aplicado_preview", previews)


async def generar_y_recalcular_porcentuales(db: AsyncSession, pago_id: int) -> dict:
    """
    Agrupa la auto-generación + recálculo de deducciones porcentuales automáticas.

    Debe llamarse cuando el bruto del pago cambia, específicamente:
      - Se crea o elimina una Liquidacion (factura)
      - Un LoteAjuste transiciona a estado 'L' (entra al pago) o vuelve a 'C' (sale del pago)

    No hace commit — el caller es responsable de hacerlo.
    No se llama al crear el pago (en ese momento no hay bruto aún).
    """
    pago = await db.get(Pago, pago_id)
    if not pago or pago.estado != "A":
        return {"generadas": 0, "recalculadas": 0}

    # Flush explícito para que los DetalleLiquidacion recién escritos
    # sean visibles al calcular el bruto en recalcular_automaticas_porcentuales.
    await db.flush()

    # Las cuotas de compensaciones cuyo mes llegó entran antes: hacen participar al socio.
    await enrolar_cuotas_del_mes(db, pago)

    # Las cuotas y deudas pendientes de los médicos que participan entran al pago
    # solas; antes sólo lo hacía el botón «Refrescar», que no existía en la pantalla.
    await auto_enrolar_pendientes(db, pago)
    await db.flush()

    generadas = await _auto_generar_deducciones_porcentuales(db, pago)

    # Flush explícito para que las Deduccion recién creadas con calculado_total=0
    # sean visibles en la query de recalcular_automaticas_porcentuales.
    await db.flush()

    recalculadas = await recalcular_automaticas_porcentuales(db, pago_id)

    # Ganancias no es un porcentaje: tiene escala y se acumula en el mes (crea, ajusta o quita
    # la deducción de cada socio alcanzado y deja la cuenta en retencion_ganancias).
    ganancias = await recalcular_retencion_ganancias(db, pago)

    # Flush para que los calculado_total recién actualizados sean visibles
    # al recalcular el preview de monto_aplicado.
    await db.flush()

    await _recalcular_montos_aplicados_en_pago(db, pago_id)
    pago.deducciones_dirty = False

    return {
        "generadas": generadas["cantidad"],
        "generadas_ids": generadas["ids"],
        "recalculadas": recalculadas["cantidad"],
        "recalculadas_ids": recalculadas["ids"],
        "eliminadas_en_cero": recalculadas["eliminadas"],
        "retenciones_ganancias": ganancias,
    }


async def _actualizar_pago_abierto(db: AsyncSession, pago: Pago, enrolar: bool = True) -> None:
    """
    Pone al día el pago abierto después de tocar una deducción a mano (alta, estado, monto,
    caja o baja): enrola o saca las pendientes según quién participa y rehace el orden de
    cobro. Antes quedaba marcado como «sucio» hasta que alguien apretaba «Refrescar», que se
    sacó de la pantalla.

    No recalcula las porcentuales: pisaría el monto que el operador acaba de corregir. Eso
    lo hace generar_y_recalcular_porcentuales cuando cambia la producción del pago.
    Con enrolar=False sólo rehace el orden de cobro (al quitar una del pago, para que no
    vuelva a entrar en el acto).
    """
    await db.flush()
    if enrolar:
        await auto_enrolar_pendientes(db, pago)
        await db.flush()
    await _recalcular_montos_aplicados_en_pago(db, pago.id)
    pago.deducciones_dirty = False


async def refrescar_deducciones_pago(db: AsyncSession, pago: Pago) -> dict:
    """
    Refresco manual del pago abierto. Orquesta en orden:
    1. Auto-enrola deducciones manuales pendientes cuyo período <= pago.
    2. Recalcula monto_aplicado (preview, con el orden del sistema anterior) para todas las en_pago.
    3. Resetea deducciones_dirty = False.

    Nota: la generación + recálculo de porcentuales automáticas NO se ejecuta aquí;
    se dispara directamente al crear/eliminar una factura o al mover un lote a/desde
    liquidacion, vía generar_y_recalcular_porcentuales().
    """
    enroladas = await auto_enrolar_pendientes(db, pago)
    await _recalcular_montos_aplicados_en_pago(db, pago.id)
    pago.deducciones_dirty = False
    await db.commit()

    return {
        "pago_id": pago.id,
        "manuales_enroladas": enroladas["cantidad"],
        "manuales_enroladas_ids": enroladas["ids"],
    }


# =============================================================================
# Saldo deudor: lo que un médico debe cuando sus débitos superan lo que cobra
# =============================================================================

async def _concepto_saldo_deudor(db: AsyncSession) -> Optional[Conceptos]:
    return await db.scalar(
        select(Conceptos).where(Conceptos.nro_colegio == NRO_COLEGIO_SALDO_DEUDOR)
    )


async def quitar_saldos_deudores_del_pago(db: AsyncSession, pago_id: int) -> int:
    """
    Borra las deudas que generó el cierre de este pago (al reabrirlo o eliminarlo).

    La deuda se reconoce por su concepto y por `cuota_nro` = id del pago de origen. Si
    alguna ya se descontó (total o parcialmente) en otro pago, no se puede deshacer en
    silencio: 409. Las que el Colegio canceló o eliminó a mano no se tocan.
    Sin commit: lo hace el llamador.
    """
    concepto = await _concepto_saldo_deudor(db)
    if concepto is None:
        return 0
    consumida = (await db.execute(
        select(Deduccion.id).where(
            Deduccion.descuento_id == concepto.id,
            Deduccion.cuota_nro == pago_id,
            or_(Deduccion.estado == "aplicado", Deduccion.monto_aplicado > 0),
        ).limit(1)
    )).first()
    if consumida:
        raise HTTPException(
            409,
            "La deuda de algún médico generada por este pago ya se descontó en otro pago: "
            "no se puede reabrir ni eliminar.",
        )
    res = await db.execute(
        delete(Deduccion).where(
            Deduccion.descuento_id == concepto.id,
            Deduccion.cuota_nro == pago_id,
            Deduccion.estado.in_(["pendiente", "en_pago"]),
        )
    )
    await db.flush()
    return res.rowcount or 0


async def crear_saldos_deudores(db: AsyncSession, pago: Pago) -> dict:
    """
    Al cerrar el pago: por cada médico cuyo reconocido (bruto - débitos + créditos - saldo
    arrastrado) es negativo, deja la diferencia como deuda pendiente. Como el reconocido ya
    descuenta el arrastre que venía (que el cierre consumió), la deuda nueva es el total que
    falta, no una suma aparte: igual que el sistema anterior. Entra sola al próximo pago
    donde ese médico participe y se resta del reconocido como un débito (no se cobra al final).
    Idempotente: antes quita lo que este mismo pago hubiera creado. Sin commit.
    """
    concepto = await _concepto_saldo_deudor(db)
    if concepto is None:
        raise HTTPException(
            409,
            f"Falta el concepto «Saldo deudor de débitos» (nro. {NRO_COLEGIO_SALDO_DEUDOR}) en el "
            "catálogo de conceptos. Sin él, la deuda de los médicos que cobran menos de lo que "
            "deben se perdería al cerrar. Aplicá la migración saldodeu01 y volvé a cerrar.",
        )
    await quitar_saldos_deudores_del_pago(db, pago.id)

    # Sólo quien sigue en el pago: un resumen viejo de alguien que salió daba una deuda falsa (N16).
    presentes = await _medicos_en_pago(db, pago.id)
    filas = [
        (medico_id, reconocido) for medico_id, reconocido in (await db.execute(
            select(PagoMedico.medico_id, PagoMedico.reconocido).where(
                PagoMedico.pago_id == pago.id, PagoMedico.reconocido < 0
            )
        )).all()
        if medico_id in presentes
    ]
    total = Decimal("0")
    for medico_id, reconocido in filas:
        monto = (-Decimal(reconocido)).quantize(TWOPLACES)
        total += monto
        db.add(Deduccion(
            medico_id=medico_id,
            descuento_id=concepto.id,
            origen="manual",
            estado="pendiente",
            calculado_total=monto,
            monto_total=monto,
            monto_cuota=monto,
            cuotas_total=1,
            cuota_nro=pago.id,
            mes_aplicar=pago.mes,
            anio_aplicar=pago.anio,
            paga_por_caja=False,
        ))
    await db.flush()
    return {"medicos": len(filas), "monto_total": str(total.quantize(TWOPLACES))}


# =============================================================================
# Creación de deducciones manuales (cuotas)
# =============================================================================

async def crear_programa(db: AsyncSession, payload: DeduccionCreate) -> List[DeduccionRead]:
    n = len(payload.cuotas)
    monto_total = Decimal(str(payload.monto_total))
    cuota_base = _floor2(monto_total / Decimal(n))
    resto = monto_total - cuota_base * n

    open_pago = await _get_open_pago(db)

    cuotificado = n > 1
    mes, anio = payload.mes_inicio, payload.anio_inicio

    creados: list[Deduccion] = []

    for i in range(1, n + 1):
        cuota_cfg = payload.cuotas[i - 1]
        paga_caja = cuota_cfg.paga_por_caja

        monto_cuota = cuota_base + (resto if i == n else Decimal("0"))
        monto_cuota = monto_cuota.quantize(TWOPLACES)

        # Enrolar en pago abierto si el período aplica y la cuota no paga por caja
        if (
            not paga_caja
            and open_pago
            and (anio < open_pago.anio or (anio == open_pago.anio and mes <= open_pago.mes))
        ):
            estado = "en_pago"
        else:
            estado = "pendiente"

        ded = Deduccion(
            medico_id=payload.medico_id,
            descuento_id=payload.descuento_id,
            origen="manual",
            estado=estado,
            paga_por_caja=paga_caja,
            monto_total=monto_total,
            monto_cuota=monto_cuota,
            calculado_total=monto_cuota,
            monto_aplicado=Decimal("0.00"),
            cuotas_total=n,
            cuota_nro=i,
            cuotificado=cuotificado,
            mes_aplicar=mes,
            anio_aplicar=anio,
            pagador_medico_id=payload.pagador_medico_id,
            # Entra como las cuotas que se enrolan solas, sin marca de pago: así el enrolamiento
            # la devuelve a pendiente si el médico no participa del pago, y «Deshacer» del
            # concepto no la borra como si la hubiera generado el pago.
            generado_en_pago_id=None,
        )
        db.add(ded)
        creados.append(ded)

        if i < n:
            mes, anio = _advance_month(mes, anio)

    await db.flush()

    # Si alguna entró al pago abierto, se saca la de quien no participa y se rehace el orden de cobro.
    if open_pago and any(d.estado == "en_pago" for d in creados):
        await _actualizar_pago_abierto(db, open_pago)

    await db.commit()
    for d in creados:
        await db.refresh(d)

    return await enrich_many(db, creados)


# =============================================================================
# Historial unificado
# =============================================================================

def _condicion_vencida():
    """SQL equivalente a `_es_vencida` para una deducción manual pendiente: período anterior al mes en curso."""
    hoy = datetime.date.today()
    return and_(
        Deduccion.origen == "manual",
        Deduccion.estado == "pendiente",
        Deduccion.mes_aplicar.is_not(None),
        Deduccion.anio_aplicar.is_not(None),
        Deduccion.anio_aplicar * 12 + Deduccion.mes_aplicar < hoy.year * 12 + hoy.month,
    )


def _condicion_estado(estado: Optional[str]):
    """Estados separados por coma: «pendiente,vencida». «pendiente» deja afuera las vencidas, como siempre."""
    if not estado:
        return None
    vencida = _condicion_vencida()
    partes = []
    for e in (x.strip() for x in estado.split(",")):
        if not e:
            continue
        if e == "con_cobros":
            # «Pagadas»: todo lo que ya tiene algo cobrado, entera o en parte (una cuota de 10.000 con 8.000 cobrados sigue «pendiente» pero está pagada en parte)
            partes.append(and_(Deduccion.estado.in_(("pendiente", "en_pago", "aplicado")), Deduccion.monto_aplicado > 0))
        elif e == "vencida":
            partes.append(vencida)
        elif e == "pendiente":
            partes.append(and_(Deduccion.estado == "pendiente", not_(vencida)))
        else:
            partes.append(Deduccion.estado == e)
    return or_(*partes) if partes else None


async def _filtros_historial(
    db: AsyncSession,
    *,
    medico_id: Optional[int] = None,
    descuento_id: Optional[int] = None,
    estado: Optional[str] = None,
    origen: Optional[str] = None,
    paga_por_caja: Optional[bool] = None,
    mes_desde: Optional[int] = None,
    anio_desde: Optional[int] = None,
    mes_hasta: Optional[int] = None,
    anio_hasta: Optional[int] = None,
    solo_en_pago: bool = False,
) -> list:
    """Condiciones SQL del listado. Todo se filtra en la base: antes se traían todas las
    deducciones a memoria y se filtraban y paginaban en Python (148 mil filas por pedido)."""
    filtros = [Deduccion.estado != "eliminado"]
    if medico_id is not None:
        filtros.append(Deduccion.medico_id == medico_id)
    if descuento_id is not None:
        filtros.append(Deduccion.descuento_id == descuento_id)
    if origen:
        filtros.append(Deduccion.origen == origen)
    if paga_por_caja is not None:
        filtros.append(Deduccion.paga_por_caja == paga_por_caja)

    periodo = Deduccion.anio_aplicar * 12 + Deduccion.mes_aplicar
    if anio_desde and mes_desde:
        filtros += [Deduccion.mes_aplicar.is_not(None), Deduccion.anio_aplicar.is_not(None),
                    periodo >= anio_desde * 12 + mes_desde]
    if anio_hasta and mes_hasta:
        filtros += [Deduccion.mes_aplicar.is_not(None), Deduccion.anio_aplicar.is_not(None),
                    periodo <= anio_hasta * 12 + mes_hasta]

    if solo_en_pago:
        pago = await _get_open_pago(db)
        if pago:
            ids = await _medicos_en_pago(db, pago.id)
            filtros.append(
                or_(Deduccion.medico_id.in_(ids), Deduccion.pagador_medico_id.in_(ids)) if ids else false()
            )

    cond_estado = _condicion_estado(estado)
    if cond_estado is not None:
        filtros.append(cond_estado)
    return filtros


def _a_item_historial(
    ded: Deduccion, desc_nombre: str, med_nombre: str, fecha_aplicacion: Optional[datetime.datetime] = None,
    nro_socio: Optional[int] = None,
) -> DeduccionHistorialItem:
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
        medico_nombre=med_nombre or "",
        nro_socio=nro_socio,
        descuento_id=ded.descuento_id,
        descuento_nombre=desc_nombre or "",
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
        fecha_aplicacion=fecha_aplicacion,
    )


def _monto_visible():
    """Lo que el panel muestra y suma de cada deducción: el SALDO si todavía se debe (pendiente o en pago:
    una cuota de 10.000 con 8.000 cobrados debe 2.000), el importe de la cuota si ya no se debe nada.
    Es la misma cuenta del sistema anterior (`deducciones.adeudado` = saldo de la cuota)."""
    return case(
        (Deduccion.estado.in_(("pendiente", "en_pago")), Deduccion.calculado_total - Deduccion.monto_aplicado),
        else_=Deduccion.calculado_total,
    )


def _solo_aplicadas(estado: Optional[str]) -> bool:
    return bool(estado) and {e.strip() for e in estado.split(",") if e.strip()} in ({"aplicado"}, {"con_cobros"})


def _solo_con_cobros(estado: Optional[str]) -> bool:
    return bool(estado) and {e.strip() for e in estado.split(",") if e.strip()} == {"con_cobros"}


def _select_historial(por_aplicacion: bool = False):
    """Del más reciente al más antiguo: por fecha de creación y, en las aplicadas, por fecha de aplicación.
    A igual fecha (el histórico migrado comparte día), por período y, al final, por id."""
    # La última vez que se descontó (en un pago) o se cobró (en caja): una cuota puede aplicarse en partes.
    # La última vez que se descontó o se cobró. En los cobros del historial del sistema anterior (pago «Cobros históricos…») la fecha es la del
    # último cobro del legacy (c18_historial_pagado.py la corrigió; antes era la de la migración).
    fecha_aplicacion = (
        select(func.max(DeduccionAplicacion.created_at))
        .where(DeduccionAplicacion.deduccion_id == Deduccion.id)
        .correlate(Deduccion)
        .scalar_subquery()
    )
    stmt = (
        select(
            Deduccion,
            Conceptos.nombre.label("desc_nombre"),
            ListadoMedico.NOMBRE.label("med_nombre"),
            fecha_aplicacion.label("fecha_aplicacion"),
            ListadoMedico.NRO_SOCIO.label("nro_socio"),
        )
        .outerjoin(Conceptos, Conceptos.id == Deduccion.descuento_id)
        .join(ListadoMedico, ListadoMedico.ID == Deduccion.medico_id)
    )
    principal = fecha_aplicacion.desc() if por_aplicacion else Deduccion.created_at.desc()
    return stmt.order_by(
        principal,
        Deduccion.anio_aplicar.desc(),
        Deduccion.mes_aplicar.desc(),
        Deduccion.id.desc(),
    )


async def fetch_deducciones_item(
    db: AsyncSession,
    medico_id: Optional[int] = None,
    descuento_id: Optional[int] = None,
    estado: Optional[str] = None,
    origen: Optional[str] = None,
    paga_por_caja: Optional[bool] = None,
    mes_desde: Optional[int] = None,
    anio_desde: Optional[int] = None,
    mes_hasta: Optional[int] = None,
    anio_hasta: Optional[int] = None,
    solo_en_pago: bool = False,
) -> list[DeduccionHistorialItem]:
    filtros = await _filtros_historial(
        db, medico_id=medico_id, descuento_id=descuento_id, estado=estado, origen=origen,
        paga_por_caja=paga_por_caja, mes_desde=mes_desde, anio_desde=anio_desde,
        mes_hasta=mes_hasta, anio_hasta=anio_hasta, solo_en_pago=solo_en_pago,
    )
    rows = (await db.execute(_select_historial(_solo_aplicadas(estado)).where(*filtros))).all()
    return [_a_item_historial(r[0], r[1], r[2], r[3], r[4]) for r in rows]


# =============================================================================
# Historial unificado
# =============================================================================
async def get_historial_deducciones(
    db: AsyncSession,
    page: int = 1,
    size: int = 50,
    medico_id: Optional[int] = None,
    descuento_id: Optional[int] = None,
    estado: Optional[str] = None,
    origen: Optional[str] = None,
    paga_por_caja: Optional[bool] = None,
    mes_desde: Optional[int] = None,
    anio_desde: Optional[int] = None,
    mes_hasta: Optional[int] = None,
    anio_hasta: Optional[int] = None,
    solo_en_pago: bool = False,
) -> DeduccionHistorialPage:
    comunes = dict(
        medico_id=medico_id, descuento_id=descuento_id, origen=origen, paga_por_caja=paga_por_caja,
        mes_desde=mes_desde, anio_desde=anio_desde, mes_hasta=mes_hasta, anio_hasta=anio_hasta,
    )
    filtros = await _filtros_historial(db, estado=estado, solo_en_pago=solo_en_pago, **comunes)

    # En «Pagadas» el total es lo cobrado; en el resto, lo que todavía se debe (saldo) o el importe de la cuota
    expr_total = Deduccion.monto_aplicado if _solo_con_cobros(estado) else _monto_visible()
    total, monto_total = (await db.execute(
        select(func.count(Deduccion.id), func.coalesce(func.sum(expr_total), 0)).where(*filtros)
    )).one()

    rows = (await db.execute(
        _select_historial(_solo_aplicadas(estado)).where(*filtros).limit(size).offset((page - 1) * size)
    )).all()

    # Conteos por estado para las pestañas: respetan médico, concepto y período, pero no el
    # estado elegido ni «solo los que participan» (esa es una vista de la pestaña Pendientes).
    filtros_conteo = await _filtros_historial(db, **comunes)
    estado_visible = case((_condicion_vencida(), "vencida"), else_=Deduccion.estado)
    conteo_rows = (await db.execute(
        select(estado_visible.label("est"), func.count(Deduccion.id), func.coalesce(func.sum(_monto_visible()), 0))
        .where(*filtros_conteo)
        .group_by(estado_visible)
    )).all()

    conteos = [ConteoEstado(estado=e, cantidad=int(c), monto=Decimal(m or 0)) for e, c, m in conteo_rows]
    # «Pagadas»: cuántas tienen algo cobrado y cuánto se cobró en total
    n_cc, m_cc = (await db.execute(
        select(func.count(Deduccion.id), func.coalesce(func.sum(Deduccion.monto_aplicado), 0))
        .where(*filtros_conteo, _condicion_estado("con_cobros"))
    )).one()
    conteos.append(ConteoEstado(estado="con_cobros", cantidad=int(n_cc or 0), monto=Decimal(m_cc or 0)))

    return DeduccionHistorialPage(
        total=int(total or 0),
        page=page,
        size=size,
        monto_total=Decimal(monto_total or 0),
        items=[_a_item_historial(r[0], r[1], r[2], r[3], r[4]) for r in rows],
        conteos=conteos,
    )


async def get_cobros_deduccion(db: AsyncSession, deduccion_id: int) -> list[DeduccionCobroItem]:
    """Cada cobro de una deducción, del más viejo al más nuevo: en qué pago se descontó, si se cobró en caja o si viene del historial del sistema anterior."""
    if await db.get(Deduccion, deduccion_id) is None:
        raise ValueError("not_found")
    rows = (await db.execute(
        select(DeduccionAplicacion.id, DeduccionAplicacion.pago_id, DeduccionAplicacion.aplicado, DeduccionAplicacion.created_at,
               Pago.descripcion, Pago.mes, Pago.anio, Pago.estado)
        .outerjoin(Pago, Pago.id == DeduccionAplicacion.pago_id)
        .where(DeduccionAplicacion.deduccion_id == deduccion_id)
        .order_by(DeduccionAplicacion.created_at, DeduccionAplicacion.id)
    )).all()
    out: list[DeduccionCobroItem] = []
    for aid, pago_id, aplicado, creado, desc, mes, anio, _estado in rows:
        if pago_id is None:
            tipo, texto = "caja", "Cobrado en caja"
        elif (desc or "").startswith(("Cobros históricos", "Migracion historica")):
            tipo, texto = "historial", "Cobros anteriores (historial del sistema anterior; fecha del último cobro)"
        else:
            tipo, texto = "pago", f"Pago {int(mes):02d}/{anio} · {desc}" if mes and anio and anio > 2000 else f"Pago #{pago_id} · {desc}"
        out.append(DeduccionCobroItem(id=aid, pago_id=pago_id, tipo=tipo, descripcion=texto, aplicado=Decimal(str(aplicado or 0)), fecha=creado))
    return out


async def get_historial_export(
    db: AsyncSession,
    medico_id: Optional[int] = None,
    descuento_id: Optional[int] = None,
    estado: Optional[str] = None,
    origen: Optional[str] = None,
    paga_por_caja: Optional[bool] = None,
    mes_desde: Optional[int] = None,
    anio_desde: Optional[int] = None,
    mes_hasta: Optional[int] = None,
    anio_hasta: Optional[int] = None,
    solo_en_pago: bool = False,
) -> list[DeduccionHistorialItem]:
    return await fetch_deducciones_item(
        db,
        medico_id=medico_id,
        descuento_id=descuento_id,
        estado=estado,
        origen=origen,
        paga_por_caja=paga_por_caja,
        mes_desde=mes_desde,
        anio_desde=anio_desde,
        mes_hasta=mes_hasta,
        anio_hasta=anio_hasta,
        solo_en_pago=solo_en_pago,
    )


async def get_deducciones_aplicadas(
    db: AsyncSession,
    pago_id: int,
) -> DeduccionesAplicadasResponse:
    """
    Devuelve las deducciones que se están aplicando en un pago.

    - Pago abierto ('A'): lee desde `Deduccion` donde estado='en_pago'
      y monto_aplicado_preview != 0 (preview, todavía no es plata cobrada),
      con generado_en_pago_id = pago_id.
    - Pago cerrado ('C'): lee desde `DeduccionAplicacion` donde pago_id = pago_id,
      tomando directamente el campo `aplicado` (esto sí es el cobro real).
    """
    from app.modules.deducciones.schemas import DeduccionAplicadaItem

    pago = await db.get(Pago, pago_id)
    if not pago:
        from fastapi import HTTPException
        raise HTTPException(404, "Pago no encontrado")

    items: list[DeduccionAplicadaItem] = []

    if pago.estado not in ("C", "P"):
        # Pago abierto — fuente: tabla deducciones
        rows = (await db.execute(
            select(
                Deduccion.medico_id,
                Deduccion.descuento_id,
                Deduccion.monto_aplicado_preview,
                Conceptos.nombre.label("desc_nombre"),
                ListadoMedico.NOMBRE.label("med_nombre"),
                ListadoMedico.NRO_SOCIO.label("nro_socio"),
            )
            .outerjoin(Conceptos, Conceptos.id == Deduccion.descuento_id)
            .join(ListadoMedico, ListadoMedico.ID == Deduccion.medico_id)
            .where(
                Deduccion.generado_en_pago_id == pago_id,
                Deduccion.estado == "en_pago",
                Deduccion.monto_aplicado_preview != 0,
            )
            .order_by(ListadoMedico.NOMBRE)
        )).mappings().all()

        for r in rows:
            items.append(DeduccionAplicadaItem(
                medico_id=int(r["medico_id"]),
                medico_nombre=(r["med_nombre"] or "").strip(),
                medico_nro_socio=int(r["nro_socio"]),
                descuento_id=r["descuento_id"],
                descuento_nombre=r["desc_nombre"] or "",
                monto_aplicado=Decimal(str(r["monto_aplicado_preview"] or "0")),
            ))
    else:
        # Pago cerrado (C o P) — fuente: tabla deduccion_aplicacion
        rows = (await db.execute(
            select(
                DeduccionAplicacion.aplicado,
                Deduccion.medico_id,
                Deduccion.descuento_id,
                Conceptos.nombre.label("desc_nombre"),
                ListadoMedico.NOMBRE.label("med_nombre"),
                ListadoMedico.NRO_SOCIO.label("nro_socio"),
            )
            .join(Deduccion, Deduccion.id == DeduccionAplicacion.deduccion_id)
            .outerjoin(Conceptos, Conceptos.id == Deduccion.descuento_id)
            .join(ListadoMedico, ListadoMedico.ID == Deduccion.medico_id)
            .where(DeduccionAplicacion.pago_id == pago_id)
            .order_by(ListadoMedico.NOMBRE)
        )).mappings().all()

        for r in rows:
            items.append(DeduccionAplicadaItem(
                medico_id=int(r["medico_id"]),
                medico_nombre=(r["med_nombre"] or "").strip(),
                medico_nro_socio=int(r["nro_socio"]),
                descuento_id=r["descuento_id"],
                descuento_nombre=r["desc_nombre"] or "",
                monto_aplicado=Decimal(str(r["aplicado"] or "0")),
            ))

    total_aplicado = sum((i.monto_aplicado for i in items), Decimal("0.00"))

    return DeduccionesAplicadasResponse(
        pago_id=pago_id,
        pago_estado=pago.estado,
        total_items=len(items),
        total_aplicado=total_aplicado,
        items=items,
    )


async def get_top_deudores(db: AsyncSession, limit: int = 10) -> list[TopDeudorItem]:
    """Top médicos con mayor saldo pendiente (calculado_total - monto_aplicado)."""
    rows = (
        await db.execute(
            select(
                Deduccion.medico_id,
                func.sum(Deduccion.calculado_total - Deduccion.monto_aplicado).label("saldo_total"),
                ListadoMedico.NOMBRE.label("med_nombre"),
                ListadoMedico.NRO_SOCIO.label("nro_socio"),
            )
            .join(ListadoMedico, ListadoMedico.ID == Deduccion.medico_id)
            .where(Deduccion.estado.in_(["pendiente", "en_pago"]))
            .group_by(Deduccion.medico_id, ListadoMedico.NOMBRE, ListadoMedico.NRO_SOCIO)
            .having(func.sum(Deduccion.calculado_total - Deduccion.monto_aplicado) > 0)
            .order_by(func.sum(Deduccion.calculado_total - Deduccion.monto_aplicado).desc())
            .limit(limit)
        )
    ).all()

    return [
        TopDeudorItem(
            medico_id=int(r.medico_id),
            medico_nombre=r.med_nombre or "",
            nro_socio=int(r.nro_socio),
            saldo_total=Decimal(str(r.saldo_total or 0)),
        )
        for r in rows
    ]


# Máquina de estados unificada para todas las deducciones.
TRANSICIONES_VALIDAS = {
    ("pendiente", "aplicado"),   # cobro directo en caja (paga_por_caja=True o manual)
    ("aplicado", "pendiente"),   # revertir cobro en caja
    ("pendiente", "en_pago"),    # enrolar en pago abierto
    ("en_pago", "pendiente"),    # quitar del pago
    ("en_pago", "aplicado"),     # marcar como aplicado manualmente
    ("pendiente", "cancelado"),
    ("en_pago", "cancelado"),
    ("aplicado", "cancelado"),
}


async def cambiar_estado_item(db: AsyncSession, id: int, nuevo_estado: str) -> DeduccionHistorialItem:
    ded = await db.get(Deduccion, id)
    if not ded:
        raise ValueError("not_found")

    actual = ded.estado
    if actual == nuevo_estado:
        raise ValueError("mismo_estado")
    if actual in ("cancelado", "eliminado"):
        raise ValueError(f"no_editable:{actual}")

    db_actual = "pendiente" if actual == "vencida" else actual

    if (db_actual, nuevo_estado) not in TRANSICIONES_VALIDAS:
        raise ValueError(f"transicion_invalida:{db_actual}:{nuevo_estado}")

    pago_a_actualizar: Optional[Pago] = None

    # Side effects por transición
    if nuevo_estado == "aplicado":
        # Cobro en caja / manual (DeduccionAplicacion sin pago_id) por lo que FALTA cobrar, no por el total:
        # si una parte ya se cobró (en un pago o en el sistema anterior) el ledger contaría esa plata dos veces
        # (igual que pagar_deduccion, diagnóstico M8).
        # ON DUPLICATE KEY no funciona para NULL en MySQL — verificamos explícitamente.
        saldo = max(ded.calculado_total - ded.monto_aplicado, Decimal("0"))
        if saldo > Decimal("0"):
            existing_apl = await db.scalar(
                select(DeduccionAplicacion.id).where(
                    DeduccionAplicacion.deduccion_id == ded.id,
                    DeduccionAplicacion.pago_id.is_(None),
                )
            )
            if existing_apl:
                await db.execute(
                    update(DeduccionAplicacion)
                    .where(DeduccionAplicacion.id == existing_apl)
                    .values(aplicado=DeduccionAplicacion.aplicado + saldo)
                )
            else:
                db.add(DeduccionAplicacion(
                    pago_id=None,
                    deduccion_id=ded.id,
                    aplicado=saldo,
                ))
            ded.monto_aplicado = ded.calculado_total
        if db_actual == "en_pago":
            ded.generado_en_pago_id = None
            pago_a_actualizar = await _get_open_pago(db)

    elif db_actual == "aplicado" and nuevo_estado == "pendiente":
        # Revertir SOLO el cobro en caja. Lo que se descontó en un pago (o viene cobrado del sistema anterior) no
        # se revierte desde acá: antes se ponía monto_aplicado en 0 con esos cobros vivos y la cuota volvía a
        # figurar como deuda ENTERA (ledger roto: monto_aplicado distinto de la suma de sus aplicaciones).
        caja = Decimal(str(await db.scalar(
            select(func.coalesce(func.sum(DeduccionAplicacion.aplicado), 0)).where(
                DeduccionAplicacion.deduccion_id == ded.id,
                DeduccionAplicacion.pago_id.is_(None),
            )
        ) or 0))
        if caja <= Decimal("0"):
            raise ValueError("cobrada_en_pago")
        await db.execute(
            delete(DeduccionAplicacion).where(
                DeduccionAplicacion.deduccion_id == ded.id,
                DeduccionAplicacion.pago_id.is_(None),
            )
        )
        ded.monto_aplicado = max(ded.monto_aplicado - caja, Decimal("0.00"))

    elif nuevo_estado == "en_pago":
        pago = await _get_open_pago(db)
        if not pago:
            raise ValueError("no_pago_abierto")
        # Entra como enrolada, sin marca de pago: la marca es de lo que el pago genera
        # («Generar», porcentuales, Ganancias), y con ella «Deshacer» la borraba y al eliminar
        # el pago quedaba eliminada.
        ded.generado_en_pago_id = None
        pago_a_actualizar = pago

    elif db_actual == "en_pago" and nuevo_estado in ("pendiente", "cancelado"):
        ded.generado_en_pago_id = None
        pago_a_actualizar = await _get_open_pago(db)

    ded.estado = nuevo_estado
    if pago_a_actualizar:
        # Al pasarla a pendiente no se vuelve a enrolar: si no, entraba de nuevo al pago en el acto.
        await _actualizar_pago_abierto(db, pago_a_actualizar, enrolar=nuevo_estado != "pendiente")
    await db.commit()
    await db.refresh(ded)
    return await _ded_to_historial(db, ded)


async def pagar_deduccion(db: AsyncSession, id: int) -> DeduccionHistorialItem:
    """
    Endpoint 'Pagar': marca la deducción como pagada en caja independientemente
    del pago abierto. Fuerza paga_por_caja=True, crea DeduccionAplicacion(pago_id=None).

    No fuerza origen='manual' (antes sí lo hacía): el origen es un dato
    estructural de cómo se generó la deducción (automática por porcentaje o
    "Generar", vs. manual/cuotas), y forzarlo a manual acá hacía que el
    alcance de rollback_deducciones_pago creciera con cada pago en caja (ver
    diagnóstico A4) — una automática pagada en caja terminaba tratada como
    manual "de cualquier pago" en cualquier eliminación futura. paga_por_caja
    ya es la señal correcta de "esto se cobró en caja, no por liquidación".
    """
    ded = await db.get(Deduccion, id)
    if not ded:
        raise ValueError("not_found")
    if ded.estado in ("aplicado", "cancelado", "eliminado"):
        raise ValueError(f"no_editable:{ded.estado}")

    # Si estaba en_pago, sacarlo del pago antes de aplicar en caja
    pago_a_actualizar: Optional[Pago] = None
    if ded.estado == "en_pago":
        ded.generado_en_pago_id = None
        pago_a_actualizar = await _get_open_pago(db)

    # Lo que falta cobrar, no el total: si ya se cobró una parte por liquidación
    # (monto_aplicado > 0, ej. una cuota parcialmente aplicada en un pago
    # anterior), "Pagar" en caja solo debe registrar el saldo restante — de lo
    # contrario el ledger (suma de DeduccionAplicacion) termina contando la
    # misma plata dos veces (ver diagnóstico M8).
    saldo = max(ded.calculado_total - ded.monto_aplicado, Decimal("0"))

    ded.paga_por_caja = True
    ded.estado = "aplicado"
    ded.monto_aplicado = ded.calculado_total

    if saldo > Decimal("0"):
        existing_apl = await db.scalar(
            select(DeduccionAplicacion.id).where(
                DeduccionAplicacion.deduccion_id == ded.id,
                DeduccionAplicacion.pago_id.is_(None),
            )
        )
        if existing_apl:
            await db.execute(
                update(DeduccionAplicacion)
                .where(DeduccionAplicacion.id == existing_apl)
                .values(aplicado=DeduccionAplicacion.aplicado + saldo)
            )
        else:
            db.add(DeduccionAplicacion(
                pago_id=None,
                deduccion_id=ded.id,
                aplicado=saldo,
            ))

    if pago_a_actualizar:
        await _actualizar_pago_abierto(db, pago_a_actualizar)
    await db.commit()
    await db.refresh(ded)
    return await _ded_to_historial(db, ded)


async def _pago_cerrado_donde_se_descontó(db: AsyncSession, deduccion_id: int) -> Optional[str]:
    """«mm/aaaa» del pago cerrado en el que se descontó (total o parcialmente) esta deducción,
    o None si no está en ningún pago cerrado (pendiente, en el pago abierto o cobrada en caja)."""
    pago = await db.scalar(
        select(Pago)
        .join(DeduccionAplicacion, DeduccionAplicacion.pago_id == Pago.id)
        .where(DeduccionAplicacion.deduccion_id == deduccion_id, Pago.estado != "A")
        .limit(1)
    )
    return f"{pago.mes:02d}/{pago.anio}" if pago else None


async def cambiar_monto_item(db: AsyncSession, id: int, monto: Decimal) -> DeduccionHistorialItem:
    ded = await db.get(Deduccion, id)
    if not ded:
        raise ValueError("not_found")
    if ded.estado in ("aplicado", "cancelado"):
        raise ValueError(f"no_editable:{ded.estado}")
    # Se edita sólo si no está en un pago cerrado: un pago cerrado no se reescribe.
    cerrado = await _pago_cerrado_donde_se_descontó(db, ded.id)
    if cerrado:
        raise ValueError(f"pago_cerrado:{cerrado}")

    monto = monto.quantize(TWOPLACES)
    ded.calculado_total = monto
    if ded.origen == "manual":
        ded.monto_cuota = monto

    if ded.estado == "en_pago":
        pago = await _get_open_pago(db)
        if pago:
            await _actualizar_pago_abierto(db, pago)

    await db.commit()
    await db.refresh(ded)
    return await _ded_to_historial(db, ded)


async def eliminar_item(db: AsyncSession, id: int) -> DeduccionItemEliminarResponse:
    ded = await db.get(Deduccion, id)
    if not ded:
        raise ValueError("not_found")
    # Se elimina sólo si el pago donde está está abierto o si no está en ningún pago.
    cerrado = await _pago_cerrado_donde_se_descontó(db, ded.id)
    if cerrado:
        raise ValueError(f"pago_cerrado:{cerrado}")
    if ded.estado == "aplicado":
        # Aplicado solo se puede eliminar si el pago sigue abierto
        pago = await _get_open_pago(db)
        if not pago:
            raise ValueError("no_editable:aplicado")

    pago_a_actualizar = await _get_open_pago(db) if ded.estado == "en_pago" else None

    # Un porcentual generado para un pago (cuota_nro = id del pago) se marca eliminado en lugar
    # de borrarse: así no se vuelve a generar en ese pago. Lo mismo la retención de Ganancias.
    porcentual_de_pago = ded.origen == "automatico" and (ded.cuota_nro or 0) > 0 and (
        (ded.porcentaje_aplicado or 0) > 0
        or await db.scalar(select(RetencionGanancias.id).where(RetencionGanancias.deduccion_id == ded.id).limit(1))
        is not None
    )
    if ded.origen == "manual" or porcentual_de_pago:
        ded.estado = "eliminado"
        resp = DeduccionItemEliminarResponse(id=id, origen=ded.origen, estado="eliminado")
    else:
        await db.delete(ded)
        resp = DeduccionItemEliminarResponse(id=id, origen="automatico", estado="eliminado")
    if pago_a_actualizar:
        await _actualizar_pago_abierto(db, pago_a_actualizar)
    await db.commit()
    return resp


# =============================================================================
# Aplicar deducciones al cierre del pago
# =============================================================================

async def _persistir_aplicaciones(
    db: AsyncSession,
    pago_id: int,
    apl_values: list[dict],
    monto_aplicado_delta: list[tuple[int, Decimal]],
    ids_aplicados: list[int],
    ids_pendientes: list[int],
) -> int:
    """
    Escribe a DB los resultados del algoritmo de distribución:
    - Inserta/actualiza DeduccionAplicacion (ON DUPLICATE KEY UPDATE).
    - Suma los deltas de monto_aplicado en Deduccion.
    - Marca completamente cubiertas → 'aplicado'.
    - Marca parciales o sin cobertura → 'pendiente'.
    Devuelve la cantidad de deducciones parciales.
    """
    if apl_values:
        apl_tbl = DeduccionAplicacion.__table__
        stmt_apl = mysql_insert(apl_tbl).values(apl_values)
        await db.execute(
            stmt_apl.on_duplicate_key_update(
                aplicado=apl_tbl.c.aplicado + stmt_apl.inserted.aplicado
            )
        )

    deltas: dict[int, Decimal] = defaultdict(lambda: Decimal("0"))
    for ded_id, delta in monto_aplicado_delta:
        deltas[ded_id] += delta
    await _actualizar_columna_por_id(db, "monto_aplicado", dict(deltas), sumar=True)

    if ids_aplicados:
        await db.execute(
            update(Deduccion)
            .where(Deduccion.id.in_(ids_aplicados))
            .values(estado="aplicado")
        )

    if ids_pendientes:
        await db.execute(
            update(Deduccion)
            .where(Deduccion.id.in_(ids_pendientes))
            .values(estado="pendiente")
        )

    # Sin commit acá — único llamador es aplicar_deducciones_al_cierre, que a su
    # vez solo lo llama cerrar_pago (pagos/routes.py). Comitear acá partía el
    # cierre en dos transacciones: si marcar_lotes_aplicados o el commit final
    # fallaban después, quedaban deducciones ya "aplicado" con DeduccionAplicacion
    # reales en un pago que seguía en estado "A" (ver diagnóstico M3).
    await db.flush()

    pendientes_set = set(ids_pendientes)
    return len([ded_id for ded_id, _ in monto_aplicado_delta if ded_id in pendientes_set])


# Ids de las deducciones que estaban en el pago al empezar el cierre. Las que no alcanzaron a cobrarse vuelven a
# «pendiente» sin dejar rastro de que estuvieron en el pago; el recibo las lista igual (cobrado 0), como el sistema
# anterior, y para eso las lee de acá. Vive solo durante la petición de cierre.
DEDUCCIONES_EN_PAGO_AL_CIERRE: ContextVar[Optional[frozenset]] = ContextVar("deducciones_en_pago_al_cierre", default=None)


async def aplicar_deducciones_al_cierre(db: AsyncSession, pago_id: int) -> dict:
    """
    Se llama al cerrar el pago. Procesa todas las Deduccion en estado 'en_pago'.

    Por cada pagador efectivo (medico o pagador_medico_id):
    - Calcula disponible = bruto - débitos + créditos
    - Ordena las deducciones como el sistema anterior (ver ordenar_deducciones_por_prioridad)
    - Aplica las que entren completas; el resto recibe lo que queda (parcial)
    - Escribe DeduccionAplicacion, actualiza monto_aplicado
    - Completas → estado='aplicado'; parciales o sin cobertura → estado='pendiente'
    """
    deds = (
        await db.execute(
            select(Deduccion).where(Deduccion.estado == "en_pago")
        )
    ).scalars().all()

    DEDUCCIONES_EN_PAGO_AL_CIERRE.set(frozenset(d.id for d in deds))

    if not deds:
        return {"pago_id": pago_id, "aplicadas": 0, "pendientes": 0, "parciales": 0, "total_aplicado": "0.00"}

    disponible_map = await _disponible_por_medico_en_pago(db, pago_id)
    nro_colegio_map = await _nro_colegio_map_de_deducciones(db, deds)

    # Agrupar por pagador efectivo
    by_pagador: dict[int, list[Deduccion]] = defaultdict(list)
    for ded in deds:
        pagador = ded.pagador_medico_id if ded.pagador_medico_id is not None else ded.medico_id
        by_pagador[pagador].append(ded)

    ids_aplicados: list[int] = []
    ids_pendientes: list[int] = []
    apl_values: list[dict] = []
    monto_aplicado_delta: list[tuple[int, Decimal]] = []  # (ded.id, delta)
    total_aplicado = Decimal("0.00")

    for pagador_id, pagador_deds in by_pagador.items():
        disponible = disponible_map.get(pagador_id, Decimal("0"))
        if disponible <= Decimal("0"):
            ids_pendientes.extend(d.id for d in pagador_deds)
            continue

        # Mismo criterio que usa la vista previa — ver ordenar_deducciones_por_prioridad (M2, M7).
        sorted_deds = ordenar_deducciones_por_prioridad(pagador_deds, nro_colegio_map)

        restante = disponible
        for ded in sorted_deds:
            saldo = ded.calculado_total - ded.monto_aplicado
            if saldo <= Decimal("0"):
                ids_aplicados.append(ded.id)
                continue

            if restante <= Decimal("0"):
                ids_pendientes.append(ded.id)
                continue

            tomar = min(saldo, restante)
            restante -= tomar
            total_aplicado += tomar
            monto_aplicado_delta.append((ded.id, tomar))

            apl_values.append({
                "pago_id": pago_id,
                "deduccion_id": ded.id,
                "aplicado": tomar,
            })

            if tomar >= saldo:
                ids_aplicados.append(ded.id)
            else:
                ids_pendientes.append(ded.id)

    parciales = await _persistir_aplicaciones(
        db, pago_id, apl_values, monto_aplicado_delta, ids_aplicados, ids_pendientes
    )
    return {
        "pago_id": pago_id,
        "aplicadas": len(ids_aplicados),
        "pendientes": len(ids_pendientes),
        "parciales": parciales,
        "total_aplicado": str(total_aplicado.quantize(TWOPLACES)),
    }


# =============================================================================
# Verificar y deshacer descuentos por pago
# =============================================================================

async def verificar_deducciones_por_pago(db: AsyncSession, pago_id: int) -> DeduccionPorPagoResponse:
    deds = (
        await db.execute(
            select(Deduccion)
            .where(
                Deduccion.estado == "en_pago",
                Deduccion.estado != "eliminado",
            )
            .order_by(Deduccion.id)
        )
    ).scalars().all()

    items = await enrich_many(db, list(deds))
    monto_total = sum((i.calculado_total for i in items), Decimal("0.00"))

    return DeduccionPorPagoResponse(
        existe=len(items) > 0,
        pago_id=pago_id,
        total=len(items),
        monto_total=monto_total.quantize(TWOPLACES),
        items=items,
    )


async def deshacer_descuentos_generados(
    db: AsyncSession,
    pago_id: int,
    desc_id: Optional[int] = None,
) -> DeshacerConceptosResponse:
    """
    Deshace los efectos de bulk_generar_descuento para este pago:

    1. Elimina físicamente las deducciones creadas por el pago: automáticas, con
       generado_en_pago_id = pago_id y creadas después del pago.

    2. Revierte a 'pendiente' las demás que estaban en_pago — las enroladas, y las
       manuales o anteriores al pago que quedaron marcadas con su id (antes se marcaban
       al cargarlas o pasarlas al pago a mano, y este paso las borraba).

    Si se pasa desc_id, ambas operaciones se restringen a ese descuento.
    """
    pago = await db.get(Pago, pago_id)
    if not pago:
        raise ValueError("pago_no_encontrado")
    if pago.estado != "A":
        raise ValueError("pago_cerrado")

    # ── 1. Eliminar las generadas por este pago ──────────────────────────────
    filtro_generadas = [
        Deduccion.generado_en_pago_id == pago_id,
        Deduccion.origen == "automatico",
        Deduccion.created_at >= pago.created_at,
    ]
    if desc_id is not None:
        filtro_generadas.append(Deduccion.descuento_id == desc_id)

    generadas = (
        await db.execute(select(Deduccion).where(*filtro_generadas))
    ).scalars().all()

    monto_revertido = sum((Decimal(str(d.calculado_total or 0)) for d in generadas), Decimal("0.00"))
    ids_eliminar = [d.id for d in generadas]

    if ids_eliminar:
        await db.execute(delete(Deduccion).where(Deduccion.id.in_(ids_eliminar)))

    # ── 2. Revertir a pendiente las enroladas (en_pago sin generado_pago_id) ─
    filtro_enroladas = [
        Deduccion.estado == "en_pago",
        or_(Deduccion.generado_en_pago_id.is_(None), Deduccion.generado_en_pago_id == pago_id),
    ]
    if desc_id is not None:
        filtro_enroladas.append(Deduccion.descuento_id == desc_id)

    await db.execute(
        update(Deduccion)
        .where(*filtro_enroladas)
        .values(estado="pendiente", generado_en_pago_id=None)
    )
    await db.flush()

    # Al quitar deducciones cambia lo que le queda disponible a cada médico para las demás:
    # se recalcula la vista previa antes de dar el aviso por apagado.
    await _recalcular_montos_aplicados_en_pago(db, pago_id)
    pago.deducciones_dirty = False
    await db.commit()

    return DeshacerConceptosResponse(
        pago_id=pago_id,
        eliminadas=len(ids_eliminar),
        monto_revertido=monto_revertido.quantize(TWOPLACES),
    )

