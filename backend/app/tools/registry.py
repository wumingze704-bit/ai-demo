"""工具注册表与工具层公共类型（契约：design/docs/S2-infra.md §4.5、contracts.md 红线 5 / 11）。

- `ToolSpec`：声明式工具定义（name / description / JSON Schema `parameters` / allowed_intents /
  timeout_s=10s / max_calls_per_turn / idempotent / cache_ttl / read_only）；
- `ToolRegistry`：注册 / 查询 / 静态 Schema 列表（按 name 排序，保证 Prompt Cache 前缀稳定 —— 红线 11）；
- `ALLOWED_TOOLS[intent]`：意图 → 工具白名单（红线 5；工具裁剪在**执行层**做，不改写系统提示词/工具列表）；
- 公共返回体 `ToolPayload`（handler 返回的数据 + source/confidence/degraded）与工具层异常。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Sequence

from pydantic import BaseModel

# ---- 5 个内置工具名（S2-infra.md §4.5；S3 节点 / 评测按这些名字引用） ----
TOOL_QUERY_FINANCIAL_DB = "query_financial_db"
TOOL_SEARCH_FINANCIAL_DOCS = "search_financial_docs"
TOOL_FETCH_MARKET_SENTIMENT = "fetch_market_sentiment"
TOOL_CALCULATE_METRIC = "calculate_metric"
TOOL_ASK_CLARIFY = "ask_clarify"
BUILTIN_TOOL_NAMES: tuple[str, ...] = (
    TOOL_QUERY_FINANCIAL_DB,
    TOOL_SEARCH_FINANCIAL_DOCS,
    TOOL_FETCH_MARKET_SENTIMENT,
    TOOL_CALCULATE_METRIC,
    TOOL_ASK_CLARIFY,
)

# ---- 意图枚举（S4-intent-memory-context.md：8 个固定意图 + unknown 兜底） ----
INTENTS: tuple[str, ...] = (
    "metric_lookup",
    "fundamental_analysis",
    "sentiment_analysis",
    "comprehensive_analysis",
    "compare",
    "advice_request",
    "chitchat",
    "out_of_scope",
    "unknown",
)

# 红线 5 / S2-infra.md §4.5：`allowed_tools[intent]` 白名单（执行层校验；越权调用记录 tool_denied）
# 说明：
# - chitchat / out_of_scope 直接话术回复，不允许调用任何工具（S7-eval.md §10.1 g06/g07 断言“不调用工具”）；
# - unknown 只允许 ask_clarify（S4-intent-memory-context.md §4.1：置信度不足先澄清）；
# - metric_lookup / compare 只需 SQLite 精确查询 + calculate_metric（红线 4 不让模型算数）；
# - advice_request 只允许查询类工具（本 Demo 无任何交易/写工具；S4-intent-memory-context.md §4.1 只给客观数据 + 风险提示）；
# - comprehensive_analysis 允许全部 5 个工具（财报 + 舆情 + 计算 + 澄清）。
ALLOWED_TOOLS: dict[str, tuple[str, ...]] = {
    "metric_lookup": (TOOL_QUERY_FINANCIAL_DB, TOOL_CALCULATE_METRIC, TOOL_ASK_CLARIFY),
    "fundamental_analysis": (
        TOOL_QUERY_FINANCIAL_DB,
        TOOL_SEARCH_FINANCIAL_DOCS,
        TOOL_CALCULATE_METRIC,
        TOOL_ASK_CLARIFY,
    ),
    "sentiment_analysis": (TOOL_FETCH_MARKET_SENTIMENT, TOOL_ASK_CLARIFY),
    "comprehensive_analysis": BUILTIN_TOOL_NAMES,
    "compare": (TOOL_QUERY_FINANCIAL_DB, TOOL_CALCULATE_METRIC, TOOL_ASK_CLARIFY),
    "advice_request": (
        TOOL_QUERY_FINANCIAL_DB,
        TOOL_SEARCH_FINANCIAL_DOCS,
        TOOL_FETCH_MARKET_SENTIMENT,
        TOOL_CALCULATE_METRIC,
        TOOL_ASK_CLARIFY,
    ),
    "chitchat": (),
    "out_of_scope": (),
    "unknown": (TOOL_ASK_CLARIFY,),
}

# S2-infra.md §4.5 / 红线 5：默认单工具超时 10s；单轮全局最多 5 次调用
TOOL_TIMEOUT_S = 10.0
MAX_TOOL_CALLS_PER_TURN = 5


class ToolError(RuntimeError):
    """工具层错误基类（携带面向调用方的可读原因，不含密钥）。"""


class ToolExecutionError(ToolError):
    """工具业务执行失败（如除零、缺少数据）——记录 tool_calls status=error，不重试。"""


class ToolUnavailableError(ToolError):
    """依赖不可用（SQLite / 文件 / 检索异常）——由调用方降级（红线 10）。"""


@dataclass
class ToolPayload:
    """工具 handler 的返回体：数据 + 来源标签 + 置信度 + 是否降级（由 Executor 封装成统一 envelope）。"""

    data: Any
    source: str = ""
    confidence: float = 0.9
    degraded: bool = False


def json_schema_for(model: type[BaseModel]) -> dict[str, Any]:
    """由 Pydantic 参数模型生成 JSON Schema（含 type / enum / pattern / required）。

    `additionalProperties: false`（参数模型统一 `extra="forbid"`）：模型多传字段会被判 schema 错误，
    走“回给模型重生成 ≤1 次”的重试链（S2-infra.md §4.5 步骤 2）。
    """
    schema = model.model_json_schema()
    schema.setdefault("type", "object")
    schema.setdefault("additionalProperties", False)
    return schema


@dataclass(frozen=True)
class ToolSpec:
    """单个工具的声明式定义（S2-infra.md §4.5 表格字段逐项对齐）。"""

    name: str
    description: str               # 语义化描述（含适用场景，供 LLM 选工具；禁止模糊描述）
    parameters: dict[str, Any]     # JSON Schema（类型、enum、正则、required）
    allowed_intents: tuple[str, ...] = ()
    timeout_s: float = TOOL_TIMEOUT_S
    max_calls_per_turn: int = MAX_TOOL_CALLS_PER_TURN
    idempotent: bool = True        # 读工具幂等；写工具本 Demo 不提供（S2-infra.md §4.5）
    cache_ttl: int = 0             # 秒；0 = 不缓存（S2-infra.md §4.5 步骤 5：sentiment 60s / query_financial_db 10min）
    read_only: bool = True         # 是否只读（本 Demo 全部只读）
    source: str = ""               # 结果来源标签（SQLite / RAG / Mock / 计算工具 / 规则 ...）

    def to_llm_schema(self) -> dict[str, Any]:
        """返回给模型的静态工具 Schema（`{name, description, parameters}`；顺序由 Registry 统一排序）。"""
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }


@dataclass(frozen=True)
class RegisteredTool:
    """注册表条目：声明 + 参数模型 + handler（handler(args, ctx) -> ToolPayload | dict，可同步可异步）。"""

    spec: ToolSpec
    handler: Callable[..., Any]
    args_model: type[BaseModel] | None = None


class ToolRegistry:
    """工具注册表：声明式元数据 + 执行白名单 + 稳定排序的 Schema 列表（红线 5 / 11）。"""

    def __init__(self, allowed_tools: dict[str, Sequence[str]] | None = None) -> None:
        self._tools: dict[str, RegisteredTool] = {}
        # 白名单可注入（测试越权 / 自定义意图）；缺省用 04-intent-routing 的 ALLOWED_TOOLS
        self.allowed_tools: dict[str, tuple[str, ...]] = {
            intent: tuple(tools) for intent, tools in (allowed_tools or ALLOWED_TOOLS).items()
        }

    def register(
        self,
        spec: ToolSpec,
        handler: Callable[..., Any],
        *,
        args_model: type[BaseModel] | None = None,
    ) -> RegisteredTool:
        """注册工具（重复注册同名工具直接报错，避免静默覆盖）。"""
        if spec.name in self._tools:
            raise ValueError(f"工具重复注册：{spec.name}")
        registered = RegisteredTool(spec=spec, handler=handler, args_model=args_model)
        self._tools[spec.name] = registered
        return registered

    def get(self, name: str) -> RegisteredTool | None:
        """按名取工具条目；不存在返回 None（Executor 据此记 tool_denied）。"""
        return self._tools.get(name)

    def require(self, name: str) -> RegisteredTool:
        """按名取工具条目；不存在抛 `KeyError`（用于已知存在的内部调用）。"""
        registered = self._tools.get(name)
        if registered is None:
            raise KeyError(f"未注册的工具：{name}")
        return registered

    def names(self) -> list[str]:
        """已注册工具名（按字母排序 —— 静态前缀顺序稳定，红线 11）。"""
        return sorted(self._tools)

    def specs(self) -> list[ToolSpec]:
        """全部 ToolSpec（按 name 排序，供评测 / 文档 / 审计）。"""
        return [self._tools[name].spec for name in self.names()]

    def llm_schemas(self) -> list[dict[str, Any]]:
        """给模型的静态工具 Schema 列表（按 name 排序、不随意图变化 —— 不改写前缀，红线 11）。"""
        return [self._tools[name].spec.to_llm_schema() for name in self.names()]

    def allowed_tools_for(self, intent: str) -> tuple[str, ...]:
        """某意图允许调用的工具名（未定义意图 → 空元组，默认拒绝）。"""
        return tuple(self.allowed_tools.get(intent, ()))

    def is_allowed(self, tool_name: str, intent: str) -> bool:
        """红线 5 白名单判定：工具必须存在且在该意图的 allowed_tools 内。"""
        if tool_name not in self._tools:
            return False
        return tool_name in self.allowed_tools_for(intent)

