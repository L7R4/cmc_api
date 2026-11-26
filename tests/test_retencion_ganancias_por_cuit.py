"""Retención de Ganancias por CUIT (H-012): la cuenta pura, sin base de datos."""
import random
from decimal import Decimal

from app.modules.retenciones.calculo import (
    Escala,
    Tramo,
    cuit_de_agrupacion,
    repartir_en_centavos,
    retencion_del_pago,
)

D = Decimal

# La escala de personas a mano (la del ensayo de retenciones): si alguien rompe calculo.py, esto lo nota.
PERSONA = Escala(
    id=1,
    tipo_sujeto="persona",
    minimo_no_imponible=D("160000"),
    retencion_minima=D("50"),
    tramos=tuple(
        Tramo(D(d), None if h is None else D(h), D(f), D(p))
        for d, h, f, p in (
            (0, 71000, 0, 5), (71000, 142000, 3550, 9), (142000, 213000, 9940, 12), (213000, 284000, 18460, 15),
            (284000, 426000, 29110, 19), (426000, 568000, 56090, 23), (568000, 852000, 88750, 27), (852000, None, 165430, 31),
        )
    ),
)


def test_cuit_de_agrupacion_solo_con_cuit_valido():
    assert cuit_de_agrupacion("20056737422") == "20056737422"
    assert cuit_de_agrupacion("20-05673742-2") == "20056737422"      # con guiones
    assert cuit_de_agrupacion("30598305796") == "30598305796"
    for malo in (None, "", "0", "11111111111", "20056737423", "2005673742", "abc"):
        assert cuit_de_agrupacion(malo) is None, malo


def test_el_reparto_suma_siempre_el_total_y_es_proporcional():
    rnd = random.Random(12)
    for _ in range(500):
        n = rnd.randint(2, 6)
        pesos = {i + 1: D(rnd.randint(0, 3_000_000)) / 100 for i in range(n)}
        total = D(rnd.randint(0, 90_000_000)) / 100
        partes = repartir_en_centavos(total, pesos)
        assert sum(partes.values()) == total
        assert all(p >= 0 for p in partes.values())
        if sum(pesos.values()) > 0:
            # nadie se desvía de su parte exacta en más de un centavo
            suma = sum(pesos.values())
            for k, p in pesos.items():
                assert abs(partes[k] - total * p / suma) <= D("0.01")


def test_reparto_casos_borde():
    assert repartir_en_centavos(D("100"), {1: D("1"), 2: D("1"), 3: D("1")}) == {1: D("33.34"), 2: D("33.33"), 3: D("33.33")}
    assert repartir_en_centavos(D("10.00"), {7: D("0"), 8: D("0")}) == {7: D("5.00"), 8: D("5.00")}   # nadie pesa: parejo
    assert repartir_en_centavos(D("10.00"), {1: D("-5"), 2: D("20")}) == {1: D("0.00"), 2: D("10.00")}  # el negativo cuenta cero
    assert repartir_en_centavos(D("0.00"), {1: D("3"), 2: D("4")}) == {1: D("0.00"), 2: D("0.00")}
    assert repartir_en_centavos(D("5.00"), {}) == {}


def test_caso_del_hallazgo_h012_acumulado_por_cuit_retiene_mas_que_por_socio():
    # Bases del mes de dos socios con el mismo CUIT (los números del hallazgo)
    a, b = D("1886503.75"), D("623632.59")
    por_socio_a, _ = retencion_del_pago(a, D("0"), PERSONA)
    por_socio_b, _ = retencion_del_pago(b, D("0"), PERSONA)
    assert por_socio_a == D("436526.16")
    suelto = por_socio_a + por_socio_b

    del_cuit, a_retener = retencion_del_pago(a + b, D("0"), PERSONA)
    assert del_cuit == D("629852.27")
    assert a_retener == del_cuit
    assert del_cuit - suelto > D("128000")            # la sub-retención que tenía el cálculo por socio

    partes = repartir_en_centavos(a_retener, {1: a, 2: b})
    assert sum(partes.values()) == a_retener
    assert partes[1] > partes[2]                      # el que cobró más, retiene más


def test_lo_retenido_en_otros_pagos_del_cuit_se_descuenta_una_sola_vez():
    # Un primer pago retuvo $100.000 entre todos los socios del CUIT; el segundo sólo retiene lo que falta
    base_mes = D("2510136.34")
    del_mes, en_este = retencion_del_pago(base_mes, D("100000"), PERSONA)
    assert en_este == del_mes - D("100000")
    # Si ya se retuvo de más, no se devuelve
    _, nada = retencion_del_pago(D("500000"), D("999999"), PERSONA)
    assert nada == D("0.00")


def test_un_solo_socio_da_lo_mismo_que_antes():
    # Con un único socio por CUIT el cálculo es el de siempre: el reparto entre uno le deja todo.
    base = D("1886503.75")
    _, toca = retencion_del_pago(base, D("0"), PERSONA)
    assert repartir_en_centavos(toca, {5: base}) == {5: toca}
