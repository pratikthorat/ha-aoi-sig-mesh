"""Regression checks for Sengled RGB mesh color/brightness conversion.

Load the production light class with a minimal fake HA entity base so these
checks run in the mesh-only test suite without a live Home Assistant or radio.
"""

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

LIGHT_SOURCE = Path(__file__).resolve().parents[2] / "custom_components/aoi_sig_mesh/light.py"


class FakeEntity:
    def __init__(self, coordinator, record, _platform):
        self.coordinator = coordinator
        self.record = record


class FakeLight:
    pass


class FakeRestore:
    pass


def load_production(source):
    tree = ast.parse(source)
    names = {
        "AoiLight",
        "SengledAoiLight",
        "brightness_to_lightness",
        "lightness_to_brightness",
        "transition_ms",
        "sengled_hsl_to_hsv",
        "sengled_hsv_to_hsl",
    }
    tree.body = [node for node in tree.body if getattr(node, "name", None) in names]
    namespace = {
        "Any": Any,
        "MeshCoordinator": Any,
        "NodeRecord": Any,
        "AoiNodeEntity": FakeEntity,
        "LightEntity": FakeLight,
        "RestoreEntity": FakeRestore,
        "LightEntityFeature": SimpleNamespace(TRANSITION=1),
        "ColorMode": SimpleNamespace(
            HS="hs", COLOR_TEMP="color_temp", BRIGHTNESS="brightness", ONOFF="onoff"
        ),
        "ATTR_BRIGHTNESS": "brightness",
        "ATTR_COLOR_TEMP_KELVIN": "color_temp_kelvin",
        "ATTR_HS_COLOR": "hs_color",
        "ATTR_TRANSITION": "transition",
        "ROLE_LIGHTNESS": "lightness",
        "LIGHTNESS_MAX": 65535,
    }
    exec(compile(tree, str(LIGHT_SOURCE), "exec"), namespace)
    return namespace


def checks(source):
    impl = load_production(source)
    to_hsv = impl["sengled_hsl_to_hsv"]
    to_hsl = impl["sengled_hsv_to_hsl"]
    assert to_hsv(65535, 0, 65535) == (255, (0.0, 0.0))
    assert to_hsl(128, (0, 0)) == (32896, 0, 0)
    for hue in (0, 240):
        value, hs = to_hsv(*to_hsl(255, (hue, 100)))
        assert value == 255 and abs(hs[0] - hue) < 0.01 and abs(hs[1] - 100) < 0.01
    for value, hue, saturation in ((128, 30, 25), (69, 346, 90), (230, 190, 50)):
        val, hs = to_hsv(*to_hsl(value, (hue, saturation)))
        assert abs(val - value) <= 1
        assert abs(hs[0] - hue) < 0.01 and abs(hs[1] - saturation) < 0.02

    class Coordinator:
        def __init__(self):
            self.calls = []

        async def async_turn_on(self, subentry, **kwargs):
            self.calls.append(kwargs)

    async def run():
        coordinator = Coordinator()
        state = SimpleNamespace(
            on=True,
            hue=0,
            saturation=65535,
            hsl_lightness=65535,
            ctl_lightness=65535,
            lightness=65535,
            kelvin=2000,
        )
        node = SimpleNamespace(
            cid=0x08B4,
            pid=0x0008,
            is_color=True,
            is_tunable=True,
            kelvin_min=2000,
            kelvin_max=6500,
            models={"lightness": 1},
        )
        record = SimpleNamespace(node=node, state=state, subentry_id="test")
        light = impl["SengledAoiLight"](coordinator, record)
        assert light.brightness == 255 and light.hs_color == (0.0, 0.0)
        await light.async_turn_on(brightness=128)
        assert coordinator.calls[-1]["lightness"] == 32896
        assert coordinator.calls[-1]["saturation"] == 0
        await light.async_turn_on(color_temp_kelvin=2000, brightness=255)
        await light.async_turn_on(brightness=128)
        call = coordinator.calls[-1]
        assert call["kelvin"] == 2000 and call["lightness"] == 32896
        assert call["hue"] is None and call["saturation"] is None
        await light.async_turn_on(hs_color=(0, 100), brightness=255)
        call = coordinator.calls[-1]
        assert call["lightness"] in (32767, 32768) and call["saturation"] == 65535
        await light.async_turn_on(color_temp_kelvin=6500, brightness=255)
        await light.async_turn_on(brightness=26)
        assert coordinator.calls[-1]["kelvin"] == 6500
        assert coordinator.calls[-1]["lightness"] == 6682
        state.hue = state.saturation = state.hsl_lightness = None
        unknown = impl["SengledAoiLight"](coordinator, record)
        await unknown.async_turn_on(brightness=128)
        assert coordinator.calls[-1]["preserve_color"] is True

    asyncio.run(run())


def test_sengled_color_and_dimming_regression():
    checks(LIGHT_SOURCE.read_text())
