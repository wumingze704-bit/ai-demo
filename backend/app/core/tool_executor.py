"""安全工具执行器（契约：design/docs/S2-infra.md §4.5 执行链、contracts.md 红线 5、contracts.md §5.1 `tool_calls`）。

`SafeToolExecutor.execute` 执行链（按 S2-infra.md §4.5 顺序）：
1. `allowed_tools[intent]` 白名单校验（越权 → `tool_denied`，status=`denied`）；
2. JSON Schema / Pydantic 参数校验（失败 → 通过 `args_retry_fn` 把错误回给模型重生成 **最多 1 次**）；
3. 单轮预算：全局 `max_calls_per_turn=5` + 单工具上限（超限熔断 → `tool_budget_exceeded`，status=`budget_exceeded`）；
4. `asyncio.wait_for(timeout=10s)`（同步 handler 放线程池执行）超时 → 指数退避重试 1 次 → 仍失败 → 降级；
5. 缓存 / 幂等：`cache_ttl>0` 的工具命中缓存时 `source="缓存"`（sentiment 60s / query_financial_db 10min / RAG 5min）；
6. 统一结果封装 `{ok, data, source, confidence, latency_ms, error}`（`ToolResult.to_dict()`）；
7. **全量留痕**：每次调用（成功 / 拒绝 / schema 错 / 超时 / 熔断）都写 `tool_calls`（trace_id、tool、
   args_hash、status、latency_ms、error）——只落参数 hash，不落原始入参（S2-infra.md §4.11）。

降级 / 容错（红线 10）：`tool_calls` 写库失败只告警；handler 网络 / 依赖异常统一转成 `ok=False` 结果，不向图抛异常。
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from pydantic import BaseModel, ValidationError

from app.core.cache import Cache, MemoryStore, make_cache_key
from app.core.tracing import Tracer, now_iso, redact_text, resolve_trace_id
from app.db import sqlite_db
from app.tools.builtin import ToolContext, build_default_registry
from app.tools.registry import (
    MAX_TOOL_CALLS_PER_TURN,
    TOOL_TIMEOUT_S,
    RegisteredTool,
    ToolError,
    ToolExecutionError,
    ToolPayload,
    ToolRegistry,
    ToolUnavailableError,
)

logger = logging.getLogger(__name__)

# S2-infra.md §4.5 / 红线 5：参数校验失败重试 ≤1 次；超时重试 1 次（指数退避）
MAX_SCHEMA_RETRIES = 1
TIMEOUT_RETRIES = 1
DEFAULT_BACKOFF_BASE_S = 0.25

# tool_calls.status 取值（schema.sql 注释对齐 07 / 红线 5）
STATUS_OK = "ok"
STATUS_DENIED = "denied"
STATUS_SCHEMA_ERROR = "schema_error"
STATUS_TIMEOUT = "timeout"
STATUS_BUDGET_EXCEEDED = "budget_exceeded"
STATUS_ERROR = "error"


def hash_args(args: Any) -> str:
    """参数摘要（sha1 hex）：`tool_calls.args_hash` 只落摘要不落原文（S2-infra.md §4.11 脱敏）。"""
    try:
        canonical = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        canonical = str(args)
    return hashlib.sha1(canonical.encode("utf-8")).hexdigest()


def _elapsed_ms(started: float) -> int:
    """耗时毫秒（非负整数）。"""
    return max(0, int(round((time.perf_counter() - started) * 1000)))


@dataclass
class ToolResult:
    """工具执行结果（统一 envelope：`{ok, data, source, confidence, latency_ms, error}`）。"""

    ok: bool
    data: Any = None
    source: str = ""               # 缓存 / SQLite / RAG / Mock / 降级 / 计算工具 / 规则
    confidence: float = 0.0
    latency_ms: int = 0
    error: str | None = None       # 失败原因（脱敏后；不含密钥 / 原始入参）
    status: str = STATUS_OK        # ok / denied / schema_error / timeout / budget_exceeded / error
    tool: str = ""
    cached: bool = False           # 是否命中缓存（source 同步标 "缓存"）
    degraded: bool = False         # 红线 10：是否走了降级路径

    def to_dict(self) -> dict[str, Any]:
        """Agent observation 使用的统一结构（S2-infra.md §4.5 步骤 6，字段逐字对齐）。"""
        return {
            "ok": self.ok,
            "data": self.data,
            "source": self.source,
            "confidence": self.confidence,
            "latency_ms": self.latency_ms,
            "error": self.error,
        }

    def to_cache(self) -> dict[str, Any]:
        """可 JSON 序列化的缓存值（供内存 / Redis 缓存复用）。"""
        return {
            "ok": self.ok,
            "data": self.data,
            "source": self.source,
            "confidence": self.confidence,
            "error": self.error,
            "status": self.status,
            "degraded": self.degraded,
        }

    @classmethod
    def from_cache(cls, payload: Mapping[str, Any]) -> "ToolResult":
        """从缓存值还原结果（缓存命中时 `cached=True`、`source` 由 Executor 标成 "缓存"）。"""
        return cls(
            ok=bool(payload.get("ok", False)),
            data=payload.get("data"),
            source=str(payload.get("source") or ""),
            confidence=float(payload.get("confidence") or 0.0),
            latency_ms=0,
            error=payload.get("error"),
            status=str(payload.get("status") or STATUS_OK),
            cached=True,
            degraded=bool(payload.get("degraded", False)),
        )


@dataclass
class ToolBudget:
    """单轮工具调用预算：全局 `max_calls`（默认 5）+ 单工具上限（`tool_spec.max_calls_per_turn`）。

    S3 每轮对话构造一次 `ToolBudget` 传给同一轮的多次 `execute`，超限即熔断（红线 5）；
    不传时 Executor 为单次调用新建预算（只能约束单工具上限）。
    """

    max_calls: int = MAX_TOOL_CALLS_PER_TURN
    calls: int = 0
    per_tool: Counter[str] = field(default_factory=Counter)

    def remaining(self) -> int:
        """全局剩余可用次数。"""
        return max(0, int(self.max_calls) - int(self.calls))

    def consume(self, tool_name: str, per_tool_limit: int | None = None) -> bool:
        """尝试占用一次预算；全局或单工具超限返回 False（不占用）。"""
        if self.calls >= int(self.max_calls):
            return False
        if per_tool_limit is not None and self.per_tool.get(tool_name, 0) >= int(per_tool_limit):
            return False
        self.calls += 1
        self.per_tool[tool_name] += 1
        return True


class SafeToolExecutor:
    """工具安全执行器（红线 5：所有工具调用必须经它，不允许 Agent 直接调 handler）。

    可注入：`registry`（默认内置 5 工具）、`context`（临时 DB / 假 Retriever）、`cache`（测试可注入时钟）、
    `tracer`（可选：额外写一条节点埋点）；`sleep` / `backoff_base_s` 用于超时重试退避（测试可 0 延迟）。
    """

    def __init__(
        self,
        *,
        registry: ToolRegistry | None = None,
        context: ToolContext | None = None,
        db_path: Path | str | None = None,
        cache: Cache | None = None,
        tracer: Tracer | None = None,
        timeout_s: float | None = None,
        max_tool_calls: int = MAX_TOOL_CALLS_PER_TURN,
        schema_retries: int = MAX_SCHEMA_RETRIES,
        timeout_retries: int = TIMEOUT_RETRIES,
        backoff_base_s: float = DEFAULT_BACKOFF_BASE_S,
        sleep: Callable[[float], Any] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.registry = registry if registry is not None else build_default_registry()
        self.context = context if context is not None else ToolContext(db_path=db_path)
        if db_path is not None and self.context.db_path is None:
            # 显式 db_path 透传到上下文（query_financial_db / 舆情 auto 场景判定 / tool_calls 都用它）
            self.context.db_path = db_path
        self.db_path = self.context.db_path
        # 缺省缓存：内存实现（测试注入 Redis 或假 clock 时传 cache）；TTL 由各 ToolSpec.cache_ttl 指定
        self.cache: Cache = (
            cache if cache is not None else Cache(MemoryStore(clock=clock), namespace="tool", default_ttl=300)
        )
        self.tracer = tracer
        self.timeout_s = timeout_s
        self.max_tool_calls = max(1, int(max_tool_calls))
        self.schema_retries = max(0, int(schema_retries))   # S2-infra.md §4.5：最多 1 次
        self.timeout_retries = max(0, int(timeout_retries))  # S2-infra.md §4.5：超时重试 1 次
        self.backoff_base_s = max(0.0, float(backoff_base_s))
        self._sleep = sleep or asyncio.sleep

    def new_turn_budget(self) -> ToolBudget:
        """新建一轮预算（S3 每轮对话调用一次，传给该轮所有 `execute` —— 单轮 ≤5 次熔断）。"""
        return ToolBudget(max_calls=self.max_tool_calls)

    def close(self) -> None:
        """释放上下文持有的 Retriever（local Qdrant 目录锁）。"""
        self.context.close()

    def __enter__(self) -> "SafeToolExecutor":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def _timeout_for(self, registered: RegisteredTool) -> float:
        """单工具超时：显式 executor 覆盖 > ToolSpec.timeout_s（默认 10s）。"""
        if self.timeout_s is not None:
            return max(0.05, float(self.timeout_s))
        return max(0.05, float(registered.spec.timeout_s or TOOL_TIMEOUT_S))

    def _validate_args(self, registered: RegisteredTool, args: Any) -> tuple[BaseModel | None, str | None]:
        """Pydantic 参数校验；返回 `(model, None)` 或 `(None, 错误摘要)`。"""
        model = registered.args_model
        if model is None:
            # 测试 / 自定义工具允许无参数模型（原样传 dict，handler 自行处理）
            return args, None  # type: ignore[return-value]
        if isinstance(args, model):
            return args, None
        try:
            return model.model_validate(args), None
        except ValidationError as exc:
            # 回给模型 / 重试函数的错误要精简（loc + msg），避免把整段输入回显进日志
            parts: list[str] = []
            for error in exc.errors()[:6]:
                location = ".".join(str(part) for part in error.get("loc", ())) or "args"
                parts.append(f"{location}: {error.get('msg', 'invalid')}")
            return None, "; ".join(parts)[:500]
        except Exception as exc:  # noqa: BLE001 - 参数不是 dict 等极端情况
            return None, f"参数校验异常：{type(exc).__name__}"

    async def _invoke(self, registered: RegisteredTool, validated: Any, timeout_s: float) -> ToolPayload:
        """在超时保护内执行 handler（异步直接 await；同步放线程池），并把返回值规范成 ToolPayload。"""
        handler = registered.handler
        if inspect.iscoroutinefunction(handler):
            raw = await asyncio.wait_for(handler(validated, self.context), timeout=timeout_s)
        else:
            # 同步 handler 放线程池：wait_for 才能到点放弃等待（线程本身无法强制中断）
            raw = await asyncio.wait_for(
                asyncio.to_thread(handler, validated, self.context), timeout=timeout_s
            )
        if isinstance(raw, ToolPayload):
            return raw
        if isinstance(raw, Mapping):
            return ToolPayload(data=dict(raw), source=registered.spec.source, confidence=0.9)
        return ToolPayload(data=raw, source=registered.spec.source, confidence=0.9)

    def _record_tool_call(
        self,
        trace_id: str,
        tool: str,
        args_hash: str,
        status: str,
        latency_ms: int,
        error: str | None,
    ) -> None:
        """写 `tool_calls`（红线 5 全量留痕；写库失败只告警，不阻断业务 —— 红线 10）。"""
        conn = None
        try:
            conn = sqlite_db.connect_write(self.db_path)
            with conn:
                conn.execute(
                    "INSERT INTO tool_calls (trace_id, tool, args_hash, status, latency_ms, error, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        trace_id,
                        tool,
                        args_hash,
                        status,
                        int(latency_ms),
                        redact_text(error)[:500] if error else None,
                        now_iso(),
                    ),
                )
        except Exception as exc:  # noqa: BLE001 - 审计旁路，失败只告警
            logger.warning("tool_calls 写入失败（已忽略）：%s", redact_text(str(exc))[:200])
        finally:
            if conn is not None:
                conn.close()


    async def execute(
        self,
        tool_name: str,
        args: Mapping[str, Any] | Any,
        *,
        intent: str,
        trace_id: str | None = None,
        budget: ToolBudget | None = None,
        args_retry_fn: Callable[[str, Any, str], Any] | None = None,
    ) -> ToolResult:
        """执行一次工具调用（S2-infra.md §4.5 执行链 1–6 + 留痕）。

        - `intent`：当前意图（白名单 `allowed_tools[intent]` 校验，红线 5）；
        - `budget`：单轮预算（不传则新建；S3 一轮内请传同一个 `ToolBudget`）；
        - `args_retry_fn(tool, bad_args, error)`：schema 校验失败时把错误回给模型重生成参数（最多 1 次，
          可返回 dict 或 None；支持 async）；未提供则直接返回 `schema_error`。
        """
        started = time.perf_counter()
        effective_trace_id = resolve_trace_id(trace_id)
        active_budget = budget if budget is not None else self.new_turn_budget()
        args_hash = hash_args(args)

        def finish(result: ToolResult) -> ToolResult:
            """统一收尾：补耗时 / 工具名 → 写 tool_calls → 可选写 trace → 返回。"""
            result.tool = tool_name
            if result.latency_ms <= 0:
                result.latency_ms = _elapsed_ms(started)
            # 红线 5：所有分支（含 denied / schema_error / timeout / budget_exceeded）都留痕
            self._record_tool_call(
                effective_trace_id,
                tool_name,
                args_hash,
                result.status,
                result.latency_ms,
                result.error,
            )
            if self.tracer is not None:
                self.tracer.emit(
                    tool_name,
                    "done" if result.ok else "error",
                    latency_ms=result.latency_ms,
                    error=result.error,
                    # 只记摘要元数据，不落原始入参（S2-infra.md §4.11）
                    payload={
                        "tool": tool_name,
                        "status": result.status,
                        "source": result.source,
                        "cached": result.cached,
                        "args_hash": args_hash,
                    },
                    source=result.source or None,
                    trace_id=effective_trace_id,
                )
            return result

        registered = self.registry.get(tool_name)
        if registered is None:
            # 未知工具：等同越权（模型幻觉出工具名）→ tool_denied
            return finish(
                ToolResult(ok=False, error=f"tool_denied: 未知工具 {tool_name}", status=STATUS_DENIED)
            )
        # 1) `allowed_tools[intent]` 白名单（S2-infra.md §4.5 步骤 1）
        if not self.registry.is_allowed(tool_name, intent):
            return finish(
                ToolResult(
                    ok=False,
                    error=f"tool_denied: 工具 {tool_name} 不在意图 {intent} 的白名单内",
                    status=STATUS_DENIED,
                )
            )
        # 2) 单轮调用计数 / 熔断（S2-infra.md §4.5 步骤 3：全局 5 次 + 单工具上限）
        if not active_budget.consume(tool_name, registered.spec.max_calls_per_turn):
            return finish(
                ToolResult(
                    ok=False,
                    error=(
                        f"tool_budget_exceeded: 单轮工具调用已达上限"
                        f"（全局 {active_budget.max_calls} 次 / 单工具 {registered.spec.max_calls_per_turn} 次）"
                    ),
                    status=STATUS_BUDGET_EXCEEDED,
                )
            )
        # 3) Pydantic / JSON Schema 校验（S2-infra.md §4.5 步骤 2：失败把错误回给模型重生成最多 1 次）
        validated, schema_error = self._validate_args(registered, args)
        if validated is None:
            last_error = schema_error or "参数校验失败"
            for _attempt in range(self.schema_retries):
                if args_retry_fn is None:
                    break
                repaired = args_retry_fn(tool_name, args, last_error)
                if inspect.isawaitable(repaired):
                    repaired = await repaired
                if repaired is None:
                    break
                # 重生成后的参数重新校验（计数仍由 budget 管，schema 重试本身不加调用次数）
                args = repaired
                args_hash = hash_args(args)
                validated, last_error = self._validate_args(registered, args)
                if validated is not None:
                    break
            if validated is None:
                return finish(
                    ToolResult(
                        ok=False,
                        error=f"schema_error: {last_error}",
                        status=STATUS_SCHEMA_ERROR,
                    )
                )


        # 4) 缓存检查（S2-infra.md §4.5 步骤 5：fetch_market_sentiment 60s / query_financial_db 10min 等）
        cache_key: str | None = None
        if registered.spec.cache_ttl > 0:
            cache_key = make_cache_key("tool", tool_name, args_hash)
            hit, cached_value = self.cache.get(cache_key)
            if hit and isinstance(cached_value, Mapping):
                cached_result = ToolResult.from_cache(cached_value)
                # 命中缓存：source 标 "缓存"（T2-03 DoD；前端 trace 右栏可辨识）
                cached_result.source = "缓存"
                cached_result.cached = True
                cached_result.latency_ms = _elapsed_ms(started)
                return finish(cached_result)

        # 5) 执行（asyncio.wait_for 超时 → 指数退避重试 1 次 → 仍失败 → 降级返回失败结果）
        timeout_s = self._timeout_for(registered)
        payload: ToolPayload | None = None
        last_error: str | None = None
        last_status = STATUS_ERROR
        for attempt in range(self.timeout_retries + 1):
            if attempt > 0:
                await self._sleep(self.backoff_base_s * (2 ** max(0, attempt - 1)))
            try:
                payload = await self._invoke(registered, validated, timeout_s)
                last_error = None
                break
            except asyncio.TimeoutError:
                last_error = f"tool_timeout: 工具 {tool_name} 执行超过 {timeout_s:g}s"
                last_status = STATUS_TIMEOUT
                # 超时才重试（S2-infra.md §4.5 步骤 4）；继续下一轮 attempt
            except ToolExecutionError as exc:
                # 业务错误（如除零）：不重试，直接返回 error（错误信息脱敏 + 截断）
                last_error = f"tool_error: {redact_text(str(exc))[:300]}"
                last_status = STATUS_ERROR
                payload = None
                break
            except ToolUnavailableError as exc:
                # 依赖不可用：交由 Agent 走兜底（红线 10），不重试（避免把 5s 超时再放大 2 倍）
                last_error = f"tool_unavailable: {redact_text(str(exc))[:300]}"
                last_status = STATUS_ERROR
                payload = None
                break
            except ToolError as exc:
                last_error = f"tool_error: {redact_text(str(exc))[:300]}"
                last_status = STATUS_ERROR
                payload = None
                break
            except Exception as exc:  # noqa: BLE001 - 未知异常统一收敛为失败结果
                last_error = f"tool_error: {redact_text(str(exc))[:300] or type(exc).__name__}"
                last_status = STATUS_ERROR
                payload = None
                break

        if payload is None:
            # 用尽重试仍失败：返回失败 envelope（不抛异常，调用方决定降级话术）
            return finish(
                ToolResult(
                    ok=False,
                    data=None,
                    source="降级" if last_status == STATUS_TIMEOUT else "",
                    confidence=0.0,
                    latency_ms=_elapsed_ms(started),
                    error=last_error,
                    status=last_status,
                    degraded=True,
                )
            )

        # 6) 统一结果封装（S2-infra.md §4.5 步骤 6：{ok, data, source, confidence, latency_ms, error}）
        degraded = bool(payload.degraded)
        source = "降级" if degraded else (payload.source or registered.spec.source)
        result = ToolResult(
            ok=True,
            data=payload.data,
            source=source,
            confidence=float(payload.confidence),
            latency_ms=_elapsed_ms(started),
            error=None,
            status=STATUS_OK,
            cached=False,
            degraded=degraded,
        )
        # 7) 缓存写入：只缓存成功且未降级的结果（避免把降级结果固化 5–10 分钟，红线 10）
        if cache_key is not None and not degraded:
            self.cache.set(cache_key, result.to_cache(), ttl_s=registered.spec.cache_ttl)
        return finish(result)


def build_default_executor(
    *,
    db_path: Path | str | None = None,
    cache: Cache | None = None,
    tracer: Tracer | None = None,
) -> SafeToolExecutor:
    """便捷构造：内置 5 工具注册表 + 默认上下文（S3 / 测试使用；需在结束后 `close()`）。"""
    context = ToolContext(db_path=db_path)
    return SafeToolExecutor(registry=build_default_registry(), context=context, cache=cache, tracer=tracer)

