"""get_rulebook 工具离线测试：全部经模块级可注入路径加载 fixture，零网络、零额度。"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from tianji_power_mcp import rulebook, server as srv

FIXTURE = Path(__file__).parent / "fixtures" / "rulebook_shanxi_fixture.json"
GOLDEN = Path(__file__).parent / "fixtures" / "get_rulebook_shanxi.golden.json"
TODAY = "2026-12-04"


class GetRulebookTest(unittest.TestCase):
    def setUp(self):
        self.original_path = srv.RULEBOOK_PATH
        self.original_today = srv.RULEBOOK_TODAY
        srv.RULEBOOK_PATH = str(FIXTURE)
        srv.RULEBOOK_TODAY = TODAY

    def tearDown(self):
        srv.RULEBOOK_PATH = self.original_path
        srv.RULEBOOK_TODAY = self.original_today

    def variant_path(self, mutate=None) -> str:
        data = json.loads(FIXTURE.read_text(encoding="utf-8"))
        if mutate is not None:
            mutate(data)
        tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmpdir, True)
        path = Path(tmpdir) / "rulebook.json"
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return str(path)

    def test_registered_as_mcp_tool(self):
        tools = asyncio.run(srv.server.list_tools())
        tool = next((item for item in tools if item.name == "get_rulebook"), None)
        self.assertIsNotNone(tool)
        self.assertIn("占位规则", tool.description)
        self.assertIn("零额度", tool.description)

    def test_golden_output_stable(self):
        out = srv.get_rulebook()
        serialized = json.dumps(out, ensure_ascii=False, indent=2) + "\n"
        self.assertEqual(serialized, GOLDEN.read_text(encoding="utf-8"))

    def test_success_fields_and_placeholder_marker(self):
        out = srv.get_rulebook()
        self.assertTrue(out["ok"])
        for field in (
            "source",
            "disclaimer",
            "rulebook_version",
            "content_hash",
            "effective_date",
            "status",
            "time_segments",
            "declaration",
            "deviation",
            "station",
            "uncertainty",
            "source_notes",
            "rulebook_gaps",
            "load_errors",
        ):
            self.assertIn(field, out)
        self.assertEqual(out["status"], "placeholder")
        self.assertIn("占位", out["source"])
        self.assertIn("不可用于正式申报", out["disclaimer"])
        self.assertIn("非功率预测", out["disclaimer"])
        self.assertIn("规则为占位，待核对", out["rulebook_gaps"])
        self.assertEqual(out["load_errors"], [])

    def test_full_96_point_table(self):
        segments = srv.get_rulebook()["time_segments"]
        flat = [code for row in segments["point_map"] for code in row]
        self.assertEqual(len(flat), 96)
        self.assertEqual(segments["points_per_day"], 96)
        self.assertEqual(segments["resolution_minutes"], 15)
        self.assertTrue(all(code in segments["segment_codes"] for code in flat))

    def test_source_notes_per_field(self):
        notes = srv.get_rulebook()["source_notes"]
        for field in ("time_segments.point_map", "declaration.deadline", "deviation.tolerance_band_pct"):
            self.assertIn(field, notes)
        self.assertIn("(root)", notes)

    def test_zero_quota_never_touches_client(self):
        original = srv._client

        def forbidden():
            raise AssertionError("get_rulebook 不得创建客户端或取数")

        srv._client = forbidden  # type: ignore[assignment]
        try:
            out = srv.get_rulebook()
        finally:
            srv._client = original  # type: ignore[assignment]
        self.assertTrue(out["ok"])
        self.assertEqual(out["api"]["calls_used"], 0)
        self.assertEqual(out["api"]["calls_total"], 0)
        self.assertEqual(out["api"]["mode"], "local_rulebook")

    def test_unsupported_market_error(self):
        out = srv.get_rulebook("hebei")
        self.assertFalse(out["ok"])
        self.assertIn("hebei", out["error"])
        self.assertIn("shanxi", out["error"])
        self.assertEqual(out["supported_markets"], ["shanxi"])
        self.assertEqual(out["load_errors"], [out["error"]])

    def test_invalid_rulebook_fail_fast_with_field_path(self):
        srv.RULEBOOK_PATH = self.variant_path(lambda d: d.update(rulebook_version=""))
        out = srv.get_rulebook()
        self.assertFalse(out["ok"])
        self.assertIn("field=rulebook_version:", out["error"])
        self.assertIn("field=rulebook_version:", out["load_errors"][0])

    def test_missing_file_error(self):
        srv.RULEBOOK_PATH = str(Path(tempfile.gettempdir()) / "rulebook-not-exists-0.6.0.json")
        out = srv.get_rulebook()
        self.assertFalse(out["ok"])
        self.assertIn("rulebook 文件不存在", out["error"])

    def test_effective_gap_injectable_date(self):
        srv.RULEBOOK_TODAY = "2026-11-30"
        out = srv.get_rulebook()
        self.assertTrue(out["ok"])
        self.assertIn("规则未生效", out["rulebook_gaps"])
        self.assertIn("规则为占位，待核对", out["rulebook_gaps"])

    def test_engine_to_dict_alignment(self):
        out = srv.get_rulebook()
        rb = rulebook.load("shanxi", path=str(FIXTURE), today=TODAY)
        canonical = rb.to_dict()
        self.assertEqual(set(canonical), set(out["data"]))
        self.assertEqual(out["data"]["rulebook_version"], canonical["rulebook_version"])
        self.assertEqual(out["content_hash"], canonical["content_hash"])
        self.assertEqual(out["data"]["content_hash"], out["content_hash"])


if __name__ == "__main__":
    unittest.main()
