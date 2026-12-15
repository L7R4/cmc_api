"""Lecturas del panel del prestador: listados de prestaciones/períodos y
búsqueda de códigos. Comparten filtro y armado de vista sin importar la obra
social — lo específico de cada una ya quedó grabado en `detalle_facturacion`.
"""
import datetime
import unicodedata
from typing import Optional, Sequence

from fastapi import HTTPException
from sqlalchemy import func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.money import quantize_money
from app.db.models import DetalleFacturacionCMC
from app.db.models.nomenclador_cmc import NomencladorCMC, Valor
from app.modules.facturacion import documentacion
from app.modules.facturacion.estados import ARCHIVADA
from app.modules.facturacion.service import (
    VALIDACION_RECHAZOS,
    es_honorarios_individuales,
    resolver_precio,
)
from app.modules.nomenclador import service as service_nm
from app.modules.validaciones.core.contrato import factura_en_cero
from app.modules.validaciones.core.documentos import enriquecer
from app.modules.validaciones.core.grabado import DETALLE_FUERA_DE_FACTURA, to_dict
from app.modules.validaciones.core.medicos import get_medico
from app.modules.validaciones.core.periodos import ORIGEN_MEDICO, partes_periodo, periodo_cerrado


# Cuántos habilitados se cotizan, como máximo, por cada código que se devuelve en
# `buscar_codigos`. Cubre los que el lookup descarta (precio fuera de vigencia, $ 0).
# Subirlo mejora los resultados a costa de más consultas de precio.
_FACTOR_BARRIDO = 5


def _os_nro(cod_obr: Optional[str]) -> Optional[int]:
    """`detalle_facturacion.cod_obr` es varchar; el nomenclador usa int."""
    try:
        return int(cod_obr) if cod_obr else None
    except (TypeError, ValueError):
        return None


async def _descripciones(
    db: AsyncSession, filas: Sequence[DetalleFacturacionCMC]
) -> dict[int, str]:
    """Descripción de cada prestación, resuelta contra SU obra social.

    `detalle_facturacion` guarda el código, no el texto: se resuelve al listar para no
    desnormalizar. El código no es identidad global — el mismo número puede ser una
    práctica compartida del Colegio o una propia de esa OS —, así que la fila del
    catálogo sale de `nomenclador_id` y el texto preferido es el que la obra social
    pactó en su `nm_valores` (ver service_nm.descripcion_efectiva).

    Devuelve un dict por `id_detalle_prestaciones`, no por código: dos filas con el
    mismo `cod_nom` y distinta OS pueden tener descripciones distintas.
    """
    if not filas:
        return {}

    ids_catalogo = {f.nomenclador_id for f in filas if f.nomenclador_id}
    # Filas viejas sin backfill (código que ya no existe en el catálogo): se intenta
    # igual por código — es identidad única desde la fase 3 de la reestructura.
    codigos_sueltos = {f.cod_nom for f in filas if not f.nomenclador_id and f.cod_nom}

    condiciones = []
    if ids_catalogo:
        condiciones.append(NomencladorCMC.id.in_(ids_catalogo))
    if codigos_sueltos:
        condiciones.append(NomencladorCMC.codigo.in_(codigos_sueltos))

    por_id: dict[int, NomencladorCMC] = {}
    por_codigo: dict[str, NomencladorCMC] = {}
    if condiciones:
        for nom in (
            await db.execute(select(NomencladorCMC).where(or_(*condiciones)))
        ).scalars():
            por_id[nom.id] = nom
            por_codigo.setdefault(nom.codigo, nom)

    # Descripción pactada por (OS, código) para las combinaciones que aparecen.
    pares = {
        (os_nro, f.nomenclador_id)
        for f in filas
        if f.nomenclador_id and (os_nro := _os_nro(f.cod_obr)) is not None
    }
    desc_os: dict[tuple[int, int], str] = {}
    if pares:
        filas_valor = (
            await db.execute(
                select(
                    Valor.obra_social_nro,
                    Valor.nomenclador_id,
                    func.max(Valor.descripcion),
                )
                .where(
                    tuple_(Valor.obra_social_nro, Valor.nomenclador_id).in_(pares),
                    Valor.estado == "activo",
                    Valor.descripcion.is_not(None),
                    Valor.descripcion != "",
                )
                .group_by(Valor.obra_social_nro, Valor.nomenclador_id)
            )
        ).all()
        desc_os = {(os_nro, nom_id): desc for os_nro, nom_id, desc in filas_valor}

    # Fallback final: snapshot congelado del catálogo (ver service_nm.descripciones_
    # legacy) para pares sin ningún Valor con descripción propia.
    faltan = {
        (nom.codigo, os_nro)
        for f in filas
        if f.nomenclador_id and (nom := por_id.get(f.nomenclador_id)) is not None
        and (os_nro := _os_nro(f.cod_obr)) is not None
        and (os_nro, f.nomenclador_id) not in desc_os
    }
    legacy = await service_nm.descripciones_legacy(db, faltan) if faltan else {}

    salida: dict[int, str] = {}
    for f in filas:
        nom = por_id.get(f.nomenclador_id) if f.nomenclador_id else por_codigo.get(f.cod_nom or "")
        os_nro = _os_nro(f.cod_obr)
        texto = desc_os.get((os_nro, f.nomenclador_id)) if f.nomenclador_id else None
        if not texto and nom is not None:
            texto = legacy.get((nom.codigo, os_nro))
        salida[f.id_detalle_prestaciones] = texto or ""
    return salida


def _filtro_validaciones(nro_socio: int, obra_social_id: int):
    """Filas de `detalle_facturacion` que salieron del módulo de validaciones para
    ese prestador y esa obra social, sin las eliminadas: ni las que dio de baja el
    prestador (`validacion_anulada`) ni las que eliminó el Colegio desde facturación
    (X sin rechazo de la O.S.). Las rechazadas por la O.S. también están en X y sí se
    muestran."""
    M = DetalleFacturacionCMC
    return (
        M.cod_med == str(nro_socio),
        M.cod_obr == str(obra_social_id),
        M.validacion_estado.is_not(None),
        M.validacion_anulada.is_(False),
        M.estado != ARCHIVADA,
        or_(M.estado != DETALLE_FUERA_DE_FACTURA, M.validacion_estado.in_(VALIDACION_RECHAZOS)),
    )


async def listar_prestaciones(
    db: AsyncSession, nro_socio: int, obra_social_id: int, mes: int, anio: int
) -> list[dict]:
    periodo = f"{anio}{mes:02d}"
    M = DetalleFacturacionCMC
    filas = list(
        (
            await db.execute(
                select(M)
                .where(*_filtro_validaciones(nro_socio, obra_social_id), M.periodo == periodo)
                .order_by(M.id_detalle_prestaciones.desc())
            )
        )
        .scalars()
        .all()
    )
    descripciones = await _descripciones(db, filas)
    salida = [to_dict(f, descripciones.get(f.id_detalle_prestaciones, "")) for f in filas]
    await enriquecer(db, filas, salida)
    return salida


async def listar_periodos(
    db: AsyncSession, nro_socio: int, obra_social_id: int, actor: str = ORIGEN_MEDICO,
) -> list[dict]:
    """Totales por período, el más reciente primero. Las rechazadas cuentan en
    `cantidad` pero suman 0 — que es justo lo que van a facturar.

    `cerrado` refleja si `actor` puede seguir operando ese período (ver
    `periodos.periodo_cerrado`): para el Colegio operando en nombre de un
    médico, un período con la fase médico cerrada pero la fase Colegio abierta
    sigue mostrando `cerrado=False`."""
    M = DetalleFacturacionCMC
    rows = (
        await db.execute(
            select(
                M.periodo,
                func.count(M.id_detalle_prestaciones),
                func.coalesce(func.sum(M.importe_total), 0),
            )
            .where(*_filtro_validaciones(nro_socio, obra_social_id))
            .group_by(M.periodo)
            .order_by(M.periodo.desc())
        )
    ).all()

    salida = []
    for periodo, cantidad, total in rows:
        mes, anio = partes_periodo(periodo)
        salida.append(
            {
                "mes": mes,
                "anio": anio,
                "cantidad": cantidad,
                "total": quantize_money(total or 0),
                "cerrado": await periodo_cerrado(db, obra_social_id, periodo, actor),
            }
        )
    return salida


def _normal(texto: str) -> str:
    """Minúsculas y sin acentos, para comparar lo tipeado con las descripciones."""
    sin_marcas = unicodedata.normalize("NFD", texto or "")
    return "".join(c for c in sin_marcas if not unicodedata.combining(c)).casefold()


def _filtrar_habilitados(habilitados: list[dict], q: str) -> list[dict]:
    """Los habilitados que coinciden con lo tipeado, por código o por descripción.

    Cada palabra tiene que aparecer en el código o en la descripción (sin acentos ni
    mayúsculas). Van primero los que coinciden por código —el código exacto, luego el
    que empieza igual, luego el que lo contiene— y después los que sólo coinciden por
    nombre, así Enter sigue tomando el código que se estaba tipeando. Sin texto, todos.
    """
    palabras = _normal(q).split()
    if not palabras:
        return habilitados
    ranking: list[tuple[int, str, dict]] = []
    for h in habilitados:
        codigo = h["codigo"].casefold()
        desc = _normal(h.get("descripcion") or "")
        if not all(p in codigo or p in desc for p in palabras):
            continue
        if codigo == palabras[0]:
            puesto = 0
        elif codigo.startswith(palabras[0]):
            puesto = 1
        elif any(p in codigo for p in palabras):
            puesto = 2
        else:
            puesto = 3
        ranking.append((puesto, h["codigo"], h))
    ranking.sort(key=lambda t: (t[0], t[1]))
    return [h for _, _, h in ranking]


async def buscar_codigos(
    db: AsyncSession, obra_social_id: int, nro_socio: int, q: str, limite: int = 20,
    *, sin_cirugias: bool = False,
) -> list[dict]:
    """Códigos del nomenclador nuevo que **ese médico puede facturar** en esa
    obra social, con su valor.

    El precio sale del mismo lookup que usa facturación, así que lo que ve el
    prestador acá es lo que después se le va a liquidar.

    Se parte de lo que el médico tiene habilitado en esa obra social (sus
    especialidades + excepciones individuales + códigos sin restricción, el mismo
    alcance que evalúa `lookup_precio`) y recién ahí se busca por código o por
    descripción. Antes se recorría el catálogo entero en orden de código, se leían
    unas pocas filas y se descartaba lo no habilitado: sin texto el médico veía sólo
    lo que caía entre los primeros códigos, y la búsqueda no entendía descripciones.

    Los no admitidos —sin precio vigente, fuera de ventana— no se devuelven. Antes
    salían con `admitido=False` y un motivo, y el buscador los pintaba en gris: el
    prestador no los puede usar, así que verlos sólo servía para que intentara
    elegirlos.

    **Los que cotizan $ 0 tampoco se devuelven**, con el mismo criterio: es lo
    que `Contexto.precio()` rechaza con 422 al cargar, así que ofrecerlos sería
    ofrecer algo que no se puede usar. Es el caso que dejaba pasar
    `CARGA_SIN_PRECIO=true`, y el que hacía que un médico con especialidad 33
    viera `420130` a $ 0,00 y lo cargara igual.

    **`sin_cirugias`** (el propio médico): tampoco se devuelven los códigos de categoría
    'Honorarios individuales' en esa obra social —las cirugías las carga el Colegio—, que
    es lo mismo que rechaza `pipeline.crear_prestacion` al cargar.
    """
    medico = await get_medico(db, nro_socio)
    hoy = datetime.date.today()

    habilitados = await service_nm.listar_codigos_habilitados(db, medico, None, obra_social_id)
    # Sólo se cotizan los que esa obra social tiene con precio activo: es una consulta
    # que ahorra una resolución de precio por cada habilitado sin precio.
    con_precio = set((await db.execute(
        select(Valor.codigo)
        .where(Valor.obra_social_nro == obra_social_id, Valor.estado == "activo")
        .distinct()
    )).scalars().all())
    candidatos = _filtrar_habilitados(
        [h for h in habilitados if h["codigo"] in con_precio], (q or "").strip()
    )

    salida: list[dict] = []
    # El techo acota el costo —`resolver_precio` es una consulta por fila— cuando el
    # médico tiene muchos habilitados con precio fuera de vigencia.
    for h in candidatos[: limite * _FACTOR_BARRIDO]:
        if len(salida) >= limite:
            break
        codigo = h["codigo"]
        if sin_cirugias and await es_honorarios_individuales(db, codigo, str(obra_social_id)):
            continue
        try:
            precio = await resolver_precio(db, str(obra_social_id), medico, codigo, hoy)
        except HTTPException:
            continue
        if not precio.admitido or factura_en_cero(precio):
            continue

        salida.append(
            {
                "codigo": codigo,
                "descripcion": precio.descripcion or h.get("descripcion") or "",
                "honorarios": precio.honorarios,
                "gastos": precio.gastos,
                "total": precio.honorarios + precio.gastos,
                "coseguro": precio.coseguro,
                "admitido": True,
                "motivo": precio.motivo,
            }
        )
    # Un solo chequeo para todo lo devuelto: qué códigos le exigen documentación a este médico.
    exigen = await documentacion.codigos_que_requieren(
        db, obra_social_id, [s["codigo"] for s in salida], nro_socio,
    )
    for s in salida:
        s["requiere_documentacion"] = s["codigo"] in exigen
    return salida
