"""部署可以在启动时就批准，准备好后直接进行"""
import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("release", sa.Column("auto", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade():
    op.drop_column("release", "auto")
