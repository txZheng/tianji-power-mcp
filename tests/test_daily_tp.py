"""daily_summary 降水小时率按 step_hours 换算的离线回归（零联网、零额度）。

`tp` 是小时率（mm/hr），每行对日降水量的贡献为 tp × step_hours。
1h 路径（step=1.0）旧口径逐字不变；15min 路径（step=0.25）不得虚高 4 倍。
"""

from __future__ import annotations

import math
import unittest
from datetime import datetime, timedelta

from tianji_power_mcp import daily
from tianji_power_mcp.window import CST

DAY = datetime(2026, 11, 20, 0, 0, tzinfo=CST)


def _rows(count: int, step: float, rates: list[float]) -> list[dict]:
    """构造同一自然日内的注入行；rates 为各行的 tp 小时率（mm/hr）。"""
    return [
        {"time": (DAY + timedelta(hours=i * step)).isoformat(), "tp": float(rate)}
        for i, rate in enumerate(rates)
    ]


def _close(actual, expected: float) -> bool:
    return math.isclose(actual or 0.0, expected, rel_tol=1e-12, abs_tol=1e-12)


class DailyTpStepTest(unittest.TestCase):
    def test_15min_constant_rate_is_scaled_by_step(self):
        """96 行 × 1.5 mm/hr × 0.25h = 36.0 mm；修复前为 144.0（4 倍）。"""
        out = daily.daily_summary(_rows(96, 0.25, [1.5] * 96), step_hours=0.25)
        self.assertTrue(
            _close(out["days"][0]["tp_sum_mm"], 36.0),
            f"15min 日降水：期望 36.0，实际 {out['days'][0]['tp_sum_mm']}",
        )
        self.assertTrue(
            _close(out["totals"]["tp_sum_mm"], 36.0),
            f"15min 窗口合计：期望 36.0，实际 {out['totals']['tp_sum_mm']}",
        )

    def test_15min_varying_rate_is_scaled_by_step(self):
        """非恒定小时率同样逐行乘步长：(0.5+1.0+0+2.0)×24×0.25 = 21.0 mm。"""
        rates = [0.5] * 24 + [1.0] * 24 + [0.0] * 24 + [2.0] * 24
        out = daily.daily_summary(_rows(96, 0.25, rates), step_hours=0.25)
        self.assertTrue(_close(out["days"][0]["tp_sum_mm"], 21.0))
        self.assertTrue(_close(out["totals"]["tp_sum_mm"], 21.0))

    def test_15min_multiday_total_is_scaled_by_step(self):
        """跨日累计（tp_total）同样按步长换算：2 天 × 24.0 = 48.0 mm。"""
        rows = []
        for day in range(2):
            base = DAY + timedelta(days=day)
            rows.extend(
                {
                    "time": (base + timedelta(hours=i * 0.25)).isoformat(),
                    "tp": 1.0,
                }
                for i in range(96)
            )
        out = daily.daily_summary(rows, step_hours=0.25)
        self.assertEqual(len(out["days"]), 2)
        self.assertTrue(all(_close(day["tp_sum_mm"], 24.0) for day in out["days"]))
        self.assertTrue(_close(out["totals"]["tp_sum_mm"], 48.0))

    def test_1h_path_is_byte_identical_to_legacy(self):
        """must_not_hit：1h 路径仍为 sum(tp)×1.0，24×1.5=36.0，逐字不变。"""
        out = daily.daily_summary(_rows(24, 1.0, [1.5] * 24), step_hours=1.0)
        self.assertEqual(out["days"][0]["tp_sum_mm"], 36.0)
        self.assertEqual(out["totals"]["tp_sum_mm"], 36.0)
