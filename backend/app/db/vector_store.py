"""向量库访问层（契约：design/docs/contracts.md §5.2、S1-rag.md §1.3；红线 10 降级可用）。

职责：
- Qdrant local / remote 切换（`QDRANT_MODE`：local=本地目录，remote=HTTP + API Key），客户端 `timeout=5s`；
- 两个集合的创建与 payload / 索引定义：
  * `financial_docs`：payload = {doc_id, chunk_id, stock_code, report_period, section, page,
    source_file, version, content_hash, active, text(≤1000 字)}；索引 stock_code / report_period / active；
  * `user_memory`：payload = {user_id, kind(profile|fact|summary), text, thread_id, created_at}；
    索引 user_id / kind（检索必带 user_id filter —— 红线 9）；
- 集合创建时开启标量量化 int8（S1-rag.md §1.3；与 deploy/qdrant/production.yaml 一致）；
- 不可达 / 操作失败统一抛 `VectorStoreUnavailable`（**降级信号**）→ 调用方切本地 BM25 + SQLite 并标注 degraded。

约定：**先 filter（stock_code / report_period / active）再 ANN**（contracts.md §5.2）；本层不做 embedding，向量由调用方传入。
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from qdrant_client import QdrantClient, models

logger = logging.getLogger(__name__)

# 集合名（contracts.md §5.2；逐字对齐，勿改名）
FINANCIAL_DOCS = "financial_docs"
USER_MEMORY = "user_memory"
# 可选集合（S8 Tool Search 扩展用；S1 不创建，仅在文档中保留常量避免名字漂移）
TOOL_REGISTRY = "tool_registry"

# payload.text 截断长度：contracts.md §5.2 “text(≤先截断 1000 字)”——证据句/引用不依赖全文，控制存储与带宽
PAYLOAD_TEXT_LIMIT = 1000


class VectorStoreUnavailable(RuntimeError):
    """Qdrant 不可达 / 操作失败 → 降级信号（调用方切本地 BM25 + SQLite，红线 10）。"""


@dataclass(frozen=True)
class FinancialChunkPoint:
    """`financial_docs` 的一条待写入 chunk（payload 字段与 contracts.md §5.2 逐字对齐）。"""

    doc_id: str
    chunk_id: str
    stock_code: str
    report_period: str
    section: str | None
    page: int | None
    source_file: str
    version: int
    content_hash: str
    text: str
    active: bool = True
    source_url: str = ""                 # 公告链接（citation 的 source_url 来源；S1-rag.md §4.4 步骤 5）
    suspicious: bool = False             # 入库扫描命中注入特征（红线 12）
    owner_user_id: str | None = None     # 为空=公共文档；非空=私有（红线 9 归属过滤）

    @property
    def point_id(self) -> str:
        """Qdrant point id：由 chunk_id 派生的确定性 UUID（同一 chunk 重复 upsert 幂等覆盖）。"""
        # uuid5(NAMESPACE_URL, chunk_id)：稳定、无碰撞风险、满足 Qdrant 的 UUID/整数 id 要求
        return str(uuid.uuid5(uuid.NAMESPACE_URL, self.chunk_id))

    def payload(self) -> dict[str, Any]:
        """payload 字典：字段名与 contracts.md §5.2 一致；text 截断到 1000 字。

        公共文档的 `owner_user_id` 必须**显式写 null**（不能省略键、也不能写空串）：
        实测 local Qdrant 的 `IsNullCondition` 只匹配“值为 null”，缺键不命中；写空串又会被当成有值。
        检索侧用 `IsNullCondition` + 等值条件实现「公共文档或本人上传」（红线 9）。
        """
        return {
            "doc_id": self.doc_id,
            "chunk_id": self.chunk_id,
            "stock_code": self.stock_code,
            "report_period": self.report_period,
            "section": self.section,
            "page": self.page,
            "source_file": self.source_file,
            "source_url": self.source_url,
            "version": self.version,
            "content_hash": self.content_hash,
            "active": bool(self.active),
            "suspicious": bool(self.suspicious),      # 红线 12：命中注入特征的 chunk 必须可被消费方看到
            "owner_user_id": self.owner_user_id,      # None = 公共文档（IsNullCondition 命中）
            "text": self.text[:PAYLOAD_TEXT_LIMIT],   # contracts.md §5.2：text ≤ 1000 字
        }


@dataclass(frozen=True)
class VectorHit:
    """向量检索命中：分数 + payload 的常用字段（retriever 组装候选 / citation 用）。"""

    chunk_id: str
    doc_id: str
    text: str
    score: float
    payload: dict[str, Any]

    @property
    def stock_code(self) -> str | None:
        return self.payload.get("stock_code")

    @property
    def report_period(self) -> str | None:
        return self.payload.get("report_period")

    @property
    def section(self) -> str | None:
        return self.payload.get("section")

    @property
    def page(self) -> int | None:
        return self.payload.get("page")

    @property
    def source_file(self) -> str | None:
        return self.payload.get("source_file")

    @property
    def source_url(self) -> str | None:
        """公告链接（payload 里为空串表示没有；citation 需要原样带出）。"""
        return self.payload.get("source_url") or None

    @property
    def suspicious(self) -> bool:
        """是否命中注入特征（红线 12）。"""
        return bool(self.payload.get("suspicious"))


class VectorStore:
    """Qdrant 客户端封装（local / remote 统一接口；所有失败统一转成 `VectorStoreUnavailable`）。"""

    def __init__(
        self,
        *,
        mode: str = "local",
        path: Path | str | None = None,
        url: str = "",
        api_key: str = "",
        timeout_s: int | float = 5,
        dim: int = 1024,
    ) -> None:
        """构造参数与 contracts.md §八 对应（QDRANT_MODE / QDRANT_PATH / QDRANT_URL / QDRANT_API_KEY / QDRANT_TIMEOUT_S / EMBEDDING_DIM）。

        - `mode="local"`：`path` 为本地存储目录（缺省 `backend/data/qdrant`）；
        - `mode="remote"`：`url` + `api_key` 必填（缺失直接抛 `VectorStoreUnavailable`——不静默连空地址）。
        """
        if mode not in ("local", "remote"):
            raise ValueError(f"非法 QDRANT_MODE：{mode!r}（只允许 local / remote）")
        if dim < 1:
            raise ValueError("向量维度 dim 必须 ≥ 1")
        self.mode = mode
        self.path = Path(path) if path is not None else (Path(__file__).resolve().parents[2] / "data" / "qdrant")
        self.url = url
        # api_key 只保存在实例属性，不写日志（红线 1）
        self._api_key = api_key
        self.timeout_s = float(timeout_s)
        self.dim = int(dim)
        self._client: QdrantClient | None = None

    @classmethod
    def from_settings(cls, settings: Any) -> "VectorStore":
        """从 `app.config.Settings` 构造（api_key 兼容 SecretStr / 普通 str）。"""
        api_key = getattr(settings, "qdrant_api_key", "")
        # SecretStr：只有显式 get_secret_value() 才取明文，且只交给 QdrantClient（不落日志）
        if hasattr(api_key, "get_secret_value"):
            api_key = api_key.get_secret_value()
        return cls(
            mode=settings.qdrant_mode,
            path=settings.qdrant_dir,
            url=settings.qdrant_url,
            api_key=api_key,
            timeout_s=settings.qdrant_timeout_s,
            dim=settings.embedding_dim,
        )

    # ------------------------------------------------------------------
    # 连接管理
    # ------------------------------------------------------------------
    def _connect(self) -> QdrantClient:
        """懒加载连接并验证可用性；任何异常 → `VectorStoreUnavailable`（降级信号）。"""
        if self._client is not None:
            return self._client
        try:
            if self.mode == "local":
                # local 模式：本地目录（Demo 默认，S1-rag.md §1.3）；目录不存在时先创建
                self.path.mkdir(parents=True, exist_ok=True)
                client = QdrantClient(path=str(self.path), timeout=self.timeout_s)
            else:
                if not self.url:
                    # remote 模式缺 URL：直接给降级信号，不尝试连一个空地址
                    raise VectorStoreUnavailable("QDRANT_MODE=remote 但未配置 QDRANT_URL")
                client = QdrantClient(
                    url=self.url,
                    api_key=self._api_key or None,  # 空串视为无鉴权（本地反代场景）
                    timeout=self.timeout_s,         # S1-rag.md §1.3：远程超时 5s
                )
            # 触发一次真实请求验证连通性（remote 不可达在这里就失败 → 快速降级）
            client.get_collections()
        except VectorStoreUnavailable:
            raise
        except Exception as exc:  # qdrant-client 的网络/锁/存储异常统一转降级信号
            raise VectorStoreUnavailable(f"Qdrant 不可达（mode={self.mode}）：{type(exc).__name__}: {exc}") from exc
        self._client = client
        return client

    def close(self) -> None:
        """关闭连接（local 模式会释放目录锁；测试/脚本用完必须调用或走 with）。"""
        if self._client is not None:
            try:
                self._client.close()
            finally:
                self._client = None

    def __enter__(self) -> "VectorStore":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def health(self) -> bool:
        """健康检查：可达返回 True（`GET /healthz` 的 qdrant 字段用）；不可达 False。"""
        try:
            self._connect()
            return True
        except VectorStoreUnavailable:
            return False

    # ------------------------------------------------------------------
    # 集合与索引（contracts.md §5.2）
    # ------------------------------------------------------------------
    def list_collections(self) -> list[str]:
        """当前 Qdrant 实例里的集合名列表（健康检查 / 测试断言用）；不可达抛 `VectorStoreUnavailable`。"""
        client = self._connect()
        try:
            return [item.name for item in client.get_collections().collections]
        except Exception as exc:
            raise VectorStoreUnavailable(f"读取集合列表失败：{type(exc).__name__}: {exc}") from exc

    def ensure_collections(self) -> None:
        """确保 `financial_docs` / `user_memory` 两个集合及 payload 索引存在（幂等：已存在则跳过）。"""
        client = self._connect()
        try:
            existing = {item.name for item in client.get_collections().collections}
            if FINANCIAL_DOCS not in existing:
                client.create_collection(
                    collection_name=FINANCIAL_DOCS,
                    vectors_config=models.VectorParams(size=self.dim, distance=models.Distance.COSINE),
                    quantization_config=self._scalar_quantization(),  # S1-rag.md §1.3：int8 标量量化
                )
            if USER_MEMORY not in existing:
                client.create_collection(
                    collection_name=USER_MEMORY,
                    vectors_config=models.VectorParams(size=self.dim, distance=models.Distance.COSINE),
                    quantization_config=self._scalar_quantization(),
                )
            # payload 索引（用于 filter 加速；contracts.md §5.2）
            self._create_index(client, FINANCIAL_DOCS, "stock_code", models.PayloadSchemaType.KEYWORD)
            self._create_index(client, FINANCIAL_DOCS, "report_period", models.PayloadSchemaType.KEYWORD)
            # active 是布尔字段：用 BOOL 索引（contracts.md §5.2 写“active 的 keyword 索引”，意图是 filter 加速；
            # keyword 索引只对字符串生效，布尔字段要用 BOOL 索引才能真正加速）
            self._create_index(client, FINANCIAL_DOCS, "active", models.PayloadSchemaType.BOOL)
            self._create_index(client, FINANCIAL_DOCS, "doc_id", models.PayloadSchemaType.KEYWORD)
            # 归属过滤（红线 9）与证据标记（红线 12）的 filter 字段（contracts.md §5.2）
            self._create_index(client, FINANCIAL_DOCS, "owner_user_id", models.PayloadSchemaType.KEYWORD)
            self._create_index(client, FINANCIAL_DOCS, "suspicious", models.PayloadSchemaType.BOOL)
            # user_memory：检索必带 user_id filter（红线 9）
            self._create_index(client, USER_MEMORY, "user_id", models.PayloadSchemaType.KEYWORD)
            self._create_index(client, USER_MEMORY, "kind", models.PayloadSchemaType.KEYWORD)
        except VectorStoreUnavailable:
            raise
        except Exception as exc:
            raise VectorStoreUnavailable(f"创建 Qdrant 集合失败：{type(exc).__name__}: {exc}") from exc

    @staticmethod
    def _scalar_quantization() -> models.ScalarQuantization:
        """int8 标量量化配置（S1-rag.md §1.3 / contracts.md §5.2：集合创建时 scalar_quantization）。"""
        return models.ScalarQuantization(
            scalar=models.ScalarQuantizationConfig(
                type=models.ScalarType.INT8,
                quantile=0.99,
                always_ram=True,  # 量化向量常驻内存，保证检索延迟
            )
        )

    @staticmethod
    def _create_index(client: QdrantClient, collection: str, field: str, schema: models.PayloadSchemaType) -> None:
        """幂等创建 payload 索引（已存在时 Qdrant 不报错；local 模式同样支持）。"""
        # 索引是性能优化：创建失败只记 warning（filter 仍可用，只是不加速），不应阻断入库/检索
        try:
            client.create_payload_index(collection_name=collection, field_name=field, field_schema=schema)
        except Exception as exc:  # noqa: BLE001
            logger.warning("创建 payload 索引失败（忽略，不影响正确性）：%s.%s: %s", collection, field, exc)

    # ------------------------------------------------------------------
    # financial_docs：写入 / 版本失效 / 检索
    # ------------------------------------------------------------------
    def upsert_financial_chunks(
        self,
        items: Sequence[tuple[FinancialChunkPoint, Sequence[float]]],
    ) -> int:
        """写入/覆盖 chunk 向量（同一 chunk_id 幂等覆盖）；返回写入条数。

        入参 `items` 为 `(chunk 元数据, 向量)` 对；向量维度必须等于集合维度（不一致 → 降级信号）。
        """
        if not items:
            return 0
        self.ensure_collections()
        client = self._connect()
        points: list[models.PointStruct] = []
        for chunk, vector in items:
            vector_list = [float(v) for v in vector]
            if len(vector_list) != self.dim:
                raise VectorStoreUnavailable(
                    f"向量维度不匹配：期望 {self.dim}，实际 {len(vector_list)}（chunk_id={chunk.chunk_id}）"
                )
            points.append(
                models.PointStruct(id=chunk.point_id, vector=vector_list, payload=chunk.payload())
            )
        try:
            client.upsert(collection_name=FINANCIAL_DOCS, points=points, wait=True)
        except Exception as exc:
            raise VectorStoreUnavailable(f"写入 Qdrant 失败：{type(exc).__name__}: {exc}") from exc
        return len(points)

    def mark_doc_version_inactive(self, doc_id: str, keep_version: int) -> None:
        """把同一 doc_id 的旧版本（version < keep_version）payload 标记 `active=false`（S1-rag.md §4.4 离线步骤 5）。"""
        self.ensure_collections()
        client = self._connect()
        selector = models.Filter(
            must=[
                models.FieldCondition(key="doc_id", match=models.MatchValue(value=doc_id)),
                # Range(lt=keep_version)：只失效更老的版本，保留新版本
                models.FieldCondition(key="version", range=models.Range(lt=keep_version)),
            ]
        )
        try:
            client.set_payload(collection_name=FINANCIAL_DOCS, payload={"active": False}, points=selector)
        except Exception as exc:
            raise VectorStoreUnavailable(f"失效旧版本文档失败：{type(exc).__name__}: {exc}") from exc

    def delete_doc_ids(self, doc_ids: Sequence[str]) -> None:
        """按 `doc_id` 删除 `financial_docs` 里的全部 chunk 点（清旧 seed 语料用，S1-rag.md §3.3）。

        与 `mark_doc_version_inactive` 的区别：这里是**真删**（旧 seed 样例语料不该留在向量库里），
        只用于一次性清理；正常的“更正公告”仍走版本失效（旧版本 active=false，可审计）。
        """
        targets = [str(doc_id) for doc_id in doc_ids if doc_id]
        if not targets:
            return
        self.ensure_collections()
        client = self._connect()
        try:
            for doc_id in targets:
                selector = models.FilterSelector(
                    filter=models.Filter(
                        must=[models.FieldCondition(key="doc_id", match=models.MatchValue(value=doc_id))]
                    )
                )
                client.delete(collection_name=FINANCIAL_DOCS, points_selector=selector)
        except Exception as exc:  # noqa: BLE001 - 统一降级信号
            raise VectorStoreUnavailable(f"按 doc_id 删除失败：{type(exc).__name__}: {exc}") from exc

    def search_financial_docs(
        self,
        vector: Sequence[float],
        *,
        top_k: int = 20,
        score_threshold: float | None = 0.2,
        stock_code: str | None = None,
        report_period: str | None = None,
        active: bool | None = True,
        doc_id: str | None = None,
        owner_user_id: str | None = None,
    ) -> list[VectorHit]:
        """向量检索 financial_docs（S1-rag.md §4.4 在线步骤 3：top_k=20、score_threshold≈0.2）。

        **先 filter 再 ANN**（contracts.md §5.2）：`active` 默认必带（只检索当前有效版本）；`stock_code` / `report_period`
        有值才加（DI-001 口径：槽位有值必带，缺省不强行过滤）；`doc_id` 供单文档调试/评测使用；
        `owner_user_id`：红线 9 / S1-rag.md §4.4 在线步骤 2——**必须限定「公共文档或当前用户上传的文档」**
        （公共文档不写该键 → `IsNullCondition` 命中；当前用户自己上传的 → 等值命中）。
        不可达或失败 → 抛 `VectorStoreUnavailable`（调用方降级到本地 BM25）。
        """
        self.ensure_collections()
        client = self._connect()
        must: list[models.FieldCondition] = []
        if active is not None:
            must.append(models.FieldCondition(key="active", match=models.MatchValue(value=bool(active))))
        if stock_code:
            must.append(models.FieldCondition(key="stock_code", match=models.MatchValue(value=stock_code)))
        if report_period:
            must.append(models.FieldCondition(key="report_period", match=models.MatchValue(value=report_period)))
        if doc_id:
            must.append(models.FieldCondition(key="doc_id", match=models.MatchValue(value=doc_id)))
        # 归属过滤：should = 公共文档（无 owner_user_id 键）或 当前用户上传（红线 9）
        should: list[Any] = [models.IsNullCondition(is_null=models.PayloadField(key="owner_user_id"))]
        if owner_user_id:
            should.append(
                models.FieldCondition(key="owner_user_id", match=models.MatchValue(value=owner_user_id))
            )
        query_filter = models.Filter(must=must, should=should)
        try:
            # qdrant-client >=1.16 用 query_points（旧的 search 接口已移除）
            response = client.query_points(
                collection_name=FINANCIAL_DOCS,
                query=[float(v) for v in vector],
                query_filter=query_filter,
                limit=top_k,
                score_threshold=score_threshold,
            )
        except Exception as exc:
            raise VectorStoreUnavailable(f"Qdrant 检索失败：{type(exc).__name__}: {exc}") from exc
        hits: list[VectorHit] = []
        for point in response.points:
            payload = dict(point.payload or {})
            hits.append(
                VectorHit(
                    chunk_id=str(payload.get("chunk_id", "")),
                    doc_id=str(payload.get("doc_id", "")),
                    text=str(payload.get("text", "")),
                    score=float(point.score),
                    payload=payload,
                )
            )
        return hits


def default_vector_store() -> VectorStore:
    """按 `.env` / 环境变量构造 VectorStore；无 `.env`（必填项缺失）时退回 local 默认配置。

    为什么容错：S1 的 `scripts/ingest_docs.py` / 本地单测在未配置密钥时也要能跑通 local 模式（红线 10 降级可用）。
    """
    from app.config import Settings, SettingsError, get_settings

    try:
        settings = get_settings()
    except SettingsError:
        # 没有任何真实密钥：仅用于 local 模式（embedding 走本地兜底并标注 degraded）
        settings = Settings()
    return VectorStore.from_settings(settings)
