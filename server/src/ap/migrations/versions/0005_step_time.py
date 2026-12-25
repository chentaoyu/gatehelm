"""流水线步骤记录开始时间，用于时间线"""
import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("step", sa.Column("started_at", sa.Integer(), nullable=True))


def downgrade():
    op.drop_column("step", "started_at")
