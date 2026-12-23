"""外部数据适配层 `market_data/`（T1-09；契约：S1-rag.md §3.2、contracts.md §5.3、红线 13）。

红线 13 的落点：**外部数据接口只能经本适配层访问**——每个源单独限流 / 超时 / 退避重试 / 熔断，
返回值先过 Pydantic 校验与字段归一（`models.py` + `normalize.py`）再交给业务层；
`MARKET_DATA_PROVIDER=fixture` 时回放 `FIXTURE_DIR` 的录制数据，完全不发外部请求。
"""

from app.market_data.models import (
    FilingMeta,
    NewsItem,
    Quote,
    RawStatementItem,
    StockInfo,
)

__all__ = ["FilingMeta", "NewsItem", "Quote", "RawStatementItem", "StockInfo"]
