"""文档解析（契约：design/docs/S1-rag.md §4.4 离线步骤 1–2；红线 3 非标表格 XML 化）。

职责：
- `.xlsx`（openpyxl）与 `.pdf`（pdfplumber）解析：保留**合并单元格 / 多级表头**语义，输出结构化 blocks；
- 财务报表 → `<financial_table><row><metric>指标名</metric><value>数值</value><period>报告期</period></row></financial_table>`
  （红线 3：跨行/合并单元格表格必须先 XML 化再入库；表格整体不拆行）；
- 清洗去噪（S1-rag.md §4.4 离线步骤 2）：页眉页脚、页码、空白行、公章/水印类噪声；全角/半角统一（NFKC）；
- 扫描页 OCR：预留接口（`ocr_enabled`，Demo 默认关闭）→ 未开启时记录 `warnings`（skipped），不抛出。

输出：`ParsedDocument`（blocks 按文档顺序：title → heading / paragraph / table，带 section 与 page）。
后续由 `rag/chunker.py` 按“章节 → 段落 → 表格边界”切分（S1-rag.md §4.4 离线步骤 3）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Literal, Sequence
from xml.sax.saxutils import escape as xml_escape

BlockKind = Literal["title", "heading", "paragraph", "table"]

# ---- 噪声行模式（S1-rag.md §4.4 离线步骤 2：页眉页脚 / 页码 / 公章水印）----
# 用 ^...$ 全串匹配，避免误伤正文里出现“第 1 页”字样的长句
_NOISE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^第\s*\d+\s*页(\s*共\s*\d+\s*页)?$"),          # 第 1 页 / 第 1 页 共 1 页
    re.compile(r"^共\s*\d+\s*页$"),                              # 共 10 页
    re.compile(r"^page\s*\d+(\s*of\s*\d+)?$", re.IGNORECASE),    # Page 1 / Page 1 of 10
    re.compile(r"^示例数据\s*[·•\-]?\s*仅供演示.*$"),             # 样例页眉：示例数据 · 仅供演示（mock）
    re.compile(r"^(公章|水印|骑缝章)\s*[:：]?.*$"),               # 公章 / 水印 / 骑缝章
    re.compile(r"^仅供内部(使用|参考).*$"),                       # 内部资料类水印
)

# 章节标题：中文序号开头（一、二、…）
_HEADING_ORDINAL_RE = re.compile(r"^[一二三四五六七八九十]+、")
# 章级标题（真实年报：“第三节 管理层讨论与分析” / “第三章 …”）；长度受限，避免把整段正文当标题
_CHAPTER_HEADING_RE = re.compile(r"^第[一二三四五六七八九十]+[节章]")
_CHAPTER_HEADING_MAX_LEN = 40
# 已知章节名（不带序号时的标题，如 xlsx 里单独一行的“经营情况讨论与分析”“风险提示”）
_KNOWN_HEADINGS: set[str] = {
    "主要财务指标",
    "经营情况讨论与分析",
    "管理层讨论与分析",
    "风险提示",
    "重要提示",
    "免责声明",
}
# 文档标题特征：含“主要财务指标”（如“宁德时代（300750）2026Q3 主要财务指标与经营情况摘要”）
_TITLE_HINT = "主要财务指标"

# 逻辑列 → 可接受的列名别名（xlsx 多级表头 / pdf 表格共用）
_COL_ALIASES: dict[str, tuple[str, ...]] = {
    "metric": ("指标名称", "指标名", "指标"),
    "key": ("指标代码", "指标键", "指标key"),
    "unit": ("单位",),
    "period": ("报告期", "期间"),
    "value": ("数值", "值", "本期数"),
}
# 表头行里允许出现的列名集合（含“备注”）；用于识别并跳过多级表头的上层行
_HEADER_TOKENS: set[str] = {alias for aliases in _COL_ALIASES.values() for alias in aliases} | {"备注"}
# 数值最多保留 4 位小数（源数据精度 1 位；避免浮点尾数如 1297.5000000001）
_FLOAT_MAX_DECIMALS = 4

# 全角 → 半角映射：只覆盖字母 / 数字 / 数值符号（中文标点保持原样，见 normalize_text 说明）
_FULLWIDTH_TRANS = str.maketrans(
    {
        **{chr(code): chr(code - 0xFEE0) for code in range(0xFF10, 0xFF1A)},  # ０-９
        **{chr(code): chr(code - 0xFEE0) for code in range(0xFF21, 0xFF3B)},  # Ａ-Ｚ
        **{chr(code): chr(code - 0xFEE0) for code in range(0xFF41, 0xFF5B)},  # ａ-ｚ
        "．": ".",
        "％": "%",
        "＋": "+",
        "－": "-",
    }
)


def normalize_text(text: str) -> str:
    """清洗单行文本：全角字母/数字/％统一为半角 + 去首尾空白 + 压缩连续空白（S1-rag.md §4.4 离线步骤 2）。

    注意：**不使用 NFKC**——NFKC 会把中文全角标点（，；：（））也转成 ASCII，导致引用片段中英文标点混杂；
    这里只把全角 Ａ-Ｚ / ａ-ｚ / ０-９ 与 ．％＋－ 转半角（保证“２０２６Ｑ３”→“2026Q3”这类归一化），中文标点保留。
    """
    normalized = text.translate(_FULLWIDTH_TRANS)
    # 不换行空格 / 全角空格统一成普通空格，再压缩连续空白
    normalized = normalized.replace("\u3000", " ").replace("\xa0", " ")
    return re.sub(r"\s+", " ", normalized).strip()


def is_noise_line(line: str) -> bool:
    """判断是否噪声行（页眉页脚 / 页码 / 公章水印）；空行也视为噪声。"""
    text = normalize_text(line)
    if not text:
        return True
    return any(pattern.match(text) for pattern in _NOISE_PATTERNS)


def format_number(value: Any) -> str:
    """数值转 XML 文本：整数去掉 `.0`；浮点最多 4 位小数；字符串原样归一化。"""
    if isinstance(value, bool):  # bool 是 int 子类，先拦下（避免 True → "1"）
        return str(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))  # 10000.0 → "10000"
        return f"{value:.{_FLOAT_MAX_DECIMALS}f}".rstrip("0").rstrip(".")
    return normalize_text(str(value))


def build_financial_table_xml(rows: Iterable[tuple[str, str, str]]) -> str:
    """把 `(metric, value, period)` 行集合拼成 `<financial_table>` XML（红线 3 的固定结构）。"""
    lines = ["<financial_table>"]
    for metric, value, period in rows:
        # XML 转义：指标名里可能有 & < >（避免生成非法 XML）
        lines.append(
            "<row>"
            f"<metric>{xml_escape(normalize_text(metric))}</metric>"
            f"<value>{xml_escape(normalize_text(value))}</value>"
            f"<period>{xml_escape(normalize_text(period))}</period>"
            "</row>"
        )
    lines.append("</financial_table>")
    return "\n".join(lines)


@dataclass(frozen=True)
class ParsedBlock:
    """解析后的一个内容块（chunker 的直接输入）。

    - `kind`：title（文档标题，chunker 不切分）/ heading（章节标题）/ paragraph（段落）/ table（XML 表格）；
    - `section`：所属章节标题（最近的 heading；标题/表格前无章节时为 None）；
    - `page`：页码（PDF 为真实页号；xlsx 记为 1）。
    """

    kind: BlockKind
    text: str
    section: str | None = None
    page: int | None = None


@dataclass
class ParsedDocument:
    """整份文档的解析结果（blocks 已按阅读顺序排列）。"""

    source_file: str
    file_type: str  # "xlsx" / "pdf"
    blocks: list[ParsedBlock] = field(default_factory=list)
    # OCR 未开启 / 空页等提示（S1-rag.md §4.4 离线步骤 1：Demo 默认关闭并记录 skipped）
    warnings: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        """全部 block 文本拼成整文（测试/调试用；入库以 blocks → chunk 为准）。"""
        return "\n".join(block.text for block in self.blocks)

    @property
    def title(self) -> str | None:
        """文档标题（第一个 title block；没有则 None）。"""
        for block in self.blocks:
            if block.kind == "title":
                return block.text
        return None

    @property
    def tables(self) -> list[ParsedBlock]:
        """所有表格 block（XML 文本）。"""
        return [block for block in self.blocks if block.kind == "table"]


# ---------------------------------------------------------------------------
# 表头识别与表格抽取（xlsx 多级表头与 pdf 表格共用）
# ---------------------------------------------------------------------------
def _row_texts(cells: Sequence[Any]) -> list[str]:
    """把一行单元格统一转成归一化文本（None → 空串）。"""
    return [normalize_text("" if cell is None else str(cell)) for cell in cells]


def find_column_map(cells: Sequence[Any]) -> dict[str, int] | None:
    """在表头行里定位 metric / value / period（+ key / unit）列下标；识别不到返回 None。

    多级表头：上层合并行（如“指标 | 单位 | 报告期 | 数值”）与叶子行（“指标名称 | 指标代码 | ...”）
    都能识别出列下标（合并单元格已把左上角值填充到整段），后续取“第一个识别到的表头”为准。
    """
    colmap: dict[str, int] = {}
    for idx, text in enumerate(_row_texts(cells)):
        if not text:
            continue
        for logical, aliases in _COL_ALIASES.items():
            if logical not in colmap and text in aliases:
                colmap[logical] = idx
                break
    # 必须同时有“指标列”和“数值列”才算表格表头（避免把普通含“单位/备注”的句子行误判）
    if "metric" in colmap and "value" in colmap:
        return colmap
    return None


def _is_header_like_row(cells: Sequence[Any]) -> bool:
    """整行是否像表头（所有非空值都属于列名集合）——用于跳过多级表头行。"""
    texts = [text for text in _row_texts(cells) if text]
    if not texts or len(texts) > 8:
        return False
    return all(text in _HEADER_TOKENS for text in texts)


def _to_number(value: Any) -> float | None:
    """把单元格 / 字符串尝试转成数字（去掉千分位逗号与空白）；失败返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    cleaned = normalize_text(str(value)).replace(",", "").replace("，", "")
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def extract_table_rows(
    rows: Sequence[Sequence[Any]],
) -> tuple[dict[str, int] | None, list[tuple[str, str, str]]]:
    """从二维表格行中抽取 `(header 列映射, [(metric, value, period), ...])`。

    通用规则（xlsx 与 pdf 共用）：
    - 遇到“可识别出 metric + value 列”的行视为表头（多级表头时第一个识别到的生效）；
    - 表头之后连续满足“metric 非空 + value 可转数字”的行即数据行；
    - 遇到噪声行 / 非数值行 / 空行即结束（一张表只抽连续数据区）。
    """
    colmap: dict[str, int] | None = None
    data: list[tuple[str, str, str]] = []
    for raw_row in rows:
        cells = list(raw_row)
        header_map = find_column_map(cells)
        if header_map is not None:
            if colmap is None:
                colmap = header_map  # 第一个表头生效（多级表头的其余表头行直接跳过）
            continue
        if colmap is None or _is_header_like_row(cells):
            continue  # 表头之前的内容 / 表头残行
        # 数据行：metric 非空 + value 可转数字
        metric_cell = cells[colmap["metric"]] if colmap["metric"] < len(cells) else None
        value_cell = cells[colmap["value"]] if colmap["value"] < len(cells) else None
        metric = normalize_text("" if metric_cell is None else str(metric_cell))
        if not metric or is_noise_line(metric):
            break
        number = _to_number(value_cell)
        if number is None:
            break
        period = ""
        if "period" in colmap and colmap["period"] < len(cells):
            period_cell = cells[colmap["period"]]
            period = normalize_text("" if period_cell is None else str(period_cell))
        data.append((metric, format_number(number), period))
    return colmap, data


def _row_is_table_data(row: Sequence[Any], header_row: Sequence[Any]) -> bool:
    """判断某行是否属于表头对应的数据行（复用 extract_table_rows，保证口径一致）。"""
    _, data = extract_table_rows([header_row, row])
    return len(data) == 1


# ---------------------------------------------------------------------------
# .xlsx 解析（openpyxl；保留合并单元格 / 多级表头语义）
# ---------------------------------------------------------------------------
def _sheet_matrix(ws: Any) -> list[list[Any]]:
    """读取工作表为二维矩阵，并把合并单元格的左上角值填充到整个合并区域。"""
    max_row = ws.max_row or 0
    max_col = ws.max_column or 0
    matrix: list[list[Any]] = [
        [ws.cell(row=r, column=c).value for c in range(1, max_col + 1)]
        for r in range(1, max_row + 1)
    ]
    # 合并单元格：把左上角值铺满整块（标题跨列 / 多级表头纵向合并都依赖这一步）
    for rng in ws.merged_cells.ranges:
        top_left = matrix[rng.min_row - 1][rng.min_col - 1]
        for r in range(rng.min_row, rng.max_row + 1):
            for c in range(rng.min_col, rng.max_col + 1):
                if matrix[r - 1][c - 1] is None:
                    matrix[r - 1][c - 1] = top_left
    return matrix


def _first_text(row: Sequence[Any]) -> str:
    """取一行里第一个非空文本（用于噪声判断 / 章节标题 / 段落）。"""
    for cell in row:
        text = normalize_text("" if cell is None else str(cell))
        if text:
            return text
    return ""


def _distinct_texts(row: Sequence[Any]) -> list[str]:
    """一行里的去重非空文本（保持出现顺序）。"""
    seen: list[str] = []
    for cell in row:
        text = normalize_text("" if cell is None else str(cell))
        if text and text not in seen:
            seen.append(text)
    return seen


def _looks_like_heading(text: str) -> bool:
    """文本是否像章节标题：中文序号开头（一、二、…）、章级序号（第X节 / 第X章）或命中已知章节名。

    为什么要认 `第X节 / 第X章`：真实年报的章标题就是“第三节 管理层讨论与分析”，
    不认的话 `section` 只会落到章内小标题上，章节截取（S1-rag.md §3.4）就命不中目标章节。
    """
    return (
        bool(_HEADING_ORDINAL_RE.match(text))
        or (bool(_CHAPTER_HEADING_RE.match(text)) and len(text) <= _CHAPTER_HEADING_MAX_LEN)
        or text in _KNOWN_HEADINGS
    )


def _first_cell_is_bold(ws: Any, row_number: int, row: Sequence[Any]) -> bool:
    """该行第一个非空单元格是否加粗（xlsx 里章节标题/标题行的排版特征）。"""
    for idx, cell in enumerate(row):
        if cell is not None and str(cell).strip():
            try:
                return bool(ws.cell(row=row_number, column=idx + 1).font.bold)
            except Exception:  # noqa: BLE001 - 样式读取失败不影响解析（退回文本规则）
                return False
    return False


def _parse_worksheet(ws: Any, doc: ParsedDocument) -> None:
    """解析单个工作表：标题 / 章节标题 / 段落 / XML 表格 按行序输出到 `doc.blocks`。"""
    matrix = _sheet_matrix(ws)
    # 定位第一个表头行（可识别 metric + value 列）；用于后续数据行判定与列映射
    header_idx: int | None = None
    for idx, row in enumerate(matrix):
        if find_column_map(row) is not None:
            header_idx = idx
            break

    section: str | None = None            # 当前所属章节（最近的 heading）
    title_done = doc.title is not None    # 是否已经产出过文档标题
    row_idx = 0
    while row_idx < len(matrix):
        row = matrix[row_idx]
        distinct = _distinct_texts(row)
        first = _first_text(row)
        # 空行 / 只有噪声文本的行：跳过（S1-rag.md §4.4 离线步骤 2）
        if not distinct or (len(distinct) == 1 and is_noise_line(first)):
            row_idx += 1
            continue
        # 表头行（含多级表头上层行）：跳过（列语义在表格 XML 抽取时已使用）
        if find_column_map(row) is not None or _is_header_like_row(row):
            row_idx += 1
            continue
        # 表格数据区：表头之后连续的数据行 → 组装成一个整表 XML（红线 3：整表一个块）
        if header_idx is not None and row_idx > header_idx and _row_is_table_data(row, matrix[header_idx]):
            data_rows: list[Sequence[Any]] = []
            cursor = row_idx
            while cursor < len(matrix) and _row_is_table_data(matrix[cursor], matrix[header_idx]):
                data_rows.append(matrix[cursor])
                cursor += 1
            _, rows = extract_table_rows([matrix[header_idx], *data_rows])
            if rows:
                doc.blocks.append(
                    ParsedBlock(kind="table", text=build_financial_table_xml(rows), section=section, page=1)
                )
            row_idx = cursor
            continue
        # 合并成单值的长行：标题 / 章节标题（加粗或命中标题规则）
        single_value = len(distinct) == 1
        text = distinct[0] if single_value else " ".join(distinct)
        bold = _first_cell_is_bold(ws, row_idx + 1, row)
        if single_value and (bold or _looks_like_heading(text)):
            if not title_done and (_TITLE_HINT in text or row_idx == 0):
                doc.blocks.append(ParsedBlock(kind="title", text=text, section=None, page=1))
                title_done = True
            else:
                section = text
                doc.blocks.append(ParsedBlock(kind="heading", text=text, section=section, page=1))
            row_idx += 1
            continue
        # 其余为正文段落（section = 最近的章节标题）
        doc.blocks.append(ParsedBlock(kind="paragraph", text=text, section=section, page=1))
        row_idx += 1


def parse_xlsx(path: Path | str) -> ParsedDocument:
    """解析 `.xlsx`（openpyxl，data_only=True 取计算结果）；遍历所有工作表。"""
    from openpyxl import load_workbook

    file_path = Path(path)
    doc = ParsedDocument(source_file=file_path.name, file_type="xlsx")
    wb = load_workbook(str(file_path), data_only=True)
    try:
        for ws in wb.worksheets:
            _parse_worksheet(ws, doc)
    finally:
        wb.close()
    return doc


# ---------------------------------------------------------------------------
# .pdf 解析（pdfplumber；表格 → XML，正文按折行合并为段落）
# ---------------------------------------------------------------------------
# 句子结束标点：遇到这些标点即认为 PDF 的折行段落已结束（用于合并折行）
_SENTENCE_END = ("。", "！", "？", "!", "?", "；", ";")


def _join_wrapped_lines(lines: Sequence[str]) -> str:
    """把 PDF 的折行拼成一段：中文直接拼接；英文/数字相邻边界补一个空格。"""
    text = ""
    for line in lines:
        if not text:
            text = line
            continue
        # 英文/数字跨行时补空格（"revenue" + "2026"），中文直接拼接（"同比" + "增长明显。"）
        if text[-1].isascii() and text[-1].isalnum() and line[0].isascii() and line[0].isalnum():
            text += " " + line
        else:
            text += line
    return text


def parse_pdf(path: Path | str, *, ocr_enabled: bool = False) -> ParsedDocument:
    """解析 `.pdf`（pdfplumber）：表格整体 → XML；表格外文本按章节/段落切 block。

    - 页眉页脚 / 页码通过 `is_noise_line` 过滤（S1-rag.md §4.4 离线步骤 2）；
    - 表格用 `find_tables` 定位，`outside_bbox` 把表格区域从正文里扣掉（避免表格文字重复进入段落）；
    - `ocr_enabled=False`（Demo 默认）时，纯图片扫描页只记录 warning（skipped），不抛异常。
    """
    import pdfplumber

    file_path = Path(path)
    doc = ParsedDocument(source_file=file_path.name, file_type="pdf")
    section: str | None = None
    title_done = False

    with pdfplumber.open(str(file_path)) as pdf:
        for page_no, page in enumerate(pdf.pages, start=1):
            # elements：(纵向坐标 top, 类型, 内容)；按 top 排序恢复阅读顺序（表格与段落按位置交错）
            elements: list[tuple[float, str, str]] = []
            rest = page
            for table_obj in page.find_tables():
                table_rows = table_obj.extract() or []
                _, rows = extract_table_rows(table_rows)
                if rows:
                    elements.append((float(table_obj.bbox[1]), "table", build_financial_table_xml(rows)))
                # 扣掉表格区域，后续文本提取不再包含表格内文字
                rest = rest.outside_bbox(table_obj.bbox)

            text_lines = rest.extract_text_lines() if hasattr(rest, "extract_text_lines") else []
            for line in text_lines:
                elements.append((float(line.get("top", 0.0)), "line", str(line.get("text", ""))))
            if not elements:
                # 整页无文本（疑似扫描页/图片页）：OCR 默认关闭 → 记录 skipped（S1-rag.md §4.4 离线步骤 1）
                if getattr(page, "images", None) and not ocr_enabled:
                    doc.warnings.append(f"page {page_no}: 扫描页未开启 OCR，已跳过（skipped）")
                continue

            elements.sort(key=lambda item: item[0])
            pending: list[str] = []

            def _flush_paragraph() -> None:
                """把 pending 里的折行合并成一个段落 block 并清空（中文断行拼接）。"""
                if not pending:
                    return
                paragraph = _join_wrapped_lines(pending)
                pending.clear()
                if not is_noise_line(paragraph):
                    doc.blocks.append(
                        ParsedBlock(kind="paragraph", text=paragraph, section=section, page=page_no)
                    )

            for _, kind, payload in elements:
                if kind == "table":
                    _flush_paragraph()
                    doc.blocks.append(ParsedBlock(kind="table", text=payload, section=section, page=page_no))
                    continue
                text = normalize_text(payload)
                if is_noise_line(text):
                    continue
                if _looks_like_heading(text):
                    _flush_paragraph()
                    section = text
                    doc.blocks.append(ParsedBlock(kind="heading", text=text, section=section, page=page_no))
                    continue
                # 标题：首行含“主要财务指标”且带括号（公司/证券代码信息）
                if not title_done and _TITLE_HINT in text and ("(" in text or "（" in text):
                    _flush_paragraph()
                    doc.blocks.append(ParsedBlock(kind="title", text=text, section=None, page=page_no))
                    title_done = True
                    continue
                pending.append(text)
                # 句末标点 → 段落结束（否则继续与下一折行拼接）
                if text.endswith(_SENTENCE_END):
                    _flush_paragraph()
            _flush_paragraph()

    return doc


# ---------------------------------------------------------------------------
# 统一入口
# ---------------------------------------------------------------------------
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")


def parse_md(path: Path | str) -> ParsedDocument:
    """解析 `.md`（T1-11：fixture 摘录与用户上传的 markdown）：`#` 为文档标题，`##` 起为章节标题，其余按行成段。

    为什么单独写：`.md` 没有表格 XML 转换问题，也不需要页眉页脚清洗，只要**保持章节维度**（chunker 靠 `section` 合并），
    这样 fixture 摘录入的库与 PDF 走的 chunker / 检索链路完全一致（S1-rag.md §4.4 离线步骤 1）。
    """
    file_path = Path(path)
    doc = ParsedDocument(source_file=file_path.name, file_type="md")
    section: str | None = None
    for raw_line in file_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _MD_HEADING_RE.match(line)
        if match:
            title = normalize_text(match.group(2))
            if len(match.group(1)) == 1:
                # 一级标题 = 文档标题（chunker 不切分它）
                doc.blocks.append(ParsedBlock(kind="title", text=title, section=None, page=1))
            else:
                section = title
                doc.blocks.append(ParsedBlock(kind="heading", text=title, section=section, page=1))
            continue
        text = normalize_text(line)
        if text and not is_noise_line(text):
            doc.blocks.append(ParsedBlock(kind="paragraph", text=text, section=section, page=1))
    return doc


def parse_file(path: Path | str, *, ocr_enabled: bool = False) -> ParsedDocument:
    """按扩展名分派解析器（`.xlsx` / `.pdf` / `.md`）；其他类型抛 `ValueError`（上传白名单由 S3 路由把关）。"""
    file_path = Path(path)
    suffix = file_path.suffix.lower()
    if suffix == ".xlsx":
        return parse_xlsx(file_path)
    if suffix == ".pdf":
        return parse_pdf(file_path, ocr_enabled=ocr_enabled)
    if suffix == ".md":
        return parse_md(file_path)
    raise ValueError(f"不支持的文档类型：{suffix}（仅支持 .xlsx / .pdf / .md）")
