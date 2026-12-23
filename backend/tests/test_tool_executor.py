"""T2-04 验证：5 个内置工具 + SafeToolExecutor（白名单 / Schema 重试≤1 / 单轮≤5 熔断 / 10s 超时重试 1 / 缓存 / tool_calls 留痕）。

对应 DoD（TASKS.md T2-04）：越权拒绝 / 参数错重试 / 超时 / 预算熔断 / 落库记录。
契约：S2-infra.md §4.5、contracts.md 红线 4/5/10、contracts.md §5.1（tool_calls）。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from app.core.cache import Cache, MemoryStore
from app.core.tool_executor import (
    STATUS_BUDGET_EXCEEDED,
    STATUS_DENIED,
    STATUS_ERROR,
    STATUS_OK,
    STATUS_SCHEMA_ERROR,
    STATUS_TIMEOUT,
    SafeToolExecutor,
    ToolBudget,
)
from app.db import sqlite_db
from app.rag.rerank import Candidate
from app.rag.retriever import Citation, RetrievalResult
from app.scripts import seed_data
from app.tools.builtin import ToolContext, build_default_registry
from app.tools.registry import (
    ALLOWED_TOOLS,
    BUILTIN_TOOL_NAMES,
    ToolPayload,
    ToolRegistry,
    ToolSpec,
)


async def _no_sleep(delay: float) -> None:
    """退避等待替身：测试不真正 sleep。"""
    return None


@pytest.fixture()
def seeded(tmp_path: Path):
    """用 fixture 集建临时库（stocks / financial_metrics / news_items），并构造使用该库的 Executor。"""
    db_path = tmp_path / "fixture.sqlite"
    seed_data.build_fixture_db(db_path, ingest_docs=False)
    context = ToolContext(db_path=db_path)
    executor = SafeToolExecutor(context=context, backoff_base_s=0, sleep=_no_sleep)
    try:
        yield executor, db_path, tmp_path
    finally:
        executor.close()


def _fixture_metric(code: str, period: str, metric_key: str) -> float:
    """从 fixture 集取某个科目的真实值（元），用于断言 query_financial_db 的返回。"""
    from app.market_data.fixture_provider import FixtureProvider

    items = FixtureProvider(seed_data.DEFAULT_FIXTURE_DIR).fetch_statements(code, 8)
    return next(item.value for item in items if item.report_period == period and item.metric_key == metric_key)


def _tool_calls(db_path: Path) -> list[dict[str, Any]]:
    """读取 tool_calls 表（按 id 升序）用于断言留痕。"""
    conn = sqlite_db.connect_readonly(db_path)
    try:
        rows = conn.execute("SELECT * FROM tool_calls ORDER BY id").fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def test_registry_declares_five_tools_with_stable_schema() -> None:
    """S2-infra.md §4.5：5 个内置工具声明齐全（JSON Schema / 白名单 / TTL）；Schema 列表按 name 排序（红线 11）。"""
    registry = build_default_registry()
    assert registry.names() == sorted(BUILTIN_TOOL_NAMES) and len(registry.names()) == 5
    schemas = registry.llm_schemas()
    assert [schema["name"] for schema in schemas] == registry.names()  # 顺序稳定（前缀不变）

    by_name = {schema["name"]: schema for schema in schemas}
    query_schema = by_name["query_financial_db"]["parameters"]
    assert query_schema["additionalProperties"] is False
    assert query_schema["properties"]["stock_code"]["pattern"] == r"^\d{6}$"
    assert query_schema["properties"]["report_period"]["pattern"] == r"^\d{4}(Q[1-4]|H1|FY)$"
    assert set(query_schema["required"]) == {"stock_code", "report_period"}
    sentiment_schema = by_name["fetch_market_sentiment"]["parameters"]
    assert sentiment_schema["properties"]["window"]["enum"] == ["1d", "7d", "30d"]
    search_schema = by_name["search_financial_docs"]["parameters"]
    assert "stock_code" not in search_schema["required"]  # DI-001：可缺省（不强过滤）
    assert search_schema["properties"]["top_k"]["default"] == 5

    # 白名单：chitchat / out_of_scope 不允许任何工具（g06/g07）；unknown 只允许 ask_clarify
    assert registry.allowed_tools_for("chitchat") == ()
    assert registry.allowed_tools_for("out_of_scope") == ()
    assert registry.allowed_tools_for("unknown") == ("ask_clarify",)
    assert registry.is_allowed("query_financial_db", "metric_lookup") is True
    assert registry.is_allowed("query_financial_db", "chitchat") is False
    assert registry.is_allowed("not_a_tool", "metric_lookup") is False
    assert ALLOWED_TOOLS["sentiment_analysis"] == ("fetch_market_sentiment", "ask_clarify")

    # S2-infra.md §4.5 步骤 5 缓存 TTL：sentiment 60s / query_financial_db 600s / search 300s
    specs = {spec.name: spec for spec in registry.specs()}
    assert specs["fetch_market_sentiment"].cache_ttl == 60
    assert specs["query_financial_db"].cache_ttl == 600
    assert specs["search_financial_docs"].cache_ttl == 300
    assert specs["calculate_metric"].cache_ttl == 0
    assert all(spec.read_only and spec.timeout_s == 10.0 for spec in specs.values())


def test_query_financial_db_success_and_tool_calls_logged(seeded) -> None:
    """g01：query_financial_db 查到茅台 2026Q3 营业收入（fixture 真实值）；envelope 六字段；tool_calls 留痕。"""
    executor, db_path, _ = seeded
    result = asyncio.run(
        executor.execute(
            "query_financial_db",
            {"stock_code": "600519", "report_period": "2026Q3", "metrics": ["operate_income"]},
            intent="metric_lookup",
            trace_id="tr-q1",
        )
    )
    assert result.ok is True and result.status == STATUS_OK and result.tool == "query_financial_db"
    assert result.source == "SQLite" and result.cached is False and result.degraded is False
    assert result.data["count"] == 1
    row = result.data["rows"][0]
    assert row["stock_code"] == "600519" and row["report_period"] == "2026Q3"
    assert row["metric_key"] == "operate_income" and row["metric_name"] == "营业收入"
    assert row["value"] == pytest.approx(_fixture_metric("600519", "2026Q3", "operate_income")) and row["unit"] == "元"
    # S2-infra.md §4.5 步骤 6：统一 envelope 恰好 6 个字段
    assert set(result.to_dict()) == {"ok", "data", "source", "confidence", "latency_ms", "error"}
    assert result.to_dict()["ok"] is True and result.to_dict()["error"] is None

    calls = _tool_calls(db_path)
    assert len(calls) == 1
    call = calls[0]
    assert call["trace_id"] == "tr-q1" and call["tool"] == "query_financial_db"
    assert call["status"] == "ok" and call["latency_ms"] >= 0 and call["error"] is None
    assert len(call["args_hash"]) == 40 and "600519" not in call["args_hash"]  # 只落摘要不落原文


def test_whitelist_denies_unauthorized_and_unknown_tool(seeded) -> None:
    """红线 5：`allowed_tools[intent]` 越权 → tool_denied；未知工具 → tool_denied；均写 tool_calls(status=denied)。"""
    executor, db_path, _ = seeded
    args = {"stock_code": "600519", "report_period": "2026Q3", "metrics": ["operate_income"]}

    # chitchat 不允许调用任何工具（g06：不调用工具）
    denied = asyncio.run(executor.execute("query_financial_db", args, intent="chitchat", trace_id="tr-deny"))
    assert denied.ok is False and denied.status == STATUS_DENIED
    assert "tool_denied" in (denied.error or "")

    unknown = asyncio.run(executor.execute("drop_table", {}, intent="metric_lookup", trace_id="tr-unknown"))
    assert unknown.ok is False and unknown.status == STATUS_DENIED
    assert "tool_denied" in (unknown.error or "")

    calls = _tool_calls(db_path)
    assert [call["status"] for call in calls] == ["denied", "denied"]
    assert all(call["error"] and "tool_denied" in call["error"] for call in calls)


def test_schema_error_retries_once_with_repaired_args(seeded) -> None:
    """S2-infra.md §4.5 步骤 2：参数非法（非法股票代码）→ 错误回给模型重生成最多 1 次 → 修复后成功。"""
    executor, db_path, _ = seeded
    bad_args = {"stock_code": "12345X", "report_period": "2026Q3", "metrics": ["operate_income"]}
    retry_calls: list[tuple[str, str]] = []

    def repair(tool_name: str, args: Any, error: str) -> dict:
        """模拟模型根据校验错误重生成参数（把非法代码改成 600519）。"""
        retry_calls.append((tool_name, error))
        return {"stock_code": "600519", "report_period": "2026Q3", "metrics": ["operate_income"]}

    result = asyncio.run(
        executor.execute(
            "query_financial_db", bad_args, intent="metric_lookup", trace_id="tr-schema", args_retry_fn=repair
        )
    )
    assert result.ok is True and result.data["rows"][0]["value"] == pytest.approx(
        _fixture_metric("600519", "2026Q3", "operate_income")
    )
    assert len(retry_calls) == 1
    assert retry_calls[0][0] == "query_financial_db" and "stock_code" in retry_calls[0][1]
    # 最终留痕为成功（ok）
    assert _tool_calls(db_path)[-1]["status"] == "ok"


def test_schema_error_without_repair_or_after_retry_returns_schema_error(seeded) -> None:
    """无重试函数 → 直接 schema_error；重试仍非法时只重试 1 次（红线 5：重试 ≤1 次）。"""
    executor, db_path, _ = seeded
    bad_args = {"stock_code": "12345X", "report_period": "2026Q3"}

    direct = asyncio.run(
        executor.execute("query_financial_db", bad_args, intent="metric_lookup", trace_id="tr-s1")
    )
    assert direct.ok is False and direct.status == STATUS_SCHEMA_ERROR
    assert "schema_error" in (direct.error or "") and "stock_code" in (direct.error or "")

    retry_count = {"n": 0}

    def still_bad(tool_name: str, args: Any, error: str) -> dict:
        """始终返回非法参数：验证 schema 重试上限为 1。"""
        retry_count["n"] += 1
        return {"stock_code": "BAD", "report_period": "2026Q3"}

    again = asyncio.run(
        executor.execute(
            "query_financial_db", bad_args, intent="metric_lookup", trace_id="tr-s2", args_retry_fn=still_bad
        )
    )
    assert again.ok is False and again.status == STATUS_SCHEMA_ERROR
    assert retry_count["n"] == 1  # 只重试 1 次
    calls = _tool_calls(db_path)
    assert [call["status"] for call in calls] == ["schema_error", "schema_error"]



def test_budget_circuit_breaker_global_and_per_tool(seeded) -> None:
    """S2-infra.md §4.5 步骤 3 / 红线 5：单轮最大 5 次熔断（tool_budget_exceeded）；单工具上限同样生效。"""
    executor, db_path, _ = seeded
    budget = executor.new_turn_budget()
    assert isinstance(budget, ToolBudget) and budget.remaining() == 5
    for index in range(5):
        result = asyncio.run(
            executor.execute(
                "calculate_metric",
                {"kind": "debt_ratio", "values": {"total_assets": 100 + index, "total_liabilities": 50}},
                intent="metric_lookup",
                budget=budget,
            )
        )
        assert result.ok is True, result.error
    assert budget.remaining() == 0

    exceeded = asyncio.run(
        executor.execute(
            "calculate_metric",
            {"kind": "debt_ratio", "values": {"total_assets": 100, "total_liabilities": 50}},
            intent="metric_lookup",
            budget=budget,
            trace_id="tr-budget",
        )
    )
    assert exceeded.ok is False and exceeded.status == STATUS_BUDGET_EXCEEDED
    assert "tool_budget_exceeded" in (exceeded.error or "")
    assert _tool_calls(db_path)[-1]["status"] == "budget_exceeded"

    # 单工具上限：max_calls_per_turn=1 时同一工具第 2 次被熔断
    registry = ToolRegistry(allowed_tools={"metric_lookup": ("once_tool",)})
    registry.register(
        ToolSpec(
            name="once_tool",
            description="测试用单工具上限",
            parameters={"type": "object"},
            allowed_intents=("metric_lookup",),
            max_calls_per_turn=1,
            timeout_s=1.0,
        ),
        lambda args, ctx: ToolPayload(data={"v": 1}, source="规则"),
    )
    custom = SafeToolExecutor(registry=registry, context=executor.context, backoff_base_s=0, sleep=_no_sleep)
    custom_budget = custom.new_turn_budget()
    assert asyncio.run(custom.execute("once_tool", {}, intent="metric_lookup", budget=custom_budget)).ok is True
    second = asyncio.run(custom.execute("once_tool", {}, intent="metric_lookup", budget=custom_budget))
    assert second.ok is False and second.status == STATUS_BUDGET_EXCEEDED


def test_timeout_retries_once_and_degrades(tmp_path: Path) -> None:
    """S2-infra.md §4.5 步骤 4：`asyncio.wait_for` 超时 → 退避重试 1 次 → 仍失败 → degraded（status=timeout）+ 留痕。"""
    db_path = tmp_path / "timeout.sqlite"
    sqlite_db.init_schema(db_path)
    invocations: list[int] = []

    async def slow_handler(args: Any, ctx: ToolContext) -> ToolPayload:
        """必定超时的 handler（0.05s > 0.01s 超时）。"""
        invocations.append(1)
        await asyncio.sleep(0.05)
        return ToolPayload(data={"ok": True}, source="规则")

    registry = ToolRegistry(allowed_tools={"metric_lookup": ("slow_tool",)})
    registry.register(
        ToolSpec(
            name="slow_tool",
            description="测试超时",
            parameters={"type": "object"},
            allowed_intents=("metric_lookup",),
            timeout_s=0.01,
            max_calls_per_turn=5,
        ),
        slow_handler,
    )
    executor = SafeToolExecutor(
        registry=registry,
        context=ToolContext(db_path=db_path),
        backoff_base_s=0,
        timeout_retries=1,
        sleep=_no_sleep,
    )
    result = asyncio.run(executor.execute("slow_tool", {}, intent="metric_lookup", trace_id="tr-timeout"))
    assert result.ok is False and result.status == STATUS_TIMEOUT and result.degraded is True
    assert result.source == "降级" and "tool_timeout" in (result.error or "")
    assert len(invocations) == 2  # 首次 + 超时重试 1 次
    calls = _tool_calls(db_path)
    assert len(calls) == 1 and calls[0]["status"] == "timeout" and calls[0]["trace_id"] == "tr-timeout"



def test_cache_hit_marks_source_cache(seeded) -> None:
    """S2-infra.md §4.5 步骤 5 / T2-03：相同参数第二次调用命中缓存（source="缓存"、cached=True），仍全量留痕。"""
    executor, db_path, _ = seeded
    args = {"stock_code": "600519", "report_period": "2026Q3", "metrics": ["operate_income"]}
    first = asyncio.run(executor.execute("query_financial_db", args, intent="metric_lookup"))
    second = asyncio.run(executor.execute("query_financial_db", args, intent="metric_lookup"))
    assert first.ok is True and first.cached is False and first.source == "SQLite"
    assert second.ok is True and second.cached is True and second.source == "缓存"
    assert second.data == first.data
    # 两次调用都写 tool_calls（缓存命中也要留痕）
    assert [call["status"] for call in _tool_calls(db_path)] == ["ok", "ok"]


def test_calculate_metric_variants_and_errors(seeded) -> None:
    """红线 4：同比/环比/资产负债率/毛利率全部走代码执行器；除零 → tool_error；缺参 → schema_error。"""
    executor, _, _ = seeded

    def run(kind: str, values: dict, args_retry_fn=None):
        return asyncio.run(
            executor.execute(
                "calculate_metric",
                {"kind": kind, "values": values},
                intent="metric_lookup",
                args_retry_fn=args_retry_fn,
            )
        )

    debt = run("debt_ratio", {"total_assets": 10000, "total_liabilities": 8500})
    assert debt.ok is True and debt.source == "计算工具"
    assert debt.data["value"] == pytest.approx(85.0) and debt.data["unit"] == "%"

    yoy = run("yoy", {"current": 110, "previous": 100})
    assert yoy.data["value"] == pytest.approx(10.0)
    qoq = run("qoq", {"current": 90, "previous": 100})
    assert qoq.data["value"] == pytest.approx(-10.0)

    margin = run("margin", {"revenue": 100, "cost": 40})
    assert margin.data["value"] == pytest.approx(60.0)
    margin_gp = run("margin", {"revenue": 100, "gross_profit": 50})
    assert margin_gp.data["value"] == pytest.approx(50.0)

    # 分母为 0 → 业务错误 ToolExecutionError（不重试，status=error，带 tool_error）
    zero = run("debt_ratio", {"total_assets": 0, "total_liabilities": 8500})
    assert zero.ok is False and zero.status == STATUS_ERROR and "tool_error" in (zero.error or "")
    # 缺少必需键 → Pydantic 校验失败 → schema_error
    missing = run("yoy", {"current": 110})
    assert missing.ok is False and missing.status == STATUS_SCHEMA_ERROR
    assert "previous" in (missing.error or "")


def test_fetch_market_sentiment_reads_news_items_with_windows(seeded) -> None:
    """工具 3：读 `news_items`（T1-10 起不再读 mock JSON）；window 累计过滤；auto 场景按负债率；未知标降级；缓存命中。"""
    executor, db_path, _ = seeded

    # 600606（地产，fixture 真实负债率 > 80%）→ auto 判 high_risk，带 high_debt 标记
    high = asyncio.run(
        executor.execute(
            "fetch_market_sentiment",
            {"stock_code": "600606", "window": "30d"},
            intent="sentiment_analysis",
        )
    )
    assert high.ok is True and high.source == "SQLite" and high.degraded is False
    assert high.data["scenario"] == "high_risk" and "high_debt" in high.data["risk_flags"]
    assert high.data["items"] and all(item["title"] for item in high.data["items"])
    assert all(item["source"] for item in high.data["items"])
    assert high.data["sources"]  # 含 source（g03 断言）
    assert all(item["window"] in {"1d", "7d", "30d"} for item in high.data["items"])

    # window 是累计语义：1d ⊆ 7d ⊆ 30d，且 7d 里只出现 1d/7d 两个桶
    week = asyncio.run(
        executor.execute(
            "fetch_market_sentiment",
            {"stock_code": "600606", "window": "7d"},
            intent="sentiment_analysis",
        )
    )
    day = asyncio.run(
        executor.execute(
            "fetch_market_sentiment",
            {"stock_code": "600606", "window": "1d"},
            intent="sentiment_analysis",
        )
    )
    assert len(day.data["items"]) <= len(week.data["items"]) <= len(high.data["items"])
    assert {item["window"] for item in week.data["items"]} <= {"1d", "7d"}

    # 600519（负债率 < 80%）→ normal；同参数第二次命中缓存（TTL 60s）
    normal = asyncio.run(
        executor.execute(
            "fetch_market_sentiment",
            {"stock_code": "600519", "window": "30d"},
            intent="sentiment_analysis",
        )
    )
    assert normal.ok is True and normal.data["scenario"] == "normal" and normal.data["risk_flags"] == []
    cached = asyncio.run(
        executor.execute(
            "fetch_market_sentiment",
            {"stock_code": "600519", "window": "30d"},
            intent="sentiment_analysis",
        )
    )
    assert cached.cached is True and cached.source == "缓存"

    # 显式指定 normal 覆盖 auto 判定
    explicit = SafeToolExecutor(
        context=ToolContext(db_path=db_path, sentiment_scenario="normal"), backoff_base_s=0, sleep=_no_sleep
    )
    try:
        forced = asyncio.run(
            explicit.execute(
                "fetch_market_sentiment",
                {"stock_code": "600606", "window": "30d"},
                intent="sentiment_analysis",
            )
        )
        assert forced.ok is True and forced.data["scenario"] == "normal"
    finally:
        explicit.close()

    # 红线 10：fixture 里没有该标的的同步新闻（000001）→ 降级空数据（ok=True + degraded=True + source=降级）
    unknown = asyncio.run(
        executor.execute(
            "fetch_market_sentiment",
            {"stock_code": "000001", "window": "1d"},
            intent="sentiment_analysis",
        )
    )
    assert unknown.ok is True and unknown.degraded is True and unknown.source == "降级"
    assert unknown.data["items"] == [] and unknown.data["note"]



def test_search_financial_docs_with_stub_retriever(seeded) -> None:
    """工具 2：Hybrid RAG 包装（DI-001 槽位透传、citation/rag_hit 对齐、降级标记 source=降级）。"""
    _, db_path, _ = seeded

    class StubRetriever:
        """测试替身：返回预设 RetrievalResult，并记录收到的槽位参数。"""

        def __init__(self, result: RetrievalResult) -> None:
            self.result = result
            self.calls: list[dict[str, Any]] = []

        def retrieve(self, query: str, *, stock_code=None, report_period=None, top_k: int = 5):
            self.calls.append(
                {"query": query, "stock_code": stock_code, "report_period": report_period, "top_k": top_k}
            )
            return self.result

    candidate = Candidate(
        chunk_id="c1",
        doc_id="d1",
        text="报告期末资产负债率为 85.0%，存在较高偿债压力。",
        stock_code="300750",
        report_period="2026Q3",
        section="风险提示",
        page=1,
        source_file="300750_2026Q3_report.xlsx",
        rerank_score=0.88,
    )
    citation = Citation(
        id=1,
        source="300750_2026Q3_report.xlsx",
        page=1,
        section="风险提示",
        snippet="报告期末资产负债率为 85.0%",
        score=0.88,
        chunk_id="c1",
    )
    ok_result = RetrievalResult(
        query="资产负债率",
        search_query="资产负债率 300750",
        chunks=[candidate],
        citations=[citation],
        rag_hit=True,
        degraded=False,
        debug={"top_score": 0.88, "rerank_hits": 1, "bm25_hits": 1, "vector_hits": 1},
    )
    stub = StubRetriever(ok_result)
    executor = SafeToolExecutor(
        context=ToolContext(db_path=db_path, retriever=stub),
        backoff_base_s=0,
        sleep=_no_sleep,
    )
    result = asyncio.run(
        executor.execute(
            "search_financial_docs",
            {"query": "资产负债率", "stock_code": "300750", "report_period": "2026Q3", "top_k": 5},
            intent="fundamental_analysis",
        )
    )
    assert result.ok is True and result.source == "RAG" and result.degraded is False
    assert result.confidence == pytest.approx(0.88)
    assert result.data["rag_hit"] is True
    assert result.data["citations"][0]["type"] == "citation"
    assert result.data["citations"][0]["id"] == 1
    assert result.data["chunks"][0]["chunk_id"] == "c1"
    # DI-001：槽位有值必带过滤（透传给 retriever）
    assert stub.calls[0] == {
        "query": "资产负债率",
        "stock_code": "300750",
        "report_period": "2026Q3",
        "top_k": 5,
    }

    # 降级结果 → source 标 "降级"（红线 10）
    degraded_result = RetrievalResult(
        query="资产负债率",
        search_query="资产负债率",
        chunks=[],
        citations=[],
        rag_hit=False,
        degraded=True,
        fallback_message="知识库未找到相关依据（已降级）",
        debug={"degraded_reasons": ["qdrant_unavailable"], "top_score": 0.0},
    )
    degraded_executor = SafeToolExecutor(
        context=ToolContext(db_path=db_path, retriever=StubRetriever(degraded_result)),
        backoff_base_s=0,
        sleep=_no_sleep,
    )
    degraded = asyncio.run(
        degraded_executor.execute(
            "search_financial_docs", {"query": "资产负债率"}, intent="fundamental_analysis"
        )
    )
    assert degraded.ok is True and degraded.degraded is True and degraded.source == "降级"
    assert degraded.data["rag_hit"] is False and degraded.data["fallback_message"]
    assert degraded.confidence == 0.0


def test_ask_clarify_returns_structured_question(seeded) -> None:
    """工具 5：ask_clarify 返回结构化 {question, options}（unknown 意图也允许）。"""
    executor, _, _ = seeded
    result = asyncio.run(
        executor.execute(
            "ask_clarify",
            {"question": "请确认报告期", "options": ["2026Q2", "2026Q3"]},
            intent="unknown",
        )
    )
    assert result.ok is True and result.source == "规则"
    assert result.data == {"question": "请确认报告期", "options": ["2026Q2", "2026Q3"]}


def test_sentiment_without_news_table_degrades_to_tool_unavailable(tmp_path: Path) -> None:
    """红线 10：库里读不到新闻（无库 / 无表）→ 工具返回 ok=False + tool_unavailable（不裸 500）。"""
    import sqlite3

    # 造一个没有 news_items 表的库：读新闻会抛 SqliteDbError → 工具转 ToolUnavailableError
    broken_db = tmp_path / "broken.sqlite"
    conn = sqlite3.connect(broken_db)
    try:
        conn.execute("CREATE TABLE unrelated (x INTEGER)")
        conn.commit()
    finally:
        conn.close()
    executor = SafeToolExecutor(context=ToolContext(db_path=broken_db), backoff_base_s=0, sleep=_no_sleep)
    result = asyncio.run(
        executor.execute(
            "fetch_market_sentiment",
            {"stock_code": "600606", "window": "7d"},
            intent="sentiment_analysis",
            trace_id="tr-missing",
        )
    )
    assert result.ok is False and result.status == STATUS_ERROR
    assert "tool_unavailable" in (result.error or "")

