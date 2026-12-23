"""语义切分（契约：design/docs/S1-rag.md §4.4 离线步骤 3；红线 3 表格整体不拆）。

规则（S1-rag.md §4.4 离线步骤 3）：
- 语义切分：优先按“章节标题 → 段落 → 表格边界”切；
- **表格 XML 整体为一个 chunk**（不拆行，红线 3）；
- 中文正文 chunk size **400–800 字**浮动；**overlap 80–120 字**（重叠窗口防拦腰截断）；
- **语义完整性校验**：结尾明显半句 / 只含表头无数据 → 与相邻 chunk 合并（最多 2 次）。

输出：`TextChunk`（index 从 1 起、text、section、page、kind、content_hash=sha1(text)、char_count），
交给 `rag/ingest.py` 生成 chunk_id 并写 Qdrant / rag_documents。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Sequence

from app.rag.parser import ParsedDocument

# ---- 切分参数（S1-rag.md §4.4 离线步骤 3）----
MIN_CHUNK_CHARS = 400      # 正文 chunk 下限（短于此的完整块会尝试与下一块合并）
MAX_CHUNK_CHARS = 800      # 正文 chunk 上限（超过即切）
OVERLAP_MIN = 80           # overlap 下限（字）
OVERLAP_MAX = 120          # overlap 上限（字）
DEFAULT_OVERLAP = 100      # 默认重叠窗口（落在 80–120 中间）
MAX_MERGE_TIMES = 2        # 语义完整性校验：最多合并 2 次（防止无限合并）

# 句子边界（在句末标点之后断开，用于超长段落切分；不会切断半句）
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？；!?;])")
# 语义完整结束标点（含中文/英文句末与右括号/引号收尾）
_TERMINAL_CHARS = "。！？!?；;」』）)"
# 表格 XML 标记（红线 3）
_TABLE_END = "</financial_table>"
_TABLE_ROW_TAG = "<row>"


@dataclass(frozen=True)
class TextChunk:
    """切分后的一个 chunk（ingest 直接使用）。

    - `index`：1 起的顺序号（chunk_id 的一部分，保证同版本内唯一）；
    - `kind`：`text`（正文）/ `table`（整张 `<financial_table>` XML）；
    - `section` / `page`：元数据抽取（S1-rag.md §4.4 离线步骤 4），写 rag_documents 与 Qdrant payload；
    - `content_hash`：sha1(chunk_text)，内容相同可跳过（06 离线步骤 5）。
    """

    index: int
    text: str
    section: str | None
    page: int | None
    kind: str
    content_hash: str
    char_count: int


@dataclass
class _DraftChunk:
    """切分中间态（尚未编号/算 hash；语义完整性合并阶段用）。"""

    text: str
    section: str | None
    page: int | None
    kind: str


def chunk_content_hash(text: str) -> str:
    """chunk 内容指纹：sha1(chunk_text)（S1-rag.md §4.4 离线步骤 5：内容未变则跳过）。"""
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 内部工具：超长段落切分 / overlap / 小 chunk 合并
# ---------------------------------------------------------------------------
def _split_long_paragraph(text: str, max_chars: int) -> list[str]:
    """把超过 max_chars 的段落按句末标点切成 ≤ max_chars 的片段（不拦腰截断句子）。"""
    sentences = [part for part in _SENTENCE_SPLIT_RE.split(text) if part.strip()]
    pieces: list[str] = []
    current = ""
    for sentence in sentences:
        if len(sentence) > max_chars:
            # 单个句子就超上限（极少见，如无标点长串）：只能硬切，保证不超过 max_chars
            if current:
                pieces.append(current)
                current = ""
            for start in range(0, len(sentence), max_chars):
                pieces.append(sentence[start : start + max_chars])
            continue
        if len(current) + len(sentence) <= max_chars:
            current += sentence
        else:
            if current:
                pieces.append(current)
            current = sentence
    if current:
        pieces.append(current)
    return pieces


def _join_with_overlap(previous: str, piece: str, max_chars: int, overlap: int) -> str:
    """新 chunk 以“上一块尾部 overlap 字 + 新段落”开头；若放不下最小重叠窗口则不重叠。"""
    # 给新段落留空间：available < OVERLAP_MIN 时放弃重叠，避免 chunk 超长
    available = max_chars - len(piece) - 1
    if available < OVERLAP_MIN:
        return piece
    tail = previous[-min(overlap, available) :].strip()
    return f"{tail}\n{piece}" if tail else piece


def _merge_small_chunks(chunks: Sequence[str], min_chars: int, max_chars: int) -> list[str]:
    """短 chunk（完整但 < min_chars）与下一块合并（合并后不超过 max_chars 才合，否则按原样保留）。"""
    merged: list[str] = []
    pending: str | None = None  # 待合并的短 chunk
    for chunk in chunks:
        if pending is not None:
            combined = f"{pending}\n{chunk}"
            if len(combined) <= max_chars:
                chunk = combined  # 合并成功
            else:
                merged.append(pending)  # 合并会超长 → 上一块单独保留
            pending = None
        if len(chunk) < min_chars:
            pending = chunk
        else:
            merged.append(chunk)
    if pending is not None:
        merged.append(pending)
    return merged


def _pack_paragraphs(paragraphs: Sequence[str], max_chars: int, min_chars: int, overlap: int) -> list[str]:
    """把同一章节的连续段落打包成 400–800 字的 chunk（带 overlap；超长段落先按句边界切）。"""
    pieces: list[str] = []
    for paragraph in paragraphs:
        if len(paragraph) > max_chars:
            pieces.extend(_split_long_paragraph(paragraph, max_chars))
        else:
            pieces.append(paragraph)

    chunks: list[str] = []
    current = ""
    for piece in pieces:
        candidate = f"{current}\n{piece}" if current else piece
        if len(candidate) <= max_chars:
            current = candidate
            continue
        if current:
            chunks.append(current)
            current = _join_with_overlap(current, piece, max_chars, overlap)
        else:
            current = piece
    if current:
        chunks.append(current)
    return _merge_small_chunks(chunks, min_chars, max_chars)


def _is_semantically_complete(text: str) -> bool:
    """语义完整性判定：以句末标点结束 / 完整表格 XML（且含数据行）；否则视为半句需合并。"""
    stripped = text.strip()
    if not stripped:
        return False
    if stripped.endswith(_TABLE_END):
        # 表格必须含数据行：只含表头无数据 → 不完整（S1-rag.md §4.4 离线步骤 3）
        return _TABLE_ROW_TAG in stripped
    if "<financial_table>" in stripped and _TABLE_END not in stripped:
        return False  # 表格被截断（防御：正常切分不会发生）
    return stripped[-1] in _TERMINAL_CHARS


def _enforce_semantic_integrity(drafts: list[_DraftChunk]) -> list[_DraftChunk]:
    """语义完整性校验：半句 / 无数据表格与相邻（后续）chunk 合并，最多合并 2 次（S1-rag.md §4.4 离线步骤 3）。"""
    result: list[_DraftChunk] = []
    index = 0
    while index < len(drafts):
        current = drafts[index]
        merges = 0
        # 只在“还不完整 + 后面还有 chunk + 未超过 2 次合并”时继续
        while (
            not _is_semantically_complete(current.text)
            and index + 1 < len(drafts)
            and merges < MAX_MERGE_TIMES
        ):
            following = drafts[index + 1]
            current = _DraftChunk(
                text=current.text + "\n" + following.text,
                section=current.section or following.section,
                page=current.page if current.page is not None else following.page,
                kind=current.kind,
            )
            index += 1
            merges += 1
        result.append(current)
        index += 1
    return result


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------
def chunk_document(
    doc: ParsedDocument,
    *,
    min_chars: int = MIN_CHUNK_CHARS,
    max_chars: int = MAX_CHUNK_CHARS,
    overlap: int = DEFAULT_OVERLAP,
) -> list[TextChunk]:
    """把 `ParsedDocument` 切成 `TextChunk` 列表（表格整体一个 chunk；按章节/段落边界切分）。

    入参校验：`min_chars < max_chars`；`overlap` 必须在 80–120（S1-rag.md §4.4 离线步骤 3）。
    """
    if min_chars >= max_chars:
        raise ValueError(f"min_chars({min_chars}) 必须小于 max_chars({max_chars})")
    if not (OVERLAP_MIN <= overlap <= OVERLAP_MAX):
        raise ValueError(
            f"overlap({overlap}) 必须在 {OVERLAP_MIN}–{OVERLAP_MAX} 之间（S1-rag.md §4.4 离线步骤 3）"
        )

    drafts: list[_DraftChunk] = []
    section: str | None = None
    paragraphs: list[str] = []
    para_section: str | None = None
    para_page: int | None = None

    def _flush_paragraphs() -> None:
        """把缓存的同章节段落打包成 text chunk 并清空缓存。"""
        nonlocal paragraphs
        if not paragraphs:
            return
        for text in _pack_paragraphs(paragraphs, max_chars, min_chars, overlap):
            drafts.append(_DraftChunk(text=text, section=para_section, page=para_page, kind="text"))
        paragraphs = []

    for block in doc.blocks:
        if block.kind == "title":
            continue  # 文档标题不进 chunk（文档元数据由 ingest 写入 documents 表）
        if block.kind == "heading":
            # 章节边界：先 flush 上一章节段落，再切到新章节
            _flush_paragraphs()
            section = block.text
            continue
        if block.kind == "table":
            # 表格边界：先 flush 段落；表格 XML 整体作为一个 chunk（红线 3：不拆行）
            _flush_paragraphs()
            table_section = block.section if block.section is not None else section
            drafts.append(_DraftChunk(text=block.text, section=table_section, page=block.page, kind="table"))
            continue
        # paragraph：章节变化时先 flush（不跨章节打包）
        block_section = block.section if block.section is not None else section
        if paragraphs and block_section != para_section:
            _flush_paragraphs()
        if not paragraphs:
            para_section = block_section
            para_page = block.page
        paragraphs.append(block.text)
    _flush_paragraphs()

    final_drafts = _enforce_semantic_integrity(drafts)
    return [
        TextChunk(
            index=position + 1,  # 1 起编号，便于拼 chunk_id（doc_id:version:001）
            text=draft.text,
            section=draft.section,
            page=draft.page,
            kind=draft.kind,
            content_hash=chunk_content_hash(draft.text),
            char_count=len(draft.text),
        )
        for position, draft in enumerate(final_drafts)
    ]
