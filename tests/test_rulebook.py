"""rulebook 引擎离线测试：加载全部走 fixture 注入，不依赖仓库 rules/ 目录。"""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from tianji_power_mcp import rulebook

FIXTURE = Path(__file__).parent / "fixtures" / "rulebook_shanxi_fixture.json"
TODAY = "2026-12-04"


def fixture_data() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


class RulebookTest(unittest.TestCase):
    def load_variant(self, mutate=None, today=TODAY, extra=""):
        data = fixture_data()
        if mutate is not None:
            mutate(data)
        tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmpdir, True)
        path = Path(tmpdir) / "rulebook.json"
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + extra, encoding="utf-8")
        return rulebook.load("shanxi", path=path, today=today), path

    def assert_reject(self, mutate, field: str) -> None:
        with self.assertRaises(rulebook.RulebookError) as ctx:
            self.load_variant(mutate)
        self.assertIn(f"field={field}:", str(ctx.exception))

    # ---------- §5.3 20 条 fail-fast 覆盖矩阵 ----------
    def test_rule_01_format_version(self):
        self.assert_reject(lambda d: d.update(format_version=2), "format_version")

    def test_rule_02_market(self):
        self.assert_reject(lambda d: d.update(market="hebei"), "market")

    def test_rule_03_rulebook_version(self):
        self.assert_reject(lambda d: d.update(rulebook_version=""), "rulebook_version")

    def test_rule_04_effective_date(self):
        self.assert_reject(lambda d: d.update(effective_date="2026/12/01"), "effective_date")

    def test_rule_05_status_official_needs_source(self):
        def mutate(d):
            d["status"] = "official"
            d["source"] = "来源待核对"
        self.assert_reject(mutate, "status")

    def test_rule_06_source_placeholder_marker(self):
        self.assert_reject(lambda d: d.update(source="来源待核对"), "source")

    def test_rule_07_point_map_96_items(self):
        self.assert_reject(lambda d: d["time_segments"]["point_map"].pop(), "time_segments.point_map")
        self.assert_reject(
            lambda d: d["time_segments"]["point_map"][0].__setitem__(0, "unknown"),
            "time_segments.point_map[0]",
        )

    def test_rule_08_segment_codes_five(self):
        self.assert_reject(lambda d: d["time_segments"]["segment_codes"].pop("peak"), "time_segments.segment_codes")

    def test_rule_09_deadline(self):
        self.assert_reject(lambda d: d["declaration"].update(deadline="D-1 10:99"), "declaration.deadline")
        self.assert_reject(lambda d: d["declaration"].update(deadline_timezone="Mars/Olympus"), "declaration.deadline_timezone")

    def test_rule_10_power_limits(self):
        self.assert_reject(
            lambda d: d["declaration"]["power_limits_mw"].update(min=-1.0),
            "declaration.power_limits_mw.min",
        )
        self.assert_reject(
            lambda d: d["declaration"]["power_limits_mw"].update(min=9.0),
            "declaration.power_limits_mw",
        )

    def test_rule_11_energy_limits(self):
        self.assert_reject(
            lambda d: d["declaration"]["energy_limits_mwh"].update(max_per_day=-1.0),
            "declaration.energy_limits_mwh.max_per_day",
        )

    def test_rule_12_price_limits(self):
        self.assert_reject(
            lambda d: d["declaration"]["price_limits_yuan_per_mwh"].update(min=2000.0),
            "declaration.price_limits_yuan_per_mwh",
        )

    def test_rule_13_tolerance_band(self):
        self.assert_reject(lambda d: d["deviation"].update(tolerance_band_pct=101.0), "deviation.tolerance_band_pct")

    def test_rule_14_band_basis(self):
        self.assert_reject(lambda d: d["deviation"].update(band_basis="unknown"), "deviation.band_basis")

    def test_rule_15_excess_charge(self):
        self.assert_reject(
            lambda d: d["deviation"]["excess_charge"].update(formula="quadratic"),
            "deviation.excess_charge.formula",
        )
        self.assert_reject(
            lambda d: d["deviation"]["excess_charge"].update(coefficient=-1.0),
            "deviation.excess_charge.coefficient",
        )
        self.assert_reject(
            lambda d: d["deviation"]["excess_charge"].update(reference_price="spot"),
            "deviation.excess_charge.reference_price",
        )

    def test_rule_16_maintenance(self):
        def mutate(d):
            d["station"]["maintenance"].append(
                {
                    "start": "2026-12-07 00:00",
                    "end": "2026-12-05 00:00",
                    "derated_mw": 1.0,
                    "source": "占位规则，待核对",
                }
            )
        self.assert_reject(mutate, "station.maintenance[0].start")

    def test_rule_17_curtailment_priority(self):
        self.assert_reject(
            lambda d: d["station"]["curtailment_priority"][0].update(type="hydro"),
            "station.curtailment_priority[0].type",
        )
        self.assert_reject(
            lambda d: d["station"]["curtailment_priority"][0].update(priority=-1),
            "station.curtailment_priority[0].priority",
        )

    def test_rule_18_uncertainty_factors(self):
        self.assert_reject(
            lambda d: d["uncertainty"].update(steep_segment_factor=1.5),
            "uncertainty.steep_segment_factor",
        )
        self.assert_reject(lambda d: d["uncertainty"].update(k_cap=0.01), "uncertainty.k_cap")

    def test_rule_19_evening_ramp_window(self):
        self.assert_reject(
            lambda d: d["risk_flags"].update(evening_ramp_window="17:99-21:00"),
            "risk_flags.evening_ramp_window",
        )

    def test_rule_20_source_notes_on_every_leaf(self):
        self.assert_reject(lambda d: d.pop("format_version__source_notes"), "format_version")

    # ---------- 正常加载与结构 ----------
    def test_load_all_fields_present(self):
        rb, _ = self.load_variant()
        rb.validate()
        for key in (
            "format_version", "market", "rulebook_version", "effective_date", "status",
            "source", "source_notes", "time_segments", "declaration", "deviation",
            "station", "uncertainty", "load_index", "risk_flags", "disclaimer",
        ):
            self.assertIn(key, rb.data)
        self.assertEqual(rb.market, "shanxi")
        self.assertEqual(rb.rulebook_version, "shanxi-placeholder-v1")
        self.assertEqual(rb.status if hasattr(rb, "status") else rb.data["status"], "placeholder")
        self.assertEqual(rb["declaration"]["deadline"], "D-1 10:30")

    def test_point_map_expands_to_96_indexed_points(self):
        rb, _ = self.load_variant()
        rows = rb["time_segments"]["point_map"]
        self.assertEqual(len(rows), 12)
        self.assertEqual(sum(len(row) for row in rows), 96)
        flat = [code for row in rows for code in row]
        positions = {}
        for index, code in enumerate(flat):
            positions.setdefault(code, []).append(index)
        self.assertEqual(sorted(i for idx in positions.values() for i in idx), list(range(96)))
        self.assertEqual(flat[0], "deep_valley")
        self.assertEqual(flat[95], "flat")
        self.assertEqual(positions["sharp_peak"], list(range(76, 84)))

    def test_non_shanxi_rejected(self):
        with self.assertRaises(rulebook.RulebookError) as ctx:
            rulebook.load("shandong", path=FIXTURE, today=TODAY)
        message = str(ctx.exception)
        self.assertIn("shandong", message)
        self.assertIn("shanxi", message)

    def test_future_effective_date_reports_gap(self):
        rb, _ = self.load_variant(lambda d: d.update(effective_date="2027-01-01"), today=TODAY)
        self.assertIn("规则未生效", rb.rulebook_gaps)
        self.assertFalse(rb.check_effective("2026-12-04")["effective"])
        self.assertEqual(rb.check_effective("2026-12-04")["rulebook_gaps"], ["规则未生效"])
        self.assertTrue(rb.check_effective("2027-02-01")["effective"])
        self.assertIn("规则未生效", rb.to_dict()["rulebook_gaps"])

    def test_content_hash_stability(self):
        rb1, path = self.load_variant()
        rb2, _ = self.load_variant()
        self.assertEqual(rb1.content_hash, rb2.content_hash)
        self.assertEqual(rb1.content_hash, hashlib.sha256(path.read_bytes()).hexdigest()[:12])
        rb3, _ = self.load_variant(extra="\n")
        self.assertNotEqual(rb1.content_hash, rb3.content_hash)

    def test_diff_reports_field_old_new(self):
        old = fixture_data()
        new = fixture_data()
        new["deviation"]["tolerance_band_pct"] = 8.0
        new["station"]["curtailment_priority"][1]["priority"] = 3
        changes = rulebook.diff(old, new)
        self.assertEqual(
            changes,
            [
                {"field": "deviation.tolerance_band_pct", "old": 5.0, "new": 8.0},
                {"field": "station.curtailment_priority[1].priority", "old": 2, "new": 3},
            ],
        )
        self.assertEqual(rulebook.diff(old, fixture_data()), [])

    def test_diff_accepts_rulebook_objects(self):
        rb1, _ = self.load_variant()
        rb2, _ = self.load_variant(lambda d: d.update(rulebook_version="shanxi-placeholder-v2"))
        self.assertEqual(
            rulebook.diff(rb1, rb2),
            [{"field": "rulebook_version", "old": "shanxi-placeholder-v1", "new": "shanxi-placeholder-v2"}],
        )


if __name__ == "__main__":
    unittest.main()
