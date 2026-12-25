"""0010 无状态主会话检查点：新增 checkpoint 表，持久化主会话批次目标、当前动作、已达成共识与交接下一棒。"""
import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "checkpoint",
        sa.Column("n", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("project", sa.String(), nullable=False),
        sa.Column("session_id", sa.String(), nullable=False, server_default=""),
        sa.Column("actor", sa.String(), nullable=False, server_default="主会话"),
        sa.Column("goal", sa.Text(), nullable=False, server_default=""),
        sa.Column("doing", sa.Text(), nullable=False),
        sa.Column("agreements", sa.JSON(), nullable=False),
        sa.Column("next_action", sa.Text(), nullable=False, server_default=""),
        sa.Column("notes", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.BigInteger(), nullable=False, server_default="0"),
        sa.ForeignKeyConstraint(["project"], ["project.id"]),
        sa.PrimaryKeyConstraint("n"),
    )
    op.create_index("ix_checkpoint_project_created", "checkpoint", ["project", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_checkpoint_project_created", table_name="checkpoint")
    op.drop_table("checkpoint")
