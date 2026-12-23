"""T1-03 验证：Qdrant local/remote 切换、两集合创建、payload/索引、filter 检索、版本失效、降级信号。

对应 DoD（TASKS.md T1-03）：local 模式可建集合/写入/检索；remote 失败时给降级标记。
契约：contracts.md §5.2、S1-rag.md §1.3、S2-infra.md §4.9、红线 10。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import Settings
from app.db.vector_store import (
    FINANCIAL_DOCS,
    PAYLOAD_TEXT_LIMIT,
    USER_MEMORY,
    FinancialChunkPoint,
    VectorStore,
    VectorStoreUnavailable,
)

# 测试用的小维度（不超过真实 1024 维，但足够验证 upsert / 过滤 / 检索逻辑）
DIM = 8
# 固定单位向量：向量路检索对所有点得分相同（1.0），断言过滤逻辑时不依赖 embedding 模型
UNIT_VECTOR = [1.0] + [0.0] * (DIM - 1)


def _chunk(
    chunk_id: str,
    *,
    doc_id: str = "doc_a",
    stock_code: str = "600519",
    version: int = 1,
    text: str = "贵州茅台 2026Q3 营业收入 1297.5 亿元",
) -> FinancialChunkPoint:
    """构造一条 financial_docs chunk（字段与 contracts.md §5.2 payload 对齐）。"""
    return FinancialChunkPoint(
        doc_id=doc_id,
        chunk_id=chunk_id,
        stock_code=stock_code,
        report_period="2026Q3",
        section="主要财务指标",
        page=1,
        source_file="600519_2026Q3_report.xlsx",
        version=version,
        content_hash=f"hash_{chunk_id}",
        text=text,
    )


def test_payload_truncates_text_to_1000_chars() -> None:
    """contracts.md §5.2：payload 的 text 字段截断到 1000 字（控制存储/带宽，不影响引用片段）。"""
    chunk = _chunk("chunk-long", text="甲" * (PAYLOAD_TEXT_LIMIT + 500))
    payload = chunk.payload()
    assert len(payload["text"]) == PAYLOAD_TEXT_LIMIT
    # payload 字段名逐字对齐 contracts.md §5.2（+ S1 新增的 source_url / suspicious / owner_user_id）
    assert set(payload) == {
        "doc_id", "chunk_id", "stock_code", "report_period", "section", "page",
        "source_file", "source_url", "version", "content_hash", "active", "suspicious",
        "owner_user_id", "text",
    }


def test_local_mode_creates_two_collections(tmp_path: Path) -> None:
    """local 模式：建齐 financial_docs / user_memory 两集合；ensure_collections 幂等。"""
    with VectorStore(mode="local", path=tmp_path / "qdrant", dim=DIM) as store:
        assert store.health() is True
        store.ensure_collections()
        names = store.list_collections()
        assert FINANCIAL_DOCS in names
        assert USER_MEMORY in names
        # 再执行一次不报错、集合集合不变（幂等）
        store.ensure_collections()
        assert set(names) == set(store.list_collections())


def test_upsert_search_filter_and_version_inactive(tmp_path: Path) -> None:
    """写入 → 带 stock_code filter 检索 → 新版本入库后旧版本 active=false 不再被检索到。"""
    with VectorStore(mode="local", path=tmp_path / "qdrant", dim=DIM) as store:
        store.ensure_collections()
        # 两份不同公司的文档（doc_a=茅台，doc_b=宁德时代）
        c1 = _chunk("chunk-1", doc_id="doc_a", stock_code="600519")
        c2 = _chunk("chunk-2", doc_id="doc_b", stock_code="300750", text="宁德时代 2026Q3 资产负债率 85.0%")
        assert store.upsert_financial_chunks([(c1, UNIT_VECTOR), (c2, UNIT_VECTOR)]) == 2

        # contracts.md §5.2：先 filter 再 ANN —— stock_code 过滤后只返回对应公司
        hits = store.search_financial_docs(UNIT_VECTOR, top_k=5, score_threshold=0.2, stock_code="600519")
        assert [h.chunk_id for h in hits] == ["chunk-1"]
        assert hits[0].source_file == "600519_2026Q3_report.xlsx"
        assert hits[0].section == "主要财务指标"
        # 不带 filter：两条都命中（score=1.0 ≥ 0.2）
        all_hits = store.search_financial_docs(UNIT_VECTOR, top_k=5, score_threshold=0.2)
        assert {h.chunk_id for h in all_hits} == {"chunk-1", "chunk-2"}

        # 新版本（version=2）入库：先把 doc_a 的旧版本 payload 标 active=false，再 upsert 新 chunk
        store.mark_doc_version_inactive("doc_a", keep_version=2)
        c3 = _chunk("chunk-3", doc_id="doc_a", stock_code="600519", version=2)
        store.upsert_financial_chunks([(c3, UNIT_VECTOR)])
        after = store.search_financial_docs(UNIT_VECTOR, top_k=5, score_threshold=0.2, stock_code="600519")
        assert [h.chunk_id for h in after] == ["chunk-3"]  # 旧版本已不可见
        # doc_b 未受影响（仍是原版本、仍可见）
        other = store.search_financial_docs(UNIT_VECTOR, top_k=5, score_threshold=0.2, stock_code="300750")
        assert [h.chunk_id for h in other] == ["chunk-2"]


def test_upsert_rejects_dimension_mismatch(tmp_path: Path) -> None:
    """向量维度与集合维度不一致 → 降级信号（不静默写入错误数据）。"""
    with VectorStore(mode="local", path=tmp_path / "qdrant", dim=DIM) as store:
        with pytest.raises(VectorStoreUnavailable):
            store.upsert_financial_chunks([(_chunk("chunk-x"), [1.0, 0.0])])


def test_remote_unreachable_raises_degrade_signal() -> None:
    """remote 不可达 → 抛 VectorStoreUnavailable（降级信号）；health() 返回 False。"""
    store = VectorStore(mode="remote", url="http://127.0.0.1:1", api_key="dummy", timeout_s=1, dim=DIM)
    with pytest.raises(VectorStoreUnavailable):
        store.search_financial_docs(UNIT_VECTOR)
    assert store.health() is False


def test_remote_without_url_raises_degrade_signal() -> None:
    """remote 模式缺 URL：直接给降级信号（不尝试连空地址）。"""
    store = VectorStore(mode="remote", url="", timeout_s=1, dim=DIM)
    with pytest.raises(VectorStoreUnavailable):
        store.ensure_collections()


def test_from_settings_maps_env_fields(tmp_path: Path) -> None:
    """from_settings 与 contracts.md §八 变量对齐：local 模式 / QDRANT_PATH / EMBEDDING_DIM 正确映射。"""
    settings = Settings(_env_file=None, qdrant_path=str(tmp_path / "qd"), embedding_dim=16)
    store = VectorStore.from_settings(settings)
    assert store.mode == "local"
    assert store.dim == 16
    assert store.path == tmp_path / "qd"
    assert store.timeout_s == 5.0
