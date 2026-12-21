# §4.4 ｜ RAG 流水线（离线/在线/兜底/评测）

> **原章节**：§4.4 ｜ **实现窗口**：W1 / W4 ｜ **对应代码**：`rag/parser.py`、`chunker.py`、`ingest.py`、`retriever.py`、`rerank.py`、`bm25_index.py`
> **依赖**：01-architecture.md、13-data-model.md、17-eval.md ｜ **被依赖**：02-flow.md、08-harness.md ｜ **对应面试考点**：4
> **返回**：[文档地图](../README.md)

---

### 4.4 RAG 流水线（`rag/parser.py, chunker.py, ingest.py, retriever.py, rerank.py`）

**离线入库（`POST /api/upload` 或 `scripts/ingest_docs.py`，任务幂等见 4.10）**

1. **格式识别与解析**：
   - `.xlsx` → `openpyxl` 读取（保留合并单元格/多级表头）；
   - `.pdf` → `pdfplumber` 提取文本 + 表格；
   - 复杂跨行/合并单元格表格 → **XML 化**：`<financial_table><row><metric>指标名</metric><value>数值</value><period>2026Q3</period></row></financial_table>`（保留行列语义，见红线 3）；
   - 图片扫描页 → 预留 OCR 接口（`OCR_BACKEND` 可配），Demo 默认关闭并记录 `skipped`。
2. **清洗去噪**：页眉页脚、页码、空白行、公章/水印噪声、重复段落；统一全半角/单位。
3. **切分（`chunker.py`）**：
   - 语义切分：优先按“章节标题 → 段落 → 表格边界”切；表格 XML 整体为一个 chunk（不拆行）；
   - 中文正文 chunk size 400–800 字浮动；overlap 80–120 字（重叠窗口防拦腰截断）；
   - **语义完整性校验**：结尾明显半句/缺主语/只含表头无数据 → 与相邻 chunk 合并（最多 2 次）。
4. **元数据抽取**：`{doc_id, stock_code, report_period, section, source_file, page, published_at, version, content_hash, chunk_id}`。
5. **去重/版本**：`doc_id = sha1(file_name)`；`version` 递增；`content_hash = sha1(chunk_text)` 相同则跳过；新版本 overwrite（按 doc_id+version 过滤旧向量，标记 `active=false`）。
6. **Embedding 入库**：`EMBEDDING_MODEL`（BGE-M3 兼容 API）→ upsert `financial_docs`（payload 带全部元数据）；同步写 `rag_documents` 表（SQLite）供 BM25 重建与审计。
7. **入库存档**：`ingest_tasks` 表记录 `task_id, file_name, doc_id, version, chunks, status(success/skipped/failed), created_at`。

**在线检索（`retriever.py`，仅 `financial_agent` 使用）**

1. **query 改写**：`rewrite_query(original, slots) -> search_query`（补全股票代码/报告期/指标同义词，口语→术语）。真实检索使用**改写后的完整 query**。
2. **过滤条件**：与 §4.5 工具签名 `search_financial_docs(query, stock_code?, report_period?, top_k=5)` 一致——`stock_code` 槽位有值则必须带上（作为 Qdrant filter），缺省时不强行过滤；`report_period` 若存在则带上；`active=true`。槽位不齐的查询应先走 `clarify` 追问后再检索。
3. **多路召回**：
   - 向量：Qdrant `search(top_k=20, score_threshold≈0.2)`；
   - 关键词：BM25 `get_top_n(search_query, 20)`；
   - （可选）结构化标签路的召回：元数据过滤后按 section 召回（对应面试“多路召回”）。
4. **融合**：RRF（`k=60`）合并两路 → 按 `chunk_id` 去重 → 取 Top 20 候选。
5. **Rerank 精排**：调 `RERANK_MODEL` API（无 API 则本地 `rerank_fallback`：0.6*归一化BM25分+0.4*余弦分）→ 取 **Top 3–5**，保留 `score ≥ 0.35`；不达标丢弃。
6. **无依据兜底**：若 0 条达标 → 不调用生成式“猜”，改为：`financial_agent` 只输出 SQLite 可验证的数据 + 显式说明“知识库未找到相关依据（已降级）”，并在 trace 中 `rag_hit=false`；若用户问题纯定性且无依据 → 返回安全话术（无法确认）→ 不进入 Chief 的引用生成。
7. **引用封装**：每条被选中的 chunk 生成 `citation_id`（1..n）与 `{source, page, section, snippet(≤200字), score}`，透传至 Chief 与前端弹窗。
8. **上下文压缩**：拼接证据前，先用 `deepseek-flash` 对每个 chunk 抽 1–2 句“与问题最相关的证据句”（可选开关 `EVIDENCE_COMPRESS=1`），控制 token。

**RAG 评测（详见 §十）**：`recall@k`（golden 集期望 source 是否被召回）、`rag_hit_rate`、`citation_coverage`、`answer_fact_accuracy`（人工/LLM 判别）。
