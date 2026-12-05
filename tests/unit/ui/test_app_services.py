"""页面级共享 Flet 服务（Clipboard / FilePicker / UrlLauncher）单测。"""

from __future__ import annotations

from collections.abc import Iterator

import flet as ft
import pytest
from flet.controls.context import _context_page

from tests.unit.ui.component_renderer import FakePage
from ui.app_services import get_app_services, reset_app_services_for_test

pytestmark = pytest.mark.unit


@pytest.fixture
def page() -> Iterator[FakePage]:
    fake = FakePage()
    token = _context_page.set(fake)
    yield fake
    _context_page.reset(token)


def test_returns_none_outside_page_context() -> None:
    assert get_app_services() is None


def test_reuses_one_instance_per_page_and_registers_once(page: FakePage) -> None:
    first = get_app_services()
    second = get_app_services()

    assert first is not None
    assert first is second
    assert isinstance(first.clipboard, ft.Clipboard)
    assert isinstance(first.file_picker, ft.FilePicker)
    assert isinstance(first.url_launcher, ft.UrlLauncher)

    for service_type in (ft.Clipboard, ft.FilePicker, ft.UrlLauncher):
        assert len([s for s in page.services if isinstance(s, service_type)]) == 1


def test_services_are_isolated_per_page() -> None:
    page_a = FakePage()
    page_b = FakePage()
    token = _context_page.set(page_a)
    try:
        services_a = get_app_services()
    finally:
        _context_page.reset(token)

    token = _context_page.set(page_b)
    try:
        services_b = get_app_services()
    finally:
        _context_page.reset(token)

    assert services_a is not None and services_b is not None
    assert services_a is not services_b
    assert services_a.clipboard is not services_b.clipboard


def test_reset_clears_cached_services(page: FakePage) -> None:
    first = get_app_services()
    reset_app_services_for_test()
    second = get_app_services()

    assert first is not None and second is not None
    assert first is not second
