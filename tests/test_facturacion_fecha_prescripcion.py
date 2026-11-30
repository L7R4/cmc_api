"""«Fecha de prescripción»: obligatoria en las O.S. 426 y 271, NULL en el resto.

Corre contra la base de desarrollo (ver `conftest.py`) con datos 100% sintéticos: en vez de
tocar las 426/271 reales, se reemplaza `service.OBRAS_CON_FECHA_PRESCRIPCION` por una O.S.
inventada. Un solo `TestClient` por módulo (ver `test_renovar_password.py`): así los tests
del archivo corren juntos sin que el pool quede atado a un event loop cerrado.
"""
import datetime

import pymysql
import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.security import create_access_token
from app.modules.facturacion import service

OS_CON, OS_SIN = "29996", "29997"  # no existen en el catálogo real de obras sociales
MEDICO, AYUDANTE = 999970001, 999970002
PERIODO_SEED, PERIODO = "202001", "202002"
CODIGO = "999870"  # sintético; todo va en cálculo manual
FECHA, OTRA = "2026-11-03", "2026-11-07"
API = "/api/facturacion"
PLANILLA = "/api/importaciones/planilla"


def _sql(consulta: str, args=()) -> list:
    con = pymysql.connect(
        host=settings.MYSQL_HOST, port=settings.MYSQL_PORT or 3306, user=settings.MYSQL_USER,
        password=settings.MYSQL_PASS, database=settings.MYSQL_DB, autocommit=True,
    )
    try:
        with con.cursor() as cur:
            cur.execute(consulta, args)
            return list(cur.fetchall())
    finally:
        con.close()


def _cabecera(cod_obra: str, periodo: str, estado: str, version: int = 1) -> int:
    _sql(
        "INSERT INTO facturacion (id_cliente, tipo_factura, nro_factura, tipo_factura_2, nro_factura_2, "
        " tipo_factura_3, nro_factura_3, periodo, cod_obr, fecha, fecha_envio, fecha_recep, importe, afip, "
        " usuario, estado, estado_doctor, version) "
        "VALUES (0, '', '', '', '', '', '', %s, %s, %s, %s, %s, 0, 'N', '1', %s, 'C', %s)",
        (periodo, cod_obra, *[datetime.date(2020, 1, 1)] * 3, estado, version),
    )
    return _sql(
        "SELECT id_prestaciones FROM facturacion WHERE cod_obr=%s AND periodo=%s AND version=%s",
        (cod_obra, periodo, version),
    )[0][0]


@pytest.fixture(scope="module")
def cliente(app):
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


@pytest.fixture
def headers():
    scopes = [f"facturacion:{p}" for p in ("cargar", "leer", "periodo", "complementar")]
    token = create_access_token(sub="1", uid=1, scopes=scopes, role="admin")
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def exigen(monkeypatch):
    def _fijar(*codigos):
        monkeypatch.setattr(service, "OBRAS_CON_FECHA_PRESCRIPCION", frozenset(codigos))

    _fijar(OS_CON)
    return _fijar


def _limpiar():
    for os_ in (OS_CON, OS_SIN):
        _sql("DELETE FROM detalle_facturacion WHERE cod_obr = %s", (os_,))
        _sql("DELETE FROM facturacion WHERE cod_obr = %s", (os_,))
    _sql("DELETE FROM listado_medico WHERE NRO_SOCIO IN (%s, %s)", (MEDICO, AYUDANTE))


@pytest.fixture
def datos(exigen, cliente):
    """Dos médicos ficticios y una cabecera cerrada vieja por O.S. (fija el período automático)."""
    _limpiar()
    try:
        for nro in (MEDICO, AYUDANTE):
            _sql(
                "INSERT INTO listado_medico (NRO_SOCIO, estado_cuenta, hashed_password, conceps_espec) "
                "VALUES (%s, 'activo', 'x', %s)",
                (nro, '{"conceps": [], "espec": []}'),
            )
        for os_ in (OS_CON, OS_SIN):
            _cabecera(os_, PERIODO_SEED, "C")
        yield
    finally:
        _limpiar()


def _item(medico=MEDICO, fecha=FECHA, *, honorarios=100, ayudante=0, **extra) -> dict:
    return {
        "cod_medico": str(medico), "cod_nomenclador": CODIGO, "tipo_calculo": "M",
        "honorarios": honorarios, "gastos": 0, "ayudante": ayudante,
        "fecha_practica": "2026-11-10", "fecha_prescripcion": fecha, **extra,
    }


def _alta(cliente, headers, cod_obra, *items):
    return cliente.post(f"{API}/prestaciones", json={"obra_social": cod_obra, "prestaciones": list(items)}, headers=headers)


def _filas(cod_obra) -> list:
    return _sql(
        "SELECT id_detalle_prestaciones, fecha_prescripcion, periodo, version, cantidad "
        "FROM detalle_facturacion WHERE cod_obr=%s ORDER BY id_detalle_prestaciones",
        (cod_obra,),
    )


def _patch(cliente, headers, id_, **cambios):
    return cliente.patch(f"{API}/prestaciones/{id_}", json=cambios, headers=headers)


def test_las_obras_que_la_exigen_son_426_y_271():
    assert all(service.exige_fecha_prescripcion(c) for c in ("426", 426, "271", 271))
    assert not any(service.exige_fecha_prescripcion(c) for c in ("411", "42", "4260", "", None))
    assert service.fecha_prescripcion_de("411", datetime.date(2026, 1, 1)) is None


@pytest.mark.parametrize("fecha", [None, ""])
def test_alta_sin_la_fecha_da_422_y_no_graba(cliente, headers, datos, fecha):
    r = _alta(cliente, headers, OS_CON, _item(fecha=fecha or None))
    assert r.status_code == 422, r.text
    assert "exige la fecha de prescripción" in r.json()["detail"]
    assert _filas(OS_CON) == []


def test_alta_con_una_fecha_invalida_da_422(cliente, headers, datos):
    r = _alta(cliente, headers, OS_CON, _item(fecha="2026-02-30"))
    assert r.status_code == 422, r.text
    assert _filas(OS_CON) == []


def test_alta_de_equipo_cada_integrante_la_lleva(cliente, headers, datos):
    sin = _alta(cliente, headers, OS_CON, _item(), _item(AYUDANTE, None, honorarios=0, ayudante=10))
    assert sin.status_code == 422, sin.text
    assert _filas(OS_CON) == []

    r = _alta(cliente, headers, OS_CON, _item(), _item(AYUDANTE, honorarios=0, ayudante=10))
    assert r.status_code == 201, r.text
    cabeza = r.json()["ids"][0]
    assert [str(f[1]) for f in _filas(OS_CON)] == [FECHA, FECHA]

    leida = cliente.get(f"{API}/prestaciones/{cabeza}", headers=headers).json()
    assert leida["fecha_prescripcion"] == FECHA
    assert [m["fecha_prescripcion"] for m in leida["grupo"]] == [FECHA]

    factura = _sql("SELECT id_prestaciones FROM facturacion WHERE cod_obr=%s AND estado='A'", (OS_CON,))[0][0]
    detalle = cliente.get(f"{API}/facturas/{factura}/detalle", headers=headers)
    assert detalle.status_code == 200, detalle.text
    assert {p["fecha_prescripcion"] for g in detalle.json()["prestadores"] for p in g["prestaciones"]} == {FECHA}
    ficha = cliente.get(f"{API}/prestaciones/{cabeza}/ficha", headers=headers).json()
    assert ficha["prestacion"]["fecha_prescripcion"] == FECHA


def test_en_las_demas_obras_queda_null_aunque_venga(cliente, headers, datos):
    assert _alta(cliente, headers, OS_SIN, _item()).status_code == 201
    id_, fecha, *_ = _filas(OS_SIN)[0]
    assert fecha is None
    r = _patch(cliente, headers, id_, fecha_prescripcion=OTRA, cantidad=2)
    assert r.status_code == 200, r.text
    assert r.json()["fecha_prescripcion"] is None
    assert _filas(OS_SIN)[0][1] is None


def test_editar_cambia_conserva_y_no_deja_borrarla(cliente, headers, datos):
    id_ = _alta(cliente, headers, OS_CON, _item()).json()["ids"][0]

    r = _patch(cliente, headers, id_, fecha_prescripcion=OTRA)
    assert r.status_code == 200 and r.json()["fecha_prescripcion"] == OTRA, r.text
    ficha = cliente.get(f"{API}/prestaciones/{id_}/ficha", headers=headers).json()
    assert ficha["historial"][0]["cambios"]["fecha_prescripcion"] == [FECHA, OTRA]

    # Un PATCH que no la nombra la conserva.
    r = _patch(cliente, headers, id_, cantidad=3)
    assert r.status_code == 200 and r.json()["fecha_prescripcion"] == OTRA, r.text

    r = _patch(cliente, headers, id_, fecha_prescripcion=None, cantidad=5)
    assert r.status_code == 422, r.text
    assert [(str(f[1]), f[4]) for f in _filas(OS_CON)] == [(OTRA, 3)]


def test_fila_vieja_sin_fecha_se_pide_al_editar_y_no_traba_lo_demas(cliente, headers, datos):
    id_ = _alta(cliente, headers, OS_CON, _item()).json()["ids"][0]
    _sql("UPDATE detalle_facturacion SET fecha_prescripcion=NULL WHERE id_detalle_prestaciones=%s", (id_,))
    periodo = _filas(OS_CON)[0][2]

    r = cliente.get(f"{API}/prestaciones/{id_}", headers=headers)
    assert r.status_code == 200 and r.json()["fecha_prescripcion"] is None

    r = _patch(cliente, headers, id_, cantidad=7)
    assert r.status_code == 422, r.text
    assert _filas(OS_CON)[0][4] == 1  # no quedó nada a medias

    # Recalcular precios y mover de período no la piden y no la inventan.
    r = cliente.post(f"{API}/recalcular-precios", json={"cod_obra": OS_CON, "periodo": periodo, "dry_run": False},
                     headers=headers)
    assert r.status_code == 200, r.text
    r = cliente.post(f"{API}/prestaciones/mover-periodo", headers=headers, json={
        "cod_obra": OS_CON, "periodo_origen": periodo, "ids": [id_], "direccion": "siguiente"})
    assert r.status_code == 200, r.text
    assert _filas(OS_CON)[0][1] is None and _filas(OS_CON)[0][2] != periodo

    r = _patch(cliente, headers, id_, fecha_prescripcion=FECHA, cantidad=7)
    assert r.status_code == 200, r.text
    assert [(str(f[1]), f[4]) for f in _filas(OS_CON)] == [(FECHA, 7)]


def test_mover_de_obra_social_la_pide_o_la_borra(cliente, headers, datos):
    id_ = _alta(cliente, headers, OS_SIN, _item()).json()["ids"][0]

    r = _patch(cliente, headers, id_, cod_obra_social=OS_CON, periodo=PERIODO)
    assert r.status_code == 422, r.text
    assert len(_filas(OS_SIN)) == 1 and _filas(OS_CON) == []

    r = _patch(cliente, headers, id_, cod_obra_social=OS_CON, periodo=PERIODO, fecha_prescripcion=FECHA)
    assert r.status_code == 200, r.text
    assert str(_filas(OS_CON)[0][1]) == FECHA

    r = _patch(cliente, headers, id_, cod_obra_social=OS_SIN, periodo=PERIODO)
    assert r.status_code == 200, r.text
    assert _filas(OS_SIN)[0][1] is None and _filas(OS_CON) == []


def test_en_una_complementaria_tambien_es_obligatoria(cliente, headers, datos):
    factura = _cabecera(OS_CON, PERIODO_SEED, "A", version=2)
    cuerpo = {"factura_id": factura, "prestaciones": [_item(fecha=None)]}
    r = cliente.post(f"{API}/prestaciones-complementaria", json=cuerpo, headers=headers)
    assert r.status_code == 422 and "prescripción" in r.text, r.text

    cuerpo["prestaciones"] = [_item()]
    r = cliente.post(f"{API}/prestaciones-complementaria", json=cuerpo, headers=headers)
    assert r.status_code == 201, r.text
    assert [(str(f[1]), f[3]) for f in _filas(OS_CON)] == [(FECHA, 2)]


def test_planilla_previsualiza_con_las_mismas_reglas(cliente, headers, exigen):
    """Previsualizar no escribe. Usa la O.S. de prueba 888 y un socio real cualquiera."""
    nro, mat = _sql(
        "SELECT NRO_SOCIO, MATRICULA_PROV FROM listado_medico WHERE estado_cuenta='activo' "
        "AND es_organizacion=0 AND MATRICULA_PROV>0 ORDER BY NRO_SOCIO LIMIT 1")[0]
    base = dict(tipo="CONSULTA", nro_socio=str(nro), matricula=str(mat), codigo="420101", cantidad="1",
                calculo="M", honorarios="100", afiliado="PACIENTE PRUEBA")
    filas = [
        dict(base, fila=2, autorizacion="FP-1"),
        dict(base, fila=3, autorizacion="FP-2", fecha_prescripcion="03/11/2026"),
        dict(base, fila=4, autorizacion="FP-3", fecha_prescripcion="31/02/2026"),
    ]
    cuerpo = dict(obra_social=888, periodo="209912", archivo="t.xlsx", filas=filas)
    antes = _sql("SELECT COUNT(*) FROM detalle_facturacion WHERE cod_obr='888' AND periodo='209912'")

    exigen("888")
    r = cliente.post(f"{PLANILLA}/previsualizar", json=cuerpo, headers=headers)
    assert r.status_code == 200, r.text
    sin, con, mala = r.json()["filas"]
    assert sin["resultado"] == "omitida" and "exige la fecha de prescripción" in sin["motivo"]
    assert con["resultado"] == "grabable" and con["fecha_prescripcion"] == FECHA
    assert mala["resultado"] == "omitida" and "FECHA_PRESCRIPCION" in mala["motivo"]

    exigen()  # la misma planilla en una O.S. que no la usa
    sin, con, _ = cliente.post(f"{PLANILLA}/previsualizar", json=cuerpo, headers=headers).json()["filas"]
    assert sin["resultado"] == "grabable"
    assert con["resultado"] == "grabable" and con["fecha_prescripcion"] is None
    assert "no usa fecha de prescripción" in con["aviso"]

    assert _sql("SELECT COUNT(*) FROM detalle_facturacion WHERE cod_obr='888' AND periodo='209912'") == antes
