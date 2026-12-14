"""Plano de OSSEG (O.S. 426) de una factura — SOLO LECTURA.

`GET /api/facturacion/facturas/{id}/export/osseg.xlsx` (botón «Plano OSSEG» en la factura).
Reproduce la planilla de muestra de la obra social: una sola hoja, sin título, encabezado
en la fila 1, una fila por prestación y al final la suma de los importes. Las diez columnas:

    Número de Factura | Nº Autorizacion | Número de Afiliado | Fecha de Prescripcion |
    Fecha de Prestación | matricula | Código de práctica | nombre de practica |
    Cantidad de Prestaciones | Importe Total Facturado

- «Número de Factura» va siempre vacío.
- Una fila por prestación de la factura (`estado <> 'X'`, misma versión). Ayudantes y
  pediatra son filas propias, con su matrícula y su importe: la suma es el total facturado.
- Las dos fechas salen tal como están cargadas; la que falta queda vacía, sin reemplazarla.
- «nombre de practica» es genérico (ver `nombre_practica`), no el del nomenclador.
- Cantidad = cantidad × sesión. Importe = `importe_total` (ya con porcentaje, coseguro,
  cantidad y sesión).
- Orden: nombre del médico y, dentro, fecha de prestación (sin ella, la de prescripción).

Es sólo de la 426: la 271 (OSSEG Complementaria) se factura aparte y no usa este plano.
"""
import datetime
import io
from dataclasses import dataclass
from decimal import Decimal

from fastapi import HTTPException
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, Side
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import FacturacionCMC

OBRA_SOCIAL = 426
HOJA = "Hoja 1"
# Los títulos van tal como los escribe la muestra de la obra social, tildes incluidas.
ENCABEZADOS = (
    "Número de Factura", "Nº Autorizacion", "Número de Afiliado", "Fecha de Prescripcion",
    "Fecha de Prestación", "matricula", "Código de práctica", "nombre de practica",
    "Cantidad de Prestaciones", "Importe Total Facturado",
)
COLUMNAS = "ABCDEFGHIJ"
ANCHOS = (18.6, 22.86, 22.4, 23.0, 22.13, 11.4, 17.86, 19.86, 23.0, 22.86)
_CENTRADAS = frozenset("BCGI")

SQL_FILAS = """
    select d.id_detalle_prestaciones as id, d.autorizacion, d.dni_p, d.fecha_prescripcion,
           d.fecha_practica, d.cod_nom, d.cantidad, d.sesion, d.importe_total,
           m.MATRICULA_PROV as matricula
    from detalle_facturacion d
    left join listado_medico m on m.NRO_SOCIO = d.cod_med
    where d.cod_obr = :os and d.periodo = :periodo and d.version = :version and d.estado not in ('X', 'I')
    order by m.NOMBRE, d.cod_med,
             coalesce(d.fecha_practica, d.fecha_prescripcion) is null,
             coalesce(d.fecha_practica, d.fecha_prescripcion), d.id_detalle_prestaciones
"""

_FINO = Side(style="thin")
_BORDE = Border(left=_FINO, right=_FINO, top=_FINO, bottom=_FINO)
_CENTRO = Alignment(horizontal="center", vertical="center")
_NORMAL = Alignment(vertical="center")
_FUENTE = Font(name="Arial", size=10)
_FUENTE_TITULO = Font(name="Arial", size=10, bold=True)
_FORMATO_FECHA = "dd-mm-yy"
_FORMATO_TOTAL = (
    '_ "$"\\ * #,##0.00_ ;_ "$"\\ * \\-#,##0.00_ ;_ "$"\\ * "-"??_ ;_ @_ '
)


@dataclass
class PlanoOsseg:
    contenido: bytes
    nombre_archivo: str
    filas: int
    total: Decimal


def nombre_practica(codigo: str) -> str:
    """420101 es la consulta; el resto de los 42…, consulta especializada; lo demás, práctica."""
    if codigo == "420101":
        return "CONSULTA"
    if codigo.startswith("42"):
        return "CONSULTA ESPECIALIZADA"
    return "PRACTICA"


def _texto(valor) -> str | None:
    """El dato como texto limpio; `None` (celda vacía) si no hay o es el 0 de relleno."""
    t = " ".join(str(valor or "").split())
    return None if t in ("", "0") else t


def _fecha(valor) -> datetime.date | None:
    # Un zero-date legacy vuelve como texto desde el driver.
    return valor if isinstance(valor, datetime.date) else None


def _codigo(codigo: str) -> int | str | None:
    """Número, como en la muestra; texto si empieza con 0 (si no, el cero se pierde)."""
    if codigo.isdigit() and not codigo.startswith("0"):
        return int(codigo)
    return codigo or None


def _fila(r) -> tuple:
    codigo = str(r["cod_nom"] or "").strip()
    return (
        None,  # Número de Factura
        _texto(r["autorizacion"]),
        _texto(r["dni_p"]),
        _fecha(r["fecha_prescripcion"]),
        _fecha(r["fecha_practica"]),
        int(r["matricula"]) if r["matricula"] else None,
        _codigo(codigo),
        nombre_practica(codigo),
        int(r["cantidad"] or 1) * int(r["sesion"] or 1),
        float(r["importe_total"] or 0),
    )


def _libro(filas: list) -> tuple[bytes, Decimal]:
    wb = Workbook()
    ws = wb.active
    ws.title = HOJA
    for letra, ancho in zip(COLUMNAS, ANCHOS):
        ws.column_dimensions[letra].width = ancho

    for col, titulo in enumerate(ENCABEZADOS, start=1):
        c = ws.cell(row=1, column=col, value=titulo)
        c.font, c.alignment, c.border = _FUENTE_TITULO, _CENTRO, _BORDE

    total = Decimal(0)
    for n, r in enumerate(filas, start=2):
        total += Decimal(str(r["importe_total"] or 0))
        for col, (letra, valor) in enumerate(zip(COLUMNAS, _fila(r)), start=1):
            c = ws.cell(row=n, column=col, value=valor)
            c.font = _FUENTE
            c.alignment = _CENTRO if letra in _CENTRADAS else _NORMAL
            if isinstance(valor, str):
                # Es un dato cargado a mano: que Excel no lo lea como fórmula ni como número.
                c.data_type = "s"
                c.number_format = "@"
            elif isinstance(valor, datetime.date):
                c.number_format = _FORMATO_FECHA

    ultima = len(filas) + 1
    suma = ws.cell(row=ultima + 1, column=len(COLUMNAS), value=f"=SUM(J2:J{ultima})")
    suma.font, suma.alignment, suma.number_format = _FUENTE, _NORMAL, _FORMATO_TOTAL

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue(), total


async def generar(db: AsyncSession, factura: FacturacionCMC) -> PlanoOsseg:
    """Arma el Excel de `factura` (período cerrado o abierto)."""
    if str(factura.cod_obr).strip() != str(OBRA_SOCIAL):
        raise HTTPException(422, f"El plano de OSSEG es sólo de la obra social {OBRA_SOCIAL}.")
    periodo = factura.periodo
    filas = (await db.execute(
        text(SQL_FILAS), {"os": OBRA_SOCIAL, "periodo": periodo, "version": factura.version},
    )).mappings().all()
    if not filas:
        raise HTTPException(404, "La factura no tiene prestaciones para exportar.")
    contenido, total = _libro(filas)
    return PlanoOsseg(
        contenido=contenido,
        nombre_archivo=f"plano osseg {periodo[4:6]}-{periodo[:4]}.xlsx",
        filas=len(filas),
        total=total,
    )
