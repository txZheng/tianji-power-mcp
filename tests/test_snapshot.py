"""起报快照归档（设计 4.2）：纯本地 unittest，零网络、零额度。

用临时目录注入 cache_store / snapshot_store，模拟 05:00/17:00 起报翻页。
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from tianji_power_mcp.client import SNAPSHOT_DIR, Series, TianjiClient, load_snapshot
from tianji_power_mcp.config import RUNTIME_ROOT, Settings
from tianji_power_mcp.window import CST, iso, rolling_window

SETTINGS = Settings(api_key="test-key", subscription_id="test-sub", max_calls=5)
LOCATION = "112.55,37.87"
LOC_KEY = "112.5500,37.8700"
KEY = (LOC_KEY, "1h")  # 与 series_for_window 内的规范化键一致
T_RES = "1h"
INIT1 = "2026-11-18T20:00+08:00"
INIT2 = "2026-11-19T08:00+08:00"
INIT3 = "2026-11-19T20:00+08:00"
INIT4 = "2026-11-20T08:00+08:00"
INIT5 = "2026-11-20T20:00+08:00"


def make_series(run_init: str, value: float, rows: int = 3) -> Series:
    start = datetime.fromisoformat(run_init)
    data = [
        {"time": iso(start + timedelta(hours=i + 1)), "ws100m": value, "ssrd": value}
        for i in range(rows)
    ]
    return Series(
        rows=data,
        units={"ws100m": "m/s", "ssrd": "W/m2"},
        fields=["ws100m", "ssrd"],
        time_init=run_init,
        dataset_rows=rows,
        fcst_days=1,
    )


def fake_api(run_init: str):
    """模拟响应：从 run_init+1h 起 days*24 行；绝不触网。"""
    requests: list[int] = []

    def request(params):
        days = int(params["fcst_days"])
        requests.append(days)
        fields = str(params["fields"]).split(",")
        moment = datetime.fromisoformat(run_init)
        rows = [
            {"time": iso(moment + timedelta(hours=i + 1)), **{code: 1.0 for code in fields}}
            for i in range(days * 24)
        ]
        return {
            "code": 200,
            "data": {
                "time_init": run_init,
                "units": {code: "u" for code in fields},
                "data": rows,
            },
        }

    request.requests = requests  # type: ignore[attr-defined]
    return request


class SnapshotTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tianji-snapshot-"))
        self.client = self._client()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _client(self, settings=SETTINGS, now=None) -> TianjiClient:
        return TianjiClient(
            settings,
            now_fn=lambda: now or datetime(2026, 11, 19, 15, 0, tzinfo=CST),
            denied_store=self.tmp / "denied.json",
            usage_store=self.tmp / "usage.jsonl",
            cache_store=self.tmp / "cache",
            snapshot_store=self.tmp / "snapshots",
        )

    def _group(self) -> Path:
        return self.tmp / "snapshots" / f"{LOC_KEY.replace(',', '_')}_1h"

    def _main(self) -> Path:
        return self.tmp / "cache" / f"{LOC_KEY.replace(',', '_')}_1h.json"

    def _write_runs(self, *runs) -> None:
        for run_init, value in runs:
            self.client._save_disk(KEY, make_series(run_init, value))

    # ---------- 归档与淘汰 ----------

    def test_default_dir_anchored_to_runtime_root(self):
        self.assertEqual(SNAPSHOT_DIR, RUNTIME_ROOT / ".runtime" / "snapshots")

    def test_first_write_does_not_archive(self):
        self.client._save_disk(KEY, make_series(INIT1, 1.0))
        self.assertFalse(self._group().exists())

    def test_rollover_archives_previous_run(self):
        self._write_runs((INIT1, 1.0), (INIT2, 2.0))
        archived = self._group() / f"{INIT1}.json"
        self.assertTrue(archived.is_file())
        old = json.loads(archived.read_text(encoding="utf-8"))
        self.assertEqual(old["run_time_init"], INIT1)
        self.assertEqual(old["rows"][0]["ws100m"], 1.0)
        self.assertIn("archived_at", old)
        self.assertNotIn("api_key", archived.read_text(encoding="utf-8"))
        current = json.loads(self._main().read_text(encoding="utf-8"))
        self.assertEqual(current["run_time_init"], INIT2)
        self.assertEqual(current["rows"][0]["ws100m"], 2.0)

    def test_same_run_overwrite_does_not_archive(self):
        self._write_runs((INIT1, 1.0), (INIT1, 9.0))
        self.assertFalse(self._group().exists())

    def test_keeps_only_last_two(self):
        # 最新一期留在主缓存；归档的是前 4 次翻页中被覆盖的 INIT1..INIT4
        self._write_runs((INIT1, 1.0), (INIT2, 2.0), (INIT3, 3.0), (INIT4, 4.0))
        names = sorted(p.name for p in self._group().glob("*.json"))
        self.assertEqual(names, sorted([f"{INIT2}.json", f"{INIT3}.json"]))
        survivor = json.loads((self._group() / f"{INIT3}.json").read_text(encoding="utf-8"))
        self.assertEqual(survivor["rows"][0]["ws100m"], 3.0)

    def test_retention_is_configurable(self):
        with patch.dict(os.environ, {"TJW_SNAPSHOT_MAX": "3"}):
            self._write_runs(
                (INIT1, 1.0), (INIT2, 2.0), (INIT3, 3.0), (INIT4, 4.0), (INIT5, 5.0)
            )
        names = sorted(p.name for p in self._group().glob("*.json"))
        self.assertEqual(names, sorted(f"{run}.json" for run in (INIT2, INIT3, INIT4)))

    # ---------- 主缓存语义不变 ----------

    def test_main_cache_still_only_latest(self):
        self._write_runs((INIT1, 1.0), (INIT2, 2.0))
        latest = self.client._load_disk(KEY, datetime.fromisoformat(INIT2))
        self.assertIsNotNone(latest)
        self.assertEqual(latest.time_init, INIT2)
        self.assertEqual(latest.rows[0]["ws100m"], 2.0)
        self.assertIsNone(self.client._load_disk(KEY, datetime.fromisoformat(INIT1)))

    def test_fetch_flip_archives_with_no_extra_request(self):
        before = self._client(now=datetime(2026, 11, 19, 15, 0, tzinfo=CST))
        before._request = fake_api(INIT1)  # type: ignore[method-assign]
        before.series_for_window(LOCATION, rolling_window(12, before._now()))
        self.assertEqual(before.calls, 1)

        after = self._client(now=datetime(2026, 11, 19, 18, 0, tzinfo=CST))
        api2 = fake_api(INIT2)
        after._request = api2  # type: ignore[method-assign]
        after.series_for_window(LOCATION, rolling_window(12, after._now()))
        self.assertEqual(after.calls, 1, "翻页后取新一期，不应重复取旧期")
        self.assertEqual(len(api2.requests), 1)
        self.assertTrue((self._group() / f"{INIT1}.json").is_file())

        restart = self._client(now=datetime(2026, 11, 19, 18, 0, tzinfo=CST))
        restart._request = fake_api(INIT2)  # type: ignore[method-assign]
        restart.series_for_window(LOCATION, rolling_window(12, restart._now()))
        self.assertEqual(restart.calls, 0, "同起报的后续进程仍命中主缓存")

    # ---------- 只读读取 ----------

    def test_load_snapshot_hit_and_miss(self):
        self._write_runs((INIT1, 1.0), (INIT2, 2.0))
        data = load_snapshot(LOCATION, T_RES, INIT1, snapshot_dir=self.tmp / "snapshots")
        self.assertIsNotNone(data)
        self.assertEqual(data["run_time_init"], INIT1)
        self.assertEqual(data["rows"][0]["ws100m"], 1.0)
        self.assertEqual(
            self.client.load_snapshot(LOCATION, T_RES, INIT1)["rows"][0]["ws100m"], 1.0
        )
        self.assertIsNone(load_snapshot(LOCATION, T_RES, INIT3, snapshot_dir=self.tmp / "snapshots"))
        self.assertIsNone(load_snapshot("113.00,40.00", T_RES, INIT1, snapshot_dir=self.tmp / "snapshots"))
        self.assertIsNone(self.client.load_snapshot(LOCATION, T_RES, INIT3))
        self.assertIsNone(load_snapshot(LOCATION, T_RES, "", snapshot_dir=self.tmp / "snapshots"))

    def test_load_snapshot_rejects_expired_and_corrupt(self):
        self._write_runs((INIT1, 1.0), (INIT2, 2.0))
        archived = self._group() / f"{INIT1}.json"
        payload = json.loads(archived.read_text(encoding="utf-8"))
        stale = dict(payload, saved_at=time.time() - 86401)
        archived.write_text(json.dumps(stale), encoding="utf-8")
        self.assertIsNone(load_snapshot(LOCATION, T_RES, INIT1, snapshot_dir=self.tmp / "snapshots"))
        archived.write_text("{not-json", encoding="utf-8")
        self.assertIsNone(self.client.load_snapshot(LOCATION, T_RES, INIT1))

    def test_load_snapshot_disabled_with_disk_cache(self):
        self._write_runs((INIT1, 1.0), (INIT2, 2.0))
        with patch.dict(os.environ, {"TJW_DISK_CACHE": "0"}):
            self.assertIsNone(
                load_snapshot(LOCATION, T_RES, INIT1, snapshot_dir=self.tmp / "snapshots")
            )
        off = self._client(dataclasses.replace(SETTINGS, disk_cache=False))
        self.assertIsNone(off.load_snapshot(LOCATION, T_RES, INIT1))

    # ---------- 原子性 ----------

    def test_archive_leaves_no_temp_file(self):
        self._write_runs((INIT1, 1.0), (INIT2, 2.0))
        files = sorted(p.name for p in self._group().iterdir() if p.is_file())
        self.assertEqual(files, [f"{INIT1}.json"], "只应有完整的快照文件，不留半写临时文件")
        self.assertEqual(
            json.loads((self._group() / f"{INIT1}.json").read_text(encoding="utf-8"))[
                "run_time_init"
            ],
            INIT1,
        )

    def test_failed_replace_leaves_no_partial_file(self):
        self._write_runs((INIT1, 1.0))
        real_replace = os.replace

        def fail_on_snapshot(src, dst):
            if "snapshots" in str(dst):
                raise OSError("simulated replace failure")
            return real_replace(src, dst)

        with patch("tianji_power_mcp.client.os.replace", side_effect=fail_on_snapshot):
            self._write_runs((INIT2, 2.0))
        files = [p.name for p in self._group().iterdir() if p.is_file()]
        self.assertEqual(files, [], "归档失败时不得留半写文件或临时文件")
        self.assertEqual(
            json.loads(self._main().read_text(encoding="utf-8"))["run_time_init"],
            INIT2,
            "归档失败不应阻断主缓存写入",
        )


if __name__ == "__main__":
    unittest.main()
