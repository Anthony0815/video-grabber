"""轻量爬虫内核：持久化队列(frontier)、中间件管线、下载后管线、统计收集器。

设计参考：
- Scrapy 的 scheduler / downloader middlewares / item pipelines / stats collector
- Crawlee 的 RequestQueue（去重 + 重试退避 + 租约恢复）
- Colly 的 domain limiter（按域名并发与延迟）
- yt-dlp 的 extractor 插件机制（B站 PCDN / 抖音签名请求的钩子）
"""

from .db import Store
from .frontier import Frontier
from .middlewares import (
    MiddlewareChain,
    UserAgentMiddleware,
    ProxyMiddleware,
    ThrottleMiddleware,
    RetryMiddleware,
    RefererMiddleware,
    CircuitBreaker,
    classify_site,
)
from .pipeline import DownloadPipeline
from .stats import StatsCollector

__all__ = [
    "Store",
    "Frontier",
    "MiddlewareChain",
    "UserAgentMiddleware",
    "ProxyMiddleware",
    "ThrottleMiddleware",
    "RetryMiddleware",
    "RefererMiddleware",
    "CircuitBreaker",
    "classify_site",
    "DownloadPipeline",
    "StatsCollector",
]
