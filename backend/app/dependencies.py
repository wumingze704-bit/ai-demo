"""请求上下文依赖：`trace_id` 透传/生成 + `user_id`/`trace_id` 上下文（契约：15-api-sse-env.md §7.1、红线 8）。

- 红线 8：每个请求都必须有 `trace_id` —— 优先读请求头 `X-Trace-Id`，缺省生成 uuid4 hex；
- `dependencies` 把 trace_id / user_id 写入 `contextvars`，供 core/agents/db 等模块在任意深度取用；
- `user_id` 以接口正文 / `thread_id` 归属校验为准（红线 9），请求头 `X-User-Id` 仅作可选上下文。
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Annotated, Iterator
from uuid import uuid4

from fastapi import Header

# 请求头名与 15-api-sse-env.md §7.1 对齐：/api/chat 响应带 X-Trace-Id；X-User-Id 为可选上下文
TRACE_ID_HEADER = "X-Trace-Id"
USER_ID_HEADER = "X-User-Id"
# 请求头长度上限：超长值直接丢弃（防日志/DB 被塞垃圾，也避免把注入串带进后续链路，红线 9）
_MAX_HEADER_LEN = 64

# contextvars 在 asyncio 下按 task 隔离：FastAPI 每个请求一个 task，
# 所以这里 set 的 trace_id / user_id 只在本请求内可见，不会串到并发请求。
_trace_id_var: ContextVar[str | None] = ContextVar("trace_id", default=None)
_user_id_var: ContextVar[str | None] = ContextVar("user_id", default=None)


def new_trace_id() -> str:
    """生成新的 trace_id（32 位 hex，无连字符，便于写入 header / 表 / 日志）。"""
    # 用 uuid4().hex 而非自增/时间戳：无状态、跨进程唯一、不会暴露调用时序
    return uuid4().hex


def _clean_header(value: str | None) -> str | None:
    """清洗请求头：去空白；空值或超过 `_MAX_HEADER_LEN` 一律返回 None。"""
    if value is None:
        return None
    text = value.strip()
    if not text or len(text) > _MAX_HEADER_LEN:
        return None
    return text


async def get_trace_id(
    x_trace_id: Annotated[str | None, Header(alias=TRACE_ID_HEADER)] = None,
) -> str:
    """FastAPI 依赖：透传 `X-Trace-Id` 或生成新 trace_id，并写入上下文。"""
    # 红线 8：优先透传上游（前端/网关）传入的 trace，链路才能串起来；缺失/非法则新建，保证“每请求必有 trace_id”
    trace_id = _clean_header(x_trace_id) or new_trace_id()
    _trace_id_var.set(trace_id)
    return trace_id


async def get_user_id(
    x_user_id: Annotated[str | None, Header(alias=USER_ID_HEADER)] = None,
) -> str | None:
    """FastAPI 依赖：可选请求头 `X-User-Id`，写入上下文（正式鉴权由接口正文 + 归属校验完成）。"""
    # 注意：这里不做鉴权（红线 9 的 user_id 校验以接口正文参数 + thread_id 归属校验为准）；
    # 请求头只用于日志/追踪上下文，可为空。
    user_id = _clean_header(x_user_id)
    _user_id_var.set(user_id)
    return user_id


def bind_context(trace_id: str, user_id: str | None = None) -> tuple[Token[str | None], Token[str | None]]:
    """手动绑定上下文（后台任务 / 评测 / 测试用）；返回 token 供 `reset_context` 还原。"""
    # 返回两枚 Token 是 contextvars 的还原机制：reset(token) 能精确恢复绑定前的值，
    # 比“set(None)”安全（支持嵌套绑定，且不会误清掉外层上下文）。
    return _trace_id_var.set(trace_id), _user_id_var.set(user_id)


def reset_context(tokens: tuple[Token[str | None], Token[str | None]]) -> None:
    """按 `bind_context` 返回的 token 还原上下文（与 bind 成对调用）。"""
    trace_token, user_token = tokens
    _trace_id_var.reset(trace_token)
    _user_id_var.reset(user_token)


@contextmanager
def request_context(trace_id: str, user_id: str | None = None) -> Iterator[str]:
    """`with request_context(trace_id, user_id):` 临时绑定上下文。"""
    # try/finally：即使业务代码抛异常也要还原上下文，避免污染后续调用（测试里尤其重要）
    tokens = bind_context(trace_id, user_id)
    try:
        yield trace_id
    finally:
        reset_context(tokens)


def current_trace_id() -> str | None:
    """读取当前请求/任务的 trace_id（未绑定返回 None）。"""
    return _trace_id_var.get()


def current_user_id() -> str | None:
    """读取当前请求/任务的 user_id（未绑定返回 None）。"""
    return _user_id_var.get()

