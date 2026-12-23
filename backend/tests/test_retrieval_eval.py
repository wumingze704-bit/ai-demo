"""T1-13 验证：检索评测与消融（`app.evals.retrieval_eval`）。

契约：`S1-rag.md §3.6`（20 条用例覆盖数字 / 定性 / 精确词 / 无答案四类；A–D 四组消融；Recall@5、MRR、无答案拒答率）。
用例只用 fixture 语料（不联网）；这里的断言偏“结构 + 合理性”，具体分数看 `README` 的消融表（环境/维度不同会浮动）。
"""

from __future__ import annotations

import pytest

from app.evals import retrieval_eval as ev


@pytest.fixture(scope="module")
def eval_state(tmp_path_factory: pytest.TempPathFactory):
    """建一次 fixture 语料 + 用例，跑一次四组消融（模块级复用，避免每个用例重复建索引）。"""
    workdir = tmp_path_factory.mktemp("retrieval_eval")
    corpus = ev.build_corpus(workdir)
    try:
        cases = ev.load_cases()
        summary = ev.run_eval(corpus, cases)
        yield corpus, cases, summary
    finally:
        corpus.close()


def test_cases_file_covers_four_categories_with_20_cases(eval_state) -> None:
    """用例文件：20 条；四类都有；可答题目的金标 chunk 非空、无答案类的金标为空。"""
    _, cases, _ = eval_state
    assert len(cases) == 20
    categories = {case["category"] for case in cases}
    assert categories == {"numeric", "qualitative", "exact", "no_answer"}
    for case in cases:
        assert case["query"] and isinstance(case["slots"], dict)
        if case["category"] == "no_answer":
            assert case["relevant_chunk_ids"] == []
        else:
            assert case["relevant_chunk_ids"], case["case_id"]


def test_cases_are_regenerable_from_fixture_corpus(eval_state) -> None:
    """`generate_cases()` 能在 fixture 语料上确定性重现用例里的 `relevant_chunk_ids`（语料 / 用例不失配）。"""
    corpus, cases, _ = eval_state
    regenerated = ev.generate_cases(corpus)
    assert [c["case_id"] for c in regenerated] == [c["case_id"] for c in cases]
    assert [sorted(c["relevant_chunk_ids"]) for c in regenerated] == [
        sorted(c["relevant_chunk_ids"]) for c in cases
    ]


def test_ablation_groups_produce_metrics_and_table(eval_state) -> None:
    """四组都能跑出指标；BM25（A）在这套 fixture 语料上是主力，D 组有分但受本地哈希向量噪声影响。"""
    _, _, summary = eval_state
    assert set(summary) == set(ev.GROUPS)
    for group in ev.GROUPS:
        item = summary[group]
        assert item["answerable"] == 16 and item["no_answer"] == 4
        assert 0.0 <= item["recall_at_5"] <= 1.0
        assert 0.0 <= item["mrr"] <= 1.0
        assert 0.0 <= item["no_answer_refusal"] <= 1.0
    assert summary["A_bm25"]["recall_at_5"] >= 0.8
    assert summary["D_rerank"]["recall_at_5"] > 0.0
    table = ev.format_table(summary)
    assert table.count("\n") == 5  # 表头 2 行 + 4 组
    for group in ("A", "B", "C", "D"):
        assert f"| {group} |" in table
