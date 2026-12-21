# §九 ｜ 安全红线与强制规范（11 条）

> **原章节**：§九 ｜ **实现窗口**：全窗口 ｜ **对应代码**：代码评审清单
> **依赖**：— ｜ **被依赖**：全部 ｜ **对应面试考点**：6、7、8、10
> **返回**：[文档地图](../README.md)

---

## 九、 安全红线与强制规范（AI 编码必须遵守，禁止简化）

1. **红线 1（敏感信息零硬编码）**：API Key、Qdrant Key、SSH 私钥路径、真实服务器 IP/账号，一律不得写入代码/文档/仓库（文档中只写占位符）；只允许来自 `.env`；`.gitignore` 必须排除 `.env`、`*.pem`、`data/*.sqlite`、`data/qdrant/`。
2. **红线 2（禁止裸 SQL）**：`sqlite_db.py` 只能执行**参数化预编译查询**，使用 `mode=ro` 只读连接；**严禁执行 LLM 生成的 SQL**；入参必须先过 Pydantic 正则（股票代码 `^\d{6}$`、报告期 `^\d{4}(Q[1-4]|H1|FY)$`）。
3. **红线 3（非标表格 XML 化）**：跨行/合并单元格的财务报表必须转 `<financial_table><row><metric>…</metric><value>…</value><period>…</period></row></financial_table>` 后再切分入库；表格整体作为一个 chunk，不拆行。
4. **红线 4（不让模型算数）**：同比/环比/资产负债率/毛利率等计算一律走 `calculate_metric` 代码执行器；答案中的数字必须能在 `evidence` 或工具结果中找到（L3 校验）。
5. **红线 5（工具安全隔离）**：所有工具经 `SafeToolExecutor`：`allowed_tools[intent]` 白名单、JSON Schema 校验（失败重试 ≤1 次）、单轮最大 5 次熔断、`asyncio.wait_for(timeout=10s)`、缓存/幂等、全量留痕 `tool_calls`。
6. **红线 6（引用与一致性）**：每个事实性结论必须绑定 `[citation:n]` 或指标 id；L2/L3/L4 校验不过必须重写 1 次，仍不过则输出保守安全话术；不得输出无依据结论。
7. **红线 7（流式安全）**：流式输出必须经 `stream_guard`：缓冲攒批 10–20 字 + 逐字符滑动窗口敏感/合规检测 + 命中即取消生成 + `guardrail_blocked(retract=true)` + 终止信号；必须保留免责声明。
8. **红线 8（全链路可观测）**：每个请求必须有 `trace_id`（透传 header / state / 日志 / LLM / 工具 / DB）；SSE 必须实时推 `trace` 事件（node/status/model/source/latency_ms/tokens/prefix_hash）；节点事件写 `trace_events`。
9. **红线 9（权限与数据隔离）**：所有 `messages/memory_*/feedback/approvals` 读写按 `user_id` 过滤；`user_memory` 检索必带 `user_id`；`thread_id` 归属校验；上传文件白名单 + ≤20MB + 防路径穿越；日志脱敏。
10. **红线 10（降级可用）**：Qdrant/Rerank/模型/行情任一不可用必须走兜底路径（本地 BM25+SQLite / 本地 rerank / fallback 模型 / mock JSON）并在 `trace`/`done.degraded` 标注，不允许白屏或裸 500。
11. **红线 11（上下文前缀稳定）**：`system prompt` 与工具 Schema 为版本化静态前缀（记录 `prefix_hash`），禁止把本轮变量拼入前缀；工具裁剪在执行层（`allowed_tools`）做，不通过改写工具列表/系统提示词做（>20 工具时才引入 Tool Search）。

---
