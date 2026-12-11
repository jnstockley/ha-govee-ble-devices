"""Account device discovery for the H702A options picker."""

from unittest.mock import AsyncMock

import pytest

from custom_components.govee_ble_devices import cloud


async def test_account_list_takes_precedence_and_filters_models(monkeypatch):
    request = AsyncMock(
        return_value={
            "status": 200,
            "data": {
                "devices": [
                    {"sku": "H7126", "device": "other-model"},
                    {"sku": "H702A", "device": "light-id", "deviceName": "Deck"},
                    {"sku": "H702A", "device": ""},
                    None,
                ]
            },
        }
    )
    monkeypatch.setattr(cloud, "async_get_govee_json", request)
    assert await cloud.async_find_h702a_devices(
        None, account_token="token", api_key="key"
    ) == {"light-id": "Deck"}
    request.assert_awaited_once()
    _, url = request.await_args.args
    assert url.startswith("https://app2.govee.com/")
    assert request.await_args.kwargs["headers"]["Authorization"] == "Bearer token"
    assert "Govee-API-Key" not in request.await_args.kwargs["headers"]


@pytest.mark.parametrize(
    "account_result",
    [TimeoutError(), {"status": 401}, {"status": 200, "data": {"devices": []}}],
)
async def test_developer_list_is_used_as_fallback(monkeypatch, account_result):
    request = AsyncMock(
        side_effect=[
            account_result,
            {
                "code": 200,
                "data": [{"sku": "H702A", "device": "light-id", "deviceName": "Deck"}],
            },
        ]
    )
    monkeypatch.setattr(cloud, "async_get_govee_json", request)
    assert await cloud.async_find_h702a_devices(
        None, account_token="token", api_key="key"
    ) == {"light-id": "Deck"}
    assert request.await_count == 2
    assert request.await_args.args[1].startswith("https://openapi.api.govee.com/")
    assert request.await_args.kwargs["headers"]["Govee-API-Key"] == "key"
    assert "Authorization" not in request.await_args.kwargs["headers"]
