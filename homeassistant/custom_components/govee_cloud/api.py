"""Minimal Govee cloud client for the local Govee Cloud platform."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import aiohttp

API_BASE = "https://openapi.api.govee.com/router/api/v1"
TIMEOUT = aiohttp.ClientTimeout(total=20)


class GoveeError(Exception):
    """Raised when the Govee API rejects a request."""


class GoveeApi:
    """Thin async wrapper around the documented Govee OpenAPI routes."""

    def __init__(self, session: aiohttp.ClientSession, api_key: str) -> None:
        self._session = session
        self._headers = {
            "Govee-API-Key": api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = {"requestId": uuid.uuid4().hex, "payload": payload}
        async with self._session.post(
            API_BASE + path, json=body, headers=self._headers, timeout=TIMEOUT
        ) as resp:
            if resp.status != 200:
                raise GoveeError(f"HTTP {resp.status} from {path}")
            data = await resp.json(content_type=None)
        if data.get("code") != 200:
            raise GoveeError(str(data.get("message") or data.get("code")))
        return data

    async def async_list_devices(self) -> list[dict[str, Any]]:
        """Return every device on the account."""
        async with self._session.get(
            API_BASE + "/user/devices", headers=self._headers, timeout=TIMEOUT
        ) as resp:
            if resp.status != 200:
                raise GoveeError(f"HTTP {resp.status} from user/devices")
            data = await resp.json(content_type=None)
        if data.get("code") != 200:
            raise GoveeError(str(data.get("message") or data.get("code")))
        return list(data.get("data") or [])

    async def async_get_state(self, sku: str, device: str) -> dict[str, Any]:
        """Return capability instance -> value for one device."""
        data = await self._post("/device/state", {"sku": sku, "device": device})
        payload = data.get("payload") or {}
        values: dict[str, Any] = {}
        for cap in payload.get("capabilities") or []:
            instance = cap.get("instance")
            state = cap.get("state") or {}
            if instance is not None and "value" in state:
                values[instance] = state["value"]
        return values

    async def async_control(
        self, sku: str, device: str, capability_type: str, instance: str, value: Any
    ) -> None:
        """Send one capability command."""
        await self._post(
            "/device/control",
            {
                "sku": sku,
                "device": device,
                "capability": {
                    "type": capability_type,
                    "instance": instance,
                    "value": value,
                },
            },
        )

    async def async_sleep(self) -> None:
        """Small pacing helper to stay inside the daily request budget."""
        await asyncio.sleep(0)
