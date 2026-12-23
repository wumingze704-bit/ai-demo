"""`FixtureProvider`：回放 `FIXTURE_DIR` 中录制的真实数据（契约 §5.3；`MARKET_DATA_PROVIDER=fixture`）。

**不联网、不走出站闸门**：单测和 mock 评测只用它，保证「断网 pytest 全绿」（红线 13）。
目录结构（`record_fixtures.py` 产出）：

```
tests/fixtures/
  stocks.json                  [{stock_code, stock_name, industry, exchange, list_date}]
  statements/<code>.json       [{stock_code, report_period, metric_key, metric_name, value, unit, raw_key}]
  news/<code>.json             [{stock_code, title, summary, url, source, published_at}]
  quotes.json                  {code: {stock_code, name, price, change_pct, as_of}}
  filings/<code>.json          [{stock_code, title, published_at, kind, url, announcement_id}]
  filings_excerpts/<code>_<announcement_id>.md  年报关键章节摘录（ingest 的真实输入）
```
缺文件一律抛 `MarketDataError`（调用方按红线 10 降级并标注，不静默返回空数据）。
"""

from __future__ import annotations

import json
import shutil
from datetime import date
from pathlib import Path
from typing import Any

from app.market_data.models import FilingMeta, NewsItem, Quote, RawStatementItem, StockInfo
from app.market_data.normalize import period_sort_key
from app.market_data.throttle import MarketDataError


class FixtureProvider:
    """四个 Protocol 的离线实现（一个类同时扮演财务 / 公告 / 新闻 / 行情四类数据源）。"""

    name = "fixture"

    def __init__(self, fixture_dir: Path | str) -> None:
        self.fixture_dir = Path(fixture_dir)

    # ---- 读盘工具 ----
    def _load(self, relative: str, *, default: Any = None) -> Any:
        """读一个 JSON 文件；不存在且有 default 时返回 default，否则抛 `MarketDataError`。"""
        path = self.fixture_dir / relative
        if not path.is_file():
            if default is not None:
                return default
            raise MarketDataError(f"fixture 缺失：{path}")
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 - fixture 损坏按不可用处理（降级走兜底）
            raise MarketDataError(f"fixture 读取失败：{path.name}：{exc}") from exc

    # ---- FinancialProvider ----
    def list_stocks(self, codes: list[str]) -> list[StockInfo]:
        """回放录制好的股票基本信息（按入参代码过滤，保持入参顺序）。"""
        rows = self._load("stocks.json", default=[])
        by_code = {str(row.get("stock_code")): row for row in rows}
        result: list[StockInfo] = []
        for code in codes:
            row = by_code.get(str(code))
            if row is None:
                raise MarketDataError(f"fixture 中没有股票 {code} 的基本信息")
            result.append(StockInfo.model_validate(row))
        return result

    def fetch_statements(self, code: str, periods: int) -> list[RawStatementItem]:
        """回放录制好的科目行；`periods` 表示保留最近 N 期（按 `(年, 月)` 排序键倒序截断）。"""
        rows = self._load(f"statements/{code}.json")
        items = [RawStatementItem.model_validate(row) for row in rows]
        # 用 period_sort_key 排序：2026FY（12 月）比 2026Q3（9 月）新，不能直接按字符串倒序
        period_order = sorted(
            {item.report_period for item in items}, key=period_sort_key, reverse=True
        )[: max(int(periods), 0)]
        keep = set(period_order)
        return [item for item in items if item.report_period in keep]

    # ---- NewsProvider ----
    def fetch_news(self, code: str, limit: int) -> list[NewsItem]:
        """回放录制的新闻（每只 ≤ 20 条，标题 + 摘要，契约 §5.3）。"""
        rows = self._load(f"news/{code}.json")
        return [NewsItem.model_validate(row) for row in rows][: max(int(limit), 0)]

    # ---- QuoteProvider ----
    def fetch_quote(self, code: str) -> Quote:
        """回放录制的行情快照（`quotes.json` 以代码为键）。"""
        rows = self._load("quotes.json", default={})
        row = rows.get(str(code))
        if row is None:
            raise MarketDataError(f"fixture 中没有 {code} 的行情快照")
        return Quote.model_validate(row)

    # ---- FilingProvider ----
    def list_filings(self, code: str, kinds: set[str], since: date) -> list[FilingMeta]:
        """回放录制的定期报告清单，按 `kinds` 与 `since` 过滤。"""
        rows = self._load(f"filings/{code}.json")
        metas = [FilingMeta.model_validate(row) for row in rows]
        return [
            meta
            for meta in metas
            if (not kinds or meta.kind in kinds) and (not meta.published_at or meta.published_at >= since.isoformat())
        ]

    def download(self, meta: FilingMeta, dest: Path) -> Path:
        """把录制好的章节摘录 `.md` 复制到目标位置（模拟“下载 PDF”，供 ingest 的真实管线回放）。"""
        name = f"{meta.stock_code}_{meta.announcement_id or meta.published_at}.md"
        source = self.fixture_dir / "filings_excerpts" / name
        if not source.is_file():
            raise MarketDataError(f"fixture 中缺少公告摘录：{source.name}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)
        return dest
