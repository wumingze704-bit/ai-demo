"""Embedding 客户端（契约：S1-rag.md §4.4 离线步骤 6 / 在线步骤 3；contracts.md §八 EMBEDDING_*；红线 1 / 10）。

- 优先调用云端 Embedding API（`EMBEDDING_API_URL` + `EMBEDDING_API_KEY`，BGE-M3 兼容接口）；
- 无 Key / 调用失败 → **本地确定性哈希向量兜底**（hashing trick：中文单字 + 二元组 + 英文词袋），
  并返回 `degraded=True`（红线 10：降级可用 + 标注）——保证无 `.env` 时 ingest / 检索也能跑通 local 演示；
- 密钥只放在实例属性里，不写日志（红线 1）；请求头只带 Bearer Key，不打印。

约定：向量维度 = `EMBEDDING_DIM`（默认 1024，与 Qdrant `financial_docs` 集合一致，contracts.md §5.2）。
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
from dataclasses import dataclass
from typing import Any, Sequence

logger = logging.getLogger(__name__)

# API 调用超时（秒）：Embedding 是入库/检索关键路径，但不能无限等
EMBEDDING_TIMEOUT_S = 10.0
# 单次请求最大文本条数（批量入库时分批，避免超大请求体）
EMBEDDING_BATCH_SIZE = 32

# 本地兜底分词：英文/数字词 + 中文连续串（单字 + 相邻二元组）
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_.%]*")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


@dataclass(frozen=True)
class EmbeddingResult:
    """embed() 的返回：向量列表 + 是否降级 + 来源（api / local_fallback）。"""

    vectors: list[list[float]]
    degraded: bool
    source: str


def _local_tokens(text: str) -> list[str]:
    """本地兜底向量用的词袋：英文/数字词 + 中文二元组（与 BM25 分词同口径，无需 jieba、确定性可复现）。"""
    lowered = text.lower()
    tokens = _ASCII_TOKEN_RE.findall(lowered)
    for run in _CJK_RUN_RE.findall(lowered):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))  # 相邻二元组
    return tokens


def local_hash_embedding(text: str, dim: int) -> list[float]:
    """确定性本地哈希向量（降级兜底，红线 10）：token → hashing trick 到 dim 维 + L2 归一化。

    为什么可用：同一 token 始终落到同一维（用 blake2b 而非内置 hash，跨进程稳定），
    因此相同/相近文本的余弦相似度仍有意义——足以支撑 Demo 的向量召回与 RRF 融合。
    """
    vector = [0.0] * dim
    tokens = _local_tokens(text)
    if not tokens:
        return vector
    for token in tokens:
        digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
        index = int.from_bytes(digest[:4], "big") % dim
        # 用 1 bit 做符号哈希（减少哈希冲突带来的同向堆积）
        sign = 1.0 if digest[4] & 1 else -1.0
        vector[index] += sign
    norm = math.sqrt(sum(value * value for value in vector)) or 1.0
    return [value / norm for value in vector]


class EmbeddingClient:
    """Embedding API + 本地兜底的统一入口（`embed(texts)` 不抛网络异常，失败即降级）。"""

    def __init__(
        self,
        *,
        api_url: str = "",
        api_key: str = "",
        model: str = "bge-m3",
        dim: int = 1024,
        timeout_s: float = EMBEDDING_TIMEOUT_S,
    ) -> None:
        self.api_url = (api_url or "").strip()
        # 密钥只在实例里使用（不发日志 / 不进 repr）；红线 1
        self._api_key = (api_key or "").strip()
        self.model = model
        self.dim = int(dim)
        self.timeout_s = float(timeout_s)

    @classmethod
    def from_settings(cls, settings: Any) -> "EmbeddingClient":
        """从 `app.config.Settings` 构造（embedding_api_key 为 SecretStr，需显式取明文）。"""
        api_key = getattr(settings, "embedding_api_key", "")
        if hasattr(api_key, "get_secret_value"):
            api_key = api_key.get_secret_value()
        return cls(
            api_url=settings.embedding_api_url,
            api_key=api_key,
            model=settings.embedding_model_name,
            dim=settings.embedding_dim,
        )

    @property
    def use_api(self) -> bool:
        """是否具备云端调用条件：URL 与 Key 都已配置且不是占位符（红线 1：占位符不当真实值）。"""
        from app.config import is_placeholder

        return not is_placeholder(self.api_url) and not is_placeholder(self._api_key)

    def embed(self, texts: Sequence[str]) -> EmbeddingResult:
        """批量向量化：优先 API；失败/未配置 → 本地哈希向量（`degraded=True`, source=local_fallback）。"""
        items = list(texts)
        if not items:
            return EmbeddingResult(vectors=[], degraded=False, source="none")
        if self.use_api:
            try:
                vectors = self._embed_via_api(items)
                return EmbeddingResult(vectors=vectors, degraded=False, source="api")
            except Exception as exc:  # noqa: BLE001 - 网络/解析/维度任何失败都按降级处理（红线 10）
                # 只记录异常类型与原因（不含 URL 凭据 / Key）
                logger.warning("Embedding API 调用失败，降级为本地哈希向量：%s: %s", type(exc).__name__, exc)
        vectors = [local_hash_embedding(text, self.dim) for text in items]
        return EmbeddingResult(vectors=vectors, degraded=True, source="local_fallback")

    def _embed_via_api(self, texts: Sequence[str]) -> list[list[float]]:
        """调用云端 Embedding API（分批）；解析 BGE-M3 兼容响应并校验维度。"""
        import httpx

        vectors: list[list[float]] = []
        headers = {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}
        with httpx.Client(timeout=self.timeout_s) as client:
            for start in range(0, len(texts), EMBEDDING_BATCH_SIZE):
                batch = list(texts[start : start + EMBEDDING_BATCH_SIZE])
                response = client.post(self.api_url, json={"model": self.model, "input": batch}, headers=headers)
                response.raise_for_status()
                parsed = self._parse_api_embeddings(response.json())
                if len(parsed) != len(batch):
                    raise ValueError(f"Embedding API 返回条数不符：期望 {len(batch)}，实际 {len(parsed)}")
                for vector in parsed:
                    if len(vector) != self.dim:
                        raise ValueError(f"Embedding 维度不符：期望 {self.dim}，实际 {len(vector)}")
                    vectors.append([float(v) for v in vector])
        return vectors

    @staticmethod
    def _parse_api_embeddings(payload: Any) -> list[list[float]]:
        """兼容常见响应结构：`{data:[{embedding:[...]}]}` / `{embeddings:[[...]]}` / `{data:[[...]]}`。"""
        if isinstance(payload, dict):
            if isinstance(payload.get("embeddings"), list):
                return [list(item) for item in payload["embeddings"]]
            data = payload.get("data")
            if isinstance(data, list):
                result: list[list[float]] = []
                for item in data:
                    if isinstance(item, dict) and isinstance(item.get("embedding"), list):
                        result.append(list(item["embedding"]))
                    elif isinstance(item, list):
                        result.append(list(item))
                    else:
                        raise ValueError("无法解析 Embedding API 响应中的 data 项")
                return result
        raise ValueError("无法解析 Embedding API 响应结构")


def default_embedding_client() -> EmbeddingClient:
    """按 `.env` / 环境变量构造；无 `.env`（缺必填）时退回默认配置（走本地哈希兜底，degraded 标注）。"""
    from app.config import Settings, SettingsError, get_settings

    try:
        settings = get_settings()
    except SettingsError:
        settings = Settings()
    return EmbeddingClient.from_settings(settings)
