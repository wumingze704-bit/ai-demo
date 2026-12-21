# HANDOVER · 跨窗口 AI 编程交接文档

> 规则：`design/docs/18-roadmap.md §11.1` —— 每个窗口完成后必须更新本文件：已创建/修改的文件清单、核心类/函数签名、已完成/未完成 TODO、已跑过的测试与评测结果、已知问题。
> 新窗口动手前顺序：`DESIGN_SPEC.md` → `HANDOVER.md` → `PROGRESS.md`（本地）→ `TASKS.md`（本地）→ `design/README.md` §3 当前窗口阅读包。
> **禁止**在未读文档的情况下擅自更改接口 / 目录 / 事件契约。

---

## 当前状态

- 最后更新：2026-12-20
- 已完成窗口：**W0 脚手架与文档 ✅**（T0-01 … T0-08）、**W1 数据与检索底座 ✅**（T1-01 … T1-08）、**W2 核心基础设施 ✅**（T2-01 … T2-08）
- 下一个窗口：**W3 Agent 编排与接口**（T3-01 … T3-09）
- 运行环境：Windows + Python 3.11.9（设计目标 3.12，代码保持 3.11+ 兼容）
- W1 实装依赖：`rank-bm25 0.2.2`、`pdfplumber 0.11.11`、`qdrant-client 1.20.1`（`requirements.txt` 已含）；W2 **无新增依赖**（沿用 `httpx`，`redis` 仍可选且本机未安装 → 自动内存）
- 2026-12-20 用户要求：`design/`、`TASKS.md`、`PROGRESS.md` 一并纳入 git 并推送到 `origin/develop`；`.env`、`*.pem`、`*.sqlite`、`data/qdrant/`、`.clinerules/`、`reports/` 仍由 `.gitignore` 排除
- 规范更新（2026-12-19，用户要求）：skill 新增硬性规则 9 +【代码注释规范】（模块 / 类 / 函数 docstring + 关键逻辑行内注释 + 测试注释，写“为什么 + 契约 / 红线依据”，不复述代码）；`.clinerules/progress-tracker.md` 第 7 条同步；W0 现有代码（`config.py` / `schemas.py` / `dependencies.py` / `seed_data.py` + 4 个测试文件）已按规范补注释，W1 起新代码同样适用

---

## W0 已创建 / 修改的文件

### 项目文档（根）
| 文件 | 说明 |
| --- | --- |
| `README.md` | 项目介绍 / 架构图 / 技术栈 / 目录结构 / 启动步骤 / 示例数据说明 / 面试要点摘要 / 已知不足 |
| `DESIGN_SPEC.md` | 设计规格书指针（设计正文在 `design/README.md`，已随仓库提交） |
| `HANDOVER.md` | 本文件 |

### 后端脚手架（`backend/`）
| 文件 | 说明 |
| --- | --- |
| `.env.example` | 全量占位符，与 `15-api-sse-env.md §八` 逐项一致（28 个变量） |
| `requirements.txt` | fastapi / uvicorn / pydantic / pydantic-settings / langgraph / aiosqlite / qdrant-client / rank-bm25 / openpyxl / pdfplumber / httpx / redis / reportlab / pytest 等 |
| `pytest.ini` | `testpaths = tests`、`pythonpath = .` |
| `app/__init__.py`、`app/{core,db,rag,tools,agents,evals,scripts}/__init__.py` | 包骨架 |
| `app/config.py` | `Settings`（pydantic-settings）、`is_placeholder`、`get_settings`、`clear_settings_cache`、`SettingsError` |
| `app/schemas.py` | 请求/响应模型、`GraphState`、SSE 8 类事件 + 判别联合 `SSEEvent`、正则类型 `StockCode`/`ReportPeriod` |
| `app/dependencies.py` | `get_trace_id` / `get_user_id` 依赖、`request_context` / `bind_context` / `reset_context`、`new_trace_id` |
| `app/scripts/seed_data.py` | 示例数据生成（`generate_all(data_dir)`、`build_sentiment_mock()`、`write_financial_xlsx`、`write_financial_pdf`、`rebuild_sqlite`） |
| `tests/test_config.py`、`test_schemas.py`、`test_dependencies.py`、`test_seed_data.py` | W0 验证单测（17 项） |
| `data/seed.sqlite`、`data/seed/*.xlsx|pdf`、`data/sentiment_mock.json` | `seed_data.py` 生成（sqlite 与 qdrant 目录被 `.gitignore` 忽略；样例文件与 sentiment json 可入库） |

### 目录骨架
- `backend/app/{core,db,rag,tools,agents,evals,scripts}`、`backend/tests`、`backend/data/{seed,qdrant}`、`deploy/qdrant`、`frontend/`（`.gitkeep` 占位，W5 实现）

## W1 已创建 / 修改的文件

| 文件 | 说明 |
| --- | --- |
| `backend/app/db/schema.sql` | 14 张表 DDL（13 §5.1 列名逐字对齐；`documents` PK `(doc_id, version)`；`trace_events` 加 `payload_summary`；`financial_metrics` 联合索引 `idx_financial_metrics_stock_period`；`rag_documents.chunk_id` 唯一索引） |
| `backend/app/db/sqlite_db.py` | `connect_readonly`（`mode=ro` + `query_only=ON`）、`connect_write`、`init_schema`、`query_financial_db`、`list_report_periods`、`fetch_active_chunks`、`explain_query_plan`/`financial_metrics_plan`、校验 `validate_stock_code`/`validate_report_period`/`validate_metric_keys` |
| `deploy/docker-compose.qdrant.yml` | Qdrant 单容器（镜像 `qdrant/qdrant:v1.12.4`、`mem_limit: 1536m`、`QDRANT__SERVICE__API_KEY=${QDRANT_API_KEY}`、`${QDRANT_DATA_DIR:-./qdrant_storage}`、端口只绑 `127.0.0.1`） |
| `deploy/qdrant/production.yaml` | int8 标量量化 + `telemetry_disabled: true`（不写 api_key） |
| `backend/app/db/vector_store.py` | `VectorStore`（local/remote、`timeout=5s`、`ensure_collections`、`upsert_financial_chunks`、`mark_doc_version_inactive`、`search_financial_docs`、`health`、`list_collections`）、`FinancialChunkPoint`、`VectorHit`、`VectorStoreUnavailable`、`default_vector_store` |
| `backend/app/rag/parser.py` | `parse_xlsx` / `parse_pdf` / `parse_file` / `extract_table_rows` / `build_financial_table_xml` / `normalize_text` / `is_noise_line`；`ParsedDocument` / `ParsedBlock` |
| `backend/app/rag/chunker.py` | `chunk_document`（400–800 字、overlap 80–120、表格整表一 chunk、语义完整性合并 ≤2 次）、`TextChunk`、`chunk_content_hash` |
| `backend/app/rag/embedding.py` | `EmbeddingClient`（API + 本地哈希兜底）、`EmbeddingResult`、`local_hash_embedding`、`default_embedding_client` |
| `backend/app/rag/bm25_index.py` | `tokenize_zh`、`Bm25Doc`、`BM25Index`（rank_bm25 **BM25Plus**；`from_sqlite`、`get_top_n`） |
| `backend/app/rag/ingest.py` | `ingest_file`、`IngestResult`、`compute_doc_id`、`compute_task_id`、`compute_file_hash`、`build_chunk_id` |
| `backend/app/scripts/ingest_docs.py` | 一键入库 CLI（`ingest_seed_docs`、`parse_seed_file_name`、`main`；默认 4 份 xlsx，`--formats xlsx,pdf`） |
| `backend/app/rag/rerank.py` | `rerank` / `rerank_local` / `normalize_bm25`、`Candidate`、`RerankOutcome`、`RERANK_SCORE_THRESHOLD=0.35`、`BM25_HALF=0.8` |
| `backend/app/rag/retriever.py` | `Retriever`（`retrieve`）、`rewrite_query`、`Citation`、`RetrievalResult`、`_rrf_merge`、`FALLBACK_MESSAGE`、`default_retriever` |
| `backend/tests/test_sqlite_db.py` / `test_deploy_config.py` / `test_vector_store.py` / `test_parser.py` / `test_chunker.py` / `test_ingest.py` / `test_retriever.py` | W1 单测（6 + 2 + 7 + 6 + 7 + 6 + 8 = 42 项；全量 59 passed） |
| `backend/data/seed.sqlite`、`backend/data/qdrant/` | 重建为 14 表 + 4 份 xlsx 入库（12 chunk）；均被 `.gitignore` 忽略（本地产物） |

## W2 已创建 / 修改的文件

| 文件 | 说明 |
| --- | --- |
| `backend/app/core/tracing.py` | `resolve_trace_id`、`Tracer`（`emit` / `node_wrapper` 同步+异步）、`TraceEvent`（`to_sse_trace_event`）、`TraceStore`（写/回放 `trace_events`）、`fetch_trace_events`、`make_sse_trace_event`、`summarize_payload`/`redact_text`/`payload_hash`/`now_iso` |
| `backend/app/core/llm_router.py` | `PURPOSE_ROUTES`（§1.4 路由表）、`route_for`、`LLMRouter`（`complete` / `from_settings` / `safe_summary`）、`LLMResponse`、`RouteConfig`、`LLMUnknownPurpose`、`LLMTransportError`、`_httpx_post_json`、`default_llm_router` |
| `backend/app/core/cache.py` | `KeyValueStore`、`MemoryStore`、`RedisStore`、`FallbackStore`、`Cache`、`result_cache`/`metric_cache`/`default_cache`、`result_cache_key`/`metric_cache_key`/`make_cache_key`、`RESULT_TTL_S=300`/`METRIC_TTL_S=600` |
| `backend/app/core/rate_limit.py` | `TokenBucket`、`RateLimiter`（`allow`/`from_settings`）、`RateLimitDecision`、`RedisRateLimitBackend`（Lua 原子双桶）、`retry_after_headers`、`ERROR_CODE_RATE_LIMITED="4290"`、`default_rate_limiter` |
| `backend/app/tools/registry.py` | `ToolSpec`、`RegisteredTool`、`ToolRegistry`（`register`/`get`/`llm_schemas`/`allowed_tools_for`/`is_allowed`）、`ALLOWED_TOOLS`（9 intent）、`INTENTS`、`BUILTIN_TOOL_NAMES`、`ToolPayload`、`json_schema_for`、`ToolError`/`ToolExecutionError`/`ToolUnavailableError` |
| `backend/app/tools/builtin.py` | `ToolContext`、5 参数模型（`QueryFinancialDbArgs` / `SearchFinancialDocsArgs` / `FetchMarketSentimentArgs` / `CalculateMetricArgs` / `AskClarifyArgs`）、5 handler（`*_tool`）、`build_default_registry()`、`DEFAULT_SENTIMENT_PATH`、`HIGH_RISK_DEBT_RATIO_THRESHOLD=80.0` |
| `backend/app/core/tool_executor.py` | `SafeToolExecutor`（`execute` / `new_turn_budget` / `close`）、`ToolBudget`、`ToolResult`（`to_dict`/`to_cache`/`from_cache`）、`hash_args`、`build_default_executor`、`STATUS_*` 常量 |
| `backend/app/core/guardrails.py` | `InputGuardrail`（`check`/`is_allowed`）、`ComplianceGuardrail`（`check`/`rewrite`/`ensure_disclaimer`；别名 `OutputGuardrail`）、`load_guardrails`、`get_disclaimer`、`guardrail_blocked_event`、`GuardrailConfig`、结果 dataclass、默认词表 / `SAFE_REPLACEMENT_SENTENCE` / `ERROR_CODE_GUARDRAIL="4002"` / `MAX_QUERY_CHARS=500` |
| `backend/app/core/stream_guard.py` | `StreamGuard`（`feed`/`finish`/`pending_text`/`from_settings`）、`guard_stream`（异步流包装 + 取消上游）、`token_event`、`heartbeat_comment`、`BUFFER_CHARS=12`/`SSE_HEARTBEAT_S=15`/`REQUEST_HARD_TIMEOUT_S=120`/`BLOCK_REASON_COMPLIANCE`/`SAFE_BLOCK_MESSAGE` |
| `backend/app/core/idempotency.py` | `ChatIdempotencyStore`（`acquire`/`get`/`mark_done`/`mark_failed`/`purge_expired`）、`ApprovalStore`（`create`/`get`/`resume`/`mark_resumed`/`mark_ended`/`expire_stale`）、`new_action_id`、`ingest_task_record`/`is_duplicate_ingest`/`compute_ingest_task_id`、状态常量 / `ERROR_CODE_CONFLICT="4003"`/`ERROR_CODE_NOT_FOUND="4004"` |
| `backend/tests/test_tracing.py` / `test_llm_router.py` / `test_cache_rate_limit.py` / `test_tool_executor.py` / `test_guardrails.py` / `test_stream_guard.py` / `test_idempotency.py` | W2 单测（6 + 9 + 10 + 13 + 10 + 10 + 9 = 67 项；全量 126 passed） |
| `reports/design-issues.md` | 新增 DI-004（`guardrail_blocked.partial` 字段口径）与 DI-005（`prompts/` vs `guardrail/` 词表目录口径），均 `待确认` |

---

## 核心类 / 函数签名（W1 起可直接复用）

### `app/config.py`
```python
BACKEND_DIR: Path              # backend/
ENV_FILE: Path                 # backend/.env
class SettingsError(RuntimeError): ...
def is_placeholder(value: str | None) -> bool  # 空 / <...> / set-me 等视为缺失
class Settings(BaseSettings):
    # 字段名 = .env 变量名小写（28 个，见 .env.example）
    # 必填：deepseek_api_key, deepseek_api_base_url, embedding_api_url, embedding_api_key
    #       rerank_mode=api 时：rerank_api_url, rerank_api_key, rerank_model_name
    #       qdrant_mode=remote 时：qdrant_url, qdrant_api_key
    # qdrant_mode/rerank_mode 的占位写法 "local|remote"/"api|local" 归一为 local
    sqlite_file -> Path        # SQLITE_PATH 按 backend/ 解析
    qdrant_dir  -> Path        # QDRANT_PATH 按 backend/ 解析
    missing_required() -> list[str]      # 只返回环境变量名
    validate_required() -> Settings      # 缺失抛 SettingsError
    safe_summary() -> dict[str, Any]     # 密钥脱敏为 "***"
def get_settings() -> Settings           # lru_cache 单例（会做必填校验）
def clear_settings_cache() -> None
```
> 注意：`get_settings()` 无真实 `.env` 时会抛 `SettingsError`（预期行为，DoD 要求）。不依赖配置的脚本（如 `seed_data.py`）不要 import config。

### `app/schemas.py`
- 正则：`STOCK_CODE_PATTERN = r"^\d{6}$"`、`REPORT_PERIOD_PATTERN = r"^\d{4}(Q[1-4]|H1|FY)$"`；类型 `StockCode` / `ReportPeriod`
- `GraphState(TypedDict, total=False)`（26 个字段，与 `03-graph.md §3.1` 一致）
- HTTP：`ChatRequest`、`ChatResumeRequest`、`UploadForm`、`UploadResponse`、`FeedbackRequest`、`FeedbackResponse`、`TraceEventRow`、`TraceResponse`、`MetricsSummaryResponse`（extra allow，W2/W3 补字段）、`ThreadCreateRequest`、`ThreadCreateResponse`、`MessageRow`、`MessagesResponse`、`ErrorResponse`、`HealthzResponse`
- SSE：`SSEStateEvent`、`SSETraceEvent`、`SSECitationEvent`、`SSEInterruptEvent`、`SSEGuardrailBlockedEvent`、`SSETokenEvent`、`SSEDoneEvent`、`SSEErrorEvent`、`Usage`、`SSEEvent`（discriminator=`type`）

### `app/dependencies.py`
```python
TRACE_ID_HEADER = "X-Trace-Id"; USER_ID_HEADER = "X-User-Id"
def new_trace_id() -> str                                   # uuid4().hex（32 位）
async def get_trace_id(x_trace_id: Header("X-Trace-Id") = None) -> str    # 透传或生成，写 contextvar
async def get_user_id(x_user_id: Header("X-User-Id") = None) -> str | None
def request_context(trace_id: str, user_id: str | None = None) -> ContextManager[str]
def bind_context(...) / reset_context(...)
def current_trace_id() -> str | None; def current_user_id() -> str | None
```

### `app/scripts/seed_data.py`
```python
COMPANIES = (600519 贵州茅台, 300750 宁德时代); PERIODS = ("2026Q2", "2026Q3")
METRIC_DEFS: 10 个 (metric_key, metric_name, unit)
generate_all(data_dir: Path = backend/data) -> dict   # 返回 sqlite/documents/financial_metrics/seed_files/sentiment
build_sentiment_mock() -> dict                         # scenarios.normal / scenarios.high_risk × 600519/300750
```
- **高风险样例**：`300750` `2026Q3` 资产负债率 **85.0%**（负债 8500 / 资产 10000），供 g12 HITL interrupt 演示。
- **表 DDL 衔接**：若 `backend/app/db/schema.sql` 存在（W1 落地后）则执行该 schema；否则用脚本内置的 `financial_metrics` / `documents` / `rag_documents` 3 表 fallback。**W1 写 `schema.sql` 时须保证这 3 张表列名/约束与 fallback 及 `13-data-model.md §5.1` 一致**，并让 seed 数据可直接被只读查询。

### W1 核心类 / 函数签名（W2/W3 可直接复用）

```python
# app/db/sqlite_db.py
DEFAULT_DB_PATH: Path; SCHEMA_FILE: Path; REQUIRED_TABLES: tuple[str, ...]   # 14 表
class SqliteDbError(RuntimeError); class InvalidQueryParam(ValueError)        # 4001 / 5002 语义
@dataclass(frozen=True) class FinancialMetric: stock_code, stock_name, report_period, metric_key,
    metric_name, value, unit, source_doc_id
validate_stock_code(s) / validate_report_period(p) / validate_metric_keys(keys)   # 非法抛 InvalidQueryParam
resolve_db_path(db_path=None) -> Path            # 入参 > SQLITE_PATH(相对 backend/) > backend/data/seed.sqlite
connect_readonly(db_path=None) -> sqlite3.Connection   # mode=ro + PRAGMA query_only=ON
connect_write(db_path=None) -> sqlite3.Connection
init_schema(db_path=None) -> None                # 执行 schema.sql（幂等）
table_names(conn) / missing_tables(conn)
query_financial_db(stock_code, report_period=None, metrics=None, *, conn=None, db_path=None, limit=100)
    -> list[FinancialMetric]                     # 参数化；report_period 缺省=全部期，metrics 缺省=全指标
list_report_periods(stock_code, *, conn=None, db_path=None) -> list[str]
fetch_active_chunks(*, conn=None, db_path=None, stock_code=None, report_period=None) -> list[dict]
explain_query_plan(conn, sql, params=()) -> list[str]; financial_metrics_plan(conn) -> list[str]

# app/db/vector_store.py
FINANCIAL_DOCS = "financial_docs"; USER_MEMORY = "user_memory"; TOOL_REGISTRY = "tool_registry"
class VectorStoreUnavailable(RuntimeError)
@dataclass(frozen=True) class FinancialChunkPoint(doc_id, chunk_id, stock_code, report_period, section, page,
    source_file, version, content_hash, text, active=True)   # .point_id(uuid5) / .payload()
@dataclass(frozen=True) class VectorHit(chunk_id, doc_id, text, score, payload)   # .stock_code/.report_period/...
class VectorStore(mode="local", path=None, url="", api_key="", timeout_s=5, dim=1024):
    from_settings(settings) -> VectorStore; default via default_vector_store()
    ensure_collections(); list_collections() -> list[str]; health() -> bool; close(); with 支持
    upsert_financial_chunks(items: Sequence[tuple[FinancialChunkPoint, Sequence[float]]]) -> int
    mark_doc_version_inactive(doc_id, keep_version) -> None
    search_financial_docs(vector, *, top_k=20, score_threshold=0.2, stock_code=None,
        report_period=None, active=True, doc_id=None) -> list[VectorHit]

# app/rag/parser.py
parse_file(path, *, ocr_enabled=False) -> ParsedDocument
parse_xlsx(path) -> ParsedDocument; parse_pdf(path, *, ocr_enabled=False) -> ParsedDocument
extract_table_rows(rows) -> (colmap, list[(metric, value, period)])
build_financial_table_xml(rows) -> str; normalize_text(s) -> str; is_noise_line(line) -> bool
@dataclass(frozen=True) class ParsedBlock(kind, text, section=None, page=None)   # kind: title/heading/paragraph/table
@dataclass class ParsedDocument(source_file, file_type, blocks=[], warnings=[])   # .text/.title/.tables

# app/rag/chunker.py
MIN_CHUNK_CHARS=400; MAX_CHUNK_CHARS=800; OVERLAP_MIN=80; OVERLAP_MAX=120; DEFAULT_OVERLAP=100; MAX_MERGE_TIMES=2
@dataclass(frozen=True) class TextChunk(index, text, section, page, kind, content_hash, char_count)
chunk_document(doc, *, min_chars=400, max_chars=800, overlap=100) -> list[TextChunk]   # overlap 越界抛 ValueError
```

```python
# app/rag/embedding.py
@dataclass(frozen=True) class EmbeddingResult(vectors, degraded, source)   # source: api/local_fallback/none
local_hash_embedding(text, dim) -> list[float]
class EmbeddingClient(api_url="", api_key="", model="bge-m3", dim=1024, timeout_s=10): .use_api; .embed(texts)
     from_settings(settings); default_embedding_client()

# app/rag/bm25_index.py
tokenize_zh(text) -> list[str]                     # 英文/数字词 + 中文二元组（单字串保留单字）
@dataclass(frozen=True) class Bm25Doc(chunk_id, doc_id, text, stock_code, report_period, section, page, source_file)
class BM25Index(docs): from_sqlite(db_path=None, *, stock_code=None, report_period=None) -> BM25Index
     get_top_n(query, n=20, *, stock_code=None, report_period=None) -> list[(Bm25Doc, float)]   # 只返回 score>0

# app/rag/ingest.py
@dataclass class IngestResult(task_id, doc_id, version, chunks, skipped_duplicate, status,
    degraded=False, vector_written=False, note=None, error=None, file_name="")
compute_doc_id(file_name) / compute_file_hash(content) / compute_task_id(content, code, period) / build_chunk_id(doc_id, version, index)
ingest_file(file_path, stock_code, report_period, *, db_path=None, vector_store=None, embedding_client=None,
    task_id=None, ocr_enabled=False) -> IngestResult

# app/scripts/ingest_docs.py
parse_seed_file_name(name) -> (code, period, ext) | None
ingest_seed_docs(seed_dir=None, *, formats=("xlsx",), db_path=None, qdrant_path=None) -> list[IngestResult]
main(argv=None) -> int    # python -m app.scripts.ingest_docs [--formats xlsx,pdf] [--db P] [--qdrant-path D] [--seed-dir D]

# app/rag/rerank.py
RERANK_SCORE_THRESHOLD=0.35; RERANK_TOP_MIN=3; RERANK_TOP_MAX=5; BM25_WEIGHT=0.6; VECTOR_WEIGHT=0.4; BM25_HALF=0.8
@dataclass class Candidate(chunk_id, doc_id, text, stock_code=None, report_period=None, section=None, page=None,
    source_file=None, vector_score=None, bm25_score=None, rrf_score=0.0, rerank_score=None)
@dataclass class RerankOutcome(candidates=[], degraded=False, source="local")
normalize_bm25(score) -> float | None; rerank_local(query, candidates) -> list[Candidate]
rerank(query, candidates, *, mode="local", api_url="", api_key="", model="", timeout_s=10) -> RerankOutcome

# app/rag/retriever.py
RRF_K=60; VECTOR_TOP_K=20; VECTOR_SCORE_THRESHOLD=0.2; BM25_TOP_K=20; RRF_TOP_K=20; SNIPPET_MAX_CHARS=200
FALLBACK_MESSAGE = "知识库未找到相关依据（已降级）"
rewrite_query(original, slots=None) -> str
@dataclass(frozen=True) class Citation(id, source, page, section, snippet, score, chunk_id="")  # .to_event_dict() 对齐 §7.2
@dataclass class RetrievalResult(query, search_query, chunks=[], citations=[], rag_hit=False,
    degraded=False, fallback_message=None, debug={})   # debug: bm25_hits/vector_hits/rrf_candidates/rerank_hits/top_score/degraded_reasons
class Retriever(db_path=None, vector_store=None, embedding_client=None, rerank_mode="local",
    rerank_api_url="", rerank_api_key="", rerank_model="", rerank_timeout_s=10):
    from_settings(settings, *, db_path=None, vector_store=None, embedding_client=None)
    retrieve(query, *, stock_code=None, report_period=None, top_k=5) -> RetrievalResult   # top_k 夹到 3–5
    close(); with 支持
default_retriever(*, db_path=None) -> Retriever
```

> 无 `.env` 时 `default_vector_store()/default_embedding_client()/default_retriever()` 回落 `Settings()` 默认（local Qdrant + 本地哈希 embedding → `degraded=True`）；`get_settings()` 仍按契约抛 `SettingsError`。

### W2 核心类 / 函数签名（W3 可直接复用）

```python
# app/core/tracing.py
EVENT_START="start"; EVENT_DONE="done"; EVENT_ERROR="error"; EVENT_SKIPPED="skipped"; PREVIEW_MAX_CHARS=80
resolve_trace_id(trace_id=None) -> str          # 显式 > contextvar（X-Trace-Id）> uuid4 hex
def redact_text(text) -> str; def payload_hash(value) -> str
summarize_payload(value, *, max_preview=80, extra=None) -> str    # JSON {hash, chars, preview, ...extra}
@dataclass class TraceEvent(trace_id, thread_id=None, node=None, event=None, model=None, latency_ms=None,
    prompt_tokens=None, completion_tokens=None, retry=0, error=None, payload_summary=None, created_at=..., id=None)
    tokens -> int | None; to_sse_trace_event(*, source=None, prefix_hash=None) -> dict   # §7.2 9 字段
class Tracer(trace_id=None, *, thread_id=None, db_path=None, sink=None, enabled=True, store=None):
    emit(node, event="done", *, model=None, latency_ms=None, prompt_tokens=None, completion_tokens=None,
         retry=0, error=None, payload=None, payload_summary=None, source=None, prefix_hash=None, trace_id=None) -> TraceEvent|None
    node_wrapper(name, *, source=None, prefix_hash=None) -> decorator（同步/异步）
class TraceStore(db_path=None): insert(event) -> int|None; fetch(trace_id) -> list[dict]
node_wrapper(name, *, trace_id=None, thread_id=None, db_path=None, sink=None, source=None, prefix_hash=None) -> decorator
emit_trace_event(node, event="done", **kwargs) -> TraceEvent|None
fetch_trace_events(trace_id, *, db_path=None) -> list[dict]
make_sse_trace_event(*, trace_id, node, status, model=None, source=None, latency_ms=None, tokens=None, prefix_hash=None) -> dict

# app/core/llm_router.py
MODEL_ROLE_FLASH="flash"; MODEL_ROLE_PRO="pro"; DEFAULT_MAX_CONCURRENCY=8; FALLBACK_RETRIES=1
@dataclass(frozen=True) class RouteConfig(purpose, model_role, temperature, max_tokens, timeout_s, fallback_role=None)
PURPOSE_ROUTES: dict[str, RouteConfig]   # input_guardrail/intent/query_rewrite/slot_extract/tool_args/
                                         # sentiment_summary/reflection/chief_analyst
route_for(purpose) -> RouteConfig        # 未知抛 LLMUnknownPurpose
@dataclass class LLMResponse(ok, content="", model="", purpose="", prompt_tokens=0, completion_tokens=0,
    latency_ms=0, retries=0, fallback_used=False, degraded=False, error=None, trace_id=None, usage={})  # to_dict()
class LLMRouter(settings=None, *, transport=None, tracer=None, db_path=None, thread_id=None, trace_sink=None,
    concurrency=8, backoff_base_s=0.5, sleep=None):
    from_settings(settings, **kwargs); api_configured -> bool; endpoint_url -> str
    model_for_role(role) -> str; safe_summary() -> dict
    async complete(purpose, messages, *, temperature=None, max_tokens=None, timeout_s=None,
        response_format=None, trace_id=None, tracer=None) -> LLMResponse
default_llm_router(**kwargs) -> LLMRouter

# app/core/cache.py
RESULT_TTL_S=300; METRIC_TTL_S=600; REDIS_TIMEOUT_S=1.0
class MemoryStore(clock=None): get(key) -> (hit, value); set(key, value, ttl_s); delete(key); clear()
class RedisStore(redis_url, *, namespace="cache", socket_timeout=1.0): ...   # 失败抛 CacheStoreError
class FallbackStore(primary, fallback): ...               # 主存储异常自动回退内存
make_cache_key(*parts) -> str (sha1); result_cache_key(user_id, query, slots=None) -> str;
metric_cache_key(stock_code, report_period=None, metrics=None) -> str
build_cache_store(redis_url="", *, namespace="cache", clock=None) -> KeyValueStore
class Cache(store=None, *, namespace="cache", default_ttl=300, clock=None): get/set(key, value, ttl_s=None)/delete/clear
result_cache(store=None, *, clock=None) -> Cache; metric_cache(...); default_cache(redis_url="", *, namespace, default_ttl, clock=None)

# app/core/rate_limit.py
ERROR_CODE_RATE_LIMITED="4290"; RETRY_AFTER_HEADER="Retry-After"; REDIS_TIMEOUT_S=1.0
@dataclass(frozen=True) class RateLimitDecision(allowed, scope=None, retry_after_s=0, limit=0, remaining=0.0)
retry_after_headers(decision) -> dict[str, str]
class TokenBucket(capacity, *, refill_per_minute=None, clock=None): available_tokens/consume/retry_after_s/reset
class RedisRateLimitBackend(client, *, prefix="rate_limit", clock_ms=None): from_url(redis_url); consume(...)
class RateLimiter(*, per_user_per_min=20, global_per_min=120, clock=None, backend=None):
    from_settings(settings, *, clock=None); allow(user_id) -> RateLimitDecision; reset()
default_rate_limiter() -> RateLimiter
```

```python
# app/tools/registry.py
TOOL_QUERY_FINANCIAL_DB / TOOL_SEARCH_FINANCIAL_DOCS / TOOL_FETCH_MARKET_SENTIMENT / TOOL_CALCULATE_METRIC / TOOL_ASK_CLARIFY
BUILTIN_TOOL_NAMES; INTENTS (9); ALLOWED_TOOLS: dict[intent, tuple[tool]]; TOOL_TIMEOUT_S=10.0; MAX_TOOL_CALLS_PER_TURN=5
@dataclass class ToolPayload(data, source="", confidence=0.9, degraded=False)
json_schema_for(model) -> dict
@dataclass(frozen=True) class ToolSpec(name, description, parameters, allowed_intents=(), timeout_s=10.0,
    max_calls_per_turn=5, idempotent=True, cache_ttl=0, read_only=True, source="")  # to_llm_schema()
@dataclass(frozen=True) class RegisteredTool(spec, handler, args_model=None)
class ToolRegistry(allowed_tools=None): register(spec, handler, *, args_model=None); get(name); require(name);
    names() sorted; specs() sorted; llm_schemas() sorted; allowed_tools_for(intent); is_allowed(tool_name, intent)

# app/tools/builtin.py
DEFAULT_SENTIMENT_PATH; HIGH_RISK_DEBT_RATIO_THRESHOLD=80.0
@dataclass class ToolContext(db_path=None, retriever=None, sentiment_path=None, sentiment_scenario="auto",
    settings=None, owns_retriever=False): sentiment_file(); get_retriever(); close()
QueryFinancialDbArgs / SearchFinancialDocsArgs / FetchMarketSentimentArgs / CalculateMetricArgs / AskClarifyArgs  # Pydantic extra=forbid
query_financial_db_tool / search_financial_docs_tool / fetch_market_sentiment_tool / calculate_metric_tool / ask_clarify_tool
build_default_registry() -> ToolRegistry

# app/core/tool_executor.py
MAX_SCHEMA_RETRIES=1; TIMEOUT_RETRIES=1; DEFAULT_BACKOFF_BASE_S=0.25; STATUS_OK/DENIED/SCHEMA_ERROR/TIMEOUT/BUDGET_EXCEEDED/ERROR
hash_args(args) -> str
@dataclass class ToolResult(ok, data=None, source="", confidence=0.0, latency_ms=0, error=None, status="ok",
    tool="", cached=False, degraded=False)   # to_dict() -> 6 字段 envelope; to_cache()/from_cache()
@dataclass class ToolBudget(max_calls=5, calls=0, per_tool=Counter()): remaining(); consume(tool_name, per_tool_limit=None)
class SafeToolExecutor(*, registry=None, context=None, db_path=None, cache=None, tracer=None, timeout_s=None,
    max_tool_calls=5, schema_retries=1, timeout_retries=1, backoff_base_s=0.25, sleep=None, clock=None):
    new_turn_budget() -> ToolBudget; close(); with 支持
    async execute(tool_name, args, *, intent, trace_id=None, budget=None, args_retry_fn=None) -> ToolResult
build_default_executor(*, db_path=None, cache=None, tracer=None) -> SafeToolExecutor
```

```python
# app/core/guardrails.py
ERROR_CODE_GUARDRAIL="4002"; MAX_QUERY_CHARS=500; DEFAULT_DISCLAIMER; SAFE_REPLACEMENT_SENTENCE
DEFAULT_INJECTION_PATTERNS / DEFAULT_UNAUTHORIZED_PATTERNS / DEFAULT_COMPLIANCE_BLACKLIST
@dataclass(frozen=True) class GuardrailConfig(injection_patterns, unauthorized_patterns, compliance_blacklist,
    disclaimer=DEFAULT_DISCLAIMER, max_query_chars=500)
@dataclass(frozen=True) class InputGuardrailResult(allowed, reason=None, matched=(), error_code=None, length=0)
@dataclass(frozen=True) class ComplianceCheckResult(passed, matched=(), reason=None)
@dataclass(frozen=True) class ComplianceRewriteResult(text, changed, matched, replaced_sentences, disclaimer_added)
get_disclaimer(*, base_dir=None) -> str                     # 读 prompts/guardrail 下 disclaimer.txt，缺失回退默认
load_guardrails(base_dir=None, *, include_defaults=True) -> GuardrailConfig
class InputGuardrail(config=None): check(query, *, max_chars=None) -> InputGuardrailResult; is_allowed(query, *, max_chars=None) -> bool
class ComplianceGuardrail(config=None, *, disclaimer=None): check(text); rewrite(text, *, append_disclaimer=True);
    ensure_disclaimer(text, *, disclaimer=None)             # 别名 OutputGuardrail
guardrail_blocked_event(reason="compliance_blacklist", *, retract=True) -> dict

# app/core/stream_guard.py
BUFFER_CHARS=12; BUFFER_MIN=10; BUFFER_MAX=20; WINDOW_MIN=6; SSE_HEARTBEAT_S=15; REQUEST_HARD_TIMEOUT_S=120
HEARTBEAT_COMMENT=": ping\n\n"; BLOCK_REASON_COMPLIANCE="compliance_blacklist"; SAFE_BLOCK_MESSAGE
token_event(content) -> dict; heartbeat_comment() -> str
class StreamGuard(*, blacklist=None, buffer_chars=12, window_min=6, reason="compliance_blacklist"):
    from_settings(settings, *, blacklist=None); feed(chunk) -> list[dict]; finish(final_chunk=None) -> list[dict]
    # 属性：blocked / blocked_reason / matched_term / partial / emitted_text / pending_text / window_size
async def guard_stream(source: AsyncIterator[str], *, guard=None) -> AsyncIterator[dict]   # token / guardrail_blocked；命中即 aclose 上游

# app/core/idempotency.py
CHAT_TTL_S=600; APPROVAL_TTL_S=1800; ERROR_CODE_CONFLICT="4003"; ERROR_CODE_NOT_FOUND="4004"
CHAT_RUNNING/DONE/FAILED; APPROVAL_PENDING/APPROVED/REJECTED/EXPIRED/RESUMED/ENDED
@dataclass(frozen=True) class ChatIdempotencyRecord(...); ChatIdempotencyDecision(action, record=None, error_code=None, replayed=False)
@dataclass(frozen=True) class ApprovalRecord(action_id, trace_id, thread_id, status, payload: dict|None, created_at, decided_at)
@dataclass(frozen=True) class ResumeDecision(action, record=None, should_advance=False, error_code=None, status=None)
new_action_id() -> str                                      # act_ + 12 hex
class ChatIdempotencyStore(db_path=None, *, ttl_s=600, clock=None): acquire(request_id, *, user_id, thread_id, trace_id=None);
    get(request_id); mark_done(request_id, *, trace_id=None); mark_failed(...); purge_expired() -> int
class ApprovalStore(db_path=None, *, ttl_s=1800, clock=None): create(trace_id, thread_id, *, payload=None, action_id=None);
    get(action_id); resume(action_id, decision, *, idempotency_key=None, thread_id=None) -> ResumeDecision;
    mark_resumed(action_id); mark_ended(action_id); expire_stale() -> int
ingest_task_record(task_id, *, db_path=None) -> dict|None; is_duplicate_ingest(task_id, *, db_path=None) -> bool
compute_ingest_task_id(content, stock_code, report_period) -> str   # 与 W1 compute_task_id 同口径
```


## 已完成 / 未完成 TODO

- [x] T0-01 开工前检查（PROGRESS/TASKS/design README；`reports/design-issues.md` 无真实待确认项，DI-001 为模板示例）
- [x] T0-02 目录骨架 + `__init__.py`
- [x] T0-03 `README.md` / `HANDOVER.md` / `DESIGN_SPEC.md`
- [x] T0-04 `.env.example` + `requirements.txt` + 核对 `.gitignore`
- [x] T0-05 `backend/app/config.py`
- [x] T0-06 `backend/app/schemas.py` + `dependencies.py`
- [x] T0-07 `backend/app/scripts/seed_data.py` + 运行产出
- [x] T0-08 W0 收尾（更新 PROGRESS/TASKS/变更日志）
- [x] **T1-01** `db/schema.sql` + `db/sqlite_db.py`（14 表 / 只读连接 / 参数化 `query_financial_db` / 索引断言）
- [x] **T1-02** `deploy/docker-compose.qdrant.yml` + `deploy/qdrant/production.yaml`（占位符 / 1536m / int8；`docker compose config` 通过）
- [x] **T1-03** `db/vector_store.py`（local/remote、两集合 + payload 索引 + int8 量化、`VectorStoreUnavailable` 降级信号）
- [x] **T1-04** `rag/parser.py`（xlsx/pdf → `<financial_table>` XML + 去噪 + 折行合并）
- [x] **T1-05** `rag/chunker.py`（400–800 字 / overlap 80–120 / 表格整表一 chunk / 语义完整性合并 ≤2 次）
- [x] **T1-06** `rag/embedding.py` + `rag/bm25_index.py` + `rag/ingest.py` + `scripts/ingest_docs.py`（去重/版本/幂等/降级；一键入库）
- [x] **T1-07** `rag/rerank.py` + `rag/retriever.py`（改写 / 多路召回 / RRF k=60 / Rerank 阈值 0.35 / 无依据 `rag_hit=false` / citation）
- [x] **T1-08** W1 收尾（seed 14 表重建 + ingest 12 chunk + pytest 59 passed + PROGRESS/TASKS 更新）
- [x] **T2-01** `core/tracing.py`（trace 透传/埋点/脱敏摘要/回放/SSE trace 事件）
- [x] **T2-02** `core/llm_router.py`（DeepSeek 官方 flash/pro 路由、重试≤2、超时、Pro→Flash 降级、Semaphore 8、token 计量/trace）
- [x] **T2-03** `core/cache.py` + `core/rate_limit.py`（结果 5min / 指标 10min 缓存、令牌桶 20·120/min、Redis 可选回退内存、429 语义）
- [x] **T2-04** `tools/registry.py` + `tools/builtin.py` + `core/tool_executor.py`（5 工具、白名单、schema 重试≤1、预算熔断、超时重试、缓存、`tool_calls` 留痕）
- [x] **T2-05** `core/guardrails.py`（Input/Output 护栏、合规改写、免责声明读取）
- [x] **T2-06** `core/stream_guard.py`（攒批 10–20 字 + 逐字符滑动窗口 + 命中取消/`guardrail_blocked(retract=true)`）
- [x] **T2-07** `core/idempotency.py`（chat request_id 幂等、approvals 乐观锁、ingest 辅助）
- [x] **T2-08** W2 收尾（pytest 126 passed、compileall 0、PROGRESS/TASKS 更新、DI-004/005 登记）
- [ ] **W3**：T3-01 `agents/prompts.py` + `prompts/` → … → T3-09 W3 收尾（见 `TASKS.md`）
- [ ] W4–W6：见 `TASKS.md`

---

## 已跑过的测试与评测结果（W0）

| 命令 | 结果 |
| --- | --- |
| `python app/scripts/seed_data.py`（连续两次） | 两次均成功：documents=8、financial_metrics=40、seed_files=8、sentiment JSON 生成；幂等 |
| `python -m pytest -q`（backend 目录） | **17 passed**（config 7 + schemas 6 + dependencies 2 + seed_data 2） |
| `git check-ignore` / `git status` | `.env`、`design/`、`reports/`、`PROGRESS.md`、`TASKS.md`、`data/*.sqlite`、`data/qdrant/` 已忽略；`.env.example` 与 `data/seed/*` 可见 |
| 代码注释补充验证（2026-12-19） | `pytest -q` → 17 passed（2.49s）；`python -m compileall -q app tests` → 退出码 0；`python app/scripts/seed_data.py` / `python -m app.scripts.seed_data` → 成功（8 / 40 / 8） |
| 设计问题修复校验（2026-12-19） | `15-api-sse-env.md §八` 与 `backend/.env.example` 均 28 变量、无差异；复制 `.env.example` 为临时 `.env` 构造 `Settings` → `qdrant_mode=local` / `rerank_mode=local`、`missing_required` = 4 个占位 key；`pytest` 17 passed |
| `pip install --dry-run --no-deps -r requirements.txt`（`PYTHONUTF8=1`） | 解析成功：Would install aiosqlite / langgraph / langgraph-checkpoint-sqlite / pdfplumber / pytest-asyncio / python-multipart / qdrant-client / rank-bm25 / redis；W0 实际所需 `pydantic-settings`、`openpyxl` 已装，`reportlab`/`fastapi`/`pydantic`/`pytest` 已存在（全量 `--dry-run` 带依赖解析在本机网络下较慢，未等完） |
| **W1**：`python -m pip install "rank-bm25>=0.2.2" "pdfplumber>=0.11" "qdrant-client>=1.12"` | 安装成功：rank-bm25 0.2.2 / pdfplumber 0.11.11 / qdrant-client 1.20.1 |
| **W1**：`cd backend; python -m pytest -q` | **59 passed**（W0 17 + test_sqlite_db 6 + test_deploy_config 2 + test_vector_store 7 + test_parser 6 + test_chunker 7 + test_ingest 6 + test_retriever 8），约 21s |
| **W1**：`python -m compileall -q app tests` | 退出码 0 |
| **W1**：`cd deploy; $env:QDRANT_API_KEY='<set-me>'; docker compose -f docker-compose.qdrant.yml config --quiet` | 退出码 0（无真实 IP/密钥） |
| **W1**：`cd backend; python app/scripts/seed_data.py` | 成功：documents=8 / financial_metrics=40 / seed_files=8（sqlite 走 14 表 `schema.sql`） |
| **W1**：`cd backend; python -m app.scripts.ingest_docs`（连续两次） | 第 1 次：4 份 xlsx `success`（各 3 chunk，vector_written=True，无 API → `[degraded]` 本地哈希向量）；第 2 次：4 份全部 `skipped_duplicate`（chunks=3 复用） |
| **W1 产物核对**（临时脚本） | `seed.sqlite`：14 表、missing []、`financial_metrics` 40、`documents` 12、`rag_documents` 12（active 12）、`ingest_tasks` 4（success）；`EXPLAIN QUERY PLAN` → `SEARCH financial_metrics USING INDEX idx_financial_metrics_stock_period (stock_code=? AND report_period=?)`；Qdrant 集合：`financial_docs` + `user_memory` |
| **W1 检索冒烟**（`default_retriever()`，无 `.env`） | `宁德时代 2026Q3 资产负债率是多少`（stock_code=300750, report_period=2026Q3）→ `rag_hit=True`，3 条 citation（0.892 / 0.832 / 0.829，source=`300750_2026Q3_report.xlsx`）；`今天天气怎么样` → `rag_hit=False`、`fallback_message="知识库未找到相关依据（已降级）"`、citations=[] |
| **W2**：`cd backend; python -m pytest -q` | **126 passed, 5 warnings in 32.22s**（W0/W1 59 + W2 67：test_tracing 6 / test_llm_router 9 / test_cache_rate_limit 10 / test_tool_executor 13 / test_guardrails 10 / test_stream_guard 10 / test_idempotency 9） |
| **W2**：`cd backend; python -m compileall -q app tests` | 退出码 0 |
| **W2**：`python -c "import app.core.{tracing,llm_router,cache,rate_limit,tool_executor,guardrails,stream_guard,idempotency}"` | 全部导入成功 |
| **W2 关键验证**（单测覆盖） | LLM 路由表/重试 0.5+1.0s/Pro→Flash 降级/占位配置不发请求/Semaphore(2)；trace 落库+脱敏+SSE 9 字段+回放；缓存 TTL 300/600 + Redis 回退；限流 20/min 与全局 5/min 拒绝 + Retry-After + Redis 熔断回退；工具白名单/schema 重试 1 次/预算 5 次熔断/超时重试 1 次/缓存 source=缓存/tool_calls 留痕；g10 注入拦截 + 合规改写 + 免责声明；流式攒批 10–20 字 + 跨 chunk 命中 + 停止拉取/关闭上游；chat 重放/409/4004 + approvals 重复 resume 不重复推进 + TTL 过期 |

> `run_eval --mode mock` 属 W4（T4-03），当前尚不存在；W1 收尾按 `TASKS.md` 跑 `pytest` 即可。

---

## 已知问题 / 待确认

1. **DI-001 / DI-002 / DI-003 已由用户确认并修改（2026-12-19）**：
   - DI-001：`06-rag.md §4.4 在线步骤 2` 与 `07-tools.md §4.5` 工具签名统一（`search_financial_docs(query, stock_code?, report_period?, top_k=5)`：`stock_code` 槽位有值必带，缺省不强行过滤，槽位不齐先 `clarify`）；
   - DI-002：`17-eval.md §10.1` g03 → 宁德时代、g04 → 茅台和宁德时代，表下加 seed 对齐注（g12 高风险样例 = 300750 2026Q3 资产负债率 85.0%）；
   - DI-003：`15-api-sse-env.md §八` `RERANK_MODE=local` / `QDRANT_MODE=local`（可选值写进注释）+ 篇首变更记录；`backend/.env.example` 与 `config.py` 注释已同步（`config.py` 保留含 `|` 占位写法容错）。
   - 详见 `reports/design-issues.md`；**W2 新增 DI-004 / DI-005 待确认**（见下方第 7 条）。
2. 本机 Python 3.11.9（设计写 3.12）：代码不使用 3.12 专属语法；`requirements.txt` 保持 3.11+ 可装。
3. `seed_data.py` 现在优先执行 W1 的 `db/schema.sql`（14 表），实测重建成功（`test_sqlite_db.py::test_seed_data_works_with_full_schema_and_queryable`）；**顺序**：先 `seed_data.py`（重建 sqlite，清空 rag_documents/ingest_tasks）→ 再 `ingest_docs.py`。
4. **W1 决策（不要推翻）**：BM25 用 `BM25Plus`（小语料 Okapi 负 IDF 召回丢失）；中文分词只用二元组；`normalize_text` 不用 NFKC（保留中文标点）；`documents` 复合主键 `(doc_id, version)`；`active` payload 索引用 BOOL；本地 rerank 归一化 `s/(s+0.8)` 按 seed 标定；无 API 时 embedding 走本地哈希兜底并 `degraded=True`。
5. **local Qdrant 注意**：同一 `path` 只允许一个 `QdrantClient` 实例（portalocker 锁）；`VectorStore.close()` / `with` 必须调用，否则同目录再次打开会报锁冲突；local 模式 `create_payload_index` 只告警（不影响 filter）。
6. qdrant-client 1.20 已移除 `QdrantClient.search()`，统一用 `query_points()`（remote 调不通时 `VectorStoreUnavailable` → 检索降级为 BM25，见 `test_retriever.py::test_qdrant_unavailable_degrades_to_bm25`）。
7. **W2 新增待确认设计问题（2026-12-20，见 `reports/design-issues.md`；不阻塞 W3 开工）**：
   - **DI-004**：`09-streaming-compliance.md §4.7` 写 `guardrail_blocked` 带 `partial` 字段，但契约 `15-api-sse-env.md §7.2` 与 `schemas.py::SSEGuardrailBlockedEvent` 只有 `type/reason/retract`；W2 实现按契约 15（`stream_guard` 只输出 `reason/retract`，`partial` 作为 `StreamGuard.partial` 内部属性供 trace）。若确认需要 `partial`，需先改 15 §7.2 + schema 模型后再改实现。
   - **DI-005**：`09 §4.7` 的 `guardrail/blacklist.json` 与 `14-project-layout.md` / T3-01 的 `prompts/` 目录口径不一致；W2 `guardrails.py` 已兼容读取 `backend/app/prompts/` 与 `backend/app/guardrail/`（`blacklist.json` / `disclaimer.txt`），并内置默认词表。建议确认统一为 `backend/app/prompts/`（W3 T3-01 落地时只用这一处）。
8. **W2 决策（不要推翻）**：DeepSeek 官方 API 用 `{base}/chat/completions` 直连 httpx（不用 OpenAI SDK）；LLM 超时取 `min(§1.4 节点超时, LLM_TIMEOUT_S)`；pro 失败切 flash 再重试 1 次；`LLM_MAX_RETRIES` 主模型重试 2 次；无配置/失败返回 `ok=False, degraded=True` 不抛异常；`payload_summary` 只存 hash/chars/脱敏 preview；缓存/限流 Redis 可选且失败回退内存；工具裁剪只在执行层（红线 11）；工具 `cache_ttl`：query 600 / search 300 / sentiment 60；sentiment `auto` 场景按最新期 `debt_ratio>80%` 选 high_risk；`MAX_QUERY_CHARS=500`（输入护栏 4002）；合规词表不含“投资建议/买卖建议”；`stream_guard` 尾部保留 `max(最长敏感词,6)` 窗口；`guard_stream` 命中即 `aclose()` 上游；approvals 防重靠 `action_id` 乐观锁（`idempotency_key` 不落库），`failed`/过期记录允许重跑。
