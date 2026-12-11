"""Config flow for ANWB Laadpas."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import aiohttp
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import (
    async_create_clientsession,
    async_get_clientsession,
)
from homeassistant.helpers.selector import (
    BooleanSelector,
    LocationSelector,
    LocationSelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
import voluptuous as vol

from . import AnwbLaadpasConfigEntry
from .api import (
    AnwbLaadpasClient,
    ApiError,
    AuthConfig,
    AuthError,
    InvalidCredentials,
    InvalidRedirectUrl,
    InvalidTwoFactorCode,
    PasswordLogin,
    PkceLogin,
    app_auth_config,
    async_discover_auth_config,
    async_exchange_code,
    build_authorize_url,
    parse_redirect_url,
)
from .const import (
    APP_CLIENT_ID,
    CONF_APP_REFRESH_TOKEN,
    CONF_AUTH_CONFIG,
    CONF_AUTO_DOWNLOAD,
    CONF_AVAILABILITY_INTERVAL,
    CONF_CARD_NAMES,
    CONF_CHARGER_AREA,
    CONF_CHARGER_LOCATIONS,
    CONF_REFRESH_TOKEN,
    CONF_SCAN_INTERVAL,
    DEFAULT_AVAILABILITY_INTERVAL_MIN,
    DEFAULT_CHARGER_RADIUS_KM,
    DEFAULT_SCAN_INTERVAL_MIN,
    DOMAIN,
    MAX_AVAILABILITY_INTERVAL_MIN,
    MAX_SCAN_INTERVAL_MIN,
    MIN_AVAILABILITY_INTERVAL_MIN,
    MIN_SCAN_INTERVAL_MIN,
    NEARBY_LIMIT,
)
from .models import ChargeLocation

_LOGGER = logging.getLogger(__name__)

CONF_REDIRECT_URL = "redirect_url"
CONF_CODE = "code"
TITLE = "ANWB Laadpas"


class AnwbLaadpasConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for ANWB Laadpas."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the flow."""
        self._auth_config: AuthConfig | None = None
        self._login: PkceLogin | None = None
        self._password_login: PasswordLogin | None = None
        self._login_session: aiohttp.ClientSession | None = None
        self._email: str | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: AnwbLaadpasConfigEntry) -> OptionsFlow:
        """Return the options flow."""
        return AnwbLaadpasOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Discover the login settings and let the user pick a method."""
        try:
            self._auth_config = await async_discover_auth_config(
                async_get_clientsession(self.hass)
            )
        except ApiError as err:
            _LOGGER.warning("Could not discover ANWB Laadpas settings: %s", err)
            return self.async_abort(reason="cannot_connect")
        return self.async_show_menu(
            step_id="user", menu_options=["password", "login", "token"]
        )

    async def async_step_password(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Log in with e-mail address and password."""
        assert self._auth_config is not None
        errors: dict[str, str] = {}

        if user_input is not None:
            self._email = user_input[CONF_EMAIL].strip()
            if self._login_session is None:
                # A session of its own: the login cookies must not end up in
                # the shared session. PasswordLogin keeps them itself.
                self._login_session = async_create_clientsession(
                    self.hass,
                    auto_cleanup=False,
                    cookie_jar=aiohttp.DummyCookieJar(),
                )
            self._password_login = PasswordLogin(
                self._login_session,
                self._auth_config,
                timezone=str(self.hass.config.time_zone),
            )
            try:
                needs_code = await self._password_login.async_submit_credentials(
                    self._email, user_input[CONF_PASSWORD]
                )
            except InvalidCredentials:
                errors["base"] = "invalid_credentials"
            except (ApiError, InvalidRedirectUrl):
                errors["base"] = "cannot_connect"
            else:
                if needs_code:
                    return await self.async_step_code()
                return await self._async_finish_password_login()

        return self.async_show_form(
            step_id="password",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Required(CONF_EMAIL): TextSelector(
                            TextSelectorConfig(
                                type=TextSelectorType.EMAIL, autocomplete="username"
                            )
                        ),
                        vol.Required(CONF_PASSWORD): TextSelector(
                            TextSelectorConfig(
                                type=TextSelectorType.PASSWORD,
                                autocomplete="current-password",
                            )
                        ),
                    }
                ),
                {CONF_EMAIL: self._email} if self._email else {},
            ),
            errors=errors,
        )

    async def async_step_code(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Enter the verification code that was e-mailed.

        Submitting without a code asks for a new one.
        """
        assert self._password_login is not None
        errors: dict[str, str] = {}
        step_id = "code"

        if user_input is not None:
            code = (user_input.get(CONF_CODE) or "").strip()
            try:
                if code:
                    await self._password_login.async_submit_code(code)
                else:
                    await self._password_login.async_resend_code()
                    step_id = "code_resent"
            except InvalidTwoFactorCode:
                errors["base"] = "invalid_two_factor_code"
            except (ApiError, InvalidRedirectUrl):
                errors["base"] = "cannot_connect"
            else:
                if not self._password_login.needs_code:
                    return await self._async_finish_password_login()

        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_CODE): TextSelector(
                        TextSelectorConfig(autocomplete="one-time-code")
                    ),
                }
            ),
            description_placeholders={"email": self._email or ""},
            errors=errors,
        )

    async_step_code_resent = async_step_code

    async def _async_finish_password_login(self) -> ConfigFlowResult:
        """Exchange the code from the password login and finish the flow."""
        assert self._auth_config is not None
        assert self._password_login is not None
        try:
            tokens = await self._password_login.async_exchange_code()
        except AuthError:
            return self.async_abort(reason="invalid_auth")
        except ApiError:
            return self.async_abort(reason="cannot_connect")
        if not tokens.get("refresh_token"):
            return self.async_abort(reason="no_refresh_token")
        client = AnwbLaadpasClient(
            async_get_clientsession(self.hass),
            self._auth_config,
            tokens["refresh_token"],
            access_token=tokens["access_token"],
        )
        return await self._async_finish(
            client, app_refresh_token=await self._async_app_login()
        )

    async def _async_app_login(self) -> str | None:
        """Log in to the mobile app's client too, for charger availability.

        Uses the session of the password login, so nothing is asked again.
        Returns its refresh token, or None when that did not work.
        """
        assert self._auth_config is not None
        assert self._password_login is not None
        if not APP_CLIENT_ID:
            return None
        try:
            tokens = await self._password_login.async_login_other_client(
                app_auth_config(self._auth_config)
            )
        except (ApiError, AuthError, InvalidRedirectUrl) as err:
            _LOGGER.warning("Charger availability is not available: %s", err)
            return None
        return tokens.get("refresh_token")

    @callback
    def async_remove(self) -> None:
        """Release the login session when the flow ends."""
        if self._login_session is not None:
            self._login_session.detach()
            self._login_session = None

    async def async_step_login(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Log in via the browser and paste the URL you land on."""
        assert self._auth_config is not None
        errors: dict[str, str] = {}

        if user_input is not None and self._login is not None:
            session = async_get_clientsession(self.hass)
            try:
                code = parse_redirect_url(
                    user_input[CONF_REDIRECT_URL], self._login.state
                )
                tokens = await async_exchange_code(
                    session, self._auth_config, code, self._login.verifier
                )
            except InvalidRedirectUrl:
                errors["base"] = "invalid_redirect_url"
            except AuthError:
                # The code is used or expired: start over with a new login.
                errors["base"] = "invalid_code"
                self._login = None
            except ApiError:
                errors["base"] = "cannot_connect"
            else:
                if not tokens.get("refresh_token"):
                    return self.async_abort(reason="no_refresh_token")
                client = AnwbLaadpasClient(
                    session,
                    self._auth_config,
                    tokens["refresh_token"],
                    access_token=tokens["access_token"],
                )
                return await self._async_finish(client)

        if self._login is None:
            self._login = PkceLogin.generate()

        return self.async_show_form(
            step_id="login",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_REDIRECT_URL): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.URL)
                    )
                }
            ),
            description_placeholders={
                "authorize_url": build_authorize_url(self._auth_config, self._login)
            },
            errors=errors,
        )

    async def async_step_token(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Paste a refresh token copied from the browser."""
        assert self._auth_config is not None
        errors: dict[str, str] = {}

        if user_input is not None:
            client = AnwbLaadpasClient(
                async_get_clientsession(self.hass),
                self._auth_config,
                user_input[CONF_REFRESH_TOKEN].strip(),
            )
            try:
                # This rotates the token; the client keeps the new one.
                await client.async_refresh_access_token()
            except AuthError:
                errors["base"] = "invalid_auth"
            except ApiError:
                errors["base"] = "cannot_connect"
            else:
                return await self._async_finish(client)

        return self.async_show_form(
            step_id="token",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_REFRESH_TOKEN): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    )
                }
            ),
            errors=errors,
        )

    async def _async_finish(
        self, client: AnwbLaadpasClient, app_refresh_token: str | None = None
    ) -> ConfigFlowResult:
        """Validate access to the sessions and create or update the entry."""
        try:
            user_id = await client.async_get_user_id()
            await client.async_get_sessions(0, 1)
        except AuthError:
            return self.async_abort(reason="invalid_auth")
        except ApiError:
            return self.async_abort(reason="cannot_connect")

        await self.async_set_unique_id(user_id)
        data = {
            CONF_REFRESH_TOKEN: client.refresh_token,
            CONF_AUTH_CONFIG: client.config.as_dict(),
        }
        if app_refresh_token:
            data[CONF_APP_REFRESH_TOKEN] = app_refresh_token
        if self.source in (SOURCE_REAUTH, SOURCE_RECONFIGURE):
            self._abort_if_unique_id_mismatch(reason="wrong_account")
            entry = (
                self._get_reauth_entry()
                if self.source == SOURCE_REAUTH
                else self._get_reconfigure_entry()
            )
            return self.async_update_reload_and_abort(entry, data_updates=data)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=TITLE, data=data)

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start reauthentication when the refresh token stopped working."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Explain why a new login is needed, then show the login methods."""
        if user_input is None:
            return self.async_show_form(step_id="reauth_confirm")
        return await self.async_step_user()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Log in again, for example to enable charger availability."""
        return await self.async_step_user()


class AnwbLaadpasOptionsFlow(OptionsFlow):
    """Polling interval, names for the charging cards and chargers to follow."""

    def __init__(self) -> None:
        """Initialize the options flow."""
        self._options: dict[str, Any] = {}
        self._nearby: list[ChargeLocation] = []

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the options."""
        entry: AnwbLaadpasConfigEntry = self.config_entry
        coordinator = getattr(entry, "runtime_data", None)
        cards: dict[str, str | None] = (
            coordinator.data.cards if coordinator and coordinator.data else {}
        )
        names: dict[str, str] = dict(entry.options.get(CONF_CARD_NAMES, {}))
        # One text field per card, labelled with the card number.
        field_to_card = {
            (number or card_id): card_id for card_id, number in cards.items()
        }

        if user_input is not None:
            card_names = {
                field_to_card[field]: value.strip()
                for field, value in user_input.items()
                if field in field_to_card and value and value.strip()
            }
            self._options = {
                **entry.options,
                CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL]),
                CONF_AUTO_DOWNLOAD: bool(user_input.get(CONF_AUTO_DOWNLOAD, False)),
                CONF_CARD_NAMES: card_names,
            }
            if coordinator is not None and coordinator.availability is not None:
                return await self.async_step_chargers()
            return self.async_create_entry(data=self._options)

        schema: dict[Any, Any] = {
            vol.Required(
                CONF_SCAN_INTERVAL,
                default=entry.options.get(
                    CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL_MIN
                ),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=MIN_SCAN_INTERVAL_MIN,
                    max=MAX_SCAN_INTERVAL_MIN,
                    step=1,
                    unit_of_measurement="min",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_AUTO_DOWNLOAD,
                default=entry.options.get(CONF_AUTO_DOWNLOAD, False),
            ): BooleanSelector(),
        }
        for field, card_id in field_to_card.items():
            current = names.get(card_id)
            key = (
                vol.Optional(field, description={"suggested_value": current})
                if current
                else vol.Optional(field)
            )
            schema[key] = TextSelector()

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(schema),
            description_placeholders={"card_count": str(len(field_to_card))},
        )

    async def async_step_chargers(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the area to look for public chargers."""
        entry: AnwbLaadpasConfigEntry = self.config_entry
        availability = entry.runtime_data.availability
        assert availability is not None
        errors: dict[str, str] = {}

        if user_input is not None:
            area = user_input[CONF_CHARGER_AREA]
            try:
                self._nearby = await availability.client.async_get_nearby_locations(
                    area["latitude"],
                    area["longitude"],
                    int(area["radius"]),
                    NEARBY_LIMIT,
                )
            except AuthError:
                errors["base"] = "invalid_auth"
            except ApiError:
                errors["base"] = "cannot_connect"
            else:
                self._options[CONF_CHARGER_AREA] = {
                    "latitude": area["latitude"],
                    "longitude": area["longitude"],
                    "radius": int(area["radius"]),
                }
                self._options[CONF_AVAILABILITY_INTERVAL] = int(
                    user_input[CONF_AVAILABILITY_INTERVAL]
                )
                return await self.async_step_charger_locations()

        area = entry.options.get(CONF_CHARGER_AREA) or {
            "latitude": self.hass.config.latitude,
            "longitude": self.hass.config.longitude,
            "radius": DEFAULT_CHARGER_RADIUS_KM * 1000,
        }
        return self.async_show_form(
            step_id="chargers",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_CHARGER_AREA, default=area): LocationSelector(
                        LocationSelectorConfig(radius=True, icon="mdi:ev-station")
                    ),
                    vol.Required(
                        CONF_AVAILABILITY_INTERVAL,
                        default=entry.options.get(
                            CONF_AVAILABILITY_INTERVAL,
                            DEFAULT_AVAILABILITY_INTERVAL_MIN,
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=MIN_AVAILABILITY_INTERVAL_MIN,
                            max=MAX_AVAILABILITY_INTERVAL_MIN,
                            step=1,
                            unit_of_measurement="min",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_charger_locations(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick the charging locations to follow from the nearest ones."""
        entry: AnwbLaadpasConfigEntry = self.config_entry
        if user_input is not None:
            self._options[CONF_CHARGER_LOCATIONS] = list(
                user_input.get(CONF_CHARGER_LOCATIONS) or []
            )
            return self.async_create_entry(data=self._options)

        options = [
            SelectOptionDict(value=location.id, label=_location_label(location))
            for location in self._nearby
        ]
        current = list(entry.options.get(CONF_CHARGER_LOCATIONS) or [])
        # Keep followed locations that are outside the new area selectable.
        known = {option["value"] for option in options}
        availability = entry.runtime_data.availability
        for location_id in current:
            if location_id not in known:
                location = (
                    (availability.data or {}).get(location_id) if availability else None
                )
                options.append(
                    SelectOptionDict(
                        value=location_id,
                        label=_location_label(location) if location else location_id,
                    )
                )
        return self.async_show_form(
            step_id="charger_locations",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_CHARGER_LOCATIONS, default=current
                    ): SelectSelector(
                        SelectSelectorConfig(options=options, multiple=True)
                    ),
                }
            ),
            description_placeholders={"count": str(len(self._nearby))},
        )


def _location_label(location: ChargeLocation) -> str:
    """Return e.g. 'Main Street 1, Town · 120 m · 1 of 2 free'."""
    parts = [", ".join(p for p in (location.address, location.city) if p)]
    if location.operator:
        parts.append(location.operator)
    if location.distance_m is not None:
        parts.append(f"{round(location.distance_m)} m")
    parts.append(f"{location.available_count}/{len(location.charge_points)} free")
    return " · ".join(p for p in parts if p)
