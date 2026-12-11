"""Refresh the H702A scene catalogs independently of Bluetooth."""

from __future__ import annotations

import asyncio
import json
import logging
from base64 import b64decode, b64encode
from collections.abc import Callable, Mapping
from dataclasses import asdict
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any

from aiohttp import ClientError
from govee_ble_client import (
    H702ACloudDiyScene,
    H702ADiyEffect,
    H702ADiySyncError,
    H702AMusicMode,
    H702AScene,
    fetch_h702a_diy_scenes,
    parse_h702a_scenes,
)
from govee_ble_client.exceptions import UnsupportedDeviceError
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store

from .account import GoveeAccountSession
from .cloud import async_get_govee_json
from .const import (
    CONF_ACCOUNT_TOKEN,
    CONF_API_KEY,
    CONF_CLIENT_ID,
    CONF_GOVEE_DEVICE_ID,
    CONF_MANAGED_ACCOUNT,
    CONF_SCENE_INTERVAL,
    DEFAULT_SCENE_INTERVAL,
    DOMAIN,
    MAX_SCENE_INTERVAL,
    MIN_SCENE_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)
_CATALOG_URL = "https://app2.govee.com/appsku/v1/light-effect-libraries"
_BUILT_IN_FALLBACK = H702AScene("Rainbow", 22, 0, b"")
_MUSIC = {"Music: Rhythm": H702AMusicMode.RHYTHM, "Music: Sway": H702AMusicMode.SWAY}
_MUSIC_CODES = {3: "Music: Rhythm", 0x9B: "Music: Sway"}


def _scene_store(hass: HomeAssistant, entry: ConfigEntry) -> Store[dict[str, Any]]:
    return Store(
        hass, 1, f"{DOMAIN}.scenes.{entry.entry_id}", private=True, atomic_writes=True
    )


async def async_remove_scene_cache(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the cached catalogs when the device is removed."""
    await _scene_store(hass, entry).async_remove()


def _restore_public(rows: object) -> tuple[H702AScene, ...]:
    if not isinstance(rows, list):
        return ()
    scenes = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            scene = H702AScene(
                **{**row, "parameters": b64decode(row["parameters"], validate=True)}
            )
            scene.frames()
        except (KeyError, TypeError, ValueError, UnsupportedDeviceError):
            continue
        scenes.append(scene)
    return tuple(scenes)


def _restore_diy(rows: object) -> tuple[H702ACloudDiyScene, ...] | None:
    if not isinstance(rows, list):
        return None
    scenes = []
    for row in rows:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("name"), str)
            or not row["name"]
        ):
            continue
        if isinstance(row.get("effect_str"), list):
            row = {**row, "effect_str": tuple(row["effect_str"])}
        try:
            scenes.append(H702ACloudDiyScene(**row))
        except TypeError:
            continue
    return tuple(scenes) if scenes or not rows else None


def cloud_diy_effect(scene: H702ACloudDiyScene) -> H702ADiyEffect | None:
    """Translate the short, version-zero account format matched against BLE captures."""
    if scene.diy_code is None or not isinstance(scene.effect_str, str):
        return None
    try:
        encoded = b64decode(scene.effect_str, validate=True)
        # Four account presets matched complete two-frame uploads after
        # removing the zero format marker and restoring their zero padding.
        if not 2 <= len(encoded) <= 32 or encoded[0] != 0:
            return None
        effect = H702ADiyEffect(scene.diy_code, encoded[1:].ljust(31, b"\0"))
        effect.frames()
    except (ValueError, UnsupportedDeviceError):
        return None
    return effect


async def _async_public_scenes(hass: HomeAssistant) -> tuple[H702AScene, ...]:
    document = await async_get_govee_json(
        hass, _CATALOG_URL, params={"sku": "H702A"}, headers={"AppVersion": "7.4.10"}
    )
    if document.get("status") not in (200, "200"):
        raise ValueError("Govee returned an invalid scene catalog")
    scenes = []
    for scene in parse_h702a_scenes(document):
        try:
            scene.frames()
        except (UnsupportedDeviceError, ValueError):
            continue
        scenes.append(scene)
    if not scenes:
        raise ValueError("Govee returned no playable built-in scenes")
    return tuple(scenes)


class H702ASceneCatalog:
    """Keep the last successful data for each source and share refresh work."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.session = GoveeAccountSession(hass, entry)
        self.public = (_BUILT_IN_FALLBACK,)
        self.account: tuple[H702ACloudDiyScene, ...] = ()
        self.developer: tuple[H702ACloudDiyScene, ...] = ()
        self._store = _scene_store(hass, entry)
        self._cached: dict[str, Any] = {}
        self._task: asyncio.Task | None = None
        self._unsubscribe: Callable[[], None] | None = None
        self._notify: Callable[[], None] | None = None
        self._closed = False

    def _diy_scope(self, source: str, options: Mapping[str, Any]) -> str | None:
        device_id = options.get(CONF_GOVEE_DEVICE_ID)
        credential = options.get(source)
        if not (device_id and credential):
            return None
        client_id = (
            options.get(CONF_CLIENT_ID) if source == CONF_ACCOUNT_TOKEN else None
        )
        if client_id and options.get(CONF_MANAGED_ACCOUNT):
            # Each sign-in generates a client ID that stays stable during rotation.
            scope = (device_id, "session", client_id)
        else:
            scope = (device_id, credential, client_id)
        return sha256(json.dumps(scope).encode()).hexdigest()

    async def async_load(self) -> None:
        """Restore available catalogs before Home Assistant creates the entities."""
        try:
            stored = await self._store.async_load()
        except (HomeAssistantError, KeyError, OSError, TypeError, ValueError):
            _LOGGER.warning("Could not read the H702A scene cache")
            return
        if not isinstance(stored, dict):
            return
        if public := _restore_public(stored.get("public")):
            self.public = public
            self._cached["public"] = stored["public"]
        for source, attribute in (
            (CONF_ACCOUNT_TOKEN, "account"),
            (CONF_API_KEY, "developer"),
        ):
            record = stored.get(attribute)
            if (
                (scope := self._diy_scope(source, self.entry.options)) is not None
                and isinstance(record, dict)
                and record.get("scope") == scope
                and (scenes := _restore_diy(record.get("scenes"))) is not None
            ):
                setattr(self, attribute, scenes)
                self._cached[attribute] = record

    def start(self, notify: Callable[[], None]) -> None:
        """Start immediately and schedule future refreshes with the entry lifecycle."""
        if self._closed or self._unsubscribe is not None:
            return
        self._notify = notify
        minutes = self.entry.options.get(CONF_SCENE_INTERVAL, DEFAULT_SCENE_INTERVAL)
        if (
            type(minutes) is not int
            or not MIN_SCENE_INTERVAL <= minutes <= MAX_SCENE_INTERVAL
        ):
            minutes = DEFAULT_SCENE_INTERVAL
        self._unsubscribe = async_track_time_interval(
            self.hass,
            self._async_scheduled_refresh,
            timedelta(minutes=minutes),
            cancel_on_shutdown=True,
        )
        self.entry.async_create_background_task(
            self.hass,
            self._async_scheduled_refresh(),
            name="H702A initial scene refresh",
        )

    async def async_stop(self) -> None:
        self._closed = True
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        await self.session.async_stop()

    async def _async_scheduled_refresh(self, _now: datetime | None = None) -> None:
        if self._closed:
            return
        try:
            await self.async_refresh()
        except HomeAssistantError:
            _LOGGER.warning("One or more H702A scene catalogs could not be refreshed")

    async def async_refresh(self) -> None:
        """Fetch immediately or join a refresh that is already in progress."""
        if self._closed:
            raise HomeAssistantError("The H702A scene catalog is unloading")
        if self._task is None or self._task.done():
            self._task = self.entry.async_create_background_task(
                self.hass, self._async_fetch(), name="H702A scene refresh"
            )
        if failed := await asyncio.shield(self._task):
            raise HomeAssistantError(
                f"Could not refresh H702A catalogs: {', '.join(failed)}"
            )

    async def _async_fetch(self) -> list[str]:
        failed = []
        updated = {}
        try:
            self.public = await _async_public_scenes(self.hass)
        except (ClientError, OSError, TimeoutError, ValueError, TypeError):
            failed.append("built-in scenes")
        else:
            updated["public"] = [
                {
                    **asdict(scene),
                    "parameters": b64encode(scene.parameters).decode("ascii"),
                }
                for scene in self.public
            ]
        await self.session.async_wait_for_refresh()
        options = self.entry.options
        device_id = options.get(CONF_GOVEE_DEVICE_ID)
        token = options.get(CONF_ACCOUNT_TOKEN)
        api_key = options.get(CONF_API_KEY)
        if token:
            scope = self._diy_scope(CONF_ACCOUNT_TOKEN, options)
            try:
                self.account = (
                    await fetch_h702a_diy_scenes(
                        device_id,
                        account_token=token,
                        client_id=options.get(CONF_CLIENT_ID),
                    )
                    or ()
                )
            except (H702ADiySyncError, TimeoutError, ValueError):
                failed.append("Govee Home DIY")
            else:
                updated["account"] = {
                    "scope": scope,
                    "scenes": [asdict(scene) for scene in self.account],
                }
        if api_key:
            scope = self._diy_scope(CONF_API_KEY, options)
            try:
                self.developer = (
                    await fetch_h702a_diy_scenes(device_id, api_key=api_key) or ()
                )
            except (H702ADiySyncError, TimeoutError, ValueError):
                failed.append("Developer API DIY")
            else:
                updated["developer"] = {
                    "scope": scope,
                    "scenes": [asdict(scene) for scene in self.developer],
                }
        if updated:
            snapshot = {**self._cached, **updated}
            try:
                await self._store.async_save(snapshot)
            except (HomeAssistantError, OSError, ValueError, TypeError):
                _LOGGER.warning("Could not save the H702A scene cache")
                failed.append("local scene cache")
            else:
                self._cached = snapshot
        if self._notify is not None:
            self._notify()
        return failed

    @property
    def effects(self) -> dict[str, H702AScene | H702ADiyEffect | H702AMusicMode]:
        effects: dict[str, H702AScene | H702ADiyEffect | H702AMusicMode] = dict(_MUSIC)
        seen: set[tuple[type, int]] = set()
        for name, effect in (
            *((scene.name, scene) for scene in self.public),
            *(
                (f"DIY: {scene.name}", effect)
                for scene in self.account
                if (effect := cloud_diy_effect(scene)) is not None
            ),
        ):
            identity = (type(effect), effect.code)
            if identity in seen:
                continue
            if name in effects:
                name = f"{name} ({effect.code})"
            seen.add(identity)
            effects[name] = effect
        return dict(sorted(effects.items(), key=lambda item: item[0].casefold()))

    def effect_name(self, mode: int | None, code: int | None) -> str | None:
        if mode == 0x13:
            return _MUSIC_CODES.get(code)
        effect_type = {0x04: H702AScene, 0x0A: H702ADiyEffect}.get(mode)
        return next(
            (
                name
                for name, effect in self.effects.items()
                if isinstance(effect, (H702AScene, H702ADiyEffect))
                and type(effect) is effect_type
                and effect.code == code
            ),
            None,
        )
