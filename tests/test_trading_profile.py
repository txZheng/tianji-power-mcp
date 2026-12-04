"""日前交易盘前简报（day_ahead_trading_brief）离线测试：金样本、payload 契约、口径红线、rulebook 必传。

零联网、零额度：数据与规则全部来自 tests/fixtures。

金样本重生成命令（改格式须升 format_version 并重做金样本）：

    .venv/bin/python - <<'PY'
    from pathlib import Path
    from tests.test_offline import RenderProfileTest
    from tianji_power_mcp import render, rulebook

    series, window = test_offline.RenderProfileTest._fixture()
    rb = rulebook.load(
        "shanxi", path="tests/fixtures/rulebook_shanxi_fixture.json", today="2026-12-05"
    )
    out = render.render_profile(
        series, window, "112.55,37.87", "day_ahead_trading_brief", rulebook=rb
    )
    Path("tests/fixtures/render_day_ahead_trading_brief.golden.md").write_text(
        out["markdown"], encoding="utf-8"
    )
    PY

写入前先人工审阅成稿：不得出现「置信区间 / 覆盖率 / 准确率 / 预测区间 / 胜率」，
必须出现「经验近似 / 非统计分位数」与「占位 / 不可用于正式申报」。
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from tianji_power_mcp import render, rulebook

from tests import test_offline
from tests.test_offline import FakeClient

FIXTURES = Path(__file__).parent / "fixtures"
RULEBOOK_FIXTURE = FIXTURES / "rulebook_shanxi_fixture.json"
GOLDEN = FIXTURES / "render_day_ahead_trading_brief.golden.md"
LOCATION = "112.55,37.87"
TODAY = "2026-12-05"


def _context():
    series, window = test_offline.RenderProfileTest._fixture()
    rb = rulebook.load("shanxi", path=RULEBOOK_FIXTURE, today=TODAY)
    return series, window, rb


def _render():
    series, window, rb = _context()
    return render.render_profile(series, window, LOCATION, "day_ahead_trading_brief", rulebook=rb)


class TradingProfileTest(unittest.TestCase):
    def test_golden_day_ahead_trading_brief(self):
        out = _render()
        self.assertTrue(GOLDEN.is_file(), "缺少金样本：先生成并人工审阅后再提交")
        self.assertEqual(
            out["markdown"],
            GOLDEN.read_text(encoding="utf-8"),
            "与金样本不一致：改格式必须升 format_version 并重做金样本",
        )

    def test_payload_contract(self):
        out = _render()
        self.assertEqual(out["profile"], "day_ahead_trading_brief")
        self.assertEqual(out["format_version"], 1)
        payload = out["payload"]
        for key in (
            "segments",
            "daily",
            "judgements",
            "rulebook_version",
            "content_hash",
            "quantile_caveat",
            "data_gaps",
            "rulebook_gaps",
        ):
            self.assertIn(key, payload)
        rb = rulebook.load("shanxi", path=RULEBOOK_FIXTURE, today=TODAY)
        self.assertEqual(payload["rulebook_version"], rb.rulebook_version)
        self.assertEqual(payload["content_hash"], rb.content_hash)
        self.assertEqual(len(payload["segments"]), 5)
        self.assertEqual(len(payload["judgements"]), 12)

    def test_quantile_order(self):
        payload = _render()["payload"]
        for seg in payload["segments"]:
            with self.subTest(segment=seg["segment"]):
                self.assertLessEqual(seg["p10_energy_mwh"], seg["p50_energy_mwh"])
                self.assertLessEqual(seg["p50_energy_mwh"], seg["p90_energy_mwh"])
        totals = payload["daily"]
        self.assertLessEqual(totals["p10_energy_mwh"], totals["p50_energy_mwh"])
        self.assertLessEqual(totals["p50_energy_mwh"], totals["p90_energy_mwh"])

    def test_judgements_carry_placeholder_and_source(self):
        payload = _render()["payload"]
        self.assertTrue(payload["judgements"])
        for item in payload["judgements"]:
            with self.subTest(rule=item["rule"]):
                self.assertIn("placeholder", item)
                self.assertIn("source", item)
                self.assertTrue(item["placeholder"])
                self.assertEqual(item["source"], "占位规则，待核对")

    def test_caveat_and_placeholder_visible(self):
        markdown = _render()["markdown"]
        self.assertIn("经验近似，非统计分位数", markdown)
        self.assertIn("占位", markdown)
        self.assertIn("占位规则，待核对", markdown)
        self.assertIn("不可用于正式申报", markdown)
        self.assertIn("规则依据：", markdown)
        self.assertIn("数据说明：", markdown)

    def test_forbidden_phrases_absent(self):
        out = _render()
        blob = out["markdown"] + json.dumps(out["payload"], ensure_ascii=False, sort_keys=True)
        for phrase in ("置信区间", "覆盖率", "准确率", "预测区间", "胜率"):
            self.assertNotIn(phrase, blob)

    def test_byte_stable(self):
        first, second = _render(), _render()
        self.assertEqual(first["markdown"], second["markdown"])
        self.assertEqual(first, second)

    def test_rulebook_must_be_passed_explicitly(self):
        series, window, _ = _context()
        with self.assertRaises(ValueError) as ctx:
            render.render_profile(series, window, LOCATION, "day_ahead_trading_brief")
        self.assertIn("rulebook", str(ctx.exception))


class TradingServerTest(unittest.TestCase):
    """server 层串接：rulebook 版本校验、t_res 透传、旧 profile 零开销。"""

    def setUp(self):
        from tianji_power_mcp import server as srv

        self.srv = srv
        self.fake = FakeClient(capacity=48)
        self._original_client = srv._client
        self._original_path = srv.RULEBOOK_PATH
        self._original_today = srv.RULEBOOK_TODAY
        srv._client = lambda: self.fake  # type: ignore[assignment]
        srv.RULEBOOK_PATH = str(RULEBOOK_FIXTURE)
        srv.RULEBOOK_TODAY = TODAY

    def tearDown(self):
        self.srv._client = self._original_client  # type: ignore[assignment]
        self.srv.RULEBOOK_PATH = self._original_path
        self.srv.RULEBOOK_TODAY = self._original_today

    def test_render_report_new_profile(self):
        result = self.srv.render_report(LOCATION, period="明天", profile="day_ahead_trading_brief")
        self.assertTrue(result["ok"], result.get("error"))
        data = result["data"]
        self.assertEqual(data["profile"], "day_ahead_trading_brief")
        self.assertEqual(data["format_version"], 1)
        self.assertIn("申报参考", data["markdown"])
        self.assertEqual(data["payload"]["content_hash"], rulebook.load(
            "shanxi", path=RULEBOOK_FIXTURE, today=TODAY
        ).content_hash)

    def test_rulebook_version_mismatch_rejected(self):
        result = self.srv.render_report(
            LOCATION, period="明天", profile="day_ahead_trading_brief", rulebook_version="shanxi-v0"
        )
        self.assertFalse(result["ok"])
        self.assertIn("历史版本", result["error"])
        self.assertIn("shanxi-placeholder-v1", result["error"])

    def test_rulebook_version_match_accepted(self):
        result = self.srv.render_report(
            LOCATION,
            period="明天",
            profile="day_ahead_trading_brief",
            rulebook_version="shanxi-placeholder-v1",
        )
        self.assertTrue(result["ok"], result.get("error"))

    def test_t_res_passthrough_both_profiles(self):
        result = self.srv.render_report(LOCATION, period="明天")
        self.assertTrue(result["ok"])
        self.assertEqual(result["data"]["profile"], "three_day_outlook")
        self.assertEqual(self.fake.seen[-1]["t_res"], "1h")
        result = self.srv.render_report(
            LOCATION, period="明天", profile="day_ahead_trading_brief", t_res="15min"
        )
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(self.fake.seen[-1]["t_res"], "15min")

    def test_three_day_outlook_does_not_load_rulebook(self):
        from unittest import mock

        with mock.patch.object(self.srv.rulebook, "load", side_effect=AssertionError("不应加载规则")):
            result = self.srv.render_report(LOCATION, period="明天")
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(result["data"]["profile"], "three_day_outlook")


if __name__ == "__main__":
    unittest.main()
