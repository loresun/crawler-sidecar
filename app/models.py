"""sidecar 对外的统一返回结构。所有平台归一化到这里。"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class Author(BaseModel):
    name: Optional[str] = None
    id: Optional[str] = None


class Item(BaseModel):
    item_key: str                       # 平台内唯一内容 ID
    url: str
    title: str = ""
    content: str = ""                   # markdown 正文
    author: Author = Field(default_factory=Author)
    published_at: Optional[str] = None  # ISO8601，取不到留 None
    stats: Dict[str, Any] = Field(default_factory=dict)


class Comment(BaseModel):
    item_key: str
    comment_id: str
    parent_id: Optional[str] = None     # None = 顶级评论
    author_name: Optional[str] = None
    author_id: Optional[str] = None
    content: str = ""
    like_count: int = 0
    published_at: Optional[str] = None


class Profile(BaseModel):
    """账号资料卡。缺失字段留 None，不填 0 假装有值。"""
    platform: str
    account_id: str
    nickname: Optional[str] = None
    avatar_url: Optional[str] = None
    description: Optional[str] = None
    follower_count: Optional[int] = None
    following_count: Optional[int] = None
    post_count: Optional[int] = None
    verified: Optional[bool] = None
    profile_url: Optional[str] = None
    extra: Dict[str, Any] = Field(default_factory=dict)


class ItemError(BaseModel):
    url: Optional[str] = None
    error: str


class CrawlResult(BaseModel):
    platform: str
    items: List[Item] = Field(default_factory=list)
    comments: List[Comment] = Field(default_factory=list)
    profile: Optional[Profile] = None   # 仅 creator 模式填充
    errors: List[ItemError] = Field(default_factory=list)
