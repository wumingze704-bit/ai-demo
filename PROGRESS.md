# 📌 进度文档 · stock-agent-demo（ai-demo 工程）

> 本文件是 **ai-demo 工程的进度与交接单**，由 AI 在每次涉及本工程的对话中**自动读取 / 自动更新**（不需要用户点名）。
> 规则：`.clinerules/progress-tracker.md` ｜ Skill：`.clinerules/skills/ai-demo-progress-tracker/SKILL.md`
>
> **新对话第一步：读本文件 → 读 `design/README.md`（按「§3 最小阅读包」挑当前窗口的 docs）→ 按「上次停点 / 下一步」继续。**

- 最后更新：2026-12-20（W2 核心基础设施完成）
- 维护者：AI（自动维护；用户也可手改）
- **当前阶段：W0 + W1 + W2 完成 ✅，下一步 = W3 Agent 编排与接口（T3-01 起）**
- 一句话状态：W0 脚手架/文档/配置/模型/示例数据 + W1 数据与检索底座 + W2 核心基础设施（`core/{tracing,llm_router,cache,rate_limit,tool_executor,guardrails,stream_guard,idempotency}.py`、`tools/{registry,builtin}.py` + 7 个新测试文件）已落地；全量 **126 项单测通过**（59 W0/W1 + 67 W2）；`ai-demo` 仓库在 `develop` 分支，W1+W2 代码/测试/文档已一并提交并推送 `origin/develop`（含 `design/`、`TASKS.md`、`PROGRESS.md`）。

---

## 1. 窗口状态（W0–W6，来自 `design/docs/18-roadmap.md`）

| 窗口 | 内容 | 状态 |
| --- | --- | --- |
| **W0** | 脚手架与文档（README、HANDOVER、目录、`requirements.txt`、`.env.example`、`config.py`、`schemas.py`、`scripts/seed_data.py`） | ✅ 完成（2026-12-19） |
| W1 | 数据与检索底座（SQLite schema+seed、Qdrant compose、`parser/chunker/ingest`、`bm25_index`、`retriever`、`rerank`） | ✅ 完成（2026-12-19） |
| **W2** | 核心基础设施（`llm_router`、`tool_executor`、`guardrails`、`stream_guard`、`rate_limit`、`cache`、`tracing`、`idempotency`） | ✅ 完成（2026-12-20） |
| W3 | Agent 编排与接口（`prompts`、`intents`、`memory`、`harness`、`nodes`、`graph`、`main.py` SSE/resume/upload） | ⬜ 未开始 |
| W4 | 评测与测试（`golden_questions.jsonl`、`run_eval`、`badcase_report`、pytest） | ⬜ 未开始 |
| W5 | 前端工作台（React 19 + TS + Tailwind 三栏） | ⬜ 未开始 |
| W6 | 可选加分项（Java BFF / Tool Search / LoRA / 压测） | ⬜ 未开始 |

图例：⬜ 未开始 ｜ 🟡 进行中 ｜ ✅ 完成 ｜ ⏸ 暂停

---

## 2. 上次停点（Last checkpoint）—— 新对话从这里续

- **正在做的事**：无（W2 已收尾，等待进入 W3）
- **已完成到哪一步**：**W0 + W1 + W2 全部完成**（T0-01…T0-08、T1-01…T1-08、T2-01…T2-08 均 `[x]`）：
  - W0（略，见 §3）：目录骨架、文档、`.env.example`/`requirements.txt`/`pytest.ini`、`config.py`/`schemas.py`/`dependencies.py`/`seed_data.py`、示例数据。
  - W1 数据与检索底座：
    - `backend/app/db/schema.sql`：14 表（13 §5.1 列名对齐；`documents` 主键 `(doc_id, version)` 支持多版本；`trace_events` 含 `payload_summary`；联合索引 `idx_financial_metrics_stock_period`）
    - `backend/app/db/sqlite_db.py`：`connect_readonly`（`mode=ro` + `PRAGMA query_only=ON`）、`connect_write`、`init_schema`、`query_financial_db`（4 个固定 SQL 模板 + `?` 占位 + 正则校验 → `InvalidQueryParam`）、`list_report_periods`、`fetch_active_chunks`、`explain_query_plan` / `financial_metrics_plan`
    - `deploy/docker-compose.qdrant.yml` + `deploy/qdrant/production.yaml`：占位符（`${QDRANT_API_KEY}`/`${QDRANT_DATA_DIR:-./qdrant_storage}`）、镜像固定 `v1.12.4`、`mem_limit: 1536m`、端口只绑 `127.0.0.1`、int8 标量量化；`docker compose config --quiet` 退出码 0
    - `backend/app/db/vector_store.py`：`VectorStore`（local/remote、`timeout=5s`、`ensure_collections` 建 `financial_docs` / `user_memory` + payload 索引 + int8 量化、`upsert_financial_chunks`、`mark_doc_version_inactive`、`search_financial_docs`（先 filter 再 ANN，`query_points`）、`health`/`list_collections`、`VectorStoreUnavailable` 降级信号、`from_settings` / `default_vector_store`）
    - `backend/app/rag/parser.py`：`parse_xlsx`（openpyxl，合并单元格/多级表头 → 叶子表头列映射）/`parse_pdf`（pdfplumber，`find_tables` + `outside_bbox` 扣表格、折行合并）/`parse_file`；`<financial_table><row><metric><value><period>` XML（红线 3）；去噪（页码/页眉/公章水印）；全角字母数字归一（保留中文标点）
    - `backend/app/rag/chunker.py`：`chunk_document` → `TextChunk`（400–800 字、overlap 80–120、表格整表一 chunk、章节/段落边界、小 chunk 合并、语义完整性合并 ≤2 次、`content_hash=sha1(text)`）
    - `backend/app/rag/embedding.py`：`EmbeddingClient`（`EMBEDDING_*`，API + 本地哈希向量兜底 `degraded=True`）、`local_hash_embedding`
    - `backend/app/rag/bm25_index.py`：`tokenize_zh`（英文/数字词 + 中文二元组）、`Bm25Doc`、`BM25Index`（`rank_bm25.BM25Plus`，`from_sqlite`、`get_top_n` 带 stock_code/report_period 过滤）
    - `backend/app/rag/ingest.py`：`ingest_file`（`doc_id=sha1(file_name)`、`version` 递增、`task_id=sha1(content)+code+period` 幂等、同内容指纹跳过、Qdrant+SQLite 双写、Qdrant 不可用降级仅写 SQLite）、`compute_doc_id`/`compute_task_id`/`compute_file_hash`/`build_chunk_id`、`IngestResult`
    - `backend/app/scripts/ingest_docs.py`：`ingest_seed_docs` / `parse_seed_file_name` / CLI（默认 4 份 xlsx；`--formats xlsx,pdf`、`--db`、`--qdrant-path`、`--seed-dir`）
    - `backend/app/rag/rerank.py`：`Candidate`、`rerank_local`（0.6*归一化BM25(`s/(s+0.8)`) + 0.4*余弦）、`rerank`（api 失败 → 本地兜底 `degraded=True`）、`RERANK_SCORE_THRESHOLD=0.35`
    - `backend/app/rag/retriever.py`：`rewrite_query`（指标同义词 + 公司别名/代码 + 报告期 + slots）、`_rrf_merge`（k=60，去重 Top20）、`Citation`（`to_event_dict` 对齐 §7.2）、`RetrievalResult`、`Retriever.retrieve`（BM25+向量 → RRF → Rerank → 阈值 0.35 → Top3–5 → citation；无依据 `rag_hit=false` + `FALLBACK_MESSAGE`；降级原因写 `debug.degraded_reasons`）、`default_retriever`
    - 单测：`tests/test_sqlite_db.py`(6)、`test_deploy_config.py`(2)、`test_vector_store.py`(7)、`test_parser.py`(6)、`test_chunker.py`(7)、`test_ingest.py`(6)、`test_retriever.py`(8)；**全量 59 passed**
    - 示例数据：`backend/data/seed.sqlite`（14 表；`financial_metrics` 40 / `documents` 12（seed 8 + ingest 4）/ `rag_documents` 12 / `ingest_tasks` 4）、`backend/data/qdrant/`（`financial_docs` + `user_memory`；4 文档 × 3 chunk 已入库）
  - W2 核心基础设施（2026-12-20，T2-01…T2-08）：
    - `backend/app/core/tracing.py`：`resolve_trace_id`（显式 > 上下文 > uuid4 hex）、`Tracer.emit` / `node_wrapper`（同步+异步，start/done/error + latency）、`TraceStore` 写/回放 `trace_events`（含 `payload_summary` 脱敏摘要 hash/chars/preview + source/prefix_hash）、`fetch_trace_events`、`make_sse_trace_event`（§7.2 字段）；写库失败只告警（红线 10）
    - `backend/app/core/llm_router.py`：§1.4 `PURPOSE_ROUTES`（intent/query_rewrite/slot_extract/tool_args → flash 0/512/8s；sentiment_summary/reflection → flash 0.2|0/1024/15s；chief_analyst → pro 0.2/2048/30s → 失败切 flash）；DeepSeek 官方 `{base}/chat/completions` 直连 httpx（无 OpenAI SDK/兼容平台）；指数退避重试 ≤`LLM_MAX_RETRIES`（2）+ `asyncio.wait_for` 超时 + `Semaphore(8)` + pro→flash 重试 1 次 + token 计量 + `trace_events`（source=降级）；无配置/失败返回 `ok=False, degraded=True` 不抛异常；Key 脱敏
    - `backend/app/core/cache.py`：`MemoryStore` / `RedisStore` / `FallbackStore`（Redis 缺失/失败回退内存）、`RESULT_TTL_S=300`、`METRIC_TTL_S=600`、`result_cache` / `metric_cache` / `default_cache`、`result_cache_key(user_id, query, slots)` / `metric_cache_key`（sha1 稳定 key，不落明文 query）
    - `backend/app/core/rate_limit.py`：`TokenBucket`（容量=每分钟配额）、`RateLimiter`（用户桶 20/min + 全局桶 120/min，先双桶通过再扣减；`RedisRateLimitBackend` Lua 原子脚本；Redis 失败熔断回退内存）、`RateLimitDecision`、`retry_after_headers`、`ERROR_CODE_RATE_LIMITED=4290`、`from_settings` / `default_rate_limiter`
    - `backend/app/tools/registry.py`：`ToolSpec`（name/description/parameters/allowed_intents/timeout_s=10/max_calls_per_turn=5/idempotent/cache_ttl/read_only/source）、`ToolRegistry`（稳定排序 `llm_schemas`、`allowed_tools_for`）、`ALLOWED_TOOLS`（9 intent 白名单：chitchat/out_of_scope 空、unknown 仅 ask_clarify）、`ToolPayload`、`json_schema_for`、`ToolExecutionError`/`ToolUnavailableError`
    - `backend/app/tools/builtin.py`：`ToolContext`（db_path/retriever/sentiment_path/sentiment_scenario=auto/settings）、5 参数模型（Pydantic `extra=forbid` + 正则/枚举）+ 5 handler：`query_financial_db`（SQLite）、`search_financial_docs`（Retriever，DI-001 透传槽位）、`fetch_market_sentiment`（mock；auto 场景=最新期资产负债率>80% → high_risk；window 累计 1d/7d/30d；未知标的降级空数据）、`calculate_metric`（yoy/qoq/debt_ratio/margin 代码执行器）、`ask_clarify`；`build_default_registry()`（cache_ttl：query 600 / search 300 / sentiment 60）
    - `backend/app/core/tool_executor.py`：`SafeToolExecutor`（白名单 → 预算熔断 → schema 校验重试 ≤1（`args_retry_fn`）→ 缓存（命中 source="缓存"）→ `wait_for` 超时重试 1 → envelope `{ok,data,source,confidence,latency_ms,error}` → `tool_calls` 全量留痕（args_hash 非原文））、`ToolBudget`、`ToolResult`、`build_default_executor`
    - `backend/app/core/guardrails.py`：`InputGuardrail`（注入/越权/长度 500 → 4002）、`ComplianceGuardrail`（`check`/`rewrite`/`ensure_disclaimer`；命中句替换为固定合规句 + 免责声明必带）、`load_guardrails`（默认词表 + `blacklist.json` 追加；兼容 `app/prompts/` 与 `app/guardrail/`）、`get_disclaimer`、`guardrail_blocked_event`
    - `backend/app/core/stream_guard.py`：`StreamGuard`（`BUFFER_CHARS=12`，批次 10–20 优先标点边界，尾部保留 `max(最长敏感词,6)` 窗口；逐字符滑动检测；命中丢弃缓冲 + `partial` 内部属性 + 返回 `guardrail_blocked(retract=true)`；`finish` 冲刷）、`guard_stream`（异步流包装，命中即 break + `aclose()` 取消上游）、`SSE_HEARTBEAT_S=15` / `REQUEST_HARD_TIMEOUT_S=120` / `HEARTBEAT_COMMENT`
    - `backend/app/core/idempotency.py`：`ChatIdempotencyStore`（`acquire`：proceed / conflict 4003(running) / replay(done, replayed=True) / forbidden 4004(换 user)；TTL 600s；`mark_done`/`mark_failed`/`purge_expired`）、`ApprovalStore`（`create`/`get`/`resume` 乐观锁 applied→should_advance / duplicate / conflict 4003 / not_found|forbidden|expired 4004、`mark_resumed`/`mark_ended`、`expire_stale`、payload 脱敏；TTL 1800s）、ingest 辅助（`ingest_task_record`/`is_duplicate_ingest`/`compute_ingest_task_id`）
    - 单测：`test_tracing.py`(6)、`test_llm_router.py`(9)、`test_cache_rate_limit.py`(10)、`test_tool_executor.py`(13)、`test_guardrails.py`(10)、`test_stream_guard.py`(10)、`test_idempotency.py`(9)；**全量 126 passed**（W0/W1 59 + W2 67）
- **中断时的关键上下文**：
  - 交接细节看根目录 `HANDOVER.md`（文件清单 / 函数签名 / 待确认问题）
  - seed 选型：2 家公司 = `600519 贵州茅台`（正常）+ `300750 宁德时代`（**高风险样例：2026Q3 资产负债率 85.0%**）；2 期 = `2026Q2` / `2026Q3`
  - 数据重建顺序：先 `cd backend; python app/scripts/seed_data.py`（**会重建 seed.sqlite**，清空 rag_documents/ingest_tasks）→ 再 `python -m app.scripts.ingest_docs`（默认入库 4 份 xlsx；重复执行 `skipped_duplicate`）
  - 新装依赖（W1 实装）：`rank-bm25 0.2.2`、`pdfplumber 0.11.11`、`qdrant-client 1.20.1`（`requirements.txt` 已含；本机 Python 3.11.9）
  - 无 `.env` 时：`default_vector_store()/default_embedding_client()/default_retriever()/ingest_docs._default_settings()` 回落 `Settings()` 默认（local Qdrant `backend/data/qdrant` + 本地哈希 embedding → 结果标 `degraded=True`）；`get_settings()` 仍会抛 `SettingsError`（预期）
  - 设计问题 **DI-001 / DI-002 / DI-003 已由用户确认并修改**（2026-12-19）：见 `reports/design-issues.md`；W1 **无新增 DI**（`active` payload 索引改 BOOL、`documents` 复合主键属实现细化，已记 §6 决策）
  - W2 新增（2026-12-20）：详情见 `HANDOVER.md`「W2 已创建 / 修改的文件」与「W2 核心类 / 函数签名」；**无新依赖**（沿用已装 `httpx` 等，`redis` 仍可选、未安装时自动回退内存）；
  - W2 无 `.env` 时：`LLMRouter` 可构造但 `complete()` 直接返回 `ok=False, degraded=True`（不发网络请求）；`default_llm_router()` / `RateLimiter.from_settings()` / `ToolContext` 均可无 `.env` 运行；
  - W2 设计问题 **DI-004 / DI-005 待确认**（见 `reports/design-issues.md`）：实现已按契约 15 落地 / 做目录兼容，不阻塞 W3
- **下一步（按 `TASKS.md` 编号顺序）**：
  1. **T3-01**（`agents/prompts.py` + `prompts/`：`rules.json` / `blacklist.json` / `disclaimer.txt` + 各节点版本化 system prompt + `prefix_hash`）→ T3-02 … T3-09（W3 Agent 编排与接口，阅读包见 `design/README.md` §3 W3 行）
  2. 之后 **W4/W5**（W6 可选）

---

## 3. 已完成（Done）

- [x] 设计书（对照 `../info/00_面试考点总览.md` 的 24 个面试视频考点完成优化）
- [x] 设计书拆分为 22 篇解耦文档：`design/docs/00-goals.md` … `21-mapping.md`（**SSOT**）
- [x] `design/README.md`：文档地图 / 按窗口最小阅读包 / 修改流程 / 依赖图
- [x] `design/tools/merge_design_docs.py`：按需合并单文件（`design.full.md`，默认不保留）
- [x] 清理历史单文件（旧版单文件设计稿已删）
- [x] 仓库根 `.gitignore`：忽略本地配置/凭据（`.env*` 保留 `.env.example`、`*.pem` 等）、本地数据/产物、`.clinerules/`、`reports/`；**2026-12-20 用户要求后 `design/`、`TASKS.md`、`PROGRESS.md` 纳入 git**（`design/design.full.md` 派生文件仍忽略）
- [x] 本进度文档 + 自动规则 + Skill（`.clinerules/...`）
- [x] `TASKS.md` 实施任务清单（W0–W6，共 55 项任务，按 `T<窗口>-<序号>` 顺序执行）+ 收尾 5 项汇报规则
- [x] **W0 脚手架与文档（T0-01 … T0-08，2026-12-19）**：目录骨架 + `__init__.py`；根 `README.md` / `HANDOVER.md` / `DESIGN_SPEC.md`；`backend/.env.example` + `requirements.txt` + `pytest.ini`；`app/config.py`、`app/schemas.py`、`app/dependencies.py`、`app/scripts/seed_data.py`；生成 `seed.sqlite` / `seed/*.xlsx|pdf`（8）/ `sentiment_mock.json`；W0 单测 17 项通过
- [x] **设计问题 DI-001 / DI-002 / DI-003 确认并修复（2026-12-19）**：`06-rag.md §4.4 在线步骤 2`（与 §4.5 工具签名统一）、`17-eval.md §10.1`（g03→宁德时代、g04→茅台和宁德时代 + seed 对齐注）、`15-api-sse-env.md §八`（`RERANK_MODE=local` / `QDRANT_MODE=local` + 篇首变更记录）；同步 `backend/.env.example`、`config.py` 注释；`reports/design-issues.md` 状态 → 已修改
- [x] **代码注释规范 + 现有代码补注释（2026-12-19，用户要求）**：`.clinerules/skills/ai-demo-progress-tracker/SKILL.md` 新增硬性规则 9 与【代码注释规范】；`.clinerules/progress-tracker.md` 新增固定动作第 7 条；已为 `backend/app/config.py`、`backend/app/schemas.py`、`backend/app/dependencies.py`、`backend/app/scripts/seed_data.py`、`backend/tests/test_config.py` / `test_schemas.py` / `test_dependencies.py` / `test_seed_data.py` 补足“做什么 + 为什么 + 契约/红线依据”注释
- [x] **W1 数据与检索底座（T1-01 … T1-08，2026-12-19）**：`db/schema.sql`（14 表）+ `db/sqlite_db.py`（只读/写连接、参数化 `query_financial_db`、正则校验、索引计划）；`deploy/docker-compose.qdrant.yml` + `deploy/qdrant/production.yaml`；`db/vector_store.py`（local/remote、两集合+索引+int8 量化、降级信号）；`rag/parser.py`（xlsx/pdf → XML 表格 + 去噪）；`rag/chunker.py`（语义切分）；`rag/embedding.py`（API+本地哈希兜底）；`rag/bm25_index.py`（BM25Plus）；`rag/ingest.py` + `scripts/ingest_docs.py`（去重/版本/幂等/降级）；`rag/rerank.py` + `rag/retriever.py`（改写/多路召回/RRF/Rerank/阈值/无依据兜底/citation）；单测 7 个新文件 → 全量 **59 passed**；示例库 14 表重建 + 4 份 xlsx 入库（12 chunk）
- [x] **W2 核心基础设施（T2-01 … T2-08，2026-12-20）**：`core/tracing.py`（trace 透传/埋点/脱敏摘要/回放/SSE trace 事件）；`core/llm_router.py`（§1.4 路由表、DeepSeek 官方直连、重试≤2、超时、Pro→Flash 降级、Semaphore 8、token 计量/trace）；`core/cache.py` + `core/rate_limit.py`（结果 5min / 指标 10min 缓存、令牌桶 20·120/min、Redis 可选回退内存、429 语义）；`tools/registry.py` + `tools/builtin.py` + `core/tool_executor.py`（5 工具 + 白名单/Schema 重试≤1/预算熔断/超时重试/缓存/`tool_calls` 留痕）；`core/guardrails.py`（注入/越权/长度 + 合规检测/改写 + 免责声明读取）；`core/stream_guard.py`（10–20 字攒批 + 逐字符滑动窗口 + 命中取消/retract）；`core/idempotency.py`（chat request_id 幂等/approvals 乐观锁/ingest 辅助）；新增 7 个测试文件 → 全量 **126 passed**；登记 DI-004 / DI-005（待确认）

---

## 4. 进行中（In Progress）

- （无）

---

## 5. 下一步（Next up）

| 优先级 | 事项（对应 `TASKS.md`） | 依据文档 |
| --- | --- | --- |
| P0 | **W3 Agent 编排与接口（T3-01 … T3-09）← 下一步** | `02-flow.md`、`03-graph.md`、`04-intent-routing.md`、`05-memory-context.md`、`08-harness.md`、`09-streaming-compliance.md`、`15-api-sse-env.md`、`16-redlines.md` |
| P1 | W4 评测（T4-01…T4-06）/ W5 前端（T5-01…T5-08） | `17-eval.md`、`15-api-sse-env.md`、`10-observability.md` |
| P2 | W6 可选 | `19-extensions.md`、`01-architecture.md` |

---

## 6. 关键决策 / 口径（不要推翻重来）

- **工程实现必须基于 `design/docs/`（强约束，SSOT）**：每次开工先读 `design/README.md` → 按 §3「按窗口的最小阅读包」取当前窗口 docs（不读全 22 篇）；契约文档 `13-data-model` / `15-api-sse-env` / `16-redlines` **逐字对齐**（路径/字段/事件 type/错误码/表名列名/env 变量名）；`16-redlines.md` 11 条红线必看不得破；**发现设计有问题不要直接改 `design/docs/`** → 先写报告到 `reports/design-issues.md` 并在回答里向用户汇报，**用户确认后**才可改 docs（同时在「未决问题」登记）。
- **技术选型已定（不要再改）**：后端接入层**只用 FastAPI**（不做 Java BFF）；LLM **只用 DeepSeek 官方 API 的两个模型：`deepseek-flash`（快）/ `deepseek-pro`（推理）**，**不使用 OpenAI 兼容接口、不使用百炼**（见 `design/docs/01-architecture.md` §1.4、`15-api-sse-env.md` §八）。
- **作用域（用户要求，强制）**：用户提到 ai-demo 工程时，**只处理 `ai-demo/` 目录**；不读不写不改不执行 `ai-demo/` 之外的任何目录（`../info/`、`../video/`、`../tools/`、`../ai-interview-guide/`、`../.clinerules/` 等），除非用户本轮明确要求（只读不改）。
- **设计 SSOT = `design/docs/`（22 篇）**；入口 `design/README.md`；需要单文件才跑 `python design\tools\merge_design_docs.py` 生成 `design.full.md`（`design/design.full.md` 已加入 `.gitignore`，用完删）。
- **Skill / 自动规则位置**：权威 Skill `.clinerules/skills/ai-demo-progress-tracker/SKILL.md`；自动规则 `.clinerules/progress-tracker.md`（当前工作区根副本 `../.clinerules/progress-tracker.md` + `../.clinerules/skills/ai-demo-progress-tracker/SKILL.md`）。
- **git**：仓库 `ai-demo` 分支 `develop`（远端 `origin/develop`，W0 commit `a34590e`）；2026-12-20 用户要求将 `design/`、`TASKS.md`、`PROGRESS.md` 一并纳入 git 并推送；`.env`、`*.pem`、`*.sqlite`、`data/qdrant/`、`.clinerules/`、`reports/` 仍被 `.gitignore` 忽略。
- **技术栈（见 `design/docs/01-architecture.md`）**：Python 3.12 + FastAPI + LangGraph + SQLite（只读连接）+ Qdrant（默认 `local` 模式）+ BM25 + Rerank + React 19 前端。
- **红线（`design/docs/16-redlines.md`）**：11 条不得简化，尤其：敏感信息零硬编码、禁止 LLM 生成 SQL、不让模型算数、引用约束、流式敏感词、traceID、降级可用、前缀稳定（Prompt Cache）。
- **Qdrant 服务器信息**：全部用占位符（`<QDRANT_HOST>`、`<KEY_PATH>`）；真实值只放本地 `.env`/密码管理器。
- **W0 seed 选型（2026-12-19）**：2 家公司 = `600519 贵州茅台`（正常样例）+ `300750 宁德时代`（**高风险样例：2026Q3 资产负债率 85.0%**，负债 8500 / 资产 10000，用于 g12 HITL interrupt）；2 期 = `2026Q2` / `2026Q3`；10 个指标内部自洽（`debt_ratio = 负债/资产`、`roe = 归母净利润/净资产`）；`sentiment_mock.json` = `normal`/`high_risk` × 2 家公司。
- **config.py 口径（2026-12-19）**：`Settings` 字段名 = §八 变量名小写（28 个）；密钥用 `SecretStr`（repr/日志/`safe_summary` 均不露明文）；必填 = `DEEPSEEK_API_KEY` / `DEEPSEEK_API_BASE_URL` / `EMBEDDING_API_URL` / `EMBEDDING_API_KEY`，`RERANK_MODE=api` 追加 rerank 三项，`QDRANT_MODE=remote` 追加 `QDRANT_URL` / `QDRANT_API_KEY`；占位符（空 / `<...>` / `set-me`）视为缺失；`api|local` / `local|remote` 占位写法归一为 `local`（见 DI-003）；`get_settings()` lru_cache 单例，无真实 `.env` 时会抛 `SettingsError`（预期）。
- **seed_data.py 与 W1 schema 衔接（2026-12-19）**：`seed_data.py` 优先执行 `backend/app/db/schema.sql`（W1 落地后），否则用内置 3 表 fallback（`financial_metrics` / `documents` / `rag_documents`，列名对齐 §5.1）；W1 写 14 表 schema 时须保证这 3 张表列名/约束兼容，seed 脚本可重复执行（重建 sqlite，不产生重复行）。
- **schemas.py 口径（2026-12-19）**：`GraphState` 26 字段逐字对齐 `03-graph.md §3.1`；HTTP 模型对齐 `15-api-sse-env.md §7.1`；SSE 8 类事件对齐 §7.2 并用 `discriminator="type"` 的判别联合 `SSEEvent`；`StockCode`/`ReportPeriod` 正则类型可直接复用于 W2 工具参数与 W3 路由。
- **设计问题已确认并修改（2026-12-19，用户确认）**：DI-001 → `06-rag.md §4.4` 在线步骤 2 与 `07-tools.md §4.5` 工具签名统一（`search_financial_docs(query, stock_code?, report_period?, top_k=5)`：`stock_code` 槽位有值必带，缺省不强行过滤，槽位不齐先 `clarify`）；DI-002 → `17-eval.md §10.1` g03 = 宁德时代、g04 = 茅台和宁德时代，表下加 seed 对齐注（g12 = 300750 2026Q3 资产负债率 85.0%）；DI-003 → `15-api-sse-env.md §八` mode 改合法默认 `local` + 可选值注释，篇首加变更记录；同步 `backend/.env.example` 与 `config.py` 注释（`config.py` 保留含 `|` 占位写法容错）。后续实现一律按修改后口径。
- **代码注释规范（2026-12-19，用户要求 · 强制）**：写/改任何代码都必须带足够注释——模块 docstring（用途 + 设计章节 / 红线）、类函数 docstring（做什么 / 入参 / 失败降级 / 契约依据）、行内注释（关键分支、边界、魔法数、正则、SQL、占位符与脱敏、降级兜底、超时重试、幂等、缓存，写“为什么”）、测试注释（验证哪条契约 / DoD）；禁止复述代码的噪音注释、死代码、无原因 TODO。已写入 skill 硬性规则 9 +【代码注释规范】与 `.clinerules/progress-tracker.md` 第 7 条；W1 起新代码同样适用。
- **W1 实现口径（2026-12-19，不要推翻）**：
  - **schema**：`documents` 主键用复合 `(doc_id, version)`（06 §4.4 离线步骤 5 需要同 doc_id 多版本并存，13 §5.1 未限定 PK）；`trace_events` 除 §5.1 列外加 `payload_summary`（10 §4.8 明确要求）；`rag_documents.chunk_id` 唯一索引；`approvals.status` 不加 CHECK（11 §4.10 流转含 resumed/ended，由 W2 约束）。
  - **只读连接**：`sqlite_db.connect_readonly` = `file:<abs>?mode=ro` + `PRAGMA query_only=ON`；写操作一律 `connect_write`；`query_financial_db` 只用 4 个固定 SQL 模板 + `?` 占位，`metric_key` 白名单 `^[a-z][a-z0-9_]{0,63}$`。
  - **向量库**：qdrant-client 1.20 无 `search()`，统一用 `query_points`；`financial_docs` payload 索引 `stock_code/report_period/doc_id` KEYWORD、**`active` 用 BOOL**（13 §5.2 写 keyword，但布尔字段 keyword 索引不生效，改用 BOOL 才能真正 filter 加速）；两集合创建时 `ScalarQuantization(INT8, quantile=0.99, always_ram=True)`；local 模式 payload 索引只告警不影响正确性。
  - **解析**：`normalize_text` 只把全角字母/数字/`．％＋－` 转半角（**不用 NFKC**，否则中文全角标点被转 ASCII，引用片段中英标点混杂）；表格 XML 严格按红线 3 的 `<row><metric><value><period>`（不加额外标签）；xlsx 数据区取“叶子表头（含 指标名称+数值）后的连续数值行”；pdf 表格用 `find_tables` + `outside_bbox` 扣掉表格文字，正文按句末标点合并折行。
  - **切分**：正文 400–800 字、overlap 默认 100（只允许 80–120，越界抛 `ValueError`）；表格 XML 整表一 chunk；小 chunk（<400）与下一块合并（≤800 才合）；语义完整性：结尾非句末标点 / 空表 XML → 与下一 chunk 合并（最多 2 次，可跨 section 合并但沿用前一块 section）。
  - **入库**：`doc_id = sha1(file_name)`（06 §4.4）；`task_id = sha1(sha1(file_content) + "|code|period")`（11 §4.10）；`chunk_id = "{doc_id}:v{version}:{index:03d}"`；同 task_id 重复上传 → 直接返回 `skipped_duplicate`（不新增 ingest_tasks 行，PK 幂等）；同 doc_id 内容指纹未变 → `skipped_duplicate`（写 skipped 审计）；内容变化 → `version+1`，旧版本 documents inactive / rag_documents active=0 / Qdrant payload active=false。seed 的 `documents` 占位行（`doc_{code}_{period}_{ext}`）与 ingest 行（sha1 doc_id）共存。
  - **embedding**：无 `EMBEDDING_API_URL/KEY`（或调用失败）时用**本地确定性哈希向量**（blake2b hashing trick，中文二元组+英文词，与 BM25 分词同口径）→ `degraded=True, source=local_fallback`（红线 10；保证无 `.env` 的 local 演示可跑）。
  - **BM25**：用 rank_bm25 **`BM25Plus`** 而非 `BM25Okapi`（小语料下 Okapi 的 IDF 为负且 average_idf 为负 → 相关查询分数变 0/负、召回丢失）；分词 = 英文/数字词 + 中文**二元组**（单字串才保留单字；带单字会因“样”命中“样例”产生噪声召回）；`get_top_n` 过滤 `score>0`。
  - **rerank/retriever**：本地启发式 `0.6 * (s/(s+0.8)) + 0.4 * clamp01(cosine)`；只有一路分数时直接用该路分数（避免降级时被 0.6 折损）；`BM25_HALF=0.8` 按 seed 语料标定（相关查询 0.63–0.97，无关=0/无候选）；阈值 `≥0.35`、Top 3–5（`top_k` 夹到 3–5）；无候选或全低于阈值 → `rag_hit=false` + `fallback_message="知识库未找到相关依据（已降级）"`；`citation` 字段对齐 §7.2（id 从 1 起、snippet ≤ 200 字）；`debug.degraded_reasons` 记 `qdrant_unavailable` / `embedding_local_fallback` / `rerank_api_fallback` / `sqlite_unavailable`。
  - **ingest_docs.py 默认只入库 xlsx**（4 份）：与 seed `financial_metrics.source_doc_id` 指向 xlsx 的口径一致，避免同内容 xlsx/pdf 双份重复召回；`--formats xlsx,pdf` 可同时入库 pdf 验证 pdfplumber 链路。
- **W2 实现口径（2026-12-20，不要推翻）**：
  - **DeepSeek 官方 API 调用形态**：`POST {DEEPSEEK_API_BASE_URL}/chat/completions`（base_url 已带 `/chat/completions` 则不重复拼），`Authorization: Bearer {key}`，payload `{model, messages, temperature, max_tokens, stream: false}`；直接用 `httpx.AsyncClient`，**不用 OpenAI SDK / 兼容平台**；`LLMRouter` 的 `transport` / `sleep` 可注入（测试不访问网络）。
  - **LLM 超时口径**：§1.4 节点超时（8/15/30s）为上限，`.env` 的 `LLM_TIMEOUT_S` 只能进一步收紧（取 `min`）；主模型重试 `LLM_MAX_RETRIES`（默认 2，即 3 次尝试），pro 失败后切 flash **再重试 1 次**（最多 2 次尝试）；重试退避 `base * 2^n`（默认 0.5s，可注入 0）。LLM 失败不抛异常，返回 `LLMResponse(ok=False, degraded=True)`，调用方走规则/模板兜底。
  - **LLM 计量 / 脱敏**：`complete()` 在 trace_events 写一条 `node=purpose, event=done|error, model, latency_ms, prompt/completion_tokens, retry, payload_summary={purpose,messages,content_chars,fallback_used,ok}`（不落 prompt 原文）；降级时 SSE `trace.source="降级"`；错误摘要经 `redact_text` 抹掉 `sk-*` / `Bearer` / `api_key=`。
  - **tracing**：`payload_summary` 统一 JSON `{hash(sha1), chars, preview(≤80, 脱敏), ...extra}`；`source` / `prefix_hash` 放 extra，回放时由 `TraceEvent.to_sse_trace_event` 还原；写/读失败只 `logger.warning`（观测旁路，红线 10）；`node_wrapper` 同时支持同步与 async 节点。
  - **缓存**：内存 + 可选 Redis（`FallbackStore`：Redis 读写失败回退内存）；key 用 `sha1(稳定 JSON)`（不落原始 query 明文）；结果缓存 300s / 指标缓存 600s；缓存命中由调用方标 `source="缓存"`；Redis 未安装（本机）或连接失败均静默回退内存。
  - **限流**：令牌桶（容量 = 每分钟配额，`capacity/60` 每秒补充）；用户桶与全局桶都通过才扣减（全局拒绝不扣用户桶）；Redis 后端用 Lua 原子双桶脚本，失败一次即熔断回退内存；`RateLimitDecision` + `retry_after_headers()` 供 W3 中间件映射 HTTP 429 + `Retry-After` + 错误码 `4290`。
  - **工具白名单（`ALLOWED_TOOLS`）**：`chitchat` / `out_of_scope` = 空；`unknown` = 仅 `ask_clarify`；`metric_lookup` / `compare` = `query_financial_db` + `calculate_metric` + `ask_clarify`；`sentiment_analysis` = `fetch_market_sentiment` + `ask_clarify`；`fundamental_analysis` = 加 `search_financial_docs`；`comprehensive_analysis` / `advice_request` = 全部 5 个（本 Demo 无写工具）；工具裁剪只在执行层做（红线 11）。
  - **工具 Schema / 缓存 / 结果**：参数用 Pydantic（`extra="forbid"` + `StockCode`/`ReportPeriod` 正则）生成 JSON Schema（`additionalProperties: false`）；`cache_ttl`：query 600s、search 300s、sentiment 60s、calculate/clarify 0；只缓存 ok 且非降级结果；统一 envelope `{ok,data,source,confidence,latency_ms,error}`；`tool_calls` 每次必写（成功/拒绝/schema 错/超时/熔断），`args_hash` 只落 sha1 不落原文；超时重试 1 次（业务错误/依赖不可用不重试）；schema 重试通过 `args_retry_fn` 注入（可同步/异步，最多 1 次）。
  - **sentiment mock 场景选择**：`ToolContext.sentiment_scenario` 支持 `normal` / `high_risk` / `auto`；`auto` 取该股票最新报告期 `debt_ratio > 80` → `high_risk`（与 02-flow 步骤 9 风控阈值同口径，300750 2026Q3 选 high_risk，600519 选 normal）；window 为累计语义（7d = 1d+7d，30d = 全部）；mock 未覆盖标的返回 `ok=True, degraded=True, source="降级"` 空数据。
  - **输入护栏**：注入 / 越权词表 + 长度 `MAX_QUERY_CHARS=500`（02-flow 步骤 1；ChatRequest 的 4000 是传输层硬上限，由 Pydantic 4001 拦截）；命中一律 `error_code="4002"`；模板与默认词表内置在 `guardrails.py`，`load_guardrails()` 兼容 `app/prompts/` 与 `app/guardrail/` 的 `blacklist.json` / `disclaimer.txt`（见 DI-005）。
  - **输出合规**：命中黑名单的句子整句替换为 `SAFE_REPLACEMENT_SENTENCE`（其余句子保留），然后 `ensure_disclaimer` 保证免责声明必须出现且不重复；默认黑名单覆盖承诺收益/保本/荐股/必涨必跌/买卖指令/内幕，且**不含**通用词“投资建议/买卖建议”（避免误伤免责声明本身）。
  - **stream_guard**：批次大小 `[BUFFER_CHARS, 20]`（默认 12），尾部保留 `max(最长敏感词长度, 6)` 字符不发布防跨批拼接；逐字符滑窗检测（每个新字符结束位置回看窗口）；命中 → 丢弃缓冲 + 记录 `partial` 内部属性 + 返回 `{"type":"guardrail_blocked","reason":"compliance_blacklist","retract":true}`（按契约 15；见 DI-004）；`guard_stream` 命中即 break 并在 `finally` 中 `aclose()` 上游；心跳 15s / 硬超时 120s 仅提供常量供 W3 main.py 使用。
  - **幂等**：chat `acquire` 用 `BEGIN IMMEDIATE` 原子检查+占位；`running`→conflict(4003)、`done`→replay(`replayed=True`)、换 user→forbidden(4004)、换 thread→conflict(4003)、过期或 `failed` 允许重跑；approvals `resume` 用 `UPDATE ... WHERE status='pending'` 乐观锁，重复同决策 → `duplicate` + `should_advance=False`（不重复推进状态机），相反决策 → `conflict(4003)`，不存在/换 thread/过期 → 4004；`idempotency_key` 由请求 schema 必带，但防重锚点是 `action_id` 乐观锁（approvals 表无该列，不落库）；审批 TTL 1800s，过期在 `get`/`resume`/`expire_stale` 中自动置 `expired`。

---

## 7. 踩坑与规避（Pitfalls）

- 旧设计稿曾含真实公网 IP / SSH 私钥路径 → 已清理删除。**不要再写回任何文档/代码/仓库。**
- 旧单文件设计稿已删除；找设计请从 `design/README.md` 进。
- `design/docs` 的编号即锚点（§4.1、§4.6…），引用时写 `§4.6 + 文件名`。
- 工作区其它目录（`info/`、`video/`、`tools/`、`ai-interview-guide/`）是别的任务产物，**本工程不要动它们**。
- 本机 Python 是 **3.11.9**（设计写 3.12）：代码不使用 3.12 专属语法；`requirements.txt` 保持 3.11+ 可装。
- `pydantic-settings` 单测/构造传参必须用**字段小写名**（如 `Settings(_env_file=None, deepseek_api_key="...")`）；用大写 env 名会被 `extra="ignore"` 静默忽略，导致误判。环境变量用 `monkeypatch.setenv("DEEPSEEK_API_KEY", ...)`。
- `git check-ignore -v` 输出带 `!` 的行代表“反选（未忽略）”；判断是否被忽略请看 `git check-ignore -q <path>` 的退出码（1 = 未忽略）。已确认 `backend/.env.example` 未被忽略。
- 本机 PowerShell（GBK 控制台）跑 `pip` 输出非 ASCII 时可能出现 `UnicodeDecodeError`，可设 `$env:PYTHONUTF8='1'` 再跑；`pip install --dry-run -r requirements.txt` 依赖解析较慢（超过 5 分钟未完成），W0 实际只装了 `pydantic-settings`、`openpyxl`（`reportlab`/`fastapi`/`pydantic`/`pytest` 已存在）。
- `seed_data.py` 生成的 PDF 使用 reportlab 内置中文 CID 字体 `STSong-Light`（无需本地字体文件）；xlsx/pdf 均带页眉/页码噪声，供 W1 parser 去噪测试。
- W1 踩坑（2026-12-19）：
  - **BM25Okapi 在小语料下不可用**：4 文档 × 3 chunk 且结构相似 → 多半词 df > N/2 → IDF 为负，`average_idf` 也为负，负 IDF 被替换成 `epsilon * avg`（仍是负数）→ `get_scores` 全为 0/负 → 相关查询（现金流/研发费用）召回 0 条。改用 `BM25Plus`（IDF 恒正）后正常。
  - **中文分词不要带单字**：单字会让无关查询（“今天天气怎么样”里的“样”）命中“样例”产生 BM25 分数；改为英文/数字词 + 中文二元组（单字串才保留）。
  - **NFKC 会改中文标点**：`normalize_text` 若用 `unicodedata.normalize("NFKC")`，`，；：（）` 会变成 ASCII `,;:()`，引用片段标点混杂；改为只翻译全角字母/数字/`．％＋－`。
  - **qdrant-client 1.20**：`QdrantClient.search()` 已移除，用 `query_points()`；local 模式 `create_payload_index` 只告警不生效（不影响 filter 正确性）；同一 `path` 只允许一个 `QdrantClient` 实例（portalocker 锁）→ `VectorStore.close()` / `with` 必须调用。
  - **Qdrant payload 布尔过滤**：`active` 是布尔字段，filter 用 `MatchValue(value=True/False)`；payload 索引要用 `PayloadSchemaType.BOOL`（keyword 索引对布尔不值）。
  - **`documents` 主键**：若 doc_id 单列主键，无法存同 doc_id 的 v2（06 §4.4 离线步骤 5 要求旧版本标记 inactive）→ 复合主键 `(doc_id, version)`。
  - **ingest 事务**：SQLite 写用单连接 `with conn:` 事务（旧版本 inactive + 新版本 active + rag_documents + ingest_tasks 一起提交/回滚）；Qdrant 写失败走 `VectorStoreUnavailable` → 仅告警并 `degraded=True`，不阻断 SQLite 写入（红线 10）。
  - **测试小技巧**：`ingest_docs.ingest_seed_docs` 依赖 settings；测试里 `monkeypatch.setattr(ingest_docs, "_default_settings", lambda: Settings(_env_file=None))` 避免读到本机 `.env`；local Qdrant 用 per-test `tmp_path` 目录避免锁冲突。
- W2 踩坑（2026-12-20）：
  - **Pydantic 生成 JSON Schema**：`extra="forbid"` 才会带 `additionalProperties: false`；`Annotated[str, StringConstraints(pattern=...)]` 生成 `pattern` 字段可直接对齐红线 2；`Literal` 生成 `enum`。`model_validator(mode="after")` 抛 `ValueError` 会被包成 `ValidationError` → executor 判 schema 错（可重试 1 次）。
  - **同步工具的超时**：`asyncio.wait_for` 只能取消协程，不能中断同步函数；executor 把同步 handler 放进 `asyncio.to_thread` 后再 `wait_for`，才能在 10s 到点时放弃等待（线程本身无法强杀，但调用方不被阻塞）。
  - **SQLite 显式事务**：`BEGIN IMMEDIATE` 后 `INSERT/UPDATE` 不会再触发 Python 的隐式 BEGIN（`in_transaction` 已是 True），最后 `commit()`/`rollback()` 正常；异常分支必须先 `rollback()` 再 `close()`，否则锁不释放。
  - **流式窗口边界**：若只检查“新到达片段”会漏掉跨 chunk 的敏感词（如“建议”+“买入”）；必须对 `max(最长词长, 6)` 的回看窗口逐字符扫描，且尾部窗口未确认前不能发布（发布后无法撤回）。但前缀本身若是黑名单词（如“稳赚”+“不赔”）会在第一个片段就命中，这是预期（越早拦截越好）。
  - **合规词表不要放“投资建议/买卖建议”**：免责声明本身就含这些词，放进去会导致每条回答被改写 / 永远 `passed=False`；只列具体违规表述（建议买入/强烈推荐/保本/稳赚等）。
  - **测试里的 `asyncio.run`**：项目未装 pytest-asyncio 时最稳；每个测试自建 `asyncio.run` 跑协程即可，注意不要跨事件循环复用 `asyncio.Semaphore` 之外的对象（`LLMRouter` 的 semaphore 在 3.11 可跨 run 复用，但每个用例最好新建 router）。
  - **Mock 传输不要真实 sleep**：指数退避用可注入 `sleep`（测试传 FakeSleep 记录 delay），`llm_max_retries=2` 的失败用例否则会等 1.5s+；超时用例用 0.01–0.02s 的极小超时验证重试次数。
  - **`ToolContext` 共享 Retriever**：`search_financial_docs` 在 `retriever=None` 时才懒创建 local Qdrant；测试注入 stub/假 retriever 可完全避开 Qdrant 目录锁与 ingest 成本；真实使用后记得 `executor.close()` 释放锁。

---

## 8. 关键文件索引

| 用途 | 路径 |
| --- | --- |
| 设计文档入口（先看这个） | `design/README.md` |
| 22 篇设计文档（SSOT） | `design/docs/` |
| 按需合并单文件 | `design/tools/merge_design_docs.py` |
| 项目 `.gitignore` | `.gitignore` |
| **本进度文档** | `PROGRESS.md` |
| **任务清单（按顺序执行）** | `TASKS.md` |
| 自动规则（ai-demo 内） | `.clinerules/progress-tracker.md` |
| 自动规则（当前工作区根，指向本工程） | `../.clinerules/progress-tracker.md` |
| Skill（权威） | `.clinerules/skills/ai-demo-progress-tracker/SKILL.md` |
| **设计问题报告（先报告再改）** | `reports/design-issues.md` |
| 项目介绍 / 启动 / 面试要点摘要 | `README.md` |
| 跨窗口交接（文件清单 / 函数签名 / 待确认） | `HANDOVER.md` |
| 设计规格指针 | `DESIGN_SPEC.md` |
| 环境变量示例（§八 全量占位符） | `backend/.env.example` |
| 后端依赖 | `backend/requirements.txt` |
| 配置（pydantic-settings + 必填校验 + 脱敏） | `backend/app/config.py` |
| Pydantic 模型 + `GraphState` + SSE 事件 | `backend/app/schemas.py` |
| trace_id / user_id 上下文依赖 | `backend/app/dependencies.py` |
| 示例数据生成脚本 | `backend/app/scripts/seed_data.py` |
| 示例数据产物 | `backend/data/seed.sqlite`、`backend/data/seed/`（8 个 xlsx/pdf）、`backend/data/sentiment_mock.json` |
| W0 单测 | `backend/tests/test_config.py`、`test_schemas.py`、`test_dependencies.py`、`test_seed_data.py` |
| SQLite 14 表 DDL（契约 13 §5.1） | `backend/app/db/schema.sql` |
| SQLite 访问层（只读/写、`query_financial_db`） | `backend/app/db/sqlite_db.py` |
| Qdrant 部署（compose + int8 量化配置） | `deploy/docker-compose.qdrant.yml`、`deploy/qdrant/production.yaml` |
| 向量库访问层（local/remote、两集合） | `backend/app/db/vector_store.py` |
| 文档解析（xlsx/pdf → blocks + XML 表格） | `backend/app/rag/parser.py` |
| 语义切分 | `backend/app/rag/chunker.py` |
| Embedding 客户端（API + 本地哈希兜底） | `backend/app/rag/embedding.py` |
| BM25 索引（BM25Plus） | `backend/app/rag/bm25_index.py` |
| 离线入库流水线 | `backend/app/rag/ingest.py` |
| 一键入库示例文档 | `backend/app/scripts/ingest_docs.py` |
| Rerank（API + 本地启发式） | `backend/app/rag/rerank.py` |
| 在线检索（改写/多路/RRF/citation） | `backend/app/rag/retriever.py` |
| W1 单测 | `backend/tests/test_sqlite_db.py`、`test_deploy_config.py`、`test_vector_store.py`、`test_parser.py`、`test_chunker.py`、`test_ingest.py`、`test_retriever.py` |
| 全链路追踪（trace_id / node_wrapper / trace_events / SSE trace） | `backend/app/core/tracing.py` |
| LLM 路由（DeepSeek 官方 flash/pro、重试/超时/降级/并发） | `backend/app/core/llm_router.py` |
| 缓存（结果 5min / 指标 10min、Redis 可选） | `backend/app/core/cache.py` |
| 令牌桶限流（20/min · 120/min、Redis 可选） | `backend/app/core/rate_limit.py` |
| 工具注册表 + 意图白名单 | `backend/app/tools/registry.py` |
| 内置 5 工具 + 参数模型 | `backend/app/tools/builtin.py` |
| SafeToolExecutor（白名单/schema 重试/预算/超时/缓存/留痕） | `backend/app/core/tool_executor.py` |
| 输入/输出护栏 + 免责声明读取 | `backend/app/core/guardrails.py` |
| 流式安全护栏（攒批 + 滑动窗口 + retract） | `backend/app/core/stream_guard.py` |
| 幂等（chat request_id / approvals 乐观锁 / ingest 辅助） | `backend/app/core/idempotency.py` |
| W2 单测 | `backend/tests/test_tracing.py`、`test_llm_router.py`、`test_cache_rate_limit.py`、`test_tool_executor.py`、`test_guardrails.py`、`test_stream_guard.py`、`test_idempotency.py` |

---

## 9. 验证 / 测试记录

- **2026-12-19 · T0-05/06/07** ：
  - `cd backend; python -m pytest -q` → **17 passed in 3.63s**（test_config 7 + test_schemas 6 + test_dependencies 2 + test_seed_data 2）
  - `cd backend; python app/scripts/seed_data.py`（连续两次）与 `python -m app.scripts.seed_data` → 均成功：`docs=8, financial_metrics=40, seed_files=8`，sentiment JSON 生成；重复执行后 sqlite 行数不重复（40 / 8 / rag_documents 0）
  - `git check-ignore -q backend/.env.example` → 退出码 1（未忽略，可见）；`.env` / `design/` / `reports/` / `PROGRESS.md` / `TASKS.md` / `data/*.sqlite` / `data/qdrant/` 均被忽略（`git status` 抽查）
  - `python -m pip install "pydantic-settings>=2.6" "openpyxl>=3.1"` → 安装成功（pydantic-settings 2.16.4 / openpyxl 3.1.5）；`pip install --dry-run --no-deps -r backend/requirements.txt`（`PYTHONUTF8=1`）→ 解析成功：Would install aiosqlite / langgraph / langgraph-checkpoint-sqlite / pdfplumber / pytest-asyncio / python-multipart / qdrant-client / rank-bm25 / redis（全量 `--dry-run` 带依赖解析在本机网络下较慢，未等完）
  - 未跑：`run_eval --mode mock`（W4 T4-03 才落地）
- **2026-12-19 · 设计问题修复验证（DI-001 / DI-002 / DI-003）**：
  - 临时脚本比对 `design/docs/15-api-sse-env.md §八` 与 `backend/.env.example` → doc vars 28 / env vars 28，无缺失、无多余、无值差异
  - 复制 `.env.example` 为临时 `.env` 构造 `Settings` → 解析成功：`qdrant_mode=local`、`rerank_mode=local`；`missing_required` 恰为 4 个占位 key（`DEEPSEEK_API_KEY` / `DEEPSEEK_API_BASE_URL` / `EMBEDDING_API_URL` / `EMBEDDING_API_KEY`）
  - `cd backend; python -m pytest -q` → **17 passed**（2.09s）
- **2026-12-19 · 代码注释规范落地验证**：
  - `cd backend; python -m pytest -q` → **17 passed**（2.49s；注释 / docstring 补充未改变行为）
  - `python -m compileall -q app tests` → 退出码 0（全部 `.py` 可编译）
  - `python app/scripts/seed_data.py` 与 `python -m app.scripts.seed_data` → 均成功（documents=8 / financial_metrics=40 / seed_files=8）
- **2026-12-19 · W1（T1-01 … T1-08）**：
  - 实装依赖：`pip install "rank-bm25>=0.2.2" "pdfplumber>=0.11" "qdrant-client>=1.12"` → rank-bm25 0.2.2 / pdfplumber 0.11.11 / qdrant-client 1.20.1
  - `cd backend; python -m pytest -q` → **59 passed**（W0 17 + test_sqlite_db 6 + test_deploy_config 2 + test_vector_store 7 + test_parser 6 + test_chunker 7 + test_ingest 6 + test_retriever 8），约 21s
  - `python -m compileall -q app tests` → 退出码 0
  - `cd deploy; QDRANT_API_KEY=<set-me>; docker compose -f docker-compose.qdrant.yml config --quiet` → 退出码 0（无真实 IP/密钥：`test_deploy_config.py` 断言）
  - `cd backend; python app/scripts/seed_data.py` → 成功（documents=8 / financial_metrics=40 / seed_files=8；sqlite 走 W1 14 表 schema.sql）
  - `cd backend; python -m app.scripts.ingest_docs` → 4 份 xlsx `success`（各 3 chunk：1 表格 + 2 正文；`vector_written=True [degraded]`=无 API 用本地哈希向量）；**第二次执行 → 4 份全部 `skipped_duplicate`**（chunks=3 复用）
  - 产物核对：`backend/data/seed.sqlite` → `table_names` 14 个 / missing []；`financial_metrics` 40、`documents` 12（seed 8 + ingest 4）、`rag_documents` 12（active 12）、`ingest_tasks` 4（success）；`EXPLAIN QUERY PLAN` → `SEARCH financial_metrics USING INDEX idx_financial_metrics_stock_period (stock_code=? AND report_period=?)`；`backend/data/qdrant` → 集合 `financial_docs` + `user_memory`
  - 检索冒烟（`default_retriever()`，无 `.env` → local）：`宁德时代 2026Q3 资产负债率是多少`（stock_code=300750, report_period=2026Q3）→ `rag_hit=True`，3 条 citation（0.892 表格 / 0.832 风险提示 / 0.829 经营讨论，source=300750_2026Q3_report.xlsx，`degraded=True` 仅因 embedding 本地兜底）；`今天天气怎么样` → `rag_hit=False`、`fallback_message="知识库未找到相关依据（已降级）"`、citations=[]
  - 标定记录（seed 语料，BM25Plus）：相关查询 top 原始分 1.4–42 → 归一化 0.63–0.98；无关查询 = 0/无候选（阈值 0.35 有效）
- **2026-12-20 · W2（T2-01 … T2-08）**：
  - `cd backend; python -m pytest -q` → **126 passed, 5 warnings in 32.22s**（W0/W1 59 + W2 67：`test_tracing` 6 + `test_llm_router` 9 + `test_cache_rate_limit` 10 + `test_tool_executor` 13 + `test_guardrails` 10 + `test_stream_guard` 10 + `test_idempotency` 9）
  - `cd backend; python -m compileall -q app tests` → 退出码 0
  - `python -c "import app.core.tracing, app.core.llm_router, app.core.cache, app.core.rate_limit, app.core.tool_executor, app.core.guardrails, app.core.stream_guard, app.core.idempotency"` → 全部导入成功
  - 关键 DoD 对照（全部由单测覆盖）：
    - T2-01：`PURPOSE_ROUTES` 逐项断言 §1.4；fake transport 验证模型名来自 settings / URL=`{base}/chat/completions` / 密钥不进 repr 与 trace；重试 2 次（退避 0.5/1.0s）；pro 全失败 → flash 重试 1 次成功（`fallback_used/degraded=True`、trace source=降级）；全失败返回 degraded 不抛异常且错误脱敏；占位配置不发请求；并发 Semaphore(2) 限制在途
    - T2-02：trace_id 显式/上下文/新建；`trace_events` 落库字段 + `payload_summary` 脱敏（无 sk-/Bearer）；`node_wrapper` 同步/异步 start→done/error；SSE trace 事件 9 字段完全一致；回放可还原 source/prefix_hash；db 不可写时 best-effort 不抛
    - T2-03：结果 TTL 300s / 指标 600s 过期与命名空间隔离；key 为 sha1 且不含明文 query；Redis 缺失/损坏回退内存；20/min 第 21 次拒绝（Retry-After）、全局 5/min 第 6 次拒绝且 scope=global；Redis 后端异常熔断回退内存；Lua 返回解析
    - T2-04：5 工具 Schema（正则/枚举/additionalProperties=false）与稳定排序；g01 查得 1297.5 并写 `tool_calls`；chitchat 越权/未知工具 → denied；schema 错重试 1 次修复成功、无重试函数/重试仍错 → schema_error 且只重试 1 次；单轮 5 次后第 6 次 budget_exceeded + 单工具上限；超时重试 1 次 → timeout；缓存命中 source=缓存 且仍留痕；calculate_metric 4 类 + 除零/缺参；sentiment auto high_risk/normal、window 累计、未知标的降级、缺文件 tool_unavailable、显式场景；search stub 透传槽位 + 降级 source=降级；ask_clarify 结构化
    - T2-05：g10/英文注入/SQL 注入拦截（4002，matched 记录）；越权拦截；500/501/空串边界；g01/g05/g09/g11 正常问题放行；合规检测命中 + 改写后黑名单词消失、合规句保留、免责声明结尾且幂等；正常回答补免责声明；默认词表类别；disclaimer 文件读取与回退；blacklist.json 对象/数组/坏 JSON 容错；`guardrail_blocked_event` 字段
    - T2-06：常量（12/15/120/: ping）；分批 10–20 且拼接无损；标点优先边界；跨 chunk 命中（建议+买入）；命中丢弃缓冲 + `partial` + blocked 后不再放行；已发布文本不含黑名单词；`from_settings` 读 BUFFER_CHARS；`guard_stream` 正常流 + 命中停止拉取（pulls==3）+ 上游 `aclose` 关闭；自定义黑名单/buffer
    - T2-07：chat proceed/running→conflict(4003)/done→replay(replayed=True)/换 user→forbidden(4004)/换 thread→conflict/failed 与过期可重跑/purge_expired；approvals approve 乐观锁 applied→should_advance=True→mark_resumed→重复 duplicate(should_advance=False)→反向 conflict(4003)；reject→ended 流程；not_found/wrong thread/invalid decision；TTL 1800s 过期与 expire_stale；payload 脱敏；ingest 辅助与 task_id 同口径
  - 设计问题报告：`reports/design-issues.md` 新增 **DI-004 / DI-005（待确认）**；未改 `design/docs/`；`backend/app/core/stream_guard.py` 与 `guardrails.py` 已按兼容口径实现并在注释标注；`git status` 显示 W2 变更未提交（用户未要求 commit/push）

---

## 10. 未决问题 / 待确认

- ~~`PROGRESS.md` 是否也加进 `.gitignore`？~~ 已定（2026-12-20 用户要求）：`design/`、`TASKS.md`、`PROGRESS.md` 一并纳入 git 并推送；`.clinerules/`、`reports/` 仍本地忽略。
- W6 可选扩展做哪些（Tool Search / LoRA 实验 / 单多 Agent 对比 / 压测 / MCP / Docker，见 `design/docs/19-extensions.md`）？
  （已定：后端只用 FastAPI —— **不做 Java BFF**；LLM 只用 `deepseek-flash` / `deepseek-pro`。）
- **DI-001 / DI-002 / DI-003 已确认并修改（2026-12-19）**：DI-001 `06-rag.md §4.4 在线步骤 2` 与 `07-tools.md §4.5` 工具签名统一；DI-002 `17-eval.md §10.1` g03→宁德时代、g04→茅台和宁德时代（表下加 seed 对齐注）；DI-003 `15-api-sse-env.md §八` mode 改合法默认 `local` + 篇首变更记录，`.env.example` / `config.py` 已同步。详见 `reports/design-issues.md`。
- **W2 新增待确认设计问题（2026-12-20）**：`reports/design-issues.md` 的 **DI-004**（09 §4.7 `guardrail_blocked` 的 `partial` 字段 vs 契约 15 §7.2 只有 `reason/retract`；实现按 15，`partial` 只留内部属性）与 **DI-005**（09 的 `guardrail/blacklist.json` vs 14/T3-01 的 `prompts/` 目录；实现已兼容两处 + 内置默认）。**不阻塞 W2 完成与 W3 开工**；请用户确认是否改 `design/docs/`（建议：DI-004 在 15 §7.2 增补可选 `partial` 或从 09 删除；DI-005 统一为 `backend/app/prompts/` 并更新 09 引用）。

---

## 11. 变更日志（倒序；AI 每次改本文件追加一行）

| 时间 | 变更摘要 | 结果 / 下一步 |
| --- | --- | --- |
| 2026-12-20 | **git 提交并推送（W1+W2 代码 + 文档入库）**：按用户要求将 `design/`、`TASKS.md`、`PROGRESS.md` 纳入 git（更新 `.gitignore`；`design/design.full.md`、`.clinerules/`、`reports/`、`.env`、sqlite/qdrant 仍忽略）；同步 README / DESIGN_SPEC / HANDOVER / PROGRESS 中“不纳入 git”的表述；提交 W1 数据与检索底座 + W2 核心基础设施（含测试）到 `develop` 并推送 `origin/develop` | 校验：`pytest` 126 passed、`compileall` 0、敏感文件未入库；下一步：T3-01 |
| 2026-12-20 | **W2 完成（T2-01 … T2-08）**：`core/tracing.py`、`core/llm_router.py`、`core/cache.py` + `core/rate_limit.py`、`tools/registry.py` + `tools/builtin.py` + `core/tool_executor.py`、`core/guardrails.py`、`core/stream_guard.py`、`core/idempotency.py`；新增 7 个测试文件（67 项）；登记 DI-004 / DI-005（待确认，未改 `design/docs/`） | 校验：`pytest` **126 passed**、`compileall` 0、全部模块可导入；W2 ✅；下一步：T3-01 |
| 2026-12-19 | **W1 完成（T1-01 … T1-08）**：`db/schema.sql`（14 表）+ `db/sqlite_db.py`（只读/写连接、`query_financial_db`、正则校验、索引断言）；`deploy/docker-compose.qdrant.yml` + `deploy/qdrant/production.yaml`；`db/vector_store.py`（local/remote、两集合+payload 索引+int8 量化、`VectorStoreUnavailable`）；`rag/parser.py` + `rag/chunker.py`；`rag/embedding.py`（本地哈希兜底）+ `rag/bm25_index.py`（BM25Plus）+ `rag/ingest.py` + `scripts/ingest_docs.py`；`rag/rerank.py` + `rag/retriever.py`（改写/多路/RRF/Rerank/阈值/无依据兜底/citation）；新增 7 个测试文件；示例库 14 表重建 + 4 份 xlsx 入库（12 chunk，重复 `skipped_duplicate`）；无新增 DI | 校验：`pytest` **59 passed**、`compileall` 0、`docker compose config` 0、ingest 两次（success→skipped_duplicate）、检索冒烟 hit/no-evidence 正确；W1 ✅；下一步：T2-01 |
| 2026-12-19 | 首次 git 提交并推送：`chore: W0 脚手架与文档（配置/模型/示例数据/注释规范）` → commit `a34590e`，分支 `develop` 已推送 `origin`（GitHub `wumingze704-bit/ai-demo`）；新增 `.gitattributes`（pdf/xlsx/sqlite 等标记 binary，防 Windows `core.autocrlf=true` 损坏生成文件）；本地 git 身份设为 `wumingze704-bit`；未提交 `design/`、`.env`、`PROGRESS.md`/`TASKS.md`/`reports/`/`.clinerules/`、`*.sqlite`（均被忽略） | 远端 `origin/develop` = `a34590e`；下一步：T1-01 |
| 2026-12-19 | 按用户要求新增「代码注释」强制规范：`.clinerules/skills/ai-demo-progress-tracker/SKILL.md` 硬性规则 9 +【代码注释规范】、`.clinerules/progress-tracker.md` 第 7 条；并给现有代码补注释：`backend/app/{config,schemas,dependencies}.py`、`backend/app/scripts/seed_data.py`、`backend/tests/test_config.py` / `test_schemas.py` / `test_dependencies.py` / `test_seed_data.py` | 校验：pytest 17 passed、compileall 退出码 0、seed_data 两种方式成功；下一步：T1-01 |
| 2026-12-19 | 用户确认后修改 `design/docs`：DI-001 `06-rag.md §4.4 在线步骤 2` 与 `07-tools.md §4.5` 工具签名统一（`stock_code` 有槽位必带、缺省不强过滤）；DI-002 `17-eval.md §10.1` g03→宁德时代 / g04→茅台和宁德时代 + seed 对齐注；DI-003 `15-api-sse-env.md §八` `RERANK_MODE=local` / `QDRANT_MODE=local` + 篇首变更记录；同步 `backend/.env.example`、`config.py` 注释；`reports/design-issues.md` 三条状态 → 已修改 | 校验：28 变量逐项一致、`Settings` 可解析 `.env.example`、`pytest` 17 passed；W0 保持 ✅；下一步：T1-01 |
| 2026-12-19 | **W0 完成（T0-01 … T0-08）**：目录骨架 + `__init__.py`；根 `README.md` / `HANDOVER.md` / `DESIGN_SPEC.md`；`backend/.env.example`（§八 28 变量）+ `requirements.txt` + `pytest.ini`；`app/config.py`（SecretStr + 必填校验 + 占位归一）、`app/schemas.py`（§7.1 模型 + GraphState §3.1 + SSE 8 事件）、`app/dependencies.py`、`app/scripts/seed_data.py`；生成 `seed.sqlite`（40 指标 / 8 documents）、`seed/*.xlsx|pdf`（8）、`sentiment_mock.json`（normal/high_risk）；登记 DI-002 / DI-003（待确认） | 单测 17 passed；W0 ✅；下一步：T1-01（W1 数据与检索底座） |
| 2026-12-18 | 新增 `TASKS.md`（W0–W6 有序任务清单）；Skill/规则新增「收尾 5 项汇报」（任务ID/参考设计文档/重点问题/验证/下一步）并要求每步勾选 TASKS | 规则生效；下一步：T0-01 |
| 2026-12-18 | Skill/规则新增「作用域」强约束：提到 ai-demo 时只管 `ai-demo/` 目录，其他目录不看不动 | 规则生效；下一步：W0 脚手架 |
| 2026-12-18 | 按用户要求改设计：① 去除全部 v 几表述（一版干净文档）② 新增「设计问题先报告（reports/design-issues.md）→ 用户确认 → 再改 docs」规则（Skill/规则/README/PROGRESS）③ 固定 FastAPI 单后端、去掉 Java BFF ④ LLM 改为 DeepSeek 官方 `deepseek-flash` / `deepseek-pro`（不用 OpenAI 兼容接口/百炼） | 设计/规则已更新；下一步：W0 脚手架 |
| 2026-12-18 | Skill/规则/本文件增补「工程必须基于 `design/docs` 实现」强约束（SSOT + 契约逐字对齐 + 红线必看） | 规则生效；下一步：W0 脚手架 |
| 2026-12-18 | 初始化进度文档；记录设计已完成、代码未开始 | 下一步：W0 脚手架 |
