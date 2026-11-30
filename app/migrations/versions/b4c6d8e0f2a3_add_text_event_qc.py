"""Add post-link text scan quality findings.

Revision ID: b4c6d8e0f2a3
Revises: a3b5c7d9e1f2
"""

from alembic import op
import sqlalchemy as sa

revision = "b4c6d8e0f2a3"
down_revision = "a3b5c7d9e1f2"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "livestream_frame_text_events",
        sa.Column("qc_reasons", sa.JSON(), nullable=True),
    )


def downgrade():
    op.drop_column("livestream_frame_text_events", "qc_reasons")
