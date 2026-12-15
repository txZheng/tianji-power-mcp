"""0.8.0 三工具接线离线测试：全程 fake client / fake transport + socket 打桩，零真实请求。

参照 tests/test_history.py（transport 注入）、tests/test_backtest.py（socket 打桩）、
tests/test_snapshot.py（临时快照目录）的既有模式。凭据一律 fake，不读 .tjweather-rc。
"""

from __future__ import annotations

import copy
import inspect
import json
import math
import shutil
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from tianji_power_mcp import derive, history, revision, server as srv, trading
from tianji_power_mcp.client import (
    Coverage,
    ResolutionDenied,
    Series,
    TianjiClient,
)
from tianji_power_mcp.config import Settings
from tianji_power_mcp.window import CST, expected_run_init, iso

FIXTURES = Path(__file__).parent / "fixtures"
LOC = "112.55,37.87"
LOC_GROUP = "112.5500_37.8700"
RULEBOOK = FIXTURES / "rulebook_shanxi_fixture.json"
NOW = datetime(2026, 12, 4, 12, 0, tzinfo=CST)
SETTINGS = Settings(api_key="fake-key", subscription_id="fake-sub", max_calls=100, disk_cache=True)


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def no_network():
    return patch("socket.socket", side_effect=AssertionError("零联网约束被触发"))


class TempMixin:
    def _tmp(self, prefix: str) -> Path:
        path = Path(tempfile.mkdtemp(prefix=prefix))
        self.addCleanup(shutil.rmtree, path, ignore_errors=True)
        return path


# ---------------- forecast_revision ----------------


class ForecastRevisionToolTest(TempMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = self._tmp("tj-tools080-revision-")
        self.client = TianjiClient(
            SETTINGS,
            denied_store=self.tmp / "denied.json",
            usage_store=self.tmp / "usage.jsonl",
            cache_store=self.tmp / "cache",
            snapshot_store=self.tmp / "snapshots",
            now_fn=lambda: NOW,
        )
        self.group = self.tmp / "snapshots" / f"{LOC_GROUP}_1h"
        self.group.mkdir(parents=True, exist_ok=True)
        original = srv._client
        srv._client = lambda: self.client
        self.addCleanup(setattr, srv, "_client", original)

    def write_snapshot(self, payload: dict):
        data = dict(payload)
        data["saved_at"] = time.time()  # load_snapshot 校验 24h 有效期
        (self.group / f"{data['run_time_init']}.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )

    def test_two_snapshots_delta_and_envelope(self):
        latest, previous = load("forecast_revision_latest.json"), load("forecast_revision_prev.json")
        self.write_snapshot(latest)
        self.write_snapshot(previous)
        with no_network():
            out = srv.forecast_revision(LOC, hours=24)
        self.assertTrue(out["ok"], out.get("error"))
        data = out["data"]
        expected = revision.compute_revision(copy.deepcopy(latest), copy.deepcopy(previous))
        self.assertEqual(
            set(data),
            {
                "latest_run_init", "previous_run_init", "d_ws100m", "d_ssrd",
                "d_energy_mwh", "ramp_shift_minutes", "signal", "data_gaps", "disclaimer",
            },
        )
        self.assertEqual(data["latest_run_init"], latest["run_time_init"])
        self.assertEqual(data["previous_run_init"], previous["run_time_init"])
        self.assertEqual(data["signal"], expected["signal"])
        self.assertTrue(math.isclose(data["d_energy_mwh"]["wind"], expected["d_energy_mwh"]["wind"]))
        self.assertEqual(data["data_gaps"], [])
        self.assertEqual(out["api"]["mode"], "local_snapshot")
        self.assertEqual(out["api"]["calls_used"], 0)
        self.assertEqual(out["snapshot_source"], "local_snapshot")
        self.assertEqual(self.client.calls, 0)

    def test_missing_previous_is_a_gap_not_a_fetch(self):
        self.write_snapshot(load("forecast_revision_latest.json"))
        with no_network():
            out = srv.forecast_revision(LOC)
        self.assertTrue(out["ok"], out.get("error"))
        data = out["data"]
        self.assertIsNone(data["signal"])
        self.assertIsNone(data["d_ws100m"]["mean_delta"])
        self.assertIsNone(data["d_energy_mwh"]["wind"])
        self.assertTrue(any("上一期快照缺失" in gap for gap in data["data_gaps"]))
        self.assertTrue(any("只有一期" in gap for gap in data["data_gaps"]))
        self.assertEqual(out["data_gaps"], data["data_gaps"])
        self.assertEqual(self.client.calls, 0)

    def test_no_snapshot_reports_gap(self):
        with no_network():
            out = srv.forecast_revision(LOC)
        self.assertTrue(out["ok"])
        self.assertTrue(any("无可用快照" in gap for gap in out["data"]["data_gaps"]))
        self.assertIsNone(out["data"]["signal"])
        self.assertEqual(self.client.calls, 0)

    def test_hours_crops_both_snapshots_to_same_length(self):
        self.write_snapshot(load("forecast_revision_latest.json"))
        self.write_snapshot(load("forecast_revision_prev.json"))
        seen: dict[str, tuple[int, int]] = {}
        real_compute = srv.revision.compute_revision

        def capture(latest, previous, capacity_mw=5.0):
            seen["rows"] = (len(latest["rows"]), len(previous["rows"]))
            return real_compute(latest, previous, capacity_mw=capacity_mw)

        with patch.object(srv.revision, "compute_revision", side_effect=capture), no_network():
            out = srv.forecast_revision(LOC, hours=6)
        self.assertTrue(out["ok"])
        self.assertEqual(seen["rows"], (6, 6))
        self.assertEqual(self.client.calls, 0)


# ---------------- trading_snapshot ----------------


class FakeForecastClient:
    """按 t_res 返回 1h / 15min fixture；可模拟已知授权、未知能力与 20010 运行时拒权。"""

    def __init__(self, rows_15min: list[dict], *, allowed=None, deny=False):
        self.rows_15min = rows_15min
        self.rows_1h = rows_15min[::4]
        self.allowed = allowed
        self.deny = deny
        self.seen: list[str] = []
        self.calls = 0

    def capability(self):
        # allowed=None 模拟「能力未知」：字段缺失，触发 20010 运行时回退分支
        if self.allowed is None:
            return {"limits": {}}
        return {"limits": {"t_res_allowed": list(self.allowed)}}

    def series_for_window(self, location, window, t_res="1h"):
        self.seen.append(t_res)
        if self.deny and t_res == "15min":
            raise ResolutionDenied("时间分辨率未授权（20010）：15min")
        rows = copy.deepcopy(self.rows_15min if t_res == "15min" else self.rows_1h)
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


class TradingSnapshotToolTest(unittest.TestCase):
    def setUp(self):
        self.rows = load("trading_snapshot_15min.json")["rows"]
        self.client = FakeForecastClient(self.rows, allowed=["1h"])
        originals = (srv._client, srv.RULEBOOK_PATH, srv.RULEBOOK_TODAY)
        srv._client = lambda: self.client
        srv.RULEBOOK_PATH = str(RULEBOOK)
        srv.RULEBOOK_TODAY = "2026-12-05"
        self.addCleanup(
            lambda: setattr(srv, "_client", originals[0])
            or setattr(srv, "RULEBOOK_PATH", originals[1])
            or setattr(srv, "RULEBOOK_TODAY", originals[2])
        )

    def test_default_1h_full_envelope_and_resample_annotation(self):
        with no_network():
            out = srv.trading_snapshot(LOC)
        self.assertTrue(out["ok"], out.get("error"))
        self.assertEqual(self.client.seen, ["1h"])
        data = out["data"]
        self.assertEqual(len(data["segments"]), 5)
        self.assertEqual(set(data["flags"]), {"negative_price_windows", "deep_valley_windows", "evening_peak_ramp"})
        self.assertEqual(data["load_index"]["points"], 96)
        self.assertEqual(data["load_index"]["step_hours"], 0.25)
        self.assertEqual(data["load_index"]["hdd_base_c"], 18.0)
        self.assertEqual(data["load_index"]["cdd_base_c"], 26.0)
        self.assertTrue(data["load_index"]["placeholder"])
        # 用户拍板（2026-12-05）：各分辨率独立计算，不要求跨分辨率守恒——
        # 默认 1h 行线性重建后总量实测 46.422457837301586 MWh（原生 15min 口径为
        # 52.175，差 -11.0%）。此处改锁新实测值（rel_tol=1e-9 仅容跨版本浮点尾差），
        # 不再与原生 15min 的 52.175 对照；原生口径仍由 trading 金样本锁定。
        self.assertTrue(
            math.isclose(data["total"]["energy_mwh"], 46.422457837301586, rel_tol=1e-9)
        )
        self.assertEqual(data["resample"]["source"], derive.RESAMPLE_SOURCE)
        self.assertEqual(data["resample"]["interpolation"], derive.RESAMPLE_METHOD)
        self.assertIn(derive.RESAMPLE_DATA_GAP, data["data_gaps"])
        self.assertEqual(out["data_gaps"], data["data_gaps"])
        self.assertEqual(out["rulebook_gaps"], data["rulebook_gaps"])
        self.assertIn("占位规则，不可用于正式申报", out["disclaimer"])

    def test_15min_known_unauthorized_sends_no_15min_request(self):
        with no_network():
            out = srv.trading_snapshot(LOC, t_res="15min")
        self.assertEqual(self.client.seen, ["1h"])  # 零 15min 请求
        self.assertTrue(out["ok"], out.get("error"))
        self.assertEqual(out["data"]["window"]["points"], 96)
        note = out["resample"]
        self.assertEqual(note["source"], derive.RESAMPLE_SOURCE)
        self.assertEqual(note["interpolation"], derive.RESAMPLE_METHOD)
        self.assertEqual(note["method"], derive.RESAMPLE_METHOD)
        self.assertIn("能力申报", note["reason"])
        self.assertIn(derive.RESAMPLE_DATA_GAP, out["data"]["data_gaps"])
        # 同上：1h 线性重建口径改锁新实测值，不与原生 15min 的 52.175 对照
        # （用户拍板：各分辨率独立计算，不要求守恒，接受细微差别）。
        self.assertTrue(
            math.isclose(out["data"]["total"]["energy_mwh"], 46.422457837301586, rel_tol=1e-9)
        )

    def test_15min_runtime_20010_falls_back(self):
        self.client = FakeForecastClient(self.rows, allowed=None, deny=True)  # 能力未知
        with no_network():
            out = srv.trading_snapshot(LOC, t_res="15min")
        self.assertEqual(self.client.seen, ["15min", "1h"])
        self.assertTrue(out["ok"], out.get("error"))
        self.assertIn("20010", out["resample"]["reason"])
        self.assertIn(derive.RESAMPLE_DATA_GAP, out["data"]["data_gaps"])
        self.assertEqual(out["data"]["window"]["points"], 96)

    def test_rulebook_version_mismatch_rejected(self):
        with no_network():
            out = srv.trading_snapshot(LOC, rulebook_version="shanxi-v0")
        self.assertFalse(out["ok"])
        self.assertIn("历史版本", out["error"])
        self.assertEqual(self.client.seen, [])

    def test_unknown_t_res_fail_fast_before_fetch(self):
        with no_network():
            out = srv.trading_snapshot(LOC, t_res="3h")
        self.assertFalse(out["ok"])
        self.assertIn("t_res", out["error"])
        self.assertEqual(self.client.seen, [])


class TradingSnapshotCacheTest(TempMixin, unittest.TestCase):
    """复用真实 client 缓存路径：第二次同坐标同分辨率调用零新请求。"""

    def setUp(self):
        self.tmp = self._tmp("tj-tools080-cache-")
        self.client = TianjiClient(
            SETTINGS,
            denied_store=self.tmp / "denied.json",
            usage_store=self.tmp / "usage.jsonl",
            cache_store=self.tmp / "cache",
            snapshot_store=self.tmp / "snapshots",
            now_fn=lambda: NOW,
        )
        self.requests: list[dict] = []
        anchor = expected_run_init(NOW, self.client.settings.run_lag_hours)

        def responder(params, path=""):
            self.requests.append(dict(params))
            days = int(params["fcst_days"])
            rows = [
                {
                    "time": iso(anchor + timedelta(hours=i + 1)),
                    "ws10m": 5.0, "ws100m": 7.0, "ssrd": 300.0, "t2m": 20.0,
                }
                for i in range(days * 24)
            ]
            return {
                "code": 200,
                "data": {
                    "time_init": iso(anchor),
                    "units": {"ws10m": "m/s", "ws100m": "m/s", "ssrd": "W/m2", "t2m": "C"},
                    "data": rows,
                },
            }

        self.client._request = responder
        original = srv._client
        srv._client = lambda: self.client
        self.addCleanup(setattr, srv, "_client", original)
        self.rb_path, self.rb_today = srv.RULEBOOK_PATH, srv.RULEBOOK_TODAY
        srv.RULEBOOK_PATH, srv.RULEBOOK_TODAY = str(RULEBOOK), "2026-12-05"
        self.addCleanup(setattr, srv, "RULEBOOK_PATH", self.rb_path)
        self.addCleanup(setattr, srv, "RULEBOOK_TODAY", self.rb_today)
        # 墙钟时间炸弹：server._window_for 调 parse_period 时不传 now，"明天"会按真实
        # 今天解析（例如 2026-12-15 解析到 12-16），而 client/fixture 已固定在 NOW。
        # 这里把时段解析同样钉在 NOW，"明天"恒为 2026-12-05，断言语义不变。
        real_parse_period = srv.parse_period
        srv.parse_period = lambda text, now=None: real_parse_period(text, now=NOW)
        self.addCleanup(setattr, srv, "parse_period", real_parse_period)

    def test_second_call_hits_cache_with_zero_new_requests(self):
        with no_network():
            first = srv.trading_snapshot(LOC, period="明天")
            self.assertEqual(len(self.requests), 1)
            second = srv.trading_snapshot(LOC, period="明天")
        self.assertTrue(first["ok"], first.get("error"))
        self.assertTrue(second["ok"], second.get("error"))
        self.assertEqual(len(self.requests), 1)
        self.assertTrue(second["api"]["cache_hit"])
        self.assertEqual(second["data"]["content_hash"], first["data"]["content_hash"])


# ---------------- render_report 15min 回退交接守护 ----------------


class RenderReportFallbackTest(unittest.TestCase):
    """0.8.0 交接：重采样后的 15min rows 必须与 t_res='15min' 一起进 render_profile。"""

    def setUp(self):
        rows = load("trading_snapshot_15min.json")["rows"]
        self.client = FakeForecastClient(rows, allowed=["1h"])
        original = srv._client
        srv._client = lambda: self.client
        self.addCleanup(setattr, srv, "_client", original)

    def test_fallback_resampled_rows_and_t_res_reach_profile(self):
        captured: dict[str, object] = {}
        real_render = srv.render.render_profile

        def spy(series, window, location, profile, **params):
            captured["rows"] = len(series.rows)
            captured["t_res"] = params.get("t_res")
            return real_render(series, window, location, profile, **params)

        with patch.object(srv.render, "render_profile", side_effect=spy), no_network():
            out = srv.render_report(LOC, period="明天", t_res="15min")
        self.assertEqual(self.client.seen, ["1h"])  # 零 15min 请求
        self.assertTrue(out["ok"], out.get("error"))
        self.assertEqual(captured["rows"], 96)
        self.assertEqual(captured["t_res"], "15min")
        payload = out["data"]["payload"]
        self.assertEqual(payload["t_res"], "15min")
        self.assertEqual(payload["step_hours"], 0.25)
        self.assertIn(derive.RESAMPLE_DATA_GAP, payload["data_gaps"])
        self.assertEqual(out["resample"]["source"], derive.RESAMPLE_SOURCE)


# ---------------- get_history ----------------


class GetHistoryToolTest(TempMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = self._tmp("tj-tools080-history-")
        self.client = TianjiClient(
            SETTINGS,
            denied_store=self.tmp / "denied.json",
            usage_store=self.tmp / "usage.jsonl",
            cache_store=self.tmp / "cache",
            snapshot_store=self.tmp / "snapshots",
            now_fn=lambda: NOW,
        )
        self.calls: list[dict] = []

        def responder(params, path=""):
            self.calls.append({"params": dict(params), "path": path})
            payload = copy.deepcopy(load("history_response_primary.json"))
            anchor = datetime.strptime(params["baseTime"], "%Y%m%d%H").replace(tzinfo=CST)
            for index, row in enumerate(payload["data"]["data"]):
                row["time"] = iso(anchor + timedelta(hours=index + 1))
            payload["data"]["time_init"] = iso(anchor)
            return payload

        self.client._request = responder
        cred = patch.object(srv.history, "_credentials_for", return_value=("fake-key", "fake-sub"))
        cred.start()
        self.addCleanup(cred.stop)
        original = srv._client
        srv._client = lambda: self.client
        self.addCleanup(setattr, srv, "_client", original)

    def test_date_grid_quota_usage_and_limit(self):
        with no_network():
            out = srv.get_history(
                LOC, "2026-12-01", "2026-12-02",
                init_hours=[8], fields=list(history.PRIMARY_FIELDS), limit=2,
            )
        self.assertTrue(out["ok"], out.get("error"))
        self.assertEqual(out["base_time"], "2026120108")
        self.assertEqual(out["requested_days"], 2)
        self.assertEqual([c["params"]["baseTime"] for c in self.calls], ["2026120108", "2026120208"])
        self.assertTrue(all(c["path"] == "/history/point" for c in self.calls))
        data = out["data"]
        self.assertEqual(len(data["rows"]), 2)
        self.assertEqual(data["quota_usage"]["links"], 2)
        self.assertEqual(data["quota_usage"]["actual_calls"], 2)
        self.assertEqual(data["quota_usage"]["subscription"], "hist_sub_id")
        self.assertIn("coverage", data)
        self.assertEqual(out["api"]["mode"], "history_by_link")
        self.assertEqual(out["api"]["links"], 2)
        self.assertIn("按链接调用次数计费", out["source"])
        self.assertIn("按次授权", out["disclaimer"])

    def test_second_call_cache_hit_zero_new_requests(self):
        kwargs = dict(init_hours=[8], fields=list(history.PRIMARY_FIELDS))
        with no_network():
            srv.get_history(LOC, "2026-12-01", "2026-12-02", **kwargs)
            count = len(self.calls)
            out = srv.get_history(LOC, "2026-12-01", "2026-12-02", **kwargs)
        self.assertEqual(len(self.calls), count)
        self.assertTrue(out["data"]["quota_usage"]["cache_hit"])
        self.assertEqual(out["api"]["cache_hit"], True)

    def test_whitelist_denial_fails_fast_without_request(self):
        with no_network():
            out = srv.get_history(LOC, "2026-12-01", "2026-12-01", fields=["ws50m"])
        self.assertFalse(out["ok"])
        self.assertIn("ws50m", out["error"])
        self.assertEqual(self.calls, [])

    def test_t_res_other_than_1h_hard_error_without_request(self):
        with no_network():
            out = srv.get_history(LOC, "2026-12-01", "2026-12-01", t_res="15min")
        self.assertFalse(out["ok"])
        self.assertIn("1h", out["error"])
        self.assertEqual(self.calls, [])

    def test_bad_date_friendly_error(self):
        with no_network():
            out = srv.get_history(LOC, "2026/12/01", "2026-12-02")
        self.assertFalse(out["ok"])
        self.assertIn("日期", out["error"])
        self.assertEqual(self.calls, [])


# ---------------- 既有工具守护 ----------------


class ExistingToolGuardTest(unittest.TestCase):
    def test_daily_summary_signature_unchanged(self):
        self.assertEqual(
            list(inspect.signature(srv.daily_summary).parameters),
            [
                "location", "period", "hours", "kind", "hub_height", "cut_in", "rated",
                "cut_out", "capacity_mw", "curve", "pr", "tilt_gain", "t_res",
            ],
        )

    def test_new_tools_exist_with_documented_signatures(self):
        self.assertEqual(
            list(inspect.signature(srv.forecast_revision).parameters),
            ["location", "hours", "t_res", "capacity_mw"],
        )
        self.assertEqual(inspect.signature(srv.forecast_revision).parameters["t_res"].default, "1h")
        self.assertEqual(
            list(inspect.signature(srv.trading_snapshot).parameters),
            [
                "location", "period", "t_res", "capacity_mw", "pr", "tilt_gain",
                "hub_height", "curve", "rulebook_version", "hdd_base_c", "cdd_base_c",
            ],
        )
        self.assertEqual(inspect.signature(srv.trading_snapshot).parameters["t_res"].default, "1h")
        self.assertEqual(
            list(inspect.signature(srv.get_history).parameters),
            [
                "location", "start_date", "end_date", "init_hours", "t_res",
                "fields", "limit", "subscription", "time_start", "time_end",
            ],
        )

    def test_forecast_revision_description_locks_gap_behavior(self):
        tool = srv.server._tool_manager.get_tool("forecast_revision")
        self.assertIn("零额度", tool.description)
        self.assertIn("data_gaps", tool.description)
        self.assertIn("原样转述", tool.description)
        self.assertIn("禁止自行计算", tool.description)

    def test_get_rulebook_signature_and_compare_description(self):
        self.assertEqual(
            list(inspect.signature(srv.get_rulebook).parameters),
            ["market", "compare_with"],
        )
        self.assertEqual(inspect.signature(srv.get_rulebook).parameters["market"].default, "shanxi")
        self.assertEqual(inspect.signature(srv.get_rulebook).parameters["compare_with"].default, "")
        tool = srv.server._tool_manager.get_tool("get_rulebook")
        for token in ("占位规则", "零额度", "compare_with"):
            self.assertIn(token, tool.description)


if __name__ == "__main__":
    unittest.main()
