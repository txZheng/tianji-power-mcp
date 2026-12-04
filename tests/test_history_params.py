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
        out = self._call(time_start="TBD-start", time_end="TBD-end")
        self.assertTrue(out["ok"], out.get("error"))
        params = self.calls[0]["params"]
        self.assertEqual(params["timeStart"], "TBD-start")
        self.assertEqual(params["timeEnd"], "TBD-end")
        self.assertEqual(out["data"]["time_start"], "TBD-start")
        self.assertEqual(out["data"]["time_end"], "TBD-end")
        # 既有输出契约零变化
        self.assertEqual(out["api"]["mode"], "history_by_link")
        self.assertEqual(out["api"]["links"], 1)
        self.assertIn("按链接调用次数计费", out["source"])

    def test_cache_key_separates_time_windows_and_reuses_same_one(self):
        first = self._call(time_start="TBD-a", time_end="TBD-b")
        self.assertTrue(first["ok"], first.get("error"))
        self.assertEqual(len(self.calls), 1)
        second = self._call(time_start="TBD-c", time_end="TBD-d")
        self.assertTrue(second["ok"], second.get("error"))
        self.assertEqual(len(self.calls), 2, "不同 timeStart/timeEnd 必须另占缓存条目")
        again = self._call(time_start="TBD-a", time_end="TBD-b")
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
            "hist_sub_id", LOC, "1h", "2026120108", 1, 0, "TBD-a", "TBD-b", [8]
        )
        self.assertNotEqual(base, windowed)
        self.assertEqual(
            history.history_cache_key(
                "hist_sub_id", LOC, "1h", "2026120108", 1, 0, "TBD-a", "TBD-b", [8]
            ),
            windowed,
        )


if __name__ == "__main__":
    unittest.main()
