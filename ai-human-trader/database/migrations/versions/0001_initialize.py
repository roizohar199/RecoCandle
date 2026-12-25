from alembic import op
from sqlalchemy import JSON, Column, DateTime, Integer, String

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table("checkpoint", Column("id", Integer, primary_key=True),
                    Column("data", JSON, nullable=False))
    op.create_table("audit", Column("id", Integer, primary_key=True),
                    Column("event_id", String(64), nullable=False, unique=True),
                    Column("created_at", DateTime(timezone=True), nullable=False),
                    Column("kind", String(24), nullable=False),
                    Column("data", JSON, nullable=False))
    op.create_index("ix_audit_kind", "audit", ["kind"])
    op.create_table("bridge_nonce", Column("value", String(64), primary_key=True),
                    Column("created_at", Integer, nullable=False))
    op.create_index("ix_bridge_nonce_created_at", "bridge_nonce", ["created_at"])


def downgrade() -> None:
    op.drop_table("bridge_nonce")
    op.drop_table("audit")
    op.drop_table("checkpoint")
