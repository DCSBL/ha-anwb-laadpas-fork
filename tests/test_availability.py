"""Tests for the availability of public chargers."""

from __future__ import annotations

import copy
from datetime import timedelta
import json
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.anwb_laadpas.const import (
    APP_API_BASE,
    CONF_APP_REFRESH_TOKEN,
    CONF_AUTH_CONFIG,
    CONF_AVAILABILITY_INTERVAL,
    CONF_CHARGER_AREA,
    CONF_CHARGER_LOCATIONS,
    CONF_REFRESH_TOKEN,
    DOMAIN,
)
from custom_components.anwb_laadpas.models import ChargePoint, evse_status

from .conftest import AUTH_CONFIG, FIXTURES, USER_ID, FakeDeftpower
from .fake_login import CODE, EMAIL, PASSWORD, FakeLoginPages

AREA = {"latitude": 52.0, "longitude": 4.0, "radius": 2000}


class FakeAppApi:
    """The mobile app's API for nearby locations and one location."""

    def __init__(self, mocker: AiohttpClientMocker) -> None:
        """Register the endpoints."""
        self.mocker = mocker
        self.locations: list[dict[str, Any]] = json.loads(
            (FIXTURES / "nearby_locations.json").read_text()
        )
        self.status = 200
        mocker.get(f"{APP_API_BASE}/nearbylocations", side_effect=self._nearby)
        for location in self.locations:
            mocker.get(
                f"{APP_API_BASE}/locations/{location['id']}", side_effect=self._one
            )

    def set_status(self, location_id: str, index: int, status: str) -> None:
        """Change the status of one charge point."""
        location = next(x for x in self.locations if x["id"] == location_id)
        location["evses"][index]["evseStatus"] = status

    def calls(self, path: str) -> list[Any]:
        """Return the calls to a path under the app API."""
        return [c for c in self.mocker.mock_calls if c[1].path.endswith(path)]

    async def _nearby(self, method: str, url: Any, data: Any) -> Any:
        if self.status != 200:
            return AiohttpClientMockResponse(method, url, status=self.status)
        # Only the two nearest fit in the nearby result in these tests.
        return AiohttpClientMockResponse(
            method, url, json={"result": copy.deepcopy(self.locations[:2])}
        )

    async def _one(self, method: str, url: Any, data: Any) -> Any:
        location_id = url.path.rsplit("/", 1)[-1]
        location = next(x for x in self.locations if x["id"] == location_id)
        return AiohttpClientMockResponse(
            method, url, json={"result": copy.deepcopy(location)}
        )


@pytest.fixture
def app_api(aioclient_mock: AiohttpClientMocker) -> FakeAppApi:
    """Return the fake app API."""
    return FakeAppApi(aioclient_mock)


@pytest.fixture
def app_entry() -> MockConfigEntry:
    """Return an entry with the app login and two followed locations."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="ANWB Laadpas",
        unique_id=USER_ID,
        data={
            CONF_REFRESH_TOKEN: "refresh-0",
            CONF_APP_REFRESH_TOKEN: "app-refresh-0",
            CONF_AUTH_CONFIG: dict(AUTH_CONFIG),
        },
        options={
            CONF_CHARGER_AREA: AREA,
            CONF_CHARGER_LOCATIONS: ["loc-1", "loc-3"],
            CONF_AVAILABILITY_INTERVAL: 2,
        },
    )


def test_evse_status_mapping() -> None:
    assert evse_status("AVAILABLE") == "available"
    assert evse_status("OUTOFORDER") == "out_of_order"
    assert evse_status("SOMETHING_NEW") == "unknown"
    assert evse_status(None) == "unknown"
    charge_point = ChargePoint.from_api(
        {"evseId": "X1", "evseStatus": "CHARGING", "connectors": []}
    )
    assert charge_point.uid == "X1"
    assert charge_point.max_power_kw is None


async def test_password_login_also_logs_in_to_the_app(
    hass: HomeAssistant,
    fake_api: FakeDeftpower,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    pages = FakeLoginPages(aioclient_mock, fake_api)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "password"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": EMAIL, "password": PASSWORD}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"code": CODE}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # The app login reused the session: no second password or code.
    assert pages.sso_logins == 2
    assert pages.codes_sent == 1
    assert (
        result["result"].data[CONF_APP_REFRESH_TOKEN]
        == fake_api.app_valid_refresh_token
    )
    assert result["result"].data[CONF_REFRESH_TOKEN] == fake_api.valid_refresh_token


async def test_charger_entities(
    hass: HomeAssistant,
    fake_api: FakeDeftpower,
    app_api: FakeAppApi,
    app_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    app_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(app_entry.entry_id)
    await hass.async_block_till_done()

    free = hass.states.get("sensor.teststraat_1_free_charge_points")
    assert free is not None
    assert free.state == "1"
    assert free.attributes["charge_points"] == 2
    assert free.attributes["operator"] == "Operator A"
    assert free.attributes["distance_m"] == 120
    assert "latitude" not in free.attributes

    assert hass.states.get("binary_sensor.teststraat_1_charger_free").state == "on"
    assert hass.states.get("sensor.teststraat_1_charge_point_nl_tst_e1").state == (
        "charging"
    )
    # Outside the nearby result: fetched by id.
    assert hass.states.get("sensor.snellaadplein_3_free_charge_points").state == "1"
    assert len(app_api.calls("/locations/loc-3")) == 1
    assert len(app_api.calls("/locations/loc-1")) == 0
    # Not followed: no entities.
    assert hass.states.get("sensor.proefweg_2_free_charge_points") is None

    # Every app call carries the API Management header.
    nearby = app_api.calls("/nearbylocations")[0]
    assert "Ocp-Apim-Subscription-Key" in nearby[3]
    assert nearby[1].query["radius"] == "2000"

    app_api.set_status("loc-1", 1, "CHARGING")
    freezer.tick(timedelta(minutes=2, seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.teststraat_1_free_charge_points").state == "0"
    assert hass.states.get("binary_sensor.teststraat_1_charger_free").state == "off"


async def test_charger_api_failure_keeps_sessions(
    hass: HomeAssistant,
    fake_api: FakeDeftpower,
    app_api: FakeAppApi,
    app_entry: MockConfigEntry,
) -> None:
    app_api.status = 500
    app_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(app_entry.entry_id)
    await hass.async_block_till_done()
    assert (
        hass.states.get("sensor.laadlocatie_loc_1_free_charge_points").state
        == "unavailable"
    )
    assert hass.states.get("sensor.anwb_laadpas_sessions") is not None


async def test_no_app_login_no_charger_entities(
    hass: HomeAssistant,
    fake_api: FakeDeftpower,
    app_api: FakeAppApi,
    mock_config_entry: MockConfigEntry,
) -> None:
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert not app_api.calls("/nearbylocations")
    assert not hass.states.async_entity_ids("binary_sensor")


async def test_options_pick_chargers(
    hass: HomeAssistant,
    fake_api: FakeDeftpower,
    app_api: FakeAppApi,
    app_entry: MockConfigEntry,
) -> None:
    app_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(app_entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(app_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"scan_interval": 30, "auto_download_invoices": False}
    )
    assert result["step_id"] == "chargers"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_CHARGER_AREA: {"latitude": 52.1, "longitude": 4.1, "radius": 1500},
            CONF_AVAILABILITY_INTERVAL: 5,
        },
    )
    assert result["step_id"] == "charger_locations"
    labels = {
        o["value"]: o["label"]
        for o in result["data_schema"].schema[CONF_CHARGER_LOCATIONS].config["options"]
    }
    assert (
        labels["loc-1"] == "Teststraat 1, Voorbeeldstad · Operator A · 120 m · 1/2 free"
    )
    # Followed but outside the new area: still listed.
    assert "loc-3" in labels

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_CHARGER_LOCATIONS: ["loc-2"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert app_entry.options[CONF_CHARGER_LOCATIONS] == ["loc-2"]
    assert app_entry.options[CONF_CHARGER_AREA]["radius"] == 1500
    assert app_entry.options["scan_interval"] == 30

    # Reloaded with the new location.
    assert hass.states.get("sensor.proefweg_2_free_charge_points").state == "0"
    assert (
        hass.states.get("sensor.proefweg_2_charge_point_nl_tst_e4").state
        == "out_of_order"
    )


async def test_options_without_app_login_skip_chargers(
    hass: HomeAssistant, fake_api: FakeDeftpower, mock_config_entry: MockConfigEntry
) -> None:
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    result = await hass.config_entries.options.async_init(mock_config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"scan_interval": 30, "auto_download_invoices": False}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_app_token_rotation_is_saved(
    hass: HomeAssistant,
    fake_api: FakeDeftpower,
    app_api: FakeAppApi,
    app_entry: MockConfigEntry,
) -> None:
    app_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(app_entry.entry_id)
    await hass.async_block_till_done()
    assert app_entry.data[CONF_APP_REFRESH_TOKEN] == fake_api.app_valid_refresh_token
    assert app_entry.data[CONF_APP_REFRESH_TOKEN] != "app-refresh-0"


async def test_reconfigure_with_password(
    hass: HomeAssistant,
    fake_api: FakeDeftpower,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    FakeLoginPages(aioclient_mock, fake_api)
    mock_config_entry.add_to_hass(hass)
    result = await mock_config_entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "password"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"email": EMAIL, "password": PASSWORD}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"code": CODE}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert CONF_APP_REFRESH_TOKEN in mock_config_entry.data
