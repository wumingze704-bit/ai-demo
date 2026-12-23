"""在线检索（契约：design/docs/S1-rag.md §4.4 在线步骤 1–8；红线 10 降级；红线 6 引用封装；DI-001 过滤口径）。

流水线（`Retriever.retrieve`）：
1. query 改写 `rewrite_query(original, slots)`（补全股票代码/报告期/指标同义词，口语→术语）；
2. 过滤：`stock_code` 有值必带（Qdrant filter），缺省不强行过滤；`report_period` 有值才带；`active=true`（DI-001）；
3. 多路召回：向量（Qdrant top20、score_threshold≈0.2）+ 关键词（BM25 top20）；
4. RRF(k=60) 融合 → 按 chunk_id 去重 → Top 20 候选；
5. Rerank（api / 本地启发式）→ 取 Top 3–5，保留 `score ≥ 0.35`；
6. 无依据兜底：0 条达标 → `rag_hit=false` + `fallback_message="知识库未找到相关依据（已降级）"`（不调用生成式“猜”）；
7. 引用封装：每条选中 chunk 生成 `citation_id`(1..n) 与 `{source, page, section, snippet(≤200字), score}`；
8. 上下文压缩（用 deepseek-flash 抽证据句，`EVIDENCE_COMPRESS`）由 S3 生成节点按开关实现（S1 不做 LLM 调用）。

降级（红线 10）：
- Qdrant 不可达 → 只用 BM25 + SQLite，`degraded=True`；
- Embedding API 不可用 → 本地哈希向量（`degraded=True`）；
- Rerank API 不可达 → 本地启发式（`degraded=True`）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from app.db import sqlite_db
from app.db.vector_store import VectorHit, VectorStore, VectorStoreUnavailable, default_vector_store
from app.rag.bm25_index import BM25Index, Bm25Doc
from app.rag.embedding import EmbeddingClient, default_embedding_client
from app.rag.rerank import (
    RERANK_SCORE_THRESHOLD,
    RERANK_TIMEOUT_S,
    RERANK_TOP_MAX,
    RERANK_TOP_MIN,
    Candidate,
    rerank,
)

logger = logging.getLogger(__name__)

# S1-rag.md §4.4 在线步骤 3/4/5 的检索参数
VECTOR_TOP_K = 20                # 向量路召回条数
VECTOR_SCORE_THRESHOLD = 0.2     # 向量路分数阈值（≈0.2）
BM25_TOP_K = 20                  # 关键词路召回条数
RRF_K = 60                       # RRF 平滑常数 k=60（S1-rag.md §4.4 在线步骤 4）
RRF_TOP_K = 20                   # RRF 融合后候选数量（Top 20）
SNIPPET_MAX_CHARS = 200          # citation 片段 ≤ 200 字（S1-rag.md §4.4 在线步骤 7）

# 无依据兜底话术（S1-rag.md §4.4 在线步骤 6：显式说明“知识库未找到相关依据（已降级）”）
FALLBACK_MESSAGE = "知识库未找到相关依据（已降级）"

# ---- query 改写用的口语 → 术语同义词（S1-rag.md §4.4 在线步骤 1；与 seed 的 10 个指标名对齐）----
_METRIC_SYNONYMS: tuple[tuple[str, str], ...] = (
    ("营收", "营业收入"),
    ("营业额", "营业收入"),
    ("收入", "营业收入"),
    ("净利润", "归母净利润"),
    ("总资产", "资产总计"),
    ("总负债", "负债合计"),
    ("负债率", "资产负债率"),
    ("杠杆率", "资产负债率"),
    ("毛利率", "毛利率"),
    ("经营现金流", "经营活动产生的现金流量净额"),
    ("现金流", "经营活动产生的现金流量净额"),
    ("研发投入", "研发费用"),
    ("研发支出", "研发费用"),
    ("roe", "净资产收益率"),
)
# 公司别名 → (股票代码, 公司名)；命中且 query 里没有代码时补全
_STOCK_ALIASES: tuple[tuple[str, str, str], ...] = (
    ("贵州茅台", "600519", "贵州茅台"),
    ("茅台", "600519", "贵州茅台"),
    ("宁德时代", "300750", "宁德时代"),
    ("宁德", "300750", "宁德时代"),
)
# 报告期口语 → 季度/半年度后缀（Demo seed 口径）
_PERIOD_HINTS: tuple[tuple[str, str], ...] = (
    ("一季报", "Q1"),
    ("三季报", "Q3"),
    ("中报", "H1"),
    ("半年报", "H1"),
    ("年报", "FY"),
)


def rewrite_query(original: str, slots: dict[str, Any] | None = None) -> str:
    """query 改写：在原始 query 后补全“指标术语 / 股票代码 / 报告期”（S1-rag.md §4.4 在线步骤 1）。

    真实检索使用**改写后的完整 query**（向量 + BM25 都用它）；保留原文不替换，只追加术语，
    避免丢失用户口语里可能有用的信息。`slots` 里已有 stock_code / report_period 时也会补进 query（若原文未提及）。
    """
    text = (original or "").strip()
    if not text:
        return ""
    lowered = text.lower()
    additions: list[str] = []
    # 1) 指标同义词：口语存在、术语未出现 → 追加术语
    for alias, canonical in _METRIC_SYNONYMS:
        if alias in lowered and canonical not in text:
            additions.append(canonical)
    # 2) 公司别名 → 补全“公司名 6位代码”
    for alias, code, name in _STOCK_ALIASES:
        if alias in text and code not in text:
            additions.append(f"{name} {code}")
            break
    # 3) 报告期口语（三季报 → Q3）
    upper_text = text.upper()
    for alias, term in _PERIOD_HINTS:
        if alias in text and term not in upper_text:
            additions.append(term)
            break
    # 4) 槽位补全（slots 里的代码/报告期原文没提到时追加）
    slot_data = slots or {}
    slot_code = slot_data.get("stock_code")
    if slot_code and str(slot_code) not in text:
        name = next((name for _, code, name in _STOCK_ALIASES if code == str(slot_code)), "")
        additions.append(f"{name} {slot_code}".strip())
    slot_period = slot_data.get("report_period")
    if slot_period and str(slot_period) not in text:
        additions.append(str(slot_period))
    # 去重保序（且不重复追加原文里已有的词）
    seen: set[str] = set()
    unique: list[str] = []
    for item in additions:
        if item and item not in seen and item not in text:
            seen.add(item)
            unique.append(item)
    return " ".join([text, *unique]).strip()


@dataclass(frozen=True)
class Citation:
    """引用（S1-rag.md §4.4 在线步骤 7；contracts.md §7.2 `citation` 事件字段逐字对齐）。"""

    id: int
    source: str
    page: int | None
    section: str | None
    snippet: str
    score: float
    chunk_id: str = ""
    source_url: str | None = None       # 公告链接（S1-rag.md §3.4 / contracts.md §7.2 citation 带链接）
    suspicious: bool = False            # 入库扫描命中注入特征（红线 12：标记随 citation 交给 S6）

    def to_event_dict(self) -> dict[str, Any]:
        """转成 SSE `citation` 事件体（type=citation；与 contracts.md §7.2 的 citation 事件字段一致）。"""
        return {
            "type": "citation",
            "id": self.id,
            "source": self.source,
            "source_url": self.source_url,
            "page": self.page,
            "section": self.section,
            "snippet": self.snippet,
            "score": self.score,
            "suspicious": self.suspicious,
        }


@dataclass
class RetrievalResult:
    """一次在线检索的完整结果（供 financial_agent 生成证据 / citation 透传）。"""

    query: str                                              # 用户原始 query
    search_query: str                                       # 改写后的检索 query
    chunks: list[Candidate] = field(default_factory=list)   # Rerank 后保留的 Top 3–5
    citations: list[Citation] = field(default_factory=list) # 与 chunks 一一对应的 citation（1..n）
    rag_hit: bool = False                                   # 是否有达标依据（False → 走无依据兜底）
    degraded: bool = False                                  # 是否走了降级路径（红线 10）
    fallback_message: str | None = None                     # rag_hit=False 时的显式说明
    debug: dict[str, Any] = field(default_factory=dict)     # 各路段命中数 / top_score / 降级原因（trace 用）


def _rrf_merge(
    vector_hits: Sequence[VectorHit],
    bm25_hits: Sequence[tuple[Bm25Doc, float]],
    *,
    k: int = RRF_K,
) -> list[Candidate]:
    """RRF(k=60) 融合两路召回并按 chunk_id 去重（S1-rag.md §4.4 在线步骤 4）。

    融合分 = Σ 1/(k + rank)（rank 从 1 起；同一 chunk 被两路召回则两份贡献相加）；
    融合后按 rrf_score 降序取 Top 20 进入 Rerank。
    """
    merged: dict[str, Candidate] = {}
    for rank, hit in enumerate(vector_hits, start=1):
        candidate = merged.get(hit.chunk_id)
        if candidate is None:
            candidate = Candidate(
                chunk_id=hit.chunk_id,
                doc_id=hit.doc_id,
                text=hit.text,
                stock_code=hit.stock_code,
                report_period=hit.report_period,
                section=hit.section,
                page=hit.page,
                source_file=hit.source_file,
                source_url=hit.source_url,
                suspicious=hit.suspicious,
            )
            merged[hit.chunk_id] = candidate
        candidate.vector_score = hit.score
        candidate.rrf_score += 1.0 / (k + rank)
    for rank, (doc, score) in enumerate(bm25_hits, start=1):
        candidate = merged.get(doc.chunk_id)
        if candidate is None:
            candidate = Candidate(
                chunk_id=doc.chunk_id,
                doc_id=doc.doc_id,
                text=doc.text,
                stock_code=doc.stock_code,
                report_period=doc.report_period,
                section=doc.section,
                page=doc.page,
                source_file=doc.source_file,
                source_url=doc.source_url,
                suspicious=doc.suspicious,
            )
            merged[doc.chunk_id] = candidate
        candidate.bm25_score = score
        candidate.rrf_score += 1.0 / (k + rank)
    ranked = sorted(merged.values(), key=lambda item: item.rrf_score, reverse=True)
    return ranked[:RRF_TOP_K]


class Retriever:
    """在线检索器（向量 + BM25 多路召回 → RRF → Rerank → citation）。

    依赖可注入：`vector_store`（Qdrant）、`embedding_client`、`db_path`（SQLite）。
    缺省按 `.env` / 环境变量构造（无 `.env` 时走 local 模式 + 本地嵌入兜底）。
    """

    def __init__(
        self,
        *,
        db_path: Path | str | None = None,
        vector_store: VectorStore | None = None,
        embedding_client: EmbeddingClient | None = None,
        rerank_mode: str = "local",
        rerank_api_url: str = "",
        rerank_api_key: str = "",
        rerank_model: str = "",
        rerank_timeout_s: float = RERANK_TIMEOUT_S,
    ) -> None:
        self.db_path = db_path
        self.vector_store = vector_store if vector_store is not None else default_vector_store()
        self.embedding_client = embedding_client if embedding_client is not None else default_embedding_client()
        self.rerank_mode = rerank_mode
        self.rerank_api_url = rerank_api_url
        # Rerank Key 只存实例属性，不写日志（红线 1）
        self._rerank_api_key = rerank_api_key
        self.rerank_model = rerank_model
        self.rerank_timeout_s = rerank_timeout_s

    @classmethod
    def from_settings(
        cls,
        settings: Any,
        *,
        db_path: Path | str | None = None,
        vector_store: VectorStore | None = None,
        embedding_client: EmbeddingClient | None = None,
    ) -> "Retriever":
        """从 `app.config.Settings` 构造（RERANK_* / QDRANT_* / EMBEDDING_* 全部来自 contracts.md §八 变量）。"""
        api_key = getattr(settings, "rerank_api_key", "")
        if hasattr(api_key, "get_secret_value"):
            api_key = api_key.get_secret_value()
        return cls(
            db_path=db_path,
            vector_store=vector_store if vector_store is not None else VectorStore.from_settings(settings),
            embedding_client=(
                embedding_client if embedding_client is not None else EmbeddingClient.from_settings(settings)
            ),
            rerank_mode=settings.rerank_mode,
            rerank_api_url=settings.rerank_api_url,
            rerank_api_key=api_key,
            rerank_model=settings.rerank_model_name,
        )

    def retrieve(
        self,
        query: str,
        *,
        stock_code: str | None = None,
        report_period: str | None = None,
        top_k: int = RERANK_TOP_MAX,
        owner_user_id: str | None = None,
    ) -> RetrievalResult:
        """执行一次在线检索（S1-rag.md §4.4 在线步骤 1–7）。

        - `stock_code` / `report_period`：槽位值（给定时先过正则，非法抛 `InvalidQueryParam` → 4001）；
          有值则作为过滤条件（Qdrant filter + BM25 filter），缺省不强行过滤（DI-001）；
        - `top_k`：最终保留条数（按 S1-rag.md §4.4 在线步骤 5 夹到 3–5）；
        - `owner_user_id`：当前用户（红线 9 / 在线步骤 2）——两路召回都只取「公共文档或本人上传」的 chunk；
          缺省（None）只看公共文档，评测 / 脚本默认走这条；
        - 返回 `RetrievalResult`：`rag_hit=False` 表示 0 条达标（调用方走无依据兜底，不生成式“猜”）。
        """
        if stock_code is not None:
            sqlite_db.validate_stock_code(stock_code)
        if report_period is not None:
            sqlite_db.validate_report_period(report_period)
        effective_top_k = max(RERANK_TOP_MIN, min(RERANK_TOP_MAX, int(top_k)))

        slots = {"stock_code": stock_code, "report_period": report_period}
        search_query = rewrite_query(query, slots)  # 步骤 1：query 改写
        degraded = False
        degraded_reasons: list[str] = []

        # 步骤 3a：关键词路（BM25 语料从 SQLite active chunk 重建；SQLite 不可用 → 空 + 降级标记）
        bm25_hits: list[tuple[Bm25Doc, float]] = []
        try:
            index = BM25Index.from_sqlite(
                self.db_path,
                stock_code=stock_code,
                report_period=report_period,
                owner_user_id=owner_user_id,
            )
            bm25_hits = index.get_top_n(search_query, BM25_TOP_K)
        except sqlite_db.SqliteDbError as exc:
            degraded = True
            degraded_reasons.append(f"sqlite_unavailable: {exc}")

        # 步骤 3b：向量路（embedding → Qdrant；Qdrant 不可达 → 仅 BM25，红线 10）
        vector_hits: list[VectorHit] = []
        embed_result = self.embedding_client.embed([search_query] if search_query else [])
        if embed_result.degraded:
            degraded = True
            degraded_reasons.append("embedding_local_fallback")
        if embed_result.vectors:
            try:
                vector_hits = self.vector_store.search_financial_docs(
                    embed_result.vectors[0],
                    top_k=VECTOR_TOP_K,
                    score_threshold=VECTOR_SCORE_THRESHOLD,
                    stock_code=stock_code,      # DI-001：有值必带，缺省不强行过滤
                    report_period=report_period,
                    active=True,                # contracts.md §5.2：只检索当前有效版本
                    owner_user_id=owner_user_id,  # 红线 9：公共文档或本人上传
                )
            except VectorStoreUnavailable as exc:
                degraded = True
                degraded_reasons.append(f"qdrant_unavailable: {exc}")

        # 步骤 4：RRF(k=60) 融合 + 按 chunk_id 去重 + Top 20
        candidates = _rrf_merge(vector_hits, bm25_hits)
        debug: dict[str, Any] = {
            "bm25_hits": len(bm25_hits),
            "vector_hits": len(vector_hits),
            "rrf_candidates": len(candidates),
            "degraded_reasons": degraded_reasons,
            "rerank_hits": 0,
            "top_score": 0.0,
        }
        if not candidates:
            # 两路都没有召回 → 无依据兜底（步骤 6）
            return RetrievalResult(
                query=query,
                search_query=search_query,
                rag_hit=False,
                degraded=degraded,
                fallback_message=FALLBACK_MESSAGE,
                debug=debug,
            )

        # 步骤 5：Rerank（api / 本地启发式；API 失败 → 降级本地并标记）
        outcome = rerank(
            search_query,
            candidates,
            mode=self.rerank_mode,
            api_url=self.rerank_api_url,
            api_key=self._rerank_api_key,
            model=self.rerank_model,
            timeout_s=self.rerank_timeout_s,
        )
        if outcome.degraded:
            degraded = True
            degraded_reasons.append("rerank_api_fallback")

        # 阈值 score ≥ 0.35 才保留；取 Top 3–5
        kept = [
            candidate
            for candidate in outcome.candidates
            if (candidate.rerank_score or 0.0) >= RERANK_SCORE_THRESHOLD
        ][:effective_top_k]
        debug["rerank_hits"] = len(kept)
        debug["rerank_source"] = outcome.source
        debug["top_score"] = round(
            max((candidate.rerank_score or 0.0 for candidate in outcome.candidates), default=0.0), 4
        )

        if not kept:
            # 全部低于阈值 → 无依据兜底（不调用生成式“猜”）
            return RetrievalResult(
                query=query,
                search_query=search_query,
                rag_hit=False,
                degraded=degraded,
                fallback_message=FALLBACK_MESSAGE,
                debug=debug,
            )

        # 步骤 7：引用封装（citation_id 1..n；snippet ≤ 200 字；与 SSECitationEvent 字段一致）
        citations = [
            Citation(
                id=position + 1,
                source=candidate.source_file or "",
                page=candidate.page,
                section=candidate.section,
                snippet=candidate.text[:SNIPPET_MAX_CHARS],
                score=round(candidate.rerank_score or 0.0, 4),
                chunk_id=candidate.chunk_id,
                source_url=candidate.source_url,      # 公告链接（S1-rag.md §4.4 在线步骤 7）
                suspicious=candidate.suspicious,      # 红线 12：把扫描标记交给下游（S6 决定是否降级）
            )
            for position, candidate in enumerate(kept)
        ]
        return RetrievalResult(
            query=query,
            search_query=search_query,
            chunks=kept,
            citations=citations,
            rag_hit=True,
            degraded=degraded,
            fallback_message=None,
            debug=debug,
        )

    def close(self) -> None:
        """释放 Qdrant 连接（local 模式释放目录锁；脚本/测试用完调用或走 with）。"""
        self.vector_store.close()

    def __enter__(self) -> "Retriever":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


def default_retriever(*, db_path: Path | str | None = None) -> Retriever:
    """按 `.env` / 环境变量构造 Retriever；无 `.env`（缺必填）时退回默认配置（local + 本地兜底）。"""
    from app.config import Settings, SettingsError, get_settings

    try:
        settings = get_settings()
    except SettingsError:
        settings = Settings()
    return Retriever.from_settings(settings, db_path=db_path)
