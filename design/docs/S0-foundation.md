# S0 · 目标、架构与工程底座

> 状态：✅ 完成（T0-01…T0-08）；T0-09 待做 ｜ 对应代码：`config.py`、`schemas.py`、`dependencies.py`、`scripts/seed_data.py`、目录骨架
> 契约：`contracts.md`（全篇）
> 必学目录：「S0 · LLM 基础与工程底座」 ｜ 任务：`TASKS.md` → S0

---

## 1. 这个阶段要证明什么

你能搭一个"可配置、可测试、密钥不落盘"的 Python AI 服务底座，并讲清技术选型的理由。

面试叙事（一句话）：**用 Java 全栈的工程化功底（分层、幂等、限流、降级、可观测）落地一个 Python Agent 项目（LangGraph 状态机 + 工具调用 + Hybrid RAG + Harness 校验 + 人机协同）。**

## 2. 开工前先看

| 题                                                                                                                                                       | 看什么                                   |
| -------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------- |
| [05 Q1](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/05-ai-agent-basics/README.md#q1-什么是-ai-agent核心组件是什么)                  | Agent 的组件，对照 §1.1 架构图逐个找位置 |
| [01 §12](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/01-basic-concepts/README.md#12-如何给-llm-选型质量速度成本怎么权衡方法论)      | 模型选型方法，用来讲 flash / pro 路由    |
| [24 Q11](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/24-python-engineering/README.md#q11-ai-服务的配置密钥和结构化日志应该怎么设计) | 配置、密钥、结构化日志，对照 `config.py` |

## 3. 设计

### §0.1 面试官常问 → 本项目的抓手

| 面试官常问                   | 抓手                                                                                | 阶段   |
| ---------------------------- | ----------------------------------------------------------------------------------- | ------ |
| 为什么多 Agent？             | 财报 / 舆情职责不同、可并行；单 Agent 上下文互相干扰；有对比实验数据                | S5、S7 |
| Workflow 和 Agent 的区别？   | 财报 Agent 是 ReAct 循环（模型选工具），舆情 Agent 是固定流程                       | S5     |
| 意图识别怎么做？             | 规则 → 改写 → LLM 分类 → 置信度校验 + 澄清                                          | S4     |
| 记忆怎么设计？               | 短期 5 轮 + 摘要；长期画像按"时效性 + 可靠性"写入                                   | S4     |
| 上下文怎么命中缓存？         | system prompt + 工具 Schema 为版本化静态前缀，只追加；用命中 token 数证明           | S2、S4 |
| 数据从哪来、接口挂了怎么办？ | 外部源适配层 + 离线同步 + 出站限流熔断 + 回退最近一次同步数据                       | S1     |
| RAG 怎么保证准确？           | 真实年报章节截取、语义切分、混合召回 + RRF + Rerank、引用约束、无召回兜底、消融数据 | S1     |
| 幻觉怎么控？                 | Harness 五层校验，关键数字不让模型算，先校验后流式                                  | S6     |
| 流式输出怎么合规？           | 缓冲攒批 + 滑动窗口敏感词 + 撤回                                                    | S2、S6 |
| Prompt 注入怎么防？          | 直接注入：输入护栏；间接注入：入库扫描 + 证据包裹 + 工具白名单 + 输出合规           | S1、S6 |
| 怎么评估？                   | golden 集、轨迹指标、LLM-as-Judge、回归门禁                                         | S7     |
| 高并发怎么扛？               | 限流、缓存、模型降级、超时重试、并行、降级矩阵                                      | S2     |
| MCP 了解吗？                 | 工具通过 MCP Server 暴露，复用同一套执行器护栏                                      | S8     |
| Java 背景有什么用？          | 分层、幂等、限流、降级、可观测、接口契约迁移到 FastAPI 单后端                       | 全部   |

### §1.1 架构分层

```
React 前端 ──HTTP/SSE──▶ FastAPI（trace_id、模拟鉴权、限流、幂等 request_id、SSE）
                              │
                              ▼
                 LangGraph 状态机（AsyncSqliteSaver checkpointer）
  guardrail_input ─(拦截)→ blocked ────────────────────────────────────────────────┐
        └→ load_memory → router ─┬─ fast_lookup → answer（流式，数字走占位符）─────┤
                                 ├─ clarify / fixed_reply（固定话术）──────────────┤
                                 └─ supervisor ─┬─ financial_agent（ReAct 循环）      │
                                                ├─ sentiment_agent（固定流程）        │
                                                └─ Send 扇出（compare，≤ 3 只）       │
                            evidence_check → risk_check（HITL）→ chief                │
                            → harness（L1–L5，重写 ≤1）─┬→ stream_out ───────────────┤
                                                        └→ safe_answer ──────────────┤
                                                                                     ▼
                                           finalize（所有出口都经过：落库 / 幂等 / 记忆）
  输出统一经 stream_guard → SSE；含金融信息的正文由输出节点追加免责声明
  工具层：SafeToolExecutor（白名单 / Schema / 预算 / 超时 / 缓存 / 留痕），同时经 MCP Server 暴露
  数据层：SQLite（只读连接，财报由同步脚本写入）· Qdrant + BM25（真实定期报告）· Redis（可选）
  外部数据源（market_data/ 适配层，限流 + 熔断）：AKShare（财务 / 新闻 / 行情）· 巨潮资讯（定期报告 PDF）· Tushare（可选）
      财报：离线同步到 SQLite ── 请求路径不直连外部接口
      新闻 / 行情：请求时拉取 + 短缓存，失败回退最近一次同步的数据
  模型层：DeepSeek 官方 API：deepseek-flash（V4.1 Flash，快）/ deepseek-v4-pro（V4 Pro，推理），function calling + 流式 + JSON 输出
```

完整流程与节点见 `S3-vertical-slice.md §二、§三`。

### §1.2 技术选型（含理由）

| 模块        | 选型                                                                                                                                           | 理由 / 替代方案                                                                               |
| ----------- | ---------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------- |
| 语言/框架   | Python 3.11+ + **FastAPI**（唯一后端接入层，不做 Java BFF）+ async + SSE                                                                       | 多数 Agent 项目用 Python；FastAPI 原生异步，SSE 用 `StreamingResponse`                        |
| 校验        | Pydantic 2                                                                                                                                     | 请求/响应 + 所有 LLM 结构化输出必须过 Schema                                                  |
| Agent 编排  | LangGraph（StateGraph + 条件边 + 并行 + `Send` + Checkpointer + `interrupt()`）                                                                | 状态、循环、恢复、人工卡点开箱即用；简单问答不需要 LangGraph（可答辩）                        |
| 状态持久化  | SQLite（`aiosqlite`）+ `AsyncSqliteSaver`                                                                                                      | 单机零依赖；生产换 MySQL / PG                                                                 |
| 结构化数据  | SQLite（联合索引、`mode=ro` 只读连接）                                                                                                         | 生产换 MySQL / 数仓 + 只读账号                                                                |
| 外部数据    | AKShare（免费、无需 Key，覆盖财务 / 新闻 / 行情）+ 巨潮资讯（官方信息披露平台，定期报告 PDF）；Tushare Pro 可选（需 token 和积分，数据更规整） | 免费接口会改版和限流，所以加适配层、同步落库、出站限流与熔断（`S1-rag.md §3.1–3.3`、红线 13） |
| 向量库      | Qdrant（local / remote 切换）+ int8 标量量化                                                                                                   | 轻量（< 1.5G 内存），回避 Milvus 重型部署                                                     |
| 关键词检索  | `rank_bm25`（从 SQLite 文档表重建）                                                                                                            | 混合召回；ES 作为生产替代                                                                     |
| 向量 / 重排 | 云端 Embedding / Rerank API 优先，本地兜底                                                                                                     | 不在本地装 torch                                                                              |
| 模型        | **DeepSeek 官方 API**：`deepseek-flash` / `deepseek-v4-pro`，失败回退 flash；不使用第三方兼容平台                                              | 路由表见 `S2-infra.md §1.4`                                                                   |
| 缓存 / 限流 | 内存 + 可选 Redis                                                                                                                              | 单机降级为内存                                                                                |
| 工具协议    | MCP Server（官方 Python SDK）                                                                                                                  | 见 `S8`                                                                                       |
| 前端        | React 19 + TS + Tailwind 三栏                                                                                                                  | 展示可观测性                                                                                  |
| 部署        | Docker Compose（backend + qdrant + frontend）                                                                                                  | 见 `S8`                                                                                       |

### §六 工程目录结构

```
ai-demo/
├── README.md / HANDOVER.md / DESIGN_SPEC.md / TASKS.md / PROGRESS.md
├── design/            README.md（文档地图）+ docs/（S0–S9 阶段文档 + contracts.md 契约）
├── deploy/            docker-compose.qdrant.yml、docker-compose.yml（S8）、qdrant/production.yaml
├── backend/
│   ├── .env.example、requirements.txt、pytest.ini、Dockerfile（S8）
│   ├── data/          app.sqlite（业务库）、checkpoints.sqlite（LangGraph 状态）、filings/（下载的 PDF）、snapshots/<日期>/（app.sqlite + qdrant/）、qdrant/；均不进 git
│   ├── app/
│   │   ├── main.py（S3）、mcp_server.py（S8）、config.py、schemas.py、dependencies.py
│   │   ├── market_data/  base（Protocol + 数据类）、akshare_provider、cninfo_provider、tushare_provider（可选）、fixture_provider（回放录制数据）、normalize、egress（限流 / 熔断）、health（S1）
│   │   ├── core/      llm_router、mock_llm（S2）、tool_executor、guardrails、stream_guard、rate_limit、cache、tracing、idempotency
│   │   ├── db/        sqlite_db、vector_store、schema.sql
│   │   ├── rag/       parser、sections（年报章节截取，S1）、chunker、embedding、ingest、retriever、rerank、bm25_index
│   │   ├── tools/     registry、builtin
│   │   ├── prompts/   rules.json、blacklist.json、disclaimer.txt、<node>.system.md（S4）、risk_rules.json（S6）
│   │   ├── agents/    prompts、intents、memory、context（S4）、react、nodes、graph（S3–S5）、harness（S6）
│   │   ├── evals/     run_eval、golden_questions.jsonl、retrieval_cases.jsonl、retrieval_eval、ablation、baseline.json、judge_prompt.md
│   │   └── scripts/   sync_market_data（S1）、record_fixtures（录制 fixture 集，S1）、ingest_docs、seed_data（由 fixture 集构建 fixture.sqlite）、badcase_report、load_test（可选）
│   └── tests/         fixtures/（进 git：录制的财报 / 新闻 / 行情 JSON、年报摘录 .md、投毒文档、README 记录录制日期；见 contracts.md §5.3）
├── docs/              runbook.md（S8）、interview.md（S9）
└── frontend/          React 19 + TS + Tailwind（S9）
```

`.gitignore` 忽略：`.env`、`.env.*`（保留 `.env.example`）、`*.pem`、`*.key`、`backend/data/*.sqlite`、`backend/data/qdrant/`、`backend/data/filings/`、`backend/data/snapshots/`、`design/design.full.md`、`design/txt/`（派生副本）、`backend/tests/fixtures/*.sqlite`（fixture 生成物）、运行产物。现有 `.gitignore` 还缺 `filings/`、`snapshots/`、`design/txt/`、fixture 生成物，由 T1-10 补上。

### 3.1 本阶段的收口项（T0-09）

| 项           | 决定                                                                                                                                 |
| ------------ | ------------------------------------------------------------------------------------------------------------------------------------ |
| Python 版本  | 统一写 3.11+（不在文档里写具体机器的版本）                                                                                           |
| 模型名       | 已定：`deepseek-flash`（V4.1 Flash）/ `deepseek-v4-pro`（V4 Pro）；`config.py`、`.env.example` 已同步                                |
| user_id      | 只认 `X-User-Id` 头（`contracts.md §7.1`）；README 写明"模拟鉴权，生产换 JWT"                                                        |
| 业务数据     | 不再使用 mock：财报、定期报告、新闻、行情来自外部接口（S1）；`seed_data.py` 改为由录制的 fixture 集构建测试库，删除虚构数字（T1-10） |
| 数据使用声明 | README 写明：数据来自公开接口，仅用于学习演示，不构成投资建议；遵守数据源的访问频率限制                                              |
| 交接文档瘦身 | `HANDOVER.md` 只留函数签名和已知问题；`PROGRESS.md` 只留状态、停点、决策；测试记录只保留最近一次                                     |

## 4. 任务

`TASKS.md` → S0：T0-01…T0-08（已完成）、T0-09。

## 5. 验收问题

- 没有 `.env` 时，哪些模块能跑、哪些会报 `SettingsError`？报错信息里有没有密钥？
- `Settings` 的 `repr()`、`safe_summary()` 里密钥是不是 `***`？
- `seed_data.py`（fixture 生成器）连跑两次，行数是否不变？

## 6. 讲清楚

1. 为什么选 LangGraph 而不是手写编排？什么场景不该用 LangGraph？
2. 为什么 SQLite + Qdrant，不用 MySQL + Milvus？生产怎么换？
3. 密钥从哪来、在哪些地方绝对不能出现？
