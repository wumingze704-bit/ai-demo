"""数据源协议（S1-rag.md §3.2 的 4 个 Protocol）。

业务层（同步脚本、工具、健康检查）只依赖这四个协议，不直接 import akshare / 巨潮的细节；
具体实现见 `akshare_provider.py` / `cninfo_provider.py` / `fixture_provider.py` / `tushare_provider.py`。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Protocol, runtime_checkable

from app.market_data.models import FilingMeta, NewsItem, Quote, RawStatementItem, StockInfo


@runtime_checkable
class FinancialProvider(Protocol):
    """财务数据源：股票基本信息 + 三大报表原始科目（统一单位 / 报告期）。"""

    name: str

    def list_stocks(self, codes: list[str]) -> list[StockInfo]:
        """按 6 位代码批量取股票信息（名称 / 行业 / 交易所 / 上市日期）。"""
        ...

    def fetch_statements(self, code: str, periods: int) -> list[RawStatementItem]:
        """取最近 `periods` 期的原始科目（`report_period` 已归一、金额已换算成元）。"""
        ...


@runtime_checkable
class FilingProvider(Protocol):
    """定期报告数据源：公告列表 + PDF 下载（下载只在同步脚本里发生）。"""

    name: str

    def list_filings(self, code: str, kinds: set[str], since: date) -> list[FilingMeta]:
        """列出 `since` 之后的定期报告（`kinds` 取 `{"FY", "H1", "Q1", "Q3"}` 的子集）。"""
        ...

    def download(self, meta: FilingMeta, dest: Path) -> Path:
        """下载（或回放）一份报告到 `dest`，返回落地路径。"""
        ...


@runtime_checkable
class NewsProvider(Protocol):
    """个股新闻源（请求时拉取 + 缓存；失败回退到最近一次同步的 `news_items`）。"""

    name: str

    def fetch_news(self, code: str, limit: int) -> list[NewsItem]:
        """取最近 `limit` 条新闻（只保留标题 / 摘要 / 链接 / 来源 / 时间）。"""
        ...


@runtime_checkable
class QuoteProvider(Protocol):
    """行情源（最新价 + 涨跌幅；不落库，短缓存）。"""

    name: str

    def fetch_quote(self, code: str) -> Quote:
        """取一条行情快照。"""
        ...
