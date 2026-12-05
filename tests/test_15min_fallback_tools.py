"""既有工具 15min 工具层回退离线测试：全程 fake client + socket 打桩，零联网。

覆盖 theoretical_power / wind_solar_snapshot / get_dataset / daily_summary：
已知未授权 → 不发 15min 请求、1h 取数一次、本地线性插值重建并显性标注；
能力未知 → 运行时 20010 回退；非法 t_res fail-fast；默认 1h 无回退标注。
"""

from __future__ import annotations

import copy
import json
import math
import unittest
from pathlib import Path
from unittest.mock import patch

from tianji_power_mcp import derive, server as srv
from tianji_power_mcp.client import Coverage, ResolutionDenied, Series, iso

FIXTURE = Path(__file__).parent / "fixtures" / "sample.json"
LOC = "112.55,37.87"


def load_rows() -> list[dict]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))["rows"]


def no_network():
    return patch("socket.socket", side_effect=AssertionError("零联网约束被触发"))


class FakeClient:
    """按 t_res 返回 1h / 15min 行；可模拟已知授权、未知能力与 20010 运行时拒权。"""

    def __init__(self, *, allowed=None, deny=False):
        self.rows_1h = load_rows()
        self.rows_15min = derive.resample_1h_to_15min(self.rows_1h)
        self.allowed = allowed
        self.deny = deny
        self.seen: list[str] = []
        self.calls = 0

    def capability(self):
        if self.allowed is None:
            return {"limits": {}}  # 能力未知 → 触发 20010 运行时回退
        return {"limits": {"t_res_allowed": list(self.allowed)}}

    def series_for_window(self, location, window, t_res="1h"):
        self.seen.append(t_res)
        if self.deny and t_res == "15min":
            raise ResolutionDenied("时间分辨率未授权（20010）：15min")
        rows = copy.deepcopy(self.rows_15min if t_res == "15min" else self.rows_1h)
        self.calls += 1
        return Series(
            rows=rows,
            units={name: "u" for name in rows[0] if name != "time"},
            fields=[name for name in rows[0] if name != "time"],
            time_init=rows[0]["time"],
            dataset_rows=len(rows),
            fcst_days=2,
            calls=1,
            coverage=Coverage(
                requested_from=iso(window.start),
                requested_to=iso(window.end),
                run_time_init=rows[0]["time"],
                data_from=rows[0]["time"],
                data_to=rows[-1]["time"],
                complete=True,
                fcst_days=2,
            ),
        )


class FallbackToolsTest(unittest.TestCase):
    TOOLS = (
        "theoretical_power",
        "wind_solar_snapshot",
        "get_dataset",
        "daily_summary",
    )

    def setUp(self):
        self.client = FakeClient(allowed=["1h"])
        original = srv._client
        srv._client = lambda: self.client
        self.addCleanup(setattr, srv, "_client", original)

    def invoke(self, name: str, t_res: str | None = None):
        self.client.seen.clear()
        kwargs = {"hours": 24}
        if name == "daily_summary":
            kwargs["kind"] = "both"
        if t_res is not None:
            kwargs["t_res"] = t_res
        return getattr(srv, name)(LOC, **kwargs)

    def assert_fallback_note(self, out: dict, *, reason_fragment: str):
        self.assertTrue(out["ok"], out.get("error"))
        data = out["data"]
        note = data["resample"]
        self.assertEqual(note["source"], derive.RESAMPLE_SOURCE)
        self.assertEqual(note["interpolation"], derive.RESAMPLE_METHOD)
        self.assertEqual(note["method"], derive.RESAMPLE_METHOD)
        self.assertEqual(note["from_t_res"], "1h")
        self.assertEqual(note["to_t_res"], "15min")
        self.assertIn(reason_fragment, note["reason"])
        self.assertIn(derive.RESAMPLE_DATA_GAP, data["data_gaps"])
        self.assertEqual(out["api"]["rows"], 96)  # 1h 行已本地重采样为 15min

    def test_known_unauthorized_sends_no_15min_request(self):
        for name in self.TOOLS:
            with self.subTest(tool=name), no_network():
                out = self.invoke(name, "15min")
            self.assertEqual(self.client.seen, ["1h"])
            self.assert_fallback_note(out, reason_fragment="能力申报")
        self.assertEqual(self.client.calls, len(self.TOOLS))

    def test_runtime_20010_falls_back(self):
        self.client = FakeClient(allowed=None, deny=True)
        for name in self.TOOLS:
            with self.subTest(tool=name), no_network():
                out = self.invoke(name, "15min")
            self.assertEqual(self.client.seen, ["15min", "1h"])
            self.assert_fallback_note(out, reason_fragment="20010")

    def test_native_15min_has_no_fallback_annotation(self):
        self.client = FakeClient(allowed=["1h", "15min"])
        for name in self.TOOLS:
            with self.subTest(tool=name), no_network():
                out = self.invoke(name, "15min")
            self.assertEqual(self.client.seen, ["15min"])
            self.assertTrue(out["ok"], out.get("error"))
            self.assertNotIn("resample", out["data"])
            self.assertNotIn("data_gaps", out["data"])
            self.assertEqual(out["api"]["rows"], 96)

    def test_invalid_t_res_fail_fast(self):
        self.client = FakeClient(allowed=["1h", "15min"])
        for name in self.TOOLS:
            with self.subTest(tool=name), no_network():
                out = self.invoke(name, "3h")
            self.assertFalse(out["ok"])
            self.assertIn("t_res", out["error"])
            self.assertEqual(self.client.seen, [])  # 不发任何取数请求

    def test_default_1h_path_has_no_annotation(self):
        for name in self.TOOLS:
            with self.subTest(tool=name), no_network():
                out = self.invoke(name)
            self.assertEqual(self.client.seen, ["1h"])
            self.assertTrue(out["ok"], out.get("error"))
            self.assertNotIn("resample", out["data"])
            self.assertNotIn("data_gaps", out["data"])
            self.assertEqual(out["api"]["rows"], 24)

    def test_fallback_energy_within_sanity_band(self):
        """回退路径零 15min 请求 + 标注齐全；跨分辨率数值不再要求精确相等。

        用户拍板（2026-12-05）：各分辨率独立计算，接受细微差别。实测风电电量
        Δ-0.175 MWh、光伏 Δ-0.22 MWh、mean_mw 0.655→0.648（约 1.1%），故取
        rel_tol=0.05 做量级 sanity，不是守恒承诺。
        """
        with no_network():
            base_power = self.invoke("theoretical_power")
            fallback_power = self.invoke("theoretical_power", "15min")
            base_daily = self.invoke("daily_summary")
            fallback_daily = self.invoke("daily_summary", "15min")
        self.assert_fallback_note(fallback_power, reason_fragment="能力申报")
        self.assert_fallback_note(fallback_daily, reason_fragment="能力申报")
        self.assertTrue(
            math.isclose(
                fallback_power["data"]["summary"]["mean_mw"],
                base_power["data"]["summary"]["mean_mw"],
                rel_tol=0.05,
                abs_tol=1e-9,
            )
        )
        for key in ("wind", "pv"):
            self.assertTrue(
                math.isclose(
                    fallback_daily["data"]["totals"][key]["energy_mwh"],
                    base_daily["data"]["totals"][key]["energy_mwh"],
                    rel_tol=0.05,
                    abs_tol=0.05,
                ),
                f"{key}: 1h 与回退 15min 电量超 sanity 带",
            )
        self.assertEqual(fallback_daily["data"]["totals"]["hours"], 24)

    def test_pv_fallback_energy_within_sanity_band(self):
        """光伏回退：电量差 Δ-0.22 MWh、日出边界 daylight 11.0→11.75h 均为
        线性重建的真实行为变化（用户拍板接受），不再断言与 1h 精确相等。"""
        self.client.seen.clear()
        with no_network():
            base = srv.theoretical_power(LOC, hours=24, kind="pv")
            fallback = srv.theoretical_power(LOC, hours=24, kind="pv", t_res="15min")
        self.assertTrue(fallback["ok"], fallback.get("error"))
        self.assert_fallback_note(fallback, reason_fragment="能力申报")
        self.assertTrue(
            math.isclose(
                fallback["data"]["summary"]["energy_mwh"],
                base["data"]["summary"]["energy_mwh"],
                rel_tol=0.05,
                abs_tol=0.05,
            )
        )
        self.assertGreaterEqual(
            fallback["data"]["summary"]["daylight_hours"],
            base["data"]["summary"]["daylight_hours"],
        )
        self.assertLessEqual(
            fallback["data"]["summary"]["daylight_hours"],
            base["data"]["summary"]["daylight_hours"] + 1.0,
        )


if __name__ == "__main__":
    unittest.main()
