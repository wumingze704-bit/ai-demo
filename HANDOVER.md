# HANDOVER · 跨窗口 AI 编程交接文档

> 规则：`design/docs/18-roadmap.md §11.1` —— 每个窗口完成后必须更新本文件：已创建/修改的文件清单、核心类/函数签名、已完成/未完成 TODO、已跑过的测试与评测结果、已知问题。
> 新窗口动手前顺序：`DESIGN_SPEC.md` → `HANDOVER.md` → `PROGRESS.md`（本地）→ `TASKS.md`（本地）→ `design/README.md` §3 当前窗口阅读包。
> **禁止**在未读文档的情况下擅自更改接口 / 目录 / 事件契约。

---

## 当前状态

- 最后更新：2026-12-19
- 已完成窗口：**W0 脚手架与文档 ✅**（T0-01 … T0-08）
- 下一个窗口：**W1 数据与检索底座**（T1-01 … T1-08）
- 运行环境：Windows + Python 3.11.9（设计目标 3.12，代码保持 3.11+ 兼容）
- 规范更新（2026-12-19，用户要求）：skill 新增硬性规则 9 +【代码注释规范】（模块 / 类 / 函数 docstring + 关键逻辑行内注释 + 测试注释，写“为什么 + 契约 / 红线依据”，不复述代码）；`.clinerules/progress-tracker.md` 第 7 条同步；W0 现有代码（`config.py` / `schemas.py` / `dependencies.py` / `seed_data.py` + 4 个测试文件）已按规范补注释，W1 起新代码同样适用

---

## W0 已创建 / 修改的文件

### 项目文档（根）
| 文件 | 说明 |
| --- | --- |
| `README.md` | 项目介绍 / 架构图 / 技术栈 / 目录结构 / 启动步骤 / 示例数据说明 / 面试要点摘要 / 已知不足 |
| `DESIGN_SPEC.md` | 设计规格书指针（设计正文在本地 `design/README.md`，不纳入 git） |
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

## 已完成 / 未完成 TODO

- [x] T0-01 开工前检查（PROGRESS/TASKS/design README；`reports/design-issues.md` 无真实待确认项，DI-001 为模板示例）
- [x] T0-02 目录骨架 + `__init__.py`
- [x] T0-03 `README.md` / `HANDOVER.md` / `DESIGN_SPEC.md`
- [x] T0-04 `.env.example` + `requirements.txt` + 核对 `.gitignore`
- [x] T0-05 `backend/app/config.py`
- [x] T0-06 `backend/app/schemas.py` + `dependencies.py`
- [x] T0-07 `backend/app/scripts/seed_data.py` + 运行产出
- [x] T0-08 W0 收尾（更新 PROGRESS/TASKS/变更日志）
- [ ] **W1**：T1-01 `db/schema.sql` + `db/sqlite_db.py` → T1-02 `deploy/docker-compose.qdrant.yml` + `deploy/qdrant/production.yaml` → T1-03 `db/vector_store.py` → T1-04 `rag/parser.py` → T1-05 `rag/chunker.py` → T1-06 `rag/bm25_index.py` + `rag/ingest.py` + `scripts/ingest_docs.py` → T1-07 `rag/rerank.py` + `rag/retriever.py` → T1-08 W1 收尾
- [ ] W2–W6：见 `TASKS.md`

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

> `run_eval --mode mock` 属 W4（T4-03），当前尚不存在；W1 收尾按 `TASKS.md` 跑 `pytest` 即可。

---

## 已知问题 / 待确认

1. **DI-001 / DI-002 / DI-003 已由用户确认并修改（2026-12-19）**：
   - DI-001：`06-rag.md §4.4 在线步骤 2` 与 `07-tools.md §4.5` 工具签名统一（`search_financial_docs(query, stock_code?, report_period?, top_k=5)`：`stock_code` 槽位有值必带，缺省不强行过滤，槽位不齐先 `clarify`）；
   - DI-002：`17-eval.md §10.1` g03 → 宁德时代、g04 → 茅台和宁德时代，表下加 seed 对齐注（g12 高风险样例 = 300750 2026Q3 资产负债率 85.0%）；
   - DI-003：`15-api-sse-env.md §八` `RERANK_MODE=local` / `QDRANT_MODE=local`（可选值写进注释）+ 篇首变更记录；`backend/.env.example` 与 `config.py` 注释已同步（`config.py` 保留含 `|` 占位写法容错）。
   - 详见 `reports/design-issues.md`；**当前无待确认设计问题**。
2. 本机 Python 3.11.9（设计写 3.12）：代码不使用 3.12 专属语法；`requirements.txt` 保持 3.11+ 可装。
3. `seed_data.py` 目前用 3 表 fallback DDL；W1 落 `db/schema.sql`（14 表）后需确认 seed 重建仍成功（脚本会自动优先执行 `schema.sql`）。
