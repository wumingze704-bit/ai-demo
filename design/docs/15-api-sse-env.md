# §七–八 ｜ 接口契约、SSE 事件与环境变量

> **原章节**：§七–八 ｜ **实现窗口**：W0 / W3 / W5 ｜ **对应代码**：`main.py`、`schemas.py`、`config.py`、前端 SSE 消费
> **依赖**：13-data-model.md ｜ **被依赖**：01、02、03、07、09、10、11、12 及前端 ｜ **对应面试考点**：7、8
> **返回**：[文档地图](../README.md)
> **变更记录**：2026-12-19 — §八 中 `RERANK_MODE` / `QDRANT_MODE` 由“选项说明写法”（`api|local`、`local|remote`）改为合法默认值 `local`（可选值写进小节注释） — 影响：01-architecture.md、backend/.env.example、backend/app/config.py

---

## 七、 核心接口与 SSE 事件契约

### 7.1 HTTP API（`main.py`）

| 方法 | 路径 | 请求 | 响应 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/healthz` | - | `{status, qdrant, sqlite, model}` | 健康检查 |
| POST | `/api/chat` | `{request_id, thread_id, user_id, query}` | `text/event-stream` | 主对话（SSE），带 `X-Trace-Id` 头 |
| POST | `/api/chat/resume` | `{thread_id, action_id, decision: approve\|reject, idempotency_key}` | SSE 或 JSON | HITL 恢复（幂等） |
| POST | `/api/upload` | multipart: `file`(.xlsx/.pdf), `stock_code`, `report_period`, `task_id?` | `{task_id, doc_id, version, chunks, skipped_duplicate}` | 文档入库 |
| GET | `/api/trace/{trace_id}` | - | `{trace_id, events: [...]}` | 链路回放 |
| POST | `/api/feedback` | `{trace_id, rating: up\|down, comment?}` | `{ok}` | 反馈 |
| GET | `/api/metrics/summary` | - | 指标汇总 | 看板/评测 |
| POST | `/api/threads` | `{user_id, title?}` | `{thread_id}` | 新建会话（可选） |
| GET | `/api/threads/{thread_id}/messages` | - | 消息列表（分页） | 历史记录（分页，不一次全查） |

**错误码（JSON `{code, message, trace_id}`）**：`4001` 参数非法（含正则校验失败）、`4002` 输入被 Guardrail 拦截、`4003` 幂等冲突、`4004` 资源不存在/无权访问（user_id 不匹配）、`4290` 限流、`5001` 模型不可用（已降级则 200+`degraded`）、`5002` 检索不可用（已降级）。

### 7.2 SSE 事件（`data: <JSON>\n\n`，统一带 `type`；事件顺序：state → trace* → (citation | interrupt | guardrail_blocked)* → token* → done | error）

| type | 示例 | 说明 |
| --- | --- | --- |
| `state` | `{"type":"state","state":"thinking"}` | `init/thinking/streaming/done/interrupted/blocked/error` |
| `trace` | `{"type":"trace","trace_id":"...","node":"financial_agent","status":"done","model":"deepseek-flash","source":"SQLite精确直出","latency_ms":120,"tokens":350,"prefix_hash":"a1b2..."}` | 节点状态/耗时/token（前端右栏）；`source` 可为 `缓存 / SQLite / RAG / Mock / 降级` |
| `citation` | `{"type":"citation","id":1,"source":"2026Q3财报.pdf","page":12,"section":"资产负债","snippet":"...","score":0.82}` | 引用溯源（前端弹窗） |
| `interrupt` | `{"type":"interrupt","reason":"资产负债率 85% 超过安全阈值 80%","risk_type":"high_debt","thread_id":"...","action_id":"act_..."}` | HITL 挂起，等 `/api/chat/resume` |
| `guardrail_blocked` | `{"type":"guardrail_blocked","reason":"compliance_blacklist","retract":true}` | 流式拦截，前端撤回已渲染内容 |
| `token` | `{"type":"token","content":"..."}` | 正文增量（已过 stream_guard 缓冲/敏感词） |
| `done` | `{"type":"done","citations":[...],"usage":{"prompt_tokens":1234,"completion_tokens":456},"elapsed_ms":4321,"degraded":false}` | 结束 |
| `error` | `{"type":"error","code":"5001","message":"..."}` | 异常 |

---


## 八、 环境变量规范（`.env.example`，全部占位符）

```
# --- 模型（DeepSeek 官方 API：deepseek-flash / deepseek-pro；不使用 OpenAI 兼容接口、不使用百炼） ---
DEEPSEEK_API_KEY=<set-me>
DEEPSEEK_API_BASE_URL=https://<deepseek-api-base>
DEEPSEEK_FLASH_MODEL=deepseek-flash
DEEPSEEK_PRO_MODEL=deepseek-pro
LLM_TIMEOUT_S=30
LLM_MAX_RETRIES=2
# --- Embedding / Rerank（RERANK_MODE 可选 api / local） ---
EMBEDDING_API_URL=https://<embedding-endpoint>
EMBEDDING_API_KEY=<set-me>
EMBEDDING_MODEL_NAME=bge-m3
EMBEDDING_DIM=1024
RERANK_MODE=local
RERANK_API_URL=https://<rerank-endpoint>
RERANK_API_KEY=<set-me>
RERANK_MODEL_NAME=<rerank-model>
# --- 向量库（QDRANT_MODE 可选 local / remote） ---
QDRANT_MODE=local
QDRANT_URL=http://<QDRANT_HOST>:6333
QDRANT_API_KEY=<set-me>
QDRANT_PATH=./data/qdrant
QDRANT_TIMEOUT_S=5
# --- 存储/缓存（可选 Redis；不填用内存） ---
SQLITE_PATH=./data/seed.sqlite
REDIS_URL=
# --- 限额/开关 ---
RATE_LIMIT_PER_USER_PER_MIN=20
RATE_LIMIT_GLOBAL_PER_MIN=120
MAX_TOOL_CALLS_PER_TURN=5
MAX_CONTEXT_TOKENS=6000
BUFFER_CHARS=12
EVIDENCE_COMPRESS=1
ENABLE_EVAL_LOG=1
```

> `config.py` 使用 `pydantic-settings` 校验必填项；缺失时报错并给出提示；**任何地方不得打印/记录 key 值**。

---
