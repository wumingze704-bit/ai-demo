# §4.7 ｜ 流式输出与合规（SSE 状态机/敏感词）

> **原章节**：§4.7 ｜ **实现窗口**：W2 / W3 ｜ **对应代码**：`core/stream_guard.py`、`core/guardrails.py`、`main.py`
> **依赖**：15-api-sse-env.md、16-redlines.md ｜ **被依赖**：02-flow.md、10-observability.md ｜ **对应面试考点**：7
> **返回**：[文档地图](../README.md)

---

### 4.7 流式输出与合规（`core/stream_guard.py` + `main.py` SSE）

**流式状态机（对应面试“流式输出分了几个状态”）**

`state: init → thinking → streaming → (done | interrupted | blocked | error)`

- SSE 事件 `{"type":"state","state":"thinking"}` 在子 Agent 执行时推送；`streaming` 在 Chief 开始生成时；结束 `done`；命中敏感词 `blocked`；HITL 挂起 `interrupted`。

**流式安全管线（`stream_guard`，核心考点）**

1. **缓冲攒批**：不逐 token 直发；按标点/语义边界攒批 `10–20 字` 再推（首字延迟只在缓冲期）；`BUFFER_CHARS=12` 可配。
2. **滑动窗口敏感词/合规检测**：窗口大小 = max(敏感词长度, 6)；对“已生成但未确认”的尾部窗口 + 新到达片段做匹配（规则词表 `guardrail/blacklist.json` + 合规词：承诺收益/保本/荐股/必涨/买卖建议等）。
3. **命中处理**：立即停止后续 token 生成（取消 stream）→ 丢弃缓冲 → 推 `{"type":"guardrail_blocked","reason":"...","partial":"..."}` → 推终止信号 → 前端清空已显示未确认部分并显示合规提示。
4. **首字延迟/已泄漏考量**：因为是“先缓冲后推送”，只有通过检测的批次才会被前端看到；理论上极端情况下窗口边界仍可能泄漏，因此：
   - 检测粒度 = 逐字符滑动（不做词级跳跃）；
   - `blocked` 时前端收到 `retract: true` 指令，将最后一批已渲染文本撤回并替换为安全话术（对应面试官追问“用户已经看到了一部分怎么办”）。
5. **超时/心跳**：每 15s 发 SSE 注释心跳 `: ping\n\n`（防代理断流）；单次请求硬超时 120s。

**合规要求**

- 所有回答末尾固定免责声明（`prompts/disclaimer.txt`）；
- `advice_request` 不产出买卖结论，只给客观数据 + 风险提示；
- 上传文件名/内容做长度与类型校验（`.xlsx/.pdf`，≤20MB，防路径穿越 `../`）。
