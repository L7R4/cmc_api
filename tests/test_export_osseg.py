"""Plano de OSSEG (O.S. 426): formato de la planilla y de cada fila, sin tocar la base."""
import datetime
import io
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from openpyxl import load_workbook

from app.modules.facturacion.export import osseg_xlsx


def _fila(**kw) -> dict:
    base = {
        "id": 1, "autorizacion": "4211558214", "dni_p": "06066406/00-48",
        "fecha_prescripcion": datetime.date(2026, 11, 3), "fecha_practica": datetime.date(2026, 11, 5),
        "matricula": 6345, "cod_nom": "420351", "cantidad": 1, "sesion": 1, "importe_total": Decimal("3500.00"),
    }
    base.update(kw)
    return base


def _hoja(filas):
    contenido, total = osseg_xlsx._libro(filas)
    wb = load_workbook(io.BytesIO(contenido))
    assert wb.sheetnames == ["Hoja 1"]
    return wb.active, total


@pytest.mark.parametrize("codigo, nombre", [
    ("420101", "CONSULTA"),
    ("420351", "CONSULTA ESPECIALIZADA"),
    ("420132", "CONSULTA ESPECIALIZADA"),
    ("429999", "CONSULTA ESPECIALIZADA"),
    ("170101", "PRACTICA"),
    ("080709", "PRACTICA"),
    ("340211", "PRACTICA"),
    ("142001", "PRACTICA"),  # el 42 cuenta sólo al principio
])
def test_nombre_generico_segun_el_codigo(codigo, nombre):
    assert osseg_xlsx.nombre_practica(codigo) == nombre


def test_encabezado_en_la_fila_1_y_una_fila_por_prestacion():
    ws, _ = _hoja([_fila()])
    assert tuple(c.value for c in ws[1]) == osseg_xlsx.ENCABEZADOS
    assert all(c.font.bold and c.border.left.style == "thin" for c in ws[1])
    assert tuple(c.value for c in ws[2]) == (
        None, "4211558214", "06066406/00-48", datetime.datetime(2026, 11, 3), datetime.datetime(2026, 11, 5),
        6345, 420351, "CONSULTA ESPECIALIZADA", 1, 3500,
    )
    assert ws["D2"].number_format == ws["E2"].number_format == "dd-mm-yy"
    assert not ws["B2"].border.left.style
    assert ws.max_column == 10


def test_lo_que_falta_queda_vacio_y_no_se_reemplaza():
    ws, _ = _hoja([_fila(autorizacion="0", dni_p=None, fecha_prescripcion=None, fecha_practica=None, matricula=0)])
    assert [ws[f"{c}2"].value for c in "ABCDEF"] == [None] * 6
    ws, _ = _hoja([_fila(fecha_practica="0000-00-00")])
    assert ws["E2"].value is None and ws["D2"].value is not None


def test_codigo_con_cero_adelante_va_como_texto():
    ws, _ = _hoja([_fila(cod_nom="080709")])
    assert ws["G2"].value == "080709" and ws["H2"].value == "PRACTICA"


def test_los_datos_cargados_a_mano_nunca_son_formulas():
    ws, _ = _hoja([_fila(autorizacion="=1+1", dni_p="=HYPERLINK(1)")])
    assert (ws["B2"].data_type, ws["C2"].data_type) == ("s", "s")
    assert ws["B2"].value == "=1+1"


def test_cantidad_por_sesion_y_suma_de_importes_al_final():
    filas = [
        _fila(cantidad=2, sesion=3, importe_total=Decimal("240.10")),
        _fila(cantidad=None, sesion=None, importe_total=Decimal("0.20")),
    ]
    ws, total = _hoja(filas)
    assert (ws["I2"].value, ws["I3"].value) == (6, 1)
    assert total == Decimal("240.30")
    assert ws["J4"].value == "=SUM(J2:J3)"
    assert '"$"' in ws["J4"].number_format
    assert ws.max_row == 4 and all(ws[f"{c}4"].value is None for c in "ABCDEFGHI")


@pytest.mark.parametrize("cod_obra", ["271", "411"])
async def test_es_solo_de_la_426(cod_obra):
    with pytest.raises(HTTPException) as e:
        await osseg_xlsx.generar(None, SimpleNamespace(cod_obr=cod_obra, periodo="202611", version=1))
    assert e.value.status_code == 422
