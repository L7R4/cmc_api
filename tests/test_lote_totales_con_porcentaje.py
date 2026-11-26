"""H-005: los totales del lote siguen a sus ajustes cuando entra al pago el % de pago de un ítem.

Antes `lote_ajuste.total_debitos` / `total_creditos` sólo se recalculaban al cargar o editar un ítem, así que
al pasar el lote al pago (que multiplica cada ítem por su %) el encabezado, el listado y la vista previa seguían
mostrando lo cargado. Todo ocurre dentro de la transacción del test y se descarta (rollback): no deja nada.
"""
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.db.models import Ajuste, LoteAjuste, Pago
from app.modules.liquidacion.service import aplicar_porcentaje_a_lote, restaurar_ajustes_facturados

D = Decimal


@pytest.mark.asyncio
async def test_los_totales_del_lote_siguen_al_porcentaje_de_sus_items(db):
    medico_id = (await db.execute(text("SELECT ID FROM listado_medico LIMIT 1"))).scalar_one()
    obra_social = (await db.execute(text("SELECT NRO_OBRASOCIAL FROM obras_sociales LIMIT 1"))).scalar_one()
    try:
        pago = Pago(anio=2030, mes=3, descripcion="PRUEBA H-005", estado="A")
        db.add(pago)
        await db.flush()
        # Un lote sin factura con dos ítems: un débito de 1.000 al 50 % y un crédito de 500 al 100 %.
        lote = LoteAjuste(
            obra_social_id=obra_social, mes_periodo=3, anio_periodo=2030, tipo="sin_factura", estado="C",
            total_debitos=D("1000.00"), total_creditos=D("500.00"),
        )
        db.add(lote)
        await db.flush()
        for tipo, h, g, pct in (("d", "1000.00", "0.00", "50"), ("c", "400.00", "100.00", "100")):
            db.add(Ajuste(lote_id=lote.id, tipo=tipo, medico_id=medico_id, obra_social_id=obra_social,
                          honorarios=D(h), gastos=D(g), porcentaje_pago=D(pct)))
        await db.flush()

        # El lote entra al pago: el débito se paga a la mitad y el lote lo tiene que decir.
        lote.pago_id = pago.id
        lote.estado = "L"
        await aplicar_porcentaje_a_lote(db, lote)
        assert (lote.total_debitos, lote.total_creditos) == (D("500.00"), D("500.00"))

        # Sale del pago: vuelve a lo cargado.
        await restaurar_ajustes_facturados(db, lote_id=lote.id)
        assert (lote.total_debitos, lote.total_creditos) == (D("1000.00"), D("500.00"))

        # Y otra vez al pago: los totales son los de los ajustes, siempre.
        await aplicar_porcentaje_a_lote(db, lote)
        deb, cred = (await db.execute(text(
            "SELECT SUM(CASE WHEN tipo='d' THEN honorarios+gastos ELSE 0 END), SUM(CASE WHEN tipo='c' THEN honorarios+gastos ELSE 0 END) "
            "FROM ajuste WHERE lote_id = :l"), {"l": lote.id})).one()
        assert (lote.total_debitos, lote.total_creditos) == (D(deb), D(cred)) == (D("500.00"), D("500.00"))
    finally:
        await db.rollback()
