"""T1-05 验证：语义切分（表格不截断、正文 400–800 字、overlap 80–120、无半句孤立 chunk、合并 ≤2 次）。

对应 DoD（TASKS.md T1-05）：单测 `test_chunker.py` 通过：不截断表格、无半句孤立 chunk。
契约：S1-rag.md §4.4 离线步骤 3、contracts.md 红线 3。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from app.rag.chunker import (
    MAX_CHUNK_CHARS,
    MAX_MERGE_TIMES,
    MIN_CHUNK_CHARS,
    _DraftChunk,
    _enforce_semantic_integrity,
    chunk_document,
)
from app.rag.parser import ParsedBlock, ParsedDocument, build_financial_table_xml, parse_xlsx
from app.scripts import seed_data


def _seed_doc(tmp_path: Path) -> ParsedDocument:
    """生成并解析 300750 2026Q3 样例 xlsx（含 1 张 10 行表格 + 经营讨论/风险提示段落；数值取自 fixture 集）。"""
    path = tmp_path / "300750_2026Q3_report.xlsx"
    seed_data.write_financial_xlsx(
        seed_data.sample_company("300750"), "2026Q3", seed_data.sample_metrics("300750", "2026Q3"), path
    )
    return parse_xlsx(path)


def _long_sentence(index: int, repeat: int = 30) -> str:
    """构造一句 300 字左右、以句号结尾的中文句子（用于测试超长正文切分）。"""
    return f"第{index}段：" + "公司经营情况保持稳定，" * repeat + "经营质量持续改善。"


def test_seed_document_chunks_keep_table_whole_and_are_well_formed(tmp_path: Path) -> None:
    """样例文档：表格整体一个 chunk（含 10 行、首尾标签完整）；正文 chunk ≤ 800 字且语义完整。"""
    doc = _seed_doc(tmp_path)
    chunks = chunk_document(doc)

    # 1) 表格 chunk：整体不拆（红线 3）
    table_chunks = [c for c in chunks if c.kind == "table"]
    assert len(table_chunks) == 1
    table_text = table_chunks[0].text
    assert table_text.startswith("<financial_table>") and table_text.endswith("</financial_table>")
    assert table_text.count("<row>") == 10  # 10 个指标行都在同一个 chunk 里
    assert "营业收入" in table_text and "资产负债率" in table_text

    # 2) 正文 chunk：不超过 800 字；以句末标点收尾（无半句孤立 chunk）
    text_chunks = [c for c in chunks if c.kind == "text"]
    assert text_chunks, "样例文档应有正文段落 chunk"
    for chunk in text_chunks:
        assert chunk.char_count <= MAX_CHUNK_CHARS, chunk.text[:60]
        assert chunk.text.strip()[-1] in "。！？；!?;」』）)", chunk.text[-30:]

    # 3) 编号从 1 连续递增；content_hash = sha1(text)（06 离线步骤 5）
    assert [c.index for c in chunks] == list(range(1, len(chunks) + 1))
    for chunk in chunks:
        assert chunk.content_hash == hashlib.sha1(chunk.text.encode("utf-8")).hexdigest()
        assert chunk.char_count == len(chunk.text)


def test_large_table_is_never_split() -> None:
    """红线 3：即使表格 XML 超过 800 字（几十行），也必须整体作为一个 chunk，不拆行。"""
    rows = [(f"指标{i}", str(100 + i), "2026Q3") for i in range(60)]
    table_xml = build_financial_table_xml(rows)
    assert len(table_xml) > MAX_CHUNK_CHARS * 2  # 确实远超上限
    doc = ParsedDocument(
        source_file="big.xlsx",
        file_type="xlsx",
        blocks=[ParsedBlock(kind="table", text=table_xml, section="主要财务指标", page=1)],
    )
    chunks = chunk_document(doc)
    assert len(chunks) == 1
    assert chunks[0].kind == "table"
    assert chunks[0].text == table_xml  # 一行不少、未被截断


def test_long_paragraphs_split_with_size_cap_and_overlap() -> None:
    """正文超过上限时按句边界切分：每块 ≤ 800 字、相邻块有 80–120 字 overlap、每块语义完整。"""
    paragraphs = [_long_sentence(i) for i in range(1, 7)]  # 6 段 × ~300 字 ≈ 1800 字
    doc = ParsedDocument(
        source_file="long.txt",
        file_type="xlsx",
        blocks=[
            ParsedBlock(kind="heading", text="经营情况讨论与分析", section="经营情况讨论与分析", page=1),
            *[ParsedBlock(kind="paragraph", text=p, section="经营情况讨论与分析", page=1) for p in paragraphs],
        ],
    )
    chunks = chunk_document(doc, overlap=100)

    assert len(chunks) >= 2
    for chunk in chunks:
        # 不超过上限；且都以句号收尾（没有拦腰截断的句子）
        assert chunk.char_count <= MAX_CHUNK_CHARS, chunk.char_count
        assert chunk.text.rstrip().endswith("。"), chunk.text[-40:]

    # 相邻 chunk 之间存在重叠窗口（上一块尾部 100 字出现在下一块开头）
    for prev, nxt in zip(chunks, chunks[1:]):
        tail = prev.text[-100:].strip()
        assert nxt.text.startswith(tail), "相邻 chunk 缺少 overlap 窗口"


def test_incomplete_sentence_chunk_merges_with_next() -> None:
    """语义完整性校验：以“半句”结尾的 chunk 与相邻 chunk 合并（不缺主语/半句孤立）。"""
    doc = ParsedDocument(
        source_file="half.xlsx",
        file_type="xlsx",
        blocks=[
            ParsedBlock(kind="heading", text="第一章", section="第一章", page=1),
            ParsedBlock(kind="paragraph", text="这是一句没写完的话，", section="第一章", page=1),
            ParsedBlock(kind="heading", text="第二章", section="第二章", page=1),
            ParsedBlock(kind="paragraph", text="第二章内容完整。", section="第二章", page=1),
        ],
    )
    chunks = chunk_document(doc)
    assert len(chunks) == 1
    assert "这是一句没写完的话" in chunks[0].text and "第二章内容完整。" in chunks[0].text
    assert chunks[0].section == "第一章"  # 合并后沿用前一块的 section


def test_table_without_rows_is_merged() -> None:
    """只含表头无数据的表格 XML 视为不完整，与相邻 chunk 合并（S1-rag.md §4.4 离线步骤 3）。"""
    empty_table = "<financial_table>\n</financial_table>"
    doc = ParsedDocument(
        source_file="empty_table.xlsx",
        file_type="xlsx",
        blocks=[
            ParsedBlock(kind="table", text=empty_table, section="主要财务指标", page=1),
            ParsedBlock(kind="paragraph", text="表格为空，补充说明在此。", section="主要财务指标", page=1),
        ],
    )
    chunks = chunk_document(doc)
    assert len(chunks) == 1
    assert "补充说明在此。" in chunks[0].text


def test_merge_limit_is_two_times() -> None:
    """语义完整性合并最多 2 次：连续 4 个半句 chunk → 第 1 个最多吞并 2 个后续 chunk 后停止。"""
    drafts = [
        _DraftChunk(text="半句一，", section="s", page=1, kind="text"),
        _DraftChunk(text="半句二，", section="s", page=1, kind="text"),
        _DraftChunk(text="半句三，", section="s", page=1, kind="text"),
        _DraftChunk(text="结束句。", section="s", page=1, kind="text"),
    ]
    merged = _enforce_semantic_integrity(drafts)
    # 第 1 个 chunk 合并 2 次（half1+half2+half3），剩下“结束句。”单独保留
    assert MAX_MERGE_TIMES == 2
    assert len(merged) == 2
    assert merged[0].text == "半句一，\n半句二，\n半句三，"
    assert merged[1].text == "结束句。"


def test_invalid_overlap_or_bounds_rejected() -> None:
    """参数边界：overlap 超出 80–120 或 min ≥ max 直接拒绝（避免生成违反 S1-rag.md §4.4 的切分）。"""
    doc = ParsedDocument(source_file="x.txt", file_type="xlsx", blocks=[])
    with pytest.raises(ValueError):
        chunk_document(doc, overlap=50)
    with pytest.raises(ValueError):
        chunk_document(doc, overlap=200)
    with pytest.raises(ValueError):
        chunk_document(doc, min_chars=900, max_chars=800)
    # 合法参数 + 空文档：返回空列表，不报错
    assert chunk_document(doc) == []
    assert MIN_CHUNK_CHARS == 400 and MAX_CHUNK_CHARS == 800
