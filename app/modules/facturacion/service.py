import calendar
import datetime
import logging
from dataclasses import dataclass
from types import SimpleNamespace
import os
import re
import shutil
import uuid
from decimal import ROUND_DOWN, Decimal
from typing import Iterable, NamedTuple, Optional, Sequence

from fastapi import HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from pydantic import ValidationError
from sqlalchemy import String, and_, case, cast, func, insert, or_, select, tuple_, update
from sqlalchemy.orm import load_only
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.passwords import hash_password_inicial
from app.common.money import quantize_money
from app.common.dates import DIA_CORTE_ULTIMO, normalizar_dia_corte
from app.common.files import url_archivo
from app.common.uploads import DOCUMENTOS, validate_upload
from app.db.models import (
    Afiliado,
    AuditLog,
    AuditLogFacturacion,
    Clinicas,
    CodigoObraSocial,
    DetalleFacturacionCMC,
    Documento,
    Especialidad,
    FacturacionArchivo,
    FacturacionArchivoItem,
    FacturacionCMC,
    Galeno,
    ListadoMedico,
    NomencladorCMC,
    ObrasSociales,
    PeriodoMedicoActual,
    Valor,
)
from app.auth.identidad import asignar_rol_base_si_falta
from app.db.models.medico import ESTADO_ACTIVO
from app.modules.medicos.helpers import parse_conceps_espec
from app.modules.nomenclador import service as service_nm
from app.modules.facturacion import documentacion, historial
from app.modules.facturacion.estados import ARCHIVADA, ELIMINADA, FUERA_DE_FACTURA
from app.modules.nomenclador import alta_os, service_vias
from app.modules.nomenclador.service import LookupError as PrecioLookupError

from app.modules.facturacion.schemas import (
    AfiliadoCreate,
    AfiliadoUpdate,
    AfiliadoRefOut,
    AuditoriaEventoOut,
    ClinicaCreate,
    ClinicaUpdate,
    EstadoFichaOut,
    FacturaRead,
    GuardadoResponse,
    HistorialEventoOut,
    MoverPeriodoPayload,
    MoverPeriodoResponse,
    NomencladorRefOut,
    ObraSocialRefOut,
    PrecioResponse,
    PrestacionCrudaOut,
    PrestacionesComplementariaCreate,
    PrestacionesCreate,
    PrestacionFichaOut,
    PrestacionItem,
    AutorizacionExistente,
    PrestacionRead,
    PrestacionUpdate,
    SocioRefOut,
)

log = logging.getLogger(__name__)

FUENTE_PRECIO = "nm_historial_precio_codigo"
CODIGOS_NO_PERMITIDOS = {"5000", "6000"}

# Códigos cuya carga habilita sumar un pediatra al equipo (parto / cesárea). El
# pediatra factura su PROPIO código con su propia especialidad — esto sólo gatilla
# la opción en el formulario y la validación del payload (decisión usuario 2026-09-17).
CODIGOS_CON_PEDIATRA: frozenset[str] = frozenset({"110401", "110403"})
ROL_PEDIATRA = "pediatra"
# Letra en la columna legacy `tpo_funcion` (misma que 'H'/'HG'/'G'/'A'). Verificado en
# producción que 'P' no la usa ninguna fila existente (ver docs/api/ auditoría 2026-09-17).
TPO_FUNCION_PEDIATRA = "P"
TIPO_PRESTADOR_PEDIATRA = "Pediatra"
MAX_PEDIATRAS = 1
# Ayudante del equipo. Por montos se lo reconoce si cobra la columna `ayudante`, pero un
# código sin precio (o con la ayudantía en $0) deja la fila toda en 0 y por montos no se
# distingue del cirujano: el rol explícito (o la marca `sin_valorizar="A"`) lo dice.
ROL_AYUDANTE = "ayudante"
TPO_FUNCION_AYUDANTE = "A"

# O.S. que además de la fecha de práctica llevan «Fecha de prescripción», obligatoria
# (OSSEG 426 y OSSEG Complementaria 271, decisión usuario 2026-11-29). En el resto no se
# pide y la columna queda NULL. El front tiene la misma lista (`facturacion/constants.ts`).
OBRAS_CON_FECHA_PRESCRIPCION: frozenset[str] = frozenset({"426", "271"})


def exige_fecha_prescripcion(cod_obra) -> bool:
    return str(cod_obra or "").strip().lstrip("0") in OBRAS_CON_FECHA_PRESCRIPCION


def fecha_prescripcion_de(cod_obra, fecha: Optional[datetime.date]) -> Optional[datetime.date]:
    """La fecha de prescripción que lleva una fila de la O.S. `cod_obra`: 422 si la exige
    y no vino; `None` si no la usa, aunque haya venido una."""
    if not exige_fecha_prescripcion(cod_obra):
        return None
    if fecha is None:
        raise HTTPException(422, f"La obra social {cod_obra} exige la fecha de prescripción.")
    return fecha


# Estados de la cabecera `facturacion`:
#   "A" = abierta (período en carga; se crea al cargar la primera prestación).
#   "C" = cerrada (período liquidable). Los históricos importados de CMC usaban
#   "L"/"LC"; se normalizan a "C", pero los seguimos aceptando como cerrados por
#   compatibilidad con datos aún no migrados.
FACTURA_ESTADO_ABIERTA = "A"
FACTURA_ESTADO_CERRADA = "C"
FACTURA_ESTADOS_CERRADOS = ("C", "L", "LC")
FACTURA_ESTADO_ARCHIVADA = ARCHIVADA

# Fase MÉDICO de la cabecera (`estado_doctor`): 'A' abierta / 'C' cerrada.
DOCTOR_ABIERTA = "A"
DOCTOR_CERRADA = "C"

# Quién carga la prestación (columna `detalle_facturacion.origen_carga`).
ORIGEN_MEDICO = "medico"
ORIGEN_COLEGIO = "colegio"

# `detalle_facturacion.tipo_orden` — 'S' cuando la prestación se hizo en una clínica
# (`cod_clinica` presente), sea la clínica el prestador o sólo el ámbito. NULL cuando el
# médico factura por sí mismo sin clínica.
#
# ⚠ Es una MARCA, no el discriminador: `tipo_orden='S'` NO distingue "Sanatorio" de
# "Honorarios individuales" (ambos casos la llevan). La fuente de verdad para eso es
# `tipo` — la columna legacy queda poblada sólo para que se vea al mirar la tabla a mano,
# y nada del código depende de ella (decisión usuario 2026-07-31). Ningún módulo aguas
# abajo (liquidación, lotes, exports) la lee.
TIPO_ORDEN_SANATORIO = "S"

# `tipo` (categorización única de la prestación) y la categoría del nomenclador que
# dispara la regla de gasto 0 bajo sanatorio.
TIPO_SANATORIO = "Sanatorio"
CATEGORIA_HONORARIOS_INDIVIDUALES = "Honorarios individuales"
TIPO_PRACTICA = "Practica"
TIPO_CONSULTA = "Consulta"
# Categorías del código que pasan tal cual a `tipo`. Sin categoría (o con una que no es
# ninguna de éstas) la prestación es Practica (decisión usuario 2026-10-07, reemplaza a la
# regla por rango de código del 2026-08-28: ≤419999 Practica, resto Consulta).
_TIPOS_DE_CATEGORIA = {TIPO_CONSULTA, TIPO_PRACTICA, CATEGORIA_HONORARIOS_INDIVIDUALES, TIPO_SANATORIO}


def tipo_de_categoria(categoria: Optional[str]) -> str:
    """`tipo` para la categoría del código en la obra social; Practica si no tiene."""
    c = (categoria or "").strip()
    return c if c in _TIPOS_DE_CATEGORIA else TIPO_PRACTICA

# Ventana por defecto cuando la OS no define `dia_corte` (20 = del 20 al 20).
DIA_CORTE_DEFAULT = 20

UPLOAD_ROOT_FACTURAS = os.path.join("uploads", "facturas")


async def _guardar_documento_factura(factura_id: int, archivo: Optional[UploadFile]) -> Optional[str]:
    """Guarda el comprobante de una factura en uploads/facturas/{id}/ (mismo patrón
    que ObraSocialDocumento / Documento médico). Devuelve el path relativo servido por
    /uploads, o None si no vino archivo."""
    if not archivo or not archivo.filename:
        return None

    # Valida tipo real y tamaño antes de escribir (ver app/common/uploads.py).
    info = await validate_upload(archivo, DOCUMENTOS)

    dest_dir = os.path.join(UPLOAD_ROOT_FACTURAS, str(factura_id))
    os.makedirs(dest_dir, exist_ok=True)
    filename = f"{uuid.uuid4().hex}{info.extension}"
    dest_path = os.path.join(dest_dir, filename).replace("\\", "/")

    def _write():
        with open(dest_path, "wb") as f:
            f.write(info.data)

    await run_in_threadpool(_write)
    return dest_path


_MESES = [
    "", "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
    "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre",
]


# ── Autocomplete de médicos (con especialidades + condición impositiva) ──────
async def buscar_medicos(db: AsyncSession, q: str, limit: int) -> list[dict]:
    """Autocomplete de médicos por nombre, NRO_SOCIO o matrícula (MATRICULA_PROV).
    Además del cod/nombre/matrícula de siempre, resuelve `condicion_impositiva` y las
    especialidades del médico (mismo shape que `GET /medicos/{id}/especialidades`),
    en batch (sin N+1)."""
    M = ListadoMedico
    cond = M.NOMBRE.ilike(f"%{q}%")
    if q.isdigit():
        cond = or_(M.NRO_SOCIO == int(q), M.MATRICULA_PROV == int(q), cond)
    # NOMBRE es obligatorio en la respuesta (MedicoBuscarOut.nombre: str). Hay
    # filas legacy con NOMBRE NULL (dato incompleto, no un médico usable en un
    # selector) que igual pueden calzar por NRO_SOCIO/MATRICULA — sin este
    # filtro, buscar exactamente ese número tira un 500 de validación.
    # Orden de prioridad de coincidencia — mismo criterio que el filtro en memoria
    # del front (`filtrarYOrdenar`, components/localSearch.ts): Nº de socio >
    # Matrícula > Nombre y, dentro de cada campo, "empieza con" antes que
    # "contiene". Sin este ORDER BY, el buscador remoto (el que usan las pantallas
    # sin precarga, p.ej. /panel/facturacion/detalle-medico) devolvía las filas en
    # el orden arbitrario de la tabla.
    nro_socio_txt = cast(M.NRO_SOCIO, String)
    matricula_txt = cast(M.MATRICULA_PROV, String)
    orden = case(
        (nro_socio_txt.like(f"{q}%"), 0),
        (nro_socio_txt.like(f"%{q}%"), 1),
        (matricula_txt.like(f"{q}%"), 2),
        (matricula_txt.like(f"%{q}%"), 3),
        (M.NOMBRE.ilike(f"{q}%"), 4),
        else_=5,
    )

    rows = list(
        (await db.execute(
            select(M)
            .where(cond, M.NOMBRE.isnot(None))
            .order_by(orden, M.NOMBRE)
            .limit(limit)
        ))
        .scalars()
        .all()
    )
    return await _medicos_con_especialidades(db, rows)


async def listar_medicos_todos(db: AsyncSession) -> list[dict]:
    """Precarga completa para `GET /medicos/todos`: el front de Carga de
    Facturación trae la tabla entera una vez (~4.500 filas) y filtra en memoria,
    en vez de un pedido por cada tecleo. Mismo shape que `buscar_medicos`, sin
    filtro de texto ni tope de fila.

    Excluye NOMBRE NULL — ver el comentario en `buscar_medicos`. Ahí un dato
    incompleto era invisible (ningún texto/número lo matchea por accidente);
    acá, sin filtro de texto, entraba siempre y tiraba 500 en cada carga."""
    M = ListadoMedico
    # Solo las columnas que usa `_medicos_con_especialidades`: el registro completo
    # (domicilios, adjuntos, credenciales…) multiplicaba lo que se lee y se arma para
    # ~3.700 filas en cada apertura del formulario.
    rows = list(
        (await db.execute(
            select(M)
            .options(load_only(
                M.ID, M.NRO_SOCIO, M.NOMBRE, M.MATRICULA_PROV, M.CATEGORIA,
                M.condicion_impositiva, M.es_organizacion, M.conceps_espec,
            ))
            .where(M.NOMBRE.isnot(None))
            .order_by(M.NOMBRE)
        ))
        .scalars()
        .all()
    )
    return await _medicos_con_especialidades(db, rows)


async def _medicos_con_especialidades(db: AsyncSession, rows: list) -> list[dict]:
    # Especialidades de cada médico (desde conceps_espec), + ids a resolver en batch.
    espec_por_medico: dict[int, list[dict]] = {}
    ids_especialidad: set[int] = set()
    ids_adjunto: set[int] = set()
    for m in rows:
        obj = parse_conceps_espec(m.conceps_espec)
        items = []
        for it in obj["espec"]:
            if not isinstance(it, dict):
                continue
            try:
                eid = int(it.get("id_colegio"))
            except (TypeError, ValueError):
                continue
            adj_raw = it.get("adjunto")
            adj_id = int(adj_raw) if str(adj_raw or "").strip().isdigit() else None
            ids_especialidad.add(eid)
            if adj_id:
                ids_adjunto.add(adj_id)
            items.append({
                "id": eid,
                "n_resolucion": it.get("n_resolucion") or None,
                "fecha_resolucion": it.get("fecha_resolucion") or None,
                "adjunto_id": adj_id,
            })
        espec_por_medico[m.ID] = items

    nombre_map: dict[int, str] = {}
    if ids_especialidad:
        esp_rows = (await db.execute(
            select(Especialidad.ID_COLEGIO_ESPE, Especialidad.ESPECIALIDAD)
            .where(Especialidad.ID_COLEGIO_ESPE.in_(ids_especialidad))
        )).all()
        nombre_map = {int(eid): nombre for eid, nombre in esp_rows}

    path_map: dict[int, str] = {}
    if ids_adjunto:
        doc_rows = (await db.execute(
            select(Documento.id, Documento.path).where(Documento.id.in_(ids_adjunto))
        )).all()
        path_map = {int(did): f"/{str(p).lstrip('/')}" for did, p in doc_rows if p}

    out: list[dict] = []
    for m in rows:
        especialidades = [
            {
                "id": it["id"],
                "nombre": nombre_map.get(it["id"]),
                "n_resolucion": it["n_resolucion"],
                "fecha_resolucion": it["fecha_resolucion"],
                "adjunto_id": it["adjunto_id"],
                "adjunto_url": path_map.get(it["adjunto_id"]) if it["adjunto_id"] else None,
            }
            for it in espec_por_medico.get(m.ID, [])
        ]
        out.append({
            "cod": str(m.NRO_SOCIO),
            "nombre": m.NOMBRE,
            "matricula": m.MATRICULA_PROV,
            "categoria": m.CATEGORIA,
            "condicion_impositiva": m.condicion_impositiva,
            "es_organizacion": bool(m.es_organizacion),
            "especialidades": especialidades,
        })
    return out


async def buscar_clinicas(db: AsyncSession, q: str, limit: int) -> list[dict]:
    """Autocomplete de clínicas/organizaciones — misma tabla `listado_medico` que
    `buscar_medicos`, filtrada por `es_organizacion=1`. Por nombre, NRO_SOCIO,
    documento o CUIT."""
    M = ListadoMedico
    filtros = [M.es_organizacion == True]  # noqa: E712 (comparación explícita, columna bool)
    if q.isdigit():
        filtros.append(or_(
            M.NRO_SOCIO == int(q), M.NOMBRE.ilike(f"%{q}%"),
            M.DOCUMENTO == q, M.CUIT == q,
        ))
    else:
        filtros.append(M.NOMBRE.ilike(f"%{q}%"))
    rows = list((await db.execute(select(M).where(*filtros).limit(limit))).scalars().all())
    return [
        {
            "cod": m.NRO_SOCIO,
            "nombre": m.NOMBRE,
            # DOCUMENTO/CUIT declarados String en el modelo pero vuelven como int del
            # ORM en filas legacy (columna tipada numérica en la DB) → castear a str
            # explícito; Pydantic v2 (a diferencia de v1) no coerciona int→str solo.
            "documento": str(m.DOCUMENTO) if m.DOCUMENTO else None,
            "cuit": str(m.CUIT) if m.CUIT else None,
            "localidad": m.localidad or None,
        }
        for m in rows
    ]


async def listar_clinicas_todas(db: AsyncSession) -> list[dict]:
    """Precarga completa para `GET /clinicas/todas`: mismo criterio que
    `buscar_clinicas` (es_organizacion=1) pero sin filtro de texto ni tope de
    fila — el front de Carga de Facturación la trae una sola vez y filtra en
    memoria, igual que `/medicos/todos` y `/obras-sociales/todas`."""
    M = ListadoMedico
    rows = list(
        (await db.execute(
            select(M).where(M.es_organizacion == True).order_by(M.NOMBRE)  # noqa: E712
        )).scalars().all()
    )
    return [
        {
            "cod": m.NRO_SOCIO,
            "nombre": m.NOMBRE,
            "documento": str(m.DOCUMENTO) if m.DOCUMENTO else None,
            "cuit": str(m.CUIT) if m.CUIT else None,
            "localidad": m.localidad or None,
        }
        for m in rows
    ]


async def get_clinica_by_nombre(db: AsyncSession, nombre: str) -> Optional[ListadoMedico]:
    """Duplicado sólo contra otras CLÍNICAS (es_organizacion=1) — no contra médicos: esta
    tabla nunca tuvo unicidad de NOMBRE entre médicos, y no es esta alta la que debe
    imponerla ahí. La collation utf8_spanish2_ci de NOMBRE ya hace la comparación
    case-insensitive, sin necesidad de ilike/LOWER()."""
    stmt = select(ListadoMedico).where(
        ListadoMedico.es_organizacion == True,  # noqa: E712
        ListadoMedico.NOMBRE == nombre,
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def crear_clinica(db: AsyncSession, payload: ClinicaCreate) -> dict:
    """Alta rápida de clínica — mismo patrón que `crear_afiliado`: un único campo
    obligatorio, todo lo demás server_default. `NRO_SOCIO` no tiene generación automática
    en esta tabla: se calcula acá como MAX(NRO_SOCIO)+1 sobre toda `listado_medico`
    (médicos y clínicas comparten el mismo espacio de IDs — es el `cod` que se persiste
    en `cod_clinica`). Sin lock explícito: app interna, baja concurrencia, sin precedente
    de `SELECT...FOR UPDATE` en el resto del código (riesgo de colisión aceptado)."""
    if await get_clinica_by_nombre(db, payload.nombre):
        raise HTTPException(409, f"Ya existe una clínica con el nombre '{payload.nombre}'")

    nuevo_cod = (await db.execute(
        select(func.coalesce(func.max(ListadoMedico.NRO_SOCIO), 0) + 1)
    )).scalar_one()

    clinica = ListadoMedico(
        NOMBRE=payload.nombre,
        NRO_SOCIO=nuevo_cod,
        # La clínica no tiene matrícula propia — se le asigna el mismo número que
        # su NRO_SOCIO, así queda identificable donde el resto del panel busca por
        # MATRICULA_PROV (ver `buscar_medicos`, más arriba).
        MATRICULA_PROV=nuevo_cod,
        # `estado_cuenta` nace en 'pendiente' (el flujo de solicitud/aprobación);
        # el alta rápida de clínica queda operativa de inmediato.
        estado_cuenta=ESTADO_ACTIVO,
        es_organizacion=True,
        # Única columna de la tabla sin server_default — sin esto el INSERT falla.
        hashed_password=hash_password_inicial(),
    )
    db.add(clinica)
    await db.flush()
    await asignar_rol_base_si_falta(db, clinica.ID)
    await db.commit()
    await db.refresh(clinica)
    return {
        "cod": clinica.NRO_SOCIO,
        "nombre": clinica.NOMBRE,
        "documento": str(clinica.DOCUMENTO) if clinica.DOCUMENTO else None,
        "cuit": str(clinica.CUIT) if clinica.CUIT else None,
        "localidad": clinica.localidad or None,
    }


async def actualizar_clinica(db: AsyncSession, cod: int, payload: ClinicaUpdate) -> dict:
    """Edición de una clínica (lápiz de la carga): el nombre. Las prestaciones la
    referencian por `cod_clinica` (el número), así que no hay nada que propagar."""
    clinica = (await db.execute(
        select(ListadoMedico).where(
            ListadoMedico.NRO_SOCIO == cod,
            ListadoMedico.es_organizacion == True,  # noqa: E712
        )
    )).scalar_one_or_none()
    if clinica is None:
        raise HTTPException(404, f"Clínica '{cod}' no encontrada")
    otra = await get_clinica_by_nombre(db, payload.nombre)
    if otra is not None and otra.NRO_SOCIO != cod:
        raise HTTPException(409, f"Ya existe una clínica con el nombre '{payload.nombre}'")
    clinica.NOMBRE = payload.nombre
    await db.commit()
    await db.refresh(clinica)
    return {
        "cod": clinica.NRO_SOCIO,
        "nombre": clinica.NOMBRE,
        "documento": str(clinica.DOCUMENTO) if clinica.DOCUMENTO else None,
        "cuit": str(clinica.CUIT) if clinica.CUIT else None,
        "localidad": clinica.localidad or None,
    }


async def eliminar_clinica(db: AsyncSession, cod: int) -> None:
    """Baja de una clínica. Bloquea si tiene prestaciones vivas (no anuladas) que la
    referencian por `cod_clinica` — mismo criterio que `eliminar_afiliado`."""
    clinica = (await db.execute(
        select(ListadoMedico).where(
            ListadoMedico.NRO_SOCIO == cod,
            ListadoMedico.es_organizacion == True,  # noqa: E712
        )
    )).scalar_one_or_none()
    if clinica is None:
        raise HTTPException(404, f"Clínica '{cod}' no encontrada")

    usos = (await db.execute(
        select(func.count())
        .select_from(DetalleFacturacionCMC)
        .where(
            DetalleFacturacionCMC.cod_clinica == cod,
            DetalleFacturacionCMC.estado != "X",
        )
    )).scalar_one()
    if usos:
        raise HTTPException(
            409,
            f"La clínica '{clinica.NOMBRE}' tiene {usos} prestación/es cargada/s y no se "
            "puede eliminar. Anulá esas prestaciones primero.",
        )

    await db.delete(clinica)
    await db.commit()


# ── Helpers de período (formato "YYYYMM") ────────────────────────────────────
def _periodo_to_date(periodo: str) -> datetime.date:
    try:
        return datetime.date(int(periodo[:4]), int(periodo[4:6]), 1)
    except (ValueError, IndexError):
        raise HTTPException(422, f"Período inválido: '{periodo}' (se espera YYYYMM)")


def _shift_periodo(periodo: str, months: int) -> str:
    d = _periodo_to_date(periodo)
    total = d.year * 12 + (d.month - 1) + months
    y, m = divmod(total, 12)
    return f"{y}{m + 1:02d}"


def periodo_label(periodo: str) -> str:
    d = _periodo_to_date(periodo)
    return f"{_MESES[d.month]} {d.year}"


def _add_month(year: int, month: int, delta: int) -> tuple[int, int]:
    total = year * 12 + (month - 1) + delta
    y, m = divmod(total, 12)
    return y, m + 1


# ── Ventana por OS (dia_corte) ───────────────────────────────────────────────
def _dia_efectivo(dia_corte: int, year: int, month: int) -> int:
    """Día de corte real del mes: desde el 28 es el último día (28/29/30/31 según el
    mes), el resto se respeta tal cual."""
    if normalizar_dia_corte(dia_corte) == DIA_CORTE_ULTIMO:
        return calendar.monthrange(year, month)[1]
    return dia_corte


def fecha_a_periodo(fecha: datetime.date, dia_corte: int) -> str:
    """Período "YYYYMM" al que pertenece una fecha de servicio según la ventana de
    la OS.

    `dia_corte = D` (del D al D, convención "hacia atrás"): el período del mes M abarca
    ``[día D del mes M-1, día D del mes M)``. Por lo tanto una fecha con día >= D
    pertenece al mes siguiente. Ej. (D=20): 10/jul → 202607; 25/jun → 202607; 10/jun →
    202606. La ventana de 202607 es [20/jun, 20/jul). Con "último día del mes" D es el
    último día real de cada mes.
    """
    y, m = fecha.year, fecha.month
    if fecha.day >= _dia_efectivo(dia_corte, y, m):
        y, m = _add_month(y, m, 1)
    return f"{y}{m:02d}"


def ventana_periodo(periodo: str, dia_corte: int) -> tuple[datetime.date, datetime.date]:
    """Rango de fechas de servicio del período ``[inicio, fin)`` según la ventana.
    Sirve tanto para ubicar la prestación como para el plazo operativo de carga/cierre."""
    y = int(periodo[:4])
    m = int(periodo[4:6])
    py, pm = _add_month(y, m, -1)
    inicio = datetime.date(py, pm, _dia_efectivo(dia_corte, py, pm))
    fin = datetime.date(y, m, _dia_efectivo(dia_corte, y, m))
    return inicio, fin


async def _get_dia_corte(db: AsyncSession, cod_obra: str) -> int:
    """`dia_corte` configurado en la OS (por NRO_OBRASOCIAL). Default 20 si no existe."""
    try:
        nro = _cod_obra_to_int(cod_obra)
    except HTTPException:
        return DIA_CORTE_DEFAULT
    dc = (await db.execute(
        select(ObrasSociales.dia_corte).where(ObrasSociales.NRO_OBRASOCIAL == nro)
    )).scalar_one_or_none()
    return int(dc) if dc else DIA_CORTE_DEFAULT


# ── Auto-cierre del período médico por dia_corte ─────────────────────────────
def periodo_medico_por_fecha(hoy: datetime.date, dia_corte: int) -> str:
    """Período que le toca cargar al médico HOY, según el `dia_corte` de la OS.

    El corte se evalúa en `dia_corte + 1`: el médico carga el período viejo TODO el
    día de corte inclusive, y recién pasa al siguiente al día siguiente. Con "último día
    del mes" eso es el 1.º del mes siguiente."""
    y, m = hoy.year, hoy.month
    if hoy.day >= _dia_efectivo(dia_corte, y, m) + 1:
        y, m = _add_month(y, m, 1)
    return f"{y}{m:02d}"


async def _avanzar_puntero_a_objetivo(
    db: AsyncSession, row: PeriodoMedicoActual, dia_corte: int, hoy: datetime.date,
) -> int:
    """Avanza UN puntero hasta el período que le toca hoy (monotónico: nunca retrocede
    un avance manual ya adelantado). Cierra `estado_doctor` A→C de las cabeceras que
    quedan atrás, con el mismo scoping que `avanzar_periodo_medico` (si es un override,
    solo esa OS; si es el global, excluye las OS con override propio). Devuelve la
    cantidad de cabeceras cerradas (0 si no hubo que avanzar)."""
    objetivo = periodo_medico_por_fecha(hoy, dia_corte)
    if objetivo <= row.periodo:
        return 0

    cond = [
        FacturacionCMC.periodo < objetivo,
        FacturacionCMC.estado_doctor == DOCTOR_ABIERTA,
    ]
    if row.obra_social_id is not None:
        cond.append(FacturacionCMC.cod_obr == str(row.obra_social_id))
    else:
        overrides = (await db.execute(
            select(PeriodoMedicoActual.obra_social_id)
            .where(PeriodoMedicoActual.obra_social_id.is_not(None))
        )).scalars().all()
        if overrides:
            cond.append(FacturacionCMC.cod_obr.notin_([str(o) for o in overrides]))

    cabeceras = list((await db.execute(select(FacturacionCMC).where(*cond))).scalars().all())
    for c in cabeceras:
        c.estado_doctor = DOCTOR_CERRADA

    row.periodo = objetivo
    row.updated_at = datetime.datetime.utcnow()
    return len(cabeceras)


async def asegurar_puntero_propio(db: AsyncSession, nro_obra_social: int) -> Optional[PeriodoMedicoActual]:
    """Crea el puntero de período propio de la OS (copia del global) si no lo tiene.
    Así su `dia_corte` cierra SOLO su período y nunca el global, que comparten todas
    las OS sin puntero propio. No hace commit. `None` si no hay global del que copiar."""
    propio = (await db.execute(
        select(PeriodoMedicoActual).where(PeriodoMedicoActual.obra_social_id == nro_obra_social)
    )).scalar_one_or_none()
    if propio is not None:
        return propio
    global_ = (await db.execute(
        select(PeriodoMedicoActual).where(PeriodoMedicoActual.obra_social_id.is_(None))
    )).scalar_one_or_none()
    if global_ is None:
        return None
    propio = PeriodoMedicoActual(obra_social_id=nro_obra_social, periodo=global_.periodo)
    db.add(propio)
    await db.flush()
    return propio


async def asegurar_periodo_medico_vigente(db: AsyncSession, cod_obra: str) -> str:
    """Safety-net lazy: antes de cargar/consultar, avanza el puntero de la OS si ya
    venció su `dia_corte`. Garantiza que un médico nunca cargue en un período vencido
    aunque el cron de cierre no haya corrido. Devuelve el período vigente.

    El puntero GLOBAL (lo comparten todas las OS sin puntero propio) se avanza
    siempre con el corte por defecto, igual que el cron — nunca con el de una OS en
    particular: si no, una OS con corte 5 cerraría el día 6 el período de todas. Una
    OS sin puntero propio pero con corte distinto del default recibe uno propio."""
    nro = _cod_obra_to_int(cod_obra)
    dia_corte = await _get_dia_corte(db, cod_obra)
    row = (await db.execute(
        select(PeriodoMedicoActual).where(PeriodoMedicoActual.obra_social_id == nro)
    )).scalar_one_or_none()
    if row is None and dia_corte != DIA_CORTE_DEFAULT:
        row = await asegurar_puntero_propio(db, nro)
    if row is None:
        row = (await db.execute(
            select(PeriodoMedicoActual).where(PeriodoMedicoActual.obra_social_id.is_(None))
        )).scalar_one_or_none()
        if row is None:
            raise HTTPException(422, "No hay período de médico configurado")
        dia_corte = DIA_CORTE_DEFAULT

    await _avanzar_puntero_a_objetivo(db, row, dia_corte, datetime.date.today())
    await db.commit()
    return row.periodo


async def cerrar_periodos_medico_vencidos(db: AsyncSession) -> dict:
    """Recorre TODOS los punteros (global + overrides) y avanza los que ya vencieron
    según el `dia_corte` de su OS. Pensado para un cron diario; idempotente (correrlo
    de más no hace nada si ya está al día)."""
    hoy = datetime.date.today()
    rows = list((await db.execute(select(PeriodoMedicoActual))).scalars().all())

    detalle: list[dict] = []
    total_cabeceras = 0
    avanzadas = 0
    for row in rows:
        saliente = row.periodo
        if row.obra_social_id is not None:
            dia_corte = await _get_dia_corte(db, str(row.obra_social_id))
        else:
            dia_corte = DIA_CORTE_DEFAULT
        cerradas = await _avanzar_puntero_a_objetivo(db, row, dia_corte, hoy)
        if row.periodo != saliente:
            avanzadas += 1
            total_cabeceras += cerradas
            detalle.append({
                "obra_social_id": row.obra_social_id,
                "periodo_saliente": saliente,
                "periodo_nuevo": row.periodo,
                "cabeceras_cerradas": cerradas,
            })

    await db.commit()
    return {
        "os_avanzadas": avanzadas,
        "cabeceras_cerradas": total_cabeceras,
        "detalle": detalle,
    }


# ── Afiliados ────────────────────────────────────────────────────────────────
async def get_afiliado_by_dni(db: AsyncSession, dni: str) -> Optional[Afiliado]:
    stmt = select(Afiliado).where(Afiliado.dni == dni)
    return (await db.execute(stmt)).scalar_one_or_none()


_SEPARADORES_NUMERO = (".", "-", "/", " ")


def numero_compacto(valor: str) -> str:
    """El número de afiliado sin puntos, guiones, barras ni espacios."""
    for s in _SEPARADORES_NUMERO:
        valor = valor.replace(s, "")
    return valor


def _numero_compacto_sql(columna):
    """`numero_compacto` del lado de la base."""
    for s in _SEPARADORES_NUMERO:
        columna = func.replace(columna, s, "")
    return columna


async def buscar_afiliados(db: AsyncSession, q: str, limit: int) -> list[Afiliado]:
    """Autocomplete de afiliados.

    * Por nombre: tienen que estar todas las palabras, en cualquier orden.
    * Por número: que empiece con lo escrito, sin contar puntos, guiones, barras,
      espacios. Con 4 caracteres o más tampoco cuentan los ceros a la izquierda (de
      ninguno de los dos lados); con menos, «00011» traería todo lo que empieza con 11.

    Primero la coincidencia exacta, así no queda fuera del límite.
    """
    A = Afiliado
    texto = " ".join(q.split())
    palabras = [p for p in re.split(r"[\s,]+", texto) if p]
    if not palabras:
        return []

    condiciones = [and_(*(A.nombre.contains(p, autoescape=True) for p in palabras))]
    orden = [(or_(A.dni == texto, A.nombre == texto), 0)]

    compacto = numero_compacto(texto)
    # Varias palabras sin ningún dígito son un nombre, no un número.
    es_numero = re.fullmatch(r"[A-Za-z0-9]+", compacto) is not None and (
        len(palabras) == 1 or any(c.isdigit() for c in compacto)
    )
    if es_numero:
        numero = _numero_compacto_sql(A.dni)
        sin_ceros = compacto.lstrip("0")
        if len(sin_ceros) >= 4:
            # `sin_ceros` es sólo letras y dígitos: no hace falta escaparlo.
            igual = numero.regexp_match(f"^0*{sin_ceros}$")
            empieza = numero.regexp_match(f"^0*{sin_ceros}")
        else:
            igual = numero == compacto
            empieza = numero.startswith(compacto)
        condiciones.append(empieza)
        orden += [(igual, 1), (numero.startswith(compacto), 2)]

    stmt = (
        select(A)
        .where(or_(*condiciones))
        .order_by(case(*orden, else_=3), A.nombre.asc(), A.id.asc())
        .limit(limit)
    )
    return list((await db.execute(stmt)).scalars().all())


# Nombre que devuelven los validadores en modo simulado: no es un paciente.
_NOMBRE_SIMULADO = "AFILIADO SIMULADO"


async def registrar_afiliados_nuevos(
    db: AsyncSession, pacientes: Iterable[tuple[Optional[str], Optional[str]]], usuario: str,
) -> int:
    """Agrega al padrón los pacientes `(número, nombre)` de cargas ya grabadas
    (validaciones e importadores) que todavía no estén. Devuelve cuántos sumó.

    * Sin un número válido no se registra: sólo por nombre se llenaría de repetidos.
    * El que ya está —con el mismo número, aunque cambien los separadores— no se toca.

    Se llama **después** del commit de la carga y hace el suyo: nunca levanta, un fallo
    acá no puede voltear una prestación que ya quedó grabada. Al fallar hace rollback,
    que expira los objetos de la sesión: va al final, sin leer filas después.
    """
    try:
        nuevos: dict[str, AfiliadoCreate] = {}
        for numero, nombre in pacientes:
            nombre = (nombre or "").strip()[:100] or None
            if nombre and nombre.upper() == _NOMBRE_SIMULADO:
                continue
            try:
                datos = AfiliadoCreate(dni=numero or None, nombre=nombre)
            except ValidationError:
                continue
            if not datos.dni:
                continue
            clave = numero_compacto(datos.dni).lower()
            if not clave.strip("0"):  # relleno: "0000"
                continue
            if clave not in nuevos or (not nuevos[clave].nombre and datos.nombre):
                nuevos[clave] = datos
        if not nuevos:
            return 0

        ya_estan = (await db.execute(
            select(Afiliado.dni).where(_numero_compacto_sql(Afiliado.dni).in_(list(nuevos)))
        )).scalars().all()
        for dni in ya_estan:
            nuevos.pop(numero_compacto(dni).lower(), None)
        if not nuevos:
            return 0

        # IGNORE: si otra carga lo registró entre el SELECT y acá, queda el suyo.
        # En orden de número para que dos importaciones no se crucen los locks.
        resultado = await db.execute(
            insert(Afiliado).prefix_with("IGNORE").values([
                {"dni": d.dni, "nombre": d.nombre, "usuario": usuario[:30]}
                for _, d in sorted(nuevos.items())
            ])
        )
        await db.commit()
        return resultado.rowcount
    except Exception:  # noqa: BLE001 — ver el docstring
        log.exception("No se pudieron registrar en el padrón los pacientes de la carga")
        await db.rollback()
        return 0


async def crear_afiliado(db: AsyncSession, payload: AfiliadoCreate, usuario: str) -> Afiliado:
    if payload.dni and await get_afiliado_by_dni(db, payload.dni):
        raise HTTPException(409, f"Ya existe un afiliado con identificador {payload.dni}")
    af = Afiliado(dni=payload.dni, nombre=payload.nombre, usuario=usuario)
    db.add(af)
    await db.commit()
    await db.refresh(af)
    return af


def _prestaciones_del_afiliado(af: Afiliado):
    """Filtro de las prestaciones que tienen copiado a este afiliado. Con número, por
    el número (`dni_p`); sin número, las que tienen el número vacío y su nombre."""
    M = DetalleFacturacionCMC
    if af.dni:
        return M.dni_p == af.dni
    return and_(or_(M.dni_p.is_(None), M.dni_p == ""), M.nom_ape_p == af.nombre)


async def _afiliado_por_id(db: AsyncSession, afiliado_id: int) -> Afiliado:
    af = await db.get(Afiliado, afiliado_id)
    if af is None:
        raise HTTPException(404, "Afiliado no encontrado")
    return af


async def actualizar_afiliado(
    db: AsyncSession, afiliado_id: int, payload: AfiliadoUpdate,
) -> tuple[Afiliado, int]:
    """Edición del afiliado (lápiz de la carga). Además del padrón, corrige el número y
    el nombre copiados en sus prestaciones no anuladas de facturas ABIERTAS (de cualquier
    obra social y período); las de facturas cerradas quedan como se facturaron.
    Devuelve el afiliado y cuántas prestaciones se corrigieron."""
    af = await _afiliado_por_id(db, afiliado_id)
    if payload.dni and payload.dni != af.dni:
        otro = await get_afiliado_by_dni(db, payload.dni)
        if otro is not None and otro.id != af.id:
            raise HTTPException(409, f"Ya existe un afiliado con identificador {payload.dni}")

    M, F = DetalleFacturacionCMC, FacturacionCMC
    ids = list((await db.execute(
        select(M.id_detalle_prestaciones)
        .join(F, and_(F.cod_obr == M.cod_obr, F.periodo == M.periodo, F.version == M.version))
        .where(_prestaciones_del_afiliado(af), M.estado.notin_(FUERA_DE_FACTURA), F.estado == FACTURA_ESTADO_ABIERTA)
    )).scalars())

    af.dni, af.nombre = payload.dni, payload.nombre
    if ids:
        await db.execute(
            update(M).where(M.id_detalle_prestaciones.in_(ids))
            .values(dni_p=payload.dni, nom_ape_p=payload.nombre)
            .execution_options(synchronize_session=False)
        )
    await db.commit()
    await db.refresh(af)
    return af, len(ids)


async def eliminar_afiliado_por_id(db: AsyncSession, afiliado_id: int) -> None:
    """Baja por id (sirve también para los cargados sin número). Mismo criterio que
    `eliminar_afiliado`: 409 si tiene prestaciones no anuladas."""
    af = await _afiliado_por_id(db, afiliado_id)
    usos = (await db.execute(
        select(func.count()).select_from(DetalleFacturacionCMC).where(
            _prestaciones_del_afiliado(af), DetalleFacturacionCMC.estado != "X",
        )
    )).scalar_one()
    if usos:
        quien = af.nombre or af.dni
        raise HTTPException(
            409,
            f"El afiliado '{quien}' tiene {usos} prestación/es cargada/s y no se puede "
            "eliminar. Anulá esas prestaciones primero.",
        )
    await db.delete(af)
    await db.commit()


async def paciente_de(
    db: AsyncSession, item, nuevos: Optional[dict[str, Optional[str]]] = None,
) -> tuple[Optional[str], Optional[str]]:
    """(dni_p, nom_ape_p) de una prestación nueva: del afiliado elegido por id; si no,
    por número contra el padrón; si no, el nombre suelto que haya venido.

    `nuevos` (sólo la importación por planilla): números que todavía no están en el padrón
    pero que se van a registrar junto con la importación → número y nombre → no se exige
    que existan."""
    afiliado_id = getattr(item, "afiliado_id", None)
    if afiliado_id:
        af = await db.get(Afiliado, afiliado_id)
        if af is None:
            raise HTTPException(422, "El afiliado elegido ya no existe en el padrón.")
        return af.dni, af.nombre
    if nuevos is not None and item.dni_paciente in nuevos:
        return item.dni_paciente, nuevos[item.dni_paciente] or getattr(item, "nombre_paciente", None) or None
    if item.dni_paciente:
        # El padrón manda; si el número no está, vale el nombre que haya venido (la
        # planilla de importación trae ambos).
        return item.dni_paciente, (
            await _nombre_desde_afiliado(db, item.dni_paciente)
            or getattr(item, "nombre_paciente", None)
            or None
        )
    return None, (getattr(item, "nombre_paciente", None) or None)


async def eliminar_afiliado(db: AsyncSession, dni: str) -> None:
    """Baja del padrón de afiliados.

    Se bloquea si el identificador ya está usado por alguna prestación viva (no
    anulada): `detalle_facturacion.dni_p` es una copia del string, sin FK, así que
    borrarlo no rompe la fila — pero sí deja huérfana la referencia, y editar esa
    prestación después falla con 422 en `_nombre_desde_afiliado()`. Las anuladas
    ("X") no bloquean: ya no se editan y conservan el nombre en `nom_ape_p`.
    """
    af = await get_afiliado_by_dni(db, dni)
    if af is None:
        raise HTTPException(404, f"Afiliado '{dni}' no encontrado")

    usos = (await db.execute(
        select(func.count())
        .select_from(DetalleFacturacionCMC)
        .where(
            DetalleFacturacionCMC.dni_p == dni,
            DetalleFacturacionCMC.estado != "X",
        )
    )).scalar_one()
    if usos:
        raise HTTPException(
            409,
            f"El afiliado '{dni}' tiene {usos} prestación/es cargada/s y no se puede "
            "eliminar. Anulá esas prestaciones primero.",
        )

    await db.delete(af)
    await db.commit()


async def _nombre_desde_afiliado(db: AsyncSession, dni: Optional[str]) -> Optional[str]:
    if not dni:
        return None
    af = await get_afiliado_by_dni(db, dni)
    if af is None:
        raise HTTPException(
            422, f"Afiliado '{dni}' no encontrado. Registrarlo primero."
        )
    return af.nombre


# ── Período activo de una obra social ────────────────────────────────────────
async def get_periodo_activo(db: AsyncSession, cod_obra: str) -> str:
    """Último período **cerrado** en `facturacion` para la OS + 1 mes.

    Sólo cuentan las cabeceras cerradas: las abiertas ("A") se crean al cargar
    prestaciones y no deben adelantar el período activo.
    """
    stmt = select(func.max(FacturacionCMC.periodo)).where(
        FacturacionCMC.cod_obr == cod_obra,
        FacturacionCMC.estado.in_(FACTURA_ESTADOS_CERRADOS),
    )
    ultimo = (await db.execute(stmt)).scalar_one_or_none()
    if not ultimo:
        raise HTTPException(
            422, "No se encontró período cerrado para esta obra social"
        )
    return _shift_periodo(ultimo, 1)


async def resolver_periodo_colegio_carga(
    db: AsyncSession, cod_obra: str, periodo_override: Optional[str]
) -> str:
    """Período destino de una carga del **colegio**.

    Sin override → automático (`get_periodo_activo` = último cerrado + 1). Con override
    (botón "editar período" del front) → el período elegido por el operador, para saltar
    meses sin movimiento (ej. última cerrada abril, mayo sin movimiento → cargar junio).

    Validación: el override debe ser >= el automático. Un período **anterior** se rechaza
    acá (si ya está cerrado, la reapertura se hace con un complemento). El caso de un
    período ya cerrado igual queda cubierto aguas abajo por `_gate_carga` (409).

    Obra social sin ningún período cerrado todavía (primera carga): `get_periodo_activo`
    no tiene de qué partir y rechaza con 422 — no es un piso que validar, es la ausencia
    total de uno. Sin override eso sigue siendo un error (no hay forma de resolver un
    período solo); pero con override el operador ya eligió uno a mano (botón "editar
    período" del front, habilitado justamente para este caso), así que se usa tal cual,
    sin comparar contra un automático que no existe.
    """
    try:
        automatico = await get_periodo_activo(db, cod_obra)
    except HTTPException:
        if periodo_override:
            return periodo_override
        raise
    if not periodo_override:
        return automatico
    if (
        _periodo_to_date(periodo_override) < _periodo_to_date(automatico)
        and periodo_override not in await periodos_atrasados(db, cod_obra, automatico)
    ):
        raise HTTPException(
            422,
            f"El período {periodo_override} es anterior al primero disponible "
            f"({automatico}) para esta obra social. Si ya está cerrado, cargá un complemento.",
        )
    return periodo_override


async def periodos_atrasados(db: AsyncSession, cod_obra: str, automatico: str) -> list[str]:
    """Períodos anteriores al automático en los que el Colegio igual puede cargar: los que
    tienen una factura abierta (p. ej. reabierta) y los que sólo tienen una archivada, para
    hacerla de nuevo."""
    F = FacturacionCMC
    filas = (await db.execute(
        select(F.periodo, F.estado, F.version)
        .where(F.cod_obr == cod_obra, F.periodo < automatico)
        .order_by(F.periodo, F.version)
    )).all()
    # Manda la última versión sin archivar de cada período; `None` = todas archivadas.
    ultima: dict[str, Optional[str]] = {}
    for periodo, estado, _version in filas:
        if estado == FACTURA_ESTADO_ARCHIVADA:
            ultima.setdefault(periodo, None)
        else:
            ultima[periodo] = estado
    return [p for p, e in ultima.items() if e is None or e == FACTURA_ESTADO_ABIERTA]


# ── Punteros de período: médico (global + override) y colegio (derivado) ─────
async def get_periodo_medico(db: AsyncSession, cod_obra: str) -> str:
    """Período abierto para carga de médicos. Global con override por OS: primero se
    busca el override de la OS; si no hay, el global (`obra_social_id = NULL`)."""
    nro = _cod_obra_to_int(cod_obra)
    override = (await db.execute(
        select(PeriodoMedicoActual.periodo).where(PeriodoMedicoActual.obra_social_id == nro)
    )).scalar_one_or_none()
    if override:
        return override
    glob = (await db.execute(
        select(PeriodoMedicoActual.periodo).where(PeriodoMedicoActual.obra_social_id.is_(None))
    )).scalar_one_or_none()
    if glob:
        return glob
    raise HTTPException(422, "No hay período de médico configurado")


async def get_periodo_colegio(db: AsyncSession, cod_obra: str) -> str:
    """Período que el colegio está trabajando para la OS: el más antiguo liberado por
    los médicos (`estado_doctor='C'`) y aún abierto para el colegio (`estado='A'`). Si
    no hay ninguno, cae al último cerrado por el colegio + 1."""
    p = (await db.execute(
        select(func.min(FacturacionCMC.periodo)).where(
            FacturacionCMC.cod_obr == cod_obra,
            FacturacionCMC.estado_doctor == DOCTOR_CERRADA,
            FacturacionCMC.estado == FACTURA_ESTADO_ABIERTA,
        )
    )).scalar_one_or_none()
    if p:
        return p
    return await get_periodo_activo(db, cod_obra)


# ── Mapeo de identificadores ─────────────────────────────────────────────────
def _cod_obra_to_int(cod_obra: str) -> int:
    try:
        return int(cod_obra)
    except (ValueError, TypeError):
        raise HTTPException(422, f"Obra social '{cod_obra}' no es numérica")


async def check_medico_activo(db: AsyncSession, cod_medico: str) -> ListadoMedico:
    """Valida existencia + actividad de un NRO_SOCIO. Acepta médico O clínica
    (organización): no filtra `es_organizacion` porque `cod_med` (el payee) puede ser
    cualquiera de los dos. El llamador decide según `medico.es_organizacion`."""
    try:
        nro = int(cod_medico)
    except (ValueError, TypeError):
        raise HTTPException(422, f"Código de médico '{cod_medico}' inválido")
    stmt = select(ListadoMedico).where(ListadoMedico.NRO_SOCIO == nro)
    medico = (await db.execute(stmt)).scalar_one_or_none()
    if not medico or medico.estado_cuenta != ESTADO_ACTIVO:
        raise HTTPException(422, f"Médico {cod_medico} inexistente o inactivo")
    return medico


async def check_medico_ejecutor(db: AsyncSession, cod_ejecutor: str) -> ListadoMedico:
    """El ejecutor debe ser un médico REAL (no una organización), activo. Su especialidad
    determina el precio cuando el payee es una clínica."""
    medico = await check_medico_activo(db, cod_ejecutor)
    if medico.es_organizacion:
        raise HTTPException(
            422, f"El ejecutor {cod_ejecutor} es una clínica/organización; debe ser un médico"
        )
    return medico


async def check_clinica(db: AsyncSession, cod_clinica: int) -> ListadoMedico:
    """La clínica enviada en `cod_clinica` debe ser una organización activa."""
    org = await check_medico_activo(db, str(cod_clinica))
    if not org.es_organizacion:
        raise HTTPException(
            422, f"El código {cod_clinica} no es una clínica/organización"
        )
    return org


class PrestadorResuelto(NamedTuple):
    """Cómo se persiste una prestación a partir de lo que seleccionó el front."""
    cod_med: str                    # → detalle_facturacion.cod_med (SIEMPRE el médico)
    cod_clinica: Optional[int]      # → detalle_facturacion.cod_clinica (None si no hay)
    tipo_orden: Optional[str]       # → 'S' si hay clínica (marca legacy, ver constante)
    tipo: Optional[str]             # → `tipo` forzado; None = usar la categoría del código
    medico: ListadoMedico           # el médico — cobra Y cotiza (por su especialidad)

    @property
    def es_sanatorio(self) -> bool:
        """La clínica fue el PRESTADOR (no sólo el ámbito). Se lee de `tipo`, no de
        `tipo_orden` — este último vale 'S' en los dos casos con clínica."""
        return self.tipo == TIPO_SANATORIO


async def resolver_prestador(
    db: AsyncSession,
    cod_medico: str,
    cod_medico_ejecutor: Optional[str],
    cod_clinica: Optional[int] = None,
    *,
    validar_clinica: bool = True,
) -> PrestadorResuelto:
    """Traduce la selección del front a las columnas de la fila.

    El **médico es siempre quien cobra**, así que `cod_med` termina siendo siempre un
    médico real. Hay tres combinaciones:

    1. **`cod_medico` es una clínica** (`es_organizacion=1`) → SANATORIO.
       `cod_medico_ejecutor` es obligatorio y pasa a `cod_med` (cobra y cotiza con su
       especialidad); la clínica baja a `cod_clinica`; **`tipo='Sanatorio'`**.
    2. **`cod_medico` es un médico, sin `cod_clinica`** → flujo de siempre. `cod_med` es
       él mismo, sin clínica; `tipo` = la categoría del código.
    3. **`cod_medico` es un médico + viene `cod_clinica`** → el médico factura por sí
       mismo pero la prestación se hizo en esa clínica: `cod_med` es él, la clínica se
       guarda en `cod_clinica` y **`tipo='Honorarios individuales'`** (forzado, no importa
       la categoría del código) — la clínica es sólo el ámbito, no un sanatorio.

    **`tipo` es el discriminador** entre 1 y 3. `tipo_orden='S'` se estampa en AMBOS
    (marca legacy de "hubo clínica", ver `TIPO_ORDEN_SANATORIO`) y no decide nada.

    `cod_med_ejecutor` NO se persiste en ningún caso: es solo la señal de entrada.

    `validar_clinica=False` salta el chequeo de que `cod_clinica` sea una organización.
    Lo usa la EDICIÓN cuando la clínica no cambió — ver `editar_prestacion`.
    """
    seleccionado = await check_medico_activo(db, cod_medico)

    # Caso 1 — la clínica es el prestador seleccionado.
    if seleccionado.es_organizacion:
        if not cod_medico_ejecutor:
            raise HTTPException(
                422,
                "Cuando la prestación se factura bajo una clínica se debe indicar el "
                "médico ejecutor, que es quien cobra",
            )
        medico = await check_medico_ejecutor(db, cod_medico_ejecutor)
        return PrestadorResuelto(
            cod_med=str(medico.NRO_SOCIO),
            cod_clinica=int(seleccionado.NRO_SOCIO),
            tipo_orden=TIPO_ORDEN_SANATORIO,
            tipo=TIPO_SANATORIO,
            medico=medico,
        )

    if cod_medico_ejecutor and str(cod_medico_ejecutor) != str(cod_medico):
        raise HTTPException(
            422,
            "El médico ejecutor solo se indica cuando el prestador seleccionado es una "
            "clínica",
        )

    # Caso 3 — médico que factura por sí mismo, con la clínica como ámbito. Lleva la
    # misma marca `tipo_orden='S'` que el caso 1 (hubo clínica); los separa `tipo`.
    if cod_clinica:  # 0 = sentinel legacy "sin clínica"
        if validar_clinica:
            await check_clinica(db, cod_clinica)
        return PrestadorResuelto(
            cod_med=str(seleccionado.NRO_SOCIO),
            cod_clinica=int(cod_clinica),
            tipo_orden=TIPO_ORDEN_SANATORIO,
            tipo=CATEGORIA_HONORARIOS_INDIVIDUALES,
            medico=seleccionado,
        )

    # Caso 2 — médico solo.
    return PrestadorResuelto(
        cod_med=str(seleccionado.NRO_SOCIO),
        cod_clinica=None,
        tipo_orden=None,
        tipo=None,
        medico=seleccionado,
    )


async def _get_nomenclador_by_codigo(
    db: AsyncSession, codigo: str, obra_social_nro: int
) -> NomencladorCMC:
    """Código → fila del catálogo, en el contexto de una obra social.

    El código no es identidad global: delega en `service_nm.resolver_nomenclador`, que
    prefiere la fila propia de la OS sobre la compartida.
    """
    nom = await service_nm.resolver_nomenclador(db, codigo, obra_social_nro)
    if not nom:
        raise HTTPException(404, f"Código '{codigo}' no encontrado en el nomenclador")
    return nom


async def buscar_nomenclador(
    db: AsyncSession, q: str, cod_obra: str, limit: int = 20
) -> list[dict]:
    """Autocomplete de códigos para una obra social.

    Devuelve la descripción con la que esa obra social nombra el código (la de su
    `nm_valores` si la hay; si no, el fallback legacy). El código es identidad
    única desde la fase 3 de la reestructura del nomenclador, así que ya no hace
    falta elegir entre una fila "propia de la OS" y una compartida.
    """
    obra_social_nro = _cod_obra_to_int(cod_obra)
    N = NomencladorCMC

    # Descripción pactada con esta OS, una por código. Un mismo (OS, código) puede tener
    # varias variantes de precio (origen/especialidad) pero todas nombran la misma
    # práctica, así que cualquiera sirve como texto.
    desc_os = (
        select(
            Valor.nomenclador_id.label("nomenclador_id"),
            func.max(Valor.descripcion).label("descripcion"),
        )
        .where(
            Valor.obra_social_nro == obra_social_nro,
            Valor.estado == "activo",
            Valor.descripcion.is_not(None),
            Valor.descripcion != "",
        )
        .group_by(Valor.nomenclador_id)
        .subquery()
    )

    # Códigos dados de alta SIN precio: la descripción sale del alta (etapa 3).
    P = CodigoObraSocial
    descripcion = func.coalesce(desc_os.c.descripcion, P.descripcion).label("descripcion")
    stmt = (
        select(N, descripcion)
        .outerjoin(desc_os, desc_os.c.nomenclador_id == N.id)
        .outerjoin(P, and_(P.nomenclador_id == N.id, P.obra_social_nro == obra_social_nro))
        .where(
            N.activo.is_(True),
            or_(N.codigo.ilike(f"{q}%"), descripcion.ilike(f"%{q}%")),
        )
        .order_by(N.codigo)
        .limit(limit)
    )
    filas = (await db.execute(stmt)).all()

    faltan = {(nom.codigo, obra_social_nro) for nom, desc in filas if not desc}
    legacy = await service_nm.descripciones_legacy(db, faltan) if faltan else {}

    return [
        {
            "codigo": nom.codigo,
            "descripcion": desc or legacy.get((nom.codigo, obra_social_nro)) or "",
        }
        for nom, desc in filas
    ]


# ── Resolución de precio — wrapper sobre lookup_precio ───────────────────────
async def resolver_precio(
    db: AsyncSession,
    cod_obra: str,
    medico: ListadoMedico,
    codigo: str,
    fecha: datetime.date,
    via: str = service_vias.VIA_TRADICIONAL,
    *,
    ignorar_ventana: bool = False,
    con_admision_via: bool = False,
) -> PrecioResponse:
    """Delega precio Y habilitación en el lookup del módulo nomenclador.

    `ignorar_ventana`: sólo para recotizar lo ya cargado (ver `recotizar.py`).
    `con_admision_via`: completa `admite_laparoscopia` (lo pide la pantalla de carga; los
    procesos en bloque no lo necesitan y se ahorran las consultas).

    Errores de mapeo de identificadores → HTTPException (404/422).
    Falta de precio / habilitación / fecha / vía no aplicable → admitido=False + motivo.
    """
    obra_social_nro = _cod_obra_to_int(cod_obra)
    nomenclador = await _get_nomenclador_by_codigo(db, codigo, obra_social_nro)
    # Se calcula acá (no adentro de cada `return`) para que la bandera siga siendo
    # válida incluso en las ramas "no admitido" — el front la necesita para mostrar
    # "Agregar pediatra" apenas se elige el código, antes de que el precio resuelva.
    admite_pediatra = codigo in CODIGOS_CON_PEDIATRA

    try:
        out = await service_nm.lookup_precio(
            nomenclador.id, obra_social_nro, fecha, medico.ID, db, via=via,
            ignorar_ventana=ignorar_ventana, con_admision_via=con_admision_via,
        )
    except PrecioLookupError as e:
        # CARGA_SIN_PRECIO sólo perdona la falta de precio (e.sin_precio) — no
        # habilitación, fecha inválida ni vía no aplicable, que siguen rechazando
        # igual. Admitido=True con montos en 0 para que la carga siga su curso
        # normal (mismo camino que un código "por presupuesto").
        if settings.CARGA_SIN_PRECIO and e.sin_precio:
            # Sin precio: los datos del código salen de su alta en la O.S. (etapa 3).
            par = await alta_os.get_par(db, obra_social_nro, nomenclador.id)
            return PrecioResponse(
                admitido=True, motivo=e.message, sin_precio=True,
                honorarios=Decimal("0"), gastos=Decimal("0"), ayudante=Decimal("0"),
                descripcion=(par.descripcion if par and par.descripcion else "") or "",
                fuente=FUENTE_PRECIO, via=via,
                admite_pediatra=admite_pediatra,
                requiere_autorizacion=bool(par and par.requiere_autorizacion),
                cantidad_ayudantes=(par.cantidad_ayudantes if par else None),
                tipo_codigo=tipo_de_categoria(await _get_categoria(db, codigo, cod_obra)),
            )
        return PrecioResponse(
            admitido=False, motivo=e.message,
            honorarios=Decimal("0"), gastos=Decimal("0"), ayudante=Decimal("0"),
            descripcion="", fuente=FUENTE_PRECIO, via=via,
            admite_pediatra=admite_pediatra,
        )

    def _suma(concepto: str) -> Decimal:
        return quantize_money(sum(
            (c.subtotal for c in out.componentes if c.concepto == concepto),
            Decimal("0"),
        ))

    cantidad_ayudantes = await service_nm.get_cantidad_ayudantes(
        db, obra_social_nro, nomenclador.id, fecha
    )

    # Etiqueta del precio: cómo se calculan los honorarios (o el primer concepto).
    hon = next((c for c in out.componentes if c.concepto == "Honorarios"), None) or (
        out.componentes[0] if out.componentes else None
    )
    galeno = await db.get(Galeno, hon.galeno_id) if hon and hon.galeno_id else None

    return PrecioResponse(
        origen=out.origen,
        tipo_valor=hon.tipo if hon else None,
        galeno_nombre=galeno.nombre if galeno else None,
        galeno_nivel=(hon.galeno_nivel if hon and hon.galeno_nivel is not None
                      else (galeno.nivel if galeno else None)),
        honorarios=_suma("Honorarios"),
        gastos=_suma("Gastos"),
        ayudante=_suma("Ayudante"),
        descripcion=out.descripcion or "",
        fuente=FUENTE_PRECIO,
        nivel=out.nivel,
        snapshot=[c.model_dump(mode="json") for c in out.componentes],
        admitido=True,
        por_presupuesto=out.por_presupuesto,
        requiere_autorizacion=out.requiere_autorizacion,
        cantidad_ayudantes=cantidad_ayudantes,
        via=out.via,
        nivel_cotizado=out.nivel_cotizado,
        coseguro=out.coseguro,
        admite_pediatra=admite_pediatra,
        admite_laparoscopia=out.admite_laparoscopia,
        tipo_codigo=tipo_de_categoria(await _get_categoria(db, codigo, cod_obra)),
    )


async def codigos_habilitados_medico(
    db: AsyncSession, cod_medico: str, q: Optional[str] = None, cod_obra: Optional[str] = None,
) -> list[dict]:
    """Códigos que un médico puede facturar. Delega el alcance completo (especialidad +
    excepciones individuales + sin restricción) en el módulo nomenclador — mismo
    patrón de delegación que `resolver_precio` hacia `lookup_precio`.

    `cod_obra`, si se manda, hace que la descripción de cada código sea la que esa OS
    pactó (en vez de la del catálogo) — mismo criterio que `buscar_nomenclador` y que
    lo que después muestra el cotizador."""
    medico = await check_medico_activo(db, cod_medico)
    obra_social_nro = _cod_obra_to_int(cod_obra) if cod_obra else None
    return await service_nm.listar_codigos_habilitados(db, medico, q, obra_social_nro)


# ── Tope de ayudantes por (código, OS) ───────────────────────────────────────
# ── Categorización (`tipo`) ──────────────────────────────────────────────────
async def _get_categoria(
    db: AsyncSession, codigo: str, cod_obra: Optional[str]
) -> Optional[str]:
    """Categoría del código para una obra social.

    Precedencia: el override de `nm_valores.categoria` de esa OS > la del catálogo.
    Con el catálogo compartido la categoría era única para todas las obras sociales, y
    de ella dependen el `tipo` de la prestación y el forzado de gastos a 0: la misma
    práctica puede ser 'Practica' para una OS y 'Honorarios individuales' para otra.
    """
    obra_social_nro = _cod_obra_to_int(cod_obra) if cod_obra else None
    nom = await service_nm.resolver_nomenclador(db, codigo, obra_social_nro)
    if nom is None:
        return None

    valor = None
    if obra_social_nro is not None:
        valor = (
            await db.execute(
                select(Valor)
                .where(
                    Valor.obra_social_nro == obra_social_nro,
                    Valor.nomenclador_id == nom.id,
                    Valor.estado == "activo",
                    Valor.categoria.is_not(None),
                    Valor.categoria != "",
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if valor is None:
            # Código dado de alta sin precio: la categoría del par (etapa 3).
            par = await alta_os.get_par(db, obra_social_nro, nom.id)
            if par is not None and par.categoria and par.categoria.strip():
                return par.categoria
    return service_nm.categoria_efectiva(valor, nom)


# ── Autorización previa de la obra social ────────────────────────────────────
MOTIVO_REQUIERE_AUTORIZACION = "Requiere autorización. Gestionar con obra social"


async def _requiere_autorizacion(
    db: AsyncSession, codigo: str, cod_obra: Optional[str]
) -> bool:
    """¿Este código, para esta obra social, necesita autorización previa?

    100% `nm_valores.requiere_autorizacion` — el catálogo ya no opina (ver
    service_nm.requiere_autorizacion_efectiva).
    """
    obra_social_nro = _cod_obra_to_int(cod_obra) if cod_obra else None
    nom = await service_nm.resolver_nomenclador(db, codigo, obra_social_nro)
    if nom is None:
        return False

    valor = None
    if obra_social_nro is not None:
        valor = (
            await db.execute(
                select(Valor)
                .where(
                    Valor.obra_social_nro == obra_social_nro,
                    Valor.nomenclador_id == nom.id,
                    Valor.estado == "activo",
                    Valor.requiere_autorizacion.is_not(None),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if valor is None:
            par = await alta_os.get_par(db, obra_social_nro, nom.id)
            if par is not None:
                return bool(par.requiere_autorizacion)
    return service_nm.requiere_autorizacion_efectiva(valor)


async def _validar_autorizacion_medico(
    db: AsyncSession, codigo: str, cod_obra: Optional[str], autorizacion: Optional[str]
) -> None:
    """Corta la carga del MÉDICO si el código exige autorización y no vino el número.

    Solo aplica a `origen_carga='medico'`: del lado del Colegio se presupone que la
    prestación ya fue autorizada y el operador puede completarla después.
    """
    if autorizacion and autorizacion.strip():
        return
    if await _requiere_autorizacion(db, codigo, cod_obra):
        raise HTTPException(422, MOTIVO_REQUIERE_AUTORIZACION)


async def derivar_tipo(
    db: AsyncSession,
    cod_nomenclador: str,
    tipo_forzado: Optional[str],
    cod_obra: Optional[str] = None,
) -> Optional[str]:
    """`tipo` único de la prestación. Lo decide el prestador
    (`resolver_prestador`) y, si éste no fuerza nada, la categoría del código para la
    obra social (`_get_categoria`: override de la OS > alta del código > catálogo);
    sin categoría, Practica (decisión usuario 2026-10-07; ver `tipo_de_categoria`).

    Los dos casos que fuerzan `tipo` (ver `resolver_prestador`): la clínica como
    prestador → 'Sanatorio'; el médico con clínica como ámbito → 'Honorarios
    individuales'.

    `cod_obra` desambigua el código y habilita el override de categoría por obra social.

    Nota (2026-07-31): antes el driver era `payee.es_organizacion`. Hoy el payee
    (`cod_med`) es siempre un médico y la clínica vive en `cod_clinica`.
    """
    if tipo_forzado:
        return tipo_forzado
    return tipo_de_categoria(await _get_categoria(db, cod_nomenclador, cod_obra))


# Las cirugías (categoría "Honorarios individuales") las carga el Colegio desde
# facturación: llevan clínica, equipo y ayudantes, que el panel del prestador no
# tiene dónde expresar. El médico no las puede cargar ni verlas al buscar códigos.
MOTIVO_HONORARIOS_INDIVIDUALES = (
    "es una cirugía (honorarios individuales): no se puede cargar desde el panel del "
    "médico. Comunicate con el Colegio para que la carguen."
)


async def es_honorarios_individuales(
    db: AsyncSession, cod_nomenclador: str, cod_obra: Optional[str]
) -> bool:
    """`True` si el código es 'Honorarios individuales' **en esa obra social**.

    Mismo criterio que decide el `tipo` al grabar (`derivar_tipo` sin forzado):
    override de la OS > alta del código > catálogo, así que la misma práctica puede
    ser cirugía para una obra social y no para otra."""
    categoria = await _get_categoria(db, cod_nomenclador, cod_obra)
    return tipo_de_categoria(categoria) == CATEGORIA_HONORARIOS_INDIVIDUALES


async def exigir_no_honorarios_individuales(
    db: AsyncSession, cod_nomenclador: str, cod_obra: Optional[str]
) -> None:
    """422 si el código es una cirugía. Es la regla del **médico**: quien llama decide
    si corresponde aplicarla (el Colegio carga cirugías por facturación)."""
    if await es_honorarios_individuales(db, cod_nomenclador, cod_obra):
        raise HTTPException(422, f"El código {cod_nomenclador} {MOTIVO_HONORARIOS_INDIVIDUALES}")


async def tipos_sin_clinica(
    db: AsyncSession, pares: set[tuple[Optional[str], Optional[str]]],
) -> dict[tuple[Optional[str], Optional[str]], str]:
    """`derivar_tipo` sin prestador que fuerce nada, para cada (código, OS) — fallback de
    las filas legacy con `tipo` NULL al mostrarlas. Son pocas: una consulta por par."""
    return {
        (cod, obra): (await derivar_tipo(db, cod, None, obra) if cod else TIPO_PRACTICA)
        for cod, obra in pares
    }



# ── Normalizaciones y cálculo ────────────────────────────────────────────────
def fecha_para_precio(fecha: Optional[datetime.date]) -> datetime.date:
    """Fecha a usar para cotizar (lookup de precio + habilitación).

    Cuando la carga es por `cantidad` (equipo/lote) el operador no puede asignarle
    una fecha de práctica a cada unidad — en ese caso `fecha_practica` se guarda en
    NULL (no se inventa un valor) y para el precio se usa HOY, así siempre trae el
    valor VIGENTE más actualizado en vez del que regía al primer día del período
    (que podría estar desactualizado si hubo un cambio de precio a mitad de mes).
    """
    return fecha if fecha is not None else datetime.date.today()


def _dec(x) -> Decimal:
    """Coerce a Decimal y redondea a 2 decimales. Las columnas de montos son `double`
    en la DB legacy y vuelven como float al leer del ORM (con ruido de precisión
    binaria) → `quantize_money` evita tanto errores float↔Decimal como decimales de más."""
    return quantize_money(x)


def _aplicar_porcentaje(
    h: Decimal, g: Decimal, a: Decimal, porcentaje: int
) -> tuple[Decimal, Decimal, Decimal]:
    """Escala los montos por el porcentaje (opción de pago)."""
    f = Decimal(porcentaje) / Decimal(100)
    return (
        quantize_money(_dec(h) * f),
        quantize_money(_dec(g) * f),
        quantize_money(_dec(a) * f),
    )


# ── Reparto de la ayudantía entre los ayudantes del equipo ───────────────────
# El valor de ayudantía de un código (`precio.ayudante`, el 25 % de los honorarios del
# cirujano) es el TOTAL de la práctica: lo comparten los ayudantes que la hicieron. El
# nomenclador guarda ese total entero; la división por la cantidad de ayudantes se hace
# SOLO acá, al facturar. Aplica a las filas cotizadas en automático (`manual='A'`): una
# fila con monto cargado a mano se respeta tal cual. Lo ya cerrado (estado C/L) no se
# recalcula nunca.

def reparto_ayudante(total, n: int) -> list[Decimal]:
    """Parte `total` en `n` montos que suman exactamente `total`: los centavos que no
    se dividen parejo (redondeo hacia abajo) van al primer ayudante."""
    n = max(int(n or 1), 1)
    total = quantize_money(total)
    base = (total / n).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    resto = total - base * n
    return [base + resto] + [base] * (n - 1)


def es_fila_ayudante(row: DetalleFacturacionCMC) -> bool:
    """La fila factura el concepto ayudante (no es pediatra). Una cargada sin precio
    tiene los montos en 0 y lo dice `sin_valorizar` (ver `es_solo_ayudante`)."""
    tpo = (row.tpo_funcion or "").upper()
    if tpo == TPO_FUNCION_PEDIATRA:
        return False
    if _dec(row.ayudante) > 0 or (bool(row.sin_valorizar) and set(row.sin_valorizar) == {"A"}):
        return True
    # Ayudante cuya ayudantía vale $0 en esa obra social: sólo lo dice `tpo_funcion`.
    return tpo == TPO_FUNCION_AYUDANTE and _dec(row.honorarios) <= 0 and _dec(row.gastos) <= 0


def es_item_ayudante(item) -> bool:
    """El ítem del alta es un ayudante del equipo: lo dice su rol, o (payloads sin rol)
    el concepto ayudante marcado en > 0 o como concepto sin precio."""
    rol = getattr(item, "rol", None)
    if rol == ROL_PEDIATRA:
        return False
    if rol == ROL_AYUDANTE:
        return True
    return (item.ayudante or 0) > 0 or getattr(item, "concepto_sin_precio", None) == "A"


async def ayudantes_del_equipo(
    db: AsyncSession, grupo_equipo_id: Optional[int],
) -> list[DetalleFacturacionCMC]:
    """Los ayudantes no anulados del equipo, por orden de carga (id). Cuenta también los
    cerrados: el total de ayudantía es uno solo para todos los que asistieron."""
    if grupo_equipo_id is None:
        return []
    M = DetalleFacturacionCMC
    filas = (await db.execute(
        select(M).where(M.grupo_equipo_id == grupo_equipo_id, M.estado.notin_(FUERA_DE_FACTURA))
        .order_by(M.id_detalle_prestaciones)
    )).scalars().all()
    return [f for f in filas if es_fila_ayudante(f)]


async def lugar_en_reparto(
    db: AsyncSession, grupo_equipo_id: Optional[int], fila_id: Optional[int],
) -> tuple[int, int]:
    """`(n, índice)` de una fila entre los ayudantes de su equipo, contándola aunque
    todavía no esté guardada como ayudante (alta o PATCH que la convierte en una)."""
    otros = [
        f for f in await ayudantes_del_equipo(db, grupo_equipo_id)
        if f.id_detalle_prestaciones != fila_id
    ]
    indice = sum(1 for f in otros if fila_id is not None and f.id_detalle_prestaciones < fila_id)
    return len(otros) + 1, indice


def anotar_reparto(snapshot, n: int):
    """Copia del snapshot de precio con la cantidad de ayudantes entre los que se repartió
    (el componente Ayudante conserva el total; lo que cobra cada uno es `ayudante`)."""
    if not isinstance(snapshot, list):
        return snapshot
    return [
        {**c, "ayudantes": n} if isinstance(c, dict) and c.get("concepto") == "Ayudante" else c
        for c in snapshot
    ]


def ayudante_total_de_snapshot(snapshot) -> Optional[Decimal]:
    """Total de ayudantía (sin repartir) con el que se cotizó la fila; None si no se sabe."""
    if not isinstance(snapshot, list):
        return None
    montos = [
        Decimal(str(c.get("subtotal") or 0)) for c in snapshot
        if isinstance(c, dict) and c.get("concepto") == "Ayudante"
    ]
    return quantize_money(sum(montos, Decimal("0"))) if montos else None


async def rebalancear_ayudantes(
    db: AsyncSession, grupo_equipo_id: Optional[int], *, motivo: str = "reparto_ayudantes",
) -> int:
    """Vuelve a repartir la ayudantía entre los ayudantes ABIERTOS del equipo, después de
    que se sumó, se quitó o se movió uno. Sólo toca filas en estado 'A', cotizadas en
    automático y con el snapshot del precio que las generó. Deja un evento de historial
    por cada fila que cambia. No hace commit. Devuelve cuántas filas cambió."""
    ayudantes = await ayudantes_del_equipo(db, grupo_equipo_id)
    n = len(ayudantes)
    eventos: list[dict] = []
    for indice, fila in enumerate(ayudantes):
        if fila.estado != "A" or (fila.manual or "").upper() != "A":
            continue
        total = ayudante_total_de_snapshot(fila.calculo_snapshot)
        if total is None or total <= 0:
            continue
        _, _, a = _aplicar_porcentaje(Decimal("0"), Decimal("0"), reparto_ayudante(total, n)[indice], fila.porc or 100)
        snapshot = anotar_reparto(fila.calculo_snapshot, n)
        if a == _dec(fila.ayudante) and snapshot == fila.calculo_snapshot:
            continue
        antes = historial.foto(fila)
        fila.ayudante = a
        fila.calculo_snapshot = snapshot
        fila.importe_total = calcular_importe_total(
            _dec(fila.honorarios), _dec(fila.gastos), a, fila.cantidad or 1, fila.sesion or 1,
            coseguro=_dec(fila.coseguro),
        )
        cambios = historial.diferencias(antes, historial.foto(fila))
        if cambios:
            eventos.append(historial.evento(
                fila, historial.EDITADA, cambios=cambios,
                contexto=historial.contexto_de(fila, motivo=motivo, ayudantes=n),
            ))
    await historial.registrar(db, eventos)
    return len(eventos)


def _estados_fuera_para(row: DetalleFacturacionCMC) -> tuple[str, ...]:
    """Qué estados dejar afuera al listar el equipo de `row`: una archivada muestra a los
    suyos, que están archivados con ella."""
    return (ELIMINADA,) if row.estado == FACTURA_ESTADO_ARCHIVADA else FUERA_DE_FACTURA


async def _tipo_de_la_cabeza(db: AsyncSession, row: DetalleFacturacionCMC) -> Optional[str]:
    """`tipo` de la cabeza del equipo si `row` es un integrante (ayudante, pediatra…); None
    si la fila no es de un equipo o es la propia cabeza."""
    if row.grupo_equipo_id is None or row.grupo_equipo_id == row.id_detalle_prestaciones:
        return None
    cabeza = await db.get(DetalleFacturacionCMC, row.grupo_equipo_id)
    return cabeza.tipo if cabeza is not None else None


def es_solo_ayudante(h: Decimal, g: Decimal, a: Decimal, sin_valorizar: Optional[str] = None) -> bool:
    """La fila factura ÚNICAMENTE el concepto ayudante (sin honorarios ni gastos). Una
    fila cargada sin precio tiene los montos en 0 y el concepto lo dice `sin_valorizar`
    (p. ej. "A"); si no, se mira qué monto quedó > 0."""
    if sin_valorizar:
        return set(sin_valorizar) == {"A"}
    return a > 0 and h <= 0 and g <= 0


def tpo_funcion_derivado(h: Decimal, g: Decimal, a: Decimal) -> str:
    """Deriva el `tpo_funcion` legacy (H/HG/G/A) de qué montos son > 0, solo para que
    liquidación y lotes (que aún leen esa columna) sigan funcionando durante la
    coexistencia. El modelo nuevo no usa este campo en la API."""
    if h > 0 and g > 0:
        return "HG"
    if h > 0:
        return "H"
    if g > 0:
        return "G"
    if a > 0:
        return "A"
    return "H"


def tpo_funcion_de(
    h: Decimal, g: Decimal, a: Decimal, rol: Optional[str] = None,
    sin_valorizar: Optional[str] = None,
) -> str:
    """`tpo_funcion` con el ROL explícito ganando sobre la derivación por montos. El
    pediatra cobra honorarios de su PROPIO código — por montos derivaría 'H', igual que
    el cirujano — así que sin esta rama perdería el rol al guardarse y, peor, al
    editarse (ver `editar_prestacion`, que si no fuera por esto re-derivaría 'H' en
    cualquier PATCH). Lo mismo el ayudante con la fila en $0 (código sin precio o con
    la ayudantía en 0): por montos caería en 'H'. Si la fila cobra honorarios o gastos,
    manda la derivación por montos."""
    if rol == ROL_PEDIATRA:
        return TPO_FUNCION_PEDIATRA
    solo_ayudante = rol == ROL_AYUDANTE or (bool(sin_valorizar) and set(sin_valorizar) == {"A"})
    if solo_ayudante and h <= 0 and g <= 0:
        return TPO_FUNCION_AYUDANTE
    return tpo_funcion_derivado(h, g, a)


def _derivar_tipo_prestador(
    h: Decimal, g: Decimal, a: Decimal, tpo_funcion: Optional[str] = None,
    sin_valorizar: Optional[str] = None,
) -> Optional[str]:
    """Badge "Tipo de prestador" de una fila. El pediatra se identifica por
    `tpo_funcion == 'P'` (no hay forma de distinguirlo de un cirujano por montos: ambos
    cobran honorarios). Para el resto, misma derivación de siempre según qué monto está
    en >0 (ayudante gana sobre honorarios/gastos). Con todo en $0 (sin precio, o un
    concepto que vale 0 en esa obra social) se mira la marca `sin_valorizar` y, si no
    hay, el `tpo_funcion` 'A' del ayudante: sin esto el ayudante quedaba sin rol y el
    listado no lo podía juntar con su cirujano."""
    tpo = (tpo_funcion or "").upper()
    if tpo == TPO_FUNCION_PEDIATRA:
        return TIPO_PRESTADOR_PEDIATRA
    if a > 0:
        return "Ayudante"
    if h > 0:
        return "Medico"
    if g > 0:
        return "Gastos"
    if sin_valorizar:
        if set(sin_valorizar) == {"A"}:
            return "Ayudante"
        if "H" in sin_valorizar:
            return "Medico"
        if "G" in sin_valorizar:
            return "Gastos"
    if tpo == TPO_FUNCION_AYUDANTE:
        return "Ayudante"
    return None


def calcular_importe_total(
    h: Decimal, g: Decimal, a: Decimal, cantidad: int, sesion: int,
    coseguro: Decimal = Decimal("0"),
) -> Decimal:
    """`coseguro` se resta ANTES de multiplicar por cantidad/sesión: es lo que el
    afiliado paga por cada unidad de la práctica, así que el descuento total también
    escala con la cantidad cargada (ver decisión de negocio en el módulo de valores).
    Con el default 0, los llamadores que no lo pasan (ej. Validaciones, que resta el
    coseguro una única vez fuera de esta función) no cambian de comportamiento."""
    return quantize_money(
        (_dec(h) + _dec(g) + _dec(a) - _dec(coseguro)) * Decimal(cantidad) * Decimal(sesion)
    )




async def _montos_de_item(
    db: AsyncSession,
    item: PrestacionItem | PrestacionUpdate,
    cod_obra: str,
    medico: ListadoMedico,
    cod_nomenclador: str,
    tipo_calculo: str,
    fecha: datetime.date,
    reparto: tuple[int, int] = (1, 0),
) -> tuple[Decimal, Decimal, Decimal, Optional[list[dict]], Decimal, Optional[str]]:
    """Resuelve los montos base (h, g, a) SIN porcentaje, el snapshot y el coseguro
    efectivo (sin escalar por cantidad/sesión — eso lo hace calcular_importe_total).

    El concepto que el cliente manda en > 0 es el que se factura (médico/gastos/ayudante
    queda implícito). En modo automático el monto sale del lookup para cada concepto
    marcado en > 0; en manual se usan los montos enviados tal cual. El coseguro es lo
    que mandó el operador si lo mandó; si no, el sugerido por el Valor del código
    (0 en modo manual, donde no hay lookup).
    """
    hi = item.honorarios or Decimal("0")
    gi = item.gastos or Decimal("0")
    ai = item.ayudante or Decimal("0")
    coseguro_item = item.coseguro
    if tipo_calculo == "A" and getattr(item, "rol", None) == ROL_AYUDANTE and hi <= 0 and gi <= 0 and ai <= 0:
        # Ayudante con la ayudantía del código en $0 (el front manda el monto que vio):
        # igual cotiza el concepto ayudante, el valor lo da el lookup.
        ai = Decimal("1")
    if tipo_calculo == "A":
        via = item.via or service_vias.VIA_TRADICIONAL
        precio = await resolver_precio(db, cod_obra, medico, cod_nomenclador, fecha, via=via)
        if not precio.admitido:
            raise HTTPException(422, precio.motivo)
        coseguro = coseguro_item if coseguro_item is not None else precio.coseguro
        # Sin precio (alta sin valorizar): todo en $0 y se anota qué conceptos se
        # cotizarán al revalorizar (ver revalorizar.py).
        if precio.sin_precio:
            return (Decimal("0"), Decimal("0"), Decimal("0"), None, Decimal("0"),
                    conceptos_sin_precio(item))
        # Por presupuesto: el lookup admite con H/G/A en 0; el monto lo informa la OS
        # y lo carga el operador a mano (montos del item).
        if precio.por_presupuesto:
            return hi, gi, ai, precio.snapshot, coseguro, None
        # Para cada concepto marcado en > 0 por el front, usar el valor autoritativo del lookup.
        h = precio.honorarios if hi > 0 else Decimal("0")
        g = precio.gastos if gi > 0 else Decimal("0")
        # La ayudantía del código es el total de la práctica: se reparte entre los
        # ayudantes del equipo (`reparto` = (cantidad, lugar de esta fila entre ellos)).
        n_ayud, lugar = reparto
        a = reparto_ayudante(precio.ayudante, n_ayud)[lugar] if ai > 0 else Decimal("0")
        return h, g, a, anotar_reparto(precio.snapshot, n_ayud) if ai > 0 else precio.snapshot, coseguro, None
    return hi, gi, ai, None, (coseguro_item if coseguro_item is not None else Decimal("0")), None


def conceptos_sin_precio(item) -> str:
    """Qué conceptos cotizar al revalorizar una prestación cargada sin precio. Lo
    manda el front (`concepto_sin_precio`); si no, se deduce de lo que se pueda: el
    pediatra cobra honorarios, un monto > 0 marca su concepto, y por defecto la fila
    del médico cobra honorarios + gastos."""
    explicito = getattr(item, "concepto_sin_precio", None)
    if explicito:
        return explicito
    if getattr(item, "rol", None) == ROL_PEDIATRA:
        return "H"
    if getattr(item, "rol", None) == ROL_AYUDANTE or (item.ayudante and item.ayudante > 0):
        return "A"
    marcados = ("H" if item.honorarios and item.honorarios > 0 else "") +                ("G" if item.gastos and item.gastos > 0 else "")
    return marcados or "HG"


# ── Guardado ─────────────────────────────────────────────────────────────────
async def exigir_obra_social_activa(db: AsyncSession, cod_obra: str) -> None:
    """422 si la obra social está dada de baja (`activo=False`): no se le cargan
    prestaciones nuevas ni se le mueven prestaciones. Lo ya cargado sigue visible."""
    try:
        nro = int(cod_obra)
    except (TypeError, ValueError):
        return
    activo = (await db.execute(
        select(ObrasSociales.activo).where(ObrasSociales.NRO_OBRASOCIAL == nro).limit(1)
    )).scalar_one_or_none()
    if activo is not None and not activo:
        raise HTTPException(
            422, f"La obra social {nro} está desactivada: no se le pueden cargar prestaciones."
        )


async def guardar_prestaciones(
    db: AsyncSession,
    payload: PrestacionesCreate,
    usuario: str,
    actor: str = ORIGEN_COLEGIO,
) -> GuardadoResponse:
    await exigir_obra_social_activa(db, payload.obra_social)
    if actor == ORIGEN_MEDICO:
        # El médico NO elige período: carga siempre en el período de médicos vigente
        # (puntero `periodo_medico_actual`, global/override). Cuando se le cierra el
        # período, el puntero avanza y sus cargas caen automáticamente en el siguiente.
        # La fecha_practica es solo dato del servicio, no determina el período.
        # Safety-net: si el puntero ya venció su dia_corte, se avanza acá mismo — así
        # el médico nunca carga en un período vencido aunque el cron no haya corrido.
        await asegurar_periodo_medico_vigente(db, payload.obra_social)
        periodo = await get_periodo_medico(db, payload.obra_social)
    else:
        # Colegio: por defecto "última factura cerrada + 1"; con `payload.periodo` (botón
        # "editar período") el operador puede saltar a un período posterior sin movimiento
        # intermedio. La fecha_practica NO determina el período. Para cargar DENTRO de un
        # complemento existente, usar `guardar_prestaciones_complementaria`.
        periodo = await resolver_periodo_colegio_carga(
            db, payload.obra_social, payload.periodo
        )

    # La fase del actor debe estar abierta para cargar. Si la última versión de la
    # factura está cerrada, `_gate_carga` corta con 409: hay que abrir un complemento
    # (`abrir_complemento`) antes de poder cargar de nuevo en ese período.
    cabecera_actual = await _get_factura(db, payload.obra_social, periodo)
    _gate_carga(cabecera_actual, actor)
    # Versión destino: la de la cabecera abierta actual (siempre v1 en este flujo,
    # salvo el caso borde de una cabecera recién creada); 1 si aún no hay cabecera.
    version_destino = cabecera_actual.version if cabecera_actual is not None else 1

    return await _insertar_prestaciones(
        db, cod_obra=payload.obra_social, periodo=periodo, version_destino=version_destino,
        items=payload.prestaciones, usuario=usuario, actor=actor,
    )


async def guardar_prestaciones_complementaria(
    db: AsyncSession,
    payload: PrestacionesComplementariaCreate,
    usuario: str,
) -> GuardadoResponse:
    """Carga del Colegio DENTRO de una factura complementaria ya creada con
    `POST /facturas/complemento`. A diferencia de la carga normal, la cabecera NO se
    crea sola con la primera prestación — ya existe de antes, así que el front la
    referencia directamente por `factura_id` (el `id_prestaciones` que devolvió
    `POST /facturas/complemento`, o `GET /facturas?solo_complementos=true`)."""
    factura = await db.get(FacturacionCMC, payload.factura_id)
    if factura is None:
        raise HTTPException(404, "Factura no encontrada")
    await exigir_obra_social_activa(db, factura.cod_obr)
    if factura.version <= 1:
        raise HTTPException(
            422, "Esta factura no es un complemento — para cargar en la factura "
                 "original usá POST /prestaciones",
        )
    if factura.estado != FACTURA_ESTADO_ABIERTA:
        raise HTTPException(409, "La factura complementaria ya está cerrada")

    return await _insertar_prestaciones(
        db, cod_obra=factura.cod_obr, periodo=factura.periodo, version_destino=factura.version,
        items=payload.prestaciones, usuario=usuario, actor=ORIGEN_COLEGIO,
    )


@dataclass
class EquipoPreparado:
    """Las filas de un alta (individual o equipo) ya validadas y cotizadas, SIN
    escribir. `cabeza_idx` es la posición, dentro de `filas`, de la fila del cirujano."""
    filas: list[DetalleFacturacionCMC]
    cabeza_idx: Optional[int]
    importe_total: Decimal


async def _insertar_prestaciones(
    db: AsyncSession,
    *,
    cod_obra: str,
    periodo: str,
    version_destino: int,
    items: list[PrestacionItem],
    usuario: str,
    actor: str,
) -> GuardadoResponse:
    """Núcleo de inserción compartido por `guardar_prestaciones` (carga normal) y
    `guardar_prestaciones_complementaria` (carga en complemento). El llamador ya
    resolvió y validó `periodo`/`version_destino` (gate de fase, existencia de
    cabecera, etc.) — acá solo se arman y persisten las filas."""
    prep = await preparar_equipo(
        db, cod_obra=cod_obra, periodo=periodo, version_destino=version_destino,
        items=items, usuario=usuario, actor=actor,
    )
    ids = await persistir_equipo(db, prep)

    # Cabecera de facturación abierta para la OS+período. Idempotente: para la carga
    # normal la crea si es la primera prestación del período; para la complementaria
    # ya existe (se creó con POST /facturas/complemento), así que no hace nada.
    await _ensure_factura_abierta(db, cod_obra, periodo, usuario)

    await db.commit()
    return GuardadoResponse(ids=ids, importe_total=prep.importe_total, periodo=periodo)


async def preparar_equipo(
    db: AsyncSession,
    *,
    cod_obra: str,
    periodo: str,
    version_destino: int,
    items: list[PrestacionItem],
    usuario: str,
    actor: str,
    pacientes_nuevos: Optional[dict[str, Optional[str]]] = None,
) -> EquipoPreparado:
    """Valida y cotiza un alta (1 ítem = individual, N = equipo) y devuelve las filas
    SIN agregarlas a la sesión ni escribir nada. Corta con `HTTPException` ante el
    primer problema, antes de persistir cualquier fila del grupo.

    Separada de la escritura (`persistir_equipo`) para que la importación por planilla
    pueda previsualizar con exactamente las mismas reglas que la carga manual."""
    # En carga múltiple (equipo) no se permite repetir el mismo prestador. La identidad
    # del prestador es (payee, ejecutor): bajo una misma clínica pueden convivir varios
    # médicos ejecutores distintos, pero no dos filas idénticas.
    if len(items) > 1:
        cods = [(i.cod_medico, i.cod_medico_ejecutor) for i in items]
        if len(set(cods)) != len(cods):
            raise HTTPException(
                422,
                "No se permite repetir el mismo prestador en el equipo "
                "(cirujano, ayudantes y pediatra deben ser socios distintos)",
            )

    # NOTA: la cantidad de ayudantes NO se valida como tope. El máximo de
    # `nm_valores.cantidad_ayudantes` es solo una REFERENCIA que se muestra al operador
    # (viene en la respuesta del precio); el operador puede cargar los ayudantes que
    # necesite sin bloqueo (decisión usuario 2026-07-19).

    # Pediatra: máximo uno, sólo sobre parto/cesárea, y nunca como ítem 0 — el ítem 0
    # es siempre el cirujano y es quien tiene que quedar de cabeza del grupo (ver la
    # elección de `cabeza_idx` más abajo). Dos formas de llegar acá:
    #   (a) alta nueva del equipo completo: varios ítems, el 0 es el cirujano;
    #   (b) agregar un pediatra a un equipo YA guardado (editar): un único ítem que ya
    #       trae `grupo_equipo_id` apuntando a la cabeza existente — ahí el ítem 0 SÍ es
    #       el pediatra, y el código a validar es el de la cabeza, no el del payload.
    pediatras = [i for i in items if i.rol == ROL_PEDIATRA]
    if pediatras:
        if len(pediatras) > MAX_PEDIATRAS:
            raise HTTPException(422, "Sólo se admite un pediatra por prestación")
        if len(items) == 1 and items[0].grupo_equipo_id is not None:
            cabeza = await db.get(DetalleFacturacionCMC, items[0].grupo_equipo_id)
            if cabeza is None or cabeza.cod_nom not in CODIGOS_CON_PEDIATRA:
                raise HTTPException(
                    422, "Sólo se puede agregar un pediatra a un parto o cesárea"
                )
            ya_tiene = (await db.execute(
                select(DetalleFacturacionCMC.id_detalle_prestaciones).where(
                    DetalleFacturacionCMC.grupo_equipo_id == cabeza.id_detalle_prestaciones,
                    DetalleFacturacionCMC.tpo_funcion == TPO_FUNCION_PEDIATRA,
                    DetalleFacturacionCMC.estado.notin_(FUERA_DE_FACTURA),
                )
            )).first()
            if ya_tiene is not None:
                raise HTTPException(422, "Este equipo ya tiene un pediatra cargado")
        else:
            if items[0].rol == ROL_PEDIATRA:
                raise HTTPException(422, "El primer ítem del equipo debe ser el cirujano")
            if items[0].cod_nomenclador not in CODIGOS_CON_PEDIATRA:
                raise HTTPException(
                    422,
                    "Sólo se puede agregar un pediatra a una prestación de parto o cesárea",
                )

    # Autorización previa: se valida TODO el payload ANTES de insertar nada —
    # `detalle_facturacion` es MyISAM y no revierte, así que cortar en el item 3 dejaría
    # los dos primeros escritos. Solo para el médico: del lado del Colegio se presupone
    # que la prestación ya vino autorizada.
    if actor == ORIGEN_MEDICO:
        for item in items:
            # Cirugías (honorarios individuales): las carga el Colegio. Se mira el `tipo`
            # que va a quedar —no sólo la categoría del código— porque la clínica como
            # ámbito también lo fuerza a 'Honorarios individuales'.
            if item.grupo_equipo_id is None:
                prestador_item = await resolver_prestador(
                    db, item.cod_medico, item.cod_medico_ejecutor, item.cod_clinica
                )
                tipo_item = await derivar_tipo(
                    db, item.cod_nomenclador, prestador_item.tipo, cod_obra
                )
            else:
                # Se suma a un equipo ya guardado: lleva el tipo de su cabeza.
                cabeza_item = await db.get(DetalleFacturacionCMC, item.grupo_equipo_id)
                tipo_item = cabeza_item.tipo if cabeza_item is not None else None
            if tipo_item == CATEGORIA_HONORARIOS_INDIVIDUALES:
                raise HTTPException(
                    422, f"El código {item.cod_nomenclador} {MOTIVO_HONORARIOS_INDIVIDUALES}"
                )
            await _validar_autorizacion_medico(
                db, item.cod_nomenclador, cod_obra, item.autorizacion
            )

    total_acum = Decimal("0")
    filas: list[DetalleFacturacionCMC] = []
    cabeza_idx: Optional[int] = None  # fila del cirujano = cabeza del equipo (ver el final)

    # Reparto de la ayudantía: el valor del código es el total de la práctica y lo
    # comparten todos los ayudantes del equipo. En el alta, los del payload; al sumar uno a
    # un equipo ya guardado (`grupo_equipo_id`), también los que ya estaban.
    nuevos_por_grupo: dict[Optional[int], int] = {}
    for it in items:
        if es_item_ayudante(it):
            nuevos_por_grupo[it.grupo_equipo_id] = nuevos_por_grupo.get(it.grupo_equipo_id, 0) + 1
    ya_por_grupo = {
        g: len(await ayudantes_del_equipo(db, g)) for g in nuevos_por_grupo if g is not None
    }
    cargados_por_grupo: dict[Optional[int], int] = {}

    for i, item in enumerate(items):
        es_pediatra = item.rol == ROL_PEDIATRA
        es_ayudante = es_item_ayudante(item)
        # Traduce la selección del front a columnas: el médico siempre termina en
        # `cod_med` (cobra y cotiza) y la clínica, si la hubo, en `cod_clinica`.
        prestador = await resolver_prestador(
            db, item.cod_medico, item.cod_medico_ejecutor, item.cod_clinica
        )
        medico_precio = prestador.medico
        if i == 0:
            medico_cabecera = prestador.medico
        # Un ayudante del equipo cotiza con el médico de cabecera: la especialidad que
        # exige el código es la del que hace la práctica. Si se suma a un equipo ya
        # guardado, la cabecera es la de ese equipo; en el alta, el ítem 0 (el cirujano).
        if es_ayudante:
            if item.grupo_equipo_id is not None:
                medico_precio = await medico_de_la_cabeza(db, item.grupo_equipo_id) or medico_precio
            elif i > 0:
                medico_precio = medico_cabecera
        # Cotiza con la fecha informada o, si no vino (carga por cantidad), con HOY —
        # nunca se inventa una fecha de práctica para guardar (ver `fecha_para_precio`).
        fecha_precio = fecha_para_precio(item.fecha_practica)

        if item.cod_nomenclador in CODIGOS_NO_PERMITIDOS:
            raise HTTPException(422, "Código no permitido")

        dni_paciente, nombre_paciente = await paciente_de(db, item, pacientes_nuevos)

        # El precio sale de la especialidad del médico ejecutor (= el propio médico si el
        # payee no es una clínica).
        reparto = (1, 0)
        if es_ayudante:
            grupo = item.grupo_equipo_id
            ya = ya_por_grupo.get(grupo, 0)
            lugar = ya + cargados_por_grupo.get(grupo, 0)
            cargados_por_grupo[grupo] = cargados_por_grupo.get(grupo, 0) + 1
            reparto = (ya + nuevos_por_grupo[grupo], lugar)
        h_base, g_base, a_base, snapshot, coseguro, sin_valorizar = await _montos_de_item(
            db, item, cod_obra, medico_precio,
            item.cod_nomenclador, item.tipo_calculo, fecha_precio, reparto,
        )
        tipo = await derivar_tipo(db, item.cod_nomenclador, prestador.tipo, cod_obra)
        # Con clínica (Sanatorio / Honorarios individuales) el formulario propone gastos
        # en 0, pero el operador los puede corregir: acá se respeta lo que mandó (en
        # automático, gastos=0 ya deja el concepto afuera — ver `_montos_de_item`).
        h, g, a = _aplicar_porcentaje(h_base, g_base, a_base, item.porcentaje)
        if item.grupo_equipo_id is not None:
            # Se suma a un equipo ya guardado: lleva el mismo tipo que su cabeza.
            cabeza_guardada = await db.get(DetalleFacturacionCMC, item.grupo_equipo_id)
            if cabeza_guardada is not None and cabeza_guardada.tipo:
                tipo = cabeza_guardada.tipo
        elif es_solo_ayudante(h, g, a, sin_valorizar) or (es_ayudante and h <= 0 and g <= 0):
            # Una fila que factura sólo el concepto ayudante, sin equipo, es Honorarios
            # individuales (no importa la categoría del código ni si hay clínica de por medio).
            tipo = CATEGORIA_HONORARIOS_INDIVIDUALES
        # El coseguro es del acto, no de cada prestador: sólo la fila del cirujano lo
        # lleva. El pediatra cotiza su propio código, que puede traer coseguro propio:
        # se descarta igual que en la fila de ayudante. No se escala por `porcentaje`.
        if es_ayudante or es_pediatra:
            coseguro = Decimal("0")
        if coseguro > h + g + a:
            raise HTTPException(422, "El coseguro no puede superar el valor de la prestación")
        total = calcular_importe_total(h, g, a, item.cantidad, item.sesion, coseguro=coseguro)
        # Importe 0 permitido: un concepto en 0 no afecta la suma de la liquidación.

        # Fila del catálogo con la que se cotizó: `cod_nom` solo desambigua junto con
        # `cod_obr` desde que el código puede ser propio de una OS.
        nomenclador = await service_nm.resolver_nomenclador(
            db, item.cod_nomenclador, _cod_obra_to_int(cod_obra)
        )

        row = DetalleFacturacionCMC(
            calculo_snapshot=snapshot,
            periodo=periodo,
            cod_obr=cod_obra,
            # Siempre el médico (nunca la clínica) — es quien recibe la plata.
            cod_med=prestador.cod_med,
            # `cod_med_ejecutor` ya no se persiste: era solo la señal de entrada.
            cod_med_ejecutor=None,
            nro_orden="0",  # placeholder — la columna es NOT NULL; se espeja el PK abajo
            cod_nom=item.cod_nomenclador,
            nomenclador_id=nomenclador.id if nomenclador else None,
            via=item.via,
            tipo=tipo,
            grupo_equipo_id=item.grupo_equipo_id,
            # tpo_funcion derivado SOLO para coexistencia (liquidación/lotes lo leen) —
            # salvo 'P' explícito del pediatra, que por montos sería indistinguible de 'H'.
            tpo_funcion=tpo_funcion_de(
                h, g, a, ROL_AYUDANTE if es_ayudante else item.rol, sin_valorizar,
            ),
            sesion=item.sesion,
            cantidad=item.cantidad,
            honorarios=h,
            gastos=g,
            ayudante=a,
            importe_total=total,
            coseguro=coseguro,
            manual=item.tipo_calculo,
            dni_p=dni_paciente,
            nom_ape_p=nombre_paciente,
            # Derivados del prestador seleccionado: la clínica y su marca 'S'.
            cod_clinica=prestador.cod_clinica,
            tipo_orden=prestador.tipo_orden,
            # NULL cuando el operador no la cargó (carga por cantidad) — no se rellena
            # con el primer día del período, eso solo se usaba para cotizar (arriba).
            fecha_practica=item.fecha_practica,
            # Cada integrante del equipo trae la suya (el formulario copia la de la
            # cabecera, como la de práctica): acá no se hereda ni se inventa.
            fecha_prescripcion=fecha_prescripcion_de(cod_obra, item.fecha_prescripcion),
            autorizacion=item.autorizacion,
            porc=item.porcentaje,
            estado="A",
            origen_carga=actor,
            usuario=usuario,
            version=version_destino,
            sin_valorizar=sin_valorizar,
        )
        total_acum += total
        filas.append(row)
        # El pediatra también factura honorarios (de su propio código) pero NO puede
        # quedar de cabeza: la cabeza es siempre el cirujano. La validación de arriba ya
        # garantiza que el ítem 0 no es el pediatra; este `not es_pediatra` es la segunda
        # barrera, a prueba de que el payload llegue reordenado.
        if cabeza_idx is None and h > 0 and not es_pediatra:
            cabeza_idx = len(filas) - 1

    # Sin ninguna fila con honorarios (código sin precio para esa obra social, o con los
    # honorarios en $0) la regla de arriba no encuentra cabeza y el equipo quedaba sin
    # enlazar: el ayudante aparecía suelto en el listado. La cabeza es entonces el
    # cirujano por su rol: el primer ítem que no es ayudante ni pediatra ni se suma a un
    # equipo ya guardado.
    if cabeza_idx is None and len(items) > 1:
        cabeza_idx = next(
            (
                n for n, it in enumerate(items)
                if it.rol != ROL_PEDIATRA and not es_item_ayudante(it) and it.grupo_equipo_id is None
            ),
            None,
        )

    return EquipoPreparado(filas=filas, cabeza_idx=cabeza_idx, importe_total=total_acum)


async def persistir_equipo(
    db: AsyncSession, prep: EquipoPreparado, *,
    tipo_evento: str = historial.CARGADA, actor_tipo: Optional[str] = None,
    contexto_evento: Optional[dict] = None,
) -> list[int]:
    """Agrega a la sesión las filas de `preparar_equipo`, las enlaza como equipo,
    deja el evento de alta de cada una en el historial y devuelve sus ids. NO hace
    commit: lo decide quien llama. La importación por planilla pasa `tipo_evento`
    `importada` y en `contexto_evento` el archivo."""
    ids: list[int] = []
    # Equipos YA guardados a los que se suma algún ayudante: los que estaban se vuelven a repartir.
    grupos_con_ayudante_nuevo = {
        r.grupo_equipo_id for r in prep.filas
        if r.grupo_equipo_id is not None and es_fila_ayudante(r)
    }
    for row in prep.filas:
        db.add(row)
        await db.flush()  # asigna id_detalle_prestaciones (PK)
        # `nro_orden` ya no es un contador propio (el PK alcanza como identificador
        # único) — se deja igual al PK solo para no dejar NULL una columna NOT NULL
        # legacy que liquidación (`nro_orden_cmc`) y lotes todavía leen para mostrar.
        row.nro_orden = str(row.id_detalle_prestaciones)
        ids.append(row.id_detalle_prestaciones)

    # Vínculo de equipo: en POST multi-ítem, las filas sin grupo explícito apuntan a la
    # fila del médico (cabeza). El médico también queda con grupo = su propio id, así
    # `WHERE grupo_equipo_id = <id>` trae todo el equipo.
    if len(prep.filas) > 1 and prep.cabeza_idx is not None:
        cabeza_row = prep.filas[prep.cabeza_idx]
        cabeza_id = cabeza_row.id_detalle_prestaciones
        for row in prep.filas:
            if row.grupo_equipo_id is None:
                row.grupo_equipo_id = cabeza_id
            # Cada integrante (ayudante, pediatra) se guarda con el MISMO tipo que la cabeza:
            # sólo la fila de la cabeza sabe si la clínica fue el prestador (Sanatorio); el
            # resto se carga como médico y por su cuenta saldría por la categoría del código.
            if row.grupo_equipo_id == cabeza_id and row.id_detalle_prestaciones != cabeza_id and cabeza_row.tipo:
                row.tipo = cabeza_row.tipo

    for grupo in grupos_con_ayudante_nuevo:
        await rebalancear_ayudantes(db, grupo)

    await historial.registrar(db, [
        historial.evento(
            row, tipo_evento, estado_despues=row.estado, actor_tipo=actor_tipo,
            contexto=historial.contexto_de(
                row, origen=row.origen_carga, importe_total=row.importe_total,
                **(contexto_evento or {}),
            ),
        )
        for row in prep.filas
    ])
    return ids


# ── Listado de facturas / períodos ───────────────────────────────────────────
async def listar_facturas(
    db: AsyncSession,
    *,
    cod_obra: Optional[str] = None,
    periodo: Optional[str] = None,
    usuario: Optional[str] = None,
    estado: Optional[str] = None,
    solo_complementos: Optional[bool] = None,
    q: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[FacturacionCMC], int]:
    """Cabeceras de `facturacion`, de la más reciente a la más antigua (por
    `created`). Soporta filtros por obra social, período, operador (usuario),
    estado, versión (`solo_complementos`), búsqueda por nro de factura (`q`) y
    paginación. Devuelve las filas y el total de coincidencias."""
    F = FacturacionCMC
    filtros = []
    if cod_obra is not None:
        filtros.append(F.cod_obr == cod_obra)
    if periodo is not None:
        filtros.append(F.periodo == periodo)
    if usuario is not None:
        filtros.append(F.usuario == usuario)
    if estado is not None:
        filtros.append(F.estado == estado)
    else:
        filtros.append(F.estado != FACTURA_ESTADO_ARCHIVADA)
    if solo_complementos is True:
        filtros.append(F.version > 1)
    elif solo_complementos is False:
        filtros.append(F.version == 1)
    if q:
        like = f"%{q}%"
        filtros.append(
            F.nro_factura.ilike(like)
            | F.nro_factura_2.ilike(like)
            | F.nro_factura_3.ilike(like)
        )

    total = (
        await db.execute(select(func.count()).select_from(F).where(*filtros))
    ).scalar_one()

    stmt = (
        select(F).where(*filtros)
        .order_by(F.created.desc(), F.id_prestaciones.desc())
        .limit(limit).offset(offset)
    )
    rows = list((await db.execute(stmt)).scalars().all())
    return rows, total


async def calcular_importes_abiertos(
    db: AsyncSession, rows: list[FacturacionCMC],
) -> dict[int, Decimal]:
    """Total EN VIVO (suma de `detalle_facturacion` con estado 'A') para las cabeceras
    de `rows` que están abiertas. `FacturacionCMC.importe` (persistido) solo se escribe
    al cerrar (`cerrar_periodo`) — mientras la factura está abierta vale siempre 0, así
    que `listar_facturas` necesita este cálculo aparte para no mostrar $0 en una
    factura (normal o complemento) con carga en curso. Devuelve `{id_prestaciones:
    total}` solo para las abiertas; las cerradas no se tocan, se usa su `importe`
    persistido tal cual (ya es el total real, fijado al cerrar)."""
    abiertas = [r for r in rows if r.estado == FACTURA_ESTADO_ABIERTA]
    if not abiertas:
        return {}
    M = DetalleFacturacionCMC
    claves = {(r.cod_obr, r.periodo, r.version) for r in abiertas}
    stmt = (
        select(M.cod_obr, M.periodo, M.version, func.coalesce(func.sum(M.importe_total), 0))
        .where(tuple_(M.cod_obr, M.periodo, M.version).in_(claves), M.estado == "A")
        .group_by(M.cod_obr, M.periodo, M.version)
    )
    sumas = {
        (cod_obr, periodo, version): Decimal(str(total or 0))
        for cod_obr, periodo, version, total in (await db.execute(stmt)).all()
    }
    return {
        r.id_prestaciones: sumas.get((r.cod_obr, r.periodo, r.version), Decimal("0"))
        for r in abiertas
    }


async def calcular_publicado(
    db: AsyncSession, rows: list[FacturacionCMC],
) -> dict[int, bool]:
    """Estado de publicación EN VIVO por (cod_obr, periodo): True si existe al
    menos una fila de `detalle_facturacion` con publicado=1 para esa OS+período
    — sin importar versión ni estado de la prestación. No se persiste en
    `facturacion`, se recalcula en cada lectura (igual que `importe` abierto)."""
    M = DetalleFacturacionCMC
    claves = {(r.cod_obr, r.periodo) for r in rows}
    if not claves:
        return {}
    stmt = (
        select(M.cod_obr, M.periodo, func.max(M.publicado))
        .where(tuple_(M.cod_obr, M.periodo).in_(claves), M.estado != FACTURA_ESTADO_ARCHIVADA)
        .group_by(M.cod_obr, M.periodo)
    )
    publicados = {
        (cod_obr, periodo): bool(pub)
        for cod_obr, periodo, pub in (await db.execute(stmt)).all()
    }
    return {
        r.id_prestaciones: r.estado != FACTURA_ESTADO_ARCHIVADA and publicados.get((r.cod_obr, r.periodo), False)
        for r in rows
    }


# ── Detalle de factura agrupado por prestador ────────────────────────────────
def _fecha_o_none(v):
    """El legacy guardó `0000-00-00` en las fechas sin dato: el driver lo devuelve como texto
    y rompe la respuesta. Sólo se informan las fechas reales."""
    return v if isinstance(v, datetime.date) else None


async def _datos_cabecera_factura(db: AsyncSession, factura: FacturacionCMC) -> dict:
    """Datos de la cabecera para el encabezado del listado: nombre de la obra social, números
    de factura, fechas, quién la creó/cerró, comprobante y complementos del mismo período."""
    nombre_os = None
    try:
        nro_os = int(factura.cod_obr) if factura.cod_obr is not None else None
    except (TypeError, ValueError):
        nro_os = None
    if nro_os is not None:
        nombre_os = (await db.execute(
            select(ObrasSociales.OBRA_SOCIAL).where(ObrasSociales.NRO_OBRASOCIAL == nro_os)
        )).scalars().first()

    nros_factura = [
        " ".join(p for p in (str(t or "").strip(), str(n or "").strip()) if p)
        for t, n in (
            (factura.tipo_factura, factura.nro_factura),
            (factura.tipo_factura_2, factura.nro_factura_2),
            (factura.tipo_factura_3, factura.nro_factura_3),
        ) if (n or "").strip()
    ]

    # `usuario` y `fecha` se pisan en el cierre (ver FacturacionCMC): sólo son "cerrada por"
    # y "fecha de cierre" cuando la fase del Colegio ya está cerrada.
    cerrada = (factura.estado or "").upper() in FACTURA_ESTADOS_CERRADOS

    socios: set[int] = set()
    for cod in (factura.usuario, factura.creado_por):
        try:
            if cod is not None:
                socios.add(int(cod))
        except (TypeError, ValueError):
            continue
    nombres: dict[str, str] = {}
    if socios:
        nombres = {
            str(n): nom for n, nom in (await db.execute(
                select(ListadoMedico.NRO_SOCIO, ListadoMedico.NOMBRE).where(ListadoMedico.NRO_SOCIO.in_(socios))
            )).all()
        }

    otras = (await db.execute(
        select(FacturacionCMC.id_prestaciones, FacturacionCMC.version).where(
            FacturacionCMC.cod_obr == factura.cod_obr, FacturacionCMC.periodo == factura.periodo,
            FacturacionCMC.id_prestaciones != factura.id_prestaciones,
            FacturacionCMC.estado != FACTURA_ESTADO_ARCHIVADA,
        ).order_by(FacturacionCMC.version)
    )).all()

    return {
        "nombre_obra_social": nombre_os,
        "numeros_factura": nros_factura,
        "fecha_cierre": _fecha_o_none(factura.fecha) if cerrada else None,
        "fecha_envio": _fecha_o_none(factura.fecha_envio),
        "fecha_recepcion": _fecha_o_none(factura.fecha_recep),
        "cerrada_por": (nombres.get(str(factura.usuario)) or str(factura.usuario)) if cerrada and factura.usuario else None,
        "creada_por": (nombres.get(str(factura.creado_por)) or str(factura.creado_por)) if factura.creado_por else None,
        "creada_en": factura.creado_en if isinstance(factura.creado_en, datetime.datetime) else None,
        "documento_url": url_archivo(factura.documento_url),
        "afip": factura.afip,
        "otras_versiones": [{"id_factura": i, "version": v} for i, v in otras],
    }


async def obtener_factura_detalle(db: AsyncSession, factura_id: int) -> dict:
    """Detalle de una factura (cabecera `facturacion`): sus prestaciones
    (`detalle_facturacion` de la misma OS+período **y versión**, excluyendo anuladas)
    agrupadas por prestador (`cod_med`), con datos de socio/matrícula y totales recalculados
    on-the-fly — nunca se confía en un total persistido. El filtro por `version` aísla cada
    factura de sus complementos (todas quedan en 'C' y comparten cod_obr+periodo)."""
    factura = await db.get(FacturacionCMC, factura_id)
    if factura is None:
        raise HTTPException(404, "Factura no encontrada")

    M = DetalleFacturacionCMC
    archivado = None
    if factura.estado == FACTURA_ESTADO_ARCHIVADA:
        # Por lo anotado al archivarla: la clave puede ser hoy la de otra factura.
        rows = await filas_de_archivada(db, factura_id)
        archivado = await datos_de_archivado(db, factura_id)
    else:
        rows = list((await db.execute(
            select(M)
            .where(
                M.cod_obr == factura.cod_obr, M.periodo == factura.periodo,
                M.version == factura.version, M.estado.notin_(FUERA_DE_FACTURA),
            )
            .order_by(M.fecha_practica.asc(), M.id_detalle_prestaciones.asc())
        )).scalars().all())

    # Documentación digital: sólo se calcula si la obra social la tiene habilitada.
    doc_digital = await documentacion.obra_social_con_documentacion(db, factura.cod_obr)
    exigen: set[int] = set()
    cuentan: dict[int, int] = {}
    if doc_digital:
        exigen = await documentacion.exigen_en_bloque(db, rows)
        cuentan = await documentacion.contar(db, [r.id_detalle_prestaciones for r in rows])

    # Batch de médicos (socio/matrícula) para todos los cod_med (el médico que cobra),
    # las cod_clinica (organizaciones, para mostrar su nombre) y los cod_med_ejecutor
    # legacy que quedaron persistidos — un solo IN para los tres.
    nros: set[int] = set()
    for r in rows:
        for cod in (r.cod_med, r.cod_clinica, r.cod_med_ejecutor):
            if not cod:  # None y el sentinel legacy `cod_clinica = 0` ("sin clínica")
                continue
            try:
                nros.add(int(cod))
            except (TypeError, ValueError):
                continue
    medicos: dict[str, ListadoMedico] = {}
    if nros:
        med_rows = (await db.execute(
            select(ListadoMedico).where(ListadoMedico.NRO_SOCIO.in_(nros))
        )).scalars().all()
        medicos = {str(m.NRO_SOCIO): m for m in med_rows}

    nombres_clinica = await _nombres_clinica(
        db, {int(r.cod_clinica) for r in rows if r.cod_clinica},
    )

    # Nombre de especialidad por prestación — igual patrón que en
    # `_medicos_con_especialidades`: `id_especialidad` referencia
    # `Especialidad.ID_COLEGIO_ESPE`, no `Especialidad.ID` (divergen desde el 7).
    ids_especialidad = {r.id_especialidad for r in rows if r.id_especialidad}
    especialidades: dict[int, str] = {}
    if ids_especialidad:
        esp_rows = (await db.execute(
            select(Especialidad.ID_COLEGIO_ESPE, Especialidad.ESPECIALIDAD)
            .where(Especialidad.ID_COLEGIO_ESPE.in_(ids_especialidad))
        )).all()
        especialidades = {int(eid): nombre for eid, nombre in esp_rows}

    # Fallback para filas legacy con `tipo` NULL (la columna se puebla recién al cargar
    # por el módulo nuevo; el histórico de CMC nunca la tuvo). Se deriva on-the-fly con
    # la misma regla que `derivar_tipo`/`resolver_prestador`, sin tocar la fila persistida.
    tipos_legacy = await tipos_sin_clinica(
        db, {(r.cod_nom, str(r.cod_obr) if r.cod_obr is not None else None) for r in rows if r.tipo is None},
    )

    def _tipo_de(r: DetalleFacturacionCMC) -> Optional[str]:
        if r.tipo is not None:
            return r.tipo
        med = medicos.get(str(r.cod_med))
        if med is not None and med.es_organizacion:
            return TIPO_SANATORIO
        if r.cod_clinica:  # 0 = sentinel legacy "sin clínica"
            return CATEGORIA_HONORARIOS_INDIVIDUALES
        return tipos_legacy[(r.cod_nom, str(r.cod_obr) if r.cod_obr is not None else None)]

    # Agrupar por cod_med preservando el orden de aparición (ya viene ordenado por fecha).
    # cod_med puede volver como int en filas legacy (columna declarada String pero
    # tipada INT en la DB) → normalizar a str antes de usarlo como clave/lookup.
    grupos: dict[str, dict] = {}
    orden_grupos: list[str] = []
    for r in rows:
        cod_med = str(r.cod_med)
        if cod_med not in grupos:
            medico = medicos.get(cod_med)
            grupos[cod_med] = {
                "cod_medico": cod_med,
                "nombre": medico.NOMBRE if medico else None,
                "matricula": medico.MATRICULA_PROV if medico else None,
                # Legacy: el payee ya nunca es una clínica (el médico es siempre quien
                # cobra). Queda en False salvo en filas históricas cargadas con el
                # modelo viejo. La clínica ahora se informa por prestación (`cod_clinica`).
                "pago_a_clinica": bool(medico.es_organizacion) if medico else False,
                "cantidad_prestaciones": 0,
                "total_cantidad": 0,
                "total_honorarios": Decimal("0"),
                "total_gastos": Decimal("0"),
                "total_subtotal": Decimal("0"),
                "prestaciones": [],
            }
            orden_grupos.append(cod_med)
        g = grupos[cod_med]
        h, ga, a = _dec(r.honorarios), _dec(r.gastos), _dec(r.ayudante)
        subtotal = _dec(r.importe_total)
        g["cantidad_prestaciones"] += 1
        g["total_cantidad"] += (r.cantidad or 1) * (r.sesion or 1)
        g["total_honorarios"] += h
        g["total_gastos"] += ga
        g["total_subtotal"] += subtotal
        ejecutor = medicos.get(str(r.cod_med_ejecutor)) if r.cod_med_ejecutor else None
        g["prestaciones"].append({
            "id": r.id_detalle_prestaciones,
            "periodo": r.periodo,
            "autorizacion": r.autorizacion,
            "fecha_practica": r.fecha_practica,
            "fecha_prescripcion": r.fecha_prescripcion,
            "created": r.created,
            "codigo": r.cod_nom,
            "nro_afiliado": r.dni_p,
            "nombre_paciente": r.nom_ape_p,
            # Médico ejecutor — legacy, sólo en filas viejas (hoy el ejecutor ES cod_med).
            "cod_medico_ejecutor": str(r.cod_med_ejecutor) if r.cod_med_ejecutor else None,
            "nombre_ejecutor": ejecutor.NOMBRE if ejecutor else None,
            # Clínica bajo la que se ejecutó (tipo_orden='S'); None si el médico factura solo.
            "cod_clinica": r.cod_clinica or None,
            "nombre_clinica": nombres_clinica.get(int(r.cod_clinica)) if r.cod_clinica else None,
            "tipo_orden": r.tipo_orden,
            "cantidad": r.cantidad,
            "sesion": r.sesion,
            "porcentaje": r.porc,
            "honorarios": r.honorarios,
            "gastos": r.gastos,
            "ayudante": r.ayudante,
            "coseguro": r.coseguro,
            "tipo_prestador": _derivar_tipo_prestador(h, ga, a, r.tpo_funcion, r.sin_valorizar),
            "subtotal": r.importe_total,
            "tipo": _tipo_de(r),
            "revisado": r.revisado,
            "estado": r.estado,
            "grupo_equipo_id": r.grupo_equipo_id,
            "id_especialidad": r.id_especialidad or None,
            "especialidad_nombre": especialidades.get(r.id_especialidad),
            "requiere_documentacion": r.id_detalle_prestaciones in exigen,
            "documentos_count": cuentan.get(r.id_detalle_prestaciones, 0),
        })

    # Orden final de grupos: por nombre del médico, fallback cod_medico.
    orden_grupos.sort(key=lambda c: (grupos[c]["nombre"] or "", c))
    prestadores = [grupos[c] for c in orden_grupos]

    cabecera = await _datos_cabecera_factura(db, factura)
    total_importe = sum((g["total_subtotal"] for g in prestadores), Decimal("0"))
    total_auditado = (
        sum((_dec(r.importe_total) for r in rows if r.revisado), Decimal("0")) if doc_digital else total_importe
    )

    return {
        "id_factura": factura.id_prestaciones,
        "periodo": factura.periodo,
        "periodo_label": periodo_label(factura.periodo) if factura.periodo else "",
        "cod_obra": factura.cod_obr,
        "estado": factura.estado,
        "estado_doctor": factura.estado_doctor,
        "version": factura.version,
        "es_complemento": factura.version > 1,
        "archivado": archivado,
        **cabecera,
        # Unidades facturadas, no filas: una prestación con cantidad=2 y sesion=3 cuenta 6
        # (mismo criterio que el importe: cantidad * sesion).
        "total_prestaciones": sum((r.cantidad or 1) * (r.sesion or 1) for r in rows),
        "total_importe": total_importe,
        "documentacion_digital": doc_digital,
        "total_auditado": total_auditado,
        "total_proyectado": total_importe,
        "sin_auditar": sum(1 for r in rows if not r.revisado) if doc_digital else 0,
        "requieren_documentos": len(exigen),
        "con_documentos": sum(1 for i in exigen if cuentan.get(i, 0) > 0),
        "prestadores": prestadores,
    }


# ── Listado ──────────────────────────────────────────────────────────────────
async def listar_prestaciones(
    db: AsyncSession,
    *,
    prestacion_id: Optional[int] = None,
    cod_obra: Optional[str] = None,
    periodo: Optional[str] = None,
    cod_medico: Optional[str] = None,
    cod_nomenclador: Optional[str] = None,
    estado: Optional[str] = None,
    tipo: Optional[str] = None,
    grupo_equipo_id: Optional[int] = None,
    dni_paciente: Optional[str] = None,
    nombre_paciente: Optional[str] = None,
    fecha_desde: Optional[datetime.date] = None,
    fecha_hasta: Optional[datetime.date] = None,
    revisado: Optional[bool] = None,
    q: Optional[str] = None,
    orden_o_autorizacion: Optional[str] = None,
    solo_facturas_abiertas: bool = False,
    publicado: Optional[bool] = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[PrestacionRead], int]:
    M = DetalleFacturacionCMC
    filtros = []
    # Búsqueda por ID exacto: va por PK (0 ms + COUNT instantáneo), no por LIKE.
    # Es el primer campo del buscador de la pantalla de consulta de prestaciones.
    if prestacion_id is not None:
        filtros.append(M.id_detalle_prestaciones == prestacion_id)
    if revisado is not None:
        filtros.append(M.revisado == revisado)
    # "Mi recepción" del médico: sólo lo que el Colegio publicó (ver
    # `service.publicar_periodo`). Sin este filtro (None) se ve todo, publicado o no
    # — el comportamiento de siempre para el listado administrativo.
    if publicado is not None:
        filtros.append(M.publicado == publicado)
    # La recepción muestra sólo lo vigente: ni las eliminadas ni las que rechazó la O.S.
    # (las dos en X). Publicar un período marca todas sus filas, en cualquier estado.
    if publicado:
        filtros.append(M.estado.notin_(FUERA_DE_FACTURA))
    # Las archivadas no se listan: sólo si se las pide por estado o se busca una por ID.
    elif estado is None and prestacion_id is None:
        filtros.append(M.estado != FACTURA_ESTADO_ARCHIVADA)
    if cod_obra is not None:
        filtros.append(M.cod_obr == cod_obra)
    if periodo is not None:
        filtros.append(M.periodo == periodo)
    if cod_medico is not None:
        filtros.append(M.cod_med == cod_medico)
    if cod_nomenclador is not None:
        filtros.append(M.cod_nom == cod_nomenclador)
    if estado is not None:
        filtros.append(M.estado == estado)
    if tipo is not None:
        filtros.append(M.tipo == tipo)
    if grupo_equipo_id is not None:
        # Incluye a la cabecera aunque no tenga el grupo cargado (cargas viejas: los
        # integrantes apuntan a ella pero ella misma quedó con `grupo_equipo_id` NULL).
        filtros.append(
            (M.grupo_equipo_id == grupo_equipo_id) | (M.id_detalle_prestaciones == grupo_equipo_id)
        )
    if dni_paciente is not None:
        filtros.append(M.dni_p == dni_paciente)
    if nombre_paciente is not None:
        filtros.append(M.nom_ape_p.ilike(f"%{nombre_paciente}%"))
    if fecha_desde is not None:
        filtros.append(M.fecha_practica >= fecha_desde)
    if fecha_hasta is not None:
        filtros.append(M.fecha_practica <= fecha_hasta)
    if q:
        like = f"%{q}%"
        filtros.append(
            M.cod_med.ilike(like) | M.cod_nom.ilike(like)
            | M.nom_ape_p.ilike(like) | M.nro_orden.ilike(like)
        )
    # Segundo campo del buscador de la pantalla de consulta: UN input, dos columnas.
    # El OR es INTERNO al filtro — se combina con AND con `q` y con el resto, igual
    # que todos los demás filtros de esta función.
    if orden_o_autorizacion:
        like_oa = f"%{orden_o_autorizacion.strip()}%"
        filtros.append(M.nro_orden.ilike(like_oa) | M.autorizacion.ilike(like_oa))

    # `estado="A"` es una copia denormalizada de "mi factura está abierta", y una carga
    # masiva por fuera de la API puede desincronizarla: en abril/2026 una reimportación
    # metió 1.572 filas en 'A' sobre la factura 411/202601 ya cerrada, y la tabla del
    # formulario de carga las mostró como si todavía se pudieran tocar. Con este flag el
    # listado pregunta por el estado real de la cabecera en vez de confiar en la copia.
    #
    # El JOIN es INNER a propósito: una prestación sin cabecera no pertenece a ninguna
    # factura abierta (las anuladas quedan huérfanas cuando `_cleanup_factura_si_vacia`
    # borra la cabecera vacía) y no tiene por qué aparecer.
    def _con_join(stmt):
        if not solo_facturas_abiertas:
            return stmt
        return stmt.join(
            FacturacionCMC,
            and_(
                FacturacionCMC.cod_obr == M.cod_obr,
                FacturacionCMC.periodo == M.periodo,
                FacturacionCMC.version == M.version,
            ),
        ).where(FacturacionCMC.estado == FACTURA_ESTADO_ABIERTA)

    total = (
        await db.execute(_con_join(select(func.count()).select_from(M)).where(*filtros))
    ).scalar_one()

    # Orden por fecha de CARGA (`created`), no por `fecha_practica` — el médico puede
    # cargar hoy una prestación de hace semanas y tiene que aparecer primera igual.
    # Tampoco por el ID autoincremental: las importaciones masivas de CMC intercalan
    # rangos de ID que no coinciden con el orden real de carga.
    #
    # El desempate por ID NO es cosmético: las cargas en lote comparten `created` al
    # segundo (hay bloques de más de 2.000 filas con el mismo timestamp) y sin
    # desempate el orden dentro de esos bloques queda indefinido — con paginación por
    # OFFSET eso repite y saltea filas entre páginas.
    stmt = (
        _con_join(select(M)).where(*filtros)
        .order_by(M.created.desc(), M.id_detalle_prestaciones.desc())
        .limit(limit).offset(offset)
    )
    rows = (await db.execute(stmt)).scalars().all()
    return await _to_prestacion_read_list(db, rows), total


async def prestaciones_recientes(
    db: AsyncSession, cod_obra: str, usuario: Optional[str] = None
) -> list[PrestacionRead]:
    periodo = await get_periodo_activo(db, cod_obra)
    M = DetalleFacturacionCMC
    filtros = [M.cod_obr == cod_obra, M.periodo == periodo, M.estado == "A"]
    if usuario is not None:
        filtros.append(M.usuario == usuario)
    stmt = (
        select(M).where(*filtros)
        # 30 (no 10): la tabla bajo el formulario de carga tiene que mostrar la tanda
        # completa que viene cargando el operador, no sólo las últimas diez.
        # Orden por fecha de carga, con el ID como desempate — mismo criterio que
        # `listar_prestaciones`, ver el comentario ahí.
        .order_by(M.created.desc(), M.id_detalle_prestaciones.desc()).limit(30)
    )
    rows = (await db.execute(stmt)).scalars().all()
    return await _to_prestacion_read_list(db, rows)


# ── Detalle de una prestación (precarga de formulario de edición) ────────────
def _tipo_prestador_de(row: DetalleFacturacionCMC) -> Optional[str]:
    return _derivar_tipo_prestador(
        _dec(row.honorarios), _dec(row.gastos), _dec(row.ayudante), row.tpo_funcion,
        row.sin_valorizar,
    )


async def _nombres_clinica(db: AsyncSession, cods: set[int]) -> dict[int, str]:
    """Nombre de cada `cod_clinica`. Hay dos espacios de códigos que no se pisan: las
    organizaciones cargadas por el módulo nuevo (`listado_medico` con es_organizacion=1,
    NRO_SOCIO >= 9000) y las clínicas del sistema viejo (tabla `clinicas`, ID <= 99).
    Resolver todo contra `listado_medico` devolvía el nombre de un MÉDICO cualquiera que
    casualmente tuviera ese NRO_SOCIO (ej. cod_clinica=2 → un prestador)."""
    if not cods:
        return {}
    orgs = (await db.execute(
        select(ListadoMedico.NRO_SOCIO, ListadoMedico.NOMBRE)
        .where(ListadoMedico.NRO_SOCIO.in_(cods), ListadoMedico.es_organizacion == True)  # noqa: E712
    )).all()
    nombres = {int(nro): nombre for nro, nombre in orgs}
    faltan = cods - nombres.keys()
    if faltan:
        legacy = (await db.execute(
            select(Clinicas.ID, Clinicas.CLINICA).where(Clinicas.ID.in_(faltan))
        )).all()
        nombres.update({int(cid): nombre for cid, nombre in legacy})
    return nombres


async def _to_prestacion_read_list(
    db: AsyncSession, rows: Sequence[DetalleFacturacionCMC],
) -> list[PrestacionRead]:
    """Convierte filas ORM a `PrestacionRead` completando `tipo_prestador` (no viene del
    ORM), `nombre_obra_social` (batch contra `obras_sociales`), `nombre_clinica` (batch
    contra `listado_medico`) y `descripcion` (batch contra `nm_valores`, por (obra
    social, código) — ya no contra `nm_nomenclador`, ver plan de reestructura del
    nomenclador), sin N+1. Mismo criterio que `obtener_prestacion` — reusado acá para
    que el listado también lo traiga."""
    nros_os: set[int] = set()
    nros_clinica: set[int] = set()
    nomenclador_ids: set[int] = set()
    pares_os_nom: set[tuple[int, int]] = set()
    for row in rows:
        try:
            os_int = int(row.cod_obr)
            nros_os.add(os_int)
        except (TypeError, ValueError):
            os_int = None
        if row.cod_clinica:  # 0 = sentinel legacy "sin clínica"
            nros_clinica.add(int(row.cod_clinica))
        if row.nomenclador_id is not None:
            nomenclador_ids.add(row.nomenclador_id)
            if os_int is not None:
                pares_os_nom.add((os_int, row.nomenclador_id))
    nombres_os: dict[int, str] = {}
    if nros_os:
        os_rows = (await db.execute(
            select(ObrasSociales.NRO_OBRASOCIAL, ObrasSociales.OBRA_SOCIAL)
            .where(ObrasSociales.NRO_OBRASOCIAL.in_(nros_os))
        )).all()
        nombres_os = {nro: nombre for nro, nombre in os_rows}
    nombres_clinica = await _nombres_clinica(db, nros_clinica)

    descripciones: dict[tuple[int, int], str] = {}
    if pares_os_nom:
        valor_rows = (await db.execute(
            select(Valor.obra_social_nro, Valor.nomenclador_id, func.max(Valor.descripcion))
            .where(
                tuple_(Valor.obra_social_nro, Valor.nomenclador_id).in_(pares_os_nom),
                Valor.estado == "activo",
                Valor.descripcion.is_not(None),
                Valor.descripcion != "",
            )
            .group_by(Valor.obra_social_nro, Valor.nomenclador_id)
        )).all()
        descripciones = {(os, nid): d for os, nid, d in valor_rows}

        codigo_por_id = {
            nid: cod for nid, cod in (await db.execute(
                select(NomencladorCMC.id, NomencladorCMC.codigo).where(NomencladorCMC.id.in_(nomenclador_ids))
            )).all()
        }
        faltan = {
            (codigo_por_id[nid], os)
            for os, nid in pares_os_nom
            if (os, nid) not in descripciones and nid in codigo_por_id
        }
        legacy = await service_nm.descripciones_legacy(db, faltan) if faltan else {}
        for os, nid in pares_os_nom:
            if (os, nid) in descripciones or nid not in codigo_por_id:
                continue
            texto = legacy.get((codigo_por_id[nid], os))
            if texto:
                descripciones[(os, nid)] = texto

    out = []
    for row in rows:
        item = PrestacionRead.model_validate(row)
        item.tipo_prestador = _tipo_prestador_de(row)
        try:
            os_int = int(row.cod_obr)
            item.nombre_obra_social = nombres_os.get(os_int)
        except (TypeError, ValueError):
            os_int = None
        if row.cod_clinica:
            item.nombre_clinica = nombres_clinica.get(int(row.cod_clinica))
        if row.nomenclador_id is not None and os_int is not None:
            item.descripcion = descripciones.get((os_int, row.nomenclador_id))
        out.append(item)
    return out


async def obtener_prestacion(db: AsyncSession, prestacion_id: int) -> PrestacionRead:
    """Detalle de una prestación + su equipo. `grupo` trae los demás integrantes que
    comparten `grupo_equipo_id` (ayudantes/gastos/cabeza), para que el front pueda cargar
    todo el equipo al editar — simétrico: pedir el detalle de un ayudante también trae la
    cabecera, y viceversa. `[]` si la prestación no pertenece a un equipo.

    Cada fila (principal e integrantes de `grupo`) trae `tipo_prestador`
    ("Medico"/"Ayudante"/"Gastos") para que el front identifique cuál es la cabecera sin
    interpretar el código legacy `tpo_funcion`."""
    row = await db.get(DetalleFacturacionCMC, prestacion_id)
    if row is None:
        raise HTTPException(404, "Prestación no encontrada")

    # Vía `_to_prestacion_read_list` (no `PrestacionRead.model_validate` a mano, como
    # antes): así también se resuelven `nombre_obra_social`/`nombre_clinica`, que el
    # listado ya trae y este endpoint dejaba en None por una asimetría de vieja data.
    principal = (await _to_prestacion_read_list(db, [row]))[0]
    principal.grupo = []
    # La cabecera de una carga vieja puede tener `grupo_equipo_id` NULL aunque otras filas
    # apunten a ella: su equipo es el que cuelga de su propio id. Y cuando `row` es un
    # integrante, la cabecera se incluye por id (tenga o no su propio grupo cargado).
    grupo_id = row.grupo_equipo_id if row.grupo_equipo_id is not None else prestacion_id
    siblings = (await db.execute(
        select(DetalleFacturacionCMC)
        .where(
            (DetalleFacturacionCMC.grupo_equipo_id == grupo_id)
            | (DetalleFacturacionCMC.id_detalle_prestaciones == grupo_id),
            DetalleFacturacionCMC.id_detalle_prestaciones != prestacion_id,
            DetalleFacturacionCMC.estado.notin_(_estados_fuera_para(row)),
        )
        .order_by(DetalleFacturacionCMC.id_detalle_prestaciones.asc())
    )).scalars().all()
    principal.grupo = await _to_prestacion_read_list(db, siblings)
    return principal


# ── Ficha completa (pantalla de consulta, solo lectura) ──────────────────────
# Lo que la O.S. devuelve cuando no autoriza. 'pendiente' es de filas viejas, y Nobis
# graba su "P-Pendiente" como 'rechazada': las dos nacen en X sin que nadie las elimine.
VALIDACION_RECHAZOS = ("rechazada", "pendiente")


def estado_de_ficha(row: DetalleFacturacionCMC, eventos: Sequence[HistorialEventoOut]) -> EstadoFichaOut:
    """La franja de estado de la ficha. `eventos` va del más reciente al más viejo."""
    if row.estado == FACTURA_ESTADO_ARCHIVADA:
        archivada = next((e for e in eventos if e.tipo == historial.ARCHIVADA), None)
        if archivada is None:
            return EstadoFichaOut(clase="archivada")
        return EstadoFichaOut(
            clase="archivada", motivo_texto=archivada.motivo_texto,
            actor_tipo=archivada.actor_tipo, actor_socio=archivada.actor_socio,
            actor_nombre=archivada.actor_nombre, ocurrido_en=archivada.ocurrido_en,
        )
    if row.estado != "X":
        clase = {"A": "vigente", "C": "cerrada"}.get(row.estado or "", "liquidada")
        return EstadoFichaOut(clase=clase)

    rechazo_os = row.validacion_estado in VALIDACION_RECHAZOS
    respuesta_os = row.validacion_detalle if rechazo_os else None
    baja = next((e for e in eventos if e.tipo in (historial.ELIMINADA, historial.RECHAZADA_OS)), None)
    if baja is not None:
        if baja.tipo == historial.RECHAZADA_OS:
            clase = "rechazada_os"
        else:
            clase = "eliminada_medico" if baja.actor_tipo == historial.ACTOR_MEDICO else "eliminada_colegio"
        return EstadoFichaOut(
            clase=clase, motivo_codigo=baja.motivo_codigo, motivo_texto=baja.motivo_texto,
            actor_tipo=baja.actor_tipo, actor_socio=baja.actor_socio, actor_nombre=baja.actor_nombre,
            ocurrido_en=baja.ocurrido_en, respuesta_os=respuesta_os,
        )
    # Sin historial: lo que se puede deducir de la fila.
    if row.validacion_anulada:
        clase = "eliminada_medico"
    elif rechazo_os:
        clase = "rechazada_os"
    else:
        clase = "eliminada"
    return EstadoFichaOut(clase=clase, respuesta_os=respuesta_os)


async def registro_de_archivado(db: AsyncSession, factura_id: int) -> Optional[FacturacionArchivo]:
    """El archivado que sigue en pie (sin desarchivar), si lo hay."""
    R = FacturacionArchivo
    return (await db.execute(
        select(R).where(R.factura_id == factura_id, R.desarchivado_en.is_(None))
        .order_by(R.id.desc()).limit(1)
    )).scalar_one_or_none()


async def filas_de_archivada(db: AsyncSession, factura_id: int) -> list[DetalleFacturacionCMC]:
    """Las prestaciones de una factura archivada, según lo anotado al archivarla."""
    registro = await registro_de_archivado(db, factura_id)
    if registro is None:
        return []
    D, I = DetalleFacturacionCMC, FacturacionArchivoItem
    return list((await db.execute(
        select(D).join(I, I.detalle_id == D.id_detalle_prestaciones)
        .where(I.archivo_id == registro.id)
        .order_by(D.fecha_practica.asc(), D.id_detalle_prestaciones.asc())
    )).scalars().all())


async def datos_de_archivado(db: AsyncSession, factura_id: int) -> Optional[dict]:
    """Quién, cuándo y por qué se archivó, para el encabezado de la factura."""
    registro = await registro_de_archivado(db, factura_id)
    if registro is None:
        return None
    nombres = await _nombres_por_usuario(db, [registro.archivado_por])
    return {
        "motivo": registro.motivo,
        "archivado_por": nombres.get(registro.archivado_por) or registro.archivado_por,
        "archivado_en": registro.archivado_en,
    }


async def _cabecera_de_fila(
    db: AsyncSession, row: DetalleFacturacionCMC,
) -> Optional[FacturacionCMC]:
    """La factura a la que pertenece la prestación. Una archivada, la que la archivó (puede
    haber otra hoy con la misma obra social, período y versión); el resto, la vigente."""
    F, R, I = FacturacionCMC, FacturacionArchivo, FacturacionArchivoItem
    if row.estado == FACTURA_ESTADO_ARCHIVADA:
        stmt = (
            select(F)
            .join(R, and_(R.factura_id == F.id_prestaciones, R.desarchivado_en.is_(None)))
            .join(I, I.archivo_id == R.id)
            .where(I.detalle_id == row.id_detalle_prestaciones)
        )
    else:
        stmt = select(F).where(
            F.cod_obr == row.cod_obr, F.periodo == row.periodo, F.version == row.version,
            F.estado != FACTURA_ESTADO_ARCHIVADA,
        )
    return (await db.execute(stmt)).scalars().first()


async def obtener_prestacion_ficha(
    db: AsyncSession, prestacion_id: int
) -> PrestacionFichaOut:
    """Registro completo de `detalle_facturacion` (sin los recortes de `PrestacionRead`)
    más los códigos resueltos: médico, clínica, obra social, nomenclador, paciente,
    cabecera de factura, quién la cargó, el equipo quirúrgico y el historial de
    auditoría. Pantalla de soporte/consulta — no modifica nada.

    Once consultas fijas, todas por PK o índice, sin N+1 (nada de resolver una a una
    por fila de equipo o evento de auditoría)."""
    row = await db.get(DetalleFacturacionCMC, prestacion_id)
    if row is None:
        raise HTTPException(404, "Prestación no encontrada")

    # Equipo: mismos hermanos que `obtener_prestacion`, pero acá se devuelven como
    # `PrestacionRead` completos (con nombre de OS/clínica) en vez de un ref chico —
    # es lo que el front va a mostrar en la tabla de integrantes.
    equipo: list[PrestacionRead] = []
    if row.grupo_equipo_id is not None:
        siblings = (await db.execute(
            select(DetalleFacturacionCMC)
            .where(
                DetalleFacturacionCMC.grupo_equipo_id == row.grupo_equipo_id,
                DetalleFacturacionCMC.estado.notin_(_estados_fuera_para(row)),
            )
            .order_by(DetalleFacturacionCMC.id_detalle_prestaciones.asc())
        )).scalars().all()
        equipo = await _to_prestacion_read_list(db, siblings)

    eventos_rows = (await db.execute(
        select(AuditLogFacturacion)
        .where(AuditLogFacturacion.prestacion_id == prestacion_id)
        .order_by(AuditLogFacturacion.id.desc())
        .limit(200)
    )).scalars().all()

    # Un solo IN para todos los médicos que puede necesitar la ficha: quien cobra, la
    # clínica, el ejecutor legacy, quien la cargó y quienes aparecen en el historial.
    nros_socio: set[int] = {e.actor_socio for e in eventos_rows if e.actor_socio}
    for cod in (row.cod_med, row.cod_clinica, row.cod_med_ejecutor, row.usuario):
        try:
            n = int(cod)
        except (TypeError, ValueError):
            continue
        if n:  # 0 = sentinel legacy "sin clínica" — no es un socio real
            nros_socio.add(n)
    medicos_by_nro: dict[int, ListadoMedico] = {}
    if nros_socio:
        med_rows = (await db.execute(
            select(ListadoMedico).where(ListadoMedico.NRO_SOCIO.in_(nros_socio))
        )).scalars().all()
        medicos_by_nro = {m.NRO_SOCIO: m for m in med_rows}

    def _socio_ref(cod: Optional[str]) -> Optional[SocioRefOut]:
        try:
            n = int(cod)
        except (TypeError, ValueError):
            return None
        m = medicos_by_nro.get(n)
        if m is None:
            return None
        return SocioRefOut(
            nro_socio=m.NRO_SOCIO, nombre=m.NOMBRE, matricula_prov=m.MATRICULA_PROV,
            categoria=m.CATEGORIA, es_organizacion=bool(m.es_organizacion),
        )

    medico = _socio_ref(row.cod_med)
    clinica = _socio_ref(row.cod_clinica) if row.cod_clinica else None
    cargado_por = _socio_ref(row.usuario)

    obra_social = None
    try:
        cod_obr_int = int(row.cod_obr)
    except (TypeError, ValueError):
        cod_obr_int = None
    if cod_obr_int is not None:
        os_row = (await db.execute(
            select(ObrasSociales).where(ObrasSociales.NRO_OBRASOCIAL == cod_obr_int)
        )).scalars().first()
        if os_row is not None:
            obra_social = ObraSocialRefOut(
                nro_obrasocial=os_row.NRO_OBRASOCIAL, nombre=os_row.OBRA_SOCIAL,
            )

    # Nomenclador: se prefiere el vínculo persistido; si es NULL (frecuente en filas
    # importadas de CMC) se cae al resolver por (cod_nom, cod_obr), que ya implementa
    # la precedencia "código propio de la OS > compartido" — no se reimplementa acá.
    nomenclador = None
    if row.nomenclador_id is not None:
        nom_row = await db.get(NomencladorCMC, row.nomenclador_id)
        resuelto_por_codigo = False
    elif row.cod_nom and cod_obr_int is not None:
        nom_row = await service_nm.resolver_nomenclador(db, row.cod_nom, cod_obr_int)
        resuelto_por_codigo = nom_row is not None
    else:
        nom_row = None
        resuelto_por_codigo = False
    if nom_row is not None:
        nomenclador = NomencladorRefOut(
            id=nom_row.id, codigo=nom_row.codigo, descripcion=nom_row.descripcion,
            categoria=nom_row.categoria, complejidad=nom_row.complejidad,
            resuelto_por_codigo=resuelto_por_codigo,
        )

    paciente = None
    if row.dni_p:
        af_row = (await db.execute(
            select(Afiliado).where(Afiliado.dni == row.dni_p)
        )).scalars().first()
        if af_row is not None:
            paciente = AfiliadoRefOut(id=af_row.id, dni=af_row.dni, nombre=af_row.nombre)

    factura = None
    if cod_obr_int is not None:
        fact_row = await _cabecera_de_fila(db, row)
        if fact_row is not None:
            factura = FacturaRead.model_validate(fact_row)
            factura.periodo_label = periodo_label(fact_row.periodo)

    # Auditoría: por igualdad (no LIKE) sobre `route` (la plantilla, indexada) y
    # `path` (la URL concreta) — sólo PATCH/DELETE quedan atribuibles a un id: el POST
    # que la creó audita `/prestaciones` sin el id (carga de N ítems de un saque).
    audit_rows = (await db.execute(
        select(AuditLog)
        .where(
            AuditLog.route == "/api/facturacion/prestaciones/{id}",
            AuditLog.path == f"/api/facturacion/prestaciones/{prestacion_id}",
            AuditLog.method.in_(("PATCH", "DELETE")),
        )
        .order_by(AuditLog.timestamp.desc())
        .limit(50)
    )).scalars().all()
    auditoria: list[AuditoriaEventoOut] = []
    nombres_audit: dict[int, str] = {}
    if audit_rows:
        nros_audit = {a.nro_socio for a in audit_rows if a.nro_socio}
        if nros_audit:
            rows_audit = (await db.execute(
                select(ListadoMedico.NRO_SOCIO, ListadoMedico.NOMBRE)
                .where(ListadoMedico.NRO_SOCIO.in_(nros_audit))
            )).all()
            nombres_audit = {nro: nombre for nro, nombre in rows_audit}
        auditoria = [
            AuditoriaEventoOut(
                id=a.id, timestamp=a.timestamp, method=a.method,
                status_code=a.status_code, nro_socio=a.nro_socio,
                nombre=nombres_audit.get(a.nro_socio) if a.nro_socio else None,
                role=a.role, ip=a.ip, request_body=a.request_body,
            )
            for a in audit_rows
        ]

    prestacion = PrestacionCrudaOut.model_validate(row)
    prestacion.periodo_label = periodo_label(row.periodo) if row.periodo else None
    prestacion.tipo_prestador = _tipo_prestador_de(row)
    if row.orden_path:
        prestacion.orden_url = url_archivo(row.orden_path)

    def _nombre(nro: Optional[int]) -> Optional[str]:
        m = medicos_by_nro.get(nro) if nro else None
        return m.NOMBRE if m is not None else None

    historial_out = [
        HistorialEventoOut(
            id=e.id, ocurrido_en=e.ocurrido_en, tipo=e.tipo,
            estado_antes=e.estado_antes, estado_despues=e.estado_despues,
            actor_tipo=e.actor_tipo, actor_socio=e.actor_socio, actor_nombre=_nombre(e.actor_socio),
            motivo_codigo=e.motivo_codigo, motivo_texto=e.motivo_texto,
            cambios=e.cambios, contexto=e.contexto, fuente=e.fuente,
        )
        for e in eventos_rows
    ]

    estado = estado_de_ficha(row, historial_out)
    if estado.clase == "eliminada":
        # Anterior al historial: si la auditoría general tiene el DELETE que la eliminó, de
        # ahí salen quién y cuándo (motivo no hay: el DELETE no lo pedía).
        baja = next((a for a in audit_rows if a.method == "DELETE" and 200 <= a.status_code < 300), None)
        if baja is not None:
            estado = EstadoFichaOut(
                clase="eliminada_colegio", actor_tipo=historial.ACTOR_COLEGIO,
                actor_socio=baja.nro_socio, actor_nombre=nombres_audit.get(baja.nro_socio) if baja.nro_socio else None,
                ocurrido_en=baja.timestamp,
            )

    return PrestacionFichaOut(
        prestacion=prestacion,
        estado=estado,
        historial=historial_out,
        medico=medico,
        clinica=clinica,
        cargado_por=cargado_por,
        obra_social=obra_social,
        nomenclador=nomenclador,
        paciente=paciente,
        factura=factura,
        equipo=equipo,
        auditoria=auditoria,
    )


# ── Edición ──────────────────────────────────────────────────────────────────
def seleccion_prestador_de(
    row: DetalleFacturacionCMC,
) -> tuple[str, Optional[str], Optional[int]]:
    """(cod_medico, cod_medico_ejecutor, cod_clinica) tal como los habría mandado el
    front para esta fila guardada. El discriminador es `tipo`, NO `tipo_orden` (que
    vale 'S' en los dos casos con clínica)."""
    if row.cod_med_ejecutor:
        # Fila legacy (2026-07-17→30): `cod_med` era la clínica-payee y el ejecutor iba
        # aparte. Se reconstruye con esa semántica vieja y el resolver la reacomoda al
        # layout nuevo — editar una de estas filas la migra sola.
        return str(row.cod_med), str(row.cod_med_ejecutor), None
    if row.tipo == TIPO_SANATORIO and row.cod_clinica:
        # Caso 1: el prestador fue la clínica; el médico que cobra es el ejecutor.
        return str(row.cod_clinica), str(row.cod_med), None
    # Casos 2 y 3: el prestador fue el médico; la clínica (si hay) es el ámbito.
    return str(row.cod_med), None, row.cod_clinica


async def medico_de_la_cabeza(
    db: AsyncSession, grupo_equipo_id: Optional[int], propio_id: Optional[int] = None,
) -> Optional[ListadoMedico]:
    """Médico de cabecera (el cirujano) del equipo `grupo_equipo_id`, o None si la
    fila no es de un equipo o es ella misma la cabeza.

    Un ayudante cotiza con el médico de cabecera: la especialidad que exige el
    código (habilitación y variante NE) es la del que hace la práctica, no la de
    quien lo asiste."""
    if grupo_equipo_id is None or grupo_equipo_id == propio_id:
        return None
    cabeza = await db.get(DetalleFacturacionCMC, grupo_equipo_id)
    if cabeza is None:
        return None
    prestador = await resolver_prestador(db, *seleccion_prestador_de(cabeza), validar_clinica=False)
    return prestador.medico


async def editar_prestacion(
    db: AsyncSession, prestacion_id: int, payload: PrestacionUpdate
) -> DetalleFacturacionCMC:
    row = await db.get(DetalleFacturacionCMC, prestacion_id)
    if row is None:
        raise HTTPException(404, "Prestación no encontrada")
    if row.estado != "A":
        raise HTTPException(409, "Prestación cerrada/liquidada, no se puede editar")
    # Editar no depende de la fase médico, solo de que el Colegio no haya cerrado
    # el período — ver `_gate_edicion`.
    _gate_edicion(await _get_factura(db, row.cod_obr, row.periodo))

    # Todo lo que sigue muta `row` (y a veces otras filas/cabeceras) antes de
    # llegar a `db.commit()`. Sin este try/except, una excepcion a mitad de
    # camino (gate de autorizacion, precio no admitido, destino cerrado) deja lo
    # ya mutado FLUSHEADO y COMMITEADO igual: SQLAlchemy autoflushea antes de
    # cada SELECT posterior (resolver_precio, resolver_nomenclador, etc.), y aca
    # no hay nada que dispare un rollback antes de que la excepcion se propague
    # (get_db() no lo hace). El 422/409 que ve el operador prometia que nada se
    # guardo -- sin el rollback explicito, mentia.
    try:
        data = payload.model_dump(exclude_unset=True)
        foto_antes = historial.foto(row)
        grupo_previo, era_ayudante = row.grupo_equipo_id, es_fila_ayudante(row)
        eventos_integrantes: list[dict] = []

        # Cambio de obra social y/o período: la fila se MUEVE a otra cabecera `facturacion`
        # (cod_obr+periodo+version la identifican) — no es un campo más. Mismo movimiento
        # que `mover_prestaciones_periodo`, pero a cualquier destino (no solo el período
        # adyacente) y también entre obras sociales. Se resuelve ANTES que el resto de los
        # campos porque el precio, el `tipo` y el `nomenclador_id` están scoped por OS: todo
        # lo que sigue debe ver ya el `cod_obr`/`periodo` nuevos.
        cambia_ubicacion = (
            # `cod_obr` vuelve como int de la base y el front manda el código como texto:
            # comparar tal cual daba "cambió" en toda edición (y re-etiquetaba la fila).
            ("cod_obra_social" in data and str(data["cod_obra_social"]) != str(row.cod_obr))
            or ("periodo" in data and data["periodo"] != row.periodo)
        )
        if cambia_ubicacion and (row.version or 1) > 1:
            # Una prestación de una complementaria vive en el período/OS de esa
            # complementaria: el formulario de edición no los ofrece. Para llevarla a otro
            # período está "mover período", que la re-etiqueta con la versión del destino.
            raise HTTPException(
                409,
                "Esta prestación está en una factura complementaria: no se puede cambiar su "
                "obra social ni su período desde la edición.",
            )
        if cambia_ubicacion:
            nuevo_cod_obra = data.get("cod_obra_social", row.cod_obr)
            nuevo_periodo = data.get("periodo", row.periodo)
            if nuevo_cod_obra != row.cod_obr:
                await exigir_obra_social_activa(db, nuevo_cod_obra)
            cabecera_destino = await _get_factura(db, nuevo_cod_obra, nuevo_periodo)
            # Mismo criterio que arriba: el destino solo tiene que tener abierta la
            # fase Colegio, la fase médico no aplica a una edición.
            _gate_edicion(cabecera_destino)
            cod_obra_anterior, periodo_anterior = row.cod_obr, row.periodo
            row.cod_obr = nuevo_cod_obra
            row.periodo = nuevo_periodo
            # Versión propia del destino (la de su cabecera actual, o 1 si aún no tiene):
            # una fila de una complementaria no puede quedar con una versión que no
            # matchea la cabecera del período/OS nuevo.
            row.version = cabecera_destino.version if cabecera_destino is not None else 1

        # Campo paciente: relee el nombre del padrón SÓLO si cambió el identificador. El
        # front manda `dni_paciente` en todos los PATCH, así que reescribir siempre borraba
        # el nombre de las filas importadas de CMC que traen `nom_ape_p` cargado con
        # `dni_p` vacío: el paciente no está en el padrón, no hay nada que releer, y
        # guardar una edición cualquiera (p. ej. corregir el código) lo dejaba en NULL.
        if data.get("afiliado_id"):
            # Elegido del padrón por id (puede no tener número): número y nombre de ahí.
            af = await db.get(Afiliado, data["afiliado_id"])
            if af is None:
                raise HTTPException(422, "El afiliado elegido ya no existe en el padrón.")
            row.dni_p, row.nom_ape_p = af.dni, af.nombre
        elif "dni_paciente" in data and (data["dni_paciente"] or "") != (row.dni_p or ""):
            row.dni_p = data["dni_paciente"]
            row.nom_ape_p = await _nombre_desde_afiliado(db, data["dni_paciente"])

        # El rol NO se re-deriva de los montos: un pediatra cobra honorarios igual que
        # el cirujano, así que por montos sería indistinguible. Se toma del PATCH si vino
        # (`data["rol"]`), y si no, de lo que ya tiene la fila guardada — sin esto,
        # cualquier PATCH que recotizara (ver `pricing_keys` más abajo) degradaba la fila
        # de 'P' a 'H' en silencio y perdía el rol para siempre.
        # Lo mismo el ayudante cuya fila quedó en $0: lo dicen `tpo_funcion` 'A' o la marca
        # `sin_valorizar` (ver `es_fila_ayudante`).
        rol_efectivo = data.get("rol") or (
            ROL_PEDIATRA if (row.tpo_funcion or "").upper() == TPO_FUNCION_PEDIATRA
            else ROL_AYUDANTE if es_fila_ayudante(row)
            else None
        )
        es_pediatra = rol_efectivo == ROL_PEDIATRA
        if es_pediatra and data.get("grupo_equipo_id") == prestacion_id:
            raise HTTPException(422, "El pediatra no puede ser la cabeza del equipo")

        # Mapeo de campos simples. `cod_medico`/`cod_medico_ejecutor` NO van acá: no se
        # copian tal cual a la fila, se resuelven más abajo (el médico puede terminar en
        # `cod_med` y la clínica en `cod_clinica`).
        simples = {
            "cod_nomenclador": "cod_nom",
            "via": "via",
            "autorizacion": "autorizacion",
            "grupo_equipo_id": "grupo_equipo_id",
            "cantidad": "cantidad",
            "sesion": "sesion",
            "porcentaje": "porc",
            "fecha_practica": "fecha_practica",
            "fecha_prescripcion": "fecha_prescripcion",
            "tipo_calculo": "manual",
            "honorarios": "honorarios",
            "gastos": "gastos",
            "ayudante": "ayudante",
            "coseguro": "coseguro",
        }
        for src, dst in simples.items():
            if src in data:
                setattr(row, dst, data[src])

        # Con el estado ya aplicado: en las O.S. que la exigen no se guarda sin ella
        # (tampoco una fila vieja que no la tenía, ni una que se mueve hacia esas O.S.);
        # al salir de ellas queda NULL.
        row.fecha_prescripcion = fecha_prescripcion_de(row.cod_obr, row.fecha_prescripcion)

        # Mismo gate que en la carga, con el estado ya aplicado: si el médico cambió el
        # código por uno que exige autorización, lo movió a otra OS, o borró el número,
        # corta. `requiere_autorizacion` es scoped por OS, así que un cambio de obra
        # social sin tocar el código también puede activarlo. El Colegio puede editar
        # libremente (se presupone autorizada).
        if row.origen_carga == ORIGEN_MEDICO and (
            {"cod_nomenclador", "autorizacion", "cod_obra_social"} & data.keys()
        ):
            await _validar_autorizacion_medico(db, row.cod_nom, row.cod_obr, row.autorizacion)

        # Prestador: se reconstruye la selección tal como la habría enviado el front —
        # desde la fila si el PATCH no la toca, con lo que vino si sí. `resolver_prestador`
        # reasigna cod_med / cod_clinica / tipo_orden / tipo en los tres casos.
        campos_prestador = {"cod_medico", "cod_medico_ejecutor", "cod_clinica"}
        cambio_prestador = bool(campos_prestador & data.keys())
        # Selección persistida (ver `seleccion_prestador_de`).
        prev_cod, prev_ejecutor, prev_clinica = seleccion_prestador_de(row)

        sel_cod = data.get("cod_medico", prev_cod)
        sel_ejecutor = data.get("cod_medico_ejecutor", prev_ejecutor)
        sel_clinica = data.get("cod_clinica", prev_clinica)

        # La clínica que ya venía en la fila no se revalida: las filas importadas de CMC
        # traen `cod_clinica` apuntando a socios que no están marcados como organización
        # (`es_organizacion=0`), y como el front reenvía el valor precargado en cada PATCH,
        # editar cualquier otro campo moría con "El código N no es una clínica/organización".
        # Si el PATCH la cambia por otra, esa sí se valida como siempre.
        clinica_sin_cambios = int(sel_clinica or 0) == int(row.cod_clinica or 0)
        prestador = await resolver_prestador(
            db, sel_cod, sel_ejecutor, sel_clinica, validar_clinica=not clinica_sin_cambios,
        )
        medico_precio = prestador.medico
        row.cod_med = prestador.cod_med
        row.cod_clinica = prestador.cod_clinica
        row.tipo_orden = prestador.tipo_orden
        row.cod_med_ejecutor = None  # ya no se persiste (ver resolver_prestador)

        tipo_antes = row.tipo
        # Recalcular `tipo` si cambió el prestador (clínica/ámbito), el código (su categoría)
        # o la OS (la categoría/override puede ser propio de cada obra social).
        if cambio_prestador or "cod_nomenclador" in data or "cod_obra_social" in data:
            row.tipo = await derivar_tipo(db, row.cod_nom, prestador.tipo, row.cod_obr)
        # Igual con `nomenclador_id`: el mismo código puede resolver a una fila distinta
        # de `nm_nomenclador` según la OS (propia de esa OS vs. compartida del Colegio).
        if "cod_nomenclador" in data or "cod_obra_social" in data:
            nomenclador = await service_nm.resolver_nomenclador(
                db, row.cod_nom, _cod_obra_to_int(row.cod_obr)
            )
            row.nomenclador_id = nomenclador.id if nomenclador else None

        # Recalcular importe con el estado resultante
        tipo_calculo = row.manual or "A"
        fecha = fecha_para_precio(row.fecha_practica)

        # Inputs de precio que disparan recotizar. Clave para NO re-factorizar (doble
        # descuento) cuando solo se edita cantidad/sesión/fecha: los montos ya están factorizados.
        # cod_medico/cod_medico_ejecutor entran porque cambiar el payee o el ejecutor cambia
        # la especialidad que cotiza → puede cambiar el precio. cod_obra_social entra porque
        # el precio vigente (`nm_historial_precio_codigo`) es scoped por OS: dejar los montos
        # de la OS anterior sería facturarle a la nueva la tarifa que no le corresponde.
        # `periodo` NO dispara recotizar: no participa del lookup de precio (que usa
        # `fecha_practica`, independiente del período contable).
        pricing_keys = {"honorarios", "gastos", "ayudante", "porcentaje", "via",
                        "cod_nomenclador", "tipo_calculo", "cod_medico", "cod_medico_ejecutor",
                        "cod_obra_social"}
        if pricing_keys & data.keys():
            # Markers: qué conceptos están en > 0 tras aplicar el PATCH (rol implícito).
            hi = row.honorarios or Decimal("0")
            gi = row.gastos or Decimal("0")
            ai = row.ayudante or Decimal("0")
            if tipo_calculo == "A" and row.sin_valorizar and not ("honorarios" in data or "gastos" in data or "ayudante" in data):
                # Cargada sin precio: los montos están en 0, los conceptos los dice la marca.
                hi, gi, ai = (Decimal("1") if c in row.sin_valorizar else Decimal("0") for c in "HGA")
            if rol_efectivo == ROL_AYUDANTE and hi <= 0 and gi <= 0 and ai <= 0:
                # Ayudante con la ayudantía en $0: sigue cotizando el concepto ayudante.
                ai = Decimal("1")
            if tipo_calculo == "A":
                via = row.via or service_vias.VIA_TRADICIONAL
                if ai > 0 and not es_pediatra:
                    # Ayudante de un equipo: cotiza con el médico de cabecera.
                    medico_precio = await medico_de_la_cabeza(
                        db, row.grupo_equipo_id, prestacion_id,
                    ) or medico_precio
                precio = await resolver_precio(db, row.cod_obr, medico_precio, row.cod_nom, fecha, via=via)
                if not precio.admitido:
                    raise HTTPException(422, precio.motivo)
                n_ayud, lugar = (1, 0)
                if ai > 0 and not es_pediatra:
                    # La ayudantía del código se reparte entre los ayudantes del equipo.
                    n_ayud, lugar = await lugar_en_reparto(db, row.grupo_equipo_id, prestacion_id)
                if precio.sin_precio:
                    row.sin_valorizar = row.sin_valorizar or conceptos_sin_precio(
                        SimpleNamespace(rol=rol_efectivo, honorarios=hi, gastos=gi, ayudante=ai)
                    )
                    hb = gb = ab = Decimal("0")
                elif precio.por_presupuesto:
                    hb, gb, ab = hi, gi, ai
                else:
                    hb = precio.honorarios if hi > 0 else Decimal("0")
                    gb = precio.gastos if gi > 0 else Decimal("0")
                    ab = reparto_ayudante(precio.ayudante, n_ayud)[lugar] if ai > 0 else Decimal("0")
                if not precio.sin_precio:
                    row.sin_valorizar = None
                row.calculo_snapshot = anotar_reparto(precio.snapshot, n_ayud) if ai > 0 else precio.snapshot
                # El código/OS que cotiza pudo haber cambiado — el coseguro viejo era del
                # código/OS anterior. Si el operador no lo tocó en este mismo PATCH, se
                # refresca con el sugerido del nuevo código; si lo tocó, ya quedó aplicado
                # arriba (mapeo `simples`) y no se pisa. El pediatra nunca lo recibe: su
                # código puede traer coseguro propio, pero lo cubre el cirujano.
                if "coseguro" not in data and not es_pediatra:
                    row.coseguro = precio.coseguro
            else:  # manual
                hb, gb, ab = hi, gi, ai
                row.calculo_snapshot = None
                row.sin_valorizar = None
            h, g, a = _aplicar_porcentaje(hb, gb, ab, row.porc or 100)
            row.honorarios, row.gastos, row.ayudante = h, g, a
            row.tpo_funcion = tpo_funcion_de(h, g, a, rol_efectivo, row.sin_valorizar)

        # Invariante del rol: la fila del pediatra nunca lleva coseguro (el acto es uno
        # solo y lo cobra el cirujano) — independiente de qué disparó este PATCH.
        if es_pediatra:
            row.coseguro = Decimal("0")

        h_final = row.honorarios or Decimal("0")
        g_final = row.gastos or Decimal("0")
        a_final = row.ayudante or Decimal("0")
        # Un integrante del equipo lleva siempre el tipo de su cabeza. Fuera de un equipo, la
        # fila que factura sólo el ayudante es Honorarios individuales; si el PATCH cambió los
        # montos y ya no lo es, vuelve a la categoría que le corresponde.
        tipo_cabeza = await _tipo_de_la_cabeza(db, row)
        if tipo_cabeza:
            row.tipo = tipo_cabeza
        elif es_solo_ayudante(h_final, g_final, a_final, row.sin_valorizar):
            row.tipo = CATEGORIA_HONORARIOS_INDIVIDUALES
        elif pricing_keys & data.keys():
            row.tipo = await derivar_tipo(db, row.cod_nom, prestador.tipo, row.cod_obr)
        # Si cambió el tipo de la cabeza (p. ej. pasó a Sanatorio), el equipo la sigue.
        if row.grupo_equipo_id == row.id_detalle_prestaciones and row.tipo != tipo_antes:
            integrantes = (await db.execute(
                select(DetalleFacturacionCMC).where(
                    DetalleFacturacionCMC.grupo_equipo_id == row.id_detalle_prestaciones,
                    DetalleFacturacionCMC.id_detalle_prestaciones != row.id_detalle_prestaciones,
                    DetalleFacturacionCMC.estado.notin_(FUERA_DE_FACTURA),
                )
            )).scalars().all()
            for integrante in integrantes:
                if integrante.tipo != row.tipo:
                    eventos_integrantes.append(historial.evento(
                        integrante, historial.EDITADA,
                        cambios={"tipo": [integrante.tipo, row.tipo]},
                        contexto=historial.contexto_de(integrante, arrastrada_por=row.id_detalle_prestaciones),
                    ))
                integrante.tipo = row.tipo
        coseguro_final = row.coseguro or Decimal("0")
        if coseguro_final > h_final + g_final + a_final:
            raise HTTPException(422, "El coseguro no puede superar el valor de la prestación")

        # importe_total siempre se recalcula con los montos y cantidad/sesión. (0 permitido.)
        row.importe_total = calcular_importe_total(
            h_final, g_final, a_final, row.cantidad or 1, row.sesion or 1,
            coseguro=coseguro_final,
        )

        # Sin tope de ayudantes: el máximo del Valor es solo referencia, no se valida (ver
        # nota en `_insertar_prestaciones`).

        # Si esta fila es (o dejó de ser) un ayudante, o cambió de equipo, la ayudantía se
        # vuelve a repartir entre los ayudantes abiertos del equipo nuevo y del anterior.
        if (era_ayudante or es_fila_ayudante(row)) and (
            ((pricing_keys | {"grupo_equipo_id"}) & data.keys())
        ):
            await db.flush()
            for grupo in {grupo_previo, row.grupo_equipo_id} - {None}:
                await rebalancear_ayudantes(db, grupo)

        if cambia_ubicacion:
            # Mantener el invariante cabecera ⟺ prestaciones abiertas: crear la del
            # destino y eliminar la del origen si quedó vacía. flush() primero para que
            # el conteo de `_cleanup_factura_si_vacia` (SELECT crudo, no ve la sesión ORM
            # sin flushear) ya no cuente esta fila en la cabecera anterior.
            await db.flush()
            await _ensure_factura_abierta(db, row.cod_obr, row.periodo, row.usuario)
            await _cleanup_factura_si_vacia(db, cod_obra_anterior, periodo_anterior)

        # Un PATCH que no cambió nada (el front reenvía el formulario entero) no deja evento.
        cambios = historial.diferencias(foto_antes, historial.foto(row))
        eventos = [historial.evento(row, historial.EDITADA, cambios=cambios)] if cambios else []
        await historial.registrar(db, eventos + eventos_integrantes)

        await db.commit()
        await db.refresh(row)
        # No es columna del ORM: se completa acá para que la respuesta del PATCH ya
        # traiga el badge actualizado (mismo helper que usan obtener_prestacion y
        # listar_prestaciones) — antes quedaba None en TODA respuesta de PATCH, no sólo
        # en la del pediatra, y un consumidor que confiara en este response para
        # refrescar el badge sin recargar se quedaba con el valor viejo o vacío.
        row.tipo_prestador = _tipo_prestador_de(row)
        return row
    except Exception:
        await db.rollback()
        raise


# ── Auditoría (checkbox "revisado") ──────────────────────────────────────────
async def marcar_revisado(
    db: AsyncSession, marcados: list[int], desmarcados: list[int]
) -> list[DetalleFacturacionCMC]:
    """Actualiza en bloque el checkbox de auditoría.

    Se verifica toda la lista antes de modificar filas para que un ID inexistente
    no produzca una actualización parcial. La auditoría admite prestaciones en
    cualquier estado o fase de la cabecera.
    """
    ids = [*marcados, *desmarcados]
    rows = list((await db.execute(
        select(DetalleFacturacionCMC).where(
            DetalleFacturacionCMC.id_detalle_prestaciones.in_(ids)
        )
    )).scalars().all())
    rows_por_id = {row.id_detalle_prestaciones: row for row in rows}
    faltantes = [prestacion_id for prestacion_id in ids if prestacion_id not in rows_por_id]
    if faltantes:
        raise HTTPException(404, {"mensaje": "Prestación no encontrada", "ids": faltantes})
    if any(row.estado == FACTURA_ESTADO_ARCHIVADA for row in rows):
        raise HTTPException(409, "Las prestaciones de una factura archivada no se pueden auditar.")

    # Auditar (o desauditar) la cabecera lo hace también con todo su equipo; un integrante, sólo él.
    cabezas_marcadas = [rows_por_id[i] for i in marcados]
    cabezas_desmarcadas = [rows_por_id[i] for i in desmarcados]
    for cabezas, destino in ((cabezas_marcadas, marcados), (cabezas_desmarcadas, desmarcados)):
        for extra in await _equipo_de_cabezas(db, cabezas):
            if extra.id_detalle_prestaciones in rows_por_id:
                continue
            rows_por_id[extra.id_detalle_prestaciones] = extra
            rows.append(extra)
            destino.append(extra.id_detalle_prestaciones)
    ids = [*marcados, *desmarcados]

    # Con documentación digital, «auditado y controlado» significa que la documentación está y
    # se revisó: una prestación que la exige no se puede auditar sin archivos.
    exigen = await documentacion.exigen_en_bloque(db, [rows_por_id[i] for i in marcados])
    con_docs = await documentacion.contar(db, list(exigen))
    sin_documentos = [i for i in marcados if i in exigen and con_docs.get(i, 0) == 0]
    if sin_documentos:
        raise HTTPException(409, {
            "mensaje": "No se pueden auditar prestaciones que exigen documentación y no la tienen",
            "ids": sin_documentos,
        })

    # Sólo deja evento lo que de verdad cambia: re-tildar una ya auditada no es una auditoría.
    eventos = [
        historial.evento(rows_por_id[i], historial.AUDITADA)
        for i in marcados if not rows_por_id[i].revisado
    ] + [
        historial.evento(rows_por_id[i], historial.DESAUDITADA)
        for i in desmarcados if rows_por_id[i].revisado
    ]
    for prestacion_id in marcados:
        rows_por_id[prestacion_id].revisado = True
    for prestacion_id in desmarcados:
        rows_por_id[prestacion_id].revisado = False
    await historial.registrar(db, eventos)

    await db.commit()
    for row in rows:
        await db.refresh(row)
    return [rows_por_id[prestacion_id] for prestacion_id in ids]


# ── Publicación hacia el médico ("recepción") ────────────────────────────────
async def publicar_periodo(
    db: AsyncSession, *, cod_obra: str, periodo: str, publicado: bool,
) -> int:
    """Publica o despublica TODAS las filas de `detalle_facturacion` de una
    OS+período (todas las versiones, cualquier estado). Único punto de
    escritura de `publicado` — ver comentario en el modelo."""
    M = DetalleFacturacionCMC
    result = await db.execute(
        update(M).where(
            M.cod_obr == cod_obra, M.periodo == periodo, M.estado != FACTURA_ESTADO_ARCHIVADA,
        ).values(publicado=publicado)
    )
    await db.commit()
    return result.rowcount or 0


async def listar_periodos_propios(db: AsyncSession, cod_medico: str) -> list[dict]:
    """Períodos donde el médico tiene al menos una prestación publicada y vigente —
    selector de "Mi recepción". Más reciente primero."""
    M = DetalleFacturacionCMC
    periodos = (await db.execute(
        select(M.periodo).where(
            M.cod_med == cod_medico, M.publicado.is_(True), M.estado.notin_(FUERA_DE_FACTURA),
        )
        .distinct().order_by(M.periodo.desc())
    )).scalars().all()
    return [{"periodo": p, "periodo_label": periodo_label(p)} for p in periodos]


# ── Soft-delete ──────────────────────────────────────────────────────────────
async def anular_prestacion(
    db: AsyncSession, prestacion_id: int, con_equipo: bool = False, *,
    motivo: Optional[str] = None, detalle: Optional[str] = None,
) -> None:
    """Elimina (estado X) una prestación desde facturación. El Colegio dice por qué:
    `motivo` es uno de `historial.MOTIVOS_ELIMINACION` (o `equipo_editado` cuando la
    carga quita un integrante al editar un equipo) y `detalle` es obligatorio con
    «otro». Cada fila eliminada, la arrastrada con el equipo incluida, deja su evento."""
    motivo, detalle = historial.validar_motivo_eliminacion(motivo, detalle)
    row = await db.get(DetalleFacturacionCMC, prestacion_id)
    if row is None:
        raise HTTPException(404, "Prestación no encontrada")
    if row.estado != "A":
        raise HTTPException(409, "Prestación cerrada/liquidada, no se puede anular")
    # Mismo criterio que editar_prestacion: anular no depende de la fase médico,
    # solo de que el Colegio no haya cerrado el período — ver `_gate_edicion`.
    _gate_edicion(await _get_factura(db, row.cod_obr, row.periodo))
    cod_obra, periodo = row.cod_obr, row.periodo
    row.estado = "X"
    eventos = [historial.evento(
        row, historial.ELIMINADA, estado_antes="A", estado_despues="X",
        motivo_codigo=motivo, motivo_texto=detalle,
    )]
    # Con `con_equipo`, anular a la cabecera (el médico) se lleva a todo su equipo; anular a
    # un integrante (ayudante, pediatra…) anula solo esa fila y el resto queda como estaba.
    if con_equipo and (row.grupo_equipo_id is None or row.grupo_equipo_id == prestacion_id):
        integrantes = (await db.execute(
            select(DetalleFacturacionCMC).where(
                DetalleFacturacionCMC.grupo_equipo_id == prestacion_id,
                DetalleFacturacionCMC.id_detalle_prestaciones != prestacion_id,
                DetalleFacturacionCMC.estado == "A",
            )
        )).scalars().all()
        for integrante in integrantes:
            integrante.estado = "X"
            eventos.append(historial.evento(
                integrante, historial.ELIMINADA, estado_antes="A", estado_despues="X",
                motivo_codigo=motivo, motivo_texto=detalle,
                contexto=historial.contexto_de(integrante, arrastrada_por=prestacion_id),
            ))
    await historial.registrar(db, eventos)
    await db.flush()
    # Se quitó un ayudante (no la cabecera): los que quedan abiertos se reparten el total.
    if row.grupo_equipo_id not in (None, prestacion_id) and es_fila_ayudante(row):
        await rebalancear_ayudantes(db, row.grupo_equipo_id)
    # Si era la última prestación abierta del período, se elimina la cabecera abierta.
    await _cleanup_factura_si_vacia(db, cod_obra, periodo)
    await db.commit()


# ── Movimiento de período ────────────────────────────────────────────────────
async def _periodo_cerrado(db: AsyncSession, cod_obra: str, periodo: str) -> bool:
    """True si la **última** versión de la factura del par (cod_obr, periodo) está cerrada.
    Con complementos, la v1 cerrada no basta: lo que gatea la carga/cierre y decide si hay
    que abrir un complemento es el estado de la versión más nueva. Sin cabecera → False."""
    cabecera = await _get_factura(db, cod_obra, periodo)
    return cabecera is not None and cabecera.estado in FACTURA_ESTADOS_CERRADOS


# ── Cabecera de facturación abierta (invariante: existe ⟺ hay ≥1 prestación 'A') ──
async def autorizacion_existente(
    db: AsyncSession, cod_obra: str, autorizacion: str, excluir_id: Optional[int] = None,
) -> list[AutorizacionExistente]:
    """Períodos de la O.S. donde ya se cargó ese Nº de autorización (coincidencia
    exacta, sin anuladas), del más nuevo al más viejo. Lo usa la carga para avisar
    —no bloquea— antes de guardar. `excluir_id`: la prestación que se está editando."""
    aut = (autorizacion or "").strip()
    if not aut:
        return []
    M, F = DetalleFacturacionCMC, FacturacionCMC
    stmt = (
        select(M.periodo, M.version, func.count(), F.estado)
        .outerjoin(F, and_(
            F.cod_obr == M.cod_obr, F.periodo == M.periodo, F.version == M.version,
            F.estado != FACTURA_ESTADO_ARCHIVADA,
        ))
        .where(M.cod_obr == cod_obra, M.autorizacion == aut, M.estado.notin_(FUERA_DE_FACTURA))
        .group_by(M.periodo, M.version, F.estado)
        .order_by(M.periodo.desc(), M.version.desc())
    )
    if excluir_id is not None:
        stmt = stmt.where(M.id_detalle_prestaciones != excluir_id)
    return [
        AutorizacionExistente(periodo=p, version=v or 1, cantidad=n, estado_factura=e)
        for p, v, n, e in (await db.execute(stmt)).all()
    ]


async def _get_factura(
    db: AsyncSession, cod_obra: str, periodo: str
) -> Optional[FacturacionCMC]:
    """Cabecera de la **última** versión del par (cod_obr, periodo). Un período puede
    tener varias versiones (original + complementos); todos los gates/cierre operan sobre
    la de mayor `version`, que es la única que puede estar abierta. Las archivadas no
    cuentan: para cargar, cerrar o complementar es como si no existieran."""
    stmt = select(FacturacionCMC).where(
        FacturacionCMC.cod_obr == cod_obra, FacturacionCMC.periodo == periodo,
        FacturacionCMC.estado != FACTURA_ESTADO_ARCHIVADA,
    ).order_by(FacturacionCMC.version.desc()).limit(1)
    return (await db.execute(stmt)).scalars().first()


async def _estado_doctor_inicial(db: AsyncSession, cod_obra: str, periodo: str) -> str:
    """Fase médico de una cabecera nueva, DERIVADA del puntero de médicos (no de quién
    la crea): 'A' si el período es >= al que los médicos están cargando (van a llegar
    ahí ahora o cuando avance el puntero); 'C' si el puntero ya lo dejó atrás. Que una
    cabecera esté en 'A' no significa que el médico cargue ahí: el médico carga SOLO
    donde apunta `periodo_medico_actual`. Sin puntero configurado → 'C'."""
    try:
        actual = await get_periodo_medico(db, cod_obra)
    except HTTPException:
        return DOCTOR_CERRADA
    return DOCTOR_ABIERTA if periodo >= actual else DOCTOR_CERRADA


async def _ensure_factura_abierta(
    db: AsyncSession, cod_obra: str, periodo: str, usuario: str,
) -> FacturacionCMC:
    """Garantiza una cabecera `facturacion` para la OS+período. Si no existe ninguna,
    la crea abierta en versión 1 (fase colegio 'A'; fase médico derivada del puntero — ver
    `_estado_doctor_inicial`). No pisa una cabecera existente. Nunca crea versiones > 1:
    los complementos se crean sólo vía `abrir_complemento`."""
    existente = await _get_factura(db, cod_obra, periodo)
    if existente is not None:
        return existente
    hoy = datetime.date.today()
    estado_doctor = await _estado_doctor_inicial(db, cod_obra, periodo)
    # Varias columnas son NOT NULL sin default: se completan con valores neutros
    # (la cabecera del Colegio no usa numeración AFIP).
    cabecera = FacturacionCMC(
        id_cliente=0,
        tipo_factura="", nro_factura="",
        tipo_factura_2="", nro_factura_2="",
        tipo_factura_3="", nro_factura_3="",
        cod_obr=cod_obra,
        periodo=periodo,
        fecha=hoy,
        fecha_envio=hoy,
        fecha_recep=hoy,
        importe=Decimal("0"),
        afip="N",
        estado=FACTURA_ESTADO_ABIERTA,
        estado_doctor=estado_doctor,
        usuario=usuario,
        version=1,
        creado_por=usuario,
        creado_en=datetime.datetime.utcnow(),
    )
    db.add(cabecera)
    await db.flush()
    return cabecera


def _gate_carga(cabecera: Optional[FacturacionCMC], actor: str) -> None:
    """Valida que la fase correspondiente al actor esté abierta antes de cargar.
    `cabecera=None` (aún no existe) se permite: se creará abierta."""
    if cabecera is None:
        return
    if cabecera.estado in FACTURA_ESTADOS_CERRADOS:
        raise HTTPException(409, "El período está cerrado por el colegio")
    if actor == ORIGEN_MEDICO and cabecera.estado_doctor == DOCTOR_CERRADA:
        raise HTTPException(409, "El período está cerrado para carga de médicos")


def _gate_edicion(cabecera: Optional[FacturacionCMC]) -> None:
    """Valida que se pueda editar una prestación YA cargada en esta cabecera.

    A propósito NO mira `estado_doctor`: la fase médico gatea si el MÉDICO puede
    seguir mandando prestaciones nuevas (`_gate_carga`), no si una fila ya
    cargada se puede corregir. Que el médico haya cerrado su ventana de carga no
    puede dejar una prestación (suya o del Colegio) fuera de edición — el Colegio
    tiene que poder seguir ajustándola mientras SU fase siga abierta. Lo único
    que cierra la edición de verdad es que el Colegio cierre el período."""
    if cabecera is None:
        return
    if cabecera.estado in FACTURA_ESTADOS_CERRADOS:
        raise HTTPException(409, "El período está cerrado por el colegio")


async def _cleanup_factura_si_vacia(
    db: AsyncSession, cod_obra: str, periodo: str
) -> None:
    """Elimina la cabecera **abierta** de la última versión si ya no quedan prestaciones
    abiertas ('A') en esa versión del par (cod_obr, periodo). Nunca toca una cerrada."""
    cabecera = await _get_factura(db, cod_obra, periodo)
    if cabecera is None or cabecera.estado != FACTURA_ESTADO_ABIERTA:
        return
    restantes = (await db.execute(
        select(func.count()).select_from(DetalleFacturacionCMC).where(
            DetalleFacturacionCMC.cod_obr == cod_obra,
            DetalleFacturacionCMC.periodo == periodo,
            DetalleFacturacionCMC.version == cabecera.version,
            DetalleFacturacionCMC.estado == "A",
        )
    )).scalar_one()
    if restantes:
        return
    await db.delete(cabecera)


async def _equipo_de_cabezas(
    db: AsyncSession, rows: list[DetalleFacturacionCMC], *, solo_abiertas: bool = False,
) -> list[DetalleFacturacionCMC]:
    """Integrantes (ayudante / pediatra / gastos) de las cabeceras de `rows` que NO están en `rows`.

    Una acción sobre la cabecera del equipo arrastra a todo su equipo; sobre un integrante, no:
    sólo se expande una fila que es cabeza (`grupo_equipo_id` nulo o igual a su propio id). Los
    integrantes se buscan por `grupo_equipo_id` dentro de la misma OS y período; las anuladas
    no acompañan. Un equipo sin `grupo_equipo_id` (carga vieja) no se reconstruye acá."""
    M = DetalleFacturacionCMC
    cabezas = [
        r.id_detalle_prestaciones for r in rows
        if r.grupo_equipo_id is None or r.grupo_equipo_id == r.id_detalle_prestaciones
    ]
    if not cabezas:
        return []
    ya = {r.id_detalle_prestaciones for r in rows}
    cond = [
        M.grupo_equipo_id.in_(cabezas),
        M.id_detalle_prestaciones.notin_(ya),
        M.estado.notin_(FUERA_DE_FACTURA),
        tuple_(M.cod_obr, M.periodo).in_({(r.cod_obr, r.periodo) for r in rows}),
    ]
    if solo_abiertas:
        cond.append(M.estado == "A")
    return list((await db.execute(select(M).where(*cond))).scalars().all())


async def mover_prestaciones_periodo(
    db: AsyncSession, payload: MoverPeriodoPayload
) -> MoverPeriodoResponse:
    delta = 1 if payload.direccion == "siguiente" else -1
    periodo_destino = _shift_periodo(payload.periodo_origen, delta)

    if await _periodo_cerrado(db, payload.cod_obra, payload.periodo_origen):
        raise HTTPException(409, "El período origen está cerrado, no se pueden mover prestaciones")
    if await _periodo_cerrado(db, payload.cod_obra, periodo_destino):
        raise HTTPException(409, "El período destino ya tiene factura cerrada")

    M = DetalleFacturacionCMC
    stmt = select(M).where(
        M.cod_obr == payload.cod_obra,
        M.periodo == payload.periodo_origen,
        M.id_detalle_prestaciones.in_(payload.ids),
        M.estado == "A",
    )
    rows = list((await db.execute(stmt)).scalars().all())

    encontrados = {r.id_detalle_prestaciones for r in rows}
    faltantes = [i for i in payload.ids if i not in encontrados]
    if faltantes:
        raise HTTPException(
            422,
            {"mensaje": "Algunas prestaciones no existen o no están en estado 'A' (abierto)",
             "faltantes": faltantes},
        )
    # Mover la cabecera mueve a todo su equipo; mover un integrante, sólo a él.
    rows += await _equipo_de_cabezas(db, rows, solo_abiertas=True)

    # Las marcadas (auditadas) se quedan en su período: solo se mueven las no marcadas.
    marcadas = [r.id_detalle_prestaciones for r in rows if r.revisado]
    if marcadas:
        raise HTTPException(
            409,
            {"mensaje": "Hay prestaciones marcadas: desmarcalas para moverlas de período",
             "marcadas": marcadas},
        )

    # La versión es propia de cada período: al mover, las filas se reetiquetan con la
    # versión abierta del destino (la de su cabecera actual, o 1 si aún no tiene). Sin
    # esto, una fila de un complemento (version=2) caería en el destino con una versión
    # que no matchea su cabecera y quedaría fuera del cierre/detalle de ese período.
    cabecera_destino = await _get_factura(db, payload.cod_obra, periodo_destino)
    version_destino = cabecera_destino.version if cabecera_destino is not None else 1
    eventos = []
    for r in rows:
        cambios = {"periodo": [r.periodo, periodo_destino]}
        if r.version != version_destino:
            cambios["version"] = [r.version, version_destino]
        r.periodo = periodo_destino
        r.version = version_destino
        eventos.append(historial.evento(r, historial.MOVIDA_PERIODO, cambios=cambios))
    await historial.registrar(db, eventos)
    await db.flush()

    # Mantener el invariante cabecera ⟺ prestaciones abiertas: crear la del destino
    # y eliminar la del origen si quedó vacío.
    await _ensure_factura_abierta(db, payload.cod_obra, periodo_destino, rows[0].usuario)
    await _cleanup_factura_si_vacia(db, payload.cod_obra, payload.periodo_origen)

    await db.commit()
    return MoverPeriodoResponse(
        ids_movidos=[r.id_detalle_prestaciones for r in rows],
        periodo_destino=periodo_destino,
    )


# ── Cierre de período (A → C) ────────────────────────────────────────────────
async def preview_cierre(db: AsyncSession, cod_obra: str, periodo: str) -> dict:
    """Totales de las prestaciones abiertas ('A') de la última versión de la OS+período,
    sin cerrar."""
    M = DetalleFacturacionCMC
    cabecera = await _get_factura(db, cod_obra, periodo)
    version_actual = cabecera.version if cabecera is not None else 1
    cantidad, total, sin_valorizar = (await db.execute(
        select(
            func.count(), func.coalesce(func.sum(M.importe_total), 0),
            func.count(M.sin_valorizar),
        ).where(
            M.cod_obr == cod_obra, M.periodo == periodo,
            M.version == version_actual, M.estado == "A",
        )
    )).one()
    # Obra social con documentación digital: no se cierra con prestaciones sin auditar.
    doc_digital = await documentacion.obra_social_con_documentacion(db, cod_obra)
    sin_auditar = 0
    if doc_digital:
        sin_auditar = int((await db.execute(
            select(func.count()).where(
                M.cod_obr == cod_obra, M.periodo == periodo, M.version == version_actual,
                M.estado == "A", M.revisado.is_(False),
            )
        )).scalar() or 0)
    return {
        "cod_obra": cod_obra,
        "periodo": periodo,
        "cantidad": int(cantidad or 0),
        "importe_total": Decimal(str(total or 0)),  # str() evita ruido float→Decimal
        "cerrado": await _periodo_cerrado(db, cod_obra, periodo),
        # Cargadas en $0 por falta de precio (ver revalorizar.py): el cierre avisa.
        "sin_valorizar": int(sin_valorizar or 0),
        "documentacion_digital": doc_digital,
        "sin_auditar": sin_auditar,
    }


async def cerrar_periodo(
    db: AsyncSession, cod_obra: str, periodo: str, usuario: str,
    archivo: Optional[UploadFile] = None, nro_factura: Optional[str] = None,
    tipo_factura: Optional[str] = None,
) -> dict:
    """Cierra un período: crea la cabecera en `facturacion` (estado 'C') y pasa las
    prestaciones de la OS+período de 'A' → 'C'. A partir de acá liquidación las toma
    (`build_detalles_from_cmc` lee estado 'C') y dejan de ser editables. Si viene
    `archivo`, se guarda como comprobante de la factura (`documento_url`). Si viene
    `nro_factura`, se persiste tal cual (texto libre, ej. "00031-00009999") —
    antes de este fix el endpoint no lo aceptaba y quedaba siempre en `""`. Lo mismo
    con `tipo_factura` ("A"/"B"/"C"): el front lo mandaba pero se descartaba, y el
    encabezado del detalle quedaba en "-"."""
    if await _periodo_cerrado(db, cod_obra, periodo):
        raise HTTPException(409, "El período ya tiene factura cerrada para esta obra social")

    # Reutiliza la cabecera abierta (última versión: v1 original o un complemento) creada
    # al cargar prestaciones; la sella en 'C'. Si por algún motivo no existe (datos previos
    # a la creación eager), la crea en v1.
    cabecera = await _get_factura(db, cod_obra, periodo)
    version_actual = cabecera.version if cabecera is not None else 1

    M = DetalleFacturacionCMC
    rows = list((await db.execute(
        select(M).where(
            M.cod_obr == cod_obra, M.periodo == periodo,
            M.version == version_actual, M.estado == "A",
        )
    )).scalars().all())
    if not rows:
        raise HTTPException(422, "No hay prestaciones abiertas para cerrar en esta OS+período")

    # Obra social con documentación digital: no se cierra con prestaciones sin auditar (la
    # auditoría exige además que tengan sus documentos, si el código los pide).
    if await documentacion.obra_social_con_documentacion(db, cod_obra):
        sin_auditar = [r.id_detalle_prestaciones for r in rows if not r.revisado]
        if sin_auditar:
            raise HTTPException(409, {
                "mensaje": (
                    f"No se puede cerrar la factura: hay {len(sin_auditar)} "
                    f"prestaci{'ón' if len(sin_auditar) == 1 else 'ones'} sin auditar."
                ),
                "tipo": "sin_auditar",
                "cantidad": len(sin_auditar),
                "ids": sin_auditar[:50],
            })

    # importe_total puede volver como float en filas legacy → coercionar a Decimal
    total = sum((Decimal(str(r.importe_total or 0)) for r in rows), Decimal("0"))
    hoy = datetime.date.today()
    if cabecera is None:
        # `facturacion` (co-propiedad CMC) tiene varias columnas NOT NULL sin default:
        # se completan con valores neutros (la cabecera del Colegio no usa numeración AFIP).
        cabecera = FacturacionCMC(
            id_cliente=0,
            tipo_factura="", nro_factura="",
            tipo_factura_2="", nro_factura_2="",
            tipo_factura_3="", nro_factura_3="",
            cod_obr=cod_obra,
            periodo=periodo,
            version=version_actual,
            creado_por=usuario,
            creado_en=datetime.datetime.utcnow(),
        )
        db.add(cabecera)
        await db.flush()  # asigna id_prestaciones — se necesita para la carpeta del archivo
    cabecera.fecha = hoy
    cabecera.fecha_envio = hoy
    cabecera.fecha_recep = hoy
    cabecera.importe = total
    cabecera.afip = "N"
    cabecera.estado = FACTURA_ESTADO_CERRADA
    # Al cerrar el colegio, la fase médico ya no puede quedar abierta.
    cabecera.estado_doctor = DOCTOR_CERRADA
    cabecera.usuario = usuario
    if nro_factura is not None:
        cabecera.nro_factura = nro_factura.strip()
    if tipo_factura is not None:
        cabecera.tipo_factura = tipo_factura.strip().upper()
    for r in rows:
        r.estado = "C"

    documento_url = await _guardar_documento_factura(cabecera.id_prestaciones, archivo)
    if documento_url:
        cabecera.documento_url = documento_url

    await historial.registrar(db, [
        historial.evento(
            r, historial.PERIODO_CERRADO, estado_antes="A", estado_despues="C",
            contexto=historial.contexto_de(
                r, factura_id=cabecera.id_prestaciones,
                nro_factura=cabecera.nro_factura or None, tipo_factura=cabecera.tipo_factura or None,
            ),
        )
        for r in rows
    ])

    try:
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    await db.refresh(cabecera)
    return {
        "id_factura": cabecera.id_prestaciones,
        "cod_obra": cod_obra,
        "periodo": periodo,
        "cantidad": len(rows),
        "importe_total": total,
        "documento_url": url_archivo(cabecera.documento_url),
        "nro_factura": cabecera.nro_factura,
        "tipo_factura": cabecera.tipo_factura,
    }


async def abrir_complemento(
    db: AsyncSession, cod_obra: str, periodo: str, usuario: str,
) -> FacturacionCMC:
    """Abre una factura complementaria (nueva versión) para un período+OS ya cerrado.

    Caso de uso: tras cerrar y enviar el período a la obra social, llegan por excepción
    prestaciones rezagadas que hay que reenviar aparte (la nota de crédito es externa al
    sistema). Reglas:
    - Debe existir una factura previa para el par (si no, no hay nada que complementar → 404).
    - La última versión debe estar **cerrada**: si hay una abierta se carga en esa, no se
      abre un complemento (409). Invariante: una sola versión abierta a la vez.

    El complemento nace en fase colegio abierta ('A') y fase médico cerrada ('C') → sólo el
    Colegio carga en él (`_gate_carga` corta al actor médico).
    """
    cabecera = await _get_factura(db, cod_obra, periodo)
    if cabecera is None:
        raise HTTPException(404, "No hay factura previa para este período y obra social")
    if cabecera.estado not in FACTURA_ESTADOS_CERRADOS:
        raise HTTPException(
            409,
            "Ya hay una factura abierta para este período: cargá ahí en lugar de abrir un complemento",
        )

    hoy = datetime.date.today()
    # Mismos valores neutros que `_ensure_factura_abierta` (la cabecera del Colegio no usa
    # numeración AFIP), pero fase médico cerrada: el complemento es carga exclusiva del Colegio.
    nueva = FacturacionCMC(
        id_cliente=0,
        tipo_factura="", nro_factura="",
        tipo_factura_2="", nro_factura_2="",
        tipo_factura_3="", nro_factura_3="",
        cod_obr=cod_obra,
        periodo=periodo,
        fecha=hoy,
        fecha_envio=hoy,
        fecha_recep=hoy,
        importe=Decimal("0"),
        afip="N",
        estado=FACTURA_ESTADO_ABIERTA,
        estado_doctor=DOCTOR_CERRADA,
        usuario=usuario,
        version=cabecera.version + 1,
        creado_por=usuario,
        creado_en=datetime.datetime.utcnow(),
    )
    db.add(nueva)
    await db.commit()
    await db.refresh(nueva)
    return nueva


# ── Punteros de período médico: fijar y listar (N punteros, 1 por OS) ────────
async def set_periodo_medico(
    db: AsyncSession, periodo: str, usuario: str, cod_obra: Optional[str] = None
) -> dict:
    """Fija (crea o actualiza) un puntero de carga de médicos: el global si `cod_obra`
    es None, o el de esa OS. Hay N punteros posibles, uno por OS + el global de
    respaldo, para soportar cadencias distintas (ej. 151 mes completo cierra el 30 vs
    el resto 20-20 cierra el 20). NO avanza ni cierra fases: solo define en qué período
    cargan los médicos de ese alcance."""
    _periodo_to_date(periodo)  # valida formato YYYYMM (lanza 422 si es inválido)
    nro = _cod_obra_to_int(cod_obra) if cod_obra is not None else None
    cond = (
        PeriodoMedicoActual.obra_social_id == nro if nro is not None
        else PeriodoMedicoActual.obra_social_id.is_(None)
    )
    row = (await db.execute(
        select(PeriodoMedicoActual).where(cond)
    )).scalar_one_or_none()
    if row is None:
        row = PeriodoMedicoActual(obra_social_id=nro, periodo=periodo)
        db.add(row)
    else:
        row.periodo = periodo
        row.updated_at = datetime.datetime.utcnow()
    await db.commit()
    return {"alcance": cod_obra or "global", "periodo": periodo}


async def listar_periodos_medico(db: AsyncSession) -> list[dict]:
    """Todos los punteros de carga de médicos (global + los de cada OS)."""
    P, O = PeriodoMedicoActual, ObrasSociales
    stmt = (
        select(P, O.OBRA_SOCIAL)
        .outerjoin(O, O.NRO_OBRASOCIAL == P.obra_social_id)
        .order_by(P.obra_social_id.is_(None).desc(), P.obra_social_id)
    )
    rows = (await db.execute(stmt)).all()
    return [
        {
            "obra_social_id": p.obra_social_id,
            "obra_social": nombre,
            "es_global": p.obra_social_id is None,
            "periodo": p.periodo,
            "periodo_label": periodo_label(p.periodo),
            "updated_at": p.updated_at,
        }
        for p, nombre in rows
    ]


# ── Fase médico: cierre y avance del período ─────────────────────────────────
async def cerrar_doctor(
    db: AsyncSession, cod_obra: str, periodo: str, usuario: str
) -> dict:
    """Cierra la fase médico de una OS+período (`estado_doctor` A→C) y, si ese período
    era donde el puntero tenía cargando a los médicos de la OS, avanza el puntero
    (override) al mes siguiente — así el médico pasa a cargar automáticamente en el
    período siguiente y nunca queda sin período de carga."""
    cabecera = await _get_factura(db, cod_obra, periodo)
    if cabecera is None:
        raise HTTPException(422, "No hay facturación abierta para esta OS+período")
    if cabecera.estado_doctor != DOCTOR_ABIERTA:
        raise HTTPException(409, "El período ya está cerrado para carga de médicos")
    cabecera.estado_doctor = DOCTOR_CERRADA
    cabecera.usuario = usuario

    # Si el puntero de la OS apuntaba a este período, avanzarlo al siguiente.
    periodo_medico_nuevo: Optional[str] = None
    try:
        actual = await get_periodo_medico(db, cod_obra)
    except HTTPException:
        actual = None
    if actual == periodo:
        nro = _cod_obra_to_int(cod_obra)
        nuevo = _shift_periodo(periodo, 1)
        override = (await db.execute(
            select(PeriodoMedicoActual).where(PeriodoMedicoActual.obra_social_id == nro)
        )).scalar_one_or_none()
        if override is None:
            db.add(PeriodoMedicoActual(obra_social_id=nro, periodo=nuevo))
        else:
            override.periodo = nuevo
            override.updated_at = datetime.datetime.utcnow()
        periodo_medico_nuevo = nuevo

    await db.commit()
    return {
        "cod_obra": cod_obra,
        "periodo": periodo,
        "estado_doctor": DOCTOR_CERRADA,
        "periodo_medico_nuevo": periodo_medico_nuevo,
    }


async def avanzar_periodo_medico(
    db: AsyncSession, usuario: str, cod_obra: Optional[str] = None
) -> dict:
    """Avanza el período abierto para médicos un mes. Si `cod_obra` es None avanza el
    global; si se pasa, crea/actualiza el override de esa OS. Cierra la fase médico
    (`estado_doctor` A→C) de todas las cabeceras que el puntero deja atrás
    (período <= saliente) en el alcance elegido."""
    if cod_obra is not None:
        nro = _cod_obra_to_int(cod_obra)
        row = (await db.execute(
            select(PeriodoMedicoActual).where(PeriodoMedicoActual.obra_social_id == nro)
        )).scalar_one_or_none()
        if row is None:
            actual = await get_periodo_medico(db, cod_obra)  # hereda del global
            row = PeriodoMedicoActual(obra_social_id=nro, periodo=actual)
            db.add(row)
    else:
        row = (await db.execute(
            select(PeriodoMedicoActual).where(PeriodoMedicoActual.obra_social_id.is_(None))
        )).scalar_one_or_none()
        if row is None:
            raise HTTPException(422, "No hay período de médico global configurado")

    saliente = row.periodo
    nuevo = _shift_periodo(saliente, 1)

    # Cerrar la fase médico de todo lo que queda detrás del puntero nuevo.
    cond = [
        FacturacionCMC.periodo <= saliente,
        FacturacionCMC.estado_doctor == DOCTOR_ABIERTA,
    ]
    if cod_obra is not None:
        cond.append(FacturacionCMC.cod_obr == cod_obra)
    else:
        # El avance global no toca las OS con override propio: su puntero (y por lo
        # tanto su fase médico) avanza por separado.
        overrides = (await db.execute(
            select(PeriodoMedicoActual.obra_social_id)
            .where(PeriodoMedicoActual.obra_social_id.is_not(None))
        )).scalars().all()
        if overrides:
            cond.append(FacturacionCMC.cod_obr.notin_([str(o) for o in overrides]))
    cabeceras = list((await db.execute(select(FacturacionCMC).where(*cond))).scalars().all())
    for c in cabeceras:
        c.estado_doctor = DOCTOR_CERRADA

    row.periodo = nuevo
    row.updated_at = datetime.datetime.utcnow()
    await db.commit()
    return {
        "alcance": cod_obra or "global",
        "periodo_saliente": saliente,
        "periodo_nuevo": nuevo,
        "cabeceras_cerradas": len(cabeceras),
    }


# ── Registro de facturación (auditoría administrativa) ──────────────────────
# Mismas reglas que app/modules/reportes/service.py: se agrega en SQL, nunca se
# traen filas a Python; `periodo` (o un rango desde/hasta) es obligatorio para
# no hacer full-scan; hay un tope duro de filas por consulta.
_REGISTRO_MAX_LIMIT = 200


def _a_datetime(valor) -> datetime.datetime:
    """Normaliza `date`/`datetime`/`None` a `datetime` comparable — hace falta
    para intercalar cierres (columna `fecha`, sólo fecha) con cargas (columna
    `created`, con hora) en un mismo feed ordenado."""
    if isinstance(valor, datetime.datetime):
        return valor
    if isinstance(valor, datetime.date):
        return datetime.datetime.combine(valor, datetime.time.min)
    return datetime.datetime.min


async def _nombres_por_usuario(db: AsyncSession, usuarios: Sequence[Optional[str]]) -> dict[str, str]:
    """NRO_SOCIO (como string) → NOMBRE, en una sola consulta. `usuario` no numérico
    (no debería existir, pero por las dudas) se ignora en vez de romper."""
    numericos = {int(u) for u in usuarios if u and str(u).strip().isdigit()}
    if not numericos:
        return {}
    filas = (await db.execute(
        select(ListadoMedico.NRO_SOCIO, ListadoMedico.NOMBRE)
        .where(ListadoMedico.NRO_SOCIO.in_(numericos))
    )).all()
    return {str(nro): nombre for nro, nombre in filas}


def _requiere_periodo_o_rango(periodo: Optional[str], desde, hasta) -> None:
    if not periodo and not (desde and hasta):
        raise HTTPException(422, "Se requiere 'periodo' o un rango 'desde'/'hasta'")


async def carga_por_usuario(
    db: AsyncSession,
    *,
    cod_obra: Optional[str] = None,
    periodo: Optional[str] = None,
    desde: Optional[datetime.date] = None,
    hasta: Optional[datetime.date] = None,
    limit: int = 200,
) -> list[dict]:
    """Ranking de prestaciones cargadas por operador del Colegio. `origen_carga`
    fijo en 'colegio' — deliberadamente NO filtrable: lo que carga un médico desde
    su portal no cuenta acá. Rango de fechas sobre `created` (fecha de CARGA, no
    de práctica).

    Excluye filas con `usuario` NULL/vacío: son datos históricos importados en
    bloque del sistema legacy (antes de que existiera esta API), sin operador
    real asociado — quedarían agrupados bajo un "usuario" en blanco con un
    conteo enorme (ej. 21290 filas en un solo período), lo que arruina el
    ranking. No representan trabajo de ningún miembro del staff, así que no
    corresponde que aparezcan acá."""
    _requiere_periodo_o_rango(periodo, desde, hasta)
    D = DetalleFacturacionCMC

    cond = [
        D.origen_carga == ORIGEN_COLEGIO,
        D.estado.notin_(FUERA_DE_FACTURA),
        D.usuario.isnot(None),
        D.usuario != "",
    ]
    if periodo:
        cond.append(D.periodo == periodo)
    if cod_obra:
        cond.append(D.cod_obr == str(cod_obra))
    if desde:
        cond.append(D.created >= desde)
    if hasta:
        cond.append(D.created < hasta + datetime.timedelta(days=1))

    limit = max(1, min(int(limit or 200), _REGISTRO_MAX_LIMIT))
    filas = (await db.execute(
        select(
            D.usuario,
            func.count(D.id_detalle_prestaciones),
            func.coalesce(func.sum(D.importe_total), Decimal("0")),
        )
        .where(and_(*cond))
        .group_by(D.usuario)
        .order_by(func.count(D.id_detalle_prestaciones).desc())
        .limit(limit)
    )).all()

    nombres = await _nombres_por_usuario(db, [f[0] for f in filas])
    return [
        {
            "usuario": usuario or "",
            "nombre": nombres.get(usuario or ""),
            "cantidad_prestaciones": int(cantidad),
            "importe_total": Decimal(str(importe or 0)),
        }
        for usuario, cantidad, importe in filas
    ]


async def cierres_por_usuario(
    db: AsyncSession,
    *,
    cod_obra: Optional[str] = None,
    periodo: Optional[str] = None,
    desde: Optional[datetime.date] = None,
    hasta: Optional[datetime.date] = None,
    limit: int = 200,
) -> list[dict]:
    """Ranking de facturas cerradas por operador. `FacturacionCMC.usuario` ya
    funciona como "cerrado por" (se pisa en `cerrar_periodo`). Rango de fechas
    sobre `fecha` (fecha de cierre)."""
    _requiere_periodo_o_rango(periodo, desde, hasta)
    F = FacturacionCMC

    cond = [F.estado.in_(FACTURA_ESTADOS_CERRADOS)]
    if periodo:
        cond.append(F.periodo == periodo)
    if cod_obra:
        cond.append(F.cod_obr == str(cod_obra))
    if desde:
        cond.append(F.fecha >= desde)
    if hasta:
        cond.append(F.fecha <= hasta)

    limit = max(1, min(int(limit or 200), _REGISTRO_MAX_LIMIT))
    filas = (await db.execute(
        select(
            F.usuario,
            func.count(F.id_prestaciones),
            func.coalesce(func.sum(F.importe), Decimal("0")),
        )
        .where(and_(*cond))
        .group_by(F.usuario)
        .order_by(func.count(F.id_prestaciones).desc())
        .limit(limit)
    )).all()

    nombres = await _nombres_por_usuario(db, [f[0] for f in filas])
    return [
        {
            "usuario": usuario or "",
            "nombre": nombres.get(usuario or ""),
            "cantidad_facturas": int(cantidad),
            "importe_total": Decimal(str(importe or 0)),
        }
        for usuario, cantidad, importe in filas
    ]


async def actividad_reciente(
    db: AsyncSession,
    *,
    cod_obra: Optional[str] = None,
    periodo: Optional[str] = None,
    limit: int = 20,
    dia: Optional[datetime.date] = None,
) -> list[dict]:
    """Feed de actividad administrativa: cierres de factura + cargas de
    prestaciones del Colegio (nunca del portal médico), intercalados por fecha
    descendente. Dos SELECT + merge en Python: topeados por `limit`, o con todo
    lo de `dia` si se pide un día."""
    # Con `dia` no hay tope: `.limit(None)` no agrega LIMIT.
    limit = None if dia else max(1, min(int(limit or 20), 100))

    F = FacturacionCMC
    cond_f = [F.estado.in_(FACTURA_ESTADOS_CERRADOS)]
    if periodo:
        cond_f.append(F.periodo == periodo)
    if cod_obra:
        cond_f.append(F.cod_obr == str(cod_obra))
    if dia:
        cond_f.append(F.fecha == dia)
    cierres = (await db.execute(
        select(F.usuario, F.fecha, F.cod_obr, F.periodo, F.id_prestaciones, F.importe)
        .where(and_(*cond_f))
        .order_by(F.fecha.desc(), F.id_prestaciones.desc())
        .limit(limit)
    )).all()

    D = DetalleFacturacionCMC
    # Excluye `usuario` NULL/vacío: filas históricas importadas en bloque del
    # legacy, sin operador real — ver el docstring de `carga_por_usuario`.
    cond_d = [
        D.origen_carga == ORIGEN_COLEGIO, D.estado.notin_(FUERA_DE_FACTURA),
        D.usuario.isnot(None), D.usuario != "",
    ]
    if periodo:
        cond_d.append(D.periodo == periodo)
    if cod_obra:
        cond_d.append(D.cod_obr == str(cod_obra))
    if dia:
        cond_d += [D.created >= dia, D.created < dia + datetime.timedelta(days=1)]
    cargas = (await db.execute(
        select(D.usuario, D.created, D.cod_obr, D.periodo, D.id_detalle_prestaciones, D.importe_total)
        .where(and_(*cond_d))
        .order_by(D.created.desc())
        .limit(limit)
    )).all()

    todos_usuarios = {r[0] for r in cierres} | {r[0] for r in cargas}
    nombres = await _nombres_por_usuario(db, list(todos_usuarios))

    eventos = [
        {
            "tipo": "cierre",
            "usuario": usuario or "",
            "nombre": nombres.get(usuario or ""),
            "fecha": _a_datetime(fecha),
            # `cod_obr` es legacy (smallint) a nivel de driver aunque el ORM lo
            # declare String — coercionar siempre, igual que reportes/service.py::_txt.
            "cod_obra": str(cod_obr) if cod_obr is not None else "",
            "periodo": periodo_ or "",
            "referencia": f"Factura #{id_}",
            "importe": Decimal(str(importe or 0)),
        }
        for usuario, fecha, cod_obr, periodo_, id_, importe in cierres
    ] + [
        {
            "tipo": "carga",
            "usuario": usuario or "",
            "nombre": nombres.get(usuario or ""),
            "fecha": _a_datetime(creado),
            "cod_obra": str(cod_obr) if cod_obr is not None else "",
            "periodo": periodo_ or "",
            "referencia": f"Prestación #{id_}",
            "importe": Decimal(str(importe or 0)),
        }
        for usuario, creado, cod_obr, periodo_, id_, importe in cargas
    ]
    eventos.sort(key=lambda e: e["fecha"], reverse=True)
    # `[:None]` devuelve la lista entera.
    return eventos[:limit]
