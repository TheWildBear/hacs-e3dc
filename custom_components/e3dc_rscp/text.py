"""E3DC text platform for editable eMobility card fields."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.text import TextEntity, TextEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import E3DCCoordinator
from .emobility import card_data_key

_LOGGER = logging.getLogger(__name__)

_EMOBILITY_TEXT_FIELDS = (
    ("name", "emobility-card-name", "mdi:card-account-details"),
    ("description", "emobility-card-description", "mdi:text-box-edit"),
)


def _build_new_emobility_texts(
    coordinator: E3DCCoordinator, known_keys: set[str], uid: str
) -> list[E3DCText]:
    """Build text entities for eMobility cards without editable fields yet."""
    storage_id = coordinator.emobility_storage_id
    if not coordinator.emobility_enabled or storage_id is None:
        return []
    new_entities: list[E3DCText] = []
    for card in coordinator.emobility_cards:
        rfid = str(card["rfid"])
        first_key = card_data_key(storage_id, rfid, "name")
        if first_key in known_keys:
            continue
        device_info = coordinator.emobility_device_info(card)
        for field, translation_key, icon in _EMOBILITY_TEXT_FIELDS:
            key = card_data_key(storage_id, rfid, field)
            known_keys.add(key)
            description = TextEntityDescription(
                key=key,
                translation_key=translation_key,
                icon=icon,
                entity_category=EntityCategory.CONFIG,
                native_max=255,
            )
            new_entities.append(
                E3DCText(
                    coordinator,
                    description,
                    uid,
                    device_info,
                    rfid,
                    field,
                )
            )
    return new_entities


def _register_emobility_text_listener(
    entry: ConfigEntry,
    coordinator: E3DCCoordinator,
    known_keys: set[str],
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add text entities for cards that appear after setup."""
    if not coordinator.emobility_enabled:
        return
    assert isinstance(entry.unique_id, str)

    @callback
    def _async_add_new_emobility_texts() -> None:
        new_entities = _build_new_emobility_texts(
            coordinator, known_keys, entry.unique_id
        )
        if new_entities:
            async_add_entities(new_entities)

    entry.async_on_unload(
        coordinator.async_add_listener(_async_add_new_emobility_texts)
    )


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Initialize the E3DC text platform."""
    assert isinstance(entry.unique_id, str)
    coordinator: E3DCCoordinator = hass.data[DOMAIN][entry.unique_id]
    known_keys: set[str] = set()
    entities = _build_new_emobility_texts(coordinator, known_keys, entry.unique_id)
    async_add_entities(entities)
    _register_emobility_text_listener(
        entry, coordinator, known_keys, async_add_entities
    )


class E3DCText(CoordinatorEntity, TextEntity):
    """Editable eMobility card field."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: E3DCCoordinator,
        description: TextEntityDescription,
        uid: str,
        device_info: DeviceInfo | None,
        rfid: str,
        field: str,
    ) -> None:
        """Initialize the text entity."""
        super().__init__(coordinator)
        self.coordinator: E3DCCoordinator = coordinator
        self.entity_description = description
        self._attr_unique_id = f"{uid}_{description.key}"
        self._deviceInfo = device_info or coordinator.device_info()
        self._rfid = rfid
        self._field = field

    @property
    def native_value(self) -> str | None:
        """Return the current card field value."""
        value: Any = self.coordinator.data.get(self.entity_description.key)
        if value is None:
            return ""
        return str(value)

    @property
    def device_info(self) -> DeviceInfo:
        """Return the device information."""
        return self._deviceInfo

    async def async_set_value(self, value: str) -> None:
        """Persist a card field change and update the entity on success."""
        if self._field == "name":
            await self.coordinator.async_update_emobility_card(self._rfid, name=value)
        else:
            await self.coordinator.async_update_emobility_card(
                self._rfid, description=value
            )
        self.async_write_ha_state()
