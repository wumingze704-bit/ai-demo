# HANDOVER · 跨窗口交接（文件地图 + 对外函数签名 + 与设计不一致的现状）

> 开工顺序见 `design/README.md §5`；状态与下一步看 `PROGRESS.md`；任务看 `TASKS.md`。本文件每个阶段结束时更新。
> 这里只列 S3 起要调用的入口；常量和 dataclass 的完整字段以代码 docstring 为准。

## 1. 当前状态

- 最后更新：2026-12-23
- 已完成：T0-01…T0-09、**T1-01…T1-13（S1 收尾完成）**、T2-01…T2-08；S2 待做 T2-09…T2-13；设计已重组为 S0–S9 + `contracts.md`，代码尚未按新设计全部修改（差距见 §4）。
- 下一步：T2-09（Function Calling + 请求级预算 + 舆情接 `market_data/`）→ T2-10 → T2-11 → T2-12 → T2-13 → S3（T3-01 起）。
- 依赖：`requirements.txt` 已含 fastapi / pydantic-settings / langgraph / langgraph-checkpoint-sqlite / aiosqlite / qdrant-client / rank-bm25 / openpyxl / pdfplumber / httpx / redis（可选）/ reportlab / pytest；T1-09 加 akshare。代码需兼容 Python 3.11+。

## 2. 文件地图

| 模块        | 文件                                                                                                         | 一句话                                                                                                          |
| ----------- | ------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------- |
| 配置        | `app/config.py`                                                                                              | `Settings`（pydantic-settings，字段 = 契约 §八 小写）、必填校验、密钥脱敏                                       |
| 模型        | `app/schemas.py`                                                                                             | HTTP 请求 / 响应、`GraphState`、8 类 SSE 事件判别联合、`StockCode` / `ReportPeriod`                             |
| 上下文      | `app/dependencies.py`                                                                                        | `X-Trace-Id` / `X-User-Id` 依赖与 contextvar                                                                    |
| 数据库      | `app/db/schema.sql`、`sqlite_db.py`                                                                          | 14 表 DDL；只读 / 写连接；参数化 `query_financial_db`                                                           |
| 向量库      | `app/db/vector_store.py`                                                                                     | Qdrant local / remote、两集合、filter 检索、版本失效、降级信号                                                  |
| RAG         | `app/rag/parser.py`、`chunker.py`、`embedding.py`、`bm25_index.py`、`ingest.py`、`rerank.py`、`retriever.py` | 解析（XML 表格）、切分、embedding（API + 本地哈希）、BM25Plus、入库（去重 / 版本）、Rerank、混合检索 + citation |
| 脚本        | `app/scripts/seed_data.py`、`ingest_docs.py`                                                                 | 生成 seed 样例（现状是虚构数据，T1-10 改造）；一键入库                                                          |
| 追踪        | `app/core/tracing.py`                                                                                        | trace_id、`node_wrapper`、`trace_events` 写入与回放、SSE trace 事件                                             |
| 模型路由    | `app/core/llm_router.py`                                                                                     | DeepSeek flash / pro 路由、重试、超时、pro→flash 降级、计量                                                     |
| 缓存 / 限流 | `app/core/cache.py`、`rate_limit.py`                                                                         | 内存 + 可选 Redis；令牌桶（用户 / 全局）                                                                        |
| 工具        | `app/tools/registry.py`、`builtin.py`、`app/core/tool_executor.py`                                           | 注册表与意图白名单；5 个内置工具；`SafeToolExecutor`                                                            |
| 护栏        | `app/core/guardrails.py`、`stream_guard.py`                                                                  | 输入护栏 / 输出合规 / 免责声明；流式攒批 + 滑动窗口 + 撤回                                                      |
| 幂等        | `app/core/idempotency.py`                                                                                    | chat `request_id`、approvals 乐观锁、ingest 辅助                                                                |
| 部署        | `deploy/docker-compose.qdrant.yml`、`deploy/qdrant/production.yaml`                                          | Qdrant 单容器、int8 量化                                                                                        |
| 测试        | `backend/tests/`                                                                                             | 每个模块一份测试；149 passed（2026-12-23 开发机重跑，见 PROGRESS §6）                                        |
| 检索评测    | `app/evals/retrieval_cases.jsonl`、`app/evals/retrieval_eval.py`                                             | 20 条检索用例 + 四组消融（`--rebuild-cases` 重算金标、`--calibrate` 标阈值）；表见 README「S1 · 检索评测与消融」 |
| 外部数据    | `app/market_data/`（models / normalize / throttle / akshare_provider / cninfo_provider / fixture_provider / tushare_provider / factory） | 四个 Protocol 的适配层、字段归一、出站闸门（限流 / 超时 / 重试 / 熔断）、`market_data_health()` |
| 同步与录制  | `app/scripts/record_fixtures.py`、`app/scripts/sync_market_data.py`                                          | 录制真实 fixture 集（进 git）；同步财报 / 新闻 / 定期报告、`sync_health()`、快照导出                          |
| 章节与扫描  | `app/rag/sections.py`、`app/rag/scan.py`                                                                     | 定期报告章节截取（命中率统计）；入库注入特征扫描（`suspicious`，红线 12）                                     |

## 3. 对外函数签名（S3 起会直接调用的）

```python
# app/config.py
class Settings(BaseSettings):                 # 字段 = .env 变量名小写
    sqlite_file -> Path; qdrant_dir -> Path
    missing_required() -> list[str]; validate_required() -> Settings; safe_summary() -> dict
def get_settings() -> Settings                # lru_cache；无真实 .env 时抛 SettingsError（预期）
def clear_settings_cache() -> None

# app/dependencies.py
TRACE_ID_HEADER = "X-Trace-Id"; USER_ID_HEADER = "X-User-Id"
async def get_trace_id(x_trace_id=Header(None)) -> str
async def get_user_id(x_user_id=Header(None)) -> str | None
def request_context(trace_id: str, user_id: str | None = None) -> ContextManager[str]

# app/db/sqlite_db.py
connect_readonly(db_path=None) -> sqlite3.Connection          # mode=ro + query_only
connect_write(db_path=None) -> sqlite3.Connection             # T1-10 起需开 WAL + busy_timeout
init_schema(db_path=None) -> None
query_financial_db(stock_code, report_period=None, metrics=None, *, conn=None, db_path=None, limit=100) -> list[FinancialMetric]
list_report_periods(stock_code, *, conn=None, db_path=None) -> list[str]
class InvalidQueryParam(ValueError)                            # 非法参数（路由层转澄清）

# app/db/vector_store.py
class VectorStore(mode="local", path=None, url="", api_key="", timeout_s=5, dim=1024):
    from_settings(settings); ensure_collections(); health() -> bool; close()
    upsert_financial_chunks(items) -> int; mark_doc_version_inactive(doc_id, keep_version)
    search_financial_docs(vector, *, top_k=20, score_threshold=0.2, stock_code=None, report_period=None, active=True, doc_id=None) -> list[VectorHit]
class VectorStoreUnavailable(RuntimeError)                     # 降级信号

# app/rag/retriever.py
class Retriever(db_path=None, vector_store=None, embedding_client=None, rerank_mode="local", ...):
    from_settings(settings, ...); retrieve(query, *, stock_code=None, report_period=None, top_k=5) -> RetrievalResult; close()
@dataclass class RetrievalResult(query, search_query, chunks, citations, rag_hit, degraded, fallback_message, debug)
@dataclass(frozen=True) class Citation(id, source, page, section, snippet, score, chunk_id)   # .to_event_dict()
default_retriever(*, db_path=None) -> Retriever

# app/rag/ingest.py
ingest_file(file_path, stock_code, report_period, *, db_path=None, vector_store=None, embedding_client=None, task_id=None, ocr_enabled=False) -> IngestResult

# app/core/tracing.py
resolve_trace_id(trace_id=None) -> str
class Tracer(trace_id=None, *, thread_id=None, db_path=None, sink=None, enabled=True, store=None):
    emit(node, event="done", *, model=None, latency_ms=None, prompt_tokens=None, completion_tokens=None, retry=0, error=None, payload=None, source=None, prefix_hash=None, ...) -> TraceEvent | None
    node_wrapper(name, *, source=None, prefix_hash=None) -> decorator          # 同步 / 异步
fetch_trace_events(trace_id, *, db_path=None) -> list[dict]
make_sse_trace_event(*, trace_id, node, status, model=None, source=None, latency_ms=None, tokens=None, prefix_hash=None) -> dict

# app/core/llm_router.py
PURPOSE_ROUTES: dict[str, RouteConfig]       # 现有 purpose 见代码；T2-11 按 S2 §1.4 补齐
class LLMRouter(settings=None, *, transport=None, tracer=None, db_path=None, concurrency=8, backoff_base_s=0.5, sleep=None):
    from_settings(settings, **kw); api_configured -> bool; safe_summary() -> dict
    async complete(purpose, messages, *, temperature=None, max_tokens=None, timeout_s=None, response_format=None, trace_id=None, tracer=None) -> LLMResponse
@dataclass class LLMResponse(ok, content, model, purpose, prompt_tokens, completion_tokens, latency_ms, retries, fallback_used, degraded, error, trace_id, usage)

# app/core/cache.py / rate_limit.py
result_cache(store=None) -> Cache; metric_cache(store=None) -> Cache; result_cache_key(user_id, query, slots=None) -> str
class RateLimiter(*, per_user_per_min=20, global_per_min=120, ...): from_settings(settings); allow(user_id) -> RateLimitDecision
retry_after_headers(decision) -> dict

# app/tools/registry.py / builtin.py
ALLOWED_TOOLS: dict[intent, tuple[tool, ...]]
class ToolRegistry: register(spec, handler, *, args_model=None); llm_schemas() -> list[dict]; allowed_tools_for(intent); is_allowed(tool, intent)
@dataclass class ToolContext(db_path=None, retriever=None, sentiment_path=None, sentiment_scenario="auto", settings=None)
build_default_registry() -> ToolRegistry

# app/core/tool_executor.py
class SafeToolExecutor(*, registry=None, context=None, db_path=None, cache=None, tracer=None, timeout_s=None, max_tool_calls=5, schema_retries=1, timeout_retries=1, ...):
    new_turn_budget() -> ToolBudget; close()
    async execute(tool_name, args, *, intent, trace_id=None, budget=None, args_retry_fn=None) -> ToolResult
@dataclass class ToolResult(ok, data, source, confidence, latency_ms, error, status, tool, cached, degraded)   # .to_dict() = 6 字段 envelope
build_default_executor(*, db_path=None, cache=None, tracer=None) -> SafeToolExecutor

# app/core/guardrails.py / stream_guard.py
class InputGuardrail: check(query, *, max_chars=None) -> InputGuardrailResult     # 命中 error_code="4002"
class ComplianceGuardrail: check(text); rewrite(text, *, append_disclaimer=True); ensure_disclaimer(text)
get_disclaimer(*, base_dir=None) -> str; load_guardrails(base_dir=None) -> GuardrailConfig
class StreamGuard(*, blacklist=None, buffer_chars=12, window_min=6): feed(chunk) -> list[dict]; finish(final_chunk=None) -> list[dict]
async def guard_stream(source: AsyncIterator[str], *, guard=None) -> AsyncIterator[dict]

# app/core/idempotency.py
class ChatIdempotencyStore(db_path=None, *, ttl_s=600):
    acquire(request_id, *, user_id, thread_id, trace_id=None) -> ChatIdempotencyDecision   # proceed / conflict / replay / forbidden
    mark_done(request_id, *, trace_id=None); mark_failed(request_id, ...)
class ApprovalStore(db_path=None, *, ttl_s=1800):
    create(trace_id, thread_id, *, payload=None, action_id=None) -> ApprovalRecord
    resume(action_id, decision, *, idempotency_key=None, thread_id=None) -> ResumeDecision   # should_advance
    mark_resumed(action_id); mark_ended(action_id)
```

## 4. 与设计不一致的现状（按计划在对应任务中修改）

| 现状                                                                                                                                | 设计要求                                                                   | 修改任务                                            |
| ----------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------- | --------------------------------------------------- |
| `SQLITE_PATH` 默认 `seed.sqlite`；`seed_data.py` 生成虚构数据与 `sentiment_mock.json`；旧 seed 语料已在 Qdrant / `rag_documents` 里 | 业务库 `app.sqlite`；测试用录制的 fixture 集；入库真实年报前清空 seed 语料 | T1-10、T1-11                                        |
| 写连接未开 WAL；`.gitignore` 缺 `data/filings/`、`data/snapshots/`、`design/txt/`                                                   | WAL + busy_timeout；补齐忽略项                                             | T1-10                                               |
| `documents` / `rag_documents` / payload 无 `owner_user_id`，检索无归属过滤                                                          | 上传私有，检索限"公共或本人"                                               | T1-11                                               |
| `fetch_market_sentiment` 读 mock JSON，缓存 60s                                                                                     | 走 `market_data/`，缓存 300s / 行情 30s，`retry_on_timeout=false`          | T2-09                                               |
| `fetch_market_sentiment` 只读 `news_items`（同步过的新闻）；实时拉取 + 缓存 300s / 行情 30s 还没接 `market_data/`              | 走 `market_data/`，缓存 300s / 行情 30s，`retry_on_timeout=false`          | T2-09                                               |
| `ToolBudget` 单层；执行器对所有工具超时重试；`calculate_metric` 无 `roe`                                                            | 分支 5 / 请求 15；外部数据工具不重试；加 `roe`                             | T2-09                                               |
| `LLMRouter` 无 tools / 流式 / JSON 输出 / 缓存命中计量；无 Mock LLM                                                                 | S2 §3.1–3.5                                                                | T2-09…T2-13                                         |
| `GraphState` 26 字段、无 reducer；`ChatRequest` / `ThreadCreateRequest` 含 `user_id`；`approvals` / `trace_events` 无 `user_id`     | S3 §3.1；契约 §5.1 / §7                                                    | T3-01                                               |
| `ApprovalStore.create` 用随机 `new_action_id()`                                                                                     | 确定性 `action_id` + `INSERT OR IGNORE`                                    | T6-03                                               |
| `guardrails.py` 同时兼容 `app/prompts/` 与 `app/guardrail/`                                                                         | 只用 `app/prompts/`                                                        | T4-01                                               |
| `.env.example` 只有 28 个变量                                                                                                       | 契约 §八 全量                                                              | T1-09（数据源）、T2-13（`LLM_MODE`）、T3-01（其余） |

## 5. 已知问题

- local Qdrant 同一 `path` 只允许一个客户端实例，`VectorStore.close()` / `with` 必须调用。
- `get_settings()` 无真实 `.env` 时抛 `SettingsError`；不依赖配置的脚本不要 import config，`default_*()` 工厂会回落 `Settings()` 默认值并标 degraded。
- 模型默认值改为 `deepseek-v4-pro` 后已于 2026-12-23 在开发机重跑 pytest → 126 passed（T0-09 ③ 完成）。
