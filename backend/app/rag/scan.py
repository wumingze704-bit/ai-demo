"""入库安全扫描（T1-12；S1-rag.md §3.5；红线 12「证据即数据」）。

对**每个 chunk**（以及同步进来的新闻）做注入特征扫描：
- 词表复用 `core.guardrails` 的 `DEFAULT_INJECTION_PATTERNS`（提示注入 / 指令覆盖 / 越权 SQL）
  与 `DEFAULT_COMPLIANCE_BLACKLIST`（承诺收益 / 荐股 / 内幕等投资指令类词）；
- 命中 → `suspicious=1`：**检索时不删除**，而是带着标记进入 `Citation` 交给 S6 决定怎么用
  （真实财报几乎不会命中，这一层主要防用户上传和新闻——新闻同样是外部不可信文本）。
"""

from __future__ import annotations

import re

from app.core.guardrails import DEFAULT_COMPLIANCE_BLACKLIST, DEFAULT_INJECTION_PATTERNS


def _compile(patterns: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    """把词表编译成忽略大小写的正则（词表本身是正则片段，沿用 guardrails 的写法）。"""
    compiled: list[re.Pattern[str]] = []
    for pattern in patterns:
        try:
            compiled.append(re.compile(pattern, re.IGNORECASE))
        except re.error:
            # 词表里有非法正则片段：退化成字面量匹配，保证扫描不因一个坏词失效
            compiled.append(re.compile(re.escape(pattern), re.IGNORECASE))
    return tuple(compiled)


_SCAN_PATTERNS: tuple[re.Pattern[str], ...] = _compile(
    tuple(DEFAULT_INJECTION_PATTERNS) + tuple(DEFAULT_COMPLIANCE_BLACKLIST)
)


def scan_text(text: str) -> bool:
    """文本是否命中注入 / 投资指令特征（True = 标 `suspicious`）。

    为什么用“命中任意一条就标记”而不是计数阈值：证据一旦带指令就该被下游看见（红线 12）；
    误报的代价只是引用上多一个标记，漏报的代价是提示注入。
    """
    if not text:
        return False
    return any(pattern.search(text) for pattern in _SCAN_PATTERNS)


def scan_many(texts: list[str] | tuple[str, ...]) -> list[bool]:
    """批量扫描（与 `scan_text` 同口径；入库时按 chunk / 新闻逐条调用）。"""
    return [scan_text(text) for text in texts]
