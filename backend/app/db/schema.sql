-- ============================================================
-- SQLite 表结构（17 张表）
-- 契约：design/docs/contracts.md §5.1（表名 / 列名逐字对齐）
-- 补充对齐：
--   * S1-rag.md §4.4 离线步骤 5/7（documents 版本管理、ingest_tasks 状态）
--   * S1-rag.md §3.1/§3.3（stocks / news_items / sync_runs：真实外部数据；financial_metrics 加 source / fetched_at）
--   * S1-rag.md §3.4/§3.5（documents / rag_documents 加 owner_user_id、suspicious）
--   * S2-infra.md §4.8（trace_events 的 payload_summary 埋点字段）
--   * S2-infra.md §4.10（approvals / idempotency 幂等表）
-- 约定：
--   * 所有时间列为 ISO8601 字符串（UTC，如 2026-10-30T00:00:00+00:00）
--   * 布尔语义用 INTEGER 0/1（SQLite 无 BOOLEAN 类型；Pydantic 层负责转换）
--   * IF NOT EXISTS：本脚本可重复执行（seed_data / init_schema / 测试夹具）
--   * 写连接统一 WAL + busy_timeout=5000（见 db/sqlite_db.connect_write；contracts.md §5.1「并发写入」）
-- ============================================================

-- 0) 股票池（S1-rag.md §3.1：同步脚本写入；意图改写的别名来源；风控按 industry 取阈值）
CREATE TABLE IF NOT EXISTS stocks (
    stock_code TEXT PRIMARY KEY,          -- 6 位股票代码（^\d{6}$）
    stock_name TEXT NOT NULL,             -- 公司简称
    aliases TEXT,                         -- JSON 数组：别名（如 ["茅台","贵州茅台"]）
    industry TEXT,                        -- 行业（风控阈值按行业配置，S6）
    exchange TEXT,                        -- SH / SZ / BJ
    list_date TEXT,                       -- 上市日期 YYYY-MM-DD
    updated_at TEXT NOT NULL
);

-- 1) 结构化财务指标（query_financial_db 的唯一数据源；红线 2：只允许参数化查询）
CREATE TABLE IF NOT EXISTS financial_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stock_code TEXT NOT NULL,             -- 6 位股票代码（^\d{6}$）
    stock_name TEXT NOT NULL,             -- 公司简称/全称（展示用）
    report_period TEXT NOT NULL,          -- 报告期（^\d{4}(Q[1-4]|H1|FY)$）
    metric_key TEXT NOT NULL,             -- 英文 snake_case 指标键（LLM slots / calculate_metric 用）
    metric_name TEXT NOT NULL,            -- 中文指标名（展示 / 证据句）
    value REAL NOT NULL,                  -- 指标数值（单位在 unit 列）
    unit TEXT NOT NULL,                   -- 单位：元（原始科目）/ %（比率类派生指标）
    source_doc_id TEXT,                   -- 来源文档 id（指向 documents.doc_id，可空）
    source TEXT NOT NULL DEFAULT 'akshare', -- akshare / tushare / calculated（单期派生指标）
    fetched_at TEXT                       -- 本次同步时间（UTC ISO8601）
);
-- 联合索引 (stock_code, report_period)：按“代码 + 报告期”查指标必须走索引（contracts.md §5.1、S2-infra.md §4.9）
CREATE INDEX IF NOT EXISTS idx_financial_metrics_stock_period
    ON financial_metrics (stock_code, report_period);
-- 幂等唯一键（S1-rag.md §3.3：重跑覆盖同一行，--refresh 才重拉）
CREATE UNIQUE INDEX IF NOT EXISTS idx_financial_metrics_unique
    ON financial_metrics (stock_code, report_period, metric_key);

-- 2) 文档版本管理（S1-rag.md §4.4 离线步骤 5：同 doc_id 多版本，旧版本 status='inactive'）
-- 主键 (doc_id, version)：同一 doc_id 允许多个版本并存，旧版本只改状态不删行（审计可追溯）
CREATE TABLE IF NOT EXISTS documents (
    doc_id TEXT NOT NULL,                 -- sha1(file_name)（S1-rag.md §4.4 离线步骤 5）
    file_name TEXT NOT NULL,
    stock_code TEXT NOT NULL,
    report_period TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    content_hash TEXT NOT NULL,           -- 文件内容指纹（同内容 → skipped_duplicate 幂等）
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'inactive')),
    created_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'upload', -- cninfo / upload / fixture（S1-rag.md §3.4）
    source_url TEXT,                      -- 公告链接（citation 的 source_url 来源）
    published_at TEXT,                    -- 公告日期 YYYY-MM-DD
    owner_user_id TEXT,                   -- 为空=公共文档；非空=上传者私有（红线 9 / contracts.md §5.1）
    PRIMARY KEY (doc_id, version)
);

-- 3) RAG chunk 语料 + 审计（与 Qdrant financial_docs payload 对齐；BM25 从本表重建）
CREATE TABLE IF NOT EXISTS rag_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id TEXT NOT NULL,                 -- 关联 documents.doc_id
    chunk_id TEXT NOT NULL,               -- 全局唯一 chunk 标识（doc_id + version + 序号）
    chunk_text TEXT NOT NULL,             -- chunk 原文（表格为 <financial_table> XML 整体）
    section TEXT,                         -- 所属章节标题（S1-rag.md §4.4 离线步骤 4）
    page INTEGER,                         -- 页码（PDF 来源；xlsx 记为 1）
    content_hash TEXT NOT NULL,           -- sha1(chunk_text)（S1-rag.md §4.4 离线步骤 5：内容未变跳过）
    active INTEGER NOT NULL DEFAULT 1,    -- 1=当前版本有效；旧版本置 0
    suspicious INTEGER NOT NULL DEFAULT 0,-- 1=命中注入特征词表（红线 12 / S1-rag.md §3.5）
    owner_user_id TEXT                    -- 与 documents.owner_user_id 同步（为空=公共文档）
);
-- chunk_id 唯一：防止重复入库写入重复 chunk（幂等兜底）
CREATE UNIQUE INDEX IF NOT EXISTS idx_rag_documents_chunk_id
    ON rag_documents (chunk_id);
-- 按 doc_id 批量查/改（版本切换时把旧版本 active 置 0）
CREATE INDEX IF NOT EXISTS idx_rag_documents_doc_id
    ON rag_documents (doc_id);

-- 4) 会话（红线 9：按 user_id 隔离）
CREATE TABLE IF NOT EXISTS conversations (
    thread_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    title TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conversations_user
    ON conversations (user_id, updated_at);

-- 5) 短期记忆原文（S4-intent-memory-context.md：5 轮滚动 + 摘要压缩；原文保留审计）
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('system', 'user', 'assistant')),
    content TEXT NOT NULL,
    tokens INTEGER,                       -- 该条消息 token 数（avg_tokens 统计 / 分页展示）
    compressed INTEGER NOT NULL DEFAULT 0,-- 1=已被短期摘要压缩（原文仍保留）
    created_at TEXT NOT NULL
);
-- 分页查询按 (thread_id, user_id) 过滤 + id 倒序游标（红线 9 + contracts.md §7.1 分页不一次全查）
CREATE INDEX IF NOT EXISTS idx_messages_thread_user_id
    ON messages (thread_id, user_id, id);

-- 6) 短期记忆摘要（summary_json 结构由 S3 agents/memory.py 定义）
CREATE TABLE IF NOT EXISTS memory_summary (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    summary_json TEXT NOT NULL,
    covered_until_msg_id INTEGER,         -- 已压缩到哪条消息（增量压缩用）
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_summary_thread_user
    ON memory_summary (thread_id, user_id, id);

-- 7) 长期画像（结构化；user_memory 向量集合存非结构化事实）
CREATE TABLE IF NOT EXISTS memory_profile (
    user_id TEXT PRIMARY KEY,
    profile_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);


-- 8) 全链路埋点（红线 8；S2-infra.md §4.8：含 payload_summary 字段）
CREATE TABLE IF NOT EXISTS trace_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trace_id TEXT NOT NULL,
    thread_id TEXT,
    node TEXT,                            -- 节点名（router / financial_agent ...）
    event TEXT,                           -- 事件类型（start / done / error ...）
    model TEXT,                           -- deepseek-flash / deepseek-v4-pro（未用模型为 NULL）
    latency_ms INTEGER,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    retry INTEGER NOT NULL DEFAULT 0,     -- 重试次数（S2-infra.md §1.4：最多 2 次）
    error TEXT,                           -- 失败原因摘要（不落密钥 / 完整 prompt）
    payload_summary TEXT,                 -- 输入/输出摘要（S2-infra.md §4.8；脱敏后写入）
    created_at TEXT NOT NULL
);
-- 按 trace_id 回放（contracts.md §7.1 `GET /api/trace/{trace_id}` 按 id 顺序返回）
CREATE INDEX IF NOT EXISTS idx_trace_events_trace
    ON trace_events (trace_id, id);

-- 9) 工具调用记录（红线 5：所有工具调用全量留痕）
CREATE TABLE IF NOT EXISTS tool_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trace_id TEXT NOT NULL,
    tool TEXT NOT NULL,
    args_hash TEXT,                       -- 参数摘要（不落原文，防敏感信息进库）
    status TEXT,                          -- ok / denied / schema_error / timeout / budget_exceeded / error
    latency_ms INTEGER,
    error TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tool_calls_trace
    ON tool_calls (trace_id, id);

-- 10) HITL 审批状态（S2-infra.md §4.10：pending → approved → resumed / rejected → ended / expired）
-- 注意：不加 status CHECK 约束——S2-infra.md §4.10 的流转描述包含 resumed/ended 等中间态，由 S2 idempotency.py 约束
CREATE TABLE IF NOT EXISTS approvals (
    action_id TEXT PRIMARY KEY,           -- interrupt 时生成；PK 乐观锁防重复确认
    trace_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    payload TEXT,                         -- 挂起上下文（JSON 字符串；不含密钥）
    created_at TEXT NOT NULL,
    decided_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_approvals_thread
    ON approvals (thread_id, status);

-- 11) chat 请求幂等（S2-infra.md §4.10：TTL 10 分钟；同 request_id 重放/409）
CREATE TABLE IF NOT EXISTS idempotency (
    request_id TEXT PRIMARY KEY,          -- 前端 uuid
    user_id TEXT NOT NULL,
    thread_id TEXT,
    status TEXT NOT NULL,                 -- running / done / failed
    trace_id TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_idempotency_expires
    ON idempotency (expires_at);

-- 12) 入库任务幂等 / 审计（S1-rag.md §4.4 离线步骤 7；S2-infra.md §4.10 入库任务幂等）
CREATE TABLE IF NOT EXISTS ingest_tasks (
    task_id TEXT PRIMARY KEY,             -- sha1(file_content)+stock_code+report_period（S2-infra.md §4.10）
    file_name TEXT NOT NULL,
    doc_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    chunks INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL
        CHECK (status IN ('success', 'skipped', 'failed')),
    created_at TEXT NOT NULL
);

-- 13) 用户反馈（badcase 来源；红线 9：按 user_id 隔离）
CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trace_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    rating TEXT NOT NULL CHECK (rating IN ('up', 'down')),
    comment TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_feedback_trace
    ON feedback (trace_id, id);

-- 14) 评测结果（S7-eval.md §10.3：每次 run_eval 写一批）
CREATE TABLE IF NOT EXISTS eval_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    case_id TEXT NOT NULL,                -- golden 用例 id（g01..g12）
    intent_ok INTEGER,                    -- 0/1
    tools_ok INTEGER,
    rag_hit INTEGER,
    citation_ok INTEGER,
    numeric_ok INTEGER,
    latency_ms INTEGER,
    tokens INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_eval_results_run
    ON eval_results (run_id, id);

-- 15) 个股新闻（S1-rag.md §3.1：同步脚本存一份 + 请求时实时拉取写回；红线 12：外部文本不可信）
CREATE TABLE IF NOT EXISTS news_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stock_code TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT,
    url TEXT,
    source TEXT,
    published_at TEXT,
    fetched_at TEXT NOT NULL,
    content_hash TEXT NOT NULL,           -- sha1(title + content)：同一新闻不重复入库
    suspicious INTEGER NOT NULL DEFAULT 0 -- 1=命中注入特征词表（红线 12）
);
-- 去重 + 按股票 / 时间倒序查（回退数据按 published_at 取最近 N 条）
CREATE UNIQUE INDEX IF NOT EXISTS idx_news_items_hash
    ON news_items (stock_code, content_hash);
CREATE INDEX IF NOT EXISTS idx_news_items_stock
    ON news_items (stock_code, published_at);

-- 16) 同步任务审计（S1-rag.md §3.3：部分失败、行数变化；/healthz 读最近一次成功时间）
CREATE TABLE IF NOT EXISTS sync_runs (
    run_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    scope TEXT NOT NULL,                  -- financials / filings / news
    stocks_ok INTEGER NOT NULL DEFAULT 0,
    stocks_failed INTEGER NOT NULL DEFAULT 0,
    rows_upserted INTEGER NOT NULL DEFAULT 0,
    errors TEXT,                          -- JSON 数组：[{stock_code, error}]
    status TEXT NOT NULL                  -- success / partial / failed
);
CREATE INDEX IF NOT EXISTS idx_sync_runs_scope
    ON sync_runs (scope, started_at);
