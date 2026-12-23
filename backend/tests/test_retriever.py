"""T1-07 验证：在线检索（query 改写 / 多路召回 / RRF / Rerank 阈值 / 无依据兜底 / citation 封装 / 降级）。

对应 DoD（TASKS.md T1-07）：给定 query 能召回期望片段并带 citation；低分时返回空并 `rag_hit=false`。
契约：S1-rag.md §4.4 在线步骤 1–8、contracts.md §7.2（citation 事件）、contracts.md 红线 6/10、DI-001。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.db import sqlite_db
from app.db.vector_store import VectorStore
from app.rag.embedding import EmbeddingClient
from app.rag.ingest import ingest_file
from app.rag.retriever import (
    FALLBACK_MESSAGE,
    SNIPPET_MAX_CHARS,
    Retriever,
    rewrite_query,
)
from app.scripts import seed_data

# 测试用小维度（local Qdrant + 本地哈希 embedding 一致）
DIM = 64


@pytest.fixture()
def rag_env(tmp_path: Path):
    """准备检索环境：2 份样例 xlsx（茅台 / 宁德 2026Q3，数值取自 fixture 集）入库到临时 SQLite + local Qdrant。"""
    db_path = tmp_path / "ingest.sqlite"
    store = VectorStore(mode="local", path=tmp_path / "qdrant", dim=DIM)
    embedder = EmbeddingClient(dim=DIM)  # 无 API → 本地哈希兜底（degraded 标注）
    for code, period in (("600519", "2026Q3"), ("300750", "2026Q3")):
        doc_path = tmp_path / "seed" / f"{code}_{period}_report.xlsx"
        doc_path.parent.mkdir(parents=True, exist_ok=True)
        seed_data.write_financial_xlsx(
            seed_data.sample_company(code), period, seed_data.sample_metrics(code, period), doc_path
        )
        result = ingest_file(
            doc_path,
            code,
            period,
            db_path=db_path,
            vector_store=store,
            embedding_client=embedder,
        )
        assert result.status == "success"
    try:
        yield db_path, store, embedder, tmp_path
    finally:
        store.close()


def test_rewrite_query_enriches_synonyms_and_slots() -> None:
    """步骤 1：query 改写补全指标术语 / 股票代码 / 报告期（保留原文，只追加）。"""
    rewritten = rewrite_query("茅台营收多少", {"stock_code": "600519"})
    assert "茅台营收多少" in rewritten  # 原文保留
    assert "营业收入" in rewritten      # 口语“营收”→术语
    assert "600519" in rewritten        # 槽位/别名补全股票代码

    rewritten2 = rewrite_query("宁德时代三季报怎么样", {})
    assert "300750" in rewritten2       # 公司别名 → 代码
    assert "Q3" in rewritten2           # 三季报 → Q3

    # 空 query → 空串（不抛异常）
    assert rewrite_query("", {}) == ""


def test_retrieve_returns_expected_chunk_with_citation(rag_env) -> None:
    """给定 query 能召回期望片段（资产负债率 85）并带 citation（字段 / 编号 / snippet ≤ 200 字）。"""
    db_path, store, embedder, _ = rag_env
    with Retriever(db_path=db_path, vector_store=store, embedding_client=embedder) as retriever:
        result = retriever.retrieve(
            "宁德时代 2026Q3 资产负债率是多少", stock_code="300750", report_period="2026Q3"
        )

    assert result.rag_hit is True
    assert result.fallback_message is None
    assert 1 <= len(result.citations) <= 5  # Top 3–5（S1-rag.md §4.4 在线步骤 5）
    first = result.citations[0]
    assert first.id == 1
    assert first.source == "300750_2026Q3_report.xlsx"
    assert first.score >= 0.35  # 阈值 0.35 以上才保留
    assert len(first.snippet) <= SNIPPET_MAX_CHARS
    # 命中内容与问题相关：表格里有“资产负债率”与宁德 2026Q3 的真实值（取自 fixture 集）
    joined = " ".join(c.snippet for c in result.citations)
    expected_debt = seed_data.sample_metrics("300750", "2026Q3")["debt_ratio"]
    assert "资产负债率" in joined
    assert f"{expected_debt:.1f}" in joined
    # DI-001：stock_code 槽位有值必带 → 全部命中都属于 300750（不会混入 600519）
    assert all("600519" not in c.source for c in result.citations)
    assert all(c.chunk_id for c in result.citations)  # citation 与 chunk 一一对应（chunk_id 非空）
    # citation 事件体字段与 contracts.md §7.2 / SSECitationEvent 对齐
    event = first.to_event_dict()
    assert set(event) == {"type", "id", "source", "source_url", "page", "section", "snippet", "score", "suspicious"}
    assert event["type"] == "citation"
    # 检索调试信息（trace 埋点用）：向量/BM25 召回数与 rerank 命中数
    assert result.debug["bm25_hits"] >= 1
    assert result.debug["rerank_hits"] == len(result.citations)
    assert result.debug["top_score"] >= 0.35


def test_retrieve_respects_stock_code_filter(rag_env) -> None:
    """stock_code 过滤生效：查茅台只返回 600519 文档的片段（1297.5 营业收入）。"""
    db_path, store, embedder, _ = rag_env
    with Retriever(db_path=db_path, vector_store=store, embedding_client=embedder) as retriever:
        result = retriever.retrieve("贵州茅台 2026Q3 营业收入多少", stock_code="600519", report_period="2026Q3")

    assert result.rag_hit is True
    assert all("600519" in c.source for c in result.citations)
    joined = " ".join(c.snippet for c in result.citations)
    expected_revenue = seed_data.sample_metrics("600519", "2026Q3")["revenue"]
    assert "营业收入" in joined and f"{expected_revenue:.1f}" in joined


def test_low_score_query_returns_empty_and_rag_hit_false(rag_env) -> None:
    """步骤 6 无依据兜底：无关/低分 query → citations 空、rag_hit=false、显式 fallback_message（不生成式猜）。"""
    db_path, store, embedder, _ = rag_env
    with Retriever(db_path=db_path, vector_store=store, embedding_client=embedder) as retriever:
        for query in ("今天天气怎么样", "帮我写一首诗", "怎么申请年假"):
            result = retriever.retrieve(query)
            assert result.rag_hit is False, query
            assert result.chunks == [] and result.citations == [], query
            assert result.fallback_message == FALLBACK_MESSAGE, query
            assert result.debug["rerank_hits"] == 0, query


def test_top_k_is_clamped_to_3_5(rag_env) -> None:
    """S1-rag.md §4.4 在线步骤 5：最终保留 Top 3–5（传更大 top_k 也不超过 5）。"""
    db_path, store, embedder, _ = rag_env
    with Retriever(db_path=db_path, vector_store=store, embedding_client=embedder) as retriever:
        result = retriever.retrieve("宁德时代 2026Q3 资产负债率", top_k=99)
    assert result.rag_hit is True
    assert len(result.chunks) <= 5
    assert len(result.citations) == len(result.chunks)


def test_invalid_slot_params_rejected(rag_env) -> None:
    """红线 2：检索入参（stock_code / report_period）同样先过正则，非法抛 InvalidQueryParam（4001）。"""
    db_path, store, embedder, _ = rag_env
    with Retriever(db_path=db_path, vector_store=store, embedding_client=embedder) as retriever:
        with pytest.raises(sqlite_db.InvalidQueryParam):
            retriever.retrieve("资产负债率", stock_code="12345X")
        with pytest.raises(sqlite_db.InvalidQueryParam):
            retriever.retrieve("资产负债率", report_period="2026Q5")


def test_qdrant_unavailable_degrades_to_bm25(rag_env) -> None:
    """红线 10：Qdrant 不可达 → 只用 BM25 + SQLite 仍能召回，degraded=True 且记原因。"""
    db_path, _store, embedder, tmp_path = rag_env
    dead_store = VectorStore(mode="remote", url="http://127.0.0.1:1", timeout_s=1, dim=DIM)
    with Retriever(db_path=db_path, vector_store=dead_store, embedding_client=embedder) as retriever:
        result = retriever.retrieve("宁德时代 2026Q3 资产负债率", stock_code="300750", report_period="2026Q3")
    assert result.rag_hit is True  # BM25 兜底命中
    assert result.degraded is True
    assert any(reason.startswith("qdrant_unavailable") for reason in result.debug["degraded_reasons"])
    assert result.debug["vector_hits"] == 0


def test_rerank_api_failure_falls_back_to_local(rag_env) -> None:
    """红线 10：RERANK_MODE=api 但 API 不可达 → 本地启发式兜底，degraded=True 且记 rerank_api_fallback。"""
    db_path, store, embedder, _ = rag_env
    with Retriever(
        db_path=db_path,
        vector_store=store,
        embedding_client=embedder,
        rerank_mode="api",
        rerank_api_url="http://127.0.0.1:1/rerank",
        rerank_api_key="dummy-not-a-real-key",
        rerank_model="dummy-rerank",
        rerank_timeout_s=1,
    ) as retriever:
        result = retriever.retrieve("宁德时代 2026Q3 资产负债率", stock_code="300750", report_period="2026Q3")
    assert result.rag_hit is True
    assert result.degraded is True
    assert "rerank_api_fallback" in result.debug["degraded_reasons"]
    assert result.debug["rerank_source"] == "local_fallback"
