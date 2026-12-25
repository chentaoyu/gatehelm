"""0009 动态模型库与池级模型钉选：新增 model_catalog 表及 pool_policy 主副模型覆盖列。"""
import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "model_catalog",
        sa.Column("agent", sa.String(), nullable=False),
        sa.Column("model_id", sa.String(), nullable=False),
        sa.Column("pool", sa.String(), nullable=False),
        sa.Column("family", sa.String(), nullable=False),
        sa.Column("label", sa.String(), nullable=False, server_default=""),
        sa.Column("efforts", sa.JSON(), nullable=False),
        sa.Column("available", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("disabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_small", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("updated_at", sa.BigInteger(), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("agent", "model_id"),
    )
    op.create_index("ix_model_catalog_pool", "model_catalog", ["pool"])

    with op.batch_alter_table("pool_policy") as batch_op:
        batch_op.add_column(sa.Column("lead_model", sa.String(), nullable=True))
        batch_op.add_column(sa.Column("lead_effort", sa.String(), nullable=True))
        batch_op.add_column(sa.Column("sub_model", sa.String(), nullable=True))
        batch_op.add_column(sa.Column("sub_effort", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("pool_policy") as batch_op:
        batch_op.drop_column("sub_effort")
        batch_op.drop_column("sub_model")
        batch_op.drop_column("lead_effort")
        batch_op.drop_column("lead_model")
    op.drop_index("ix_model_catalog_pool", table_name="model_catalog")
    op.drop_table("model_catalog")
