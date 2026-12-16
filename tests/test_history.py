"""历史取数数据层离线测试（设计 3.5 离线测试清单；全程伪造传输、零联网、零真实额度）。"""

from __future__ import annotations

import copy
import io
import json
import shutil
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from tianji_power_mcp import history
from tianji_power_mcp.client import (
    ApiNotEnabled,
    AuthError,
    FetchLimitExceeded,
    FieldDenied,
    QuotaExhausted,
    RegionDenied,
    ResolutionDenied,
    TianjiClient,
    TianjiError,
)
from tianji_power_mcp.config import Settings
from tianji_power_mcp.window import CST, iso

FIXTURES = Path(__file__).parent / "fixtures"
LOC = "112.55,37.87"
BASE = "2026120108"
# 假凭据：占位串，不是任何真实 key / subscriptionId
CREDS = {
    "api_key": "fake-key",
    "hist_sub_id": "fake-hist-sub",
    "hist_sub_id2": "fake-hist-sub2",
}
SETTINGS = Settings(api_key="fake-key", subscription_id="fake-forecast-sub", max_calls=100)


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class FakeTransport:
    """替换 TianjiClient._request；禁止任何真实 HTTP。"""

    def __init__(self, responder):
        self.responder = responder
        self.calls: list[dict] = []

    def __call__(self, params, path=""):
        self.calls.append({"params": dict(params), "path": path})
        return self.responder(params, path)


class HistoryTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tianji-history-test-"))
        self.now = datetime(2026, 12, 4, 12, 0, tzinfo=CST)
        self.client = TianjiClient(
            SETTINGS,
            denied_store=self.tmp / "denied.json",
            usage_store=self.tmp / "usage.jsonl",
            cache_store=self.tmp / "cache",
            now_fn=lambda: self.now,
        )
        self.transport = FakeTransport(self.primary_response)
        self.client._request = self.transport  # type: ignore[method-assign]

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def primary_response(self, params, path=""):
        payload = copy.deepcopy(load("history_response_primary.json"))
        anchor = datetime.strptime(params["baseTime"], "%Y%m%d%H").replace(tzinfo=CST)
        for index, row in enumerate(payload["data"]["data"]):
            row["time"] = iso(anchor + timedelta(hours=index + 1))
        payload["data"]["time_init"] = iso(anchor)
        return payload

    def fetch(self, **kwargs):
        opts = dict(
            fields=list(history.PRIMARY_FIELDS),
            fcst_days=2,
            fcst_hours=8,
            t_res="1h",
            credentials=CREDS,
        )
        opts.update(kwargs)
        location = opts.pop("location", LOC)
        return self.client.series_for_history(location, opts.pop("base_time", BASE), **opts)

    def assert_zero_calls(self):
        self.assertEqual(self.transport.calls, [], "前置校验失败时不得发任何请求")


class ValidationTest(HistoryTestBase):
    def test_base_time_format_and_run_hours(self):
        for bad in ("20261201", "2026-12-01 08", "2026120125", "2026130108", "2026120109"):
            with self.subTest(bad=bad), self.assertRaises(TianjiError):
                self.fetch(base_time=bad)
        self.assert_zero_calls()

    def test_base_time_accepts_08_and_20(self):
        for good in ("2026120108", "2026120120"):
            with self.subTest(good=good):
                self.assertEqual(history.parse_base_time(good).strftime("%Y%m%d%H"), good)

    def test_tz_must_be_eight(self):
        for bad in (0, 7, "9"):
            with self.subTest(bad=bad), self.assertRaises(TianjiError):
                self.fetch(tz=bad)
        self.assert_zero_calls()

    def test_location_range_cn_only(self):
        for bad in ("72.0,37.87", "136.0,37.87", "112.55,3.0", "112.55,54.0"):
            with self.subTest(bad=bad), self.assertRaises(RegionDenied):
                self.fetch(location=bad)
        self.assert_zero_calls()
        self.assertEqual(history.validate_location_range(LOC), "112.5500,37.8700")

    def test_twenty_fields_per_request_limit(self):
        many = [f"ws{h}m" for h in range(30, 171, 5) if h != 50][:21]
        with self.assertRaises(TianjiError) as ctx:
            self.fetch(fields=many, fcst_days=1)
        self.assertIn("20", str(ctx.exception))
        self.assert_zero_calls()

    def test_t_res_other_than_1h_is_blocked_for_both_subscriptions(self):
        for subscription in ("auto", "hist_sub_id", "hist_sub_id2"):
            with self.subTest(subscription=subscription), self.assertRaises(ResolutionDenied):
                self.fetch(t_res="15min", subscription=subscription)
        self.assert_zero_calls()
        with self.assertRaises(TianjiError):
            self.fetch(t_res="3h")
        self.assert_zero_calls()

    def test_time_start_end_passed_through_without_format_assumption(self):
        self.fetch(time_start="TBD-start", time_end="TBD-end", fcst_days=1, init_hours=[8])
        params = self.transport.calls[0]["params"]
        self.assertEqual(params["timeStart"], "TBD-start")
        self.assertEqual(params["timeEnd"], "TBD-end")
        self.assertEqual(self.transport.calls[0]["path"], "/history/point")

    def test_empty_time_start_end_not_sent(self):
        self.fetch(fcst_days=1, init_hours=[8])
        params = self.transport.calls[0]["params"]
        self.assertNotIn("timeStart", params)
        self.assertNotIn("timeEnd", params)

    def test_early_time_end_passes_through_all_subscriptions(self):
        """旧 +16h 终点拒绝已移除：三种 subscription 入参都把早终点原样透传（零真实请求）。"""
        ends = {
            "auto": "202612040600",
            "hist_sub_id": "202612040700",
            "hist_sub_id2": "202612040800",
        }
        for subscription, end in ends.items():
            with self.subTest(subscription=subscription):
                self.fetch(
                    base_time="2026120320", fcst_days=1, init_hours=[20],
                    time_start="202612040000", time_end=end,
                    subscription=subscription,
                )
        self.assertEqual(
            [c["params"]["timeEnd"] for c in self.transport.calls],
            list(ends.values()),
        )

    def test_time_end_offset_boundary_no_longer_rejected(self):
        """20 时锚点：终点 +14h / +16h 都本地放行并逐字进入请求参数。"""
        for end in ("202612041000", "202612041200"):
            with self.subTest(end=end):
                self.fetch(
                    base_time="2026120320", fcst_days=1, init_hours=[20],
                    time_start="202612040600", time_end=end,
                )
        self.assertEqual(
            [c["params"]["timeEnd"] for c in self.transport.calls],
            ["202612041000", "202612041200"],
        )
        self.assertEqual(self.transport.calls[0]["params"]["subscriptionId"], "fake-hist-sub")

    def test_time_end_only_passes_through(self):
        """只传 time_end 时不再按锚点 +16h 本地拒绝；本地放行不等于服务端已实测接受。"""
        self.fetch(
            base_time="2026120320", fcst_days=1, init_hours=[20],
            time_start="", time_end="202612040000",
        )
        self.assertEqual(len(self.transport.calls), 1)
        params = self.transport.calls[0]["params"]
        self.assertEqual(params["timeEnd"], "202612040000")
        self.assertNotIn("timeStart", params)

    def test_eight_anchor_end_offsets_pass_through(self):
        """08 锚点：终点 +15h / +16h 均本地放行（+15h 与 2026-12-16 实测同型）。"""
        for end in ("202612132300", "202612140000"):
            with self.subTest(end=end):
                self.fetch(
                    base_time="2026121308", fcst_days=1, init_hours=[8],
                    time_start="202612132200", time_end=end,
                )
        self.assertEqual(
            [c["params"]["timeEnd"] for c in self.transport.calls],
            ["202612132300", "202612140000"],
        )

    def test_early_time_start_is_not_locally_rejected(self):
        """A/C/D 判别：start=+10h/+4h/+1h 只要 end≥+16h 即放行（无起点下界）。"""
        cases = (
            ("202612131800", "202612140100"),
            ("202612131200", "202612140100"),
            ("202612130900", "202612140200"),
        )
        for start, end in cases:
            with self.subTest(start=start):
                self.fetch(
                    base_time="2026121308", fcst_days=1, init_hours=[8],
                    time_start=start, time_end=end,
                )
        self.assertEqual(len(self.transport.calls), 3)
        self.assertEqual(
            [call["params"]["timeStart"] for call in self.transport.calls],
            ["202612131800", "202612131200", "202612130900"],
        )

    def test_time_start_only_is_not_locally_rejected(self):
        self.fetch(
            base_time="2026121308", fcst_days=1, init_hours=[8],
            time_start="202612130900",
        )
        params = self.transport.calls[0]["params"]
        self.assertEqual(params["timeStart"], "202612130900")
        self.assertNotIn("timeEnd", params)

    def test_safe_window_on_probe_anchor_still_passes_through(self):
        self.fetch(
            base_time="2026120308", fcst_days=1, init_hours=[8],
            time_start="202612040000", time_end="202612040600",
        )
        params = self.transport.calls[0]["params"]
        self.assertEqual(params["timeStart"], "202612040000")
        self.assertEqual(params["timeEnd"], "202612040600")

    def test_retest_case1_eight_anchor_plus15h_now_passes_through(self):
        """2026-12-16 实测第 1 条：08 锚点 +14h/+15h 旧拒绝窗，现本地放行并进入请求参数。"""
        self.fetch(
            base_time="2026121508", fcst_days=1, init_hours=[8],
            time_start="202612152200", time_end="202612152300",
            subscription="hist_sub_id",
        )
        self.assertEqual(len(self.transport.calls), 1)
        params = self.transport.calls[0]["params"]
        self.assertEqual(params["baseTime"], "2026121508")
        self.assertEqual(params["timeStart"], "202612152200")
        self.assertEqual(params["timeEnd"], "202612152300")
        self.assertEqual(params["subscriptionId"], "fake-hist-sub")

    def test_retest_case2_twenty_anchor_plus11h_now_passes_through(self):
        """2026-12-16 实测第 2 条：20 锚点 +10h/+11h（跨日、旧下界早 5h）本地放行。"""
        self.fetch(
            base_time="2026121520", fcst_days=1, init_hours=[20],
            time_start="202612160600", time_end="202612160700",
            subscription="hist_sub_id",
        )
        self.assertEqual(len(self.transport.calls), 1)
        params = self.transport.calls[0]["params"]
        self.assertEqual(params["baseTime"], "2026121520")
        self.assertEqual(params["timeStart"], "202612160600")
        self.assertEqual(params["timeEnd"], "202612160700")

    def test_multi_init_hours_no_longer_rejects_early_end(self):
        """旧的最晚锚点最小终点拒绝已移除：多锚点网格正常展开、timeEnd 原样透传。"""
        self.fetch(
            base_time="2026121308", fcst_days=1, init_hours=[8, 20],
            time_start="202612131800", time_end="202612140000",
        )
        self.assertEqual(len(self.transport.calls), 2)
        self.assertEqual(
            [c["params"]["baseTime"] for c in self.transport.calls],
            ["2026121308", "2026121320"],
        )
        self.assertTrue(
            all(c["params"]["timeEnd"] == "202612140000" for c in self.transport.calls)
        )


class WhitelistAndRoutingTest(HistoryTestBase):
    def test_primary_whitelist_is_nine_codes(self):
        self.assertEqual(len(history.PRIMARY_FIELDS), 9)
        self.assertEqual(
            set(history.PRIMARY_FIELDS),
            {"t2m", "rh2m", "psz", "tp", "ssrd", "ws10m", "ws100m", "wd100m", "wd10m"},
        )

    def test_ws50m_never_sent_by_either_subscription(self):
        self.assertNotIn("ws50m", history.PRIMARY_SET)
        self.assertNotIn("ws50m", history.FULL_SET)
        with self.assertRaises(FieldDenied):
            self.fetch(fields=["ws50m"], fcst_days=1)
        with self.assertRaises(FieldDenied):
            self.fetch(fields=["ws50m"], fcst_days=1, subscription="hist_sub_id2")
        self.assert_zero_calls()

    def test_primary_subscription_rejects_full_only_fields(self):
        with self.assertRaises(FieldDenied) as ctx:
            self.fetch(fields=["cldt"], fcst_days=1, subscription="hist_sub_id")
        self.assertIn("hist_sub_id", str(ctx.exception))
        self.assert_zero_calls()

    def test_unknown_field_rejected(self):
        with self.assertRaises(FieldDenied):
            self.fetch(fields=["no_such_field"], fcst_days=1)
        self.assert_zero_calls()

    def test_alias_resolution(self):
        series = self.fetch(fields=["temperature", "wind_speed_100m"], fcst_days=1, init_hours=[8])
        self.assertEqual(series.fields, ["t2m", "ws100m"])
        self.assertEqual(self.transport.calls[0]["params"]["fields"], "t2m,ws100m")

    def test_route_auto_three_branches(self):
        self.assertEqual(history.choose_subscription(list(history.PRIMARY_FIELDS), 20), "hist_sub_id")
        self.assertEqual(history.choose_subscription(["t2m"], 3), "hist_sub_id")
        self.assertEqual(history.choose_subscription(["t2m", "cldt"], 3), "hist_sub_id2")
        self.assertEqual(history.choose_subscription(["prei", "ws30m"], 10), "hist_sub_id2")

    def test_explicit_full_subscription_over_ten_days_rejected(self):
        with self.assertRaises(TianjiError) as ctx:
            self.fetch(fields=["cldt"], fcst_days=11, subscription="hist_sub_id2")
        self.assertIn("分块滚动回测", str(ctx.exception))
        self.assert_zero_calls()

    def test_auto_full_fields_over_ten_days_rejected(self):
        with self.assertRaises(TianjiError) as ctx:
            self.fetch(fields=["cldt"], fcst_days=11, subscription="auto")
        self.assertIn("分块滚动回测", str(ctx.exception))
        self.assert_zero_calls()

    def test_explicit_primary_with_full_field_rejected(self):
        with self.assertRaises(FieldDenied):
            self.fetch(fields=["dpt2m"], fcst_days=1, subscription="hist_sub_id")
        self.assert_zero_calls()


class ErrorMappingTest(HistoryTestBase):
    def setUp(self):
        super().setUp()
        # 本类测的是真实 _request 的错误码映射；用假 urlopen 顶住网络层。
        self.client._request = TianjiClient._request.__get__(self.client, TianjiClient)

    def _api(self, code: int, message: str = "fake error", data=None) -> dict:
        return {"code": code, "message": message, "data": data}

    def _call_request(self, payload: dict, path: str | None = None):
        body = json.dumps(payload).encode("utf-8")
        with patch("tianji_power_mcp.client.urllib.request.urlopen", return_value=io.BytesIO(body)):
            if path is None:
                return self.client._request({"key": "fake-key"})
            return self.client._request({"key": "fake-key"}, path=path)

    def test_default_path_unchanged_and_history_path_appended(self):
        with patch(
            "tianji_power_mcp.client.urllib.request.urlopen",
            side_effect=lambda *a, **k: io.BytesIO(b'{"code":200}'),
        ) as open_:
            self.client._request({"key": "fake-key"})
            self.assertTrue(open_.call_args[0][0].full_url.startswith("https://api.tjweather.com/v2?"))
            self.client._request({"key": "fake-key"}, path="/history/point")
            self.assertTrue(
                open_.call_args[0][0].full_url.startswith("https://api.tjweather.com/v2/history/point?")
            )

    def test_invalid_path_rejected(self):
        with self.assertRaises(TianjiError):
            self.client._request({"key": "fake-key"}, path="history/point?x=1")

    def test_error_codes_map_to_exception_types(self):
        cases = [
            (500, TianjiError), (10001, TianjiError),
            (10006, FetchLimitExceeded), (10005, QuotaExhausted),
            (10012, AuthError), (20001, AuthError),
            (20003, FieldDenied), (20009, FetchLimitExceeded),
            (20007, RegionDenied), (20008, RegionDenied), (20017, RegionDenied),
            (20014, ApiNotEnabled), (20010, ResolutionDenied),
        ]
        for code, expected in cases:
            with self.subTest(code=code), self.assertRaises(expected):
                self._call_request(self._api(code))

    def test_http_error_body_error_code_is_honored(self):
        body = json.dumps(self._api(20010, "时间分辨率未授权: 15min")).encode("utf-8")
        error = urllib.error.HTTPError("https://fake", 403, "Forbidden", {}, io.BytesIO(body))
        with patch("tianji_power_mcp.client.urllib.request.urlopen", side_effect=error):
            with self.assertRaises(ResolutionDenied):
                self.client._request({"key": "fake-key"}, path="/history/point")


class FetchAndMergeTest(HistoryTestBase):
    def test_links_equal_days_times_init_hours(self):
        series = self.fetch(fcst_days=2, init_hours=[8, 20])
        self.assertEqual(series.quota_usage["links"], 4)
        self.assertEqual(series.calls, 4)
        self.assertEqual(len(self.transport.calls), 4)
        self.assertEqual(
            [call["params"]["baseTime"] for call in self.transport.calls],
            ["2026120108", "2026120120", "2026120208", "2026120220"],
        )
        self.assertTrue(all(call["path"] == "/history/point" for call in self.transport.calls))
        self.assertEqual(len(series.rows), 8)

    def test_single_init_hour_gives_one_link_per_day(self):
        series = self.fetch(fcst_days=3, init_hours=[8])
        self.assertEqual(series.quota_usage["links"], 3)
        self.assertEqual(len(self.transport.calls), 3)

    def test_request_parameter_shape(self):
        self.fetch(fcst_days=1, init_hours=[20], fcst_hours=8)
        params = self.transport.calls[0]["params"]
        self.assertEqual(params["baseTime"], "2026120120")
        self.assertEqual(params["fcst_days"], 1)
        self.assertEqual(params["fcst_hours"], 8)
        self.assertEqual(params["t_res"], "1h")
        self.assertEqual(params["tz"], 8)
        self.assertEqual(params["loc"], "112.5500,37.8700")
        self.assertEqual(params["key"], "fake-key")
        self.assertEqual(params["subscriptionId"], "fake-hist-sub")

    def test_field_mapping_and_units_are_not_recomputed(self):
        series = self.fetch(fcst_days=1, init_hours=[8])
        self.assertEqual(series.fields, list(history.PRIMARY_FIELDS))
        self.assertEqual(series.units["t2m"], "°C")   # 历史实测 °C，不套 K→°C
        self.assertEqual(series.units["ssrd"], "W/㎡")
        self.assertEqual(series.units["tp"], "mm/hr")
        self.assertEqual(series.rows[0]["t2m"], 3.1)
        self.assertEqual(series.rows[1]["ws100m"], 5.1)

    def test_full_subscription_units_and_prei_shape(self):
        full = load("history_response_full.json")
        def responder(params, path=""):
            payload = copy.deepcopy(full)
            anchor = datetime.strptime(params["baseTime"], "%Y%m%d%H").replace(tzinfo=CST)
            for index, row in enumerate(payload["data"]["data"]):
                row["time"] = iso(anchor + timedelta(hours=index + 1))
            payload["data"]["time_init"] = iso(anchor)
            return payload
        self.transport.responder = responder
        fields = list(full["data"]["units"])
        series = self.fetch(fields=fields, fcst_days=1, init_hours=[8], subscription="hist_sub_id2")
        self.assertEqual(series.subscription, "hist_sub_id2")
        self.assertEqual(series.units["cldt"], "1")
        self.assertEqual(series.units["prei"], "mm")
        self.assertLess(series.rows[0]["prei"], 1e-9)
        self.assertEqual(series.rows[1]["prei"], 0.0)
        self.assertEqual(series.rows[0]["ws30m"], 3.3)

    def test_rows_sorted_by_iso(self):
        series = self.fetch(fcst_days=2, init_hours=[8, 20])
        times = [row["time"] for row in series.rows]
        self.assertEqual(times, sorted(times))

    def test_coverage_shape(self):
        series = self.fetch(fcst_days=1, init_hours=[8])
        cov = series.coverage
        self.assertEqual(cov["run_time_init"], "2026-12-01T08:00+08:00")
        self.assertEqual(cov["requested_from"], "2026-12-01T09:00+08:00")
        self.assertEqual(cov["data_from"], "2026-12-01T09:00+08:00")
        self.assertFalse(cov["complete"])
        self.assertGreater(cov["missing_tail_hours"], 0)

    def test_limit_truncates_return_without_extra_requests(self):
        first = self.fetch(limit=2, fcst_days=1, init_hours=[8])
        self.assertEqual(len(first.rows), 2)
        second = self.fetch(fcst_days=1, init_hours=[8])
        self.assertEqual(len(second.rows), 2)   # 缓存里也是 2 行（首存时完整=2）
        self.assertEqual(len(self.transport.calls), 1)

    def test_limit_does_not_shrink_cached_full_dataset(self):
        self.fetch(fcst_days=2, init_hours=[8, 20], limit=2)
        second = self.fetch(fcst_days=2, init_hours=[8, 20])
        self.assertEqual(len(second.rows), 8)
        self.assertEqual(len(self.transport.calls), 4)

    def test_20003_dynamic_drop_retries_without_touching_forecast_denied(self):
        denied = load("history_response_denied.json")
        state = {"first": True}
        def responder(params, path=""):
            if state["first"]:
                state["first"] = False
                raise FieldDenied(["t2m"], denied["message"])
            return self.primary_response(params, path)
        self.transport.responder = responder
        series = self.fetch(fields=["t2m", "rh2m"], fcst_days=1, init_hours=[8])
        self.assertEqual(len(self.transport.calls), 2)
        self.assertEqual(series.fields, ["rh2m"])
        self.assertEqual(series.dropped, ["t2m"])
        self.assertEqual(self.client.dynamic_denied, {})
        self.assertIn("t2m", self.client._history_denied)


class CacheAndLedgerTest(HistoryTestBase):
    def test_second_call_hits_cache_with_zero_requests(self):
        first = self.fetch(fcst_days=2, init_hours=[8, 20])
        second = self.fetch(fcst_days=2, init_hours=[8, 20])
        self.assertFalse(first.cached)
        self.assertTrue(second.cached)
        self.assertEqual(second.calls, 0)
        self.assertEqual(second.quota_usage["actual_calls"], 0)
        self.assertTrue(second.quota_usage["cache_hit"])
        self.assertEqual(len(self.transport.calls), 4)

    def test_cache_key_is_subscription_scoped(self):
        key_a = history.history_cache_key("hist_sub_id", "112.5500,37.8700", "1h", BASE, 1, 8, init_hours=[8], fields=["t2m"])
        key_b = history.history_cache_key("hist_sub_id2", "112.5500,37.8700", "1h", BASE, 1, 8, init_hours=[8], fields=["t2m"])
        self.assertNotEqual(key_a[1], key_b[1])
        self.assertNotEqual(key_a, key_b)
        self.fetch(fields=["t2m"], fcst_days=1, init_hours=[8])
        self.fetch(fields=["cldt"], fcst_days=1, init_hours=[8])  # auto -> hist_sub_id2
        self.assertEqual(len(self.transport.calls), 2)
        self.assertEqual(
            [c["params"]["subscriptionId"] for c in self.transport.calls],
            ["fake-hist-sub", "fake-hist-sub2"],
        )

    def test_disk_cache_survives_run_flip_and_has_no_24h_cap(self):
        self.fetch(fcst_days=1, init_hours=[8])
        key = history.history_cache_key(
            "hist_sub_id", "112.5500,37.8700", "1h", BASE, 1, 8,
            init_hours=[8], fields=list(history.PRIMARY_FIELDS),
        )
        path = history._cache_path(self.client, key)
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["saved_at"] = payload["saved_at"] - 10 * 86400   # 10 天前，远超 24h
        payload["run_time_init"] = "2020-01-01T08:00+08:00"     # 人为制造起报翻页
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

        other = TianjiClient(
            SETTINGS,
            denied_store=self.tmp / "denied.json",
            usage_store=self.tmp / "usage.jsonl",
            cache_store=self.tmp / "cache",
            now_fn=lambda: self.now + timedelta(days=30),
        )
        other._request = FakeTransport(lambda params, path: (_ for _ in ()).throw(AssertionError("不应发请求")))
        hit = other.series_for_history(
            LOC, BASE, list(history.PRIMARY_FIELDS), 1, 8, credentials=CREDS, init_hours=[8]
        )
        self.assertTrue(hit.cached)
        self.assertEqual(hit.calls, 0)
        self.assertEqual(len(hit.rows), 2)

    def test_history_ledger_is_separate_and_split_by_subscription(self):
        self.assertFalse((self.tmp / "usage.jsonl").exists())
        self.fetch(fcst_days=2, init_hours=[8, 20])
        self.fetch(fields=["cldt"], fcst_days=1, init_hours=[8])
        self.assertFalse((self.tmp / "usage.jsonl").exists())
        summary = self.client.history_usage_summary()
        self.assertEqual(summary["total_calls"], 5)
        self.assertEqual(summary["by_subscription"], {"hist_sub_id": 4, "hist_sub_id2": 1})
        self.assertEqual(self.client.usage_summary()["total_calls"], 0)

    def test_calls_respect_process_budget(self):
        self.client.settings = Settings(
            api_key="fake-key", subscription_id="fake-forecast-sub", max_calls=2
        )
        with self.assertRaises(Exception):
            self.fetch(fcst_days=2, init_hours=[8, 20])
        self.assertEqual(len(self.transport.calls), 2)


class GoldenTest(HistoryTestBase):
    def test_golden_sample(self):
        series = self.fetch(fcst_days=1, init_hours=[8])
        keys = (
            "rows", "units", "fields", "time_init", "subscription", "links",
            "calls", "cached", "dropped", "coverage", "time_start", "time_end",
        )
        actual = {key: series.as_dict()[key] for key in keys}
        golden = json.loads((FIXTURES / "history_golden.json").read_text(encoding="utf-8"))
        self.assertEqual(actual, golden)
