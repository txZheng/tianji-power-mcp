"""1h→15min 阶跃保持重采样的离线单测：不联网、不 import client、不消耗额度。

金样本 tests/fixtures/resample_step_hold.golden.json 由 sample.json 前 3 行重生成：

.venv/bin/python -c "import json;from pathlib import Path;from tianji_power_mcp.derive import resample_1h_to_15min as f;rows=json.loads(Path('tests/fixtures/sample.json').read_text(encoding='utf-8'))['rows'][:3];p=Path('tests/fixtures/resample_step_hold.golden.json');p.write_text(json.dumps(f(rows),ensure_ascii=False,indent=2)+'\n',encoding='utf-8')"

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
        self.assertEqual(RESAMPLE_METHOD, "step_hold")
        self.assertEqual(RESAMPLE_DATA_GAP, "上游未授权 15min，由 1h 阶跃保持重采样")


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
    def test_values_are_held_within_each_hour(self):
        rows = load_rows()
        out = resample_1h_to_15min(rows)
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
        resample_1h_to_15min(rows)
        self.assertEqual(rows, before)


class ResampleEnergyTest(unittest.TestCase):
    def test_hourly_rate_conservation(self):
        rows = load_rows()
        out = resample_1h_to_15min(rows)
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
        synth_out = resample_1h_to_15min(synthetic)
        self.assertEqual(sum(row["tp"] * 0.25 for row in synth_out), 4.0)
        self.assertEqual(sum(row["tp"] for row in synthetic), 4.0)

    def test_instantaneous_field_is_repeated_not_interpolated(self):
        rows = load_rows()
        out = resample_1h_to_15min(rows)
        for i, row in enumerate(rows):
            self.assertEqual([out[4 * i + k]["ssrd"] for k in range(4)], [row["ssrd"]] * 4)


class ResampleValidationTest(unittest.TestCase):
    def test_method_whitelist_rejects_linear(self):
        with self.assertRaises(ValueError) as ctx:
            resample_1h_to_15min(load_rows(), method="linear")
        message = str(ctx.exception)
        self.assertIn("守恒", message)
        self.assertIn("step_hold", message)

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
        self.assertEqual(resample_1h_to_15min(load_rows()[:3]), expected)


class ResampleEmptyTest(unittest.TestCase):
    def test_empty_rows_return_empty_list(self):
        self.assertEqual(resample_1h_to_15min([]), [])

    def test_method_is_validated_before_empty_rows(self):
        with self.assertRaises(ValueError):
            resample_1h_to_15min([], method="linear")


if __name__ == "__main__":
    unittest.main()
