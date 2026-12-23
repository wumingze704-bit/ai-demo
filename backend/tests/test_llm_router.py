"""T2-01 验证：S2-infra.md §1.4 节点路由表、DeepSeek 官方双模型、重试/超时/Pro→Flash 降级、并发信号量、token 计量与 trace。

对应 DoD（TASKS.md T2-01）：路由与 S2-infra.md §1.4 一致；模型名来自 .env；失败自动降级并记录。
契约：S2-infra.md §1.4、S2-infra.md §4.9、contracts.md §八、红线 1/8/10。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.config import Settings
from app.core import tracing
from app.core.llm_router import (
    PURPOSE_ROUTES,
    LLMRouter,
    LLMUnknownPurpose,
    route_for,
)
from app.db import sqlite_db

# 测试用模型名（不是真实模型；验证模型名确实来自 settings / .env，而不是硬编码）
FLASH = "flash-from-env"
PRO = "pro-from-env"
SECRET = "sk-llm-test-secret-should-not-leak"


def _settings(**overrides: Any) -> Settings:
    """构造一份“已配置”的 Settings（显式传参用字段小写名；禁读 backend/.env）。"""
    values: dict[str, Any] = {
        "deepseek_api_key": SECRET,
        "deepseek_api_base_url": "https://api.example.test",
        "deepseek_flash_model": FLASH,
        "deepseek_pro_model": PRO,
        "llm_timeout_s": 30,
        "llm_max_retries": 2,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def _ok_response(content: str = "你好", prompt_tokens: int = 10, completion_tokens: int = 5) -> dict:
    """构造 DeepSeek 官方 chat/completions 形态的成功响应。"""
    return {
        "choices": [{"message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
    }


class FakeTransport:
    """假传输：按顺序返回预设响应 / 抛异常，并记录每次调用参数（不访问网络）。"""

    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []
        self.active = 0
        self.max_active = 0

    async def __call__(self, url: str, api_key: str, payload: dict, timeout_s: float) -> dict:
        self.calls.append({"url": url, "api_key": api_key, "payload": dict(payload), "timeout_s": timeout_s})
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            item = self.responses.pop(0) if self.responses else {"__raise": "no more fake responses"}
            if callable(item):
                item = await item(payload)
            if isinstance(item, Exception):
                raise item
            if isinstance(item, dict) and "__raise" in item:
                raise RuntimeError(item["__raise"])
            return item
        finally:
            self.active -= 1


class FakeSleep:
    """记录退避等待时长（不真正 sleep，测试毫秒级完成）。"""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


def test_route_table_matches_architecture_1_4() -> None:
    """路由表逐项对齐 S2-infra.md §1.4：flash 快模型用于分类/改写/工具参数/舆情/Reflection；pro 仅 Chief 且失败切 flash。"""
    intent = route_for("intent")
    assert (intent.model_role, intent.temperature, intent.max_tokens, intent.timeout_s) == ("flash", 0.0, 512, 8.0)
    assert route_for("query_rewrite").temperature == 0.0
    assert route_for("slot_extract").timeout_s == 8.0
    assert route_for("tool_args").max_tokens == 512
    sentiment = route_for("sentiment_summary")
    assert (sentiment.model_role, sentiment.temperature, sentiment.max_tokens, sentiment.timeout_s) == (
        "flash", 0.2, 1024, 15.0
    )
    reflection = route_for("reflection")
    assert (reflection.model_role, reflection.temperature, reflection.max_tokens, reflection.timeout_s) == (
        "flash", 0.0, 1024, 15.0
    )
    chief = route_for("chief_analyst")
    assert (chief.model_role, chief.temperature, chief.max_tokens, chief.timeout_s) == ("pro", 0.2, 2048, 30.0)
    assert chief.fallback_role == "flash"
    assert "input_guardrail" in PURPOSE_ROUTES
    with pytest.raises(LLMUnknownPurpose):
        route_for("not-a-purpose")


def test_complete_uses_env_model_names_endpoint_and_records_trace(tmp_path) -> None:
    """模型名来自 settings、URL 为官方 `{base}/chat/completions`；token/retry/trace 全记录；密钥不外泄。"""
    db_path = tmp_path / "llm.sqlite"
    sqlite_db.init_schema(db_path)
    transport = FakeTransport([_ok_response("贵州茅台营业收入 1297.5 亿元", 12, 8)])
    router = LLMRouter(_settings(), transport=transport, db_path=db_path, sleep=FakeSleep())
    result = asyncio.run(
        router.complete("intent", [{"role": "user", "content": "茅台营收多少"}], trace_id="tr-1")
    )

    assert result.ok is True and result.content == "贵州茅台营业收入 1297.5 亿元"
    assert result.model == FLASH  # 模型名来自 .env，不是硬编码
    assert result.prompt_tokens == 12 and result.completion_tokens == 8
    assert result.retries == 0 and result.fallback_used is False and result.degraded is False
    call = transport.calls[0]
    assert call["url"] == "https://api.example.test/chat/completions"
    assert call["api_key"] == SECRET  # 仅作为请求头参数传给 transport
    assert call["payload"]["model"] == FLASH
    assert call["payload"]["temperature"] == 0.0 and call["payload"]["max_tokens"] == 512
    assert call["payload"]["stream"] is False
    assert call["timeout_s"] == pytest.approx(8.0)  # S2-infra.md §1.4 节点超时 8s（小于 .env 的 30s 取 8）

    # 红线 8：调用写 trace_events（node=purpose、model、tokens、retry）
    rows = tracing.fetch_trace_events("tr-1", db_path=db_path)
    assert len(rows) == 1
    row = rows[0]
    assert row["node"] == "intent" and row["event"] == "done"
    assert row["model"] == FLASH and row["prompt_tokens"] == 12 and row["completion_tokens"] == 8
    assert row["retry"] == 0
    # 红线 1：密钥不出现在 repr / 摘要 / trace 中
    assert SECRET not in repr(router) and SECRET not in str(router.safe_summary())
    assert SECRET not in str(rows[0])


def test_overrides_temperature_max_tokens_and_response_format() -> None:
    """调用方可覆盖 temperature / max_tokens / response_format（S3 的 JSON 分类输出需要）。"""
    transport = FakeTransport([_ok_response('{"intent":"metric_lookup"}')])
    router = LLMRouter(_settings(), transport=transport, sleep=FakeSleep())
    asyncio.run(
        router.complete(
            "intent",
            [{"role": "user", "content": "分类"}],
            temperature=0.7,
            max_tokens=100,
            response_format={"type": "json_object"},
        )
    )
    payload = transport.calls[0]["payload"]
    assert payload["temperature"] == 0.7 and payload["max_tokens"] == 100
    assert payload["response_format"] == {"type": "json_object"}


def test_retries_with_exponential_backoff(tmp_path) -> None:
    """S2-infra.md §1.4 / S2-infra.md §4.9：失败按指数退避重试 ≤2 次（base=0.5 → 0.5s、1.0s），成功返回并按 retries 计量。"""
    db_path = tmp_path / "llm_retry.sqlite"
    sqlite_db.init_schema(db_path)
    sleeper = FakeSleep()
    transport = FakeTransport([
        {"__raise": "HTTP 503 busy"},
        {"__raise": "HTTP 503 busy"},
        _ok_response("ok-after-retry", 4, 2),
    ])
    router = LLMRouter(
        _settings(llm_max_retries=2, llm_timeout_s=30),
        transport=transport,
        db_path=db_path,
        backoff_base_s=0.5,
        sleep=sleeper,
    )
    result = asyncio.run(router.complete("intent", [{"role": "user", "content": "hi"}], trace_id="tr-retry"))
    assert result.ok is True and result.content == "ok-after-retry"
    assert result.retries == 2
    assert sleeper.delays == [0.5, 1.0]
    assert len(transport.calls) == 3
    row = tracing.fetch_trace_events("tr-retry", db_path=db_path)[0]
    assert row["retry"] == 2 and row["event"] == "done"



def test_pro_falls_back_to_flash_when_pro_fails(tmp_path) -> None:
    """红线 10 / S2-infra.md §1.4：pro 耗尽重试 → 切 flash 重试 1 次；成功则 fallback_used=True、degraded=True。"""
    db_path = tmp_path / "llm_fallback.sqlite"
    sqlite_db.init_schema(db_path)
    # pro：3 次全失败（首次 + 2 次重试）；flash：第 1 次失败、第 2 次成功（重试 1 次）
    transport = FakeTransport([
        {"__raise": "pro down 1"},
        {"__raise": "pro down 2"},
        {"__raise": "pro down 3"},
        {"__raise": "flash down 1"},
        _ok_response("fallback answer", 20, 10),
    ])
    router = LLMRouter(_settings(), transport=transport, db_path=db_path, backoff_base_s=0, sleep=FakeSleep())
    result = asyncio.run(
        router.complete("chief_analyst", [{"role": "user", "content": "写报告"}], trace_id="tr-fb")
    )
    assert result.ok is True and result.content == "fallback answer"
    assert result.model == FLASH  # 使用降级后的 flash 模型
    assert result.fallback_used is True and result.degraded is True
    assert result.retries == 3  # pro 重试 2 次 + flash 重试 1 次
    models = [call["payload"]["model"] for call in transport.calls]
    assert models == [PRO, PRO, PRO, FLASH, FLASH]
    # SSE source 标 "降级"（记录在 trace 的 payload_summary 里）
    row = tracing.fetch_trace_events("tr-fb", db_path=db_path)[0]
    assert '"source": "降级"' in (row["payload_summary"] or "")


def test_all_failures_return_degraded_without_exception(tmp_path) -> None:
    """红线 10：flash 路由无 fallback → 全失败返回 ok=False、degraded=True（不抛异常），错误摘要脱敏。"""
    db_path = tmp_path / "llm_fail.sqlite"
    sqlite_db.init_schema(db_path)
    # 错误信息里故意带疑似密钥 → 返回结果 / trace 中必须被脱敏（红线 1）
    secret_in_error = "sk-super-secret-123456"
    transport = FakeTransport([
        {"__raise": f"boom api_key={secret_in_error}"},
        {"__raise": f"boom api_key={secret_in_error}"},
        {"__raise": f"boom api_key={secret_in_error}"},
    ])
    router = LLMRouter(_settings(), transport=transport, db_path=db_path, backoff_base_s=0, sleep=FakeSleep())
    result = asyncio.run(router.complete("intent", [{"role": "user", "content": "hi"}], trace_id="tr-fail"))
    assert result.ok is False and result.degraded is True and result.content == ""
    assert result.retries == 2 and len(transport.calls) == 3
    assert secret_in_error not in (result.error or "")
    rows = tracing.fetch_trace_events("tr-fail", db_path=db_path)
    assert rows[0]["event"] == "error" and secret_in_error not in str(rows[0])


def test_timeout_triggers_retry_and_degrades() -> None:
    """S2-infra.md §1.4 超时：单次调用超过 timeout_s 被取消并触发重试；重试耗尽返回 degraded。"""
    async def slow(payload: dict) -> dict:
        await asyncio.sleep(0.2)
        return _ok_response()

    transport = FakeTransport([slow, slow])
    router = LLMRouter(_settings(llm_max_retries=1), transport=transport, backoff_base_s=0, sleep=FakeSleep())
    result = asyncio.run(
        router.complete("intent", [{"role": "user", "content": "hi"}], timeout_s=0.02)
    )
    assert result.ok is False and result.degraded is True
    assert len(transport.calls) == 2  # 首次 + 重试 1 次


def test_placeholder_config_degrades_without_transport_call() -> None:
    """红线 1 + 10：无 .env（占位符）时不发请求，直接返回 degraded 失败结果（不抛异常）。"""
    transport = FakeTransport([_ok_response()])
    router = LLMRouter(Settings(_env_file=None), transport=transport, sleep=FakeSleep())
    assert router.api_configured is False
    result = asyncio.run(router.complete("intent", [{"role": "user", "content": "hi"}]))
    assert result.ok is False and result.degraded is True
    assert "DEEPSEEK_API_KEY" in (result.error or "")
    assert transport.calls == []  # 未访问网络


def test_concurrency_semaphore_limits_inflight() -> None:
    """S2-infra.md §4.9：`asyncio.Semaphore` 限制同时进行的 LLM 请求数（默认 8；此处注入 2 验证）。"""
    async def delayed(payload: dict) -> dict:
        await asyncio.sleep(0.02)
        return _ok_response()

    transport = FakeTransport([delayed, delayed, delayed, delayed])
    router = LLMRouter(
        _settings(llm_max_retries=0),
        transport=transport,
        concurrency=2,
        sleep=FakeSleep(),
    )

    async def run_all() -> list[Any]:
        return await asyncio.gather(
            *(router.complete("intent", [{"role": "user", "content": f"q{i}"}]) for i in range(4))
        )

    results = asyncio.run(run_all())
    assert all(result.ok for result in results)
    assert transport.max_active <= 2  # 并发信号量生效

