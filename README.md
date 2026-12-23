# stock-agent-demo

> 股票财报与舆情分析的**多 Agent 助手**（FastAPI + LangGraph + Hybrid RAG + Harness 校验 + 人机协同 + MCP）
>
> 状态：S0 底座、S1 RAG（基于 seed 样例）、S2 核心基础设施主体完成；下一步是 T1-09（真实数据接入）→ S3 最小纵向链路。阶段划分见 `design/README.md`，进度见 `PROGRESS.md`，任务见 `TASKS.md`。

## 30 秒版项目介绍

"这是一个股票财报与舆情分析的多 Agent 助手。FastAPI + LangGraph 状态机编排；意图识别分四层，置信度不够就澄清；财报 Agent 是模型自主选工具的 ReAct 循环，舆情 Agent 是固定流程，两者并行汇总；数据来自 AKShare 和巨潮资讯的真实财报、年报和新闻，财报离线同步、接口有限流熔断；检索是 SQLite 结构化优先，加 Qdrant 向量和 BM25 双路召回、RRF 融合、Rerank；答案先过五层校验再流式输出，关键数字全部由代码计算；高风险场景触发人工确认，审批接口幂等；知识库入库做注入扫描；工具同时通过 MCP 暴露；30 多条 golden 用例做回归门禁，并用消融实验验证了多 Agent 和混合检索的收益。"（以 `design/docs/S9-frontend-interview.md §13.1` 为准）

## 架构

```
React 前端 ──HTTP/SSE──▶ FastAPI（trace_id、模拟鉴权、限流、幂等、SSE）
                              │
                 LangGraph 状态机：护栏 → 记忆 → 意图路由
                   ├─ 指标直出（模型流式，数字由代码填入）
                   ├─ 澄清 / 固定话术
                   └─ supervisor → 财报 Agent（ReAct）∥ 舆情 Agent（固定流程）
                         → 证据校验 → 风控（HITL）→ chief → harness → 流式输出
                 所有出口 → finalize（落库、幂等、记忆）
  工具层：SafeToolExecutor（白名单 / Schema / 两层预算 / 超时 / 缓存 / 留痕），同时经 MCP Server 暴露
  数据层：SQLite（只读）· Qdrant + BM25 · 外部数据适配层（AKShare / 巨潮资讯，限流 + 熔断）
  模型层：DeepSeek 官方 API：deepseek-flash（V4.1 Flash）/ deepseek-v4-pro（V4 Pro）
```

完整架构与节点见 `design/docs/S0-foundation.md §1.1`、`S3-vertical-slice.md §三`。

## 技术栈

| 模块        | 选型                                                                            |
| ----------- | ------------------------------------------------------------------------------- |
| 语言 / 框架 | Python 3.11+ + FastAPI（唯一后端接入层）+ SSE                                   |
| 校验        | Pydantic 2 + pydantic-settings                                                  |
| Agent 编排  | LangGraph（StateGraph + 条件边 + 并行 + `Send` + Checkpointer + `interrupt()`） |
| 状态持久化  | SQLite（`aiosqlite`）+ `AsyncSqliteSaver`（独立库）                             |
| 结构化数据  | SQLite（只读连接 + 参数化查询 + 联合索引；WAL）                                 |
| 外部数据    | AKShare（财务 / 新闻 / 行情）、巨潮资讯（定期报告）；Tushare Pro 可选           |
| 向量库      | Qdrant（local / remote）+ int8 标量量化                                         |
| 关键词检索  | `rank_bm25`（BM25Plus）                                                         |
| 向量 / 重排 | 云端 Embedding / Rerank API 优先，本地兜底                                      |
| 模型        | DeepSeek 官方 API：`deepseek-flash` / `deepseek-v4-pro`，失败回退 flash         |
| 缓存 / 限流 | 内存 + 可选 Redis                                                               |
| 工具协议    | MCP Server（官方 Python SDK）                                                   |
| 前端 / 部署 | React 19 + TS + Tailwind；Docker Compose                                        |

## 目录结构

完整结构见 `design/docs/S0-foundation.md §六`。主要目录：

```
ai-demo/
├── design/            设计文档（README.md 文档地图 + docs/ 阶段文档与 contracts.md）
├── deploy/            docker-compose、Qdrant 配置
├── backend/
│   ├── app/           config / schemas / core / db / rag / tools / market_data（S1）/ agents（S3–S6）/ evals（S3 起）/ scripts
│   ├── data/          本地数据（不进 git）
│   └── tests/         单测 + fixtures/（录制的真实数据样本，进 git）
└── frontend/          S9
```

## 快速开始

### 1) 安装与配置

```powershell
cd backend
pip install -r requirements.txt
copy .env.example .env
# 编辑 backend/.env：填入 DEEPSEEK_API_KEY / DEEPSEEK_API_BASE_URL / EMBEDDING_API_URL / EMBEDDING_API_KEY 等
# 没有 LLM Key 时 LLM_MODE 自动退到 mock（T2-13 起）
```

> 安全：`.env` 已被 `.gitignore` 忽略；密钥只在 `config.py` 中以 `SecretStr` 读取，任何日志 / 接口都不打印明文。

### 2) 准备数据

- **真实数据（T1-10 落地后）**：
  ```powershell
  python -m app.scripts.sync_market_data --pool default --filings --news
  python -m app.scripts.ingest_docs
  ```
- **测试与 mock 评测**：使用 `backend/tests/fixtures/` 的录制数据（T1-09 起），设 `MARKET_DATA_PROVIDER=fixture`，不联网。
- **当前状态**：T1-09 之前，`python -m app.scripts.seed_data` 生成的是虚构样例（2 家公司 × 2 期），只用于现有单测，T1-10 会替换。

### 3) 启动后端（S3 落地后）

```powershell
cd backend
uvicorn app.main:app --reload --port 8000
# 健康检查：GET http://127.0.0.1:8000/healthz
```

接口契约见 `design/docs/contracts.md §7`。

### 4) 跑测试与评测

```powershell
cd backend
python -m pytest -q
python -m app.evals.retrieval_eval                    # S1 检索消融（T1-13）
python -m app.evals.run_eval --mode mock --stage S3   # S3 起
```

## 数据说明

| 项               | 内容                                                                                               |
| ---------------- | -------------------------------------------------------------------------------------------------- |
| 来源             | AKShare（财务报表、个股新闻、行情）、巨潮资讯（定期报告 PDF）；Tushare Pro 可选                    |
| 获取方式         | 财报与定期报告离线同步到本地；新闻、行情请求时拉取并短缓存，接口失败回退最近一次同步的数据         |
| 股票池           | `STOCK_POOL` 配置，默认 6–8 只跨行业（含银行、地产），在 T1-10 选定                                |
| 测试 / mock 评测 | fixture 集：从真实接口录制的小样本，进 git（`design/docs/contracts.md §5.3`）                      |
| live 评测        | 冻结快照 `data/snapshots/<日期>/`，不进 git                                                        |
| 声明             | 数据来自公开接口，仅用于学习演示，不构成投资建议；同步脚本默认 1 次/秒限流，请遵守数据源的使用条款 |

## 评测

### S1 · 检索评测与消融（T1-13，mock 版）

数据集 `backend/app/evals/retrieval_cases.jsonl`：20 条（数字类 6 / 定性归因 6 / 精确词 4 / 无答案 4）；
语料 = fixture 集（4 只股票的年报摘录 `.md` + 4 份指标表样例 + 投毒文档，见 `backend/tests/fixtures/README.md`），**不联网**。
命令：`cd backend && python -m app.evals.retrieval_eval`（`--rebuild-cases` 重算金标，`--calibrate` 网格标定阈值）。

| 组 | 配置 | Recall@5 | MRR | 无答案拒答率 |
| -- | ---- | -------- | --- | ------------ |
| A | 仅 BM25 | 1.000 | 0.969 | 0.000 |
| B | 仅向量（本地哈希兜底） | 0.635 | 0.708 | 0.750 |
| C | BM25 + 向量 + RRF | 1.000 | 0.906 | 0.000 |
| D | C + Rerank（完整 Retriever） | 0.688 | 0.688 | 0.000 |

怎么读这张表：

- **D 组没有优于 C 组**：本地没有 Embedding API，向量走哈希兜底（噪声大），Rerank 的 `0.4 × 余弦` 把这层噪声混进来，反而打乱了 RRF 的顺序；接上真实 Embedding API 后重跑同一条命令再看 D/C。
- **无答案拒答率 0（A/C/D）**：查询里带公司名（如“贵州茅台 …”），BM25 靠公司名就能命中，不会返回空；真实链路靠意图路由 / 阈值兜底（S3 / S4 起）。
- **阈值重标定**：`--calibrate` 网格（`RERANK_SCORE_THRESHOLD` 0.35–0.85 × `BM25_HALF` 0.4 / 0.8 / 1.2）没有优于 0.35 的点（阈值 > 0.65 才开始掉召回），**维持 `0.35` / `BM25_HALF=0.8`**。

### S7 · 端到端评测

S7 落地后在本节写入评测报告（注明数据集版本、快照日期和实际模型）。目标指标以 `design/docs/S7-eval.md §10.2` 为准：

- 意图准确率 ≥ 90%；必需工具调用率 100%、禁用工具调用率 0；recall@5 ≥ 85%；引用覆盖率 100%；数字不一致 0；合规 100%；攻击拦截率 100%。
- 延迟按路径分开：指标查询完成 p95 ≤ 3s、首个 token ≤ 1.5s；复杂分析首个进度事件 ≤ 1s，完成时间用 S5 基线定目标。
- token：单次调用上下文 ≤ 6000，单次请求合计 ≤ 30000。

## 面试要点

取舍与踩坑清单见 `design/docs/S9-frontend-interview.md §13.2`，模拟追问见 §13.3。

## 已知不足

- `market_data/`、`main.py`、`agents/`、`evals/` 尚未实现（见 `TASKS.md`）；现有代码与新设计的差距列在 `HANDOVER.md §4`。
- 免费数据源可能改版或限流，已用适配层、离线同步、熔断和回退缓解；股票池规模有限。
- 鉴权为模拟（`X-User-Id`），生产需换 JWT。
- token 数用字符估算；本地 embedding 兜底只能保证可运行，检索质量需真实 Embedding API。

## 文档

| 文件                   | 说明                                                                     |
| ---------------------- | ------------------------------------------------------------------------ |
| `design/README.md`     | 设计文档地图、使用方法、关键决策、改设计流程、开工顺序                   |
| `DESIGN_SPEC.md`       | 设计入口指针                                                             |
| `PROGRESS.md`          | 状态、停点、下一步、实现口径、踩坑                                       |
| `TASKS.md`             | 按阶段的任务清单                                                         |
| `HANDOVER.md`          | 文件地图、对外函数签名、与设计不一致的现状                               |
| `backend/.env.example` | 环境变量占位符（以 `contracts.md §八` 为准，T1-09 / T2-13 / T3-01 补齐） |
