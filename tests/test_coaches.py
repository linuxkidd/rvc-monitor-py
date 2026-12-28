"""The coach files in etc/rvc/coaches, and the program that makes most of them."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "usr" / "bin"), str(ROOT / "tools")]
import make_coaches  # noqa: E402
import rvc2ha  # noqa: E402

FILES = sorted(make_coaches.COACHES.glob("*.yml"))
FEATURES = json.loads((ROOT / "tools" / "coachproxy-features.json").read_text())


def load(name):
    return rvc2ha.load_config(str(make_coaches.COACHES / name))


def loads(config):
    return {(section, n) for section in ("lights", "switches", "fans", "locks") for n in config.get(section, {})} | {
        ("cover", c["open"], c["close"]) for c in config.get("covers", [])} | {
        ("shade", n) for n in config.get("shades", {}).get("instances", {})} | {
        ("fan", *f["speeds"]) for f in config.get("speed_fans", [])} | {
        ("zone", z["thermostat"], z.get("air_conditioner"), z.get("heat_load"), z.get("ambient"), z.get("step_up"),
         *z.get("link", [])) for z in config.get("climate", [])} | {
        ("generator", config["generator"]["start"], config["generator"]["stop"])}


@pytest.mark.parametrize("path", FILES, ids=lambda path: path.stem)
def test_file_is_valid(path):
    config = rvc2ha.load_config(str(path))
    entities = rvc2ha.Discovery(config).entities()
    shown = [(e["device"]["name"], e["name"], topic.split("/")[1]) for topic, e in entities.items()
             if "/device_automation/" not in topic]
    assert len(shown) == len(set(shown)), "two entities look the same"


def test_files_are_as_made():
    """Change tools/make_coaches.py and run it, or remove its line from a file that was corrected by hand."""
    made = make_coaches.coaches()
    assert len(made) == 138
    for name, text in made.items():
        present = (make_coaches.COACHES / name).read_text()
        assert make_coaches.MARK not in present or present == text, name
    assert {p.name for p in FILES if make_coaches.MARK in p.read_text()} <= made.keys()


def test_the_real_coach_would_have_been_made_right():
    """The list and the tables here against the only coach where each number is known."""
    from ruamel.yaml import YAML
    text = make_coaches.Coach(FEATURES, "2018", "Allegro_Bus", "45_OPP").text()
    made, real = loads(YAML(typ="safe").load(text)), loads(load("tiffin-allegro-bus-2018-45opp.yml"))
    assert made - real == set()
    assert real - made == {("lights", 5), ("lights", 18), ("lights", 74)}


def test_differences_between_the_years():
    bus = {year: load("tiffin-allegro-bus-{}-37ap.yml".format(year)) for year in range(2015, 2020)}
    assert [bool(bus[y]["shades"].get("reverse")) for y in bus] == [True, True, True, False, False]
    assert [bus[y]["generator"]["start"] for y in bus] == [103, 103, 103, 83, 83]
    assert ["steps" in bus[y]["climate"][0] for y in bus] == [False, False, True, True, True]
    assert [bus[y]["climate"][0].get("step_up", "")[8:10] for y in bus] == ["", "", "92", "98", "98"]
    assert [len(bus[y]["climate"]) for y in bus] == [2, 2, 2, 7, 7]
    assert bus[2018]["locks"][6]["instances"] == [2, 3] and bus[2019]["locks"][6]["lock_load"] == 123
    # A lower model has its thermostats from 0 on
    assert [z["thermostat"] for z in load("tiffin-allegro-red-2019-33aa.yml")["climate"]] == [0, 1, 2, 3, 4]


def test_floor_plan_changes_the_model():
    lights = load("tiffin-phaeton-2018-40ah.yml")["lights"]
    assert not {13, 17, 28} & lights.keys()                                 # taken away
    assert lights[9]["name"] == "Passenger Side Courtesy"                   # moved
    assert load("tiffin-phaeton-2018-40qbh.yml")["lights"][18]["name"] == "Main Hutch Accent"


def test_a_load_is_used_once():
    text = (make_coaches.COACHES / "vanleigh-beacon-2020-42rdb.yml").read_text()
    assert "TV Lift (load 34, load 35): load 34 is already the Rear Bath Vent Lid" in text
    assert all(c["name"] != "TV Lift" for c in load("vanleigh-beacon-2020-42rdb.yml")["covers"])


def test_corrected_file_is_not_overwritten(tmp_path, monkeypatch):
    monkeypatch.setattr(make_coaches, "COACHES", tmp_path)
    monkeypatch.setattr(sys, "argv", ["make_coaches.py"])
    (tmp_path / "tiffin-zephyr-2018-45oz.yml").write_text("corrected\n")
    assert make_coaches.main() == 0
    assert (tmp_path / "tiffin-zephyr-2018-45oz.yml").read_text() == "corrected\n"
    assert len(list(tmp_path.glob("*.yml"))) == 138
