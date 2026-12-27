"""授权单：用户对派工、关闭、合入、修订的一次授权。只新增一张表。

回退代码时表会保留，再次升级时沿用原表和全部记录。回退期间旧版本不核对任务内容，
无法证明内容没改过，所以还能使用的授权单在这里一律作废，用户须重新授权。"""
import json
import time

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    if sa.inspect(conn).has_table("grants"):
        for n, times, uses in conn.execute(sa.text("select n, times, uses from grants where void_at is null and revoked_at is null")).all():
            uses = json.loads(uses)
            if len(uses) < times or any(u.get("pending") for u in uses):
                conn.execute(sa.text("update grants set void_at = :at where n = :n"), {"at": int(time.time() * 1000), "n": n})
        return
    op.create_table(
        "grants",
        sa.Column("n", sa.Integer(), nullable=False),
        sa.Column("project", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("target", sa.String(), nullable=False),
        sa.Column("digest", sa.String(), nullable=False),
        sa.Column("conditions", sa.JSON(), nullable=False),
        sa.Column("times", sa.Integer(), nullable=False),
        sa.Column("uses", sa.JSON(), nullable=False),
        sa.Column("expires_at", sa.BigInteger(), nullable=False),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("quote", sa.Text(), nullable=False),
        sa.Column("by", sa.String(), nullable=False),
        sa.Column("session", sa.String(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("void_at", sa.BigInteger(), nullable=True),
        sa.Column("revoked_at", sa.BigInteger(), nullable=True),
        sa.Column("revoked_by", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(["project"], ["project.id"]),
        sa.PrimaryKeyConstraint("n"),
    )
    op.create_index("ix_grants_project", "grants", ["project"])
    op.create_index("ix_grants_target", "grants", ["target"])


def downgrade():
    op.drop_table("grants")
