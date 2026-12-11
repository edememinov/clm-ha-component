"""Home Assistant devices CLM may use, by the triggers Home Assistant offers for them and what they are.

A remote paired through Zigbee2MQTT or ZHA lists every press as a device trigger ("4_hold" action, "First button"
pressed), as Home Assistant's own Device trigger shows them; its entities say less (an action sensor is cleared at
once, an event entity may not list every press). So a device can be shared with CLM as well as an entity. It travels
through the same grants as an entity, as `device.<device id>`. CLM is told when one of its triggers fires, by the
`trigger` and `triggered` attributes. A device that is a light, a switch, a cover… stays one: its main entity's kind,
abilities and state travel with it, and CLM's commands for the device go to that entity.

A remote that names its actions on an action entity (Zigbee2MQTT's event entity or action sensor) has each of them
offered at once, as the device trigger Home Assistant will list once it has happened; until then CLM listens to that
entity for it. Every firing carries what the device reports beside it, by each entity's own name: the side a cube
shows and the angle it was turned, a remote's battery.

A device's settings are its selects (a cube's operation mode, a remote's press style). CLM can choose one with the
`set_option` command. What a setting really is comes from the device where it says so: Home Assistant's select only
shows what was asked for when the device reports nothing to it, and then `<setting>_requested` says what it waits for.

Only the triggers of devices CLM's workflows use are attached, and only while they do.
"""

import hashlib
import json
import logging
import re
from datetime import UTC, datetime
from typing import NamedTuple

import probatio as vol
from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.components.device_automation import DeviceAutomationType, async_get_device_automations
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.helpers.translation import async_get_translations
from homeassistant.helpers.trigger import async_initialize_triggers, async_validate_trigger_config

from .const import DOMAIN
from .zigbee2mqtt import Zigbee2Mqtt

_LOGGER = logging.getLogger(__name__)
PREFIX = "device."
# Fired on the bus when a shared device's trigger fires; the bridge sends it to CLM.
EVENT_FIRED = "clm_device_trigger"
MAX_TRIGGERS = 32
# Entities whose values a device reports beside its triggers, sent with it.
READINGS = ("sensor", "binary_sensor")
MAX_READINGS = 24
# What CLM may tell a device itself, whatever its main entity is, and the options each takes; CLM holds the same list.
SERVICES = {"set_option": ("setting", "option")}
# The settings a device is offered with: they and its triggers share the 2 KB CLM keeps of what a device can do.
MAX_SETTINGS = 4
MAX_SETTING_OPTIONS = 12
# What fired last is kept across a restart of Home Assistant.
STORAGE_KEY = f"{DOMAIN}.device_triggers"
_ID = re.compile(r"^[0-9a-f]{20,64}$")


def is_device(reference: str) -> bool:
    return reference.startswith(PREFIX)


def device_id(reference: str) -> str:
    return reference[len(PREFIX):]


def reference(device) -> str | None:
    """The id CLM grants a device under; None for a device id CLM could not hold."""
    return PREFIX + device.id if _ID.match(device.id or "") else None


def permitted(hass, user, reference_id: str) -> bool:
    """A device counts as the account's when it may read one of the device's entities, or is an administrator."""
    if user is None or not user.is_active or not is_device(reference_id):
        return False
    device = dr.async_get(hass).async_get(device_id(reference_id))
    if device is None or device.disabled_by is not None:
        return False
    if user.is_admin:
        return True
    return any(user.permissions.check_entity(entry.entity_id, POLICY_READ)
               for entry in er.async_entries_for_device(er.async_get(hass), device.id))


def main_entity(hass, reference_id: str) -> str | None:
    """The entity that says what the device is: the first, in the order CLM's services are listed (lights first), that
    is not a configuration or diagnostic entity. None for a device that only reports (a remote)."""
    from .entities import SERVICES
    entries = [entry for entry in er.async_entries_for_device(er.async_get(hass), device_id(reference_id))
               if entry.disabled_by is None and entry.entity_category is None and entry.domain in SERVICES]
    for domain in SERVICES:
        for entry in entries:
            if entry.domain == domain:
                return entry.entity_id
    return None


def _slug(text) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", str(text or "").lower()).strip("_")


def _entries(hass, reference_id: str) -> list:
    return [entry for entry in er.async_entries_for_device(er.async_get(hass), device_id(reference_id)) if entry.disabled_by is None]


def _own_name(hass, entry) -> str:
    """An entity's name without its device's, as the integration gives it: "Action angle" is `action_angle`."""
    if name := _slug(entry.original_name):
        return name
    object_id = entry.entity_id.split(".", 1)[-1]
    device = dr.async_get(hass).async_get(entry.device_id) if entry.device_id else None
    prefix = _slug((device.name_by_user or device.name) if device else "")
    return object_id[len(prefix) + 1:] if prefix and object_id.startswith(prefix + "_") else object_id


def _is_action(hass, entry) -> bool:
    return entry.domain in ("event", "sensor") and _own_name(hass, entry) == "action"


def action_entity(hass, reference_id: str) -> tuple[str, list[str]] | None:
    """The device's action entity and every action it names: an event entity's event types, or an action sensor's
    options. An event entity is preferred: every press changes it, the same action twice included."""
    found = None
    for entry in _entries(hass, reference_id):
        if not _is_action(hass, entry):
            continue
        state = hass.states.get(entry.entity_id)
        values = state.attributes.get("event_types" if entry.domain == "event" else "options") if state else None
        names = [value for value in values if isinstance(value, str) and value.strip() and len(value) <= 64][:MAX_TRIGGERS] \
            if isinstance(values, (list, tuple)) else []
        if names and (found is None or entry.domain == "event"):
            found = (entry.entity_id, names)
    return found


def action_of(entity_id: str, new, old) -> str | None:
    """The action an action entity's change reports, or None: an event entity's new press (its state is the time of
    the press; coming back from unavailable shows the last one again), or an action sensor's new value."""
    if new is None or new.state in ("unknown", "unavailable", ""):
        return None
    if entity_id.startswith("event."):
        if old is not None and (old.state == new.state or old.state == "unavailable"):
            return None
        value = new.attributes.get("event_type")
        return value if isinstance(value, str) else None
    return new.state if old is None or old.state != new.state else None


def _reading(value):
    if value in (None, "", "unknown", "unavailable"):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)[:255]
    if number != number or abs(number) == float("inf"):
        return None
    return int(number) if number.is_integer() and re.fullmatch(r"-?\d+", str(value).strip()) else number


def readings(hass, reference_id: str) -> dict:
    """What the device reports beside its triggers, by each entity's own name (`side`, `action_angle`, `battery`):
    numbers as numbers, an unknown or unavailable value as None. Its main entity and action entities are not readings."""
    main = main_entity(hass, reference_id)
    values: dict = {}
    for entry in _entries(hass, reference_id):
        if entry.domain not in READINGS or entry.entity_id == main or _is_action(hass, entry) or len(values) >= MAX_READINGS:
            continue
        if (state := hass.states.get(entry.entity_id)) is not None and (name := _own_name(hass, entry)) and name not in values:
            values[name] = _reading(state.state)
    return values


def members(hass, reference_id: str) -> list[str]:
    """The entities whose change changes the device as CLM reads it: its main entity and its readings."""
    main = main_entity(hass, reference_id)
    return [entry.entity_id for entry in _entries(hass, reference_id)
            if entry.entity_id == main or entry.domain in READINGS and not _is_action(hass, entry)]


class Setting(NamedTuple):
    """One select of a device: its own name, its entity, what can be chosen, and what Home Assistant shows as chosen.
    `assumed`: Home Assistant shows what was asked for, because nothing tells it what the device did."""
    key: str
    entity: str
    options: list[str]
    chosen: str | None
    assumed: bool


def settings(hass, reference_id: str) -> list[Setting]:
    """The device's selects that set it up, beside its main entity."""
    main, found = main_entity(hass, reference_id), []
    for entry in _entries(hass, reference_id):
        if entry.domain != "select" or entry.entity_id == main or (state := hass.states.get(entry.entity_id)) is None:
            continue
        options = state.attributes.get("options")
        options = [option for option in options if isinstance(option, str) and 0 < len(option) <= 64] if isinstance(options, (list, tuple)) else []
        if options and (name := _own_name(hass, entry)):
            found.append(Setting(name, entry.entity_id, options, state.state if state.state in options else None, state.attributes.get("assumed_state") is True))
    return found


def label(hass, reference_id: str, fallback: str | None = None) -> str:
    device = dr.async_get(hass).async_get(device_id(reference_id))
    name = (device.name_by_user or device.name) if device else None
    return (name or fallback or "")[:128].strip() or "Device"


def trigger_key(config: dict) -> str:
    """A stable name for one trigger of a device, as CLM saves it: "action_4_hold", "battery_level_<entity>"."""
    parts = [str(config.get(name) or "") for name in ("type", "subtype")]
    if config.get("entity_id"):
        parts.append(str(config["entity_id"]).split(".", 1)[-1])
    key = re.sub(r"[^a-z0-9_]+", "_", "_".join(part for part in parts if part).lower()).strip("_")[:64]
    if not key:
        key = hashlib.sha256(repr(sorted(config.items())).encode()).hexdigest()[:16]
    return key


async def _label(hass, config: dict, translations: dict[str, str]) -> str:
    """The words Home Assistant's Device trigger shows: its integration's translation, with the subtype and entity
    name filled in, or else "<subtype>" <type>, as its frontend falls back to."""
    domain, kind, subtype = config.get("domain", ""), str(config.get("type") or ""), str(config.get("subtype") or "")
    subtype_text = translations.get(f"component.{domain}.device_automation.trigger_subtype.{subtype}", subtype)
    template = translations.get(f"component.{domain}.device_automation.trigger_type.{kind}")
    entity_name = ""
    if config.get("entity_id"):
        # Device triggers name the entity by its registry id; the registry knows both.
        entry = er.async_get(hass).async_get(config["entity_id"])
        state = hass.states.get(entry.entity_id if entry else config["entity_id"])
        entity_name = (state.name if state else None) or (entry.name or entry.original_name if entry else None) or (entry.entity_id if entry else config["entity_id"])
    if template:
        text = template.replace("{subtype}", subtype_text).replace("{entity_name}", entity_name)
    elif subtype:
        text = f'"{subtype_text}" {kind.replace("_", " ")}'
    else:
        text = " ".join(filter(None, [entity_name, kind.replace("_", " ")]))
    return text.strip()[:96] or kind


class DeviceTriggers:
    """Each device's triggers, read once and again when the registries change, and the ones attached for CLM."""

    def __init__(self, hass, learnt=lambda: None):
        self.hass = hass
        self._found: dict[str, list[dict]] = {}
        self._attached: dict[str, object] = {}
        # Per device: the trigger that fired last, and when, as CLM is sent it.
        self.last: dict[str, dict] = {}
        self._store = Store(hass, 1, STORAGE_KEY, private=True)
        # Per listened device: what its own messages report, and the settings asked for that it has not reported yet.
        self.reported: dict[str, dict] = {}
        self.requested: dict[str, dict[str, str]] = {}

        def relearnt():
            self.forget()
            learnt()

        self.zigbee = Zigbee2Mqtt(hass, relearnt)
        # Main entity or reading → device reference, for the devices attached.
        self.members: dict[str, str] = {}

    async def load(self) -> None:
        kept = await self._store.async_load()
        if isinstance(kept, dict):
            self.last = {device: record for device, record in kept.items()
                         if isinstance(record, dict) and all(isinstance(record.get(key), str) for key in ("at", "key", "label"))} | self.last

    def forget(self, device: str | None = None) -> None:
        """Read the triggers again next time, for one device or all: a trigger Home Assistant learnt since (Zigbee2MQTT
        lists one the first time it fires) is then offered and listened to. The next exchange attaches them again."""
        for known in ([device] if device else list(self._found)):
            # A device not read yet costs nothing to forget; one read is read again on its own next time.
            self._found.pop(known, None)
            if (remove := self._attached.pop(known, None)) is not None:
                remove()

    async def triggers(self, device_ids) -> dict[str, list[dict]]:
        """Device id → [{key, label, config}], for those with triggers. Unknown ones are read in one pass."""
        wanted = [device for device in device_ids if device not in self._found]
        if wanted:
            try:
                # Asked for every device, Home Assistant skips those without triggers; asked for one, it raises.
                found = await async_get_device_automations(self.hass, DeviceAutomationType.TRIGGER, None if len(wanted) > 1 else wanted)
            except HomeAssistantError:
                found = {}
            domains = {config.get("domain") for configs in found.values() for config in configs if config.get("domain")}
            translations = await async_get_translations(self.hass, self.hass.config.language or "en", "device_automation", domains) if domains else {}
            for device in {*wanted, *found}:
                rows, keys = [], set()
                for config in found.get(device, [])[:MAX_TRIGGERS * 2]:
                    key = trigger_key(config)
                    if key not in keys:
                        keys.add(key)
                        rows.append({"key": key, "label": await _label(self.hass, config, translations), "config": dict(config)})
                # Actions the device has not done yet: Home Assistant lists their device triggers only once they have.
                # Keyed as those will be, so a workflow saved now keeps working when Home Assistant lists them.
                # Named by its action entity, or else by Zigbee2MQTT itself, and then heard in the device's messages.
                entity, values = action_entity(self.hass, PREFIX + device) or (None, await self.zigbee.actions(device))
                for value in values:
                    key = trigger_key({"type": "action", "subtype": value})
                    if key not in keys:
                        keys.add(key)
                        rows.append({"key": key, "label": f'"{value}" action', "entity": entity, "value": value})
                # Actions first: a device with many sensors lists a trigger per reading, which give way to the cap first.
                rows.sort(key=lambda row: not row["key"].startswith("action_"))
                self._found[device] = rows[:MAX_TRIGGERS]
        return {device: self._found.get(device, []) for device in device_ids}

    async def catalogue(self, user) -> list[dict]:
        """The devices this account could use: those with triggers, named as in Home Assistant, with their triggers."""
        devices = [device for device in dr.async_get(self.hass).devices if device.disabled_by is None and reference(device)]
        found = await self.triggers([device.id for device in devices])
        rows = []
        for device in devices:
            triggers, ref = found.get(device.id) or [], reference(device)
            if not triggers or not permitted(self.hass, user, ref):
                continue
            rows.append({"id": ref, "label": label(self.hass, ref), "domain": "device", "traits": self.traits(ref, triggers)})
        return rows

    def traits(self, ref: str, triggers: list[dict]) -> dict:
        """What its main entity is and can do (a light's colour modes, a cover's features), its model and settings, and its triggers."""
        from .entities import traits as entity_traits
        found: dict = {}
        if (entity := main_entity(self.hass, ref)) and (state := self.hass.states.get(entity)):
            found = {**entity_traits(state), "kind": state.domain}
        if device := dr.async_get(self.hass).async_get(device_id(ref)):
            # The maker's model number where the integration knows it ("CTP-R01"), else the model's name.
            model = getattr(device, "model_id", None) or getattr(device, "model", None)
            found.update({key: value[:64] for key, value in (("manufacturer", getattr(device, "manufacturer", None)), ("model", model)) if value})
        if chosen := [{"key": setting.key, "options": setting.options[:MAX_SETTING_OPTIONS]} for setting in settings(self.hass, ref)[:MAX_SETTINGS]]:
            found["settings"] = chosen
        listed = [{"key": trigger["key"], "label": trigger["label"]} for trigger in triggers]
        # CLM keeps at most 2 KB of what a device can do: the triggers give way first.
        while listed and len(json.dumps({**found, "triggers": listed})) > 1900:
            listed.pop()
        return {**found, "triggers": listed}

    async def attach(self, references: set[str]) -> None:
        """Listens to the triggers of exactly these devices; a device no longer named is let go."""
        wanted = {device_id(ref) for ref in references if is_device(ref)}
        # A device's main entity changing (a light switched) or a reading (a cube's side) changes the device as CLM reads it.
        self.members = {entity: PREFIX + device for device in wanted for entity in members(self.hass, PREFIX + device)}
        for device in list(self._attached):
            if device not in wanted:
                self._attached.pop(device)()
        for known in (self.reported, self.requested):
            for device in known.keys() - wanted:
                del known[device]
        found = await self.triggers(sorted(wanted - set(self._attached)))
        for device, triggers in found.items():
            configs, listened, entity = [], {}, None
            for trigger in triggers:
                if "config" not in trigger:
                    # Not a Home Assistant device trigger yet: heard on the device's action entity.
                    listened[trigger["value"]], entity = trigger["key"], trigger["entity"]
                    continue
                try:
                    configs.extend(await async_validate_trigger_config(self.hass, [{**trigger["config"], "id": trigger["key"]}]))
                except (vol.Invalid, HomeAssistantError) as error:
                    _LOGGER.debug("Skipping trigger %s of device %s: %s", trigger["key"], device, error)
            labels = {trigger["key"]: trigger["label"] for trigger in triggers}

            @callback
            def fired(variables, context=None, device=device, labels=labels):
                key = (variables.get("trigger") or {}).get("id")
                if key in labels:
                    self._fire(device, key, labels[key])

            @callback
            def acted(event, device=device, listened=listened, labels=labels):
                value = action_of(event.data.get("entity_id", ""), event.data.get("new_state"), event.data.get("old_state"))
                if value in listened:
                    self._fire(device, listened[value], labels[listened[value]])

            @callback
            def reported(values, action, device=device, heard={} if entity else listened, labels=labels):
                self._report(device, values)
                if action in heard:
                    self._fire(device, heard[action], labels[heard[action]])

            @callback
            def chosen(event, device=device):
                self._chosen(device, event.data.get("new_state"), event.data.get("old_state"))

            removers = []
            if own := [setting.entity for setting in settings(self.hass, PREFIX + device)]:
                removers.append(async_track_state_change_event(self.hass, own, chosen))
            if (following := await self.zigbee.listen(device, reported)) is not None:
                removers.append(following[0])
                # Its last message, from before CLM listened: told now, not with the next regular exchange.
                if device not in self.reported:
                    self._report(device, following[1])
            if configs and (remove := await async_initialize_triggers(self.hass, configs, fired, DOMAIN, f"CLM device {device}", self._log)):
                removers.append(remove)
            if listened and entity:
                removers.append(async_track_state_change_event(self.hass, [entity], acted))
            if removers:
                self._attached[device] = lambda removers=removers: [remove() for remove in removers]

    def _fire(self, device: str, key: str, text: str) -> None:
        """Records a firing and tells the bridge once the message that carried it has reached every entity of the
        device: a cube's side and angle, sent with the action, are then its readings, and a reading changed before
        does not already say it fired."""
        record = {"at": datetime.now(UTC).isoformat(), "key": key, "label": text}

        def deliver():
            self.last[device] = record
            self._store.async_delay_save(lambda: self.last, 5)
            self.hass.bus.async_fire(EVENT_FIRED, {"device_id": device})

        self.hass.loop.call_soon(deliver)

    def _report(self, device: str, values: dict) -> None:
        """What the device's own message says. CLM is told at once when that changes one of its settings; the rest goes
        with the next firing or reading."""
        before = self.reported.get(device, {})
        self.reported[device] = {**before, **values}
        moved = [setting.key for setting in settings(self.hass, PREFIX + device) if setting.key in values and values[setting.key] != before.get(setting.key)]
        waiting = self.requested.get(device, {})
        # A setting that moved is decided: by what was asked for, or by hand on the device.
        met = [key for key, option in waiting.items() if key in moved or values.get(key) == option]
        for key in met:
            del waiting[key]
        if moved or met:
            self._changed(device)

    def _chosen(self, device: str, new, old) -> None:
        """A setting's select changed: told to CLM, and waited for when the select only shows what was asked for."""
        setting = next((setting for setting in settings(self.hass, PREFIX + device) if new is not None and setting.entity == new.entity_id), None)
        if setting is None or setting.chosen is None or old is None or old.state == new.state:
            return
        if setting.assumed:
            # Coming back from unavailable shows the last choice again: nobody asked for it now.
            if old.state not in setting.options:
                return
            self.request(device, setting.key, setting.chosen)
        else:
            self._changed(device)

    def request(self, device: str, key: str, option: str) -> None:
        """A setting was asked for; until the device reports it, CLM reads it as requested."""
        if self.reported.get(device, {}).get(key) == option:
            self.requested.get(device, {}).pop(key, None)
        else:
            self.requested.setdefault(device, {})[key] = option
        self._changed(device)

    def _changed(self, device: str) -> None:
        self.hass.bus.async_fire(EVENT_FIRED, {"device_id": device, "fired": False})

    def says(self, device: str) -> dict:
        """What CLM reads of a device beside its entities: when it was last heard, where its messages say so, its
        settings as they really are, and what each setting waits for."""
        reported = self.reported.get(device, {})
        values = {"last_seen": reported["last_seen"]} if reported.get("last_seen") else {}
        for setting in settings(self.hass, PREFIX + device):
            values[setting.key] = reported.get(setting.key) if setting.assumed else setting.chosen
        waiting = {f"{key}_requested": option for key, option in self.requested.get(device, {}).items()}
        return {**values, **waiting}

    def detach(self) -> None:
        for remove in self._attached.values():
            remove()
        self._attached.clear()
        self.zigbee.close()

    @staticmethod
    def _log(level, message, **kwargs) -> None:
        _LOGGER.log(level, message, **kwargs)


def available(hass, reference_id: str) -> bool:
    """Whether any of the device's entities can be reached; a device none of whose entities has a state yet counts."""
    states = [state.state for entry in _entries(hass, reference_id) if (state := hass.states.get(entry.entity_id)) is not None]
    return not states or any(state != "unavailable" for state in states)


def snapshot(hass, reference_id: str, triggers: DeviceTriggers | None) -> dict:
    """A device as CLM reads it: its main entity's state and attributes (a light's on and brightness), its readings and
    settings, and which trigger fired last and when. A device with no main entity has the time it last fired as its
    state, or "unavailable" when none of its entities can be reached."""
    from .entities import snapshot as entity_snapshot
    entity = main_entity(hass, reference_id)
    state = hass.states.get(entity) if entity else None
    main = entity_snapshot(state) if state else None
    fired = triggers.last.get(device_id(reference_id)) if triggers else None
    own, reported = (main["attributes"] if main else {}), {**(triggers.says(device_id(reference_id)) if triggers else {}), **readings(hass, reference_id)}
    last = {"trigger": fired["key"], "label": fired["label"], "triggered": fired["at"]} if fired else {}
    attributes = {**reported, **own, **last}
    # CLM keeps at most 4 KB: the readings give way first, then the main entity's attributes.
    while len(json.dumps(attributes, default=str)) > 4000 and (reported or own):
        (reported or own).popitem()
        attributes = {**reported, **own, **last}
    value = main["state"] if main else "unavailable" if not available(hass, reference_id) else fired["at"] if fired else "unknown"
    changed = max(filter(None, [main["changed"] if main else None, fired["at"] if fired else None]), default=datetime.now(UTC).isoformat())
    return {"id": reference_id, "state": value, "attributes": attributes, "changed": changed}
