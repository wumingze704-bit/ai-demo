# §五 ｜ 数据与存储设计（SQLite / Qdrant）

> **原章节**：§五 ｜ **实现窗口**：W0 / W1 ｜ **对应代码**：`db/schema.sql`、`db/sqlite_db.py`、`db/vector_store.py`
> **依赖**：16-redlines.md ｜ **被依赖**：04~12 全部模块文档 ｜ **对应面试考点**：8、10
> **返回**：[文档地图](../README.md)

---

## 五、 数据与存储设计

### 5.1 SQLite 表（`backend/app/db/sqlite_db.py` 初始化；`seed.sqlite`）

| 表 | 关键字段 | 用途 |
| --- | --- | --- |
| `financial_metrics` | id, stock_code, stock_name, report_period, metric_key, metric_name, value, unit, source_doc_id | 结构化指标（联合索引 `(stock_code, report_period)`） |
| `documents` | doc_id, file_name, stock_code, report_period, version, content_hash, status(active/inactive), created_at | 文档版本管理 |
| `rag_documents` | id, doc_id, chunk_id, chunk_text, section, page, content_hash, active | BM25 语料 + 审计（与 Qdrant payload 对齐） |
| `conversations` | thread_id PK, user_id, title, created_at, updated_at | 会话 |
| `messages` | id, thread_id, user_id, role, content, tokens, compressed, created_at | 短期记忆原文 |
| `memory_summary` | id, thread_id, user_id, summary_json, covered_until_msg_id, created_at | 短期记忆摘要 |
| `memory_profile` | user_id PK, profile_json, updated_at | 长期画像（结构化） |
| `trace_events` | id, trace_id, thread_id, node, event, model, latency_ms, prompt_tokens, completion_tokens, retry, error, created_at | 全链路埋点 |
| `tool_calls` | id, trace_id, tool, args_hash, status, latency_ms, error, created_at | 工具调用记录 |
| `approvals` | action_id PK, trace_id, thread_id, status, payload, created_at, decided_at | HITL 审批状态（幂等） |
| `idempotency` | request_id PK, user_id, thread_id, status, trace_id, created_at, expires_at | chat 请求幂等 |
| `ingest_tasks` | task_id PK, file_name, doc_id, version, chunks, status, created_at | 入库任务幂等/审计 |
| `feedback` | id, trace_id, user_id, rating, comment, created_at | 用户反馈（badcase 来源） |
| `eval_results` | id, run_id, case_id, intent_ok, tools_ok, rag_hit, citation_ok, numeric_ok, latency_ms, tokens, created_at | 评测结果 |

### 5.2 Qdrant 集合（`db/vector_store.py`）

- `financial_docs`：向量维度 `EMBEDDING_DIM`（如 BGE-M3=1024）；payload = `{doc_id, chunk_id, stock_code, report_period, section, page, source_file, version, content_hash, active, text(≤先截断 1000 字)}`；索引 `stock_code`/`report_period`/`active` 的 keyword 索引（用于 filter 加速）。
- `user_memory`：payload = `{user_id, kind(profile|fact|summary), text, thread_id, created_at}`；检索必带 `user_id` filter。
- 重排序/过滤：必须先 filter（stock_code、active、user_id）再 ANN。
- 可选 `tool_registry`（Tool Search 扩展时使用）：payload = `{tool_name, description, scenario, schema_json}`。

---
