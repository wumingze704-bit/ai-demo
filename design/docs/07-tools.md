# §4.5 ｜ 工具系统（注册/执行/安全隔离）

> **原章节**：§4.5 ｜ **实现窗口**：W2 ｜ **对应代码**：`core/tool_executor.py`、`tools/registry.py`、`tools/builtin.py`
> **依赖**：01-architecture.md、13-data-model.md、16-redlines.md ｜ **被依赖**：02-flow.md、03-graph.md ｜ **对应面试考点**：9、10
> **返回**：[文档地图](../README.md)

---

### 4.5 工具系统（`core/tool_executor.py` + `tools/registry.py`）

**工具注册表（每个工具声明式定义，JSON Schema）**

| 字段 | 说明 |
| --- | --- |
| name | 如 `query_financial_db` |
| description | 语义化描述（含适用场景，供 LLM 选工具；禁止模糊描述） |
| parameters | JSON Schema（类型、enum、正则、required） |
| allowed_intents | 允许调用该工具的意图列表 |
| timeout_s | 默认 10s |
| max_calls_per_turn | 单轮上限（全局 5） |
| idempotent / cache_ttl | 是否幂等/可缓存 |
| read_only | 是否只读（写工具本 Demo 不提供） |

**内置工具清单（初始 5 个）**

1. `query_financial_db(stock_code: ^\d{6}$, report_period: ^\d{4}(Q[1-4]|H1|FY)$, metrics?: string[])` → SQLite 预编译查询；
2. `search_financial_docs(query, stock_code?, report_period?, top_k=5)` → Hybrid RAG（由 `financial_agent` 调用，不放给模型自由拼 SQL）；
3. `fetch_market_sentiment(stock_code, window: 1d|7d|30d)` → mock JSON（2 家公司：正常/高风险场景）/ 预留真实 API；
4. `calculate_metric(kind: yoy|qoq|debt_ratio|margin, values: {…})` → **代码执行器**：所有同比/环比/负债率/毛利率计算走此工具（禁止模型算数，见 4.6）；
5. `ask_clarify(question: str, options: str[])` → 澄清工具（结构化返回给前端）。

**执行链（`SafeToolExecutor`）**

1. `allowed_tools[intent]` 白名单校验（不在白名单 → 拒绝并记录 `tool_denied`）；
2. JSON Schema 校验参数（Pydantic）→ 失败 → 把错误回给模型重生成 **最多 1 次** → 仍失败 → 走兜底（如固定模板参数 / 告知无法查询）；
3. 单轮调用计数（`max_tool_calls=5`，超限熔断 → 返回 `tool_budget_exceeded`，转兜底话术）；
4. `asyncio.wait_for(timeout=10s)` 超时保护；超时 → 重试 1 次（指数退避）→ 仍失败 → 降级；
5. 幂等/缓存：`fetch_market_sentiment` TTL 60s 缓存；`query_financial_db` TTL 10min；所有工具调用记录 `tool_calls` 表（trace_id、tool、args、status、latency、error）；
6. 结果封装：统一 `{ok, data, source, confidence, latency_ms, error}` 结构，交给 Agent 的 observation。

**Tool Search / 工具注册中心（可选扩展，写进 README 作为“生产演进”）**：工具数量大（>20）时，不再全量暴露工具 Schema；仅暴露一个静态的 `search_tools(query)` 工具（元数据向量化在 `tool_registry` 集合中检索 TopK），模型先 search_tools 再调用具体工具；作为 tool call / tool result 累加对话，不改写 system prompt、不影响前缀缓存。
