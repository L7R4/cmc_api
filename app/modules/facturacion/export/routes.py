"""Endpoints de exportación (detalle + carátula) y de presets guardados.

Montado bajo el mismo prefix `/facturacion` que el resto del módulo (ver
`app/api/routes.py`) — no bajo `/exports`, porque depende de la lógica de
`facturacion.service` (`periodo_label`, constantes de tipo) y de su propio
scope; colgarlo de `exports` obligaría a un import cruzado entre módulos que
hoy no existe.
"""
import datetime
import logging
import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import get_current_user
from app.auth.ownership import socio_objetivo
from app.db.database import get_db
from app.db.models import ExportPreset, FacturacionCMC
from app.modules.facturacion import documentacion as documentacion_mod
from app.modules.facturacion.export import armado as armado_mod
from app.modules.facturacion.export import caratula as caratula_mod
from app.modules.facturacion.export import datos as datos_mod
from app.modules.facturacion.export import documentacion as documentacion_pdf
from app.modules.facturacion.export import encabezado as encabezado_mod
from app.modules.facturacion.export import excel as excel_mod
from app.modules.facturacion.export import pdf as pdf_mod
from app.modules.facturacion.export import boreal_xlsx as boreal_xlsx_mod
from app.modules.facturacion.export import dasuten_txt as dasuten_txt_mod
from app.modules.facturacion.export import omint_xlsx as omint_xlsx_mod
from app.modules.facturacion.export import osseg_xlsx as osseg_xlsx_mod
from app.modules.facturacion.export import unne_txt as unne_txt_mod
from app.modules.facturacion.export.schemas import (
    COLUMNAS_DEFAULT,
    COLUMNAS_DEFAULT_POR_MEDICO,
    AgrupacionExport,
    ColumnaExport,
    DireccionExport,
    DocumentacionExport,
    ExportOpciones,
    OrdenAlfabeticoExport,
    OrdenExport,
    PresetIn,
    PresetOut,
    TipoPrestacion,
)
from app.modules.facturacion.service import FACTURA_ESTADOS_CERRADOS

router = APIRouter()
logger = logging.getLogger(__name__)


async def _resolver_opciones(
    preset_id: Optional[int] = Query(None, description="Ignora el resto de los parámetros si viene"),
    orden: OrdenExport = Query("nombre_socio"),
    direccion: DireccionExport = Query("asc"),
    agrupar_equipo: bool = Query(True),
    orden_honorarios: OrdenAlfabeticoExport = Query("medico"),
    orden_sanatorio: OrdenAlfabeticoExport = Query("medico"),
    agrupacion: AgrupacionExport = Query("todo_junto"),
    columnas: Optional[list[ColumnaExport]] = Query(None),
    fecha_desde: Optional[datetime.date] = Query(None),
    fecha_hasta: Optional[datetime.date] = Query(None),
    id_especialidad: Optional[int] = Query(None),
    cod_medicos: Optional[list[str]] = Query(None),
    revisado: Optional[bool] = Query(None),
    tipos: Optional[list[TipoPrestacion]] = Query(None),
    documentacion: Optional[DocumentacionExport] = Query(None),
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
) -> ExportOpciones:
    if preset_id is not None:
        preset = await db.get(ExportPreset, preset_id)
        if preset is None or preset.usuario != str(user["nro_socio"]):
            raise HTTPException(404, "Preset no encontrado")
        if preset.tipo_documento != "detalle":
            raise HTTPException(422, "Ese preset es de la vista del listado, no del exportable")
        return ExportOpciones(**preset.opciones)

    return ExportOpciones(
        orden=orden, direccion=direccion, agrupar_equipo=agrupar_equipo,
        orden_honorarios=orden_honorarios, orden_sanatorio=orden_sanatorio, agrupacion=agrupacion, columnas=columnas or list(COLUMNAS_DEFAULT),
        fecha_desde=fecha_desde, fecha_hasta=fecha_hasta, id_especialidad=id_especialidad,
        cod_medicos=cod_medicos, revisado=revisado, tipos=tipos, documentacion=documentacion,
    )


async def _resolver_opciones_medico(
    preset_id: Optional[int] = Query(None, description="Ignora el resto de los parámetros si viene"),
    orden: OrdenExport = Query("nombre_socio"),
    direccion: DireccionExport = Query("asc"),
    agrupar_equipo: bool = Query(True),
    orden_honorarios: OrdenAlfabeticoExport = Query("medico"),
    orden_sanatorio: OrdenAlfabeticoExport = Query("medico"),
    agrupacion: AgrupacionExport = Query("todo_junto"),
    columnas: Optional[list[ColumnaExport]] = Query(None),
    fecha_desde: Optional[datetime.date] = Query(None),
    fecha_hasta: Optional[datetime.date] = Query(None),
    id_especialidad: Optional[int] = Query(None),
    cod_medicos: Optional[list[str]] = Query(None),
    revisado: Optional[bool] = Query(None),
    tipos: Optional[list[TipoPrestacion]] = Query(None),
    documentacion: Optional[DocumentacionExport] = Query(None),
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
) -> ExportOpciones:
    """Mismos parámetros que `_resolver_opciones`, pero para "Detalle por
    médico": ese export cruza obras sociales en vez de médicos (una sola
    factura tiene una única OS), así que el default de columnas es otro —
    ver `COLUMNAS_DEFAULT_POR_MEDICO`. Un preset guardado, si viene, pisa
    igual que en el otro export."""
    if preset_id is not None:
        preset = await db.get(ExportPreset, preset_id)
        if preset is None or preset.usuario != str(user["nro_socio"]):
            raise HTTPException(404, "Preset no encontrado")
        if preset.tipo_documento != "detalle":
            raise HTTPException(422, "Ese preset es de la vista del listado, no del exportable")
        return ExportOpciones(**preset.opciones)

    return ExportOpciones(
        orden=orden, direccion=direccion, agrupar_equipo=agrupar_equipo,
        orden_honorarios=orden_honorarios, orden_sanatorio=orden_sanatorio, agrupacion=agrupacion, columnas=columnas or list(COLUMNAS_DEFAULT_POR_MEDICO),
        fecha_desde=fecha_desde, fecha_hasta=fecha_hasta, id_especialidad=id_especialidad,
        cod_medicos=cod_medicos, revisado=revisado, tipos=tipos, documentacion=documentacion,
    )


@router.get("/facturas/{id}/export/detalle.pdf")
async def export_detalle_pdf(
    id: int, opciones: ExportOpciones = Depends(_resolver_opciones), db: AsyncSession = Depends(get_db),
):
    t0 = time.perf_counter()
    factura = await datos_mod.obtener_factura(db, id)
    filas = await datos_mod.obtener_filas_export(db, factura, opciones)
    armado = armado_mod.armar(filas, opciones)
    encabezado = await encabezado_mod.construir_encabezado(db, factura)
    contenido = await run_in_threadpool(
        pdf_mod.build_pdf_detalle, armado, opciones, encabezado,
    )
    logger.info(
        "export detalle.pdf factura=%s filas=%s tiempo=%.2fs", id, len(filas), time.perf_counter() - t0,
    )
    return Response(
        content=contenido, media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="detalle_factura_{id}.pdf"'},
    )


@router.get("/facturas/{id}/export/documentacion.pdf")
async def export_documentacion_pdf(
    id: int, opciones: ExportOpciones = Depends(_resolver_opciones), db: AsyncSession = Depends(get_db),
):
    """Un PDF con la documentación digital de la factura: los médicos de la A a la Z y, de cada
    uno, sus documentos en el mismo orden que el detalle. Usa sólo las opciones de ORDEN de la
    vista: los filtros no cuentan, es la documentación de toda la factura.

    Mientras haya prestaciones que exigen documentación y no la tienen, o no están auditadas,
    responde 409 con los contadores y no genera nada."""
    t0 = time.perf_counter()
    factura = await datos_mod.obtener_factura(db, id)
    if not await documentacion_mod.obra_social_con_documentacion(db, factura.cod_obr):
        raise HTTPException(409, "La obra social de esta factura no tiene la documentación digital habilitada.")

    sin_filtros = opciones.model_copy(update={
        "fecha_desde": None, "fecha_hasta": None, "id_especialidad": None, "cod_medicos": None,
        "revisado": None, "tipos": None, "documentacion": None,
    })
    filas = await datos_mod.obtener_filas_export(db, factura, sin_filtros)

    pendientes = documentacion_pdf.pendientes_de(filas)
    if pendientes:
        raise HTTPException(409, {
            "mensaje": "Todavía hay prestaciones sin su documentación o sin auditar.",
            "sin_documentos": pendientes.sin_documentos,
            "sin_auditar": pendientes.sin_auditar,
        })

    ordenadas = documentacion_pdf.filas_en_orden_del_detalle(filas, sin_filtros)
    docs = await documentacion_mod.por_detalle(db, [f.id for f in ordenadas if documentacion_pdf.entran_al_pdf(f)])
    grupos = documentacion_pdf.agrupar_por_medico(ordenadas, docs)
    if not grupos:
        raise HTTPException(409, "La factura no tiene documentos para exportar.")
    try:
        contenido = await run_in_threadpool(documentacion_pdf.build_pdf_documentacion, grupos)
    except documentacion_pdf.DocumentoIlegible as e:
        raise HTTPException(422, f"No se pudo armar el PDF: {e}")
    logger.info(
        "export documentacion.pdf factura=%s medicos=%s tiempo=%.2fs", id, len(grupos), time.perf_counter() - t0,
    )
    return Response(
        content=contenido, media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="documentacion_factura_{id}.pdf"'},
    )


@router.get("/facturas/{id}/export/detalle.xlsx")
async def export_detalle_xlsx(
    id: int, opciones: ExportOpciones = Depends(_resolver_opciones), db: AsyncSession = Depends(get_db),
):
    t0 = time.perf_counter()
    factura = await datos_mod.obtener_factura(db, id)
    filas = await datos_mod.obtener_filas_export(db, factura, opciones)
    armado = armado_mod.armar(filas, opciones)
    encabezado = await encabezado_mod.construir_encabezado(db, factura)
    contenido = await run_in_threadpool(excel_mod.build_excel_detalle, armado, opciones, encabezado)
    logger.info(
        "export detalle.xlsx factura=%s filas=%s tiempo=%.2fs", id, len(filas), time.perf_counter() - t0,
    )
    return Response(
        content=contenido,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="detalle_factura_{id}.xlsx"'},
    )


@router.get("/facturas/{id}/export/boreal.xlsx")
async def export_boreal_xlsx(id: int, db: AsyncSession = Depends(get_db)):
    """Plano de Boreal (O.S. 285) en Excel — ver `boreal_xlsx`."""
    t0 = time.perf_counter()
    factura = await datos_mod.obtener_factura(db, id)
    plano = await boreal_xlsx_mod.generar(db, factura)
    logger.info(
        "export boreal.xlsx factura=%s filas=%s tiempo=%.2fs", id, plano.filas, time.perf_counter() - t0,
    )
    return Response(
        content=plano.contenido,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{plano.nombre_archivo}"'},
    )


@router.get("/facturas/{id}/export/omint.xlsx")
async def export_omint_xlsx(id: int, db: AsyncSession = Depends(get_db)):
    """Plano de OMINT (O.S. 243) en Excel — ver `omint_xlsx`."""
    t0 = time.perf_counter()
    factura = await datos_mod.obtener_factura(db, id)
    plano = await omint_xlsx_mod.generar(db, factura)
    logger.info(
        "export omint.xlsx factura=%s filas=%s tiempo=%.2fs", id, plano.filas, time.perf_counter() - t0,
    )
    return Response(
        content=plano.contenido,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{plano.nombre_archivo}"'},
    )


@router.get("/facturas/{id}/export/osseg.xlsx")
async def export_osseg_xlsx(id: int, db: AsyncSession = Depends(get_db)):
    """Plano de OSSEG (O.S. 426) en Excel — ver `osseg_xlsx`."""
    t0 = time.perf_counter()
    factura = await datos_mod.obtener_factura(db, id)
    plano = await osseg_xlsx_mod.generar(db, factura)
    logger.info(
        "export osseg.xlsx factura=%s filas=%s tiempo=%.2fs", id, plano.filas, time.perf_counter() - t0,
    )
    return Response(
        content=plano.contenido,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{plano.nombre_archivo}"'},
    )


@router.get("/facturas/{id}/export/dasuten.txt")
async def export_dasuten_txt(id: int, db: AsyncSession = Depends(get_db)):
    """TXT de prestaciones de DASUTEN (O.S. 137) — ver `dasuten_txt`."""
    t0 = time.perf_counter()
    factura = await datos_mod.obtener_factura(db, id)
    txt = await dasuten_txt_mod.generar(db, factura)
    logger.info(
        "export dasuten.txt factura=%s lineas=%s tiempo=%.2fs", id, txt.lineas, time.perf_counter() - t0,
    )
    return Response(
        content=txt.contenido, media_type="text/plain; charset=iso-8859-1",
        headers={"Content-Disposition": f'attachment; filename="{txt.nombre_archivo}"'},
    )


@router.get("/facturas/{id}/export/unne.txt")
async def export_unne_txt(
    id: int,
    tipo: Optional[str] = Query(None, description="Tipo de factura; si falta se usa el de la cabecera"),
    nro_factura: Optional[str] = Query(None, description="Nº de factura; si falta se usa el de la cabecera"),
    db: AsyncSession = Depends(get_db),
):
    """TXT de facturación de UNNE (O.S. 81) — ver `unne_txt`."""
    t0 = time.perf_counter()
    factura = await datos_mod.obtener_factura(db, id)
    txt = await unne_txt_mod.generar(db, factura, tipo, nro_factura)
    logger.info(
        "export unne.txt factura=%s lineas=%s tiempo=%.2fs", id, txt.lineas, time.perf_counter() - t0,
    )
    return Response(
        content=txt.contenido, media_type="text/plain; charset=iso-8859-1",
        headers={"Content-Disposition": f'attachment; filename="{txt.nombre_archivo}"'},
    )


async def _factura_para_caratula(db: AsyncSession, factura_id: int) -> FacturacionCMC:
    """La carátula es la presentación ante la obra social: sólo sale de una factura cerrada.
    Cada complementaria es su propia cabecera, así que se mira el estado de la pedida."""
    factura = await datos_mod.obtener_factura(db, factura_id)
    if factura.estado not in FACTURA_ESTADOS_CERRADOS:
        raise HTTPException(
            409, "No se puede exportar la carátula: la factura todavía no está cerrada.",
        )
    return factura


@router.get("/facturas/{id}/export/caratula.pdf")
async def export_caratula_pdf(id: int, db: AsyncSession = Depends(get_db)):
    """Sin filtros: la carátula representa el total legal de la factura completa,
    no un subconjunto — a diferencia del detalle, no toma `ExportOpciones` de
    orden/agrupación/filtros."""
    t0 = time.perf_counter()
    factura = await _factura_para_caratula(db, id)
    opciones = ExportOpciones()
    filas = await datos_mod.obtener_filas_export(db, factura, opciones)
    armado = armado_mod.armar(filas, opciones)
    ctx = await caratula_mod.construir_contexto(db, factura, armado)
    contenido = await run_in_threadpool(caratula_mod.build_pdf_caratula, ctx)
    logger.info("export caratula.pdf factura=%s filas=%s tiempo=%.2fs", id, len(filas), time.perf_counter() - t0)
    return Response(
        content=contenido, media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="caratula_factura_{id}.pdf"'},
    )


@router.get("/facturas/{id}/export/caratula.xlsx")
async def export_caratula_xlsx(id: int, db: AsyncSession = Depends(get_db)):
    t0 = time.perf_counter()
    factura = await _factura_para_caratula(db, id)
    opciones = ExportOpciones()
    filas = await datos_mod.obtener_filas_export(db, factura, opciones)
    armado = armado_mod.armar(filas, opciones)
    ctx = await caratula_mod.construir_contexto(db, factura, armado)
    contenido = await run_in_threadpool(caratula_mod.build_excel_caratula, ctx)
    logger.info("export caratula.xlsx factura=%s filas=%s tiempo=%.2fs", id, len(filas), time.perf_counter() - t0)
    return Response(
        content=contenido,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="caratula_factura_{id}.xlsx"'},
    )


# ── Detalle por médico (cruza obras sociales) ───────────────────────────────

def _validar_periodo(periodo: str) -> str:
    periodo = periodo.strip()
    if not (len(periodo) == 6 and periodo.isdigit()):
        raise HTTPException(422, "El período va en formato AAAAMM (ej. 202607).")
    return periodo


async def _export_detalle_medico(
    nro_socio: int, periodo: str, opciones: ExportOpciones,
    user: dict, db: AsyncSession, builder, media_type: str, ext: str,
):
    periodo = _validar_periodo(periodo)
    # Mismo control de propiedad que la pantalla: sin `medico:leer`, un prestador
    # sólo puede exportar lo suyo; pedir otro socio da 403.
    socio = str(socio_objetivo(user, nro_socio))
    t0 = time.perf_counter()
    filas = await datos_mod.obtener_filas_export_por_medico(db, socio, periodo, opciones)
    armado = armado_mod.armar(filas, opciones)
    encabezado = await encabezado_mod.construir_encabezado_por_medico(db, socio, periodo)
    contenido = await run_in_threadpool(builder, armado, opciones, encabezado)
    logger.info(
        "export detalle_medico.%s socio=%s periodo=%s filas=%s tiempo=%.2fs",
        ext, socio, periodo, len(filas), time.perf_counter() - t0,
    )
    return Response(
        content=contenido, media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="detalle_medico_{socio}_{periodo}.{ext}"'},
    )


@router.get("/medico/{nro_socio}/export/detalle.pdf")
async def export_detalle_medico_pdf(
    nro_socio: int,
    periodo: str = Query(..., description="Período AAAAMM"),
    opciones: ExportOpciones = Depends(_resolver_opciones_medico),
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    return await _export_detalle_medico(
        nro_socio, periodo, opciones, user, db,
        pdf_mod.build_pdf_detalle, "application/pdf", "pdf",
    )


@router.get("/medico/{nro_socio}/export/detalle.xlsx")
async def export_detalle_medico_xlsx(
    nro_socio: int,
    periodo: str = Query(..., description="Período AAAAMM"),
    opciones: ExportOpciones = Depends(_resolver_opciones_medico),
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    return await _export_detalle_medico(
        nro_socio, periodo, opciones, user, db,
        excel_mod.build_excel_detalle,
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xlsx",
    )


# ── Presets ───────────────────────────────────────────────────────────────

@router.get("/export-presets", response_model=list[PresetOut])
async def listar_presets(
    tipo_documento: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db), user=Depends(get_current_user),
):
    stmt = select(ExportPreset).where(ExportPreset.usuario == str(user["nro_socio"]))
    if tipo_documento:
        stmt = stmt.where(ExportPreset.tipo_documento == tipo_documento)
    stmt = stmt.order_by(ExportPreset.created_at.desc())
    return (await db.execute(stmt)).scalars().all()


@router.post("/export-presets", response_model=PresetOut, status_code=201)
async def crear_preset(
    payload: PresetIn, db: AsyncSession = Depends(get_db), user=Depends(get_current_user),
):
    preset = ExportPreset(
        usuario=str(user["nro_socio"]), nombre=payload.nombre,
        tipo_documento=payload.tipo_documento,
        opciones=payload.opciones,
    )
    db.add(preset)
    await db.commit()
    await db.refresh(preset)
    return preset


@router.delete("/export-presets/{preset_id}", status_code=204)
async def eliminar_preset(
    preset_id: int, db: AsyncSession = Depends(get_db), user=Depends(get_current_user),
):
    preset = await db.get(ExportPreset, preset_id)
    if preset is None or preset.usuario != str(user["nro_socio"]):
        raise HTTPException(404, "Preset no encontrado")
    await db.delete(preset)
    await db.commit()
