# §六 ｜ 工程目录结构规范

> **原章节**：§六 ｜ **实现窗口**：W0 ｜ **对应代码**：目录骨架
> **依赖**：— ｜ **被依赖**：全部 ｜ **对应面试考点**：10
> **返回**：[文档地图](../README.md)

---

## 六、 工程目录结构规范

* `stock-agent-demo/`
  * `README.md`：项目介绍、架构图、启动步骤、**面试讲解要点/取舍/指标**（§十三 摘要）、已知不足
  * `DESIGN_SPEC.md`：本设计规格书
  * `HANDOVER.md`：跨窗口 AI 编程自动交接文档
  * `.gitignore`（已建在仓库根）：忽略 `design/`（设计文档不入库）、本地配置与凭据（`.env`、`.env.*` 但保留 `.env.example`、`*.pem`、`*.key`、`*.local.*` 等）、本地数据（`backend/data/*.sqlite`、`backend/data/qdrant/`）、运行产物（`__pycache__`、`.pytest_cache`、`node_modules`、`dist`）
  * `deploy/`
    * `docker-compose.qdrant.yml`（占位符化：`${QDRANT_API_KEY}`、`${QDRANT_DATA_DIR}`）
    * `qdrant/production.yaml`（标量量化 int8 配置示例）
  * `backend/`
    * `.env.example`（仅占位符，不含真实值）
    * `requirements.txt`
    * `data/`：`seed/`（示例 xlsx/pdf）、`seed.sqlite`、`sentiment_mock.json`、`qdrant/`（local 模式）
    * `app/`
      * `main.py`（FastAPI + SSE + 路由）
      * `config.py`、`schemas.py`、`dependencies.py`（user_id/trace_id 上下文）
      * `core/`：`llm_router.py`、`tool_executor.py`、`guardrails.py`、`stream_guard.py`、`rate_limit.py`、`cache.py`、`tracing.py`、`idempotency.py`
      * `db/`：`sqlite_db.py`、`vector_store.py`、`schema.sql`、`migrations.py`
      * `rag/`：`parser.py`、`chunker.py`、`ingest.py`、`retriever.py`、`rerank.py`、`bm25_index.py`
      * `tools/`：`registry.py`、`builtin.py`
      * `agents/`：`intents.py`、`prompts.py`（含 `rules.json`/`blacklist.json`/`disclaimer.txt` 或放 `prompts/` 目录）、`memory.py`、`harness.py`、`nodes.py`、`graph.py`
      * `evals/`：`run_eval.py`、`golden_questions.jsonl`、`metrics.md`
      * `scripts/`：`seed_data.py`、`ingest_docs.py`、`badcase_report.py`
    * `tests/`：`test_intents.py`、`test_chunker.py`、`test_retriever.py`、`test_guardrails.py`、`test_tool_executor.py`、`test_idempotency.py`、`test_eval_smoke.py`
  * `frontend/`：React 19 + TS + Tailwind 三栏工作台（配置 | 报告+引用弹窗 | trace/Token 看板 + 反馈按钮）

---
