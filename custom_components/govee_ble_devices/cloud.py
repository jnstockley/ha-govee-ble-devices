"""Read Govee's cloud catalogs without exposing response contents or credentials."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from aiohttp import ClientError, ClientTimeout
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

_DEVELOPER_DEVICES = "https://openapi.api.govee.com/router/api/v1/user/devices"
_ACCOUNT_DEVICES = "https://app2.govee.com/bff-app/v1/device/list"
_RESPONSE_LIMIT = 4 * 1024 * 1024


async def async_get_govee_json(
    hass: HomeAssistant,
    url: str,
    *,
    headers: Mapping[str, str],
    params: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Read a bounded JSON object from a fixed Govee endpoint."""
    async with async_get_clientsession(hass).get(
        url,
        params=params,
        headers=headers,
        timeout=ClientTimeout(total=10),
        allow_redirects=False,
    ) as response:
        if response.status != 200:
            raise ValueError("Govee rejected the request")
        body = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            body.extend(chunk)
            if len(body) > _RESPONSE_LIMIT:
                raise ValueError("Govee response exceeded the size limit")
    document = json.loads(body)
    if not isinstance(document, dict):
        raise TypeError("Govee returned an invalid response")
    return document


async def async_find_h702a_devices(
    hass: HomeAssistant,
    *,
    account_token: str,
    api_key: str,
    client_id: str | None = None,
) -> dict[str, str]:
    """Find account device IDs and labels, preferring the Govee Home list."""
    sources = []
    if account_token:
        sources.append(
            (
                _ACCOUNT_DEVICES,
                {
                    "Authorization": f"Bearer {account_token}",
                    "appVersion": "7.4.10",
                    "clientType": "1",
                    "iotVersion": "0",
                    "Accept": "application/json",
                    **({"clientId": client_id} if client_id else {}),
                },
            )
        )
    if api_key:
        sources.append(
            (
                _DEVELOPER_DEVICES,
                {"Govee-API-Key": api_key, "Accept": "application/json"},
            )
        )
    valid_list = False
    for url, headers in sources:
        try:
            document = await async_get_govee_json(hass, url, headers=headers)
            data = document.get("data")
            if url == _ACCOUNT_DEVICES:
                status = document.get("status", document.get("code"))
                devices = data.get("devices") if isinstance(data, dict) else None
            else:
                status = document.get("code")
                devices = data
            if status not in (200, "200") or not isinstance(devices, list):
                raise ValueError("Govee returned an invalid device list")
        except (ClientError, OSError, TimeoutError, TypeError, ValueError):
            continue
        valid_list = True
        matches = {}
        for device in devices:
            if not isinstance(device, dict) or device.get("sku") != "H702A":
                continue
            device_id = device.get("device")
            name = device.get("deviceName")
            if isinstance(device_id, str) and device_id.strip():
                matches[device_id.strip()] = (
                    name.strip() if isinstance(name, str) and name.strip() else "H702A"
                )
        if matches:
            return matches
    if not valid_list:
        raise ValueError("Could not retrieve a Govee device list")
    return {}
