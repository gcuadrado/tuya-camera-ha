"""Camera switches, written and confirmed exclusively over LAN."""
from homeassistant.components.switch import SwitchEntity
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.restore_state import RestoreEntity

from . import status_signal
from .const import CONF_CAMERAS, DOMAIN
from .entity import SWITCHES, LocalEntity, async_setup_confirmed_entities, supported
from .media.cloud import MediaError
from .media.enhance import set_enhanced


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([
        kind(entry, camera) for camera in entry.data[CONF_CAMERAS] for kind in (VoiceEnhancement, ColorView)
        if "accessory_lock" in entry.runtime_data.local_cameras[camera["camera_id"]].schema
    ])
    await async_setup_confirmed_entities(hass, entry, async_add_entities, "switch", [
        CameraSwitch(entry, camera, code, name)
        for camera in entry.data[CONF_CAMERAS]
        for code, name in SWITCHES.items()
        if supported(entry.runtime_data.local_cameras[camera["camera_id"]], code, "bool", writable=True)
    ])


class VoiceEnhancement(SwitchEntity, RestoreEntity):
    """Less noise and a steadier voice in the sound of a video intercom."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_icon = "mdi:account-voice"
    _attr_translation_key = "voice_enhancement"

    def __init__(self, entry, camera) -> None:
        self._camera_id = camera["camera_id"]
        self._attr_name = "Voice enhancement"
        self._attr_unique_id = f"{self._camera_id}_voice_enhancement"
        self._attr_device_info = {"identifiers": {(DOMAIN, self._camera_id)}}
        self._attr_is_on = True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state in ("on", "off"):
            self._attr_is_on = last.state == "on"
        set_enhanced(self._camera_id, self._attr_is_on)

    async def async_turn_on(self, **kwargs) -> None:
        self._set(True)

    async def async_turn_off(self, **kwargs) -> None:
        self._set(False)

    def _set(self, enabled: bool) -> None:
        self._attr_is_on = enabled
        set_enhanced(self._camera_id, enabled)
        self.async_write_ha_state()


class ColorView(SwitchEntity):
    """Color instead of night vision, for as long as the video of an intercom stays open."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_icon = "mdi:palette"
    _attr_translation_key = "color_view"

    def __init__(self, entry, camera) -> None:
        self._camera_id = camera["camera_id"]
        self._entry_id, self._media = entry.entry_id, entry.runtime_data.media
        self._attr_name = "Color view"
        self._attr_unique_id = f"{self._camera_id}_color_view"
        self._attr_device_info = {"identifiers": {(DOMAIN, self._camera_id)}}
        self._attr_is_on = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(self.hass, status_signal(self._entry_id), self._refresh))

    @callback
    def _refresh(self) -> None:
        if (color := self._media.color_view(self._camera_id)) != self._attr_is_on:
            self._attr_is_on = color
            self.async_write_ha_state()

    async def async_turn_on(self, **kwargs) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._set(False)

    async def _set(self, enabled: bool) -> None:
        try:
            await self._media.set_color_view(self._camera_id, enabled)
        except MediaError as err:
            raise HomeAssistantError(str(err)) from err
        finally:
            self._refresh()


class CameraSwitch(LocalEntity, SwitchEntity):
    _attr_entity_category = EntityCategory.CONFIG

    @property
    def is_on(self) -> bool | None:
        value = self.local.values.get(self.code)
        return value if isinstance(value, bool) else None

    async def async_turn_on(self, **kwargs) -> None:
        await self.local.write(self.code, True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.local.write(self.code, False)

    def restored_value(self, value: str):
        return {"on": True, "off": False}.get(value)
