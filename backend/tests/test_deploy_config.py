"""T1-02 验证：Qdrant 部署文件（compose + production.yaml）语法 / 占位符 / 内存与量化配置。

对应 DoD（TASKS.md T1-02）：文件无真实 IP / 密钥；`docker compose config` 语法可通过。
契约：01-architecture.md §1.3、15-api-sse-env.md §八、16-redlines.md 红线 1。
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

# tests/ 的上一层 = backend/；deploy/ 在仓库根（backend 的上一层）
REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = REPO_ROOT / "deploy" / "docker-compose.qdrant.yml"
PRODUCTION_FILE = REPO_ROOT / "deploy" / "qdrant" / "production.yaml"
# 真实公网 IPv4（排除 127.0.0.1 回环与 0.0.0.0 通配）：红线 1 不允许把真实服务器 IP 写进仓库
_PUBLIC_IP_RE = re.compile(r"\b(?!127\.0\.0\.1\b)(?!0\.0\.0\.0\b)(?:\d{1,3}\.){3}\d{1,3}\b")


def test_compose_is_valid_and_follows_redline1() -> None:
    """compose 可被 YAML 解析；固定镜像版本、mem_limit 1536m、API Key 来自环境变量、端口只绑回环。"""
    text = COMPOSE_FILE.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    qdrant = data["services"]["qdrant"]

    # 固定版本号，不用 latest（01 §1.3）
    assert qdrant["image"].startswith("qdrant/qdrant:")
    assert not qdrant["image"].endswith(":latest")
    # mem_limit: 1536m（PyYAML 会把 1536m 解析成字符串 "1536m"）
    assert str(qdrant["mem_limit"]).lower() == "1536m"
    # 密钥只来自环境变量占位符（红线 1）
    assert qdrant["environment"]["QDRANT__SERVICE__API_KEY"] == "${QDRANT_API_KEY}"
    # 端口只绑定 127.0.0.1（不裸暴露公网）
    for port in qdrant["ports"]:
        assert str(port).startswith("127.0.0.1:")
    # 数据卷使用占位符变量
    assert any("${QDRANT_DATA_DIR" in str(v) for v in qdrant["volumes"])
    # 全文不出现真实公网 IP / 明文 key
    assert not _PUBLIC_IP_RE.search(text)
    assert "sk-" not in text


def test_production_yaml_has_scalar_int8_quantization() -> None:
    """production.yaml：int8 标量量化 + 关闭遥测；不写密钥（红线 1）。"""
    text = PRODUCTION_FILE.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    scalar = data["quantization"]["scalar"]
    assert scalar["type"] == "int8"
    assert scalar["always_ram"] is True
    assert data["telemetry_disabled"] is True
    assert data["service"]["http_port"] == 6333
    # 配置中不得出现 api_key 明文字段
    assert "api_key" not in data["service"]
    assert not _PUBLIC_IP_RE.search(text)
