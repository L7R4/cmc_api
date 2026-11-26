"""`GET /api/medicos/all?q=`: orden de prioridad de la tabla de socios, por HTTP.

Solo lectura contra la base de desarrollo (ver `conftest.py`): no crea ni modifica nada. Los casos salen de socios que
ya existen, así que no dependen de datos fijos. La lógica fina del criterio está en `test_busqueda_tabla_socios.py`.
"""
import pytest
from fastapi.testclient import TestClient

from app.core.security import create_access_token

URL = "/api/medicos/all"


@pytest.fixture(scope="module")
def cliente(app):
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


def _get(cliente, **params):
    token = create_access_token(sub="1", uid=1, scopes=["medico:leer"], role="admin")
    r = cliente.get(URL, params=params, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    return r.json()


def test_sin_q_paginacion_estable(cliente):
    filas = _get(cliente, limit=200)
    # La paginación no repite ni pierde filas (orden por nombre ascendente y, a igual nombre, por ID).
    p1 = _get(cliente, skip=0, limit=20)
    p2 = _get(cliente, skip=20, limit=20)
    assert [f["id"] for f in p1 + p2] == [f["id"] for f in filas[:40]]


def test_numero_de_socio_exacto_va_primero(cliente):
    socio = next(f for f in _get(cliente, limit=200) if f.get("nro_socio") and f["nro_socio"] > 0)
    res = _get(cliente, q=str(socio["nro_socio"]), limit=50)
    assert res and res[0]["nro_socio"] == socio["nro_socio"]


def test_matricula_exacta_antes_que_nombre_y_documento(cliente):
    socio = next(f for f in _get(cliente, limit=200) if f.get("matricula_prov"))
    mat = str(socio["matricula_prov"])
    res = _get(cliente, q=mat, limit=50)
    assert any(f["id"] == socio["id"] for f in res)
    # Nunca un socio que solo coincide por nombre/documento antes de los que coinciden por Nº de socio o matrícula.
    def grupo(f):
        if str(f.get("nro_socio") or "").find(mat) >= 0:
            return 0
        if str(f.get("matricula_prov") or "").find(mat) >= 0:
            return 1
        return 2
    grupos = [grupo(f) for f in res]
    assert grupos == sorted(grupos)


def test_cero_no_trae_a_todos_los_vacios(cliente):
    res = _get(cliente, q="0", limit=200)
    # Un Nº de socio, matrícula o documento en 0 es «sin dato»: no cuenta como coincidencia exacta.
    assert all(
        "0" in f"{f.get('nro_socio') or ''}{f.get('matricula_prov') or ''}{f.get('documento') or ''}{f.get('nombre') or ''}"
        for f in res
    )


def test_comodin_se_toma_literal(cliente):
    assert _get(cliente, q="%", limit=50) == []
