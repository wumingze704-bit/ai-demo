# §十二 ｜ 可选扩展与面试加分项

> **原章节**：§十二 ｜ **实现窗口**：W6 ｜ **对应代码**：Tool Search / LoRA / 压测 / MCP / Docker
> **依赖**：01-architecture.md、15-api-sse-env.md ｜ **被依赖**：20-interview-guide.md ｜ **对应面试考点**：10、技术选型
> **返回**：[文档地图](../README.md)

---

## 十二、 可选扩展与面试加分项（按优先级）

> **已定架构约束**：后端接入层统一使用 **FastAPI**（见 `01-architecture.md`），**不做 Java BFF**。以下均为在 FastAPI 单后端之上的可选增强项。

1. **Tool Search / 工具注册中心**：当工具 >20 时引入 `tool_registry` 向量集合 + 静态 `search_tools` 工具（§4.5），演示“动态工具发现不改 system prompt → 保缓存”。
2. **LoRA 微调小实验（可选，重成本）**：用 LLaMA-Factory 对一个小模型（如 Qwen 小参数）做 LoRA（rank/alpha/target、lr、batch size），产物 Adapter 目录；HuggingFace PEFT 加载：先加载基座 → `load_adapter(path)`。在 README 记录“何时不微调”的取舍（底座 + Prompt + RAG + 评测优先；专业性/风格稳定后再微调）——即使不做，也要能讲清参数与加载流程。
3. **多 Agent vs 单 Agent 对比实验**：同 12 条 golden 分别用单 Agent 与多 Agent 跑，记录耗时/Token/事实一致率；回答“为什么多 Agent”时有数据。
4. **压测与性能报告**：`scripts/load_test.py`（locust/httpx 并发），测 p95 延迟、限流生效、降级路径；输出到 README（对应“高并发怎么扛”）。
5. **MCP Server 化（可选）**：把 `query_financial_db` / `search_financial_docs` 暴露为 MCP 工具，演示“MCP 是统一协议，标准化暴露工具与资源”；说明与 function calling 的差异（面试题）。
6. **Docker Compose 一键起**：backend + frontend + qdrant(local)；
7. **可观测扩展**：接入 OpenTelemetry trace（LangGraph 回调 → span），或导出 Prometheus 指标。

---
