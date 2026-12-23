"""`TushareProvider`：可选的财务数据源（S1-rag.md §3.2；只在配置了 `TUSHARE_TOKEN` 时启用）。

不引入 tushare SDK：直接调 `http://api.tushare.pro` 的 JSON 接口（`api_name` + `token` + `params` + `fields`），
这样少一个重依赖，也方便把 HTTP 客户端注入进来做单测。**Token 只从 Settings（SecretStr）取，绝不写日志**（红线 1）。
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from app.market_data.models import RawStatementItem, StockInfo
from app.market_data.normalize import normalize_report_period
from app.market_data.throttle import MarketDataError, SourceGuard, get_guard

logger = logging.getLogger(__name__)

TUSHARE_API = "http://api.tushare.pro"

# Tushare 字段 → (metric_key, 中文名)；金额单位：元
_TUSHARE_FIELD_MAP: dict[str, tuple[str, str]] = {
    # 利润表
    "total_revenue": ("total_operate_income", "营业总收入"),
    "revenue": ("operate_income", "营业收入"),
    "oper_cost": ("operate_cost", "营业成本"),
    "n_income_attr_p": ("parent_netprofit", "归属于母公司股东的净利润"),
    "n_income": ("netprofit", "净利润"),
    # 资产负债表
    "total_assets": ("total_assets", "资产总计"),
    "total_liab": ("total_liabilities", "负债合计"),
    "total_hldr_eqy_inc_min_int": ("total_equity", "所有者权益合计"),
    "total_hldr_eqy_exc_min_int": ("total_parent_equity", "归属于母公司股东权益合计"),
    "money_cap": ("monetary_funds", "货币资金"),
    "accounts_receiv": ("accounts_receivable", "应收账款"),
    "inventories": ("inventory", "存货"),
    # 现金流量表
    "n_cashflow_act": ("netcash_operate", "经营活动产生的现金流量净额"),
    "n_cashflow_inv_act": ("netcash_invest", "投资活动产生的现金流量净额"),
    "n_cashflow_fin_act": ("netcash_finance", "筹资活动产生的现金流量净额"),
}

# 三张表的接口名与需要取的字段
_TUSHARE_APIS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("income", ("ts_code", "end_date", "total_revenue", "revenue", "oper_cost", "n_income_attr_p", "n_income")),
    (
        "balancesheet",
        (
            "ts_code",
            "end_date",
            "total_assets",
            "total_liab",
            "total_hldr_eqy_inc_min_int",
            "total_hldr_eqy_exc_min_int",
            "money_cap",
            "accounts_receiv",
            "inventories",
        ),
    ),
    ("cashflow", ("ts_code", "end_date", "n_cashflow_act", "n_cashflow_inv_act", "n_cashflow_fin_act")),
)


def _exchange_suffix(code: str) -> str:
    """6 位代码 → Tushare 的 `SH` / `SZ` / `BJ` 后缀。"""
    if code.startswith("6"):
        return "SH"
    if code.startswith(("0", "3")):
        return "SZ"
    return "BJ"


class TushareProvider:
    """Tushare Pro 财务数据源（可选）；未配置 Token 时由 `factory` 直接回退到 AKShare。"""

    name = "tushare"

    def __init__(
        self,
        token: str,
        *,
        guard: SourceGuard | None = None,
        http_post: Callable[..., Any] | None = None,
        timeout_s: float = 3.0,
    ) -> None:
        """`token` 只保存在实例里、不写日志；`http_post(url, payload, timeout_s)` 可注入（单测不联网）。"""
        self._token = token
        self._guard = guard
        self._http_post = http_post
        self.timeout_s = float(timeout_s)

    def _guard_or_default(self) -> SourceGuard:
        """缺省用注册表里的 `tushare:financial`（四道闸与 AKShare 独立）。"""
        if self._guard is None:
            self._guard = get_guard("tushare:financial")
        return self._guard

    def _post(self, url: str, payload: dict[str, Any]) -> Any:
        """POST JSON（默认 httpx；测试可注入 `http_post(url, payload, timeout_s)`），返回解析后的 dict。"""
        if self._http_post is not None:
            return self._http_post(url, payload, self.timeout_s)
        import httpx  # noqa: PLC0415

        response = httpx.post(url, json=payload, timeout=self.timeout_s)
        response.raise_for_status()
        return response.json()

    def _call(self, api_name: str, params: dict[str, Any], fields: tuple[str, ...]) -> list[dict[str, Any]]:
        """调一次 Tushare 接口，把 `data.items` 与 `fields` 合成字典列表；`code != 0` 视为失败。"""
        guard = self._guard_or_default()
        payload = {"api_name": api_name, "token": self._token, "params": params, "fields": ",".join(fields)}
        raw = guard.call(self._post, TUSHARE_API, payload)
        if not isinstance(raw, dict) or raw.get("code") not in (0, "0"):
            # 不回显 token；只报接口名与返回码（红线 1）
            code = raw.get("code") if isinstance(raw, dict) else "?"
            raise MarketDataError(f"tushare {api_name} 调用失败：code={code}")
        data = raw.get("data") or {}
        columns = data.get("fields") or list(fields)
        return [dict(zip(columns, row)) for row in data.get("items") or []]

    def list_stocks(self, codes: list[str]) -> list[StockInfo]:
        """取股票基本信息（`stock_basic`）：代码 / 名称 / 行业 / 交易所 / 上市日期。"""
        if not codes:
            return []
        rows = self._call(
            "stock_basic",
            {"ts_code": ",".join(f"{code}.{_exchange_suffix(code)}" for code in codes)},
            ("ts_code", "name", "industry", "exchange", "list_date"),
        )
        by_code = {str(row.get("ts_code", "")).split(".")[0]: row for row in rows}
        result: list[StockInfo] = []
        for code in codes:
            row = by_code.get(code)
            if row is None:
                continue
            list_date = str(row.get("list_date") or "")
            result.append(
                StockInfo(
                    stock_code=code,
                    stock_name=str(row.get("name") or ""),
                    industry=str(row.get("industry") or ""),
                    exchange=str(row.get("exchange") or ""),
                    list_date=f"{list_date[:4]}-{list_date[4:6]}-{list_date[6:8]}" if len(list_date) == 8 else None,
                )
            )
        return result

    def fetch_statements(self, code: str, periods: int = 8) -> list[RawStatementItem]:
        """取最近 `periods` 期原始科目（三张表各一次调用，按 `end_date` 倒序截断）。"""
        ts_code = f"{code}.{_exchange_suffix(code)}"
        rows_by_period: dict[str, dict[str, Any]] = {}
        for api_name, fields in _TUSHARE_APIS:
            rows = self._call(api_name, {"ts_code": ts_code}, fields)
            for row in rows:
                period = normalize_report_period(str(row.get("end_date") or ""))
                if not period:
                    logger.info("tushare 报告期无法归一，跳过：%r", row.get("end_date"))
                    continue
                rows_by_period.setdefault(period, {}).update(row)
        ordered = sorted(rows_by_period.items(), reverse=True)[: max(int(periods), 0)]
        items: list[RawStatementItem] = []
        for period, row in ordered:
            for field, value in row.items():
                mapping = _TUSHARE_FIELD_MAP.get(field)
                if mapping is None or value in (None, ""):
                    continue
                try:
                    number = float(value)
                except (TypeError, ValueError):
                    continue
                items.append(
                    RawStatementItem(
                        stock_code=code,
                        report_period=period,
                        metric_key=mapping[0],
                        metric_name=mapping[1],
                        value=number,
                        unit="元",
                        raw_key=f"tushare:{field}",
                    )
                )
        return items
