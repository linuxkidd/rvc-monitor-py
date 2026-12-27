import json

import pytest
from conftest import rvc2mqtt


@pytest.fixture
def decoder(spec):
    return rvc2mqtt.Decoder(spec)


def decode(decoder, dgn, data):
    return decoder.decode(dgn, bytes.fromhex(data))


@pytest.mark.parametrize("priority", range(8))
def test_can_id_round_trip(priority):
    can_id = rvc2mqtt.build_can_id(priority, 0x1FFAD, 0x9C)
    assert rvc2mqtt.parse_can_id(can_id) == (priority, 0x1FFAD, 0x9C)


def test_can_id_from_the_coach():
    assert rvc2mqtt.parse_can_id(0x19FEDB99) == (6, 0x1FEDB, 0x99)
    # Priorities 0 to 3 used to shift every digit
    assert rvc2mqtt.parse_can_id(0x0DFFAD01) == (3, 0x1FFAD, 0x01)


@pytest.mark.parametrize("raw, bits, unit, expected", [
    (200, 8, "Pct", 100.0),
    (0, 8, "Deg C", -40),
    (0x2420, 16, "Deg C", 16.0),
    (270, 16, "V", 13.5),
    (13500, 32, "V", 13.5),
    (32000, 16, "A", 0.0),
    (0x77359400, 32, "A", 0.0),
    (7680, 16, "Hz", 60.0),
    (60, 8, "Hz", 60),
    (240, 8, "sec", 240),
    (241, 8, "sec", 300),
    (250, 8, "sec", 840),
    (255, 8, "Pct", "n/a"),
    (254, 8, "Pct", "error"),
    (253, 8, "Pct", "reserved"),
    (65535, 16, "V", "n/a"),
    (2 ** 32 - 1, 32, "A", "n/a"),
    (255, 8, None, 255),
    (5, 8, "bitmap", "00000101"),
])
def test_units(raw, bits, unit, expected):
    assert rvc2mqtt.convert(raw, bits, {"unit": unit} if unit else {}) == expected


def test_explicit_scale(decoder):
    assert decode(decoder, "1FFF4", "F200000001000000")["engine rpms"] == 30.25
    result = decode(decoder, "1FFE1", "0100BE0DFF001F8D")
    assert result["dead band"] == 3.1
    assert "dead band F" not in result      # A difference, not a temperature


def test_gps_position(decoder):
    raw = [int((degrees + 210) * 1e7) for degrees in (45.5, -122.25)]
    data = b"".join(value.to_bytes(4, "little") for value in raw)
    result = decoder.decode("0FEF3", data)
    assert (result["latitude"], result["longitude"]) == (45.5, -122.25)


def test_water_hookup_is_not_inverted(decoder, spec):
    name = next(p["name"] for p in spec["1FFB3"]["parameters"] if "bit" in p
                and "outside water connected" in p["values"].values())
    param = next(p for p in spec["1FFB3"]["parameters"] if p["name"] == name)
    low = int(str(param["bit"]).split("-")[0])
    data = bytearray(b"\x00" * 8)
    data[param["byte"]] = 1 << low
    assert decoder.decode("1FFB3", bytes(data))[name + " definition"] == "outside water connected"


def test_real_dimmer_frame(decoder):
    result = decode(decoder, "1FEDA", "3B7CC8FC020104FF")
    assert result["name"] == "DC_DIMMER_STATUS_3"
    assert result["instance"] == 59
    assert result["operating status (brightness)"] == 100.0
    assert decoder.topic(result) == "DC_DIMMER_STATUS_3/59"


def test_real_acknowledgment(decoder):
    result = decode(decoder, "0E8FF", "00FFFFFFFFDBFE01")
    assert result["name"] == "ACKNOWLEDGMENT"
    assert result["acknowledged dgn"] == "1FEDB"


def test_real_light_switch_press(decoder):
    result = decode(decoder, "1E20A", "FEDB03C8010AFFFF")
    assert (result["target dgn"], result["instance"]) == ("FEDB", 3)
    assert decoder.topic(result) == "DIGITAL_INPUT_EVENT/3"


@pytest.mark.parametrize("data", ["", "01", "0102030405060708"])
def test_any_length_is_safe(decoder, spec, data):
    for key in list(spec) + ["12345"]:
        if key != "API_VERSION" and key[0] != "Z":
            result = decode(decoder, key.replace("X", "0"), data)
            json.dumps(result)
            topic = decoder.topic(result)
            assert not set(topic) & set("+#\x00")


@pytest.mark.parametrize("parameterized, name", [(False, "driver index"), (True, "driver_index")])
def test_driver_index_is_in_the_topic(spec, parameterized, name):
    decoder = rvc2mqtt.Decoder(spec, parameterized)
    result = decode(decoder, "16F80", "0305FFFFFFFF0000")
    assert result[name] == 5
    assert decoder.topic(result) == "DC_COMPONENT_DRIVER_STATUS_1/3/5"


def test_parameterized_names(spec):
    result = decode(rvc2mqtt.Decoder(spec, True), "1FEDA", "3B7CC8FC020104FF")
    assert "operating_status_brightness" in result
    assert not [key for key in result if " " in key and key != "DECODER PENDING"]


def test_multi_packet_product_id(decoder):
    text = b"Acme*Heater*123*7"
    packets = [text[i:i + 7].ljust(7, b"\xff") for i in range(0, len(text), 7)]
    reassembler = rvc2mqtt.Reassembler()
    first = bytes([0x20, len(text), 0, len(packets), 0xFF, 0xEB, 0xFE, 0x00])
    assert reassembler.feed(0x0ECFF, 0x80, first, 0) is None
    done = None
    for number, packet in enumerate(packets, 1):
        assert done is None
        # Another node's packets must not get mixed in
        assert reassembler.feed(0x0EBFF, 0x81, bytes([number]) + b"XXXXXXX", 0) is None
        done = reassembler.feed(0x0EBFF, 0x80, bytes([number]) + packet, number * 0.05)
    assert done == (0x0FEEB, text)
    result = decoder.decode("0FEEB", text)
    assert [result[k] for k in ("make", "model", "serial number", "unit number")] == \
        ["Acme", "Heater", "123", "7"]


def test_multi_packet_with_a_gap_is_dropped():
    reassembler = rvc2mqtt.Reassembler()
    reassembler.feed(0x0ECFF, 0x80, bytes([0x20, 14, 0, 2, 0xFF, 0xEB, 0xFE, 0]), 0)
    assert reassembler.feed(0x0EBFF, 0x80, b"\x02AAAAAAA", 0) is None
    assert not reassembler.pending
