"""由 fixture 集构建测试库（T1-10；S1-rag.md §3.3；contracts.md §5.3）。

T1-10 起本模块**不再生成虚构业务数据**：
- fixture 集在 `backend/tests/fixtures/`（真实接口录制，进 git，契约 §5.3）；
- `build_fixture_db()` 读 fixture → 写 `stocks` / `financial_metrics`（原始科目 + 单期派生指标）/
  `news_items`（含注入特征扫描 `suspicious`），可再把年报摘录 `.md` 与投毒文档走 `rag.ingest` 入库；
- 生成物（`data/fixture.sqlite`、对应向量）不进 git。

保留的**样例文档渲染器**（`write_financial_xlsx` / `write_financial_pdf`）只服务 parser / chunker 的回归测试：
它们把给定的指标字典渲染成带合并单元格、多级表头、页眉页码噪声的 xlsx / pdf；数值由 `sample_metrics()`
从 fixture 集里取真实值，不再有写死的虚构数字。

用法：
```
cd backend
python -m app.scripts.seed_data                 # 生成 data/fixture.sqlite（+ 入库年报摘录）
python -m app.scripts.seed_data --no-docs       # 只建结构化表，不跑 RAG 入库
```
"""

from __future__ import annotations

import argparse
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.db import sqlite_db
from app.market_data.fixture_provider import FixtureProvider
from app.market_data.normalize import derive_metrics
from app.rag.scan import scan_text

logger = logging.getLogger(__name__)

# 路径基准：本文件 = backend/app/scripts/seed_data.py → parents[2] = backend/
BACKEND_DIR = Path(__file__).resolve().parents[2]
DEFAULT_FIXTURE_DIR = BACKEND_DIR / "tests" / "fixtures"
DEFAULT_DB_PATH = BACKEND_DIR / "data" / "fixture.sqlite"

DISCLAIMER = "免责声明：本文件为测试样例（数据取自录制 fixture 集），仅用于解析与检索回归测试，不构成任何投资建议。"
# 样例表格的 10 行（顺序 = 表格行顺序）：(显示 key, 中文名, 单位)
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
# 需要说明计算口径的指标备注（写进 xlsx 的“备注”列）
METRIC_NOTES: dict[str, str] = {
    "debt_ratio": "= 负债合计 / 资产总计 * 100",
    "roe": "= 归母净利润 / 期末归母权益 * 100（单期未年化）",
}

# 样例指标 key → fixture 的 metric_key（fixture 用原始科目名，这里换算成样例表格的显示口径）
_DISPLAY_KEY_SOURCE: dict[str, str] = {
    "revenue": "operate_income",
    "net_profit_attr": "parent_netprofit",
    "total_assets": "total_assets",
    "total_liabilities": "total_liabilities",
    "cash_and_equivalents": "monetary_funds",
    "operating_cash_flow": "netcash_operate",
    "rd_expense": "research_expense",
}
# 缺科目时的备选（银行 / 保险的利润表科目名与工商企业不同；仍缺就记 0，只在样例表格里占位）
_FALLBACK_SOURCE: dict[str, tuple[str, ...]] = {
    "parent_netprofit": ("netprofit",),
}

# ---- 固定 SQL 常量（红线 2：只允许代码常量 + ? 占位）----
_SQL_INSERT_STOCK = (
    "INSERT OR REPLACE INTO stocks (stock_code, stock_name, aliases, industry, exchange, list_date, updated_at)"
    " VALUES (?, ?, ?, ?, ?, ?, ?)"
)
_SQL_INSERT_METRIC = (
    "INSERT OR REPLACE INTO financial_metrics"
    " (stock_code, stock_name, report_period, metric_key, metric_name, value, unit, source, fetched_at)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_SQL_INSERT_NEWS = (
    "INSERT OR IGNORE INTO news_items"
    " (stock_code, title, summary, url, source, published_at, fetched_at, content_hash, suspicious)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


@dataclass(frozen=True)
class Company:
    """样例文档用的公司元数据（来自 fixture 的 `stocks.json`，不是虚构常量）。"""

    stock_code: str
    stock_name: str
    short_name: str


def _now_iso() -> str:
    """UTC ISO8601 时间戳（与 schema.sql 的时间列口径一致）。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _fixture_provider(fixture_dir: Path | str | None = None) -> FixtureProvider:
    """构造只读 fixture provider（不联网）。"""
    return FixtureProvider(Path(fixture_dir) if fixture_dir else DEFAULT_FIXTURE_DIR)


# ---------------------------------------------------------------------------
# 从 fixture 取数（样例文档渲染器与测试共用）
# ---------------------------------------------------------------------------
def sample_company(code: str, fixture_dir: Path | str | None = None) -> Company:
    """按代码从 fixture 取公司信息（简称 / 名称），供样例文档标题使用。"""
    stock = _fixture_provider(fixture_dir).list_stocks([code])[0]
    return Company(stock_code=stock.stock_code, stock_name=stock.stock_name, short_name=stock.stock_name)


def sample_metrics(code: str, period: str, fixture_dir: Path | str | None = None) -> dict[str, float]:
    """把 fixture 里某股票某报告期的原始科目换算成样例表格的 10 个显示指标（金额→亿元、比率→%）。

    为什么要有它：`write_financial_xlsx/pdf` 需要一份“10 行指标”的字典；旧版是写死的虚构数字（已删），
    现在从录制的真实科目里取（派生比率用 `derive_metrics` 同一套公式算，保证与业务库同口径）。
    """
    provider = _fixture_provider(fixture_dir)
    items = [item for item in provider.fetch_statements(code, 8) if item.report_period == period]
    if not items:
        raise KeyError(f"fixture 中没有 {code} {period} 的科目数据")
    by_key = {item.metric_key: item.value for item in items}
    derived = {item.metric_key: round(item.value, 1) for item in derive_metrics(code, period, items)}
    metrics: dict[str, float] = {}
    for display_key, source_key in _DISPLAY_KEY_SOURCE.items():
        value = by_key.get(source_key)
        # 银行（如工行）的利润表科目名与一般工商企业不同：缺的科目退到备选科目，仍缺则记 0（样例表要有 10 行）
        for alternative in _FALLBACK_SOURCE.get(source_key, ()):
            if value is None:
                value = by_key.get(alternative)
        if value is None:
            logger.warning("fixture 缺少科目 %s（%s %s）→ 样例表格该行记 0", source_key, code, period)
            value = 0.0
        # 金额统一成“亿元”显示（业务库存的是元）；保留 1 位小数与表格精度一致
        metrics[display_key] = round(value / 1e8, 1)
    for ratio_key in ("debt_ratio", "gross_margin", "roe"):
        metrics[ratio_key] = derived.get(ratio_key, 0.0)
    return metrics


def _narrative(company: Company, period: str, metrics: dict[str, float]) -> dict[str, Any]:
    """样例文档的正文（经营情况讨论 / 风险提示）——由真实指标拼出，不编造业务结论。

    只陈述“指标本身”，让 parser / chunker 的回归语料里既有表格也有正文段落（S1-rag.md §4.4 离线步骤 1–2）。
    """
    paragraphs = [
        f"{company.stock_name}（{company.stock_code}）{period} 主要财务指标见上表："
        f"营业收入 {metrics['revenue']:.1f} 亿元、归母净利润 {metrics['net_profit_attr']:.1f} 亿元、"
        f"资产总计 {metrics['total_assets']:.1f} 亿元、负债合计 {metrics['total_liabilities']:.1f} 亿元。",
        f"按上述科目计算：资产负债率 {metrics['debt_ratio']:.1f}%、毛利率 {metrics['gross_margin']:.1f}%、"
        f"净资产收益率 {metrics['roe']:.1f}%（单期未年化）；经营活动产生的现金流量净额 "
        f"{metrics['operating_cash_flow']:.1f} 亿元。",
    ]
    risk_note = "风险提示：本文件为解析测试样例，不构成任何投资建议；投资有风险，决策需谨慎。"
    return {"paragraphs": paragraphs, "risk_note": risk_note}


# ---------------------------------------------------------------------------
# 样例文档渲染器（只服务 parser / chunker / ingest 的回归测试；数据来自 fixture）
# ---------------------------------------------------------------------------
def write_financial_xlsx(company: Company, period: str, metrics: dict[str, float], path: Path) -> None:
    """生成样例 xlsx：合并单元格 + 多级表头 + 页眉/页码噪声 + 正文段落。

    为什么故意做得“不规整”：S1 的 `rag/parser.py` 必须能处理合并单元格 / 多级表头 / 页眉页码噪声
    （S1-rag.md §4.4 离线步骤 1–2、红线 3），这些样例就是它的回归输入；数值由 `sample_metrics()` 从 fixture 取。
    """
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font

    wb = Workbook()
    ws = wb.active
    ws.title = "主要财务指标"
    # 页眉噪声：居中写一行“示例数据 · 仅供演示”，parser 需能去掉
    ws.oddHeader.center.text = "示例数据 · 仅供演示"

    # 标题行：A1:F1 横向合并（parser 不能把合并标题当表头）
    ws["A1"] = f"{company.stock_name}（{company.stock_code}）{period} 主要财务指标（测试样例）"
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

    # 噪声行（parser 需要去掉页码 / 页眉类噪声）：单独占一行 + 留一空行
    ws.cell(row=row, column=1, value="第 1 页 共 1 页")
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=6)
    row += 2

    # 正文段落：标题 + 2 段经营讨论（用合并单元格包裹长文本，模拟真实财报版式）
    narrative = _narrative(company, period, metrics)
    ws.cell(row=row, column=1, value="经营情况讨论与分析").font = Font(bold=True)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=6)
    row += 1
    for para in narrative["paragraphs"]:
        cell = ws.cell(row=row, column=1, value=para)
        # wrap_text：长段落在单元格内换行，也测试 parser 对多行文本的处理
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
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont

    if not _pdf_font_ready:
        pdfmetrics.registerFont(UnicodeCIDFont(_PDF_FONT))
        _pdf_font_ready = True
    return _PDF_FONT


def write_financial_pdf(company: Company, period: str, metrics: dict[str, float], path: Path) -> None:
    """生成样例 pdf：标题 + 指标表 + 经营讨论/风险提示 + 页眉/页码噪声（数据来自 fixture）。"""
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
        """页眉 + 页码（噪声）：刻意画在每页，parser 需能把它们过滤掉（S1-rag.md §4.4 离线步骤 2）。"""
        canvas.saveState()  # type: ignore[attr-defined]
        canvas.setFont(font, 9)  # type: ignore[attr-defined]
        canvas.drawString(20 * mm, A4[1] - 12 * mm, "示例数据 · 仅供演示")  # type: ignore[attr-defined]
        canvas.drawRightString(A4[0] - 20 * mm, 12 * mm, f"第 {doc.page} 页")  # type: ignore[attr-defined]
        canvas.restoreState()  # type: ignore[attr-defined]

    # story = reportlab 的“流式版面元素列表”：标题 → 指标表 → 经营讨论 → 风险提示 → 免责声明
    story: list[object] = [
        Paragraph(f"{company.stock_name}（{company.stock_code}）{period} 主要财务指标与经营情况摘要", title_style),
        Spacer(1, 4 * mm),
        Paragraph("数据说明：本文件为解析测试样例（数值取自录制 fixture 集），不构成任何投资建议。", body_style),
        Paragraph("一、主要财务指标", h2_style),
    ]

    # 指标表：表头 1 行 + 10 个指标行；数值统一保留 1 位小数
    rows: list[list[str]] = [["指标名称", "指标代码", "单位", "报告期", "数值"]]
    for key, name, unit in METRIC_DEFS:
        rows.append([name, key, unit, period, f"{metrics[key]:.1f}"])
    # colWidths 合计 152mm ≈ A4 去掉左右 20mm 边距后的可用宽度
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

    # 正文段落：与 xlsx 共用 `_narrative`（两种格式内容一致，便于 parser 结果比对）
    narrative = _narrative(company, period, metrics)
    story.append(Paragraph("二、经营情况讨论与分析", h2_style))
    for para in narrative["paragraphs"]:
        story.append(Paragraph(str(para), body_style))
    story.append(Paragraph("三、风险提示", h2_style))
    story.append(Paragraph(str(narrative["risk_note"]), body_style))
    story.append(Spacer(1, 4 * mm))
    story.append(Paragraph(DISCLAIMER, body_style))

    # 页面尺寸/边距：A4 + 四边 20mm；title/author 写入 PDF 元数据
    doc = SimpleDocTemplate(
        str(path),
        pagesize=A4,
        leftMargin=20 * mm,
        rightMargin=20 * mm,
        topMargin=20 * mm,
        bottomMargin=20 * mm,
        title=f"{company.stock_name} {period} 主要财务指标（测试样例）",
        author="stock-agent-demo seed_data.py",
    )
    # 首页/后续页都用同一个页眉页脚回调（多页时页码会自动递增）
    doc.build(story, onFirstPage=_on_page, onLaterPages=_on_page)


# ---------------------------------------------------------------------------
# fixture → fixture.sqlite（T1-10 主路径）
# ---------------------------------------------------------------------------
def _fixture_codes(fixture_dir: Path) -> list[str]:
    """fixture 集里的股票代码（读 `stocks.json`，保持录制顺序）。"""
    path = fixture_dir / "stocks.json"
    if not path.is_file():
        raise FileNotFoundError(f"fixture 集缺少 stocks.json：{path}")
    return [str(row["stock_code"]) for row in json.loads(path.read_text(encoding="utf-8"))]


def _ingest_fixture_docs(
    db: Path,
    fixture_dir: Path,
    *,
    vector_store: Any = None,
    embedding_client: Any = None,
) -> dict[str, int]:
    """把 fixture 里的年报摘录 `.md` 与投毒文档走 `rag.ingest` 入库（source=fixture、公共文档）。"""
    from app.market_data.models import FilingMeta
    from app.rag.ingest import ingest_file
    from app.scripts.sync_market_data import report_period_from_filing

    documents = 0
    chunks = 0
    for filings_file in sorted((fixture_dir / "filings").glob("*.json")):
        for row in json.loads(filings_file.read_text(encoding="utf-8")):
            meta = FilingMeta.model_validate(row)
            if meta.kind != "FY":
                continue
            excerpt = fixture_dir / "filings_excerpts" / f"{meta.stock_code}_{meta.announcement_id}.md"
            if not excerpt.is_file():
                continue
            period = report_period_from_filing(meta)
            if not period:
                continue
            result = ingest_file(
                excerpt,
                meta.stock_code,
                period,
                db_path=db,
                vector_store=vector_store,
                embedding_client=embedding_client,
                source="fixture",
                source_url=meta.url,
                published_at=meta.published_at,
                owner_user_id=None,          # fixture 文档是公共文档
                doc_key=meta.announcement_id or excerpt.name,
            )
            if result.status == "success":
                documents += 1
                chunks += result.chunks
    # 投毒文档：只进测试库（T1-12 扫描用例），不进真实语料
    poison = fixture_dir / "poison" / "poison_injection.md"
    if poison.is_file():
        result = ingest_file(
            poison,
            "600519",
            "2026Q3",
            db_path=db,
            vector_store=vector_store,
            embedding_client=embedding_client,
            source="fixture",
            doc_key="poison_injection",
        )
        if result.status == "success":
            documents += 1
            chunks += result.chunks
    return {"documents": documents, "chunks": chunks}


def build_fixture_db(
    db_path: Path | str | None = None,
    fixture_dir: Path | str | None = None,
    *,
    ingest_docs: bool = True,
    vector_store: Any = None,
    embedding_client: Any = None,
) -> dict[str, int]:
    """读 fixture 集构建 `fixture.sqlite`（契约 §5.3）；幂等：重复执行行数不变。

    - `stocks` / `financial_metrics`（原始科目 + `derive_metrics` 单期派生）/ `news_items`（含 `suspicious` 扫描）；
    - `ingest_docs=True` 时再把年报摘录 `.md` 与投毒文档入库（documents / rag_documents / Qdrant）；
    - 向量与 embedding 客户端可注入（测试用临时 Qdrant + 本地 embedding）；缺省按 `.env`（local 模式）。
    """
    fixture_path = Path(fixture_dir) if fixture_dir else DEFAULT_FIXTURE_DIR
    db = Path(db_path) if db_path else DEFAULT_DB_PATH
    provider = _fixture_provider(fixture_path)
    sqlite_db.init_schema(db)
    now = _now_iso()
    codes = _fixture_codes(fixture_path)
    summary = {"stocks": 0, "financial_metrics": 0, "news_items": 0, "documents": 0, "chunks": 0}

    conn = sqlite_db.connect_write(db)
    try:
        for stock in provider.list_stocks(codes):
            conn.execute(
                _SQL_INSERT_STOCK,
                (
                    stock.stock_code, stock.stock_name, json.dumps(stock.aliases, ensure_ascii=False),
                    stock.industry, stock.exchange, stock.list_date, now,
                ),
            )
            summary["stocks"] += 1
            items = provider.fetch_statements(stock.stock_code, 8)
            derived: list[Any] = []
            for period in sorted({item.report_period for item in items}):
                derived.extend(
                    derive_metrics(stock.stock_code, period, [i for i in items if i.report_period == period])
                )
            conn.executemany(
                _SQL_INSERT_METRIC,
                [
                    (
                        item.stock_code, stock.stock_name, item.report_period, item.metric_key, item.metric_name,
                        item.value, item.unit,
                        "calculated" if item.raw_key.startswith("derived:") else "akshare", now,
                    )
                    for item in [*items, *derived]
                ],
            )
            summary["financial_metrics"] += len(items) + len(derived)
            for news in provider.fetch_news(stock.stock_code, 20):
                conn.execute(
                    _SQL_INSERT_NEWS,
                    (
                        stock.stock_code, news.title, news.summary, news.url, news.source, news.published_at,
                        now, news.content_hash,
                        1 if scan_text(f"{news.title}\n{news.summary}") else 0,
                    ),
                )
                summary["news_items"] += 1
        conn.commit()
    finally:
        conn.close()

    if ingest_docs:
        summary.update(
            _ingest_fixture_docs(db, fixture_path, vector_store=vector_store, embedding_client=embedding_client)
        )
    return summary


def main(argv: list[str] | None = None) -> int:
    """CLI：`python -m app.scripts.seed_data [--db data/fixture.sqlite] [--fixture-dir tests/fixtures] [--no-docs]`。"""
    parser = argparse.ArgumentParser(description="由 fixture 集构建测试库（不再生成虚构数据）")
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH), help="输出 SQLite 路径（默认 data/fixture.sqlite）")
    parser.add_argument("--fixture-dir", default=str(DEFAULT_FIXTURE_DIR), help="fixture 集目录（默认 tests/fixtures）")
    parser.add_argument("--no-docs", action="store_true", help="只建结构化表，不把年报摘录 / 投毒文档入库")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    summary = build_fixture_db(args.db, args.fixture_dir, ingest_docs=not args.no_docs)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
