"""T2-03 验证：结果缓存 5min / 指标缓存 10min、Redis 缺失自动回退内存、令牌桶限流（20/min·120/min）与 429 语义。

对应 DoD（TASKS.md T2-03）：超限返回 429 语义；缓存命中可被 trace 标记 `source=缓存`。
契约：11-resilience-idempotency.md §4.9、15-api-sse-env.md §八 / §7.1（4290）、04-intent-routing.md §4.1。
"""

from __future__ import annotations

import pytest

from app.config import Settings
from app.core.cache import (
    METRIC_TTL_S,
    RESULT_TTL_S,
    Cache,
    CacheStoreError,
    FallbackStore,
    MemoryStore,
    build_cache_store,
    default_cache,
    make_cache_key,
    metric_cache,
    metric_cache_key,
    result_cache,
    result_cache_key,
)
from app.core.rate_limit import (
    ERROR_CODE_RATE_LIMITED,
    RateLimiter,
    RateLimitStoreError,
    RedisRateLimitBackend,
    TokenBucket,
    retry_after_headers,
)


class FakeClock:
    """可推进的假时钟（单调秒）；用于确定性验证 TTL 与令牌桶补充。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# ---------------------------------------------------------------------------
# 缓存
# ---------------------------------------------------------------------------
def test_ttl_and_namespaces_for_result_and_metric_cache() -> None:
    """结果缓存 TTL 5min、指标缓存 10min；命名空间隔离；过期自动失效。"""
    assert RESULT_TTL_S == 300 and METRIC_TTL_S == 600
    clock = FakeClock()
    store = MemoryStore(clock=clock)
    results = result_cache(store, clock=clock)
    metrics = metric_cache(store, clock=clock)
    assert results.default_ttl == 300 and metrics.default_ttl == 600

    results.set("k1", {"answer": "ok"})
    assert results.get("k1") == (True, {"answer": "ok"})
    # 同名 key 在不同命名空间互不干扰
    assert metrics.get("k1") == (False, None)
    metrics.set("k1", {"revenue": 1297.5})
    assert metrics.get("k1") == (True, {"revenue": 1297.5})

    clock.advance(299)
    assert results.get("k1")[0] is True
    clock.advance(2)  # 共 301s > 300s
    assert results.get("k1") == (False, None)
    # 指标缓存 10min 内仍有效
    assert metrics.get("k1") == (True, {"revenue": 1297.5})
    clock.advance(301)  # 指标共 602s > 600s
    assert metrics.get("k1") == (False, None)

    # delete / clear
    results.set("k2", 1)
    results.delete("k2")
    assert results.get("k2") == (False, None)
    results.set("k3", 3)
    results.clear()
    assert results.get("k3") == (False, None)


def test_cache_keys_are_hashed_normalized_and_stable() -> None:
    """缓存 key = sha1(稳定 JSON)：不暴露原始 query 明文；空白/大小写归一；槽位不同则 key 不同。"""
    key_a = result_cache_key("u1", "茅台营收多少")
    assert len(key_a) == 40  # sha1 hex
    assert "茅台" not in key_a  # 不把原始 query 写进 key（红线 1 / 12 §4.11）
    assert key_a == result_cache_key("u1", "  茅台营收多少 ")
    assert key_a != result_cache_key("u2", "茅台营收多少")
    assert key_a != result_cache_key("u1", "茅台营收多少", {"stock_code": "600519"})

    metric_a = metric_cache_key("600519", "2026Q3", ["revenue", "debt_ratio"])
    metric_b = metric_cache_key("600519", "2026Q3", ["debt_ratio", "revenue"])
    assert metric_a == metric_b  # 指标列表顺序不影响 key
    assert metric_a != metric_cache_key("300750", "2026Q3", ["revenue", "debt_ratio"])
    assert make_cache_key("a", 1) == make_cache_key("a", 1)


def test_redis_unavailable_falls_back_to_memory() -> None:
    """红线 10：Redis 未安装 / 连不上时 `build_cache_store` 回退内存；运行期主存储故障由 FallbackStore 兜底。"""
    store = build_cache_store("redis://127.0.0.1:1/0")  # 端口 1 不可达 / redis 包缺失
    store.set("k", {"v": 1}, 60)
    assert store.get("k") == (True, {"v": 1})

    class BrokenStore:
        """模拟运行期故障的 Redis：所有操作抛 CacheStoreError。"""

        def get(self, key: str) -> tuple[bool, object]:
            raise CacheStoreError("redis down")

        def set(self, key: str, value: object, ttl_s: float) -> None:
            raise CacheStoreError("redis down")

        def delete(self, key: str) -> None:
            raise CacheStoreError("redis down")

        def clear(self) -> None:
            raise CacheStoreError("redis down")

    memory = MemoryStore()
    fallback = FallbackStore(BrokenStore(), memory)
    fallback.set("k2", 42, 60)  # 主存储写失败 → 内存写成功
    assert fallback.get("k2") == (True, 42)
    fallback.delete("k2")  # 两边都删（主存储异常被吞掉）
    assert fallback.get("k2") == (False, None)

    # 未配置 REDIS_URL 时直接从内存开始
    cache = default_cache("")
    cache.set("k3", 7)
    assert cache.get("k3") == (True, 7)


def test_cache_hit_flag_can_mark_source_cache() -> None:
    """调用方用 `(hit, value)` 区分命中：命中时可把 trace.source 标记为 “缓存”。"""
    clock = FakeClock()
    cache = Cache(MemoryStore(clock=clock), namespace="tool", default_ttl=60)
    key = make_cache_key("tool", "query_financial_db", "args")
    hit, _ = cache.get(key)
    assert hit is False
    cache.set(key, {"rows": [1]})
    hit, value = cache.get(key)
    assert hit is True and value == {"rows": [1]}


# ---------------------------------------------------------------------------
# 限流
# ---------------------------------------------------------------------------
def test_token_bucket_refill_and_retry_after() -> None:
    """令牌桶：容量 2、每分钟补 60（1/s）；耗尽后 retry_after_s 至少 1 秒，补充后可继续消费。"""
    clock = FakeClock()
    bucket = TokenBucket(2, refill_per_minute=60, clock=clock)
    assert bucket.consume() is True
    assert bucket.consume() is True
    assert bucket.consume() is False
    assert bucket.retry_after_s() == 1
    clock.advance(1.0)
    assert bucket.consume() is True
    clock.advance(30.0)
    assert bucket.available_tokens() == pytest.approx(2.0)  # 不会超过容量


def test_per_user_rate_limit_returns_retry_after() -> None:
    """每用户 20 req/min：第 21 次被拒（scope=user），带 Retry-After；时间推进后恢复。"""
    clock = FakeClock()
    limiter = RateLimiter(per_user_per_min=20, global_per_min=120, clock=clock)
    for _ in range(20):
        decision = limiter.allow("u1")
        assert decision.allowed is True and decision.scope is None
    denied = limiter.allow("u1")
    assert denied.allowed is False and denied.scope == "user" and denied.limit == 20
    assert denied.retry_after_s >= 1
    headers = retry_after_headers(denied)
    assert headers == {"Retry-After": str(denied.retry_after_s)}
    assert retry_after_headers(RateLimiter(clock=clock).allow("u-ok")) == {}
    assert ERROR_CODE_RATE_LIMITED == "4290"
    # 其它用户不受影响
    assert limiter.allow("u2").allowed is True
    # 20/60 = 0.333/s；等 3 秒补回 1 个令牌
    clock.advance(3.0)
    assert limiter.allow("u1").allowed is True


def test_global_rate_limit_scope_and_header() -> None:
    """全局 120/min：全站配额耗尽时 scope=global（不扣该用户的用户桶），响应头带 Retry-After。"""
    clock = FakeClock()
    limiter = RateLimiter(per_user_per_min=100, global_per_min=5, clock=clock)
    for index in range(5):
        assert limiter.allow(f"u{index}").allowed is True
    denied = limiter.allow("u-new")
    assert denied.allowed is False and denied.scope == "global" and denied.limit == 5
    assert denied.retry_after_s >= 1
    assert retry_after_headers(denied)["Retry-After"] == str(denied.retry_after_s)


def test_rate_limiter_from_settings_uses_env_limits() -> None:
    """`RATE_LIMIT_PER_USER_PER_MIN` / `RATE_LIMIT_GLOBAL_PER_MIN` 来自 Settings（默认 20 / 120）。"""
    settings = Settings(_env_file=None, rate_limit_per_user_per_min=3, rate_limit_global_per_min=10)
    limiter = RateLimiter.from_settings(settings, clock=FakeClock())
    assert limiter.per_user_per_min == 3 and limiter.global_per_min == 10
    assert [limiter.allow("u1").allowed for _ in range(4)] == [True, True, True, False]


def test_rate_limit_falls_back_to_memory_when_redis_backend_breaks() -> None:
    """红线 10：Redis 后端抛错时熔断回退内存实现，限流仍生效（不会放行 / 不会裸 500）。"""
    class BrokenBackend:
        """模拟 Redis 限流后端异常。"""

        def consume(self, user_id: str, *, per_user_per_min: int, global_per_min: int):
            raise RateLimitStoreError("redis down")

    limiter = RateLimiter(
        per_user_per_min=1,
        global_per_min=10,
        clock=FakeClock(),
        backend=BrokenBackend(),
    )
    assert limiter.allow("u1").allowed is True
    denied = limiter.allow("u1")
    assert denied.allowed is False and denied.scope == "user"
    assert limiter._backend_broken is True  # 已熔断，后续直接走内存


def test_redis_rate_limit_backend_result_parsing() -> None:
    """Redis 后端按 Lua 脚本返回值解析 allowed / scope / retry_after_s / limit（用假 client 验证胶水层）。"""

    class FakeClient:
        """记录 eval 调用并返回预设 Lua 结果。"""

        def __init__(self, results: list[list]) -> None:
            self.results = list(results)
            self.eval_calls: list[tuple] = []

        def eval(self, script: str, numkeys: int, *args: str) -> list:
            self.eval_calls.append((script, numkeys, *args))
            return self.results.pop(0)

    client = FakeClient([[1, "", 0, 19], [0, "user", 5000, 0.0], [0, "global", 2500, 1.0]])
    backend = RedisRateLimitBackend(client, clock_ms=lambda: 1000)

    ok = backend.consume("u1", per_user_per_min=20, global_per_min=120)
    assert ok.allowed is True and ok.scope is None and ok.remaining == 19.0
    user_denied = backend.consume("u1", per_user_per_min=20, global_per_min=120)
    assert user_denied.allowed is False and user_denied.scope == "user"
    assert user_denied.retry_after_s == 5 and user_denied.limit == 20
    global_denied = backend.consume("u1", per_user_per_min=20, global_per_min=120)
    assert global_denied.allowed is False and global_denied.scope == "global"
    assert global_denied.retry_after_s == 3 and global_denied.limit == 120
    # Lua 脚本传了 2 个 key（用户桶 + 全局桶）且用户桶 key 含 user_id
    _, numkeys, *args = client.eval_calls[0]
    assert numkeys == 2 and args[0] == "rate_limit:user:u1" and args[1] == "rate_limit:global"

