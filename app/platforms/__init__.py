"""平台注册表 —— 加平台只改这里。"""
from __future__ import annotations

from typing import Dict

from app.platforms.base import BasePlatform
from app.platforms.tieba import Tieba
from app.platforms.weibo import Weibo
from app.platforms.zhihu import Zhihu

REGISTRY: Dict[str, BasePlatform] = {
    "weibo": Weibo(),
    "zhihu": Zhihu(),
    "tieba": Tieba(),
}
