"""
MEMEX2.0 异步任务处理模块

负责：
- 管理任务队列
- 异步执行文件解析和索引
- 任务状态跟踪
- 失败重试机制
"""

import json
import os
import time
import threading
import uuid
from pathlib import Path
from datetime import datetime
from typing import Optional, Callable, Dict, Any, List
from concurrent.futures import ThreadPoolExecutor, Future
from queue import Queue, Empty
from .models import Job, DocStatus, serialize_datetime


class JobQueue:
    """异步任务队列"""

    def __init__(self, config: dict):
        """
        初始化任务队列

        Args:
            config: 配置字典，包含 job_queue 和 data_store 路径

        data_store.jobs 是相对路径时，相对 base_workspace 解析（与 FileRegistry 一致）。
        """
        base = config.get("system_config", {}).get("base_workspace", os.getcwd())
        jobs_rel = config['data_store']['jobs']
        jp = Path(jobs_rel)
        if not jp.is_absolute():
            jp = Path(base) / jobs_rel
        self.jobs_path = jp
        self.jobs_path.parent.mkdir(parents=True, exist_ok=True)

        self.max_workers = config['job_queue'].get('max_workers', 2)
        self.timeout_seconds = config['job_queue'].get('timeout_seconds', 300)
        self.retry_on_failure = config['job_queue'].get('retry_on_failure', True)
        self.max_retries = config['job_queue'].get('max_retries', 3)

        self.queue = Queue()
        self.executor = ThreadPoolExecutor(max_workers=self.max_workers)
        self.running = False
        self.worker_thread = None

        # 任务处理器注册表
        self.handlers: Dict[str, Callable] = {}

    def register_handler(self, job_type: str, handler: Callable):
        """
        注册任务处理器

        Args:
            job_type: 任务类型（如 'parse', 'index', 'extract'）
            handler: 处理函数，签名为 handler(job: Job) -> bool
        """
        self.handlers[job_type] = handler

    def start(self):
        """启动任务队列处理"""
        if self.running:
            return

        self.running = True
        self.worker_thread = threading.Thread(target=self._worker_loop, daemon=True)
        self.worker_thread.start()

    def stop(self):
        """停止任务队列处理"""
        self.running = False
        if self.worker_thread:
            self.worker_thread.join(timeout=5)

    def submit_job(self, doc_id: str, job_type: str, metadata: Optional[Dict] = None) -> Job:
        """
        提交新任务

        Args:
            doc_id: 文档 ID
            job_type: 任务类型
            metadata: 额外元数据

        Returns:
            Job: 创建的任务对象
        """
        job_id = str(uuid.uuid4())
        job = Job(
            job_id=job_id,
            doc_id=doc_id,
            job_type=job_type,
            status='pending',
            created_at=datetime.now(),
            metadata=metadata or {}
        )

        # 保存到磁盘
        self._save_job(job)

        # 加入队列
        self.queue.put(job)

        return job

    def get_job(self, job_id: str) -> Optional[Job]:
        """
        获取任务信息

        Args:
            job_id: 任务 ID

        Returns:
            Job 或 None
        """
        if not self.jobs_path.exists():
            return None

        with open(self.jobs_path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    job_data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if job_data.get('job_id') == job_id:
                    return self._dict_to_job(job_data)

        return None

    def list_jobs(self, status: Optional[str] = None,
                 doc_id: Optional[str] = None,
                 limit: int = 100) -> List[Job]:
        """
        列出任务

        Args:
            status: 按状态过滤
            doc_id: 按文档 ID 过滤
            limit: 返回数量限制

        Returns:
            Job 列表
        """
        if not self.jobs_path.exists():
            return []

        jobs = []
        with open(self.jobs_path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    job_data = json.loads(line)
                except json.JSONDecodeError:
                    continue

                # 过滤
                if status and job_data.get('status') != status:
                    continue
                if doc_id and job_data.get('doc_id') != doc_id:
                    continue

                jobs.append(self._dict_to_job(job_data))

                if len(jobs) >= limit:
                    break

        return jobs

    # ========== 内部方法 ==========

    def _worker_loop(self):
        """工作线程主循环"""
        while self.running:
            try:
                # 从队列获取任务（超时 1 秒）
                job = self.queue.get(timeout=1)
            except Empty:
                continue

            # 执行任务
            self._execute_job(job)

            # 标记队列任务完成
            self.queue.task_done()

    def _execute_job(self, job: Job):
        """执行单个任务"""
        # 更新状态为 running
        self._update_job_status(job.job_id, 'running', started_at=datetime.now())

        try:
            # 获取处理器
            handler = self.handlers.get(job.job_type)
            if not handler:
                raise ValueError(f"未注册的任务类型：{job.job_type}")

            # 执行处理器（带超时）
            future = self.executor.submit(handler, job)
            result = future.result(timeout=self.timeout_seconds)

            # 更新状态为 completed
            self._update_job_status(
                job.job_id,
                'completed',
                completed_at=datetime.now(),
                result=result
            )

        except Exception as e:
            # 处理失败
            error_msg = str(e)

            # 检查是否需要重试
            if self.retry_on_failure and job.retry_count < self.max_retries:
                # 重试
                new_job = Job(
                    job_id=str(uuid.uuid4()),
                    doc_id=job.doc_id,
                    job_type=job.job_type,
                    status='pending',
                    created_at=datetime.now(),
                    retry_count=job.retry_count + 1,
                    error_message=f"重试 #{job.retry_count + 1}: {error_msg}"
                )
                self._save_job(new_job)
                self.queue.put(new_job)
            else:
                # 标记为 failed
                self._update_job_status(
                    job.job_id,
                    'failed',
                    completed_at=datetime.now(),
                    error_message=error_msg
                )

    def _save_job(self, job: Job):
        """保存任务到磁盘"""
        from dataclasses import asdict

        with open(self.jobs_path, 'a', encoding='utf-8') as f:
            f.write(json.dumps(asdict(job), default=serialize_datetime, ensure_ascii=False) + '\n')

    def _update_job_status(self, job_id: str, status: str, **kwargs):
        """更新任务状态"""
        if not self.jobs_path.exists():
            return

        # 读取所有任务
        jobs = []
        with open(self.jobs_path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    jobs.append(json.loads(line))
                except json.JSONDecodeError:
                    continue

        # 更新目标任务
        updated = False
        for job_data in jobs:
            if job_data.get('job_id') == job_id:
                job_data['status'] = status
                for key, value in kwargs.items():
                    if isinstance(value, datetime):
                        job_data[key] = value.isoformat()
                    else:
                        job_data[key] = value
                updated = True
                break

        if not updated:
            return

        # 重写文件
        with open(self.jobs_path, 'w', encoding='utf-8') as f:
            for job_data in jobs:
                f.write(json.dumps(job_data, ensure_ascii=False) + '\n')

    def _dict_to_job(self, data: dict) -> Job:
        """将字典转换为 Job 对象"""
        # 处理 datetime 字段
        for field in ['created_at', 'started_at', 'completed_at']:
            if field in data and data[field]:
                data[field] = datetime.fromisoformat(data[field])

        return Job(**data)


class AsyncProcessor:
    """异步处理器 - 协调 Registry 和 JobQueue"""

    def __init__(self, registry, job_queue, parser_registry=None,
                 vector_index=None, metadata_index=None,
                 keyword_index=None, graph_index=None,
                 note_generator=None, vault_root=None):
        """
        初始化异步处理器

        Args:
            registry: FileRegistry 实例
            job_queue: JobQueue 实例
            parser_registry: ParserRegistry 实例（可选，为空时按需惰性构造）
            vector_index: VectorIndex 实例（可选，为空时不写向量库）
            metadata_index: MetadataIndex 实例（可选）
            keyword_index: KeywordIndex 实例（可选）
            graph_index: GraphIndex 实例（可选）
            note_generator: 可选笔记生成器（需有 generate_note(doc,domain) 方法），
                若注入则 process_file 成功后自动生成 Obsidian 源笔记 + 重生域 MOC
            vault_root: vault 根目录（note_generator 写笔记的位置）
        """
        self.registry = registry
        self.job_queue = job_queue
        self._parser_registry = parser_registry
        self._vector_index = vector_index
        self._metadata_index = metadata_index
        self._keyword_index = keyword_index
        self._graph_index = graph_index
        self._note_generator = note_generator
        self._vault_root = vault_root
        # 惰性 VectorIndex 工厂（daemon 注入后，_index_document 时按需加载 bge）
        self._vector_index_factory = None
        # 解析-索引是否同进程串行（True=同步索引，False=仅入队由 worker 线程异步处理）
        self._inline_index = any([
            self._vector_index, self._metadata_index,
            self._keyword_index, self._graph_index,
        ])

    def attach_indexes(self, parser_registry=None, vector_index=None,
                       metadata_index=None, keyword_index=None, graph_index=None):
        """后置注入索引模块（支持分阶段初始化，避免构造期强制加载 embedding）。"""
        if parser_registry is not None:
            self._parser_registry = parser_registry
        if vector_index is not None:
            self._vector_index = vector_index
        if metadata_index is not None:
            self._metadata_index = metadata_index
        if keyword_index is not None:
            self._keyword_index = keyword_index
        if graph_index is not None:
            self._graph_index = graph_index
        self._inline_index = any([
            self._vector_index, self._metadata_index,
            self._keyword_index, self._graph_index,
        ])

    def attach_note_generator(self, note_generator, vault_root: str):
        """后置注入笔记生成器 + vault 根（daemon 增量笔记用）。"""
        self._note_generator = note_generator
        self._vault_root = vault_root

    def attach_vector_index_factory(self, factory):
        """注入惰性 VectorIndex 工厂（daemon 模式：_index_document 时按需加载 bge）。

        Args:
            factory: 无参可调用，返回 VectorIndex 实例
        """
        self._vector_index_factory = factory

    def ensure_vector_index(self, factory):
        """惰性构造 VectorIndex（立即加载，非 daemon 用）。"""
        if self._vector_index is None:
            self._vector_index = factory()
            self._inline_index = True
        return self._vector_index

    def add_file(self, file_path: str, auto_start: bool = True) -> str:
        """
        添加文件到系统（注册 + 提交任务）

        Args:
            file_path: 文件路径
            auto_start: 是否自动启动处理

        Returns:
            str: 文档 ID
        """
        # 注册文件
        doc = self.registry.register_file(file_path)

        # 提交解析任务
        job = self.job_queue.submit_job(doc.doc_id, 'parse')

        # 如果需要自动启动
        if auto_start:
            self.job_queue.start()

        return doc.doc_id

    def process_file(self, doc: 'SourceDocument') -> bool:
        """
        处理单个文件（解析 + 索引）

        Args:
            doc: 文档对象

        Returns:
            bool: 是否成功
        """
        try:
            # 更新状态为 parsing
            self.registry.update_status(doc.doc_id, DocStatus.PARSING)
            if self._metadata_index is not None:
                self._metadata_index.update_status(doc.doc_id, DocStatus.PARSING)

            # 获取解析器
            parser = self._get_parser(doc.file_type)
            if not parser:
                raise ValueError(f"不支持的文件类型：{doc.file_type}")

            # 执行解析
            parser.parse(doc)

            # 更新状态为 indexing
            self.registry.update_status(doc.doc_id, DocStatus.INDEXING)
            if self._metadata_index is not None:
                self._metadata_index.update_status(doc.doc_id, DocStatus.INDEXING)

            # 执行索引
            self._index_document(doc)

            # 更新状态为 indexed
            self.registry.update_status(
                doc.doc_id,
                DocStatus.INDEXED,
                parser_name=parser.__class__.__name__
            )
            if self._metadata_index is not None:
                self._metadata_index.update_status(
                    doc.doc_id,
                    DocStatus.INDEXED,
                    parser_name=parser.__class__.__name__,
                    indexed_at=datetime.now(),
                )

            # 增量生成 Obsidian 源笔记 + 重生该域 MOC（若注入了 note_generator）
            if self._note_generator is not None and self._vault_root:
                domain = doc.metadata.get("domain")
                if domain:
                    try:
                        self._note_generator.generate_note(
                            doc, domain, self._vault_root,
                            graph_index=self._graph_index,
                            metadata_index=self._metadata_index,
                        )
                        self._note_generator.update_moc(domain, self._vault_root, self._metadata_index)
                    except Exception as ng_exc:
                        # 笔记生成失败不影响索引成功（索引已落库）
                        # 记一条 error 但不抛
                        if self._metadata_index is not None:
                            self._metadata_index.conn.execute(
                                "UPDATE documents SET error_message=? WHERE doc_id=?",
                                (f"note_gen: {ng_exc}", doc.doc_id),
                            )
                            self._metadata_index.conn.commit()

            return True

        except Exception as e:
            # 更新状态为 failed
            self.registry.update_status(
                doc.doc_id,
                DocStatus.FAILED,
                error_message=str(e)
            )
            if self._metadata_index is not None:
                self._metadata_index.update_status(
                    doc.doc_id,
                    DocStatus.FAILED,
                    error_message=str(e),
                )
            return False

    def _get_parser(self, file_type: str):
        """获取解析器：从 ParserRegistry 路由到对应解析器实例。"""
        if self._parser_registry is None:
            # 惰性构造，避免在纯注册/查询场景强制加载所有解析器依赖
            from .parsers import ParserRegistry
            try:
                self._parser_registry = ParserRegistry(self.registry.config if hasattr(self.registry, 'config') else {})
            except Exception:
                return None
        return self._parser_registry.get_parser(file_type)

    def _index_document(self, doc: 'SourceDocument'):
        """索引文档：域分类 → 向量/元数据/关键词/关系图 四路写入。

        - 域分类用规则版（memex.extract.classify.classify_domain_fast），算法与
          memex_engine 一致，保证新旧文档落入同一 collection 体系。
        - 向量库按 domain 分 collection，先删旧再 upsert（幂等重建）。
        - 元数据/关键词/关系图同步更新。
        - 若注入了 vector_index_factory（daemon 惰性 bge），向量索引按需加载。
        - 任一索引失败抛异常，由 process_file 转 FAILED 状态。
        """
        from .extract.classify import classify_domain_fast

        full_text = "\n".join(ch.content for ch in doc.chunks if ch.content)
        if not full_text.strip():
            raise RuntimeError("文档无可索引文本")

        # 域分类（决定写入哪个 Qdrant collection）
        result = classify_domain_fast(full_text, doc.filename)
        domain = result.get("primary_domain", "NOTEBOOK")
        doc.metadata["domain"] = domain
        doc.metadata["paradigm"] = result.get("paradigm", "HEU")

        # 0. 惰性加载向量索引（daemon 模式：首文件触发 bge 加载）
        if self._vector_index is None and getattr(self, "_vector_index_factory", None):
            self._vector_index = self._vector_index_factory()
            self._inline_index = True

        # 1. 向量索引（Qdrant，按 domain 分 collection）
        if self._vector_index is not None:
            self._vector_index.index_document(doc, domain)

        # 2. 元数据索引（SQLite）
        if self._metadata_index is not None:
            self._metadata_index.upsert_document(doc, domain=domain)
            self._metadata_index.upsert_chunks(doc)

        # 3. 关键词索引（BM25）
        if self._keyword_index is not None:
            self._keyword_index.index_document(doc)
            self._keyword_index.save()

        # 4. 关系图（NetworkX + JSONL）
        if self._graph_index is not None:
            self._graph_index.add_document(doc)
            self._graph_index.derive_relations()
            self._graph_index.save()

