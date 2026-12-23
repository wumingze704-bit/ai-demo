"""字段归一（S1-rag.md §3.2；红线 13：外部返回值先校验再归一）。

三件事：
1. **报告期**：把外部常见的 `20260930 / 2026-09-30 / 2026年三季度` 统一成 `2026Q3`（3 月→Q1、6 月→H1、9 月→Q3、12 月→FY）；
2. **单位**：金额统一成 **元**（亿元 ×1e8、万元 ×1e4）；比率统一成百分数（`unit="%"`）；
3. **科目名**：各源叫法不同（东财大写英文列名 / 中文科目名），用 `METRIC_ALIASES` 归一到 `metric_key`；
   **映射不到的字段记日志、保留原名**，不静默丢弃（S1-rag.md §3.2）。

单期派生指标（`derive_metrics`，红线 4：由代码算，不让模型算）：
`debt_ratio = 负债合计 / 资产总计`、`gross_margin = (营业收入 - 营业成本) / 营业收入`、
`roe = 归属于母公司股东的净利润 / 归属于母公司股东权益合计`（均取单期，未年化；同比 / 环比由 `calculate_metric` 现算）。
"""

from __future__ import annotations

import logging
import re
from typing import Iterable, Sequence

from app.market_data.models import RawStatementItem

logger = logging.getLogger(__name__)

# ---- 报告期归一（S1-rag.md §3.2：外部常见格式是 20260930）----
_MONTH_TO_SUFFIX = {3: "Q1", 6: "H1", 9: "Q3", 12: "FY"}
_PERIOD_CN = {
    "一季度": "Q1",
    "1季度": "Q1",
    "三季度": "Q3",
    "3季度": "Q3",
    "半年度": "H1",
    "半年": "H1",
    "年度": "FY",
    "全年": "FY",
}
_ALREADY_NORMALIZED = re.compile(r"^(\d{4})(Q[1-4]|H1|FY)$")
_DATE_LIKE = re.compile(r"^(\d{4})[-/年]?(\d{2})[-/月]?(\d{2})?日?$")


def normalize_report_period(raw: object) -> str | None:
    """把各种报告期写法归一成 `2026Q3 / 2026H1 / 2026FY`；无法识别返回 None（调用方记日志跳过）。"""
    text = str(raw or "").strip().replace(" ", "")
    if not text:
        return None
    # 已经是目标格式
    m = _ALREADY_NORMALIZED.match(text.upper().replace("-", ""))
    if m:
        return f"{m.group(1)}{m.group(2)}"
    # 20260930 / 2026-09-30 / 2026年9月30日
    m = _DATE_LIKE.match(text)
    if m:
        year, month = m.group(1), int(m.group(2))
        suffix = _MONTH_TO_SUFFIX.get(month)
        return f"{year}{suffix}" if suffix else None
    # 2026年三季度 / 2026年度 / 2026半年度（注意：`年?` 不能吃进分组，否则“2026年度”会被拆成 年+度）
    m = re.match(r"^(\d{4})(.+)$", text)
    if m:
        year, rest = m.group(1), m.group(2)
        for key, suffix in _PERIOD_CN.items():
            if key in rest:
                return f"{year}{suffix}"
        upper = rest.upper()
        if upper in ("Q1", "Q2", "Q3", "Q4", "H1", "FY"):
            # 设计口径只有 Q1/Q3/H1/FY 四种报告期；Q2 / Q4 偶有出现，按退位到最近的报告期（H1 / FY）
            mapping = {"Q2": "H1", "Q4": "FY", "Q1": "Q1", "Q3": "Q3", "H1": "H1", "FY": "FY"}
            return f"{year}{mapping[upper]}"
    return None


# ---- 单位归一（金额 → 元）----
_UNIT_FACTORS = {
    "元": 1.0,
    "千元": 1e3,
    "万元": 1e4,
    "百万元": 1e6,
    "亿元": 1e8,
    "万亿元": 1e12,
}


def normalize_amount(value: object, unit: str = "元") -> float | None:
    """把金额换算成 **元**；未知单位按元处理并记日志（外部单位只在少数接口出现）。"""
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    factor = _UNIT_FACTORS.get(str(unit or "元").strip())
    if factor is None:
        logger.warning("未知金额单位 %r，按元处理", unit)
        factor = 1.0
    return number * factor


# ---- 科目归一到 metric_key（东财英文列名 + 常见中文科目名）----
# 说明：只收本 Demo 用得到的核心科目（三大报表主表），其余科目映射不到会被保留原名并记日志。
METRIC_ALIASES: dict[str, tuple[str, str]] = {
    # 利润表（东方财富大写列名 → metric_key / 中文名）
    "TOTAL_OPERATE_INCOME": ("total_operate_income", "营业总收入"),
    "OPERATE_INCOME": ("operate_income", "营业收入"),
    "OPERATE_COST": ("operate_cost", "营业成本"),
    "TOTAL_OPERATE_COST": ("total_operate_cost", "营业总成本"),
    "PARENT_NETPROFIT": ("parent_netprofit", "归属于母公司股东的净利润"),
    "NETPROFIT": ("netprofit", "净利润"),
    "RESEARCH_EXPENSE": ("research_expense", "研发费用"),
    "SALE_EXPENSE": ("sale_expense", "销售费用"),
    "MANAGE_EXPENSE": ("manage_expense", "管理费用"),
    # 资产负债表
    "TOTAL_ASSETS": ("total_assets", "资产总计"),
    "TOTAL_LIABILITIES": ("total_liabilities", "负债合计"),
    "TOTAL_EQUITY": ("total_equity", "所有者权益合计"),
    "TOTAL_PARENT_EQUITY": ("total_parent_equity", "归属于母公司股东权益合计"),
    "MONETARYFUNDS": ("monetary_funds", "货币资金"),
    "ACCOUNTS_RECE": ("accounts_receivable", "应收账款"),
    "INVENTORY": ("inventory", "存货"),
    # 现金流量表
    "NETCASH_OPERATE": ("netcash_operate", "经营活动产生的现金流量净额"),
    "NETCASH_INVEST": ("netcash_invest", "投资活动产生的现金流量净额"),
    "NETCASH_FINANCE": ("netcash_finance", "筹资活动产生的现金流量净额"),
    # 中文科目名（其它源 / fixture 手工补录）
    "营业总收入": ("total_operate_income", "营业总收入"),
    "营业收入": ("operate_income", "营业收入"),
    "营业成本": ("operate_cost", "营业成本"),
    "营业总成本": ("total_operate_cost", "营业总成本"),
    "归属于母公司股东的净利润": ("parent_netprofit", "归属于母公司股东的净利润"),
    "归母净利润": ("parent_netprofit", "归属于母公司股东的净利润"),
    "净利润": ("netprofit", "净利润"),
    "研发费用": ("research_expense", "研发费用"),
    "销售费用": ("sale_expense", "销售费用"),
    "管理费用": ("manage_expense", "管理费用"),
    "资产总计": ("total_assets", "资产总计"),
    "负债合计": ("total_liabilities", "负债合计"),
    "所有者权益合计": ("total_equity", "所有者权益合计"),
    "归属于母公司股东权益合计": ("total_parent_equity", "归属于母公司股东权益合计"),
    "货币资金": ("monetary_funds", "货币资金"),
    "应收账款": ("accounts_receivable", "应收账款"),
    "存货": ("inventory", "存货"),
    "经营活动产生的现金流量净额": ("netcash_operate", "经营活动产生的现金流量净额"),
    # 新浪三大报表的中文科目名（与上面的标准名略有差异，一并收进映射表）
    "所有者权益(或股东权益)合计": ("total_equity", "所有者权益合计"),
    "归属于母公司所有者的净利润": ("parent_netprofit", "归属于母公司股东的净利润"),
    "应收票据及应收账款": ("accounts_receivable", "应收账款"),
    "归属于母公司股东权益": ("total_parent_equity", "归属于母公司股东权益合计"),
    "投资活动产生的现金流量净额": ("netcash_invest", "投资活动产生的现金流量净额"),
    "筹资活动产生的现金流量净额": ("netcash_finance", "筹资活动产生的现金流量净额"),
}

_KEY_RE = re.compile(r"[^a-z0-9_]+")


def sanitize_metric_key(raw_name: str) -> str:
    """把未收录的科目名压成 `^[a-z][a-z0-9_]{0,63}$` 的 key（工具层白名单校验要求这个形状）。"""
    key = _KEY_RE.sub("_", str(raw_name or "").strip().lower()).strip("_")
    if not key or not key[0].isalpha():
        key = f"m_{key}" if key else "m_unknown"
    return key[:64]


def map_metric(raw_name: str) -> tuple[str, str, bool]:
    """科目名 → `(metric_key, 中文名, 是否命中映射表)`；未命中时记日志并保留原名的可读形态。"""
    text = str(raw_name or "").strip()
    if not text:
        return "m_unknown", "", False
    hit = METRIC_ALIASES.get(text) or METRIC_ALIASES.get(text.upper())
    if hit:
        return hit[0], hit[1], True
    logger.info("未收录的报表科目（保留原名）：%s", text)
    return sanitize_metric_key(text), text, False


# 报告期的月份（排序用：`2026FY` 比 `2026Q3` 新，但字典序相反，不能直接按字符串排）
_PERIOD_MONTH = {"Q1": 3, "H1": 6, "Q3": 9, "FY": 12}


def period_sort_key(period: str) -> tuple[int, int]:
    """报告期排序键 `(年, 月)`，新的更大（用于“取最近 N 期”）。非法格式按 (0, 0) 排最后。"""
    text = str(period or "").strip().upper()
    if len(text) != 6:
        return (0, 0)
    try:
        year = int(text[:4])
    except ValueError:
        return (0, 0)
    return (year, _PERIOD_MONTH.get(text[4:], 0))


# ---- 单期派生指标（红线 4：同步时由代码算）----
DERIVED_METRICS: tuple[tuple[str, str], ...] = (
    ("debt_ratio", "资产负债率"),
    ("gross_margin", "销售毛利率"),
    ("roe", "净资产收益率"),
)


def _value_of(items: Sequence[RawStatementItem], key: str) -> float | None:
    """取某个 metric_key 的单期值（同一 key 重复出现时取第一条，避免被外部多列覆盖）。"""
    for item in items:
        if item.metric_key == key:
            return item.value
    return None


def derive_metrics(stock_code: str, report_period: str, items: Iterable[RawStatementItem]) -> list[RawStatementItem]:
    """由原始科目计算单期派生指标（`debt_ratio` / `gross_margin` / `roe`，单位 %）；缺科目就跳过，不编数。"""
    pool = list(items)
    derived: list[RawStatementItem] = []

    assets = _value_of(pool, "total_assets")
    liabilities = _value_of(pool, "total_liabilities")
    if assets and liabilities is not None and assets > 0:
        # 资产负债率（%）：银行 / 地产天然很高，阈值必须分行业（S6 风控，D19）
        derived.append(
            RawStatementItem(
                stock_code=stock_code,
                report_period=report_period,
                metric_key="debt_ratio",
                metric_name="资产负债率",
                value=round(liabilities / assets * 100, 2),
                unit="%",
                raw_key="derived:debt_ratio",
            )
        )

    income = _value_of(pool, "operate_income")
    cost = _value_of(pool, "operate_cost")
    if income and cost is not None and income > 0:
        derived.append(
            RawStatementItem(
                stock_code=stock_code,
                report_period=report_period,
                metric_key="gross_margin",
                metric_name="销售毛利率",
                value=round((income - cost) / income * 100, 2),
                unit="%",
                raw_key="derived:gross_margin",
            )
        )

    profit = _value_of(pool, "parent_netprofit")
    equity = _value_of(pool, "total_parent_equity")
    if profit is not None and equity and equity > 0:
        derived.append(
            RawStatementItem(
                stock_code=stock_code,
                report_period=report_period,
                metric_key="roe",
                metric_name="净资产收益率",
                value=round(profit / equity * 100, 2),
                unit="%",
                raw_key="derived:roe",
            )
        )
    return derived


# ---- 定期报告标题 → 类型（S1-rag.md §3.4：每只 1 份年报 + 2 份季报 / 半年报）----
def filing_kind(title: str) -> str:
    """按标题判定定期报告类型：FY 年报 / H1 半年报 / Q1 一季报 / Q3 三季报 / other。

    只看“年度报告 / 半年度报告 / 第一季度报告…”这类关键词；摘要、英文版、更正公告同样按关键词归类，
    调用方再按 kind + 日期排序各取最近一份即可。
    """
    text = str(title or "")
    # 顺序有讲究：“半年度报告”里含“年度报告”子串，必须先判半年度，否则半年报会被误判成年报
    if "半年度报告" in text or "半年报" in text:
        return "H1"
    if "年度报告" in text or "年报" in text:
        return "FY"
    if "第一季度报告" in text or "一季报" in text:
        return "Q1"
    if "第三季度报告" in text or "三季报" in text:
        return "Q3"
    return "other"
