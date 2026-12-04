"""L3 策略层离线测试：经验带宽口径、考核带数学、判据引用、纯函数确定性。零联网。"""

from __future__ import annotations

import copy
import json
import unittest
from dataclasses import replace
from pathlib import Path

from tianji_power_mcp import rulebook, strategy

FIXTURES = Path(__file__).parent / "fixtures"
RULEBOOK_FIXTURE = FIXTURES / "rulebook_shanxi_fixture.json"
SAMPLE_FIXTURE = FIXTURES / "sample.json"
INIT = "2026-11-18T08:00+08:00"


def load_rb() -> rulebook.Rulebook:
    return rulebook.load("shanxi", path=RULEBOOK_FIXTURE, today="2026-12-05")


def sample_rows() -> list[dict]:
    data = json.loads(SAMPLE_FIXTURE.read_text(encoding="utf-8"))
    rows = copy.deepcopy(data["rows"])
    for row in rows:
        row["time_init"] = INIT
    return rows


def single_row(**overrides) -> dict:
    row = {
        "time": "2026-12-01T10:00+08:00",
        "time_init": "2026-12-01T08:00+08:00",
        "t2m": 10.0,
        "rh2m": 60.0,
        "ws10m": None,
        "ws100m": 8.0,
        "wd100m": 180.0,
        "tp": 0.0,
        "pres": 0.0,
        "cldt": 0.0,
        "ssrd": 0.0,
    }
    row.update(overrides)
    return row


class QuantileOrderTest(unittest.TestCase):
    def test_sample_all_segments_all_quantiles_ordered(self):
        out = strategy.build_strategy(sample_rows(), load_rb(), time_init=INIT)
        self.assertEqual(len(out["segments"]), 5)
        for seg in out["segments"]:
            with self.subTest(segment=seg["segment"]):
                self.assertLessEqual(seg["p10_energy_mwh"], seg["p50_energy_mwh"])
                self.assertLessEqual(seg["p50_energy_mwh"], seg["p90_energy_mwh"])
                self.assertGreaterEqual(seg["p10_energy_mwh"], 0.0)
        self.assertLessEqual(out["daily"]["p10_energy_mwh"], out["daily"]["p50_energy_mwh"])
        self.assertLessEqual(out["daily"]["p50_energy_mwh"], out["daily"]["p90_energy_mwh"])

    def test_daily_totals_equal_segment_sums(self):
        out = strategy.build_strategy(sample_rows(), load_rb(), time_init=INIT)
        self.assertEqual(out["rows_in"], out["rows_aggregated"])
        for name in ("p10", "p50", "p90"):
            self.assertAlmostEqual(
                out["daily"][f"{name}_energy_mwh"],
                sum(s[f"{name}_energy_mwh"] for s in out["segments"]),
                places=5,
            )

    def test_hub_wind_matches_daily_convention(self):
        rb = load_rb()
        out = strategy.build_strategy([single_row()], rb)
        expected = (8.0**3 - 3.0**3) / (12.0**3 - 3.0**3) * 5.0
        self.assertAlmostEqual(out["segments"][0]["p50_energy_mwh"], expected, places=5)


class UncertaintyConditionTest(unittest.TestCase):
    def setUp(self):
        self.rb = load_rb()

    def _unc(self, **overrides):
        return strategy.uncertainty_for_row(single_row(**overrides), self.rb, time_init="2026-12-01T08:00+08:00")

    def test_steep_segment_trigger_positive_and_negative(self):
        self.assertTrue(self._unc(ws100m=8.0)["triggers"]["steep_segment"])
        self.assertFalse(self._unc(ws100m=2.0)["triggers"]["steep_segment"])
        self.assertFalse(self._unc(ws100m=13.0)["triggers"]["steep_segment"])

    def test_near_cutout_trigger_positive_and_negative(self):
        self.assertTrue(self._unc(ws100m=21.0)["triggers"]["near_cutout"])
        self.assertFalse(self._unc(ws100m=19.0)["triggers"]["near_cutout"])
        self.assertFalse(self._unc(ws100m=25.0)["triggers"]["near_cutout"])

    def test_broken_cloud_trigger_positive_and_negative(self):
        self.assertTrue(self._unc(cldt=0.5, ssrd=600.0)["triggers"]["broken_cloud"])
        self.assertFalse(self._unc(cldt=0.9, ssrd=600.0)["triggers"]["broken_cloud"])
        self.assertFalse(self._unc(cldt=0.5, ssrd=0.0)["triggers"]["broken_cloud"])

    def test_lead_time_days_definition(self):
        self.assertEqual(self._unc(time="2026-12-01T23:00+08:00")["lead_days"], 0)
        self.assertEqual(self._unc(time="2026-12-02T01:00+08:00")["lead_days"], 1)
        self.assertEqual(self._unc(time="2026-12-03T10:00+08:00")["lead_days"], 2)
        self.assertEqual(self._unc(time="2026-11-30T10:00+08:00")["lead_days"], 0)
        self.assertTrue(self._unc(time="2026-12-02T01:00+08:00")["triggers"]["lead_time"])
        self.assertFalse(self._unc(time="2026-12-01T23:00+08:00")["triggers"]["lead_time"])

    def test_k_formula_and_cap(self):
        unc = self._unc(time="2026-12-03T10:00+08:00")  # steep 0.12 + lead 0.06*2
        self.assertAlmostEqual(unc["k"], 0.12 + 0.12, places=6)
        capped = self._unc(cldt=0.5, ssrd=600.0, time="2026-12-11T10:00+08:00")
        self.assertTrue(capped["capped"])
        self.assertAlmostEqual(capped["k"], 0.45, places=6)
        self.assertLessEqual(unc["k"], 0.45)


class DeviationBandTest(unittest.TestCase):
    def setUp(self):
        self.rb = load_rb()

    def test_default_p50_band_and_exposure(self):
        out = strategy.build_strategy([single_row()], self.rb)
        seg = out["segments"][0]
        p50 = seg["p50_energy_mwh"]
        self.assertAlmostEqual(seg["declared_energy_mwh"], p50, places=5)
        self.assertAlmostEqual(seg["band_lower_mwh"], p50 * 0.95, places=5)
        self.assertAlmostEqual(seg["band_upper_mwh"], p50 * 1.05, places=5)
        self.assertAlmostEqual(seg["p50_excess_estimate_mwh"], 0.0, places=6)
        self.assertAlmostEqual(seg["p90_excess_estimate_mwh"], 0.07 * p50, places=5)
        self.assertAlmostEqual(seg["p90_exposure_estimate_yuan"], 0.07 * p50 * 350.0, places=2)
        self.assertIn("估算非结算值", seg["estimate_note"])

    def test_no_trigger_yields_zero_excess(self):
        out = strategy.build_strategy([single_row(ws100m=13.0)], self.rb)
        seg = out["segments"][0]
        for name in ("p10", "p50", "p90"):
            self.assertAlmostEqual(seg[f"{name}_excess_estimate_mwh"], 0.0, places=6)
            self.assertAlmostEqual(seg[f"{name}_exposure_estimate_yuan"], 0.0, places=6)

    def test_declared_quantile_p10_changes_band(self):
        out = strategy.build_strategy([single_row()], self.rb, declared_quantile="p10")
        seg = out["segments"][0]
        p50 = seg["p50_energy_mwh"]
        p10 = seg["p10_energy_mwh"]
        self.assertAlmostEqual(seg["declared_energy_mwh"], p10, places=5)
        self.assertAlmostEqual(seg["band_lower_mwh"], p10 * 0.95, places=5)
        self.assertAlmostEqual(seg["p50_excess_estimate_mwh"], 0.12 * p50 - 0.05 * p10, places=5)
        self.assertAlmostEqual(seg["p90_excess_estimate_mwh"], 0.24 * p50 - 0.05 * p10, places=5)
        self.assertEqual(out["declared_quantile"], "p10")

    def test_missing_formula_field_is_not_fabricated(self):
        data = copy.deepcopy(self.rb.data)
        data["deviation"]["excess_charge"].pop("reference_price_value")
        broken = replace(self.rb, data=data)
        out = strategy.build_strategy([single_row()], broken)
        self.assertIsNone(out["segments"][0]["p90_exposure_estimate_yuan"])
        self.assertTrue(any("缺少可用的 linear 公式字段" in gap for gap in out["rulebook_gaps"]))

    def test_exposure_cap_respected(self):
        data = copy.deepcopy(self.rb.data)
        data["deviation"]["excess_charge"]["cap_yuan"] = 1.0
        capped = replace(self.rb, data=data)
        out = strategy.build_strategy([single_row()], capped)
        self.assertAlmostEqual(out["segments"][0]["p90_exposure_estimate_yuan"], 1.0, places=6)

    def test_unsupported_formula_returns_none(self):
        data = copy.deepcopy(self.rb.data)
        data["deviation"]["excess_charge"]["formula"] = "tiered"
        out = strategy.build_strategy([single_row()], replace(self.rb, data=data))
        self.assertIsNone(out["segments"][0]["p90_exposure_estimate_yuan"])

    def test_bad_declared_quantile_rejected(self):
        with self.assertRaises(ValueError):
            strategy.build_strategy([single_row()], self.rb, declared_quantile="p99")


class JudgementAndMetadataTest(unittest.TestCase):
    def setUp(self):
        self.rb = load_rb()
        self.out = strategy.build_strategy(sample_rows(), self.rb, time_init=INIT)

    def test_judgements_complete_and_placeholder(self):
        required = {
            "uncertainty.steep_segment_factor",
            "uncertainty.near_cutout_factor",
            "uncertainty.broken_cloud_factor",
            "uncertainty.lead_time_growth_per_day",
            "uncertainty.k_cap",
            "deviation.tolerance_band_pct",
            "deviation.band_basis",
            "deviation.excess_charge.formula",
            "deviation.excess_charge.coefficient",
            "deviation.excess_charge.reference_price_value",
        }
        rules = {j["rule"] for j in self.out["judgements"]}
        self.assertTrue(required <= rules, f"缺少判据：{required - rules}")
        for judgement in self.out["judgements"]:
            with self.subTest(rule=judgement["rule"]):
                for key in ("rule", "field_path", "value", "placeholder", "source", "triggered", "trigger"):
                    self.assertIn(key, judgement)
                self.assertIs(judgement["placeholder"], True)
                self.assertIn("占位", judgement["source"])
                self.assertIsInstance(judgement["triggered"], int)
                self.assertTrue(judgement["trigger"])

    def test_trigger_counts_visible(self):
        by_rule = {j["rule"]: j for j in self.out["judgements"]}
        self.assertGreater(by_rule["uncertainty.steep_segment_factor"]["triggered"], 0)
        self.assertGreaterEqual(by_rule["uncertainty.near_cutout_factor"]["triggered"], 0)
        self.assertGreater(by_rule["deviation.tolerance_band_pct"]["triggered"], 0)

    def test_version_hash_and_caveat_visible(self):
        self.assertEqual(self.out["rulebook_version"], self.rb.rulebook_version)
        self.assertEqual(self.out["content_hash"], self.rb.content_hash)
        self.assertIn("经验近似，非统计分位数；上游无集合预报", self.out["quantile_caveat"])
        self.assertIn("非统计分位数", self.out["method_note"])
        self.assertEqual(self.out["recommended_quantile"], "p50")
        self.assertIn("中性口径", self.out["recommended_quantile_reason"])
        self.assertIn("非功率预测", self.out["disclaimer"])

    def test_segment_mapping_matches_point_map(self):
        flat = [code for row in self.rb.data["time_segments"]["point_map"] for code in row]
        for hour in (0, 1, 9, 10, 13, 17, 23):
            stamp = f"2026-12-01T{hour:02d}:00+08:00"
            self.assertEqual(strategy.segment_code_for_time(stamp, self.rb), flat[hour * 4])


class PurityAndDeterminismTest(unittest.TestCase):
    def test_same_input_same_output(self):
        first = strategy.build_strategy(sample_rows(), load_rb(), time_init=INIT)
        second = strategy.build_strategy(sample_rows(), load_rb(), time_init=INIT)
        self.assertEqual(first, second)

    def test_input_rows_not_mutated(self):
        rows = sample_rows()
        snapshot = copy.deepcopy(rows)
        strategy.build_strategy(rows, load_rb(), time_init=INIT)
        self.assertEqual(rows, snapshot)

    def test_time_init_from_row_or_parameter_is_equivalent(self):
        rows = sample_rows()
        from_row = strategy.build_strategy(rows, load_rb())
        from_param = strategy.build_strategy(rows, load_rb(), time_init=INIT)
        self.assertEqual(from_row, from_param)

    def test_missing_time_init_is_annotated(self):
        rows = sample_rows()
        for row in rows:
            row.pop("time_init")
        out = strategy.build_strategy(rows, load_rb())
        self.assertTrue(any("time_init 缺失" in gap for gap in out["data_gaps"]))

    def test_invalid_step_rejected(self):
        with self.assertRaises(ValueError):
            strategy.build_strategy(sample_rows(), load_rb(), time_init=INIT, step_hours=0.5)


if __name__ == "__main__":
    unittest.main()
