"""令牌桶限流（契约：design/docs/11-resilience-idempotency.md §4.9、15-api-sse-env.md §7.1 错误码 4290）。

- 参数：每用户 20 req/min、全局 120 req/min（来自 `RATE_LIMIT_PER_USER_PER_MIN` / `RATE_LIMIT_GLOBAL_PER_MIN`）；
- 算法：令牌桶（容量 = 每分钟配额，按秒匀速补充）；用户桶与全局桶都通过才消费；
- 存储：`REDIS_URL` 可用则用 Redis（Lua 原子扣减，多实例共享），否则内存；Redis 出错自动回退内存（红线 10）；
- 超限返回 `RateLimitDecision(allowed=False, scope=..., retry_after_s=...)`，W3 中间件据此返回 HTTP 429
  + `Retry-After`（头）+ JSON `{code: "4290", ...}`（15 §7.1）；
- 红线 1：不记录任何密钥；`user_id` 只作为桶 key（Redis key 仅拼 `user_id`，不含 query / 凭据）。
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from typing import Any, Callable, Protocol

logger = logging.getLogger(__name__)

# 15 §7.1 错误码：4290 限流；429 响应头
ERROR_CODE_RATE_LIMITED = "4290"
RETRY_AFTER_HEADER = "Retry-After"
# Redis 连接超时（秒）：快速失败回退内存（红线 10）
REDIS_TIMEOUT_S = 1.0


class RateLimitStoreError(RuntimeError):
    """Redis 限流存储异常（由 `RateLimiter.allow` 捕获并回退内存）。"""


@dataclass(frozen=True)
class RateLimitDecision:
    """一次限流判定结果（`allow()` 返回；可直接映射 429 + Retry-After）。"""

    allowed: bool
    scope: str | None = None       # 被哪一层限流："user" | "global"；通过时为 None
    retry_after_s: int = 0         # 建议等待秒数（Retry-After；通过时为 0）
    limit: int = 0                 # 触发的配额（次/分钟）
    remaining: float = 0.0         # 通过时：用户桶剩余令牌数（观测用）


def retry_after_headers(decision: RateLimitDecision) -> dict[str, str]:
    """生成 429 响应头（`Retry-After: <秒>`；最小 1 秒，避免客户端立即重试打满）。"""
    if decision.allowed:
        return {}
    return {RETRY_AFTER_HEADER: str(max(1, int(decision.retry_after_s)))}


class TokenBucket:
    """内存令牌桶：容量 `capacity`，每分钟补满 `capacity`（即 `capacity/60` 个/秒）。"""

    def __init__(
        self,
        capacity: float,
        *,
        refill_per_minute: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.capacity = float(capacity)
        self.refill_per_s = float(refill_per_minute if refill_per_minute is not None else capacity) / 60.0
        self._clock = clock or time.monotonic
        # 初始满桶：允许突发到配额上限（例如首次 20 个并发请求），之后匀速恢复
        self._tokens = float(capacity)
        self._last = self._clock()

    def _refill(self, now: float) -> None:
        """按经过的时间补令牌（不超过容量；时间回拨按 0 处理）。"""
        elapsed = max(0.0, now - self._last)
        if elapsed > 0:
            self._tokens = min(self.capacity, self._tokens + elapsed * self.refill_per_s)
            self._last = now

    def available_tokens(self, now: float | None = None) -> float:
        """当前可用令牌数（只读 peek，不消费）。"""
        current = self._clock() if now is None else now
        self._refill(current)
        return self._tokens

    def consume(self, now: float | None = None, cost: float = 1.0) -> bool:
        """尝试消费 `cost` 个令牌；足够则扣除并返回 True，否则不扣返回 False。"""
        current = self._clock() if now is None else now
        self._refill(current)
        if self._tokens < cost:
            return False
        self._tokens -= cost
        return True

    def retry_after_s(self, now: float | None = None, cost: float = 1.0) -> int:
        """距离凑够 `cost` 个令牌还需多少秒（向上取整，至少 1）。"""
        current = self._clock() if now is None else now
        self._refill(current)
        missing = cost - self._tokens
        if missing <= 0:
            return 0
        if self.refill_per_s <= 0:
            return 60
        return max(1, int(math.ceil(missing / self.refill_per_s)))

    def reset(self) -> None:
        """重置为满桶（测试 / 管理用）。"""
        self._tokens = self.capacity
        self._last = self._clock()


class RateLimitBackend(Protocol):
    """限流后端协议（内存实现走 `TokenBucket`；Redis 实现走 Lua 原子脚本）。"""

    def consume(
        self, user_id: str, *, per_user_per_min: int, global_per_min: int
    ) -> RateLimitDecision:  # pragma: no cover - 协议声明
        ...


class RedisRateLimitBackend:
    """Redis 令牌桶后端（Lua 原子执行「补令牌 + 双桶校验 + 扣减」，多实例一致）。"""

    # KEYS[1]=用户桶, KEYS[2]=全局桶
    # ARGV: now_ms, user_cap, user_rate_per_ms, global_cap, global_rate_per_ms
    _LUA_SCRIPT = """
local function peek(key, capacity, rate, now_ms)
  local vals = redis.call('HMGET', key, 'tokens', 'ts')
  local tokens = tonumber(vals[1])
  local ts = tonumber(vals[2])
  if tokens == nil then tokens = capacity; ts = now_ms end
  if ts == nil then ts = now_ms end
  local elapsed = math.max(0, now_ms - ts)
  tokens = math.min(capacity, tokens + elapsed * rate)
  return tokens
end
local function store(key, tokens, ttl_ms, now_ms)
  redis.call('HSET', key, 'tokens', tostring(tokens), 'ts', tostring(now_ms))
  redis.call('PEXPIRE', key, ttl_ms)
end
local now_ms = tonumber(ARGV[1])
local user_cap = tonumber(ARGV[2])
local user_rate = tonumber(ARGV[3])
local global_cap = tonumber(ARGV[4])
local global_rate = tonumber(ARGV[5])
local user_tokens = peek(KEYS[1], user_cap, user_rate, now_ms)
local global_tokens = peek(KEYS[2], global_cap, global_rate, now_ms)
local ttl_ms = math.max(60000, math.ceil(user_cap / user_rate) * 2000)
if user_tokens < 1 then
  store(KEYS[1], user_tokens, ttl_ms, now_ms)
  store(KEYS[2], global_tokens, ttl_ms, now_ms)
  return {0, 'user', math.ceil((1 - user_tokens) / user_rate), user_tokens}
end
if global_tokens < 1 then
  store(KEYS[1], user_tokens, ttl_ms, now_ms)
  store(KEYS[2], global_tokens, ttl_ms, now_ms)
  return {0, 'global', math.ceil((1 - global_tokens) / global_rate), user_tokens}
end
store(KEYS[1], user_tokens - 1, ttl_ms, now_ms)
store(KEYS[2], global_tokens - 1, ttl_ms, now_ms)
return {1, '', 0, user_tokens - 1}
"""

    def __init__(
        self,
        client: Any,
        *,
        prefix: str = "rate_limit",
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        self._client = client
        self._prefix = prefix
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))

    @classmethod
    def from_url(cls, redis_url: str, *, prefix: str = "rate_limit") -> "RedisRateLimitBackend":
        """按 `REDIS_URL` 建连并 ping；失败抛 `RateLimitStoreError`（由工厂回退内存）。"""
        try:
            import redis
        except ImportError as exc:  # pragma: no cover - 当前环境通常未装 redis
            raise RateLimitStoreError("redis 包未安装") from exc
        try:
            client = redis.Redis.from_url(
                redis_url,
                socket_connect_timeout=REDIS_TIMEOUT_S,
                socket_timeout=REDIS_TIMEOUT_S,
                decode_responses=True,
            )
            client.ping()
        except Exception as exc:  # noqa: BLE001
            raise RateLimitStoreError(f"Redis 连接失败：{str(exc)[:200]}") from exc
        return cls(client, prefix=prefix)

    def consume(self, user_id: str, *, per_user_per_min: int, global_per_min: int) -> RateLimitDecision:
        """执行 Lua 脚本扣减；任何 Redis 异常抛 `RateLimitStoreError`。"""
        now_ms = int(self._clock_ms())
        user_cap = float(max(1, per_user_per_min))
        global_cap = float(max(1, global_per_min))
        user_rate = user_cap / 60000.0
        global_rate = global_cap / 60000.0
        try:
            result = self._client.eval(
                self._LUA_SCRIPT,
                2,
                f"{self._prefix}:user:{user_id}",
                f"{self._prefix}:global",
                str(now_ms),
                str(user_cap),
                str(user_rate),
                str(global_cap),
                str(global_rate),
            )
        except Exception as exc:  # noqa: BLE001
            raise RateLimitStoreError(str(exc)[:200]) from exc
        allowed = bool(int(result[0]))
        scope = str(result[1]) if result[1] else None
        retry_ms = float(result[2] or 0)
        retry_after_s = 0 if allowed else max(1, int(math.ceil(retry_ms / 1000.0)))
        limit = per_user_per_min if scope == "user" else global_per_min if scope == "global" else 0
        return RateLimitDecision(
            allowed=allowed,
            scope=None if allowed else scope,
            retry_after_s=retry_after_s,
            limit=limit,
            remaining=float(result[3] or 0),
        )



class RateLimiter:
    """双桶限流器：用户桶（每用户每分钟）+ 全局桶（全站每分钟）；先两桶都通过再扣减。

    内存实现按需为每个 `user_id` 懒创建桶（`_user_buckets`）；
    若传入 `backend`（如 `RedisRateLimitBackend`）则优先委托它，出错回退内存（红线 10）。
    """

    def __init__(
        self,
        *,
        per_user_per_min: int = 20,
        global_per_min: int = 120,
        clock: Callable[[], float] | None = None,
        backend: RateLimitBackend | None = None,
    ) -> None:
        self.per_user_per_min = max(1, int(per_user_per_min))
        self.global_per_min = max(1, int(global_per_min))
        self._clock = clock or time.monotonic
        self._global_bucket = TokenBucket(self.global_per_min, clock=self._clock)
        self._user_buckets: dict[str, TokenBucket] = {}
        self._backend = backend
        # backend 出错一次后熔断为内存实现，避免每个请求都等 Redis 超时
        self._backend_broken = False

    @classmethod
    def from_settings(cls, settings: Any, *, clock: Callable[[], float] | None = None) -> "RateLimiter":
        """按 `Settings`（`RATE_LIMIT_*` / `REDIS_URL`）构造；Redis 不可用自动回退内存（红线 10）。"""
        redis_url = getattr(settings, "redis_url", "")
        if hasattr(redis_url, "get_secret_value"):
            redis_url = redis_url.get_secret_value()
        backend: RateLimitBackend | None = None
        text = str(redis_url or "").strip()
        if text and "<" not in text and ">" not in text:
            try:
                backend = RedisRateLimitBackend.from_url(text)
                logger.info("限流后端：Redis")
            except Exception as exc:  # noqa: BLE001
                logger.warning("Redis 限流不可用，回退内存：%s", str(exc)[:200])
                backend = None
        return cls(
            per_user_per_min=int(settings.rate_limit_per_user_per_min),
            global_per_min=int(settings.rate_limit_global_per_min),
            clock=clock,
            backend=backend,
        )

    def _user_bucket(self, user_id: str) -> TokenBucket:
        """懒创建并复用用户桶（同一 user_id 共享配额）。"""
        bucket = self._user_buckets.get(user_id)
        if bucket is None:
            bucket = TokenBucket(self.per_user_per_min, clock=self._clock)
            self._user_buckets[user_id] = bucket
        return bucket

    def allow(self, user_id: str) -> RateLimitDecision:
        """判定本次请求是否放行（不修改历史记录以外的状态：通过时各扣 1 个令牌）。"""
        # 优先 Redis 后端（多实例共享限流状态）；失败/未配置走内存
        if self._backend is not None and not self._backend_broken:
            try:
                return self._backend.consume(
                    user_id,
                    per_user_per_min=self.per_user_per_min,
                    global_per_min=self.global_per_min,
                )
            except Exception as exc:  # noqa: BLE001 - 回退内存（红线 10）
                logger.warning("Redis 限流执行失败，熔断回退内存：%s", str(exc)[:200])
                self._backend_broken = True

        now = self._clock()
        user_bucket = self._user_bucket(user_id)
        user_available = user_bucket.available_tokens(now)
        if user_available < 1:
            return RateLimitDecision(
                allowed=False,
                scope="user",
                retry_after_s=user_bucket.retry_after_s(now),
                limit=self.per_user_per_min,
                remaining=user_available,
            )
        global_available = self._global_bucket.available_tokens(now)
        if global_available < 1:
            # 全局超限：不扣用户桶（避免“被全局拒绝还消耗用户配额”）
            return RateLimitDecision(
                allowed=False,
                scope="global",
                retry_after_s=self._global_bucket.retry_after_s(now),
                limit=self.global_per_min,
                remaining=global_available,
            )
        # 两桶都通过 → 原子（单线程内顺序）扣减
        user_bucket.consume(now)
        self._global_bucket.consume(now)
        return RateLimitDecision(
            allowed=True,
            scope=None,
            retry_after_s=0,
            limit=self.per_user_per_min,
            remaining=user_bucket.available_tokens(now),
        )

    def reset(self) -> None:
        """重置全部桶（测试 / 管理用）。"""
        self._user_buckets.clear()
        self._global_bucket.reset()
        self._backend_broken = False


def default_rate_limiter() -> RateLimiter:
    """按 `.env` / 环境变量构造限流器；无 `.env` 时用默认配额（20 / 120）内存实现。"""
    from app.config import Settings, SettingsError, get_settings

    try:
        settings = get_settings()
    except SettingsError:
        settings = Settings()
    return RateLimiter.from_settings(settings)

