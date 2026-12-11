"""Whole-string light controls for the Govee H702A."""

from __future__ import annotations

from typing import Any, ClassVar

from govee_ble_client import H702AMusicMode, H702AScene, H702AState
from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_EFFECT,
    ATTR_RGB_COLOR,
    EFFECT_OFF,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity

from .coordinator import GoveeBLECoordinator
from .entity import GoveeBLEEntity
from .light_settings import H702ABulb, add_bulbs


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Add the whole-string light and lights for the reported bulb positions."""
    coordinator: GoveeBLECoordinator = entry.runtime_data
    async_add_entities([GoveeH702ALight(coordinator)])
    add_bulbs(coordinator, async_add_entities, GoveeH702ABulbLight)


class GoveeH702ALight(GoveeBLEEntity, LightEntity):
    """Report the controller's observations and write over the shared BLE session."""

    _attr_name = None
    _attr_supported_color_modes: ClassVar[set[ColorMode]] = {
        ColorMode.RGB,
        ColorMode.COLOR_TEMP,
    }
    _attr_supported_features = LightEntityFeature.EFFECT
    _attr_min_color_temp_kelvin = 2700
    _attr_max_color_temp_kelvin = 6500

    def __init__(self, coordinator: GoveeBLECoordinator) -> None:
        super().__init__(coordinator, "power_state")
        self._attr_unique_id = f"{coordinator.address.upper()}_light"
        assert coordinator.scenes is not None
        self.scenes = coordinator.scenes
        if (state := (coordinator.data or {}).get("light_state")) is not None:
            assert self._attr_device_info is not None
            self._attr_device_info["sw_version"] = state.firmware_version

    @property
    def _state(self) -> H702AState:
        return self.coordinator.data["light_state"]

    @property
    def is_on(self) -> bool | None:
        return self._state.power_state

    @property
    def brightness(self) -> int | None:
        value = self._state.brightness_percent
        return None if value is None else round(value * 255 / 100)

    @property
    def color_mode(self) -> ColorMode:
        if self._state.mode_code in (0x04, 0x0A, 0x13):
            # HA permits brightness mode only with a named active effect. The
            # controller can report an effect before its catalog is loaded.
            return (
                ColorMode.BRIGHTNESS
                if self.effect not in (None, EFFECT_OFF)
                else ColorMode.RGB
            )
        if self.color_temp_kelvin is not None:
            return ColorMode.COLOR_TEMP
        return ColorMode.RGB if self._state.mode_code == 0x15 else ColorMode.UNKNOWN

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        return self._state.rgb

    @property
    def color_temp_kelvin(self) -> int | None:
        return self._state.color_temperature_kelvin

    @property
    def effect_list(self) -> list[str]:
        return list(self.scenes.effects)

    @property
    def effect(self) -> str | None:
        return self.scenes.effect_name(self._state.mode_code, self._state.effect_code)

    async def async_turn_on(self, **kwargs: Any) -> None:
        commands: list[tuple[str, tuple[Any, ...]]] = [("set_power", (True,))]
        if (effect_name := kwargs.get(ATTR_EFFECT)) is not None:
            effect = self.scenes.effects.get(effect_name)
            if effect is None:
                raise ServiceValidationError("The selected H702A effect is unavailable")
            if isinstance(effect, H702AScene):
                commands.append(("apply_scene", (effect,)))
            elif isinstance(effect, H702AMusicMode):
                commands.append(("set_music_mode", (effect,)))
            else:
                commands.append(("apply_diy", (effect,)))
        elif (kelvin := kwargs.get(ATTR_COLOR_TEMP_KELVIN)) is not None:
            rounded = max(2700, min(6500, round(kelvin / 100) * 100))
            commands.append(("set_color_temperature", (rounded,)))
        elif (rgb := kwargs.get(ATTR_RGB_COLOR)) is not None:
            commands.append(("set_rgb", tuple(rgb)))
        if (brightness := kwargs.get(ATTR_BRIGHTNESS)) is not None:
            commands.append(
                ("set_brightness", (max(1, round(brightness * 100 / 255)),))
            )
        await self.coordinator.async_commands(commands)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_command("set_power", False)


class GoveeH702ABulbLight(H702ABulb, LightEntity, RestoreEntity):
    """Expose an RGB bulb with black representing off under shared string power."""

    _attr_entity_registry_enabled_default = False
    _attr_supported_color_modes: ClassVar[set[ColorMode]] = {ColorMode.RGB}
    _attr_color_mode = ColorMode.RGB

    def __init__(self, coordinator: GoveeBLECoordinator, index: int) -> None:
        super().__init__(coordinator, index, "light")

    @property
    def is_on(self) -> bool | None:
        state: H702AState | None = (self.coordinator.data or {}).get("light_state")
        if state is None or state.power_state is None:
            return None
        if not state.power_state:
            return False
        if state.mode_code != 0x15 or self.bulb is None:
            return None
        return any(self.bulb.rgb)

    @property
    def brightness(self) -> int | None:
        bulb = self.bulb
        if bulb is None or bulb.brightness_percent is None:
            return None
        return round(bulb.brightness_percent * 255 / 100)

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        bulb = self.bulb
        return bulb.rgb if bulb is not None else None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (data := await self.async_get_last_extra_data()) is None:
            return
        color = data.as_dict().get("rgb")
        if (
            isinstance(color, (list, tuple))
            and len(color) == 3
            and all(type(channel) is int and 0 <= channel <= 255 for channel in color)
            and any(color)
        ):
            self.coordinator.last_bulb_colors.setdefault(
                self.index, (color[0], color[1], color[2])
            )

    @property
    def extra_restore_state_data(self) -> RestoredExtraData | None:
        color = self.coordinator.last_bulb_colors.get(self.index)
        return RestoredExtraData({"rgb": color}) if color is not None else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        brightness = kwargs.get(ATTR_BRIGHTNESS)
        percent = None if brightness is None else max(1, round(brightness * 100 / 255))
        await self.coordinator.async_command(
            "edit_h702a_bulb", self.index, True, kwargs.get(ATTR_RGB_COLOR), percent
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_command(
            "edit_h702a_bulb", self.index, False, None, None
        )
