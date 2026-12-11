"""Device selection must only offer supported devices that can be added."""

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from bleak.backends.device import BLEDevice
from govee_ble_client.account import GoveeAccountCredentials
from govee_ble_client.exceptions import GoveeVerificationRequiredError
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth.match import ble_device_matches
from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.core import HomeAssistant

from custom_components.govee_ble_devices import config_flow
from custom_components.govee_ble_devices.config_flow import GoveeBLEConfigFlow
from custom_components.govee_ble_devices.const import DOMAIN


@pytest.mark.parametrize(
    "broadcast_name",
    [
        "Govee_H5179_ABCD",
        "GV5179_ABCD",
        "GVH5179_ABCD",
        "GVH702A_ABCD",
        "H702A_ABCD",
        "ihoment_H702A_ABCD",
        "GVH7102_ABCD",
        "GVH7126_ABCD",
        "H5179_ABCD",
        "H7102_ABCD",
        "H7126_ABCD",
        "ihoment_H7102_ABCD",
        "ihoment_H7126_ABCD",
    ],
)
async def test_advertised_names_trigger_automatic_discovery(flow, broadcast_name):
    manifest = json.loads(
        (
            Path(__file__).parents[1] / "custom_components" / DOMAIN / "manifest.json"
        ).read_text()
    )
    info = advertisement("AA:BB:CC:DD:EE:01", name=broadcast_name)

    assert any(ble_device_matches(matcher, info) for matcher in manifest["bluetooth"])

    flow.context = {"source": "bluetooth"}
    result = await flow.async_step_bluetooth(info)

    assert result["type"] == "form"
    assert result["step_id"] == "confirm"


@pytest.mark.parametrize(
    ("broadcast_name", "connectable"),
    [
        ("ihoment_H9999_ABCD", True),
        ("ihoment_H7102_ABCD", False),
        ("ihoment_H7126_ABCD", False),
    ],
)
def test_automatic_discovery_rejects_unrelated_or_nonconnectable_ihoment_devices(
    broadcast_name, connectable
):
    manifest = json.loads(
        (
            Path(__file__).parents[1] / "custom_components" / DOMAIN / "manifest.json"
        ).read_text()
    )
    info = advertisement(
        "AA:BB:CC:DD:EE:01", name=broadcast_name, connectable=connectable
    )

    assert not any(
        ble_device_matches(matcher, info) for matcher in manifest["bluetooth"]
    )


@pytest.fixture
async def flow(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    hass.config_entries = ConfigEntries(hass, {})
    result = GoveeBLEConfigFlow()
    result.hass = hass
    result.handler = DOMAIN
    result.context = {"source": "user"}
    return result


def add_entry(flow, address, *, source="user", domain=DOMAIN):
    """Register a stored entry without setting up Bluetooth hardware."""
    entry = ConfigEntry(
        version=1,
        minor_version=1,
        domain=domain,
        title="Govee H5179",
        data={"address": address, "model": "H5179"},
        source=source,
        unique_id=address,
        options={},
        discovery_keys={},
        subentries_data=(),
    )
    flow.hass.config_entries._entries[entry.entry_id] = entry


def advertisement(address, *, name="Govee H5179", connectable=True):
    return bluetooth.BluetoothServiceInfoBleak(
        name=name,
        address=address,
        rssi=-60,
        manufacturer_data={},
        service_data={},
        service_uuids=[],
        source="local",
        device=BLEDevice(address, name, {}),
        advertisement=None,
        connectable=connectable,
        time=0,
        tx_power=None,
    )


@pytest.fixture
def scanner(monkeypatch):
    devices = []
    monkeypatch.setattr(
        bluetooth, "async_discovered_service_info", lambda hass: devices
    )
    monkeypatch.setattr(bluetooth, "async_request_active_scan", AsyncMock())
    return devices


@pytest.mark.parametrize("stored_address", ["AA:BB:CC:DD:EE:01", "aa:bb:cc:dd:ee:01"])
async def test_picker_excludes_configured_devices(flow, scanner, stored_address):
    add_entry(flow, stored_address)
    scanner.extend(
        [advertisement("aa:bb:cc:dd:ee:01"), advertisement("AA:BB:CC:DD:EE:02")]
    )

    result = await flow.async_step_user()

    assert result["type"] == "form"
    selector = next(iter(result["data_schema"].schema.values()))
    assert selector.config["options"] == [
        {
            "value": "AA:BB:CC:DD:EE:02",
            "label": "Govee Temperature & Humidity Sensor (H5179) (AA:BB:CC:DD:EE:02)",
        }
    ]


@pytest.mark.parametrize("has_configured_device", [False, True])
async def test_no_new_devices_aborts(flow, scanner, has_configured_device):
    if has_configured_device:
        add_entry(flow, "AA:BB:CC:DD:EE:01")
        scanner.append(advertisement("AA:BB:CC:DD:EE:01"))

    result = await flow.async_step_user()

    assert result["type"] == "abort"
    assert result["reason"] == "no_devices_found"


@pytest.mark.parametrize(
    ("broadcast_name", "friendly_name"),
    [
        ("GVH5179_1234", "Govee Temperature & Humidity Sensor (H5179)"),
        ("GV5179_1234", "Govee Temperature & Humidity Sensor (H5179)"),
        ("GVH7102_1234", "Govee Tower Fan (H7102)"),
        ("GVH7126_1234", "Govee Air Purifier (H7126)"),
    ],
)
async def test_setup_shows_friendly_model_names(
    flow, scanner, broadcast_name, friendly_name
):
    scanner.append(advertisement("AA:BB:CC:DD:EE:01", name=broadcast_name))

    result = await flow.async_step_user()

    selector = next(iter(result["data_schema"].schema.values()))
    assert selector.config["options"] == [
        {
            "value": "AA:BB:CC:DD:EE:01",
            "label": f"{friendly_name} (AA:BB:CC:DD:EE:01)",
        }
    ]

    result = await flow.async_step_user({"address": "AA:BB:CC:DD:EE:01"})

    assert result["step_id"] == "confirm"
    assert result["description_placeholders"] == {"name": friendly_name}
    assert flow.context["title_placeholders"] == {"name": friendly_name}


async def test_scan_can_find_new_device_when_only_configured_device_is_cached(
    flow, scanner, monkeypatch
):
    add_entry(flow, "AA:BB:CC:DD:EE:01")
    scanner.append(advertisement("AA:BB:CC:DD:EE:01"))

    async def active_scan(hass, duration):
        scanner.append(advertisement("AA:BB:CC:DD:EE:02"))

    monkeypatch.setattr(bluetooth, "async_request_active_scan", active_scan)

    result = await flow.async_step_user()

    assert result["type"] == "form"
    selector = next(iter(result["data_schema"].schema.values()))
    assert [option["value"] for option in selector.config["options"]] == [
        "AA:BB:CC:DD:EE:02"
    ]


@pytest.mark.parametrize(
    ("source", "domain"), [("ignore", DOMAIN), ("user", "other_integration")]
)
async def test_picker_allows_ignored_devices_and_other_domains(
    flow, scanner, source, domain
):
    add_entry(flow, "AA:BB:CC:DD:EE:01", source=source, domain=domain)
    scanner.append(advertisement("AA:BB:CC:DD:EE:01"))

    result = await flow.async_step_user()

    assert result["type"] == "form"


async def test_picker_still_excludes_unsupported_and_nonconnectable_devices(
    flow, scanner
):
    scanner.extend(
        [
            advertisement("AA:BB:CC:DD:EE:01", name="Unknown device"),
            advertisement("AA:BB:CC:DD:EE:02", connectable=False),
        ]
    )

    result = await flow.async_step_user()

    assert result["type"] == "abort"
    assert result["reason"] == "no_devices_found"


@pytest.mark.parametrize("source", ["user", "bluetooth"])
async def test_h702a_setup_can_finish_with_blank_account_fields(
    flow, scanner, monkeypatch, source
):
    lookup = AsyncMock()
    monkeypatch.setattr(config_flow, "async_find_h702a_devices", lookup)
    info = advertisement("AA:BB:CC:DD:EE:01", name="Govee_H702A_ABCD")
    flow.context = {"source": source}
    if source == "user":
        scanner.append(info)
        confirm = await flow.async_step_user({"address": info.address})
    else:
        confirm = await flow.async_step_bluetooth(info)
    assert confirm["step_id"] == "confirm"
    account = await flow.async_step_confirm({})
    assert account["step_id"] == "scene_account"
    assert account["data_schema"]({}) == {}
    assert set(account["data_schema"].schema) == {"email", "password", "api_key"}
    assert "govee_device_id" not in account["data_schema"].schema
    result = await flow.async_step_scene_account({})
    assert result["type"] == "create_entry"
    assert result["data"] == {"address": info.address, "model": "H702A"}
    assert result["options"] == {}
    lookup.assert_not_called()


@pytest.mark.parametrize("choice", [{"govee_device_id": "deck-id"}, {}])
async def test_h702a_setup_picks_account_device_or_skips(flow, monkeypatch, choice):
    lookup = AsyncMock(return_value={"deck-id": "Deck lights"})
    monkeypatch.setattr(config_flow, "async_find_h702a_devices", lookup)
    await flow.async_step_bluetooth(advertisement("AA:BB:CC:DD:EE:01", name="GVH702A"))
    await flow.async_step_confirm({})
    picker = await flow.async_step_scene_account({"api_key": " key "})
    lookup.assert_awaited_once_with(flow.hass, account_token="", api_key="key")
    assert picker["step_id"] == "cloud_device"
    assert (await flow.async_step_cloud_device({"govee_device_id": "unlisted"}))[
        "errors"
    ] == {"govee_device_id": "cloud_device_missing"}
    result = await flow.async_step_cloud_device(choice)
    assert result["type"] == "create_entry"
    assert result["options"] == ({"api_key": "key", **choice} if choice else {})
    assert "api_key" not in result["data"]


async def test_h702a_setup_can_fall_back_to_local_after_account_lookup_error(
    flow, monkeypatch
):
    lookup = AsyncMock(side_effect=ValueError)
    monkeypatch.setattr(config_flow, "async_find_h702a_devices", lookup)
    await flow.async_step_bluetooth(advertisement("AA:BB:CC:DD:EE:01", name="GVH702A"))
    await flow.async_step_confirm({})
    result = await flow.async_step_scene_account({"api_key": "key"})
    assert result["errors"] == {"base": "cloud_devices_unavailable"}
    assert (await flow.async_step_scene_account({}))["options"] == {}


async def test_h702a_optional_login_retries_code_and_stores_only_tokens(
    flow, monkeypatch
):
    credentials = GoveeAccountCredentials("access", "client", "refresh", 1796678440)
    login = AsyncMock(
        side_effect=[
            GoveeVerificationRequiredError,
            GoveeVerificationRequiredError,
            credentials,
        ]
    )
    send_code = AsyncMock()
    client = type(
        "AccountClient", (), {"login": login, "request_verification": send_code}
    )
    monkeypatch.setattr(config_flow, "GoveeAccountLogin", client)
    lookup = AsyncMock(side_effect=[ValueError, {"listed": "Deck"}])
    monkeypatch.setattr(config_flow, "async_find_h702a_devices", lookup)
    flow.context = {"source": "bluetooth"}
    await flow.async_step_bluetooth(advertisement("AA:BB:CC:DD:EE:01", name="H702A"))

    await flow.async_step_confirm({})
    incomplete = await flow.async_step_scene_account({"email": "user@example.com"})
    assert incomplete["errors"] == {"password": "password_required"}
    login.assert_not_awaited()
    verify = await flow.async_step_scene_account(
        {"api_key": "key", "email": "user@example.com", "password": "password"}
    )
    assert verify["step_id"] == "account_verify"
    send_code.assert_awaited_once_with("user@example.com")
    bad_code = await flow.async_step_account_verify({"code": "000000"})
    assert bad_code["errors"] == {"code": "invalid_verification_code"}
    lookup.assert_not_awaited()
    assert (await flow.async_step_account_verify({"code": "012345"}))[
        "step_id"
    ] == "account_devices"
    login.assert_awaited_with("user@example.com", "password", code="012345")
    assert (await flow.async_step_account_devices({}))["step_id"] == "cloud_device"
    lookup.assert_awaited_with(
        flow.hass, account_token="access", api_key="", client_id="client"
    )
    result = await flow.async_step_cloud_device({"govee_device_id": "listed"})
    assert result["options"] == {
        "api_key": "key",
        "account_token": "access",
        "account_refresh_token": "refresh",
        "account_expires_at": 1796678440,
        "client_id": "client",
        "managed_account": True,
        "govee_device_id": "listed",
    }
