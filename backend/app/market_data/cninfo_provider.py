"""`CninfoProvider`：巨潮资讯定期报告（T1-11；S1-rag.md §3.4、红线 13）。

- 公告列表：巨潮官方查询接口 `hisAnnouncement/query`（一次返回 `adjunctUrl`，PDF 相对路径）；
  按标题关键词归类 `FY / H1 / Q1 / Q3`（见 `normalize.filing_kind`）；
- 下载：`static.cninfo.com.cn` + `adjunctUrl` 直接取 PDF，超时用 `FILINGS_DOWNLOAD_TIMEOUT_S`（单独配置，
  **不在请求路径上**，只由同步脚本调用）；
- 列表查询走 `SourceGuard`（限流 / 超时 / 重试 / 熔断）；下载只做超时（大文件不适合快重试）。

说明：巨潮接口 / 字段可能调整；拿不到 `adjunctUrl` 时抛 `MarketDataError`，由同步脚本记为部分失败（不中断其它股票）。
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from app.market_data.models import FilingMeta
from app.market_data.normalize import filing_kind
from app.market_data.throttle import MarketDataError, SourceGuard, get_guard

logger = logging.getLogger(__name__)

# 巨潮接口（官方披露平台的公告查询 + PDF 静态域名）
_QUERY_API = "http://www.cninfo.com.cn/new/hisAnnouncement/query"
_PDF_CDN = "http://static.cninfo.com.cn/"
_DETAIL_URL = (
    "http://www.cninfo.com.cn/new/disclosure/detail?stockCode={code}"
    "&announcementId={announcement_id}&orgId={org_id}&announcementTime={published}"
)
# 定期报告分类（年报 / 半年报 / 一季报 / 三季报）——只查这四类，避免混进临时公告
_CATEGORY = "category_ndbg_szsh;category_bndbg_szsh;category_yjdbg_szsh;category_sjdbg_szsh;"
# orgId 查询（巨潮的 orgId 不规则：工行 jjxt0000019、宁德时代 GD165627，必须查不能拼）
_TOP_SEARCH_API = "http://www.cninfo.com.cn/new/information/topSearch/query"


def _org_id(code: str) -> str:
    """6 位代码 → 兜底 orgId（沪 `gssh0` + 代码，深 `gssz0` + 代码）。

    **注意**：真实 orgId 并不规则（工行 = `jjxt0000019`、宁德时代 = `GD165627`），
    所以 `list_filings` 会先用 topSearch 查真实 orgId，这里只是查不到时的兜底。
    """
    if code.startswith("6"):
        return f"gssh0{code}"
    if code.startswith(("0", "3")):
        return f"gssz0{code}"
    return ""


def _epoch_ms_to_date(raw: Any) -> str:
    """巨潮 `announcementTime` 是毫秒时间戳 → `YYYY-MM-DD`（按 UTC 取日期，与巨潮页面一致）。"""
    try:
        seconds = float(raw) / 1000.0
    except (TypeError, ValueError):
        return ""
    return datetime.fromtimestamp(seconds, tz=timezone.utc).date().isoformat()


class CninfoProvider:
    """定期报告数据源（巨潮资讯）；`FilingProvider` 实现。"""

    name = "cninfo"

    def __init__(
        self,
        *,
        guard: SourceGuard | None = None,
        download_timeout_s: float = 60.0,
        http_get: Any = None,
        http_post: Any = None,
    ) -> None:
        """`guard`：列表查询的出站闸门；`http_get(url, timeout)` / `http_post(url, data, timeout)` 可注入（单测不联网）。"""
        self._guard = guard
        self.download_timeout_s = float(download_timeout_s)
        self._http_get = http_get
        self._http_post = http_post
        # orgId 缓存（code → orgId）：同一进程里一只股票只查一次
        self._org_ids: dict[str, str] = {}

    # ---- 内部工具 ----
    def _guard_or_default(self) -> SourceGuard:
        """列表查询的 guard（缺省用注册表里的 `cninfo:filings`）。"""
        if self._guard is None:
            self._guard = get_guard("cninfo:filings")
        return self._guard

    def _get(self, url: str) -> Any:
        """HTTP GET（默认 httpx；测试可注入）。返回响应对象，由调用方读 text / content。"""
        if self._http_get is not None:
            return self._http_get(url, self.download_timeout_s)
        import httpx  # noqa: PLC0415

        headers = {"User-Agent": "Mozilla/5.0 (stock-agent-demo; educational use)"}
        return httpx.get(url, timeout=self.download_timeout_s, follow_redirects=True, headers=headers)

    def _resolve_org_id(self, code: str) -> str:
        """查巨潮 orgId（topSearch 接口；查不到时退回 `_org_id` 的规则兜底）。"""
        cached = self._org_ids.get(code)
        if cached:
            return cached
        guard = self._guard_or_default()
        try:
            raw = guard.call(self._post_form, _TOP_SEARCH_API, {"keyWord": code, "maxNum": "10"})
        except Exception as exc:  # noqa: BLE001 - 查不到就用规则兜底（不阻断整批同步）
            logger.warning("查 orgId 失败（用规则兜底）：%s %s", code, exc)
            return _org_id(code)
        if isinstance(raw, list):
            for item in raw:
                if str(item.get("code")) == code and item.get("orgId"):
                    self._org_ids[code] = str(item["orgId"])
                    return self._org_ids[code]
        return _org_id(code)

    # ---- FilingProvider ----
    def list_filings(self, code: str, kinds: set[str], since: date) -> list[FilingMeta]:
        """列出自 `since` 起的定期报告（走巨潮 `hisAnnouncement/query` 接口，直接拿到 PDF 相对路径）。

        为什么不用 akshare 的 `stock_zh_a_disclosure_report_cninfo`：它给的详情页是 JS 壳，
        拿不到 PDF 链接；官方 query 接口一次返回 `adjunctUrl`，下载和列表一次到位。
        """
        guard = self._guard_or_default()
        org_id = self._resolve_org_id(code)
        if not org_id:
            return []
        payload = {
            "pageNum": 1,
            "pageSize": 30,
            "column": "szse",
            "tabName": "fulltext",
            "stock": f"{code},{org_id}",
            "seDate": f"{since.strftime('%Y-%m-%d')}~{date.today().strftime('%Y-%m-%d')}",
            "searchkey": "",
            "secid": "",
            "plate": "",
            "category": _CATEGORY,
            "trade": "",
            "sortName": "",
            "sortType": "",
            "limit": "",
            "showTitle": "",
        }
        raw = guard.call(self._post_form, _QUERY_API, payload)
        items = (raw or {}).get("announcements") or [] if isinstance(raw, dict) else []
        metas: list[FilingMeta] = []
        for item in items:
            title = str(item.get("announcementTitle") or "").strip()
            kind = filing_kind(title)
            if kinds and kind not in kinds:
                continue
            announcement_id = str(item.get("announcementId") or "")
            published = _epoch_ms_to_date(item.get("announcementTime"))
            metas.append(
                FilingMeta(
                    stock_code=code,
                    title=title,
                    published_at=published,
                    kind=kind,
                    url=_DETAIL_URL.format(
                        code=code, announcement_id=announcement_id, org_id=org_id, published=published
                    ),
                    announcement_id=announcement_id,
                    adjunct_url=str(item.get("adjunctUrl") or ""),
                )
            )
        # 按公告日期倒序（同步脚本按 kind 各取最近一份）
        metas.sort(key=lambda meta: meta.published_at, reverse=True)
        return metas

    def _post_form(self, url: str, data: dict[str, str]) -> Any:
        """POST 表单（默认 httpx；测试可注入 `http_post(url, data, timeout_s)`）。巨潮查询接口要 Referer，否则返回空。

        超时用 `download_timeout_s`：查询与 PDF 下载同属“同步脚本离线路径”，不占请求路径的 3s 预算。
        """
        timeout_s = self.download_timeout_s if self.download_timeout_s > 0 else 30.0
        if self._http_post is not None:
            return self._http_post(url, data, timeout_s)
        import httpx  # noqa: PLC0415

        headers = {
            "User-Agent": "Mozilla/5.0 (stock-agent-demo; educational use)",
            "Referer": "http://www.cninfo.com.cn/new/commonUrl?url=disclosure/list/notice",
            "X-Requested-With": "XMLHttpRequest",
        }
        response = httpx.post(url, data=data, headers=headers, timeout=timeout_s)
        response.raise_for_status()
        return response.json()

    def download(self, meta: FilingMeta, dest: Path) -> Path:
        """下载公告 PDF（`static.cninfo.com.cn` + `adjunctUrl`）到 `dest`；失败抛 `MarketDataError`。"""
        if not meta.adjunct_url:
            raise MarketDataError(f"{meta.stock_code} 公告缺少 PDF 路径（adjunctUrl）：{meta.title}")
        try:
            response = self._get(_PDF_CDN + meta.adjunct_url)
            content = getattr(response, "content", b"")
            if not content:
                raise MarketDataError(f"PDF 下载为空：{meta.title}")
        except MarketDataError:
            raise
        except Exception as exc:  # noqa: BLE001 - 网络 / 超时统一转成本层异常
            raise MarketDataError(f"下载失败 {meta.stock_code} {meta.title}：{exc}") from exc
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
        return dest
