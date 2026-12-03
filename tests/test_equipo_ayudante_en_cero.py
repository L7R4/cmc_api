"""Equipo quirúrgico con la fila en $0: el ayudante tiene que quedar enlazado a su cirujano.

Caso real (OSPM, 03/12/2026): un código sin precio para la obra social dejó al cirujano y al
ayudante en $0. La cabeza del equipo se elegía como "la primera fila con honorarios > 0", así
que no había cabeza, nadie quedaba con `grupo_equipo_id` y el ayudante salía suelto en el
listado; además, por montos, su fila no se reconocía como ayudante (`tpo_funcion` 'H').

Datos 100% sintéticos, como `test_facturacion_equipo_tipo.py`: obra social y socios ficticios
que el propio test crea y borra. Se carga en modo manual con importes en 0, que deja las filas
igual que un código sin precio, sin depender de los valores cargados en la base.
"""
import datetime
from decimal import Decimal
from types import SimpleNamespace

import pymysql
import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.security import create_access_token
from app.modules.facturacion import service
from app.modules.facturacion.equipo import CandidatoEquipo, inferir_equipos

COD_OBRA_TEST = "29990"  # no existe en el catálogo real de obras sociales
NRO_CIRUJANO = 999990031
NRO_AYUDANTE = 999990032
PERIODO_SEED = "202001"
CERO = Decimal("0")


# ── Reglas puras (sin base) ──────────────────────────────────────────────────
def test_tipo_prestador_de_una_fila_en_cero():
    d = service._derivar_tipo_prestador
    # Sin precio: lo dice la marca de conceptos a cotizar.
    assert d(CERO, CERO, CERO, "H", "A") == "Ayudante"
    assert d(CERO, CERO, CERO, "H", "HG") == "Medico"
    assert d(CERO, CERO, CERO, "H", "G") == "Gastos"
    # Ayudantía en $0 (precio cargado, pero el concepto vale 0): lo dice tpo_funcion.
    assert d(CERO, CERO, CERO, "A") == "Ayudante"
    # Lo de siempre no cambia.
    assert d(CERO, CERO, CERO, "H") is None
    assert d(CERO, CERO, CERO, "P", "H") == service.TIPO_PRESTADOR_PEDIATRA
    assert d(Decimal("10"), CERO, CERO, "H") == "Medico"
    assert d(CERO, CERO, Decimal("5"), "A") == "Ayudante"


def test_tpo_funcion_del_ayudante_en_cero():
    f = service.tpo_funcion_de
    assert f(CERO, CERO, CERO, service.ROL_AYUDANTE) == "A"
    assert f(CERO, CERO, CERO, None, "A") == "A"
    assert f(CERO, CERO, CERO, None) == "H"  # sin rol ni marca, como antes
    # Si la fila cobra honorarios, mandan los montos aunque venga el rol.
    assert f(Decimal("10"), CERO, CERO, service.ROL_AYUDANTE) == "H"
    assert f(CERO, CERO, CERO, service.ROL_PEDIATRA) == "P"


def test_item_ayudante_por_rol_o_por_concepto():
    def it(**kw):
        base = dict(rol=None, ayudante=0, concepto_sin_precio=None)
        return SimpleNamespace(**{**base, **kw})

    assert service.es_item_ayudante(it(rol=service.ROL_AYUDANTE))
    assert service.es_item_ayudante(it(ayudante=Decimal("5")))
    assert service.es_item_ayudante(it(concepto_sin_precio="A"))
    assert not service.es_item_ayudante(it())
    assert not service.es_item_ayudante(it(rol=service.ROL_PEDIATRA, ayudante=Decimal("5")))


def test_listado_junta_al_ayudante_sin_precio_con_su_cirujano():
    """Filas ya guardadas sueltas (como las de prod): el listado las junta por inferencia."""
    paciente, fecha = "38493/00", datetime.date(2026, 11, 12)

    def cand(id_, cod, tipo_prestador):
        return CandidatoEquipo(
            id=id_, cod_medico=cod, cod_clinica=76919, codigo="030560",
            tipo_prestador=tipo_prestador, paciente=paciente, fecha_practica=fecha,
            grupo_equipo_id=None,
        )

    cirujano = cand(10, "925", service._derivar_tipo_prestador(CERO, CERO, CERO, "H", "HG"))
    ayudante = cand(11, "2272", service._derivar_tipo_prestador(CERO, CERO, CERO, "H", "A"))
    assert inferir_equipos([cirujano, ayudante]) == {11: 10}


# ── Alta y edición por la API ────────────────────────────────────────────────
def _conn():
    return pymysql.connect(
        host=settings.MYSQL_HOST, port=settings.MYSQL_PORT or 3306,
        user=settings.MYSQL_USER, password=settings.MYSQL_PASS, database=settings.MYSQL_DB,
        autocommit=True,
    )


@pytest.fixture
def cliente(app):
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


@pytest.fixture
def headers():
    token = create_access_token(
        sub="1", uid=1, scopes=["facturacion:cargar", "facturacion:leer"], role="admin",
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def datos_sinteticos():
    con = _conn()
    try:
        with con.cursor() as cur:
            for nro in (NRO_CIRUJANO, NRO_AYUDANTE):
                cur.execute(
                    "INSERT INTO listado_medico (NRO_SOCIO, estado_cuenta, hashed_password, conceps_espec, es_organizacion) "
                    "VALUES (%s, %s, %s, %s, 0)",
                    (nro, "activo", "x", '{"conceps": [], "espec": []}'),
                )
            cur.execute(
                "INSERT INTO facturacion "
                "(id_cliente, tipo_factura, nro_factura, tipo_factura_2, nro_factura_2, "
                " tipo_factura_3, nro_factura_3, periodo, cod_obr, fecha, fecha_envio, "
                " fecha_recep, importe, afip, usuario, estado, estado_doctor, version) "
                "VALUES (0, '', '', '', '', '', '', %s, %s, %s, %s, %s, 0, 'N', '1', 'C', 'C', 1)",
                (PERIODO_SEED, COD_OBRA_TEST, datetime.date(2020, 1, 1),
                 datetime.date(2020, 1, 1), datetime.date(2020, 1, 1)),
            )
        yield con
    finally:
        with con.cursor() as cur:
            cur.execute("DELETE FROM detalle_facturacion WHERE cod_obr = %s", (COD_OBRA_TEST,))
            cur.execute("DELETE FROM facturacion WHERE cod_obr = %s", (COD_OBRA_TEST,))
            cur.execute(
                "DELETE FROM listado_medico WHERE NRO_SOCIO IN (%s, %s)", (NRO_CIRUJANO, NRO_AYUDANTE),
            )
        con.close()


def _item(cod_medico, **extra) -> dict:
    return {
        "cod_medico": str(cod_medico), "cod_medico_ejecutor": None,
        "dni_paciente": None, "fecha_practica": None, "cod_clinica": None, "autorizacion": None,
        "cod_nomenclador": "999901", "via": None, "cantidad": 1, "sesion": 1, "tipo_calculo": "M",
        "honorarios": 0, "gastos": 0, "ayudante": 0, "porcentaje": 100, "grupo_equipo_id": None,
        **extra,
    }


def _filas(con, ids):
    with con.cursor() as cur:
        cur.execute(
            "SELECT id_detalle_prestaciones, grupo_equipo_id, tpo_funcion FROM detalle_facturacion "
            "WHERE id_detalle_prestaciones IN %s",
            (tuple(ids),),
        )
        return {r[0]: (r[1], r[2]) for r in cur.fetchall()}


@pytest.mark.parametrize("marca_ayudante", [
    {"rol": "ayudante"},  # front nuevo
    {"concepto_sin_precio": "A"},  # front de antes, sin rol
])
def test_equipo_en_cero_queda_enlazado(cliente, headers, datos_sinteticos, marca_ayudante):
    r = cliente.post(
        "/api/facturacion/prestaciones", headers=headers,
        json={"obra_social": COD_OBRA_TEST, "prestaciones": [
            _item(NRO_CIRUJANO), _item(NRO_AYUDANTE, **marca_ayudante),
        ]},
    )
    assert r.status_code == 201, r.text
    cabeza_id, ayudante_id = r.json()["ids"]

    filas = _filas(datos_sinteticos, [cabeza_id, ayudante_id])
    # El cirujano queda de cabeza aunque no cobre nada, y el ayudante apunta a él.
    assert filas[cabeza_id] == (cabeza_id, "H")
    assert filas[ayudante_id] == (cabeza_id, "A")

    r2 = cliente.get(f"/api/facturacion/prestaciones/{cabeza_id}", headers=headers)
    assert r2.status_code == 200, r2.text
    grupo = {p["id"]: p["tipo_prestador"] for p in r2.json()["grupo"]}
    assert grupo == {ayudante_id: "Ayudante"}


def test_editar_al_ayudante_en_cero_no_le_cambia_el_rol(cliente, headers, datos_sinteticos):
    r = cliente.post(
        "/api/facturacion/prestaciones", headers=headers,
        json={"obra_social": COD_OBRA_TEST, "prestaciones": [
            _item(NRO_CIRUJANO), _item(NRO_AYUDANTE, rol="ayudante"),
        ]},
    )
    assert r.status_code == 201, r.text
    cabeza_id, ayudante_id = r.json()["ids"]

    # Un PATCH que recotiza (el form manda los tres conceptos en 0) no lo vuelve 'H'.
    r2 = cliente.patch(
        f"/api/facturacion/prestaciones/{ayudante_id}", headers=headers,
        json={"honorarios": 0, "gastos": 0, "ayudante": 0, "porcentaje": 50},
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["tipo_prestador"] == "Ayudante"
    assert _filas(datos_sinteticos, [ayudante_id])[ayudante_id] == (cabeza_id, "A")
