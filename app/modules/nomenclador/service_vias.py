"""
Motor de ajuste de precio por vía quirúrgica (tradicional / laparoscópica).

La vía ya NO se modela como un código distinto del nomenclador (ver
NomencladorCMC, que dejó de tener `proviene_de_id`): es un atributo de la
prestación (`detalle_facturacion.via`) y el precio laparoscópico se deriva acá,
en tiempo de cotización, a partir de los mismos componentes que produce
`calcular_precio_total`/`lookup_precio`. No se crean códigos ni `nm_valores`
nuevos para la variante laparoscópica.

Reglas de negocio (solo aplican a los galenos de cirugía adulto/infantil). La
regla que corresponde es la que regía a la FECHA DE PRÁCTICA, no la de hoy: una
obra social puede haber pasado de 7 a 10 niveles después de la práctica.
- Elegibilidad: el componente Honorarios debe ser calculable y su galeno debe
  ser `galeno_cirugia_adultos` o `galeno_cirugia_infantil`. La comparación es
  por literal, así que el slug importa: un galeno que sea el mismo en todo menos
  el nombre (`cirugia_adulto`, que convivió como segunda familia hasta el
  2026-08-27) no cotiza laparoscopía y el rechazo no explica por qué. Los slugs
  canónicos son los de `nm_galenos_plantilla.codigo`.
- Cuántos niveles: los del nomenclador nivelado con el que se cargó ese precio
  (`nm_valores.nomenclador_nivelado_id`). Si el precio no lo tiene (o no es de
  ese galeno), se cuentan los niveles del galeno vigentes a la fecha.
- 7 niveles: se cotiza con el nivel siguiente (nivel 5 → precio de nivel 6), con
  el galeno vigente a la fecha. Nivel tope (7) no admite laparoscopía.
- 10 niveles: recargo sobre TODOS los componentes (incluidos los que no usan el
  galeno de Honorarios, p. ej. Gastos). El porcentaje es el del nomenclador
  (`nm_nomenclador_nivelado.recargo_laparoscopia`).
- Cualquier otro código (Honorarios sin ese galeno, o galeno con una cantidad
  de niveles distinta de 7/10) rechaza con `ViaNoAplicableError`.
"""
from __future__ import annotations

import datetime
from decimal import Decimal
from typing import List, Optional

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.money import quantize_money
from app.db.models.nomenclador_cmc import Galeno, NomencladorNivelado
from app.modules.nomenclador.schemas import ComponenteLookupOut

VIA_TRADICIONAL = "T"
VIA_LAPAROSCOPICA = "L"
VIAS_VALIDAS = (VIA_TRADICIONAL, VIA_LAPAROSCOPICA)

# Únicos galenos para los que existe regla de recargo/salto por laparoscopía.
# La elegibilidad se decide por el galeno del componente Honorarios.
GALENOS_CON_LAPAROSCOPIA = ("galeno_cirugia_adultos", "galeno_cirugia_infantil")

NIVELES_SALTO_NIVEL = 7      # galeno de 7 niveles → cotiza el nivel siguiente
NIVELES_RECARGO = 10         # galeno de 10 niveles → recargo porcentual
# Sólo si el nomenclador de 10 niveles no tiene cargado su porcentaje.
RECARGO_10_NIVELES_PCT = Decimal("30")

_CONCEPTO_A_UNIDAD: dict[str, str] = {
    "Honorarios": "unidades_honorarios",
    "Ayudante": "unidades_ayudante",
    "Gastos": "unidades_gastos",
}


class ViaNoAplicableError(Exception):
    def __init__(self, message: str, status_code: int = 422):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


# Los cerrados por una rotación de precio quedan `activo=False` CON `vigencia_hasta`;
# los borrados a mano, `activo=False` sin ella.
_NO_BORRADO = or_(Galeno.activo == True, Galeno.vigencia_hasta.is_not(None))  # noqa: E712


def _vigente_a(fecha: datetime.date):
    return and_(
        _NO_BORRADO,
        Galeno.vigencia_desde <= fecha,
        or_(Galeno.vigencia_hasta.is_(None), Galeno.vigencia_hasta >= fecha),
    )


def _del_galeno(obra_social_nro: int, codigo_galeno: str):
    return and_(
        Galeno.obra_social_nro == obra_social_nro,
        Galeno.codigo == codigo_galeno,
        Galeno.nivel.is_not(None),
    )


async def niveles_vigentes(
    db: AsyncSession, obra_social_nro: int, codigo_galeno: str, fecha: datetime.date,
) -> List[int]:
    """Niveles distintos de (OS, codigo_galeno) vigentes a `fecha`, ordenados.
    Un galeno "de N niveles" es el que tiene N filas así.

    Hay precios que arrancan antes que su galeno (replicados desde otra O.S.): si a
    `fecha` no había ninguno, cuentan los del primero que vino después."""
    del_galeno = _del_galeno(obra_social_nro, codigo_galeno)

    async def en(dia: datetime.date) -> List[int]:
        stmt = select(Galeno.nivel).where(del_galeno, _vigente_a(dia)).distinct()
        return sorted(row[0] for row in (await db.execute(stmt)).all())

    niveles = await en(fecha)
    if niveles:
        return niveles
    primera = (await db.execute(
        select(func.min(Galeno.vigencia_desde))
        .where(del_galeno, _NO_BORRADO, Galeno.vigencia_desde > fecha)
    )).scalar()
    return await en(primera) if primera else []


async def _buscar_galeno_nivel(
    db: AsyncSession, obra_social_nro: int, codigo_galeno: str, nivel: int,
    fecha: datetime.date,
) -> Optional[Galeno]:
    """El galeno de ese nivel que regía a `fecha`; si no había, el primero posterior
    (ver `niveles_vigentes`)."""
    del_nivel = and_(_del_galeno(obra_social_nro, codigo_galeno), Galeno.nivel == nivel)
    vigente = (await db.execute(
        select(Galeno).where(del_nivel, _vigente_a(fecha))
        .order_by(Galeno.vigencia_desde.desc(), Galeno.id.desc())
    )).scalars().first()
    if vigente is not None:
        return vigente
    return (await db.execute(
        select(Galeno).where(del_nivel, _NO_BORRADO, Galeno.vigencia_desde > fecha)
        .order_by(Galeno.vigencia_desde, Galeno.id.desc())
    )).scalars().first()


async def _nomenclador_nivelado(db: AsyncSession, id_: int) -> Optional[NomencladorNivelado]:
    return await db.get(NomencladorNivelado, id_)


async def _nomenclador_de_n_niveles(
    db: AsyncSession, codigo_galeno: str, niveles: int,
) -> Optional[NomencladorNivelado]:
    stmt = select(NomencladorNivelado).where(
        NomencladorNivelado.galeno_codigo == codigo_galeno,
        NomencladorNivelado.niveles == niveles,
        NomencladorNivelado.tipo == "nivelado",
    ).order_by(NomencladorNivelado.id)
    return (await db.execute(stmt)).scalars().first()


async def _esquema_de_niveles(
    db: AsyncSession, obra_social_nro: int, codigo_galeno: str, nivel_origen: int,
    fecha: datetime.date, nomenclador_nivelado_id: Optional[int], memo: Optional[dict],
) -> tuple[int, Optional[NomencladorNivelado]]:
    """(cantidad de niveles, nomenclador) con que se cotizó el precio de esa fecha."""
    if nomenclador_nivelado_id is not None:
        nom = await _con_memo(memo, _nomenclador_nivelado, db, nomenclador_nivelado_id)
        if (nom is not None and nom.tipo == "nivelado"
                and nom.galeno_codigo == codigo_galeno and nivel_origen <= nom.niveles):
            return nom.niveles, nom
    cantidad = len(await _con_memo(memo, niveles_vigentes, db, obra_social_nro, codigo_galeno, fecha))
    nom = await _con_memo(memo, _nomenclador_de_n_niveles, db, codigo_galeno, cantidad)
    return cantidad, nom


def _requiere_unidad(galeno: Optional[Galeno], concepto: str) -> Optional[Decimal]:
    if galeno is None:
        return None
    return getattr(galeno, _CONCEPTO_A_UNIDAD.get(concepto, ""), None)


async def _con_memo(memo: Optional[dict], consulta, db: AsyncSession, *args):
    if memo is None:
        return await consulta(db, *args)
    clave = (consulta.__name__, args)
    if clave not in memo:
        memo[clave] = await consulta(db, *args)
    return memo[clave]


async def ajustar_componentes_por_via(
    db: AsyncSession,
    obra_social_nro: int,
    componentes: List[ComponenteLookupOut],
    via: str,
    *,
    fecha: datetime.date,
    nomenclador_nivelado_id: Optional[int] = None,
    memo: Optional[dict] = None,
) -> tuple[List[ComponenteLookupOut], Decimal, Optional[int]]:
    """Ajusta los componentes de un precio ya calculado según la vía solicitada.

    Puro respecto de la persistencia: no escribe nada, solo transforma la lista
    de componentes que ya produjo `calcular_precio_total`/`lookup_precio`. Sirve
    igual para cotizar, para el snapshot que se guarda en la prestación, y para
    listados (reportes/tabla de valores).

    Retorna (componentes_ajustados, precio_total, nivel_cotizado).
    Lanza `ViaNoAplicableError` si `via == VIA_LAPAROSCOPICA` y el código no admite
    laparoscopía (código fuera del universo cirugía adulto/infantil, o nivel tope).

    `fecha`: la de la práctica (la misma con la que se buscó el precio).
    `nomenclador_nivelado_id`: el del `Valor` de ese precio.

    `memo`: dict que comparte quien ajusta muchas filas seguidas, para consultar cada
    galeno una sola vez.
    """
    if via != VIA_LAPAROSCOPICA:
        total = quantize_money(sum((c.subtotal for c in componentes), Decimal("0")))
        return list(componentes), total, None

    comp_hon = next((c for c in componentes if c.concepto == "Honorarios"), None)
    if comp_hon is None or comp_hon.tipo != "calculable" or not comp_hon.galeno_codigo:
        raise ViaNoAplicableError(
            "El código no admite vía laparoscópica: no tiene un componente de "
            "Honorarios calculable por galeno"
        )

    codigo_galeno = comp_hon.galeno_codigo
    if codigo_galeno not in GALENOS_CON_LAPAROSCOPIA:
        raise ViaNoAplicableError(
            f"El código no admite vía laparoscópica: Honorarios usa el galeno "
            f"'{codigo_galeno}'"
        )

    nivel_origen = comp_hon.galeno_nivel
    if nivel_origen is None:
        raise ViaNoAplicableError(
            f"El código no admite vía laparoscópica: el galeno '{codigo_galeno}' "
            f"no está nivelado"
        )

    cantidad_niveles, nomenclador = await _esquema_de_niveles(
        db, obra_social_nro, codigo_galeno, nivel_origen, fecha, nomenclador_nivelado_id, memo,
    )

    if cantidad_niveles == NIVELES_RECARGO:
        porcentaje = nomenclador.recargo_laparoscopia if nomenclador else None
        if porcentaje is None:
            porcentaje = RECARGO_10_NIVELES_PCT
        factor = 1 + Decimal(porcentaje) / 100
        ajustados = [
            ComponenteLookupOut(
                componente_id=c.componente_id,
                concepto=c.concepto,
                tipo=c.tipo,
                galeno_id=c.galeno_id,
                galeno_codigo=c.galeno_codigo,
                galeno_nivel=c.galeno_nivel,
                cantidad=c.cantidad,
                valor_unitario=c.valor_unitario,
                subtotal=quantize_money(c.subtotal * factor),
            )
            for c in componentes
        ]
        total = quantize_money(sum((c.subtotal for c in ajustados), Decimal("0")))
        return ajustados, total, nivel_origen

    if cantidad_niveles == NIVELES_SALTO_NIVEL:
        if nivel_origen >= NIVELES_SALTO_NIVEL:
            raise ViaNoAplicableError(
                f"Nivel {nivel_origen} es el tope del galeno '{codigo_galeno}'; "
                f"no admite laparoscopía"
            )
        nivel_destino = nivel_origen + 1
        galeno_origen = await _con_memo(
            memo, _buscar_galeno_nivel, db, obra_social_nro, codigo_galeno, nivel_origen, fecha
        )
        galeno_destino = await _con_memo(
            memo, _buscar_galeno_nivel, db, obra_social_nro, codigo_galeno, nivel_destino, fecha
        )
        if galeno_destino is None:
            raise ViaNoAplicableError(
                f"No hay galeno de '{codigo_galeno}' nivel {nivel_destino} para la "
                f"fecha de práctica: no se puede cotizar la vía laparoscópica"
            )

        ajustados = []
        for c in componentes:
            if c.tipo != "calculable" or c.galeno_codigo != codigo_galeno or c.cantidad == 0:
                ajustados.append(c)
                continue
            u_origen = _requiere_unidad(galeno_origen, c.concepto)
            u_destino = _requiere_unidad(galeno_destino, c.concepto)
            if u_origen:
                cantidad = (c.cantidad * u_destino / u_origen) if u_destino else c.cantidad
            elif u_destino:
                cantidad = u_destino
            else:
                cantidad = c.cantidad
            cantidad = Decimal(cantidad).quantize(Decimal("0.0001"))
            subtotal = quantize_money(cantidad * galeno_destino.valor_unitario)
            ajustados.append(ComponenteLookupOut(
                componente_id=c.componente_id,
                concepto=c.concepto,
                tipo=c.tipo,
                galeno_id=galeno_destino.id,
                galeno_codigo=galeno_destino.codigo,
                galeno_nivel=galeno_destino.nivel,
                cantidad=cantidad,
                valor_unitario=galeno_destino.valor_unitario,
                subtotal=subtotal,
            ))
        total = quantize_money(sum((c.subtotal for c in ajustados), Decimal("0")))
        return ajustados, total, nivel_destino

    raise ViaNoAplicableError(
        f"El galeno '{codigo_galeno}' de la OS {obra_social_nro} tiene {cantidad_niveles} "
        f"niveles; la laparoscopía solo está definida para galenos de "
        f"{NIVELES_SALTO_NIVEL} o {NIVELES_RECARGO} niveles"
    )
