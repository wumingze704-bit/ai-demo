"""T1-04 验证：xlsx/pdf 解析、非标表格 XML 化（红线 3）、页眉页脚/页码去噪。

对应 DoD（TASKS.md T1-04）：对 `data/seed` 样例产出含 XML 表格的文本；无页码等噪声。
契约：S1-rag.md §4.4 离线步骤 1–2、contracts.md 红线 3。
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from app.rag.parser import (
    build_financial_table_xml,
    is_noise_line,
    normalize_text,
    parse_file,
    parse_pdf,
    parse_xlsx,
)
from app.scripts import seed_data


def _make_xlsx(tmp_path: Path) -> Path:
    """生成 300750 2026Q3 样例 xlsx（含合并单元格/多级表头/页码噪声；数值取自 fixture 集）。"""
    path = tmp_path / "300750_2026Q3_report.xlsx"
    seed_data.write_financial_xlsx(
        seed_data.sample_company("300750"), "2026Q3", seed_data.sample_metrics("300750", "2026Q3"), path
    )
    return path


def _make_pdf(tmp_path: Path) -> Path:
    """生成 300750 2026Q3 样例 pdf（含页眉/页码噪声 + 跨行折行段落；数值取自 fixture 集）。"""
    path = tmp_path / "300750_2026Q3_report.pdf"
    seed_data.write_financial_pdf(
        seed_data.sample_company("300750"), "2026Q3", seed_data.sample_metrics("300750", "2026Q3"), path
    )
    return path


def test_normalize_keeps_chinese_punctuation_but_normalizes_fullwidth_alnum() -> None:
    """统一全半角：全角数字/字母/% 转半角；中文标点（，；：（））保持原样（引用片段可读）。"""
    assert normalize_text("２０２６Ｑ３　营业收入") == "2026Q3 营业收入"
    assert normalize_text("资产负债率 ８５．０％") == "资产负债率 85.0%"
    assert normalize_text("示例数据，mock（测试）；正常。") == "示例数据，mock（测试）；正常。"


def test_noise_line_patterns() -> None:
    """S1-rag.md §4.4 离线步骤 2：页眉页脚 / 页码 / 公章水印类噪声必须被识别；正文长句不能误判。"""
    for noise in ("第 1 页", "第 1 页 共 1 页", "共 3 页", "Page 2 of 5", "示例数据 · 仅供演示", "公章：财务专用章", "水印（内部）"):
        assert is_noise_line(noise), noise
    # 正文句子（含“第 1 页”但更长）不应被当作噪声
    assert not is_noise_line("报告期内公司营业收入同比增长，详见第 1 页说明。")


def test_build_financial_table_xml_structure_and_escaping() -> None:
    """红线 3：XML 结构为 <financial_table><row><metric><value><period>，并对特殊字符转义。"""
    xml_text = build_financial_table_xml([("营业收入 & 其他", "1297.5", "2026Q3")])
    assert xml_text.startswith("<financial_table>") and xml_text.endswith("</financial_table>")
    root = ET.fromstring(xml_text)  # 必须能被解析为合法 XML
    row = root.find("row")
    assert row is not None
    assert row.findtext("metric") == "营业收入 & 其他"
    assert row.findtext("value") == "1297.5"
    assert row.findtext("period") == "2026Q3"


def test_parse_xlsx_produces_xml_table_and_drops_noise(tmp_path: Path) -> None:
    """xlsx：合并单元格/多级表头被正确识别为 1 张整表 XML（10 行）；页码/页眉噪声被去掉。"""
    doc = parse_xlsx(_make_xlsx(tmp_path))
    assert doc.file_type == "xlsx"
    assert doc.title is not None and "宁德时代" in doc.title and "300750" in doc.title

    # 红线 3：整张表整体一个 table block（不拆行），XML 可解析、10 个指标行
    assert len(doc.tables) == 1
    table_xml = doc.tables[0].text
    root = ET.fromstring(table_xml)
    rows = root.findall("row")
    assert len(rows) == 10
    pairs = {(r.findtext("metric"), r.findtext("value"), r.findtext("period")) for r in rows}
    expected = seed_data.sample_metrics("300750", "2026Q3")
    assert ("营业收入", f"{expected['revenue']:.1f}", "2026Q3") in pairs
    assert ("资产负债率", f"{expected['debt_ratio']:.1f}", "2026Q3") in pairs

    # 去噪：页码行 / 页眉噪声 / 空值字符串都不应出现在解析文本里
    assert "第 1 页" not in doc.text
    assert "仅供演示" not in doc.text
    assert "None" not in doc.text

    # 章节/段落：经营情况讨论与分析 + 风险提示段落带 section 归属，内容完整
    sections = {b.section for b in doc.blocks if b.kind == "paragraph"}
    assert "经营情况讨论与分析" in sections
    assert "风险提示" in sections
    narrative = " ".join(b.text for b in doc.blocks if b.kind == "paragraph" and b.section == "经营情况讨论与分析")
    assert f"{expected['debt_ratio']:.1f}%" in narrative


def test_parse_pdf_produces_xml_table_and_merges_wrapped_lines(tmp_path: Path) -> None:
    """pdf：表格 → XML（与 xlsx 同结构）；折行段落合并为整句；页眉/页码噪声被去掉。"""
    doc = parse_pdf(_make_pdf(tmp_path))
    assert doc.file_type == "pdf"
    assert doc.title is not None and "宁德时代" in doc.title

    assert len(doc.tables) == 1
    root = ET.fromstring(doc.tables[0].text)
    rows = root.findall("row")
    assert len(rows) == 10
    pairs = {(r.findtext("metric"), r.findtext("value")) for r in rows}
    expected = seed_data.sample_metrics("300750", "2026Q3")
    assert ("营业收入", f"{expected['revenue']:.1f}") in pairs
    assert ("资产负债率", f"{expected['debt_ratio']:.1f}") in pairs  # 与 xlsx 同口径
    # 页码来源：PDF 表格 block 带真实页码
    assert doc.tables[0].page == 1

    # 折行合并：长段落在 PDF 里被折成多行，解析后应还原为同一段（关键短语不被拆断）
    narrative = " ".join(b.text for b in doc.blocks if b.kind == "paragraph")
    assert "主要财务指标见上表" in narrative
    assert f"资产负债率 {expected['debt_ratio']:.1f}%" in narrative

    # 去噪：页眉“示例数据 仅供演示（mock）”与页脚“第 1 页”都不在文本中
    assert "第 1 页" not in doc.text
    assert "仅供演示" not in doc.text
    # 章节标题带顺序编号（一、二、三、）
    headings = [b.text for b in doc.blocks if b.kind == "heading"]
    assert "一、主要财务指标" in headings
    assert "三、风险提示" in headings


def test_parse_file_dispatch(tmp_path: Path) -> None:
    """parse_file 按扩展名分派；未知类型抛 ValueError（上传白名单在 S3 路由把关）。"""
    xlsx = _make_xlsx(tmp_path)
    pdf = _make_pdf(tmp_path)
    assert parse_file(xlsx).file_type == "xlsx"
    assert parse_file(pdf).file_type == "pdf"
    txt = tmp_path / "a.txt"
    txt.write_text("hello", encoding="utf-8")
    with pytest.raises(ValueError):
        parse_file(txt)
