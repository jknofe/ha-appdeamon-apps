"""Tests for ZendureMqttReader: pure decoding plus the glue with a fake host.

The hub streams only changed values, so most of these pin the hold-last
behaviour: an absent or invalid field must never overwrite or blank anything.
"""
import json
import os
import re

import pytest

import ZendureMqttReader as zr
from ZendureMqttReader import (
    ZendureMqttReader,
    decode_battery_temperature,
    decode_parity,
    extract_new,
    load_store,
    parity_entity,
    parse_payload,
    render,
    topic_regex,
    valid_parity_state,
)


def msg(**props):
    return {"timestamp": 1796558960, "properties": props}


# ----------------------------------------------------------------------
# Pure decoding
# ----------------------------------------------------------------------

@pytest.mark.parametrize("code,expected", [(0, "idle"), (1, "charging"), (2, "discharging")])
def test_packstate_codes(code, expected):
    assert decode_parity(msg(packState=code))["packstate"] == expected


@pytest.mark.parametrize("bad", [3, -1, "1", None, True, 1.5])
def test_packstate_other_values_hold(bad):
    assert "packstate" not in decode_parity(msg(packState=bad))


@pytest.mark.parametrize("code,expected", [(0, "False"), (1, "True")])
def test_bypass_codes_are_capitalised_strings(code, expected):
    # ZendureHubMonitor compares == "True".
    assert decode_parity(msg(**{"pass": code}))["bypass"] == expected


@pytest.mark.parametrize("bad", [2, None, "1", False])
def test_bypass_other_values_hold(bad):
    assert "bypass" not in decode_parity(msg(**{"pass": bad}))


def test_battery_temperature_decikelvin_rounded_to_whole_degrees():
    assert decode_battery_temperature({"packData": [{"sn": "A", "maxTemp": 2831}]}) == 10
    assert decode_battery_temperature({"packData": [{"sn": "A", "maxTemp": 2981}]}) == 25


def test_battery_temperature_uses_pack_zero_only():
    payload = {"packData": [{"sn": "A", "maxTemp": 2831}, {"sn": "B", "maxTemp": 2981}]}
    assert decode_battery_temperature(payload) == 10


@pytest.mark.parametrize("payload", [
    {}, {"packData": []}, {"packData": "x"}, {"packData": [{"sn": "A", "power": 5}]},
    {"packData": [{"sn": "A", "maxTemp": "hot"}]}, {"packData": ["A"]},
])
def test_battery_temperature_skipped_without_usable_maxtemp(payload):
    assert decode_battery_temperature(payload) is None
    assert "battery_temperature" not in decode_parity(payload)


def test_delta_message_decodes_only_present_fields():
    out = decode_parity({"properties": {"packInputPower": 523}})
    assert out == {"packinputpower": "523"}


def test_numeric_fields_pass_through_and_reject_non_numbers():
    out = decode_parity(msg(electricLevel=93, outputHomePower="x", solarInputPower=True))
    assert out == {"timestamp": "1796558960", "electriclevel": "93"}


def test_properties_not_a_dict_is_ignored():
    assert decode_parity({"properties": [1, 2]}) == {}


@pytest.mark.parametrize("raw,ok", [
    ('{"a": 1}', True), (b'{"a": 1}', True), ("not json", False), ("[1]", False),
    ("", False), (None, False), (b"\xff\xfe", False), (42, False),
])
def test_parse_payload(raw, ok):
    assert (parse_payload(raw) is not None) is ok


def test_shadow_entity_naming():
    assert parity_entity("bypass", True) == "sensor.zendure_mqtt_bypass_shadow"
    assert parity_entity("bypass", False) == "sensor.zendure_mqtt_bypass"


def test_parity_ids_match_production_yaml():
    assert set(zr.PARITY) == {
        "timestamp", "electriclevel", "outputhomepower", "solarinputpower", "solarpower1",
        "solarpower2", "packinputpower", "outputpackpower", "bypass", "packstate",
        "battery_temperature",
    }


def test_topic_regex_wildcard_matches_any_serial_only():
    rx = topic_regex("/73bkTV/+/properties/report")
    assert rx.match("/73bkTV/ANYSERIAL/properties/report")
    assert not rx.match("73bkTV/X/properties/report")
    assert not rx.match("/73bkTV/X/properties/write")
    assert not rx.match("/73bkTV/a/b/properties/report")


@pytest.mark.parametrize("name,state,ok", [
    ("bypass", "True", True), ("bypass", "unknown", False), ("bypass", "1", False),
    ("packstate", "charging", True), ("packstate", "foo", False),
    ("electriclevel", "93", True), ("electriclevel", "unavailable", False),
    ("electriclevel", "abc", False), ("electriclevel", None, False),
])
def test_valid_parity_state(name, state, ok):
    assert valid_parity_state(name, state) is ok


def test_hub_scaled_and_enum_fields():
    out, _, _, n = extract_new(msg(minSoc=200, socSet=1000, passMode=0, remainOutTime=59940,
                                   packNum=1, outputHomePower=5, packInputPower=1, mystery=7))
    assert n == 8
    assert render(zr.HUB_FIELDS["minSoc"], out["minSoc"])[0] == "20.0"
    assert render(zr.HUB_FIELDS["socSet"], out["socSet"])[0] == "100.0"
    assert render(zr.HUB_FIELDS["passMode"], 0)[0] == "Auto"
    assert render(zr.HUB_FIELDS["passMode"], 9) is None
    # Sentinel is not a real estimate.
    assert render(zr.HUB_FIELDS["remainOutTime"], 59940)[0] == "unknown"
    assert render(zr.HUB_FIELDS["remainOutTime"], 150)[0] == "150"
    assert "outputHomePower" not in out and "packInputPower" not in out


def test_unhandled_fields_are_reported_not_decoded():
    _, _, unhandled, _ = extract_new(msg(mystery=7, outputHomePowerCycle=3, electricLevel=1))
    assert unhandled == {"mystery", "outputHomePowerCycle"}


def test_pack_fields_grouped_by_serial_with_scaling():
    payload = {"packData": [
        {"sn": "ZZ0EXAMPLE00001", "soh": 978, "maxTemp": 2981, "maxVol": 326, "power": 537},
        {"sn": "ZZ0EXAMPLE00002", "socLevel": 59},
        {"power": 3},                      # no serial: cannot be grouped, skipped
        "junk",
    ]}
    _, packs, _, _ = extract_new(payload)
    assert set(packs) == {"ZZ0EXAMPLE00001", "ZZ0EXAMPLE00002"}
    f = zr.PACK_FIELDS
    assert render(f["soh"], 978)[0] == "97.8"
    assert render(f["maxTemp"], 2981)[0] == "25.0"
    assert render(f["maxVol"], 326)[0] == "3.26"
    assert zr.pack_entity("ZZ0EXAMPLE00001", "soh") == "sensor.zendure_pack_zz0example00001_soh"


def test_load_store_tolerates_damage():
    empty = {"parity": {}, "hub": {}, "packs": {}}
    assert load_store(None) == empty
    assert load_store("not json") == empty
    assert load_store("[1]") == empty
    assert load_store('{"hub": 5}') == empty


def test_module_never_writes_to_the_write_topic():
    # The write topic commands a real battery and inverter. The only publish
    # is the getAll read request, which is not retained.
    with open(zr.__file__, encoding="utf-8") as f:
        source = f.read().lower()
    for forbidden in ("properties/write", "mqtt_write", "mosquitto_pub", "retain=true"):
        assert forbidden not in source, forbidden
    assert source.count("self.call_service(") == 1
    assert "retain=false" in source


@pytest.mark.parametrize("topic,ok", [
    ("iot/73bkTV/SE7546CU/properties/read", True),
    ("iot/73bkTV/SE7546CU/properties/write", False),
    ("shadow/iot/73bkTV/SE7546CU/properties/write", False),
    ("iot/73bkTV/SE7546CU/properties/read/extra", False),
    ("/properties/read", False),
    ("", False),
    (None, False),
    (5, False),
])
def test_getall_topic_ok(topic, ok):
    assert zr.getall_topic_ok(topic) is ok


def test_is_full_dump():
    assert zr.is_full_dump(zr.FULL_DUMP_MIN_PROPS, {}) is True
    assert zr.is_full_dump(3, {}) is False
    assert zr.is_full_dump(3, {"SN1": {"socLevel": 50, "power": 0}}) is False
    assert zr.is_full_dump(3, {"SN1": {"soh": 976}}) is True
    assert zr.is_full_dump(3, {"SN1": {"socLevel": 50}, "SN2": {"softVersion": "1.2"}}) is True


# ----------------------------------------------------------------------
# Glue, with a fake AppDaemon host
# ----------------------------------------------------------------------

class FakeReader(ZendureMqttReader):
    def __init__(self, args, states=None, clock=1000.0):
        self.args = args
        self.states = dict(states or {})
        self.sets = []
        self.logs = []
        self.events = []
        self.calls = []
        self.daily = None
        self.service_result = {"success": True}
        self.clock = clock

    def get_state(self, entity_id, **kw):
        return self.states.get(entity_id)

    def set_state(self, entity_id, state=None, attributes=None, **kw):
        self.sets.append((entity_id, state, attributes))
        self.states[entity_id] = state

    def listen_event(self, cb, event, **kw):
        self.events.append((event, kw.get("namespace")))

    def run_every(self, cb, start, interval, **kw):
        pass

    def run_daily(self, cb, start, **kw):
        self.daily = (cb, start)

    def call_service(self, service, **kw):
        self.calls.append((service, kw))
        if isinstance(self.service_result, Exception):
            raise self.service_result
        return self.service_result

    def log(self, msg, level="INFO"):
        self.logs.append((level, msg))

    def _now(self):
        return self.clock

    def send(self, payload, topic="/73bkTV/SN1/properties/report"):
        if not isinstance(payload, (str, bytes)):
            payload = json.dumps(payload)
        self.sets.clear()
        self._on_mqtt("MQTT_MESSAGE", {"topic": topic, "payload": payload})
        return {e: s for e, s, _ in self.sets}


@pytest.fixture
def state_file(tmp_path):
    return str(tmp_path / "state.json")


def make(state_file, states=None, **args):
    app = FakeReader({"state_file": state_file, **args}, states)
    app.initialize()
    return app


def test_started_log_carries_version(state_file):
    app = make(state_file)
    assert any(f"started (version: {zr.VERSION}" in m for _, m in app.logs)
    assert ("MQTT_MESSAGE", "mqtt") in app.events


def test_dry_run_defaults_to_shadow(state_file):
    app = make(state_file)
    assert app.dry_run is True
    written = app.send(msg(packInputPower=5))
    assert "sensor.zendure_mqtt_packinputpower_shadow" in written
    assert "sensor.zendure_mqtt_packinputpower" not in written


def test_live_mode_writes_the_real_ids(state_file):
    app = make(state_file, dry_run=False)
    written = app.send(msg(packInputPower=5))
    assert "sensor.zendure_mqtt_packinputpower" in written


def test_shadow_attributes_match_production_yaml(state_file):
    app = make(state_file)
    app.send(msg(electricLevel=93))
    attrs = {e: a for e, _, a in app.sets}["sensor.zendure_mqtt_electriclevel_shadow"]
    assert attrs["unit_of_measurement"] == "%"
    assert attrs["device_class"] == "battery"
    assert attrs["friendly_name"].startswith("Zendure MQTT electricLevel")
    app.send({"packData": [{"sn": "A", "maxTemp": 2831}]})
    attrs = {e: a for e, _, a in app.sets}["sensor.zendure_mqtt_battery_temperature_shadow"]
    assert (attrs["unit_of_measurement"], attrs["device_class"]) == ("°C", "temperature")


def test_delta_message_leaves_the_other_entities_alone(state_file):
    app = make(state_file)
    app.send({"timestamp": 1, "properties": {"electricLevel": 90, "packInputPower": 1,
                                             "packState": 2, "pass": 0}})
    written = app.send({"properties": {"packInputPower": 523}})
    assert written == {"sensor.zendure_mqtt_packinputpower_shadow": "523"}
    assert app.states["sensor.zendure_mqtt_electriclevel_shadow"] == "90"
    assert app.states["sensor.zendure_mqtt_packstate_shadow"] == "discharging"
    assert app.states["sensor.zendure_mqtt_bypass_shadow"] == "False"


def test_unchanged_value_is_not_rewritten(state_file):
    app = make(state_file)
    app.send(msg(packInputPower=5))
    written = app.send({"properties": {"packInputPower": 5}})
    assert written == {}


def test_invalid_value_holds_last(state_file):
    app = make(state_file)
    app.send({"properties": {"packState": 1}})
    assert app.send({"properties": {"packState": 9}}) == {}
    assert app.states["sensor.zendure_mqtt_packstate_shadow"] == "charging"


@pytest.mark.parametrize("bad", ["not json", b"\xff", "[1,2]", "", "null"])
def test_malformed_message_is_contained(state_file, bad):
    app = make(state_file)
    app.send({"properties": {"electricLevel": 50}})
    assert app.send(bad) == {}
    assert app.parse_errors == 1
    assert app.states["sensor.zendure_mqtt_electriclevel_shadow"] == "50"
    assert app.send({"properties": {"electricLevel": 51}}) == {"sensor.zendure_mqtt_electriclevel_shadow": "51"}


def test_exception_in_handler_never_escapes(state_file):
    app = make(state_file)
    app._on_mqtt("MQTT_MESSAGE", None)
    app._on_mqtt("MQTT_MESSAGE", {"payload": '{"properties": {"electricLevel": 1}}'})
    app.set_state = None            # now every write blows up
    app._on_mqtt("MQTT_MESSAGE", {"payload": '{"properties": {"electricLevel": 2}}'})
    assert any(level == "ERROR" for level, _ in app.logs)


def test_foreign_topic_is_ignored(state_file):
    app = make(state_file)
    assert app.send(msg(electricLevel=5), topic="/other/SN/properties/report") == {}


def test_restart_seeds_shadow_from_real_sensors(state_file):
    # A restart must not blank SoC, or the setpoint app would force charge.
    real = {"sensor.zendure_mqtt_electriclevel": "93", "sensor.zendure_mqtt_packstate": "charging",
            "sensor.zendure_mqtt_bypass": "unknown", "sensor.zendure_mqtt_outputpackpower": "21"}
    write_store(state_file, last_message_ts=1000.0)
    app = make(state_file, real)
    assert app.states["sensor.zendure_mqtt_electriclevel_shadow"] == "93"
    assert app.states["sensor.zendure_mqtt_packstate_shadow"] == "charging"
    assert app.states["sensor.zendure_mqtt_outputpackpower_shadow"] == "21"
    assert "sensor.zendure_mqtt_bypass_shadow" not in app.states       # unknown is not a seed
    # And a fresh value after the seed still writes, an equal one does not.
    assert app.send({"properties": {"electricLevel": 93}}) == {}
    assert app.send({"properties": {"electricLevel": 92}}) == {"sensor.zendure_mqtt_electriclevel_shadow": "92"}


def test_restart_seeds_from_file_when_real_sensor_is_empty(state_file):
    first = make(state_file)
    first.send({"properties": {"electricLevel": 77, "minSoc": 200}})
    first._flush({})
    second = make(state_file, {"sensor.zendure_mqtt_electriclevel": "unknown"})
    assert second.states["sensor.zendure_mqtt_electriclevel_shadow"] == "77"
    assert second.states["sensor.zendure_hub_min_soc"] == "20.0"


def write_store(path, **store):
    with open(path, "w") as f:
        json.dump(store, f)


def old_store(path, gap_min):
    """State file whose last hub message is gap_min before the fake clock."""
    write_store(path,
                last_message_ts=1000.0 - gap_min * 60,
                parity={"electriclevel": {"state": "77", "ts": -90000.0}},
                hub={"minSoc": {"raw": 200, "ts": -90000.0}},
                packs={"A": {"soh": {"raw": 978, "ts": -90000.0}}})


SOC = "sensor.zendure_mqtt_electriclevel"


def warnings(app):
    return [m for level, m in app.logs if level == "WARNING"]


def test_seed_within_gap_even_when_the_field_itself_is_old(state_file):
    old_store(state_file, 29)
    app = make(state_file)
    assert app.states[SOC + "_shadow"] == "77"
    assert warnings(app) == []


@pytest.mark.parametrize("dry_run", [True, False])
def test_gap_too_large_seeds_no_parity_but_hub_and_pack(state_file, dry_run):
    old_store(state_file, 31)
    app = make(state_file, {SOC: "60"}, dry_run=dry_run)
    assert not [s for e, s, _ in app.sets
                if e.startswith("sensor.zendure_mqtt_") and s != "unknown"]
    assert app.states["sensor.zendure_hub_min_soc"] == "20.0"
    assert app.states["sensor.zendure_pack_a_soh"] == "97.8"
    assert len(warnings(app)) == 1 and "31" in warnings(app)[0]


def test_gap_limit_is_configurable(state_file):
    old_store(state_file, 31)
    app = make(state_file, seed_max_gap_min=45)
    assert app.states[SOC + "_shadow"] == "77"


@pytest.mark.parametrize("last", [{}, {"last_message_ts": "soon"}, {"last_message_ts": 999999.0}])
def test_missing_or_implausible_message_time_does_not_seed(state_file, last):
    write_store(state_file, parity={"electriclevel": {"state": "77", "ts": 1000.0}}, **last)
    app = make(state_file, {SOC: "60"})
    assert app.sets == []                    # shadow: nothing cleared either
    assert len(warnings(app)) == 1


def test_stale_values_do_not_return_after_a_later_message(state_file):
    old_store(state_file, 31)
    first = make(state_file)
    first.send({"timestamp": 5})
    first._flush({})
    second = make(state_file)
    assert SOC + "_shadow" not in second.states


def test_live_gap_too_large_sets_every_parity_entity_to_unknown(state_file):
    old_store(state_file, 31)
    app = make(state_file, {SOC: "60"}, dry_run=False)
    written = {e: (s, a) for e, s, a in app.sets if e.startswith("sensor.zendure_mqtt_")}
    assert set(written) == {f"sensor.zendure_mqtt_{name}" for name in zr.PARITY}
    assert {s for s, _ in written.values()} == {"unknown"}
    for name in zr.PARITY:
        assert written[f"sensor.zendure_mqtt_{name}"][1] == zr.parity_attributes(name, False)
    # The next report replaces unknown as usual.
    assert app.send({"properties": {"electricLevel": 60}}) == {SOC: "60"}


def test_shadow_gap_too_large_writes_no_real_entity(state_file):
    old_store(state_file, 31)
    app = make(state_file, {SOC: "60"})
    assert not [e for e, _, _ in app.sets if e.startswith("sensor.zendure_mqtt_")]
    assert app.states == {SOC: "60", "sensor.zendure_hub_min_soc": "20.0",
                          "sensor.zendure_pack_a_soh": "97.8"}


def test_ha_restart_after_hub_silence_sets_parity_unknown(state_file):
    app = make(state_file, dry_run=False)
    app.send(msg(electricLevel=70))
    app.clock += 31 * 60
    app.sets.clear()
    app._on_ha_started("homeassistant_started", {})
    assert {s for e, s, _ in app.sets if e.startswith("sensor.zendure_mqtt_")} == {"unknown"}


def test_live_mode_does_not_refresh_from_its_own_entity(state_file):
    old_store(state_file, 1)
    app = make(state_file, {SOC: "60", "sensor.zendure_mqtt_solarpower1": "5"}, dry_run=False)
    assert app.states[SOC] == "77"
    assert app.store["parity"] == {"electriclevel": {"state": "77", "ts": -90000.0}}


@pytest.mark.parametrize("payload", [{"timestamp": 5}, msg(electricLevel=1), {}])
def test_every_message_updates_and_persists_last_message_time(state_file, payload):
    app = make(state_file)
    app.clock = 2000.0
    app.send(payload)
    app._flush({})
    app.clock = 2060.0
    app.send(payload)
    app._flush({})
    with open(state_file) as f:
        assert load_store(f.read())["last_message_ts"] == 2060.0


def test_unreadable_message_is_not_a_hub_message(state_file):
    app = make(state_file)
    app.send("garbage")
    assert "last_message_ts" not in app.store


def test_no_seed_source_writes_nothing_bogus(state_file):
    app = make(state_file)
    assert app.sets == []


def test_real_state_beats_file_on_restart(state_file):
    first = make(state_file)
    first.send({"properties": {"electricLevel": 50}})
    first._flush({})
    second = make(state_file, {"sensor.zendure_mqtt_electriclevel": "60"})
    assert second.states["sensor.zendure_mqtt_electriclevel_shadow"] == "60"


def test_corrupt_state_file_does_not_stop_startup(state_file):
    with open(state_file, "w") as f:
        f.write("{broken")
    app = make(state_file)
    assert app.send({"properties": {"minSoc": 100}}) != {}


def test_new_entities_use_final_ids_in_shadow_mode(state_file):
    app = make(state_file)
    written = app.send({"properties": {"minSoc": 100, "passMode": 2},
                        "packData": [{"sn": "ZZ0EXAMPLE00001", "soh": 978, "power": 5}]})
    assert written["sensor.zendure_hub_min_soc"] == "10.0"
    assert written["sensor.zendure_hub_pass_mode"] == "On"
    assert written["sensor.zendure_pack_zz0example00001_soh"] == "97.8"
    attrs = {e: a for e, _, a in app.sets}["sensor.zendure_pack_zz0example00001_soh"]
    assert attrs["sn"] == "ZZ0EXAMPLE00001"
    assert attrs["last_seen"].startswith("1970-01-01T00:16:40")      # fake clock 1000 s


def test_rare_field_keeps_value_and_last_seen_across_restart(state_file):
    first = make(state_file, clock=1000.0)
    first.send({"packData": [{"sn": "ZZ0EXAMPLE00001", "soh": 978}]})
    first._flush({})
    later = FakeReader({"state_file": state_file}, clock=900000.0)
    later.initialize()
    attrs = {e: a for e, _, a in later.sets}["sensor.zendure_pack_zz0example00001_soh"]
    assert later.states["sensor.zendure_pack_zz0example00001_soh"] == "97.8"
    assert attrs["last_seen"].startswith("1970-01-01T00:16:40")      # original, not restart time


def test_absent_rare_field_is_never_overwritten(state_file):
    app = make(state_file)
    app.send({"packData": [{"sn": "ZZ0EXAMPLE00001", "soh": 978}]})
    app.send({"packData": [{"sn": "ZZ0EXAMPLE00001", "power": 7}]})
    assert app.states["sensor.zendure_pack_zz0example00001_soh"] == "97.8"


def test_unusable_value_does_not_replace_a_held_one(state_file):
    app = make(state_file)
    app.send({"properties": {"minSoc": 100}})
    app.send({"properties": {"minSoc": "oops"}})
    assert app.store["hub"]["minSoc"]["raw"] == 100


def test_unchanged_new_value_is_refreshed_only_after_an_hour(state_file):
    app = make(state_file)
    app.send({"properties": {"minSoc": 100}})
    app.clock += 60
    assert app.send({"properties": {"minSoc": 100}}) == {}
    app.clock += zr.REFRESH_SECONDS
    assert "sensor.zendure_hub_min_soc" in app.send({"properties": {"minSoc": 100}})


def test_ha_started_rewrites_everything_held(state_file):
    app = make(state_file)
    app.send({"properties": {"electricLevel": 70, "minSoc": 100}})
    app.sets.clear()
    app._on_ha_started("homeassistant_started", {})
    written = {e for e, _, _ in app.sets}
    assert {"sensor.zendure_mqtt_electriclevel_shadow", "sensor.zendure_hub_min_soc"} <= written


READ_TOPIC = "iot/73bkTV/SE7546CU/properties/read"


def info_attrs(app):
    app._flush({})
    return [a for e, _, a in app.sets if e == "sensor.zendure_report_info"][-1]


def test_getall_disabled_without_topic(state_file):
    app = make(state_file)
    assert app.daily is None and app.getall_topic is None


def test_getall_refused_for_a_write_topic(state_file):
    app = make(state_file, getall_topic="iot/73bkTV/SE7546CU/properties/write")
    assert app.daily is None and app.getall_topic is None
    assert any(lvl == "ERROR" for lvl, _ in app.logs)
    app._request_getall({})
    assert app.calls == []


def test_getall_scheduled_and_published_once_not_retained(state_file):
    app = make(state_file, getall_topic=READ_TOPIC, getall_time="03:30:00")
    assert app.daily == (app._request_getall, "03:30:00")
    app._request_getall({})
    assert app.calls == [("mqtt/publish", {"topic": READ_TOPIC, "payload": '{"properties": ["getAll"]}',
                                           "retain": False, "qos": 0})]
    assert info_attrs(app)["last_getall"] == zr.iso_utc(1000.0)


def test_getall_default_time(state_file):
    app = make(state_file, getall_topic=READ_TOPIC)
    assert app.daily[1] == "03:00:00"


@pytest.mark.parametrize("result", [{"success": False}, None, RuntimeError("boom")])
def test_getall_failure_is_logged_and_not_recorded(state_file, result):
    app = make(state_file, getall_topic=READ_TOPIC)
    app.service_result = result
    app._request_getall({})        # must not raise
    assert "last_getall" not in info_attrs(app)
    assert any(lvl in ("WARNING", "ERROR") for lvl, _ in app.logs)


def test_pack_soh_message_counts_as_full_dump(state_file):
    app = make(state_file)
    app.send({"properties": {"minSoc": 100}, "packData": [{"sn": "SN1", "soh": 976}]})
    assert info_attrs(app)["last_full_dump"] == zr.iso_utc(1000.0)


def test_report_info_sensor_and_state_file(state_file):
    app = make(state_file)
    app.send({"properties": {"electricLevel": 70, "mystery": 1}})
    app.send("garbage")
    app._flush({})
    info = [a for e, _, a in app.sets if e == "sensor.zendure_report_info"][-1]
    assert info["messages"] == 1 and info["parse_errors"] == 1
    assert info["unhandled_fields"] == ["mystery"]
    assert os.path.exists(state_file)
    assert json.load(open(state_file))["parity"]["electriclevel"]["state"] == "70"
