"""1h→15min 线性插值（默认）/ 阶跃保持（可选）重采样的离线单测：不联网、不 import client、不消耗额度。

2026-12-05 用户拍板覆盖 0.7.0 决议：默认 linear，各分辨率独立计算，不要求跨分辨率守恒。
金样本 tests/fixtures/resample_step_hold.golden.json 锁的是旧 step_hold 口径，重生成须显式传参：

.venv/bin/python -c "import json;from pathlib import Path;from tianji_power_mcp.derive import resample_1h_to_15min as f;rows=json.loads(Path('tests/fixtures/sample.json').read_text(encoding='utf-8'))['rows'][:3];p=Path('tests/fixtures/resample_step_hold.golden.json');p.write_text(json.dumps(f(rows,method='step_hold'),ensure_ascii=False,indent=2)+'\n',encoding='utf-8')"

改格式前先人工审阅打印输出，再落盘；不要把自动生成的差异直接提交。
"""

from __future__ import annotations

import json
import math
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from tianji_power_mcp.derive import (
    RESAMPLE_DATA_GAP,
    RESAMPLE_METHOD,
    RESAMPLE_SOURCE,
    resample_1h_to_15min,
)

FIXTURE = Path(__file__).parent / "fixtures" / "sample.json"
GOLDEN = Path(__file__).parent / "fixtures" / "resample_step_hold.golden.json"


def load_rows() -> list[dict]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))["rows"]


def without_time(row: dict) -> dict:
    return {key: value for key, value in row.items() if key != "time"}


class ResampleConstantsTest(unittest.TestCase):
    def test_fallback_labels_are_exact(self):
        self.assertEqual(RESAMPLE_SOURCE, "resampled_from_1h")
        self.assertEqual(RESAMPLE_METHOD, "linear")
        self.assertEqual(
            RESAMPLE_DATA_GAP,
            "上游未授权 15min，由 1h 线性插值重采样（各分辨率独立计算，允许细微差别，"
            "不得当作原生 15min 数据）",
        )
        # 缺口显性化红线：标注必须同时说明「本地重采样」与「不得当作原生 15min」
        # 且与对话测试 CT-005 的预期要点「由 1h 线性插值重采样」逐字一致
        self.assertIn("线性插值重采样", RESAMPLE_DATA_GAP)
        self.assertIn("不得当作原生 15min", RESAMPLE_DATA_GAP)


class ResampleShapeTest(unittest.TestCase):
    def test_row_count_is_four_times(self):
        rows = load_rows()
        self.assertEqual(len(resample_1h_to_15min(rows)), len(rows) * 4)

    def test_first_and_last_time_boundaries(self):
        out = resample_1h_to_15min(load_rows())
        self.assertEqual(out[0]["time"], "2026-11-18T09:00+08:00")
        self.assertEqual(out[-1]["time"], "2026-11-19T08:45+08:00")
        moments = [datetime.fromisoformat(row["time"]) for row in out]
        self.assertEqual(moments, sorted(moments))
        self.assertTrue(all(m.minute in (0, 15, 30, 45) for m in moments))

    def test_time_format_is_isomorphic_to_input(self):
        rows = load_rows()
        out = resample_1h_to_15min(rows)
        for i, row in enumerate(rows):
            suffix = row["time"][16:]  # "+08:00" 等时区尾巴原样保留，不引入时区假设
            for k in range(4):
                sub = out[4 * i + k]["time"]
                self.assertEqual(len(sub), len(row["time"]))
                self.assertEqual(sub[16:], suffix)
                self.assertEqual(sub[:10], row["time"][:10])
                self.assertEqual(sub[10], row["time"][10])
                self.assertEqual(sub[13], row["time"][13])
                expected = (datetime.fromisoformat(row["time"]) + timedelta(minutes=15 * k)).isoformat(
                    timespec="minutes"
                )
                self.assertEqual(sub, expected)

    def test_utc_z_suffix_is_preserved(self):
        out = resample_1h_to_15min([{"time": "2026-11-18T09:00:00Z", "tp": 1.0}])
        self.assertEqual(
            [row["time"] for row in out],
            [
                "2026-11-18T09:00:00Z",
                "2026-11-18T09:15:00Z",
                "2026-11-18T09:30:00Z",
                "2026-11-18T09:45:00Z",
            ],
        )


class ResampleStepHoldTest(unittest.TestCase):
    """旧口径回归：显式 method='step_hold' 的行为逐位不变（纯函数自身断言保持严格）。"""

    def test_values_are_held_within_each_hour(self):
        rows = load_rows()
        out = resample_1h_to_15min(rows, method="step_hold")
        for i, row in enumerate(rows):
            for k in range(4):
                sub = out[4 * i + k]
                self.assertEqual(without_time(sub), without_time(row))
                self.assertEqual(
                    sub["time"],
                    (datetime.fromisoformat(row["time"]) + timedelta(minutes=15 * k)).isoformat(
                        timespec="minutes"
                    ),
                )

    def test_input_rows_are_not_mutated(self):
        rows = load_rows()
        before = json.loads(json.dumps(rows))
        resample_1h_to_15min(rows, method="step_hold")
        self.assertEqual(rows, before)


class ResampleEnergyTest(unittest.TestCase):
    """step_hold 自身的守恒行为保持严格；线性口径另在 ResampleLinearTest 下做宽松 sanity。"""

    def test_hourly_rate_conservation(self):
        rows = load_rows()
        out = resample_1h_to_15min(rows, method="step_hold")
        # 阶跃保持把每小时速率拆成 4×0.25h；浮点求和顺序在不同 Python 版本
        # 可能差 1 个 ULP（3.10 实测 3.5030992223999996e-16 vs 3.5030992224e-16），
        # 用紧相对容差判定守恒，而不是依赖逐位相等。
        self.assertTrue(
            math.isclose(
                sum(row["tp"] * 0.25 for row in out),
                sum(row["tp"] for row in rows),
                rel_tol=1e-12,
                abs_tol=0.0,
            )
        )
        # 非零样本：1.5 + 2.5 mm/hr × 1h = 8 条 × 0.25h 后仍是 4.0 mm
        synthetic = [
            {"time": "2026-11-18T09:00+08:00", "tp": 1.5},
            {"time": "2026-11-18T10:00+08:00", "tp": 2.5},
        ]
        synth_out = resample_1h_to_15min(synthetic, method="step_hold")
        self.assertEqual(sum(row["tp"] * 0.25 for row in synth_out), 4.0)
        self.assertEqual(sum(row["tp"] for row in synthetic), 4.0)

    def test_instantaneous_field_is_repeated_not_interpolated(self):
        rows = load_rows()
        out = resample_1h_to_15min(rows, method="step_hold")
        for i, row in enumerate(rows):
            self.assertEqual([out[4 * i + k]["ssrd"] for k in range(4)], [row["ssrd"]] * 4)


class ResampleLinearTest(unittest.TestCase):
    """linear 插值正确性（严格）+ 跨分辨率总量 sanity（宽松）。"""

    def test_endpoints_are_exact_and_midpoints_are_linear(self):
        rows = [
            {"time": "2026-11-18T09:00+08:00", "t2m": 0.0, "ws100m": 4.0},
            {"time": "2026-11-18T10:00+08:00", "t2m": 12.0, "ws100m": 8.0},
        ]
        out = resample_1h_to_15min(rows)
        # 整点精确等于原生小时值；中间按 0.25/0.5/0.75 线性
        self.assertEqual([out[k]["t2m"] for k in range(4)], [0.0, 3.0, 6.0, 9.0])
        self.assertEqual(out[4]["t2m"], 12.0)  # 下一小时 :00 精确落右端
        self.assertEqual([out[k]["ws100m"] for k in range(4)], [4.0, 5.0, 6.0, 7.0])
        self.assertEqual(out[4]["ws100m"], 8.0)
        for i, value in enumerate(out):
            self.assertEqual(
                value["time"], f"2026-11-18T{9 + i // 4:02d}:{15 * (i % 4):02d}+08:00"
            )

    def test_monotonic_interval_stays_monotonic(self):
        rows = [
            {"time": "2026-11-18T09:00+08:00", "ssrd": 0.0},
            {"time": "2026-11-18T10:00+08:00", "ssrd": 400.0},
            {"time": "2026-11-18T11:00+08:00", "ssrd": 100.0},
        ]
        values = [row["ssrd"] for row in resample_1h_to_15min(rows)]
        self.assertEqual(values[:4], [0.0, 100.0, 200.0, 300.0])
        self.assertEqual(values[4:8], [400.0, 325.0, 250.0, 175.0])
        self.assertEqual(values[8], 100.0)

    def test_wind_direction_stays_step_held(self):
        rows = [
            {"time": "2026-11-18T09:00+08:00", "wd100m": 350.0, "wd10m": 10.0, "t2m": 0.0},
            {"time": "2026-11-18T10:00+08:00", "wd100m": 10.0, "wd10m": 30.0, "t2m": 8.0},
        ]
        out = resample_1h_to_15min(rows)
        # 环形量线性无意义（350°→10° 不能插成 180°），保持阶跃
        self.assertEqual([row["wd100m"] for row in out[:4]], [350.0] * 4)
        self.assertEqual([row["wd10m"] for row in out[:4]], [10.0] * 4)
        self.assertEqual(out[4]["wd100m"], 10.0)
        self.assertEqual([row["t2m"] for row in out[:4]], [0.0, 2.0, 4.0, 6.0])

    def test_last_hour_is_held_and_non_numeric_fields_are_preserved(self):
        rows = [
            {"time": "2026-11-18T09:00+08:00", "t2m": 1.0, "time_init": "a"},
            {"time": "2026-11-18T10:00+08:00", "t2m": 5.0, "time_init": "b"},
        ]
        out = resample_1h_to_15min(rows)
        self.assertEqual([row["t2m"] for row in out[4:]], [5.0] * 4)
        self.assertEqual([row["time_init"] for row in out[:4]], ["a"] * 4)
        self.assertEqual([row["time_init"] for row in out[4:]], ["b"] * 4)

    def test_continuous_totals_within_5pct_sanity_band(self):
        """跨分辨率精确守恒断言已按用户拍板移除，改为提示性 sanity。

        0.6.0 实测线性重建会让风电/光伏电量偏差 0.175 / 0.22 MWh、日出边界多算
        0.75h 亮行；2026-12-05 用户拍板「各分辨率独立计算，不对照，接受细微差别」。
        本样本 8 个连续数值字段的最大总量偏差实测 1.63%（ssrd），故取 5% 作
        提示性上界；不是守恒承诺，仅防量级错误。
        """
        rows = load_rows()
        out = resample_1h_to_15min(rows)
        for name in rows[0]:
            if name == "time" or name in ("wd10m", "wd100m"):
                continue  # 环形量按阶跃保持，单列断言
            native = sum(row[name] for row in rows)
            rebuilt = sum(row[name] * 0.25 for row in out)
            with self.subTest(field=name):
                self.assertTrue(
                    math.isclose(rebuilt, native, rel_tol=0.05, abs_tol=1e-9),
                    f"{name}: linear={rebuilt} vs 1h={native}",
                )


class ResampleValidationTest(unittest.TestCase):
    def test_method_whitelist_rejects_unknown_method(self):
        with self.assertRaises(ValueError) as ctx:
            resample_1h_to_15min(load_rows(), method="cubic")
        message = str(ctx.exception)
        self.assertIn("linear", message)
        self.assertIn("step_hold", message)

    def test_both_documented_methods_are_accepted(self):
        rows = load_rows()[:2]
        self.assertEqual(len(resample_1h_to_15min(rows, method="linear")), 8)
        self.assertEqual(len(resample_1h_to_15min(rows, method="step_hold")), 8)

    def test_missing_time_fails_fast_with_row_index(self):
        with self.assertRaises(ValueError) as ctx:
            resample_1h_to_15min([{"t2m": 1.0}])
        self.assertIn("第 0 行", str(ctx.exception))

    def test_invalid_time_fails_fast_with_row_index(self):
        rows = [
            {"time": "2026-11-18T09:00+08:00"},
            {"time": "not-a-time"},
        ]
        with self.assertRaises(ValueError) as ctx:
            resample_1h_to_15min(rows)
        self.assertIn("第 1 行", str(ctx.exception))

    def test_non_string_time_fails_fast(self):
        with self.assertRaises(ValueError) as ctx:
            resample_1h_to_15min([{"time": 123456}])
        self.assertIn("第 0 行", str(ctx.exception))


class ResampleDeterminismTest(unittest.TestCase):
    def test_same_input_twice_is_identical(self):
        rows = load_rows()
        self.assertEqual(resample_1h_to_15min(rows), resample_1h_to_15min(rows))


class ResampleGoldenTest(unittest.TestCase):
    def test_matches_golden_row_by_row(self):
        self.assertTrue(GOLDEN.is_file(), "缺少金样本：见模块 docstring 的重生成命令")
        expected = json.loads(GOLDEN.read_text(encoding="utf-8"))
        self.assertEqual(resample_1h_to_15min(load_rows()[:3], method="step_hold"), expected)


class ResampleEmptyTest(unittest.TestCase):
    def test_empty_rows_return_empty_list(self):
        self.assertEqual(resample_1h_to_15min([]), [])

    def test_method_is_validated_before_empty_rows(self):
        with self.assertRaises(ValueError):
            resample_1h_to_15min([], method="cubic")


if __name__ == "__main__":
    unittest.main()
