#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Make starting points for coach files from the floor plan list of CoachProxy.

coachproxy-features.json lists the lights, shades and so on of each floor plan. The
numbers of the shades, awnings, lifts and fans in it are not load numbers. Those, and
the differences between the years, are here. They come from the scripts and the
configurator of CoachProxy.

  make_coaches.py            write the files to etc/rvc/coaches
  make_coaches.py --check    only tell which ones differ

A file without the MARK line is never touched. Remove that line from a file once it
was corrected on a real coach.
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
COACHES = HERE.parent / "etc" / "rvc" / "coaches"
TIFFIN = COACHES / "tiffin-allegro-bus-2018-45opp.yml"
MARK = "# Made by tools/make_coaches.py"
SKIPPED = {("2018", "Allegro_Bus", "45_OPP")}      # tiffin-allegro-bus-2018-45opp.yml was made on that coach

PLACES = {"DS": "Driver Side", "PS": "Passenger Side", "M": "Main", "MB": "Mid Bath", "FB": "Front Bath",
          "BR": "Bedroom", "RB": "Rear Bath", "C": "Closet", "E": "Exterior", "LR": "Living Room", "G": "Galley",
          "H": "Hall", "CS": "Cockpit", "MS": "Main", "BS": "Bedroom"}
VENTS = {"galley": "Galley", "mid": "Mid Bath", "rear": "Rear Bath"}
ONE_BATH = set("31_MA 31_SA 32_SA 32_CA 33_AA 34_TGA 34_PA 35_QBA 36_GH 36_QSA 37_AP 37_PA 38_QBA 40_AH 40_AP "
               "40_QKH".split())

# window_shade.pl: (up, down) for a pair of loads, or the number of a shade controller. Up retracts an awning
SHADES = {
    0: (None, (13, 15)), 1: ((77, 78), (79, 80)), 2: ((81, 82), (81, 82)), 3: ((97, 98), (99, 100)),
    4: (None, (101, 102)), 5: ((122, 121), (122, 121)), 6: (1, 2), 7: (3, 4), 8: (5, 6), 9: (7, 8), 10: (9, 10),
    11: (11, 12), 12: (13, 14), 13: (15, 16), 14: (17, 18), 15: (19, 20), 16: (21, 22), 17: (None, 23),
    18: ((18, 17), None), 19: ((124, 123), (124, 123)), 20: ((22, 21), None), 21: ((24, 23), None),
    22: ((98, 97), (100, 99)), 23: (None, (95, 96)), 24: ((20, 19), None)}
PANELS_2018 = {129: "Entry", 131: "Passenger Slide", 132: "Galley", 133: "Mid Bath", 134: "Rear Bath", 135: "Bedroom",
               144: "Hall Screen", 148: "Bedroom Screen"}
PANELS = {129: "Entry", 131: "Passenger Slide", 132: "Galley", 136: "Mid Bath", 138: "Hall", 139: "Bedroom",
          140: "Rear Bath"}


def merged(default, own):
    """The items of a floor plan: an empty text removes one, and a mapping changes it."""
    items = {}
    for key in list(default) + [key for key in own if key not in default]:
        if own.get(key) == "":
            continue
        items[key] = dict(default.get(key, {}), **{k: v for k, v in own.get(key, {}).items() if v})
    return items


def between(text, start, end):
    return text[text.index(start):text.index(end, text.index(start))].rstrip() + "\n"


class Coach:
    def __init__(self, features, year, model, plan):
        self.year, self.model, self.plan = int(year), model, plan
        self.all, own = features[year][model]["Default"], features[year][model][plan]
        self.parts = {name: merged(self.all.get(name, {}), own.get(name) or {})
                      for name in ("Lights", "Shades", "Awnings")}
        self.vanleigh = model.startswith("VanLeigh")
        self.top = model in ("Phaeton", "Allegro_Bus", "Zephyr")
        self.new_top = self.top and self.year >= 2018
        self.thermostats = self.vanleigh or (self.year >= 2018 and model != "Wayfarer")
        self.brand = "VanLeigh" if self.vanleigh else "Tiffin"
        self.short = (model.split("_", 1)[1] if self.vanleigh else model)
        self.title = "{} {} {} {}".format(year, self.brand, self.short.replace("_", " "), plan.replace("_", ""))
        self.used, self.left_out = {}, []

    @property
    def file_name(self):
        return "-".join((self.brand, self.short.replace("_", "-"), str(self.year), self.plan.replace("_", ""))
                        ).lower() + ".yml"

    def take(self, name, *loads):
        """Reserve loads. The first one that wants a load gets it."""
        clash = [load for load in loads if load in self.used]
        if clash:
            self.left_out.append("{} ({}): {} is already the {}".format(
                name, ", ".join("load {}".format(n) for n in loads), "load {}".format(clash[0]), self.used[clash[0]]))
            return False
        self.used.update({load: name for load in loads})
        return True

    # Each of these returns the text of a section

    def status(self):
        rows = ["status:", """\
  - dgn: TANK_STATUS
    topic: TANK/{instance}
    value: {field: relative level, divide_by: resolution, scale: 100, round: 0}
"""]
        batteries = "1: House, 2: Chassis" if self.all.get("ChassisBattery") else "1: House"
        rows.append("""\
  - dgn: {}
    topic: BATTERY_VOLTS/{{target}}
    instances: {{{}}}
    value: dc voltage
    deadband: 0.05
""".format("DC_SOURCE_STATUS_SPYDER" if self.new_top else "DC_SOURCE_STATUS_1",
           batteries + (", 3: House2" if self.new_top else "")))
        if self.new_top:
            rows.append("""\
  - dgn: DC_DIMMER_STATUS_3
    topic: BATTERY_MERGE
    instances: [143]
    event: true
    value: {field: load status, map: {"00": 0, "01": 1}}
""")
        if self.all.get("GeneratorStatus"):
            rows.append("""\
  - dgn: GENERATOR_STATUS_1
    topic: GENERATOR
    fields:
      status: status definition
      runtime: {field: engine run time, scale: 0.016666666666666666, floor: 0.1, round: 1}
""")
        if self.new_top:
            rows.append(between(TIFFIN.read_text(), "  # Shore power is unknown", "  - dgn: THERMOSTAT_AMBIENT_STATUS"))
        if self.thermostats:
            rows.append("""\
  - dgn: THERMOSTAT_AMBIENT_STATUS
    topic: THERMISTOR_TEMP/{{target}}
    instances: {{{}}}
    value: ambient temp F
    deadband: 0.3
""".format("2: Front, 3: Mid, 4: Rear, 6: Wet Bay, 7: Generator Bay" if self.new_top else "0: Front, 1: Mid, 2: Rear"))
        if self.all.get("Ignition"):
            rows.append("""\
  - dgn: CHASSIS_MOBILITY_STATUS
    topic: IGNITION
    data_prefix: ["F1", "00"]
    value: {field: ignition switch status, map: {"00": "off"}, default: "on"}
""")
        if self.all.get("ParkBrake"):
            rows.append("""\
  - dgn: CHASSIS_MOBILITY_STATUS
    topic: PARKBRAKE
    data_prefix: ["F2"]
    value: {field: park brake status, map: {"00": "off"}, default: "on"}
""")
        if self.thermostats:
            rows.append("""\
  - dgn: AC_LOAD_STATUS
    topic: AC_LOAD_STATUS/{{instance}}
    instances: {{{}}}
    fields:
      state: {{field: operating status, map: {{100: "on", 126.5: shed, reserved: shed}}, default: "off"}}
      name: target
""".format(", ".join("{}: {}".format(*item) for item in self.ac_loads().items())))
        if self.locks() == "lock":
            rows.append("""\
  # Lock 6 is both cargo locks. 221 is all locks
  - dgn: LOCK_STATUS
    topic: LOCK/{target}
    instances: {1: 1, 2: 6, 3: 6, 221: [0, 1, 6]}
    event: true
    value: {field: lock status definition, map: {locked: LOCKED, unlocked: UNLOCKED}}
""")
        return "\n".join(rows).replace("status:\n\n", "status:\n", 1)

    def ac_loads(self):
        loads = {208: "Front AC", 209: "Front HP", 213: "Mid AC", 214: "Mid HP", 215: "Rear AC", 216: "Rear HP"}
        if self.all.get("Elecheat_AC"):
            loads[self.all["Elecheat_AC"]] = "Electric Water Heat"
        return dict(sorted(loads.items()))

    def locks(self):
        found = self.all.get("Locks")
        return "loads" if isinstance(found, dict) else "lock" if found else None

    def lights(self):
        rows, names, dimmable = [], set(), self.all.get("MaxDimmableLight", 0)
        for load, item in sorted(self.parts["Lights"].items(), key=lambda x: int(x[0])):
            place = PLACES[item["location"]]
            name = place + " " + item["name"]
            if name in names:       # moved by the floor plan to where one like it is
                name += " 2"
            names.add(name)
            if self.take(name + " light", int(load)):
                rows.append("  {}: {{name: {}, device: {}{}}}".format(
                    load, name, place, ", dimmable: true" if int(load) <= dimmable else ""))
        return "lights:\n" + "\n".join(rows) + "\n"

    def switches(self):
        rows = []
        water = "AquaHot" if self.new_top else "Water Heater"
        for key, name, more in (
                ("Pump", "Water Pump", 'icon: "mdi:water-pump"'),
                ("Elecheat", "Electric Water Heat", 'device: {}, icon: "mdi:heating-coil"'.format(water)),
                ("Fuelheat", "Fuel Water Heat", 'device: {}, icon: "mdi:fire"'.format(water)),
                ("Preheat", "Engine Pre-Heat", 'device: {}, icon: "mdi:printer-3d-nozzle-heat"'.format(water)),
                ("Tankheat", "Tank Heater", 'icon: "mdi:heating-coil"')):
            load = self.all.get(key)
            if load and self.take(name, load):
                if key == "Elecheat" and self.all.get("Elecheat_AC"):
                    more = "ac_load: {}, {}".format(self.all["Elecheat_AC"], more)
                rows.append("  {}: {{name: {}, {}}}".format(load, name, more))
        return "switches:\n" + "\n".join(rows) + "\n" if rows else ""

    def vents(self):
        """[(name, numbers)] of the roof vents."""
        return [(VENTS[key], loads) for key, loads in self.all.get("Vents", {}).items()
                if not (key == "rear" and self.plan in ONE_BATH)]

    def covers(self):
        """Pairs of loads: (name, device, topic, open, close, travel, class, what it is)"""
        found = [("Vent Lid", place, "VENT/{}".format(n), v["lidup"], v["liddn"], 20, "damper")
                 for n, (place, v) in enumerate(self.vents(), 1)]
        for key, item in self.parts["Shades"].items():
            if " " in key:
                continue        # a group
            for name, target in self.shade_parts(key, item):
                if isinstance(target, tuple):
                    found.append((name, PLACES[item["location"]], "LOAD_SHADE/{}".format(target[0]), *target, 30, "shade"))
        for key, item in sorted(self.parts["Awnings"].items(), key=lambda x: x[1]["order"]):
            up, down = SHADES[int("".join(c for c in key if c.isdigit()))][item["type"] == "night"]
            name = item["name"] + ("" if "Awning" in item["name"] else " Awning")
            found.append((name, "Exterior", "AWNING/{}".format(down), down, up, item["duration"], "awning"))
        rows = [self.cover(*item) for item in found]
        for name, up, down in self.lifts():
            rows.append(self.cover(name, "Bedroom" if "Bed" in name else "Main", "LIFT/{}".format(up), up, down, 30, None,
                                   "option"))
        rows = [row for row in rows if row]
        return "covers:\n" + "\n".join(rows) + "\n" if rows else ""

    def cover(self, name, device, topic, up, down, travel, kind, note=None):
        if not self.take("{} {}".format(device, name) if name == "Vent Lid" else name, up, down):
            return None
        return "  - {{name: {}, device: {}, topic: {}, open: {}, close: {}, travel: {}{}}}{}".format(
            name, device, topic, up, down, travel, ", class: " + kind if kind else "", "    # " + note if note else "")

    def shade_parts(self, key, item):
        """[(name, loads or controller number)] of the day and the night shade."""
        name = item["name"].replace("P/S", "Passenger Side").replace("D/S", "Driver Side").replace("Dine", "Dining")
        single = item.get("single")
        return [("{} {}Shade".format(name, "" if single else kind + " "), target)
                for kind, target in zip(("Day", "Night"), SHADES[int(key)])
                if target is not None and single in (None, kind.lower())]

    def lifts(self):
        """Not in the list of floor plans: these are options in the configurator."""
        if self.vanleigh:
            return [("TV Lift", 34, 35)]
        if self.year < 2015 or not (self.top or self.model == "Allegro_RED"):
            return []
        tv = (17, 21) if self.model == "Allegro_RED" and self.year >= 2019 else (43, 44)
        rear = [("Bedroom TV Lift", 45, 46)] if (self.year, self.plan) == (2018, "45_PZ") else []
        return [("TV Lift", *tv)] + rear + [("Bed Lift", 41, 42)]

    def shades(self):
        rows = {}
        for key, item in self.parts["Shades"].items():
            for name, target in self.shade_parts(key, item) if " " not in key else []:
                if isinstance(target, int):
                    rows[target] = "    {}: {{name: {}, device: {}}}".format(target, name, PLACES[item["location"]])
        if not rows:
            return ""
        return "shades:\n  topic: WINDOW_SHADE/{{instance}}\n  travel: 30\n{}  instances:\n{}\n".format(
            "" if self.year >= 2018 else "  reverse: true\n", "\n".join(rows[n] for n in sorted(rows)))

    def fans(self):
        rows = ["  {}: {{name: Vent Fan, device: {}}}".format(v["fan"], place) for place, v in self.vents()
                if self.take(place + " Vent Fan", v["fan"])]
        return "fans:\n" + "\n".join(rows) + "\n" if rows else ""

    def speed_fans(self):
        rows = []
        if self.year >= 2015 and not self.vanleigh and self.model != "Wayfarer":
            low, high = (33, 34) if self.model == "Allegro_Open_Road" and self.year >= 2018 else (35, 36)
            if self.take("Ceiling Fan", low, high):
                rows.append("  - {{name: Ceiling Fan, device: Bedroom, topic: CEILINGFAN, speeds: {{{}: 1, {}: 2}}}}"
                            "    # option".format(low, high))
        if self.model == "Allegro_Bus" and self.year >= 2018 and self.take("Passenger Fan", 90, 89):
            rows.append("  - {name: Passenger Fan, device: Cockpit, topic: PASSFAN, speeds: {90: 1, 89: 2}}")
        return "speed_fans:\n" + "\n".join(rows) + "\n" if rows else ""

    def lock_section(self):
        if self.locks() == "lock":
            return """\
locks:
  0: {name: All Lock, device: Exterior}
  1: {name: Door Lock, device: Exterior}
  6: {name: Cargo Lock, instances: [2, 3], device: Exterior}
"""
        rows = []
        if self.locks() == "loads":
            for number, key, name in ((1, "entry", "Door Lock"), (6, "cargo", "Cargo Lock")):
                lock, unlock = self.all["Locks"][key]
                if self.take(name, lock, unlock):
                    rows.append("  {}: {{name: {}, lock_load: {}, unlock_load: {}, device: Exterior}}".format(
                        number, name, lock, unlock))
        return "locks:\n" + "\n".join(rows) + "\n" if rows else ""

    def panels(self):
        named = {} if not self.top or self.year < 2015 else PANELS_2018 if self.year >= 2018 else PANELS
        return "panels:\n  topic: PANEL/{group}\n  all: 126\n  groups:\n    126: {name: All Panels}\n" + "".join(
            "    {}: {{name: {} Panel}}\n".format(*item) for item in named.items())

    def climate(self):
        rows = []
        if self.top and self.year >= 2015:
            for n, zone in enumerate(("Front", "Rear")):
                heat = ", heat_load: {}".format(37 + n) if self.new_top and self.take(zone + " Floor Heat", 37 + n) else ""
                if self.year < 2017:
                    how = "range: [72, 104]"
                else:
                    node = "98" if self.year >= 2018 else "92"
                    how = "steps: [68, 77, 86, 95, 104],\n     step_up: 1FED9 FF{0}{1}0F0100D2EA, " \
                          "step_down: 1FED9 FF{0}{1}0FFFFFD2EA".format(node, 66 + n)
                rows.append("  - {{name: Floor, device: {0} Zone, topic: CLIMATE/{1}, thermostat: {1}, ambient: {1}{2},\n"
                            "     deadband: 0.3, command: \"FLOOR/{{what}}/{1}\", {3}}}".format(zone, n, heat, how))
        if self.thermostats:
            first = 2 if self.new_top else 0
            for n, zone in enumerate(("Front", "Mid", "Rear")):
                link = "" if zone == "Mid" else ", link: [{}]".format(first + 3 + n // 2)
                rows.append("  - {{name: HeatPump, device: {0} Zone, topic: CLIMATE/{1}, thermostat: {1}, air_conditioner: {2},\n"
                            "     temperature: THERMISTOR_TEMP/{0}, command: \"CLIMATE/{{what}}/{1}\"{3}}}".format(
                                zone, first + n, n + 1, link))
            for n, zone in enumerate(("Front", "Rear")):
                load = 132 + n
                heat = ", heat_load: {}".format(load) if self.new_top and self.take(zone + " Furnace", load) else ""
                rows.append("  - {{name: Furnace, device: {0} Zone, topic: CLIMATE/{1}, thermostat: {1}{2},\n"
                            "     temperature: THERMISTOR_TEMP/{0}, command: \"CLIMATE/{{what}}/{1}\"}}".format(
                                zone, first + 3 + n, heat))
        return "climate:\n" + "\n".join(rows) + "\n" if rows else ""

    def generator(self):
        since = {"Allegro_Bus": 2015, "Phaeton": 2018, "Zephyr": 2018, "Allegro_RED": 2019, "Allegro_Breeze": 2020}
        if self.year < since.get(self.model, 9999):
            return ""
        start, stop = (83, 84) if self.new_top else (103, 104)
        if not self.take("Generator buttons", start, stop):
            return ""
        return "generator: {{command: GENERATOR, start: {}, stop: {}}}\n".format(start, stop)

    def entities(self, generator):
        plain, tanks = [], ["Fresh", "Black", "Grey"]
        for name, topic in (("House Battery", "House"), ("Chassis Battery", "Chassis"), ("House Battery 2", "House2")):
            if name != "House Battery" and not (self.new_top if topic == "House2" else self.all.get("ChassisBattery")):
                continue
            plain.append('{{component: sensor, id: {}, name: {}, icon: "mdi:battery", topic: BATTERY_VOLTS/{}, kind: voltage}}'
                         .format(name.lower().replace(" ", ""), name, topic))
        if self.new_top:
            plain.append('{component: binary_sensor, id: batterymerge, name: Battery Merge, topic: BATTERY_MERGE,\n'
                         '         extra: {payload_on: 1, payload_off: 0}}')
            plain.append('{component: sensor, id: atssource, name: Source, device: ATS, topic: ATS_STATUS/SOURCE}')
        for key, name, topic in (("Ignition", "Ignition", "IGNITION"), ("ParkBrake", "Park Brake", "PARKBRAKE")):
            if self.all.get(key):
                plain.append('{{component: binary_sensor, id: {}, name: {}, device: Chassis, topic: {},\n'
                             '         extra: {{payload_on: "on", payload_off: "off"}}}}'.format(topic.lower(), name, topic))
        if self.all.get("GeneratorStatus"):
            plain.append('{component: binary_sensor, id: generator, name: Status, device: GenSet, topic: GENERATOR,\n'
                         '         field: status, extra: {payload_on: running, payload_off: stopped, device_class: running}}')
            plain.append('{component: sensor, id: generator_runtime, name: Runtime, device: GenSet, topic: GENERATOR,\n'
                         '         field: runtime, kind: duration}')
        if generator:
            plain += ['{{component: button, id: generator_{0}, name: {1}, device: GenSet, command: GENERATOR,\n'
                      '         extra: {{payload_press: {0}}}}}'.format(word, word.title()) for word in ("start", "stop")]
        if self.thermostats:
            for zone in ("Front", "Mid", "Rear") + (("Wet Bay", "Generator Bay") if self.new_top else ()):
                plain.append('{{component: sensor, id: temperature-{}, name: {} Temperature, device: Chassis,\n'
                             '         topic: THERMISTOR_TEMP/{}, kind: temperature}}'.format(
                                 zone.lower().replace(" ", ""), zone, zone))
            for load, name in self.ac_loads().items():
                plain.append('{{component: sensor, id: ac-load-{0}, name: {1}, device: AC Loads, topic: AC_LOAD_STATUS/{0},'
                             ' field: state}}'.format(load, name))
        for n, name in enumerate(tanks + ([] if self.vanleigh or self.year < 2015 else ["LPG"])):
            plain.append('{{component: sensor, id: tank-{0}, name: {1} Tank, topic: TANK/{0}, kind: percent}}'.format(n, name))
        text = "entities:\n  - list:\n" + "\n".join("      - " + item for item in plain) + "\n"
        if self.new_top:
            text += "\n" + between(TIFFIN.read_text(), "  # Both legs of shore power", "  # AquaHot\n")
        return text

    def text(self):
        # In this order: what the list of floor plans names gets its loads first
        first = [self.lights(), self.switches(), self.fans()]
        locks, generator = self.lock_section(), self.generator()
        parts = first + [locks, self.covers(), self.shades(), self.speed_fans(), self.panels(), self.climate(), generator]
        head = """\
# SPDX-License-Identifier: AGPL-3.0-only
#
# Coach definition for rvc2ha.py: {title}
#
{mark} from the floor plan list of CoachProxy, with every option.
#
# NOT TESTED ON THIS COACH. It is a starting point: remove what your coach does not
# have, and correct what is wrong. The settings are explained in
# tiffin-allegro-bus-2018-45opp.yml. Start without --commands, and only allow commands once
# the states are right. Then try each motor while you can see it.
#
# travel is the time that a motor is switched on. Once you have measured the real time,
# also add 'estimate: true' and 'position: true' to see how far it is open.
""".format(title=self.title, mark=MARK)
        if self.left_out:
            head += "#\n# Left out, because a load can only be used once:\n" + "".join(
                "#   {}\n".format(line) for line in self.left_out)
        settings = 'version: 1\nname: {}\nbase: CP\nrefresh: 30\ntimeout: 60\n'.format(self.title)
        tail = ["diagnostics:\n  modules: {}\n"]
        if self.new_top:
            tail.append(between(TIFFIN.read_text(), "transfer_switch:", "\n# Entities for the topics above"))
        tail.append(self.entities(generator))
        tail.append("discovery:\n  node: rvc2ha\n  main_device: {{identifiers: rvc2ha, name: {}, manufacturer: {}, "
                    "model: {}}}\n".format(self.title, self.brand, self.short.replace("_", " ")))
        loads = "loads:\n  dgn: DC_DIMMER_STATUS_3\n  topic: DC_DIMMER_STATUS_3/{instance}\n" + (
            "  ignore: [143]\n" if self.new_top else "")
        return "\n".join(part for part in [head, settings, self.status(), loads] + parts + tail if part)


def coaches():
    """{file name: text}"""
    features = json.loads((HERE / "coachproxy-features.json").read_text())
    made = {}
    for year, models in features.items():
        for model, plans in models.items() if year.isdigit() else []:
            for plan in plans if isinstance(plans, dict) else []:
                if plan != "Default" and (year, model, plan) not in SKIPPED:
                    coach = Coach(features, year, model, plan)
                    made[coach.file_name] = coach.text()
    return made


def main():
    differ = 0
    for name, text in coaches().items():
        path = COACHES / name
        old = path.read_text() if path.exists() else None
        if old == text or (old is not None and MARK not in old):
            continue
        differ += 1
        if "--check" in sys.argv:
            print(name)
        else:
            path.write_text(text)
    print("{} files {}".format(differ, "differ" if "--check" in sys.argv else "written"))
    return 1 if differ and "--check" in sys.argv else 0


if __name__ == "__main__":
    sys.exit(main())
