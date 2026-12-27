"""高风险任务的派工批准：批准时间和当时的任务内容摘要"""
import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("task", sa.Column("approval", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("task", "approval")
