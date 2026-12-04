"""已反映程度的分級與 σ。事件 × 快照的對應在 test_api.py。"""

import pytest

from finance_monitor.reflection import NEAR_ZERO, SIGMA_MIN_OBS, classify, sigma_before


@pytest.mark.parametrize(
    ("direction", "implied", "level"),
    [
        (1, 0.03, "mostly"),  # 同向、超過 1 σ
        (1, 0.02, "mostly"),  # 剛好 1 σ
        (1, 0.01, "partial"),
        (-1, -0.01, "partial"),
        (1, NEAR_ZERO * 0.02 / 2, "not_yet"),  # 幾乎沒動
        (1, -0.03, "not_yet"),  # 反向
        (-1, 0.0, "not_yet"),
    ],
)
def test_classify(direction: int, implied: float, level: str):
    assert classify(direction, implied, 0.02) == level


def test_sigma_uses_only_days_before_the_reaction_day():
    values: list[float | None] = [0.01, -0.01] * 100 + [None, 5.0]
    assert sigma_before(values, 200) == pytest.approx(0.01, rel=0.01)
    assert sigma_before(values, len(values)) > 0.1  # 反應日當天的大漲混進來
    assert sigma_before(values[: SIGMA_MIN_OBS - 1], SIGMA_MIN_OBS - 1) is None
