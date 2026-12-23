# S8 · MCP、部署与可观测

> 状态：⬜ ｜ 对应代码：`mcp_server.py`、`deploy/docker-compose.yml`、`backend/Dockerfile`、`core/tracing.py`（扩展）、`docs/runbook.md`
> 契约：`contracts.md` §5.3（快照）、§7.1（healthz / metrics/summary）、§八（`MCP_USER_ID`、同步间隔）、红线 1/5/8/9
> 必学目录：「S8 · MCP、部署与可观测」 ｜ 任务：`TASKS.md` → S8

---

## 1. 这个阶段要证明什么

你的工具能通过标准协议给任何 Agent 客户端使用；项目一条命令启动；线上出问题时能从 trace 反查原因。

## 2. 开工前先看

| 题                                                                                                                                                                                     | 看什么                         |
| -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------ |
| [14 Q1](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/14-mcp-skill-systems/README.md#q1-什么是-mcpmodel-context-protocol它解决什么集成问题)                         | MCP 解决什么问题               |
| [14 Q5](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/14-mcp-skill-systems/README.md#q5-如何用python开发一个mcp-serverfastmcp框架怎么用)                            | 用 FastMCP 写 Server           |
| [14 Q9](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/14-mcp-skill-systems/README.md#q9-mcp和function-calling有什么区别各自适用场景是什么)                          | MCP 和 Function Calling 的区别 |
| [14 Q27](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/14-mcp-skill-systems/README.md#q27-什么情况下不应该用mcpmcp的边界在哪里)                                     | 什么时候不该用 MCP             |
| [23 Q18](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/23-agent-observability/README.md#q18-一次回答出错怎么从结果反查模型知识skill工具和-agent-节点全链路根因反查) | 从 trace 反查根因              |

## 3. 设计

### 3.1 MCP Server（`backend/app/mcp_server.py`）

- 官方 Python SDK（FastMCP）暴露：
  - Tools：`query_financial_db`、`search_financial_docs`、`calculate_metric`（只读）；
  - Resource：可查询的股票与报告期列表（`stocks` 表 + `list_report_periods`）。
- **复用 `SafeToolExecutor`**，意图固定为 `mcp_client`（白名单见 `S2-infra.md §4.5`），Schema 校验、超时、预算、`tool_calls` 留痕全部生效，外部客户端不能绕过护栏。
- **身份**：MCP 客户端没有 `X-User-Id`，统一用服务账号 `MCP_USER_ID`（默认 `mcp_client`）；检索只返回公共文档（归属过滤里 `mcp_client` 没有私有文档）；trace 和 `tool_calls` 都记这个账号。
- Transport：默认 stdio（本地接 Kiro / Claude Desktop）；Streamable HTTP 可选。
- 演示：在 Kiro 的 MCP 配置里接入，让 IDE 里的 Agent 查询茅台营收。
- 可选：项目自己的 `financial_agent` 通过 MCP Client 调这个 Server（"同一套工具，两种接入方式"）。

### 3.2 Docker Compose 一键启动

`deploy/docker-compose.yml`：

| 服务                | 说明                                                                                                                                                                                                |
| ------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `backend`           | API 进程；healthcheck 调 `/healthz`；`env_file` 注入 `.env`（不进镜像）；数据卷挂载 `backend/data/`                                                                                                 |
| `qdrant`            | 向量库；数据卷持久化                                                                                                                                                                                |
| `sync`（一次性）    | 首次启动时运行 `sync_market_data` + `ingest_docs`；数据卷已有数据时跳过                                                                                                                             |
| `scheduler`（可选） | 与 backend 同一镜像、单独进程，按 `NEWS_SYNC_INTERVAL_MIN` / `FINANCIALS_SYNC_INTERVAL_HOURS` 调用同步脚本；两个值都是 0（默认）时不启动。与 API 进程通过 SQLite WAL 并发读写；同步脚本自带出站限流 |
| `frontend`          | S9 加入                                                                                                                                                                                             |

- 无 LLM Key 时以 mock 模型启动。
- 外部数据源不可达时：如果数据卷里有 `data/snapshots/<日期>/`，设置 `SNAPSHOT_PATH` 用它启动，并在 `/healthz` 标出数据日期；没有快照就以空库启动并提示先同步。快照和下载的 PDF 都**不打进镜像、不进 git**（红线 1），只通过卷挂载。

### 3.3 可观测

- `/api/metrics/summary` 输出真实统计：外部数据源成功率与熔断次数、各类数据最近一次同步时间、按路径分开的 p50 / p95 延迟、平均 token、缓存命中率、降级率、工具成功率、拦截率、平均 ReAct 步数。
- 结构化日志：每行 JSON，带 `trace_id`、`node`、脱敏 `user_id`。
- 可选（二选一）：OpenTelemetry 导出（每个节点一个 span），或接入 Langfuse 一类平台。
- 排障手册 `docs/runbook.md`：3 个可复现案例，每个写"现象 → 查哪个 trace 字段 → 根因 → 修复"（例如"回答缺数字 → trace 显示 Qdrant 降级 → BM25 未召回"、"新闻全是昨天的 → `/healthz` 显示 news stale → scheduler 未启用"）。

### §十二 其它可选扩展

1. **Tool Search**：工具 > 20 时引入（`S2-infra.md §4.5`）。
2. **LoRA 微调（只讲不做）**：能讲清 rank / alpha / target_modules、学习率、PEFT 加载流程，以及"何时不微调"（底座 + Prompt + RAG + 评测优先）。
3. **压测**：`scripts/load_test.py`，并发 20，验证限流、降级、p95，结果进 README。

## 4. 任务

`TASKS.md` → S8：T8-01…T8-05。

## 5. 验收问题

- 在 Kiro 里接入 MCP Server 后能查到茅台 2026Q3 营收吗？非法股票代码会被拒绝吗？`tool_calls` 里记的是 `mcp_client` 吗？能检索到某个用户上传的私有文档吗？（不应该）
- 干净环境 `docker compose up` 后 `/healthz` 正常吗？没有 LLM Key 时能用 mock 模型跑通吗？断网且挂载了快照时能启动吗？
- 开着 `scheduler` 连续请求，会出现写锁报错吗？
- 随便挑一条失败请求，只看 trace 能说出原因吗？

## 6. 讲清楚

1. MCP 和 Function Calling 是什么关系？你项目里两者各在哪？
2. MCP Server 怎么做安全？为什么要复用执行器而不是直接调函数？外部客户端的身份怎么定？
3. Agent 的可观测和普通微服务有什么不同？
4. 一次回答出错，怎么从 trace 定位是检索、工具、数据源还是模型的问题？
