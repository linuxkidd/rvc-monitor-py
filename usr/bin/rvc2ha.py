#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Turn the messages of rvc2mqtt.py into device states for Home Assistant.

What to publish is described in a coach definition file (YAML). A state is
published when it changes, and repeated at a slow interval otherwise.
This program only reads the RV-C side. It never sends to the CAN bus.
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
SECTIONS = {
    # section: (required keys, optional keys)
    "status": ({"dgn", "topic"}, {"base", "value", "fields", "pass", "when", "data_prefix",
                                  "instances", "names", "na_zero", "stale", "event"} | LIMITS),
    "speed_fans": ({"topic", "speeds"}, {"name"}),
    "covers": ({"topic", "open", "close"}, {"name", "travel"}),
    "climate": ({"topic", "thermostat"}, {"name", "air_conditioner", "heat_load", "ambient",
                                             "steps", "set_command"} | LIMITS),
}
SINGLE = {
    "loads": ({"dgn"}, {"topic", "ignore"}),
    "shades": ({"topic"}, {"instances", "travel"}),
    "panels": ({"topic", "groups"}, {"all"}),
    "transfer_switch": ({"topic", "dgn", "sources"}, set()),
}
SETTINGS = {"version", "name", "base", "command_base", "refresh", "timeout"}
VALUE_KEYS = {"field", "map", "default", "na", "scale", "divide_by", "round", "floor",
              "wrap_below", "wrap_add"}


def check_keys(where, item, required, optional):
    if not isinstance(item, dict):
        raise ConfigError("{}: expected a mapping".format(where))
    missing, unknown = required - item.keys(), item.keys() - required - optional
    if missing:
        raise ConfigError("{}: missing {}".format(where, ", ".join(sorted(missing))))
    if unknown:
        raise ConfigError("{}: unknown {}".format(where, ", ".join(sorted(map(str, unknown)))))


def check_config(config):
    """Raise ConfigError when the definition file has a mistake."""
    check_keys("coach file", config, {"version"}, SETTINGS | SECTIONS.keys() | SINGLE.keys())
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

    for index, rule in enumerate(config.get("status", [])):
        where = "status[{}] ({})".format(index, rule["topic"])
        if sum(key in rule for key in ("value", "fields", "pass")) != 1:
            raise ConfigError(where + ": needs one of value, fields or pass")
        for source in [rule["value"]] if "value" in rule else rule.get("fields", {}).values():
            if isinstance(source, dict):
                check_keys(where, source, {"field"}, VALUE_KEYS)

    for where, item in [(c["topic"], c) for c in config.get("covers", [])] + [
            ("shades", config.get("shades", {}))]:
        if "travel" in item and (number(item["travel"]) is None or item["travel"] <= 0):
            raise ConfigError("{}: travel must be a number above 0".format(where))

    for index, zone in enumerate(config.get("climate", [])):
        where = "climate[{}] ({})".format(index, zone["topic"])
        if ("steps" in zone) != ("set_command" in zone):
            raise ConfigError(where + ": steps and set_command need each other")
        steps = zone.get("steps", [1, 2])
        if not isinstance(steps, list) or len(steps) < 2 or None in map(number, steps) \
                or steps != sorted(set(steps)):
            raise ConfigError(where + ": steps must be a list of rising numbers")

    used = {}
    for section, loads in load_users(config):
        for load in loads:
            if not isinstance(load, int):
                raise ConfigError("{}: load {!r} is not a number".format(section, load))
            if load in used:
                raise ConfigError("load {} is used by {} and {}".format(load, used[load], section))
            used[load] = section
    if used and "loads" not in config:
        raise ConfigError("loads: missing, but needed by {}".format(sorted(set(used.values()))))


def load_users(config):
    for fan in config.get("speed_fans", []):
        yield fan["topic"], list(fan["speeds"])
    for cover in config.get("covers", []):
        yield cover["topic"], [cover["open"], cover["close"]]
    for zone in config.get("climate", []):
        if "heat_load" in zone:
            yield zone["topic"], [zone["heat_load"]]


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

    def __init__(self, send, refresh=30, timeout=60):
        self.send = send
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

    def offer(self, topic, payload, now, deadband=0, min_interval=0, stale=None, event=False):
        state = self.topics.setdefault(topic, Topic())
        state.latest, state.seen = payload, now
        state.deadband, state.min_interval, state.stale = deadband, min_interval, stale
        state.event = event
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
    """The state of a motor, estimated from how long it runs.

    `out` is how far the cover can be from closed, in seconds of travel. It is
    only closed when it has run back all of that, so that one that was stopped
    halfway is not shown as closed. Without a travel time, every closing
    movement counts as complete.
    Nothing is known, and so nothing is published, until it first moves.
    """

    def __init__(self, travel=None):
        self.travel = travel
        self.out = travel or 0
        self.state = None
        self.since = None           # when the current movement started

    def restore(self, state):
        self.state = "closed" if state == "closed" else "open"
        self.out = 0 if state == "closed" else self.travel or 0

    def move(self, direction, now):
        if self.state != direction or self.since is None:
            self.stop(now)
            self.state, self.since = direction, now
        return self.state

    def stop(self, now, finished=False):
        """End the movement. finished: it is known to have reached the end."""
        if self.since is None:
            return self.state
        ran, self.since = now - self.since, None
        if self.state == "opening":
            self.out = min(self.out + ran, self.travel or 0)
            self.state = "open"
        else:
            self.out = 0 if finished or not self.travel else max(self.out - ran, 0)
            # The status messages are not exactly on time
            closed = self.out <= max(1, 0.05 * (self.travel or 0))
            self.out = 0 if closed else self.out
            self.state = "closed" if closed else "open"
        return self.state


class Shade(Cover):
    # Not every shade controller reports the motor, so a command also starts
    # a movement. It ends with the motor, a stop command or the duration.
    COMMANDS = {129: "opening", 133: "opening", 65: "closing", 69: "closing"}
    STOP = 4

    def __init__(self, travel=None):
        super().__init__(travel)
        self.running = False
        self.until = None


class SteppedTarget:
    """The temperature the user wants from a floor that only has fixed steps.

    A controller reaches the values between two steps by switching the coach
    between them. So the setpoint of the coach moves while the target does not,
    and must not be shown. A setpoint that does not fit the target means that
    the user changed it on a keypad, and becomes the new target.
    A keypad change to the other step next to the target cannot be told apart
    from the controller.
    """

    SETTLE = 20     # seconds the coach may take to follow a new target

    def __init__(self, steps):
        self.steps = steps
        self.value = None
        self.changed_at = -math.inf

    def set(self, value, now):
        value = number(value)
        if value is None or not self.steps[0] <= value <= self.steps[-1]:
            return False
        self.value, self.changed_at = math.floor(value), now
        return True

    def follow(self, setpoint, now):
        """Update from the setpoint that the coach reports."""
        if self.value is None:
            self.value = setpoint
        elif now - self.changed_at >= self.SETTLE and setpoint not in self.fitting():
            self.value = setpoint
        return self.value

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
        self.commands = {}          # command topic: handler
        self.restoring = False      # True while earlier states may still arrive

        for rule in config.get("status", []):
            self.on(rule["dgn"], self.status_handler(rule))
        self.load_handlers = {}
        for fan in config.get("speed_fans", []):
            for load in fan["speeds"]:
                self.load_handlers[load] = (self.speed_fan, fan)
        self.covers = [(item, Cover(item.get("travel"))) for item in config.get("covers", [])]
        for item, cover in self.covers:
            for load in (item["open"], item["close"]):
                self.load_handlers[load] = (self.cover, (item, cover))
        for zone in config.get("climate", []):
            self.add_zone(zone)
        if "loads" in config:
            self.on(config["loads"]["dgn"], self.load)
        if "shades" in config:
            self.on("WINDOW_SHADE_CONTROL_STATUS", self.shade_status)
            self.on("WINDOW_SHADE_CONTROL_COMMAND", self.shade_command)
        if "panels" in config:
            self.on("GENERIC_INDICATOR_COMMAND", self.panel)
        if "transfer_switch" in config:
            self.on(config["transfer_switch"]["dgn"], self.transfer_switch)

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
        for item, cover in self.covers:
            if name == item["topic"]:
                if cover.state is None and payload in ("open", "closed", "opening", "closing"):
                    cover.restore(payload)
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
                self.publish_shade(instance, shade.stop(now, finished=True), now)
        if any(now - seen >= self.timeout for seen, _ in self.sources.values()):
            self.publish_source(now)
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

    def cover(self, item_and_cover, now):
        item, cover = item_and_cover
        if self.levels.get(item["open"]):
            state = cover.move("opening", now)
        elif self.levels.get(item["close"]):
            state = cover.move("closing", now)
        else:
            state = cover.stop(now)
        self.publish(item["topic"], state, now, event=True)

    # Shades with their own controller

    def shade(self, message):
        instance = message.get("instance")
        allowed = self.config["shades"].get("instances")
        if instance is None or (allowed is not None and instance not in allowed):
            return None, None
        return instance, self.shades.setdefault(
            instance, Shade(self.config["shades"].get("travel")))

    def publish_shade(self, instance, state, now):
        self.publish(self.config["shades"]["topic"].format(instance=instance), state, now,
                     event=True)

    def shade_command(self, message, now):
        instance, shade = self.shade(message)
        command = number(message.get("command"))
        if shade is None:
            return
        if command in Shade.COMMANDS:
            duration = number(message.get("duration"))
            shade.until = now + (duration if duration and duration < 251 else 30)
            self.publish_shade(instance, shade.move(Shade.COMMANDS[command], now), now)
        elif command == Shade.STOP:
            shade.until = None
            self.publish_shade(instance, shade.stop(now), now)

    def shade_status(self, message, now):
        instance, shade = self.shade(message)
        if shade is None:
            return
        active = [message.get(k + " status definition") == "active"
                  for k in ("motor", "forward", "reverse")]
        if active[0] and (active[1] or active[2]):
            shade.running = True
            self.publish_shade(instance, shade.move("opening" if active[1] else "closing", now), now)
            return
        if shade.running:
            shade.running, shade.until = False, None
        if shade.until is None:
            self.publish_shade(instance, shade.stop(now, finished=True), now)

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
        target = None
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

        def air_conditioner(message, now):
            if message.get("instance") != zone["air_conditioner"]:
                return
            state["fanspeed"] = {0: "off", 50: "low", 100: "high"}.get(number(message.get("fan speed")))
            state["action"] = {0: "idle", 1: "cooling", 2: "heating", 129: "fan"}.get(
                number(message.get("operating mode")), "idle")
            publish(now)

        def ambient(message, now):
            measured = number(message.get("ambient temp F"))
            if message.get("instance") == zone["ambient"] and measured is not None:
                state["measured"] = measured
                publish(now)

        def set_target(payload, now):
            if target.set(payload, now):
                state["setpoint"] = target.value
                publish(now)

        self.on("THERMOSTAT_STATUS_1", thermostat)
        if target is not None:
            self.commands["{}/{}".format(self.config.get("command_base", "CPCOMMAND"),
                                         zone["set_command"])] = set_target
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

    def __init__(self, engine, source, target, topic="RVC", clock=time.monotonic):
        self.engine = engine
        self.source = source
        self.topic = topic
        self.clock = clock
        self.events = queue.Queue(maxsize=5000)
        self.running = True
        source.on_connect = self.on_source
        source.on_message = self.on_message
        self.target = target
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
        for topic in self.engine.commands:
            client.subscribe(topic)
        if self.restored:
            self.put((None, None))
        else:
            self.restored = True
            client.subscribe(self.engine.base + "/#")
            self.restore_until = self.clock() + self.RESTORE_SECONDS

    def on_target_message(self, client, userdata, msg):
        # Earlier states are retained. A retained command would be an old one
        if msg.retain != (msg.topic in self.engine.commands):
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
            elif payload[0] in self.engine.commands:
                self.engine.command(*payload, now)
            else:
                self.engine.restore(*payload, now)
            return
        try:
            message = json.loads(payload)
            if not isinstance(message, dict):
                raise ValueError("not an object")
            self.engine.feed(topic[len(self.topic) + 1:].split("/")[0], message, now)
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            log("Ignoring {}: {!r}".format(topic, error))

    def run(self):
        next_poll = self.clock()
        while self.running:
            try:
                self.handle(self.events.get(timeout=0.25), self.clock())
            except queue.Empty:
                pass
            if self.clock() >= next_poll:
                self.engine.poll(self.clock())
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
                        help="For comparing: put PREFIX/ before every topic, and do not retain")
    parser.add_argument("--dry-run", action="store_true", help="Print instead of publishing")
    parser.add_argument("--check", action="store_true", help="Check the definition file and exit")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        config = load_config(args.config)
    except Exception as error:      # YAML errors have many types
        log("{}: {}".format(args.config, error))
        return 2
    if args.check:
        print("{}: OK".format(args.config))
        return 0

    target = None
    if not args.dry_run:
        target = create_client(args.ha_username, os.environ.get("RVC2HA_HA_PASSWORD"), args.ha_cafile)

    def send(topic, payload):
        if args.shadow:
            topic = "{}/{}".format(args.shadow, topic)
        if target is None:
            print(topic, payload, flush=True)
        else:
            target.publish(topic, payload, retain=not args.shadow)

    publisher = Publisher(send, config.get("refresh", 30), config.get("timeout", 60))
    source = create_client(args.rvc_username, os.environ.get("RVC2HA_RVC_PASSWORD"), args.rvc_cafile)
    service = Service(Engine(config, publisher), source, target, args.topic)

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
    service.run()
    for client, _, _ in clients:
        client.disconnect()
        client.loop_stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
