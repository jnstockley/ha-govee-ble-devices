"""Govee BLE devices backed by govee-ble-client."""

from __future__ import annotations

import logging

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import UpdateFailed

from .const import (
    CONF_MODEL,
    CONF_SCENE_SYNC,
    CONFIG_ENTRY_MINOR_VERSION,
    DEFAULT_SCENE_SYNC,
    DOMAIN,
)
from .coordinator import GoveeBLECoordinator
from .custom_schedule import CustomScheduleEditor
from .scenes import async_remove_scene_cache

PLATFORMS = ("sensor", "fan", "switch", "button", "number", "select")
H702A_PLATFORMS = (
    "light",
    "sensor",
    "switch",
    "button",
    "number",
    "select",
    "time",
    "text",
)
_LOGGER = logging.getLogger(__name__)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate entity defaults and retire obsolete entities."""
    if entry.version != 1:
        return False
    if entry.minor_version >= CONFIG_ENTRY_MINOR_VERSION:
        return True
    if entry.data[CONF_MODEL] == "H702A":
        if entry.minor_version < 2:
            _migrate_bulb_entities(hass, entry)
        registry = er.async_get(hass)
        address = entry.data[CONF_ADDRESS].upper()
        entity_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{address}_diy_catalog"
        )
        if entity_id is not None:
            registry.async_remove(entity_id)
    hass.config_entries.async_update_entry(
        entry, minor_version=CONFIG_ENTRY_MINOR_VERSION
    )
    return True


def _migrate_bulb_entities(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Disable early bulb lights and retire unused legacy entities."""
    registry = er.async_get(hass)
    prefix = f"{entry.data[CONF_ADDRESS].upper()}_bulb_"
    bulb_fields = {"light": "light", "number": "brightness", "text": "color"}
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity.platform != DOMAIN or not entity.unique_id.startswith(prefix):
            continue
        position, _, field = entity.unique_id.removeprefix(prefix).partition("_")
        if not position.isdecimal() or bulb_fields.get(entity.domain) != field:
            continue
        if entity.domain == "light":
            if entity.disabled_by is None:
                registry.async_update_entity(
                    entity.entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION
                )
        elif entity.disabled_by is not None:
            registry.async_remove(entity.entity_id)
        elif entity.hidden_by is None:
            registry.async_update_entity(
                entity.entity_id, hidden_by=er.RegistryEntryHider.INTEGRATION
            )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up an individual device."""
    # Failed setup can leave a backend that still needs disconnecting. HA
    # drains on-unload callbacks on setup failure, so keep its owner in the
    # entry and clean it before replacing it on a subsequent setup attempt.
    if previous := getattr(entry, "runtime_data", None):
        try:
            await previous.async_shutdown()
        except UpdateFailed as err:
            raise ConfigEntryNotReady(
                "Previous BLE session still needs cleanup"
            ) from err
    coordinator = GoveeBLECoordinator(hass, entry)
    entry.runtime_data = coordinator
    try:
        scenes = coordinator.scenes
        if scenes is not None:
            await scenes.async_load()
        if coordinator.custom_editor is not None:
            await coordinator.custom_editor.async_load()
        await coordinator.async_config_entry_first_refresh()
        if coordinator.custom_editor is not None:
            _remove_obsolete_custom_entities(hass, entry)
        platforms = H702A_PLATFORMS if coordinator.model == "H702A" else PLATFORMS
        await hass.config_entries.async_forward_entry_setups(entry, platforms)
        if scenes is not None:
            scenes.session.start(coordinator.async_update_listeners)
            if entry.options.get(CONF_SCENE_SYNC, DEFAULT_SCENE_SYNC):
                scenes.start(coordinator.async_update_listeners)
    except BaseException:
        try:
            await coordinator.async_shutdown()
        except Exception as err:  # noqa: BLE001 - preserve the initiating setup error
            _LOGGER.debug("Setup cleanup retained error=%s", type(err).__name__)
        raise
    return True


def _remove_obsolete_custom_entities(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the draft editor's superseded final-block duration controls."""
    registry = er.async_get(hass)
    address = entry.data[CONF_ADDRESS].upper()
    for platform, field in (("number", "duration"), ("switch", "continuous")):
        entity_id = registry.async_get_entity_id(
            platform, DOMAIN, f"{address}_custom_block_3_{field}"
        )
        if entity_id is not None:
            registered = registry.async_get(entity_id)
            if registered is not None and registered.config_entry_id == entry.entry_id:
                registry.async_remove(entity_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload an individual device."""
    platforms = H702A_PLATFORMS if entry.data[CONF_MODEL] == "H702A" else PLATFORMS
    if not await hass.config_entries.async_unload_platforms(entry, platforms):
        return False
    await entry.runtime_data.async_shutdown()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Allow Home Assistant to offer the device again after removal."""
    if entry.data[CONF_MODEL] in ("H7102", "H7126"):
        await CustomScheduleEditor(
            hass, entry.entry_id, entry.data[CONF_MODEL]
        ).async_remove()
    elif entry.data[CONF_MODEL] == "H702A":
        await async_remove_scene_cache(hass, entry)
    bluetooth.async_rediscover_address(hass, entry.data[CONF_ADDRESS])
