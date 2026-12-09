"""Index existing and future content segments for full-text search."""

from alembic import op

revision = "0002_segment_search"
down_revision = "0001_research"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE VIRTUAL TABLE segment_search USING fts5(
            text, section_title, sheet_name, cell_range, content='content_segments',
            content_rowid='rowid', tokenize='unicode61 remove_diacritics 2'
        )
    """)
    op.execute("""
        CREATE TRIGGER segment_search_insert AFTER INSERT ON content_segments BEGIN
            INSERT INTO segment_search(rowid, text, section_title, sheet_name, cell_range)
            VALUES (new.rowid, new.text, new.section_title, new.sheet_name, new.cell_range);
        END
    """)
    op.execute("""
        CREATE TRIGGER segment_search_delete AFTER DELETE ON content_segments BEGIN
            INSERT INTO segment_search(segment_search, rowid, text, section_title, sheet_name, cell_range)
            VALUES ('delete', old.rowid, old.text, old.section_title, old.sheet_name, old.cell_range);
        END
    """)
    op.execute("""
        CREATE TRIGGER segment_search_update AFTER UPDATE ON content_segments BEGIN
            INSERT INTO segment_search(segment_search, rowid, text, section_title, sheet_name, cell_range)
            VALUES ('delete', old.rowid, old.text, old.section_title, old.sheet_name, old.cell_range);
            INSERT INTO segment_search(rowid, text, section_title, sheet_name, cell_range)
            VALUES (new.rowid, new.text, new.section_title, new.sheet_name, new.cell_range);
        END
    """)
    op.execute("INSERT INTO segment_search(segment_search) VALUES ('rebuild')")


def downgrade():
    op.execute("DROP TRIGGER segment_search_update")
    op.execute("DROP TRIGGER segment_search_delete")
    op.execute("DROP TRIGGER segment_search_insert")
    op.execute("DROP TABLE segment_search")
