"""UI configuration and Bluetooth discovery for Govee BLE devices."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from govee_ble_client.account import GoveeAccountLogin
from govee_ble_client.exceptions import (
    GoveeAccountLoginError,
    GoveeVerificationRequiredError,
)
from homeassistant.components import bluetooth
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_ADDRESS, CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowHandler
from homeassistant.helpers.selector import (
    BooleanSelector,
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

from .account import ACCOUNT_SESSION_FIELDS, session_options
from .cloud import async_find_h702a_devices
from .const import (
    CONF_ACCOUNT_TOKEN,
    CONF_API_KEY,
    CONF_CLIENT_ID,
    CONF_GOVEE_DEVICE_ID,
    CONF_MANAGED_ACCOUNT,
    CONF_MODEL,
    CONF_POLL_INTERVAL,
    CONF_SCENE_INTERVAL,
    CONF_SCENE_SYNC,
    CONFIG_ENTRY_MINOR_VERSION,
    DEFAULT_SCENE_INTERVAL,
    DEFAULT_SCENE_SYNC,
    DOMAIN,
    MAX_POLL_INTERVAL,
    MAX_SCENE_INTERVAL,
    MIN_POLL_INTERVAL,
    MIN_SCENE_INTERVAL,
    SUPPORTED_MODELS,
)
from .polling import poll_interval_seconds, validate_poll_interval

MODEL_NAMES = {
    "H5179": "Govee Temperature & Humidity Sensor (H5179)",
    "H702A": "Govee Outdoor String Lights (H702A)",
    "H7102": "Govee Tower Fan (H7102)",
    "H7126": "Govee Air Purifier (H7126)",
}
_CHOOSE_ACCOUNT_DEVICE = "choose_account_device"
_DISCONNECT_ACCOUNT = "disconnect_account"


def _account_fields(values: Mapping[str, Any]) -> dict:
    """Build the optional account fields for setup and reconfiguration."""
    return {
        vol.Optional(
            CONF_EMAIL, description={"suggested_value": values.get(CONF_EMAIL, "")}
        ): TextSelector(TextSelectorConfig(type=TextSelectorType.EMAIL)),
        vol.Optional(CONF_PASSWORD): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
        vol.Optional(
            CONF_API_KEY, description={"suggested_value": values.get(CONF_API_KEY, "")}
        ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
    }


def _cloud_device_schema(
    devices: dict[str, str], *, required: bool = True
) -> vol.Schema:
    """Show account device names and identify duplicate names by device ID."""
    options = [
        SelectOptionDict(value=device_id, label=f"{name} ({device_id})")
        for device_id, name in sorted(
            devices.items(), key=lambda item: (item[1].casefold(), item[0])
        )
    ]
    field = (
        vol.Required(CONF_GOVEE_DEVICE_ID)
        if required
        else vol.Optional(CONF_GOVEE_DEVICE_ID)
    )
    return vol.Schema({field: SelectSelector(SelectSelectorConfig(options=options))})


def model_from_name(name: str | None) -> str | None:
    """Only offer models with a verified client profile."""
    value = (name or "").upper()
    if "GV5179" in value:
        return "H5179"
    return next((model for model in SUPPORTED_MODELS if model in value), None)


def friendly_name(name: str | None) -> str:
    """Describe the model instead of its Bluetooth broadcast name."""
    model = model_from_name(name)
    return MODEL_NAMES[model] if model else name or "Govee device"


class _AccountSignInFlow(FlowHandler):
    """Share Govee Home sign-in between initial setup and device settings."""

    async def _async_account_login(
        self, user_input: dict, errors: dict[str, str]
    ) -> ConfigFlowResult | None:
        email = user_input.get(CONF_EMAIL, "").strip()
        password = user_input.get(CONF_PASSWORD, "")
        if not (email or password):
            return None
        if not email:
            errors[CONF_EMAIL] = "email_required"
            return None
        if not password:
            errors[CONF_PASSWORD] = "password_required"
            return None

        self._login = GoveeAccountLogin()
        try:
            credentials = await self._login.login(email, password)
        except GoveeVerificationRequiredError:
            try:
                await self._login.request_verification(email)
            except (GoveeAccountLoginError, TimeoutError, OSError, ValueError):
                errors["base"] = "verification_failed"
            else:
                self._email = email
                self._password = password
                return await self.async_step_account_verify()
        except (GoveeAccountLoginError, TimeoutError, OSError, ValueError):
            errors["base"] = "account_login_failed"
        else:
            return await self._async_signed_in(session_options(credentials))
        return None

    async def async_step_account_verify(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        errors = {}
        if user_input is not None:
            if not (code := user_input["code"].strip()):
                errors["code"] = "invalid_verification_code"
            else:
                try:
                    credentials = await self._login.login(
                        self._email, self._password, code=code
                    )
                except GoveeVerificationRequiredError:
                    errors["code"] = "invalid_verification_code"
                except (GoveeAccountLoginError, TimeoutError, OSError, ValueError):
                    errors["base"] = "account_login_failed"
                else:
                    del self._email, self._password
                    return await self._async_signed_in(session_options(credentials))
        return self.async_show_form(
            step_id="account_verify",
            data_schema=vol.Schema({vol.Required("code"): TextSelector()}),
            errors=errors,
        )

    async def _async_signed_in(self, session: dict) -> ConfigFlowResult:
        self._pending_options = {
            **{
                key: value
                for key, value in self._pending_options.items()
                if key not in (*ACCOUNT_SESSION_FIELDS, CONF_GOVEE_DEVICE_ID)
            },
            **session,
        }
        return await self.async_step_account_devices({})

    async def async_step_account_devices(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        errors = {}
        if user_input is not None:
            options = self._pending_options
            try:
                self._cloud_devices = await async_find_h702a_devices(
                    self.hass,
                    account_token=options[CONF_ACCOUNT_TOKEN],
                    api_key="",
                    client_id=options[CONF_CLIENT_ID],
                )
            except ValueError:
                errors["base"] = "cloud_devices_unavailable"
            else:
                if self._cloud_devices:
                    return await self.async_step_cloud_device()
                errors["base"] = "no_cloud_h702a"
        return self.async_show_form(step_id="account_devices", errors=errors)


class GoveeBLEConfigFlow(_AccountSignInFlow, ConfigFlow, domain=DOMAIN):
    """Create a separate entry for each physical Bluetooth address."""

    VERSION = 1
    MINOR_VERSION = CONFIG_ENTRY_MINOR_VERSION

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> GoveeBLEOptionsFlow:
        """Offer settings for this individual device entry."""
        return GoveeBLEOptionsFlow()

    def __init__(self) -> None:
        self._discovery: bluetooth.BluetoothServiceInfoBleak | None = None
        self._pending_options: dict = {}
        self._cloud_devices: dict[str, str] = {}

    async def async_step_bluetooth(
        self, discovery_info: bluetooth.BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Offer a discovered, connectable supported model."""
        model = model_from_name(discovery_info.name)
        if model is None or not discovery_info.connectable:
            return self.async_abort(reason="not_supported")
        await self.async_set_unique_id(discovery_info.address.upper())
        self._abort_if_unique_id_configured()
        self._discovery = discovery_info
        self.context["title_placeholders"] = {
            "name": friendly_name(discovery_info.name)
        }
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Confirm a Bluetooth discovery."""
        assert self._discovery is not None
        if user_input is not None:
            if model_from_name(self._discovery.name) == "H702A":
                return await self.async_step_scene_account()
            return self._finish_setup()
        return self.async_show_form(
            step_id="confirm",
            description_placeholders={"name": friendly_name(self._discovery.name)},
        )

    async def async_step_scene_account(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Optionally configure credentials for personal DIY presets."""
        errors = {}
        if user_input is not None:
            api_key = user_input.get(CONF_API_KEY, "").strip()
            self._pending_options = {CONF_API_KEY: api_key} if api_key else {}
            if result := await self._async_account_login(user_input, errors):
                return result
            if not errors:
                if not api_key:
                    return self._finish_setup()
                try:
                    self._cloud_devices = await async_find_h702a_devices(
                        self.hass, account_token="", api_key=api_key
                    )
                except ValueError:
                    errors["base"] = "cloud_devices_unavailable"
                else:
                    if self._cloud_devices:
                        return await self.async_step_cloud_device()
                    errors["base"] = "no_cloud_h702a"
        return self.async_show_form(
            step_id="scene_account",
            data_schema=vol.Schema(_account_fields(user_input or {})),
            errors=errors,
        )

    async def async_step_cloud_device(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Pick the account device or finish setup without credentials."""
        errors = {}
        if user_input is not None:
            device_id = user_input.get(CONF_GOVEE_DEVICE_ID)
            if not device_id:
                return self._finish_setup()
            if device_id in self._cloud_devices:
                return self._finish_setup(
                    {**self._pending_options, CONF_GOVEE_DEVICE_ID: device_id}
                )
            errors[CONF_GOVEE_DEVICE_ID] = "cloud_device_missing"
        return self.async_show_form(
            step_id="cloud_device",
            data_schema=_cloud_device_schema(self._cloud_devices, required=False),
            errors=errors,
        )

    @callback
    def _finish_setup(
        self, options: Mapping[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Create the local entry and store optional account settings in options."""
        assert self._discovery is not None
        model = model_from_name(self._discovery.name)
        assert model is not None
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=self._discovery.name or f"Govee {model}",
            data={CONF_ADDRESS: self._discovery.address, CONF_MODEL: model},
            options=options,
        )

    async def async_step_user(self, user_input: dict | None = None) -> ConfigFlowResult:
        """Pick a device from Home Assistant's shared Bluetooth scanner."""

        def discovered() -> dict[str, bluetooth.BluetoothServiceInfoBleak]:
            configured = {
                unique_id.upper()
                for unique_id in self._async_current_ids(include_ignore=False)
                if unique_id is not None
            }
            return {
                info.address: info
                for info in bluetooth.async_discovered_service_info(self.hass)
                if info.connectable
                and model_from_name(info.name)
                and info.address.upper() not in configured
            }

        devices = discovered()
        if user_input is None and not devices:
            await bluetooth.async_request_active_scan(self.hass, 5)
            devices = discovered()
        if user_input is not None:
            address = user_input[CONF_ADDRESS]
            info = devices.get(address)
            if info is None:
                return self.async_show_form(
                    step_id="user",
                    data_schema=self._schema(devices),
                    errors={"base": "device_missing"},
                )
            return await self.async_step_bluetooth(info)
        if not devices:
            return self.async_abort(reason="no_devices_found")
        return self.async_show_form(step_id="user", data_schema=self._schema(devices))

    @staticmethod
    def _schema(devices: dict[str, bluetooth.BluetoothServiceInfoBleak]) -> vol.Schema:
        options = [
            SelectOptionDict(
                value=address, label=f"{friendly_name(info.name)} ({address})"
            )
            for address, info in sorted(devices.items())
        ]
        return vol.Schema(
            {
                vol.Required(CONF_ADDRESS): SelectSelector(
                    SelectSelectorConfig(options=options)
                )
            }
        )


class GoveeBLEOptionsFlow(_AccountSignInFlow, OptionsFlowWithReload):
    """Save polling preferences and reload only this device."""

    def __init__(self) -> None:
        self._pending_options: dict = {}
        self._cloud_devices: dict[str, str] = {}

    async def async_step_init(self, user_input: dict | None = None) -> ConfigFlowResult:
        """Configure how often to read the device over Bluetooth."""
        options = self.config_entry.options
        h702a = self.config_entry.data.get(CONF_MODEL) == "H702A"
        errors = {}
        if user_input is not None:
            try:
                interval = validate_poll_interval(user_input.get(CONF_POLL_INTERVAL))
            except ValueError:
                errors[CONF_POLL_INTERVAL] = "invalid_poll_interval"
            if h702a:
                fields = (
                    CONF_API_KEY,
                    *ACCOUNT_SESSION_FIELDS,
                    CONF_GOVEE_DEVICE_ID,
                )
                api_key = user_input.get(CONF_API_KEY, "").strip()
                scene = {CONF_API_KEY: api_key}
                if not user_input.get(_DISCONNECT_ACCOUNT):
                    scene.update(
                        {
                            key: options[key]
                            for key in ACCOUNT_SESSION_FIELDS
                            if key in options
                        }
                    )
                token = scene.get(CONF_ACCOUNT_TOKEN, "")
                client_id = scene.get(CONF_CLIENT_ID)
                if (
                    options.get(CONF_GOVEE_DEVICE_ID)
                    and not user_input.get(_CHOOSE_ACCOUNT_DEVICE)
                    and (api_key or token)
                    and api_key == options.get(CONF_API_KEY, "")
                    and token == options.get(CONF_ACCOUNT_TOKEN, "")
                ):
                    scene[CONF_GOVEE_DEVICE_ID] = options[CONF_GOVEE_DEVICE_ID]
                scene[CONF_SCENE_SYNC] = user_input.get(
                    CONF_SCENE_SYNC, options.get(CONF_SCENE_SYNC, DEFAULT_SCENE_SYNC)
                )
                minutes = user_input.get(CONF_SCENE_INTERVAL, DEFAULT_SCENE_INTERVAL)
                if (
                    isinstance(minutes, bool)
                    or not isinstance(minutes, (int, float))
                    or not MIN_SCENE_INTERVAL <= minutes <= MAX_SCENE_INTERVAL
                    or int(minutes) != minutes
                ):
                    errors[CONF_SCENE_INTERVAL] = "invalid_scene_interval"
                else:
                    scene[CONF_SCENE_INTERVAL] = int(minutes)
            else:
                scene = {}
                fields = ()
            if not errors:
                pending = {
                    **{
                        key: value
                        for key, value in options.items()
                        if key not in fields
                    },
                    CONF_POLL_INTERVAL: interval,
                    **{key: value for key, value in scene.items() if value != ""},
                }
                if h702a:
                    self._pending_options = pending
                    if result := await self._async_account_login(user_input, errors):
                        return result
                if not errors:
                    if (
                        h702a
                        and scene[CONF_SCENE_SYNC]
                        and (api_key or token)
                        and CONF_GOVEE_DEVICE_ID not in scene
                    ):
                        try:
                            self._cloud_devices = await async_find_h702a_devices(
                                self.hass,
                                account_token=token,
                                api_key=api_key,
                                **({"client_id": client_id} if client_id else {}),
                            )
                        except ValueError:
                            errors["base"] = "cloud_devices_unavailable"
                        else:
                            if self._cloud_devices:
                                return await self.async_step_cloud_device()
                            errors["base"] = "no_cloud_h702a"
                    else:
                        return self.async_create_entry(title="", data=pending)
            options = {**options, **user_input}
        schema = {
            vol.Required(
                CONF_POLL_INTERVAL, default=poll_interval_seconds(options)
            ): NumberSelector(
                NumberSelectorConfig(
                    min=MIN_POLL_INTERVAL,
                    max=MAX_POLL_INTERVAL,
                    step=1,
                    mode=NumberSelectorMode.BOX,
                    unit_of_measurement="s",
                )
            )
        }
        if h702a:
            schema.update(
                {
                    vol.Optional(
                        CONF_SCENE_SYNC,
                        default=options.get(CONF_SCENE_SYNC, DEFAULT_SCENE_SYNC),
                    ): BooleanSelector(),
                    vol.Optional(
                        CONF_SCENE_INTERVAL,
                        default=options.get(
                            CONF_SCENE_INTERVAL, DEFAULT_SCENE_INTERVAL
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=MIN_SCENE_INTERVAL,
                            max=MAX_SCENE_INTERVAL,
                            step=1,
                            mode=NumberSelectorMode.BOX,
                            unit_of_measurement="min",
                        )
                    ),
                }
            )
            schema.update(_account_fields(options))
            if options.get(CONF_ACCOUNT_TOKEN):
                schema[vol.Optional(_DISCONNECT_ACCOUNT, default=False)] = (
                    BooleanSelector()
                )
            if options.get(CONF_GOVEE_DEVICE_ID):
                schema[vol.Optional(_CHOOSE_ACCOUNT_DEVICE, default=False)] = (
                    BooleanSelector()
                )
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(schema),
            errors=errors,
        )

    async def async_step_cloud_device(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Bind the local light to a device selected from the account."""
        errors = {}
        if user_input is not None:
            device_id = user_input[CONF_GOVEE_DEVICE_ID]
            if device_id in self._cloud_devices:
                options = self._pending_options
                current = self.config_entry.options
                if options.get(CONF_MANAGED_ACCOUNT) and options.get(
                    CONF_CLIENT_ID
                ) == current.get(CONF_CLIENT_ID):
                    # A settings flow can stay open while the runtime rotates tokens.
                    options = {
                        **{
                            key: value
                            for key, value in options.items()
                            if key not in ACCOUNT_SESSION_FIELDS
                        },
                        **{
                            key: current[key]
                            for key in ACCOUNT_SESSION_FIELDS
                            if key in current
                        },
                    }
                return self.async_create_entry(
                    title="",
                    data={**options, CONF_GOVEE_DEVICE_ID: device_id},
                )
            errors[CONF_GOVEE_DEVICE_ID] = "cloud_device_missing"
        return self.async_show_form(
            step_id="cloud_device",
            data_schema=_cloud_device_schema(self._cloud_devices),
            errors=errors,
        )
