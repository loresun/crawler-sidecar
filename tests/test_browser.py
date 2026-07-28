import pytest

from app.browser import _pick_context
from app.errors import BrowserUnavailableError


class _FakeBrowser:
    def __init__(self, contexts):
        self.contexts = contexts


def test_pick_context_returns_first_existing_context():
    """必须复用默认 context —— 它才带用户登录态。"""
    sentinel = object()
    assert _pick_context(_FakeBrowser([sentinel, object()])) is sentinel


def test_pick_context_raises_when_no_context():
    with pytest.raises(BrowserUnavailableError):
        _pick_context(_FakeBrowser([]))
