"""幂等与状态机（契约：design/docs/S2-infra.md §4.10、contracts.md §5.1、contracts.md §7.1）。

三块职责（S2 T2-07）：
1. **`POST /api/chat` 幂等**（`idempotency` 表，TTL 10 分钟）：
   - 同 `request_id` + 状态 `running` → 409 语义（`action="conflict"`，错误码 4003）；
   - 状态 `done` → 直接重放缓存结果（`action="replay"`，`replayed=True`）；
   - 同 `request_id` 但 `user_id` 不同 → `action="forbidden"`（4004，红线 9 数据隔离）；
   - 过期 / `failed` → 允许重新占位（`action="proceed"`）；
2. **HITL 审批幂等**（`approvals` 表；`action_id` 主键乐观锁）：
   - `pending → approved → resumed` 或 `pending → rejected → ended`；`pending` 超过 30 分钟 → `expired`；
   - `UPDATE approvals SET status=? WHERE action_id=? AND status='pending'`（PK 乐观锁）保证
     **重复 resume 不重复推进 LangGraph 状态**；重复请求返回 `action="duplicate"`、`should_advance=False`；
   - `idempotency_key` 由请求 schema 保证非空（S3），真正的防重锚点是 `action_id` 的乐观锁 + 状态检查；
3. **入库幂等辅助**：读取 `ingest_tasks` 按 `task_id` 判断是否已处理（内容指纹去重已在 S1 `rag/ingest.py` 落地）。

并发 / 错误：状态迁移用 `BEGIN IMMEDIATE` 事务保证检查-更新原子；时间统一 UTC ISO8601；`clock` 可注入便于测试过期。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Literal
from uuid import uuid4

from app.db import sqlite_db

logger = logging.getLogger(__name__)

# S2-infra.md §4.10：chat 幂等 TTL 10 分钟；HITL 审批 TTL 30 分钟
CHAT_TTL_S = 600
APPROVAL_TTL_S = 1800
# contracts.md §7.1 错误码：4003 幂等冲突；4004 资源不存在 / 无权访问
ERROR_CODE_CONFLICT = "4003"
ERROR_CODE_NOT_FOUND = "4004"

# idempotency.status
CHAT_RUNNING = "running"
CHAT_DONE = "done"
CHAT_FAILED = "failed"

# approvals.status（S2-infra.md §4.10 流转：pending → approved → resumed / pending → rejected → ended；expired）
APPROVAL_PENDING = "pending"
APPROVAL_APPROVED = "approved"
APPROVAL_REJECTED = "rejected"
APPROVAL_EXPIRED = "expired"
APPROVAL_RESUMED = "resumed"
APPROVAL_ENDED = "ended"

_SENSITIVE_KEY_HINTS = ("key", "secret", "token", "password", "passwd", "credential")


def _utc_now() -> datetime:
    """当前 UTC 时间（带时区）。"""
    return datetime.now(timezone.utc)


def _parse_iso(value: str | None) -> datetime | None:
    """解析 ISO8601 时间（无时区按 UTC 处理）；非法返回 None。"""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _sanitize_payload(value: Any) -> Any:
    """审批 payload 入库前脱敏：密钥类键值置 `***`（红线 1 / S2-infra.md §4.11）。"""
    if isinstance(value, dict):
        cleaned: dict[Any, Any] = {}
        for key, item in value.items():
            if any(hint in str(key).lower() for hint in _SENSITIVE_KEY_HINTS):
                cleaned[key] = "***"
            else:
                cleaned[key] = _sanitize_payload(item)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_sanitize_payload(item) for item in value]
    return value


@dataclass(frozen=True)
class ChatIdempotencyRecord:
    """`idempotency` 表一行（contracts.md §5.1）。"""

    request_id: str
    user_id: str
    thread_id: str | None
    status: str
    trace_id: str | None
    created_at: str
    expires_at: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "ChatIdempotencyRecord":
        """sqlite3.Row → 记录对象（显式列名）。"""
        return cls(
            request_id=row["request_id"],
            user_id=row["user_id"],
            thread_id=row["thread_id"],
            status=row["status"],
            trace_id=row["trace_id"],
            created_at=row["created_at"],
            expires_at=row["expires_at"],
        )


@dataclass(frozen=True)
class ChatIdempotencyDecision:
    """chat 幂等判定结果（S3 路由按 action 决定 409 / 重放 / 放行 / 4004）。"""

    action: Literal["proceed", "conflict", "replay", "forbidden"]
    record: ChatIdempotencyRecord | None = None
    error_code: str | None = None
    replayed: bool = False


@dataclass(frozen=True)
class ApprovalRecord:
    """`approvals` 表一行（contracts.md §5.1；`payload` 已解析为 dict / None）。"""

    action_id: str
    trace_id: str
    thread_id: str
    status: str
    payload: dict[str, Any] | None
    created_at: str
    decided_at: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "ApprovalRecord":
        """sqlite3.Row → 记录对象；payload 容错解析（坏 JSON 当作 None）。"""
        raw_payload = row["payload"]
        payload: dict[str, Any] | None = None
        if raw_payload:
            try:
                parsed = json.loads(raw_payload)
                payload = parsed if isinstance(parsed, dict) else None
            except (TypeError, ValueError):
                payload = None
        return cls(
            action_id=row["action_id"],
            trace_id=row["trace_id"],
            thread_id=row["thread_id"],
            status=row["status"],
            payload=payload,
            created_at=row["created_at"],
            decided_at=row["decided_at"],
        )


@dataclass(frozen=True)
class ResumeDecision:
    """HITL resume 的判定结果（`should_advance=True` 才允许推进 LangGraph 状态）。"""

    action: Literal["applied", "duplicate", "conflict", "not_found", "expired", "forbidden"]
    record: ApprovalRecord | None = None
    should_advance: bool = False
    error_code: str | None = None
    status: str | None = None


def new_action_id() -> str:
    """生成 `action_id`（`act_` + 12 位 hex，与 contracts.md §7.2 示例 `act_...` 风格一致）。"""
    return "act_" + uuid4().hex[:12]


class ChatIdempotencyStore:
    """`idempotency` 表读写（S2-infra.md §4.10：同 request_id 防重 / 409 / 重放；TTL 10 分钟）。"""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        ttl_s: int = CHAT_TTL_S,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.db_path = db_path
        self.ttl_s = int(ttl_s)
        self._clock = clock or _utc_now

    def _now(self) -> datetime:
        """当前时间（UTC；测试注入假时钟验证 TTL）。"""
        now = self._clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return now

    def _is_expired(self, record: ChatIdempotencyRecord, now: datetime) -> bool:
        """记录是否过期（`expires_at` 为空视为不过期）。"""
        expires = _parse_iso(record.expires_at)
        return expires is not None and now >= expires

    def get(self, request_id: str) -> ChatIdempotencyRecord | None:
        """按 request_id 查记录（不存在返回 None）。"""
        conn = sqlite_db.connect_readonly(self.db_path)
        try:
            row = conn.execute(
                "SELECT request_id, user_id, thread_id, status, trace_id, created_at, expires_at"
                " FROM idempotency WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            return ChatIdempotencyRecord.from_row(row) if row is not None else None
        finally:
            conn.close()

    def acquire(
        self,
        request_id: str,
        *,
        user_id: str,
        thread_id: str | None,
        trace_id: str | None = None,
    ) -> ChatIdempotencyDecision:
        """原子占位：proceed（新请求/过期/failed）｜conflict（running）｜replay（done）｜forbidden（换了 user）。

        用 `BEGIN IMMEDIATE` 保证“检查 + 写入”原子，避免并发同 request_id 都通过检查。
        """
        now = self._now()
        now_iso = now.isoformat()
        expires_iso = (now + timedelta(seconds=self.ttl_s)).isoformat()
        conn = sqlite_db.connect_write(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT request_id, user_id, thread_id, status, trace_id, created_at, expires_at"
                " FROM idempotency WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if row is not None:
                record = ChatIdempotencyRecord.from_row(row)
                reusable = self._is_expired(record, now) or record.status == CHAT_FAILED
                if not reusable:
                    # 红线 9：不同 user 复用同一 request_id → 视为越权（4004），不泄露是否存在
                    if record.user_id != user_id:
                        conn.rollback()
                        return ChatIdempotencyDecision(
                            action="forbidden", record=record, error_code=ERROR_CODE_NOT_FOUND
                        )
                    # 同一 request_id 但 thread_id 不一致 → 幂等冲突（4003）
                    if record.thread_id and thread_id and record.thread_id != thread_id:
                        conn.rollback()
                        return ChatIdempotencyDecision(
                            action="conflict", record=record, error_code=ERROR_CODE_CONFLICT
                        )
                    if record.status == CHAT_RUNNING:
                        # S2-infra.md §4.10：running → 409（不重复执行）
                        conn.rollback()
                        return ChatIdempotencyDecision(
                            action="conflict", record=record, error_code=ERROR_CODE_CONFLICT
                        )
                    if record.status == CHAT_DONE:
                        # S2-infra.md §4.10：done → 直接重放缓存结果（SSE replayed=true）
                        conn.rollback()
                        return ChatIdempotencyDecision(
                            action="replay", record=record, replayed=True
                        )
                    # 其它未知状态按冲突处理（保守，不重复执行）
                    conn.rollback()
                    return ChatIdempotencyDecision(
                        action="conflict", record=record, error_code=ERROR_CODE_CONFLICT
                    )
            # 新请求 / 过期 / failed → 写入（或覆盖）running 占位
            conn.execute(
                "INSERT OR REPLACE INTO idempotency"
                " (request_id, user_id, thread_id, status, trace_id, created_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (request_id, user_id, thread_id, CHAT_RUNNING, trace_id, now_iso, expires_iso),
            )
            conn.commit()
            new_record = ChatIdempotencyRecord(
                request_id=request_id,
                user_id=user_id,
                thread_id=thread_id,
                status=CHAT_RUNNING,
                trace_id=trace_id,
                created_at=now_iso,
                expires_at=expires_iso,
            )
            return ChatIdempotencyDecision(action="proceed", record=new_record)
        except Exception:
            # 任何异常回滚事务，避免留下半成品占位
            conn.rollback()
            raise
        finally:
            conn.close()


    def mark_done(self, request_id: str, *, trace_id: str | None = None) -> bool:
        """标记请求完成（之后同 request_id 再来走 `replay` 重放）。"""
        return self._mark_status(request_id, CHAT_DONE, trace_id=trace_id)

    def mark_failed(self, request_id: str, *, trace_id: str | None = None) -> bool:
        """标记请求失败（`failed` 状态允许同 request_id 重新执行）。"""
        return self._mark_status(request_id, CHAT_FAILED, trace_id=trace_id)

    def _mark_status(self, request_id: str, status: str, *, trace_id: str | None = None) -> bool:
        """更新状态（可选补充 trace_id），返回是否命中行。"""
        conn = sqlite_db.connect_write(self.db_path)
        try:
            with conn:
                if trace_id:
                    cursor = conn.execute(
                        "UPDATE idempotency SET status = ?, trace_id = ? WHERE request_id = ?",
                        (status, trace_id, request_id),
                    )
                else:
                    cursor = conn.execute(
                        "UPDATE idempotency SET status = ? WHERE request_id = ?",
                        (status, request_id),
                    )
                return cursor.rowcount > 0
        finally:
            conn.close()

    def purge_expired(self) -> int:
        """删除已过期记录（离线清理；返回删除行数）。"""
        now_iso = self._now().isoformat()
        conn = sqlite_db.connect_write(self.db_path)
        try:
            with conn:
                cursor = conn.execute(
                    "DELETE FROM idempotency WHERE expires_at IS NOT NULL AND expires_at <= ?",
                    (now_iso,),
                )
                return int(cursor.rowcount or 0)
        finally:
            conn.close()


class ApprovalStore:
    """`approvals` 表读写（S2-infra.md §4.10：HITL interrupt → pending；resume 用 PK 乐观锁防重复推进）。

    状态流转：`pending → approved → resumed` ｜ `pending → rejected → ended` ｜ `pending → expired`（TTL 30 分钟）。
    """

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        ttl_s: int = APPROVAL_TTL_S,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.db_path = db_path
        self.ttl_s = int(ttl_s)
        self._clock = clock or _utc_now

    def _now(self) -> datetime:
        """当前 UTC 时间（测试可注入假时钟）。"""
        now = self._clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return now

    def _is_stale(self, record: ApprovalRecord, now: datetime) -> bool:
        """pending 记录是否超过 TTL（`created_at + ttl_s`）。"""
        created = _parse_iso(record.created_at)
        if created is None:
            return False
        return now >= created + timedelta(seconds=self.ttl_s)

    def create(
        self,
        trace_id: str,
        thread_id: str,
        *,
        payload: dict[str, Any] | None = None,
        action_id: str | None = None,
    ) -> ApprovalRecord:
        """interrupt 时创建 pending 审批记录（`action_id` 缺省自动生成 `act_...`）。"""
        aid = action_id or new_action_id()
        created_at = self._now().isoformat()
        # payload 先脱敏再落库（不含密钥；S2-infra.md §4.11）
        payload_json = (
            json.dumps(_sanitize_payload(payload), ensure_ascii=False, sort_keys=True)
            if payload is not None
            else None
        )
        conn = sqlite_db.connect_write(self.db_path)
        try:
            with conn:
                conn.execute(
                    "INSERT INTO approvals (action_id, trace_id, thread_id, status, payload, created_at,"
                    " decided_at) VALUES (?, ?, ?, ?, ?, ?, NULL)",
                    (aid, trace_id, thread_id, APPROVAL_PENDING, payload_json, created_at),
                )
            return ApprovalRecord(
                action_id=aid,
                trace_id=trace_id,
                thread_id=thread_id,
                status=APPROVAL_PENDING,
                payload=_sanitize_payload(payload) if payload is not None else None,
                created_at=created_at,
                decided_at=None,
            )
        finally:
            conn.close()

    def get(self, action_id: str) -> ApprovalRecord | None:
        """按 action_id 查审批记录；pending 超时自动置为 `expired`（S2-infra.md §4.10 自动结束）。"""
        conn = sqlite_db.connect_write(self.db_path)
        try:
            row = conn.execute(
                "SELECT action_id, trace_id, thread_id, status, payload, created_at, decided_at"
                " FROM approvals WHERE action_id = ?",
                (action_id,),
            ).fetchone()
            if row is None:
                return None
            record = ApprovalRecord.from_row(row)
            if record.status == APPROVAL_PENDING and self._is_stale(record, self._now()):
                with conn:
                    conn.execute(
                        "UPDATE approvals SET status = ? WHERE action_id = ? AND status = ?",
                        (APPROVAL_EXPIRED, action_id, APPROVAL_PENDING),
                    )
                record = replace(record, status=APPROVAL_EXPIRED)
            return record
        finally:
            conn.close()


    def resume(
        self,
        action_id: str,
        decision: str,
        *,
        idempotency_key: str | None = None,
        thread_id: str | None = None,
    ) -> ResumeDecision:
        """处理 `POST /api/chat/resume` 的审批决策（幂等：重复请求不会重复推进状态机）。

        - `decision`：`approve` / `reject`（其它值抛 `ValueError`，路由层映射 4001）；
        - `thread_id` 给定则校验归属（红线 9：不匹配 → `forbidden` 4004）；
        - 用 `UPDATE ... WHERE action_id=? AND status='pending'` 的 PK 乐观锁抢占；
          抢到 → `applied`（approve 时 `should_advance=True`，由 S3 恢复 LangGraph 后调 `mark_resumed`）；
          没抢到 → `duplicate`（同决策重复点击）或 `conflict`（相反决策 4003）；
        - 超过 30 分钟的 pending → 自动置 `expired` 并返回 `expired`（4004）；
        - `idempotency_key`：按 contracts.md §7.1 由请求必带；真正的防重锚点是 `action_id` 的乐观锁与状态检查，
          因此这里不额外落库该 key（表结构 contracts.md §5.1 无此列），仅保留签名供 S3 透传 / 打日志。
        """
        if decision not in ("approve", "reject"):
            raise ValueError(f"非法 decision：{decision!r}（只允许 approve / reject）")
        target_status = APPROVAL_APPROVED if decision == "approve" else APPROVAL_REJECTED
        now = self._now()
        now_iso = now.isoformat()
        conn = sqlite_db.connect_write(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT action_id, trace_id, thread_id, status, payload, created_at, decided_at"
                " FROM approvals WHERE action_id = ?",
                (action_id,),
            ).fetchone()
            if row is None:
                conn.rollback()
                return ResumeDecision(action="not_found", error_code=ERROR_CODE_NOT_FOUND)
            record = ApprovalRecord.from_row(row)
            # 红线 9：thread_id 归属校验（防止拿别人的 action_id 恢复别人的会话）
            if thread_id is not None and record.thread_id != thread_id:
                conn.rollback()
                return ResumeDecision(
                    action="forbidden", record=record, error_code=ERROR_CODE_NOT_FOUND
                )
            # S2-infra.md §4.10：pending 超过 30 分钟 → expired（自动结束，不再允许恢复）
            if record.status == APPROVAL_PENDING and self._is_stale(record, now):
                conn.execute(
                    "UPDATE approvals SET status = ? WHERE action_id = ? AND status = ?",
                    (APPROVAL_EXPIRED, action_id, APPROVAL_PENDING),
                )
                conn.commit()
                return ResumeDecision(
                    action="expired",
                    record=replace(record, status=APPROVAL_EXPIRED),
                    error_code=ERROR_CODE_NOT_FOUND,
                    status=APPROVAL_EXPIRED,
                )
            # S2-infra.md §4.10 乐观锁：只有 pending 能被改为 approved/rejected
            cursor = conn.execute(
                "UPDATE approvals SET status = ?, decided_at = ? WHERE action_id = ? AND status = ?",
                (target_status, now_iso, action_id, APPROVAL_PENDING),
            )
            if cursor.rowcount == 1:
                conn.commit()
                updated = replace(record, status=target_status, decided_at=now_iso)
                return ResumeDecision(
                    action="applied",
                    record=updated,
                    # 只有 approve 才需要 S3 恢复 LangGraph；reject → 走 ended（不推进）
                    should_advance=(decision == "approve"),
                    status=target_status,
                )
            # 乐观锁未命中：已经被其它请求处理过 → 幂等返回 / 冲突
            conn.rollback()
            existing_status = record.status
            if existing_status == APPROVAL_EXPIRED:
                return ResumeDecision(
                    action="expired", record=record, error_code=ERROR_CODE_NOT_FOUND, status=existing_status
                )
            same_decision = (
                decision == "approve" and existing_status in (APPROVAL_APPROVED, APPROVAL_RESUMED)
            ) or (
                decision == "reject" and existing_status in (APPROVAL_REJECTED, APPROVAL_ENDED)
            )
            if same_decision:
                # 重复点击 / 重试：返回已有结果，should_advance=False（不重复推进状态机）
                return ResumeDecision(
                    action="duplicate", record=record, should_advance=False, status=existing_status
                )
            return ResumeDecision(
                action="conflict",
                record=record,
                should_advance=False,
                error_code=ERROR_CODE_CONFLICT,
                status=existing_status,
            )
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


    def mark_resumed(self, action_id: str) -> bool:
        """`approved → resumed`（S3 成功恢复 LangGraph 后调用；仅 approved 可迁移）。"""
        conn = sqlite_db.connect_write(self.db_path)
        try:
            with conn:
                cursor = conn.execute(
                    "UPDATE approvals SET status = ? WHERE action_id = ? AND status = ?",
                    (APPROVAL_RESUMED, action_id, APPROVAL_APPROVED),
                )
                return cursor.rowcount > 0
        finally:
            conn.close()

    def mark_ended(self, action_id: str) -> bool:
        """`rejected → ended`（用户拒绝 / 恢复失败终止；也允许 `approved → ended` 记录异常终止）。"""
        conn = sqlite_db.connect_write(self.db_path)
        try:
            with conn:
                cursor = conn.execute(
                    "UPDATE approvals SET status = ? WHERE action_id = ? AND status IN (?, ?)",
                    (APPROVAL_ENDED, action_id, APPROVAL_REJECTED, APPROVAL_APPROVED),
                )
                return cursor.rowcount > 0
        finally:
            conn.close()

    def expire_stale(self) -> int:
        """扫描全部 pending 并把超过 TTL 的置为 `expired`（定时清理 / 测试用；返回更新条数）。"""
        now = self._now()
        conn = sqlite_db.connect_write(self.db_path)
        try:
            rows = conn.execute(
                "SELECT action_id, trace_id, thread_id, status, payload, created_at, decided_at"
                " FROM approvals WHERE status = ?",
                (APPROVAL_PENDING,),
            ).fetchall()
            records = [ApprovalRecord.from_row(row) for row in rows]
            stale_ids = [record.action_id for record in records if self._is_stale(record, now)]
            if not stale_ids:
                return 0
            placeholders = ", ".join("?" for _ in stale_ids)
            with conn:
                # stale_ids 来自数据库自身主键（非用户输入）；占位符仍参数化（红线 2）
                conn.execute(
                    f"UPDATE approvals SET status = ? WHERE status = ? AND action_id IN ({placeholders})",
                    (APPROVAL_EXPIRED, APPROVAL_PENDING, *stale_ids),
                )
            return len(stale_ids)
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 入库幂等辅助（S2-infra.md §4.10：task_id 幂等；S1 ingest 已实现跳过逻辑，这里提供查询 / 复用入口）
# ---------------------------------------------------------------------------
def ingest_task_record(task_id: str, *, db_path: Path | str | None = None) -> dict[str, Any] | None:
    """按 task_id 查 `ingest_tasks`（已存在 → 重复入库应返回 `skipped_duplicate`）。"""
    conn = sqlite_db.connect_readonly(db_path)
    try:
        row = conn.execute(
            "SELECT task_id, file_name, doc_id, version, chunks, status, created_at"
            " FROM ingest_tasks WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def is_duplicate_ingest(task_id: str, *, db_path: Path | str | None = None) -> bool:
    """`ingest_tasks` 是否已有该 task_id（入库幂等判定）。"""
    return ingest_task_record(task_id, db_path=db_path) is not None


def compute_ingest_task_id(content: bytes, stock_code: str, report_period: str) -> str:
    """复用 S1 的 task_id 口径：`sha1(sha1(file_content) + stock_code + report_period)`（S2-infra.md §4.10）。"""
    from app.rag.ingest import compute_task_id

    return compute_task_id(content, stock_code, report_period)

