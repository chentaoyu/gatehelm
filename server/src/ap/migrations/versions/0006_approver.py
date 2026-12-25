"""部署记录由谁批准，以及包含哪些数据库迁移"""
import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("release", sa.Column("migrations", sa.JSON(), nullable=False, server_default="[]"))
    op.add_column("release", sa.Column("approver", sa.String(), nullable=False, server_default="user"))


def downgrade():
    op.drop_column("release", "approver")
    op.drop_column("release", "migrations")
