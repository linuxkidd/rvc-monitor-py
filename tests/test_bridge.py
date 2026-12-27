import json
import queue
import threading
import time
from types import SimpleNamespace

import can
import pytest
from conftest import ROOT, rvc2mqtt


class FakeBus:
    def __init__(self):
        self.incoming, self.sent, self.error = queue.Queue(), [], None

    def recv(self, timeout=None):
        try:
            item = self.incoming.get(timeout=0.05)
        except queue.Empty:
            return None
        if isinstance(item, Exception):
            raise item
        return item

    def send(self, message, timeout=None):
        if self.error:
            raise self.error
        self.sent.append(message)


class FakeClient:
    def __init__(self):
        self.published, self.subscribed = [], []

    def publish(self, topic, payload, retain=False):
        self.published.append((topic, json.loads(payload)))

    def subscribe(self, topic, qos):
        self.subscribed.append(topic)


def frame(can_id, data, **kwargs):
    return can.Message(arbitration_id=can_id, data=bytes.fromhex(data), is_extended_id=True, **kwargs)


def wait_for(condition):
    end = time.monotonic() + 5
    while not condition() and time.monotonic() < end:
        time.sleep(0.01)
    assert condition()


@pytest.fixture
def app(spec):
    bridge = rvc2mqtt.Bridge(FakeBus(), rvc2mqtt.Decoder(spec), FakeClient(), allowed={"1FEDB"})
    bridge.node = rvc2mqtt.Node(bridge.send_can, bytes(8), claim=False)
    bridge.result = []
    thread = threading.Thread(target=lambda: bridge.result.append(bridge.run()), daemon=True)
    bridge.thread = thread
    thread.start()
    yield bridge
    bridge.stop.set()
    thread.join(5)
    assert not thread.is_alive()


def message(payload, topic="RVC/transmit/19FEDB99", retain=False):
    return SimpleNamespace(topic=topic, payload=payload, retain=retain)


def test_frames_are_published_and_bad_ones_survived(app):
    app.bus.incoming.put(frame(0x19FFFE01, ""))         # Used to kill the main thread
    app.bus.incoming.put(frame(0x19123401, ""))
    app.bus.incoming.put(can.Message(arbitration_id=0x123, is_extended_id=False, data=[1]))
    app.bus.incoming.put(frame(0x0DFFAD9C, "01FFFFFFFFFFFFFF"))
    wait_for(lambda: len(app.client.published) == 3)
    topic, result = app.client.published[-1]
    assert topic.startswith("RVC/ATS_AC_STATUS_1/")
    assert (result["dgn"], result["srcAD"]) == ("1FFAD", "9C")


def test_processing_error_is_survived(app, monkeypatch):
    original = app.client.publish
    monkeypatch.setattr(app.client, "publish", lambda *a, **k: 1 / 0)
    app.bus.incoming.put(frame(0x19FEDA01, "01"))
    time.sleep(0.2)
    monkeypatch.setattr(app.client, "publish", original)
    app.bus.incoming.put(frame(0x19FEDA01, "01"))
    wait_for(lambda: app.client.published)


@pytest.mark.parametrize("error", [can.CanError("Network is down"), OSError("gone")])
def test_receive_failure_stops_with_an_error(app, error):
    app.bus.incoming.put(error)
    app.thread.join(3)
    assert app.result == [1]


def test_transmitter_failure_stops_with_an_error(app, monkeypatch):
    monkeypatch.setattr(app.node, "poll", lambda now: 1 / 0)
    app.thread.join(5)
    assert app.result == [1]


def test_stop_is_prompt_and_clean(app):
    app.stop.set()
    app.thread.join(2)
    assert app.result == [0]


def test_transmit(app):
    for bad in (message(b"zz"), message(b"01", retain=True), message(b"01", "RVC/transmit/19FEDA99"),
                message(b"\xff\x00")):
        app.on_message(None, None, bad)
    app.on_message(None, None, message(b"01FFC8"))
    wait_for(lambda: app.bus.sent)
    time.sleep(0.2)
    assert [(m.arbitration_id, m.data.hex(), m.is_extended_id) for m in app.bus.sent] == \
        [(0x19FEDB99, "01ffc8ffffffffff", True)]


def test_transmit_error_is_survived(app):
    app.bus.error = can.CanError("No buffer space available")
    app.on_message(None, None, message(b"01"))
    time.sleep(0.2)
    app.bus.error = None
    app.on_message(None, None, message(b"02"))
    wait_for(lambda: app.bus.sent)
    assert app.bus.sent[0].data[0] == 2


def test_transmit_is_off_by_default(app, capsys):
    app.node = None
    app.on_message(None, None, message(b"01"))
    assert "--transmit" in capsys.readouterr().out
    assert rvc2mqtt.parse_args([]).transmit == ""
    with pytest.raises(SystemExit):
        rvc2mqtt.parse_args(["-x", "commands"])     # Needs MQTT


def test_connect_callback_of_both_paho_versions(app):
    app.on_connect(app.client, None, {}, 0)
    app.on_connect(app.client, None, {}, SimpleNamespace(is_failure=False), None)
    assert app.client.subscribed == ["RVC/transmit/+"] * 2
    app.on_connect(app.client, None, {}, 5)
    app.on_connect(app.client, None, {}, SimpleNamespace(is_failure=True), None)
    assert len(app.client.subscribed) == 2


def test_client_can_be_created():
    client = rvc2mqtt.create_mqtt_client(rvc2mqtt.parse_args(["-m1", "--username", "me"]))
    assert client


def test_startup_errors(tmp_path):
    assert rvc2mqtt.main(["-s", str(tmp_path / "missing.yml")]) == 1
    spec = str(ROOT / "etc" / "rvc" / "rvc-spec.yml")
    assert rvc2mqtt.main(["-s", spec, "-m1", "-x", "NO_SUCH_DGN"]) == 1
    assert rvc2mqtt.main(["-s", spec, "-i", "nocan99"]) == 1
