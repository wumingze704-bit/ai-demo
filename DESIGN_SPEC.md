# DESIGN_SPEC · 设计规格书（指针文档）

> 本文件**不是**设计正文，只做入口指针，避免出现第二份事实来源。

## 设计正文在哪

- 设计文档入口：`design/README.md`（本地目录，已被 `.gitignore` 忽略，**不纳入 git**）
- 唯一事实来源（SSOT）：`design/docs/` 共 22 篇解耦文档（`00-goals.md` … `21-mapping.md`）
- 契约类文档（只允许引用，不允许私自改口径）：
  - `design/docs/13-data-model.md`（SQLite 14 表 + Qdrant 2 集合）
  - `design/docs/15-api-sse-env.md`（9 个 HTTP 接口 / 8 类 SSE 事件 / 错误码 / `.env.example`）
  - `design/docs/16-redlines.md`（11 条安全红线）
- 模块设计：意图 `04`、记忆/上下文 `05`、RAG `06`、工具 `07`、Harness `08`、流式合规 `09`、可观测 `10`、稳定性/幂等 `11`、安全 `12`；流程与状态机 `02`、`03`；结构 `01`、`14`；评测 `17`；扩展 `19`；面试 `20`、`21`。

## 怎么读（按窗口取最小阅读包）

先读 `design/README.md` → 按其中 **§3「按实现窗口的最小阅读包」** 只取当前窗口需要的 2–5 篇 docs，不要通读 22 篇；`16-redlines.md` 必看。

| 窗口 | 必读文档 |
| --- | --- |
| W0 | `README.md`、`00-goals`、`01-architecture`、`13-data-model`、`14-project-layout`、`15-api-sse-env`、`16-redlines`、`18-roadmap` |
| W1 | `01-architecture`、`06-rag`、`13-data-model`、`15-api-sse-env`、`16-redlines`、`17-eval` |
| W2 | `01-architecture`、`07-tools`、`09-streaming-compliance`、`10-observability`、`11-resilience-idempotency`、`12-security`、`15-api-sse-env`、`16-redlines` |
| W3 | `02-flow`、`03-graph`、`04-intent-routing`、`05-memory-context`、`08-harness`、`09-streaming-compliance`、`15-api-sse-env`、`16-redlines` |
| W4 | `17-eval`、`02-flow`、`06-rag`、`15-api-sse-env` |
| W5 | `15-api-sse-env`、`09-streaming-compliance`、`10-observability` |
| W6 | `19-extensions`、`01-architecture` |

## 改设计的流程（先报告 → 用户确认 → 再改）

发现设计有问题（矛盾 / 缺口 / 与实现冲突 / 红线不可行等）时：

1. **不要直接改 `design/docs/`**；把问题登记到 `reports/design-issues.md`（本地，不纳入 git），并在对话里向用户汇报；
2. 用户确认后，才按 `design/README.md §6` 修改 `design/docs/`，并把报告状态更新为 `已确认 / 已修改`；
3. 涉及契约（13 / 15 / 16）的改动要在篇首补变更记录，并同步检查被依赖文档与评测口径（`17-eval.md`）。

## 其他入口

- 项目介绍 / 启动方式：`README.md`
- 跨窗口交接：`HANDOVER.md`
- 进度与任务清单（本地，不纳入 git）：`PROGRESS.md`、`TASKS.md`
- 按需合并单文件：`python design\tools\merge_design_docs.py`（生成 `design.full.md`，用完可删，默认不保留）
