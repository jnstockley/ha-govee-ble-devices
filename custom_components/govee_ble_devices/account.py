"""Persist and renew a Govee Home session for one config entry."""

from __future__ import annotations

import asyncio
import json
import logging
from base64 import b64decode
from collections.abc import Callable
from datetime import UTC, datetime

from govee_ble_client.account import GoveeAccountCredentials, GoveeAccountLogin
from govee_ble_client.exceptions import GoveeAccountLoginError
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ACCOUNT_EXPIRES_AT,
    CONF_ACCOUNT_REFRESH_TOKEN,
    CONF_ACCOUNT_TOKEN,
    CONF_CLIENT_ID,
    CONF_MANAGED_ACCOUNT,
)

ACCOUNT_SESSION_FIELDS = (
    CONF_MANAGED_ACCOUNT,
    CONF_ACCOUNT_TOKEN,
    CONF_CLIENT_ID,
    CONF_ACCOUNT_REFRESH_TOKEN,
    CONF_ACCOUNT_EXPIRES_AT,
)
_REFRESH_LEAD = 3600
_RETRY_DELAY = 300
_UNKNOWN_EXPIRY_DELAY = 3600
_LOGGER = logging.getLogger(__name__)


def _expiry_datetime(value: object) -> datetime | None:
    if type(value) is not int or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _access_token_expiry(token: object) -> datetime | None:
    """Read the JWT timestamp for scheduling without using it to authenticate."""
    if not isinstance(token, str):
        return None
    parts = token.split(".")
    if len(parts) != 3 or not all(parts):
        return None
    payload = parts[1]
    try:
        claims = json.loads(
            b64decode(
                payload + "=" * (-len(payload) % 4), altchars=b"-_", validate=True
            )
        )
    except (ValueError, RecursionError):
        return None
    return _expiry_datetime(claims.get("exp")) if isinstance(claims, dict) else None


def session_options(
    credentials: GoveeAccountCredentials,
) -> dict[str, str | int | bool]:
    """Keep only the issued session credentials and their expiry."""
    options = {
        CONF_MANAGED_ACCOUNT: True,
        CONF_ACCOUNT_TOKEN: credentials.account_token,
        CONF_CLIENT_ID: credentials.client_id,
    }
    if credentials.refresh_token is not None:
        options[CONF_ACCOUNT_REFRESH_TOKEN] = credentials.refresh_token
    if credentials.expires_at is not None:
        options[CONF_ACCOUNT_EXPIRES_AT] = credentials.expires_at
    return options


class GoveeAccountSession:
    """Schedule renewal independently of BLE and scene polling."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._timer: Callable[[], None] | None = None
        self._task: asyncio.Task[None] | None = None
        self._notify: Callable[[], None] | None = None
        self._closed = False

    @property
    def expires_at(self) -> datetime | None:
        """Read the reported expiry or fall back to the access token's claim."""
        options = self.entry.options
        return _expiry_datetime(options.get(CONF_ACCOUNT_EXPIRES_AT)) or (
            _access_token_expiry(options.get(CONF_ACCOUNT_TOKEN))
        )

    @callback
    def start(self, notify: Callable[[], None]) -> None:
        """Recreate the schedule from the persisted session on startup."""
        self._notify = notify
        if self._timer is None and self._task is None:
            self._schedule()

    @callback
    def _schedule(self, *, minimum: int = 0) -> None:
        options = self.entry.options
        if self._closed or not (
            options.get(CONF_MANAGED_ACCOUNT)
            and options.get(CONF_CLIENT_ID)
            and options.get(CONF_ACCOUNT_REFRESH_TOKEN)
        ):
            return
        expiry = self.expires_at
        delay = (
            (expiry - dt_util.utcnow()).total_seconds() - _REFRESH_LEAD
            if expiry is not None
            else _UNKNOWN_EXPIRY_DELAY
        )
        delay = max(minimum, delay)
        if delay == 0:
            self._begin_refresh(dt_util.utcnow())
        else:
            self._timer = async_call_later(self.hass, delay, self._begin_refresh)

    @callback
    def _begin_refresh(self, _now: datetime) -> None:
        self._timer = None
        self._task = self.hass.async_create_background_task(
            self._async_refresh(), name="Govee Home token refresh"
        )

    async def async_wait_for_refresh(self) -> None:
        """Let a pending token exchange finish before reading the scene catalog."""
        if self._task is not None:
            await asyncio.shield(self._task)

    async def _async_refresh(self) -> None:
        original = self.entry.options
        client_id = original.get(CONF_CLIENT_ID)
        refresh_token = original.get(CONF_ACCOUNT_REFRESH_TOKEN)
        if not (original.get(CONF_MANAGED_ACCOUNT) and client_id and refresh_token):
            return
        try:
            credentials = await GoveeAccountLogin(client_id=client_id).refresh(
                refresh_token, account_token=original.get(CONF_ACCOUNT_TOKEN)
            )
        except (GoveeAccountLoginError, TimeoutError, OSError, ValueError):
            _LOGGER.warning(
                "Could not refresh the Govee Home session. If this persists, sign in "
                "again in the Govee BLE device settings"
            )
            if not self._closed:
                self._timer = async_call_later(
                    self.hass, _RETRY_DELAY, self._begin_refresh
                )
            return

        current = self.entry.options
        if all(current.get(key) == original.get(key) for key in ACCOUNT_SESSION_FIELDS):
            self.hass.config_entries.async_update_entry(
                self.entry,
                options={
                    **{
                        key: value
                        for key, value in current.items()
                        if key not in ACCOUNT_SESSION_FIELDS
                    },
                    **session_options(credentials),
                },
            )
            if not self._closed and self._notify is not None:
                self._notify()
        self._schedule(minimum=_RETRY_DELAY)

    async def async_stop(self) -> None:
        """Cancel the timer and let any in-flight token rotation be saved."""
        self._closed = True
        if self._timer is not None:
            self._timer()
            self._timer = None
        await self.async_wait_for_refresh()
