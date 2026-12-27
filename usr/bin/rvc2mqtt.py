#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Bridge between an RV-C CAN bus and an MQTT broker."""

import argparse
import collections
import hashlib
import json
import math
import os
import queue
import re
import signal
import ssl
import sys
import threading
import time
import uuid

import can
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

SPEC_PATHS = ("/etc/rvc/rvc-spec.yml", "/coachproxy/etc/rvc-spec.yml")

GLOBAL_ADDRESS = 0xFF
NULL_ADDRESS = 0xFE             # Only for requesting ADDRESS_CLAIM (3.3.2)
MAX_ADDRESS = 0xFD

DGN_ACK = 0x0E800
DGN_REQUEST = 0x0EA00
DGN_DATA_PACKET = 0x0EBFF
DGN_INITIAL_PACKET = 0x0ECFF
DGN_ADDRESS_CLAIM = 0x0EE00
DGN_PRODUCT_ID = 0x0FEEB
DGN_DM_RV = 0x1FECA


def log(message):
    print(message, flush=True)


# ---------------------------------------------------------------------------
# CAN identifiers

def parse_can_id(can_id):
    """Split a 29 bit identifier into (priority, dgn, source address)."""
    return (can_id >> 26) & 0x7, (can_id >> 8) & 0x1FFFF, can_id & 0xFF


def build_can_id(priority, dgn, source):
    return (priority << 26) | (dgn << 8) | source


# ---------------------------------------------------------------------------
# Decoding

# RV-C table 5.3: (unit, bits) -> (scale, offset, decimal places)
UNIT_SCALES = {
    ("pct", 8): (0.5, 0, 1),
    ("deg c", 8): (1, -40, 0),
    ("deg c", 16): (0.03125, -273, 2),
    ("v", 8): (1, 0, 0),
    ("v", 16): (0.05, 0, 2),
    ("v", 32): (0.001, 0, 3),
    ("a", 8): (1, 0, 0),
    ("a", 16): (0.05, -1600, 2),
    ("a", 32): (0.001, -2000000, 3),
    ("hz", 16): (1 / 128, 0, 2),
}


def load_spec(path):
    with open(path, "r", encoding="utf-8") as specfile:
        return YAML(typ="safe").load(specfile)


def parameterize_string(string):
    """Make a name easier to use as a JSON key.

    e.g.: "Manufacturer Code (LSB) in/out" => "manufacturer_code_lsb_in_out"
    """
    return string.translate(str.maketrans(" /", "__", "()")).lower()


def temp_c_to_f(degc):
    return round((degc * 9 / 5) + 32, 1)


def byte_span(value):
    ends = str(value).split("-")
    return int(ends[0]), int(ends[-1])


def decimal_places(scale):
    """Enough places to tell adjacent raw values apart."""
    if scale >= 1:
        return 0 if scale == int(scale) else 2
    places = math.ceil(-math.log10(scale) - 1e-9)
    return places if math.isclose(scale, 10 ** -places) else places + 1


def special_value(raw, bits):
    """RV-C 3.2.3.1: the highest values of every data type are not data."""
    top = (1 << bits) - 1
    if raw == top:
        return "n/a"
    if raw == top - 1:
        return "error"
    if raw == top - 2 and bits >= 8:
        return "reserved"
    return None


def convert(raw, bits, param):
    """Apply the unit, scale and offset of a parameter to a raw integer."""
    unit = param.get("unit", "").lower()
    if unit == "bitmap":
        return "{0:0{1}b}".format(raw, bits)
    explicit = "scale" in param or "offset" in param
    if not unit and not explicit:
        return raw
    special = special_value(raw, bits)
    if special:
        return special
    if explicit:
        scale, offset = param.get("scale", 1), param.get("offset", 0)
        places = decimal_places(scale)
    elif (unit, bits) in UNIT_SCALES:
        scale, offset, places = UNIT_SCALES[(unit, bits)]
    elif unit == "sec" and bits == 8 and 240 < raw < 251:
        return (raw - 240 + 4) * 60     # 241 to 250 mean 5 to 14 minutes
    else:
        return raw
    value = raw * scale + offset
    return round(value, places) if places else int(value)


class Decoder:
    def __init__(self, spec, parameterized=False, debug=0):
        self.spec = spec
        self.parameterized = parameterized
        self.debug = debug

    def key(self, name):
        return parameterize_string(name) if self.parameterized else name

    def suffixed(self, name, suffix):
        separator = "_" if self.parameterized else " "
        return self.key(name) + separator + (suffix.lower() if self.parameterized else suffix)

    def find(self, dgn):
        """Spec key for a DGN given as five hex digits, or None.

        Destination specific DGNs are listed as, for example, 17EXX.
        """
        for length in range(5, 0, -1):
            candidate = dgn[:length] + "X" * (5 - length)
            if candidate in self.spec:
                return candidate
        return None

    def parameters(self, entry):
        params = []
        if "alias" in entry:
            params.extend(self.spec[entry["alias"]].get("parameters", []))
        params.extend(entry.get("parameters", []))
        return params

    def decode(self, dgn, data):
        """Decode a payload. dgn is five hex digits and data is bytes."""
        result = {"dgn": dgn, "data": data.hex().upper(), "name": "UNKNOWN-" + dgn}
        match = self.find(dgn)
        if match is None:
            if data:
                result["instance"] = data[0]
            return result

        entry = self.spec[match]
        result["name"] = entry["name"]
        decoded = 0
        for param in self.parameters(entry):
            try:
                decoded += self.decode_param(param, data, result)
            except (KeyError, TypeError, ValueError) as err:
                log("Failure to decode: {} / {} / {}: {!r}".format(
                    dgn, param.get("name"), result["data"], err))

        if not decoded:
            result["DECODER PENDING"] = 1
        elif match.endswith("X") and "address" not in result:
            result["address"] = int(dgn[match.index("X"):], 16)
        return result

    def decode_param(self, param, data, result):
        """Add one parameter to result. Returns 0 if data is too short."""
        name, kind = param["name"], param.get("type", "uint8")

        if param["byte"] == "all":
            chunk = data
        else:
            first, last = byte_span(param["byte"])
            chunk = data[first:last + 1]
            if len(chunk) < last - first + 1:
                if self.debug:
                    log("{}: no data for {}".format(result["dgn"], name))
                return 0

        order = "big" if param.get("order") == "msb" else "little"
        if kind == "ascii":
            if order == "little":
                chunk = chunk[::-1]
            text = chunk.decode("latin-1")
            if "delimiter" in param:
                fields = text.split(param["delimiter"])
                index = param["field"]
                text = fields[index] if index < len(fields) else ""
            result[self.key(name)] = text.strip("\x00\xff")
            return 1
        if kind == "hex":
            result[self.key(name)] = chunk.hex().upper()
            return 1

        raw, bits = int.from_bytes(chunk, order), 8 * len(chunk)
        if kind == "dgn":
            result[self.key(name)] = "{0:05X}".format(raw)
            return 1
        if "bit" in param:
            low, high = byte_span(param["bit"])
            bits = high - low + 1
            raw = (raw >> low) & ((1 << bits) - 1)

        if kind.startswith("bit"):
            # Published as binary digits, which are also the keys of "values"
            value = "{0:0{1}b}".format(raw, bits)
            lookup = int(value)
        else:
            value = convert(raw, bits, param)
            lookup = raw
        result[self.key(name)] = value

        # An explicit scale means a temperature difference, not a temperature
        if (param.get("unit", "").lower() == "deg c" and "scale" not in param
                and not isinstance(value, str)):
            result[self.suffixed(name, "F")] = temp_c_to_f(value)
        if lookup in param.get("values", {}):
            result[self.suffixed(name, "definition")] = param["values"][lookup]
        return 1

    def topic(self, result):
        """MQTT topic, below the prefix, for a decoded message."""
        parts = [result["name"]]
        if "instance" in result:
            parts.append(result["instance"])
            if self.key("driver index") in result:
                parts.append(result[self.key("driver index")])
        elif "address" in result:
            parts.append(result["address"])
        return "/".join(str(part) for part in parts)


class Reassembler:
    """Collects multi-packet messages (RV-C 3.2.7)."""

    TIMEOUT = 2.0

    def __init__(self):
        self.pending = {}

    def feed(self, dgn, source, data, now):
        """Returns (dgn, data) when a message is complete, otherwise None."""
        if dgn >> 8 == DGN_INITIAL_PACKET >> 8 and len(data) == 8 and data[0] == 0x20:
            length = int.from_bytes(data[1:3], "little")
            self.pending[source] = {
                "dgn": int.from_bytes(data[5:8], "little") & 0x1FFFF,
                "length": length, "count": data[3], "data": b"", "next": 1, "time": now}
        elif dgn >> 8 == DGN_DATA_PACKET >> 8 and source in self.pending and data:
            message = self.pending[source]
            if data[0] != message["next"] or now - message["time"] > self.TIMEOUT:
                del self.pending[source]
                return None
            message.update(data=message["data"] + data[1:], next=data[0] + 1, time=now)
            if data[0] == message["count"]:
                del self.pending[source]
                if len(message["data"]) >= message["length"]:
                    return message["dgn"], message["data"][:message["length"]]
        return None


# ---------------------------------------------------------------------------
# Transmitting

ANY_DGN = "ALL"


def allowed_dgns(decoder, selection):
    """Turn the --transmit argument into a set of spec keys.

    The set contains ANY_DGN when every DGN may be sent, even unknown ones.
    """
    allowed = set()
    names = collections.defaultdict(set)
    for key, entry in decoder.spec.items():
        if isinstance(entry, dict) and not key.startswith("Z"):
            names[entry["name"].upper()].add(key)
    for item in filter(None, (part.strip().upper() for part in selection.split(","))):
        if item == ANY_DGN:
            allowed.add(ANY_DGN)
        elif item == "COMMANDS":
            for name, keys in names.items():
                if "COMMAND" in name:
                    allowed |= keys
        elif item in names:
            allowed |= names[item]
        elif item in decoder.spec and not item.startswith("Z"):
            allowed.add(item)
        else:
            raise ValueError("unknown DGN: " + item)
    return allowed


def parse_command(topic, payload, decoder, allowed):
    """Validate an MQTT transmit request. Returns (priority, dgn, source, data)."""
    can_id = topic.split("/")[-1]
    if not re.fullmatch(r"[0-9A-Fa-f]{7,8}", can_id):
        raise ValueError("CAN ID must be 8 hex digits")
    can_id = int(can_id, 16)
    if can_id > 0x1FFFFFFF or can_id & (1 << 25):
        raise ValueError("not a valid RV-C CAN ID")
    if not re.fullmatch(rb"(?:[0-9A-Fa-f]{2}){1,8}", payload):
        raise ValueError("payload must be 1 to 8 bytes in hex")
    priority, dgn, source = parse_can_id(can_id)
    if ANY_DGN not in allowed and decoder.find("{0:05X}".format(dgn)) not in allowed:
        raise ValueError("DGN {0:05X} is not enabled by --transmit".format(dgn))
    # Every message has 8 bytes and unused bytes are FF (4.5.1, 4.5.2)
    return priority, dgn, source, bytes.fromhex(payload.decode("ascii")).ljust(8, b"\xff")


def build_name(serial, manufacturer=0x7FF):
    """ADDRESS_CLAIM payload (table 3.3.3b) of a dynamically addressed node.

    Manufacturer codes are issued by the SAE. All ones means not available.
    """
    value = (serial & 0x1FFFFF) | (manufacturer & 0x7FF) << 21 | 1 << 63
    return value.to_bytes(8, "little")


def host_serial():
    """A number that is stable for this computer, and unlikely to repeat."""
    try:
        with open("/etc/machine-id", "rb") as handle:
            identity = handle.read().strip()
    except OSError:
        identity = str(uuid.getnode()).encode()
    return int.from_bytes(hashlib.sha256(b"rvc2mqtt" + identity).digest()[:4], "big") & 0x1FFFFF


class Node:
    """The transmitting side: claims an address, answers for it, and paces output.

    All time comes in as an argument, so that this can be tested without waiting.
    With claim=False commands go out under the source address they came with.
    """

    GAP = 0.05                  # Between any two of our messages (4.5.6)
    LISTEN = 5.5                # Every node sends something each 5 s (3.2.5.1)
    CLAIM_WAIT = 0.25           # 3.3.2
    RETRY = 10.0
    STATUS_INTERVAL = 5.0
    CONFLICT_LIMIT = 5.0        # Then give up the address
    COMMAND_TTL = 10.0          # A late command is worse than a lost one
    MAX_COMMANDS = 200
    MAX_URGENT = 50
    DSA = 143                   # External Interface (table 7.2)

    def __init__(self, send, name, serial=0, start=223, claim=True, now=0.0):
        self.send = send
        self.name = name
        self.start = start
        self.claim = claim
        self.product = "rvc-monitor-py*rvc2mqtt*{}*".format(serial).encode("latin-1")
        self.lock = threading.Condition()
        self.urgent = collections.deque()
        self.commands = collections.deque()
        self.seen = set()       # Addresses that other nodes are using
        self.last_sent = -math.inf
        self.last_claim = -math.inf
        self.next_claim = math.inf      # To defend the address
        self.conflict_since = self.conflict_last = None
        self.next_status = math.inf
        self.address = start
        self.tried = 0
        self.state = "listen" if claim else "claimed"
        self.deadline = now + self.LISTEN if claim else math.inf

    # -- called by other threads

    def submit(self, priority, dgn, source, data, now):
        with self.lock:
            if len(self.commands) >= self.MAX_COMMANDS:
                raise ValueError("transmit queue is full")
            self.commands.append((now, priority, dgn, source, data))
            self.lock.notify()

    def receive(self, dgn, source, data, now):
        if not self.claim:
            return
        with self.lock:
            if source < NULL_ADDRESS:
                self._check_address(dgn, source, data, now)
            if (dgn & 0x1FF00 == DGN_REQUEST and len(data) >= 3
                    and self.state in ("claim", "claimed")):
                self._answer(dgn & 0xFF, source, int.from_bytes(data[:3], "little") & 0x1FFFF, now)
            self.lock.notify()

    def poll(self, now):
        """Do whatever is due. Returns the seconds until the next call."""
        with self.lock:
            self._advance(now)
            while self.commands and now - self.commands[0][0] > self.COMMAND_TTL:
                log("Dropped a stale command: DGN {0:05X}".format(self.commands.popleft()[2]))
            ready = self.urgent or (self.commands and self.state == "claimed")
            if ready and now - self.last_sent >= self.GAP:
                self._send_next(now)
                ready = self.urgent or (self.commands and self.state == "claimed")
            due = [self.deadline, self.next_status, self.next_claim]
            if ready:
                due.append(self.last_sent + self.GAP)
            return min(1.0, max(0.001, min(due) - now))

    # -- internals, called with the lock held

    def _send_next(self, now):
        if self.urgent:
            priority, dgn, source, data = self.urgent.popleft()
        else:
            _, priority, dgn, source, data = self.commands.popleft()
            if self.claim:
                source = self.address
        self.last_sent = now
        sent = self.send(build_can_id(priority, dgn, source), data)
        if self.state in ("request", "claim"):
            if sent:
                self.deadline = now + self.CLAIM_WAIT
            else:
                self._restart(now, self.RETRY)

    def _queue(self, dgn, data, source=None):
        frame = (6, dgn, self.address if source is None else source,
                 bytes(data).ljust(8, b"\xff"))
        # Limited, so that a flood of requests cannot pile up answers
        if frame not in self.urgent and len(self.urgent) < self.MAX_URGENT:
            self.urgent.append(frame)

    def _queue_claim(self, now):
        self.last_claim, self.next_claim = now, math.inf
        frame = (6, DGN_ADDRESS_CLAIM, self.address, self.name)
        if frame not in self.urgent:
            self.urgent.appendleft(frame)

    def _queue_status(self, fault=False):
        # Operating, no lamps, no fault. A conflict is SPN 14, FMI 11, red lamp.
        if fault:
            data = [0x45, self.DSA, 0x00, 14 >> 3, (14 & 7) << 5 | 11, 0xFF]
        else:
            data = [0x05, self.DSA]
        self._queue(DGN_DM_RV, data)

    def _restart(self, now, delay):
        self.urgent.clear()
        self.next_claim = math.inf
        self.state, self.deadline = "listen", now + delay
        self.next_status = math.inf
        self.conflict_since = None
        self.address, self.tried = self.start, 0

    def _next_address(self, now):
        """Give up on this address and try the next lower one."""
        self.address = self.address - 1 if self.address else MAX_ADDRESS
        self.tried += 1
        self._request(now)

    def _request(self, now):
        self.urgent.clear()
        self.conflict_since = None
        self.next_status = self.next_claim = math.inf
        while self.address in self.seen and self.tried <= MAX_ADDRESS:
            self.address = self.address - 1 if self.address else MAX_ADDRESS
            self.tried += 1
        if self.tried > MAX_ADDRESS:
            log("No free source address on the bus")
            self.seen.clear()
            self._restart(now, self.RETRY)
            return
        self.state, self.deadline = "request", math.inf
        self._queue(DGN_REQUEST | self.address, DGN_ADDRESS_CLAIM.to_bytes(3, "little"),
                    source=NULL_ADDRESS)

    def _advance(self, now):
        if now >= self.deadline:
            self.deadline = math.inf
            if self.state == "listen":
                self._request(now)
            elif self.state == "request":
                self._claim_address(now)
            elif self.state == "claim":
                self.state = "claimed"
                self.next_status = now
                log("Claimed source address {0:02X}".format(self.address))
        if now >= self.next_claim:
            self._queue_claim(now)
            if self.conflict_since is not None and now - self.conflict_since >= 1.0:
                self._queue_status(fault=True)
        if now >= self.next_status:
            self.next_status = now + self.STATUS_INTERVAL
            self._queue_status()

    def _claim_address(self, now):
        self.state, self.deadline = "claim", math.inf
        self._queue_claim(now)

    def _check_address(self, dgn, source, data, now):
        if source != self.address or self.state == "listen":
            self.seen.add(source)
            return
        is_claim = dgn & 0x1FF00 == DGN_ADDRESS_CLAIM and len(data) == 8
        if is_claim:
            # The lower value has the higher priority (3.3.3.1)
            theirs = int.from_bytes(data, "little")
            if theirs <= int.from_bytes(self.name, "little"):
                self._lose_address(now)
            elif self.state == "request":
                self._claim_address(now)
            else:
                self._defend(now)
            return
        if self.state != "claimed":
            self._lose_address(now)     # In use by a node that does not claim
            return
        # Someone is sending with our address (3.3.2.2)
        if self.conflict_since is None or now - self.conflict_last > self.CONFLICT_LIMIT:
            self.conflict_since = now
        self.conflict_last = now
        if now - self.conflict_since >= self.CONFLICT_LIMIT:
            self._lose_address(now)
        else:
            self._defend(now)

    def _defend(self, now):
        """Repeat our claim at once, but not more than once a second."""
        self.next_claim = min(self.next_claim, max(now, self.last_claim + 1.0))

    def _lose_address(self, now):
        log("Source address {0:02X} is in use by another node".format(self.address))
        self.seen.add(self.address)
        self.tried = 0
        self._next_address(now)

    def _answer(self, target, requester, dgn, now):
        """Respond to a Request for DGN (3.2.4.3)."""
        if target not in (self.address, GLOBAL_ADDRESS):
            return
        if dgn == DGN_ADDRESS_CLAIM:
            self._queue_claim(now)
        elif self.state != "claimed":
            return                      # Nothing else may be sent before that
        elif dgn == DGN_DM_RV:
            self._queue_status()
        elif dgn == DGN_PRODUCT_ID:
            self._queue_long(DGN_PRODUCT_ID, self.product)
        elif target != GLOBAL_ADDRESS:
            self._queue(DGN_ACK | requester,
                        bytes([1, 0xFF, 0xFF, 0xFF, requester]) + dgn.to_bytes(3, "little"))

    def _queue_long(self, dgn, data):
        """Send a message of more than 8 bytes (3.2.7)."""
        if any(frame[1] == DGN_INITIAL_PACKET for frame in self.urgent):
            return                      # Already on its way
        packets = [data[i:i + 7] for i in range(0, len(data), 7)]
        self._queue(DGN_INITIAL_PACKET, bytes([0x20]) + len(data).to_bytes(2, "little")
                    + bytes([len(packets), 0xFF]) + dgn.to_bytes(3, "little"))
        for number, packet in enumerate(packets, 1):
            self._queue(DGN_DATA_PACKET, bytes([number]) + packet)


# ---------------------------------------------------------------------------
# Application

class Worker(threading.Thread):
    """A thread that stops the program if it fails, so that systemd restarts it."""

    def __init__(self, name, step, app):
        super().__init__(name=name, daemon=True)
        self.step, self.app = step, app

    def run(self):
        try:
            while not self.app.stop.is_set():
                self.step()
        except Exception as err:        # pylint: disable=broad-except
            if self.app.stop.is_set():
                return                  # The bus was closed under us
            self.app.fail("{} failed: {!r}".format(self.name, err))


class Bridge:
    MAX_QUEUE = 10000

    def __init__(self, bus, decoder, client=None, prefix="RVC", retain=False,
                 output=False, debug=0, node=None, allowed=()):
        self.bus, self.decoder, self.client = bus, decoder, client
        self.prefix, self.retain = prefix, retain
        self.output, self.debug = output, debug
        self.node, self.allowed = node, allowed
        self.queue = queue.Queue(self.MAX_QUEUE)
        self.reassembler = Reassembler()
        self.stop = threading.Event()
        self.exit_code = 0
        self.dropped = 0
        self.last_warning = -math.inf

    def fail(self, reason):
        log(reason)
        self.exit_code = 1
        self.stop.set()

    # -- CAN

    def read_can(self):
        message = self.bus.recv(timeout=1.0)
        if message is None or message.is_error_frame or message.is_remote_frame \
                or not message.is_extended_id:
            return
        if self.node:
            _, dgn, source = parse_can_id(message.arbitration_id)
            self.node.receive(dgn, source, bytes(message.data), time.monotonic())
        try:
            self.queue.put_nowait(message)
        except queue.Full:
            self.dropped += 1

    def send_can(self, can_id, data):
        try:
            self.bus.send(can.Message(arbitration_id=can_id, data=data, is_extended_id=True),
                          timeout=0.2)
        except can.CanError as err:
            log("CAN send failed: {}".format(err))
            return False
        if self.debug:
            log("Sent {0:08X} {1}".format(can_id, data.hex().upper()))
        return True

    def write_can(self):
        delay = self.node.poll(time.monotonic())
        with self.node.lock:
            self.node.lock.wait(delay)

    # -- MQTT callbacks. These signatures work with paho-mqtt 1 and 2.

    def on_connect(self, client, userdata, flags, reason, properties=None):
        if getattr(reason, "is_failure", reason != 0):
            log("MQTT connection refused: {}".format(reason))
            return
        log("MQTT connected")
        client.subscribe(self.prefix + "/transmit/+", 0)

    def on_message(self, client, userdata, msg):
        try:
            if msg.retain:
                raise ValueError("retained commands are not sent")
            if not self.node:
                raise ValueError("transmitting is off, see --transmit")
            command = parse_command(msg.topic, msg.payload, self.decoder, self.allowed)
            self.node.submit(*command, now=time.monotonic())
        except ValueError as err:
            log("Ignored {} {!r}: {}".format(msg.topic, msg.payload[:32], err))

    # -- main loop

    def process(self, message):
        priority, dgn, source = parse_can_id(message.arbitration_id)
        data = bytes(message.data)
        if self.debug:
            log("{0:f} {1:08X} DGN: {2:05X}, Prio: {3}, srcAD: {4:02X}, Data: {5}".format(
                message.timestamp, message.arbitration_id, dgn, priority, source,
                data.hex(" ").upper()))
        self.publish(dgn, source, data)
        complete = self.reassembler.feed(dgn, source, data, time.monotonic())
        if complete:
            self.publish(complete[0], source, complete[1])

    def publish(self, dgn, source, data):
        result = self.decoder.decode("{0:05X}".format(dgn), data)
        result["srcAD"] = "{0:02X}".format(source)
        text = json.dumps(result)
        if self.output:
            log(text)
        if self.client:
            self.client.publish(self.prefix + "/" + self.decoder.topic(result), text,
                                retain=self.retain)

    def check_queue(self):
        now, size = time.monotonic(), self.queue.qsize()
        if (size > 50 or self.dropped) and now - self.last_warning > 5:
            log("Warning - Queue Size: {}, dropped: {}".format(size, self.dropped))
            self.last_warning, self.dropped = now, 0

    def run(self):
        Worker("CAN receiver", self.read_can, self).start()
        if self.node:
            Worker("CAN transmitter", self.write_can, self).start()
        while not self.stop.is_set():
            try:
                message = self.queue.get(timeout=0.5)
            except queue.Empty:
                continue
            self.check_queue()
            try:
                self.process(message)
            except Exception as err:    # pylint: disable=broad-except
                log("Failed to process {}: {!r}".format(message, err))
        return self.exit_code


def open_bus(channel):
    version = tuple(int(part) for part in re.findall(r"\d+", can.__version__)[:2])
    # Renamed in python-can 4.2. The old name goes away in 5.0.
    option = "interface" if version >= (4, 2) else "bustype"
    return can.interface.Bus(channel=channel, **{option: "socketcan"})


def create_mqtt_client(args):
    import paho.mqtt.client as mqtt
    if hasattr(mqtt, "CallbackAPIVersion"):
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    else:
        client = mqtt.Client()
    password = os.environ.get("RVC2MQTT_PASSWORD")
    if args.username:
        client.username_pw_set(args.username, password)
    if args.cafile:
        client.tls_set(ca_certs=args.cafile, tls_version=ssl.PROTOCOL_TLS_CLIENT)
    return client


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-b", "--broker", default="localhost", help="MQTT Broker Host")
    parser.add_argument("--port", type=int, help="MQTT Broker Port (default: 1883, or 8883 with TLS)")
    parser.add_argument("--username", help="MQTT user. The password is read from the "
                        "environment variable RVC2MQTT_PASSWORD")
    parser.add_argument("--cafile", help="CA certificate file. Turns on TLS")
    parser.add_argument("-d", "--debug", default=0, type=int, choices=[0, 1, 2], help="debug data")
    parser.add_argument("-i", "--interface", default="can0", help="CAN interface to use")
    parser.add_argument("-m", "--mqtt", default=0, type=int, choices=[0, 1, 2],
                        help="Send to MQTT, 1=Publish, 2=Retain")
    parser.add_argument("-o", "--output", default=0, type=int, choices=[0, 1],
                        help="Dump parsed data to stdout")
    parser.add_argument("-s", "--specfile", help="RVC Spec file (default: the first of {})".format(
        ", ".join(SPEC_PATHS)))
    parser.add_argument("-t", "--topic", default="RVC", help="MQTT topic prefix")
    parser.add_argument("-p", "--pstrings", action="store_true",
                        help="Send parameterized strings to mqtt")
    parser.add_argument("-x", "--transmit", default="", metavar="DGNS",
                        help="Allow sending these DGNs from MQTT to the CAN bus. A comma separated "
                        "list of names or hex DGNs, 'commands' for every *_COMMAND, or 'all' "
                        "for any DGN, even those not in the spec file")
    parser.add_argument("-a", "--address", default="DF", metavar="HEX",
                        help="First source address to try to claim (default: DF)")
    parser.add_argument("--no-address-claim", action="store_true",
                        help="Send with the source address given in the MQTT topic. Not RV-C compliant")
    args = parser.parse_args(argv)
    try:
        args.address = int(args.address, 16)
    except ValueError:
        parser.error("--address must be hexadecimal")
    if not 0 <= args.address <= MAX_ADDRESS:
        parser.error("--address must be 00 to FD")
    if args.transmit and not args.mqtt:
        parser.error("--transmit needs --mqtt")
    if not args.specfile:
        args.specfile = next((p for p in SPEC_PATHS if os.path.exists(p)), SPEC_PATHS[0])
    return args


def main(argv=None):
    args = parse_args(argv)

    log("Loading RVC Spec file {}.".format(args.specfile))
    try:
        decoder = Decoder(load_spec(args.specfile), args.pstrings, args.debug)
        allowed = allowed_dgns(decoder, args.transmit)
    except (OSError, YAMLError, ValueError) as err:
        log("Cannot start: {}".format(err))
        return 1

    log("Connecting to CAN-Bus interface: {}".format(args.interface))
    try:
        bus = open_bus(args.interface)
    except (OSError, can.CanError) as err:
        log("Cannot open the CAN interface: {}".format(err))
        return 1

    bridge = Bridge(bus, decoder, prefix=args.topic, retain=args.mqtt == 2,
                    output=bool(args.output), debug=args.debug, allowed=allowed)
    if allowed:
        serial = host_serial()
        bridge.node = Node(bridge.send_can, build_name(serial), serial, args.address,
                           not args.no_address_claim, time.monotonic())
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, lambda *_: bridge.stop.set())

    if args.mqtt:
        port = args.port or (8883 if args.cafile else 1883)
        log("Connecting to MQTT: {}:{}".format(args.broker, port))
        client = bridge.client = create_mqtt_client(args)
        client.on_connect = bridge.on_connect
        client.on_message = bridge.on_message
        client.connect_async(args.broker, port)
        client.loop_start()             # Also retries until the broker answers

    log("Processing start...")
    try:
        return bridge.run()
    finally:
        if bridge.client:
            bridge.client.disconnect()
            bridge.client.loop_stop()
        bus.shutdown()


if __name__ == "__main__":
    sys.exit(main())
