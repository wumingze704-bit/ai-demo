"""示例数据生成脚本（T0-07；契约：contracts.md §5.1、S7-eval.md §10.1、S0-foundation.md §1.2）。

产出（默认写到 `backend/data/`，与运行目录无关）：
- `backend/data/seed.sqlite`：`financial_metrics`（2 家公司 × 2 期 × 10 个指标 = 40 行）、
  `documents`（4 份样例 × xlsx/pdf = 8 行）；`rag_documents` 表随 schema 建好但留空（S1 ingest 填充）。
- `backend/data/seed/{stock_code}_{period}_report.xlsx|pdf`：8 个样例文件（含合并单元格/多级表头/页码噪声，
  用于 S1 parser 与 chunker 的样例输入）。
- `backend/data/sentiment_mock.json`：舆情 mock 数据，`normal`（正常）/ `high_risk`（高风险）两场景。

约定（重要）：
- 全部为 **mock 示例数据**，非真实财报/行情，不构成投资建议。
- 2 家公司：`600519 贵州茅台`（正常样例）、`300750 宁德时代`（**高风险样例：2026Q3 资产负债率 85.0%**，
  对应 `S7-eval.md` g12 的 HITL interrupt 演示）；2 期：`2026Q2`、`2026Q3`（最新）。
- 可重复执行：每次重建 `seed.sqlite` 并覆盖样例文件，不报错、不产生重复行。
- 表 DDL：若 `backend/app/db/schema.sql` 已存在（S1 落地后）则执行它；否则用本脚本内置的
  3 张表 fallback DDL（列名与 contracts.md §5.1 一致）。

用法（在 `backend/` 目录下）：
    python -m app.scripts.seed_data
    # 或
    python app/scripts/seed_data.py
"""

from __future__ import annotations

import hashlib      # 文件内容指纹（documents.content_hash）
import json         # sentiment_mock.json 序列化
import sqlite3      # 直接写 seed.sqlite（本脚本不依赖 app.config，避免无 .env 时无法跑）
import sys          # 直接以脚本方式运行时的 sys.path 兜底
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

# 直接 `python app/scripts/seed_data.py` 时 __package__ 为空，`app.*` 导入会失败；
# 这里把 backend/ 根加入 sys.path，保证“模块方式 / 脚本方式”两种运行方式行为一致。
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

# 路径基准：本文件 = backend/app/scripts/seed_data.py → parents[2] = backend/
# 全部路径从 __file__ 反推，保证从任何 cwd 运行都写到同一处（不受 cwd 影响）。
BACKEND_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = BACKEND_DIR / "data"                                # 默认输出目录（测试里传 tmp_path 覆盖）
SCHEMA_FILE = BACKEND_DIR / "app" / "db" / "schema.sql"        # S1 落地后的 14 表完整 schema（优先执行）

# 固定时间戳：保证重复执行生成的数据完全一致（documents.created_at 不随运行时间漂移）
SEED_CREATED_AT = "2026-10-30T00:00:00+00:00"
# 报告期按“旧 → 新”排列；2026Q3 是最新期（g01/g09/g12 等用例都基于 2026Q3）
PERIODS: tuple[str, ...] = ("2026Q2", "2026Q3")


@dataclass(frozen=True)
class Company:
    """示例公司元数据；frozen=True 防止运行中被意外修改（数据常量只读）。"""

    stock_code: str   # 6 位股票代码（红线 2 正则 ^\\d{6}$）
    stock_name: str   # 中文全称（写库 / 文档标题）
    short_name: str   # 简称（表格 / 叙述里用）


# 2 家公司的选择与 DI-002 对齐：600519 贵州茅台（正常样例）+ 300750 宁德时代（高风险样例），
# 与 S7-eval.md §10.1 的 g01/g02/g03/g04/g09/g12 用到的标的保持一致。
COMPANIES: tuple[Company, ...] = (
    Company(stock_code="600519", stock_name="贵州茅台", short_name="茅台"),
    Company(stock_code="300750", stock_name="宁德时代", short_name="宁德时代"),
)
# 以股票代码为键的索引：build_sentiment_mock 等处按代码取公司信息
COMPANY_BY_CODE = {c.stock_code: c for c in COMPANIES}

# 10 个 mock 指标（8–10 个区间内）：(metric_key, metric_name, unit)
# - metric_key 用英文 snake_case：给 query_financial_db / calculate_metric / LLM slots 用；
# - metric_name / unit 是展示用中文；
# - 元组顺序 = xlsx / pdf 表格中的行顺序（也是数字段落的排序依据）。
METRIC_DEFS: tuple[tuple[str, str, str], ...] = (
    ("revenue", "营业收入", "亿元"),
    ("net_profit_attr", "归母净利润", "亿元"),
    ("total_assets", "资产总计", "亿元"),
    ("total_liabilities", "负债合计", "亿元"),
    ("debt_ratio", "资产负债率", "%"),
    ("gross_margin", "毛利率", "%"),
    ("cash_and_equivalents", "货币资金", "亿元"),
    ("operating_cash_flow", "经营活动产生的现金流量净额", "亿元"),
    ("rd_expense", "研发费用", "亿元"),
    ("roe", "净资产收益率", "%"),
)

# 需要说明计算口径的指标备注（写进 xlsx 的“备注”列；其它指标留空）
METRIC_NOTES: dict[str, str] = {
    "debt_ratio": "= 负债合计 / 资产总计 * 100",
    "roe": "= 归母净利润 / 期末净资产 * 100（示例简化口径）",
}

# 数值保持内部自洽（L3 数值一致性可校验）：
#   debt_ratio = total_liabilities / total_assets * 100
#   roe        = net_profit_attr / (total_assets - total_liabilities) * 100
METRICS: dict[tuple[str, str], dict[str, float]] = {
    ("600519", "2026Q2"): {
        "revenue": 834.6, "net_profit_attr": 419.3, "total_assets": 2980.4,
        "total_liabilities": 692.1, "debt_ratio": 23.2, "gross_margin": 91.6,
        "cash_and_equivalents": 1796.2, "operating_cash_flow": 402.7,
        "rd_expense": 11.9, "roe": 18.3,
    },
    ("600519", "2026Q3"): {
        "revenue": 1297.5, "net_profit_attr": 656.2, "total_assets": 3100.0,
        "total_liabilities": 713.0, "debt_ratio": 23.0, "gross_margin": 91.8,
        "cash_and_equivalents": 1850.5, "operating_cash_flow": 588.4,
        "rd_expense": 18.6, "roe": 27.5,
    },
    ("300750", "2026Q2"): {
        "revenue": 1486.2, "net_profit_attr": 231.5, "total_assets": 9650.0,
        "total_liabilities": 7334.0, "debt_ratio": 76.0, "gross_margin": 25.1,
        "cash_and_equivalents": 1988.7, "operating_cash_flow": 356.4,
        "rd_expense": 112.8, "roe": 10.0,
    },
    # 高风险样例：资产负债率 85.0%（> 80% 安全阈值，触发 HITL）
    ("300750", "2026Q3"): {
        "revenue": 2160.8, "net_profit_attr": 342.7, "total_assets": 10000.0,
        "total_liabilities": 8500.0, "debt_ratio": 85.0, "gross_margin": 24.6,
        "cash_and_equivalents": 2105.3, "operating_cash_flow": 512.9,
        "rd_expense": 168.4, "roe": 22.8,
    },
}

# 经营情况讨论与风险提示（写进 xlsx/pdf 正文段落）：
# - 给 S1 的 parser / chunker 提供“非表格正文”语料；
# - 300750 的段落与 METRICS 对齐（写明 85.0% 高负债），供 RAG 召回与风险话术使用；
# - 600519 用正常口径，作为正常对照样例。
NARRATIVES: dict[str, dict[str, object]] = {
    "600519": {
        "paragraphs": [
            "报告期内公司主营产品动销保持稳定，直销渠道占比继续提升，产品结构优化带动毛利率维持在 91% 以上的较高水平。",
            "公司货币资金充裕，经营活动产生的现金流量净额与归母净利润保持匹配；资产负债率处于较低区间，整体偿债能力稳健。",
        ],
        "risk_note": "本报告为示例数据（mock），不构成投资建议；白酒行业需求变化、渠道库存与价格体系波动值得持续关注。",
    },
    "300750": {
        "paragraphs": [
            "报告期内公司动力电池出货量保持增长，储能业务收入占比提升，研发投入继续加大，研发费用同比增长明显。",
            "为支撑产能扩张，公司有息负债规模上升；报告期末资产负债率达 85.0%（示例数据，mock），偿债压力与融资成本需重点关注。",
        ],
        "risk_note": "高风险样例：报告期末资产负债率 85.0% 超过 80% 安全阈值（示例数据，mock），用于演示 HITL 人工确认流程。",
    },
}

# 合规要求：即使示例文件也必须带免责声明（S2-infra.md §4.7；红线 7 的免责声明保留）
DISCLAIMER = "免责声明：本文件为示例数据（mock），仅用于 Demo 与评测，不构成任何投资建议。"

# 仅在 S1 的 db/schema.sql 尚未落地时使用（列名与 contracts.md §5.1 一致）。
# 为什么只建 3 张表：S0 只有 seed 需要写入 financial_metrics / documents（rag_documents 建空表给 S1 ingest 用）；
# 其余 11 张表（messages / trace_events / approvals 等）由 S1 的 schema.sql 统一建，避免两处 DDL 漂移。
FALLBACK_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS financial_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stock_code TEXT NOT NULL,
    stock_name TEXT NOT NULL,
    report_period TEXT NOT NULL,
    metric_key TEXT NOT NULL,
    metric_name TEXT NOT NULL,
    value REAL NOT NULL,
    unit TEXT NOT NULL,
    source_doc_id TEXT
);
-- 联合索引 (stock_code, report_period)：S1 query_financial_db 按“代码 + 报告期”查指标必须走它（contracts.md §5.1 / 红线 2）
CREATE INDEX IF NOT EXISTS idx_financial_metrics_stock_period
    ON financial_metrics (stock_code, report_period);

-- 文档版本管理：同一 doc_id 多版本时旧版本 status='inactive'（S1-rag.md §4.4 离线步骤 5）
CREATE TABLE IF NOT EXISTS documents (
    doc_id TEXT PRIMARY KEY,
    file_name TEXT NOT NULL,
    stock_code TEXT NOT NULL,
    report_period TEXT NOT NULL,
    version INTEGER NOT NULL,
    content_hash TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL
);

-- BM25 语料 + 审计（与 Qdrant financial_docs payload 对齐）；S0 只建表不写数据，S1 ingest 填充
CREATE TABLE IF NOT EXISTS rag_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id TEXT NOT NULL,
    chunk_id TEXT NOT NULL,
    chunk_text TEXT NOT NULL,
    section TEXT,
    page INTEGER,
    content_hash TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);
"""

def write_financial_xlsx(company: Company, period: str, metrics: dict[str, float], path: Path) -> None:
    """生成样例 xlsx：合并单元格 + 多级表头 + 页眉/页码噪声 + 经营讨论段落。

    为什么故意做得“不规整”：S1 的 `rag/parser.py` 必须能处理合并单元格 / 多级表头 / 页眉页码噪声
    （S1-rag.md §4.4 离线步骤 1–2、红线 3），这些样例就是它的回归输入。
    """
    # 延迟导入：openpyxl 只在真正生成文件时才需要，避免 import 本模块（如被测试/工具引用）就加载重依赖
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font

    wb = Workbook()
    ws = wb.active
    ws.title = "主要财务指标"
    # 页眉噪声：居中写一行“示例数据 · 仅供演示”，S1 parser 需能去掉
    ws.oddHeader.center.text = "示例数据 · 仅供演示"

    # 标题行：A1:F1 横向合并（parser 不能把合并标题当表头）
    ws["A1"] = f"{company.stock_name}（{company.stock_code}）{period} 主要财务指标（示例数据）"
    ws.merge_cells("A1:F1")
    ws["A1"].font = Font(bold=True, size=13)
    ws["A1"].alignment = Alignment(horizontal="center")

    # 多级表头（第 2–3 行）：A2:B2 横向合并，C2:F3 纵向合并
    ws["A2"] = "指标"
    ws.merge_cells("A2:B2")
    ws["A3"] = "指标名称"
    ws["B3"] = "指标代码"
    for col, text in (("C", "单位"), ("D", "报告期"), ("E", "数值"), ("F", "备注")):
        ws[f"{col}2"] = text
        ws.merge_cells(f"{col}2:{col}3")
    for cell in ("A2", "A3", "B3", "C2", "D2", "E2", "F2"):
        ws[cell].font = Font(bold=True)
        ws[cell].alignment = Alignment(horizontal="center", vertical="center")

    # 数据区（第 4 行起）：每行 6 列 = 指标名 / key / 单位 / 报告期 / 数值 / 备注
    row = 4
    for key, name, unit in METRIC_DEFS:
        ws.cell(row=row, column=1, value=name)
        ws.cell(row=row, column=2, value=key)
        ws.cell(row=row, column=3, value=unit)
        ws.cell(row=row, column=4, value=period)
        ws.cell(row=row, column=5, value=metrics[key])
        ws.cell(row=row, column=6, value=METRIC_NOTES.get(key, ""))
        row += 1

    # 噪声行（S1 parser 需要去掉页码 / 页眉类噪声）：单独占一行 + 留一空行
    ws.cell(row=row, column=1, value="第 1 页 共 1 页")
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=6)
    row += 2

    # 正文段落：标题 + 2 段经营讨论（用合并单元格包裹长文本，模拟真实财报版式）
    narrative = NARRATIVES[company.stock_code]
    paragraphs = narrative["paragraphs"]
    assert isinstance(paragraphs, list)
    ws.cell(row=row, column=1, value="经营情况讨论与分析").font = Font(bold=True)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=6)
    row += 1
    for para in paragraphs:
        cell = ws.cell(row=row, column=1, value=para)
        # wrap_text：长段落在单元格内换行，避免看起来超长一行（也测试 parser 对多行文本的处理）
        cell.alignment = Alignment(wrap_text=True, vertical="top")
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=6)
        row += 1
    row += 1
    # 风险提示 + 免责声明：合规必备（S2-infra.md §4.7）
    ws.cell(row=row, column=1, value="风险提示").font = Font(bold=True)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=6)
    row += 1
    ws.cell(row=row, column=1, value=str(narrative["risk_note"]))
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=6)
    row += 2
    ws.cell(row=row, column=1, value=DISCLAIMER)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=6)

    # 列宽：只为可读性（不参与解析逻辑）
    for col, width in (("A", 32), ("B", 22), ("C", 8), ("D", 10), ("E", 12), ("F", 30)):
        ws.column_dimensions[col].width = width
    wb.save(path)


# reportlab 内置中文 CID 字体：无需在仓库/本机放字体文件即可渲染中文（避免把字体二进制加进 git）
_PDF_FONT = "STSong-Light"
# reportlab 的字体注册是进程级全局状态：只注册一次，避免重复注册报错/变慢
_pdf_font_ready = False


def _ensure_pdf_font() -> str:
    """注册中文 CID 字体（reportlab 内置 STSong-Light，无需本地字体文件）。"""
    global _pdf_font_ready
    # 延迟导入：reportlab 较重，只有真正生成 PDF 时才加载
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont

    if not _pdf_font_ready:
        pdfmetrics.registerFont(UnicodeCIDFont(_PDF_FONT))
        _pdf_font_ready = True
    return _PDF_FONT


def write_financial_pdf(company: Company, period: str, metrics: dict[str, float], path: Path) -> None:
    """生成样例 pdf：标题 + 指标表 + 经营讨论/风险提示 + 页眉/页码噪声。"""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    font = _ensure_pdf_font()
    # 样式：wordWrap="CJK" 必须开，否则中文长段落在 reportlab 里不会按字换行，会溢出页面
    title_style = ParagraphStyle("zh_title", fontName=font, fontSize=15, leading=21, wordWrap="CJK")
    body_style = ParagraphStyle("zh_body", fontName=font, fontSize=10.5, leading=16, wordWrap="CJK", spaceAfter=4)
    h2_style = ParagraphStyle("zh_h2", fontName=font, fontSize=12, leading=18, wordWrap="CJK", spaceBefore=8, spaceAfter=4)

    def _on_page(canvas: object, doc: object) -> None:
        """页眉 + 页码（噪声）：刻意画在每页，S1 parser 需能把它们过滤掉（S1-rag.md §4.4 离线步骤 2）。"""
        canvas.saveState()  # type: ignore[attr-defined]
        canvas.setFont(font, 9)  # type: ignore[attr-defined]
        canvas.drawString(20 * mm, A4[1] - 12 * mm, "示例数据 · 仅供演示（mock）")  # type: ignore[attr-defined]
        canvas.drawRightString(A4[0] - 20 * mm, 12 * mm, f"第 {doc.page} 页")  # type: ignore[attr-defined]
        canvas.restoreState()  # type: ignore[attr-defined]

    # story = reportlab 的“流式版面元素列表”：标题 → 指标表 → 经营讨论 → 风险提示 → 免责声明
    story: list[object] = [
        Paragraph(f"{company.stock_name}（{company.stock_code}）{period} 主要财务指标与经营情况摘要", title_style),
        Spacer(1, 4 * mm),
        Paragraph("数据说明：本文件为示例数据（mock），非真实财报，不构成任何投资建议。", body_style),
        Paragraph("一、主要财务指标", h2_style),
    ]

    # 指标表：表头 1 行 + 10 个指标行；数值统一保留 1 位小数（与 METRICS 精度一致）
    rows: list[list[str]] = [["指标名称", "指标代码", "单位", "报告期", "数值"]]
    for key, name, unit in METRIC_DEFS:
        rows.append([name, key, unit, period, f"{metrics[key]:.1f}"])
    # colWidths 合计 152mm ≈ A4 去掉左右 20mm 边距后的可用宽度（210-40=170mm 内留余量）
    table = Table(rows, colWidths=[52 * mm, 34 * mm, 18 * mm, 24 * mm, 24 * mm])
    table.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), font),           # 全表用中文字体
                ("FONTSIZE", (0, 0), (-1, -1), 9.5),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#E8EEF7")),  # 表头浅底
                ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),   # 网格线（pdfplumber 提取表格用）
                ("ALIGN", (2, 1), (-1, -1), "RIGHT"),           # 单位/报告期/数值右对齐
            ]
        )
    )
    story.append(table)

    # 正文段落：与 xlsx 共用 NARRATIVES（保证两种格式内容一致，便于 parser 结果比对）
    narrative = NARRATIVES[company.stock_code]
    paragraphs = narrative["paragraphs"]
    assert isinstance(paragraphs, list)
    story.append(Paragraph("二、经营情况讨论与分析", h2_style))
    for para in paragraphs:
        story.append(Paragraph(str(para), body_style))
    story.append(Paragraph("三、风险提示", h2_style))
    story.append(Paragraph(str(narrative["risk_note"]), body_style))
    story.append(Spacer(1, 4 * mm))
    story.append(Paragraph(DISCLAIMER, body_style))

    # 页面尺寸/边距：A4 + 四边 20mm（与 colWidths 的宽度预算对应）；title/author 写入 PDF 元数据
    doc = SimpleDocTemplate(
        str(path),
        pagesize=A4,
        leftMargin=20 * mm,
        rightMargin=20 * mm,
        topMargin=20 * mm,
        bottomMargin=20 * mm,
        title=f"{company.stock_name} {period} 主要财务指标（示例数据）",
        author="stock-agent-demo seed_data.py",
    )
    # 首页/后续页都用同一个页眉页脚回调（多页时页码会自动递增）
    doc.build(story, onFirstPage=_on_page, onLaterPages=_on_page)


def _sentiment_item(
    kind: str, title: str, summary: str, sentiment: str,
    window: str, published_at: str, source: str,
) -> dict[str, str]:
    """构造一条舆情条目；字段对应 `fetch_market_sentiment` 返回的 items（S2-infra.md §4.5 工具 3）。"""
    return {
        "type": kind,                # announcement / capital_flow / news（异动/资金流/公告摘要）
        "title": title,
        "summary": summary,
        "sentiment": sentiment,      # positive / neutral / negative（risk_check 规则用）
        "window": window,            # 1d / 7d / 30d（对应工具参数 window，可按时间窗过滤）
        "published_at": published_at,
        "source": source,            # S2-infra.md §4.5：舆情结果必须带 source（断言“含 source”）
    }


def _sentiment_entry(
    company: Company, scenario: str, items: list[dict[str, str]],
    confidence: float, risk_flags: list[str] | None = None,
) -> dict[str, object]:
    """构造某公司某场景的舆情结果：结构与 S3-vertical-slice.md §3.1 `sentiment_evidence` 对齐（items/sources/confidence/degraded）。"""
    # sources 去重 + 排序：保证 JSON 输出稳定（便于 diff / 断言“含 source”）
    sources = sorted({item["source"] for item in items})
    return {
        "stock_code": company.stock_code,
        "stock_name": company.stock_name,
        "scenario": scenario,          # normal / high_risk（调用方按场景选读）
        "items": items,
        "sources": sources,
        "confidence": confidence,      # 0~1；≥0.75 才认为可信（S4-intent-memory-context.md §4.1 同一阈值口径）
        "degraded": False,             # mock 模式不降级（真实 API 不可用时才置 True，红线 10）
        "risk_flags": risk_flags or [],# 如 high_debt / major_negative_news（risk_check → HITL 依据）
    }


def build_sentiment_mock() -> dict[str, object]:
    """舆情 mock：normal（正常）/ high_risk（高风险）两场景 × 2 家公司。

    用途：
    - `normal`：常规情绪样例（g03 宁德时代利空查询等）；
    - `high_risk`：负面样例（g12 高风险 interrupt 演示；300750 带 `risk_flags=[high_debt, major_negative_news]`）；
    - 每家公司两个场景都有条目，方便 S2/S3 通过场景开关做对照测试。
    """
    # —— normal（正常）场景：茅台/宁德时代均以中性/正面条目为主 ——
    maotai_normal = [
        _sentiment_item("announcement", "2026 年第三季度报告披露安排公告",
                        "公司拟于 2026-10-30 披露 2026 年第三季度报告。", "neutral", "7d", "2026-10-28", "巨潮资讯（mock）"),
        _sentiment_item("capital_flow", "主力资金小幅净流入",
                        "近 1 日主力资金净流入约 1.2 亿元（示例）。", "positive", "1d", "2026-10-30", "交易所公开数据（mock）"),
        _sentiment_item("news", "机构观点：旺季动销平稳",
                        "多家机构认为公司渠道库存健康、批价稳定（示例）。", "positive", "30d", "2026-10-15", "财经资讯（mock）"),
    ]
    catl_normal = [
        _sentiment_item("announcement", "关于储能业务进展的自愿性公告",
                        "公司披露储能系统订单与产能建设进展（示例）。", "positive", "7d", "2026-10-26", "巨潮资讯（mock）"),
        _sentiment_item("capital_flow", "北向资金净流入",
                        "近 1 日北向资金净流入约 2.4 亿元（示例）。", "positive", "1d", "2026-10-30", "交易所公开数据（mock）"),
        _sentiment_item("news", "行业月度数据：动力电池装机量同比增长",
                        "行业协会数据显示动力电池装机量同比保持增长（示例）。", "positive", "30d", "2026-10-12", "财经资讯（mock）"),
    ]
    # —— high_risk 里的宁德时代：高负债 + 负面舆情（risk_flags 含 high_debt，触发 risk_check → HITL）——
    catl_high_risk = [
        _sentiment_item("announcement", "关于债务结构与偿债压力的提示性公告",
                        "报告期末资产负债率升至 85.0%（示例），短期有息负债规模较大。", "negative", "7d", "2026-10-29", "巨潮资讯（mock）"),
        _sentiment_item("capital_flow", "主力资金大幅净流出",
                        "近 1 日主力资金净流出约 6.8 亿元（示例）。", "negative", "1d", "2026-10-30", "交易所公开数据（mock）"),
        _sentiment_item("news", "评级机构提示高杠杆风险",
                        "评级机构关注公司扩产带来的融资成本与偿债压力（示例）。", "negative", "30d", "2026-10-20", "财经资讯（mock）"),
    ]
    # —— high_risk 里的茅台：财务仍正常，只把舆情调成负面（测试“财务正常 + 舆情高风险”组合）——
    maotai_high_risk = [
        _sentiment_item("announcement", "关于股东减持计划的预披露公告",
                        "持股 5% 以上股东拟在未来 3 个月内减持不超过 0.5% 股份（示例）。", "negative", "7d", "2026-10-27", "巨潮资讯（mock）"),
        _sentiment_item("capital_flow", "主力资金小幅净流出",
                        "近 1 日主力资金净流出约 0.9 亿元（示例）。", "negative", "1d", "2026-10-30", "交易所公开数据（mock）"),
        _sentiment_item("news", "渠道调研：批价短期承压",
                        "部分区域批价出现小幅回落（示例）。", "negative", "30d", "2026-10-18", "财经资讯（mock）"),
    ]
    maotai = COMPANY_BY_CODE["600519"]
    catl = COMPANY_BY_CODE["300750"]
    # 顶层结构：{version, generated_by, note, windows, scenarios{normal|high_risk -> {stock_code -> entry}}}
    return {
        "version": "1.0",
        "generated_by": "backend/app/scripts/seed_data.py",
        "note": "示例数据（mock），非真实行情；供 fetch_market_sentiment 工具与评测使用",
        "windows": ["1d", "7d", "30d"],
        "scenarios": {
            "normal": {
                "600519": _sentiment_entry(maotai, "normal", maotai_normal, 0.82),
                "300750": _sentiment_entry(catl, "normal", catl_normal, 0.80),
            },
            "high_risk": {
                "600519": _sentiment_entry(maotai, "high_risk", maotai_high_risk, 0.78, ["major_negative_news"]),
                "300750": _sentiment_entry(catl, "high_risk", catl_high_risk, 0.86, ["high_debt", "major_negative_news"]),
            },
        },
    }


def sha256_file(path: Path) -> str:
    """内容指纹（取 sha256 前 16 位，用于 documents.content_hash）。"""
    # 截断到 16 位 hex（64 bit）：对 Demo 级别去重/幂等足够，且便于展示；完整哈希无必要
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def _load_schema_sql() -> str:
    """优先用 S1 的 `app/db/schema.sql`（14 表完整版）；未落地时用内置 3 表 fallback。"""
    # 单一事实来源：S1 的 schema.sql 是 14 表权威 DDL；它存在时必须优先执行，避免 fallback 与正式 schema 漂移
    if SCHEMA_FILE.exists():
        return SCHEMA_FILE.read_text(encoding="utf-8")
    return FALLBACK_SCHEMA_SQL


def rebuild_sqlite(
    db_path: Path,
    documents: Iterable[tuple[object, ...]],
    metrics: Iterable[tuple[object, ...]],
) -> None:
    """重建 `seed.sqlite`（删除旧文件 → 建表 → 参数化插入），保证重复执行不产生重复行。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # 先删除再重建：schema 变更 / 旧数据残留都能干净重置，天然幂等（测试里可连续调用）
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(str(db_path))
    try:
        # executescript：可一次执行多条 DDL（含注释与索引）；IF NOT EXISTS 保证 schema 可重复执行
        conn.executescript(_load_schema_sql())
        # 参数化 INSERT（? 占位）：与红线 2 “禁止字符串拼接 SQL” 同一原则，杜绝注入与转义问题
        conn.executemany(
            "INSERT INTO documents (doc_id, file_name, stock_code, report_period, version,"
            " content_hash, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            list(documents),
        )
        conn.executemany(
            "INSERT INTO financial_metrics (stock_code, stock_name, report_period, metric_key,"
            " metric_name, value, unit, source_doc_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            list(metrics),
        )
        conn.commit()
    finally:
        # try/finally 保证连接一定关闭（Windows 上文件句柄不释放会阻碍下次 unlink）
        conn.close()


def generate_all(data_dir: Path = DATA_DIR) -> dict[str, object]:
    """生成全部示例数据（可重复执行）。返回产出路径与行数摘要。"""
    seed_dir = data_dir / "seed"
    seed_dir.mkdir(parents=True, exist_ok=True)

    # 待写入 documents / financial_metrics 的行（先收集再一次性写库，减少半成品状态）
    documents: list[tuple[object, ...]] = []
    metric_rows: list[tuple[object, ...]] = []
    # 4 个 (公司 × 报告期) 组合 × 2 种格式（xlsx/pdf）= 8 个样例文件
    for company in COMPANIES:
        for period in PERIODS:
            values = METRICS[(company.stock_code, period)]
            for ext, writer in (("xlsx", write_financial_xlsx), ("pdf", write_financial_pdf)):
                path = seed_dir / f"{company.stock_code}_{period}_report.{ext}"
                writer(company, period, values, path)
                # doc_id 约定：doc_{code}_{period}_{ext}；version 固定 1（重新生成视为覆盖重建）
                documents.append(
                    (
                        f"doc_{company.stock_code}_{period}_{ext}",
                        path.name,
                        company.stock_code,
                        period,
                        1,
                        sha256_file(path),   # 文件内容指纹（改变内容 → hash 变化，便于幂等判断）
                        "active",
                        SEED_CREATED_AT,
                    )
                )
            # 指标行的 source_doc_id 指向同期的 xlsx 文档（表格即结构化来源），与 documents 行对应
            source_doc_id = f"doc_{company.stock_code}_{period}_xlsx"
            for key, name, unit in METRIC_DEFS:
                metric_rows.append(
                    (
                        company.stock_code,
                        company.stock_name,
                        period,
                        key,
                        name,
                        values[key],
                        unit,
                        source_doc_id,
                    )
                )

    db_path = data_dir / "seed.sqlite"
    rebuild_sqlite(db_path, documents, metric_rows)

    # 舆情 mock：normal / high_risk 两场景；ensure_ascii=False 保留中文（便于人工核对），indent=2 + 末尾换行便于 diff
    sentiment = build_sentiment_mock()
    sentiment_path = data_dir / "sentiment_mock.json"
    sentiment_path.write_text(
        json.dumps(sentiment, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    # 返回摘要：供 CLI 打印 / 测试断言（字段名与测试/test_seed_data.py 对齐）
    return {
        "sqlite": str(db_path),
        "documents": len(documents),
        "financial_metrics": len(metric_rows),
        "seed_files": len(list(seed_dir.iterdir())),
        "sentiment": str(sentiment_path),
    }


def main() -> int:
    """CLI 入口：生成全部示例数据并打印摘要（不含任何密钥/敏感信息）。"""
    result = generate_all()
    print("[seed_data] 示例数据已生成（mock，非真实数据）")
    for key, value in result.items():
        print(f"  {key}: {value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
