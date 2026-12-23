"""T2-02 验证：trace_id 透传/生成、Tracer 埋点与 trace_events 回放、payload_summary 脱敏、SSE trace 事件字段。

对应 DoD（TASKS.md T2-02）：记录含 node/status/model/latency_ms/tokens/prefix_hash；可按 trace 回放。
契约：S2-infra.md §4.8、contracts.md §7.2、contracts.md 红线 8、S2-infra.md §4.11。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from app.core import tracing
from app.db import sqlite_db
from app.dependencies import request_context


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    """临时 14 表 SQLite（trace_events 可写可回放）。"""
    path = tmp_path / "trace.sqlite"
    sqlite_db.init_schema(path)
    return path


def test_resolve_trace_id_prefers_explicit_then_context() -> None:
    """红线 8：显式入参 > 请求上下文（X-Trace-Id 透传）> 新建 uuid4 hex（32 位）。"""
    assert tracing.resolve_trace_id("explicit-trace") == "explicit-trace"
    with request_context("ctx-trace"):
        assert tracing.resolve_trace_id() == "ctx-trace"
        # 显式值优先于请求上下文
        assert tracing.resolve_trace_id("explicit-2") == "explicit-2"
    generated = tracing.resolve_trace_id()
    assert len(generated) == 32 and all(ch in "0123456789abcdef" for ch in generated)


def test_tracer_emit_persists_and_replays_sse_fields(db_path: Path) -> None:
    """埋点落 trace_events；SSE trace 事件体字段与 contracts.md §7.2 逐字一致；回放可还原 source/prefix_hash。"""
    sink_events: list[dict] = []
    tracer = tracing.Tracer("trace-1", thread_id="t1", db_path=db_path, sink=sink_events.append)
    event = tracer.emit(
        "financial_agent",
        "done",
        model="deepseek-flash",
        latency_ms=120,
        prompt_tokens=300,
        completion_tokens=50,
        retry=1,
        payload={"query": "茅台营收"},
        source="SQLite",
        prefix_hash="abc123",
    )
    assert event is not None and event.id is not None

    rows = tracing.fetch_trace_events("trace-1", db_path=db_path)
    assert len(rows) == 1
    row = rows[0]
    # contracts.md §5.1 / S2-infra.md §4.8 列：node/event/model/latency/tokens/retry/payload_summary
    assert row["trace_id"] == "trace-1" and row["thread_id"] == "t1"
    assert row["node"] == "financial_agent" and row["event"] == "done"
    assert row["model"] == "deepseek-flash" and row["latency_ms"] == 120
    assert row["prompt_tokens"] == 300 and row["completion_tokens"] == 50 and row["retry"] == 1
    summary = json.loads(row["payload_summary"])
    assert summary["source"] == "SQLite" and summary["prefix_hash"] == "abc123"
    assert "hash" in summary and "chars" in summary and "preview" in summary

    # SSE trace 事件体（contracts.md §7.2）：字段集合完全一致
    sse = sink_events[0]
    assert set(sse) == {
        "type", "trace_id", "node", "status", "model",
        "source", "latency_ms", "tokens", "prefix_hash",
    }
    assert sse["type"] == "trace" and sse["status"] == "done"
    assert sse["tokens"] == 350  # prompt + completion
    assert sse["source"] == "SQLite" and sse["prefix_hash"] == "abc123"

    # 回放（GET /api/trace/{trace_id}）：用落库行重建 SSE 事件，source/prefix_hash 仍可还原
    rebuilt = tracing.TraceEvent(
        trace_id=row["trace_id"],
        thread_id=row["thread_id"],
        node=row["node"],
        event=row["event"],
        model=row["model"],
        latency_ms=row["latency_ms"],
        prompt_tokens=row["prompt_tokens"],
        completion_tokens=row["completion_tokens"],
        retry=row["retry"],
        payload_summary=row["payload_summary"],
    ).to_sse_trace_event()
    assert rebuilt["source"] == "SQLite" and rebuilt["prefix_hash"] == "abc123"


def test_payload_summary_redacts_secrets(db_path: Path) -> None:
    """S2-infra.md §4.11 / 红线 1：payload_summary 不落 API Key / Bearer token（只留脱敏摘要 + 截断预览）。"""
    tracer = tracing.Tracer("t-secret", db_path=db_path)
    tracer.emit(
        "router",
        payload={
            "api_key": "sk-super-secret-123456",
            "messages": [{"role": "user", "content": "key sk-another-secret-999999"}],
            "note": "Authorization: Bearer abc.def.ghi",
        },
    )
    raw = tracing.fetch_trace_events("t-secret", db_path=db_path)[0]["payload_summary"]
    assert "sk-super-secret" not in raw
    assert "sk-another-secret" not in raw
    assert "abc.def.ghi" not in raw
    summary = json.loads(raw)
    assert summary["preview"]  # 仍有可辨认摘要预览
    # 摘要 char 数 / hash 保留，便于排查长度与比对
    assert summary["chars"] > 0 and len(summary["hash"]) == 40


def test_node_wrapper_sync_and_async(db_path: Path) -> None:
    """`node_wrapper(name)`：同步 / 异步节点都记 start → done/error，含 latency_ms 与入出摘要。"""
    tracer = tracing.Tracer("trace-node", db_path=db_path)

    @tracer.node_wrapper("sync_node", source="SQLite")
    def sync_node(x: int) -> dict:
        return {"value": x * 2}

    @tracer.node_wrapper("async_node")
    async def async_node(x: int) -> int:
        return x + 1

    @tracer.node_wrapper("boom")
    def boom() -> None:
        raise RuntimeError("bad")

    assert sync_node(21) == {"value": 42}
    assert asyncio.run(async_node(1)) == 2
    with pytest.raises(RuntimeError):
        boom()

    rows = tracing.fetch_trace_events("trace-node", db_path=db_path)
    assert [(r["node"], r["event"]) for r in rows] == [
        ("sync_node", "start"),
        ("sync_node", "done"),
        ("async_node", "start"),
        ("async_node", "done"),
        ("boom", "start"),
        ("boom", "error"),
    ]
    done_rows = [r for r in rows if r["event"] == "done"]
    assert all(r["latency_ms"] is not None and r["latency_ms"] >= 0 for r in done_rows)
    assert all(r["payload_summary"] for r in rows)
    error_row = next(r for r in rows if r["event"] == "error")
    assert error_row["error"] == "bad"


def test_trace_insert_failure_is_best_effort(tmp_path: Path) -> None:
    """红线 10：观测是旁路——db_path 不可写时 emit 不抛异常，fetch 返回空列表。"""
    tracer = tracing.Tracer("t-bad", db_path=tmp_path)  # 目录路径 → sqlite 打不开
    event = tracer.emit("node", "done")
    assert event is not None  # 事件对象仍返回（供 SSE 推送 / 调用方使用）
    assert tracing.fetch_trace_events("t-bad", db_path=tmp_path) == []


def test_make_sse_trace_event_fields() -> None:
    """`make_sse_trace_event` 产出的字段与 contracts.md §7.2 / SSETraceEvent 一致（静态前缀 hash 可携带）。"""
    event = tracing.make_sse_trace_event(
        trace_id="t",
        node="router",
        status="done",
        model="deepseek-flash",
        source="缓存",
        latency_ms=5,
        tokens=10,
        prefix_hash="p",
    )
    assert set(event) == {
        "type", "trace_id", "node", "status", "model",
        "source", "latency_ms", "tokens", "prefix_hash",
    }
    assert event["type"] == "trace" and event["source"] == "缓存" and event["prefix_hash"] == "p"

