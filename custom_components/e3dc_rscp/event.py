"""E3DC event platform for eMobility charging session events."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.event import EventEntity, EventEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import E3DCCoordinator

_LOGGER = logging.getLogger(__name__)

EMOBILITY_EVENT_DESCRIPTION = EventEntityDescription(
    key="emobility-session-finished",
    translation_key="emobility-session-finished",
    icon="mdi:ev-station",
    event_types=["finished"],
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Initialize the E3DC event platform."""
    assert isinstance(entry.unique_id, str)
    coordinator: E3DCCoordinator = hass.data[DOMAIN][entry.unique_id]
    if not coordinator.emobility_enabled:
        return
    async_add_entities(
        [
            E3DCEvent(
                coordinator,
                EMOBILITY_EVENT_DESCRIPTION,
                entry.unique_id,
                coordinator.device_info(),
            )
        ]
    )


class E3DCEvent(CoordinatorEntity, EventEntity):
    """Fires an event when a charging session has finished."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: E3DCCoordinator,
        description: EventEntityDescription,
        uid: str,
        device_info: DeviceInfo | None = None,
    ) -> None:
        """Initialize the event entity."""
        super().__init__(coordinator)
        self.coordinator: E3DCCoordinator = coordinator
        self.entity_description = description
        self._attr_unique_id = f"{uid}_{description.key}"
        self._deviceInfo = device_info or coordinator.device_info()

    @property
    def device_info(self) -> DeviceInfo:
        """Return the device information."""
        return self._deviceInfo

    async def async_added_to_hass(self) -> None:
        """Process any events queued during entity setup."""
        await super().async_added_to_hass()
        self._process_emobility_events()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Process newly completed charging sessions."""
        self._process_emobility_events()

    @callback
    def _process_emobility_events(self) -> None:
        events = self.coordinator.pop_emobility_events()
        if not events:
            return
        for event in events:
            event_type = str(event.get("event_type") or "finished")
            attributes: dict[str, Any] | None = event.get("attributes")
            if event_type not in self.event_types:
                event_type = self.event_types[0]
            self._trigger_event(event_type, attributes)
            self.async_write_ha_state()
