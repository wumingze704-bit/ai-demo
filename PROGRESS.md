# 📌 进度文档 · stock-agent-demo

> 由 AI 在每次涉及本工程的对话中自动读取 / 更新。开工顺序见 `design/README.md §5`（本文件 → `TASKS.md` 当前阶段 → 阶段设计文档 → `contracts.md`）。
> 本文件只放：状态、停点、下一步、决策与实现口径、踩坑、最近一次验证、未决问题、最近的变更。文件清单与函数签名在 `HANDOVER.md`，任务勾选在 `TASKS.md`。

- 最后更新：2026-12-23（**S1 收尾完成**：T1-10 / T1-11 / T1-13 完成，S1 全部 T1-01…T1-13 勾完）
- **当前阶段**：**S0 ✅、S1 ✅**（T1-01…T1-13 全部完成）；S2 主体完成（T2-09…T2-13 待做）。
- **下一步**：T2-09（Function Calling + 请求级预算 + `fetch_market_sentiment` 接 `market_data/` + 缓存 300s/30s）→ T2-10 → T2-11 → T2-12 → T2-13 → S3（T3-01 起）。

---

## 1. 阶段状态（来自 `design/README.md §2`）

| 阶段 | 内容                                     | 状态                                                            |
| ---- | ---------------------------------------- | --------------------------------------------------------------- |
| S0   | 目标、架构、技术选型、脚手架             | ✅（T0-01…T0-09 全部完成）                                      |
| S1   | 数据接入与 RAG                           | ✅ T1-01…T1-13 全部完成（真实 fixture 集 + 同步脚本 + 定期报告入库 + 入库扫描 + 检索消融）        |
| S2   | LLM 调用、工具、护栏、稳定性、幂等、追踪 | ✅ 主体完成；T2-09…T2-13 待做                                   |
| S3   | 端到端流程与最小纵向链路                 | ⬜                                                              |
| S4   | 意图、记忆、上下文                       | ⬜                                                              |
| S5   | Supervisor、ReAct、并行与扇出            | ⬜                                                              |
| S6   | Harness、HITL、安全                      | ⬜                                                              |
| S7   | 评测                                     | ⬜                                                              |
| S8   | MCP、部署、可观测                        | ⬜                                                              |
| S9   | 前端与面试材料                           | ⬜                                                              |

图例：⬜ 未开始 ｜ 🟡 进行中 ｜ ✅ 完成 ｜ ⏸ 暂停

## 2. 上次停点

- **正在做**：无（S1 已收尾）。
- **已完成**：T0-01…T0-09、**T1-01…T1-13**、T2-01…T2-08（详见 `HANDOVER.md`）。
- **S1 收尾这一轮新增**：`seed_data.py` 改造成 fixture 构建器（`build_fixture_db` + `sample_company/sample_metrics`，删掉虚构数字与 `sentiment_mock.json`）；`fetch_market_sentiment` 改读 `news_items`（T2-09 再接实时拉取 + 缓存）；`ingest_file(section_filter=True)` 接章节截取；解析器认章级标题（`第X节/第X章`）且章节截取只在章级边界开关（真 PDF 从 3 chunk → **25 chunk**）；`evals/retrieval_cases.jsonl`（20 条）+ `evals/retrieval_eval.py`（四组消融 + `--calibrate`），README 写入消融表。
- **下一步**：T2-09（见 §3）。
- **设计侧**：2026-12-21 完成重组（S0–S9 + `contracts.md`）、真实数据切换、模型定名、两轮评审修正（决策 D20–D38）；代码尚未按新设计修改，现有代码与设计的差距列在 `HANDOVER.md`「与设计不一致的现状」。

## 3. 下一步

| 优先级       | 事项（`TASKS.md`）                                              | 依据                                           |
| ------------ | --------------------------------------------------------------- | ---------------------------------------------- |
| P0           | T2-09 Function Calling + 请求级预算 + 舆情接 `market_data/`     | `S2-infra.md §3.1、§4.5`、`contracts.md §5.1`  |
| P0           | T2-10 流式；T2-13 Mock LLM                                      | `S2-infra.md §3.2、§3.5`                       |
| P0           | S3 最小纵向链路（T3-01…T3-06）                                  | `S3-vertical-slice.md`                         |
| P1           | T2-11 `complete_json`、T2-12 缓存命中 token 计量                | `S2-infra.md §3.3、§3.4`                       |
| P2           | S4 → S9                                                         | 各阶段文档                                     |

---

## 4. 关键决策与实现口径（不要推翻；改动先走 `design/README.md §4`）

### 4.1 工程约束

- **设计依据**：只以 `design/docs/` 为准（阶段文档 + `contracts.md`）；契约逐字对齐（表名列名、字段、事件 type、错误码、环境变量名），红线见 `contracts.md §九`。`design/txt/`、`design.full.md` 是派生副本，不作依据。
- **设计问题先报告**：写 `reports/design-issues.md` 并在对话里汇报，用户确认后才改 `design/docs/`。`reports/` 不进 git，结论同步写到本节。
- **技术选型已定**：后端只用 FastAPI；LLM 只用 DeepSeek 官方 API 的 `deepseek-flash`（当前 V4.1 Flash）/ `deepseek-v4-pro`（V4 Pro），直接 httpx 调官方接口，不经第三方中转、不引入 openai SDK。
- **作用域**：只写本仓库；仓库外的学习资料（`ai-interview-guide-main/`，含必学目录）允许只读，用户明确要求时才改。
- **代码注释规范（强制）**：模块 / 类 / 函数 docstring 写用途、契约或红线依据、失败降级；关键分支、魔法数、正则、SQL、超时重试、幂等、缓存写"为什么"；测试注释写验证哪条契约；禁止复述代码、死代码、无原因 TODO。
- **git**：分支 `develop`（远端 `origin/develop`）；`design/`、`TASKS.md`、`PROGRESS.md` 已入 git；`.env`、`*.pem`、`*.sqlite`、`data/qdrant/`、`.clinerules/`、`reports/` 被忽略（T1-10 再补 `data/filings/`、`data/snapshots/`、`design/txt/`、fixture 生成物）。
- **Qdrant 服务器信息**：全部用占位符；真实值只放本地 `.env`。

### 4.2 已定案的设计问题

- DI-001：`search_financial_docs(query, stock_code?, report_period?, top_k=5)`，`stock_code` 有值必带，缺省不强行过滤，槽位不齐先 clarify。
- DI-002：golden 用例的股票以 fixture 集为准（已被 D18 取代）。
- DI-003：`RERANK_MODE` / `QDRANT_MODE` 默认 `local`；`config.py` 保留含 `|` 的占位写法容错。
- DI-004：`guardrail_blocked` 不带 `partial`（`StreamGuard.partial` 只作内部属性）。
- DI-005：提示词与词表统一放 `backend/app/prompts/`，`app/guardrail/` 兼容路径在 T4-01 删除。
- 2026-12-21 两轮评审结论：见 `design/README.md §3` 决策 D20–D38。

### 4.3 S0 口径

- `Settings` 字段名 = 契约 §八 变量名小写；密钥 `SecretStr`（repr / 日志 / `safe_summary` 不露明文）；必填 = `DEEPSEEK_API_KEY` / `DEEPSEEK_API_BASE_URL` / `EMBEDDING_API_URL` / `EMBEDDING_API_KEY`，`RERANK_MODE=api` 追加 rerank 三项，`QDRANT_MODE=remote` 追加 `QDRANT_URL` / `QDRANT_API_KEY`；占位符（空 / `<...>` / `set-me`）视为缺失；`get_settings()` lru_cache 单例，无真实 `.env` 时抛 `SettingsError`（预期）。
- `seed_data.py` 优先执行 `db/schema.sql`；**现状**是生成虚构的 2 家公司 × 2 期数据和 `sentiment_mock.json`，T1-10 改为由 fixture 集构建测试库。

### 4.4 S1 口径（RAG）

- **schema**：`documents` 主键 `(doc_id, version)`；`trace_events` 含 `payload_summary`；`rag_documents.chunk_id` 唯一索引；`approvals.status` 不加 CHECK。
- **只读连接**：`connect_readonly` = `file:<abs>?mode=ro` + `PRAGMA query_only=ON`；写操作一律 `connect_write`；`query_financial_db` 只用 4 个固定 SQL 模板 + `?` 占位，`metric_key` 白名单 `^[a-z][a-z0-9_]{0,63}$`。
- **向量库**：qdrant-client 1.20 用 `query_points`（无 `search()`）；`stock_code / report_period / doc_id` KEYWORD 索引，`active` 用 BOOL 索引；两集合 `ScalarQuantization(INT8, quantile=0.99, always_ram=True)`；local 模式 payload 索引只告警。
- **解析**：`normalize_text` 只把全角字母 / 数字 / `．％＋－` 转半角（不用 NFKC）；表格 XML 严格按红线 3；xlsx 取叶子表头后的连续数值行；pdf 用 `find_tables` + `outside_bbox` 扣表格，正文按句末标点合并折行。
- **切分**：正文 400–800 字、overlap 默认 100（只允许 80–120）；表格整表一 chunk；小 chunk 与下一块合并（≤ 800）；半句 / 空表 → 与下一块合并（≤ 2 次）。
- **入库**：`chunk_id = "{doc_id}:v{version}:{index:03d}"`；同 task_id → `skipped_duplicate`；同 doc_id 内容未变 → `skipped_duplicate`；内容变化 → `version+1`，旧版本三处都置 inactive。T1-11 起 `doc_id = sha1(来源 + 公告 id 或文件名)`。
- **embedding**：无 API 或调用失败时用本地确定性哈希向量（blake2b，中文二元组 + 英文词）→ `degraded=True`。
- **BM25**：用 `BM25Plus`；分词 = 英文 / 数字词 + 中文二元组；`get_top_n` 过滤 `score>0`。
- **rerank / retriever**：本地启发式 `0.6 * (s/(s+0.8)) + 0.4 * clamp01(cosine)`，只有一路分数时直接用该路；`BM25_HALF=0.8` 与阈值 `0.35` 按 seed 语料标定，T1-13 重新标定；Top 3–5；无依据 → `rag_hit=false` + `"知识库未找到相关依据（已降级）"`；`debug.degraded_reasons` 记降级原因。

### 4.5 S2 口径（基础设施）

- **DeepSeek 调用形态**：`POST {DEEPSEEK_API_BASE_URL}/chat/completions`（已带路径则不重复拼），`Authorization: Bearer {key}`；`LLMRouter` 的 `transport` / `sleep` 可注入。
- **LLM 超时与重试**：节点超时为上限，`LLM_TIMEOUT_S` 只能收紧（取 min），T2-10 起再与请求剩余时间取 min；主模型重试 `LLM_MAX_RETRIES`（2），pro 失败切 flash 再试 1 次；退避 `base * 2^n`；失败返回 `ok=False, degraded=True` 不抛异常。
- **计量与脱敏**：每次调用写一条 trace（不落 prompt 原文）；错误摘要经 `redact_text`。
- **tracing**：`payload_summary` = `{hash, chars, preview(≤80, 脱敏), ...extra}`；写 / 读失败只告警；`node_wrapper` 支持同步与 async。
- **缓存**：内存 + 可选 Redis（失败回退内存）；key = `sha1(稳定 JSON)`；结果 300s / 指标 600s。
- **限流**：令牌桶（容量 = 每分钟配额）；用户桶与全局桶都通过才扣减；Redis 用 Lua 原子双桶，失败熔断回退内存。
- **工具白名单与 Schema**：见 `S2-infra.md §4.5`；Pydantic `extra="forbid"` 生成 `additionalProperties: false`；只缓存 ok 且非降级结果；`tool_calls` 每次必写，`args_hash` 只落 sha1。
- **输入护栏**：注入 / 越权词表 + `MAX_QUERY_CHARS=500` → 4002；`ChatRequest` 的 4000 字是传输层上限（Pydantic 4001）。
- **输出合规**：命中黑名单的句子整句替换为 `SAFE_REPLACEMENT_SENTENCE`；默认黑名单不含"投资建议 / 买卖建议"。
- **stream_guard**：批次 `[BUFFER_CHARS, 20]`，尾部保留 `max(最长敏感词, 6)`；逐字符滑窗；命中丢弃缓冲并返回 `guardrail_blocked(retract=true)`；`guard_stream` 命中即 `aclose()` 上游。
- **幂等**：chat `acquire` 用 `BEGIN IMMEDIATE`；`running` → 4003、`done` → 重放、换 user → 4004、过期或 failed 允许重跑；approvals `resume` 用乐观锁，重复同决策不重复推进，相反决策 4003。
- **现状，待替换**（不受"不要推翻"保护）：
  - `fetch_market_sentiment` 现在读 `sentiment_mock.json`（含 `auto` 高风险场景、缓存 60s）→ T2-09 改为走 `market_data/`、缓存 300s / 行情 30s，T5-04 接入打标流程。
  - `ApprovalStore.create` 现在用随机 `new_action_id()`，approvals 无 `user_id` → T6-03 改为确定性 `action_id` + `INSERT OR IGNORE`，T3-01 加列。
  - `ToolBudget` 只有单层预算，执行器对所有工具超时重试 → T2-09。

---

## 5. 踩坑与规避

- 旧设计稿曾含真实公网 IP / SSH 私钥路径，已清理；不要再写回任何文档 / 代码。
- `pydantic-settings` 构造传参必须用字段小写名（大写会被 `extra="ignore"` 静默忽略）；环境变量用 `monkeypatch.setenv`。
- `git check-ignore -q <path>` 退出码 1 = 未忽略；`-v` 输出带 `!` 的行表示反选。
- Windows 控制台遇到非 ASCII 输出的 `UnicodeDecodeError`，设 `PYTHONUTF8=1`。
- `seed_data.py` 生成 PDF 用 reportlab 内置中文字体 `STSong-Light`。
- **BM25Okapi 在小语料下不可用**：结构相似的少量文档会让 IDF 为负、分数全为 0；改用 `BM25Plus`。
- **中文分词不要带单字**：单字会制造噪声召回。
- **NFKC 会改中文标点**，引用片段标点混杂。
- **qdrant-client 1.20**：没有 `search()`，用 `query_points()`；同一 `path` 只允许一个客户端实例（必须 `close()`）；布尔 payload 用 BOOL 索引。
- **ingest 事务**：SQLite 写在一个 `with conn:` 事务里；Qdrant 写失败只告警并 `degraded=True`。
- **测试**：local Qdrant 用每个测试自己的 `tmp_path`；`ingest_docs._default_settings` 可 monkeypatch，避免读到本机 `.env`。
- **Pydantic Schema**：`extra="forbid"` 才有 `additionalProperties: false`；`model_validator` 抛 `ValueError` 会被包成 `ValidationError`。
- **同步工具的超时**：`asyncio.wait_for` 取消不了同步函数，要先 `asyncio.to_thread`。
- **SQLite 显式事务**：`BEGIN IMMEDIATE` 后异常分支必须先 `rollback()` 再 `close()`。
- **流式窗口边界**：只查新片段会漏掉跨 chunk 的敏感词；尾部窗口未确认前不能发布。
- **测试里的 asyncio**：未装 pytest-asyncio 时每个测试自建 `asyncio.run`；退避用可注入的 `sleep`。
- **`ToolContext` 共享 Retriever**：测试注入 stub retriever 可避开 Qdrant 锁；用完 `executor.close()`。

---

## 6. 最近一次验证

- **2026-12-23 · 开发机（S1 收尾：T1-10 / T1-11 / T1-13）**：`python -m pytest -q` → **149 passed, 5 warnings**（新增 `tests/test_retrieval_eval.py` 3 条；`test_seed_data` 重写为 fixture 构建器用例）；`python -m app.scripts.seed_data --no-docs` 产物幂等（`test_build_fixture_db_is_idempotent`）；真 PDF 入库实测：`600519_1225114741.pdf`（茅台 2025 年报 1.08MB）开 `section_filter` → **25 chunks / 29.2s**（修章级标题识别前只有 3 chunks）；检索评测 `python -m app.evals.retrieval_eval` → A(仅 BM25) Recall@5 1.000 / MRR 0.969、B(仅向量·本地哈希) 0.635 / 0.708 / 拒答 0.750、C(RRF) 1.000 / 0.906、D(Rerank) 0.688 / 0.688；`--calibrate` 网格（threshold 0.35–0.85 × BM25_HALF 0.4/0.8/1.2）无优于 0.35 的点 → 维持 0.35 / 0.8（表见 README「S1 · 检索评测与消融」）。
- **2026-12-23 · 开发机（T1-09 / T1-11 / T1-12）**：`python -m pytest -q` → **144 passed, 5 warnings**（新增 `tests/test_market_data.py` 16 条 + `tests/test_owner_isolation.py` 2 条，全部离线：fixture 模式不发外网请求）；真实录制 `python -m app.scripts.record_fixtures` 产出 `tests/fixtures/`（4 只股票：茅台 / 宁德 / 工行 / 绿地，各 8 期报表、10 条新闻、行情快照、3 份定期报告元数据 + 年报摘录 md；`poison/poison_injection.md` 投毒文档）；fixture 模式实跑同步：`MARKET_DATA_PROVIDER=fixture python -m app.scripts.sync_market_data --pool 600519,300750 --filings --news` → `financial_metrics` 352 行 / `news_items` 20 行 / 入库 2 份年报摘录（216 chunk，3 个 chunk 被标 `suspicious`）、`documents.source=cninfo` + `source_url` 正确；检索一跳 `rag_hit=True`、citation 带 `source_url`；归属隔离用例：A 的私有文档 B / 无用户上下文都检索不到、公共文档所有人可见。
- **2026-12-23 · 开发机（T0-09 ①）**：`cd backend; $env:PYTHONUTF8='1'; python -m compileall -q app tests` 退出码 0；`python -m pytest -q` → **126 passed, 5 warnings in 29.22s**；自写校验脚本扫出 **442 处「文档 + §锚点」引用，0 处失效**（全部命中 `design/docs/` 现存文件与标题）；AST 对比确认 41 个 `.py` 只改了注释 / docstring 与模型默认值（`deepseek-v4-pro`），逻辑未动；旧文档名、旧模型名、旧拒答节点名在 `backend/` 与根目录 md **清零**（只有 `design/` 文档保留历史说明）。

## 7. 未决问题

- DeepSeek 的 JSON 输出、缓存命中字段、流式 usage 参数名（T2-10 / T2-11 / T2-12 实现前核对官方文档）。
- 检索消融里 **D（Rerank）没优于 C（RRF）**：本地无 Embedding API，向量是哈希兜底（噪声大）拖累了 `0.4 × 余弦`；接上真实 Embedding API 后重跑 `python -m app.evals.retrieval_eval` 再定 D/C（README 已写明原因）。
- 定期报告章节截取命中率：600519 / 300750 的摘录命中率 0.61 / 0.44，工行（601398）为 0、绿地（600606）仅 171 字符（两家年报的章节标题写法与关键词表对不上，或 PDF 抽取文本很少）；T1-11 已交付主链路，关键词表待按真 PDF 再补（不影响 T2 起的工作）。
- 已关闭（T1 收口时解决）：股票池已定 `STOCK_POOL=600519,300750,601398,600606,000333,600276,002415,000002`（含银行 / 地产 2 只 >80% 负债率）；AKShare / 巨潮的函数与字段已在 `market_data/akshare_provider.py`、`cninfo_provider.py` 里核对并写在注释。
- `design/README.md §2` 的状态列仍写「S0-foundation.md … ✅（T0-09 待做）」；设计入口文档不擅自改（`design/README.md §4` 流程），等用户确认后一句话更新。
- 工作区级 `.clinerules/skills/ai-demo-progress-tracker/SKILL.md`（在 `ai-demo/` 之外）仍是旧口径速记（22 篇 docs / 契约 13·15·16）；本轮只改了 `ai-demo/.clinerules/` 内两份规则，工作区副本需用户明确同意后才改。

## 8. 变更日志（只保留最近 5 条；更早的看 git 历史）

| 时间       | 变更                                                                                                                                                                                                                            | 下一步            |
| ---------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------- |
| 2026-12-23 | **S1 收尾（T1-10 / T1-11 / T1-13）**：`seed_data.py` 改为 fixture 构建器（`build_fixture_db` + `sample_company/sample_metrics`，删虚构数字与 `sentiment_mock.json`）；`fetch_market_sentiment` 改读 `news_items`（缓存 300s/30s 留给 T2-09）；`ingest_file(section_filter=True)` 接章节截取；解析器认章级标题（第X节/第X章）+ 截取只在章级边界开关（真 PDF 3 → 25 chunks）；`evals/retrieval_cases.jsonl`（20 条）+ `evals/retrieval_eval.py`（四组消融 + `--calibrate`）；README 写消融表；`pytest -q` → 149 passed | T2-09 |
| 2026-12-23 | **S1 推进**：T1-09 完成（`market_data/` 适配层：4 Protocol + AKShare / 巨潮 / fixture / Tushare + 字段归一 + 出站闸门 + health；真实 fixture 集录制 + 投毒文档；`config` / `.env.example` / `requirements` 加外部数据源配置）；T1-12 完成（`rag/scan.py` + `suspicious` 写入 4 处）；T1-10 / T1-11 进行中（同步脚本、WAL、`.gitignore`、`sections.py`、`.md` 解析、`owner_user_id` 全链路已落地；还差 `seed_data` 改造与真 PDF 入库核对）；`pytest -q` → 142 passed | T1-10 收尾 → T1-11 收尾 → T1-13 |
| 2026-12-23 | **S0 收口（T0-09）**：backend 注释 / 测试 docstring 旧文档名 → `contracts.md` / `S0`–`S9`（472 处，章节号不变）、旧窗口号 W0–W6 → S0–S9（85 处）、模型名统一为 `deepseek-v4-pro`、旧拒答节点名 → `guardrail_input` → `blocked` / `fixed_reply`；`.clinerules` 两份规则按 S0–S9 与 `design/README.md §5` 重写；`pytest -q` → 126 passed | T1-09 |
| 2026-12-23 | **提交设计重组版**：`design/docs` 由 `00–21`（22 篇）改为 `S0–S9` 10 篇 + `contracts.md`；`design/README.md` 更新（误存成 `README.txt` 已改回 `.md`）；`DESIGN_SPEC.md` → `DESIGN-SPEC.md`；`HANDOVER` / `README` / `TASKS` / `PROGRESS` 同步；开发机 `pytest -q` → 126 passed | T0-09（①②）→ T1-09 |
| 2026-12-21 | **设计全量对齐**：按第二轮评审改契约（approvals / trace 加 user_id、fixture 集与快照、事件顺序、截止时间、外部数据超时、MCP 服务账号等）与 S0–S9、TASKS；新增决策 D30–D38；PROGRESS / HANDOVER 瘦身并移除失效指引；必学目录对齐 | T1-09             |
