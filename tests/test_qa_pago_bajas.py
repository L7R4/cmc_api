"""Hallazgos de severidad baja de la QA del pago ficticio (H-009, H-016, H-019, H-025): reglas sin base de datos."""
import datetime
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import OperationalError

from app.common.dates import ahora_utc
from app.core.errors import _CHOQUE_DE_BLOQUEOS, _codigo_mysql
from app.modules.lotes.routes import _exigir_importe_tras_porcentaje
from app.modules.validaciones.schemas import PrestadorOut

D = Decimal


# H-009: un ítem no puede quedar en $0,00 al aplicarle su % de pago.
@pytest.mark.parametrize("h, g, pct", [("0.01", "0", "0.01"), ("0.01", "0.01", "10"), ("0.04", "0", "10")])
def test_item_que_queda_en_cero_con_su_porcentaje_se_rechaza(h, g, pct):
    with pytest.raises(HTTPException) as e:
        _exigir_importe_tras_porcentaje(D(h), D(g), D(pct))
    assert e.value.status_code == 422
    assert "$0,00" in e.value.detail


@pytest.mark.parametrize("h, g, pct", [("0.01", "0", "100"), ("0.05", "0", "10"), ("1000", "0", "50"), ("0", "300", "98.4")])
def test_item_con_importe_despues_del_porcentaje_pasa(h, g, pct):
    _exigir_importe_tras_porcentaje(D(h), D(g), D(pct))


# H-016: un choque de bloqueos (deadlock o espera vencida) se reconoce para responder 409 en vez de 500.
@pytest.mark.parametrize("codigo, choque", [(1213, True), (1205, True), (1062, False)])
def test_choque_de_bloqueos_se_reconoce_por_el_codigo_de_mysql(codigo, choque):
    exc = OperationalError("UPDATE pago ...", {}, Exception(codigo, "mensaje de MySQL"))
    assert (_codigo_mysql(exc) in _CHOQUE_DE_BLOQUEOS) is choque


def test_error_sin_codigo_no_es_un_choque():
    assert _codigo_mysql(OperationalError("x", {}, Exception("sin código"))) is None


# H-019: las marcas de tiempo se guardan en UTC sin zona, como CURRENT_TIMESTAMP de MySQL.
def test_ahora_utc_es_utc_sin_zona():
    a = ahora_utc()
    assert a.tzinfo is None
    utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    assert abs((utc - a).total_seconds()) < 5


# H-025: una cuenta del personal no tiene matrícula y eso no es un error.
def test_prestador_sin_matricula():
    p = PrestadorOut(nro_socio=900001, nombre="ADMIN QA", matricula=None, categoria="A")
    assert p.matricula is None


# H-014: el CUIT se guarda sólo con números, venga como venga.
@pytest.mark.parametrize("entrada, guardado", [
    ("20-12345678-9", "20123456789"), (" 20396373646", "20396373646"), ("2.079.095.56", "207909556"),
    ("", "0"), (None, "0"), ("20123456789", "20123456789"),
])
def test_cuit_se_guarda_sin_guiones(entrada, guardado):
    from app.db.models import ListadoMedico
    m = ListadoMedico()
    m.CUIT = entrada
    assert m.CUIT == guardado


# H-020: los archivos del banco de un pago pagado usan los datos de cobro congelados.
def test_el_informe_del_banco_lee_los_datos_congelados():
    import inspect
    from app.modules.pagos import service
    fuente = inspect.getsource(service.informe_pago)
    assert "PagoMedico.cobro_medio" in fuente and "PagoMedico.cobro_cuit" in fuente
    assert "congelar_datos_de_cobro" in inspect.getsource(__import__("app.modules.pagos.routes", fromlist=["x"]).marcar_pagado)
