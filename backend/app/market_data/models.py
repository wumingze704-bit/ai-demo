"""`market_data/` 的数据模型（S1-rag.md §3.2；红线 13：外部返回值先过 Pydantic 校验再使用）。

约定：
- 金额一律归一成 **元**（`unit="元"`），比率类派生指标用 `unit="%"`；
- 报告期一律 `YYYYQn / YYYYH1 / YYYYFY`（外部常见的 `20260930` 在 `normalize.py` 归一）；
- 模型不依赖 `app.config`，可在测试 / 录制脚本里单独使用。
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

# 红线 2 的正则口径（与 contracts.md §九 / sqlite_db 校验一致）
STOCK_CODE_RE = re.compile(r"^\d{6}$")
REPORT_PERIOD_RE = re.compile(r"^\d{4}(Q[1-4]|H1|FY)$")


def exchange_of(stock_code: str) -> str:
    """按 6 位代码前缀推断交易所：6xx=SH、0/3=SZ、4/8/9=BJ（外部接口不总给交易所，统一由代码派生）。"""
    if stock_code.startswith("6"):
        return "SH"
    if stock_code.startswith(("0", "3")):
        return "SZ"
    if stock_code.startswith(("4", "8", "9")):
        return "BJ"
    return ""


class StockInfo(BaseModel):
    """股票基本信息（`stocks` 表的来源；S1-rag.md §3.1）。"""

    model_config = ConfigDict(extra="ignore")

    stock_code: str
    stock_name: str = ""
    industry: str = ""
    exchange: str = ""
    list_date: str | None = None      # `YYYY-MM-DD`；外部缺失时为 None
    aliases: list[str] = Field(default_factory=list)

    @field_validator("stock_code")
    @classmethod
    def _check_code(cls, value: str) -> str:
        """红线 2：股票代码必须是 6 位数字，脏值直接拒绝（不让它进 SQL / 检索过滤条件）。"""
        text = str(value or "").strip()
        if not STOCK_CODE_RE.match(text):
            raise ValueError(f"非法股票代码：{value!r}（要求 6 位数字）")
        return text

    def model_post_init(self, __context: Any) -> None:  # noqa: D105 - pydantic 钩子，说明见类 docstring
        # 交易所缺失时按代码前缀补齐（避免到处写 if 判断交易场所）
        if not self.exchange:
            object.__setattr__(self, "exchange", exchange_of(self.stock_code))


class RawStatementItem(BaseModel):
    """一条原始科目（`financial_metrics` 的一行；`source=akshare|tushare`）。"""

    model_config = ConfigDict(extra="ignore")

    stock_code: str
    report_period: str
    metric_key: str
    metric_name: str
    value: float
    unit: str = "元"
    raw_key: str = ""                # 原始科目名（映射表里查到的原始列名 / 中文名，便于排查）

    @field_validator("stock_code")
    @classmethod
    def _check_code(cls, value: str) -> str:
        """红线 2：代码 6 位数字。"""
        text = str(value or "").strip()
        if not STOCK_CODE_RE.match(text):
            raise ValueError(f"非法股票代码：{value!r}")
        return text

    @field_validator("report_period")
    @classmethod
    def _check_period(cls, value: str) -> str:
        """报告期必须是已归一的 `YYYYQn / YYYYH1 / YYYYFY`（外部原始格式应在 provider 里先归一）。"""
        text = str(value or "").strip()
        if not REPORT_PERIOD_RE.match(text):
            raise ValueError(f"非法报告期：{value!r}（要求 YYYYQn / YYYYH1 / YYYYFY）")
        return text


class FilingMeta(BaseModel):
    """定期报告元信息（巨潮资讯公告列表的一行；S1-rag.md §3.4）。"""

    model_config = ConfigDict(extra="ignore")

    stock_code: str
    title: str
    published_at: str                 # `YYYY-MM-DD`
    kind: str = ""                    # FY（年报）/ H1（半年报）/ Q1 / Q3 / other
    url: str = ""                     # 公告详情页链接（人工核对用）
    announcement_id: str = ""         # 巨潮公告 id（doc_id 去重与缓存用）
    adjunct_url: str = ""             # 巨潮 PDF 相对路径（如 `finalpage/2026-04-17/1225114741.PDF`）

    @field_validator("stock_code")
    @classmethod
    def _check_code(cls, value: str) -> str:
        """红线 2：代码 6 位数字。"""
        text = str(value or "").strip()
        if not STOCK_CODE_RE.match(text):
            raise ValueError(f"非法股票代码：{value!r}")
        return text


class NewsItem(BaseModel):
    """个股新闻（`news_items` 表；请求时实时拉取 + 同步脚本存一份；红线 12：外部文本不可信）。"""

    model_config = ConfigDict(extra="ignore")

    stock_code: str
    title: str
    summary: str = ""
    url: str = ""
    source: str = ""
    published_at: str = ""
    content_hash: str = ""
    suspicious: bool = False

    @field_validator("stock_code")
    @classmethod
    def _check_code(cls, value: str) -> str:
        """红线 2：代码 6 位数字。"""
        text = str(value or "").strip()
        if not STOCK_CODE_RE.match(text):
            raise ValueError(f"非法股票代码：{value!r}")
        return text


class Quote(BaseModel):
    """行情快照（不落库；请求时拉取 + 短缓存；S1-rag.md §3.1）。"""

    model_config = ConfigDict(extra="ignore")

    stock_code: str
    name: str = ""
    price: float | None = None        # 最新价（元）
    change_pct: float | None = None   # 涨跌幅（%）
    as_of: str = ""                   # 行情日期 `YYYY-MM-DD`

    @field_validator("stock_code")
    @classmethod
    def _check_code(cls, value: str) -> str:
        """红线 2：代码 6 位数字。"""
        text = str(value or "").strip()
        if not STOCK_CODE_RE.match(text):
            raise ValueError(f"非法股票代码：{value!r}")
        return text
