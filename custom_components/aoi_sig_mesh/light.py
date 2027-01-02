"""Lights: dimmable (Light Lightness) and tunable white (Light CTL)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_HS_COLOR,
    ATTR_TRANSITION,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity

from . import AoiConfigEntry
from .const import ROLE_LIGHT
from .coordinator import MeshCoordinator, NodeRecord
from .entity import AoiNodeEntity
from .mesh.node import ROLE_LIGHTNESS
from .mesh.quirks import SENGLED_RGB_CID_PID

LIGHTNESS_MAX = 0xFFFF


def brightness_to_lightness(brightness: int) -> int:
    # 0 maps to Lightness 0 (off); HA turns brightness 0 into turn_off before it reaches us.
    return max(0, min(255, brightness)) * 257  # 255 -> 65535


def lightness_to_brightness(lightness: int) -> int:
    return max(1, round(lightness * 255 / LIGHTNESS_MAX))


def transition_ms(kwargs: dict[str, Any]) -> int | None:
    if (seconds := kwargs.get(ATTR_TRANSITION)) is None:
        return None
    return int(float(seconds) * 1000)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AoiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    for record in coordinator.nodes.values():
        if record.role == ROLE_LIGHT:
            async_add_entities(
                [
                    SengledAoiLight(coordinator, record)
                    if (record.node.cid, record.node.pid) == SENGLED_RGB_CID_PID
                    else AoiLight(coordinator, record)
                ],
                config_subentry_id=record.subentry_id,
            )


class AoiLight(AoiNodeEntity, LightEntity):
    _attr_name = None
    _attr_supported_features = LightEntityFeature.TRANSITION

    def __init__(self, coordinator: MeshCoordinator, record: NodeRecord) -> None:
        super().__init__(coordinator, record, "light")
        node = record.node
        modes = set()
        if node.is_color:
            modes.add(ColorMode.HS)
        if node.is_tunable:
            modes.add(ColorMode.COLOR_TEMP)
            self._attr_min_color_temp_kelvin = node.kelvin_min
            self._attr_max_color_temp_kelvin = node.kelvin_max
        if not modes:
            modes.add(ColorMode.BRIGHTNESS if ROLE_LIGHTNESS in node.models else ColorMode.ONOFF)
        self._attr_supported_color_modes = modes
        self._color_mode = ColorMode.HS if node.is_color else next(iter(modes))

    @property
    def color_mode(self) -> ColorMode:
        return self._color_mode

    @property
    def is_on(self) -> bool | None:
        return self.record.state.on

    @property
    def brightness(self) -> int | None:
        if (
            ColorMode.ONOFF in self._attr_supported_color_modes
            or self.record.state.lightness is None
        ):
            return None
        return lightness_to_brightness(self.record.state.lightness)

    @property
    def color_temp_kelvin(self) -> int | None:
        if ColorMode.COLOR_TEMP not in self._attr_supported_color_modes:
            return None
        return self.record.state.kelvin

    @property
    def hs_color(self) -> tuple[float, float] | None:
        if not self.record.node.is_color:
            return None
        hue, saturation = self.record.state.hue, self.record.state.saturation
        if hue is None or saturation is None:
            return None
        return hue * 360 / 65535, saturation * 100 / 65535

    async def async_turn_on(self, **kwargs: Any) -> None:
        brightness = kwargs.get(ATTR_BRIGHTNESS)
        hs_color = kwargs.get(ATTR_HS_COLOR)
        kelvin = kwargs.get(ATTR_COLOR_TEMP_KELVIN)
        if ATTR_COLOR_TEMP_KELVIN in kwargs:
            self._color_mode = ColorMode.COLOR_TEMP
        elif hs_color is not None:
            self._color_mode = ColorMode.HS
        elif brightness is not None:
            if self._color_mode == ColorMode.HS:
                hs_color = self.hs_color
            elif self._color_mode == ColorMode.COLOR_TEMP:
                kelvin = self.record.state.kelvin
        await self.coordinator.async_turn_on(
            self.record.subentry_id,
            lightness=None if brightness is None else brightness_to_lightness(brightness),
            kelvin=kelvin,
            hue=None if hs_color is None else round(hs_color[0] * 65535 / 360) % 65536,
            saturation=None if hs_color is None else round(hs_color[1] * 65535 / 100),
            preserve_hsl_color=self._color_mode == ColorMode.HS,
            transition_ms=transition_ms(kwargs),
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_turn_off(
            self.record.subentry_id, transition_ms=transition_ms(kwargs)
        )


def sengled_hsl_to_hsv(lightness: int, hue: int, saturation: int):
    """Bluetooth HSL and HA HS/brightness represent different color spaces."""
    level = max(0.0, min(1.0, lightness / 65535))
    sat = max(0.0, min(1.0, saturation / 65535))
    value = level + sat * min(level, 1 - level)
    hsv_sat = 0.0 if value == 0 else max(0.0, min(1.0, 2 * (1 - level / value)))
    return max(1, round(value * 255)), (hue * 360 / 65535 % 360, hsv_sat * 100)


def sengled_hsv_to_hsl(brightness: int, hs: tuple[float, float]):
    """Preserve HSV hue/saturation while mapping brightness to Bluetooth HSL."""
    value = max(0.0, min(1.0, brightness / 255))
    sat = max(0.0, min(1.0, hs[1] / 100))
    level = value * (1 - sat / 2)
    divisor = min(level, 1 - level)
    hsl_sat = 0.0 if divisor <= 0 else max(0.0, min(1.0, (value - level) / divisor))
    return (
        round(level * 65535),
        round(hs[0] * 65535 / 360) % 65536,
        round(hsl_sat * 65535),
    )


class SengledAoiLight(AoiLight, RestoreEntity):
    """Sengled reports HSL, not HA HSV; keep color mode and intensity coherent."""

    def __init__(self, coordinator: MeshCoordinator, record: NodeRecord) -> None:
        super().__init__(coordinator, record)
        self._selected_mode = None
        self._selected_hs = None
        self._selected_kelvin = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        extra = await self.async_get_last_extra_data()
        if extra is None:
            return
        data = extra.as_dict()
        mode = data.get("mode")
        hs = data.get("hs")
        kelvin = data.get("kelvin")
        if (
            mode == ColorMode.COLOR_TEMP
            and self.record.node.is_tunable
            and isinstance(kelvin, (int, float))
            and self.record.node.kelvin_min <= kelvin <= self.record.node.kelvin_max
        ):
            self._selected_mode = self._color_mode = ColorMode.COLOR_TEMP
            self._selected_kelvin = int(kelvin)
        elif (
            mode == ColorMode.HS
            and self.record.node.is_color
            and isinstance(hs, (list, tuple))
            and len(hs) == 2
            and all(isinstance(v, (int, float)) for v in hs)
            and 0 <= hs[0] <= 360
            and 0 <= hs[1] <= 100
        ):
            self._selected_mode = self._color_mode = ColorMode.HS
            self._selected_hs = tuple(hs)

    @property
    def extra_restore_state_data(self):
        return RestoredExtraData(
            {
                "mode": self._selected_mode,
                "hs": self._selected_hs,
                "kelvin": self._selected_kelvin,
            }
        )

    def _reported_hsv(self):
        state = self.record.state
        if state.hsl_lightness is None or state.hue is None or state.saturation is None:
            return None
        return sengled_hsl_to_hsv(state.hsl_lightness, state.hue, state.saturation)

    @property
    def brightness(self) -> int | None:
        state = self.record.state
        if self._selected_mode == ColorMode.COLOR_TEMP:
            value = state.ctl_lightness if state.ctl_lightness is not None else state.lightness
            return None if value is None else lightness_to_brightness(value)
        if (hsv := self._reported_hsv()) is not None:
            return hsv[0]
        return None if state.lightness is None else lightness_to_brightness(state.lightness)

    @property
    def hs_color(self) -> tuple[float, float] | None:
        if (hsv := self._reported_hsv()) is not None:
            return hsv[1]
        return self._selected_hs

    async def async_turn_on(self, **kwargs: Any) -> None:
        explicit_hs = kwargs.get(ATTR_HS_COLOR)
        kelvin = kwargs.get(ATTR_COLOR_TEMP_KELVIN)
        brightness = kwargs.get(ATTR_BRIGHTNESS)
        previous_mode = self._color_mode
        if kelvin is not None or (
            explicit_hs is None
            and brightness is not None
            and self._selected_mode == ColorMode.COLOR_TEMP
            and self._selected_kelvin is not None
        ):
            if kelvin is None:
                kwargs[ATTR_COLOR_TEMP_KELVIN] = self._selected_kelvin
            try:
                await super().async_turn_on(**kwargs)
            except Exception:
                self._color_mode = previous_mode
                raise
            if kelvin is not None:
                self._selected_mode = ColorMode.COLOR_TEMP
                self._selected_kelvin = max(
                    self.record.node.kelvin_min, min(self.record.node.kelvin_max, kelvin)
                )
            return
        if explicit_hs is None and brightness is None:
            # Power-only: let hardware restore its color, do not send stale hue.
            await super().async_turn_on(**kwargs)
            return
        hs = explicit_hs
        if hs is None:
            hsv = self._reported_hsv()
            # A real HSL status at L=1 describes white even if raw hue and S
            # retain a saturated red. Prefer converted report over old intent.
            hs = hsv[1] if hsv is not None else self._selected_hs
        if hs is None:
            # No valid model color report/preference: only set intensity.
            await self.coordinator.async_turn_on(
                self.record.subentry_id,
                lightness=brightness_to_lightness(brightness),
                transition_ms=transition_ms(kwargs),
                preserve_color=True,
            )
            return
        if brightness is None:
            brightness = self.brightness or 255
        level, hue, saturation = sengled_hsv_to_hsl(brightness, hs)
        self._color_mode = ColorMode.HS
        try:
            await self.coordinator.async_turn_on(
                self.record.subentry_id,
                lightness=level,
                hue=hue,
                saturation=saturation,
                transition_ms=transition_ms(kwargs),
            )
        except Exception:
            self._color_mode = previous_mode
            raise
        self._selected_mode = ColorMode.HS
        self._selected_hs = tuple(hs)
