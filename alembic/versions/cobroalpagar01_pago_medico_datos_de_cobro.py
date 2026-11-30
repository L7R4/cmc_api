"""`pago_medico.cobro_*`: los datos de cobro de cada socio, congelados al marcar el pago como pagado (H-020)

Los archivos del banco de un pago se arman cuando alguien los baja. Antes tomaban siempre el CBU, el CUIT y el medio
de cobro que el socio tiene HOY en su ficha, así que bajar de nuevo el archivo de un pago ya pagado podía no coincidir
con lo que se transfirió. Al marcar el pago como pagado se copian esos datos acá y los archivos salen de esta copia.
Mientras el pago está cerrado sin pagar las columnas quedan NULL y valen los de la ficha (así una corrección llega
al archivo antes de transferir). En producción se aplica con `scripts/cobro_al_pagar_2026-11-29.sql`, ANTES de
desplegar la API.

Revision ID: cobroalpagar01
Revises: fechaprescr01
Create Date: 2026-11-29
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "cobroalpagar01"
down_revision: Union[str, Sequence[str], None] = "fechaprescr01"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLA = "pago_medico"
COLUMNAS = (
    ("cobro_medio", sa.String(20)),
    ("cobro_cbu_santander", sa.String(22)),
    ("cobro_cbu_otro_banco", sa.String(22)),
    ("cobro_cuit", sa.String(12)),
)


def _existentes() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLA)}


def upgrade() -> None:
    hay = _existentes()
    for nombre, tipo in COLUMNAS:
        if nombre not in hay:
            op.add_column(TABLA, sa.Column(nombre, tipo, nullable=True))


def downgrade() -> None:
    hay = _existentes()
    for nombre, _ in COLUMNAS:
        if nombre in hay:
            op.drop_column(TABLA, nombre)
