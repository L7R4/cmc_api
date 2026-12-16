"""La regla de la vía laparoscópica es la que regía a la fecha de práctica.

Una obra social que pasó de Cirugía adulto 7 a 10 niveles cotiza lo anterior al cambio
subiendo un nivel, y lo posterior con el recargo del nomenclador de 10.

Datos sintéticos (una O.S. que no existe) dentro de una transacción que se revierte.
"""
import datetime
from decimal import Decimal

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select

from app.db.models.nomenclador_cmc import Galeno, NomencladorNivelado
from app.modules.nomenclador import nivelados, service_vias
from app.modules.nomenclador.schemas import ComponenteLookupOut

OS = 31999
GALENO = "galeno_cirugia_adultos"
OCTUBRE = datetime.date(2026, 10, 15)
NOVIEMBRE = datetime.date(2026, 11, 15)
CAMBIO = datetime.date(2026, 11, 1)


@pytest_asyncio.fixture
async def base(db):
    yield db
    await db.rollback()


async def _galenos(db, niveles, desde, hasta, valor_unitario, unidades_por_nivel=10):
    for nivel in niveles:
        db.add(Galeno(
            obra_social_nro=OS, codigo=GALENO, nombre="Galeno de prueba", nivel=nivel,
            vigencia_desde=desde, vigencia_hasta=hasta, valor_unitario=Decimal(valor_unitario),
            unidades_honorarios=Decimal(nivel * unidades_por_nivel), activo=hasta is None,
        ))
    await db.flush()


async def _de_7_a_10(db):
    await _galenos(db, range(1, 8), datetime.date(2026, 8, 1), CAMBIO - datetime.timedelta(days=1), "1000")
    await _galenos(db, range(1, 11), CAMBIO, None, "3000")


async def _nomenclador(db, niveles) -> NomencladorNivelado:
    return (await db.execute(select(NomencladorNivelado).where(
        NomencladorNivelado.galeno_codigo == GALENO, NomencladorNivelado.niveles == niveles,
    ))).scalar_one()


def _componentes(nivel, valor_unitario="1000"):
    """Precio de un código de ese nivel: honorarios por el galeno y unos gastos aparte."""
    cantidad = Decimal(nivel * 10)
    return [
        ComponenteLookupOut(
            componente_id=1, concepto="Honorarios", tipo="calculable", galeno_id=None,
            galeno_codigo=GALENO, galeno_nivel=nivel, cantidad=cantidad,
            valor_unitario=Decimal(valor_unitario), subtotal=cantidad * Decimal(valor_unitario),
        ),
        ComponenteLookupOut(
            componente_id=2, concepto="Gastos", tipo="calculable", galeno_id=None,
            galeno_codigo="gasto_quirurgico", galeno_nivel=None, cantidad=Decimal("10"),
            valor_unitario=Decimal("500"), subtotal=Decimal("5000"),
        ),
    ]


async def _via_l(db, componentes, fecha, **kw):
    _, total, nivel = await service_vias.ajustar_componentes_por_via(
        db, OS, componentes, "L", fecha=fecha, **kw,
    )
    return total, nivel


@pytest.mark.asyncio
async def test_antes_del_cambio_sube_un_nivel_y_despues_recarga_30(base):
    await _de_7_a_10(base)

    assert await _via_l(base, _componentes(5), OCTUBRE) == (Decimal("65000.00"), 6)
    assert await _via_l(base, _componentes(5, "3000"), NOVIEMBRE) == (Decimal("201500.00"), 5)


@pytest.mark.asyncio
async def test_el_nivel_siguiente_se_cotiza_con_el_galeno_de_la_fecha(base):
    """Rotación de precio sin cambio de niveles: septiembre no se cotiza a precio de hoy."""
    await _galenos(base, range(1, 8), datetime.date(2026, 8, 1), datetime.date(2026, 9, 30), "1000")
    await _galenos(base, range(1, 8), datetime.date(2026, 10, 1), None, "1500")

    assert await _via_l(base, _componentes(5), datetime.date(2026, 9, 15)) == (Decimal("65000.00"), 6)
    assert await _via_l(base, _componentes(5, "1500"), OCTUBRE) == (Decimal("95000.00"), 6)


@pytest.mark.asyncio
async def test_el_tope_de_7_no_admite_aunque_hoy_haya_10(base):
    await _de_7_a_10(base)

    with pytest.raises(service_vias.ViaNoAplicableError):
        await _via_l(base, _componentes(7), OCTUBRE)


@pytest.mark.asyncio
async def test_manda_el_nomenclador_del_precio_aunque_falte_un_nivel(base):
    await _galenos(base, [1, 2, 4, 5, 6], datetime.date(2026, 10, 1), None, "1000")
    nomenclador = await _nomenclador(base, 7)

    total, nivel = await _via_l(base, _componentes(5), OCTUBRE, nomenclador_nivelado_id=nomenclador.id)

    assert (total, nivel) == (Decimal("65000.00"), 6)


@pytest.mark.asyncio
async def test_precio_que_arranca_antes_que_su_galeno(base):
    """Precios replicados desde otra O.S.: se usa el primer galeno posterior."""
    await _galenos(base, range(1, 8), CAMBIO, None, "1000")

    assert await _via_l(base, _componentes(5), OCTUBRE) == (Decimal("65000.00"), 6)


@pytest.mark.asyncio
async def test_los_galenos_borrados_no_cuentan(base):
    await _galenos(base, range(1, 8), datetime.date(2026, 8, 1), None, "1000")
    for nivel in (8, 9, 10):
        base.add(Galeno(
            obra_social_nro=OS, codigo=GALENO, nombre="Borrado", nivel=nivel,
            vigencia_desde=datetime.date(2026, 7, 1), vigencia_hasta=None,
            valor_unitario=Decimal("1"), activo=False,
        ))
    await base.flush()

    assert await _via_l(base, _componentes(5), OCTUBRE) == (Decimal("65000.00"), 6)


@pytest.mark.asyncio
async def test_el_recargo_es_el_del_nomenclador(base):
    await _de_7_a_10(base)
    nomenclador = await _nomenclador(base, 10)
    assert nomenclador.recargo_laparoscopia == Decimal("30.00")
    await nivelados.actualizar_recargo_laparoscopia(base, nomenclador.slug, Decimal("40"))

    total, _ = await _via_l(base, _componentes(5, "3000"), NOVIEMBRE)

    assert total == Decimal("217000.00")  # (150.000 + 5.000) x 1,40


@pytest.mark.asyncio
async def test_solo_los_de_10_niveles_tienen_recargo(base):
    nomenclador = await _nomenclador(base, 7)

    with pytest.raises(HTTPException) as e:
        await nivelados.actualizar_recargo_laparoscopia(base, nomenclador.slug, Decimal("30"))

    assert e.value.status_code == 409
