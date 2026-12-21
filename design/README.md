# 📂 设计文档地图（DESIGN DOC MAP）

> **项目**：`stock-agent-demo` — 多源股票舆情与财报深度分析 Multi-Agent 助手
> **结构**：设计文档拆分为 `docs/` 下 22 篇解耦文档
> **唯一事实来源（SSOT）**：`design/docs/`。改设计请改 `docs/`；需要单文件时用脚本按需生成（默认不保留合并产物，避免出现第二份事实来源）。

---

## 1. 为什么拆分、如何解耦

单文件 771 行不好维护也不好喂给 AI。拆分遵循 5 条原则：

1. **一文档一关注点**：契约（数据模型/接口/红线）与模块设计（意图/记忆/RAG/Harness…）与过程文档（路线图/面试要点）分开，互不混写。
2. **契约先行（SSOT）**：`13-data-model.md`、`15-api-sse-env.md`、`16-redlines.md` 为“契约类”文档——**只允许引用，不允许各模块私自改口径**；改契约 = 先写问题报告并经用户确认（见 §6）+ 通知所有下游文档 + 跑评测回归（`17-eval.md`）。
3. **模块之间不互相引用实现细节**：模块文档只引用契约 id（例如“按 §13 的表结构”），避免 A 改了导致 B 失效。
4. **编号即锚点**：各篇标题保留原章节编号（§1、§4.1、§4.6…），交叉引用写 `§4.6 + 文件名`，用搜索就能定位；原“附录：考点→章节映射”保留在 `21-mapping.md`。
5. **每篇头部声明元信息**：原章节 / 实现窗口 / 对应代码 / 依赖 / 被依赖 / 对应面试考点——AI 读文档时能知道“我该只看这几篇”。

---

## 2. 文档地图（22 篇）

| 文件 | 原章节 | 内容 | 类型 | 实现窗口 |
| --- | --- | --- | --- | --- |
| [00-goals.md](docs/00-goals.md) | §〇 | 设计目标、面试叙事、核心机制清单 | 总览 | W0 |
| [01-architecture.md](docs/01-architecture.md) | §一 | 总体架构、技术选型、模型路由表、Qdrant 部署（脱敏） | 架构 | W0/W1 |
| [02-flow.md](docs/02-flow.md) | §二 | 端到端 14 步业务流转（面试可逐步讲） | 流程 | W3 |
| [03-graph.md](docs/03-graph.md) | §三 | GraphState 字段、16 个节点职责与连边、interrupt 恢复 | 流程 | W3 |
| [04-intent-routing.md](docs/04-intent-routing.md) | §4.1 | 意图枚举、四层识别、置信度/澄清/兜底、缓存 | 模块 | W3 |
| [05-memory-context.md](docs/05-memory-context.md) | §4.2–4.3 | 短期/长期记忆、压缩、上下文组装与 Prompt Cache | 模块 | W3 |
| [06-rag.md](docs/06-rag.md) | §4.4 | 离线解析/切分/版本、在线多路召回 RRF Rerank、兜底、引用 | 模块 | W1/W4 |
| [07-tools.md](docs/07-tools.md) | §4.5 | 工具注册表、内置 5 工具、SafeToolExecutor 执行链、Tool Search 预留 | 模块 | W2 |
| [08-harness.md](docs/08-harness.md) | §4.6 | 五层校验（Schema/引用/数值/Reflection/合规）、防链式幻觉 | 模块 | W3 |
| [09-streaming-compliance.md](docs/09-streaming-compliance.md) | §4.7 | SSE 状态机、缓冲攒批、滑动窗口敏感词、撤回与免责声明 | 模块 | W2/W3 |
| [10-observability.md](docs/10-observability.md) | §4.8 | traceID、节点埋点、指标表、badcase/反馈闭环 | 模块 | W2 |
| [11-resilience-idempotency.md](docs/11-resilience-idempotency.md) | §4.9–4.10 | 限流/缓存/降级矩阵、chat/审批/入库幂等与状态机 | 模块 | W2/W3 |
| [12-security.md](docs/12-security.md) | §4.11 | 凭证、只读 SQL、注入防护、数据隔离、脱敏、上传安全 | 模块 | W2 |
| [13-data-model.md](docs/13-data-model.md) | §五 | 14 张 SQLite 表、Qdrant 两个集合 payload/索引 | **契约** | W0/W1 |
| [14-project-layout.md](docs/14-project-layout.md) | §六 | 目录结构规范 | 架构 | W0 |
| [15-api-sse-env.md](docs/15-api-sse-env.md) | §七–八 | 9 个 HTTP 接口、8 类 SSE 事件、错误码、`.env.example` | **契约** | W0/W3/W5 |
| [16-redlines.md](docs/16-redlines.md) | §九 | 11 条安全红线（代码评审清单） | **契约** | 全窗口 |
| [17-eval.md](docs/17-eval.md) | §十 | golden 12 条种子用例、指标阈值、run_eval 回归、badcase | 质量 | W4 |
| [18-roadmap.md](docs/18-roadmap.md) | §十一 | W0–W6 分窗口计划 + HANDOVER 交接规则 | 过程 | W0–W6 |
| [19-extensions.md](docs/19-extensions.md) | §十二 | Tool Search / LoRA / 单多 Agent 对比 / 压测 / MCP / Docker / 可观测 | 扩展 | W6 |
| [20-interview-guide.md](docs/20-interview-guide.md) | §十三 | 30 秒介绍、8 个取舍踩坑、9 个模拟追问 | 过程 | 面试前 |
| [21-mapping.md](docs/21-mapping.md) | 附录 | 面试考点 → 文档章节映射 | 过程 | — |

---

## 3. 按实现窗口的最小阅读包（喂给 AI 时按此选文档即可）

| 窗口 | 必读文档 |
| --- | --- |
| **W0** 脚手架与文档 | `README.md`、`00-goals.md`、`01-architecture.md`、`13-data-model.md`、`14-project-layout.md`、`15-api-sse-env.md`、`16-redlines.md`、`18-roadmap.md` |
| **W1** 数据与检索底座 | `01-architecture.md`、`06-rag.md`、`13-data-model.md`、`15-api-sse-env.md`、`16-redlines.md`、`17-eval.md` |
| **W2** 核心基础设施 | `01-architecture.md`、`07-tools.md`、`09-streaming-compliance.md`、`10-observability.md`、`11-resilience-idempotency.md`、`12-security.md`、`15-api-sse-env.md`、`16-redlines.md` |
| **W3** Agent 编排与接口 | `02-flow.md`、`03-graph.md`、`04-intent-routing.md`、`05-memory-context.md`、`08-harness.md`、`09-streaming-compliance.md`、`15-api-sse-env.md`、`16-redlines.md` |
| **W4** 评测与测试 | `17-eval.md`、`02-flow.md`、`06-rag.md`、`15-api-sse-env.md` |
| **W5** 前端工作台 | `15-api-sse-env.md`、`09-streaming-compliance.md`、`10-observability.md` |
| **W6** 可选扩展 | `19-extensions.md`、`01-architecture.md` |
| **面试前** | `20-interview-guide.md`、`21-mapping.md`、`00-goals.md` |

---

## 4. 按需合并回单文件（整份喂 AI / 导出）

默认**不保留** `design.full.md`（它是 `docs/` 的派生产物，留着容易与 `docs/` 不一致）。需要单文件时临时生成：

```powershell
# 按需生成 design.full.md（≈ 990 行，头部带“自动生成勿手改”提示）
python design\tools\merge_design_docs.py
```

- 整个 `design/` 已被根目录 `.gitignore` 忽略（设计文档不入库）；生成结果用完可删。
- 整份喂给 AI 时，优先用“按窗口最小阅读包”（§3），比整份更省上下文。


---

## 5. 文件说明

| 文件 | 说明 |
| --- | --- |
| `README.md` | 本文件：入口 / 文档地图 / 阅读顺序 / 维护规则 |
| `docs/*.md` | **工作版（SSOT）**，22 篇解耦文档；日常只改这里 |
| `design.full.md` | **按需生成**（由 `tools/merge_design_docs.py` 生成，勿手改；`design/` 整体已被根目录 `.gitignore` 忽略） |

> 当前只保留 `README.md` + `docs/`（22 篇 SSOT）+ `tools/merge_design_docs.py`。

---

## 6. 改文档的流程（变更管理：**先报告 → 用户确认 → 再改**）

> **硬规则（AI 必须遵守）**：发现设计文档有问题（矛盾 / 缺口 / 与实现冲突 / 红线不可行等），**不要直接改 `design/docs/`**。先写问题报告 → 向用户汇报 → **用户确认后**才可修改。

1. **先报告**：把问题追加到 `ai-demo/reports/design-issues.md`（模板见该文件），每条写清：编号、日期、位置（文档 + 章节）、问题描述、依据/影响、建议修改、状态（`待确认`）；并在对话里向用户汇报要点。
2. **得到确认**：用户回复确认后，把报告状态改为 `已确认`，再动手改 `design/docs/`；未确认前最多只做与问题无关的准备工作。
3. **改文档**：只改相关文档，保持“一文档一改”；若改动涉及**契约**（13 数据模型 / 15 接口与事件 / 16 红线）：篇首补一行 `> 变更记录：<日期> — <变更点> — <影响文档>`，并同步检查被依赖文档。
4. **同步**：改动若影响指标/评测口径 → 同步 `17-eval.md` 并在 W4 跑 `run_eval`；更新 `18-roadmap.md` 窗口计划 / `PROGRESS.md`；把报告状态改为 `已修改`。
5. **按需合并**：若本次交付/交接需要单文件，再跑 `python design\tools\merge_design_docs.py` 按需生成 `design.full.md`（平时不需要）。

---

## 7. 依赖关系速览

```
        ┌────────── 契约层（SSOT，改则全员通知）──────────┐
        │ 13-data-model    15-api-sse-env    16-redlines  │
        └───────────────────────┬────────────────────────┘
                                │ 被引用
   ┌────────────┬───────────────┼───────────────┬──────────────┐
   ▼            ▼               ▼               ▼              ▼
 04 意图      05 记忆/上下文    06 RAG          07 工具        09 流式
   └────────────┬───────────────┴───────────────┴──────────────┘
                ▼
          02 流程（总装） ⇄ 03 Graph（状态机/节点）
                │
       08 Harness · 10 可观测 · 11 稳定性/幂等 · 12 安全
                │
       17 评测（发版前）  ·  18 路线图（过程）
                │
       19 扩展（可选）  ·  20 面试讲解  ·  21 考点映射
```
