"""Add private notes to saved reading-list entries."""
from alembic import op
import sqlalchemy as sa

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("reading_list", sa.Column("note", sa.String(2000), nullable=False, server_default=""))


def downgrade():
    op.drop_column("reading_list", "note")
