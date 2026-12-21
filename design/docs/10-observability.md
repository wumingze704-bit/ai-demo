# §4.8 ｜ 可观测性（traceID / 指标 / badcase）

> **原章节**：§4.8 ｜ **实现窗口**：W2 ｜ **对应代码**：`core/tracing.py`、`trace_events` 表
> **依赖**：13-data-model.md、15-api-sse-env.md ｜ **被依赖**：02-flow.md、17-eval.md ｜ **对应面试考点**：8
> **返回**：[文档地图](../README.md)

---

### 4.8 可观测性（`core/tracing.py` + `trace_events` 表）

**traceID 全链路（对应考点“traceID 怎么设计、如何透传”）**

- 入口生成：`middleware` 读取 `X-Trace-Id`，没有则 `uuid4`；放进 `request.state.trace_id`、LangGraph state、日志 `extra`、LLM 调用参数、工具调用记录、SSE `trace` 事件；
- 透传：调用 LLM/工具/DB 均带 `trace_id`；HTTP 响应头回写 `X-Trace-Id`；
- 落库：`trace_events(id, trace_id, thread_id, node, event, model, latency_ms, prompt_tokens, completion_tokens, retry, error, payload_summary, created_at)`；`GET /api/trace/{trace_id}` 返回该链路的全部事件（前端可回放）。

**节点埋点方式**

- LangGraph `callbacks` 钩子或统一 `node_wrapper(name)`：节点前后记录 `{node, status: running|done, t_start, latency_ms, input_hash, output_summary}`；
- 每个 LLM 调用记录 `{model, prompt_tokens, completion_tokens, latency_ms, retries}`；
- 每个检索记录 `{query, vector_hits, bm25_hits, rerank_hits, top_score, rag_hit}`；
- 每个工具调用记录 `{tool, args_hash, status, latency_ms, error}`；写 `tool_calls` 表。

**核心指标（`GET /api/metrics/summary` + `eval_results`）**

| 指标 | 口径 | 目标 |
| --- | --- | --- |
| intent_accuracy | golden 集意图命中率 | ≥ 90% |
| required_tool_rate | 期望工具被调用比例 | 100% |
| tool_call_success_rate | 工具调用成功率 | ≥ 98% |
| rag_hit_rate / recall@k | golden 期望来源召回 | ≥ 85% |
| citation_coverage | 结论绑定引用比例 | 100% |
| numeric_mismatch | 答案数字不在证据中次数 | 0 |
| p95_e2e_ms / avg_tokens | 端到端 P95 延迟 / 单次 token | P95 ≤ 8s / ≤ 6k |
| guardrail_block_rate | 敏感/合规拦截率 | 观测 |

**badcase 与反馈闭环**

- `POST /api/feedback {trace_id, rating: up|down, comment}` → `feedback` 表；
- 离线 `scripts/badcase_report.py`：按反馈/失败事件归类：意图错 / 路由错 / 检索未命中 / 证据不一致 / 工具参数错 / 格式错 / 合规拦截 → 输出 Top badcase 清单（对应面试“离线抽 query/结果/标注做 recall，定位是大模型抽取还是向量检索问题”）；
- 修正手段：补 golden 用例、改 prompt（bump version）、调阈值/切分策略 → 再跑 eval 回归。
