"""
MEMEX2.0 daemon 端到端测试

用临时 vault + 临时 qdrant，drop 一个真实小 md 进 00_Inbox，
验证 watchdog 触发 → 解析 → 索引 → 笔记生成全链路。

注：本测试需要 watchdog 已安装；未装则跳过监听部分，仅测 backfill。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


def _make_config(tmpdir: str) -> dict:
    with open(PROJECT_ROOT / "config.json", "r", encoding="utf-8") as f:
        cfg = json.load(f)
    cfg = json.loads(json.dumps(cfg))
    cfg["system_config"]["base_workspace"] = tmpdir
    cfg["vault"]["path"] = os.path.join(tmpdir, "vault")
    cfg["raw_store"]["path"] = os.path.join(tmpdir, "raw_store")
    return cfg


class TestDaemonBackfill(unittest.TestCase):
    """--once backfill 模式：扫 00_Inbox 未注册文件入库。"""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="memex_daemon_")
        cls.cfg = _make_config(cls.tmpdir)
        # 找一个真实小 md
        cls.sample = None
        for p in (PROJECT_ROOT / "Archive").glob("*.md"):
            if p.stat().st_size < 30000:
                cls.sample = str(p)
                break

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def test_backfill(self):
        if not self.sample:
            self.skipTest("Archive 无小 md 样本")
        # 拷样本进 vault/00_Inbox
        inbox = os.path.join(self.cfg["vault"]["path"], "00_Inbox")
        os.makedirs(inbox, exist_ok=True)
        target = os.path.join(inbox, os.path.basename(self.sample))
        shutil.copy2(self.sample, target)

        from memex.daemon import VaultWatcher
        watcher = VaultWatcher(self.cfg)
        try:
            n = watcher.backfill()
            self.assertGreaterEqual(n, 1, "backfill 应至少处理 1 个文件")
            # 验证索引可查：MetadataIndex 有该文档
            # 按 filename 找
            from memex.index.metadata import MetadataIndex
            mi = MetadataIndex(self.cfg)
            hits = mi.search_by_filename(os.path.basename(self.sample)[:8])
            self.assertGreater(len(hits), 0, "SQLite 应能查到该文档")
            # 验证笔记生成
            from memex.export import obsidian as ob
            # 找生成笔记
            src_dir = os.path.join(self.cfg["vault"]["path"], "20_Sources")
            notes = []
            for root, _, files in os.walk(src_dir):
                for f in files:
                    if f.endswith(".md"):
                        notes.append(os.path.join(root, f))
            self.assertGreater(len(notes), 0, "应生成源笔记")
            # 笔记含 frontmatter + 相对链接
            content = open(notes[0], encoding="utf-8").read()
            self.assertIn("source_path:", content)
            self.assertIn("00_Inbox/", content)
            mi.close()
        finally:
            watcher.stop()


class TestDaemonDebounce(unittest.TestCase):
    """watchdog 监听 + debounce（需 watchdog 已装）。"""

    @classmethod
    def setUpClass(cls):
        try:
            import watchdog  # noqa
            cls.watchdog_ok = True
        except ImportError:
            cls.watchdog_ok = False
        cls.tmpdir = tempfile.mkdtemp(prefix="memex_dw_")
        cls.cfg = _make_config(cls.tmpdir)
        cls.sample = None
        for p in (PROJECT_ROOT / "Archive").glob("*.md"):
            if p.stat().st_size < 30000:
                cls.sample = str(p)
                break

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def test_watch_and_process(self):
        if not self.watchdog_ok:
            self.skipTest("watchdog 未安装，跳过监听测试")
        if not self.sample:
            self.skipTest("Archive 无小 md 样本")

        from memex.daemon import VaultWatcher
        watcher = VaultWatcher(self.cfg)
        inbox = os.path.join(self.cfg["vault"]["path"], "00_Inbox")
        os.makedirs(inbox, exist_ok=True)
        # 启动监听（不调 run 阻塞，直接 start 起后台 worker + idle 线程，
        # 但 watchdog Observer 需手动 start）
        try:
            from watchdog.observers import Observer
            observer = Observer()
            observer.schedule(watcher._debouncer, inbox, recursive=False)
            observer.start()
            watcher.start()
            # drop 文件
            target = os.path.join(inbox, "daemon_watch_test.md")
            shutil.copy2(self.sample, target)
            # 等 debounce(2s) + idle 推进(10s周期) + 处理（bge 加载 ~5s）+ 余量
            deadline = time.time() + 60
            ok = False
            while time.time() < deadline:
                time.sleep(2)
                from memex.index.metadata import MetadataIndex
                mi = MetadataIndex(self.cfg)
                hits = mi.search_by_filename("daemon_watch_test")
                mi.close()
                if hits:
                    ok = True
                    break
            self.assertTrue(ok, "watchdog 应在 60s 内触发入库")
            # 验证笔记生成
            src_dir = os.path.join(self.cfg["vault"]["path"], "20_Sources")
            notes = []
            for root, _, files in os.walk(src_dir):
                for f in files:
                    if f.endswith(".md"):
                        notes.append(os.path.join(root, f))
            self.assertGreater(len(notes), 0, "应生成源笔记")
        finally:
            try:
                observer.stop()
                observer.join(timeout=3)
            except Exception:
                pass
            watcher.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
