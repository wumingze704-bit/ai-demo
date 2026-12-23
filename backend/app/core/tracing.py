"""全链路可观测（契约：design/docs/S2-infra.md §4.8、contracts.md §7.2、contracts.md 红线 8）。

职责：
- `trace_id` 生成 / 透传：优先沿用入站 `X-Trace-Id`（`app.dependencies` 已写入 contextvar），
  缺失时 `uuid4().hex` 新建 —— 保证“每个请求必有 trace_id”；
- 统一节点埋点：`Tracer.emit` / `node_wrapper(name)` 记录
  `{node, status, model, latency_ms, prompt_tokens, completion_tokens, retry, error, payload_summary}`；
- 落库 `trace_events`（contracts.md §5.1 + S2-infra.md §4.8 的 `payload_summary` 列）；
- 回放：`fetch_trace_events(trace_id)` 按 id 顺序返回（供 `GET /api/trace/{trace_id}`）；
- SSE `trace` 事件体构造（contracts.md §7.2：`{type, trace_id, node, status, model, source, latency_ms, tokens, prefix_hash}`）。

安全 / 降级：
- S2-infra.md §4.11：`payload_summary` 不落 API Key、不落完整 prompt 原文 —— 只存
  `{hash, chars, preview(脱敏截断), source, prefix_hash}`；`redact_text` 统一抹掉疑似密钥；
- 红线 10：埋点写库失败只告警（`logger.warning`），**绝不阻塞业务请求**。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Callable

from app.db import sqlite_db
from app.dependencies import current_trace_id, new_trace_id

logger = logging.getLogger(__name__)

# 节点事件类型（trace_events.event）：start / done / error / skipped（与 SSE trace.status 对齐）
EVENT_START = "start"
EVENT_DONE = "done"
EVENT_ERROR = "error"
EVENT_SKIPPED = "skipped"

# payload_summary 的预览长度上限：只留“可辨认摘要”，不落完整 prompt（S2-infra.md §4.11）
PREVIEW_MAX_CHARS = 80
# 摘要里需要脱敏的键名（密钥 / 口令类）——命中时值替换为 ***（红线 1）
_SENSITIVE_KEY_HINTS = ("key", "secret", "token", "password", "passwd", "authorization", "credential")
# 常见密钥字面量形态（sk-xxx / Bearer xxx / api_key=xxx 等）——预览文本里统一抹掉
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]+"),
    re.compile(r"(?i)(api[_-]?key|token|secret|password)\s*[:=]\s*[^\s,;]+"),
    re.compile(r"\bsk-[A-Za-z0-9._\-]{6,}"),
)


def utc_now() -> datetime:
    """当前 UTC 时间（带时区）；单独抽出便于测试 / 统一时间格式。"""
    return datetime.now(timezone.utc)


def now_iso() -> str:
    """ISO8601 时间字符串（UTC，与 schema.sql 约定一致，可直接排序）。"""
    return utc_now().isoformat()


def redact_text(text: str) -> str:
    """抹掉文本中疑似密钥 / Bearer token / `api_key=...` 片段（红线 1、S2-infra.md §4.11）。"""
    cleaned = str(text)
    for pattern in _SECRET_PATTERNS:
        # 用固定占位符替换，保留上下文结构但不暴露任何真实值
        cleaned = pattern.sub("***", cleaned)
    return cleaned


def _canonical_json(value: Any) -> str:
    """把任意值转成稳定 JSON（键排序、中文不转义、不可序列化对象降级为 str）。"""
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return str(value)


def payload_hash(value: Any) -> str:
    """输入 / 输出摘要 hash（sha1 hex）：只暴露摘要指纹，不落原文（S2-infra.md §4.8 input_hash）。"""
    return hashlib.sha1(_canonical_json(value).encode("utf-8")).hexdigest()


def _strip_sensitive(value: Any) -> Any:
    """递归把敏感键（key / token / secret / password ...）的值替换为 `***`。"""
    if isinstance(value, dict):
        cleaned: dict[Any, Any] = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if any(hint in lowered for hint in _SENSITIVE_KEY_HINTS):
                cleaned[key] = "***"
            else:
                cleaned[key] = _strip_sensitive(item)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_strip_sensitive(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


def summarize_payload(
    value: Any,
    *,
    max_preview: int = PREVIEW_MAX_CHARS,
    extra: dict[str, Any] | None = None,
) -> str:
    """生成脱敏摘要 JSON：`{hash, chars, preview, ...extra}`（S2-infra.md §4.8、S2-infra.md §4.11）。

    - 不落完整 prompt / 完整响应：只存 sha1 摘要 + 长度 + 截断且脱敏后的预览；
    - `extra` 用于附加可公开字段（如 `source`、`prefix_hash`、`purpose`），同样经过脱敏。
    """
    raw_text = _canonical_json(value) if not isinstance(value, str) else value
    preview = redact_text(raw_text)[:max_preview]
    summary: dict[str, Any] = {
        "hash": payload_hash(value),
        "chars": len(raw_text),
        "preview": preview,
    }
    if extra:
        summary.update(_strip_sensitive(extra))
    return json.dumps(summary, ensure_ascii=False, sort_keys=True)


def _parse_summary(payload_summary: str | None) -> dict[str, Any]:
    """解析 `payload_summary` JSON（坏数据/空值返回空 dict，绝不抛异常影响回放）。"""
    if not payload_summary:
        return {}
    try:
        parsed = json.loads(payload_summary)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def resolve_trace_id(trace_id: str | None = None) -> str:
    """确定本次调用的 trace_id：显式入参 > 上下文（请求头透传）> 新建 uuid（红线 8）。"""
    if trace_id:
        return str(trace_id)
    context_value = current_trace_id()
    if context_value:
        return context_value
    # 不在 HTTP 请求上下文（脚本 / 后台任务 / 测试）时也必须给出 trace_id，保证全链路可串联
    return new_trace_id()

@dataclass
class TraceEvent:
    """`trace_events` 一行的事件对象（contracts.md §5.1 列 + S2-infra.md §4.8 的 payload_summary）。"""

    trace_id: str
    thread_id: str | None = None
    node: str | None = None
    event: str | None = None
    model: str | None = None
    latency_ms: int | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    retry: int = 0
    error: str | None = None
    payload_summary: str | None = None
    created_at: str = field(default_factory=now_iso)
    id: int | None = None

    @property
    def tokens(self) -> int | None:
        """总 token 数（prompt + completion）；两者都缺失时返回 None（SSE trace.tokens 用）。"""
        if self.prompt_tokens is None and self.completion_tokens is None:
            return None
        return int(self.prompt_tokens or 0) + int(self.completion_tokens or 0)

    def to_sse_trace_event(
        self,
        *,
        source: str | None = None,
        prefix_hash: str | None = None,
    ) -> dict[str, Any]:
        """转成 contracts.md §7.2 的 `trace` SSE 事件体（字段名逐字对齐，前端右栏直接消费）。"""
        summary = _parse_summary(self.payload_summary)
        # source / prefix_hash 优先用显式入参，其次从 payload_summary 里恢复（落库后仍可还原）
        effective_source = source if source is not None else summary.get("source")
        effective_prefix = prefix_hash if prefix_hash is not None else summary.get("prefix_hash")
        return {
            "type": "trace",
            "trace_id": self.trace_id,
            "node": self.node or "",
            # SSE 的 status 即节点事件（start / done / error / skipped）
            "status": self.event or "",
            "model": self.model,
            "source": effective_source,
            "latency_ms": self.latency_ms,
            "tokens": self.tokens,
            "prefix_hash": effective_prefix,
        }


class TraceStore:
    """`trace_events` 读写（写用独立 write 连接；读用只读连接——红线 2 / S2-infra.md §4.8）。"""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = db_path

    def insert(self, event: TraceEvent) -> int | None:
        """写一条埋点；失败只告警返回 None（红线 10：观测失败不能拖垮主链路）。"""
        conn = None
        try:
            conn = sqlite_db.connect_write(self.db_path)
            with conn:
                cursor = conn.execute(
                    "INSERT INTO trace_events (trace_id, thread_id, node, event, model, latency_ms,"
                    " prompt_tokens, completion_tokens, retry, error, payload_summary, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        event.trace_id,
                        event.thread_id,
                        event.node,
                        event.event,
                        event.model,
                        event.latency_ms,
                        event.prompt_tokens,
                        event.completion_tokens,
                        int(event.retry or 0),
                        # error 摘要同样脱敏 + 截断，避免异常消息里夹带密钥（红线 1）
                        redact_text(event.error)[:500] if event.error else None,
                        event.payload_summary,
                        event.created_at,
                    ),
                )
                event.id = int(cursor.lastrowid) if cursor.lastrowid is not None else None
                return event.id
        except Exception as exc:  # noqa: BLE001 - 观测是旁路，任何失败都只告警
            logger.warning("trace_events 写入失败（已忽略）：%s", redact_text(str(exc))[:200])
            return None
        finally:
            if conn is not None:
                conn.close()

    def fetch(self, trace_id: str) -> list[dict[str, Any]]:
        """按 trace_id 回放全部事件（按 id 升序；contracts.md §7.1 `GET /api/trace/{trace_id}`）。"""
        conn = None
        try:
            conn = sqlite_db.connect_readonly(self.db_path)
            rows = conn.execute(
                "SELECT id, trace_id, thread_id, node, event, model, latency_ms, prompt_tokens,"
                " completion_tokens, retry, error, payload_summary, created_at"
                " FROM trace_events WHERE trace_id = ? ORDER BY id",
                (trace_id,),
            ).fetchall()
            return [dict(row) for row in rows]
        except Exception as exc:  # noqa: BLE001 - 回放失败返回空列表（调用方给出空 events）
            logger.warning("trace_events 读取失败：%s", redact_text(str(exc))[:200])
            return []
        finally:
            if conn is not None:
                conn.close()



def _is_async(func: Callable[..., Any]) -> bool:
    """判断函数是否为协程函数（兼容被 `functools.wraps` 包装过的函数）。"""
    import inspect

    target = func
    while target is not None and not inspect.iscoroutinefunction(target):
        target = getattr(target, "__wrapped__", None)
    return inspect.iscoroutinefunction(func) or (
        target is not None and inspect.iscoroutinefunction(target)
    )


def _elapsed_ms(started: float) -> int:
    """耗时毫秒（非负整数）。"""
    return max(0, int(round((time.perf_counter() - started) * 1000)))


def _safe_input(args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    """把节点入参收敛成可摘要对象：单参数用单值，否则 `{args, kwargs}`（脱敏在摘要层统一做）。"""
    if kwargs:
        return {"args": list(args), "kwargs": kwargs}
    if len(args) == 1:
        return args[0]
    return list(args)


class Tracer:
    """一次请求 / 一个节点的埋点写入器（可带 SSE sink 实时推送 `trace` 事件）。

    - `emit(...)`：写 `trace_events` 并触发 `sink(sse_event_dict)`（S3 的 SSE 路由用它实时推右栏）；
    - `node_wrapper(name)`：装饰同步 / 异步节点函数，自动记录 start / done / error 与耗时、输入输出摘要；
    - `source` / `prefix_hash` 写进 `payload_summary`，回放时仍能还原 SSE `trace` 事件（contracts.md §7.2）。
    """

    def __init__(
        self,
        trace_id: str | None = None,
        *,
        thread_id: str | None = None,
        db_path: Path | str | None = None,
        sink: Callable[[dict[str, Any]], Any] | None = None,
        enabled: bool = True,
        store: TraceStore | None = None,
    ) -> None:
        self.trace_id = resolve_trace_id(trace_id)
        self.thread_id = thread_id
        self.store = store if store is not None else TraceStore(db_path)
        self.sink = sink
        self.enabled = enabled

    def emit(
        self,
        node: str,
        event: str = EVENT_DONE,
        *,
        model: str | None = None,
        latency_ms: int | None = None,
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
        retry: int = 0,
        error: str | None = None,
        payload: Any = None,
        payload_summary: str | None = None,
        source: str | None = None,
        prefix_hash: str | None = None,
        trace_id: str | None = None,
    ) -> TraceEvent | None:
        """记录一条节点 / LLM / 检索 / 工具事件，返回事件对象（落库失败也返回，便于 SSE 推送）。"""
        if not self.enabled:
            return None
        extra: dict[str, Any] = {}
        if source is not None:
            extra["source"] = source
        if prefix_hash is not None:
            extra["prefix_hash"] = prefix_hash
        # payload_summary 优先用调用方已生成的摘要；否则把 payload 脱敏摘要化（不落原文）
        summary = payload_summary
        if summary is None and payload is not None:
            summary = summarize_payload(payload, extra=extra or None)
        elif summary is not None and extra:
            merged = _parse_summary(summary)
            merged.update(_strip_sensitive(extra))
            summary = json.dumps(merged, ensure_ascii=False, sort_keys=True)
        trace_event = TraceEvent(
            trace_id=trace_id or self.trace_id,
            thread_id=self.thread_id,
            node=node,
            event=event,
            model=model,
            latency_ms=latency_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            retry=int(retry or 0),
            error=error,
            payload_summary=summary,
        )
        self.store.insert(trace_event)
        if self.sink is not None:
            try:
                # sink 异常同样不能影响业务（例如前端 SSE 连接已断开）
                self.sink(trace_event.to_sse_trace_event(source=source, prefix_hash=prefix_hash))
            except Exception as exc:  # noqa: BLE001
                logger.warning("trace sink 调用失败（已忽略）：%s", redact_text(str(exc))[:200])
        return trace_event


    def node_wrapper(self, name: str, *, source: str | None = None, prefix_hash: str | None = None):
        """节点埋点装饰器（S2-infra.md §4.8 `node_wrapper(name)`；同时支持同步与 async 节点函数）。

        行为：进入前记 `start`（payload=入参摘要），正常返回记 `done`（payload=返回值摘要），
        抛异常记 `error` 后原样抛出；耗时统一 `latency_ms`（毫秒）。
        """

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            if _is_async(func):
                @wraps(func)
                async def async_wrapped(*args: Any, **kwargs: Any) -> Any:
                    return await self._run_node_async(name, func, args, kwargs, source, prefix_hash)

                return async_wrapped

            @wraps(func)
            def sync_wrapped(*args: Any, **kwargs: Any) -> Any:
                return self._run_node_sync(name, func, args, kwargs, source, prefix_hash)

            return sync_wrapped

        return decorator

    def _run_node_sync(
        self,
        name: str,
        func: Callable[..., Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        source: str | None,
        prefix_hash: str | None,
    ) -> Any:
        """执行同步节点并埋点（start / done / error）。"""
        started = time.perf_counter()
        self.emit(
            name,
            EVENT_START,
            payload={"args": _safe_input(args, kwargs)},
            source=source,
            prefix_hash=prefix_hash,
        )
        try:
            result = func(*args, **kwargs)
        except Exception as exc:
            self.emit(
                name,
                EVENT_ERROR,
                latency_ms=_elapsed_ms(started),
                error=str(exc),
                payload={"error": str(exc)},
                source=source,
                prefix_hash=prefix_hash,
            )
            raise
        self.emit(
            name,
            EVENT_DONE,
            latency_ms=_elapsed_ms(started),
            payload={"result": result},
            source=source,
            prefix_hash=prefix_hash,
        )
        return result

    async def _run_node_async(
        self,
        name: str,
        func: Callable[..., Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        source: str | None,
        prefix_hash: str | None,
    ) -> Any:
        """执行 async 节点并埋点（start / done / error）。"""
        started = time.perf_counter()
        self.emit(
            name,
            EVENT_START,
            payload={"args": _safe_input(args, kwargs)},
            source=source,
            prefix_hash=prefix_hash,
        )
        try:
            result = await func(*args, **kwargs)
        except Exception as exc:
            self.emit(
                name,
                EVENT_ERROR,
                latency_ms=_elapsed_ms(started),
                error=str(exc),
                payload={"error": str(exc)},
                source=source,
                prefix_hash=prefix_hash,
            )
            raise
        self.emit(
            name,
            EVENT_DONE,
            latency_ms=_elapsed_ms(started),
            payload={"result": result},
            source=source,
            prefix_hash=prefix_hash,
        )
        return result


# ---------------------------------------------------------------------------
# 模块级便捷函数（S3 节点 / 路由 / 测试可直接用；自动取当前请求 trace_id）
# ---------------------------------------------------------------------------
def node_wrapper(
    name: str,
    *,
    trace_id: str | None = None,
    thread_id: str | None = None,
    db_path: Path | str | None = None,
    sink: Callable[[dict[str, Any]], Any] | None = None,
    source: str | None = None,
    prefix_hash: str | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """模块级节点埋点装饰器：调用时解析 trace_id（显式 > 上下文 > 新建）并委托 `Tracer.node_wrapper`。"""

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        if _is_async(func):
            @wraps(func)
            async def async_wrapped(*args: Any, **kwargs: Any) -> Any:
                tracer = Tracer(trace_id, thread_id=thread_id, db_path=db_path, sink=sink)
                return await tracer._run_node_async(name, func, args, kwargs, source, prefix_hash)

            return async_wrapped

        @wraps(func)
        def sync_wrapped(*args: Any, **kwargs: Any) -> Any:
            tracer = Tracer(trace_id, thread_id=thread_id, db_path=db_path, sink=sink)
            return tracer._run_node_sync(name, func, args, kwargs, source, prefix_hash)

        return sync_wrapped

    return decorator


def emit_trace_event(
    node: str,
    event: str = EVENT_DONE,
    *,
    trace_id: str | None = None,
    thread_id: str | None = None,
    db_path: Path | str | None = None,
    sink: Callable[[dict[str, Any]], Any] | None = None,
    **kwargs: Any,
) -> TraceEvent | None:
    """便捷写一条埋点（解析当前 trace_id 后委托 `Tracer.emit`）。"""
    tracer = Tracer(trace_id, thread_id=thread_id, db_path=db_path, sink=sink)
    return tracer.emit(node, event, **kwargs)


def fetch_trace_events(trace_id: str, *, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    """回放某条 trace 的全部事件（`GET /api/trace/{trace_id}` 的数据源；按 id 升序）。"""
    return TraceStore(db_path).fetch(trace_id)


def make_sse_trace_event(
    *,
    trace_id: str,
    node: str,
    status: str,
    model: str | None = None,
    source: str | None = None,
    latency_ms: int | None = None,
    tokens: int | None = None,
    prefix_hash: str | None = None,
) -> dict[str, Any]:
    """直接构造 contracts.md §7.2 的 `trace` SSE 事件体（字段与 `SSETraceEvent` 逐字对齐）。

    用于节点只推 SSE 不落库的轻量场景；落库场景优先用 `TraceEvent.to_sse_trace_event()`。
    """
    return {
        "type": "trace",
        "trace_id": trace_id,
        "node": node,
        "status": status,
        "model": model,
        "source": source,
        "latency_ms": latency_ms,
        "tokens": tokens,
        "prefix_hash": prefix_hash,
    }

