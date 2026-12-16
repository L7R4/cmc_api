"""Recargo por vía laparoscópica en los nomencladores de 10 niveles

`nm_nomenclador_nivelado.recargo_laparoscopia` (porcentaje). Estaba fijo en el código en
25 % y son 30 %. Mismo cambio que `scripts/recargo_laparoscopia_2026-12-16.sql`.

Revision ID: recargolap01
Revises: docmed001
Create Date: 2026-12-16
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "recargolap01"
down_revision: Union[str, Sequence[str], None] = "docmed001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columnas() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns("nm_nomenclador_nivelado")}


def upgrade() -> None:
    if "recargo_laparoscopia" not in _columnas():
        op.add_column(
            "nm_nomenclador_nivelado",
            sa.Column("recargo_laparoscopia", sa.DECIMAL(5, 2), nullable=True),
        )
    op.execute(
        "UPDATE nm_nomenclador_nivelado SET recargo_laparoscopia = 30 "
        "WHERE tipo = 'nivelado' AND niveles = 10 AND recargo_laparoscopia IS NULL"
    )


def downgrade() -> None:
    if "recargo_laparoscopia" in _columnas():
        op.drop_column("nm_nomenclador_nivelado", "recargo_laparoscopia")
