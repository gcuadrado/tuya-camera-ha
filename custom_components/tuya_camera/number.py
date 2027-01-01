"""Numeric camera controls with schema-derived limits, scale and step."""
from homeassistant.components.number import NumberDeviceClass, NumberMode, RestoreNumber
from homeassistant.const import UnitOfSoundPressure, UnitOfTemperature
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory

from .const import CONF_CAMERAS, DOMAIN
from .entity import (
    NUMBERS,
    LocalEntity,
    async_setup_confirmed_entities,
    restored_temperature_value,
    supported,
)
from .media.talk import DEFAULT_GAIN, MAX_GAIN, set_gain


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([
        MicrophoneGain(entry, camera) for camera in entry.data[CONF_CAMERAS]
        if "accessory_lock" in entry.runtime_data.local_cameras[camera["camera_id"]].schema
    ])
    await async_setup_confirmed_entities(hass, entry, async_add_entities, "number", [
        CameraNumber(entry, camera, code, name)
        for camera in entry.data[CONF_CAMERAS]
        for code, name in NUMBERS.items()
        if supported(entry.runtime_data.local_cameras[camera["camera_id"]], code, "value", writable=True)
    ])


class MicrophoneGain(RestoreNumber):
    """How much louder Home Assistant makes the voice sent to a video intercom."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_mode = NumberMode.SLIDER
    _attr_icon = "mdi:microphone-plus"
    _attr_translation_key = "microphone_gain"
    _attr_native_min_value = 0
    _attr_native_max_value = MAX_GAIN
    _attr_native_step = 3
    _attr_native_unit_of_measurement = UnitOfSoundPressure.DECIBEL

    def __init__(self, entry, camera) -> None:
        self._camera_id = camera["camera_id"]
        self._attr_name = "Microphone gain"
        self._attr_unique_id = f"{self._camera_id}_microphone_gain"
        self._attr_device_info = {"identifiers": {(DOMAIN, self._camera_id)}}
        self._attr_native_value = DEFAULT_GAIN

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last is not None and last.native_value is not None:
            self._attr_native_value = last.native_value
        set_gain(self._camera_id, self._attr_native_value)

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        set_gain(self._camera_id, value)
        self.async_write_ha_state()


class CameraNumber(LocalEntity, RestoreNumber):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX

    def __init__(self, entry, camera, code, name):
        super().__init__(entry, camera, code, name)
        prop = self.local.schema[code]["property"]
        self._factor = 10 ** prop.get("scale", 0)
        self._min_raw = prop["min"]
        self._max_raw = prop["max"]
        self._step_raw = prop.get("step", 1)
        self._attr_native_min_value = self._min_raw / self._factor
        self._attr_native_max_value = self._max_raw / self._factor
        self._attr_native_step = self._step_raw / self._factor
        self._attr_native_unit_of_measurement = prop.get("unit") or None
        if code in ("temp_min_cvalue", "temp_max_cvalue"):
            self._attr_device_class = NumberDeviceClass.TEMPERATURE
            self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS

    @property
    def native_value(self) -> float | None:
        value = self.local.values.get(self.code)
        return value / self._factor if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    async def async_set_native_value(self, value: float) -> None:
        raw = value * self._factor
        if self.device_class == NumberDeviceClass.TEMPERATURE and self._step_raw > 0:
            tolerance = self._step_raw / 2 + 1e-6
            if not (self._min_raw - tolerance <= raw <= self._max_raw + tolerance):
                raise HomeAssistantError("Invalid camera value")
            clamped = min(max(raw, self._min_raw), self._max_raw)
            steps = round((clamped - self._min_raw) / self._step_raw)
            snapped = min(max(self._min_raw + steps * self._step_raw, self._min_raw), self._max_raw)
            await self.local.write(self.code, int(snapped))
            return
        if abs(raw - round(raw)) > 1e-6:
            raise HomeAssistantError("Invalid camera value")
        await self.local.write(self.code, round(raw))

    def restored_state_value(self, state, extra_data=None):
        if self.device_class == NumberDeviceClass.TEMPERATURE:
            return restored_temperature_value(state, extra_data, self.native_unit_of_measurement, self._factor)
        return self.restored_value(state.state)

    def restored_value(self, value: str):
        return float(value) * self._factor
