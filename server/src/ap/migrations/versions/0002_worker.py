"""派工增加令牌、执行器编号和派工时的测试摘要"""
import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("dispatch", sa.Column("token_hash", sa.String(), nullable=True))
    op.add_column("dispatch", sa.Column("ref", sa.String(), nullable=True))
    op.add_column("dispatch", sa.Column("tests_hash", sa.String(), nullable=True))


def downgrade():
    for name in ("tests_hash", "ref", "token_hash"):
        op.drop_column("dispatch", name)
