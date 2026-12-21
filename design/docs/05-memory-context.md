# §4.2–4.3 ｜ 记忆系统与上下文工程（Prompt Cache）

> **原章节**：§4.2–4.3 ｜ **实现窗口**：W3 ｜ **对应代码**：`agents/memory.py`、`agents/prompts.py`、`core/tracing.py`
> **依赖**：01-architecture.md、13-data-model.md ｜ **被依赖**：02-flow.md、03-graph.md ｜ **对应面试考点**：3
> **返回**：[文档地图](../README.md)

---

### 4.2 记忆系统（`agents/memory.py`）

**分层**

| 层 | 存储 | 内容 | 写入时机 | 读取策略 |
| --- | --- | --- | --- | --- |
| 短期原文 | `messages` 表（thread_id, role, content, created_at, tokens） | 最近 5 轮完整对话 | 每轮结束 | 每轮加载最近 5 轮原文 |
| 短期摘要 | `memory_summary` 表 + 向量入 `user_memory`（kind=`summary`） | 被截断的更早历史压缩成结构化摘要（要点/结论/待办） | 超过 5 轮时触发压缩（滚动摘要），同步向量化 | 超过 5 轮时读该 thread 摘要；细节不足时语义检索 `summary` 片段 |
| 长期画像 | `memory_profile` 表（结构化 JSON） | 风险偏好、关注行业、持仓周期、投资风格、稳定事实（如“只做 A 股”“不接受高风险”） | 检测到“稳定事实”时写入/更新 | 每次复杂意图必读（精简，≤300 tokens） |
| 长期记忆向量 | `user_memory`（kind=`fact`，按 user_id 过滤） | 长期偏好/事实的原文片段 | 与 profile 同步写入，做 embedding 去重（相似度>0.92 跳过） | 复杂意图按需召回 Top3（得分阈值 ≥0.5），简单查询不召回 |

**长期/短期写入判断（对应考点“时效性 + 可靠性”）**

- 规则：含“我(的)…偏好/风险承受/持仓/习惯/长期/一直/只买”等 + 稳定表述 → 候选长期记忆；含“今天/现在/最近/这周/刚才” → 短期（不写长期）。
- 二次判断：`deepseek-flash` 抽取 `{is_long_term: bool, kind: profile|fact|summary, fact: str, reliability: 0~1}`（JSON Schema 校验）；`is_long_term && reliability ≥ 0.7` 才写长期；写入前查重（同 user_id + embedding 相似度 > 0.92 跳过/更新）。
- 所有长期读写必须带 `user_id` 过滤（数据隔离）。

**压缩策略（对应“上下文压缩/滑动窗口”）**

- 窗口：最近 5 轮原文；
- 压缩：触发时把第 6 轮以前的对话喂给 `deepseek-flash`，输出固定 JSON：`{key_points: [], conclusions: [], open_questions: []}`（≤200 字）→ 写 `memory_summary`；原消息不删除但标记 `compressed=true`（保留审计）；
- 压缩后重新 embedding 写入 `user_memory`（kind=summary）；
- 每轮加载 token 预算控制：summary ≤ 300 tokens，profile ≤ 300 tokens，近期原文 ≤ 1000 tokens。


### 4.3 上下文工程与 Prompt Cache（`agents/prompts.py` + `core/tracing.py` 记录 prefix_hash）

**组装顺序（严格固定，只为“追加”而设计）**

```
[静态前缀 1] system prompt（按节点角色固定，带版本字段，例：prompt_id=chief_analyst.system, version=3）
[静态前缀 2] 工具 Schema 列表（完整、固定顺序、按 name 排序；全部 4–6 个工具静态暴露）
                   ↓ 以上两项在一次会话/一个版本内绝不改写（保 Prompt Cache 命中）
[稳定上下文] 用户长期偏好 profile（结构化、简短）
[稳定上下文] 历史摘要 summary
[动态上下文] 最近 5 轮对话
[动态上下文] 本轮 RAG/工具 evidence（带 citation id）
[动态上下文] 当前 query
```

- 约束 1：`system prompt` 与工具 Schema 版本号写进 `trace` 事件（`prefix_hash = sha256(system_prompt + tool_schemas)`），便于观测/回归；任何修改都需 bump version 并跑 golden 评测。
- 约束 2：**禁止把“本轮变量”拼进系统提示词**（例如本轮日期、user_id、检索片段都必须放在 system prompt 之后的动态区）；避免重演“改一个词导致前缀缓存全失效”。
- 约束 3：**工具裁剪在执行层做，不在提示词层做**——模型可见的工具 Schema 列表保持静态（Demo 只有 4–6 个工具，全量暴露可接受）；意图路由后由 `SafeToolExecutor` 的 `allowed_tools[intent]` 做执行期白名单校验（“按场景只开放相关工具”的效果仍然达成，但不破坏前缀稳定性）。
  - 若未来工具数 > 20：升级为 **Tool Search**（见 §十二）——“工具发现”本身作为一个静态工具暴露，system prompt/工具列表仍不变。

**Token 预算表（`MAX_CONTEXT_TOKENS=6000`，超预算按顺序裁剪）**

| 区块 | 预算 | 超预算处理 |
| --- | --- | --- |
| system prompt + 工具 Schema | 2000 | 不裁（版本优化时精简） |
| profile + summary | 600 | 先裁 summary 至 200 |
| 最近 5 轮 | 1000 | 先裁到最近 3 轮 |
| RAG/工具 evidence | 2000 | 保留得分最高 Top5；更多则截断文本 |
| 当前 query | 100 | - |
