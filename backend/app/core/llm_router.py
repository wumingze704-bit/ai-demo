"""LLM 路由（契约：design/docs/S2-infra.md §1.4、S2-infra.md §4.9、contracts.md §八、红线 1/8/10）。

要点：
- **只用 DeepSeek 官方 API 的两个模型**：`DEEPSEEK_FLASH_MODEL=deepseek-flash`（快）/ `DEEPSEEK_PRO_MODEL=deepseek-v4-pro`（推理）；
  **不使用 OpenAI SDK、不使用百炼等兼容平台**；直接 `httpx` 调官方 `{DEEPSEEK_API_BASE_URL}/chat/completions`；
- 节点级路由表按 S2-infra.md §1.4 逐项落地（temperature / max_tokens / timeout / 失败兜底）；
- 所有节点统一经 `LLMRouter.complete(purpose, messages)`：记录
  `model / prompt_tokens / completion_tokens / latency_ms / retries / trace_id`（写 `trace_events`）；
- 指数退避重试 `LLM_MAX_RETRIES`（默认 2，即最多 3 次尝试）+ `asyncio.wait_for(timeout)`；
- 降级（红线 10）：`deepseek-v4-pro` 全部失败 → 切 `deepseek-flash` 重试 1 次；仍失败 → `ok=False, degraded=True`
  （由调用方走规则/模板/mock 兜底，例如 S2-infra.md §1.4 的“安全话术 + degraded=true”）；
- 并发保护（S2-infra.md §4.9）：`asyncio.Semaphore(8)` 限制同时在途的 LLM 请求数；
- 红线 1：API Key 用 `SecretStr` 取用且在 `repr` / 错误信息 / trace 摘要中一律脱敏。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping, Sequence

from app.config import Settings, SettingsError, get_settings, is_placeholder
from app.core.tracing import Tracer, redact_text, resolve_trace_id

logger = logging.getLogger(__name__)

MODEL_ROLE_FLASH = "flash"
MODEL_ROLE_PRO = "pro"

# S2-infra.md §4.9：LLM 并发上限（asyncio.Semaphore，默认 8）
DEFAULT_MAX_CONCURRENCY = 8
# 指数退避基数（秒）：第 n 次重试前等待 base * 2**n；测试可注入 0 或假 sleep
DEFAULT_BACKOFF_BASE_S = 0.5
# pro → flash 降级后只允许再重试 1 次（S2-infra.md §1.4：“切 deepseek-flash 重试 1 次；仍失败 → 安全话术 + degraded=true”）
FALLBACK_RETRIES = 1
# DeepSeek 官方 API 的对话补全路径（base_url 由 .env 提供；不写任何真实地址，红线 1）
CHAT_COMPLETIONS_PATH = "/chat/completions"


class LLMUnknownPurpose(ValueError):
    """未知的路由用途（purpose 不在 S2-infra.md §1.4 路由表内）——属于编码错误，直接抛出暴露。"""


class LLMTransportError(RuntimeError):
    """传输层 / 协议层错误（网络、超时、非 2xx、响应结构非法）；由重试循环捕获并降级。"""


# 传输函数签名：(url, api_key, payload, timeout_s) -> 解析后的 JSON dict
# 测试可注入假传输（不访问网络）；默认实现 `_httpx_post_json` 直接调 DeepSeek 官方 API。
LLMTransport = Callable[[str, str, dict[str, Any], float], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class RouteConfig:
    """单个节点/用途的路由参数（逐项对齐 S2-infra.md §1.4 模型配置表）。"""

    purpose: str
    model_role: str          # "flash" | "pro"
    temperature: float
    max_tokens: int
    timeout_s: float
    fallback_role: str | None = None  # 主模型耗尽重试后的降级模型角色（仅 pro → flash）


# S2-infra.md §1.4 节点级路由表（purpose 名 = 图节点 / 用途名；S3 节点直接传这些 purpose）
# - Intent Guardrail：规则优先，必要时 flash（温度 0 / 512 / 8s）
# - 意图分类 / query 改写 / 槽位抽取 / 工具参数生成：flash，temperature=0，max_tokens=512，8s（规则/模板兜底）
# - 舆情摘要：flash，temperature=0.2，1024，15s（mock 数据摘要兜底）
# - Reflection / 一致性校验：flash（可配 pro），temperature=0，1024，15s（超时/失败 → 跳过校验并打标）
# - Chief Analyst：pro，temperature=0.2，2048，30s（流式）；失败 → flash 重试 1 次 → 安全话术 + degraded
PURPOSE_ROUTES: dict[str, RouteConfig] = {
    "input_guardrail": RouteConfig("input_guardrail", MODEL_ROLE_FLASH, 0.0, 512, 8.0),
    "intent": RouteConfig("intent", MODEL_ROLE_FLASH, 0.0, 512, 8.0),
    "query_rewrite": RouteConfig("query_rewrite", MODEL_ROLE_FLASH, 0.0, 512, 8.0),
    "slot_extract": RouteConfig("slot_extract", MODEL_ROLE_FLASH, 0.0, 512, 8.0),
    "tool_args": RouteConfig("tool_args", MODEL_ROLE_FLASH, 0.0, 512, 8.0),
    "sentiment_summary": RouteConfig("sentiment_summary", MODEL_ROLE_FLASH, 0.2, 1024, 15.0),
    "reflection": RouteConfig("reflection", MODEL_ROLE_FLASH, 0.0, 1024, 15.0),
    "chief_analyst": RouteConfig(
        "chief_analyst", MODEL_ROLE_PRO, 0.2, 2048, 30.0, fallback_role=MODEL_ROLE_FLASH
    ),
}


def route_for(purpose: str) -> RouteConfig:
    """按 S2-infra.md §1.4 取路由配置；未知 purpose 抛 `LLMUnknownPurpose`（不做静默默认，防止节点名写错）。"""
    route = PURPOSE_ROUTES.get(purpose)
    if route is None:
        raise LLMUnknownPurpose(
            f"未知的 LLM 用途：{purpose!r}（可选：{', '.join(sorted(PURPOSE_ROUTES))}）"
        )
    return route


@dataclass
class LLMResponse:
    """一次 LLM 调用的结果（成功或降级失败都以对象返回，不向业务抛网络异常 —— 红线 10）。"""

    ok: bool
    content: str = ""
    model: str = ""
    purpose: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: int = 0
    retries: int = 0              # 总重试次数（主模型 + 降级模型合计，不含首次尝试）
    fallback_used: bool = False   # 是否发生了 pro → flash 降级
    degraded: bool = False        # 红线 10：走降级路径（含 fallback / 全失败）
    error: str | None = None      # 脱敏后的错误摘要（不含 API Key / 完整 prompt）
    trace_id: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """可写日志 / 进 GraphState 的摘要字典（不含密钥与正文）。"""
        return {
            "ok": self.ok,
            "model": self.model,
            "purpose": self.purpose,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "latency_ms": self.latency_ms,
            "retries": self.retries,
            "fallback_used": self.fallback_used,
            "degraded": self.degraded,
            "error": self.error,
            "trace_id": self.trace_id,
        }


def _secret_value(value: Any) -> str:
    """从 `SecretStr` / str 中取明文用于请求头（只在内存中使用，绝不进日志 / repr / trace，红线 1）。"""
    if hasattr(value, "get_secret_value"):
        return str(value.get_secret_value())
    return str(value or "")


def _extract_content(payload: Mapping[str, Any]) -> str:
    """从 DeepSeek 官方响应里取 `choices[0].message.content`；结构非法抛 `LLMTransportError`。"""
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise LLMTransportError("响应缺少 choices")
    first = choices[0]
    message = first.get("message") if isinstance(first, Mapping) else None
    content = message.get("content") if isinstance(message, Mapping) else None
    if not isinstance(content, str):
        raise LLMTransportError("响应缺少 message.content")
    return content


def _extract_usage(payload: Mapping[str, Any]) -> tuple[int, int, dict[str, Any]]:
    """取 token 用量（缺失时记 0 —— 不影响主流程，便于计量展示）。"""
    usage = payload.get("usage")
    if not isinstance(usage, Mapping):
        return 0, 0, {}
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    return prompt_tokens, completion_tokens, dict(usage)


async def _httpx_post_json(
    url: str, api_key: str, payload: dict[str, Any], timeout_s: float
) -> dict[str, Any]:
    """默认传输实现：直接用 `httpx.AsyncClient` POST DeepSeek 官方 API（不走 OpenAI SDK / 兼容平台）。

    非 2xx / 网络异常 / 非法 JSON 一律转成 `LLMTransportError`（消息脱敏 + 截断，不含 Key）。
    """
    import httpx

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            response = await client.post(url, headers=headers, json=payload)
    except Exception as exc:  # noqa: BLE001 - 网络/超时统一转为可重试错误
        raise LLMTransportError(f"请求失败：{redact_text(str(exc))[:200]}") from exc
    if response.status_code >= 400:
        # 错误体可能回显敏感信息 → 脱敏并截断；状态码保留便于定位
        body = redact_text(response.text or "")[:200]
        raise LLMTransportError(f"HTTP {response.status_code}：{body}")
    try:
        data = response.json()
    except ValueError as exc:
        raise LLMTransportError("响应不是合法 JSON") from exc
    if not isinstance(data, dict):
        raise LLMTransportError("响应结构非法（非 JSON 对象）")
    return data



class LLMRouter:
    """DeepSeek 官方双模型路由器（`deepseek-flash` / `deepseek-v4-pro`），全节点统一入口。

    可注入：`transport`（默认 httpx 直连官方 API）、`tracer` / `trace_sink`（写 `trace_events` 并推 SSE）、
    `sleep`（测试用，替换指数退避等待）；`settings` 缺省走 `Settings()` 默认值（无 `.env` 时仍可构造，
    调用时因未配置 API 返回 `ok=False, degraded=True`，不抛异常 —— 红线 10）。
    """

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        transport: LLMTransport | None = None,
        tracer: Tracer | None = None,
        db_path: Any = None,
        thread_id: str | None = None,
        trace_sink: Callable[[dict[str, Any]], Any] | None = None,
        concurrency: int = DEFAULT_MAX_CONCURRENCY,
        backoff_base_s: float = DEFAULT_BACKOFF_BASE_S,
        sleep: Callable[[float], Awaitable[Any]] | None = None,
    ) -> None:
        cfg = settings if settings is not None else Settings()
        self.settings = cfg
        # 模型名严格来自 .env（contracts.md §八 / S2-infra.md §1.4）：不硬编码模型名（默认值仅在 Settings 里兜底）
        self.flash_model = str(cfg.deepseek_flash_model or "deepseek-flash")
        self.pro_model = str(cfg.deepseek_pro_model or "deepseek-v4-pro")
        self.base_url = str(cfg.deepseek_api_base_url or "").strip()
        # API Key 只在私有属性里保存明文，不进 repr / 日志 / trace（红线 1）
        self._api_key = _secret_value(cfg.deepseek_api_key).strip()
        # 单次调用缺省超时：与 S2-infra.md §1.4 各节点超时取较小值（尊重 .env 的 LLM_TIMEOUT_S 收紧）
        self.default_timeout_s = float(cfg.llm_timeout_s)
        self.max_retries = int(cfg.llm_max_retries)
        self.transport: LLMTransport = transport or _httpx_post_json
        self.tracer = tracer
        self.db_path = db_path
        self.thread_id = thread_id
        self.trace_sink = trace_sink
        self.backoff_base_s = max(0.0, float(backoff_base_s))
        self._sleep = sleep or asyncio.sleep
        # S2-infra.md §4.9：并发保护（asyncio.Semaphore 默认 8）
        self._semaphore = asyncio.Semaphore(max(1, int(concurrency)))

    @classmethod
    def from_settings(cls, settings: Settings, **kwargs: Any) -> "LLMRouter":
        """从 `app.config.Settings` 构造（模型名 / base_url / key / 超时 / 重试全部来自 contracts.md §八 变量）。"""
        return cls(settings, **kwargs)

    @property
    def api_configured(self) -> bool:
        """是否配置了可用的 API（base_url 与 key 都不是占位符；占位符视为缺失，红线 1）。"""
        return not (
            is_placeholder(self.base_url) or is_placeholder(self._api_key)
        )

    @property
    def endpoint_url(self) -> str:
        """对话补全完整 URL：`{base_url}/chat/completions`（若 base_url 已含路径则不重复拼接）。"""
        base = self.base_url.rstrip("/")
        if not base:
            return ""
        if base.endswith(CHAT_COMPLETIONS_PATH):
            return base
        return base + CHAT_COMPLETIONS_PATH

    def model_for_role(self, role: str) -> str:
        """按角色取模型名（flash / pro）；pro 未配置时退回 flash（降级可用，红线 10）。"""
        if role == MODEL_ROLE_PRO:
            return self.pro_model or self.flash_model
        return self.flash_model or self.pro_model

    def safe_summary(self) -> dict[str, Any]:
        """脱敏摘要（可安全写日志 / 健康检查）：Key 固定为 *** 或空。"""
        return {
            "flash_model": self.flash_model,
            "pro_model": self.pro_model,
            "base_url": self.base_url,
            "api_key": "***" if self._api_key else "",
            "max_retries": self.max_retries,
            "default_timeout_s": self.default_timeout_s,
            "api_configured": self.api_configured,
        }

    def __repr__(self) -> str:  # pragma: no cover - 防止调试打印时泄露 Key（红线 1）
        return (
            f"LLMRouter(flash_model={self.flash_model!r}, pro_model={self.pro_model!r},"
            f" endpoint={self.endpoint_url!r}, api_configured={self.api_configured})"
        )


    async def complete(
        self,
        purpose: str,
        messages: Sequence[Mapping[str, Any]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        timeout_s: float | None = None,
        response_format: Mapping[str, Any] | None = None,
        trace_id: str | None = None,
        tracer: Tracer | None = None,
    ) -> LLMResponse:
        """按 `purpose` 路由执行一次对话补全（S2-infra.md §1.4 表）；不向业务抛网络异常（红线 10）。

        入参：`purpose` 见 `PURPOSE_ROUTES`；`messages` 为 `[{role, content}]`；
        可选覆盖 `temperature` / `max_tokens` / `timeout_s` / `response_format`（S3 的 JSON 分类会用到）。
        返回 `LLMResponse`：`ok=False` 时 `degraded=True` 且带脱敏 `error`，调用方走规则 / 模板兜底。
        """
        route = route_for(purpose)
        effective_trace_id = resolve_trace_id(trace_id)
        # 解析 tracer：显式 > 构造注入 > 按 db_path/sink 新建（写 trace_events，红线 8）
        active_tracer = tracer or self.tracer
        if active_tracer is None:
            active_tracer = Tracer(
                effective_trace_id,
                thread_id=self.thread_id,
                db_path=self.db_path,
                sink=self.trace_sink,
            )

        def _finish(response: LLMResponse) -> LLMResponse:
            """统一出口：写 trace 事件（成功 done / 失败 error），再返回响应对象。"""
            # 01/10：所有调用记录 model / tokens / latency / retries / trace_id
            active_tracer.emit(
                purpose,
                "done" if response.ok else "error",
                model=response.model or None,
                latency_ms=response.latency_ms,
                prompt_tokens=response.prompt_tokens or None,
                completion_tokens=response.completion_tokens or None,
                retry=response.retries,
                error=response.error,
                # 不落 prompt 原文：只记用途 / 条数 / 长度 / 是否降级等元数据（S2-infra.md §4.11）
                payload={
                    "purpose": purpose,
                    "messages": len(messages),
                    "content_chars": len(response.content),
                    "fallback_used": response.fallback_used,
                    "ok": response.ok,
                },
                # SSE trace.source：降级时标 "降级"（红线 10）；正常不标（前端显示模型即可）
                source="降级" if response.degraded else None,
                trace_id=effective_trace_id,
            )
            return response

        started = time.perf_counter()
        # 入参基本校验（空 messages 属于编码错误，作为失败结果返回而不是抛异常）
        if not messages:
            return _finish(
                LLMResponse(
                    ok=False,
                    model=self.model_for_role(route.model_role),
                    purpose=purpose,
                    latency_ms=0,
                    degraded=True,
                    error="messages 不能为空",
                    trace_id=effective_trace_id,
                )
            )
        # 未配置 API（无 .env / 仍是占位符）：不发请求，直接降级（红线 1 + 红线 10）
        if not self.api_configured:
            return _finish(
                LLMResponse(
                    ok=False,
                    model=self.model_for_role(route.model_role),
                    purpose=purpose,
                    latency_ms=0,
                    degraded=True,
                    error="LLM 未配置：缺少 DEEPSEEK_API_KEY 或 DEEPSEEK_API_BASE_URL",
                    trace_id=effective_trace_id,
                )
            )

        eff_temperature = route.temperature if temperature is None else float(temperature)
        eff_max_tokens = route.max_tokens if max_tokens is None else int(max_tokens)
        # S2-infra.md §1.4 节点超时是上限；.env 的 LLM_TIMEOUT_S 只能进一步收紧（取 min）
        route_timeout = float(timeout_s) if timeout_s is not None else route.timeout_s
        eff_timeout = max(0.1, min(route_timeout, self.default_timeout_s))


        retries_counter = {"count": 0}
        primary_model = self.model_for_role(route.model_role)
        outcome = await self._run_attempts(
            primary_model,
            messages,
            temperature=eff_temperature,
            max_tokens=eff_max_tokens,
            timeout_s=eff_timeout,
            max_retries=self.max_retries,
            response_format=response_format,
            retries_counter=retries_counter,
        )
        model_used = primary_model
        fallback_used = False
        degraded = False

        # 红线 10：pro 全失败 → 切 flash 再试（S2-infra.md §1.4：重试 1 次）；仍失败由调用方走安全话术
        if not outcome.ok and route.fallback_role:
            fallback_used = True
            degraded = True
            fallback_model = self.model_for_role(route.fallback_role)
            outcome = await self._run_attempts(
                fallback_model,
                messages,
                temperature=eff_temperature,
                max_tokens=eff_max_tokens,
                timeout_s=eff_timeout,
                max_retries=FALLBACK_RETRIES,
                response_format=response_format,
                retries_counter=retries_counter,
            )
            model_used = fallback_model

        latency_ms = max(0, int(round((time.perf_counter() - started) * 1000)))
        if outcome.ok:
            return _finish(
                LLMResponse(
                    ok=True,
                    content=outcome.content,
                    model=model_used,
                    purpose=purpose,
                    prompt_tokens=outcome.prompt_tokens,
                    completion_tokens=outcome.completion_tokens,
                    latency_ms=latency_ms,
                    retries=retries_counter["count"],
                    fallback_used=fallback_used,
                    degraded=degraded,
                    error=None,
                    trace_id=effective_trace_id,
                    usage=outcome.usage,
                )
            )
        # 主模型（及降级模型）全部失败：返回 degraded 结果，不抛异常（调用方拿规则/模板话术兜底）
        return _finish(
            LLMResponse(
                ok=False,
                content="",
                model=model_used,
                purpose=purpose,
                latency_ms=latency_ms,
                retries=retries_counter["count"],
                fallback_used=fallback_used,
                degraded=True,
                error=outcome.error or "LLM 调用失败",
                trace_id=effective_trace_id,
            )
        )

    async def _run_attempts(
        self,
        model_name: str,
        messages: Sequence[Mapping[str, Any]],
        *,
        temperature: float,
        max_tokens: int,
        timeout_s: float,
        max_retries: int,
        response_format: Mapping[str, Any] | None,
        retries_counter: dict[str, int],
    ) -> "_AttemptOutcome":
        """对单个模型做「首次 + 最多 max_retries 次指数退避重试」；返回最后一次结果或错误。"""
        payload: dict[str, Any] = {
            "model": model_name,
            "messages": [dict(message) for message in messages],
            "temperature": temperature,
            "max_tokens": max_tokens,
            # 非流式：S3 的流式由上层按 SSE 分片；此处统一拿到完整响应便于重试与降级
            "stream": False,
        }
        if response_format is not None:
            payload["response_format"] = dict(response_format)
        last_error = "未知错误"
        for attempt_index in range(max(0, int(max_retries)) + 1):
            if attempt_index > 0:
                # 指数退避：第 1 次重试等 base，第 2 次等 base*2（S2-infra.md §1.4：最多 2 次重试）
                await self._backoff(attempt_index - 1)
                retries_counter["count"] += 1
            try:
                raw = await self._single_call(payload, timeout_s)
                content = _extract_content(raw)
                prompt_tokens, completion_tokens, usage = _extract_usage(raw)
                return _AttemptOutcome(
                    ok=True,
                    content=content,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    usage=usage,
                )
            except Exception as exc:  # noqa: BLE001 - 网络 / 超时 / 协议错误统一视为可重试失败
                last_error = redact_text(str(exc))[:200] or exc.__class__.__name__
                logger.warning(
                    "LLM 调用失败 model=%s attempt=%d/%d：%s",
                    model_name,
                    attempt_index + 1,
                    max_retries + 1,
                    last_error,
                )
        return _AttemptOutcome(ok=False, error=last_error)

    async def _single_call(self, payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        """并发信号量内的单次请求（`asyncio.wait_for` 双保险超时，超时视为失败触发重试）。"""
        async with self._semaphore:
            return await asyncio.wait_for(
                self.transport(self.endpoint_url, self._api_key, payload, timeout_s),
                timeout=timeout_s,
            )

    async def _backoff(self, retry_index: int) -> None:
        """指数退避等待（可注入 sleep，测试用 0 延迟）。"""
        delay = self.backoff_base_s * (2 ** max(0, retry_index))
        await self._sleep(delay)


@dataclass
class _AttemptOutcome:
    """单模型尝试结果（内部使用）：成功带 content/usage，失败带脱敏 error。"""

    ok: bool
    content: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    usage: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


def default_llm_router(**kwargs: Any) -> LLMRouter:
    """按 `.env` / 环境变量构造 `LLMRouter`；缺必填时回落 `Settings()` 默认（调用会降级，不抛错）。"""
    try:
        settings = get_settings()
    except SettingsError:
        # 无 `.env` 的本地演示 / 测试：允许构造，但 complete() 会返回 degraded 失败（红线 10）
        settings = Settings()
    return LLMRouter(settings, **kwargs)

