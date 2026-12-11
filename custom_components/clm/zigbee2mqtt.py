"""What Zigbee2MQTT says about a device that its Home Assistant entities do not.

Home Assistant lists a Zigbee2MQTT action as a device trigger only once it has happened, and a setting Zigbee2MQTT can
only write (a cube's operation mode) as a select that shows what was asked for, not what the device reports. Both are
in Zigbee2MQTT's own messages: `<base>/bridge/devices` (retained) names every action each device can do, and the
device's state message carries the reported settings and each action as it happens. Nothing is read for a device that
does not come from Zigbee2MQTT, and nothing at all without Home Assistant's MQTT integration.
"""

from collections import Counter
import json
import logging
from typing import NamedTuple

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError

_LOGGER = logging.getLogger(__name__)
_BRIDGE_STATE, _BRIDGE_DEVICES = "/bridge/state", "/bridge/devices"
MAX_ACTIONS = 32


class Source(NamedTuple):
    """Where a device's messages are: Zigbee2MQTT's base topic, the device's name there, and its last message."""
    base: str
    name: str
    last: dict

    @property
    def topic(self) -> str:
        return f"{self.base}/{self.name}"


def message(payload) -> dict:
    """A state message's values; an empty one for anything that is not a JSON object."""
    try:
        values = json.loads(payload)
    except (TypeError, ValueError):
        return {}
    return values if isinstance(values, dict) else {}


def settled(values: dict) -> dict:
    """The plain values that stay true after the message: not the action it reports, nor what only goes with it."""
    return {key: value[:255] if isinstance(value, str) else value for key, value in values.items()
            if not key.startswith("action") and (value is None or isinstance(value, (str, int, float)))}


def actions_of(device: dict) -> list[str]:
    """Every action a device of `bridge/devices` can do, as its definition lists them."""
    exposes = (device.get("definition") or {}).get("exposes")
    values = next((expose.get("values") for expose in exposes if isinstance(expose, dict) and expose.get("property") == "action"), None) \
        if isinstance(exposes, list) else None
    return [value for value in values if isinstance(value, str) and 0 < len(value) <= 64 and "*" not in value][:MAX_ACTIONS] \
        if isinstance(values, list) else []


class Zigbee2Mqtt:
    """The actions each Zigbee2MQTT installation's devices can do, and what a listened device's messages report."""

    def __init__(self, hass, learnt):
        self.hass = hass
        # Called when an installation's devices or their actions turn out different from what was known.
        self._learnt = learnt
        self._actions: dict[str, dict[str, list[str]]] = {}
        self._bridges: dict[str, object] = {}

    def source(self, device: str) -> Source | None:
        """Where a Home Assistant device's messages are, read from what Zigbee2MQTT told Home Assistant about it."""
        if "mqtt" not in self.hass.config.components:
            return None
        from homeassistant.components.mqtt.debug_info import info_for_device
        topics, bases, seen = Counter(), Counter(), []
        for entity in info_for_device(self.hass, device)["entities"]:
            payload = entity["discovery_data"]["payload"]
            if not isinstance(payload, dict):
                continue
            if isinstance(payload.get("state_topic"), str):
                topics[payload["state_topic"]] += 1
            for row in payload.get("availability") or []:
                if str(row.get("topic", "")).endswith(_BRIDGE_STATE):
                    bases[row["topic"][:-len(_BRIDGE_STATE)]] += 1
            seen.extend(sent for subscription in entity["subscriptions"] for sent in subscription["messages"])
        if not topics or not bases:
            return None
        base, topic = bases.most_common(1)[0][0], topics.most_common(1)[0][0]
        if not topic.startswith(base + "/"):
            return None
        last = max((sent for sent in seen if sent["topic"] == topic), key=lambda sent: sent["time"], default=None)
        return Source(base, topic[len(base) + 1:], settled(message(last["payload"])) if last else {})

    async def actions(self, device: str) -> list[str]:
        """Every action the device can do; empty until Zigbee2MQTT's list has arrived, which then says so."""
        if (source := self.source(device)) is None:
            return []
        if source.base not in self._bridges:
            await self._follow(source.base)
        return self._actions.get(source.base, {}).get(source.name, [])

    async def _follow(self, base: str) -> None:
        @callback
        def listed(received) -> None:
            try:
                rows = json.loads(received.payload)
            except (TypeError, ValueError):
                return
            found = {row["friendly_name"]: actions for row in rows if isinstance(row, dict) and isinstance(row.get("friendly_name"), str)
                     and (actions := actions_of(row))} if isinstance(rows, list) else {}
            if found != self._actions.get(base, {}):
                self._actions[base] = found
                self._learnt()

        if (remove := await self._subscribe(base + _BRIDGE_DEVICES, listed)) is not None:
            self._bridges[base] = remove

    async def listen(self, device: str, heard):
        """Calls `heard(values, action)` for every state message of the device: the values that stay true, and the
        action it reports, if any. A message the broker had kept reports no action: it happened before. Returns what
        ends it and the values known now, or None when the device is not Zigbee2MQTT's."""
        if (source := self.source(device)) is None:
            return None

        @callback
        def reported(received) -> None:
            values = message(received.payload)
            action = values.get("action")
            heard(settled(values), action if isinstance(action, str) and action and not received.retain else None)

        remove = await self._subscribe(source.topic, reported)
        return (remove, source.last) if remove is not None else None

    async def _subscribe(self, topic: str, received):
        from homeassistant.components.mqtt import async_subscribe
        try:
            return await async_subscribe(self.hass, topic, received)
        except HomeAssistantError as error:
            _LOGGER.debug("Could not listen to %s: %s", topic, error)
            return None

    def close(self) -> None:
        for remove in self._bridges.values():
            remove()
        self._bridges.clear()
        self._actions.clear()
