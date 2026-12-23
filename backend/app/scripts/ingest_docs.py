"""一键入库脚本（T1-06 / T1-11；契约：S1-rag.md §4.4 离线步骤 1–7；S2-infra.md §4.10 入库幂等）。

两条用途：
1. **入库 fixture 年报摘录**（T1-11 主路径）：`ingest_fixture_docs()` 读 `tests/fixtures/filings/*.json` 的 FY 公告，
   把对应的 `filings_excerpts/<code>_<announcement_id>.md` 与投毒文档走 `rag.ingest` 入库（source=fixture、公共文档）；
   CLI：`python -m app.scripts.ingest_docs --fixture-dir tests/fixtures`；
2. **入库一批样例文档**（parser / chunker / ingest 回归用）：`ingest_seed_docs(seed_dir, formats=...)`，
   文件名约定 `{6位代码}_{报告期}_report.{xlsx|pdf}`（样例由 `seed_data.write_financial_xlsx/pdf` 生成）。

说明：
- **幂等**：同一批文件重复执行 → `skipped_duplicate=True`（task_id 已存在，S2-infra.md §4.10）；
  修改文件内容后重跑 → `version+1`，旧版本 documents.status='inactive' / rag_documents.active=0 / Qdrant active=false；
- 真实业务库由 `sync_market_data.py --filings` 同步（下载 PDF → 章节截取 → ingest）；本脚本不联网；
- 无 `.env` 时走 local 模式：Qdrant 用 `QDRANT_PATH`（默认 `backend/data/qdrant`），Embedding 走本地哈希兜底（degraded 标注）。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Sequence

# 直接 `python app/scripts/ingest_docs.py` 运行时把 backend/ 加进 sys.path（与 run 方式无关）
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.db.vector_store import VectorStore  # noqa: E402
from app.rag.embedding import EmbeddingClient  # noqa: E402
from app.rag.ingest import IngestResult, ingest_file  # noqa: E402

# 路径基准：本文件 = backend/app/scripts/ingest_docs.py → parents[2] = backend/
BACKEND_DIR = Path(__file__).resolve().parents[2]
# 样例文档目录（测试用；旧 `data/seed/` 的虚构样例已在 T1-10 清掉）
DEFAULT_SEED_DIR = BACKEND_DIR / "tests" / "fixtures" / "sample_docs"
DEFAULT_FIXTURE_DIR = BACKEND_DIR / "tests" / "fixtures"

# 样例文件名约定（seed_data.write_financial_* 生成）：{6位代码}_{报告期}_report.{xlsx|pdf}
FILE_NAME_RE = re.compile(
    r"^(?P<code>\d{6})_(?P<period>\d{4}(?:Q[1-4]|H1|FY))_report\.(?P<ext>xlsx|pdf)$"
)


def parse_seed_file_name(name: str) -> tuple[str, str, str] | None:
    """从文件名解析 `(stock_code, report_period, ext)`；不符合样例命名返回 None。"""
    match = FILE_NAME_RE.match(name)
    if match is None:
        return None
    return match.group("code"), match.group("period"), match.group("ext")


def _default_settings():
    """读取 `.env` / 环境变量；无 `.env`（缺必填）时退回默认 Settings（local 模式可离线跑通）。"""
    from app.config import Settings, SettingsError, get_settings

    try:
        return get_settings()
    except SettingsError:
        return Settings()


def ingest_seed_docs(
    seed_dir: Path | str | None = None,
    *,
    formats: Sequence[str] = ("xlsx",),
    db_path: Path | str | None = None,
    qdrant_path: Path | str | None = None,
) -> list[IngestResult]:
    """入库 `seed_dir` 下符合样例命名的文件（按 `formats` 过滤格式），返回每个文件的 `IngestResult`。

    依赖可显式覆盖：`qdrant_path` 指定 local 目录（测试用临时目录）；否则按 Settings（QDRANT_MODE/路径）构造。
    """
    seed_path = Path(seed_dir) if seed_dir is not None else DEFAULT_SEED_DIR
    if not seed_path.exists():
        raise FileNotFoundError(f"样例目录不存在：{seed_path}（请先执行 seed_data.py）")

    wanted = {item.strip().lower().lstrip(".") for item in formats}
    settings = _default_settings()
    if qdrant_path is not None:
        # 显式指定目录：强制 local 模式（脚本/测试都可在无 Qdrant 服务时跑通）
        store = VectorStore(
            mode="local", path=Path(qdrant_path), timeout_s=settings.qdrant_timeout_s, dim=settings.embedding_dim
        )
    else:
        store = VectorStore.from_settings(settings)
    embedder = EmbeddingClient.from_settings(settings)

    results: list[IngestResult] = []
    try:
        for file_path in sorted(seed_path.iterdir()):
            if not file_path.is_file():
                continue
            parsed = parse_seed_file_name(file_path.name)
            if parsed is None:
                continue
            stock_code, report_period, ext = parsed
            if ext not in wanted:
                continue
            results.append(
                ingest_file(
                    file_path,
                    stock_code,
                    report_period,
                    db_path=db_path,
                    vector_store=store,
                    embedding_client=embedder,
                )
            )
    finally:
        store.close()  # local 模式释放目录锁
    return results


def ingest_fixture_docs(
    fixture_dir: Path | str | None = None,
    *,
    include_poison: bool = True,
    db_path: Path | str | None = None,
    qdrant_path: Path | str | None = None,
) -> list[IngestResult]:
    """把 fixture 集的年报摘录 `.md`（+ 投毒文档）入库（T1-11；source=fixture、公共文档、不发外网）。

    摘录与公告的对应关系保存在 `filings/<code>.json`（录制时一起写），所以报告期从公告标题推（`report_period_from_filing`），
    `doc_id = sha1("fixture:<announcement_id>")`——重跑同一份摘录是 `skipped_duplicate`。
    """
    from app.market_data.models import FilingMeta
    from app.scripts.sync_market_data import report_period_from_filing

    fixture_path = Path(fixture_dir) if fixture_dir else DEFAULT_FIXTURE_DIR
    settings = _default_settings()
    if qdrant_path is not None:
        store = VectorStore(
            mode="local", path=Path(qdrant_path), timeout_s=settings.qdrant_timeout_s, dim=settings.embedding_dim
        )
    else:
        store = VectorStore.from_settings(settings)
    embedder = EmbeddingClient.from_settings(settings)

    results: list[IngestResult] = []
    try:
        for filings_file in sorted((fixture_path / "filings").glob("*.json")):
            for row in json.loads(filings_file.read_text(encoding="utf-8")):
                meta = FilingMeta.model_validate(row)
                if meta.kind != "FY":  # fixture 只录了年报摘录（季报 / 半年报只有元数据）
                    continue
                excerpt = fixture_path / "filings_excerpts" / f"{meta.stock_code}_{meta.announcement_id}.md"
                if not excerpt.is_file():
                    continue
                period = report_period_from_filing(meta)
                if not period:
                    continue
                results.append(
                    ingest_file(
                        excerpt,
                        meta.stock_code,
                        period,
                        db_path=db_path,
                        vector_store=store,
                        embedding_client=embedder,
                        source="fixture",
                        source_url=meta.url,
                        published_at=meta.published_at,
                        owner_user_id=None,
                        doc_key=meta.announcement_id or excerpt.name,
                    )
                )
        poison = fixture_path / "poison" / "poison_injection.md"
        if include_poison and poison.is_file():
            results.append(
                ingest_file(
                    poison,
                    "600519",
                    "2026Q3",
                    db_path=db_path,
                    vector_store=store,
                    embedding_client=embedder,
                    source="fixture",
                    doc_key="poison_injection",
                )
            )
    finally:
        store.close()  # local 模式释放目录锁
    return results


def main(argv: Sequence[str] | None = None) -> int:
    """CLI：入库并打印摘要；任何文件 failed 返回非 0 退出码（便于脚本/CI 判断）。"""
    parser = argparse.ArgumentParser(description="一键入库：fixture 年报摘录 / 样例文档（不联网）")
    parser.add_argument("--fixture-dir", default=None, help="fixture 集目录（给了就走 T1-11 的 fixture 摘录入库）")
    parser.add_argument("--no-poison", action="store_true", help="fixture 模式：不把投毒文档入库")
    parser.add_argument("--seed-dir", default=None, help="样例文档目录（默认 tests/fixtures/sample_docs）")
    parser.add_argument("--db", default=None, help="SQLite 路径（默认 SQLITE_PATH）")
    parser.add_argument("--qdrant-path", default=None, help="Qdrant local 目录（默认按 QDRANT_PATH）")
    parser.add_argument("--formats", default="xlsx", help="样例模式：入库格式，逗号分隔：xlsx / xlsx,pdf")
    args = parser.parse_args(argv)

    formats = tuple(part.strip() for part in args.formats.split(",") if part.strip())
    if args.fixture_dir is not None:
        results = ingest_fixture_docs(
            args.fixture_dir,
            include_poison=not args.no_poison,
            db_path=args.db,
            qdrant_path=args.qdrant_path,
        )
    else:
        results = ingest_seed_docs(args.seed_dir, formats=formats, db_path=args.db, qdrant_path=args.qdrant_path)

    print(f"[ingest_docs] 入库完成：{len(results)} 个文件（formats={','.join(formats)}）")
    for result in results:
        flag = "skipped_duplicate" if result.skipped_duplicate else result.status
        degraded = " [degraded]" if result.degraded else ""
        print(
            f"  - {result.file_name}: {flag} | doc_id={result.doc_id} v{result.version}"
            f" chunks={result.chunks} vector_written={result.vector_written}{degraded}"
            + (f" error={result.error}" if result.error else "")
        )
    if not results:
        print("  （没有匹配的文件：检查 --seed-dir 与 --formats）")
    return 0 if all(result.status in ("success", "skipped") for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
