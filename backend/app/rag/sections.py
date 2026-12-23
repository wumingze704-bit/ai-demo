"""定期报告章节截取（T1-11；S1-rag.md §3.4、§4.4 离线步骤 2）。

真实年报动辄 200 页以上，大部分是会计附注——全量切分会让检索被噪声淹没、embedding 成本也高。
这里按标题识别，**只保留**：管理层讨论与分析 / 经营情况讨论 / 重要事项 / 风险因素 等章节 + 三大报表主表，
跳过财务附注全文；命中率写日志（`hit_rate`），方便调关键词表。

两个入口：
- `filter_report_blocks(doc)`：对已经解析好的 `ParsedDocument` 做保留（ingest 用，PDF / MD 通用）；
- `extract_excerpt_from_pdf(pdf, max_chars=..)`：录制 fixture 时从真 PDF 里抠几段摘录（只做纯文本扫描，不抽表格，快）。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from app.rag.parser import ParsedBlock, ParsedDocument

logger = logging.getLogger(__name__)

# 需要入库的章节关键词（命中即保留；标题形如 “第三节 管理层讨论与分析” / “一、经营情况讨论与分析”）
TARGET_SECTION_KEYWORDS: tuple[str, ...] = (
    "管理层讨论与分析",
    "经营情况讨论与分析",
    "经营情况讨论",
    "主营业务分析",
    "公司从事的主要业务",
    "行业格局和趋势",
    "核心竞争力",
    "重要事项",
    "风险因素",
    "面临的风险",
    "可能面对的风险",
)

# 三大报表主表（财务报告章节里的附注表格一律跳过，只留这三张主表）
STATEMENT_KEYWORDS: tuple[str, ...] = ("合并资产负债表", "合并利润表", "合并现金流量表")

# 章节标题的行形态：只把“第N节 / 第N章 …”这种**章级**标题当成边界（一、/ 1. 只是章内小标题，不能中断捕获）
_HEADING_LINE_RE = re.compile(r"^第[一二三四五六七八九十]+[节章]")
_MAX_HEADING_LEN = 40


@dataclass
class SectionStats:
    """章节截取命中统计（写日志 / trace；S1-rag.md §3.4 “命中率要记日志”）。"""

    total_blocks: int = 0
    kept_blocks: int = 0
    kept_sections: list[str] = field(default_factory=list)
    dropped_sections: int = 0

    @property
    def hit_rate(self) -> float:
        """保留比例（0–1）；0 表示这份文档没命中任何目标章节（入库会退化成“解析后没有可用内容”）。"""
        return round(self.kept_blocks / self.total_blocks, 4) if self.total_blocks else 0.0

    def as_dict(self) -> dict[str, object]:
        """可写 JSON 的摘要。"""
        return {
            "total_blocks": self.total_blocks,
            "kept_blocks": self.kept_blocks,
            "kept_sections": self.kept_sections,
            "dropped_sections": self.dropped_sections,
            "hit_rate": self.hit_rate,
        }


def is_target_section(title: str | None) -> bool:
    """标题是否属于要入库的章节（关键词包含判定，容忍 “第三节 …” 这类前缀）。"""
    text = str(title or "")
    return any(keyword in text for keyword in TARGET_SECTION_KEYWORDS)


def is_statement_title(title: str | None) -> bool:
    """是否是三大报表主表的标题（这些表即使不在目标章节里也保留）。"""
    text = str(title or "")
    return any(keyword in text for keyword in STATEMENT_KEYWORDS)


def _looks_like_section_heading(line: str) -> bool:
    """录制时的裸文本扫描：判断一行像不像章节标题（中文序号 / 第N节 开头且不长）。"""
    text = line.strip()
    if not text or len(text) > _MAX_HEADING_LEN:
        return False
    return bool(_HEADING_LINE_RE.match(text))


def filter_report_blocks(doc: ParsedDocument) -> tuple[ParsedDocument, SectionStats]:
    """按章节保留块：目标章节的标题 / 段落 / 表格 + 三大报表主表；其余丢弃并统计命中率。

    捕获开关只在**章级**标题（`第X节 / 第X章`）处重新判定：章内的小标题（`一、` / `1、`）不能把
    “管理层讨论与分析”里的正文关掉——真实年报里这两级标题是混着用的（踩过的坑）。
    返回新的 `ParsedDocument`（不原地改入参）+ `SectionStats`。
    """
    stats = SectionStats(total_blocks=len(doc.blocks))
    kept: list[ParsedBlock] = []
    in_target = False            # 当前是否在目标章节内
    seen_sections: set[str] = set()
    for block in doc.blocks:
        if block.kind in ("title", "heading"):
            heading_text = block.text
            is_chapter = bool(_HEADING_LINE_RE.match(heading_text))
            hit = is_target_section(heading_text) or is_statement_title(heading_text)
            if is_chapter:
                # 章级标题：重新判定开关（进入目标章 / 离开目标章）
                in_target = hit
            elif hit:
                # 章内小标题命中目标关键词（如“一、经营情况讨论”）：开启捕获，但不关掉已开的
                in_target = True
            if hit or in_target:
                kept.append(block)
                if heading_text not in seen_sections:
                    seen_sections.add(heading_text)
                    stats.kept_sections.append(heading_text)
            else:
                stats.dropped_sections += 1
            continue
        # 正文 / 表格：所属章节命中才保留；表格另外按“三大报表主表”兜底（表在附注章节里也能留下）
        if in_target or is_target_section(block.section):
            kept.append(block)
        elif block.kind == "table" and (is_statement_title(block.section) or is_statement_title(block.text[:60])):
            kept.append(block)
    stats.kept_blocks = len(kept)
    logger.info(
        "章节截取：total=%d kept=%d hit_rate=%.2f sections=%s",
        stats.total_blocks,
        stats.kept_blocks,
        stats.hit_rate,
        stats.kept_sections[:5],
    )
    filtered = ParsedDocument(
        source_file=doc.source_file,
        file_type=doc.file_type,
        blocks=kept,
        warnings=list(doc.warnings),
    )
    return filtered, stats


def blocks_to_markdown(blocks: Iterable[ParsedBlock], *, title: str = "") -> str:
    """把保留的块渲染成 markdown（录制 fixture 的摘录 `.md` 用：`#` 标题 + `##` 章节 + 段落）。"""
    lines: list[str] = []
    if title:
        lines.append(f"# {title}")
        lines.append("")
    for block in blocks:
        if block.kind in ("title", "heading"):
            lines.append(f"## {block.text}")
            lines.append("")
        elif block.kind == "table":
            lines.append(block.text)
            lines.append("")
        else:
            lines.append(block.text)
            lines.append("")
    return "\n".join(lines).strip() + "\n"


def extract_excerpt_from_pdf(
    pdf_path: Path | str,
    *,
    max_chars: int = 8000,
    max_pages: int = 120,
) -> tuple[str | None, SectionStats]:
    """录制 fixture 用：从真 PDF 里按“纯文本 + 标题行”扫描抠出目标章节摘录（不抽表格，速度快得多）。

    为什么不走 `parse_pdf`：录制是整个阶段的一次性动作，200 页年报做 find_tables 要几分钟；
    这里只要“几段真实正文”进 fixture 集（契约 §5.3），用文本扫描即可。返回 `(markdown 或 None, 统计)`。
    """
    import pdfplumber

    path = Path(pdf_path)
    lines: list[str] = []
    capturing = False
    chars = 0
    stats = SectionStats()
    with pdfplumber.open(str(path)) as pdf:
        for page in list(pdf.pages)[:max_pages]:
            text = page.extract_text() or ""
            for raw in text.splitlines():
                line = raw.strip()
                if not line:
                    continue
                stats.total_blocks += 1
                if _looks_like_section_heading(line):
                    capturing = is_target_section(line) or is_statement_title(line)
                    if capturing:
                        lines.append(f"## {line}")
                        lines.append("")
                        if line not in stats.kept_sections:
                            stats.kept_sections.append(line)
                    else:
                        stats.dropped_sections += 1
                    continue
                if capturing:
                    lines.append(line)
                    lines.append("")
                    stats.kept_blocks += 1
                    chars += len(line)
            if chars >= max_chars:
                break
    if not lines:
        logger.warning("PDF 未命中任何目标章节：%s", path.name)
        return None, stats
    return "\n".join(lines).strip() + "\n", stats

