"""get_history 工具层 time_start/time_end 暴露与透传测试（零联网、零真实额度）。

沿用 tests/test_tools_080.py 的 fake client / fake transport + socket 打桩模式：
凭据注入假值，不读 .tjweather-rc；请求只进内存，不发任何网络包。
"""

from __future__ import annotations

import copy
import inspect
import json
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from tianji_power_mcp import history, server as srv
from tianji_power_mcp.client import TianjiClient
from tianji_power_mcp.config import Settings
from tianji_power_mcp.window import CST, iso

FIXTURES = Path(__file__).parent / "fixtures"
LOC = "112.55,37.87"
NOW = datetime(2026, 12, 4, 12, 0, tzinfo=CST)
SETTINGS = Settings(api_key="fake-key", subscription_id="fake-sub", max_calls=100, disk_cache=True)


def no_network():
    return patch("socket.socket", side_effect=AssertionError("零联网约束被触发"))


class GetHistoryParamsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tj-history-params-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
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
            payload = copy.deepcopy(
                json.loads((FIXTURES / "history_response_primary.json").read_text(encoding="utf-8"))
            )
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

    def _call(self, **kwargs):
        opts = dict(
            init_hours=[8],
            fields=list(history.PRIMARY_FIELDS),
        )
        opts.update(kwargs)
        with no_network():
            return srv.get_history(LOC, "2026-12-01", "2026-12-01", **opts)

    def test_signature_exposes_optional_time_window_last(self):
        params = inspect.signature(srv.get_history).parameters
        self.assertEqual(
            list(params)[-2:], ["time_start", "time_end"]
        )
        self.assertEqual(params["time_start"].default, "")
        self.assertEqual(params["time_end"].default, "")
        self.assertEqual(params["time_start"].annotation, "str")
        self.assertEqual(params["time_end"].annotation, "str")

    def test_empty_defaults_keep_request_shape_unchanged(self):
        out = self._call()
        self.assertTrue(out["ok"], out.get("error"))
        self.assertEqual(len(self.calls), 1)
        params = self.calls[0]["params"]
        self.assertNotIn("timeStart", params)
        self.assertNotIn("timeEnd", params)
        self.assertEqual(self.calls[0]["path"], "/history/point")
        self.assertEqual(out["data"]["time_start"], "")
        self.assertEqual(out["data"]["time_end"], "")

    def test_nonempty_window_passes_through_verbatim(self):
        out = self._call(time_start="202612040000", time_end="202612040600")
        self.assertTrue(out["ok"], out.get("error"))
        params = self.calls[0]["params"]
        self.assertEqual(params["timeStart"], "202612040000")
        self.assertEqual(params["timeEnd"], "202612040600")
        self.assertEqual(out["data"]["time_start"], "202612040000")
        self.assertEqual(out["data"]["time_end"], "202612040600")
        # 既有输出契约零变化
        self.assertEqual(out["api"]["mode"], "history_by_link")
        self.assertEqual(out["api"]["links"], 1)
        self.assertIn("按链接调用次数计费", out["source"])

    def test_cache_key_separates_time_windows_and_reuses_same_one(self):
        first = self._call(time_start="202612040000", time_end="202612040600")
        self.assertTrue(first["ok"], first.get("error"))
        self.assertEqual(len(self.calls), 1)
        second = self._call(time_start="202612050000", time_end="202612050600")
        self.assertTrue(second["ok"], second.get("error"))
        self.assertEqual(len(self.calls), 2, "不同 timeStart/timeEnd 必须另占缓存条目")
        again = self._call(time_start="202612040000", time_end="202612040600")
        self.assertTrue(again["ok"], again.get("error"))
        self.assertEqual(len(self.calls), 2, "同参数二次调用应命中缓存、零请求")
        self.assertTrue(again["data"]["quota_usage"]["cache_hit"])

    def test_other_behaviour_unchanged(self):
        bad = self._call(fields=["ws50m"])
        self.assertFalse(bad["ok"])
        self.assertIn("ws50m", bad["error"])
        self.assertEqual(self.calls, [], "前置拒绝路径不得发请求")
        limited = self._call(limit=2)
        self.assertTrue(limited["ok"], limited.get("error"))
        self.assertEqual(len(limited["data"]["rows"]), 2)
        count = len(self.calls)
        with no_network():
            bad_date = srv.get_history(LOC, "2026/12/01", "2026-12-01")
        self.assertFalse(bad_date["ok"])
        self.assertIn("日期", bad_date["error"])
        self.assertEqual(len(self.calls), count, "前置拒绝路径不得新增请求")

    def test_cache_key_function_includes_time_window(self):
        base = history.history_cache_key(
            "hist_sub_id", LOC, "1h", "2026120108", 1, 0, init_hours=[8]
        )
        windowed = history.history_cache_key(
            "hist_sub_id", LOC, "1h", "2026120108", 1, 0, "202612040000", "202612040600", [8]
        )
        self.assertNotEqual(base, windowed)
        self.assertEqual(
            history.history_cache_key(
                "hist_sub_id", LOC, "1h", "2026120108", 1, 0, "202612040000", "202612040600", [8]
            ),
            windowed,
        )

    def test_invalid_format_rejected_without_any_request(self):
        for bad in ("20261204000", "2026120400000", "20261204000x", "2026-12-04 00:00"):
            with self.subTest(bad=bad), no_network():
                out = self._call(time_start=bad)
            self.assertFalse(out["ok"], out)
            self.assertEqual(out["error_type"], "TianjiError")
            self.assertIn("12 位 yyyyMMddHHmm", out["error"])
            self.assertIn("202612040000", out["error"])
            self.assertEqual(self.calls, [], "格式校验失败不得发任何请求")
        # time_end 单独非法同样在本地拦截
        with no_network():
            out = self._call(time_end="bad")
        self.assertFalse(out["ok"], out)
        self.assertEqual(self.calls, [])

    def test_nonexistent_calendar_time_rejected_without_any_request(self):
        for bad in ("202613040000", "202612042560", "202612003000", "202602300000"):
            with self.subTest(bad=bad), no_network():
                out = self._call(time_start=bad)
            self.assertFalse(out["ok"], out)
            self.assertIn("12 位 yyyyMMddHHmm", out["error"])
            self.assertIn("日期时间不存在", out["error"])
            self.assertEqual(self.calls, [], "日历非法不得发任何请求")
        with no_network():
            out = self._call(time_end="202612042560")
        self.assertFalse(out["ok"], out)
        self.assertEqual(self.calls, [])

    def test_start_after_end_rejected_without_any_request(self):
        with no_network():
            out = self._call(time_start="202612040600", time_end="202612040000")
        self.assertFalse(out["ok"], out)
        self.assertIn("time_end 不得早于 time_start", out["error"])
        self.assertEqual(self.calls, [], "区间倒置不得发任何请求")
        # 闭区间含两端：相等值允许，且逐字透传
        same = self._call(time_start="202612040000", time_end="202612040000")
        self.assertTrue(same["ok"], same.get("error"))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]["params"]["timeStart"], "202612040000")
        self.assertEqual(self.calls[0]["params"]["timeEnd"], "202612040000")

    def test_empty_and_single_sided_windows_keep_request_shape(self):
        out = self._call(time_start="", time_end="")
        self.assertTrue(out["ok"], out.get("error"))
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn("timeStart", self.calls[0]["params"])
        self.assertNotIn("timeEnd", self.calls[0]["params"])
        out = self._call(time_start="202612040000")
        self.assertTrue(out["ok"], out.get("error"))
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[1]["params"]["timeStart"], "202612040000")
        self.assertNotIn("timeEnd", self.calls[1]["params"])
        out = self._call(time_end="202612040600")
        self.assertTrue(out["ok"], out.get("error"))
        self.assertEqual(len(self.calls), 3)
        self.assertNotIn("timeStart", self.calls[2]["params"])
        self.assertEqual(self.calls[2]["params"]["timeEnd"], "202612040600")

    def test_description_and_docstring_reflect_measured_format(self):
        doc = srv.get_history.__doc__ or ""
        self.assertIn("yyyyMMddHHmm", doc)
        self.assertIn("闭区间", doc)
        self.assertNotIn("待联调确认", doc)
        self.assertIn("先向用户提问确认", doc)
        self.assertIn("不得自行推断", doc)
        tool = srv.server._tool_manager.get_tool("get_history")
        self.assertIn("12 位 yyyyMMddHHmm", tool.description)
        self.assertIn("闭区间含两端", tool.description)
        self.assertIn("非法值本地拒绝、不发请求", tool.description)
        self.assertNotIn("待联调确认", tool.description)
        # 2026-12-05 口径：不确定口语时间先问用户、取数前先说明预计消耗
        self.assertIn("先向用户提问确认", tool.description)
        self.assertIn("不得自行推断", tool.description)
        self.assertIn("预计消耗", tool.description)


if __name__ == "__main__":
    unittest.main()
