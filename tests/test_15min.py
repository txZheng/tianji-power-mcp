"""15min 步长端到端口径测试：全程离线，用 sample.json 本地重采样，不发任何请求。"""

from __future__ import annotations

import json
import math
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from tianji_power_mcp import derive, power, pv
from tianji_power_mcp.client import Coverage, Series, iso, normalize_t_res

FIXTURE = Path(__file__).parent / "fixtures" / "sample.json"


def load_rows() -> list[dict]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))["rows"]


def resample_hold(rows: list[dict], factor: int = 4) -> list[dict]:
    """阶跃保持：每条 1h 行复制成 4 条 15min 行（瞬时值不变）。

    不用线性插值来验收 daylight 口径：日出/日落边界会把 0 与正值之间插出
    额外的有光行（本样本线性插值得 11.75h，而 1h 口径是 11.0h），且风速
    立方映射非线性——末行自配对的线性插值风电 Δ0.175 / 光伏 Δ0.22 MWh，
    均超 0.1 的验收阈值。阶跃保持只作累计口径参照；按 2026-12-05 用户拍板，
    各分辨率独立计算、不要求守恒，真实 15min 预报值由 API 独立给出，不在此处模拟。
    """
    out: list[dict] = []
    for row in rows:
        start = datetime.fromisoformat(row["time"])
        for k in range(factor):
            sub = dict(row)
            sub["time"] = (start + timedelta(minutes=15 * k)).isoformat(timespec="minutes")
            out.append(sub)
    return out


def resample_linear(rows: list[dict], factor: int = 4) -> list[dict]:
    """线性插值重采样：末行按日循环接到首行，只用于电量误差验收。"""
    out: list[dict] = []
    for i in range(len(rows)):
        a = rows[i]
        b = rows[(i + 1) % len(rows)]
        start = datetime.fromisoformat(a["time"])
        numeric = {
            name: value
            for name, value in a.items()
            if name != "time" and isinstance(value, (int, float))
        }
        for k in range(factor):
            frac = k / factor
            sub: dict = {"time": (start + timedelta(minutes=15 * k)).isoformat(timespec="minutes")}
            for name, value in numeric.items():
                end = b.get(name, value)
                sub[name] = value + (end - value) * frac
            out.append(sub)
    return out


def wind_energy_mwh(out: dict, step_hours: float) -> float:
    """风电 summary 未单列 energy_mwh，用 series 的瞬时 MW × 步长还原。"""
    return sum(item["mw"] for item in out["series"]) * step_hours


class StepHoursValidationTest(unittest.TestCase):
    def test_valid_steps_accepted(self):
        power.check_params(3.0, 12.0, 25.0, 100.0, 5.0)
        pv.check_params(5.0, 0.82, -0.004, 1.0)
        power.check_params(3.0, 12.0, 25.0, 100.0, 5.0, step_hours=0.25)
        pv.check_params(5.0, 0.82, -0.004, 1.0, step_hours=0.25)

    def test_invalid_step_rejected_everywhere(self):
        wind_row = [{"time": "2026-11-18T09:00+08:00", "ws10m": 5.0, "ws100m": 7.0}]
        pv_row = [{"time": "2026-11-18T09:00+08:00", "ssrd": 500.0, "t2m": 10.0}]
        for bad in (0.5, 2.0, 0.0, -1.0, "1h", None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    power.check_params(3.0, 12.0, 25.0, 100.0, 5.0, step_hours=bad)
                with self.assertRaises(ValueError):
                    pv.check_params(5.0, 0.82, -0.004, 1.0, step_hours=bad)
                with self.assertRaises(ValueError):
                    power.simulate(wind_row, step_hours=bad)
                with self.assertRaises(ValueError):
                    pv.simulate(pv_row, step_hours=bad)


class SimulateStepTest(unittest.TestCase):
    def test_wind_energy_1h_vs_15min(self):
        rows = load_rows()
        one = power.simulate(rows)
        quarter = power.simulate(resample_hold(rows), step_hours=0.25)
        self.assertEqual(one["summary"]["hours"], 24)
        self.assertEqual(quarter["summary"]["hours"], 24)
        self.assertLess(
            abs(wind_energy_mwh(one, 1.0) - wind_energy_mwh(quarter, 0.25)),
            0.1,
        )
        self.assertAlmostEqual(one["summary"]["mean_mw"], quarter["summary"]["mean_mw"], places=3)
        self.assertAlmostEqual(
            one["summary"]["equivalent_full_load_hours"],
            quarter["summary"]["equivalent_full_load_hours"],
            places=1,
        )

    def test_pv_energy_daylight_1h_vs_15min(self):
        rows = load_rows()
        one = pv.simulate(rows)
        quarter = pv.simulate(resample_hold(rows), step_hours=0.25)
        self.assertEqual(quarter["summary"]["hours"], 24)
        self.assertLess(
            abs(one["summary"]["energy_mwh"] - quarter["summary"]["energy_mwh"]),
            0.1,
        )
        self.assertEqual(one["summary"]["daylight_hours"], quarter["summary"]["daylight_hours"])
        self.assertAlmostEqual(
            one["summary"]["mean_mw_daylight"],
            quarter["summary"]["mean_mw_daylight"],
            places=3,
        )

    def test_linear_interpolation_still_within_energy_tolerance(self):
        """日循环配对线性插值的电量量级 sanity（实测风电 Δ0.043、光伏 Δ0.02 MWh）。

        2026-12-05 用户拍板：各分辨率独立计算、不对照，细微差别可接受；
        日出边界 daylight 11.0→11.75、末行自配对 Δ0.175/0.22 MWh 均为已知行为，
        不再作为守恒验收条件。
        """
        rows = load_rows()
        one_wind = wind_energy_mwh(power.simulate(rows), 1.0)
        one_pv = pv.simulate(rows)["summary"]["energy_mwh"]
        quarter_wind = wind_energy_mwh(power.simulate(resample_linear(rows), step_hours=0.25), 0.25)
        quarter_pv = pv.simulate(resample_linear(rows), step_hours=0.25)["summary"]["energy_mwh"]
        self.assertLess(abs(one_wind - quarter_wind), 0.1)
        self.assertLess(abs(one_pv - quarter_pv), 0.1)

    def test_zero_and_cutout_hours_are_hours_not_rows(self):
        def wind_rows(ws: float) -> list[dict]:
            return [
                {"time": f"2026-11-18T09:{15 * k:02d}+08:00", "ws10m": ws, "ws100m": ws}
                for k in range(4)
            ]

        low = power.simulate(wind_rows(2.0), step_hours=0.25)  # 低于切入：4 行 × 0.25h
        high = power.simulate(wind_rows(30.0), step_hours=0.25)  # 高于切出：4 行 × 0.25h
        self.assertEqual(low["summary"]["zero_output_hours"], 1.0)
        self.assertEqual(low["summary"]["cut_out_hours"], 0.0)
        self.assertEqual(high["summary"]["zero_output_hours"], 1.0)
        self.assertEqual(high["summary"]["cut_out_hours"], 1.0)
        self.assertEqual(high["summary"]["hours"], 1.0)


class DailySummaryStepTest(unittest.TestCase):
    def test_15min_daily_table_matches_1h(self):
        from tianji_power_mcp import daily

        rows = load_rows()
        one = daily.daily_summary(rows, kind="both")
        quarter = daily.daily_summary(resample_hold(rows), kind="both", step_hours=0.25)
        self.assertEqual(one["days"], quarter["days"])
        self.assertEqual(one["totals"], quarter["totals"])
        self.assertEqual(quarter["params"]["step_hours"], 0.25)


class TheoreticalPowerToolTest(unittest.TestCase):
    """server 层：15min 未授权时工具层回退到 1h 重采样，标注齐全（跨分辨率只做 sanity）。"""

    def setUp(self):
        from tianji_power_mcp import server as srv

        self.srv = srv
        self.original_client = srv._client
        self.seen: list[str] = []
        source = {"1h": load_rows(), "15min": resample_hold(load_rows())}
        outer = self

        class FakeClient:
            calls = 0

            def capability(self):
                return {"limits": {"t_res_allowed": ["1h"]}}  # 已知未授权 15min

            def series_for_window(self, location, window, t_res="1h"):
                t_res = normalize_t_res(t_res)
                outer.seen.append(t_res)
                rows = [dict(row) for row in source[t_res]]
                coverage = Coverage(
                    requested_from=iso(window.start),
                    requested_to=iso(window.end),
                    run_time_init=rows[0]["time"],
                    data_from=rows[0]["time"],
                    data_to=rows[-1]["time"],
                    complete=True,
                    fcst_days=2,
                )
                return Series(
                    rows=rows,
                    units={name: "u" for name in rows[0] if name != "time"},
                    fields=[name for name in rows[0] if name != "time"],
                    time_init=rows[0]["time"],
                    dataset_rows=len(rows),
                    fcst_days=2,
                    coverage=coverage,
                )

        srv._client = lambda: FakeClient()

    def tearDown(self):
        self.srv._client = self.original_client

    def test_default_is_1h(self):
        for kind in ("wind", "pv"):
            result = self.srv.theoretical_power("112.55,37.87", hours=24, kind=kind)
            self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(self.seen, ["1h", "1h"])

    def test_15min_known_unauthorized_falls_back_and_annotates(self):
        """回退路径必须显性标注（红线）；跨分辨率数值不再要求精确相等。"""
        for kind in ("wind", "pv"):
            one = self.srv.theoretical_power("112.55,37.87", hours=24, kind=kind)
            quarter = self.srv.theoretical_power("112.55,37.87", hours=24, kind=kind, t_res="15min")
            self.assertTrue(quarter["ok"], quarter.get("error"))
            self.assertEqual(quarter["data"]["summary"]["hours"], 24)
            # 用户拍板（2026-12-05）：各分辨率独立计算，接受细微差别——
            # 风电实测 mean_mw 0.655→0.648（约 1.1%）；只做 5% 量级 sanity，不要求守恒。
            self.assertTrue(
                math.isclose(
                    quarter["data"]["summary"]["mean_mw"],
                    one["data"]["summary"]["mean_mw"],
                    rel_tol=0.05,
                    abs_tol=1e-9,
                )
            )
            if kind == "pv":
                # 线性插值在日出边界多算亮行：实测 daylight 11.0h → 11.75h；
                # 不再断言相等，锁定「原值 ~ 原值+1h」区间（真实行为变化）。
                self.assertGreaterEqual(
                    quarter["data"]["summary"]["daylight_hours"],
                    one["data"]["summary"]["daylight_hours"],
                )
                self.assertLessEqual(
                    quarter["data"]["summary"]["daylight_hours"],
                    one["data"]["summary"]["daylight_hours"] + 1.0,
                )
            note = quarter["data"]["resample"]
            self.assertEqual(note["source"], derive.RESAMPLE_SOURCE)
            self.assertEqual(note["interpolation"], derive.RESAMPLE_METHOD)
            self.assertIn(derive.RESAMPLE_DATA_GAP, quarter["data"]["data_gaps"])
        self.assertEqual(self.seen, ["1h", "1h", "1h", "1h"])  # 零 15min 请求

    def test_invalid_t_res_is_rejected(self):
        result = self.srv.theoretical_power("112.55,37.87", hours=24, t_res="3h")
        self.assertFalse(result["ok"])
        self.assertIn("t_res", result["error"])
        self.assertEqual(self.seen, [])  # fail-fast，不发任何取数请求


if __name__ == "__main__":
    unittest.main()
