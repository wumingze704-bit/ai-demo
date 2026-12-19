"""T0-06 验证：dependencies.py trace_id 生成与上下文绑定 / 还原。"""

from __future__ import annotations

from app import dependencies


def test_new_trace_id_is_hex32() -> None:
    """红线 8：trace_id = uuid4().hex，32 位 hex（无连字符），可直接写入 header / 表 / 日志。"""
    trace_id = dependencies.new_trace_id()
    assert len(trace_id) == 32
    assert all(ch in "0123456789abcdef" for ch in trace_id)


def test_request_context_binds_and_resets() -> None:
    """`request_context`：进入时绑定 trace/user，退出后还原为 None（try/finally 防污染后续调用）。"""
    assert dependencies.current_trace_id() is None
    with dependencies.request_context("tr-123", "u-1"):
        assert dependencies.current_trace_id() == "tr-123"
        assert dependencies.current_user_id() == "u-1"
    assert dependencies.current_trace_id() is None
    assert dependencies.current_user_id() is None
