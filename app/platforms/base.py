"""平台抽象基类。三范式：search / detail / creator。"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import List

from playwright.async_api import Page

from app.models import CrawlResult


class BasePlatform(ABC):
    name: str

    @abstractmethod
    async def check_login(self, page: Page) -> bool: ...

    @abstractmethod
    async def search(self, page: Page, keyword: str, limit: int, page_no: int,
                     with_comments: bool, comment_limit: int) -> CrawlResult: ...

    @abstractmethod
    async def detail(self, page: Page, urls: List[str],
                     with_comments: bool, comment_limit: int) -> CrawlResult: ...

    @abstractmethod
    async def creator(self, page: Page, user_id: str, limit: int,
                      with_comments: bool, comment_limit: int) -> CrawlResult: ...
