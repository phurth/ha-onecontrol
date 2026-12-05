"""Cover control is opt-in, as two separate paths: timed open/close and hold-to-run."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace

import custom_components.ha_onecontrol as integration
from custom_components.ha_onecontrol.const import (
    CONF_ENABLE_COVER_CONTROL,
    CONF_ENABLE_HOLD_COVER_CONTROL,
    CONF_ENABLE_TIMED_COVER_CONTROL,
    cover_control_modes,
)

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "ha_onecontrol"


def test_both_paths_off_by_default() -> None:
    assert cover_control_modes({}) == (False, False)


def test_legacy_switch_means_timed_only() -> None:
    # Before 1.0.62 the single switch enabled timed open/close; hold-to-run is new and opt-in.
    assert cover_control_modes({CONF_ENABLE_COVER_CONTROL: True}) == (True, False)
    assert cover_control_modes({CONF_ENABLE_COVER_CONTROL: False}) == (False, False)


def test_new_keys_win_over_the_legacy_switch() -> None:
    assert cover_control_modes(
        {CONF_ENABLE_COVER_CONTROL: True, CONF_ENABLE_TIMED_COVER_CONTROL: False,
         CONF_ENABLE_HOLD_COVER_CONTROL: True}
    ) == (False, True)


def test_cover_platform_loads_when_either_path_is_on() -> None:
    def platforms(options: dict) -> bool:
        entry = SimpleNamespace(options=options)
        return "cover" in integration._enabled_platforms(entry)

    assert not platforms({})
    assert platforms({CONF_ENABLE_TIMED_COVER_CONTROL: True})
    assert platforms({CONF_ENABLE_HOLD_COVER_CONTROL: True})
    assert platforms({CONF_ENABLE_COVER_CONTROL: True})


def test_options_flow_has_two_opt_ins_and_a_timing_page() -> None:
    strings = json.loads((COMPONENT / "strings.json").read_text(encoding="utf-8"))
    steps = strings["options"]["step"]
    assert set(steps["init"]["data"]) == {
        "enable_timed_cover_control", "enable_hold_cover_control", "configure_climate_zones",
    }
    assert set(steps["timing"]["data"]) == {"cover_safety_timeout", "configure_cover_travel"}
    assert "off by default" in steps["init"]["description"]
    en = json.loads((COMPONENT / "translations" / "en.json").read_text(encoding="utf-8"))
    assert en["options"] == strings["options"]

    tree = ast.parse((COMPONENT / "config_flow.py").read_text(encoding="utf-8"))
    names = {node.name for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef)}
    assert {"async_step_init", "async_step_timing", "async_step_travel"} <= names
    source = (COMPONENT / "config_flow.py").read_text(encoding="utf-8")
    # Saving drops the legacy single switch in favour of the two new ones.
    assert "options.pop(CONF_ENABLE_COVER_CONTROL, None)" in source


def test_cover_entity_gates_each_path() -> None:
    source = (COMPONENT / "cover.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    funcs = {
        node.name: ast.get_source_segment(source, node)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert "self._require_timed()" in funcs["async_open_cover"]
    assert "self._require_timed()" in funcs["async_close_cover"]
    assert "_require_timed" not in funcs["async_stop_cover"]  # Stop is always allowed
    assert "cover_hold_enabled" in funcs["async_hold_cover"]
    assert "cover_hold_enabled" in funcs["async_setup_entry"]
    assert "CoverEntityFeature.STOP" in funcs["supported_features"]
