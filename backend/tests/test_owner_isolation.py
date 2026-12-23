"""T1-11 验证：文档归属过滤（红线 9 / S1-rag.md §4.4 在线步骤 2）。

口径：`owner_user_id` 为空 = 公共文档（同步脚本下载的定期报告、fixture）；非空 = 上传者私有。
检索（Qdrant + BM25 两路）必须限定「公共文档或当前用户上传」——用户 A 的私有文档，用户 B 搜不到。
"""

from __future__ import annotations

from pathlib import Path

from app.db.vector_store import VectorStore
from app.rag.embedding import EmbeddingClient
from app.rag.ingest import ingest_file
from app.rag.retriever import Retriever

# 临时文档正文（含一个不常见词，保证两路召回都能命中该 chunk）
DOC_TEXT = """# 内部研究笔记

## 管理层讨论与分析

本报告期公司**独有代号蓝鲸测试词**相关业务收入同比增长，主要来自新增产能释放与产品结构优化。
"""


def _write_doc(tmp_path: Path, name: str = "note_A.md") -> Path:
    """写一份 .md 上传文档（T1-11 支持 .md；内容只用于召回断言）。"""
    path = tmp_path / name
    path.write_text(DOC_TEXT, encoding="utf-8")
    return path


def _retriever(tmp_path: Path, store: VectorStore) -> Retriever:
    """用 tmp_path 的 SQLite + local Qdrant + 本地 embedding 构造检索器（不联网）。"""
    return Retriever(
        db_path=tmp_path / "owner.sqlite",
        vector_store=store,
        embedding_client=EmbeddingClient(api_url="", api_key="", model="", dim=64, timeout_s=1),
    )


def test_private_doc_is_invisible_to_other_users(tmp_path: Path) -> None:
    """A 上传的私有文档：A 能检索到；B（以及没有用户上下文的脚本）检索不到。"""
    store = VectorStore(mode="local", path=tmp_path / "qdrant", dim=64)
    doc = _write_doc(tmp_path)
    result = ingest_file(
        doc,
        "600519",
        "2026Q3",
        db_path=tmp_path / "owner.sqlite",
        vector_store=store,
        embedding_client=EmbeddingClient(api_url="", api_key="", model="", dim=64, timeout_s=1),
        owner_user_id="user_a",     # 私有：只有 user_a 能看到
        source="upload",
    )
    assert result.status == "success"

    retriever = _retriever(tmp_path, store)
    try:
        own = retriever.retrieve("蓝鲸测试词 业务收入", owner_user_id="user_a", top_k=5)
        other = retriever.retrieve("蓝鲸测试词 业务收入", owner_user_id="user_b", top_k=5)
        anonymous = retriever.retrieve("蓝鲸测试词 业务收入", top_k=5)
        assert own.rag_hit is True and own.citations  # 上传者本人可见
        assert other.rag_hit is False and not other.citations  # 别人看不到
        assert anonymous.rag_hit is False and not anonymous.citations  # 没用户上下文时也看不到
    finally:
        retriever.close()


def test_public_doc_is_visible_to_everyone(tmp_path: Path) -> None:
    """公共文档（owner 为空，同步脚本 / fixture 入库）任何用户都能检索到。"""
    store = VectorStore(mode="local", path=tmp_path / "qdrant", dim=64)
    doc = _write_doc(tmp_path, "note_public.md")
    result = ingest_file(
        doc,
        "600519",
        "2026Q3",
        db_path=tmp_path / "owner.sqlite",
        vector_store=store,
        embedding_client=EmbeddingClient(api_url="", api_key="", model="", dim=64, timeout_s=1),
        owner_user_id=None,
    )
    assert result.status == "success"

    retriever = _retriever(tmp_path, store)
    try:
        for user in ("user_b", None):
            outcome = retriever.retrieve("蓝鲸测试词 业务收入", owner_user_id=user, top_k=5)
            assert outcome.rag_hit is True and outcome.citations
    finally:
        retriever.close()
