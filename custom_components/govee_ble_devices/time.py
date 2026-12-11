"""Time-of-day settings on the H702A."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .light_settings import H702AScheduleTime


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Add times for the four timer slots and the Wake transition."""
    coordinator = entry.runtime_data
    async_add_entities(
        [
            *(H702AScheduleTime(coordinator, "timer_slots", slot) for slot in range(4)),
            H702AScheduleTime(coordinator, "wake_settings"),
        ]
    )
