from __future__ import annotations

import datetime
from decimal import Decimal
from typing import List, Literal, Optional

from pydantic import BaseModel, Field


# ================================================
# Liquidacion por obra social
# ================================================
class LiquidacionCreate(BaseModel):
    """Agrega una factura al pago. El período sale de la factura."""
    pago_id: int
    obra_social_id: int
    factura_id: int = Field(..., description="facturacion.id_prestaciones")
    porcentaje_pago: Decimal = Field(
        Decimal("100"), description="Porcentaje de lo facturado que se paga a los médicos (IOSCOR 98 / 98,4; el resto 100)",
    )


class LiquidacionPorcentajeUpdate(BaseModel):
    """Cambia el porcentaje de pago de una factura que ya está en un pago abierto."""
    porcentaje_pago: Decimal


class LiquidacionRead(BaseModel):
    id: int
    pago_id: int
    obra_social_id: int
    # Sólo en el listado de facturas de un pago.
    obra_social_nombre: Optional[str] = None
    mes_periodo: int
    anio_periodo: int
    nro_factura: Optional[str] = None
    factura_id: Optional[int] = None
    factura_version: Optional[int] = None
    total_honorarios: Decimal
    total_gastos: Decimal
    total_bruto: Decimal
    total_debitos: Decimal
    total_creditos: Decimal
    total_neto: Decimal
    porcentaje_pago: Decimal = Decimal("100.00")
    # Sólo al agregar la factura al pago: cuántas prestaciones entraron y cuáles no.
    resumen_carga: Optional[dict] = None

    class Config:
        from_attributes = True


# ================================================
# Detalle liquidacion por obra social
# ================================================
class DetalleLiquidacionRead(BaseModel):
    id: int
    liquidacion_id: int
    medico_id: int
    obra_social_id: int
    prestacion_id: Optional[int] = None
    fuente: str = "ga"
    cmc_detalle_id: Optional[int] = None
    honorarios: Decimal
    gastos: Decimal
    importe_total: Decimal
    pagado: Decimal

    class Config:
        from_attributes = True


# ================================================
# Vista enriquecida de detalles
# ================================================
class AjusteVistaRow(BaseModel):
    """Ajuste dentro de la vista de detalles."""
    ajuste_id: int
    tipo: Literal["C", "D"]
    honorarios: float = 0
    gastos: float = 0
    total: float = 0
    obs: Optional[str] = None


class DetalleVistaRow(BaseModel):
    det_id: int
    socio: int | str
    nombreSocio: str
    matri: int | str | None
    nroOrden: int | str
    fecha: str
    codigo: str | int
    nroAfiliado: str | None
    afiliado: str | None
    xCant: str
    porcentaje: float
    honorarios: float
    gastos: float
    coseguro: float
    importe_total: float
    pagado: float
    debitos_creditos_list: List[AjusteVistaRow] = Field(default_factory=list)
    total: float


# ================================================
# Recibo
# ================================================
class ReciboRead(BaseModel):
    id: int
    nro_recibo: str
    pago_id: int
    medico_id: int
    total_neto: Decimal
    emision_timestamp: Optional[datetime.datetime] = None
    estado: str

    class Config:
        from_attributes = True


class MiReciboItem(BaseModel):
    """Un recibo emitido, visto por el médico dueño: sin el id del médico ni el del resumen interno."""
    id: int
    nro_recibo: str
    pago_id: int
    anio: int
    mes: int
    descripcion: Optional[str] = None
    total_neto: Decimal
    estado: str
    emision_timestamp: Optional[datetime.datetime] = None
    # Cierre del pago: la «fecha de pago» que muestra el recibo.
    cierre_timestamp: Optional[datetime.datetime] = None


class MiReciboDetalle(MiReciboItem):
    detalle_json: Optional[dict] = None

