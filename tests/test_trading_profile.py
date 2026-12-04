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
必须出现「经验近似 / 非统计分位数」与「占位 / 不可用于正式申报」；
末列为敞口估算三档并列（p10/p50/p90），保留「时段(时间)」首列与「估算非结算值」口径。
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


def _g_like(value):
    """复刻 render._g 的数字口径（None → —，否则 float:g），独立于 render 私有助手。"""
    return "—" if value is None else f"{float(value):g}"


def _exposure_cell_text(data):
    """由 payload 三档敞口字段独立拼出期望末列文本：p10 / p50 / p90，顺序固定。"""
    return " / ".join(
        _g_like(data[f"{name}_exposure_estimate_yuan"]) for name in ("p10", "p50", "p90")
    )


def _expected_spans():
    """独立按 rulebook point_map 推导期望范围（不调用 render 的私有助手）。"""
    rb = rulebook.load("shanxi", path=RULEBOOK_FIXTURE, today=TODAY)
    ts = rb.data["time_segments"]
    step = int(ts["resolution_minutes"])
    flat = [str(item) for row in ts["point_map"] for item in row]

    def clock(index):
        minutes = index * step
        if minutes >= 24 * 60:
            return "24:00"
        hour, minute = divmod(minutes, 60)
        return f"{hour:02d}:{minute:02d}"

    spans = {}
    index = 0
    while index < len(flat):
        end = index + 1
        while end < len(flat) and flat[end] == flat[index]:
            end += 1
        spans.setdefault(flat[index], []).append([clock(index), clock(end)])
        index = end
    return spans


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
        self.assertEqual(out["format_version"], 2)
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

    def test_time_spans_derived_from_point_map(self):
        """①成稿每段含其时间范围且与 point_map 推导一致；②payload 与成稿文本一致。"""
        out = _render()
        markdown, payload = out["markdown"], out["payload"]
        expected = _expected_spans()
        self.assertIn("time_spans_note", payload)
        self.assertIn("point_map", payload["time_spans_note"])
        self.assertIn("半开区间", payload["time_spans_note"])
        self.assertIn("| 时段(时间) |", markdown)
        self.assertIn("| 合计 |", markdown)  # 合计行不带时间范围
        for seg in payload["segments"]:
            with self.subTest(segment=seg["segment"]):
                spans = seg["time_spans"]
                self.assertEqual(spans, expected[seg["segment"]])
                label = seg["segment_name"] + " " + "、".join(f"{a}–{b}" for a, b in spans)
                self.assertIn(f"| {label} |", markdown)

    def test_multi_segment_ranges_joined(self):
        """③不连续的多段（低谷）用「、」连接，单段档不出现「、」。"""
        out = _render()
        payload, markdown = out["payload"], out["markdown"]
        for seg in payload["segments"]:
            with self.subTest(segment=seg["segment"]):
                ranges = seg["time_spans"]
                label = seg["segment_name"] + " " + "、".join(f"{a}–{b}" for a, b in ranges)
                self.assertIn(f"| {label} |", markdown)
                self.assertEqual("、" in label, len(ranges) > 1)
        valley = next(seg for seg in payload["segments"] if seg["segment"] == "valley")
        self.assertGreater(len(valley["time_spans"]), 1)
        self.assertIn("、", valley["segment_name"] + " " + "、".join(
            f"{a}–{b}" for a, b in valley["time_spans"]
        ))

    def test_exposure_column_three_tiers_per_segment(self):
        """①每段行末列为三档敞口（p10/p50/p90），逐值与 payload 三档字段一致。"""
        out = _render()
        markdown, payload = out["markdown"], out["payload"]
        self.assertIn("| 时段(时间) |", markdown)  # 时段标注回归：首列仍带时间范围
        self.assertIn("敞口估算 元 (p10/p50/p90)", markdown)
        lines = markdown.splitlines()
        for seg in payload["segments"]:
            with self.subTest(segment=seg["segment"]):
                label = seg["segment_name"] + " " + "、".join(
                    f"{a}–{b}" for a, b in seg["time_spans"]
                )
                row = next(line for line in lines if line.startswith(f"| {label} |"))
                cells = [cell.strip() for cell in row.strip().strip("|").split("|")]
                self.assertEqual(cells[-1], _exposure_cell_text(seg))
                # 三档严格按 p10 → p50 → p90 排列，不是申报档单值
                self.assertEqual(
                    cells[-1].split(" / "),
                    [_g_like(seg[f"{name}_exposure_estimate_yuan"]) for name in ("p10", "p50", "p90")],
                )

    def test_exposure_column_three_tiers_total(self):
        """②合计行三档与 daily 三档一致：p50 取 daily 的 p50 字段（0），非申报档合计。"""
        out = _render()
        markdown, daily = out["markdown"], out["payload"]["daily"]
        total_row = next(line for line in markdown.splitlines() if line.startswith("| 合计 |"))
        cells = [cell.strip() for cell in total_row.strip().strip("|").split("|")]
        self.assertEqual(cells[-1], _exposure_cell_text(daily))
        self.assertEqual(
            cells[-1].split(" / ")[1], _g_like(daily["p50_exposure_estimate_yuan"])
        )

    def test_exposure_column_replaces_declared_only(self):
        """③旧「申报档恒 0」单值末列已被三档并列取代，风险敞口真正进入表格。"""
        out = _render()
        markdown, segments = out["markdown"], out["payload"]["segments"]
        self.assertNotIn("| 敞口估算 元 |\n", markdown)
        nonzero = [seg for seg in segments if seg["p10_exposure_estimate_yuan"]]
        self.assertTrue(nonzero, "样本应至少有一段 p10 敞口非零")
        seg = nonzero[0]
        label = seg["segment_name"] + " " + "、".join(
            f"{a}–{b}" for a, b in seg["time_spans"]
        )
        row = next(line for line in markdown.splitlines() if line.startswith(f"| {label} |"))
        cell = row.strip().strip("|").split("|")[-1].strip()
        self.assertEqual(cell, _exposure_cell_text(seg))
        # 本次申报档 p50 敞口恒 0；末列不再是这个单值
        self.assertEqual(seg["p50_exposure_estimate_yuan"], 0)
        self.assertNotEqual(cell, _g_like(seg["p50_exposure_estimate_yuan"]))

    def test_exposure_note_and_profile_description(self):
        """payload 明确敞口口径（估算非结算值），PROFILES 描述标注三档并列。"""
        payload = _render()["payload"]
        self.assertIn("exposure_note", payload)
        self.assertIn("三档并列", payload["exposure_note"])
        self.assertIn("估算非结算值", payload["exposure_note"])
        self.assertIn("p10/p50/p90", payload["exposure_note"])
        self.assertIn(
            "敞口估算为三档并列",
            render.PROFILES["day_ahead_trading_brief"]["description"],
        )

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
        self.assertEqual(data["format_version"], 2)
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
