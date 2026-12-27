"""Structural checks on rvc-spec.yml, so typos cannot silently break decoding."""
import re

TYPES = re.compile(r"uint([1-9]\d*)|bit\d?|ascii|dgn|hex")
KEYS = {"byte", "bit", "name", "type", "unit", "scale", "offset", "order",
        "field", "delimiter", "values", "comment"}


def entries(spec):
    return [(k, v) for k, v in spec.items() if k != "API_VERSION"]


def span(value):
    ends = [int(x) for x in str(value).split("-")]
    return ends[0], ends[-1]


def test_keys_and_aliases(spec):
    for key, entry in entries(spec):
        # An unquoted key such as 1E210 would be read by YAML as a number.
        assert isinstance(key, str), key
        assert re.fullmatch(r"[0-9A-F]{5}|[0-9A-F]{3}XX|Z[0-9]{4}", key), key
        assert set(entry) <= {"name", "alias", "parameters", "comment"}, key
        if "alias" in entry:
            assert "parameters" in spec[entry["alias"]], key


def test_parameters(spec):
    problems = []
    for key, entry in entries(spec):
        used, names = {}, set()
        for p in entry.get("parameters", []):
            where = f"{key} {p['name']}"
            kind = str(p.get("type"))
            if not TYPES.fullmatch(kind):
                problems.append(f"{where}: bad type {kind}")
                continue
            if set(p) - KEYS:
                problems.append(f"{where}: unknown keys {set(p) - KEYS}")
            if p["name"] in names:
                problems.append(f"{where}: duplicate name")
            names.add(p["name"])
            if p["byte"] == "all":
                continue
            first, last = span(p["byte"])
            if "bit" in p:
                low, high = span(p["bit"])
                width = high - low + 1
                cells = {(first, b) for b in range(low, high + 1)}
                if first != last or not 0 <= low <= high <= 7:
                    problems.append(f"{where}: bad bit range")
            else:
                width = 8 * (last - first + 1)
                cells = {(n, b) for n in range(first, last + 1) for b in range(8)}
                if kind.startswith("uint") and int(kind[4:]) != width:
                    problems.append(f"{where}: {kind} over {width} bits")
            clash = cells & set(used)
            if clash:
                problems.append(f"{where}: overlaps {used[clash.pop()]}")
            used.update(dict.fromkeys(cells, p["name"]))
            for value in p.get("values", {}):
                if kind.startswith("bit"):
                    ok = re.fullmatch("[01]+", str(value)) and len(str(value)) <= width
                else:
                    ok = isinstance(value, int) and 0 <= value < 2 ** width
                if not ok:
                    problems.append(f"{where}: value {value!r} can never match")
    assert not problems, "\n".join(problems)


def test_names_unique_unless_documented(spec):
    # The name is the MQTT topic, so two DGNs sharing one must be intentional.
    names = {}
    for key, entry in entries(spec):
        names.setdefault(entry["name"], []).append(key)
    shared = {n: k for n, k in names.items() if len(k) > 1}
    assert shared == {
        "DC_DIMMER_STATUS_3": ["15FCE", "1FEDA"],
        "DIGITAL_INPUT_STATUS": ["1FFB8", "1E210"],
        "address claim": ["0EEFF", "0EE00"],
    }
