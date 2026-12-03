"""Reparto de honorarios y gastos de una fila que se cobró por menos que su valor (`repartir_honorarios_gastos`).

Los casos son los renglones del pago 4392 contra la liquidación 122 del sistema anterior (OSSIMRA-Boreal 285
06/2026, Swiss Medical 350 07/2026, OMINT 243 06/2026): el resultado esperado es lo que liquidó el sistema
anterior. Pruebas puras: no tocan la base.
"""
from decimal import Decimal as D

import pytest

from app.modules.liquidacion.service import repartir_honorarios_gastos


class _Fila:
    """Doble de `DetalleFacturacionCMC`: sólo los campos que lee el reparto."""

    def __init__(self, tpo_funcion, honorarios, gastos, importe_total, cantidad=1, sesion=1, ayudante=0):
        self.tpo_funcion = tpo_funcion
        self.honorarios = honorarios
        self.gastos = gastos
        self.ayudante = ayudante
        self.importe_total = importe_total
        self.cantidad = cantidad
        self.sesion = sesion


@pytest.mark.parametrize(
    ("fila", "esperado"),
    [
        # Total cargado a mano por menos: los gastos quedan enteros y lo que falta sale de los honorarios.
        (_Fila("HG", "11250", "21300", "28750"), ("7450.00", "21300.00")),          # 2496, 180112
        (_Fila("HG", "8100", "17400", "18000"), ("600.00", "17400.00")),            # 9761, 180104
        (_Fila("HG", "7860", "3000", "7060"), ("4060.00", "3000.00")),              # 3118, 300109
        # Aunque los honorarios den negativos (2550, 170101).
        (_Fila("HG", "4912.50", "4000", "2612.50"), ("-1387.50", "4000.00")),
        # Con cantidad: los gastos de todas las unidades (2163, 020202).
        (_Fila("HG", "135700.54", "193599.09", "645330.30", cantidad=2), ("258132.12", "387198.18")),
        # Cantidad o sesión 2 cobrada como una unidad: honorarios y gastos de esa unidad (212, 9931).
        (_Fila("HG", "3150", "36000", "39150", cantidad=2), ("3150.00", "36000.00")),
        (_Fila("HG", "3150", "24000", "27150", cantidad=2), ("3150.00", "24000.00")),
        (_Fila("HG", "4050", "18000", "22050", sesion=2), ("4050.00", "18000.00")),
        # Cobrado entero: no se toca (9931 OMINT, ya corregido).
        (_Fila("HG", "10000", "17835.54", "55671.08", sesion=2), ("20000.00", "35671.08")),
        # Sin gastos o sin honorarios: todo lo pagado a la única parte.
        (_Fila("H", "17000", "0", "11500"), ("11500.00", "0.00")),
        (_Fila("HG", "17000", "0", "8000"), ("8000.00", "0.00")),
        (_Fila("G", "500", "200", "150"), ("0.00", "150.00")),
    ],
)
def test_reparto_como_el_sistema_anterior(fila, esperado):
    honorarios, gastos = repartir_honorarios_gastos(fila)
    assert (honorarios, gastos) == (D(esperado[0]), D(esperado[1]))
    assert honorarios + gastos == D(fila.importe_total)
