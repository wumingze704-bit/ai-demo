# 🧭 TASKS · 实施任务清单（从零开始，按顺序执行）

> **用途**：`stock-agent-demo`（ai-demo）工程的**全量有序任务清单**——从头到尾每一步做什么、看哪份设计文档、产出什么、怎么算完成。
> **与 `PROGRESS.md` 的分工**：`TASKS.md` = 计划清单（`[ ] / [~] / [x]`）；`PROGRESS.md` = 当前状态/上次停点/下一步。开工：**读 PROGRESS 找停点 → 在 TASKS 找下一个未勾选任务 → 读对应设计文档 → 做 → 勾选 TASKS + 更新 PROGRESS**。
> **设计依据**：`design/docs/`（22 篇，SSOT）。按 `design/README.md` §3「按窗口的最小阅读包」取当前窗口的 docs；`design/docs/16-redlines.md` 11 条红线必看。
> **禁止**：跳步、脱离设计文档另起一套；发现设计有问题 → 先写报告 `reports/design-issues.md` 并告知用户，**用户确认后**才可改 `design/docs/`。

## 0. 使用约定（每完成/每开始一个任务）

- 状态图例：`[ ]` 待做 ｜ `[~]` 进行中 ｜ `[x]` 完成 ｜ `[!]` 被阻塞（在 PROGRESS「未决问题」写原因）
- 任务编号：`T<窗口号>-<两位序号>`（如 `T0-01`）；必须**按编号顺序**做（同一窗口内允许少量并行，但不要跨窗口抢跑）
- 每完成一个任务：① 在本文件把 `[ ]` 改 `[x]`；② 更新 `PROGRESS.md`（窗口状态表、上次停点、下一步、验证记录、变更日志）；③ 跑相关测试/验证；④ 回复用户用「收尾 5 项汇报」（见 §0.1）
- 每个窗口结束（Wx 收尾任务）：跑 `pytest` + `python -m app.evals.run_eval --mode mock`，结果写进 `PROGRESS.md`「验证 / 测试记录」

### 0.1 收尾 5 项汇报（每次对话结束都要给，与 Skill 一致）

1. **做了什么**：对应 `TASKS.md` 的任务 ID + 产出文件清单（如 `T0-04` → `backend/.env.example`、`backend/requirements.txt`）
2. **参照了哪些设计文档**：写具体文件与章节（如 `design/docs/15-api-sse-env.md §八`、`16-redlines.md 红线1`）
3. **重点解决了哪些问题**：难点/关键决策/踩坑/发现的偏差（没有就写“无”）；设计问题记 `reports/design-issues.md`
4. **怎么验证的**：命令 + 结果摘要（pytest / run_eval / 手工验证 / 未验证并说明原因）
5. **下一步**：`TASKS.md` 下一个任务 ID（+ 需要用户确认的事项）

---

## W0 · 脚手架与文档（先做这一窗口）

> **阅读包**：`design/README.md`、`00-goals.md`、`01-architecture.md`、`13-data-model.md`、`14-project-layout.md`、`15-api-sse-env.md`、`16-redlines.md`、`18-roadmap.md`

| 状态 | 任务 ID | 任务 | 参考设计文档 | 产出 / 验收（DoD） |
| --- | --- | --- | --- | --- |
| [x] | T0-01 | 开工前检查：读 PROGRESS / TASKS / design README，复述「当前阶段、上次停点、下一个任务」；检查 `reports/design-issues.md` 是否有待确认项 | `design/README.md` §3、`18-roadmap.md` | 口头复述正确；PROGRESS「上次停点」已记录 |
| [x] | T0-02 | 建目录骨架（backend/frontend/deploy，含 `app/{core,db,rag,tools,agents,evals,scripts}`、`tests`、`data/seed`、`deploy/qdrant`）+ 必要 `__init__.py` | `14-project-layout.md`、`01-architecture.md` | 目录与 14 号文档一致；无空跑脚本 |
| [x] | T0-03 | 项目文档骨架：根 `README.md`（介绍/架构图/启动步骤/面试要点摘要/已知不足）、`HANDOVER.md`（交接，指向 PROGRESS+TASKS）、`DESIGN_SPEC.md`（指针：设计见 `design/README.md`，design 本地不入库） | `14-project-layout.md`、`20-interview-guide.md`（摘要） | 3 个文件存在且内容可用；README 写清启动方式（占位亦可） |
| [x] | T0-04 | `.env.example`（全量占位符，含 DeepSeek：`DEEPSEEK_API_KEY` / `DEEPSEEK_API_BASE_URL` / `DEEPSEEK_FLASH_MODEL=deepseek-flash` / `DEEPSEEK_PRO_MODEL=deepseek-pro` 等）+ `backend/requirements.txt`；核对 `.gitignore` 已覆盖 design/、.env、pem 等 | `15-api-sse-env.md` §八、`01-architecture.md` §1.2/§1.4、`16-redlines.md` 红线1 | `.env.example` 与 §八 逐项一致、无真实密钥；依赖可 `pip install -r` |
| [x] | T0-05 | `backend/app/config.py`：`pydantic-settings` 读取 `.env`、必填校验、占位/默认逻辑；**不打印/不落盘密钥** | `15-api-sse-env.md` §八、`12-security.md`、红线1 | 缺必填时明确报错；日志无 key |
| [x] | T0-06 | `backend/app/schemas.py` + `dependencies.py`：Pydantic 请求/响应模型（chat/resume/upload/feedback）+ `GraphState` TypedDict（按 §3.1）；`user_id/trace_id` 上下文依赖 | `03-graph.md` §3.1、`15-api-sse-env.md` §7.1、§4.1 | 模型字段与 §3.1/§7.1 逐字对齐；`import app.schemas` 通过 |
| [x] | T0-07 | `backend/app/scripts/seed_data.py`：生成 2 家公司 × 2 期财报（`seed.sqlite` 的 `financial_metrics` 等 + `data/seed/` 样例 xlsx/pdf）+ 8–10 个 mock 指标 + `data/sentiment_mock.json`（正常/高风险两场景） | `13-data-model.md` §5.1、`17-eval.md` §10.1、`01-architecture.md` §1.2 | 运行后产出 `backend/data/seed.sqlite`、`data/seed/*`、`data/sentiment_mock.json`；可重复执行不报错 |
| [x] | T0-08 | **W0 收尾**：更新 PROGRESS（W0 状态 ✅、停点/下一步）、TASKS 勾选、变更日志；确认 `pytest`（空跑）可启动 | `18-roadmap.md` §11.2、`17-eval.md` | W0 任务全 `[x]`；PROGRESS 记录完整 |

---

## W1 · 数据与检索底座

> **阅读包**：`01-architecture.md`、`06-rag.md`、`13-data-model.md`、`15-api-sse-env.md`、`16-redlines.md`、`17-eval.md`

| 状态 | 任务 ID | 任务 | 参考设计文档 | 产出 / 验收（DoD） |
| --- | --- | --- | --- | --- |
| [x] | T1-01 | `db/schema.sql` + `db/sqlite_db.py`：14 张表建表、`mode=ro` 只读连接（写入用独立连接）、预编译参数化查询（`query_financial_db`）、联合索引 `(stock_code, report_period)`；测试断言 `EXPLAIN QUERY PLAN` 走索引 | `13-data-model.md` §5.1、`16-redlines.md` 红线2、`11-resilience-idempotency.md` §4.9 | 建表成功；只读连接拒绝写；非法股票代码被正则拒绝；索引生效 |
| [x] | T1-02 | `deploy/docker-compose.qdrant.yml`（占位符、`mem_limit: 1536m`、`QDRANT__SERVICE__API_KEY=${QDRANT_API_KEY}`、volume）+ `deploy/qdrant/production.yaml`（标量量化 int8） | `01-architecture.md` §1.3、`15-api-sse-env.md` §八 | 文件无真实 IP/密钥；`docker compose config` 语法可通过 |
| [x] | T1-03 | `db/vector_store.py`：Qdrant local/remote 切换（`QDRANT_MODE`）、`timeout=5s`、两集合（`financial_docs` / `user_memory`）创建与 payload/索引定义、不可达抛降级信号 | `13-data-model.md` §5.2、`01-architecture.md` §1.3、`11-resilience-idempotency.md` §4.9 | local 模式可建集合/写入/检索；remote 失败时给降级标记 |
| [x] | T1-04 | `rag/parser.py`：`.xlsx`（openpyxl）/`.pdf`（pdfplumber）解析；合并单元格/多级表头 → `<financial_table>` XML；去页眉页脚/页码/空白/公章噪声 | `06-rag.md` 离线步骤 1–2、`16-redlines.md` 红线3 | 对 `data/seed` 样例产出含 XML 表格的文本；无页码等噪声 |
| [x] | T1-05 | `rag/chunker.py`：语义切分（章节→段落→表格边界；表格整体一个 chunk；400–800 字浮动；overlap 80–120；语义完整性校验+合并 ≤2 次） | `06-rag.md` 离线步骤 3、`17-eval.md` | 单测 `test_chunker.py` 通过：不截断表格、无半句孤立 chunk |
| [x] | T1-06 | `rag/bm25_index.py` + `rag/ingest.py` + `scripts/ingest_docs.py`：内容指纹/`doc_id`/`version` 去重、写 Qdrant+`rag_documents`、`ingest_tasks` 幂等；一键入库示例文档 | `06-rag.md` 离线 4–7、`13-data-model.md` §5.1/§5.2、`11-resilience-idempotency.md` §4.10 | `scripts/ingest_docs.py` 跑通；重复入库 `skipped_duplicate`；版本管理 `active=false` 生效 |
| [x] | T1-07 | `rag/rerank.py`（API + 本地启发式 fallback）+ `rag/retriever.py`：query 改写、向量+BM25 多路召回、RRF(k=60)、去重、Rerank Top 3–5（score≥0.35）、无依据兜底（`rag_hit=false`）、citation 封装 | `06-rag.md` 在线 1–8、`17-eval.md` | 单测 `test_retriever.py`：给定 query 能召回期望片段并带 citation；低分时返回空并 `rag_hit=false` |
| [x] | T1-08 | **W1 收尾**：跑 ingest + pytest；更新 PROGRESS/TASKS | `18-roadmap.md` §11.2、`17-eval.md` | W1 任务全 `[x]`；PROGRESS 有验证记录 |

---

## W2 · 核心基础设施

> **阅读包**：`01-architecture.md`、`07-tools.md`、`09-streaming-compliance.md`、`10-observability.md`、`11-resilience-idempotency.md`、`12-security.md`、`15-api-sse-env.md`、`16-redlines.md`

| 状态 | 任务 ID | 任务 | 参考设计文档 | 产出 / 验收（DoD） |
| --- | --- | --- | --- | --- |
| [x] | T2-01 | `core/llm_router.py`：DeepSeek 官方 API 两个模型（`deepseek-flash` / `deepseek-pro`；**不用 OpenAI 兼容接口/百炼**）；按 §1.4 节点路由；timeout/重试≤2/降级（pro→flash）/token 计量/记录 trace | `01-architecture.md` §1.4、`15-api-sse-env.md` §八、`16-redlines.md` 红线1/10 | 路由与 §1.4 一致；模型名来自 `.env`；失败自动降级并记录 |
| [x] | T2-02 | `core/tracing.py`：`trace_id` 生成/透传（读 `X-Trace-Id` 或 uuid）、`node_wrapper`、上下文、写 `trace_events` | `10-observability.md`、`15-api-sse-env.md` §7.2、`16-redlines.md` 红线8 | 记录含 node/status/model/latency_ms/tokens/prefix_hash；可按 trace 回放 |
| [x] | T2-03 | `core/cache.py` + `core/rate_limit.py`：结果缓存（TTL 5min）、指标缓存（10min）、令牌桶限流（每用户 20/min、全局 120/min；Redis 有则用、无则内存） | `11-resilience-idempotency.md` §4.9、`15-api-sse-env.md` §八 | 超限返回 429；缓存命中可被 trace 标记 `source=缓存` |
| [x] | T2-04 | `tools/registry.py` + `tools/builtin.py`（5 工具：`query_financial_db`、`search_financial_docs`、`fetch_market_sentiment`、`calculate_metric`、`ask_clarify`）+ `core/tool_executor.py`（白名单、schema 校验重试≤1、单轮≤5、timeout 10s、缓存/幂等、写 `tool_calls`） | `07-tools.md`、`16-redlines.md` 红线5、`13-data-model.md` §5.1 | 单测 `test_tool_executor.py`：越权拒绝/参数错重试/超时/预算熔断/落库记录 |
| [x] | T2-05 | `core/guardrails.py`：Input Guardrail（注入/越权/长度）+ 输出合规词表（承诺收益/保本/荐股等）+ 免责声明读取 | `09-streaming-compliance.md`、`12-security.md`、`16-redlines.md` 红线7/9 | 注入样例被拦截；合规词触发改写；免责声明必带 |
| [x] | T2-06 | `core/stream_guard.py`：缓冲攒批（`BUFFER_CHARS=12`，10–20 字）、首字延迟、逐字符滑动窗口敏感词、命中取消流并输出 `guardrail_blocked(retract=true)` | `09-streaming-compliance.md`、`15-api-sse-env.md` §7.2、`16-redlines.md` 红线7 | 单测：正常分批输出；敏感词命中停止并 `retract` |
| [x] | T2-07 | `core/idempotency.py`：`request_id` 幂等表、`approvals`（`action_id` 乐观锁）、`ingest` 幂等辅助 | `11-resilience-idempotency.md` §4.10、`13-data-model.md` §5.1 | 单测 `test_idempotency.py`：重复 resume 不重复推进；重复 chat 重放/409 |
| [x] | T2-08 | **W2 收尾**：跑 `pytest`；更新 PROGRESS/TASKS | `18-roadmap.md` §11.2 | W2 任务全 `[x]`；PROGRESS 有验证记录 |

---

## W3 · Agent 编排与接口（跑通 mock 端到端）

> **阅读包**：`02-flow.md`、`03-graph.md`、`04-intent-routing.md`、`05-memory-context.md`、`08-harness.md`、`09-streaming-compliance.md`、`15-api-sse-env.md`、`16-redlines.md`

| 状态 | 任务 ID | 任务 | 参考设计文档 | 产出 / 验收（DoD） |
| --- | --- | --- | --- | --- |
| [ ] | T3-01 | `agents/prompts.py` + `prompts/`（`rules.json` 关键词词库、`blacklist.json` 合规词表、`disclaimer.txt`、各节点版本化 system prompt；`prefix_hash` 计算） | `04-intent-routing.md`、`05-memory-context.md` §4.3、`09-streaming-compliance.md`、`16-redlines.md` 红线11 | prompt 静态前缀带版本/prefix_hash；无本轮变量混入前缀 |
| [ ] | T3-02 | `agents/intents.py`：9 intent 枚举 + 4 层识别（规则词库→query 改写→`deepseek-flash` JSON 分类→置信度≥0.75/槽位校验→clarify）；intent 的 allowed_tools 映射 | `04-intent-routing.md`、`07-tools.md` | 单测 `test_intents.py`：g01=g08、g10、g11 等样例意图/澄清正确 |
| [ ] | T3-03 | `agents/memory.py`：短期 5 轮 + 摘要压缩（`deepseek-flash`）+ 长期 profile / 稳定事实写入判断（时效性+可靠性）+ `user_memory` 去重（>0.92）与按需 recalled Top3 | `05-memory-context.md` §4.2、`13-data-model.md` §5.1/§5.2 | 单测/手工：5 轮滚动压缩、长期写入有去重、按 user_id 隔离 |
| [ ] | T3-04 | `agents/harness.py`：L1–L5 校验（Schema / 引用覆盖 / 数值一致性 / Reflection / 合规）+ `evidence_check` + 重写≤1 次 + `safe_answer` 模板 | `08-harness.md`、`16-redlines.md` 红线4/6 | 单测：无引用/数字不在证据 → 被拦截或重写；合规词被改写 |
| [ ] | T3-05 | `agents/nodes.py`：`guardrail_input`、`load_memory`、`router`、`clarify`、`fast_lookup`、`supervisor`、`financial_agent`、`sentiment_agent`、`evidence_check`、`risk_check`、`chief_analyst`、`reflection_node`、`harness_post`、`safe_answer`、`reject_fast`/`compliance_answer` | `03-graph.md` §3.2、`02-flow.md` | 每个节点有 trace 埋点；与 §3.2 节点/出口一致 |
| [ ] | T3-06 | `agents/graph.py`：LangGraph 状态机（条件边、并行边、`interrupt()` + `AsyncSqliteSaver`、重试计数防死循环） | `03-graph.md` §3.1/§3.2、`13-data-model.md` §5.1 | 图可 compile；`make` 可跑到 interrupt；resume 可继续 |
| [ ] | T3-07 | `main.py`：FastAPI + 中间件（traceId 透传/限流/幂等 request_id）；接口：`/healthz`、`/api/chat`(SSE)、`/api/chat/resume`、`/api/upload`、`/api/trace/{trace_id}`、`/api/feedback`、`/api/metrics/summary`、`/api/threads`、`/api/threads/{id}/messages`（分页）；**只用 FastAPI，无 Java BFF** | `15-api-sse-env.md` §7.1/§7.2、`11-resilience-idempotency.md` §4.10 | 接口与 §7.1 逐项一致；SSE 事件与 §7.2 一致（state/trace/citation/interrupt/guardrail_blocked/token/done/error） |
| [ ] | T3-08 | 端到端 mock 跑通：`metric_lookup`（cache/SQLite 直出）、`comprehensive_analysis`（并行+Chief+Harness）、高风险样例触发 `interrupt` 并 `resume`、注入样例被拒 | `02-flow.md`、`15-api-sse-env.md` §7.2、`17-eval.md` | 4 条路径手工可复现；trace 完整；响应含免责声明 |
| [ ] | T3-09 | **W3 收尾**：更新 PROGRESS（W3 ✅）/TASKS；记录 e2e 结果 | `18-roadmap.md` §11.2 | W3 任务全 `[x]` |

---

## W4 · 评测与测试（对照 `17-eval.md`）

> **阅读包**：`17-eval.md`、`02-flow.md`、`06-rag.md`、`15-api-sse-env.md`

| 状态 | 任务 ID | 任务 | 参考设计文档 | 产出 / 验收（DoD） |
| --- | --- | --- | --- | --- |
| [ ] | T4-01 | `evals/golden_questions.jsonl`：12 条种子（g01–g12），字段按 §10.1（含 advice 合规、注入、非法代码、高风险 interrupt 等） | `17-eval.md` §10.1 | JSONL 合法；12 条齐全、断言字段完整 |
| [ ] | T4-02 | `evals/metrics.md`：指标定义与阈值（intent_accuracy≥90%、required_tool_rate=100%、rag_hit≥85%、citation_coverage=100%、numeric_mismatch=0 等） | `17-eval.md` §10.2 | 与 §10.2 数字一致 |
| [ ] | T4-03 | `evals/run_eval.py`：`--mode mock|live`；跑 golden → 写 `eval_results` → 控制台表格 → 回归非 0 退出码 | `17-eval.md` §10.3、`15-api-sse-env.md` | mock 模式全通过；live 可跑（有 key 时）；exit code 正确 |
| [ ] | T4-04 | `scripts/badcase_report.py`：按原因归类 badcase（意图/路由/检索/证据/工具参数/格式/合规）→ 输出 Top 清单 | `17-eval.md` §10.4 | 基于 feedback/trace 可生成报告 |
| [ ] | T4-05 | 单测补齐（`tests/test_intents.py`、`test_chunker.py`、`test_retriever.py`、`test_guardrails.py`、`test_tool_executor.py`、`test_idempotency.py`、`test_eval_smoke.py`）→ `pytest` 全绿 | `18-roadmap.md` §11.2、`17-eval.md` §10.3 | `pytest -q` 全通过（或标注 skip 原因） |
| [ ] | T4-06 | 首份评测报告写进 `README.md` / `HANDOVER.md` / `PROGRESS.md`；**W4 收尾** | `17-eval.md`、`20-interview-guide.md` §13.2-8 | 指标数字可复现；PROGRESS 有验证记录 |

---

## W5 · 前端工作台（React 19 + TS + Tailwind）

> **阅读包**：`15-api-sse-env.md`（§7.2 SSE 事件）、`09-streaming-compliance.md`、`10-observability.md`

| 状态 | 任务 ID | 任务 | 参考设计文档 | 产出 / 验收（DoD） |
| --- | --- | --- | --- | --- |
| [ ] | T5-01 | 初始化 `frontend/`（React 19 + TS + Tailwind），代理 `/api` 到 FastAPI | `14-project-layout.md` | `npm run dev` 可启动；能请求 `/healthz` |
| [ ] | T5-02 | 三栏布局：左（资产与偏好配置）/ 中（流式报告 + 引用弹窗）/ 右（Agent 状态、trace、Token 看板） | `01-architecture.md` §1.2（前端）、`15-api-sse-env.md` §7.2 | 三栏可切换/滚动正常 |
| [ ] | T5-03 | SSE 消费：`state` / `trace` / `token` / `citation` / `interrupt` / `guardrail_blocked` / `done` / `error` 全事件处理 | `15-api-sse-env.md` §7.2 | 每种事件有对应 UI 反映；断线提示 |
| [ ] | T5-04 | 引用展示：`citation` 弹窗（source/page/section/snippet/score）与正文 `[citation:n]` 对应高亮 | `15-api-sse-env.md` §7.2、`08-harness.md` | 点正文引用号能弹出对应片段 |
| [ ] | T5-05 | `interrupt` 确认弹窗：展示 `reason/risk_type`，点击 approve/reject 调 `/api/chat/resume`（带 `action_id` + `idempotency_key`） | `15-api-sse-env.md` §7.1/§7.2、`11-resilience-idempotency.md` §4.10 | 能挂起→确认→继续；重复点击不重复提交 |
| [ ] | T5-06 | 右栏 trace/Token 看板：节点状态、model、latency、tokens、`source`（缓存/SQLite/RAG/Mock/降级）；`guardrail_blocked` 时撤回展示 | `10-observability.md`、`15-api-sse-env.md` §7.2、`09-streaming-compliance.md` | 看板与 SSE trace 实时一致；blocked 有 retract 行为 |
| [ ] | T5-07 | 反馈按钮（👍/👎 → `/api/feedback`）+ 历史会话列表分页（`GET /api/threads/{id}/messages`） | `15-api-sse-env.md` §7.1、`17-eval.md` §10.4 | 反馈落库；历史分页加载正常 |
| [ ] | T5-08 | **W5 收尾**：联调（mock 模式）、更新 PROGRESS/TASKS | `18-roadmap.md` §11.2 | W5 任务全 `[x]` |

---

## W6 · 可选加分项（按需，不阻塞主线）

> **阅读包**：`19-extensions.md`、`01-architecture.md`、`15-api-sse-env.md`

| 状态 | 任务 ID | 任务 | 参考设计文档 | 产出 / 验收（DoD） |
| --- | --- | --- | --- | --- |
| [ ] | T6-01 | Tool Search / 工具注册中心：`tool_registry` 向量集合 + 静态 `search_tools` 工具（不改 system prompt、不影响缓存） | `19-extensions.md` §十二-1、`07-tools.md` | 工具数模拟 >20 时可检索 TopK schema |
| [ ] | T6-02 | LoRA 微调小实验（可选，重成本）：LLaMA-Factory（rank/alpha/target、lr、batch size）→ Adapter 目录；HuggingFace PEFT `load_adapter` 加载；记录“何时不微调”取舍 | `19-extensions.md` §十二-2 | 产出实验记录 + 面试话术（不做也要能讲清） |
| [ ] | T6-03 | 单 Agent vs 多 Agent 对比实验（12 条 golden：耗时/Token/事实一致率） | `19-extensions.md` §十二-3、`17-eval.md` | 有对比数据表 |
| [ ] | T6-04 | 压测脚本 `scripts/load_test.py`（并发、p95、限流验证、降级路径） | `19-extensions.md` §十二-4 | 产出压测报告进 README |
| [ ] | T6-05 | MCP Server 化（可选）：`query_financial_db` / `search_financial_docs` 暴露为 MCP 工具 | `19-extensions.md` §十二-5 | MCP 可被发现/调用；说明与 function calling 差异 |
| [ ] | T6-06 | Docker Compose 一键起：backend + frontend + qdrant(local) | `19-extensions.md` §十二-6 | `docker compose up` 可跑 |
| [ ] | T6-07 | 可观测扩展：OpenTelemetry（LangGraph 回调→span）或 Prometheus 指标 | `19-extensions.md` §十二-7 | 指标/链路可导出 |
| [ ] | T6-08 | **W6 收尾**：更新 PROGRESS/TASKS；补 README「已知不足 / 后续计划」 | `18-roadmap.md` §11.2 | W6 任务按需 `[x]` |

---

## 附：全局执行顺序（速查）

```
T0-01 → T0-02 → T0-03 → T0-04 → T0-05 → T0-06 → T0-07 → T0-08（W0 完成）
   → T1-01 → … → T1-08（W1 完成）
   → T2-01 → … → T2-08（W2 完成）
   → T3-01 → … → T3-09（W3 完成，mock e2e 跑通）
   → T4-01 → … → T4-06（W4 完成，pytest+eval 报告）
   → T5-01 → … → T5-08（W5 完成，前端可演示）
   → T6-01 → … → T6-08（W6 可选）
```

**当前总体进度**：见 `PROGRESS.md` 的「窗口状态表 / 上次停点 / 下一步」（本文件只维护 `[ ]/[x]` 勾选）。
**所有任务禁止顺序**：未完成 W 的收尾任务（跑 `pytest` + `run_eval --mode mock` 并更新 PROGRESS）不得进入下一窗口。

