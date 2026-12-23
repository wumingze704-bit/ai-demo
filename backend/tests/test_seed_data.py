"""T0-07 验证：seed_data.generate_all 产出、可重复执行、指标内部自洽。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from app.scripts import seed_data


def _read_values(db_path: Path) -> dict[tuple[str, str], dict[str, float]]:
    """读取 financial_metrics，按 (股票代码, 报告期) 聚合成 `{metric_key: value}`，便于做自洽断言。"""
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT stock_code, report_period, metric_key, value FROM financial_metrics"
        ).fetchall()
    finally:
        conn.close()
    values: dict[tuple[str, str], dict[str, float]] = {}
    for stock_code, period, key, value in rows:
        values.setdefault((stock_code, period), {})[key] = value
    return values


def test_generate_all_is_idempotent(tmp_path: Path) -> None:
    """T0-07 DoD：重复执行不报错、不产生重复行；产出 8 样例文件 + 40 指标 + 8 documents + 两场景舆情。"""
    # 连续执行两次：验证幂等（每次都重建 sqlite，行数不应翻倍）
    first = seed_data.generate_all(tmp_path)
    second = seed_data.generate_all(tmp_path)

    assert first["documents"] == second["documents"] == 8
    assert first["financial_metrics"] == second["financial_metrics"] == 40

    db_path = tmp_path / "seed.sqlite"
    assert db_path.exists()
    conn = sqlite3.connect(db_path)
    try:
        # 2 公司 × 2 期 × 10 指标 = 40；4 组合 × 2 格式 = 8 documents
        assert conn.execute("SELECT COUNT(*) FROM financial_metrics").fetchone()[0] == 40
        assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 8
        # rag_documents 由 S1 ingest 填充：S0 只建空表
        assert conn.execute("SELECT COUNT(*) FROM rag_documents").fetchone()[0] == 0
    finally:
        conn.close()

    # 样例文件：8 个（4 组合 × xlsx/pdf）
    seed_files = sorted(p.name for p in (tmp_path / "seed").iterdir())
    assert len(seed_files) == 8
    assert "600519_2026Q3_report.xlsx" in seed_files
    assert "600519_2026Q3_report.pdf" in seed_files
    assert "300750_2026Q3_report.xlsx" in seed_files
    assert "300750_2026Q3_report.pdf" in seed_files

    # 舆情 mock：normal / high_risk 两场景 × 2 家公司；每条目必须带 source，degraded=False
    sentiment_path = tmp_path / "sentiment_mock.json"
    sentiment = json.loads(sentiment_path.read_text(encoding="utf-8"))
    assert set(sentiment["scenarios"]) == {"normal", "high_risk"}
    for scenario in ("normal", "high_risk"):
        assert set(sentiment["scenarios"][scenario]) == {"600519", "300750"}
        for entry in sentiment["scenarios"][scenario].values():
            assert entry["items"]
            assert entry["sources"]
            assert entry["degraded"] is False
    # 高风险样例：300750 必须带 high_debt 标记（risk_check → HITL 的判定依据）
    assert "high_debt" in sentiment["scenarios"]["high_risk"]["300750"]["risk_flags"]


def test_metrics_cover_two_companies_two_periods_and_are_consistent(tmp_path: Path) -> None:
    """数据覆盖 2 公司 × 2 期 × 10 指标；debt_ratio / roe 与基础指标自洽（±0.1 = 1 位小数四舍五入容差）。"""
    seed_data.generate_all(tmp_path)
    values = _read_values(tmp_path / "seed.sqlite")

    expected_keys = {(c.stock_code, p) for c in seed_data.COMPANIES for p in seed_data.PERIODS}
    assert set(values) == expected_keys

    for (stock_code, period), metrics in values.items():
        assert len(metrics) == 10, (stock_code, period)
        # 资产负债率 = 负债合计 / 资产总计 * 100（L3 数值一致性校验的基础）
        assert metrics["debt_ratio"] == pytest.approx(
            metrics["total_liabilities"] / metrics["total_assets"] * 100, abs=0.1
        ), (stock_code, period)
        # ROE = 归母净利润 / 期末净资产（资产 - 负债）* 100
        equity = metrics["total_assets"] - metrics["total_liabilities"]
        assert metrics["roe"] == pytest.approx(
            metrics["net_profit_attr"] / equity * 100, abs=0.1
        ), (stock_code, period)

    # 高风险样例：宁德时代 2026Q3 资产负债率 85.0%（供 g12 HITL interrupt 演示；> 80% 安全阈值）
    assert values[("300750", "2026Q3")]["debt_ratio"] == 85.0
    assert values[("300750", "2026Q3")]["total_liabilities"] == 8500.0
    assert values[("300750", "2026Q3")]["total_assets"] == 10000.0
