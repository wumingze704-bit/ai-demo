"""一键入库示例文档（T1-06；契约：S1-rag.md §4.4 离线步骤 1–7；S2-infra.md §4.10 入库幂等）。

用法（在 `backend/` 目录执行）：
    python -m app.scripts.ingest_docs                          # 默认入库 backend/data/seed/*.xlsx（4 份）
    python -m app.scripts.ingest_docs --formats xlsx,pdf       # xlsx + pdf 都入库（演示 pdfplumber 与页码 citation）
    python -m app.scripts.ingest_docs --db <path> --qdrant-path <dir> --seed-dir <dir>

说明：
- **默认只入库 xlsx**：与 seed_data 里 `financial_metrics.source_doc_id` 指向 xlsx 的口径一致，
  避免同一份内容以 xlsx/pdf 两种格式重复入库造成检索重复召回；需要验证 pdf 链路时用 `--formats xlsx,pdf`；
- **幂等**：同一批文件重复执行 → `skipped_duplicate=True`（task_id 已存在，S2-infra.md §4.10）；
  修改文件内容后重跑 → `version+1`，旧版本 documents.status='inactive' / rag_documents.active=0 / Qdrant active=false；
- 先跑 `python app/scripts/seed_data.py` 生成样例（它会重建 seed.sqlite，清空 rag_documents / ingest_tasks），再跑本脚本；
- 无 `.env` 时走 local 模式：Qdrant 用 `QDRANT_PATH`（默认 `backend/data/qdrant`），Embedding 走本地哈希兜底（degraded 标注）。
"""

from __future__ import annotations

import argparse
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
DEFAULT_SEED_DIR = BACKEND_DIR / "data" / "seed"

# 样例文件名约定（seed_data 生成）：{6位代码}_{报告期}_report.{xlsx|pdf}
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


def main(argv: Sequence[str] | None = None) -> int:
    """CLI：入库并打印摘要；任何文件 failed 返回非 0 退出码（便于脚本/CI 判断）。"""
    parser = argparse.ArgumentParser(description="一键入库示例文档（mock 数据，非真实财报）")
    parser.add_argument("--seed-dir", default=None, help="样例目录（默认 backend/data/seed）")
    parser.add_argument("--db", default=None, help="SQLite 路径（默认 SQLITE_PATH / backend/data/seed.sqlite）")
    parser.add_argument("--qdrant-path", default=None, help="Qdrant local 目录（默认按 QDRANT_PATH）")
    parser.add_argument("--formats", default="xlsx", help="入库格式，逗号分隔：xlsx / xlsx,pdf（默认 xlsx）")
    args = parser.parse_args(argv)

    formats = tuple(part.strip() for part in args.formats.split(",") if part.strip())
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
