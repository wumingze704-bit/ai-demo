# S2 · 核心基础设施：LLM 调用、工具执行、护栏、稳定性、可观测

> 状态：✅ T2-01…T2-08 完成；T2-09…T2-13 待做 ｜ 对应代码：`core/`、`tools/`
> 契约：`contracts.md` §5.1、§7、§八、红线 1/4/5/7/8/9/10/11/13
> 必学目录：「S2 · LLM 调用、工具与稳定性」 ｜ 任务：`TASKS.md` → S2

---

## 1. 这个阶段要证明什么

模型调用和工具调用在生产里会超时、会返回非法 JSON、会被重复触发。你能把这些不确定性收敛在基础设施层，让上层 Agent 只处理"成功 / 降级"两种结果。

## 2. 开工前先看

| 题                                                                                                                                                                                           | 看什么                                           |
| -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------ |
| [05 Q3](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/05-ai-agent-basics/README.md#q3-function-calling-的原理是什么)                                                      | Function Calling 原理，T2-09 要用                |
| [02 Q9](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/02-prompt-engineering/README.md#q9-structured-outputs--json-mode-是什么和-function-calling-有什么区别)              | 结构化输出和 Function Calling 的区别，T2-11 要用 |
| [12 Q14](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/12-frameworks-tools/README.md#q14-如何实现-llm-流式输出streaming前后端完整方案是什么)                              | 流式输出前后端方案，T2-10 要用                   |
| [05 Q11](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/05-ai-agent-basics/README.md#q11-工具调用失败怎么处理重试策略是什么)                                               | 工具失败与重试，对照 `tool_executor.py`          |
| [05 Q55](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/05-ai-agent-basics/README.md#q55-agent-幂等性设计和重复执行防护怎么做为什么这在-agent-系统中特别重要2026-工程实践) | 幂等，对照 `idempotency.py`                      |

## 3. 设计

### §1.4 模型路由表（`core/llm_router.py`）

只用 **DeepSeek 官方 API** 两个模型：`deepseek-flash`（快，当前由 DeepSeek-V4.1-Flash 提供）/ `deepseek-v4-pro`（推理，DeepSeek-V4-Pro）；环境变量见 `contracts.md §八`。

- `deepseek-flash` 是别名，官方升级版本时会自动切到新模型。好处是不用改配置，代价是行为可能悄悄变化，所以每次调用把响应里的实际 `model` 写进 trace，评测报告注明所用模型；模型变了就重跑 `run_eval`。
- 两个模型都支持思考 / 非思考模式和 JSON 输出、工具调用，具体参数名以官方文档为准。默认用非思考模式；chief 是否开思考模式由 S7 的延迟与质量对比决定。
- 官方计费分高峰 / 低谷时段，成本统计按实际计费口径记录。

| purpose                                          | 模型                     | temperature | max_tokens | 超时                | 失败兜底                                        | 阶段 |
| ------------------------------------------------ | ------------------------ | ----------- | ---------- | ------------------- | ----------------------------------------------- | ---- |
| input_guardrail                                  | 规则优先（必要时 flash） | -           | -          | -                   | 规则命中即拒                                    | S3   |
| answer（指标直出，流式，数字用占位符）           | flash                    | 0.2         | 512        | 首 token 5s / 总 8s | 模板                                            | S3   |
| intent / query_rewrite / slot_extract            | flash                    | 0           | 512        | 8s                  | 规则结果                                        | S4   |
| memory_extract（长期记忆判断）                   | flash                    | 0           | 512        | 8s                  | 关键词规则                                      | S4   |
| summary_compress（滚动摘要）                     | flash                    | 0.2         | 512        | 15s                 | 跳过本轮压缩，下轮再试                          | S4   |
| tool_args（ReAct 每一步）                        | flash                    | 0           | 512        | 8s                  | 确定性路径                                      | S5   |
| react_conclusion（ReAct 结论 `FinancialClaims`） | flash                    | 0           | 1024       | 15s                 | 确定性汇总                                      | S5   |
| sentiment_summary（新闻逐条打标）                | flash                    | 0           | 1024       | 15s                 | 关键词规则打标（利好 / 利空 / 中性）            | S5   |
| reflection                                       | flash（可配 pro）        | 0           | 1024       | 15s                 | 跳过并标"未校验"                                | S6   |
| chief_analyst（`ChiefReport`）                   | **pro**                  | 0.2         | 2048       | 30s                 | 切 flash 重试 1 次 → 安全话术 + `degraded=true` | S6   |
| judge（评测，仅 live）                           | **pro**                  | 0           | 1024       | 30s                 | 跳过该条 Judge 并记录                           | S7   |

统一记录 `model / prompt_tokens / completion_tokens / cache_hit_tokens / latency_ms / retries / trace_id`；指数退避重试（≤ 2）+ 超时（取 `min(节点超时, LLM_TIMEOUT_S, 请求剩余时间)`）+ pro→flash 降级 + `Semaphore(8)`；失败不抛异常，返回 `ok=False, degraded=True`；每次调用的 token 计入请求级预算（S3 §3.7）。

### §4.5 工具系统（`tools/registry.py` + `core/tool_executor.py`）

**注册表字段**：`name`、`description`（含适用场景）、`parameters`（JSON Schema）、`allowed_intents`、`timeout_s`（10）、`retry_on_timeout`（默认 true；访问外部数据的工具为 false）、`max_calls_per_turn`（5）、`idempotent` / `cache_ttl`、`read_only`（本 Demo 无写工具）。

**内置 5 工具**

1. `query_financial_db(stock_code: ^\d{6}$, report_period?: ^\d{4}(Q[1-4]|H1|FY)$, metrics?: string[])` → SQLite 预编译查询；
2. `search_financial_docs(query, stock_code?, report_period?, top_k=5)` → Hybrid RAG（`S1-rag.md §4.4`，带归属过滤）；
3. `fetch_market_sentiment(stock_code, window: 1d|7d|30d)` → 真实个股新闻（`NewsProvider`，按 window 过滤）+ 最新行情快照（`QuoteProvider`）；失败回退 `news_items` 中最近一次同步的新闻并标 `degraded`；新闻正文属于外部不可信文本（红线 12）；`retry_on_timeout=false`（重试在 `market_data/` 内完成）；
4. `calculate_metric(kind: yoy|qoq|debt_ratio|margin|roe, values)` → **代码执行器**，所有比率计算走这里（红线 4）；
5. `ask_clarify(question, options[])` → 结构化澄清。

**执行链 `SafeToolExecutor`**

1. `allowed_tools[intent]` 白名单（不在 → `tool_denied`）；
2. 参数 JSON 解析 + Pydantic 校验 → 失败把错误回给模型重生成 **最多 1 次** → 仍失败走兜底；
3. 预算计数：分支预算 ≤ 5（`MAX_TOOL_CALLS_PER_TURN`）且请求预算 ≤ 15（`MAX_TOOL_CALLS_PER_REQUEST`），任一超限返回 `tool_budget_exceeded`；现有 `ToolBudget` 增加父级请求预算（T2-09）；
4. `asyncio.wait_for(min(10s, 请求剩余时间))`；`retry_on_timeout=true` 的工具超时重试 1 次 → 降级；同步 handler 放进 `asyncio.to_thread`；
5. 缓存：query 600s、search 300s、sentiment 300s（行情部分 30s）；所有调用写 `tool_calls`（`args_hash` 不落原文）；
6. 统一 envelope `{ok, data, source, confidence, latency_ms, error}`。

**白名单**：`chitchat` / `out_of_scope` 空；`unknown` 仅 `ask_clarify`；`metric_lookup` / `compare` = query + calculate + clarify；`sentiment_analysis` = sentiment + clarify；`fundamental_analysis` 再加 search；`comprehensive_analysis` / `advice_request` = 全部；`mcp_client` = query + search + calculate（S8）。工具裁剪只在执行层做（红线 11）；Agent 的兜底路径也只能用当前意图白名单内的工具（例如 `compare` 的兜底不调 search）。`compare` 最多 `COMPARE_MAX_STOCKS`（3）只股票。

**Tool Search（工具 > 20 时的演进）**：只暴露静态 `search_tools(query)`，在 `tool_registry` 集合检索 TopK schema；不改 system prompt，不影响前缀缓存。

### §4.7 流式输出与合规（`core/stream_guard.py` + `core/guardrails.py`）

**状态机**：`init → thinking → streaming → (done | interrupted | blocked | error)`；事件顺序见 `contracts.md §7.2`。

**流式安全管线**

1. **缓冲攒批**：按标点 / 语义边界攒 10–20 字再推（`BUFFER_CHARS=12`）；
2. **逐字符滑动窗口**：窗口 = max(最长敏感词, 6)；尾部窗口未确认前不发布；
3. **占位符替换**（指标直出）：发布前把 `【Vn】` 替换为代码格式化的数字；尾部缓冲长度不小于最长占位符，保证不被切断；发现占位符以外的数字 → 该句换成模板句（S3 §3.3）；
4. **命中**：取消上游流 → 丢弃缓冲 → 推 `guardrail_blocked(reason, retract=true)` → 前端撤回最后一批并显示合规提示；
5. **心跳 / 超时**：15s 发 `: ping`；单请求硬超时 `REQUEST_DEADLINE_S`（120s）。

**哪些回答怎么输出**（红线 7）

| 路径                                            | 方式                                                         | 免责声明     |
| ----------------------------------------------- | ------------------------------------------------------------ | ------------ |
| 指标直出（`answer`）                            | 模型流式，数字走占位符，经 stream_guard                      | 输出节点追加 |
| 复杂分析（`stream_out`）                        | **先过 harness 再流式**，见 `S6-harness-hitl-safety.md §3.3` | 输出节点追加 |
| 安全话术（`safe_answer`）                       | 模板，经 stream_guard                                        | 输出节点追加 |
| 闲聊 / 拒答（`fixed_reply`）、澄清（`clarify`） | 固定话术，不调模型                                           | 不需要       |

**合规要求**：免责声明来自 `prompts/disclaimer.txt`，由输出节点追加为最后一批 token，不由模型生成；`advice_request` 不给买卖结论；合规词表不含"投资建议 / 买卖建议"这类通用词（免责声明本身含这些词）。

### §4.8 可观测性（`core/tracing.py`）

- **traceID**：中间件读 `X-Trace-Id` 或生成 uuid4；进入 state、日志、LLM、工具、SSE；响应头回写。
- **落库**：`trace_events(…, user_id, payload_summary, created_at)`；`payload_summary` 只存 hash / 字数 / 脱敏预览，不落 prompt 原文。
- **埋点**：`node_wrapper(name)` 记录节点开始 / 结束 / 耗时；每次 LLM 调用记录模型、token、缓存命中、重试；每次检索记录各路命中数、top_score、`rag_hit`；每次工具调用写 `tool_calls`；ReAct 每一步记录 `step`、`tool`。
- **回放**：`GET /api/trace/{trace_id}`（按 `user_id` 归属校验）。
- 指标与 badcase 闭环见 `S7-eval.md`，指标看板见 `S8`。

### §4.9 稳定性与降级（`core/rate_limit.py`、`core/cache.py`、`llm_router.py`）

| 场景         | 手段                                                                                                                       | 参数                                           |
| ------------ | -------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------- |
| 突发流量     | 令牌桶（Redis 可选，否则内存）                                                                                             | 每用户 20/min、全局 120/min；429 + Retry-After |
| LLM 并发     | `asyncio.Semaphore`                                                                                                        | 8                                              |
| 耗时         | 意图 / 结果缓存                                                                                                            | 5–10min                                        |
| 请求总时长   | 请求级截止时间，每层超时取 `min(本层超时, 剩余时间)`；剩余不足 3s 的分支直接用已有证据收尾                                 | `REQUEST_DEADLINE_S=120`                       |
| 模型不可用   | 超时 + 退避重试 ≤ 2 + pro→flash；仍失败安全话术 + `degraded`                                                               | §1.4                                           |
| 流式中途失败 | 首 token 前可切模型；首 token 后只能结束 + `degraded`                                                                      | §3.2                                           |
| 工具超时     | `wait_for(10s)` + 重试 1 次（外部数据工具不重试）+ 降级                                                                    | —                                              |
| 外部数据超时 | 单次 3s × 最多 3 次 < 工具超时 10s；熔断 5 次 / 10 分钟                                                                    | 红线 13                                        |
| 检索降级     | Qdrant 不可达 → BM25 + SQLite；Rerank 不可达 → 本地启发式                                                                  | 5s                                             |
| 外部数据降级 | 新闻 / 行情接口不可达或熔断 → 最近一次同步的 `news_items` + 无行情，标 `degraded` 并注明数据时间；财报只读本地库，不受影响 | 出站限流 1 次/秒                               |
| 写操作       | 记忆写入 / 摘要压缩 `asyncio.create_task` 异步                                                                             | —                                              |
| 慢查询       | 联合索引 `(stock_code, report_period)`，测试断言走索引                                                                     | —                                              |
| 写锁冲突     | 同步脚本、请求路径写入、checkpointer 并发写 SQLite → WAL + busy_timeout；checkpointer 独立库                               | busy_timeout 5s                                |
| 前端体验     | SSE 心跳 15s；`thinking` 立即展示；trace 实时推                                                                            | —                                              |

### §4.10 幂等与状态机（`core/idempotency.py`）

1. **chat**：`request_id` 已存在且 `running` → 4003；`done` → 重放（`replayed=true`）；换 user → 4004；TTL 10 分钟。所有图出口都经过 `finalize` 标记 done（S3 §3.2），不会卡在 `running`。
2. **HITL 审批**：`action_id` **确定性生成** `act_ + sha1(thread_id:trace_id:risk_check)[:12]`，`INSERT OR IGNORE`（LangGraph resume 会重跑调用 `interrupt()` 的节点，见 S6）；approvals 带 `user_id`；resume 用 `UPDATE … WHERE action_id=? AND status='pending'` 乐观锁；重复请求不重复推进；流转 `pending → approved → resumed` / `pending → rejected → ended` / `expired`（30 分钟）。
3. **resume 请求**：`idempotency_key` 作为这次恢复请求的 `request_id` 走第 1 条的 chat 幂等逻辑（同 key 重放上次 SSE 结果）；推进状态的防重靠第 2 条的乐观锁。两层分别防"重复点击"和"并发恢复"。
4. **入库**：`task_id = sha1(sha1(file_content) + stock_code + report_period)`；重复返回 `skipped_duplicate`。
5. **工具**：本 Demo 只有读工具；未来写工具必须带 `idempotency_key`。

### §4.11 安全、权限与合规

- **外部数据出站**（红线 13）：外部接口只能经 `market_data/` 适配层访问；每个源单独限流、超时、熔断；请求路径上只允许新闻和行情两类实时调用，财报一律读本地同步结果；外部返回值先过 Pydantic 再使用。
- **凭据**：全部来自环境变量（`SecretStr`），不打印、不落盘；仓库无真实 IP / 路径 / 密钥。
- **SQL**：只读连接 + 预编译参数化 + 入参正则；禁止执行 LLM 生成的 SQL（红线 2）。
- **注入**：直接注入由 Input Guardrail 拦截（词表 + 长度 500 + 特殊指令）；间接注入见红线 12 与 S6。
- **数据隔离**：`messages / memory_* / feedback / approvals / trace_events` 按 `user_id` 过滤；`thread_id` 归属校验；user_id 只来自 `X-User-Id` 头（模拟鉴权），MCP 调用固定为 `MCP_USER_ID`。
- **脱敏**：日志与 `payload_summary` 不落密钥和完整 prompt；上传文件只存脱敏文件名。
- **网络**：Qdrant 不裸奔（API Key + 白名单 / 隧道）。
- **上传**：类型白名单、≤ 20MB、随机文件名、防路径穿越；上传文档默认私有（`owner_user_id`），只有上传者能检索到，不污染公共知识库（S6 实现，红线 9）。
- **SQLite 并发**：写连接开 WAL + `busy_timeout=5000`；checkpointer 用独立文件（`contracts.md §5.1`）。

### 3.1 Function Calling（T2-09）

```python
async def complete(self, purpose, messages, *, tools=None, tool_choice="auto", ...) -> LLMResponse
# LLMResponse 新增 tool_calls: list[ToolCall]；ToolCall(id, name, arguments_raw: str)
```

- `tools` 直接用 `ToolRegistry.llm_schemas()`（按 name 排序，前缀稳定）。
- `arguments_raw` 原样保留，由 executor 解析；解析失败按 Schema 错误处理（重试 1 次）。
- 工具结果回传：`{"role": "tool", "tool_call_id": …, "content": <envelope JSON>}`。消息格式以 DeepSeek 官方文档为准，不依赖 openai SDK。
- 同一任务里给 `ToolBudget` 加请求级父预算，S3 起每个请求创建一个（S3 §3.7）。

### 3.2 流式（T2-10）

```python
async def stream(self, purpose, messages, ...) -> AsyncIterator[StreamDelta]   # StreamDelta(text, done, usage)
```

- 解析 SSE 增量，结束时取 usage（是否需要额外参数以官方文档为准）。
- 超时分两段：首 token（`answer` 为 5s）+ 总时长（节点超时与请求剩余时间取小）。
- **降级只能发生在首 token 之前**：已向下游输出文字后不能悄悄换模型重来（用户会看到两段拼接的回答）。首 token 后失败 → 结束、`degraded=true`、追加安全说明。
- 第一个使用方是 S3 的指标直出 `answer`；复杂分析的 `stream_out` 推的是已校验的完整文本，不需要模型流式。

### 3.3 结构化输出 `complete_json`（T2-11）

```python
async def complete_json(self, purpose, messages, model: type[BaseModel], *, retries=1) -> tuple[BaseModel | None, LLMResponse]
```

请求带 JSON 输出模式（以官方文档为准）+ prompt 给出 schema；Pydantic 校验失败 → 把错误追加为一条 user 消息重试 1 次 → 仍失败返回 `None`，调用方走规则兜底。意图分类、记忆抽取、Reflection、子 Agent 结论、`ChiefReport` 都用它。

### 3.4 缓存命中计量（T2-12）

从 usage 读取缓存命中 / 未命中 token（DeepSeek 文档字段名 `prompt_cache_hit_tokens` / `prompt_cache_miss_tokens`，实现前核对），写进 trace 和 `done.usage`，用数字证明前缀稳定有效。

### 3.5 Mock LLM（T2-13）

> 这里 mock 的是**模型**，不是业务数据：股票数据来自外部接口或其同步结果；测试和 mock 评测用 fixture 集（`MARKET_DATA_PROVIDER=fixture`，`contracts.md §5.3`）。

`core/mock_llm.py` 实现 `LLMTransport`：按 `purpose` + 规则返回预设响应，支持脚本化多轮 tool_calls 和流式。`LLM_MODE=live|mock`（`contracts.md §八`），没有 Key 时自动 mock；提供 `model_health()` 返回当前模式，T3-04 接到 `/healthz`。用途：无 Key 时整条链路可跑；S7 mock 评测可重复。

## 4. 任务

`TASKS.md` → S2：T2-01…T2-08（已完成）、T2-09…T2-13。

## 5. 验收问题

- Mock 模型返回参数非法的 tool_call，executor 是否把错误回给模型、只重试 1 次？
- 一个请求里 3 个分支一共调了 16 次工具，第 16 次是否返回 `tool_budget_exceeded`？
- 流式第 3 个 token 后断网，结果是"结束 + degraded"还是"换模型重来"？
- `complete_json` 第一次缺字段，第二次请求是否带上了错误信息？
- 两次相同前缀的调用，第二次缓存命中 token 是否大于 0（live）？
- 外部新闻接口每次都超时，一次 `fetch_market_sentiment` 最多发了几次外部请求？耗时是否 < 10s？
- 同一用户 1 分钟内第 21 次请求是否 429 + `Retry-After`？
- 同一 `action_id` 并发 resume 两次，是否只有一次 `should_advance=True`？

## 6. 讲清楚

1. Function Calling 的完整流程：谁决定调哪个工具，参数错了怎么办？
2. 结构化输出和 Function Calling 各适合什么场景？
3. 流式输出中途模型挂了怎么办？为什么不能直接换模型重来？
4. 重试和幂等是什么关系？哪些操作不能重试？重试套重试会出什么问题？
5. 令牌桶和固定窗口限流的区别？
