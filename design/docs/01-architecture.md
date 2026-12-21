# §一 ｜ 总体架构与核心技术栈

> **原章节**：§一 ｜ **实现窗口**：W0 / W1 ｜ **对应代码**：`config.py`、`core/llm_router.py`、`db/vector_store.py`、`deploy/`
> **依赖**：15-api-sse-env.md、16-redlines.md、13-data-model.md ｜ **被依赖**：02、04、06、11 ｜ **对应面试考点**：1、9、技术选型
> **返回**：[文档地图](../README.md)

---

## 一、 总体架构与核心技术栈

### 1.1 架构分层

```
[React 19 前端]  ──HTTP/SSE──▶  [接入层：FastAPI（单后端；已定：不设 Java BFF）]
                                    │  traceId 生成/透传、鉴权、限流、幂等 request_id、SSE 输出
                                    ▼
                             [Agent 服务层 (Python/FastAPI)]
                                    │
                    ┌───────────────┼────────────────┐
                    ▼               ▼                ▼
             Input Guardrail    意图识别/路由    记忆加载
                    │               │                │
                    ▼               ▼                ▼
               LangGraph 状态机（supervisor + 并行 worker + reflection + risk/hitl）
                    │
        ┌───────────┼─────────────┬──────────────┐
        ▼           ▼             ▼              ▼
   结构化工具    Hybrid RAG    舆情工具     Harness 校验 / 流式安全
   (SQLite)   (Qdrant+BM25)  (mock/API)   (schema/数值/引用/敏感词)
        │           │             │
        ▼           ▼             ▼
   [SQLite]    [Qdrant]       [Redis(可选)/内存缓存]
        └───────────┴──────▶ [模型层：DeepSeek 官方 API：deepseek-flash（快）/ deepseek-pro（推理）/ 失败回退 deepseek-flash]
```

### 1.2 技术选型（含理由，面试可讲）

| 模块 | 选型 | 理由 / 替代方案对比 |
| --- | --- | --- |
| 语言/框架 | Python 3.12 + **FastAPI**（唯一的后端接入层）+ `async/await` + SSE | **已定：只用 FastAPI，不做 Java BFF**；面试中多数 Agent 用 Python；FastAPI 原生异步，SSE 可直接 `StreamingResponse` |
| 校验 | Pydantic 2 | 请求/响应 + 所有 LLM 结构化输出必须过 Schema |
| Agent 编排 | LangGraph（StateGraph + 条件边 + 并行节点 + Checkpointer + `interrupt()`） | 状态管理/循环/人工卡点开箱即用；对比手写编排：状态与恢复自己写易错；简单问答无需 LangGraph（可答辩） |
| 状态持久化 | SQLite（`aiosqlite`）+ LangGraph `AsyncSqliteSaver` | 单机零依赖；生产换 MySQL/PG |
| 结构化数据 | SQLite（财务指标表，联合索引，`mode=ro` 只读连接） | 精确查询与聚合；生产换 MySQL/数仓 + 只读账号 |
| 向量库 | Qdrant（远程 Docker 或 local 目录模式，环境变量切换）+ 标量量化 int8 | 轻量（<1.5G 内存），回避 Milvus 重型部署；集合 `financial_docs`、`user_memory` |
| 关键词检索 | `rank_bm25`（本地内存索引，启动时从 SQLite 文档表重建）+ 可选 ES 说明 | 混合召回；ES 作为生产替代写入文档 |
| 向量/重排 | 云端 Embedding/Rerank API 优先（如 BGE-M3 系列），本地轻度兜底 | 不让本地装 torch；无 Rerank API 时用本地启发式（关键词重合+余弦） |
| 模型路由 | **DeepSeek 官方 API，两个模型：`deepseek-flash`（快）/ `deepseek-pro`（推理）；失败回退 `deepseek-flash`**（不使用 OpenAI 兼容接口、不使用百炼） | 面试考点“按复杂度路由 + 备用小模型”；`temperature=0.2`，抽取/分类用 0 |
| 缓存/限流 | 内存实现 + 可选 Redis（`REDIS_URL` 存在则启用） | 语义缓存/结果缓存、令牌桶限流；单机降级为内存 |
| 前端 | React 19 + TS + Tailwind：三栏（配置 / 报告+溯源 / trace 看板） | 展示“可观测性”是加分项 |
| 部署 | `deploy/docker-compose.qdrant.yml`（Qdrant 单容器，`mem_limit: 1536m`，`QDRANT__SERVICE__API_KEY`，volume 持久化） | 服务器信息全部用占位符；见 §十 安全 |

### 1.3 云端向量库部署规范（Qdrant，脱敏版）

- 目标服务器：`<QDRANT_HOST>`（建议：通过 SSH 隧道 / 防火墙白名单 / HTTPS 反代访问，**不要把 6333 裸暴露公网**；Demo 默认 `QDRANT_MODE=local` 即可跑通）。
- 部署文件：`deploy/docker-compose.qdrant.yml`
  - 镜像 `qdrant/qdrant:<固定版本号>`（不用 latest）
  - `mem_limit: 1536m`；`QDRANT__SERVICE__API_KEY=${QDRANT_API_KEY}`；数据卷 `<host_path>/qdrant_storage:/qdrant/storage`
  - 开启标量量化（int8）配置项写入 `config/production.yaml`（或 collection 创建时 `scalar_quantization`）
- 访问方式：本机 `.env` 中 `QDRANT_URL=http://<QDRANT_HOST>:6333`（或用 SSH 隧道映射到 `http://127.0.0.1:6333`，`ssh -i <KEY_PATH> -L 6333:127.0.0.1:6333 <USER>@<QDRANT_HOST>`）；**SSH 私钥路径只存在本地环境变量/命令历史之外**，不写进仓库。
- 远程超时与降级：Qdrant 客户端 `timeout=5s`；不可达时自动降级为本地 BM25 + SQLite，并在报告中标注“向量检索不可用，已降级”（§四 4.9 降级矩阵）。

### 1.4 模型配置表（节点级路由）

> **模型供应商（已定）**：只用 **DeepSeek 官方 API**，两个模型——**`deepseek-flash`（快模型）** 与 **`deepseek-pro`（推理模型）**；**不使用 OpenAI 兼容接口、不使用百炼**。
> 环境变量：`DEEPSEEK_API_KEY`、`DEEPSEEK_API_BASE_URL`、`DEEPSEEK_FLASH_MODEL=deepseek-flash`、`DEEPSEEK_PRO_MODEL=deepseek-pro`（详见 `15-api-sse-env.md` §八）。

| 节点/用途 | 模型 | temperature | max_tokens | 超时 | 失败兜底 |
| --- | --- | --- | --- | --- | --- |
| Input Guardrail（规则为主，LLM 可选） | 规则优先（必要时 `deepseek-flash`） | - | - | - | 规则命中即拒 |
| 意图分类 / query 改写 / 槽位抽取 | `deepseek-flash` | 0 | 512 | 8s | 规则结果兜底 |
| 财报 Agent 工具参数生成 | `deepseek-flash` | 0 | 512 | 8s | 模板化参数兜底 |
| 舆情摘要 | `deepseek-flash` | 0.2 | 1024 | 15s | mock 数据摘要 |
| Reflection / 一致性校验 | `deepseek-flash`（可配 `deepseek-pro`） | 0 | 1024 | 15s | 跳过校验并打标（报告标注“未校验”） |
| Chief Analyst 综合报告 | **`deepseek-pro`** | 0.2 | 2048 | 30s（流式） | 切 `deepseek-flash` 重试 1 次；仍失败 → 安全话术 + `degraded=true` |

> 所有调用统一经 `core/llm_router.py`：记录 `model / prompt_tokens / completion_tokens / latency_ms / retries / trace_id`；实现指数退避重试（最多 2 次）+ 超时 + 降级（`deepseek-pro` → `deepseek-flash`）。

---
