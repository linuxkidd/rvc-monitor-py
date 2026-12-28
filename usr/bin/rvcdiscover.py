#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Find the loads and sensors of a coach, and write a coach file for rvc2ha.py.

Listens to the messages of rvc2mqtt.py, remembers what it finds in a database,
and guesses what each load is from how it is switched. A web page shows the
result, where the user gives names. It only listens: nothing is ever sent to
the coach, and the coach file is shown as a preview, not installed.
"""

import argparse
import asyncio
import hmac
import importlib.util
import io
import json
import os
import pathlib
import re
import secrets
import signal
import sqlite3
import statistics
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent


def load_rvc2ha():
    """rvc2ha.py checks the coach files, and must be in the same directory."""
    spec = importlib.util.spec_from_file_location("rvc2ha", HERE / "rvc2ha.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rvc2ha = load_rvc2ha()
log, number = rvc2ha.log, rvc2ha.number

# --- What to look for ------------------------------------------------------

DC, AC, SHADE = "DC_DIMMER_STATUS_3", "AC_LOAD_STATUS", "WINDOW_SHADE_CONTROL_STATUS"
LOCK, INPUT = "LOCK_STATUS", "DIGITAL_INPUT_STATUS"
SWITCHED = {DC: "Load", AC: "AC load", SHADE: "Shade", LOCK: "Lock", INPUT: "Input"}
# Each command, and the status message of what it controls
COMMANDS = {"DC_DIMMER_COMMAND_2": DC, "AC_LOAD_COMMAND": AC,
            "WINDOW_SHADE_CONTROL_COMMAND": SHADE, "LOCK_COMMAND": LOCK}
# Readings that rvc2ha.py can show: label, field, kind, topic, and more for the value
READINGS = {
    "TANK_STATUS": ("Tank", "relative level", "percent", "TANK/{instance}",
                    {"divide_by": "resolution", "scale": 100, "round": 0}),
    "DC_SOURCE_STATUS_1": ("Battery", "dc voltage", "voltage", "BATTERY_VOLTS/{instance}", {}),
    "DC_SOURCE_STATUS_SPYDER": ("Battery", "dc voltage", "voltage", "BATTERY/{instance}", {}),
    "THERMOSTAT_AMBIENT_STATUS": ("Temperature", "ambient temp F", "temperature",
                                  "THERMISTOR_TEMP/{instance}", {}),
    "WATERHEATER_STATUS": ("Water heater", "water temperature F", "temperature",
                           "WATERHEATER_TEMP/{instance}", {}),
    "GENERATOR_STATUS_1": ("Generator", "status definition", None, "GENERATOR_STATUS", {}),
}
DEADBAND = {"voltage": 0.05, "temperature": 0.3}
# Messages about the network itself
SKIPPED = re.compile(r"DM_|DM_RV|ACKNOWLEDG|TERMINAL|UNKNOWN|GENERIC_CONFIG|ADDRESS|REQUEST|PRODUCT_ID|DATE_TIME"
                     r"|.*_CONFIGURATION_")

QUIET = 30          # seconds without a message after which a load is not on any more
KEEP_RUNS = 50
STATES = ("new", "added", "dismissed")
# What a user can add: the kinds of item it fits, and the label
TYPES = {
    "light": (DC, "Light"), "dimmable": (DC, "Dimmable light"), "switch": (DC, "Switch"),
    "fan": (DC, "Fan"), "status": (DC, "Status only, no control"),
    "shade": (DC, "Shade (2 loads)"), "awning": (DC, "Awning (2 loads)"), "vent": (DC, "Vent lid (2 loads)"),
    "lift": (DC, "Lift or other motor (2 loads)"), "speed_fan": (DC, "Fan with 2 speeds (2 loads)"),
    "switch_ac": (DC, "Switch with an AC load"),
    "ac_status": (AC, "AC load status"), "shade_controller": (SHADE, "Shade"), "lock": (LOCK, "Lock"),
    "input": (INPUT, "Input (door, switch)"), "reading": (None, "Sensor"),
}
MOTORS = {"shade": "shade", "awning": "awning", "vent": "damper", "lift": None}
PAIRS = {*MOTORS, "speed_fan", "switch_ac"}


def split_key(key):
    dgn, _, instance = key.partition("/")
    return dgn, int(instance or 0)


class Item:
    """One load, input or reading: what was seen of it."""

    SAVED = ("first", "last", "count", "source", "value", "level", "levels", "changes", "runs",
             "commands", "opposite", "fields")

    def __init__(self, key, now, saved=None):
        self.key = key
        self.dgn, self.instance = split_key(key)
        self.first = self.last = now
        self.count = self.changes = 0
        self.source = self.value = self.level = None
        self.levels = []            # the levels it was seen at, while on
        self.runs = []              # [start, end, time limit or None, direction or None]
        self.commands = {}          # name: [count, first, last, last data]
        self.opposite = {}          # loads that are switched off together with switching this one on
        self.fields = {}
        self.running = None
        self.raw = None
        for name in self.SAVED:
            if saved and name in saved:
                setattr(self, name, saved[name])

    def saved(self):
        return {name: getattr(self, name) for name in self.SAVED}

    def start(self, now, limit, direction=None):
        self.running = [now, None, limit, direction]

    def stop(self, now):
        if self.running and now >= self.running[0]:
            self.running[1] = now
            self.runs = (self.runs + [self.running])[-KEEP_RUNS:]
        self.running = None

    def lengths(self, direction=None):
        return [end - start for start, end, _, way in self.runs if direction in (None, way)]

    def sent_all_the_time(self):
        """The coach itself repeats a command for as long as the load is on."""
        return any(count >= 10 and (last - first) / (count - 1) < 30
                   for count, first, last, _ in self.commands.values())


# --- Guessing --------------------------------------------------------------

def overlap(a, b):
    return any(x[0] < y[1] and y[0] < x[1] for x in a.runs for y in b.runs)


def together(a, b):
    """How often both went on and off at the same moment."""
    return sum(any(abs(x[0] - y[0]) <= 1 and abs(x[1] - y[1]) <= 1.5 for y in b.runs) for x in a.runs)


def dimmed(item):
    return [level for level in item.levels if 0 < level < 100]


def seconds(value):
    return "{:.0f} s".format(value) if value >= 10 else "{:.1f} s".format(value)


def opposite_pair(a, b):
    """Two outputs of one motor or fan: (type, confidence, why), or None."""
    linked = str(b.instance) in a.opposite or str(a.instance) in b.opposite
    if not (linked or abs(a.instance - b.instance) == 1) or not a.runs or not b.runs:
        return None
    if dimmed(a) or dimmed(b) or overlap(a, b):
        return None
    ours, theirs = statistics.median(a.lengths()), statistics.median(b.lengths())
    short, long = sorted((ours, theirs))
    why = ["never on at the same time"]
    if linked:
        why.append("one is switched off when the other is switched on")
    if long > 120:
        # Changing the speed of a fan: one goes off as the other goes on
        handed = sum(abs(x[1] - y[0]) <= 2 or abs(y[1] - x[0]) <= 2 for x in a.runs for y in b.runs)
        return ("speed_fan", "medium", why + ["one took over from the other {} times".format(handed)]
                ) if handed >= 2 else None
    limited = all(run[2] and run[2] <= 240 for run in a.runs + b.runs)
    if short < 1.5:
        return None
    if not (limited or linked):
        # Two lights are also rarely switched at the same time, but not for the same time each time
        every = a.lengths() + b.lengths()
        if long > 60 or max(every) > 1.6 * min(every):
            return None
        # and someone who tries one light after the other does not go back and forth
        order = [which for _, which in sorted([(run[0], 0) for run in a.runs] + [(run[0], 1) for run in b.runs])]
        if sum(x != y for x, y in zip(order, order[1:])) < 3:
            return None
    why.append("on for about {} and {}".format(seconds(ours), seconds(theirs)))
    if limited:
        why.append("switched on with a time limit")
    sure = linked + limited + (min(len(a.runs), len(b.runs)) >= 2)
    kind = "lift" if long > 22 else "shade"
    return kind, ("low", "medium", "high", "high")[sure], why


class Guesser:
    """What each item probably is, judged by how it was switched."""

    def __init__(self, items, decisions):
        self.items, self.decisions = items, decisions
        self.taken = {}
        for key, decision in decisions.items():
            if decision.get("state") == "added":
                self.taken[key] = None
                if decision.get("partner"):
                    self.taken[decision["partner"]] = key
        self.loads = sorted((i for i in items.values() if i.dgn == DC and i.runs and i.key not in self.taken),
                            key=lambda i: i.instance)
        self.pairs = self.find_pairs()

    def find_pairs(self):
        found = []
        ac_loads = [i for i in self.items.values() if i.dgn == AC and i.runs and i.key not in self.taken]
        for index, a in enumerate(self.loads):
            for b in self.loads[index + 1:]:
                guess = opposite_pair(a, b)
                if guess:
                    found.append((a.key, b.key, *guess))
            for b in ac_loads:
                both = together(a, b)
                if both >= 2 and both >= 0.8 * max(len(a.runs), len(b.runs)):
                    found.append((a.key, b.key, "switch_ac", "high" if both >= 3 else "medium",
                                  ["went on and off together with AC load {}, {} times".format(b.instance, both)]))
        # The surest first. A load can only be in one pair
        order = ("high", "medium", "low")
        best = {}
        for pair in sorted(found, key=lambda p: order.index(p[3])):
            if pair[0] not in best and pair[1] not in best:
                best[pair[0]] = best[pair[1]] = pair
        return best

    def guess(self, item):
        """{type, confidence, why, partner}. A partner of an earlier item has part_of instead."""
        if item.key in self.pairs:
            a, b, kind, sure, why = self.pairs[item.key]
            if item.key == b:
                return {"part_of": a}
            return {"type": kind, "confidence": sure, "why": why, "partner": b}
        if self.taken.get(item.key):
            return {"part_of": self.taken[item.key]}
        kind, sure, why = self.single(item)
        return {"type": kind, "confidence": sure, "why": why}

    def single(self, item):
        if item.dgn in READINGS:
            return "reading", "high", ["standard RV-C message"]
        if item.dgn == SHADE:
            return ("shade_controller", "high", ["has its own shade controller"]) if item.runs else (
                "shade_controller", "low", ["a shade controller has this number, but nothing moved yet"])
        if item.dgn == LOCK:
            return "lock", "high", ["standard RV-C message"]
        if item.dgn == INPUT:
            return "input", "medium" if item.changes else "low", [
                "changed {} times".format(item.changes) if item.changes else "has not changed yet"]
        if item.dgn == AC:
            return "ac_status", "medium", ["an AC load, no matching 12 V load found"]
        if item.sent_all_the_time():
            return "status", "medium", ["the coach itself keeps switching it on"]
        levels = dimmed(item)
        if levels:
            text = ", ".join("{:g}%".format(level) for level in levels[:4])
            return "dimmable", "high" if len(levels) > 2 else "medium", ["seen at " + text]
        if len(item.runs) >= 2 and max(item.lengths()) <= 2:
            return "light", "low", ["only on for a moment so far: a light that was tried, or a latch or start button"]
        if item.runs or item.changes:
            return "light", "low", ["only on and off seen: could also be a pump, a fan or an outlet"]
        return "light", "low", ["has not been switched yet"]


# --- Watching --------------------------------------------------------------

class Tracker:
    """Remembers what each message says. Has no idea of the network or the page."""

    def __init__(self, now, saved=None):
        self.started = now
        self.items = {key: Item(key, now, data) for key, data in (saved or {}).items()}
        self.changed = set(self.items)      # what to show again
        self.unsaved = set()
        self.events = []                    # (time, key, level) of everything that was switched
        self.latest = {}                    # load: (time, switched on) of the last commands
        self.heard = None

    def feed(self, name, message, now):
        if SKIPPED.match(name):
            return
        if self.heard is None or now - self.heard > QUIET / 2:
            self.started = now              # after a gap, nothing is known about what happened in it
        self.heard = now
        instance = message.get("instance", 0)
        if not isinstance(instance, int) or (instance in (0, 255) and name in (DC, AC, SHADE, *COMMANDS)):
            return                          # 0 and 255 are all loads
        if name in COMMANDS:
            self.command(name, instance, message, now)
        elif "STATUS" in name:
            self.status(name, instance, message, now)

    def item(self, key, now):
        if key not in self.items:
            self.items[key] = Item(key, now)
            self.touch(key)
        return self.items[key]

    def touch(self, key):
        self.changed.add(key)
        self.unsaved.add(key)

    def command(self, name, instance, message, now):
        key = "{}/{}".format(COMMANDS[name], instance)
        if key not in self.items:
            return                          # nothing with this number answers
        item = self.items[key]
        entry = item.commands.setdefault(name, [0, now, now, None])
        entry[0], entry[2], entry[3] = entry[0] + 1, now, message.get("data")
        self.unsaved.add(key)
        if name != "DC_DIMMER_COMMAND_2":
            return
        code, level = message.get("command"), number(message.get("desired level"))
        on = code in (1, 2) or code == 0 and bool(level)
        off = code == 3 or code == 0 and level == 0
        if on or off:
            for other, (when, was_on) in self.latest.items():
                if other != instance and now - when <= 1 and was_on != on:
                    running, stopped = (instance, other) if on else (other, instance)
                    self.link(running, stopped)
            self.latest[instance] = (now, on)

    def link(self, on, off):
        item = self.items.get("{}/{}".format(DC, on))
        # A scene also switches some loads on and others off. A motor has one opposite
        if item and abs(on - off) <= 2:
            item.opposite[str(off)] = item.opposite.get(str(off), 0) + 1

    def status(self, name, instance, message, now):
        key = "{}/{}".format(name, instance)
        item = self.item(key, now)
        silent = now - (max(item.last, self.started) if item.count else self.started) > QUIET
        item.last, item.count = now, item.count + 1
        item.source = message.get("srcAD", item.source)
        data = message.get("data")
        if data is not None and data == item.raw and not silent:
            return
        item.raw = data
        if name in (DC, AC):
            level = number(message.get("operating status (brightness)" if name == DC else "operating status"))
            limit = number(message.get("delay/duration")) if name == DC else None
            self.level(item, level if level is None or level <= 100 else 0,
                       limit if limit and limit < 251 else None, silent, now)
        elif name == SHADE:
            active = [message.get(way + " status definition") == "active" for way in ("motor", "forward", "reverse")]
            way = ("forward" if active[1] else "reverse") if active[0] and (active[1] or active[2]) else None
            if way != (item.running or [None] * 4)[3]:
                item.stop(now)
                if way:
                    item.start(now, number(message.get("duration")), way)
                self.switched(item, way or "stopped", now)
            elif item.value is None:
                item.value = "stopped"
                self.touch(key)
        elif name in (LOCK, INPUT):
            value = message.get("lock status definition" if name == LOCK else "position definition")
            if value is None:
                value = message.get("lock status" if name == LOCK else "position")
            if value != item.value:
                first, item.value = item.value is None, value
                self.touch(key)
                if not first:
                    self.switched(item, value, now)
        else:
            self.reading(name, item, message)

    def level(self, item, level, limit, silent, now):
        """Loads mostly only report while they are on, and once when they go off."""
        if level is None or (level == item.level and not silent):
            return
        # The first message of a load that was silent so far tells that it went on
        known = item.level is not None or silent
        was_on, item.level, item.value = bool(item.level) and not silent, level, level
        if level and level not in item.levels:
            item.levels = sorted(item.levels + [level])[-20:]
        if level and not was_on and known:
            item.start(now, limit)
        elif not level:
            item.stop(now)
        if known and (level or was_on):
            self.switched(item, level, now)
        else:
            self.touch(item.key)

    def switched(self, item, value, now):
        item.value = value
        item.changes += 1
        self.events.append((now, item.key, value))
        self.touch(item.key)

    def reading(self, name, item, message):
        fields = {key: value for key, value in message.items()
                  if key not in ("dgn", "data", "name", "instance", "srcAD", "timestamp")
                  and key + " definition" not in message and value not in ("n/a", None)}
        value = None
        if name in READINGS:
            _, field, kind, _, more = READINGS[name]
            source = dict({"field": field, "round": 2}, **more)
            value = rvc2ha.read_value(source, message) if kind else message.get(field)
            value = None if value == "n/a" else value
        if name not in READINGS and fields != item.fields or value != item.value:
            item.value, item.fields = value, {} if name in READINGS else fields
            self.touch(item.key)

    def poll(self, now):
        """A load that is not heard any more is off, even if it never said so."""
        if self.heard is None or now - self.heard > QUIET / 2:
            return                          # nothing is heard at all, so this says nothing
        for item in self.items.values():
            if item.dgn in (DC, AC) and item.level and now - max(item.last, self.started) > QUIET:
                item.level = item.value = 0
                item.stop(item.last)
                item.changes += 1
                self.events.append((now, item.key, 0))
                self.touch(item.key)


# --- What the coach file already has ---------------------------------------

class Known:
    """Tells which items the present coach file uses."""

    def __init__(self, config):
        self.config = config or {}
        self.keys, self.all = set(), set()
        if not config:
            return
        for _, loads in rvc2ha.load_users(config):
            self.add(DC, loads)
        for section in ("lights", "switches", "fans"):
            self.add(DC, config.get(section, {}))
        self.add(AC, [i["ac_load"] for i in config.get("switches", {}).values() if "ac_load" in i])
        self.add(SHADE, config.get("shades", {}).get("instances") or {})
        self.add(LOCK, [n for lock, i in config.get("locks", {}).items() for n in i.get("instances", [lock])])
        self.add(INPUT, [i["input"] for i in config.get("auto_off", []) if "input" in i])
        for zone in config.get("climate", []):
            self.add("THERMOSTAT_STATUS_1", [zone["thermostat"]])
            self.add("AIR_CONDITIONER_STATUS", [zone[k] for k in ("air_conditioner",) if k in zone])
            self.add("THERMOSTAT_AMBIENT_STATUS", [zone[k] for k in ("ambient",) if k in zone])
        for rule in config.get("status", []):
            if rule["dgn"] == INPUT:
                continue                    # often a rule for all of them, but only some are shown
            if "instances" in rule:
                self.add(rule["dgn"], rule["instances"])
            else:
                self.all.add(rule["dgn"])
        load_topic = re.escape(config.get("loads", {}).get("topic", "")).replace(r"\{instance\}", r"(\d+)")
        for group in config.get("entities", []):
            for words in group.get("repeat", [{}]):
                for item in group["list"]:
                    topic = str(rvc2ha.Discovery.fill(item, words).get("topic", ""))
                    for dgn, pattern in ((DC, load_topic), (INPUT, INPUT + r"/(\d+)")):
                        match = re.fullmatch(pattern, topic) if pattern else None
                        if match:
                            self.add(dgn, [int(match[1])])

    def add(self, dgn, instances):
        self.keys.update("{}/{}".format(dgn, instance) for instance in instances)

    def __contains__(self, key):
        return key in self.keys or split_key(key)[0] in self.all


# --- The coach file --------------------------------------------------------

def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "item"


class CoachFile:
    """Makes the sections of a coach file from what the user added."""

    def __init__(self, items, decisions, base=None):
        self.items, self.base, self.config = items, base or {}, {}
        for key, decision in sorted(decisions.items(), key=lambda pair: (split_key(pair[0]))):
            if decision.get("state") == "added":
                self.add(key, decision)

    def section(self, name, empty):
        return self.config.setdefault(name, empty)

    def rule(self, rule):
        if rule["dgn"] in {r["dgn"] for r in self.base.get("status", []) if "instances" not in r}:
            return
        rules = self.section("status", [])
        if rule not in rules:
            rules.append(rule)

    def entity(self, entity):
        groups = self.section("entities", [])
        if not groups:
            groups.append({"list": []})
        groups[0]["list"].append(entity)

    def add(self, key, decision):
        dgn, instance = split_key(key)
        kind, name = decision["type"], decision["name"]
        item = {"name": name}
        if decision.get("room"):
            item["device"] = decision["room"]
        own = "found-{}-{}".format(slug(SWITCHED.get(dgn, dgn)), instance)
        named = dict(item, id=own, unique_id="rvc-" + own)
        partner = split_key(decision["partner"])[1] if decision.get("partner") else None
        if dgn == DC:
            self.section("loads", {"dgn": DC, "topic": DC + "/{instance}"})
        if kind in ("light", "dimmable"):
            self.section("lights", {})[instance] = dict(named, **{"dimmable": True} if kind == "dimmable" else {})
        elif kind == "switch":
            self.section("switches", {})[instance] = named
        elif kind == "switch_ac":
            self.section("switches", {})[instance] = dict(named, ac_load=partner)
        elif kind == "fan":
            self.section("fans", {})[instance] = named
        elif kind == "status":
            topic = self.base.get("loads", {}).get("topic", DC + "/{instance}").format(instance=instance)
            self.entity(dict(named, component="binary_sensor", topic=topic, extra={
                "value_template": "{{ 'ON' if value | float(0) > 0 else 'OFF' }}"}))
        elif kind == "speed_fan":
            self.section("speed_fans", []).append(dict(named, topic="FAN/{}".format(instance), speeds={
                instance: 2 if decision.get("swap") else 1, partner: 1 if decision.get("swap") else 2}))
        elif kind in MOTORS:
            first, second = (partner, instance) if decision.get("swap") else (instance, partner)
            cover = dict(named, topic="COVER/{}".format(instance), open=first, close=second,
                         travel={"open": self.travel(first), "close": self.travel(second)},
                         estimate=True, optimistic=True)
            if MOTORS[kind]:
                cover["class"] = MOTORS[kind]
            self.section("covers", []).append(cover)
        elif kind == "shade_controller":
            seen = self.items[key]
            ways = {way: seen.lengths(direction) for way, direction in (("open", "forward"), ("close", "reverse"))}
            travel = {way: round(max(runs), 1) if runs and max(runs) >= 1 else 30 for way, runs in ways.items()}
            shades = self.section("shades", {"topic": self.base.get("shades", {}).get(
                "topic", "WINDOW_SHADE/{instance}"), "instances": {}})
            shades["instances"][instance] = dict(named, travel=travel, estimate=True, optimistic=True)
        elif kind == "lock":
            self.rule({"dgn": LOCK, "topic": "LOCK/{instance}", "event": True, "value": {
                "field": "lock status definition", "map": {"locked": "LOCKED", "unlocked": "UNLOCKED"}}})
            self.section("locks", {})[instance] = named
        elif kind == "input":
            self.rule({"dgn": INPUT, "topic": INPUT + "/{instance}", "fields": {"position": "position"}})
            self.entity(dict(named, component="binary_sensor", topic="{}/{}".format(INPUT, instance),
                             field="position", extra={"payload_on": "1", "payload_off": "0"}))
        elif kind == "ac_status":
            self.numbered_rule(AC, "AC_LOAD/{instance}", {"field": "operating status", "map": {100: "on"},
                                                          "default": "off"}, instance)
            self.entity(dict(named, component="binary_sensor", topic="AC_LOAD/{}".format(instance),
                             extra={"payload_on": "on", "payload_off": "off"}))
        elif kind == "reading":
            _, field, unit, topic, more = READINGS[dgn]
            self.numbered_rule(dgn, topic, dict(more, field=field) if more else field, instance,
                               DEADBAND.get(unit), has_instance="{instance}" in topic)
            self.entity(dict(named, component="sensor", topic=topic.format(instance=instance),
                             **{"kind": unit} if unit else {}))

    def travel(self, load):
        """Seconds from one end to the other: the longest time that this direction ran."""
        item = self.items.get("{}/{}".format(DC, load))
        longest = max(item.lengths(), default=0) if item else 0
        return round(longest, 1) if longest >= 1 else 30

    def numbered_rule(self, dgn, topic, value, instance, deadband=None, has_instance=True):
        """One rule for all instances of a message that were added."""
        rules = self.section("status", [])
        rule = next((r for r in rules if r["dgn"] == dgn), None)
        if rule is None:
            rule = {"dgn": dgn, "topic": topic, "value": value}
            if has_instance:
                rule["instances"] = []
            if deadband:
                rule["deadband"] = deadband
            rules.append(rule)
        if has_instance:
            rule["instances"].append(instance)

    def whole(self, name="My coach"):
        """The complete file: the present one with the additions, or a new one."""
        if not self.base:
            return dict({"version": 1, "name": name, "base": "CP", "refresh": 30, "timeout": 60}, **self.config,
                        discovery={"node": "rvc2ha", "main_device": {"identifiers": "rvc2ha", "name": name}})
        whole = json_copy(self.base)
        for section, added in self.config.items():
            if section == "shades" and section in whole:
                if whole[section].get("instances") is not None:
                    whole[section]["instances"].update(added["instances"])
            elif section == "loads" and section in whole:
                continue
            elif isinstance(added, list):
                whole[section] = whole.get(section, []) + added
            elif section in whole:
                whole[section].update(added)
            else:
                whole[section] = added
        return whole

    @staticmethod
    def check_topics(config):
        """Two covers with one topic would show each other's state."""
        topics = [cover["topic"] for cover in config.get("covers", [])]
        shades = config.get("shades", {})
        topics += [shades["topic"].format(instance=shade) for shade in shades.get("instances") or {}]
        for topic in topics:
            if topics.count(topic) > 1:
                raise rvc2ha.ConfigError("the topic {} is used by two covers. Give one of them another topic"
                                         .format(topic))

    def preview(self, name="My coach"):
        """{yaml, error, entities}: what to put in the coach file, and whether rvc2ha.py accepts it."""
        whole = self.whole(name)
        shown = dict(self.config) if self.base else whole
        if self.base and "loads" in self.base:
            shown.pop("loads", None)
        result = {"yaml": to_yaml(shown) if shown else "", "additions": bool(self.base), "error": None, "entities": 0}
        try:
            rvc2ha.check_config(whole)
            self.check_topics(whole)
            if "discovery" in whole:
                result["entities"] = len(rvc2ha.Discovery(whole).entities())
        except (rvc2ha.ConfigError, KeyError, TypeError, ValueError) as error:
            result["error"] = str(error)
        return result


def json_copy(value):
    """A copy without shared parts. Unlike JSON, it keeps the numbers of loads."""
    if isinstance(value, dict):
        return {key: json_copy(item) for key, item in value.items()}
    return [json_copy(item) for item in value] if isinstance(value, list) else value


def to_yaml(value):
    from ruamel.yaml import YAML
    yaml = YAML()
    yaml.indent(mapping=2, sequence=4, offset=2)
    yaml.width = 110
    stream = io.StringIO()
    yaml.dump(json_copy(value), stream)
    return stream.getvalue()


# --- Database --------------------------------------------------------------

class Store:
    """What was found, and what the user decided. Summaries only, to spare an SD card."""

    def __init__(self, path):
        self.db = sqlite3.connect(path)
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS items (key TEXT PRIMARY KEY, data TEXT NOT NULL)")
            self.db.execute("CREATE TABLE IF NOT EXISTS decisions (key TEXT PRIMARY KEY, data TEXT NOT NULL)")
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise ValueError("the database was made by a newer version")
            self.db.execute("PRAGMA user_version = 1")

    def load(self, table):
        assert table in ("items", "decisions")
        return {key: json.loads(data) for key, data in self.db.execute("SELECT key, data FROM " + table)}

    def save_items(self, items):
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO items VALUES (?, ?)",
                                [(item.key, json.dumps(item.saved())) for item in items])

    def save_decision(self, key, decision):
        with self.db:
            if decision is None:
                self.db.execute("DELETE FROM decisions WHERE key = ?", (key,))
            else:
                self.db.execute("INSERT OR REPLACE INTO decisions VALUES (?, ?)", (key, json.dumps(decision)))

    def close(self):
        self.db.close()


# --- Putting it together ---------------------------------------------------

class DecisionError(Exception):
    pass


class Finder:
    """Everything the web page shows and does, without the web."""

    SAVE_EVERY = 60

    def __init__(self, store, now, config=None):
        self.store = store
        self.tracker = Tracker(now, store.load("items"))
        self.decisions = store.load("decisions")
        self.config = config
        self.known = Known(config)
        self.shown = {}
        self.saved_at = now

    def decide(self, key, wish):
        """Add, dismiss or put back an item. Raises DecisionError for a mistake."""
        item = self.tracker.items.get(key) if isinstance(key, str) else None
        state = wish.get("state")
        if item is None or state not in STATES:
            raise DecisionError("Unknown item")
        if state == "new":
            decision = None
        elif state == "dismissed":
            decision = {"state": state}
        else:
            decision = self.added(item, wish)
        # Save first: when that fails, nothing has changed
        self.store.save_decision(key, decision)
        self.decisions.pop(key, None)
        if decision:
            self.decisions[key] = decision

    def added(self, item, wish):
        kind, name, room = wish.get("type"), wish.get("name"), wish.get("room") or ""
        if not isinstance(name, str) or not name.strip():
            raise DecisionError("Give it a name")
        if not isinstance(room, str) or len(name) > 60 or len(room) > 60:
            raise DecisionError("The name is too long")
        fits = TYPES[kind][0] if isinstance(kind, str) and kind in TYPES else ""
        if fits != item.dgn and not (kind == "reading" and item.dgn in READINGS):
            raise DecisionError("This type does not fit")
        if item.key in self.known:
            raise DecisionError("The coach file already has this one")
        decision = {"state": "added", "type": kind, "name": name.strip(), "room": room.strip()}
        used = {k for key, d in self.decisions.items() if key != item.key and d["state"] == "added"
                for k in (key, d.get("partner"))}
        if item.key in used:
            raise DecisionError("It is already part of another one")
        if kind in PAIRS:
            partner = wish.get("partner")
            other = self.tracker.items.get(partner) if isinstance(partner, str) else None
            if other is None or other is item or other.dgn != (AC if kind == "switch_ac" else DC):
                raise DecisionError("Choose the second load")
            if partner in used or partner in self.known:
                raise DecisionError("The second load is already used")
            decision.update(partner=partner, swap=bool(wish.get("swap")))
        return decision

    def group(self, item, guess):
        decision = self.decisions.get(item.key)
        if decision:
            return decision["state"]
        if item.key in self.known:
            return "known"
        if "part_of" in guess:
            return "part"
        if item.dgn not in SWITCHED and item.dgn not in READINGS:
            return "other"
        if item.value is None or (item.dgn == AC and not item.changes and not item.level) \
                or (item.dgn == SHADE and not item.runs and item.sent_all_the_time()):
            return "nodata"
        return "new"

    def view(self, item, guess):
        label = SWITCHED.get(item.dgn) or (READINGS[item.dgn][0] if item.dgn in READINGS else item.dgn)
        lengths = item.lengths()
        return {"key": item.key, "label": label, "instance": item.instance, "message": item.dgn,
                "source": item.source, "value": item.value, "fields": item.fields,
                "unit": READINGS[item.dgn][2] if item.dgn in READINGS else None,
                "changes": item.changes, "runs": len(lengths), "first": item.first,
                "length": round(statistics.median(lengths), 1) if lengths else None,
                "command": next(({"name": name, "data": entry[3]} for name, entry in item.commands.items()), None),
                "group": self.group(item, guess), "guess": guess, "decision": self.decisions.get(item.key)}

    def news(self, everything=False):
        """The items that look different from the last time this was called."""
        changed, self.tracker.changed = self.tracker.changed, set()
        if not changed and not everything:
            return []
        guesser = Guesser(self.tracker.items, self.decisions)
        result = []
        for key, item in self.tracker.items.items():
            view = self.view(item, guesser.guess(item))
            if everything or self.shown.get(key) != view:
                result.append(view)
            self.shown[key] = view
        return result

    def refresh(self):
        """Look at all items again, after a decision."""
        self.tracker.changed.update(self.tracker.items)

    def take_events(self):
        events, self.tracker.events = self.tracker.events, []
        return [{"at": at, "key": key, "value": value} for at, key, value in events]

    def preview(self, name="My coach"):
        return CoachFile(self.tracker.items, self.decisions, self.config).preview(name)

    def poll(self, now):
        self.tracker.poll(now)
        if not 0 <= now - self.saved_at < self.SAVE_EVERY:
            self.save(now)

    def save(self, now):
        keys, self.tracker.unsaved = self.tracker.unsaved, set()
        self.saved_at = now
        try:
            self.store.save_items([self.tracker.items[key] for key in keys])
        except sqlite3.Error as error:
            self.tracker.unsaved |= keys        # try again later
            log("Could not save: {}".format(error))


def read_log(lines, topic="RVC"):
    """(time, name, message) from a log of mosquitto_sub -v with the time in the messages, or before the topic."""
    for line in lines:
        match = re.match(r"(?:(\d+\.\d+) )?" + re.escape(topic) + r"/([^/ ]+)\S* (\{.*\})\s*$", line)
        if not match:
            continue
        try:
            message = json.loads(match[3])
            when = float(match[1] or message.get("timestamp") or message.get("pktepoch"))
        except (TypeError, ValueError):
            continue
        yield when, match[2], message


# --- Web page --------------------------------------------------------------

SESSION, SESSION_TIME = "rvcdiscover", 30 * 86400
HEADERS = {"Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
           "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-cache"}
FILES = {"/": "index.html", "/app.js": "app.js", "/style.css": "style.css"}


class Web:
    """Shows the finder to browsers. The page can only do what `handle` offers."""

    def __init__(self, finder, clock, password=None, pages=None, status=None):
        self.finder, self.clock, self.password = finder, clock, password
        self.pages = pathlib.Path(pages or HERE.parent / "share" / "rvcdiscover")
        self.status = status or (lambda: {})
        self.sessions = {}
        self.sockets = set()
        self.told = None            # the last status that was sent
        self.login_lock = asyncio.Lock()

    def app(self):
        from aiohttp import web

        @web.middleware
        async def guard(request, handler):
            if not self.own_host(request):
                raise web.HTTPForbidden(text="Unknown host name")
            response = await handler(request)
            if not response.prepared:
                response.headers.update(HEADERS)
            return response

        app = web.Application(middlewares=[guard], client_max_size=10000)
        for path in FILES:
            app.router.add_get(path, self.page)
        app.router.add_post("/login", self.login)
        app.router.add_get("/ws", self.socket)
        return app

    def own_host(self, request):
        """Without a password, a web site must not reach the page through a name of its own."""
        host = request.host.rsplit(":", 1)[0] if not request.host.endswith("]") else request.host
        return self.password is not None or host in ("localhost", "127.0.0.1", "[::1]")

    def allowed(self, request):
        if self.password is None:
            return True
        return self.sessions.get(request.cookies.get(SESSION, ""), 0) > time.monotonic()

    async def page(self, request):
        from aiohttp import web
        return web.FileResponse(self.pages / FILES[request.path], headers=HEADERS)

    async def login(self, request):
        from aiohttp import web
        given = (await request.post()).get("password", "")
        async with self.login_lock:         # one guess at a time, and a wrong one takes a second
            right = self.password is not None and isinstance(given, str) and hmac.compare_digest(
                given.encode(), self.password.encode())
            if not right:
                await asyncio.sleep(1)
                return web.Response(status=403, text="Wrong password")
        now = time.monotonic()
        self.sessions = {token: until for token, until in self.sessions.items() if until > now}
        token = secrets.token_urlsafe(32)
        self.sessions[token] = now + SESSION_TIME
        response = web.Response(text="OK")
        response.set_cookie(SESSION, token, max_age=SESSION_TIME, httponly=True, samesite="Strict")
        return response

    async def socket(self, request):
        from aiohttp import WSMsgType, web
        origin = request.headers.get("Origin", "")
        if origin.partition("://")[2] != request.host:
            raise web.HTTPForbidden(text="Wrong origin")
        if not self.allowed(request):
            raise web.HTTPUnauthorized(text="Password needed")
        socket = web.WebSocketResponse(heartbeat=30, max_msg_size=10000)
        await socket.prepare(request)
        await self.broadcast()              # so that the others miss nothing of what is sent here
        await socket.send_json({"items": self.finder.news(everything=True), "types": {
            kind: {"message": message, "label": label, "pair": kind in PAIRS}
            for kind, (message, label) in TYPES.items()}, "status": self.status(),
            "config": bool(self.finder.config)})
        self.sockets.add(socket)
        try:
            async for message in socket:
                if message.type == WSMsgType.TEXT:
                    await socket.send_json(self.handle(message.data))
                    await self.broadcast()
        finally:
            self.sockets.discard(socket)
        return socket

    def handle(self, text):
        """Answer one request of the page."""
        number_ = None
        try:
            wish = json.loads(text)
            number_ = wish.get("id")
            if wish.get("do") == "decide":
                self.finder.decide(wish.get("key"), wish)
                self.finder.refresh()
                return {"id": number_, "ok": True}
            if wish.get("do") == "preview":
                name = wish.get("name")
                return {"id": number_, "ok": True,
                        "preview": self.finder.preview(name[:60] if isinstance(name, str) and name else "My coach")}
            raise DecisionError("Unknown request")
        except (DecisionError, AttributeError, ValueError) as error:
            return {"id": number_, "ok": False, "error": str(error)}
        except sqlite3.Error as error:
            log("Could not save: {}".format(error))
            return {"id": number_, "ok": False, "error": "Could not save this"}

    async def broadcast(self):
        """Send what is new to every open page."""
        items, events = self.finder.news(), self.finder.take_events()
        status = self.status()
        if not self.sockets or not items and not events and status == self.told:
            return
        self.told = status
        message = json.dumps({"items": items, "events": events, "status": status})

        async def send(socket):
            try:
                await asyncio.wait_for(socket.send_str(message), 5)
            except (asyncio.TimeoutError, ConnectionError, RuntimeError):
                self.sockets.discard(socket)
                await socket.close()
        await asyncio.gather(*(send(socket) for socket in list(self.sockets)))

    async def run(self, every=0.5):
        while True:
            await asyncio.sleep(every)
            self.finder.poll(self.clock())
            await self.broadcast()


# --- MQTT ------------------------------------------------------------------

class Listener:
    """Gets the messages of rvc2mqtt.py. It has no function to publish."""

    def __init__(self, client, topic, deliver):
        self.client, self.topic, self.deliver = client, topic, deliver
        self.connected = False
        client.on_connect, client.on_disconnect = self.on_connect, self.on_disconnect
        client.on_message = self.on_message

    def on_connect(self, client, userdata, flags, reason, properties=None):
        self.connected = reason == 0
        if self.connected:
            client.subscribe(self.topic + "/#")
        log("Connected to the broker" if self.connected else "The broker refused: {}".format(reason))

    def on_disconnect(self, *_):
        self.connected = False
        log("Lost the connection to the broker")

    def on_message(self, client, userdata, msg):
        if msg.retain:
            return
        name = msg.topic[len(self.topic) + 1:].split("/")[0]
        if name == "transmit" or SKIPPED.match(name):
            return
        try:
            message = json.loads(msg.payload)
        except ValueError:
            return
        if isinstance(message, dict):
            self.deliver(name, message)


def make_clock():
    """The time of day, but without jumps when the clock is set."""
    offset = time.time() - time.monotonic()
    return lambda: time.monotonic() + offset


async def serve(args, config, password):
    from aiohttp import web
    clock = make_clock()
    store = Store(args.database)
    finder = Finder(store, clock(), config)
    loop = asyncio.get_running_loop()
    count = [0, 0, clock()]         # messages, the same a moment ago, and when that was
    rate = [0.0]

    def receive(name, message):
        count[0] += 1
        try:
            finder.tracker.feed(name, message, clock())
        except (TypeError, ValueError, KeyError) as error:      # one odd message must not stop it
            log("Skipped a {} message: {!r}".format(name, error))

    client = rvc2ha.create_client(args.rvc_username, os.environ.get("RVCDISCOVER_RVC_PASSWORD"), args.rvc_cafile)
    listener = Listener(client, args.topic, lambda name, message: loop.call_soon_threadsafe(receive, name, message))

    def status():
        now = clock()
        if now - count[2] >= 5:
            rate[0], count[1], count[2] = (count[0] - count[1]) / (now - count[2]), count[0], now
        heard = finder.tracker.heard
        return {"broker": listener.connected, "coach": heard is not None and now - heard < 15,
                "rate": round(rate[0]), "password": password is not None}

    page = Web(finder, clock, password, args.pages, status)
    runner = web.AppRunner(page.app(), access_log=None)
    await runner.setup()
    host, port = args.listen
    stop = asyncio.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(name, stop.set)
    task = None
    try:
        await web.TCPSite(runner, host, port).start()
        log("The page is at http://{}:{}/".format("localhost" if host == "127.0.0.1" else host, port))
        client.connect_async(*rvc2ha.host_port(args.rvc_broker, 8883 if args.rvc_cafile else 1883))
        client.loop_start()
        task = asyncio.create_task(page.run())
        stopped = asyncio.create_task(stop.wait())
        await asyncio.wait({task, stopped}, return_when=asyncio.FIRST_COMPLETED)
        if task.done():
            task.result()           # show why it ended
    finally:
        client.disconnect()
        client.loop_stop()
        if task:
            task.cancel()
        for socket in list(page.sockets):
            await socket.close()
        await runner.cleanup()
        finder.save(clock())
        store.close()


def replay(args, config):
    """Put a recording into the database, as if it was heard live."""
    store, finder, count = Store(args.database), None, 0
    with open(args.replay, encoding="utf-8", errors="replace") as lines:
        for when, name, message in read_log(lines, args.topic):
            if finder is None:
                finder, polled = Finder(store, when, config), when
            finder.tracker.feed(name, message, when)
            count += 1
            if when - polled >= 1:
                finder.tracker.poll(when)
                polled = when
    if finder is None:
        log("{}: no messages found".format(args.replay))
        return 1
    finder.save(when)
    log("{} messages, {} items".format(count, len(finder.tracker.items)))
    for view in sorted(finder.news(everything=True), key=lambda v: (v["group"], v["message"], v["instance"])):
        if view["group"] == "new":
            guess = view["guess"]
            print("{} {}: {} ({}): {}".format(view["label"], view["instance"], TYPES[guess["type"]][1],
                                              guess["confidence"], "; ".join(guess["why"])))
    store.close()
    return 0


def listen_address(text):
    host, _, port = text.rpartition(":")
    try:
        return host or "127.0.0.1", int(port)
    except ValueError:
        raise argparse.ArgumentTypeError("use HOST:PORT") from None


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("-r", "--rvc-broker", default="localhost", metavar="HOST[:PORT]",
                        help="Broker that rvc2mqtt.py publishes to")
    parser.add_argument("-t", "--topic", default="RVC", help="Topic prefix of rvc2mqtt.py")
    parser.add_argument("--rvc-username", help="The password is read from RVCDISCOVER_RVC_PASSWORD")
    parser.add_argument("--rvc-cafile", help="CA certificate file. Turns on TLS")
    parser.add_argument("-c", "--config", metavar="FILE",
                        help="The present coach file, if any. What it has is not offered again. It is only read")
    parser.add_argument("-d", "--database", default="rvcdiscover.db", metavar="FILE",
                        help="Where to remember what was found (default: %(default)s)")
    parser.add_argument("-l", "--listen", type=listen_address, default=("127.0.0.1", 8090), metavar="HOST:PORT",
                        help="Address of the web page (default: 127.0.0.1:8090, this computer only). For other "
                        "addresses, set a password in RVCDISCOVER_PASSWORD")
    parser.add_argument("--replay", metavar="FILE", help="Read a log of 'mosquitto_sub -v' into the database, "
                        "print the guesses and exit")
    parser.add_argument("--pages", help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    password = os.environ.get("RVCDISCOVER_PASSWORD") or None
    if args.listen[0] not in ("127.0.0.1", "localhost", "::1") and (password is None or len(password) < 8):
        log("Set RVCDISCOVER_PASSWORD, with at least 8 characters, to show the page to other computers")
        return 2
    try:
        config = rvc2ha.load_config(args.config) if args.config else None
    except Exception as error:      # YAML errors have many types
        log("{}: {}".format(args.config, error))
        return 2
    try:
        if args.replay:
            return replay(args, config)
        asyncio.run(serve(args, config, password))
    except (OSError, sqlite3.Error, ValueError) as error:
        log(str(error))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
