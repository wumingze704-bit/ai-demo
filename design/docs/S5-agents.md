# S5 · 多 Agent：Supervisor、ReAct 工具循环、并行与扇出

> 状态：⬜ ｜ 对应代码：`agents/react.py`、`agents/nodes.py`（supervisor / financial_agent / sentiment_agent / evidence_check）、`agents/graph.py`
> 契约：`contracts.md` §7.2（trace 的 step / tool）、§八（预算、`COMPARE_MAX_STOCKS`、`EVIDENCE_COMPRESS`）、红线 4/5/11/12
> 必学目录：「S5 · Agent 与多 Agent」 ｜ 任务：`TASKS.md` → S5

---

## 1. 这个阶段要证明什么

你能讲清 **Workflow 和 Agent 的区别，并且两种都做过**：

- `financial_agent`：模型自己决定调哪些工具、调几次（有界 ReAct 循环）；
- `sentiment_agent`：步骤固定（调工具 → 打标 → 汇总），不需要模型做决定。

再加上多 Agent 的并行、扇出和防链式幻觉。

## 2. 开工前先看

| 题                                                                                                                                                                                                            | 看什么                                                |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------- |
| [05 Q2](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/05-ai-agent-basics/README.md#q2-react-模式是什么完整流程是什么)                                                                      | ReAct 流程                                            |
| [22 Q3](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/22-agent-planning-reflection/README.md#q3-react-模式的核心原理是什么它的三个致命缺陷是什么)                                          | ReAct 的缺陷，循环上限的依据                          |
| [05 Q29](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/05-ai-agent-basics/README.md#q29-workflowagent-和-tools-三者的区别与联系是什么)                                                     | Workflow、Agent、Tools 的区别                         |
| [05 Q51](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/05-ai-agent-basics/README.md#q51-orchestrator-worker-多agent架构模式是什么为什么它是-2026-年落地最广泛的-multi-agent-架构2026-高频) | Orchestrator-Worker，就是本项目的 supervisor + worker |
| [05 Q4](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/05-ai-agent-basics/README.md#q4-如何防止-agent-进入死循环)                                                                           | 防死循环                                              |

## 3. 设计

### 3.1 图（在 S3 / S4 基础上增加）

```
router ─(复杂意图)→ supervisor ─┬→ financial_agent ×N（compare 时按 stock_code 用 Send 扇出，N ≤ 3）
                                └→ sentiment_agent（需要时）
                     ↓（同一 superstep 汇合）
               evidence_check ─┬─(某分支失败且未重试)→ Send 回该分支（重跑 1 次）
                               └→ chief（本阶段先用简单汇总，S6 换成 risk_check → chief → harness）
```

### 3.2 supervisor：确定性规划

| intent                                  | tasks                                                                                          |
| --------------------------------------- | ---------------------------------------------------------------------------------------------- |
| fundamental_analysis                    | financial                                                                                      |
| sentiment_analysis                      | sentiment                                                                                      |
| comprehensive_analysis / advice_request | financial + sentiment                                                                          |
| compare                                 | financial × 每个 stock_code（超过 `COMPARE_MAX_STOCKS` 时在 S4 已走澄清，supervisor 不会收到） |

不用 LLM 规划的理由：意图只有 8 类，任务组合固定，用模型规划只会增加延迟和不确定性。面试可讲"什么时候需要 Plan-and-Execute 的动态规划，什么时候查表就够"。

### 3.3 financial_agent：有界 ReAct 循环（`agents/react.py`）

```
budget = config["configurable"]["request_budget"].branch()     # 分支预算：工具 ≤ 5；共享请求级 15 次 / 30000 token
messages = [system(静态), 任务描述 + 槽位]
for step in range(MAX_STEPS = 5):
    resp = llm.complete("tool_args", messages, tools=全部工具 schema)      # 工具列表静态（红线 11）
    if not resp.tool_calls: break                                          # 模型认为证据够了
    for call in resp.tool_calls:
        if (call.name, hash(参数)) 已出现过: 记 loop_detected，结束循环     # 重复调用检测
        result = executor.execute(call.name, call.arguments_raw, intent=intent, budget=budget)  # 白名单在这里拦
        messages += [assistant(tool_call), tool(<evidence trust="untrusted">result envelope</evidence>)]  # 失败也回给模型
证据 = 压缩（EVIDENCE_COMPRESS=1 时，flash 把每个检索 chunk 压成 1–2 句证据句，保留 citation id）
结论 = llm.complete_json("react_conclusion", messages + 证据 + [要求输出结论], FinancialClaims)
```

- `FinancialClaims = {claims: [{text, evidence_ids, numeric_evidence}], confidence}`：每条结论必须挂证据 id，数字必须来自工具结果（防链式幻觉，红线 4）。分支把检索引用追加到 `raw_citations`，把结论写到 `financial_evidence[stock_code]`。
- 工具结果一律以 `<evidence trust="untrusted">` 包裹回给模型（红线 12），证据中的文字不能改变循环目标。
- 每一步写 trace（`step`、`tool`、`status`、`latency_ms`）并累加 `react_steps`。
- **4 个终止条件**：模型不再调工具 / 达到 5 步 / 预算耗尽（分支工具 ≤ 5、请求工具 ≤ 15、请求 token ≤ `MAX_REQUEST_TOKENS`，或请求剩余时间不足 3s，任一都算）/ 重复调用。每个都要有单测。
- **预算怎么分**：一次请求一个请求级预算（S3 §3.7）；每个分支（每个 `financial_agent`、`sentiment_agent`）领一个分支预算。`compare` 扇出 3 只股票时，3 个分支共享请求级的 15 次，先用完的分支不影响已经拿到的证据。
- **兜底**：无模型或模型连续失败 → 确定性路径（`query_financial_db` → `calculate_metric` → 必要时 `search_financial_docs`），**只调用当前意图白名单内的工具**（例如 `compare` 不调 search），结果标 `degraded`。Mock 模式下默认用 Mock LLM 的脚本化 tool_calls 测试循环本身。

### 3.4 sentiment_agent：固定流程

`fetch_market_sentiment`（真实新闻 + 行情）→ flash 逐条打标（`complete_json`：`{label: 利好|利空|中性, risk_flags: [...], reason}`，无模型时用关键词规则）→ 汇总写 `sentiment_evidence = {items, quote, sources, data_time, confidence}`。

- 新闻是外部不可信文本：以 `<evidence trust="untrusted">` 包裹后才交给模型（红线 12），入库同步的新闻同样过 T1-12 扫描。
- 新闻会变：回答里必须带 `data_time`（新闻抓取时间 / 行情时间），前端展示。
- 接口失败：回退最近一次同步的新闻，`degraded=true`。

### 3.5 并行与扇出

- financial 和 sentiment 是互不依赖的并行分支；`compare` 用 `Send` 为每个标的各起一个 `financial_agent`。
- 两个 agent 都是单个节点（循环在节点内部），所以在同一个 superstep 完成，汇合到 `evidence_check` 时只执行一次（S3 §3.2）。
- 并行写入靠 S3 §3.1 的 reducer 合并：`financial_evidence` 按 `stock_code` 合并，`raw_citations` / `react_steps` / `errors` 追加，`usage` 相加，`degraded` 取或。
- 单个分支失败不拖垮整体：该分支写 `errors` + `degraded`，其它分支照常汇合。

### 3.6 evidence_check

- 检查：schema 合法、数字来自工具结果、citation 存在、置信度 ≥ 阈值。
- 某个分支不合格且 `evidence_retry[branch_key]` 为 0 → 用 `Send` 把该分支重跑 1 次（`evidence_retry` 记 1）；已经重试过 → 标 `degraded` 继续。
- 汇总写 `evidence`，不把脏数据交给 chief。

### 3.7 多 Agent 的代价（写进 README 取舍）

协调成本、信息损耗、token 成本、延迟、调试难。缓解：确定性状态图 + 强 schema + 并行边 + 两层预算 + trace 轨迹；用 S7 的 E1 实验给出数据。

## 4. 任务

`TASKS.md` → S5：T5-01…T5-06。

## 5. 验收问题

- "分析宁德时代三季报"：trace 里能看到模型依次调用了哪些工具吗？
- Mock 模型一直调同一个工具，循环是否在第一次重复时停止？
- 让 `query_financial_db` 超时，模型收到错误后是换工具还是结束？最终结果标 `degraded` 了吗？
- 模型要调 `fetch_market_sentiment`，但当前意图白名单没有它，是否被拒绝并记录 `tool_denied`？
- "茅台和宁德时代对比"：两个标的是否各有一份 evidence？三只股票对比时，请求级工具次数是否不超过 15？
- 舆情分支报错时，财报分支的结果还在吗？evidence_check 是否只执行了一次（重跑分支除外）？
- 并行总耗时是否明显小于两个分支相加？

## 6. 讲清楚

1. 为什么财报用 ReAct、舆情用固定流程？什么场景该从 Agent 退回 Workflow？
2. ReAct 循环怎么防死循环？你设了哪几个终止条件？
3. 工具列表为什么全量暴露给模型，却在执行层做白名单？
4. 多 Agent 的代价是什么？什么是链式幻觉，你怎么挡？
5. supervisor 为什么不用 LLM 规划？并行分支怎么汇合、怎么合并状态？
