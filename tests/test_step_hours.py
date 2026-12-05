"""t_res → step_hours 贯通离线测试（零联网、零额度）。

0.7.0 已知事项：render_report 只把 t_res 透传给 series_for_window，profile 内
strategy / daily 的电量累计仍按 1h 步长。本文件验证 t_res 入参决定每行小时数：
1h → 1.0，15min → 0.25，未知值 fail-fast；1h 默认路径金样本逐字节不变。

15min 注入行由 derive.resample_1h_to_15min（默认 linear）从离线 fixture 生成；
按 2026-12-05 用户拍板，各分辨率独立计算、不要求跨分辨率守恒，相关断言改为
宽松 sanity（实测最大段级偏差约 5.7%），1h 默认路径的逐字节金样本断言不变。
"""

from __future__ import annotations

import copy
import math
import unittest
from pathlib import Path

from tianji_power_mcp import derive, render, rulebook

from tests import test_offline

FIXTURES = Path(__file__).parent / "fixtures"
RULEBOOK_FIXTURE = FIXTURES / "rulebook_shanxi_fixture.json"
TRADING_GOLDEN = FIXTURES / "render_day_ahead_trading_brief.golden.md"
OUTLOOK_GOLDEN = FIXTURES / "render_three_day_outlook.golden.md"
LOCATION = "112.55,37.87"
TODAY = "2026-12-05"

# strategy 段级 / 日级电量与敞口字段（敞口由电量派生，一并校验守恒）
SEGMENT_FIELDS = (
    "wind_energy_mwh",
    "pv_energy_mwh",
    "p10_energy_mwh",
    "p50_energy_mwh",
    "p90_energy_mwh",
    "declared_energy_mwh",
    "band_lower_mwh",
    "band_upper_mwh",
    "p10_excess_estimate_mwh",
    "p50_excess_estimate_mwh",
    "p90_excess_estimate_mwh",
    "p10_exposure_estimate_yuan",
    "p50_exposure_estimate_yuan",
    "p90_exposure_estimate_yuan",
)
DAILY_FIELDS = (
    "wind_energy_mwh",
    "pv_energy_mwh",
    "p10_energy_mwh",
    "p50_energy_mwh",
    "p90_energy_mwh",
    "p10_excess_estimate_mwh",
    "p50_excess_estimate_mwh",
    "p90_excess_estimate_mwh",
    "p10_exposure_estimate_yuan",
    "p50_exposure_estimate_yuan",
    "p90_exposure_estimate_yuan",
    "total_exposure_estimate_yuan",
)


def _context():
    series, window = test_offline.RenderProfileTest._fixture()
    rb = rulebook.load("shanxi", path=RULEBOOK_FIXTURE, today=TODAY)
    return series, window, rb


def _resampled(series):
    """1h fixture → 15min 注入行（默认线性插值重建，不改动原 series）。"""
    out = copy.copy(series)
    out.rows = derive.resample_1h_to_15min(series.rows)
    return out


def _render(series, window, profile, t_res, rb=None):
    params = {"t_res": t_res}
    if profile == "day_ahead_trading_brief":
        params["rulebook"] = rb
    return render.render_profile(series, window, LOCATION, profile, **params)


class StepHoursThreadingTest(unittest.TestCase):
    def test_trading_15min_stays_in_sanity_band_vs_1h(self):
        """15min 线性注入 × 0.25h 与 1h × 1h 的段/日电量与敞口量级 sanity。

        用户拍板（2026-12-05）：各分辨率独立计算、不要求跨分辨率守恒，细微差别
        可接受。实测段级最大相对偏差约 5.7%（valley wind_energy）、日级约 1.3%，
        故取 rel_tol=0.10 / abs_tol=1e-9；不是守恒承诺。
        """
        series, window, rb = _context()
        s15 = _resampled(series)
        self.assertEqual(len(s15.rows), 4 * len(series.rows))
        base = _render(series, window, "day_ahead_trading_brief", "1h", rb)
        out = _render(s15, window, "day_ahead_trading_brief", "15min", rb)

        a, b = base["payload"]["segments"], out["payload"]["segments"]
        self.assertEqual(len(a), len(b))
        for seg_a, seg_b in zip(a, b):
            for field in SEGMENT_FIELDS:
                with self.subTest(segment=seg_a["segment"], field=field):
                    self.assertTrue(
                        math.isclose(seg_a[field] or 0.0, seg_b[field] or 0.0, rel_tol=0.10, abs_tol=1e-9),
                        f"{field}: {seg_a[field]} != {seg_b[field]}",
                    )
        for field in DAILY_FIELDS:
            with self.subTest(day="total", field=field):
                self.assertTrue(
                    math.isclose(
                        base["payload"]["daily"][field] or 0.0,
                        out["payload"]["daily"][field] or 0.0,
                        rel_tol=0.10,
                        abs_tol=1e-9,
                    ),
                    f"daily {field} 超 sanity 带",
                )

    def test_outlook_15min_stays_in_sanity_band_vs_1h(self):
        """three_day_outlook 的 daily_summary 步长随 t_res 贯通；跨分辨率只做 sanity。

        实测风电 365.0→363.0（-0.55%）、光伏 53.2→52.5（-1.3%），
        用户拍板接受细微差别，故取 rel_tol=0.10。
        """
        series, window, _ = _context()
        base = _render(series, window, "three_day_outlook", "1h")
        out = _render(_resampled(series), window, "three_day_outlook", "15min")
        totals_a = base["payload"]["daily"]["totals"]
        totals_b = out["payload"]["daily"]["totals"]
        for key in ("wind", "pv"):
            with self.subTest(energy=key):
                self.assertTrue(
                    math.isclose(
                        totals_a[key]["energy_mwh"],
                        totals_b[key]["energy_mwh"],
                        rel_tol=0.10,
                        abs_tol=1e-9,
                    ),
                    f"{key} 电量超 sanity 带",
                )
        self.assertEqual(totals_a["hours"], totals_b["hours"])

    def test_default_1h_trading_golden_unchanged(self):
        """默认 1h 路径成稿与金样本逐字节一致，显式 t_res='1h' 亦一致。"""
        series, window, rb = _context()
        default = render.render_profile(series, window, LOCATION, "day_ahead_trading_brief", rulebook=rb)
        explicit = _render(series, window, "day_ahead_trading_brief", "1h", rb)
        self.assertEqual(default["markdown"], TRADING_GOLDEN.read_text(encoding="utf-8"))
        self.assertEqual(default["markdown"], explicit["markdown"])
        self.assertEqual(default["payload"]["t_res"], "1h")
        self.assertEqual(default["payload"]["step_hours"], 1.0)

    def test_default_1h_outlook_golden_unchanged(self):
        series, window, _ = _context()
        default = render.render_profile(series, window, LOCATION)
        explicit = _render(series, window, "three_day_outlook", "1h")
        self.assertEqual(default["markdown"], OUTLOOK_GOLDEN.read_text(encoding="utf-8"))
        self.assertEqual(default["markdown"], explicit["markdown"])
        self.assertEqual(default["payload"]["t_res"], "1h")
        self.assertEqual(default["payload"]["step_hours"], 1.0)

    def test_unknown_t_res_fails_fast(self):
        """未知 t_res 不静默回退：两个 profile 都 fail-fast。"""
        series, window, rb = _context()
        for bad in ("30min", "hourly", "", None):
            with self.subTest(t_res=bad):
                with self.assertRaises(ValueError) as ctx:
                    _render(series, window, "day_ahead_trading_brief", bad, rb)
                self.assertIn("t_res", str(ctx.exception))
                with self.assertRaises(ValueError):
                    _render(series, window, "three_day_outlook", bad)

    def test_payload_t_res_and_step_follow_input(self):
        """payload 的 t_res / step_hours 随入参可见（含大小写归一化）。"""
        series, window, rb = _context()
        s15 = _resampled(series)
        cases = (("1h", 1.0, "1h", series), ("15min", 0.25, "15min", s15), ("15MIN", 0.25, "15min", s15))
        for profile in ("day_ahead_trading_brief", "three_day_outlook"):
            for given, step, norm, rows in cases:
                with self.subTest(profile=profile, t_res=given):
                    out = _render(rows, window, profile, given, rb)
                    self.assertEqual(out["payload"]["t_res"], norm)
                    self.assertEqual(out["payload"]["step_hours"], step)


if __name__ == "__main__":
    unittest.main()
