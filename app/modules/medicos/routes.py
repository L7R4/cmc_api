from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import logging
import os
from pathlib import Path
import re
import shutil
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm.attributes import flag_modified

from uuid import uuid4

from app.common.cbu import DatosBancariosInvalidos, resolver_cambio
from app.common.dates import _parse_fecha_to_yyyy_mm_dd, parse_ddmmyyyy, _parse_date
from app.common.files import save_upload_for_medico, url_archivo
from app.common.uploads import DOCUMENTOS, validate_upload
from app.modules.medicos.helpers import (
    SPECIALTY_SLOTS, _parse_conceps_espec, _dump_conceps_espec,
    _find_slot_index, _next_free_slot_index, build_espec_item, parse_conceps_espec,
)

from typing import Any, DefaultDict, Literal, Optional, Dict, List
from fastapi import APIRouter, Body, Depends, File, Form, Query, HTTPException, Request, Response, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import and_, case, delete, desc, func, literal, select, or_, cast, String, Integer, text, update

from app.modules.medicos import auditoria
from app.modules.medicos.busqueda import criterio_socio, criterio_tabla_socios
from sqlalchemy import case, delete, desc, func, literal, select, or_, cast, String, Integer, update
from app.auth import sessions
from app.auth.deps import get_current_user, get_current_user_with_scopes_and_role, require_scope
from app.auth.ownership import medico_objetivo
from app.auth.scopes import Scope
from app.core.passwords import HORAS_PASSWORD_PROVISORIA
from app.db.database import get_db
from app.db.models import (
    Deduccion, Conceptos, DetalleLiquidacion, Documento, Especialidad, Liquidacion, ListadoMedico,
    DeduccionAplicacion, Pago, SolicitudRegistro, DetalleFacturacionCMC
)
from app.modules.medicos.schemas import (
    DATE_KEYS, FIELD_MAP, AdminSaveContinueIn, AsignarEspecialidadIn, AsociarConceptoIn,
    CEAppOut, CEBundleOut, CEBundlePatchIn, CEStoreOut, ConceptRecordOut, ConceptoAplicacionOut,
    DoctorStatsPointOut, EstadoCuentaIn, MedicoBase, MedicoConceptoOut, MedicoDebtOut, MedicoDocOut,
    MedicoEspecialidadOut, MedicoListRow, MedicoDetailOut, MedicoPartialIn, MedicoSelectorOut, MedicoUpdateIn,
    NuevaDeudaIn, OrganizacionIn, PatchCEIn, RegisterIn, RegisterOut, RenovarPasswordOut,
    SaveContinueOut,
    _coerce_sexo,
)
from app.services.email import send_email_resend
from app.core.config import settings
from app.auth.identidad import rol_principal
from app.db.models.medico import ESTADO_ACTIVO
from app.modules.medicos.service import (
    RenovacionNoPermitida,
    cambiar_estado_cuenta,
    create_medico_and_solicitud,
    renovar_password,
    save_medico_admin_draft,
)

log = logging.getLogger(__name__)

router = APIRouter()

MEDIA_URL = Path(settings.MEDIA_URL)
MEDIA_URL.mkdir(parents=True, exist_ok=True)


def _parse_date_or_none(s: str | None) -> date | None:
    if not s:
        return None
    try:
        return date.fromisoformat(s)
    except Exception:
        return None


def _parse_period_yyyymm(s: str | None) -> int | None:
    if not s:
        return None
    raw = str(s).strip()
    if not raw:
        return None
    if re.fullmatch(r"\d{6}", raw):
        mm, yyyy = raw[:2], raw[2:]
    elif re.fullmatch(r"\d{4}[-/]\d{2}", raw):
        yyyy, mm = raw[:4], raw[5:7]
    elif re.fullmatch(r"\d{4}\d{2}", raw):
        yyyy, mm = raw[:4], raw[4:]
    else:
        return None
    try:
        return int(f"{yyyy}{mm}")
    except Exception:
        return None


def _period_col_yyyymm(col):
    raw = func.nullif(func.trim(col), "0")
    yyyymm = func.concat(func.substr(raw, 3, 4), func.substr(raw, 1, 2))
    return cast(func.nullif(yyyymm, "000000"), Integer)


MEDICO_ALL_FIELDS = [
    "id", "nro_especialidad", "nro_especialidad2", "nro_especialidad3",
    "nro_especialidad4", "nro_especialidad5", "nro_especialidad6",
    "nro_socio", "nombre", "nombre_", "apellido", "domicilio_consulta",
    "telefono_consulta", "matricula_prov", "matricula_nac", "fecha_recibido",
    "fecha_matricula", "fecha_ingreso", "domicilio_particular", "tele_particular",
    "celular_particular", "mail_particular", "sexo", "tipo_doc", "documento",
    "fecha_nac", "cuit", "condicion_impositiva", "anssal", "vencimiento_anssal",
    "malapraxis", "vencimiento_malapraxis", "monotributista", "factura",
    "cobertura", "vencimiento_cobertura", "provincia", "localidad", "codigo_postal",
    "vitalicio", "fecha_vitalicio", "observacion", "categoria", "estado_cuenta",
    "excep_desde", "excep_hasta", "excep_desde2", "excep_hasta2",
    "excep_desde3", "excep_hasta3", "cbu_santander", "cbu_otro_banco", "medio_cobro", "nro_resolucion",
    "fecha_resolucion", "es_organizacion", "adherente", "interior",
    "fallecido", "motivo_baja", "conceps_espec", "attach_titulo", "attach_matricula_nac",
    "attach_matricula_prov", "attach_resolucion", "attach_habilitacion_municipal",
    "attach_cuit", "attach_condicion_impositiva", "attach_anssal",
    "attach_malapraxis", "attach_cbu", "attach_dni", "titulo",
]


def _medico_col_for(field: str):
    if hasattr(ListadoMedico, field):
        return getattr(ListadoMedico, field)
    upper = field.upper()
    if hasattr(ListadoMedico, upper):
        return getattr(ListadoMedico, upper)
    return None


MEDICO_COLUMNS = {field: _medico_col_for(field) for field in MEDICO_ALL_FIELDS}

MEDICO_NUMERIC_FIELDS = {
    "id", "nro_socio", "matricula_prov", "matricula_nac",
    "nro_especialidad", "nro_especialidad2", "nro_especialidad3",
    "nro_especialidad4", "nro_especialidad5", "nro_especialidad6",
    "anssal", "cobertura",
}

MEDICO_DATE_FIELDS = {
    "fecha_ingreso", "fecha_recibido", "fecha_matricula", "fecha_nac",
    "fecha_vitalicio", "fecha_resolucion",
    "vencimiento_anssal", "vencimiento_malapraxis", "vencimiento_cobertura",
}

MEDICO_TEXT_DATE_FIELDS: set = set()

MEDICO_EXACT_STRING_FIELDS = {
    "estado_cuenta", "sexo", "categoria", "vitalicio",
    "monotributista", "factura", "tipo_doc", "condicion_impositiva",
}

MEDICO_BOOL_FIELDS = {"es_organizacion", "adherente", "interior", "fallecido"}

# Campos con búsqueda parcial ILIKE (además del default)
MEDICO_ILIKE_FIELDS = {"provincia", "localidad"}


@router.get(
    "",
    response_model=List[MedicoListRow])
async def listar_medicos(
    db: AsyncSession = Depends(get_db),
    q: Optional[str] = Query(None),
    estado: Literal["todos", "activos", "inactivos"] = Query("todos"),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
):
    fecha_str = func.nullif(
        func.date_format(ListadoMedico.FECHA_INGRESO, "%Y-%m-%d"),
        "0000-00-00"
    ).label("fecha_ingreso")

    doc_str = cast(ListadoMedico.DOCUMENTO, String).label("documento")

    activo_expr = case(
        (ListadoMedico.estado_cuenta == literal(ESTADO_ACTIVO), literal(1)),
        else_=literal(0),
    ).label("activo")
    nro_expr = func.nullif(ListadoMedico.NRO_SOCIO, 0).label("nro_socio")

    stmt = (
        select(
            ListadoMedico.ID.label("id"),
            nro_expr,
            ListadoMedico.NOMBRE.label("nombre"),
            ListadoMedico.MATRICULA_PROV.label("matricula_prov"),
            doc_str,
            ListadoMedico.MAIL_PARTICULAR.label("mail_particular"),
            ListadoMedico.TELE_PARTICULAR.label("tele_particular"),
            fecha_str,
            activo_expr,
            ListadoMedico.estado_cuenta.label("estado_cuenta"),
        )
        .order_by(ListadoMedico.NOMBRE.asc())
        .offset(skip)
        .limit(limit)
    )

    if estado == "activos":
        stmt = stmt.where(ListadoMedico.estado_cuenta == ESTADO_ACTIVO)
    elif estado == "inactivos":
        stmt = stmt.where(ListadoMedico.estado_cuenta != ESTADO_ACTIVO)

    if q:
        pattern = f"%{q}%"
        stmt = stmt.where(
            or_(
                ListadoMedico.NOMBRE.ilike(pattern),
                cast(ListadoMedico.NRO_SOCIO, String).ilike(pattern),
                cast(ListadoMedico.MATRICULA_PROV, String).ilike(pattern),
                cast(ListadoMedico.DOCUMENTO, String).ilike(pattern),
                cast(ListadoMedico.MAIL_PARTICULAR, String).ilike(pattern),
            )
        )

    rows = (await db.execute(stmt)).mappings().all()

    out = []
    for r in rows:
        d = dict(r)
        ns = d.get("nro_socio")
        if ns in (None, "", "0", 0):
            d["nro_socio"] = None
        else:
            try:
                d["nro_socio"] = int(ns)
            except Exception:
                d["nro_socio"] = None

        v = d.get("documento")
        v = None if v is None else str(v).strip()
        if v in ("", "0"):
            v = None
        d["documento"] = v

        f = d.get("fecha_ingreso")
        if f is not None:
            f = str(f).strip()
            if not f or f.startswith("0000"):
                f = None
            else:
                f = f[:10]
        d["fecha_ingreso"] = f

        out.append(d)

    return out


@router.get("/all", response_model=List[MedicoBase])
async def listar_medicos_full(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    skip: int = Query(0, ge=0),
    limit: Optional[int] = Query(None, ge=1),
    q: Optional[str] = Query(None, description="Busca en nro_socio, matricula_prov, nombre y documento, con ese orden de prioridad y exacto > empieza con > contiene"),
    estado: Optional[Literal["todos", "activos", "inactivos"]] = Query(None),
    tiene_malapraxis: Optional[bool] = Query(None, description="True = tiene malapraxis cargada, False = sin malapraxis"),
    malapraxis_vencida: Optional[bool] = Query(None),
    malapraxis_por_vencer: Optional[bool] = Query(None),
    anssal_vencido: Optional[bool] = Query(None),
    anssal_por_vencer: Optional[bool] = Query(None),
    cobertura_vencida: Optional[bool] = Query(None),
    cobertura_por_vencer: Optional[bool] = Query(None),
    por_vencer_dias: Optional[int] = Query(30, ge=1, le=365),
    vencimientos_desde: Optional[str] = Query(None),
    vencimientos_hasta: Optional[str] = Query(None),
    especialidad_id: Optional[int] = Query(None, description="ID_COLEGIO_ESPE — busca en los 6 slots de especialidad"),
    solo_medicos: Optional[bool] = Query(None, description="True = sólo cuentas cuyo único rol es `medico` (sin admin ni otro personal)"),
    facturan: Optional[bool] = Query(None, description="True = al menos una prestación activa en los últimos 12 períodos"),
    con_total: bool = Query(False, description="Devuelve en X-Total-Count cuántos cumplen los filtros"),
):
    params = request.query_params

    select_cols = []
    for field, col in MEDICO_COLUMNS.items():
        if col is None:
            continue
        if field in ("documento", "codigo_postal"):
            select_cols.append(cast(col, String).label(field))
        else:
            select_cols.append(col.label(field))

    stmt = select(*select_cols).select_from(ListadoMedico)

    filters = []

    # Con `q`, el mismo criterio de prioridad que el buscador de socio de la carga de prestaciones: Nº de socio >
    # matrícula > nombre > documento y, en cada campo, exacto > empieza con > contiene (ver `criterio_tabla_socios`).
    # Sin `q` (o con él, a igual puntaje) el orden es alfabético ascendente y por ID, para paginar sin repetir filas.
    criterio = criterio_tabla_socios(q)
    if criterio is not None:
        filters.append(criterio.condicion)
        order_criteria = criterio.orden
    else:
        order_criteria = [ListadoMedico.NOMBRE.asc(), ListadoMedico.ID.asc()]

    if estado:
        if estado == "activos":
            filters.append(ListadoMedico.estado_cuenta == ESTADO_ACTIVO)
        elif estado == "inactivos":
            filters.append(ListadoMedico.estado_cuenta != ESTADO_ACTIVO)

    if facturan:
        # El período actual y los 11 anteriores, como YYYYMM.
        meses = date.today().year * 12 + date.today().month - 1 - 11
        desde_periodo = f"{meses // 12}{meses % 12 + 1:02d}"
        D = DetalleFacturacionCMC
        # Mismo criterio que Reportes: sólo factura lo que está en estado 'A'.
        filters.append(
            ListadoMedico.NRO_SOCIO.in_(
                select(D.cod_med).where(D.estado == "A", D.periodo >= desde_periodo)
            )
        )

    if tiene_malapraxis is True:
        filters.append(
            ~(
                or_(
                    ListadoMedico.MALAPRAXIS.is_(None),
                    func.trim(ListadoMedico.MALAPRAXIS) == "",
                    func.upper(func.trim(ListadoMedico.MALAPRAXIS)) == "A",
                )
            )
        )
    elif tiene_malapraxis is False:
        filters.append(
            or_(
                ListadoMedico.MALAPRAXIS.is_(None),
                func.trim(ListadoMedico.MALAPRAXIS) == "",
                func.upper(func.trim(ListadoMedico.MALAPRAXIS)) == "A",
            )
        )

    def _filtrar_especialidad(val: int):
        return or_(
            ListadoMedico.NRO_ESPECIALIDAD  == val,
            ListadoMedico.NRO_ESPECIALIDAD2 == val,
            ListadoMedico.NRO_ESPECIALIDAD3 == val,
            ListadoMedico.NRO_ESPECIALIDAD4 == val,
            ListadoMedico.NRO_ESPECIALIDAD5 == val,
            ListadoMedico.NRO_ESPECIALIDAD6 == val,
        )

    if especialidad_id is not None:
        filters.append(_filtrar_especialidad(especialidad_id))

    # nro_especialidad sin sufijo = busca en los 6 slots (alias de especialidad_id)
    _nro_espec_raw = params.get("nro_especialidad")
    if _nro_espec_raw and str(_nro_espec_raw).strip():
        try:
            filters.append(_filtrar_especialidad(int(str(_nro_espec_raw).strip())))
        except ValueError:
            raise HTTPException(status_code=400, detail="Filtro invalido para nro_especialidad")

    # Parámetros reservados que NO deben procesarse en el loop genérico
    _RESERVED_PARAMS = {
        "skip", "limit", "q", "estado", "tiene_malapraxis", "especialidad_id", "solo_medicos",
        "nro_especialidad",  # manejado arriba con OR en los 6 slots
        "malapraxis_vencida", "malapraxis_por_vencer",
        "anssal_vencido", "anssal_por_vencer",
        "cobertura_vencida", "cobertura_por_vencer",
        "por_vencer_dias", "vencimientos_desde", "vencimientos_hasta",
        "facturan", "con_total",
    }

    for field, col in MEDICO_COLUMNS.items():
        if col is None:
            continue
        if field in _RESERVED_PARAMS:
            continue
        if field not in params:
            continue
        raw = params.get(field)
        if raw is None or str(raw).strip() == "":
            continue

        if field in MEDICO_NUMERIC_FIELDS:
            try:
                num_val = int(str(raw).strip())
            except Exception:
                raise HTTPException(status_code=400, detail=f"Filtro invalido para {field}")
            filters.append(col == num_val)
            continue

        if field in MEDICO_DATE_FIELDS:
            date_val = _parse_date(raw)
            if date_val is None:
                raise HTTPException(status_code=400, detail=f"Fecha invalida para {field}")
            filters.append(col == date_val)
            continue

        if field in MEDICO_BOOL_FIELDS:
            bool_val = str(raw).strip().lower() in ("1", "true", "yes", "s")
            filters.append(col == bool_val)
        elif field in MEDICO_EXACT_STRING_FIELDS:
            filters.append(func.upper(func.trim(cast(col, String))) == str(raw).strip().upper())
        else:
            filters.append(cast(col, String).ilike(f"%{raw}%"))

    for field in MEDICO_DATE_FIELDS:
        col = MEDICO_COLUMNS.get(field)
        if col is None:
            continue
        desde = params.get(f"{field}_desde")
        hasta = params.get(f"{field}_hasta")
        if desde:
            start = _parse_date(desde)
            if start is None:
                raise HTTPException(status_code=400, detail=f"Fecha invalida para {field}_desde")
            filters.append(col >= start)
        if hasta:
            end = _parse_date(hasta)
            if end is None:
                raise HTTPException(status_code=400, detail=f"Fecha invalida para {field}_hasta")
            filters.append(col <= end)

    col_mala = ListadoMedico.VENCIMIENTO_MALAPRAXIS
    col_ans = ListadoMedico.VENCIMIENTO_ANSSAL
    col_cob = ListadoMedico.VENCIMIENTO_COBERTURA

    def _parse_date_local(s: Optional[str]):
        if not s:
            return None
        try:
            s = s.strip().replace("/", "-")
            y, m, d = s.split("-")
            return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
        except Exception:
            return None

    from sqlalchemy import and_ as _and_
    today = date.today()
    pv_to = today + timedelta(days=(por_vencer_dias or 30))

    v_desde = _parse_date_local(vencimientos_desde)
    v_hasta = _parse_date_local(vencimientos_hasta)

    def with_global(col, base):
        cond = base
        if v_desde:
            cond = _and_(cond, col >= v_desde)
        if v_hasta:
            cond = _and_(cond, col <= v_hasta)
        return cond

    venc_group = []

    if malapraxis_vencida:
        venc_group.append(with_global(col_mala, col_mala < today))
    if malapraxis_por_vencer:
        venc_group.append(with_global(col_mala, _and_(col_mala >= today, col_mala <= pv_to)))
    if anssal_vencido:
        venc_group.append(with_global(col_ans, col_ans < today))
    if anssal_por_vencer:
        venc_group.append(with_global(col_ans, _and_(col_ans >= today, col_ans <= pv_to)))
    if cobertura_vencida:
        venc_group.append(with_global(col_cob, col_cob < today))
    if cobertura_por_vencer:
        venc_group.append(with_global(col_cob, _and_(col_cob >= today, col_cob <= pv_to)))

    if venc_group:
        filters.append(or_(*venc_group))

    if filters:
        stmt = stmt.where(*filters)

    if con_total:
        conteo = select(func.count()).select_from(ListadoMedico).where(*filters)
        response.headers["X-Total-Count"] = str((await db.execute(conteo)).scalar_one())

    stmt = stmt.order_by(*order_criteria).offset(skip).limit(limit if limit is not None else 50)

    rows = (await db.execute(stmt)).mappings().all()
    return [dict(r) for r in rows]


@router.get("/selector", response_model=List[MedicoSelectorOut])
async def selector_medicos(
    q: Optional[str] = Query(None, description="Nombre, N° de socio, matrícula o documento"),
    limit: int = Query(50, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    """Médicos para un select, livianos y ya ordenados: de la A a la Z y, al buscar, por cercanía.

    Es el criterio compartido de todos los buscadores de socio (ver `medicos/busqueda.py`): si lo escrito son
    sólo números se busca por N° de socio, después por nombre y al final por matrícula; si tiene letras, por
    nombre y al final por matrícula. En cada campo primero lo exacto y después lo parcial (empieza con / contiene),
    sin distinguir mayúsculas ni acentos. El orden se resuelve antes del límite: la coincidencia exacta nunca
    queda afuera.
    """
    nombre = ListadoMedico.NOMBRE
    stmt = select(
        ListadoMedico.ID.label("id"),
        ListadoMedico.NRO_SOCIO.label("nro_socio"),
        nombre.label("nombre"),
        ListadoMedico.MATRICULA_PROV.label("matricula_prov"),
    )

    criterio = criterio_socio(q)
    if criterio is None:
        # Sin búsqueda, los registros sin nombre (hay tres con «0») no se ofrecen: quedarían primeros.
        stmt = stmt.where(func.trim(nombre).notin_(["", "0"])).order_by(nombre.asc())
    else:
        stmt = stmt.where(criterio.condicion).order_by(*criterio.orden)

    rows = (await db.execute(stmt.limit(limit))).mappings().all()
    return [
        MedicoSelectorOut(
            id=r["id"], nro_socio=r["nro_socio"], nombre=(r["nombre"] or "").strip(),
            matricula_prov=r["matricula_prov"] or None,
        )
        for r in rows
    ]


@router.get("/count")
async def contar_medicos(
    q: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    M = ListadoMedico
    stmt = select(func.count()).select_from(M).where(M.estado_cuenta == ESTADO_ACTIVO)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(
            or_(
                M.NOMBRE.ilike(like),
                cast(M.NRO_SOCIO, String).ilike(like),
                cast(M.MATRICULA_PROV, String).ilike(like),
                cast(M.DOCUMENTO, String).ilike(like),
            )
        )
    total = (await db.execute(stmt)).scalar_one() or 0
    return {"count": int(total)}


@router.post("/register", response_model=RegisterOut)
async def public_register_medico(body: RegisterIn, db: AsyncSession = Depends(get_db)):
    med, sol = await create_medico_and_solicitud(db, body)
    return {"medico_id": med.ID, "solicitud_id": sol.id, "ok": True}


@router.post("/admin/register", response_model=RegisterOut)
async def admin_register_medico(body: RegisterIn, db: AsyncSession = Depends(get_db)):
    med, sol = await create_medico_and_solicitud(db, body)
    return {"medico_id": med.ID, "solicitud_id": sol.id, "ok": True}


@router.get("/{medico_id}", response_model=MedicoDetailOut)
async def obtener_medico(
    medico_id: int,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """Legajo completo de un médico.

    `medico_objetivo()` decide sobre quién se opera: con `medico:leer` (staff)
    respeta el `medico_id` pedido; con solo `medico:leer_propio` lo ignora y
    devuelve el del token, y pedir otro es 403. Sin esto, cualquier colegiado
    autenticado recorría `medico_id` de 1 a N y se bajaba el padrón entero con
    DNI, CUIT y CBU. Ver A4.
    """
    medico_id = medico_objetivo(user, medico_id)
    stmt = (
        select(
            ListadoMedico.ID.label("id"),
            ListadoMedico.NRO_SOCIO.label("nro_socio"),
            ListadoMedico.NOMBRE.label("name"),
            ListadoMedico.nombre_.label("nombre_"),
            ListadoMedico.apellido.label("apellido"),
            ListadoMedico.MATRICULA_PROV.label("matricula_prov"),
            ListadoMedico.MATRICULA_NAC.label("matricula_nac"),
            ListadoMedico.TELEFONO_CONSULTA.label("telefono_consulta"),
            ListadoMedico.DOMICILIO_CONSULTA.label("domicilio_consulta"),
            ListadoMedico.MAIL_PARTICULAR.label("mail_particular"),
            ListadoMedico.SEXO.label("sexo"),
            ListadoMedico.TIPO_DOC.label("tipo_doc"),
            ListadoMedico.DOCUMENTO.label("documento"),
            ListadoMedico.CUIT.label("cuit"),
            ListadoMedico.PROVINCIA.label("provincia"),
            ListadoMedico.CODIGO_POSTAL.label("codigo_postal"),
            ListadoMedico.CATEGORIA.label("categoria"),
            ListadoMedico.estado_cuenta.label("estado_cuenta"),
            ListadoMedico.FECHA_NAC.label("fecha_nac"),
            ListadoMedico.localidad.label("localidad"),
            ListadoMedico.DOMICILIO_PARTICULAR.label("domicilio_particular"),
            ListadoMedico.TELE_PARTICULAR.label("tele_particular"),
            ListadoMedico.CELULAR_PARTICULAR.label("celular_particular"),
            ListadoMedico.titulo.label("titulo"),
            ListadoMedico.FECHA_RECIBIDO.label("fecha_recibido"),
            ListadoMedico.FECHA_MATRICULA.label("fecha_matricula"),
            ListadoMedico.FECHA_INGRESO.label("fecha_ingreso"),
            ListadoMedico.nro_resolucion.label("nro_resolucion"),
            ListadoMedico.fecha_resolucion.label("fecha_resolucion"),
            ListadoMedico.conceps_espec.label("conceps_espec"),
            ListadoMedico.condicion_impositiva.label("condicion_impositiva"),
            ListadoMedico.ANSSAL.label("anssal"),
            ListadoMedico.VENCIMIENTO_ANSSAL.label("vencimiento_anssal"),
            ListadoMedico.MALAPRAXIS.label("malapraxis"),
            ListadoMedico.VENCIMIENTO_MALAPRAXIS.label("vencimiento_malapraxis"),
            ListadoMedico.COBERTURA.label("cobertura"),
            ListadoMedico.VENCIMIENTO_COBERTURA.label("vencimiento_cobertura"),
            ListadoMedico.cbu_santander.label("cbu_santander"),
            ListadoMedico.cbu_otro_banco.label("cbu_otro_banco"),
            ListadoMedico.medio_cobro.label("medio_cobro"),
            ListadoMedico.OBSERVACION.label("observacion"),
            ListadoMedico.attach_titulo.label("attach_titulo"),
            ListadoMedico.attach_matricula_nac.label("attach_matricula_nac"),
            ListadoMedico.attach_matricula_prov.label("attach_matricula_prov"),
            ListadoMedico.attach_resolucion.label("attach_resolucion"),
            ListadoMedico.attach_habilitacion_municipal.label("attach_habilitacion_municipal"),
            ListadoMedico.attach_cuit.label("attach_cuit"),
            ListadoMedico.attach_condicion_impositiva.label("attach_condicion_impositiva"),
            ListadoMedico.attach_anssal.label("attach_anssal"),
            ListadoMedico.attach_malapraxis.label("attach_malapraxis"),
            ListadoMedico.attach_cbu.label("attach_cbu"),
            ListadoMedico.attach_dni.label("attach_dni"),
            ListadoMedico.es_organizacion.label("es_organizacion"),
            ListadoMedico.adherente.label("adherente"),
            ListadoMedico.interior.label("interior"),
            ListadoMedico.fallecido.label("fallecido"),
            ListadoMedico.motivo_baja.label("motivo_baja"),
            ListadoMedico.estado_cuenta_at.label("estado_cuenta_at"),
        )
        .where(ListadoMedico.ID == medico_id)
    )

    result = await db.execute(stmt)
    row = result.mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="Médico no encontrado")

    d = dict(row)
    d["rol"] = await rol_principal(db, medico_id)

    # Antes esto solo le pegaba una barra adelante y devolvía `/uploads/...`,
    # que Caddy servía sin autenticación. Ahora delega en el único lugar donde
    # se decide por dónde se pide cada archivo (app/common/files.py).
    norm_path = url_archivo

    # Los once `attach_*` son rutas guardadas: van por el mismo helper. Si no se
    # transformaran acá, el detalle del médico seguiría entregando URLs públicas
    # aunque el índice de documentos ya no lo haga.
    for _campo in (
        "attach_titulo", "attach_matricula_nac", "attach_matricula_prov",
        "attach_resolucion", "attach_habilitacion_municipal", "attach_cuit",
        "attach_condicion_impositiva", "attach_anssal", "attach_malapraxis",
        "attach_cbu", "attach_dni",
    ):
        if _campo in d:
            d[_campo] = url_archivo(d[_campo])

    raw = d.get("conceps_espec") or {}
    espec_list = raw.get("espec") or []

    adj_ids: set[int] = set()
    espec_ids: set[int] = set()
    for it in espec_list:
        adj = it.get("adjunto")
        if adj is not None:
            s = str(adj).strip()
            if s.isdigit():
                adj_ids.add(int(s))
        id_col = it.get("id_colegio")
        if id_col is not None:
            try:
                espec_ids.add(int(id_col))
            except Exception:
                pass

    doc_path_by_id: dict[int, str] = {}
    if adj_ids:
        qdocs = await db.execute(select(Documento.id, Documento.path).where(Documento.id.in_(adj_ids)))
        for did, path in qdocs.all():
            if path:
                doc_path_by_id[int(did)] = str(path)

    espec_nombre_by_id: dict[int, str] = {}
    if espec_ids:
        qesp = await db.execute(select(Especialidad.ID, Especialidad.ID_COLEGIO_ESPE, Especialidad.ESPECIALIDAD).where(Especialidad.ID_COLEGIO_ESPE.in_(espec_ids)))
        for eid, id_colegio, nombre in qesp.all():
            if nombre:
                espec_nombre_by_id[int(id_colegio)] = str(nombre)

    especialidades = []
    for it in espec_list:
        id_col = it.get("id_colegio")
        n_res = it.get("n_resolucion")
        f_res = it.get("fecha_resolucion")
        adj = it.get("adjunto")

        adj_url: str | None = None
        if adj is not None:
            s = str(adj).strip()
            if s.isdigit():
                did = int(s)
                adj_url = norm_path(doc_path_by_id.get(did))
            else:
                if s.startswith("/") or s.startswith("uploads/") or s.startswith("http"):
                    adj_url = norm_path(s)

        espec_nombre = None
        try:
            espec_nombre = espec_nombre_by_id.get(int(id_col)) if id_col is not None else None
        except Exception:
            espec_nombre = None

        if id_col is not None and espec_nombre:
            id_colegio_label = f"{id_col} - {espec_nombre}"
        elif id_col is not None:
            id_colegio_label = f"{id_col}"
        else:
            id_colegio_label = None

        especialidades.append({
            "id_colegio": id_col,
            "n_resolucion": n_res,
            "fecha_resolucion": f_res,
            "adjunto": (str(adj) if adj is not None else None),
            "adjunto_url": adj_url,
            "especialidad_nombre": espec_nombre,
            "id_colegio_label": id_colegio_label,
        })

    d["especialidades"] = especialidades
    d.pop("conceps_espec", None)

    return d


CAMPOS_BANCARIOS = ("cbu_santander", "cbu_otro_banco", "medio_cobro")


def _exigir_editar_bancario(user: dict) -> None:
    """Los datos de cobro son el campo contra el que se pagan las liquidaciones:
    cambiarlos pide un permiso propio, aparte de `medico:editar`."""
    if Scope.MEDICO_EDITAR_BANCARIO.value not in (user.get("scopes") or []):
        raise HTTPException(403, "No tenés permiso para modificar los datos bancarios.")


@router.put("/{medico_id}", status_code=204)
async def update_medico(
    medico_id: int,
    payload: MedicoUpdateIn = Body(default={}),
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    row = await db.get(ListadoMedico, medico_id)
    if not row:
        raise HTTPException(404, "Médico no encontrado")

    data = payload.model_dump(exclude_unset=True)

    # Datos de cobro: CBU Santander, CBU de otro banco y medio de cobro. Se sacan de
    # `data` para que no pasen por el seteo genérico (ni por el print de abajo).
    bancarios = {k: data.pop(k) for k in CAMPOS_BANCARIOS if k in data}
    if bancarios:
        actual = {k: getattr(row, k) for k in CAMPOS_BANCARIOS}

        def _txt(v):
            return str(v).strip() if v is not None and str(v).strip() not in ("", "0") else None

        if any(_txt(v) != _txt(actual[k]) for k, v in bancarios.items()):
            _exigir_editar_bancario(user)
        try:
            for k, v in resolver_cambio(actual, bancarios).items():
                setattr(row, k, v)
        except DatosBancariosInvalidos as e:
            raise HTTPException(422, str(e))
    if "sexo" in data:
        data["sexo"] = _coerce_sexo(data["sexo"])

    for k in list(data.keys()):
        if k in DATE_KEYS:
            data[k] = _parse_date_or_none(data[k])

    touched = []
    for api_key, value in data.items():
        attr = FIELD_MAP.get(api_key, api_key)
        if not hasattr(row, attr):
            alt = attr.upper()
            if hasattr(row, alt):
                attr = alt
            else:
                print(f"⚠️  Campo ignorado: {api_key} -> {attr}")
                continue
        setattr(row, attr, value)
        touched.append((api_key, attr, value))

    print("✅ Campos seteados:", touched)
    await db.flush()
    await db.commit()


@router.get("/{medico_id}/deuda", response_model=MedicoDebtOut)
async def deuda_medico(
    medico_id: int,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    medico_id = medico_objetivo(user, medico_id)
    # Saldo = SUM(calculado_total - monto_aplicado) para deducciones pendientes/en_pago
    q_total = await db.execute(
        select(func.coalesce(
            func.sum(Deduccion.calculado_total - Deduccion.monto_aplicado), 0
        )).where(
            Deduccion.medico_id == medico_id,
            Deduccion.estado.in_(["pendiente", "en_pago"]),
        )
    )
    total = Decimal(q_total.scalar_one() or 0)

    # Último pago en que se aplicó algo para este médico
    q_last = await db.execute(
        select(Pago.anio, Pago.mes)
        .select_from(DeduccionAplicacion)
        .join(Deduccion, Deduccion.id == DeduccionAplicacion.deduccion_id)
        .join(Pago, Pago.id == DeduccionAplicacion.pago_id)
        .where(Deduccion.medico_id == medico_id)
        .order_by(desc(Pago.anio), desc(Pago.mes))
        .limit(1)
    )
    row = q_last.first()
    last_invoice: Optional[str] = f"{row[0]:04d}-{int(row[1]):02d}" if row else None

    return {
        "has_debt": total > 0,
        "amount": total,
        "last_invoice": last_invoice,
        "since": None,
    }


@router.post("/{medico_id}/deudas_manual", response_model=MedicoDebtOut, status_code=status.HTTP_201_CREATED)
async def crear_deuda_manual(
    medico_id: int,
    payload: NuevaDeudaIn = Body(...),
    db: AsyncSession = Depends(get_db),
):
    total = payload.amount if payload.mode == "full" else sum(Decimal(str(q.amount)) for q in (payload.installments or []))

    # Este endpoint creaba deuda manual via DeduccionSaldo (eliminado).
    # Ahora simplemente calcula el saldo existente — crear deudas manuales
    # se hace via POST /deducciones/programas con origen='manual'.
    q_total = await db.execute(
        select(func.coalesce(
            func.sum(Deduccion.calculado_total - Deduccion.monto_aplicado), 0
        )).where(
            Deduccion.medico_id == medico_id,
            Deduccion.estado.in_(["pendiente", "en_pago"]),
        )
    )
    total_out = Decimal(q_total.scalar_one() or 0).quantize(Decimal("0.01"))

    return {
        "has_debt": total_out > 0,
        "amount": total_out,
        "last_invoice": None,
        "since": None,
    }


@router.get("/{medico_id}/especialidades", response_model=List[MedicoEspecialidadOut])
async def listar_especialidades_medico(
    medico_id: int,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    medico_id = medico_objetivo(user, medico_id)
    row = (
        await db.execute(
            select(ListadoMedico.conceps_espec).where(ListadoMedico.ID == medico_id)
        )
    ).scalar_one_or_none()

    raw = (row or {}) if isinstance(row, dict) else {}
    items = list(raw.get("espec") or [])

    ids: set[int] = set()
    extras: dict[int, dict] = {}

    for it in items:
        if isinstance(it, dict):
            try:
                eid = int(it.get("id_colegio"))
            except Exception:
                continue
            ids.add(eid)
            extras[eid] = {
                "n_resolucion": (it.get("n_resolucion") or None),
                "fecha_resolucion": (it.get("fecha_resolucion") or None),
                "adjunto_id": int(it["adjunto"]) if str(it.get("adjunto", "")).strip().isdigit() else None,
            }
        else:
            try:
                eid = int(it)
                ids.add(eid)
            except Exception:
                continue

    if not ids:
        return []

    espec_rows = (
        await db.execute(
            select(Especialidad.ID_COLEGIO_ESPE, Especialidad.ESPECIALIDAD)
            .where(Especialidad.ID_COLEGIO_ESPE.in_(ids))
        )
    ).all()
    name_map = {int(r[0]): (r[1] or None) for r in espec_rows}

    doc_ids = [e["adjunto_id"] for e in extras.values() if e.get("adjunto_id")]
    path_map: dict[int, str] = {}
    if doc_ids:
        docs = (
            await db.execute(
                select(Documento.id, Documento.path).where(Documento.id.in_(doc_ids))
            )
        ).all()
        for did, p in docs:
            if p:
                path_map[int(did)] = f"/{str(p).lstrip('/')}"

    out: list[dict] = []
    for eid in sorted(ids):
        ex = extras.get(eid, {})
        adj_id = ex.get("adjunto_id")
        out.append({
            "id": eid,
            "nombre": name_map.get(eid),
            "n_resolucion": ex.get("n_resolucion"),
            "fecha_resolucion": ex.get("fecha_resolucion"),
            "adjunto_id": adj_id,
            "adjunto_url": path_map.get(adj_id) if adj_id else None,
        })

    return out


def pretty_label_base(code: str) -> str:
    c = (code or "").strip().lower()
    mapping = {
        "documento": "Documento de identidad",
        "titulo": "Título",
        "matricula_nac": "Matrícula Nacional",
        "matricula_nacional": "Matrícula Nacional",
        "matricula_prov": "Matrícula Provincial",
        "habilitacion_municipal": "Habilitación municipal",
        "cuit": "CUIT",
        "condicion_impositiva": "Condición impositiva",
        "anssal": "ANSSAL",
        "malapraxis": "Malapraxis",
        "cbu": "CBU",
        "resolucion": "Adjunto de especialidad",
    }
    return mapping.get(c, code.replace("_", " ").title())


async def _lock_medico(db: AsyncSession, medico_id: int):
    return (
        await db.execute(
            select(ListadoMedico).where(ListadoMedico.ID == medico_id).with_for_update()
        )
    ).scalars().first()


async def _check_especialidad_exists(db: AsyncSession, id_colegio: int):
    ok = (
        await db.execute(
            select(Especialidad.ID_COLEGIO_ESPE).where(Especialidad.ID_COLEGIO_ESPE == id_colegio)
        )
    ).first()
    if not ok:
        raise HTTPException(400, "Especialidad inexistente")


async def _label_old_doc_null(db: AsyncSession, medico_id: int, adj_id: Optional[int]):
    if adj_id:
        await db.execute(
            update(Documento)
            .where(Documento.id == adj_id, Documento.medico_id == medico_id)
            .values(label=None)
        )


async def _label_new_doc(db: AsyncSession, medico_id: int, adj_id: Optional[int], slot_idx: int):
    if adj_id:
        await db.execute(
            update(Documento)
            .where(Documento.id == adj_id, Documento.medico_id == medico_id)
            .values(label=f"resolucion_{slot_idx + 1}")
        )


@router.post("/{medico_id}/especialidades", status_code=status.HTTP_204_NO_CONTENT)
async def add_especialidad(
    medico_id: int,
    payload: dict = Body(...),
    db: AsyncSession = Depends(get_db),
):
    # Primero el médico y después el cuerpo: un id que no existe da 404 claro, y un cuerpo sin la especialidad, 422
    # (antes los dos daban 500, H-025).
    row = await _lock_medico(db, medico_id)
    if not row:
        raise HTTPException(404, f"No existe el médico con ID {medico_id}.")
    try:
        id_colegio = int(payload["id_colegio"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(422, "Falta «id_colegio»: el número de la especialidad que se quiere agregar.")
    n_res = payload.get("n_resolucion")
    f_res = payload.get("fecha_resolucion")
    adj_id = payload.get("adjunto_id")
    await _check_especialidad_exists(db, id_colegio)

    obj = parse_conceps_espec(row.conceps_espec)
    espec = obj["espec"]

    if any(int(e.get("id_colegio")) == id_colegio for e in espec if isinstance(e, dict)):
        raise HTTPException(409, "La especialidad ya está asociada")

    item = build_espec_item(id_colegio, n_res, f_res, adj_id)
    espec.append(item)

    slot_idx = _find_slot_index(row, id_colegio)
    if slot_idx is None:
        slot_idx = _next_free_slot_index(row)
        if slot_idx is None:
            raise HTTPException(409, "No hay más slots de especialidad")
        setattr(row, SPECIALTY_SLOTS[slot_idx], id_colegio)

    await _label_new_doc(db, medico_id, int(adj_id) if (adj_id and str(adj_id).isdigit()) else None, slot_idx)

    row.conceps_espec = obj
    flag_modified(row, "conceps_espec")
    await db.flush()
    await db.commit()


@router.patch("/{medico_id}/especialidades/{id_colegio}", status_code=status.HTTP_204_NO_CONTENT)
async def edit_especialidad(
    medico_id: int,
    id_colegio: int,
    payload: dict = Body(...),
    db: AsyncSession = Depends(get_db),
):
    n_res = payload.get("n_resolucion")
    f_res = payload.get("fecha_resolucion")
    new_adj = payload.get("adjunto_id")

    row = await _lock_medico(db, medico_id)
    if not row:
        raise HTTPException(404, "Médico no encontrado")

    obj = parse_conceps_espec(row.conceps_espec)
    espec = obj["espec"]

    idx = next((i for i, e in enumerate(espec) if isinstance(e, dict) and int(e.get("id_colegio")) == id_colegio), None)
    if idx is None:
        raise HTTPException(404, "La especialidad no está asociada")

    cur = espec[idx]
    old_adj = cur.get("adjunto")
    if n_res is not None:
        cur["n_resolucion"] = n_res
    if f_res is not None:
        cur["fecha_resolucion"] = f_res
    if new_adj is not None:
        if old_adj and str(old_adj).isdigit() and str(new_adj) != str(old_adj):
            await _label_old_doc_null(db, medico_id, int(old_adj))
        cur["adjunto"] = str(new_adj)

        slot_idx = _find_slot_index(row, id_colegio)
        if slot_idx is not None:
            await _label_new_doc(db, medico_id, int(new_adj) if str(new_adj).isdigit() else None, slot_idx)

    row.conceps_espec = obj
    flag_modified(row, "conceps_espec")
    await db.flush()
    await db.commit()


@router.delete("/{medico_id}/especialidades/{id_colegio}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_especialidad(
    medico_id: int,
    id_colegio: int,
    db: AsyncSession = Depends(get_db),
):
    row = await _lock_medico(db, medico_id)
    if not row:
        raise HTTPException(404, "Médico no encontrado")

    obj = parse_conceps_espec(row.conceps_espec)
    espec = obj["espec"]

    idx = next((i for i, e in enumerate(espec) if isinstance(e, dict) and int(e.get("id_colegio")) == id_colegio), None)
    if idx is None:
        await db.commit()
        return

    old_adj = espec[idx].get("adjunto")
    old_adj_id: int | None = None
    if old_adj and str(old_adj).isdigit():
        old_adj_id = int(old_adj)
        await _label_old_doc_null(db, medico_id, old_adj_id)

    espec.pop(idx)

    slot_idx = _find_slot_index(row, id_colegio)
    if slot_idx is not None:
        setattr(row, SPECIALTY_SLOTS[slot_idx], None)

    row.conceps_espec = obj
    flag_modified(row, "conceps_espec")

    file_path_to_delete: Path | None = None
    if old_adj_id is not None:
        still_used = any(
            (isinstance(e, dict) and str(e.get("adjunto", "")).strip() == str(old_adj_id))
            for e in espec
        )
        if not still_used:
            res = await db.execute(
                select(Documento.path).where(
                    Documento.id == old_adj_id,
                    Documento.medico_id == medico_id,
                )
            )
            row_doc = res.first()
            if row_doc and row_doc[0]:
                file_path_to_delete = Path(str(row_doc[0]))

            await db.execute(
                delete(Documento).where(
                    Documento.id == old_adj_id,
                    Documento.medico_id == medico_id,
                )
            )

    await db.flush()
    await db.commit()

    try:
        if file_path_to_delete and file_path_to_delete.exists():
            file_path_to_delete.unlink(missing_ok=True)
    except Exception:
        pass


@router.get("/{medico_id}/documentos", response_model=List[MedicoDocOut])
async def documentos_medico(
    medico_id: int,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    """Índice de adjuntos del médico: escaneos de DNI, título y constancia de CBU.

    El control de propiedad es lo que hace que el renombrado a uuid4 de §2.2 no
    sea evadible: sin esto, una sola cuenta autenticada reconstruía el índice
    completo de los 525 archivos —que /uploads sirve sin autenticación— con un
    `for` sobre `medico_id`.
    """
    medico_id = medico_objetivo(user, medico_id)
    doc_rows = (
        await db.execute(
            select(
                Documento.id, Documento.label, Documento.original_name,
                Documento.path, Documento.content_type, Documento.size,
            )
            .where(Documento.medico_id == medico_id)
            .order_by(Documento.created_at.desc(), Documento.id.desc())
        )
    ).all()

    ce_raw = (
        await db.execute(
            select(ListadoMedico.conceps_espec).where(ListadoMedico.ID == medico_id)
        )
    ).scalar_one_or_none()

    espec_by_adjunto: Dict[int, int] = {}
    if ce_raw:
        try:
            if isinstance(ce_raw, (bytes, bytearray, memoryview)):
                ce_obj = json.loads(bytes(ce_raw).decode("utf-8", errors="ignore"))
            elif isinstance(ce_raw, str):
                ce_obj = json.loads(ce_raw) if ce_raw.strip() else {}
            elif isinstance(ce_raw, dict):
                ce_obj = ce_raw
            else:
                ce_obj = {}
        except Exception:
            ce_obj = {}
        for it in ce_obj.get("espec") or []:
            if not isinstance(it, dict):
                continue
            adj = it.get("adjunto")
            if adj is None:
                continue
            try:
                adj_id = int(str(adj).strip())
                id_col = int(str(it.get("id_colegio")).strip())
                espec_by_adjunto[adj_id] = id_col
            except Exception:
                continue

    espec_names: Dict[int, str] = {}
    id_colegio_set = set(espec_by_adjunto.values())
    if id_colegio_set:
        rows = (
            await db.execute(
                select(Especialidad.ID_COLEGIO_ESPE, Especialidad.ESPECIALIDAD)
                .where(Especialidad.ID_COLEGIO_ESPE.in_(id_colegio_set))
            )
        ).all()
        espec_names = {int(r[0]): (r[1] or "") for r in rows}

    out: List[MedicoDocOut] = []
    for did, label, original_name, path, ctype, size in doc_rows:
        base_pretty = pretty_label_base(label or "")
        pretty = base_pretty

        if (label or "").lower().startswith("resolucion"):
            espec_id = espec_by_adjunto.get(int(did))
            if espec_id:
                espec_name = espec_names.get(espec_id) or f"ID {espec_id}"
                pretty = f"Adjunto {espec_name}"

        url = url_archivo(path)

        out.append(
            MedicoDocOut(
                id=int(did),
                label=str(label or ""),
                pretty_label=pretty,
                file_name=str(original_name or ""),
                url=url,
                content_type=ctype,
                size=size,
            )
        )

    return out


LABEL_TO_FIELD = {
    "titulo": "attach_titulo",
    "matricula_nac": "attach_matricula_nac",
    "matricula_nacional": "attach_matricula_nac",
    "matricula_prov": "attach_matricula_prov",
    "resolucion": "attach_resolucion",
    "habilitacion_municipal": "attach_habilitacion_municipal",
    "cuit": "attach_cuit",
    "condicion_impositiva": "attach_condicion_impositiva",
    "anssal": "attach_anssal",
    "malapraxis": "attach_malapraxis",
    "cbu": "attach_cbu",
    "documento": "attach_dni",
    "dni": "attach_dni",
}


def _safe_name(filename: str) -> str:
    base = os.path.basename(filename or "")
    return base.replace("/", "_").replace("\\", "_")


async def _save_upload_for_medico(medico_id: int, up: UploadFile) -> dict:
    if not up or not up.filename:
        raise HTTPException(400, "Archivo no recibido")

    # Valida tipo real (magic bytes) y tamaño antes de escribir nada a disco.
    info = await validate_upload(up, DOCUMENTOS)

    folder_fs = MEDIA_URL / "medicos" / str(medico_id)
    folder_fs.mkdir(parents=True, exist_ok=True)

    # Nombre generado en vez de derivado del cliente: `_safe_name` limpiaba
    # separadores pero seguía dejando pasar extensiones dobles y permitía que
    # dos subidas se pisaran entre sí.
    safe_name = f"{uuid4().hex}{info.extension}"
    abs_path = folder_fs / safe_name
    abs_path.write_bytes(info.data)

    rel_path = f"{MEDIA_URL}/medicos/{medico_id}/{safe_name}"

    return {
        "safe_name": safe_name,
        "rel_path": rel_path,
        "size": info.size,
        "content_type": info.content_type,
        "abs_path": abs_path,
        "original_name": os.path.basename(info.original_name),
    }


@router.post("/{medico_id}/documentos")
async def upload_documento_medico(
    medico_id: int,
    file: UploadFile | None = File(None),
    adjunto: UploadFile | None = File(None),
    label: str | None = Form(None),
    db: AsyncSession = Depends(get_db),
):
    up = file or adjunto
    if up is None:
        raise HTTPException(400, "Archivo no recibido")

    med = await db.get(ListadoMedico, medico_id)
    if not med:
        raise HTTPException(404, "Médico no encontrado")

    try:
        saved = await _save_upload_for_medico(medico_id, up)
    except Exception as e:
        raise HTTPException(500, f"Error guardando el archivo: {e}")

    try:
        doc = Documento(
            medico_id=medico_id,
            label=label,
            original_name=saved["original_name"],
            filename=saved["safe_name"],
            content_type=saved["content_type"],
            size=saved["size"],
            path=saved["rel_path"],
        )
        db.add(doc)
        await db.flush()
    except SQLAlchemyError:
        try:
            saved["abs_path"].unlink(missing_ok=True)
        except Exception:
            pass
        await db.rollback()
        raise HTTPException(500, "Error registrando el documento en DB")

    try:
        if label:
            field = LABEL_TO_FIELD.get(label.strip().lower())
            if field and hasattr(med, field):
                setattr(med, field, saved["rel_path"])
            await db.flush()

        if label:
            lab = label.strip().lower()
            idx = None
            if lab == "resolucion":
                idx = 0
            else:
                m = re.match(r"resolucion_(\d+)$", lab)
                if m:
                    idx = int(m.group(1)) - 1

            if idx is not None:
                data = med.conceps_espec or {"conceps": [], "espec": []}
                espec = list(data.get("espec") or [])
                while len(espec) <= idx:
                    espec.append({"id_colegio": None, "n_resolucion": None, "fecha_resolucion": None, "adjunto": None})
                espec[idx]["adjunto"] = str(doc.id)
                data["espec"] = espec
                med.conceps_espec = data
                flag_modified(med, "conceps_espec")
                await db.flush()

        await db.commit()
        await db.refresh(doc)
    except Exception:
        await db.rollback()
        raise

    return {
        "id": int(doc.id),
        "file_name": doc.original_name,
        "url": "/" + str(doc.path).lstrip("/"),
        "pretty_label": label or "",
    }


@router.post("/register/{medico_id}/document")
async def upload_document(
    medico_id: int,
    file: UploadFile = File(...),
    label: str | None = Form(default=None),
    db: AsyncSession = Depends(get_db),
):
    med = await db.get(ListadoMedico, medico_id)
    if not med:
        raise HTTPException(404, "Médico no encontrado")

    folder = MEDIA_URL / "medicos" / str(medico_id)
    folder.mkdir(parents=True, exist_ok=True)

    safe_name = f"{int(datetime.now().timestamp())}_{(file.filename or 'doc').replace(' ', '_')}"
    dest = folder / safe_name

    content = await file.read()
    dest.write_bytes(content)

    doc = Documento(
        medico_id=medico_id,
        label=label,
        original_name=file.filename or "",
        filename=safe_name,
        content_type=file.content_type or "application/octet-stream",
        size=len(content),
        path=str(dest),
    )
    db.add(doc)

    if label:
        field = LABEL_TO_FIELD.get(label.strip().lower())
        if field and hasattr(med, field):
            setattr(med, field, str(dest))

    await db.flush()
    await db.commit()
    await db.refresh(doc)
    try:
        if label:
            lab = label.strip().lower()
            idx = None
            if lab == "resolucion":
                idx = 0
            else:
                m = re.match(r"resolucion_(\d+)$", lab)
                if m:
                    idx = int(m.group(1)) - 1

            if idx is not None:
                data = med.conceps_espec or {"conceps": [], "espec": []}
                espec = list(data.get("espec") or [])
                if 0 <= idx < len(espec):
                    espec[idx]["adjunto"] = str(doc.id)
                    data["espec"] = espec
                    med.conceps_espec = data
                    flag_modified(med, "conceps_espec")
                    await db.flush()
                    await db.commit()
    except Exception as e:
        print("UPLOAD_EXC:", repr(e))
    return {"ok": True, "doc_id": doc.id}


@router.post("/admin/register/{medico_id}/document")
async def admin_upload_document(
    medico_id: int,
    file: UploadFile = File(...),
    label: Optional[str] = Form(None),
    db: AsyncSession = Depends(get_db),
):
    med = await db.get(ListadoMedico, medico_id)
    if not med:
        raise HTTPException(404, "Médico no encontrado")

    folder = MEDIA_URL / "medicos" / str(medico_id)
    folder.mkdir(parents=True, exist_ok=True)

    safe_name = f"{int(datetime.now().timestamp())}_{(file.filename or 'doc').replace(' ', '_')}"
    dest = folder / safe_name

    content = await file.read()
    dest.write_bytes(content)

    doc = Documento(
        medico_id=medico_id,
        label=label,
        original_name=file.filename or "",
        filename=safe_name,
        content_type=file.content_type or "application/octet-stream",
        size=len(content),
        path=str(dest),
    )
    db.add(doc)

    if label:
        field = LABEL_TO_FIELD.get(label.strip().lower())
        if field and hasattr(med, field):
            setattr(med, field, str(dest))

    await db.flush()
    await db.commit()
    await db.refresh(doc)
    try:
        if label:
            lab = label.strip().lower()
            idx = None
            if lab == "resolucion":
                idx = 0
            else:
                m = re.match(r"resolucion_(\d+)$", lab)
                if m:
                    idx = int(m.group(1)) - 1

            if idx is not None:
                data = med.conceps_espec or {"conceps": [], "espec": []}
                espec = list(data.get("espec") or [])
                if 0 <= idx < len(espec):
                    espec[idx]["adjunto"] = str(doc.id)
                    data["espec"] = espec
                    med.conceps_espec = data
                    flag_modified(med, "conceps_espec")
                    await db.flush()
                    await db.commit()
    except Exception as e:
        print("ADMIN_UPLOAD_EXC:", repr(e))
    return {"ok": True, "doc_id": doc.id}


@router.post("/admin/save-continue", response_model=SaveContinueOut)
async def admin_save_continue(
    body: AdminSaveContinueIn,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    # Sobre un legajo que ya existe, los datos de cobro los toca solo quien tiene
    # `medico:editar_bancario` (igual que en PUT /medicos/{id}); el alta no lo pide.
    try:
        med = await save_medico_admin_draft(
            db,
            body,
            medico_id=body.medico_id,
            puede_editar_bancario=Scope.MEDICO_EDITAR_BANCARIO.value in (user.get("scopes") or []),
        )
    except ValueError as e:
        # El servicio avisa con ValueError; sin esto salía 500 (H-025).
        if str(e) == "Médico no encontrado":
            raise HTTPException(404, f"No existe el médico con ID {body.medico_id}.")
        raise HTTPException(422, str(e))
    return {"medico_id": int(med.ID), "ok": True}


@router.patch("/{medico_id}/estado")
async def set_estado_cuenta(medico_id: int, body: EstadoCuentaIn, db: AsyncSession = Depends(get_db)):
    """Activa, da de baja o vuelve a pendiente una cuenta. Fuera de `activo`, la
    persona pierde sus sesiones en el acto (ver `cambiar_estado_cuenta`)."""
    med = await db.get(ListadoMedico, medico_id)
    if not med:
        raise HTTPException(404, "Médico no encontrado")
    await cambiar_estado_cuenta(db, med, body.estado_cuenta, body.motivo_baja)
    return {
        "ok": True,
        "medico_id": medico_id,
        "estado_cuenta": med.estado_cuenta,
        "motivo_baja": med.motivo_baja,
    }


@router.patch("/{medico_id}/organizacion")
async def set_organizacion(
    medico_id: int, body: OrganizacionIn, db: AsyncSession = Depends(get_db)
):
    """Marca o desmarca un socio como organización (clínica, sanatorio, servicio).

    Es lo que consume la pantalla `/panel/servicios`, que arma su listado con
    `GET /api/medicos/all?es_organizacion=1`. El endpoint faltaba: el front ya
    lo llamaba y recibía 404, así que el toggle no guardaba nada.

    Va como PATCH de un solo campo —mismo criterio que `/{medico_id}/estado`— y
    no reusando `PUT /{medico_id}`: ese espera el legajo y pisaría con `None`
    cualquier campo que no venga, que es justo lo que no se quiere para un
    toggle de una casilla.
    """
    med = await db.get(ListadoMedico, medico_id)
    if not med:
        raise HTTPException(404, "Médico no encontrado")

    med.es_organizacion = body.es_organizacion
    await db.commit()
    return {
        "ok": True,
        "medico_id": medico_id,
        "es_organizacion": bool(med.es_organizacion),
    }


@router.post("/{medico_id}/renovar-password", response_model=RenovarPasswordOut)
async def renovar_password_medico(
    medico_id: int,
    response: Response,
    dep=Depends(get_current_user_with_scopes_and_role),
    db: AsyncSession = Depends(get_db),
):
    """"Renovar contraseña": el socio se la olvidó y el personal le genera una
    provisoria para dictársela. Ver `service.renovar_password`.

    Tres controles, además del de `enforce_authz`:

    * el permiso se chequea **acá también**, con los scopes leídos de la base:
      con `RBAC_ENFORCE=false` la matriz sólo registra el faltante y deja pasar,
      y esto no puede quedar abierto a cualquier sesión;
    * no sobre la propia cuenta: para eso está el cambio de contraseña, que
      pide la actual;
    * no sobre una cuenta con permisos que el operativo no tiene
      (`service.permisos_que_faltan`).

    Queda en `audit_log_general` como cualquier POST (quién, a quién, cuándo,
    desde dónde), sin la contraseña: el middleware no guarda el cuerpo de las
    respuestas exitosas.
    """
    operador, scopes, _rol = dep
    if Scope.MEDICO_RENOVAR_PASSWORD not in scopes:
        raise HTTPException(403, f"Falta el permiso '{Scope.MEDICO_RENOVAR_PASSWORD}'")

    med = await db.get(ListadoMedico, medico_id)
    if not med:
        raise HTTPException(404, "Médico no encontrado")
    if med.ID == operador.ID:
        raise HTTPException(
            400, "No podés renovar tu propia contraseña: cambiala desde tu perfil."
        )

    try:
        password, vence = await renovar_password(db, med, scopes_operador=scopes)
    except RenovacionNoPermitida as e:
        raise HTTPException(
            403,
            "No podés renovar la contraseña de esta cuenta: tiene permisos que vos "
            f"no tenés ({', '.join(e.faltan)}).",
        )

    log.info(
        "contraseña renovada: medico_id=%s por operador_id=%s", med.ID, operador.ID
    )
    # Lleva la contraseña en claro: que no quede en ninguna cache intermedia.
    response.headers["Cache-Control"] = "no-store"
    return RenovarPasswordOut(
        medico_id=med.ID,
        password_provisoria=password,
        vence=vence.replace(tzinfo=timezone.utc),
        horas_vigencia=HORAS_PASSWORD_PROVISORIA,
    )


@router.delete("/{medico_id}", status_code=204)
async def delete_medico(medico_id: int, db: AsyncSession = Depends(get_db)):
    med = await db.get(ListadoMedico, medico_id)
    if not med:
        raise HTTPException(404, "Médico no encontrado")
    await db.delete(med)
    await db.commit()


@router.delete("/{medico_id}/documentos/{doc_id}", status_code=204)
async def delete_documento(
    medico_id: int,
    doc_id: int,
    db: AsyncSession = Depends(get_db)):
    doc = await db.get(Documento, doc_id)
    if not doc or doc.medico_id != medico_id:
        raise HTTPException(status_code=404, detail="Documento no encontrado")

    label_norm = (doc.label or "").replace("attach_", "").lower()
    attach_field = LABEL_TO_FIELD.get(label_norm)

    if attach_field:
        medico = await db.get(ListadoMedico, medico_id)
        if medico:
            setattr(medico, attach_field, None)
            db.add(medico)

    try:
        path = doc.path
        if path and os.path.exists(path):
            os.remove(path)
    except Exception:
        pass

    await db.delete(doc)
    await db.commit()


from pydantic import BaseModel as _BaseModel


class AttachMapIn(_BaseModel):
    field: str
    doc_id: int | None


@router.patch("/{medico_id}/attach", status_code=204)
async def map_attach(
    medico_id: int,
    body: AttachMapIn,
    db: AsyncSession = Depends(get_db)):
    field = body.field
    if field not in LABEL_TO_FIELD.values():
        raise HTTPException(status_code=400, detail="Campo attach_* no permitido")

    if body.doc_id is not None:
        doc = await db.get(Documento, body.doc_id)
        if not doc or doc.medico_id != medico_id:
            raise HTTPException(status_code=404, detail="Documento inválido")

    medico = await db.get(ListadoMedico, medico_id)
    if not medico:
        raise HTTPException(status_code=404, detail="Médico no encontrado")

    setattr(medico, field, body.doc_id)
    db.add(medico)
    await db.commit()


@router.get("/{medico_id}/conceptos", response_model=List[MedicoConceptoOut])
async def listar_conceptos_medico(
    medico_id: int,
    db: AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user),
):
    medico_id = medico_objetivo(user, medico_id)
    store = (await db.execute(
        select(ListadoMedico.conceps_espec).where(ListadoMedico.ID == medico_id)
    )).scalar_one_or_none() or {"conceps": [], "espec": []}

    nro_list = [int(x) for x in (store.get("conceps") or [])]
    if not nro_list:
        return []

    rows = (await db.execute(
        select(Conceptos.id, Conceptos.nro_colegio, Conceptos.nombre)
        .where(Conceptos.nro_colegio.in_(nro_list))
    )).all()

    ids_by_nro: DefaultDict[int, List[int]] = defaultdict(list)
    name_by_nro: Dict[int, str] = {}
    for did, nro, nom in rows:
        n = int(nro)
        ids_by_nro[n].append(int(did))
        name_by_nro[n] = str(nom) if nom is not None else name_by_nro.get(n, None)

    all_desc_ids: List[int] = []
    for n in nro_list:
        all_desc_ids.extend(ids_by_nro.get(n, []))
    all_desc_ids = sorted(set(all_desc_ids))

    saldo_by_nro: Dict[int, Decimal] = {n: Decimal("0.00") for n in nro_list}
    if all_desc_ids:
        # Saldo = SUM(calculado_total - monto_aplicado) agrupado por descuento_id
        sal_rows = (await db.execute(
            select(
                Deduccion.descuento_id,
                func.coalesce(func.sum(Deduccion.calculado_total - Deduccion.monto_aplicado), 0),
            )
            .where(
                Deduccion.medico_id == medico_id,
                Deduccion.descuento_id.in_(all_desc_ids),
                Deduccion.estado.in_(["pendiente", "en_pago"]),
            )
            .group_by(Deduccion.descuento_id)
        )).all()
        id_to_nro: Dict[int, int] = {}
        for n, ids in ids_by_nro.items():
            for i in ids:
                id_to_nro[i] = n
        for cid, saldo in sal_rows:
            n = id_to_nro.get(int(cid))
            if n is not None:
                v = Decimal(str(saldo or 0)).quantize(Decimal("0.01"))
                saldo_by_nro[n] = (saldo_by_nro.get(n, Decimal("0.00")) + v).quantize(Decimal("0.01"))

    apps_by_nro: DefaultDict[int, List[ConceptoAplicacionOut]] = defaultdict(list)
    if all_desc_ids:
        DC, PG = Deduccion, Pago
        apps = (await db.execute(
            select(
                DC.descuento_id, DC.pago_id, PG.anio, PG.mes,
                DC.monto_aplicado, DC.porcentaje_aplicado, DC.created_at
            )
            .join(PG, PG.id == DC.pago_id)
            .where(
                DC.medico_id == medico_id,
                DC.descuento_id.in_(all_desc_ids),
            )
            .order_by(desc(PG.anio), desc(PG.mes), DC.created_at.desc())
        )).all()

        id_to_nro2: Dict[int, int] = {}
        for n, ids in ids_by_nro.items():
            for i in ids:
                id_to_nro2[i] = n

        for descuento_id, pago_id, anio, mes, monto, pct, created in apps:
            n = id_to_nro2.get(int(descuento_id))
            if n is None:
                continue
            apps_by_nro[n].append(ConceptoAplicacionOut(
                resumen_id=int(pago_id),
                periodo=f"{int(anio):04d}-{int(mes):02d}",
                created_at=created,
                monto_aplicado=Decimal(str(monto or 0)).quantize(Decimal("0.01")),
                porcentaje_aplicado=Decimal(str(pct or 0)).quantize(Decimal("0.01")),
            ))

    out: List[MedicoConceptoOut] = []
    for n in nro_list:
        out.append(MedicoConceptoOut(
            concepto_tipo="desc",
            concepto_id=n,
            concepto_nro_colegio=n,
            concepto_nombre=name_by_nro.get(n),
            saldo=saldo_by_nro.get(n, Decimal("0.00")),
            aplicaciones=apps_by_nro.get(n, []),
        ))
    return out


# ── Control de calidad del padrón ─────────────────────────────────────────────
# Sólo lectura: señala legajos con problemas, no corrige nada. Ver el docstring
# de `auditoria.py` para el criterio.

@router.get(
    "/auditoria/resumen",
    summary="Chequeos de calidad del padrón, con la cantidad de casos de cada uno",
)
async def auditoria_resumen(db: AsyncSession = Depends(get_db)):
    return {
        "total": int(
            (await db.execute(text("SELECT COUNT(*) FROM listado_medico"))).scalar_one()
            or 0
        ),
        "chequeos": await auditoria.contar(db),
    }


@router.get(
    "/auditoria/{chequeo_id}",
    summary="Legajos afectados por un chequeo",
)
async def auditoria_detalle(
    chequeo_id: str,
    limit: int = Query(50, ge=1, le=auditoria.MAX_FILAS),
    db: AsyncSession = Depends(get_db),
):
    if chequeo_id not in auditoria.POR_ID:
        raise HTTPException(404, "Chequeo inexistente")
    return await auditoria.detalle(db, chequeo_id, limit=limit)
