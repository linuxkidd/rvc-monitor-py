import asyncio
import difflib
import importlib.util
import json
import random
import re

import pytest
from conftest import ROOT, rvc2mqtt
from ruamel.yaml import YAML

module_spec = importlib.util.spec_from_file_location("rvcdiscover", ROOT / "usr" / "bin" / "rvcdiscover.py")
rvcdiscover = importlib.util.module_from_spec(module_spec)
module_spec.loader.exec_module(rvcdiscover)
rvc2ha = rvcdiscover.rvc2ha

TIFFIN = ROOT / "etc" / "rvc" / "coaches" / "tiffin-allegro-bus-2018-45opp.yml"
DC, AC, SHADE = rvcdiscover.DC, rvcdiscover.AC, rvcdiscover.SHADE


class Coach:
    """A coach that reports like the real one: loads only while they are on, and once when they go off."""

    def __init__(self, spec, store=None, config=None, now=1000000.0, text=None):
        self.now = now
        self.decoder = rvc2mqtt.Decoder(spec)
        self.store = store or rvcdiscover.Store(":memory:")
        self.finder = rvcdiscover.Finder(self.store, now, config, text)
        self.on, self.ac_on = {}, {}
        self.wait(40)       # what is on when the program starts is no news

    def can(self, dgn, data):
        message = json.loads(json.dumps(dict(self.decoder.decode(dgn, bytes.fromhex(data)), srcAD="8D")))
        self.finder.feed(message["name"], message, self.now)

    def wait(self, seconds):
        for _ in range(int(seconds * 2)):
            self.now += 0.5
            if self.now % 1 == 0:
                self.can("1FFB7", "001414FFFFFFFFFF")
                for load, level in self.ac_on.items():
                    self.ac(load, level)
                for load, (level, limit) in self.on.items():
                    self.report(load, level, limit)
            self.finder.poll(self.now)

    def report(self, load, level, limit=255):
        self.can("1FEDA", "{:02X}7C{:02X}FC{:02X}0104FF".format(load, int(level * 2), limit))

    def load(self, load, level, limit=255):
        self.on[load] = (level, limit)
        self.report(load, level, limit)
        if not level:
            del self.on[load]

    def ac(self, load, level):
        self.ac_on[load] = level        # these always report
        self.can("1FFBF", "{:02X}FF{:02X}80000CFFFF".format(load, level * 2))

    def run(self, load, seconds, limit=255):
        self.load(load, 100, limit)
        self.wait(seconds)
        self.load(load, 0)

    def command(self, load, level, code, duration=255):
        self.can("1FEDB", "{:02X}FF{:02X}{:02X}{:02X}00FFFF".format(load, level * 2, code, duration))

    def motor(self, up, down, seconds, limit):
        """As the switches of the coach do it: the other direction off, then this one on."""
        self.command(down, 0, 3)
        self.command(up, 100, 1, limit)
        self.run(up, seconds, limit)
        self.wait(5)

    def guess(self, load, dgn=DC):
        items = self.finder.tracker.items
        return rvcdiscover.Guesser(items, self.finder.decisions).guess(items["{}/{}".format(dgn, load)])

    def view(self, key):
        return next(v for v in self.finder.news(everything=True) if v["key"] == key)

    def add(self, key, kind, name="Thing", **more):
        self.finder.decide(key, dict(more, state="added", type=kind, name=name))


@pytest.fixture
def coach(spec):
    return Coach(spec)


# Guessing

def test_motor_is_found_as_one_item(coach):
    for _ in range(2):
        coach.motor(41, 42, 28, 30)
        coach.motor(42, 41, 26, 30)
    guess = coach.guess(41)
    assert (guess["type"], guess["confidence"], guess["partner"]) == ("lift", "high", DC + "/42")
    assert coach.guess(42) == {"part_of": DC + "/41"}
    assert coach.view(DC + "/42")["group"] == "part"


def test_motor_without_visible_commands(coach):
    for load, seconds in ((26, 9), (27, 10), (26, 9.5), (27, 10)):
        coach.run(load, seconds)
        coach.wait(10)
    assert coach.guess(26)["type"] == "shade" and coach.guess(26)["confidence"] == "medium"


def test_one_direction_is_not_a_motor_yet(coach):
    coach.motor(41, 42, 28, 30)
    assert "partner" not in coach.guess(41)


def test_load_that_needs_an_ac_load(coach):
    for _ in range(3):
        coach.load(129, 100)
        coach.ac(210, 100)
        coach.wait(300)
        coach.load(129, 0)
        coach.ac(210, 0)
        coach.wait(60)
    guess = coach.guess(129)
    assert (guess["type"], guess["confidence"], guess["partner"]) == ("switch_ac", "high", AC + "/210")
    assert coach.guess(210, AC) == {"part_of": DC + "/129"}


def test_fan_with_two_speeds(coach):
    for _ in range(2):
        coach.run(35, 600)
        coach.run(36, 900)
        coach.wait(60)
    assert coach.guess(35)["type"] == "speed_fan" and coach.guess(35)["partner"] == DC + "/36"


def test_dimmer(coach):
    for level in (20, 45, 80, 100):
        coach.load(1, level)
        coach.wait(3)
    assert (coach.guess(1)["type"], coach.guess(1)["confidence"]) == ("dimmable", "high")


def test_lights_tried_one_after_the_other_are_not_a_motor(coach):
    """Seen on the real coach, with loads 23 and 24."""
    for load, seconds in ((23, 2.5), (23, 2.5), (24, 2), (24, 2)):
        coach.run(load, seconds)
        coach.wait(3)
    assert "partner" not in coach.guess(23) and "part_of" not in coach.guess(24)


def test_lights_next_to_each_other_are_not_a_motor(coach):
    """Used one after the other, for very different times, or at the same time."""
    coach.run(15, 40)
    coach.wait(20)
    coach.run(16, 600)
    coach.run(13, 60)
    coach.load(12, 100)
    coach.load(11, 100)
    coach.wait(30)
    coach.load(12, 0)
    coach.load(11, 0)
    for load in (11, 12, 13, 15, 16):
        assert (coach.guess(load)["type"], coach.guess(load)["confidence"]) == ("light", "low")


def test_load_that_the_coach_keeps_on(coach):
    for _ in range(12):
        coach.load(47, 100)
        coach.command(47, 100, 1)
        coach.wait(5)
    assert coach.guess(47)["type"] == "status"


def test_shade_controller(coach):
    coach.can("1FEDE", "0500000000FFFFFF")
    assert coach.view(SHADE + "/5")["guess"]["confidence"] == "low"
    for data, seconds in (("05FFC8141EFFFFFF", 7), ("0500000000FFFFFF", 3), ("05FFC8441EFFFFFF", 6), ("0500000000FFFFFF", 3)):
        coach.can("1FEDE", data)
        coach.wait(seconds)
    item = coach.finder.tracker.items[SHADE + "/5"]
    ways = {run[3] for run in item.runs}
    assert ways == {"forward", "reverse"} and coach.guess(5, SHADE)["confidence"] == "high"


def test_loads_of_the_tiffin_are_guessed_right(spec):
    """Use every load of a finished coach file, with its real run times, in a random order."""
    config = rvc2ha.load_config(TIFFIN)
    coach, chance = Coach(spec), random.Random(1)
    pairs, jobs = {}, []
    for cover in config["covers"]:
        travel = cover["travel"] if isinstance(cover["travel"], dict) else dict.fromkeys(("open", "close"), cover["travel"])
        limit = int(rvc2ha.run_time(cover))
        pairs[cover["open"]] = cover["close"]
        jobs += [(coach.motor, a, b, round(seconds), limit) for a, b, seconds in (
            (cover["open"], cover["close"], travel["open"]), (cover["close"], cover["open"], travel["close"]))] * 2
    lights = [n for section in ("lights", "fans") for n in config[section]]
    jobs += [(coach.run, load, chance.randint(20, 500)) for load in lights for _ in range(3)]
    chance.shuffle(jobs)
    for job, *arguments in jobs:
        job(*arguments)
        coach.wait(chance.randint(1, 20))
    found = {load: coach.guess(load).get("partner") for load in lights + list(pairs)}
    assert found == {**dict.fromkeys(lights), **{a: "{}/{}".format(DC, b) for a, b in pairs.items()}}


# Watching

def test_what_is_on_at_the_start_was_not_switched(spec):
    coach = Coach(spec)
    quiet = rvcdiscover.Finder(coach.store, coach.now)
    coach.finder = quiet
    coach.on[9] = (100, 255)
    coach.wait(100)
    item = quiet.tracker.items[DC + "/9"]
    assert item.level == 100 and item.changes == 0 and not quiet.take_events()


def test_new_load_later_was_switched(coach):
    coach.load(9, 100)
    assert [e["key"] for e in coach.finder.take_events()] == [DC + "/9"]


def test_load_that_never_says_it_is_off(coach):
    coach.load(9, 100)
    coach.wait(20)
    del coach.on[9]
    coach.wait(60)
    item = coach.finder.tracker.items[DC + "/9"]
    assert item.level == 0 and item.lengths() == [pytest.approx(20, abs=1)]


def test_silent_coach_switches_nothing(coach):
    coach.load(9, 100)
    coach.wait(10)
    coach.finder.take_events()
    for _ in range(600):                # rvc2mqtt.py is stopped
        coach.now += 1
        coach.finder.poll(coach.now)
    coach.wait(100)
    assert not coach.finder.take_events()


def test_all_loads_at_once_is_not_an_item(coach):
    for load in (0, 255):
        coach.report(load, 100)
        coach.command(load, 100, 1)
    assert not [key for key in coach.finder.tracker.items if key.startswith(DC)]


def test_nothing_is_lost_in_a_restart(spec, tmp_path):
    path = str(tmp_path / "found.db")
    coach = Coach(spec, rvcdiscover.Store(path))
    coach.motor(41, 42, 28, 30)
    coach.run(42, 5)
    coach.add(DC + "/42", "light", "Bed")
    coach.finder.save(coach.now)
    coach.store.close()
    again = Coach(spec, rvcdiscover.Store(path), now=coach.now + 5000)
    assert again.finder.tracker.items[DC + "/41"].lengths() == [pytest.approx(28, abs=1)]
    assert again.view(DC + "/42")["decision"]["name"] == "Bed"


def test_unchanged_items_are_not_written_again(coach):
    coach.finder.save(coach.now)
    coach.wait(30)
    assert not coach.finder.tracker.unsaved


def test_log_of_mosquitto_sub():
    lines = ['RVC/TANK_STATUS/0 {"instance": 0, "timestamp": "12.5"}\n', '13.5 RVC/DM_1 {"a": 1}\n', "RVC/X broken\n",
             'RVC/NO_TIME {"a": 1}\n', '14.0 OTHER/A {"a": 1}\n']
    assert [(t, n) for t, n, _ in rvcdiscover.read_log(lines)] == [(12.5, "TANK_STATUS"), (13.5, "DM_1")]


# The coach file

def everything(coach):
    """Add one item of each type."""
    for load in range(1, 20):
        coach.load(load, 100)
    coach.ac(210, 100)
    coach.ac(211, 100)
    for dgn, data in (("1FEDE", "0500000000FFFFFF"), ("1FEE5", "01FF010000000000"), ("1E210", "1E00FFFFFFFFFFFF"),
                      ("1FF9C", "06D7240000000000"), ("1FF9C", "07D7240000000000"), ("1FFDC", "0100000000000000")):
        coach.can(dgn, data)
    coach.wait(2)
    coach.add(DC + "/1", "light", "Hall", room="Main")
    coach.add(DC + "/2", "dimmable")
    coach.add(DC + "/3", "switch")
    coach.add(DC + "/4", "fan")
    coach.add(DC + "/5", "status")
    for number, kind in enumerate(("shade", "awning", "vent", "lift", "speed_fan")):
        coach.add("{}/{}".format(DC, 6 + 2 * number), kind, partner="{}/{}".format(DC, 7 + 2 * number), swap=number % 2 == 1)
    coach.add(DC + "/16", "switch_ac", partner=AC + "/210")
    coach.add(AC + "/211", "ac_status")
    coach.add(SHADE + "/5", "shade_controller")
    coach.add("LOCK_STATUS/1", "lock")
    coach.add("DIGITAL_INPUT_STATUS/30", "input")
    for key in ("TANK_STATUS/0", "THERMOSTAT_AMBIENT_STATUS/6", "THERMOSTAT_AMBIENT_STATUS/7", "GENERATOR_STATUS_1/0"):
        coach.add(key, "reading")


def test_new_coach_file_with_every_type(coach, tmp_path):
    everything(coach)
    used = {d["type"] for d in coach.finder.decisions.values()}
    assert used == set(rvcdiscover.TYPES)
    preview = coach.finder.preview("Test")
    assert preview["error"] is None and preview["entities"] == len(coach.finder.decisions)
    path = tmp_path / "coach.yml"
    path.write_text(preview["yaml"])
    config = rvc2ha.load_config(path)
    assert config["covers"][0]["open"] == 6 and config["covers"][1]["open"] == 9      # the second is swapped
    assert config["speed_fans"][0]["speeds"] == {14: 1, 15: 2}

    # rvc2ha.py gives every entity a value with this file
    sent = {}
    engine = rvc2ha.Engine(config, rvc2ha.Publisher(sent.__setitem__))
    for dgn, data in (("1FEDA", "017CC8FCFF0104FF"), ("1FEDA", "057CC8FCFF0104FF"), ("1FFB7", "001414FFFFFFFFFF"),
                      ("1FF9C", "06D7240000000000"), ("1FFDC", "0100000000000000"), ("1E210", "1E01FFFFFFFFFFFF"),
                      ("1FFBF", "D3FFC880000CFFFF")):
        message = coach.decoder.decode(dgn, bytes.fromhex(data))
        engine.feed(message["name"], json.loads(json.dumps(message)), 5.0)
    assert sent["CP/DC_DIMMER_STATUS_3/1"] == "100" and sent["CP/DC_DIMMER_STATUS_3/5"] == "100"
    assert sent["CP/TANK/0"] == "100" and sent["CP/AC_LOAD/211"] == "on" and "CP/GENERATOR_STATUS" in sent
    assert json.loads(sent["CP/DIGITAL_INPUT_STATUS/30"]) == {"position": 1}
    topics = {e["state_topic"] for e in rvc2ha.Discovery(config).entities().values() if e.get("state_topic") in sent}
    assert len(topics) >= 7


def test_travel_is_what_was_measured(coach):
    coach.motor(41, 42, 28, 30)
    coach.motor(42, 41, 26, 30)
    coach.add(DC + "/41", "lift", "Bed", partner=DC + "/42")
    travel = rvcdiscover.CoachFile(coach.finder.tracker.items, coach.finder.decisions).config["covers"][0]["travel"]
    assert travel == {"open": pytest.approx(28, abs=1), "close": pytest.approx(26, abs=1)}


def test_additions_to_a_finished_coach_file(spec):
    base = rvc2ha.load_config(TIFFIN)
    before = json.dumps(base, default=str)
    coach = Coach(spec, config=base)
    for load in (1, 41, 47, 123, 124, 200):
        coach.load(load, 100)
    for dgn, data in (("1FEDE", "0100000000FFFFFF"), ("1FEDE", "0700000000FFFFFF"), ("1FF9C", "16D7240000000000"), ("1E210", "0800FFFFFFFFFFFF"),
                      ("1E210", "1E00FFFFFFFFFFFF")):
        coach.can(dgn, data)
    groups = {v["key"]: v["group"] for v in coach.finder.news(everything=True)}
    known = [DC + "/1", DC + "/41", DC + "/47", "TANK_STATUS/0", "DIGITAL_INPUT_STATUS/30"]
    assert [groups[key] for key in known] == ["known"] * 5
    coach.add(DC + "/123", "awning", "Patio", partner=DC + "/124")
    coach.add(DC + "/200", "light", "New")
    coach.add(SHADE + "/7", "shade_controller", "Front")
    coach.add("THERMOSTAT_AMBIENT_STATUS/22", "reading", "Bay")
    coach.add("DIGITAL_INPUT_STATUS/8", "input", "Switch")
    preview = coach.finder.preview()
    assert preview["error"] is None
    assert preview["entities"] == len(rvc2ha.Discovery(base).entities()) + 5
    assert "Patio" in preview["yaml"] and "Main Ceiling" in preview["yaml"]
    assert json.dumps(base, default=str) == before
    coach.add(SHADE + "/1", "shade_controller", "Clash")        # the topic of a shade made of loads 77 and 78
    assert "WINDOW_SHADE/1 is used by two" in coach.finder.preview()["error"]
    with pytest.raises(rvcdiscover.DecisionError, match="already has"):
        coach.add(DC + "/1", "light")


@pytest.mark.parametrize("key, wish, message", [
    (DC + "/99", {"state": "dismissed"}, "Unknown"), (None, {"state": "new"}, "Unknown"), ([], {"state": "new"}, "Unknown"),
    (DC + "/1", {"state": "deleted"}, "Unknown"), (DC + "/1", {"state": "added", "type": "light", "name": " "}, "name"),
    (DC + "/1", {"state": "added", "type": "light", "name": "x" * 61}, "long"),
    (DC + "/1", {"state": "added", "type": "lock", "name": "A"}, "fit"), (DC + "/1", {"state": "added", "type": [], "name": "A"}, "fit"),
    (DC + "/1", {"state": "added", "type": "reading", "name": "A"}, "fit"),
    (DC + "/1", {"state": "added", "type": "lift", "name": "A"}, "second"),
    (DC + "/1", {"state": "added", "type": "lift", "name": "A", "partner": DC + "/1"}, "second"),
    (DC + "/1", {"state": "added", "type": "switch_ac", "name": "A", "partner": DC + "/2"}, "second"),
    (DC + "/1", {"state": "added", "type": "lift", "name": "A", "partner": DC + "/3"}, "already used"),
    (DC + "/4", {"state": "added", "type": "light", "name": "A"}, "part of")])
def test_mistakes(coach, key, wish, message):
    for load in (1, 2, 3, 4):
        coach.load(load, 100)
    coach.add(DC + "/3", "lift", partner=DC + "/4")
    with pytest.raises(rvcdiscover.DecisionError, match=message):
        coach.finder.decide(key, wish)
    assert list(coach.finder.decisions) == [DC + "/3"]


def test_odd_names_do_not_break_the_file(coach):
    coach.load(1, 100)
    for name in ("a: b # c", "- 'x\" {{ y }}", "<script>", "ü {instance}", "null"):
        coach.add(DC + "/1", "status", name)
        preview = coach.finder.preview(name)
        assert preview["error"] is None
        config = YAML(typ="safe").load(preview["yaml"])
        assert config["entities"][0]["list"][0]["name"] == name and config["name"] == name


# Listening only

def test_program_cannot_publish():
    source = (ROOT / "usr" / "bin" / "rvcdiscover.py").read_text()
    assert not re.search(r"\.publish\(|\.will_set\(|Commander|transmit_topic", source)


def test_listener():
    got, subscribed = [], []

    class Client:
        def subscribe(self, topic):
            subscribed.append(topic)

    class Message:
        def __init__(self, topic, payload, retain=False):
            self.topic, self.payload, self.retain = topic, payload, retain

    listener = rvcdiscover.Listener(Client(), "RVC", lambda *a: got.append(a))
    listener.on_connect(listener.client, None, None, 0)
    for message in (Message("RVC/TANK_STATUS/0", b'{"a": 1}'), Message("RVC/TANK_STATUS/0", b"{}", True),
                    Message("RVC/transmit/19FEDB99", b"01"), Message("RVC/A_STATUS", b"\xff"), Message("RVC/A_STATUS", b"[1]"),
                    Message("RVC/DM_1", b"{}")):
        listener.on_message(None, None, message)
    assert subscribed == ["RVC/#"] and got == [("TANK_STATUS", {"a": 1}), ("DM_1", {})]


# The web page

TEXT = TIFFIN.read_text()


def imported(spec, store=None):
    return Coach(spec, store, rvc2ha.load_config(TIFFIN), text=TEXT)


def devices(coach):
    return {view["key"]: view for view in coach.finder.device_news(everything=True)}


def difference(text):
    """The lines that are not the same in the file."""
    lines = [line for line in difflib.ndiff(TEXT.splitlines(), text.splitlines()) if line[0] in "+-"]
    return [line[0] + " " + line[2:].strip() for line in lines]


def test_devices_of_the_coach_file(spec):
    coach = imported(spec)
    shown = devices(coach)
    assert len(shown) == len(rvc2ha.Discovery(coach.finder.file).entities()) - 2        # without the 2 triggers
    assert (shown["light/1"]["name"], shown["light/1"]["room"], shown["light/1"]["kind"]) == (
        "Main Ceiling", "Main", "Dimmable light")
    assert shown["light/1"]["state"] is None and not shown["light/1"]["seen"]
    coach.load(1, 40)
    coach.can("1FEDE", "0100000000FFFFFF")
    coach.can("1FFFD", "018409FFFFFFFFFF")
    coach.can("1FFE2", "0211C82026202600")
    coach.can("1FF9C", "02C0240000000000")
    lift = next(key for key, view in shown.items() if view["where"] == "Load 41 + 42")
    coach.load(41, 100)
    coach.wait(3)
    assert shown["event/button-2"]["state"] is None and shown["event/button-2"]["room"] == "Bedroom"
    coach.can("1E20A", "FEDB02C8010AFFFF")
    shown = devices(coach)
    assert shown["event/button-2"]["seen"] and not shown["event/button-3"]["seen"]
    assert shown["light/1"]["state"] == "on, 40%" and shown["light/1"]["seen"]
    assert shown[lift]["state"].startswith("opening, at ")
    assert shown["climate/frontclimate"]["state"].startswith("cool, ")
    assert "measured" in shown["climate/frontclimate"]["state"]
    assert shown["sensor/tanks-0"]["state"] == "100 %"          # 20 of 20
    assert not coach.finder.device_news()                       # nothing new, nothing sent


def test_each_device_has_its_own_place_in_the_file():
    for path in sorted(TIFFIN.parent.glob("*.yml")):
        config = rvc2ha.load_config(path)
        found = rvcdiscover.listed(config)
        paths = [device.path for device in found.values() if device.path]
        repeated = sum(len(group["repeat"]) * len(group["list"]) for group in config["entities"] if "repeat" in group)
        problems = sum(key.split("/")[1].startswith(("diagnostics-", "module-")) for key in found)
        assert len(paths) == len(set(paths)) == len(found) - repeated - problems, path
        for device in found.values():
            if device.path is None:
                continue
            item = config
            for step in device.path:
                item = item[step]
            assert item["name"] == device.name, path


def test_import_changes_nothing(spec):
    assert imported(spec).finder.preview()["yaml"] == TEXT


def test_changes_keep_the_rest_of_the_file(spec):
    coach = imported(spec)
    finder = coach.finder
    finder.change_device("light/1", {"state": "changed", "name": "Hall: \"big\"", "room": "Hall"})
    finder.change_device("switch/switch125", {"state": "changed", "name": "Pump", "room": "Wet Bay"})     # had none
    finder.change_device("light/13", {"state": "removed"})
    finder.change_device("binary_sensor/ignition", {"state": "changed", "name": "Key", "room": ""})      # had one
    preview = finder.preview()
    assert (preview["error"], preview["changed"], preview["removed"]) == (None, 3, 1)
    lines = difference(preview["yaml"])
    assert len(lines) <= 9                                              # two for each, and one item has two lines
    new = YAML(typ="safe").load(preview["yaml"])
    assert (new["lights"][1]["name"], new["lights"][1]["device"]) == ('Hall: "big"', "Hall")
    assert new["switches"][125]["device"] == "Wet Bay" and 13 not in new["lights"]
    # They are still there after a restart, and can be taken back
    again = imported(spec, coach.store)
    assert again.finder.preview()["yaml"] == preview["yaml"] and devices(again)["light/13"]["edit"] == "removed"
    for key in list(again.finder.edits):
        again.finder.change_device(key, {"state": "file"})
    assert again.finder.preview()["yaml"] == TEXT and not coach.store.load("decisions")


def test_removed_load_can_be_added_as_something_else(spec):
    coach = imported(spec)
    coach.load(9, 100)
    coach.wait(3)
    with pytest.raises(rvcdiscover.DecisionError, match="already has"):
        coach.add(DC + "/9", "switch", "Pump")
    coach.finder.change_device("light/9", {"state": "removed"})
    coach.finder.refresh()
    assert {v["key"]: v["group"] for v in coach.finder.news()}[DC + "/9"] == "new"
    coach.add(DC + "/9", "switch", "Pump", room="Bay")
    preview = coach.finder.preview()
    new = YAML(typ="safe").load(preview["yaml"])
    assert preview["error"] is None and new["switches"][9]["name"] == "Pump" and 9 not in new["lights"]
    assert not [line for line in difference(preview["yaml"]) if line.startswith("- #")]        # with all comments
    with pytest.raises(rvcdiscover.DecisionError, match="You added Pump"):
        coach.finder.change_device("light/9", {"state": "file"})
    # The new file can be imported again, with the same database
    config = YAML(typ="safe").load(preview["yaml"])
    again = Coach(spec, coach.store, config, text=preview["yaml"])
    assert again.finder.preview()["yaml"] == preview["yaml"]


def test_whole_section_can_go(spec):
    coach = imported(spec)
    for section in ("lights", "covers", "climate", "speed_fans"):
        for key, device in coach.finder.devices.items():
            if device.path and device.path[0] == section and device.path != ("lights", 2):
                coach.finder.change_device(key, {"state": "removed"})
    preview = coach.finder.preview()
    assert preview["error"] is None and "could not be kept" not in preview["yaml"]
    new = YAML(typ="safe").load(preview["yaml"])
    assert (list(new["lights"]), new["covers"], new["climate"], new["speed_fans"]) == ([2], [], [], [])


@pytest.mark.parametrize("key, wish, message", [
    ("light/2", {"state": "removed"}, "not in lights"),            # auto_off uses it
    ("light/999", {"state": "removed"}, "Unknown"), (["x"], {"state": "removed"}, "Unknown"),
    ("light/1", {"state": "added"}, "Unknown"), ("light/1", {"state": "changed", "name": " "}, "name"),
    ("light/1", {"state": "changed", "name": "x" * 61}, "too long"),
    ("binary_sensor/diagnostics-faults", {"state": "removed"}, "together with others"),
])
def test_mistakes_with_devices(spec, key, wish, message):
    coach = imported(spec)
    with pytest.raises(rvcdiscover.DecisionError, match=message):
        coach.finder.change_device(key, wish)
    assert coach.finder.preview()["yaml"] == TEXT and not coach.store.load("decisions")


@pytest.mark.parametrize("path", sorted(TIFFIN.parent.glob("*.yml"))[::9], ids=lambda path: path.stem)
def test_other_coach_files(spec, path):
    """Change, remove and add in files of different years and makes."""
    coach = Coach(spec, config=rvc2ha.load_config(path), text=path.read_text())
    lights = [key for key, device in coach.finder.devices.items() if device.path and device.path[0] == "lights"]
    coach.finder.change_device(lights[0], {"state": "changed", "name": "Yes", "room": "12"})
    coach.finder.change_device(lights[1], {"state": "removed"})
    coach.load(200, 100)
    coach.add(DC + "/200", "light", "New")
    preview = coach.finder.preview()
    assert preview["error"] is None and "could not be kept" not in preview["yaml"]
    assert "# travel is the time" in preview["yaml"] or path == TIFFIN


def test_file_in_another_style(spec):
    """Everything in one line cannot be changed in place, but the result is still right."""
    text = json.dumps({"version": 1, "loads": {"dgn": DC, "topic": "L/{instance}"}})[:-1] + (
        ', "lights": {1: {"name": "A"}, 2: {"name": "B"}}}')
    coach = Coach(spec, config=YAML(typ="safe").load(text), text=text)
    assert list(devices(coach)) == ["light/1", "light/2"]
    coach.finder.change_device("light/1", {"state": "removed"})
    assert list(YAML(typ="safe").load(coach.finder.preview()["yaml"])["lights"]) == [2]


def with_page(finder, password, test):
    async def go():
        aiohttp = pytest.importorskip("aiohttp")
        page = rvcdiscover.Web(finder, lambda: 0, password)
        runner = aiohttp.web.AppRunner(page.app())
        await runner.setup()
        site = aiohttp.web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        address = "http://127.0.0.1:{}".format(port)
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
                await test(page, session, address)
        finally:
            await runner.cleanup()
    pytest.importorskip("aiohttp.web")
    asyncio.run(go())


def test_page_shows_and_decides(coach):
    coach.load(5, 100)

    async def answer_to(socket, text):
        """Skips the news in between."""
        await socket.send_str(text if isinstance(text, str) else json.dumps(text))
        while True:
            message = await socket.receive_json(timeout=5)
            if "ok" in message:
                return message

    async def test(page, session, address):
        for path in rvcdiscover.FILES:
            async with session.get(address + path) as answer:
                assert answer.status == 200 and "default-src 'self'" in answer.headers["Content-Security-Policy"]
        async with session.get(address + "/../bin/rvc2ha.py") as answer:
            assert answer.status == 404
        async with session.ws_connect(address + "/ws", origin=address) as one, \
                session.ws_connect(address + "/ws", origin=address) as two:
            first = await one.receive_json(timeout=5)
            await two.receive_json(timeout=5)
            assert {i["key"] for i in first["items"]} == {DC + "/5", "TANK_STATUS/0"} and "light" in first["types"]
            wish = {"id": 7, "do": "decide", "key": DC + "/5", "state": "added", "type": "light", "name": "Hall"}
            assert await answer_to(one, wish) == {"id": 7, "ok": True}
            seen = await two.receive_json(timeout=5)        # the other page hears of it
            assert seen["items"][0]["decision"]["name"] == "Hall"
            for text in ("nonsense", "[]", "{}", '{"do": "decide"}', '{"do": "send", "id": 1}'):
                assert (await answer_to(one, text))["ok"] is False
            assert "Hall" in (await answer_to(one, {"id": 8, "do": "preview", "name": None}))["preview"]["yaml"]
    with_page(coach.finder, None, test)


def test_page_is_protected(coach):
    async def test(page, session, address):
        aiohttp = pytest.importorskip("aiohttp")

        async def refused(status, **more):
            with pytest.raises(aiohttp.WSServerHandshakeError) as error:
                await session.ws_connect(address + "/ws", **more)
            assert error.value.status == status
        await refused(401, origin=address)
        async with session.post(address + "/login", data={"password": "wrong"}) as answer:
            assert answer.status == 403 and not answer.cookies
        async with session.post(address + "/login", data={"password": "right horse"}) as answer:
            cookie = answer.cookies[rvcdiscover.SESSION]
            assert answer.status == 200 and cookie["httponly"] and cookie["samesite"] == "Strict"
        await refused(403, origin="http://evil.example")
        await refused(403)
        async with session.ws_connect(address + "/ws", origin=address) as socket:
            assert "items" in await socket.receive_json(timeout=5)
    with_page(coach.finder, "right horse", test)


def test_other_host_names_are_refused_without_a_password(coach):
    """A web site could point its own name to this computer."""
    async def test(page, session, address):
        async with session.get(address, headers={"Host": "evil.example"}) as answer:
            assert answer.status == 403
        async with session.get(address, headers={"Host": "localhost:8090"}) as answer:
            assert answer.status == 200
    with_page(coach.finder, None, test)


@pytest.mark.parametrize("password", [None, "short"])
def test_other_computers_need_a_password(monkeypatch, password):
    monkeypatch.delenv("RVCDISCOVER_PASSWORD", raising=False)
    if password:
        monkeypatch.setenv("RVCDISCOVER_PASSWORD", password)
    assert rvcdiscover.main(["--listen", "0.0.0.0:8090", "-d", ":memory:"]) == 2
