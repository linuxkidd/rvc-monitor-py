import pytest
from conftest import rvc2mqtt

REQUEST_CLAIM = bytes.fromhex("00EE00FFFFFFFFFF")
CLAIM = 0x0EE00
NAME = rvc2mqtt.build_name(1234)
STRONGER = (1).to_bytes(8, "little")
WEAKER = b"\xff" * 8


class Harness:
    """A Node on a simulated clock."""

    def __init__(self, **kwargs):
        self.now, self.sent, self.works = 0.0, [], True
        self.node = rvc2mqtt.Node(self.send, NAME, 1234, **kwargs)

    def send(self, can_id, data):
        self.sent.append((round(self.now, 4),) + rvc2mqtt.parse_can_id(can_id)[1:] + (data,))
        return self.works

    def run(self, seconds):
        end = self.now + seconds
        while self.now < end:
            self.now += min(self.node.poll(self.now), 0.01)

    def receive(self, dgn, source, data):
        self.node.receive(dgn, source, data, self.now)

    def command(self, dgn=0x1FEDB, data=b"\x01" * 8, source=0x99):
        self.node.submit(6, dgn, source, data, self.now)

    def take(self):
        sent, self.sent = self.sent, []
        return sent


@pytest.fixture
def node():
    harness = Harness()
    harness.run(6.5)
    assert harness.node.state == "claimed"
    harness.take()
    return harness


def test_claim_sequence():
    bus = Harness()
    bus.command()
    bus.run(5.4)
    assert not bus.sent
    bus.run(1.5)
    request, claim, *rest = bus.sent
    assert request[1:] == (0x0EADF, 0xFE, REQUEST_CLAIM)
    assert claim[1:] == (CLAIM, 0xDF, NAME)
    assert claim[0] - request[0] >= 0.25
    # Only now other messages, and with the claimed address
    assert rest[0][0] - claim[0] >= 0.25
    assert {frame[1] for frame in rest} == {0x1FECA, 0x1FEDB}
    assert {frame[2] for frame in rest} == {0xDF}


def test_skips_addresses_in_use():
    bus = Harness()
    bus.receive(0x1FFFD, 0xDF, b"\x00" * 8)
    bus.receive(0x1FFFD, 0xDE, b"\x00" * 8)
    bus.run(7)
    assert bus.node.address == 0xDD


@pytest.mark.parametrize("theirs, address", [(STRONGER, 0xDE), (WEAKER, 0xDF)])
def test_contested_claim(theirs, address):
    bus = Harness()
    bus.run(5.6)
    assert bus.node.state == "request"
    bus.receive(CLAIM, 0xDF, theirs)
    bus.run(1.5)
    assert (bus.node.state, bus.node.address) == ("claimed", address)


def test_loses_address_after_claiming(node):
    node.receive(CLAIM, 0xDF, STRONGER)
    node.run(1)
    assert node.node.address == 0xDE
    assert (0x0EADE, 0xFE) in [frame[1:3] for frame in node.sent]


def test_defends_address_after_claiming(node):
    for wait in (1, 0.1):       # The second one is within a second of our answer
        node.receive(CLAIM, 0xDF, WEAKER)
        node.run(wait)
        node.receive(CLAIM, 0xDF, WEAKER)
    node.run(1)
    claims = [frame for frame in node.sent if frame[1] == CLAIM]
    assert len(claims) >= 2 and {frame[1:] for frame in claims} == {(CLAIM, 0xDF, NAME)}
    assert all(b[0] - a[0] >= 0.99 for a, b in zip(claims, claims[1:]))
    assert node.node.address == 0xDF


def test_address_conflict(node):
    for _ in range(40):
        node.receive(0x1FFFD, 0xDF, b"\x00" * 8)
        node.run(0.1)
    claims = [frame[0] for frame in node.sent if frame[1] == CLAIM]
    assert 3 <= len(claims) <= 5            # At most one each second
    faults = [frame for frame in node.sent if frame[1] == 0x1FECA and frame[3][4] & 0x1F == 11]
    assert faults
    for _ in range(20):
        node.receive(0x1FFFD, 0xDF, b"\x00" * 8)
        node.run(0.1)
    node.run(1)
    assert node.node.address == 0xDE        # It did not go away, so we did


def test_dead_bus_does_not_claim():
    bus = Harness()
    bus.works = False
    bus.run(30)
    assert bus.node.state != "claimed"
    assert {frame[1] for frame in bus.sent} == {0x0EADF}
    bus.works = True
    bus.run(12)
    assert bus.node.state == "claimed"


def test_all_addresses_taken():
    bus = Harness()
    for source in range(0xFE):
        bus.receive(0x1FFFD, source, b"\x00" * 8)
    bus.run(8)
    assert not bus.sent


def test_requests(node):
    def ask(target, dgn):
        node.take()
        node.receive(0x0EA00 | target, 0x44, dgn.to_bytes(3, "little") + b"\xff" * 5)
        node.run(1)
        return [frame[1:] for frame in node.take() if frame[1] != 0x1FECA]

    assert ask(0xFF, CLAIM) == [(CLAIM, 0xDF, NAME)]
    assert ask(0xDF, CLAIM) == [(CLAIM, 0xDF, NAME)]
    assert ask(0x50, CLAIM) == []
    assert ask(0xFF, 0x1FFFD) == []         # Never NAK a global request
    assert ask(0xDF, 0x1FFFD) == [(0x0E844, 0xDF, bytes.fromhex("01FFFFFF44FDFF01"))]

    frames = ask(0xDF, 0x0FEEB)
    reassembler = rvc2mqtt.Reassembler()
    done = [reassembler.feed(dgn, source, data, 0) for dgn, source, data in frames]
    assert done[-1] == (0x0FEEB, b"rvc-monitor-py*rvc2mqtt*1234*")


def test_status_every_five_seconds(node):
    node.run(20.5)
    status = [frame for frame in node.sent if frame[1] == 0x1FECA]
    assert len(status) == 4
    assert status[0][3] == bytes([0x05, 143]) + b"\xff" * 6


def test_request_flood_is_limited(node):
    for dgn in range(5000):
        node.receive(0x0EADF, 0x44, (0x10000 + dgn).to_bytes(3, "little") + b"\xff" * 5)
    assert len(node.node.urgent) <= node.node.MAX_URGENT


def test_pacing_and_order(node):
    for number in range(30):
        node.command(data=bytes([number]) * 8)
    node.run(3)
    times = [frame[0] for frame in node.sent]
    assert min(b - a for a, b in zip(times, times[1:])) >= 0.0499
    commands = [frame[3][0] for frame in node.sent if frame[1] == 0x1FEDB]
    assert commands == list(range(30))


def test_queue_is_bounded_and_stale_commands_are_dropped(node):
    with pytest.raises(ValueError, match="full"):
        for _ in range(1000):
            node.command()
    node.now += 60
    node.take()
    node.run(0.5)
    assert 0x1FEDB not in [frame[1] for frame in node.sent]


def test_no_address_claim():
    bus = Harness(claim=False)
    bus.command()
    bus.command()
    bus.receive(0x0EAFF, 0x44, REQUEST_CLAIM)
    bus.run(6)
    assert [frame[1:3] for frame in bus.sent] == [(0x1FEDB, 0x99)] * 2
    assert bus.sent[1][0] - bus.sent[0][0] >= 0.05


def test_name_layout():
    name = rvc2mqtt.build_name(0x1FFFFF, 0)
    assert name == bytes.fromhex("FFFF1F0000000080")
    assert rvc2mqtt.build_name(0, 0x7FF) == bytes.fromhex("0000E0FF00000080")
    assert 0 <= rvc2mqtt.host_serial() < 1 << 21


@pytest.fixture
def decoder(spec):
    return rvc2mqtt.Decoder(spec)


def test_allowed_dgns(decoder):
    commands = rvc2mqtt.allowed_dgns(decoder, "commands")
    assert {"1FEDB", "1FED9"} <= commands
    assert not {"1FEDA", "17FXX", "0EAXX"} & commands
    assert rvc2mqtt.allowed_dgns(decoder, "") == set()
    assert rvc2mqtt.allowed_dgns(decoder, "1fedb, DC_DIMMER_COMMAND") == {"1FEDB", "1FFB9"}
    with pytest.raises(ValueError):
        rvc2mqtt.allowed_dgns(decoder, "NO_SUCH_DGN")


def test_transmit_all(decoder):
    allowed = rvc2mqtt.allowed_dgns(decoder, "all")
    for can_id, dgn in (("19FEDA99", 0x1FEDA), ("19123499", 0x11234)):     # Status, unknown
        assert rvc2mqtt.parse_command("RVC/transmit/" + can_id, b"01", decoder, allowed)[1] == dgn
    for can_id, payload in (("39FEDB99", b"01"), ("1BFEDB99", b"01"), ("19FEDB99", b"zz")):
        with pytest.raises(ValueError):
            rvc2mqtt.parse_command("RVC/transmit/" + can_id, payload, decoder, allowed)


def test_parse_command(decoder):
    def parse(topic, payload):
        return rvc2mqtt.parse_command("RVC/transmit/" + topic, payload, decoder, {"1FEDB"})

    assert parse("19FEDB99", b"01ffc8") == (6, 0x1FEDB, 0x99, bytes.fromhex("01FFC8FFFFFFFFFF"))
    for topic, payload in [
            ("19FEDA99", b"01"),                    # Not allowed
            ("39FEDB99", b"01"),                    # 30 bits
            ("1BFEDB99", b"01"),                    # Reserved bit
            ("19FEDB9", b"01"), ("xyz", b"01"), ("+9FEDB99", b"01"),
            ("19FEDB99", b""), ("19FEDB99", b"1"), ("19FEDB99", b"zz"),
            ("19FEDB99", b"\xff\xfe"), ("19FEDB99", b"01 2"), ("19FEDB99", b"01\n"),
            ("19FEDB99", b"01" * 9)]:
        with pytest.raises(ValueError):
            parse(topic, payload)
