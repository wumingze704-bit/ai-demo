"""`AkshareProvider`：AKShare 财务 / 新闻 / 行情实现（T1-09；S1-rag.md §3.2；红线 13）。

实测口径（akshare 1.20.94 + pandas 3.x，2026-12 在开发机核实）：
- 基本信息：`stock_info_a_code_name`（代码 + 简称）；行业 / 上市日期用 `stock_profile_cninfo`（巨潮，不走东财 push2）；
- 三大报表：`stock_balance_sheet_by_report_em` / `stock_profit_sheet_by_report_em` / `stock_cash_flow_sheet_by_report_em`，
  列名是大写英文科目（`OPERATE_INCOME` 等），金额单位已是 **元**；`REPORT_DATE` 形如 `2026-09-30 00:00:00`；
- 新闻：`stock_news_em`；**坑**：pandas 3.x 默认 arrow 字符串，akshare 内部 `str.replace(regex=True)` 会报
  `ArrowInvalid: invalid escape sequence`，这里先把 `mode.string_storage` 设为 `python` 规避；
- 行情：`stock_zh_a_hist_sina`（新浪日线，取最后两行算涨跌幅）——不用东财 push2 接口（容易触发 IP 限流）；
- **所有调用都经 `SourceGuard`**：限流 / 超时 / 退避重试 / 熔断（`throttle.py`），异常统一转 `MarketDataError`。
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any

from app.market_data.models import NewsItem, Quote, RawStatementItem, StockInfo, exchange_of
from app.market_data.normalize import METRIC_ALIASES, map_metric, normalize_report_period, period_sort_key
from app.market_data.throttle import SourceGuard

logger = logging.getLogger(__name__)

# 三大报表（新浪口径 `stock_financial_report_sina` 的 indicator 取值；单次请求 ~1s，金额单位：元）
_SINA_INDICATORS: tuple[str, ...] = ("资产负债表", "利润表", "现金流量表")


def _symbol_sina(code: str) -> str:
    """6 位代码 → 新浪小写 `sh600519` / `sz300750` 口径。"""
    return f"{exchange_of(code).lower()}{code}"


def _is_na(value: Any) -> bool:
    """判断缺失值（None / NaN / pd.NA），不依赖 pandas 导入。"""
    if value is None:
        return True
    try:
        return bool(value != value)  # NaN != NaN；pd.NA 会走异常分支
    except Exception:  # noqa: BLE001 - pd.NA 等无法比较的对象一律当缺失
        return True


def _sha1(text: str) -> str:
    """新闻内容指纹（`news_items.content_hash` 去重用）。"""
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


class AkshareProvider:
    """财务 / 新闻 / 行情三类数据源的 AKShare 实现（公告走 `CninfoProvider`）。"""

    name = "akshare"

    def __init__(self, *, guards: dict[str, SourceGuard] | None = None, ak_module: Any = None) -> None:
        """`guards`：`{"financial": .., "news": .., "quote": ..}`；`ak_module` 可注入假模块（单测用）。"""
        self._guards = guards or {}
        self._ak_module = ak_module

    def _ak(self) -> Any:
        """延迟导入 akshare（未安装时抛 `MarketDataError`，不让 import 期就把服务打挂）。"""
        if self._ak_module is not None:
            return self._ak_module
        try:
            import pandas as pd  # noqa: PLC0415 - 延迟导入：fixture 模式不需要 pandas / akshare
            import akshare as ak  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001 - 依赖缺失 → 统一异常类型
            raise self._err(f"akshare 不可用：{exc}") from exc
        # 规避 akshare 在 arrow 字符串上做 regex 报错（pandas 3.x 默认 arrow 字符串）
        try:
            pd.set_option("mode.string_storage", "python")
        except Exception:  # noqa: BLE001 - 老版本 pandas 没有这个选项，忽略
            logger.debug("pandas 不支持 mode.string_storage 选项（忽略）")
        return ak

    def _err(self, message: str) -> Any:
        """构造 `MarketDataError`（延迟导入，避免模块级循环 import）。"""
        from app.market_data.throttle import MarketDataError  # noqa: PLC0415

        return MarketDataError(message)

    def _guard(self, key: str) -> SourceGuard:
        """取对应途的 guard；未注入时按默认参数注册一个（保证任何调用都过四道闸）。"""
        guard = self._guards.get(key)
        if guard is None:
            from app.market_data.throttle import get_guard  # noqa: PLC0415

            guard = get_guard(f"akshare:{key}")
            self._guards[key] = guard
        return guard

    # ---- FinancialProvider ----
    def list_stocks(self, codes: list[str]) -> list[StockInfo]:
        """取股票基本信息：逐个调巨潮公司概况（简称 / 行业 / 上市日期），一次请求即可拿全。

        为什么不用 `stock_info_a_code_name`：它会翻十几页全市场列表（~10s），直接撞上 3s 单次超时；
        股票池只有 6–8 只，逐只取概况更快也更省流量（单只失败只把对应字段留空并记日志）。
        """
        result: list[StockInfo] = []
        for code in codes:
            profile = self._profile(code)
            result.append(
                StockInfo(
                    stock_code=code,
                    stock_name=str(profile.get("A股简称") or profile.get("公司名称") or "").strip(),
                    industry=str(profile.get("所属行业") or "").strip(),
                    list_date=str(profile.get("上市日期") or "").strip() or None,
                )
            )
        return result

    def _profile(self, code: str) -> dict[str, Any]:
        """巨潮公司概况（`stock_profile_cninfo`）：简称 / 名称 / 行业 / 上市日期；失败返回空 dict。"""
        guard = self._guard("financial")
        ak = self._ak()
        try:
            df = guard.call(ak.stock_profile_cninfo, symbol=code)
        except Exception as exc:  # noqa: BLE001 - 概况是补全字段，失败只降级
            logger.warning("取公司概况失败（简称/行业/上市日期留空）：%s %s", code, exc)
            return {}
        if df is None or getattr(df, "empty", True):
            return {}
        fields = ("A股简称", "公司名称", "所属行业", "上市日期")
        return {key: df.iloc[0][key] for key in df.columns if key in fields}

    # ---- FinancialProvider：三大报表（新浪口径；单次请求 ~1s，满足红线 13 的 3s 出站超时）----
    def fetch_statements(self, code: str, periods: int = 8) -> list[RawStatementItem]:
        """取最近 `periods` 期的原始科目：新浪三大报表各拉一次（中文科目名）→ 归一报告期 → 映射科目名。

        为什么不用东财 `*_by_report_em`：实测那三个接口要翻 100+ 行、13–15s 才返回，直接超过 3s 单次超时；
        新浪 `stock_financial_report_sina` 一次请求约 0.8–1.3s，返回的正是中文原始科目
        （资产总计 / 负债合计 / 营业收入 / 营业成本 / 归属于母公司所有者的净利润 / 经营活动产生的现金流量净额…）。
        """
        guard = self._guard("financial")
        ak = self._ak()
        rows_by_period: dict[str, list[dict[str, Any]]] = {}
        for indicator in _SINA_INDICATORS:
            df = guard.call(ak.stock_financial_report_sina, symbol=_symbol_sina(code), indicator=indicator)
            for period, row in self._iter_period_rows(df):
                rows_by_period.setdefault(period, []).append(row)
        # 只保留最近 `periods` 期：用 (年, 月) 排序键（2026FY 比 2026Q3 新，不能按字符串排）
        ordered = sorted(rows_by_period.items(), key=lambda kv: period_sort_key(kv[0]), reverse=True)[
            : max(int(periods), 0)
        ]
        items: list[RawStatementItem] = []
        for period, rows in ordered:
            seen: set[str] = set()
            for row in rows:
                for column, value in row.items():
                    # 只取映射表里的核心科目；未收录的科目不参与落库（值多为 0 / 空，且列数上百）
                    if column not in METRIC_ALIASES or _is_na(value):
                        continue
                    key, name, _known = map_metric(column)
                    if key in seen:  # 同一报告期同一科目只留一条（东财会同时给本期 / 去年同期列）
                        continue
                    seen.add(key)
                    try:
                        items.append(
                            RawStatementItem(
                                stock_code=code,
                                report_period=period,
                                metric_key=key,
                                metric_name=name,
                                value=float(value),
                                unit="元",
                                raw_key=column,
                            )
                        )
                    except (TypeError, ValueError):
                        logger.info("科目值无法转数字，跳过：%s %s %s", code, period, column)
        return items

    def _iter_period_rows(self, df: Any) -> list[tuple[str, dict[str, Any]]]:
        """把一张新浪报表 DataFrame 拆成 `[(period, row_dict)]`；报告期归一不了的跳过并记日志。"""
        if df is None or getattr(df, "empty", True):
            return []
        out: list[tuple[str, dict[str, Any]]] = []
        for _, row in df.iterrows():
            # 新浪报表的报告期列叫 `报告日`（形如 20260930）
            raw_date = str(row.get("报告日") or row.get("报告期") or "")
            period = normalize_report_period(raw_date[:10])
            if not period:
                logger.info("报告期无法归一，跳过：%r", raw_date)
                continue
            out.append((period, {str(col): row[col] for col in df.columns}))
        return out

    # ---- NewsProvider ----
    def fetch_news(self, code: str, limit: int = 20) -> list[NewsItem]:
        """取个股新闻（东财 `stock_news_em`）：只留标题 / 摘要（内容截断 200 字）/ 链接 / 来源 / 时间。"""
        guard = self._guard("news")
        ak = self._ak()
        df = guard.call(ak.stock_news_em, symbol=code)
        if df is None or getattr(df, "empty", True):
            return []
        items: list[NewsItem] = []
        for _, row in df.head(max(int(limit), 0)).iterrows():
            title = str(row.get("新闻标题") or "").strip()
            content = str(row.get("新闻内容") or "").strip()
            if not title:
                continue
            items.append(
                NewsItem(
                    stock_code=code,
                    title=title,
                    summary=content[:200],  # 契约 §5.3：fixture 只存标题 + 摘要，不存全文
                    url=str(row.get("新闻链接") or ""),
                    source=str(row.get("文章来源") or ""),
                    published_at=str(row.get("发布时间") or ""),
                    content_hash=_sha1(f"{title}\n{content}"),
                )
            )
        return items

    # ---- QuoteProvider ----
    def fetch_quote(self, code: str) -> Quote:
        """取行情快照：新浪日线的最后一行收盘价 + 与上一行的涨跌幅（不落库，短缓存）。"""
        guard = self._guard("quote")
        ak = self._ak()
        df = guard.call(ak.stock_zh_a_hist_sina, symbol=_symbol_sina(code))
        if df is None or getattr(df, "empty", True):
            raise self._err(f"{code} 行情为空")
        tail = df.tail(2)
        last = tail.iloc[-1]
        price = float(last["close"])
        change_pct: float | None = None
        if len(tail) == 2:
            prev_close = float(tail.iloc[0]["close"])
            if prev_close:
                change_pct = round((price - prev_close) / prev_close * 100, 2)
        return Quote(stock_code=code, price=price, change_pct=change_pct, as_of=str(last["date"])[:10])
