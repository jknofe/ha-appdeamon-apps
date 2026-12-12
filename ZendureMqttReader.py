"""Zendure SolarFlow telemetry reader (subscribe, plus one daily getAll request).

Decodes the hub's report topic from the AppDaemon MQTT plugin (namespace
`mqtt`) into HA sensors:

  1. The 11 `sensor.zendure_mqtt_*` parity sensors that the YAML MQTT block in
     HA writes today (same ids, units, device classes, attributes). With
     dry_run true they are written to `<id>_shadow` instead, so the app can
     run next to the YAML block for comparison.
  2. New entities, written under their final ids in both modes: per-pack
     sensors keyed by serial (`sensor.zendure_pack_<sn>_*`), hub config
     (`sensor.zendure_hub_*`) and `sensor.zendure_report_info`.

The only thing this app publishes is a fixed `getAll` read request, once a day
(`getall_topic`, `getall_time`), so rare fields stay current. The topic must end
in `/properties/read`; it never publishes to a write topic, the control apps own
every write. The hub reports only changed values, so every value is
held across messages: an absent field keeps its last value and is never
turned into 0 or unknown. Rare fields (soh, maxTemp, firmware, ...) are
persisted to a JSON file with the time they were last seen and re-set on start,
so a restart or an HA core restart does not blank them. Parity values are the
exception: the control apps read them, so they are re-set only when the last
hub message is recent (`seed_max_gap_min`).
"""
import datetime
import json
import os
import re
import threading
import time

import appdaemon.plugins.hass.hassapi as hass

from app_helpers import publish_succeeded


# Bump before each deploy and grep the AppDaemon log for it to confirm the
# new file actually landed on the host.
VERSION = "2026-12-12-1"

# `+` matches the hub serial. The plugin only delivers what its client_topics
# subscribe to; this filter just keeps foreign topics out of the decoder.
DEFAULT_REPORT_TOPIC = "/73bkTV/+/properties/report"
DEFAULT_STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "zendure_mqtt_reader_state.json")

# Zendure sends this for "remaining time" when the answer is unknown/infinite.
REMAIN_TIME_UNKNOWN = 59940
# A message with at least this many properties is treated as a full dump.
FULL_DUMP_MIN_PROPS = 15
# Fixed read request: the hub answers with a full report on the report topic.
GETALL_PAYLOAD = '{"properties": ["getAll"]}'
GETALL_TOPIC_SUFFIX = "/properties/read"
DEFAULT_GETALL_TIME = "03:00:00"
# An unchanged value of a new entity is still re-written this often so its
# last_seen attribute does not lie about a field the hub keeps confirming.
REFRESH_SECONDS = 3600
FLUSH_SECONDS = 30
# The hub reports about once a minute. After a longer silence the held parity
# values are too old to steer the setpoint.
DEFAULT_SEED_MAX_GAP_MIN = 30

PACK_STATES = {0: "idle", 1: "charging", 2: "discharging"}
BYPASS_STATES = {0: "False", 1: "True"}   # capitalised: ZendureHubMonitor compares == "True"
PASS_MODES = {0: "Auto", 1: "Off", 2: "On"}
HUB_STATES = {0: "Standby", 1: "Shutdown"}
WIFI_STATES = {0: "Offline", 1: "Online"}
HEAT_STATES = {0: "Inactive", 1: "Active"}
ON_OFF = {0: "Off", 1: "On"}


# ---------------------------------------------------------------------------
# Pure decoding (no self, no AppDaemon, no I/O)
# ---------------------------------------------------------------------------

def is_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def as_code(v):
    """Enum code from a JSON value: int, or a float that is a whole number."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return None


def parse_payload(raw):
    """JSON object from an MQTT payload (str or bytes), or None when it is
    anything else. One bad message must never take down the subscription."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if not isinstance(raw, str):
        return None
    try:
        payload = json.loads(raw)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def topic_regex(pattern):
    """Compile an MQTT topic filter (`+`, `#`) to an anchored regex."""
    out = []
    for part in re.split(r"(\+|#)", pattern):
        if part == "+":
            out.append("[^/]+")
        elif part == "#":
            out.append(".*")
        else:
            out.append(re.escape(part))
    return re.compile("^" + "".join(out) + "$")


def _prop(payload, key):
    props = payload.get("properties")
    return props.get(key) if isinstance(props, dict) else None


def _numeric_prop(key):
    def decode(payload):
        v = _prop(payload, key)
        return v if is_number(v) else None
    return decode


def _enum_prop(key, mapping):
    def decode(payload):
        code = as_code(_prop(payload, key))
        return mapping.get(code)    # other or missing -> None -> hold last
    return decode


def decode_timestamp(payload):
    v = payload.get("timestamp")
    return v if is_number(v) else None


def decode_battery_temperature(payload):
    """Deci-Kelvin of pack 0 to whole deg C, as the YAML does. No packData or
    no maxTemp in it -> None (hold), never 0."""
    packs = payload.get("packData")
    if not isinstance(packs, list) or not packs or not isinstance(packs[0], dict):
        return None
    v = packs[0].get("maxTemp")
    if not is_number(v):
        return None
    return int(round(v * 0.1 - 273.15))


# name -> (friendly name, unit, device_class, decoder). Ids, units, classes
# and friendly names are those of the production zendure_mqtt_sensors.yaml.
PARITY = {
    "timestamp":           ("Zendure MQTT Timestamp", "s", None, decode_timestamp),
    "electriclevel":       ("Zendure MQTT electricLevel", "%", "battery", _numeric_prop("electricLevel")),
    "outputhomepower":     ("Zendure MQTT outputHomePower", "W", "power", _numeric_prop("outputHomePower")),
    "solarinputpower":     ("Zendure MQTT solarInputPower", "W", "power", _numeric_prop("solarInputPower")),
    "solarpower1":         ("Zendure MQTT solarPower1", "W", "power", _numeric_prop("solarPower1")),
    "solarpower2":         ("Zendure MQTT solarPower2", "W", "power", _numeric_prop("solarPower2")),
    "packinputpower":      ("Zendure MQTT packInputPower", "W", "power", _numeric_prop("packInputPower")),
    "outputpackpower":     ("Zendure MQTT outputPackPower", "W", "power", _numeric_prop("outputPackPower")),
    "bypass":              ("Zendure MQTT Bypass", None, None, _enum_prop("pass", BYPASS_STATES)),
    "packstate":           ("Zendure MQTT packState", None, None, _enum_prop("packState", PACK_STATES)),
    "battery_temperature": ("Zendure MQTT Battery Temperature", "°C", "temperature", decode_battery_temperature),
}


def parity_entity(name, dry_run):
    return f"sensor.zendure_mqtt_{name}" + ("_shadow" if dry_run else "")


def parity_attributes(name, dry_run):
    friendly, unit, device_class, _ = PARITY[name]
    attrs = {"friendly_name": friendly + (" (shadow)" if dry_run else "")}
    if unit:
        attrs["unit_of_measurement"] = unit
    if device_class:
        attrs["device_class"] = device_class
    return attrs


def decode_parity(payload):
    """{name: state string} for the parity fields present and valid in this
    message. Absent or invalid fields are simply not in the result."""
    out = {}
    for name, (_, _, _, decode) in PARITY.items():
        v = decode(payload)
        if v is not None:
            out[name] = str(v)
    return out


def valid_parity_state(name, state):
    """Is this HA state usable as a seed for the parity sensor `name`?"""
    if state in (None, "", "unknown", "unavailable"):
        return False
    if name == "bypass":
        return state in BYPASS_STATES.values()
    if name == "packstate":
        return state in PACK_STATES.values()
    try:
        float(state)
    except (TypeError, ValueError):
        return False
    return True


# New entities. Converters take the raw JSON value and return
# (state, extra attributes) or raise ValueError/TypeError when unusable.
# Cycle counters, wifiName/mac/ip and the envelope are deliberately not
# exposed: counters are noise, wifi/mac/ip are device metadata.

def conv_direct(v):
    if not is_number(v):
        raise ValueError(v)
    return v, {}


def conv_scaled(divisor, digits):
    def conv(v):
        if not is_number(v):
            raise ValueError(v)
        return round(v / divisor, digits), {"raw": v}
    return conv


def conv_enum(mapping):
    def conv(v):
        label = mapping.get(as_code(v))
        if label is None:
            raise ValueError(v)
        return label, {"raw": v}
    return conv


def conv_minutes(v):
    if not is_number(v):
        raise ValueError(v)
    if v == REMAIN_TIME_UNKNOWN:
        return "unknown", {"raw": v}
    return v, {"raw": v}


def conv_decikelvin(v):
    if not is_number(v):
        raise ValueError(v)
    return round(v * 0.1 - 273.15, 1), {"raw": v}


def conv_text(v):
    if isinstance(v, (dict, list)) or v is None:
        raise ValueError(v)
    return v, {}


# property -> (entity suffix, friendly name, unit, device_class, converter)
HUB_FIELDS = {
    "outputLimit":       ("output_limit", "Output Limit", "W", "power", conv_direct),
    "inputLimit":        ("input_limit", "Input Limit", "W", "power", conv_direct),
    "inverseMaxPower":   ("inverse_max_power", "Inverter Max Power", "W", "power", conv_direct),
    "minSoc":            ("min_soc", "Min SoC", "%", None, conv_scaled(10, 1)),
    "socSet":            ("soc_set", "Target SoC", "%", None, conv_scaled(10, 1)),
    "passMode":          ("pass_mode", "Bypass Mode", None, None, conv_enum(PASS_MODES)),
    "hubState":          ("hub_state", "Hub State", None, None, conv_enum(HUB_STATES)),
    "wifiState":         ("wifi_state", "WiFi State", None, None, conv_enum(WIFI_STATES)),
    "heatState":         ("heat_state", "Heater", None, None, conv_enum(HEAT_STATES)),
    "masterSwitch":      ("master_switch", "Master Switch", None, None, conv_enum(ON_OFF)),
    "buzzerSwitch":      ("buzzer_switch", "Buzzer", None, None, conv_enum(ON_OFF)),
    "autoRecover":       ("auto_recover", "Auto Recover", None, None, conv_enum(ON_OFF)),
    "packNum":           ("pack_num", "Pack Count", None, None, conv_direct),
    "remainOutTime":     ("remain_out_time", "Discharge Time Left", "min", None, conv_minutes),
    "remainInputTime":   ("remain_input_time", "Charge Time Left", "min", None, conv_minutes),
    "autoModel":         ("auto_model", "Auto Model", None, None, conv_text),
    "smartMode":         ("smart_mode", "Smart Mode", None, None, conv_text),
    "inputMode":         ("input_mode", "Input Mode", None, None, conv_text),
    "pvBrand":           ("pv_brand", "PV Brand", None, None, conv_text),
    "blueOta":           ("blue_ota", "Bluetooth OTA", None, None, conv_text),
    "gridPower":         ("grid_power", "Grid Power", "W", "power", conv_direct),
    "smartPower":        ("smart_power", "Smart Power", "W", "power", conv_direct),
    "masterSoftVersion": ("soft_version", "Firmware Version", None, None, conv_text),
    "masterhaerVersion": ("hard_version", "Hardware Version", None, None, conv_text),
}

# packData[] key -> (entity suffix, friendly name, unit, device_class, converter)
PACK_FIELDS = {
    "socLevel":    ("soc", "SoC", "%", "battery", conv_direct),
    "soh":         ("soh", "SoH", "%", None, conv_scaled(10, 1)),
    "maxTemp":     ("max_temp", "Max Cell Temp", "°C", "temperature", conv_decikelvin),
    "maxVol":      ("max_vol", "Max Cell Voltage", "V", "voltage", conv_scaled(100, 2)),
    "minVol":      ("min_vol", "Min Cell Voltage", "V", "voltage", conv_scaled(100, 2)),
    "totalVol":    ("total_vol", "Pack Voltage", "V", "voltage", conv_scaled(100, 2)),
    "power":       ("power", "Power", "W", "power", conv_direct),
    "state":       ("state", "State", None, None, conv_enum(PACK_STATES)),
    "softVersion": ("soft_version", "Firmware Version", None, None, conv_text),
}

# Properties that parity sensors consume (so they are not "unhandled").
PARITY_PROPS = {"electricLevel", "outputHomePower", "solarInputPower", "solarPower1",
                "solarPower2", "packInputPower", "outputPackPower", "pass", "packState"}


def hub_entity(field):
    return f"sensor.zendure_hub_{HUB_FIELDS[field][0]}"


def pack_slug(sn):
    return re.sub(r"[^a-z0-9]+", "_", str(sn).lower()).strip("_")


def pack_entity(sn, field):
    return f"sensor.zendure_pack_{pack_slug(sn)}_{PACK_FIELDS[field][0]}"


def render(spec, raw):
    """(state, attributes without last_seen) for a new entity, or None when
    the raw value cannot be decoded (hold last)."""
    _, friendly, unit, device_class, conv = spec
    try:
        state, extra = conv(raw)
    except (TypeError, ValueError):
        return None
    attrs = {"friendly_name": friendly}
    if unit:
        attrs["unit_of_measurement"] = unit
    if device_class:
        attrs["device_class"] = device_class
    attrs.update(extra)
    return str(state), attrs


def extract_new(payload):
    """Raw values of the new-entity fields present in this message.

    Returns (hub {field: raw}, packs {sn: {field: raw}}, unhandled set of
    property names that nothing decodes, number of properties)."""
    hub, packs, unhandled = {}, {}, set()
    props = payload.get("properties")
    if not isinstance(props, dict):
        props = {}
    for key, value in props.items():
        if key in HUB_FIELDS:
            hub[key] = value
        elif key not in PARITY_PROPS:
            unhandled.add(key)
    pack_data = payload.get("packData")
    if isinstance(pack_data, list):
        for entry in pack_data:
            if not isinstance(entry, dict) or not entry.get("sn"):
                continue
            sn = str(entry["sn"])
            for key, value in entry.items():
                if key in PACK_FIELDS:
                    packs.setdefault(sn, {})[key] = value
    return hub, packs, unhandled, len(props)


def getall_topic_ok(topic):
    """Is this a topic the getAll request may be published to? Only a read
    topic: the write topic commands a real battery and inverter."""
    return (isinstance(topic, str)
            and topic.endswith(GETALL_TOPIC_SUFFIX)
            and len(topic) > len(GETALL_TOPIC_SUFFIX))


def is_full_dump(n_props, packs):
    """A full report: many top-level properties, or a pack entry carrying a
    rare field (a getAll answer can have few top-level properties)."""
    if n_props >= FULL_DUMP_MIN_PROPS:
        return True
    return any("soh" in fields or "softVersion" in fields for fields in packs.values())


def load_store(text):
    """Persisted store from file text; anything unusable gives an empty one."""
    empty = {"parity": {}, "hub": {}, "packs": {}}
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return empty
    if not isinstance(data, dict):
        return empty
    store = {}
    for key in empty:
        store[key] = data[key] if isinstance(data.get(key), dict) else {}
    if is_number(data.get("last_message_ts")):
        store["last_message_ts"] = data["last_message_ts"]
    return store


def message_gap_minutes(store, now):
    """Minutes since the last hub message in the store, None when unknown."""
    last = store.get("last_message_ts")
    return (now - last) / 60 if is_number(last) else None


def iso_utc(epoch):
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# AppDaemon glue
# ---------------------------------------------------------------------------

class ZendureMqttReader(hass.Hass):

    def initialize(self):
        a = self.args
        # dry_run is config-only - see ZendureSetpoint. Default True (shadow)
        # so a missing key never overwrites the live YAML sensors.
        self.dry_run = bool(a.get("dry_run", True))
        self.topic_re = topic_regex(a.get("report_topic", DEFAULT_REPORT_TOPIC))
        self.state_file = a.get("state_file", DEFAULT_STATE_FILE)
        self.seed_max_gap_min = float(a.get("seed_max_gap_min", DEFAULT_SEED_MAX_GAP_MIN))

        self._lock = threading.Lock()
        self._written = {}          # entity_id -> (state string, epoch written)
        self._dirty_store = False
        self._dirty_info = True
        self.store = self._read_store()
        self.messages = 0
        self.parse_errors = 0
        self.last_message = None    # epoch
        self.last_dump = None       # epoch
        self.last_getall = None     # epoch of the last request sent
        self.unhandled = set()

        self._seed()
        self.listen_event(self._on_mqtt, "MQTT_MESSAGE", namespace="mqtt")
        # An HA core restart wipes API-created states while this app keeps
        # running; write everything held again once HA is back.
        self.listen_event(self._on_ha_started, "homeassistant_started")
        self.run_every(self._flush, f"now+{FLUSH_SECONDS}", FLUSH_SECONDS)

        # Off unless configured; a topic that is not a read topic disables it.
        self.getall_topic = a.get("getall_topic")
        if self.getall_topic is not None and not getall_topic_ok(self.getall_topic):
            self.log(f"getall_topic {self.getall_topic!r} does not end in "
                     f"{GETALL_TOPIC_SUFFIX}: getAll request disabled", level="ERROR")
            self.getall_topic = None
        if self.getall_topic:
            self.run_daily(self._request_getall, str(a.get("getall_time", DEFAULT_GETALL_TIME)))

        mode = "shadow" if self.dry_run else "live"
        self.log(f"ZendureMqttReader started (version: {VERSION}, mode: {mode})")

    # ------------------------------------------------------------------
    # Startup: seed from current HA state, then from the JSON file
    # ------------------------------------------------------------------

    def _now(self):
        return time.time()

    def _read_store(self):
        try:
            with open(self.state_file, encoding="utf-8") as f:
                return load_store(f.read())
        except OSError:
            return load_store(None)

    def _seed(self):
        """Hold values from before the restart. The JSON file covers an HA
        restart that emptied the entities and everything the new entities need.
        A field's own age never expires it (the hub only sends changes), but
        after too long without any hub message no parity value is seeded, and
        in live mode the parity entities are set to unknown. In
        shadow mode the real entity is the YAML sensor, which keeps updating,
        so it wins over the file; in live mode it is our own earlier write and
        proves nothing."""
        now = self._now()
        gap = message_gap_minutes(self.store, now)
        # abs: a timestamp far in the future (clock jump) is no evidence either.
        fresh = gap is not None and abs(gap) <= self.seed_max_gap_min
        if not fresh:
            shown = "unknown" if gap is None else f"{gap:.0f}"
            self.log(f"parity values not seeded: minutes since last hub message: {shown} "
                     f"(limit {self.seed_max_gap_min:g})", level="WARNING")
            # Drop them, or the next message would make them look recent again.
            self.store["parity"] = {}
            self._dirty_store = True
            # Live: HA may still hold what the previous run wrote, and the
            # control apps would read it as current.
            if not self.dry_run:
                for name in PARITY:
                    self._write_parity(name, "unknown")
        for name in PARITY if fresh else ():
            real = self.get_state(f"sensor.zendure_mqtt_{name}") if self.dry_run else None
            if valid_parity_state(name, real):
                self.store["parity"][name] = {"state": str(real), "ts": now}
            held = self.store["parity"].get(name)
            if held and valid_parity_state(name, held.get("state")):
                self._write_parity(name, held["state"])
            else:
                self.store["parity"].pop(name, None)
        for field in HUB_FIELDS:
            held = self.store["hub"].get(field)
            if isinstance(held, dict) and "raw" in held:
                self._write_new(hub_entity(field), HUB_FIELDS[field], held["raw"],
                                held.get("ts"), {}, force=True)
        for sn, fields in self.store["packs"].items():
            if not isinstance(fields, dict):
                continue
            for field, held in fields.items():
                if field in PACK_FIELDS and isinstance(held, dict) and "raw" in held:
                    self._write_new(pack_entity(sn, field), PACK_FIELDS[field], held["raw"],
                                    held.get("ts"), {"sn": sn}, force=True)

    def _on_ha_started(self, *args, **kwargs):
        try:
            with self._lock:
                self._written.clear()
                self._seed()
                self._dirty_info = True
        except Exception as e:
            self.log(f"re-set after HA start failed: {e!r}", level="ERROR")

    # ------------------------------------------------------------------
    # Message handling
    # ------------------------------------------------------------------

    def _on_mqtt(self, event_name, data, *args, **kwargs):
        try:
            self._handle(data)
        except Exception as e:      # never let one message kill the callback
            self.log(f"report message failed: {e!r}", level="ERROR")

    def _handle(self, data):
        if not isinstance(data, dict):
            return
        topic = data.get("topic")
        if isinstance(topic, str) and not self.topic_re.match(topic):
            return
        payload = parse_payload(data.get("payload"))
        now = self._now()
        with self._lock:
            if payload is None:
                self.parse_errors += 1
                self._dirty_info = True
                return
            self.messages += 1
            self.last_message = now
            self._dirty_info = True
            self.store["last_message_ts"] = now
            self._dirty_store = True
            for name, state in decode_parity(payload).items():
                self.store["parity"][name] = {"state": state, "ts": now}
                self._write_parity(name, state)
            hub, packs, unhandled, n_props = extract_new(payload)
            if is_full_dump(n_props, packs):
                self.last_dump = now
            self.unhandled |= unhandled
            for field, raw in hub.items():
                self._remember(self.store["hub"], field, HUB_FIELDS[field], raw, now)
                self._write_new(hub_entity(field), HUB_FIELDS[field], raw, now, {})
            for sn, fields in packs.items():
                for field, raw in fields.items():
                    self._remember(self.store["packs"].setdefault(sn, {}), field, PACK_FIELDS[field], raw, now)
                    self._write_new(pack_entity(sn, field), PACK_FIELDS[field], raw, now, {"sn": sn})

    def _remember(self, bucket, field, spec, raw, now):
        """Keep the value only when it decodes, so garbage never replaces a
        good held value (or the persisted one)."""
        if render(spec, raw) is None:
            return
        bucket[field] = {"raw": raw, "ts": now}
        self._dirty_store = True

    # ------------------------------------------------------------------
    # HA writes
    # ------------------------------------------------------------------

    def _write_parity(self, name, state):
        """Write only when the state differs from what was last written."""
        entity = parity_entity(name, self.dry_run)
        if self._written.get(entity, (None,))[0] == state:
            return
        self.set_state(entity, state=state, attributes=parity_attributes(name, self.dry_run))
        self._written[entity] = (state, self._now())
        self._dirty_store = True

    def _write_new(self, entity, spec, raw, seen, extra, force=False):
        rendered = render(spec, raw)
        if rendered is None:
            return
        state, attrs = rendered
        now = self._now()
        last = self._written.get(entity)
        if not force and last and last[0] == state and now - last[1] < REFRESH_SECONDS:
            return
        attrs.update(extra)
        if isinstance(seen, (int, float)):
            attrs["last_seen"] = iso_utc(seen)
        self.set_state(entity, state=state, attributes=attrs)
        self._written[entity] = (state, now)

    # ------------------------------------------------------------------
    # Daily getAll request
    # ------------------------------------------------------------------

    def _request_getall(self, kwargs):
        """Ask the hub for a full report. A read request, so it is sent in
        dry_run too. Retain stays False: a retained request would be replayed
        to the hub on every reconnect."""
        try:
            if not getall_topic_ok(self.getall_topic):     # belt and braces
                self.log("getAll request refused: not a read topic", level="ERROR")
                return
            result = self.call_service("mqtt/publish", topic=self.getall_topic,
                                       payload=GETALL_PAYLOAD, retain=False, qos=0)
            if not publish_succeeded(result):
                self.log("getAll request not delivered", level="WARNING")
                return
            with self._lock:
                self.last_getall = self._now()
                self._dirty_info = True
            self.log("getAll request sent")
        except Exception as e:
            self.log(f"getAll request failed: {e!r}", level="ERROR")

    # ------------------------------------------------------------------
    # Periodic: report info sensor + persistence
    # ------------------------------------------------------------------

    def _flush(self, kwargs):
        try:
            with self._lock:
                if self._dirty_info:
                    self._write_info()
                    self._dirty_info = False
                if self._dirty_store:
                    self._save_store()
                    self._dirty_store = False
        except Exception as e:
            self.log(f"flush failed: {e!r}", level="ERROR")

    def _write_info(self):
        attrs = {
            "friendly_name": "Zendure Report Info",
            "device_class": "timestamp",
            "version": VERSION,
            "mode": "shadow" if self.dry_run else "live",
            "messages": self.messages,
            "parse_errors": self.parse_errors,
            "packs": sorted(pack_slug(sn) for sn in self.store["packs"]),
            "unhandled_fields": sorted(self.unhandled),
        }
        if self.last_dump:
            attrs["last_full_dump"] = iso_utc(self.last_dump)
        if self.last_getall:
            attrs["last_getall"] = iso_utc(self.last_getall)
        state = iso_utc(self.last_message) if self.last_message else "unknown"
        self.set_state("sensor.zendure_report_info", state=state, attributes=attrs)

    def _save_store(self):
        tmp = f"{self.state_file}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.store, f)
            os.replace(tmp, self.state_file)
        except OSError as e:
            self.log(f"state file not written: {e!r}", level="WARNING")
