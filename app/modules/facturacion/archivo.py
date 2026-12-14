"""Reabrir, archivar y desarchivar una factura (cabecera de `facturacion`).

* **Reabrir** (C → A): la factura cerrada y sus prestaciones vuelven a quedar editables
  para el Colegio. La fase médico sigue cerrada.
* **Archivar** (A → I): baja de una factura abierta. Cabecera y prestaciones quedan fuera
  de cargas, exportables, importadores y de lo que ve el médico, y se puede crear otra
  para la misma obra social y período.
* **Desarchivar** (I → A): mientras no se haya creado otra en su lugar.

`detalle_facturacion` no apunta a su cabecera (se unen por obra social + período +
versión), así que al archivar se anota en `facturacion_archivo_item` qué filas eran: si
después se crea otra factura con la misma clave, es la única forma de distinguirlas.
"""
import datetime
from decimal import Decimal
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import and_, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    Ajuste,
    DetalleFacturacionCMC,
    DetalleLiquidacion,
    FacturacionArchivo,
    FacturacionArchivoItem,
    FacturacionCMC,
    Liquidacion,
    LiquidacionAdelanto,
    LiquidacionAdelantoItem,
    LoteAjuste,
)
from app.modules.facturacion import historial
from app.modules.facturacion.estados import ARCHIVADA, FUERA_DE_FACTURA
from app.modules.facturacion.service import (
    DOCTOR_CERRADA,
    FACTURA_ESTADO_ABIERTA,
    FACTURA_ESTADOS_CERRADOS,
    filas_de_archivada,
    registro_de_archivado,
)

ACCION_REABRIR = "reabrir"
ACCION_ARCHIVAR = "archivar"
ACCION_DESARCHIVAR = "desarchivar"


def validar_motivo(motivo: Optional[str]) -> str:
    limpio = (motivo or "").strip()[:255]
    if not limpio:
        raise HTTPException(422, "Escribí el motivo.")
    return limpio


async def _factura(db: AsyncSession, factura_id: int, *, bloquear: bool = False) -> FacturacionCMC:
    stmt = select(FacturacionCMC).where(FacturacionCMC.id_prestaciones == factura_id)
    if bloquear:
        stmt = stmt.with_for_update()
    factura = (await db.execute(stmt)).scalar_one_or_none()
    if factura is None:
        raise HTTPException(404, "Factura no encontrada")
    return factura


async def _otras_vigentes(db: AsyncSession, factura: FacturacionCMC) -> list[FacturacionCMC]:
    """Las demás cabeceras sin archivar de la misma obra social y período."""
    F = FacturacionCMC
    return list((await db.execute(
        select(F).where(
            F.cod_obr == factura.cod_obr, F.periodo == factura.periodo,
            F.id_prestaciones != factura.id_prestaciones, F.estado != ARCHIVADA,
        )
    )).scalars().all())


async def _filas_vigentes(db: AsyncSession, factura: FacturacionCMC) -> list[DetalleFacturacionCMC]:
    """Las prestaciones que hoy componen la factura."""
    D = DetalleFacturacionCMC
    return list((await db.execute(
        select(D).where(
            D.cod_obr == factura.cod_obr, D.periodo == factura.periodo,
            D.version == factura.version, D.estado.notin_(FUERA_DE_FACTURA),
        )
    )).scalars().all())


async def _hay(db: AsyncSession, columna, *condiciones) -> bool:
    return (await db.execute(select(columna).where(*condiciones).limit(1))).first() is not None


async def _bloqueos(
    db: AsyncSession, factura: FacturacionCMC, filas: list[DetalleFacturacionCMC],
) -> list[str]:
    """Por qué esta factura no se puede reabrir ni archivar. Vacío = se puede."""
    motivos: list[str] = []
    otras = await _otras_vigentes(db, factura)
    if any(o.version == factura.version for o in otras):
        motivos.append(
            "Hay otra factura de la misma obra social, período y versión: no se puede saber "
            "qué prestaciones son de cada una."
        )
    if any(o.version > factura.version for o in otras):
        motivos.append("Tiene una complementaria posterior: primero hay que reabrir y archivar esa.")

    if any(r.estado == "L" for r in filas):
        motivos.append("Tiene prestaciones ya pagadas.")

    ids = [r.id_detalle_prestaciones for r in filas]
    obra = int(factura.cod_obr)
    anio, mes = int(factura.periodo[:4]), int(factura.periodo[4:])

    L, DL = Liquidacion, DetalleLiquidacion
    en_pago = await _hay(db, L.id, or_(
        L.factura_id == factura.id_prestaciones,
        # Liquidaciones anteriores a `factura_id`: se identifican por obra social y período.
        and_(L.factura_id.is_(None), L.obra_social_id == obra, L.anio_periodo == anio, L.mes_periodo == mes),
    )) or (bool(ids) and await _hay(db, DL.id, DL.fuente == "cmc", DL.cmc_detalle_id.in_(ids)))
    if en_pago:
        motivos.append("Está en un pago: primero hay que quitarla del pago.")

    A, AI = LiquidacionAdelanto, LiquidacionAdelantoItem
    con_adelanto = await _hay(db, A.id, A.factura_id == factura.id_prestaciones) or (
        bool(ids) and await _hay(db, AI.id, AI.detalle_facturacion_id.in_(ids))
    )
    if con_adelanto:
        motivos.append("Tiene adelantos.")

    LA = LoteAjuste
    con_lote = await _hay(db, LA.id, or_(
        LA.factura_id == factura.id_prestaciones,
        and_(
            LA.factura_id.is_(None), LA.tipo != "sin_factura", LA.obra_social_id == obra,
            LA.anio_periodo == anio, LA.mes_periodo == mes,
        ),
    )) or (bool(ids) and await _hay(db, Ajuste.id, Ajuste.id_atencion.in_(ids)))
    if con_lote:
        motivos.append("Tiene débitos o créditos cargados.")
    return motivos


async def _bloqueos_desarchivar(db: AsyncSession, factura: FacturacionCMC) -> list[str]:
    otras = await _otras_vigentes(db, factura)
    if any(o.version >= factura.version for o in otras):
        return ["Ya se creó otra factura para esta obra social y período."]
    if factura.version > 1 and not any(
        o.version == factura.version - 1 and o.estado in FACTURA_ESTADOS_CERRADOS for o in otras
    ):
        return ["La factura anterior del período tiene que estar cerrada."]
    return []


def _total(filas: list[DetalleFacturacionCMC]) -> Decimal:
    return sum((Decimal(str(r.importe_total or 0)) for r in filas), Decimal("0"))


async def acciones(db: AsyncSession, factura_id: int) -> dict:
    """Qué se puede hacer con la factura y, si no se puede, por qué. No escribe nada."""
    factura = await _factura(db, factura_id)
    if factura.estado == ARCHIVADA:
        accion, filas = ACCION_DESARCHIVAR, await filas_de_archivada(db, factura_id)
        bloqueos = await _bloqueos_desarchivar(db, factura)
    else:
        accion = ACCION_ARCHIVAR if factura.estado == FACTURA_ESTADO_ABIERTA else ACCION_REABRIR
        filas = await _filas_vigentes(db, factura)
        bloqueos = await _bloqueos(db, factura, filas)
    return {
        "accion": accion, "bloqueos": bloqueos,
        "cantidad": len(filas), "importe_total": _total(filas),
    }


def _rechazar(verbo: str, bloqueos: list[str]) -> None:
    if bloqueos:
        raise HTTPException(409, {
            "mensaje": f"No se puede {verbo} la factura. {' '.join(bloqueos)}",
            "bloqueos": bloqueos,
        })


def _eventos(
    filas: list[DetalleFacturacionCMC], tipo: str, factura_id: int,
    antes: dict[int, str], despues: dict[int, str], motivo: Optional[str],
) -> list[dict]:
    return [
        historial.evento(
            r, tipo,
            estado_antes=antes[r.id_detalle_prestaciones],
            estado_despues=despues[r.id_detalle_prestaciones],
            motivo_texto=motivo,
            contexto=historial.contexto_de(r, factura_id=factura_id),
        )
        for r in filas
    ]


async def reabrir(db: AsyncSession, factura_id: int, motivo: str) -> FacturacionCMC:
    motivo = validar_motivo(motivo)
    factura = await _factura(db, factura_id, bloquear=True)
    if factura.estado not in FACTURA_ESTADOS_CERRADOS:
        raise HTTPException(409, "La factura no está cerrada.")
    filas = await _filas_vigentes(db, factura)
    _rechazar("reabrir", await _bloqueos(db, factura, filas))

    cerradas = [r for r in filas if r.estado == "C"]
    antes = {r.id_detalle_prestaciones: r.estado for r in cerradas}
    for r in cerradas:
        r.estado = "A"
    factura.estado = FACTURA_ESTADO_ABIERTA
    # La carga vuelve a abrirse sólo para el Colegio: al médico no se le reabre el período.
    factura.estado_doctor = DOCTOR_CERRADA
    # El importe persistido es el del cierre; abierta, se calcula en vivo.
    factura.importe = Decimal("0")
    await historial.registrar(db, _eventos(
        cerradas, historial.PERIODO_REABIERTO, factura_id, antes,
        {i: "A" for i in antes}, motivo,
    ))
    await db.commit()
    await db.refresh(factura)
    return factura


async def archivar(db: AsyncSession, factura_id: int, motivo: str, usuario: str) -> FacturacionCMC:
    motivo = validar_motivo(motivo)
    factura = await _factura(db, factura_id, bloquear=True)
    if factura.estado != FACTURA_ESTADO_ABIERTA:
        raise HTTPException(409, "Sólo se archivan facturas abiertas. Si está cerrada, reabrila primero.")
    filas = await _filas_vigentes(db, factura)
    _rechazar("archivar", await _bloqueos(db, factura, filas))

    registro = FacturacionArchivo(
        factura_id=factura_id, estado_doctor_anterior=factura.estado_doctor,
        motivo=motivo, archivado_por=usuario, archivado_en=datetime.datetime.now(),
    )
    db.add(registro)
    await db.flush()
    antes = {r.id_detalle_prestaciones: r.estado for r in filas}
    if antes:
        await db.execute(insert(FacturacionArchivoItem), [
            {"archivo_id": registro.id, "detalle_id": i, "estado_anterior": e}
            for i, e in antes.items()
        ])
        D = DetalleFacturacionCMC
        await db.execute(
            update(D).where(D.id_detalle_prestaciones.in_(list(antes))).values(estado=ARCHIVADA)
        )
    factura.importe = _total(filas)
    factura.estado = ARCHIVADA
    factura.estado_doctor = ARCHIVADA
    await historial.registrar(db, _eventos(
        filas, historial.ARCHIVADA, factura_id, antes, {i: ARCHIVADA for i in antes}, motivo,
    ))
    await db.commit()
    await db.refresh(factura)
    return factura


async def desarchivar(db: AsyncSession, factura_id: int, usuario: str) -> FacturacionCMC:
    factura = await _factura(db, factura_id, bloquear=True)
    if factura.estado != ARCHIVADA:
        raise HTTPException(409, "La factura no está archivada.")
    registro = await registro_de_archivado(db, factura_id)
    if registro is None:
        raise HTTPException(409, "No hay registro de cómo estaba la factura al archivarla.")
    _rechazar("desarchivar", await _bloqueos_desarchivar(db, factura))

    I = FacturacionArchivoItem
    anteriores = {
        i: e for i, e in (await db.execute(
            select(I.detalle_id, I.estado_anterior).where(I.archivo_id == registro.id)
        )).all()
    }
    filas = [r for r in await filas_de_archivada(db, factura_id) if r.estado == ARCHIVADA]
    for r in filas:
        r.estado = anteriores[r.id_detalle_prestaciones]
    factura.estado = FACTURA_ESTADO_ABIERTA
    factura.estado_doctor = registro.estado_doctor_anterior
    factura.importe = Decimal("0")
    registro.desarchivado_por = usuario
    registro.desarchivado_en = datetime.datetime.now()
    await historial.registrar(db, _eventos(
        filas, historial.DESARCHIVADA, factura_id,
        {r.id_detalle_prestaciones: ARCHIVADA for r in filas}, anteriores, None,
    ))
    await db.commit()
    await db.refresh(factura)
    return factura
