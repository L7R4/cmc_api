"""`GET /api/reportes_nm/tabla_valores`: el resultado no cambia al optimizar.

Siembra una obra social sintética (con códigos propios `ZTV*`) que junta los
casos que deciden la variante ganadora y el orden —NE por especialidad, NE sin
especialidad con y sin "sin restricción", vigencias superpuestas, vía
laparoscópica de 7 y 10 niveles, descripción legacy— y compara la salida
completa contra `data/tabla_valores_golden.json`, capturada con la
implementación anterior (la que leía todo el historial en cada página).

Corre contra la base de desarrollo (ver `conftest.py`) y borra lo que siembra.
"""
import datetime
import json
from decimal import Decimal
from pathlib import Path

import pytest_asyncio
from sqlalchemy import delete, event, select, text

from app.db.models.nomenclador_cmc import (
    Galeno,
    HistorialPrecioCodigo,
    NomencladorCMC,
    NomencladorDescripcionLegacy,
    Valor,
)
from app.modules.mobile import routes as movil
from app.modules.nomenclador.routes_reportes import tabla_valores

OS = 9871
FECHA = datetime.date(2026, 6, 15)
GOLDEN = Path(__file__).parent / "data" / "tabla_valores_golden.json"

ENE = datetime.date(2026, 1, 1)
MAR = datetime.date(2026, 3, 1)

# El orden es el de Python ('B' antes que 'a'), no el de la collation de MySQL.
CODIGOS = [f"ZTV{n:02d}" for n in range(1, 11)] + ["ZTVB", "ZTVa"]


def _comp(concepto, subtotal, *, galeno: Galeno | None = None, cantidad="1"):
    return {
        "componente_id": {"Honorarios": 1, "Ayudante": 2, "Gastos": 3}[concepto],
        "concepto": concepto,
        "tipo": "calculable" if galeno else "fijo",
        "galeno_id": galeno.id if galeno else None,
        "galeno_codigo": galeno.codigo if galeno else None,
        "galeno_nivel": galeno.nivel if galeno else None,
        "cantidad": cantidad,
        "valor_unitario": str(galeno.valor_unitario if galeno else Decimal(subtotal)),
        "subtotal": subtotal,
    }


async def _limpiar(db):
    await db.rollback()
    await db.execute(delete(HistorialPrecioCodigo).where(HistorialPrecioCodigo.obra_social_nro == OS))
    await db.execute(delete(Valor).where(Valor.obra_social_nro == OS))
    await db.execute(delete(Galeno).where(Galeno.obra_social_nro == OS))
    await db.execute(delete(NomencladorDescripcionLegacy).where(
        NomencladorDescripcionLegacy.codigo.in_(CODIGOS)
    ))
    await db.execute(delete(NomencladorCMC).where(NomencladorCMC.codigo.in_(CODIGOS)))
    await db.commit()


async def sembrar(db) -> dict[str, int]:
    """Devuelve {codigo: nomenclador_id}."""
    ajena = (await db.execute(
        text("SELECT COUNT(*) FROM obras_sociales WHERE NRO_OBRASOCIAL = :os"), {"os": OS}
    )).scalar_one()
    assert not ajena, f"la O.S. {OS} existe en la base: elegí otro número de prueba"
    await _limpiar(db)

    noms = {c: NomencladorCMC(codigo=c, activo=True) for c in CODIGOS}
    db.add_all(noms.values())

    def galeno(codigo, nivel, unitario, hon=None, gas=None):
        g = Galeno(
            obra_social_nro=OS, codigo=codigo, nombre=codigo, nivel=nivel,
            vigencia_desde=ENE, valor_unitario=Decimal(unitario),
            unidades_honorarios=Decimal(hon) if hon else None,
            unidades_gastos=Decimal(gas) if gas else None,
        )
        db.add(g)
        return g

    adultos = {n: galeno("galeno_cirugia_adultos", n, f"{100 * n}.00", f"{10 * n}.00", f"{2 * n}.00")
               for n in range(1, 8)}
    infantil = {n: galeno("galeno_cirugia_infantil", n, f"{50 * n}.00") for n in range(1, 11)}
    await db.flush()

    async def precio(
        codigo, origen, comps, *, esp=None, desde=ENE, hasta=None, desc="auto", nivel=None,
        presupuesto=False, sin_restriccion=False, estado="activo", total=None,
    ):
        valor = Valor(
            obra_social_nro=OS, nomenclador_id=noms[codigo].id, origen=origen, codigo=codigo,
            especialidad_id_colegio=esp, vigencia_desde=desde, vigencia_hasta=hasta,
            descripcion=f"{codigo} {origen} {esp or 'gral'} {desde:%m}" if desc == "auto" else desc,
            nivel=nivel, por_presupuesto=presupuesto, estado=estado,
            sin_restriccion_especialidad=sin_restriccion,
        )
        db.add(valor)
        await db.flush()
        db.add(HistorialPrecioCodigo(
            nomenclador_id=noms[codigo].id, obra_social_nro=OS, origen=origen,
            especialidad_id_colegio=esp, vigencia_desde=desde, vigencia_hasta=hasta,
            precio_total=Decimal(total) if total else sum(Decimal(c["subtotal"]) for c in comps),
            valores_id=valor.id, componentes_snapshot=comps, motivo_cambio="carga_inicial",
        ))

    fijo = lambda importe: [_comp("Honorarios", importe)]  # noqa: E731

    # ZTV01: vigencia vieja abierta, vigente, vencida y futura.
    await precio("ZTV01", "NN", fijo("100.00"), desde=ENE, estado="cerrado")
    await precio("ZTV01", "NN", fijo("150.00"), desde=MAR, nivel=2)
    await precio("ZTV01", "NN", fijo("999.00"), desde=datetime.date(2026, 2, 1),
                 hasta=datetime.date(2026, 2, 28), estado="cerrado")
    await precio("ZTV01", "NN", fijo("888.00"), desde=datetime.date(2026, 9, 1))
    # ZTV02: NN + NE de tres especialidades.
    await precio("ZTV02", "NN", fijo("200.00"))
    await precio("ZTV02", "NE", fijo("210.00"), esp=901)
    await precio("ZTV02", "NE", fijo("220.00"), esp=902, desde=MAR)
    await precio("ZTV02", "NE", fijo("230.00"), esp=903)
    # ZTV03: NE sin especialidad de un código sin restricción: gana para cualquiera.
    await precio("ZTV03", "NN", fijo("300.00"))
    await precio("ZTV03", "NE", fijo("310.00"), sin_restriccion=True)
    # ZTV04: NE sin especialidad sin la marca: no aplica nunca.
    await precio("ZTV04", "NN", fijo("400.00"))
    await precio("ZTV04", "NE", fijo("410.00"))
    # ZTV05: sólo NE 901.
    await precio("ZTV05", "NE", fijo("500.00"), esp=901)
    # ZTV06: cirugía adultos, 7 niveles (vía L salta de nivel).
    await precio("ZTV06", "NN", [
        _comp("Honorarios", "3000.00", galeno=adultos[3], cantidad="10.0000"),
        _comp("Gastos", "1800.00", galeno=adultos[3], cantidad="6.0000"),
    ], nivel=3)
    # ZTV07: cirugía infantil, 10 niveles (vía L recarga 25%).
    await precio("ZTV07", "NN", [
        _comp("Honorarios", "200.00", galeno=infantil[4]), _comp("Gastos", "33.33"),
    ], nivel=4)
    # ZTV08: nivel tope, sin laparoscopía. ZTV09: otro código del mismo galeno que ZTV06.
    await precio("ZTV08", "NN", [_comp("Honorarios", "700.00", galeno=adultos[7])], nivel=7)
    await precio("ZTV09", "NN", [_comp("Honorarios", "900.00", galeno=adultos[3], cantidad="3.0000")])
    # ZTV10: sin descripción propia (usa la legacy); el total guardado no es la suma.
    await precio("ZTV10", "NN", fijo("150.00"), desc=None, total="155.00")
    db.add(NomencladorDescripcionLegacy(
        nomenclador_id=noms["ZTV10"].id, codigo="ZTV10", obra_social_nro=None,
        descripcion="Descripción legacy",
    ))
    await precio("ZTVB", "NN", fijo("0.00"), presupuesto=True, desc="")
    await precio("ZTVa", "NN", fijo("150.00"))
    await db.commit()
    return {c: n.id for c, n in noms.items()}


def _argumentos(**cambios) -> dict:
    return {
        "obra_social_nro": OS, "fecha": FECHA, "codigo": None, "especialidades": None,
        "orden": "codigo", "via": "T", "page": 1, "size": 500, **cambios,
    }


async def capturar(db, consultar, ids) -> dict:
    """Todos los escenarios, con los ids autoincrementales cambiados por algo estable."""
    galenos = {
        g.id: f"{g.codigo}/{g.nivel}"
        for g in (await db.execute(select(Galeno).where(Galeno.obra_social_nro == OS))).scalars()
    }

    def estable(item) -> dict:
        d = item.model_dump(mode="json")
        assert d.pop("nomenclador_id") == ids[d["codigo"]]
        for c in d["componentes"]:
            if c["galeno_id"] is not None:
                c["galeno_id"] = galenos[c["galeno_id"]]
        return d

    async def pedir(**cambios):
        return [estable(i) for i in await consultar(db=db, **_argumentos(**cambios))]

    salida: dict = {}
    for esp in (None, [901], [902, 901], [901, 902], [999]):
        for via in ("T", "L"):
            salida[f"codigo esp={esp} via={via}"] = await pedir(especialidades=esp, via=via)
    for esp in (None, [902, 901]):
        salida[f"valor esp={esp}"] = await pedir(especialidades=esp, orden="valor")
    for orden in ("codigo", "valor"):
        for page in (1, 2, 3, 4):
            salida[f"pagina {orden} {page}"] = [
                d["codigo"]
                for d in await pedir(especialidades=[901], orden=orden, page=page, size=5)
            ]
    salida["un codigo"] = await pedir(codigo="ZTV02", especialidades=[901])
    salida["un codigo legacy"] = await pedir(codigo="ZTV10")
    salida["codigo inexistente"] = await pedir(codigo="NOEXISTE")
    salida["fecha anterior"] = await pedir(fecha=datetime.date(2026, 2, 15))
    salida["fecha sin precios"] = await pedir(fecha=datetime.date(2020, 1, 1))
    return salida


def a_texto(salida: dict) -> str:
    """Un ítem por línea, para que un diff del golden se pueda leer."""
    bloques = []
    for clave, filas in salida.items():
        cuerpo = ",\n".join("  " + json.dumps(f, ensure_ascii=False, sort_keys=True) for f in filas)
        bloques.append(f"{json.dumps(clave)}: [\n{cuerpo}\n]" if filas else f"{json.dumps(clave)}: []")
    return "{\n" + ",\n".join(bloques) + "\n}\n"


@pytest_asyncio.fixture
async def ids(db):
    try:
        yield await sembrar(db)
    finally:
        await _limpiar(db)


async def test_mismo_resultado_que_antes(db, ids):
    esperado = json.loads(GOLDEN.read_text(encoding="utf-8"))
    obtenido = json.loads(a_texto(await capturar(db, tabla_valores, ids)))
    assert obtenido.keys() == esperado.keys()
    for escenario in esperado:
        assert obtenido[escenario] == esperado[escenario], escenario


async def test_las_consultas_no_crecen_con_la_pagina(db, ids):
    consultas: list[str] = []

    def anotar(_conn, _cursor, sentencia, *_):
        consultas.append(sentencia)

    motor = db.bind.sync_engine
    event.listen(motor, "before_cursor_execute", anotar)
    try:
        cuantas = {}
        for via in ("T", "L"):
            for size in (2, 500):
                consultas.clear()
                await tabla_valores(db=db, **_argumentos(especialidades=[901], via=via, size=size))
                cuantas[via, size] = len(consultas)
    finally:
        event.remove(motor, "before_cursor_execute", anotar)

    # Historial angosto, "sin restricción", historial de la página, valores y legacy.
    assert cuantas["T", 2] <= 5 and cuantas["T", 500] <= 5, cuantas
    # La vía L suma sus galenos y el nomenclador de cada familia, una vez cada uno.
    assert cuantas["L", 500] <= 5 + 6, cuantas


async def test_la_consulta_del_app_movil_responde(db, ids):
    """La ruta móvil llama a `tabla_valores` como función: tiene que pasarle todo, porque
    lo que omita llega como el `Query(...)` de la firma y no como su valor por defecto."""
    filas = await movil.tabla_valores(
        obra_social_nro=OS, codigo="ZTV02", especialidades=[901], db=db, _=None
    )
    assert [(f.codigo, f.origen, f.precio_total, f.via_aplicada) for f in filas] == [
        ("ZTV02", "NE", Decimal("210.00"), "T")
    ]
