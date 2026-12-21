# §4.9–4.10 ｜ 稳定性、性能、降级与幂等

> **原章节**：§4.9–4.10 ｜ **实现窗口**：W2 / W3 ｜ **对应代码**：`core/rate_limit.py`、`core/cache.py`、`core/idempotency.py`
> **依赖**：01-architecture.md、13-data-model.md、15-api-sse-env.md ｜ **被依赖**：02-flow.md ｜ **对应面试考点**：9、10
> **返回**：[文档地图](../README.md)

---

### 4.9 稳定性、性能与降级（`core/rate_limit.py, cache.py` + `llm_router.py`）

| 场景 | 手段 | 参数 |
| --- | --- | --- |
| 突发流量 | 令牌桶限流（`rate_limit.py`，Redis 存在则用 Redis，否则内存） | 每用户 20 req/min、全局 120 req/min；超限返回 429 + Retry-After |
| LLM 并发 | `asyncio.Semaphore` 限制并发请求数 | 默认 8 |
| 耗时优化 | 意图/查询结果缓存；输入相同请求合并（可选） | TTL 5–10min |
| 模型慢/不可用 | 超时 + 指数退避重试（≤2）+ 切换 fallback 模型；仍失败 → 安全话术 + `degraded=true` | 见 §1.4 表 |
| 工具超时 | `asyncio.wait_for(10s)` + 重试 1 次 + 降级 | — |
| 并行 | 财报/舆情双节点并行（LangGraph 并行边） | — |
| 检索降级 | Qdrant 不可达 → 本地 BM25 + SQLite 直出，报告标注“已降级”；Rerank API 不可达 → 本地启发式 rerank | timeout 5s |
| 行情降级 | `fetch_market_sentiment` 真实 API 不可达 → mock JSON | — |
| 写操作阻塞 | 记忆写入/摘要压缩走 `asyncio.create_task` 异步化（不阻塞响应） | — |
| 慢查询 | SQLite 建联合索引 `(stock_code, report_period)`；`EXPLAIN QUERY PLAN` 在测试中断言走索引 | — |
| 前端体验 | SSE 心跳 15s；`thinking` 态立即展示；节点级 trace 实时更新看板 | — |

> 面试可答：**先定位瓶颈（模型 / DB / 工具）**，再分级处理；并行只用于互不依赖的工具；任何单点失败都必须有兜底路径而不是白屏。


### 4.10 幂等与状态机（`core/idempotency.py` + `approvals` 表 + `ingest_tasks`）

1. **`POST /api/chat` 幂等**：请求带 `request_id`（前端 uuid）。若同 `request_id` 已存在且状态 `running` → 直接 409/复用；`done` → 直接返回缓存结果（SSE 重放，附 `replayed=true`）；`idempotency` 表：`request_id, user_id, thread_id, status, trace_id, created_at, expires_at`（TTL 10 分钟）。
2. **HITL 审批幂等（对应“退款/写操作幂等”思路）**：
   - `interrupt()` 时生成 `action_id`，写 `approvals` 表：`action_id(PK), trace_id, thread_id, status(pending|approved|rejected|expired), payload, decided_at`；
   - `POST /api/chat/resume` 必须带 `action_id` + `idempotency_key`；服务端用 PK 乐观锁（`UPDATE approvals SET status=? WHERE action_id=? AND status='pending'`），重复请求直接返回已有结果（不重复推进 LangGraph 状态）；
   - 审批状态流转：`pending → approved → resumed` 或 `pending → rejected → ended`；`expired`（TTL 30 分钟）→ 自动结束。
   - 恢复前先查状态（同“服务恢复先查业务状态再决定是否重试”）。
3. **入库任务幂等**：`task_id = sha1(file_content) + stock_code + report_period`；重复上传同内容 → 直接返回 `skipped_duplicate`（对应 `content_hash` 去重）。
4. **工具幂等**：写操作本 Demo 不提供；读工具结果缓存；未来新增写工具必须带 `idempotency_key`。
