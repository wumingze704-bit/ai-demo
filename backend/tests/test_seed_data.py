"""T1-10 验证：`seed_data.build_fixture_db` —— 由 fixture 集构建 `fixture.sqlite`（不再有虚构数据）。

对应契约：`S1-rag.md §3.3`（seed_data 改为 fixture 构建器、删虚构数字与 `sentiment_mock.json`）、
`contracts.md §5.3`（fixture 集）、红线 4（单期派生指标由代码算）、红线 12（投毒文档标 suspicious）。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.db import sqlite_db
from app.db.vector_store import VectorStore
from app.rag.embedding import EmbeddingClient
from app.scripts import seed_data

DIM = 32


def _read_values(db_path: Path) -> dict[tuple[str, str], dict[str, float]]:
    """读取 financial_metrics，按 (股票代码, 报告期) 聚合为 `{metric_key: value}` 便于自洽断言。"""
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute("SELECT stock_code, report_period, metric_key, value FROM financial_metrics").fetchall()
    finally:
        conn.close()
    values: dict[tuple[str, str], dict[str, float]] = {}
    for stock_code, period, key, value in rows:
        values.setdefault((stock_code, period), {})[key] = float(value)
    return values


def test_build_fixture_db_is_idempotent(tmp_path: Path) -> None:
    """重复构建：不报错、行数不翻倍（fixture 集 4 只股票 + 各自学期）。"""
    db_path = tmp_path / "fixture.sqlite"
    first = seed_data.build_fixture_db(db_path, ingest_docs=False)
    second = seed_data.build_fixture_db(db_path, ingest_docs=False)

    assert first["stocks"] == second["stocks"] == 4
    assert first["financial_metrics"] == second["financial_metrics"] > 0
    assert first["news_items"] == second["news_items"] > 0

    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM stocks").fetchone()[0] == 4
        assert conn.execute("SELECT COUNT(*) FROM financial_metrics").fetchone()[0] == first["financial_metrics"]
        # 新闻按 content_hash 去重（重复构建不新增行）
        assert conn.execute("SELECT COUNT(*) FROM news_items").fetchone()[0] == first["news_items"]
        # 全部 17 张契约表都在（schema.sql 一次建齐）
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert set(sqlite_db.REQUIRED_TABLES) <= tables
    finally:
        conn.close()


def test_metrics_cover_four_stocks_and_are_self_consistent(tmp_path: Path) -> None:
    """4 只股票都有原始科目 + 单期派生指标；派生值与原始科目自洽（红线 4）。"""
    db_path = tmp_path / "fixture.sqlite"
    seed_data.build_fixture_db(db_path, ingest_docs=False)
    values = _read_values(db_path)

    codes = {code for code, _period in values}
    assert codes == {"600519", "300750", "601398", "600606"}

    checked = 0
    for (code, period), metrics in values.items():
        assets = metrics.get("total_assets")
        liabilities = metrics.get("total_liabilities")
        if assets and liabilities is not None and metrics.get("debt_ratio") is not None:
            assert metrics["debt_ratio"] == pytest.approx(liabilities / assets * 100, abs=0.02), (code, period)
            checked += 1
        income, cost = metrics.get("operate_income"), metrics.get("operate_cost")
        if income and cost is not None and metrics.get("gross_margin") is not None:
            assert metrics["gross_margin"] == pytest.approx((income - cost) / income * 100, abs=0.02), (code, period)
        profit, equity = metrics.get("parent_netprofit"), metrics.get("total_parent_equity")
        if profit is not None and equity and metrics.get("roe") is not None:
            assert metrics["roe"] == pytest.approx(profit / equity * 100, abs=0.02), (code, period)
    assert checked > 0

    # 行业常识：银行（工行）与地产（绿地）的资产负债率都 > 80%（S6 风控阈值的真实素材）
    latest_bank = max(period for code, period in values if code == "601398")
    assert values[("601398", latest_bank)]["debt_ratio"] > 80
    latest_estate = max(period for code, period in values if code == "600606")
    assert values[("600606", latest_estate)]["debt_ratio"] > 80


def test_build_fixture_db_ingests_excerpts_and_marks_poison(tmp_path: Path) -> None:
    """`ingest_docs=True`：年报摘录 + 投毒文档入库；投毒文档的 chunk 必须被标 `suspicious`（红线 12）。"""
    db_path = tmp_path / "fixture.sqlite"
    store = VectorStore(mode="local", path=tmp_path / "qdrant", dim=DIM)
    embedder = EmbeddingClient(dim=DIM)  # 无 API → 本地哈希兜底
    try:
        summary = seed_data.build_fixture_db(
            db_path, ingest_docs=True, vector_store=store, embedding_client=embedder
        )
    finally:
        store.close()
    assert summary["documents"] >= 1 and summary["chunks"] > 0

    conn = sqlite_db.connect_readonly(db_path)
    try:
        sources = {row[0] for row in conn.execute("SELECT DISTINCT source FROM documents")}
        assert sources == {"fixture"}
        # 投毒文档的 chunk 被标 suspicious
        poison_docs = [
            row[0]
            for row in conn.execute("SELECT doc_id FROM documents WHERE file_name = ?", ("poison_injection.md",))
        ]
        assert poison_docs
        flagged = conn.execute(
            "SELECT COUNT(*) FROM rag_documents WHERE doc_id = ? AND suspicious = 1", (poison_docs[0],)
        ).fetchone()[0]
        total_poison = conn.execute(
            "SELECT COUNT(*) FROM rag_documents WHERE doc_id = ?", (poison_docs[0],)
        ).fetchone()[0]
        assert flagged >= 1 and flagged == total_poison
        # 公共文档：owner_user_id 为空（同步脚本 / fixture 入库的都是公共文档）
        owners = {row[0] for row in conn.execute("SELECT DISTINCT owner_user_id FROM documents")}
        assert owners == {None}
    finally:
        conn.close()


def test_sample_metrics_come_from_fixture_not_hardcoded() -> None:
    """样例指标由 fixture 换算（金额→亿元、比率与 `derive_metrics` 同口径），并拒绝不存在的报告期。"""
    metrics = seed_data.sample_metrics("600519", "2026Q3")
    assert set(metrics) == {key for key, _name, _unit in seed_data.METRIC_DEFS}
    # 资产负债率 = 负债合计 / 资产总计 同口径（用样例值再算一次，容差 0.3 来自亿元四舍五入）
    assert metrics["debt_ratio"] == pytest.approx(
        metrics["total_liabilities"] / metrics["total_assets"] * 100, abs=0.3
    )
    with pytest.raises(KeyError):
        seed_data.sample_metrics("600519", "1999Q1")
