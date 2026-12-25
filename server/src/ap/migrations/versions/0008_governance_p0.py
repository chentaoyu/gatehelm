"""Phase 1 治理升级：多池策略表、项目主控租约表、派工路由与耗时字段"""
import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "pool_policy",
        sa.Column("pool", sa.String(), primary_key=True),
        sa.Column("paused", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("pause_reason", sa.String(), nullable=True),
        sa.Column("min_remaining_pct", sa.Float(), nullable=False, server_default="5.0"),
        sa.Column("window_policy", sa.String(), nullable=False, server_default="all"),
        sa.Column("updated_at", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_table(
        "lease",
        sa.Column("project", sa.String(), sa.ForeignKey("project.id"), primary_key=True),
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("actor", sa.String(), nullable=False),
        sa.Column("acquired_at", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.Integer(), nullable=False),
        sa.Column("last_seen_at", sa.Integer(), nullable=False),
        sa.Column("head", sa.String(), nullable=True),
    )
    op.add_column("dispatch", sa.Column("pool", sa.String(), nullable=True))
    op.add_column("dispatch", sa.Column("effort", sa.String(), nullable=True))
    op.add_column("dispatch", sa.Column("role", sa.String(), nullable=True))
    op.add_column("dispatch", sa.Column("route_reason", sa.String(), nullable=True))
    op.add_column("dispatch", sa.Column("finished_at", sa.Integer(), nullable=True))


def downgrade():
    op.drop_column("dispatch", "finished_at")
    op.drop_column("dispatch", "route_reason")
    op.drop_column("dispatch", "role")
    op.drop_column("dispatch", "effort")
    op.drop_column("dispatch", "pool")
    op.drop_table("lease")
    op.drop_table("pool_policy")
