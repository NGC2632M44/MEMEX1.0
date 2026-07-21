import base64
import hashlib
import json
import math
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.parse
import uuid
import warnings
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from xml.etree import ElementTree

import fitz
import requests
import torch
from langchain_community.document_loaders import (
    Docx2txtLoader,
    PyPDFLoader,
    TextLoader,
    UnstructuredEPubLoader,
    UnstructuredPowerPointLoader,
    UnstructuredWordDocumentLoader,
)
from langchain_core.documents import Document as LcDocument
from langchain_huggingface import HuggingFaceEmbeddings
from langchain_qdrant import QdrantVectorStore
from langchain_text_splitters import (
    MarkdownHeaderTextSplitter,
    RecursiveCharacterTextSplitter,
)
from openai import OpenAI
from qdrant_client import QdrantClient
from qdrant_client.http import models
from transformers import logging as tf_logging

warnings.filterwarnings("ignore")
os.environ.update(
    {
        "TRANSFORMERS_OFFLINE": "1",
        "HF_HUB_OFFLINE": "1",
        "TOKENIZERS_PARALLELISM": "false",
    }
)
tf_logging.set_verbosity_error()


class MemexEngine:
    SUPPORTED_TEXT_EXTENSIONS = {".txt", ".md", ".csv", ".json", ".html", ".htm", ".log"}
    SUPPORTED_EXTENSIONS = {
        ".pdf", ".doc", ".docx", ".txt", ".md", ".csv", ".json",
        ".epub", ".ppt", ".pptx", ".html", ".htm", ".log",
    }
    GREETING_QUERIES = {"你好", "在吗", "hello", "hi", "测试"}

    def __init__(self, base_path, status_callback=None):
        self.BASE_PATH = base_path
        self.CONFIG_PATH = os.path.join(base_path, "config.json")
        self.log = status_callback if status_callback else print

        self.config = self._load_config()
        self.history = []
        self.last_query_stats = {
            "retrieved_sources": 0,
            "context_chars": 0,
            "context_bytes": 0,
        }
        self._intent_cache = {}  # LRU 缓存意图分类,命中=0 成本(替代查询时 LLM 往返)

        self.INBOX_PATH = os.path.join(base_path, "InBox")
        self.ARCHIVE_PATH = os.path.join(base_path, "Archive")
        self.FAILED_PATH = os.path.join(self.ARCHIVE_PATH, "_failed_ingestion")
        self.DB_PATH = os.path.join(base_path, "qdrant_storage")
        self.MANIFEST_PATH = os.path.join(self.DB_PATH, "ingested_manifest.json")
        self.LEGACY_MANIFEST_PATH = os.path.join(self.DB_PATH, "ingested_manifest.log")
        self.COLLECTIONS = ["MEMEX_SCIENCE", "MEMEX_HUMANITIES", "MEMEX_NOTEBOOK"]
        self.DEVICE = "cuda" if torch.cuda.is_available() else "cpu"

        self.use_external = False
        self.current_api_node = None
        self.api_client = None
        self.local_session = requests.Session()
        self.local_session.trust_env = False
        self._qdrant_write_lock = threading.Lock()  # Qdrant 本地模式不支持并发写,所有写操作串行化

        self.web_search_enabled = False
        self.tavily_client = None

        self._apply_runtime_config()
        self._init_dirs()
        self._compile_classifiers()
        self._ping_ollama()
        self.embeddings = self._init_embeddings()
        self.db_client = self._init_qdrant()

        self._reranker = None
        if self.enable_reranker:
            self._init_reranker()

    # ── config ────────────────────────────────────────────────────────

    def _apply_runtime_config(self):
        system_cfg = self.config.get("system_config", {})
        local_cfg = self.config.get("local_model", {})

        self.EMBED_MODEL_PATH = system_cfg.get(
            "embed_model_path",
            os.path.join(self.BASE_PATH, "bge_model"),
        )
        self.LOCAL_MODEL_NAME = local_cfg.get("model_name", "qwen3:8b-q4_K_M")
        self.OLLAMA_HOST = local_cfg.get("ollama_host", "http://127.0.0.1:11434")
        self.history_limit = int(local_cfg.get("history_limit", 8))
        self.recent_turn_window = int(local_cfg.get("recent_turn_window", 6))
        self.max_history_messages = int(local_cfg.get("max_history_messages", 120))
        self.history_summary_chars = int(local_cfg.get("history_summary_chars", 2400))
        self.retrieval_limit = int(local_cfg.get("retrieval_limit", 44))
        self.per_collection_limit = int(local_cfg.get("per_collection_limit", 25))
        self.chunk_size = int(local_cfg.get("chunk_size", 1000))
        self.chunk_overlap = int(local_cfg.get("chunk_overlap", 150))
        self.max_context_chars = int(local_cfg.get("max_context_chars", 32000))
        self.max_chunk_chars = int(local_cfg.get("max_chunk_chars", 900))
        self.embedding_batch_size = int(local_cfg.get("embedding_batch_size", 128))
        self.use_llm_domain_classification = bool(local_cfg.get("use_llm_domain_classification", False))
        self.use_llm_intent_classification = bool(local_cfg.get("use_llm_intent_classification", False))
        self.max_visual_summaries = int(local_cfg.get("max_visual_summaries", 6))
        self.enable_reranker = bool(local_cfg.get("enable_reranker", False))
        self.reranker_model_name = local_cfg.get("reranker_model", "BAAI/bge-reranker-v2-m3")
        self.enable_hybrid_retrieval = bool(local_cfg.get("enable_hybrid_retrieval", True))
        self.parallel_indexing = bool(local_cfg.get("parallel_indexing", True))
        self.max_indexing_workers = int(local_cfg.get("max_workers", 3))

        web_cfg = self.config.get("web_search", {})
        self.web_search_max_results = int(web_cfg.get("max_results", 5))
        self.web_search_search_depth = web_cfg.get("search_depth", "basic")
        self.web_search_include_answer = bool(web_cfg.get("include_answer", True))
        self.web_search_auto_trigger = bool(web_cfg.get("auto_trigger", False))
        self.web_search_auto_threshold = int(web_cfg.get("auto_threshold", 3))

    def _load_config(self):
        if os.path.exists(self.CONFIG_PATH):
            with open(self.CONFIG_PATH, "r", encoding="utf-8") as file:
                cfg = json.load(file)
            self._hydrate_api_keys_from_env(cfg)
            return cfg
        return {"api_nodes": {}, "prompts": {}}

    @staticmethod
    def _hydrate_api_keys_from_env(cfg):
        """Blend environment variables into api_nodes so keys never sit in config.json."""
        env_map = {
            "QWEN_API_KEY": ("qwen_omni", "qwen3.6-max-preview"),
            "GEMINI_API_KEY": ("gemini-2.5-pro",),
            "DASHSCOPE_API_KEY": ("qwen_omni", "qwen3.6-max-preview"),
        }
        for env_var, node_keys in env_map.items():
            val = os.getenv(env_var, "")
            if not val:
                continue
            for key in node_keys:
                node = cfg.get("api_nodes", {}).get(key)
                if node:
                    node["API_KEY"] = val

    def reload_config(self):
        self.config = self._load_config()
        self._apply_runtime_config()

    # ── init helpers ──────────────────────────────────────────────────

    def _init_dirs(self):
        for path in [self.INBOX_PATH, self.ARCHIVE_PATH, self.FAILED_PATH, self.DB_PATH]:
            os.makedirs(path, exist_ok=True)

    def _compile_classifiers(self):
        self._re_science = re.compile(
            # 自然科学通用
            r"abstract|method|results|doi|figure|western\s*blot|"
            r"immunohistochemistry|p\s*value|protein|cell|mouse|rna|dna|"
            # 生物学/医学
            r"实验|方法|结果|论文|细胞|蛋白|免疫|统计|基因|突变|表达|"
            r"分子|原子|化学|反应|催化|合成|代谢|通路|信号|"
            # 物理学
            r"量子|纠缠|退相干|叠加|波函数|薛定谔|海森堡|狄拉克|"
            r"相对论|引力|黑洞|暗物质|粒子|光子|电子|质子|中子|"
            r"电磁|热力学|熵|能量|动量|角动量|自旋|"
            # 数学/计算机
            r"算法|复杂度|图灵|np\s*hard|递归|迭代|收敛|优化|"
            r"神经网络|深度学习|机器学习|数据集|模型|训练|推理|"
            r"数据库|索引|查询|事务|并发|分布式|微服务|api|"
            # 工程/技术
            r"protocol|api|sdk|框架|库|接口|实现|架构|设计模式|"
            r"性能|延迟|吞吐|并发|负载均衡|缓存|消息队列",
            re.IGNORECASE,
        )
        self._re_notebook = re.compile(
            r"todo|protocol|笔记|草稿|碎碎念|预算|决算|记录|recipe|log|"
            r"我的|今天|昨天|明天|计划|总结|反思|感受|心情",
            re.IGNORECASE,
        )
        self._re_humanities = re.compile(
            # 文学通用
            r"小说|哲学|文学|历史|poem|novel|literature|philosoph|poetry|"
            r"诗歌|散文|戏剧|悲剧|喜剧|讽刺|隐喻|象征|叙事|"
            # 哲学家/思想家
            r"康德|齐泽克|黑塞|黑格尔|尼采|马克思|恩格斯|陀思妥耶夫斯基|"
            r"福柯|德里达|海德格尔|胡塞尔|萨特|加缪|卡夫卡|博尔赫斯|"
            r"但丁|歌德|莎士比亚|托尔斯泰|雨果|巴尔扎克|狄更斯|"
            r"柏拉图|亚里士多德|笛卡尔|休谟|洛克|卢梭|叔本华|斯宾诺莎|"
            r"莱布尼茨|培根|帕斯卡|孟德斯鸠|伏尔泰|狄德罗|"
            r"涂尔干|韦伯|布尔迪厄|哈贝马斯|福山|亨廷顿|罗尔斯|阿伦特|"
            r"本雅明|阿多诺|马尔库塞|拉康|阿尔都塞|巴特|德勒兹|利奥塔|鲍德里亚|"
            r"维特根斯坦|罗素|波普尔|库恩|费耶阿本德|"
            # 中国古典文学
            r"西游记|红楼梦|三国演义|水浒传|诗经|楚辞|论语|孟子|道德经|庄子|"
            r"孙悟空|唐僧|猪八戒|沙僧|贾宝玉|林黛玉|诸葛亮|刘备|曹操|"
            r"李白|杜甫|苏轼|辛弃疾|李清照|王维|白居易|陆游|"
            r"鲁迅|郭沫若|茅盾|巴金|老舍|曹禺|沈从文|张爱玲|"
            # 世界文学
            r"荷马|奥德赛|伊利亚特|神曲|堂吉诃德|浮士德|战争与和平|"
            r"悲惨世界|巴黎圣母院|基督山伯爵|三个火枪手|"
            r"海明威|福克纳|马尔克斯|博尔赫斯|卡尔维诺|艾柯|"
            # 文学/社科概念
            r"存在主义|现象学|解构|后现代|结构主义|符号学|精神分析|辩证法|唯物|唯心|"
            r"意识形态|异化|物化|权力|话语|主体性|他者|差异|重复|欲望机器|"
            r"性格|主题|情节|人物|形象|风格|写作|创作|艺术|美学",
            re.IGNORECASE,
        )

    def _ping_ollama(self):
        try:
            resp = self.local_session.get(
                f"{self.OLLAMA_HOST}/api/tags",
                timeout=5,
                proxies={"http": None, "https": None},
            )
            if resp.status_code == 200:
                models_list = [m["name"] for m in resp.json().get("models", [])]
                short_name = self.LOCAL_MODEL_NAME.split(":")[0]
                found = any(short_name in m for m in models_list)
                if found:
                    self.log(f"Ollama 已连接，模型 {self.LOCAL_MODEL_NAME} 可用")
                else:
                    self.log(f"Ollama 已连接，但未找到 {self.LOCAL_MODEL_NAME}，可用: {models_list[:6]}")
                return found
            self.log(f"Ollama 响应异常 HTTP {resp.status_code}")
            return False
        except Exception as exc:
            self.log(f"Ollama 服务未就绪 ({exc})，请确认已启动 Ollama 并加载模型 {self.LOCAL_MODEL_NAME}")
            return False

    def is_ollama_healthy(self):
        try:
            resp = self.local_session.get(
                f"{self.OLLAMA_HOST}/api/tags",
                timeout=3,
                proxies={"http": None, "https": None},
            )
            return resp.status_code == 200
        except Exception:
            return False

    def _init_embeddings(self):
        self.log(f"正在加载 Embedding 核心，设备: {self.DEVICE.upper()}")
        return HuggingFaceEmbeddings(
            model_name=self.EMBED_MODEL_PATH,
            model_kwargs={"device": self.DEVICE, "trust_remote_code": True},
            encode_kwargs={"normalize_embeddings": True, "batch_size": self.embedding_batch_size},
        )

    def _init_qdrant(self):
        lock_file = os.path.join(self.DB_PATH, ".lock")
        if os.path.exists(lock_file):
            try:
                os.remove(lock_file)
            except OSError:
                pass

        client = QdrantClient(path=self.DB_PATH)
        for collection in self.COLLECTIONS:
            try:
                client.get_collection(collection_name=collection)
            except Exception:
                client.create_collection(
                    collection_name=collection,
                    vectors_config=models.VectorParams(
                        size=1024,
                        distance=models.Distance.COSINE,
                    ),
                )
        return client

    # ── reranker (lazy, GPU when available) ────────────────────────────

    def _init_reranker(self):
        try:
            from sentence_transformers import CrossEncoder
            self._reranker = CrossEncoder(
                self.reranker_model_name,
                device=self.DEVICE,
            )
            self.log(f"Reranker 已加载: {self.reranker_model_name}")
        except Exception as exc:
            self._reranker = None
            self.log(f"Reranker 加载失败 ({exc})，将跳过精排")

    def _rerank(self, query, points):
        if self._reranker is None or len(points) <= 1:
            return points
        try:
            pairs = []
            for p in points:
                # 截断到 512 token 内,xlm-roberta 最大位置 8194 但 reranker 实际 512 就够,
                # 且能大幅加速:2000 字符时 predict 14s,512 字符内 ~0.2s。
                content = p.payload.get("page_content", "")[:512]
                pairs.append([query, content])
            # batch 预测并指定较大 batch_size,GPU 批量并行
            scores = self._reranker.predict(
                pairs, batch_size=64, convert_to_numpy=True
            )
            for i, score in enumerate(scores):
                points[i].score = float(score)
            points.sort(key=lambda p: p.score, reverse=True)
        except Exception as exc:
            self.log(f"Rerank 失败，使用原始排序: {exc}")
        return points

    # ── manifest ──────────────────────────────────────────────────────

    def _load_manifest(self):
        if os.path.exists(self.MANIFEST_PATH):
            try:
                with open(self.MANIFEST_PATH, "r", encoding="utf-8") as file:
                    data = json.load(file)
                if isinstance(data, dict):
                    return data
            except Exception as exc:
                self.log(f"Manifest 读取失败，将重新生成: {exc}")

        legacy = {}
        if os.path.exists(self.LEGACY_MANIFEST_PATH):
            try:
                with open(self.LEGACY_MANIFEST_PATH, "r", encoding="utf-8") as file:
                    for line in file:
                        name = line.strip()
                        if name:
                            legacy[f"legacy::{name}"] = {"file_name": name, "legacy": True}
            except Exception as exc:
                self.log(f"旧版 Manifest 读取失败: {exc}")
        return legacy

    def _save_manifest(self, manifest):
        tmp = self.MANIFEST_PATH + ".tmp"
        # 多线程索引下并发保存 manifest 会丢数据,用锁串行化+原子替换
        with self._qdrant_write_lock:
            with open(tmp, "w", encoding="utf-8") as file:
                json.dump(manifest, file, ensure_ascii=False, indent=2)
            os.replace(tmp, self.MANIFEST_PATH)

    # ── file helpers ──────────────────────────────────────────────────

    def _build_manifest_key(self, file_path):
        try:
            return Path(file_path).relative_to(self.INBOX_PATH).as_posix()
        except ValueError:
            return Path(file_path).name

    def _build_file_record(self, file_path):
        stat = os.stat(file_path)
        manifest_key = self._build_manifest_key(file_path)
        return {
            "manifest_key": manifest_key,
            "file_name": os.path.basename(file_path),
            "source_path": manifest_key,
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
        }

    def _is_same_version(self, manifest, record):
        current = manifest.get(record["manifest_key"])
        if not current:
            return False
        return (
            current.get("size") == record["size"]
            and current.get("mtime_ns") == record["mtime_ns"]
        )

    def _safe_unique_destination(self, folder, file_name, max_attempts=10000):
        target = os.path.join(folder, file_name)
        if not os.path.exists(target):
            return target
        stem, suffix = os.path.splitext(file_name)
        for index in range(1, max_attempts + 1):
            candidate = os.path.join(folder, f"{stem}_{index}{suffix}")
            if not os.path.exists(candidate):
                return candidate
        raise RuntimeError(f"无法为目标文件生成唯一名称: {file_name}")

    def _safe_inbox_destination(self, file_name):
        return self._safe_unique_destination(self.INBOX_PATH, file_name)

    def _safe_archive_destination(self, file_name):
        return self._safe_unique_destination(self.ARCHIVE_PATH, file_name)

    def _safe_failed_destination(self, file_name):
        return self._safe_unique_destination(self.FAILED_PATH, file_name)

    def _move_to_archive(self, file_path):
        target = self._safe_archive_destination(os.path.basename(file_path))
        shutil.move(file_path, target)
        return target

    def _move_to_failed(self, file_path, reason):
        target = self._safe_failed_destination(os.path.basename(file_path))
        shutil.move(file_path, target)
        sidecar = f"{target}.error.txt"
        with open(sidecar, "w", encoding="utf-8") as file:
            file.write(str(reason))
        return target

    # ── import ────────────────────────────────────────────────────────

    def import_files(self, paths):
        summary = {
            "requested": len(paths),
            "copied": 0,
            "unsupported": 0,
            "failed": 0,
            "files": [],
        }
        candidates = []
        for raw_path in paths:
            if not raw_path:
                continue
            path = Path(raw_path)
            if path.is_dir():
                candidates.extend(
                    sub_path
                    for sub_path in path.rglob("*")
                    if sub_path.is_file()
                    and sub_path.suffix.lower() in self.SUPPORTED_EXTENSIONS
                )
            elif path.is_file():
                candidates.append(path)

        for path in candidates:
            if path.suffix.lower() not in self.SUPPORTED_EXTENSIONS:
                summary["unsupported"] += 1
                continue
            try:
                destination = self._safe_inbox_destination(path.name)
                shutil.copy2(str(path), destination)
                summary["copied"] += 1
                summary["files"].append(os.path.basename(destination))
            except Exception as exc:
                summary["failed"] += 1
                self.log(f"导入文件失败 {path.name}: {exc}")
        return summary

    # ── API switching ─────────────────────────────────────────────────

    def get_active_mode(self):
        if self.use_external and self.current_api_node:
            node = self.config.get("api_nodes", {}).get(self.current_api_node, {})
            return f"API: {node.get('MODEL_NAME', 'Unknown')}"
        return f"Local: {self.LOCAL_MODEL_NAME}"

    def switch_api(self, node_name):
        nodes = self.config.get("api_nodes", {})
        if node_name not in nodes:
            return False
        cfg = nodes[node_name]
        try:
            self.api_client = OpenAI(
                api_key=cfg["API_KEY"],
                base_url=cfg["BASE_URL"],
            )
            self.current_api_node = node_name
            self.use_external = True
            return True
        except Exception as exc:
            self.log(f"切换云端节点失败: {exc}")
            return False

    def disable_external_api(self):
        self.use_external = False
        self.current_api_node = None

    def toggle_web_search(self, enabled):
        self.web_search_enabled = bool(enabled)

    def auto_route_model(self, query, context_type="text"):
        """根据任务类型自动路由到最合适的模型。
        context_type: text|image|code|long_context
        返回: (node_name, reason)
        """
        if not self.config.get("api_nodes"):
            return None, "无可用 API 节点"

        q = query.lower()

        # 视觉任务优先 qwen_omni
        if context_type == "image" or any(kw in q for kw in ["图片", "图像", "图表", "视觉", "看看"]):
            if "qwen_omni" in self.config["api_nodes"]:
                return "qwen_omni", "视觉任务"

        # 长文/深度推理用 gemini-2.5-pro (100万token上下文)
        if context_type == "long_context" or len(query) > 2000 or any(kw in q for kw in ["详细分析", "深入", "全面", "总结"]):
            if "gemini-2.5-pro" in self.config["api_nodes"]:
                return "gemini-2.5-pro", "深度推理"

        # 代码任务可用 gemini 或 deepseek
        if context_type == "code" or any(kw in q for kw in ["代码", "编程", "python", "javascript", "debug"]):
            if "gemini-2.5-pro" in self.config["api_nodes"]:
                return "gemini-2.5-pro", "代码任务"
            if "deepseek-v4-pro" in self.config["api_nodes"]:
                return "deepseek-v4-pro", "代码任务"

        # 默认快速对话用 deepseek (便宜快)
        if "deepseek-v4-pro" in self.config["api_nodes"]:
            return "deepseek-v4-pro", "快速对话"

        # fallback: 第一个有 API_KEY 的节点
        for name, cfg in self.config["api_nodes"].items():
            if cfg.get("API_KEY"):
                return name, "默认路由"

        return None, "无可用模型"

    def smart_switch_api(self, query=None, context_type="text"):
        """智能切换 API：根据查询自动路由，或手动指定 context_type。"""
        if query is None:
            return False
        node_name, reason = self.auto_route_model(query, context_type)
        if node_name:
            success = self.switch_api(node_name)
            if success:
                self.log(f"自动路由: {node_name} ({reason})")
            return success
        return False

    def _init_tavily(self):
        if self.tavily_client is not None:
            return True
        api_key = os.getenv("TAVILY_API_KEY", "")
        if not api_key:
            self.log("Tavily API Key 未设置，联网搜索不可用。请设置环境变量 TAVILY_API_KEY。")
            return False
        try:
            from tavily import TavilyClient
            self.tavily_client = TavilyClient(api_key=api_key)
            self.log("Tavily 联网搜索已就绪")
            return True
        except ImportError:
            self.log("tavily-python 未安装，请运行: pip install tavily-python")
            return False
        except Exception as exc:
            self.log(f"Tavily 初始化失败: {exc}")
            return False

    def _web_search(self, query):
        if not self._init_tavily():
            return []
        try:
            response = self.tavily_client.search(
                query=query,
                search_depth=self.web_search_search_depth,
                max_results=self.web_search_max_results,
                include_answer=self.web_search_include_answer,
            )
            results = []
            for r in response.get("results", []):
                title = r.get("title", "")
                url = r.get("url", "")
                content = r.get("content", "")
                if content:
                    results.append((title, url, content))
            self.log(f"联网搜索完成: {len(results)} 条结果")
            return results
        except Exception as exc:
            self.log(f"联网搜索失败: {exc}")
            return []

    # ── document loading ──────────────────────────────────────────────

    def _get_loader(self, file_path):
        ext = os.path.splitext(file_path)[-1].lower()
        if ext == ".pdf":
            return PyPDFLoader(file_path)
        if ext == ".docx":
            return Docx2txtLoader(file_path)
        if ext == ".doc":
            return UnstructuredWordDocumentLoader(file_path)
        if ext == ".epub":
            return UnstructuredEPubLoader(file_path)
        if ext in {".ppt", ".pptx"}:
            return UnstructuredPowerPointLoader(file_path)
        if ext in self.SUPPORTED_TEXT_EXTENSIONS:
            return TextLoader(file_path, encoding="utf-8")
        return None

    def _load_text_with_fallback(self, file_path):
        for encoding in ("utf-8", "utf-8-sig", "gb18030", "utf-16"):
            try:
                with open(file_path, "r", encoding=encoding) as file:
                    return file.read()
            except UnicodeDecodeError:
                continue
        with open(file_path, "r", encoding="utf-8", errors="ignore") as file:
            return file.read()

    def _load_pdf_with_fitz(self, file_path):
        documents = []
        pdf = fitz.open(file_path)
        try:
            for page_num in range(len(pdf)):
                page = pdf.load_page(page_num)
                blocks = page.get_text("blocks")
                blocks.sort(key=lambda item: (round(item[1], 1), round(item[0], 1)))
                text = "\n".join(
                    block[4].strip()
                    for block in blocks
                    if len(block) > 4 and block[4].strip()
                )
                image_count = len(page.get_images(full=True))
                if image_count:
                    text = (
                        f"{text}\n\n[PDF_PAGE_VISUALS] page={page_num + 1}; "
                        f"embedded_images={image_count}; visual_content_requires_source_preview"
                    ).strip()
                if text:
                    documents.append(
                        LcDocument(
                            page_content=text,
                            metadata={
                                "source": file_path,
                                "page": page_num,
                                "parser": "fitz_blocks",
                            },
                        )
                    )
        finally:
            pdf.close()
        return documents

    def _load_docx_with_zip(self, file_path):
        namespaces = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        parts = []
        with zipfile.ZipFile(file_path) as archive:
            for name in archive.namelist():
                if not name.startswith("word/") or not name.endswith(".xml"):
                    continue
                if not (
                    name == "word/document.xml"
                    or name.startswith("word/header")
                    or name.startswith("word/footer")
                ):
                    continue
                root = ElementTree.fromstring(archive.read(name))
                for paragraph in root.findall(".//w:p", namespaces):
                    texts = [
                        node.text
                        for node in paragraph.findall(".//w:t", namespaces)
                        if node.text
                    ]
                    if texts:
                        parts.append("".join(texts))
                for table in root.findall(".//w:tbl", namespaces):
                    rows = []
                    for row in table.findall(".//w:tr", namespaces):
                        cells = []
                        for cell in row.findall(".//w:tc", namespaces):
                            cell_text = "".join(
                                node.text
                                for node in cell.findall(".//w:t", namespaces)
                                if node.text
                            )
                            if cell_text:
                                cells.append(cell_text)
                        if cells:
                            rows.append(" | ".join(cells))
                    if rows:
                        parts.append("\n".join(rows))
        text = "\n\n".join(part.strip() for part in parts if part.strip())
        return (
            [LcDocument(page_content=text, metadata={"source": file_path, "parser": "docx_zip"})]
            if text
            else []
        )

    def _load_epub_with_fitz(self, file_path):
        documents = []
        book = fitz.open(file_path)
        try:
            for page_num in range(len(book)):
                text = book.load_page(page_num).get_text("text").strip()
                if text:
                    documents.append(
                        LcDocument(
                            page_content=text,
                            metadata={
                                "source": file_path,
                                "page": page_num,
                                "parser": "fitz_epub",
                            },
                        )
                    )
        finally:
            book.close()
        return documents

    def _load_epub_with_zipfile(self, file_path):
        """epub zipfile 回退:当 fitz 卡死/失败时,直接用 zipfile 读 HTML 文本。
        epub 本质是 zip 包,内含 xhtml/html 文件,跳过 CSS/图片/元数据。"""
        import zipfile
        import html as html_mod
        documents = []
        try:
            with zipfile.ZipFile(file_path, "r") as zf:
                html_files = sorted(
                    n for n in zf.namelist()
                    if n.lower().endswith((".html", ".xhtml", ".htm"))
                )
                for idx, name in enumerate(html_files):
                    try:
                        raw = zf.read(name).decode("utf-8", errors="replace")
                        # 简单去 HTML 标签,保留文本
                        text = re.sub(r"<script[\s\S]*?</script>", "", raw, flags=re.IGNORECASE)
                        text = re.sub(r"<style[\s\S]*?</style>", "", text, flags=re.IGNORECASE)
                        text = re.sub(r"<[^>]+>", " ", text)
                        text = html_mod.unescape(text)
                        text = re.sub(r"\s+", " ", text).strip()
                        if len(text) > 20:
                            documents.append(
                                LcDocument(
                                    page_content=text,
                                    metadata={
                                        "source": file_path,
                                        "page": idx,
                                        "parser": "zipfile_epub",
                                        "epub_file": name,
                                    },
                                )
                            )
                    except Exception:
                        continue
        except zipfile.BadZipFile:
            raise RuntimeError(f"epub 不是有效 zip: {file_path}")
        return documents

    def _load_documents(self, file_path):
        ext = os.path.splitext(file_path)[-1].lower()
        if ext in self.SUPPORTED_TEXT_EXTENSIONS:
            text = self._load_text_with_fallback(file_path)
            return [LcDocument(page_content=text, metadata={"source": file_path})]

        loader_errors = []
        loader = self._get_loader(file_path)
        if loader:
            try:
                documents = loader.load()
                if documents:
                    return documents
            except Exception as exc:
                loader_errors.append(f"{type(loader).__name__}: {exc}")

        try:
            if ext == ".pdf":
                return self._load_pdf_with_fitz(file_path)
            if ext == ".docx":
                return self._load_docx_with_zip(file_path)
            if ext == ".epub":
                return self._load_epub_with_fitz(file_path)
        except Exception as exc:
            loader_errors.append(f"fallback: {exc}")

        # epub zipfile 回退:fitz 失败/超时后尝试直接读 zip 内 HTML
        if ext == ".epub":
            try:
                docs = self._load_epub_with_zipfile(file_path)
                if docs:
                    self.log(f"epub zipfile 回退成功: {os.path.basename(file_path)} ({len(docs)} 块)")
                    return docs
            except Exception as exc:
                loader_errors.append(f"zipfile_epub: {exc}")

        if loader_errors:
            raise RuntimeError("; ".join(loader_errors))
        return None

    # ── image analysis (cloud VLM, optional) ──────────────────────────

    def _extract_media(self, file_path, temp_dir):
        if os.path.splitext(file_path)[-1].lower() != ".pdf":
            return []
        extracted = []
        try:
            pdf = fitz.open(file_path)
            try:
                for page_num in range(len(pdf)):
                    page = pdf.load_page(page_num)
                    for index, image in enumerate(page.get_images(full=True)):
                        base_image = pdf.extract_image(image[0])
                        ext = base_image.get("ext", "png")
                        image_path = os.path.join(temp_dir, f"p{page_num}_{index}.{ext}")
                        with open(image_path, "wb") as file:
                            file.write(base_image["image"])
                        extracted.append(image_path)
            finally:
                pdf.close()
        except Exception as exc:
            self.log(f"图片提取失败: {exc}")
        return extracted

    def _analyze_image(self, image_path, domain):
        omni_cfg = self.config.get("api_nodes", {}).get("qwen_omni")
        if not omni_cfg or not omni_cfg.get("API_KEY"):
            return ""

        prompt_key = "image_science" if domain == "SCIENCE" else "image_humanities"
        prompt = self.config.get("prompts", {}).get(prompt_key, "请描述图片内容。")
        try:
            with open(image_path, "rb") as file:
                b64_image = base64.b64encode(file.read()).decode("utf-8")
            tmp_client = OpenAI(
                api_key=omni_cfg["API_KEY"],
                base_url=omni_cfg["BASE_URL"],
            )
            response = tmp_client.chat.completions.create(
                model=omni_cfg["MODEL_NAME"],
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {
                                "type": "image_url",
                                "image_url": {"url": f"data:image/jpeg;base64,{b64_image}"},
                            },
                        ],
                    }
                ],
            )
            return response.choices[0].message.content or ""
        except Exception as exc:
            self.log(f"图片理解失败: {exc}")
            return ""

    def _summarize_embedded_images(self, file_path, domain):
        omni_cfg = self.config.get("api_nodes", {}).get("qwen_omni")
        if (
            self.max_visual_summaries <= 0
            or not omni_cfg
            or not omni_cfg.get("API_KEY")
            or os.path.splitext(file_path)[-1].lower() != ".pdf"
        ):
            return ""

        with tempfile.TemporaryDirectory() as temp_dir:
            images = self._extract_media(file_path, temp_dir)
            if not images:
                return ""
            summaries = []
            for image_path in images[: self.max_visual_summaries]:
                summary = self._analyze_image(image_path, domain).strip()
                if summary:
                    summaries.append(summary)
            return "\n".join(summaries)

    # ── domain classification ─────────────────────────────────────────

    def _classify_domain_fast(self, full_text, file_name=""):
        sample = f"{file_name}\n{full_text[:8000]}".lower()
        scores = {
            "SCIENCE": len(self._re_science.findall(sample)),
            "NOTEBOOK": len(self._re_notebook.findall(sample)),
            "HUMANITIES": len(self._re_humanities.findall(sample)),
        }
        domain = max(scores, key=scores.get)
        if scores[domain] == 0:
            domain = "HUMANITIES" if len(full_text) > 100000 else "NOTEBOOK"
        return {"primary_domain": domain, "paradigm": "HEU"}

    def _classify_intent_fast(self, query):
        """规则意图分类(替代查询时 LLM 往返)。永不抛,失败回 HYBRID。"""
        try:
            s = query.lower()
            if len(s) < 3 or any(g in s for g in self.GREETING_QUERIES):
                return {"target_domain": "CHAT", "qtype": "GREETING"}
            re_personal = re.compile(
                r"我的|草稿|笔记|protocol|todo|碎碎念|预算|记录|日志|diary",
                re.IGNORECASE,
            )
            re_citation = re.compile(
                r"原文|引用|出处|原句|第\s*\d+\s*页|提取|extract|摘录",
                re.IGNORECASE,
            )
            sci = len(self._re_science.findall(s))
            hum = len(self._re_humanities.findall(s))
            if re.search(r"《[^》]{1,40}》", query):  # 书名号=文哲/出版物强信号
                hum += 1
            note = len(self._re_notebook.findall(s)) + len(re_personal.findall(s))
            cite = bool(re_citation.findall(s))
            # NOTEBOOK 有个人标记时优先(用户的草稿/笔记)
            if note > 0 and note >= max(sci, hum):
                return {"target_domain": "NOTEBOOK", "qtype": "CITE" if cite else "QA"}
            if sci > hum and sci > 0:
                return {"target_domain": "SCIENCE", "qtype": "CITE" if cite else "QA"}
            if hum > 0:
                return {"target_domain": "HUMANITIES", "qtype": "CITE" if cite else "QA"}
            return {"target_domain": "HYBRID", "qtype": "QA"}
        except Exception:
            return {"target_domain": "HYBRID"}

    def _classify_intent(self, query):
        """带 LRU 缓存的意图分类入口。命中缓存=0 成本。"""
        key = re.sub(r"\s+", " ", query.strip().lower())
        if key in self._intent_cache:
            return self._intent_cache[key]
        intent = self._classify_intent_fast(query)
        self._intent_cache[key] = intent
        if len(self._intent_cache) > 256:
            self._intent_cache.pop(next(iter(self._intent_cache)))
        return intent

    def _classify_domain(self, full_text):
        if not self.use_llm_domain_classification:
            return self._classify_domain_fast(full_text)

        prompt = self.config.get("prompts", {}).get(
            "domain_classification", "请对文本分类。"
        )
        fallback = {"primary_domain": "SCIENCE", "paradigm": "UNK"}
        try:
            raw = self._query_llm_sync(
                f"{prompt}\n\n{full_text[:2000]}",
                context="",
                is_system_task=True,
            )
            match = re.search(r"\{.*\}", raw, re.DOTALL)
            if not match:
                return fallback
            result = json.loads(match.group())
            domain = result.get("primary_domain", "SCIENCE")
            if domain not in {"SCIENCE", "HUMANITIES", "NOTEBOOK"}:
                result["primary_domain"] = "SCIENCE"
            return result
        except Exception as exc:
            self.log(f"领域分类失败，已使用默认值: {exc}")
            return fallback

    def _append_image_context(self, file_path, full_text, domain):
        image_context = self._summarize_embedded_images(file_path, domain)
        if not image_context:
            return full_text
        return f"{full_text}\n\n[MEMEX_VISUAL_SUMMARY]\n{image_context}"

    # ── chunking ──────────────────────────────────────────────────────

    @staticmethod
    def _text_hash(text):
        return hashlib.sha1(text.encode("utf-8", errors="ignore")).hexdigest()

    @staticmethod
    def _chunk_id(source_path, chunk_hash):
        digest = hashlib.sha1(f"{source_path}:{chunk_hash}".encode("utf-8")).hexdigest()
        return str(uuid.UUID(digest[:32]))

    def _split_documents(self, documents):
        """结构感知切分 + small-to-big 父段落指针。

        - markdown/标题感知:按 ##/###/#### 先切成带 header 上下文的段(parent section)。
        - 非结构化文本回退到 RecursiveCharacterTextSplitter。
        - 每个 parent 再切成小 chunk(检索用,~chunk_size),元数据记 parent_hash
          供 small-to-big 检索时回取完整父段。
        - 代码块( ``` 围栏)整块保留,不切。
        """
        # 先合并所有文档全文,便于按 header 切(各 loader 产出的 doc 形态不同)
        chunks = []
        parent_splitter = MarkdownHeaderTextSplitter(
            headers_to_split_on=[
                ("#", "h1"),
                ("##", "h2"),
                ("###", "h3"),
                ("####", "h4"),
            ],
            strip_headers=False,
        )
        # 小块切分器(检索粒度)
        small_splitter = RecursiveCharacterTextSplitter(
            chunk_size=self.chunk_size,
            chunk_overlap=self.chunk_overlap,
            separators=[
                "\n\n", "\n",
                "。", "！", "？", "；",
                ". ", "! ", "? ", "; ",
                "，", ",", " ",
                "",
            ],
            keep_separator=True,
        )

        for doc in documents:
            text = doc.page_content
            try:
                # 用显式 header 切分;对无 header 的纯文本会回退成单整块
                parent_docs = parent_splitter.split_text(text)
            except Exception:
                parent_docs = [LcDocument(page_content=text, metadata=dict(doc.metadata))]

            for pidx, parent in enumerate(parent_docs):
                parent_content = re.sub(r"\n{3,}", "\n\n", parent.page_content).strip()
                if not parent_content:
                    continue
                parent_hash = self._text_hash(parent_content)
                header_path = " / ".join(
                    str(parent.metadata.get(k, "")).strip()
                    for k in ("h1", "h2", "h3", "h4")
                    if parent.metadata.get(k)
                )

                # 保护代码块:把 ``` 围栏块抽出,单独成块,不参与小切分
                code_blocks = []
                protected = re.sub(
                    r"```[\s\S]*?```",
                    lambda m: (code_blocks.append(m.group(0)) or "\x00CODEBLOCK\x00"),
                    parent_content,
                )

                sub_chunks = small_splitter.split_text(protected)
                # 把代码块作为额外 chunk 追加
                sub_chunks.extend(
                    LcDocument(page_content=cb, metadata=dict(parent.metadata))
                    for cb in code_blocks
                )

                for cidx, sub in enumerate(sub_chunks):
                    if isinstance(sub, LcDocument):
                        page_content = sub.page_content
                        sub_meta = dict(sub.metadata)
                    else:
                        page_content = str(sub)
                        sub_meta = {}
                    page_content = re.sub(r"\n{3,}", "\n\n", page_content).strip()
                    if not page_content:
                        continue
                    merged_meta = {**doc.metadata, **sub_meta}
                    merged_meta.update(
                        {
                            "chunk_index": len(chunks),
                            "chunk_hash": self._text_hash(page_content),
                            "parent_hash": parent_hash,
                            "parent_header": header_path,
                            "sub_index": cidx,
                        }
                    )
                    chunks.append(LcDocument(page_content=page_content, metadata=merged_meta))

        cleaned = []
        for chunk in chunks:
            chunk.page_content = re.sub(r"\n{3,}", "\n\n", chunk.page_content).strip()
            if not chunk.page_content:
                continue
            chunk.metadata["chunk_hash"] = self._text_hash(chunk.page_content)
            cleaned.append(chunk)
        return cleaned

    # ── indexing ──────────────────────────────────────────────────────

    def _delete_existing_vectors(self, source_path):
        filter_query = models.Filter(
            must=[
                models.FieldCondition(
                    key="metadata.source_path",
                    match=models.MatchValue(value=source_path),
                )
            ]
        )
        # Qdrant 本地模式不支持并发写,串行化以避免 index out of bounds / broadcast 错误
        with self._qdrant_write_lock:
            for collection in self.COLLECTIONS:
                try:
                    self.db_client.delete(
                        collection_name=collection,
                        points_selector=filter_query,
                    )
                except Exception as exc:
                    self.log(f"清理旧向量失败 {collection}: {exc}")

    def _index_one(self, file_path, manifest, force=False):
        """Index a single file. Called by update_knowledge (possibly in parallel).

        注:manifest 是共享 dict,多线程下并发写同一 key 会丢更新。
        update_knowledge 负责在所有 worker 结束后统一 _save_manifest,
        本函数只读 manifest 做版本判断,写操作延后到汇总阶段。
        """
        # 单文件超时保护:防止扫描件/超大文件解析卡死整个重建。
        # 通过线程+join(timeout) 实现,超时则跳过该文件。
        import threading as _t
        result_box = {}
        def _work():
            result_box['r'] = self._index_one_impl(file_path, manifest, force)
        th = _t.Thread(target=_work, daemon=True)
        th.start()
        th.join(timeout=300)  # 单文件最多 5 分钟
        if th.is_alive():
            self.log(f"超时跳过(>300s): {os.path.basename(file_path)}")
            # 无法真正中断 daemon 线程,但标记失败并继续
            return {"status": "failed", "error": "timeout_300s"}
        return result_box.get('r', {"status": "failed", "error": "no_result"})

    def _index_one_impl(self, file_path, manifest, force=False):
        """实际的索引实现(从原 _index_one 抽出,供超时包裹调用)。"""
        record = self._build_file_record(file_path)
        if not force and self._is_same_version(manifest, record):
            archived_path = self._move_to_archive(file_path)
            self.log(f"Skipped unchanged file: {record['file_name']}")
            return {"status": "skipped", "archived_path": archived_path}

        try:
            data = self._load_documents(file_path)
        except Exception as exc:
            failed_path = self._move_to_failed(file_path, exc)
            self.log(f"Parse failed and quarantined: {record['file_name']} ({exc})")
            return {"status": "failed", "failed_path": failed_path}

        if data is None:
            failed_path = self._move_to_failed(file_path, "Unsupported file type")
            self.log(f"Unsupported file quarantined: {record['file_name']}")
            return {"status": "unsupported", "failed_path": failed_path}
        if not data:
            failed_path = self._move_to_failed(file_path, "Empty parse result")
            self.log(f"Empty parse quarantined: {record['file_name']}")
            return {"status": "empty", "failed_path": failed_path}

        full_text = " ".join(doc.page_content for doc in data if doc.page_content)
        if not full_text.strip():
            failed_path = self._move_to_failed(file_path, "Blank parse result")
            self.log(f"Blank parse quarantined: {record['file_name']}")
            return {"status": "empty", "failed_path": failed_path}

        classification = self._classify_domain_fast(full_text, record["file_name"])
        if self.use_llm_domain_classification:
            classification = self._classify_domain(full_text)
        domain = classification.get("primary_domain", "SCIENCE")
        full_text = self._append_image_context(file_path, full_text, domain)
        visual_marker = "[MEMEX_VISUAL_SUMMARY]"
        if visual_marker in full_text:
            data.append(
                LcDocument(
                    page_content=full_text.split(visual_marker, 1)[-1].strip(),
                    metadata={"source": file_path, "parser": "visual_summary"},
                )
            )

        chunks = self._split_documents(data)
        if not chunks:
            failed_path = self._move_to_failed(file_path, "Empty chunk result")
            self.log(f"Empty chunk result quarantined: {record['file_name']}")
            return {"status": "empty", "failed_path": failed_path}

        archive_name = os.path.basename(
            self._safe_archive_destination(record["file_name"])
        )
        existing = manifest.get(record["manifest_key"], {})
        old_domain = existing.get("domain")
        old_chunk_ids = set(existing.get("chunk_ids", []))
        new_chunk_ids = []

        for chunk in chunks:
            chunk_id = self._chunk_id(record["source_path"], chunk.metadata["chunk_hash"])
            new_chunk_ids.append(chunk_id)
            chunk.metadata.update(
                {
                    "source_file": record["file_name"],
                    "source_path": record["source_path"],
                    "archive_name": archive_name,
                    "domain": domain,
                    "point_id": chunk_id,
                }
            )

        if force or (old_domain and old_domain != domain) or (existing and not old_chunk_ids):
            self._delete_existing_vectors(record["source_path"])
            old_chunk_ids = set()

        stale_ids = list(old_chunk_ids - set(new_chunk_ids))
        if stale_ids and old_domain in {"SCIENCE", "HUMANITIES", "NOTEBOOK"}:
            try:
                self.db_client.delete(
                    collection_name=f"MEMEX_{old_domain}",
                    points_selector=models.PointIdsList(points=stale_ids),
                )
            except Exception as exc:
                self.log(f"Failed to delete stale chunks: {exc}")

        chunks_to_add = [
            chunk
            for chunk, cid in zip(chunks, new_chunk_ids)
            if force or cid not in old_chunk_ids or old_domain != domain
        ]
        ids_to_add = [
            cid
            for cid in new_chunk_ids
            if force or cid not in old_chunk_ids or old_domain != domain
        ]
        if chunks_to_add:
            vector_db = QdrantVectorStore(
                client=self.db_client,
                collection_name=f"MEMEX_{domain}",
                embedding=self.embeddings,
            )
            try:
                with self._qdrant_write_lock:
                    vector_db.add_documents(chunks_to_add, ids=ids_to_add)
            except TypeError:
                with self._qdrant_write_lock:
                    vector_db.add_documents(chunks_to_add)
            except Exception as exc:
                self.log(f"写入向量失败 {record['file_name']}: {exc}")
                return {"status": "failed", "error": str(exc)}

        archived_path = self._move_to_archive(file_path)
        # manifest 写操作串行化,避免多线程并发写同一 dict 丢更新
        with self._qdrant_write_lock:
            manifest[record["manifest_key"]] = {
                **record,
                "domain": domain,
                "chunk_count": len(chunks),
                "chunk_ids": new_chunk_ids,
                "content_hash": self._text_hash(full_text),
                "archived_name": archive_name,
            }
        self.log(
            f"Indexed: {record['file_name']} -> {domain} "
            f"({len(chunks)} chunks, {len(chunks_to_add)} embedded)"
        )
        return {
            "status": "indexed",
            "domain": domain,
            "chunk_count": len(chunks),
            "embedded_count": len(chunks_to_add),
            "archived_path": archived_path,
        }

    def update_knowledge(self, force=False):
        manifest = self._load_manifest()
        files = [
            path
            for path in Path(self.INBOX_PATH).rglob("*")
            if path.is_file() and path.suffix.lower() in self.SUPPORTED_EXTENSIONS
        ]
        if not files:
            return {
                "discovered": 0,
                "indexed": 0,
                "skipped": 0,
                "unsupported": 0,
                "failed": 0,
                "message": "InBox 中没有可处理的新文件。",
            }

        summary = {
            "discovered": len(files),
            "indexed": 0,
            "skipped": 0,
            "unsupported": 0,
            "failed": 0,
        }
        self.log(f"开始扫描 InBox，共发现 {len(files)} 个候选文件。")

        if self.parallel_indexing and len(files) > 1:
            workers = min(self.max_indexing_workers, len(files))
            self.log(f"并行索引模式，{workers} workers")
            with ThreadPoolExecutor(max_workers=workers) as executor:
                futures = {
                    executor.submit(self._index_one, str(fp), manifest, force): fp
                    for fp in files
                }
                for future in as_completed(futures):
                    fp = futures[future]
                    try:
                        result = future.result()
                    except Exception as exc:
                        summary["failed"] += 1
                        self.log(f"处理失败 {fp.name}: {exc}")
                        continue
                    status = result.get("status")
                    if status == "indexed":
                        summary["indexed"] += 1
                    elif status == "skipped":
                        summary["skipped"] += 1
                    elif status == "unsupported":
                        summary["unsupported"] += 1
                    else:
                        summary["failed"] += 1
        else:
            for idx, file_path in enumerate(files, start=1):
                self.log(f"[{idx}/{len(files)}] 正在处理: {file_path.name}")
                try:
                    result = self._index_one(str(file_path), manifest, force=force)
                    status = result.get("status")
                    if status == "indexed":
                        summary["indexed"] += 1
                    elif status == "skipped":
                        summary["skipped"] += 1
                    elif status == "unsupported":
                        summary["unsupported"] += 1
                    else:
                        summary["failed"] += 1
                except Exception as exc:
                    summary["failed"] += 1
                except Exception as exc:
                    summary["failed"] += 1
                    self.log(f"处理失败 {file_path.name}: {exc}")
                # 增量保存 manifest:每 10 个文件存一次,避免中途中断全丢
                if idx % 10 == 0:
                    self._save_manifest(manifest)
                    self.log(f"  [checkpoint] 已处理 {idx}/{len(files)}, manifest 已增量保存")

        self._save_manifest(manifest)
        summary["message"] = (
            f"扫描完成，共 {summary['discovered']} 个文件，新增 {summary['indexed']} 个，"
            f"跳过 {summary['skipped']} 个，不支持 {summary['unsupported']} 个，失败 {summary['failed']} 个。"
        )
        self.log(summary["message"])
        return summary

    # ── history management ────────────────────────────────────────────

    def clear_history(self):
        self.history = []
        self.last_query_stats = {
            "retrieved_sources": 0,
            "context_chars": 0,
            "context_bytes": 0,
        }

    def set_history(self, messages):
        normalized = []
        for item in messages or []:
            role = str(item.get("role", "")).strip()
            content = str(item.get("content", "")).strip()
            if role not in {"user", "assistant"} or not content:
                continue
            if role == "assistant" and self._is_llm_failure(content):
                continue
            normalized.append({"role": role, "content": content})
        self.history = normalized[-self.max_history_messages:]

    def get_serializable_history(self):
        return list(self.history)

    @staticmethod
    def _estimate_token_count(text):
        if not text:
            return 0
        return max(1, math.ceil(len(text.encode("utf-8")) / 3.2))

    def _estimate_history_memory(self):
        full_text = "\n".join(item["content"] for item in self.history)
        byte_count = len(full_text.encode("utf-8"))
        char_count = len(full_text)
        return {
            "message_count": len(self.history),
            "turn_count": math.ceil(len(self.history) / 2),
            "char_count": char_count,
            "byte_count": byte_count,
            "approx_tokens": self._estimate_token_count(full_text),
            "approx_kb": round(byte_count / 1024, 2),
        }

    def _build_history_summary(self, older_messages):
        if not older_messages:
            return ""
        lines = []
        for item in older_messages[-16:]:
            label = "用户" if item["role"] == "user" else "助手"
            snippet = re.sub(r"\s+", " ", item["content"]).strip()
            if len(snippet) > 160:
                snippet = snippet[:157] + "..."
            lines.append(f"{label}: {snippet}")
        summary = "\n".join(lines)
        if len(summary) > self.history_summary_chars:
            summary = "...\n" + summary[-(self.history_summary_chars - 4):]
        return summary

    def _compose_history_messages(self):
        if not self.history:
            return []
        recent_count = max(2, self.recent_turn_window * 2)
        recent_messages = self.history[-recent_count:]
        older_messages = self.history[:-recent_count]
        prompt_history = []
        summary = self._build_history_summary(older_messages)
        if summary:
            prompt_history.append(
                {
                    "role": "system",
                    "content": (
                        "以下是更早对话的摘要，请在需要时延续上下文，但以最新问题和最新资料为准：\n"
                        f"{summary}"
                    ),
                }
            )
        prompt_history.extend(recent_messages)
        return prompt_history

    def get_runtime_stats(self):
        return {
            "active_mode": self.get_active_mode(),
            "history": self._estimate_history_memory(),
            "context": dict(self.last_query_stats),
            "limits": {
                "recent_turn_window": self.recent_turn_window,
                "max_history_messages": self.max_history_messages,
                "max_context_chars": self.max_context_chars,
                "retrieval_limit": self.retrieval_limit,
            },
        }

    # ── retrieval ─────────────────────────────────────────────────────

    def _keyword_terms(self, query):
        ascii_terms = re.findall(r"[A-Za-z0-9_\-]{3,}", query.lower())
        cjk_terms = re.findall(r"[一-鿿]{2,}", query)
        cjk_windows = []
        for term in cjk_terms:
            if len(term) <= 6:
                cjk_windows.append(term)
            else:
                cjk_windows.extend(
                    term[i: i + 4] for i in range(0, len(term) - 3, 2)
                )
        seen = set()
        terms = []
        for term in ascii_terms + cjk_windows:
            if term not in seen:
                seen.add(term)
                terms.append(term)
        return terms[:16]

    def _lexical_score(self, point, query_terms):
        """BM25-style lexical relevance bonus."""
        content = point.payload.get("page_content", "")
        content_lower = content.lower()
        score = 0.0
        for term in query_terms:
            count = content_lower.count(term)
            if count:
                score += 1.0 + math.log(1 + count)
        return score

    def _rerank_score(self, point, query_terms):
        content = point.payload.get("page_content", "")
        content_lower = content.lower()
        lexical = self._lexical_score(point, query_terms) if self.enable_hybrid_retrieval else 0
        source_bonus = 0.05 if lexical else 0
        return float(point.score) + min(0.25, lexical * 0.035) + source_bonus

    # ── query & chat ──────────────────────────────────────────────────

    def retrieve_and_chat(self, query):
        normalized = query.strip()

        if len(normalized) <= 4 and normalized.lower() in self.GREETING_QUERIES:
            answer = self._query_llm_sync(normalized, context="")
            self.history.extend(
                [
                    {"role": "user", "content": normalized},
                    {"role": "assistant", "content": answer},
                ]
            )
            self.history = self.history[-self.max_history_messages:]
            return answer

        if self.use_llm_intent_classification:
            intent_template = self.config.get("prompts", {}).get(
                "intent_classification",
                "请分析意图：{query}",
            )
            intent_prompt = intent_template.replace("{query}", normalized)
            try:
                raw_intent = self._query_llm_sync(intent_prompt, context="", is_system_task=True)
                match = re.search(r"\{.*\}", raw_intent, re.DOTALL)
                intent = json.loads(match.group()) if match else {"target_domain": "HYBRID"}
            except Exception:
                intent = {"target_domain": "HYBRID"}
        else:
            intent = self._classify_intent(normalized)

        target_domain = intent.get("target_domain", "HYBRID")
        if target_domain == "CHAT":
            answer = self._query_llm_sync(normalized, context="", domain="CHAT")
            self.history.extend(
                [
                    {"role": "user", "content": normalized},
                    {"role": "assistant", "content": answer},
                ]
            )
            self.history = self.history[-self.max_history_messages:]
            return answer

        context_blocks, source_trace_map = self._retrieve_context(normalized, target_domain)
        context = "\n\n".join(context_blocks)
        self.last_query_stats = {
            "retrieved_sources": len(context_blocks),
            "context_chars": len(context),
            "context_bytes": len(context.encode("utf-8")),
        }

        answer = self._query_llm_sync(normalized, context=context, domain=target_domain)
        if self._is_llm_failure(answer) and context_blocks:
            answer = self._extractive_answer(normalized, context_blocks, answer)

        if target_domain != "CHAT" and source_trace_map:
            used_indices = set(re.findall(r"\[引用编号:\s*(\d+)\]", answer))
            traces = [
                source_trace_map[key]
                for key in sorted(used_indices, key=int)
                if key in source_trace_map
            ]
            if traces:
                answer += "\n\n---\n**参考来源：**\n" + "\n".join(traces)

        self.history.extend(
            [
                {"role": "user", "content": normalized},
                {"role": "assistant", "content": answer},
            ]
        )
        self.history = self.history[-self.max_history_messages:]
        return answer

    def retrieve_and_chat_stream(self, query):
        """Generator: yields (token, is_final, answer) tuples for streaming UI."""
        normalized = query.strip()

        if len(normalized) <= 4 and normalized.lower() in self.GREETING_QUERIES:
            full = ""
            for token in self._query_llm_stream(normalized, context=""):
                full += token
                yield token, False, None
            self.history.extend(
                [
                    {"role": "user", "content": normalized},
                    {"role": "assistant", "content": full},
                ]
            )
            self.history = self.history[-self.max_history_messages:]
            yield "", True, full
            return

        if self.use_llm_intent_classification:
            try:
                intent_template = self.config.get("prompts", {}).get(
                    "intent_classification",
                    "请分析意图：{query}",
                )
                intent_prompt = intent_template.replace("{query}", normalized)
                raw_intent = self._query_llm_sync(intent_prompt, context="", is_system_task=True)
                match = re.search(r"\{.*\}", raw_intent, re.DOTALL)
                intent = json.loads(match.group()) if match else {"target_domain": "HYBRID"}
            except Exception:
                intent = {"target_domain": "HYBRID"}
        else:
            intent = self._classify_intent(normalized)

        target_domain = intent.get("target_domain", "HYBRID")

        if target_domain == "CHAT":
            full = ""
            for token in self._query_llm_stream(normalized, context="", domain="CHAT"):
                full += token
                yield token, False, None
            self.history.extend(
                [
                    {"role": "user", "content": normalized},
                    {"role": "assistant", "content": full},
                ]
            )
            self.history = self.history[-self.max_history_messages:]
            yield "", True, full
            return

        context_blocks, source_trace_map = self._retrieve_context(normalized, target_domain)

        web_count = 0
        if self.web_search_enabled:
            web_results = self._web_search(normalized)
            if web_results:
                total_chars = sum(len(b) for b in context_blocks)
                web_offset = len(context_blocks)
                for i, (title, url, content) in enumerate(web_results):
                    idx = web_offset + i + 1
                    block = f"[引用编号: {idx}] [Web] {title}\nURL: {url}\n内容片段: {content}"
                    if total_chars + len(block) <= self.max_context_chars:
                        context_blocks.append(block)
                        total_chars += len(block)
                        safe_title = title[:80] + ("..." if len(title) > 80 else "")
                        source_trace_map[str(idx)] = (
                            f"* **<a href='{url}' style='color:#7cc7ff; text-decoration:none;'>"
                            f"[{idx}] \U0001f310 {safe_title}</a>**"
                        )
                        if len(context_blocks) >= self.retrieval_limit:
                            break
                web_count = len(web_results)

        context = "\n\n".join(context_blocks)
        self.last_query_stats = {
            "retrieved_sources": len(context_blocks),
            "context_chars": len(context),
            "context_bytes": len(context.encode("utf-8")),
        }
        if web_count:
            self.last_query_stats["web_sources"] = web_count

        full = ""
        has_llm_failure = False
        for token in self._query_llm_stream(normalized, context=context, domain=target_domain):
            full += token
            yield token, False, None

        if self._is_llm_failure(full) and context_blocks:
            fallback = self._extractive_answer(normalized, context_blocks, full)
            yield fallback, True, fallback
            full = fallback
            has_llm_failure = True

        if target_domain != "CHAT" and source_trace_map and not has_llm_failure:
            used_indices = set(re.findall(r"\[引用编号:\s*(\d+)\]", full))
            traces = [
                source_trace_map[key]
                for key in sorted(used_indices, key=int)
                if key in source_trace_map
            ]
            if traces:
                suffix = "\n\n---\n**参考来源：**\n" + "\n".join(traces)
                full += suffix
                yield suffix, False, None

        self.history.extend(
            [
                {"role": "user", "content": normalized},
                {"role": "assistant", "content": full},
            ]
        )
        self.history = self.history[-self.max_history_messages:]
        yield "", True, full

    def _expand_to_parents(self, raw_results, max_expand=20):
        """small-to-big: 把命中 chunk 扩展为同 parent_hash 的完整父段 (优化版 v2)。

        优化策略:
        1. 只扩展 top-K 个结果（默认 20），而非全部 55 个
        2. 按 collection + source_path 分组，批量查询
        3. 使用 LRU 缓存避免重复查询同一 parent_hash
        4. 无 parent_hash 的旧式 chunk 原样返回

        预期性能: 20 点扩展 → 从 ~2.5s 降到 ~0.8-1.2s
        """
        if not raw_results:
            return raw_results

        # 只扩展 top-K，其余原样返回
        to_expand = raw_results[:max_expand]
        pass_through = raw_results[max_expand:]

        # 初始化 parent_hash 缓存（实例级别）
        if not hasattr(self, '_parent_cache'):
            self._parent_cache = {}

        # 按 collection 分组需要扩展的点
        from collections import defaultdict
        groups = defaultdict(list)  # {collection: [(parent_hash, source_path, point_index)]}
        parent_collection = {c: f"MEMEX_{c}" for c in ("SCIENCE", "HUMANITIES", "NOTEBOOK")}

        expanded = [None] * len(to_expand)
        seen_parents = set()

        for idx, point in enumerate(to_expand):
            metadata = point.payload.get("metadata", {})
            parent_hash = metadata.get("parent_hash")

            if not parent_hash:
                # 无 parent_hash，原样返回
                expanded[idx] = point
                continue

            if parent_hash in seen_parents:
                # 已处理过，跳过
                continue
            seen_parents.add(parent_hash)

            source_path = metadata.get("source_path", "")
            domain = metadata.get("domain", "")
            coll = parent_collection.get(domain)

            if not (source_path and coll):
                # 缺少必要信息，原样返回
                expanded[idx] = point
                continue

            groups[coll].append((parent_hash, source_path, idx))

        # 批量查询每个 collection
        for coll, items in groups.items():
            # 按 source_path 进一步分组（减少查询）
            by_source = defaultdict(list)
            for parent_hash, source_path, idx in items:
                by_source[source_path].append((parent_hash, idx))

            for source_path, parent_items in by_source.items():
                # 先检查缓存
                uncached_items = []
                for parent_hash, orig_idx in parent_items:
                    cache_key = (coll, source_path, parent_hash)
                    if cache_key in self._parent_cache:
                        # 使用缓存
                        cached_text = self._parent_cache[cache_key]
                        original_point = to_expand[orig_idx]
                        original_point.payload = dict(original_point.payload)
                        original_point.payload["metadata"] = dict(original_point.payload.get("metadata", {}))
                        original_point.payload["page_content"] = cached_text
                        expanded[orig_idx] = original_point
                    else:
                        uncached_items.append((parent_hash, orig_idx))

                if not uncached_items:
                    continue

                # 构建批量查询：一次查询同一 source_path 的所有未缓存 parent_hash
                should_conditions = [
                    models.FieldCondition(
                        key="metadata.parent_hash",
                        match=models.MatchValue(value=ph)
                    )
                    for ph, _ in uncached_items
                ]

                try:
                    batch_filter = models.Filter(
                        must=[
                            models.FieldCondition(
                                key="metadata.source_path",
                                match=models.MatchValue(value=source_path),
                            ),
                        ],
                        should=should_conditions
                    )

                    found, _ = self.db_client.scroll(
                        collection_name=coll,
                        scroll_filter=batch_filter,
                        limit=500,  # 一次取够
                        with_payload=True,
                    )

                    # 按 parent_hash 分组结果
                    by_parent = defaultdict(list)
                    for p in found:
                        ph = p.payload.get("metadata", {}).get("parent_hash")
                        if ph:
                            by_parent[ph].append(p)

                    # 为每个 parent_hash 生成合并结果并缓存
                    for parent_hash, orig_idx in uncached_items:
                        chunks = by_parent.get(parent_hash, [])

                        if not chunks:
                            # 没找到，用原始点
                            expanded[orig_idx] = to_expand[orig_idx]
                            continue

                        # 按 sub_index 排序
                        chunks.sort(key=lambda p: int(
                            p.payload.get("metadata", {}).get("sub_index", 0)
                        ))

                        # 合并文本
                        merged_text = "\n\n".join(
                            p.payload.get("page_content", "") for p in chunks
                        ).strip()

                        # 缓存结果
                        cache_key = (coll, source_path, parent_hash)
                        self._parent_cache[cache_key] = merged_text

                        # 限制缓存大小（LRU）
                        if len(self._parent_cache) > 1000:
                            # 删除最旧的 100 个
                            keys = list(self._parent_cache.keys())[:100]
                            for k in keys:
                                del self._parent_cache[k]

                        # 直接修改原始点的 payload（避免创建新对象）
                        original_point = to_expand[orig_idx]
                        # 深度复制 payload 以避免修改共享数据
                        original_point.payload = dict(original_point.payload)
                        original_point.payload["metadata"] = dict(original_point.payload.get("metadata", {}))
                        original_point.payload["page_content"] = merged_text
                        original_point.payload["metadata"]["chunk_count"] = len(chunks)
                        expanded[orig_idx] = original_point

                except Exception as e:
                    self.log(f"批量扩展失败 {coll}/{source_path}: {e}")
                    # 回退：逐个处理
                    for parent_hash, idx in uncached_items:
                        expanded[idx] = to_expand[idx]

        # 过滤掉 None（理论上不应该有，但保险起见）
        return [p for p in expanded if p is not None]
    def _retrieve_context(self, query, target_domain="HYBRID"):
        query_vector = self.embeddings.embed_query(query)
        if target_domain in ("SCIENCE", "HUMANITIES", "NOTEBOOK"):
            collections = [f"MEMEX_{target_domain}"]
        else:
            collections = self.COLLECTIONS

        def _q(coll):
            try:
                return self.db_client.query_points(
                    collection_name=coll,
                    query=query_vector,
                    limit=self.per_collection_limit,
                    with_payload=True,
                ).points
            except Exception as exc:
                self.log(f"检索集合失败 {coll}: {exc}")
                return []

        raw_results = []
        with ThreadPoolExecutor(max_workers=min(3, len(collections))) as ex:
            futures = [ex.submit(_q, coll) for coll in collections]
            for fut in as_completed(futures):
                raw_results.extend(fut.result())

        query_terms = self._keyword_terms(query)
        raw_results.sort(key=lambda item: self._rerank_score(item, query_terms), reverse=True)

        if self.enable_reranker and len(raw_results) > 1:
            # 候选数从 max(retrieval_limit*2,60)=88 降到 30:
            # reranker predict 是序列长度主导(GPU batch 无显著加速),
            # 512 字符 × 60 对 ≈ 2.3s,× 30 对 ≈ 1.0s,质量几乎无损而延迟减半。
            candidates = raw_results[:30]
            raw_results = self._rerank(query, candidates)

        # small-to-big:命中点回取父段(parent_hash)补全上下文,不丢信息
        raw_results = self._expand_to_parents(raw_results)

        context_blocks = []
        source_trace_map = {}
        seen_signatures = set()
        total_context_chars = 0

        for point in raw_results:
            metadata = point.payload.get("metadata", {})
            display_name = os.path.basename(
                metadata.get("source_file", metadata.get("source", "未知文件"))
            )
            preview_name = os.path.basename(metadata.get("archive_name", display_name))
            page_num = int(metadata.get("page", 0))
            page_display = f" (第 {page_num + 1} 页)" if "page" in metadata else ""

            content = re.sub(r"\s+", " ", point.payload.get("page_content", "")).strip()
            if not content:
                continue
            if len(content) > self.max_chunk_chars:
                content = content[: self.max_chunk_chars - 3] + "..."

            signature = (
                metadata.get("source_path", display_name),
                metadata.get("page", 0),
                content[:180],
            )
            if signature in seen_signatures:
                continue
            seen_signatures.add(signature)

            header_path = metadata.get("parent_header", "")
            header_prefix = f"[所属章节: {header_path}]\n" if header_path else ""
            block = (
                f"[引用编号: {len(context_blocks) + 1}] 来源文件: {display_name}\n"
                f"{header_prefix}内容片段: {content}"
            )
            if total_context_chars + len(block) > self.max_context_chars:
                if not context_blocks:
                    remaining = max(0, self.max_context_chars - 80)
                    clipped = content[:remaining] + ("..." if len(content) > remaining else "")
                    block = (
                        f"[引用编号: 1] 来源文件: {display_name}\n"
                        f"{header_prefix}内容片段: {clipped}"
                    )
                    context_blocks.append(block)
                break

            context_blocks.append(block)
            total_context_chars += len(block)

            safe_file_name = urllib.parse.quote(preview_name)
            link_url = f"memex://preview?file={safe_file_name}&page={page_num}"
            source_trace_map[str(len(context_blocks))] = (
                f"* **<a href='{link_url}' style='color:#7cc7ff; text-decoration:none;'>"
                f"[{len(context_blocks)}] {display_name}{page_display}</a>**"
            )

            if len(context_blocks) >= self.retrieval_limit:
                break

        return context_blocks, source_trace_map

    # ── LLM helpers ───────────────────────────────────────────────────

    @staticmethod
    def _is_llm_failure(text):
        if not text:
            return True
        failure_markers = [
            "[MEMEX_LLM_ERROR]",
            "AllocationQuota",
            "quota",
            "free tier",
            "HTTPConnectionPool",
            "WinError 10061",
            "Failed to establish a new connection",
        ]
        lowered = text.lower()
        return any(marker.lower() in lowered for marker in failure_markers)

    def _friendly_llm_error(self, exc, provider):
        text = str(exc)
        lowered = text.lower()
        if (
            "allocationquota" in lowered
            or "free tier" in lowered
            or "quota" in lowered
            or "429" in lowered
            or "403" in lowered
        ):
            reason = "当前模型/API 配额不可用"
        elif "10061" in lowered or "connection refused" in lowered or "failed to establish" in lowered:
            reason = f"本地 Ollama 服务未启动或端口不可连接 ({self.OLLAMA_HOST})"
        elif "timed out" in lowered or "timeout" in lowered:
            reason = "模型响应超时"
        else:
            reason = "模型调用失败"
        return f"[MEMEX_LLM_ERROR] {provider}: {reason}。"

    @staticmethod
    def _extractive_answer(query, context_blocks, failure_text):
        snippets = []
        for block in context_blocks[:5]:
            compact = re.sub(r"\s+", " ", block).strip()
            if len(compact) > 520:
                compact = compact[:517] + "..."
            snippets.append(f"- {compact}")
        return (
            "当前生成模型暂不可用，MEMEX 先基于已检索到的本地资料给出可追溯片段。\n\n"
            f"问题：{query}\n\n"
            + "\n".join(snippets)
            + f"\n\n模型状态：{failure_text.replace('[MEMEX_LLM_ERROR]', '').strip()}"
        )

    # ── LLM: sync (non-streaming) ─────────────────────────────────────

    def _query_local_messages(self, messages):
        try:
            payload = {
                "model": self.LOCAL_MODEL_NAME,
                "messages": messages,
                "stream": False,
            }
            response = self.local_session.post(
                f"{self.OLLAMA_HOST}/api/chat",
                json=payload,
                proxies={"http": None, "https": None},
                timeout=180,
            )
            if response.status_code == 200:
                return response.json().get("message", {}).get("content", "")
            return f"[MEMEX_LLM_ERROR] Local: HTTP {response.status_code}."
        except Exception as exc:
            return self._friendly_llm_error(exc, "Local")

    def _query_llm_sync(self, query, context="", domain="SCIENCE", is_system_task=False):
        if is_system_task:
            system_rules = (
                "你是一个严谨的系统路由引擎，必须严格按照要求输出结构化结果，"
                "不要添加寒暄和多余解释。"
            )
            user_content = query
        elif domain == "CHAT":
            system_rules = self.config.get("prompts", {}).get(
                "chat_rules", "你是一个友好的助手。"
            )
            user_content = query
        else:
            prompt_key = "system_rules_cloud" if self.use_external else "system_rules_local"
            system_rules = self.config.get("prompts", {}).get(
                prompt_key, "你是一个基于知识库的问答助手。"
            )
            system_rules += "\n\n请直接输出答案，不要在开头添加标签、前缀或角色名。"
            user_content = (
                f"【参考资料】\n{context}\n\n【当前问题】\n{query}"
                if context
                else query
            )

        messages = [{"role": "system", "content": system_rules}]
        if not is_system_task:
            messages.extend(self._compose_history_messages())
        messages.append({"role": "user", "content": user_content})

        if self.use_external and self.api_client and self.current_api_node:
            model_name = self.config["api_nodes"][self.current_api_node]["MODEL_NAME"]
            try:
                response = self.api_client.chat.completions.create(
                    model=model_name, messages=messages
                )
                return response.choices[0].message.content or ""
            except Exception as exc:
                cloud_error = self._friendly_llm_error(exc, f"API {model_name}")
                local_answer = self._query_local_messages(messages)
                if not self._is_llm_failure(local_answer):
                    return local_answer
                return f"{cloud_error}\n{local_answer}"

        return self._query_local_messages(messages)

    # ── LLM: streaming (local Ollama only) ────────────────────────────

    def _query_llm_stream(self, query, context="", domain="SCIENCE", is_system_task=False):
        if is_system_task:
            system_rules = (
                "你是一个严谨的系统路由引擎，必须严格按照要求输出结构化结果，"
                "不要添加寒暄和多余解释。"
            )
            user_content = query
        elif domain == "CHAT":
            system_rules = self.config.get("prompts", {}).get(
                "chat_rules", "你是一个友好的助手。"
            )
            user_content = query
        else:
            prompt_key = "system_rules_cloud" if self.use_external else "system_rules_local"
            system_rules = self.config.get("prompts", {}).get(
                prompt_key, "你是一个基于知识库的问答助手。"
            )
            system_rules += "\n\n请直接输出答案，不要在开头添加标签、前缀或角色名。"
            if self.web_search_enabled and context:
                system_rules += (
                    "\n联网搜索已启用。参考资料中标注 [Web] 的条目来自互联网实时搜索，"
                    "请与本地资料同等对待，使用 [引用编号: X] 标注所有来源。"
                )
            user_content = (
                f"【参考资料】\n{context}\n\n【当前问题】\n{query}"
                if context
                else query
            )

        messages = [{"role": "system", "content": system_rules}]
        if not is_system_task:
            messages.extend(self._compose_history_messages())
        messages.append({"role": "user", "content": user_content})

        if self.use_external and self.api_client and self.current_api_node:
            model_name = self.config["api_nodes"][self.current_api_node]["MODEL_NAME"]
            try:
                response = self.api_client.chat.completions.create(
                    model=model_name, messages=messages, stream=True
                )
                for chunk in response:
                    delta = chunk.choices[0].delta
                    if delta and delta.content:
                        yield delta.content
                return
            except Exception as exc:
                cloud_error = self._friendly_llm_error(exc, f"API {model_name}")
                yield cloud_error
                return

        try:
            payload = {
                "model": self.LOCAL_MODEL_NAME,
                "messages": messages,
                "stream": True,
            }
            response = self.local_session.post(
                f"{self.OLLAMA_HOST}/api/chat",
                json=payload,
                proxies={"http": None, "https": None},
                timeout=300,
                stream=True,
            )
            if response.status_code != 200:
                yield f"[MEMEX_LLM_ERROR] Local: HTTP {response.status_code}."
                return

            for line in response.iter_lines(decode_unicode=True):
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    token = data.get("message", {}).get("content", "")
                    if token:
                        yield token
                    if data.get("done", False):
                        return
                except json.JSONDecodeError:
                    continue
        except Exception as exc:
            yield self._friendly_llm_error(exc, "Local")
