"""同步脚本 `sync_market_data`（T1-10；S1-rag.md §3.3；红线 13 外部数据出站）。

用法：
```
python -m app.scripts.sync_market_data --pool default --periods 8 [--filings] [--news] [--refresh] [--snapshot]
```
流程：拉股票信息 → 拉最近 N 期原始科目 → upsert `financial_metrics`（原始科目 + 单期派生指标）→ 写 `sync_runs`；
`--filings` 下载定期报告（1 份年报 + 2 份季报 / 半年报）并入库；`--news` 同步新闻；`--snapshot` 导出快照。

要点：
- **幂等增量**：唯一键 `(stock_code, report_period, metric_key)` 覆盖同一行；已有报告期默认跳过，`--refresh` 才重拉；
- **部分失败**：单只股票失败不影响其它只，错误进 `sync_runs.errors`，退出码区分 全成功 0 / 部分失败 1 / 全失败 2；
- **写库口径**：写连接统一 WAL + busy_timeout=5000（`sqlite_db.connect_write`，contracts.md §5.1）；
- **快照**：`--snapshot` 复制 `app.sqlite`（先 wal_checkpoint）+ `qdrant/` 到 `data/snapshots/<日期>/`（不进 git，红线 1）；
- **健康检查**：`sync_health()` 返回每类数据最近一次成功同步时间与 `stale` 标记（`/healthz.market_data` 用，S3 接）。
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import shutil
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from app.config import Settings
from app.db import sqlite_db
from app.db.vector_store import FINANCIAL_DOCS, VectorStore
from app.market_data.factory import build_providers
from app.market_data.models import FilingMeta, NewsItem, RawStatementItem, StockInfo
from app.market_data.normalize import derive_metrics, period_sort_key
from app.rag.ingest import ingest_file
from app.rag.scan import scan_text

logger = logging.getLogger(__name__)

# ---- 固定 SQL 常量（红线 2：只允许代码常量 + ? 占位）----
_SQL_UPSERT_STOCK = (
    "INSERT INTO stocks (stock_code, stock_name, aliases, industry, exchange, list_date, updated_at)"
    " VALUES (?, ?, ?, ?, ?, ?, ?)"
    " ON CONFLICT(stock_code) DO UPDATE SET"
    " stock_name = excluded.stock_name, industry = excluded.industry,"
    " exchange = excluded.exchange, list_date = excluded.list_date, updated_at = excluded.updated_at"
)
_SQL_UPSERT_METRIC = (
    "INSERT INTO financial_metrics"
    " (stock_code, stock_name, report_period, metric_key, metric_name, value, unit, source, fetched_at)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
    " ON CONFLICT(stock_code, report_period, metric_key) DO UPDATE SET"
    " stock_name = excluded.stock_name, metric_name = excluded.metric_name, value = excluded.value,"
    " unit = excluded.unit, source = excluded.source, fetched_at = excluded.fetched_at"
)
_SQL_EXISTING_PERIODS = "SELECT DISTINCT report_period FROM financial_metrics WHERE stock_code = ?"
_SQL_UPSERT_NEWS = (
    "INSERT INTO news_items"
    " (stock_code, title, summary, url, source, published_at, fetched_at, content_hash, suspicious)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
    " ON CONFLICT(stock_code, content_hash) DO NOTHING"
)
_SQL_INSERT_RUN = (
    "INSERT INTO sync_runs"
    " (run_id, started_at, finished_at, scope, stocks_ok, stocks_failed, rows_upserted, errors, status)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_SQL_LATEST_SYNC = (
    "SELECT scope, MAX(finished_at) AS last_ok FROM sync_runs"
    " WHERE status IN ('success', 'partial') GROUP BY scope"
)
# 旧 seed 样例文件名特征（`300750_2026Q3_report.xlsx` / `.pdf`）——T1-11 入库真实年报前清掉
_SEED_FILE_PATTERN = re.compile(r"^\d{6}_\d{4}(Q[1-4]|H1|FY)_report\.(xlsx|pdf)$", re.IGNORECASE)
_FILING_PERIOD_RE = re.compile(r"(\d{4})\s*年?.*?(年度报告|半年度报告|第一季度报告|第三季度报告)")
_FILING_SUFFIX = {"年度报告": "FY", "半年度报告": "H1", "第一季度报告": "Q1", "第三季度报告": "Q3"}


def _now_iso() -> str:
    """UTC ISO8601 时间戳（与 schema.sql 约定一致）。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def report_period_from_filing(meta: FilingMeta) -> str | None:
    """从公告标题推报告期（如 `贵州茅台2025年年度报告` → `2025FY`）；认不出返回 None。

    为什么不用公告日期：年报次年 4 月才发，按发布日期归期会差一年；标题里的年份就是报告期所属年份。
    """
    match = _FILING_PERIOD_RE.search(meta.title)
    if not match:
        return None
    year, kind_text = match.group(1), match.group(2)
    suffix = _FILING_SUFFIX.get(kind_text)
    return f"{year}{suffix}" if suffix else None


@dataclass
class SyncOutcome:
    """一次同步的结果（写 `sync_runs` + CLI 退出码 + 打印摘要）。"""

    run_id: str
    scope: str
    stocks_ok: int = 0
    stocks_failed: int = 0
    rows_upserted: int = 0
    errors: list[dict[str, str]] = field(default_factory=list)

    @property
    def status(self) -> str:
        """success（全成功）/ partial（有成功也有失败）/ failed（全失败）。"""
        if self.stocks_failed == 0:
            return "success"
        return "partial" if self.stocks_ok > 0 else "failed"

    @property
    def exit_code(self) -> int:
        """CLI 退出码：0 全部成功、1 部分失败、2 全部失败。"""
        return {"success": 0, "partial": 1, "failed": 2}[self.status]


def _record_run(conn: sqlite3.Connection, outcome: SyncOutcome, started_at: str) -> None:
    """把一次同步写进 `sync_runs`（审计；/healthz 读最近一次成功时间）。"""
    conn.execute(
        _SQL_INSERT_RUN,
        (
            outcome.run_id,
            started_at,
            _now_iso(),
            outcome.scope,
            outcome.stocks_ok,
            outcome.stocks_failed,
            outcome.rows_upserted,
            json.dumps(outcome.errors, ensure_ascii=False),
            outcome.status,
        ),
    )


def _upsert_stocks(conn: sqlite3.Connection, stocks: Iterable[StockInfo], now: str) -> int:
    """写 `stocks`（upsert；不改 `aliases`，别名由人工 / 后续阶段维护）。"""
    rows = [
        (stock.stock_code, stock.stock_name, json.dumps(stock.aliases, ensure_ascii=False),
         stock.industry, stock.exchange, stock.list_date, now)
        for stock in stocks
    ]
    conn.executemany(_SQL_UPSERT_STOCK, rows)
    return len(rows)


def sync_financials(
    settings: Settings,
    *,
    codes: list[str] | None = None,
    periods: int = 8,
    refresh: bool = False,
    db_path: Path | str | None = None,
    providers: Any = None,
) -> SyncOutcome:
    """同步财报：股票信息 + 最近 `periods` 期原始科目 + 单期派生指标（幂等增量，部分失败不中断）。"""
    db = db_path or settings.sqlite_file
    sqlite_db.init_schema(db)
    providers = providers or build_providers(settings)
    pool = codes if codes is not None else settings.stock_pool_codes
    outcome = SyncOutcome(run_id=uuid.uuid4().hex, scope="financials")
    started_at = _now_iso()
    now = started_at
    conn = sqlite_db.connect_write(db)
    try:
        for code in pool:
            try:
                # 1) 股票信息（名称 / 行业 / 交易所 / 上市日期）
                stocks = providers.financial.list_stocks([code])
                _upsert_stocks(conn, stocks, now)
                name = stocks[0].stock_name if stocks else ""
                # 2) 已有报告期（增量：默认跳过，--refresh 才重拉）
                existing = {row["report_period"] for row in conn.execute(_SQL_EXISTING_PERIODS, (code,))}
                items = providers.financial.fetch_statements(code, periods)
                if not refresh:
                    items = [item for item in items if item.report_period not in existing]
                # 3) 单期派生指标（红线 4：代码算，不让模型算）
                derived: list[RawStatementItem] = []
                for period in sorted({item.report_period for item in items}, key=period_sort_key):
                    period_items = [item for item in items if item.report_period == period]
                    derived.extend(derive_metrics(code, period, period_items))
                rows = [
                    (
                        item.stock_code, name, item.report_period, item.metric_key, item.metric_name,
                        item.value, item.unit, "calculated" if item.raw_key.startswith("derived:") else "akshare", now,
                    )
                    for item in [*items, *derived]
                ]
                conn.executemany(_SQL_UPSERT_METRIC, rows)
                conn.commit()
                outcome.rows_upserted += len(rows)
                outcome.stocks_ok += 1
            except Exception as exc:  # noqa: BLE001 - 单只失败不影响其它股票（部分失败是常态）
                conn.rollback()
                logger.warning("同步 %s 失败：%s", code, exc)
                outcome.stocks_failed += 1
                outcome.errors.append({"stock_code": code, "error": f"{type(exc).__name__}: {exc}"[:300]})
        _record_run(conn, outcome, started_at)
        conn.commit()
    finally:
        conn.close()
    return outcome


def sync_news(
    settings: Settings,
    *,
    codes: list[str] | None = None,
    limit: int = 20,
    db_path: Path | str | None = None,
    providers: Any = None,
) -> SyncOutcome:
    """同步新闻快照到 `news_items`（`content_hash` 去重；命注入特征的标 `suspicious`，红线 12）。"""
    db = db_path or settings.sqlite_file
    sqlite_db.init_schema(db)
    providers = providers or build_providers(settings)
    pool = codes if codes is not None else settings.stock_pool_codes
    outcome = SyncOutcome(run_id=uuid.uuid4().hex, scope="news")
    started_at = _now_iso()
    conn = sqlite_db.connect_write(db)
    try:
        for code in pool:
            try:
                items: list[NewsItem] = providers.news.fetch_news(code, limit)
                rows = [
                    (
                        code, item.title, item.summary, item.url, item.source, item.published_at,
                        started_at, item.content_hash, 1 if scan_text(f"{item.title}\n{item.summary}") else 0,
                    )
                    for item in items
                ]
                before = conn.total_changes
                conn.executemany(_SQL_UPSERT_NEWS, rows)
                conn.commit()
                outcome.rows_upserted += conn.total_changes - before
                outcome.stocks_ok += 1
            except Exception as exc:  # noqa: BLE001 - 单只失败继续
                conn.rollback()
                logger.warning("同步新闻 %s 失败：%s", code, exc)
                outcome.stocks_failed += 1
                outcome.errors.append({"stock_code": code, "error": f"{type(exc).__name__}: {exc}"[:300]})
        _record_run(conn, outcome, started_at)
        conn.commit()
    finally:
        conn.close()
    return outcome


def _pick_filings(metas: list[FilingMeta]) -> list[FilingMeta]:
    """契约 §5.3 口径：最近 1 份年报 + 最近 2 份季报 / 半年报（按日期倒序、按公告 id 去重）。"""
    seen: set[str] = set()
    unique: list[FilingMeta] = []
    for meta in sorted(metas, key=lambda item: item.published_at, reverse=True):
        key = meta.announcement_id or meta.url or meta.title
        if key in seen:
            continue
        seen.add(key)
        unique.append(meta)
    annual = [meta for meta in unique if meta.kind == "FY"][:1]
    interim = [meta for meta in unique if meta.kind in ("H1", "Q1", "Q3")][:2]
    return annual + interim


def purge_legacy_seed(db_path: Path | str | None = None, vector_store: VectorStore | None = None) -> int:
    """清掉旧 seed 样例语料（`300750_2026Q3_report.xlsx` 这类）在 SQLite 与 Qdrant 里的痕迹（T1-11）。

    返回删掉的 doc_id 数量；真实年报（`source=cninfo`）与 fixture 文档不受影响。
    """
    db = Path(db_path) if db_path else sqlite_db.resolve_db_path(None)
    if not db.exists():
        return 0
    conn = sqlite_db.connect_write(db)
    try:
        rows = conn.execute("SELECT DISTINCT doc_id, file_name FROM documents").fetchall()
        seed_docs = [row["doc_id"] for row in rows if _SEED_FILE_PATTERN.match(str(row["file_name"]))]
        if not seed_docs:
            return 0
        conn.executemany("DELETE FROM rag_documents WHERE doc_id = ?", [(doc_id,) for doc_id in seed_docs])
        conn.executemany("DELETE FROM documents WHERE doc_id = ?", [(doc_id,) for doc_id in seed_docs])
        conn.commit()
    finally:
        conn.close()
    if vector_store is not None:
        try:
            vector_store.delete_doc_ids(seed_docs)
        except Exception as exc:  # noqa: BLE001 - Qdrant 不可达不影响 SQLite 清理（红线 10 降级）
            logger.warning("清理 Qdrant 旧 seed 语料失败（忽略）：%s", exc)
    logger.info("已清理旧 seed 语料：%d 份文档", len(seed_docs))
    return len(seed_docs)


def sync_filings(
    settings: Settings,
    *,
    codes: list[str] | None = None,
    db_path: Path | str | None = None,
    providers: Any = None,
    vector_store: VectorStore | None = None,
    embedding_client: Any = None,
    since_days: int = 540,
) -> SyncOutcome:
    """下载并入库定期报告（每只 1 份年报 + 2 份季报 / 半年报；T1-11）。

    流程：`list_filings` → 下载 PDF 到 `data/filings`（不进 git）→ `ingest_file`（`source=cninfo`、
    带 `source_url` / `published_at`、`owner_user_id=None` 公共文档）→ 扫描 / 入库 / 写 `ingest_tasks`。
    入库前先清旧 seed 语料（S1-rag.md §3.3 第 3 条）。
    """
    db = db_path or settings.sqlite_file
    sqlite_db.init_schema(db)
    providers = providers or build_providers(settings)
    pool = codes if codes is not None else settings.stock_pool_codes
    outcome = SyncOutcome(run_id=uuid.uuid4().hex, scope="filings")
    started_at = _now_iso()
    purge_legacy_seed(db, vector_store)
    since = date.today() - timedelta(days=since_days)
    for code in pool:
        try:
            metas = providers.filings.list_filings(code, {"FY", "H1", "Q1", "Q3"}, since)
            chosen = _pick_filings(metas)
            ingested = 0
            for meta in chosen:
                period = report_period_from_filing(meta)
                if not period:
                    logger.info("公告标题认不出报告期，跳过：%s", meta.title)
                    continue
                try:
                    pdf_path = settings.filings_path / f"{code}_{meta.announcement_id or meta.published_at}.pdf"
                    if not pdf_path.is_file():
                        providers.filings.download(meta, pdf_path)
                    result = ingest_file(
                        pdf_path,
                        code,
                        period,
                        db_path=db,
                        vector_store=vector_store,
                        embedding_client=embedding_client,
                        source="cninfo",
                        source_url=meta.url,
                        published_at=meta.published_at,
                        owner_user_id=None,      # 同步脚本下载的定期报告是公共文档
                        doc_key=meta.announcement_id or pdf_path.name,
                        section_filter=True,     # S1-rag.md §3.4：定期报告只入目标章节 + 三大报表主表
                    )
                except Exception as exc:  # noqa: BLE001 - 单份报告失败不拖垮整只股票（部分失败语义）
                    logger.warning("同步定期报告失败 %s %s：%s", code, meta.title, exc)
                    outcome.errors.append(
                        {"stock_code": code, "title": meta.title, "error": f"{type(exc).__name__}: {exc}"[:300]}
                    )
                    continue
                if result.status == "success" or result.skipped_duplicate:
                    ingested += 1
                else:
                    logger.warning("入库失败 %s %s：%s", code, meta.title, result.error)
            outcome.rows_upserted += ingested
            # 至少入库了一份才算这只股票成功（全部失败记 stocks_failed）
            if ingested:
                outcome.stocks_ok += 1
            else:
                outcome.stocks_failed += 1
        except Exception as exc:  # noqa: BLE001 - 单只失败继续
            logger.warning("同步定期报告 %s 失败：%s", code, exc)
            outcome.stocks_failed += 1
            outcome.errors.append({"stock_code": code, "error": f"{type(exc).__name__}: {exc}"[:300]})
    conn = sqlite_db.connect_write(db)
    try:
        _record_run(conn, outcome, started_at)
        conn.commit()
    finally:
        conn.close()
    return outcome


def sync_health(settings: Settings | None = None, db_path: Path | str | None = None) -> dict[str, Any]:
    """数据新鲜度：每类数据最近一次成功同步时间 + 新闻 `stale` 标记（contracts.md §7.1 `/healthz.market_data`）。

    `stale` 只是标记（新闻超过 `NEWS_STALE_HOURS` 未更新），**不影响 /healthz 整体 status**。
    """
    settings = settings or Settings()
    db = Path(db_path) if db_path else settings.sqlite_file
    last_sync: dict[str, str] = {}
    if db.exists():
        conn = sqlite_db.connect_readonly(db)
        try:
            for row in conn.execute(_SQL_LATEST_SYNC).fetchall():
                last_sync[str(row["scope"])] = str(row["last_ok"] or "")
        except sqlite3.Error as exc:  # 老库没有 sync_runs 表：按“没同步过”处理
            logger.info("读取 sync_runs 失败（按未同步处理）：%s", exc)
        finally:
            conn.close()
    news_last = last_sync.get("news") or ""
    news_stale = True
    if news_last:
        try:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(news_last)
            news_stale = age > timedelta(hours=settings.news_stale_hours)
        except ValueError:
            news_stale = True
    return {
        "last_sync": last_sync,
        "news_stale": news_stale,
        "stale": news_stale,
        "news_stale_hours": settings.news_stale_hours,
    }


def snapshot_dir_for(settings: Settings, db_path: Path) -> Path:
    """快照目录：`SNAPSHOT_PATH` > `data/snapshots/<今天>`（契约 §5.3）。"""
    if settings.snapshot_dir is not None:
        return settings.snapshot_dir
    return db_path.parent / "snapshots" / date.today().isoformat()


def export_snapshot(
    settings: Settings,
    *,
    db_path: Path | str | None = None,
    snapshot_dir: Path | str | None = None,
) -> Path:
    """导出快照 `data/snapshots/<日期>/`（`app.sqlite` + `qdrant/`；契约 §5.3，不进 git 红线 1）。

    先 `wal_checkpoint(TRUNCATE)` 把 WAL 合并回主库再复制，避免复制到半提交状态。
    """
    db = Path(db_path) if db_path else settings.sqlite_file
    target = Path(snapshot_dir) if snapshot_dir else snapshot_dir_for(settings, db)
    target.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    shutil.copy2(db, target / "app.sqlite")
    qdrant_dir = settings.qdrant_dir
    if qdrant_dir.is_dir():
        shutil.copytree(qdrant_dir, target / "qdrant", dirs_exist_ok=True)
    logger.info("快照已导出：%s", target)
    return target


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：`--pool default --periods 8 [--filings] [--news] [--refresh] [--snapshot]`。"""
    parser = argparse.ArgumentParser(description="同步外部数据（财报 / 新闻 / 定期报告）到本地库")
    parser.add_argument("--pool", default="default", help="股票池：default（STOCK_POOL）或逗号分隔代码")
    parser.add_argument("--periods", type=int, default=8, help="每只股票同步最近几期财报")
    parser.add_argument("--filings", action="store_true", help="同时下载并入库定期报告（PDF）")
    parser.add_argument("--news", action="store_true", help="同时同步新闻到 news_items")
    parser.add_argument("--refresh", action="store_true", help="重拉已有报告期（财报更正场景）")
    parser.add_argument("--snapshot", action="store_true", help="同步后导出一份快照（data/snapshots/<日期>/）")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    settings = Settings()
    codes = None if args.pool == "default" else [c.strip() for c in args.pool.split(",") if c.strip()]
    outcomes: list[SyncOutcome] = [sync_financials(settings, codes=codes, periods=args.periods, refresh=args.refresh)]
    if args.news:
        outcomes.append(sync_news(settings, codes=codes))
    if args.filings:
        outcomes.append(sync_filings(settings, codes=codes))
    if args.snapshot:
        export_snapshot(settings)
    summary = [
        {
            "scope": o.scope,
            "status": o.status,
            "stocks_ok": o.stocks_ok,
            "stocks_failed": o.stocks_failed,
            "rows_upserted": o.rows_upserted,
            "errors": o.errors,
        }
        for o in outcomes
    ]
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    # 退出码取最严重的一个（全成功 0 / 部分失败 1 / 全失败 2）
    return max(o.exit_code for o in outcomes) if outcomes else 0


if __name__ == "__main__":
    raise SystemExit(main())
