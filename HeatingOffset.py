"""Daily TEMPERATURE_OFFSET adaptation for Homematic IP radiator thermostats.

A TRV sits next to a hot radiator and reads too warm, so its own valve
controller closes early. Once a day this app compares the TRV reading with a
room sensor while the valve was open (the "heating gap"), and moves the TRV's
TEMPERATURE_OFFSET slowly (max 0.5 K/day) so the controller regulates on the
room temperature.

Whether the TRV reading already includes the offset is unconfirmed, so every
run publishes both formulas (`target_reading_includes_offset` /
`target_reading_excludes_offset`); `reading_includes_offset` selects the one
that is used. A per-day record of the offset that was active is kept in a JSON
file, because the history does not hold it (the attribute is unrecorded) and a
gap measured under a changed offset would otherwise be corrected twice.

A sample counts as heating when the valve was open at any time in the previous
`valve_lag_min` minutes (default 60, 0 = only the instant), because the TRV
still reads warm after the valve closes. `outdoor_sensor` (optional) is only
logged per day (`outdoor`, `valve_share`) for a later refit.

dry_run (default true) writes only `sensor.heating_offset_<room>_shadow` and
never calls the service.
"""
import datetime
import json
import os
import statistics
import time

import appdaemon.plugins.hass.hassapi as hass

from app_helpers import publish_succeeded


# Bump before each deploy and grep the AppDaemon log for it.
VERSION = "2026-12-13-2"

DEFAULT_STATE_FILE = "/config/heating_offset_state.json"
OFFSET_MIN = -3.5
OFFSET_MAX = 3.5
STEP_K = 0.5            # rounding grid of the TRV offset
MAX_STEP_K = 0.5        # largest change per day
DEADBAND_K = 0.5        # smaller target-vs-current differences are left alone
HISTORY_DAYS = 7
KEEP_DAYS = 14
GRID_SECONDS = 300      # pairing grid: one sample per 5 min
MIN_SAMPLES = 12        # heating samples (1 h) for a usable day
MIN_DAYS = 3            # usable days for a 7-day target
MAX_DUTY_CYCLE = 50.0
OPEN_THRESHOLD = 0      # valve level above this counts as open
DEFAULT_VALVE_LAG_MIN = 60


# ---------------------------------------------------------------------------
# Pure functions (no self, no AppDaemon, no I/O)
# ---------------------------------------------------------------------------

def history_points(raw, attribute=None):
    """[(epoch, float or None)] from an AppDaemon get_history result for one
    entity (list of dicts with `state`, `attributes`, `last_updated`). With
    `attribute` the value is that attribute (the TRV reading is the climate
    attribute `current_temperature`). A non-numeric value (unavailable) is kept
    as None so it ends the previous value; sorted. `last_updated` is used
    because `last_changed` only moves when the state string changes, and the
    climate state is the HVAC mode."""
    points = []
    for item in raw or []:
        stamp = item.get("last_updated") or item.get("last_changed")
        if isinstance(stamp, str):
            try:
                stamp = datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            except ValueError:
                continue
        if not isinstance(stamp, datetime.datetime):
            continue
        try:
            value = float(item["attributes"][attribute] if attribute else item["state"])
        except (KeyError, TypeError, ValueError):
            value = None
        points.append((stamp.timestamp(), value))
    points.sort(key=lambda p: p[0])
    return points


def value_at(points, t):
    """Value in force at t (history only records changes, so an unchanged
    value stays valid), or None when there is none or the entity was
    unavailable."""
    last = None
    for ts, value in points:
        if ts > t:
            break
        last = value
    return last


def valve_open_within(valve, t, lag=0, threshold=OPEN_THRESHOLD):
    """True when the valve was open (> threshold) at t or at any time in
    [t - lag, t]. The TRV keeps reading warm for a while after the valve
    closes, so the gap is still a heating gap then."""
    if (value_at(valve, t) or 0) > threshold:
        return True
    if lag <= 0:
        return False
    if (value_at(valve, t - lag) or 0) > threshold:
        return True
    return any(t - lag <= ts <= t and v is not None and v > threshold
               for ts, v in valve)


def paired_gaps(trv, room, valve, start, end, grid=GRID_SECONDS, lag=0):
    """TRV minus room temperature on a time grid over [start, end), only where
    the valve was open (see valve_open_within) and the TRV and room readings
    are available."""
    gaps = []
    t = start
    while t < end:
        t_trv = value_at(trv, t)
        t_room = value_at(room, t)
        if None not in (t_trv, t_room) and valve_open_within(valve, t, lag):
            gaps.append(t_trv - t_room)
        t += grid
    return gaps


def day_stats(valve, outdoor, start, end, grid=GRID_SECONDS):
    """(outdoor mean, valve share) over [start, end) on the grid, for a later
    refit only. Mean is None without outdoor data; share counts the raw
    instant (no lag) and is None for an empty span."""
    temps, open_count, total = [], 0, 0
    t = start
    while t < end:
        total += 1
        if valve_open_within(valve, t):
            open_count += 1
        v = value_at(outdoor, t) if outdoor else None
        if v is not None:
            temps.append(v)
        t += grid
    mean = round(sum(temps) / len(temps), 1) if temps else None
    share = round(open_count / total, 2) if total else None
    return mean, share


def daily_gap(gaps, min_samples=MIN_SAMPLES):
    """Median of a day's heating gaps, or None with too few samples."""
    if len(gaps) < min_samples:
        return None
    return statistics.median(gaps)


def raw_gap(measured, active_offset, includes_offset):
    """Gap the TRV would show with offset 0. If the reading includes the
    offset, the active offset is part of the measured gap."""
    return measured - active_offset if includes_offset else measured


def target_offset(raw_gaps, min_days=MIN_DAYS):
    """Absolute offset that cancels the median raw gap, or None with too few
    days. Same formula for both variants: they differ only in raw_gap()."""
    days = [g for g in raw_gaps if g is not None]
    if len(days) < min_days:
        return None
    return -statistics.median(days)


def round_step(value, step=STEP_K):
    return round(value / step) * step


def next_offset(current, target, max_step=MAX_STEP_K, deadband=DEADBAND_K,
                lo=OFFSET_MIN, hi=OFFSET_MAX):
    """(offset, reason). offset is None when nothing should be written."""
    if target is None:
        return None, "too few usable days"
    if abs(target - current) < deadband:
        return None, "within deadband"
    delta = max(-max_step, min(max_step, target - current))
    new = max(lo, min(hi, round_step(current + delta)))
    if new == current:
        return None, "at limit"
    return new, "step"


def season_active(month, start_month, end_month):
    """Month range, may wrap the year (Oct..Apr = 10..4)."""
    if start_month <= end_month:
        return start_month <= month <= end_month
    return month >= start_month or month <= end_month


def guard_reason(duty_cycle, month, climate_state, max_duty=MAX_DUTY_CYCLE,
                 season=(10, 4)):
    """Why a write must not happen, or None."""
    if climate_state in (None, "unavailable", "unknown"):
        return "climate unavailable"
    if not season_active(month, season[0], season[1]):
        return "outside heating season"
    if duty_cycle is None or duty_cycle > max_duty:
        return "duty cycle high or unknown"
    return None


def load_state(text):
    """{room: {date: {"gap": float|None, "offset": float, optional "outdoor",
    "valve_share"}}}; empty on any problem so a broken file only costs the
    conservative reseed."""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def record_day(state, room, date, gap, offset, keep=KEEP_DAYS, outdoor=None,
               valve_share=None):
    days = state.setdefault(room, {})
    days[date] = {"gap": gap, "offset": offset}
    if outdoor is not None:
        days[date]["outdoor"] = outdoor
    if valve_share is not None:
        days[date]["valve_share"] = valve_share
    for old in sorted(days)[:-keep]:
        del days[old]


def recent_raw_gaps(state, room, includes_offset, last_dates):
    """{date: raw gap or None} for the given dates found in state."""
    out = {}
    for date in last_dates:
        entry = state.get(room, {}).get(date)
        if entry is None:
            continue
        gap = entry.get("gap")
        out[date] = None if gap is None else raw_gap(gap, entry["offset"], includes_offset)
    return out


def decide(state, room, includes_offset, current, last_dates, guard=None):
    """Full daily decision for one room. Returns a dict for the result sensor."""
    result = {}
    for flag, name in ((True, "target_reading_includes_offset"),
                       (False, "target_reading_excludes_offset")):
        raw = recent_raw_gaps(state, room, flag, last_dates)
        result[name] = target_offset(list(raw.values()))
    raw = recent_raw_gaps(state, room, includes_offset, last_dates)
    target = target_offset(list(raw.values()))
    offset, reason = next_offset(current, target)
    if offset is not None and guard:
        offset, reason = None, guard
    result.update(target=target, proposed=offset, reason=reason,
                  raw_gaps=raw)
    return result


# ---------------------------------------------------------------------------
# AppDaemon glue
# ---------------------------------------------------------------------------

class HeatingOffset(hass.Hass):

    def initialize(self):
        a = self.args
        # Config-only, default true: a missing key never writes to a TRV.
        self.dry_run = bool(a.get("dry_run", True))
        self.rooms = a.get("rooms", {})
        self.includes_offset = bool(a.get("reading_includes_offset", True))
        self.state_file = a.get("state_file", DEFAULT_STATE_FILE)
        self.valve_lag = float(a.get("valve_lag_min", DEFAULT_VALVE_LAG_MIN)) * 60
        self.outdoor_entity = a.get("outdoor_sensor")
        self.duty_entity = a.get("duty_cycle_entity")
        self.max_duty = float(a.get("max_duty_cycle", MAX_DUTY_CYCLE))
        self.season = (int(a.get("season_start_month", 10)),
                       int(a.get("season_end_month", 4)))
        self._is_running = False
        self.run_daily(self._run, str(a.get("run_time", "23:00:00")))
        mode = "dry run" if self.dry_run else "live"
        self.log(f"HeatingOffset started (version: {VERSION}, mode: {mode})")

    def _now(self):
        return datetime.datetime.now().astimezone()

    def _read_state(self):
        try:
            with open(self.state_file, encoding="utf-8") as f:
                return load_state(f.read())
        except OSError:
            return {}

    def _save_state(self, state):
        tmp = self.state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, self.state_file)

    def _float_state(self, entity, attribute=None):
        raw = self.get_state(entity, attribute=attribute) if attribute else self.get_state(entity)
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    def _history(self, entity, start, end, attribute=None):
        raw = self.get_history(entity_id=entity, start_time=start, end_time=end)
        return history_points(raw[0] if raw else [], attribute)

    def _run(self, kwargs=None):
        if self._is_running:
            return
        self._is_running = True
        try:
            self._run_once()
        except Exception as exc:
            self.log(f"HeatingOffset run failed: {exc!r}", level="ERROR")
        finally:
            self._is_running = False

    def _run_once(self):
        now = self._now()
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        days = [today - datetime.timedelta(days=i) for i in range(HISTORY_DAYS - 1, -1, -1)]
        dates = [d.date().isoformat() for d in days]
        state = self._read_state()
        duty = self._float_state(self.duty_entity) if self.duty_entity else None

        for room, cfg in self.rooms.items():
            try:
                self._run_room(room, cfg, state, days, dates, now, duty)
            except Exception as exc:
                self.log(f"HeatingOffset {room} failed: {exc!r}", level="ERROR")
        self._save_state(state)

    def _run_room(self, room, cfg, state, days, dates, now, duty):
        climate = cfg["climate"]
        current = self._float_state(climate, "temperature_offset")
        guard = guard_reason(duty, now.month, self.get_state(climate),
                             self.max_duty, self.season)
        if current is None:
            self._publish(room, None, {"reason": "offset unreadable", "write": False})
            return

        start = days[0]
        trv = self._history(climate, start, now, "current_temperature")
        room_t = self._history(cfg["room_sensor"], start, now)
        valve = self._history(cfg["valve_sensor"], start, now)
        outdoor = (self._history(self.outdoor_entity, start, now)
                   if self.outdoor_entity else [])
        for day, date in zip(days, dates):
            # Days missing from the file are seeded with the live offset (the
            # smallest possible change); today always has the offset that is on
            # the TRV right now.
            if date in state.get(room, {}) and day != days[-1]:
                continue
            end = min(day + datetime.timedelta(days=1), now)
            gap = daily_gap(paired_gaps(trv, room_t, valve, day.timestamp(),
                                        end.timestamp(), lag=self.valve_lag))
            if date not in state.get(room, {}):
                self.log(f"HeatingOffset {room}: seeding {date} with offset {current}")
            mean, share = day_stats(valve, outdoor, day.timestamp(), end.timestamp())
            record_day(state, room, date, gap, current,
                       outdoor=mean if self.outdoor_entity else None,
                       valve_share=share if self.outdoor_entity else None)

        d = decide(state, room, self.includes_offset, current, dates, guard)
        written = False
        if d["proposed"] is not None and not self.dry_run:
            written = self._write(cfg, d["proposed"])
            d["reason"] = "written" if written else "write failed"
        state_value = d["proposed"] if d["proposed"] is not None else current
        days_state = state.get(room, {})
        gaps = {date: v["gap"] for date, v in days_state.items()}
        daily_outdoor = {date: v["outdoor"] for date, v in days_state.items()
                         if "outdoor" in v}
        daily_valve_share = {date: v["valve_share"] for date, v in days_state.items()
                             if "valve_share" in v}
        self._publish(room, state_value, {
            "current_offset": current,
            "write": d["proposed"] is not None,
            "written": written,
            "reason": d["reason"],
            "target_7d": d["target"],
            "target_reading_includes_offset": d["target_reading_includes_offset"],
            "target_reading_excludes_offset": d["target_reading_excludes_offset"],
            "reading_includes_offset": self.includes_offset,
            "daily_gaps": gaps,
            "daily_outdoor": daily_outdoor,
            "daily_valve_share": daily_valve_share,
            "raw_gaps": d["raw_gaps"],
            "rollback_offset": cfg.get("rollback_offset"),
            "version": VERSION,
            "last_run": time.strftime("%Y-%m-%d %H:%M:%S"),
        })

    def _write(self, cfg, offset):
        """Set TEMPERATURE_OFFSET (MASTER, channel 1). Returns True on success."""
        result = self.call_service(
            "homematicip_local/put_paramset",
            device_address=cfg["device_address"], channel=1,
            paramset_key="MASTER", paramset={"TEMPERATURE_OFFSET": offset})
        if not publish_succeeded(result):
            self.log(f"HeatingOffset write of {offset} to {cfg['climate']} failed: {result!r}",
                     level="WARNING")
            return False
        self.log(f"HeatingOffset set {cfg['climate']} offset to {offset}")
        return True

    def _publish(self, room, state, attributes):
        suffix = "_shadow" if self.dry_run else ""
        attrs = dict(attributes)
        attrs["friendly_name"] = f"Heating offset {room}" + (" (shadow)" if self.dry_run else "")
        attrs["unit_of_measurement"] = "K"
        # A string: AppDaemon drops a falsy state (0.0), and HA rejects the
        # POST without one (400), so a 0.0 proposal never reached HA.
        self.set_state(f"sensor.heating_offset_{room}{suffix}",
                       state="unknown" if state is None else f"{state:.1f}", attributes=attrs)
