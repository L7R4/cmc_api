"""La carátula sólo se exporta de una factura cerrada.

Las cabeceras se insertan con `flush` y se deshacen con `rollback`: no queda nada en la base.
"""
import datetime

import pytest
from fastapi import HTTPException

from app.db.models import FacturacionCMC
from app.modules.facturacion.export import routes

_COD_OBRA = "32000"  # no existe: la factura sale sin prestaciones
_EXPORTADORES = [routes.export_caratula_pdf, routes.export_caratula_xlsx]


async def _factura(db, estado: str, version: int = 1) -> int:
    factura = FacturacionCMC(
        id_cliente=0, tipo_factura="", nro_factura="", tipo_factura_2="", nro_factura_2="",
        tipo_factura_3="", nro_factura_3="", cod_obr=_COD_OBRA, periodo="209901",
        importe=0, afip="N", usuario="test", estado=estado, estado_doctor="C", version=version,
        fecha=datetime.date(2099, 1, 1), fecha_envio=datetime.date(2099, 1, 1),
        fecha_recep=datetime.date(2099, 1, 1),
    )
    db.add(factura)
    await db.flush()
    return factura.id_prestaciones


@pytest.mark.parametrize("exportar", _EXPORTADORES)
async def test_factura_abierta_se_rechaza(db, exportar):
    try:
        factura_id = await _factura(db, "A")
        with pytest.raises(HTTPException) as error:
            await exportar(factura_id, db)
        assert error.value.status_code == 409
        assert "no está cerrada" in error.value.detail
    finally:
        await db.rollback()


@pytest.mark.parametrize("exportar", _EXPORTADORES)
@pytest.mark.parametrize("estado", ["C", "L"])  # "LC" no entra en la columna char(1)
async def test_factura_cerrada_se_exporta(db, exportar, estado):
    try:
        respuesta = await exportar(await _factura(db, estado), db)
        assert respuesta.status_code == 200
        assert respuesta.body
    finally:
        await db.rollback()


async def test_complementaria_abierta_no_hereda_el_cierre_de_la_original(db):
    try:
        original = await _factura(db, "C")
        complementaria = await _factura(db, "A", version=2)
        assert (await routes.export_caratula_pdf(original, db)).status_code == 200
        with pytest.raises(HTTPException) as error:
            await routes.export_caratula_pdf(complementaria, db)
        assert error.value.status_code == 409
    finally:
        await db.rollback()
