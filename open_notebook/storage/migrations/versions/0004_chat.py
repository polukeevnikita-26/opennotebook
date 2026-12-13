"""Persist notebook chat turns independently of source records."""
from alembic import op
import sqlalchemy as sa

revision = "0004_chat"
down_revision = "0003_studio"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "chat_turns",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("notebook_id", sa.String(36), sa.ForeignKey("notebooks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("question", sa.Text, nullable=False),
        sa.Column("result", sa.JSON, nullable=False),
        sa.Column("created_at", sa.String, nullable=False),
    )
    op.create_index("ix_chat_turns_notebook_id", "chat_turns", ["notebook_id", "id"])


def downgrade():
    op.drop_table("chat_turns")
