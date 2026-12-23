# DESIGN_SPEC · 设计规格书（指针文档）

> 本文件不是设计正文，只做入口指针，避免出现第二份事实来源。

## 设计正文在哪

- 入口：`design/README.md`（文档地图、使用方法、关键设计决策、改设计流程、交接规则）
- 唯一事实来源：`design/docs/`
  - 阶段文档 `S0-foundation.md` … `S9-frontend-interview.md`：每个阶段一篇，与 `TASKS.md` 的同名小节、必学目录的同名小节一一对应；
  - 契约 `contracts.md`：数据表、接口与 SSE 事件、环境变量、安全红线；只允许引用，改动先报告、经用户确认后再改，并追加变更记录。

## 怎么读

开工顺序以 `design/README.md §5` 为准（唯一一份）。`contracts.md §九` 红线必看。`design/txt/`、`design.full.md` 是派生副本，不作依据。

## 改设计的流程

发现设计有问题时，先登记到 `reports/design-issues.md` 并向用户汇报；用户确认后才改 `design/docs/`。详见 `design/README.md §4`。

## 其他入口

- 项目介绍 / 启动方式：`README.md`
- 跨窗口交接：`HANDOVER.md`
- 进度与任务：`PROGRESS.md`、`TASKS.md`
- 按需合并单文件：`python design\tools\merge_design_docs.py`（生成 `design/design.full.md`，用完删）
