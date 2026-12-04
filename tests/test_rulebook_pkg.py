"""规则随包分发的离线测试：包内默认路径、双副本字节一致、仓库回退与模拟安装。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tianji_power_mcp import rulebook

ROOT = Path(__file__).resolve().parents[1]
REPO_DIR = ROOT / "rules" / "shanxi"
PKG_DIR = ROOT / "src" / "tianji_power_mcp"
REPO_JSON = REPO_DIR / "rulebook.json"
PKG_JSON = PKG_DIR / "rules" / "shanxi" / "rulebook.json"
TODAY = "2026-12-04"


class RulebookPackagingTest(unittest.TestCase):
    def test_package_copy_exists_and_is_default_path(self):
        """运行环境的默认路径须指向包内副本（源码树里也是包内优先）。"""
        self.assertTrue(REPO_JSON.is_file())
        self.assertTrue(PKG_JSON.is_file())
        self.assertEqual(rulebook.resolve_default_path(PKG_DIR), PKG_JSON)
        self.assertEqual(rulebook.DEFAULT_PATH, PKG_JSON)

    def test_default_load_reads_package_copy(self):
        rb = rulebook.load("shanxi", today=TODAY)
        rb.validate()
        self.assertEqual(Path(rb.source_path), PKG_JSON)
        self.assertEqual(rb.content_hash, hashlib.sha256(PKG_JSON.read_bytes()).hexdigest()[:12])
        self.assertEqual(rb.market, "shanxi")

    def test_two_copies_byte_identical_and_hash_stable(self):
        """content_hash 基于文件字节：两处必须字节一致，否则环境间 hash 漂移。"""
        self.assertEqual(REPO_JSON.read_bytes(), PKG_JSON.read_bytes())
        repo_rb = rulebook.load("shanxi", path=REPO_JSON, today=TODAY)
        pkg_rb = rulebook.load("shanxi", path=PKG_JSON, today=TODAY)
        self.assertEqual(repo_rb.content_hash, pkg_rb.content_hash)
        self.assertEqual(repo_rb.to_dict(), pkg_rb.to_dict())

    def test_resolver_falls_back_to_repo_root(self):
        """包内副本缺失（如源码/CI 旧布局）时回退仓库根同名文件。"""
        with tempfile.TemporaryDirectory() as td:
            pkg_dir = Path(td) / "src" / "tianji_power_mcp"
            pkg_dir.mkdir(parents=True)
            self.assertFalse((pkg_dir / "rules" / "shanxi" / "rulebook.json").exists())
            fallback = Path(td) / "rules" / "shanxi" / "rulebook.json"
            fallback.parent.mkdir(parents=True)
            fallback.write_bytes(REPO_JSON.read_bytes())
            self.assertEqual(rulebook.resolve_default_path(pkg_dir), fallback)

    def test_repo_root_copy_still_loadable_via_fallback(self):
        """仓库默认路径加载行为保留：回退分支加载成功且 hash 与包内一致。"""
        with tempfile.TemporaryDirectory() as td:
            pkg_dir = Path(td) / "src" / "tianji_power_mcp"
            pkg_dir.mkdir(parents=True)
            fallback = Path(td) / "rules" / "shanxi" / "rulebook.json"
            fallback.parent.mkdir(parents=True)
            fallback.write_bytes(REPO_JSON.read_bytes())
            rb = rulebook.load("shanxi", path=rulebook.resolve_default_path(pkg_dir), today=TODAY)
            rb.validate()
            self.assertEqual(Path(rb.source_path), fallback)
            self.assertEqual(rb.content_hash, rulebook.load("shanxi", path=PKG_JSON, today=TODAY).content_hash)

    def test_resolver_prefers_package_copy_over_repo_root(self):
        """两处都在时优先包内，仓库根那份即使内容不同也不影响默认路径。"""
        with tempfile.TemporaryDirectory() as td:
            pkg_dir = Path(td) / "site-packages" / "tianji_power_mcp"
            pkg_copy = pkg_dir / "rules" / "shanxi" / "rulebook.json"
            pkg_copy.parent.mkdir(parents=True)
            pkg_copy.write_bytes(PKG_JSON.read_bytes())
            repo_copy = Path(td) / "rules" / "shanxi" / "rulebook.json"
            repo_copy.parent.mkdir(parents=True)
            repo_copy.write_text("{}", encoding="utf-8")
            target = rulebook.resolve_default_path(pkg_dir)
            self.assertEqual(target, pkg_copy)
            self.assertEqual(rulebook.load("shanxi", path=target, today=TODAY).content_hash,
                             hashlib.sha256(pkg_copy.read_bytes()).hexdigest()[:12])

    def test_simulated_non_editable_install_loads_rulebook(self):
        """子进程模拟非 editable 安装：站点包内加载成功，不再「文件不存在」。"""
        with tempfile.TemporaryDirectory() as td:
            site_packages = Path(td) / "site-packages"
            fake_pkg = site_packages / "tianji_power_mcp"
            shutil.copytree(
                PKG_DIR,
                fake_pkg,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            env = dict(os.environ)
            env["PYTHONPATH"] = str(site_packages)
            code = (
                "import json, tianji_power_mcp.rulebook as r;"
                "rb = r.load('shanxi');"
                "print(json.dumps({'default': str(r.DEFAULT_PATH),"
                "'source': rb.source_path, 'hash': rb.content_hash}))"
            )
            proc = subprocess.run(
                [sys.executable, "-c", code], cwd=td, env=env, capture_output=True, text=True
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            expected = (fake_pkg / "rules" / "shanxi" / "rulebook.json").resolve()
            self.assertEqual(Path(payload["default"]).resolve(), expected)
            self.assertEqual(Path(payload["source"]).resolve(), expected)
            self.assertEqual(payload["hash"], hashlib.sha256(PKG_JSON.read_bytes()).hexdigest()[:12])


if __name__ == "__main__":
    unittest.main()
