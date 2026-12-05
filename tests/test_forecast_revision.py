"""forecast_revision 纯计算层离线测试：Δ、爬坡漂移、信号三分支、缺口与金样本。零联网。"""

from __future__ import annotations

import copy
import json
import math
import unittest
from pathlib import Path

from tianji_power_mcp import power, pv, revision
from tianji_power_mcp.derive import parse_iso_datetime, resample_1h_to_15min, wind_at_height

FIXTURES = Path(__file__).parent / "fixtures"
LATEST_INIT = "2026-11-17T20:00+08:00"
PREV_INIT = "2026-11-17T08:00+08:00"


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def latest_payload() -> dict:
    return load("forecast_revision_latest.json")


def prev_payload() -> dict:
    return load("forecast_revision_prev.json")


def energy(rows: list[dict], step: float = 1.0, capacity_mw: float = 5.0) -> tuple[float, float]:
    """独立复算理论电量（同 power/pv 口径），用于精确断言 Δ。"""
    wind = sum(
        power.pu_from_wind(wind_at_height(r["ws10m"], r["ws100m"], 100.0), 3.0, 12.0, 25.0)
        * capacity_mw * step for r in rows
    )
    solar = sum(pv.pu_from_ghi(r["ssrd"], r["t2m"]) * capacity_mw * step for r in rows)
    return wind, solar


class AssertCloseMixin:
    def assert_close(self, actual: float | None, expected: float | None, msg: str = "") -> None:
        self.assertIsNotNone(actual, msg or "期望有数值，实际为 None")
        self.assertTrue(
            math.isclose(float(actual), float(expected), rel_tol=1e-12, abs_tol=1e-12),
            f"{msg}: {actual!r} != {expected!r}",
        )

    def assert_json_close(self, actual, expected, path: str = "") -> None:
        """整体比对：浮点用 isclose(rel_tol=1e-12)，故无需把 Δ 字段从比对中排除。"""
        label = path or "<root>"
        if isinstance(expected, dict):
            self.assertIsInstance(actual, dict, label)
            self.assertEqual(set(actual), set(expected), label)
            for key in expected:
                self.assert_json_close(actual[key], expected[key], f"{label}.{key}")
        elif isinstance(expected, list):
            self.assertIsInstance(actual, list, label)
            self.assertEqual(len(actual), len(expected), label)
            for index, (a, e) in enumerate(zip(actual, expected)):
                self.assert_json_close(a, e, f"{label}[{index}]")
        elif isinstance(expected, bool) or expected is None or isinstance(expected, str):
            self.assertEqual(actual, expected, label)
        elif isinstance(expected, (int, float)):
            self.assertIsInstance(actual, (int, float), label)
            self.assert_close(actual, expected, label)
        else:
            self.assertEqual(actual, expected, label)


class GoldenAndDeltaTest(AssertCloseMixin, unittest.TestCase):
    def setUp(self):
        self.latest = latest_payload()
        self.previous = prev_payload()
        self.out = revision.compute_revision(self.latest, self.previous)

    def test_golden_sample_whole_output(self):
        self.assert_json_close(self.out, load("forecast_revision_golden.json"))

    def test_run_inits_are_adjacent_12h_apart(self):
        self.assertEqual(self.out["latest_run_init"], LATEST_INIT)
        self.assertEqual(self.out["previous_run_init"], PREV_INIT)
        a = parse_iso_datetime(LATEST_INIT)
        b = parse_iso_datetime(PREV_INIT)
        self.assertEqual((a - b).total_seconds() / 3600, 12.0)

    def test_ws_and_ssrd_deltas_exact(self):
        lrows, prows = self.latest["rows"], self.previous["rows"]
        ws_l = [r["ws100m"] for r in lrows]
        ws_p = [r["ws100m"] for r in prows]
        ss_l = [r["ssrd"] for r in lrows]
        ss_p = [r["ssrd"] for r in prows]
        self.assert_close(self.out["d_ws100m"]["mean_delta"], sum(ws_l) / len(ws_l) - sum(ws_p) / len(ws_p))
        self.assert_close(self.out["d_ws100m"]["peak_delta"], max(ws_l) - max(ws_p))
        self.assert_close(self.out["d_ssrd"]["mean_delta"], sum(ss_l) / len(ss_l) - sum(ss_p) / len(ss_p))
        self.assert_close(self.out["d_ssrd"]["peak_delta"], max(ss_l) - max(ss_p))

    def test_energy_delta_exact(self):
        lw, lp = energy(self.latest["rows"])
        pw, pp = energy(self.previous["rows"])
        self.assert_close(self.out["d_energy_mwh"]["wind"], lw - pw)
        self.assert_close(self.out["d_energy_mwh"]["pv"], lp - pp)
        self.assertEqual(self.out["data_gaps"], [])

    def test_ramp_shift_minus_sixty_minutes(self):
        # 规则：晚高峰 17:00-21:00 内理论出力下降最陡一步的结束时刻，latest 18:00 − previous 19:00
        self.assertEqual(self.out["ramp_shift_minutes"], -60.0)


class SignalTest(AssertCloseMixin, unittest.TestCase):
    def test_up_signal(self):
        out = revision.compute_revision(latest_payload(), prev_payload())
        self.assertEqual(out["signal"], "出力上修")

    def test_down_signal(self):
        # 最新一期出力整体归零 → 相对上期变化 -100%，远低于占位下修阈值
        latest = prev_payload()
        latest["run_time_init"] = LATEST_INIT
        for row in latest["rows"]:
            row["ws100m"] = 0.0
            row["ssrd"] = 0.0
        out = revision.compute_revision(latest, prev_payload())
        self.assertEqual(out["signal"], "出力下修")
        self.assertEqual(out["data_gaps"], [])

    def test_flat_signal_when_two_runs_identical(self):
        same = prev_payload()
        out = revision.compute_revision(same, prev_payload())
        self.assertEqual(out["signal"], "基本持平")
        self.assert_close(out["d_ws100m"]["mean_delta"], 0.0)
        self.assert_close(out["d_ssrd"]["peak_delta"], 0.0)
        self.assert_close(out["d_energy_mwh"]["wind"], 0.0)
        self.assert_close(out["d_energy_mwh"]["pv"], 0.0)
        self.assertEqual(out["ramp_shift_minutes"], 0.0)

    def test_flat_signal_within_placeholder_band(self):
        # 小幅上修 1%（< 占位阈值 5%）仍判「基本持平」
        latest = prev_payload()
        latest["run_time_init"] = LATEST_INIT
        for row in latest["rows"]:
            row["ws100m"] = row["ws100m"] * 1.01
            row["ssrd"] = row["ssrd"] * 1.01
        out = revision.compute_revision(latest, prev_payload())
        self.assertEqual(out["signal"], "基本持平")


class DataGapTest(AssertCloseMixin, unittest.TestCase):
    def test_missing_previous_none_no_exception_and_no_fabrication(self):
        out = revision.compute_revision(latest_payload(), None)
        self.assertIsNone(out["previous_run_init"])
        self.assertTrue(any("上一期快照缺失" in gap for gap in out["data_gaps"]))
        self.assertIsNone(out["signal"])
        self.assertIsNone(out["d_ws100m"]["mean_delta"])
        self.assertIsNone(out["d_ssrd"]["peak_delta"])
        self.assertIsNone(out["d_energy_mwh"]["wind"])
        self.assertIsNone(out["ramp_shift_minutes"])

    def test_missing_previous_empty_payload(self):
        out = revision.compute_revision(latest_payload(), {})
        self.assertTrue(any("上一期快照缺失" in gap for gap in out["data_gaps"]))
        self.assertIsNone(out["signal"])

    def test_window_alignment_truncates_to_shorter(self):
        latest, previous = latest_payload(), prev_payload()
        previous["rows"] = previous["rows"][:12]
        out = revision.compute_revision(latest, previous)
        self.assertTrue(any("两期行数不等" in gap for gap in out["data_gaps"]))
        lw, lp = energy(latest["rows"][:12])
        pw, pp = energy(previous["rows"])
        self.assert_close(out["d_energy_mwh"]["wind"], lw - pw)
        self.assert_close(out["d_energy_mwh"]["pv"], lp - pp)
        self.assert_close(out["d_ws100m"]["mean_delta"], 0.5)

    def test_15min_linear_delta_within_sanity_band(self):
        """跨分辨率 Δ 精确相等断言已按用户拍板移除，改为提示性 sanity。

        线性重建后两期同时重采样，风电 Δ 差 3.6e-14、光伏 Δ 差 0.00109 MWh
        （相对约 0.08%）。2026-12-05 用户拍板各分辨率独立计算、接受细微差别，
        故此处用 rel_tol=0.01；其余 Δ/金样本断言仍走严格 assert_close，不动。
        """
        latest, previous = latest_payload(), prev_payload()
        base = revision.compute_revision(latest, previous)
        latest["rows"] = resample_1h_to_15min(latest["rows"])
        previous["rows"] = resample_1h_to_15min(previous["rows"])
        out = revision.compute_revision(latest, previous)
        for kind in ("wind", "pv"):
            with self.subTest(kind=kind):
                self.assertTrue(
                    math.isclose(
                        out["d_energy_mwh"][kind],
                        base["d_energy_mwh"][kind],
                        rel_tol=0.01,
                        abs_tol=1e-9,
                    ),
                    f"{kind}: {out['d_energy_mwh'][kind]} != {base['d_energy_mwh'][kind]}",
                )
        self.assertEqual(out["data_gaps"], [])

    def test_unsupported_step_is_annotated_and_falls_back_to_1h(self):
        def half_hour(rows: list[dict]) -> list[dict]:
            times = [f"2026-11-18T{9 + i // 2:02d}:{30 * (i % 2):02d}+08:00" for i in range(len(rows))]
            return [dict(row, time=stamp) for row, stamp in zip(rows, times)]

        latest, previous = latest_payload(), prev_payload()
        latest["rows"] = half_hour(latest["rows"])
        previous["rows"] = half_hour(previous["rows"])
        out = revision.compute_revision(latest, previous)
        self.assertTrue(any("非 15/60" in gap for gap in out["data_gaps"]))
        lw, lp = energy(latest["rows"])
        pw, pp = energy(previous["rows"])
        self.assert_close(out["d_energy_mwh"]["wind"], lw - pw)
        self.assert_close(out["d_energy_mwh"]["pv"], lp - pp)

    def test_missing_field_values_are_annotated(self):
        latest = latest_payload()
        latest["rows"][0]["ws100m"] = None
        latest["rows"][1]["ssrd"] = "N/A"
        out = revision.compute_revision(latest, prev_payload())
        self.assertTrue(any("ws100m 缺失或非数值" in gap for gap in out["data_gaps"]))
        self.assertTrue(any("ssrd 缺失或非数值" in gap for gap in out["data_gaps"]))

    def test_no_evening_rows_yields_ramp_gap(self):
        latest, previous = latest_payload(), prev_payload()
        latest["rows"] = latest["rows"][:4]
        previous["rows"] = previous["rows"][:4]
        out = revision.compute_revision(latest, previous)
        self.assertIsNone(out["ramp_shift_minutes"])
        self.assertTrue(any("晚高峰窗口内可用行不足 2 行" in gap for gap in out["data_gaps"]))

    def test_zero_previous_energy_yields_no_signal(self):
        latest, previous = latest_payload(), prev_payload()
        for row in previous["rows"]:
            row["ws100m"] = 0.0
            row["ssrd"] = 0.0
        out = revision.compute_revision(latest, previous)
        self.assertIsNone(out["signal"])
        self.assertTrue(any("signal 无法按相对阈值判定" in gap for gap in out["data_gaps"]))

    def test_missing_run_time_init_annotated(self):
        latest, previous = latest_payload(), prev_payload()
        latest.pop("run_time_init")
        previous.pop("run_time_init")
        out = revision.compute_revision(latest, previous)
        self.assertIsNone(out["latest_run_init"])
        self.assertIsNone(out["previous_run_init"])
        self.assertTrue(any("latest.run_time_init 缺失" in gap for gap in out["data_gaps"]))
        self.assertTrue(any("previous.run_time_init 缺失" in gap for gap in out["data_gaps"]))


class ContractAndPurityTest(AssertCloseMixin, unittest.TestCase):
    def test_disclaimer_and_output_keys_locked(self):
        out = revision.compute_revision(latest_payload(), prev_payload())
        self.assertEqual(out["disclaimer"], "非预测更新，仅为本地两期起报对比")
        self.assertEqual(
            set(out),
            {
                "latest_run_init", "previous_run_init", "d_ws100m", "d_ssrd",
                "d_energy_mwh", "ramp_shift_minutes", "signal", "data_gaps", "disclaimer",
            },
        )

    def test_same_input_same_output_and_no_mutation(self):
        latest, previous = latest_payload(), prev_payload()
        snapshot = (copy.deepcopy(latest), copy.deepcopy(previous))
        first = revision.compute_revision(latest, previous)
        second = revision.compute_revision(latest, previous)
        self.assertEqual(first, second)
        self.assertEqual((latest, previous), snapshot)


if __name__ == "__main__":
    unittest.main()
