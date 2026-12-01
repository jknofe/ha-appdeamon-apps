"""Zendure SolarFlow bypass tracker + one-time firmware init.

Two responsibilities:

  1. Bypass tracker (event-driven via listen_state):
     Detect when the battery has fully cycled (electric_level == 100,
     packstate == 'idle', outputpackpower == 0, solar passing through).
     Debounce 60 s on BOTH start and end transitions. On a confirmed
     start, latch _bypass_active, write the timestamp to
     sensor.zendure_bypass_reached_at, log INFO. On a confirmed end,
     clear the latch and log INFO - the timestamp is NOT rewritten,
     so it advances exactly once per bypass cycle (matches the sensor
     name "reached_at" = when bypass was entered). While the latch is
     active, repeated True evaluations are silent (no log, no timer
     rearm, no sensor write). ZendureSetpoint reads the timestamp for
     the post-bypass deep-drain window and the weekly force-charge.

  2. One-time firmware init (5 s after start):
     Send minSoc and passMode as two separate single-property messages
     so the firmware-side hard floor is at 10 %. The hub silently drops
     multi-property payloads, so they must not be combined. The setpoint
     loop enforces the soft floor via outputLimit.

Plus a 4-state diagnostic sensor.zendure_bypass_active that exposes our
predicate vs Zendure's reported `pass` flag (written only on flips).
"""
import datetime
import json

import appdaemon.plugins.hass.hassapi as hass

from app_helpers import publish_succeeded


# Bump before each deploy and grep the AppDaemon log for it to confirm the
# new file actually landed on the host (deploys are manual file copies).
VERSION = "2026-12-01-1"

BYPASS_REPORTED_SENSOR = "sensor.zendure_mqtt_bypass"

# Zendure reports and accepts minSoc in 0.1 % units: 200 = 20 %.
MIN_SOC_SCALE = 10


def is_bypass_active(soc, packstate, outputpackpower, solarinputpower, solar_threshold):
    """Bypass predicate. Strict > on solar: irradiance noise hovers near the
    threshold at low light; >= would false-trigger constantly."""
    return (soc == 100
            and packstate == 'idle'
            and outputpackpower == 0
            and solarinputpower > solar_threshold)


def firmware_init_payloads(min_soc_pct, pass_mode):
    """One payload per property - the hub silently drops multi-property writes.

    Confirmed 2026-07-25: a combined {minSoc, passMode, outputLimit} payload
    was sent at 15:25:57 and never applied (the hub still reported the old
    minSoc 25 minutes later), while the same minSoc sent on its own was echoed
    back in ~1 s. Every write that has ever worked in this repo happened to be
    single-property, which is why this went unnoticed.

    outputLimit is deliberately not sent here. It was in the original combined
    payload as a "safe state until the first tick", but since that payload
    never applied, the hub has never actually seen it - and ZendureSetpoint
    publishes a real setpoint within seconds of start anyway.
    """
    return [
        {"properties": {"minSoc": min_soc_pct * MIN_SOC_SCALE}},
        {"properties": {"passMode": pass_mode}},
    ]


def fallback_bypass_timestamp(now, weekly_force_hours, margin_hours=1):
    """Seed for a missing/unparseable bypass timestamp: just past the weekly
    force-charge threshold, so an unknown bypass time always means 'charge'.

    A lost timestamp carries no information, so it must never be more
    permissive than any real value it may have replaced. The old seed
    (now - 7 d = 168 h) sat below the 174 h force threshold: on 2026-12-01 an
    HA restart wiped a 14-day-old timestamp that was holding the system in
    weekly force-charge, the reseed released it, and SoC 99 % went straight
    to 'free' and drained.
    """
    return now - datetime.timedelta(hours=weekly_force_hours + margin_hours)


def bypass_status(app_active, zendure_active):
    """Combine our predicate with Zendure's reported `pass` flag.
    Returns 'none' / 'app_only' / 'zendure_only' / 'both'."""
    if app_active and zendure_active:
        return "both"
    if app_active:
        return "app_only"
    if zendure_active:
        return "zendure_only"
    return "none"


class ZendureHubMonitor(hass.Hass):

    def initialize(self):
        a = self.args
        self.mqtt_topic_write = a["mqtt_topic_write"]
        bypass = a.get("bypass_tracker", {})
        self.debounce_seconds           = bypass.get("debounce_seconds", 60)
        self.solar_threshold_w          = bypass.get("solar_threshold_w", 50)
        # Must equal zendure_setpoint.weekly_charge_force_hours (shared YAML
        # anchor): a missing timestamp is seeded just past it.
        self.weekly_force_hours         = bypass.get("weekly_charge_force_hours", 174)
        fw = a.get("firmware_init", {})
        self.init_min_soc               = fw.get("min_soc", 10)    # % - multiplied ×10 before sending
        self.init_pass_mode             = fw.get("pass_mode", 0)   # normal
        # dry_run is config-only - see ZendureSetpoint.
        self.dry_run                    = bool(a.get("dry_run", True))
        # Only the DC solar input is configurable here (used in the bypass
        # predicate). The other listen_state inputs come from the Zendure
        # HA integration with stable names and stay hardcoded.
        pi = a.get("power_inputs", {})
        self.solar_input_power_sensor   = pi.get("solar_input_power", "sensor.zendure_mqtt_solarinputpower")

        self._pending_handle = None
        self._last_bypass_status = None
        # Latch: True once a bypass start has been debounce-confirmed,
        # False until a bypass end is debounce-confirmed. Suppresses
        # log spam during continuous bypass - logging fires only on
        # transitions.
        self._bypass_active = False

        self._bootstrap_bypass_timestamp()
        for entity in (
            "sensor.zendure_mqtt_electriclevel",
            "sensor.zendure_mqtt_packstate",
            "sensor.zendure_mqtt_outputpackpower",
            self.solar_input_power_sensor,
        ):
            self.listen_state(self._on_bypass_input_change, entity)
        self.listen_state(self._on_zendure_reported_change, BYPASS_REPORTED_SENSOR)
        # Kick the state machine once so we react if predicate is already
        # True at startup (listen_state only fires on subsequent changes).
        self._evaluate_and_react()

        # Delay 5 s so HA's MQTT integration is fully up before we publish.
        self.run_in(self._send_firmware_init, 5)

        self.log(f"ZendureHubMonitor started (version: {VERSION})")

    # ------------------------------------------------------------------
    # Bypass tracker
    # ------------------------------------------------------------------

    def _bootstrap_bypass_timestamp(self):
        """Ensure sensor.zendure_bypass_reached_at has a parseable ISO timestamp.
        A missing one (HA does not restore API-created states on restart) is
        seeded past the weekly force-charge threshold, so ZendureSetpoint
        charges until the next real bypass instead of draining."""
        raw = self.get_state("sensor.zendure_bypass_reached_at")
        if raw and raw not in ("unknown", "unavailable"):
            try:
                datetime.datetime.fromisoformat(raw)
                return
            except (ValueError, TypeError):
                self.log(f"bypass_reached_at unparseable ({raw!r}), seeding fallback",
                         level="WARNING")
        seed = fallback_bypass_timestamp(self.datetime(), self.weekly_force_hours)
        self._write_bypass_sensor(seed)
        self.log(f"bypass_reached_at missing, seeded {seed.isoformat()} - "
                 f"weekly force-charge active until next bypass", level="WARNING")

    def _write_bypass_sensor(self, ts):
        # device_class=timestamp requires TZ-aware ISO-8601.
        self.set_state(
            "sensor.zendure_bypass_reached_at",
            state=ts.isoformat(),
            attributes={
                "device_class": "timestamp",
                "friendly_name": "Zendure Bypass Reached At",
            },
        )

    def _on_bypass_input_change(self, entity, attribute, old, new, kwargs):
        self._evaluate_and_react()

    def _on_zendure_reported_change(self, entity, attribute, old, new, kwargs):
        self._update_bypass_status_sensor()

    def _evaluate_and_react(self):
        """State machine: latch on confirmed bypass, log only on transitions.

        Schedules a debounce timer when the predicate disagrees with the
        latched state (either direction). If the predicate flips back to
        the latched state before the timer fires, cancel - that filters
        sensor flap on both edges. While latched True, repeated True
        evaluations are silent - this is what kills the log spam during
        long continuous bypass periods."""
        pred = self._evaluate_predicate()
        if pred != self._bypass_active:
            if self._pending_handle is None:
                self._pending_handle = self.run_in(self._confirm_transition, self.debounce_seconds)
        else:
            if self._pending_handle is not None:
                self.cancel_timer(self._pending_handle)
                self._pending_handle = None
        self._update_bypass_status_sensor()

    def _confirm_transition(self, kwargs):
        """Debounce callback for both start and end. Latches `_bypass_active`
        and logs INFO on the transition. Only the START transition writes
        sensor.zendure_bypass_reached_at - the timestamp marks when bypass
        was *reached* (entered), so it advances exactly once per bypass
        cycle. The END transition is log-only."""
        self._pending_handle = None
        pred = self._evaluate_predicate()
        if pred and not self._bypass_active:
            now = self.datetime()
            self._bypass_active = True
            self._write_bypass_sensor(now)
            self.log(f"Bypass started at {now.isoformat()}")
        elif not pred and self._bypass_active:
            self._bypass_active = False
            self.log(f"Bypass ended at {self.datetime().isoformat()}")

    def _evaluate_predicate(self):
        return is_bypass_active(
            soc=self._get_state_int("sensor.zendure_mqtt_electriclevel"),
            packstate=self.get_state("sensor.zendure_mqtt_packstate") or "",
            outputpackpower=self._get_state_int("sensor.zendure_mqtt_outputpackpower"),
            solarinputpower=self._get_state_int(self.solar_input_power_sensor),
            solar_threshold=self.solar_threshold_w,
        )

    # ------------------------------------------------------------------
    # Diagnostic status sensor
    # ------------------------------------------------------------------

    def _update_bypass_status_sensor(self):
        app_active = self._evaluate_predicate()
        zendure_active = self.get_state(BYPASS_REPORTED_SENSOR) == "True"
        status = bypass_status(app_active, zendure_active)
        if status == self._last_bypass_status:
            return
        self._last_bypass_status = status
        self.set_state(
            "sensor.zendure_bypass_active",
            state=status,
            attributes={
                "friendly_name": "Zendure Bypass Active",
                "app_active": app_active,
                "zendure_active": zendure_active,
            },
        )

    # ------------------------------------------------------------------
    # One-time firmware init
    # ------------------------------------------------------------------

    def _send_firmware_init(self, kwargs):
        """Set the firmware's persistent minSoc + passMode once, one property
        per message. minSoc is the hard discharge floor - keep it at the lowest
        meaningful value (10 %) and let the setpoint loop enforce the higher
        soft floor."""
        for payload in firmware_init_payloads(self.init_min_soc, self.init_pass_mode):
            if self._publish_mqtt(self.mqtt_topic_write, payload):
                self.log(f"Firmware init sent: {payload}")
            else:
                self.log(f"Firmware init NOT confirmed: {payload}", level="ERROR")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _get_state_int(self, entity_id, default=0):
        val = self.get_state(entity_id)
        if val in (None, "unknown", "unavailable"):
            return default
        try:
            return int(float(val))
        except (ValueError, TypeError):
            return default

    def _publish_mqtt(self, topic, payload):
        """Returns True only when HA confirms the service call."""
        payload_str = json.dumps(payload)
        if self.dry_run:
            topic = f"shadow/{topic}"
        try:
            result = self.call_service("mqtt/publish", topic=topic, payload=payload_str)
        except Exception as e:
            self.log(f"MQTT publish failed: {e}", level="ERROR")
            return False
        return publish_succeeded(result)
