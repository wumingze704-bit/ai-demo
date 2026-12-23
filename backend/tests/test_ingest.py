"""T1-06 验证：入库幂等（skipped_duplicate）、版本管理（旧版本 active=false）、BM25 索引、Qdrant 不可用降级。

对应 DoD（TASKS.md T1-06）：`scripts/ingest_docs.py` 跑通；重复入库 `skipped_duplicate`；版本管理 `active=false` 生效。
契约：S1-rag.md §4.4 离线 4–7、contracts.md §5.1/§5.2、S2-infra.md §4.10、红线 2/10。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from app.config import Settings
from app.db import sqlite_db
from app.db.vector_store import VectorStore
from app.rag.bm25_index import BM25Index, tokenize_zh
from app.rag.embedding import EmbeddingClient
from app.rag.ingest import (
    build_chunk_id,
    compute_doc_id,
    compute_task_id,
    ingest_file,
)
from app.scripts import ingest_docs, seed_data

# 测试用小维度（与 VectorStore/EmbeddingClient 的 dim 保持一致）
DIM = 16


def _make_xlsx(path: Path, stock_code: str = "300750", period: str = "2026Q3") -> Path:
    """生成一份样例 xlsx 到指定路径（数值取自 fixture 集；内容可变 → 用于版本测试）。"""
    seed_data.write_financial_xlsx(
        seed_data.sample_company(stock_code), period, seed_data.sample_metrics(stock_code, period), path
    )
    return path


def _make_deps(tmp_path: Path, *, mode: str = "local", url: str = ""):
    """构造测试依赖：local Qdrant（临时目录）+ 本地 embedding（无 API → local_fallback）。"""
    store = VectorStore(mode=mode, path=tmp_path / "qdrant", url=url, timeout_s=1, dim=DIM)
    embedder = EmbeddingClient(dim=DIM)  # api_url 为空 → 本地哈希兜底
    return store, embedder


def test_ingest_idempotent_and_writes_sqlite_and_qdrant(tmp_path: Path) -> None:
    """首次入库成功（SQLite 三表 + Qdrant 写入）；重复入库返回 skipped_duplicate（S2-infra.md §4.10）。"""
    xlsx = _make_xlsx(tmp_path / "300750_2026Q3_report.xlsx")
    db_path = tmp_path / "db.sqlite"
    store, embedder = _make_deps(tmp_path)
    try:
        first = ingest_file(xlsx, "300750", "2026Q3", db_path=db_path, vector_store=store, embedding_client=embedder)
        assert first.status == "success"
        assert first.version == 1
        assert first.chunks >= 2  # 至少 1 个表格 chunk + 1 个正文 chunk
        assert first.vector_written is True
        assert first.skipped_duplicate is False
        # doc_id / task_id 按契约公式计算（S1-rag.md §4.4 离线步骤 5；S2-infra.md §4.10）
        assert first.doc_id == compute_doc_id(xlsx.name) == hashlib.sha1(xlsx.name.encode("utf-8")).hexdigest()
        assert first.task_id == compute_task_id(xlsx.read_bytes(), "300750", "2026Q3")

        # 第二次入库同一文件：task_id 已存在 → skipped_duplicate，不重复写数据
        second = ingest_file(xlsx, "300750", "2026Q3", db_path=db_path, vector_store=store, embedding_client=embedder)
        assert second.skipped_duplicate is True
        assert second.status == "skipped"
        assert second.version == 1
        assert second.chunks == first.chunks

        conn = sqlite_db.connect_readonly(db_path)
        try:
            assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1
            assert conn.execute("SELECT status FROM documents").fetchone()[0] == "active"
            assert conn.execute("SELECT COUNT(*) FROM rag_documents WHERE active = 1").fetchone()[0] == first.chunks
            statuses = [row[0] for row in conn.execute("SELECT status FROM ingest_tasks ORDER BY created_at, rowid")]
            # 幂等：task_id 是主键 → 重复调用不新增任务行（复用已有 success 行），返回结果里 skipped_duplicate=True
            assert statuses == ["success"]
        finally:
            conn.close()

        # Qdrant 侧可检索到（向量检索 + active 过滤）
        hits = store.search_financial_docs([0.1] * DIM, top_k=10, score_threshold=None, stock_code="300750")
        assert hits, "入库后 Qdrant 应能检索到 chunk"
        assert all(h.payload["active"] is True for h in hits)
        assert all(h.payload["stock_code"] == "300750" for h in hits)
        assert any("资产负债率" in h.text for h in hits)
    finally:
        store.close()


def test_new_version_deactivates_old_version(tmp_path: Path) -> None:
    """同 doc_id 内容变化 → version+1；旧版本 documents inactive / rag_documents active=0 / Qdrant active=false。"""
    xlsx = _make_xlsx(tmp_path / "300750_2026Q3_report.xlsx")
    db_path = tmp_path / "db.sqlite"
    store, embedder = _make_deps(tmp_path)
    try:
        v1 = ingest_file(xlsx, "300750", "2026Q3", db_path=db_path, vector_store=store, embedding_client=embedder)
        assert v1.status == "success" and v1.version == 1

        # 用不同内容覆盖同名文件（同 doc_id）：换成茅台 2026H1 的数据 → 内容指纹变化
        _make_xlsx(xlsx, stock_code="600519", period="2026H1")
        v2 = ingest_file(xlsx, "300750", "2026Q3", db_path=db_path, vector_store=store, embedding_client=embedder)
        assert v2.status == "success"
        assert v2.version == 2  # 版本递增（S1-rag.md §4.4 离线步骤 5）
        assert v2.doc_id == v1.doc_id  # doc_id = sha1(file_name) 不变

        conn = sqlite_db.connect_readonly(db_path)
        try:
            rows = conn.execute("SELECT version, status FROM documents ORDER BY version").fetchall()
            assert [(int(r["version"]), r["status"]) for r in rows] == [(1, "inactive"), (2, "active")]
            # 旧版本 chunk 全部 active=0，新版本 chunk 全部 active=1
            old_active = conn.execute(
                "SELECT COUNT(*) FROM rag_documents WHERE active = 1 AND chunk_id LIKE ?", ("%:v1:%",)
            ).fetchone()[0]
            new_active = conn.execute(
                "SELECT COUNT(*) FROM rag_documents WHERE active = 1 AND chunk_id LIKE ?", ("%:v2:%",)
            ).fetchone()[0]
            assert old_active == 0
            assert new_active == v2.chunks
            # fetch_active_chunks 只返回新版本 chunk
            chunks = sqlite_db.fetch_active_chunks(db_path=db_path, stock_code="300750")
            assert len(chunks) == v2.chunks
            assert all(":v2:" in str(c["chunk_id"]) for c in chunks)
        finally:
            conn.close()

        # Qdrant：active=true 过滤后只剩 v2 的点
        hits = store.search_financial_docs([0.1] * DIM, top_k=20, score_threshold=None, active=True)
        assert hits and all(":v2:" in h.chunk_id for h in hits)
    finally:
        store.close()


def test_bm25_index_from_sqlite_and_filters(tmp_path: Path) -> None:
    """BM25 从 rag_documents 重建；中文单字+二元组分词；按 stock_code/report_period 过滤（DI-001 口径）。"""
    xlsx = _make_xlsx(tmp_path / "300750_2026Q3_report.xlsx")
    db_path = tmp_path / "db.sqlite"
    store, embedder = _make_deps(tmp_path)
    try:
        result = ingest_file(xlsx, "300750", "2026Q3", db_path=db_path, vector_store=store, embedding_client=embedder)
        assert result.status == "success"

        # 分词口径：英文/数字词 + 中文二元组（单字串才保留单字）
        tokens = tokenize_zh("宁德时代 2026Q3 资产负债率")
        assert "2026q3" in tokens
        assert "宁德" in tokens and "负债" in tokens and "债率" in tokens
        assert "宁" not in tokens  # 不产出单字（避免单字误召回噪声）

        index = BM25Index.from_sqlite(db_path)
        assert len(index) == result.chunks
        top = index.get_top_n("宁德时代 资产负债率", n=5)
        assert top, "BM25 应能召回含“资产负债率”的 chunk"
        assert any("资产负债率" in doc.text for doc, _ in top)
        # 过滤：库中没有 600519 的 chunk → 空
        assert index.get_top_n("资产负债率", n=5, stock_code="600519") == []
        # 过滤：report_period 命中/不命中
        assert index.get_top_n("资产负债率", n=5, report_period="2026Q3")
        assert index.get_top_n("资产负债率", n=5, report_period="2026Q1") == []
        # 无词面重合的查询 → 不召回（避免噪声进 RRF）
        assert index.get_top_n("今天天气怎么样", n=5) == []
    finally:
        store.close()


def test_invalid_params_rejected_before_ingest(tmp_path: Path) -> None:
    """红线 2：非法股票代码 / 报告期直接抛 InvalidQueryParam（不建任务、不写库）。"""
    xlsx = _make_xlsx(tmp_path / "300750_2026Q3_report.xlsx")
    db_path = tmp_path / "db.sqlite"
    store, embedder = _make_deps(tmp_path)
    try:
        with pytest.raises(sqlite_db.InvalidQueryParam):
            ingest_file(xlsx, "12345X", "2026Q3", db_path=db_path, vector_store=store, embedding_client=embedder)
        with pytest.raises(sqlite_db.InvalidQueryParam):
            ingest_file(xlsx, "300750", "2026Q5", db_path=db_path, vector_store=store, embedding_client=embedder)
        assert not db_path.exists()  # 非法入参不应产生 DB 副作用
    finally:
        store.close()


def test_qdrant_unavailable_degrades_to_sqlite_only(tmp_path: Path) -> None:
    """红线 10：Qdrant 不可达 → 入库仍成功（只写 SQLite），vector_written=False、degraded=True。"""
    xlsx = _make_xlsx(tmp_path / "300750_2026Q3_report.xlsx")
    db_path = tmp_path / "db.sqlite"
    store, embedder = _make_deps(tmp_path, mode="remote", url="http://127.0.0.1:1")
    try:
        result = ingest_file(xlsx, "300750", "2026Q3", db_path=db_path, vector_store=store, embedding_client=embedder)
        assert result.status == "success"
        assert result.vector_written is False
        assert result.degraded is True
        assert result.chunks >= 2
        # SQLite 侧照常可检索（BM25 兜底）
        index = BM25Index.from_sqlite(db_path)
        assert index.get_top_n("资产负债率", n=5)
    finally:
        store.close()


def test_ingest_seed_docs_helper_is_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`scripts/ingest_docs.py` 一键入库：4 份样例 xlsx 成功；第二次全部 skipped_duplicate。"""
    # 用 fixture 数据渲染 4 份样例 xlsx（2 公司 × 2 期）到 tmp_path/seed
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    for code in ("600519", "300750"):
        for period in ("2026H1", "2026Q3"):
            _make_xlsx(seed_dir / f"{code}_{period}_report.xlsx", stock_code=code, period=period)
    db_path = tmp_path / "ingest.sqlite"
    qdrant_path = tmp_path / "qdrant"

    # 固定使用默认 Settings（local 模式，不读本机 .env / 不触发真实 API 调用）
    monkeypatch.setattr(ingest_docs, "_default_settings", lambda: Settings(_env_file=None))

    first = ingest_docs.ingest_seed_docs(
        seed_dir, formats=("xlsx",), db_path=db_path, qdrant_path=qdrant_path
    )
    assert len(first) == 4  # 2 公司 × 2 期（默认只入库 xlsx）
    assert all(r.status == "success" for r in first)
    assert sorted(r.file_name for r in first) == [
        "300750_2026H1_report.xlsx", "300750_2026Q3_report.xlsx",
        "600519_2026H1_report.xlsx", "600519_2026Q3_report.xlsx",
    ]
    # 文件名解析：非法命名返回 None
    assert ingest_docs.parse_seed_file_name("readme.txt") is None
    assert ingest_docs.parse_seed_file_name("600519_2026Q3_report.xlsx") == ("600519", "2026Q3", "xlsx")

    second = ingest_docs.ingest_seed_docs(
        seed_dir, formats=("xlsx",), db_path=db_path, qdrant_path=qdrant_path
    )
    assert len(second) == 4
    assert all(r.skipped_duplicate for r in second)

    # 全部入库后 BM25 可检索（4 份文档 → 全部 active chunk）
    index = BM25Index.from_sqlite(db_path)
    total_chunks = sum(r.chunks for r in first)
    assert len(index) == total_chunks
    # build_chunk_id 格式：doc_id:v{version}:{index:03d}
    assert build_chunk_id("abc", 2, 7) == "abc:v2:007"
