#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Turn the messages of rvc2mqtt.py into device states for Home Assistant.

What to publish is described in a coach definition file (YAML). A state is
published when it changes, and repeated at a slow interval otherwise.
It also carries out the commands from Home Assistant, but only the types that
are allowed with --commands. They are sent through rvc2mqtt.py.
"""

import argparse
import json
import math
import os
import queue
import re
import signal
import ssl
import sys
import time

DEFAULT_CONFIG = "/etc/rvc/coach.yml"
VERSION = "2026.12"
NOT_PASSED = ("pktepoch", "pktdatetime", "data", "target")
PLACEHOLDER = re.compile(r"\{([^}]+)\}")


class ConfigError(Exception):
    pass


def log(message):
    print(message, file=sys.stderr, flush=True)


def number(value):
    """The value as int or float, or None for 'n/a' and other text."""
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    return int(value) if value.is_integer() else value


def similar(old, new, deadband):
    """True when new differs from old by no more than the deadband."""
    if isinstance(old, dict) and isinstance(new, dict):
        return old.keys() == new.keys() and all(similar(old[k], new[k], deadband) for k in old)
    if deadband and isinstance(old, (int, float)) and isinstance(new, (int, float)):
        return abs(old - new) <= deadband + 1e-9
    return old == new


def encode(payload):
    if isinstance(payload, dict):
        return json.dumps(payload, separators=(",", ":"))
    return str(payload)


# --- Definition file -------------------------------------------------------

LIMITS = {"min_interval", "deadband"}
# What Home Assistant needs to know about a device. extra is added as it is
ENTITY = {"id", "unique_id", "name", "device", "icon", "extra"}
# How a cover moves, and how that is shown
MOVES = {"travel", "run", "estimate", "position", "optimistic"}
SHADE = MOVES | {"reverse"}
SECTIONS = {
    # section: (required keys, optional keys)
    "status": ({"dgn", "topic"}, {"base", "value", "fields", "pass", "when", "data_prefix",
                                  "instances", "names", "na_zero", "stale", "event", "expires"} | LIMITS),
    "speed_fans": ({"topic", "speeds"}, ENTITY),
    "covers": ({"topic", "open", "close"}, MOVES | {"class", "command", "payloads"} | ENTITY),
    "climate": ({"topic", "thermostat"}, {"air_conditioner", "heat_load", "ambient", "steps", "command",
                                             "temperature", "range", "link", "step_up", "step_down"} | LIMITS | ENTITY),
    "auto_off": ({"load"}, {"input", "delay", "panel", "panel_level"}),
}
SINGLE = {
    "loads": ({"dgn"}, {"topic", "ignore"}),
    "shades": ({"topic"}, {"instances"} | SHADE),
    "panels": ({"topic", "groups"}, {"all"}),
    "transfer_switch": ({"topic", "dgn", "sources"}, set()),
    "generator": ({"command", "start", "stop"}, {"prime_time", "start_time", "stop_time"}),
    "diagnostics": ({"modules"}, {"missing_after"}),
    "discovery": ({"node", "main_device"}, {"prefix", "unique_ids", "device", "device_ids", "availability"}),
}
# Sections with an entity for each number
NUMBERED = {"lights": {"dimmable"}, "switches": {"ac_load"}, "fans": set(),
            "locks": {"instances", "lock_load", "unlock_load"}, "buttons": set()}
SETTINGS = {"version", "name", "base", "command_base", "refresh", "timeout"}
VALUE_KEYS = {"field", "map", "default", "na", "scale", "divide_by", "round", "floor",
              "wrap_below", "wrap_add"}


# device_class, unit
KINDS = {"voltage": ("voltage", "V"), "current": ("current", "A"), "frequency": ("frequency", "Hz"),
         "power": ("power", "W"), "reactive_power": ("reactive_power", "var"),
         "temperature": ("temperature", "\u00b0F"), "duration": ("duration", "h"), "percent": (None, "%")}


def check_keys(where, item, required, optional):
    if not isinstance(item, dict):
        raise ConfigError("{}: expected a mapping".format(where))
    missing, unknown = required - item.keys(), item.keys() - required - optional
    if missing:
        raise ConfigError("{}: missing {}".format(where, ", ".join(sorted(missing))))
    if unknown:
        raise ConfigError("{}: unknown {}".format(where, ", ".join(sorted(map(str, unknown)))))


def shade_settings(shades, instance):
    """What applies to all shades, and what is different for this one."""
    instances = shades.get("instances")
    own = instances.get(instance) if isinstance(instances, dict) else None
    return dict({key: shades[key] for key in SHADE & shades.keys()}, **own or {})


def run_time(item):
    """How many seconds the motor of a cover has to run."""
    travel = item.get("travel", 30)
    return item.get("run", max(travel.values()) if isinstance(travel, dict) else travel)


def check_config(config):
    """Raise ConfigError when the definition file has a mistake."""
    check_keys("coach file", config, {"version"}, SETTINGS | SECTIONS.keys() | SINGLE.keys()
               | NUMBERED.keys() | {"entities"})
    if config["version"] != 1:
        raise ConfigError("version must be 1")
    for key in ("refresh", "timeout"):
        if key in config and (number(config[key]) is None or config[key] <= 0):
            raise ConfigError("{} must be a number above 0".format(key))
    for section, keys in SECTIONS.items():
        items = config.get(section, [])
        if not isinstance(items, list):
            raise ConfigError("{}: expected a list".format(section))
        for index, item in enumerate(items):
            check_keys("{}[{}]".format(section, index), item, *keys)
    for section, keys in SINGLE.items():
        if section in config:
            check_keys(section, config[section], *keys)

    for section, optional in NUMBERED.items():
        for key, item in config.get(section, {}).items():
            if not isinstance(key, int):
                raise ConfigError("{}: {!r} is not a number".format(section, key))
            check_keys("{}[{}]".format(section, key), item, {"name"}, ENTITY | optional)
    for section, key in (("shades", "instances"), ("panels", "groups")):
        items = config.get(section, {}).get(key)
        for number_, item in items.items() if isinstance(items, dict) else []:
            check_keys("{}[{}]".format(section, number_), item, set(), ENTITY | (SHADE if section == "shades" else set()))
    for key, item in config.get("locks", {}).items():
        if len({"lock_load", "unlock_load"} & item.keys()) == 1 or "lock_load" in item and "instances" in item:
            raise ConfigError("locks[{}]: needs lock_load and unlock_load, or instances".format(key))
    for index, group in enumerate(config.get("entities", [])):
        where = "entities[{}]".format(index)
        check_keys(where, group, {"list"}, {"repeat"})
        for item in group["list"]:
            check_keys(where, item, {"component", "id", "name"},
                       {"topic", "base", "field", "kind", "command"} | ENTITY)
            if item.get("kind", "") not in KINDS and "kind" in item:
                raise ConfigError("{}: unknown kind {}".format(where, item["kind"]))

    for index, rule in enumerate(config.get("status", [])):
        where = "status[{}] ({})".format(index, rule["topic"])
        if sum(key in rule for key in ("value", "fields", "pass")) != 1:
            raise ConfigError(where + ": needs one of value, fields or pass")
        for source in [rule["value"]] if "value" in rule else rule.get("fields", {}).values():
            if isinstance(source, dict):
                check_keys(where, source, {"field"}, VALUE_KEYS)

    shades = config.get("shades", {})
    instances = shades.get("instances") or []
    for where, item in [(c["topic"], c) for c in config.get("covers", [])] + [("shades", shades)] + [
            ("shades[{}]".format(shade), shade_settings(shades, shade)) for shade in instances]:
        travel = item.get("travel", {"open": 1, "close": 1})
        if isinstance(travel, dict):
            check_keys(where + ": travel", travel, {"open", "close"}, set())
        else:
            travel = {"open": travel, "close": travel}
        if any((number(seconds) or 0) <= 0 for seconds in travel.values()):
            raise ConfigError("{}: travel must be a number above 0".format(where))
        if "run" in item and (number(item["run"]) is None
                              or not max(map(number, travel.values())) <= item["run"] <= 240):
            raise ConfigError("{}: run must be at least travel, and at most 240".format(where))
        if item.get("position") and not (item.get("estimate") and "travel" in item):
            raise ConfigError("{}: position needs travel and estimate".format(where))

    for index, zone in enumerate(config.get("climate", [])):
        where = "climate[{}] ({})".format(index, zone["topic"])
        if "steps" in zone and "command" not in zone:
            raise ConfigError(where + ": steps needs command")
        moves = [zone[key] for key in ("step_up", "step_down") if key in zone]
        if moves and (len(moves) != 2 or "steps" not in zone):
            raise ConfigError(where + ": steps, step_up and step_down need each other")
        if not all(re.fullmatch("[0-9A-F]{5} [0-9A-F]{16}", str(move)) for move in moves):
            raise ConfigError(where + ": step_up and step_down must be a DGN and 8 bytes, in hex")
        steps = zone.get("steps", [1, 2])
        if not isinstance(steps, list) or len(steps) < 2 or None in map(number, steps) \
                or steps != sorted(set(steps)):
            raise ConfigError(where + ": steps must be a list of rising numbers")

        if "name" in zone and "discovery" in config and "command" not in zone:
            raise ConfigError(where + ": missing command")
    for cover in config.get("covers", []):
        if ("command" in cover) != ("payloads" in cover) or len(cover.get("payloads", "123")) != 3:
            raise ConfigError(cover["topic"] + ": command needs payloads for open, close and stop")

    if "diagnostics" in config:
        modules = config["diagnostics"]["modules"]
        if not isinstance(modules, dict):
            raise ConfigError("diagnostics: modules must be a mapping")
        for address, module in modules.items():
            where = "diagnostics[{}]".format(address)
            if not isinstance(address, str) or not re.fullmatch("[0-9A-F]{2}", address):
                raise ConfigError(where + ': the address must be two hex digits in quotes, such as "8B"')
            check_keys(where, module, set(), {"name", "device", "sensors", "ignore"})
            if module.get("sensors") and "name" not in module:
                raise ConfigError(where + ": sensors needs name")
            if not all(re.fullmatch(r"\d+-\d+-\d+-\d+", str(code)) for code in module.get("ignore", [])):
                raise ConfigError(where + ": ignore needs fault codes such as 73-3-8-5")
        if (number(config["diagnostics"].get("missing_after", 30)) or 0) < 10:
            raise ConfigError("diagnostics: missing_after must be at least 10 seconds")

    for key in ("prime_time", "start_time", "stop_time"):
        seconds = config.get("generator", {}).get(key, 5)
        if number(seconds) is None or not 1 <= seconds <= 60:
            raise ConfigError("generator: {} must be 1 to 60 seconds".format(key))

    for index, item in enumerate(config.get("auto_off", [])):
        where = "auto_off[{}]".format(index)
        for key, low, high in (("load", 1, 250), ("panel", 0, 250), ("input", 0, 250)):
            if key in item and not (isinstance(item[key], int) and low <= item[key] <= high):
                raise ConfigError("{}: {} must be {} to {}".format(where, key, low, high))
        for key, high in (("delay", 10), ("panel_level", 100)):
            if key in item and (number(item[key]) is None or not 0 <= item[key] <= high):
                raise ConfigError("{}: {} must be 0 to {}".format(where, key, high))
        if item["load"] not in config.get("lights", {}):
            raise ConfigError("{}: load {} is not in lights".format(where, item["load"]))

    used = {}
    for section, loads in load_users(config):
        for load in loads:
            if not isinstance(load, int):
                raise ConfigError("{}: load {!r} is not a number".format(section, load))
            if not 1 <= load <= 250:    # 0 and 255 are all loads
                raise ConfigError("{}: load {} must be 1 to 250".format(section, load))
            if load in used:
                raise ConfigError("load {} is used by {} and {}".format(load, used[load], section))
            used[load] = section
    switched = {}
    for section in ("lights", "switches", "fans"):
        for load in config.get(section, {}):
            if not 1 <= load <= 250:
                raise ConfigError("{}: load {} must be 1 to 250".format(section, load))
            if load in used or load in switched:
                raise ConfigError("load {} is used by {} and {}".format(
                    load, used.get(load) or switched.get(load), section))
            switched[load] = section
    needed_by = set(used.values()) | ({"auto_off"} if config.get("auto_off") else set())
    if needed_by and "loads" not in config:
        raise ConfigError("loads: missing, but needed by {}".format(sorted(needed_by)))


def load_users(config):
    for fan in config.get("speed_fans", []):
        yield fan["topic"], list(fan["speeds"])
    for cover in config.get("covers", []):
        yield cover["topic"], [cover["open"], cover["close"]]
    for zone in config.get("climate", []):
        if "heat_load" in zone:
            yield zone["topic"], [zone["heat_load"]]
    for key, item in config.get("locks", {}).items():
        if "lock_load" in item:
            yield "locks[{}]".format(key), [item["lock_load"], item["unlock_load"]]
    if "generator" in config:
        yield "generator", [config["generator"]["start"], config["generator"]["stop"]]


def load_config(path):
    from ruamel.yaml import YAML
    with open(path, encoding="utf-8") as handle:
        config = YAML(typ="safe").load(handle)
    check_config(config)
    return config


# --- When to publish -------------------------------------------------------

class Topic:
    def __init__(self):
        self.latest = self.sent = None
        self.sent_at = None         # None: not published yet
        self.seen = 0.0
        self.deadband = self.min_interval = 0
        self.stale = None
        self.event = False


class Publisher:
    """Publish changes at once and repeat unchanged states every `refresh` seconds.

    A state is not repeated once its source has been silent for `timeout`
    seconds, so that Home Assistant can notice the loss (expire_after).
    Event states, such as loads, are only sent by the coach when they change.
    These are repeated for as long as anything is heard from the RV-C side.
    """

    def __init__(self, send, refresh=30, timeout=60, send_once=None):
        self.send = send
        self.send_once = send_once or send      # for what happens at a moment: must not be retained
        self.refresh = refresh
        self.timeout = timeout
        self.topics = {}
        self.heard = -math.inf      # when the last RV-C message arrived

    def restore(self, topic, payload, now):
        """Take over an event state that was published before a restart."""
        if topic not in self.topics:
            state = self.topics[topic] = Topic()
            state.latest = state.sent = payload
            state.seen = state.sent_at = now
            state.event = True

    def offer(self, topic, payload, now, deadband=0, min_interval=0, stale=None, event=False,
              again=False):
        """again: publish it also when it did not change."""
        state = self.topics.setdefault(topic, Topic())
        state.latest, state.seen = payload, now
        state.deadband, state.min_interval, state.stale = deadband, min_interval, stale
        state.event = event
        if again:
            self._send(topic, state, now)
        else:
            self._change(topic, state, now)

    def _change(self, topic, state, now):
        if state.sent_at is None or (
                not similar(state.sent, state.latest, state.deadband)
                and now - state.sent_at >= state.min_interval):
            self._send(topic, state, now)

    def _send(self, topic, state, now):
        state.sent, state.sent_at = state.latest, now
        self.send(topic, encode(state.latest))

    def poll(self, now):
        for topic, state in self.topics.items():
            silent = now - (self.heard if state.event else state.seen) >= self.timeout
            if silent and state.stale is not None:
                state.latest = state.stale
            self._change(topic, state, now)
            if now - state.sent_at >= self.refresh and not silent:
                self._send(topic, state, now)

    def resend(self):
        """Publish everything again, after the broker connection was lost."""
        for state in self.topics.values():
            state.sent_at = None


# --- From RV-C messages to states ------------------------------------------

def read_value(source, message):
    """Get one value. Returns None when it is not available."""
    if not isinstance(source, dict):
        source = {"field": source}
    raw = message.get(source["field"])
    if "map" in source:
        table = {str(key): value for key, value in source["map"].items()}
        key = str(number(raw)) if isinstance(raw, float) else str(raw)
        default = source.get("default")
        if isinstance(default, str):
            default = PLACEHOLDER.sub(lambda m: str(message.get(m.group(1))), default)
        return table.get(key, default)
    value = number(raw)
    if value is None:
        if raw is None or raw == "n/a":
            return source.get("na")
        return raw
    if "wrap_below" in source and value < source["wrap_below"]:
        value += source["wrap_add"]
    if "divide_by" in source:
        divisor = number(message.get(source["divide_by"]))
        if not divisor:
            return source.get("na")
        value /= divisor
    value *= source.get("scale", 1)
    if "floor" in source:
        value = math.floor(value / source["floor"] + 1e-9) * source["floor"]
    # Hides binary fractions such as 0.30000000000000004
    return number(round(value, source.get("round", 6)))


class Cover:
    """The movement of a motor.

    RV-C does not tell where these covers are, so a cover that does not move is
    "stopped". The user can see it, and can always move it either way.

    With `estimate`, it ends as "open" or "closed", judged by how long it ran.
    `out` is how far the cover can be from closed, from 0 to 1. It is only
    closed when it has run back all of that, so that one that was stopped
    halfway is not shown as closed. Without a travel time, every movement
    counts as complete.
    Nothing is known, and so nothing is published, until it first moves. After
    a restart, one that was "stopped" stays that until it moves. Then it is
    taken to be fully open, and the first complete movement sets it right.
    """

    RESTORE_TIME = 5        # seconds; the state and the position arrive separately

    def __init__(self, item):
        travel = item.get("travel")
        if travel is not None and not isinstance(travel, dict):
            travel = {"open": travel, "close": travel}
        self.travel = travel and {"opening": travel["open"], "closing": travel["close"]}
        self.estimate = item.get("estimate", False)
        self.shows_position = item.get("position", False)
        self.out = 1
        self.state = None
        self.since = None           # when the current movement started
        self.shown = None           # what was published last
        self.restored = None        # the state before a restart, and when it was read
        self.restored_out = None
        self.partly = None          # the direction, when it is meant to stop on the way

    def restore(self, state, now):
        self.restored = (state, now)
        if not self.estimate or state == "stopped":
            self.state = "stopped"
            return
        self.state = "closed" if state == "closed" else "open"
        self.out = 0 if state == "closed" else 1
        self.restore_position()

    def restore_position(self, percent=None):
        if percent is not None:
            self.restored_out = percent / 100
        # The position is out of date when it was still moving
        if self.restored and self.restored[0] == "open" and self.restored_out:
            self.out = min(self.restored_out, 1)

    def where(self, now):
        """How far it is out now."""
        if self.since is None or not self.travel:
            return self.out
        moved = (now - self.since) / self.travel[self.state]
        return min(self.out + moved, 1) if self.state == "opening" else max(self.out - moved, 0)

    def position(self, now):
        """In percent, or None when it is not known or not wanted."""
        if not self.shows_position or self.state in (None, "stopped"):
            return None
        return round(100 * self.where(now))

    def move(self, direction, now):
        if self.state != direction or self.since is None:
            self.stop(now)
            self.state, self.since, self.restored = direction, now, None
        return self.state

    def stop(self, now):
        if not self.estimate:
            self.state, self.since = "stopped", None
        if self.since is None:
            return self.state
        opening = self.state == "opening"
        # The status messages are not exactly on time
        margin = max(1 / self.travel[self.state], 0.05) if self.travel else 1
        self.out = self.where(now)
        partly, self.partly = self.partly == self.state, None
        if partly:
            pass            # 10 % is not closed, however short the last bit takes
        elif opening and self.out >= 1 - margin:
            self.out = 1
        elif not opening and self.out <= margin:
            self.out = 0
        self.since = None
        self.state = "open" if opening or self.out else "closed"
        return self.state


class Shade(Cover):
    # Not every shade controller reports the motor, so a command also starts
    # a movement. It ends with the motor, a stop command or the duration.
    COMMANDS = {129: "opening", 133: "opening", 65: "closing", 69: "closing"}
    STOP = 4

    def __init__(self, item):
        super().__init__(item)
        self.running = False
        self.until = None
        self.reverse = item.get("reverse", False)

    def go(self, direction, now):
        """The direction as the controller calls it."""
        if self.reverse:
            direction = "closing" if direction == "opening" else "opening"
        self.move(direction, now)


class Diagnostics:
    """Faults that the modules report, modules that went silent, and overcurrents.

    Every RV-C module sends its health (DM_RV, or DM_1 on Spyder systems) at
    least every 5 seconds, with one message for each fault. A fault is over
    when it is not repeated.
    A fault code is type-instance-point-failure: the default source address of
    the kind of device, the instance (0: the whole device), the service point
    number and the failure mode, as in chapter 3.2.5 of the RV-C specification.
    """

    FAULT_TIME = 15         # seconds
    BUS_SILENT = 10
    OVERCURRENT = 6         # a failure mode
    FAILURES = {
        0: "above normal range", 1: "below normal range", 2: "erratic or invalid value",
        3: "short circuit to high voltage", 4: "short circuit to low voltage", 5: "open circuit or low current",
        6: "grounded circuit or overcurrent", 7: "mechanical device not responding", 8: "wrong frequency or pulse width",
        9: "not updating", 10: "fluctuating value", 11: "failure not identifiable", 12: "bad module",
        13: "calibration required", 15: "above normal", 16: "far above normal", 17: "below normal",
        18: "far below normal", 19: "invalid network data", 20: "network device not responding",
        21: "other network device not responding", 22: "reverse polarity"}
    # These have fields that end in "overcurrent status"
    SOURCES = ("WINDOW_SHADE_CONTROL_STATUS", "CIRCULATION_PUMP_STATUS", "WATERHEATER_STATUS_2")

    def __init__(self, config, on, publish):
        self.config = config
        self.modules = config["diagnostics"]["modules"]
        self.missing_after = config["diagnostics"].get("missing_after", 30)
        self.publish = publish
        self.since = None           # since when the bus is alive without a break
        self.seen = {}              # address: time
        self.faults = {}            # (address, code): (text, failure mode, time)
        self.overcurrents = {}      # where: text
        self.sent = {}
        for dgn in ("DM_1", "DM_RV"):
            on(dgn, self.health)
        for dgn in self.SOURCES + ((config["loads"]["dgn"],) if "loads" in config else ()):
            on(dgn, self.overcurrent)

    def name(self, address):
        return self.modules.get(address, {}).get("name", "Module " + address)

    def health(self, message, now):
        address = message.get("srcAD")
        if address is None:
            return
        self.seen[address] = now
        if "01" not in (message.get("yellow lamp status"), message.get("red lamp status")):
            return
        point = [number(message.get(key)) for key in ("dsa", "spn-msb", "spn-isb", "spn-lsb", "fmi")]
        if None in point:
            return
        kind, high, middle, low, failure = (int(value) for value in point)
        # Points from 100 hex are about one instance, which is in the middle byte
        instance, spn = (middle, high << 3 | low) if high else (0, middle << 3 | low)
        code = "{}-{}-{}-{}".format(kind, instance, spn, failure)
        if code in map(str, self.modules.get(address, {}).get("ignore", [])):
            return
        text = "{}: {} ({})".format(self.name(address), self.FAILURES.get(failure, "fault"), code)
        self.faults[address, code] = (text, failure, now)

    def overcurrent(self, message, now):
        instance = message.get("instance")
        for field, value in message.items():
            if field.endswith("overcurrent status"):
                where = message.get("name"), instance, field
                self.overcurrents.pop(where, None)
                if number(value) == 1:
                    self.overcurrents[where] = self.part(message.get("name"), instance, field)

    def part(self, dgn, instance, field):
        if dgn == "WINDOW_SHADE_CONTROL_STATUS":
            items = self.config.get("shades", {}).get("instances")
            item = items.get(instance, {}) if isinstance(items, dict) else {}
            text = item.get("name", "Shade {}".format(instance))
        elif dgn in self.SOURCES:
            return "{} {}".format("Pump" if dgn.startswith("CIRC") else "Water heater " + field.split(" over")[0], instance)
        else:
            item = next((self.config[key][instance] for key in ("lights", "switches", "fans")
                         if instance in self.config.get(key, {})), None) or next(
                (c for c in self.config.get("covers", []) if instance in (c["open"], c["close"])), {})
            text = item.get("name", "Load {}".format(instance))
        return "{} {}".format(item["device"], text) if "device" in item else text

    def poll(self, now, heard):
        if now - heard >= self.BUS_SILENT:
            self.since = None       # nothing is known about the modules
            return
        if self.since is None:
            self.since = now
        if not self.seen:
            return                  # an rvc2mqtt.py that does not tell who sent a message
        self.faults = {key: fault for key, fault in self.faults.items() if now - fault[2] < self.FAULT_TIME}
        # A module is quiet for long, or it did not have the time to be heard yet
        quiet = [address for address in self.modules
                 if now - max(self.seen.get(address, -math.inf), self.since) >= self.missing_after]
        settled = now - self.since >= self.missing_after

        faults = [fault[0] for _, fault in sorted(self.faults.items())]
        missing = [self.name(address) for address in quiet]
        currents = sorted(set(self.overcurrents.values())) + [
            fault[0] for _, fault in sorted(self.faults.items()) if fault[1] == self.OVERCURRENT]
        for topic, items in (("FAULTS", faults), ("MISSING", missing), ("OVERCURRENT", currents)):
            if items or settled:
                self.show("DIAGNOSTICS/" + topic, {
                    "state": "ON" if items else "OFF", "count": len(items), "list": self.short(items)}, now)
        problems = faults + [name + ": missing" for name in missing] + [
            text + ": overcurrent" for text in sorted(set(self.overcurrents.values()))]
        if problems or settled:
            self.show("DIAGNOSTICS/PROBLEMS", {"text": self.short(problems) or "OK", "count": len(problems)}, now)
        for address, module in self.modules.items():
            if module.get("sensors") and (address in quiet or address in self.seen):
                own = [fault[0] for (source, _), fault in sorted(self.faults.items()) if source == address]
                self.show("MODULE/" + address, {
                    "fault": "ON" if own else "OFF", "connected": "OFF" if address in quiet else "ON",
                    "list": self.short(own)}, now)

    @staticmethod
    def short(items):
        text = "; ".join(items)
        return text if len(text) <= 250 else text[:247] + "..."     # Home Assistant allows 255

    def show(self, topic, payload, now):
        if self.sent.get(topic) != payload:
            self.sent[topic] = payload
            self.publish(topic, payload, now, event=True)


class SteppedTarget:
    """The temperature the user wants from a floor that only has fixed steps.

    A controller reaches the values between two steps by switching the coach
    between them. So the setpoint of the coach moves while the target does not,
    and must not be shown. A setpoint that does not fit the target means that
    the user changed it on a keypad, and becomes the new target.
    While another program is the controller, a keypad change to the other step
    next to the target cannot be told apart from that program.
    """

    SETTLE = 20     # seconds the coach may take to follow a new target
    ABOVE = 1.7     # heat to this much above the target, as the coach does (1 C)
    REPLY = 30      # seconds the coach may take to follow a step
    TRIES = 3       # after this many without effect, try only every PAUSE seconds
    PAUSE = 600
    STALE = 120     # seconds after which a measured temperature is not used

    def __init__(self, steps):
        self.steps = steps
        self.value = None
        self.changed_at = -math.inf
        self.controlled = False     # True: this program is the controller
        self.coach = None           # the step that the coach reported last
        self.goal = None            # the step that was asked for, until the coach is there
        self.sent_at = -math.inf
        self.tries = 0

    def set(self, value, now):
        value = number(value)
        if value is None or not self.steps[0] <= value <= self.steps[-1]:
            return False
        self.value, self.changed_at = math.floor(value), now
        self.tries = 0
        return True

    def follow(self, setpoint, now):
        """Update from the setpoint that the coach reports."""
        before, self.coach = self.coach, setpoint
        if self.goal is not None and now - self.sent_at < self.REPLY and before is not None:
            ours = min(before, self.goal) <= setpoint <= max(before, self.goal)
        else:
            ours = False
        if setpoint == self.goal or (setpoint != before and not ours):
            self.goal, self.tries = None, 0
        if self.value is None:
            self.value = setpoint
        elif self.controlled:
            if setpoint != before and not ours and (before is not None or setpoint not in self.fitting()):
                self.value = setpoint
        elif now - self.changed_at >= self.SETTLE and setpoint not in self.fitting():
            self.value = setpoint
        return self.value

    def steer(self, measured, measured_at, now):
        """How many steps the coach has to go up (or down, when negative) now."""
        wait = self.REPLY if self.tries < self.TRIES else self.PAUSE
        if self.value is None or self.coach not in self.steps or (
                self.goal is not None and now - self.sent_at < wait):
            return 0
        low, high = self.fitting()
        if low == high:
            goal = low
        elif measured is None:
            return 0
        elif now - measured_at > self.STALE or measured > self.value + self.ABOVE:
            goal = low
        elif measured < self.value:
            goal = high
        else:
            goal = self.coach if self.coach in (low, high) else low
        count = self.steps.index(goal) - self.steps.index(self.coach)
        if count:
            self.goal, self.sent_at = goal, now
            self.tries += 1
        return count

    def fitting(self):
        return (max((s for s in self.steps if s <= self.value), default=None),
                min((s for s in self.steps if s >= self.value), default=None))


class Engine:
    def __init__(self, config, publisher):
        self.config = config
        self.publisher = publisher
        self.base = config.get("base", "CP")
        self.timeout = config.get("timeout", 60)
        self.handlers = {}
        self.levels = {}
        self.shades = {}
        self.sources = {}
        self.targets = {}           # climate topic: SteppedTarget
        self.step = None            # called with (zone, count) to change the step of a floor
        self.commands = {}          # command topic: handler
        self.restoring = False      # True while earlier states may still arrive

        for rule in config.get("status", []):
            self.on(rule["dgn"], self.status_handler(rule))
        self.load_handlers = {}
        for fan in config.get("speed_fans", []):
            for load in fan["speeds"]:
                self.load_handlers[load] = (self.speed_fan, fan)
        self.covers = [(item, Cover(item)) for item in config.get("covers", [])]
        for item, cover in self.covers:
            for load in (item["open"], item["close"]):
                self.load_handlers[load] = (self.cover, (item, cover))
        for key, item in config.get("locks", {}).items():
            for load in (item.get("lock_load"), item.get("unlock_load")):
                if load is not None:
                    self.load_handlers[load] = (self.lock_loads, (key, item))
        for zone in config.get("climate", []):
            self.add_zone(zone)
        if "loads" in config:
            self.on(config["loads"]["dgn"], self.load)
        if "shades" in config:
            self.on("WINDOW_SHADE_CONTROL_STATUS", self.shade_status)
            self.on("WINDOW_SHADE_CONTROL_COMMAND", self.shade_command)
        if "panels" in config:
            self.on("GENERIC_INDICATOR_COMMAND", self.panel)
        if "buttons" in config:
            self.on("DIGITAL_INPUT_EVENT", self.button)
        if "transfer_switch" in config:
            self.on(config["transfer_switch"]["dgn"], self.transfer_switch)
        self.diagnostics = Diagnostics(config, self.on, self.publish) if "diagnostics" in config else None

    def on(self, dgn, handler):
        self.handlers.setdefault(dgn, []).append(handler)

    def restore(self, topic, payload, now):
        """Learn from a state that was retained on the Home Assistant broker."""
        base, _, name = topic.partition("/")
        if base != self.base:
            return
        for fan in self.config.get("speed_fans", []):
            if name == fan["topic"] and number(payload) is not None:
                for load, speed in fan["speeds"].items():
                    self.levels.setdefault(load, 100 if speed == number(payload) else 0)
                self.publisher.restore(topic, number(payload), now)
                return
        placed = name.endswith(self.POSITION)
        cover = self.find_cover(name[:-len(self.POSITION)] if placed else name)
        if cover is not None:
            if placed and number(payload) is not None:
                cover.restore_position(number(payload))
            elif not placed and cover.state is None and payload in (
                    "open", "closed", "opening", "closing", "stopped"):
                cover.restore(payload, now)
                self.publisher.restore(topic, cover.state, now)
            return
        for zone in self.config.get("climate", []):
            if name == zone["topic"]:
                try:
                    state = json.loads(payload)
                    action, setpoint = state.get("action"), state.get("setpoint")
                except (ValueError, AttributeError):
                    return
                if "heat_load" in zone and action == "heating":
                    self.levels.setdefault(zone["heat_load"], 100)
                target = self.targets.get(name)
                if target is not None and target.changed_at == -math.inf:
                    target.set(setpoint, now)
                return
        pattern = self.config.get("loads", {}).get("topic")
        if pattern:
            head, _, tail = pattern.partition("{instance}")
            load = name[len(head):len(name) - len(tail)]
            if name == head + load + tail and load.isdigit():
                if number(payload) is not None and self.plain_load(int(load)):
                    self.publisher.restore(topic, number(payload), now)
                return
        for rule in self.config.get("status", []):
            if rule.get("event") and "value" in rule and re.fullmatch(
                    ".+".join(map(re.escape, PLACEHOLDER.split(rule["topic"])[::2])), name):
                self.publisher.restore(topic, payload if number(payload) is None else number(payload), now)
                return

    def find_cover(self, topic):
        for item, cover in self.covers:
            if topic == item["topic"]:
                return cover
        head, _, tail = self.config.get("shades", {}).get("topic", "").partition("{instance}")
        shade = topic[len(head):len(topic) - len(tail)]
        if head and topic == head + shade + tail and shade.isdigit():
            return self.shade({"instance": int(shade)})[1]
        return None

    def command(self, topic, payload, now):
        """Take note of a command. It is carried out elsewhere."""
        if topic in self.commands:
            self.commands[topic](payload, now)

    def feed(self, dgn, message, now):
        self.publisher.heard = now
        for handler in self.handlers.get(dgn, []):
            handler(message, now)

    def poll(self, now):
        for instance, shade in self.shades.items():
            if shade.until is not None and now >= shade.until:
                shade.until = None
                shade.stop(now)
                self.publish_shade(instance, shade, now)
        for item, cover in self.covers:
            self.follow(item["topic"], cover, now)
        for instance, shade in self.shades.items():
            self.follow(self.config["shades"]["topic"].format(instance=instance), shade, now)
        if any(now - seen >= self.timeout for seen, _ in self.sources.values()):
            self.publish_source(now)
        if self.diagnostics is not None:
            self.diagnostics.poll(now, self.publisher.heard)
        self.publisher.poll(now)

    def publish(self, topic, payload, now, base=None, **limits):
        if payload is not None:
            self.publisher.offer("{}/{}".format(base or self.base, topic), payload, now, **limits)

    # Plain values

    def status_handler(self, rule):
        limits = {key: rule[key] for key in ("deadband", "min_interval", "stale", "event") if key in rule}
        instances = rule.get("instances")
        named = isinstance(instances, dict)

        def handle(message, now):
            instance = message.get("instance")
            if instances is not None and instance not in instances:
                return
            if any(message.get(k) != v for k, v in rule.get("when", {}).items()):
                return
            if "data_prefix" in rule and not str(message.get("data", "")).startswith(
                    tuple(rule["data_prefix"])):
                return

            targets = instances[instance] if named else instance
            for target in targets if isinstance(targets, list) else [targets]:
                words = dict(message, target=target)
                for field, table in rule.get("names", {}).items():
                    words[field] = table.get(message.get(field))
                if any(words.get(word) is None for word in PLACEHOLDER.findall(rule["topic"])):
                    continue
                topic = PLACEHOLDER.sub(lambda m: str(words[m.group(1)]), rule["topic"])
                self.publish(topic, self.payload(rule, words), now, rule.get("base"), **limits)
        return handle

    @staticmethod
    def payload(rule, message):
        if "value" in rule:
            return read_value(rule["value"], message)
        if "fields" in rule:
            return {name: read_value(source, message) for name, source in rule["fields"].items()}
        payload = {k: v for k, v in message.items() if k not in NOT_PASSED}
        for field in rule.get("na_zero", []):
            if field in payload and number(payload[field]) is None:
                payload[field] = 0
        return payload

    # Loads, and the devices that are made of loads

    def load(self, message, now):
        instance = message.get("instance")
        level = number(message.get("operating status (brightness)"))
        if level is None:
            return
        self.levels[instance] = level
        if instance in self.load_handlers:
            handler, item = self.load_handlers[instance]
            handler(item, now)
        elif self.plain_load(instance):
            self.publish(self.config["loads"]["topic"].format(instance=instance), level, now, event=True)

    def plain_load(self, load):
        loads = self.config["loads"]
        return "topic" in loads and load not in self.load_handlers and load not in loads.get("ignore", [])

    def speed_fan(self, fan, now):
        running = [speed for load, speed in fan["speeds"].items() if self.levels.get(load)]
        # While one speed is on, an unknown load does not matter
        if running or all(load in self.levels for load in fan["speeds"]):
            self.publish(fan["topic"], max(running, default=0), now, event=True)

    def lock_loads(self, key_and_item, now):
        """These are only on for a moment. The last one tells the state."""
        key, item = key_and_item
        locking, unlocking = (bool(self.levels.get(item[name])) for name in ("lock_load", "unlock_load"))
        if locking != unlocking:
            self.publish("LOCK/{}".format(key), "LOCKED" if locking else "UNLOCKED", now, event=True)

    def cover(self, item_and_cover, now):
        item, cover = item_and_cover
        if self.levels.get(item["open"]):
            cover.move("opening", now)
        elif self.levels.get(item["close"]):
            cover.move("closing", now)
        else:
            cover.stop(now)
        self.publish_cover(item["topic"], cover, now)

    POSITION = "/POSITION"

    def publish_cover(self, topic, cover, now):
        """Publish the state, and the position at the start, at every 10 % and at the end.

        A cover that is `optimistic` jumps to the end in Home Assistant when a
        button is pressed. So these are sent then even if they did not change.
        """
        position = cover.position(now)
        show = cover.state, position if cover.since is None or position is None else position // 10
        again = position is not None and show != cover.shown
        if position is not None and cover.since is not None and not again:
            return
        cover.shown = show
        self.publish(topic, cover.state, now, event=True, again=again)
        self.publish(topic + self.POSITION, position, now, event=True, again=again)

    def show_cover(self, topic, now):
        """Publish it again, because Home Assistant shows what it asked for."""
        cover = self.find_cover(topic)
        cover.shown = None
        self.publish_cover(topic, cover, now)

    def follow(self, topic, cover, now):
        if cover.shows_position and (cover.since is not None or (
                cover.restored and now - cover.restored[1] >= cover.RESTORE_TIME)):
            cover.restored = None
            self.publish_cover(topic, cover, now)

    # Shades with their own controller

    def shade(self, message):
        instance = message.get("instance")
        allowed = self.config["shades"].get("instances")
        if instance is None or (allowed is not None and instance not in allowed):
            return None, None
        return instance, self.shades.setdefault(
            instance, Shade(shade_settings(self.config["shades"], instance)))

    def publish_shade(self, instance, shade, now):
        self.publish_cover(self.config["shades"]["topic"].format(instance=instance), shade, now)

    def shade_command(self, message, now):
        instance, shade = self.shade(message)
        command = number(message.get("command"))
        if shade is None:
            return
        if command in Shade.COMMANDS:
            duration = number(message.get("duration"))
            shade.until = now + (duration if duration and duration < 251 else 30)
            shade.go(Shade.COMMANDS[command], now)
            self.publish_shade(instance, shade, now)
        elif command == Shade.STOP:
            shade.until = None
            shade.stop(now)
            self.publish_shade(instance, shade, now)

    def shade_status(self, message, now):
        instance, shade = self.shade(message)
        if shade is None:
            return
        active = [message.get(k + " status definition") == "active"
                  for k in ("motor", "forward", "reverse")]
        if active[0] and (active[1] or active[2]):
            shade.running = True
            shade.go("opening" if active[1] else "closing", now)
            self.publish_shade(instance, shade, now)
            return
        if shade.running:
            shade.running, shade.until = False, None
        if shade.until is None:
            shade.stop(now)
            self.publish_shade(instance, shade, now)

    # Buttons

    def button(self, message, now):
        """A press is no state: it is sent once, and never again."""
        if message.get("instance") in self.config["buttons"]:
            self.publisher.send_once("{}/BUTTON/{}".format(self.base, message["instance"]), self.PRESS)

    PRESS = '{"event_type":"press"}'

    # Switch panels

    def panel(self, message, now):
        config = self.config["panels"]
        brightness = number(message.get("brightness"))
        try:
            group = int(str(message.get("group")), 2)
        except ValueError:
            return
        if brightness is None or group not in config["groups"]:
            return
        for target in config["groups"] if group == config.get("all") else [group]:
            self.publish(config["topic"].format(group=target), brightness, now, event=True)

    # Climate: one state from up to four kinds of messages

    def add_zone(self, zone):
        state = {}
        limits = {key: zone[key] for key in LIMITS if key in zone}
        target, measured_at = None, -math.inf
        if "steps" in zone:
            target = self.targets[zone["topic"]] = SteppedTarget(zone["steps"])

        def publish(now):
            # Without the earlier target, the step of the coach would be shown
            if "mode" not in state or (target is not None and self.restoring):
                return
            if "heat_load" in zone:
                level = self.levels.get(zone["heat_load"])
                state["action"] = ("heating" if level else
                                   "off" if state["mode"] == "off" else "idle")
            self.publish(zone["topic"], dict(state), now, **limits)

        def thermostat(message, now):
            if message.get("instance") != zone["thermostat"]:
                return
            speeds = {0: "off", 50: "low", 100: "high"}
            mode = message.get("operating mode definition")
            speed = speeds.get(number(message.get("fan speed")))
            fan = message.get("fan mode definition")
            wanted = "setpoint temp heat F" if mode == "heat" or "heat_load" in zone \
                else "setpoint temp cool F"
            setpoint = number(message.get(wanted))
            state.update(mode=mode, fanmode=speed if fan == "on" else fan, fanspeed_set=speed)
            if setpoint is not None:
                setpoint = math.floor(setpoint)
                state["setpoint"] = setpoint if target is None else target.follow(setpoint, now)
            state.setdefault("action", "off" if mode == "off" else "idle")
            publish(now)
            if self.step and "step_up" in zone and setpoint is not None and mode == "heat" and not self.restoring:
                count = target.steer(state.get("measured"), measured_at, now)
                if count:
                    self.step(zone, count)
                    if target.tries == target.TRIES:
                        log("{} does not follow: still at {}".format(zone["topic"], setpoint))

        def air_conditioner(message, now):
            if message.get("instance") != zone["air_conditioner"]:
                return
            state["fanspeed"] = {0: "off", 50: "low", 100: "high"}.get(number(message.get("fan speed")))
            state["action"] = {0: "idle", 1: "cooling", 2: "heating", 129: "fan"}.get(
                number(message.get("operating mode")), "idle")
            publish(now)

        def ambient(message, now):
            nonlocal measured_at
            measured = number(message.get("ambient temp F"))
            if message.get("instance") == zone["ambient"] and measured is not None:
                state["measured"], measured_at = measured, now
                publish(now)

        def set_target(payload, now):
            if target.set(payload, now):
                state["setpoint"] = target.value
                publish(now)

        self.on("THERMOSTAT_STATUS_1", thermostat)
        if target is not None:
            self.commands["{}/{}".format(self.config.get("command_base", "CPCOMMAND"),
                                         zone["command"].format(what="SET"))] = set_target
        if "air_conditioner" in zone:
            self.on("AIR_CONDITIONER_STATUS", air_conditioner)
        if "ambient" in zone:
            self.on("THERMOSTAT_AMBIENT_STATUS", ambient)
        if "heat_load" in zone:
            self.load_handlers[zone["heat_load"]] = (lambda _, now: publish(now), zone)

    # Which input of the transfer switch carries the current

    def transfer_switch(self, message, now):
        name = self.config["transfer_switch"]["sources"].get(message.get("source"))
        if name is None or message.get("input output type definition") != "input":
            return
        current = number(message.get("rms current")) or 0
        self.sources[(name, message.get("leg"))] = (now, current)
        self.publish_source(now)

    def publish_source(self, now):
        active = {name for (name, _), (seen, current) in self.sources.items()
                  if current > 0 and now - seen < self.timeout}
        source = next((name for name in self.config["transfer_switch"]["sources"].values()
                       if name in active), "None")
        self.publish(self.config["transfer_switch"]["topic"], source, now)


# --- Commands --------------------------------------------------------------

def transmit_topic(prefix, dgn):
    """Where rvc2mqtt.py takes a message: priority 6, and any source address."""
    return "{}/transmit/{:08X}".format(prefix, 6 << 26 | int(dgn, 16) << 8 | 0xFE)


class Generator:
    """Start and stop a generator with the loads that act as its two buttons.

    Holding the stop button while the generator is stopped primes it. A button
    is always pressed with a time limit, so that the coach releases it when this
    program, a broker or the network fails.
    """

    ENGINE_ON = ("running", "engine run only", "test mode", "voltage adjust mode", "fault bypass mode")
    FRESH = 5       # seconds that a state may be old
    MARGIN = 2      # seconds that the time limit is longer than the planned time
    PAUSE = 1       # seconds between the two buttons

    def __init__(self, config, press, release):
        """press(load, seconds) and release(load) operate a button."""
        self.press, self.release = press, release
        self.start_load, self.stop_load = config["start"], config["stop"]
        self.prime_time = config.get("prime_time", 5)
        self.start_time = config.get("start_time", 30)
        self.stop_time = config.get("stop_time", 30)
        self.state, self.seen = None, -math.inf
        self.phase = None       # None, prime, pause, start or stop
        self.until = None
        self.had_fault = False

    def status(self, message, now):
        """From GENERATOR_STATUS_1."""
        self.state, self.seen = message.get("status definition"), now
        self.poll(now)

    def fresh(self, now):
        return now - self.seen <= self.FRESH

    def command(self, payload, now):
        if payload == "start":
            return self.start(now)
        if payload == "stop":
            return self.stop(now)
        return False

    def start(self, now):
        if self.phase is not None:
            log("Generator: busy, start ignored")
            return False
        if not self.fresh(now):
            log("Generator: not started, its state is not known")
            return False
        if self.state in self.ENGINE_ON:
            log("Generator: already running")
            self.release_all()
            return True
        if self.state not in ("stopped", "fault"):
            log("Generator: not started, it is in state {}".format(self.state))
            return False
        self.had_fault = self.state == "fault"
        log("Generator: priming")
        self.enter("prime", self.prime_time, now)
        self.press(self.stop_load, self.prime_time + self.MARGIN)
        return True

    def stop(self, now):
        """Always possible, also during a start and when the state is not known."""
        if self.phase == "stop":
            return True
        self.release(self.start_load)
        if self.phase is None and self.fresh(now) and self.state == "stopped":
            log("Generator: already stopped")
            self.release(self.stop_load)
            return True
        log("Generator: stopping")
        self.enter("stop", self.stop_time, now)
        self.press(self.stop_load, self.stop_time + self.MARGIN)
        return True

    def enter(self, phase, seconds, now):
        self.phase, self.until = phase, now + seconds

    def release_all(self):
        self.release(self.start_load)
        self.release(self.stop_load)

    def finish(self, text):
        self.release_all()
        self.phase = None
        log("Generator: " + text)

    def poll(self, now):
        if self.phase is None:
            return
        if self.phase == "stop":
            # Without a state the button is held for the whole time
            if self.fresh(now) and self.state == "stopped" and now >= self.until - self.stop_time + 1:
                self.finish("stopped")
            elif now >= self.until:
                self.finish("did not report that it stopped")
            return
        if not self.fresh(now):
            self.finish("start aborted, its state is not known any more")
        elif self.state in self.ENGINE_ON:
            self.finish("started")
        elif self.state == "fault" and not self.had_fault:
            self.finish("start aborted, it reports a fault")
        elif now >= self.until:
            if self.phase == "prime":
                self.release(self.stop_load)
                self.enter("pause", self.PAUSE, now)
            elif self.phase == "pause":
                log("Generator: starting")
                self.enter("start", self.start_time, now)
                self.press(self.start_load, self.start_time + self.MARGIN)
            else:
                self.finish("did not start")

    def close(self):
        """Do not leave a button pressed when the program stops."""
        if self.phase is not None:
            self.finish("interrupted")


class Commander:
    """Translate the commands of Home Assistant to RV-C messages.

    Only devices in the coach file can be controlled. handle() returns False
    when a command is not known or not valid.
    """

    # DC_DIMMER_COMMAND_2 commands
    SET_LEVEL, ON_DURATION, ON, OFF, STOP, TOGGLE, MEMORY_OFF, RAMP = 0, 1, 2, 3, 4, 5, 6, 21
    FOREVER = 255
    TYPES = ("loads", "covers", "fans", "locks", "shades", "panels", "climate", "floors", "auto_off",
             "generator")
    LOCK_GAP = 2        # seconds between locks, as they draw a lot of current

    def __init__(self, config, send):
        """send(type, dgn, data) is called for each message."""
        self.config = config
        self.send = send
        self.base = config.get("command_base", "CPCOMMAND") + "/"
        self.waiting = []       # (time, type, key, dgn, data)
        self.find_cover = lambda topic: None            # these two come from the Engine
        self.show_cover = lambda topic, now: None
        self.moves = {}         # topic of a cover: (time, direction or None, what to do then)
        # For auto_off, by load
        self.steady = {}        # level, apart from what the coach does by itself
        self.timed = {}         # when the coach switched it on for a limited time
        self.settle = {}        # when to put it right
        self.inputs = {}        # instance: position
        self.loads = {}
        for section in ("lights", "switches", "fans"):
            self.loads.update(config.get(section, {}))
        self.generator = None
        if "generator" in config:
            self.generator = Generator(
                config["generator"],
                lambda load, seconds: self.dimmer("generator", load, self.ON_DURATION, 100, math.ceil(seconds)),
                lambda load: self.dimmer("generator", load, self.STOP))

    def handle(self, topic, payload, now):
        if not topic.startswith(self.base):
            return False
        name, _, rest = topic[len(self.base):].partition("/")
        fans = {fan["topic"]: fan for fan in self.config.get("speed_fans", [])}
        if topic[len(self.base):] in fans:
            return self.speed_fan(fans[topic[len(self.base):]], payload)
        if self.generator is not None and topic == self.base + self.config["generator"]["command"]:
            return self.generator.command(payload, now)
        action = {"DC_DIMMER_COMMAND_2": self.load, "DC_DIMMER_PAIR": self.pair, "LIFT": self.lift,
                  "LOCK": self.lock, "WINDOW_SHADE": self.shade, "PANEL": self.panel,
                  "CLIMATE": self.climate, "FLOOR": self.floor, "POSITION": self.position}.get(name)
        return bool(action and action(rest, payload, now))

    def poll(self, now):
        due = [item for item in self.waiting if item[0] <= now]
        self.waiting = [item for item in self.waiting if item[0] > now]
        for _, kind, _, dgn, data in due:
            self.send(kind, dgn, data)
        for topic, (when, _, action) in list(self.moves.items()):
            if when <= now:
                del self.moves[topic]
                action(now)
        for item in self.config.get("auto_off", []):
            if self.settle.get(item["load"], math.inf) <= now:
                self.put_right(item, now)
        if self.generator is not None:
            self.generator.poll(now)

    def due(self):
        """When the next message must be sent."""
        return min([item[0] for item in self.waiting] + [move[0] for move in self.moves.values()]
                   + list(self.settle.values()), default=math.inf)

    # auto_off. When a door opens, the coach switches on a light for a limited
    # time, and a panel at full brightness. It repeats this for half a second,
    # so an answer before that makes the light flicker.

    AGAIN = 2       # seconds a limited time may be seen before the door input

    def auto_off_items(self, key, value):
        return [item for item in self.config.get("auto_off", []) if key in item and item[key] == value]

    def door_input(self, message, now):
        instance, position = message.get("instance"), number(message.get("position"))
        if position in (0, 1):
            before, self.inputs[instance] = self.inputs.get(instance), position
            if before == 0 and position == 1:
                for item in self.auto_off_items("input", instance):
                    self.door_opened(item, now)

    def door_opened(self, item, now):
        self.settle.setdefault(item["load"], now + item.get("delay", 0.6))

    def light_command(self, message, now):
        """A command on the bus, from the coach or anyone else."""
        self.light_changed(message, message.get("command"), None, now)

    def light_status(self, message, now):
        level = number(message.get("operating status (brightness)"))
        if level is not None and 0 <= level <= 100:
            self.light_changed(message, message.get("last command"), round(level), now)

    def light_changed(self, message, command, level, now):
        duration = number(message.get("delay/duration"))
        limited = number(command) == self.ON_DURATION and duration and duration < self.FOREVER
        for item in self.auto_off_items("load", message.get("instance")):
            if limited:
                self.timed[item["load"]] = now
                if "input" not in item:
                    self.door_opened(item, now)
            elif level is not None:     # someone switched it, which counts
                self.steady[item["load"]] = level
                self.timed.pop(item["load"], None)

    def panel_command(self, message, now):
        """Dim the panel each time the coach lights it."""
        brightness = number(message.get("brightness"))
        try:
            panel = int(str(message.get("group")), 2)
        except ValueError:
            return
        for item in self.auto_off_items("panel", panel):
            if item["load"] in self.settle and brightness is not None \
                    and brightness > round(item.get("panel_level", 1)):
                self.dim_panel(item)

    def dim_panel(self, item):
        self.backlight("auto_off", item["panel"], round(item.get("panel_level", 1)))

    def put_right(self, item, now):
        """The light goes back to how it was: off, or on at the level it had.

        A light that the coach did not switch on for a limited time is left alone.
        """
        load = item["load"]
        del self.settle[load]
        if now - self.timed.pop(load, -math.inf) <= item.get("delay", 0.6) + self.AGAIN:
            before = self.steady.get(load, 0)
            for data in self.light(load, before, before == 100) if before else [self.dimmer_data(load, self.OFF)]:
                self.send("auto_off", "1FEDB", data)
        if "panel" in item:
            self.dim_panel(item)

    def restore(self, topic, payload):
        """Learn from the retained states whether a light is on."""
        pattern = self.config.get("loads", {}).get("topic", "")
        for item in self.config.get("auto_off", []):
            level = number(payload)
            if topic == "{}/{}".format(self.config.get("base", "CP"), pattern.format(instance=item["load"])) \
                    and level is not None and 0 <= level <= 100:
                self.steady.setdefault(item["load"], round(level))

    def close(self):
        for topic, (_, direction, _) in self.moves.items():
            if direction:                   # nobody would stop it at the right place
                self.halt(topic, direction)
        self.moves.clear()
        if self.generator is not None:
            self.generator.close()

    @staticmethod
    def level(payload):
        """0 to 100, or None."""
        value = number({"ON": 100, "OFF": 0}.get(payload, payload))
        return round(value) if value is not None and 0 <= value <= 100 else None

    @staticmethod
    def index(text, allowed):
        return int(text) if re.fullmatch("[0-9]{1,3}", text) and int(text) in allowed else None

    @staticmethod
    def dimmer_data(load, command, level=100, duration=FOREVER):
        return bytes([load, 0xFF, level * 2, command, duration, 0, 0xFF, 0xFF])

    def dimmer(self, kind, load, *command):
        self.send(kind, "1FEDB", self.dimmer_data(load, *command))

    def light(self, load, level, plain_on):
        """The messages that switch on a light, at a level of 1 to 100."""
        if plain_on:
            return [self.dimmer_data(load, self.ON)]
        # The last two make the controller keep the level
        return [self.dimmer_data(load, self.SET_LEVEL, level), self.dimmer_data(load, self.RAMP, 0, 0),
                self.dimmer_data(load, self.STOP, 0, 0)]

    def backlight(self, kind, group, level):
        self.send(kind, "1FED9", bytes([0xFF, group, level * 2, 0xFF, 0xFF, 0xFF, 0, 0xFF]))

    def load(self, rest, payload, now):
        load = self.index(rest[:-4] if rest.endswith("/dim") else rest, self.loads)
        if load is None:
            return False
        if payload in ("TOGGLE", "255"):
            if "ac_load" in self.loads[load]:
                return False    # an AC load cannot toggle, so the two would get out of step
            self.dimmer("loads", load, self.TOGGLE)
            return True
        level = self.level(payload)
        if level is None:
            return False
        for data in self.light(load, level, payload == "100") if level else [self.dimmer_data(load, self.MEMORY_OFF)]:
            self.send("loads", "1FEDB", data)
        if "ac_load" in self.loads[load]:
            self.send("loads", "1FFBE", bytes([
                self.loads[load]["ac_load"], 0xFF, 200 if level else 0, 0x80, 0, 0, 0, 0]))
        return True

    def run(self, kind, on, off, command, duration):
        """Switch on one of several loads that must never be on together."""
        for load in off:
            self.dimmer(kind, load, self.OFF, 0, 0)
        if on is not None:
            self.dimmer(kind, on, command, 100, duration)
        return True

    def cover(self, item, action):
        self.moves.pop(item["topic"], None)
        if action == "stop":
            return self.run("covers", None, [item["open"], item["close"]], None, None)
        on, off = (item["open"], item["close"]) if action == "open" else (item["close"], item["open"])
        return self.run("covers", on, [off], self.ON_DURATION, min(math.ceil(run_time(item)), 240))

    # Moving a cover to a position. The time limit of a command is in whole seconds, too coarse for
    # a shade that takes 7. So it is stopped with a second command, and the limit is only there for
    # when this program, a broker or the network fails.

    SAFETY = 2          # seconds that the time limit is longer
    SHORTEST = 0.3      # seconds. A motor hardly moves in less

    def movable(self, topic):
        """(settings, load or shade number by direction) of a cover with a known position, or None."""
        for item in self.config.get("covers", []):
            if item["topic"] == topic:
                return (item, None) if item.get("position") else None
        shades = self.config.get("shades", {})
        for shade in shades.get("instances") or []:
            if topic == shades["topic"].format(instance=shade):
                settings = shade_settings(shades, shade)
                return (settings, shade) if settings.get("position") else None
        return None

    def position(self, rest, payload, now):
        found, wanted, cover = self.movable(rest), number(payload), self.find_cover(rest)
        if found is None or cover is None or wanted is None or not 0 <= wanted <= 100:
            return False
        self.moves.pop(rest, None)
        if wanted in (0, 100):              # all the way, and a little longer: that sets the position right
            self.whole_way(rest, "opening" if wanted else "closing")
        elif cover.position(now) is None:
            # Not known yet. Closed is a place to start from
            self.whole_way(rest, "closing")
            self.moves[rest] = (now + math.ceil(run_time(found[0])) + 2, None, lambda later: self.go_on(rest, wanted, later))
        else:
            self.part_way(rest, wanted, now)
        return True

    def go_on(self, topic, wanted, now):
        """The second half, unless someone else moved it in the meantime."""
        cover = self.find_cover(topic)
        if cover.position(now) == 0 and cover.since is None:
            self.part_way(topic, wanted, now)
        else:
            self.show_cover(topic, now)

    def part_way(self, topic, wanted, now):
        cover = self.find_cover(topic)
        cover.partly = None
        way = wanted / 100 - cover.where(now)
        direction = "opening" if way > 0 else "closing"
        seconds = abs(way) * cover.travel[direction]
        if seconds < self.SHORTEST:
            if cover.since is not None:
                self.halt(topic, cover.state)
            self.show_cover(topic, now)     # Home Assistant already shows the wanted position
            return
        self.start(topic, direction, math.ceil(seconds) + self.SAFETY)
        cover.partly = direction
        self.moves[topic] = (now + seconds, direction, lambda later: self.arrived(topic, direction))

    def arrived(self, topic, direction):
        cover = self.find_cover(topic)
        if cover.since is None or cover.state == direction:     # else someone sent it back
            self.halt(topic, direction)

    def whole_way(self, topic, direction):
        self.find_cover(topic).partly = None
        self.start(topic, direction, math.ceil(run_time(self.movable(topic)[0])))

    def start(self, topic, direction, seconds):
        item, shade = self.movable(topic)
        seconds = min(seconds, 240)
        if shade is not None:
            self.shade_motor(shade, 133 if direction == "opening" else 69, seconds)
            return
        on, off = (item["open"], item["close"]) if direction == "opening" else (item["close"], item["open"])
        self.run("covers", on, [off], self.ON_DURATION, seconds)

    def halt(self, topic, direction):
        item, shade = self.movable(topic)
        if shade is not None:
            self.shade_motor(shade, 4, 0)
        else:
            self.run("covers", None, [item["open" if direction == "opening" else "close"]], None, None)

    def pair(self, rest, payload, now):
        """The two loads of a cover, as text for the script that Node-RED used."""
        match = re.fullmatch(r"(?:(stop) (\d+) (\d+)|(\d+) --reverse (\d+)(?: --duration \d+)?)", payload)
        if rest or not match:
            return False
        first, second = (int(n) for n in (match.group(2, 3) if match.group(1) else match.group(4, 5)))
        for item in self.config.get("covers", []):
            if {first, second} == {item["open"], item["close"]}:
                return self.cover(item, "stop" if match.group(1) else
                                  "open" if first == item["open"] else "close")
        return False

    def lift(self, rest, payload, now):
        for item in self.config.get("covers", []):
            if item.get("command") == "LIFT/" + rest and payload in item["payloads"]:
                return self.cover(item, ("open", "close", "stop")[item["payloads"].index(payload)])
        return False

    def speed_fan(self, fan, payload):
        speeds = fan["speeds"]
        speed = {"ON": min(speeds.values()), "OFF": 0}.get(payload, number(payload))
        if speed != 0 and speed not in speeds.values():
            return False
        on = next((load for load, value in speeds.items() if value == speed), None)
        return self.run("fans", on, [load for load in speeds if load != on], self.ON, self.FOREVER)

    def lock(self, rest, payload, now):
        lock = self.index(rest, self.config.get("locks", {}))
        if lock is None or payload not in ("LOCK", "UNLOCK"):
            return False
        # A later command replaces what is left of an earlier one
        self.waiting = [item for item in self.waiting if item[1] != "locks"]
        item = self.config["locks"][lock]
        if "lock_load" in item:
            on, off = item["lock_load"], item["unlock_load"]
            if payload == "UNLOCK":
                on, off = off, on
            return self.run("locks", on, [off], self.ON_DURATION, 1)
        for place, instance in enumerate(self.config["locks"][lock].get("instances", [lock])):
            data = bytes([instance, payload == "LOCK"]) + b"\xff" * 6
            self.waiting.append((now + place * self.LOCK_GAP, "locks", lock, "1FEE4", data))
        self.poll(now)
        return True

    def shade(self, rest, payload, now):
        shades = self.config.get("shades", {})
        shade = self.index(rest, shades.get("instances", []))
        words = payload.split(" ")
        if shade is None or len(words) != 2 or words[0] != rest or words[1] not in ("133", "69", "4"):
            return False
        self.moves.pop(shades["topic"].format(instance=shade), None)
        moving = words[1] != "4"
        self.shade_motor(shade, int(words[1]),
                         min(math.ceil(run_time(shade_settings(shades, shade))), 240) if moving else 0)
        return True

    def shade_motor(self, shade, command, duration):
        """133 goes up, 69 down, and 4 stops."""
        if shade_settings(self.config["shades"], shade).get("reverse"):
            command = {133: 69, 69: 133}.get(command, command)
        self.send("shades", "1FEDF", bytes([
            shade, 0xFF, 0 if command == 4 else 200, command, duration, 0, 0xFF, 0xFF]))

    def panel(self, rest, payload, now):
        group, level = self.index(rest, self.config.get("panels", {}).get("groups", [])), self.level(payload)
        if group is None or level is None:
            return False
        self.backlight("panels", group, level)
        return True

    def zone(self, prefix, rest):
        """The zone that uses this command topic, and what to set."""
        what = rest.split("/")[0]
        for zone in self.config.get("climate", []):
            if zone.get("command", "").format(what=what) == prefix + "/" + rest:
                return what, zone
        return what, None

    def climate(self, rest, payload, now):
        what, zone = self.zone("CLIMATE", rest)
        if zone is None or "steps" in zone:
            return False
        if what == "SET":
            low, high = zone.get("range", [50, 86])
            wanted = number(payload)
            if wanted is None or not low <= wanted <= high:
                return False
            # Half a degree more, so that the thermostat does not show one less
            raw = int(((wanted + 0.5 - 32) * 5 / 9 + 273) / 0.03125 + 0.999)
            data = b"\xff\xff" + raw.to_bytes(2, "little") * 2 + b"\xff"
            instances = [zone["thermostat"]] + zone.get("link", [])
        else:
            choices = {"MODE": {"off": "C0FF", "heat": "C2FF"}, "FAN": {}}
            if "air_conditioner" in zone:
                choices["MODE"]["cool"] = "C1FF"
                choices["FAN"] = {"auto": "CFFF", "low": "DF64", "high": "DFC8"}
            if payload not in choices.get(what, {}):
                return False
            data, instances = bytes.fromhex(choices[what][payload]) + b"\xff" * 5, [zone["thermostat"]]
        for instance in instances:
            self.send("climate", "1FEF9", bytes([instance]) + data)
        return True

    def floor(self, rest, payload, now):
        what, zone = self.zone("FLOOR", rest)
        if zone is None:
            return False
        if what == "SET" and "steps" not in zone:       # the coach accepts any temperature
            low, high = zone.get("range", [50, 86])
            wanted = number(payload)
            if wanted is None or not low <= wanted <= high:
                return False
            raw = int(((wanted - 32) * 5 / 9 + 273) / 0.03125)
            self.send("floors", "1FEF9", bytes([zone["thermostat"], 0xFF, 0xFF])
                      + raw.to_bytes(2, "little") + b"\xff\xff\x00")
            return True
        if what == "SET":
            # The engine keeps the target, and calls step() when it is needed
            wanted = number(payload)
            return ("step_up" in zone and wanted is not None
                    and zone["steps"][0] <= wanted <= zone["steps"][-1])
        if what != "MODE" or payload not in ("heat", "off"):
            return False
        self.send("floors", "1FEF9", bytes([zone["thermostat"], 0xF2 if payload == "heat" else 0xF0])
                  + b"\xff" * 5 + b"\x00")
        return True

    def step(self, zone, count):
        dgn, data = zone["step_up" if count > 0 else "step_down"].split()
        for _ in range(abs(count)):
            self.send("floors", dgn, bytes.fromhex(data))


# --- Home Assistant discovery ----------------------------------------------

class Discovery:
    """Describe the devices to Home Assistant, so that it creates the entities.

    entities() returns {topic: configuration}. Home Assistant recognizes an
    entity by its unique_id: when that changes, it loses the history and the
    settings of the user.
    """

    IS_ON = '{% if value!="0" %}ON{% else %}OFF{% endif %}'
    # Home Assistant only takes the modes that it can also choose, and keeps the earlier one
    # for all others. Unknown is better than wrong
    MODE = "{{ {'off': 'off', 'cool': 'cool', 'heat': 'heat', 'aux heat': 'heat', " \
           "'aux heat with fan off': 'heat'}.get(value_json.mode) }}"
    FAN_MODE = "{{ value_json.fanmode if value_json.fanmode in ['auto', 'low', 'high'] else None }}"
    ORIGIN = {"name": "rvc2ha", "sw_version": VERSION, "support_url": "https://github.com/linuxkidd/rvc-monitor-py"}
    SPEED_ON = "{% if ( value | int ) > 0 %}ON{% else %}OFF{% endif %}"

    def __init__(self, config):
        self.config = config
        self.settings = config["discovery"]
        self.base = config.get("base", "CP")
        self.command_base = config.get("command_base", "CPCOMMAND")
        self.found = {}

    def status_topic(self):
        return "{}/{}".format(self.base, self.settings.get("availability", "BRIDGE/STATUS"))

    def entities(self):
        self.found = {}
        for load, item in self.config.get("lights", {}).items():
            self.light(item, str(load), self.load_topic(load), "DC_DIMMER_COMMAND_2/{}".format(load), "/dim",
                       item.get("dimmable"), {"icon": "mdi:light-recessed"})
        panels = self.config.get("panels", {})
        members = {}
        for group, item in self.named(panels.get("groups")):
            members[group] = self.light(item, "panel{}".format(group), self.state(panels["topic"].format(group=group)),
                       "PANEL/{}".format(group), "", True, {"icon": "mdi:bulkhead-light"})
        self.group(members, panels.get("all"))
        members = {}
        for component, section, name in (("switch", "switches", "switch{}"), ("fan", "fans", "fan-{}")):
            for load, item in self.config.get(section, {}).items():
                self.add(component, item, name.format(load), {
                    "state_topic": self.load_topic(load),
                    "command_topic": self.command("DC_DIMMER_COMMAND_2/{}".format(load)),
                    "payload_on": "100", "payload_off": "0"})
        for lock, item in self.config.get("locks", {}).items():
            # The coach reports what it did, but not a lock that was turned by hand. So both buttons
            # have to stay usable, which Home Assistant only does with optimistic
            members[lock] = self.add("lock", item, "lock-{}".format(lock), {
                "state_topic": self.state("LOCK/{}".format(lock)),
                "command_topic": self.command("LOCK/{}".format(lock)), "optimistic": "true"})
        self.group(members, 0)
        for button, item in self.config.get("buttons", {}).items():
            self.button(button, item)
        for item in self.config.get("covers", []):
            if "name" in item:
                self.cover(item)
        shades = self.config.get("shades", {})
        for shade, item in self.named(shades.get("instances")):
            self.add("cover", item, "shade-{}".format(shade), dict(
                self.cover_commands("WINDOW_SHADE/{}".format(shade),
                                    ["{} {}".format(shade, code) for code in (133, 69, 4)]),
                device_class="shutter",
                **self.cover_state(shades["topic"].format(instance=shade), shade_settings(shades, shade))))
        for item in self.config.get("speed_fans", []):
            if "name" in item:
                self.speed_fan(item)
        for item in self.config.get("climate", []):
            if "name" in item:
                self.climate(item)
        for group in self.config.get("entities", []):
            for words in group.get("repeat", [{}]):
                for item in group["list"]:
                    self.plain(self.fill(item, words))
        if "diagnostics" in self.config:
            self.diagnostics()
        for entity in self.found.values():
            entity["origin"] = self.ORIGIN
        return self.found

    def group(self, members, whole):
        """Tell which entities the one for all of them stands for. They have to be described first."""
        if whole in members and len(members) > 1:
            entity = self.found[members[whole]] = self.found.pop(members[whole])
            entity["group"] = [self.found[topic]["unique_id"] for n, topic in members.items() if n != whole]

    def rule(self, topic):
        """The status rule that a state topic comes from, or None."""
        for rule in self.config.get("status", []):
            pattern = "[^/]+".join(map(re.escape, PLACEHOLDER.split(self.state(rule["topic"], rule.get("base")))[::2]))
            if re.fullmatch(pattern, topic):
                return rule
        return None

    def expires(self, topic):
        """Seconds after which a value is too old, or None when the coach may be silent about it."""
        rule = self.rule(topic)
        if rule is None:
            regular = topic in [self.state(zone["topic"]) for zone in self.config.get("climate", [])]
        else:
            regular = rule.get("expires", not (rule.get("event") or "stale" in rule))
        return int(max(2 * self.config.get("timeout", 60), 3 * self.config.get("refresh", 30))) if regular else None

    def options(self, topic, field):
        """All texts that a sensor can show, or None when that is not known."""
        if topic in [self.state(zone["topic"]) for zone in self.config.get("climate", [])]:
            return ["off", "low", "high"] if field == "fanspeed" else None
        switch = self.config.get("transfer_switch", {})
        if switch and topic == self.state(switch["topic"]):
            return list(dict.fromkeys(switch["sources"].values()))
        rule = self.rule(topic) or {}
        source = rule.get("fields", {}).get(field) if field else rule.get("value")
        if not isinstance(source, dict) or "map" not in source:
            return None
        texts = [text for text in [*source["map"].values(), source.get("default")] if text is not None]
        if not all(isinstance(text, str) and not PLACEHOLDER.search(text) for text in texts):
            return None
        return list(dict.fromkeys(texts))

    def diagnostics(self):
        def problem(item, default_id, topic, field, device_class="problem", **extra):
            state = self.state(topic)
            self.add("binary_sensor", item, default_id, dict({
                "state_topic": state, "value_template": "{{ value_json['" + field + "'] }}",
                "json_attributes_topic": state, "device_class": device_class}, **extra))

        for name, topic in (("Device Fault", "FAULTS"), ("Device Missing", "MISSING"),
                            ("Load Overcurrent", "OVERCURRENT")):
            problem({"name": name}, "diagnostics-" + topic.lower(), "DIAGNOSTICS/" + topic, "state")
        self.add("sensor", {"name": "Active Problems", "icon": "mdi:alert-circle-outline"}, "diagnostics-problems", {
            "state_topic": self.state("DIAGNOSTICS/PROBLEMS"), "value_template": "{{ value_json['text'] }}"})
        for address, module in self.config["diagnostics"]["modules"].items():
            if module.get("sensors"):
                for name, field, device_class in (("Fault", "fault", "problem"),
                                                  ("Connection", "connected", "connectivity")):
                    problem({"name": "{} {}".format(module["name"], name), "device": module.get("device")},
                            "module-{}-{}".format(address, name.lower()), "MODULE/" + address, field,
                            device_class, entity_category="diagnostic")

    @staticmethod
    def named(items):
        """The numbered items that have a name. The others are not shown."""
        return [(n, item) for n, item in items.items() if "name" in item] if isinstance(items, dict) else []

    @classmethod
    def fill(cls, value, words):
        """Replace the {words} of a repeated entity in all of its texts."""
        if isinstance(value, dict):
            return {key: cls.fill(item, words) for key, item in value.items()}
        if isinstance(value, str) and words:
            for word, text in words.items():
                value = value.replace("{" + word + "}", str(text))
        return value

    def state(self, topic, base=None):
        return "{}/{}".format(base or self.base, topic)

    def command(self, topic):
        return "{}/{}".format(self.command_base, topic)

    def load_topic(self, load):
        return self.state(self.config["loads"]["topic"].format(instance=load))

    def add(self, component, item, default_id, entity):
        node = self.settings["node"]
        words = {"node": node, "component": component, "id": item.get("id", default_id)}
        entity = dict(entity, name=item["name"], device=self.device(item.get("device")))
        entity["unique_id"] = item.get("unique_id") or self.settings.get(
            "unique_ids", "{node}-{component}-{id}").format(**words)
        if "icon" in item:
            entity["icon"] = item["icon"]
        entity.update(item.get("extra", {}))
        if self.settings.get("availability", True):
            entity["availability_topic"] = self.status_topic()
        topic = "{}/{component}/{node}/{id}/config".format(self.settings.get("prefix", "homeassistant"), **words)
        if topic in self.found:
            raise ConfigError("discovery: {} is used twice".format(topic))
        if any(entity["unique_id"] == other.get("unique_id") for other in self.found.values()):
            raise ConfigError("discovery: unique_id {} is used twice".format(entity["unique_id"]))
        self.found[topic] = entity
        return topic

    def device(self, name):
        main = self.settings["main_device"]
        if name is None:
            return dict(main)
        short = self.settings.get("device_ids", {}).get(name, name.replace(" ", "_"))
        return dict(self.settings.get("device", {}), name=name, via_device=main["identifiers"],
                    identifiers="{}-{}".format(self.settings["node"], short))

    def light(self, item, default_id, state, command, dim, dimmable, entity):
        entity = dict(entity, state_topic=state, command_topic=self.command(command))
        if dimmable:
            entity.update(
                brightness_state_topic=state, brightness_command_topic=self.command(command + dim),
                brightness_scale=100, on_command_type="brightness", payload_on="ON", payload_off="OFF",
                state_value_template=self.IS_ON)
        else:
            entity.update(payload_on=100, payload_off=0)
        return self.add("light", item, default_id, entity)

    def button(self, button, item):
        """An event entity that shows the last press, and a trigger to choose in an automation of the device."""
        topic = self.state("BUTTON/{}".format(button))
        self.add("event", dict({"icon": "mdi:gesture-tap-button"}, **item), "button-{}".format(button), {
            "state_topic": topic, "event_types": ["press"], "device_class": "button"})
        self.found["{}/device_automation/{}/button-{}/config".format(
            self.settings.get("prefix", "homeassistant"), self.settings["node"], button)] = {
                "automation_type": "trigger", "type": "button_short_press", "subtype": item["name"], "topic": topic,
                "payload": "press", "value_template": "{{ value_json.event_type }}",
                "device": self.device(item.get("device"))}

    def cover_state(self, topic, item):
        entity = {"state_topic": self.state(topic)}
        if item.get("position"):
            entity["position_topic"] = self.state(topic + Engine.POSITION)
            entity["set_position_topic"] = self.command("POSITION/" + topic)
        # Home Assistant disables the button for the end where it takes a cover to
        # be, also when that is only an estimate, or "stopped" after "closing"
        if item.get("optimistic", not item.get("estimate")):
            entity["optimistic"] = "true"
        return entity

    def cover_commands(self, topic, payloads):
        return dict(zip(("payload_open", "payload_close", "payload_stop"), payloads),
                    command_topic=self.command(topic))

    def cover(self, item):
        if "command" in item:
            entity = self.cover_commands(item["command"], item["payloads"])
        else:
            # The format of the Node-RED flow that carries out the commands
            run = "{} --reverse {} --duration {}"
            up, down, seconds = item["open"], item["close"], run_time(item)
            entity = self.cover_commands("DC_DIMMER_PAIR", [
                run.format(up, down, seconds), run.format(down, up, seconds), "stop {} {}".format(up, down)])
        if "class" in item:
            entity["device_class"] = item["class"]
        entity.update(self.cover_state(item["topic"], item))
        self.add("cover", item, item["topic"].lower().replace("/", "-"), entity)

    def speed_fan(self, item):
        state, command = self.state(item["topic"]), self.command(item["topic"])
        self.add("fan", item, item["topic"].lower(), {
            "state_topic": state, "state_value_template": self.SPEED_ON, "command_topic": command,
            "payload_on": "ON", "payload_off": "OFF", "percentage_command_topic": command,
            "percentage_state_topic": state, "percentage_value_template": "{{ value | int }}",
            "speed_range_min": min(item["speeds"].values()), "speed_range_max": max(item["speeds"].values())})

    def climate(self, item):
        state = self.state(item["topic"])
        entity = {"temperature_unit": "F", "modes": ["off", "heat"]}

        def show(name, field):
            entity[name + "_topic"], entity[name + "_template"] = state, "{{ value_json." + field + " }}"

        show("action", "action")
        entity["mode_state_topic"], entity["mode_state_template"] = state, self.MODE
        show("temperature_state", "setpoint")
        entity["mode_command_topic"] = self.command(item["command"].format(what="MODE"))
        entity["temperature_command_topic"] = self.command(item["command"].format(what="SET"))
        if "air_conditioner" in item:
            entity["modes"], entity["fan_modes"] = ["off", "cool", "heat"], ["auto", "low", "high"]
            entity["fan_mode_state_topic"], entity["fan_mode_state_template"] = state, self.FAN_MODE
            entity["fan_mode_command_topic"] = self.command(item["command"].format(what="FAN"))
        if "temperature" in item:
            entity["current_temperature_topic"] = self.state(item["temperature"])
        elif "ambient" in item:
            show("current_temperature", "measured")
        steps = item.get("steps", item.get("range", [50, 86]))
        entity["min_temp"], entity["max_temp"] = str(steps[0]), str(steps[-1])
        self.add("climate", item, item["topic"].lower().replace("/", "-"), entity)

    def plain(self, item):
        entity = {}
        if "topic" in item:
            entity["state_topic"] = self.state(item["topic"], item.get("base"))
        if "command" in item:
            entity["command_topic"] = self.command(item["command"])
        if "field" in item:
            entity["value_template"] = "{{ value_json['" + item["field"] + "'] }}"
        if "kind" in item:
            device_class, entity["unit_of_measurement"] = KINDS[item["kind"]]
            entity["state_class"] = "total_increasing" if item["kind"] == "duration" else "measurement"
            if device_class:
                entity["device_class"] = device_class
        if "topic" in item and item["component"] in ("sensor", "binary_sensor"):
            seconds = self.expires(entity["state_topic"])
            if seconds:
                entity["expire_after"] = seconds
        if "topic" in item and item["component"] == "sensor" and "kind" not in item \
                and not {"value_template", "unit_of_measurement", "state_class"} & item.get("extra", {}).keys():
            options = self.options(entity["state_topic"], item.get("field"))
            if options:
                entity["device_class"], entity["options"] = "enum", options
        self.add(item["component"], item, item["id"], entity)


# --- MQTT ------------------------------------------------------------------

def create_client(username, password, cafile):
    import paho.mqtt.client as mqtt
    if hasattr(mqtt, "CallbackAPIVersion"):
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    else:
        client = mqtt.Client()
    if username:
        client.username_pw_set(username, password)
    if cafile:
        client.tls_set(ca_certs=cafile, tls_version=ssl.PROTOCOL_TLS_CLIENT)
    return client


def host_port(text, default):
    host, _, port = text.partition(":")
    return host, int(port) if port else default


class Service:
    RESTORE_SECONDS = 5

    def __init__(self, engine, source, target, topic="RVC", clock=time.monotonic, discovery=None,
                 commander=None):
        self.engine = engine
        self.source = source
        self.topic = topic
        self.clock = clock
        self.events = queue.Queue(maxsize=5000)
        self.running = True
        source.on_connect = self.on_source
        source.on_message = self.on_message
        self.target = target
        self.discovery = discovery
        self.commander = commander
        self.command_base = engine.config.get("command_base", "CPCOMMAND") + "/"
        self.announce = False       # True: describe the devices again
        self.online = None          # what was last published. None: nothing yet
        self.started = clock()
        self.restore_until = None   # restoring happens once, after the first connection
        self.restored = False
        if target is not None:
            target.on_connect = self.on_target
            target.on_message = self.on_target_message
            engine.restoring = True

    def on_source(self, client, userdata, flags, reason, properties=None):
        if reason != 0:
            log("RV-C broker refused the connection: {}".format(reason))
            return
        log("Connected to the RV-C broker")
        client.subscribe([("{}/{}/#".format(self.topic, dgn), 0) for dgn in self.engine.handlers])

    def on_target(self, client, userdata, flags, reason, properties=None):
        if reason != 0:
            log("Home Assistant broker refused the connection: {}".format(reason))
            return
        log("Connected to the Home Assistant broker")
        client.subscribe(self.command_base + "#")
        self.announce = True
        if self.restored:
            self.put((None, None))
        else:
            self.restored = True
            client.subscribe(self.engine.base + "/#")
            self.restore_until = self.clock() + self.RESTORE_SECONDS

    def on_target_message(self, client, userdata, msg):
        # Earlier states are retained. A retained command would be an old one
        if msg.retain != msg.topic.startswith(self.command_base):
            self.put((None, (msg.topic, msg.payload.decode("utf-8", "replace"))))

    def on_message(self, client, userdata, msg):
        if not msg.retain:      # a retained message may be old
            self.put((msg.topic, msg.payload))

    def put(self, event):
        try:
            self.events.put_nowait(event)
        except queue.Full:
            log("Too many messages, dropping one")

    def handle(self, event, now):
        topic, payload = event
        if topic is None:
            if payload is None:
                self.engine.publisher.resend()
            elif payload[0].startswith(self.command_base):
                self.engine.command(*payload, now)
                if self.commander is not None and not self.commander.handle(*payload, now):
                    log("Not carried out: {} {!r}".format(*payload))
            else:
                self.engine.restore(*payload, now)
                if self.commander is not None:
                    self.commander.restore(*payload)
            return
        try:
            message = json.loads(payload)
            if not isinstance(message, dict):
                raise ValueError("not an object")
            self.engine.feed(topic[len(self.topic) + 1:].split("/")[0], message, now)
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            log("Ignoring {}: {!r}".format(topic, error))

    def publish_discovery(self, now):
        """Describe the devices, and tell whether anything is heard from the coach."""
        if self.discovery is None:
            return
        send = self.engine.publisher.send
        if self.announce:
            self.announce, self.online = False, None
            for topic, entity in self.discovery.entities().items():
                send(topic, json.dumps(entity, separators=(",", ":")))
        online = now - self.engine.publisher.heard < self.engine.timeout
        if not online and now - self.started < self.engine.timeout:
            return      # too early to tell
        if online != self.online:
            self.online = online
            send(self.discovery.status_topic(), "online" if online else "offline")

    def run(self):
        next_poll = self.clock()
        while self.running:
            due = min(next_poll, self.commander.due()) if self.commander is not None else next_poll
            try:
                self.handle(self.events.get(timeout=max(due - self.clock(), 0)), self.clock())
            except queue.Empty:
                pass
            if self.clock() >= due:
                self.engine.poll(self.clock())
                if self.commander is not None:
                    self.commander.poll(self.clock())
                self.publish_discovery(self.clock())
                if self.restore_until is not None and self.clock() >= self.restore_until:
                    self.restore_until = None
                    self.engine.restoring = False
                    self.target.unsubscribe(self.engine.base + "/#")
                next_poll = self.clock() + 0.25


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("-c", "--config", default=DEFAULT_CONFIG,
                        help="Coach definition file (default: %(default)s)")
    parser.add_argument("-r", "--rvc-broker", default="localhost", metavar="HOST[:PORT]",
                        help="Broker that rvc2mqtt.py publishes to")
    parser.add_argument("-b", "--ha-broker", default="localhost", metavar="HOST[:PORT]",
                        help="Broker that Home Assistant uses")
    parser.add_argument("-t", "--topic", default="RVC", help="Topic prefix of rvc2mqtt.py")
    parser.add_argument("--rvc-username", help="The password is read from RVC2HA_RVC_PASSWORD")
    parser.add_argument("--ha-username", help="The password is read from RVC2HA_HA_PASSWORD")
    parser.add_argument("--rvc-cafile", help="CA certificate file. Turns on TLS")
    parser.add_argument("--ha-cafile", help="CA certificate file. Turns on TLS")
    parser.add_argument("--shadow", metavar="PREFIX",
                        help="For comparing: put PREFIX/ before every topic, and do not retain. "
                        "The types given with --commands are still carried out")
    parser.add_argument("--commands", default="", metavar="TYPES",
                        help="Carry out these types of commands: a comma separated list of "
                        + ", ".join(Commander.TYPES) + ". 'all' is all but the generator, "
                        "which must be named: 'all,generator'. Default: none")
    parser.add_argument("--log-commands", action="store_true",
                        help="Report what would be sent for all other commands")
    parser.add_argument("--dry-run", action="store_true", help="Print instead of publishing")
    parser.add_argument("--print-discovery", action="store_true",
                        help="Print what Home Assistant would be told about the devices and exit")
    parser.add_argument("--check", action="store_true", help="Check the definition file and exit")
    args = parser.parse_args(argv)
    args.commands = {word.strip() for word in args.commands.split(",") if word.strip()}
    if "all" in args.commands:      # starting an engine must be a separate decision
        args.commands = args.commands - {"all"} | set(Commander.TYPES) - {"generator"}
    if args.commands - set(Commander.TYPES):
        parser.error("--commands: unknown " + ", ".join(sorted(args.commands - set(Commander.TYPES))))
    if args.commands and args.dry_run:
        parser.error("--commands cannot be used with --dry-run")
    return args


def main(argv=None):
    args = parse_args(argv)
    try:
        config = load_config(args.config)
        discovery = Discovery(config) if "discovery" in config else None
        entities = discovery.entities() if discovery else {}
    except Exception as error:      # YAML errors have many types
        log("{}: {}".format(args.config, error))
        return 2
    if args.check:
        print("{}: OK".format(args.config))
        return 0

    if args.print_discovery:
        print(json.dumps(entities, indent=1, ensure_ascii=False))
        return 0

    target = None
    if not args.dry_run:
        target = create_client(args.ha_username, os.environ.get("RVC2HA_HA_PASSWORD"), args.ha_cafile)

    def prefixed(topic):
        return "{}/{}".format(args.shadow, topic) if args.shadow else topic

    def send(topic, payload, retain=True):
        topic = prefixed(topic)
        if target is None:
            print(topic, payload, flush=True)
        else:
            target.publish(topic, payload, retain=retain and not args.shadow)

    publisher = Publisher(send, config.get("refresh", 30), config.get("timeout", 60),
                          send_once=lambda topic, payload: send(topic, payload, retain=False))
    source = create_client(args.rvc_username, os.environ.get("RVC2HA_RVC_PASSWORD"), args.rvc_cafile)

    def command(kind, dgn, data):
        # rvc2mqtt.py puts in its own source address, and keeps the messages apart
        topic, payload = transmit_topic(args.topic, dgn), data.hex().upper()
        if kind in args.commands:
            source.publish(topic, payload)
        elif args.log_commands:
            log("Would send for {}: {} {}".format(kind, dgn, payload))
            if args.shadow and target is not None:
                target.publish(prefixed(topic), payload)

    commander = Commander(config, command) if args.commands or args.log_commands else None
    engine = Engine(config, publisher)
    if commander is not None:
        engine.step = commander.step
        commander.find_cover, commander.show_cover = engine.find_cover, engine.show_cover
        for floor in engine.targets.values():
            floor.controlled = "floors" in args.commands
        if config.get("auto_off"):
            engine.on(config["loads"]["dgn"], commander.light_status)
            engine.on("DC_DIMMER_COMMAND_2", commander.light_command)
            engine.on("DIGITAL_INPUT_STATUS", commander.door_input)
            engine.on("GENERIC_INDICATOR_COMMAND", commander.panel_command)
        if commander.generator is not None:
            engine.on("GENERATOR_STATUS_1", commander.generator.status)
    service = Service(engine, source, target, args.topic, discovery=discovery,
                      commander=commander)
    if target is not None and discovery is not None:
        # The broker sends this when the program or its connection dies
        target.will_set(prefixed(discovery.status_topic()), "offline", retain=not args.shadow)

    def stop(signum, frame):
        service.running = False
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    clients = [(source, args.rvc_broker, args.rvc_cafile)]
    if target is not None:
        clients.append((target, args.ha_broker, args.ha_cafile))
    for client, broker, cafile in clients:
        client.connect_async(*host_port(broker, 8883 if cafile else 1883))
        client.loop_start()     # keeps trying until the broker answers
    try:
        service.run()
    finally:
        if commander is not None:
            commander.close()
    if target is not None and discovery is not None:
        send(discovery.status_topic(), "offline")
    for client, _, _ in clients:
        client.disconnect()
        client.loop_stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
