"""Checks on the ESPHome dial overlay, read as YAML with no ESPHome installed.

`esphome/static-dial.yaml` changes the stock Voice PE firmware as little as it
can, so that it stays a small file on top of a 2,000-line one. These tests
hold it to that: it is pinned to the stock release, it extends six stock ids
and uses ten more by name (STOCK_IDS_USED, which a move to a new stock release
checks one by one), it boots with stock behaviour, and it keeps Wi-Fi details
and the firmware upload key out of the repo. The full compile is run by hand
with ESPHome (see the file's opening comment); it needs the network and
minutes, so it is not here.
"""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parent.parent
OVERLAY = REPO / "esphome" / "static-dial.yaml"

STOCK_RELEASE = "26.11.0"
# The commit the 26.11.0 tag points to (docs/dial-firmware.md).
STOCK_COMMIT = "c16a4d010f39b06e6b14ef9aea85e2f5f280e20a"


@dataclass(frozen=True)
class Tagged:
    """An ESPHome tag such as !extend, !remove, !secret or !lambda."""

    tag: str
    value: Any


class _Loader(yaml.SafeLoader):  # type: ignore[misc]  # PyYAML ships no stubs
    pass


def _tagged(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> Tagged:
    if isinstance(node, yaml.ScalarNode):
        value: Any = loader.construct_scalar(node) or None
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        assert isinstance(node, yaml.MappingNode)
        value = loader.construct_mapping(node, deep=True)
    return Tagged("!" + suffix, value)


_Loader.add_multi_constructor("!", _tagged)


def _load() -> dict[str, Any]:
    data = yaml.load(OVERLAY.read_text(encoding="utf-8"), Loader=_Loader)  # noqa: S506
    assert isinstance(data, dict)
    return data


def _walk(node: Any) -> list[Any]:
    out = [node]
    if isinstance(node, dict):
        for value in node.values():
            out += _walk(value)
    elif isinstance(node, list):
        for value in node:
            out += _walk(value)
    elif isinstance(node, Tagged):
        out += _walk(node.value)
    return out


def _ids(config: dict[str, Any]) -> list[Any]:
    return [
        item["id"]
        for key in ("ota", "globals", "number", "light", "sensor", "event", "switch", "script")
        for item in config.get(key, [])
    ]


def test_opens_with_a_plain_language_comment() -> None:
    first = OVERLAY.read_text(encoding="utf-8").splitlines()[0]
    assert first.startswith("# ")
    assert "Static Radio dial" in first


def test_stock_config_is_the_release_tag() -> None:
    package = _load()["packages"]["voice_pe"]
    assert package["url"] == "https://github.com/esphome/home-assistant-voice-pe"
    assert package["ref"] == STOCK_RELEASE
    assert package["files"] == ["home-assistant-voice.yaml"]


def test_voice_kit_is_pinned_to_the_release_commit() -> None:
    (entry,) = _load()["external_components"]
    assert entry["components"] == ["voice_kit"]
    assert entry["source"]["ref"] == STOCK_COMMIT
    assert re.fullmatch(r"[0-9a-f]{40}", entry["source"]["ref"])


def test_build_command_names_the_release_that_built_the_stock_image() -> None:
    assert "esphome==2026.11.0b4 compile" in OVERLAY.read_text(encoding="utf-8")


def test_reaches_into_stock_by_six_ids_only() -> None:
    config = _load()
    touched = {
        item_id.value
        for item_id in _ids(config)
        if isinstance(item_id, Tagged) and item_id.tag == "!extend"
    }
    assert touched == {
        "ota_esphome",  # an upload needs a key
        "dial",
        "button_press_event",
        "voice_assistant_leds",  # one more effect for the ring
        "control_leds_dial_touched",  # which effect a turn shows
        "control_leds_center_button_touched",  # a held turn shows it too
    }
    removed_items = [
        item_id
        for item_id in _ids(config)
        if isinstance(item_id, Tagged) and item_id.tag == "!remove"
    ]
    assert removed_items == []


# Stock ids the overlay reads, calls or sets without extending them. Each one
# must still exist, and mean the same, in a stock release the overlay moves to.
STOCK_IDS_USED = {
    "center_button",
    "control_group_volume",
    "control_hue",
    "control_leds",
    "control_volume",
    "dial_touched",
    "disable_buttons",
    "group_volume_changed",  # keeps the button's press actions back
    "led_ring",
    "sendspin_group_media_player",
}


def test_uses_only_the_listed_stock_ids_by_name() -> None:
    lines = OVERLAY.read_text(encoding="utf-8").splitlines()
    body = "\n".join(line for line in lines if not line.lstrip().startswith("#"))
    named = set(re.findall(r"\bid\((\w+)\)", body))
    named |= set(re.findall(r"\bid: (\w+)", body))
    named |= set(re.findall(r"(?:script\.execute|script\.stop|is_on|is_off): (\w+)", body))
    extended = set(re.findall(r"!extend (\w+)", body))
    own = {item_id for item_id in _ids(_load()) if isinstance(item_id, str)}
    assert named - extended - own == STOCK_IDS_USED


def test_replaces_only_the_dial_actions() -> None:
    first, second = _load()["sensor"]
    assert first["on_clockwise"] == Tagged("!remove", None)
    assert first["on_anticlockwise"] == Tagged("!remove", None)
    assert set(first) == set(second) == {"id", "on_clockwise", "on_anticlockwise"}
    for key, clockwise in (("on_clockwise", True), ("on_anticlockwise", False)):
        (action,) = second[key]
        assert action == {"script.execute": {"id": "static_dial_turn", "clockwise": clockwise}}


def test_new_ids_are_static_ones() -> None:
    new = {item_id for item_id in _ids(_load()) if isinstance(item_id, str)}
    assert new == {
        "static_dial",
        "static_dial_hold_to_tune",
        "static_dial_turn",
        "static_dial_held",
        "static_dial_show",
        "static_dial_station",
        "static_tuning",
    }


def test_adds_the_two_dial_event_types_and_fires_only_those() -> None:
    config = _load()
    (event,) = config["event"]
    assert event["event_types"] == ["dial_clockwise", "dial_anticlockwise"]
    fired = [
        node["event.trigger"]
        for node in _walk(config["script"])
        if isinstance(node, dict) and "event.trigger" in node
    ]
    assert len(fired) == 1
    assert fired[0]["id"] == "button_press_event"
    lam = fired[0]["event_type"]
    assert isinstance(lam, Tagged) and lam.tag == "!lambda"
    assert set(re.findall(r'"(\w+)"', lam.value)) == set(event["event_types"])


def test_boots_with_stock_behaviour() -> None:
    switches = {s["id"]: s for s in _load()["switch"]}
    assert switches["static_dial"]["name"] == "Static dial"
    assert switches["static_dial"]["restore_mode"] == "ALWAYS_OFF"
    hold_to_tune = switches["static_dial_hold_to_tune"]
    assert hold_to_tune["restore_mode"] == "RESTORE_DEFAULT_OFF"
    assert hold_to_tune["entity_category"] == "config"


def test_switch_off_runs_the_three_stock_dial_scripts() -> None:
    script = next(s for s in _load()["script"] if s["id"] == "static_dial_turn")
    (step,) = script["then"]
    stock_branch = step["if"]["else"]
    called = {
        node["script.execute"]["id"]
        for node in _walk(stock_branch)
        if isinstance(node, dict) and "script.execute" in node
    }
    assert called == {"control_volume", "control_group_volume", "control_hue"}


def test_wifi_comes_from_an_uncommitted_secrets_file() -> None:
    wifi = _load()["wifi"]
    assert wifi["ssid"] == Tagged("!secret", "wifi_ssid")
    assert wifi["password"] == Tagged("!secret", "wifi_password")
    ignored = (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "esphome/secrets.yaml" in ignored
    example = yaml.safe_load(
        (REPO / "esphome" / "secrets.example.yaml").read_text(encoding="utf-8")
    )
    assert set(example) == {"wifi_ssid", "wifi_password", "ota_encryption_key"}


def test_a_firmware_upload_needs_a_key_from_the_secrets_file() -> None:
    # An `encryption` block is what makes the device refuse an upload without
    # the key, and nothing beside the key may loosen that (ESPHome has an
    # `allow_plaintext_upload`).
    (ota,) = _load()["ota"]
    assert ota == {
        "id": Tagged("!extend", "ota_esphome"),
        "encryption": {"key": Tagged("!secret", "ota_encryption_key")},
    }


def test_a_turn_that_tunes_shows_the_station_and_any_other_shows_the_volume() -> None:
    config = _load()
    (ring,) = config["light"]
    assert [effect["addressable_lambda"]["name"] for effect in ring["effects"]] == [
        "Static Station"
    ]
    removed, shown = (
        s for s in config["script"] if s["id"] == Tagged("!extend", "control_leds_dial_touched")
    )
    assert removed["then"] == Tagged("!remove", None)
    (step,) = shown["then"]
    effect = step["light.turn_on"]["effect"]
    assert isinstance(effect, Tagged) and effect.tag == "!lambda"
    assert set(re.findall(r'"([\w ]+)"', effect.value)) == {"Static Station", "Volume Display"}
    place = next(n for n in config["number"] if n["id"] == "static_dial_station")
    assert (place["min_value"], place["max_value"]) == (0, 12)  # the ring has 12 LEDs


def test_a_held_turn_shows_what_it_did_only_while_the_static_dial_is_on() -> None:
    removed, shown = (
        s
        for s in _load()["script"]
        if s["id"] == Tagged("!extend", "control_leds_center_button_touched")
    )
    assert removed["then"] == Tagged("!remove", None)
    (step,) = shown["then"]
    condition = step["if"]["condition"]["lambda"]
    assert "id(dial_touched)" in condition and "id(static_dial).state" in condition
    assert step["if"]["then"] == [{"script.execute": "control_leds_dial_touched"}]
    (stock,) = step["if"]["else"]
    assert stock["light.turn_on"]["effect"] == "Center Button Touched"


def test_letting_go_after_a_held_turn_is_not_a_press() -> None:
    # The stock click stops the music and the stock long press sends an event,
    # unless group_volume_changed (or color_changed) is set when they fire. A
    # click fires 0.25 s after the button is let go, so the flag outlasts that.
    scripts = {s["id"]: s for s in _load()["script"] if isinstance(s["id"], str)}
    (step,) = scripts["static_dial_turn"]["then"]
    assert step["if"]["condition"] == {"switch.is_on": "static_dial"}
    held_check = step["if"]["then"][0]["if"]
    assert held_check["condition"] == {"binary_sensor.is_on": "center_button"}
    assert held_check["then"] == [{"script.execute": "static_dial_held"}]
    held = scripts["static_dial_held"]
    assert held["mode"] == "restart"
    assert held["then"] == [
        {"lambda": "id(group_volume_changed) = true;"},
        {"wait_until": {"binary_sensor.is_off": "center_button"}},
        {"delay": "500ms"},
        {"lambda": "id(group_volume_changed) = false;"},
    ]
