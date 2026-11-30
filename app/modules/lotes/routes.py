from decimal import ROUND_HALF_UP, Decimal
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import String, case, cast, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.common.files import url_archivo
from app.db.database import get_db
from app.db.models import (
    Ajuste,
    DetalleFacturacionCMC,
    FacturacionCMC,
    Liquidacion,
    LoteAjuste,
    Pago,
)
from app.db.models.catalogs import ObrasSociales
from app.db.models.medico import ListadoMedico
from app.modules.liquidacion.service import (
    aplicar_porcentaje_a_lote,
    factura_habilita_lote,
    factura_pagada as _factura_pagada,
    recalcular_totales_de_liquidacion,
    repartir_honorarios_gastos,
    restaurar_ajustes_facturados,
    to_dec,
    validar_porcentaje_pago,
)
from app.modules.deducciones.service import generar_y_recalcular_porcentuales
from app.modules.lotes.factura_refact import borrar_carpeta_lote
from app.modules.lotes.schemas import (
    AjusteCreate,
    AjusteRead,
    AjusteUpdate,
    LoteAjusteCreate,
    LoteAjusteRead,
    LoteCambiarEstadoPayload,
    LoteListaRow,
    LoteRefacturacionCreate,
    LoteSinFacturaCreate,
    PrestacionCMCSearchRow,
)

router = APIRouter()


# ================================================
# Helper: recalcular totales del lote
# ================================================
async def recalcular_totales_lote(db: AsyncSession, lote_id: int) -> None:
    res = await db.execute(
        select(
            func.coalesce(func.sum(case((Ajuste.tipo == "d", Ajuste.honorarios + Ajuste.gastos), else_=0)), 0).label("debitos"),
            func.coalesce(func.sum(case((Ajuste.tipo == "c", Ajuste.honorarios + Ajuste.gastos), else_=0)), 0).label("creditos"),
        ).where(Ajuste.lote_id == lote_id)
    )
    row = res.first()
    lote = await db.get(LoteAjuste, lote_id)
    if lote:
        lote.total_debitos = Decimal(str(row.debitos or 0))
        lote.total_creditos = Decimal(str(row.creditos or 0))
    await db.flush()


def _build_ajuste_read(ajuste: Ajuste, cmc_det=None, medico=None) -> AjusteRead:
    return AjusteRead(
        id=ajuste.id,
        lote_id=ajuste.lote_id,
        tipo=ajuste.tipo,
        medico_id=ajuste.medico_id,
        obra_social_id=ajuste.obra_social_id,
        honorarios=ajuste.honorarios,
        gastos=ajuste.gastos,
        total=ajuste.honorarios + ajuste.gastos,
        observacion=ajuste.observacion,
        id_atencion=ajuste.id_atencion,
        origen=ajuste.origen,
        porcentaje_pago=ajuste.porcentaje_pago,
        created_at=ajuste.created_at,
        nombre_afiliado=cmc_det.nom_ape_p if cmc_det else None,
        nombre_prestador=medico.NOMBRE if medico else None,
        nro_socio=medico.NRO_SOCIO if medico else None,
        # nro_orden es BIGINT en detalle_facturacion: el driver lo devuelve int aunque el
        # modelo diga String, y AjusteRead lo declara str (daba error 500 al cargar el ajuste).
        nro_consulta=str(cmc_det.nro_orden) if cmc_det and cmc_det.nro_orden is not None else None,
        tpo_funcion=cmc_det.tpo_funcion if cmc_det else None,
        codigo_prestacion=str(cmc_det.cod_nom) if cmc_det and cmc_det.cod_nom is not None else None,
        fecha_prestacion=str(cmc_det.fecha_practica) if cmc_det and cmc_det.fecha_practica else None,
    )


def _lote_with_ajustes(
    lote: LoteAjuste,
    ajuste_rows=None,
    obra_social_nombre: Optional[str] = None,
    factura: Optional[FacturacionCMC] = None,
    factura_en_pago: Optional[bool] = None,
    factura_pagada: Optional[bool] = None,
) -> LoteAjusteRead:
    if ajuste_rows is not None:
        ajustes = [_build_ajuste_read(a, cmc, med) for a, cmc, med in ajuste_rows]
    else:
        ajustes = [AjusteRead.model_validate(a) for a in (lote.ajustes or [])]
    return LoteAjusteRead(
        id=lote.id,
        obra_social_id=lote.obra_social_id,
        obra_social_nombre=obra_social_nombre,
        factura_id=lote.factura_id,
        nro_factura=factura.nro_factura if factura else None,
        factura_version=factura.version if factura else None,
        refact_tipo_factura=lote.refact_tipo_factura,
        refact_nro_factura=lote.refact_nro_factura,
        refact_documento_url=url_archivo(lote.refact_documento_path),
        refact_documento_nombre=lote.refact_documento_nombre,
        factura_en_pago=factura_en_pago,
        factura_pagada=factura_pagada,
        mes_periodo=lote.mes_periodo,
        anio_periodo=lote.anio_periodo,
        tipo=lote.tipo,
        snap_origen_id=lote.snap_origen_id,
        estado=lote.estado,
        pago_id=lote.pago_id,
        total_debitos=lote.total_debitos,
        total_creditos=lote.total_creditos,
        created_at=lote.created_at,
        ajustes=ajustes,
    )


def _porcentaje_del_item(valor) -> Decimal:
    """El porcentaje de pago de un ítem (de cualquier lote, con o sin factura): 0,01 a 200, y 100 si no se manda.

    Es propio de cada ítem y NO se toma del que tenga la factura en el pago: al pasar el lote al pago el ítem se
    multiplica por el suyo."""
    if valor is None:
        return Decimal("100.00")
    return validar_porcentaje_pago(valor)


def _exigir_importe_tras_porcentaje(honorarios, gastos, porcentaje: Decimal) -> None:
    """422 si con su % de pago el ítem queda en $0,00 al entrar al pago: el % se aplica a honorarios y gastos por
    separado y redondea al centavo (como _aplicar_porcentaje_a_ajustes), así que un ítem chico con un % chico se
    borraba sin aviso (H-009)."""
    q = Decimal("0.01")
    h = (Decimal(honorarios or 0) * porcentaje / 100).quantize(q, ROUND_HALF_UP)
    g = (Decimal(gastos or 0) * porcentaje / 100).quantize(q, ROUND_HALF_UP)
    if h + g <= 0:
        raise HTTPException(
            422,
            f"Con el {porcentaje.normalize():f} % de pago este ítem queda en $0,00 al entrar al pago. "
            "Subí el importe o el porcentaje.",
        )


async def _validar_ajuste(
    db: AsyncSession,
    lote: LoteAjuste,
    *,
    tipo: str,
    honorarios: Decimal,
    gastos: Decimal,
    id_atencion: Optional[int],
    medico_id: Optional[int],
    ajuste_id: Optional[int] = None,
    debito_anterior: Decimal = Decimal("0"),
    confirmar_exceso: bool = False,
) -> None:
    """Reglas de un ajuste (422 si no se cumplen). `ajuste_id` es el que se está editando.

    - El importe (honorarios + gastos) no puede ser 0.
    - Si apunta a una prestación: tiene que ser de la obra social del lote y de su factura
      (o de su período, si el lote no tiene factura), estar cerrada o liquidada, y el médico
      indicado, si se manda, tiene que ser el de la prestación.
    - Se pueden cargar varios débitos o créditos sobre la misma prestación. Si lo debitado en
      total (débitos menos créditos ya cargados) pasa de su importe, no se bloquea: se avisa
      con un 409 `debito_supera_importe` y se guarda al reenviar con `confirmar_exceso`. Sólo
      se avisa cuando el débito del ítem sube (`debito_anterior` es lo que ya debitaba el que
      se edita): cambiar el motivo o el % de un ítem excedido no vuelve a preguntar.
    """
    if (honorarios or Decimal("0")) + (gastos or Decimal("0")) <= 0:
        raise HTTPException(422, "El importe del ajuste no puede ser 0: cargá honorarios o gastos.")
    if not id_atencion:
        return

    det = await db.get(DetalleFacturacionCMC, id_atencion)
    if not det:
        raise HTTPException(404, f"No existe la prestación {id_atencion}")
    if str(det.cod_obr) != str(lote.obra_social_id):
        raise HTTPException(422, f"La prestación {id_atencion} es de otra obra social ({det.cod_obr}), no de la del lote ({lote.obra_social_id}).")
    if lote.factura_id:
        factura = await db.get(FacturacionCMC, lote.factura_id)
        if factura and (str(det.periodo) != str(factura.periodo) or det.version != factura.version):
            raise HTTPException(422, f"La prestación {id_atencion} no es de la factura {factura.nro_factura} de este lote.")
    elif str(det.periodo) != f"{lote.anio_periodo}{lote.mes_periodo:02d}":
        raise HTTPException(422, f"La prestación {id_atencion} es del período {det.periodo}, no del {lote.anio_periodo}{lote.mes_periodo:02d} del lote.")
    if det.estado not in ("C", "L"):
        raise HTTPException(422, f"La prestación {id_atencion} está en estado '{det.estado}': solo se debitan las cerradas o liquidadas.")

    medico_prestacion = (await db.execute(
        select(ListadoMedico.ID).where(ListadoMedico.NRO_SOCIO == int(det.cod_med)).limit(1)
    )).scalar_one_or_none()
    if medico_id is not None and medico_prestacion is not None and int(medico_id) != int(medico_prestacion):
        raise HTTPException(422, f"El médico indicado no es el de la prestación {id_atencion} (socio {det.cod_med}).")

    debito = (honorarios or Decimal("0")) + (gastos or Decimal("0"))
    if tipo == "d" and debito > debito_anterior and not confirmar_exceso:
        stmt = select(
            func.coalesce(func.sum(case((Ajuste.tipo == "d", Ajuste.honorarios + Ajuste.gastos), else_=0)), 0),
            func.coalesce(func.sum(case((Ajuste.tipo == "c", Ajuste.honorarios + Ajuste.gastos), else_=0)), 0),
        ).where(Ajuste.id_atencion == id_atencion)
        if ajuste_id is not None:
            stmt = stmt.where(Ajuste.id != ajuste_id)
        deb, cred = (await db.execute(stmt)).one()
        ya_debitado = Decimal(str(deb)) - Decimal(str(cred))
        nuevo = ya_debitado + debito
        importe = Decimal(str(det.importe_total or 0))
        if nuevo > importe:
            raise HTTPException(409, {
                "codigo": "debito_supera_importe",
                "mensaje": (
                    f"Los débitos sobre la prestación {id_atencion} sumarían ${nuevo:,.2f} y superan su importe de "
                    f"${importe:,.2f} (ya hay ${ya_debitado:,.2f} debitado)."
                ),
            })


def _precarga_del_debito(det: DetalleFacturacionCMC) -> tuple[Decimal, Decimal]:
    """(honorarios, gastos) con que la pantalla precarga un débito: suman el importe de la prestación.

    Las columnas de detalle_facturacion son el valor de UNA unidad y sin coseguro (y el ayudante
    cobra de la suya), así que se reparten como en la liquidación y la diferencia con
    `importe_total`, que es contra lo que se compara el débito, va a la parte más grande.
    """
    importe = to_dec(det.importe_total)
    if importe <= 0:
        return Decimal("0.00"), Decimal("0.00")
    honorarios, gastos = repartir_honorarios_gastos(det)
    resto = importe - honorarios - gastos
    if honorarios >= gastos:
        return honorarios + resto, gastos
    return honorarios, gastos + resto


async def _get_enriched_ajuste_rows(db: AsyncSession, lote_id: int):
    """Devuelve lista de (Ajuste, DetalleFacturacionCMC | None, ListadoMedico | None) para un lote."""
    stmt = (
        select(Ajuste, DetalleFacturacionCMC, ListadoMedico)
        .outerjoin(DetalleFacturacionCMC,
                   DetalleFacturacionCMC.id_detalle_prestaciones == Ajuste.id_atencion)
        .outerjoin(ListadoMedico, Ajuste.medico_id == ListadoMedico.ID)
        .where(Ajuste.lote_id == lote_id)
    )
    return (await db.execute(stmt)).all()


async def _nombre_obra_social(db: AsyncSession, obra_social_id: int) -> Optional[str]:
    return (await db.execute(
        select(ObrasSociales.OBRA_SOCIAL).where(ObrasSociales.NRO_OBRASOCIAL == obra_social_id)
    )).scalar_one_or_none()


async def _factura_cerrada(
    db: AsyncSession, obra_social_id: int, factura_id: int
) -> tuple[FacturacionCMC, int, int]:
    """La factura (de esa obra social, cerrada) y su (mes, año). 404/409/422 si no sirve."""
    factura = await db.get(FacturacionCMC, factura_id)
    if not factura or str(factura.cod_obr) != str(obra_social_id):
        raise HTTPException(404, "La factura no existe o no es de esa obra social")
    if factura.estado not in ("C", "L", "LC"):
        raise HTTPException(409, "La factura todavía no está cerrada")
    periodo = str(factura.periodo or "")
    if len(periodo) != 6 or not periodo.isdigit():
        raise HTTPException(422, f"La factura tiene un período inválido: '{periodo}'")
    return factura, int(periodo[4:]), int(periodo[:4])


async def _factura_pagada_en_otro(db: AsyncSession, lote: LoteAjuste) -> Optional[bool]:
    """¿La factura del lote ya fue pagada (está en un pago cerrado o pagado que no es el del lote)?

    Un lote con factura puede estar en un pago si su factura está en ese pago o ya fue pagada.
    None si no aplica (lote sin factura).
    """
    if not lote.factura_id:
        return None
    return await _factura_pagada(db, lote.factura_id, excepto_pago_id=lote.pago_id)


async def _factura_en_pago(db: AsyncSession, lote: LoteAjuste) -> Optional[bool]:
    """¿La factura del lote ya está en el pago al que va (o está) el lote?

    Es informativo (junto con `factura_pagada` dice si el lote puede pasar a L).
    None si no aplica (sin factura) o no hay pago contra el cual comparar.
    """
    if not lote.factura_id:
        return None
    pago_id = lote.pago_id
    if pago_id is None:
        pago_id = (await db.execute(
            select(Pago.id).where(Pago.estado == "A").limit(1)
        )).scalar_one_or_none()
    if pago_id is None:
        return None
    return (await db.execute(
        select(Liquidacion.id).where(
            Liquidacion.pago_id == pago_id,
            Liquidacion.factura_id == lote.factura_id,
        ).limit(1)
    )).first() is not None


async def _respuesta_lote(db: AsyncSession, lote: LoteAjuste, rows=None) -> LoteAjusteRead:
    """El lote con el nombre de su obra social y los datos de su factura."""
    factura = await db.get(FacturacionCMC, lote.factura_id) if lote.factura_id else None
    return _lote_with_ajustes(
        lote, rows, await _nombre_obra_social(db, lote.obra_social_id), factura,
        await _factura_en_pago(db, lote),
        await _factura_pagada_en_otro(db, lote),
    )


async def _get_lote_with_ajustes(db: AsyncSession, lote_id: int) -> LoteAjuste:
    stmt = (
        select(LoteAjuste)
        .options(selectinload(LoteAjuste.ajustes))
        .where(LoteAjuste.id == lote_id)
        .execution_options(populate_existing=True)
    )
    lote = (await db.execute(stmt)).scalars().first()
    if not lote:
        raise HTTPException(404, "Lote no encontrado")
    return lote


# ================================================
# POST /snaps/obtener_o_crear
# ================================================
@router.post("/snaps/obtener_o_crear", response_model=LoteAjusteRead)
async def obtener_o_crear_lote(
    payload: LoteAjusteCreate,
    db: AsyncSession = Depends(get_db),
):
    """Devuelve el lote tipo='normal' de esa factura; si no existe lo crea en estado 'A'.

    Un lote normal por factura: la original y cada complementaria de un mismo
    período tienen el suyo. El período del lote sale de la factura.
    """
    factura, mes, anio = await _factura_cerrada(db, payload.obra_social_id, payload.factura_id)

    stmt = (
        select(LoteAjuste)
        .options(selectinload(LoteAjuste.ajustes))
        .where(LoteAjuste.factura_id == factura.id_prestaciones, LoteAjuste.tipo == "normal")
        .limit(1)
    )
    lote = (await db.execute(stmt)).scalars().first()

    if not lote:
        lote = LoteAjuste(
            obra_social_id=payload.obra_social_id,
            factura_id=factura.id_prestaciones,
            mes_periodo=mes,
            anio_periodo=anio,
            tipo="normal",
            estado="A",
            total_debitos=Decimal("0"),
            total_creditos=Decimal("0"),
        )
        db.add(lote)
        await db.commit()
        await db.refresh(lote)

    rows = await _get_enriched_ajuste_rows(db, lote.id)
    return await _respuesta_lote(db, lote, rows)


# ================================================
# POST /snaps/crear_refacturacion
# ================================================
@router.post("/snaps/crear_refacturacion", response_model=LoteAjusteRead, status_code=201)
async def crear_lote_refacturacion(
    payload: LoteRefacturacionCreate,
    db: AsyncSession = Depends(get_db),
):
    """
    Crea un lote tipo='refacturacion' que corrige una factura. Sin restricción de
    cantidad por factura: cada nueva refacturación toma como origen la anterior
    (la cadena evita chocar con uq_lote_origen, que en las bases donde sigue
    creada permite un solo lote por snap_origen_id; ver diagnóstico M6).
    """
    factura, mes, anio = await _factura_cerrada(db, payload.obra_social_id, payload.factura_id)

    origen_id = payload.snap_origen_id
    if origen_id is None:
        origen_id = (await db.execute(
            select(LoteAjuste.id)
            .where(
                LoteAjuste.factura_id == factura.id_prestaciones,
                LoteAjuste.tipo.in_(["normal", "refacturacion"]),
            )
            # La última refacturación; si no hay, el lote normal.
            .order_by((LoteAjuste.tipo == "refacturacion").desc(), LoteAjuste.id.desc())
            .limit(1)
        )).scalar_one_or_none()

    lote = LoteAjuste(
        obra_social_id=payload.obra_social_id,
        factura_id=factura.id_prestaciones,
        mes_periodo=mes,
        anio_periodo=anio,
        tipo="refacturacion",
        snap_origen_id=origen_id,
        estado="A",
        total_debitos=Decimal("0"),
        total_creditos=Decimal("0"),
    )
    db.add(lote)
    await db.commit()
    return await _respuesta_lote(db, await _get_lote_with_ajustes(db, lote.id), [])


# ================================================
# POST /snaps/crear_sin_factura
# ================================================
@router.post("/snaps/crear_sin_factura", response_model=LoteAjusteRead, status_code=201)
async def crear_lote_sin_factura(
    payload: LoteSinFacturaCreate,
    db: AsyncSession = Depends(get_db),
):
    """Crea un lote tipo='sin_factura'. Los ajustes deben incluir medico_id explícito."""
    lote = LoteAjuste(
        obra_social_id=payload.obra_social_id,
        mes_periodo=payload.mes_periodo,
        anio_periodo=payload.anio_periodo,
        tipo="sin_factura",
        estado="A",
        total_debitos=Decimal("0"),
        total_creditos=Decimal("0"),
    )
    db.add(lote)
    await db.commit()
    return await _respuesta_lote(db, await _get_lote_with_ajustes(db, lote.id), [])


# ================================================
# GET /snaps/por_os_periodo — Lista lotes por OS+período
# ================================================
@router.get("/snaps/por_os_periodo", response_model=List[LoteAjusteRead])
async def listar_lotes_por_os_periodo(
    obra_social_id: int = Query(...),
    mes_periodo: int = Query(..., ge=1, le=12),
    anio_periodo: int = Query(..., ge=1900, le=3000),
    db: AsyncSession = Depends(get_db),
):
    stmt = (
        select(LoteAjuste)
        .options(selectinload(LoteAjuste.ajustes))
        .where(
            LoteAjuste.obra_social_id == obra_social_id,
            LoteAjuste.mes_periodo == mes_periodo,
            LoteAjuste.anio_periodo == anio_periodo,
        )
        .order_by(LoteAjuste.created_at)
    )
    lotes = (await db.execute(stmt)).scalars().all()
    result = []
    for l in lotes:
        rows = await _get_enriched_ajuste_rows(db, l.id)
        result.append(_lote_with_ajustes(l, rows))
    return result


# ================================================
# GET /snaps/lista — Listado enriquecido (con OS + nro_factura desde FacturacionCMC)
# ================================================
@router.get("/snaps/lista", response_model=List[LoteListaRow])
async def listar_lotes_enriquecidos(
    tipo: Optional[str] = Query(None, description="normal | refacturacion | sin_factura"),
    excluir_tipo: Optional[str] = Query(
        None, description="Todos menos este tipo (Débitos y créditos no lista las refacturaciones)."
    ),
    mes: Optional[int] = Query(None, ge=1, le=12),
    anio: Optional[int] = Query(None, ge=1900),
    obra_social_id: Optional[int] = Query(None),
    estado: Optional[str] = Query(None, description="A | C | L"),
    db: AsyncSession = Depends(get_db),
):
    periodo_expr = func.concat(
        LoteAjuste.anio_periodo,
        func.lpad(cast(LoteAjuste.mes_periodo, String), 2, "0"),
    )
    stmt = (
        select(
            LoteAjuste.id,
            LoteAjuste.tipo,
            LoteAjuste.estado,
            LoteAjuste.mes_periodo,
            LoteAjuste.anio_periodo,
            LoteAjuste.pago_id,
            LoteAjuste.factura_id,
            LoteAjuste.snap_origen_id,
            LoteAjuste.obra_social_id,
            LoteAjuste.total_debitos,
            LoteAjuste.total_creditos,
            LoteAjuste.created_at,
            LoteAjuste.refact_tipo_factura,
            LoteAjuste.refact_nro_factura,
            LoteAjuste.refact_documento_path,
            LoteAjuste.refact_documento_nombre,
            ObrasSociales.OBRA_SOCIAL.label("obra_social_nombre"),
            FacturacionCMC.nro_factura.label("nro_factura"),
        )
        .join(ObrasSociales, ObrasSociales.NRO_OBRASOCIAL == LoteAjuste.obra_social_id)
        .outerjoin(
            FacturacionCMC,
            or_(
                FacturacionCMC.id_prestaciones == LoteAjuste.factura_id,
                # Lotes anteriores a factura_id: se muestran todas las facturas del período. Un lote «sin factura» no
                # es de ninguna factura: no se le busca (antes mostraba la de su obra social y período, H-008).
                (LoteAjuste.factura_id.is_(None))
                & (LoteAjuste.tipo != "sin_factura")
                & (cast(FacturacionCMC.cod_obr, String) == cast(LoteAjuste.obra_social_id, String))
                & (FacturacionCMC.periodo == periodo_expr)
                & (FacturacionCMC.estado.in_(["C", "L", "LC"])),
            ),
        )
    )

    if tipo:
        stmt = stmt.where(LoteAjuste.tipo == tipo)
    if excluir_tipo:
        stmt = stmt.where(LoteAjuste.tipo != excluir_tipo)
    if mes is not None:
        stmt = stmt.where(LoteAjuste.mes_periodo == mes)
    if anio is not None:
        stmt = stmt.where(LoteAjuste.anio_periodo == anio)
    if obra_social_id is not None:
        stmt = stmt.where(LoteAjuste.obra_social_id == obra_social_id)
    if estado:
        stmt = stmt.where(LoteAjuste.estado == estado)

    stmt = stmt.order_by(
        LoteAjuste.anio_periodo.desc(),
        LoteAjuste.mes_periodo.desc(),
        LoteAjuste.id,
    )

    rows = (await db.execute(stmt)).all()

    # Un lote con factura_id trae una sola fila. Los lotes viejos (sin factura_id)
    # traían una por cada factura del período: se juntan en una fila por lote y
    # los números de factura se muestran juntos.
    por_lote: dict[int, LoteListaRow] = {}
    facturas: dict[int, list[str]] = {}
    for row in rows:
        if row.id not in por_lote:
            por_lote[row.id] = LoteListaRow(
                id=row.id,
                tipo=row.tipo,
                estado=row.estado,
                mes_periodo=row.mes_periodo,
                anio_periodo=row.anio_periodo,
                pago_id=row.pago_id,
                factura_id=row.factura_id,
                snap_origen_id=row.snap_origen_id,
                obra_social_id=row.obra_social_id,
                obra_social_nombre=row.obra_social_nombre,
                nro_factura=None,
                refact_tipo_factura=row.refact_tipo_factura,
                refact_nro_factura=row.refact_nro_factura,
                refact_documento_url=url_archivo(row.refact_documento_path),
                refact_documento_nombre=row.refact_documento_nombre,
                total_debitos=row.total_debitos,
                total_creditos=row.total_creditos,
                created_at=row.created_at,
            )
            facturas[row.id] = []
        nro = (row.nro_factura or "").strip()
        if nro and nro not in facturas[row.id]:
            facturas[row.id].append(nro)
    for lote_id, lote_row in por_lote.items():
        lote_row.nro_factura = " / ".join(facturas[lote_id]) or None
    return list(por_lote.values())


# ================================================
# GET /snaps/buscar_atenciones — Buscar en detalle_facturacion (CMC)
# ================================================
@router.get("/snaps/buscar_atenciones", response_model=List[PrestacionCMCSearchRow])
async def buscar_atenciones(
    obra_social_id: int = Query(...),
    mes_periodo: int = Query(..., ge=1, le=12),
    anio_periodo: int = Query(..., ge=1900, le=3000),
    q: Optional[str] = Query(
        None,
        description="Número: id_detalle_prestaciones, nro_orden o nro de socio exactos. "
                    "Texto: nombre del médico o del afiliado, o código de prestación.",
    ),
    factura_id: Optional[int] = Query(
        None, description="Si se manda, sólo las prestaciones de esa factura (su versión)."
    ),
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
):
    """Busca prestaciones en detalle_facturacion (CMC) por OS + período.

    El identificador de la prestación que maneja el Colegio es
    id_detalle_prestaciones (es el que queda en Ajuste.id_atencion), así que un
    número se busca primero por ahí; nro_orden y nro de socio van exactos para
    que "12" no traiga todo lo que contenga un 12.
    """
    periodo = f"{anio_periodo}{mes_periodo:02d}"
    cod_obr = str(obra_social_id)

    stmt = (
        select(DetalleFacturacionCMC, ListadoMedico.NOMBRE.label("medico_nombre"))
        .outerjoin(
            ListadoMedico,
            ListadoMedico.NRO_SOCIO == cast(DetalleFacturacionCMC.cod_med, String),
        )
        .where(
            DetalleFacturacionCMC.cod_obr == cod_obr,
            DetalleFacturacionCMC.periodo == periodo,
            # Los débitos llegan después de cerrar y antes de pagar (prestación en 'C'),
            # y a veces después (ya 'L'). Las anuladas ('X') y las abiertas ('A') no.
            DetalleFacturacionCMC.estado.in_(["C", "L"]),
        )
    )

    if factura_id is not None:
        factura = await db.get(FacturacionCMC, factura_id)
        if not factura or str(factura.cod_obr) != cod_obr:
            raise HTTPException(404, "La factura no existe o no es de esa obra social")
        stmt = stmt.where(DetalleFacturacionCMC.version == factura.version)

    texto = (q or "").strip()
    if texto.isdigit():
        stmt = stmt.where(
            or_(
                DetalleFacturacionCMC.id_detalle_prestaciones == int(texto),
                DetalleFacturacionCMC.nro_orden == texto,
                DetalleFacturacionCMC.cod_med == texto,
                DetalleFacturacionCMC.cod_nom.like(f"{texto}%"),
            )
        )
    elif texto:
        term = f"%{texto}%"
        stmt = stmt.where(
            or_(
                ListadoMedico.NOMBRE.ilike(term),
                DetalleFacturacionCMC.nom_ape_p.ilike(term),
                DetalleFacturacionCMC.cod_nom.like(term),
            )
        )

    stmt = stmt.order_by(DetalleFacturacionCMC.fecha_practica.desc()).limit(limit)
    rows = (await db.execute(stmt)).all()

    # Lo ya debitado (débitos menos créditos) de cada prestación encontrada, para verlo al buscar.
    ya_debitado: dict[int, Decimal] = {}
    if rows:
        ids = [r.DetalleFacturacionCMC.id_detalle_prestaciones for r in rows]
        for idp, deb, cred in (await db.execute(
            select(
                Ajuste.id_atencion,
                func.coalesce(func.sum(case((Ajuste.tipo == "d", Ajuste.honorarios + Ajuste.gastos), else_=0)), 0),
                func.coalesce(func.sum(case((Ajuste.tipo == "c", Ajuste.honorarios + Ajuste.gastos), else_=0)), 0),
            ).where(Ajuste.id_atencion.in_(ids)).group_by(Ajuste.id_atencion)
        )).all():
            ya_debitado[int(idp)] = Decimal(str(deb)) - Decimal(str(cred))

    # cod_med, nro_orden y cod_obr son BIGINT/SMALLINT en la tabla aunque el
    # modelo los declare String: el driver los devuelve como int y el schema
    # (str) rechazaba cualquier búsqueda con resultados con un 500.
    return [
        PrestacionCMCSearchRow(
            id=r.DetalleFacturacionCMC.id_detalle_prestaciones,
            cod_med=str(r.DetalleFacturacionCMC.cod_med),
            medico_nombre=r.medico_nombre,
            nom_ape_p=r.DetalleFacturacionCMC.nom_ape_p,
            cod_nom=r.DetalleFacturacionCMC.cod_nom,
            tpo_funcion=r.DetalleFacturacionCMC.tpo_funcion,
            fecha_practica=str(r.DetalleFacturacionCMC.fecha_practica) if r.DetalleFacturacionCMC.fecha_practica else None,
            nro_orden=str(r.DetalleFacturacionCMC.nro_orden) if r.DetalleFacturacionCMC.nro_orden is not None else None,
            honorarios=r.DetalleFacturacionCMC.honorarios,
            gastos=r.DetalleFacturacionCMC.gastos,
            ayudante=r.DetalleFacturacionCMC.ayudante,
            importe_total=r.DetalleFacturacionCMC.importe_total,
            periodo=r.DetalleFacturacionCMC.periodo,
            cod_obr=str(r.DetalleFacturacionCMC.cod_obr),
            ya_debitado=ya_debitado.get(r.DetalleFacturacionCMC.id_detalle_prestaciones, Decimal("0")),
            precarga_honorarios=precarga[0],
            precarga_gastos=precarga[1],
        )
        for r in rows
        for precarga in [_precarga_del_debito(r.DetalleFacturacionCMC)]
    ]


# ================================================
# GET /snaps/{lote_id} — Detalle del lote
# ================================================
@router.get("/snaps/{lote_id}", response_model=LoteAjusteRead)
async def obtener_lote(lote_id: int, db: AsyncSession = Depends(get_db)):
    lote = await _get_lote_with_ajustes(db, lote_id)
    rows = await _get_enriched_ajuste_rows(db, lote_id)
    return await _respuesta_lote(db, lote, rows)


# ================================================
# PATCH /snaps/{lote_id}/estado — Cambiar estado (unificado)
# ================================================
@router.patch("/snaps/{lote_id}/estado", response_model=LoteAjusteRead)
async def cambiar_estado_lote(
    lote_id: int,
    payload: LoteCambiarEstadoPayload,
    db: AsyncSession = Depends(get_db),
):
    """
    Transiciones válidas:
      A → C : cerrar
      C → A : reabrir
      C → L : pasar al pago abierto (asigna pago_id automáticamente). Un lote con factura sólo
              pasa si su factura está en ese pago o ya fue pagada en otro (409 si no).
      L → C : quitar del pago (limpia pago_id)

    `porcentaje_pago` (sólo C → L) se le pone a todos los ítems del lote antes de aplicarlo; sin él, cada
    ítem entra con el suyo.
    """
    lote = await _get_lote_with_ajustes(db, lote_id)
    nuevo = payload.estado

    if lote.estado == nuevo:
        raise HTTPException(409, f"El lote ya está en estado '{nuevo}'")

    transicion = (lote.estado, nuevo)
    pago_id_afectado: Optional[int] = None

    porcentaje: Optional[Decimal] = None
    if payload.porcentaje_pago is not None:
        if transicion != ("C", "L"):
            raise HTTPException(422, "El % de pago sólo se indica al pasar el lote al pago")
        porcentaje = validar_porcentaje_pago(payload.porcentaje_pago)

    if transicion == ("A", "C"):
        lote.estado = "C"

    elif transicion == ("C", "A"):
        lote.estado = "A"

    elif transicion == ("C", "L"):
        pago_abierto = (await db.execute(
            select(Pago).where(Pago.estado == "A").limit(1)
        )).scalars().first()
        if not pago_abierto:
            raise HTTPException(409, "No hay pago abierto al que asignar el lote")
        # Un lote con factura sólo puede estar en un pago si su factura está en ese pago o ya fue pagada.
        if lote.factura_id is not None and not await factura_habilita_lote(db, lote.factura_id, pago_abierto.id):
            factura = await db.get(FacturacionCMC, lote.factura_id)
            nro = f" {factura.nro_factura}" if factura and factura.nro_factura else ""
            raise HTTPException(
                409,
                f"La factura{nro} de este lote todavía no fue pagada ni está en el pago #{pago_abierto.id}. "
                "Agregá la factura al pago primero.",
            )
        lote.pago_id = pago_abierto.id
        lote.estado = "L"
        pago_id_afectado = pago_abierto.id
        if porcentaje is not None:
            # El % del lote pisa el de cada ítem: ninguno puede quedar en $0,00 con él (H-009).
            for a in lote.ajustes or []:
                try:
                    _exigir_importe_tras_porcentaje(a.honorarios, a.gastos, porcentaje)
                except HTTPException:
                    raise HTTPException(
                        422,
                        f"Con el {porcentaje.normalize():f} % de pago el ítem #{a.id} del lote queda en $0,00. "
                        "Subí su importe o usá otro porcentaje.",
                    )
            await db.execute(update(Ajuste).where(Ajuste.lote_id == lote.id).values(porcentaje_pago=porcentaje))
        # Cada ajuste con un porcentaje de pago distinto de 100 se multiplica por el suyo (no por el de la factura).
        await aplicar_porcentaje_a_lote(db, lote)

    elif transicion == ("L", "C"):
        pago_id_afectado = lote.pago_id
        pago = await db.get(Pago, pago_id_afectado)
        if pago and pago.estado != "A":
            raise HTTPException(409, "No se puede quitar un lote de un pago cerrado")
        await restaurar_ajustes_facturados(db, lote_id=lote.id)
        lote.pago_id = None
        lote.estado = "C"

    else:
        if lote.estado == "AP":
            raise HTTPException(
                409,
                "El lote está en estado 'AP' (Aplicado) y es inmutable. "
                "Solo puede volver a 'C' si el pago al que pertenece es eliminado."
            )
        raise HTTPException(
            409,
            f"Transición '{lote.estado}' → '{nuevo}' no permitida. "
            "Válidas: A→C, C→A, C→L, L→C"
        )

    if pago_id_afectado:
        # Se recalcula la liquidación de la factura del lote (si está en el pago); un lote
        # sin factura sólo toca las liquidaciones viejas de esa obra social y período.
        stmt_liqs = select(Liquidacion).where(Liquidacion.pago_id == pago_id_afectado)
        if lote.factura_id:
            stmt_liqs = stmt_liqs.where(Liquidacion.factura_id == lote.factura_id)
        else:
            stmt_liqs = stmt_liqs.where(
                Liquidacion.factura_id.is_(None),
                Liquidacion.obra_social_id == lote.obra_social_id,
                Liquidacion.mes_periodo == lote.mes_periodo,
                Liquidacion.anio_periodo == lote.anio_periodo,
            )
        liqs = (await db.execute(stmt_liqs)).scalars().all()
        for liq in liqs:
            await recalcular_totales_de_liquidacion(db, liq.id)
        await generar_y_recalcular_porcentuales(db, pago_id_afectado)

    await db.commit()
    lote_ret = await _get_lote_with_ajustes(db, lote_id)
    rows = await _get_enriched_ajuste_rows(db, lote_id)
    return await _respuesta_lote(db, lote_ret, rows)


# ================================================
# DELETE /snaps/{lote_id} — Eliminar lote
# ================================================
@router.delete("/snaps/{lote_id}", status_code=204)
async def eliminar_lote(lote_id: int, db: AsyncSession = Depends(get_db)):
    """409 si el lote está en estado 'L' (en pago abierto) o 'AP' (aplicado — inmutable)."""
    lote = await db.get(LoteAjuste, lote_id)
    if not lote:
        raise HTTPException(404, "Lote no encontrado")
    if lote.estado == "L":
        raise HTTPException(
            409,
            "No se puede eliminar un lote que está en un pago (estado='L'). "
            "Cambiá el estado a 'C' primero."
        )
    if lote.estado == "AP":
        raise HTTPException(
            409,
            "No se puede eliminar un lote aplicado (estado='AP'). "
            "Pertenece a un pago cerrado. Solo se libera si el pago es eliminado."
        )
    await db.delete(lote)
    await db.commit()
    borrar_carpeta_lote(lote_id)
    return None


# ================================================
# POST /snaps/{lote_id}/items — Crear ajuste
# ================================================
@router.post("/snaps/{lote_id}/items", response_model=AjusteRead, status_code=201)
async def crear_ajuste(
    lote_id: int,
    payload: AjusteCreate,
    db: AsyncSession = Depends(get_db),
):
    lote = await db.get(LoteAjuste, lote_id)
    if not lote:
        raise HTTPException(404, "Lote no encontrado")
    if lote.estado != "A":
        raise HTTPException(409, f"No se puede agregar ajustes a un lote en estado '{lote.estado}'")

    medico_id = payload.medico_id
    obra_social_id = lote.obra_social_id

    await _validar_ajuste(
        db, lote, tipo=payload.tipo, honorarios=payload.honorarios, gastos=payload.gastos,
        id_atencion=payload.id_atencion, medico_id=payload.medico_id,
        confirmar_exceso=payload.confirmar_exceso,
    )

    porcentaje_pago = _porcentaje_del_item(payload.porcentaje_pago)
    _exigir_importe_tras_porcentaje(payload.honorarios, payload.gastos, porcentaje_pago)

    if lote.tipo == "sin_factura":
        if medico_id is None:
            raise HTTPException(422, "Para lotes sin_factura se requiere medico_id explícito")
    else:
        if medico_id is None:
            if payload.id_atencion is None:
                raise HTTPException(422, "Se requiere medico_id o id_atencion")
            cmc_det = await db.get(DetalleFacturacionCMC, payload.id_atencion)
            if not cmc_det:
                raise HTTPException(404, f"Detalle CMC {payload.id_atencion} no encontrado")
            medico_row = (await db.execute(
                select(ListadoMedico.ID).where(
                    ListadoMedico.NRO_SOCIO == int(cmc_det.cod_med)
                ).limit(1)
            )).scalar_one_or_none()
            if medico_row is None:
                raise HTTPException(404, f"Médico con cod_med={cmc_det.cod_med} no encontrado")
            medico_id = medico_row

    ajuste = Ajuste(
        lote_id=lote_id,
        tipo=payload.tipo,
        medico_id=medico_id,
        obra_social_id=obra_social_id,
        honorarios=payload.honorarios,
        gastos=payload.gastos,
        observacion=payload.observacion,
        id_atencion=payload.id_atencion,
        origen="manual",
        porcentaje_pago=porcentaje_pago,
    )
    db.add(ajuste)
    await db.flush()
    await recalcular_totales_lote(db, lote_id)
    await db.commit()
    await db.refresh(ajuste)
    cmc_det = await db.get(DetalleFacturacionCMC, ajuste.id_atencion) if ajuste.id_atencion else None
    medico = await db.get(ListadoMedico, ajuste.medico_id)
    return _build_ajuste_read(ajuste, cmc_det, medico)


# ================================================
# PUT /snaps/{lote_id}/items/{ajuste_id} — Actualizar ajuste
# ================================================
@router.put("/snaps/{lote_id}/items/{ajuste_id}", response_model=AjusteRead)
async def actualizar_ajuste(
    lote_id: int,
    ajuste_id: int,
    payload: AjusteUpdate,
    db: AsyncSession = Depends(get_db),
):
    lote = await db.get(LoteAjuste, lote_id)
    if not lote:
        raise HTTPException(404, "Lote no encontrado")
    if lote.estado != "A":
        raise HTTPException(409, f"No se puede editar ajustes en un lote en estado '{lote.estado}'")

    ajuste = (await db.execute(
        select(Ajuste).where(Ajuste.id == ajuste_id, Ajuste.lote_id == lote_id)
    )).scalars().first()
    if not ajuste:
        raise HTTPException(404, "Ajuste no encontrado en ese lote")

    await _validar_ajuste(
        db, lote,
        tipo=payload.tipo if payload.tipo is not None else ajuste.tipo,
        honorarios=payload.honorarios if payload.honorarios is not None else ajuste.honorarios,
        gastos=payload.gastos if payload.gastos is not None else ajuste.gastos,
        id_atencion=ajuste.id_atencion, medico_id=ajuste.medico_id, ajuste_id=ajuste.id,
        debito_anterior=ajuste.honorarios + ajuste.gastos if ajuste.tipo == "d" else Decimal("0"),
        confirmar_exceso=payload.confirmar_exceso,
    )

    if payload.tipo is not None:
        ajuste.tipo = payload.tipo
    if payload.honorarios is not None:
        ajuste.honorarios = payload.honorarios
    if payload.gastos is not None:
        ajuste.gastos = payload.gastos
    if payload.observacion is not None:
        ajuste.observacion = payload.observacion
    if payload.porcentaje_pago is not None:
        ajuste.porcentaje_pago = _porcentaje_del_item(payload.porcentaje_pago)
    _exigir_importe_tras_porcentaje(ajuste.honorarios, ajuste.gastos, Decimal(ajuste.porcentaje_pago or 100))

    await db.flush()
    await recalcular_totales_lote(db, lote_id)
    await db.commit()
    await db.refresh(ajuste)
    cmc_det = await db.get(DetalleFacturacionCMC, ajuste.id_atencion) if ajuste.id_atencion else None
    medico = await db.get(ListadoMedico, ajuste.medico_id)
    return _build_ajuste_read(ajuste, cmc_det, medico)


# ================================================
# DELETE /snaps/{lote_id}/items/{ajuste_id} — Eliminar ajuste
# ================================================
@router.delete("/snaps/{lote_id}/items/{ajuste_id}", status_code=204)
async def eliminar_ajuste(
    lote_id: int,
    ajuste_id: int,
    db: AsyncSession = Depends(get_db),
):
    lote = await db.get(LoteAjuste, lote_id)
    if not lote:
        raise HTTPException(404, "Lote no encontrado")
    if lote.estado != "A":
        raise HTTPException(409, f"No se puede eliminar ajustes de un lote en estado '{lote.estado}'")

    ajuste = (await db.execute(
        select(Ajuste).where(Ajuste.id == ajuste_id, Ajuste.lote_id == lote_id)
    )).scalars().first()
    if not ajuste:
        raise HTTPException(404, "Ajuste no encontrado en ese lote")

    await db.delete(ajuste)
    await db.flush()
    await recalcular_totales_lote(db, lote_id)
    await db.commit()
    return None
