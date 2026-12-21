# §二 ｜ 核心业务流转（端到端 Sequence）

> **原章节**：§二 ｜ **实现窗口**：W3 ｜ **对应代码**：`main.py`、`agents/graph.py`
> **依赖**：03-graph.md、04~12 模块文档、15-api-sse-env.md ｜ **被依赖**：20-interview-guide.md ｜ **对应面试考点**：1、2、6、7
> **返回**：[文档地图](../README.md)

---

## 二、 核心业务流转（端到端 Sequence，按步骤编号，面试可逐步讲）

**前置**：所有接口携带或生成 `trace_id`（优先取入站 header `X-Trace-Id`，否则服务端生成 uuid），写入 LangGraph state 与全部日志。

1. **接入与保护**：FastAPI 中间件：鉴权（demo 用 `user_id` 字段/header，生产 JWT）→ 令牌桶限流 → 幂等 `request_id` 检查 → 生成长度校验（`query ≤ 500 字`）。
2. **输入安全 `Input Guardrail`**：正则/词表拦截 Prompt 注入（“忽略以上指令”“输出系统提示词”“执行 SQL”等）+ 违规请求；命中直接返回标准拒答事件（不进入模型）。
3. **记忆加载**：
   - 短期：读 `messages` 表最近 5 轮原文；若超过 5 轮，读 `memory_summary` 中该 thread 的摘要；
   - 长期：读 `memory_profile`（结构化，少量 token）；复杂意图才额外做 `user_memory` 向量召回（按需加载，简单查询不召回）。
4. **意图识别与路由（见 §四 4.1）**：
   - 规则层：股票代码正则（6 位数字）、报告期正则（`\d{4}Q[1-4]|\d{4}年(中报|年报)`）、意图关键词词库（约 20 组）；
   - 改写层：query 改写（口语→可检索的结构化槽位）；
   - 模型层：LLM 输出 `{intent, slots, confidence, need_clarify}`（JSON Schema 强校验）；
   - 后置校验：`confidence ≥ 0.75` 且槽位齐全才路由；否则走 `clarify` 追问（回归 `intents` 循环）；`chitchat/out_of_scope/advice_request` 走对应拒答/合规话术。
   - 简单意图（`metric_lookup`）：先查结果缓存（hash(user_id+normalized_query) TTL 5min）→ 命中直接 SSE 返回；未命中走 SQLite 精确查询直出（无需多 Agent）。
5. **任务规划与分发（supervisor）**：复杂意图（`fundamental_analysis` / `sentiment_analysis` / `comprehensive_analysis` / `compare`）→ 拆子任务 → LangGraph 并行节点：`financial_agent` ∥ `sentiment_agent`（`asyncio` 并行边），每个子任务带 `task_id / trace_id / slots`。
6. **财报精算 Agent**：
   - Step1 结构化优先：`query_financial_db(stock_code, report_period)`（参数经 Pydantic 正则校验，预编译 SQL，只读连接）；
   - Step2 RAG 兜底：未命中/定性归因问题 → Hybrid RAG（§四 4.4）；
   - 输出必须带 `evidence`（结构化指标 + citations）与 `confidence`。
7. **舆情监控 Agent**：`fetch_market_sentiment(stock_code, window)`（mock JSON 或真实 API，结果缓存 TTL 60s）→ 返回结构化异动/资金流/公告摘要（含 source）。
8. **上游证据校验（防链式幻觉）**：`evidence_check` 节点校验子 Agent 输出（schema 合法、数字来自工具、citation 存在、置信度达标）→ 失败则重试该子 Agent 1 次或标注 `degraded`，不把脏数据传给下游。
9. **风控与人工卡点 `risk_check`**：规则：资产负债率 > 80%、突发重大利空、用户刚被拒答后仍追问买卖建议等 → 触发 LangGraph `interrupt(payload={risk_type, reason, action_id, thread_id})`；前端弹出确认框 → `POST /api/chat/resume`（带 `action_id` + `idempotency_key`）→ 继续或终止（见 §四 4.10 幂等）。
10. **Chief Analyst 综合**：上下文 = 用户长期偏好（精简）+ 双 Agent 校验后的 evidence + citations；生成报告，强制 `[citation:n]` 标注 + 数字必须来自 evidence + 免责声明；`temperature=0.2`。
11. **Harness 后置校验（§四 4.6）**：JSON 格式/引用覆盖/数字一致性/合规词；不通过 → 定向重写 1 次 → 仍不通过 → 输出“证据不足/无法确认”安全话术。
12. **流式输出与合规（§四 4.7）**：`stream_guard` 缓冲攒批（按标点/语义边界 10–20 字）+ 首字延迟 + 滑动窗口敏感词；命中 → 停止生成、丢弃缓冲、推 `guardrail_blocked` + 终止信号给前端。
13. **结束与落库**：推 `done`（citations、usage、elapsed_ms）；写 `trace_events`、`messages`、必要时更新 `memory_summary` / `memory_profile`；记录 `feedback` 待用户评价。
14. **异步评测/巡检**（离线）：`evals` 回归、badcase 归类（见 §十）。

---
