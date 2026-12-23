"""T1-01 验证：14 表 schema、只读连接拒绝写、参数化查询 + 正则校验、联合索引生效。

对应 DoD（TASKS.md T1-01）：建表成功；只读连接拒绝写；非法股票代码被正则拒绝；`EXPLAIN QUERY PLAN` 走索引。
契约：contracts.md §5.1、contracts.md 红线 2、S2-infra.md §4.9。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.db import sqlite_db as db
from app.scripts import seed_data


def test_init_schema_creates_all_17_tables(tmp_path: Path) -> None:
    """schema.sql 建齐 contracts.md §5.1 的 17 张表；重复执行幂等（IF NOT EXISTS）。"""
    db_path = tmp_path / "t.sqlite"
    db.init_schema(db_path)
    db.init_schema(db_path)  # 幂等：再执行一次不应报错

    conn = db.connect_readonly(db_path)
    try:
        assert db.missing_tables(conn) == []
        assert db.table_names(conn) == set(db.REQUIRED_TABLES)
        assert len(db.REQUIRED_TABLES) == 17
    finally:
        conn.close()


def test_readonly_connection_rejects_write(tmp_path: Path) -> None:
    """红线 2：mode=ro + query_only=ON 的只读连接必须拒绝任何写语句。"""
    db_path = tmp_path / "t.sqlite"
    db.init_schema(db_path)
    conn = db.connect_readonly(db_path)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute(
                "INSERT INTO feedback (trace_id, user_id, rating, created_at) VALUES (?, ?, ?, ?)",
                ("t1", "u1", "up", "2026-12-19T00:00:00+00:00"),
            )
    finally:
        conn.close()


def test_connect_readonly_missing_file_raises(tmp_path: Path) -> None:
    """只读连接找不到文件时抛 SqliteDbError（不自动建空库——避免副作用）。"""
    with pytest.raises(db.SqliteDbError):
        db.connect_readonly(tmp_path / "not-exist.sqlite")


def test_query_financial_db_parameterized_and_validates(tmp_path: Path) -> None:
    """query_financial_db：参数化返回指标；非法股票代码 / 报告期 / 指标键被正则拒绝（4001 语义）。"""
    db_path = tmp_path / "t.sqlite"
    db.init_schema(db_path)
    conn = db.connect_write(db_path)
    try:
        conn.executemany(
            "INSERT INTO financial_metrics (stock_code, stock_name, report_period, metric_key,"
            " metric_name, value, unit, source_doc_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("600519", "贵州茅台", "2026Q3", "revenue", "营业收入", 1297.5, "亿元", "doc_x"),
                ("600519", "贵州茅台", "2026Q3", "debt_ratio", "资产负债率", 23.0, "%", "doc_x"),
                ("600519", "贵州茅台", "2026Q2", "revenue", "营业收入", 834.6, "亿元", "doc_x"),
                ("300750", "宁德时代", "2026Q3", "debt_ratio", "资产负债率", 85.0, "%", "doc_y"),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    # 代码 + 报告期 + 指标键（预编译占位，返回顺序按 report_period, id）
    rows = db.query_financial_db("600519", "2026Q3", ["debt_ratio", "revenue"], db_path=db_path)
    assert [(r.metric_key, r.value) for r in rows] == [("revenue", 1297.5), ("debt_ratio", 23.0)]
    # 缺省 report_period：返回全部报告期（2 行 revenue）；缺省 metrics：返回全部指标
    assert len(db.query_financial_db("600519", None, ["revenue"], db_path=db_path)) == 2
    assert len(db.query_financial_db("600519", "2026Q3", db_path=db_path)) == 2
    assert db.list_report_periods("600519", db_path=db_path) == ["2026Q2", "2026Q3"]

    # 红线 2：正则 / 白名单拒绝非法入参（含注入尝试）——不能进入 SQL 执行
    for bad_code in ("12345X", "600519abc", "600519' OR '1'='1", "600519; DROP TABLE financial_metrics"):
        with pytest.raises(db.InvalidQueryParam):
            db.query_financial_db(bad_code, "2026Q3", db_path=db_path)
    with pytest.raises(db.InvalidQueryParam):
        db.query_financial_db("600519", "2026Q3' --", db_path=db_path)
    with pytest.raises(db.InvalidQueryParam):
        db.query_financial_db("600519", "2026Q3", ["revenue; DROP TABLE x"], db_path=db_path)


def test_joint_index_is_used(tmp_path: Path) -> None:
    """S2-infra.md §4.9：按 (stock_code, report_period) 查询必须走联合索引（EXPLAIN QUERY PLAN 断言）。"""
    db_path = tmp_path / "t.sqlite"
    db.init_schema(db_path)
    conn = db.connect_readonly(db_path)
    try:
        plan = db.financial_metrics_plan(conn)
    finally:
        conn.close()
    detail = " | ".join(plan)
    assert "USING INDEX" in detail, detail
    # 走 (stock_code, report_period) 前缀的索引即可：联合索引或 S1 新增的唯一索引（同前缀 + metric_key）
    assert ("idx_financial_metrics_stock_period" in detail) or ("idx_financial_metrics_unique" in detail), detail
    # 不允许退化成全表扫描（SCAN financial_metrics）
    assert not any(line.startswith("SCAN financial_metrics") for line in plan), plan


def test_seed_data_works_with_full_schema_and_queryable(tmp_path: Path) -> None:
    """S0 seed_data 优先执行 S1 的 14 表 schema.sql，重建后数据可被 query_financial_db 只读查询。

    同时验证 g01 / g12 两个 golden 场景所需数值：茅台 2026Q3 营业收入 1297.5；宁德时代 2026Q3 资产负债率 85.0。
    """
    # generate_all 会写入 tmp_path/seed.sqlite（执行 schema.sql）+ 8 个样例文件
    result = seed_data.generate_all(tmp_path)
    assert result["financial_metrics"] == 40
    db_path = tmp_path / "seed.sqlite"

    conn = db.connect_readonly(db_path)
    try:
        # 14 表齐全（seed 不再走 3 表 fallback）
        assert db.missing_tables(conn) == []
        assert conn.execute("SELECT COUNT(*) FROM financial_metrics").fetchone()[0] == 40
    finally:
        conn.close()

    maotai = db.query_financial_db("600519", "2026Q3", ["revenue"], db_path=db_path)
    assert maotai[0].value == pytest.approx(1297.5)
    catl = db.query_financial_db("300750", "2026Q3", ["debt_ratio"], db_path=db_path)
    assert catl[0].value == pytest.approx(85.0)
