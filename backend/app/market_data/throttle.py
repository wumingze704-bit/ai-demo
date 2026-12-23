"""外部数据出站保护（红线 13；S1-rag.md §3.2、contracts.md §九）。

每个数据源一个 `SourceGuard`，四道闸按固定顺序生效：
1. **熔断**：连续失败 `MARKET_DATA_BREAKER_FAILS`（默认 5）次 → 打开 `MARKET_DATA_BREAKER_COOLDOWN_S`（默认 10 分钟），
   期间直接抛 `CircuitOpenError`，**不发任何请求**；
2. **限流**：令牌桶（`MARKET_DATA_RATE_PER_SEC`，默认 1 次/秒）——相邻两次调用至少间隔 `1/rate` 秒；
3. **超时**：单次 `MARKET_DATA_TIMEOUT_S`（默认 3s）——akshare 是同步库、内部 requests 没有超时参数，
   这里用守护线程 + `join(timeout)` 兜底（超时线程可能跑完，但调用方立刻拿到超时结果）；
4. **退避重试**：最多 `MARKET_DATA_MAX_RETRIES`（默认 2）次，退避 `BASE * 2^n`。

预算校验（红线 5 / 13）：3s × (2 + 1) = 9s，加退避 0.3 + 0.6 = **9.9s < 工具层 10s 超时**，
所以执行器对访问外部数据的工具不再重试（重试只在这里发生）。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

logger = logging.getLogger(__name__)

# 退避基数：保证「超时 × (重试+1) + 退避合计」仍小于工具层 10s 超时（红线 5 / 13）
BACKOFF_BASE_S = 0.3


class MarketDataError(RuntimeError):
    """外部数据层的基础异常（业务层只捕获这一类，避免把第三方库的异常形态泄到上层）。"""


class CircuitOpenError(MarketDataError):
    """熔断打开中：冷却期内不再发请求（红线 13）。"""


class SourceUnavailableError(MarketDataError):
    """重试耗尽仍失败：调用方走降级（用最近一次同步的数据并注明数据时间，红线 10）。"""


def _now_iso() -> str:
    """UTC ISO8601 时间戳（与 schema.sql 的时间列口径一致）。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def run_with_timeout(fn: Callable[..., Any], timeout_s: float, *args: Any, **kwargs: Any) -> Any:
    """在守护线程里跑 `fn`，超过 `timeout_s` 抛 `TimeoutError`（同步库的超时兜底）。"""
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["value"] = fn(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - 原样带回主线程再抛出，保留第三方异常类型
            box["error"] = exc

    worker = threading.Thread(target=target, daemon=True)  # daemon：超时后不阻塞进程退出
    worker.start()
    worker.join(timeout_s)
    if worker.is_alive():
        raise TimeoutError(f"外部请求超时（>{timeout_s}s）")
    if "error" in box:
        raise box["error"]
    return box.get("value")


@dataclass
class SourceState:
    """单个数据源的运行时状态（`market_data_health()` 直接读它）。"""

    name: str
    calls: int = 0                     # 实际发出的请求数（不含熔断拦下的）
    retries: int = 0                   # 重试次数
    failures: int = 0                  # 累计失败次数
    consecutive_failures: int = 0       # 连续失败次数（熔断判据）
    last_error: str = ""
    last_call_at: str = ""
    last_success_at: str = ""
    opened_at: float | None = None      # 熔断打开时刻（monotonic 秒）

    def snapshot(self, *, now: float, cooldown_s: float) -> dict[str, Any]:
        """转成可 JSON 化的健康摘要（不给单调时钟原值，只给剩余冷却秒数）。"""
        open_now = self.opened_at is not None and (now - self.opened_at) < cooldown_s
        remaining = max(0.0, cooldown_s - (now - self.opened_at)) if open_now else 0.0
        return {
            "calls": self.calls,
            "retries": self.retries,
            "failures": self.failures,
            "consecutive_failures": self.consecutive_failures,
            "breaker_open": open_now,
            "breaker_cooldown_remaining_s": round(remaining, 1),
            "last_error": self.last_error,
            "last_call_at": self.last_call_at,
            "last_success_at": self.last_success_at,
        }


class SourceGuard:
    """一个数据源的出站闸门（熔断 + 限流 + 超时 + 退避重试）。`sleep` / `clock` / `runner` 可注入以便单测。"""

    def __init__(
        self,
        name: str,
        *,
        rate_per_sec: float = 1.0,
        timeout_s: float = 3.0,
        max_retries: int = 2,
        breaker_fails: int = 5,
        cooldown_s: float = 600.0,
        backoff_base_s: float = BACKOFF_BASE_S,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        runner: Callable[..., Any] = run_with_timeout,
    ) -> None:
        self.name = name
        self.rate_per_sec = float(rate_per_sec)
        self.timeout_s = float(timeout_s)
        self.max_retries = int(max_retries)
        self.breaker_fails = int(breaker_fails)
        self.cooldown_s = float(cooldown_s)
        self.backoff_base_s = float(backoff_base_s)
        self._sleep = sleep
        self._clock = clock
        self._runner = runner
        self.state = SourceState(name=name)
        self._next_allowed = 0.0
        self._lock = threading.Lock()

    def _wait_token(self) -> None:
        """令牌桶（简化为匀速间隔）：保证相邻两次真实请求间隔 ≥ `1/rate` 秒（红线 13）。"""
        interval = 1.0 / max(self.rate_per_sec, 1e-6)
        with self._lock:
            now = self._clock()
            wait = self._next_allowed - now
            if wait > 0:
                self._sleep(wait)
            self._next_allowed = max(now, self._next_allowed) + interval

    def _breaker_open(self, now: float) -> bool:
        """熔断是否仍然打开（超过冷却时间自动半开，允许再试一次）。"""
        opened = self.state.opened_at
        return opened is not None and (now - opened) < self.cooldown_s

    def call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """经四道闸调用一次外部接口；成功返回原值，失败按规则重试，最终抛 `MarketDataError` 子类。"""
        attempts = self.max_retries + 1
        last_exc: BaseException | None = None
        for attempt in range(attempts):
            now = self._clock()
            if self._breaker_open(now):
                # 熔断打开：立刻失败，不再消耗网络请求（红线 13）
                raise CircuitOpenError(
                    f"{self.name} 熔断中（{self.state.last_error or '连续失败'}），冷却剩余 "
                    f"{self.cooldown_s - (now - self.state.opened_at):.0f}s"
                )
            self._wait_token()
            self.state.calls += 1
            self.state.last_call_at = _now_iso()
            try:
                result = self._runner(fn, self.timeout_s, *args, **kwargs)
            except BaseException as exc:  # noqa: BLE001 - 所有异常统一计入失败，重试用尽后再抛
                last_exc = exc
                with self._lock:
                    self.state.failures += 1
                    self.state.consecutive_failures += 1
                    self.state.last_error = f"{type(exc).__name__}: {exc}"[:300]
                    if self.state.consecutive_failures >= self.breaker_fails:
                        self.state.opened_at = self._clock()
                        logger.warning(
                            "%s 连续失败 %d 次 → 熔断 %.0fs",
                            self.name,
                            self.state.consecutive_failures,
                            self.cooldown_s,
                        )
                if attempt < attempts - 1:
                    self.state.retries += 1
                    self._sleep(self.backoff_base_s * (2 ** attempt))
                continue
            # 成功：清空连续失败计数并解除熔断
            with self._lock:
                self.state.consecutive_failures = 0
                self.state.opened_at = None
                self.state.last_success_at = _now_iso()
                self.state.last_error = ""
            return result
        raise SourceUnavailableError(f"{self.name} 重试 {self.max_retries} 次仍失败：{last_exc}") from last_exc

    def snapshot(self) -> dict[str, Any]:
        """当前状态摘要（含熔断剩余冷却秒数），写进 `market_data_health()`。"""
        return self.state.snapshot(now=self._clock(), cooldown_s=self.cooldown_s)


# ---- 进程级注册表（`market_data_health()` 与 provider 共用同一批 guard）----
_REGISTRY: dict[str, SourceGuard] = {}
_REGISTRY_LOCK = threading.Lock()


def get_guard(name: str, **kwargs: Any) -> SourceGuard:
    """取（或新建）某个数据源的 guard；已存在时忽略 kwargs（由第一次构造时的配置决定）。"""
    with _REGISTRY_LOCK:
        guard = _REGISTRY.get(name)
        if guard is None:
            guard = SourceGuard(name, **kwargs)
            _REGISTRY[name] = guard
        return guard


def reset_guards() -> None:
    """清空注册表（测试用：每个用例从干净的熔断 / 限流状态开始）。"""
    with _REGISTRY_LOCK:
        _REGISTRY.clear()


def guards_health() -> dict[str, dict[str, Any]]:
    """全部数据源的状态快照（各源状态、熔断情况）。"""
    with _REGISTRY_LOCK:
        return {name: guard.snapshot() for name, guard in _REGISTRY.items()}
