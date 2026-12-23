"""T0-06 验证：schemas.py 字段与契约对齐、正则校验、SSE 判别联合。"""

from __future__ import annotations

import pytest
from pydantic import TypeAdapter, ValidationError

from app import schemas

# S3-vertical-slice.md §3.1 的 26 个 GraphState 字段（逐字对照；多一个/少一个都说明偏离契约）
GRAPH_STATE_FIELDS = {
    "trace_id", "thread_id", "user_id", "request_id", "query", "rewritten_query", "history",
    "summary", "profile", "intent", "slots", "confidence", "need_clarify", "clarify_question",
    "tasks", "financial_evidence", "sentiment_evidence", "evidence", "draft", "final_answer",
    "citations", "risk", "approval", "errors", "degraded", "usage",
}


def test_graph_state_fields_match_design() -> None:
    """GraphState 字段集合 == S3-vertical-slice.md §3.1（26 个）：防后续加字段忘同步设计契约。"""
    assert set(schemas.GraphState.__annotations__) == GRAPH_STATE_FIELDS


def test_stock_code_and_report_period_patterns() -> None:
    """红线 2：股票代码 `^\\d{6}$`、报告期 `^\\d{4}(Q[1-4]|H1|FY)$`；合法值通过，近似/越界值拒绝。"""
    stock = TypeAdapter(schemas.StockCode)
    period = TypeAdapter(schemas.ReportPeriod)

    assert stock.validate_python("600519") == "600519"
    # 非法：含字母、位数不足/超长、纯字母、带尾随空格（^...$ 全串匹配）
    for bad in ("12345X", "60051", "6005190", "abc123", "600519 "):
        with pytest.raises(ValidationError):
            stock.validate_python(bad)

    for good in ("2026Q3", "2026Q4", "2026H1", "2026FY"):
        assert period.validate_python(good) == good
    # 非法：季度越界（Q5）、缺世纪（26Q3）、格式错误（2026-Q3）、尾随空格、非法半年（H2）
    for bad in ("2026Q5", "26Q3", "2026-Q3", "2026Q3 ", "2026H2"):
        with pytest.raises(ValidationError):
            period.validate_python(bad)


def test_chat_and_resume_requests() -> None:
    """contracts.md §7.1 `/api/chat` 与 `/api/chat/resume`：必填/长度校验 + decision 枚举只允许 approve/reject。"""
    req = schemas.ChatRequest(
        request_id="req-1", thread_id="thread-1", user_id="u-1", query="贵州茅台 2026Q3 营业收入多少",
    )
    assert req.query.startswith("贵州茅台")

    # query 为空 → 4001 参数非法（由 Pydantic 拦截）
    with pytest.raises(ValidationError):
        schemas.ChatRequest(request_id="r", thread_id="t", user_id="u", query="")

    resume = schemas.ChatResumeRequest(
        thread_id="t-1", action_id="act_1", decision="approve", idempotency_key="idem-1",
    )
    assert resume.decision == "approve"
    # decision 只能 approve/reject；其它值必须被拒（防止前端传错导致状态机乱走）
    with pytest.raises(ValidationError):
        schemas.ChatResumeRequest(thread_id="t", action_id="a", decision="maybe", idempotency_key="k")


def test_feedback_and_upload_models() -> None:
    """contracts.md §7.1 feedback（rating 仅 up/down）与 upload（multipart 字段走红线 2 正则 + 响应字段逐字对齐）。"""
    feedback = schemas.FeedbackRequest(trace_id="tr-1", rating="down", comment="数字不一致")
    assert feedback.rating == "down"
    with pytest.raises(ValidationError):
        schemas.FeedbackRequest(trace_id="tr-1", rating="meh")

    form = schemas.UploadForm(stock_code="600519", report_period="2026Q3")
    assert form.task_id is None  # task_id 可选，缺省由服务端生成
    # 非法股票代码（红线 2）必须被 UploadForm 拦截
    with pytest.raises(ValidationError):
        schemas.UploadForm(stock_code="12345X", report_period="2026Q3")

    response = schemas.UploadResponse(
        task_id="task-1", doc_id="doc-1", version=1, chunks=3, skipped_duplicate=False,
    )
    # 响应字段名与 contracts.md §7.1 完全一致（不多不少）
    assert response.model_dump() == {
        "task_id": "task-1", "doc_id": "doc-1", "version": 1, "chunks": 3, "skipped_duplicate": False,
    }


def test_error_and_healthz_models() -> None:
    """contracts.md §7.1：错误体固定 `{code, message, trace_id}`；`/healthz` 固定 `{status, qdrant, sqlite, model}`。"""
    error = schemas.ErrorResponse(code="4002", message="输入被 Guardrail 拦截", trace_id="tr-1")
    assert set(error.model_dump()) == {"code", "message", "trace_id"}
    health = schemas.HealthzResponse(status="ok", qdrant="local", sqlite="ok", model="deepseek-flash")
    assert set(health.model_dump()) == {"status", "qdrant", "sqlite", "model"}


def test_sse_event_union_discriminates_by_type() -> None:
    """contracts.md §7.2：8 类 SSE 事件按 `type` 判别联合解析；未知 type 必须报错（S3 序列化 / S9 前端消费依赖）。"""
    adapter = TypeAdapter(schemas.SSEEvent)

    token = adapter.validate_python({"type": "token", "content": "你好"})
    assert isinstance(token, schemas.SSETokenEvent)

    done = adapter.validate_python(
        {
            "type": "done",
            "citations": [{"id": 1, "source": "600519_2026Q3_report.pdf"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            "elapsed_ms": 100,
            "degraded": False,
        }
    )
    assert isinstance(done, schemas.SSEDoneEvent)
    assert done.usage.prompt_tokens == 10  # 嵌套 Usage 模型也被正确解析

    blocked = adapter.validate_python(
        {"type": "guardrail_blocked", "reason": "compliance_blacklist", "retract": True}
    )
    assert isinstance(blocked, schemas.SSEGuardrailBlockedEvent)

    interrupt = adapter.validate_python(
        {"type": "interrupt", "reason": "资产负债率 85% 超过安全阈值 80%", "risk_type": "high_debt",
         "thread_id": "t-1", "action_id": "act_1"}
    )
    assert isinstance(interrupt, schemas.SSEInterruptEvent)

    trace = adapter.validate_python(
        {"type": "trace", "trace_id": "tr-1", "node": "financial_agent", "status": "done",
         "model": "deepseek-flash", "source": "SQLite精确直出", "latency_ms": 120, "tokens": 350,
         "prefix_hash": "a1b2"}
    )
    assert isinstance(trace, schemas.SSETraceEvent)

    # 未知 type：判别联合必须拒绝（防止前后端事件名漂移后静默通过）
    with pytest.raises(ValidationError):
        adapter.validate_python({"type": "unknown"})
