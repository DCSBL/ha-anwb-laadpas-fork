"""Binary sensors for ANWB Laadpas: is a followed charger free."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import AnwbLaadpasConfigEntry
from .availability import AvailabilityCoordinator, ChargeLocationEntity
from .coordinator import AnwbLaadpasCoordinator

# Coordinator based, the coordinator serializes updates.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AnwbLaadpasConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a "charger free" sensor per followed location."""
    main = entry.runtime_data
    if (availability := main.availability) is None:
        return
    async_add_entities(
        ChargerFreeBinarySensor(availability, main, location_id)
        for location_id in availability.followed
    )


class ChargerFreeBinarySensor(ChargeLocationEntity, BinarySensorEntity):
    """On when at least one charge point at the location is free."""

    _attr_translation_key = "charger_free"

    def __init__(
        self,
        coordinator: AvailabilityCoordinator,
        main: AnwbLaadpasCoordinator,
        location_id: str,
    ) -> None:
        """Initialize the binary sensor."""
        super().__init__(coordinator, main, location_id, "charger_free")

    @property
    def is_on(self) -> bool | None:
        """Return True when a charge point is free."""
        return self.location.available_count > 0 if self.location else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the number of free charge points."""
        if (location := self.location) is None:
            return None
        return {
            "available": location.available_count,
            "charge_points": len(location.charge_points),
        }
