"""Persist notes and bounded source research jobs without changing source content."""
from alembic import op
import sqlalchemy as sa

revision = "0003_studio"
down_revision = "0002_segment_search"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("notes",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("notebook_id", sa.String(36), sa.ForeignKey("notebooks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("title", sa.Text, nullable=False), sa.Column("body", sa.Text, nullable=False),
        sa.Column("kind", sa.String, nullable=False), sa.Column("report", sa.JSON),
        sa.Column("version", sa.Integer, nullable=False), sa.Column("archived", sa.Boolean, nullable=False),
        sa.Column("created_at", sa.String, nullable=False), sa.Column("updated_at", sa.String, nullable=False))
    op.create_index("ix_notes_notebook_id", "notes", ["notebook_id"])
    op.create_table("research_jobs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("notebook_id", sa.String(36), sa.ForeignKey("notebooks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("topic", sa.Text, nullable=False), sa.Column("source_ids", sa.JSON, nullable=False),
        sa.Column("model", sa.Text, nullable=False), sa.Column("status", sa.String, nullable=False),
        sa.Column("progress", sa.Integer, nullable=False), sa.Column("stage", sa.Text, nullable=False),
        sa.Column("note_id", sa.String(36), sa.ForeignKey("notes.id", ondelete="SET NULL")),
        sa.Column("error", sa.JSON), sa.Column("created_at", sa.String, nullable=False), sa.Column("updated_at", sa.String, nullable=False))
    op.create_index("ix_research_jobs_notebook_id", "research_jobs", ["notebook_id"])


def downgrade():
    op.drop_table("research_jobs")
    op.drop_table("notes")
