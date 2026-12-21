# §十一 ｜ 分步实施计划与跨窗口交接

> **原章节**：§十一 ｜ **实现窗口**：W0–W6 ｜ **对应代码**：`HANDOVER.md`
> **依赖**：14-project-layout.md、16-redlines.md ｜ **被依赖**：— ｜ **对应面试考点**：—
> **返回**：[文档地图](../README.md)

---

## 十一、 分步实施计划与跨窗口交接（防幻觉流程）

### 11.1 跨窗口交接规则

每个独立窗口完成模块后，**必须更新根目录 `HANDOVER.md`**：已创建/修改的文件清单、核心类/函数签名、已完成/未完成 TODO、已跑过的测试与评测结果、已知问题。新窗口先读 `DESIGN_SPEC.md` + `HANDOVER.md` 再动手。**禁止**在未读文档的情况下擅自更改接口/目录/事件契约。

### 11.2 分窗口计划（W0–W6）

* **窗口 0（脚手架与文档）**：`README.md`（含架构图/启动/面试要点）、`HANDOVER.md`、`.gitignore`、目录骨架、`requirements.txt`、`.env.example`、`config.py`、`schemas.py`、`data/seed` 示例数据生成脚本 `scripts/seed_data.py`（2 家公司 × 2 期财报 + 8–10 个 mock 数据）。
* **窗口 1（数据与检索底座）**：`db/schema.sql`、`db/sqlite_db.py`（只读连接 + 预编译 + 索引 + seed 数据）、`deploy/docker-compose.qdrant.yml`（占位符）、`db/vector_store.py`（local/remote 切换、超时降级）、`rag/parser.py`、`rag/chunker.py`、`rag/ingest.py`、`rag/bm25_index.py`、`rag/rerank.py`、`rag/retriever.py`；产出 `scripts/ingest_docs.py` 可一键入库示例文档。
* **窗口 2（核心基础设施）**：`core/llm_router.py`（按节点路由/超时/重试/fallback/计量）、`core/tool_executor.py`、`tools/registry.py`、`tools/builtin.py`、`core/guardrails.py`、`core/stream_guard.py`、`core/rate_limit.py`、`core/cache.py`、`core/tracing.py`、`core/idempotency.py`；配 `tests/` 对应单测。
* **窗口 3（Agent 编排与接口）**：`agents/prompts.py`（版本化 system prompt + rules/blacklist/disclaimer）、`agents/intents.py`、`agents/memory.py`、`agents/harness.py`、`agents/nodes.py`（guardrail、router、clarify、financial、sentiment、evidence_check、risk_check、chief、reflection）、`agents/graph.py`（LangGraph 状态机 + 并行 + interrupt + checkpointer）、`main.py`（chat SSE / resume / upload / trace / feedback / metrics / healthz）；端到端跑通 mock 模式。
* **窗口 4（评测与测试）**：`evals/golden_questions.jsonl`、`evals/run_eval.py`（mock/live 两模式）、`evals/metrics.md`、`scripts/badcase_report.py`；`pytest` 全绿；产出首份评测报告写进 README/HANDOVER。
* **窗口 5（前端工作台）**：React 19 + TS + Tailwind：三栏、SSE 消费（state/trace/token/citation/interrupt/guardrail_blocked/done）、引用弹窗、interrupt 确认弹窗（调 resume）、trace/Token 看板、反馈按钮、历史会话分页。
* **窗口 6（可选加分项）**：见 §十二（Tool Search / LoRA 实验 / 压测脚本 / MCP / Docker Compose 一键起）。

> 每个窗口结束后跑：`pytest` + `run_eval --mode mock`，把结果贴进 `HANDOVER.md`。

---
