"""数据源装配与健康检查（S1-rag.md §3.2；contracts.md §7.1 `/healthz.market_data`）。

`build_providers(settings)` 按 `MARKET_DATA_PROVIDER` 装配四个 Protocol：
- `fixture`：`FixtureProvider`（回放录制数据，不联网，单测 / mock 评测用）；
- `akshare`（默认）：`AkshareProvider`（财务 / 新闻 / 行情）+ `CninfoProvider`（定期报告）；
- `tushare`：配置了 `TUSHARE_TOKEN` 时财务走 `TushareProvider`，其余仍走 AKShare / 巨潮。

`market_data_health()` 汇总各源状态与熔断情况（T3-04 接到 `/healthz`；这里先给同步脚本 / CLI 用）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.market_data.akshare_provider import AkshareProvider
from app.market_data.cninfo_provider import CninfoProvider
from app.market_data.fixture_provider import FixtureProvider
from app.market_data.throttle import SourceGuard, get_guard, guards_health
from app.market_data.tushare_provider import TushareProvider


@dataclass
class ProviderSet:
    """四个 Protocol 的装配结果（同步脚本 / 工具层共用，避免各自 new 一遍）。"""

    financial: Any      # FinancialProvider
    filings: Any        # FilingProvider
    news: Any           # NewsProvider
    quote: Any          # QuoteProvider
    provider: str       # akshare / tushare / fixture


def _guard_kwargs(settings: Any) -> dict[str, Any]:
    """从 Settings 取红线的出站参数（限流 / 超时 / 重试 / 熔断），逐项对应 contracts.md §八。"""
    return {
        "rate_per_sec": float(getattr(settings, "market_data_rate_per_sec", 1.0)),
        "timeout_s": float(getattr(settings, "market_data_timeout_s", 3.0)),
        "max_retries": int(getattr(settings, "market_data_max_retries", 2)),
        "breaker_fails": int(getattr(settings, "market_data_breaker_fails", 5)),
        "cooldown_s": float(getattr(settings, "market_data_breaker_cooldown_s", 600)),
    }


def _secret(settings: Any, field: str) -> str:
    """取 SecretStr 字段的明文（只在构造 provider 时用一次，不落日志，红线 1）。"""
    value = getattr(settings, field, "")
    return value.get_secret_value() if hasattr(value, "get_secret_value") else str(value or "")


def default_settings() -> Any:
    """拿 Settings；无 `.env` 时回落默认值（脚本 / 测试在不配密钥时也能跑 fixture 模式）。"""
    from app.config import Settings, SettingsError, get_settings  # noqa: PLC0415

    try:
        return get_settings()
    except SettingsError:
        return Settings()


def build_providers(settings: Any = None, *, guards: dict[str, SourceGuard] | None = None) -> ProviderSet:
    """按 `MARKET_DATA_PROVIDER` 装配四个 Protocol（`guards` 可注入，测试用）。"""
    settings = settings or default_settings()
    provider = str(getattr(settings, "market_data_provider", "akshare") or "akshare")

    if provider == "fixture":
        fixture = FixtureProvider(getattr(settings, "fixture_path", "tests/fixtures"))
        return ProviderSet(financial=fixture, filings=fixture, news=fixture, quote=fixture, provider="fixture")

    kwargs = _guard_kwargs(settings)
    ak_guards = guards or {
        name: get_guard(f"akshare:{name}", **kwargs) for name in ("financial", "news", "quote")
    }
    akshare = AkshareProvider(guards=ak_guards)
    cninfo = CninfoProvider(
        guard=get_guard("cninfo:filings", **kwargs),
        download_timeout_s=float(getattr(settings, "filings_download_timeout_s", 60)),
    )
    financial: Any = akshare
    if provider == "tushare":
        token = _secret(settings, "tushare_token")
        if token:
            financial = TushareProvider(token, guard=get_guard("tushare:financial", **kwargs))
        else:
            # 声明 tushare 但没配 Token：回退 AKShare 并告警（不静默失败，也不把空 Token 发出去）
            import logging  # noqa: PLC0415

            logging.getLogger(__name__).warning("MARKET_DATA_PROVIDER=tushare 但 TUSHARE_TOKEN 为空 → 回退 akshare")
    return ProviderSet(financial=financial, filings=cninfo, news=akshare, quote=akshare, provider=provider)


def market_data_health(settings: Any = None) -> dict[str, Any]:
    """外部数据源健康摘要：当前 provider + 各源状态与熔断情况（`/healthz.market_data` 的数据源部分）。"""
    settings = settings or default_settings()
    sources = guards_health()
    breaker_open = any(item.get("breaker_open") for item in sources.values())
    return {
        "provider": str(getattr(settings, "market_data_provider", "akshare") or "akshare"),
        "ok": not breaker_open,
        "sources": sources,
    }
