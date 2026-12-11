"""Entity controls for H702A bulbs, timers, and transitions."""

from __future__ import annotations

from datetime import time
from typing import Any, ClassVar

from govee_ble_client import H702ABulbState, H702AScene
from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.components.select import SelectEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.components.text import TextEntity
from homeassistant.components.time import TimeEntity
from homeassistant.const import EntityCategory
from homeassistant.core import callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import GoveeBLECoordinator
from .entity import GoveeBLEEntity


def add_bulbs(
    coordinator: GoveeBLECoordinator,
    async_add_entities: AddEntitiesCallback,
    entity_type: type[H702ABulb],
    *,
    legacy_domain: str | None = None,
) -> None:
    """Add bulb entities as the controller reports new bulb positions."""
    registered = 0

    @callback
    def update_bulbs() -> None:
        nonlocal registered
        state = (coordinator.data or {}).get("light_state")
        count = state.bulb_count if state is not None else None
        if count is not None and count > registered:
            entities = [
                entity_type(coordinator, index) for index in range(registered, count)
            ]
            if legacy_domain is not None:
                registry = er.async_get(coordinator.hass)
                entities = [
                    entity
                    for entity in entities
                    if (
                        entity_id := registry.async_get_entity_id(
                            legacy_domain, DOMAIN, entity.unique_id
                        )
                    )
                    is not None
                    and (registered_entity := registry.async_get(entity_id)) is not None
                    and registered_entity.config_entry_id
                    == coordinator.config_entry.entry_id
                ]
            if entities:
                async_add_entities(entities)
            registered = count

    coordinator.config_entry.async_on_unload(
        coordinator.async_add_listener(update_bulbs)
    )
    update_bulbs()


class H702ASetting(GoveeBLEEntity):
    """An editable field backed by the latest device settings readback."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: GoveeBLECoordinator,
        group: str,
        field: str,
        slot: int | None = None,
    ) -> None:
        super().__init__(coordinator, "light_state")
        self.group, self.field, self.slot = group, field, slot
        self._attr_translation_key = f"{group}_{field}"
        if slot is not None:
            self._attr_translation_placeholders = {"slot": str(slot + 1)}
        self._attr_unique_id = (
            f"{coordinator.address.upper()}_{group}_{slot}_{field}"
            if slot is not None
            else f"{coordinator.address.upper()}_{group}_{field}"
        )

    @property
    def record(self) -> Any:
        state = (self.coordinator.data or {}).get("light_state")
        group = getattr(state, self.group, None)
        if self.slot is not None and group is not None:
            return group[self.slot]
        return group

    @property
    def available(self) -> bool:
        return super().available and self.record is not None

    async def async_edit(self, **changes: Any) -> None:
        await self.coordinator.async_command(
            "edit_h702a_setting", self.group, changes, self.slot
        )


class H702AScheduleSwitch(H702ASetting, SwitchEntity):
    """Enable a timer slot, Sleep, or Wake."""

    def __init__(
        self, coordinator: GoveeBLECoordinator, group: str, slot: int | None = None
    ) -> None:
        super().__init__(coordinator, group, "enabled", slot)

    @property
    def is_on(self) -> bool | None:
        if self.record is None:
            return None
        return (
            self.record.enabled
            if self.slot is not None
            else self.record.enable_code == 1
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.async_edit(enabled=True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.async_edit(enabled=False)


class H702AScheduleTime(H702ASetting, TimeEntity):
    """Set the controller's local hour and minute."""

    def __init__(
        self, coordinator: GoveeBLECoordinator, group: str, slot: int | None = None
    ) -> None:
        super().__init__(coordinator, group, "time", slot)

    @property
    def native_value(self) -> time | None:
        if self.record is None:
            return None
        try:
            return time(self.record.hour, self.record.minute)
        except ValueError:
            return None

    async def async_set_value(self, value: time) -> None:
        await self.async_edit(hour=value.hour, minute=value.minute)


class H702AScheduleNumber(H702ASetting, NumberEntity):
    """Edit a minute, percent, or raw repeat-mask setting."""

    _attr_native_step = 1
    _attr_mode = NumberMode.BOX

    def __init__(
        self,
        coordinator: GoveeBLECoordinator,
        group: str,
        field: str,
        slot: int | None = None,
    ) -> None:
        super().__init__(coordinator, group, field, slot)
        self._attr_native_min_value = (
            0 if field in ("repeat_mask", "action_flags") else 1
        )
        self._attr_native_max_value = (
            127
            if field == "action_flags"
            else 100
            if field.endswith("_percent")
            else 255
        )
        if field == "duration_minutes":
            self._attr_native_unit_of_measurement = "min"
        elif field.endswith("_percent"):
            self._attr_native_unit_of_measurement = "%"

    @property
    def native_value(self) -> int | None:
        if self.record is None:
            return None
        if self.field == "action_flags":
            return self.record.flags & 0x7F
        return getattr(self.record, self.field)

    async def async_set_native_value(self, value: float) -> None:
        if (
            not self._attr_native_min_value <= value <= self._attr_native_max_value
            or int(value) != value
        ):
            raise ServiceValidationError(
                "Enter a whole number within the supported range"
            )
        await self.async_edit(**{self.field: int(value)})


class H702APowerMemory(GoveeBLEEntity, SelectEntity):
    """Select what the lights should do when power comes back."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "power_memory"
    _attr_options: ClassVar[list[str]] = ["mode_0", "mode_1", "mode_2"]

    def __init__(self, coordinator: GoveeBLECoordinator) -> None:
        super().__init__(coordinator, "power_memory_mode")

    @property
    def current_option(self) -> str | None:
        value = (self.coordinator.data or {}).get(self.key)
        return (
            self.options[value]
            if type(value) is int and 0 <= value < len(self.options)
            else None
        )

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_command(
            "set_power_memory_mode", self.options.index(option)
        )


class H702ABulb(GoveeBLEEntity):
    """Observe the saved per-bulb values while the controller owns power."""

    def __init__(
        self, coordinator: GoveeBLECoordinator, index: int, field: str
    ) -> None:
        super().__init__(coordinator, "light_state")
        self.index = index
        self._attr_translation_key = f"bulb_{field}"
        self._attr_translation_placeholders = {"bulb": str(index + 1)}
        self._attr_unique_id = f"{coordinator.address.upper()}_bulb_{index + 1}_{field}"

    @property
    def bulb(self) -> H702ABulbState | None:
        state = (self.coordinator.data or {}).get("light_state")
        bulbs = state.bulbs if state is not None else None
        return bulbs[self.index] if bulbs and self.index < len(bulbs) else None

    @property
    def available(self) -> bool:
        return super().available and self.bulb is not None


class H702ABulbBrightness(H702ABulb, NumberEntity):
    """Set the brightness of one bulb without toggling the whole string."""

    _attr_native_min_value = 1
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_native_unit_of_measurement = "%"
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: GoveeBLECoordinator, index: int) -> None:
        super().__init__(coordinator, index, "brightness")

    @property
    def native_value(self) -> int | None:
        return self.bulb.brightness_percent if self.bulb else None

    async def async_set_native_value(self, value: float) -> None:
        if not 1 <= value <= 100 or int(value) != value:
            raise ServiceValidationError(
                "Enter a whole brightness percent from 1 to 100"
            )
        await self.coordinator.async_command(
            "set_bulbs_brightness", (self.index,), int(value)
        )


class H702ABulbColor(H702ABulb, TextEntity):
    """Set the RGB color of one bulb by hex code."""

    _attr_pattern = r"#?[0-9a-fA-F]{6}"
    _attr_native_min = 6
    _attr_native_max = 7
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: GoveeBLECoordinator, index: int) -> None:
        super().__init__(coordinator, index, "color")

    @property
    def native_value(self) -> str | None:
        return f"#{bytes(self.bulb.rgb).hex().upper()}" if self.bulb else None

    async def async_set_value(self, value: str) -> None:
        try:
            rgb = bytes.fromhex(value.removeprefix("#"))
        except ValueError:
            raise ServiceValidationError("Enter a six-digit RGB hex color") from None
        if len(rgb) != 3:
            raise ServiceValidationError("Enter a six-digit RGB hex color")
        await self.coordinator.async_command("set_bulbs_rgb", (self.index,), *rgb)


class H702AWaveSpeed(GoveeBLEEntity, SelectEntity):
    """Select one of the three verified Wave speeds."""

    _attr_translation_key = "wave_speed"
    _attr_options: ClassVar[list[str]] = ["slow", "normal", "fast"]

    def __init__(self, coordinator: GoveeBLECoordinator) -> None:
        super().__init__(coordinator, "light_state")
        self._attr_unique_id = f"{coordinator.address.upper()}_wave_speed"

    @property
    def available(self) -> bool:
        return super().available and self._wave is not None

    @property
    def _wave(self) -> H702AScene | None:
        catalog = self.coordinator.scenes
        return (
            next((scene for scene in catalog.public if scene.code == 14074), None)
            if catalog is not None
            else None
        )

    async def async_select_option(self, option: str) -> None:
        if (wave := self._wave) is None:
            raise ServiceValidationError("Wave is unavailable in the scene catalog")
        await self.coordinator.async_commands(
            [
                ("set_power", (True,)),
                ("apply_scene", (wave.with_speed(self.options.index(option)),)),
            ]
        )


class H702ARhythmSensitivity(GoveeBLEEntity, NumberEntity):
    """Adjust the built-in microphone's Rhythm mode sensitivity."""

    _attr_translation_key = "rhythm_sensitivity"
    _attr_native_min_value = 1
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_native_unit_of_measurement = "%"

    def __init__(self, coordinator: GoveeBLECoordinator) -> None:
        super().__init__(coordinator, "light_state")
        self._attr_unique_id = f"{coordinator.address.upper()}_rhythm_sensitivity"

    @property
    def native_value(self) -> int | None:
        return self.coordinator.data["light_state"].music_sensitivity

    async def async_set_native_value(self, value: float) -> None:
        if not 1 <= value <= 100 or int(value) != value:
            raise ServiceValidationError("Enter a whole sensitivity from 1 to 100")
        await self.coordinator.async_commands(
            [("set_power", (True,)), ("set_h702a_rhythm_sensitivity", (int(value),))]
        )
