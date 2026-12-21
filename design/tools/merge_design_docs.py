# -*- coding: utf-8 -*-
"""把 docs/*.md 按需合并为一个单文件 design.full.md（派生产物，勿手改，已 gitignore）。

运行: python design/tools/merge_design_docs.py
用途: 需要把整份设计一次性喂给 AI / 导出评审时才生成；平时以 docs/ 为唯一事实来源。
"""
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent  # design/
DOCS = BASE / "docs"
OUT = BASE / "design.full.md"

header = (
    "# 📘 系统设计规格书 v2 · 合并版（自动生成，请勿手改）\n\n"
    "> 本文件由 `design/tools/merge_design_docs.py` 从 `design/docs/*.md` 合并生成。\n"
    "> 修改请改 `docs/` 下对应文档，再重新运行本脚本；文档地图与阅读顺序见 `design/README.md`。\n"
)

parts = [header]
for f in sorted(DOCS.glob("*.md")):
    parts.append("\n\n---\n\n")
    parts.append(f.read_text(encoding="utf-8").rstrip())

OUT.write_text("".join(parts) + "\n", encoding="utf-8")
print("merged", len(list(DOCS.glob('*.md'))), "docs ->", OUT)
