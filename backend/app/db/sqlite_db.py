"""SQLite 访问层（契约：design/docs/contracts.md §5.1；红线 2：禁止裸 SQL / 只读连接 / 入参正则）。

职责：
- 建表：执行同目录 `schema.sql`（14 张表，与 contracts.md §5.1 逐字对齐）。
- 只读连接：`file:<path>?mode=ro` + `PRAGMA query_only=ON`，业务查询（query_financial_db / BM25 重建 / 埋点回放）只走它；
  **红线 2**：只允许参数化预编译查询（`?` 占位），严禁拼接用户输入或执行 LLM 生成的 SQL。
- 写入连接：独立 write 连接（ingest / 幂等表 / 埋点等写操作，与只读连接分离避免误写）。
- `query_financial_db`：结构化指标查询——入参先过正则（股票代码 `^\\d{6}$`、报告期 `^\\d{4}(Q[1-4]|H1|FY)$`），
  再走联合索引 `idx_financial_metrics_stock_period`（S2-infra.md §4.9 慢查询优化）。

不依赖 `app.config.get_settings()`：S1 的脚本 / 测试在无 `.env` 时也能工作（路径从 `__file__` 反推或用显式入参）。
"""

from __future__ import annotations

import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence
from urllib.parse import quote

# 复用 S0 schemas 里的正则（单一来源，避免各处手写正则漂移；红线 2）
from app.schemas import REPORT_PERIOD_PATTERN, STOCK_CODE_PATTERN

# 路径基准：本文件 = backend/app/db/sqlite_db.py → parents[2] = backend/
BACKEND_DIR = Path(__file__).resolve().parents[2]
# 默认数据库（与 contracts.md §八 SQLITE_PATH=./data/app.sqlite 对齐；T1-10 起业务库叫 app.sqlite）
DEFAULT_DB_PATH = BACKEND_DIR / "data" / "app.sqlite"
# 14 表 DDL 文件（相对 __file__，不受 cwd 影响）
SCHEMA_FILE = Path(__file__).resolve().with_name("schema.sql")

STOCK_CODE_RE = re.compile(STOCK_CODE_PATTERN)
REPORT_PERIOD_RE = re.compile(REPORT_PERIOD_PATTERN)
# metric_key 白名单：snake_case 小写字母开头（只允许 [a-z0-9_]）；不满足直接 4001，杜绝注入可能
METRIC_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

# 全部契约表（contracts.md §5.1，17 张）——用于建表校验 / 健康检查
REQUIRED_TABLES: tuple[str, ...] = (
    "stocks",
    "financial_metrics",
    "news_items",
    "sync_runs",
    "documents",
    "rag_documents",
    "conversations",
    "messages",
    "memory_summary",
    "memory_profile",
    "trace_events",
    "tool_calls",
    "approvals",
    "idempotency",
    "ingest_tasks",
    "feedback",
    "eval_results",
)


class SqliteDbError(RuntimeError):
    """SQLite 不可达 / 未建表 / 只读连接被写等基础设施错误（对应错误码 5002 的可读原因）。"""


class InvalidQueryParam(ValueError):
    """入参未通过正则 / 白名单校验（对应 contracts.md §7.1 错误码 4001 参数非法）。"""


@dataclass(frozen=True)
class FinancialMetric:
    """`financial_metrics` 一行（contracts.md §5.1）；作为 query_financial_db 的返回元素。"""

    stock_code: str
    stock_name: str
    report_period: str
    metric_key: str
    metric_name: str
    value: float
    unit: str
    source_doc_id: str | None = None


# ---------------------------------------------------------------------------
# 入参校验（红线 2：入参必须先过正则）
# ---------------------------------------------------------------------------
def validate_stock_code(stock_code: str) -> str:
    """校验 6 位股票代码；非法抛 `InvalidQueryParam`（不执行任何 SQL）。"""
    if not isinstance(stock_code, str) or not STOCK_CODE_RE.match(stock_code):
        raise InvalidQueryParam(f"非法股票代码：{stock_code!r}（需匹配 {STOCK_CODE_PATTERN}）")
    return stock_code


def validate_report_period(report_period: str) -> str:
    """校验报告期（如 2026Q3 / 2026H1 / 2026FY）；非法抛 `InvalidQueryParam`。"""
    if not isinstance(report_period, str) or not REPORT_PERIOD_RE.match(report_period):
        raise InvalidQueryParam(f"非法报告期：{report_period!r}（需匹配 {REPORT_PERIOD_PATTERN}）")
    return report_period


def validate_metric_keys(metrics: Sequence[str] | None) -> list[str] | None:
    """校验指标键列表（None 表示不过滤）；任何一项非法即整体拒绝。"""
    if metrics is None:
        return None
    keys = list(metrics)
    for key in keys:
        if not isinstance(key, str) or not METRIC_KEY_RE.match(key):
            raise InvalidQueryParam(f"非法指标键：{key!r}（需匹配 {METRIC_KEY_RE.pattern}）")
    return keys


# ---------------------------------------------------------------------------
# 路径 / 连接
# ---------------------------------------------------------------------------
def resolve_db_path(db_path: Path | str | None = None) -> Path:
    """解析数据库路径：显式入参 > 环境变量 `SQLITE_PATH`（相对 backend/）> 默认 `backend/data/seed.sqlite`。"""
    if db_path is not None:
        return Path(db_path)
    env_value = os.environ.get("SQLITE_PATH", "").strip()
    if env_value:
        path = Path(env_value).expanduser()
        # 与 config.py 同口径：相对路径按 backend/ 解析（不受 cwd 影响）
        return path if path.is_absolute() else (BACKEND_DIR / path)
    return DEFAULT_DB_PATH


def _readonly_uri(path: Path) -> str:
    """构造 SQLite 只读 URI：`file:<abs>?mode=ro`（Windows 盘符冒号保留，空格等转义）。"""
    # SQLite URI 路径分隔符用 `/`；quote(safe='/:') 保留盘符冒号与路径分隔符
    posix = path.resolve().as_posix()
    return f"file:{quote(posix, safe='/:')}?mode=ro"


def connect_readonly(db_path: Path | str | None = None) -> sqlite3.Connection:
    """打开只读连接（红线 2：`mode=ro` + `PRAGMA query_only=ON` 双保险）。

    文件不存在时抛 `SqliteDbError`（只读连接不应产生“建空库”副作用）。
    `row_factory = sqlite3.Row`：调用方可用列名访问，减少下标错位。
    """
    path = resolve_db_path(db_path)
    if not path.exists():
        raise SqliteDbError(f"SQLite 文件不存在：{path}（请先执行 seed_data / ingest_docs）")
    try:
        conn = sqlite3.connect(_readonly_uri(path), uri=True)
    except sqlite3.Error as exc:  # 权限 / 文件损坏等
        raise SqliteDbError(f"打开只读 SQLite 失败：{exc}") from exc
    conn.row_factory = sqlite3.Row
    # PRAGMA query_only：让任何写语句都在引擎层被拒绝（不依赖平台对 mode=ro 的实现细节）
    conn.execute("PRAGMA query_only = ON")
    return conn


def connect_write(db_path: Path | str | None = None) -> sqlite3.Connection:
    """打开可写连接（ingest / 幂等表 / 埋点 / 同步脚本等写操作用；与只读连接分离，避免业务查询误写）。

    contracts.md §5.1「并发写入」：**所有写连接统一开 WAL + `busy_timeout=5000`**（毫秒）。
    WAL 让同步脚本与 API 进程并发读写不互相阻塞；busy_timeout 避免瞬时写锁直接抛 `database is locked`。
    """
    path = resolve_db_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    # 注意顺序：先 busy_timeout 再切 WAL（切 journal_mode 本身也可能短暂拿锁）
    conn.execute("PRAGMA busy_timeout = 5000")
    try:
        conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.Error:
        # 只读介质 / 内存库等场景切不了 WAL：不阻断写入（降级为默认 journal 模式）
        pass
    return conn


def init_schema(db_path: Path | str | None = None) -> None:
    """执行 `schema.sql` 建齐 17 张表（幂等：DDL 全部 IF NOT EXISTS）。"""
    sql = SCHEMA_FILE.read_text(encoding="utf-8")
    conn = connect_write(db_path)
    try:
        # executescript 可一次执行多条 DDL；schema.sql 是固定文件内容，不含任何外部输入
        conn.executescript(sql)
        conn.commit()
    finally:
        conn.close()


def table_names(conn: sqlite3.Connection) -> set[str]:
    """列出当前库中的表名（健康检查 / 建表断言用）。"""
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {row["name"] for row in rows}


def missing_tables(conn: sqlite3.Connection) -> list[str]:
    """返回尚未创建的契约表（空列表 = 14 表齐全）。"""
    existing = table_names(conn)
    return [name for name in REQUIRED_TABLES if name not in existing]


# ---------------------------------------------------------------------------
# 结构化查询：query_financial_db（S2-infra.md §4.5 工具 1 的底层实现；红线 2）
# 固定 SQL 片段 + `?` 占位：SQL 文本不随入参变化（sqlite3 可复用预编译语句缓存）
# ---------------------------------------------------------------------------
_SELECT_METRIC_COLS = (
    "SELECT stock_code, stock_name, report_period, metric_key, metric_name, value, unit, source_doc_id"
    " FROM financial_metrics"
)
# 四个固定模板：是否带 report_period / 是否带 metric_key 过滤（metric_key 的 IN 占位个数按 keys 长度生成）
_SQL_METRICS_BY_CODE_PERIOD = _SELECT_METRIC_COLS + (
    " WHERE stock_code = ? AND report_period = ? AND metric_key IN ({placeholders})"
    " ORDER BY report_period, id LIMIT ?"
)
_SQL_METRICS_BY_CODE = _SELECT_METRIC_COLS + (
    " WHERE stock_code = ? AND metric_key IN ({placeholders}) ORDER BY report_period, id LIMIT ?"
)
_SQL_METRICS_ALL_BY_CODE_PERIOD = _SELECT_METRIC_COLS + (
    " WHERE stock_code = ? AND report_period = ? ORDER BY report_period, id LIMIT ?"
)
_SQL_METRICS_ALL_BY_CODE = _SELECT_METRIC_COLS + (
    " WHERE stock_code = ? ORDER BY report_period, id LIMIT ?"
)
_SQL_REPORT_PERIODS = (
    "SELECT DISTINCT report_period FROM financial_metrics WHERE stock_code = ? ORDER BY report_period"
)
# 活跃 chunk 查询（BM25 语料 + 审计）：只取 active=1 的 chunk 与 status='active' 的文档
# 注意：rag_documents 表无 stock_code/report_period 列（contracts.md §5.1），通过 documents.doc_id 关联取
_SQL_ACTIVE_CHUNKS = """
SELECT rd.chunk_id, rd.doc_id, rd.chunk_text, rd.section, rd.page, rd.content_hash,
       rd.suspicious, rd.owner_user_id,
       d.stock_code, d.report_period, d.file_name AS source_file, d.version, d.source_url
FROM rag_documents AS rd
JOIN documents AS d ON d.doc_id = rd.doc_id AND d.status = 'active'
WHERE rd.active = 1
  {extra_where}
ORDER BY rd.id
"""


def _owner_public(column: str) -> str:
    """「公共文档」判定片段（`owner_user_id` 为空 = 同步脚本 / fixture 入库的公共文档，红线 9）。"""
    return f"({column} IS NULL OR {column} = '')"


def _row_to_metric(row: sqlite3.Row) -> FinancialMetric:
    """sqlite3.Row → FinancialMetric（显式列名，避免位置错位）。"""
    return FinancialMetric(
        stock_code=row["stock_code"],
        stock_name=row["stock_name"],
        report_period=row["report_period"],
        metric_key=row["metric_key"],
        metric_name=row["metric_name"],
        value=float(row["value"]),
        unit=row["unit"],
        source_doc_id=row["source_doc_id"],
    )


def query_financial_db(
    stock_code: str,
    report_period: str | None = None,
    metrics: Sequence[str] | None = None,
    *,
    conn: sqlite3.Connection | None = None,
    db_path: Path | str | None = None,
    limit: int = 100,
) -> list[FinancialMetric]:
    """按“股票代码 + 报告期（+ 指标键）”参数化查询结构化指标（红线 2；走联合索引）。

    入参：
    - `stock_code`：必须匹配 `^\\d{6}$`（否则 `InvalidQueryParam` → 4001）；
    - `report_period`：给定则必须匹配报告期正则；缺省 = 返回该股票全部报告期（调用方决定取最新期）；
    - `metrics`：指标键列表（如 `["revenue", "debt_ratio"]`）；缺省 = 全部指标；
    - `conn` / `db_path`：复用已有只读连接，或按路径新开只读连接（缺省用 `SQLITE_PATH` / 默认库）；
    - `limit`：返回行数上限（防止一次把整表读进内存）。
    失败：入参非法 → `InvalidQueryParam`；库不可达 / SQL 失败 → `SqliteDbError`（5002）。
    """
    validate_stock_code(stock_code)
    if report_period is not None:
        validate_report_period(report_period)
    keys = validate_metric_keys(metrics)
    if limit < 1:
        raise InvalidQueryParam("limit 必须 ≥ 1")

    if keys:
        # placeholders 只生成 "?, ?, ..." 占位符（数量 = keys 长度），不拼接任何用户值
        placeholders = ", ".join("?" for _ in keys)
        if report_period is not None:
            sql = _SQL_METRICS_BY_CODE_PERIOD.format(placeholders=placeholders)
            params: list[object] = [stock_code, report_period, *keys, limit]
        else:
            sql = _SQL_METRICS_BY_CODE.format(placeholders=placeholders)
            params = [stock_code, *keys, limit]
    elif report_period is not None:
        sql = _SQL_METRICS_ALL_BY_CODE_PERIOD
        params = [stock_code, report_period, limit]
    else:
        sql = _SQL_METRICS_ALL_BY_CODE
        params = [stock_code, limit]

    own_conn = conn is None
    if conn is None:
        conn = connect_readonly(db_path)
    try:
        rows = conn.execute(sql, params).fetchall()
        return [_row_to_metric(row) for row in rows]
    except sqlite3.Error as exc:
        raise SqliteDbError(f"query_financial_db 执行失败：{exc}") from exc
    finally:
        if own_conn:
            conn.close()


def list_report_periods(
    stock_code: str,
    *,
    conn: sqlite3.Connection | None = None,
    db_path: Path | str | None = None,
) -> list[str]:
    """返回某股票在库中的全部报告期（升序，如 `["2026Q2", "2026Q3"]`）；S2 取最新期/澄清用。"""
    validate_stock_code(stock_code)
    own_conn = conn is None
    if conn is None:
        conn = connect_readonly(db_path)
    try:
        rows = conn.execute(_SQL_REPORT_PERIODS, (stock_code,)).fetchall()
        return [row["report_period"] for row in rows]
    finally:
        if own_conn:
            conn.close()


def fetch_active_chunks(
    *,
    conn: sqlite3.Connection | None = None,
    db_path: Path | str | None = None,
    stock_code: str | None = None,
    report_period: str | None = None,
    owner_user_id: str | None = None,
) -> list[dict[str, object]]:
    """读取 active chunk 列表（BM25 语料重建 / 审计 / 向量库不可用时的检索兜底）。

    - 只返回 `rag_documents.active=1` 且所属 `documents.status='active'` 的 chunk；
    - `stock_code` / `report_period` 为可选过滤（入参同样过正则，拼的是固定 `AND ... = ?` 片段）；
    - `owner_user_id`：红线 9 / S1-rag.md §4.4 在线步骤 2——只返回「公共文档或本人上传」的 chunk
      （`None` 或空串 → 只有公共文档；给了 user_id → 公共 + 该用户的私有文档）；
    - 返回 dict 列表：contracts.md §5.1 字段 + documents 关联出的 stock_code / report_period / source_file / version / source_url。
    """
    extra: list[str] = []
    params: list[object] = []
    if stock_code is not None:
        validate_stock_code(stock_code)
        extra.append("AND d.stock_code = ?")
        params.append(stock_code)
    if report_period is not None:
        validate_report_period(report_period)
        extra.append("AND d.report_period = ?")
        params.append(report_period)
    if owner_user_id:
        # 公共文档（owner 为空）或本人上传（等值）；拼的仍是固定片段，用户值走 ? 占位
        extra.append(f"AND ({_owner_public('rd.owner_user_id')} OR rd.owner_user_id = ?)")
        params.append(owner_user_id)
    else:
        # 没给用户上下文（脚本 / 评测默认）→ 只允许检索公共文档，不能把私有文档漏出去
        extra.append(f"AND {_owner_public('rd.owner_user_id')}")
    sql = _SQL_ACTIVE_CHUNKS.format(extra_where=" ".join(extra))
    own_conn = conn is None
    if conn is None:
        conn = connect_readonly(db_path)
    try:
        rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]
    except sqlite3.Error as exc:
        raise SqliteDbError(f"fetch_active_chunks 执行失败：{exc}") from exc
    finally:
        if own_conn:
            conn.close()


_SQL_NEWS_BY_STOCK = (
    "SELECT title, summary, url, source, published_at, suspicious FROM news_items"
    " WHERE stock_code = ? ORDER BY published_at DESC, id DESC LIMIT ?"
)


def fetch_news_items(
    stock_code: str,
    *,
    limit: int = 20,
    conn: sqlite3.Connection | None = None,
    db_path: Path | str | None = None,
) -> list[dict[str, object]]:
    """读某只股票最近同步的新闻（`news_items`；T1-10 / 工具 3 的“失败回退最近一次同步的数据”）。

    红线 2：代码先过正则，SQL 是固定常量 + `?` 占位；红线 12：`suspicious` 一并带出（下游知道这条不可信）。
    """
    validate_stock_code(stock_code)
    if limit < 1:
        raise InvalidQueryParam("limit 必须 ≥ 1")
    own_conn = conn is None
    if conn is None:
        conn = connect_readonly(db_path)
    try:
        rows = conn.execute(_SQL_NEWS_BY_STOCK, (stock_code, limit)).fetchall()
        return [dict(row) for row in rows]
    except sqlite3.Error as exc:
        raise SqliteDbError(f"fetch_news_items 执行失败：{exc}") from exc
    finally:
        if own_conn:
            conn.close()


def explain_query_plan(conn: sqlite3.Connection, sql: str, params: Sequence[object] = ()) -> list[str]:
    """返回 `EXPLAIN QUERY PLAN` 的 detail 行（测试断言“走索引”用；S2-infra.md §4.9）。

    只接受代码内固定 SQL 常量 + 参数（红线 2）；本函数不接收任何外部拼接的 SQL。
    """
    rows = conn.execute("EXPLAIN QUERY PLAN " + sql, tuple(params)).fetchall()
    # detail 列说明扫描方式（如 "SEARCH financial_metrics USING INDEX idx_..."）
    return [str(row["detail"]) for row in rows]


def financial_metrics_plan(conn: sqlite3.Connection) -> list[str]:
    """标准指标查询计划（`stock_code + report_period`）——供测试断言联合索引生效。"""
    return explain_query_plan(
        conn,
        "SELECT stock_code, metric_key, value FROM financial_metrics WHERE stock_code = ? AND report_period = ?",
        ("600519", "2026Q3"),
    )
