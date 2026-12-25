"""0011 需求主题（Topic）与带主题发布版本 ID：新增 topic 表，为 task/checkpoint/release 增加关联列。"""
import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "topic",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("project", sa.String(), nullable=False),
        sa.Column("slug", sa.String(), nullable=False, server_default=""),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("goal", sa.Text(), nullable=False, server_default=""),
        sa.Column("non_goals", sa.Text(), nullable=False, server_default=""),
        sa.Column("design_doc", sa.Text(), nullable=False, server_default=""),
        sa.Column("spec_path", sa.String(), nullable=True),
        sa.Column("plan", sa.JSON(), nullable=False),
        sa.Column("exit_criteria", sa.JSON(), nullable=False),
        sa.Column("planned_tasks", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("target_at", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(), nullable=False, server_default="active"),
        sa.Column("created_at", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.BigInteger(), nullable=False, server_default="0"),
        sa.ForeignKeyConstraint(["project"], ["project.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_topic_project", "topic", ["project"])

    with op.batch_alter_table("task") as batch_op:
        batch_op.add_column(sa.Column("topic", sa.String(), nullable=True))
        batch_op.add_column(sa.Column("standalone", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_index("ix_task_topic", "task", ["topic"])

    with op.batch_alter_table("checkpoint") as batch_op:
        batch_op.add_column(sa.Column("topic", sa.String(), nullable=True))
    op.create_index("ix_checkpoint_topic", "checkpoint", ["topic"])

    with op.batch_alter_table("release") as batch_op:
        batch_op.add_column(sa.Column("version", sa.String(), nullable=True))
        batch_op.add_column(sa.Column("topics", sa.JSON(), nullable=False, server_default="[]"))


def downgrade() -> None:
    with op.batch_alter_table("release") as batch_op:
        batch_op.drop_column("topics")
        batch_op.drop_column("version")
    op.drop_index("ix_checkpoint_topic", table_name="checkpoint")
    with op.batch_alter_table("checkpoint") as batch_op:
        batch_op.drop_column("topic")
    op.drop_index("ix_task_topic", table_name="task")
    with op.batch_alter_table("task") as batch_op:
        batch_op.drop_column("standalone")
        batch_op.drop_column("topic")
    op.drop_index("ix_topic_project", table_name="topic")
    op.drop_table("topic")
