"""Copiar precios de una obra social a otra (`nomenclador/copiar_os.py`).

Todo sintético: dos obras sociales y códigos de catálogo con números fuera de rango, creados en la
sesión del test, que nunca commitea y se revierte sola.
"""
import datetime
from decimal import Decimal

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import func, select

from app.auth.scopes import Scope
from app.db.models.catalogs import Especialidad, ObrasSociales
from app.db.models.nomenclador_cmc import (
    CodigoObraSocial, DocumentacionCodigoMedico, Galeno, HistorialPrecioCodigo, NomencladorCMC, Valor,
    ValorComponente, ValorEspecialidad,
)
from app.modules.nomenclador import copiar_os, routes_copiar_os, service
from app.modules.nomenclador.schemas_copiar_os import CopiarOSAplicarIn, CopiarOSIn

ORIGEN, DESTINO = 990_201, 990_202
ENE25 = datetime.date(2025, 1, 1)
JUN25 = datetime.date(2025, 6, 1)
ENE26 = datetime.date(2026, 1, 1)
GALENO = "galeno_prueba_copia"
SOCIO = 990_777


@pytest_asyncio.fixture
async def s(db, monkeypatch):
    monkeypatch.setattr(db, "commit", db.flush)
    for nro in (ORIGEN, DESTINO):
        db.add(ObrasSociales(NRO_OBRASOCIAL=nro, OBRA_SOCIAL=f"PRUEBA COPIA {nro}", cuit="0",
                             activo=True, documentacion_digital=nro == ORIGEN))
    await db.flush()
    return db


# ─── Armado ──────────────────────────────────────────────────────────────────

async def _especialidades(db) -> tuple[int, int]:
    ids = list((await db.execute(
        select(Especialidad.ID_COLEGIO_ESPE).where(Especialidad.ID_COLEGIO_ESPE > 0)
        .order_by(Especialidad.ID_COLEGIO_ESPE).limit(2)
    )).scalars())
    if len(ids) < 2:
        pytest.skip("la base no tiene especialidades")
    return ids[0], ids[1]


async def _codigo(db, codigo: str, categoria: str = "Practica") -> NomencladorCMC:
    n = NomencladorCMC(codigo=codigo, descripcion=f"PRUEBA {codigo}", categoria=categoria)
    db.add(n)
    await db.flush()
    return n


async def _galeno(db, os_nro: int, valor, desde=ENE25, *, codigo=GALENO, nivel=None, **extra) -> Galeno:
    g = Galeno(obra_social_nro=os_nro, codigo=codigo, nombre="Galeno de prueba", nivel=nivel,
               vigencia_desde=desde, valor_unitario=Decimal(valor), **extra)
    db.add(g)
    await db.flush()
    return g


async def _par(db, os_nro: int, nom: NomencladorCMC, esps=(), **cfg) -> CodigoObraSocial:
    datos = {"descripcion": nom.descripcion, "categoria": "Practica", **cfg}
    par = CodigoObraSocial(obra_social_nro=os_nro, nomenclador_id=nom.id, codigo=nom.codigo, **datos)
    db.add(par)
    for e in esps:
        db.add(ValorEspecialidad(obra_social_nro=os_nro, codigo=nom.codigo, especialidad_id_colegio=e))
    await db.flush()
    return par


async def _precio(db, os_nro: int, nom: NomencladorCMC, *, fijo=None, galeno: Galeno = None,
                  cantidad=10, desde=ENE25, esp=None, origen="NE", coseguro=0) -> int:
    comp = (
        {"concepto": "Honorarios", "galeno_id": galeno.id, "cantidad": Decimal(cantidad),
         "valor_unitario": None, "orden": 0}
        if galeno else
        {"concepto": "Honorarios", "galeno_id": None, "cantidad": Decimal(0),
         "valor_unitario": Decimal(fijo), "orden": 0}
    )
    par = await db.scalar(select(CodigoObraSocial).where(
        CodigoObraSocial.obra_social_nro == os_nro, CodigoObraSocial.nomenclador_id == nom.id))
    ids = await service.persistir_valores_en_bloque(db, [({
        "obra_social_nro": os_nro, "nomenclador_id": nom.id, "origen": origen, "codigo": nom.codigo,
        "descripcion": par.descripcion if par else nom.descripcion, "categoria": "Practica",
        "especialidad_id_colegio": esp, "vigencia_desde": desde, "coseguro": Decimal(coseguro),
        "sin_restriccion_especialidad": bool(par and par.sin_restriccion_especialidad),
    }, [comp])], motivo="carga_inicial")
    return next(iter(ids.values()))


async def _origen(db):
    """Origen con un galeno y tres códigos: precio fijo, por galeno y por especialidad con
    documentación digital «solo»."""
    e1, e2 = await _especialidades(db)
    c1, c2, c3 = [await _codigo(db, c) for c in ("999901", "999902", "999903")]
    g = await _galeno(db, ORIGEN, 100, precio_por_nivel=False)
    await _par(db, ORIGEN, c1, sin_restriccion_especialidad=True, cantidad_ayudantes=1,
               requiere_autorizacion=True, complejidad="alta", observacion="nota")
    await _par(db, ORIGEN, c2, sin_restriccion_especialidad=True)
    p3 = await _par(db, ORIGEN, c3, esps=(e1, e2), requiere_documentacion=True,
                    documentacion_alcance="solo")
    db.add(DocumentacionCodigoMedico(codigo_os_id=p3.id, nro_socio=SOCIO))
    await db.flush()
    await _precio(db, ORIGEN, c1, fijo=1000, coseguro=50)
    await _precio(db, ORIGEN, c2, galeno=g)
    await _precio(db, ORIGEN, c3, fijo=3000, esp=e1)
    await _precio(db, ORIGEN, c3, fijo=3300, esp=e2)
    return (c1, c2, c3), g, (e1, e2)


def _in(valores=True, nomencladores=True, **kw) -> CopiarOSIn:
    return CopiarOSIn(origen_obra_social_nro=ORIGEN, destino_obra_social_nro=DESTINO,
                      valores=valores, nomencladores=nomencladores, **kw)


def _aplicar(valores=True, nomencladores=True, sobrescribir=(), **kw) -> CopiarOSAplicarIn:
    return CopiarOSAplicarIn(origen_obra_social_nro=ORIGEN, destino_obra_social_nro=DESTINO,
                             valores=valores, nomencladores=nomencladores,
                             sobrescribir=list(sobrescribir), **kw)


def _bloque(previa, paso):
    return next(b for b in previa.bloques if b.paso == paso)


def _paso(res, paso):
    return next(p for p in res.pasos if p.paso == paso)


def _claves(previa) -> list[str]:
    return [c.clave for b in previa.bloques for c in b.conflictos]


async def _cuentas(db) -> list[int]:
    out = []
    for modelo in (Galeno, CodigoObraSocial, Valor, HistorialPrecioCodigo, ValorEspecialidad):
        out.append(await db.scalar(select(func.count()).select_from(modelo)
                                   .where(modelo.obra_social_nro == DESTINO)))
    out.append(await db.scalar(select(func.count()).select_from(DocumentacionCodigoMedico)))
    return out


async def _activos(db, nom: NomencladorCMC, os_nro=DESTINO) -> list[Valor]:
    return list((await db.execute(select(Valor).where(
        Valor.obra_social_nro == os_nro, Valor.nomenclador_id == nom.id, Valor.estado == "activo",
    ).order_by(Valor.especialidad_id_colegio).execution_options(populate_existing=True))).scalars())


async def _historial(db, nom: NomencladorCMC) -> list[tuple]:
    return [(h.vigencia_desde, h.vigencia_hasta, h.precio_total) for h in (await db.execute(
        select(HistorialPrecioCodigo).where(
            HistorialPrecioCodigo.obra_social_nro == DESTINO,
            HistorialPrecioCodigo.nomenclador_id == nom.id,
        ).order_by(HistorialPrecioCodigo.vigencia_desde).execution_options(populate_existing=True)
    )).scalars()]


async def _par_destino(db, nom) -> CodigoObraSocial:
    return await db.scalar(select(CodigoObraSocial).where(
        CodigoObraSocial.obra_social_nro == DESTINO, CodigoObraSocial.nomenclador_id == nom.id,
    ).execution_options(populate_existing=True))


async def _doc_habilitada(db) -> bool:
    return bool(await db.scalar(select(ObrasSociales.documentacion_digital).where(
        ObrasSociales.NRO_OBRASOCIAL == DESTINO)))


# ─── Destino vacío ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_la_vista_previa_no_escribe(s):
    await _origen(s)
    antes = await _cuentas(s)
    previa = await copiar_os.previsualizar(s, _in(habilitar_documentacion=True))
    assert not s.new and not s.dirty and not s.deleted
    assert await _cuentas(s) == antes and not await _doc_habilitada(s)
    assert _bloque(previa, "galenos").nuevos == 1
    assert _bloque(previa, "codigos").nuevos == 3
    assert _bloque(previa, "valores").nuevos == 4        # cuenta con los galenos y altas por venir
    assert _claves(previa) == [] and _bloque(previa, "valores").omitidos == []


@pytest.mark.asyncio
async def test_copia_completa_a_un_destino_vacio(s):
    (c1, c2, c3), _, (e1, e2) = await _origen(s)
    res = await copiar_os.aplicar(s, _aplicar(), "1")
    assert [(p.paso, p.estado, p.creados) for p in res.pasos] == [
        ("galenos", "ok", 1), ("codigos", "ok", 3), ("valores", "ok", 4)]

    p1 = await _par_destino(s, c1)
    assert (p1.cantidad_ayudantes, p1.requiere_autorizacion, p1.complejidad, p1.observacion,
            p1.sin_restriccion_especialidad, p1.estado) == (1, True, "alta", "nota", True, "activo")
    [v1] = await _activos(s, c1)
    assert (v1.vigencia_desde, v1.coseguro, v1.cantidad_ayudantes) == (ENE25, Decimal("50.00"), 1)
    assert await _historial(s, c2) == [(ENE25, None, Decimal("1000.00"))]
    assert [v.especialidad_id_colegio for v in await _activos(s, c3)] == [e1, e2]
    habilitadas = await service.especialidades_habilitadas_de(s, c3.codigo, DESTINO)
    assert habilitadas == {e1, e2}

    # Sin documentación digital en el destino, esa configuración no se copia y se avisa.
    assert not (await _par_destino(s, c3)).requiere_documentacion and not await _doc_habilitada(s)
    previa = await copiar_os.previsualizar(s, _in())
    assert any("documentación digital" in a for a in previa.avisos)
    # Segunda vez: ya está todo igual.
    assert _claves(previa) == [] and all(b.nuevos == 0 for b in previa.bloques)
    assert _bloque(previa, "valores").iguales == 4 and _bloque(previa, "codigos").iguales == 3


@pytest.mark.asyncio
async def test_habilitar_documentacion_copia_la_configuracion(s):
    (_, _, c3), _, _ = await _origen(s)
    res = await copiar_os.aplicar(s, _aplicar(valores=False, habilitar_documentacion=True), "1")
    assert res.documentacion_habilitada and await _doc_habilitada(s)
    p3 = await _par_destino(s, c3)
    assert p3.requiere_documentacion and p3.documentacion_alcance == "solo"
    assert list((await s.execute(select(DocumentacionCodigoMedico.nro_socio).where(
        DocumentacionCodigoMedico.codigo_os_id == p3.id))).scalars()) == [SOCIO]


# ─── Cada opción por separado ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_solo_valores_fijos_da_de_alta_sus_codigos(s):
    """Con «Valores fijos» solo, los códigos de esos precios se dan de alta con su configuración;
    el calculado (c2) y los galenos quedan afuera."""
    (c1, c2, c3), _, (e1, e2) = await _origen(s)
    previa = await copiar_os.previsualizar(s, _in(nomencladores=False))
    assert [b.paso for b in previa.bloques] == ["codigos", "valores"]
    assert (_bloque(previa, "codigos").nuevos, _bloque(previa, "valores").nuevos) == (2, 3)
    assert _bloque(previa, "valores").omitidos == []
    assert previa.documentacion.codigos_origen == 1

    res = await copiar_os.aplicar(
        s, _aplicar(nomencladores=False, habilitar_documentacion=True), "1")
    assert [(p.paso, p.estado, p.creados) for p in res.pasos] == [
        ("codigos", "ok", 2), ("valores", "ok", 3)]
    p1 = await _par_destino(s, c1)
    assert (p1.cantidad_ayudantes, p1.requiere_autorizacion, p1.complejidad) == (1, True, "alta")
    assert await service.especialidades_habilitadas_de(s, c3.codigo, DESTINO) == {e1, e2}
    assert (await _par_destino(s, c3)).requiere_documentacion and await _doc_habilitada(s)
    assert await _par_destino(s, c2) is None and await _activos(s, c2) == []
    assert await s.scalar(select(func.count()).select_from(Galeno).where(Galeno.obra_social_nro == DESTINO)) == 0


@pytest.mark.asyncio
async def test_cada_opcion_copia_su_modalidad(s):
    """«Valores fijos» lleva los fijos y los por presupuesto; «Galenos / nomencladores», los
    calculados por galeno."""
    (c1, c2, c3), _, _ = await _origen(s)
    c4 = await _codigo(s, "999904")
    for nom in (c1, c2, c4):
        await _par(s, DESTINO, nom, sin_restriccion_especialidad=True)
    await _par(s, ORIGEN, c4, sin_restriccion_especialidad=True)
    await service.persistir_valores_en_bloque(s, [({
        "obra_social_nro": ORIGEN, "nomenclador_id": c4.id, "origen": "NE", "codigo": c4.codigo,
        "vigencia_desde": ENE25, "por_presupuesto": True, "sin_restriccion_especialidad": True,
    }, [{"concepto": "Honorarios", "galeno_id": None, "cantidad": Decimal(0),
         "valor_unitario": Decimal(0), "orden": 0}])], motivo="carga_inicial")

    res = await copiar_os.aplicar(s, _aplicar(nomencladores=False), "1")
    assert [p.paso for p in res.pasos] == ["codigos", "valores"]
    assert len(await _activos(s, c1)) == 1 and await _activos(s, c2) == []
    assert len(await _activos(s, c3)) == 2
    [presupuesto] = await _activos(s, c4)
    assert presupuesto.por_presupuesto
    assert await s.scalar(select(func.count()).select_from(Galeno).where(Galeno.obra_social_nro == DESTINO)) == 0

    res = await copiar_os.aplicar(s, _aplicar(valores=False), "1")
    assert _paso(res, "valores").creados == 1 and _paso(res, "valores").iguales == 0
    assert len(await _activos(s, c2)) == 1 and len(await _activos(s, c3)) == 2


@pytest.mark.asyncio
async def test_calculado_sin_galeno_en_el_destino_se_informa(s):
    (_, c2, _), _, _ = await _origen(s)
    for nivel in (1, 2):  # mismo galeno pero nivelado: no se puede copiar el del origen
        await _galeno(s, DESTINO, 70, nivel=nivel)
    res = await copiar_os.aplicar(s, _aplicar(valores=False), "1")
    assert any(GALENO in o.motivo and c2.codigo in o.codigos[0]
               for o in _paso(res, "valores").omitidos)
    assert await _activos(s, c2) == []


# ─── Conflictos ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_saltear_no_toca_y_sobrescribir_cierra_y_crea(s):
    (c1, _, _), _, _ = await _origen(s)
    await _par(s, DESTINO, c1, sin_restriccion_especialidad=True, cantidad_ayudantes=1,
               requiere_autorizacion=True, complejidad="alta", observacion="nota")
    viejo = await _precio(s, DESTINO, c1, fijo=800, desde=datetime.date(2024, 1, 1))

    previa = await copiar_os.previsualizar(s, _in(nomencladores=False))
    [conflicto] = _bloque(previa, "valores").conflictos
    assert conflicto.bloqueo is None and conflicto.sugerido
    precio = next(c for c in conflicto.cambios if c.campo == "Precio")
    assert (precio.origen, precio.destino) == ("$ 1.000,00", "$ 800,00")

    res = await copiar_os.aplicar(s, _aplicar(nomencladores=False), "1")
    assert _paso(res, "valores").salteados == 1
    assert [v.id for v in await _activos(s, c1)] == [viejo]

    res = await copiar_os.aplicar(
        s, _aplicar(nomencladores=False, sobrescribir=[conflicto.clave]), "1")
    assert _paso(res, "valores").actualizados == 1
    [nuevo] = await _activos(s, c1)
    assert nuevo.id != viejo and nuevo.vigencia_desde == ENE25 and nuevo.coseguro == Decimal("50.00")
    anterior = await s.get(Valor, viejo, populate_existing=True)
    assert (anterior.estado, anterior.vigencia_hasta) == ("cerrado", datetime.date(2024, 12, 31))
    assert await _historial(s, c1) == [
        (datetime.date(2024, 1, 1), datetime.date(2024, 12, 31), Decimal("800.00")),
        (ENE25, None, Decimal("1000.00")),
    ]


@pytest.mark.asyncio
async def test_no_invierte_fechas_y_la_vigencia_nueva_lo_resuelve(s):
    (c1, _, _), _, _ = await _origen(s)
    await _par(s, DESTINO, c1, sin_restriccion_especialidad=True)
    await _precio(s, DESTINO, c1, fijo=800, desde=JUN25)

    # Con la vigencia del origen (enero) y con una nueva igual a la del destino: bloqueado.
    for kw in ({}, {"vigencia_modo": "nueva", "vigencia": JUN25}):
        previa = await copiar_os.previsualizar(s, _in(nomencladores=False, **kw))
        [conflicto] = _bloque(previa, "valores").conflictos
        assert conflicto.bloqueo and "01/06/2025" in conflicto.bloqueo
        res = await copiar_os.aplicar(
            s, _aplicar(nomencladores=False, sobrescribir=[conflicto.clave], **kw), "1")
        assert _paso(res, "valores").actualizados == 0
        [v] = await _activos(s, c1)
        assert v.vigencia_desde == JUN25 and len(await _historial(s, c1)) == 1

    nueva = {"vigencia_modo": "nueva", "vigencia": ENE26}
    previa = await copiar_os.previsualizar(s, _in(nomencladores=False, **nueva))
    [conflicto] = _bloque(previa, "valores").conflictos
    assert conflicto.bloqueo is None
    await copiar_os.aplicar(
        s, _aplicar(nomencladores=False, sobrescribir=[conflicto.clave], **nueva), "1")
    [v] = await _activos(s, c1)
    assert v.vigencia_desde == ENE26
    assert (await _historial(s, c1))[0][:2] == (JUN25, datetime.date(2025, 12, 31))


@pytest.mark.asyncio
async def test_vigencia_nueva_en_un_destino_vacio(s):
    (_, c2, _), _, _ = await _origen(s)
    await copiar_os.aplicar(s, _aplicar(vigencia_modo="nueva", vigencia=ENE26), "1")
    g = await s.scalar(select(Galeno).where(Galeno.obra_social_nro == DESTINO))
    assert g.vigencia_desde == ENE26 and g.vigencia_hasta is None
    [v] = await _activos(s, c2)
    assert v.vigencia_desde == ENE26


@pytest.mark.asyncio
async def test_la_configuracion_del_codigo_del_origen_se_aplica_siempre(s):
    (c1, _, _), _, _ = await _origen(s)
    await _par(s, DESTINO, c1, sin_restriccion_especialidad=True, cantidad_ayudantes=2,
               descripcion="OTRA")
    await _precio(s, DESTINO, c1, fijo=1000, coseguro=50)

    previa = await copiar_os.previsualizar(s, _in(valores=False))
    bloque = _bloque(previa, "codigos")
    assert (bloque.actualizan, bloque.conflictos) == (1, [])

    res = await copiar_os.aplicar(s, _aplicar(valores=False), "1")   # sin elegir nada
    assert (_paso(res, "codigos").actualizados, _paso(res, "codigos").salteados) == (1, 0)
    p1 = await _par_destino(s, c1)
    assert (p1.descripcion, p1.cantidad_ayudantes, p1.complejidad) == ("PRUEBA 999901", 1, "alta")
    [v] = await _activos(s, c1)                       # el precio activo sigue los datos del código
    assert (v.descripcion, v.cantidad_ayudantes) == ("PRUEBA 999901", 1)


@pytest.mark.asyncio
async def test_un_codigo_suspendido_en_el_origen_queda_suspendido_y_se_avisa(s):
    (c1, _, _), _, _ = await _origen(s)
    origen = await s.scalar(select(CodigoObraSocial).where(
        CodigoObraSocial.obra_social_nro == ORIGEN, CodigoObraSocial.nomenclador_id == c1.id))
    origen.estado = "suspendido"
    await _par(s, DESTINO, c1, sin_restriccion_especialidad=True)

    previa = await copiar_os.previsualizar(s, _in())
    assert any("suspendidos" in a and c1.codigo in a for a in previa.avisos)
    res = await copiar_os.aplicar(s, _aplicar(), "1")
    assert (await _par_destino(s, c1)).estado == "suspendido" and await _activos(s, c1) == []
    assert any("suspendido" in o.motivo for o in _paso(res, "valores").omitidos)


@pytest.mark.asyncio
async def test_la_configuracion_no_cierra_precios_del_destino(s):
    """El destino tiene una especialidad de más que cotiza: se conserva y se avisa."""
    (_, _, c3), _, (e1, e2) = await _origen(s)
    e3 = await s.scalar(select(Especialidad.ID_COLEGIO_ESPE).where(
        Especialidad.ID_COLEGIO_ESPE > e2).order_by(Especialidad.ID_COLEGIO_ESPE).limit(1))
    await _par(s, DESTINO, c3, esps=(e3,))
    propio = await _precio(s, DESTINO, c3, fijo=10, esp=e3)

    previa = await copiar_os.previsualizar(s, _in(valores=False))
    assert any("conservan" in a and c3.codigo in a for a in previa.avisos)
    res = await copiar_os.aplicar(s, _aplicar(valores=False), "1")
    assert await service.especialidades_habilitadas_de(s, c3.codigo, DESTINO) == {e1, e2, e3}
    assert propio in [v.id for v in await _activos(s, c3)]
    assert any("se conservan" in a for a in res.avisos)


@pytest.mark.asyncio
async def test_galeno_en_conflicto(s):
    (_, c2, _), _, _ = await _origen(s)
    await _par(s, DESTINO, c2, sin_restriccion_especialidad=True)
    g = await _galeno(s, DESTINO, 70, datetime.date(2024, 1, 1))
    await _precio(s, DESTINO, c2, galeno=g, desde=datetime.date(2024, 1, 1))

    previa = await copiar_os.previsualizar(s, _in())
    [conflicto] = _bloque(previa, "galenos").conflictos
    assert conflicto.bloqueo is None and "1 precio(s)" in conflicto.aviso
    # La ecuación es la misma (10 × galeno): el precio no es un conflicto aparte.
    assert _bloque(previa, "valores").conflictos == []

    await copiar_os.aplicar(s, _aplicar(), "1")
    assert (await _historial(s, c2))[-1][2] == Decimal("700.00")

    res = await copiar_os.aplicar(s, _aplicar(sobrescribir=[conflicto.clave]), "1")
    assert _paso(res, "galenos").actualizados == 1
    assert await _historial(s, c2) == [
        (datetime.date(2024, 1, 1), datetime.date(2024, 12, 31), Decimal("700.00")),
        (ENE25, None, Decimal("1000.00")),
    ]
    vigente = await service.buscar_galeno_vigente(s, DESTINO, GALENO, None)
    assert vigente.valor_unitario == Decimal("100.00")


@pytest.mark.asyncio
async def test_precio_unico_contra_precios_por_especialidad(s):
    """El origen cobra por especialidad y el destino tiene un precio para todos: es conflicto, y
    sobrescribir cierra el del destino."""
    (_, _, c3), _, (e1, e2) = await _origen(s)
    await _par(s, DESTINO, c3, sin_restriccion_especialidad=True)
    unico = await _precio(s, DESTINO, c3, fijo=500, desde=datetime.date(2024, 1, 1))

    previa = await copiar_os.previsualizar(s, _in(nomencladores=False))
    [conflicto] = _bloque(previa, "valores").conflictos
    assert conflicto.clave.startswith("vx:")
    await copiar_os.aplicar(s, _aplicar(nomencladores=False), "1")
    assert [v.id for v in await _activos(s, c3)] == [unico]
    # Con ese precio activo, el código no puede dejar de ser «sin restricción».
    assert (await _par_destino(s, c3)).sin_restriccion_especialidad

    await copiar_os.aplicar(s, _aplicar(nomencladores=False, sobrescribir=[conflicto.clave]), "1")
    assert [v.especialidad_id_colegio for v in await _activos(s, c3)] == [e1, e2]
    assert (await s.get(Valor, unico, populate_existing=True)).estado == "cerrado"
    # Cerrado el precio único, el código toma la configuración del origen en la misma copia.
    assert not (await _par_destino(s, c3)).sin_restriccion_especialidad


@pytest.mark.asyncio
async def test_origen_en_cero_no_se_sugiere(s):
    c = await _codigo(s, "999904")
    for os_nro, monto in ((ORIGEN, 0), (DESTINO, 900)):
        await _par(s, os_nro, c, sin_restriccion_especialidad=True)
        await _precio(s, os_nro, c, fijo=monto, desde=ENE25 if os_nro == DESTINO else ENE26)
    previa = await copiar_os.previsualizar(s, _in(nomencladores=False))
    [conflicto] = _bloque(previa, "valores").conflictos
    assert conflicto.sugerido is False


# ─── Nivelados ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_los_nivelados_viajan_como_valores_calculados(s):
    nivelado = 990_999  # id lógico: `nomenclador_nivelado_id` no tiene FK
    a, b = [await _codigo(s, c) for c in ("999905", "999906")]
    for nivel, nom in enumerate((a, b), start=1):
        g = await _galeno(s, ORIGEN, 100, codigo="galeno_prueba_niv", nivel=nivel)
        await _par(s, ORIGEN, nom, sin_restriccion_especialidad=True)
        await _precio(s, ORIGEN, nom, galeno=g)
        [v] = await _activos(s, nom, ORIGEN)
        v.nomenclador_nivelado_id = nivelado
    await s.flush()
    await _par(s, DESTINO, a, sin_restriccion_especialidad=True)
    propio = await _precio(s, DESTINO, a, fijo=5, desde=datetime.date(2024, 1, 1))

    previa = await copiar_os.previsualizar(s, _in(valores=False))
    bloque = _bloque(previa, "valores")
    assert bloque.nuevos == 1 and len(bloque.conflictos) == 1
    await copiar_os.aplicar(s, _aplicar(valores=False), "1")
    assert [v.id for v in await _activos(s, a)] == [propio]
    [vb] = await _activos(s, b)
    assert vb.nomenclador_nivelado_id == nivelado
    comp = await s.scalar(select(ValorComponente).where(
        ValorComponente.valor_id == vb.id, ValorComponente.galeno_id.is_not(None)))
    assert (await s.get(Galeno, comp.galeno_id)).obra_social_nro == DESTINO

    await copiar_os.aplicar(
        s, _aplicar(valores=False, sobrescribir=[bloque.conflictos[0].clave]), "1")
    [va] = await _activos(s, a)
    assert va.id != propio and va.nomenclador_nivelado_id == nivelado
    assert (await _historial(s, a))[-1] == (ENE25, None, Decimal("1000.00"))


# ─── Aislamiento y reglas ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_un_bloque_que_falla_no_deshace_los_demas(s, monkeypatch):
    await _origen(s)

    async def _rompe(*a, **k):
        raise RuntimeError("falla a propósito")

    monkeypatch.setattr(service, "persistir_valores_en_bloque", _rompe)
    res = await copiar_os.aplicar(s, _aplicar(), "1")
    assert [p.estado for p in res.pasos] == ["ok", "ok", "error"]
    assert "a propósito" in _paso(res, "valores").error
    cuentas = await _cuentas(s)
    assert cuentas[0] == 1 and cuentas[1] == 3 and cuentas[2] == 0


def test_pedidos_invalidos():
    for kw in (
        {"destino_obra_social_nro": ORIGEN, "valores": True},
        {"destino_obra_social_nro": DESTINO},
        {"destino_obra_social_nro": DESTINO, "valores": True, "vigencia_modo": "nueva"},
    ):
        with pytest.raises(ValueError):
            CopiarOSIn(origen_obra_social_nro=ORIGEN, **kw)


@pytest.mark.asyncio
async def test_obra_social_de_baja_o_inexistente(s):
    body = CopiarOSIn(origen_obra_social_nro=ORIGEN, destino_obra_social_nro=990_299, valores=True)
    with pytest.raises(HTTPException) as e:
        await copiar_os.previsualizar(s, body)
    assert e.value.status_code == 404
    destino = await s.scalar(select(ObrasSociales).where(ObrasSociales.NRO_OBRASOCIAL == DESTINO))
    destino.activo = False
    await s.flush()
    with pytest.raises(HTTPException) as e:
        await copiar_os.previsualizar(s, _in())
    assert e.value.status_code == 422


@pytest.mark.asyncio
async def test_habilitar_documentacion_pide_permiso_sobre_obras_sociales(s):
    await _origen(s)
    with pytest.raises(HTTPException) as e:
        await routes_copiar_os.aplicar_copia(
            _aplicar(habilitar_documentacion=True),
            {"nro_socio": 1, "scopes": [Scope.NOMENCLADOR_MASIVO]}, s)
    assert e.value.status_code == 403


@pytest.mark.asyncio
async def test_el_precio_unico_entra_porque_el_codigo_toma_la_configuracion(s):
    """El origen tiene un precio para cualquier especialidad y el destino el código con
    restricción: como la configuración se aplica siempre, el precio se copia."""
    (c1, _, _), _, _ = await _origen(s)
    await _par(s, DESTINO, c1)
    previa = await copiar_os.previsualizar(s, _in())
    assert _bloque(previa, "valores").omitidos == []
    await copiar_os.aplicar(s, _aplicar(), "1")
    assert len(await _activos(s, c1)) == 1
    assert (await _par_destino(s, c1)).sin_restriccion_especialidad


@pytest.mark.asyncio
async def test_galeno_con_otras_unidades_se_copia_con_sus_unidades(s):
    (_, c2, _), g_origen, _ = await _origen(s)
    g_origen.unidades_honorarios = Decimal(12)
    await s.flush()
    await _par(s, DESTINO, c2, sin_restriccion_especialidad=True)
    g = await _galeno(s, DESTINO, 70, datetime.date(2024, 1, 1), unidades_honorarios=Decimal(10))
    await _precio(s, DESTINO, c2, galeno=g, desde=datetime.date(2024, 1, 1))
    previa = await copiar_os.previsualizar(s, _in(valores=False))
    [conflicto] = _bloque(previa, "galenos").conflictos
    res = await copiar_os.aplicar(s, _aplicar(valores=False, sobrescribir=[conflicto.clave]), "1")
    assert _paso(res, "galenos").actualizados == 1
    assert (await _historial(s, c2))[-1] == (ENE25, None, Decimal("1200.00"))
