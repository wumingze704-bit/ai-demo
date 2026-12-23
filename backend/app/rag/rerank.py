"""Rerank 精排（契约：design/docs/S1-rag.md §4.4 在线步骤 5；contracts.md §八 RERANK_*；红线 10 降级）。

- `RERANK_MODE=api`：调 `RERANK_API_URL`（`RERANK_MODEL_NAME` + Bearer `RERANK_API_KEY`）；失败 → 本地启发式兜底（degraded=True）；
- `RERANK_MODE=local`（Demo 默认）：本地启发式 `rerank_local`：**0.6 * 归一化 BM25 分 + 0.4 * 余弦分**；
- 阈值：`score ≥ 0.35` 才保留（S1-rag.md §4.4 在线步骤 5）；最终由 retriever 取 Top 3–5。

为什么本地启发式用“绝对归一化”而不是候选集内 min-max：min-max 会让最高分永远等于 1.0，
阈值 0.35 就失去意义（无关查询也能过阈）；绝对归一化下无关查询得分接近 0 → 才能 `rag_hit=false`（无依据兜底）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Sequence

logger = logging.getLogger(__name__)

# S1-rag.md §4.4 在线步骤 5：Rerank 分数阈值（不达标丢弃）
RERANK_SCORE_THRESHOLD = 0.35
# S1-rag.md §4.4 在线步骤 5：Rerank 后取 Top 3–5
RERANK_TOP_MIN = 3
RERANK_TOP_MAX = 5

# 本地启发式权重（S1-rag.md §4.4 在线步骤 5：0.6*归一化 BM25 分 + 0.4*余弦分）
BM25_WEIGHT = 0.6
VECTOR_WEIGHT = 0.4
# BM25 绝对归一化的半饱和点：bm25_norm = s / (s + BM25_HALF)（单调递增，落在 [0,1)）
# 按 seed 语料（BM25Plus）实测标定：
#   相关查询 top 分 ≈ 1.4–42 → norm ≈ 0.63–0.98（远高于 0.35 阈值；即使再叠加 0.4 权重也稳过阈值）；
#   无关查询 top 分 = 0 → norm = 0（无候选 → rag_hit=false）。
BM25_HALF = 0.8

# Rerank API 调用超时（秒）
RERANK_TIMEOUT_S = 10.0
# 送给 Rerank API 的文档文本截断长度（控制请求体大小）
_RERANK_TEXT_LIMIT = 1000


@dataclass
class Candidate:
    """RAG 候选（RRF 融合后、Rerank 前后共用；字段与 chunk 元数据对齐 contracts.md §5.2 payload）。"""

    chunk_id: str
    doc_id: str
    text: str
    stock_code: str | None = None
    report_period: str | None = None
    section: str | None = None
    page: int | None = None
    source_file: str | None = None
    source_url: str | None = None       # 公告链接（S1-rag.md §4.4 在线步骤 7：citation 带链接）
    suspicious: bool = False            # 入库扫描命中注入特征（红线 12：标记交给 S6 决定怎么用）
    vector_score: float | None = None   # Qdrant 余弦相似度（向量路召回）
    bm25_score: float | None = None     # BM25Okapi 原始分（关键词路召回）
    rrf_score: float = 0.0              # RRF 融合分（k=60）
    rerank_score: float | None = None   # Rerank 精排分（阈值 ≥ 0.35 才保留）


@dataclass
class RerankOutcome:
    """rerank() 结果：已排序候选 + 是否降级 + 来源（api / local / local_fallback）。"""

    candidates: list[Candidate] = field(default_factory=list)
    degraded: bool = False
    source: str = "local"


def _clamp01(value: float) -> float:
    """把分数夹到 [0, 1]（余弦相似度可能为负/大于 1 的极端情况，统一口径）。"""
    return max(0.0, min(1.0, float(value)))


def normalize_bm25(score: float | None) -> float | None:
    """BM25 分绝对归一化：`s / (s + BM25_HALF)`（单调递增，落在 [0,1)）；None 透传。"""
    if score is None:
        return None
    if score <= 0:
        return 0.0
    return float(score) / (float(score) + BM25_HALF)


def rerank_local(query: str, candidates: Sequence[Candidate]) -> list[Candidate]:
    """本地启发式 Rerank：0.6 * 归一化 BM25 分 + 0.4 * 余弦分（S1-rag.md §4.4 在线步骤 5）。

    - 只有一路分数（例如 Qdrant 不可用时只剩 BM25）→ 直接用该路分数（不做 0.6 折损，保证降级时仍能召回）；
    - 结果写回 `candidate.rerank_score` 并按分数降序返回。
    `query` 参数保留用于接口对称（API 模式需要 query；本地模式只用候选自带的 BM25/余弦分）。
    """
    del query  # 本地启发式不需要重新打分：分数已在召回阶段算好
    scored: list[Candidate] = []
    for candidate in candidates:
        bm25_norm = normalize_bm25(candidate.bm25_score)
        cosine = _clamp01(candidate.vector_score) if candidate.vector_score is not None else None
        if bm25_norm is not None and cosine is not None:
            score = BM25_WEIGHT * bm25_norm + VECTOR_WEIGHT * cosine
        elif bm25_norm is not None:
            score = bm25_norm
        elif cosine is not None:
            score = cosine
        else:
            score = 0.0
        candidate.rerank_score = round(score, 6)
        scored.append(candidate)
    scored.sort(key=lambda item: (item.rerank_score or 0.0, item.rrf_score), reverse=True)
    return scored


def _parse_api_rerank(payload: Any, count: int) -> list[float]:
    """解析常见 Rerank API 响应：`{results:[{index, relevance_score|score}]}` 或 `{data:[...]}`。"""
    if isinstance(payload, dict):
        items = payload.get("results") or payload.get("data")
        if isinstance(items, list):
            scores = [0.0] * count
            for item in items:
                if not isinstance(item, dict):
                    continue
                index = item.get("index")
                if not isinstance(index, int) or not 0 <= index < count:
                    continue
                raw = item.get("relevance_score", item.get("score", 0.0))
                scores[index] = float(raw)
            return scores
    raise ValueError("无法解析 Rerank API 响应结构")


def _rerank_via_api(
    query: str, candidates: Sequence[Candidate], *, api_url: str, api_key: str, model: str, timeout_s: float
) -> list[float]:
    """调用云端 Rerank API（失败抛异常 → 上层转本地兜底，红线 10）。"""
    import httpx

    body = {
        "model": model,
        "query": query,
        "documents": [candidate.text[:_RERANK_TEXT_LIMIT] for candidate in candidates],
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    with httpx.Client(timeout=timeout_s) as client:
        response = client.post(api_url, json=body, headers=headers)
        response.raise_for_status()
        return _parse_api_rerank(response.json(), len(candidates))


def rerank(
    query: str,
    candidates: Sequence[Candidate],
    *,
    mode: str = "local",
    api_url: str = "",
    api_key: str = "",
    model: str = "",
    timeout_s: float = RERANK_TIMEOUT_S,
) -> RerankOutcome:
    """Rerank 调度：`api` 模式调云端（失败降级）；`local` 模式走本地启发式（S1-rag.md §4.4 在线步骤 5）。

    返回 `RerankOutcome`：`candidates` 已按精排分降序；`degraded=True` 表示 API 不可达已降级本地（红线 10）。
    """
    items = list(candidates)
    if not items:
        return RerankOutcome(candidates=[], degraded=False, source="local")
    if mode == "api":
        from app.config import is_placeholder

        if not is_placeholder(api_url) and not is_placeholder(api_key):
            try:
                scores = _rerank_via_api(
                    query, items, api_url=api_url, api_key=api_key, model=model, timeout_s=timeout_s
                )
                for candidate, score in zip(items, scores):
                    candidate.rerank_score = round(_clamp01(score), 6)
                items.sort(key=lambda item: (item.rerank_score or 0.0, item.rrf_score), reverse=True)
                return RerankOutcome(candidates=items, degraded=False, source="api")
            except Exception as exc:  # noqa: BLE001 - 任何 API 失败都降级本地（红线 10）
                logger.warning("Rerank API 调用失败，降级为本地启发式：%s: %s", type(exc).__name__, exc)
                return RerankOutcome(candidates=rerank_local(query, items), degraded=True, source="local_fallback")
    # mode == "local"（默认）或 api 模式缺 URL/Key → 本地启发式（配置即本地，不算降级）
    return RerankOutcome(candidates=rerank_local(query, items), degraded=False, source="local")
