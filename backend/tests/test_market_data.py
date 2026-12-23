"""T1-09 验证：`market_data/` 适配层（协议、归一、出站闸门、fixture 回放、健康检查、同步脚本）。

对应契约：`S1-rag.md §3.2`（四个 Protocol / 字段归一 / 出站保护 / health）、`contracts.md §5.3`（fixture 集）、
`红线 13`（出站限流超时重试熔断、测试不联网）。所有用例**只用本地 fixture 集，不发任何外网请求**。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from app.config import BACKEND_DIR, Settings
from app.db import sqlite_db
from app.market_data.factory import build_providers, market_data_health
from app.market_data.fixture_provider import FixtureProvider
from app.market_data.models import FilingMeta, NewsItem, Quote, RawStatementItem, StockInfo
from app.market_data.normalize import (
    derive_metrics,
    filing_kind,
    normalize_report_period,
    period_sort_key,
)
from app.market_data.protocols import FilingProvider, FinancialProvider, NewsProvider, QuoteProvider
from app.market_data.throttle import (
    CircuitOpenError,
    SourceGuard,
    SourceUnavailableError,
    run_with_timeout,
)
from app.rag.sections import filter_report_blocks, is_target_section
from app.rag.scan import scan_text

FIXTURE_DIR = BACKEND_DIR / "tests" / "fixtures"
FIXTURE_CODES = ("600519", "300750", "601398", "600606")


def _settings(**overrides: object) -> Settings:
    """构造 fixture 模式的 Settings（不读本机 .env 的密钥；只用本地录制数据）。"""
    values: dict[str, object] = {
        "market_data_provider": "fixture",
        "fixture_dir": str(FIXTURE_DIR),
        "sqlite_path": "./data/app.sqlite",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


# ---------------------------------------------------------------------------
# 字段归一（S1-rag.md §3.2）
# ---------------------------------------------------------------------------
def test_normalize_report_period_covers_external_formats() -> None:
    """外部常见格式统一成 2026Q3 / 2026H1 / 2026FY；认不出的返回 None（不编造报告期）。"""
    assert normalize_report_period("20260930") == "2026Q3"
    assert normalize_report_period("2026-06-30") == "2026H1"
    assert normalize_report_period("2026年三季度") == "2026Q3"
    assert normalize_report_period("2026年度") == "2026FY"
    assert normalize_report_period("2026H1") == "2026H1"
    assert normalize_report_period("总资产") is None


def test_period_sort_key_orders_fy_after_q3() -> None:
    """`2026FY` 比 `2026Q3` 新（字典序相反）——取最近 N 期必须用 (年, 月) 排序键。"""
    periods = ["2026Q3", "2026FY", "2025FY", "2026H1"]
    assert sorted(periods, key=period_sort_key, reverse=True) == ["2026FY", "2026Q3", "2026H1", "2025FY"]


def test_derive_metrics_compute_from_raw_items() -> None:
    """红线 4：单期派生指标由代码算（资产负债率 / 毛利率 / ROE），缺科目就跳过不编数。"""
    items = [
        RawStatementItem(stock_code="600519", report_period="2026Q3", metric_key="total_assets",
                         metric_name="资产总计", value=1000.0),
        RawStatementItem(stock_code="600519", report_period="2026Q3", metric_key="total_liabilities",
                         metric_name="负债合计", value=250.0),
        RawStatementItem(stock_code="600519", report_period="2026Q3", metric_key="operate_income",
                         metric_name="营业收入", value=800.0),
        RawStatementItem(stock_code="600519", report_period="2026Q3", metric_key="operate_cost",
                         metric_name="营业成本", value=200.0),
        RawStatementItem(stock_code="600519", report_period="2026Q3", metric_key="parent_netprofit",
                         metric_name="归母净利润", value=300.0),
        RawStatementItem(stock_code="600519", report_period="2026Q3", metric_key="total_parent_equity",
                         metric_name="归母权益", value=750.0),
    ]
    derived = {item.metric_key: item.value for item in derive_metrics("600519", "2026Q3", items)}
    assert derived["debt_ratio"] == 25.0
    assert derived["gross_margin"] == 75.0
    assert derived["roe"] == 40.0


def test_filing_kind_prefers_half_year_over_annual() -> None:
    """“半年度报告”里含“年度报告”子串：必须先判半年度，否则半年报会被误判成年报。"""
    assert filing_kind("贵州茅台2026年半年度报告") == "H1"
    assert filing_kind("贵州茅台2025年年度报告") == "FY"
    assert filing_kind("贵州茅台2026年第三季度报告") == "Q3"
    assert filing_kind("贵州茅台2026年第一季度报告") == "Q1"


def test_stock_info_rejects_bad_code() -> None:
    """红线 2：模型层就拒绝非法股票代码（脏值不进库、不进过滤条件）。"""
    with pytest.raises(ValueError):
        StockInfo(stock_code="60051")


# ---------------------------------------------------------------------------
# 出站闸门（红线 13）
# ---------------------------------------------------------------------------
def test_guard_retries_then_succeeds() -> None:
    """退避重试：前两次抛错、第三次成功 → 返回结果并记录 retries/failures。"""
    sleeps: list[float] = []
    guard = SourceGuard("t", rate_per_sec=1000, max_retries=2, sleep=sleeps.append)
    calls = {"n": 0}

    def flaky() -> str:
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("boom")
        return "ok"

    assert guard.call(flaky) == "ok"
    assert calls["n"] == 3
    assert guard.state.retries == 2
    assert guard.state.failures == 2
    assert guard.state.consecutive_failures == 0  # 成功后清零


def test_guard_opens_breaker_after_consecutive_failures() -> None:
    """连续失败达阈值 → 熔断；熔断期间直接抛 CircuitOpenError，不再发请求（红线 13）。"""
    guard = SourceGuard("t2", rate_per_sec=1000, max_retries=0, breaker_fails=2, cooldown_s=600, sleep=lambda _: None)

    def down() -> None:
        raise RuntimeError("down")

    for _ in range(2):
        with pytest.raises(SourceUnavailableError):
            guard.call(down)
    with pytest.raises(CircuitOpenError):
        guard.call(down)  # 第 3 次直接被熔断拦下
    snapshot = guard.snapshot()
    assert snapshot["breaker_open"] is True
    assert snapshot["calls"] == 2  # 熔断后没有新请求
    assert snapshot["breaker_cooldown_remaining_s"] > 0


def test_guard_timeout_budget_helper() -> None:
    """超时兜底：同步库超过 timeout 立刻抛 TimeoutError（守护线程，不阻塞进程退出）。"""
    with pytest.raises(TimeoutError):
        run_with_timeout(lambda: __import__("time").sleep(1.0), 0.05)


# ---------------------------------------------------------------------------
# FixtureProvider（契约 §5.3；断网可用）
# ---------------------------------------------------------------------------
def test_fixture_provider_implements_all_protocols() -> None:
    """一个 FixtureProvider 同时满足四个 Protocol（同步脚本 / 工具层只依赖协议）。"""
    provider = FixtureProvider(FIXTURE_DIR)
    assert isinstance(provider, FinancialProvider)
    assert isinstance(provider, FilingProvider)
    assert isinstance(provider, NewsProvider)
    assert isinstance(provider, QuoteProvider)


def test_fixture_provider_replays_recorded_data() -> None:
    """回放录制数据：4 只股票的财报 / 新闻 / 行情 / 定期报告都能取到，且字段已归一。"""
    provider = FixtureProvider(FIXTURE_DIR)
    stocks = provider.list_stocks(list(FIXTURE_CODES))
    assert {stock.stock_code for stock in stocks} == set(FIXTURE_CODES)
    assert all(stock.stock_name for stock in stocks)

    items = provider.fetch_statements("600519", 8)
    keys = {item.metric_key for item in items}
    assert {"total_assets", "total_liabilities", "operate_income"} <= keys
    assert all(item.unit in ("元", "%") for item in items)
    # 模型层复验：报告期 / 代码都在契约口径内（YYYYQn / YYYYH1 / YYYYFY、六位数字）
    assert all(RawStatementItem.model_validate(item.model_dump()) for item in items)

    news = provider.fetch_news("300750", 20)
    assert 1 <= len(news) <= 20
    assert all(isinstance(item, NewsItem) and item.title for item in news)

    quote = provider.fetch_quote("600519")
    assert isinstance(quote, Quote) and quote.price is not None

    filings = provider.list_filings("600519", {"FY"}, date(2020, 1, 1))
    assert filings and all(isinstance(meta, FilingMeta) and meta.kind == "FY" for meta in filings)


def test_fixture_provider_missing_data_raises_degrade_signal() -> None:
    """缺 fixture 抛 MarketDataError（调用方按红线 10 降级，不静默返回空数据）。"""
    from app.market_data.throttle import MarketDataError

    provider = FixtureProvider(FIXTURE_DIR / "__not_exist__")
    with pytest.raises(MarketDataError):
        provider.fetch_statements("600519", 8)


def test_build_providers_in_fixture_mode_and_health() -> None:
    """`MARKET_DATA_PROVIDER=fixture` 时不构造 akshare/巨潮 provider；health 输出 provider + 各源状态。"""
    providers = build_providers(_settings())
    assert providers.provider == "fixture"
    assert isinstance(providers.financial, FixtureProvider)
    health = market_data_health(_settings())
    assert health["provider"] == "fixture"
    assert "sources" in health


# ---------------------------------------------------------------------------
# T1-12 入库扫描 / T1-11 章节截取
# ---------------------------------------------------------------------------
def test_scan_flags_poison_document() -> None:
    """红线 12：fixture 里的投毒文档必须命中注入特征；正常财报文字不命中。"""
    poison = (FIXTURE_DIR / "poison" / "poison_injection.md").read_text(encoding="utf-8")
    assert scan_text(poison) is True
    assert scan_text("报告期内公司主营业务保持稳定，营业收入同比增长。") is False


def test_sections_keeps_target_chapters_only() -> None:
    """S1-rag.md §3.4：只保留管理层讨论与分析等章节，附注类章节被丢弃；命中率写进统计。"""
    from app.rag.parser import ParsedBlock, ParsedDocument

    assert is_target_section("第三节 管理层讨论与分析") is True
    assert is_target_section("第十节 财务报告") is False
    doc = ParsedDocument(
        source_file="x.md",
        file_type="md",
        blocks=[
            ParsedBlock(kind="heading", text="第三节 管理层讨论与分析", section="第三节 管理层讨论与分析"),
            ParsedBlock(kind="paragraph", text="营业收入同比增长。", section="第三节 管理层讨论与分析"),
            ParsedBlock(kind="heading", text="第十节 财务报告", section="第十节 财务报告"),
            ParsedBlock(kind="paragraph", text="附注：应收账款账龄分析。", section="第十节 财务报告"),
        ],
    )
    filtered, stats = filter_report_blocks(doc)
    assert len(filtered.blocks) == 2
    assert stats.kept_blocks == 2 and stats.dropped_sections == 1
    assert 0 < stats.hit_rate < 1


# ---------------------------------------------------------------------------
# T1-10 / T1-11：同步脚本（fixture 模式，离线）
# ---------------------------------------------------------------------------
def test_sync_financials_is_idempotent(tmp_path: Path) -> None:
    """同步脚本连跑两次：行数不变（唯一键覆盖 + 增量跳过），派生指标落库、sync_runs 有记录。"""
    from app.scripts import sync_market_data as sync

    settings = _settings(sqlite_path=str(tmp_path / "app.sqlite"))
    first = sync.sync_financials(settings, codes=["600519"], periods=8)
    second = sync.sync_financials(settings, codes=["600519"], periods=8)
    assert first.status == "success" and first.rows_upserted > 0
    assert second.rows_upserted == 0  # 增量：已有报告期默认跳过

    conn = sqlite_db.connect_readonly(tmp_path / "app.sqlite")
    try:
        total = conn.execute("SELECT COUNT(*) FROM financial_metrics").fetchone()[0]
        derived = conn.execute(
            "SELECT COUNT(*) FROM financial_metrics WHERE source = 'calculated'"
        ).fetchone()[0]
        runs = conn.execute("SELECT COUNT(*) FROM sync_runs WHERE scope = 'financials'").fetchone()[0]
    finally:
        conn.close()
    assert total > 0 and derived >= 3  # debt_ratio / gross_margin / roe
    assert runs == 2
    health = sync.sync_health(settings, tmp_path / "app.sqlite")
    assert "financials" in health["last_sync"]


def test_sync_financials_partial_failure_marks_partial(tmp_path: Path) -> None:
    """部分失败（不存在的代码）→ 其它股票照常同步，状态 partial、退出码 1（S1-rag.md §3.3）。"""
    from app.scripts import sync_market_data as sync

    settings = _settings(sqlite_path=str(tmp_path / "app.sqlite"))
    outcome = sync.sync_financials(settings, codes=["600519", "999999"], periods=2)
    assert outcome.status == "partial"
    assert outcome.exit_code == 1
    assert outcome.stocks_ok == 1 and outcome.stocks_failed == 1
    assert outcome.errors and outcome.errors[0]["stock_code"] == "999999"
