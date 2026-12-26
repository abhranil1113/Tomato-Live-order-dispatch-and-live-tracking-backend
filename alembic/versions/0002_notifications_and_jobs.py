"""Add notifications and scheduled_jobs tables safely.

Revision ID: 0002_notifications_and_jobs
Revises: 0001_initial
"""
from alembic import op
import sqlalchemy as sa

revision = "0002_notifications_and_jobs"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def _ensure_table(name, columns, indexes):
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table(name, schema="public"):
        op.create_table(name, *columns)
        inspector = sa.inspect(bind)
    else:
        existing_columns = {
            column["name"]
            for column in inspector.get_columns(name, schema="public")
        }
        expected_columns = {column.name for column in columns}

        missing = expected_columns - existing_columns
        if missing:
            raise RuntimeError(
                f"Existing table {name} is incomplete. "
                f"Missing columns: {sorted(missing)}"
            )

    existing_indexes = {
        index["name"]
        for index in inspector.get_indexes(name, schema="public")
    }

    for index_name, index_columns in indexes:
        if index_name not in existing_indexes:
            op.create_index(index_name, name, index_columns)


def upgrade():
    _ensure_table(
        "notifications",
        [
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("order_id", sa.String(36), sa.ForeignKey("orders.id", ondelete="SET NULL")),
            sa.Column("event_type", sa.String(40), nullable=False),
            sa.Column("title", sa.String(160), nullable=False),
            sa.Column("message", sa.String(500), nullable=False),
            sa.Column("payload", sa.JSON(), nullable=False),
            sa.Column("is_read", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("idempotency_key", sa.String(200), nullable=False, unique=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("read_at", sa.DateTime(timezone=True)),
        ],
        [
            ("ix_notifications_user_id", ["user_id"]),
            ("ix_notifications_order_id", ["order_id"]),
            ("ix_notifications_event_type", ["event_type"]),
            ("ix_notifications_is_read", ["is_read"]),
            ("ix_notifications_user_read_created", ["user_id", "is_read", "created_at"]),
        ],
    )

    _ensure_table(
        "scheduled_jobs",
        [
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("job_type", sa.String(60), nullable=False),
            sa.Column("payload", sa.JSON(), nullable=False),
            sa.Column("scheduled_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("status", sa.String(20), nullable=False, server_default="PENDING"),
            sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="3"),
            sa.Column("locked_at", sa.DateTime(timezone=True)),
            sa.Column("locked_by", sa.String(120)),
            sa.Column("last_error", sa.String(1000)),
            sa.Column("idempotency_key", sa.String(200), nullable=False, unique=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("completed_at", sa.DateTime(timezone=True)),
        ],
        [
            ("ix_scheduled_jobs_job_type", ["job_type"]),
            ("ix_scheduled_jobs_scheduled_at", ["scheduled_at"]),
            ("ix_scheduled_jobs_status", ["status"]),
            ("ix_scheduled_jobs_status_scheduled", ["status", "scheduled_at"]),
            ("ix_scheduled_jobs_type_status", ["job_type", "status"]),
        ],
    )


def downgrade():
    op.drop_table("scheduled_jobs")
    op.drop_table("notifications")
