"""Add Pedro Pimenta's additional two-month suspension.

Revision ID: d6e8f0a2b4c5
Revises: c5d7e9f1a3b4
Create Date: 2026-12-08
"""

from alembic import op
import sqlalchemy as sa


revision = "d6e8f0a2b4c5"
down_revision = "c5d7e9f1a3b4"
branch_labels = None
depends_on = None


def upgrade():
    # Two calendar months from November 20; end_date is inclusive.
    connection = op.get_bind()
    connection.execute(
        sa.text(
            "INSERT INTO suspensions (id, athlete_name, start_date, end_date, reason, suspending_org) VALUES "
            "('34772795-6ec0-4dcd-bee2-c16fda3f35d0', 'Pedro Alex dos Santos Pimenta', "
            "'2026-11-20 00:00:00', '2027-01-19 23:59:59', "
            "'Violation of terms of ineligibility', 'USADA')"
        )
    )


def downgrade():
    connection = op.get_bind()
    connection.execute(
        sa.text(
            "DELETE FROM suspensions WHERE id = "
            "'34772795-6ec0-4dcd-bee2-c16fda3f35d0'"
        )
    )
