"""离线入库流水线（契约：S1-rag.md §4.4 离线步骤 3–7；S2-infra.md §4.10；contracts.md §5.1/§5.2）。

一条文档的入库流程（`ingest_file`）：
1. 解析 → 语义切分（`parser.parse_file` → `chunker.chunk_document`）；
2. 元数据：`doc_id = sha1(file_name)`；`version` 同 doc_id 递增（S1-rag.md §4.4 离线步骤 5）；
3. 幂等：`task_id = sha1(file_content) + stock_code + report_period`（S2-infra.md §4.10）——同 task_id 重复上传直接
   `skipped_duplicate`；同 doc_id 文件内容指纹未变也跳过；
4. Embedding（`rag.embedding`，失败走本地哈希兜底并 degraded）；
5. 写 Qdrant `financial_docs`（payload 全字段 + active=true；新版本先把旧版本 `active=false`）；
   Qdrant 不可达 → 降级：只写 SQLite（BM25 兜底，degraded=true，红线 10）；
6. 同步写 SQLite：`documents`（新版本 active，旧版本 inactive）+ `rag_documents`（chunk 语料，旧版本 active=0）
   + `ingest_tasks`（审计：success / skipped / failed）。
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from app.db import sqlite_db
from app.db.vector_store import FinancialChunkPoint, VectorStore, VectorStoreUnavailable, default_vector_store
from app.rag.chunker import chunk_document
from app.rag.embedding import EmbeddingClient, default_embedding_client
from app.rag.parser import parse_file
from app.rag.scan import scan_many
from app.rag.sections import filter_report_blocks

logger = logging.getLogger(__name__)

# ---- 固定 SQL 常量（红线 2：只允许代码常量 + ? 占位）----
_SQL_FIND_TASK = (
    "SELECT task_id, file_name, doc_id, version, chunks, status FROM ingest_tasks WHERE task_id = ?"
)
_SQL_LATEST_DOC = "SELECT version, content_hash FROM documents WHERE doc_id = ? ORDER BY version DESC LIMIT 1"
_SQL_DEACTIVATE_DOCS = "UPDATE documents SET status = 'inactive' WHERE doc_id = ? AND status = 'active'"
_SQL_DEACTIVATE_CHUNKS = "UPDATE rag_documents SET active = 0 WHERE doc_id = ? AND active = 1"
_SQL_INSERT_DOC = (
    "INSERT INTO documents (doc_id, file_name, stock_code, report_period, version, content_hash, status, created_at,"
    " source, source_url, published_at, owner_user_id)"
    " VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?)"
)
_SQL_INSERT_CHUNK = (
    "INSERT INTO rag_documents (doc_id, chunk_id, chunk_text, section, page, content_hash, active,"
    " suspicious, owner_user_id)"
    " VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)"
)
_SQL_INSERT_TASK = (
    "INSERT INTO ingest_tasks (task_id, file_name, doc_id, version, chunks, status, created_at)"
    " VALUES (?, ?, ?, ?, ?, ?, ?)"
)


@dataclass
class IngestResult:
    """一次入库的结果（对应 contracts.md §7.1 `POST /api/upload` 响应字段 + 审计信息）。"""

    task_id: str
    doc_id: str
    version: int
    chunks: int
    skipped_duplicate: bool
    status: str            # success / skipped / failed
    degraded: bool = False  # True = 走了降级（embedding 本地兜底 或 Qdrant 不可用）
    vector_written: bool = False  # 是否成功写入 Qdrant
    note: str | None = None
    error: str | None = None
    file_name: str = ""      # 原文件名（CLI 摘要 / 审计展示）


# ---------------------------------------------------------------------------
# 标识与指纹（S1-rag.md §4.4 离线步骤 5；S2-infra.md §4.10 入库任务幂等）
# ---------------------------------------------------------------------------
def compute_doc_id(file_name: str, *, source: str = "", key: str | None = None) -> str:
    """`doc_id` 计算（S1-rag.md §4.4 离线步骤 6：`doc_id = sha1(来源 + 公告 id 或文件名)`）。

    - 上传文档（`source=""`）：`sha1(file_name)`，与 S1 之前的实现保持一致；
    - 巨潮定期报告（`source="cninfo"`，`key=公告 id`）：`sha1("cninfo:<announcement_id>")`——
      用公告 id 而不是文件名，改标题 / 重下载同一份公告仍然是同一个 `doc_id`（版本号才递增）。
    """
    digest_input = f"{source}:{key}" if source else (key or file_name)
    return hashlib.sha1(digest_input.encode("utf-8")).hexdigest()


def compute_file_hash(content: bytes) -> str:
    """文件内容指纹（documents.content_hash）：sha1(文件字节)。"""
    return hashlib.sha1(content).hexdigest()


def compute_task_id(content: bytes, stock_code: str, report_period: str) -> str:
    """`task_id = sha1(file_content) + stock_code + report_period`（S2-infra.md §4.10）。"""
    # 用分隔符拼接后整体 sha1，避免不同字段拼接歧义（如 code=12/period=3 与 code=1/period=23）
    raw = hashlib.sha1(content).hexdigest() + f"|{stock_code}|{report_period}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def build_chunk_id(doc_id: str, version: int, index: int) -> str:
    """chunk_id = `doc_id:v{version}:{index:03d}`（版本内唯一；换版本即新 chunk_id，旧版本置 active=0）。"""
    return f"{doc_id}:v{version}:{index:03d}"


def _now_iso() -> str:
    """UTC ISO8601 时间戳（与 schema.sql 约定一致）。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _record_task(
    db_path: Path | str | None,
    task_id: str,
    file_name: str,
    doc_id: str,
    version: int,
    chunks: int,
    status: str,
) -> None:
    """写 `ingest_tasks`（审计；幂等：同 task_id 已存在则忽略）。"""
    conn = sqlite_db.connect_write(db_path)
    try:
        conn.execute(
            _SQL_INSERT_TASK,
            (task_id, file_name, doc_id, version, chunks, status, _now_iso()),
        )
        conn.commit()
    except Exception as exc:  # noqa: BLE001 - 审计写入失败不影响主结果，只记日志
        logger.warning("写 ingest_tasks 失败（忽略）：%s", exc)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def ingest_file(
    file_path: Path | str,
    stock_code: str,
    report_period: str,
    *,
    db_path: Path | str | None = None,
    vector_store: VectorStore | None = None,
    embedding_client: EmbeddingClient | None = None,
    task_id: str | None = None,
    ocr_enabled: bool = False,
    source: str = "upload",
    source_url: str = "",
    published_at: str | None = None,
    owner_user_id: str | None = None,
    doc_key: str | None = None,
    section_filter: bool = False,
) -> IngestResult:
    """入库单个文件（.xlsx / .pdf / .md），返回 `IngestResult`（幂等 / 版本 / 降级信息）。

    入参：
    - `file_path`：待入库文件；`stock_code` / `report_period` 必须过正则（非法抛 `InvalidQueryParam` → 4001）；
    - `db_path`：SQLite 路径（缺省 `SQLITE_PATH` / 默认 `backend/data/app.sqlite`）；
    - `vector_store` / `embedding_client`：可注入（测试用 local Qdrant + 本地 embedding）；缺省按 `.env` 构造；
    - `task_id`：`POST /api/upload` 外部传入时使用；缺省按 S2-infra.md §4.10 公式计算；
    - `source` / `source_url` / `published_at`：文档来源（`cninfo` / `upload` / `fixture`）与公告链接、日期；
    - `owner_user_id`：为空 = 公共文档（同步脚本 / fixture），非空 = 上传者私有（红线 9）；
    - `doc_key`：`doc_id` 的去重键（默认文件名；巨潮公告传公告 id，见 `compute_doc_id`）；
    - `section_filter`：True 时先做**章节截取**（`rag.sections.filter_report_blocks`，S1-rag.md §3.4：只留
      管理层讨论与分析 / 重要事项 / 风险因素等 + 三大报表主表，跳过财务附注）；用户上传的普通文档保持 False。
    失败：入参非法直接抛（不建任务记录）；解析/写入异常 → 记录 `ingest_tasks.status='failed'` 并返回 failed 结果。
    """
    # 红线 2：入参先过正则，非法直接拒绝（不产生任何 DB 副作用）
    sqlite_db.validate_stock_code(stock_code)
    sqlite_db.validate_report_period(report_period)

    path = Path(file_path)
    content = path.read_bytes()
    file_hash = compute_file_hash(content)
    # 上传文档沿用 sha1(file_name)；外部公告用 sha1("cninfo:<公告 id>")（S1-rag.md §4.4 离线步骤 6）
    origin = "" if source in ("", "upload") else source
    doc_id = compute_doc_id(path.name, source=origin, key=doc_key or path.name)
    resolved_task_id = task_id or compute_task_id(content, stock_code, report_period)

    # 幂等：14 表 DDL 全部 IF NOT EXISTS，每次调用执行一次开销很小（保证空库也能入库）
    sqlite_db.init_schema(db_path)

    version = 1
    conn = sqlite_db.connect_write(db_path)
    try:
        # S2-infra.md §4.10 入库任务幂等：同 task_id 已入库 → 直接返回 skipped_duplicate（不重复推进）
        existing = conn.execute(_SQL_FIND_TASK, (resolved_task_id,)).fetchone()
        if existing is not None:
            return IngestResult(
                task_id=resolved_task_id,
                doc_id=str(existing["doc_id"]),
                version=int(existing["version"]),
                chunks=int(existing["chunks"]),
                skipped_duplicate=True,
                status="skipped",
                note="task_id 已存在（幂等跳过）",
                file_name=path.name,
            )
        # S1-rag.md §4.4 离线步骤 5：同 doc_id 内容指纹未变 → 跳过（skipped_duplicate）
        latest = conn.execute(_SQL_LATEST_DOC, (doc_id,)).fetchone()
        if latest is not None and str(latest["content_hash"]) == file_hash:
            latest_version = int(latest["version"])
            _record_task(db_path, resolved_task_id, path.name, doc_id, latest_version, 0, "skipped")
            return IngestResult(
                task_id=resolved_task_id,
                doc_id=doc_id,
                version=latest_version,
                chunks=0,
                skipped_duplicate=True,
                status="skipped",
                note="文件内容指纹未变化（skipped_duplicate）",
                file_name=path.name,
            )
        # 新版本号：同 doc_id 递增（无历史版本 → 1）
        version = int(latest["version"]) + 1 if latest is not None else 1
    finally:
        conn.close()

    try:
        # 1) 解析 → 2) 语义切分（表格整表一个 chunk）
        parsed = parse_file(path, ocr_enabled=ocr_enabled)
        if section_filter:
            # S1-rag.md §3.4 章节截取：定期报告只入目标章节 + 三大报表主表（命中率写日志）
            parsed, stats = filter_report_blocks(parsed)
            logger.info(
                "章节截取 %s：kept=%d/%d hit_rate=%.2f",
                path.name,
                stats.kept_blocks,
                stats.total_blocks,
                stats.hit_rate,
            )
        chunks = chunk_document(parsed)
        if not chunks:
            raise ValueError("文档解析后没有可用内容（chunks=0）")
        # 红线 12 / S1-rag.md §3.5：先扫描再入库（命中不删除，只标 suspicious 交给下游）
        suspicious_flags = scan_many([chunk.text for chunk in chunks])

        # 3) Embedding（无 API / 调用失败 → 本地哈希兜底并 degrade）
        embedder = embedding_client or default_embedding_client()
        embed_result = embedder.embed([chunk.text for chunk in chunks])
        degraded = embed_result.degraded
        vectors = embed_result.vectors

        # 4) 写 Qdrant：新版本先把旧版本 payload 标 active=false；不可达 → 降级只写 SQLite（红线 10）
        store = vector_store or default_vector_store()
        vector_written = False
        try:
            if version > 1:
                store.mark_doc_version_inactive(doc_id, keep_version=version)
            point_items: list[tuple[FinancialChunkPoint, list[float]]] = []
            for chunk, vector, flag in zip(chunks, vectors, suspicious_flags):
                point = FinancialChunkPoint(
                    doc_id=doc_id,
                    chunk_id=build_chunk_id(doc_id, version, chunk.index),
                    stock_code=stock_code,
                    report_period=report_period,
                    section=chunk.section,
                    page=chunk.page,
                    source_file=path.name,
                    version=version,
                    content_hash=chunk.content_hash,
                    text=chunk.text,
                    active=True,
                    source_url=source_url,          # citation 的链接来源（S1-rag.md §4.4 在线步骤 7）
                    suspicious=flag,                # 红线 12：扫描标记写进 payload
                    owner_user_id=owner_user_id,    # 红线 9：归属过滤
                )
                point_items.append((point, vector))
            store.upsert_financial_chunks(point_items)
            vector_written = True
        except VectorStoreUnavailable as exc:
            degraded = True
            logger.warning("Qdrant 不可用，本次仅写 SQLite（BM25 + SQLite 兜底，已降级）：%s", exc)

        # 5) 写 SQLite（单事务：documents 旧版本 inactive → 新版本 active；rag_documents 同步；ingest_tasks 审计）
        now = _now_iso()
        conn = sqlite_db.connect_write(db_path)
        try:
            with conn:  # 事务：任一语句失败整体回滚，避免半成品数据
                conn.execute(_SQL_DEACTIVATE_DOCS, (doc_id,))
                conn.execute(_SQL_DEACTIVATE_CHUNKS, (doc_id,))
                conn.execute(
                    _SQL_INSERT_DOC,
                    (
                        doc_id,
                        path.name,
                        stock_code,
                        report_period,
                        version,
                        file_hash,
                        now,
                        source or "upload",
                        source_url,
                        published_at,
                        owner_user_id,
                    ),
                )
                conn.executemany(
                    _SQL_INSERT_CHUNK,
                    [
                        (
                            doc_id,
                            build_chunk_id(doc_id, version, chunk.index),
                            chunk.text,
                            chunk.section,
                            chunk.page,
                            chunk.content_hash,
                            1 if flag else 0,
                            owner_user_id,
                        )
                        for chunk, flag in zip(chunks, suspicious_flags)
                    ],
                )
                conn.execute(
                    _SQL_INSERT_TASK,
                    (resolved_task_id, path.name, doc_id, version, len(chunks), "success", now),
                )
        finally:
            conn.close()

        return IngestResult(
            task_id=resolved_task_id,
            doc_id=doc_id,
            version=version,
            chunks=len(chunks),
            skipped_duplicate=False,
            status="success",
            degraded=degraded,
            vector_written=vector_written,
            note="OK" if vector_written else "Qdrant 不可用，已降级为本地 BM25 + SQLite",
            file_name=path.name,
        )
    except Exception as exc:  # noqa: BLE001 - 任何失败都记录 failed 审计并返回结构化结果（不裸抛给上层）
        logger.warning("文档入库失败：%s", exc)
        _record_task(db_path, resolved_task_id, path.name, doc_id, version, 0, "failed")
        return IngestResult(
            task_id=resolved_task_id,
            doc_id=doc_id,
            version=version,
            chunks=0,
            skipped_duplicate=False,
            status="failed",
            degraded=True,
            error=f"{type(exc).__name__}: {exc}",
            file_name=path.name,
        )
