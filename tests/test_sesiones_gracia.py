"""Ventana de gracia del refresh: un request cortado no tira la sesión.

Antes, el navegador que no recibía la respuesta de `/auth/refresh` volvía a
mandar el token ya rotado, eso contaba como robo y se revocaban todas las
sesiones del usuario. Ahora, durante `REFRESH_GRACE_SECONDS` se le devuelve el
mismo sucesor.

Contra la base de desarrollo, con un socio sintético que se borra al terminar.
"""
import asyncio
from datetime import datetime, timedelta, timezone

import pymysql
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.auth import sessions
from app.core.config import settings
from app.core.passwords import hash_password
from app.core.security import decode_token
from app.db.models import ListadoMedico, RefreshToken

NRO_SOCIO = 999970201
PASSWORD = "Gracia-Refresh-2026"


def _ahora() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _conn():
    return pymysql.connect(
        host=settings.MYSQL_HOST, port=settings.MYSQL_PORT or 3306,
        user=settings.MYSQL_USER, password=settings.MYSQL_PASS, database=settings.MYSQL_DB,
        autocommit=True,
    )


def _borrar(con) -> None:
    with con.cursor() as cur:
        cur.execute("SELECT ID FROM listado_medico WHERE NRO_SOCIO = %s", (NRO_SOCIO,))
        for (i,) in cur.fetchall():
            cur.execute("DELETE FROM user_role WHERE user_id = %s", (i,))
            cur.execute("DELETE FROM refresh_tokens WHERE user_id = %s", (i,))
            cur.execute("DELETE FROM listado_medico WHERE ID = %s", (i,))


@pytest.fixture
def cuenta():
    """(conexión, ID) de un socio activo con rol médico."""
    con = _conn()
    _borrar(con)
    try:
        with con.cursor() as cur:
            cur.execute(
                "INSERT INTO listado_medico (NRO_SOCIO, estado_cuenta, hashed_password, conceps_espec) "
                "VALUES (%s, 'activo', %s, %s)",
                (NRO_SOCIO, hash_password(PASSWORD), '{"conceps": [], "espec": []}'),
            )
            medico_id = cur.lastrowid
            cur.execute(
                "INSERT INTO user_role (user_id, role_id) SELECT %s, id FROM roles WHERE name = 'medico'",
                (medico_id,),
            )
        yield con, medico_id
    finally:
        _borrar(con)
        con.close()


@pytest_asyncio.fixture
async def otra_sesion():
    """Abre sesiones de base independientes, como las de dos requests distintos."""
    engine = create_async_engine(settings.MYSQL_URL, poolclass=NullPool)
    abiertas: list[AsyncSession] = []

    def abrir() -> AsyncSession:
        abiertas.append(AsyncSession(engine, expire_on_commit=False))
        return abiertas[-1]

    yield abrir
    for s in abiertas:
        await s.close()
    await engine.dispose()


async def _medico(db: AsyncSession) -> ListadoMedico:
    return (await db.execute(
        select(ListadoMedico).where(ListadoMedico.NRO_SOCIO == NRO_SOCIO)
    )).scalar_one()


async def _emitir(abrir) -> str:
    db = abrir()
    return decode_token(await sessions.emitir_refresh(db, await _medico(db), origen="web"))["jti"]


async def _rotar(abrir, jti: str) -> str:
    """Un request de refresh: sesión propia; devuelve el jti que se entrega."""
    db = abrir()
    medico = await _medico(db)
    try:
        token = await sessions.rotar_refresh(db, medico, jti, origen="web")
    finally:
        await db.close()
    return decode_token(token)["jti"]


def _sesiones(con, medico_id: int) -> dict[str, tuple]:
    """{jti: (motivo de revocación | None, sucesor)}"""
    with con.cursor() as cur:
        cur.execute(
            "SELECT jti, revoked_reason, replaced_by FROM refresh_tokens WHERE user_id = %s",
            (medico_id,),
        )
        return {jti: (motivo, sucesor) for jti, motivo, sucesor in cur.fetchall()}


def _vivas(con, medico_id: int) -> list[str]:
    return [j for j, (motivo, _) in _sesiones(con, medico_id).items() if motivo is None]


def _corte(con, medico_id: int):
    with con.cursor() as cur:
        cur.execute("SELECT tokens_valid_from FROM listado_medico WHERE ID = %s", (medico_id,))
        return cur.fetchone()[0]


def _envejecer(con, jti: str, segundos: int) -> None:
    with con.cursor() as cur:
        cur.execute(
            "UPDATE refresh_tokens SET revoked_at = %s WHERE jti = %s",
            (_ahora() - timedelta(seconds=segundos), jti),
        )


async def _esperar_reuso(abrir, con, medico_id: int, jti: str) -> None:
    with pytest.raises(sessions.SesionInvalida) as e:
        await _rotar(abrir, jti)
    assert e.value.codigo == "refresh_reusado"
    assert _vivas(con, medico_id) == []
    assert _corte(con, medico_id) is not None


@pytest.fixture(autouse=True)
def _ventana(monkeypatch):
    monkeypatch.setattr(settings, "REFRESH_GRACE_SECONDS", 60)


async def test_refresh_normal(cuenta, otra_sesion):
    con, uid = cuenta
    t0 = await _emitir(otra_sesion)
    t1 = await _rotar(otra_sesion, t0)

    assert t1 != t0
    assert _sesiones(con, uid) == {t0: ("rotacion", t1), t1: (None, None)}


async def test_repetido_dentro_de_la_ventana(cuenta, otra_sesion):
    con, uid = cuenta
    t0 = await _emitir(otra_sesion)
    t1 = await _rotar(otra_sesion, t0)
    _envejecer(con, t0, 50)

    assert await _rotar(otra_sesion, t0) == t1
    assert await _rotar(otra_sesion, t0) == t1  # las veces que haga falta
    assert _sesiones(con, uid) == {t0: ("rotacion", t1), t1: (None, None)}
    assert _corte(con, uid) is None

    t2 = await _rotar(otra_sesion, t1)  # la sesión sigue como si nada
    assert _vivas(con, uid) == [t2]


async def test_fuera_de_la_ventana(cuenta, otra_sesion):
    con, uid = cuenta
    t0 = await _emitir(otra_sesion)
    otro_dispositivo = await _emitir(otra_sesion)
    await _rotar(otra_sesion, t0)
    _envejecer(con, t0, 90)

    await _esperar_reuso(otra_sesion, con, uid, t0)
    assert _sesiones(con, uid)[otro_dispositivo][0] == "reuso_detectado"


async def test_ventana_en_cero_la_apaga(cuenta, otra_sesion, monkeypatch):
    con, uid = cuenta
    monkeypatch.setattr(settings, "REFRESH_GRACE_SECONDS", 0)
    t0 = await _emitir(otra_sesion)
    await _rotar(otra_sesion, t0)

    await _esperar_reuso(otra_sesion, con, uid, t0)


async def test_sucesor_ya_usado_no_tiene_gracia(cuenta, otra_sesion):
    con, uid = cuenta
    t0 = await _emitir(otra_sesion)
    t1 = await _rotar(otra_sesion, t0)
    await _rotar(otra_sesion, t1)

    await _esperar_reuso(otra_sesion, con, uid, t0)


async def test_revocado_por_logout(cuenta, otra_sesion):
    con, uid = cuenta
    t0 = await _emitir(otra_sesion)
    otro_dispositivo = await _emitir(otra_sesion)
    await sessions.revocar_por_jti(otra_sesion(), t0, motivo="logout")
    assert _vivas(con, uid) == [otro_dispositivo]

    await _esperar_reuso(otra_sesion, con, uid, t0)


async def test_logout_con_el_token_recien_rotado_cierra_el_sucesor(cuenta, otra_sesion):
    con, uid = cuenta
    t0 = await _emitir(otra_sesion)
    t1 = await _rotar(otra_sesion, t0)
    await sessions.revocar_por_jti(otra_sesion(), t0, motivo="logout")
    assert _sesiones(con, uid)[t1][0] == "logout"

    await _esperar_reuso(otra_sesion, con, uid, t0)


@pytest.mark.parametrize("motivo", ["cambio_password", "reuso_detectado", "cambio_permisos"])
async def test_despues_de_cerrar_todas_no_hay_gracia(cuenta, otra_sesion, motivo):
    con, uid = cuenta
    t0 = await _emitir(otra_sesion)
    await _rotar(otra_sesion, t0)
    await sessions.revocar_sesiones(otra_sesion(), uid, motivo=motivo)

    await _esperar_reuso(otra_sesion, con, uid, t0)


async def test_dos_refresh_simultaneos(cuenta, otra_sesion):
    con, uid = cuenta
    token = await _emitir(otra_sesion)

    for _ in range(5):
        pedidos = []
        for _i in range(2):
            db = otra_sesion()
            # Como en la ruta: el usuario se lee antes, así cada request ya tiene
            # abierta su transacción cuando intenta rotar.
            pedidos.append((db, await _medico(db)))

        async def refrescar(db, medico):
            try:
                return decode_token(
                    await sessions.rotar_refresh(db, medico, token, origen="web")
                )["jti"]
            finally:
                await db.close()

        a, b = await asyncio.gather(*(refrescar(*p) for p in pedidos))

        assert a == b != token
        assert _vivas(con, uid) == [a]
        assert _corte(con, uid) is None
        token = a


@pytest.fixture(scope="module")
def cliente_modulo(app):
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


def test_por_http_la_respuesta_perdida_no_desloguea(cuenta, cliente_modulo):
    con, uid = cuenta
    cliente = cliente_modulo
    cliente.cookies.clear()
    r = cliente.post("/auth/login", json={"nro_socio": NRO_SOCIO, "password": PASSWORD})
    assert r.status_code == 200, r.text
    viejo = cliente.cookies.get("refresh_token")
    csrf = cliente.cookies.get("csrf_token")

    def refrescar_con_la_cookie_vieja():
        cliente.cookies.clear()
        return cliente.post("/auth/refresh", headers={
            "Cookie": f"refresh_token={viejo}; csrf_token={csrf}", "X-CSRF-Token": csrf,
        })

    primero = refrescar_con_la_cookie_vieja()
    assert primero.status_code == 200, primero.text
    segundo = refrescar_con_la_cookie_vieja()  # el navegador nunca recibió `primero`
    assert segundo.status_code == 200, segundo.text

    jtis = {decode_token(r.cookies["refresh_token"])["jti"] for r in (primero, segundo)}
    assert jtis == set(_vivas(con, uid))
    assert _corte(con, uid) is None

    _envejecer(con, decode_token(viejo)["jti"], 90)
    tarde = refrescar_con_la_cookie_vieja()
    assert tarde.status_code == 401
    assert tarde.json()["detail"] == "refresh_reusado"
    assert _vivas(con, uid) == []
    cliente.cookies.clear()
