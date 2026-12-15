"""trading_snapshot 纯计算层离线测试：96 点映射、守恒、重采样、flags 两分支与金样本。

零联网、零额度：rows / rulebook / golden 全部来自 tests/fixtures。

金样本重生成命令（改输出结构前先人工审阅打印结果，不要把差异直接提交）。
落盘前必须对输出文本扫红线词「置信区间/准确率/预测区间/胜率/覆盖率」，命中即停（0.8.0 先例）：

    .venv/bin/python - <<'PY'
    import copy, json
    from pathlib import Path
    from tianji_power_mcp import rulebook, trading

    rows = json.loads(Path("tests/fixtures/trading_snapshot_15min.json").read_text(encoding="utf-8"))["rows"]
    rb = rulebook.load("shanxi", path="tests/fixtures/rulebook_shanxi_fixture.json", today="2026-12-05")
    out = trading.build_trading_snapshot(rows, copy.deepcopy(rb.data))
    Path("tests/fixtures/trading_snapshot_golden.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    PY
"""

from __future__ import annotations

import copy
import json
import math
import unittest
from pathlib import Path

from tianji_power_mcp import derive, rulebook, strategy, trading

FIXTURES = Path(__file__).parent / "fixtures"
ROWS_FIXTURE = FIXTURES / "trading_snapshot_15min.json"
RULEBOOK_FIXTURE = FIXTURES / "rulebook_shanxi_fixture.json"
GOLDEN = FIXTURES / "trading_snapshot_golden.json"
TODAY = "2026-12-05"
_DEEP_GAP = "risk_flags.deep_valley_high_risk"
EXPECTED_ENERGY = {
    "deep_valley": 0.0,
    "valley": 10.0,
    "flat": 22.175,
    "peak": 20.0,
    "sharp_peak": 0.0,
}


def load_rows() -> list[dict]:
    return copy.deepcopy(json.loads(ROWS_FIXTURE.read_text(encoding="utf-8"))["rows"])


def load_rulebook() -> rulebook.Rulebook:
    return rulebook.load("shanxi", path=RULEBOOK_FIXTURE, today=TODAY)


def rule_dict() -> dict:
    return copy.deepcopy(load_rulebook().data)


def snapshot(rows=None, rb=None, **kwargs) -> dict:
    return trading.build_trading_snapshot(
        load_rows() if rows is None else rows,
        rule_dict() if rb is None else rb,
        **kwargs,
    )


def close(a, b) -> bool:
    return math.isclose(float(a), float(b), rel_tol=1e-12, abs_tol=1e-12)


def assert_json_close(tc: unittest.TestCase, actual, expected, path: str = "") -> None:
    """金样本整体比对：浮点用 isclose(rel_tol=1e-12) 容差。

    Python 3.12 起内置 sum() 改用补偿求和，同一组浮点在不同版本尾数可差
    1e-14（如 5.305499999999995 vs 5.3055）；金样本是字节锁定的契约，
    不按任一版本重生成，改比对口径而非改输出（沿用 0.7.0 的 isclose 修法）。
    """
    label = path or "<root>"
    if isinstance(expected, dict):
        tc.assertIsInstance(actual, dict, label)
        tc.assertEqual(set(actual), set(expected), label)
        for key in expected:
            assert_json_close(tc, actual[key], expected[key], f"{label}.{key}")
    elif isinstance(expected, list):
        tc.assertIsInstance(actual, list, label)
        tc.assertEqual(len(actual), len(expected), label)
        for index, (a, e) in enumerate(zip(actual, expected)):
            assert_json_close(tc, a, e, f"{label}[{index}]")
    elif isinstance(expected, bool) or expected is None or isinstance(expected, (str, int)):
        tc.assertEqual(actual, expected, label)
    elif isinstance(expected, float):
        tc.assertIsInstance(actual, (int, float), label)
        tc.assertTrue(close(actual, expected), f"{label}: {actual!r} != {expected!r}")
    else:
        tc.assertEqual(actual, expected, label)


def by_segment(out: dict) -> dict:
    return {seg["segment"]: seg for seg in out["segments"]}


def flat_map(data: dict) -> list[str]:
    return [str(code) for row in data["time_segments"]["point_map"] for code in row]


class PointMapTest(unittest.TestCase):
    def setUp(self):
        self.rows = load_rows()
        self.rb = load_rulebook()
        self.flat = flat_map(self.rb.data)

    def test_map_has_exactly_96_points_and_five_codes(self):
        self.assertEqual(len(self.rows), 96)
        self.assertEqual(len(self.flat), 96)
        self.assertEqual(set(self.flat), set(self.rb.data["time_segments"]["segment_codes"]) - {
            key for key in self.rb.data["time_segments"]["segment_codes"] if key.endswith("__source_notes")
        })

    def test_every_15min_point_maps_to_its_point_map_code(self):
        for index, row in enumerate(self.rows):
            with self.subTest(index=index, time=row["time"]):
                self.assertEqual(strategy.segment_code_for_time(row["time"], self.rb), self.flat[index])

    def test_half_open_boundaries_and_end_of_day(self):
        stamps = {row["time"]: index for index, row in enumerate(self.rows)}
        self.assertEqual(self.flat[stamps["2026-12-01T05:45+08:00"]], "deep_valley")
        self.assertEqual(self.flat[stamps["2026-12-01T06:00+08:00"]], "valley")  # 整点归后段
        self.assertEqual(self.flat[stamps["2026-12-01T23:45+08:00"]], "flat")
        spans = trading._segment_time_spans(self.flat, self.rb.data["time_segments"])
        self.assertEqual(spans["deep_valley"], [["00:00", "06:00"]])
        self.assertEqual(spans["flat"][-1], ["21:00", "24:00"])  # 末段到 24:00
        covered: set[int] = set()
        for pairs in spans.values():
            for start, end in pairs:
                to_index = 96 if end == "24:00" else int(end[:2]) * 4 + int(end[3:]) // 15
                from_index = int(start[:2]) * 4 + int(start[3:]) // 15
                chunk = set(range(from_index, to_index))
                self.assertFalse(chunk & covered, "同一 15min 点落在两段")
                covered |= chunk
        self.assertEqual(covered, set(range(96)))

    def test_broken_point_map_fails_fast(self):
        broken = rule_dict()
        broken["time_segments"]["point_map"] = broken["time_segments"]["point_map"][:11]
        with self.assertRaises(ValueError) as ctx:
            snapshot(rb=broken)
        self.assertIn("point_map", str(ctx.exception))
        self.assertIn("96", str(ctx.exception))


class ConservationTest(unittest.TestCase):
    def setUp(self):
        self.out = snapshot()

    def test_segment_energy_matches_hand_calculation(self):
        segments = by_segment(self.out)
        for code, expected in EXPECTED_ENERGY.items():
            with self.subTest(segment=code):
                self.assertTrue(close(segments[code]["energy_mwh"], expected))
                self.assertTrue(close(segments[code]["p50_energy_mwh"], expected))
        # 8 个 1000 W/㎡ 点：pu=0.82×(1−0.004×(25+25/800×1000−25))=0.7175 → 3.5875 MW
        self.assertTrue(close(segments["flat"]["peak_mw"], 5.0))
        self.assertTrue(close(segments["valley"]["mean_mw"], 2.5))

    def test_segment_sum_equals_total(self):
        total = sum(seg["energy_mwh"] for seg in self.out["segments"])
        self.assertTrue(close(total, self.out["total"]["energy_mwh"]))
        self.assertTrue(close(total, 52.175))
        self.assertEqual(self.out["total"]["points"], 96)
        for name in ("p10", "p50", "p90"):
            self.assertTrue(
                close(
                    sum(seg[f"{name}_energy_mwh"] for seg in self.out["segments"]),
                    self.out["total"][f"{name}_energy_mwh"],
                )
            )

    def test_quantiles_ordered_and_empirical_bandwidth(self):
        for seg in self.out["segments"]:
            with self.subTest(segment=seg["segment"]):
                self.assertLessEqual(seg["p10_energy_mwh"], seg["p50_energy_mwh"])
                self.assertLessEqual(seg["p50_energy_mwh"], seg["p90_energy_mwh"])
                # time_init 比数据早一天 → k = lead_time_growth_per_day = 0.06
                self.assertTrue(
                    math.isclose(
                        seg["p10_energy_mwh"], seg["energy_mwh"] * 0.94, rel_tol=1e-9
                    )
                )
                self.assertTrue(
                    math.isclose(
                        seg["p90_energy_mwh"], seg["energy_mwh"] * 1.06, rel_tol=1e-9
                    )
                )
        self.assertIn("经验近似，非统计分位数", self.out["quantile_caveat"])

    def test_hourly_linear_stays_in_sanity_band_vs_96point(self):
        """跨分辨率精确守恒断言已按用户拍板移除，改为提示性 sanity。

        0.6.0 实测：阶跃保持下 1h 与原生 15min 电量精确相等；线性重建在锐峰段
        会抹平尖峰（本样本 peak 20.0→14.28 MWh，-28.6%；总量 52.175→46.42，-11%）。
        2026-12-05 用户拍板「各分辨率独立计算，不对照，接受细微差别」，故取
        rel_tol=0.35 / abs_tol=1.0 作量级 sanity，不是守恒承诺。
        """
        hourly = load_rows()[::4]
        self.assertEqual(len(hourly), 24)
        resampled = snapshot(rows=hourly, t_res="1h")
        native = by_segment(self.out)
        for code in EXPECTED_ENERGY:
            with self.subTest(segment=code):
                got = by_segment(resampled)[code]["energy_mwh"]
                self.assertTrue(
                    math.isclose(got, native[code]["energy_mwh"], rel_tol=0.35, abs_tol=1.0),
                    f"{code}: {got} vs {native[code]['energy_mwh']}",
                )
        self.assertTrue(
            math.isclose(
                resampled["total"]["energy_mwh"],
                self.out["total"]["energy_mwh"],
                rel_tol=0.35,
                abs_tol=1.0,
            )
        )
        self.assertEqual(
            resampled["resample"],
            {
                "from_t_res": "1h",
                "to_t_res": "15min",
                "source": derive.RESAMPLE_SOURCE,
                "method": derive.RESAMPLE_METHOD,
            },
        )
        self.assertIn(derive.RESAMPLE_DATA_GAP, resampled["data_gaps"])

    def test_bad_t_res_rejected(self):
        with self.assertRaises(ValueError):
            snapshot(t_res="30min")


class FlagsTest(unittest.TestCase):
    def test_negative_price_window_triggered_and_not(self):
        out = snapshot()
        windows = out["flags"]["negative_price_windows"]
        self.assertEqual(len(windows), 1)
        self.assertEqual(windows[0]["segment"], "deep_valley")
        self.assertEqual(windows[0]["time_spans"], [["00:00", "06:00"]])
        self.assertTrue(close(windows[0]["price_yuan_per_mwh"], -50.0))
        self.assertTrue(close(windows[0]["threshold_yuan_per_mwh"], 0.0))
        self.assertTrue(windows[0]["placeholder"])
        self.assertIn("占位", windows[0]["source"])

        raised = rule_dict()
        raised["time_segments"]["segment_prices"]["deep_valley"] = 10.0
        self.assertEqual(snapshot(rb=raised)["flags"]["negative_price_windows"], [])

        narrowed = rule_dict()
        narrowed["risk_flags"]["negative_price_window"]["require_segment"] = []
        self.assertEqual(snapshot(rb=narrowed)["flags"]["negative_price_windows"], [])

    def test_deep_valley_window_triggered_and_not(self):
        self.assertEqual(len(snapshot()["flags"]["deep_valley_windows"]), 1)
        off = rule_dict()
        off["risk_flags"]["deep_valley_high_risk"] = False
        self.assertEqual(snapshot(rb=off)["flags"]["deep_valley_windows"], [])
        missing = rule_dict()
        missing["risk_flags"].pop("deep_valley_high_risk")
        out = snapshot(rb=missing)
        self.assertEqual(out["flags"]["deep_valley_windows"], [])
        self.assertTrue(any(_DEEP_GAP in gap for gap in out["rulebook_gaps"]))

    def test_evening_ramp_triggered_with_deterministic_magnitude(self):
        flag = snapshot()["flags"]["evening_peak_ramp"]
        self.assertIsNotNone(flag)
        self.assertEqual(flag["time"], "2026-12-01T19:00+08:00")
        self.assertEqual(flag["from_time"], "2026-12-01T18:45+08:00")
        self.assertTrue(close(flag["ramp_mw"], 5.0))
        self.assertTrue(close(flag["delta_mw"], -5.0))
        self.assertEqual(flag["window"], "17:00-21:00")
        self.assertTrue(close(flag["shift_alert_minutes"], 30.0))
        self.assertIn("load_index", flag["proxy"])
        self.assertNotIn("负荷侧指数未实现", flag["proxy"])
        self.assertIn("占位", flag["proxy"])
        self.assertTrue(flag["placeholder"])

    def test_evening_ramp_not_triggered_when_no_output_drop(self):
        rows = load_rows()
        for row in rows[64:84]:  # 观察窗及其前一整点压到低风速，无出力下降
            row["ws100m"] = row["ws10m"] = 2.0
        out = snapshot(rows=rows)
        self.assertIsNone(out["flags"]["evening_peak_ramp"])
        ramp_judge = [j for j in out["judgements"] if j["rule"] == "risk_flags.evening_ramp_window"]
        self.assertEqual(len(ramp_judge), 1)
        self.assertEqual(ramp_judge[0]["triggered"], 0)

    def test_missing_threshold_segments_are_gaps_not_fabricated(self):
        rb = rule_dict()
        rb.pop("risk_flags")
        rb["time_segments"].pop("segment_prices")
        out = snapshot(rb=rb)
        self.assertEqual(out["flags"]["negative_price_windows"], [])
        self.assertEqual(out["flags"]["deep_valley_windows"], [])
        self.assertIsNone(out["flags"]["evening_peak_ramp"])
        for fragment in (
            "risk_flags.negative_price_window",
            "risk_flags.deep_valley_high_risk",
            "risk_flags.evening_ramp_window",
            "time_segments.segment_prices",
        ):
            with self.subTest(fragment=fragment):
                self.assertTrue(any(fragment in gap for gap in out["rulebook_gaps"]), out["rulebook_gaps"])
        # 阈值缺失不阻止时段聚合：电量仍算、且仍守恒
        self.assertTrue(close(out["total"]["energy_mwh"], 52.175))

    def test_invalid_ramp_window_is_gap(self):
        rb = rule_dict()
        rb["risk_flags"]["evening_ramp_window"] = "傍晚"
        out = snapshot(rb=rb)
        self.assertIsNone(out["flags"]["evening_peak_ramp"])
        self.assertTrue(any("evening_ramp_window" in gap for gap in out["rulebook_gaps"]))


class MetadataAndPurityTest(unittest.TestCase):
    def setUp(self):
        self.out = snapshot()
        self.rb = load_rulebook()

    def test_version_hash_and_judgement_structure(self):
        self.assertEqual(self.out["rulebook_version"], self.rb.rulebook_version)
        self.assertEqual(len(self.out["content_hash"]), 12)
        self.assertEqual(self.out["content_hash_basis"], "canonical_json")
        required = {
            "risk_flags.negative_price_window.price_below_yuan_per_mwh",
            "risk_flags.deep_valley_high_risk",
            "risk_flags.evening_ramp_window",
            "risk_flags.ramp_shift_alert_minutes",
            "uncertainty.k_cap",
            "deviation.tolerance_band_pct",
        }
        rules = {item["rule"] for item in self.out["judgements"]}
        self.assertTrue(required <= rules, required - rules)
        for item in self.out["judgements"]:
            with self.subTest(rule=item["rule"]):
                self.assertEqual(set(item), {
                    "rule", "field_path", "value", "placeholder", "source", "triggered", "trigger"
                })
                self.assertEqual(item["rule"], item["field_path"])
                self.assertTrue(item["placeholder"])
                self.assertIn("占位", item["source"])
                self.assertIsInstance(item["triggered"], int)
                self.assertTrue(item["trigger"])

    def test_rulebook_object_input_uses_file_hash(self):
        out = trading.build_trading_snapshot(load_rows(), self.rb)
        self.assertEqual(out["content_hash"], self.rb.content_hash)
        self.assertEqual(out["content_hash_basis"], "file_bytes")
        self.assertEqual(out["segments"], self.out["segments"])
        self.assertEqual(out["flags"], self.out["flags"])

    def test_load_index_shape_values_and_disclaimer(self):
        li = self.out["load_index"]
        self.assertIsInstance(li, dict)
        self.assertEqual(set(li), {
            "points", "step_hours", "hdd_base_c", "cdd_base_c",
            "hdd_mean_c", "cdd_mean_c", "hdd_degree_hours", "cdd_degree_hours",
            "apparent_temperature_c", "placeholder", "source", "note",
        })
        self.assertEqual(li["points"], 96)
        self.assertEqual(li["step_hours"], 0.25)
        self.assertEqual(li["hdd_base_c"], 18.0)
        self.assertEqual(li["cdd_base_c"], 26.0)
        # fixture t2m=25℃，默认基准下 HDD/CDD 均为 0（真实 0，非缺测补位）
        self.assertEqual(li["hdd_mean_c"], 0.0)
        self.assertEqual(li["cdd_mean_c"], 0.0)
        self.assertEqual(li["hdd_degree_hours"], 0.0)
        self.assertEqual(li["cdd_degree_hours"], 0.0)
        at = li["apparent_temperature_c"]
        self.assertEqual(set(at), {"mean", "min", "max"})
        # 60 点 ws10m=2（AT=24.814331378...）+ 36 点 ws10m=12（AT=17.814331378...）
        self.assertAlmostEqual(at["min"], 17.8143313780775, places=6)
        self.assertAlmostEqual(at["max"], 24.8143313780775, places=6)
        self.assertAlmostEqual(at["mean"], 22.1893313780775, places=6)
        self.assertTrue(li["placeholder"])
        self.assertIn("非负荷预测", li["source"])
        self.assertIn("占位待核对", li["source"])
        self.assertIn("Steadman", li["note"])
        self.assertIn("step_hours", li["note"])
        self.assertTrue(any("load_index" in gap and "非官方规则" in gap for gap in self.out["rulebook_gaps"]))
        self.assertFalse(any("负荷侧指数未实现" in gap for gap in self.out["rulebook_gaps"]))
        text = json.dumps(li, ensure_ascii=False)
        for redline in ("置信区间", "覆盖率", "准确率", "预测区间", "胜率"):
            self.assertNotIn(redline, text)
        self.assertIn("占位规则，不可用于正式申报", self.out["disclaimer"])
        self.assertIn("非功率预测", self.out["disclaimer"])

    def test_load_index_base_override_nonzero(self):
        li = snapshot(hdd_base_c=26.0, cdd_base_c=20.0)["load_index"]
        self.assertEqual(li["hdd_base_c"], 26.0)
        self.assertEqual(li["cdd_base_c"], 20.0)
        self.assertEqual(li["hdd_mean_c"], 1.0)
        self.assertEqual(li["cdd_mean_c"], 5.0)
        self.assertTrue(close(li["hdd_degree_hours"], 24.0))
        self.assertTrue(close(li["cdd_degree_hours"], 120.0))

    def test_load_index_rulebook_bases_and_missing_fallback(self):
        rb = rule_dict()
        rb["load_index"]["hdd_base_c"] = 26.0
        rb["load_index"].pop("cdd_base_c")
        out = snapshot(rb=rb)
        li = out["load_index"]
        self.assertEqual(li["hdd_base_c"], 26.0)
        self.assertEqual(li["cdd_base_c"], 26.0)  # 函数默认，不是 rulebook 造数
        self.assertTrue(any("load_index.cdd_base_c" in gap for gap in out["rulebook_gaps"]))

    def test_load_index_missing_values_are_gaps_not_zero_filled(self):
        rows = load_rows()
        rows[0]["t2m"] = None
        rows[1]["rh2m"] = None
        rows[2]["ws10m"] = None
        out = snapshot(rows=rows, hdd_base_c=26.0, cdd_base_c=20.0)
        li = out["load_index"]
        self.assertEqual(li["hdd_mean_c"], 1.0)
        self.assertEqual(li["cdd_mean_c"], 5.0)
        self.assertTrue(any("未用 0 补位" in gap for gap in out["data_gaps"]))

        empty = load_rows()
        for row in empty:
            row["t2m"] = None
        out2 = snapshot(rows=empty)
        li2 = out2["load_index"]
        for key in ("hdd_mean_c", "cdd_mean_c", "hdd_degree_hours", "cdd_degree_hours"):
            self.assertIsNone(li2[key], key)
        for key in ("mean", "min", "max"):
            self.assertIsNone(li2["apparent_temperature_c"][key], key)
        self.assertTrue(any("未用 0 补位" in gap for gap in out2["data_gaps"]))

    def test_load_index_rejects_invalid_explicit_base(self):
        for bad in (True, "26", float("nan"), float("inf")):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    snapshot(hdd_base_c=bad)
                with self.assertRaises(ValueError):
                    snapshot(cdd_base_c=bad)

    def test_purity_and_no_input_mutation(self):
        rows, rb = load_rows(), rule_dict()
        rows_before, rb_before = copy.deepcopy(rows), copy.deepcopy(rb)
        first = trading.build_trading_snapshot(rows, rb)
        second = trading.build_trading_snapshot(rows, rb)
        self.assertEqual(first, second)
        self.assertEqual(rows, rows_before)
        self.assertEqual(rb, rb_before)


class GoldenTest(unittest.TestCase):
    def test_output_matches_golden(self):
        self.assertTrue(GOLDEN.is_file(), "缺少金样本：见模块 docstring 的重生成命令")
        expected = json.loads(GOLDEN.read_text(encoding="utf-8"))
        assert_json_close(self, json.loads(json.dumps(snapshot())), expected)


if __name__ == "__main__":
    unittest.main()
