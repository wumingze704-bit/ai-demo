"""BM25 关键词索引（契约：S1-rag.md §4.4 离线步骤 6 / 在线步骤 3；S0-foundation.md §1.2）。

- 语料来源：`rag_documents`（active=1）+ `documents`（status='active'）关联，经 `sqlite_db.fetch_active_chunks` 只读读取；
- 实现：`rank_bm25.BM25Plus`（本地内存索引；检索时按需重建）；可选 ES 作为生产替代（文档已说明）；
  **为什么用 BM25Plus 而不是 BM25Okapi**：Demo 语料很小且结构高度相似（4 家公司×期 × 3 chunk），
  Okapi 的 IDF = log((N - df + 0.5)/(df + 0.5)) 在“词出现在过半文档”时为负，小语料下 average_idf 也为负，
  负 IDF 直接被替换成负数 → 相关查询分数变成 0/负，召回丢失（实测 BM25Okapi 对“现金流/研发费用”查询全 0）；
  BM25Plus 用 log((N+1)/df) 恒为正，并带 delta 平滑，适合这种小语料；
- 中文分词：**英文/数字词 + 中文相邻二元组**（不引入 jieba，召回优先；配合 Rerank 提精度）；
- 在线接口：`get_top_n(search_query, n=20, stock_code=?, report_period=?)`（S1-rag.md §4.4 在线步骤 3）；
  filter 语义：先对全量打分，再按 stock_code / report_period 过滤（与 DI-001 口径一致：槽位有值才过滤）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from rank_bm25 import BM25Plus

from app.db import sqlite_db

# 英文/数字词（保留小数点、百分号、下划线，便于匹配 "2026q3" / "85.0%" / "debt_ratio"）
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_.%]*")
# 中文连续串（用于切单字与二元组）
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


def tokenize_zh(text: str) -> list[str]:
    """中文友好分词：英文/数字词原样；中文连续串产出**相邻二元组**（单字串保留单字）。

    例："宁德时代 2026Q3 资产负债率" → ["2026q3", "宁德","德时","时代","资产","产负","负债","债率"]
    为什么二元组而不是单字：无 jieba 依赖，能覆盖“营业收入/资产负债率”这类词典外组合；
    若加入单字，噪声查询（如“今天天气怎么样”里的“样”命中“样例”）也会产生 BM25 分数 → 误召回。
    """
    lowered = text.lower()
    tokens = _ASCII_TOKEN_RE.findall(lowered)
    for run in _CJK_RUN_RE.findall(lowered):
        if len(run) == 1:
            tokens.append(run)  # 单字查询/单字词保留
        else:
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))  # 二元组
    return tokens


@dataclass(frozen=True)
class Bm25Doc:
    """BM25 语料中的一条 chunk（字段与 rag_documents + documents 关联结果对齐，contracts.md §5.1）。"""

    chunk_id: str
    doc_id: str
    text: str
    stock_code: str | None
    report_period: str | None
    section: str | None
    page: int | None
    source_file: str | None
    source_url: str | None = None
    suspicious: bool = False
    owner_user_id: str | None = None


class BM25Index:
    """内存 BM25 索引（构建一次、多次查询；语料为空时安全返回空结果）。"""

    def __init__(self, docs: Sequence[Bm25Doc]) -> None:
        self.docs: list[Bm25Doc] = list(docs)
        # 语料分词：与查询分词同一套 tokenize_zh（保证词面匹配口径一致）
        self._corpus: list[list[str]] = [tokenize_zh(doc.text) for doc in self.docs]
        # 空语料不构建 BM25Plus（其内部会除零）；get_top_n 直接返回空
        self._bm25: BM25Plus | None = BM25Plus(self._corpus) if self._corpus else None

    @classmethod
    def from_sqlite(
        cls,
        db_path: Path | str | None = None,
        *,
        stock_code: str | None = None,
        report_period: str | None = None,
        owner_user_id: str | None = None,
    ) -> "BM25Index":
        """从 SQLite 只读重建索引（只含 active chunk；按股票代码 / 报告期 / 归属过滤语料）。

        `owner_user_id`：红线 9 / S1-rag.md §4.4 在线步骤 2——只装「公共文档或本人上传」的 chunk；
        不给（None）时只装公共文档（不能把别人的私有文档装进检索语料）。
        """
        rows = sqlite_db.fetch_active_chunks(
            db_path=db_path,
            stock_code=stock_code,
            report_period=report_period,
            owner_user_id=owner_user_id,
        )
        docs = [
            Bm25Doc(
                chunk_id=str(row["chunk_id"]),
                doc_id=str(row["doc_id"]),
                text=str(row["chunk_text"]),
                stock_code=row.get("stock_code"),
                report_period=row.get("report_period"),
                section=row.get("section"),
                page=row.get("page"),
                source_file=row.get("source_file"),
                source_url=row.get("source_url"),
                suspicious=bool(row.get("suspicious")),
                owner_user_id=row.get("owner_user_id"),
            )
            for row in rows
        ]
        return cls(docs)

    def __len__(self) -> int:
        return len(self.docs)

    def get_top_n(
        self,
        query: str,
        n: int = 20,
        *,
        stock_code: str | None = None,
        report_period: str | None = None,
    ) -> list[tuple[Bm25Doc, float]]:
        """关键词检索 Top-N（S1-rag.md §4.4 在线步骤 3：`get_top_n(search_query, 20)`）。

        - 查询为空 / 语料为空 → 返回 `[]`；
        - 只保留分数 > 0 的命中（无词面重合的不召回，避免噪声进 RRF）；
        - `stock_code` / `report_period` 有值才过滤（DI-001 口径：槽位有值必带，缺省不强行过滤）。
        """
        if self._bm25 is None or n <= 0:
            return []
        query_tokens = tokenize_zh(query)
        if not query_tokens:
            return []
        scores = self._bm25.get_scores(query_tokens)
        ranked: list[tuple[Bm25Doc, float]] = []
        for doc, raw_score in zip(self.docs, scores):
            score = float(raw_score)
            if score <= 0.0:
                continue
            if stock_code and doc.stock_code != stock_code:
                continue
            if report_period and doc.report_period != report_period:
                continue
            ranked.append((doc, score))
        ranked.sort(key=lambda item: item[1], reverse=True)
        return ranked[:n]
