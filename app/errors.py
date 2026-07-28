"""风控与运行时异常。判定依据是 API 响应码，不是页面文本匹配。"""
from __future__ import annotations


class CrawlerError(RuntimeError):
    """所有 sidecar 异常的基类。"""
    http_status = 502
    code = "crawl_error"


class BrowserUnavailableError(CrawlerError):
    """连不上 CDP，或默认 context 不存在。"""
    http_status = 503
    code = "browser_unavailable"


class LoginExpiredError(CrawlerError):
    """平台登录态失效，需要用户本人重新登录。"""
    http_status = 401
    code = "login_expired"


class IPBlockError(CrawlerError):
    """被平台判定为异常流量。"""
    http_status = 429
    code = "ip_blocked"


class RateLimitError(CrawlerError):
    """触发限流，退避后可重试。"""
    http_status = 429
    code = "rate_limited"
