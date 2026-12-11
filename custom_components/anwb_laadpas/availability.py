"""Live availability of the public chargers the user follows."""

from __future__ import annotations

from datetime import timedelta
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)

from .api import AnwbAppClient, ApiError, AuthError
from .const import (
    CONF_AVAILABILITY_INTERVAL,
    CONF_CHARGER_AREA,
    CONF_CHARGER_LOCATIONS,
    DEFAULT_AVAILABILITY_INTERVAL_MIN,
    DOMAIN,
    MANUFACTURER,
    NEARBY_LIMIT,
)
from .entity import via_account
from .models import ChargeLocation

if TYPE_CHECKING:
    from . import AnwbLaadpasConfigEntry
    from .coordinator import AnwbLaadpasCoordinator

_LOGGER = logging.getLogger(__name__)


def availability_options(entry: AnwbLaadpasConfigEntry) -> tuple[Any, ...]:
    """Return the options that decide which entities exist."""
    area = entry.options.get(CONF_CHARGER_AREA) or {}
    return (
        tuple(entry.options.get(CONF_CHARGER_LOCATIONS) or ()),
        tuple(sorted(area.items())),
    )


class AvailabilityCoordinator(DataUpdateCoordinator[dict[str, ChargeLocation]]):
    """Poll the followed charging locations, by location id."""

    config_entry: AnwbLaadpasConfigEntry

    def __init__(
        self,
        hass: Any,
        entry: AnwbLaadpasConfigEntry,
        client: AnwbAppClient,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_availability",
            update_interval=self.interval(entry),
        )
        self.client = client
        self.applied_options = availability_options(entry)

    @staticmethod
    def interval(entry: AnwbLaadpasConfigEntry) -> timedelta:
        """Return the polling interval from the options."""
        return timedelta(
            minutes=entry.options.get(
                CONF_AVAILABILITY_INTERVAL, DEFAULT_AVAILABILITY_INTERVAL_MIN
            )
        )

    @property
    def followed(self) -> list[str]:
        """Return the ids of the followed locations, in the user's order."""
        return list(self.config_entry.options.get(CONF_CHARGER_LOCATIONS) or [])

    async def _async_update_data(self) -> dict[str, ChargeLocation]:
        followed = self.followed
        if not followed:
            return {}
        area = self.config_entry.options.get(CONF_CHARGER_AREA) or {}
        try:
            found: dict[str, ChargeLocation] = {}
            if area:
                # One call usually covers every followed location.
                for location in await self.client.async_get_nearby_locations(
                    area["latitude"],
                    area["longitude"],
                    int(area["radius"]),
                    NEARBY_LIMIT,
                ):
                    if location.id in followed:
                        found[location.id] = location
            for location_id in followed:
                if location_id not in found:
                    found[location_id] = await self.client.async_get_location(
                        location_id
                    )
        except AuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except ApiError as err:
            raise UpdateFailed(str(err)) from err
        return {location_id: found[location_id] for location_id in followed}


def location_device_identifier(
    entry: AnwbLaadpasConfigEntry, location_id: str
) -> tuple[str, str]:
    """Return the device identifier of one charging location."""
    return (DOMAIN, f"{entry.unique_id or entry.entry_id}_location_{location_id}")


class ChargeLocationEntity(CoordinatorEntity[AvailabilityCoordinator]):
    """Base entity for a followed charging location."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: AvailabilityCoordinator,
        main: AnwbLaadpasCoordinator,
        location_id: str,
        key: str,
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self.location_id = location_id
        self._attr_unique_id = (
            f"{entry.unique_id or entry.entry_id}_location_{location_id}_{key}"
        )
        location = (coordinator.data or {}).get(location_id)
        self._attr_device_info = DeviceInfo(
            identifiers={location_device_identifier(entry, location_id)},
            name=location.label if location else f"Laadlocatie {location_id}",
            manufacturer=(location.operator if location else None) or MANUFACTURER,
            model="Laadlocatie",
            **via_account(main),
        )

    @property
    def location(self) -> ChargeLocation | None:
        """Return the latest data of this location."""
        return (self.coordinator.data or {}).get(self.location_id)

    @property
    def available(self) -> bool:
        """Return True when the location is in the latest data."""
        return super().available and self.location is not None
