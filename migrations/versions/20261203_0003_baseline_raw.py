"""factor_exposures.model 新增 baseline_raw：「照抄隔夜」基準對原始報酬的係數（spec v0.12）

batch 模式會重建 factor_exposures，原本的只新增觸發器會跟著消失，所以在這裡重建。

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-03
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "factor_exposures"
CHECK = "ck_factor_exposures_model"


def _drop_triggers() -> None:
    for op_name in ("update", "delete"):
        op.execute(f"DROP TRIGGER IF EXISTS {TABLE}_no_{op_name}")


def _create_triggers() -> None:
    for op_name in ("UPDATE", "DELETE"):
        op.execute(
            f"CREATE TRIGGER {TABLE}_no_{op_name.lower()} BEFORE {op_name} ON {TABLE} "
            f"BEGIN SELECT RAISE(ABORT, 'append-only: {TABLE} 只能新增，不能 {op_name}'); END"
        )


def _set_models(models: tuple[str, ...]) -> None:
    quoted = ", ".join(f"'{m}'" for m in models)
    _drop_triggers()
    with op.batch_alter_table(TABLE, recreate="always") as batch_op:
        batch_op.drop_constraint(op.f(CHECK), type_="check")
        batch_op.create_check_constraint(op.f(CHECK), f"model IN ({quoted})")
    _create_triggers()


def upgrade() -> None:
    _set_models(("factor", "baseline", "baseline_raw"))


def downgrade() -> None:
    _drop_triggers()
    op.execute(f"DELETE FROM {TABLE} WHERE model = 'baseline_raw'")
    _set_models(("factor", "baseline"))
