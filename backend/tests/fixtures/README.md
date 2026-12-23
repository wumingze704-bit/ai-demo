# fixture 集（录制产物，进 git）

- 录制日期：2026-12-23
- 来源：AKShare（东方财富财报 / 新闻、新浪行情、巨潮公司概况）+ 巨潮资讯（定期报告与年报摘录）
- 命令：`cd backend && python -m app.scripts.record_fixtures`
- 契约：`design/docs/contracts.md §5.3`（只存数字、标题、摘要与短摘录；不存新闻全文与整份 PDF）
- 投毒文档：`poison/poison_injection.md`（只进 fixture 集，不进真实语料；T1-12 扫描用例）

| 股票 | 财报科目 | 新闻 | 定期报告 | 年报摘录 |
| ---- | -------- | ---- | -------- | -------- |
| 600519 | 152 | 10 | 3 | 8832 chars, hit_rate=0.6076 |
| 300750 | 152 | 10 | 3 | 8962 chars, hit_rate=0.436 |
| 601398 | 56 | 10 | 3 | empty |
| 600606 | 152 | 10 | 3 | 171 chars, hit_rate=0.0181 |
