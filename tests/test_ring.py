"""Doorbell calls by LAN and cloud, with Home Assistant replaced by small stand-ins."""
import asyncio
import base64
import importlib
import json
import sys
import time
import types

import pytest

from custom_components.tuya_camera import ring
from custom_components.tuya_camera.media import lan as media_lan
from custom_components.tuya_camera.media.crypto import pack_signal

SCHEMA = [{"id": 1, "code": "motion_switch", "property": {"type": "bool"}},
          {"id": 212, "code": "initiative_message", "property": {"type": "raw"}},
          {"id": 154, "code": "doorbell_pic", "property": {"type": "raw"}},
          {"id": 136, "code": "doorbell_active", "property": {"type": "string"}},
          {"id": 185, "code": "alarm_message", "property": {"type": "string"}}]


def message(cmd, secret="s3cret"):
    return base64.b64encode(json.dumps({"v": "4.0", "cmd": cmd, "type": "image",
                                        "files": [{"data": secret}]}).encode()).decode()


@pytest.fixture
def ha(monkeypatch):
    """Only the names that lan.py and event.py import."""
    class EventEntity:
        async def async_added_to_hass(self): ...
        def async_on_remove(self, function): self.removers = [*getattr(self, "removers", []), function]
        def _trigger_event(self, kind, attributes): self.fired = [*getattr(self, "fired", []), (kind, attributes)]
        def async_write_ha_state(self): ...

    listeners = {}
    names = {
        "homeassistant": {}, "homeassistant.components": {}, "homeassistant.helpers": {},
        "homeassistant.components.event": {"EventEntity": EventEntity, "EventDeviceClass": types.SimpleNamespace(DOORBELL="doorbell")},
        "homeassistant.core": {"callback": lambda f: f, "HomeAssistant": object},
        "homeassistant.exceptions": {"HomeAssistantError": RuntimeError},
        "homeassistant.helpers.dispatcher": {
            "async_dispatcher_send": lambda *a: None,
            "async_dispatcher_connect": lambda hass, name, f: listeners.setdefault(name, f) and (lambda: None)},
    }
    for name, content in names.items():
        module = types.ModuleType(name)
        module.__dict__.update(content)
        monkeypatch.setitem(sys.modules, name, module)
    for name in ("tinytuya", "tinytuya.scanner"):
        if name not in sys.modules:
            try:
                importlib.import_module(name)
            except ImportError:
                module = types.ModuleType(name)
                module.scanner = module
                monkeypatch.setitem(sys.modules, name, module)
    for name in ("lan", "event"):
        monkeypatch.delitem(sys.modules, f"custom_components.tuya_camera.{name}", raising=False)
    return types.SimpleNamespace(
        lan=importlib.import_module("custom_components.tuya_camera.lan"),
        event=importlib.import_module("custom_components.tuya_camera.event"), listeners=listeners)


async def build(ha, status=None):
    camera = {"camera_id": "cam", "camera_name": "Intercom", "local": {"schema": SCHEMA, "local_key": "k"}}
    local = ha.lan.LocalCamera(None, "entry", camera)
    entry = types.SimpleNamespace(data={"cameras": [camera], ha.event.CONF_CAMERAS: [camera]},
                                  runtime_data=types.SimpleNamespace(local_cameras={"cam": local}))
    added = []
    await ha.event.async_setup_entry(None, entry, added.extend)
    entity = added[0]
    device = types.SimpleNamespace(status=status or {})
    cloud = types.SimpleNamespace(runtime_data=types.SimpleNamespace(manager=types.SimpleNamespace(device_map={"cam": device})))
    entity.hass = types.SimpleNamespace(config_entries=types.SimpleNamespace(async_loaded_entries=lambda domain: [cloud]))
    entity.fired = []
    await entity.async_added_to_hass()
    return local, entity, device


def test_only_doorbell_messages_are_calls():
    assert ring.ring_command("initiative_message", message("ipc_doorbell_to_154")) == "ipc_doorbell_to_154"
    assert ring.ring_command("initiative_message", message("ipc_motion")) is None
    assert ring.ring_command("doorbell_active", "x") == "doorbell_active"
    for bad in ("", None, 5, "%%%", "bm9qc29u", message("<script>")):
        assert ring.ring_command("initiative_message", bad) is None


def test_cloud_push_rings_once(ha):
    async def run():
        local, entity, device = await build(ha, {"initiative_message": message("ipc_doorbell_to_154")})
        push = ha.listeners["tuya_entry_update_cam"]
        push(None, None)
        push(["basic_osd"], None)
        assert entity.fired == []
        push(["initiative_message"], {"initiative_message": int(time.time() * 1000)})
        push(["initiative_message"], None)
        assert entity.fired == [("ring", {"source": "cloud", "command": "ipc_doorbell_to_154"})]
        entity._last_ring -= 60
        push(["initiative_message"], {"initiative_message": int((time.time() - 3600) * 1000)})
        device.status = {"initiative_message": message("ipc_motion")}
        push(["initiative_message"], None)
        assert len(entity.fired) == 1
        assert [t["command"] for t in local.ring_trace] == ["ipc_doorbell_to_154", "ipc_doorbell_to_154", "stale", "ipc_motion"]
        assert "s3cret" not in json.dumps(local.ring_trace)
    asyncio.run(run())


def test_lan_push_rings_and_first_report_does_not(ha):
    async def run():
        key = b"0123456789abcdef"
        local, entity, _ = await build(ha)
        signaling = media_lan.LanSignaling.__new__(media_lan.LanSignaling)
        signaling.__dict__.update(camera={"camera_id": "cam"}, local={"schema": SCHEMA}, session_key=key, version="3.4", battery=None, values={},
                                  signals=asyncio.Queue(), reports=asyncio.Queue(), dp_replies=0, on_battery=None,
                                  dp_reply_event=asyncio.Event(), usable_report=asyncio.Event(),
                                  initial_report=asyncio.Event(), _initial_status_seen=False)
        frames = [(16, {"dps": {"212": message("ipc_doorbell_old"), "1": True}}),
                  (8, {"data": {"dps": {"212": message("ipc_motion")}}}),
                  (8, {"data": {"dps": {"212": message("ipc_doorbell_to_154")}}}),
                  (8, {"data": {"dps": {"212": message("ipc_doorbell_to_154"), "154": "pic"}}})]
        packed = [pack_signal(key, n, cmd, body, version="3.4") for n, (cmd, body) in enumerate(frames, 1)]

        async def read():
            if not packed:
                raise ConnectionError
            return packed.pop(0)
        signaling._read_raw_frame = read
        with pytest.raises(ConnectionError):
            await signaling._read_signals()
        while not signaling.reports.empty():
            values, initial = signaling.reports.get_nowait()
            assert "s3cret" not in json.dumps(values)
            local._apply({"dps": values}, live=not initial)
        assert entity.fired == [("ring", {"source": "lan", "command": "ipc_doorbell_to_154"})]
        log = [entry[1:] for entry in media_lan.DP_LOG["cam"]]
        assert log[-1] == (8, ["initiative_message", "doorbell_pic"]) and "s3cret" not in json.dumps(log)
        assert local.values["motion_switch"] is True and "initiative_message" not in local.values
    asyncio.run(run())


def test_ring_starts_call_mode(ha, monkeypatch):
    from custom_components.tuya_camera.media import pace
    monkeypatch.setattr(pace, "_calls", {})
    event = importlib.import_module("custom_components.tuya_camera.event")
    entity = event.RingEvent.__new__(event.RingEvent)
    entity.local, entity._last_ring = types.SimpleNamespace(camera_id="cam"), None
    entity.ring("cloud", "ipc_doorbell_to_154")
    assert pace.in_call("cam") and entity.fired


def test_diagnostics_list_sessions_without_secrets(ha, monkeypatch):
    names = types.ModuleType("homeassistant.config_entries")
    names.ConfigEntry = object
    monkeypatch.setitem(sys.modules, names.__name__, names)
    monkeypatch.setattr(sys.modules["custom_components.tuya_camera"], "VERSION", "0.6.0", raising=False)
    monkeypatch.delitem(sys.modules, "custom_components.tuya_camera.diagnostics", raising=False)
    diagnostics = importlib.import_module("custom_components.tuya_camera.diagnostics")
    from custom_components.tuya_camera.media import runtime
    data = {"application": "tuya_smart", "username": "test", "api_host": "a1.tuyaus.com", "sid": "sid",
            "ecode": "ecode", "phone_device_id": "phone", "cameras": [], "uid": "secret-uid"}
    media = runtime.MediaRuntime(None, data, lambda: None, lambda: None)

    async def run():
        local = {"host": "127.0.0.1", "local_key": "secret-key-12345", "schema": [{"code": "accessory_lock"}]}
        session = media._lan_session({"camera_id": "cam", "local": local}, lambda *_: None)
        session.smoother.stalls.append(("10:00:00", 1.2, "call"))
        await session.close()
        found = types.SimpleNamespace(media=media, relays={}, local_cameras={})
        return await diagnostics.async_get_config_entry_diagnostics(None, types.SimpleNamespace(runtime_data=found))
    text = json.dumps(result := asyncio.run(run()))
    assert result["lan_sessions"][0]["ended"] == "closed_here" and "10:00:00" in text and "secret" not in text
