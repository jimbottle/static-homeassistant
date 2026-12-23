"""Shared setup for the tests that run inside the Home Assistant test harness.

Nothing here reaches the network: every request is answered by the harness's
mock, from the saved schedule fixture.

It also gives `pytest.mark.timeout(seconds)` its meaning: a marked test still
running after that long fails where it is stuck, and the run goes on. The
stream tests wait on sound that may never come, and without it one would
hold the whole run until CI cancelled the job. The mark used to come from
pytest-timeout, which arrived with the community harness and left with it.
"""

from __future__ import annotations

import signal
from collections.abc import Generator
from pathlib import Path
from types import FrameType

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

from custom_components.static_radio.const import DOMAIN, TITLE

SCHEDULE_FIXTURE = Path(__file__).resolve().parent.parent / "fixtures/schedule-wear.2026-11-11.json"
SCHEDULE_WITH_LINKS_FIXTURE = SCHEDULE_FIXTURE.with_name("schedule-wear.2026-11-12.json")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "timeout(seconds): fail the test if it runs longer")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Generator[None, object, object]:
    """Run a test marked timeout(seconds) with an alarm set for that long."""
    marker = item.get_closest_marker("timeout")
    if marker is None:
        return (yield)
    seconds = float(marker.args[0])

    def expired(_signum: int, _frame: FrameType | None) -> None:
        pytest.fail(f"still running after {seconds:g} s")

    before = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        return (yield)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations: None) -> None:
    """Let the harness load integrations from custom_components/."""


@pytest.fixture
def schedule_text() -> str:
    return SCHEDULE_FIXTURE.read_text(encoding="utf-8")


@pytest.fixture
def schedule_text_with_links() -> str:
    """The first day's schedule that carried Support links (supportUrl) itself."""
    return SCHEDULE_WITH_LINKS_FIXTURE.read_text(encoding="utf-8")


@pytest.fixture
def entry(hass: HomeAssistant) -> MockConfigEntry:
    config_entry = MockConfigEntry(domain=DOMAIN, title=TITLE, data={})
    config_entry.add_to_hass(hass)
    return config_entry
