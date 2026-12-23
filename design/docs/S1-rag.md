# S1 · 数据接入与 RAG：真实数据同步、解析、入库、混合检索与检索评测

> 状态：✅ T1-01…T1-08 完成（基于 seed 样例）；T1-09…T1-13 待做（切换为真实数据）
> 对应代码：`market_data/`、`scripts/sync_market_data.py`、`scripts/seed_data.py`（fixture 构建）、`db/`、`rag/`、`scripts/ingest_docs.py`、`deploy/docker-compose.qdrant.yml`
> 契约：`contracts.md` §5、§八、红线 1/2/3/9/10/12/13
> 必学目录：「S1 · 数据接入与 RAG」 ｜ 任务：`TASKS.md` → S1

---

## 1. 这个阶段要证明什么

1. 你能把**不稳定的外部数据源**（免费接口会改版、会限流、会封 IP）接成**稳定的内部数据**：同步到本地、可增量、可追溯、挂了有兜底、测试不联网。
2. 你能做一条完整的 RAG 流水线，在**真实财报 PDF** 上跑通，并且能用数字证明混合检索和 Rerank 有用。

## 2. 开工前先看

| 题                                                                                                                                                                                       | 看什么                                             |
| ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------- |
| [26 Q24](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/26-forward-deployed-engineer/README.md#q24-编写企业-api-同步器时如何处理分页限流和部分失败)                    | API 同步器怎么处理分页、限流、部分失败，对应 T1-10 |
| [03 Q2](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/03-rag-system/README.md#q2-rag-的完整流程是什么)                                                                | RAG 完整流程，对照 `rag/` 下每个文件               |
| [27 Q9](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/27-project-experience/README.md#q9-你的-rag-知识库是如何实现文档解析和内容提取的pdfwordhtml-等不同格式如何处理) | 真实 PDF 解析的难点，对应 T1-11                    |
| [03 Q24](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/03-rag-system/README.md#q24-rag-多路召回multi-path-retrieval如何实现rrf-融合的原理是什么)                      | 多路召回和 RRF                                     |
| [06 Q22](../../../../ai-interview-guide-main/ai-interview-guide-main/docs/06-vector-index-optimization/README.md#q22-如何评估向量检索的质量recallkndcgmrr-怎么算)                        | Recall@K、MRR 怎么算，T1-13 要用                   |

## 3. 设计

### 3.1 数据从哪来

| 数据                                                | 来源                                                        | 获取方式                              | 落在哪                                         |
| --------------------------------------------------- | ----------------------------------------------------------- | ------------------------------------- | ---------------------------------------------- |
| 股票基本信息（代码、名称、行业、交易所）            | AKShare                                                     | 同步脚本                              | `stocks`                                       |
| 三大报表原始科目                                    | AKShare（默认）/ Tushare Pro（配置 `TUSHARE_TOKEN` 时可选） | 同步脚本                              | `financial_metrics`（`metric_key` = 原始科目） |
| 单期派生指标（`debt_ratio`、`gross_margin`、`roe`） | 由原始科目经 `calculate_metric` 计算                        | 同步脚本                              | `financial_metrics`（`source=calculated`）     |
| 跨期指标（同比、环比）                              | 查询时由 `calculate_metric` 现算                            | 不落库                                | —                                              |
| 定期报告 PDF（年报、半年报、季报）                  | 巨潮资讯（官方信息披露平台）                                | 同步脚本下载 → ingest                 | `documents` / `rag_documents` / Qdrant         |
| 个股新闻                                            | AKShare（东方财富个股新闻）                                 | 请求时拉取 + 缓存；同步脚本也会存一份 | `news_items`                                   |
| 行情（最新价、涨跌幅）                              | AKShare                                                     | 请求时拉取 + 缓存                     | 不落库                                         |

具体函数名、字段名以安装的 AKShare 版本文档为准，写在 provider 实现里，不散落到业务代码。

**为什么财报走"同步到本地"而不是请求时实时拉**

- 免费接口不稳定：会改版、会限流、高并发会被封 IP；放在请求路径上，接口一挂整个回答就挂。
- 财报一个季度才变一次，没有实时的必要。
- 红线 2 不变：工具只查本地 SQLite 的参数化 SQL，模型永远碰不到外部接口和 SQL。
- 评测需要可复现的数据（`contracts.md §5.3` 的 fixture 集和快照）。

**为什么同比、环比不预存**：它们依赖两期数据，跨期计算交给 `calculate_metric` 现算，查询路径上才真正用到"代码执行器"（红线 4），也避免某一期数据更正后预存结果过期。

新闻和行情时效性强，走"请求时拉取 + 短缓存 + 失败回退到最近一次同步的数据"。

### 3.2 数据源适配层 `market_data/`（T1-09）

```python
class FinancialProvider(Protocol):
    def list_stocks(self, codes: list[str]) -> list[StockInfo]: ...
    def fetch_statements(self, code: str, periods: int) -> list[RawStatementItem]: ...  # 原始科目，统一单位与报告期格式

class FilingProvider(Protocol):
    def list_filings(self, code: str, kinds: set[str], since: date) -> list[FilingMeta]: ...  # 标题、日期、PDF 链接
    def download(self, meta: FilingMeta, dest: Path) -> Path: ...

class NewsProvider(Protocol):
    def fetch_news(self, code: str, limit: int) -> list[NewsItem]: ...

class QuoteProvider(Protocol):
    def fetch_quote(self, code: str) -> Quote: ...
```

- 实现：`AkshareProvider`（财务、新闻、行情）、`CninfoProvider`（定期报告）、`TushareProvider`（可选财务源）、**`FixtureProvider`**（回放 `FIXTURE_DIR` 中的录制数据，`MARKET_DATA_PROVIDER=fixture`）。
- **字段归一**：报告期统一成 `2026Q3 / 2026H1 / 2026FY`（外部常见格式是 `20260930`）；金额统一为"元"；同一科目在不同源里名字不同，用映射表归一到 `metric_key`。映射不到的字段记日志，不静默丢弃。
- **出站保护**（红线 13）：每个源单独的令牌桶（默认 1 次/秒）、单次超时 `MARKET_DATA_TIMEOUT_S`（3s）、指数退避重试 `MARKET_DATA_MAX_RETRIES`（2 次）、连续失败 5 次熔断 10 分钟。3s × 3 次 = 9s，小于工具层 10s 超时，所以执行器对这类工具不再重试（S2 §4.5）。PDF 下载只在同步脚本里，用单独的 `FILINGS_DOWNLOAD_TIMEOUT_S`。AKShare 是同步库，异步代码里放进 `asyncio.to_thread`。
- **配置**：T1-09 把 `MARKET_DATA_*`、`TUSHARE_TOKEN`、`STOCK_POOL`、`FIXTURE_DIR`、`FILINGS_*` 加进 `config.py` 和 `.env.example`（`contracts.md §八`）。
- **录制 fixture 集**（`contracts.md §5.3`）：写一个录制脚本，从真实接口抓股票池中 4 只（含 1 只银行、1 只会触发风控规则的股票）的财报科目、新闻标题与摘要、行情快照、年报关键章节摘录，存到 `tests/fixtures/`；同时放 1 份投毒文档。单测和 mock 评测都只用它；另加一组标记为 `@pytest.mark.network` 的冒烟测试，默认跳过。
- **health 函数**：提供 `market_data_health()`（各源状态、熔断情况），T3-04 接到 `/healthz`。

### 3.3 同步脚本 `scripts/sync_market_data.py`（T1-10）

```
python -m app.scripts.sync_market_data --pool default --periods 8 [--filings] [--news] [--refresh] [--snapshot]
```

- **股票池**：`STOCK_POOL` 配置，默认 6–8 只跨行业：消费（600519 贵州茅台）、新能源（300750 宁德时代）、银行、地产、医药、科技等，必须包含 fixture 集的 4 只。具体代码在 T1-10 选定并写进 `.env.example`。
  - 选行业跨度的原因：银行天然负债率 90% 左右，地产常在 70%–80%，这让"负债率阈值必须分行业"成为一个真实问题（S6 风控）。
- **流程**：拉股票信息 → 拉最近 N 期原始科目 → upsert `financial_metrics`（`source=akshare`、`fetched_at`）→ 计算单期派生指标 → 写 `sync_runs`。
- **写库**：写连接开 WAL + `busy_timeout=5000`（`contracts.md §5.1`），T1-10 起所有写库代码都按这个口径，不等到 S3。
- **幂等与增量**：唯一键 `(stock_code, report_period, metric_key)`，重跑覆盖同一行；已有的报告期默认跳过，`--refresh` 才重拉。外部数据修正（财报更正）通过 `--refresh` 覆盖，旧值不保留，在 `sync_runs` 记录变化行数。
- **部分失败**：单只股票失败不影响其它股票，记入 `sync_runs.errors`；脚本退出码区分"全部成功 / 部分失败 / 全部失败"。
- **快照**：`--snapshot` 导出 `data/snapshots/<日期>/`（`app.sqlite` 子集 + `qdrant/` 目录），供 S7 live 评测和断网启动使用。快照和下载的 PDF 都**不进 git**（红线 1），T1-10 把 `data/filings/`、`data/snapshots/` 加进 `.gitignore`。
- **谁来跑、多久跑**：
  - 默认手动跑 CLI（`NEWS_SYNC_INTERVAL_MIN=0`、`FINANCIALS_SYNC_INTERVAL_HOURS=0`）。
  - 可选定时：S8 的 compose 里加一个 `scheduler` 服务，按这两个间隔同步新闻和检查新财报。定时任务和 API 服务是两个进程，靠 SQLite WAL 并发读写。
  - 数据新鲜度：提供 `sync_health()`，返回每类数据最近一次成功同步的时间；新闻超过 `NEWS_STALE_HOURS` 未更新时 `stale=true`（只是标记，不影响 `/healthz` 整体 `status`）。
- **清理 mock 遗留**（T1-10）：
  - `seed_data.py` 改为 fixture 构建器：读 `tests/fixtures/` 的录制数据，生成 `fixture.sqlite` 与对应向量索引；删除虚构数字（含原"宁德时代 2026Q3 资产负债率 85%"）和 `sentiment_mock.json`。
  - `config.py` / `.env.example` 的 `SQLITE_PATH` 默认值改为 `./data/app.sqlite`。
  - 旧 seed 语料（`data/seed/*.xlsx|pdf` 及其 `rag_documents` 行和 Qdrant 向量）在 T1-11 入库真实年报前清空。

### 3.4 定期报告入库（T1-11）

真实 PDF 动辄 200 页以上，大部分是会计附注，直接全量切分会让检索被噪声淹没、embedding 成本也高。

- 每只股票下载：最近 1 份年报 + 最近 2 份季报 / 半年报。
- **章节截取**：按目录和标题识别，只入库"管理层讨论与分析""经营情况讨论""重要事项""风险因素"等章节和三大报表主表；跳过财务附注全文。截取规则写在 `rag/sections.py`，命中率要记日志。
- 真实 PDF 的表格比 seed 复杂得多（跨页、无边框、合并单元格），parser 的效果在这一步才真正被检验。解析失败的页记 `skipped`，不中断入库。
- **文档归属**：T1-11 给 `documents` / `rag_documents` / Qdrant payload 加 `owner_user_id`（`contracts.md §5`），同步脚本入库的为空（公共）；`retriever` 和 BM25 同时加"公共或本人"过滤。S1 用"直接 ingest 一份带 owner 的文档"验证隔离，上传接口留到 S6。
- **投毒文档**：在 fixture 集里，入库到测试库，不进真实语料。

### §1.3 Qdrant 部署规范（脱敏）

- 目标服务器 `<QDRANT_HOST>`：走 SSH 隧道 / 防火墙白名单 / HTTPS 反代，**不要把 6333 裸暴露公网**；Demo 默认 `QDRANT_MODE=local`。
- `deploy/docker-compose.qdrant.yml`：镜像固定版本、`mem_limit: 1536m`、`QDRANT__SERVICE__API_KEY=${QDRANT_API_KEY}`、数据卷持久化；int8 标量量化。
- 客户端 `timeout=5s`；不可达时降级为本地 BM25 + SQLite，并在报告中标注（`S2-infra.md §4.9`）。

### §4.4 RAG 流水线

**离线入库**（`scripts/ingest_docs.py`、同步脚本 `--filings`、或 `POST /api/upload`）

1. **解析**：`.xlsx` → openpyxl；`.pdf` → pdfplumber 文本 + 表格；`.md` → 按标题分节（fixture 摘录和用户上传）；复杂表格 **XML 化** `<financial_table><row><metric>…</metric><value>…</value><period>…</period></row></financial_table>`（红线 3）；扫描页预留 OCR，默认关闭并记 `skipped`。
2. **章节截取**：定期报告只保留 §3.4 列出的章节。
3. **清洗去噪**：页眉页脚、页码、空白行、公章 / 水印、重复段落；全角字母数字转半角（保留中文标点）。
4. **切分**：按"章节标题 → 段落 → 表格边界"切；表格 XML 整块；正文 400–800 字、overlap 80–120；半句 / 只有表头的 chunk 与相邻合并（≤ 2 次）。
5. **元数据**：`{doc_id, stock_code, report_period, section, source_file, source_url, page, published_at, version, content_hash, chunk_id, suspicious, owner_user_id}`；同步脚本入库的定期报告 `owner_user_id` 为空（公共），用户上传的填上传者。
6. **去重 / 版本**：`doc_id = sha1(来源 + 公告 id 或文件名)`；`version` 递增；`content_hash` 相同跳过；新版本使旧版本 `active=false`（更正公告就是这个场景）。
7. **安全扫描**（T1-12，红线 12）：见 §3.5。
8. **Embedding 入库**：upsert `financial_docs`；同步写 `rag_documents`。
9. **入库存档**：`ingest_tasks`。

**在线检索**（`retriever.py`，`financial_agent` 通过 `search_financial_docs` 使用）

1. **query 改写**：`rewrite_query(original, slots)`，补全股票代码 / 报告期 / 指标同义词；公司别名来自 `stocks` 表。
2. **过滤**：`stock_code` 有值必带；`report_period` 有则带；`active=true`；**归属**：`owner_user_id` 为空（公共文档）或等于当前用户（红线 9）。BM25 路同样按这三个条件过滤。
3. **多路召回**：向量 Top20（score ≥ 0.2）+ BM25 Top20。
4. **融合**：RRF（k=60）→ 去重 → Top20。
5. **Rerank**：API 或本地启发式 → Top 3–5，`score ≥ 0.35`（T1-13 重新标定）。
6. **无依据兜底**：0 条达标 → 只输出 SQLite 可验证数据 + "知识库未找到相关依据（已降级）"，`rag_hit=false`。
7. **引用封装**：`{source, source_url, page, section, snippet(≤200 字), score, suspicious}`。
8. **证据压缩**（可选，`EVIDENCE_COMPRESS=1`）：由 `financial_agent` 在 S5 实现（S5 §3.3）。

**已有踩坑（面试可讲）**：小语料下 `BM25Okapi` IDF 为负，改用 `BM25Plus`；中文分词只用二元组；不用 NFKC。换成真实语料后要重新验证这几条。

### 3.5 入库安全扫描（T1-12）

对每个 chunk（以及同步的新闻）用注入特征词表（复用 `guardrails.DEFAULT_INJECTION_PATTERNS` + 投资指令类词）扫描；命中 → `suspicious=1`，检索时不删除，`Citation` 带标记交给 S6。真实财报几乎不会命中，这一层主要防用户上传和新闻（新闻同样是外部不可信文本）。

### 3.6 检索评测与消融（T1-13）

`evals/retrieval_cases.jsonl`：20 条 `{query, slots, relevant_chunk_ids}`，覆盖数字类、定性归因类、精确词类（产品名、业务线）、无答案类。mock 版基于 fixture 集，live 版基于冻结快照与固定版本的 PDF。

| 组  | 配置              |
| --- | ----------------- |
| A   | 仅 BM25           |
| B   | 仅向量            |
| C   | BM25 + 向量 + RRF |
| D   | C + Rerank        |

指标：Recall@5、MRR、无答案类拒答率。B 组需要真实 Embedding API 才有意义，报告注明。阈值 `0.35` 和 `BM25_HALF=0.8` 用这份评测集重新标定。

## 4. 任务

`TASKS.md` → S1：T1-01…T1-08（已完成）、T1-09…T1-13。

## 5. 验收问题

- 断网跑 `pytest`，全部通过吗？（单测只用 fixture 集）`MARKET_DATA_PROVIDER=fixture` 时完全不发外部请求吗？
- 同步脚本连跑两次，`financial_metrics` 行数不变吗？中途杀掉再跑，能接着跑完吗？
- 把某只股票的代码改成不存在的代码，其它股票照常同步、退出码是"部分失败"吗？
- 同步出来的资产负债率，和你在交易软件里看到的一致吗？（抽 2 只人工核对）
- 让 provider 连续报错，熔断后 10 分钟内是否不再发请求？单次请求最坏耗时是否小于 10s？
- 问"宁德时代最近一期营收增长的原因"，能召回年报"管理层讨论与分析"里的段落吗？citation 带 PDF 链接和页码吗？
- 年报 200 多页，实际入库了多少页、多少 chunk？截取规则漏掉了什么？
- `git status` 里看不到 `data/filings/` 和 `data/snapshots/` 吗？库里和 Qdrant 里还有旧 seed 语料吗？
- 直接 ingest 一份 `owner_user_id=A` 的文档，用户 B 检索时能搜到吗？（不应该）
- 消融表里 D 组是否优于 C 组？如果没有，原因是什么？

## 6. 讲清楚

1. 外部数据接口不稳定，你怎么保证回答不受影响？为什么财报同步、新闻实时？
2. 两个数据源字段名不一样、单位不一样，你怎么归一？
3. 同步任务部分失败怎么办？怎么做幂等和增量？
4. 测试和评测怎么做到不联网又用的是真实数据？
5. 200 页的年报怎么入库？为什么不全量切分？
6. 为什么有了向量检索还要 BM25？RRF 的 k=60 什么意思？
7. 知识库里混进一份带指令的文档，你在哪几层挡？
