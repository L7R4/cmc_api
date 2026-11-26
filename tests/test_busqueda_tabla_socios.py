"""Buscador de la TABLA DE SOCIOS (`criterio_tabla_socios`, usado por `GET /api/medicos/all?q=`).

Mismo criterio que el buscador de socio de la carga de prestaciones (`localSearch.ts`):
  - el primer campo que coincide define el grupo: Nº de socio > matrícula > nombre > documento
  - en cada campo: exacto > empieza con > contiene (y, en el nombre, «todas las palabras» al final)
  - desempate: el número del campo ganador, el nombre y el ID

Usa una tabla TEMPORAL con la forma de `listado_medico` y las collations del modelo (nombre/documento utf8_spanish2_ci).
"""
import pytest_asyncio
from sqlalchemy import Integer, String, column, select, table, text

from app.modules.medicos.busqueda import criterio_tabla_socios

T = table(
    "tmp_tabla_socios",
    column("ID", Integer), column("NRO_SOCIO", Integer), column("NOMBRE", String),
    column("MATRICULA_PROV", Integer), column("DOCUMENTO", String),
)

# (ID, NRO_SOCIO, NOMBRE, MATRICULA_PROV, DOCUMENTO). El ID coincide con la posición para leer los resultados.
FILAS = [
    (1, 3, "ABELENDA FERNANDO", 1713, "11111111"),
    (2, 30, "ZETA ANA", 500, "22222222"),
    (3, 31, "YANEZ LUIS", 501, "33333333"),
    (4, 300, "XIMENEZ JOSE", 600, "44444444"),
    (5, 13, "WALTER RAUL", 700, "55555555"),
    (6, 60, "TRES 3 HERMANOS", 800, "66666666"),   # «3» en el nombre
    (7, 61, "PINSKER RAUL", 3, "77777777"),        # matrícula exacta 3
    (8, 62, "PEREZ JUAN", 30, "88888888"),         # matrícula que empieza con 3
    (9, 64, "GOMEZ ANA", 1300, "99999999"),        # matrícula que contiene 3
    (10, 70, "ROMERO TOMAS", 1, "12345673"),       # documento que termina en 3
    (11, 71, "PEREZ", 2, "30000000"),              # documento que empieza con 3
    (12, 72, "JOSE PEREZ", 4, "0"),
    (13, 74, "JOSÉ SANCHEZ", 9, "A3B"),            # documento con letras
    (14, 75, "SANCHEZ DE LA ROSA JOSE", 8, "0"),
    (15, 0, "SIN NUMERO", 0, "0"),                 # los tres valen 0 «por defecto»
    (16, 76, "PEREZ", 5, "0"),                     # homónimo de ID 11: desempata el ID
    (17, 80, "NIÑO PEDRO", 10, "0"),
    (18, 81, "PEREZ DE JUAN", 11, "0"),            # tiene las dos palabras de «juan perez», en otro orden
]


@pytest_asyncio.fixture
async def socios(db):
    await db.execute(text(
        "CREATE TEMPORARY TABLE tmp_tabla_socios ("
        " ID INT, NRO_SOCIO INT, NOMBRE VARCHAR(40) CHARACTER SET utf8 COLLATE utf8_spanish2_ci,"
        " MATRICULA_PROV INT, DOCUMENTO VARCHAR(8) CHARACTER SET utf8 COLLATE utf8_spanish2_ci)"
    ))
    for f in FILAS:
        await db.execute(
            text("INSERT INTO tmp_tabla_socios VALUES (:i, :n, :nom, :m, :d)"),
            {"i": f[0], "n": f[1], "nom": f[2], "m": f[3], "d": f[4]},
        )
    yield db
    await db.execute(text("DROP TEMPORARY TABLE IF EXISTS tmp_tabla_socios"))


async def _buscar(db, texto, *, skip=0, limit=None):
    c = criterio_tabla_socios(
        texto, id_=T.c.ID, nro=T.c.NRO_SOCIO, nombre=T.c.NOMBRE, matricula=T.c.MATRICULA_PROV, documento=T.c.DOCUMENTO,
    )
    assert c is not None
    q = select(T.c.ID).where(c.condicion).order_by(*c.orden).offset(skip)
    if limit:
        q = q.limit(limit)
    return list((await db.execute(q)).scalars().all())


def test_sin_texto_no_hay_criterio():
    assert criterio_tabla_socios(None) is None
    assert criterio_tabla_socios("") is None
    assert criterio_tabla_socios("   ") is None


async def test_numero_socio_antes_que_matricula_antes_que_nombre_antes_que_documento(socios):
    # «3»: Nº 3 · empiezan con 3 (30, 31, 300) · contiene (13) · matrícula 3 · empieza (30) · contiene (1300, 1713)
    #      · nombre «TRES 3 HERMANOS» · documento que empieza (30000000), que contiene (A3B y …3, por nombre)
    assert await _buscar(socios, "3") == [1, 2, 3, 4, 5, 7, 8, 9, 6, 11, 13, 10]


async def test_exacto_empieza_contiene_en_el_numero_de_socio(socios):
    # «60»: el Nº 60 y, después, la matrícula 600 del socio 300 (el Nº manda sobre la matrícula).
    assert await _buscar(socios, "60") == [6, 4]


async def test_matricula_sola(socios):
    assert await _buscar(socios, "1713") == [1]
    assert await _buscar(socios, "500") == [2]


async def test_texto_nombre_exacto_empieza_contiene_y_palabras_sueltas(socios):
    # «perez»: exactos (11, 16: desempata el ID) · empieza (18 «PEREZ DE JUAN», 8 «PEREZ JUAN», por nombre) · contiene (12)
    assert await _buscar(socios, "perez") == [11, 16, 18, 8, 12]


async def test_palabras_en_cualquier_orden_van_al_final_del_nombre(socios):
    # «juan perez» no es substring de ningún nombre, pero 18 y 8 tienen las dos palabras.
    assert await _buscar(socios, "juan perez") == [18, 8]


async def test_no_distingue_mayusculas_ni_acentos(socios):
    assert await _buscar(socios, "jose sanchez") == [13, 14]
    assert await _buscar(socios, "JOSÉ SANCHEZ") == [13, 14]


async def test_documento_es_el_ultimo_campo(socios):
    assert await _buscar(socios, "12345673") == [10]
    assert await _buscar(socios, "a3b") == [13]


async def test_un_texto_no_busca_en_numero_ni_matricula(socios):
    assert await _buscar(socios, "ana") == [9, 2]  # por nombre: GOMEZ ANA, ZETA ANA


async def test_cero_no_trae_los_vacios(socios):
    # Nº de socio, matrícula y documento valen 0 por defecto: «0» sólo trae lo que tiene un 0 de verdad.
    ids = await _buscar(socios, "0")
    assert 15 not in ids
    assert 12 not in ids and 14 not in ids  # documento "0": vacío


async def test_comodines_se_toman_literal(socios):
    assert await _buscar(socios, "%") == []
    assert await _buscar(socios, "_") == []


async def test_nada_que_coincida(socios):
    assert await _buscar(socios, "qqqq") == []
    assert await _buscar(socios, "99999999999") == []


async def test_paginacion_estable_con_homonimos(socios):
    todo = await _buscar(socios, "perez")
    paginas = []
    for skip in range(len(todo)):
        paginas += await _buscar(socios, "perez", skip=skip, limit=1)
    assert paginas == todo
