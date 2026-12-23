# S4 · 意图识别、记忆与上下文工程

> 状态：⬜ ｜ 对应代码：`prompts/`、`agents/prompts.py`、`agents/intents.py`、`agents/memory.py`、`agents/context.py`、`agents/nodes.py`（router / clarify / fixed*reply）
> 契约：`contracts.md` §5.1/§5.2（messages / memory*\* / user_memory）、§7.1、§八（`COMPARE_MAX_STOCKS`、token 预算）、红线 9/11
> 必学目录：「S4 · Prompt、意图、记忆与上下文」 ｜ 任务：`TASKS.md` → S4

---

## 1. 这个阶段要证明什么

用户的输入是口语的、不完整的、跨多轮的。你能把它变成"确定的意图 + 完整的槽位"，并在多轮对话里控制上下文的长度和成本。

## 2. 开工前先看

| 题                                                                                                                                                                                           | 看什么                                      |
| -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------- |
| [02 Q27](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/02-prompt-engineering/README.md#q27-什么是-query-rewriting查询改写常见策略有哪些如何提高检索准确率)                | Query 改写，对应意图第 2 层                 |
| [02 Q11](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/02-prompt-engineering/README.md#q11-如何写-system-prompt-让-agent-更稳定必须包含哪些要素)                          | System Prompt 要素，对应 `prompts/`         |
| [05 Q8](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/05-ai-agent-basics/README.md#q8-agent-的-memory-怎么设计)                                                           | 记忆设计，对应 `memory.py`                  |
| [05 Q44](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/05-ai-agent-basics/README.md#q44-agent-上下文管理有没有系统性框架writeselectcompressisolate-四象限是什么2026-高频) | 上下文四象限，对应 `context.py`             |
| [02 Q15](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/02-prompt-engineering/README.md#q15-prompt-caching提示词缓存是什么如何判断它是否真的省钱)                          | Prompt Caching，对应 prefix_hash 和命中计量 |

## 3. 设计

### §4.1 意图识别与路由（`agents/intents.py` + `nodes.router`）

**意图枚举（8 个 + 兜底）**

| intent                   | 说明                                       | 典型 query               | 必需槽位                  |
| ------------------------ | ------------------------------------------ | ------------------------ | ------------------------- |
| `metric_lookup`          | 单指标精确查询（含同比 / 环比）            | "茅台 2026Q3 营收多少"   | stock_code, report_period |
| `fundamental_analysis`   | 财报 / 基本面分析                          | "分析一下宁德时代三季报" | stock_code, report_period |
| `sentiment_analysis`     | 舆情 / 异动                                | "宁德时代最近有什么利空" | stock_code, time_range    |
| `comprehensive_analysis` | 综合报告（默认）                           | "帮我看看茅台现在怎么样" | stock_code                |
| `compare`                | 多标的对比（2 至 `COMPARE_MAX_STOCKS` 只） | "茅台和宁德时代对比一下" | stock_codes(2–3)          |
| `advice_request`         | 买卖 / 涨跌预测                            | "茅台能买吗"             | stock_code                |
| `chitchat`               | 闲聊                                       | "你好"                   | -                         |
| `out_of_scope`           | 非金融                                     | "帮我写首诗"             | -                         |
| `unknown`                | 置信度不足或参数不合法                     | 歧义表达、"12345X"       | -                         |

**四层识别（顺序固定）**

1. **规则层**：`prompts/rules.json`（约 20 组关键词）+ 正则槽位抽取 + 同义词归一（"三季报" → Q3、"营收" → revenue、"同比" → yoy）。高置信且槽位齐全 → 直接定意图（`state.rule_hit=True`），跳过 LLM。
2. **改写层**：口语 → 可检索；公司简称 / 别名来自同步的 `stocks` 表（股票池外的公司提示"暂不支持"）；把 `pending_slots` 和上一轮槽位合并进当前 query。
3. **LLM 分类层**：flash + `complete_json` 输出 `{intent, slots, confidence, need_clarify, reason}`，temperature 0；非法枚举视为 `unknown`。
4. **后置校验**：先按下表补默认值；`confidence ≥ 0.75` 且必需槽位齐全 → 路由；否则 clarify。股票代码格式不合法（如 "12345X"）→ `unknown` → clarify，提示代码格式并追问，不查库。

**槽位默认值（在后置校验前补齐，补了默认值的写入 `state.slot_defaults`，回答里必须注明）**

| 槽位                                         | 用户没说时                            | 回答里的提示                  |
| -------------------------------------------- | ------------------------------------- | ----------------------------- |
| `report_period`                              | 库中该股票最新一期                    | "以下基于 2026Q3（最新一期）" |
| `report_period` 只说季度没说年份（"三季报"） | 库中该股票最近的那个季度（最近的 Q3） | "以下基于 2026Q3"             |
| `time_range`                                 | `7d`（"最近""近期"也按 7 天）         | "以下为近 7 天的新闻"         |
| `stock_code`                                 | **不补默认值**，必须澄清              | —                             |

所以"帮我看看茅台现在怎么样"不需要追问，直接按最新一期分析；"分析一下三季报"缺股票代码，才走 clarify。`compare` 超过 `COMPARE_MAX_STOCKS` 只 → clarify，请用户缩小到 3 只以内。

**多轮澄清**：clarify 结束本轮时把未补齐的槽位存入 `pending_slots`、`clarify_count += 1`（checkpointer 按 thread 保存），然后经 `finalize` 写入 `messages`。下一轮用户只回"茅台"，router 合并后再判定。`clarify_count ≥ 2` → 兜底话术 + 可选项。

**路由**：`metric_lookup` → 缓存 → SQLite 直出；复杂意图 → supervisor；`advice_request` → `advice_mode=true` 进入 supervisor 按综合分析取数据，Chief 用合规模板（只给客观数据和风险提示，不给买卖结论），同时 `advice_followups += 1`（S6 风控用）；`chitchat` → `fixed_reply` 问候话术；`out_of_scope` → `fixed_reply` 礼貌拒答 + 可问范围；`unknown` → clarify。

**阈值来源**：0.75 目前是经验值。S7 用 golden 集画"阈值 vs 准确率 / 澄清率"后再定，面试时如实说"先拍、再用数据校准"。

**缓存**：L1 结果缓存 `hash(user_id + normalized_query + slots)` TTL 5min（命中 `trace.source="缓存"`）；L2 指标缓存 TTL 10min；HITL 续跑结果不缓存。

### §4.2 记忆系统（`agents/memory.py`）

| 层       | 存储                                             | 内容                                   | 写入时机                       | 读取策略                     |
| -------- | ------------------------------------------------ | -------------------------------------- | ------------------------------ | ---------------------------- |
| 短期原文 | `messages`                                       | 最近 5 轮                              | 每轮结束（`finalize`）         | 每轮加载                     |
| 短期摘要 | `memory_summary` + `user_memory`（kind=summary） | 更早历史的结构化摘要                   | 超过 5 轮滚动压缩              | 超过 5 轮时读摘要            |
| 长期画像 | `memory_profile`（JSON）                         | 风险偏好、关注行业、持仓周期、稳定事实 | 检测到稳定事实                 | 复杂意图必读（≤ 300 tokens） |
| 长期向量 | `user_memory`（kind=fact，按 user_id 过滤）      | 偏好 / 事实原文                        | 与画像同步，相似度 > 0.92 跳过 | 复杂意图召回 Top3（≥ 0.5）   |

**写入判断（时效性 + 可靠性）**：含"偏好 / 风险承受 / 持仓 / 一直 / 只买"等 → 候选长期；含"今天 / 现在 / 最近 / 刚才" → 只算短期。二次判断用 `complete_json`（S2 §1.4 的 `memory_extract`）抽 `{is_long_term, kind, fact, reliability}`，`reliability ≥ 0.7` 才写；Mock 模式用规则。写入走 `asyncio.create_task`，失败只记 trace。所有读写带 `user_id`（红线 9）。

**压缩**：第 6 轮以前的对话交给 flash（`summary_compress`）输出 `{key_points, conclusions, open_questions}`（≤ 200 字）写 `memory_summary`；原消息标 `compressed=true` 保留审计；摘要重新向量化写 `user_memory`。

### §4.3 上下文工程与 Prompt Cache（`agents/prompts.py`、`agents/context.py`）

**组装顺序（固定，只追加）**

```
[静态前缀 1] system prompt（按节点固定，带 prompt_id + version）
[静态前缀 2] 工具 Schema（完整、按 name 排序）
            ↑ 一个版本内绝不改写（保 Prompt Cache）
[稳定上下文] 长期画像 profile
[稳定上下文] 历史摘要 summary
[动态上下文] 最近 5 轮
[动态上下文] 本轮证据（<evidence trust="untrusted"> 包裹，见 S6）
[动态上下文] 当前 query
```

- `prefix_hash = sha256(system_prompt + tool_schemas)` 写进每个节点的 trace；改 prompt 必须 bump version 并跑 `run_eval`。
- **禁止把本轮变量拼进 system prompt**（日期、user_id、检索片段都放动态区）。
- 工具裁剪在执行层做，不在提示词层做（红线 11）。
- `prompts/` 目录统一放 `rules.json`、`blacklist.json`、`disclaimer.txt`、`risk_rules.json`（S6）、`<node>.system.md`（文件头写 `prompt_id`、`version`）。

**Token 预算**

两层预算，不要混用：

- **单次调用**：`MAX_CONTEXT_TOKENS=6000`，限制每一次发给模型的上下文，按下表裁剪。
- **单次请求**：`MAX_REQUEST_TOKENS=30000`，限制一次请求里所有模型调用（路由、ReAct 每一步、舆情打标、chief、Reflection、重写）的合计；接近上限时停止 ReAct、直接用已有证据汇总，标 `degraded`（S3 §3.7）。

单次调用的分区预算（`MAX_CONTEXT_TOKENS=6000`）：

| 区块                        | 预算 | 超预算处理                |
| --------------------------- | ---- | ------------------------- |
| system prompt + 工具 Schema | 2000 | 不裁                      |
| profile + summary           | 600  | 先裁 summary 到 200       |
| 最近 5 轮                   | 1000 | 裁到最近 3 轮             |
| 证据                        | 2000 | 保留得分最高 Top5，再截断 |
| 当前 query                  | 100  | -                         |

```python
def build_messages(node: str, state: GraphState, *, budget: TokenBudget) -> tuple[list[dict], ContextReport]
# ContextReport：各区块 token 数、被裁剪的区块、prefix_hash，写进 trace
```

token 先用"字符数 × 系数"估算，误差写进 README 已知不足。

### 3.1 接口补齐

`POST /api/threads`、`GET /api/threads/{thread_id}/messages`（分页、归属校验）。

### 3.2 本阶段的评测口径

S4 收尾跑 `run_eval --stage S4`：g05–g08b、g02–g04 的 `min_stage` 是 S4，但 `full_from` 是 S5 / S6，所以本阶段只检查意图和槽位（`S7-eval.md §10.1`），不检查工具轨迹；g06、g07、g11 检查全部断言。

## 4. 任务

`TASKS.md` → S4：T4-01…T4-06。

## 5. 验收问题

- "分析一下三季报" → 追问哪家公司 → 回"茅台" → 能否合并成 600519 / 最近的 Q3？
- "茅台怎么样"是否不追问、直接按最新一期回答，并注明用的是哪一期？"宁德时代最近有什么利空"是否按 7 天并注明？
- "查询 12345X 的财报"是否提示代码格式并追问，而且没有查库？
- 四只股票一起对比，是否要求缩小到 3 只以内？
- 连续两次答非所问，第三轮是否给兜底选项？
- "我只做 A 股，风险偏好低"写入长期记忆了吗？"我今天想看看茅台"没写入吗？
- 同一会话两轮请求，chief 的 `prefix_hash` 相同吗？live 下第二轮缓存命中 token 是否大于 0？
- 第 7 轮对话时，上下文是 5 轮原文 + 摘要吗？token 在预算内吗？
- 用户 B 能读到用户 A 的记忆或会话吗？

## 6. 讲清楚

1. 意图识别为什么分四层？哪层最省钱、哪层最准？
2. 置信度不够怎么办？澄清了还不清楚怎么办？哪些槽位可以补默认值，哪些不行？
3. 长期和短期记忆怎么区分？什么信息不该记？
4. 上下文怎么组装才能命中 Prompt Cache？为什么不能在 system prompt 里写今天的日期？
5. 单次调用和单次请求的 token 预算有什么区别？超预算时先裁什么？
