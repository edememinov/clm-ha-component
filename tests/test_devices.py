"""A shared device's actions and readings: every action its action entity names is offered before it has happened, heard
there until Home Assistant lists it as a device trigger, and each firing carries what the device reports beside it."""
import asyncio
from datetime import datetime, timezone
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import AsyncMock, patch

root = Path(__file__).parents[1] / "custom_components" / "clm"
package = types.ModuleType("clm_devices_test")
package.__path__ = [str(root)]
sys.modules[package.__name__] = package


class HomeAssistantError(Exception):
    pass


registry = types.SimpleNamespace(entries=[], devices={})
tracked = []
automations = AsyncMock(return_value={})
initialize = AsyncMock(return_value=lambda: None)
entity_registry = types.SimpleNamespace(async_get=lambda hass: registry,
                                        async_entries_for_device=lambda reg, device: [entry for entry in reg.entries if entry.device_id == device])
device_registry = types.SimpleNamespace(async_get=lambda hass: types.SimpleNamespace(async_get=lambda device: registry.devices.get(device)))
helpers = types.SimpleNamespace(device_registry=device_registry, entity_registry=entity_registry)
modules = {
    "probatio": types.SimpleNamespace(Invalid=ValueError),
    "homeassistant.auth.permissions.const": types.SimpleNamespace(POLICY_READ="read"),
    "homeassistant.components.device_automation": types.SimpleNamespace(DeviceAutomationType=types.SimpleNamespace(TRIGGER="trigger"),
                                                                       async_get_device_automations=automations),
    "homeassistant.core": types.SimpleNamespace(callback=lambda function: function),
    "homeassistant.exceptions": types.SimpleNamespace(HomeAssistantError=HomeAssistantError),
    "homeassistant.helpers": helpers,
    "homeassistant.helpers.event": types.SimpleNamespace(async_track_state_change_event=lambda hass, ids, action: tracked.append((ids, action)) or (lambda: None)),
    "homeassistant.helpers.translation": types.SimpleNamespace(async_get_translations=AsyncMock(return_value={})),
    "homeassistant.helpers.trigger": types.SimpleNamespace(async_initialize_triggers=initialize,
                                                           async_validate_trigger_config=AsyncMock(side_effect=lambda hass, configs: configs)),
}
entities = types.ModuleType(f"{package.__name__}.entities")
entities.SERVICES = {"light": {}, "switch": {}}
entities.snapshot = lambda state: {"state": state.state, "attributes": dict(state.attributes), "changed": "2026-12-08T10:00:00+00:00"}
# devices.py reads entities.py when called, so its stand-in stays.
sys.modules[entities.__name__] = entities
with patch.dict(sys.modules, modules):
    for name in ("const", "devices"):
        spec = importlib.util.spec_from_file_location(f"{package.__name__}.{name}", root / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
devices = module

DEVICE = "a" * 32
REFERENCE = "device." + DEVICE


def entry(entity_id, original_name, category=None):
    return types.SimpleNamespace(entity_id=entity_id, domain=entity_id.split(".")[0], device_id=DEVICE, disabled_by=None,
                                 entity_category=category, original_name=original_name, name=None)


def state(entity_id, value, **attributes):
    return types.SimpleNamespace(entity_id=entity_id, state=value, attributes=attributes, last_changed=datetime(2026, 12, 8, tzinfo=timezone.utc))


class DeviceActionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tracked.clear()
        automations.reset_mock()
        initialize.reset_mock()
        registry.devices = {DEVICE: types.SimpleNamespace(id=DEVICE, name="Living room cube", name_by_user=None, disabled_by=None)}
        registry.entries = [entry("event.living_room_cube_action", "Action"), entry("sensor.living_room_cube_action", "Action"),
                            entry("sensor.living_room_cube_side", "Side"), entry("sensor.living_room_cube_action_angle", "Action angle"),
                            entry("sensor.living_room_cube_battery", "Battery", "diagnostic"), entry("sensor.living_room_cube_voltage", None)]
        self.states = {value.entity_id: value for value in (
            state("event.living_room_cube_action", "2026-12-08T09:00:00+00:00", event_type="shake", event_types=["shake", "flip90", "rotate_right"]),
            state("sensor.living_room_cube_action", "", options=["shake", "flip90", "rotate_right", "tap"]),
            state("sensor.living_room_cube_side", "3"), state("sensor.living_room_cube_action_angle", "-45.5"),
            state("sensor.living_room_cube_battery", "unavailable"), state("sensor.living_room_cube_voltage", "3005"))}
        self.fired = []
        self.hass = types.SimpleNamespace(states=types.SimpleNamespace(get=self.states.get), loop=asyncio.get_running_loop(),
                                          bus=types.SimpleNamespace(async_fire=lambda event, data: self.fired.append((event, data))), config=types.SimpleNamespace(language="en"))
        # Home Assistant already lists the one action that has happened.
        automations.return_value = {DEVICE: [{"platform": "device", "domain": "mqtt", "device_id": DEVICE, "type": "action", "subtype": "shake", "discovery_id": "x"}]}

    async def test_every_named_action_is_offered_once_keyed_as_its_device_trigger_will_be(self):
        found = await devices.DeviceTriggers(self.hass).triggers([DEVICE])
        rows = found[DEVICE]
        self.assertEqual(["action_shake", "action_flip90", "action_rotate_right"], [row["key"] for row in rows])
        self.assertIn("config", rows[0])
        self.assertEqual({"key": "action_flip90", "label": '"flip90" action', "entity": "event.living_room_cube_action", "value": "flip90"}, rows[1])

    async def test_an_action_not_yet_a_device_trigger_is_heard_on_the_event_entity(self):
        triggers = devices.DeviceTriggers(self.hass)
        await triggers.attach({REFERENCE})
        configs = initialize.await_args.args[1]
        self.assertEqual(["action_shake"], [config["id"] for config in configs])
        (ids, acted), = tracked
        self.assertEqual(["event.living_room_cube_action"], ids)
        before = self.states["event.living_room_cube_action"]
        press = state("event.living_room_cube_action", "2026-12-08T10:00:01+00:00", event_type="flip90")
        acted(types.SimpleNamespace(data={"entity_id": press.entity_id, "old_state": before, "new_state": press}))
        # Told only once the message has reached every entity of the device.
        self.assertEqual([], self.fired)
        await asyncio.sleep(0)
        self.assertEqual([(devices.EVENT_FIRED, {"device_id": DEVICE})], self.fired)
        self.assertEqual(("action_flip90", '"flip90" action'), (triggers.last[DEVICE]["key"], triggers.last[DEVICE]["label"]))
        # The action Home Assistant already lists is its device trigger's, not heard twice; coming back is not a press.
        for old, new in ((before, state(press.entity_id, "2026-12-08T10:00:02+00:00", event_type="shake")),
                         (state(press.entity_id, "unavailable"), state(press.entity_id, "2026-12-08T10:00:01+00:00", event_type="flip90"))):
            acted(types.SimpleNamespace(data={"entity_id": press.entity_id, "old_state": old, "new_state": new}))
        await asyncio.sleep(0)
        self.assertEqual(1, len(self.fired))
        # Its readings change the device too; the action entities do not.
        self.assertEqual({"sensor.living_room_cube_side", "sensor.living_room_cube_action_angle", "sensor.living_room_cube_battery", "sensor.living_room_cube_voltage"},
                         set(triggers.members))

    async def test_a_firing_carries_the_device_readings_by_their_own_names(self):
        snap = devices.snapshot(self.hass, REFERENCE, {"at": "2026-12-08T10:00:01+00:00", "key": "action_rotate_right", "label": '"rotate_right" action'})
        self.assertEqual("2026-12-08T10:00:01+00:00", snap["state"])
        self.assertEqual({"side": 3, "action_angle": -45.5, "battery": None, "voltage": 3005,
                          "trigger": "action_rotate_right", "label": '"rotate_right" action', "triggered": "2026-12-08T10:00:01+00:00"}, snap["attributes"])

    def test_an_action_sensor_reports_each_new_value(self):
        old, new = state("sensor.x_action", ""), state("sensor.x_action", "tap")
        self.assertEqual("tap", devices.action_of("sensor.x_action", new, old))
        self.assertIsNone(devices.action_of("sensor.x_action", old, new))
        self.assertIsNone(devices.action_of("sensor.x_action", new, new))


if __name__ == "__main__":
    unittest.main()
