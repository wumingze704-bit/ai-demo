# §4.6 ｜ Harness 与防幻觉（五层校验）

> **原章节**：§4.6 ｜ **实现窗口**：W3 ｜ **对应代码**：`agents/harness.py`、`agents/nodes.py::reflection_node`
> **依赖**：06-rag.md、07-tools.md、16-redlines.md ｜ **被依赖**：02-flow.md、13-data-model.md ｜ **对应面试考点**：6
> **返回**：[文档地图](../README.md)

---

### 4.6 Harness 与防幻觉（`agents/harness.py` + `agents/nodes.py::reflection_node`）

**五层校验（按顺序执行，全部留 trace 记录）**

| 层 | 校验内容 | 失败处理 |
| --- | --- | --- |
| L1 格式校验 | 所有节点输出过 Pydantic/JSON Schema（intent、slots、citation、报告结构） | 重试 1 次 → 降级默认结构并打标 |
| L2 引用覆盖 | 报告中的每个事实性结论必须绑定 `[citation:n]` 或一个 SQLite 指标 id | 定向重写 1 次（指出缺引用的句子）→ 仍缺 → 删除/改写为“无法确认” |
| L3 数值一致性 | 用正则抽取答案中的数字（金额/百分比/比值）→ 必须在 `evidence` 中出现，或与 `calculate_metric` 的工具计算结果一致 | 违规 → 重写 1 次 → 仍违规 → 移除该数字并追加安全说明 |
| L4 Reflection 反向校验 | 独立节点（`deepseek-flash`，temperature 0）读 `{query, evidence, draft}` → 输出 `{passed: bool, issues: []}`；检查矛盾/无依据结论/夸大因果 | `passed=false` → 按 issues 重写 1 次 → 仍失败 → 输出保守版（仅证据罗列） |
| L5 合规校验 | 黑名单：承诺收益、保本、必涨/必跌、荐股、买卖指令、“内幕”等；必须含免责声明；不得输出投资建议 | 命中 → 改写为合规表述；必须保留免责声明 |

**关键原则（面试要讲的“坑”）**

- **不让模型算数**：同比/环比/资产负债率/毛利率等一律 `calculate_metric` 计算；模型只引用结果（有候选人反馈“模型算数踩过坑，后来不让它算了”）。
- **不让模型编数字**：没有证据的数字不允许出现在答案里（L3 强制）。
- **防链式幻觉**：多 Agent 链路中，上游输出必须先过 `evidence_check`（schema/置信度/引用/数字）才传给 Chief；子 Agent 输出统一结构 `{claims: [{text, evidence_ids: [], numeric_evidence: []}], confidence}`。
- **Temperature**：抽取/路由 0，综合/摘要 0.2。
- **降级话术**：检索无依据 / 工具失败 / 校验不过 → 固定安全话术（模板化，不自由生成）。
- **多 Agent 缺点（也写进 README 的“取舍”）**：协调成本、信息损耗、Token 成本、延迟、调试难 → 本 Demo 用确定性状态图 + 强 schema 缓解。
