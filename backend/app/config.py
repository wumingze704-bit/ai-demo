"""应用配置（契约：design/docs/contracts.md §八；红线 1 敏感信息零硬编码）。

规则：
- 所有 Key/URL 只从 `backend/.env` 或环境变量读取，代码里不写任何真实值；
  环境变量名与 contracts.md §八 逐项一致（不新增 / 不改名）。
- 密钥字段统一用 `SecretStr`：`repr` / `str` / 日志都不会打印明文；
  需要明文时显式调用 `.get_secret_value()`，且任何地方不得打印 / 落盘。
- 缺失必填项（或仍是占位符 `<set-me>` 等）时抛出 `SettingsError`，
  报错信息只包含“环境变量名”，不包含值。
- `RERANK_MODE` 可选 `api` / `local`（默认 `local`）；`QDRANT_MODE` 可选 `local` / `remote`（默认 `local`）。
  对历史 / 占位写法（值里含 `|`，如 `api|local`）仍容错按 `local` 处理。
"""

from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# 路径基准用 `__file__` 反推（= backend/），避免受启动目录 cwd 影响：
# 无论从 `backend/` 还是仓库根启动，都指向同一份 `.env` 与 `data/`。
BACKEND_DIR = Path(__file__).resolve().parents[1]
# 本地配置文件（已被 .gitignore 忽略；仓库里只保留 .env.example 占位示例，红线 1）
ENV_FILE = BACKEND_DIR / ".env"

logger = logging.getLogger(__name__)

# 这些字面量一律视为“未配置 / 占位符”（与 .env.example 的 <set-me> 风格同一口径）
_PLACEHOLDER_LITERALS = {
    "",
    "set-me",
    "change-me",
    "changeme",
    "your-key-here",
    "replace-me",
    "todo",
}


class SettingsError(RuntimeError):
    """配置缺失 / 非法时抛出（消息只含环境变量名，不含密钥值）。"""


def is_placeholder(value: str | None) -> bool:
    """判断是否为空 / 占位符（`<set-me>`、`https://<host>`、`set-me` 等）。"""
    if value is None:
        return True
    text = value.strip()
    if text.lower() in _PLACEHOLDER_LITERALS:
        return True
    # 形如 `https://<deepseek-api-base>`、`http://<QDRANT_HOST>:6333` 的尖括号占位符也视为缺失，
    # 防止把示例值当成真实地址/密钥用（红线 1）。
    return "<" in text or ">" in text


def _resolve_path(value: str) -> Path:
    """相对路径按 `backend/` 解析（与运行目录无关）。"""
    # 约定（contracts.md §八）：SQLITE_PATH=./data/seed.sqlite、QDRANT_PATH=./data/qdrant
    # 都是相对 backend/ 的路径；绝对路径与 ~ 展开保持原样。
    path = Path(value).expanduser()
    return path if path.is_absolute() else (BACKEND_DIR / path)


class Settings(BaseSettings):
    """与 `backend/.env.example`（contracts.md §八）逐项对应的配置项。"""

    model_config = SettingsConfigDict(
        # 进程环境变量优先级高于 .env（pydantic-settings 默认行为），方便容器/测试覆盖
        env_file=str(ENV_FILE),
        # 统一 UTF-8：中文 Windows 默认 GBK，避免读 .env 里的中文注释报错
        env_file_encoding="utf-8",
        # 大小写不敏感：DEEPSEEK_API_KEY ↔ deepseek_api_key
        case_sensitive=False,
        # 多余/历史变量忽略；注意：测试里传参要用字段小写名，大写 kwargs 会被这里静默忽略
        extra="ignore",
    )

    # --- 模型（DeepSeek 官方 API：deepseek-flash / deepseek-v4-pro；不用 OpenAI 兼容/百炼） ---
    # 红线 1：Key 只从环境变量来，且用 SecretStr 包住（repr / log 不露明文）
    deepseek_api_key: SecretStr = SecretStr("")
    deepseek_api_base_url: str = ""
    # S2-infra.md §1.4：两个模型按节点路由；失败时 pro → flash 降级（红线 10）
    deepseek_flash_model: str = "deepseek-flash"
    deepseek_pro_model: str = "deepseek-v4-pro"
    llm_timeout_s: int = Field(default=30, ge=1)          # 单次调用超时（秒）
    llm_max_retries: int = Field(default=2, ge=0, le=5)   # 指数退避重试上限（S2-infra.md §1.4：最多 2 次）

    # --- Embedding / Rerank ---
    embedding_api_url: str = ""
    embedding_api_key: SecretStr = SecretStr("")
    embedding_model_name: str = "bge-m3"
    # 向量维度必须与 Qdrant `financial_docs` 集合维度一致（contracts.md §5.2）
    embedding_dim: int = Field(default=1024, ge=1)
    # api=调云端 Rerank；local=本地启发式兜底（S1-rag.md §4.4 在线步骤 5、红线 10）
    rerank_mode: Literal["api", "local"] = "local"
    rerank_api_url: str = ""
    rerank_api_key: SecretStr = SecretStr("")
    rerank_model_name: str = ""

    # --- 向量库 ---
    # Demo 默认 local 目录模式（S1-rag.md §1.3）；remote 才需要 QDRANT_URL/KEY
    qdrant_mode: Literal["local", "remote"] = "local"
    qdrant_url: str = ""
    qdrant_api_key: SecretStr = SecretStr("")
    qdrant_path: str = "./data/qdrant"
    # S1-rag.md §1.3：远程超时 5s；不可达时自动降级为本地 BM25 + SQLite
    qdrant_timeout_s: int = Field(default=5, ge=1)

    # --- 存储/缓存（可选 Redis；不填用内存） ---
    sqlite_path: str = "./data/app.sqlite"   # 相对 backend/ 解析（见 sqlite_file 属性）；T1-10 起业务库叫 app.sqlite
    redis_url: SecretStr = SecretStr("")       # 为空则限流/缓存走内存实现（S2-infra.md §4.9；可能含密码，故 SecretStr）

    # --- 限额/开关（S2-infra.md §4.9、S2-infra.md §4.7） ---
    rate_limit_per_user_per_min: int = Field(default=20, ge=1)   # 每用户 20 次/分钟
    rate_limit_global_per_min: int = Field(default=120, ge=1)    # 全局 120 次/分钟
    max_tool_calls_per_turn: int = Field(default=5, ge=1)        # 红线 5：单轮工具调用上限 5 次熔断
    max_context_tokens: int = Field(default=6000, ge=1)          # 上下文 token 预算（S4-intent-memory-context.md §4.3）
    buffer_chars: int = Field(default=12, ge=1)                  # 红线 7：流式缓冲攒批 10–20 字，默认 12
    evidence_compress: int = Field(default=1, ge=0, le=1)        # 1=开启证据压缩（S1-rag.md §4.4 在线步骤 8）
    enable_eval_log: int = Field(default=1, ge=0, le=1)          # 1=记录评测/运行日志（eval_results）

    # --- 外部数据源（contracts.md §八；S1-rag.md §3.1/§3.2；红线 13 出站保护） ---
    # 财报离线同步到本地；新闻 / 行情请求时拉取。fixture = 回放 FIXTURE_DIR 中录制数据，不联网
    market_data_provider: Literal["akshare", "tushare", "fixture"] = "akshare"
    tushare_token: SecretStr = SecretStr("")                     # 可选财务源；为空则不用 Tushare（红线 1：SecretStr）
    fixture_dir: str = "./tests/fixtures"                        # 录制好的 fixture 集（进 git，契约 §5.3）
    # 股票池：6–8 只跨行业，必须包含 fixture 集的 4 只（含 1 只银行、1 只触发风控的地产股）
    stock_pool: str = "600519,300750,601398,600606,000333,600276,002415,000002"
    market_data_rate_per_sec: float = Field(default=1.0, gt=0)   # 每个源单独令牌桶（默认 1 次/秒）
    market_data_timeout_s: float = Field(default=3.0, gt=0)      # 单次超时 3s（× 3 次 = 9s < 工具 10s，红线 5/13）
    market_data_max_retries: int = Field(default=2, ge=0, le=5)  # 指数退避重试上限
    market_data_breaker_fails: int = Field(default=5, ge=1)      # 连续失败 N 次熔断
    market_data_breaker_cooldown_s: int = Field(default=600, ge=1)  # 熔断冷却 10 分钟
    filings_download_timeout_s: int = Field(default=60, ge=1)    # PDF 下载只在同步脚本里发生
    filings_dir: str = "./data/filings"
    # 定时同步（仅 compose 的 scheduler 服务读取；0 = 只手动跑 CLI）
    news_sync_interval_min: int = Field(default=0, ge=0)
    financials_sync_interval_hours: int = Field(default=0, ge=0)
    news_stale_hours: int = Field(default=24, ge=1)              # 新闻超过多少小时未更新 → /healthz 标 stale
    news_cache_ttl_s: int = Field(default=300, ge=1)             # 新闻实时拉取缓存 5min
    quote_cache_ttl_s: int = Field(default=30, ge=1)             # 行情实时拉取缓存 30s
    snapshot_path: str = ""                                      # 评测快照目录；为空则用 SQLITE_PATH / QDRANT_PATH

    @field_validator("qdrant_mode", "rerank_mode", mode="before")
    @classmethod
    def _normalize_mode(cls, value: Any) -> Any:
        """占位写法（`local|remote` / `api|local` / 空）→ 默认 local。"""
        # 背景（DI-003，2026-12-19 已修文档）：旧版 .env.example 用 "api|local" 表达“二选一”，
        # 直接复制会无法通过 Literal 校验 → 这里把“含 | 或空”的占位写法落到默认 local；
        # 其它非法值仍交给 Pydantic 的 Literal 校验报错（不静默吞掉）。
        text = str(value or "").strip().lower()
        if not text or "|" in text:
            return "local"
        return text

    # ---- 派生路径（相对路径按 backend/ 解析） ----
    @property
    def sqlite_file(self) -> Path:
        """`SQLITE_PATH` 解析后的绝对路径（S1 的 sqlite3 只读连接直接用它）。"""
        return _resolve_path(self.sqlite_path)

    @property
    def qdrant_dir(self) -> Path:
        """`QDRANT_PATH` 解析后的绝对路径（`QDRANT_MODE=local` 时 Qdrant 本地目录）。"""
        return _resolve_path(self.qdrant_path)

    @property
    def fixture_path(self) -> Path:
        """`FIXTURE_DIR` 解析后的绝对路径（fixture 集：`tests/fixtures`，契约 §5.3）。"""
        return _resolve_path(self.fixture_dir)

    @property
    def filings_path(self) -> Path:
        """`FILINGS_DIR` 解析后的绝对路径（下载的定期报告 PDF；不进 git，红线 1）。"""
        return _resolve_path(self.filings_dir)

    @property
    def snapshot_dir(self) -> Path | None:
        """`SNAPSHOT_PATH` 解析后的绝对路径；为空表示不固定快照目录（评测用当前库）。"""
        text = (self.snapshot_path or "").strip()
        return _resolve_path(text) if text else None

    @property
    def stock_pool_codes(self) -> list[str]:
        """`STOCK_POOL` 解析成去重后的 6 位代码列表（非法项直接丢掉并告警，不抛异常）。"""
        codes: list[str] = []
        for raw in str(self.stock_pool or "").split(","):
            code = raw.strip()
            # 红线 2：只接受 6 位数字代码；写错的项不参与同步，避免把脏值写进 SQL
            if len(code) == 6 and code.isdigit() and code not in codes:
                codes.append(code)
            elif code:
                logger.warning("STOCK_POOL 中有非法代码（已忽略）：%r", code)
        return codes


    # ---- 必填校验（只报环境变量名，不报值 → 报错/日志都不会泄露密钥，红线 1） ----
    def missing_required(self) -> list[str]:
        """返回缺失 / 仍为占位符的**环境变量名**列表（不包含值）。

        必填口径：
        - 常驻必填：模型（`DEEPSEEK_*`）与 Embedding（`EMBEDDING_*`）——全链路依赖；
        - 条件必填：`RERANK_MODE=api` 时追加 rerank 三项；`QDRANT_MODE=remote` 时追加 `QDRANT_URL` / `QDRANT_API_KEY`；
          `local` 模式走本地兜底（红线 10），不强制要求 URL / Key。
        """
        missing: list[str] = []
        if is_placeholder(self.deepseek_api_key.get_secret_value()):
            missing.append("DEEPSEEK_API_KEY")
        if is_placeholder(self.deepseek_api_base_url):
            missing.append("DEEPSEEK_API_BASE_URL")
        if is_placeholder(self.embedding_api_url):
            missing.append("EMBEDDING_API_URL")
        if is_placeholder(self.embedding_api_key.get_secret_value()):
            missing.append("EMBEDDING_API_KEY")
        if self.rerank_mode == "api":
            # 只有显式选择云端 Rerank 才要求 URL / Key / Model
            if is_placeholder(self.rerank_api_url):
                missing.append("RERANK_API_URL")
            if is_placeholder(self.rerank_api_key.get_secret_value()):
                missing.append("RERANK_API_KEY")
            if is_placeholder(self.rerank_model_name):
                missing.append("RERANK_MODEL_NAME")
        if self.qdrant_mode == "remote":
            # 只有远程 Qdrant 才要求 URL / Key（local 用 QDRANT_PATH 本地目录）
            if is_placeholder(self.qdrant_url):
                missing.append("QDRANT_URL")
            if is_placeholder(self.qdrant_api_key.get_secret_value()):
                missing.append("QDRANT_API_KEY")
        return missing

    def validate_required(self) -> "Settings":
        """校验必填项；缺失时抛 `SettingsError`（消息只含变量名 + 操作提示，可安全展示）。"""
        missing = self.missing_required()
        if missing:
            # 只拼接环境变量名（绝不拼值）：错误信息可写日志 / 返回给开发者排查
            raise SettingsError(
                "缺少必填环境变量（或仍是占位符）："
                + ", ".join(missing)
                + f"。请复制 backend/.env.example 为 {ENV_FILE.name} 并填写后重试。"
            )
        return self

    def safe_summary(self) -> dict[str, Any]:
        """脱敏摘要：密钥统一输出 `***`，可安全写日志 / 健康检查。"""
        # 注意：这里只列可公开的运行参数；密钥字段固定为 "***"（不暴露长度/前缀），
        # 需要真实值时由调用方显式 `.get_secret_value()` 并在使用点自行保证不落日志（红线 1）。
        return {
            "deepseek_api_key": "***",
            "deepseek_api_base_url": self.deepseek_api_base_url,
            "deepseek_flash_model": self.deepseek_flash_model,
            "deepseek_pro_model": self.deepseek_pro_model,
            "llm_timeout_s": self.llm_timeout_s,
            "llm_max_retries": self.llm_max_retries,
            "embedding_model_name": self.embedding_model_name,
            "embedding_dim": self.embedding_dim,
            "rerank_mode": self.rerank_mode,
            "qdrant_mode": self.qdrant_mode,
            "qdrant_timeout_s": self.qdrant_timeout_s,
            "sqlite_path": self.sqlite_path,
            "redis_url": "***" if self.redis_url.get_secret_value() else "",
            "max_tool_calls_per_turn": self.max_tool_calls_per_turn,
            "max_context_tokens": self.max_context_tokens,
            "buffer_chars": self.buffer_chars,
            "evidence_compress": bool(self.evidence_compress),
            "enable_eval_log": bool(self.enable_eval_log),
            # 外部数据源（S1-rag.md §3.2；Tushare Token 同样脱敏）
            "market_data_provider": self.market_data_provider,
            "tushare_token": "***" if self.tushare_token.get_secret_value() else "",
            "fixture_dir": self.fixture_dir,
            "stock_pool": self.stock_pool,
            "market_data_rate_per_sec": self.market_data_rate_per_sec,
            "market_data_timeout_s": self.market_data_timeout_s,
            "market_data_max_retries": self.market_data_max_retries,
            "market_data_breaker_fails": self.market_data_breaker_fails,
            "market_data_breaker_cooldown_s": self.market_data_breaker_cooldown_s,
            "filings_dir": self.filings_dir,
            "filings_download_timeout_s": self.filings_download_timeout_s,
            "news_stale_hours": self.news_stale_hours,
            "news_cache_ttl_s": self.news_cache_ttl_s,
            "quote_cache_ttl_s": self.quote_cache_ttl_s,
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """进程级单例：读取 `.env` / 环境变量并做必填校验；缺失时抛 `SettingsError`。

    用 `lru_cache(maxsize=1)` 避免每个请求重复解析 .env / 重复校验；
    日志只输出 `safe_summary()`（脱敏），绝不打印原始 settings。
    """
    settings = Settings()
    settings.validate_required()
    logger.debug("settings loaded: %s", settings.safe_summary())
    return settings


def clear_settings_cache() -> None:
    """清空单例缓存（测试 / 热更新 .env 时使用）。"""
    # 单测里 monkeypatch 环境变量后必须清缓存，否则会拿到上一个用例的 Settings 实例
    get_settings.cache_clear()

