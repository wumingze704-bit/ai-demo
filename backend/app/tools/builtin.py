"""内置 5 个工具（契约：design/docs/S2-infra.md §4.5 工具清单、contracts.md 红线 2/4/10、contracts.md §5.1）。

| 工具 | 底层 | 说明 |
| --- | --- | --- |
| `query_financial_db(stock_code, report_period, metrics?)` | `app.db.sqlite_db.query_financial_db` | SQLite 预编译只读查询（红线 2：禁止 LLM 生成 SQL） |
| `search_financial_docs(query, stock_code?, report_period?, top_k=5)` | `app.rag.retriever.Retriever` | Hybrid RAG（DI-001：槽位有值必带过滤，缺省不强过滤） |
| `fetch_market_sentiment(stock_code, window)` | `news_items`（同步的个股新闻） | 舆情工具：读最近同步的新闻（T1-10 起不再读 mock JSON；实时拉取 + 缓存见 T2-09） |
| `calculate_metric(kind, values)` | 纯 Python | 代码执行器：同比/环比/负债率/毛利率——红线 4 不让模型算数 |
| `ask_clarify(question, options)` | 纯规则 | 澄清工具（结构化返回给前端） |

失败 / 降级（红线 10）：
- 依赖不可用 / mock 无该标的 → 抛 `ToolUnavailableError` 或返回 `degraded=True` 空数据（不裸 500）；
- 业务错误（如除数为 0）→ 抛 `ToolExecutionError`，由 Executor 包成 `{ok:false, error}`；
- 参数错误由 Pydantic `extra="forbid"` + 正则（`^\\d{6}$` / `^\\d{4}(Q[1-4]|H1|FY)$`）拦截，交 Executor 重试链。
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.db import sqlite_db
from app.schemas import ReportPeriod, StockCode
from app.tools.registry import (
    ALLOWED_TOOLS,
    MAX_TOOL_CALLS_PER_TURN,
    TOOL_ASK_CLARIFY,
    TOOL_CALCULATE_METRIC,
    TOOL_FETCH_MARKET_SENTIMENT,
    TOOL_QUERY_FINANCIAL_DB,
    TOOL_SEARCH_FINANCIAL_DOCS,
    TOOL_TIMEOUT_S,
    ToolExecutionError,
    ToolPayload,
    ToolRegistry,
    ToolSpec,
    ToolUnavailableError,
    json_schema_for,
)

# backend/ 目录（builtin.py = backend/app/tools/builtin.py → parents[2] = backend/）
BACKEND_DIR = Path(__file__).resolve().parents[2]

# S3-vertical-slice.md §二 步骤 9 风控规则：资产负债率 > 80% 视为高风险 → 自动选择 high_risk 舆情人设
HIGH_RISK_DEBT_RATIO_THRESHOLD = 80.0
# window 是**累计**语义：查 7d 返回最近 7 天内（含 1d）的新闻，查 30d 返回最近 30 天内全部
_WINDOW_MAX_DAYS: dict[str, int] = {"1d": 1, "7d": 7, "30d": 30}
# 一次最多取多少条同步新闻来按窗口过滤（news_items 每只 ≤ 20 条，留余量）
_NEWS_FETCH_LIMIT = 50


@dataclass
class ToolContext:
    """工具执行上下文（S3 按请求构造一次，或在测试里注入临时 DB / 假 Retriever）。

    - `db_path`：SQLite 路径（临时库测试 / 默认 `app.sqlite`）；
    - `retriever`：可注入的 `Retriever`；缺省懒创建 `default_retriever(db_path=...)` 并在 `close()` 释放；
    - `sentiment_scenario`：`normal` / `high_risk` / `auto`（auto 按最新一期资产负债率 > 80% 选 high_risk）；
    - `settings`：可选 `Settings`（S3 透传，供后续扩展用）。

    注意：舆情工具（`fetch_market_sentiment`）已不再读 mock JSON——它读库里同步好的 `news_items`
    （T1-10 删掉了 `sentiment_mock.json`）；实时拉取 + 缓存 300s / 行情 30s 由 T2-09 接到 `market_data/`。
    """

    db_path: Path | str | None = None
    retriever: Any | None = None
    sentiment_scenario: str = "auto"
    settings: Any | None = None
    owns_retriever: bool = False

    def get_retriever(self) -> Any:
        """懒创建 Retriever（只在 search_financial_docs 真正被调用时打开 Qdrant / SQLite）。"""
        if self.retriever is None:
            from app.rag.retriever import default_retriever

            self.retriever = default_retriever(db_path=self.db_path)
            self.owns_retriever = True
        return self.retriever

    def close(self) -> None:
        """释放自己创建的 Retriever（local Qdrant 目录锁必须释放，否则同目录再次打开冲突）。"""
        if self.owns_retriever and self.retriever is not None:
            try:
                self.retriever.close()
            except Exception:  # noqa: BLE001 - 清理失败不影响主流程
                pass
            self.retriever = None
            self.owns_retriever = False


# ---------------------------------------------------------------------------
# 工具参数模型（JSON Schema 由 `json_schema_for` 从这些模型生成；红线 2 正则复用 schemas）
# ---------------------------------------------------------------------------
class QueryFinancialDbArgs(BaseModel):
    """`query_financial_db` 参数（S2-infra.md §4.5 工具 1）：股票代码/报告期必填，metrics 可选。"""

    model_config = ConfigDict(extra="forbid")

    stock_code: StockCode        # 红线 2：^\d{6}$
    report_period: ReportPeriod  # 红线 2：^\d{4}(Q[1-4]|H1|FY)$
    metrics: list[str] | None = Field(
        default=None,
        max_length=30,
        description="指标键列表（snake_case，如 revenue/debt_ratio）；缺省返回该期全部指标",
    )

    @field_validator("metrics")
    @classmethod
    def _validate_metric_keys(cls, value: list[str] | None) -> list[str] | None:
        """复用 sqlite_db 的指标键白名单校验（非法键 → Pydantic 校验错误 → 模型重生成 ≤1 次）。"""
        if value is None:
            return None
        try:
            sqlite_db.validate_metric_keys(value)
        except sqlite_db.InvalidQueryParam as exc:
            raise ValueError(str(exc)) from exc
        return value


class SearchFinancialDocsArgs(BaseModel):
    """`search_financial_docs` 参数（S2-infra.md §4.5 工具 2；DI-001：stock_code/report_period 可选，有值必带过滤）。"""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=4000, description="检索问题（口语或术语均可，内部会做 query 改写）")
    stock_code: StockCode | None = Field(default=None, description="股票代码；有槽位值时必传（作为 Qdrant filter）")
    report_period: ReportPeriod | None = Field(default=None, description="报告期；有槽位值时必传")
    top_k: int = Field(default=5, ge=1, le=20, description="返回条数，内部夹到 Top 3–5")


class FetchMarketSentimentArgs(BaseModel):
    """`fetch_market_sentiment` 参数（S2-infra.md §4.5 工具 3）：股票代码必填，window 三选一。"""

    model_config = ConfigDict(extra="forbid")

    stock_code: StockCode
    window: Literal["1d", "7d", "30d"] = Field(default="7d", description="时间窗口：1d / 7d / 30d（累计语义）")


class CalculateMetricArgs(BaseModel):
    """`calculate_metric` 参数（S2-infra.md §4.5 工具 4；红线 4：所有计算走代码执行器，不让模型算数）。"""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["yoy", "qoq", "debt_ratio", "margin"]
    values: dict[str, float] = Field(
        description=(
            "计算入参：yoy/qoq 需 current+previous；debt_ratio 需 total_assets+total_liabilities；"
            "margin 需 revenue + (cost 或 gross_profit)"
        )
    )

    @model_validator(mode="after")
    def _check_required_values(self) -> "CalculateMetricArgs":
        """按 kind 校验必需键与数值有效性（缺键 → Schema 错误，供模型补齐后重试）。"""
        values = self.values
        kind = self.kind
        required: tuple[str, ...]
        if kind in ("yoy", "qoq"):
            required = ("current", "previous")
        elif kind == "debt_ratio":
            required = ("total_assets", "total_liabilities")
        else:  # margin
            required = ("revenue",)
        missing = [key for key in required if key not in values]
        if kind == "margin" and "cost" not in values and "gross_profit" not in values:
            missing.append("cost 或 gross_profit")
        if missing:
            raise ValueError(f"{kind} 缺少必需入参：{', '.join(missing)}")
        for key, value in values.items():
            if not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                raise ValueError(f"values.{key} 必须是有限数值")
        return self


class AskClarifyArgs(BaseModel):
    """`ask_clarify` 参数（S2-infra.md §4.5 工具 5）：澄清问题 + 可选项（结构化返回给前端）。"""

    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=500, description="向用户提出的澄清问题")
    options: list[str] = Field(min_length=1, max_length=10, description="可选项（前端渲染成按钮）")



# ---------------------------------------------------------------------------
# 工具 handler（同步实现；Executor 用 asyncio.to_thread + wait_for 做超时保护）
# ---------------------------------------------------------------------------
def query_financial_db_tool(args: QueryFinancialDbArgs, ctx: ToolContext) -> ToolPayload:
    """工具 1：SQLite 预编译只读查询（红线 2：绝不执行模型生成的 SQL）。"""
    try:
        rows = sqlite_db.query_financial_db(
            args.stock_code, args.report_period, args.metrics, db_path=ctx.db_path
        )
    except sqlite_db.InvalidQueryParam as exc:
        # 理论上已被 Pydantic 正则拦截；双保险转成业务错误（不重试）
        raise ToolExecutionError(f"参数非法：{exc}") from exc
    except sqlite_db.SqliteDbError as exc:
        # SQLite 不可达 → 交由 Agent 走 RAG 兜底 / 降级（红线 10）
        raise ToolUnavailableError(f"SQLite 不可用：{exc}") from exc
    data = {
        "stock_code": args.stock_code,
        "report_period": args.report_period,
        "rows": [asdict(row) for row in rows],
        "count": len(rows),
    }
    return ToolPayload(data=data, source="SQLite", confidence=0.95 if rows else 0.0)


def search_financial_docs_tool(args: SearchFinancialDocsArgs, ctx: ToolContext) -> ToolPayload:
    """工具 2：Hybrid RAG（由 financial_agent 调用；返回 citations/chunks/rag_hit/降级标记）。"""
    retriever = ctx.get_retriever()
    try:
        result = retriever.retrieve(
            args.query,
            stock_code=args.stock_code,
            report_period=args.report_period,
            top_k=args.top_k,
        )
    except sqlite_db.InvalidQueryParam as exc:
        raise ToolExecutionError(f"参数非法：{exc}") from exc
    except sqlite_db.SqliteDbError as exc:
        raise ToolUnavailableError(f"检索依赖不可用：{exc}") from exc
    chunks = [
        {
            "chunk_id": chunk.chunk_id,
            "doc_id": chunk.doc_id,
            "text": chunk.text,
            "stock_code": chunk.stock_code,
            "report_period": chunk.report_period,
            "section": chunk.section,
            "page": chunk.page,
            "source_file": chunk.source_file,
            "score": chunk.rerank_score,
        }
        for chunk in result.chunks
    ]
    data = {
        "query": result.query,
        "search_query": result.search_query,
        "rag_hit": result.rag_hit,
        "citations": [citation.to_event_dict() for citation in result.citations],
        "chunks": chunks,
        "fallback_message": result.fallback_message,
        "degraded": result.degraded,
        "debug": result.debug,
    }
    confidence = float(result.debug.get("top_score", 0.0)) if result.rag_hit else 0.0
    # 红线 10：降级时 trace.source 标 "降级"；正常标 "RAG"
    source = "降级" if result.degraded else "RAG"
    return ToolPayload(data=data, source=source, confidence=confidence, degraded=result.degraded)


def _parse_published_at(value: object) -> datetime | None:
    """解析 `news_items.published_at`（`YYYY-MM-DD HH:MM:SS` / `YYYY-MM-DD` / ISO8601）；解析失败返回 None。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    # 无时区的时间按 UTC 处理，避免和 now(UTC) 相减时报 naive / aware 混用
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _window_bucket(age_days: float) -> str:
    """把“距今天数”归到 window 桶：≤1 天 → 1d，≤7 天 → 7d，其余 → 30d。"""
    if age_days <= 1:
        return "1d"
    if age_days <= 7:
        return "7d"
    return "30d"


def _resolve_sentiment_scenario(ctx: ToolContext, stock_code: str) -> str:
    """决定使用 normal / high_risk 场景：显式配置优先；auto 按最新期资产负债率 > 80% 判高风险。"""
    explicit = str(ctx.sentiment_scenario or "auto").strip().lower()
    if explicit in ("normal", "high_risk"):
        return explicit
    # auto：与 S3-vertical-slice.md §二 步骤 9 风控规则同口径（资产负债率 > 80% → 高风险样例，如 300750 2026Q3）
    try:
        periods = sqlite_db.list_report_periods(stock_code, db_path=ctx.db_path)
        if periods:
            rows = sqlite_db.query_financial_db(
                stock_code, periods[-1], ["debt_ratio"], db_path=ctx.db_path
            )
            if rows and float(rows[0].value) > HIGH_RISK_DEBT_RATIO_THRESHOLD:
                return "high_risk"
    except Exception:  # noqa: BLE001 - 自动判定失败时按 normal（不阻断舆情工具）
        pass
    return "normal"


def fetch_market_sentiment_tool(args: FetchMarketSentimentArgs, ctx: ToolContext) -> ToolPayload:
    """工具 3：行情舆情——读 `news_items` 里最近同步的个股新闻（窗口累计过滤）。

    - 数据来源：`sync_market_data --news` 写进 `news_items` 的新闻（标题 / 摘要 / 来源 / 时间 / `suspicious`）；
    - `window` 累计语义：`1d` ≤ 1 天、`7d` ≤ 7 天（含 1d）、`30d` ≤ 30 天（含前两档），按 `published_at` 计算；
    - `scenario` / `risk_flags`：`auto` 时按最新一期资产负债率 > 80% 判 `high_risk`（S3 §二 步骤 9 风控口径）；
    - 降级（红线 10）：库里读不到（无表 / 无库）→ `ToolUnavailableError`；该标的**没有同步过新闻** → 空 items + `degraded=True`。
    """
    scenario = _resolve_sentiment_scenario(ctx, args.stock_code)
    risk_flags = ["high_debt"] if scenario == "high_risk" else []
    try:
        rows = sqlite_db.fetch_news_items(args.stock_code, limit=_NEWS_FETCH_LIMIT, db_path=ctx.db_path)
    except sqlite_db.SqliteDbError as exc:
        # 库 / 表不可用：按“工具依赖不可用”处理（Executor 记 tool_unavailable + 留痕），不裸 500
        raise ToolUnavailableError(f"新闻数据不可用：{exc}") from exc

    if not rows:
        # 该标的还没同步过新闻 → 降级空数据（ok=True + degraded=True），提示先跑 sync_market_data --news
        return ToolPayload(
            data={
                "stock_code": args.stock_code,
                "stock_name": "",
                "scenario": scenario,
                "window": args.window,
                "items": [],
                "sources": [],
                "confidence": 0.0,
                "degraded": True,
                "risk_flags": risk_flags,
                "note": "该标的暂无同步新闻（请先执行 sync_market_data --news）",
            },
            source="降级",
            confidence=0.0,
            degraded=True,
        )

    max_days = _WINDOW_MAX_DAYS.get(args.window, 30)
    now = datetime.now(timezone.utc)
    items: list[dict[str, Any]] = []
    for row in rows:
        published = _parse_published_at(row.get("published_at"))
        if published is None:
            continue
        age_days = max(0.0, (now - published).total_seconds() / 86400.0)
        if age_days > max_days:
            continue
        items.append(
            {
                "title": str(row.get("title") or ""),
                "summary": str(row.get("summary") or ""),
                "url": str(row.get("url") or ""),
                "source": str(row.get("source") or ""),
                "published_at": str(row.get("published_at") or ""),
                "window": _window_bucket(age_days),
                "suspicious": bool(row.get("suspicious")),   # 红线 12：外部文本可能是注入
            }
        )
    sources = sorted({item["source"] for item in items if item["source"]})
    # 置信度：条目越多越可信，封顶 0.9（没有条目时为 0）
    confidence = round(min(0.9, 0.5 + 0.05 * len(items)), 2) if items else 0.0
    data = {
        "stock_code": args.stock_code,
        "stock_name": "",
        "scenario": scenario,
        "window": args.window,
        "items": items,
        "sources": sources,
        "confidence": confidence,
        "degraded": False,
        "risk_flags": risk_flags,
    }
    return ToolPayload(data=data, source="SQLite", confidence=confidence, degraded=False)



def calculate_metric_tool(args: CalculateMetricArgs, ctx: ToolContext) -> ToolPayload:
    """工具 4：代码执行器（S2-infra.md §4.5 工具 4、红线 4）——同比/环比/负债率/毛利率统一在此计算。

    返回 `{kind, value, unit: "%", formula, inputs}`；分母为 0 抛 `ToolExecutionError`（不让模型算）。
    """
    values = {key: float(value) for key, value in args.values.items()}
    kind = args.kind
    if kind in ("yoy", "qoq"):
        current = values["current"]
        previous = values["previous"]
        if previous == 0:
            raise ToolExecutionError(f"{kind} 的 previous 为 0，无法计算增长率")
        value = (current - previous) / previous * 100.0
        formula = "(current - previous) / previous * 100"
    elif kind == "debt_ratio":
        total_assets = values["total_assets"]
        total_liabilities = values["total_liabilities"]
        if total_assets == 0:
            raise ToolExecutionError("debt_ratio 的 total_assets 为 0，无法计算资产负债率")
        value = total_liabilities / total_assets * 100.0
        formula = "total_liabilities / total_assets * 100"
    else:  # margin：毛利率
        revenue = values["revenue"]
        if revenue == 0:
            raise ToolExecutionError("margin 的 revenue 为 0，无法计算毛利率")
        gross_profit = values["gross_profit"] if "gross_profit" in values else revenue - values["cost"]
        value = gross_profit / revenue * 100.0
        formula = "(revenue - cost) / revenue * 100"
    data = {
        "kind": kind,
        "value": round(value, 4),
        "unit": "%",
        "formula": formula,
        "inputs": values,
    }
    return ToolPayload(data=data, source="计算工具", confidence=1.0)


def ask_clarify_tool(args: AskClarifyArgs, ctx: ToolContext) -> ToolPayload:
    """工具 5：澄清工具（S4-intent-memory-context.md §4.1 / S3-vertical-slice.md §3.2 clarify 节点；结构化问题 + 选项返回前端）。"""
    return ToolPayload(
        data={"question": args.question, "options": list(args.options)},
        source="规则",
        confidence=1.0,
    )


def _intents_for(tool_name: str) -> tuple[str, ...]:
    """从 ALLOWED_TOOLS 反推某工具允许的意图列表（保证 spec.allowed_intents 与白名单同源）。"""
    return tuple(intent for intent, tools in ALLOWED_TOOLS.items() if tool_name in tools)



def build_default_registry() -> ToolRegistry:
    """构造内置 5 工具注册表（JSON Schema 由参数模型生成；顺序按 name 稳定，红线 11）。

    缓存口径（S2-infra.md §4.5 步骤 5）：
    - `fetch_market_sentiment` TTL 60s；
    - `query_financial_db` TTL 10min（600s）；
    - `search_financial_docs` TTL 5min（结果缓存口径 S2-infra.md §4.9）；
    - `calculate_metric` / `ask_clarify` 不缓存（纯函数 / 交互）。
    """
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name=TOOL_QUERY_FINANCIAL_DB,
            description=(
                "查询结构化财务指标（SQLite 只读精确查询）。适用于营业收入、净利润、资产负债率、"
                "毛利率、经营现金流、ROE 等可量化指标；需要股票代码（6 位数字）与报告期（如 2026Q3）。"
                "禁止用它做定性分析或行情舆情查询。"
            ),
            parameters=json_schema_for(QueryFinancialDbArgs),
            allowed_intents=_intents_for(TOOL_QUERY_FINANCIAL_DB),
            timeout_s=TOOL_TIMEOUT_S,
            max_calls_per_turn=MAX_TOOL_CALLS_PER_TURN,
            idempotent=True,
            cache_ttl=600,
            read_only=True,
            source="SQLite",
        ),
        query_financial_db_tool,
        args_model=QueryFinancialDbArgs,
    )
    registry.register(
        ToolSpec(
            name=TOOL_SEARCH_FINANCIAL_DOCS,
            description=(
                "财报文档语义检索（Hybrid RAG：向量 + BM25 + RRF + Rerank）。适用于指标口径解释、"
                "风险提示、业务讨论等定性问题或结构化指标未命中时的兜底；会返回带 citation 的原文片段。"
                "stock_code/report_period 在用户已给出时必须传入作为过滤条件。"
            ),
            parameters=json_schema_for(SearchFinancialDocsArgs),
            allowed_intents=_intents_for(TOOL_SEARCH_FINANCIAL_DOCS),
            timeout_s=TOOL_TIMEOUT_S,
            max_calls_per_turn=MAX_TOOL_CALLS_PER_TURN,
            idempotent=True,
            cache_ttl=300,
            read_only=True,
            source="RAG",
        ),
        search_financial_docs_tool,
        args_model=SearchFinancialDocsArgs,
    )
    registry.register(
        ToolSpec(
            name=TOOL_FETCH_MARKET_SENTIMENT,
            description=(
                "获取个股市场舆情与资金异动（mock JSON：公告、资金流、新闻摘要，含 source）。"
                "适用于“最近有什么利空/消息面怎么样”类问题；window 支持 1d/7d/30d（累计窗口）。"
                "不预测涨跌、不提供买卖建议。"
            ),
            parameters=json_schema_for(FetchMarketSentimentArgs),
            allowed_intents=_intents_for(TOOL_FETCH_MARKET_SENTIMENT),
            timeout_s=TOOL_TIMEOUT_S,
            max_calls_per_turn=MAX_TOOL_CALLS_PER_TURN,
            idempotent=True,
            cache_ttl=60,
            read_only=True,
            source="Mock",
        ),
        fetch_market_sentiment_tool,
        args_model=FetchMarketSentimentArgs,
    )

    registry.register(
        ToolSpec(
            name=TOOL_CALCULATE_METRIC,
            description=(
                "指标计算器（代码执行器）：yoy 同比、qoq 环比、debt_ratio 资产负债率、margin 毛利率。"
                "所有需要计算的数字必须走本工具（禁止模型自行算数）；values 里按 kind 传所需原始数值。"
            ),
            parameters=json_schema_for(CalculateMetricArgs),
            allowed_intents=_intents_for(TOOL_CALCULATE_METRIC),
            timeout_s=TOOL_TIMEOUT_S,
            max_calls_per_turn=MAX_TOOL_CALLS_PER_TURN,
            idempotent=True,
            cache_ttl=0,
            read_only=True,
            source="计算工具",
        ),
        calculate_metric_tool,
        args_model=CalculateMetricArgs,
    )
    registry.register(
        ToolSpec(
            name=TOOL_ASK_CLARIFY,
            description=(
                "向用户提出澄清问题并给出可选项（当股票代码/报告期等必需槽位缺失或意图置信度不足时使用）。"
                "返回结构化 {question, options}，由前端渲染供用户选择。"
            ),
            parameters=json_schema_for(AskClarifyArgs),
            allowed_intents=_intents_for(TOOL_ASK_CLARIFY),
            timeout_s=TOOL_TIMEOUT_S,
            max_calls_per_turn=MAX_TOOL_CALLS_PER_TURN,
            idempotent=True,
            cache_ttl=0,
            read_only=True,
            source="规则",
        ),
        ask_clarify_tool,
        args_model=AskClarifyArgs,
    )
    return registry

