from __future__ import annotations

from aiohttp import web
from homeassistant.components.camera import Camera
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_aiohttp_proxy_stream
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import TVTArchiveApiError
from .const import DEVICE_DVR, DOMAIN
from .entity import TVTArchiveEntity

MJPEG = "multipart/x-mixed-replace;boundary=frame"


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    async_add_entities(
        TVTLiveCamera(
            coordinator, entry.entry_id, str(camera["id"]), str(camera.get("name", camera["id"]))
        )
        for camera in coordinator.data.get("cameras", [])
        if camera.get("device") == DEVICE_DVR
    )


class TVTLiveCamera(TVTArchiveEntity, Camera):
    _attr_translation_key = "live"

    def __init__(self, coordinator, entry_id, camera_id, camera_name):
        TVTArchiveEntity.__init__(self, coordinator, entry_id, camera_id, camera_name)
        Camera.__init__(self)
        self._attr_unique_id = f"{entry_id}:{camera_id}:live"

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        try:
            return await self.coordinator.api.live_snapshot(self.camera_id)
        except TVTArchiveApiError:
            return None

    async def handle_async_mjpeg_stream(self, request: web.Request) -> web.StreamResponse:
        response = await self.coordinator.api.open_live(self.camera_id)
        try:
            return await async_aiohttp_proxy_stream(
                self.hass, request, response.content, response.headers.get("Content-Type", MJPEG)
            )
        finally:
            response.release()
