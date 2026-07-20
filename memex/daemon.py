"""
MEMEX2.0 vault 监听守护进程

watchdog 监听 vault/00_Inbox/，文件一落盘就自动入库（解析→四路索引→生成笔记）。
轻量启动：只起 Metadata/Keyword/Graph + parsers（~50MB），VectorIndex（bge ~200MB）
惰性加载——首文件入库时才加载，空闲 N 分钟自动卸载。

用法：
    python -m memex.daemon            # 常驻监听
    python -m memex.daemon --once     # 扫一次 00_Inbox 未注册文件后退出（排错/手动触发）
    python -m memex.daemon --check    # 检查依赖与配置后退出
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import queue
import sys
import threading
import time
from pathlib import Path
from datetime import datetime

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from memex.registry import FileRegistry
from memex.worker import JobQueue, AsyncProcessor
from memex.parsers import ParserRegistry
from memex.index.metadata import MetadataIndex
from memex.index.keyword import KeywordIndex
from memex.index.graph import GraphIndex
from memex.export import obsidian as note_generator

try:
    from watchdog.observers import Observer
    from watchdog.events import FileSystemEventHandler, FileCreatedEvent, FileModifiedEvent
    WATCHDOG_AVAILABLE = True
except ImportError:
    WATCHDOG_AVAILABLE = False
    Observer = None
    FileSystemEventHandler = object

logger = logging.getLogger("memex.daemon")


def _setup_logging(log_path: str):
    """配置日志：控制台 + 文件轮转。"""
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    # 控制台
    ch = logging.StreamHandler()
    ch.setFormatter(fmt)
    logger.addHandler(ch)
    # 文件（按大小轮转）
    from logging.handlers import RotatingFileHandler
    fh = RotatingFileHandler(log_path, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)


def _is_ignored(path: str, ignore_patterns) -> bool:
    """是否应忽略该路径（Office 锁文件/临时/.obsidian/40_Queries 等）。

    注意：不 blanket-ignore .md —— 00_Inbox 里的 .md 是用户拖入的源文件，
    应入库；生成的笔记写在 20_Sources/，不在监听的 00_Inbox/ 下，不会误触发。
    """
    name = os.path.basename(path)
    if name.startswith("~$"):
        return True
    if name.endswith(".tmp"):
        return True
    for pat in ignore_patterns:
        if pat and pat in path:
            return True
    return False


class _DebounceQueue(FileSystemEventHandler):
    """watchdog 事件 → 去重入队（同路径只保留最新）。"""

    def __init__(self, work_queue: queue.Queue, ignore_patterns, debounce: float):
        super().__init__()
        self.queue = work_queue
        self.ignore_patterns = ignore_patterns
        self.debounce = debounce
        self._pending = {}  # path → last_event_time
        self._lock = threading.Lock()

    def _handle(self, path: str):
        if not path or not os.path.isfile(path):
            return
        if _is_ignored(path, self.ignore_patterns):
            return
        with self._lock:
            self._pending[path] = time.time()

    def on_created(self, event):
        if not event.is_directory:
            self._handle(event.src_path)

    def on_modified(self, event):
        if not event.is_directory:
            self._handle(event.src_path)

    def on_moved(self, event):
        # 重命名进来的也算（如下载工具先写 .tmp 再改名）
        if not event.is_directory:
            self._handle(event.dest_path)

    def flush_due(self):
        """取出 debounce 时间已到、且文件大小稳定的路径。"""
        now = time.time()
        ready = []
        with self._lock:
            for path, t in list(self._pending.items()):
                if now - t < self.debounce:
                    continue
                # 检查文件大小是否稳定（连续两次相同）
                try:
                    s1 = os.path.getsize(path)
                except OSError:
                    del self._pending[path]
                    continue
                if s1 == 0:
                    continue
                # 大小非 0 即认为可处理（更严格的稳定判断可加二次 stat）
                ready.append(path)
                del self._pending[path]
        return ready


class VaultWatcher:
    """vault 监听守护：轻量 + bge 惰性 + 串行队列。"""

    def __init__(self, config: dict, vault_root: str = None,
                 idle_unload_minutes: int = 15):
        self.config = config
        sys_cfg = config.get("system_config", {})
        base = sys_cfg.get("base_workspace", str(PROJECT_ROOT))
        self.base = base
        self.vault_root = vault_root or config.get("vault", {}).get("path", os.path.join(base, "vault"))
        self.drop_zone = config.get("vault", {}).get("drop_zone", "00_Inbox")
        self.debounce = float(config.get("vault", {}).get("debounce_seconds", 2))
        self.ignore_patterns = config.get("vault", {}).get("ignore_patterns",
                                                            [".obsidian", "~$", ".tmp", "40_Queries"])
        self.idle_unload_seconds = idle_unload_minutes * 60

        # 轻量索引（不加载 bge）
        self.registry = FileRegistry(config)
        self.job_queue = JobQueue(config)
        self.parser_registry = ParserRegistry(config)
        self.mi = MetadataIndex(config)
        self.ki = KeywordIndex(config)
        self.gi = GraphIndex(config)
        self.processor = AsyncProcessor(
            self.registry, self.job_queue, self.parser_registry,
            vector_index=None,  # 惰性
            metadata_index=self.mi, keyword_index=self.ki, graph_index=self.gi,
        )
        self.processor.attach_note_generator(note_generator, self.vault_root)
        # 注入惰性 VectorIndex 工厂：_index_document 时按需加载 bge
        self.processor.attach_vector_index_factory(self._make_vector_index_factory())

        self._vi = None
        self._vi_last_used = 0.0
        self._vi_lock = threading.Lock()
        self._work_queue: queue.Queue = queue.Queue()
        self._debouncer = _DebounceQueue(self._work_queue, self.ignore_patterns, self.debounce)
        self._running = False
        self._worker_thread = None
        self._idle_thread = None

    # ── bge 惰性加载 ──────────────────────────────────────────

    def _make_vector_index_factory(self):
        """返回一个无参可调用，加载 VectorIndex 并同步 idle 计时。"""
        def _factory():
            vi = self._get_vector_index()
            return vi
        return _factory

    def _get_vector_index(self):
        """惰性加载 VectorIndex（首文件时加载，之后保留）。"""
        with self._vi_lock:
            if self._vi is None:
                logger.info("惰性加载 VectorIndex（bge ~5s）...")
                from memex.index.vector import VectorIndex
                self._vi = VectorIndex(self.config)
                # 同步给 processor（_index_document 直接用 self._vector_index）
                self.processor._vector_index = self._vi
                logger.info("VectorIndex 就绪")
            self._vi_last_used = time.time()
            return self._vi

    def _maybe_unload_vector_index(self):
        """空闲超时卸载 bge 回收内存。"""
        with self._vi_lock:
            if self._vi is None:
                return
            if time.time() - self._vi_last_used > self.idle_unload_seconds:
                try:
                    self._vi.close()
                    logger.info("VectorIndex 空闲卸载（释放 ~200MB）")
                except Exception:
                    pass
                self._vi = None
                self.processor._vector_index = None

    # ── 单文件处理 ────────────────────────────────────────────

    def _process_one(self, file_path: str):
        """处理单个文件：注册 → 解析 → 索引 → 笔记（带 300s 超时）。

        返回 True 表示成功处理（含索引），False/None 表示跳过或失败。
        """
        try:
            doc = self.registry.register_inplace(file_path)
        except ValueError:
            # 重复文件，静默跳过
            logger.info(f"跳过（已存在）：{os.path.basename(file_path)}")
            return False
        except Exception as e:
            logger.error(f"注册失败 {file_path}: {e}")
            self._write_error(file_path, f"注册失败: {e}")
            return False

        # 单文件超时保护（300s）
        result_box = {}
        def _work():
            result_box["ok"] = self.processor.process_file(doc)
        th = threading.Thread(target=_work, daemon=True)
        th.start()
        th.join(timeout=300)
        if th.is_alive():
            logger.error(f"超时跳过(>300s): {os.path.basename(file_path)}")
            self._write_error(file_path, "timeout_300s")
            from memex.models import DocStatus
            self.registry.update_status(doc.doc_id, DocStatus.FAILED, error_message="timeout_300s")
            return False
        if result_box.get("ok"):
            logger.info(f"已入库: {os.path.basename(file_path)} → {doc.metadata.get('domain')}")
            return True
        else:
            logger.error(f"入库失败: {os.path.basename(file_path)}")
            self._write_error(file_path, "process_file 返回失败（见 registry）")
            return False

    def _write_error(self, file_path: str, reason: str):
        """失败文件追加写 40_Queries/_errors.md（用户在 Obsidian 可见）。"""
        err_path = os.path.join(self.vault_root, "40_Queries", "_errors.md")
        os.makedirs(os.path.dirname(err_path), exist_ok=True)
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"- {ts} `{os.path.basename(file_path)}` — {reason}\n"
        try:
            with open(err_path, "a", encoding="utf-8") as f:
                f.write(line)
        except Exception:
            pass

    # ── worker 线程（串行消费队列）──────────────────────────────

    def _worker_loop(self):
        """单线程串行处理队列（Qdrant 本地模式不支持并发写）。"""
        while self._running:
            try:
                file_path = self._work_queue.get(timeout=1)
            except queue.Empty:
                continue
            try:
                self._process_one(file_path)
            except Exception as e:
                logger.exception(f"处理异常 {file_path}: {e}")
            finally:
                self._work_queue.task_done()

    def _idle_loop(self):
        """空闲检查线程：卸载 bge + 推进 debounce。"""
        while self._running:
            time.sleep(10)
            try:
                # 推进 debounce 到期的文件入队
                for path in self._debouncer.flush_due():
                    self._work_queue.put(path)
            except Exception:
                pass
            try:
                self._maybe_unload_vector_index()
            except Exception:
                pass

    # ── backfill ──────────────────────────────────────────────

    def backfill(self):
        """扫描 00_Inbox 未注册的非 md 文件，补入库。

        返回成功处理的文件数（重复跳过不计）。
        """
        inbox = os.path.join(self.vault_root, self.drop_zone)
        if not os.path.isdir(inbox):
            return 0
        count = 0
        for name in os.listdir(inbox):
            path = os.path.join(inbox, name)
            if not os.path.isfile(path) or _is_ignored(path, self.ignore_patterns):
                continue
            logger.info(f"backfill: {name}")
            ok = self._process_one(path)
            if ok:
                count += 1
        return count

    # ── 启动 ──────────────────────────────────────────────────

    def start(self):
        self._running = True
        self._worker_thread = threading.Thread(target=self._worker_loop, daemon=True)
        self._idle_thread = threading.Thread(target=self._idle_loop, daemon=True)
        self._worker_thread.start()
        self._idle_thread.start()

    def stop(self):
        self._running = False
        if self._worker_thread:
            self._worker_thread.join(timeout=5)
        if self._idle_thread:
            self._idle_thread.join(timeout=5)
        with self._vi_lock:
            if self._vi is not None:
                try:
                    self._vi.close()
                except Exception:
                    pass

    def run(self):
        """阻塞监听。"""
        inbox = os.path.join(self.vault_root, self.drop_zone)
        os.makedirs(inbox, exist_ok=True)

        if not WATCHDOG_AVAILABLE:
            logger.error("watchdog 未安装，无法监听。pip install watchdog 后重试。")
            logger.info("回退：仅跑一次 backfill。")
            self._running = True
            n = self.backfill()
            logger.info(f"backfill 完成: {n} 个文件")
            return

        self.start()
        observer = Observer()
        observer.schedule(self._debouncer, inbox, recursive=False)
        observer.start()
        logger.info(f"监听中: {inbox}（debounce {self.debounce}s，bge 惰性加载）")
        logger.info(f"vault: {self.vault_root}")
        try:
            while self._running:
                time.sleep(1)
        except KeyboardInterrupt:
            logger.info("收到中断，停止...")
        finally:
            observer.stop()
            observer.join()
            self.stop()


def main(argv=None):
    parser = argparse.ArgumentParser(description="MEMEX2.0 vault 监听守护")
    parser.add_argument("--once", action="store_true", help="仅跑一次 backfill 后退出")
    parser.add_argument("--check", action="store_true", help="检查依赖与配置后退出")
    parser.add_argument("--config", default=str(PROJECT_ROOT / "config.json"), help="配置文件路径")
    args = parser.parse_args(argv)

    with open(args.config, "r", encoding="utf-8") as f:
        config = json.load(f)

    sys_cfg = config.get("system_config", {})
    base = sys_cfg.get("base_workspace", str(PROJECT_ROOT))
    log_path = os.path.join(base, "data", "daemon.log")
    _setup_logging(log_path)

    if args.check:
        logger.info("检查模式")
        logger.info(f"watchdog: {'已装' if WATCHDOG_AVAILABLE else '未装（需 pip install watchdog）'}")
        logger.info(f"base: {base}")
        logger.info(f"vault: {config.get('vault', {}).get('path', os.path.join(base, 'vault'))}")
        logger.info(f"drop_zone: {config.get('vault', {}).get('drop_zone', '00_Inbox')}")
        return

    watcher = VaultWatcher(config)

    if args.once:
        logger.info("--once 模式：跑一次 backfill")
        # backfill 需要能加载 bge（处理时会惰性加载）
        n = watcher.backfill()
        logger.info(f"backfill 完成: {n} 个文件")
        # 处理完后写 graph.json + 更新 MOC
        for domain in ["SCIENCE", "HUMANITIES", "NOTEBOOK"]:
            try:
                note_generator.update_moc(domain, watcher.vault_root, watcher.mi)
            except Exception:
                pass
        try:
            note_generator.update_home(watcher.vault_root, watcher.mi)
            note_generator.write_graph_json(watcher.vault_root)
        except Exception:
            pass
        watcher.stop()
        return

    watcher.run()


if __name__ == "__main__":
    main()
