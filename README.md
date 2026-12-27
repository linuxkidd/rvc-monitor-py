# rvc-monitor-py
RV-C Monitor - Python Edition

Enables two-way communication between an RV's CAN-Bus network and an MQTT message broker:

- Monitor and decode [RV-C CAN-Bus protocol](http://www.rv-c.com/?q=node/75), and
publish to MQTT as JSON data.
- Receive RV-C commands over MQTT from other applications and send them to the CAN-Bus.


```
usage: rvc2mqtt.py [-h] [-b BROKER] [--port PORT] [--username USERNAME]
                   [--cafile CAFILE] [-d {0,1,2}] [-i INTERFACE] [-m {0,1,2}]
                   [-o {0,1}] [-s SPECFILE] [-t TOPIC] [-p] [-x DGNS] [-a HEX]
                   [--no-address-claim]

Bridge between an RV-C CAN bus and an MQTT broker.

options:
  -h, --help            show this help message and exit
  -b, --broker BROKER   MQTT Broker Host
  --port PORT           MQTT Broker Port (default: 1883, or 8883 with TLS)
  --username USERNAME   MQTT user. The password is read from the environment variable
                        RVC2MQTT_PASSWORD
  --cafile CAFILE       CA certificate file. Turns on TLS
  -d, --debug {0,1,2}   debug data
  -i, --interface INTERFACE
                        CAN interface to use
  -m, --mqtt {0,1,2}    Send to MQTT, 1=Publish, 2=Retain
  -o, --output {0,1}    Dump parsed data to stdout
  -s, --specfile SPECFILE
                        RVC Spec file (default: the first of /etc/rvc/rvc-spec.yml,
                        /coachproxy/etc/rvc-spec.yml)
  -t, --topic TOPIC     MQTT topic prefix
  -p, --pstrings        Send parameterized strings to mqtt
  -x, --transmit DGNS   Allow sending these DGNs from MQTT to the CAN bus. A comma
                        separated list of names or hex DGNs, 'commands' for every
                        *_COMMAND, or 'all' for any DGN, even those not in the spec
                        file
  -a, --address HEX     First source address to try to claim (default: DF)
  --no-address-claim    Send with the source address given in the MQTT topic. Not RV-C
                        compliant
```

## Sending commands

Nothing is sent to the CAN bus unless `--transmit` allows it. For example,
`--transmit commands` allows every `*_COMMAND` DGN in the spec file, and
`--transmit DC_DIMMER_COMMAND_2,1FED9` allows only those two.

`--transmit all` turns this check off, so that any DGN can be sent, even one that
is not in the spec file. That includes resets, address claims and proprietary
messages, so use it only when you trust everyone who can publish to the broker.
The CAN ID and data must still be valid.

Publish the data bytes, in hex, to `RVC/transmit/<CAN ID>`:

~~~
mosquitto_pub -t RVC/transmit/19FEDB99 -m 01FFC80100FF00FF
~~~

* Data shorter than 8 bytes is padded with `FF`.
* Do not set the MQTT retain flag. Retained commands are ignored, because
  the broker would repeat them each time this program connects.
* Messages are sent at least 50 ms apart. A command that could not be sent
  within 10 seconds is dropped.
* The program claims its own source address, starting at `DF`, and uses that in
  place of the last two digits of the CAN ID. This takes about 6 seconds after
  startup. With `--no-address-claim` the source address in the topic is used
  instead, as in earlier versions.
* Anyone who can publish to the broker can send the allowed commands. Protect
  the broker with a password when other devices can reach it.

## Upgrading from earlier versions

* **Add `-x commands` to `OPTS`** in `/etc/default/rvc2mqtt` if you send commands.
* A value with a unit is now `"n/a"` when the device reports no data. Some used to
  be published as 255 or 65535. `"error"` and `"reserved"` are also possible.
* Several values had the wrong scale, such as engine RPM and dead bands. See the
  history of `rvc-spec.yml`.
* The program now exits when the CAN interface fails, so that systemd restarts it.

## Tests

~~~
pip3 install -r requirements.txt pytest
python3 -m pytest tests
~~~

## Requirements

* A computer with a CAN-Bus interface. This will usually be a
Raspberry Pi 3B with a PiCAN2 board. Install the canbus utilities:
  ~~~
  sudo apt -y install can-utils
  ~~~
  Add the following to the end of /boot/config.txt to enable the canbus card:
  ~~~
  dtoverlay=mcp2515-can0,oscillator=16000000,interrupt=25
  ~~~
* Python packages dependencies:
  ~~~
  pip3 install -r requirements.txt
  ~~~
* An MQTT message broker, such as Mosquitto.
  ~~~
  sudo apt -y install mosquitto
  ~~~

## License

GNU Affero General Public License, version 3 (AGPL-3.0). See `LICENSE`.
