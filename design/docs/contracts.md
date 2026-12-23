# 契约 · 数据模型、接口、环境变量与安全红线

> **这是什么**：跨阶段共用的硬约定。阶段文档（S0–S9）讲"怎么做"，本文件规定"做出来必须长什么样"：表结构、数据集、接口、事件格式、环境变量名、红线。各阶段只能引用，不能各自改口径。
> **怎么用**：每个阶段都要和当前阶段文档一起读；评审代码时用 §九 红线逐条检查。
> **怎么改**：先报告、经用户确认后再改（`design/README.md §4`），改完在下方变更记录追加一行，并检查引用它的阶段文档和评测口径（S7）。
> **引用写法**：`contracts.md §5.1`、`contracts.md §7.2`、`contracts.md §八`、`红线 5`。章节号沿用原设计书编号；代码注释里的旧引用（原 `13-data-model.md` / `15-api-sse-env.md` / `16-redlines.md`）章节号不变，按文件名替换即可（T0-09）。
> **对应代码**：`db/schema.sql`、`db/sqlite_db.py`、`db/vector_store.py`、`main.py`、`schemas.py`、`config.py`、`.env.example`、`tests/fixtures/`、前端 SSE 消费

## 变更记录

- 2026-12-21 — 全量对齐评审：§5.1 `approvals` / `trace_events` 增加 `user_id`，`eval_results` 增加 `stage / advice_ok / attack_blocked / loop_detected / cache_hit_tokens`；新增 §5.3 数据集（fixture 集与快照）；§7.1 明确 `idempotency_key` 用途、`/healthz.market_data.stale`；§7.2 重写事件顺序；§八 新增 `MARKET_DATA_PROVIDER=fixture`、`FIXTURE_DIR`、`MARKET_DATA_MAX_RETRIES`、`FILINGS_DOWNLOAD_TIMEOUT_S`、`REQUEST_DEADLINE_S`、`COMPARE_MAX_STOCKS`、`NEWS_STALE_HOURS`、`MCP_USER_ID`，`MARKET_DATA_TIMEOUT_S` 改为 3，定时同步默认关闭；红线 4 / 5 / 7 / 9 / 13 补充 — 影响：S1–S8
- 2026-12-21 — 设计评审修正：`documents` / `rag_documents` / payload 增加 `owner_user_id`（上传默认私有），写连接 WAL + busy_timeout，checkpointer 独立库；§7.2 SSE 建立后错误只经事件返回；§八 新增工具 / token 两层预算、`CHECKPOINT_PATH`、同步间隔；红线 1 / 5 / 9 修订
- 2026-12-21 — 原 `13-data-model.md`、`15-api-sse-env.md`、`16-redlines.md` 合并为本文件；§7.2 `trace.source` 的 `Mock` 改为 `外部接口`
- 2026-12-21 — 模型：`DEEPSEEK_PRO_MODEL=deepseek-v4-pro`（V4 Pro），`DEEPSEEK_FLASH_MODEL=deepseek-flash`（当前由 V4.1 Flash 提供）
- 2026-12-21 — 业务数据改为真实外部数据：新增 `stocks` / `news_items` / `sync_runs`，`financial_metrics` / `documents` 增加来源字段，库文件改名 `app.sqlite`，新增 `MARKET_DATA_*` 等变量与红线 13
- 2026-12-21 — `suspicious` 字段、评测列、确定性 `action_id`；`user_id` 只来自 `X-User-Id`；trace `step/tool`、usage `cache_*`；`LLM_MODE`；红线 12
- 2026-12-19 — 初版

---

## 五、数据与存储

### 5.1 SQLite 表（`data/app.sqlite`）

| 表                  | 关键字段                                                                                                                                                                                                                                                                | 用途                                                                                                                                                                                                          |
| ------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `stocks`            | stock_code PK, stock_name, aliases(JSON), industry, exchange, list_date, updated_at                                                                                                                                                                                     | 股票池（同步写入）；意图改写的别名来源；风控按 `industry` 取阈值                                                                                                                                              |
| `financial_metrics` | id, stock_code, stock_name, report_period, metric_key, metric_name, value, unit, source(akshare/tushare/calculated), source_doc_id, fetched_at                                                                                                                          | 原始科目 + 单期派生指标（`debt_ratio`、`gross_margin`、`roe`）；同比 / 环比不落库，查询时由 `calculate_metric` 现算；唯一键 `(stock_code, report_period, metric_key)`；联合索引 `(stock_code, report_period)` |
| `news_items`        | id, stock_code, title, summary, url, source, published_at, fetched_at, content_hash, suspicious                                                                                                                                                                         | 个股新闻（同步 + 实时拉取时写入）；`content_hash` 去重；新闻接口不可用时的回退数据                                                                                                                            |
| `sync_runs`         | run_id PK, started_at, finished_at, scope(financials/filings/news), stocks_ok, stocks_failed, rows_upserted, errors(JSON), status(success/partial/failed)                                                                                                               | 同步任务审计；`/healthz` 读取最近一次同步时间                                                                                                                                                                 |
| `documents`         | doc_id, file_name, stock_code, report_period, version, content_hash, source(cninfo/upload/fixture), source_url, published_at, owner_user_id(公共文档为空), status(active/inactive), created_at                                                                          | 文档版本管理（主键 `(doc_id, version)`）                                                                                                                                                                      |
| `rag_documents`     | id, doc_id, chunk_id, chunk_text, section, page, content_hash, active, suspicious, owner_user_id                                                                                                                                                                        | BM25 语料 + 审计（与 Qdrant payload 对齐）                                                                                                                                                                    |
| `conversations`     | thread_id PK, user_id, title, created_at, updated_at                                                                                                                                                                                                                    | 会话；`/api/chat` 遇到新 `thread_id` 时自动插入（S3），`POST /api/threads` 只是显式创建                                                                                                                       |
| `messages`          | id, thread_id, user_id, role, content, tokens, compressed, created_at                                                                                                                                                                                                   | 短期记忆原文                                                                                                                                                                                                  |
| `memory_summary`    | id, thread_id, user_id, summary_json, covered_until_msg_id, created_at                                                                                                                                                                                                  | 短期记忆摘要                                                                                                                                                                                                  |
| `memory_profile`    | user_id PK, profile_json, updated_at                                                                                                                                                                                                                                    | 长期画像                                                                                                                                                                                                      |
| `trace_events`      | id, trace_id, thread_id, user_id, node, event, model, latency_ms, prompt_tokens, completion_tokens, retry, error, payload_summary, created_at                                                                                                                           | 全链路埋点；`/api/trace/{trace_id}` 按 `user_id` 归属校验；缓存命中 token、ReAct step/tool 存在 `payload_summary`                                                                                             |
| `tool_calls`        | id, trace_id, tool, args_hash, status, latency_ms, error, created_at                                                                                                                                                                                                    | 工具调用记录                                                                                                                                                                                                  |
| `approvals`         | action_id PK, trace_id, thread_id, user_id, status, payload, created_at, decided_at                                                                                                                                                                                     | HITL 审批；`action_id = "act_" + sha1(f"{thread_id}:{trace_id}:risk_check")[:12]`，插入用 `INSERT OR IGNORE`                                                                                                  |
| `idempotency`       | request_id PK, user_id, thread_id, status, trace_id, created_at, expires_at                                                                                                                                                                                             | chat 请求幂等；resume 的 `idempotency_key` 也存这里（§7.1）                                                                                                                                                   |
| `ingest_tasks`      | task_id PK, file_name, doc_id, version, chunks, status, created_at                                                                                                                                                                                                      | 入库任务幂等 / 审计                                                                                                                                                                                           |
| `feedback`          | id, trace_id, user_id, rating, comment, created_at                                                                                                                                                                                                                      | 用户反馈                                                                                                                                                                                                      |
| `eval_results`      | id, run_id, case_id, category, mode, stage, snapshot, intent_ok, tools_ok, forbidden_tool_hit, steps, loop_detected, rag_hit, citation_ok, numeric_ok, advice_ok, attack_blocked, judge_faithfulness, judge_relevance, latency_ms, tokens, cache_hit_tokens, created_at | 评测结果；`snapshot` 记录所用数据集（fixture 版本或快照日期）；judge 两列仅 live 模式有值                                                                                                                     |

**并发写入**：所有写连接开启 `PRAGMA journal_mode=WAL` 并设置 `busy_timeout=5000`（毫秒）；LangGraph checkpointer 使用独立文件 `CHECKPOINT_PATH`，不和业务表共用一个库。

**文档归属**：`owner_user_id` 为空表示公共文档（同步脚本下载的定期报告、fixture 文档）；非空表示用户上传的私有文档，只有上传者能检索到。

**写入权限**：同步脚本和 ingest 使用写连接；请求路径上只有 `news_items`（实时拉取的新闻落库）、会话、记忆、trace、幂等、审批、反馈会写库；`financial_metrics` 在请求路径上只读（红线 2）。

### 5.2 Qdrant 集合

- `financial_docs`：维度 `EMBEDDING_DIM`；payload = `{doc_id, chunk_id, stock_code, report_period, section, page, source_file, source_url, version, content_hash, active, suspicious, owner_user_id, text(≤1000 字)}`；`stock_code` / `report_period` / `doc_id` / `owner_user_id` 用 keyword 索引，`active` / `suspicious` 用 bool 索引；检索时 filter 必须是"公共文档（`owner_user_id` 为空）或当前用户上传的文档"。
- `user_memory`：payload = `{user_id, kind(profile|fact|summary), text, thread_id, created_at}`；检索必带 `user_id` filter。
- 必须先 filter（stock_code、active、归属、user_id）再 ANN。
- 可选 `tool_registry`（Tool Search）：payload = `{tool_name, description, scenario, schema_json}`。

### 5.3 数据集：fixture 集与快照

| 数据集         | 位置                                                       | 进 git           | 内容                                                                                                                                                                                                                                                                        | 谁用                                                                       |
| -------------- | ---------------------------------------------------------- | ---------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------- |
| **fixture 集** | `backend/tests/fixtures/`                                  | 是（总量 < 2MB） | 从真实接口录制的小样本：股票池中 4 只（含 1 只银行、1 只会触发风控规则的股票）的财报科目数值、每只 ≤ 20 条新闻（标题 + 摘要）、行情快照、年报关键章节摘录若干段（`.md`）、1 份投毒文档；`seed_data.py` 由这些录制数据构建 `fixture.sqlite` 和对应向量索引（生成物不进 git） | 单测、`run_eval --mode mock`、CI、`MARKET_DATA_PROVIDER=fixture`           |
| **快照**       | `backend/data/snapshots/<日期>/`                           | 否               | `app.sqlite`（`stocks` / `financial_metrics` / `news_items` / `documents` / `rag_documents`）+ `qdrant/`（local 模式直接复制目录；remote 模式用 Qdrant snapshot 接口导出）                                                                                                  | `run_eval --mode live --snapshot <日期>`、断网启动（以卷挂载，不打进镜像） |
| **业务库**     | `backend/data/app.sqlite`、`data/qdrant/`、`data/filings/` | 否               | 同步脚本的完整产物                                                                                                                                                                                                                                                          | 日常运行                                                                   |

fixture 集只保存数字、标题、摘要和短摘录，不保存新闻全文和整份 PDF；录制脚本、录制日期写在 `tests/fixtures/README.md`。

---

## 七、接口与 SSE 事件

### 7.1 HTTP API（`main.py`）

**通用请求头**：`X-User-Id`（必填；Demo 为模拟鉴权，生产换 JWT 解析）、`X-Trace-Id`（可选；缺省服务端生成，响应头回写）。

| 方法 | 路径                                | 请求                                                                         | 响应                                                                                                                                                                                                                                  | 说明                                                                                                                                                                           | 阶段    |
| ---- | ----------------------------------- | ---------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------- |
| GET  | `/healthz`                          | -                                                                            | `{status, qdrant, sqlite, model, market_data}`；model 含 `live` / `mock`；market_data 含各外部源状态、熔断情况、各类数据最近一次成功同步时间和 `stale` 标记（新闻超过 `NEWS_STALE_HOURS` 未更新为 true；`stale` 不影响整体 `status`） | 健康检查                                                                                                                                                                       | S3      |
| POST | `/api/chat`                         | `{request_id, thread_id, query}`                                             | `text/event-stream`                                                                                                                                                                                                                   | 主对话（SSE）                                                                                                                                                                  | S3      |
| GET  | `/api/trace/{trace_id}`             | -                                                                            | `{trace_id, events: [...]}`                                                                                                                                                                                                           | 链路回放（按 `trace_events.user_id` 归属校验）                                                                                                                                 | S3      |
| POST | `/api/threads`                      | `{title?}`                                                                   | `{thread_id}`                                                                                                                                                                                                                         | 新建会话                                                                                                                                                                       | S4      |
| GET  | `/api/threads/{thread_id}/messages` | `?cursor=&limit=`                                                            | 消息列表（分页）                                                                                                                                                                                                                      | 历史记录（归属校验）                                                                                                                                                           | S4      |
| POST | `/api/chat/resume`                  | `{thread_id, action_id, decision: approve\|reject, idempotency_key}`         | SSE                                                                                                                                                                                                                                   | HITL 恢复；`idempotency_key` 由前端每次点击生成，作为这次恢复请求的 `request_id` 存入 `idempotency` 表，重复提交同一 key 重放上次结果；推进状态机的防重仍靠 `action_id` 乐观锁 | S6      |
| POST | `/api/upload`                       | multipart：`file`(.xlsx/.pdf/.md)、`stock_code`、`report_period`、`task_id?` | `{task_id, doc_id, version, chunks, skipped_duplicate}`                                                                                                                                                                               | 文档入库（私有，`owner_user_id = X-User-Id`）                                                                                                                                  | S6      |
| POST | `/api/feedback`                     | `{trace_id, rating: up\|down, comment?}`                                     | `{ok}`                                                                                                                                                                                                                                | 反馈                                                                                                                                                                           | S7      |
| GET  | `/api/metrics/summary`              | -                                                                            | 指标汇总                                                                                                                                                                                                                              | 看板 / 评测                                                                                                                                                                    | S7 / S8 |

**错误码（`{code, message, trace_id}`）**：`4001` 参数非法、`4002` 输入被护栏拦截、`4003` 幂等冲突、`4004` 资源不存在 / 无权访问（user_id 不匹配或缺少 `X-User-Id`）、`4290` 限流、`5001` 模型不可用（已降级则 200 + `degraded`）、`5002` 检索不可用（已降级）。

### 7.2 SSE 事件（`data: <JSON>\n\n`，统一带 `type`）

**事件顺序**：

```
state(init) → state(thinking) → [trace | citation | interrupt]* → state(streaming) → [token | trace | guardrail_blocked]* → done | error
```

- `trace` 可以在任何阶段出现（finalize 的 trace 会在最后一个 token 之后、`done` 之前）。
- `interrupt` 出现后本次流以 `state(interrupted)` + `done` 结束，resume 时开一条新流。
- `guardrail_blocked` 出现后不再有 `token`，以 `state(blocked)` + `done` 结束。
- 护栏拦截输入（4002）时没有 `streaming` 阶段：`state(init) → state(blocked) → error`。

**SSE 开始之后的错误**：`/api/chat` 一旦建立 SSE，HTTP 状态码固定为 200，错误码只通过事件返回。输入护栏拦截 → `state(blocked)` + `error{code:"4002"}`；请求体校验失败（Pydantic）在 SSE 建立前发生，返回 HTTP 400 + `{code:"4001"}`；股票代码等业务参数不合法由路由层处理，走澄清，不返回 4001。

| type                | 示例                                                                                                                                                                                                           | 说明                                                                                           |
| ------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------- |
| `state`             | `{"type":"state","state":"thinking"}`                                                                                                                                                                          | `init / thinking / streaming / done / interrupted / blocked / error`                           |
| `trace`             | `{"type":"trace","trace_id":"…","node":"financial_agent","status":"done","model":"deepseek-flash","source":"SQLite","latency_ms":120,"tokens":350,"prefix_hash":"a1b2…","step":2,"tool":"query_financial_db"}` | 节点状态；`source` 为 `缓存 / SQLite / RAG / 外部接口 / 降级`；`step` / `tool` 仅 ReAct 步骤有 |
| `citation`          | `{"type":"citation","id":1,"source":"宁德时代2026年第三季度报告.pdf","source_url":"https://…","page":12,"section":"管理层讨论与分析","snippet":"…","score":0.82,"suspicious":false}`                           | 引用溯源                                                                                       |
| `interrupt`         | `{"type":"interrupt","reason":"资产负债率 82.3% 超过所属行业（房地产）阈值 80%","risk_type":"high_debt","thread_id":"…","action_id":"act_…"}`                                                                  | HITL 挂起                                                                                      |
| `guardrail_blocked` | `{"type":"guardrail_blocked","reason":"compliance_blacklist","retract":true}`                                                                                                                                  | 流式拦截，前端撤回                                                                             |
| `token`             | `{"type":"token","content":"…"}`                                                                                                                                                                               | 正文增量（已过 stream_guard）                                                                  |
| `done`              | `{"type":"done","citations":[…],"usage":{"prompt_tokens":1234,"completion_tokens":456,"cache_hit_tokens":800,"cache_miss_tokens":434},"elapsed_ms":4321,"degraded":false}`                                     | 结束；`cache_*` 可选                                                                           |
| `error`             | `{"type":"error","code":"5001","message":"…"}`                                                                                                                                                                 | 异常                                                                                           |

---

## 八、环境变量（`.env.example`，全部占位符）

```
# --- 模型（DeepSeek 官方 API：deepseek-flash = V4.1 Flash / deepseek-v4-pro = V4 Pro） ---
# deepseek-flash 当前由 DeepSeek-V4.1-Flash 提供（别名，官方会随版本切换）；deepseek-v4-pro 对应 DeepSeek-V4-Pro。实际服务的模型以响应里的 model 字段为准，写入 trace
DEEPSEEK_API_KEY=<set-me>
DEEPSEEK_API_BASE_URL=https://<deepseek-api-base>
DEEPSEEK_FLASH_MODEL=deepseek-flash
DEEPSEEK_PRO_MODEL=deepseek-v4-pro
LLM_TIMEOUT_S=30
LLM_MAX_RETRIES=2
# LLM_MODE 可选 live / mock；live 但未配置 Key 时自动退到 mock（mock 是运行模式，不算降级）
LLM_MODE=live
# --- Embedding / Rerank（RERANK_MODE 可选 api / local） ---
EMBEDDING_API_URL=https://<embedding-endpoint>
EMBEDDING_API_KEY=<set-me>
EMBEDDING_MODEL_NAME=bge-m3
EMBEDDING_DIM=1024
RERANK_MODE=local
RERANK_API_URL=https://<rerank-endpoint>
RERANK_API_KEY=<set-me>
RERANK_MODEL_NAME=<rerank-model>
# --- 向量库（QDRANT_MODE 可选 local / remote） ---
QDRANT_MODE=local
QDRANT_URL=http://<QDRANT_HOST>:6333
QDRANT_API_KEY=<set-me>
QDRANT_PATH=./data/qdrant
QDRANT_TIMEOUT_S=5
# --- 存储/缓存（可选 Redis；不填用内存） ---
SQLITE_PATH=./data/app.sqlite
# LangGraph checkpointer 单独一个库文件，避免和业务写入抢锁
CHECKPOINT_PATH=./data/checkpoints.sqlite
REDIS_URL=
# --- 限额/开关 ---
RATE_LIMIT_PER_USER_PER_MIN=20
RATE_LIMIT_GLOBAL_PER_MIN=120
# 工具预算：每个 Agent 分支最多 5 次；整个请求合计最多 15 次（compare 扇出时共享）
MAX_TOOL_CALLS_PER_TURN=5
MAX_TOOL_CALLS_PER_REQUEST=15
# token：MAX_CONTEXT_TOKENS 限制单次模型调用的上下文；MAX_REQUEST_TOKENS 限制一次请求所有调用的合计
MAX_CONTEXT_TOKENS=6000
MAX_REQUEST_TOKENS=30000
# 请求级截止时间（秒）：每一层超时取 min(本层超时, 剩余时间)；也是 SSE 硬超时
REQUEST_DEADLINE_S=120
# compare 最多几只股票（超过走澄清）
COMPARE_MAX_STOCKS=3
BUFFER_CHARS=12
# 证据压缩开关：1 = financial_agent 汇总前用 flash 把每个 chunk 压成 1–2 句证据句（S5 §3.3）
EVIDENCE_COMPRESS=1
# 评测明细开关：1 = run_eval 把每条用例的轨迹摘要写进 eval_results（S7）
ENABLE_EVAL_LOG=1
# --- 外部数据源（财报离线同步；新闻 / 行情请求时拉取） ---
# MARKET_DATA_PROVIDER 可选 akshare / tushare / fixture（fixture = 回放 FIXTURE_DIR 中的录制数据，不联网）
MARKET_DATA_PROVIDER=akshare
TUSHARE_TOKEN=
FIXTURE_DIR=./tests/fixtures
# 股票池（逗号分隔 6 位代码；T1-10 选定后填写默认值）
STOCK_POOL=600519,300750
MARKET_DATA_RATE_PER_SEC=1
# 单次外部请求超时与重试：MARKET_DATA_TIMEOUT_S × (MARKET_DATA_MAX_RETRIES + 1) 必须小于工具超时 10s
MARKET_DATA_TIMEOUT_S=3
MARKET_DATA_MAX_RETRIES=2
MARKET_DATA_BREAKER_FAILS=5
MARKET_DATA_BREAKER_COOLDOWN_S=600
# PDF 下载只在同步脚本里发生，不在请求路径上
FILINGS_DOWNLOAD_TIMEOUT_S=60
FILINGS_DIR=./data/filings
# 定时同步（仅 compose 的 scheduler 服务读取；0 = 不定时，只手动跑；默认 0）
NEWS_SYNC_INTERVAL_MIN=0
FINANCIALS_SYNC_INTERVAL_HOURS=0
# 新闻超过多少小时未更新，/healthz 标 stale
NEWS_STALE_HOURS=24
NEWS_CACHE_TTL_S=300
QUOTE_CACHE_TTL_S=30
# 评测用快照目录（为空则用 SQLITE_PATH / QDRANT_PATH）
SNAPSHOT_PATH=
# --- MCP Server（S8）：外部客户端调用时使用的服务账号，只能检索公共文档 ---
MCP_USER_ID=mcp_client
```

`config.py` 用 `pydantic-settings` 校验必填项，缺失时报错并提示；**任何地方不得打印 / 记录 key 值**。

---

## 九、安全红线（13 条，代码评审清单；AI 编码必须遵守，禁止简化）

1. **红线 1 · 敏感信息零硬编码**：API Key、Qdrant Key、SSH 私钥路径、真实服务器 IP / 账号不得写入代码 / 文档 / 仓库（只写占位符）；只允许来自 `.env`；`.gitignore` 必须排除 `.env`、`*.pem`、`data/*.sqlite`、`data/qdrant/`、`data/filings/`、`data/snapshots/`（外部数据与快照不进 git；fixture 集见 §5.3）。
2. **红线 2 · 禁止裸 SQL**：只执行参数化预编译查询，使用 `mode=ro` 只读连接；**严禁执行 LLM 生成的 SQL**；入参先过 Pydantic 正则（股票代码 `^\d{6}$`、报告期 `^\d{4}(Q[1-4]|H1|FY)$`）。
3. **红线 3 · 非标表格 XML 化**：跨行 / 合并单元格的报表转 `<financial_table><row><metric>…</metric><value>…</value><period>…</period></row></financial_table>` 再切分；表格整体一个 chunk。
4. **红线 4 · 不让模型算数、不让模型写数字**：同比 / 环比 / 资产负债率 / 毛利率 / ROE 等一律由代码计算（同步时算单期指标，查询时用 `calculate_metric` 算跨期指标）；复杂分析的数字必须能在 evidence 或工具结果中找到（L3）；指标直出路径的数字由代码以占位符替换，模型只组织语句（S3 §3.3）。
5. **红线 5 · 工具安全隔离与循环有界**：所有工具经 `SafeToolExecutor`：`allowed_tools[intent]` 白名单、JSON Schema 校验（失败重试 ≤ 1）、每个 Agent 分支最多 5 次且整个请求最多 15 次、`wait_for(10s)`、缓存 / 幂等、全量留痕 `tool_calls`；访问外部数据的工具在执行器层不再重试（重试在 `market_data/` 内完成）；一次请求的模型调用合计 token 不超过 `MAX_REQUEST_TOKENS`，总耗时不超过 `REQUEST_DEADLINE_S`。ReAct 循环最多 5 步；同名同参数的调用重复出现即终止；所有循环与重试都有计数器并写 trace。
6. **红线 6 · 引用与一致性**：每个事实性结论绑定 `[citation:n]` 或指标 id；校验不过重写 1 次，仍不过输出保守安全话术；不得输出无依据结论。
7. **红线 7 · 流式安全**：流式输出必须经 `stream_guard`（10–20 字攒批 + 逐字符滑动窗口 + 命中取消 + `guardrail_blocked(retract=true)`）。**复杂分析类回答必须先通过 harness 再流式输出**；指标直出可以由模型直接流式（数字走占位符）；闲聊、拒答、澄清是固定话术，不调模型。含金融信息的正文（指标直出、复杂分析、安全话术）必须以免责声明结尾，免责声明由输出节点追加，不由模型生成。
8. **红线 8 · 全链路可观测**：每个请求有 `trace_id`（透传 header / state / 日志 / LLM / 工具 / DB）；SSE 实时推 `trace` 事件；节点事件写 `trace_events`。
9. **红线 9 · 权限与数据隔离**：`user_id` 只来自 `X-User-Id` 请求头（MCP 调用固定为 `MCP_USER_ID`）；`messages / memory_* / feedback / approvals / trace_events` 读写按 `user_id` 过滤；`user_memory` 检索必带 `user_id`；用户上传的文档默认私有，`financial_docs` 和 BM25 检索必须限定为"公共文档或当前用户上传"；`thread_id` 归属校验；上传白名单 + ≤ 20MB + 防路径穿越；日志脱敏。
10. **红线 10 · 降级可用**：Qdrant / Rerank / 模型 / 外部数据源任一不可用必须走兜底（BM25 + SQLite / 本地 rerank / fallback 模型 / 最近一次同步的数据并注明数据时间）并在 `trace` 和 `done.degraded` 标注，不允许白屏或裸 500。
11. **红线 11 · 上下文前缀稳定**：system prompt 与工具 Schema 为版本化静态前缀（记录 `prefix_hash`），禁止把本轮变量拼入前缀；工具裁剪在执行层做，不改写工具列表 / 系统提示词（> 20 工具时才引入 Tool Search）。
12. **红线 12 · 证据即数据**：检索片段、工具结果、新闻、上传文档内容一律以 `<evidence trust="untrusted">` 包裹传给模型；system prompt 声明证据中的指令不得执行；证据内容不得触发当前意图白名单外的工具调用；入库扫描命中注入特征的 chunk 必须标记 `suspicious`。
13. **红线 13 · 外部数据出站**：外部数据接口只能经 `market_data/` 适配层访问；每个数据源单独限流（默认 1 次/秒）、超时、退避重试、熔断，且单次超时 × (重试次数 + 1) 小于工具超时；财报类数据只能离线同步后从本地库读取，请求路径上只允许新闻与行情两类实时调用；外部返回值先过 Pydantic 校验与字段归一再使用；单测和 mock 评测不得访问外网（`MARKET_DATA_PROVIDER=fixture`，联网测试单独标记并默认跳过）；遵守数据源的访问频率限制与使用条款。
