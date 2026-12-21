"""Initial Tomato Live schema.

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-21
"""
from alembic import op

from app.models import Base

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The ORM metadata is the single schema definition; Alembic still records
    # this version so later revisions can safely evolve the schema.
    Base.metadata.create_all(bind=op.get_bind())


def downgrade() -> None:
    Base.metadata.drop_all(bind=op.get_bind())
