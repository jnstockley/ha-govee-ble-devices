"""H702A behavior at the HA entity, catalog, and encrypted radio boundaries."""

import asyncio
from base64 import b64encode
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from govee_ble_client import (
    H702ACloudDiyScene,
    H702ADiyEffect,
    H702ADiySyncError,
    H702AScene,
    build_packet,
)
from govee_ble_client.profiles import h702a
from homeassistant.components.light import ColorMode
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components import govee_ble_devices as component
from custom_components.govee_ble_devices import button, scenes
from custom_components.govee_ble_devices import coordinator as integration
from custom_components.govee_ble_devices.button import GoveeBLERefreshScenes
from custom_components.govee_ble_devices.light import (
    GoveeH702ABulbLight,
    GoveeH702ALight,
)
from custom_components.govee_ble_devices.light_settings import (
    H702ABulbColor,
    H702APowerMemory,
    H702AScheduleSwitch,
)


@pytest.fixture
async def lights(coordinator):
    coordinator.config_entry.data["model"] = "H702A"
    result = integration.GoveeBLECoordinator(coordinator.hass, coordinator.config_entry)
    yield result
    await result.async_shutdown()


@pytest.fixture
def light_radio(radio, monkeypatch):
    original = integration.establish_connection
    profile = h702a.H702AProfile()
    sessions = []
    device = SimpleNamespace(
        power=True,
        mode=b"\x15\x01",
        power_memory=1,
        fail_diy=False,
        bulbs=[(50, 255, 127, 0), (50, 255, 127, 0)],
    )

    async def establish(*args, **kwargs):
        client = await original(*args, **kwargs)
        client.services = [
            SimpleNamespace(
                uuid=profile.service_uuid,
                characteristics=[
                    SimpleNamespace(uuid=profile.notify_uuid, properties=["notify"]),
                    SimpleNamespace(
                        uuid=profile.write_uuid, properties=["write-without-response"]
                    ),
                ],
            )
        ]
        return client

    class Transport:
        def __init__(self, connection, **_):
            self.connection = connection
            self.established = False
            self.replies = asyncio.Queue()
            self.writes = []
            sessions.append(self)

        async def connect(self, **_):
            self.established = True

        async def close(self):
            assert self.connection.is_connected
            self.established = False

        async def receive(self):
            return await self.replies.get()

        async def write(self, frame):
            self.writes.append(frame)
            opcode, argument = frame[:2]
            payload = None
            if (opcode, argument) == (0xAA, 0x40):
                payload = b"\x00\x02\x02"
            elif (opcode, argument) == (0xAA, 0x41):
                payload = bytes((2, device.power_memory))
            elif (opcode, argument) == (0xAA, 0x23):
                payload = bytes.fromhex("ff 01171180 02081511 00000080 00000080")
            elif (opcode, argument) == (0xAC, 3):
                body = (
                    bytes((1, 1, device.power, 4, 1, 50, 5, len(device.mode)))
                    + device.mode
                )
                body += b"\xa5\x09\x01" + b"".join(bytes(bulb) for bulb in device.bulbs)
                tail = body[12:]
                self.replies.put_nowait(
                    build_packet(0xAC, 0, bytes((2, 0, len(tail), 3, 0)) + body[:12])
                )
                self.replies.put_nowait(build_packet(0xAC, 0xFF, tail))
            elif opcode == 0x33:
                if argument == 1:
                    device.power = bool(frame[2])
                elif argument == 5 and frame[2] == 0x0A:
                    device.mode = frame[2:5]
                elif argument == 5 and frame[2:4] in (b"\x15\x01", b"\x15\x02"):
                    color = frame[3] == 1
                    mask_offset = 12 if color else 5
                    mask = int.from_bytes(
                        frame[mask_offset : mask_offset + 7], "little"
                    )
                    for index, bulb in enumerate(device.bulbs):
                        if mask & (1 << index):
                            device.bulbs[index] = (
                                (bulb[0], *frame[4:7])
                                if color
                                else (frame[4], *bulb[1:])
                            )
                    if color:
                        device.mode = b"\x15\x01"
                elif argument == 0x41 and frame[2] == 2:
                    device.power_memory = frame[3]
                payload = b"\x00"
            elif opcode == 0xA3:
                if device.fail_diy and argument == 0xFF:
                    raise OSError("simulated incomplete scene upload")
                if argument == 0xFF:
                    self.replies.put_nowait(build_packet(0xA3, 0x04))
            if payload is not None:
                self.replies.put_nowait(build_packet(opcode, argument, payload))

    monkeypatch.setattr(integration, "establish_connection", establish)
    monkeypatch.setattr(h702a, "GoveeAesRc4V1", Transport)
    return device, sessions


def account_scene(code=42):
    return H702ACloudDiyScene(
        "Test colors", diy_code=code, effect_str=b64encode(b"\x00\x01\x02\x03").decode()
    )


def test_cloud_format_reproduces_two_frame_ble_upload():
    effect = scenes.cloud_diy_effect(account_scene())
    assert effect == H702ADiyEffect(42, b"\x01\x02\x03" + bytes(28))
    first, second, activate = effect.frames()
    assert first[:8] == bytes.fromhex("a3 00 01 02 04 01 02 03")
    assert second[:2] == bytes.fromhex("a3 ff")
    assert activate[:7] == bytes.fromhex("33 05 0a 2a 00 04 00")


@pytest.mark.parametrize(
    "payload", [None, "!", "AA==", "AQID", ("AAEC",), b64encode(bytes(33)).decode()]
)
def test_unverified_diy_payloads_are_not_selectable(payload):
    assert (
        scenes.cloud_diy_effect(
            H702ACloudDiyScene("Unknown", diy_code=3, effect_str=payload)
        )
        is None
    )
    assert (
        scenes.cloud_diy_effect(H702ACloudDiyScene("Names only", cloud_id=15)) is None
    )


async def test_light_uses_observed_state_and_uploads_cloud_diy_over_ble(
    lights, light_radio, monkeypatch
):
    _, sessions = light_radio
    no_network = AsyncMock(
        side_effect=AssertionError("Effect playback must stay on BLE")
    )
    monkeypatch.setattr(scenes, "async_get_govee_json", no_network)
    monkeypatch.setattr(scenes, "fetch_h702a_diy_scenes", no_network)
    lights.scenes.account = (account_scene(),)
    lights.scenes.developer = (H702ACloudDiyScene("Metadata-only", cloud_id=23),)
    await lights.async_refresh()
    light = GoveeH702ALight(lights)
    assert light.available and light.is_on
    assert light.color_mode is ColorMode.RGB
    assert light.rgb_color == (255, 127, 0)
    assert light.brightness == 128
    assert light.effect is None
    assert "DIY: Test colors" in light.effect_list
    assert "DIY: Metadata-only" not in light.effect_list
    with pytest.raises(ServiceValidationError, match="effect is unavailable"):
        await light.async_turn_on(effect="DIY: Metadata-only")
    assert len(sessions) == 1

    await light.async_turn_on(effect="DIY: Test colors")
    assert light.effect is None  # ACK alone is insufficient.
    await lights.async_refresh()
    assert light.effect == "DIY: Test colors"
    assert light.color_mode is ColorMode.BRIGHTNESS
    assert light.rgb_color is None
    assert [(packet[0], packet[1]) for packet in sessions[1].writes] == [
        (0x33, 1),
        (0xA3, 0),
        (0xA3, 0xFF),
        (0x33, 5),
    ]
    assert all(
        not session.established and not session.connection.is_connected
        for session in sessions
    )
    no_network.assert_not_called()


async def test_failed_diy_never_replays_or_activates_partial_upload(
    lights, light_radio
):
    device, sessions = light_radio
    device.fail_diy = True
    lights.scenes.account = (account_scene(),)
    with pytest.raises(UpdateFailed):
        await GoveeH702ALight(lights).async_turn_on(effect="DIY: Test colors")
    await lights.async_refresh()
    attempted = [packet[:2] for session in sessions for packet in session.writes]
    assert attempted.count(b"\xa3\x00") == 1
    assert b"\x33\x05" not in attempted
    assert lights.data["light_state"].mode_code == 0x15


async def test_timer_enable_preserves_live_action_time_and_repeat(lights, light_radio):
    _, sessions = light_radio
    timer = H702AScheduleSwitch(lights, "timer_slots", 0)
    await timer.async_turn_on()
    assert [packet[:7] for packet in sessions[0].writes] == [
        bytes.fromhex("aa23ff00000000"),
        bytes.fromhex("33230081171180"),
    ]


async def test_bulb_control_uses_observed_index(lights):
    lights.async_command = AsyncMock()
    bulb = H702ABulbColor(lights, 3)
    await bulb.async_set_value("#01a2F3")
    lights.async_command.assert_awaited_once_with("set_bulbs_rgb", (3,), 1, 162, 243)


async def test_scene_refresh_works_offline_and_updates_sources_independently(
    lights, monkeypatch
):
    public = AsyncMock(return_value=lights.scenes.public)
    monkeypatch.setattr(scenes, "_async_public_scenes", public)
    requests = []

    async def fetch(device_id, **kwargs):
        requests.append((device_id, kwargs))
        if "account_token" in kwargs:
            return (account_scene(),)
        return (H702ACloudDiyScene("Developer-only", cloud_id=12),)

    monkeypatch.setattr(scenes, "fetch_h702a_diy_scenes", fetch)
    lights.config_entry.options.update(
        govee_device_id="cloud-id", account_token="test-token", api_key="test-key"
    )
    refresh = GoveeBLERefreshScenes(lights)
    assert refresh.available and not lights.fresh("power_state")
    await asyncio.gather(refresh.async_press(), refresh.async_press())
    public.assert_awaited_once()
    assert requests == [
        ("cloud-id", {"account_token": "test-token", "client_id": None}),
        ("cloud-id", {"api_key": "test-key"}),
    ]
    assert lights.scenes.account == (account_scene(),)
    assert lights.scenes.developer == (
        H702ACloudDiyScene("Developer-only", cloud_id=12),
    )
    assert "DIY: Developer-only" not in lights.scenes.effects

    monkeypatch.setattr(
        scenes, "fetch_h702a_diy_scenes", AsyncMock(side_effect=H702ADiySyncError)
    )
    with pytest.raises(HomeAssistantError, match="Govee Home DIY, Developer API DIY"):
        await refresh.async_press()
    assert lights.scenes.account == (account_scene(),)
    assert lights.scenes.developer == (
        H702ACloudDiyScene("Developer-only", cloud_id=12),
    )


async def test_scene_refresh_interval_and_shutdown(lights, monkeypatch):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def fetch(hass):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    unsubscribe = Mock()
    schedule = Mock(return_value=unsubscribe)
    notify = Mock()
    lights.config_entry.options["scene_poll_interval"] = 60
    monkeypatch.setattr(scenes, "_async_public_scenes", fetch)
    monkeypatch.setattr(scenes, "async_track_time_interval", schedule)

    lights.scenes.start(notify)
    await started.wait()
    assert schedule.call_args.args[2] == timedelta(hours=1)

    await lights.async_shutdown()
    assert cancelled.is_set()
    unsubscribe.assert_called_once()
    notify.assert_not_called()
    with pytest.raises(HomeAssistantError, match="unloading"):
        await lights.scenes.async_refresh()


@pytest.mark.parametrize("mode", [b"\x04\x42\x00", b"\x0a\x2a\x00", b"\x13\x01"])
async def test_startup_can_publish_an_effect_state_before_its_name_is_known(
    lights, light_radio, mode
):
    device, _ = light_radio
    device.mode = mode
    await lights.async_refresh()
    light = GoveeH702ALight(lights)
    light.entity_id = "light.test_h702a"

    assert light.available and light.is_on
    assert light.state_attributes["brightness"] == 128
    assert light.state_attributes["effect"] is None
    assert light.state_attributes["rgb_color"] is None

    if mode[0] == 0x0A:
        lights.scenes.account = (account_scene(),)
        assert light.state_attributes["effect"] == "DIY: Test colors"
        assert light.state_attributes["color_mode"] == ColorMode.BRIGHTNESS


@pytest.mark.parametrize("mode", [0, 1, 2])
async def test_power_memory_mode_is_written_and_read_back(lights, light_radio, mode):
    _, sessions = light_radio
    power_memory = H702APowerMemory(lights)
    await power_memory.async_select_option(f"mode_{mode}")
    assert [packet[:4] for packet in sessions[0].writes] == [
        bytes((0x33, 0x41, 2, mode))
    ]
    await lights.async_refresh()
    assert power_memory.current_option == f"mode_{mode}"


@pytest.mark.parametrize(
    "options, enabled, cached",
    [
        ({}, True, False),
        ({"scene_sync": False}, False, False),
        ({"scene_sync": False}, False, True),
    ],
)
async def test_setup_loads_public_scenes_without_credentials(
    lights, light_radio, monkeypatch, options, enabled, cached
):
    hass = lights.hass
    entry = lights.config_entry
    entry.state = ConfigEntryState.SETUP_IN_PROGRESS
    entry.options.update(options)
    hass.config_entries = SimpleNamespace(
        async_forward_entry_setups=AsyncMock(),
        async_unload_platforms=AsyncMock(return_value=True),
    )
    fetched = asyncio.Event()

    async def public(_hass):
        fetched.set()
        return (H702AScene("Test built-in scene", 123, 0, b""),)

    diy = AsyncMock()
    monkeypatch.setattr(scenes, "_async_public_scenes", public)
    monkeypatch.setattr(scenes, "fetch_h702a_diy_scenes", diy)
    if cached:
        await lights.scenes.async_refresh()
        fetched.clear()
    assert await component.async_setup_entry(hass, entry)
    try:
        if enabled:
            async with asyncio.timeout(1):
                await fetched.wait()
        assert fetched.is_set() is enabled
        light = GoveeH702ALight(entry.runtime_data)
        assert ("Test built-in scene" in light.effect_list) is (enabled or cached)
        buttons = []
        await button.async_setup_entry(hass, entry, buttons.extend)
        assert (
            any(isinstance(entity, GoveeBLERefreshScenes) for entity in buttons)
            is enabled
        )
        diy.assert_not_called()
    finally:
        await component.async_unload_entry(hass, entry)


async def test_bulb_light_turns_off_and_restores_color_without_changing_neighbor(
    lights, light_radio
):
    device, _ = light_radio
    bulb = GoveeH702ABulbLight(lights, 0)
    neighbor = GoveeH702ABulbLight(lights, 1)
    await lights.async_refresh()
    assert bulb.is_on and neighbor.is_on
    original = bulb.rgb_color
    neighbor_record = neighbor.bulb

    await bulb.async_turn_off()
    await lights.async_refresh()
    assert bulb.is_on is False
    assert device.power and neighbor.is_on and neighbor.bulb == neighbor_record
    assert bulb.extra_restore_state_data.as_dict() == {"rgb": original}

    await bulb.async_turn_on()
    await lights.async_refresh()
    assert bulb.is_on and bulb.rgb_color == original and bulb.brightness == 128
    assert neighbor.bulb == neighbor_record


async def test_bulb_light_powers_string_before_setting_target_color_and_brightness(
    lights, light_radio
):
    device, sessions = light_radio
    device.power = False
    bulb = GoveeH702ABulbLight(lights, 1)
    await lights.async_refresh()
    assert not bulb.is_on
    original_neighbor = device.bulbs[0]

    await bulb.async_turn_on(rgb_color=(1, 2, 3), brightness=64)
    frames = [packet[:4] for packet in sessions[-1].writes if packet[0] == 0x33]
    assert frames == [b"\x33\x01\x01\x00", b"\x33\x05\x15\x01", b"\x33\x05\x15\x02"]
    await lights.async_refresh()
    assert bulb.is_on and bulb.rgb_color == (1, 2, 3) and bulb.brightness == 64
    assert device.power and device.bulbs[0] == original_neighbor


async def test_bulb_light_does_not_infer_per_bulb_power_during_effect(
    lights, light_radio
):
    device, _ = light_radio
    device.mode = b"\x0a\x2a\x00"
    await lights.async_refresh()
    bulb = GoveeH702ABulbLight(lights, 0)
    assert bulb.available and bulb.is_on is None


async def test_scene_catalog_survives_restart_and_preserves_failed_sources(
    lights, monkeypatch
):
    entry = lights.config_entry
    entry.options.update(
        govee_device_id="cloud-id",
        account_token="test-account-token",
        api_key="test-developer-key",
    )
    original = H702AScene("Saved catalog scene", 40, 1, b"\x01" * 30, 2)
    replacement = H702AScene("New public scene", 80, 0, b"")
    account = account_scene()
    developer = H702ACloudDiyScene("Developer catalog entry", cloud_id=500)
    monkeypatch.setattr(
        scenes, "_async_public_scenes", AsyncMock(return_value=(original,))
    )
    monkeypatch.setattr(
        scenes,
        "fetch_h702a_diy_scenes",
        AsyncMock(side_effect=[(account,), (developer,)]),
    )
    await lights.scenes.async_refresh()
    cache = Path(lights.scenes._store.path).read_text()
    assert "test-account-token" not in cache and "test-developer-key" not in cache

    restarted_hass = HomeAssistant(lights.hass.config.config_dir)
    restarted = scenes.H702ASceneCatalog(restarted_hass, entry)
    await restarted.async_load()
    assert restarted.effects[original.name] == original
    assert restarted.effects["DIY: Test colors"] == scenes.cloud_diy_effect(account)
    assert restarted.developer == (developer,)

    monkeypatch.setattr(
        scenes, "_async_public_scenes", AsyncMock(return_value=(replacement,))
    )
    monkeypatch.setattr(
        scenes, "fetch_h702a_diy_scenes", AsyncMock(side_effect=[H702ADiySyncError, ()])
    )
    with pytest.raises(HomeAssistantError, match="Govee Home DIY"):
        await restarted.async_refresh()

    offline = scenes.H702ASceneCatalog(
        HomeAssistant(lights.hass.config.config_dir), entry
    )
    await offline.async_load()
    assert offline.effects[replacement.name] == replacement
    assert offline.effects["DIY: Test colors"] == scenes.cloud_diy_effect(account)
    assert offline.developer == ()
    monkeypatch.setattr(
        scenes, "_async_public_scenes", AsyncMock(side_effect=TimeoutError)
    )
    monkeypatch.setattr(
        scenes, "fetch_h702a_diy_scenes", AsyncMock(side_effect=TimeoutError)
    )
    with pytest.raises(HomeAssistantError, match="built-in scenes"):
        await offline.async_refresh()
    assert offline.effects == restarted.effects

    entry.options["account_token"] = "different-token"
    changed = scenes.H702ASceneCatalog(
        HomeAssistant(lights.hass.config.config_dir), entry
    )
    await changed.async_load()
    assert replacement.name in changed.effects
    assert "DIY: Test colors" not in changed.effects

    await scenes.async_remove_scene_cache(changed.hass, entry)
    assert not Path(lights.scenes._store.path).exists()


async def test_corrupt_scene_cache_does_not_block_device_setup(lights):
    store = lights.scenes._store
    path = Path(store.path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"data": {}}')
    await lights.scenes.async_load()
    assert "Rainbow" in lights.scenes.effects
