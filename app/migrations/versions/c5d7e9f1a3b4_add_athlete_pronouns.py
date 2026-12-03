"""add athlete pronouns

Revision ID: c5d7e9f1a3b4
Revises: b4c6d8e0f2a3
Create Date: 2026-12-03
"""

from alembic import op
import sqlalchemy as sa

revision = "c5d7e9f1a3b4"
down_revision = "b4c6d8e0f2a3"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("athletes", schema=None) as batch_op:
        batch_op.add_column(sa.Column("pronouns", sa.String(), nullable=True))


def downgrade():
    with op.batch_alter_table("athletes", schema=None) as batch_op:
        batch_op.drop_column("pronouns")
