"""Editar una prestación de una factura complementaria (version > 1): la OS y el período
son los de la complementaria y no se cambian desde la edición.

Sesión sin commit (`commit` → `flush`). Prestaciones sintéticas en una O.S. que no existe (29996).
"""
import pytest
from fastapi import HTTPException

from app.db.models import DetalleFacturacionCMC
from app.modules.facturacion import service
from app.modules.facturacion.schemas import PrestacionUpdate

OS = "29996"


@pytest.fixture
def s(db, monkeypatch):
    monkeypatch.setattr(db, "commit", db.flush)
    return db


def _fila(periodo, version):
    return DetalleFacturacionCMC(
        periodo=periodo, version=version, estado="A", cod_obr=OS, cod_med="1", cod_nom="420101",
        cantidad=1, sesion=1, porc=100, nro_orden="0", manual="A", tpo_funcion="H",
        honorarios=0, gastos=0, ayudante=0, importe_total=0, dni_p="T-1", nom_ape_p="X",
        usuario="test",
    )


@pytest.mark.asyncio
async def test_complementaria_no_cambia_de_periodo_ni_de_os(s, monkeypatch):
    monkeypatch.setattr(service, "_gate_edicion", lambda *_: None)
    for cambio in ({"periodo": "209902"}, {"cod_obra_social": "29997"}):
        # El rechazo hace rollback de la sesión: cada intento con su propia fila.
        row = _fila("209901", 2)
        s.add(row)
        await s.flush()
        await s.refresh(row)
        with pytest.raises(HTTPException) as exc:
            await service.editar_prestacion(s, row.id_detalle_prestaciones, PrestacionUpdate(**cambio))
        assert exc.value.status_code == 409

    row = _fila("209901", 2)
    s.add(row)
    await s.flush()
    await s.refresh(row)
    id_ = row.id_detalle_prestaciones

    # Mandar los MISMOS valores (lo que hace el formulario) no es un cambio de ubicación.
    # `cod_obr` vuelve como int de la base y el front manda texto: no debe contar como cambio.
    row = _fila("209901", 2)
    s.add(row)
    await s.flush()
    await s.refresh(row)
    out = await service.editar_prestacion(
        s, row.id_detalle_prestaciones, PrestacionUpdate(periodo="209901", dni_paciente="T-1"),
    )
    assert (out.periodo, out.version, str(out.cod_obr)) == ("209901", 2, OS)

    row = _fila("209901", 2)
    s.add(row)
    await s.flush()
    await s.refresh(row)
    with pytest.raises(HTTPException) as exc:
        await service.editar_prestacion(s, row.id_detalle_prestaciones, PrestacionUpdate(cod_obra_social=OS))
    # Pasó el control de ubicación: lo que corta es la cotización (la O.S. sintética no tiene precios).
    assert exc.value.status_code == 422


@pytest.mark.asyncio
async def test_prestacion_read_expone_la_version(s):
    row = _fila("209901", 2)
    s.add(row)
    await s.flush()
    await s.refresh(row)
    assert (await service.obtener_prestacion(s, row.id_detalle_prestaciones)).version == 2
