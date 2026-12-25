"""增加部署记录，流水线运行可以属于一次部署"""
import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "release",
        sa.Column("n", sa.Integer(), primary_key=True),
        sa.Column("project", sa.String(), sa.ForeignKey("project.id"), nullable=False),
        sa.Column("env", sa.String(), nullable=False),
        sa.Column("commit", sa.String(), nullable=False),
        sa.Column("services", sa.JSON(), nullable=False),
        sa.Column("tasks", sa.JSON(), nullable=False),
        sa.Column("images", sa.JSON(), nullable=False),
        sa.Column("before", sa.JSON(), nullable=True),
        sa.Column("config", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("note", sa.String(), nullable=False),
        sa.Column("by", sa.String(), nullable=False),
        sa.Column("deployed_at", sa.Integer(), nullable=True),
        sa.Column("updated_at", sa.Integer(), nullable=False),
    )
    op.create_index("ix_release_project", "release", ["project"])
    with op.batch_alter_table("run") as t:
        t.alter_column("task", existing_type=sa.String(), nullable=True)
        t.add_column(sa.Column("release", sa.Integer(), sa.ForeignKey("release.n", name="fk_run_release"), nullable=True))
        t.add_column(sa.Column("phase", sa.String(), nullable=True))
        t.create_index("ix_run_release", ["release"])


def downgrade():
    op.execute("delete from artifact where run in (select n from run where release is not null)")
    op.execute("delete from step where run in (select n from run where release is not null)")
    op.execute("delete from run where release is not null")
    with op.batch_alter_table("run") as t:
        t.drop_index("ix_run_release")
        t.drop_column("phase")
        t.drop_column("release")
        t.alter_column("task", existing_type=sa.String(), nullable=False)
    op.drop_table("release")
