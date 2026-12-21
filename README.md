# stock-agent-demo

> 多源股票舆情与财报深度分析 **Multi-Agent 助手**（FastAPI + LangGraph + Hybrid RAG + Harness 校验 + 人机协同）
>
> 状态：**W0 脚手架与文档 + W1 数据与检索底座 + W2 核心基础设施已完成**（详见 `PROGRESS.md` / `TASKS.md` / `HANDOVER.md` 与 `design/README.md`，均已随仓库提交）

## 30 秒版项目介绍

“这是一个多源股票舆情与财报分析 Multi-Agent 助手：FastAPI + LangGraph 状态机编排；意图识别分四层（规则→改写→LLM→置信度校验+澄清）；多 Agent 并行（财报精算 + 舆情）汇总到首席投顾；检索是 SQLite 结构化优先 + Qdrant 向量/BM25 双路召回 + RRF + Rerank + 引用约束；Harness 做格式/引用/数值/Reflection/合规五层校验，关键数字不让模型算；流式输出有缓冲+滑动窗口敏感词；全链路 traceID + SSE trace 事件 + golden 集评测回归；高风险场景触发 HITL 人工确认，审批接口幂等；Qdrant/模型/行情全部有降级路径。”

## 架构图

```
[React 19 前端]  ──HTTP/SSE──▶  [接入层：FastAPI（单后端；不设 Java BFF）]
                                    │  traceId 生成/透传、鉴权、限流、幂等 request_id、SSE 输出
                                    ▼
                             [Agent 服务层 (Python/FastAPI)]
                                    │
                    ┌───────────────┼────────────────┐
                    ▼               ▼                ▼
             Input Guardrail    意图识别/路由    记忆加载
                    │               │                │
                    ▼               ▼                ▼
               LangGraph 状态机（supervisor + 并行 worker + reflection + risk/hitl）
                    │
        ┌───────────┼─────────────┬──────────────┐
        ▼           ▼             ▼              ▼
   结构化工具    Hybrid RAG    舆情工具     Harness 校验 / 流式安全
   (SQLite)   (Qdrant+BM25)  (mock/API)   (schema/数值/引用/敏感词)
        │           │             │
        ▼           ▼             ▼
   [SQLite]    [Qdrant]       [Redis(可选)/内存缓存]
        └───────────┴──────▶ [模型层：DeepSeek 官方 API：deepseek-flash（快）/ deepseek-pro（推理）/ 失败回退 deepseek-flash]
```

## 技术栈

| 模块 | 选型 |
| --- | --- |
| 语言/框架 | Python 3.12（代码保持 3.11+ 兼容）+ **FastAPI**（唯一后端接入层）+ SSE |
| 校验 | Pydantic 2 + pydantic-settings |
| Agent 编排 | LangGraph（StateGraph + 条件边 + 并行节点 + Checkpointer + `interrupt()`） |
| 状态持久化 | SQLite（`aiosqlite`）+ LangGraph `AsyncSqliteSaver` |
| 结构化数据 | SQLite（`mode=ro` 只读连接 + 预编译参数化查询 + 联合索引） |
| 向量库 | Qdrant（`local` / `remote` 由 `QDRANT_MODE` 切换）+ 标量量化 int8 |
| 关键词检索 | `rank_bm25`（本地内存索引，从 SQLite 文档表重建） |
| 向量 / 重排 | 云端 Embedding/Rerank API 优先，本地启发式兜底 |
| 模型路由 | **DeepSeek 官方 API**：`deepseek-flash`（快）/ `deepseek-pro`（推理），失败回退 `deepseek-flash` |
| 缓存 / 限流 | 内存实现 + 可选 Redis（`REDIS_URL` 存在则启用） |
| 前端 | React 19 + TS + Tailwind 三栏工作台（W5） |

## 目录结构

```
ai-demo/
├── README.md / HANDOVER.md / DESIGN_SPEC.md
├── .gitignore                       # 忽略 .env、*.pem、sqlite、qdrant 本地数据、.clinerules、reports 等
├── deploy/
│   ├── docker-compose.qdrant.yml    # W1：Qdrant 单容器（全部占位符）
│   └── qdrant/production.yaml       # W1：标量量化 int8 配置
├── backend/
│   ├── .env.example                 # 全量占位符（与契约 §八 逐项一致）
│   ├── requirements.txt
│   ├── pytest.ini
│   ├── data/                        # seed.sqlite、sentiment_mock.json、seed/（样例 xlsx/pdf）
│   ├── app/
│   │   ├── main.py                  # W3：FastAPI + SSE + 路由
│   │   ├── config.py                # pydantic-settings 配置 + 必填校验 + 密钥脱敏
│   │   ├── schemas.py               # Pydantic 模型 + GraphState + SSE 事件
│   │   ├── dependencies.py          # trace_id / user_id 上下文依赖
│   │   ├── core/                    # W2：llm_router / tool_executor / guardrails / stream_guard / rate_limit / cache / tracing / idempotency
│   │   ├── db/                      # W1：sqlite_db / vector_store / schema.sql / migrations
│   │   ├── rag/                     # W1：parser / chunker / ingest / retriever / rerank / bm25_index
│   │   ├── tools/                   # W2：registry / builtin
│   │   ├── agents/                  # W3：intents / prompts / memory / harness / nodes / graph
│   │   ├── evals/                   # W4：run_eval / golden_questions.jsonl / metrics.md
│   │   └── scripts/                 # seed_data（已完成）/ ingest_docs（W1）/ badcase_report（W4）
│   └── tests/                       # pytest 单测
└── frontend/                        # W5：React 19 + TS + Tailwind 三栏工作台
```

## 快速开始

### 1) 环境要求

- Python 3.11+（设计目标 3.12）
- Node.js 20+（仅 W5 前端需要）

### 2) 安装后端依赖

```powershell
cd backend
pip install -r requirements.txt
```

### 3) 配置环境变量

```powershell
copy .env.example .env
# 编辑 backend/.env：填入 DEEPSEEK_API_KEY / DEEPSEEK_API_BASE_URL /
# EMBEDDING_API_URL / EMBEDDING_API_KEY 等（占位符 <set-me> 会被 config.py 判为缺失并报错）
```

> 安全：`.env` 已被 `.gitignore` 忽略；密钥只在 `config.py` 中以 `SecretStr` 读取，任何日志/接口都不打印明文。

### 4) 生成示例数据（W0 已可用）

```powershell
cd backend
python -m app.scripts.seed_data
# 或：python app/scripts/seed_data.py
```

产出：`backend/data/seed.sqlite`、`backend/data/seed/*.xlsx|pdf`（8 个文件）、`backend/data/sentiment_mock.json`。

### 5) 启动后端（W3 落地后）

```powershell
cd backend
uvicorn app.main:app --reload --port 8000
# 健康检查：GET http://127.0.0.1:8000/healthz
```

> `app/main.py` 在 W3（T3-07）实现，当前为占位说明；接口契约见 `design/docs/15-api-sse-env.md §7.1/§7.2`。

### 6) 前端（W5 占位）

```powershell
cd frontend
# W5：npm install && npm run dev（React 19 + TS + Tailwind，代理 /api 到 FastAPI）
```

### 7) 跑测试

```powershell
cd backend
python -m pytest -q
```

## 示例数据说明（全部为 mock，非真实财报/行情）

| 项 | 内容 |
| --- | --- |
| 公司 | `600519 贵州茅台`（正常样例）、`300750 宁德时代`（**高风险样例：2026Q3 资产负债率 85.0%**，对应 golden g12 的 HITL interrupt 演示） |
| 报告期 | `2026Q2`、`2026Q3`（最新） |
| 指标 | 10 个：营业收入 / 归母净利润 / 资产总计 / 负债合计 / 资产负债率 / 毛利率 / 货币资金 / 经营活动现金流量净额 / 研发费用 / 净资产收益率（内部自洽：`debt_ratio = 负债合计 / 资产总计`、`roe = 归母净利润 / 期末净资产`） |
| 样例文件 | `backend/data/seed/{code}_{period}_report.xlsx|pdf`（含合并单元格、多级表头、页眉/页码噪声，供 W1 parser/chunker 使用） |
| 舆情 mock | `backend/data/sentiment_mock.json`：`normal` / `high_risk` 两场景 × 2 家公司，含 `risk_flags`（如 `high_debt`） |
| 幂等 | `seed_data.py` 可重复执行：重建 `seed.sqlite`、覆盖样例文件、行数不重复（40 指标行 / 8 documents 行） |

## 面试讲解要点摘要

- **为什么多 Agent**：财报精算 / 舆情职责不同、可并行；单 Agent 串行慢、上下文互相干扰易幻觉。
- **为什么不把工具全量+动态裁剪写进 prompt**：前缀变化会让 Prompt Cache 失效；裁剪放执行层白名单（红线 11）。
- **RAG 为什么还要关键词**：型号/科目名/股票代码等精确匹配向量不稳定 → 混合召回 + RRF + Rerank。
- **不让模型算数**：同比/环比/负债率/毛利率全部走 `calculate_metric` 代码执行器；L3 校验数字必须在证据里（红线 4）。
- **流式敏感词可能已泄漏**：缓冲攒批（`BUFFER_CHARS=12`）+ 逐字符滑动窗口 + 命中撤回（`retract=true`）（红线 7）。
- **多 Agent 链式幻觉**：子 Agent 输出结构 `{claims, evidence_ids, confidence}` + `evidence_check` 通过才汇总。
- **Qdrant 延迟/宕机**：timeout 5s + 本地 BM25/SQLite 降级 + trace 标注 degraded（红线 10）。
- **评测**：改 prompt / 阈值必跑 golden 回归；指标表格化；badcase 归类闭环（W4）。

## 评测

W4 落地后在本节写入首份评测报告（`evals/run_eval.py --mode mock`）：

- 目标指标（`design/docs/17-eval.md §10.2`）：`intent_accuracy ≥ 90%`、`required_tool_rate = 100%`、`rag_hit_rate ≥ 85%`、`citation_coverage = 100%`、`numeric_mismatch = 0`、`advice_compliance = 100%`、`p95_e2e ≤ 8s`、`avg_tokens ≤ 6000`。
- 状态：待 W4 填充。

## 已知不足 / 后续计划

- `db/`、`rag/`、`core/`、`tools/` 已在 W1/W2 落地（126 项单测通过）；`app/main.py`、`agents/` 待 W3，`evals/` 待 W4（见 `TASKS.md`）。
- 示例数据为 mock（2 家公司 × 2 期），非真实行情；真实数据接入需替换 `seed_data.py` + 外部 API。
- 前端工作台 W5 待建；可选扩展（Tool Search / LoRA / 压测 / MCP / Docker）见设计文档 §十二 与 `TASKS.md` W6。
- 当前本机 Python 为 3.11.9（设计目标 3.12），代码保持 3.11+ 兼容。

## 文档与交接

| 文件 | 说明 |
| --- | --- |
| `DESIGN_SPEC.md` | 设计规格书指针（设计正文在 `design/README.md`，已随仓库提交） |
| `HANDOVER.md` | 跨窗口 AI 编程交接文档（每个窗口结束更新） |
| `PROGRESS.md` / `TASKS.md` | 进度与任务清单（已随仓库提交，见 `.gitignore`） |
| `backend/.env.example` | 环境变量全量占位符（契约 §八） |
