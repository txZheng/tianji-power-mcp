"""回测 harness 默认离线档测试：手工核算、代理标记、规则缺口跳过、来源分列、金样本锁定、零联网。

进程内按路径加载 scripts/backtest.py（scripts 非包）；harness 自身把 ROOT/src 加入 sys.path。
测试全程不 mock 网络响应、不发任何请求；临时文件只落在仓库内并立即清理。

金样本重生成（写入前先人工核对 stdout 的 markdown 摘要与本节口径）：

    .venv/bin/python - <<'PY'
    import importlib.util, json
    from pathlib import Path
    root = Path.cwd()
    spec = importlib.util.spec_from_file_location('bt', root/'scripts'/'backtest.py')
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    payload = mod.evaluate(root/'tests'/'fixtures'/'backtest_cases.json')
    (root/'tests'/'fixtures'/'backtest_golden.json').write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + '\\n', encoding='utf-8'
    )
    PY
"""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tianji_power_mcp import rulebook  # noqa: E402

_SPEC = importlib.util.spec_from_file_location("backtest_harness", ROOT / "scripts" / "backtest.py")
bt = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(bt)

CASES = ROOT / "tests" / "fixtures" / "backtest_cases.json"
GOLDEN = ROOT / "tests" / "fixtures" / "backtest_golden.json"
RULEBOOK = ROOT / "tests" / "fixtures" / "rulebook_shanxi_fixture.json"
OLD_RULEBOOK = ROOT / "tests" / "fixtures" / "rulebook_shanxi_placeholder_v1.json"
COMPARE_GOLDEN = ROOT / "tests" / "fixtures" / "backtest_rulebook_compare.golden.json"
DOC = json.loads(CASES.read_text(encoding="utf-8"))


def _dump(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)


def _run(document: dict | None = None) -> dict:
    if document is None:
        return bt.evaluate(CASES)
    handle = tempfile.NamedTemporaryFile(
        mode="w", suffix=".json", dir=ROOT, delete=False, encoding="utf-8"
    )
    try:
        handle.write(_dump(document))
        handle.close()
        return bt.evaluate(Path(handle.name))
    finally:
        handle.close()
        Path(handle.name).unlink(missing_ok=True)


def _period(payload: dict, case_id: str, period_id: str) -> dict:
    for case in payload["cases"]:
        if case["case_id"] == case_id:
            for period in case["periods"]:
                if period["period_id"] == period_id:
                    return period
    raise AssertionError(f"找不到期次 {case_id}/{period_id}")


def _compare(old: str | Path = OLD_RULEBOOK, new: str | Path = RULEBOOK) -> dict:
    return bt.compare_rulebooks(CASES, old, new)


def _rulebook_variant(tmpdir: Path, name: str, mutate) -> str:
    data = json.loads(RULEBOOK.read_text(encoding="utf-8"))
    mutate(data)
    path = tmpdir / name
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)


class BacktestOfflineTest(unittest.TestCase):
    def test_hand_computed_metrics_hourly(self):
        """A1：额定 12m/s→5MWh/h，D=1→k=0.06→p10=4.7；实况 5.0，带 ±0.235。"""
        payload = _run()
        period = _period(payload, "wind_p10_declare", "A1_hourly_with_actual")
        self.assertEqual(period["status"], "ok")
        self.assertEqual(period["aggregation"], {"input_rows": 3, "hourly_rows": 3, "resolution": "1h"})
        for hour in period["hourly"]:
            self.assertAlmostEqual(hour["p50_mwh"], 5.0, places=6)
            self.assertAlmostEqual(hour["p10_mwh"], 4.7, places=6)
            self.assertAlmostEqual(hour["p90_mwh"], 5.3, places=6)
            self.assertAlmostEqual(hour["declared_mwh"], 4.7, places=6)  # p10 申报建议
            self.assertAlmostEqual(hour["actual_mwh"], 5.0, places=6)
            self.assertAlmostEqual(hour["deviation_mwh"], 0.3, places=6)
            self.assertAlmostEqual(hour["excess_mwh"], 0.3 - 0.05 * 4.7, places=6)
            self.assertAlmostEqual(hour["charge_yuan"], (0.3 - 0.05 * 4.7) * 350.0, places=6)
            self.assertAlmostEqual(hour["baseline_charge_yuan"], 0.0, places=6)
        metrics = period["metrics"]
        self.assertEqual(metrics["hours"], 3)
        self.assertAlmostEqual(metrics["avg_absolute_deviation_mwh"], 0.3, places=6)
        self.assertAlmostEqual(metrics["over_band_rate"], 1.0, places=6)
        self.assertAlmostEqual(metrics["charge_estimate_yuan"], 68.25, places=6)
        self.assertAlmostEqual(metrics["p50_baseline_charge_yuan"], 0.0, places=6)
        self.assertAlmostEqual(metrics["charge_delta_vs_p50_baseline_yuan"], 68.25, places=6)
        daily = period["strategy"]["daily"]
        self.assertAlmostEqual(daily["p10_energy_mwh"], 14.1, places=6)
        self.assertAlmostEqual(daily["p50_energy_mwh"], 15.0, places=6)
        self.assertAlmostEqual(daily["p90_energy_mwh"], 15.9, places=6)

    def test_hand_computed_metrics_15min_aggregated(self):
        """A2：15min 实况 1.075×4=4.3MWh/h；对 p10=4.7 低 0.4，超带 0.165×350=57.75。"""
        period = _period(_run(), "wind_p10_declare", "A2_15min_with_actual")
        self.assertEqual(period["aggregation"], {"input_rows": 12, "hourly_rows": 3, "resolution": "15min"})
        for hour in period["hourly"]:
            self.assertAlmostEqual(hour["actual_mwh"], 4.3, places=6)
            self.assertAlmostEqual(hour["deviation_mwh"], -0.4, places=6)
            self.assertAlmostEqual(hour["excess_mwh"], 0.4 - 0.05 * 4.7, places=6)
            self.assertAlmostEqual(hour["charge_yuan"], (0.4 - 0.05 * 4.7) * 350.0, places=6)
            self.assertAlmostEqual(hour["baseline_charge_yuan"], (0.7 - 0.05 * 5.0) * 350.0, places=6)
        metrics = period["metrics"]
        self.assertAlmostEqual(metrics["avg_absolute_deviation_mwh"], 0.4, places=6)
        self.assertAlmostEqual(metrics["over_band_rate"], 1.0, places=6)
        self.assertAlmostEqual(metrics["charge_estimate_yuan"], 173.25, places=6)
        self.assertAlmostEqual(metrics["p50_baseline_charge_yuan"], 472.5, places=6)
        self.assertAlmostEqual(metrics["charge_delta_vs_p50_baseline_yuan"], -299.25, places=6)

    def test_actual_proxy_marker(self):
        payload = _run()
        period = _period(payload, "p50_no_actual_proxy", "B1_no_actual")
        self.assertEqual(period["metrics"]["actual_proxy_hours"], 2)
        for hour in period["hourly"]:
            self.assertTrue(hour["actual_proxy"])
            self.assertAlmostEqual(hour["actual_mwh"], hour["p50_mwh"], places=6)
            self.assertAlmostEqual(hour["declared_mwh"], 5.0, places=6)
            self.assertAlmostEqual(hour["deviation_mwh"], 0.0, places=6)
            self.assertAlmostEqual(hour["charge_yuan"], 0.0, places=6)
        self.assertIn("actual_proxy: true", " ".join(period["data_gaps"]))
        self.assertIn("actual_proxy: true", bt.render_markdown(payload))

    def test_rulebook_gaps_skip_without_backfill(self):
        payload = _run()
        period = _period(payload, "p50_no_actual_proxy", "B2_rulebook_gap")
        self.assertEqual(period["status"], "skipped")
        self.assertIn("shanxi-placeholder-v9-missing", " ".join(period["rulebook_gaps"]))
        self.assertNotIn("hourly", period)
        self.assertNotIn("metrics", period)
        self.assertIn("不回填当前规则", " ".join(period["rulebook_gaps"]))
        processed = [
            item for case in payload["cases"] for item in case["periods"] if item["status"] == "ok"
        ]
        self.assertEqual(len(processed), 3)
        self.assertIn("skipped", bt.render_markdown(payload))

    def test_groups_by_version_and_source_not_mixed(self):
        payload = _run()
        self.assertEqual(len(payload["groups"]), 1)
        group = payload["groups"][0]
        self.assertEqual((group["source"], group["rulebook_version"]), ("fixture", "shanxi-provisional-v2"))
        self.assertEqual(group["hours"], 8)
        self.assertAlmostEqual(group["avg_absolute_deviation_mwh"], (0.3 * 3 + 0.4 * 3) / 8, places=6)
        self.assertAlmostEqual(group["charge_estimate_yuan"], 241.5, places=6)
        self.assertAlmostEqual(group["p50_baseline_charge_yuan"], 472.5, places=6)
        self.assertAlmostEqual(group["charge_delta_vs_p50_baseline_yuan"], -231.0, places=6)

        document = deepcopy(DOC)
        document["cases"][1]["source"] = "history"  # 仅分组标签，harness 仍只读 fixture
        document["cases"][1]["periods"][1]["rulebook_version"] = "shanxi-provisional-v2"
        mixed = _run(document)
        self.assertEqual({(g["source"], g["rulebook_version"]) for g in mixed["groups"]},
                         {("fixture", "shanxi-provisional-v2"), ("history", "shanxi-provisional-v2")})
        by_source = {group["source"]: group for group in mixed["groups"]}
        self.assertEqual(by_source["fixture"]["hours"], 6)
        self.assertEqual(by_source["history"]["hours"], 4)
        self.assertAlmostEqual(by_source["fixture"]["charge_estimate_yuan"], 241.5, places=6)
        self.assertAlmostEqual(by_source["history"]["charge_estimate_yuan"], 0.0, places=6)

    def test_15min_reference_marked_and_hourly_used(self):
        period = _period(_run(), "wind_p10_declare", "A2_15min_with_actual")
        reference = period["subhourly_reference"]
        self.assertIsNotNone(reference)
        self.assertIn("插值重建", reference["mark"])
        self.assertFalse(reference["used_for_reconciliation"])
        self.assertTrue(all(hour["time"].endswith("T00:00+08:00") or
                            hour["time"].endswith("T01:00+08:00") or
                            hour["time"].endswith("T02:00+08:00") for hour in period["hourly"]))
        self.assertIn("插值重建", bt.render_markdown(_run()))
        rows = [
            {"time": "2026-11-21T00:00+08:00", "ws100m": 12.0, "ssrd": 0.0, "actual_mwh": 1.0},
            {"time": "2026-11-21T00:15+08:00", "ws100m": 11.0, "ssrd": 99.0, "actual_mwh": 1.0},
            {"time": "2026-11-21T00:30+08:00", "ws100m": 10.0, "ssrd": 99.0, "actual_mwh": 1.0},
            {"time": "2026-11-21T00:45+08:00", "ws100m": 9.0, "ssrd": 99.0, "actual_mwh": 1.0},
        ]
        hourly, meta = bt.aggregate_to_hourly(rows, "actual_mwh", "15min")
        self.assertEqual(meta["hourly_rows"], 1)
        self.assertEqual(hourly[0]["row"]["ws100m"], 12.0)  # 阶跃保持取首行
        self.assertAlmostEqual(hourly[0]["actual"], 4.0, places=6)

    def test_json_markdown_and_out_dir(self):
        payload = _run()
        markdown = bt.render_markdown(payload)
        self.assertEqual(markdown, bt.render_markdown(_run()))
        self.assertEqual(_dump(payload), _dump(_run()))
        for wanted in ("# 回测摘要（默认离线档）", "分组指标", "| 来源 | rulebook_version |",
                       "估算非结算值", "占位规则", "不输出胜率类宣传指标"):
            self.assertIn(wanted, markdown)
        # 红线句里的「不输出胜率 / 不声称策略有效性」是禁止性声明，允许出现；
        # 禁止的是把它们当作正向指标输出（如「胜率=」「准确率=」「预测精度为」）。
        for forbidden in ("胜率=", "胜率：", "准确率=", "预测精度为"):
            self.assertNotIn(forbidden, markdown)

        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = bt.main(["--cases", str(CASES)])
        self.assertEqual(code, 0)
        stdout = buffer.getvalue()
        self.assertEqual(json.loads(stdout.split("\n# 回测摘要")[0]), payload)
        self.assertIn(markdown, stdout)

        with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
            target = Path(tmp) / "artifacts"
            with redirect_stdout(io.StringIO()):
                code = bt.main(["--cases", str(CASES), "--out", str(target)])
            self.assertEqual(code, 0)
            self.assertEqual((target / "backtest.json").read_text(encoding="utf-8"),
                             _dump(payload) + "\n")
            self.assertEqual((target / "backtest.md").read_text(encoding="utf-8"), markdown)
        outside = Path(tempfile.gettempdir()) / "backtest-outside-repo"
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(bt.main(["--cases", str(CASES), "--out", str(outside)]), 2)
        self.assertFalse(outside.exists())

    def test_golden_lock(self):
        self.assertTrue(GOLDEN.is_file())
        self.assertEqual(_dump(_run()) + "\n", GOLDEN.read_text(encoding="utf-8"))

    def test_zero_network_and_no_credentials(self):
        with patch("socket.socket", side_effect=AssertionError("零联网约束被触发")):
            payload = _run()
            bt.render_markdown(payload)
            _compare()
        source = (ROOT / "scripts" / "backtest.py").read_text(encoding="utf-8")
        for forbidden in (".tjweather-rc", "urllib", "requests", "httpx", "socket", "get_history("):
            self.assertNotIn(forbidden, source)
        fixture_text = CASES.read_text(encoding="utf-8")
        for forbidden in ("token", "api_key", "secret", ".tjweather-rc"):
            self.assertNotIn(forbidden, fixture_text.lower())
        rb = rulebook.load("shanxi", path=RULEBOOK, today="2026-12-05")
        self.assertEqual(rb.rulebook_version, "shanxi-provisional-v2")
        self.assertEqual(rb.rulebook_gaps, ())


class BacktestCompareTest(unittest.TestCase):
    def test_fixture_pair_summary_shape_zero_delta_and_offline(self):
        with patch("socket.socket", side_effect=AssertionError("零联网约束被触发")):
            payload = _compare()
        self.assertEqual(payload["format_version"], 1)
        self.assertEqual(payload["profile"], "backtest_rulebook_compare")
        self.assertEqual(payload["delta_direction"], "new - old")
        self.assertEqual(payload["old_rulebook"]["version"], "shanxi-placeholder-v1")
        self.assertEqual(payload["new_rulebook"]["version"], "shanxi-provisional-v2")
        summary = payload["summary"]
        self.assertEqual(set(summary) >= {"periods", "affected_hours", "declared_delta_mwh",
                                         "exposure_delta_yuan", "affected_periods"}, True)
        self.assertEqual(summary["periods"], 4)
        self.assertEqual(summary["affected_hours"], 0)
        self.assertEqual(summary["declared_delta_mwh"], 0.0)
        self.assertEqual(summary["exposure_delta_yuan"], 0.0)
        self.assertEqual(summary["affected_periods"], 0)
        for case in payload["cases"]:
            for period in case["periods"]:
                self.assertEqual(set(period) >= {"case_id", "period_id", "old_version",
                                                 "new_version", "affected_hours",
                                                 "declared_delta_mwh", "exposure_delta_yuan"}, True)
        self.assertTrue(any("new - old" in text for text in payload["limits"]))
        self.assertIn("不可用于正式申报", payload["disclaimer"])

    def test_value_change_direction_new_minus_old(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
            tmpdir = Path(tmp)
            old = _rulebook_variant(tmpdir, "old.json", lambda d: None)
            new = _rulebook_variant(
                tmpdir, "new.json",
                lambda d: d["deviation"]["excess_charge"].update(reference_price_value=400.0),
            )
            payload = _compare(old, new)
        self.assertEqual(payload["summary"]["declared_delta_mwh"], 0.0)
        self.assertGreater(payload["summary"]["affected_hours"], 0)
        self.assertGreater(payload["summary"]["exposure_delta_yuan"], 0.0)

    def test_declared_delta_sums_hourly_new_minus_old(self):
        as_of = str(DOC.get("as_of") or "2026-12-05")
        old_rb = rulebook.load("shanxi", path=OLD_RULEBOOK, today=as_of)
        new_data = json.loads(RULEBOOK.read_text(encoding="utf-8"))
        new_data["uncertainty"]["lead_time_growth_per_day"] = 0.3
        with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
            path = Path(tmp) / "new.json"
            path.write_text(json.dumps(new_data, ensure_ascii=False, indent=2), encoding="utf-8")
            new_rb = rulebook.load("shanxi", path=path, today=as_of)
            payload = _compare(OLD_RULEBOOK, path)
        expected = 0.0
        for case in DOC["cases"]:
            for period in case["periods"]:
                before = bt.run_period(case, period, old_rb, as_of)
                after = bt.run_period(case, period, new_rb, as_of)
                expected += sum(
                    float(a["declared_mwh"]) - float(b["declared_mwh"])
                    for a, b in zip(after["hourly"], before["hourly"])
                )
        self.assertNotEqual(expected, 0.0)
        self.assertAlmostEqual(payload["summary"]["declared_delta_mwh"], round(expected, 6), places=6)

    def test_cli_compare_prints_deterministic_json_and_errors(self):
        args = ["--compare-with", str(OLD_RULEBOOK), "--new-rulebook", str(RULEBOOK)]
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = bt.main(args)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buffer.getvalue()), _compare())
        self.assertNotIn("# 回测摘要", buffer.getvalue())
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = bt.main(["--compare-with", str(ROOT / "missing-rulebook.json")])
        self.assertEqual(code, 2)
        self.assertIn("规则文件", err.getvalue())

    def test_compare_golden_lock(self):
        rendered = _dump(_compare()) + "\n"
        self.assertTrue(COMPARE_GOLDEN.is_file())
        self.assertEqual(rendered, COMPARE_GOLDEN.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
