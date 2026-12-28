"""Checks on Static's ground rules that can be read from the repo itself.

Static's developer guide (https://staticradio.app/developers) sets them. This
file holds the ones a reader can check without playing anything: the only
addresses the integration asks Static for, how often it may ask, the
User-Agent it names itself with, and that it credits and links Static, and says
who makes it and where questions go. The values are written out
here rather than imported, so a change to the code cannot also change the
test. The rules about audio are tested where the audio code lives.
"""

import json
from pathlib import Path

from custom_components.static_radio import api, support

REPO = Path(__file__).resolve().parent.parent
README = (REPO / "README.md").read_text(encoding="utf-8")


def test_readme_credits_and_links_static() -> None:
    assert "https://staticradio.app" in README


def test_readme_says_who_makes_it_and_where_questions_go() -> None:
    opening = " ".join(README.split("**Status:")[0].split())
    assert "made by [@jimbottle](https://github.com/jimbottle), not by Static" in opening
    assert "https://github.com/jimbottle/static-homeassistant/issues" in opening


def test_static_is_asked_only_at_its_published_addresses() -> None:
    assert api.SCHEDULE_URL == "https://data.staticradio.app/schedule-wear.json"
    assert api.COUNTS_URL == "https://staticradio.app/api/counts"


def test_requests_keep_to_the_guides_intervals() -> None:
    assert api.SCHEDULE_MIN_INTERVAL_S >= 15 * 60
    assert api.COUNTS_MIN_INTERVAL_S >= 60
    assert support.FEED_MIN_INTERVAL_S >= 24 * 3600


def test_requests_name_the_integration_and_its_version() -> None:
    assert api.request_headers("1.2.3")["User-Agent"] == "HomeAssistant-Static/1.2.3"


def test_the_integration_has_one_name_everywhere() -> None:
    for name in ("custom_components/static_radio/manifest.json", "hacs.json"):
        assert json.loads((REPO / name).read_text(encoding="utf-8"))["name"] == "Static Radio"
