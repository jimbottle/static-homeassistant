"""The timeout mark the stream tests rely on to fail, not hang, when a stream sends nothing.

conftest.py gives the mark its meaning. It came from pytest-timeout until
the harness changed and that went with it, after which the mark did nothing.
"""

from __future__ import annotations

import time

import pytest


@pytest.mark.timeout(0.2)
async def test_a_test_still_running_past_its_timeout_is_failed() -> None:
    with pytest.raises(pytest.fail.Exception, match=r"still running after 0\.2 s"):
        # Blocking on purpose: the alarm interrupts it, as it would a wait that never ends.
        time.sleep(5)
