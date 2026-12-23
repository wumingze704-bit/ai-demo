"""请求/响应模型 + GraphState（契约：design/docs/contracts.md §7.1/§7.2、S3-vertical-slice.md §3.1）。

字段名与契约逐字对齐：
- HTTP 9 个接口的请求/响应（contracts.md §7.1）与错误码（`{code, message, trace_id}`）；
- SSE 8 类事件（contracts.md §7.2）：state / trace / citation / interrupt / guardrail_blocked / token / done / error；
- `GraphState`（S3-vertical-slice.md §3.1）字段名、注释一致。

输入校验正则（红线 2）：股票代码 `^\\d{6}$`、报告期 `^\\d{4}(Q[1-4]|H1|FY)$`。
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, TypedDict, Union

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

# ---------------------------------------------------------------------------
# 校验正则（红线 2：入参必须先过 Pydantic 正则）
# ---------------------------------------------------------------------------
# 股票代码固定 6 位数字（如 600519 / 300750）；用 ^...$ 全串匹配，防止 "600519abc" 混入
STOCK_CODE_PATTERN = r"^\d{6}$"
# 报告期格式：年 + 季度/半年/全年（如 2026Q3、2026H1、2026FY）；与 contracts.md 的 report_period 口径一致
REPORT_PERIOD_PATTERN = r"^\d{4}(Q[1-4]|H1|FY)$"

# 正则类型别名：S2 工具参数 / S3 路由可直接复用，避免各处手写正则漂移
StockCode = Annotated[str, StringConstraints(pattern=STOCK_CODE_PATTERN)]
ReportPeriod = Annotated[str, StringConstraints(pattern=REPORT_PERIOD_PATTERN)]

# contracts.md §7.1 `/api/chat/resume` 的 decision 取值：只允许 approve / reject（其它值 4001）
Decision = Literal["approve", "reject"]
# contracts.md §7.1 `/api/feedback` 的 rating 取值：up / down
FeedbackRating = Literal["up", "down"]
# contracts.md §7.2 `state` 事件的状态机取值（init→thinking→streaming→done / interrupted / blocked / error）
SSEState = Literal["init", "thinking", "streaming", "done", "interrupted", "blocked", "error"]
# contracts.md §7.1 错误码：4001 参数非法 / 4002 Guardrail 拦截 / 4003 幂等冲突 / 4004 不存在或越权 / 4290 限流 / 5001 模型 / 5002 检索
ErrorCode = Literal["4001", "4002", "4003", "4004", "4290", "5001", "5002"]


# ---------------------------------------------------------------------------
# GraphState（S3-vertical-slice.md §3.1，字段逐字对齐；LangGraph StateGraph 使用）
# ---------------------------------------------------------------------------
class GraphState(TypedDict, total=False):
    """LangGraph 状态机的共享状态（S3-vertical-slice.md §3.1）。

    `total=False`：各节点只返回自己负责的增量字段（LangGraph 合并更新），
    因此所有键都是可选的；字段名与注释逐字对齐 S3-vertical-slice.md §3.1，修改须走 DI 流程。
    """

    trace_id: str                    # 全链路 trace_id（红线 8：透传 header/state/日志/LLM/工具/DB）
    thread_id: str                   # 会话 id（checkpointer / 短期记忆按它取）
    user_id: str                     # 用户 id（红线 9：memory/messages/feedback 按 user_id 隔离）
    request_id: str                  # chat 请求幂等键（S2-infra.md §4.10）
    query: str                       # 用户原始输入
    rewritten_query: str             # 改写后（完整语境）
    history: list[dict]              # 最近 5 轮原文
    summary: str                     # 短期摘要
    profile: dict                    # 长期画像（精简）
    intent: str                      # 9 类意图之一（S4-intent-memory-context.md）
    slots: dict                      # {stock_code, report_period, time_range, metrics, stock_codes}
    confidence: float                # 意图置信度；< 0.75 走 clarify（S4-intent-memory-context.md §4.1）
    need_clarify: bool               # 是否进入 clarify 节点
    clarify_question: str            # 澄清问题（ask_clarify 工具生成）
    tasks: list[dict]                # supervisor 拆出的子任务
    financial_evidence: dict         # {rows, citations, metrics_calc, confidence, degraded}
    sentiment_evidence: dict         # {items, sources, confidence, degraded}
    evidence: dict                   # 汇总后的证据（含 citation_ids）
    draft: str                       # Chief 生成的草稿
    final_answer: str                # 通过 Harness 的最终答案
    citations: list[dict]            # 引用列表（[citation:n] 与前端弹窗对应）
    risk: dict                       # {risk_type, reason, need_hitl}（risk_check 节点写）
    approval: dict                   # {action_id, status}（HITL 审批状态，approvals 表幂等）
    errors: list[dict]               # 节点错误收集（含降级原因，供 trace/安全话术用）
    degraded: bool                   # 是否走了降级路径（红线 10：done.degraded 同步标注）
    usage: dict                      # {prompt_tokens, completion_tokens}


# ---------------------------------------------------------------------------
# 通用 / 错误（contracts.md §7.1）
# ---------------------------------------------------------------------------
class ErrorResponse(BaseModel):
    """统一错误体：`{code, message, trace_id}`（contracts.md §7.1 错误码；S3 的路由异常处理器统一返回它）。"""

    code: str        # 错误码字符串，见 ErrorCode（4001/4002/.../5002）
    message: str     # 面向用户/开发者的可读说明（不含密钥、不落完整 prompt）
    trace_id: str    # 便于按 trace 回放排障（红线 8）


class HealthzResponse(BaseModel):
    """`GET /healthz` → `{status, qdrant, sqlite, model}`。"""

    status: str      # 整体状态（ok / degraded）
    qdrant: str      # 向量库状态（local / remote / 降级原因）
    sqlite: str      # 结构化库状态（可读 / 不可达）
    model: str       # 当前模型配置摘要（deepseek-flash / deepseek-v4-pro）


# ---------------------------------------------------------------------------
# 请求 / 响应（contracts.md §7.1）
# ---------------------------------------------------------------------------
class ChatRequest(BaseModel):
    """`POST /api/chat` 请求体。"""

    request_id: str = Field(min_length=1, max_length=128)   # 幂等键：同一 request_id 重放走缓存/409（S2-infra.md §4.10）
    thread_id: str = Field(min_length=1, max_length=128)    # 会话 id（checkpointer + 短期记忆维度）
    user_id: str = Field(min_length=1, max_length=128)      # 用户 id（红线 9：数据隔离按它过滤）
    query: str = Field(min_length=1, max_length=4000)       # 用户输入；空串 4001，超长由 Input Guardrail 处理


class ChatResumeRequest(BaseModel):
    """`POST /api/chat/resume` 请求体（HITL 恢复，幂等）。"""

    thread_id: str = Field(min_length=1, max_length=128)          # 被 interrupt 挂起的会话
    action_id: str = Field(min_length=1, max_length=128)          # interrupt 事件里下发的 action_id（approvals PK）
    decision: Decision                                            # approve / reject（其它值 4001）
    idempotency_key: str = Field(min_length=1, max_length=128)    # 重复点击/重试同一 key 不重复推进状态机（S2-infra.md §4.10）


class UploadForm(BaseModel):
    """`POST /api/upload` 的 multipart 文本字段（文件字段 `file` 由路由单独接收）。"""

    stock_code: StockCode        # 红线 2 正则校验（^\\d{6}$）
    report_period: ReportPeriod  # 报告期正则校验（^\\d{4}(Q[1-4]|H1|FY)$）
    task_id: str | None = None   # 可选：外部传入的任务 id；缺省由服务端生成（ingest_tasks 幂等）


class UploadResponse(BaseModel):
    """`POST /api/upload` → `{task_id, doc_id, version, chunks, skipped_duplicate}`。"""

    task_id: str             # 入库任务 id（ingest_tasks.task_id）
    doc_id: str              # 文档 id（documents.doc_id）
    version: int             # 版本号（同 doc_id 递增；旧版本 active=false）
    chunks: int              # 切分后的 chunk 数
    skipped_duplicate: bool  # 内容指纹相同 → 幂等跳过（S1-rag.md §4.4 离线步骤 5）


class FeedbackRequest(BaseModel):
    """`POST /api/feedback` 请求体。"""

    trace_id: str = Field(min_length=1, max_length=128)           # 反馈对应的链路 trace（写 feedback 表）
    rating: FeedbackRating                                        # up / down（其它值 4001）
    comment: str | None = Field(default=None, max_length=2000)   # 可选文字反馈（badcase 归类来源）


class FeedbackResponse(BaseModel):
    """`POST /api/feedback` → `{ok}`。"""

    ok: bool = True


class MetricsSummaryResponse(BaseModel):
    """`GET /api/metrics/summary` 响应：字段在 S2/S3 按 `S2-infra.md §4.8` 指标表补齐。"""

    # extra="allow"：指标字段尚未在 S0 定稿（S2/S3 按 S2-infra.md §4.8 补齐），先允许动态字段，避免提前写死口径
    model_config = ConfigDict(extra="allow")


class ThreadCreateRequest(BaseModel):
    """`POST /api/threads` 请求体。"""

    user_id: str = Field(min_length=1, max_length=128)      # 会话归属用户
    title: str | None = Field(default=None, max_length=200) # 可选标题；缺省由服务端生成


class ThreadCreateResponse(BaseModel):
    """`POST /api/threads` → `{thread_id}`。"""

    thread_id: str


# ---------------------------------------------------------------------------
# 轨迹 / 会话（contracts.md §7.1）
# ---------------------------------------------------------------------------
class TraceEventRow(BaseModel):
    """`trace_events` 表一行（contracts.md §5.1）；`GET /api/trace/{trace_id}` 的 events 元素。

    `from_attributes=True`：S2 的 tracing 层可直接把 sqlite3.Row / ORM 对象转成该模型；
    `extra="allow"`：后续新增埋点字段（如 payload_summary）不用改模型即可透出。
    """

    model_config = ConfigDict(extra="allow", from_attributes=True)

    id: int | None = None            # 自增主键（回放排序用）
    trace_id: str                    # 所属链路
    thread_id: str | None = None     # 所属会话
    node: str | None = None          # 节点名（如 financial_agent / router）
    event: str | None = None         # 事件类型（start / done / error ...）
    model: str | None = None         # 使用的模型名（deepseek-flash / deepseek-v4-pro）
    latency_ms: int | None = None    # 节点耗时（毫秒）
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    retry: int | None = None         # 重试次数
    error: str | None = None         # 失败原因摘要（不含密钥/完整 prompt）
    created_at: str | None = None    # 记录时间（ISO8601 字符串）


class TraceResponse(BaseModel):
    """`GET /api/trace/{trace_id}` → `{trace_id, events: [...]}`。"""

    trace_id: str
    events: list[TraceEventRow]


class MessageRow(BaseModel):
    """`messages` 表一行（contracts.md §5.1）；历史会话分页返回的消息模型。"""

    model_config = ConfigDict(extra="allow", from_attributes=True)

    id: int                          # 消息主键（分页游标：next_cursor 用它）
    thread_id: str
    user_id: str                     # 红线 9：查询必须已按 user_id 过滤后再返回
    role: str                        # user / assistant / system
    content: str
    tokens: int | None = None        # 该条消息 token 数（用于 avg_tokens 统计）
    compressed: bool = False         # 是否已被短期摘要压缩（S4-intent-memory-context.md §4.2；原文保留审计）
    created_at: str | None = None


class MessagesResponse(BaseModel):
    """`GET /api/threads/{thread_id}/messages` → 消息列表（分页，不一次全查）。"""

    thread_id: str
    messages: list[MessageRow] = Field(default_factory=list)
    has_more: bool = False           # 是否还有更早消息（前端滚动加载）
    next_cursor: str | None = None   # 下一页游标（取当前页最早一条 id；无更多为 None）


# ---------------------------------------------------------------------------
# SSE 事件（contracts.md §7.2；`data: <JSON>\n\n`，统一带 `type`）
# 事件顺序：state → trace* → (citation | interrupt | guardrail_blocked)* → token* → done | error
# ---------------------------------------------------------------------------
class Usage(BaseModel):
    """`done` 事件里的 token 用量（对应 trace_events.prompt_tokens / completion_tokens 汇总）。"""

    prompt_tokens: int = 0
    completion_tokens: int = 0


class SSEStateEvent(BaseModel):
    """状态机推进事件（前端据此切换 loading / streaming / 完成态）。"""

    type: Literal["state"] = "state"   # 判别字段：前端按 type 分发
    state: SSEState                    # init / thinking / streaming / done / interrupted / blocked / error


class SSETraceEvent(BaseModel):
    """节点级埋点事件（前端右栏 trace 看板实时消费；红线 8 要求必须实时推）。"""

    type: Literal["trace"] = "trace"
    trace_id: str
    node: str                            # 节点名（router / financial_agent / chief_analyst ...）
    status: str                          # start / done / error / skipped
    model: str | None = None             # 该节点用到的模型
    source: str | None = None            # 缓存 / SQLite / RAG / Mock / 降级（数据来源，降级时必标）
    latency_ms: int | None = None        # 节点耗时
    tokens: int | None = None            # 该节点消耗的 token
    prefix_hash: str | None = None       # 静态前缀 hash（红线 11：验证 Prompt Cache 命中）


class SSECitationEvent(BaseModel):
    """引用溯源事件（前端弹窗展示 source/page/section/snippet/score，与正文 `[citation:n]` 对应）。"""

    type: Literal["citation"] = "citation"
    id: int                              # citation_id（正文里的 n）
    source: str                          # 来源文件名（如 600519_2026Q3_report.pdf）
    page: int | None = None              # 页码（PDF 类来源）
    section: str | None = None           # 章节标题
    snippet: str | None = None           # 摘要片段（≤200 字，S1-rag.md §4.4 在线步骤 7）
    score: float | None = None           # Rerank 分数（阈值 ≥0.35 才保留）


class SSEInterruptEvent(BaseModel):
    """HITL 挂起事件：前端弹确认框，用户 decision 后调 `POST /api/chat/resume`（带 action_id + idempotency_key）。"""

    type: Literal["interrupt"] = "interrupt"
    reason: str          # 挂起原因（如“资产负债率 85% 超过安全阈值 80%”）
    risk_type: str       # 风险类型（如 high_debt / major_negative_news）
    thread_id: str       # 被挂起的会话（resume 时回传）
    action_id: str       # 审批动作 id（approvals.action_id；防止重复确认）


class SSEGuardrailBlockedEvent(BaseModel):
    """流式合规拦截事件（红线 7）：命中敏感/合规词表 → 停止生成 + 前端撤回已渲染内容。"""

    type: Literal["guardrail_blocked"] = "guardrail_blocked"
    reason: str                  # 拦截原因（如 compliance_blacklist）
    retract: bool = True         # 是否要求前端撤回已展示的正文（默认撤回，防已泄漏内容留存）


class SSETokenEvent(BaseModel):
    """正文增量事件（已过 stream_guard 的缓冲攒批 + 滑动窗口敏感词检测）。"""

    type: Literal["token"] = "token"
    content: str                 # 本次增量文本（一般 10–20 字，由 BUFFER_CHARS 控制）


class SSEDoneEvent(BaseModel):
    """流结束事件：带引用列表、token 用量、耗时与降级标记（红线 10 的 degraded 在此标注）。"""

    type: Literal["done"] = "done"
    citations: list[dict[str, Any]] = Field(default_factory=list)   # 与 citation 事件一致的引用清单
    usage: Usage = Field(default_factory=Usage)                     # token 用量
    elapsed_ms: int = 0                                             # 端到端耗时（毫秒，p95 指标来源）
    degraded: bool = False                                          # 是否走了降级路径（模型/Qdrant/Rerank/行情）


class SSEErrorEvent(BaseModel):
    """异常结束事件：code 对齐 contracts.md §7.1 错误码（4001/4002/.../5002）。"""

    type: Literal["error"] = "error"
    code: str
    message: str


# 判别联合：所有事件用 `type` 字段区分（前端 / S3 SSE 序列化 / 测试都用这个联合校验）。
# 事件顺序约定（contracts.md §7.2）：state → trace* → (citation | interrupt | guardrail_blocked)* → token* → done | error
SSEEvent = Annotated[
    Union[
        SSEStateEvent,
        SSETraceEvent,
        SSECitationEvent,
        SSEInterruptEvent,
        SSEGuardrailBlockedEvent,
        SSETokenEvent,
        SSEDoneEvent,
        SSEErrorEvent,
    ],
    Field(discriminator="type"),
]
