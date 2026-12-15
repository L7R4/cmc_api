"""A quién se le pide la documentación digital de un código en una obra social: a todos los
médicos, 'solo' a algunos o a todos 'excepto' algunos. Acá se administra; la regla que lo aplica
está en `facturacion/documentacion.py`.

Nada de acá hace commit.
"""
from typing import Optional, Sequence

from fastapi import HTTPException
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import CodigoObraSocial, DocumentacionCodigoMedico, ListadoMedico, ObrasSociales
from app.modules.facturacion.documentacion import TODOS

D = DocumentacionCodigoMedico


async def _socios(db: AsyncSession, nros) -> dict[int, ListadoMedico]:
    """Ficha por número de socio. Hay números con dos fichas: se toma la primera."""
    if not nros:
        return {}
    filas = (await db.execute(
        select(ListadoMedico).where(ListadoMedico.NRO_SOCIO.in_(set(nros))).order_by(ListadoMedico.ID)
    )).scalars().all()
    socios: dict[int, ListadoMedico] = {}
    for f in filas:
        socios.setdefault(int(f.NRO_SOCIO), f)
    return socios


async def validar_medicos(db: AsyncSession, alcance: str, nros_socio: Sequence[int]) -> list[int]:
    """La lista lista para guardar. 422 si falta o si algún número no es de un médico: no se
    guarda nada a medias."""
    if alcance == TODOS:
        return []
    nros = list(dict.fromkeys(nros_socio))
    if not nros:
        raise HTTPException(422, "Elegí al menos un médico, o «Todos los médicos».")
    socios = await _socios(db, nros)
    malos = [str(n) for n in nros if n not in socios or socios[n].es_organizacion]
    if malos:
        raise HTTPException(422, f"No son números de socio de un médico: {', '.join(malos[:20])}.")
    return nros


async def guardar(
    db: AsyncSession, par: CodigoObraSocial, alcance: str, nros: Sequence[int], usuario: Optional[str],
) -> bool:
    """Deja el código pidiendo documentación con ese alcance y esa lista. False si ya estaba así.
    Los que siguen en la lista conservan su `desde`, salvo que cambie el alcance."""
    actuales = set((await db.execute(select(D.nro_socio).where(D.codigo_os_id == par.id))).scalars().all())
    mismo_alcance = par.documentacion_alcance == alcance
    if par.requiere_documentacion and mismo_alcance and actuales == set(nros):
        return False
    conservan = actuales & set(nros) if mismo_alcance else set()
    if actuales - conservan:
        await db.execute(delete(D).where(D.codigo_os_id == par.id, D.nro_socio.in_(actuales - conservan)))
    for n in nros:
        if n not in conservan:
            db.add(D(codigo_os_id=par.id, nro_socio=n, agregado_por=(usuario or "")[:30] or None))
    par.requiere_documentacion = True
    par.documentacion_alcance = alcance
    await db.flush()
    return True


async def quitar(db: AsyncSession, par: CodigoObraSocial) -> None:
    """El código deja de llevar documentación y su lista se descarta."""
    await db.execute(delete(D).where(D.codigo_os_id == par.id))
    par.requiere_documentacion = False
    par.documentacion_alcance = TODOS
    await db.flush()


async def lista_de(db: AsyncSession, codigo_os_id: int) -> list[dict]:
    filas = (await db.execute(select(D).where(D.codigo_os_id == codigo_os_id))).scalars().all()
    socios = await _socios(db, [f.nro_socio for f in filas])
    salida = [
        {
            "nro_socio": f.nro_socio,
            "nombre": socios[f.nro_socio].NOMBRE if f.nro_socio in socios else None,
            "matricula": socios[f.nro_socio].MATRICULA_PROV if f.nro_socio in socios else None,
            "desde": f.desde,
        }
        for f in filas
    ]
    salida.sort(key=lambda m: (m["nombre"] or "", m["nro_socio"]))
    return salida


async def contar(db: AsyncSession, codigo_os_ids: Sequence[int]) -> dict[int, int]:
    if not codigo_os_ids:
        return {}
    return dict((await db.execute(
        select(D.codigo_os_id, func.count()).where(D.codigo_os_id.in_(codigo_os_ids)).group_by(D.codigo_os_id)
    )).all())


async def codigos_del_socio(db: AsyncSession, nro_socio: int) -> list[dict]:
    """En qué códigos de qué obras sociales está nombrado ese socio (para su ficha)."""
    P, O = CodigoObraSocial, ObrasSociales
    filas = (await db.execute(
        select(P, O.OBRA_SOCIAL, O.documentacion_digital, D.desde)
        .join(D, D.codigo_os_id == P.id)
        .join(O, O.NRO_OBRASOCIAL == P.obra_social_nro)
        .where(D.nro_socio == nro_socio)
        .order_by(O.OBRA_SOCIAL, P.obra_social_nro, P.codigo)
    )).all()
    return [
        {
            "obra_social_nro": p.obra_social_nro, "obra_social_nombre": nombre,
            "documentacion_digital": bool(digital), "nomenclador_id": p.nomenclador_id,
            "codigo": p.codigo, "descripcion": p.descripcion,
            "alcance": p.documentacion_alcance, "desde": desde,
        }
        for p, nombre, digital, desde in filas
    ]
