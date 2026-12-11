"""Exercise token rotation with a real HA config entry and simulated Govee calls."""

import asyncio
import json
from base64 import urlsafe_b64encode
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from govee_ble_client.account import GoveeAccountCredentials
from govee_ble_client.exceptions import GoveeAccountLoginError
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import ConfigEntries
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant

from custom_components.govee_ble_devices import account, scenes
from custom_components.govee_ble_devices.coordinator import GoveeBLECoordinator
from custom_components.govee_ble_devices.sensor import async_setup_entry

from .test_polling_options import stored_entry

NOW = datetime(2026, 12, 11, tzinfo=UTC)


def access_token(expiry):
    payload = urlsafe_b64encode(json.dumps({"exp": expiry}).encode()).decode()
    return f"header.{payload.rstrip('=')}.signature"


@pytest.fixture
async def session(tmp_path, monkeypatch):
    hass = HomeAssistant(str(tmp_path))
    hass.config_entries = ConfigEntries(hass, {})
    monkeypatch.setattr(hass.config_entries._store, "async_delay_save", Mock())
    credentials = GoveeAccountCredentials(
        "old-access", "client", "old-refresh", int(NOW.timestamp()) + 7200
    )
    entry = stored_entry(
        hass,
        model="H702A",
        options={
            **account.session_options(credentials),
            "scene_sync": False,
            "govee_device_id": "device",
        },
    )
    monkeypatch.setattr(account.dt_util, "utcnow", lambda: NOW)
    result = account.GoveeAccountSession(hass, entry)
    yield result
    await result.async_stop()


async def test_rotation_updates_the_disabled_sensor_and_persists_both_tokens(
    session, monkeypatch
):
    entry = session.entry
    entry.runtime_data = GoveeBLECoordinator(session.hass, entry)
    catalog = entry.runtime_data.scenes
    scope = catalog._diy_scope("account_token", entry.options)
    add_entities = Mock()
    await async_setup_entry(session.hass, entry, add_entities)
    (sensor,) = add_entities.call_args.args[0]
    assert sensor.device_class == SensorDeviceClass.TIMESTAMP
    assert sensor.entity_category == EntityCategory.DIAGNOSTIC
    assert not sensor.entity_registry_enabled_default
    assert sensor.native_value == NOW + timedelta(hours=2)

    schedule = Mock(side_effect=[Mock(), Mock()])
    monkeypatch.setattr(account, "async_call_later", schedule)
    new_token = access_token(int(NOW.timestamp()) + 10800)
    refresh = AsyncMock(
        return_value=GoveeAccountCredentials(new_token, "client", "new-refresh")
    )
    login = Mock(return_value=Mock(refresh=refresh))
    monkeypatch.setattr(account, "GoveeAccountLogin", login)
    notify = Mock()

    session.start(notify)
    _, delay, trigger = schedule.call_args.args
    assert delay == 3600
    trigger(NOW)
    await session.async_wait_for_refresh()

    login.assert_called_once_with(client_id="client")
    refresh.assert_awaited_once_with("old-refresh", account_token="old-access")
    assert entry.options["account_token"] == new_token
    assert entry.options["account_refresh_token"] == "new-refresh"
    assert not entry.options["scene_sync"]
    session.hass.config_entries._store.async_delay_save.assert_called_once()
    assert sensor.native_value == NOW + timedelta(hours=3)
    assert catalog._diy_scope("account_token", entry.options) == scope
    assert schedule.call_args.args[1] == 7200
    restarted = scenes.H702ASceneCatalog(session.hass, entry)
    assert restarted.session.expires_at == sensor.native_value
    notify.assert_called_once()


async def test_failed_refresh_keeps_credentials_and_cancels_retry_on_unload(
    session, monkeypatch
):
    entry = session.entry
    initial = entry.options
    cancel_retry = Mock()
    schedule = Mock(side_effect=[Mock(), cancel_retry])
    monkeypatch.setattr(account, "async_call_later", schedule)
    refresh = AsyncMock(side_effect=GoveeAccountLoginError)
    monkeypatch.setattr(
        account, "GoveeAccountLogin", Mock(return_value=Mock(refresh=refresh))
    )
    notify = Mock()
    session.start(notify)
    schedule.call_args.args[2](NOW)
    await session.async_wait_for_refresh()
    assert entry.options == initial
    assert schedule.call_args.args[1] == 300
    notify.assert_not_called()
    await session.async_stop()
    cancel_retry.assert_called_once_with()


async def test_access_token_expiry_is_used_for_existing_sessions(session, monkeypatch):
    entry = session.entry
    options = dict(entry.options)
    options.pop("account_expires_at")
    options["account_token"] = access_token(int(NOW.timestamp()) + 5400)
    options["account_refresh_token"] = access_token(int(NOW.timestamp()) + 7200)
    session.hass.config_entries.async_update_entry(entry, options=options)
    schedule = Mock(return_value=Mock())
    monkeypatch.setattr(account, "async_call_later", schedule)

    session.start(Mock())

    assert session.expires_at == NOW + timedelta(minutes=90)
    assert schedule.call_args.args[1] == 1800


@pytest.mark.parametrize("token", ["opaque", "header.!@.signature", access_token(True)])
async def test_missing_or_invalid_expiry_keeps_the_timestamp_unknown(session, token):
    options = dict(session.entry.options)
    options.pop("account_expires_at")
    options["account_token"] = token
    session.hass.config_entries.async_update_entry(session.entry, options=options)
    assert session.expires_at is None


async def test_due_refresh_completes_on_unload_and_keeps_new_settings(
    session, monkeypatch
):
    entry = session.entry
    initial = {**entry.options, "account_expires_at": int(NOW.timestamp()) + 1800}
    session.hass.config_entries.async_update_entry(entry, options=initial)
    schedule = Mock()
    monkeypatch.setattr(account, "async_call_later", schedule)
    reached_govee = asyncio.Event()
    release = asyncio.Event()

    async def refresh(*args, **kwargs):
        reached_govee.set()
        await release.wait()
        return GoveeAccountCredentials(
            "access", "client", "refresh", int(NOW.timestamp()) + 7200
        )

    monkeypatch.setattr(
        account, "GoveeAccountLogin", Mock(return_value=Mock(refresh=refresh))
    )
    notify = Mock()
    session.start(notify)
    await reached_govee.wait()
    session.hass.config_entries.async_update_entry(
        entry, options={**initial, "scene_sync": True}
    )
    stopping = asyncio.create_task(session.async_stop())
    await asyncio.sleep(0)
    assert not stopping.done()
    release.set()
    await stopping
    assert entry.options["scene_sync"]
    assert entry.options["account_refresh_token"] == "refresh"
    schedule.assert_not_called()
    notify.assert_not_called()
