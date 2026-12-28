# rvc-monitor-py
RV-C Monitor - Python Edition

Enables two-way communication between an RV's CAN-Bus network and an MQTT message broker:

- Monitor and decode [RV-C CAN-Bus protocol](https://www.rvia.org/rv-c), and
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

## Home Assistant

`rvc2ha.py` turns the messages of `rvc2mqtt.py` into one topic per device for Home Assistant. It is a
separate, optional service.

A state is published when it changes. An unchanged state is repeated every 30 seconds, instead of each
time the coach sends it, to keep the Home Assistant database small. Many loads are only reported by the
coach when they change. These are repeated from memory while the coach is heard, and are taken over from
the retained topics after a restart.

Loads and instances differ between coaches, so they are in a definition file. Copy the one for your floor plan,
or else the closest one, from `etc/rvc/coaches/` to `/etc/rvc/coach.yml`, and change what is different. The
settings are explained in `tiffin-allegro-bus-2018-45opp.yml`.

| Coach | Years |
|---|---|
| Tiffin Allegro Bus | 2014 to 2019 |
| Tiffin Phaeton | 2015 to 2019, 2021 |
| Tiffin Zephyr | 2018 |
| Tiffin Allegro RED | 2015 to 2020 |
| Tiffin Allegro Breeze | 2018 to 2020 |
| Tiffin Allegro Open Road | 2015 to 2019 |
| Tiffin Wayfarer | 2018 |
| VanLeigh Beacon | 2018 to 2020 |
| VanLeigh Vilano | 2017 to 2020 |

**Only `tiffin-allegro-bus-2018-45opp.yml`, a 45OPP, was made and tested on a real coach.** The others were made by
`tools/make_coaches.py` from the floor plan list of CoachProxy, with every option that the model could have, and
are named after the model, year and floor plan. Some have devices that your coach does not have, and optional or
later changes can be missing or wrong. So:

1. Run it without `--commands` first. Use the switches of the coach, and compare what you see.
2. Remove what your coach does not have, and correct the rest. `rvcdiscover.py`, below, helps to find loads.
3. Then allow commands, and try each motor while you can see it. Shades, vents, lifts and awnings run for a fixed
   time until you enter the measured one.

Slides, steps and levelling jacks are not in these files on purpose. If you got one right on your coach, please
send it: remove the line "Made by tools/make_coaches.py", so that it is not overwritten.

```
rvc2ha.py --check -c coach.yml                     # check the file
rvc2ha.py --dry-run -c coach.yml -r BROKER         # print the states, publish nothing
rvc2ha.py --shadow TEST -c coach.yml -b HA_BROKER  # publish to TEST/CP/... to compare
```

With a `discovery` section in the coach file, Home Assistant creates the lights, covers, climate zones and
sensors by itself (MQTT discovery), and shows them as unavailable when the coach cannot be reached. Look at
the result with `--print-discovery`. Never change a `unique_id` later: the entity would lose its history.
An entity that you remove from the file stays in Home Assistant until you clear its retained message, with
`mosquitto_pub -r -n -t homeassistant/.../config`.

Commands from Home Assistant are only carried out for the types that you list with `--commands`, such as
`--commands loads,covers`, or `--commands all`. That does not include the generator, because it starts an
engine: add it with `--commands all,generator`. They are sent through `rvc2mqtt.py`, which needs
`--transmit commands`. Only devices in the coach file can be controlled. `--log-commands` reports what would
be sent for the other types.

To replace another program step by step, use `--shadow TEST --log-commands --commands loads`: the states still
go to `TEST/`, but the commands for loads are carried out. Stop the other program from handling them first, or
each command is sent twice, and a toggle undoes itself.

Some coaches only have a few fixed temperatures for the floor heat. You can still choose any temperature
between them: the program then switches the coach between the two steps around it. Only one program may do
this, so stop the floor heat control of CoachProxy before you use `--commands floors`.

Some coaches light an entry light and its switch panel at full brightness when the door opens. If you do not
like that, list the light under `auto_off` in the coach file and add `--commands auto_off`: it is switched off
again after 0.6 seconds, or put back to its earlier level when it was on already. This is optional, and lights
that you switch on yourself stay on.

Some wall switches only send a message when they are pressed. List them under `buttons`, by the number in
`RVC/DIGITAL_INPUT_EVENT/<number>`. Home Assistant then shows an event entity with the last press, and offers a
trigger for automations under the device. The coach still switches the light itself.

A `diagnostics` section lists the modules of the coach by source address. Home Assistant then shows the faults
that they report, modules that stopped sending, and overcurrents. Many load controllers do not report
overcurrents, so no alarm does not prove that there is none.

Corrections and definition files for other coaches are welcome.

## Finding the loads of your coach

`rvcdiscover.py` helps to make the coach file. It listens to the messages of `rvc2mqtt.py`, remembers every load,
input and reading in a small database, and shows them on a web page. **It only listens: it cannot switch anything.**

```
rvcdiscover.py -r BROKER                           # then open http://localhost:8090/
rvcdiscover.py -r BROKER -c coach.yml              # start with the devices of this file
rvcdiscover.py --replay LOG                        # use a recording of 'mosquitto_sub -v -t RVC/#'
```

* **New items** come with a guess, and the reason for it. Two loads that are never on together and run for a few
  seconds are probably one motor, a load seen at 40% is a dimmable light, and a load that always switches together
  with an AC load needs both.
* To find out which load is which, press **Start** under "Which one is it?" and use the coach's own switch two or
  three times. For a shade or lift, run it from one end to the other and back, twice: the
  time that the motor is switched on becomes the travel time. Many motors stop earlier by themselves: then
  measure the travel with a watch, and correct it in the coach file.
* **Add** gives an item a name, and **Dismiss** hides it. Then **Show the coach file** makes the text for `rvc2ha.py`,
  checked by the same rules. Nothing is installed: copy it to the coach file yourself.

With `-c`, the page first shows the devices of that file by room, with the state that Home Assistant would show.
This is also the quickest start with a file from `etc/rvc/coaches/`: use the coach, and see which devices react and
which were **not seen yet**. **Change** corrects a name or a room, and **Remove** takes out what your coach does not
have. When the type or the load number is wrong, remove the device: its loads then appear under New when they are used,
and you can add them again. **Show the coach file** makes the complete new file, with your comments. The file that you
gave is only read, so save the text yourself. The changes are kept in the database until then. Devices from a `repeat`
list and the diagnostic sensors can only be changed in the file.

Let it run for some days: it keeps finding what is used. It cannot know everything. Many loads only report while
they are on, on/off loads look the same whether they are a light or a pump, and the floor heat, thermostats,
generator buttons and switch panels still have to be added by hand, as in the files in `etc/rvc/coaches/`.
Never add slides, steps or levelling jacks with controls. Choose "Status only" for them.

The page is only shown to the same computer, unless you give another address with `--listen 0.0.0.0:8090` and a
password in `RVCDISCOVER_PASSWORD`. The connection is not encrypted, so use it on your own network only. The page
needs `aiohttp` (`sudo apt install python3-aiohttp`), and `rvc2ha.py` in the same directory. To keep it running, use
`etc/systemd/system/rvcdiscover.service`.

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
