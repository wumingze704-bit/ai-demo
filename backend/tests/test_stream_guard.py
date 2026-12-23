"""T2-06 验证：缓冲攒批（BUFFER_CHARS=12，10–20 字）+ 逐字符滑动窗口敏感词 + 命中取消并输出 guardrail_blocked(retract=true)。

对应 DoD（TASKS.md T2-06）：正常分批输出；敏感词命中停止并 `retract`。
契约：S2-infra.md §4.7、contracts.md §7.2、contracts.md 红线 7。
"""

from __future__ import annotations

import asyncio

import pytest

from app.config import Settings
from app.core.stream_guard import (
    BLOCK_REASON_COMPLIANCE,
    BUFFER_CHARS,
    HEARTBEAT_COMMENT,
    REQUEST_HARD_TIMEOUT_S,
    SAFE_BLOCK_MESSAGE,
    SSE_HEARTBEAT_S,
    StreamGuard,
    guard_stream,
    heartbeat_comment,
    token_event,
)


def test_constants_match_contract() -> None:
    """S2-infra.md §4.7 / contracts.md §八：BUFFER_CHARS=12、心跳 15s、硬超时 120s、guardrail_blocked 事件体字段。"""
    assert BUFFER_CHARS == 12
    assert SSE_HEARTBEAT_S == 15 and REQUEST_HARD_TIMEOUT_S == 120
    assert heartbeat_comment() == ": ping\n\n" == HEARTBEAT_COMMENT
    assert SAFE_BLOCK_MESSAGE
    assert token_event("abc") == {"type": "token", "content": "abc"}


def test_buffering_batches_release_in_10_to_20_chars_and_finish_flushes() -> None:
    """红线 7：不逐 token 直发；按批放出（默认 12 起、≤20），结尾 `finish()` 冲刷剩余文本。"""
    guard = StreamGuard()
    text = "贵州茅台2026Q3营业收入为1297.5亿元，同比增长约10.2%，经营现金流保持稳定。"
    # 首字延迟：短片段只进缓冲，不立即推送
    prefix = "贵州茅台"
    assert guard.feed(prefix) == []
    assert guard.pending_text == prefix

    events: list[dict] = []
    # 模拟 LLM 逐 3 字分片到达（前缀已喂入，从其后开始分片）
    for index in range(len(prefix), len(text), 3):
        events.extend(guard.feed(text[index : index + 3]))
    events.extend(guard.finish())

    tokens = [event["content"] for event in events if event["type"] == "token"]
    assert "".join(tokens) == text  # 无丢失 / 无重复
    assert guard.blocked is False and guard.finished is True
    # 除最后一批（finish 冲刷）外，每批都在 10–20 字之间
    assert all(10 <= len(batch) <= 20 for batch in tokens[:-1])
    assert 1 <= len(tokens[-1]) <= 20
    assert guard.pending_text == ""


def test_batch_prefers_punctuation_boundary() -> None:
    """步骤 1：在 [buffer_chars, 20] 范围内优先用标点作为语义边界切批。"""
    guard = StreamGuard()
    # 第 12 个字符（index 11）是中文逗号 → 第一批应恰在逗号处结束（长度 12）
    text = "一二三四五六七八九十甲，乙丙丁戊己庚辛壬癸"
    events = guard.feed(text)
    tokens = [event["content"] for event in events if event["type"] == "token"]
    assert tokens, "应至少放出一批"
    assert tokens[0].endswith("，")
    assert len(tokens[0]) == 12
    tail = guard.finish()
    all_tokens = tokens + [event["content"] for event in tail if event["type"] == "token"]
    assert "".join(all_tokens) == text


def test_blocked_on_term_split_across_chunks() -> None:
    """红线 7：敏感词跨 chunk 拼接也能命中（逐字符滑动窗口）→ 丢弃缓冲 + guardrail_blocked(retract=true)。"""
    guard = StreamGuard()
    assert guard.feed("我们建议") == []  # 4 字 < 18，不放出；也不命中
    events = guard.feed("买入该股票")
    assert events == [{"type": "guardrail_blocked", "reason": BLOCK_REASON_COMPLIANCE, "retract": True}]
    assert guard.blocked is True and guard.matched_term == "建议买入"
    assert guard.blocked_reason == "compliance_blacklist"
    # 丢弃未发布缓冲：emitted 与 pending 都为空；partial（内部审计）保留已生成文本
    assert guard.emitted_text == "" and guard.pending_text == ""
    assert "建议买入" in guard.partial and "我们建议买入该股票" == guard.partial
    # 命中后不再放行任何 token（等同取消生成）
    assert guard.feed("后续内容") == []
    assert guard.finish() == []


def test_blocked_detects_partial_term_boundary() -> None:
    """窗口检测对分片：前缀“建议”本身不是黑名单词，跨两次 feed 拼出“建议买入”仍要命中。"""
    guard = StreamGuard()
    assert guard.feed("建议") == []  # 前缀不足以命中（窗口逐字符扫描但不含完整黑名单词）
    events = guard.feed("买入")
    assert events and events[0]["type"] == "guardrail_blocked" and events[0]["retract"] is True
    assert guard.blocked is True and guard.matched_term == "建议买入"


def test_no_banned_text_leaks_in_emitted_tokens() -> None:
    """已通过的批次才推给前端；命中前已推出文本不含黑名单词，命中后不再产出 token（retract 兜底）。"""
    guard = StreamGuard()
    emitted = []
    for chunk in ("贵州茅台经营稳健，现金流充足，", "营收持续增长，公司", "建议买入，稳赚不赔。"):
        events = guard.feed(chunk)
        for event in events:
            if event["type"] == "token":
                emitted.append(event["content"])
    assert guard.blocked is True
    joined = "".join(emitted)
    assert "建议买入" not in joined and "稳赚不赔" not in joined
    assert guard.feed("更多文本") == []


def test_from_settings_reads_buffer_chars() -> None:
    """`BUFFER_CHARS` 来自 Settings（可配，默认 12；S2-infra.md §4.7 要求 10–20）。"""
    guard = StreamGuard.from_settings(Settings(_env_file=None, buffer_chars=16))
    assert guard.buffer_chars == 16


def test_guard_stream_yields_batched_tokens_for_normal_stream() -> None:
    """正常流：`guard_stream` 消费上游异步流 → 输出 token 批次 → 结束后冲刷尾部，拼接等于原文。"""
    chunks = ["贵州茅台 2026Q3 营业收入为 1297.5 亿元，", "同比增长约 10.2%，", "经营现金流保持稳定，风险可控。"]

    async def source():
        for chunk in chunks:
            yield chunk

    async def run() -> list[dict]:
        return [event async for event in guard_stream(source())]

    events = asyncio.run(run())
    assert all(event["type"] == "token" for event in events)
    assert "".join(event["content"] for event in events) == "".join(chunks)
    assert all(10 <= len(event["content"]) <= 20 for event in events[:-1])


def test_guard_stream_cancels_upstream_on_block() -> None:
    """红线 7：命中敏感词后立即停止拉取上游 → yield guardrail_blocked(retract=true) → 关闭上游（取消生成）。"""
    state = {"pulls": 0, "closed": False}

    async def source():
        chunks = [
            "第一段正常文本内容，",
            "第二段正常文本内容，",
            "第三段我们建议买入该股票。",
            "第四段不应被拉取。",
            "第五段也不应被拉取。",
        ]
        try:
            for chunk in chunks:
                state["pulls"] += 1
                yield chunk
        finally:
            # async generator 被 aclose / GC 时进入 finally → 验证上游确实被取消
            state["closed"] = True

    async def run() -> list[dict]:
        return [event async for event in guard_stream(source())]

    events = asyncio.run(run())
    assert state["closed"] is True
    # 第 3 个 chunk 命中后不再拉取第 4/5 个 chunk
    assert state["pulls"] == 3
    assert events[-1] == {
        "type": "guardrail_blocked",
        "reason": "compliance_blacklist",
        "retract": True,
    }
    token_text = "".join(event["content"] for event in events if event["type"] == "token")
    assert "建议买入" not in token_text
    # 命中之后不再有 token 事件（事件顺序：… → guardrail_blocked 终止）
    assert all(event["type"] == "token" for event in events[:-1])


def test_guard_stream_with_custom_guard_and_blacklist() -> None:
    """`guard_stream(guard=...)` 支持自定义黑名单 / buffer_chars（S3 可传入配置化护栏）。"""
    async def source():
        yield "这是一段很长的正常说明，"
        yield "后面包含自定义敏感词XYZ。"

    guard = StreamGuard(blacklist=["自定义敏感词XYZ"], buffer_chars=10)

    async def run() -> list[dict]:
        return [event async for event in guard_stream(source(), guard=guard)]

    events = asyncio.run(run())
    assert events[-1]["type"] == "guardrail_blocked" and events[-1]["retract"] is True
    assert guard.blocked is True and guard.matched_term == "自定义敏感词XYZ"

