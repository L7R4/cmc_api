"""
Retención de Ganancias (concepto 300) dentro del pago, y el listado mensual que sale de ella.

Mientras el pago está abierto, `recalcular_retencion_ganancias` (la llama
`generar_y_recalcular_porcentuales`, igual que a los porcentuales) deja para cada socio
asignado al concepto 300 que participa del pago:

- una fila en `retencion_ganancias` con la cuenta (base del pago, del mes, retención del mes,
  lo retenido en otros pagos cerrados del mes y lo que toca en este), y
- la deducción automática del pago (`cuota_nro` = id del pago) por lo que toca retener, que el
  cierre cobra con prioridad, como las contribuciones. Si da cero no hay deducción: así la
  vista previa no se llena de renglones en $0.

El contribuyente es el CUIT: los socios asignados que comparten un CUIT válido acumulan su base del mes
en una sola escala y la retención del pago se reparte entre ellos según lo que cobra cada uno (ver
`calculo.py`). En su fila, `base_mes`, `retencion_mes` y `retenido_otros_pagos` son los del CUIT completo;
`base_pago` y `retencion_pago`, los del socio. Para volver al cálculo por socio, `ACUMULAR_POR_CUIT = False`.

Si el operador quitó la deducción (cancelada/eliminada), no vuelve y la fila registra que en
este pago no se retuvo nada: el próximo pago del mes retiene lo que falte.
Al cerrar el pago la fila queda fija; al reabrirlo se vuelve a calcular.
"""
import datetime
from collections import defaultdict
from decimal import Decimal
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import (
    Conceptos,
    Deduccion,
    DeduccionAplicacion,
    Institucion,
    ListadoMedico,
    Pago,
    RetencionGanancias,
    RetencionGananciasEscala,
    SocioDescuento,
)
from app.modules.deducciones.helpers import NRO_COLEGIO_GANANCIAS, _base_retenciones_por_medico_en_pago
from app.common.cbu import es_cuit_valido
from app.modules.retenciones.calculo import (
    CERO,
    Escala,
    Tramo,
    cuit_de_agrupacion,
    repartir_en_centavos,
    retencion_del_pago,
    tipo_sujeto,
)

ESTADOS_PAGO_CERRADO = ("C", "P")

# Acumular por CUIT (el contribuyente) en vez de por socio. El sistema anterior lo hacía por socio; pasar a CUIT
# se hizo a pedido, a la espera de que el contador lo confirme. Con False vuelve a ser por socio.
ACUMULAR_POR_CUIT = True


async def concepto_ganancias(db: AsyncSession) -> Optional[Conceptos]:
    return await db.scalar(select(Conceptos).where(Conceptos.nro_colegio == NRO_COLEGIO_GANANCIAS))


async def escala_vigente(db: AsyncSession, tipo: str, fecha: datetime.date) -> Optional[Escala]:
    fila = await db.scalar(
        select(RetencionGananciasEscala)
        .options(selectinload(RetencionGananciasEscala.tramos))
        .where(RetencionGananciasEscala.tipo_sujeto == tipo, RetencionGananciasEscala.vigente_desde <= fecha)
        .order_by(RetencionGananciasEscala.vigente_desde.desc())
        .limit(1)
    )
    if fila is None:
        return None
    return Escala(
        id=fila.id,
        tipo_sujeto=fila.tipo_sujeto,
        minimo_no_imponible=Decimal(fila.minimo_no_imponible),
        retencion_minima=Decimal(fila.retencion_minima),
        tramos=tuple(
            Tramo(Decimal(t.desde), None if t.hasta is None else Decimal(t.hasta), Decimal(t.importe_fijo), Decimal(t.porcentaje))
            for t in fila.tramos
        ),
    )


async def _acumulado_otros_pagos(
    db: AsyncSession, pago: Pago
) -> tuple[dict[int, tuple[Decimal, Decimal]], dict[str, tuple[Decimal, Decimal]]]:
    """({medico_id: (base, retenido)}, {cuit: (base, retenido)}) de los otros pagos CERRADOS del mismo mes (como
    el sistema anterior: un pago abierto todavía puede cambiar, no cuenta). El segundo junta a todos los socios
    que comparten un CUIT válido."""
    rows = (await db.execute(
        select(
            RetencionGanancias.medico_id,
            ListadoMedico.CUIT,
            func.coalesce(func.sum(RetencionGanancias.base_pago), 0),
            func.coalesce(func.sum(RetencionGanancias.retencion_pago), 0),
        )
        .join(Pago, Pago.id == RetencionGanancias.pago_id)
        .join(ListadoMedico, ListadoMedico.ID == RetencionGanancias.medico_id)
        .where(
            RetencionGanancias.mes == pago.mes,
            RetencionGanancias.anio == pago.anio,
            RetencionGanancias.pago_id != pago.id,
            Pago.estado.in_(ESTADOS_PAGO_CERRADO),
        )
        .group_by(RetencionGanancias.medico_id, ListadoMedico.CUIT)
    )).all()
    por_medico: dict[int, tuple[Decimal, Decimal]] = {}
    por_cuit: dict[str, tuple[Decimal, Decimal]] = {}
    for m, cuit, b, r in rows:
        por_medico[int(m)] = (Decimal(b), Decimal(r))
        clave = cuit_de_agrupacion(cuit)
        if clave is not None:
            base, ret = por_cuit.get(clave, (CERO, CERO))
            por_cuit[clave] = (base + Decimal(b), ret + Decimal(r))
    return por_medico, por_cuit


async def recalcular_retencion_ganancias(db: AsyncSession, pago: Pago) -> dict:
    """Deja al día la retención de Ganancias del pago abierto. Sin commit."""
    vacio = {"socios": 0, "con_retencion": 0, "total": "0.00"}
    if pago.estado != "A":
        return vacio
    concepto = await concepto_ganancias(db)
    if concepto is None:
        return vacio

    asignados = set((await db.execute(
        select(SocioDescuento.medico_id).where(
            SocioDescuento.descuento_id == concepto.id, SocioDescuento.fecha_baja.is_(None)
        )
    )).scalars().all())
    bases = await _base_retenciones_por_medico_en_pago(db, pago.id)
    alcanzados = asignados & set(bases)

    filas = {
        f.medico_id: f
        for f in (await db.execute(
            select(RetencionGanancias).where(RetencionGanancias.pago_id == pago.id)
        )).scalars().all()
    }
    deds: dict[int, Deduccion] = {}
    for d in (await db.execute(
        select(Deduccion)
        .where(
            Deduccion.descuento_id == concepto.id,
            Deduccion.origen == "automatico",
            Deduccion.cuota_nro == pago.id,
        )
        .order_by(Deduccion.id)
    )).scalars().all():
        deds.setdefault(d.medico_id, d)

    otros_medico, otros_cuit = await _acumulado_otros_pagos(db, pago)
    sujetos = {
        m: (cuit, bool(org))
        for m, cuit, org in (await db.execute(
            select(ListadoMedico.ID, ListadoMedico.CUIT, ListadoMedico.es_organizacion)
            .where(ListadoMedico.ID.in_(alcanzados))
        )).all()
    } if alcanzados else {}

    fecha = datetime.date(pago.anio, pago.mes, 1)
    escalas: dict[str, Escala] = {}
    con_retencion = 0
    total = CERO

    # La cuenta se hace por contribuyente: los socios con el mismo CUIT válido forman un grupo; el resto, uno cada uno.
    grupos: dict[object, list[int]] = defaultdict(list)
    for medico_id in sorted(alcanzados):
        cuit, _ = sujetos.get(medico_id, (None, False))
        clave = cuit_de_agrupacion(cuit) if ACUMULAR_POR_CUIT else None
        grupos[clave if clave is not None else ("socio", medico_id)].append(medico_id)

    cuentas: dict[int, tuple] = {}  # medico_id -> (tipo, escala, base_mes, retencion_mes, retenido_otros, le toca en este pago)
    for clave, miembros in grupos.items():
        por_cuit = isinstance(clave, str)
        cuit = clave if por_cuit else sujetos.get(miembros[0], (None, False))[0]
        tipo = tipo_sujeto(cuit, any(sujetos.get(m, (None, False))[1] for m in miembros))
        if tipo not in escalas:
            escala = await escala_vigente(db, tipo, fecha)
            if escala is None:
                raise HTTPException(
                    409,
                    f"No hay escala de retención de Ganancias para «{tipo}» vigente al {fecha:%d/%m/%Y}. "
                    "Cargala en retencion_ganancias_escala antes de seguir con el pago.",
                )
            escalas[tipo] = escala
        escala = escalas[tipo]

        base_otros, retenido_otros = otros_cuit.get(clave, (CERO, CERO)) if por_cuit else otros_medico.get(miembros[0], (CERO, CERO))
        base_mes = base_otros + sum((bases[m]["importe"] for m in miembros), CERO)
        retencion_mes, del_grupo = retencion_del_pago(base_mes, retenido_otros, escala)
        partes = (
            repartir_en_centavos(del_grupo, {m: bases[m]["importe"] for m in miembros})
            if len(miembros) > 1 else {miembros[0]: del_grupo}
        )
        for m in miembros:
            cuentas[m] = (tipo, escala, base_mes, retencion_mes, retenido_otros, partes[m])

    for medico_id in sorted(alcanzados):
        base = bases[medico_id]
        tipo, escala, base_mes, retencion_mes, retenido_otros, en_este_pago = cuentas[medico_id]

        ded = deds.get(medico_id)
        if ded is not None and ded.estado in ("cancelado", "eliminado"):
            en_este_pago = CERO  # el operador la quitó de este pago: no vuelve
        elif ded is not None and ded.monto_aplicado > 0:
            # Ya se cobró (en parte) en un pago posterior: no se toca, se respeta lo que quedó.
            en_este_pago = Decimal(ded.calculado_total)
        elif en_este_pago > 0:
            if ded is None:
                ded = Deduccion(
                    medico_id=medico_id,
                    descuento_id=concepto.id,
                    calculado_total=en_este_pago,
                    porcentaje_aplicado=Decimal("0.00"),
                    monto_aplicado=Decimal("0.00"),
                    origen="automatico",
                    # Una retención sale siempre del pago del propio socio: ni caja ni pagador.
                    paga_por_caja=False,
                    estado="en_pago",
                    cuota_nro=pago.id,
                    mes_aplicar=pago.mes,
                    anio_aplicar=pago.anio,
                    generado_en_pago_id=pago.id,
                )
                db.add(ded)
                deds[medico_id] = ded
            else:
                ded.calculado_total = en_este_pago
                if ded.estado == "pendiente":
                    ded.estado = "en_pago"
        elif ded is not None:
            await _quitar_deduccion(db, filas.get(medico_id), ded)
            deds.pop(medico_id)
            ded = None

        if ded is not None and ded.id is None:
            await db.flush()

        fila = filas.get(medico_id)
        if fila is None:
            fila = RetencionGanancias(pago_id=pago.id, medico_id=medico_id)
            db.add(fila)
        fila.mes, fila.anio = pago.mes, pago.anio
        fila.tipo_sujeto = tipo
        fila.escala_id = escala.id
        fila.honorarios = base["honorarios"]
        fila.gastos = base["gastos"]
        fila.base_pago = base["importe"]
        fila.base_mes = base_mes
        fila.retencion_mes = retencion_mes
        fila.retenido_otros_pagos = retenido_otros
        fila.retencion_pago = en_este_pago
        fila.deduccion_id = ded.id if ded is not None else None

        if en_este_pago > 0:
            con_retencion += 1
            total += en_este_pago

    # Socios que ya no participan (se sacó su factura) o que dejaron de estar asignados.
    for medico_id in set(filas) - alcanzados:
        await db.delete(filas[medico_id])
    for medico_id in set(deds) - alcanzados:
        ded = deds[medico_id]
        if ded.estado in ("en_pago", "pendiente") and ded.monto_aplicado == 0:
            await _quitar_deduccion(db, None, ded)

    await db.flush()
    return {"socios": len(alcanzados), "con_retencion": con_retencion, "total": str(total)}


async def socios_ganancias_sin_cuit(db: AsyncSession, pago: Pago) -> list[dict]:
    """
    Socios del pago a los que se les retiene Ganancias y no tienen un CUIT válido (vacío, incompleto o con el dígito
    verificador mal). Se les retiene igual, con la escala de persona humana, y no se pueden juntar con otros socios
    del mismo contribuyente: el pago lo avisa para que corrijan el CUIT en la ficha antes de cerrar (H-013).
    Pago abierto: los asignados al concepto 300 que participan hoy. Cerrado: los que tienen su cuenta en el pago.
    """
    concepto = await concepto_ganancias(db)
    if concepto is None:
        return []
    if pago.estado == "A":
        asignados = set((await db.execute(
            select(SocioDescuento.medico_id).where(
                SocioDescuento.descuento_id == concepto.id, SocioDescuento.fecha_baja.is_(None)
            )
        )).scalars().all())
        ids = asignados & set(await _base_retenciones_por_medico_en_pago(db, pago.id))
    else:
        ids = set((await db.execute(
            select(RetencionGanancias.medico_id).where(RetencionGanancias.pago_id == pago.id)
        )).scalars().all())
    if not ids:
        return []
    filas = (await db.execute(
        select(ListadoMedico.ID, ListadoMedico.NRO_SOCIO, ListadoMedico.NOMBRE, ListadoMedico.CUIT)
        .where(ListadoMedico.ID.in_(ids))
        .order_by(ListadoMedico.NOMBRE)
    )).all()
    return [
        {
            "medico_id": m.ID,
            "nro_socio": m.NRO_SOCIO,
            "nombre": (m.NOMBRE or "").strip(),
            "cuit": (m.CUIT or "").strip() or None,
            "motivo": "No tiene CUIT cargado" if not (m.CUIT or "").strip() else "El CUIT no es válido",
        }
        for m in filas
        if not es_cuit_valido(m.CUIT)
    ]


async def _quitar_deduccion(db: AsyncSession, fila: Optional[RetencionGanancias], ded: Deduccion) -> None:
    """Borra la deducción de Ganancias de un pago abierto que ya no corresponde (nunca se cobró)."""
    if fila is not None:
        fila.deduccion_id = None
        await db.flush()
    await db.delete(ded)
    await db.flush()


# =============================================================================
# Listado mensual (lo que el contador presenta) y comprobantes
# =============================================================================

async def listado_mensual(db: AsyncSession, anio: int, mes: int) -> dict:
    """
    Retenciones de Ganancias del mes, por socio, con los pagos CERRADOS del mes (como el
    «D.G.I. Impuesto a las Ganancias» del sistema anterior).

    - Base (honorarios, gastos, monto imponible): la suma de las filas de retencion_ganancias.
    - Retenido: lo que de verdad se descontó en esos pagos por el concepto 300
      (deduccion_aplicacion), incluido lo que se debía de un mes anterior y se cobró ahora.
      Es lo que va en el comprobante.
    - Calculado: lo que correspondía retener; si no alcanzó la plata, la diferencia queda como
      deuda del socio y se retiene en un pago siguiente.
    Sólo figuran los socios con algo calculado o retenido.
    """
    pagos = (await db.execute(
        select(Pago).where(Pago.anio == anio, Pago.mes == mes).order_by(Pago.id)
    )).scalars().all()
    cerrados = [p.id for p in pagos if p.estado in ESTADOS_PAGO_CERRADO]
    abiertos = [p.id for p in pagos if p.estado not in ESTADOS_PAGO_CERRADO]

    filas_out: list[dict] = []
    if cerrados:
        bases = (await db.execute(
            select(
                RetencionGanancias.medico_id,
                func.max(RetencionGanancias.tipo_sujeto),
                func.sum(RetencionGanancias.honorarios),
                func.sum(RetencionGanancias.gastos),
                func.sum(RetencionGanancias.base_pago),
                func.sum(RetencionGanancias.retencion_pago),
            )
            .where(RetencionGanancias.pago_id.in_(cerrados))
            .group_by(RetencionGanancias.medico_id)
        )).all()
        concepto = await concepto_ganancias(db)
        retenido: dict[int, Decimal] = defaultdict(Decimal)
        if concepto is not None:
            for m, aplicado in (await db.execute(
                select(Deduccion.medico_id, func.sum(DeduccionAplicacion.aplicado))
                .join(Deduccion, Deduccion.id == DeduccionAplicacion.deduccion_id)
                .where(DeduccionAplicacion.pago_id.in_(cerrados), Deduccion.descuento_id == concepto.id)
                .group_by(Deduccion.medico_id)
            )).all():
                retenido[int(m)] = Decimal(aplicado or 0)

        por_medico = {
            int(m): {"tipo_sujeto": t, "honorarios": Decimal(h or 0), "gastos": Decimal(g or 0),
                     "base": Decimal(b or 0), "calculado": Decimal(c or 0)}
            for m, t, h, g, b, c in bases
        }
        medicos = {m for m, v in por_medico.items() if v["calculado"] > 0} | {m for m, r in retenido.items() if r > 0}
        info = {
            r.ID: r
            for r in (await db.execute(
                select(ListadoMedico.ID, ListadoMedico.NRO_SOCIO, ListadoMedico.NOMBRE, ListadoMedico.CUIT,
                       ListadoMedico.es_organizacion)
                .where(ListadoMedico.ID.in_(medicos))
            )).all()
        } if medicos else {}
        for m in medicos:
            v = por_medico.get(m)
            med = info.get(m)
            filas_out.append({
                "medico_id": m,
                "nro_socio": med.NRO_SOCIO if med else None,
                "nombre": (med.NOMBRE or "").strip() if med else "",
                "cuit": med.CUIT if med else None,
                "cuit_valido": es_cuit_valido(med.CUIT) if med else False,
                "tipo_sujeto": v["tipo_sujeto"] if v else tipo_sujeto(med.CUIT if med else None, bool(med.es_organizacion) if med else False),
                "honorarios": v["honorarios"] if v else CERO,
                "gastos": v["gastos"] if v else CERO,
                "base": v["base"] if v else CERO,
                "calculado": v["calculado"] if v else CERO,
                "retenido": retenido.get(m, CERO),
            })
        filas_out.sort(key=lambda f: (f["nombre"].upper(), f["nro_socio"] or 0))

    inst = await db.scalar(select(Institucion).limit(1))
    return {
        "anio": anio,
        "mes": mes,
        "pagos_incluidos": cerrados,
        "pagos_abiertos": abiertos,
        "agente": {
            "razon_social": getattr(inst, "razon_social", None),
            "cuit": getattr(inst, "cuit", None),
            "domicilio": getattr(inst, "domicilio", None),
            "localidad": getattr(inst, "localidad", None),
            "nro_agente_retencion": getattr(inst, "agente_retencion_ganancias", None),
        },
        "filas": filas_out,
        "totales": {
            k: sum((f[k] for f in filas_out), CERO)
            for k in ("honorarios", "gastos", "base", "calculado", "retenido")
        },
    }
