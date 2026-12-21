# §4.1 ｜ 意图识别与路由

> **原章节**：§4.1 ｜ **实现窗口**：W3 ｜ **对应代码**：`agents/intents.py`、`agents/nodes.py::router`
> **依赖**：01-architecture.md、15-api-sse-env.md、16-redlines.md ｜ **被依赖**：02-flow.md ｜ **对应面试考点**：2
> **返回**：[文档地图](../README.md)

---

### 4.1 意图识别与路由（`agents/intents.py` + `agents/nodes.py::router_node`）

**意图枚举（固定 8 个 + 兜底）**

| intent | 说明 | 典型 query | 类型 | 必需槽位 |
| --- | --- | --- | --- | --- |
| `metric_lookup` | 单指标精确查询 | “茅台 2026Q3 营收多少” | 简单 | stock_code, report_period |
| `fundamental_analysis` | 财报/基本面分析 | “分析一下宁德时代三季报” | 复杂 | stock_code, report_period |
| `sentiment_analysis` | 舆情/行情异动 | “比亚迪最近有什么利空” | 复杂 | stock_code, time_range |
| `comprehensive_analysis` | 综合投顾报告（默认） | “帮我看看茅台现在怎么样” | 复杂 | stock_code |
| `compare` | 多标的对比 | “茅台和五粮液对比一下” | 复杂 | stock_codes(≥2) |
| `advice_request` | 买卖/涨跌预测类请求 | “茅台能买吗/会涨吗” | 合规拒答（转为客观分析） |
| `chitchat` | 闲聊/问候 | “你好” | 直接回复 | - |
| `out_of_scope` | 非股票/金融 | “帮我写首诗” | 拒答 | - |
| `unknown` | 置信度不足 | 歧义表达 | 进入 clarify | - |

**判定维度（对应考点“槽位完整度 / 流程确定性 / 风险等级”）**

- 槽位完整度：必需槽位是否齐全（regex 抽取优先：股票代码、报告期、指标名、时间范围、多标的）；
- 流程确定性：是否有明确可执行流程（简单查询 vs 需多步分析）；
- 风险等级：是否涉及投资建议/高风险信号（`advice_request` 直接合规拒答/降级为客观分析）。

**四层识别实现（顺序固定）**

1. **规则层**：`keyword_rules`（约 20 组关键词，可配置在 `prompts/rules.json`）+ 正则槽位抽取 + 同义词归一化（如“三季报”→`Q3`、“营收”→`revenue`）。命中高置信关键词且槽位齐全 → 直接定意图（`rule_hit=True`），跳过 LLM 节省成本。
2. **query 改写层**：口语→可检索；补全完整语境（把上一轮 slots 合并进当前槽位，形成“完整 query”，见考点“真正拿去检索的是改写后的完整 query”）。
3. **LLM 分类层**：`deepseek-flash` + JSON Schema 输出 `{intent, slots: {...}, confidence: 0~1, need_clarify: bool, reason}`；`temperature=0`；用 `Pydantic` 校验枚举合法性（非法 → 视为 `unknown`）。
4. **后置校验层**：`confidence ≥ 0.75` 且必需槽位齐全 → 路由；否则 `need_clarify=true` → `clarify` 节点生成澄清问题（例如“请问您指的是哪家公司？报告期是 2026Q3 吗？”），等下一轮补齐（合并 slots 后再判定）。连续 2 次仍不明确 → 兜底话术并给出可选项。

**路由规则（确定性）**

- `metric_lookup` → 结果缓存 → SQLite 精确直出；
- 复杂意图 → supervisor 拆任务 → 并行节点（按 intent 决定是否需要 `financial_agent` / `sentiment_agent` / 都调）；
- `advice_request` → 不做买卖建议：先输出合规声明，再用客观数据（指标+舆情）呈现，不给结论性买卖判断；
- `chitchat` → 固定话术，不进工具；
- `out_of_scope` → 礼貌拒答 + 提示可问范围；
- `unknown` → `clarify` 或降级到 `comprehensive_analysis` 但必需槽位（stock_code）必须通过澄清补齐。

**缓存（对应“简单意图直接回复/缓存”）**

- L1 结果缓存：`hash(user_id + normalized_query + slots)` → 最近一次结果（TTL 5min，命中返回 SSE `trace.source="cache"`）；
- L2 静态指标缓存：常用指标查询（SQLite 结果）TTL 10min；
- 不缓存：涉及 HITL 中断后的续跑结果、`advice_request` 的合规话术（话术本身固定可直接缓存）。
