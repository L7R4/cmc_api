"""Un débito mayor que el importe de la prestación avisa, no bloquea.

La API contesta 409 `debito_supera_importe` y guarda al reenviar con `confirmar_exceso`. Y la búsqueda de
prestaciones precarga honorarios y gastos que suman el importe. Todo ocurre dentro de una transacción externa que
se descarta: los `commit` de las rutas sólo cierran un savepoint, así que no queda nada en la base.
"""
from decimal import Decimal

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.db.models import Ajuste, DetalleFacturacionCMC, LoteAjuste
from app.modules.lotes.routes import _precarga_del_debito, actualizar_ajuste, buscar_atenciones, crear_ajuste
from app.modules.lotes.schemas import AjusteCreate, AjusteUpdate

D = Decimal


@pytest_asyncio.fixture
async def db_descartable():
    engine = create_async_engine(settings.MYSQL_URL, poolclass=NullPool, echo=False)
    try:
        async with engine.connect() as con:
            transaccion = await con.begin()
            try:
                async with AsyncSession(
                    bind=con, expire_on_commit=False, join_transaction_mode="create_savepoint",
                ) as sesion:
                    yield sesion
            finally:
                await transaccion.rollback()
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def caso(db_descartable):
    """Un lote sin factura abierto y una prestación cerrada de su obra social y período, sin ajustes."""
    db = db_descartable
    fila = (await db.execute(text(
        "SELECT d.id_detalle_prestaciones AS id, d.cod_obr, d.periodo FROM detalle_facturacion d "
        "JOIN listado_medico m ON m.NRO_SOCIO = d.cod_med "
        "JOIN obras_sociales o ON o.NRO_OBRASOCIAL = d.cod_obr "
        "WHERE d.estado = 'C' AND d.importe_total > 100 AND LENGTH(d.periodo) = 6 "
        "AND NOT EXISTS (SELECT 1 FROM ajuste a WHERE a.id_atencion = d.id_detalle_prestaciones) "
        "ORDER BY d.id_detalle_prestaciones DESC LIMIT 1"
    ))).one()
    periodo = str(fila.periodo)
    lote = LoteAjuste(
        obra_social_id=int(fila.cod_obr), mes_periodo=int(periodo[4:]), anio_periodo=int(periodo[:4]),
        tipo="sin_factura", estado="A", total_debitos=D("0"), total_creditos=D("0"),
    )
    db.add(lote)
    await db.commit()
    prestacion = await db.get(DetalleFacturacionCMC, fila.id)
    medico_id = (await db.execute(
        text("SELECT ID FROM listado_medico WHERE NRO_SOCIO = :n LIMIT 1"), {"n": int(prestacion.cod_med)}
    )).scalar_one()
    return db, lote, prestacion, medico_id, D(str(prestacion.importe_total))


async def _cargar(db, lote, prestacion, medico_id, tipo, importe, **extra):
    return await crear_ajuste(
        lote.id,
        AjusteCreate(tipo=tipo, medico_id=medico_id, id_atencion=prestacion.id_detalle_prestaciones,
                     honorarios=importe, **extra),
        db,
    )


async def _cuantos(db, lote) -> int:
    return (await db.execute(select(func.count(Ajuste.id)).where(Ajuste.lote_id == lote.id))).scalar_one()


async def _pide_confirmacion(llamada) -> str:
    with pytest.raises(HTTPException) as error:
        await llamada
    assert error.value.status_code == 409
    assert error.value.detail["codigo"] == "debito_supera_importe"
    return error.value.detail["mensaje"]


async def test_un_debito_mayor_al_importe_avisa_y_no_guarda(caso):
    db, lote, prestacion, medico_id, importe = caso
    mensaje = await _pide_confirmacion(_cargar(db, lote, prestacion, medico_id, "d", importe + 1))
    assert "superan su importe" in mensaje
    assert await _cuantos(db, lote) == 0


async def test_confirmado_se_guarda_y_suma_al_lote(caso):
    db, lote, prestacion, medico_id, importe = caso
    ajuste = await _cargar(db, lote, prestacion, medico_id, "d", importe * 3, confirmar_exceso=True)
    assert ajuste.total == importe * 3
    assert (await db.get(LoteAjuste, lote.id)).total_debitos == importe * 3


async def test_el_importe_exacto_no_avisa_y_el_acumulado_si(caso):
    db, lote, prestacion, medico_id, importe = caso
    await _cargar(db, lote, prestacion, medico_id, "d", importe)
    mensaje = await _pide_confirmacion(_cargar(db, lote, prestacion, medico_id, "d", D("0.01")))
    assert f"ya hay ${importe:,.2f} debitado" in mensaje
    # Un crédito devuelve margen: se compara lo debitado neto.
    await _cargar(db, lote, prestacion, medico_id, "c", D("10"))
    await _cargar(db, lote, prestacion, medico_id, "d", D("10"))
    assert await _cuantos(db, lote) == 3


async def test_editar_solo_avisa_si_el_debito_sube(caso):
    db, lote, prestacion, medico_id, importe = caso
    ajuste = await _cargar(db, lote, prestacion, medico_id, "d", importe * 2, confirmar_exceso=True)

    # Cambiar el motivo o el %, o bajar el importe (aunque siga excedido), no vuelve a preguntar.
    await actualizar_ajuste(lote.id, ajuste.id, AjusteUpdate(observacion="Falta informe", porcentaje_pago=D("50")), db)
    bajado = await actualizar_ajuste(lote.id, ajuste.id, AjusteUpdate(honorarios=importe + 5), db)
    assert bajado.total == importe + 5

    await _pide_confirmacion(actualizar_ajuste(lote.id, ajuste.id, AjusteUpdate(honorarios=importe + 6), db))
    assert (await db.get(Ajuste, ajuste.id)).honorarios == importe + 5
    subido = await actualizar_ajuste(
        lote.id, ajuste.id, AjusteUpdate(honorarios=importe + 6, confirmar_exceso=True), db
    )
    assert subido.total == importe + 6


async def test_pasar_un_credito_a_debito_excedido_avisa(caso):
    db, lote, prestacion, medico_id, importe = caso
    credito = await _cargar(db, lote, prestacion, medico_id, "c", importe * 2)  # los créditos no tienen tope
    await _pide_confirmacion(actualizar_ajuste(lote.id, credito.id, AjusteUpdate(tipo="d"), db))
    assert (await db.get(Ajuste, credito.id)).tipo == "c"


async def test_sin_prestacion_no_hay_aviso(caso):
    db, lote, _, medico_id, importe = caso
    ajuste = await crear_ajuste(
        lote.id, AjusteCreate(tipo="d", medico_id=medico_id, honorarios=importe * 100), db
    )
    assert ajuste.total == importe * 100


async def test_la_busqueda_precarga_lo_facturado(caso):
    db, lote, prestacion, _, importe = caso
    filas = await buscar_atenciones(
        obra_social_id=lote.obra_social_id, mes_periodo=lote.mes_periodo, anio_periodo=lote.anio_periodo,
        q=str(prestacion.id_detalle_prestaciones), factura_id=None, limit=50, db=db,
    )
    fila = next(f for f in filas if f.id == prestacion.id_detalle_prestaciones)
    assert fila.precarga_honorarios + fila.precarga_gastos == importe


@pytest.mark.parametrize(
    ("columnas", "esperado"),
    [
        # Coseguro: las columnas suman más que lo facturado.
        (dict(tpo_funcion="H", honorarios=1000, importe_total=800), ("800.00", "0.00")),
        # Cantidad x sesión: las columnas son el valor de una unidad.
        (dict(tpo_funcion="HG", honorarios=100, gastos=50, cantidad=3, sesion=2, importe_total=900), ("600.00", "300.00")),
        # El ayudante cobra de su columna.
        (dict(tpo_funcion="A", honorarios=0, ayudante=250, importe_total=250), ("250.00", "0.00")),
        # Sólo gastos.
        (dict(tpo_funcion="G", honorarios=500, gastos=200, importe_total=200), ("0.00", "200.00")),
        # Lo facturado no sale de las columnas del rol: la diferencia va a la parte más grande.
        (dict(tpo_funcion="H", honorarios=100, gastos=40, importe_total=140), ("140.00", "0.00")),
        (dict(tpo_funcion="H", honorarios=100, importe_total=0), ("0.00", "0.00")),
    ],
)
def test_precarga_suma_el_importe(columnas, esperado):
    valores = {"gastos": 0, "ayudante": 0, "cantidad": 1, "sesion": 1, **columnas}
    prestacion = DetalleFacturacionCMC(**valores)
    assert _precarga_del_debito(prestacion) == (D(esperado[0]), D(esperado[1]))
