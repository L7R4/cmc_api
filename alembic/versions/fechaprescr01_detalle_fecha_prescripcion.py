"""`detalle_facturacion.fecha_prescripcion` (O.S. 426 y 271)

Fecha en que se prescribió la práctica. La API la exige sólo en las obras sociales de
`facturacion.service.OBRAS_CON_FECHA_PRESCRIPCION`; en el resto y en las filas anteriores
queda NULL. En producción se aplica con `scripts/fecha_prescripcion_2026-11-29.sql`,
ANTES de desplegar la API.

Revision ID: fechaprescr01
Revises: fallecido01
Create Date: 2026-11-29
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "fechaprescr01"
down_revision: Union[str, Sequence[str], None] = "fallecido01"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLA = "detalle_facturacion"
COLUMNA = "fecha_prescripcion"


def _existe() -> bool:
    return COLUMNA in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLA)}


def upgrade() -> None:
    if not _existe():
        op.add_column(TABLA, sa.Column(COLUMNA, sa.Date(), nullable=True))


def downgrade() -> None:
    if _existe():
        op.drop_column(TABLA, COLUMNA)
