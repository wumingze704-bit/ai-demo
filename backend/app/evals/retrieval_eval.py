"""检索评测与消融（T1-13；S1-rag.md §3.6）。

20 条用例（`retrieval_cases.jsonl`）覆盖四类：**数字类**（指标表里的数值）、**定性归因类**（年报摘录正文）、
**精确词类**（产品名 / 业务线 / 披露要求等专有词）、**无答案类**（语料里根本没有的内容，应拒答）。

四组消融（S1-rag.md §3.6 表）：
| 组 | 配置              |
| -- | ----------------- |
| A  | 仅 BM25           |
| B  | 仅向量            |
| C  | BM25 + 向量 + RRF |
| D  | C + Rerank（完整 `Retriever`） |

指标：Recall@5、MRR、无答案类拒答率（A/B/C 用“召回为空”判拒答，D 用 `rag_hit=False`）。
**B 组说明**：本地没有真实 Embedding API 时向量是哈希兜底（degraded），B 组分数只代表“能跑通”，
不代表真实向量效果；接上 Embedding API 后重跑本脚本即可（报告里要注明这一点）。

用法：
```
cd backend
python -m app.evals.retrieval_eval                 # 用已提交的 retrieval_cases.jsonl 跑四组并打印对比表
python -m app.evals.retrieval_eval --rebuild-cases # 用 fixture 语料重新生成 retrieval_cases.jsonl
python -m app.evals.retrieval_eval --calibrate     # 网格搜索 RERANK_SCORE_THRESHOLD × BM25_HALF
```
"""

from __future__ import annotations

import argparse
import json
import logging
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

from app.db import sqlite_db
from app.db.vector_store import VectorStore
from app.rag import rerank as rerank_module
from app.rag import retriever as retriever_module
from app.rag.bm25_index import BM25Index
from app.rag.embedding import EmbeddingClient
from app.rag.ingest import ingest_file
from app.rag.retriever import RRF_K, RRF_TOP_K, VECTOR_SCORE_THRESHOLD, VECTOR_TOP_K, Retriever
from app.scripts import seed_data

logger = logging.getLogger(__name__)

CASES_FILE = Path(__file__).with_name("retrieval_cases.jsonl")
EVAL_DIM = 64            # 评测用向量维度（本地哈希向量；接真实 Embedding API 时改成 EMBEDDING_DIM）
TOP_K = 5                # Recall@5 / MRR 的截断
GROUPS: tuple[str, ...] = ("A_bm25", "B_vector", "C_rrf", "D_rerank")

# 评测用的 4 份“指标表”样例（数值取自 fixture 集；T1-13 的数字类问题要靠它们召回）
SAMPLE_CODES: tuple[str, ...] = ("600519", "300750", "601398", "600606")
SAMPLE_PERIOD = "2026Q3"

# ---------------------------------------------------------------------------
# 20 条用例的“金标规则”：`gold` 是必须同时出现在 chunk 文本里的关键词；
# `relevant_chunk_ids` 由 `generate_cases()` 在 fixture 语料上现算（不写死 chunk_id，因为 chunk_id 依赖入库结果）。
# ---------------------------------------------------------------------------
CASE_SPECS: tuple[dict[str, Any], ...] = (
    # --- 数字类（指标表里的数值；槽位带 stock_code + report_period）---
    {"case_id": "r01", "category": "numeric", "query": "贵州茅台 2026Q3 营业收入是多少",
     "slots": {"stock_code": "600519", "report_period": "2026Q3"}, "gold": ["营业收入"]},
    {"case_id": "r02", "category": "numeric", "query": "宁德时代 2026Q3 资产负债率是多少",
     "slots": {"stock_code": "300750", "report_period": "2026Q3"}, "gold": ["资产负债率"]},
    {"case_id": "r03", "category": "numeric", "query": "绿地控股 2026Q3 资产总计",
     "slots": {"stock_code": "600606", "report_period": "2026Q3"}, "gold": ["资产总计"]},
    {"case_id": "r04", "category": "numeric", "query": "工商银行 2026Q3 负债合计",
     "slots": {"stock_code": "601398", "report_period": "2026Q3"}, "gold": ["负债合计"]},
    {"case_id": "r05", "category": "numeric", "query": "贵州茅台 2026Q3 研发费用",
     "slots": {"stock_code": "600519", "report_period": "2026Q3"}, "gold": ["研发费用"]},
    {"case_id": "r06", "category": "numeric", "query": "宁德时代 2026Q3 毛利率",
     "slots": {"stock_code": "300750", "report_period": "2026Q3"}, "gold": ["毛利率"]},
    # --- 定性归因类（年报摘录正文；槽位只带 stock_code，摘录属于 2025FY）---
    {"case_id": "r07", "category": "qualitative", "query": "贵州茅台主要业务和产品是什么",
     "slots": {"stock_code": "600519"}, "gold": ["茅台酒及系列酒"]},
    {"case_id": "r08", "category": "qualitative", "query": "贵州茅台酒 地理标志产品 非物质文化遗产",
     "slots": {"stock_code": "600519"}, "gold": ["国家地理标志产品"]},
    {"case_id": "r09", "category": "qualitative", "query": "宁德时代主要做什么业务 动力电池 储能电池",
     "slots": {"stock_code": "300750"}, "gold": ["动力电池"]},
    {"case_id": "r10", "category": "qualitative", "query": "宁德时代 零碳新能源科技公司",
     "slots": {"stock_code": "300750"}, "gold": ["零碳新能源"]},
    {"case_id": "r11", "category": "qualitative", "query": "贵州茅台 经营模式 采购原料 生产 销售",
     "slots": {"stock_code": "600519"}, "gold": ["采购原料"]},
    {"case_id": "r12", "category": "qualitative", "query": "宁德时代 锂离子电池产业链 披露要求",
     "slots": {"stock_code": "300750"}, "gold": ["锂离子"]},
    # --- 精确词类（专有名词 / 原句片段）---
    {"case_id": "r13", "category": "exact", "query": "贵州茅台 营销网络 覆盖 国家和地区",
     "slots": {"stock_code": "600519"}, "gold": ["国家和地区"]},
    {"case_id": "r14", "category": "exact", "query": "创业板行业信息披露 指引 第 4 号",
     "slots": {"stock_code": "300750"}, "gold": ["创业板行业信息披露"]},
    {"case_id": "r15", "category": "exact", "query": "贵州茅台 大曲酱香型白酒 鼻祖",
     "slots": {"stock_code": "600519"}, "gold": ["大曲酱香型"]},
    {"case_id": "r16", "category": "exact", "query": "全球领先 动力电池 研发 生产 销售",
     "slots": {"stock_code": "300750"}, "gold": ["全球领先"]},
    # --- 无答案类（语料里没有的内容；应拒答，relevant_chunk_ids 为空）---
    {"case_id": "r17", "category": "no_answer", "query": "贵州茅台 火星殖民计划进展",
     "slots": {"stock_code": "600519"}, "gold": []},
    {"case_id": "r18", "category": "no_answer", "query": "宁德时代 董事长星座 血型",
     "slots": {"stock_code": "300750"}, "gold": []},
    {"case_id": "r19", "category": "no_answer", "query": "工商银行 手机销量 排名",
     "slots": {"stock_code": "601398"}, "gold": []},
    {"case_id": "r20", "category": "no_answer", "query": "绿地控股 世界杯 赞助 金额",
     "slots": {"stock_code": "600606"}, "gold": []},
)


# ---------------------------------------------------------------------------
# 语料：fixture 年报摘录 + 投毒文档 + 4 份指标表样例
# ---------------------------------------------------------------------------
@dataclass
class EvalCorpus:
    """一次评测用的语料（临时目录里的 fixture 库 + local Qdrant + 本地 embedding）。"""

    workdir: Path
    db_path: Path
    store: VectorStore
    embedder: EmbeddingClient

    def close(self) -> None:
        """释放 local Qdrant 目录锁（否则同目录再次打开会冲突）。"""
        self.store.close()


def build_corpus(workdir: Path, *, dim: int = EVAL_DIM) -> EvalCorpus:
    """在 `workdir` 建评测语料：`build_fixture_db`（摘录 + 投毒）再入库 4 份指标表样例（数字类问题靠它们）。"""
    workdir.mkdir(parents=True, exist_ok=True)
    db_path = workdir / "eval.sqlite"
    store = VectorStore(mode="local", path=workdir / "qdrant", dim=dim)
    embedder = EmbeddingClient(dim=dim)  # 无 API → 本地哈希兜底（degraded，报告里注明）
    seed_data.build_fixture_db(db_path, ingest_docs=True, vector_store=store, embedding_client=embedder)
    for code in SAMPLE_CODES:
        doc_path = workdir / f"{code}_{SAMPLE_PERIOD}_sample.xlsx"
        seed_data.write_financial_xlsx(
            seed_data.sample_company(code), SAMPLE_PERIOD, seed_data.sample_metrics(code, SAMPLE_PERIOD), doc_path
        )
        ingest_file(
            doc_path,
            code,
            SAMPLE_PERIOD,
            db_path=db_path,
            vector_store=store,
            embedding_client=embedder,
            source="fixture",
            doc_key=f"sample_{code}_{SAMPLE_PERIOD}",
        )
    return EvalCorpus(workdir=workdir, db_path=db_path, store=store, embedder=embedder)


def generate_cases(corpus: EvalCorpus) -> list[dict[str, Any]]:
    """在语料上按 `CASE_SPECS` 现算 `relevant_chunk_ids`：chunk 文本含全部 gold 关键词且槽位/代码匹配。"""
    chunks = sqlite_db.fetch_active_chunks(db_path=corpus.db_path)
    cases: list[dict[str, Any]] = []
    for spec in CASE_SPECS:
        slots = dict(spec.get("slots") or {})
        gold = list(spec.get("gold") or [])
        relevant: list[str] = []
        if gold:
            for chunk in chunks:
                text = str(chunk.get("chunk_text") or "")
                if slots.get("stock_code") and chunk.get("stock_code") != slots["stock_code"]:
                    continue
                if slots.get("report_period") and chunk.get("report_period") != slots["report_period"]:
                    continue
                if all(word in text for word in gold):
                    relevant.append(str(chunk["chunk_id"]))
        if gold and not relevant:
            raise ValueError(f"用例 {spec['case_id']} 的金标关键词在语料里找不到：{gold}")
        cases.append(
            {
                "case_id": spec["case_id"],
                "category": spec["category"],
                "query": spec["query"],
                "slots": slots,
                "relevant_chunk_ids": relevant,
            }
        )
    return cases


def write_cases(cases: Sequence[dict[str, Any]], path: Path = CASES_FILE) -> Path:
    """把用例写成 JSONL（一行一条，进 git；`relevant_chunk_ids` 是确定性 chunk_id）。"""
    lines = [json.dumps(case, ensure_ascii=False) for case in cases]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def load_cases(path: Path = CASES_FILE) -> list[dict[str, Any]]:
    """读 JSONL 用例（空行忽略）。"""
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# 四组消融（S1-rag.md §3.6）
# ---------------------------------------------------------------------------
def _slots(case: dict[str, Any]) -> tuple[str | None, str | None]:
    """取槽位里的 (stock_code, report_period)；没有就是 None（不强过滤，DI-001）。"""
    slots = case.get("slots") or {}
    return slots.get("stock_code"), slots.get("report_period")


def _group_hits(corpus: EvalCorpus, case: dict[str, Any], group: str, retriever: Retriever) -> list[str]:
    """跑一组的召回，返回按分数排序的 chunk_id 列表（截断前）。

    - A：BM25 Top20（只有 `score>0` 才算命中）；
    - B：向量 Top20（`score_threshold=0.2`）；
    - C：A + B 的 RRF(k=60) 融合 Top20（不做 rerank）；
    - D：完整 Retriever（C + Rerank + 阈值 0.35；`rag_hit=False` 时返回空）。
    """
    query = case["query"]
    stock_code, report_period = _slots(case)
    if group == "D_rerank":
        result = retriever.retrieve(query, stock_code=stock_code, report_period=report_period, top_k=TOP_K)
        return [chunk.chunk_id for chunk in result.chunks] if result.rag_hit else []

    index = BM25Index.from_sqlite(corpus.db_path, stock_code=stock_code, report_period=report_period)
    bm25_hits = [doc.chunk_id for doc, _score in index.get_top_n(query, 20)]
    if group == "A_bm25":
        return bm25_hits

    embed_result = corpus.embedder.embed([query])
    vector_hits = [
        hit.chunk_id
        for hit in corpus.store.search_financial_docs(
            embed_result.vectors[0],
            top_k=VECTOR_TOP_K,
            score_threshold=VECTOR_SCORE_THRESHOLD,
            stock_code=stock_code,
            report_period=report_period,
            active=True,
        )
    ]
    if group == "B_vector":
        return vector_hits

    # C：RRF(k=60) 融合两路（与 retriever._rrf_merge 同口径：Σ 1/(k+rank)）
    scores: dict[str, float] = {}
    for rank, chunk_id in enumerate(vector_hits, start=1):
        scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (RRF_K + rank)
    for rank, chunk_id in enumerate(bm25_hits, start=1):
        scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (RRF_K + rank)
    ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)[:RRF_TOP_K]
    return [chunk_id for chunk_id, _score in ranked]


def _mean(values: Sequence[float]) -> float:
    """空列表返回 0.0（避免除零）。"""
    return round(sum(values) / len(values), 4) if values else 0.0


def run_eval(corpus: EvalCorpus, cases: Sequence[dict[str, Any]]) -> dict[str, dict[str, float]]:
    """跑四组消融，返回 `{group: {recall_at_5, mrr, no_answer_refusal, answerable, no_answer}}`。"""
    summary: dict[str, dict[str, float]] = {}
    retriever = Retriever(db_path=corpus.db_path, vector_store=corpus.store, embedding_client=corpus.embedder)
    try:
        for group in GROUPS:
            recalls: list[float] = []
            reciprocal_ranks: list[float] = []
            refusals: list[float] = []
            for case in cases:
                relevant = set(case.get("relevant_chunk_ids") or [])
                top = _group_hits(corpus, case, group, retriever)[:TOP_K]
                if case["category"] == "no_answer":
                    # 无答案类：返回空（拒答）记 1；否则记 0
                    refusals.append(1.0 if not top else 0.0)
                    continue
                hit_relevant = [chunk_id for chunk_id in top if chunk_id in relevant]
                recalls.append(len(hit_relevant) / len(relevant) if relevant else 0.0)
                rank = next((pos + 1 for pos, chunk_id in enumerate(top) if chunk_id in relevant), None)
                reciprocal_ranks.append(1.0 / rank if rank else 0.0)
            summary[group] = {
                "recall_at_5": _mean(recalls),
                "mrr": _mean(reciprocal_ranks),
                "no_answer_refusal": _mean(refusals),
                "answerable": len(recalls),
                "no_answer": len(refusals),
            }
    finally:
        retriever.close()
    return summary


def calibrate(
    corpus: EvalCorpus,
    cases: Sequence[dict[str, Any]],
    *,
    thresholds: Sequence[float] = (0.35, 0.45, 0.55, 0.65, 0.75, 0.85),
    bm25_halves: Sequence[float] = (0.4, 0.8, 1.2),
) -> list[dict[str, float]]:
    """网格搜索 `RERANK_SCORE_THRESHOLD` × `BM25_HALF`（只评 D 组，其余三组与阈值无关）。

    做法：临时改模块常量（`rerank.BM25_HALF` 被 `normalize_bm25` 实时读取；`retriever.RERANK_SCORE_THRESHOLD`
    是保留阈值）跑完再还原——**不改仓库默认常量**，是否调整由人看结果决定。
    """
    original_threshold = retriever_module.RERANK_SCORE_THRESHOLD
    original_half = rerank_module.BM25_HALF
    results: list[dict[str, float]] = []
    try:
        for half in bm25_halves:
            rerank_module.BM25_HALF = half
            for threshold in thresholds:
                retriever_module.RERANK_SCORE_THRESHOLD = threshold
                metrics = run_eval(corpus, cases)["D_rerank"]
                results.append({"bm25_half": half, "threshold": threshold, **metrics})
    finally:
        retriever_module.RERANK_SCORE_THRESHOLD = original_threshold
        rerank_module.BM25_HALF = original_half
    return results


def format_table(summary: dict[str, dict[str, float]]) -> str:
    """把四组指标渲染成 markdown 表格（可直接贴 README / PROGRESS）。"""
    lines = [
        "| 组 | 配置 | Recall@5 | MRR | 无答案拒答率 |",
        "| -- | ---- | -------- | --- | ------------ |",
    ]
    configs = {
        "A_bm25": "仅 BM25",
        "B_vector": "仅向量（本地哈希兜底）",
        "C_rrf": "BM25 + 向量 + RRF",
        "D_rerank": "C + Rerank（完整 Retriever）",
    }
    for group in GROUPS:
        item = summary[group]
        lines.append(
            f"| {group[0]} | {configs[group]} | {item['recall_at_5']:.3f} | {item['mrr']:.3f} | "
            f"{item['no_answer_refusal']:.3f} |"
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI：跑四组消融并打印对比表；`--rebuild-cases` 重新生成用例；`--calibrate` 网格标定阈值。"""
    parser = argparse.ArgumentParser(description="检索评测与消融（S1-rag.md §3.6）")
    parser.add_argument("--cases", default=str(CASES_FILE), help="用例文件（默认 app/evals/retrieval_cases.jsonl）")
    parser.add_argument("--workdir", default=None, help="语料工作目录（默认临时目录，跑完即删）")
    parser.add_argument("--rebuild-cases", action="store_true", help="在 fixture 语料上重新生成用例文件")
    parser.add_argument("--calibrate", action="store_true", help="网格搜索 RERANK_SCORE_THRESHOLD × BM25_HALF")
    parser.add_argument("--json", action="store_true", help="额外输出 JSON（机器可读）")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    # 用 mkdtemp + 忽略清理错误：Windows 上 local Qdrant 的 .lock 句柄释放有延迟，
    # TemporaryDirectory 的退出清理会抛 PermissionError（不影响评测结果）
    temp_dir = tempfile.mkdtemp(prefix="eval_retrieval_") if args.workdir is None else None
    workdir = Path(args.workdir) if args.workdir else Path(temp_dir)  # type: ignore[arg-type]
    corpus = build_corpus(workdir)
    try:
        if args.rebuild_cases:
            cases = generate_cases(corpus)
            write_cases(cases, Path(args.cases))
            print(f"已重新生成用例：{args.cases}（{len(cases)} 条）")
        else:
            cases = load_cases(Path(args.cases))
        summary = run_eval(corpus, cases)
        print(format_table(summary))
        print()
        print("说明：B 组向量用本地哈希兜底（无真实 Embedding API），分数只代表链路跑通；接上 API 后重跑本脚本再定论。")
        if args.calibrate:
            print()
            print("阈值标定（D 组，网格搜索）：")
            for row in calibrate(corpus, cases):
                print(
                    f"  BM25_HALF={row['bm25_half']:.1f} threshold={row['threshold']:.2f} → "
                    f"Recall@5={row['recall_at_5']:.3f} MRR={row['mrr']:.3f} 拒答={row['no_answer_refusal']:.3f}"
                )
        if args.json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
    finally:
        corpus.close()
        if temp_dir is not None:
            import shutil  # noqa: PLC0415 - 只在清理临时目录时用

            shutil.rmtree(temp_dir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
