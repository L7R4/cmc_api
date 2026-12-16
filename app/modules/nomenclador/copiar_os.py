"""Copiar precios de una obra social a otra (cualquier par de obras sociales ya existentes).

Dos opciones que se eligen por separado; los precios activos se reparten por modalidad:
- **valores** («Valores fijos»): los precios fijos y los «por presupuesto», con el alta de sus
  códigos.
- **nomencladores** («Galenos / nomencladores»): galenos vigentes, todos los códigos dados de alta
  y los precios calculados por galeno, incluidos los de nomencladores nivelados.

El alta de un código lleva su configuración: descripción, categoría, complejidad, autorización,
ayudantes, sin restricción, especialidades habilitadas, observación, estado y documentación
digital. **La del origen se aplica siempre**, también a los códigos que el destino ya tenía; lo
único que se conserva es lo que un precio activo del destino necesita para seguir valiendo.

Cada bloque se **planifica** y después se **aplica**. La vista previa es la planificación sola (no
escribe); al aplicar se vuelve a planificar contra la base, así que lo que cambió en el medio se
ve. Orden: galenos → códigos → valores.

Qué pasa con cada ítem:
- **nuevo**: el destino no lo tiene → se crea.
- **igual**: ya está así → no se toca.
- **conflicto** (galenos y precios): el destino tiene otra cosa → solo se sobrescribe si su `clave` viene en
  `sobrescribir`. Sobrescribir cierra la vigencia del destino y abre la nueva; no borra historial.
- **omitido**: no se puede (falta el alta, el galeno, se invertirían las fechas…).

Cada bloque corre en su SAVEPOINT y no hace commit. Lo que se escribe reutiliza lo que ya existe:
`replicar_cabecera` (filas a copiar), `service` (historial y galenos) y
`documentacion_medicos`.
"""
from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Optional

from fastapi import HTTPException
from sqlalchemy import func, insert, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.money import quantize_money
from app.db.models.catalogs import Especialidad, ObrasSociales
from app.db.models.nomenclador_cmc import (
    CodigoObraSocial,
    DocumentacionCodigoMedico,
    Galeno,
    HistorialPrecioCodigo,
    NomencladorCMC,
    Valor,
    ValorComponente,
    ValorEspecialidad,
)
from app.modules.nomenclador import alta_os, documentacion_medicos, service
from app.modules.nomenclador import replicar_cabecera as rc
from app.modules.nomenclador.routes_galenos import _rotar_fila_galeno
from app.modules.nomenclador.schemas_copiar_os import (
    BloqueOut,
    CambioOut,
    ConflictoOut,
    CopiarOSAplicarIn,
    CopiarOSIn,
    CopiarOSPreviaOut,
    CopiarOSResultadoOut,
    DocumentacionPreviaOut,
    OmitidoOut,
    PasoResultadoOut,
)

NUEVO, IGUAL, CONFLICTO, OMITIDO = "nuevo", "igual", "conflicto", "omitido"
MOTIVO_HISTORIAL = "replicacion"
MAX_CODIGOS = 50

SIN_ALTA = "El código no está dado de alta en el destino: dalo de alta primero"


@dataclass
class Item:
    estado: str
    codigo: str
    clave: str = ""
    descripcion: Optional[str] = None
    motivo: str = ""  # por qué se omite
    cambios: list[CambioOut] = field(default_factory=list)
    bloqueo: Optional[str] = None
    aviso: Optional[str] = None
    sugerido: bool = True
    data: Any = None


@dataclass
class Plan:
    paso: str
    items: list[Item] = field(default_factory=list)


@dataclass
class Virtual:
    """Lo que los bloques anteriores van a crear. Solo se usa en la vista previa: al aplicar,
    la base ya lo tiene."""
    galenos: dict[tuple[str, Optional[int]], Galeno] = field(default_factory=dict)
    # nomenclador_id → par del origen: los códigos que se dan de alta o cambian de configuración.
    pares: dict[int, CodigoObraSocial] = field(default_factory=dict)
    habilitadas: set[tuple[str, int]] = field(default_factory=set)


# ─── Común ───────────────────────────────────────────────────────────────────

def _fmt(d: datetime.date) -> str:
    return d.strftime("%d/%m/%Y")


def _plata(x) -> str:
    entero, dec = f"{quantize_money(x):,.2f}".split(".")
    return f"$ {entero.replace(',', '.')},{dec}"


def _sino(x) -> str:
    return "sí" if x else "no"


def _txt(x) -> str:
    return "—" if x is None or x == "" else str(x)


def _vigencia(body: CopiarOSIn, propia: datetime.date) -> datetime.date:
    return body.vigencia if body.vigencia_modo == "nueva" else propia


def _sobrescribe(it: Item, elegidas: set[str]) -> bool:
    return it.estado == CONFLICTO and it.bloqueo is None and it.clave in elegidas


def _motivos(pares: list[tuple[str, str]]) -> list[OmitidoOut]:
    """(motivo, código) → agrupado por motivo, el más frecuente primero."""
    grupos: dict[str, list[str]] = {}
    for motivo, codigo in pares:
        grupos.setdefault(motivo, []).append(codigo)
    return [
        OmitidoOut(motivo=m, cantidad=len(cs), codigos=list(dict.fromkeys(cs))[:MAX_CODIGOS])
        for m, cs in sorted(grupos.items(), key=lambda kv: -len(kv[1]))
    ]


def _bloque_out(plan: Plan) -> BloqueOut:
    elegibles = plan.paso != "codigos"  # la configuración de los códigos no se elige
    return BloqueOut(
        paso=plan.paso,  # type: ignore[arg-type]
        nuevos=sum(1 for i in plan.items if i.estado == NUEVO),
        iguales=sum(1 for i in plan.items if i.estado == IGUAL),
        actualizan=0 if elegibles else sum(1 for i in plan.items if i.estado == CONFLICTO),
        conflictos=[
            ConflictoOut(
                clave=i.clave, codigo=i.codigo, descripcion=i.descripcion, cambios=i.cambios,
                bloqueo=i.bloqueo, aviso=i.aviso, sugerido=i.sugerido,
            )
            for i in plan.items if elegibles and i.estado == CONFLICTO
        ],
        omitidos=_motivos([(i.motivo, i.codigo) for i in plan.items if i.estado == OMITIDO]),
    )


async def _obra_social(db: AsyncSession, nro: int) -> ObrasSociales:
    obj = (await db.execute(
        select(ObrasSociales).where(ObrasSociales.NRO_OBRASOCIAL == nro)
    )).scalars().first()
    if obj is None:
        raise HTTPException(404, f"La obra social {nro} no existe")
    if not obj.activo:
        raise HTTPException(422, f"La obra social {nro} está dada de baja")
    return obj


async def _nombres_especialidades(db: AsyncSession, ids) -> dict[int, str]:
    ids = {i for i in ids if i is not None}
    if not ids:
        return {}
    filas = (await db.execute(
        select(Especialidad.ID_COLEGIO_ESPE, Especialidad.ESPECIALIDAD)
        .where(Especialidad.ID_COLEGIO_ESPE.in_(ids))
    )).all()
    return {i: str(n or i).strip() for i, n in filas}


def _lista(ids, nombres: dict[int, str]) -> str:
    textos = sorted(nombres.get(i) or str(i) for i in ids)
    if not textos:
        return "ninguna"
    return ", ".join(textos[:6]) + (f" y {len(textos) - 6} más" if len(textos) > 6 else "")


# ─── Galenos ─────────────────────────────────────────────────────────────────

async def _galenos_vigentes(db: AsyncSession, os_nro: int) -> list[Galeno]:
    return list((await db.execute(
        select(Galeno).where(
            Galeno.obra_social_nro == os_nro, Galeno.vigencia_hasta.is_(None),
            Galeno.activo == True,  # noqa: E712
        ).order_by(Galeno.codigo, Galeno.nivel)
    )).scalars())


def _rotulo_galeno(g: Galeno) -> str:
    return g.nombre if g.nivel is None else f"{g.nombre} · nivel {g.nivel}"


_CAMPOS_GALENO = (
    ("valor_unitario", "Valor", _plata),
    ("unidades_honorarios", "Unidades honorarios", _txt),
    ("unidades_ayudante", "Unidades ayudante", _txt),
    ("unidades_gastos", "Unidades gastos", _txt),
    ("precio_por_nivel", "Precio fijo por nivel", _sino),
)


async def _plan_galenos(db: AsyncSession, body: CopiarOSIn) -> Plan:
    origen, destino = body.origen_obra_social_nro, body.destino_obra_social_nro
    de_origen = await _galenos_vigentes(db, origen)
    de_destino = await _galenos_vigentes(db, destino)
    por_clave = {(g.codigo, g.nivel): g for g in de_destino}
    niveles_o: dict[str, set] = {}
    niveles_d: dict[str, set] = {}
    for g in de_origen:
        niveles_o.setdefault(g.codigo, set()).add(g.nivel)
    for g in de_destino:
        niveles_d.setdefault(g.codigo, set()).add(g.nivel)

    historial: dict[tuple, list[Galeno]] = {}
    for g in (await db.execute(select(Galeno).where(Galeno.obra_social_nro == destino))).scalars():
        historial.setdefault((g.codigo, g.nivel), []).append(g)

    # Precios activos del destino que usan cada galeno: cuántos y la vigencia más nueva.
    usos: dict[int, tuple[int, datetime.date]] = {}
    if de_destino:
        for gid, n, ultima in (await db.execute(
            select(
                ValorComponente.galeno_id, func.count(func.distinct(Valor.id)),
                func.max(Valor.vigencia_desde),
            ).join(Valor, Valor.id == ValorComponente.valor_id).where(
                ValorComponente.galeno_id.in_([g.id for g in de_destino]),
                ValorComponente.activo == True, Valor.estado == "activo",  # noqa: E712
            ).group_by(ValorComponente.galeno_id)
        )).all():
            usos[gid] = (n, ultima)
    # Cambios de precio ya fechados en el historial de esos precios (p. ej. otro galeno).
    historicos: dict[int, datetime.date] = dict((await db.execute(
        select(ValorComponente.galeno_id, func.max(HistorialPrecioCodigo.vigencia_desde))
        .join(Valor, Valor.id == ValorComponente.valor_id)
        .join(HistorialPrecioCodigo, HistorialPrecioCodigo.valores_id == Valor.id)
        .where(
            ValorComponente.galeno_id.in_([g.id for g in de_destino]),
            ValorComponente.activo == True, Valor.estado == "activo",  # noqa: E712
        ).group_by(ValorComponente.galeno_id)
    )).all()) if de_destino else {}

    plan = Plan("galenos")
    for g in de_origen:
        rotulo = _rotulo_galeno(g)
        desde = _vigencia(body, g.vigencia_desde)
        if g.codigo in niveles_d and niveles_d[g.codigo] != niveles_o[g.codigo]:
            plan.items.append(Item(OMITIDO, rotulo, motivo=(
                "El destino tiene este galeno con otra cantidad de niveles que el origen: "
                "cambialo a mano en Galenos")))
            continue
        d = por_clave.get((g.codigo, g.nivel))
        if d is None:
            if any(
                h.vigencia_desde >= desde or (h.vigencia_hasta is not None and h.vigencia_hasta >= desde)
                for h in historial.get((g.codigo, g.nivel), [])
            ):
                plan.items.append(Item(OMITIDO, rotulo, motivo=(
                    "El destino tiene historial de este galeno que se superpondría con esa vigencia")))
                continue
            plan.items.append(Item(NUEVO, rotulo, data=(g, None, desde)))
            continue
        cambios = [
            CambioOut(campo=etiqueta, origen=fmt(getattr(g, campo)), destino=fmt(getattr(d, campo)))
            for campo, etiqueta, fmt in _CAMPOS_GALENO if getattr(g, campo) != getattr(d, campo)
        ]
        if not cambios:
            plan.items.append(Item(IGUAL, rotulo))
            continue
        n_usos, ultima = usos.get(d.id, (0, None))
        bloqueo = None
        if d.vigencia_desde >= desde:
            bloqueo = (f"El destino ya tiene una vigencia igual o posterior ({_fmt(d.vigencia_desde)}): "
                       "usá una vigencia nueva")
        elif ultima is not None and ultima >= desde:
            bloqueo = (f"Hay precios del destino que usan este galeno con vigencia del {_fmt(ultima)}: "
                       "usá una vigencia posterior")
        if bloqueo is None and historicos.get(d.id) is not None and historicos[d.id] > desde:
            bloqueo = (f"Hay precios del destino con un cambio del {_fmt(historicos[d.id])}: "
                       "usá una vigencia posterior")
        cambios.append(CambioOut(
            campo="Vigencia", origen=f"desde {_fmt(desde)}", destino=f"desde {_fmt(d.vigencia_desde)}"))
        plan.items.append(Item(
            CONFLICTO, rotulo, clave=f"g:{g.id}>{d.id}", cambios=cambios, bloqueo=bloqueo,
            aviso=f"{n_usos} precio(s) del destino usan este galeno y se recalculan" if n_usos else None,
            sugerido=not (g.valor_unitario == 0 and d.valor_unitario != 0),
            data=(g, d, desde),
        ))
    return plan


async def _aplicar_galenos(
    db: AsyncSession, plan: Plan, destino: int, elegidas: set[str], res: PasoResultadoOut,
    omitidos: list[tuple[str, str]],
) -> None:
    for it in plan.items:
        if it.estado == NUEVO:
            g, _, desde = it.data
            db.add(rc.galeno_para(g, destino, desde))
            res.creados += 1
    await db.flush()

    solo_precio: dict[datetime.date, list[Item]] = {}
    for it in plan.items:
        if not _sobrescribe(it, elegidas):
            continue
        g, d, desde = it.data
        if (d.unidades_honorarios, d.unidades_ayudante, d.unidades_gastos) == (
            g.unidades_honorarios, g.unidades_ayudante, g.unidades_gastos,
        ):
            # Con las mismas unidades las cantidades de cada código del destino quedan como están.
            solo_precio.setdefault(desde, []).append(it)
            continue
        try:
            async with db.begin_nested():
                nuevo = await service._rotar_galeno_destino(db, d, g, desde)
                nuevo.precio_por_nivel = g.precio_por_nivel
                await db.flush()
            res.actualizados += 1
        except ValueError as e:
            omitidos.append((str(e), it.codigo))

    # Se rotan todos y recién ahí se recotiza: cada precio una sola vez, con todos los nuevos.
    for desde, items in solo_precio.items():
        pares: list[tuple[int, int]] = []
        for it in items:
            g, d, _ = it.data
            nuevo = await _rotar_fila_galeno(db, d, g.valor_unitario, desde)
            nuevo.precio_por_nivel = g.precio_por_nivel
            pares.append((d.id, nuevo.id))
        await db.flush()
        await service.regenerar_historial_por_galenos(pares, desde, db)
        res.actualizados += len(items)


# ─── Códigos dados de alta (configuración del par) ───────────────────────────

async def _especialidades_de(db: AsyncSession, os_nro: int) -> dict[str, set[int]]:
    out: dict[str, set[int]] = {}
    for cod, esp in (await db.execute(
        select(ValorEspecialidad.codigo, ValorEspecialidad.especialidad_id_colegio)
        .where(ValorEspecialidad.obra_social_nro == os_nro)
    )).all():
        out.setdefault(cod, set()).add(esp)
    return out


async def _listas_documentacion(db: AsyncSession, os_nro: int) -> dict[int, set[int]]:
    """id del par → números de socio de su lista."""
    out: dict[int, set[int]] = {}
    for par_id, socio in (await db.execute(
        select(DocumentacionCodigoMedico.codigo_os_id, DocumentacionCodigoMedico.nro_socio)
        .join(CodigoObraSocial, CodigoObraSocial.id == DocumentacionCodigoMedico.codigo_os_id)
        .where(CodigoObraSocial.obra_social_nro == os_nro)
    )).all():
        out.setdefault(par_id, set()).add(socio)
    return out


async def _pares_de(db: AsyncSession, os_nro: int) -> dict[int, CodigoObraSocial]:
    return {
        p.nomenclador_id: p for p in (await db.execute(
            select(CodigoObraSocial).where(CodigoObraSocial.obra_social_nro == os_nro)
        )).scalars()
    }


def _documentacion_de(par: CodigoObraSocial, lista: set[int]) -> Optional[tuple]:
    """A quién le pide documentación el código, para comparar."""
    if not par.requiere_documentacion:
        return None
    alcance = par.documentacion_alcance
    return alcance, frozenset() if alcance == "todos" else frozenset(lista)


# Datos del par que se copian, con la forma de compararlos.
_CAMPOS_PAR = {
    "descripcion": _txt,
    "categoria": _txt,
    "complejidad": _txt,
    "requiere_autorizacion": bool,
    "cantidad_ayudantes": lambda x: x or 0,
    "sin_restriccion_especialidad": bool,
    "observacion": _txt,
    "estado": _txt,
}
_CONSERVAN_DEL_DESTINO = ("descripcion", "observacion")  # un texto vacío en el origen no borra


async def _alcance_codigos(db: AsyncSession, body: CopiarOSIn) -> Optional[set[int]]:
    """De qué códigos se copia el alta y la configuración: None = de todos («Galenos /
    nomencladores»); solo con «Valores fijos», de los que tienen esos precios."""
    if body.nomencladores:
        return None
    calculado = select(ValorComponente.id).where(
        ValorComponente.valor_id == Valor.id, ValorComponente.activo == True,  # noqa: E712
        ValorComponente.galeno_id.is_not(None),
    ).exists()
    return set((await db.execute(
        select(Valor.nomenclador_id).where(
            Valor.obra_social_nro == body.origen_obra_social_nro, Valor.estado == "activo",
            or_(Valor.por_presupuesto == True, ~calculado),  # noqa: E712
        ).distinct()
    )).scalars())


async def _plan_codigos(db: AsyncSession, body: CopiarOSIn, con_doc: bool) -> Plan:
    """`con_doc`: la destino trabaja (o va a trabajar) con documentación digital; si no, esa
    configuración no se compara ni se copia."""
    origen, destino = body.origen_obra_social_nro, body.destino_obra_social_nro
    filas = (await db.execute(
        select(CodigoObraSocial, NomencladorCMC.activo)
        .join(NomencladorCMC, NomencladorCMC.id == CodigoObraSocial.nomenclador_id)
        .where(CodigoObraSocial.obra_social_nro == origen)
        .order_by(CodigoObraSocial.codigo)
    )).all()
    de_destino = await _pares_de(db, destino)
    esp_o, esp_d = await _especialidades_de(db, origen), await _especialidades_de(db, destino)
    lis_o, lis_d = await _listas_documentacion(db, origen), await _listas_documentacion(db, destino)
    # Precios NE activos del destino: lo que necesitan para valer no se quita.
    con_precio: dict[str, set[Optional[int]]] = {}
    for cod, esp in (await db.execute(
        select(Valor.codigo, Valor.especialidad_id_colegio).where(
            Valor.obra_social_nro == destino, Valor.origen == "NE", Valor.estado == "activo",
        )
    )).all():
        con_precio.setdefault(cod, set()).add(esp)

    alcance = await _alcance_codigos(db, body)
    plan = Plan("codigos")
    for p, activo in filas:
        if alcance is not None and p.nomenclador_id not in alcance:
            continue
        if not activo:
            plan.items.append(Item(OMITIDO, p.codigo, motivo="El código está inactivo en el catálogo"))
            continue
        d = de_destino.get(p.nomenclador_id)
        if d is None:
            plan.items.append(Item(NUEVO, p.codigo, data=(p, None, lis_o.get(p.id, set()))))
            continue
        a, b = esp_o.get(p.codigo, set()), esp_d.get(p.codigo, set())
        precios = con_precio.get(d.codigo, set())
        conservar = (b - a) & precios  # especialidades que el origen no tiene pero cotizan
        sigue_sin_restr = (
            None in precios and d.sin_restriccion_especialidad and not p.sin_restriccion_especialidad)
        cambia = (a | conservar) != b or any(
            comparar(getattr(p, campo)) != comparar(getattr(d, campo))
            for campo, comparar in _CAMPOS_PAR.items()
            if not (campo in _CONSERVAN_DEL_DESTINO and not getattr(p, campo))
            and not (campo == "sin_restriccion_especialidad" and sigue_sin_restr)
        )
        if con_doc:
            cambia = cambia or (_documentacion_de(p, lis_o.get(p.id, set()))
                                != _documentacion_de(d, lis_d.get(d.id, set())))
        plan.items.append(Item(
            CONFLICTO if cambia else IGUAL, p.codigo,
            aviso="conserva" if conservar or sigue_sin_restr else None,
            data=(p, d, lis_o.get(p.id, set())),
        ))
    return plan


async def _marcar_documentacion(
    db: AsyncSession, par: CodigoObraSocial, origen: CodigoObraSocial, socios: set[int],
    usuario: Optional[str],
) -> None:
    if origen.requiere_documentacion:
        lista = [] if origen.documentacion_alcance == "todos" else sorted(socios)
        await documentacion_medicos.guardar(db, par, origen.documentacion_alcance, lista, usuario)
    elif par.requiere_documentacion:
        await documentacion_medicos.quitar(db, par)


async def _sobrescribir_par(
    db: AsyncSession, destino: int, origen_nro: int, p: CodigoObraSocial, d: CodigoObraSocial,
    socios: set[int], con_doc: bool, usuario: Optional[str],
) -> list[str]:
    """Deja el alta del destino como la del origen. No cierra precios: lo que un precio activo
    del destino necesita para seguir valiendo (su especialidad, «sin restricción») se conserva.
    Devuelve los avisos de lo que se conservó."""
    avisos: list[str] = []
    antes = [getattr(d, campo) for campo in _CAMPOS_PAR]
    for campo in _CAMPOS_PAR:
        valor = getattr(p, campo)
        if campo in _CONSERVAN_DEL_DESTINO and not valor:
            continue
        setattr(d, campo, valor)

    activos_ne = list((await db.execute(
        select(Valor.especialidad_id_colegio).where(
            Valor.obra_social_nro == destino, Valor.codigo == d.codigo,
            Valor.origen == "NE", Valor.estado == "activo",
        )
    )).scalars())
    if not d.sin_restriccion_especialidad and None in activos_ne:
        d.sin_restriccion_especialidad = True
        avisos.append(f"{d.codigo}: queda «sin restricción» porque el destino tiene un precio para "
                      "cualquier especialidad")

    pedidas = await service.especialidades_habilitadas_de(db, d.codigo, origen_nro)
    conservar = {e for e in activos_ne if e is not None} - pedidas
    if conservar:
        nombres = await _nombres_especialidades(db, conservar)
        avisos.append(f"{d.codigo}: se conservan {_lista(conservar, nombres)} porque tienen precio "
                      "activo en el destino")
    cambia_quien = (pedidas | conservar) != await service.especialidades_habilitadas_de(db, d.codigo, destino)
    if cambia_quien:
        await service.reemplazar_especialidades(db, destino, d.codigo, sorted(pedidas | conservar))
    await db.flush()
    if antes != [getattr(d, campo) for campo in _CAMPOS_PAR]:
        await alta_os.sincronizar_valores(db, d)
    if con_doc:
        await _marcar_documentacion(db, d, p, socios, usuario)
    return avisos


async def _aplicar_codigos(
    db: AsyncSession, plan: Plan, body: CopiarOSIn, con_doc: bool, usuario: Optional[str],
    res: PasoResultadoOut, omitidos: list[tuple[str, str]], avisos: list[str],
) -> None:
    origen, destino = body.origen_obra_social_nro, body.destino_obra_social_nro
    nuevos = [it for it in plan.items if it.estado == NUEVO]
    for lote in rc._lotes(nuevos):
        await db.execute(insert(CodigoObraSocial), [rc.fila_par(it.data[0], destino, usuario) for it in lote])
    await rc._copiar_habilitaciones(db, origen, destino, {it.data[0].codigo for it in nuevos})
    res.creados += len(nuevos)
    if con_doc and any(it.data[0].requiere_documentacion for it in nuevos):
        pares = await _pares_de(db, destino)
        for it in nuevos:
            p, _, socios = it.data
            if p.requiere_documentacion:
                await _marcar_documentacion(db, pares[p.nomenclador_id], p, socios, usuario)

    for it in plan.items:
        if it.estado != CONFLICTO:
            continue
        p, d, socios = it.data
        try:
            async with db.begin_nested():
                await _sobrescribir_par(db, destino, origen, p, d, socios, con_doc, usuario)
            res.actualizados += 1
        except (ValueError, HTTPException) as e:
            motivo = str(e.detail if isinstance(e, HTTPException) else e)
            omitidos.append((motivo, it.codigo))
            avisos.append(f"{it.codigo}: no se pudo aplicar la configuración del origen. {motivo}")


async def _terminar_codigos(
    db: AsyncSession, plan: Plan, body: CopiarOSIn, con_doc: bool, usuario: Optional[str],
) -> list[str]:
    """Con los precios ya copiados: lo que se había conservado por un precio que se cerró toma
    ahora la configuración del origen. Devuelve los avisos de lo que sigue conservado."""
    avisos: list[str] = []
    for it in plan.items:
        if it.aviso is None:
            continue
        p, d, socios = it.data
        try:
            async with db.begin_nested():
                par = await db.get(CodigoObraSocial, d.id, populate_existing=True)
                avisos += await _sobrescribir_par(
                    db, body.destino_obra_social_nro, body.origen_obra_social_nro, p, par, socios,
                    con_doc, usuario)
        except (ValueError, HTTPException) as e:
            avisos.append(f"{it.codigo}: {e.detail if isinstance(e, HTTPException) else e}")
    if len(avisos) > 20:
        avisos = avisos[:20] + [f"…y {len(avisos) - 20} avisos más de códigos que conservaron algo."]
    return avisos


# ─── Valores ─────────────────────────────────────────────────────────────────

async def _componentes_de(db: AsyncSession, valor_ids: list[int]) -> dict[int, list[ValorComponente]]:
    out: dict[int, list[ValorComponente]] = {}
    for lote in rc._lotes(valor_ids, 1000):
        for c in (await db.execute(
            select(ValorComponente).where(
                ValorComponente.valor_id.in_(lote), ValorComponente.activo == True,  # noqa: E712
            ).order_by(ValorComponente.valor_id, ValorComponente.orden)
        )).scalars():
            out.setdefault(c.valor_id, []).append(c)
    return out


def _total(comps: list, precios_galeno: dict[int, Decimal]) -> Decimal:
    total = Decimal("0")
    for c in comps:
        gid = c["galeno_id"] if isinstance(c, dict) else c.galeno_id
        cantidad = c["cantidad"] if isinstance(c, dict) else c.cantidad
        vu = c["valor_unitario"] if isinstance(c, dict) else c.valor_unitario
        if gid is not None:
            total += quantize_money(Decimal(cantidad) * Decimal(precios_galeno.get(gid, 0)))
        else:
            total += Decimal(vu or 0)
    return quantize_money(total)


def _ecuacion(comps: list, galenos: dict[int, tuple]) -> list[tuple]:
    """Los componentes comparables entre obras sociales: el galeno por (código, nivel)."""
    out = []
    for c in comps:
        dic = isinstance(c, dict)
        gid = c["galeno_id"] if dic else c.galeno_id
        cantidad = Decimal((c["cantidad"] if dic else c.cantidad) or 0)
        vu = Decimal((c["valor_unitario"] if dic else c.valor_unitario) or 0)
        concepto = c["concepto"] if dic else c.concepto
        if gid is not None:
            if cantidad:
                out.append((concepto, str(galenos.get(gid)), cantidad, Decimal(0)))
        elif vu:
            out.append((concepto, "", Decimal(0), vu))
    return sorted(out)


def _texto_precio(total: Decimal, por_presupuesto: bool) -> str:
    return "Por presupuesto" if por_presupuesto else _plata(total)


async def _plan_valores(db: AsyncSession, body: CopiarOSIn, virtual: Virtual) -> Plan:
    origen, destino = body.origen_obra_social_nro, body.destino_obra_social_nro

    de_origen: dict[tuple, Valor] = {}  # variante → precio (si hay repetidos, el más nuevo)
    for v in (await db.execute(
        select(Valor).where(Valor.obra_social_nro == origen, Valor.estado == "activo")
        .order_by(Valor.codigo, Valor.origen, Valor.especialidad_id_colegio,
                  Valor.vigencia_desde, Valor.id)
    )).scalars():
        de_origen[(v.nomenclador_id, v.origen, v.especialidad_id_colegio)] = v
    comps = await _componentes_de(db, [v.id for v in de_origen.values()])

    def _elegido(v: Valor) -> bool:
        calculado = not v.por_presupuesto and any(c.galeno_id is not None for c in comps.get(v.id, []))
        return body.nomencladores if calculado else body.valores

    # (código, origen) con algún precio que queda afuera por su modalidad.
    incompletos = {k[:2] for k, v in de_origen.items() if not _elegido(v)}
    de_origen = {k: v for k, v in de_origen.items() if _elegido(v)}
    nom_ids = sorted({k[0] for k in de_origen})
    plan = Plan("valores")
    if not nom_ids:
        return plan

    de_destino: dict[tuple, list[Valor]] = {}  # (nom, origen) → precios activos
    for v in (await db.execute(
        select(Valor).where(
            Valor.obra_social_nro == destino, Valor.estado == "activo",
            Valor.nomenclador_id.in_(nom_ids),
        ).order_by(Valor.id)
    )).scalars():
        de_destino.setdefault((v.nomenclador_id, v.origen), []).append(v)

    inactivos = set((await db.execute(
        select(NomencladorCMC.id).where(
            NomencladorCMC.id.in_(nom_ids), NomencladorCMC.activo == False)  # noqa: E712
    )).scalars())
    # Como van a quedar: la configuración del origen se aplica siempre.
    pares = {**await _pares_de(db, destino), **virtual.pares}

    # (nom, origen, especialidad) → (último desde, último hasta) del historial del destino.
    historial: dict[tuple, tuple] = {}
    for nom, org, esp, desde, hasta in (await db.execute(
        select(
            HistorialPrecioCodigo.nomenclador_id, HistorialPrecioCodigo.origen,
            HistorialPrecioCodigo.especialidad_id_colegio,
            func.max(HistorialPrecioCodigo.vigencia_desde),
            func.max(HistorialPrecioCodigo.vigencia_hasta),
        ).where(
            HistorialPrecioCodigo.obra_social_nro == destino,
            HistorialPrecioCodigo.nomenclador_id.in_(nom_ids),
        ).group_by(
            HistorialPrecioCodigo.nomenclador_id, HistorialPrecioCodigo.origen,
            HistorialPrecioCodigo.especialidad_id_colegio,
        )
    )).all():
        historial[(nom, org, esp)] = (desde, hasta)

    # Galenos: los del origen para leer sus ecuaciones y los del destino para armar las nuevas.
    galenos = list((await db.execute(
        select(Galeno).where(Galeno.obra_social_nro.in_((origen, destino)))
    )).scalars())
    clave_de = {g.id: (g.codigo, g.nivel) for g in galenos}
    precio_de = {g.id: g.valor_unitario for g in galenos}
    ids_origen = {g.id: (g.codigo, g.nivel) for g in galenos if g.obra_social_nro == origen}
    ids_destino: dict[tuple, int] = {
        (g.codigo, g.nivel): g.id for g in galenos
        if g.obra_social_nro == destino and g.activo and g.vigencia_hasta is None
    }
    for clave, g in virtual.galenos.items():
        if clave not in ids_destino:
            ids_destino[clave] = -g.id  # todavía no existe: id negativo solo para calcular
            clave_de[-g.id] = clave
            precio_de[-g.id] = g.valor_unitario

    comps.update(await _componentes_de(db, [v.id for vs in de_destino.values() for v in vs]))
    nombres = await _nombres_especialidades(db, {
        v.especialidad_id_colegio
        for v in (*de_origen.values(), *(x for vs in de_destino.values() for x in vs))
    })

    def _variante(v: Valor) -> str:
        if v.origen == "NN":
            return "NN"
        if v.especialidad_id_colegio is None:
            return "cualquier especialidad"
        return nombres.get(v.especialidad_id_colegio, str(v.especialidad_id_colegio))

    def _rotulo(v: Valor) -> str:
        return f"{v.codigo} · {_variante(v)}"

    def _preparar(v: Valor):
        """(motivo de omisión, None) o (None, datos para crearlo)."""
        if v.nomenclador_id in inactivos:
            return "El código está inactivo en el catálogo", None
        par = pares.get(v.nomenclador_id)
        if par is None:
            return SIN_ALTA, None
        if par.estado == "suspendido":
            return "El código está suspendido en el destino", None
        if v.origen == "NE" and v.especialidad_id_colegio is None and not par.sin_restriccion_especialidad:
            return ("El precio del origen es para cualquier especialidad y el código no está «sin "
                    "restricción»"), None
        nuevos, falta = rc.componentes_para(comps.get(v.id, []), ids_origen, ids_destino)
        if falta is not None:
            return f"El destino no tiene el galeno «{falta}»", None
        return None, (v, nuevos, _vigencia(body, v.vigencia_desde), par)

    def _superpone(v: Valor, desde: datetime.date) -> bool:
        ultimo, hasta = historial.get((v.nomenclador_id, v.origen, v.especialidad_id_colegio), (None, None))
        return ultimo is not None and (ultimo >= desde or (hasta is not None and hasta >= desde))

    def _bloqueo(actuales: list[Valor], desde: datetime.date) -> Optional[str]:
        ultima = max(a.vigencia_desde for a in actuales)
        for a in actuales:
            ultimo = historial.get((a.nomenclador_id, a.origen, a.especialidad_id_colegio), (None, None))[0]
            if ultimo is not None and ultimo > desde:
                ultima = max(ultima, ultimo)
        if ultima < desde:
            return None
        return (f"El destino ya tiene una vigencia igual o posterior ({_fmt(ultima)}): "
                "usá una vigencia nueva")

    grupos: dict[tuple, list[Valor]] = {}
    for (nom, org, _), v in de_origen.items():
        grupos.setdefault((nom, org), []).append(v)

    for (nom, org), variantes in grupos.items():
        actuales = de_destino.get((nom, org), [])
        esp_o = {v.especialidad_id_colegio is None for v in variantes}
        esp_d = {a.especialidad_id_colegio is None for a in actuales}
        # Un lado tiene un precio para todos y el otro por especialidad: no son la misma variante,
        # pero el destino ya tiene precio para ese código. Se decide junto.
        cruzado = org == "NE" and bool(actuales) and len(esp_o) == 1 and len(esp_d) == 1 and esp_o != esp_d
        if cruzado:
            preparados = [_preparar(v) for v in variantes]
            motivo = next((m for m, _ in preparados if m), None)
            codigo = variantes[0].codigo
            if motivo:
                plan.items.append(Item(OMITIDO, codigo, motivo=motivo))
                continue
            datos = [d for _, d in preparados]
            desde = min(d[2] for d in datos)
            bloqueo = _bloqueo(actuales, desde)
            if (nom, org) in incompletos:
                # Cerrar el precio único copiando solo una parte dejaría especialidades sin precio.
                bloqueo = "El origen tiene este código con precios fijos y calculados: marcá las dos opciones"
            if bloqueo is None and any(_superpone(v, f) for v, _, f, _ in datos):
                bloqueo = "El destino tiene historial que se superpondría: usá una vigencia posterior"

            def _resumen(vs: list[Valor], totales: list[str]) -> str:
                unicos = list(dict.fromkeys(totales))
                precio = unicos[0] if len(unicos) == 1 else f"{len(unicos)} precios distintos"
                quien = ", ".join(_variante(v) for v in vs[:4]) + ("…" if len(vs) > 4 else "")
                return f"{precio} ({quien})"

            t_o = [_texto_precio(_total(comps.get(v.id, []), precio_de), v.por_presupuesto) for v in variantes]
            t_d = [_texto_precio(_total(comps.get(a.id, []), precio_de), a.por_presupuesto) for a in actuales]
            plan.items.append(Item(
                CONFLICTO, codigo, descripcion=variantes[0].descripcion,
                clave=f"vx:{'-'.join(str(v.id) for v in variantes)}>{'-'.join(str(a.id) for a in actuales)}",
                cambios=[CambioOut(campo="Precio", origen=_resumen(variantes, t_o),
                                   destino=_resumen(actuales, t_d))],
                bloqueo=bloqueo,
                aviso="Sobrescribir cierra los precios actuales del destino (quedan en el historial)",
                data={"crear": datos, "cerrar": actuales, "desde": desde},
            ))
            continue

        por_esp = {a.especialidad_id_colegio: a for a in actuales}
        for v in variantes:
            motivo, datos = _preparar(v)
            if motivo:
                plan.items.append(Item(OMITIDO, _rotulo(v), motivo=motivo))
                continue
            _, nuevos, desde, _ = datos
            a = por_esp.get(v.especialidad_id_colegio)
            if a is None:
                if _superpone(v, desde):
                    plan.items.append(Item(OMITIDO, _rotulo(v), motivo=(
                        "El destino tiene historial de este precio que se superpondría con esa vigencia")))
                    continue
                plan.items.append(Item(NUEVO, _rotulo(v), data={"crear": [datos], "cerrar": [], "desde": desde}))
                continue

            actuales_comps = comps.get(a.id, [])
            total_o = _total(comps.get(v.id, []), precio_de)
            total_q = _total(nuevos, precio_de)
            total_d = _total(actuales_comps, precio_de)
            ecu_n, ecu_d = _ecuacion(nuevos, clave_de), _ecuacion(actuales_comps, clave_de)
            cambios: list[CambioOut] = []
            if v.por_presupuesto != a.por_presupuesto:
                cambios.append(CambioOut(campo="Por presupuesto", origen=_sino(v.por_presupuesto),
                                         destino=_sino(a.por_presupuesto)))
            if ecu_n != ecu_d:
                cambios.append(CambioOut(campo="Precio", origen=_texto_precio(total_o, v.por_presupuesto),
                                         destino=_texto_precio(total_d, a.por_presupuesto)))
                if total_q != total_o and not v.por_presupuesto:
                    cambios.append(CambioOut(campo="Quedaría (galeno del destino)", origen=_plata(total_q),
                                             destino=_plata(total_d)))
                elif total_q == total_d and not v.por_presupuesto:
                    cambios.append(CambioOut(campo="Fórmula", origen="otra (mismo total)", destino="la actual"))
            if quantize_money(v.coseguro) != quantize_money(a.coseguro):
                cambios.append(CambioOut(campo="Coseguro", origen=_plata(v.coseguro), destino=_plata(a.coseguro)))
            if v.nomenclador_nivelado_id != a.nomenclador_nivelado_id:
                cambios.append(CambioOut(campo="Se factura por nomenclador",
                                         origen=_sino(v.nomenclador_nivelado_id),
                                         destino=_sino(a.nomenclador_nivelado_id)))
            if not cambios:
                plan.items.append(Item(IGUAL, _rotulo(v)))
                continue
            cambios.append(CambioOut(
                campo="Vigencia", origen=f"desde {_fmt(desde)}", destino=f"desde {_fmt(a.vigencia_desde)}"))
            plan.items.append(Item(
                CONFLICTO, _rotulo(v), clave=f"v:{v.id}>{a.id}", descripcion=a.descripcion or v.descripcion,
                cambios=cambios, bloqueo=_bloqueo([a], desde),
                sugerido=not (total_q == 0 and total_d != 0 and not v.por_presupuesto),
                data={"crear": [datos], "cerrar": [a], "desde": desde},
            ))
    plan.items.sort(key=lambda i: i.codigo)
    return plan


def _del_par(v: Valor, par: CodigoObraSocial, destino: int, desde: datetime.date) -> dict:
    """La fila a crear: el precio del origen con los datos que son del CÓDIGO en el destino
    (si ese conflicto se salteó, el precio nuevo no los cambia por la puerta de atrás)."""
    fila = rc.fila_valor(v, destino, desde)
    for campo in ("descripcion", "categoria", "complejidad", "requiere_autorizacion", "cantidad_ayudantes"):
        if getattr(par, campo) is not None:
            fila[campo] = getattr(par, campo)
    fila["sin_restriccion_especialidad"] = bool(par.sin_restriccion_especialidad)
    return fila


async def _aplicar_valores(
    db: AsyncSession, plan: Plan, destino: int, elegidas: set[str], res: PasoResultadoOut,
) -> None:
    filas: list[tuple[dict, list[dict]]] = []
    liberar: dict[tuple[str, datetime.date], list[tuple[int, Optional[int]]]] = {}
    for it in plan.items:
        if it.estado != NUEVO and not _sobrescribe(it, elegidas):
            continue
        for a in it.data["cerrar"]:
            liberar.setdefault((a.origen, it.data["desde"]), []).append(
                (a.nomenclador_id, a.especialidad_id_colegio))
        for v, comps, desde, par in it.data["crear"]:
            filas.append((_del_par(v, par, destino, desde), comps))
        if it.estado == NUEVO:
            res.creados += 1
        else:
            res.actualizados += 1

    for (org, desde), variantes in liberar.items():
        await service.liberar_vigencias(db, destino, org, variantes, desde)
    for lote in rc._lotes(filas):
        await service.persistir_valores_en_bloque(db, lote, motivo=MOTIVO_HISTORIAL)

    # Toda variante NE implica que su especialidad puede facturar el código.
    necesarias = {
        (f["codigo"], f["especialidad_id_colegio"]) for f, _ in filas
        if f["especialidad_id_colegio"] is not None
    }
    faltan = necesarias - {
        (cod, e) for cod, esps in (await _especialidades_de(db, destino)).items() for e in esps
    }
    if faltan:
        await db.execute(insert(ValorEspecialidad), [
            {"obra_social_nro": destino, "codigo": c, "especialidad_id_colegio": e} for c, e in sorted(faltan)
        ])


# ─── Vista previa y aplicación ───────────────────────────────────────────────

async def _documentacion(
    db: AsyncSession, body: CopiarOSIn, origen: ObrasSociales, destino: ObrasSociales,
) -> DocumentacionPreviaOut:
    async def _marcados(nro: int, codigos: Optional[set[int]] = None) -> int:
        consulta = select(func.count()).select_from(CodigoObraSocial).where(
            CodigoObraSocial.obra_social_nro == nro,
            CodigoObraSocial.requiere_documentacion.is_(True),
        )
        if codigos is not None:
            consulta = consulta.where(CodigoObraSocial.nomenclador_id.in_(codigos))
        return (await db.execute(consulta)).scalar_one()

    return DocumentacionPreviaOut(
        origen_habilitada=bool(origen.documentacion_digital),
        destino_habilitada=bool(destino.documentacion_digital),
        codigos_origen=await _marcados(origen.NRO_OBRASOCIAL, await _alcance_codigos(db, body)),
        codigos_destino_marcados=(
            0 if destino.documentacion_digital else await _marcados(destino.NRO_OBRASOCIAL)),
    )


async def _avisos(
    db: AsyncSession, body: CopiarOSIn, planes: list[Plan], virtual: Virtual,
    doc: Optional[DocumentacionPreviaOut],
) -> list[str]:
    avisos: list[str] = []
    destino = body.destino_obra_social_nro
    if doc and doc.codigos_origen:
        if not doc.destino_habilitada and not body.habilitar_documentacion:
            avisos.append(
                f"{doc.codigos_origen} código(s) del origen llevan documentación digital y el destino "
                "no la tiene habilitada: esa configuración no se copia (marcá «Habilitarla en el destino»).")
        elif not doc.destino_habilitada and doc.codigos_destino_marcados:
            avisos.append(
                f"Al habilitar la documentación digital, {doc.codigos_destino_marcados} código(s) del "
                "destino que ya estaban marcados empiezan a exigirla.")
        if not doc.origen_habilitada and (doc.destino_habilitada or body.habilitar_documentacion):
            avisos.append(
                "El origen no tiene la documentación digital habilitada: hoy sus códigos marcados no "
                "la exigen, pero en el destino sí la van a exigir.")

    codigos = next(p for p in planes if p.paso == "codigos")
    suspendidos = [
        i.codigo for i in codigos.items
        if i.estado in (NUEVO, CONFLICTO) and i.data[0].estado == "suspendido"
    ]
    if suspendidos:
        avisos.append(
            f"{len(suspendidos)} código(s) quedan suspendidos en el destino porque en el origen lo "
            f"están: {', '.join(suspendidos[:10])}{'…' if len(suspendidos) > 10 else ''}. Sus precios "
            "no se copian.")
    conservan = [i.codigo for i in codigos.items if i.aviso]
    if conservan:
        avisos.append(
            f"{len(conservan)} código(s) conservan especialidades o «sin restricción» que el origen no "
            f"tiene, porque hay un precio activo en el destino: {', '.join(conservan[:10])}"
            f"{'…' if len(conservan) > 10 else ''}.")

    valores = next((p for p in planes if p.paso == "valores"), None)
    if valores is None:
        return avisos
    habilitadas = {
        (cod, e) for cod, esps in (await _especialidades_de(db, destino)).items() for e in esps
    } | virtual.habilitadas
    nuevas = {
        (v.codigo, v.especialidad_id_colegio)
        for i in valores.items if i.estado == NUEVO
        for v, _, _, _ in i.data["crear"] if v.especialidad_id_colegio is not None
    } - habilitadas
    if nuevas:
        avisos.append(
            f"Se van a habilitar {len(nuevas)} especialidad(es) por código en el destino, porque los "
            "precios copiados son de esas especialidades.")
    ne_nuevos = {
        v.nomenclador_id for i in valores.items if i.estado == NUEVO
        for v, _, _, _ in i.data["crear"] if v.origen == "NE"
    }
    if ne_nuevos:
        con_nn = set((await db.execute(select(Valor.nomenclador_id).where(
            Valor.obra_social_nro == destino, Valor.origen == "NN", Valor.estado == "activo",
        ))).scalars())
        con_ne = set((await db.execute(select(Valor.nomenclador_id).where(
            Valor.obra_social_nro == destino, Valor.origen == "NE", Valor.estado == "activo",
        ))).scalars())
        pasan = len(ne_nuevos & con_nn - con_ne)
        if pasan:
            avisos.append(
                f"{pasan} código(s) del destino hoy cotizan por nomenclador nacional (NN): con el "
                "precio nuevo pasan a cotizar por el NE.")
    return avisos


async def previsualizar(db: AsyncSession, body: CopiarOSIn) -> CopiarOSPreviaOut:
    """Qué pasaría. No escribe."""
    origen = await _obra_social(db, body.origen_obra_social_nro)
    destino = await _obra_social(db, body.destino_obra_social_nro)
    planes: list[Plan] = []
    virtual = Virtual()
    if body.nomencladores:
        galenos = await _plan_galenos(db, body)
        planes.append(galenos)
        virtual.galenos = {
            (i.data[0].codigo, i.data[0].nivel): i.data[0] for i in galenos.items if i.estado == NUEVO
        }
    con_doc = bool(destino.documentacion_digital) or body.habilitar_documentacion
    codigos = await _plan_codigos(db, body, con_doc)
    planes.append(codigos)
    aplicados = [i.data[0] for i in codigos.items if i.estado in (NUEVO, CONFLICTO)]
    virtual.pares = {p.nomenclador_id: p for p in aplicados}
    esp_origen = await _especialidades_de(db, body.origen_obra_social_nro)
    virtual.habilitadas = {(p.codigo, e) for p in aplicados for e in esp_origen.get(p.codigo, set())}
    doc = await _documentacion(db, body, origen, destino)
    planes.append(await _plan_valores(db, body, virtual))

    return CopiarOSPreviaOut(
        origen_nombre=(origen.OBRA_SOCIAL or "").strip(),
        destino_nombre=(destino.OBRA_SOCIAL or "").strip(),
        bloques=[_bloque_out(p) for p in planes],
        avisos=await _avisos(db, body, planes, virtual, doc),
        documentacion=doc,
    )


async def _correr(db: AsyncSession, paso: str, trabajo) -> PasoResultadoOut:
    """Un bloque en su SAVEPOINT: planifica contra la base y aplica."""
    res = PasoResultadoOut(paso=paso)  # type: ignore[arg-type]
    omitidos: list[tuple[str, str]] = []
    try:
        async with db.begin_nested():
            plan = await trabajo(res, omitidos)
    except Exception as e:  # noqa: BLE001 — se informa, los demás bloques siguen
        motivo = e.detail if isinstance(e, HTTPException) else str(e)
        return PasoResultadoOut(paso=paso, estado="error", error=str(motivo)[:500])  # type: ignore[arg-type]
    res.iguales = sum(1 for i in plan.items if i.estado == IGUAL)
    if paso != "codigos":  # los códigos no se saltean: se aplican siempre
        res.salteados = sum(1 for i in plan.items if i.estado == CONFLICTO) - res.actualizados
    omitidos += [(i.motivo, i.codigo) for i in plan.items if i.estado == OMITIDO]
    res.omitidos = _motivos(omitidos)
    hecho = res.creados + res.actualizados
    res.estado = "ok" if not omitidos else ("parcial" if hecho else "omitido")
    return res


async def aplicar(db: AsyncSession, body: CopiarOSAplicarIn, usuario: Optional[str]) -> CopiarOSResultadoOut:
    """Copia. No hace commit."""
    origen = await _obra_social(db, body.origen_obra_social_nro)
    destino = await _obra_social(db, body.destino_obra_social_nro)
    elegidas = set(body.sobrescribir)
    dest_nro = destino.NRO_OBRASOCIAL
    origen_nro = origen.NRO_OBRASOCIAL
    con_doc = bool(destino.documentacion_digital) or body.habilitar_documentacion
    habilitar = body.habilitar_documentacion and not destino.documentacion_digital
    pasos: list[PasoResultadoOut] = []
    avisos: list[str] = []
    habilitada = False
    plan_codigos: Optional[Plan] = None

    async def _galenos(res, omitidos):
        plan = await _plan_galenos(db, body)
        await _aplicar_galenos(db, plan, dest_nro, elegidas, res, omitidos)
        return plan

    async def _codigos(res, omitidos):
        nonlocal habilitada, plan_codigos
        plan = plan_codigos = await _plan_codigos(db, body, con_doc)
        await _aplicar_codigos(db, plan, body, con_doc, usuario, res, omitidos, avisos)
        if habilitar:
            con_marca = select(CodigoObraSocial.nomenclador_id).where(
                CodigoObraSocial.obra_social_nro == origen_nro,
                CodigoObraSocial.requiere_documentacion.is_(True),
            )
            alcance = await _alcance_codigos(db, body)
            if alcance is not None:
                con_marca = con_marca.where(CodigoObraSocial.nomenclador_id.in_(alcance))
            copiados = (await db.execute(select(func.count()).select_from(CodigoObraSocial).where(
                CodigoObraSocial.obra_social_nro == dest_nro,
                CodigoObraSocial.requiere_documentacion.is_(True),
                CodigoObraSocial.nomenclador_id.in_(con_marca),
            ))).scalar_one()
            if copiados:
                obj = await _obra_social(db, dest_nro)
                obj.documentacion_digital = True
                await db.flush()
                habilitada = True
        return plan

    async def _valores(res, omitidos):
        plan = await _plan_valores(db, body, Virtual())
        await _aplicar_valores(db, plan, dest_nro, elegidas, res)
        return plan

    if body.nomencladores:
        pasos.append(await _correr(db, "galenos", _galenos))
    paso_codigos = await _correr(db, "codigos", _codigos)
    pasos.append(paso_codigos)
    pasos.append(await _correr(db, "valores", _valores))
    if paso_codigos.estado == "error":
        habilitada = False
    else:
        avisos += await _terminar_codigos(db, plan_codigos, body, con_doc, usuario)
    if habilitada:
        avisos.insert(0, "Se habilitó la documentación digital en la obra social destino.")
    return CopiarOSResultadoOut(pasos=pasos, avisos=avisos, documentacion_habilitada=habilitada)
