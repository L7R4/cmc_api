"""Documentación digital de las prestaciones.

Una prestación puede llevar varios archivos (orden, bono, ticket…) en
`detalle_facturacion_documento`. Cuándo los EXIGE sale de dos marcas que tienen que estar
activas a la vez: `obras_sociales.documentacion_digital` y
`nm_codigo_obra_social.requiere_documentacion`. A quién, lo dice cada código
(`documentacion_alcance`): a todos los médicos, 'solo' a los de su lista
(`documentacion_codigo_medico`, en lo cargado desde que se los agregó) o a todos 'excepto' los de
la lista (ésos quedan liberados también en lo ya cargado).

Quién los sube: el médico desde la integración (obligatorio si corresponde) o el Colegio
desde facturación (opcional: queda «falta» y se completa después). Los archivos viven bajo
`uploads/validaciones/<cod_med>/`, que es donde ya estaban las órdenes: así el acceso lo
resuelve la regla que ya existe en `archivos/routes.py` (el médico dueño y el personal del
Colegio con `medico:leer`), sin una sección nueva que declarar.

Ningún helper de acá hace commit: corre dentro de la transacción de quien llama. Los que
escriben a disco devuelven lo escrito para que, si el commit falla, el que llama pueda
limpiarlo con `borrar_archivos`.
"""
import datetime
import os
import uuid
from dataclasses import dataclass
from typing import Optional, Sequence

from fastapi import HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.files import UPLOAD_ROOT
from app.common.uploads import UploadInfo, validate_upload
from app.db.models import (
    CodigoObraSocial,
    DetalleDocumento,
    DetalleFacturacionCMC,
    DocumentacionCodigoMedico,
    ObrasSociales,
)
from app.modules.facturacion import historial

# Formatos que entran al PDF de la factura: las fotos se convierten en página.
EXTENSIONES = frozenset({".pdf", ".jpg", ".png"})
MAX_ARCHIVO_BYTES = 5 * 1024 * 1024
MAX_POR_PRESTACION = 15

NO_APLICA, FALTA, COMPLETA = "no_aplica", "falta", "completa"
ORIGENES = ("medico", "colegio")

TODOS, SOLO, EXCEPTO = "todos", "solo", "excepto"


@dataclass(frozen=True)
class ArchivoEscrito:
    """Un archivo ya en disco, a la espera de que su fila se confirme en la base."""
    path: str  # relativo a la raíz del proyecto, como el resto de `uploads/…`
    nombre_original: str
    content_type: str
    size: int


# ── Quién la exige ────────────────────────────────────────────────────────────
async def obra_social_con_documentacion(db: AsyncSession, cod_obr) -> bool:
    """La obra social (NRO_OBRASOCIAL) trabaja con documentación digital."""
    try:
        nro = int(cod_obr)
    except (TypeError, ValueError):
        return False
    return bool((await db.execute(
        select(ObrasSociales.documentacion_digital).where(ObrasSociales.NRO_OBRASOCIAL == nro)
    )).scalar())


async def _codigos_marcados(db: AsyncSession, cod_obr, codigos) -> dict[str, tuple[int, str]]:
    """De estos códigos, los que la llevan en esa obra social → (id del par, alcance)."""
    if not codigos or not await obra_social_con_documentacion(db, cod_obr):
        return {}
    filas = await db.execute(
        select(CodigoObraSocial.codigo, CodigoObraSocial.id, CodigoObraSocial.documentacion_alcance).where(
            CodigoObraSocial.obra_social_nro == int(cod_obr),
            CodigoObraSocial.codigo.in_(set(codigos)),
            CodigoObraSocial.requiere_documentacion.is_(True),
        )
    )
    return {codigo: (par_id, alcance or TODOS) for codigo, par_id, alcance in filas.all()}


async def _listas(
    db: AsyncSession, marcados: dict[str, tuple[int, str]],
) -> dict[int, dict[int, datetime.datetime]]:
    """id del par → {nro de socio: desde}, de los que no son para todos."""
    ids = [par_id for par_id, alcance in marcados.values() if alcance != TODOS]
    if not ids:
        return {}
    listas: dict[int, dict[int, datetime.datetime]] = {}
    for f in (await db.execute(
        select(DocumentacionCodigoMedico).where(DocumentacionCodigoMedico.codigo_os_id.in_(ids))
    )).scalars().all():
        listas.setdefault(f.codigo_os_id, {})[f.nro_socio] = f.desde
    return listas


def _le_toca(alcance: str, lista: dict, cod_med, cargada: Optional[datetime.datetime]) -> bool:
    """`cargada`: cuándo se cargó la prestación; None = se está cargando ahora."""
    if alcance == TODOS:
        return True
    try:
        socio = int(cod_med)
    except (TypeError, ValueError):
        socio = None
    if alcance == EXCEPTO:
        return socio not in lista
    desde = lista.get(socio)
    return desde is not None and (cargada is None or cargada >= desde)


async def codigos_que_requieren(db: AsyncSession, cod_obr, codigos: Sequence[str], cod_med) -> set[str]:
    """De estos códigos, los que le exigen documentación a ese médico en esa obra social, en una
    prestación que se cargue ahora."""
    marcados = await _codigos_marcados(db, cod_obr, codigos)
    listas = await _listas(db, marcados)
    return {
        codigo for codigo, (par_id, alcance) in marcados.items()
        if _le_toca(alcance, listas.get(par_id, {}), cod_med, None)
    }


async def requiere_documentacion(
    db: AsyncSession, cod_obr, codigo: Optional[str], cod_med, prestacion_id: Optional[int] = None,
) -> bool:
    """`prestacion_id`: la prestación ya existe y cuenta su fecha de carga (alcance 'solo')."""
    if not codigo:
        return False
    marcados = await _codigos_marcados(db, cod_obr, [codigo])
    if codigo not in marcados:
        return False
    par_id, alcance = marcados[codigo]
    cargada = None
    if prestacion_id is not None and alcance == SOLO:
        cargada = (await db.execute(
            select(DetalleFacturacionCMC.created)
            .where(DetalleFacturacionCMC.id_detalle_prestaciones == prestacion_id)
        )).scalar()
    return _le_toca(alcance, (await _listas(db, marcados)).get(par_id, {}), cod_med, cargada)


async def exige(db: AsyncSession, detalle: DetalleFacturacionCMC) -> bool:
    return await requiere_documentacion(
        db, detalle.cod_obr, detalle.cod_nom, detalle.cod_med, detalle.id_detalle_prestaciones,
    )


async def exigen_de_una_obra(
    db: AsyncSession, cod_obr, filas: Sequence[tuple[int, Optional[str], Optional[int]]],
) -> set[int]:
    """De estas prestaciones de una obra social —(id, código, grupo_equipo_id)—, los ids de las
    que exigen documentación. El equipo de una cirugía no cuenta: la exige su cabeza."""
    marcados = await _codigos_marcados(db, cod_obr, {c for _, c, _ in filas if c})
    candidatas = {i: c for i, c, g in filas if c in marcados and not es_integrante_de_equipo(g, i)}
    exigen = set(candidatas)
    # Las de códigos que no son para todos dependen del médico y de cuándo se cargaron.
    restringidas = [i for i, c in candidatas.items() if marcados[c][1] != TODOS]
    if restringidas:
        listas = await _listas(db, marcados)
        M = DetalleFacturacionCMC
        for i, cod_med, cargada in (await db.execute(
            select(M.id_detalle_prestaciones, M.cod_med, M.created)
            .where(M.id_detalle_prestaciones.in_(restringidas))
        )).all():
            par_id, alcance = marcados[candidatas[i]]
            if not _le_toca(alcance, listas.get(par_id, {}), cod_med, cargada):
                exigen.discard(i)
    return exigen


# ── Lectura ───────────────────────────────────────────────────────────────────
async def listar(db: AsyncSession, detalle_id: int) -> list[DetalleDocumento]:
    return list((await db.execute(
        select(DetalleDocumento)
        .where(DetalleDocumento.detalle_id == detalle_id)
        .order_by(DetalleDocumento.posicion, DetalleDocumento.id)
    )).scalars().all())


async def contar(db: AsyncSession, detalle_ids: Sequence[int]) -> dict[int, int]:
    """Cantidad de documentos por prestación (sólo las que tienen alguno)."""
    if not detalle_ids:
        return {}
    filas = await db.execute(
        select(DetalleDocumento.detalle_id, func.count())
        .where(DetalleDocumento.detalle_id.in_(set(detalle_ids)))
        .group_by(DetalleDocumento.detalle_id)
    )
    return {i: n for i, n in filas.all()}


def estado_de(exige_doc: bool, cantidad: int) -> str:
    if not exige_doc:
        return NO_APLICA
    return COMPLETA if cantidad > 0 else FALTA


async def estado(db: AsyncSession, detalle: DetalleFacturacionCMC) -> str:
    n = (await contar(db, [detalle.id_detalle_prestaciones])).get(detalle.id_detalle_prestaciones, 0)
    return estado_de(await exige(db, detalle), n)


# ── Escritura en disco ────────────────────────────────────────────────────────
async def validar_archivos(archivos: Sequence[UploadFile], *, ya_hay: int = 0) -> list[UploadInfo]:
    """Valida cada archivo por su contenido real (no por lo que declara el cliente)."""
    archivos = [a for a in archivos if a is not None and (a.filename or "")]
    if ya_hay + len(archivos) > MAX_POR_PRESTACION:
        raise HTTPException(409, f"Una prestación admite hasta {MAX_POR_PRESTACION} documentos.")
    return [await validate_upload(a, EXTENSIONES, max_bytes=MAX_ARCHIVO_BYTES) for a in archivos]


def _escribir_sync(infos: Sequence[UploadInfo], cod_med: str) -> list[ArchivoEscrito]:
    destino_dir = os.path.join(UPLOAD_ROOT, "validaciones", str(cod_med))
    os.makedirs(destino_dir, exist_ok=True)
    escritos: list[ArchivoEscrito] = []
    try:
        for info in infos:
            destino = os.path.join(destino_dir, f"{uuid.uuid4().hex}{info.extension}")
            with open(destino, "wb") as f:
                f.write(info.data)
            escritos.append(ArchivoEscrito(
                path=destino.replace("\\", "/"),
                nombre_original=info.original_name[:255],
                content_type=info.content_type,
                size=info.size,
            ))
    except Exception:
        borrar_archivos(e.path for e in escritos)
        raise
    return escritos


async def escribir(infos: Sequence[UploadInfo], cod_med) -> list[ArchivoEscrito]:
    return await run_in_threadpool(_escribir_sync, infos, str(cod_med))


def borrar_archivos(paths) -> None:
    """Borra del disco lo que quedó sin fila (o la fila que se dio de baja). Nunca falla."""
    for p in paths:
        try:
            os.unlink(p)
        except OSError:
            pass


# ── Alta, reemplazo, baja y orden ─────────────────────────────────────────────
async def _siguiente_posicion(db: AsyncSession, detalle_id: int) -> int:
    ultima = (await db.execute(
        select(func.max(DetalleDocumento.posicion)).where(DetalleDocumento.detalle_id == detalle_id)
    )).scalar()
    return 0 if ultima is None else int(ultima) + 1


async def registrar(
    db: AsyncSession, detalle_id: int, escritos: Sequence[ArchivoEscrito], origen: str, subido_por,
) -> list[DetalleDocumento]:
    """Inserta las filas de lo ya escrito. Sin commit: va en la transacción de quien llama."""
    assert origen in ORIGENES
    posicion = await _siguiente_posicion(db, detalle_id)
    filas = []
    for i, e in enumerate(escritos):
        fila = DetalleDocumento(
            detalle_id=detalle_id, posicion=posicion + i, path=e.path,
            nombre_original=e.nombre_original, content_type=e.content_type, size=e.size,
            origen=origen, subido_por=str(subido_por)[:30] if subido_por is not None else None,
        )
        db.add(fila)
        filas.append(fila)
    await db.flush()
    return filas


async def agregar(
    db: AsyncSession, detalle: DetalleFacturacionCMC, archivos: Sequence[UploadFile], origen: str, subido_por,
) -> list[DetalleDocumento]:
    """Valida, escribe, registra y confirma. Si algo falla, no queda nada en disco."""
    ya_hay = len(await listar(db, detalle.id_detalle_prestaciones))
    infos = await validar_archivos(archivos, ya_hay=ya_hay)
    if not infos:
        raise HTTPException(422, "No se recibió ningún archivo.")
    escritos = await escribir(infos, detalle.cod_med)
    try:
        filas = await registrar(db, detalle.id_detalle_prestaciones, escritos, origen, subido_por)
        await historial.registrar(db, [
            historial.evento(
                detalle, historial.DOCUMENTO_AGREGADO,
                contexto=historial.contexto_de(detalle, documento_id=f.id, archivo=f.nombre_original),
            )
            for f in filas
        ])
        await db.commit()
    except Exception:
        await db.rollback()
        borrar_archivos(e.path for e in escritos)
        raise
    return filas


async def _documento(db: AsyncSession, detalle_id: int, doc_id: int) -> DetalleDocumento:
    doc = await db.get(DetalleDocumento, doc_id)
    if doc is None or doc.detalle_id != detalle_id:
        raise HTTPException(404, "El documento no existe en esta prestación.")
    return doc


async def reemplazar(
    db: AsyncSession, detalle: DetalleFacturacionCMC, doc_id: int, archivo: UploadFile, origen: str, subido_por,
) -> DetalleDocumento:
    """Cambia el archivo de un documento conservando su lugar en el orden."""
    doc = await _documento(db, detalle.id_detalle_prestaciones, doc_id)
    (info,) = await validar_archivos([archivo])
    (escrito,) = await escribir([info], detalle.cod_med)
    anterior = doc.path
    try:
        await historial.registrar(db, [historial.evento(
            detalle, historial.DOCUMENTO_REEMPLAZADO,
            cambios={"archivo": [doc.nombre_original, escrito.nombre_original]},
            contexto=historial.contexto_de(detalle, documento_id=doc.id),
        )])
        doc.path, doc.nombre_original = escrito.path, escrito.nombre_original
        doc.content_type, doc.size = escrito.content_type, escrito.size
        doc.origen = origen
        doc.subido_por = str(subido_por)[:30] if subido_por is not None else None
        await db.commit()
    except Exception:
        await db.rollback()
        borrar_archivos([escrito.path])
        raise
    borrar_archivos([anterior])
    return doc


async def eliminar(
    db: AsyncSession, detalle: DetalleFacturacionCMC, doc_id: int, *, es_medico: bool,
) -> None:
    """Da de baja un documento.

    El médico no puede dejar sin documentos una prestación que los exige (la validó con
    ellos). El Colegio sí, y en ese caso la prestación vuelve a «sin auditar»: lo auditado ya
    no es lo que hay.
    """
    doc = await _documento(db, detalle.id_detalle_prestaciones, doc_id)
    restantes = len(await listar(db, detalle.id_detalle_prestaciones)) - 1
    exigida = await exige(db, detalle)
    eventos = [historial.evento(
        detalle, historial.DOCUMENTO_QUITADO,
        contexto=historial.contexto_de(detalle, documento_id=doc.id, archivo=doc.nombre_original),
    )]
    if exigida and restantes == 0:
        if es_medico:
            raise HTTPException(409, "Tiene que quedar al menos un documento.")
        if detalle.revisado:
            eventos.append(historial.evento(
                detalle, historial.DESAUDITADA, motivo_texto="Se quitó el último documento.",
            ))
        detalle.revisado = False
    await historial.registrar(db, eventos)
    path = doc.path
    await db.delete(doc)
    await db.commit()
    borrar_archivos([path])


async def reordenar(db: AsyncSession, detalle_id: int, ids: Sequence[int]) -> list[DetalleDocumento]:
    """`ids` es el orden nuevo y tiene que traer todos los documentos de la prestación."""
    actuales = await listar(db, detalle_id)
    if sorted(ids) != sorted(d.id for d in actuales):
        raise HTTPException(422, "La lista tiene que incluir exactamente los documentos de la prestación.")
    por_id = {d.id: d for d in actuales}
    for pos, i in enumerate(ids):
        por_id[i].posicion = pos
    await db.commit()
    return await listar(db, detalle_id)


# ── En bloque (listados) ──────────────────────────────────────────────────────
async def por_detalle(db: AsyncSession, detalle_ids: Sequence[int]) -> dict[int, list[DetalleDocumento]]:
    """Documentos de varias prestaciones, ordenados, agrupados por prestación."""
    if not detalle_ids:
        return {}
    filas = (await db.execute(
        select(DetalleDocumento)
        .where(DetalleDocumento.detalle_id.in_(set(detalle_ids)))
        .order_by(DetalleDocumento.detalle_id, DetalleDocumento.posicion, DetalleDocumento.id)
    )).scalars().all()
    out: dict[int, list[DetalleDocumento]] = {}
    for d in filas:
        out.setdefault(d.detalle_id, []).append(d)
    return out


def es_integrante_de_equipo(grupo_equipo_id, propio_id) -> bool:
    """Ayudante, pediatra o gastos de una cirugía: apuntan a su cabeza (`grupo_equipo_id`). Los
    documentos son los de la cabeza (la orden de la práctica), así que ellos no los exigen aparte."""
    return grupo_equipo_id is not None and int(grupo_equipo_id) != int(propio_id)


async def exigen_en_bloque(db: AsyncSession, filas: Sequence[DetalleFacturacionCMC]) -> set[int]:
    """Ids de las prestaciones (de estas filas) que exigen documentación, sean de una o varias
    obras sociales."""
    por_os: dict[str, list[tuple[int, Optional[str], Optional[int]]]] = {}
    for f in filas:
        por_os.setdefault(str(f.cod_obr), []).append(
            (f.id_detalle_prestaciones, f.cod_nom, f.grupo_equipo_id)
        )
    exigen: set[int] = set()
    for os_nro, grupo in por_os.items():
        exigen |= await exigen_de_una_obra(db, os_nro, grupo)
    return exigen


def doc_out(d: DetalleDocumento) -> dict:
    """Un documento como lo consume el front. `url` pide token: se abre con `abrirAdjunto()`."""
    from app.common.files import url_archivo
    return {
        "id": d.id, "nombre": d.nombre_original, "url": url_archivo(d.path),
        "content_type": d.content_type, "size": d.size, "origen": d.origen,
        "posicion": d.posicion, "created_at": d.created_at,
    }
