# §三 ｜ LangGraph 状态机与节点编排

> **原章节**：§三 ｜ **实现窗口**：W3 ｜ **对应代码**：`agents/graph.py`、`agents/nodes.py`、`schemas.py`
> **依赖**：13-data-model.md、15-api-sse-env.md、16-redlines.md ｜ **被依赖**：02-flow.md ｜ **对应面试考点**：1、10
> **返回**：[文档地图](../README.md)

---

## 三、 LangGraph 状态机与节点编排（`agents/graph.py` / `agents/nodes.py` / `schemas.py`）

### 3.1 Graph State（`TypedDict`，`schemas.py` 定义）

```python
class GraphState(TypedDict, total=False):
    trace_id: str
    thread_id: str
    user_id: str
    request_id: str
    query: str                       # 用户原始输入
    rewritten_query: str             # 改写后（完整语境）
    history: list[dict]              # 最近 5 轮原文
    summary: str                     # 短期摘要
    profile: dict                    # 长期画像（精简）
    intent: str
    slots: dict                      # {stock_code, report_period, time_range, metrics, stock_codes}
    confidence: float
    need_clarify: bool
    clarify_question: str
    tasks: list[dict]                # supervisor 拆出的子任务
    financial_evidence: dict         # {rows, citations, metrics_calc, confidence, degraded}
    sentiment_evidence: dict         # {items, sources, confidence, degraded}
    evidence: dict                   # 汇总后的证据（含 citation_ids）
    draft: str                       # Chief 生成的草稿
    final_answer: str                # 通过 Harness 的最终答案
    citations: list[dict]
    risk: dict                       # {risk_type, reason, need_hitl}
    approval: dict                   # {action_id, status}
    errors: list[dict]
    degraded: bool
    usage: dict                      # {prompt_tokens, completion_tokens}
```

### 3.2 节点清单与连边

| 节点 | 职责 | 出口 |
| --- | --- | --- |
| `guardrail_input` | 输入 Prompt 注入/越权/长度检查 | 命中 → `reject_fast` → END；否则 `load_memory` |
| `load_memory` | 读 5 轮原文/摘要/长期画像（按需） | → `router` |
| `router`（意图识别 4 层） | 规则 → 改写 → LLM → 置信度；写 intent/slots | 条件边：`metric_lookup`→`fast_lookup`；`advice_request`→`compliance_answer`；`chitchat/out_of_scope`→`reject_fast`；`unknown/need_clarify`→`clarify`；复杂意图→`supervisor` |
| `clarify` | 调 `ask_clarify` 生成澄清问题 | END（下一轮用户补充后再进 router） |
| `fast_lookup` | 结果缓存 → SQLite 预编译查询 → 模板化回复（无 LLM） | → `harness_post`（仅合规/免责） |
| `supervisor` | 生成 tasks（`financial_agent` 需要 / `sentiment_agent` 需要） | 并行边 → `financial_agent` ∥ `sentiment_agent` |
| `financial_agent` | 结构化优先（`query_financial_db` + `calculate_metric`）→ RAG 兜底（`search_financial_docs`） | → `evidence_check` |
| `sentiment_agent` | `fetch_market_sentiment` | → `evidence_check` |
| `evidence_check` | 校验上游证据（schema/引用/数字/置信度）；防链式幻觉 | 缺证据/失败 → 重试 1 次 → 仍失败则打 `degraded` 并继续 |
| `risk_check` | 规则：资产负债率>80%、重大利空等 → 是否需要 HITL | 需要 → `interrupt()`（`action_id` 入库 `approvals`）→ END（等 resume）；否则 → `chief_analyst` |
| `chief_analyst` | 汇总 evidence + profile，生成带 `[citation:n]` 的报告（流式） | → `harness_post` |
| `reflection_node` | 独立反向校验（L4） | 通过 → END；不通过 → `rewrite_node`（重写 1 次）→ 再校验 → 仍失败 → `safe_answer` |
| `harness_post` | L1–L5 后置校验（格式/引用/数值/合规 + 免责声明） | 通过 → END；不通过 → 定向重写 1 次 → `safe_answer` |
| `safe_answer` | 固定安全话术模板 | END |

**边/流程要点**：`financial_agent` 与 `sentiment_agent` 用 LangGraph 并行边（互不依赖）；`risk_check` 的 `interrupt()` 挂起后由 `POST /api/chat/resume` 恢复（checkpointer=`AsyncSqliteSaver`，thread_id 维度）；重试/重写节点用计数器（`retry_count`）防止无限循环；所有节点通过 `node_wrapper` 打 trace 埋点（§4.8）。

> 下面 §四 的每个小节都对应 `00_面试考点总览.md` 中的一条高频考点，代码必须按此实现，不许省略。

---
