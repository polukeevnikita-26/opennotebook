"""Create research notebooks, durable source states, content, and segments."""

import sqlalchemy as sa
from alembic import op

revision = "0001_research"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "notebooks",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("description", sa.Text()),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.Column("updated_at", sa.String(), nullable=False),
        sa.Column("metadata", sa.JSON(), nullable=False),
    )
    op.create_table(
        "sources",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("notebook_id", sa.String(36), sa.ForeignKey("notebooks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_type", sa.String(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("author", sa.Text()),
        sa.Column("original_url", sa.Text()),
        sa.Column("file_hash", sa.String(64)),
        sa.Column("published_at", sa.String()),
        sa.Column("imported_at", sa.String(), nullable=False),
        sa.Column("updated_at", sa.String(), nullable=False),
        sa.Column("language", sa.String()),
        sa.Column("content_hash", sa.String(64)),
        sa.Column("processing_status", sa.String(), nullable=False),
        sa.Column("extraction_method", sa.String()),
        sa.Column("metadata", sa.JSON(), nullable=False),
        sa.Column("error_details", sa.JSON()),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.UniqueConstraint("notebook_id", "file_hash", name="uq_source_file"),
        sa.UniqueConstraint("notebook_id", "original_url", name="uq_source_url"),
    )
    op.create_index("ix_source_queue", "sources", ["processing_status", "updated_at", "id"])
    op.create_index("ix_source_notebook", "sources", ["notebook_id"])
    op.create_table(
        "source_content",
        sa.Column("source_id", sa.String(36), sa.ForeignKey("sources.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("raw_content", sa.JSON()),
        sa.Column("normalized_content", sa.JSON()),
    )
    op.create_table(
        "content_segments",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("source_id", sa.String(36), sa.ForeignKey("sources.id", ondelete="CASCADE"), nullable=False),
        sa.Column("sequence_number", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("section_title", sa.Text()),
        sa.Column("page_number", sa.Integer()),
        sa.Column("timestamp_start", sa.Float()),
        sa.Column("timestamp_end", sa.Float()),
        sa.Column("sheet_name", sa.Text()),
        sa.Column("cell_range", sa.String()),
        sa.Column("metadata", sa.JSON(), nullable=False),
        sa.UniqueConstraint("source_id", "sequence_number", name="uq_segment_sequence"),
    )


def downgrade():
    op.drop_table("content_segments")
    op.drop_table("source_content")
    op.drop_index("ix_source_notebook", table_name="sources")
    op.drop_index("ix_source_queue", table_name="sources")
    op.drop_table("sources")
    op.drop_table("notebooks")
