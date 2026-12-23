"""T0-04/T0-05 验证：config.py 必填校验、占位处理、密钥不泄露。"""

from __future__ import annotations

import pytest

from app.config import (
    ENV_FILE,
    Settings,
    SettingsError,
    clear_settings_cache,
    get_settings,
    is_placeholder,
)

# 需要清理/测试的全部 env 变量名（与 contracts.md §八 / backend/.env.example 的 45 个变量一一对应）
ALL_ENV_NAMES = (
    "DEEPSEEK_API_KEY", "DEEPSEEK_API_BASE_URL", "DEEPSEEK_FLASH_MODEL", "DEEPSEEK_PRO_MODEL",
    "LLM_TIMEOUT_S", "LLM_MAX_RETRIES",
    "EMBEDDING_API_URL", "EMBEDDING_API_KEY", "EMBEDDING_MODEL_NAME", "EMBEDDING_DIM",
    "RERANK_MODE", "RERANK_API_URL", "RERANK_API_KEY", "RERANK_MODEL_NAME",
    "QDRANT_MODE", "QDRANT_URL", "QDRANT_API_KEY", "QDRANT_PATH", "QDRANT_TIMEOUT_S",
    "SQLITE_PATH", "REDIS_URL",
    "RATE_LIMIT_PER_USER_PER_MIN", "RATE_LIMIT_GLOBAL_PER_MIN", "MAX_TOOL_CALLS_PER_TURN",
    "MAX_CONTEXT_TOKENS", "BUFFER_CHARS", "EVIDENCE_COMPRESS", "ENABLE_EVAL_LOG",
    # T1-09 / T1-10 新增的外部数据源与新鲜度配置（contracts.md §八）
    "MARKET_DATA_PROVIDER", "TUSHARE_TOKEN", "FIXTURE_DIR", "STOCK_POOL",
    "MARKET_DATA_RATE_PER_SEC", "MARKET_DATA_TIMEOUT_S", "MARKET_DATA_MAX_RETRIES",
    "MARKET_DATA_BREAKER_FAILS", "MARKET_DATA_BREAKER_COOLDOWN_S",
    "FILINGS_DOWNLOAD_TIMEOUT_S", "FILINGS_DIR",
    "NEWS_SYNC_INTERVAL_MIN", "FINANCIALS_SYNC_INTERVAL_HOURS",
    "NEWS_STALE_HOURS", "NEWS_CACHE_TTL_S", "QUOTE_CACHE_TTL_S", "SNAPSHOT_PATH",
)

# 最小合法必填集合（注意：Settings 构造传参必须用“字段小写名”，
# 大写 env 名会被 model_config.extra="ignore" 静默忽略 → 测试会误判）
VALID_REQUIRED = {
    "deepseek_api_key": "sk-test-not-a-real-key",
    "deepseek_api_base_url": "https://api.example.test",
    "embedding_api_url": "https://embed.example.test",
    "embedding_api_key": "emb-test-not-a-real-key",
}


def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """清空所有相关环境变量：避免本机 shell / 已有 .env 干扰用例（测试只用显式传入的值）。"""
    for name in ALL_ENV_NAMES:
        # raising=False：变量不存在也不报错（幂等清理）
        monkeypatch.delenv(name, raising=False)


def test_is_placeholder() -> None:
    """占位符判定口径：空 / `<...>` 尖括号 / `set-me` 视为缺失；看起来像真实值的字符串不算占位（红线 1）。"""
    assert is_placeholder(None) is True
    assert is_placeholder("") is True
    assert is_placeholder("<set-me>") is True
    assert is_placeholder("https://<deepseek-api-base>") is True
    assert is_placeholder("set-me") is True
    assert is_placeholder("sk-real-looking-value") is False


def test_missing_required_reports_env_names_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """缺必填时：`missing_required` 只列变量名；`validate_required` 抛 `SettingsError` 且提示去补 .env。"""
    _clear_env(monkeypatch)
    # _env_file=None：禁用 backend/.env，确保只受本用例的环境变量影响
    settings = Settings(_env_file=None)
    assert settings.missing_required() == [
        "DEEPSEEK_API_KEY", "DEEPSEEK_API_BASE_URL", "EMBEDDING_API_URL", "EMBEDDING_API_KEY",
    ]
    with pytest.raises(SettingsError) as exc:
        settings.validate_required()
    message = str(exc.value)
    assert "DEEPSEEK_API_KEY" in message
    assert ENV_FILE.name in message


def test_placeholder_values_are_treated_as_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """`<set-me>` 占位符等同缺失：防止把示例值当真实 Key 使用（红线 1）。"""
    _clear_env(monkeypatch)
    settings = Settings(
        _env_file=None,
        deepseek_api_key="<set-me>",
        deepseek_api_base_url="https://api.example.test",
        embedding_api_url="https://embed.example.test",
        embedding_api_key="emb-test",
    )
    assert settings.missing_required() == ["DEEPSEEK_API_KEY"]


def test_mode_placeholders_default_to_local(monkeypatch: pytest.MonkeyPatch) -> None:
    """DI-003 的历史占位写法（值含 `|`）容错为默认 local，保证旧 .env 仍可启动。"""
    _clear_env(monkeypatch)
    settings = Settings(_env_file=None, qdrant_mode="local|remote", rerank_mode="api|local")
    assert settings.qdrant_mode == "local"
    assert settings.rerank_mode == "local"


def test_remote_qdrant_and_api_rerank_require_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """条件必填：remote Qdrant 需 URL+Key；api Rerank 需 URL+Key+Model（local 模式不强制，红线 10 兜底）。"""
    _clear_env(monkeypatch)
    settings = Settings(_env_file=None, **VALID_REQUIRED, qdrant_mode="remote", rerank_mode="api")
    missing = settings.missing_required()
    assert set(missing) == {
        "RERANK_API_URL", "RERANK_API_KEY", "RERANK_MODEL_NAME", "QDRANT_URL", "QDRANT_API_KEY",
    }


def test_secrets_never_appear_in_repr_or_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    """红线 1：密钥不得出现在 repr / str / safe_summary 中；摘要固定输出 `***`。"""
    _clear_env(monkeypatch)
    secret = "sk-super-secret-value-should-not-leak"
    settings = Settings(_env_file=None, **{**VALID_REQUIRED, "deepseek_api_key": secret})
    assert secret not in repr(settings)
    assert secret not in str(settings)
    summary = settings.safe_summary()
    assert secret not in str(summary)
    assert summary["deepseek_api_key"] == "***"


def test_get_settings_validates_and_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    """`get_settings()`：缺必填先抛 `SettingsError`；补齐环境变量后返回单例，默认值/路径解析符合契约。"""
    _clear_env(monkeypatch)
    clear_settings_cache()
    try:
        # 未配置任何必填项 → 必须明确报错（不能静默用空 Key 启动）
        with pytest.raises(SettingsError):
            get_settings()

        # 通过环境变量（而非构造 kwargs）注入必填项，模拟真实 .env 加载路径
        monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-not-a-real-key")
        monkeypatch.setenv("DEEPSEEK_API_BASE_URL", "https://api.example.test")
        monkeypatch.setenv("EMBEDDING_API_URL", "https://embed.example.test")
        monkeypatch.setenv("EMBEDDING_API_KEY", "emb-test-not-a-real-key")
        clear_settings_cache()  # 清缓存后重新加载

        settings = get_settings()
        # 默认模型名来自 S2-infra.md §1.4 的 DeepSeek 官方模型配置
        assert settings.deepseek_flash_model == "deepseek-flash"
        assert settings.deepseek_pro_model == "deepseek-v4-pro"
        # SQLITE_PATH=./data/app.sqlite 必须按 backend/ 解析成绝对路径（与 cwd 无关；T1-10 起改叫 app.sqlite）
        assert settings.sqlite_file.name == "app.sqlite"
        assert settings.sqlite_file.is_absolute()
    finally:
        # 无论断言成功与否都清缓存，避免污染其它用例（lru_cache 是进程级状态）
        clear_settings_cache()
