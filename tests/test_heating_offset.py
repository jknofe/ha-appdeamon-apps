"""Tests for HeatingOffset: pure functions plus the glue with a fake host."""
import datetime

import pytest

from HeatingOffset import (
    HeatingOffset,
    daily_gap,
    day_stats,
    decide,
    guard_reason,
    history_points,
    load_state,
    next_offset,
    paired_gaps,
    raw_gap,
    record_day,
    season_active,
    target_offset,
    valve_open_within,
    value_at,
)


def test_history_points_uses_last_updated_and_keeps_unavailable():
    # last_changed is stuck (state string "auto"); only last_updated moves
    raw = [
        {"state": "auto", "attributes": {"current_temperature": 21.5},
         "last_changed": "2026-12-12T08:00:00+00:00", "last_updated": "2026-12-12T10:00:00+00:00"},
        {"state": "unavailable", "attributes": {},
         "last_changed": "2026-12-12T08:00:00+00:00", "last_updated": "2026-12-12T09:00:00+00:00"},
    ]
    t = lambda h: datetime.datetime(2026, 12, 12, h, tzinfo=datetime.timezone.utc).timestamp()
    assert history_points(raw, "current_temperature") == [(t(9), None), (t(10), 21.5)]
    assert history_points(raw) == [(t(9), None), (t(10), None)]


def test_history_points_sorted_and_datetime():
    t1 = datetime.datetime(2026, 12, 12, 10, tzinfo=datetime.timezone.utc)
    t0 = datetime.datetime(2026, 12, 12, 9, tzinfo=datetime.timezone.utc)
    raw = [{"state": "2", "last_changed": t1}, {"state": "1", "last_changed": t0}]
    assert history_points(raw) == [(t0.timestamp(), 1.0), (t1.timestamp(), 2.0)]


def test_value_at_holds_unchanged_value_and_unavailable_ends_it():
    pts = [(100, 1.0), (200, 2.0), (300, None)]
    assert value_at(pts, 50) is None
    assert value_at(pts, 150) == 1.0
    assert value_at(pts, 250) == 2.0
    assert value_at(pts, 400) is None
    assert value_at([(0, 3.0)], 10 * 3600) == 3.0   # steady value, no new rows


def test_paired_gaps_only_open_valve_and_available():
    trv = [(0, 22.0)]
    room = [(0, 20.0), (1000, None)]
    valve = [(0, 0.0), (600, 10.0), (1200, 0.0)]
    # grid 300: closed at 0 and 300, open at 600 and 900, room unavailable from 1000
    assert paired_gaps(trv, room, valve, 0, 1500, grid=300) == [2.0, 2.0]
    assert paired_gaps(trv, room, valve, 1000, 1200, grid=300) == []


def test_paired_gaps_valve_lag():
    trv = [(0, 22.0)]
    room = [(0, 20.0)]
    valve = [(0, 10.0), (600, 0.0)]     # open until 600, closed after
    # grid 300 over [0, 6000): closed from 600; lag 3600 keeps samples to 4200
    assert len(paired_gaps(trv, room, valve, 0, 6000, grid=300, lag=0)) == 2
    lagged = paired_gaps(trv, room, valve, 0, 6000, grid=300, lag=3600)
    assert len(lagged) == 14            # t = 0..3900, closed at 600 + 3600 = 4200
    # 30 min after closing counts with lag 60 min, not with lag 0; 90 min after not
    assert paired_gaps(trv, room, valve, 2400, 2401, lag=3600) == [2.0]
    assert paired_gaps(trv, room, valve, 2400, 2401, lag=0) == []
    assert paired_gaps(trv, room, valve, 6000, 6001, lag=3600) == []


def test_valve_lag_sees_a_pulse_between_grid_points():
    valve = [(0, 0.0), (1000, 5.0), (1100, 0.0)]
    assert valve_open_within(valve, 1500, lag=600)
    assert not valve_open_within(valve, 1500, lag=0)
    assert not valve_open_within(valve, 2000, lag=600)


def test_day_stats():
    valve = [(0, 0.0), (600, 10.0)]
    outdoor = [(0, 4.0), (600, 6.0)]
    # grid 300 over [0, 1200): valve open at 600, 900; outdoor 4, 4, 6, 6
    assert day_stats(valve, outdoor, 0, 1200, grid=300) == (5.0, 0.5)
    assert day_stats(valve, [], 0, 1200, grid=300) == (None, 0.5)
    assert day_stats(valve, outdoor, 0, 0) == (None, None)


def test_daily_gap_min_samples():
    assert daily_gap([1.0, 3.0, 2.0], min_samples=3) == 2.0
    assert daily_gap([1.0, 2.0], min_samples=3) is None


def test_raw_gap_variants():
    assert raw_gap(1.7, 0.5, True) == pytest.approx(1.2)
    assert raw_gap(1.7, 0.5, False) == 1.7


def test_target_offset():
    assert target_offset([1.0, 1.4, 1.2]) == -1.2
    assert target_offset([1.0, None, 1.4], min_days=3) is None
    assert target_offset([1.0, None, 1.4, 1.2]) == -1.2


@pytest.mark.parametrize("current,target,expected,reason", [
    (0.0, None, None, "too few usable days"),
    (0.0, -0.4, None, "within deadband"),
    (0.0, -1.2, -0.5, "step"),          # limited to 0.5 K/day
    (0.5, -0.1, 0.0, "step"),
    (0.0, 0.5, 0.5, "step"),
    (-3.5, -4.0, None, "at limit"),     # clamp, nothing to write
    (3.0, 9.0, 3.5, "step"),
])
def test_next_offset(current, target, expected, reason):
    assert next_offset(current, target) == (expected, reason)


def test_next_offset_rounds_to_half_degree():
    # a 0.4 step limit rounds onto the 0.5 grid
    assert next_offset(0.0, -2.0, max_step=0.4) == (-0.5, "step")


def test_season_wraps_year():
    assert season_active(11, 10, 4) and season_active(2, 10, 4)
    assert not season_active(7, 10, 4)
    assert season_active(6, 5, 8) and not season_active(9, 5, 8)


def test_guard_reason():
    assert guard_reason(10, 12, "auto") is None
    assert guard_reason(10, 12, "unavailable") == "climate unavailable"
    assert guard_reason(10, 7, "auto") == "outside heating season"
    assert guard_reason(60, 12, "auto") == "duty cycle high or unknown"
    assert guard_reason(None, 12, "auto") == "duty cycle high or unknown"


def test_load_and_record_state():
    assert load_state("not json") == {}
    assert load_state(None) == {}
    assert load_state("[1]") == {}
    state = {}
    for i in range(20):
        record_day(state, "r", f"2026-12-{i + 1:02d}", 1.0, 0.0)
    assert len(state["r"]) == 14
    assert "2026-12-01" not in state["r"] and "2026-12-20" in state["r"]


def _state(gaps_offsets):
    state = {}
    for i, (gap, off) in enumerate(gaps_offsets):
        record_day(state, "r", f"2026-12-{i + 1:02d}", gap, off)
    return state, [f"2026-12-{i + 1:02d}" for i in range(len(gaps_offsets))]


def test_decide_does_not_double_count_a_correction():
    # The TRV reads 1.2 K too warm. After the offset went to -0.5 the measured
    # gap is 0.7; with the reading including the offset the raw gap is still 1.2,
    # so the target stays -1.2 instead of overshooting.
    state, dates = _state([(1.2, 0.0), (1.2, 0.0), (0.7, -0.5), (0.7, -0.5)])
    d = decide(state, "r", True, -0.5, dates)
    assert d["target"] == -1.2
    assert d["proposed"] == -1.0
    # the other formula treats the measured gaps as raw
    assert d["target_reading_excludes_offset"] == -0.95


def test_decide_guard_blocks_write_but_keeps_targets():
    state, dates = _state([(1.2, 0.0)] * 3)
    d = decide(state, "r", True, 0.0, dates, guard="duty cycle high or unknown")
    assert d["proposed"] is None
    assert d["reason"] == "duty cycle high or unknown"
    assert d["target"] == -1.2


# ---------------------------------------------------------------------------
# Glue with a fake host
# ---------------------------------------------------------------------------

class FakeApp(HeatingOffset):
    """HeatingOffset with the AppDaemon surface replaced by recorders."""

    def __init__(self, dry_run, tmp_path, month=12, duty="5", outdoor=None):
        self.dry_run = dry_run
        self.valve_lag = 3600.0
        self.outdoor_entity = outdoor
        self.includes_offset = True
        self.state_file = str(tmp_path / "state.json")
        self.duty_entity = "sensor.duty"
        self.max_duty = 50.0
        self.season = (10, 4)
        self.rooms = {"wohn": {
            "climate": "climate.wohn", "device_address": "ABC",
            "room_sensor": "sensor.room", "valve_sensor": "sensor.valve",
            "rollback_offset": 0.5}}
        self.month = month
        self.duty = duty
        self.calls = []
        self.states = {}
        self.logs = []
        self._is_running = False

    def _now(self):
        return datetime.datetime(2026, 12, 12, 23, tzinfo=datetime.timezone.utc).replace(
            month=self.month)

    def get_state(self, entity, attribute=None):
        if entity == "sensor.duty":
            return self.duty
        if attribute == "temperature_offset":
            return 0.0
        return "auto"

    def get_history(self, entity_id, start_time, end_time):
        start = start_time.timestamp()
        values = {"climate.wohn": 22.0, "sensor.room": 20.0, "sensor.valve": 20.0,
                  "sensor.out": 5.0}
        out = []
        for i in range(int((end_time.timestamp() - start) // 1800) + 1):
            stamp = datetime.datetime.fromtimestamp(start + i * 1800, datetime.timezone.utc)
            out.append({"state": str(values[entity_id]),
                        "attributes": {"current_temperature": values[entity_id]},
                        "last_changed": datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc),
                        "last_updated": stamp})
        return [out]

    def call_service(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return {"success": True}

    def set_state(self, entity, state, attributes):
        self.states[entity] = (state, attributes)

    def log(self, msg, level="INFO"):
        self.logs.append(msg)


def test_dry_run_never_calls_service(tmp_path):
    app = FakeApp(True, tmp_path)
    app._run()
    assert app.calls == []
    state, attrs = app.states["sensor.heating_offset_wohn_shadow"]
    assert state == "-0.5" and attrs["write"] is True and attrs["written"] is False
    assert attrs["target_7d"] == -2.0
    assert (tmp_path / "state.json").exists()


def test_live_writes_once_with_expected_call(tmp_path):
    app = FakeApp(False, tmp_path)
    app._run()
    assert len(app.calls) == 1
    args, kwargs = app.calls[0]
    assert args == ("homematicip_local/put_paramset",)
    assert kwargs == {"device_address": "ABC", "channel": 1, "paramset_key": "MASTER",
                      "paramset": {"TEMPERATURE_OFFSET": -0.5}}
    assert app.states["sensor.heating_offset_wohn"][1]["written"] is True


def test_live_guard_blocks_write(tmp_path):
    for app in (FakeApp(False, tmp_path, duty="80"), FakeApp(False, tmp_path, month=7)):
        app._run()
        assert app.calls == []
    assert app.states["sensor.heating_offset_wohn"][1]["reason"] == "outside heating season"


def test_stored_offsets_are_kept_and_today_uses_live_offset(tmp_path):
    import json
    # six past days measured 1.7 K under offset 0.5 -> raw gap 1.2 each
    past = {f"2026-12-{d:02d}": {"gap": 1.7, "offset": 0.5} for d in range(6, 12)}
    (tmp_path / "state.json").write_text(json.dumps({"wohn": past}))
    app = FakeApp(True, tmp_path)
    app._run()
    saved = json.loads((tmp_path / "state.json").read_text())["wohn"]
    assert all(saved[d] == past[d] for d in past)
    assert saved["2026-12-12"] == {"gap": 2.0, "offset": 0.0}   # live offset, measured 22 - 20
    # median raw gap 1.2 (a seeded/overwritten offset would give 1.7)
    assert app.states["sensor.heating_offset_wohn_shadow"][1]["target_7d"] == -1.2


def test_outdoor_and_valve_share_recorded_and_published(tmp_path):
    import json
    app = FakeApp(True, tmp_path, outdoor="sensor.out")
    app._run()
    saved = json.loads((tmp_path / "state.json").read_text())["wohn"]["2026-12-12"]
    assert saved == {"gap": 2.0, "offset": 0.0, "outdoor": 5.0, "valve_share": 1.0}
    attrs = app.states["sensor.heating_offset_wohn_shadow"][1]
    assert attrs["daily_outdoor"]["2026-12-12"] == 5.0
    assert attrs["daily_valve_share"]["2026-12-12"] == 1.0


def test_old_state_without_new_keys_loads(tmp_path):
    import json
    past = {f"2026-12-{d:02d}": {"gap": 1.7, "offset": 0.5} for d in range(6, 12)}
    (tmp_path / "state.json").write_text(json.dumps({"wohn": past}))
    app = FakeApp(True, tmp_path, outdoor="sensor.out")
    app._run()
    attrs = app.states["sensor.heating_offset_wohn_shadow"][1]
    assert attrs["target_7d"] == -1.2
    assert attrs["daily_outdoor"] == {"2026-12-12": 5.0}


def test_zero_offset_is_published_as_a_string(tmp_path):
    app = FakeApp(True, tmp_path)
    app._publish("wohn", 0.0, {})
    app._publish("eli", None, {})
    assert app.states["sensor.heating_offset_wohn_shadow"][0] == "0.0"
    assert app.states["sensor.heating_offset_eli_shadow"][0] == "unknown"
