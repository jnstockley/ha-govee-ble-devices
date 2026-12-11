"""H7126 maintenance action."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_SCENE_SYNC, DEFAULT_SCENE_SYNC
from .coordinator import GoveeBLECoordinator
from .entity import GoveeBLEEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Add model maintenance and custom schedule actions."""
    coordinator: GoveeBLECoordinator = entry.runtime_data
    entities: list[ButtonEntity] = []
    if coordinator.model == "H7126":
        entities.append(GoveeBLEFilterReset(coordinator))
    if coordinator.custom_editor is not None:
        entities.append(GoveeBLEApplyCustom(coordinator))
    if coordinator.scenes is not None and entry.options.get(
        CONF_SCENE_SYNC, DEFAULT_SCENE_SYNC
    ):
        entities.append(GoveeBLERefreshScenes(coordinator))
    async_add_entities(entities)


class GoveeBLEFilterReset(GoveeBLEEntity, ButtonEntity):
    """Reset filter life after replacement."""

    _attr_translation_key = "reset_filter"

    def __init__(self, coordinator: GoveeBLECoordinator) -> None:
        super().__init__(coordinator, "filter_life_percent")

    async def async_press(self) -> None:
        await self.coordinator.async_command("reset_filter_life")


class GoveeBLEApplyCustom(GoveeBLEEntity, ButtonEntity):
    """Save staged blocks to the device and select Custom mode."""

    _attr_translation_key = "apply_custom"

    def __init__(self, coordinator: GoveeBLECoordinator) -> None:
        super().__init__(coordinator, "apply_custom")

    @property
    def available(self) -> bool:
        editor = self.coordinator.custom_editor
        return (
            not self.coordinator._closing
            and editor is not None
            and editor.settings is not None
            and self.coordinator._resolve_device() is not None
        )

    async def async_press(self) -> None:
        await self.coordinator.async_apply_custom()


class GoveeBLERefreshScenes(GoveeBLEEntity, ButtonEntity):
    """Refresh scene data even when the Bluetooth device is unreachable."""

    _attr_translation_key = "refresh_scenes"

    def __init__(self, coordinator: GoveeBLECoordinator) -> None:
        super().__init__(coordinator, "refresh_scenes")

    @property
    def available(self) -> bool:
        return not self.coordinator._closing

    async def async_press(self) -> None:
        assert self.coordinator.scenes is not None
        await self.coordinator.scenes.async_refresh()
