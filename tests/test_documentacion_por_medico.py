"""A quién se le pide la documentación digital de un código en una obra social: a todos los
médicos, 'solo' a algunos o a todos 'excepto' algunos.

Mismo armado que `test_documentacion_digital.py`: obra social y socios sintéticos, sin commit real.
"""
import datetime

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.db.models import CodigoObraSocial, DocumentacionCodigoMedico, ListadoMedico, NomencladorCMC, ObrasSociales
from app.modules.facturacion import documentacion, service
from app.modules.nomenclador import alta_os, documentacion_medicos as admin
from app.modules.nomenclador.schemas import AccionCodigosIn, CodigoObraSocialUpdate
from test_documentacion_digital import (  # noqa: F401 — `s` es un fixture
    OS, PERIODO, _os, _par, _pdf_bytes, _prestacion, _upload, s,
)

UNO, DOS, ORGANIZACION, INEXISTENTE = 999990001, 999990002, 999990003, 999990099
OS_PLAN = 29997


async def _socio(db, nro: int, *, organizacion: bool = False) -> None:
    db.add(ListadoMedico(
        NRO_SOCIO=nro, NOMBRE=f"PRUEBA {nro}", es_organizacion=organizacion,
        hashed_password="x", conceps_espec={"conceps": [], "espec": []},
    ))
    await db.flush()


async def _escenario(db, alcance: str, lista=(UNO,), *, desde: datetime.datetime | None = None):
    """Un código marcado con ese alcance y esa lista, y una prestación de cada médico."""
    await _os(db)
    par = await _par(db)
    par.documentacion_alcance = alcance
    for n in lista:
        db.add(DocumentacionCodigoMedico(codigo_os_id=par.id, nro_socio=n, **({"desde": desde} if desde else {})))
    a = _prestacion(par.codigo, cod_med=str(UNO))
    b = _prestacion(par.codigo, cod_med=str(DOS))
    db.add_all([a, b])
    await db.flush()
    return par, a, b


async def _quienes(db, codigo) -> set[int]:
    return {m for m in (UNO, DOS) if await documentacion.requiere_documentacion(db, OS, codigo, m)}


# ── Quién la exige ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("alcance, esperados", [("todos", {UNO, DOS}), ("solo", {UNO}), ("excepto", {DOS})])
async def test_a_quien_se_le_pide_segun_el_alcance(s, alcance, esperados):
    par, a, b = await _escenario(s, alcance)
    assert await _quienes(s, par.codigo) == esperados
    ids = {UNO: a.id_detalle_prestaciones, DOS: b.id_detalle_prestaciones}
    assert await documentacion.exigen_en_bloque(s, [a, b]) == {ids[m] for m in esperados}
    for medico in (UNO, DOS):
        marcados = await documentacion.codigos_que_requieren(s, OS, [par.codigo], medico)
        assert marcados == ({par.codigo} if medico in esperados else set())

    par.requiere_documentacion = False  # sin el código marcado, a nadie
    await s.flush()
    assert await _quienes(s, par.codigo) == set()
    assert await documentacion.exigen_en_bloque(s, [a, b]) == set()


@pytest.mark.asyncio
async def test_con_solo_rige_para_lo_cargado_desde_que_se_agrego(s):
    par, vieja, _ = await _escenario(s, "solo", desde=datetime.datetime(2030, 1, 1))
    nueva = _prestacion(par.codigo, cod_med=str(UNO))
    nueva.created = datetime.datetime(2030, 6, 1)
    s.add(nueva)
    await s.flush()
    assert await documentacion.exigen_en_bloque(s, [vieja, nueva]) == {nueva.id_detalle_prestaciones}
    assert await documentacion.exige(s, vieja) is False and await documentacion.exige(s, nueva) is True


@pytest.mark.asyncio
async def test_con_excepto_el_de_la_lista_queda_libre_tambien_en_lo_ya_cargado(s):
    _, a, b = await _escenario(s, "excepto", desde=datetime.datetime(2030, 1, 1))
    assert await documentacion.exigen_en_bloque(s, [a, b]) == {b.id_detalle_prestaciones}
    # A quien se le pide no se audita sin documentos; al exceptuado sí.
    with pytest.raises(HTTPException) as e:
        await service.marcar_revisado(s, [b.id_detalle_prestaciones], [])
    assert e.value.status_code == 409
    (fila,) = await service.marcar_revisado(s, [a.id_detalle_prestaciones], [])
    assert fila.revisado is True


@pytest.mark.asyncio
async def test_en_un_equipo_manda_el_medico_de_la_cabeza(s):
    _, cabeza, ayudante = await _escenario(s, "solo")
    for f in (cabeza, ayudante):
        f.grupo_equipo_id = cabeza.id_detalle_prestaciones
    await s.flush()
    assert await documentacion.exigen_en_bloque(s, [cabeza, ayudante]) == {cabeza.id_detalle_prestaciones}
    cabeza.cod_med, ayudante.cod_med = str(DOS), str(UNO)
    await s.flush()
    assert await documentacion.exigen_en_bloque(s, [cabeza, ayudante]) == set()


@pytest.mark.asyncio
async def test_el_cierre_sigue_esperando_toda_la_factura(s):
    _, a, _ = await _escenario(s, "solo")
    await service._ensure_factura_abierta(s, str(OS), PERIODO, "7")
    with pytest.raises(HTTPException) as e:
        await service.cerrar_periodo(s, str(OS), PERIODO, "7")
    assert e.value.detail["cantidad"] == 2  # la que la pide y la que no


# ── Administración ───────────────────────────────────────────────────────────


def _accion(par, alcance="todos", medicos=(), **kw) -> AccionCodigosIn:
    return AccionCodigosIn(
        obra_social_nro=OS, nomenclador_ids=[par.nomenclador_id], accion=kw.pop("accion", "activar_documentacion"),
        documentacion_alcance=alcance, documentacion_medicos=list(medicos), **kw,
    )


@pytest.mark.asyncio
async def test_al_activarla_se_elige_a_quien_y_despues_se_puede_cambiar(s):
    await _os(s)
    par = await _par(s, exige=False)
    await _socio(s, UNO)
    await _socio(s, DOS)

    r = await alta_os.aplicar_accion(s, _accion(par, "solo", [UNO, UNO]), "7")
    assert r.aplicados == 1
    d = await alta_os.documentacion_del_par(s, OS, par.nomenclador_id)
    assert (d.requiere_documentacion, d.alcance) == (True, "solo")
    assert [(m.nro_socio, m.nombre) for m in d.medicos] == [(UNO, f"PRUEBA {UNO}")]
    desde = d.medicos[0].desde

    assert (await alta_os.aplicar_accion(s, _accion(par, "solo", [UNO]), "7")).aplicados == 0  # ya estaba así
    await alta_os.aplicar_accion(s, _accion(par, "solo", [UNO, DOS]), "7")
    d = await alta_os.documentacion_del_par(s, OS, par.nomenclador_id)
    assert [m.nro_socio for m in d.medicos] == [UNO, DOS]
    assert d.medicos[0].desde == desde  # el que ya estaba conserva su fecha

    listado = await alta_os.listar_por_os(s, OS, q=par.codigo)
    fila = next(i for i in listado.items if i.nomenclador_id == par.nomenclador_id)
    assert (fila.documentacion_alcance, fila.documentacion_medicos) == ("solo", 2)
    assert [(c["codigo"], c["alcance"]) for c in await admin.codigos_del_socio(s, DOS)] == [(par.codigo, "solo")]

    await alta_os.aplicar_accion(s, _accion(par, accion="desactivar_documentacion"), "7")
    d = await alta_os.documentacion_del_par(s, OS, par.nomenclador_id)
    assert (d.requiere_documentacion, d.alcance, d.medicos) == (False, "todos", [])


@pytest.mark.asyncio
async def test_desde_la_edicion_del_codigo(s):
    await _os(s)
    par = await _par(s, exige=False)
    await _socio(s, UNO)
    await alta_os.actualizar_par(
        s, OS, par.nomenclador_id,
        CodigoObraSocialUpdate(requiere_documentacion=True, documentacion_alcance="excepto", documentacion_medicos=[UNO]),
        "7",
    )
    d = await alta_os.documentacion_del_par(s, OS, par.nomenclador_id)
    assert (d.alcance, [m.nro_socio for m in d.medicos]) == ("excepto", [UNO])
    await alta_os.actualizar_par(s, OS, par.nomenclador_id, CodigoObraSocialUpdate(requiere_documentacion=False), "7")
    assert (await alta_os.documentacion_del_par(s, OS, par.nomenclador_id)).medicos == []


@pytest.mark.asyncio
async def test_no_se_guarda_una_lista_vacia_ni_con_numeros_que_no_son_de_un_medico(s):
    await _os(s)
    par = await _par(s, exige=False)
    await _socio(s, UNO)
    await _socio(s, ORGANIZACION, organizacion=True)
    for medicos in ([], [UNO, ORGANIZACION], [INEXISTENTE]):
        for alcance in ("solo", "excepto"):
            with pytest.raises(HTTPException) as e:
                await alta_os.aplicar_accion(s, _accion(par, alcance, medicos), "7")
            assert e.value.status_code == 422
    assert par.requiere_documentacion is False


@pytest.mark.asyncio
async def test_los_planes_asociados_solo_si_se_pide(s):
    principal = await _os(s)
    s.add(ObrasSociales(
        NRO_OBRASOCIAL=OS_PLAN, OBRA_SOCIAL="PLAN", cuit="0", documentacion_digital=True,
        obra_social_principal_id=principal.ID,
    ))
    par = await _par(s, exige=False)
    nom = await s.get(NomencladorCMC, par.nomenclador_id)
    plan = CodigoObraSocial(obra_social_nro=OS_PLAN, nomenclador_id=nom.id, codigo=nom.codigo, estado="activo")
    s.add(plan)
    await s.flush()

    r = await alta_os.aplicar_accion(s, _accion(par), "7")
    assert [x.obra_social_nro for x in r.resultados] == [OS] and plan.requiere_documentacion is False
    r = await alta_os.aplicar_accion(s, _accion(par, incluir_planes=True), "7")
    assert {x.obra_social_nro: x.estado for x in r.resultados} == {OS: "no_aplica", OS_PLAN: "aplicado"}
    assert plan.requiere_documentacion is True
    assert (await alta_os.listar_por_os(s, OS, q=par.codigo)).planes_con_documentacion == [OS_PLAN]
