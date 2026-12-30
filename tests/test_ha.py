import copy
import importlib.util
import json
import re
import types

import pytest
from conftest import ROOT, rvc2mqtt

module_spec = importlib.util.spec_from_file_location("rvc2ha", ROOT / "usr" / "bin" / "rvc2ha.py")
rvc2ha = importlib.util.module_from_spec(module_spec)
module_spec.loader.exec_module(rvc2ha)

COACHES = sorted((ROOT / "etc" / "rvc" / "coaches").glob("*.yml"))
TIFFIN = ROOT / "etc" / "rvc" / "coaches" / "tiffin-allegro-bus-2018-45opp.yml"


class Coach:
    """Raw CAN data in, published states out, with the real decoder between."""

    def __init__(self, spec, config=None):
        self.now = 1000.0
        self.sent = []
        self.decoder = rvc2mqtt.Decoder(spec)
        self.config = config or rvc2ha.load_config(TIFFIN)
        self.publisher = rvc2ha.Publisher(lambda t, p: self.sent.append((t, p)))
        self.engine = rvc2ha.Engine(self.config, self.publisher)

    def can(self, dgn, data):
        message = self.decoder.decode(dgn, bytes.fromhex(data))
        self.engine.feed(message["name"], json.loads(json.dumps(message)), self.now)

    def load(self, number, level):
        self.can("1FEDA", "{:02X}7C{:02X}FCFF0104FF".format(number, level * 2))

    def wait(self, seconds):
        for _ in range(int(seconds * 4)):
            self.now += 0.25
            self.engine.poll(self.now)

    def take(self):
        sent, self.sent[:] = list(self.sent), []
        return sent


@pytest.fixture
def coach(spec):
    return Coach(spec)


# When to publish

def test_unchanged_state_is_repeated_every_30_seconds_only(coach):
    for _ in range(90):
        coach.can("1FFB7", "001414FFFFFFFFFF")
        coach.wait(1)
    assert coach.take() == [("CP/TANK/0", "100")] * 4      # at 0, 30, 60 and 90 s


def test_change_is_published_at_once(coach):
    coach.load(1, 0)
    coach.wait(1)
    coach.load(1, 100)
    assert coach.take() == [("CP/DC_DIMMER_STATUS_3/1", "0"), ("CP/DC_DIMMER_STATUS_3/1", "100")]


def test_small_change_waits_for_the_refresh(coach):
    publisher = coach.publisher
    publisher.offer("t", 70.0, 1000, deadband=0.3)
    publisher.offer("t", 70.2, 1001, deadband=0.3)
    assert len(coach.sent) == 1
    publisher.poll(1030)
    assert coach.sent[-1] == ("t", "70.2")
    publisher.offer("t", 71.0, 1031, deadband=0.3)
    assert coach.sent[-1] == ("t", "71.0")


def test_deadband_does_not_hide_text_and_keys():
    assert not rvc2ha.similar({"a": "00"}, {"a": "01"}, 5)
    assert not rvc2ha.similar({"a": 1}, {"b": 1}, 5)
    assert not rvc2ha.similar({"a": 1, "m": "off"}, {"a": 1, "m": "heat"}, 5)


def test_min_interval_delays_but_keeps_the_last_change(coach):
    publisher = coach.publisher
    for second in range(4):
        publisher.offer("t", second, 1000 + second, min_interval=5)
        publisher.poll(1000 + second)
    assert coach.take() == [("t", "0")]
    publisher.poll(1005)
    assert coach.take() == [("t", "3")]


def test_silent_load_is_repeated_while_the_bus_is_alive(coach):
    coach.load(1, 50)
    for _ in range(300):
        coach.can("1FFB7", "001414FFFFFFFFFF")
        coach.wait(1)
    assert coach.take().count(("CP/DC_DIMMER_STATUS_3/1", "50")) == 11


def test_nothing_is_repeated_when_the_bus_is_dead(coach):
    coach.load(1, 50)
    coach.can("1FFB7", "001414FFFFFFFFFF")
    coach.wait(300)
    assert len(coach.take()) == 4       # both at 0 and 30 s


def test_silent_periodic_source_is_not_repeated(coach):
    coach.can("1FFB7", "001414FFFFFFFFFF")
    for _ in range(200):
        coach.load(1, 0)
        coach.wait(1)
    assert [t for t, _ in coach.take()].count("CP/TANK/0") == 2


def test_everything_is_sent_again_after_reconnecting(coach):
    coach.load(1, 50)
    coach.take()
    coach.publisher.resend()
    coach.engine.poll(coach.now)
    assert coach.take() == [("CP/DC_DIMMER_STATUS_3/1", "50")]


# States

@pytest.mark.parametrize("dgn, data, topic, payload", [
    ("1FFB7", "020714FFFFFFFFFF", "CP/TANK/2", "35"),
    ("10FFD", "01FF030100000000", "CP/BATTERY_VOLTS/House", "12.95"),
    ("1FFDC", "00FC0B0100FFFFFF", "CP/GENERATOR", {"status": "stopped", "runtime": 1143.4}),
    ("1FFF4", "F100000000000000", "CP/IGNITION", "off"),
    ("1FFF4", "F200000000000000", "CP/PARKBRAKE", "off"),
    ("1E210", "1E01FFFFFFFFFFFF", "CP/DIGITAL_INPUT_STATUS/30", {"position": 1, "name": "Entry Door"}),
    ("1E210", "0701FFFFFFFFFFFF", "CP/DIGITAL_INPUT_STATUS/7", {"position": 1, "name": "Bed Lift Plunger"}),
    ("1FFBF", "D0FFC8700010FFFF", "CP/AC_LOAD_STATUS/208", {"state": "on", "name": "Front AC"}),
    ("1FFBF", "D0FF00700010FFFF", "CP/AC_LOAD_STATUS/208", {"state": "off", "name": "Front AC"}),
    ("1FFBF", "D0FFFD700010FFFF", "CP/AC_LOAD_STATUS/208", {"state": "shed", "name": "Front AC"}),
    ("1FEDA", "8F7CC8FCFF0104FF", "CP/BATTERY_MERGE", "1"),
    ("1FED9", "FF9064FFFFFF00FF", "CP/PANEL/144", "50"),
])
def test_state(coach, dgn, data, topic, payload):
    coach.can(dgn, data)
    (sent_topic, sent), = coach.take()
    assert sent_topic == topic
    assert (json.loads(sent) if isinstance(payload, dict) else sent) == payload


def test_level_not_available_is_ignored(coach):
    coach.can("1FEDA", "017CFFFCFF0104FF")
    assert coach.take() == []


def test_all_panels(coach):
    coach.can("1FED9", "FF7EC8FFFFFF00FF")
    sent = dict(coach.take())
    assert len(sent) == 10 and set(sent.values()) == {"100"}


def test_all_locks(coach):
    coach.engine.feed("LOCK_STATUS", {"instance": 221, "lock status definition": "locked"}, coach.now)
    assert dict(coach.take()) == {"CP/LOCK/0": "LOCKED", "CP/LOCK/1": "LOCKED", "CP/LOCK/6": "LOCKED"}


def test_message_is_passed_without_time_and_raw_data(coach):
    coach.engine.feed("WATERHEATER_STATUS", {"instance": 1, "pktepoch": 5, "data": "01", "x": 1}, coach.now)
    assert coach.take() == [("RVC/WATERHEATER_STATUS/1", '{"instance":1,"x":1}')]


def test_transfer_switch(coach):
    def ats(source, amps):
        coach.engine.feed("ATS_AC_STATUS_1", {
            "instance": 6, "rms voltage": 120.0, "rms current": amps, "frequency": 60.0,
            "input output type definition": "input", "source": source, "leg": "0"}, coach.now)

    ats("000", 5.0)
    sent = dict(coach.take())
    assert sent["CP/ATS_STATUS/SOURCE"] == "Shore"
    assert json.loads(sent["CP/ATS_AC_STATUS_1/Shore/input/0"])["rms voltage"] == 120
    ats("001", "n/a")
    sent = dict(coach.take())
    assert "CP/ATS_STATUS/SOURCE" not in sent       # an idle generator does not hide shore power
    assert json.loads(sent["CP/ATS_AC_STATUS_1/GenSet/input/0"])["rms current"] == 0
    coach.wait(61)
    sent = dict(coach.take())
    assert sent["CP/ATS_STATUS/SOURCE"] == "None"
    assert json.loads(sent["CP/ATS_AC_STATUS_1/Shore/input/0"])["rms voltage"] is None


@pytest.mark.parametrize("first, source, value", [("86", "Shore", None), ("96", "GenSet", 0)])
def test_power_without_a_measurement(coach, first, source, value):
    """Shore power is unknown then. The generator does not run."""
    coach.can("1FFAD", first + "FFFFFFFFFFFF00")
    coach.can("1FFAB", first + "3CFFFFFFFFFFFF")
    sent = {t: json.loads(p) for t, p in coach.take() if t.startswith("CP/ATS_AC")}
    voltage, power = (sent["CP/ATS_AC_STATUS_{}/{}/input/1".format(n, source)] for n in (1, 3))
    assert voltage["rms voltage"] == voltage["rms current"] == voltage["frequency"] == value
    assert power["real power"] == power["reactive power"] == value


# Devices made of loads

def test_speed_fan(coach):
    coach.load(35, 100)
    coach.load(36, 0)
    coach.load(36, 100)     # the new speed may be reported before the old one stops
    coach.load(35, 0)
    coach.load(36, 0)
    assert [p for t, p in coach.take() if t == "CP/CEILINGFAN"] == ["1", "2", "0"]


def states(coach):
    """What was published, without the positions."""
    return [(t, p) for t, p in coach.take() if not t.endswith("/POSITION")]


def positions(coach, topic):
    return [int(p) for t, p in coach.take() if t == "CP/" + topic + "/POSITION"]


COVERS = [("LIFT/0", 43, 44), ("LIFT/1", 41, 42), ("WINDOW_SHADE/1", 77, 78), ("WINDOW_SHADE/2", 79, 80),
          ("AWNING/121", 121, 122)]


def run_cover(coach, up, down):
    for load, level in ((down, 0), (up, 100), (up, 100), (up, 0), (down, 100), (down, 0), (up, 0)):
        coach.load(load, level)
        coach.now += 30


@pytest.mark.parametrize("topic, up, down", COVERS)
def test_cover_ends_open_or_closed(coach, topic, up, down):
    run_cover(coach, up, down)
    assert states(coach) == [("CP/" + topic, s) for s in ("opening", "open", "closing", "closed")]


def test_cover_without_estimate_ends_stopped(coach):
    for item, cover in coach.engine.covers:
        cover.estimate = cover.shows_position = False
    run_cover(coach, 43, 44)
    assert coach.take() == [("CP/LIFT/0", s) for s in ("stopped", "opening", "stopped", "closing", "stopped")]


def test_vent_lid_ends_open_or_closed(coach):
    coach.load(27, 0)
    assert coach.take() == []       # not known before it moves
    for load, level in ((26, 100), (26, 100), (26, 0), (27, 100), (27, 0), (26, 0)):
        coach.load(load, level)
        coach.now += 10
    assert coach.take() == [("CP/VENT/1", s) for s in ("opening", "open", "closing", "closed")]


def test_covers_that_always_offer_both_directions():
    covers = {topic.split("/")[-2]: entity for topic, entity in rvc2ha.Discovery(
        rvc2ha.load_config(TIFFIN)).entities().items() if topic.startswith("homeassistant/cover/")}
    assert len(covers) == 19
    assert {name for name, entity in covers.items() if entity.get("optimistic") != "true"} == {
        "vents-1", "vents-2", "vents-3"}


@pytest.mark.parametrize("settings, both", [
    ({}, True), ({"estimate": True}, False), ({"estimate": True, "optimistic": True}, True),
    ({"optimistic": False}, False)])
def test_optimistic_setting(settings, both):
    config = rvc2ha.load_config(TIFFIN)
    for section in (config["shades"], config["covers"][3]):
        section.pop("estimate"), section.pop("optimistic")
        section.update(settings)
    entities = rvc2ha.Discovery(config).entities()
    for name in ("shade-3", "lifts-0"):
        entity, = [e for t, e in entities.items() if t.split("/")[-2] == name]
        assert (entity.get("optimistic") == "true") == both


def awning(coach, *moves):
    """Run the awning: positive seconds open it, negative ones close it."""
    for seconds in moves:
        load = 121 if seconds > 0 else 122
        coach.load(load, 100)
        coach.now += abs(seconds)
        coach.load(load, 0)
    return [p for t, p in coach.take() if t == "CP/AWNING/121"][-1]


@pytest.mark.parametrize("moves, state", [     # it needs 12 s
    ((-3,), "open"),                    # position not known before: may still be out
    ((-12,), "closed"),
    ((-30,), "closed"),
    ((-11.5,), "closed"),
    ((-6, -6), "closed"),
    ((12, -3), "open"),
    ((-12, 7, -7), "closed"),
    ((-12, 7, -3), "open"),
    ((-12, 30, -12), "closed"),         # it cannot go out further than all the way
])
def test_cover_stopped_halfway_is_not_closed(coach, moves, state):
    assert awning(coach, *moves) == state


def test_cover_that_reverses_without_stopping(coach):
    awning(coach, -30)
    coach.load(121, 100)
    coach.now += 10
    coach.load(121, 0)
    coach.load(122, 100)
    coach.now += 4
    coach.load(122, 0)
    assert coach.take()[-2:] == [("CP/AWNING/121", "open"), ("CP/AWNING/121/POSITION", "56")]


def test_restored_closed_cover(coach):
    coach.engine.restore("CP/AWNING/121", "closed", coach.now)
    assert awning(coach, 5, -5) == "closed"


def test_shade_stopped_by_command(coach):
    coach.can("1FEDF", "03FFC8451E00FFFF")
    coach.now += 5
    coach.can("1FEDF", "03FF00040000FFFF")
    assert states(coach) == [("CP/WINDOW_SHADE/3", "closing"), ("CP/WINDOW_SHADE/3", "open")]


def test_shade_moves_for_the_duration_of_the_command(coach):
    idle = "03FF0000FF220FFF"
    coach.can("1FEDE", idle)
    assert coach.take() == []                   # not known before it moves
    coach.can("1FEDF", "03FFC8451E00FFFF")      # close for 30 s
    coach.can("1FEDE", idle)                    # sent before the motor starts
    assert states(coach) == [("CP/WINDOW_SHADE/3", "closing")]
    coach.wait(28)
    assert "closed" not in dict(states(coach)).values()
    coach.wait(3)
    assert states(coach)[-1] == ("CP/WINDOW_SHADE/3", "closed")


def test_shade_follows_the_motor(coach):
    def status(motor, forward):
        coach.engine.feed("WINDOW_SHADE_CONTROL_STATUS", {
            "instance": 4, "motor status definition": motor, "forward status definition": forward,
            "reverse status definition": "inactive"}, coach.now)
    status("active", "active")
    status("inactive", "inactive")
    assert states(coach) == [("CP/WINDOW_SHADE/4", "opening"), ("CP/WINDOW_SHADE/4", "open")]


@pytest.mark.parametrize("seconds, state", [(30, "closed"), (29, "closed"), (6, "open")])
def test_shade_stopped_at_the_wall_switch(coach, seconds, state):
    """The motor stops without a command that rvc2ha could see."""
    coach.can("1FEDF", "04FFC8451E00FFFF")
    coach.can("1FEDE", "04FFC8441E45FFFF")
    coach.now += seconds
    coach.can("1FEDE", "04FF0000FF45FFFF")
    assert states(coach)[-1] == ("CP/WINDOW_SHADE/4", state)


@pytest.mark.parametrize("topic", ["CP/WINDOW_SHADE/4", "CP/WINDOW_SHADE/2", "CP/LIFT/1"])
@pytest.mark.parametrize("before, after", [
    ("closed", "closed"), ("open", "open"), ("stopped", "stopped"), ("closing", "open"), ("opening", "open")])
def test_cover_state_after_a_restart(coach, topic, before, after):
    coach.load(1, 0)                            # nothing is repeated without the coach
    coach.engine.restore(topic, before, coach.now)
    coach.wait(30)
    assert dict(coach.take())[topic] == after


def test_restored_closed_shade_keeps_its_position(coach):
    coach.engine.restore("CP/WINDOW_SHADE/4", "closed", coach.now)
    coach.can("1FEDF", "04FFC8851E00FFFF")
    coach.wait(5)
    coach.can("1FEDF", "04FF00040000FFFF")
    coach.can("1FEDF", "04FFC8451E00FFFF")
    coach.wait(5)
    coach.can("1FEDF", "04FF00040000FFFF")
    assert states(coach)[-1] == ("CP/WINDOW_SHADE/4", "closed")


# How far a cover is open

@pytest.mark.parametrize("load, topic, seconds, position", [
    (43, "LIFT/0", 14, 50), (41, "LIFT/1", 14, 50), (121, "AWNING/121", 5.7, 50), (121, "AWNING/121", 30, 100)])
def test_position_after_opening(coach, load, topic, seconds, position):
    coach.engine.restore("CP/" + topic, "closed", coach.now)
    coach.load(load, 100)
    coach.now += seconds
    coach.load(load, 0)
    assert positions(coach, topic)[-1] == position


def test_position_with_a_different_time_each_way(coach):
    for load, seconds, position in ((42, 30, 0), (41, 30, 100), (42, 13, 50), (41, 7, 75), (42, 6.5, 50)):
        coach.load(load, 100)
        coach.now += seconds
        coach.load(load, 0)
        assert positions(coach, "LIFT/1")[-1] == position


def test_position_while_moving_is_sent_about_every_ten_percent(coach):
    coach.engine.restore("CP/LIFT/0", "closed", coach.now)
    coach.load(43, 100)
    coach.wait(27)
    sent = positions(coach, "LIFT/0")
    assert sent[0] == 0 and sent == sorted(sent) and 9 <= len(sent) <= 12
    assert all(after - before <= 12 for before, after in zip(sent, sent[1:]))
    coach.wait(3)
    coach.take()
    coach.load(43, 0)
    assert coach.take() == [("CP/LIFT/0", "open"), ("CP/LIFT/0/POSITION", "100")]
    coach.wait(29)
    assert not positions(coach, "LIFT/0")
    coach.wait(1)
    assert positions(coach, "LIFT/0") == [100]          # repeated every 30 s


def test_movement_repeats_the_position_that_home_assistant_guessed(coach):
    """It shows an optimistic cover at the end as soon as a button is pressed."""
    coach.engine.restore("CP/LIFT/0", "closed", coach.now)
    coach.wait(6)
    assert positions(coach, "LIFT/0") == [0]
    coach.load(43, 100)
    assert coach.take() == [("CP/LIFT/0", "opening"), ("CP/LIFT/0/POSITION", "0")]


@pytest.mark.parametrize("topic", ["LIFT/0", "WINDOW_SHADE/4"])
@pytest.mark.parametrize("position_first", [False, True])
@pytest.mark.parametrize("state, before, after", [
    ("open", 40, 40), ("closed", 0, 0), ("closing", 40, 100), ("opening", 40, 100), ("stopped", 40, None)])
def test_position_after_a_restart(coach, topic, position_first, state, before, after):
    messages = [("CP/" + topic, state), ("CP/" + topic + "/POSITION", str(before))]
    for message in messages[::-1] if position_first else messages:
        coach.engine.restore(*message, coach.now)
    coach.wait(6)
    assert positions(coach, topic) == ([] if after is None else [after])


def test_late_position_does_not_disturb_a_movement(coach):
    coach.load(44, 100)
    coach.engine.restore("CP/LIFT/0/POSITION", "40", coach.now)
    coach.now += 14
    coach.load(44, 0)
    assert positions(coach, "LIFT/0")[-1] == 50


def test_stroke_does_not_change_how_long_the_motor_runs():
    for item, seconds in (({}, 30), ({"travel": 12}, 12), ({"travel": 12, "run": 30}, 30),
                          ({"travel": {"open": 28, "close": 26}}, 28)):
        assert rvc2ha.run_time(item) == seconds
    config = rvc2ha.load_config(TIFFIN)
    assert [rvc2ha.run_time(c) for c in config["covers"]] == [10] * 3 + [30, 30, 11, 11, 15]
    shades = {n: rvc2ha.shade_settings(config["shades"], n) for n in config["shades"]["instances"]}
    assert all(2 <= rvc2ha.run_time(s) - max(s["travel"].values() if isinstance(s["travel"], dict) else [s["travel"]])
               < 3 for s in shades.values())


def test_shade_with_its_own_travel(spec):
    config = rvc2ha.load_config(TIFFIN)
    config["shades"]["instances"][4].update(travel=20, run=25)
    del config["shades"]["instances"][5]["travel"], config["shades"]["instances"][5]["run"]
    rvc2ha.check_config(config)
    coach = Coach(spec, config)
    for shade, position in ((4, 50), (5, 67)):
        coach.can("1FEDF", "{:02X}FFC8451E00FFFF".format(shade))
        coach.now += 10
        coach.can("1FEDF", "{:02X}FF00040000FFFF".format(shade))
        assert positions(coach, "WINDOW_SHADE/{}".format(shade))[-1] == position


def test_position_in_discovery():
    entities = {t.split("/")[-2]: e for t, e in rvc2ha.Discovery(rvc2ha.load_config(TIFFIN)).entities().items()}
    assert entities["lifts-0"]["position_topic"] == "CP/LIFT/0/POSITION"
    assert entities["shade-3"]["position_topic"] == "CP/WINDOW_SHADE/3/POSITION"
    assert "position_topic" not in entities["vents-1"]
    assert entities["shade-3"]["set_position_topic"] == "CPCOMMAND/POSITION/WINDOW_SHADE/3"
    assert "set_position_topic" not in entities["vents-1"]


def test_unknown_shade_is_not_restored(coach):
    coach.engine.restore("CP/WINDOW_SHADE/24", "closed", coach.now)
    coach.engine.restore("CP/WINDOW_SHADE/x", "closed", coach.now)
    coach.wait(30)
    assert coach.take() == []


def test_shade_ignores_lock_commands(coach):
    coach.can("1FEDF", "03FF0022FF00FFFF")
    assert coach.take() == []


# Climate

def last(coach, topic):
    return json.loads([p for t, p in coach.take() if t == topic][-1])


def test_climate_with_air_conditioner(coach):
    coach.can("1FFE1", "0101FFFFC8C8FF00")
    assert coach.take() == []       # needs the thermostat first
    coach.can("1FFE2", "0201C86224622400")
    assert last(coach, "CP/CLIMATE/2") == {
        "mode": "cool", "fanmode": "auto", "fanspeed_set": "high", "setpoint": 64,
        "fanspeed": "high", "action": "cooling"}


def test_climate_with_heat_load(coach):
    coach.can("1FFE2", "0002004025202200")
    coach.can("1FF9C", "00E025FFFFFFFFFF")
    state = last(coach, "CP/CLIMATE/0")
    assert (state["mode"], state["setpoint"], state["action"]) == ("heat", 77, "idle")
    assert "measured" in state
    coach.load(37, 100)
    assert last(coach, "CP/CLIMATE/0")["action"] == "heating"
    coach.load(37, 0)
    assert last(coach, "CP/CLIMATE/0")["action"] == "idle"
    assert not coach.take()


# Restart

def test_restored_states_are_repeated_and_fresh_ones_win(coach):
    coach.load(1, 0)
    for topic, payload in {"CP/DC_DIMMER_STATUS_3/1": "100", "CP/DC_DIMMER_STATUS_3/2": "40",
                           "CP/DC_DIMMER_STATUS_3/35": "9", "CP/LOCK/6": "LOCKED", "CP/LIFT/0": "opening",
                           "CP/TANK/0": "5", "OTHER/LOCK/6": "x", "CP/UNKNOWN": "1"}.items():
        coach.engine.restore(topic, payload, coach.now)
    coach.take()
    coach.wait(30)
    assert dict(coach.take()) == {"CP/DC_DIMMER_STATUS_3/1": "0", "CP/DC_DIMMER_STATUS_3/2": "40",
                                  "CP/LOCK/6": "LOCKED", "CP/LIFT/0": "open",
                                  "CP/LIFT/0/POSITION": "100"}


def test_restored_fan_can_be_turned_off(coach):
    coach.engine.restore("CP/CEILINGFAN", "1", coach.now)
    coach.load(35, 0)
    assert coach.take() == [("CP/CEILINGFAN", "0")]


def test_restored_heating_stays_until_the_load_reports(coach):
    coach.engine.restore("CP/CLIMATE/0", '{"mode":"heat","action":"heating"}', coach.now)
    coach.can("1FFE2", "0002004025202200")
    assert last(coach, "CP/CLIMATE/0")["action"] == "heating"


# Floor heat with fixed steps

FLOOR = "CPCOMMAND/FLOOR/SET/0"


def floor_status(coach, setpoint):
    coach.engine.feed("THERMOSTAT_STATUS_1", {
        "instance": 0, "operating mode definition": "heat", "fan mode definition": "auto",
        "fan speed": 0.0, "setpoint temp heat F": float(setpoint)}, coach.now)


def setpoints(coach):
    return [json.loads(p)["setpoint"] for t, p in coach.take() if t == "CP/CLIMATE/0"]


def test_target_between_steps_does_not_follow_the_coach(coach):
    floor_status(coach, 68)
    coach.engine.command(FLOOR, "73", coach.now)
    for step in (68, 77, 77, 68, 77):       # the controller switches between the steps
        coach.wait(25)
        floor_status(coach, step)
    assert set(setpoints(coach)[1:]) == {73}


def test_new_target_survives_until_the_coach_follows(coach):
    floor_status(coach, 68)
    coach.engine.command(FLOOR, "95", coach.now)
    coach.wait(5)
    floor_status(coach, 68)
    assert setpoints(coach) == [68, 95]
    coach.wait(20)
    floor_status(coach, 95)
    assert set(setpoints(coach)) <= {95}


@pytest.mark.parametrize("target, keypad", [("73", 86), ("77", 86)])
def test_keypad_change_becomes_the_target(coach, target, keypad):
    floor_status(coach, 77)
    coach.engine.command(FLOOR, target, coach.now)
    coach.wait(21)
    floor_status(coach, keypad)
    assert setpoints(coach)[-1] == keypad


@pytest.mark.parametrize("payload", ["67", "105", "", "nan", "heat"])
def test_target_out_of_range_is_ignored(coach, payload):
    floor_status(coach, 77)
    coach.engine.command(FLOOR, payload, coach.now)
    assert setpoints(coach) == [77]


def test_target_is_restored_before_anything_is_published(coach):
    coach.engine.restoring = True
    floor_status(coach, 77)
    coach.engine.restore("CP/CLIMATE/0", '{"mode":"heat","setpoint":73,"action":"idle"}', coach.now)
    assert coach.take() == []
    coach.engine.restoring = False
    floor_status(coach, 77)
    assert setpoints(coach) == [73]


def test_old_target_does_not_replace_a_new_command(coach):
    coach.engine.command(FLOOR, "80", coach.now)
    coach.engine.restore("CP/CLIMATE/0", '{"setpoint":73}', coach.now)
    floor_status(coach, 77)
    assert setpoints(coach) == [80]


def test_retained_command_is_ignored(coach):
    target = FakeClient()
    service = rvc2ha.Service(coach.engine, FakeClient(), target, clock=lambda: coach.now)
    target.on_message(target, None, message(FLOOR, b"80", retain=True))
    assert service.events.empty()
    target.on_message(target, None, message(FLOOR, b"80"))
    drain(service, coach)
    assert coach.engine.targets["CLIMATE/0"].value == 80


# Discovery

def discover(coach):
    return rvc2ha.Discovery(coach.config).entities()


def entity(coach, name):
    return discover(coach)["homeassistant/{}/config".format(name)]


def test_unique_ids_do_not_change(coach):
    """Home Assistant forgets the history of an entity when its id changes."""
    known = json.loads((ROOT / "tests" / "data" / "tiffin-unique-ids.json").read_text())
    # A device trigger has no id
    assert {t: e["unique_id"] for t, e in discover(coach).items() if "/device_automation/" not in t} == known


def test_every_state_topic_is_published(coach):
    """Guards against an entity that never gets a value, such as Genset for GenSet."""
    config, patterns = coach.config, []
    for rule in config["status"]:
        names = dict(rule.get("names", {}))
        if isinstance(rule.get("instances"), dict):
            names["target"] = {i: t for i, t in rule["instances"].items() if not isinstance(t, list)}
            names["target"].update({t: t for v in rule["instances"].values() if isinstance(v, list) for t in v})
        def words(match):
            known = names.get(match.group(1))
            return "({})".format("|".join(str(v) for v in known.values())) if known else "[^/]+"
        patterns.append(rule.get("base", "CP") + "/" + rvc2ha.PLACEHOLDER.sub(words, rule["topic"]))
    patterns += ["CP/" + item["topic"] for key in ("covers", "climate", "speed_fans") for item in config[key]]
    patterns += ["CP/" + item["topic"] + "/POSITION" for item in config["covers"] if item.get("position")]
    patterns += ["CP/WINDOW_SHADE/({})(/POSITION)?".format("|".join(map(str, config["shades"]["instances"]))),
                 "CP/PANEL/({})".format("|".join(map(str, config["panels"]["groups"]))),
                 "CP/BUTTON/({})".format("|".join(map(str, config["buttons"]))),
                 "CP/" + config["transfer_switch"]["topic"], "CPCOMMAND/POSITION/(LIFT|WINDOW_SHADE|AWNING)/[0-9]+"]
    patterns += ["CP/DIAGNOSTICS/(FAULTS|MISSING|OVERCURRENT|PROBLEMS)", "CP/MODULE/[0-9A-F]{2}"]
    plain = [n for n in range(256) if coach.engine.plain_load(n)]
    patterns.append("CP/DC_DIMMER_STATUS_3/({})".format("|".join(map(str, plain))))
    for topic, e in discover(coach).items():
        for key, value in e.items():
            if key.endswith("_topic") and "command" not in key and key != "availability_topic":
                assert any(re.fullmatch(p, value) for p in patterns), (topic, key, value)


def test_loads_that_are_only_shown(coach):
    """Slides, step, hydraulics and fireplace have a state, and no command does anything."""
    shown = [47, *range(61, 71), 81, 82]
    commands = " ".join(v for e in discover(coach).values() for k, v in e.items() if "command_topic" in k)
    for load in shown:
        e = entity(coach, "binary_sensor/coachproxy/load-{}".format(load))
        assert e["state_topic"] == "CP/DC_DIMMER_STATUS_3/{}".format(load)
        assert not any("command" in key for key in e)
        assert not re.search(r"/{}\b".format(load), commands)


def test_dimmable_light(coach):
    light = entity(coach, "light/coachproxy/1")
    assert light["name"] == "Main Ceiling" and light["device"]["name"] == "Main"
    assert light["brightness_command_topic"] == "CPCOMMAND/DC_DIMMER_COMMAND_2/1/dim"
    assert "brightness_scale" not in entity(coach, "light/coachproxy/13")


def test_cover_entities(coach):
    vent, lift = entity(coach, "cover/coachproxy/vents-1"), entity(coach, "cover/coachproxy/lifts-0")
    assert vent["payload_open"] == "26 --reverse 27 --duration 10"
    assert vent["payload_stop"] == "stop 26 27"
    assert (lift["command_topic"], lift["payload_open"], lift["payload_close"], lift["payload_stop"]) == (
        "CPCOMMAND/LIFT/0", "u", "d", "s")
    assert entity(coach, "cover/coachproxy/shade-3")["payload_close"] == "3 69"


def test_climate_entities(coach):
    floor, pump = entity(coach, "climate/coachproxy/frontfloorclimate"), entity(
        coach, "climate/coachproxy/frontclimate")
    assert (floor["min_temp"], floor["max_temp"], floor["modes"]) == ("68", "104", ["off", "heat"])
    assert floor["temperature_command_topic"] == "CPCOMMAND/FLOOR/SET/0"
    assert "fan_modes" not in floor
    assert pump["modes"] == ["off", "cool", "heat"]
    assert pump["fan_mode_command_topic"] == "CPCOMMAND/CLIMATE/FAN/2"
    assert pump["current_temperature_topic"] == "CP/THERMISTOR_TEMP/Front"


def test_nothing_private_in_the_device(coach):
    assert not any("connections" in e["device"] for e in discover(coach).values())


def test_new_coach_gets_ids_with_its_node(coach):
    coach.config["discovery"] = {"node": "mycoach", "main_device": {"identifiers": "X", "name": "X"},
                                 "availability": False}
    coach.config["switches"] = {5: {"name": "Pump"}}
    switch = entity(coach, "switch/mycoach/switch5")
    assert switch["unique_id"] == "mycoach-switch-switch5"
    assert "availability_topic" not in switch


def test_same_id_twice_is_reported(coach):
    coach.config["lights"][2]["unique_id"] = coach.config["lights"][1]["unique_id"]
    with pytest.raises(rvc2ha.ConfigError, match="used twice"):
        discover(coach)


def test_discovery_and_availability(coach):
    service = rvc2ha.Service(coach.engine, FakeClient(), FakeClient(), clock=lambda: coach.now,
                             discovery=rvc2ha.Discovery(coach.config))
    status = "CP/BRIDGE/STATUS"
    service.on_target(service.target, None, {}, 0)
    service.publish_discovery(coach.now)
    sent = coach.take()
    assert len(sent) == 228 and all(t.startswith("homeassistant/") for t, _ in sent)
    coach.load(1, 0)
    coach.take()
    service.publish_discovery(coach.now)
    service.publish_discovery(coach.now)
    assert coach.take() == [(status, "online")]
    coach.now += 61
    service.publish_discovery(coach.now)
    assert coach.take() == [(status, "offline")]
    coach.load(1, 0)
    coach.take()
    service.publish_discovery(coach.now)
    assert coach.take() == [(status, "online")]
    service.on_target(service.target, None, {}, 0)      # the broker may have lost everything
    service.publish_discovery(coach.now)
    assert len(coach.take()) == 229


def test_dead_bus_at_the_start_is_offline(coach):
    service = rvc2ha.Service(coach.engine, FakeClient(), FakeClient(), clock=lambda: coach.now,
                             discovery=rvc2ha.Discovery(coach.config))
    service.publish_discovery(coach.now)
    assert coach.take() == []
    coach.now += 60
    service.publish_discovery(coach.now)
    assert coach.take() == [("CP/BRIDGE/STATUS", "offline")]


# Commands

class Bus:
    """Collects what the commander sends, decoded with the RV-C spec."""

    def __init__(self, coach, spec):
        self.coach, self.decoder, self.raw = coach, rvc2mqtt.Decoder(spec), []
        self.commander = rvc2ha.Commander(coach.config, lambda *sent: self.raw.append(sent))

    def do(self, topic, payload):
        return self.commander.handle("CPCOMMAND/" + topic, payload, self.coach.now)

    def take(self, *fields):
        sent = [self.decoder.decode(dgn, data) for _, dgn, data in self.raw]
        self.raw.clear()
        return [tuple(message.get(field) for field in fields) for message in sent]


@pytest.fixture
def bus(coach, spec):
    return Bus(coach, spec)


LOAD = ("instance", "desired level", "command definition", "delay/duration")


@pytest.mark.parametrize("payload, data", [
    ("OFF", ["01FFC806FF00FFFF"]), ("0", ["01FFC806FF00FFFF"]), ("100", ["01FFC802FF00FFFF"]),
    ("TOGGLE", ["01FFC805FF00FFFF"]), ("ON", ["01FFC800FF00FFFF", "01FF00150000FFFF", "01FF00040000FFFF"]),
    ("37", ["01FF4A00FF00FFFF", "01FF00150000FFFF", "01FF00040000FFFF"])])
def test_light_commands(bus, payload, data):
    """The bytes that the Perl scripts of CoachProxy send."""
    assert bus.do("DC_DIMMER_COMMAND_2/1/dim", payload) and bus.do("DC_DIMMER_COMMAND_2/1", payload)
    assert [(d, b.hex().upper()) for _, d, b in bus.raw] == [("1FEDB", x) for x in data] * 2


def test_switch_with_ac_load(bus):
    for payload, level in (("100", 100), ("ON", 100), ("0", 0)):
        assert bus.do("DC_DIMMER_COMMAND_2/129", payload)
        assert (210, level) in bus.take("instance", "desired level")
    # An AC load has no toggle command, so the two would get out of step
    assert not bus.do("DC_DIMMER_COMMAND_2/129", "TOGGLE") and not bus.do("DC_DIMMER_COMMAND_2/129", "255")
    assert bus.raw == []


class Motors:
    """The motors of the coach, with where they really are, and the time they need to react."""

    LAG = 0.2

    def __init__(self, coach):
        self.coach, self.sent, self.later, self.on, self.at = coach, [], [], {}, {}
        self.commander = rvc2ha.Commander(coach.config, self.receive)
        self.commander.find_cover, self.commander.show_cover = coach.engine.find_cover, coach.engine.show_cover
        self.loads, self.travel = {}, {}
        for item, cover in coach.engine.covers:
            if item.get("position"):
                self.loads.update({item["open"]: (item["topic"], 1), item["close"]: (item["topic"], -1)})
                self.travel[item["topic"]] = cover.travel
        for n in coach.config["shades"]["instances"]:
            topic = "WINDOW_SHADE/{}".format(n)
            self.travel[topic] = coach.engine.find_cover(topic).travel
        self.at = dict.fromkeys(self.travel, 0.0)

    def receive(self, kind, dgn, data):
        self.sent.append((round(self.coach.now, 2), dgn, data.hex().upper()))
        self.later.append((self.coach.now + self.LAG, dgn, data))

    def do(self, topic, payload):
        return self.commander.handle("CPCOMMAND/" + topic, str(payload), self.coach.now)

    def switch(self, topic, way, until):
        self.on[topic] = (way, until)

    def act(self, dgn, data):
        now, number, command, duration = self.coach.now, data[0], data[3], data[4]
        if dgn == "1FEDF":
            topic = "WINDOW_SHADE/{}".format(number)
            if command == 4:
                self.on.pop(topic, None)
            else:
                self.on[topic] = ({133: 1, 69: -1}[command], now + duration)
            self.coach.can(dgn, data.hex())
            return
        topic, way = self.loads[number]
        if command == 1:
            assert topic not in self.on or self.on[topic][0] == way, "both loads on"
            self.on[topic] = (way, now + duration)
            self.coach.load(number, 100)
        elif command == 3:
            if topic in self.on and self.on[topic][0] == way:
                del self.on[topic]
            self.coach.load(number, 0)

    def wait(self, seconds, poll=True):
        for _ in range(round(seconds * 20)):
            self.coach.now += 0.05
            now = self.coach.now
            due, self.later = [x for x in self.later if x[0] <= now], [x for x in self.later if x[0] > now]
            for _, dgn, data in due:
                self.act(dgn, data)
            for topic, (way, until) in list(self.on.items()):
                step = 0.05 / self.travel[topic]["opening" if way > 0 else "closing"]
                self.at[topic] = min(max(self.at[topic] + way * step, 0), 1)
                if now >= until:
                    del self.on[topic]
                    for load, (name, direction) in self.loads.items():
                        if (name, direction) == (topic, way):
                            self.coach.load(load, 0)
            self.coach.engine.poll(now)
            if poll:
                self.commander.poll(now)

    def home(self, topic):
        assert self.do("POSITION/" + topic, 0)
        self.wait(35)
        self.sent.clear()
        self.coach.take()


MOVABLE = ["LIFT/0", "LIFT/1", "WINDOW_SHADE/1", "WINDOW_SHADE/2", "AWNING/121"] + [
    "WINDOW_SHADE/{}".format(n) for n in (3, 4, 5, 6, 17, 18, 19, 20, 21, 22, 23)]


@pytest.fixture
def motors(coach):
    return Motors(coach)


@pytest.mark.parametrize("topic", MOVABLE)
def test_moves_to_a_position(motors, topic):
    motors.home(topic)
    for wanted in (10, 50, 95, 90, 30, 5, 0, 100):
        assert motors.do("POSITION/" + topic, wanted)
        motors.wait(35)
        assert topic not in motors.on
        assert abs(100 * motors.at[topic] - wanted) <= 2, wanted
        sent = motors.coach.take()
        assert abs([int(p) for t, p in sent if t == "CP/" + topic + "/POSITION"][-1] - wanted) <= 2
        assert [p for t, p in sent if t == "CP/" + topic][-1] == ("open" if wanted else "closed")


@pytest.mark.parametrize("topic", ["LIFT/0", "WINDOW_SHADE/5"])
def test_the_motor_stops_by_itself_when_this_program_does_not(motors, topic):
    motors.home(topic)
    motors.do("POSITION/" + topic, 50)
    motors.wait(35, poll=False)
    seconds = motors.travel[topic]["opening"]
    assert topic not in motors.on and motors.at[topic] <= 0.5 + 3.1 / seconds


def test_shutdown_stops_a_movement_to_a_position(motors):
    motors.home("LIFT/0")
    motors.do("POSITION/LIFT/0", 50)
    motors.wait(5)
    motors.commander.close()
    motors.wait(1)
    assert "LIFT/0" not in motors.on
    motors.do("LIFT/0", "u")
    motors.wait(5)
    motors.commander.close()            # all the way is safe without this program
    motors.wait(1)
    assert "LIFT/0" in motors.on


def test_new_position_while_moving(motors):
    motors.home("LIFT/0")
    for wanted, seconds in ((90, 14), (60, 2), (20, 30)):
        motors.do("POSITION/LIFT/0", wanted)
        motors.wait(seconds)
    assert abs(motors.at["LIFT/0"] - 0.2) <= 0.02


@pytest.mark.parametrize("topic, command, payload, end", [
    ("LIFT/0", "LIFT/0", "u", 1), ("LIFT/0", "LIFT/0", "d", 0), ("LIFT/0", "LIFT/0", "s", None),
    ("WINDOW_SHADE/4", "WINDOW_SHADE/4", "4 133", 1), ("WINDOW_SHADE/4", "WINDOW_SHADE/4", "4 4", None)])
def test_a_button_replaces_the_position(motors, topic, command, payload, end):
    motors.home(topic)
    motors.do("POSITION/" + topic, 80)
    motors.wait(3)
    before = motors.at[topic]
    assert motors.do(command, payload)
    motors.wait(35)
    assert abs(motors.at[topic] - (before if end is None else end)) <= 0.03


def test_wall_switch_sends_it_back_during_a_movement(motors):
    """The stop at the position must not stop what someone else wants."""
    motors.home("LIFT/0")
    motors.do("POSITION/LIFT/0", 50)
    motors.wait(5)
    motors.act("1FEDB", bytes([43, 255, 0, 3, 0, 0, 255, 255]))
    motors.act("1FEDB", bytes([44, 255, 200, 1, 30, 0, 255, 255]))
    motors.wait(35)
    assert motors.at["LIFT/0"] == 0


def test_unknown_position_starts_from_closed(motors):
    motors.at["WINDOW_SHADE/4"] = 0.7
    motors.do("POSITION/WINDOW_SHADE/4", 40)
    motors.wait(45)
    assert abs(motors.at["WINDOW_SHADE/4"] - 0.4) <= 0.02


def test_too_small_a_step_shows_the_real_position(motors):
    motors.home("LIFT/0")
    motors.do("POSITION/LIFT/0", 50)
    motors.wait(20)
    motors.coach.take(), motors.sent.clear()
    assert motors.do("POSITION/LIFT/0", 51 if motors.coach.engine.find_cover("LIFT/0").where(0) >= 0.5 else 50)
    assert not motors.sent and len(positions(motors.coach, "LIFT/0")) == 1


@pytest.mark.parametrize("topic, payload", [
    ("VENT/1", 50), ("LIFT/9", 50), ("WINDOW_SHADE/99", 50), ("DC_DIMMER_STATUS_3/1", 50), ("", 50),
    ("LIFT/0", -1), ("LIFT/0", 101), ("LIFT/0", "nan"), ("LIFT/0", "half"), ("LIFT/0", "")])
def test_wrong_positions_are_refused(motors, topic, payload):
    assert not motors.do("POSITION/" + topic, payload) and motors.sent == [] and motors.commander.moves == {}


def test_cover_never_has_both_loads_on(bus):
    assert bus.do("DC_DIMMER_PAIR", "26 --reverse 27 --duration 10")
    first, second = bus.take(*LOAD)
    assert first[:2] == (27, 0) and "off" in first[2]
    assert second[:2] == (26, 100) and second[3] == 10
    assert bus.do("DC_DIMMER_PAIR", "stop 26 27")
    assert [m[:2] for m in bus.take(*LOAD)] == [(26, 0), (27, 0)]


def test_lift(bus):
    assert bus.do("LIFT/0", "u") and bus.do("LIFT/0", "d") and bus.do("LIFT/0", "s")
    assert [m[:2] for m in bus.take(*LOAD)] == [(44, 0), (43, 100), (43, 0), (44, 100), (43, 0), (44, 0)]


def test_repeating_a_command_does_not_toggle(bus):
    for topic, payload in (("LIFT/0", "u"), ("CEILINGFAN", "1"), ("PASSFAN", "ON")):
        assert bus.do(topic, payload)
    assert not any(data[3] == rvc2ha.Commander.TOGGLE for _, _, data in bus.raw)


def test_fan_speeds(bus):
    assert bus.do("PASSFAN", "2") and bus.do("PASSFAN", "OFF")
    assert [m[:2] for m in bus.take(*LOAD)] == [(90, 0), (89, 100), (90, 0), (89, 0)]


def test_locks_one_after_the_other(bus):
    assert bus.do("LOCK/6", "LOCK")
    assert [d[:2].hex() for _, _, d in bus.raw] == ["0201"]
    bus.commander.poll(bus.coach.now + 1)
    assert len(bus.raw) == 1
    bus.commander.poll(bus.coach.now + 2)
    assert [d[:2].hex() for _, _, d in bus.raw] == ["0201", "0301"]


def test_unlock_cancels_the_rest_of_lock(bus):
    assert bus.do("LOCK/6", "LOCK") and bus.do("LOCK/6", "UNLOCK")
    bus.commander.poll(bus.coach.now + 60)
    assert [d[:2].hex() for _, _, d in bus.raw] == ["0201", "0200", "0300"]


def test_shade_command(bus):
    assert bus.do("WINDOW_SHADE/3", "3 133") and bus.do("WINDOW_SHADE/3", "3 4")
    assert [d.hex().upper() for _, _, d in bus.raw] == ["03FFC8850E00FFFF", "03FF00040000FFFF"]


def custom(spec, **sections):
    """A small coach with these sections: (coach, bus)."""
    config = dict({"version": 1, "loads": {"dgn": "DC_DIMMER_STATUS_3"}}, **sections)
    rvc2ha.check_config(config)
    coach = Coach(spec, config)
    return coach, Bus(coach, spec)


def render(template, state):
    """What Home Assistant gets from a template."""
    jinja2 = pytest.importorskip("jinja2")
    return jinja2.Environment().from_string(template).render(value_json=state, value=state)


@pytest.mark.parametrize("mode, shown", [("off", "off"), ("cool", "cool"), ("heat", "heat"), ("aux heat", "heat"),
                                         ("fan only", "None"), ("auto", "None"), (None, "None")])
def test_only_modes_that_home_assistant_knows(coach, mode, shown):
    zones = [e for t, e in discover(coach).items() if "/climate/" in t]
    for zone in zones:
        assert render(zone["mode_state_template"], {"mode": mode}) == shown
        assert shown in zone["modes"] + ["None"] or shown == "cool"
    fan = next(z for z in zones if "fan_modes" in z)["fan_mode_state_template"]
    assert [render(fan, {"fanmode": x}) for x in ("auto", "low", "off", None)] == ["auto", "low", "None", "None"]


@pytest.mark.parametrize("data, shown", [
    ("0111000005000054", "ON"), ("0110000004000044", "OFF"), ("0110000004000004", "OFF")])
def test_electric_element_of_the_aquahot(coach, data, shown):
    """Recorded on the coach. Its output status stays off, also when the element is on."""
    entity = next(e for t, e in discover(coach).items() if "/aquahotelectricelement/" in t)
    message = json.loads(json.dumps(coach.decoder.decode("1FE99", bytes.fromhex(data))))
    assert render(entity["value_template"], message) == shown


def test_sensors_expire_when_the_source_is_silent(coach):
    found = {t.split("/", 1)[1][:-7]: e for t, e in discover(coach).items()}
    for key in ("sensor/coachproxy/tanks-0", "sensor/coachproxy/housebattery", "binary_sensor/coachproxy/digital-input-30",
                "sensor/coachproxy/frontheatpumpfanspeed"):
        assert found[key]["expire_after"] == 120, key
    # The coach only reports these when they change, or it may be silent about them
    for key in ("binary_sensor/coachproxy/batterymerge", "sensor/coachproxy/shorevoltage1", "sensor/coachproxy/gensetphase1",
                "sensor/coachproxy/shorephase1", "binary_sensor/coachproxy/load-47", "sensor/coachproxy/atssource"):
        assert "expire_after" not in found[key], key
    assert all("expire_after" not in e for t, e in found.items() if not t.startswith(("sensor", "binary_sensor")))


def test_repeats_come_before_a_sensor_expires(coach):
    """A tank that does not change is repeated in time, and no longer once it is silent."""
    sent = []
    for second in range(200):
        coach.now += 1
        if second < 100:
            coach.can("1FFB7", "000414FFFFFFFFFF")
        else:
            coach.can("1FFB7", "010414FFFFFFFFFF")       # another tank, so that the coach is there
        coach.engine.poll(coach.now)
        sent += [second for topic, _ in coach.take() if topic == "CP/TANK/0"]
    assert max(b - a for a, b in zip(sent, sent[1:])) <= 31 and 100 <= max(sent) < 170


def test_lock_that_is_locked_already_is_locked_again(coach):
    """The coach can be wrong about a lock that was turned by hand."""
    sent = []
    commander = rvc2ha.Commander(coach.config, lambda kind, dgn, data: sent.append((dgn, data.hex().upper())))
    coach.engine.feed("LOCK_STATUS", {"instance": 1, "lock status definition": "locked"}, coach.now)
    for payload in ("LOCK", "LOCK", "UNLOCK"):
        assert commander.handle("CPCOMMAND/LOCK/1", payload, coach.now)
    assert sent == [("1FEE4", "0101FFFFFFFFFFFF")] * 2 + [("1FEE4", "0100FFFFFFFFFFFF")]


def test_texts_of_sensors(coach):
    found = {e["name"]: e for t, e in discover(coach).items() if "/sensor/" in t}
    assert found["Front AC"]["options"] == ["on", "shed", "off"] and found["Front AC"]["device_class"] == "enum"
    assert found["Source"]["options"] == ["Shore", "GenSet"]
    assert found["Runtime"]["state_class"] == "total_increasing"
    for e in found.values():        # Home Assistant refuses these together
        assert ("options" in e) == (e.get("device_class") == "enum")
        assert not ("options" in e and ("state_class" in e or "unit_of_measurement" in e))


def test_groups_and_locks(coach):
    found = discover(coach)
    order = list(found)
    for name, members in (("All Panels", 8), ("All Lock", 2)):
        topic, whole = next((t, e) for t, e in found.items() if e.get("name") == name)
        parts = [t for t, e in found.items() if e.get("unique_id") in whole["group"]]
        assert len(parts) == len(whole["group"]) == members and topic not in parts
        assert max(map(order.index, parts)) < order.index(topic)        # described first
    # Both buttons of a lock stay usable: it can also be turned by hand, which the coach does not see
    assert all(e["optimistic"] == "true" and e["state_topic"] for t, e in found.items() if "/lock/" in t)
    assert all(e["origin"]["name"] == "rvc2ha" for e in found.values())


def test_buttons(spec):
    """A real press of the bedroom switch, recorded on a 2018 Tiffin Allegro Bus."""
    config = {"version": 1, "buttons": {2: {"name": "Bedroom Light Switch", "device": "Bedroom"}},
              "discovery": {"node": "n", "main_device": {"identifiers": "x", "name": "Coach"}}}
    rvc2ha.check_config(config)
    states, events = [], []
    engine = rvc2ha.Engine(config, rvc2ha.Publisher(lambda *a: states.append(a), send_once=lambda *a: events.append(a)))
    decoder = rvc2mqtt.Decoder(spec)
    for data in ("FEDB02C8010AFFFF", "FEDB02C8010AFFFF", "FEDB03C8010AFFFF"):      # 3 is not in the file
        engine.feed("DIGITAL_INPUT_EVENT", decoder.decode("1E20A", bytes.fromhex(data)), 1000)
    assert events == [("CP/BUTTON/2", '{"event_type":"press"}')] * 2
    engine.poll(1040)
    engine.publisher.resend()
    engine.poll(1041)
    assert len(events) == 2 and not states                      # never repeated
    found = rvc2ha.Discovery(config).entities()
    event = found["homeassistant/event/n/button-2/config"]
    trigger = found["homeassistant/device_automation/n/button-2/config"]
    assert (event["name"], event["event_types"]) == ("Bedroom Light Switch", ["press"])
    assert event["device"] == trigger["device"] and event["device"]["name"] == "Bedroom"
    assert event["state_topic"] == trigger["topic"] == "CP/BUTTON/2" and trigger["payload"] == "press"


def test_reversed_shade(spec):
    """Coaches before 2018. window_shade.pl sends 69 for up and 133 for down."""
    coach, bus = custom(spec, shades={"topic": "WINDOW_SHADE/{instance}", "reverse": True, "instances": {
        3: {}, 4: {"reverse": False}}})
    assert bus.do("WINDOW_SHADE/3", "3 133") and bus.do("WINDOW_SHADE/3", "3 69") and bus.do("WINDOW_SHADE/3", "3 4")
    assert bus.do("WINDOW_SHADE/4", "4 133")
    assert [d.hex().upper() for _, _, d in bus.raw] == [
        "03FFC8451E00FFFF", "03FFC8851E00FFFF", "03FF00040000FFFF", "04FFC8851E00FFFF"]
    for data in ("03FFC8451E00FFFF", "03FFC8851E00FFFF"):
        coach.can("1FEDF", data)
    assert [state for _, state in coach.take()] == ["opening", "closing"]
    coach.engine.feed("WINDOW_SHADE_CONTROL_STATUS", {
        "instance": 3, "motor status definition": "active", "forward status definition": "inactive",
        "reverse status definition": "active"}, coach.now)
    assert coach.take() == [("CP/WINDOW_SHADE/3", "opening")]


def test_lock_with_two_loads(spec):
    """Coaches from 2019 on. The bytes of dc_dimmer_pair.pl, with --command 1 --duration 1."""
    coach, bus = custom(spec, locks={6: {"name": "Cargo", "lock_load": 123, "unlock_load": 124}})
    assert bus.do("LOCK/6", "LOCK") and bus.do("LOCK/6", "UNLOCK")
    assert [(d, b.hex().upper()) for _, d, b in bus.raw] == [("1FEDB", data) for data in (
        "7CFF00030000FFFF", "7BFFC8010100FFFF", "7BFF00030000FFFF", "7CFFC8010100FFFF")]
    for load, level in ((123, 100), (123, 0), (124, 100), (124, 0)):
        coach.load(load, level)
    assert coach.take() == [("CP/LOCK/6", "LOCKED"), ("CP/LOCK/6", "UNLOCKED")]


@pytest.mark.parametrize("lock", [
    {"lock_load": 123}, {"lock_load": 123, "unlock_load": 124, "instances": [1]}, {"lock_load": 123, "unlock_load": 123}])
def test_lock_loads_are_checked(spec, lock):
    with pytest.raises(rvc2ha.ConfigError):
        custom(spec, locks={6: dict(lock, name="Cargo")})


def test_floor_that_accepts_any_temperature(spec):
    """2015 and 2016. The bytes of floor_heat.pl direct."""
    _, bus = custom(spec, climate=[{"topic": "CLIMATE/1", "thermostat": 1, "ambient": 1, "range": [72, 104],
                                    "command": "FLOOR/{what}/1"}])
    assert bus.do("FLOOR/SET/1", "88") and bus.do("FLOOR/MODE/1", "heat") and bus.do("FLOOR/MODE/1", "off")
    assert [(d, b.hex().upper()) for _, d, b in bus.raw] == [("1FEF9", data) for data in (
        "01FFFF0326FFFF00", "01F2FFFFFFFFFF00", "01F0FFFFFFFFFF00")]
    assert not bus.do("FLOOR/SET/1", "71") and not bus.do("FLOOR/SET/1", "105") and not bus.do("FLOOR/SET/1", "x")


def test_panel_command(bus):
    assert bus.do("PANEL/144", "50")
    assert [(d, b.hex().upper()) for _, d, b in bus.raw] == [("1FED9", "FF9064FFFFFF00FF")]


@pytest.mark.parametrize("zone, instances", [(2, [2, 5]), (3, [3]), (4, [4, 6]), (6, [6])])
def test_temperature_goes_to_the_linked_zone(bus, zone, instances):
    assert bus.do("CLIMATE/SET/{}".format(zone), "70")
    sent = bus.take("instance", "setpoint temp heat F", "setpoint temp cool F")
    assert [m[0] for m in sent] == instances
    # The thermostat shows whole degrees, rounded down
    assert all(int(m[1]) == int(m[2]) == 70 for m in sent)


def test_climate_mode_and_fan(bus):
    assert bus.do("CLIMATE/MODE/2", "cool") and bus.do("CLIMATE/FAN/2", "low")
    assert bus.take("operating mode definition")[0] == ("cool",)
    assert not bus.do("CLIMATE/MODE/5", "cool") and not bus.do("CLIMATE/FAN/5", "low")
    assert bus.do("FLOOR/MODE/0", "heat")
    assert [d.hex().upper() for _, _, d in bus.raw] == ["00F2FFFFFFFFFF00"]


@pytest.mark.parametrize("topic, payload", [
    ("DC_DIMMER_COMMAND_2/0", "OFF"), ("DC_DIMMER_COMMAND_2/255", "OFF"), ("DC_DIMMER_COMMAND_2/", "OFF"),
    ("DC_DIMMER_COMMAND_2/26", "100"),              # belongs to a vent, which must not run both ways
    ("DC_DIMMER_COMMAND_2/84", "100"),              # starts the generator
    ("DC_DIMMER_COMMAND_2/1", "101"), ("DC_DIMMER_COMMAND_2/1", "-1"), ("DC_DIMMER_COMMAND_2/1", "nan"),
    ("DC_DIMMER_COMMAND_2/1", ""), ("DC_DIMMER_COMMAND_2/1", "50; reboot"), ("DC_DIMMER_COMMAND_2/1/x", "ON"),
    ("DC_DIMMER_COMMAND_2/\u0661", "ON"),
    ("DC_DIMMER_PAIR", "26 --reverse 30 --duration 10"), ("DC_DIMMER_PAIR", "0 --reverse 0"),
    ("DC_DIMMER_PAIR", "stop 26 27; reboot"), ("DC_DIMMER_PAIR", "stop 1 2"),
    ("LIFT/2", "u"), ("LIFT/0", "$(reboot)"), ("LOCK/3", "LOCK"), ("LOCK/1", "lock"),
    ("WINDOW_SHADE/3", "4 133"), ("WINDOW_SHADE/3", "3 34"), ("WINDOW_SHADE/99", "99 133"),
    ("PANEL/1", "50"), ("CEILINGFAN", "3"), ("CLIMATE/SET/2", "120"), ("CLIMATE/SET/0", "70"),
    ("CLIMATE/{what}/2", "70"), ("FLOOR/SET/0", "110"), ("FLOOR/SET/0", "x"), ("FLOOR/SET/2", "73"), ("GENERATOR", "start"), ("GENERATOR", "1"), ("OTHER", "1")])
def test_refused_commands(bus, topic, payload):
    assert not bus.do(topic, payload)
    bus.commander.poll(bus.coach.now + 60)
    assert bus.raw == []


def test_rvc2mqtt_accepts_every_command(bus, spec):
    for topic, payload in (("DC_DIMMER_COMMAND_2/129", "100"), ("DC_DIMMER_PAIR", "26 --reverse 27"),
                           ("LOCK/1", "LOCK"), ("WINDOW_SHADE/3", "3 69"), ("PANEL/126", "100"),
                           ("CLIMATE/SET/2", "70")):
        assert bus.do(topic, payload)
    allowed = rvc2mqtt.allowed_dgns(bus.decoder, "commands")
    for _, dgn, data in bus.raw:
        sent = rvc2mqtt.parse_command(rvc2ha.transmit_topic("RVC", dgn), data.hex().encode(), bus.decoder, allowed)
        assert sent == (6, int(dgn, 16), 0xFE, data) and len(data) == 8


@pytest.mark.parametrize("load", [0, 255, 251])
def test_all_loads_at_once_cannot_be_configured(load):
    for change in (lambda c: c["lights"].update({load: {"name": "X"}}),
                   lambda c: c["covers"][0].update(open=load)):
        config = copy.deepcopy(rvc2ha.load_config(TIFFIN))
        change(config)
        with pytest.raises(rvc2ha.ConfigError, match="must be 1 to 250"):
            rvc2ha.check_config(config)


def test_command_options():
    assert rvc2ha.parse_args([]).commands == set()
    assert "generator" not in rvc2ha.parse_args(["--commands", "all"]).commands
    assert rvc2ha.parse_args(["--commands", "all,generator"]).commands == set(rvc2ha.Commander.TYPES)
    assert rvc2ha.parse_args(["--commands", "loads, locks"]).commands == {"loads", "locks"}
    assert rvc2ha.parse_args(["--shadow", "TEST"]).commands == set()
    assert rvc2ha.parse_args(["--shadow", "TEST", "--commands", "loads"]).commands == {"loads"}
    for wrong in (["--commands", "lights"], ["--commands", "all", "--dry-run"]):
        with pytest.raises(SystemExit):
            rvc2ha.parse_args(wrong)


# Lights that the coach switches on by itself

LIGHT_ON = ("1FEDB", "02FFC8017800FFFF")     # the coach: on for 120 seconds
PANEL_ON = ("1FED9", "FF81C8FFFFFF00FF")
DIMMED = ("1FED9", "FF8102FFFFFF00FF")
OFF = ("1FEDB", "02FFC803FF00FFFF")


class Door:
    def __init__(self, coach, bus):
        self.coach, self.bus, self.start = coach, bus, coach.now
        for name, handler in (("DC_DIMMER_STATUS_3", "light_status"), ("DC_DIMMER_COMMAND_2", "light_command"),
                              ("DIGITAL_INPUT_STATUS", "door_input"), ("GENERIC_INDICATOR_COMMAND", "panel_command")):
            coach.engine.on(name, getattr(bus.commander, handler))
        self.input(0)

    def input(self, position):
        self.coach.can("1E210", "1E{:02X}FFFFFFFFFFFF".format(position))

    def light(self, level, command=2, duration=255):
        self.coach.can("1FEDA", "027C{:02X}FC{:02X}{:02X}04FF".format(level * 2, duration, command))

    def open(self, status=True, other=None):
        """What was recorded when the door was opened. Returns [(ms, message)]"""
        begin, sent = self.coach.now, []
        self.bus.raw.clear()
        for ms in range(0, 1000):
            self.coach.now = begin + ms / 1000
            if ms == 0:
                self.input(1)
            if ms in (8, 258, 508):
                self.coach.can(*LIGHT_ON)
                self.coach.can(*PANEL_ON)
            if status and ms in (11, 261, 511):
                self.light(100, 1, 120)
            if other and ms == other[0]:
                other[1]()
            if self.bus.commander.due() <= self.coach.now:
                self.bus.commander.poll(self.coach.now)
            sent += [(ms, (dgn, data.hex().upper())) for kind, dgn, data in self.bus.raw if kind == "auto_off"]
            assert len(self.bus.raw) <= 4
            self.bus.raw.clear()
        self.input(0)
        self.coach.now += 5
        return sent


@pytest.fixture
def door(coach, bus):
    return Door(coach, bus)


ANSWERS = [(8, DIMMED), (258, DIMMED), (508, DIMMED)]


@pytest.mark.parametrize("status", [True, False])
def test_entry_light_goes_off_when_the_coach_is_done(door, status):
    for _ in range(2):
        assert door.open(status) == ANSWERS + [(600, OFF), (600, DIMMED)]
        door.light(0, 3)


@pytest.mark.parametrize("level, command, answer", [
    (100, 2, ["02FFC802FF00FFFF"]),
    (40, 4, ["02FF5000FF00FFFF", "02FF00150000FFFF", "02FF00040000FFFF"])])
def test_entry_light_that_was_on_stays_on(door, level, command, answer):
    door.light(level, command)
    for status in (True, False):
        assert door.open(status) == ANSWERS + [(600, ("1FEDB", data)) for data in answer] + [(600, DIMMED)]
        door.light(level, command)
    door.light(0, 6)        # switched off by the user
    assert door.open()[-2:] == [(600, OFF), (600, DIMMED)]


def test_light_switched_on_by_the_user_meanwhile_stays_on(door):
    assert door.open(other=(560, lambda: door.light(100))) == ANSWERS + [(600, DIMMED)]


def test_only_the_panel_when_the_coach_leaves_the_light_alone(coach, door):
    door.input(1)
    coach.can(*PANEL_ON)
    door.bus.commander.poll(coach.now + 0.6)
    assert [(dgn, data.hex().upper()) for _, dgn, data in door.bus.raw] == [DIMMED, DIMMED]


def test_light_is_left_alone_without_the_door(coach, door):
    for level, command, duration in ((100, 2, 255), (100, 1, 255), (100, 1, 0), (30, 0, 255), (0, 3, 255),
                                     (100, 1, 120)):
        door.light(level, command, duration)
    coach.can(*PANEL_ON)            # the user wants a bright panel
    door.input(0)
    assert door.bus.raw == [] and door.bus.commander.due() == float("inf")


def test_a_door_that_is_open_at_the_start(coach, bus):
    door = Door(coach, bus)
    bus.commander.inputs.clear()
    door.input(1)
    door.input(1)
    assert bus.commander.due() == float("inf")
    door.input(0)
    door.input(1)
    assert bus.commander.due() == pytest.approx(coach.now + 0.6)


@pytest.mark.parametrize("retained, last", [("100", "02FFC802FF00FFFF"), ("0", "02FFC803FF00FFFF"),
                                            ("x", "02FFC803FF00FFFF")])
def test_entry_light_after_a_restart(door, retained, last):
    door.bus.commander.restore("CP/DC_DIMMER_STATUS_3/2", retained)
    door.bus.commander.restore("CP/DC_DIMMER_STATUS_3/3", "50")
    assert door.open()[-2:] == [(600, ("1FEDB", last)), (600, DIMMED)]


def test_auto_off_without_an_input(coach, door):
    del coach.config["auto_off"][0]["input"], coach.config["auto_off"][0]["panel"]
    (ms, message), = door.open()
    assert message == OFF and ms == pytest.approx(608, abs=1)     # from the first command


def test_auto_off_is_optional(coach, door):
    del coach.config["auto_off"]
    rvc2ha.check_config(coach.config)
    assert door.open() == []
    assert rvc2ha.parse_args([]).commands == set()
    assert rvc2ha.parse_args(["--commands", "loads"]).commands == {"loads"}


@pytest.mark.parametrize("change, message", [
    ({"load": 0}, "load must be 1 to 250"), ({"load": 255}, "load must be 1 to 250"),
    ({"load": 43}, "not in lights"), ({"delay": "x"}, "delay must be"), ({"panel_level": 101}, "panel_level must be"),
    ({"panel": 255}, "panel must be"), ({"wait": 1}, "unknown wait")])
def test_wrong_auto_off(change, message):
    config = copy.deepcopy(rvc2ha.load_config(TIFFIN))
    config["auto_off"][0].update(change)
    with pytest.raises(rvc2ha.ConfigError, match=message):
        rvc2ha.check_config(config)


# Generator

START, STOP = 83, 84


class Engine:
    """A generator with two buttons. It keeps the time limits, as the coach does."""

    def __init__(self, coach, bus, cranks=4):
        self.coach, self.bus, self.cranks = coach, bus, cranks
        self.generator = bus.commander.generator
        self.pressed, self.log, self.state, self.reports, self.began = {}, [], "stopped", True, coach.now
        self.run(1)

    def sync(self):
        for kind, dgn, data in self.bus.raw:
            assert (kind, dgn) == ("generator", "1FEDB")
            load, command, duration = data[0], data[3], data[4]
            if command == rvc2ha.Commander.ON_DURATION:
                assert duration < 60        # never without a limit
                self.pressed[load] = self.coach.now + duration
                self.log.append((round(self.coach.now - self.began), "press", load))
            else:
                assert command == rvc2ha.Commander.STOP
                if self.pressed.pop(load, None):
                    self.log.append((round(self.coach.now - self.began), "release", load))
        self.bus.raw.clear()
        assert len(self.pressed) < 2        # never both buttons

    def do(self, payload):
        done = self.bus.do("GENERATOR", payload)
        self.sync()
        return done

    def run(self, seconds, program=True):
        cranking = 0
        for _ in range(int(seconds * 4)):
            self.coach.now += 0.25
            self.pressed = {k: t for k, t in self.pressed.items() if t > self.coach.now}
            if START in self.pressed and self.state in ("stopped", "cranking"):
                self.state, cranking = "cranking", cranking + 0.25
                if self.cranks is not None and cranking >= self.cranks:
                    self.state = "running"
            elif self.state == "cranking":
                self.state, cranking = "stopped", 0
            elif STOP in self.pressed and self.state == "running":
                self.state = "stopped"
            if program:
                if self.reports:
                    self.generator.status({"status definition": self.state}, self.coach.now)
                self.bus.commander.poll(self.coach.now)
                self.sync()


@pytest.fixture
def genset(coach, bus):
    return Engine(coach, bus)


def test_generator_start_and_stop(genset):
    genset.began = genset.coach.now
    assert genset.do("start")
    genset.run(60)
    assert genset.state == "running" and genset.pressed == {}
    assert genset.log == [(0, "press", STOP), (5, "release", STOP), (6, "press", START), (10, "release", START)]
    genset.log.clear()
    assert genset.do("stop")
    genset.run(60)
    assert genset.state == "stopped" and genset.pressed == {}
    assert [entry[1:] for entry in genset.log] == [("press", STOP), ("release", STOP)]


def test_generator_start_bytes(coach, bus):
    """As the Perl script, except for the time limit."""
    bus.commander.generator.status({"status definition": "stopped"}, coach.now)
    assert bus.do("GENERATOR", "start")
    for _ in range(8):
        coach.now += 1
        bus.commander.generator.status({"status definition": "stopped"}, coach.now)
    assert [data.hex().upper() for _, _, data in bus.raw] == [
        "54FFC8010700FFFF", "54FFC804FF00FFFF", "53FFC8012000FFFF"]


def test_generator_that_does_not_start(genset):
    genset.cranks = None
    genset.began = genset.coach.now
    genset.do("start")
    genset.run(120)
    assert genset.log[-2:] == [(6, "press", START), (36, "release", START)]
    assert genset.pressed == {} and genset.generator.phase is None


@pytest.mark.parametrize("after", [0, 3, 5.5, 8])
def test_stop_cancels_a_start(genset, after):
    genset.do("start")
    genset.run(after)
    assert genset.do("stop")
    assert START not in genset.pressed
    genset.run(90)
    assert genset.state == "stopped" and genset.pressed == {}
    assert ("press", START) not in [entry[1:] for entry in genset.log if entry[0] > after + 2]


@pytest.mark.parametrize("after", [2, 8])
def test_silent_generator_aborts_a_start(genset, after):
    genset.do("start")
    genset.run(after)
    genset.reports = False
    genset.run(7)
    assert genset.pressed == {} and genset.generator.phase is None
    assert not genset.do("start")


@pytest.mark.parametrize("after, load", [(2, STOP), (8, START)])
def test_button_is_released_when_the_program_dies(genset, after, load):
    genset.cranks = None
    genset.do("start")
    genset.run(after)
    assert load in genset.pressed
    genset.run(35, program=False)
    assert genset.pressed == {}


@pytest.mark.parametrize("after", [2, 8])
def test_buttons_are_released_at_shutdown(genset, after):
    genset.do("start")
    genset.run(after)
    assert genset.pressed
    genset.bus.commander.close()
    genset.sync()
    assert genset.pressed == {}
    genset.bus.commander.close()
    assert genset.bus.raw == []


def test_generator_fault_aborts_a_start(genset):
    genset.do("start")
    genset.run(8)
    genset.state = "fault"
    genset.run(1)
    assert genset.pressed == {} and genset.generator.phase is None


def test_generator_can_start_after_a_fault(genset):
    genset.state = "fault"
    genset.run(1)
    assert genset.do("start")
    genset.run(8)
    assert START in genset.pressed


@pytest.mark.parametrize("state", ["cranking", "priming", "preheat", "configuration mode", None])
def test_generator_is_not_started_while_it_is_busy(coach, bus, state):
    bus.commander.generator.status({"status definition": state}, coach.now)
    assert not bus.do("GENERATOR", "start")
    assert bus.raw == []


def test_running_generator_is_not_started_again(genset):
    genset.state = "running"
    genset.run(1)
    assert genset.do("start")
    genset.run(60)
    assert genset.log == []


def test_second_start_is_ignored(genset):
    genset.do("start")
    assert not genset.do("start")
    genset.run(60)
    assert len([entry for entry in genset.log if entry[1:] == ("press", START)]) == 1


def test_stop_works_without_a_state(coach, bus):
    assert bus.do("GENERATOR", "stop")
    assert [(data[0], data[3], data[4]) for _, _, data in bus.raw] == [(START, 4, 255), (STOP, 1, 32)]
    bus.raw.clear()
    bus.commander.poll(coach.now + 29)
    assert bus.raw == []
    bus.commander.poll(coach.now + 30)
    assert [(data[0], data[3]) for _, _, data in bus.raw] == [(START, 4), (STOP, 4)]


# Floors with fixed steps

STEPS = [68, 77, 86, 95, 104]


class Floor:
    """The coach side of a floor: it takes steps, and reports every 5 seconds."""

    def __init__(self, coach, bus, controlled=True, answers=True):
        self.coach, self.bus, self.answers = coach, bus, answers
        self.at, self.mode, self.measured, self.sensor, self.steps = 68, "heat", 70.0, True, []
        self.engine, self.target = coach.engine, coach.engine.targets["CLIMATE/0"]
        self.engine.step, self.target.controlled = self.step, controlled
        self.engine.restoring = False

    def step(self, zone, count):
        self.bus.commander.step(zone, count)
        self.steps.append(count)
        if self.answers:
            self.at = STEPS[STEPS.index(self.at) + count]

    def set(self, value):
        self.engine.command("CPCOMMAND/FLOOR/SET/0", str(value), self.coach.now)

    def run(self, seconds):
        for _ in range(0, seconds, 5):
            self.coach.now += 5
            if self.sensor:
                self.engine.feed("THERMOSTAT_AMBIENT_STATUS",
                                 {"instance": 0, "ambient temp F": self.measured}, self.coach.now)
            self.engine.feed("THERMOSTAT_STATUS_1", {
                "instance": 0, "operating mode definition": self.mode,
                "setpoint temp heat F": self.at + 0.4}, self.coach.now)


@pytest.fixture
def heated(coach, bus):
    floor = Floor(coach, bus)
    floor.run(10)
    return floor


def test_floor_is_held_between_two_steps(heated):
    heated.set(73)
    seen = []
    for _ in range(2000):
        heated.measured += 0.05 if heated.measured < heated.at else -0.05
        heated.run(5)
        seen.append(heated.measured)
    assert 72.8 <= min(seen[200:]) and max(seen[200:]) <= 74.9
    assert set(heated.steps) == {1, -1} and len(heated.steps) < 60
    assert heated.target.value == 73


def test_floor_step_messages(heated):
    heated.set(95)
    heated.run(20)
    heated.set(86)
    heated.run(20)
    assert heated.steps == [3, -1]
    assert [(k, d, b.hex().upper()) for k, d, b in heated.bus.raw] == (
        [("floors", "1FED9", "FF98660F0100D2EA")] * 3 + [("floors", "1FED9", "FF98660FFFFFD2EA")])


def test_keypad_change_is_the_new_target(heated):
    heated.set(73)
    heated.run(60)
    assert heated.at == 77
    heated.at = 68          # next to the target, but nobody here asked for it
    heated.run(60)
    assert (heated.target.value, heated.at) == (68, 68)
    heated.at = 95
    heated.run(60)
    assert (heated.target.value, heated.at) == (95, 95)


def test_floor_that_is_off_keeps_the_target(heated):
    heated.mode = "off"
    heated.set(90)
    heated.run(120)
    assert heated.steps == [] and heated.target.value == 90
    heated.mode = "heat"
    heated.run(10)
    assert heated.at == 95


def test_coach_that_does_not_answer_is_not_flooded(heated):
    heated.answers = False
    heated.set(73)
    heated.run(3600)
    assert 4 <= len(heated.steps) <= 9
    assert heated.target.value == 73


def test_silent_sensor_means_the_lower_step(heated):
    heated.set(73)
    heated.run(60)
    assert heated.at == 77
    heated.sensor = False
    heated.run(200)
    assert heated.at == 68 and heated.target.value == 73


def test_nothing_is_stepped_before_the_target_is_known(coach, bus):
    floor = Floor(coach, bus)
    coach.engine.restoring = True
    floor.at = 77
    floor.run(30)
    assert floor.steps == []


def test_target_survives_a_restart(coach, bus):
    floor = Floor(coach, bus)
    floor.target.set(73, coach.now)
    floor.at = 77
    floor.run(60)
    assert floor.target.value == 73


# Definition files

@pytest.mark.parametrize("path", COACHES, ids=lambda p: p.stem)
def test_coach_file_matches_the_spec(path, spec):
    config = rvc2ha.load_config(path)
    engine = rvc2ha.Engine(config, rvc2ha.Publisher(None))
    names = {entry["name"] for entry in spec.values() if isinstance(entry, dict) and "name" in entry}
    assert engine.handlers.keys() <= names


@pytest.mark.parametrize("change, message", [
    (lambda c: c.update(version=2), "version"),
    (lambda c: c.update(refresh=0), "refresh"),
    (lambda c: c.update(typo=1), "unknown typo"),
    (lambda c: c["status"][0].update(topc="x"), "unknown topc"),
    (lambda c: c["status"][0].pop("value"), "needs one of"),
    (lambda c: c["status"][0]["value"].update(scal=1), "unknown scal"),
    (lambda c: c["covers"][0].pop("close"), "missing close"),
    (lambda c: c["covers"][0].update(open=30), "load 30 is used by"),
    (lambda c: c["covers"][0].update(open="26"), "not a number"),
    (lambda c: c.pop("loads"), "loads: missing"),
    (lambda c: c["covers"][0].update(travel=0), "travel"),
    (lambda c: c["covers"][0].update(travel={"open": 5}), "close"),
    (lambda c: c["covers"][0].update(travel={"open": 5, "close": "x"}), "travel"),
    (lambda c: c["covers"][0].update(run=9), "run"),
    (lambda c: c["covers"][3].update(estimate=False), "position"),
    (lambda c: c["shades"]["instances"][4].update(travel=-1), "travel"),
    (lambda c: c["shades"]["instances"][4].update(speed=1), "speed"),
    (lambda c: c["climate"][0].pop("command"), "steps needs command"),
    (lambda c: c["climate"][0].pop("step_up"), "need each other"),
    (lambda c: c["climate"][0].update(step_up="1FED9 FF"), "8 bytes"),
    (lambda c: c["climate"][2].pop("command"), "missing command"),
    (lambda c: c["lights"][1].pop("name"), "missing name"),
    (lambda c: c["lights"].update({"x": {"name": "X"}}), "not a number"),
    (lambda c: c["shades"]["instances"][3].update(nme="x"), "unknown nme"),
    (lambda c: c["entities"][0]["list"][1].update(kind="volt"), "unknown kind"),
    (lambda c: c["generator"].update(start=84), "load 84 is used by"),
    (lambda c: c["generator"].update(start=26), "load 26 is used by"),
    (lambda c: c["generator"].update(start_time=200), "1 to 60 seconds"),
    (lambda c: c["covers"][3].pop("payloads"), "command needs payloads"),
    (lambda c: c["climate"][0].update(steps=[77, 68]), "rising numbers"),
])
def test_mistakes_are_reported(change, message):
    config = copy.deepcopy(rvc2ha.load_config(TIFFIN))
    change(config)
    with pytest.raises(rvc2ha.ConfigError, match=re.escape(message)):
        rvc2ha.check_config(config)


# Service

class FakeClient:
    def __init__(self):
        self.calls = []

    def subscribe(self, topics):
        self.calls.append(("subscribe", topics))

    def unsubscribe(self, topic):
        self.calls.append(("unsubscribe", topic))


def message(topic, payload, retain=False):
    return types.SimpleNamespace(topic=topic, payload=payload, retain=retain)


def drain(service, coach):
    while not service.events.empty():
        service.handle(service.events.get(), coach.now)


def test_service(coach, capsys):
    source, target = FakeClient(), FakeClient()
    service = rvc2ha.Service(coach.engine, source, target, clock=lambda: coach.now)
    source.on_connect(source, None, {}, 0)
    topics = [t for t, _ in source.calls[0][1]]
    assert "RVC/DC_DIMMER_STATUS_3/#" in topics and "RVC/TERMINAL/#" not in topics
    target.on_connect(target, None, {}, 0)
    commands = [("subscribe", "CPCOMMAND/#")]
    assert target.calls == commands + [("subscribe", "CP/#")]
    target.on_message(target, None, message("CP/DC_DIMMER_STATUS_3/2", b"40", retain=True))
    target.on_message(target, None, message("CP/DC_DIMMER_STATUS_3/3", b"40"))
    body = json.dumps({"instance": 1, "operating status (brightness)": 100.0}).encode()
    source.on_message(source, None, message("RVC/DC_DIMMER_STATUS_3/1", body, retain=True))
    for bad in (b"{", b"[]", b"\xff"):
        source.on_message(source, None, message("RVC/DC_DIMMER_STATUS_3/1", bad))
    drain(service, coach)
    assert coach.take() == []
    source.on_message(source, None, message("RVC/DC_DIMMER_STATUS_3/1", body))
    drain(service, coach)
    assert coach.take() == [("CP/DC_DIMMER_STATUS_3/1", "100")]
    target.on_connect(target, None, {}, 0)      # reconnected: publish again, do not restore
    drain(service, coach)
    coach.engine.poll(coach.now)
    assert target.calls[2:] == commands
    assert dict(coach.take()) == {"CP/DC_DIMMER_STATUS_3/1": "100", "CP/DC_DIMMER_STATUS_3/2": "40"}


# Diagnostics

HEALTHY = "0584FFFFFFFFFFFF"


class Modules:
    """All modules of the coach, which send their health every second."""

    def __init__(self, coach):
        self.coach = coach
        self.health = {address: [HEALTHY] for address in coach.config["diagnostics"]["modules"]}

    def run(self, seconds):
        for _ in range(seconds):
            for address, messages in self.health.items():
                for data in messages:
                    message = self.coach.decoder.decode("1FECA", bytes.fromhex(data))
                    self.coach.engine.feed("DM_1", dict(message, srcAD=address), self.coach.now)
            self.coach.wait(1)

    def shown(self, topic):
        found = [json.loads(p) for t, p in self.coach.take() if t == "CP/" + topic]
        return found[-1] if found else None


@pytest.fixture
def modules(coach):
    return Modules(coach)


def test_no_problems(modules, coach):
    modules.run(35)
    sent = {t: json.loads(p) for t, p in coach.take() if t.startswith(("CP/DIAG", "CP/MODULE"))}
    for topic in ("FAULTS", "MISSING", "OVERCURRENT"):
        assert sent.pop("CP/DIAGNOSTICS/" + topic) == {"state": "OFF", "count": 0, "list": ""}
    assert sent.pop("CP/DIAGNOSTICS/PROBLEMS") == {"text": "OK", "count": 0}
    assert len(sent) == 8 and all(m == {"fault": "OFF", "connected": "ON", "list": ""} for m in sent.values())


def test_missing_propane_sensor_is_ignored(modules):
    """What the tank monitor really sends: one healthy function, and the LPG sensor with an open circuit."""
    modules.health["48"] = ["0548FFFFFFFF0000", "4549010305FFFF00"]
    modules.run(35)
    assert modules.shown("DIAGNOSTICS/FAULTS")["state"] == "OFF"


def test_fault_appears_and_ends(modules, coach):
    modules.run(35)
    coach.take()
    modules.health["8B"] = [HEALTHY, "1565000805FFFFFF"]
    modules.run(2)
    sent = {t: json.loads(p) for t, p in coach.take() if t.startswith(("CP/DIAG", "CP/MODULE"))}
    text = "AquaHot Controller: open circuit or low current (101-0-64-5)"
    assert sent["CP/DIAGNOSTICS/FAULTS"] == {"state": "ON", "count": 1, "list": text}
    assert sent["CP/MODULE/8B"] == {"fault": "ON", "connected": "ON", "list": text}
    assert sent["CP/DIAGNOSTICS/PROBLEMS"]["text"] == text
    assert "CP/MODULE/89" not in sent and "CP/DIAGNOSTICS/OVERCURRENT" not in sent
    modules.health["8B"] = [HEALTHY]
    modules.run(10)
    assert modules.shown("MODULE/8B") is None           # it may be repeated every 5 s only
    modules.run(10)
    assert modules.shown("MODULE/8B")["fault"] == "OFF"


def test_fault_code_of_an_instance_and_overcurrent(modules, coach):
    modules.health["8D"] = ["4584010446FFFFFF"]         # red lamp, instance 4, point 10, failure 6
    modules.run(1)
    sent = {t: json.loads(p) for t, p in coach.take() if t.startswith("CP/DIAG")}
    text = "House Load Controller: grounded circuit or overcurrent (132-4-10-6)"
    assert sent["CP/DIAGNOSTICS/FAULTS"]["list"] == sent["CP/DIAGNOSTICS/OVERCURRENT"]["list"] == text


def test_missing_module(modules, coach):
    modules.run(35)
    coach.take()
    del modules.health["89"], modules.health["9A"]
    modules.run(28)
    assert modules.shown("DIAGNOSTICS/MISSING")["state"] == "OFF"       # only the repetition
    modules.run(4)
    sent = {t: json.loads(p) for t, p in coach.take() if t.startswith(("CP/DIAG", "CP/MODULE"))}
    assert sent["CP/DIAGNOSTICS/MISSING"] == {"state": "ON", "count": 2, "list": "Transfer Switch; Galley Keypad"}
    assert sent["CP/MODULE/89"]["connected"] == "OFF"
    modules.health["89"] = modules.health["9A"] = [HEALTHY]
    modules.run(1)
    assert modules.shown("DIAGNOSTICS/MISSING")["state"] == "OFF"


def test_nothing_is_missing_when_the_sender_is_not_known(coach):
    for _ in range(60):
        coach.can("1FECA", HEALTHY)
        coach.wait(1)
    assert not coach.take()


def test_silent_bus_does_not_make_every_module_missing(modules, coach):
    modules.run(35)
    coach.take()
    coach.wait(300)                                     # rvc2mqtt was stopped
    modules.run(20)
    assert not [p for t, p in coach.take() if '"connected":"OFF"' in p.replace(" ", "") or "MISSING" in t and "ON" in p]


def test_overcurrent_of_a_load_and_a_pump(modules, coach):
    modules.run(35)
    coach.take()
    coach.can("1FEDA", "017CC8F4FF0104FF")              # load 1: overcurrent 01
    coach.can("1FE97", "0101010000000000")
    coach.wait(1)
    assert modules.shown("DIAGNOSTICS/OVERCURRENT") == {
        "state": "ON", "count": 2, "list": "Main Main Ceiling; Pump 1"}
    coach.can("1FEDA", "017CC8FCFF0104FF")              # not supported
    coach.can("1FE97", "0101000000000000")
    coach.wait(1)
    assert modules.shown("DIAGNOSTICS/OVERCURRENT")["state"] == "OFF"


def test_long_list_fits_in_home_assistant(modules):
    for address in modules.health:
        modules.health[address] = ["1565000805FFFFFF"]
    modules.run(2)
    shown = modules.shown("DIAGNOSTICS/PROBLEMS")
    assert shown["count"] == 25 and len(shown["text"]) <= 255


def test_diagnostic_entities(coach):
    fault, unified = entity(coach, "binary_sensor/coachproxy/module-8B-fault"), \
        entity(coach, "binary_sensor/coachproxy/diagnostics-faults")
    assert fault["device"]["name"] == "AquaHot" and fault["state_topic"] == "CP/MODULE/8B"
    assert unified["device"]["name"] == "CoachProxy" and unified["json_attributes_topic"] == "CP/DIAGNOSTICS/FAULTS"


@pytest.mark.parametrize("change, message", [
    (lambda m: m.update({89: {}}), "hex"), (lambda m: m.update({"8b": {}}), "hex"),
    (lambda m: m["B8"].update(sensors=True), "name"), (lambda m: m["48"].update(ignore=["x"]), "ignore"),
    (lambda m: m["48"].update(colour=1), "colour")])
def test_mistakes_in_diagnostics(change, message):
    config = rvc2ha.load_config(TIFFIN)
    change(config["diagnostics"]["modules"])
    with pytest.raises(rvc2ha.ConfigError, match=message):
        rvc2ha.check_config(config)
