"""A quién se le pide la documentación digital de cada código en cada obra social

* `nm_codigo_obra_social.documentacion_alcance`: 'todos' | 'solo' | 'excepto'.
* `documentacion_codigo_medico`: los médicos de 'solo' o de 'excepto'.

Mismo cambio que `scripts/prod_2026-12-14/02_documentacion_por_medico.sql`.

Revision ID: docmed001
Revises: cobroalpagar01
Create Date: 2026-12-14
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "docmed001"
down_revision: Union[str, Sequence[str], None] = "cobroalpagar01"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if "documentacion_alcance" not in {c["name"] for c in sa.inspect(bind).get_columns("nm_codigo_obra_social")}:
        op.add_column(
            "nm_codigo_obra_social",
            sa.Column(
                "documentacion_alcance", sa.Enum("todos", "solo", "excepto"),
                nullable=False, server_default="todos",
            ),
        )
    if "documentacion_codigo_medico" not in sa.inspect(bind).get_table_names():
        op.create_table(
            "documentacion_codigo_medico",
            sa.Column(
                "codigo_os_id", sa.Integer(),
                sa.ForeignKey("nm_codigo_obra_social.id", ondelete="CASCADE"),
                primary_key=True, autoincrement=False,
            ),
            sa.Column("nro_socio", sa.BigInteger(), primary_key=True, autoincrement=False),
            sa.Column("desde", sa.TIMESTAMP(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
            sa.Column("agregado_por", sa.String(30)),
            mysql_engine="InnoDB",
            mysql_charset="utf8mb4",
            mysql_collate="utf8mb4_unicode_ci",
        )
        op.create_index("ix_documentacion_codigo_medico_socio", "documentacion_codigo_medico", ["nro_socio"])


def downgrade() -> None:
    op.drop_table("documentacion_codigo_medico")
    op.drop_column("nm_codigo_obra_social", "documentacion_alcance")
