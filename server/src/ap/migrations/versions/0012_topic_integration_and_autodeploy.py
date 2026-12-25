"""0012 需求主题集成合入与风险分级自动部署：topic 增列 auto_deploy/target_env，新增 integration 审计表。"""
import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("topic") as batch_op:
        batch_op.add_column(sa.Column("auto_deploy", sa.Boolean(), nullable=False, server_default=sa.true()))
        batch_op.add_column(sa.Column("target_env", sa.String(), nullable=True))

    op.create_table(
        "integration",
        sa.Column("n", sa.Integer(), nullable=False),
        sa.Column("project", sa.String(), nullable=False),
        sa.Column("topic", sa.String(), nullable=False),
        sa.Column("base_commit", sa.String(), nullable=False),
        sa.Column("commit", sa.String(), nullable=True),
        sa.Column("tasks", sa.JSON(), nullable=False),
        sa.Column("branches", sa.JSON(), nullable=False),
        sa.Column("run", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("conflicts", sa.JSON(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("release", sa.Integer(), nullable=True),
        sa.Column("merged_by", sa.String(), nullable=True),
        sa.Column("merged_at", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.BigInteger(), nullable=False, server_default="0"),
        sa.ForeignKeyConstraint(["project"], ["project.id"]),
        sa.ForeignKeyConstraint(["topic"], ["topic.id"]),
        sa.ForeignKeyConstraint(["run"], ["run.n"]),
        sa.ForeignKeyConstraint(["release"], ["release.n"]),
        sa.PrimaryKeyConstraint("n"),
    )
    op.create_index("ix_integration_project", "integration", ["project"])
    op.create_index("ix_integration_topic", "integration", ["topic"])


def downgrade() -> None:
    op.drop_index("ix_integration_topic", table_name="integration")
    op.drop_index("ix_integration_project", table_name="integration")
    op.drop_table("integration")
    with op.batch_alter_table("topic") as batch_op:
        batch_op.drop_column("target_env")
        batch_op.drop_column("auto_deploy")
