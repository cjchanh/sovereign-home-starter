"""Light platform for Govee cloud devices.

YAML example:

light:
  - platform: govee_cloud
    api_key: !secret govee_api_key
    poll_interval: 300
    devices:
      - device: "00:11:22:33:44:55:66:77"
        sku: H6006
        name: Hallway
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

import voluptuous as vol

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_RGB_COLOR,
    ColorMode,
    LightEntity,
    PLATFORM_SCHEMA as LIGHT_PLATFORM_SCHEMA,
)
from homeassistant.const import CONF_API_KEY, CONF_DEVICES, CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import PlatformNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)

from .api import GoveeApi, GoveeError

_LOGGER = logging.getLogger(__name__)

DOMAIN = "govee_cloud"
CONF_SKU = "sku"
CONF_POLL_INTERVAL = "poll_interval"
DEFAULT_POLL = 300

DEVICE_SCHEMA = vol.Schema(
    {
        vol.Required("device"): cv.string,
        vol.Required(CONF_SKU): cv.string,
        vol.Optional(CONF_NAME): cv.string,
    }
)

PLATFORM_SCHEMA = LIGHT_PLATFORM_SCHEMA.extend(
    {
        vol.Required(CONF_API_KEY): cv.string,
        vol.Optional(CONF_POLL_INTERVAL, default=DEFAULT_POLL): cv.positive_int,
        vol.Required(CONF_DEVICES): vol.All(cv.ensure_list, [DEVICE_SCHEMA]),
    }
)


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Set up the Govee Cloud lights from YAML."""
    session = async_get_clientsession(hass)
    api = GoveeApi(session, config[CONF_API_KEY])
    interval = timedelta(seconds=config[CONF_POLL_INTERVAL])

    entities: list[GoveeCloudLight] = []

    async def _async_update() -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for entry in config[CONF_DEVICES]:
            try:
                result[entry["device"]] = await api.async_get_state(
                    entry[CONF_SKU], entry["device"]
                )
            except GoveeError as err:
                raise UpdateFailed(str(err)) from err
        return result

    coordinator: DataUpdateCoordinator[dict[str, dict[str, Any]]] = DataUpdateCoordinator(
        hass,
        _LOGGER,
        name=DOMAIN,
        update_interval=interval,
        update_method=_async_update,
    )
    await coordinator.async_refresh()
    if not coordinator.last_update_success:
        raise PlatformNotReady("Govee cloud API did not answer")

    for entry in config[CONF_DEVICES]:
        entities.append(
            GoveeCloudLight(coordinator, api, entry["device"], entry[CONF_SKU],
                            entry.get(CONF_NAME) or entry["device"])
        )

    async_add_entities(entities, update_before_add=False)


class GoveeCloudLight(CoordinatorEntity, LightEntity):
    """One Govee light driven by the cloud API."""

    _attr_has_entity_name = False
    _attr_supported_color_modes = {ColorMode.COLOR_TEMP, ColorMode.RGB}

    def __init__(
        self,
        coordinator: DataUpdateCoordinator,
        api: GoveeApi,
        device: str,
        sku: str,
        name: str,
    ) -> None:
        super().__init__(coordinator)
        self._api = api
        self._device = device
        self._sku = sku
        self._attr_name = name
        self._attr_unique_id = f"govee_cloud_{device.replace(':', '').lower()}"
        self._attr_color_mode = ColorMode.RGB
        self._attr_is_on = False
        self._attr_brightness: int | None = None
        self._attr_rgb_color: tuple[int, int, int] | None = None
        self._attr_color_temp_kelvin: int | None = None

    @property
    def _state(self) -> dict[str, Any]:
        return (self.coordinator.data or {}).get(self._device, {})

    @property
    def available(self) -> bool:
        return super().available and bool(self._state)

    def _apply_state(self) -> None:
        data = self._state
        if "powerSwitch" in data:
            self._attr_is_on = data["powerSwitch"] == 1
        if "brightness" in data:
            self._attr_brightness = max(0, min(255, round(int(data["brightness"]) * 255 / 100)))
        if "colorRgb" in data:
            value = int(data["colorRgb"])
            self._attr_rgb_color = ((value >> 16) & 0xFF, (value >> 8) & 0xFF, value & 0xFF)
            self._attr_color_mode = ColorMode.RGB
        if "colorTemperatureK" in data:
            self._attr_color_temp_kelvin = int(data["colorTemperatureK"])

    def _handle_coordinator_update(self) -> None:
        self._apply_state()
        super()._handle_coordinator_update()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._apply_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        if not self._attr_is_on:
            await self._api.async_control(self._sku, self._device,
                                         "devices.capabilities.on_off", "powerSwitch", 1)
            self._attr_is_on = True
        if ATTR_BRIGHTNESS in kwargs:
            level = max(1, min(100, round(kwargs[ATTR_BRIGHTNESS] * 100 / 255)))
            await self._api.async_control(self._sku, self._device,
                                         "devices.capabilities.range", "brightness", level)
            self._attr_brightness = kwargs[ATTR_BRIGHTNESS]
        if ATTR_RGB_COLOR in kwargs:
            red, green, blue = kwargs[ATTR_RGB_COLOR]
            await self._api.async_control(self._sku, self._device,
                                         "devices.capabilities.color_setting", "colorRgb",
                                         (red << 16) + (green << 8) + blue)
            self._attr_rgb_color = (red, green, blue)
            self._attr_color_mode = ColorMode.RGB
        if ATTR_COLOR_TEMP_KELVIN in kwargs:
            kelvin = max(2000, min(9000, int(kwargs[ATTR_COLOR_TEMP_KELVIN])))
            await self._api.async_control(self._sku, self._device,
                                         "devices.capabilities.color_setting",
                                         "colorTemperatureK", kelvin)
            self._attr_color_temp_kelvin = kelvin
            self._attr_color_mode = ColorMode.COLOR_TEMP
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._api.async_control(self._sku, self._device,
                                     "devices.capabilities.on_off", "powerSwitch", 0)
        self._attr_is_on = False
        self.async_write_ha_state()
