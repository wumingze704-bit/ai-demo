"""T2-07 验证：chat `request_id` 幂等（running→409 / done→重放 / 过期重跑）、approvals 乐观锁（重复 resume 不重复推进）、ingest 幂等辅助。

对应 DoD（TASKS.md T2-07）：重复 resume 不重复推进；重复 chat 重放/409。
契约：S2-infra.md §4.10、contracts.md §5.1（approvals / idempotency / ingest_tasks）、contracts.md §7.1（4003/4004）。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.core.idempotency import (
    APPROVAL_ENDED,
    APPROVAL_EXPIRED,
    APPROVAL_PENDING,
    APPROVAL_REJECTED,
    APPROVAL_RESUMED,
    CHAT_DONE,
    CHAT_FAILED,
    CHAT_RUNNING,
    ERROR_CODE_CONFLICT,
    ERROR_CODE_NOT_FOUND,
    ApprovalStore,
    ChatIdempotencyStore,
    compute_ingest_task_id,
    ingest_task_record,
    is_duplicate_ingest,
)
from app.db import sqlite_db
from app.rag.ingest import compute_task_id


class FakeDateTimeClock:
    """可推进的 UTC 假时钟：验证 TTL / 过期而不真的等待。"""

    def __init__(self) -> None:
        self.now = datetime(2026, 12, 20, 0, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    """临时 14 表 SQLite。"""
    path = tmp_path / "idem.sqlite"
    sqlite_db.init_schema(path)
    return path


# ---------------------------------------------------------------------------
# chat 幂等
# ---------------------------------------------------------------------------
def test_chat_idempotency_proceed_running_conflict_and_done_replay(db_path: Path) -> None:
    """S2-infra.md §4.10：首次 proceed（写 running）；running 期间重复 → conflict(4003)；done 后重复 → replay(replayed=True)。"""
    store = ChatIdempotencyStore(db_path)
    first = store.acquire("req-1", user_id="u1", thread_id="t1", trace_id="tr-1")
    assert first.action == "proceed" and first.record is not None
    assert first.record.status == CHAT_RUNNING and first.record.trace_id == "tr-1"
    assert first.record.expires_at is not None

    running = store.acquire("req-1", user_id="u1", thread_id="t1", trace_id="tr-1")
    assert running.action == "conflict" and running.error_code == ERROR_CODE_CONFLICT == "4003"
    assert running.replayed is False

    assert store.mark_done("req-1", trace_id="tr-1-done") is True
    record = store.get("req-1")
    assert record is not None and record.status == CHAT_DONE and record.trace_id == "tr-1-done"

    replay = store.acquire("req-1", user_id="u1", thread_id="t1", trace_id="tr-other")
    assert replay.action == "replay" and replay.replayed is True
    assert replay.record is not None and replay.record.trace_id == "tr-1-done"


def test_chat_idempotency_forbidden_for_other_user_and_thread_mismatch(db_path: Path) -> None:
    """红线 9：同 request_id 换 user → forbidden(4004)；同 user 换 thread → conflict(4003)（不重复执行）。"""
    store = ChatIdempotencyStore(db_path)
    store.acquire("req-2", user_id="u1", thread_id="t1")

    forbidden = store.acquire("req-2", user_id="u2", thread_id="t1")
    assert forbidden.action == "forbidden" and forbidden.error_code == ERROR_CODE_NOT_FOUND == "4004"

    mismatch = store.acquire("req-2", user_id="u1", thread_id="t-other")
    assert mismatch.action == "conflict" and mismatch.error_code == "4003"


def test_chat_idempotency_failed_or_expired_allows_new_run(db_path: Path) -> None:
    """`failed` 与过期（TTL 10 分钟）都允许同 request_id 重新占位执行；purge_expired 清理过期行。"""
    clock = FakeDateTimeClock()
    store = ChatIdempotencyStore(db_path, clock=clock)
    assert store.acquire("req-3", user_id="u1", thread_id="t1").action == "proceed"
    assert store.mark_failed("req-3") is True
    assert store.get("req-3").status == CHAT_FAILED
    again = store.acquire("req-3", user_id="u1", thread_id="t1", trace_id="tr-retry")
    assert again.action == "proceed" and again.record.trace_id == "tr-retry"

    # 完成后再过 601 秒（TTL 600s）→ 过期，允许重新占位
    store.mark_done("req-3")
    clock.advance(601)
    expired_retry = store.acquire("req-3", user_id="u1", thread_id="t1")
    assert expired_retry.action == "proceed"

    # 清理过期记录
    store.mark_done("req-3")
    clock.advance(700)
    assert store.purge_expired() >= 1
    assert store.get("req-3") is None


# ---------------------------------------------------------------------------
# HITL approvals
# ---------------------------------------------------------------------------
def test_approval_resume_applied_and_duplicate_does_not_advance_twice(db_path: Path) -> None:
    """S2-infra.md §4.10：PK 乐观锁 pending→approved→resumed；重复 resume 返回 duplicate 且 should_advance=False。"""
    store = ApprovalStore(db_path)
    created = store.create(
        "tr-appr",
        "thread-1",
        payload={"reason": "资产负债率 85% 超过安全阈值 80%", "risk_type": "high_debt"},
    )
    assert created.status == APPROVAL_PENDING and created.action_id.startswith("act_")
    assert created.payload["risk_type"] == "high_debt"

    applied = store.resume(created.action_id, "approve", idempotency_key="idem-1", thread_id="thread-1")
    assert applied.action == "applied" and applied.should_advance is True
    assert applied.status == "approved" and applied.record.decided_at is not None

    # 重复点击（同 action_id + 同决策）：不重复推进
    duplicate = store.resume(created.action_id, "approve", idempotency_key="idem-1", thread_id="thread-1")
    assert duplicate.action == "duplicate" and duplicate.should_advance is False
    assert duplicate.status == "approved"

    # S3 恢复 LangGraph 成功后 mark_resumed；之后再次 approve 仍是 duplicate
    assert store.mark_resumed(created.action_id) is True
    assert store.get(created.action_id).status == APPROVAL_RESUMED
    after_resumed = store.resume(created.action_id, "approve")
    assert after_resumed.action == "duplicate" and after_resumed.should_advance is False
    assert after_resumed.status == APPROVAL_RESUMED

    # 相反决策 → 冲突 4003
    conflict = store.resume(created.action_id, "reject")
    assert conflict.action == "conflict" and conflict.error_code == ERROR_CODE_CONFLICT == "4003"
    assert conflict.should_advance is False


def test_approval_reject_flow_and_ended_state(db_path: Path) -> None:
    """`pending → rejected → ended`：reject 不推进状态机（should_advance=False）；重复 reject 幂等。"""
    store = ApprovalStore(db_path)
    created = store.create("tr-rej", "thread-2")
    rejected = store.resume(created.action_id, "reject")
    assert rejected.action == "applied" and rejected.should_advance is False
    assert rejected.status == APPROVAL_REJECTED

    duplicate = store.resume(created.action_id, "reject")
    assert duplicate.action == "duplicate" and duplicate.should_advance is False
    # 反向决策 approve → conflict
    reverse = store.resume(created.action_id, "approve")
    assert reverse.action == "conflict" and reverse.error_code == "4003"

    assert store.mark_ended(created.action_id) is True
    assert store.get(created.action_id).status == APPROVAL_ENDED
    # rejected→ended 之后重复 reject 仍是 duplicate；approve 仍是 conflict
    after_end = store.resume(created.action_id, "reject")
    assert after_end.action == "duplicate" and after_end.should_advance is False


def test_approval_not_found_thread_mismatch_and_invalid_decision(db_path: Path) -> None:
    """不存在 → not_found(4004)；thread_id 不匹配 → forbidden(4004，红线 9)；非法 decision → ValueError。"""
    store = ApprovalStore(db_path)
    missing = store.resume("act_missing", "approve")
    assert missing.action == "not_found" and missing.error_code == "4004"

    created = store.create("tr-x", "thread-x")
    wrong_thread = store.resume(created.action_id, "approve", thread_id="thread-other")
    assert wrong_thread.action == "forbidden" and wrong_thread.error_code == "4004"
    # 归属校验失败不能改动审批状态
    assert store.get(created.action_id).status == APPROVAL_PENDING

    with pytest.raises(ValueError):
        store.resume(created.action_id, "maybe")



def test_approval_expires_after_ttl_and_expire_stale(db_path: Path) -> None:
    """S2-infra.md §4.10：pending 超过 30 分钟 → expired（resume 返回 expired，get 也自动置 expired；expire_stale 批量清理）。"""
    clock = FakeDateTimeClock()
    store = ApprovalStore(db_path, clock=clock)
    first = store.create("tr-old", "thread-old")
    clock.advance(1801)
    expired = store.resume(first.action_id, "approve")
    assert expired.action == "expired" and expired.status == APPROVAL_EXPIRED
    assert expired.error_code == ERROR_CODE_NOT_FOUND and expired.should_advance is False
    assert store.get(first.action_id).status == APPROVAL_EXPIRED

    # 未过期的 pending：expire_stale 不处理；过期的批量置 expired
    second = store.create("tr-new", "thread-new")
    clock.advance(100)
    stale_created = store.create("tr-stale", "thread-stale")
    clock.advance(1800)  # second 已过期（1900s），stale_created 也过期（1800s）
    assert store.expire_stale() >= 1
    assert store.get(second.action_id).status == APPROVAL_EXPIRED
    assert store.get(stale_created.action_id).status == APPROVAL_EXPIRED


def test_approval_payload_is_sanitized_before_storage(db_path: Path) -> None:
    """红线 1 / S2-infra.md §4.11：payload 中疑似密钥键（api_key/token）落库前脱敏为 ***。"""
    store = ApprovalStore(db_path)
    created = store.create(
        "tr-sec",
        "thread-sec",
        payload={"reason": "high_debt", "api_key": "sk-secret-should-not-store", "nested": {"token": "abc"}},
    )
    assert created.payload["api_key"] == "***"
    assert created.payload["nested"]["token"] == "***"
    assert created.payload["reason"] == "high_debt"
    conn = sqlite_db.connect_readonly(db_path)
    try:
        raw_payload = conn.execute(
            "SELECT payload FROM approvals WHERE action_id = ?", (created.action_id,)
        ).fetchone()["payload"]
    finally:
        conn.close()
    assert "sk-secret-should-not-store" not in raw_payload


# ---------------------------------------------------------------------------
# ingest 幂等辅助
# ---------------------------------------------------------------------------
def test_ingest_task_helpers_and_task_id_consistency(db_path: Path) -> None:
    """S2-infra.md §4.10：按 task_id 查 ingest_tasks；`compute_ingest_task_id` 与 S1 `compute_task_id` 同口径。"""
    content = b"fake-xlsx-bytes"
    task_id = compute_ingest_task_id(content, "600519", "2026Q3")
    assert task_id == compute_task_id(content, "600519", "2026Q3")
    assert is_duplicate_ingest(task_id, db_path=db_path) is False
    assert ingest_task_record(task_id, db_path=db_path) is None

    conn = sqlite_db.connect_write(db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO ingest_tasks (task_id, file_name, doc_id, version, chunks, status, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (task_id, "600519_2026Q3_report.xlsx", "doc-1", 1, 3, "success", "2026-12-20T00:00:00+00:00"),
            )
    finally:
        conn.close()

    assert is_duplicate_ingest(task_id, db_path=db_path) is True
    record = ingest_task_record(task_id, db_path=db_path)
    assert record is not None and record["status"] == "success" and record["chunks"] == 3

