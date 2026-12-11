"""Per-bulb RGB settings for H702A string lights."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .light_settings import H702ABulbColor, add_bulbs


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Keep previously enabled color controls available to existing automations."""
    add_bulbs(
        entry.runtime_data, async_add_entities, H702ABulbColor, legacy_domain="text"
    )
