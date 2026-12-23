"""结果缓存 / 指标缓存（契约：design/docs/S2-infra.md §4.9、S4-intent-memory-context.md §4.1、contracts.md §八）。

- 结果缓存 TTL 5 分钟（`RESULT_TTL_S=300`）：简单意图 / 查询结果缓存，命中时 trace `source="缓存"`；
- 指标缓存 TTL 10 分钟（`METRIC_TTL_S=600`）：常用指标（SQLite 查询结果）缓存；
- `REDIS_URL` 存在且可用则用 Redis，否则**回退内存**；Redis 运行期出错也自动回退内存（红线 10，不白屏 / 不裸 500）；
- 缓存 key 统一 `sha1(稳定 JSON)`：不把原始 query / 凭据明文写进 key（红线 1 / S2-infra.md §4.11）；
- 单机 demo 默认内存实现（线程安全，`clock` 可注入便于测试 TTL）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from typing import Any, Callable, Protocol, Sequence, runtime_checkable

logger = logging.getLogger(__name__)

# T2-03 / S4-intent-memory-context.md §4.1：结果缓存 5min；指标缓存 10min（TTL 5–10min）
RESULT_TTL_S = 300
METRIC_TTL_S = 600
# Redis 连接/读写超时（秒）：不可达时快速失败回退内存，不能拖慢主链路（红线 10）
REDIS_TIMEOUT_S = 1.0


class CacheStoreError(RuntimeError):
    """存储层错误（Redis 不可达 / 数据损坏）；由 `FallbackStore` 捕获并回退内存。"""


@runtime_checkable
class KeyValueStore(Protocol):
    """键值存储协议：`get` 返回 `(hit, value)`，区分“未命中”与“存了 None”。"""

    def get(self, key: str) -> tuple[bool, Any]:  # pragma: no cover - 协议声明
        ...

    def set(self, key: str, value: Any, ttl_s: float) -> None:  # pragma: no cover
        ...

    def delete(self, key: str) -> None:  # pragma: no cover
        ...

    def clear(self) -> None:  # pragma: no cover
        ...


class MemoryStore:
    """进程内 TTL 存储（线程安全；`clock` 可注入，用单调时钟避免系统时间跳变）。"""

    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.monotonic
        # key -> (expires_at, value)；expires_at 为绝对单调时间
        self._data: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> tuple[bool, Any]:
        """取未过期的值；过期视为未命中并清理该键。"""
        now = self._clock()
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return False, None
            expires_at, value = entry
            if expires_at <= now:
                self._data.pop(key, None)
                return False, None
            return True, value

    def set(self, key: str, value: Any, ttl_s: float) -> None:
        """写入并设置 TTL（秒）；ttl<=0 表示立即过期（不存储）。"""
        if ttl_s <= 0:
            self.delete(key)
            return
        expires_at = self._clock() + float(ttl_s)
        with self._lock:
            self._data[key] = (expires_at, value)

    def delete(self, key: str) -> None:
        """删除单个键（幂等）。"""
        with self._lock:
            self._data.pop(key, None)

    def clear(self) -> None:
        """清空全部缓存（测试 / 热更新用）。"""
        with self._lock:
            self._data.clear()


class RedisStore:
    """Redis 存储适配（`REDIS_URL` 配置时使用；值用 JSON 包裹以支持任意可序列化对象）。"""

    def __init__(
        self,
        redis_url: str,
        *,
        namespace: str = "cache",
        socket_timeout: float = REDIS_TIMEOUT_S,
    ) -> None:
        try:
            import redis  # 延迟导入：未安装 redis 包时不阻塞（回退内存）
        except ImportError as exc:  # pragma: no cover - 当前环境通常未装 redis
            raise CacheStoreError("redis 包未安装") from exc
        self._client = redis.Redis.from_url(
            redis_url,
            socket_connect_timeout=socket_timeout,
            socket_timeout=socket_timeout,
            decode_responses=True,
        )
        # 启动时 ping 一次：连不上立即暴露 → 工厂回退内存，避免每个请求都等超时
        try:
            self._client.ping()
        except Exception as exc:  # noqa: BLE001
            raise CacheStoreError(f"Redis 连接失败：{str(exc)[:200]}") from exc
        self._namespace = namespace

    def _full(self, key: str) -> str:
        """加命名空间前缀，避免与同一 Redis 的其它业务键冲突。"""
        return f"{self._namespace}:{key}"

    def get(self, key: str) -> tuple[bool, Any]:
        """读 Redis；网络/解码错误抛 `CacheStoreError`（由 `FallbackStore` 处理）。"""
        try:
            raw = self._client.get(self._full(key))
        except Exception as exc:  # noqa: BLE001
            raise CacheStoreError(str(exc)[:200]) from exc
        if raw is None:
            return False, None
        try:
            return True, json.loads(raw)
        except (TypeError, ValueError):
            # 值损坏当作未命中（不抛给业务）
            return False, None

    def set(self, key: str, value: Any, ttl_s: float) -> None:
        """写 Redis（JSON 序列化；ttl 秒级过期）；失败抛 `CacheStoreError`。"""
        if ttl_s <= 0:
            self.delete(key)
            return
        ttl_seconds = max(1, int(round(ttl_s)))
        try:
            # default=str：缓存里可能有 dataclass / Path 等，降级成字符串而不是抛错
            payload = json.dumps(value, ensure_ascii=False, default=str)
            self._client.setex(self._full(key), ttl_seconds, payload)
        except Exception as exc:  # noqa: BLE001
            raise CacheStoreError(str(exc)[:200]) from exc

    def delete(self, key: str) -> None:
        """删除键（失败抛 `CacheStoreError`）。"""
        try:
            self._client.delete(self._full(key))
        except Exception as exc:  # noqa: BLE001
            raise CacheStoreError(str(exc)[:200]) from exc

    def clear(self) -> None:
        """Redis 实现下清空本命名空间前缀的键（SCAN 避免 KEYS 阻塞）。"""
        try:
            pattern = f"{self._namespace}:*"
            for key in self._client.scan_iter(match=pattern):
                self._client.delete(key)
        except Exception as exc:  # noqa: BLE001
            raise CacheStoreError(str(exc)[:200]) from exc


class FallbackStore:
    """主存储失败自动回退内存（红线 10）：Redis 抖动时请求照常读本地缓存。"""

    def __init__(self, primary: KeyValueStore, fallback: KeyValueStore) -> None:
        self.primary = primary
        self.fallback = fallback

    def get(self, key: str) -> tuple[bool, Any]:
        """先读主存储；出错只告警并读内存兜底。"""
        try:
            return self.primary.get(key)
        except Exception as exc:  # noqa: BLE001 - 任何 Redis 异常都降级为内存
            logger.warning("缓存主存储读取失败，回退内存：%s", str(exc)[:200])
            return self.fallback.get(key)

    def set(self, key: str, value: Any, ttl_s: float) -> None:
        """写主存储；失败时写内存（不抛异常）；成功也写一份内存便于主存储异常时兜底。"""
        try:
            self.primary.set(key, value, ttl_s)
            self.fallback.set(key, value, ttl_s)
        except Exception as exc:  # noqa: BLE001
            logger.warning("缓存主存储写入失败，回退内存：%s", str(exc)[:200])
            self.fallback.set(key, value, ttl_s)

    def delete(self, key: str) -> None:
        """两边都删，保证失效一致（失败只告警）。"""
        for store in (self.primary, self.fallback):
            try:
                store.delete(key)
            except Exception as exc:  # noqa: BLE001
                logger.warning("缓存删除失败（已忽略）：%s", str(exc)[:200])

    def clear(self) -> None:
        """两边都清空（失败只告警）。"""
        for store in (self.primary, self.fallback):
            try:
                store.clear()
            except Exception as exc:  # noqa: BLE001
                logger.warning("缓存清空失败（已忽略）：%s", str(exc)[:200])



def make_cache_key(*parts: Any) -> str:
    """生成稳定缓存 key：`sha1(排序后的 JSON)`（避免长 key / 原始 query 明文进 Redis，红线 1 / 12）。

    注意：不同入参若 JSON 语义相同（如 `{"a":1,"b":2}` 与 `{"b":2,"a":1}`）会得到同一个 key。
    """
    canonical = json.dumps(list(parts), ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha1(canonical.encode("utf-8")).hexdigest()


def result_cache_key(user_id: str, query: str, slots: dict[str, Any] | None = None) -> str:
    """L1 结果缓存 key：`hash(user_id + normalized_query + slots)`（S4-intent-memory-context.md §4.1 缓存口径）。"""
    normalized = " ".join((query or "").split()).lower()
    return make_cache_key("result", user_id, normalized, slots or {})


def metric_cache_key(
    stock_code: str,
    report_period: str | None = None,
    metrics: Sequence[str] | None = None,
) -> str:
    """L2 静态指标缓存 key：`(stock_code, report_period, metrics)` 规范化后取 hash。"""
    keys = sorted(str(item) for item in metrics) if metrics else None
    return make_cache_key("metric", stock_code, report_period, keys)


def _cache_configured(redis_url: str | None) -> bool:
    """判断 `REDIS_URL` 是否为真实配置（空 / 含占位符 `<...>` 视为未配置 —— 与 config.is_placeholder 同口径）。"""
    text = str(redis_url or "").strip()
    return bool(text) and "<" not in text and ">" not in text


def build_cache_store(
    redis_url: str | None = "",
    *,
    namespace: str = "cache",
    clock: Callable[[], float] | None = None,
) -> KeyValueStore:
    """构造缓存存储：有可用 Redis 则 `FallbackStore(Redis, Memory)`，否则纯内存（红线 10）。

    Redis 包缺失 / 连接失败 / ping 超时 → 只告警并返回内存实现，不影响请求。
    """
    memory = MemoryStore(clock=clock)
    if not _cache_configured(redis_url):
        return memory
    try:
        primary = RedisStore(str(redis_url), namespace=namespace)
        logger.info("缓存后端：Redis（namespace=%s），失败自动回退内存", namespace)
        return FallbackStore(primary, memory)
    except Exception as exc:  # noqa: BLE001 - 任何建连失败都回退内存
        logger.warning("Redis 缓存不可用，回退内存：%s", str(exc)[:200])
        return memory


class Cache:
    """带命名空间与默认 TTL 的缓存门面（`get` 返回 `(hit, value)`，调用方可标 trace `source="缓存"`）。"""

    def __init__(
        self,
        store: KeyValueStore | None = None,
        *,
        namespace: str = "cache",
        default_ttl: float = RESULT_TTL_S,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.store: KeyValueStore = store if store is not None else MemoryStore(clock=clock)
        self.namespace = namespace
        self.default_ttl = float(default_ttl)

    def _full_key(self, key: str) -> str:
        """给 key 加命名空间前缀，隔离 result / metric 等不同用途。"""
        return f"{self.namespace}:{key}" if self.namespace else key

    def get(self, key: str) -> tuple[bool, Any]:
        """读缓存：`(True, value)` 命中；`(False, None)` 未命中/已过期。"""
        return self.store.get(self._full_key(key))

    def set(self, key: str, value: Any, ttl_s: float | None = None) -> None:
        """写缓存（缺省用 `default_ttl`）；存储异常已被 `FallbackStore` / 内存兜底，不会抛到业务。"""
        self.store.set(self._full_key(key), value, self.default_ttl if ttl_s is None else float(ttl_s))

    def delete(self, key: str) -> None:
        """删除单个 key。"""
        self.store.delete(self._full_key(key))

    def clear(self) -> None:
        """清空当前缓存存储。"""
        self.store.clear()


def result_cache(
    store: KeyValueStore | None = None,
    *,
    clock: Callable[[], float] | None = None,
) -> Cache:
    """结果缓存（TTL 5 分钟，命名空间 `result`；S4-intent-memory-context.md §4.1 L1）。"""
    return Cache(store, namespace="result", default_ttl=RESULT_TTL_S, clock=clock)


def metric_cache(
    store: KeyValueStore | None = None,
    *,
    clock: Callable[[], float] | None = None,
) -> Cache:
    """指标缓存（TTL 10 分钟，命名空间 `metric`；S4-intent-memory-context.md §4.1 L2）。"""
    return Cache(store, namespace="metric", default_ttl=METRIC_TTL_S, clock=clock)


def default_cache(
    redis_url: str | None = "",
    *,
    namespace: str = "cache",
    default_ttl: float = RESULT_TTL_S,
    clock: Callable[[], float] | None = None,
) -> Cache:
    """按 `REDIS_URL`（来自 Settings.redis_url）构造默认缓存；不可用时自动内存。"""
    store = build_cache_store(redis_url, namespace=namespace, clock=clock)
    return Cache(store, namespace=namespace, default_ttl=default_ttl, clock=clock)

