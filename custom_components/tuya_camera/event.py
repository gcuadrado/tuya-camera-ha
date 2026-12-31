"""Doorbell calls, from the LAN and from Home Assistant's own Tuya integration."""
from __future__ import annotations

import time

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .const import CONF_CAMERAS, DOMAIN
from .media.pace import mark_call
from .ring import COMMAND_CODES, RING_CODES, message_command, ring_command

# The official integration announces each cloud push with this signal.
TUYA_UPDATE = "tuya_entry_update"
# One call is reported by several messages.
SAME_CALL_SECONDS = 15
STALE_SECONDS = 120


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(
        RingEvent(entry, camera) for camera in entry.data[CONF_CAMERAS]
        if any(code in entry.runtime_data.local_cameras[camera["camera_id"]].schema for code in RING_CODES)
    )


class RingEvent(EventEntity):
    """Fire once per doorbell call."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_name = "Doorbell"
    _attr_device_class = EventDeviceClass.DOORBELL

    def __init__(self, entry, camera: dict) -> None:
        self.local = entry.runtime_data.local_cameras[camera["camera_id"]]
        self._last_ring = None
        self._attr_event_types = ["ring"]
        self._attr_unique_id = f"{camera['camera_id']}_ring"
        self._attr_device_info = {"identifiers": {(DOMAIN, camera["camera_id"])}}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.local.on_ring = self.ring
        self.async_on_remove(self._detach)
        self.async_on_remove(async_dispatcher_connect(
            self.hass, f"{TUYA_UPDATE}_{self.local.camera_id}", self.cloud_update,
        ))

    @callback
    def _detach(self) -> None:
        self.local.on_ring = None

    @callback
    def cloud_update(self, updated=None, timestamps=None) -> None:
        """Read only the call messages that this push says have changed."""
        codes = [code for code in updated or () if code in RING_CODES]
        if not codes:
            return
        status = self._cloud_status()
        for code in codes:
            value = status.get(code)
            stamp = (timestamps or {}).get(code)
            old = (isinstance(stamp, (int, float)) and stamp > 0
                   and time.time() - (stamp / 1000 if stamp > 1e11 else stamp) > STALE_SECONDS)
            command = None if old else ring_command(code, value)
            seen = message_command(value) if code in COMMAND_CODES else None
            self.local.trace_ring("cloud", code, "stale" if old else command or seen, bool(command))
            if command:
                self.ring("cloud", command)

    def _cloud_status(self) -> dict:
        for entry in self.hass.config_entries.async_loaded_entries("tuya"):
            manager = getattr(entry.runtime_data, "manager", None)
            device = getattr(manager, "device_map", {}).get(self.local.camera_id)
            if device is not None:
                return device.status or {}
        return {}

    @callback
    def ring(self, source: str, command: str) -> None:
        mark_call(self.local.camera_id)
        now = time.monotonic()
        if self._last_ring is not None and now - self._last_ring < SAME_CALL_SECONDS:
            return
        self._last_ring = now
        self._trigger_event("ring", {"source": source, "command": command})
        self.async_write_ha_state()
