"""流式输出安全护栏（契约：design/docs/S2-infra.md §4.7、contracts.md §7.2、contracts.md 红线 7）。

管线（每一条都对应红线 7，不得简化）：
1. **缓冲攒批**：不逐 token 直发；按标点 / 语义边界攒 `10–20` 字再推（`BUFFER_CHARS=12` 可配）——
   首字延迟只发生在缓冲期；
2. **逐字符滑动窗口检测**：窗口大小 = `max(最长敏感词长度, 6)`；对“已生成但未确认”的尾部窗口 + 新到达片段
   逐字符匹配（不做词级跳跃）；词表来自 `guardrails` 的合规黑名单（承诺收益 / 保本 / 荐股 / 必涨等）；
3. **命中处理**：立即停止后续 token 生成（`guard_stream` 不再拉取上游并 `aclose()` 取消）→ 丢弃缓冲 →
   输出 `guardrail_blocked(retract=true)` 事件（contracts.md §7.2 契约字段：`type/reason/retract`）→ 终止；
4. **已泄漏兜底**：因为先缓冲后推送，只有通过检测的批次才会被前端看到；极端窗口边界由
   `retract=true` 让前端撤回最后一批已渲染文本并替换为安全话术（`SAFE_BLOCK_MESSAGE`）；
5. **心跳 / 硬超时**：每 15s 发 SSE 注释心跳 `: ping\\n\\n`（防代理断流）；单次请求硬超时 120s（S3 main.py 用常量）。

设计口径备注（DI-004，待用户确认）：S2-infra.md §4.7 写 `guardrail_blocked` 事件带 `partial` 字段，
而契约 contracts.md §7.2 的事件体只定义 `reason/retract`；实现以**契约 15** 为准输出 `reason/retract`，
同时在本对象属性 `partial` 中保留已生成文本供 S3 打 trace / 日志，不改动 SSE 契约。
"""

from __future__ import annotations

from typing import Any, AsyncIterator

from app.core.guardrails import guardrail_blocked_event, load_guardrails

# S2-infra.md §4.7 / contracts.md §八：缓冲攒批大小（10–20 字，默认 12）
BUFFER_CHARS = 12
BUFFER_MIN = 10
BUFFER_MAX = 20
# 滑动窗口最小宽度（S2-infra.md §4.7：窗口大小 = max(敏感词长度, 6)）
WINDOW_MIN = 6
# S2-infra.md §4.7 步骤 5：SSE 心跳 15s；单次请求硬超时 120s
SSE_HEARTBEAT_S = 15
REQUEST_HARD_TIMEOUT_S = 120
HEARTBEAT_COMMENT = ": ping\n\n"
# contracts.md §7.2 guardrail_blocked.reason 取值
BLOCK_REASON_COMPLIANCE = "compliance_blacklist"
# 命中后前端撤回已渲染内容时展示的安全话术（S2-infra.md §4.7）
SAFE_BLOCK_MESSAGE = "回答包含不合规内容，已中止生成，请重新提问。"
# 语义边界标点（中英文句末 / 分号 / 逗号顿号 / 换行）
_PUNCTUATION = set("。！？!?；;，,、\n")


def token_event(content: str) -> dict[str, Any]:
    """构造 contracts.md §7.2 的 `token` SSE 事件体（正文增量）。"""
    return {"type": "token", "content": content}


def heartbeat_comment() -> str:
    """SSE 注释心跳行（S2-infra.md §4.7 步骤 5：每 15s 发一次，防代理断流）。"""
    return HEARTBEAT_COMMENT


class StreamGuard:
    """流式安全护栏（同步状态机：`feed(chunk)` 返回要推的 SSE 事件列表，`finish()` 冲刷尾部）。

    - `feed`：追加新片段 → 逐字符滑动窗口检测 → 未命中则按批（10–20 字，优先标点边界）放出 `token` 事件；
    - 命中时：置 `blocked=True`、记录 `blocked_reason/matched_term/partial`、丢弃未发布缓冲，
      返回 `[guardrail_blocked_event(reason, retract=True)]`，后续 `feed` 直接返回空（等同取消生成）；
    - `finish`：把剩余未发布文本（已逐字符扫描过，再做一次兜底匹配）作为最后一批放出。
    """

    def __init__(
        self,
        *,
        blacklist: tuple[str, ...] | list[str] | None = None,
        buffer_chars: int = BUFFER_CHARS,
        window_min: int = WINDOW_MIN,
        reason: str = BLOCK_REASON_COMPLIANCE,
    ) -> None:
        if blacklist is None:
            blacklist = load_guardrails().compliance_blacklist
        # 过滤空串并按长度降序（长词优先匹配，利于定位 matched_term）
        self._terms: tuple[str, ...] = tuple(
            sorted({str(term).strip() for term in blacklist if str(term).strip()}, key=len, reverse=True)
        )
        self.buffer_chars = max(1, int(buffer_chars))
        self.window_min = max(1, int(window_min))
        # S2-infra.md §4.7：窗口大小 = max(最长敏感词长度, 6)
        self.window_size = max([len(term) for term in self._terms] + [self.window_min])
        self.reason = reason

        # ---- 状态 ----
        self._unreleased = ""          # 已生成但尚未推给前端的文本（含尾部安全窗口）
        self.emitted_text = ""         # 已通过检测并已推送的文本（审计 / partial 用）
        self.blocked = False           # 是否已命中敏感词
        self.blocked_reason: str | None = None
        self.matched_term: str | None = None
        self.partial = ""              # 命中时“已生成”的全部文本（S2-infra.md §4.7 partial；仅内部/trace 用）
        self.finished = False

    @classmethod
    def from_settings(cls, settings: Any, *, blacklist: tuple[str, ...] | list[str] | None = None) -> "StreamGuard":
        """从 `Settings.buffer_chars`（`BUFFER_CHARS`）构造（S3 路由 / 节点使用）。"""
        return cls(
            blacklist=blacklist,
            buffer_chars=int(getattr(settings, "buffer_chars", BUFFER_CHARS) or BUFFER_CHARS),
        )

    def _matches(self, window: str) -> str | None:
        """返回窗口内命中的第一个黑名单词（大小写不敏感）；未命中返回 None。"""
        lowered = window.lower()
        for term in self._terms:
            if term.lower() in lowered:
                return term
        return None

    def _block(self, term: str) -> dict[str, Any]:
        """进入 blocked 状态：丢弃未发布缓冲、记录 partial，返回 guardrail_blocked 事件体。"""
        self.blocked = True
        self.blocked_reason = self.reason
        self.matched_term = term
        # 已生成的全部文本（已推送 + 未发布缓冲）——仅内部保留，不放进 SSE 契约字段（DI-004）
        self.partial = self.emitted_text + self._unreleased
        self._unreleased = ""
        return guardrail_blocked_event(self.reason, retract=True)

    def _choose_release_len(self) -> int:
        """计算本次可推送的长度：≥buffer_chars、≤20（或配置值）、留足 window_size 安全尾部。

        优先在 `[buffer_chars, max_release]` 内找最后一个标点作为语义边界（S2-infra.md §4.7 步骤 1）。
        """
        # 尾部必须保留 window_size 个未确认字符，防止跨批拼出敏感词（逐字符窗口）
        available = len(self._unreleased) - self.window_size
        if available < self.buffer_chars:
            return 0
        max_release = min(available, max(self.buffer_chars, BUFFER_MAX))
        if max_release <= self.buffer_chars:
            return self.buffer_chars
        # 在候选区 [buffer_chars-1, max_release-1] 里从后往前找标点，切成更自然的语义批次
        segment = self._unreleased[self.buffer_chars - 1 : max_release]
        for offset in range(len(segment) - 1, -1, -1):
            if segment[offset] in _PUNCTUATION:
                return self.buffer_chars + offset
        return self.buffer_chars

    def feed(self, chunk: str) -> list[dict[str, Any]]:
        """喂入新生成的片段，返回本次应推送的 SSE 事件列表（`token` 批次或 `guardrail_blocked`）。

        命中敏感词后：返回 `[guardrail_blocked(retract=true)]` 且进入 blocked 状态，
        后续 `feed` 一律返回空（等同取消生成，不再放行任何 token）。
        """
        if self.blocked or self.finished or not chunk:
            return []
        old_len = len(self._unreleased)
        self._unreleased += str(chunk)
        # 逐字符滑动窗口：从“可能跨旧/新边界”的起点开始，对每个新字符的结束位置回看 window_size 窗口
        start_pos = max(0, old_len - (self.window_size - 1))
        for end in range(start_pos, len(self._unreleased)):
            window = self._unreleased[max(0, end - self.window_size + 1) : end + 1]
            matched = self._matches(window)
            if matched is not None:
                # 红线 7：命中即取消生成 → 丢弃缓冲 → 推 guardrail_blocked(retract=true)
                return [self._block(matched)]
        events: list[dict[str, Any]] = []
        while not self.blocked:
            release_len = self._choose_release_len()
            if release_len <= 0:
                break
            text = self._unreleased[:release_len]
            self._unreleased = self._unreleased[release_len:]
            self.emitted_text += text
            events.append(token_event(text))
        return events

    def finish(self, final_chunk: str | None = None) -> list[dict[str, Any]]:
        """结束生成：可选喂入最后片段，把剩余未发布文本作为最后一批放出（仍做一次兜底匹配）。"""
        if self.blocked:
            return []
        events: list[dict[str, Any]] = []
        if final_chunk:
            events.extend(self.feed(final_chunk))
            if self.blocked:
                return events
        self.finished = True
        if self._unreleased:
            text = self._unreleased
            # 兜底：剩余文本整段再检一次（正常已在 feed 的逐字符窗口里检查过）
            matched = self._matches(text)
            if matched is not None:
                events.append(self._block(matched))
                return events
            self._unreleased = ""
            self.emitted_text += text
            events.append(token_event(text))
        return events

    @property
    def pending_text(self) -> str:
        """尚未发布（被窗口 / 批次暂存）的文本。"""
        return self._unreleased


async def guard_stream(
    source: AsyncIterator[str],
    *,
    guard: StreamGuard | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """消费 LLM 文本流并输出 SSE 事件（`token` / `guardrail_blocked`）；命中即取消上游（红线 7）。

    - 上游正常结束 → 调 `guard.finish()` 冲刷尾部；
    - 命中敏感词 → 先 yield `guardrail_blocked(retract=true)`，随后 break 不再拉取上游，
      `finally` 里 `aclose()` 关闭上游 async generator（取消后续 token 生成）；
    - 任何情况下都关闭上游（释放模型连接 / 停止生成）。
    """
    active = guard if guard is not None else StreamGuard()
    completed = False
    try:
        async for chunk in source:
            if active.blocked:
                break
            for event in active.feed(chunk):
                yield event
            if active.blocked:
                # 命中后立刻停止拉取后续 chunk（取消 stream）
                break
        else:
            completed = True
        if completed and not active.blocked:
            for event in active.finish():
                yield event
    finally:
        # 取消 / 结束都必须关闭上游生成器；上游不支持 aclose（普通迭代器）则忽略
        aclose = getattr(source, "aclose", None)
        if aclose is not None:
            try:
                await aclose()
            except Exception:  # noqa: BLE001 - 关闭异常不影响已产出事件
                pass

