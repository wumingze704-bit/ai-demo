# S3 · 端到端流程、状态机与最小纵向链路

> 状态：⬜ 下一步 ｜ 对应代码：`main.py`、`agents/graph.py`、`agents/nodes.py`（最小集）、`evals/run_eval.py`（冒烟版）
> 契约：`contracts.md` §5.1、§5.3、§7、红线 4/7/8/9/10
> 必学目录：**开工前读完「第一遍 · 纵向链路速通」**，再看「S3 · 纵向链路与 LangGraph 基础」 ｜ 任务：`TASKS.md` → S3

---

## 1. 这个阶段要证明什么

一条真实请求能走完 **HTTP → 护栏 → 路由 → 工具 → 模型 → 合规 → SSE → 落库 → trace 回放**。本阶段只支持 `metric_lookup`，但每一层都是真的；S4–S6 在这条链路上加节点，不再重搭。

本文档同时是全图的"总装"设计：§二 是完整业务流程，§三 是完整状态机，3.3 起是本阶段要实现的最小子集。

## 2. 开工前先看

第一遍速通的 18 题读完后，重点再看：

| 题                                                                                                                                                                                                        | 看什么                            |
| --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------- |
| [05 Q9](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/05-ai-agent-basics/README.md#q9-什么是langgraph如何构建复杂agent工作流)                                                          | LangGraph 的图、状态、条件边      |
| [24 Q4](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/24-python-engineering/README.md#q4-fastapi-如何实现流式-sse-接口和-websocket-有何区别)                                           | FastAPI SSE 实现                  |
| [18 石头科技 Q1](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/18-big-tech-interview-questions/README.md#石头科技-q1langgraph-statecheckpoint-与-thread_id-如何设计中断后怎样准确恢复) | State、Checkpoint、thread_id 设计 |
| [23 Q14](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/23-agent-observability/README.md#q14-多-agent-系统的分布式追踪traceid-传递与关联)                                               | trace_id 怎么在各层传递           |

## 3. 设计

### §二 端到端业务流程（面试可逐步讲）

**前置**：所有接口带或生成 `trace_id`（`X-Trace-Id`），写入 state 与全部日志；请求开始时创建请求级预算和截止时间（3.7）。

1. **接入与保护**（S3）：中间件：`X-User-Id` 模拟鉴权 → 令牌桶限流 → `request_id` 幂等 → 长度校验（≤ 500 字）；新 `thread_id` 自动写入 `conversations`。
2. **输入护栏**（S3）：注入 / 越权词表拦截，命中推 `state(blocked)` + `error 4002`，不进模型。
3. **记忆加载**（S4）：最近 5 轮原文；超过 5 轮读摘要；复杂意图读长期画像，必要时向量召回。
4. **意图识别与路由**（S4）：规则 → 改写 → LLM 分类 → 置信度 ≥ 0.75 且槽位齐全才路由，否则 clarify；`metric_lookup` 走缓存 / SQLite 直出；`chitchat` / `out_of_scope` 走 `fixed_reply`；`advice_request` 以 `advice_mode` 进入分析流程。
5. **任务规划**（S5）：supervisor 按意图查表生成任务；`financial_agent` ∥ `sentiment_agent` 并行；`compare` 用 `Send` 按标的扇出（≤ `COMPARE_MAX_STOCKS`）。
6. **财报 Agent**（S5）：有界 ReAct 循环，模型自主选择 `query_financial_db` / `calculate_metric` / `search_financial_docs`；输出 `{claims, evidence_ids, confidence}`。
7. **舆情 Agent**（S5）：固定流程 `fetch_market_sentiment`（真实新闻 + 行情）→ 逐条打标 → 摘要。
8. **证据校验**（S5）：`evidence_check` 校验 schema / 数字来源 / citation / 置信度，失败的分支重跑 1 次，仍失败标 `degraded`。
9. **风控与人工卡点**（S6）：资产负债率超过所属行业阈值、新闻中出现重大利空等 → `interrupt()`，前端确认后 `POST /api/chat/resume`。
10. **Chief 综合**（S6）：生成结构化 `ChiefReport` 草稿，**不推给前端**。
11. **Harness 校验**（S6）：L1–L5；不过重写 1 次；仍不过 → 安全话术。
12. **流式输出**（S2 / S6）：通过校验的答案经 `stream_guard` 分批推送并追加免责声明；指标直出由模型直接流式（数字走占位符）。
13. **结束与落库**：`finalize` 写 `messages`、标记幂等完成、写 trace，异步更新记忆；推 `done`。
14. **离线评测**（S7）：`run_eval` 回归、badcase 归类。

### §三 LangGraph 状态机（全图）

#### §3.1 GraphState（`schemas.py`）

```python
import operator
from typing import Annotated, TypedDict

def merge_usage(a: dict, b: dict) -> dict:      # 并行分支 token 相加
    return {k: a.get(k, 0) + b.get(k, 0) for k in {*a, *b}}

def merge_by_key(a: dict, b: dict) -> dict:     # 按 key 合并各分支结果（后写覆盖同 key）
    return {**a, **b}

class GraphState(TypedDict, total=False):
    # --- 请求上下文 ---
    trace_id: str
    thread_id: str
    user_id: str
    request_id: str
    query: str                        # 用户原始输入
    rewritten_query: str              # 改写后（完整语境）
    # --- 记忆（S4） ---
    history: list[dict]               # 最近 5 轮原文
    summary: str                      # 短期摘要
    profile: dict                     # 长期画像（精简）
    # --- 意图（S4） ---
    intent: str
    slots: dict                       # {stock_code, report_period, time_range, metrics, stock_codes}
    slot_defaults: list[str]          # 本轮用默认值补齐的槽位（回答里要注明）
    confidence: float
    rule_hit: bool                    # 规则层直接定意图
    need_clarify: bool
    clarify_question: str
    pending_slots: dict               # 澄清中尚未补齐的槽位（跨轮，由 checkpointer 保存）
    clarify_count: int                # 连续澄清次数（≥2 走兜底）
    advice_mode: bool                 # advice_request 走客观分析
    advice_followups: int             # advice_mode 下连续追问买卖的次数（S6 风控规则）
    # --- 多 Agent（S5） ---
    tasks: list[dict]                 # supervisor 拆出的子任务
    financial_evidence: Annotated[dict, merge_by_key]   # {stock_code: {rows, claims, confidence, degraded}}
    sentiment_evidence: dict          # {items(含 label / risk_flags / published_at), quote, sources, data_time, confidence, degraded}
    raw_citations: Annotated[list[dict], operator.add]  # 各分支追加的原始引用（未去重）
    evidence_retry: Annotated[dict, merge_by_key]       # {branch_key: 已重试次数}，每个分支最多 1 次
    react_steps: Annotated[list[dict], operator.add]    # {agent, step, tool, status, latency_ms}
    evidence: dict                    # evidence_check 汇总后的证据（含 citation_ids）
    # --- 输出（S6） ---
    citations: list[dict]             # chief 去重并重新编号后的最终引用（覆盖写，无 reducer）
    chief_report: dict                # ChiefReport 结构（S6 §4.6）
    draft: str                        # chief_report 渲染出的 Markdown，供 harness L2/L3 按句检查
    harness_issues: list[dict]        # harness 发现的问题清单，退回 chief 重写时使用（覆盖写）
    retry_count: int                  # harness 重写次数（≤1）
    final_answer: str                 # 通过 Harness 的最终答案
    risk: dict                        # {risk_type, reason, need_hitl}
    approval: dict                    # {action_id, status}
    # --- 通用 ---
    errors: Annotated[list[dict], operator.add]
    degraded: Annotated[bool, operator.or_]
    usage: Annotated[dict, merge_usage]                 # {prompt_tokens, completion_tokens, cache_hit_tokens, ...}
```

- **带 reducer 的键**：并行分支（S5）在同一步写同一个键时，LangGraph 需要 reducer 才能合并，否则报错。
- **`raw_citations` 与 `citations` 分开**：分支只追加到 `raw_citations`；chief 去重、重新编号后覆盖写 `citations`。harness 退回 chief 重写时，chief 重新生成 `citations`，不会重复追加。
- **不放进 state 的东西**：请求级预算、截止时间、执行器、LLM 客户端放在 `config["configurable"]`，不进 state，避免被 checkpointer 序列化。

#### §3.2 节点清单与连边

| 节点              | 职责                                                                                | 出口                                                                                                                                                     | 阶段                      |
| ----------------- | ----------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------- |
| `guardrail_input` | 注入 / 越权 / 长度                                                                  | 命中 → `blocked`；否则 `load_memory`                                                                                                                     | S3                        |
| `blocked`         | 推 `state(blocked)` + `error{code:"4002"}`，不进模型                                | → `finalize`（最小模式）                                                                                                                                 | S3                        |
| `load_memory`     | 读 5 轮原文 / 摘要 / 画像                                                           | → `router`                                                                                                                                               | S4（S3 为空实现）         |
| `router`          | 意图四层识别 + 槽位默认值                                                           | `metric_lookup` → `fast_lookup`；`chitchat` / `out_of_scope` → `fixed_reply`；`unknown` / 需澄清 → `clarify`；复杂意图与 `advice_request` → `supervisor` | S4（S3 为 `router_min`）  |
| `clarify`         | `ask_clarify` 生成问题，保存 `pending_slots`                                        | → `finalize`                                                                                                                                             | S4                        |
| `fixed_reply`     | 闲聊问候 / 超范围礼貌拒答的固定话术（不调工具、不调模型）                           | → `finalize`                                                                                                                                             | S4（S3 为 `unsupported`） |
| `fast_lookup`     | 缓存 → `query_financial_db`；同比 / 环比类再调 `calculate_metric`                   | → `answer`                                                                                                                                               | S3                        |
| `answer`          | flash 流式组织一句话，数字用占位符，由代码替换（3.3）；无模型时用模板；追加免责声明 | → `finalize`                                                                                                                                             | S3                        |
| `supervisor`      | 查表生成 tasks                                                                      | 并行边 / `Send` → workers                                                                                                                                | S5                        |
| `financial_agent` | 有界 ReAct 循环（循环在节点内部）                                                   | → `evidence_check`                                                                                                                                       | S5                        |
| `sentiment_agent` | 固定流程                                                                            | → `evidence_check`                                                                                                                                       | S5                        |
| `evidence_check`  | 校验上游证据；汇合点                                                                | 有分支失败且 `evidence_retry` 未用 → `Send` 回该分支（重跑 1 次）；否则 → `risk_check`                                                                   | S5                        |
| `risk_check`      | 风险规则                                                                            | 需要 → `interrupt()`（approve 继续 → `chief`；reject → `safe_answer`）；否则 → `chief`                                                                   | S6                        |
| `chief`           | 生成 `ChiefReport` 草稿（不推前端），去重编号 `citations`                           | → `harness`                                                                                                                                              | S6                        |
| `harness`         | L1–L5 + 1 次重写预算                                                                | 通过 → `stream_out`；未重写 → `chief`（带 `harness_issues`）；已重写 → `safe_answer`                                                                     | S6                        |
| `stream_out`      | 渲染最终答案，经 stream_guard 推送，最后推免责声明                                  | → `finalize`                                                                                                                                             | S6                        |
| `safe_answer`     | 安全话术模板（证据不足、校验不过、审批被拒）+ 免责声明                              | → `finalize`                                                                                                                                             | S3（模板）/ S6（接入）    |
| `finalize`        | 写 `messages`、标记幂等 done、写 trace、异步写记忆；**所有出口都经过它**            | END                                                                                                                                                      | S3                        |

- **所有出口都经过 `finalize`**：否则澄清那一轮不写 `messages`（下一轮读不到），幂等状态停在 `running`（客户端重试会拿到 4003）。`blocked` 走最小模式：不写记忆，只写 `messages`（标记为被拦截）、幂等 done 和 trace。
- **finalize 不改正文**：正文在它之前已经推给前端了；合规改写在 `answer`（流式时由 stream_guard 处理）和 `harness` L5 完成。
- **汇合**：`financial_agent` 和 `sentiment_agent` 都是单个节点（ReAct 循环在节点内部），处于同一个 superstep，汇合到 `evidence_check` 时只执行一次；`compare` 的多个 `Send` 分支同样在同一 superstep。以后如果分支长度不同，给 `evidence_check` 设 `defer=True`。
- 所有节点经 `node_wrapper` 打 trace；所有循环 / 重写有计数器（红线 5）。
- Checkpointer 为 `AsyncSqliteSaver`，按 `thread_id`，存放在独立文件 `CHECKPOINT_PATH`（`contracts.md §5.1`）。

### 3.3 本阶段：最小图

```
START → guardrail_input ─┬─(拦截)→ blocked ──────────────────────────────┐
                         └→ router_min ─┬─(metric_lookup)→ fast_lookup → answer ─┤
                                        └─(其它)→ unsupported ──────────────────┤
                                                                               ▼
                                                                    finalize → END
```

- `router_min` 只用规则层：6 位代码 + 报告期 + 指标关键词 → `metric_lookup`，否则 `unsupported`（固定话术"暂只支持指标查询"）。S4 替换为完整 `router`，`unsupported` 换成 `fixed_reply` / `clarify`。
- **`answer` 的数字安全**（红线 4）：prompt 里只给占位符（`【V1】营业收入 = 1234.5 亿元`，模型只能写 `【V1】`）；StreamGuard 发布前把占位符替换为代码格式化的真实数字（尾部缓冲保证占位符不被批次切断）；模型输出中出现占位符以外的数字 → 该句替换为模板句并记 trace。没有模型时直接用模板。这样指标直出不需要 harness 也满足 `numeric_mismatch = 0`，并且每个数字都带指标 id（满足引用约束）。
- Checkpointer 现在就接上，S6 的 HITL 直接复用。

### 3.4 图事件如何变成 SSE

```
graph.astream(state, config, stream_mode=["updates", "custom"])
  updates → 节点完成 → SSE trace 事件
  custom  → 节点内用 stream writer 推 token → StreamGuard → SSE token 事件
```

custom 模式的具体 API（`get_stream_writer` 等）以安装的 LangGraph 版本为准。事件顺序按 `contracts.md §7.2`。

### 3.5 `main.py` 本阶段接口

| 接口                        | 范围                                                                                                                                  |
| --------------------------- | ------------------------------------------------------------------------------------------------------------------------------------- |
| `GET /healthz`              | 接入 T1-10 / T2-13 提供的 health 函数：sqlite / qdrant / model（live / mock）/ market_data（各外部源状态、熔断、最近同步时间、stale） |
| `POST /api/chat`            | SSE；trace_id 透传与回写、`X-User-Id`、限流 4290、`request_id` 幂等、新 thread 自动建会话                                             |
| `GET /api/trace/{trace_id}` | 按 `trace_events.user_id` 归属校验后返回事件                                                                                          |

其余接口：threads / messages（S4）、resume / upload（S6）、feedback / metrics（S7）。
SSE 细节：15s 心跳；`REQUEST_DEADLINE_S`（120s）硬超时；**客户端断开时取消图的执行**（否则断线后模型还在消耗 token）；未捕获异常 → `error` 事件，不返回裸 500（红线 10）。

### 3.6 `run_eval` 冒烟版

`python -m app.evals.run_eval --mode mock --stage S3`：

- 数据：`MARKET_DATA_PROVIDER=fixture` + fixture 库（`contracts.md §5.3`），模型用 Mock LLM，不联网。
- 用例：g01（指标查询）、g09（同比，用到 `calculate_metric`）、g10（注入）、g11（非法代码）。
- 按阶段断言（`S7-eval.md §10.1` 的 `min_stage` / `expect_by_stage`）：g11 在 S3 期望 `unsupported` 且不查库，S4 起期望 `clarify`。
- 经 FastAPI TestClient 走 HTTP 层，断言意图、工具、SSE 事件顺序。从本阶段起每个阶段收尾都跑它。

### 3.7 请求级预算与截止时间

请求开始时在 `config["configurable"]` 里创建：

| 对象            | 内容                                                                             | 谁用                                                                       |
| --------------- | -------------------------------------------------------------------------------- | -------------------------------------------------------------------------- |
| `RequestBudget` | 工具 ≤ `MAX_TOOL_CALLS_PER_REQUEST`（15）、token ≤ `MAX_REQUEST_TOKENS`（30000） | 每个分支从中领一个分支预算（工具 ≤ 5，T2-09）                              |
| `deadline`      | `now + REQUEST_DEADLINE_S`                                                       | LLM 调用、工具调用、外部数据请求的超时都取 `min(本层超时, deadline - now)` |

任一预算耗尽或剩余时间不足 3 秒，该分支停止调用并用已有证据收尾，标 `degraded`。

## 4. 任务

`TASKS.md` → S3：T3-01…T3-06。

## 5. 验收问题

- `curl -N` 调 `/api/chat`，能看到 state → trace → token → done 的完整顺序吗？
- 响应头有 `X-Trace-Id` 吗？用它调 `/api/trace/{id}` 能看到每个节点耗时吗？换一个 `X-User-Id` 查，返回 4004 吗？
- 同一个 `request_id` 发两次，第二次是重放吗？
- 不配 API Key 链路能跑通吗？`/healthz` 是否显示 `model=mock`、trace 的 `model` 是否为 mock？（mock 是运行模式，不算降级；只有请求中发生了兜底才 `degraded=true`）
- 让 Mock 模型在指标回答里写一个数字（不用占位符），这句话会被替换成模板句吗？
- 发一条注入语句，SSE 是 `state(blocked)` + `error 4002`、HTTP 状态 200 吗？`messages` 和幂等表里有这次请求的记录吗？
- 请求发出后立刻断开，服务端图的执行停了吗？
- 同步脚本运行的同时连续发请求，会出现 `database is locked` 吗？

## 6. 讲清楚

1. 一次请求经过了哪些节点？每个节点失败时用户看到什么？
2. 为什么用 SSE 不用 WebSocket？SSE 开始之后出错怎么告诉前端？
3. trace_id 从哪生成、经过哪些地方、最后落在哪？
4. 为什么先做纵向切片，而不是每层做完再集成？
5. GraphState 为什么有些字段要 reducer？`citations` 为什么不能用追加型 reducer？
6. 指标直出没有经过 harness，你怎么保证数字不出错？
