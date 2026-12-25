"""派工增加平台采集的用量、异常说明和采集是否结束"""
import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("dispatch", sa.Column("usage", sa.JSON(), nullable=True))
    op.add_column("dispatch", sa.Column("problem", sa.String(), nullable=True))
    op.add_column("dispatch", sa.Column("settled", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade():
    for name in ("settled", "problem", "usage"):
        op.drop_column("dispatch", name)
